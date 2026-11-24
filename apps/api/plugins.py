"""Plugin HTTP API: read-only views plus controlled Kernel writes.

The router is a thin transport adapter over Plugin Kernel public functions.  It
never scans manifests implicitly, executes plugins, modifies the registry file
directly or accepts inline command/environment configuration.
"""

from __future__ import annotations

import logging
import re
import threading
from pathlib import Path
from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field, field_validator

from ai_factory_os.infrastructure.plugins import kernel as K
from apps.api.plugin_manifests import ManifestError, load_manifest, record_matches_manifest
from apps.api.security import (
    Principal,
    current_api_config,
    current_principal,
    current_request_id,
    require_principal_for_route,
)

LOGGER = logging.getLogger("factory.api.plugins")

plugin_router = APIRouter(
    dependencies=[Depends(require_principal_for_route)],
    tags=["plugins"],
)

_SENSITIVE_KEY_PARTS = (
    "token",
    "secret",
    "password",
    "passwd",
    "credential",
    "api_key",
    "apikey",
    "authorization",
    "private_key",
    "access_key",
)
_PATH_TOKEN = re.compile(
    r"(?<![\w:./-])(?:~?/|[A-Za-z]:[\\/])[^\s\"'<>]+"
)
_SECRET_ASSIGNMENT = re.compile(
    r"(?i)\b(token|secret|password|api[_-]?key|authorization)\b\s*[:=]\s*\S+"
)
_SCHEMA_TYPE_VALUES = frozenset({
    "str", "string", "int", "integer", "float", "number", "bool", "boolean",
    "dict", "object", "list", "array", "json", "path",
})
_WRITE_LOCKS: dict[str, threading.RLock] = {}
_WRITE_LOCKS_GUARD = threading.Lock()


class PluginResolveRequest(BaseModel):
    """Deterministic resolution request; never an execution request."""

    capability: str = Field(min_length=1, max_length=256)
    type: str | None = Field(default=None, max_length=64)

    @field_validator("capability")
    @classmethod
    def _capability_must_not_be_blank(cls, value: str) -> str:
        value = value.strip()
        if not value:
            raise ValueError("capability must not be blank")
        return value

    @field_validator("type")
    @classmethod
    def _normalize_type(cls, value: str | None) -> str | None:
        if value is None:
            return None
        value = value.strip()
        return value or None


class PluginRegisterRequest(BaseModel):
    """Register a metadata-only manifest located below this app's root."""

    manifest_path: str = Field(min_length=1, max_length=1024)


def _write_lock(root: Path) -> threading.RLock:
    key = str(root.resolve(strict=False))
    with _WRITE_LOCKS_GUARD:
        lock = _WRITE_LOCKS.get(key)
        if lock is None:
            lock = threading.RLock()
            _WRITE_LOCKS[key] = lock
        return lock


def _audit_context(request: Request, **extra: Any) -> None:
    current = getattr(request.state, "audit_extra", None)
    context = dict(current) if isinstance(current, dict) else {}
    context.update(extra)
    request.state.audit_extra = context


def _fail(
    request: Request,
    code: str,
    status_code: int,
    *,
    plugin_id: str | None = None,
    detail: Any | None = None,
) -> None:
    if plugin_id is not None:
        _audit_context(request, plugin_id=_safe_text(plugin_id))
    request.state.audit_failure_reason = code
    raise HTTPException(status_code=status_code, detail=detail if detail is not None else code)


def _write_plugin_payload(record: dict[str, Any]) -> dict[str, Any]:
    return _plugin_summary(record, _root())


def _root() -> Path:
    root = current_api_config().root
    if root is None:
        raise HTTPException(status_code=503, detail="api_not_configured")
    return root


def _registry_unavailable(exc: Exception) -> HTTPException:
    LOGGER.warning("plugin registry read failed", exc_info=exc)
    return HTTPException(status_code=500, detail="plugin_registry_unavailable")


def _safe_text(value: Any) -> str:
    text = str(value or "")
    text = _PATH_TOKEN.sub("[path omitted]", text)
    return _SECRET_ASSIGNMENT.sub(lambda match: f"{match.group(1)}=[REDACTED]", text)


def _safe_string_list(value: Any) -> list[str]:
    if not isinstance(value, (list, tuple)):
        return []
    return [_safe_text(item) for item in value if isinstance(item, (str, int, float))]


def _configuration_summary(record: dict[str, Any]) -> dict[str, Any]:
    configuration = record.get("configuration")
    if isinstance(configuration, dict):
        return {"configured": bool(configuration), "key_count": len(configuration)}
    if configuration is None:
        return {"configured": False, "key_count": 0}
    return {"configured": True, "key_count": 0}


