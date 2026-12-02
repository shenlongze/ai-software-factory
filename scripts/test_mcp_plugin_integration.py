"""MCP Server 插件接入专项测试（T2-B-03 / P-081 / P-082）。

## 覆盖

- **进程管理**：超时、进程死亡检测、幂等停止、无孤儿进程
- **Kernel 集成**：register → enable → execute → audit 全链路
- **权限门禁**：只读 manifest 拒绝写工具（MCP_TOOL_DENIED）
- **审计**：MCP_* 事件真实落盘且字段可追溯
- **CLI 探测**：`probe_server` 真连（P-081）

## 测试策略

真实 MCP Server 用**本地假 server**（Python 脚本，实现最小 MCP stdio 协议），
不依赖 npx / 网络 / npm 包 —— 保证 CI 可重复、可离线。

真实 filesystem server 的端到端验证在 `docs/audit/` 报告里，不放进单测
（依赖 npx 下载，会让测试变慢且不稳定）。
"""

from __future__ import annotations

import json
import sys
import textwrap
import time
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from ai_factory_os.infrastructure.plugins import kernel as K
from ai_factory_os.infrastructure.plugins.mcp_runtime import (
    MCPAdapter,
    MCPAdapterError,
    build_stdio_client,
    is_write_tool,
    orphan_processes,
    probe_server,
)
from ai_factory_os.plugins.mcp.client import (
    MCPConnectionError,
    StdioMCPClient,
)

# ------------------------------------------------------------------ 假 MCP server

FAKE_SERVER = textwrap.dedent('''
    """最小 MCP stdio server（测试专用，不联网）。

    支持 initialize / tools/list / tools/call。
    环境变量 FAKE_MCP_MODE 控制行为：
      normal  正常（默认）
      hang    initialize 后所有请求都不回（测超时）
      die     initialize 后立即退出（测进程死亡）
    """
    import json, os, sys

    MODE = os.environ.get("FAKE_MCP_MODE", "normal")
    FILES = {}  # 内存文件表

    def send(obj):
        sys.stdout.write(json.dumps(obj) + "\\n")
        sys.stdout.flush()

    def main():
        for line in sys.stdin:
            line = line.strip()
            if not line:
                continue
            try:
                msg = json.loads(line)
            except ValueError:
                continue
            mid = msg.get("id")
            method = msg.get("method")
            if mid is None:
                continue          # 通知，不回
            if MODE == "hang":
                continue          # 永不回
            if METHOD_DIE := (MODE == "die"):
                sys.exit(3)
            if method == "initialize":
                send({"jsonrpc":"2.0","id":mid,"result":{
                    "protocolVersion":"2024-11-05","capabilities":{},"serverInfo":{"name":"fake"}}})
            elif method == "tools/list":
                send({"jsonrpc":"2.0","id":mid,"result":{"tools":[
                    {"name":"read_text_file","description":"read",
                     "inputSchema":{"type":"object"}},
                    {"name":"list_directory","description":"list",
                     "inputSchema":{"type":"object"}},
                    {"name":"write_file","description":"write",
                     "inputSchema":{"type":"object"}},
                ]}})
            elif method == "tools/call":
                p = (msg.get("params") or {})
                name = p.get("name")
                args = p.get("arguments") or {}
                if name == "read_text_file":
                    content = FILES.get(args.get("path"), "CONTENT:" + str(args.get("path")))
                    send({"jsonrpc":"2.0","id":mid,"result":{
                        "content":[{"type":"text","text":content}],"isError":False}})
                elif name == "list_directory":
                    send({"jsonrpc":"2.0","id":mid,"result":{
                        "content":[{"type":"text","text":"a\\nb"}],"isError":False}})
                elif name == "write_file":
                    FILES[args.get("path")] = args.get("content", "")
                    send({"jsonrpc":"2.0","id":mid,"result":{
                        "content":[{"type":"text","text":"written"}],"isError":False}})
                else:
                    send({"jsonrpc":"2.0","id":mid,"result":{
                        "content":[{"type":"text","text":"unknown tool"}],"isError":True}})
            else:
                send({"jsonrpc":"2.0","id":mid,"error":{"message":"unknown method " + str(method)}})

    main()
''').strip()


