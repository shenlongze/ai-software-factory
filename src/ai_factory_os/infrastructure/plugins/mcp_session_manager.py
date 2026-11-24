"""MCP Session Manager —— 应用级会话管理（T2-C-04B）。

## 为什么需要它

`MCPAdapter`（T2-B-03）的会话存在**实例内存**里。CLI 短任务够用，
但 HTTP 是跨请求的：

    请求1  start     → 起进程 A
    请求2  call_tool → 新 Adapter 实例 ⇒ 找不到 A ⇒ 再起一个进程

而且 `MCPAdapter.start()` **全程无锁**：两个并发请求会各自起一个进程。

## 本模块解决什么

1. **应用级单例**（按 root 隔离），而非模块级全局变量
2. **每 Server 一把锁**，不同 Server 互不阻塞
3. **状态机**（STOPPED/STARTING/RUNNING/STOPPING/FAILED/PROCESS_EXITED/UNKNOWN），
   状态**以进程事实为准**，不只看内存标记
4. **显式生命周期**：`shutdown()` 幂等，可挂 FastAPI lifespan
5. **只读操作绝不启动进程**

## 不做

- 不做分布式会话（单进程内共享；多 Worker 有限制，见 `deployment_limits()`）
- 不引入 Redis / DB / 常驻守护进程
- 不绕过 Kernel 权限（`call_tool` 仍委托 `MCPAdapter.call_tool`）
- 不在 import 时启动任何进程

## 兼容

`MCPAdapter` 保持不变（CLI 依赖它）。本模块**包住**它，
同一 root 内复用**同一个 Adapter 实例**（这样会话才能跨调用保持）。
"""

from __future__ import annotations

import logging
import os
import threading
import time
import uuid
from dataclasses import dataclass
from enum import Enum
from pathlib import Path
from typing import Any

from ai_factory_os.infrastructure.plugins import kernel as K
from ai_factory_os.infrastructure.plugins.mcp_runtime import (
    MCPAdapter,
    MCPAdapterError,
)

_LOG = logging.getLogger(__name__)


# ------------------------------------------------------------------ 状态模型


class ServerState(str, Enum):
    """MCP Server 生命周期状态（★ 以进程事实为准）。"""

    STOPPED = "STOPPED"                  # 未启动 / 已正常停止
    STARTING = "STARTING"                # 正在拉起进程
    RUNNING = "RUNNING"                  # 进程存活 + 协议已握手
    STOPPING = "STOPPING"                # 正在终止
    FAILED = "FAILED"                    # 启动失败 / 会话不可用
    PROCESS_EXITED = "PROCESS_EXITED"    # 曾有会话，但进程已退出
    UNKNOWN = "UNKNOWN"                  # 无法判定（如查询异常）


#: 允许 start 的前置状态
_STARTABLE = {ServerState.STOPPED, ServerState.FAILED, ServerState.PROCESS_EXITED}


@dataclass
class SessionRecord:
    """一条会话事实记录（★ 可审计、可诊断）。"""

    server_id: str
    plugin_id: str
    root: str
    session_id: str = ""
    process_id: int | None = None
    started_at: float = 0.0

    def to_dict(self) -> dict[str, Any]:
        return {
            "server_id": self.server_id,
            "plugin_id": self.plugin_id,
            "root": self.root,
            "session_id": self.session_id,
            "process_id": self.process_id,
            "started_at": self.started_at,
        }


# ------------------------------------------------------------------ Manager


class MCPManagerError(RuntimeError):
    """Manager 层错误（状态不允许 / 未初始化 / 已关闭）。"""