def _safe_configuration_schema(value: Any) -> dict[str, Any]:
    if not isinstance(value, dict):
        return {}
    result: dict[str, Any] = {}
    for key, item in value.items():
        key_text = str(key)
        normalized = key_text.lower().replace("-", "_")
        if any(part in normalized for part in _SENSITIVE_KEY_PARTS):
            continue
        if isinstance(item, str):
            text = item.strip()
            if text.lower() in _SCHEMA_TYPE_VALUES:
                result[key_text] = text
            elif _PATH_TOKEN.search(text):
                result[key_text] = "[path omitted]"
            else:
                result[key_text] = "[schema value omitted]"
        elif isinstance(item, (int, float, bool)) or item is None:
            result[key_text] = item
        elif isinstance(item, (list, tuple)):
            result[key_text] = [
                type_name for type_name in _safe_string_list(item)
                if type_name.lower() in _SCHEMA_TYPE_VALUES
            ] or ["[schema value omitted]"]
        else:
            result[key_text] = "[structured]"
    return result


def _safe_history(value: Any) -> list[dict[str, Any]]:
    if not isinstance(value, list):
        return []
    result: list[dict[str, Any]] = []
    for entry in value:
        if not isinstance(entry, dict):
            continue
        safe: dict[str, Any] = {
            "from": _safe_text(entry.get("from", "")),
            "to": _safe_text(entry.get("to", "")),
            "at": _safe_text(entry.get("at", "")),
        }
        if entry.get("actor") is not None:
            safe["actor"] = _safe_text(entry.get("actor"))
        if entry.get("note"):
            safe["note"] = _safe_text(entry.get("note"))
        result.append(safe)
    return result


def _require_domain_audit(result: Any, request: Request, *, plugin_id: str = "") -> None:
    """★ RC-03 P1: 领域审计失败时，HTTP 不得返回业务成功。

    Kernel 的 `_audit()` 返回 `{"audited": bool, "reason": str}`。
    写路由拿到结果后**必须**检查：

    · audited=True  → 正常返回 200/201
    · audited=False → 503 `plugin_audit_unavailable`

    为什么用 503 而不是 200/201 + warning：
      写操作的"成功"必须包含"可追溯"。审计写不进去，等于这个变更
      在治理链上不存在 —— 对一个企业级 OS 而言，这比"操作失败"更危险。
      503 是"服务端暂时无法完成该请求"的诚实表达，且明确可重试语义。

    ★ 同时必须让**后续 HTTP request audit** 记录为失败（见 audit_failure_reason），
      否则会出现"领域审计失败 + HTTP 审计 success"的自相矛盾记录。
    """
    if not isinstance(result, dict):
        return
    summary = result.get("audit")
    if not isinstance(summary, dict):
        return
    if summary.get("audited") is False:
        reason = str(summary.get("reason") or "unknown")
        LOGGER.error("domain audit failed for plugin %s: %s", plugin_id, reason)
        _fail(request, "plugin_audit_unavailable", 503,
              plugin_id=plugin_id or None,
              detail={"code": "plugin_audit_unavailable",
                      "message": "变更已生效，但审计写入失败，无法确认可追溯性",
                      "audit_reason": reason})


def _kernel_audit_context(principal: Principal | None = None) -> K.AuditContext:
    """★ RC-03: 从 HTTP 请求上下文构造 Kernel 审计上下文。

    - actor 来自 Bearer 认证的 Principal（真实调用主体）
    - request_id 来自全局中间件 ContextVar（与同一 HTTP 请求的其他审计事件关联）
    - 无 Principal ⇒ 不得伪造用户身份，降级为 system

    这是 **Router 层到治理层** 的唯一桥接点，避免每个路由各写一套。
    """
    p = principal if principal is not None else current_principal()
    if p is None:
        return K.AuditContext.system()
    return K.AuditContext(
        actor_type="user",
        actor_id=p.principal_id,
        request_id=current_request_id(),
        actor_asserted=True,
    )


