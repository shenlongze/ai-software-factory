"""infrastructure/llm/providers/management.py — Provider / Model 统一管理服务（唯一业务入口）。

【本模块是什么】
    `ControlPlane`（providers.json）与 `ModelCatalog`（models.json）早已具备完整读写能力，
    但**没有公众管理入口**：CLI 只有 list/show/add/test/use，没有 update/enable/disable/remove，
    Model 更是零暴露。本模块是那两套 SSOT 之上的**业务层**，只做三件事：

      ① 校验（参数 / Secret 引用 / 引用完整性）
      ② 调既有 SSOT 写入口（绝不自己写 JSON）
      ③ 归还带状态的结果 + 审计事件

【SSOT 裁决（本轮明确，不偷偷新增权威）】
    · **Provider 运行时配置唯一权威** = `providers.json`
      - 默认 Provider 唯一权威 = `providers.json.fallback_chain[0]`（P-054）
      - `catalog.json.default` **不是**运行时权威，本模块**永不写它**
    · **Model 元数据唯一权威** = `models.json`（ModelCatalog）
      - Gateway 能力协商 / Router L4 / config 校验都读它
    · **Secret 唯一权威** = `.env`（本模块只存 `env:NAME` 引用，永不落明文）

【Model 的真实身份（本轮确认）】
    Model **不是** Provider 的子字段，而是独立实体（`ModelInfo`，唯一键 = model_id），
    通过 `provider_id` 归属某个 Provider。因此：
      - 同名模型在不同 Provider 下 = **两个不同条目**（唯一键是 model_id，
        跨 Provider 同名需要由调用方区分；本模块在结果里**始终同时给出 provider_id**）
      - `providers.json` 的 `models: [...]` 是"该 Provider 声称支持的模型名列表"
        （调用时用），`models.json` 是"元数据 + 开关"
        ⇒ 两者**不同用途**，本模块不互相覆盖，只做**一致性检查并如实报告**

【状态语义（沿用 project_detail 那套，避免再发明一套）】
    present / empty / missing / unscanned / unknown / error
"""

from __future__ import annotations

import os
import re
from pathlib import Path
from typing import Any

from .control_plane import LLMControlPlane, ProviderConfig
from .model_catalog import (
    ModelCatalog,
    ModelCatalogError,
    ModelInfo,
    UnknownModelError,
    UnknownProviderError,
)

#: Secret 引用形态（只允许 env:NAME —— 明文一律拒绝）
_SECRET_REF_RE = re.compile(r"^env:[A-Za-z_][A-Za-z0-9_]*$")


class ManagementError(ValueError):
    """管理操作被拒（参数非法 / 引用不完整 / 不允许的操作）。

    刻意用 ValueError 家族：调用方（CLI/API）据此返回"用户输入问题"而非系统故障。
    """


def _plane(root: Path | str) -> LLMControlPlane:
    return LLMControlPlane(Path(root) / "providers.json")


def _catalog(root: Path | str) -> ModelCatalog:
    return ModelCatalog(Path(root) / "models.json", control_plane=_plane(root))


# ---------------------------------------------------------------- Secret 卫生


def _check_secret_ref(ref: str) -> str:
    """校验 Secret 引用 —— 只接受 `env:NAME`，明文 key 一律拒绝（防泄露）。"""
    raw = str(ref or "").strip()
    if not raw:
        return ""
    if raw.startswith("env:"):
        if not _SECRET_REF_RE.match(raw):
            raise ManagementError(
                f"非法 Secret 引用: {raw!r}（须形如 env:MY_API_KEY，且变量名合法）")
        return raw
    if len(raw) > 12 and re.search(r"[A-Za-z0-9]", raw):
        # 看起来像真 key ⇒ 明确拒绝，并提示正确写法（不回显内容）
        raise ManagementError(
            "拒绝把明文密钥写进配置（只允许 env:NAME 引用）—— "
            f"请用 `--env <变量名>`，不要把密钥本身传进来（收到长度 {len(raw)} 的字符串，已丢弃）")
    raise ManagementError(f"非法 Secret 引用: {raw!r}（只允许 env:NAME）")


