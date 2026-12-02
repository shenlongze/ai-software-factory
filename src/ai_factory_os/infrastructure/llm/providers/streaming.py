"""真·流式：直连 OpenAI 兼容端点，**分块收**（首字几百毫秒就出来）。

为什么单独一个模块（Founder: "A′ 真流式" + 分刀纪律）:
  · 现有 `adapters/hermes.py` 的 `stream()` 是**假流式** —— 它先 `subprocess.run(capture_output=True)`
    把**整段**拿回来, 再按行切块 yield ✗（零加速; 要像打字机只能加人为延迟 = 装样子 ✗）
  · 真流式只有一条路: 换成 **HTTP 直连 + `stream: true`**, 逐块收 SSE ✓
  · ★ 本模块**只新增**, 不改 `generate()` / `chat()` 一个字节 ⇒ 其它环（架构/需求/执行）零影响 ✓

配置来源（单源铁律 ✓）: `<root>/providers.json` 的 `providers.<id>`:
  · `base_url`     —— 完整 chat/completions 地址 ✓
  · `models`       —— 可用模型（取第一个, 或调用方指定 ✓）
  · `api_key_ref`  —— 形如 `env:DEEPSEEK_API_KEY` ⇒ 从 `<root>/.env` 或环境变量取（**密钥只存 env** ✓）
"""

from __future__ import annotations

import json
import logging
import os
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any

logger = logging.getLogger("factory.llm_streaming")

_ERR_NO_PROVIDER = "providers.json 里没有可直连的 provider（缺 base_url ✗）"


def load_env(root: Path | str) -> dict[str, str]:
    """读 `<root>/.env`（factory 自己的凭据文件 ✓）—— 只读不写, 不落盘 ✗。"""
    env: dict[str, str] = {}
    for p in (Path(root) / ".env", Path(root) / "llm" / ".env"):
        if not p.is_file():
            continue
        try:
            for ln in p.read_text(encoding="utf-8").splitlines():
                s = ln.strip()
                if not s or s.startswith("#") or "=" not in s:
                    continue
                k, v = s.split("=", 1)
                env[k.strip()] = v.strip().strip('"').strip("'")
        except OSError:
            continue
    return env