def _plugin_summary(record: dict[str, Any], root: Path | None = None) -> dict[str, Any]:
    """Plugin 摘要（含**实时**健康结论）。

    ★ RC-02 二期: 原实现返回持久化的 `record["health"]`，而注册时写入的
      是固定 `"OK"` ⇒ list/detail 与 `/health` 长期不一致。
      现在统一经 `K.plugin_health_projection()` 实时计算。
    """
    status = str(record.get("status") or "UNKNOWN")
    live = K.plugin_health_projection(root if root is not None else _root(), record)
    return {
        "plugin_id": _safe_text(record.get("plugin_id")),
        "name": _safe_text(record.get("name")),
        "version": _safe_text(record.get("version")),
        "type": _safe_text(record.get("type")),
        "vendor": _safe_text(record.get("vendor")),
        "description": _safe_text(record.get("description")),
        "capabilities": _safe_string_list(record.get("capabilities")),
        "dependencies": _safe_string_list(record.get("dependencies")),
        "permissions": _safe_string_list(record.get("permissions")),
        "status": status,
        "lifecycle_state": status,
        "registered": status in {"REGISTERED", "ENABLED", "DISABLED", "RETIRED"},
        "enabled": status == "ENABLED",
        "disabled": status == "DISABLED",
        "retired": status == "RETIRED",
        "state_known": status in K.PL_STATES,
        # ★ 实时健康（非持久化快照）
        "health": str(live.get("health") or "UNKNOWN"),
        "health_reason": str(live.get("reason") or ""),
        "health_source": "plugin_kernel_live",
        # 持久化字段不再参与健康判定；若历史记录仍带该键，明确标注为陈旧值
        "persisted_health_stale": record.get("health"),
        "configuration": _configuration_summary(record),
    }


def _plugin_or_404(root: Path, plugin_id: str) -> dict[str, Any]:
    try:
        record = K.get_plugin(root, plugin_id)
    except ValueError as exc:
        raise _registry_unavailable(exc) from exc
    if record is None:
        raise HTTPException(status_code=404, detail="plugin_not_found")
    return record


@plugin_router.get("/api/v1/plugins")
def list_plugins(type: str | None = None) -> dict[str, Any]:
    """List the Kernel's authoritative merged plugin view (no manifest scan)."""

    plugin_type = str(type).strip() if type is not None else None
    try:
        records = K.list_plugins(_root(), type=plugin_type or None)
    except ValueError as exc:
        raise _registry_unavailable(exc) from exc
    root = _root()
    items = [_plugin_summary(record, root) for record in records]
    return {"items": items, "count": len(items)}


@plugin_router.post("/api/v1/plugins")
def register_plugin(
    payload: PluginRegisterRequest,
    request: Request,
    principal: Principal = Depends(require_principal_for_route),  # noqa: B008
) -> JSONResponse:
    """Register one validated metadata-only manifest from this app's root."""

    root = _root()
    try:
        manifest = load_manifest(root, payload.manifest_path)
    except ManifestError as exc:
        _fail(request, exc.code, exc.status_code, plugin_id=exc.plugin_id)

    plugin_id = str(manifest["plugin_id"])
    _audit_context(request, plugin_id=plugin_id)
    with _write_lock(root):
        try:
            existing = K.get_plugin(root, plugin_id)
        except ValueError as exc:
            LOGGER.warning("plugin registration lookup failed", exc_info=exc)
            _fail(request, "plugin_registry_unavailable", 500, plugin_id=plugin_id)

        if existing is not None:
            if not record_matches_manifest(existing, manifest):
                _fail(request, "plugin_already_exists", 409, plugin_id=plugin_id)
            status = str(existing.get("status") or "UNKNOWN")
            _audit_context(request, created=False, idempotent=True, status=status)
            return JSONResponse(
                {
                    "created": False,
                    "idempotent": True,
                    "plugin": _write_plugin_payload(existing),
                },
                status_code=200,
            )

        try:
            register_result = K.register_plugin(
                root,
                plugin_id=plugin_id,
                context=_kernel_audit_context(),
                name=manifest["name"],
                version=manifest["version"],
                type=manifest["type"],
                vendor=manifest["vendor"],
                description=manifest["description"],
                capabilities=manifest["capabilities"],
                dependencies=manifest["dependencies"],
                permissions=manifest["permissions"],
                configuration_schema=manifest["configuration_schema"],
                configuration={},
            )
        except ValueError as exc:
            message = str(exc)
            if "已存在" in message:
                _fail(request, "plugin_already_exists", 409, plugin_id=plugin_id)
            if "未知 plugin type" in message:
                _fail(request, "plugin_type_invalid", 422, plugin_id=plugin_id)
            LOGGER.warning("plugin registration rejected", exc_info=exc)
            _fail(request, "plugin_registration_failed", 500, plugin_id=plugin_id)
        except OSError as exc:
            LOGGER.warning("plugin registration I/O failed", exc_info=exc)
            _fail(request, "plugin_registration_failed", 500, plugin_id=plugin_id)

        # ★ RC-03 P1: 领域审计失败 ⇒ 不得返回 201
        _require_domain_audit(register_result, request, plugin_id=plugin_id)

        try:
            verified = K.get_plugin(root, plugin_id)
        except ValueError as exc:
            LOGGER.warning("plugin registration verification failed", exc_info=exc)
            _fail(request, "plugin_registry_unavailable", 500, plugin_id=plugin_id)
        if verified is None or not record_matches_manifest(verified, manifest):
            rollback_record = verified
            if rollback_record is None:
                try:
                    rollback_record = K.get_plugin(root, plugin_id)
                except Exception:  # noqa: BLE001 — best-effort rollback lookup
                    rollback_record = None
            try:
                if rollback_record is None or rollback_record.get("status") == "REGISTERED":
                    unregister_result = K.unregister_plugin(
                        root, plugin_id, context=_kernel_audit_context())
                    _require_domain_audit(unregister_result, request,
                                          plugin_id=plugin_id)
            except ValueError:
                # No record remains, or the Kernel refuses to remove a non-idle
                # record.  The caller still receives a failed registration.
                pass
            except Exception:
                LOGGER.exception("plugin registration rollback failed plugin=%s", plugin_id)
            _fail(request, "plugin_registration_verification_failed", 500,
                  plugin_id=plugin_id)

        status = str(verified.get("status") or "UNKNOWN")
        _audit_context(request, created=True, idempotent=False, status=status)
        return JSONResponse(
            {
                "created": True,
                "idempotent": False,
                "plugin": _write_plugin_payload(verified),
            },
            status_code=201,
        )


