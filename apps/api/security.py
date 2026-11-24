"""Factory HTTP API security primitives.

This module owns the minimum security contract for the current FastAPI surface:

- explicit app-level runtime config (data root + bearer credentials);
- local bearer-token authentication with constant-time comparison;
- centralized, deny-by-default HTTP authorization;
- per-request trace/audit using the existing governance AuditStore.

Secrets are never logged.  File-based credentials store SHA-256 token digests,
not plaintext tokens.  A missing/invalid auth configuration fails closed.
"""

import hashlib
import hmac
import json
import logging
import os
import re
import stat
import threading
from collections.abc import Mapping
from contextvars import ContextVar
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from fastapi import Depends, HTTPException, Request
from fastapi.responses import JSONResponse
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer

from ai_factory_os.services.governance.audit.audit_event import AuditEvent
from ai_factory_os.services.governance.audit.audit_store import AuditStore
from ai_factory_os.services.governance.audit.trace_context import trace_context

LOGGER = logging.getLogger("factory.api.security")

TOKEN_ENV = "FACTORY_API_TOKEN"
PRINCIPAL_ENV = "FACTORY_API_PRINCIPAL_ID"
PERMISSIONS_ENV = "FACTORY_API_PERMISSIONS"
TOKEN_EXPIRES_ENV = "FACTORY_API_TOKEN_EXPIRES_AT"
AUTH_FILE_ENV = "FACTORY_API_AUTH_FILE"
DEFAULT_AUTH_RELATIVE = Path("api") / "auth.json"

MIN_TOKEN_LENGTH = 32
_HEX_SHA256 = re.compile(r"^[0-9a-f]{64}$")
_REQUEST_ID = re.compile(r"^[A-Za-z0-9._-]{8,128}$")

PUBLIC_PATHS = frozenset({
    "/api/health",
    "/openapi.json",
    "/docs",
    "/docs/oauth2-redirect",
    "/redoc",
})

bearer_scheme = HTTPBearer(auto_error=False, scheme_name="FactoryBearer")


def require_principal_for_route(
    request: Request,
    credentials: HTTPAuthorizationCredentials | None = Depends(bearer_scheme),
) -> "Principal":
    """OpenAPI-visible guard and defence-in-depth for protected routers.

    Authentication itself is centralized in the middleware so that unknown
    ``/api/*`` paths are also fail-closed.  This dependency makes the Bearer
    requirement explicit in OpenAPI and prevents accidental unprotected mount.
    """

    principal = getattr(request.state, "principal", None)
    if credentials is None or principal is None:
        raise HTTPException(status_code=401, detail="authentication required")
    return principal

READ_PERMISSION = "api:read"
UNKNOWN_WRITE_PERMISSION = "api:write"
PLUGIN_READ_PERMISSION = "plugin:read"
PLUGIN_MANAGE_PERMISSION = "plugin:manage"
PLUGIN_ADMIN_PERMISSION = "plugin:admin"

# Shared scope contract for the parallel MCP workstream.  Plugin management is
# deliberately not a superset of MCP invocation.  Hermes owns MCP behaviour;
# these constants only prevent MCP writes from falling back to ``api:write``.
MCP_MANAGE_PERMISSION = "mcp:manage"

#: ★ F-2 Foundation Repair：修复 Factory 自身环境是**独立权限域**。
#:   普通 api:write **不得**自动获得 repair 权限（修复会改文件系统）。
REPAIR_READ_PERMISSION = "repair:read"
REPAIR_EXECUTE_PERMISSION = "repair:execute"

#: ★ F-3 Foundation Uninstall：卸载程序是**最高风险**的独立权限域。
#:   普通 api:write / repair:execute **都不自动**获得卸载权限。
UNINSTALL_READ_PERMISSION = "uninstall:read"
UNINSTALL_EXECUTE_PERMISSION = "uninstall:execute"

#: ★ F-4 Foundation Lifecycle：服务启停是独立管理域。
#:   普通 api:write **不自动**获得启停权限（会改进程状态）。
SERVICE_READ_PERMISSION = "service:read"
SERVICE_MANAGE_PERMISSION = "service:manage"
MCP_CALL_PERMISSION = "mcp:call"
MCP_INSTALL_PERMISSION = "mcp:install"

