"""providers/adapters/direct.py —— 直连 HTTP Provider Adapter（P-075）。

## 背景

`BUILTIN_PROVIDER_ADAPTERS` 原来只有 `hermes` 一个实现（subprocess 调 hermes CLI），
于是 Router 选出 `deepseek` 时 `adapter_call` 直接抛
`no adapter implementation for provider 'deepseek'` —— **路由成功不等于业务能执行** ✗

## 决策：复用，不新建

本模块**不新增** HTTP Client / Provider Registry / 模型选择器 / 执行引擎。
它把 `ProviderRequest` **翻译**成项目既有的统一执行入口
`ai_factory_os.infrastructure.llm.providers.streaming.stream_chat()` 的调用，
由后者负责：provider/model 归属校验、凭据解析（`env:` + `<root>/.env`）、
`extra_body`、超时、真实 HTTP 收发。

⇒ 同一职责只有一处实现（streaming.stream_chat），本模块是**薄翻译层**。

## 边界

- **不选 Provider / 不选 Model** —— 只使用 `ProviderRequest` 里已经确定的
  `provider_id` / `model`（它们来自 RouteDecision）；缺一个就失败关闭。
- **不读 providers.json 做决策** —— 只把 `root` 传下去，由 stream_chat 解析。
- **不写 Usage/Verification/Evidence** —— ProductGenerator 原有生命周期不变。
- 错误**分类返回**（不抛），由上层映射成业务错误码。
"""

from __future__ import annotations

import logging
from pathlib import Path
from typing import Any

from providers.provider import ProviderAdapter
from providers.types import ProviderRequest, ProviderResponse

logger = logging.getLogger(__name__)

# ------------------------------------------------------------------ 错误分类

#: Provider 执行错误分类（★ P-075 要求，不压缩成"Provider 不可用"）
ERR_ROUTING_FAILED = "ROUTING_FAILED"            # 请求缺 provider/model（路由决策不完整）
ERR_ADAPTER_UNAVAILABLE = "ADAPTER_UNAVAILABLE"  # 无可用执行实现
ERR_CREDENTIAL_ERROR = "CREDENTIAL_ERROR"        # 凭据缺失/无法解析
ERR_PROVIDER_ERROR = "PROVIDER_ERROR"            # Provider 返回错误（HTTP/业务）
ERR_EXECUTION_TIMEOUT = "EXECUTION_TIMEOUT"      # 超时
ERR_GENERATION_FAILED = "GENERATION_FAILED"      # 其他执行失败

_TIMEOUT_MARKERS = ("timeout", "timed out", "TimeoutError", "socket.timeout")
_CRED_MARKERS = ("api_key", "apikey", "unauthorized", "401", "invalid api key", "密钥")


def classify_error(err: str) -> str:
    """把底层错误文本归类（保守：认不出 → GENERATION_FAILED）。

    分类依据来自 `stream_chat` 的实际返回（`f"{type(exc).__name__}: {msg}"`）
    以及 `resolve_direct_provider` 返回 `{}` 时本模块自己的判定。
    """
    low = (err or "").lower()
    if not low:
        return ERR_GENERATION_FAILED
    if any(m.lower() in low for m in _TIMEOUT_MARKERS):
        return ERR_EXECUTION_TIMEOUT
    if any(m.lower() in low for m in _CRED_MARKERS):
        return ERR_CREDENTIAL_ERROR
    if "http" in low or "status" in low or "400" in low or "403" in low or "429" in low or "500" in low:
        return ERR_PROVIDER_ERROR
    return ERR_GENERATION_FAILED


