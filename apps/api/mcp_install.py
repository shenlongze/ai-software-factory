"""MCP Server installation lifecycle HTTP API (T2-C-05A).

This router is a thin application boundary over the shared installer service.
It does not maintain a second MCP registry: Plugin Kernel remains authoritative
for registration/state and ``MCPSessionManager`` remains authoritative for
process sessions.
"""

from __future__ import annotations

from typing import Any, Literal

from fastapi import APIRouter, Body, Depends, HTTPException, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict, Field

from ai_factory_os.infrastructure.plugins.mcp_installer import (
    DEFAULT_TIMEOUT,
    InstallationError,
    InstallSpec,
    get_installation,
    install_mcp_server,
    list_installations,
    uninstall_mcp_server,
    update_mcp_server,
)
from apps.api.security import (
    Principal,
    current_api_config,
    current_request_id,
    require_principal_for_route,
)

MCP_INSTALL_PREFIX = "/api/v1/mcp/installations"
PERM_INSTALL = "mcp:install"


class InstallRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    plugin_id: str
    source: Literal["npm", "local"]
    package: str = ""
    version: str = ""
    command: str = ""
    args: list[str] = Field(default_factory=list)
    env: dict[str, str] = Field(default_factory=dict)
    permissions: list[str] = Field(default_factory=lambda: ["read_files"])
    timeout: float = DEFAULT_TIMEOUT
    name: str = ""


class UpdateRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    source: Literal["npm", "local"] | None = None
    package: str | None = None
    version: str | None = None
    command: str | None = None
    args: list[str] | None = None
    env: dict[str, str] | None = None
    permissions: list[str] | None = None
    timeout: float | None = None
    name: str | None = None


router = APIRouter(
    prefix=MCP_INSTALL_PREFIX,
    tags=["mcp"],
    dependencies=[Depends(require_principal_for_route)],
)


def _root():
    cfg = current_api_config()
    if cfg.root is None:
        raise HTTPException(status_code=503, detail="api root not configured")
    return cfg.root


def _require_install_scope(principal: Principal) -> None:
    if not principal.has_permission(PERM_INSTALL):
        raise HTTPException(status_code=403, detail=f"missing permission: {PERM_INSTALL}")


def _error(exc: InstallationError) -> JSONResponse:
    return JSONResponse(status_code=exc.status_code, content=exc.to_dict())


def _mark(request: Request, operation: str, result: dict[str, Any]) -> None:
    request.state.audit_extra = {
        "plugin_id": result.get("plugin_id"),
        "created": bool(result.get("created")),
        "idempotent": bool(result.get("idempotent")),
        "changed": bool(result.get("created") or result.get("updated") or result.get("uninstalled")),
        "status": result.get("status"),
        "operation": operation,
    }


@router.get("")
def list_mcp_installations(
    principal: Principal = Depends(require_principal_for_route),  # noqa: B008
) -> JSONResponse:
    """List installer-managed MCP servers and their installation evidence."""

    _require_install_scope(principal)
    try:
        return JSONResponse(list_installations(_root(), actor=principal.principal_id))
    except InstallationError as exc:
        return _error(exc)


@router.get("/{plugin_id}")
def get_mcp_installation(
    plugin_id: str,
    principal: Principal = Depends(require_principal_for_route),  # noqa: B008
) -> JSONResponse:
    """Read one installation record without revealing secrets or absolute paths."""

    _require_install_scope(principal)
    try:
        return JSONResponse(get_installation(
            _root(), plugin_id, actor=principal.principal_id, reveal_paths=False,
        ))
    except InstallationError as exc:
        return _error(exc)


@router.post("")
def install_mcp_installation(
    request: Request,
    body: InstallRequest,
    principal: Principal = Depends(require_principal_for_route),  # noqa: B008
) -> JSONResponse:
    """Install a local command or a pinned npm package and verify it with MCP probe."""

    _require_install_scope(principal)
    try:
        result = install_mcp_server(
            _root(),
            body.plugin_id,
            InstallSpec(
                source=body.source,
                package=body.package,
                version=body.version,
                command=body.command,
                server_args=list(body.args),
                env=dict(body.env),
                permissions=list(body.permissions),
                timeout=body.timeout,
                name=body.name,
            ),
            actor=principal.principal_id,
            request_id=current_request_id(),
        )
        _mark(request, "install", result)
        return JSONResponse(status_code=201 if result.get("created") else 200, content=result)
    except InstallationError as exc:
        request.state.audit_extra = {
            "plugin_id": exc.plugin_id or body.plugin_id,
            "created": False,
            "changed": False,
            "status": "FAILED",
            "operation": "install",
        }
        return _error(exc)


@router.post("/{plugin_id}/update")
def update_mcp_installation(
    request: Request,
    plugin_id: str,
    body: UpdateRequest = Body(default_factory=UpdateRequest),  # noqa: B008
    principal: Principal = Depends(require_principal_for_route),  # noqa: B008
) -> JSONResponse:
    """Install a new payload, probe it, then switch the Kernel configuration."""

    _require_install_scope(principal)
    overrides = body.model_dump(exclude_none=True)
    if "args" in overrides:
        overrides["server_args"] = overrides.pop("args")
    try:
        result = update_mcp_server(
            _root(), plugin_id, overrides=overrides,
            actor=principal.principal_id, request_id=current_request_id(),
        )
        _mark(request, "update", result)
        return JSONResponse(content=result)
    except InstallationError as exc:
        request.state.audit_extra = {
            "plugin_id": exc.plugin_id or plugin_id,
            "changed": False,
            "status": "FAILED",
            "operation": "update",
        }
        return _error(exc)


@router.delete("/{plugin_id}")
def uninstall_mcp_installation(
    request: Request,
    plugin_id: str,
    principal: Principal = Depends(require_principal_for_route),  # noqa: B008
) -> JSONResponse:
    """Stop, unregister and remove only installer-owned files."""

    _require_install_scope(principal)
    try:
        result = uninstall_mcp_server(
            _root(), plugin_id,
            actor=principal.principal_id, request_id=current_request_id(),
        )
        _mark(request, "uninstall", result)
        return JSONResponse(content=result)
    except InstallationError as exc:
        request.state.audit_extra = {
            "plugin_id": exc.plugin_id or plugin_id,
            "changed": False,
            "status": "FAILED",
            "operation": "uninstall",
        }
        return _error(exc)


MCP_INSTALL_ROUTER = router

__all__ = [
    "MCP_INSTALL_PREFIX",
    "MCP_INSTALL_ROUTER",
    "PERM_INSTALL",
    "InstallRequest",
    "UpdateRequest",
    "router",
]