_AUDIT_LOCKS: dict[str, threading.Lock] = {}
_AUDIT_LOCKS_GUARD = threading.Lock()


class ApiConfigError(RuntimeError):
    """Invalid or missing API runtime/security configuration."""


class AuditPersistenceError(RuntimeError):
    """The request audit could not be confirmed on disk."""


@dataclass(frozen=True)
class Principal:
    """Authenticated HTTP caller."""

    principal_id: str
    permissions: frozenset[str] = field(default_factory=frozenset)

    def has_permission(self, permission: str) -> bool:
        return "*" in self.permissions or permission in self.permissions


@dataclass(frozen=True)
class Credential:
    """One local bearer credential.

    Only the SHA-256 digest of the token is retained in memory.  Environment
    single-token mode hashes the configured token immediately after reading it.
    """

    principal: Principal
    token_sha256: str
    expires_at: datetime | None = None


@dataclass(frozen=True)
class AuthResult:
    status: str
    principal: Principal | None = None
    reason: str = ""

    @property
    def ok(self) -> bool:
        return self.status == "ok" and self.principal is not None


@dataclass(frozen=True)
class AuthorizationDecision:
    allowed: bool
    permission: str
    action: str
    high_risk: bool
    reason: str = ""


@dataclass(frozen=True)
class ApiConfig:
    """Immutable configuration held by one FastAPI app instance."""

    root: Path | None
    credentials: tuple[Credential, ...] = ()
    auth_source: str = ""
    auth_file: Path | None = None
    config_error: str = ""

    @property
    def configured(self) -> bool:
        return self.root is not None and bool(self.credentials) and not self.config_error

    @property
    def audit_file(self) -> Path | None:
        return (self.root / "audit" / "audit_events.json") if self.root is not None else None


_CONFIG_VAR: ContextVar[ApiConfig | None] = ContextVar("factory_api_config", default=None)
_PRINCIPAL_VAR: ContextVar[Principal | None] = ContextVar(
    "factory_api_principal", default=None
)
_REQUEST_ID_VAR: ContextVar[str] = ContextVar("factory_api_request_id", default="")


def unconfigured_api_config(reason: str = "api_not_configured") -> ApiConfig:
    """Fail-closed config used by the import-time compatibility app."""

    return ApiConfig(root=None, config_error=str(reason))


def _parse_expiry(raw: Any, *, source: str) -> datetime | None:
    if raw in (None, ""):
        return None
    text = str(raw).strip()
    try:
        parsed = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError as exc:
        raise ApiConfigError(f"invalid token expiry in {source}") from exc
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=UTC)
    return parsed.astimezone(UTC)


def _parse_permissions(raw: Any, *, source: str) -> frozenset[str]:
    if isinstance(raw, str):
        items = raw.split(",")
    elif isinstance(raw, (list, tuple)):
        items = list(raw)
    else:
        raise ApiConfigError(f"invalid permissions in {source}")
    out = frozenset(str(item).strip() for item in items if str(item).strip())
    if not out:
        raise ApiConfigError(f"permissions must not be empty in {source}")
    return out