@pytest.fixture()
def fake_server(tmp_path: Path) -> Path:
    p = tmp_path / "fake_mcp_server.py"
    p.write_text(FAKE_SERVER, encoding="utf-8")
    return p


def _argv(server: Path) -> list[str]:
    return [sys.executable, str(server)]


# ------------------------------------------------------------------ helpers


def _mk_plugin(root: Path, argv: list[str], *,
               permissions: list[str] | None = None,
               timeout: float = 10.0) -> dict:
    p = K.register_plugin(
        root, plugin_id="mcp.fake", name="Fake MCP", version="1.0.0", type="mcp",
        permissions=list(permissions if permissions is not None else ["read_files"]),
        configuration={"command": argv[0], "args": argv[1:], "timeout": timeout},
    )
    K.plugin_status(root, "mcp.fake", target="ENABLED")
    return p


def _audit_types(root: Path) -> list[str]:
    p = root / "audit" / "audit_events.json"
    if not p.exists():
        return []
    d = json.loads(p.read_text(encoding="utf-8"))
    evs = d if isinstance(d, list) else (d.get("events") or [])
    return [e.get("event_type", "") for e in evs]


# ============================================================ 1. 工具名分类


def test_write_tool_detection() -> None:
    assert is_write_tool("write_file")
    assert is_write_tool("edit_file")
    assert is_write_tool("create_directory")
    assert is_write_tool("move_file")
    assert not is_write_tool("read_text_file")
    assert not is_write_tool("list_directory")
    assert not is_write_tool("get_file_info")


# ============================================================ 2. 配置解析


def test_registration_persists_configuration(tmp_path: Path, fake_server: Path) -> None:
    """★ configuration 必须落盘（T2-B-03 新增字段）。"""
    p = _mk_plugin(tmp_path, _argv(fake_server))
    assert p["configuration"]["command"] == sys.executable
    got = K.get_plugin(tmp_path, "mcp.fake")
    assert got["configuration"]["args"] == [str(fake_server)]


def test_missing_command_raises(tmp_path: Path) -> None:
    K.register_plugin(tmp_path, plugin_id="mcp.bad", name="B", version="1",
                      type="mcp", configuration={})
    K.plugin_status(tmp_path, "mcp.bad", target="ENABLED")
    ad = MCPAdapter(tmp_path)
    with pytest.raises(MCPAdapterError, match="configuration.command"):
        ad.start("mcp.bad")


def test_manifest_carries_configuration(tmp_path: Path, fake_server: Path) -> None:
    d = K.ensure_manifest_dir(tmp_path)
    (d / "mcp.json").write_text(json.dumps({
        "plugin_id": "mcp.frommanifest", "type": "mcp",
        "permissions": ["read_files"],
        "configuration": {"command": sys.executable, "args": [str(fake_server)]},
    }), encoding="utf-8")
    out = K.scan_manifests(tmp_path)
    assert out["registered"] == ["mcp.frommanifest"]
    p = K.get_plugin(tmp_path, "mcp.frommanifest")
    assert p["configuration"]["command"] == sys.executable


# ============================================================ 3. 启动 / 工具发现


def test_start_and_discover_tools(tmp_path: Path, fake_server: Path) -> None:
    """★ 真实 list_tools（不是硬编码）。"""
    _mk_plugin(tmp_path, _argv(fake_server))
    ad = MCPAdapter(tmp_path)
    s = ad.start("mcp.fake")
    try:
        names = s.tool_names()
        assert names == ["read_text_file", "list_directory", "write_file"]
    finally:
        ad.stop_all()


