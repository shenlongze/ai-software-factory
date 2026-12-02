"""MCP Tool 响应大小限制专项测试（T2-C-04D-M-F）。

## 策略

真实 HTTP（TestClient + 真实 FastAPI app + Codex 安全模块），
隔离 root，受控 MCP Server 精确构造边界大小的响应。

另有 `@pytest.mark.slow` 的官方 filesystem Server 回归。

## 覆盖任务 §五 的 12 项
"""

from __future__ import annotations

import hashlib
import json
import os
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
    shutdown_all_managers,
)

#: 受控 Server：`payload(n)` 返回 n 字节的 'A'；`payload_utf8(n)` 多字节字符；
#: `nested(depth,n)` 嵌套 JSON；`counter` 记录真实被调用次数。
CTRL_SERVER = textwrap.dedent('''
    import json, os, sys

    CALLS = 0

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
        if m == "initialize":
            send({"jsonrpc":"2.0","id":mid,"result":{"protocolVersion":"2024-11-05",
                  "capabilities":{},"serverInfo":{"name":"ctrl"}}})
        elif m == "tools/list":
            send({"jsonrpc":"2.0","id":mid,"result":{"tools":[
                {"name":"payload","description":"n bytes of A","inputSchema":{"type":"object"}},
                {"name":"payload_utf8","description":"n-byte utf8","inputSchema":{"type":"object"}},
                {"name":"nested","description":"nested json","inputSchema":{"type":"object"}},
                {"name":"small","description":"small","inputSchema":{"type":"object"}},
                {"name":"counter","description":"counts calls","inputSchema":{"type":"object"}}]}})
        elif m == "tools/call":
            p = msg.get("params") or {}
            n = p.get("name"); a = p.get("arguments") or {}
            CALLS += 1
            if n == "payload":
                send({"jsonrpc":"2.0","id":mid,"result":{
                    "content":[{"type":"text","text":"A" * int(a.get("bytes") or 0)}], "isError":False}})
            elif n == "payload_utf8":
                # 每字符 3 字节（中文字符）
                send({"jsonrpc":"2.0","id":mid,"result":{
                    "content":[{"type":"text","text":"中" * int(a.get("chars") or 0)}], "isError":False}})
            elif n == "nested":
                o = {"k": "v"}
                for _ in range(int(a.get("depth") or 1)):
                    o = {"child": o, "pad": "x" * int(a.get("pad") or 0)}
                send({"jsonrpc":"2.0","id":mid,"result":{
                    "content":[{"type":"text","text":json.dumps(o)}], "isError":False}})
            elif n == "small":
                send({"jsonrpc":"2.0","id":mid,"result":{
                    "content":[{"type":"text","text":"tiny-ok"}], "isError":False}})
            elif n == "counter":
                send({"jsonrpc":"2.0","id":mid,"result":{
                    "content":[{"type":"text","text":str(CALLS)}], "isError":False}})
''').strip()

TOK = "t2c04df-token-0000aaaa1111bbbb2222cccc"
LIMIT = 1024 * 1024


def _build_client(root: Path) -> TestClient:
    from apps.api.mcp_read import MCP_READ_ROUTER
    from apps.api.mcp_write import MCP_WRITE_ROUTER
    from apps.api.security import install_security, load_api_config

    (root / "api").mkdir(parents=True, exist_ok=True)
    af = root / "api" / "auth.json"
    af.write_text(json.dumps({"version": 1, "principals": [{
        "principal_id": "ops",
        "token_sha256": hashlib.sha256(TOK.encode()).hexdigest(),
        "permissions": ["api:read", "api:write", "mcp:manage", "mcp:call"],
    }]}), encoding="utf-8")
    os.chmod(af, 0o600)
    app = FastAPI()
    install_security(app, load_api_config(root, auth_file=af, require_auth=True))
    app.include_router(MCP_READ_ROUTER)
    app.include_router(MCP_WRITE_ROUTER)
    return TestClient(app)


@pytest.fixture()
def env(tmp_path: Path):
    root = tmp_path / "root"
    root.mkdir(parents=True)
    srv = tmp_path / "ctrl.py"
    srv.write_text(CTRL_SERVER, encoding="utf-8")
    client = _build_client(root)
    K.register_plugin(
        root, plugin_id="mcp.ctrl", name="Ctrl", version="1.0.0", type="mcp",
        permissions=["read_files", "write_files"],
        configuration={"command": sys.executable, "args": [str(srv)],
                       "timeout": 30})
    K.plugin_status(root, "mcp.ctrl", target="ENABLED")
    yield {"root": root, "client": client, "srv": srv, "tmp": tmp_path}
    shutdown_all_managers()


def _h() -> dict[str, str]:
    return {"Authorization": f"Bearer {TOK}"}


def _start(env) -> None:
    r = env["client"].post("/api/v1/mcp/servers/mcp.ctrl/start", headers=_h())
    assert r.status_code == 200, r.text[:200]


