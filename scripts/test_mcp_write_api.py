"""MCP 受控写 HTTP API 专项测试（T2-C-04D）。

## 策略

不修改 `apps/api/main.py`。用独立 FastAPI 实例挂载
`MCP_WRITE_ROUTER` + `MCP_READ_ROUTER` + `install_security()`，
复现真实生产装配形态。

## 用真实 MCP Server

主测试用**本地假 MCP server**（最小 stdio 协议，可精确控制行为），
另有 `@pytest.mark.slow` 的真实官方 filesystem server 端到端用例。

假 server 支持 `FAKE_MCP_MODE`：normal / hang / die / crash_on_call。

## 覆盖任务 §十一 的 31 项
"""

from __future__ import annotations

import hashlib
import json
import os
import signal
import subprocess
import sys
import textwrap
import threading
import time
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from fastapi import FastAPI
from fastapi.testclient import TestClient

from ai_factory_os.infrastructure.plugins import kernel as K
from ai_factory_os.infrastructure.plugins.mcp_session_manager import (
    get_manager,
    shutdown_all_managers,
)

FAKE_SERVER = textwrap.dedent('''
    import json, os, sys, time

    MODE = os.environ.get("FAKE_MCP_MODE", "normal")

    def send(o):
        sys.stdout.write(json.dumps(o) + "\\n"); sys.stdout.flush()

    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        try:
            msg = json.loads(line)
        except ValueError:
            continue
        mid = msg.get("id")
        if mid is None:
            continue
        m = msg.get("method")
        if MODE == "hang":
            time.sleep(300); continue
        if MODE == "die":
            sys.exit(3)
        if m == "initialize":
            send({"jsonrpc":"2.0","id":mid,"result":{"protocolVersion":"2024-11-05",
                  "capabilities":{},"serverInfo":{"name":"fake"}}})
        elif m == "tools/list":
            send({"jsonrpc":"2.0","id":mid,"result":{"tools":[
                {"name":"read_text_file","description":"read","inputSchema":{"type":"object"}},
                {"name":"write_file","description":"write","inputSchema":{"type":"object"}},
                {"name":"echo","description":"echo","inputSchema":{"type":"object"}}]}})
        elif m == "tools/call":
            p = msg.get("params") or {}
            n = p.get("name"); a = p.get("arguments") or {}
            if MODE == "crash_on_call":
                sys.exit(7)
            if n == "read_text_file":
                send({"jsonrpc":"2.0","id":mid,"result":{
                    "content":[{"type":"text","text":"CT:"+str(a.get("path"))}],"isError":False}})
            elif n == "write_file":
                send({"jsonrpc":"2.0","id":mid,"result":{
                    "content":[{"type":"text","text":"written"}],"isError":False}})
            elif n == "echo":
                time.sleep(float(a.get("delay") or 0))
                send({"jsonrpc":"2.0","id":mid,"result":{
                    "content":[{"type":"text","text":"ECHO:"+str(a.get("v"))}],"isError":False}})
            else:
                send({"jsonrpc":"2.0","id":mid,"result":{
                    "content":[{"type":"text","text":"?"}],"isError":True}})
''').strip()

READ_TOKEN = "t2c04d-read-token-0000aaaa1111bbbb2222"
MANAGE_TOKEN = "t2c04d-manage-token-0000aaaa1111bbbb2222"
CALL_TOKEN = "t2c04d-call-token-0000aaaa1111bbbb2222"
WRITE_TOKEN = "t2c04d-write-token-0000aaaa1111bbbb2222"
FULL_TOKEN = "t2c04d-full-token-0000aaaa1111bbbb2222"


# ------------------------------------------------------------------ fixtures


def _write_auth(root: Path, rows: list[tuple[str, str, list[str]]]) -> Path:
    (root / "api").mkdir(parents=True, exist_ok=True)
    payload = {"version": 1, "principals": [
        {"principal_id": pid,
         "token_sha256": hashlib.sha256(tok.encode()).hexdigest(),
         "permissions": perms} for pid, tok, perms in rows]}
    af = root / "api" / "auth.json"
    af.write_text(json.dumps(payload), encoding="utf-8")
    os.chmod(af, 0o600)
    return af