def resolve_direct_provider(root: Path | str, provider_id: str = "",
                            model_id: str | None = None) -> dict[str, Any]:
    """挑一个**可直连**的 provider（有 base_url + 能解析出 key ✓）; 没有就返回 {}（调用方回退 ✓）。

    ★ 2026-11-22（R-01）: 新增 `model_id`。给了就用它（路由决定的），
      并在 Provider 声明集合里校验；不属于 ⇒ 返回 {}（调用方必须明确失败，
      **不得**静默回落 models[0]）。没给才用 models[0]（兼容旧调用者）。
    """
    cfg = Path(root) / "providers.json"
    if not cfg.is_file():
        return {}
    try:
        data = json.loads(cfg.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    provs = data.get("providers") or {}
    if not isinstance(provs, dict):
        return {}
    env_file = load_env(root)
    order = [provider_id] if provider_id else [k for k, v in provs.items() if (v or {}).get("enabled")]
    for pid in order:
        p = provs.get(pid) or {}
        # ★ 2026-11-22（P-075）: 显式指定 provider 时也必须尊重 enabled 状态。
        #   原来只对"自动挑一个"的路径过滤 enabled，直接点名已禁用的 Provider
        #   仍会直连 ⇒ 新请求用了被禁用的 Provider ✗
        if not (p or {}).get("enabled"):
            logger.warning("streaming: provider %r 已禁用 —— 拒绝直连", pid)
            continue
        base = str(p.get("base_url") or "").strip()
        ref = str(p.get("api_key_ref") or "").strip()
        if not base or not ref.startswith("env:"):
            continue
        key = env_file.get(ref[4:]) or os.environ.get(ref[4:], "")
        if not key:
            continue
        models = p.get("models") or []
        if model_id is not None:
            _mid = str(model_id)
            if _mid and _mid not in [str(x) for x in models]:
                logger.warning(
                    "streaming: model %r 不在 provider %r 的声明集合 %s 内 —— 拒绝直连",
                    _mid, pid, models)
                continue
            _chosen = _mid or (models[0] if models else "")
        else:
            _chosen = models[0] if models else ""
        meta = p.get("metadata") or {}
        extra_body = meta.get("extra_body") if isinstance(meta, dict) else None
        return {"id": pid, "base_url": base, "model": _chosen,
                "api_key": key, "extra_body": extra_body}
    return {}


#: 请求体里**不允许**被 extra_body 覆盖的字段 (配置写错 → 明确报错, 不静默放行 ✗)
_PROTECTED_BODY_KEYS: frozenset[str] = frozenset({"model", "messages", "stream", "max_tokens"})


def _apply_extra_body(body: dict[str, Any], extra_body: Any) -> None:
    """把 Provider 级 `metadata.extra_body` 合并进请求体 (原地)。

    - 未配置 (None / 空 dict) ⇒ **什么都不做**, 请求体与原行为逐字节一致 ✓
    - 非 dict ⇒ ValueError (配置错误必须响亮暴露, 不静默忽略 ✓)
    - 命中保护字段 (model/messages/stream/max_tokens) ⇒ ValueError ✓
    """
    if extra_body is None:
        return
    if not isinstance(extra_body, dict):
        raise ValueError(f"extra_body 必须是 dict, 实际是 {type(extra_body).__name__}")
    bad = sorted(set(extra_body) & _PROTECTED_BODY_KEYS)
    if bad:
        raise ValueError(f"extra_body 不得覆盖关键字段: {', '.join(bad)}")
    body.update(extra_body)


def stream_chat(
    root: Path | str,
    messages: list[dict[str, str]],
    *,
    provider_id: str = "",
    model: str = "",
    on_delta: Callable[[str], None] | None = None,
    timeout: int = 90,
    max_tokens: int = 1200,
    extra_body: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """直连流式对话: 逐块回调 `on_delta(片段)`; 返回 `{ok, content, usage, model, error}`。

    `extra_body`: 显式传入则用它; 为 None 时**自动取当前 Provider 自己的**
    `metadata.extra_body` (仅限这一个 Provider, 不跨 Provider 泄漏 ✓)。
    网络/解析失败**不抛**给人（返回 ok=False + error ✓）, 调用方回退到非流式路径 ✓。
    """
    prov = resolve_direct_provider(root, provider_id, model_id=(model or None))
    if not prov:
        return {"ok": False, "error": _ERR_NO_PROVIDER, "content": ""}
    if extra_body is None:
        extra_body = prov.get("extra_body")
    body = {
        "model": model or prov["model"],
        "messages": messages,
        "stream": True,                     # ★ 关键: 分块收 ✓
        "max_tokens": int(max_tokens),
    }
    _apply_extra_body(body, extra_body)     # Provider 级扩展参数 (未配置 ⇒ 无变化 ✓)
    req = _urllib_request(prov["base_url"], json.dumps(body).encode("utf-8"),
                          {"Content-Type": "application/json",
                           "Authorization": f"Bearer {prov['api_key']}"})
    full: list[str] = []
    usage: dict[str, Any] = {}
    try:
        import urllib.request as _u

        with _u.urlopen(req, timeout=timeout) as resp:
            for raw in resp:
                line = raw.decode("utf-8", "replace").strip()
                if not line or not line.startswith("data:"):
                    continue
                payload = line[5:].strip()
                if payload == "[DONE]":
                    break
                try:
                    chunk = json.loads(payload)
                except ValueError:
                    continue
                if chunk.get("usage"):
                    usage = chunk["usage"]
                for ch in (chunk.get("choices") or []):
                    piece = ((ch.get("delta") or {}).get("content")) or ""
                    if piece:
                        full.append(piece)
                        if on_delta is not None:
                            on_delta(piece)
    except Exception as exc:  # noqa: BLE001 — 失败交给调用方回退 ✓
        return {"ok": False, "error": f"{type(exc).__name__}: {str(exc)[:160]}",
                "content": "".join(full), "usage": usage, "model": body["model"]}
    return {"ok": True, "content": "".join(full), "usage": usage, "model": body["model"],
            "provider_id": prov["id"]}


def iter_lines(text: str) -> Iterator[str]:
    """把一段文本按行给出去（会话层用它做"逐行呈现" —— 与真流式配合时, 边收边出 ✓）。"""
    for ln in (text or "").splitlines():
        yield ln


def _urllib_request(url: str, data: bytes, headers: dict[str, str]) -> Any:
    import urllib.request as _u

    return _u.Request(url, data=data, headers=headers, method="POST")
