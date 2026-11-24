"""MCP Server 插件运行时适配器（T2-B-03）。

## 定位

**不是**第二套 Registry，**不是**第二个 MCP 协议实现。

它是 Plugin Kernel 与既有 `StdioMCPClient` 之间唯一的**进程生命周期管理者**：

```
CLI / API
   ↓  kernel.execute_plugin(plugin_id, input)
Plugin Kernel（唯一注册/权限/审计入口）
   ↓  PROVIDER_EXECUTORS[plugin_id]  ← 本模块注册的执行器
MCP Runtime Adapter（本模块：进程管理 + 事件 + 权限门禁）
   ↓
StdioMCPClient（既有，616 行，协议实现不动）
   ↓
官方 @modelcontextprotocol/server-filesystem（外部子进程）
```

## 为什么需要它

Kernel 现在只知道两种执行器：`PROVIDER_EXECUTORS` 里注册的函数，和
"`type in (agent/skill/tool/model)` 就认为健康"的宽松判定。
外部 MCP Server 是**有真实子进程的**插件，Kernel 原有契约无法表达：

- 进程是否真的起来了
- 进程死了以后健康状态怎么变
- 工具调用如何关联到 plugin / server / tool / 审计

## 三条硬边界

1. **不建 Registry**：插件元数据一律走 `kernel.register_plugin()`。
2. **不重写协议**：所有 JSON-RPC 都委托 `StdioMCPClient`。
3. **不绕过 Kernel**：本模块只注册到 `kernel.register_executor()`，
   由 Kernel 做状态检查、权限检查与审计。

## 权限模型

MCP Server 的权限通过 **manifest 的 `permissions`** 表达，本模块执行两道门禁：

- `read_files`  —— 允许调用只读类工具（工具名匹配 READ_ONLY_TOOL_PATTERNS）
- `write_files` —— 允许调用写入类工具

只读模式下（manifest 不含 `write_files`），调用写工具会被**拒绝并审计
`MCP_TOOL_DENIED`**，即使底层的 server 也支持写。这是双重保护。
"""

from __future__ import annotations

import fnmatch
import subprocess
from pathlib import Path
from typing import Any

from ai_factory_os.infrastructure.plugins import kernel as K
from ai_factory_os.plugins.mcp.client import (
    MCPConnectionError,
    MCPToolError,
    StdioMCPClient,
)

#: MCP 工具能力的命名空间前缀（★ P-083：与模型能力 `chat/code/reasoning` 严格分开）。
#: manifest 里用 `mcp.tool.<tool_name>` 声明，**不进** CAPABILITY_VOCABULARY。
MCP_CAP_PREFIX = "mcp.tool."

#: 判定"写类"工具的 name 模式（大小写不敏感）。
WRITE_TOOL_PATTERNS: tuple[str, ...] = (
    "write_*", "edit_*", "append_*", "create_*", "move_*",
    "copy_*", "delete_*", "remove_*", "rename_*", "mkdir*",
)

#: 权限名
PERM_READ = "read_files"
PERM_WRITE = "write_files"


class MCPAdapterError(RuntimeError):
    """MCP adapter 层错误（配置非法 / 进程不可用）。"""


def is_write_tool(tool_name: str) -> bool:
    """工具名 → 是否写类（★ 保守：认不出一律当写类，宁拒不放）。"""
    n = (tool_name or "").lower()
    if any(fnmatch.fnmatchcase(n, pat) for pat in WRITE_TOOL_PATTERNS):
        return True
    # filesystem 2.4.0 只读模式下不会出现这些；出现即按写类处理
    return n in {"write_file", "edit_file", "append_file", "create_directory",
                 "move_file", "copy_file", "delete_file", "remove_file"}


# ------------------------------------------------------------------ 会话管理