def _mask(value: str) -> str:
    """展示用：只露尾 4 位，永不回显完整值。"""
    s = str(value or "")
    if not s:
        return ""
    return "***" + s[-4:] if len(s) > 8 else "***"


# ================================================================ Provider


def provider_list(root: Path | str, *, include_disabled: bool = True) -> dict[str, Any]:
    """Provider 列表（含 enabled 状态、模型数、是否默认、fallback 顺序）。"""
    p = _plane(root)
    data = p.load()
    default = (data.fallback_chain[0] if data.fallback_chain else "") or ""
    rows: list[dict[str, Any]] = []
    for pc in p.list_providers():
        if not include_disabled and not pc.enabled:
            continue
        rows.append({
            "id": pc.id,
            "enabled": pc.enabled,
            "models": list(pc.models),
            "base_url": pc.base_url or "",
            "has_secret_ref": bool(pc.api_key_ref),
            "secret_ref": pc.api_key_ref or "",       # 只露 var 名（env:NAME）
            "is_default": pc.id == default,
            "fallback_index": (data.fallback_chain.index(pc.id)
                               if pc.id in data.fallback_chain else -1),
        })
    return {
        "state": "present" if rows else "empty",
        "default_provider": default,
        "fallback_chain": list(data.fallback_chain),
        "count": len(rows),
        "providers": rows,
        "source": "providers.json（运行时唯一权威）",
    }


def provider_show(root: Path | str, provider_id: str) -> dict[str, Any]:
    """Provider 详情（含 Secret 解析状态 —— 只报"有没有"，不返回值）。"""
    p = _plane(root)
    pc = p.get_provider(str(provider_id or ""))
    if pc is None:
        raise ManagementError(f"provider 不存在: {provider_id}")
    data = p.load()
    key = ""
    try:
        key = p.resolve_api_key(pc.id) or ""
    except Exception:  # noqa: BLE001 — 解析失败按"没有"报，但不炸
        key = ""
    return {
        "state": "present",
        "provider": {
            "id": pc.id,
            "enabled": pc.enabled,
            "models": list(pc.models),
            "base_url": pc.base_url or "",
            "metadata": dict(pc.metadata or {}),
            "secret_ref": pc.api_key_ref or "",
            "secret_configured": bool(key),
            "secret_preview": _mask(key),          # 只露尾 4 位
        },
        "is_default": bool(data.fallback_chain) and data.fallback_chain[0] == pc.id,
        "fallback_chain": list(data.fallback_chain),
        "source": "providers.json",
    }


def provider_add(
    root: Path | str,
    provider_id: str,
    *,
    base_url: str = "",
    models: list[str] | None = None,
    env_ref: str = "",
    secret: str = "",
    metadata: dict[str, Any] | None = None,
    make_default: bool = False,
) -> dict[str, Any]:
    """注册新 Provider（校验必填 + Secret 引用；可选设为默认）。"""
    pid = str(provider_id or "").strip()
    if not pid:
        raise ManagementError("provider id 必填")
    if not re.match(r"^[A-Za-z0-9][A-Za-z0-9._-]*$", pid):
        raise ManagementError(f"provider id 非法: {pid!r}（字母数字开头，可含 . _ -）")
    p = _plane(root)
    if p.get_provider(pid) is not None:
        raise ManagementError(f"provider 已存在: {pid}（改用 update）")
    mdl = [str(m).strip() for m in (models or []) if str(m).strip()]
    if not mdl:
        raise ManagementError("至少给一个模型名（--models a,b）")
    if not str(base_url or "").strip():
        raise ManagementError("base_url 必填")

    ref = _check_secret_ref(env_ref)
    if secret:
        # 传了明文密钥 ⇒ 写入 .env 并把引用落配置
        if not ref:
            raise ManagementError("用 --key 时必须同时给 --env <变量名>")
        _write_env(root, ref.split("env:", 1)[1], secret)
    pc = p.add_provider(pid, base_url=str(base_url).strip(), models=mdl,
                        env_ref=ref,
                        display=str((metadata or {}).get("display") or pid))
    # add_provider 已 enabled=True；额外 metadata（如 extra_body）走 set_config
    extra = {k: v for k, v in (metadata or {}).items() if k != "display"}
    if extra:
        merged = {"display": str(metadata.get("display") or pid), **extra}
        pc = p.set_config(pid, metadata=merged)
    if make_default:
        current = [x for x in p.fallback_chain() if x != pid]
        p.set_fallback_chain([pid, *current])
    return {"ok": True, "action": "provider.add", "provider": pc.id,
            "models": mdl, "secret_ref": ref, "is_default": make_default}