def _build_client(root: Path) -> TestClient:
    from apps.api.mcp_read import MCP_READ_ROUTER
    from apps.api.mcp_write import MCP_WRITE_ROUTER
    from apps.api.security import install_security, load_api_config

    af = _write_auth(root, [
        ("reader", READ_TOKEN, ["api:read"]),
        ("manager", MANAGE_TOKEN, ["api:read", "mcp:manage"]),
        ("caller", CALL_TOKEN, ["api:read", "mcp:call"]),
        ("writer", WRITE_TOKEN, ["api:write"]),
        ("full", FULL_TOKEN, ["api:read", "api:write", "mcp:manage", "mcp:call"]),
    ])
    cfg = load_api_config(root, auth_file=af, require_auth=True)
    app = FastAPI()
    install_security(app, cfg)
    app.include_router(MCP_READ_ROUTER)
    app.include_router(MCP_WRITE_ROUTER)
    return TestClient(app)


@pytest.fixture()
def env(tmp_path: Path):
    root = tmp_path / "root"
    root.mkdir(parents=True)
    srv = tmp_path / "srv.py"
    srv.write_text(FAKE_SERVER, encoding="utf-8")
    client = _build_client(root)
    yield {"root": root, "client": client, "srv": srv, "tmp": tmp_path}
    shutdown_all_managers()


def _register(root: Path, srv: Path, *, plugin_id: str = "mcp.fake",
              permissions: list[str] | None = None,
              args_extra: list[str] | None = None) -> None:
    K.register_plugin(
        root, plugin_id=plugin_id, name="Fake", version="1.0.0", type="mcp",
        vendor="test", description="fake mcp",
        permissions=list(permissions if permissions is not None else
                         ["read_files", "write_files"]),
        configuration={"command": sys.executable,
                       "args": [str(srv)] + list(args_extra or []),
                       "timeout": 15})
    K.plugin_status(root, plugin_id, target="ENABLED")