class DirectHTTPProviderAdapter(ProviderAdapter):
    """按 `ProviderRequest` 里已确定的 provider/model 走统一 HTTP 直连执行。

    - `PROVIDER_ID` 不固定 —— 一个实例可服务多个 provider（由 request 决定）。
    - 构造只收 `root`（配置根），不收 provider 列表/凭据 —— 交给 stream_chat。
    """

    PROVIDER_ID = "direct-http"       # 仅作标识；实际 provider 来自 request.provider_id
    PROVIDER_TYPE = "http"

    def __init__(self, root: Path | str, *, timeout: float = 120.0,
                 max_tokens: int = 2048):
        self._root = Path(root)
        self._timeout = timeout
        self._max_tokens = max_tokens

    # -------------------------------------------------------------- 契约实现

    def generate(self, request: ProviderRequest) -> ProviderResponse:
        """单轮生成：prompt → messages → stream_chat → ProviderResponse。"""
        return self._call(request, prompt=getattr(request, "prompt", None))

    def chat(self, request: ProviderRequest) -> ProviderResponse:
        """多轮对话：直接用 request.messages。"""
        return self._call(request, prompt=None)

    def stream(self, request: ProviderRequest):
        """伪流式：真分块累积后一次性 yield（契约允许；ProductGenerator 不用 stream）。

        ★ 不用 stream_chat 的 on_delta 逐块 yield，因为 stream_chat 要等整段
          收完才返回 dict —— 在这里伪造"边收边出"会造成语义失真。
          需要真流式的调用方应直接用 `streaming.stream_chat(on_delta=...)`。
        """
        resp = self._call(request, prompt=getattr(request, "prompt", None))
        yield resp

    # -------------------------------------------------------------- 内部实现

    def _call(self, request: ProviderRequest,
              prompt: str | None) -> ProviderResponse:
        pid = str(getattr(request, "provider_id", "") or "").strip()
        model = str(getattr(request, "model", "") or "").strip()

        # ① 路由决策不完整 ⇒ ROUTING_FAILED（绝不用 models[0] 或 DEFAULT 补）
        if not pid or not model:
            return self._fail(request, ERR_ROUTING_FAILED,
                              f"请求缺少 provider_id/model（provider={pid!r} model={model!r}）"
                              " —— 不得用默认值兜底")

        # ② 组 messages（复用原有 prompt 语义，不新建提示词体系）
        messages = self._messages(request, prompt)
        if not messages:
            return self._fail(request, ERR_GENERATION_FAILED, "无可发送的 prompt/messages")

        # ③ 走统一执行入口（唯一 HTTP 实现）
        try:
            from ai_factory_os.infrastructure.llm.providers.streaming import (
                resolve_direct_provider,
                stream_chat,
            )
        except Exception as exc:  # noqa: BLE001
            return self._fail(request, ERR_ADAPTER_UNAVAILABLE,
                              f"统一执行入口不可用: {type(exc).__name__}: {exc}")

        # ④ 先确认能装配（区分"凭据缺失"与"model 未声明"）
        prov = resolve_direct_provider(self._root, pid, model_id=model)
        if not prov:
            kind = self._diagnose_unavailable(pid, model)
            return self._fail(request, kind[0], kind[1])

        try:
            out = stream_chat(self._root, messages, provider_id=pid, model=model,
                              timeout=int(self._timeout),
                              max_tokens=self._max_tokens)
        except Exception as exc:  # noqa: BLE001 — 防御：stream_chat 承诺不抛
            return self._fail(request, classify_error(str(exc)),
                              f"{type(exc).__name__}: {exc}")

        if not out.get("ok"):
            err = str(out.get("error") or "unknown provider error")
            return self._fail(request, classify_error(err), err)

        content = str(out.get("content") or "")
        if not content.strip():
            return self._fail(request, ERR_GENERATION_FAILED, "Provider 返回空内容")

        return ProviderResponse(
            provider_id=pid,
            content=content,
            model=str(out.get("model") or model),
            usage=dict(out.get("usage") or {}),
            metadata={
                "execution_path": "direct-http/stream_chat",
                "decision_id": str((request.metadata or {}).get("decision_id", "")),
                "routing_policy": str((request.metadata or {}).get("routing_policy", "")),
            },
        )

    def _diagnose_unavailable(self, pid: str, model: str) -> tuple[str, str]:
        """`resolve_direct_provider` 返回空 ⇒ 指出是凭据还是模型归属问题。"""
        import json

        cfg = self._root / "providers.json"
        try:
            data = json.loads(cfg.read_text(encoding="utf-8"))
            provs = data.get("providers") or {}
            p = provs.get(pid) or {}
        except (OSError, ValueError):
            return (ERR_ADAPTER_UNAVAILABLE, f"providers.json 不可读: {cfg}")
        if not p:
            return (ERR_ADAPTER_UNAVAILABLE, f"provider {pid!r} 未注册")
        if not p.get("enabled"):
            return (ERR_ADAPTER_UNAVAILABLE, f"provider {pid!r} 已禁用")
        declared = [str(x) for x in (p.get("models") or [])]
        if model and model not in declared:
            return (ERR_PROVIDER_ERROR,
                    f"model {model!r} 不在 provider {pid!r} 声明的模型 {declared} 内")
        ref = str(p.get("api_key_ref") or "")
        return (ERR_CREDENTIAL_ERROR,
                f"provider {pid!r} 凭据无法解析（api_key_ref={ref!r}）")

    @staticmethod
    def _messages(request: ProviderRequest, prompt: str | None) -> list[dict[str, str]]:
        """prompt/messages → OpenAI messages（与 Hermes Provider Adapter 同语义）。"""
        msgs: list[dict[str, str]] = []
        system = str(getattr(request, "system", "") or "").strip()
        if system:
            msgs.append({"role": "system", "content": system})
        existing = getattr(request, "messages", None) or []
        for m in existing:
            role = str((m or {}).get("role") or "user")
            content = (m or {}).get("content")
            if content:
                msgs.append({"role": role, "content": str(content)})
        body = (prompt or "").strip()
        if body:
            msgs.append({"role": "user", "content": body})
        return msgs

    @staticmethod
    def _fail(request: ProviderRequest, kind: str, detail: str) -> ProviderResponse:
        """失败响应（不抛异常 —— 与 ProviderAdapter 契约一致）。"""
        logger.warning("direct-http adapter: [%s] %s", kind, detail)
        return ProviderResponse(
            provider_id=str(getattr(request, "provider_id", "") or ""),
            model=str(getattr(request, "model", "") or ""),
            error=f"{kind}: {detail}",
            metadata={"error_kind": kind, "error_detail": detail},
        )