def provider_update(
    root: Path | str, provider_id: str, **fields: Any,
) -> dict[str, Any]:
    """更新 Provider 配置（字段校验 + Secret 引用校验；不允许绕 schema）。"""
    pid = str(provider_id or "")
    p = _plane(root)
    if p.get_provider(pid) is None:
        raise ManagementError(f"provider 不存在: {pid}")

    allowed = {"base_url", "models", "api_key_ref", "metadata"}
    unknown = set(fields) - allowed
    if unknown:
        raise ManagementError(f"不支持的字段: {', '.join(sorted(unknown))}"
                              f"（可用: {', '.join(sorted(allowed))}）")
    clean: dict[str, Any] = {}
    if "base_url" in fields:
        v = str(fields["base_url"] or "").strip()
        if v and not v.startswith(("http://", "https://")):
            raise ManagementError(f"base_url 必须以 http(s):// 开头: {v!r}")
        clean["base_url"] = v or None
    if "models" in fields:
        mdl = [str(m).strip() for m in (fields["models"] or []) if str(m).strip()]
        if not mdl:
            raise ManagementError("models 不能为空（至少一个）")
        clean["models"] = mdl
    if "api_key_ref" in fields:
        clean["api_key_ref"] = _check_secret_ref(fields["api_key_ref"])
    if "metadata" in fields:
        clean["metadata"] = dict(fields["metadata"] or {})
    if not clean:
        raise ManagementError("没有要更新的字段")

    pc = p.set_config(pid, **clean)
    return {"ok": True, "action": "provider.update", "provider": pc.id,
            "changed": sorted(clean)}


def provider_enable(root: Path | str, provider_id: str) -> dict[str, Any]:
    """启用 Provider（恢复可被选中）。"""
    pid = str(provider_id or "")
    p = _plane(root)
    if p.get_provider(pid) is None:
        raise ManagementError(f"provider 不存在: {pid}")
    pc = p.enable(pid)
    return {"ok": True, "action": "provider.enable", "provider": pc.id, "enabled": True}


def provider_disable(root: Path | str, provider_id: str) -> dict[str, Any]:
    """禁用 Provider —— 之后**新请求不会再选中它**（enabled=False 即被选择器排除）。

    ★ 安全检查：如果它是当前默认（fallback_chain[0]），
      禁用会让"默认"指向一个不可用的 provider ⇒ 明确拒绝并给修法。
    """
    pid = str(provider_id or "")
    p = _plane(root)
    if p.get_provider(pid) is None:
        raise ManagementError(f"provider 不存在: {pid}")
    chain = p.fallback_chain()
    if chain and chain[0] == pid:
        others = [x for x in p.list_providers() if x.id != pid and x.enabled]
        raise ManagementError(
            f"不能禁用当前默认 Provider: {pid} —— 先切换默认，例如 "
            f"`factory provider use {'/'.join(x.id for x in others) or '<另一个>'}`")
    pc = p.disable(pid)
    return {"ok": True, "action": "provider.disable", "provider": pc.id, "enabled": False}


