"""MCP 只读 HTTP API（T2-C-04C-M）。

## 定位

独立 **APIRouter** 模块，由 Codex 的 API 主入口装配。本模块：

- ❌ 不修改 `apps/api/main.py` / `security.py` / Gateway
- ❌ 不实现第二套认证、不绕过 AuditStore
- ✅ 复用 Codex 的 `require_principal_for_route`（Bearer + Principal + deny-by-default）
- ✅ 复用 Hermes 的 `get_manager(root)`（Session Manager）
- ✅ 只暴露**四个只读 GET**

## 路由

| 方法 | 路径 | 说明 |
|---|---|---|
| GET | `/api/v1/mcp/servers` | 已注册 MCP Server 列表 + 会话状态 |
| GET | `/api/v1/mcp/servers/{server_id}` | 注册详情（脱敏） |
| GET | `/api/v1/mcp/servers/{server_id}/status` | 真实会话状态 |
| GET | `/api/v1/mcp/servers/{server_id}/tools` | 已发现工具（**不启动 Server**） |

## 安全

- 所有路由挂 `Depends(require_principal_for_route)` ⇒ OpenAPI 显示 Bearer 要求，
  且防止被错误挂到未保护的位置。
- 实际鉴权/授权由 `security.install_security()` 的中间件完成
  （GET ⇒ `api:read`；未知写操作 ⇒ `api:write` deny-by-default）。
- 请求审计由中间件统一写入 `<root>/audit/audit_events.json`，本模块**不另写审计**。

## 只读保证

- 不调用 `start_server` / `call_tool` / `list_tools`（后者会启动进程）
- 只调用 `get_server_status` / `peek_tools` / `list_servers`（纯只读）
- root 来自 `current_api_config().root`（app 实例级），不是 `~/.factory` 硬编码

## 敏感信息

`configuration` 中的 `command` / `args` 可能含路径、token、环境变量。
本模块**只输出脱敏后的 `command_basename`**，绝不返回 `args` 或 `env`。
"""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any

from fastapi import APIRouter, Depends, HTTPException
from fastapi.responses import JSONResponse

from ai_factory_os.infrastructure.plugins import kernel as K
from ai_factory_os.infrastructure.plugins.mcp_session_manager import (
    MCPManagerError,
    MCPSessionManager,
    get_manager,
)
from apps.api.security import (
    Principal,
    current_api_config,
    require_principal_for_route,
)

#: 挂载点常量（Codex 装配时用 `app.include_router(MCP_READ_ROUTER)`）
MCP_READ_PREFIX = "/api/v1/mcp"

#: ★ 所有路由统一挂 Bearer 守卫（OpenAPI 可见 + 防误挂）
router = APIRouter(
    prefix=MCP_READ_PREFIX,
    tags=["mcp"],
    dependencies=[Depends(require_principal_for_route)],
)


# ------------------------------------------------------------------ helpers


def _root() -> Path:
    """★ root 来自 app 实例配置（T2-C-04A），不是硬编码 `~/.factory`。"""
    cfg = current_api_config()
    if cfg.root is None:
        raise HTTPException(status_code=503, detail="api root not configured")
    return cfg.root


def _manager(root: Path) -> MCPSessionManager:
    """★ 复用 app 实例内该 root 的 Manager（T2-C-04B），不是每请求 new。"""
    return get_manager(root)


#: 可能是 secret 的参数名（不区分大小写）—— 出现即判为敏感
_SENSITIVE_ARG = re.compile(
    r"(token|secret|password|passwd|api[_-]?key|credential|auth|bearer|private)",
    re.IGNORECASE,
)


def _public_configuration(cfg: dict[str, Any] | None) -> dict[str, Any]:
    """配置脱敏 → 只暴露可公开的最小集。

    ★ 绝不返回：
      · `command` 完整路径（可能含用户名/主目录）
      · `args`（可能含 token、绝对路径、allowed dirs）
      · `env` 及其值
    """
    c = cfg if isinstance(cfg, dict) else {}
    command = str(c.get("command") or "").strip()
    base = Path(command).name if command else ""
    args = [str(x) for x in (c.get("args") or [])]
    sensitive = sum(1 for a in args if _SENSITIVE_ARG.search(a))
    return {
        "command_basename": base,
        "arg_count": len(args),
        "has_sensitive_args": sensitive > 0,
        "timeout": c.get("timeout"),
    }


def _plugin_or_404(root: Path, server_id: str) -> dict[str, Any]:
    p = K.get_plugin(root, server_id)
    if p is None:
        raise HTTPException(status_code=404, detail=f"mcp server not registered: {server_id}")
    if str(p.get("type") or "") != "mcp":
        raise HTTPException(
            status_code=404,
            detail=f"plugin {server_id!r} is not an mcp server (type={p.get('type')})")
    return p


