"""MCP 受控写 HTTP API（T2-C-04D）。

## 定位

独立 **APIRouter** 模块，由 Codex 的 API 主入口装配。本模块：

- ❌ 不修改 `apps/api/main.py` / `security.py` / 全局审计 / Gateway
- ❌ 不实现第二套认证、不绕过 Session Manager
- ❌ 不提供任意命令执行入口
- ✅ 复用 `require_principal_for_route`（Bearer + Principal）
- ✅ 复用 `get_manager(root)`（Session Manager）
- ✅ 在 Router 内做**二级 scope 校验**（`mcp:manage` / `mcp:call`）

## 路由

| 方法 | 路径 | 所需 scope | 说明 |
|---|---|---|---|
| POST | `/api/v1/mcp/servers/{server_id}/start` | `mcp:manage` | 启动 Server |
| POST | `/api/v1/mcp/servers/{server_id}/stop` | `mcp:manage` | 停止 Server |
| POST | `/api/v1/mcp/servers/{server_id}/tools/{tool_name}/call` | `mcp:call` | 调用 Tool |

## 双层授权 ★

```
第 1 层（全局中间件，Codex）：method+path → scope → 403
第 2 层（本模块）：Principal.has_permission("mcp:manage"/"mcp:call") → 403
```

**为什么需要第 2 层**：`security.authorization_rule()` 目前把未登记的 POST
归到 `api:write`（deny-by-default）。在 Codex 把 `mcp:manage` / `mcp:call`
写进 `authorization_rule()` 之前，**只有 `api:write` 的 principal 也能通过第 1 层**。
本层的细分校验保证语义不被削弱，且**不依赖 Codex 的改动时序**。

## 安全边界（Tool 调用）

1. 只能调用**已注册**且属于**当前 root** 的 server
2. 工具名必须与**真实发现**结果匹配（`invoke_tool` 内部校验）
3. 继承 Plugin manifest 的 `read_files` / `write_files` 门禁（Adapter 执行）
4. `arguments` 结构 + 大小校验；禁止注入启动命令/环境变量
5. 每次调用独立审计（`MCP_TOOL_CALLED` / `MCP_TOOL_DENIED`）
6. **不自动启动 Server**（`invoke_tool(allow_autostart=False)`）

## 响应大小限制（T2-C-04D-M-F）★

单次 Tool 调用 HTTP 响应上限 `MAX_RESPONSE_BYTES = 1 MiB`（序列化后 UTF-8 字节）。

**限制所在的层次**：仅 **HTTP 响应体**。Tool 已经执行、结果已在
本进程内存中完整构造完毕，超限时我们只是**不把它发出去**。

**因此本轮没有解决、也不声称解决**：
  · Runtime 内存峰值 —— MCP Server 返回 100MB 时，这 100MB 仍会进入
    本进程（`StdioMCPClient` 必须完整读取一行 JSON-RPC 响应才能解析）
  · MCP 协议层的单条消息大小
  · Server 侧的资源消耗

真正的 Runtime 级防护需要 MCP 协议/传输层支持（流式或分块），
属后续架构工作，本轮不做。
"""

from __future__ import annotations

import hashlib
import json
import time
from pathlib import Path
from typing import Any

from fastapi import APIRouter, Body, Depends, HTTPException
from fastapi.responses import JSONResponse, Response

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

#: 挂载前缀
MCP_WRITE_PREFIX = "/api/v1/mcp"

#: ★ 细分权限 scope（与 Codex 约定）
PERM_MANAGE = "mcp:manage"
PERM_CALL = "mcp:call"

#: arguments 大小限制
MAX_ARGS_BYTES = 64 * 1024
MAX_ARGS_KEYS = 64
MAX_ARG_DEPTH = 8

#: ★ 2026-11-22（T2-C-04D-M-F）: 单次 Tool 调用 HTTP 响应体上限。
#:
#: 依据：官方 filesystem Server 常见场景是文本/JSON 摘要。1 MiB 足够覆盖
#: 正常代码文件、配置、小型数据表；同时把"一次误读 100MB 日志"挡在 HTTP 边界。
#: 实测 `read_text_file` 读 3MB 文件 ⇒ result 序列化 3,000,035 字节。
#:
#: ★ 注意：这是 **HTTP 层**限制，不是 Runtime 限制 —— 见模块 docstring 的说明。
MAX_RESPONSE_BYTES = 1024 * 1024