def test_start_is_idempotent(tmp_path: Path, fake_server: Path) -> None:
    _mk_plugin(tmp_path, _argv(fake_server))
    ad = MCPAdapter(tmp_path)
    s1 = ad.start("mcp.fake")
    pid1 = s1.client._proc.pid
    s2 = ad.start("mcp.fake")
    try:
        assert s2.client._proc.pid == pid1, "重复 start 不应起新进程"
    finally:
        ad.stop_all()


def test_start_writes_audit(tmp_path: Path, fake_server: Path) -> None:
    _mk_plugin(tmp_path, _argv(fake_server))
    ad = MCPAdapter(tmp_path)
    try:
        ad.start("mcp.fake")
        types = _audit_types(tmp_path)
        assert "MCP_SERVER_STARTED" in types
        assert "MCP_TOOL_DISCOVERED" in types
    finally:
        ad.stop_all()


# ============================================================ 4. 工具调用


def test_call_tool_returns_content(tmp_path: Path, fake_server: Path) -> None:
    _mk_plugin(tmp_path, _argv(fake_server))
    ad = MCPAdapter(tmp_path)
    try:
        out = ad.call_tool("mcp.fake", "read_text_file", {"path": "/x/y"})
        assert out["content"] == ["CONTENT:/x/y"]
        assert out["isError"] is False
    finally:
        ad.stop_all()


def test_call_tool_audited(tmp_path: Path, fake_server: Path) -> None:
    _mk_plugin(tmp_path, _argv(fake_server))
    ad = MCPAdapter(tmp_path)
    try:
        ad.call_tool("mcp.fake", "read_text_file", {"path": "/a"})
        assert "MCP_TOOL_CALLED" in _audit_types(tmp_path)
    finally:
        ad.stop_all()


def test_call_tool_autostarts_session(tmp_path: Path, fake_server: Path) -> None:
    """★ 新进程里首次调用自动拉起（Kernel 托管语义）。"""
    _mk_plugin(tmp_path, _argv(fake_server))
    ad = MCPAdapter(tmp_path)
    try:
        assert ad.session("mcp.fake") is None
        out = ad.call_tool("mcp.fake", "read_text_file", {"path": "/auto"})
        assert out["content"] == ["CONTENT:/auto"]
        assert ad.session("mcp.fake") is not None
    finally:
        ad.stop_all()


# ============================================================ 5. 权限门禁


def test_write_tool_denied_without_permission(tmp_path: Path, fake_server: Path) -> None:
    """★ 只读 manifest ⇒ 写工具被拒 + 审计 MCP_TOOL_DENIED。"""
    _mk_plugin(tmp_path, _argv(fake_server), permissions=["read_files"])
    ad = MCPAdapter(tmp_path)
    try:
        with pytest.raises(PermissionError, match="write_files"):
            ad.call_tool("mcp.fake", "write_file", {"path": "/w", "content": "x"})
        assert "MCP_TOOL_DENIED" in _audit_types(tmp_path)
    finally:
        ad.stop_all()


def test_write_tool_allowed_with_permission(tmp_path: Path, fake_server: Path) -> None:
    _mk_plugin(tmp_path, _argv(fake_server), permissions=["read_files", "write_files"])
    ad = MCPAdapter(tmp_path)
    try:
        out = ad.call_tool("mcp.fake", "write_file", {"path": "/w", "content": "x"})
        assert out["content"] == ["written"]
    finally:
        ad.stop_all()


def test_read_tool_denied_without_read_permission(tmp_path: Path,
                                                  fake_server: Path) -> None:
    _mk_plugin(tmp_path, _argv(fake_server), permissions=["write_files"])
    ad = MCPAdapter(tmp_path)
    try:
        with pytest.raises(PermissionError, match="read_files"):
            ad.call_tool("mcp.fake", "read_text_file", {"path": "/r"})
    finally:
        ad.stop_all()


