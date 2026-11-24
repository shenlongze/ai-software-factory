"""src/ai_factory_os/infrastructure/plugins/kernel.py — S31 Everything-is-a-Plugin Foundation.

统一 Plugin Kernel:
- PluginRecord: plugin_id/name/version/type/vendor/capabilities/dependencies/permissions/status/health
- PluginRegistry: register/unregister/get/list/exists/enable/disable/health (SSOT)
- PluginResolver: deterministic (capability → eligible → permission → policy; 非 LLM)
- PluginLifecycle: DISCOVERED→REGISTERED→ENABLED→DISABLED→RETIRED (audit + append-only)
- 真实 Provider Plugin: 把 llm provider 适配成 Production Plugin (deepseek/ollama/anthropic)
- 反硬编码: Core 不修改即可注册第二个 provider 实现

原则:
- Core = Kernel, Plugin = Capability
- Plugin 不得通过自身执行路径修改权限/治理/Core Contract
- 复用 S17 governance 的 permission 边界
"""
from __future__ import annotations

import json
import logging
import os
import tempfile
from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

_LOG = logging.getLogger(__name__)

#: Plugin types
PLUGIN_TYPES = ("agent", "skill", "tool", "mcp", "provider", "model",
                "runtime", "executor", "workflow", "artifact_type", "domain",
                "memory", "retriever", "reranker", "compressor", "evaluator",
                "experimenter", "observer", "repairer", "strategy", "learning",
                "repair", "optimization")

#: Lifecycle
PL_STATES = ("DISCOVERED", "REGISTERED", "ENABLED", "DISABLED", "RETIRED")

#: ★ RC-03: 审计主体类型（与 services/governance/audit/audit_event.ACTOR_TYPES
#: 保持一致 —— 复用现有权威词表，不新建第二套）。延迟导入以免循环依赖。
_ACTOR_TYPES = ("user", "system", "agent", "llm", "tool")
PL_TRANSITIONS = {
    "DISCOVERED": ("REGISTERED", "RETIRED"),
    "REGISTERED": ("ENABLED", "DISABLED", "RETIRED"),
    "ENABLED": ("DISABLED", "RETIRED"),
    "DISABLED": ("ENABLED", "RETIRED"),
    "RETIRED": (),
}

#: 内置 Provider Plugins (真实能力, 与用户新增同构)
BUILTIN_PROVIDER_PLUGINS: dict[str, dict[str, Any]] = {
    "provider.deepseek": {
        "plugin_id": "provider.deepseek", "name": "DeepSeek Provider", "version": "1.0.0",
        "type": "provider", "vendor": "deepseek",
        "description": "DeepSeek LLM provider (OpenAI-compatible)",
        "capabilities": ["llm.complete", "llm.embedding"], "dependencies": [],
        "permissions": ["use_llm"], "configuration_schema": {"base_url": "str", "api_key_env": "str"},
    },
    "provider.ollama": {
        "plugin_id": "provider.ollama", "name": "Ollama Provider", "version": "1.0.0",
        "type": "provider", "vendor": "ollama",
        "description": "Local Ollama LLM provider",
        "capabilities": ["llm.complete"], "dependencies": [],
        "permissions": ["use_llm"], "configuration_schema": {"base_url": "str"},
    },
    "provider.anthropic": {
        "plugin_id": "provider.anthropic", "name": "Anthropic Provider", "version": "1.0.0",
        "type": "provider", "vendor": "anthropic",
        "description": "Anthropic Claude provider",
        "capabilities": ["llm.complete"], "dependencies": [],
        "permissions": ["use_llm"], "configuration_schema": {"api_key_env": "str"},
    },
    "executor.codex": {
        "plugin_id": "executor.codex", "name": "Codex Executor", "version": "1.0.0",
        "type": "executor", "vendor": "openai",
        "description": "Codex CLI external executor (S4 适配)",
        "capabilities": ["execute.code"], "dependencies": [],
        "permissions": ["execute_code"], "configuration_schema": {"binary": "str"},
    },
}

#: 真实 provider 执行器 (适配 llm_gateway, 不硬编码于 Core)
PROVIDER_EXECUTORS: dict[str, Callable[[dict[str, Any]], dict[str, Any]]] = {}


def _now_iso() -> str:
    return datetime.now(UTC).isoformat(timespec="seconds")


def _file(root: Path | str, name: str) -> Path:
    return Path(root) / "ops" / "plugins" / f"{name}.json"


def _load(root: Path | str, name: str) -> list[dict[str, Any]]:
    try:
        d = json.loads(_file(root, name).read_text(encoding="utf-8"))
        return d if isinstance(d, list) else []
    except (OSError, ValueError):
        return []