def _token_digest(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def _validate_root(root: str | Path | None) -> Path:
    if root is None or not str(root).strip():
        raise ApiConfigError("API data root is required")
    path = Path(root).expanduser().resolve(strict=False)
    if path.exists() and not path.is_dir():
        raise ApiConfigError("API data root must be a directory")
    return path


def _ensure_root(path: Path) -> None:
    if not path.exists():
        try:
            path.mkdir(parents=True, exist_ok=True)
        except OSError as exc:
            raise ApiConfigError("API data root is not creatable") from exc
    if not path.is_dir():
        raise ApiConfigError("API data root must be a directory")


def _explicit_auth_file_path(root: Path, auth_file: str | Path | None,
                             environ: Mapping[str, str]) -> Path | None:
    explicit = auth_file if auth_file is not None else environ.get(AUTH_FILE_ENV)
    if explicit:
        path = Path(str(explicit)).expanduser()
        return path if path.is_absolute() else (root / path)
    return None


def _read_auth_file(path: Path) -> tuple[Credential, ...]:
    try:
        st = path.lstat()
    except OSError as exc:
        raise ApiConfigError("API auth file is not readable") from exc
    if stat.S_ISLNK(st.st_mode):
        raise ApiConfigError("API auth file must not be a symlink")
    if stat.S_IMODE(st.st_mode) & 0o077:
        raise ApiConfigError("API auth file permissions must be 0600 or stricter")
    if st.st_size > 1024 * 1024:
        raise ApiConfigError("API auth file is too large")
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise ApiConfigError("API auth file is not valid JSON") from exc
    try:
        version = int(payload.get("version") or 0) if isinstance(payload, dict) else 0
    except (TypeError, ValueError):
        version = 0
    if not isinstance(payload, dict) or version != 1:
        raise ApiConfigError("API auth file must use version 1")
    rows = payload.get("principals")
    if not isinstance(rows, list) or not rows:
        raise ApiConfigError("API auth file must contain principals")

    credentials: list[Credential] = []
    seen_principals: set[str] = set()
    seen_digests: set[str] = set()
    for index, row in enumerate(rows):
        if not isinstance(row, dict):
            raise ApiConfigError(f"invalid principal entry #{index + 1}")
        principal_id = str(row.get("principal_id") or "").strip()
        digest = str(row.get("token_sha256") or "").strip().lower()
        if not principal_id:
            raise ApiConfigError(f"missing principal_id in entry #{index + 1}")
        if not _HEX_SHA256.fullmatch(digest):
            raise ApiConfigError(f"invalid token_sha256 in entry #{index + 1}")
        if principal_id in seen_principals:
            raise ApiConfigError(f"duplicate principal_id: {principal_id}")
        if digest in seen_digests:
            raise ApiConfigError("duplicate token digest")
        permissions = _parse_permissions(row.get("permissions"), source=principal_id)
        expires_at = _parse_expiry(row.get("expires_at"), source=principal_id)
        seen_principals.add(principal_id)
        seen_digests.add(digest)
        credentials.append(Credential(
            principal=Principal(principal_id=principal_id, permissions=permissions),
            token_sha256=digest,
            expires_at=expires_at,
        ))
    return tuple(credentials)


def load_api_config(
    root: str | Path | None,
    *,
    auth_file: str | Path | None = None,
    environ: Mapping[str, str] | None = None,
    require_auth: bool = True,
) -> ApiConfig:
    """Load an explicit, immutable API configuration.

    Credential precedence:
      1. explicit ``auth_file`` argument;
      2. ``FACTORY_API_AUTH_FILE``;
      3. ``FACTORY_API_TOKEN`` single-principal environment mode;
      4. ``<root>/api/auth.json``;
      5. fail closed when ``require_auth`` is true.
    """

    env = os.environ if environ is None else environ
    resolved_root = _validate_root(root)
    explicit_path = _explicit_auth_file_path(resolved_root, auth_file, env)
    if explicit_path is not None:
        if not explicit_path.is_file():
            raise ApiConfigError("API auth file does not exist")
        _ensure_root(resolved_root)
        return ApiConfig(
            root=resolved_root,
            credentials=_read_auth_file(explicit_path),
            auth_source="file",
            auth_file=explicit_path.resolve(strict=False),
        )

    token = str(env.get(TOKEN_ENV) or "").strip()
    if token:
        if len(token) < MIN_TOKEN_LENGTH:
            raise ApiConfigError(f"{TOKEN_ENV} must contain at least {MIN_TOKEN_LENGTH} characters")
        principal_id = str(env.get(PRINCIPAL_ENV) or "").strip()
        if not principal_id:
            raise ApiConfigError(f"{PRINCIPAL_ENV} is required when {TOKEN_ENV} is set")
        permissions = _parse_permissions(
            env.get(PERMISSIONS_ENV) or READ_PERMISSION,
            source=PRINCIPAL_ENV,
        )
        expires_at = _parse_expiry(env.get(TOKEN_EXPIRES_ENV), source=TOKEN_EXPIRES_ENV)
        _ensure_root(resolved_root)
        return ApiConfig(
            root=resolved_root,
            credentials=(Credential(
                principal=Principal(principal_id=principal_id, permissions=permissions),
                token_sha256=_token_digest(token),
                expires_at=expires_at,
            ),),
            auth_source="environment",
        )

    default_path = resolved_root / DEFAULT_AUTH_RELATIVE
    if default_path.is_file():
        _ensure_root(resolved_root)
        return ApiConfig(
            root=resolved_root,
            credentials=_read_auth_file(default_path),
            auth_source="file",
            auth_file=default_path.resolve(strict=False),
        )

    if require_auth:
        raise ApiConfigError(
            "API authentication is not configured; provide FACTORY_API_TOKEN "
            "or <root>/api/auth.json (0600)"
        )
    return ApiConfig(root=resolved_root, config_error="authentication_not_configured")


def authenticate_header(header: str | None, config: ApiConfig) -> AuthResult:
    if not config.credentials:
        return AuthResult("not_configured", reason="authentication_not_configured")
    if not header:
        return AuthResult("missing", reason="missing_bearer_token")
    parts = str(header).strip().split(None, 1)
    if len(parts) != 2 or parts[0].lower() != "bearer" or not parts[1].strip():
        return AuthResult("invalid", reason="invalid_authorization_header")
    token = parts[1].strip()
    if len(token) < MIN_TOKEN_LENGTH:
        return AuthResult("invalid", reason="invalid_bearer_token")
    digest = _token_digest(token)
    matched: Credential | None = None
    for credential in config.credentials:
        if matched is None and hmac.compare_digest(digest, credential.token_sha256):
            matched = credential
    if matched is None:
        return AuthResult("invalid", reason="invalid_bearer_token")
    if matched.expires_at is not None and datetime.now(UTC) >= matched.expires_at:
        return AuthResult("expired", principal=matched.principal, reason="token_expired")
    return AuthResult("ok", principal=matched.principal)


def _normalized_path(path: str) -> str:
    value = str(path or "/")
    return value.rstrip("/") or "/"


def is_public_path(path: str) -> bool:
    return _normalized_path(path) in PUBLIC_PATHS


def is_protected_path(path: str) -> bool:
    value = _normalized_path(path)
    return not is_public_path(value)


def authorization_rule(method: str, path: str) -> tuple[str, str, bool]:
    """Return ``(permission, action, high_risk)`` for one HTTP request.

    Unknown write operations receive ``api:write`` and therefore require an
    explicit grant (or ``*``): deny-by-default for future routes.
    """

    verb = str(method or "").upper()
    value = _normalized_path(path)

    # Plugin metadata is not covered by the generic API read scope: plugin
    # inventories can reveal vendor, installation and capability information.
    if verb in {"GET", "HEAD"} and value == "/api/v1/plugins":
        return PLUGIN_READ_PERMISSION, "plugin.list", False
    if verb == "POST" and value == "/api/v1/plugins/resolve":
        return PLUGIN_READ_PERMISSION, "plugin.resolve", False

    if verb == "POST" and value == "/api/v1/plugins":
        return PLUGIN_MANAGE_PERMISSION, "plugin.register", True
    if verb == "POST" and re.fullmatch(r"/api/v1/plugins/[^/]+/enable", value):
        return PLUGIN_MANAGE_PERMISSION, "plugin.enable", True
    if verb == "POST" and re.fullmatch(r"/api/v1/plugins/[^/]+/disable", value):
        return PLUGIN_MANAGE_PERMISSION, "plugin.disable", True

    # Unimplemented plugin write paths stay closed behind the admin scope rather
    # than silently inheriting the generic api:write permission.
    if verb in {"POST", "PUT", "PATCH", "DELETE"} and (
        value == "/api/v1/plugins" or value.startswith("/api/v1/plugins/")
    ):
        return PLUGIN_ADMIN_PERMISSION, "plugin.admin", True

    # Installation lifecycle evidence and package operations have their own
    # scope.  Neither api:write nor mcp:manage implies permission to install.
    if value == "/api/v1/mcp/installations":
        if verb == "POST":
            return MCP_INSTALL_PERMISSION, "mcp.install", True
        if verb in {"GET", "HEAD"}:
            return MCP_INSTALL_PERMISSION, "mcp.installation.read", False
    match = re.fullmatch(r"/api/v1/mcp/installations/([^/]+)(?:/(update))?", value)
    if match:
        if verb == "POST" and match.group(2) == "update":
            return MCP_INSTALL_PERMISSION, "mcp.update", True
        if verb == "DELETE" and match.group(2) is None:
            return MCP_INSTALL_PERMISSION, "mcp.uninstall", True
        if verb in {"GET", "HEAD"} and match.group(2) is None:
            return MCP_INSTALL_PERMISSION, "mcp.installation.read", False

    if verb in {"POST", "PUT", "PATCH", "DELETE"} and value.startswith("/api/v1/mcp/"):
        if re.fullmatch(r"/api/v1/mcp/servers/[^/]+/tools/[^/]+/call", value):
            return MCP_CALL_PERMISSION, "mcp.tool.call", True
        return MCP_MANAGE_PERMISSION, "mcp.manage", True

    if verb in {"GET", "HEAD"} and value.startswith("/api/v1/plugins/"):
        if value.endswith("/health"):
            return PLUGIN_READ_PERMISSION, "plugin.health", False
        if value.endswith("/status"):
            return PLUGIN_READ_PERMISSION, "plugin.status.read", False
        return PLUGIN_READ_PERMISSION, "plugin.inspect", False

    # ★ F-4: Foundation Lifecycle 的查询/管理权限分离
    if value.startswith("/api/foundation/service"):
        if verb in {"GET", "HEAD"}:
            return SERVICE_READ_PERMISSION, "service.status", False
        if verb == "POST":
            return SERVICE_MANAGE_PERMISSION, "service.manage", True

    # ★ F-3: Foundation Uninstall 的读/执行权限分离（最高风险域）
    if value.startswith("/api/foundation/uninstall"):
        if verb in {"GET", "HEAD"}:
            return UNINSTALL_READ_PERMISSION, "uninstall.plan.read", False
        if verb == "POST" and value.endswith("/execute"):
            return UNINSTALL_EXECUTE_PERMISSION, "uninstall.execute", True
        if verb == "POST":
            return UNINSTALL_READ_PERMISSION, "uninstall.plan.create", False

    # ★ F-2: Foundation Repair 的读/执行权限分离
    if value.startswith("/api/foundation/repair"):
        if verb in {"GET", "HEAD"}:
            return REPAIR_READ_PERMISSION, "repair.plan.read", False
        if verb == "POST" and value.endswith("/execute"):
            return REPAIR_EXECUTE_PERMISSION, "repair.execute", True
        if verb == "POST":
            return REPAIR_READ_PERMISSION, "repair.plan.create", False

    if verb in {"GET", "HEAD"}:
        return READ_PERMISSION, "http.read", False
    if verb == "POST" and value == "/api/verifications":
        return "verification:write", "verification.create", True
    if verb == "POST" and (value == "/api/llm" or value.startswith("/api/llm/")):
        return "llm:write", "llm.manage", True
    if verb == "POST" and re.fullmatch(r"/api/trees/[^/]+/priority", value):
        return "tasktree:write", "tasktree.priority", True
    if verb == "POST" and value == "/api/chat":
        return "chat:write", "chat.turn", True
    return UNKNOWN_WRITE_PERMISSION, "http.write.unknown", True


def authorize(principal: Principal, method: str, path: str) -> AuthorizationDecision:
    permission, action, high_risk = authorization_rule(method, path)
    allowed = principal.has_permission(permission)
    return AuthorizationDecision(
        allowed=allowed,
        permission=permission,
        action=action,
        high_risk=high_risk,
        reason="" if allowed else f"missing_permission:{permission}",
    )


def request_id_from(request: Request) -> str:
    candidate = str(request.headers.get("X-Request-ID") or "").strip()
    if _REQUEST_ID.fullmatch(candidate):
        return candidate
    import uuid

    return uuid.uuid4().hex


def current_api_config() -> ApiConfig:
    config = _CONFIG_VAR.get()
    if config is None:
        raise HTTPException(status_code=503, detail="api_not_configured")
    return config


def current_principal() -> Principal | None:
    return _PRINCIPAL_VAR.get()


def current_request_id() -> str:
    return _REQUEST_ID_VAR.get()


def _audit_lock(path: Path) -> threading.Lock:
    key = str(path)
    with _AUDIT_LOCKS_GUARD:
        lock = _AUDIT_LOCKS.get(key)
        if lock is None:
            lock = threading.Lock()
            _AUDIT_LOCKS[key] = lock
        return lock


_PLUGIN_ITEM_PATH = re.compile(
    r"^/api/v1/plugins/([^/]+)(?:/(?:enable|disable|status|health))?$"
)
_MCP_INSTALLATION_PATH = re.compile(
    r"^/api/v1/mcp/installations/([^/]+)(?:/update)?$"
)


def _path_audit_extra(path: str) -> dict[str, Any]:
    """Safe path-derived audit metadata; never includes the manifest path."""

    value = _normalized_path(path)
    match = _PLUGIN_ITEM_PATH.fullmatch(value)
    if not match or match.group(1) == "resolve":
        install_match = _MCP_INSTALLATION_PATH.fullmatch(value)
        return {"plugin_id": install_match.group(1)} if install_match else {}
    return {"plugin_id": match.group(1)}


def _request_audit_extra(
    request: Request,
    decision: AuthorizationDecision | None = None,
) -> dict[str, Any]:
    extra = _path_audit_extra(request.url.path)
    if decision is not None:
        extra.update({
            "permission": decision.permission,
            "high_risk": decision.high_risk,
        })
    state_extra = getattr(request.state, "audit_extra", None)
    if isinstance(state_extra, dict):
        for key in ("plugin_id", "created", "idempotent", "changed", "status",
                    "operation"):
            if key in state_extra:
                extra[key] = state_extra[key]
    return extra


def _request_audit_reason(request: Request, status_code: int) -> str:
    if status_code < 400:
        return ""
    reason = getattr(request.state, "audit_failure_reason", "")
    if isinstance(reason, str) and _REQUEST_ID.fullmatch(reason):
        return reason
    return f"http_{status_code}"


class HttpAuditor:
    """Write request/security observations to the authoritative AuditStore."""

    def __init__(self, root: Path | None):
        self._root = root

    def write(
        self,
        *,
        trace_id: str,
        principal_id: str,
        actor_type: str,
        method: str,
        path: str,
        action: str,
        decision: str,
        http_status: int,
        result: str,
        reason: str = "",
        duration_ms: float = 0.0,
        extra: dict[str, Any] | None = None,
    ) -> None:
        if self._root is None:
            raise AuditPersistenceError("audit root is not configured")
        audit_file = self._root / "audit" / "audit_events.json"
        metadata: dict[str, Any] = {
            "request_id": trace_id,
            "http_method": str(method).upper(),
            "resource": str(path),
            "http_status": int(http_status),
            "duration_ms": round(float(duration_ms), 3),
        }
        if extra:
            metadata.update(extra)
        event = AuditEvent.create(
            "GOVERNANCE_CHECK",
            trace_id=trace_id,
            actor_type=actor_type,
            actor_id=principal_id,
            action=action,
            source="http_api",
            decision=decision,
            decision_reason=reason,
            policy="http_api_security",
            policy_result=decision,
            result={"ok": result == "success", "http_status": int(http_status)},
            status=result,
            metadata=metadata,
        )
        with _audit_lock(audit_file):
            store = AuditStore(workspace=None, file=str(audit_file))
            written = store.append(event, strict=True)
            if store.get(written.audit_id) is None:
                raise AuditPersistenceError("request audit could not be confirmed on disk")


def _error_response(status_code: int, detail: str, request_id: str,
                    *, authenticate: bool = False) -> JSONResponse:
    headers = {"X-Request-ID": request_id}
    if authenticate:
        headers["WWW-Authenticate"] = "Bearer"
    return JSONResponse(
        {"detail": detail, "request_id": request_id},
        status_code=status_code,
        headers=headers,
    )


def install_security(app: Any, config: ApiConfig) -> None:
    """Install authentication/authorization/audit middleware on one app.

    Protected routers should depend on :func:`require_principal_for_route` so
    the Bearer scheme is visible in OpenAPI.
    """

    app.state.api_config = config

    @app.middleware("http")
    async def security_middleware(request: Request, call_next: Any):  # noqa: ANN001
        request_id = request_id_from(request)
        request.state.request_id = request_id
        path = request.url.path
        method = request.method
        config_token = _CONFIG_VAR.set(config)
        request_id_token = _REQUEST_ID_VAR.set(request_id)
        try:
            if not is_protected_path(path):
                response = await call_next(request)
                response.headers["X-Request-ID"] = request_id
                return response

            started = datetime.now(UTC)
            auth = authenticate_header(request.headers.get("Authorization"), config)
            if not auth.ok:
                status_code = 503 if auth.status == "not_configured" else 401
                request.state.authentication = auth
                actor_id = auth.principal.principal_id if auth.principal else "anonymous"
                # AuditEvent's actor_type vocabulary is user/system/agent/llm/tool.
                actor_type = "user" if auth.principal else "system"
                response = _error_response(
                    status_code,
                    auth.reason or "authentication failed",
                    request_id,
                    authenticate=status_code == 401,
                )
                _audit_safely_inner(
                    config, request_id, actor_id, actor_type, method, path,
                    "http.authenticate", "deny", status_code, "denied",
                    auth.reason, started,
                    {"authentication_status": auth.status, **_path_audit_extra(path)},
                )
                return response

            principal = auth.principal
            assert principal is not None
            request.state.principal = principal
            request.state.authentication = auth
            decision = authorize(principal, method, path)
            request.state.authorization = decision
            if not decision.allowed:
                response = _error_response(
                    403,
                    "forbidden: " + decision.reason,
                    request_id,
                )
                _audit_safely_inner(
                    config, request_id, principal.principal_id, "user", method, path,
                    "http.authorize", "deny", 403, "denied", decision.reason, started,
                    _request_audit_extra(request, decision),
                )
                return response

            principal_token = _PRINCIPAL_VAR.set(principal)
            try:
                with trace_context(request_id):
                    response = await call_next(request)
            except Exception:  # noqa: BLE001 — convert to audited 500, never silent
                LOGGER.exception("protected HTTP request failed trace=%s", request_id)
                response = _error_response(500, "internal server error", request_id)
                _audit_safely_inner(
                    config, request_id, principal.principal_id, "user", method, path,
                    decision.action, "deny", 500, "failed", "unhandled_exception",
                    started, _request_audit_extra(request, decision),
                )
                return response
            finally:
                _PRINCIPAL_VAR.reset(principal_token)

            status_code = int(getattr(response, "status_code", 500))
            result = "success" if status_code < 400 else "failed"
            reason = _request_audit_reason(request, status_code)
            if not _audit_safely_inner(
                config, request_id, principal.principal_id, "user", method, path,
                decision.action, "allow", status_code,
                result, reason, started,
                _request_audit_extra(request, decision),
            ):
                response = _error_response(500, "request audit unavailable", request_id)
            response.headers["X-Request-ID"] = request_id
            return response
        finally:
            _REQUEST_ID_VAR.reset(request_id_token)
            _CONFIG_VAR.reset(config_token)

def _audit_safely_inner(
    config: ApiConfig,
    request_id: str,
    principal_id: str,
    actor_type: str,
    method: str,
    path: str,
    action: str,
    decision: str,
    status_code: int,
    result: str,
    reason: str,
    started: datetime,
    extra: dict[str, Any] | None,
) -> bool:
    try:
        HttpAuditor(config.root).write(
            trace_id=request_id,
            principal_id=principal_id,
            actor_type=actor_type,
            method=method,
            path=path,
            action=action,
            decision=decision,
            http_status=status_code,
            result=result,
            reason=reason,
            duration_ms=(datetime.now(UTC) - started).total_seconds() * 1000.0,
            extra=extra,
        )
        return True
    except Exception:  # noqa: BLE001 — surfaced to caller and logged, never swallowed
        LOGGER.exception("HTTP request audit failed trace=%s", request_id)
        return False

def request_security_snapshot(request: Request) -> dict[str, Any]:
    """Small diagnostic snapshot for tests/health; contains no secrets/paths."""

    principal = getattr(request.state, "principal", None)
    auth = getattr(request.state, "authentication", None)
    decision = getattr(request.state, "authorization", None)
    return {
        "request_id": str(getattr(request.state, "request_id", "")),
        "principal_id": principal.principal_id if principal else "",
        "authentication_status": getattr(auth, "status", ""),
        "permission": getattr(decision, "permission", ""),
        "allowed": bool(getattr(decision, "allowed", False)),
    }