@plugin_router.post("/api/v1/plugins/resolve")
def resolve_plugin(payload: PluginResolveRequest) -> dict[str, Any]:
    """Resolve a capability without executing or mutating a plugin."""

    try:
        result = K.resolve_plugin(
            _root(),
            required_capability=payload.capability,
            type=payload.type,
        )
    except ValueError as exc:
        raise _registry_unavailable(exc) from exc
    return {**result, "executed": False}


def _transition_plugin(
    *,
    request: Request,
    principal: Principal,
    plugin_id: str,
    target: str,
) -> dict[str, Any]:
    root = _root()
    _audit_context(request, plugin_id=_safe_text(plugin_id))
    with _write_lock(root):
        try:
            current = K.get_plugin(root, plugin_id)
        except ValueError as exc:
            LOGGER.warning("plugin lifecycle lookup failed", exc_info=exc)
            _fail(request, "plugin_registry_unavailable", 500, plugin_id=plugin_id)
        if current is None:
            _fail(request, "plugin_not_found", 404, plugin_id=plugin_id)

        current_status = str(current.get("status") or "UNKNOWN")
        if target == "ENABLED" and current_status != target:
            plugin_type = str(current.get("type") or "")
            if plugin_type not in K.PLUGIN_TYPES:
                _fail(request, "plugin_type_incompatible", 409, plugin_id=plugin_id)
            missing: list[str] = []
            not_enabled: list[str] = []
            for dependency in current.get("dependencies") or []:
                try:
                    record = K.get_plugin(root, str(dependency))
                except ValueError as exc:
                    LOGGER.warning("plugin dependency lookup failed", exc_info=exc)
                    _fail(request, "plugin_registry_unavailable", 500, plugin_id=plugin_id)
                if record is None:
                    missing.append(str(dependency))
                elif str(record.get("status") or "") != "ENABLED":
                    not_enabled.append(str(dependency))
            if missing or not_enabled:
                _fail(
                    request,
                    "plugin_dependencies_not_ready",
                    409,
                    plugin_id=plugin_id,
                    detail={
                        "code": "plugin_dependencies_not_ready",
                        "missing": missing,
                        "not_enabled": not_enabled,
                    },
                )

        changed = current_status != target
        # ★ RC-03 P1: 幂等路径不调用 plugin_status，也就没有领域审计可检查，
        #   显式置 None，避免未绑定变量（此前会 NameError → 500）
        status_result: Any = None
        if changed:
            try:
                status_result = K.plugin_status(
                    root,
                    plugin_id,
                    target=target,
                    actor=principal.principal_id,
                    context=_kernel_audit_context(principal),
                )
            except ValueError as exc:
                message = str(exc)
                if "不存在" in message:
                    _fail(request, "plugin_not_found", 404, plugin_id=plugin_id)
                if "非法状态迁移" in message or "未知状态" in message:
                    _fail(request, "plugin_transition_rejected", 409, plugin_id=plugin_id)
                LOGGER.warning("plugin lifecycle transition failed", exc_info=exc)
                _fail(request, "plugin_transition_failed", 500, plugin_id=plugin_id)
            except (OSError, PermissionError) as exc:
                LOGGER.warning("plugin lifecycle write failed", exc_info=exc)
                _fail(request, "plugin_transition_failed", 500, plugin_id=plugin_id)

        # ★ RC-03 P1: 领域审计失败 ⇒ 不得返回 200
        _require_domain_audit(status_result, request, plugin_id=plugin_id)

        try:
            verified = K.get_plugin(root, plugin_id)
        except ValueError as exc:
            LOGGER.warning("plugin lifecycle verification failed", exc_info=exc)
            _fail(request, "plugin_registry_unavailable", 500, plugin_id=plugin_id)
        if verified is None or str(verified.get("status") or "") != target:
            _fail(request, "plugin_transition_verification_failed", 500,
                  plugin_id=plugin_id)

        status = str(verified.get("status") or "UNKNOWN")
        _audit_context(request, changed=changed, status=status)
        return {
            "plugin_id": plugin_id,
            "changed": changed,
            "idempotent": not changed,
            "status": status,
            "plugin": _write_plugin_payload(verified),
        }