def _save(root: Path | str, name: str, data: list[dict[str, Any]]) -> None:
    p = _file(root, name)
    p.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=str(p.parent), prefix=".tmp-", suffix=".json")
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=2)
        f.flush()
        os.fsync(f.fileno())
    os.replace(tmp, p)


class AuditContext:
    """★ 审计主体与追踪上下文（RC-03）。

    原实现把 `actor_type="system"` / `actor_id="plugin_kernel"` /
    `trace_id=plugin_id` 三处硬编码，导致：
      · HTTP 调用经 Bearer 认证后，Principal 身份**完全丢失**
      · `request_id` 无法与同一请求的其他审计事件关联
      · 系统后台任务与真实用户调用**无法区分**

    本结构要求调用方**显式**声明主体。缺失时不得伪造用户身份 ——
    默认降级为 `system`，并标记 `actor_asserted=False`，让审计读者知道
    "这是无主体的内部调用"，而不是"plugin_kernel 干的"。

    ★ 不新造 Principal 体系：HTTP 层继续用自己的 `Principal`，
      这里只是 Kernel 侧的**审计投影**（窄结构，无权限语义）。
    """

    __slots__ = (
        "actor_asserted",
        "actor_id",
        "actor_type",
        "project_id",
        "request_id",
        "trace_id",
    )

    def __init__(self, *, actor_type: str = "system", actor_id: str = "",
                 trace_id: str = "", request_id: str = "",
                 project_id: str = "", actor_asserted: bool = False) -> None:
        at = (actor_type or "system").strip().lower()
        if at not in _ACTOR_TYPES:
            at = "system"
            actor_asserted = False
        self.actor_type = at
        self.actor_id = (actor_id or "").strip()
        # 无 actor_id 时不得冒用具体身份；system 是诚实的缺省
        if not self.actor_id:
            self.actor_type = "system"
            self.actor_asserted = False
        else:
            self.actor_asserted = bool(actor_asserted)
        self.trace_id = (trace_id or "").strip()
        self.request_id = (request_id or "").strip()
        self.project_id = (project_id or "").strip()

    @classmethod
    def system(cls, reason: str = "") -> AuditContext:
        """明确的系统调用（后台任务 / 内部维护）。"""
        return cls(actor_type="system", actor_id="plugin_kernel",
                   actor_asserted=True)

    @classmethod
    def from_actor(cls, actor: str | None, *,
                   trace_id: str = "", request_id: str = "",
                   project_id: str = "",
                   actor_type: str = "user") -> AuditContext:
        """从既有 `actor=` 参数构造（向后兼容）。

        ★ 默认 actor="system" 时不能当成 user/system —— 那是内部调用。
          只有调用方显式给出非 "system" 的 actor，才算真实用户主体。
        """
        if not actor or actor == "system":
            return cls.system()
        return cls(actor_type=actor_type, actor_id=actor,
                   trace_id=trace_id, request_id=request_id,
                   project_id=project_id, actor_asserted=True)

    def to_dict(self) -> dict[str, Any]:
        return {"actor_type": self.actor_type, "actor_id": self.actor_id,
                "trace_id": self.trace_id, "request_id": self.request_id,
                "project_id": self.project_id,
                "actor_asserted": self.actor_asserted}


def _resolve_context(payload: dict[str, Any]) -> AuditContext:
    """从 payload 中解析审计上下文。

    支持两种写法（优先级从高到低）：
      1. `payload["context"]` 是 `AuditContext` 实例
      2. `payload["actor"]`（旧式字符串）+ 可选 trace/request_id
    都没有 ⇒ 系统调用。
    """
    ctx = payload.get("context")
    if isinstance(ctx, AuditContext):
        return ctx
    if "actor" in payload:
        return AuditContext.from_actor(
            payload.get("actor"),
            trace_id=str(payload.get("trace_id") or ""),
            request_id=str(payload.get("request_id") or ""),
            project_id=str(payload.get("project_id") or ""),
            actor_type=str(payload.get("actor_type") or "user"),
        )
    return AuditContext.system()


def _stable_payload(payload: dict[str, Any]) -> dict[str, Any]:
    """★ RC-03 P3: 把 payload 序列化成**稳定可读结构**。

    原实现直接 `evidence=[payload]`，而 payload 里可能含 `AuditContext` 实例，
    落盘后变成 `<... object at 0x761c4fa5ade0>` —— 既是内存地址，又毫无信息量，
    且每次运行都不同（不可比对、不可复现）。

    规则：AuditContext → dict；其他不可 JSON 化的值 → 字符串化，但**不得**保留
    默认 `repr` 的地址形式。
    """
    out: dict[str, Any] = {}
    for k, v in payload.items():
        if isinstance(v, AuditContext):
            out[k] = v.to_dict()
        elif isinstance(v, (str, int, float, bool)) or v is None:
            out[k] = v
        elif isinstance(v, (list, tuple)):
            out[k] = [str(x) if not isinstance(x, (str, int, float, bool)) else x
                      for x in v]
        elif isinstance(v, dict):
            out[k] = v
        else:
            # 兜底：不用 repr（可能含地址），只用类型名 + str
            out[k] = f"<{type(v).__name__}>"
    return out