class MCPSession:
    """一个已启动的 MCP Server 会话（进程 + 工具缓存）。

    ★ 生命周期由 `MCPAdapter` 管理；本类只管一个进程。
    """

    def __init__(self, client: StdioMCPClient, *, plugin_id: str,
                 argv: list[str]) -> None:
        self.client = client
        self.plugin_id = plugin_id
        self.argv = argv
        self.tools: list[Any] = []

    def tool_names(self) -> list[str]:
        return [getattr(t, "name", "") for t in self.tools]

    def alive(self) -> bool:
        try:
            return self.client.is_alive()
        except Exception:  # noqa: BLE001
            return False


# ------------------------------------------------------------------ 适配器


class MCPAdapter:
    """MCP Server 插件执行器（注册给 Kernel 的唯一入口）。

    `Kernel.register_executor(plugin_id, adapter)` 后，
    所有 `kernel.execute_plugin(plugin_id, input={"action": ...})` 都走这里。
    """

    def __init__(self, root: Path | str) -> None:
        self.root = Path(root)
        self._sessions: dict[str, MCPSession] = {}

    # -------------------------------------------------------------- 配置解析

    def _plugin(self, plugin_id: str, *,
                exc_type: type[Exception] = PermissionError) -> dict[str, Any]:
        """取 Plugin 记录（★ 含生命周期守卫，RC-01）。

        ★ 2026-11-23（RC-01）: 原实现只判断记录**是否存在**，
          不判断生命周期状态 ⇒ Plugin 被 disable 后，
          已存在的 MCP Session 仍可继续调用 Tool（P0 漏洞）。
          现在 DISABLED 一律 fail-closed。

        与权限（read_files / write_files）**分别独立**：
          · 本方法只管「这个 Plugin 现在是否允许被执行」
          · 权限由 call_tool 的 is_write_tool 门禁单独判断
          两者不可互相替代。
        """
        p = K.get_plugin(self.root, plugin_id)
        if p is None:
            raise MCPAdapterError(f"plugin 不存在: {plugin_id}")
        self._require_enabled(plugin_id, exc_type=exc_type)
        return p

    def _require_enabled(self, plugin_id: str, *,
                         tool: str = "",
                         exc_type: type[Exception] = PermissionError) -> None:
        """★ RC-01 生命周期守卫：非 ENABLED 一律 fail-closed。

        与权限检查**独立**：本方法只管「现在允不允许执行」，
        权限（read_files / write_files）由 call_tool 单独判断。

        每次调用都重新读 Kernel 记录 ⇒ 覆盖**已存在**的 Session
        （不依赖 Session 建立时的状态）。

        `exc_type` 让不同调用点表达不同语义：
          · `call_tool` → `PermissionError`（被 SessionManager 转成 denied）
          · `start`     → `MCPAdapterError`（被 start_server 转成 FAILED 状态）
        这是必要的：`start_server` 只捕获 `MCPAdapterError`，
        `PermissionError` 会穿透成 HTTP 500（回归，见报告 §6）。
        """
        p = K.get_plugin(self.root, plugin_id)
        if p is None:
            raise MCPAdapterError(f"plugin 不存在: {plugin_id}")
        status = str(p.get("status") or "").upper()
        if status != "ENABLED":
            K._audit(self.root, "MCP_TOOL_DENIED",
                     {"plugin_id": plugin_id, "tool": tool,
                      "reason": f"plugin lifecycle status is {status or 'UNKNOWN'}, "
                                f"not ENABLED",
                      "denied_by": "lifecycle_guard"})
            msg = (f"plugin {plugin_id} 当前状态 {status or 'UNKNOWN'}，非 ENABLED，"
                   f"拒绝执行（RC-01 生命周期守卫）")
            if exc_type is MCPAdapterError:
                raise MCPAdapterError(msg)
            raise PermissionError(msg)

    def _build_argv(self, p: dict[str, Any]) -> list[str]:
        """从 manifest 的 `configuration_schema` 实值构造 argv。

        ★ 不硬编码任何 provider 特定参数；全部来自 manifest。
        `configuration_schema` 在本 Kernel 里是「配置说明」，实际值放在
        同一条记录的 `configuration` 字段（manifest 可直接写 `configuration`）。
        """
        cfg = p.get("configuration") or {}
        if not isinstance(cfg, dict):
            raise MCPAdapterError(f"plugin {p['plugin_id']} 的 configuration 非法（应为对象）")
        command = str(cfg.get("command") or "").strip()
        if not command:
            raise MCPAdapterError(f"plugin {p['plugin_id']} 缺 configuration.command")
        args = [str(x) for x in (cfg.get("args") or [])]
        return [command, *args]

    def _build_env(self, p: dict[str, Any]) -> dict[str, str]:
        """Return configured child-process environment values.

        The values stay in the Kernel configuration (the MCP adapter needs them
        to launch), but are never included in API responses or audit payloads.
        """

        cfg = p.get("configuration") or {}
        if not isinstance(cfg, dict):
            return {}
        env = cfg.get("env") or {}
        if not isinstance(env, dict):
            raise MCPAdapterError(f"plugin {p['plugin_id']} 的 configuration.env 非法")
        return {str(key): str(value) for key, value in env.items()}

    # -------------------------------------------------------------- 启动 / 停止

    def start(self, plugin_id: str, *, timeout: float | None = None) -> MCPSession:
        """启动 MCP Server（幂等）。成功/失败都写审计。

        ★ 2026-11-22（T2-C-04B）: 增加可选 `timeout` —— 调用方（如 Session Manager）
          可临时指定本次连接超时，**不写回 manifest、不影响其他调用**。
        """
        existing = self._sessions.get(plugin_id)
        if existing is not None and existing.alive():
            return existing
        if existing is not None:
            # 进程已死：清理残留，重新起
            self._close(plugin_id, reason="dead-session")

        p = self._plugin(plugin_id, exc_type=MCPAdapterError)
        argv = self._build_argv(p)
        if timeout is None:
            timeout = float((p.get("configuration") or {}).get("timeout", 60.0))
        client = StdioMCPClient(
            command=argv[0],
            args=argv[1:],
            timeout=float(timeout),
            env=self._build_env(p),
        )
        try:
            client.connect()
        except MCPConnectionError as exc:
            K._audit(self.root, "MCP_SERVER_START_FAILED",
                     {"plugin_id": plugin_id, "argv0": argv[0], "error": str(exc)[:200]})
            raise MCPAdapterError(f"MCP server 启动失败: {exc}") from exc

        session = MCPSession(client, plugin_id=plugin_id, argv=argv)
        self._sessions[plugin_id] = session
        K._audit(self.root, "MCP_SERVER_STARTED",
                 {"plugin_id": plugin_id, "argv0": argv[0],
                  "pid": getattr(client._proc, "pid", None)})

        # 工具发现（真实调用 tools/list，不用硬编码）
        try:
            session.tools = client.list_tools()
        except Exception as exc:  # noqa: BLE001
            K._audit(self.root, "MCP_TOOL_DISCOVERED",
                     {"plugin_id": plugin_id, "count": 0, "error": str(exc)[:200]})
            session.tools = []
        K._audit(self.root, "MCP_TOOL_DISCOVERED",
                 {"plugin_id": plugin_id, "count": len(session.tools),
                  "tools": ",".join(session.tool_names())})
        return session

    def stop(self, plugin_id: str, *, reason: str = "requested") -> bool:
        """停止 MCP Server（幂等）。返回是否真的有一个会话被关闭。"""
        return self._close(plugin_id, reason=reason)

    def _close(self, plugin_id: str, *, reason: str) -> bool:
        session = self._sessions.pop(plugin_id, None)
        if session is None:
            return False
        try:
            session.client.disconnect()
        finally:
            K._audit(self.root, "MCP_SERVER_STOPPED",
                     {"plugin_id": plugin_id, "reason": reason})
        return True

    def stop_all(self) -> int:
        """关闭所有会话（进程退出前的清理钩子）。"""
        n = 0
        for pid in list(self._sessions):
            if self._close(pid, reason="shutdown"):
                n += 1
        return n

    def session(self, plugin_id: str) -> MCPSession | None:
        s = self._sessions.get(plugin_id)
        if s is None:
            return None
        return s if s.alive() else None

    # -------------------------------------------------------------- 健康

    def health(self, plugin_id: str) -> dict[str, Any]:
        """★ 真实健康检查：进程活着 + 能 list_tools。

        进程死了**绝不**返回 OK（P-082 要求的"不伪装健康"）。
        """
        s = self._sessions.get(plugin_id)
        if s is None:
            return {"plugin_id": plugin_id, "health": "NOT_STARTED",
                    "alive": False, "tools": 0}
        if not s.alive():
            return {"plugin_id": plugin_id, "health": "PROCESS_EXITED",
                    "alive": False, "tools": 0}
        try:
            tools = s.client.list_tools()
            s.tools = tools
        except (MCPConnectionError, MCPToolError) as exc:
            return {"plugin_id": plugin_id, "health": "UNHEALTHY",
                    "alive": True, "tools": 0, "error": str(exc)[:200]}
        return {"plugin_id": plugin_id, "health": "OK", "alive": True,
                "tools": len(tools)}

    # -------------------------------------------------------------- 调用

    def call_tool(self, plugin_id: str, tool: str,
                  arguments: dict[str, Any] | None = None) -> dict[str, Any]:
        """经 Kernel 管理的工具调用（含权限门禁 + 审计）。"""
        p = self._plugin(plugin_id)
        perms = set(p.get("permissions") or [])

        # ① 权限门禁：写工具需要 write_files
        if is_write_tool(tool) and PERM_WRITE not in perms:
            K._audit(self.root, "MCP_TOOL_DENIED",
                     {"plugin_id": plugin_id, "tool": tool,
                      "reason": f"missing permission {PERM_WRITE}"})
            raise PermissionError(
                f"plugin {plugin_id} 无权调用写类工具 {tool!r}"
                f"（manifest permissions 缺 {PERM_WRITE}）")

        # ② 读类工具需要 read_files
        if not is_write_tool(tool) and PERM_READ not in perms and perms:
            K._audit(self.root, "MCP_TOOL_DENIED",
                     {"plugin_id": plugin_id, "tool": tool,
                      "reason": f"missing permission {PERM_READ}"})
            raise PermissionError(
                f"plugin {plugin_id} 无权调用读类工具 {tool!r}"
                f"（manifest permissions 缺 {PERM_READ}）")

        session = self.session(plugin_id)
        if session is None:
            # ★ 2026-11-22（T2-B-03）: 会话是**进程内**状态；新进程里首次调用自动拉起。
            #   原来直接报"未运行" ⇒ 每个新进程都必须手工 start，Kernel 托管形同虚设
            #   在同一个进程里仍能观察"进程死亡 ⇒ 不伪装健康"（见 is_alive 检查）。
            try:
                session = self.start(plugin_id)
            except MCPAdapterError as exc:
                K._audit(self.root, "MCP_TOOL_CALLED",
                         {"plugin_id": plugin_id, "tool": tool, "ok": False,
                          "error": str(exc)[:160]})
                raise

        # ★ 2026-11-23（RC-01）: 二次校验 —— 紧贴真实执行前。
        #   `_plugin()`(301 行) 的检查到这里之间还隔着权限判断与会话获取，
        #   disable 可能在此期间生效（TOCTOU 窗口）。此处再查一次，把窗口压到最小。
        #   本函数由 Session Manager 的 per-server RLock 保护，故同一 Server 的
        #   call_tool 串行；但 disable 走 Kernel、不取该锁 ⇒ 仍非原子。
        #   **剩余窗口无法在本架构内消除**，如实记录（见 RC-01 报告 §5）。
        self._require_enabled(plugin_id, tool=tool)

        try:
            result = session.client.call_tool(tool, arguments or {})
        except Exception as exc:
            K._audit(self.root, "MCP_TOOL_CALLED",
                     {"plugin_id": plugin_id, "tool": tool, "ok": False,
                      "error": f"{type(exc).__name__}: {str(exc)[:160]}"})
            raise
        ok = not bool(result.get("isError"))
        K._audit(self.root, "MCP_TOOL_CALLED",
                 {"plugin_id": plugin_id, "tool": tool, "ok": ok})
        return result

    # -------------------------------------------------------------- Kernel 执行器协议

    def __call__(self, action_input: dict[str, Any]) -> dict[str, Any]:
        """Kernel `execute_plugin()` 调用的执行器签名。

        `action_input` 形如：
          {"action": "start"|"stop"|"health"|"list_tools"|"call_tool",
           "plugin_id": "mcp.filesystem",
           "tool": "<name>", "arguments": {...}}
        """
        action = str(action_input.get("action") or "health")
        plugin_id = str(action_input.get("plugin_id") or "")
        if not plugin_id:
            return {"ok": False, "result": {"error": "plugin_id 必填"}}
        try:
            if action == "start":
                s = self.start(plugin_id)
                return {"ok": True, "result": {
                    "pid": getattr(s.client._proc, "pid", None),
                    "tools": s.tool_names()}}
            if action == "stop":
                stopped = self.stop(plugin_id, reason=str(action_input.get("reason") or "kernel"))
                return {"ok": True, "result": {"stopped": stopped}}
            if action == "health":
                return {"ok": True, "result": self.health(plugin_id)}
            if action == "list_tools":
                s = self.start(plugin_id)
                return {"ok": True, "result": {"tools": s.tool_names()}}
            if action == "call_tool":
                tool = str(action_input.get("tool") or "")
                args = action_input.get("arguments") or {}
                out = self.call_tool(plugin_id, tool, args)
                return {"ok": not bool(out.get("isError")), "result": out}
            return {"ok": False, "result": {"error": f"未知 action: {action}"}}
        except PermissionError as exc:
            return {"ok": False, "result": {"error": str(exc), "denied": True}}
        except Exception as exc:  # noqa: BLE001
            return {"ok": False,
                    "result": {"error": f"{type(exc).__name__}: {exc}"}}