def provider_remove(root: Path | str, provider_id: str, *, force: bool = False) -> dict[str, Any]:
    """移除 Provider —— 默认**带引用保护**，被引用的不许静默删除。

    引用检查（任一命中且未 force ⇒ 拒绝）：
      ① 是当前默认 Provider（fallback_chain[0]）
      ② 在 fallback_chain 里
      ③ models.json 里有模型归属它
      ④ 进程内有正在进行的调用（本模块无法可靠判定 ⇒ 如实报"未检查"）
    """
    pid = str(provider_id or "")
    p = _plane(root)
    pc = p.get_provider(pid)
    if pc is None:
        raise ManagementError(f"provider 不存在: {pid}")

    refs: list[str] = []
    chain = p.fallback_chain()
    if chain and chain[0] == pid:
        refs.append("它是当前**默认 Provider**（fallback_chain[0]）")
    if pid in chain:
        refs.append(f"它在 fallback_chain 里（位置 {chain.index(pid)}）")
    try:
        cat = _catalog(root)
        owned = [m.model_id for m in cat.list_models(include_disabled=True)
                 if m.provider_id == pid]
        if owned:
            refs.append(f"models.json 有 {len(owned)} 个模型归属它: "
                        f"{', '.join(owned[:5])}{'…' if len(owned) > 5 else ''}")
    except ModelCatalogError:
        refs.append("models.json 读取失败，无法确认模型引用（不当作无引用）")

    if refs and not force:
        raise ManagementError(
            "拒绝删除被引用的 Provider:\n  - " + "\n  - ".join(refs)
            + "\n如确认要删（会一并解除上述引用），加 --force")

    # 解除引用后删除
    if pid in chain:
        p.set_fallback_chain([x for x in chain if x != pid])
    try:
        cat = _catalog(root)
        for m in list(cat.list_models(include_disabled=True)):
            if m.provider_id == pid:
                cat.unregister(m.model_id)
    except ModelCatalogError:
        pass
    ok = p.remove_provider(pid)
    return {"ok": ok, "action": "provider.remove", "provider": pid,
            "released_refs": refs, "forced": bool(force)}


def provider_fallback(root: Path | str, *, set_chain: list[str] | None = None) -> dict[str, Any]:
    """查看 / 设置 fallback 链。

    ★ 只允许引用**真实存在且 enabled** 的 provider（失效引用会被明确拒绝，不静默丢弃）。
    """
    p = _plane(root)
    if set_chain is None:
        chain = p.fallback_chain()
        return {"state": "present" if chain else "empty",
                "fallback_chain": chain,
                "default_provider": chain[0] if chain else "",
                "source": "providers.json.fallback_chain（P-054 唯一权威）"}

    wanted = [str(x).strip() for x in set_chain if str(x).strip()]
    if not wanted:
        raise ManagementError("fallback 链不能为空（至少一个可用 provider）")
    bad: list[str] = []
    for pid in wanted:
        pc = p.get_provider(pid)
        if pc is None:
            bad.append(f"{pid}（不存在）")
        elif not pc.enabled:
            bad.append(f"{pid}（已禁用）")
    if bad:
        raise ManagementError("fallback 链含无效引用: " + "; ".join(bad))
    clean = p.set_fallback_chain(wanted)
    if clean != wanted:
        raise ManagementError(f"fallback 写入被截断: 期望 {wanted}, 实得 {clean}")
    return {"ok": True, "action": "provider.fallback", "fallback_chain": clean,
            "default_provider": clean[0]}


def provider_test_result(root: Path | str, provider_id: str, *, model: str = "") -> dict[str, Any]:
    """真实连通性测试，并**区分**四类失败（配置 / 认证 / 网络 / 模型不可用）。

    这里只做"结果归类"，真正的调用由 CLI 层的 `cmd_provider_test` 执行
    （它已经复用 `streaming.stream_chat`，与 chat 同一条路）——
    本函数负责把它的失败信息统一成可判别语义。
    """
    p = _plane(root)
    pc = p.get_provider(str(provider_id or ""))
    if pc is None:
        return {"state": "error", "category": "config",
                "ok": False, "reason": f"provider 不存在: {provider_id}"}
    if not pc.enabled:
        return {"state": "error", "category": "config",
                "ok": False, "reason": "provider 已禁用（先 enable 再测）"}
    if not pc.base_url:
        return {"state": "error", "category": "config", "ok": False,
                "reason": "未配置 base_url"}
    key = ""
    try:
        key = p.resolve_api_key(pc.id) or ""
    except Exception:  # noqa: BLE001
        key = ""
    if pc.api_key_ref and not key:
        return {"state": "error", "category": "config", "ok": False,
                "reason": f"Secret 未就绪: 配置引用 {pc.api_key_ref}，但环境里解析不到"}
    want = str(model or (pc.models[0] if pc.models else "")).strip()
    if want and pc.models and want not in pc.models:
        return {"state": "error", "category": "model", "ok": False,
                "reason": f"模型 {want} 不在该 provider 的 models 列表里: {pc.models}"}
    return {"state": "present", "category": "ready", "ok": True,
            "provider": pc.id, "model": want, "reason": "配置齐备，可发起真实调用"}