#: 禁止由客户端注入的"控制类"键 —— 改变启动命令/环境/安全配置
FORBIDDEN_ARG_KEYS = frozenset({
    "command", "cmd", "executable", "exe", "argv", "bin", "binary",
    "env", "environment", "envvars", "env_vars", "path_env",
    "cwd", "workdir", "working_directory", "shell", "sudo", "user",
    "uid", "gid", "timeout", "timeout_ms", "max_output", "permissions",
    "allowed_dirs", "allowed_directories", "roots",
})

router = APIRouter(
    prefix=MCP_WRITE_PREFIX,
    tags=["mcp"],
    dependencies=[Depends(require_principal_for_route)],
)


# ------------------------------------------------------------------ helpers


def _root() -> Path:
    cfg = current_api_config()
    if cfg.root is None:
        raise HTTPException(status_code=503, detail="api root not configured")
    return cfg.root


def _manager(root: Path) -> MCPSessionManager:
    return get_manager(root)


def _require_scope(principal: Principal, perm: str) -> None:
    """★ 第 2 层授权：细分 scope。缺失即 403，不默认放行。"""
    if not principal.has_permission(perm):
        raise HTTPException(
            status_code=403,
            detail=f"missing permission: {perm}",
        )


def _plugin_or_404(root: Path, server_id: str) -> dict[str, Any]:
    if not server_id or "/" in server_id or ".." in server_id:
        raise HTTPException(status_code=404, detail="invalid server_id")
    p = K.get_plugin(root, server_id)
    if p is None:
        raise HTTPException(
            status_code=404,
            detail=f"mcp server not registered: {server_id}",
        )
    if str(p.get("type") or "") != "mcp":
        raise HTTPException(
            status_code=404,
            detail=f"plugin {server_id!r} is not an mcp server",
        )
    return p


def _pid_visible(principal: Principal, pid: Any) -> int | None:
    """内部 PID 只对管理类权限暴露。"""
    if principal is None or pid is None:
        return None
    if principal.has_permission(PERM_MANAGE):
        return int(pid)
    return None


def _validate_arguments(args: Any) -> dict[str, Any]:
    """★ Tool arguments 校验：结构、大小、深度、控制键。

    不做"业务字段白名单"（那属于具体 tool 的 schema），但拦截一切
    可能改变 Server 启动命令 / 环境 / 安全配置的键。
    """
    if args is None:
        return {}
    if not isinstance(args, dict):
        raise HTTPException(
            status_code=422,
            detail=f"arguments must be an object, got {type(args).__name__}",
        )
    if len(args) > MAX_ARGS_KEYS:
        raise HTTPException(
            status_code=422,
            detail=f"too many argument keys ({len(args)} > {MAX_ARGS_KEYS})",
        )
    try:
        raw = json.dumps(args, ensure_ascii=False).encode("utf-8")
    except (TypeError, ValueError) as exc:
        raise HTTPException(
            status_code=422,
            detail=f"arguments not JSON-serializable: {exc}",
        ) from exc
    if len(raw) > MAX_ARGS_BYTES:
        raise HTTPException(
            status_code=422,
            detail=f"arguments too large ({len(raw)} > {MAX_ARGS_BYTES} bytes)",
        )

    def depth(o: Any, d: int = 0) -> int:
        if d > MAX_ARG_DEPTH:
            return d
        if isinstance(o, dict):
            return max((depth(v, d + 1) for v in o.values()), default=d)
        if isinstance(o, list):
            return max((depth(v, d + 1) for v in o), default=d)
        return d

    if depth(args) > MAX_ARG_DEPTH:
        raise HTTPException(
            status_code=422,
            detail=f"arguments nested too deep (> {MAX_ARG_DEPTH})",
        )

    bad = sorted(k for k in args if str(k).lower() in FORBIDDEN_ARG_KEYS)
    if bad:
        raise HTTPException(
            status_code=422,
            detail=f"forbidden argument keys: {bad}",
        )
    return args


def _args_digest(args: dict[str, Any]) -> dict[str, Any]:
    """★ 审计用摘要：只给键名、大小、哈希 —— 不落原始值（可能含敏感路径）。"""
    try:
        raw = json.dumps(args, ensure_ascii=False, sort_keys=True).encode("utf-8")
    except (TypeError, ValueError):
        raw = b""
    return {
        "arg_keys": sorted(str(k) for k in args),
        "arg_bytes": len(raw),
        "arg_sha256_16": hashlib.sha256(raw).hexdigest()[:16],
    }


def _audit_write(root: Path, event: str, payload: dict[str, Any]) -> None:
    """经 Kernel 的审计通道写（复用既有 AuditStore，不另建）。"""
    K._audit(root, event, payload)