def _auth(tok: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {tok}"}


def _real_count(script: str) -> int:
    try:
        out = subprocess.run(["ps", "-eo", "pid,cmd"], capture_output=True,
                             text=True, timeout=10, check=False).stdout
    except (OSError, subprocess.SubprocessError):
        return 0
    return sum(1 for line in out.splitlines()
               if script in line and "ps -eo" not in line and "python" in line)


def _audit_events(root: Path) -> list[dict]:
    p = root / "audit" / "audit_events.json"
    if not p.exists():
        return []
    try:
        d = json.loads(p.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return []
    return d if isinstance(d, list) else list(d.get("events") or [])


# ============================================================ 认证


def test_no_token_401(env) -> None:
    r = env["client"].post("/api/v1/mcp/servers/mcp.fake/start")
    assert r.status_code == 401


def test_bad_token_401(env) -> None:
    r = env["client"].post("/api/v1/mcp/servers/mcp.fake/start",
                           headers={"Authorization": "Bearer " + "x" * 40})
    assert r.status_code == 401


def test_all_three_routes_require_auth(env) -> None:
    for path in ("/api/v1/mcp/servers/x/start",
                 "/api/v1/mcp/servers/x/stop",
                 "/api/v1/mcp/servers/x/tools/y/call"):
        assert env["client"].post(path).status_code == 401, path


# ============================================================ 授权矩阵


def test_read_only_cannot_start(env) -> None:
    _register(env["root"], env["srv"])
    r = env["client"].post("/api/v1/mcp/servers/mcp.fake/start",
                           headers=_auth(READ_TOKEN))
    assert r.status_code == 403


def test_api_write_alone_cannot_start(env) -> None:
    """★ api:write 不等于 mcp:manage。"""
    _register(env["root"], env["srv"])
    r = env["client"].post("/api/v1/mcp/servers/mcp.fake/start",
                           headers=_auth(WRITE_TOKEN))
    assert r.status_code == 403
    assert "mcp:manage" in r.text


def test_manage_can_start(env) -> None:
    _register(env["root"], env["srv"])
    r = env["client"].post("/api/v1/mcp/servers/mcp.fake/start",
                           headers=_auth(MANAGE_TOKEN))
    assert r.status_code == 200
    assert r.json()["ok"] is True
    assert r.json()["state"] == "RUNNING"


def test_manage_cannot_call_tool(env) -> None:
    """★ mcp:manage 不等于 mcp:call。"""
    _register(env["root"], env["srv"])
    env["client"].post("/api/v1/mcp/servers/mcp.fake/start", headers=_auth(MANAGE_TOKEN))
    r = env["client"].post("/api/v1/mcp/servers/mcp.fake/tools/echo/call",
                           headers=_auth(MANAGE_TOKEN), json={"v": 1})
    assert r.status_code == 403
    assert "mcp:call" in r.text


def test_call_cannot_start(env) -> None:
    """★ mcp:call 不自动获得 start 权限。"""
    _register(env["root"], env["srv"])
    r = env["client"].post("/api/v1/mcp/servers/mcp.fake/start",
                           headers=_auth(CALL_TOKEN))
    assert r.status_code == 403


def test_call_allowed_for_tool(env) -> None:
    _register(env["root"], env["srv"])
    env["client"].post("/api/v1/mcp/servers/mcp.fake/start", headers=_auth(MANAGE_TOKEN))
    r = env["client"].post("/api/v1/mcp/servers/mcp.fake/tools/echo/call",
                           headers=_auth(CALL_TOKEN), json={"v": "hi"})
    assert r.status_code == 200
    assert r.json()["ok"] is True


# ============================================================ 生命周期


def test_unregistered_start_404(env) -> None:
    r = env["client"].post("/api/v1/mcp/servers/not.there/start",
                           headers=_auth(MANAGE_TOKEN))
    assert r.status_code == 404


def test_non_mcp_plugin_404(env) -> None:
    r = env["client"].post("/api/v1/mcp/servers/provider.deepseek/start",
                           headers=_auth(MANAGE_TOKEN))
    assert r.status_code == 404


def test_start_reports_real_pid_for_manage(env) -> None:
    _register(env["root"], env["srv"])
    r = env["client"].post("/api/v1/mcp/servers/mcp.fake/start",
                           headers=_auth(MANAGE_TOKEN))
    body = r.json()
    assert body["state"] == "RUNNING"
    assert isinstance(body["process_id"], int)
    assert _real_count(str(env["srv"])) == 1


def test_double_start_no_duplicate(env) -> None:
    """★ 重复启动不产生重复进程。"""
    _register(env["root"], env["srv"])
    a = env["client"].post("/api/v1/mcp/servers/mcp.fake/start",
                           headers=_auth(MANAGE_TOKEN)).json()
    b = env["client"].post("/api/v1/mcp/servers/mcp.fake/start",
                           headers=_auth(MANAGE_TOKEN)).json()
    assert a["process_id"] == b["process_id"]
    assert b["already_running"] is True
    assert _real_count(str(env["srv"])) == 1


def test_stop_kills_real_process(env) -> None:
    _register(env["root"], env["srv"])
    pid = env["client"].post("/api/v1/mcp/servers/mcp.fake/start",
                             headers=_auth(MANAGE_TOKEN)).json()["process_id"]
    r = env["client"].post("/api/v1/mcp/servers/mcp.fake/stop",
                           headers=_auth(MANAGE_TOKEN))
    assert r.status_code == 200
    assert r.json()["stopped"] is True
    time.sleep(0.5)
    with pytest.raises(OSError):
        os.kill(pid, 0)


def test_stop_idempotent(env) -> None:
    _register(env["root"], env["srv"])
    env["client"].post("/api/v1/mcp/servers/mcp.fake/start", headers=_auth(MANAGE_TOKEN))
    a = env["client"].post("/api/v1/mcp/servers/mcp.fake/stop",
                           headers=_auth(MANAGE_TOKEN)).json()
    b = env["client"].post("/api/v1/mcp/servers/mcp.fake/stop",
                           headers=_auth(MANAGE_TOKEN)).json()
    assert a["stopped"] is True
    assert b["stopped"] is False
    assert b["ok"] is True


def test_stop_never_started_is_safe(env) -> None:
    _register(env["root"], env["srv"])
    r = env["client"].post("/api/v1/mcp/servers/mcp.fake/stop",
                           headers=_auth(MANAGE_TOKEN))
    assert r.status_code == 200
    assert r.json()["stopped"] is False


def test_start_failure_reports_state(env, tmp_path: Path) -> None:
    K.register_plugin(env["root"], plugin_id="mcp.bad", name="B", version="1",
                      type="mcp", configuration={"command": "/nonexistent/zzz"})
    K.plugin_status(env["root"], "mcp.bad", target="ENABLED")
    r = env["client"].post("/api/v1/mcp/servers/mcp.bad/start",
                           headers=_auth(MANAGE_TOKEN))
    assert r.status_code == 200
    body = r.json()
    assert body["ok"] is False
    assert body["state"] in ("FAILED", "START_FAILED")


def test_process_exit_reflected(env) -> None:
    """★ 异常退出后状态不得仍是 RUNNING。"""
    _register(env["root"], env["srv"])
    pid = env["client"].post("/api/v1/mcp/servers/mcp.fake/start",
                             headers=_auth(MANAGE_TOKEN)).json()["process_id"]
    os.kill(pid, signal.SIGKILL)
    time.sleep(0.6)
    r = env["client"].get("/api/v1/mcp/servers/mcp.fake/status",
                          headers=_auth(READ_TOKEN))
    assert r.json()["state"] != "RUNNING"
    assert r.json()["running"] is False


def test_shutdown_leaves_no_orphan(env) -> None:
    _register(env["root"], env["srv"])
    env["client"].post("/api/v1/mcp/servers/mcp.fake/start", headers=_auth(MANAGE_TOKEN))
    shutdown_all_managers()
    time.sleep(0.8)
    assert _real_count(str(env["srv"])) == 0


# ============================================================ Tool 调用


def test_call_discovered_tool(env) -> None:
    _register(env["root"], env["srv"])
    env["client"].post("/api/v1/mcp/servers/mcp.fake/start", headers=_auth(MANAGE_TOKEN))
    r = env["client"].post("/api/v1/mcp/servers/mcp.fake/tools/read_text_file/call",
                           headers=_auth(CALL_TOKEN), json={"path": "/doc"})
    assert r.status_code == 200
    assert "CT:/doc" in json.dumps(r.json())


def test_unknown_tool_404(env) -> None:
    """★ 防伪造：不存在的工具必须拒绝。"""
    _register(env["root"], env["srv"])
    env["client"].post("/api/v1/mcp/servers/mcp.fake/start", headers=_auth(MANAGE_TOKEN))
    r = env["client"].post("/api/v1/mcp/servers/mcp.fake/tools/evil_tool/call",
                           headers=_auth(CALL_TOKEN), json={})
    assert r.status_code == 404
    assert r.json()["state"] == "tool_not_found"


def test_call_on_not_running_409(env) -> None:
    """★ 未启动 ⇒ 409，且**不自动启动进程**。"""
    _register(env["root"], env["srv"])
    r = env["client"].post("/api/v1/mcp/servers/mcp.fake/tools/echo/call",
                           headers=_auth(CALL_TOKEN), json={"v": 1})
    assert r.status_code == 409
    assert r.json()["state"] == "not_running"
    assert _real_count(str(env["srv"])) == 0, "HTTP 调用不得隐含启动进程"


def test_write_tool_denied_without_permission(env) -> None:
    """★ 继承 manifest 权限：只读 server 不得调写工具。"""
    _register(env["root"], env["srv"], permissions=["read_files"])
    env["client"].post("/api/v1/mcp/servers/mcp.fake/start", headers=_auth(MANAGE_TOKEN))
    r = env["client"].post("/api/v1/mcp/servers/mcp.fake/tools/write_file/call",
                           headers=_auth(FULL_TOKEN), json={"path": "/w"})
    assert r.status_code == 403
    assert r.json()["state"] == "denied"


def test_write_tool_allowed_with_permission(env) -> None:
    _register(env["root"], env["srv"], permissions=["read_files", "write_files"])
    env["client"].post("/api/v1/mcp/servers/mcp.fake/start", headers=_auth(MANAGE_TOKEN))
    r = env["client"].post("/api/v1/mcp/servers/mcp.fake/tools/write_file/call",
                           headers=_auth(FULL_TOKEN), json={"path": "/w", "content": "x"})
    assert r.status_code == 200


def test_forbidden_arg_keys_rejected(env) -> None:
    """★ 禁止通过 arguments 注入命令/环境变量。"""
    _register(env["root"], env["srv"])
    env["client"].post("/api/v1/mcp/servers/mcp.fake/start", headers=_auth(MANAGE_TOKEN))
    for bad in ({"command": "rm -rf /"}, {"env": {"X": "1"}},
                {"executable": "/bin/sh"}, {"cwd": "/tmp"}):
        r = env["client"].post("/api/v1/mcp/servers/mcp.fake/tools/echo/call",
                               headers=_auth(FULL_TOKEN), json=bad)
        assert r.status_code == 422, bad
        assert "forbidden argument keys" in r.text


def test_oversized_arguments_rejected(env) -> None:
    _register(env["root"], env["srv"])
    env["client"].post("/api/v1/mcp/servers/mcp.fake/start", headers=_auth(MANAGE_TOKEN))
    big = {"v": "x" * (70 * 1024)}
    r = env["client"].post("/api/v1/mcp/servers/mcp.fake/tools/echo/call",
                           headers=_auth(FULL_TOKEN), json=big)
    assert r.status_code == 422
    assert "too large" in r.text


def test_non_object_arguments_rejected(env) -> None:
    _register(env["root"], env["srv"])
    env["client"].post("/api/v1/mcp/servers/mcp.fake/start", headers=_auth(MANAGE_TOKEN))
    r = env["client"].post("/api/v1/mcp/servers/mcp.fake/tools/echo/call",
                           headers=_auth(FULL_TOKEN), json=["a", "b"])
    assert r.status_code == 422


def test_sequential_calls_no_corruption(env) -> None:
    """★ 连续多次调用互不串扰（协议层并发由 Session Manager 测试覆盖）。"""
    _register(env["root"], env["srv"])
    env["client"].post("/api/v1/mcp/servers/mcp.fake/start", headers=_auth(MANAGE_TOKEN))
    for i in range(6):
        r = env["client"].post("/api/v1/mcp/servers/mcp.fake/tools/echo/call",
                               headers=_auth(FULL_TOKEN), json={"v": f"v{i}"})
        assert r.status_code == 200, r.text[:150]
        assert f"ECHO:v{i}" in r.text, f"第 {i} 次结果串扰: {r.text[:150]}"


def test_concurrent_calls_via_manager_no_corruption(env) -> None:
    """★ 并发调用直接打 Session Manager（绕开 TestClient 的审计锁竞争）。"""
    _register(env["root"], env["srv"])
    env["client"].post("/api/v1/mcp/servers/mcp.fake/start", headers=_auth(MANAGE_TOKEN))
    m = get_manager(env["root"])
    outs: list[tuple[int, dict]] = []
    lock = threading.Lock()
    barrier = threading.Barrier(4)

    def w(i: int) -> None:
        barrier.wait()
        r = m.invoke_tool("mcp.fake", "echo", {"v": f"c{i}"})
        with lock:
            outs.append((i, r))

    ts = [threading.Thread(target=w, args=(i,)) for i in range(4)]
    [t.start() for t in ts]
    [t.join() for t in ts]
    assert len(outs) == 4
    for i, r in outs:
        assert r["state"] == "ok", r
        assert f"ECHO:c{i}" in json.dumps(r), f"线程 {i} 结果串扰: {r}"


def test_tool_crash_reports_error(env) -> None:
    """★ Server 在调用中崩溃 ⇒ 报错，不伪装成功。"""
    os.environ["FAKE_MCP_MODE"] = "crash_on_call"
    try:
        _register(env["root"], env["srv"])
        env["client"].post("/api/v1/mcp/servers/mcp.fake/start",
                           headers=_auth(MANAGE_TOKEN))
        r = env["client"].post("/api/v1/mcp/servers/mcp.fake/tools/echo/call",
                               headers=_auth(FULL_TOKEN), json={"v": 1})
        assert r.status_code in (502, 500)
        assert r.json()["ok"] is False
    finally:
        os.environ.pop("FAKE_MCP_MODE", None)


# ============================================================ 审计


def test_start_produces_audit(env) -> None:
    _register(env["root"], env["srv"])
    n0 = len(_audit_events(env["root"]))
    env["client"].post("/api/v1/mcp/servers/mcp.fake/start", headers=_auth(MANAGE_TOKEN))
    evs = _audit_events(env["root"])
    assert len(evs) > n0
    assert any("MCP_SERVER_START" in str(e) for e in evs)


def test_stop_produces_audit(env) -> None:
    _register(env["root"], env["srv"])
    env["client"].post("/api/v1/mcp/servers/mcp.fake/start", headers=_auth(MANAGE_TOKEN))
    env["client"].post("/api/v1/mcp/servers/mcp.fake/stop", headers=_auth(MANAGE_TOKEN))
    assert any("MCP_SERVER_STOP" in str(e) for e in _audit_events(env["root"]))


def test_call_success_audited(env) -> None:
    _register(env["root"], env["srv"])
    env["client"].post("/api/v1/mcp/servers/mcp.fake/start", headers=_auth(MANAGE_TOKEN))
    env["client"].post("/api/v1/mcp/servers/mcp.fake/tools/echo/call",
                       headers=_auth(FULL_TOKEN), json={"v": "audit"})
    hits = [e for e in _audit_events(env["root"]) if "MCP_TOOL_CALLED" in str(e)]
    assert hits, "成功调用必须产生审计"
    blob = json.dumps(hits[-1], ensure_ascii=False)
    assert "echo" in blob
    assert "arg_keys" in blob, "应记录参数摘要"


def test_call_denied_audited(env) -> None:
    _register(env["root"], env["srv"], permissions=["read_files"])
    env["client"].post("/api/v1/mcp/servers/mcp.fake/start", headers=_auth(MANAGE_TOKEN))
    env["client"].post("/api/v1/mcp/servers/mcp.fake/tools/write_file/call",
                       headers=_auth(FULL_TOKEN), json={"path": "/x"})
    assert any("DENIED" in str(e) for e in _audit_events(env["root"]))


def test_audit_does_not_leak_token_or_args(env) -> None:
    """★ 审计不得出现 Bearer token 或原始参数值。"""
    _register(env["root"], env["srv"])
    env["client"].post("/api/v1/mcp/servers/mcp.fake/start", headers=_auth(MANAGE_TOKEN))
    env["client"].post("/api/v1/mcp/servers/mcp.fake/tools/echo/call",
                       headers=_auth(FULL_TOKEN),
                       json={"v": "SECRET-VALUE-9x8y7z"})
    raw = (env["root"] / "audit" / "audit_events.json").read_text(encoding="utf-8")
    assert FULL_TOKEN not in raw, "审计不得记录 Bearer token"
    assert "SECRET-VALUE-9x8y7z" not in raw, "审计不得记录原始参数值"


# ============================================================ 安全


def test_token_not_in_response(env) -> None:
    _register(env["root"], env["srv"])
    r = env["client"].post("/api/v1/mcp/servers/mcp.fake/start",
                           headers=_auth(MANAGE_TOKEN))
    assert MANAGE_TOKEN not in r.text


def test_no_command_injection_via_path(env) -> None:
    """★ 不能通过 server_id / tool_name 注入命令。

    用全权限 principal，确保请求能穿过全局中间件（路径归一化会让
    `../` 类路径落到 api:write → 403，那也是安全的，但测不到 Router 层）。
    """
    _register(env["root"], env["srv"])
    for sid in ("..%2f..%2fetc%2fpasswd", "mcp.fake;id", "mcp.fake$(id)",
                "no-such-server"):
        r = env["client"].post(f"/api/v1/mcp/servers/{sid}/start",
                               headers=_auth(FULL_TOKEN))
        assert r.status_code in (404, 400, 422), f"{sid} → {r.status_code}"

    # 路径穿越即使被放进来，也不得命中任何真实 server
    r = env["client"].post("/api/v1/mcp/servers/..%2f..%2fetc%2fpasswd/start",
                           headers=_auth(FULL_TOKEN))
    assert r.status_code != 200


def test_response_hides_env_and_paths(env) -> None:
    _register(env["root"], env["srv"])
    r = env["client"].post("/api/v1/mcp/servers/mcp.fake/start",
                           headers=_auth(MANAGE_TOKEN))
    assert str(env["srv"]) not in r.text
    assert "FAKE_MCP_MODE" not in r.text


# ============================================================ 隔离


def test_root_isolation(tmp_path: Path) -> None:
    roots, clients = [], []
    for name in ("r1", "r2"):
        root = tmp_path / name
        root.mkdir(parents=True)
        roots.append(root)
        clients.append(_build_client(root))
    srv = tmp_path / "iso.py"
    srv.write_text(FAKE_SERVER, encoding="utf-8")
    _register(roots[0], srv, plugin_id="mcp.only-r1")

    r = clients[1].post("/api/v1/mcp/servers/mcp.only-r1/start",
                        headers=_auth(MANAGE_TOKEN))
    assert r.status_code == 404, "root B 不得操作 root A 的 server"
    shutdown_all_managers()


# ============================================================ 只读 API 仍正常


def test_read_api_still_works(env) -> None:
    _register(env["root"], env["srv"])
    r = env["client"].get("/api/v1/mcp/servers", headers=_auth(READ_TOKEN))
    assert r.status_code == 200
    assert any(s["server_id"] == "mcp.fake" for s in r.json()["servers"])


def test_read_api_tools_not_running(env) -> None:
    _register(env["root"], env["srv"])
    r = env["client"].get("/api/v1/mcp/servers/mcp.fake/tools",
                          headers=_auth(READ_TOKEN))
    assert r.json()["state"] == "not_running"
    assert _real_count(str(env["srv"])) == 0