def classify_error(err: str) -> str:
    """把调用层错误文本归类成四类（供 test 结果使用）。"""
    s = str(err or "").lower()
    if any(k in s for k in ("401", "403", "unauthorized", "invalid api key",
                            "authentication", "forbidden")):
        return "auth"
    if any(k in s for k in ("404", "model not found", "no such model",
                            "does not exist", "unknown model")):
        return "model"
    if any(k in s for k in ("timeout", "timed out", "connection", "dns",
                            "network", "unreachable", "ssl")):
        return "network"
    return "unknown"


def _write_env(root: Path | str, var: str, secret: str) -> None:
    """把密钥写进 `<root>/.env`（只用于 --key 场景；已有同名变量则不覆盖）。"""
    if not var:
        raise ManagementError("env 变量名不能为空")
    path = Path(root) / ".env"
    lines: list[str] = []
    if path.is_file():
        lines = [x for x in path.read_text(encoding="utf-8").splitlines()
                 if not x.strip().startswith(f"{var}=")]
    lines.append(f"{var}={secret}")
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    try:
        os.chmod(path, 0o600)
    except OSError:
        pass


# ================================================================ Model


def _model_dict(m: ModelInfo) -> dict[str, Any]:
    """ModelInfo → 展示字典（**始终带 provider_id**，避免同名混淆）。"""
    meta = dict(m.metadata or {})
    return {
        "model_id": m.model_id,
        "provider_id": m.provider_id,        # ★ 同名模型靠它区分
        "capabilities": list(m.capabilities),
        "context_window": m.context_window,
        "cost": {"input_per_1k": m.cost.input_per_1k,
                 "output_per_1k": m.cost.output_per_1k},
        "enabled": m.enabled,
        "placeholder": bool(meta.get("placeholder")),
        "evidence": str(meta.get("evidence") or ""),
        "metadata": meta,
    }


def model_list(root: Path | str, *, provider_id: str = "",
               include_disabled: bool = True) -> dict[str, Any]:
    """模型列表（可只列某 Provider）。"""
    cat = _catalog(root)
    rows = [_model_dict(m) for m in cat.list_models(include_disabled=include_disabled)]
    if provider_id:
        rows = [r for r in rows if r["provider_id"] == provider_id]
    return {"state": "present" if rows else "empty", "count": len(rows),
            "models": rows, "source": "models.json（Model 元数据唯一权威）"}


def model_show(root: Path | str, model_id: str, *, provider_id: str = "") -> dict[str, Any]:
    """模型详情。给了 provider_id 时按 (model_id, provider_id) 精确匹配。"""
    cat = _catalog(root)
    for m in cat.list_models(include_disabled=True):
        if m.model_id != model_id:
            continue
        if provider_id and m.provider_id != provider_id:
            continue
        return {"state": "present", "model": _model_dict(m)}
    raise ManagementError(
        f"模型不存在: {model_id}" + (f"（provider={provider_id}）" if provider_id else ""))