def _resolve_trace(ctx: AuditContext, target: str) -> tuple[str, str]:
    """★ RC-03 P2: trace 生成顺序。

    1. 显式 trace（调用方给出）
    2. request_id
    3. 现有 trace_context（ContextVar，同线程/同请求已有 trace）
    4. 新生成 trace

    ★ 任何路径都**禁止**用 plugin_id 冒充 trace_id。
      原实现 `ctx.trace_id or ctx.request_id or target` 把插件 ID 写进 trace，
      导致"同一 trace"是假关联（一个插件所有历史事件共享同一 trace）。
    """
    if ctx.trace_id:
        return ctx.trace_id, "explicit"
    if ctx.request_id:
        return ctx.request_id, "request_id"
    try:
        from ai_factory_os.services.governance.audit.trace_context import (
            get_trace_id,
            new_trace_id,
        )

        existing = get_trace_id()
        if existing:
            return existing, "trace_context"
        return new_trace_id(), "generated"
    except Exception:  # noqa: BLE001 — trace 模块不可用时自行生成，仍不退回 plugin_id
        import uuid

        return f"plugin-audit-{uuid.uuid4().hex}", "generated"


def _audit(root: Path | str, event_type: str, payload: dict[str, Any]) -> dict[str, Any]:
    """写一条 Plugin 审计事件。

    ★ 2026-11-22（T2-A / P-080）: 修导入路径。
      原实现 `from .audit.audit_event import ...` 解析到
      `infrastructure/plugins/audit/` —— **该目录不存在** ⇒ ImportError，
      又被本函数的 `except Exception: pass` 吞掉 ⇒ **Plugin 审计从未真正写入过**。
      真实位置是 `services/governance/audit/`。

    ★ 2026-11-23（RC-03）:
      · actor / trace / request_id 从硬编码改为**调用方显式传入**（见 AuditContext）
      · 不再无条件写 `result={"ok": True}` —— 现在如实反映审计**本身**是否写入
      · 返回审计结果摘要

    ★ 2026-11-23（RC-03 最终修复）:
      · P2: trace 顺序 explicit → request_id → trace_context → 新生成，**禁止 plugin_id 冒充**
      · P3: evidence 序列化为稳定结构，杜绝 `<object at 0x...>` 落盘

    返回：
      {"audited": bool, "reason": str, "context": {...}, "file": str, "trace_id": str}
    """
    ctx = _resolve_context(payload)
    target = str(payload.get("plugin_id") or "")
    audit_file = str(Path(root) / "audit" / "audit_events.json")
    trace_id, trace_source = _resolve_trace(ctx, target)
    evidence_payload = _stable_payload(payload)

    try:
        from ai_factory_os.services.governance.audit.audit_event import AuditEvent
        from ai_factory_os.services.governance.audit.audit_store import AuditStore

        store = AuditStore(workspace=None, file=audit_file)
        ev = AuditEvent.create(
            event_type,
            trace_id=trace_id,
            correlation_id=ctx.request_id,
            project_id=ctx.project_id,
            actor_type=ctx.actor_type, actor_id=ctx.actor_id,
            action=f"plugin.{event_type.lower()}",
            source="plugin_kernel",
            decision="allow",
            decision_reason=str(payload.get("note") or ""),
            evidence=[evidence_payload],
            result={"ok": True},   # ← 这条事件本身确实写成了（见 except 分支）
            metadata={
                "plugin": evidence_payload,
                "audit_context": ctx.to_dict(),
                "request_id": ctx.request_id,
                "actor_asserted": ctx.actor_asserted,
                "trace_source": trace_source,
            },
        )
        store.append(ev)
        return {"audited": True, "reason": "", "context": ctx.to_dict(),
                "file": audit_file, "trace_id": trace_id}
    except Exception as exc:  # noqa: BLE001 — 不阻断业务，但**必须可见**
        _LOG.warning("plugin kernel: 审计写入失败 (%s): %s", event_type, exc,
                     exc_info=True)
        # ★ 不伪装成功：返回失败摘要，由调用方决定如何暴露
        return {"audited": False, "reason": f"{type(exc).__name__}: {exc}",
                "context": ctx.to_dict(), "file": audit_file, "trace_id": trace_id}