@plugin_router.post("/api/v1/plugins/{plugin_id}/enable")
def enable_plugin(
    plugin_id: str,
    request: Request,
    principal: Principal = Depends(require_principal_for_route),  # noqa: B008
) -> dict[str, Any]:
    """Enable an existing plugin via the Kernel lifecycle state machine."""

    return _transition_plugin(
        request=request,
        principal=principal,
        plugin_id=plugin_id,
        target="ENABLED",
    )


@plugin_router.post("/api/v1/plugins/{plugin_id}/disable")
def disable_plugin(
    plugin_id: str,
    request: Request,
    principal: Principal = Depends(require_principal_for_route),  # noqa: B008
) -> dict[str, Any]:
    """Disable an existing plugin without deleting its registry record."""

    return _transition_plugin(
        request=request,
        principal=principal,
        plugin_id=plugin_id,
        target="DISABLED",
    )


@plugin_router.get("/api/v1/plugins/{plugin_id}/status")
def plugin_status(plugin_id: str) -> dict[str, Any]:
    """Return lifecycle status without claiming an unprobed runtime state."""

    root = _root()
    record = _plugin_or_404(root, plugin_id)
    status = str(record.get("status") or "UNKNOWN")
    # ★ RC-02 二期: 健康结论实时计算，不读持久化快照
    live = K.plugin_health_projection(root, record)
    return {
        "plugin_id": _safe_text(record.get("plugin_id")),
        "status": status,
        "lifecycle_state": status,
        "registered": status in {"REGISTERED", "ENABLED", "DISABLED", "RETIRED"},
        "enabled": status == "ENABLED",
        "disabled": status == "DISABLED",
        "retired": status == "RETIRED",
        "state_known": status in K.PL_STATES,
        "health": str(live.get("health") or "UNKNOWN"),
        "health_reason": str(live.get("reason") or ""),
        "health_source": "plugin_kernel_live",
        "persisted_health_stale": record.get("health"),
        "source": "plugin_kernel_registry",
        "runtime": {
            "state": "UNKNOWN",
            "probed": False,
            "reason": "status is a registry read; use the health endpoint",
        },
    }


@plugin_router.get("/api/v1/plugins/{plugin_id}/health")
def plugin_health(plugin_id: str) -> dict[str, Any]:
    """Return Kernel health checks without starting the plugin."""

    root = _root()
    record = _plugin_or_404(root, plugin_id)
    try:
        health = K.plugin_health(root, plugin_id)
    except ValueError as exc:
        raise _registry_unavailable(exc) from exc
    status = str(health.get("status") or record.get("status") or "UNKNOWN")
    return {
        **health,
        "plugin_id": _safe_text(health.get("plugin_id") or plugin_id),
        "type": _safe_text(health.get("type") or record.get("type")),
        "status": status,
        "lifecycle_state": status,
        "enabled": status == "ENABLED",
        "process_started": False,
        "source": "plugin_kernel_health",
    }


@plugin_router.get("/api/v1/plugins/{plugin_id}")
def inspect_plugin(plugin_id: str) -> dict[str, Any]:
    """Return a redacted Plugin Kernel manifest view."""

    record = _plugin_or_404(_root(), plugin_id)
    result = _plugin_summary(record, _root())
    result.update({
        "configuration_schema": _safe_configuration_schema(record.get("configuration_schema")),
        "history": _safe_history(record.get("history")),
        "created_at": _safe_text(record.get("created_at")),
        "updated_at": _safe_text(record.get("updated_at")),
        "source": "plugin_kernel_registry",
    })
    return result