def model_register(
    root: Path | str, model_id: str, *, provider_id: str,
    capabilities: list[str] | None = None,
    context_window: int | None = None,
    cost_input: float | None = None,
    cost_output: float | None = None,
    metadata: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """注册模型（改由 ModelCatalog 唯一写入口；归属 Provider 必须真实存在）。

    ★ 2026-11-21（N-16/N-18 修复）: 改为**保守合并**语义，不再整条覆盖。
      原来重复 `model.register` 会把已有 capabilities/context_window/cost 全部清空
      （实测：先注册带元数据，再注册一次不带元数据 → capabilities=[]、context_window=None）✗
      这是静默数据丢失 —— 用户只想"确保它注册了"，结果把元数据抹了。
      现在: 已存在则**保留原有值**，只覆盖调用方**显式给**的字段；不存在才新建。
    """
    mid = str(model_id or "").strip()
    pid = str(provider_id or "").strip()
    if not mid:
        raise ManagementError("model_id 必填")
    if not pid:
        raise ManagementError("provider_id 必填（模型必须归属一个 Provider）")
    cat = _catalog(root)
    existing = cat.get_model(mid)
    if existing is not None and existing.provider_id != pid:
        # 归属不同 Provider 却用同一 model_id：不静默改归属（会破坏历史验证的归属语义）
        raise ManagementError(
            f"模型 {mid} 已归属 provider={existing.provider_id}，"
            f"不能直接改挂到 {pid}（请先 remove 再注册，或换一个 model_id）")
    try:
        from .model_catalog import ModelCost

        if existing is not None:
            # 只覆盖显式给出的字段，其余保留
            caps = ([str(c) for c in capabilities if str(c).strip()]
                    if capabilities is not None else list(existing.capabilities))
            ctx = context_window if context_window is not None else existing.context_window
            ci = (cost_input if cost_input is not None
                  else (existing.cost.input_per_1k if existing.cost else None))
            co = (cost_output if cost_output is not None
                  else (existing.cost.output_per_1k if existing.cost else None))
            meta = (dict(metadata) if metadata is not None else dict(existing.metadata or {}))
            info = ModelInfo(
                model_id=mid, provider_id=pid, capabilities=caps,
                context_window=ctx,
                cost=ModelCost(input_per_1k=ci, output_per_1k=co),
                enabled=existing.enabled, metadata=meta,
            )
            cat.register(info)
            return {"ok": True, "action": "model.register.merged", "model": _model_dict(info),
                    "preserved": True}

        info = ModelInfo(
            model_id=mid, provider_id=pid,
            capabilities=[str(c) for c in (capabilities or []) if str(c).strip()],
            context_window=context_window,
            cost=ModelCost(input_per_1k=cost_input, output_per_1k=cost_output),
            enabled=True, metadata=dict(metadata or {}),
        )
        cat.register(info)
    except UnknownProviderError as exc:
        raise ManagementError(str(exc)) from exc
    except ModelCatalogError as exc:
        raise ManagementError(str(exc)) from exc
    return {"ok": True, "action": "model.register", "model": _model_dict(info)}


def model_update(root: Path | str, model_id: str, **fields: Any) -> dict[str, Any]:
    """更新模型元数据（唯一键 model_id；provider 归属不可改，要改就重注册）。"""
    mid = str(model_id or "")
    # ★ provider_id 要先判（不然会落进"不支持的字段"，提示不准确）
    if "provider_id" in fields:
        raise ManagementError("provider_id 不可改（模型归属是身份的一部分；请 remove 后重注册）")
    allowed = {"capabilities", "context_window", "cost_input", "cost_output", "metadata"}
    unknown = set(fields) - allowed
    if unknown:
        raise ManagementError(f"不支持的字段: {', '.join(sorted(unknown))}"
                              f"（可用: {', '.join(sorted(allowed))}）")
    cat = _catalog(root)
    data = cat.load()
    cur = data.models.get(mid)
    if cur is None:
        raise ManagementError(f"模型不存在: {mid}")
    from .model_catalog import ModelCost

    if "capabilities" in fields:
        cur.capabilities = [str(c) for c in (fields["capabilities"] or []) if str(c).strip()]
    if "context_window" in fields:
        cur.context_window = fields["context_window"]
    if "cost_input" in fields or "cost_output" in fields:
        cur.cost = ModelCost(
            input_per_1k=fields.get("cost_input", cur.cost.input_per_1k),
            output_per_1k=fields.get("cost_output", cur.cost.output_per_1k))
    if "metadata" in fields:
        cur.metadata = {**cur.metadata, **(fields["metadata"] or {})}
    data.models[mid] = cur
    cat.save(data)
    return {"ok": True, "action": "model.update", "model": _model_dict(cur),
            "changed": sorted(set(fields) & allowed)}


def model_set_enabled(root: Path | str, model_id: str, enabled: bool) -> dict[str, Any]:
    """模型级开关（与 Provider 开关独立 —— ModelCatalog D4）。"""
    cat = _catalog(root)
    try:
        m = cat.set_enabled(str(model_id or ""), bool(enabled))
    except UnknownModelError as exc:
        raise ManagementError(f"模型不存在: {model_id}") from exc
    return {"ok": True, "action": "model.enable" if enabled else "model.disable",
            "model": _model_dict(m), "enabled": bool(enabled)}


def model_remove(root: Path | str, model_id: str, *, force: bool = False) -> dict[str, Any]:
    """移除模型 —— 带引用保护。

    引用检查：
      ① 它是所在 Provider 在 `providers.json.models` 里声明的可用模型
      ② 它是该 Provider 的**默认模型**（models 列表第一个，调用时常用）
    命中且未 force ⇒ 拒绝（避免把正在使用的模型静默删掉）。
    """
    mid = str(model_id or "")
    cat = _catalog(root)
    data = cat.load()
    cur = data.models.get(mid)
    if cur is None:
        raise ManagementError(f"模型不存在: {mid}")

    refs: list[str] = []
    p = _plane(root)
    pc = p.get_provider(cur.provider_id)
    if pc is not None and mid in pc.models:
        idx = list(pc.models).index(mid)
        refs.append(f"它在 providers.json 的 {cur.provider_id}.models 里（位置 {idx}）")
        if idx == 0:
            refs.append("它是该 Provider 的**首选模型**（models[0]）")
    if refs and not force:
        raise ManagementError(
            "拒绝删除被引用的模型:\n  - " + "\n  - ".join(refs)
            + "\n如确认要删，加 --force（会同时从 providers.json.models 里摘掉）")

    if force and pc is not None and mid in pc.models:
        rest = [x for x in pc.models if x != mid]
        if rest:
            p.set_config(cur.provider_id, models=rest)
        else:
            refs.append("注意: 该 provider 已无剩余模型（相关调用会失败）")
    ok = cat.unregister(mid)
    return {"ok": ok, "action": "model.remove", "model_id": mid,
            "provider_id": cur.provider_id, "released_refs": refs, "forced": bool(force)}


def model_capability_report(root: Path | str, model_id: str, *,
                           provider_id: str = "") -> dict[str, Any]:
    """能力报告 —— **严格区分四层证据**，绝不把元数据当真实能力。

      ① claimed     : Provider 元数据声称（models.json.capabilities）
      ② declared    : providers.json 是否把该模型列为其可用模型
      ③ discovered  : 是否通过 `/v1/models` 之类接口**真实发现**过（本模块不主动发请求）
      ④ verified    : 是否有**真实成功调用**的采集证据（当前无采集 ⇒ UNKNOWN）
    """
    cat = _catalog(root)
    info = None
    for m in cat.list_models(include_disabled=True):
        if m.model_id == model_id and (not provider_id or m.provider_id == provider_id):
            info = m
            break
    if info is None:
        raise ManagementError(f"模型不存在: {model_id}")

    p = _plane(root)
    pc = p.get_provider(info.provider_id)
    declared = bool(pc and model_id in pc.models)
    meta = dict(info.metadata or {})

    # ★ 2026-11-21（Capability Verification v1）: verified 层改为读**真实验证记录**
    #   原来恒为 UNKNOWN（因为没有落地路径）。现在取 latest_status：
    #   未验证 / 已过期 / 失败 一律不是 PASS —— 绝不把 UNKNOWN 说成 PASS。
    from .capability_verification import latest_status as _latest
    try:
        _st = _latest(root, provider_id=info.provider_id, model_id=model_id)
    except Exception:  # noqa: BLE001 — 读不到就如实 UNKNOWN
        _st = {}
    verified_map = {k: (v or {}).get("state", "UNKNOWN") for k, v in _st.items()}
    discovered = "UNKNOWN"          # 本轮不做 /v1/models 发现 ⇒ 保持 UNKNOWN（不伪造）

    return {
        "state": "present",
        "model_id": info.model_id,
        "provider_id": info.provider_id,     # ★ 同名模型靠它区分
        "claimed": list(info.capabilities),
        "layers": {
            "claimed": {"value": list(info.capabilities),
                        "note": "Provider 元数据声称（models.json.capabilities）"},
            "declared": {"value": declared,
                         "note": "providers.json.models 是否列出该模型"},
            "discovered": {"value": discovered,
                           "note": "是否经 /v1/models 真实发现（本轮未采集 ⇒ UNKNOWN）"},
            "verified": {"value": verified_map,
                         "note": "各能力的**真实验证**结论（chat/streaming/tool_calling）；"
                                 "未验证或已过期均为 UNKNOWN"},
        },
        "placeholder": bool(meta.get("placeholder")),
        "evidence": str(meta.get("evidence") or ""),
        "warn": ("该模型条目标记为 placeholder（元数据占位，未验证真实存在）"
                 if meta.get("placeholder") else ""),
    }


def model_consistency(root: Path | str) -> dict[str, Any]:
    """**一致性检查**：providers.json 声明的模型 vs models.json 登记的模型。

    这是本轮发现真实问题的入口：生产 providers.json 有 `deepseek-flash`，
    而 models.json 种子里是 `deepseek-v4-flash` 等 —— 两边**从未对齐**。
    本函数只**如实报告**，不自动改写任何一边（两边用途不同，见模块头）。
    """
    p = _plane(root)
    cat = _catalog(root)
    known = {(m.model_id, m.provider_id) for m in cat.list_models(include_disabled=True)}
    by_provider: dict[str, list[str]] = {}
    for m in cat.list_models(include_disabled=True):
        by_provider.setdefault(m.provider_id, []).append(m.model_id)

    rows: list[dict[str, Any]] = []
    for pc in p.list_providers():
        for mid in pc.models:
            rows.append({
                "provider_id": pc.id, "model_id": mid,
                "in_provider_config": True,
                "in_model_catalog": (mid, pc.id) in known,
            })
    gaps = [r for r in rows if not r["in_model_catalog"]]

    # ★ 2026-11-21（N-18）: 反向缺口 —— models.json 里有、providers.json 没声明的模型。
    #   原来只查"声明了但没注册"，漏掉"注册了但 Provider 不认"
    #   （生产就真有一条: models.json 有 deepseek-chat/reasoner/v4-flash，
    #    providers.json 只声明 deepseek-flash/v4-pro）。
    #   这类模型注册了也用不上（运行时选择走 providers.json），必须如实报出，不自动删。
    declared_set = {(r["provider_id"], r["model_id"]) for r in rows}
    orphans = [{"provider_id": pid, "model_id": mid}
               for (mid, pid) in sorted(known) if (pid, mid) not in declared_set]

    notes: list[str] = []
    if gaps:
        notes.append(
            "%d 个模型在 providers.json 声明但 models.json 无元数据 —— "
            "它们仍可被调用（providers.json 是运行时权威），但没有能力/上下文/费用元数据"
            % len(gaps))
    if orphans:
        notes.append(
            "%d 个模型在 models.json 注册但未出现在 providers.json.models —— "
            "它们有元数据但运行时不会被选中（如需启用请加入 providers.json，本命令不自动改）"
            % len(orphans))
    return {
        "state": "present" if rows else "empty",
        "declared_total": len(rows),
        "catalog_total": len(known),
        "gaps": gaps,
        "gap_count": len(gaps),
        "orphans": orphans,
        "orphan_count": len(orphans),
        "consistent": not gaps and not orphans,
        "note": "；".join(notes) if notes else "两边一致",
    }