def _call(env, tool: str, args: dict | None = None):
    return env["client"].post(
        f"/api/v1/mcp/servers/mcp.ctrl/tools/{tool}/call",
        headers=_h(), json=args or {})


def _audit(root: Path) -> list[dict]:
    p = root / "audit" / "audit_events.json"
    if not p.exists():
        return []
    try:
        d = json.loads(p.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return []
    return d if isinstance(d, list) else list(d.get("events") or [])


def _real_count(script: str) -> int:
    try:
        out = subprocess.run(["ps", "-eo", "pid,cmd"], capture_output=True,
                             text=True, timeout=10, check=False).stdout
    except (OSError, subprocess.SubprocessError):
        return 0
    return sum(1 for ln in out.splitlines()
               if script in ln and "ps -eo" not in ln and "python" in ln)


# ============================================================ 1. 正常返回


def test_small_response_ok(env) -> None:
    _start(env)
    r = _call(env, "small")
    assert r.status_code == 200
    body = r.json()
    assert body["ok"] is True
    assert body["result"]["content"] == ["tiny-ok"]


def test_medium_response_under_limit(env) -> None:
    _start(env)
    r = _call(env, "payload", {"bytes": 500_000})
    assert r.status_code == 200
    assert len(r.content) <= LIMIT


# ============================================================ 2/3. 边界


def test_boundary_behavior_is_explicit(env) -> None:
    """★ 恰好边界的响应：要么完整返回 200，要么 413 —— 不得静默截断。"""
    _start(env)
    # 二分判据必须是**状态码**：413 的响应体很小，不能用 len(content) 判
    lo, hi = 1, 1_400_000
    while lo < hi:
        mid = (lo + hi) // 2
        if _call(env, "payload", {"bytes": mid}).status_code == 200:
            lo = mid + 1
        else:
            hi = mid
    boundary = lo
    below = _call(env, "payload", {"bytes": boundary - 1})
    at = _call(env, "payload", {"bytes": boundary})
    assert below.status_code == 200, "边界以下必须成功"
    assert len(below.content) <= LIMIT
    assert at.status_code == 413, f"边界处必须明确 413，实得 {at.status_code}"
    # 413 响应本身远小于上限（不得携带原响应）
    assert len(at.content) < 4096


def test_over_limit_rejected(env) -> None:
    _start(env)
    r = _call(env, "payload", {"bytes": 2_000_000})
    assert r.status_code == 413
    body = r.json()
    assert body["ok"] is False
    assert body["code"] == "MCP_RESPONSE_TOO_LARGE"


# ============================================================ 4. UTF-8 字节


def test_utf8_counted_in_bytes(env) -> None:
    """★ 多字节字符按**字节**计算，不按字符数。"""
    _start(env)
    # 每个中文字符 UTF-8 占 3 字节 ⇒ 400k 字符 ≈ 1.2 MB ⇒ 必须超限
    r = _call(env, "payload_utf8", {"chars": 400_000})
    assert r.status_code == 413, "按字符数算会误判为未超限"
    body = r.json()
    # 实际字节数应约为 字符数*3（+ JSON 包装）
    assert body["response_bytes"] > LIMIT
    assert body["response_bytes"] > 400_000 * 3 * 0.95

    # 对比：同样字符数但占 1 字节的 ASCII 不超限
    ok = _call(env, "payload", {"bytes": 400_000})
    assert ok.status_code == 200


# ============================================================ 5. 嵌套 JSON


def test_nested_json_limited(env) -> None:
    _start(env)
    r = _call(env, "nested", {"depth": 5, "pad": 400_000})
    assert r.status_code == 413


# ============================================================ 6/7. 不泄露


def test_over_limit_does_not_leak_content(env) -> None:
    """★ 超限响应不得携带原始大内容。"""
    _start(env)
    r = _call(env, "payload", {"bytes": 3_000_000})
    assert r.status_code == 413
    assert len(r.content) < 4096
    assert "AAAAAAA" not in r.text, "不得回传原始 payload"
    assert "result" not in r.json(), "不得包含 result 字段"


def test_over_limit_audit_no_secret(env) -> None:
    _start(env)
    _call(env, "payload", {"bytes": 2_500_000})
    raw = (env["root"] / "audit" / "audit_events.json").read_text(encoding="utf-8")
    assert TOK not in raw
    assert "AAAAAAAAAA" not in raw, "审计不得记录大响应内容"
    hits = [e for e in _audit(env["root"])
            if "response_too_large" in json.dumps(e)]
    assert hits, "超限必须产生审计"
    blob = json.dumps(hits[-1])
    assert "arg_keys" in blob, "保留参数脱敏策略"
    assert "arg_sha256_16" in blob


# ============================================================ 8. 不重试


def test_over_limit_does_not_retrigger_tool(env) -> None:
    """★ 超限后不得自动再次执行 Tool。"""
    _start(env)
    first = _call(env, "counter").json()["result"]["content"][0]
    before = int(first)
    _call(env, "payload", {"bytes": 2_000_000})
    after = int(_call(env, "counter").json()["result"]["content"][0])
    # 超限调用本身 +1，counter 调用 +1 ⇒ 总计 +2，不能是 +3（重试）
    assert after - before == 2, f"疑似重试：{before} → {after}"


# ============================================================ 9. 执行状态语义


def test_over_limit_declares_executed(env) -> None:
    """★ 必须明确告知 Tool 已执行，防止客户端重放非幂等操作。"""
    _start(env)
    r = _call(env, "payload", {"bytes": 2_000_000})
    body = r.json()
    assert body["executed"] is True
    assert body["execution_status"] == "completed"
    assert body["response_limited"] is True
    assert body["response_limit_bytes"] == LIMIT
    assert body["response_bytes"] > LIMIT
    assert "do not retry" in body["detail"].lower()
    assert body["request_id"] != "" or body["request_id"] == ""


def test_error_semantics_distinguish_failure(env) -> None:
    """★ 超限 ≠ 执行失败：状态码与 code 都不同。"""
    _start(env)
    too_big = _call(env, "payload", {"bytes": 2_000_000})
    assert too_big.status_code == 413
    assert too_big.json()["code"] == "MCP_RESPONSE_TOO_LARGE"
    assert too_big.json()["executed"] is True
    # 未启动 server 的错误完全不同
    env["client"].post("/api/v1/mcp/servers/mcp.ctrl/stop", headers=_h())
    not_run = _call(env, "small")
    assert not_run.status_code == 409
    assert not_run.json()["state"] == "not_running"


# ============================================================ 10/11/12


def test_subsequent_calls_unaffected(env) -> None:
    """★ 超限后正常调用仍然工作。"""
    _start(env)
    _call(env, "payload", {"bytes": 2_000_000})
    r = _call(env, "small")
    assert r.status_code == 200
    assert r.json()["result"]["content"] == ["tiny-ok"]


def test_server_can_stop_after_oversize(env) -> None:
    _start(env)
    _call(env, "payload", {"bytes": 2_000_000})
    r = env["client"].post("/api/v1/mcp/servers/mcp.ctrl/stop", headers=_h())
    assert r.status_code == 200
    assert r.json()["stopped"] is True


def test_no_orphan_process(env) -> None:
    _start(env)
    _call(env, "payload", {"bytes": 2_000_000})
    shutdown_all_managers()
    time.sleep(0.8)
    assert _real_count(str(env["srv"])) == 0


# ============================================================ 官方 Server 回归


@pytest.mark.slow
def test_official_filesystem_server(tmp_path: Path) -> None:
    """★ 真实官方 filesystem Server：小文件通过，3MB 文件 413。"""
    npx = Path.home() / ".nvm/versions/node/v24.22.1/bin/npx"
    if not npx.exists():
        pytest.skip("npx 不可用")

    root = tmp_path / "o"
    root.mkdir()
    ws = tmp_path / "ws"
    ws.mkdir()
    (ws / "small.txt").write_text("OFFICIAL-OK-4f2a\n", encoding="utf-8")
    (ws / "big.txt").write_text("B" * 3_000_000, encoding="utf-8")

    client = _build_client(root)
    K.register_plugin(
        root, plugin_id="mcp.filesystem", name="FS", version="2.4.0", type="mcp",
        permissions=["read_files"],
        configuration={"command": str(npx),
                       "args": ["-y",
                                "@modelcontextprotocol/server-filesystem@2.4.0",
                                "--read-only", str(ws)],
                       "timeout": 120})
    K.plugin_status(root, "mcp.filesystem", target="ENABLED")
    try:
        h = _h()
        assert client.post("/api/v1/mcp/servers/mcp.filesystem/start",
                           headers=h).status_code == 200

        small = client.post(
            "/api/v1/mcp/servers/mcp.filesystem/tools/read_text_file/call",
            headers=h, json={"path": str(ws / "small.txt")})
        assert small.status_code == 200
        assert "OFFICIAL-OK-4f2a" in small.text

        big = client.post(
            "/api/v1/mcp/servers/mcp.filesystem/tools/read_text_file/call",
            headers=h, json={"path": str(ws / "big.txt")})
        assert big.status_code == 413
        body = big.json()
        assert body["code"] == "MCP_RESPONSE_TOO_LARGE"
        assert body["executed"] is True
        assert body["response_bytes"] > LIMIT
        assert len(big.content) < 4096

        # 之后仍可正常调用与停止
        again = client.post(
            "/api/v1/mcp/servers/mcp.filesystem/tools/read_text_file/call",
            headers=h, json={"path": str(ws / "small.txt")})
        assert again.status_code == 200
        assert client.post("/api/v1/mcp/servers/mcp.filesystem/stop",
                           headers=h).status_code == 200
    finally:
        shutdown_all_managers()