def _pid_visible(principal: Principal | None, pid: Any) -> int | None:
    """★ 内部 PID 只对受信任权限暴露（任务要求：普通 API 不得泄露）。

    判定：principal 具备 `api:read` **且** 具备管理类权限之一。
    没有 principal（不该发生，守卫已拦）⇒ 不暴露。
    """
    if principal is None or pid is None:
        return None
    trusted = ("api:write", "mcp:manage", "plugin:manage", "*")
    if any(principal.has_permission(p) for p in trusted):
        return int(pid)
    return None


# ------------------------------------------------------------------ 路由


@router.get("/servers")
def list_mcp_servers(
    principal: Principal = Depends(require_principal_for_route),  # noqa: B008
) -> JSONResponse:
    """列出已注册 MCP Server（★ 只读：不扫描、不注册、不启动）。"""
    root = _root()
    try:
        data = _manager(root).list_servers()
    except MCPManagerError as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from exc

    servers = []
    for s in data.get("servers") or []:
        servers.append({
            "server_id": s.get("server_id"),
            "name": s.get("name"),
            "version": s.get("version"),
            "registered_status": s.get("plugin_status"),
            "state": s.get("state"),
            "process_id": _pid_visible(principal, s.get("process_id")),
        })
    return JSONResponse({"count": len(servers), "servers": servers})


@router.get("/servers/{server_id}")
def get_mcp_server(
    server_id: str,
    principal: Principal = Depends(require_principal_for_route),  # noqa: B008
) -> JSONResponse:
    """MCP Server 注册详情（★ 脱敏：不含 token/env/绝对路径/完整 args）。"""
    root = _root()
    p = _plugin_or_404(root, server_id)
    try:
        st = _manager(root).get_server_status(server_id)
    except MCPManagerError as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from exc

    return JSONResponse({
        "server_id": server_id,
        "plugin": {
            "name": p.get("name"),
            "version": p.get("version"),
            "vendor": p.get("vendor"),
            "description": p.get("description"),
            "type": p.get("type"),
            "registered_status": p.get("status"),
            "capabilities": list(p.get("capabilities") or []),
            "permissions": list(p.get("permissions") or []),
        },
        "configuration": _public_configuration(p.get("configuration")),
        "state": st["state"],
        "process_id": _pid_visible(principal, st.get("process_id")),
        "session_id": st.get("session_id"),
        "started_at": st.get("started_at"),
        "state_reason": st.get("reason"),
    })


@router.get("/servers/{server_id}/status")
def get_mcp_server_status(
    server_id: str,
    principal: Principal = Depends(require_principal_for_route),  # noqa: B008
) -> JSONResponse:
    """★ 真实会话状态（来自 Session Manager，**绝不启动进程**）。"""
    root = _root()
    _plugin_or_404(root, server_id)
    try:
        st = _manager(root).get_server_status(server_id)
    except MCPManagerError as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from exc

    return JSONResponse({
        "server_id": server_id,
        "state": st["state"],
        # ★ 明确区分"已注册"与"运行中"
        "registered": True,
        "running": st["state"] == "RUNNING",
        "process_id": _pid_visible(principal, st.get("process_id")),
        "session_id": st.get("session_id"),
        "started_at": st.get("started_at"),
        "reason": st.get("reason"),
    })


@router.get("/servers/{server_id}/tools")
def list_mcp_server_tools(
    server_id: str,
    principal: Principal = Depends(require_principal_for_route),  # noqa: B008
) -> JSONResponse:
    """★ 已发现工具（**不启动 Server**；未运行返回 not_running）。

    `state` 区分：
      · `not_running` —— 未启动，尚无工具信息（**不是空的工具集**）
      · `running`     —— 来自真实 tools/list
      · `stale`       —— 进程已退出，缓存为历史值
      · `unavailable` —— 会话异常
    """
    root = _root()
    _plugin_or_404(root, server_id)
    try:
        data = _manager(root).peek_tools(server_id)
    except MCPManagerError as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from exc

    return JSONResponse({
        "server_id": server_id,
        "state": data.get("state"),
        "running": data.get("state") == "running",
        "stale": bool(data.get("stale")),
        "count": int(data.get("count") or 0),
        "tools": data.get("tools") or [],
        "reason": data.get("reason"),
    })


#: Codex 装配入口：`app.include_router(MCP_READ_ROUTER)`
MCP_READ_ROUTER = router

__all__ = ["MCP_READ_PREFIX", "MCP_READ_ROUTER", "router"]