def _now() -> float:
    return time.monotonic()


def _dur_ms(t0: float) -> int:
    return int((_now() - t0) * 1000)


def _encode_body(payload: dict[str, Any]) -> bytes:
    """★ 序列化一次，返回 UTF-8 字节。

    这是响应大小判定的唯一数据源：判定用的字节 == 实际发出的字节，
    不存在"先估大小再另序列化一次"的重复分配。
    """
    return json.dumps(payload, ensure_ascii=False,
                      default=str).encode("utf-8")


def _request_id() -> str:
    """当前请求的 request_id（来自 Codex 中间件，缺失时为空）。"""
    try:
        from apps.api.security import current_request_id

        return str(current_request_id() or "")
    except Exception:  # noqa: BLE001
        return ""


# ------------------------------------------------------------------ start / stop


@router.post("/servers/{server_id}/start")
def start_mcp_server(
    server_id: str,
    principal: Principal = Depends(require_principal_for_route),  # noqa: B008
) -> JSONResponse:
    """启动已注册 MCP Server（★ 幂等：重复启动返回同一进程）。"""
    _require_scope(principal, PERM_MANAGE)
    root = _root()
    _plugin_or_404(root, server_id)
    t0 = _now()
    try:
        r = _manager(root).start_server(server_id)
    except MCPManagerError as exc:
        _audit_write(root, "MCP_SERVER_START_FAILED", {
            "plugin_id": server_id, "principal": principal.principal_id,
            "action": "mcp.start", "ok": False,
            "error": str(exc)[:200], "duration_ms": _dur_ms(t0)})
        raise HTTPException(status_code=503, detail=str(exc)) from exc

    state = r.get("state")
    ok = bool(r.get("ok"))
    _audit_write(root, "MCP_SERVER_STARTED" if ok else "MCP_SERVER_START_FAILED", {
        "plugin_id": server_id,
        "principal": principal.principal_id,
        "action": "mcp.start",
        "ok": ok,
        "already_running": bool(r.get("already_running")),
        "state": state,
        "tool_count": len(r.get("tools") or []),
        "error": None if ok else str(r.get("error"))[:200],
        "duration_ms": _dur_ms(t0),
    })
    return JSONResponse({
        "server_id": server_id,
        "action": "start",
        "ok": ok,
        "state": state,
        "already_running": bool(r.get("already_running")),
        "running": state == "RUNNING",
        "process_id": _pid_visible(principal, r.get("process_id")),
        "tool_count": len(r.get("tools") or []),
        "error": None if ok else r.get("error"),
        "duration_ms": _dur_ms(t0),
    })


@router.post("/servers/{server_id}/stop")
def stop_mcp_server(
    server_id: str,
    principal: Principal = Depends(require_principal_for_route),  # noqa: B008
) -> JSONResponse:
    """停止已托管 MCP Server（★ 幂等：未运行时安全返回）。"""
    _require_scope(principal, PERM_MANAGE)
    root = _root()
    _plugin_or_404(root, server_id)
    t0 = _now()
    try:
        r = _manager(root).stop_server(server_id)
    except MCPManagerError as exc:
        _audit_write(root, "MCP_SERVER_STOPPED", {
            "plugin_id": server_id, "principal": principal.principal_id,
            "action": "mcp.stop", "ok": False,
            "error": str(exc)[:200], "duration_ms": _dur_ms(t0)})
        raise HTTPException(status_code=503, detail=str(exc)) from exc

    stopped = bool(r.get("stopped"))
    _audit_write(root, "MCP_SERVER_STOPPED", {
        "plugin_id": server_id,
        "principal": principal.principal_id,
        "action": "mcp.stop",
        "ok": True,
        "already_stopped": not stopped,
        "duration_ms": _dur_ms(t0),
    })
    return JSONResponse({
        "server_id": server_id,
        "action": "stop",
        "ok": True,
        "stopped": stopped,
        "state": "STOPPED",
        "running": False,
        "duration_ms": _dur_ms(t0),
    })


# ------------------------------------------------------------------ call


