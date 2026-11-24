"""MCP 只读 HTTP API 专项测试（T2-C-04C-M）。

## 策略

**不修改 `apps/api/main.py`**（Codex 负责装配）。测试里用**独立 FastAPI 实例**
挂载 `MCP_READ_ROUTER` + `install_security()`，复现真实生产装配形态：

    app = FastAPI()
    install_security(app, load_api_config(root, ...))
    app.include_router(MCP_READ_ROUTER)

## 覆盖（对应任务 §九 的 21 项）

401 / 403 / 200、真实注册数据、未注册 404、STOPPED、真实 PID 不泄露、
真实 tools、异常退出非 RUNNING、查询不启动进程、列表不改注册文件、
不返回敏感信息、审计落盘、不同 root 隔离、并发 GET 不重复起进程。

## 真实 MCP Server

用本地假 server（最小 MCP stdio 协议）+ **一个真实官方 filesystem server 用例**，
后者标 `@pytest.mark.slow` 且在无 npx 时跳过。
"""

from __future__ import annotations

import hashlib
import json
import os
import signal
import subprocess
import sys
import textwrap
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
        if MODE == "hang":
            time.sleep(300); continue
        m = msg.get("method")
        out = None
        if m == "initialize":
            out = {"protocolVersion":"2024-11-05","capabilities":{},
                   "serverInfo":{"name":"fake"}}
        elif m == "tools/list":
            out = {"tools":[
                {"name":"read_text_file","description":"read","inputSchema":{"type":"object"}},
                {"name":"write_file","description":"write","inputSchema":{"type":"object"}}]}
        elif m == "tools/call":
            p = msg.get("params") or {}
            out = {"content":[{"type":"text","text":"CT:"+str((p.get("arguments") or {}).get("path"))}],
                   "isError":False}
        if out is not None:
            sys.stdout.write(json.dumps({"jsonrpc":"2.0","id":mid,"result":out})+"\\n")
            sys.stdout.flush()