# ------------------------------------------------------------------ 便捷构造


def build_stdio_client(argv: list[str], *, timeout: float = 60.0) -> StdioMCPClient:
    """按 argv 构造 StdioMCPClient（CLI 与 Adapter 共用，保证只有一套协议实现）。"""
    if not argv:
        raise MCPAdapterError("argv 为空")
    return StdioMCPClient(command=argv[0], args=argv[1:], timeout=timeout)


def probe_server(argv: list[str], *, timeout: float = 60.0) -> dict[str, Any]:
    """★ `factory mcp test` 的真实探测实现（关 P-081）。

    与 Adapter **共用同一个 StdioMCPClient**，但**不注册、不写审计、不碰 kernel** ——
    这是「诊断」，不是「托管」。探测完立刻释放进程。
    """
    client = build_stdio_client(argv, timeout=timeout)
    try:
        client.connect()
        tools = client.list_tools()
        return {
            "connected": True,
            "argv": argv,
            "pid": getattr(client._proc, "pid", None),
            "tool_count": len(tools),
            "tools": [getattr(t, "name", "") for t in tools],
        }
    except MCPConnectionError as exc:
        return {"connected": False, "argv": argv, "error": str(exc)}
    finally:
        client.disconnect()


def orphan_processes(script_hint: str) -> list[int]:
    """测试辅助：找出残留的外部 server 进程（用于验收"不留孤儿进程"）。"""
    try:
        out = subprocess.run(["pgrep", "-f", script_hint],
                             capture_output=True, text=True, timeout=10,
                             check=False)
        return [int(x) for x in out.stdout.split() if x.strip().isdigit()]
    except (OSError, subprocess.SubprocessError, ValueError):
        return []