@router.post("/servers/{server_id}/tools/{tool_name}/call")
def call_mcp_tool(
    server_id: str,
    tool_name: str,
    arguments: dict[str, Any] | None = Body(default=None),  # noqa: B008
    principal: Principal = Depends(require_principal_for_route),  # noqa: B008
) -> JSONResponse:
    """调用已发现且已授权的 MCP Tool。

    ★ 安全要点：
      · Server 必须已注册且属于当前 root
      · Server 必须**已运行**（不自动启动）
      · 工具名必须匹配真实发现结果
      · 继承 Plugin manifest 的 read_files / write_files 门禁
      · arguments 经结构 + 大小 + 控制键校验
      · 每次调用独立审计（参数只记摘要）
    """
    _require_scope(principal, PERM_CALL)
    root = _root()
    _plugin_or_404(root, server_id)
    args = _validate_arguments(arguments)
    digest = _args_digest(args)
    t0 = _now()

    try:
        r = _manager(root).invoke_tool(server_id, tool_name, args)
    except MCPManagerError as exc:
        _audit_write(root, "MCP_TOOL_CALLED", {
            "plugin_id": server_id, "tool": tool_name,
            "principal": principal.principal_id, "action": "mcp.tool.call",
            "ok": False, "error": str(exc)[:200], "duration_ms": _dur_ms(t0),
            **digest})
        raise HTTPException(status_code=503, detail=str(exc)) from exc

    state = r.get("state")
    ok = bool(r.get("ok"))
    _audit_write(root, "MCP_TOOL_CALLED", {
        "plugin_id": server_id,
        "tool": tool_name,
        "principal": principal.principal_id,
        "action": "mcp.tool.call",
        "ok": ok,
        "state": state,
        "denied": bool(r.get("denied")),
        "error": None if ok else str(r.get("error"))[:200],
        "duration_ms": _dur_ms(t0),
        **digest,
    })

    # 状态 → HTTP 码
    if state == "ok":
        # ★ 2026-11-22（T2-C-04D-M-F）: 响应大小限制。
        #
        # 关键点：Tool **已经执行成功**。超限不是执行失败。
        # 若把这当作普通错误返回，客户端可能误以为没执行而重放非幂等操作。
        payload: dict[str, Any] = {
            "server_id": server_id, "tool": tool_name, "state": state,
            "ok": True, "result": r.get("result"),
            "duration_ms": _dur_ms(t0),
        }
        body = _encode_body(payload)
        if len(body) <= MAX_RESPONSE_BYTES:
            return Response(content=body, media_type="application/json")

        # ---- 超限：Tool 已执行，但响应过大 ----
        actual = len(body)
        del body  # 立刻释放大字节串，避免继续持有
        rid = _request_id()
        _audit_write(root, "MCP_TOOL_CALLED", {
            "plugin_id": server_id,
            "tool": tool_name,
            "principal": principal.principal_id,
            "action": "mcp.tool.call",
            "ok": False,
            "state": "response_too_large",
            # ★ 明确记录"已执行"——这是审计与语义的核心
            "executed": True,
            "response_limit_bytes": MAX_RESPONSE_BYTES,
            "response_bytes": actual,
            "error": "response exceeded limit",
            "duration_ms": _dur_ms(t0),
            **digest,
        })
        err = {
            "server_id": server_id,
            "tool": tool_name,
            "ok": False,
            "error": "response_too_large",
            "code": "MCP_RESPONSE_TOO_LARGE",
            # ★ 是否执行：必须是 true，客户端据此**不得**重放
            "executed": True,
            "execution_status": "completed",
            "response_limited": True,
            "response_limit_bytes": MAX_RESPONSE_BYTES,
            "response_bytes": actual,
            "detail": (
                "tool executed successfully but its response exceeded the "
                "HTTP size limit and was discarded; do not retry "
                "non-idempotent operations"
            ),
            "request_id": rid,
        }
        return JSONResponse(status_code=413, content=err)
    if state == "denied":
        return JSONResponse(status_code=403, content={
            "server_id": server_id, "tool": tool_name, "state": state,
            "ok": False, "detail": r.get("error"),
        })
    if state == "tool_not_found":
        return JSONResponse(status_code=404, content={
            "server_id": server_id, "tool": tool_name, "state": state,
            "ok": False, "detail": r.get("error"),
        })
    if state == "not_running":
        return JSONResponse(status_code=409, content={
            "server_id": server_id, "tool": tool_name, "state": state,
            "ok": False, "running": False,
            "detail": "server is not running; POST .../start first",
        })
    # tool_error / error / start_failed
    return JSONResponse(status_code=502, content={
        "server_id": server_id, "tool": tool_name, "state": state,
        "ok": False, "detail": r.get("error"),
        "result": r.get("result"),
    })


#: Codex 装配入口：`app.include_router(MCP_WRITE_ROUTER)`
MCP_WRITE_ROUTER = router

__all__ = ["MCP_WRITE_PREFIX", "MCP_WRITE_ROUTER", "PERM_CALL", "PERM_MANAGE", "router"]