def test_permission_denial_through_kernel(tmp_path: Path, fake_server: Path) -> None:
    """★ 经 Kernel 的完整路径也拒绝（denied 标记）。"""
    _mk_plugin(tmp_path, _argv(fake_server), permissions=["read_files"])
    ad = MCPAdapter(tmp_path)
    K.register_executor("mcp.fake", ad)
    try:
        r = K.execute_plugin(tmp_path, "mcp.fake", input={
            "action": "call_tool", "plugin_id": "mcp.fake",
            "tool": "write_file", "arguments": {"path": "/w", "content": "x"}})
        assert r["ok"] is False
        assert r["result"].get("denied") is True
    finally:
        ad.stop_all()


# ============================================================ 6. 停止 / 幂等


def test_stop_is_idempotent(tmp_path: Path, fake_server: Path) -> None:
    _mk_plugin(tmp_path, _argv(fake_server))
    ad = MCPAdapter(tmp_path)
    ad.start("mcp.fake")
    assert ad.stop("mcp.fake") is True
    assert ad.stop("mcp.fake") is False, "重复 stop 应返回 False，不抛异常"


def test_stop_writes_audit(tmp_path: Path, fake_server: Path) -> None:
    _mk_plugin(tmp_path, _argv(fake_server))
    ad = MCPAdapter(tmp_path)
    ad.start("mcp.fake")
    ad.stop("mcp.fake")
    assert "MCP_SERVER_STOPPED" in _audit_types(tmp_path)


def test_stop_all_returns_count(tmp_path: Path, fake_server: Path) -> None:
    _mk_plugin(tmp_path, _argv(fake_server))
    ad = MCPAdapter(tmp_path)
    ad.start("mcp.fake")
    assert ad.stop_all() == 1
    assert ad.stop_all() == 0


def test_no_orphan_after_stop(tmp_path: Path, fake_server: Path) -> None:
    """★ 停止后不得留孤儿进程。"""
    _mk_plugin(tmp_path, _argv(fake_server))
    ad = MCPAdapter(tmp_path)
    s = ad.start("mcp.fake")
    pid = s.client._proc.pid
    ad.stop("mcp.fake")
    time.sleep(0.3)
    assert pid not in orphan_processes(str(fake_server))


# ============================================================ 7. 异常


def test_health_not_started(tmp_path: Path, fake_server: Path) -> None:
    _mk_plugin(tmp_path, _argv(fake_server))
    ad = MCPAdapter(tmp_path)
    h = ad.health("mcp.fake")
    assert h["health"] == "NOT_STARTED"
    assert h["alive"] is False


def test_health_ok_when_alive(tmp_path: Path, fake_server: Path) -> None:
    _mk_plugin(tmp_path, _argv(fake_server))
    ad = MCPAdapter(tmp_path)
    try:
        ad.start("mcp.fake")
        h = ad.health("mcp.fake")
        assert h["health"] == "OK"
        assert h["alive"] is True
        assert h["tools"] == 3
    finally:
        ad.stop_all()


def test_health_detects_dead_process(tmp_path: Path, fake_server: Path) -> None:
    """★ 进程死亡**绝不**返回 OK。"""
    import os
    import signal

    _mk_plugin(tmp_path, _argv(fake_server))
    ad = MCPAdapter(tmp_path)
    s = ad.start("mcp.fake")
    os.kill(s.client._proc.pid, signal.SIGKILL)
    time.sleep(0.4)
    h = ad.health("mcp.fake")
    assert h["health"] == "PROCESS_EXITED"
    assert h["alive"] is False
    ad.stop_all()


def test_connect_failure_reports_and_audits(tmp_path: Path) -> None:
    """启动失败 ⇒ 抛 MCPAdapterError + 审计 MCP_SERVER_START_FAILED。"""
    K.register_plugin(tmp_path, plugin_id="mcp.dead", name="D", version="1",
                      type="mcp",
                      configuration={"command": "/nonexistent/cli-xyz", "args": []})
    K.plugin_status(tmp_path, "mcp.dead", target="ENABLED")
    ad = MCPAdapter(tmp_path)
    with pytest.raises(MCPAdapterError, match="启动失败"):
        ad.start("mcp.dead")
    assert "MCP_SERVER_START_FAILED" in _audit_types(tmp_path)