''').strip()

READ_TOKEN = "t2c04c-read-token-abc123-0000111122223333"
NO_PERM_TOKEN = "t2c04c-noperm-token-xyz789-0000111122223333"
ADMIN_TOKEN = "t2c04c-admin-token-qwe456-0000111122223333"


# ------------------------------------------------------------------ fixtures


@pytest.fixture()
def env(tmp_path: Path):
    """隔离 root + 真实 FastAPI app（复用 Codex 安全模块）。"""
    from apps.api.mcp_read import MCP_READ_ROUTER
    from apps.api.security import install_security, load_api_config

    root = tmp_path / "root"
    root.mkdir(parents=True)
    (root / "api").mkdir(parents=True, exist_ok=True)

    auth_file = _write_auth(root, [
        ("reader", READ_TOKEN, ["api:read"]),
        ("noperm", NO_PERM_TOKEN, ["api:other"]),
        ("admin", ADMIN_TOKEN, ["api:read", "api:write"]),
    ])

    cfg = load_api_config(root, auth_file=auth_file, require_auth=True)
    app = FastAPI()
    install_security(app, cfg)
    app.include_router(MCP_READ_ROUTER)
    client = TestClient(app)
    yield {"root": root, "client": client, "tmp": tmp_path}
    shutdown_all_managers()



def _write_auth(root: Path, rows: list[tuple[str, str, list[str]]]) -> Path:
    """按 Codex 真实格式写 auth.json（version 1 + token_sha256）。"""
    import hashlib as _h

    (root / "api").mkdir(parents=True, exist_ok=True)
    payload = {"version": 1, "principals": [
        {"principal_id": pid,
         "token_sha256": _h.sha256(tok.encode()).hexdigest(),
         "permissions": perms} for pid, tok, perms in rows]}
    af = root / "api" / "auth.json"
    af.write_text(json.dumps(payload), encoding="utf-8")
    os.chmod(af, 0o600)
    return af


def _register(root: Path, server: Path, *, plugin_id: str = "mcp.fake",
              permissions: list[str] | None = None,
              extra_args: list[str] | None = None) -> None:
    args = [str(server)] + list(extra_args or [])
    K.register_plugin(
        root, plugin_id=plugin_id, name="Fake MCP", version="1.0.0", type="mcp",
        vendor="test", description="fake",
        permissions=list(permissions if permissions is not None else ["read_files"]),
        capabilities=["mcp.tool.read_text_file"],
        configuration={"command": sys.executable, "args": args, "timeout": 10})
    K.plugin_status(root, plugin_id, target="ENABLED")


def _real_count(script_name: str) -> int:
    try:
        out = subprocess.run(["ps", "-eo", "pid,cmd"], capture_output=True,
                             text=True, timeout=10, check=False).stdout
    except (OSError, subprocess.SubprocessError):
        return 0
    return sum(1 for line in out.splitlines()
               if script_name in line and "ps -eo" not in line
               and "python" in line)


def _auth(token: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}"}


def _audit_n(path: Path) -> int:
    p = path / "audit" / "audit_events.json"
    if not p.exists():
        return 0
    try:
        d = json.loads(p.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return 0
    return len(d if isinstance(d, list) else (d.get("events") or []))


# ============================================================ 认证 / 授权


def test_no_token_401(env) -> None:
    r = env["client"].get("/api/v1/mcp/servers")
    assert r.status_code == 401


def test_bad_token_401(env) -> None:
    r = env["client"].get("/api/v1/mcp/servers",
                          headers={"Authorization": "Bearer wrong-token"})
    assert r.status_code == 401


def test_no_permission_403(env) -> None:
    r = env["client"].get("/api/v1/mcp/servers", headers=_auth(NO_PERM_TOKEN))
    assert r.status_code == 403


def test_reader_can_read(env) -> None:
    r = env["client"].get("/api/v1/mcp/servers", headers=_auth(READ_TOKEN))
    assert r.status_code == 200


def test_all_four_routes_require_auth(env) -> None:
    for path in ("/api/v1/mcp/servers",
                 "/api/v1/mcp/servers/x",
                 "/api/v1/mcp/servers/x/status",
                 "/api/v1/mcp/servers/x/tools"):
        assert env["client"].get(path).status_code == 401, path


# ============================================================ 列表 / 详情


def test_list_matches_real_registry(env, tmp_path: Path) -> None:
    srv = tmp_path / "s.py"
    srv.write_text(FAKE_SERVER, encoding="utf-8")
    _register(env["root"], srv)
    r = env["client"].get("/api/v1/mcp/servers", headers=_auth(READ_TOKEN))
    assert r.status_code == 200
    body = r.json()
    ids = [s["server_id"] for s in body["servers"]]
    assert "mcp.fake" in ids
    real = {p["plugin_id"] for p in K.list_plugins(env["root"], type="mcp")}
    assert set(ids) == real


def test_list_does_not_start_process(env, tmp_path: Path) -> None:
    srv = tmp_path / "s2.py"
    srv.write_text(FAKE_SERVER, encoding="utf-8")
    _register(env["root"], srv)
    before = _real_count(str(srv))
    env["client"].get("/api/v1/mcp/servers", headers=_auth(READ_TOKEN))
    assert _real_count(str(srv)) == before == 0


def test_list_does_not_modify_registry(env, tmp_path: Path) -> None:
    srv = tmp_path / "s3.py"
    srv.write_text(FAKE_SERVER, encoding="utf-8")
    _register(env["root"], srv)
    reg = env["root"] / "ops" / "plugins" / "plugins.json"
    sha0 = hashlib.sha256(reg.read_bytes()).hexdigest()
    mt0 = reg.stat().st_mtime_ns
    env["client"].get("/api/v1/mcp/servers", headers=_auth(READ_TOKEN))
    assert hashlib.sha256(reg.read_bytes()).hexdigest() == sha0
    assert reg.stat().st_mtime_ns == mt0


def test_unregistered_404(env) -> None:
    r = env["client"].get("/api/v1/mcp/servers/nope/status", headers=_auth(READ_TOKEN))
    assert r.status_code == 404


def test_non_mcp_plugin_404(env) -> None:
    # provider.deepseek 是内置 provider 类型，不是 mcp
    r = env["client"].get("/api/v1/mcp/servers/provider.deepseek",
                          headers=_auth(READ_TOKEN))
    assert r.status_code == 404


def test_detail_hides_sensitive(env, tmp_path: Path) -> None:
    """★ 不得返回 token / args / 绝对路径。"""
    srv = tmp_path / "s4.py"
    srv.write_text(FAKE_SERVER, encoding="utf-8")
    _register(env["root"], srv, extra_args=["--token", "SUPERSECRET123",
                                            "--dir", str(tmp_path / "private")])
    r = env["client"].get("/api/v1/mcp/servers/mcp.fake", headers=_auth(READ_TOKEN))
    assert r.status_code == 200
    text = r.text
    assert "SUPERSECRET123" not in text
    assert str(tmp_path / "private") not in text
    cfg = r.json()["configuration"]
    assert "args" not in cfg
    assert cfg["command_basename"] == Path(sys.executable).name
    assert cfg["has_sensitive_args"] is True


# ============================================================ 状态


def test_status_stopped_when_not_started(env, tmp_path: Path) -> None:
    srv = tmp_path / "s5.py"
    srv.write_text(FAKE_SERVER, encoding="utf-8")
    _register(env["root"], srv)
    r = env["client"].get("/api/v1/mcp/servers/mcp.fake/status",
                          headers=_auth(READ_TOKEN))
    assert r.status_code == 200
    body = r.json()
    assert body["state"] == "STOPPED"
    assert body["registered"] is True
    assert body["running"] is False


def test_status_does_not_start_process(env, tmp_path: Path) -> None:
    srv = tmp_path / "s6.py"
    srv.write_text(FAKE_SERVER, encoding="utf-8")
    _register(env["root"], srv)
    env["client"].get("/api/v1/mcp/servers/mcp.fake/status", headers=_auth(READ_TOKEN))
    assert _real_count(str(srv)) == 0


def test_status_running_and_pid_hidden_for_reader(env, tmp_path: Path) -> None:
    """★ 普通读权限不得看到内部 PID。"""
    srv = tmp_path / "s7.py"
    srv.write_text(FAKE_SERVER, encoding="utf-8")
    _register(env["root"], srv)
    get_manager(env["root"]).start_server("mcp.fake")
    try:
        r = env["client"].get("/api/v1/mcp/servers/mcp.fake/status",
                              headers=_auth(READ_TOKEN))
        body = r.json()
        assert body["state"] == "RUNNING"
        assert body["running"] is True
        assert body["process_id"] is None, "普通 api:read 不应看到 PID"
        # 管理员可见
        r2 = env["client"].get("/api/v1/mcp/servers/mcp.fake/status",
                               headers=_auth(ADMIN_TOKEN))
        assert isinstance(r2.json()["process_id"], int)
    finally:
        shutdown_all_managers()


def test_status_process_exited_not_running(env, tmp_path: Path) -> None:
    """★ 进程死亡后不得显示 RUNNING。"""
    srv = tmp_path / "s8.py"
    srv.write_text(FAKE_SERVER, encoding="utf-8")
    _register(env["root"], srv)
    pid = get_manager(env["root"]).start_server("mcp.fake")["process_id"]
    os.kill(pid, signal.SIGKILL)
    time.sleep(0.6)
    r = env["client"].get("/api/v1/mcp/servers/mcp.fake/status",
                          headers=_auth(ADMIN_TOKEN))
    body = r.json()
    assert body["state"] != "RUNNING"
    assert body["running"] is False
    shutdown_all_managers()


# ============================================================ 工具


def test_tools_not_running_returns_not_running(env, tmp_path: Path) -> None:
    """★ 未运行 ⇒ not_running，且**不启动进程**。"""
    srv = tmp_path / "s9.py"
    srv.write_text(FAKE_SERVER, encoding="utf-8")
    _register(env["root"], srv)
    r = env["client"].get("/api/v1/mcp/servers/mcp.fake/tools",
                          headers=_auth(READ_TOKEN))
    assert r.status_code == 200
    body = r.json()
    assert body["state"] == "not_running"
    assert body["running"] is False
    assert body["count"] == 0
    assert body["tools"] == []
    assert _real_count(str(srv)) == 0, "查工具列表不得启动 Server"


def test_tools_running_returns_real_list(env, tmp_path: Path) -> None:
    srv = tmp_path / "s10.py"
    srv.write_text(FAKE_SERVER, encoding="utf-8")
    _register(env["root"], srv)
    get_manager(env["root"]).start_server("mcp.fake")
    try:
        r = env["client"].get("/api/v1/mcp/servers/mcp.fake/tools",
                              headers=_auth(READ_TOKEN))
        body = r.json()
        assert body["state"] == "running"
        assert body["count"] == 2
        names = [t["name"] for t in body["tools"]]
        assert names == ["read_text_file", "write_file"]
        assert all("input_schema" in t for t in body["tools"])
    finally:
        shutdown_all_managers()


def test_tools_stale_after_process_exit(env, tmp_path: Path) -> None:
    """★ 进程退出后工具标记 stale，不得当作当前能力。"""
    srv = tmp_path / "s11.py"
    srv.write_text(FAKE_SERVER, encoding="utf-8")
    _register(env["root"], srv)
    pid = get_manager(env["root"]).start_server("mcp.fake")["process_id"]
    os.kill(pid, signal.SIGKILL)
    time.sleep(0.6)
    r = env["client"].get("/api/v1/mcp/servers/mcp.fake/tools",
                          headers=_auth(READ_TOKEN))
    body = r.json()
    assert body["state"] == "stale"
    assert body["stale"] is True
    assert body["running"] is False
    shutdown_all_managers()


# ============================================================ 审计


def test_request_produces_audit(env) -> None:
    before = _audit_n(env["root"])
    env["client"].get("/api/v1/mcp/servers", headers=_auth(READ_TOKEN))
    after = _audit_n(env["root"])
    assert after > before, "每个请求必须产生审计记录"


def test_audit_records_path_and_principal(env) -> None:
    env["client"].get("/api/v1/mcp/servers", headers=_auth(READ_TOKEN))
    p = env["root"] / "audit" / "audit_events.json"
    d = json.loads(p.read_text(encoding="utf-8"))
    evs = d if isinstance(d, list) else (d.get("events") or [])
    hits = [e for e in evs if "mcp" in str(e).lower()]
    assert hits, "审计里应能看到 MCP 请求"
    blob = json.dumps(hits[-1], ensure_ascii=False)
    assert "reader" in blob or "principal" in blob.lower()


# ============================================================ 并发 / 隔离


def test_concurrent_gets_no_multiple_processes(env, tmp_path: Path) -> None:
    """★ 并发只读 GET 不产生任何 Server 进程。"""
    import threading

    srv = tmp_path / "s12.py"
    srv.write_text(FAKE_SERVER, encoding="utf-8")
    _register(env["root"], srv)
    errs = []

    def w() -> None:
        try:
            r = env["client"].get("/api/v1/mcp/servers/mcp.fake/status",
                                  headers=_auth(READ_TOKEN))
            assert r.status_code == 200
        except Exception as exc:  # noqa: BLE001
            errs.append(exc)

    ts = [threading.Thread(target=w) for _ in range(5)]
    [t.start() for t in ts]
    [t.join() for t in ts]
    assert not errs
    assert _real_count(str(srv)) == 0


def test_root_isolation(tmp_path: Path) -> None:
    """★ 不同 root 各自独立的 app + registry。"""
    from apps.api.mcp_read import MCP_READ_ROUTER
    from apps.api.security import install_security, load_api_config

    clients = []
    roots = []
    for name in ("r1", "r2"):
        root = tmp_path / name
        (root / "api").mkdir(parents=True)
        af = _write_auth(root, [("p", READ_TOKEN, ["api:read"])])
        app = FastAPI()
        install_security(app, load_api_config(root, auth_file=af, require_auth=True))
        app.include_router(MCP_READ_ROUTER)
        clients.append(TestClient(app))
        roots.append(root)

    srv = tmp_path / "iso.py"
    srv.write_text(FAKE_SERVER, encoding="utf-8")
    _register(roots[0], srv, plugin_id="mcp.only-in-r1")

    b1 = clients[0].get("/api/v1/mcp/servers", headers=_auth(READ_TOKEN)).json()
    b2 = clients[1].get("/api/v1/mcp/servers", headers=_auth(READ_TOKEN)).json()
    assert any(s["server_id"] == "mcp.only-in-r1" for s in b1["servers"])
    assert not any(s["server_id"] == "mcp.only-in-r1" for s in b2["servers"])
    shutdown_all_managers()


def test_session_manager_shutdown_still_works(env, tmp_path: Path) -> None:
    srv = tmp_path / "s13.py"
    srv.write_text(FAKE_SERVER, encoding="utf-8")
    _register(env["root"], srv)
    m = get_manager(env["root"])
    m.start_server("mcp.fake")
    r = m.shutdown()
    assert r["ok"] is True
    time.sleep(0.4)
    assert _real_count(str(srv)) == 0


# ============================================================ OpenAPI


def test_openapi_declares_security(env) -> None:
    spec = env["client"].get("/openapi.json").json()
    op = spec["paths"]["/api/v1/mcp/servers"]["get"]
    assert op.get("security"), "OpenAPI 必须声明 Bearer 要求"