def _next_state(current: str, target: str) -> str:
    if target not in PL_STATES:
        raise ValueError(f"未知状态: {target}")
    if target == current:
        return target
    if target not in PL_TRANSITIONS.get(current, ()):
        raise ValueError(f"非法状态迁移: {current} → {target}")
    return target


# ------------------------------------------------------------------ Registry

def bootstrap(root: Path | str) -> None:
    """内置 Plugins 注册 (DISCOVERED → REGISTERED, 不自动 ENABLE 除默认)。

    ★ **写盘** —— 仅在写操作或显式初始化时调用。
      只读查询请用 `_read_registry()`（不落盘）。
    """
    data = _load(root, "plugins")
    existing = {p["plugin_id"] for p in data}
    for pid, spec in BUILTIN_PROVIDER_PLUGINS.items():
        if pid not in existing:
            data.append(_builtin_record(pid, spec))
    _save(root, "plugins", data)


def _builtin_record(pid: str, spec: dict[str, Any]) -> dict[str, Any]:
    """内置插件记录的**唯一构造函数**（bootstrap 与只读视图共用，避免两份逻辑）。"""
    now = _now_iso()
    rec = {"plugin_id": pid, "name": spec["name"], "version": spec["version"],
           "type": spec["type"], "vendor": spec["vendor"],
           "description": spec["description"], "capabilities": spec["capabilities"],
           "dependencies": spec["dependencies"], "permissions": spec["permissions"],
           "configuration_schema": spec["configuration_schema"],
           "status": "ENABLED" if pid in ("provider.deepseek", "executor.codex") else "REGISTERED",
           # ★ RC-02 二期: 不再持久化 health 快照。健康是实时结论，
           #   由 plugin_health() 计算；持久化 "OK" 会变成永不更新的假事实。
           "history": [], "created_at": now, "updated_at": now}
    rec["history"].append({"from": "DISCOVERED", "to": rec["status"], "at": now,
                           "note": "bootstrap"})
    return rec


def _read_registry(root: Path | str) -> list[dict[str, Any]]:
    """★ 2026-11-22（T2-A / P-079）: **只读**注册表视图 —— 绝不写盘。

    原来 list / get / status / resolve 全部调用 `bootstrap()`，
    而 `bootstrap()` 无条件 `_save()` ⇒ 每次只读查询都重写 plugins.json
    （内容相同但 mtime 变化，且空 root 会凭空创建目录与文件）✗

    语义：内置插件 + 磁盘记录 的**合并视图**
      · 磁盘没有该插件 → 用内置定义**在内存里**补上（不落盘）
      · 磁盘有同名记录 → 以磁盘为准（保留用户改过的 status/history）
      · 目录/文件不存在 → 只返回内置视图（空目录仍能正常查询）
      · 文件内容损坏 → 抛错（不静默当空，见 `_load_strict`）
    """
    data = _load_strict(root, "plugins")
    existing = {p.get("plugin_id") for p in data}
    merged = list(data)
    for pid, spec in BUILTIN_PROVIDER_PLUGINS.items():
        if pid not in existing:
            merged.append(_builtin_record(pid, spec))
    return merged


def _load_strict(root: Path | str, name: str) -> list[dict[str, Any]]:
    """读注册表；**文件不存在 = 空**，但**内容非法 = 抛错**（不伪造空结果）。"""
    p = _file(root, name)
    if not p.exists():
        return []
    raw = p.read_text(encoding="utf-8")
    try:
        d = json.loads(raw)
    except ValueError as exc:
        raise ValueError(f"Plugin 注册表损坏（不是合法 JSON）: {p}") from exc
    if not isinstance(d, list):
        raise ValueError(f"Plugin 注册表损坏（顶层应是数组）: {p}")
    for i, rec in enumerate(d):
        if not isinstance(rec, dict) or "plugin_id" not in rec:
            raise ValueError(f"Plugin 注册表第 {i} 条记录非法（缺 plugin_id）: {p}")
    return d


#: ★ 投放目录（放下即用）: `<root>/ops/plugins/manifests/*.json` —— 每个文件一个插件清单。
MANIFEST_DIRNAME = "manifests"


def manifest_dir(root: Path | str) -> Path:
    """插件清单投放目录路径（★ 只算路径，**不创建**）。

    ★ 2026-11-22（T2-A / P-079）: 原来这里 `mkdir(parents=True, exist_ok=True)`，
      导致只读命令 `plugin list` 也会凭空造出 `ops/plugins/manifests/` ✗
      改为纯路径计算；需要写清单时由调用方自己 mkdir。
    """
    return Path(root) / "ops" / "plugins" / MANIFEST_DIRNAME