class MCPSessionManager:
    """一个应用实例内的 MCP Server 会话管理器。

    ★ **不是全局单例**：由应用（FastAPI lifespan / CLI）显式创建与关闭。
      同一进程内请通过 `get_manager(root)` 获取同一实例，避免多份状态。
    """

    def __init__(self, root: Path | str, *, adapter: MCPAdapter | None = None) -> None:
        self.root = Path(root)
        #: 复用同一个 Adapter 实例 —— 会话才能跨调用保持
        self._adapter = adapter if adapter is not None else MCPAdapter(self.root)
        #: server_id(=plugin_id) → SessionRecord（仅元数据；进程实体在 adapter 里）
        self._records: dict[str, SessionRecord] = {}
        #: ★ **每 Server 一把锁** —— 不同 Server 互不阻塞
        self._locks: dict[str, threading.RLock] = {}
        #: 本次启动的超时覆盖（不写回 manifest，不影响其他调用）
        self._timeout_overrides: dict[str, float] = {}
        #: 保护 _locks / _records 字典本身（极短临界区）
        self._meta_lock = threading.RLock()
        self._closed = False
        self._instance_id = uuid.uuid4().hex[:12]
        self._owner_pid = os.getpid()

    # -------------------------------------------------------------- 内部

    def _lock_for(self, server_id: str) -> threading.RLock:
        with self._meta_lock:
            lk = self._locks.get(server_id)
            if lk is None:
                lk = threading.RLock()
                self._locks[server_id] = lk
            return lk

    def _ensure_open(self) -> None:
        if self._closed:
            raise MCPManagerError("MCP session manager 已关闭")

    def _record_of(self, server_id: str) -> SessionRecord | None:
        with self._meta_lock:
            return self._records.get(server_id)

    # -------------------------------------------------------------- 状态判定

    def get_server_status(self, server_id: str) -> dict[str, Any]:
        """★ 真实状态：**以进程事实为准**，不只看内存标记。

        只读 —— 绝不启动进程、绝不写盘。
        """
        self._ensure_open()
        rec = self._record_of(server_id)
        lock = self._lock_for(server_id)
        with lock:
            # 没有记录 ⇒ 从未启动
            if rec is None:
                return self._status_payload(server_id, ServerState.STOPPED,
                                            None, reason="never started")

            session = self._adapter.session(server_id)
            if session is None:
                # 有记录但 adapter 里没有会话：可能已 stop，也可能进程死了
                return self._status_payload(
                    server_id, ServerState.PROCESS_EXITED, rec,
                    reason="session not found in adapter (process exited or stopped)")
            if not session.alive():
                return self._status_payload(
                    server_id, ServerState.PROCESS_EXITED, rec,
                    reason="process is not alive")
            pid = getattr(session.client._proc, "pid", None)
            if pid != rec.process_id:
                # 进程换了（自动重启）⇒ 更新记录
                rec.process_id = pid
                rec.started_at = time.time()
                rec.session_id = uuid.uuid4().hex[:12]
            return self._status_payload(server_id, ServerState.RUNNING, rec,
                                        reason="process alive and handshaked")

    @staticmethod
    def _status_payload(server_id: str, state: ServerState,
                        rec: SessionRecord | None, *,
                        reason: str = "") -> dict[str, Any]:
        out: dict[str, Any] = {
            "server_id": server_id,
            "state": state.value,
            "reason": reason,
        }
        if rec is not None:
            out.update({
                "plugin_id": rec.plugin_id,
                "root": rec.root,
                "session_id": rec.session_id,
                "process_id": rec.process_id,
                "started_at": rec.started_at,
            })
        return out

    # -------------------------------------------------------------- 启动

    def start_server(self, server_id: str, *, timeout: float | None = None) -> dict[str, Any]:
        """启动 MCP Server（**并发安全 + 幂等**）。

        ★ 同一 Server 用一把锁串行化 ⇒ 并发 start 不会起两个进程。
        """
        self._ensure_open()
        lock = self._lock_for(server_id)
        with lock:
            # 已 RUNNING ⇒ 直接返回（不重复启动）
            cur = self.get_server_status(server_id)
            if cur["state"] == ServerState.RUNNING.value:
                return {"ok": True, "already_running": True, **cur}

            rec = self._record_of(server_id)
            if rec is None:
                rec = SessionRecord(server_id=server_id, plugin_id=server_id,
                                    root=str(self.root))
                with self._meta_lock:
                    self._records[server_id] = rec

            try:
                ov = timeout
                if ov is None:
                    with self._meta_lock:
                        ov = self._timeout_overrides.get(server_id)
                session = self._adapter.start(server_id, timeout=ov)
            except MCPAdapterError as exc:
                with self._meta_lock:
                    self._records[server_id] = rec
                return {"ok": False, "state": ServerState.FAILED.value,
                        "server_id": server_id, "error": str(exc)}

            rec.process_id = getattr(session.client._proc, "pid", None)
            rec.started_at = time.time()
            rec.session_id = uuid.uuid4().hex[:12]
            return {
                "ok": True,
                "already_running": False,
                "server_id": server_id,
                "state": ServerState.RUNNING.value,
                "session_id": rec.session_id,
                "process_id": rec.process_id,
                "started_at": rec.started_at,
                "tools": session.tool_names(),
            }

    def _apply_timeout(self, server_id: str, timeout: float) -> None:
        """为该 Server 设定本次启动的连接超时。

        ★ 2026-11-22: 原实现改 `get_plugin()` 返回值 —— 那是**内存副本**，
          `MCPAdapter` 会重新读盘，改动根本不生效 ✗
          改为写入 Manager 自己的覆盖表，由 `_start_with_timeout` 传入 Adapter。
        """
        with self._meta_lock:
            self._timeout_overrides[server_id] = float(timeout)

    def get_or_create_session(self, server_id: str) -> dict[str, Any]:
        """取会话；没有就建（start_server 幂等，天然满足）。"""
        return self.start_server(server_id)

    # -------------------------------------------------------------- 停止

    def stop_server(self, server_id: str, *, reason: str = "requested") -> dict[str, Any]:
        """停止 MCP Server（**幂等**）。"""
        self._ensure_open()
        lock = self._lock_for(server_id)
        with lock:
            stopped = self._adapter.stop(server_id, reason=reason)
            with self._meta_lock:
                self._records.pop(server_id, None)
            return {
                "ok": True,
                "stopped": stopped,
                "server_id": server_id,
                "state": ServerState.STOPPED.value,
                "note": "no active session" if not stopped else "stopped",
            }

    def restart_server(self, server_id: str) -> dict[str, Any]:
        """重启（仅在可控生命周期内提供：stop → start，全程持同一把锁）。"""
        self._ensure_open()
        lock = self._lock_for(server_id)
        with lock:
            self._adapter.stop(server_id, reason="restart")
            with self._meta_lock:
                self._records.pop(server_id, None)
            return self.start_server(server_id)

    # -------------------------------------------------------------- 查询（只读）

    def list_servers(self) -> dict[str, Any]:
        """列出 MCP 类插件（★ 只读：不启动进程、不写盘）。"""
        self._ensure_open()
        plugins = K.list_plugins(self.root, type="mcp")
        out = []
        for p in plugins:
            pid = str(p.get("plugin_id") or "")
            st = self.get_server_status(pid)
            out.append({
                "server_id": pid,
                "plugin_id": pid,
                "name": p.get("name"),
                "version": p.get("version"),
                "plugin_status": p.get("status"),
                "state": st["state"],
                "process_id": st.get("process_id"),
            })
        return {"count": len(out), "servers": out}

    def peek_tools(self, server_id: str) -> dict[str, Any]:
        """★ 2026-11-22（T2-C-04C-M）: **纯只读**取工具列表 —— **绝不启动进程**。

        与 `list_tools()` 的区别：
          · `list_tools()`  未运行时会 start（"要工具必须连上"的语义，CLI 用）
          · `peek_tools()`  未运行就返回 not_running，**不启动、不写盘、不改状态**

        返回 `state` 明确区分四种情况（任务要求）：
          · `not_running`   —— Server 未启动，尚无工具信息
          · `running`       —— 已启动且工具列表来自真实 tools/list
          · `stale`         —— 进程已退出，缓存是历史值（不可当作当前能力）
          · `unavailable`   —— 会话异常，无法给出工具信息
        """
        self._ensure_open()
        rec = self._record_of(server_id)
        lock = self._lock_for(server_id)
        with lock:
            if rec is None:
                return {"ok": True, "server_id": server_id, "state": "not_running",
                        "count": 0, "stale": False, "tools": [],
                        "reason": "server never started"}
            session = self._adapter.session(server_id)
            if session is None:
                return {"ok": True, "server_id": server_id, "state": "stale",
                        "count": 0, "stale": True, "tools": [],
                        "reason": "process exited; no cached tools retained"}
            if not session.alive():
                return {"ok": True, "server_id": server_id, "state": "stale",
                        "count": len(session.tools), "stale": True,
                        "tools": self._tool_payload(session.tools),
                        "reason": "process exited; cached tools are historical"}
            return {"ok": True, "server_id": server_id, "state": "running",
                    "count": len(session.tools), "stale": False,
                    "tools": self._tool_payload(session.tools),
                    "reason": "live tools/list from running server"}

    @staticmethod
    def _tool_payload(tools: list[Any]) -> list[dict[str, Any]]:
        return [
            {"name": getattr(t, "name", ""),
             "description": getattr(t, "description", ""),
             "input_schema": getattr(t, "input_schema", {})}
            for t in tools
        ]

    def list_tools(self, server_id: str) -> dict[str, Any]:
        """列工具（★ 若未运行则先启动 —— 这是"要工具必须连上"的语义）。

        调用方若只想看状态，请用 `get_server_status`（纯只读）。
        """
        self._ensure_open()
        started = self.start_server(server_id)
        if not started.get("ok"):
            return {"ok": False, "server_id": server_id,
                    "error": started.get("error"), "tools": []}
        session = self._adapter.session(server_id)
        if session is None:
            return {"ok": False, "server_id": server_id,
                    "error": "session unavailable", "tools": []}
        return {
            "ok": True,
            "server_id": server_id,
            "count": len(session.tools),
            "tools": [
                {"name": getattr(t, "name", ""),
                 "description": getattr(t, "description", ""),
                 "input_schema": getattr(t, "input_schema", {})}
                for t in session.tools
            ],
        }

    # -------------------------------------------------------------- 调用

    def invoke_tool(self, server_id: str, tool: str,
                    arguments: dict[str, Any] | None = None, *,
                    allow_autostart: bool = False) -> dict[str, Any]:
        """★ 2026-11-22（T2-C-04D）: HTTP 写 API 用的受控调用。

        与 `call_tool()` 的区别：
          · `call_tool()`  未运行会**自动 start**（CLI 语义：要调用就得连上）
          · `invoke_tool()` 默认 `allow_autostart=False` ⇒ **不启动进程**，
            未运行直接返回 `not_running`，让 HTTP 调用方显式先调 start API

        ★ 为什么必须区分：HTTP 请求不得隐含启动外部进程。
          客户端发一次 tool call 就拉起 npx 下载/执行进程，是不可接受的副作用。

        返回 `state` 让调用方区分关键情形：
          · `not_running`      —— 未启动，**未执行**
          · `ok`               —— 执行成功
          · `tool_error`       —— 执行返回 isError
          · `denied`           —— 权限门禁拒绝（继承 Plugin permissions）
          · `tool_not_found`   —— 工具不在已发现列表（防伪造）
        """
        self._ensure_open()
        lock = self._lock_for(server_id)
        with lock:
            rec = self._record_of(server_id)
            session = self._adapter.session(server_id)
            running = bool(rec is not None and session is not None and session.alive())

            if not running:
                if not allow_autostart:
                    return {"ok": False, "state": "not_running",
                            "server_id": server_id, "tool": tool,
                            "error": "server is not running; call start first"}
                started = self.start_server(server_id)
                if not started.get("ok"):
                    return {"ok": False, "state": "start_failed",
                            "server_id": server_id, "tool": tool,
                            "error": started.get("error")}
                session = self._adapter.session(server_id)
                if session is None:
                    return {"ok": False, "state": "start_failed",
                            "server_id": server_id, "tool": tool,
                            "error": "session unavailable after start"}

            if session is None:  # 防御：类型收窄（上面已排除）
                return {"ok": False, "state": "error",
                        "server_id": server_id, "tool": tool,
                        "error": "session unavailable"}

            # ★ 防伪造：工具名必须来自**真实发现**结果
            known = {getattr(t, "name", "") for t in session.tools}
            if tool not in known:
                return {"ok": False, "state": "tool_not_found",
                        "server_id": server_id, "tool": tool,
                        "error": (f"tool {tool!r} not discovered on this server "
                                  f"({len(known)} tools known)")}

            try:
                result = self._adapter.call_tool(server_id, tool, arguments or {})
            except PermissionError as exc:
                return {"ok": False, "state": "denied", "denied": True,
                        "server_id": server_id, "tool": tool, "error": str(exc)}
            except Exception as exc:  # noqa: BLE001
                return {"ok": False, "state": "error", "server_id": server_id,
                        "tool": tool, "error": f"{type(exc).__name__}: {exc}"}
            ok = not bool(result.get("isError"))
            return {"ok": ok, "state": "ok" if ok else "tool_error",
                    "server_id": server_id, "tool": tool, "result": result}

    def call_tool(self, server_id: str, tool: str,
                  arguments: dict[str, Any] | None = None) -> dict[str, Any]:
        """调工具（★ 持该 Server 的锁 ⇒ 并发调用不会协议消息错乱）。

        权限检查仍由 `MCPAdapter.call_tool` 执行（继承 Plugin 的 permissions）。
        """
        self._ensure_open()
        lock = self._lock_for(server_id)
        with lock:
            st = self.get_server_status(server_id)
            if st["state"] != ServerState.RUNNING.value:
                started = self.start_server(server_id)
                if not started.get("ok"):
                    return {"ok": False, "error": started.get("error")}
            try:
                result = self._adapter.call_tool(server_id, tool, arguments or {})
            except PermissionError as exc:
                return {"ok": False, "denied": True, "error": str(exc)}
            except Exception as exc:  # noqa: BLE001
                return {"ok": False,
                        "error": f"{type(exc).__name__}: {exc}"}
            return {"ok": not bool(result.get("isError")), "result": result}

    # -------------------------------------------------------------- 生命周期

    def shutdown(self) -> dict[str, Any]:
        """关闭全部托管 Server（**幂等**）。

        ★ 设计为可挂 FastAPI lifespan 的 shutdown 钩子（本轮不接入）。
        """
        if self._closed:
            return {"ok": True, "already_closed": True, "stopped": 0}
        self._closed = True
        n = self._adapter.stop_all()
        with self._meta_lock:
            self._records.clear()
            self._locks.clear()
        return {"ok": True, "already_closed": False, "stopped": n}

    @property
    def closed(self) -> bool:
        return self._closed

    def deployment_limits(self) -> dict[str, Any]:
        """★ 多进程部署边界（如实说明，不假装已解决）。"""
        return {
            "scope": "single-process",
            "shares_sessions_across_requests": True,
            "safe_with_multiple_uvicorn_workers": False,
            "reason": (
                "会话（子进程句柄）只存在于本进程内存。多 Worker 会各自"
                "持有一份 Manager ⇒ 同一 Server 可能被启动多次，"
                "且请求落到不同 Worker 时找不到别的 Worker 的会话。"
            ),
            "safe_with_multiple_gateway_processes": False,
            "supports_session_ownership_detection": False,
            "migration_path": [
                "单进程部署（--workers 1 / 不启用多进程）",
                "未来：独立 MCP Runtime Daemon（跨进程共享会话）",
                "或：外部 Session Store（Redis/DB）记录 owner + pid，请求路由到 owner",
            ],
            "owner_pid": self._owner_pid,
            "instance_id": self._instance_id,
        }


# ------------------------------------------------------------------ 进程内入口

_MANAGERS: dict[str, MCPSessionManager] = {}
_MANAGERS_LOCK = threading.RLock()


def get_manager(root: Path | str) -> MCPSessionManager:
    """取该 root 的进程内 Manager（同一 root 复用同一实例）。

    ★ 不是"无条件全局单例"：以 **root 为键**，不同数据根不相干；
      应用可在 lifespan 里 `shutdown_all_managers()` 统一关闭。
    """
    key = str(Path(root).resolve())
    with _MANAGERS_LOCK:
        m = _MANAGERS.get(key)
        if m is None or m.closed:
            m = MCPSessionManager(key)
            _MANAGERS[key] = m
        return m


def shutdown_all_managers() -> dict[str, Any]:
    """关闭所有 root 的 Manager（幂等）。"""
    with _MANAGERS_LOCK:
        managers = list(_MANAGERS.items())
        _MANAGERS.clear()
    total = 0
    for _k, m in managers:
        try:
            total += int(m.shutdown().get("stopped") or 0)
        except Exception:  # noqa: BLE001
            _LOG.warning("shutdown manager 失败", exc_info=True)
    return {"ok": True, "managers": len(managers), "stopped": total}