def test_timeout_on_hanging_server(tmp_path: Path, fake_server: Path) -> None:
    """★ 挂死的 server 必须超时返回，不能永久阻塞。"""
    _mk_plugin(tmp_path, _argv(fake_server), timeout=2.0)
    client = StdioMCPClient(command=sys.executable, args=[str(fake_server)],
                            env={"FAKE_MCP_MODE": "hang"}, timeout=2.0)
    t0 = time.monotonic()
    try:
        with pytest.raises(MCPConnectionError, match="timed out"):
            client.connect()
    finally:
        client.disconnect()
    assert time.monotonic() - t0 < 15, "超时不应远超设定值"


def test_server_dies_during_request(tmp_path: Path, fake_server: Path) -> None:
    """server 中途退出 ⇒ 明确报错（不等满超时）。"""
    client = StdioMCPClient(command=sys.executable, args=[str(fake_server)],
                            env={"FAKE_MCP_MODE": "die"}, timeout=10.0)
    try:
        with pytest.raises(MCPConnectionError):
            client.connect()
    finally:
        client.disconnect()


def test_client_disconnect_reaps_process(tmp_path: Path, fake_server: Path) -> None:
    """★ disconnect 必须 wait 回收（原实现只 terminate）。"""
    client = StdioMCPClient(command=sys.executable, args=[str(fake_server)])
    client.connect()
    proc = client._proc
    pid = proc.pid
    client.disconnect()
    assert proc.poll() is not None, "disconnect 后子进程应已回收"
    assert pid not in orphan_processes(str(fake_server))


# ============================================================ 8. CLI 探测（P-081）


def test_probe_server_real_connect(fake_server: Path) -> None:
    """★ P-081: probe_server 真连并返回真实工具列表。"""
    out = probe_server(_argv(fake_server), timeout=15.0)
    assert out["connected"] is True
    assert out["tool_count"] == 3
    assert "read_text_file" in out["tools"]


def test_probe_server_failure_reports_error() -> None:
    out = probe_server(["/nonexistent/xyz"], timeout=5.0)
    assert out["connected"] is False
    assert out["error"]


def test_probe_server_leaves_no_orphan(fake_server: Path) -> None:
    probe_server(_argv(fake_server), timeout=15.0)
    time.sleep(0.3)
    assert orphan_processes(str(fake_server)) == []


# ============================================================ 9. Kernel 执行器协议


def test_kernel_actions_health_and_stop(tmp_path: Path, fake_server: Path) -> None:
    _mk_plugin(tmp_path, _argv(fake_server))
    ad = MCPAdapter(tmp_path)
    K.register_executor("mcp.fake", ad)
    try:
        r = K.execute_plugin(tmp_path, "mcp.fake",
                             input={"action": "health", "plugin_id": "mcp.fake"})
        assert r["ok"] is True
        r = K.execute_plugin(tmp_path, "mcp.fake",
                             input={"action": "stop", "plugin_id": "mcp.fake"})
        assert r["ok"] is True
    finally:
        ad.stop_all()


def test_kernel_unknown_action(tmp_path: Path, fake_server: Path) -> None:
    _mk_plugin(tmp_path, _argv(fake_server))
    ad = MCPAdapter(tmp_path)
    K.register_executor("mcp.fake", ad)
    r = K.execute_plugin(tmp_path, "mcp.fake",
                         input={"action": "bogus", "plugin_id": "mcp.fake"})
    assert r["ok"] is False
    assert "未知 action" in r["result"]["error"]


def test_kernel_missing_plugin_id(tmp_path: Path, fake_server: Path) -> None:
    ad = MCPAdapter(tmp_path)
    r = ad({"action": "health"})
    assert r["ok"] is False
    assert "plugin_id" in r["result"]["error"]


def test_build_stdio_client_requires_argv() -> None:
    with pytest.raises(MCPAdapterError):
        build_stdio_client([])