def ensure_manifest_dir(root: Path | str) -> Path:
    """创建并返回投放目录（**写操作/显式初始化**专用）。"""
    d = manifest_dir(root)
    d.mkdir(parents=True, exist_ok=True)
    return d


def scan_manifests(root: Path | str) -> dict[str, Any]:
    """★ 放下即用: 扫投放目录里的清单 ⇒ 自动注册（DISCOVERED → REGISTERED）。

    为什么需要它（产品定义第 3 条「基座 + 一切插件」）: 原来插件注册表**硬编码在代码里**
      （BUILTIN_PROVIDER_PLUGINS）⇒ 加一个插件必须改核心代码 ⇒ "一切插件"只是口号。
    约定（放进去就生效）: 每个 `.json` 一个清单, **必填** `plugin_id` / `type`;
      可选 name/version/vendor/description/capabilities/dependencies/permissions/implementation。
      已注册的跳过（幂等）; 坏清单/坏 JSON **收进 errors 报出去**（绝不静默跳过）。
    返回: {"registered": [id...], "skipped": [id...], "errors": ["文件: 原因", ...]}
    """
    registered: list[str] = []
    skipped: list[str] = []
    errors: list[str] = []
    d = manifest_dir(root)
    if not d.is_dir():
        # ★ 投放目录不存在 ⇒ 没有清单可扫（**不创建目录**，只读安全）
        return {"registered": registered, "skipped": skipped, "errors": errors}
    for f in sorted(d.glob("*.json")):
        try:
            spec = json.loads(f.read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            errors.append(f"{f.name}: JSON 读不了（{type(exc).__name__}）")
            continue
        if not isinstance(spec, dict):
            errors.append(f"{f.name}: 清单必须是对象（一个插件一个文件）")
            continue
        pid = str(spec.get("plugin_id") or "").strip()
        ptype = str(spec.get("type") or "").strip()
        if not pid or not ptype:
            errors.append(f"{f.name}: 缺必填字段（plugin_id / type 都要）")
            continue
        if ptype not in PLUGIN_TYPES:
            errors.append(f"{f.name}: 未知 type {ptype!r}（合法: {', '.join(PLUGIN_TYPES)}）")
            continue
        existing = {p["plugin_id"] for p in _read_registry(root)}
        if pid in existing:
            skipped.append(pid)
            continue
        try:
            register_plugin(root, plugin_id=pid, name=str(spec.get("name") or pid),
                            version=str(spec.get("version") or "0.0.0"), type=ptype,
                            vendor=str(spec.get("vendor") or ""),
                            description=str(spec.get("description") or ""),
                            capabilities=[str(x) for x in (spec.get("capabilities") or [])],
                            dependencies=[str(x) for x in (spec.get("dependencies") or [])],
                            permissions=[str(x) for x in (spec.get("permissions") or [])],
                            configuration_schema=spec.get("configuration_schema") or {},
                            configuration=spec.get("configuration") or {})
            registered.append(pid)
        except Exception as exc:  # noqa: BLE001 — 单个坏清单不影响其它
            errors.append(f"{f.name}: 注册失败 {type(exc).__name__}: {str(exc)[:60]}")
    return {"registered": registered, "skipped": skipped, "errors": errors}


def register_plugin(root: Path | str, *, plugin_id: str, name: str, version: str,
                    type: str, vendor: str = "", description: str = "",
                    context: AuditContext | None = None,
                    capabilities: list[str] | None = None,
                    dependencies: list[str] | None = None,
                    permissions: list[str] | None = None,
                    configuration_schema: dict[str, Any] | None = None,
                    configuration: dict[str, Any] | None = None) -> dict[str, Any]:
    """注册 Plugin (DISCOVERED → REGISTERED)。

    ★ 2026-11-22（T2-B-03）: 增加 `configuration` —— 插件**实值配置**。
      `configuration_schema` 描述"有哪些字段"，`configuration` 存"字段是什么值"。
      MCP Server 类插件靠它拿到 `command`/`args`/`allowed_dirs`/`timeout`。
      无实值配置的插件此字段为空 dict（向后兼容，历史记录不变）。
    """
    if type not in PLUGIN_TYPES:
        raise ValueError(f"未知 plugin type: {type}")
    bootstrap(root)
    data = _load(root, "plugins")
    if any(p["plugin_id"] == plugin_id for p in data):
        raise ValueError(f"Plugin 已存在: {plugin_id}")
    rec = {"plugin_id": plugin_id, "name": name, "version": version, "type": type,
           "vendor": vendor, "description": description,
           "capabilities": list(capabilities or []), "dependencies": list(dependencies or []),
           "permissions": list(permissions or []),
           "configuration_schema": configuration_schema or {},
           "configuration": dict(configuration or {}),
           # ★ RC-02 二期: 不持久化 health 快照（同上）
           "status": "REGISTERED", "history": [],
           "created_at": _now_iso(), "updated_at": _now_iso()}
    rec["history"].append({"from": "DISCOVERED", "to": "REGISTERED", "at": _now_iso(),
                           "note": "register"})
    data.append(rec)
    _save(root, "plugins", data)
    audit = _audit(root, "PLUGIN_REGISTERED",
                   {"plugin_id": plugin_id, "type": type,
                    "context": context or AuditContext.system()})
    # ★ RC-03: 审计结果随返回值暴露（不写入持久化记录），
    #   调用方可据此判断"业务成功但审计失败"，而不是被伪装成完全成功。
    return {**rec, "audit": audit}


def unregister_plugin(root: Path | str, plugin_id: str,
                      *, context: AuditContext | None = None) -> dict[str, Any]:
    """注销 (仅 RETIRED 或 REGISTERED/DISABLED)。"""
    data = _load(root, "plugins")
    for p in data:
        if p["plugin_id"] == plugin_id:
            if p["status"] == "ENABLED":
                raise ValueError(f"Plugin 启用中不可注销: {plugin_id} (先 disable)")
            data.remove(p)
            _save(root, "plugins", data)
            audit = _audit(root, "PLUGIN_UNREGISTERED",
                           {"plugin_id": plugin_id,
                            "context": context or AuditContext.system()})
            return {"plugin_id": plugin_id, "status": "UNREGISTERED",
                    "audit": audit}
    raise ValueError(f"Plugin 不存在: {plugin_id}")


def update_plugin_configuration(
    root: Path | str,
    plugin_id: str,
    *,
    version: str | None = None,
    configuration: dict[str, Any] | None = None,
    configuration_schema: dict[str, Any] | None = None,
    actor: str = "system",
    context: AuditContext | None = None,
    note: str = "configuration update",
) -> dict[str, Any]:
    """Update an existing plugin's runtime configuration without changing its state.

    MCP installation/update uses this instead of editing ``plugins.json``
    directly.  The record remains the single Plugin Kernel source of truth;
    installation evidence is kept separately and only references ``plugin_id``.
    """
    if configuration is not None and not isinstance(configuration, dict):
        raise ValueError("configuration 必须是对象")
    if configuration_schema is not None and not isinstance(configuration_schema, dict):
        raise ValueError("configuration_schema 必须是对象")

    bootstrap(root)
    data = _load(root, "plugins")
    for p in data:
        if p["plugin_id"] != plugin_id:
            continue
        if p.get("status") == "RETIRED":
            raise ValueError(f"Plugin 已退役，不可更新配置: {plugin_id}")
        if version is not None:
            p["version"] = str(version)
        if configuration is not None:
            p["configuration"] = dict(configuration)
        if configuration_schema is not None:
            p["configuration_schema"] = dict(configuration_schema)
        p["updated_at"] = _now_iso()
        p.setdefault("history", []).append({
            "from": p.get("status"),
            "to": p.get("status"),
            "at": _now_iso(),
            "actor": actor,
            "note": note,
        })
        _save(root, "plugins", data)
        audit = _audit(root, "PLUGIN_CONFIGURATION_UPDATED", {
            "plugin_id": plugin_id,
            "actor": actor,
            "context": context or AuditContext.from_actor(actor),
            "version": p.get("version"),
            "note": note,
        })
        # ★ RC-03 P1-4: 不得丢弃审计结果，交由调用方判断
        return {**p, "audit": audit}
    raise ValueError(f"Plugin 不存在: {plugin_id}")


def get_plugin(root: Path | str, plugin_id: str) -> dict[str, Any] | None:
    """按 id 取插件（★ 只读，不落盘）。"""
    for p in _read_registry(root):
        if p["plugin_id"] == plugin_id:
            return p
    return None


def list_plugins(root: Path | str, *, type: str | None = None) -> list[dict[str, Any]]:
    """列插件（★ 只读，不落盘）。"""
    data = _read_registry(root)
    if type:
        data = [p for p in data if p["type"] == type]
    return data


def plugin_status(root: Path | str, plugin_id: str, *, target: str,
                  actor: str = "system",
                  context: AuditContext | None = None) -> dict[str, Any]:
    """Lifecycle 迁移 (enable/disable/retire; audit + 非法迁移拒绝)。"""
    bootstrap(root)
    data = _load(root, "plugins")
    for p in data:
        if p["plugin_id"] == plugin_id:
            new = _next_state(p["status"], target)
            p["history"].append({"from": p["status"], "to": new, "at": _now_iso(),
                                 "actor": actor, "note": "status change"})
            p["status"] = new
            p["updated_at"] = _now_iso()
            _save(root, "plugins", data)
            ctx = context or AuditContext.from_actor(actor)
            audit = _audit(root, "PLUGIN_STATUS_CHANGED",
                           {"plugin_id": plugin_id, "from": p["history"][-2]["from"],
                            "to": new, "actor": actor, "context": ctx})
            return {**p, "audit": audit}
    raise ValueError(f"Plugin 不存在: {plugin_id}")


def plugin_health_projection(root: Path | str, record: dict[str, Any]) -> dict[str, Any]:
    """★ 统一的健康投影（RC-02 第二阶段）：供 list / detail / status / health 共用。

    ★ 2026-11-23: 原先 list/detail/status 各自读持久化的 `record["health"]`，
      而注册时写死 `"health": "OK"` ⇒ 同一插件在 `/health` 报 NOT_RUNNING，
      在 list/detail/status 仍报 OK（端到端不一致，Codex 独立复核发现）。

    现在所有入口都经本函数**实时计算**，不再读持久化快照。
    调用方不得缓存或持久化它的返回值。
    """
    pid = str(record.get("plugin_id") or "")
    if not pid:
        return {"health": "UNKNOWN", "reason": "记录缺 plugin_id"}
    try:
        return plugin_health(root, pid)
    except ValueError:
        return {"health": "UNKNOWN", "reason": "Plugin 记录不存在"}


def plugin_health(root: Path | str, plugin_id: str) -> dict[str, Any]:
    """Plugin health —— ★ 区分四个**互相独立**的维度（RC-02）。

    | 维度 | 字段 | 含义 |
    |---|---|---|
    | 生命周期 | `lifecycle_state` / `status` | Kernel 治理状态（REGISTERED/ENABLED/...） |
    | 执行能力 | `executor` | 是否注册了真实执行器 |
    | 依赖 | `dependencies_ok` | 声明的依赖是否都存在 |
    | 健康结论 | `health` | 上面三者 + 领域探测的**综合判定** |

    ★ 2026-11-23（RC-02）: 原实现 `type in ("agent","skill","tool","model")`
      直接返回 OK —— 这等于「类型名 ⇒ 健康」，既不看生命周期、也不看是否
      真能执行。实测 REGISTERED + 无执行器也报 OK（health 假阳性）。

    ★ 现在：
      · `REGISTERED` **绝不**等同于 `HEALTHY`
      · `ENABLED`   **绝不**等同于 `HEALTHY`（ENABLED 只表示允许执行）
      · 无真实健康检查能力的类型，返回 `NOT_SUPPORTED`，不伪造 OK
      · 依赖缺失优先报 `DEPENDENCY_MISSING`（比 NO_EXECUTOR 更根本）

    领域健康语义不被抹平：
      · MCP 有自己的 `MCPAdapter.health()`（进程 + tools/list 真实探测），
        本函数**不替代**它，只报告 Kernel 侧能确认的事实。
      · Agent / Skill / Tool / Model 的**业务**健康由各自领域判定；
        Kernel 不做跨域探测，如实返回 NOT_SUPPORTED。
    """
    p = get_plugin(root, plugin_id)
    if p is None:
        raise ValueError(f"Plugin 不存在: {plugin_id}")

    ptype = str(p["type"])
    status = str(p["status"])

    # ---- 维度 1：依赖 ----
    deps = list(p.get("dependencies") or [])
    missing_deps = [d for d in deps if get_plugin(root, d) is None]
    dependencies_ok = not missing_deps

    # ---- 维度 2：执行器 ----
    has_executor = plugin_id in PROVIDER_EXECUTORS

    # ---- 维度 3：生命周期是否允许执行 ----
    lifecycle_allows = status == "ENABLED"

    # ---- 维度 4：领域探测（仅 MCP 由领域层提供）----
    #   Kernel 不跨域探测；MCP 的健康由 MCPAdapter.health() 负责，
    #   调用方需另行查询，此处不重复实现、也不臆断。
    domain_probe_supported = False
    domain_note = (
        "kernel 不做跨域健康探测；"
        + ("MCP 健康请查 MCPAdapter.health()" if ptype == "mcp"
           else f"{ptype} 健康由该领域自行判定")
    )

    # ---- 综合判定（失败的说明优先于成功）----
    if not dependencies_ok:
        health, reason = "DEPENDENCY_MISSING", (
            f"依赖缺失: {', '.join(missing_deps)}")
    elif status == "FAILED":
        health, reason = "FAILED", "Plugin 生命周期状态为 FAILED"
    elif not lifecycle_allows:
        # REGISTERED / DISABLED / 其他未启用状态：可执行性未知，不得报 OK
        health, reason = "NOT_RUNNING", (
            f"Plugin 生命周期状态为 {status}，未启用；"
            f"是否可执行需先 enable 并（如有运行时）启动后再判定")
    elif has_executor:
        health, reason = "OK", "已启用且存在真实执行器"
    else:
        # ★ 核心修正：无执行器 ⇒ 不报 OK。ENABLED 只表示允许执行，不代表已有能力。
        health, reason = "NOT_SUPPORTED", (
            f"已启用但无真实执行器；{ptype} 类型的健康由该领域判定，"
            f"Kernel 无法确认其可用性")

    return {
        "plugin_id": plugin_id,
        "type": ptype,
        # 生命周期（与 health 分离，调用方不得互相推导）
        "status": status,
        "lifecycle_state": status,
        "enabled": lifecycle_allows,
        # 能力与依赖
        "executor": "REGISTERED" if has_executor else "NONE",
        "dependencies_ok": dependencies_ok,
        "missing_dependencies": missing_deps,
        # 健康结论
        "health": health,
        "reason": reason,
        "domain_probe_supported": domain_probe_supported,
        "domain_note": domain_note,
        "checked_at": _now_iso(),
    }


# ------------------------------------------------------------------ 执行器注册 (真实执行, 非 mock)

def register_executor(plugin_id: str, executor: Callable[[dict[str, Any]], dict[str, Any]]) -> None:
    """注册 Plugin 的真实执行器 (Core 不修改即可增加新实现)。"""
    PROVIDER_EXECUTORS[plugin_id] = executor


def execute_plugin(root: Path | str, plugin_id: str, *, input: dict[str, Any],
                   actor: str = "system",
                   context: AuditContext | None = None) -> dict[str, Any]:
    """Plugin 执行 (ENABLED + 权限检查 + 真实执行器)。"""
    p = get_plugin(root, plugin_id)
    if p is None:
        raise ValueError(f"Plugin 不存在: {plugin_id}")
    if p["status"] != "ENABLED":
        raise PermissionError(f"Plugin 未启用 (status={p['status']}): {plugin_id}")
    # 权限检查 (复用 S17 边界: 不能自提升)
    for perm in p["permissions"]:
        if perm == "self_elevate":
            raise PermissionError(f"Plugin 禁止自提升权限: {plugin_id}")
    executor = PROVIDER_EXECUTORS.get(plugin_id)
    if executor is None:
        raise ValueError(f"Plugin 无执行器: {plugin_id} (type={p['type']} 元数据插件)")
    result = executor(input)
    audit = _audit(root, "PLUGIN_EXECUTED", {"plugin_id": plugin_id, "actor": actor,
                                             "context": context or AuditContext.from_actor(actor),
                                             "result": result.get("ok")})
    # ★ RC-03 P1-4: 执行审计结果必须随返回值暴露，不得丢弃
    return {"plugin_id": plugin_id, "ok": result.get("ok", False),
            "result": result.get("result"), "evidence": result.get("evidence", []),
            "audit": audit}


# ------------------------------------------------------------------ Resolution (deterministic)

def resolve_plugin(root: Path | str, *, required_capability: str,
                   type: str | None = None) -> dict[str, Any]:
    """确定性 Resolution: capability → eligible → permission → policy → 首个 ENABLED。

    非 LLM (测试断言)。
    """
    eligible = [p for p in _read_registry(root)
                if required_capability in p["capabilities"]
                and p["status"] == "ENABLED"]
    if type:
        eligible = [p for p in eligible if p["type"] == type]
    if not eligible:
        return {"resolved": False, "reason": f"无 ENABLED plugin 具备 capability: {required_capability}"}
    # permission: 默认 use_llm/execute_code 可解析 (非 self_elevate)
    for p in eligible:
        if any(perm == "self_elevate" for perm in p["permissions"]):
            continue
        return {"resolved": True, "plugin_id": p["plugin_id"], "type": p["type"],
                "capability": required_capability,
                "reason": "deterministic resolution (capability match + ENABLED + permission)"}
    return {"resolved": False, "reason": "无满足 permission 的 plugin"}


def plugin_lineage(root: Path | str, plugin_id: str) -> dict[str, Any]:
    """Plugin 生命周期 lineage (append-only)。"""
    p = get_plugin(root, plugin_id)
    if p is None:
        raise ValueError(f"Plugin 不存在: {plugin_id}")
    return {"plugin_id": plugin_id, "type": p["type"], "status": p["status"],
            "capabilities": p["capabilities"], "dependencies": p["dependencies"],
            "history": p["history"]}