class CompositeProviderAdapter(ProviderAdapter):
    """按 provider 分派到具体实现（★ P-075：ProductGenerator 的唯一注入点）。

    - `hermes` → 既有 `HermesProviderAdapter`（subprocess，保留不动）
    - 其余（deepseek / ollama-local / 任意有 base_url 的）→ `DirectHTTPProviderAdapter`

    ⇒ **不需要**给每个 Provider 注册一个 Adapter；也不需要复制执行引擎。
    """

    PROVIDER_ID = "composite"
    PROVIDER_TYPE = "router"

    def __init__(self, root: Path | str, *, timeout: float = 120.0,
                 max_tokens: int = 2048):
        from .hermes import HermesProviderAdapter

        self._hermes = HermesProviderAdapter()
        self._direct = DirectHTTPProviderAdapter(root, timeout=timeout,
                                                 max_tokens=max_tokens)

    def _pick(self, request: ProviderRequest) -> ProviderAdapter:
        pid = str(getattr(request, "provider_id", "") or "").strip()
        return self._hermes if pid == "hermes" else self._direct

    def generate(self, request: ProviderRequest) -> ProviderResponse:
        return self._pick(request).generate(request)

    def chat(self, request: ProviderRequest) -> ProviderResponse:
        return self._pick(request).chat(request)

    def stream(self, request: ProviderRequest) -> Any:
        return self._pick(request).stream(request)


def build_provider_adapters(root: Path | str, *,
                            timeout: float = 120.0,
                            max_tokens: int = 2048) -> dict[str, Any]:
    """构造 ProductGenerator 的 adapters 映射（★ 唯一装配点）。

    返回 `{provider_id: adapter}`：显式列出现在 providers.json 里的每个 enabled
    provider，全部指向同一个 `CompositeProviderAdapter` 实例（按 request 分派）。

    ⇒ 这样既不需要为每个 Provider 写实现，也不会出现
      "provider 已注册但无 adapter" 的缺口。真正的执行能力判定在
      adapter 内部（有 base_url+key 才能走直连，否则明确报错）。
    """
    comp = CompositeProviderAdapter(root, timeout=timeout, max_tokens=max_tokens)
    out: dict[str, Any] = {"hermes": comp}
    cfg = Path(root) / "providers.json"
    try:
        import json

        data = json.loads(cfg.read_text(encoding="utf-8"))
        for pid, p in (data.get("providers") or {}).items():
            if isinstance(p, dict) and p.get("enabled"):
                out[str(pid)] = comp
    except (OSError, ValueError):
        pass
    return out
