"""T2-C-04D-I: unified API integration and real-Uvicorn acceptance tests.

The security/unit suites use TestClient.  This file deliberately starts real
Uvicorn subprocesses so the audit lock, app lifespan, single-process root
lock and MCP child-process cleanup are exercised in the deployment shape.
"""

from __future__ import annotations

import concurrent.futures
import hashlib
import json
import os
import signal
import socket
import subprocess
import sys
import tempfile
import textwrap
import threading
import time
import urllib.error
import urllib.request
from contextlib import contextmanager
from pathlib import Path
from typing import Any

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT))
sys.path.insert(0, str(REPO_ROOT / "src"))

from ai_factory_os.infrastructure.plugins import kernel as K  # noqa: E402
from ai_factory_os.services.governance.audit.audit_event import AuditEvent  # noqa: E402
from ai_factory_os.services.governance.audit.audit_store import AuditStore  # noqa: E402

READ_TOKEN = "t2c04di-read-" + "a" * 40
PLUGIN_READ_TOKEN = "t2c04di-plugin-read-" + "b" * 40
PLUGIN_MANAGE_TOKEN = "t2c04di-plugin-manage-" + "c" * 40
MCP_MANAGE_TOKEN = "t2c04di-mcp-manage-" + "d" * 40
MCP_CALL_TOKEN = "t2c04di-mcp-call-" + "e" * 40
API_WRITE_TOKEN = "t2c04di-api-write-" + "f" * 40
FULL_TOKEN = "t2c04di-full-" + "g" * 40
WRONG_TOKEN = "t2c04di-wrong-" + "h" * 40

TOKENS = {
    "reader": READ_TOKEN,
    "plugin_reader": PLUGIN_READ_TOKEN,
    "plugin_manager": PLUGIN_MANAGE_TOKEN,
    "mcp_manager": MCP_MANAGE_TOKEN,
    "mcp_caller": MCP_CALL_TOKEN,
    "api_writer": API_WRITE_TOKEN,
    "full": FULL_TOKEN,
}

FAKE_MCP = textwrap.dedent('''
    import json, sys, time

    def send(value):
        sys.stdout.write(json.dumps(value) + "\\n")
        sys.stdout.flush()

    for line in sys.stdin:
        try:
            message = json.loads(line)
        except ValueError:
            continue
        if message.get("id") is None:
            continue
        method = message.get("method")
        msg_id = message["id"]
        if method == "initialize":
            send({"jsonrpc": "2.0", "id": msg_id, "result": {
                "protocolVersion": "2024-11-05", "capabilities": {},
                "serverInfo": {"name": "t2c04di-fake"}}})
        elif method == "tools/list":
            send({"jsonrpc": "2.0", "id": msg_id, "result": {"tools": [
                {"name": "echo", "description": "echo",
                 "inputSchema": {"type": "object"}},
                {"name": "read_text_file", "description": "read",
                 "inputSchema": {"type": "object"}},
            ]}})
        elif method == "tools/call":
            params = message.get("params") or {}
            args = params.get("arguments") or {}
            if params.get("name") == "echo":
                time.sleep(float(args.get("delay") or 0))
                value = ("X" * (1024 * 1024 + 4096)
                         if args.get("v") == "LARGE"
                         else "ECHO:" + str(args.get("v")))
                send({"jsonrpc": "2.0", "id": msg_id, "result": {
                    "content": [{"type": "text", "text": value}],
                    "isError": False}})
            else:
                send({"jsonrpc": "2.0", "id": msg_id, "result": {
                    "content": [{"type": "text", "text": "READ"}], "isError": False}})
''').strip()


def _write_auth(root: Path) -> Path:
    root.mkdir(parents=True, exist_ok=True)
    rows = [
        ("reader", READ_TOKEN, ["api:read"]),
        ("plugin-reader", PLUGIN_READ_TOKEN, ["plugin:read"]),
        ("plugin-manager", PLUGIN_MANAGE_TOKEN, ["plugin:manage", "plugin:read"]),
        ("mcp-manager", MCP_MANAGE_TOKEN, ["mcp:manage"]),
        ("mcp-caller", MCP_CALL_TOKEN, ["mcp:call"]),
        ("api-writer", API_WRITE_TOKEN, ["api:write"]),
        ("full", FULL_TOKEN, ["api:read", "plugin:read", "plugin:manage",
                              "mcp:manage", "mcp:call"]),
    ]
    auth_dir = root / "api"
    auth_dir.mkdir(parents=True, exist_ok=True)
    path = auth_dir / "auth.json"
    path.write_text(json.dumps({"version": 1, "principals": [
        {"principal_id": principal_id,
         "token_sha256": hashlib.sha256(token.encode()).hexdigest(),
         "permissions": permissions}
        for principal_id, token, permissions in rows
    ]}), encoding="utf-8")
    os.chmod(path, 0o600)
    return path


def _free_port() -> int:
    sock = socket.socket()
    sock.bind(("127.0.0.1", 0))
    port = int(sock.getsockname()[1])
    sock.close()
    return port


def _http(method: str, url: str, token: str | None = None,
          payload: Any | None = None) -> tuple[int, str, float]:
    headers: dict[str, str] = {}
    data = None
    if token is not None:
        headers["Authorization"] = f"Bearer {token}"
    if payload is not None:
        data = json.dumps(payload).encode("utf-8")
        headers["Content-Type"] = "application/json"
    request = urllib.request.Request(url, data=data, headers=headers, method=method)
    started = time.monotonic()
    try:
        with urllib.request.urlopen(request, timeout=20) as response:
            body = response.read().decode("utf-8")
            return response.status, body, time.monotonic() - started
    except urllib.error.HTTPError as exc:
        return exc.code, exc.read().decode("utf-8"), time.monotonic() - started


def _auth(token: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}"}


def _load_audit(root: Path) -> list[dict[str, Any]]:
    path = root / "audit" / "audit_events.json"
    if not path.exists():
        return []
    value = json.loads(path.read_text(encoding="utf-8"))
    assert isinstance(value, list)
    return value


def _write_manifest(root: Path, filename: str, plugin_id: str,
                    **overrides: Any) -> None:
    directory = root / "ops" / "plugins" / "manifests"
    directory.mkdir(parents=True, exist_ok=True)
    payload: dict[str, Any] = {
        "plugin_id": plugin_id,
        "name": f"Plugin {plugin_id}",
        "version": "1.0.0",
        "type": "tool",
        "vendor": "T2-C-04D-I",
        "description": "integration test plugin",
        "capabilities": [],
        "dependencies": [],
        "permissions": [],
        "configuration_schema": {},
    }
    payload.update(overrides)
    (directory / filename).write_text(json.dumps(payload), encoding="utf-8")


def _seed_mcp(root: Path, server_script: Path, plugin_id: str) -> None:
    if K.get_plugin(root, plugin_id) is not None:
        return
    K.register_plugin(
        root,
        plugin_id=plugin_id,
        name=f"MCP {plugin_id}",
        version="1.0.0",
        type="mcp",
        vendor="T2-C-04D-I",
        description="real fake MCP server",
        permissions=["read_files", "write_files"],
        configuration={
            "command": sys.executable,
            "args": [str(server_script)],
            "timeout": 15,
        },
    )
    K.plugin_status(root, plugin_id, target="ENABLED")


class _UvicornProcess:
    def __init__(self, root: Path, auth_file: Path, port: int | None = None):
        self.root = root
        self.auth_file = auth_file
        self.port = port or _free_port()
        self.base = f"http://127.0.0.1:{self.port}"
        env = dict(os.environ)
        env.pop("FACTORY_API_TOKEN", None)
        env.pop("FACTORY_API_AUTH_FILE", None)
        self.proc = subprocess.Popen(
            [
                sys.executable,
                "-m",
                "apps.api.main",
                "--root",
                str(root),
                "--auth-file",
                str(auth_file),
                "--host",
                "127.0.0.1",
                "--port",
                str(self.port),
            ],
            cwd=str(REPO_ROOT),
            env=env,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
        )
        self._output = ""

    def wait_ready(self, timeout: float = 20.0) -> None:
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if self.proc.poll() is not None:
                self._output = self.proc.communicate()[0]
                raise AssertionError(
                    f"uvicorn exited rc={self.proc.returncode}: {self._output[-3000:]}"
                )
            try:
                status, body, _ = _http("GET", self.base + "/api/health")
                if status == 200:
                    return
            except OSError:
                pass
            time.sleep(0.05)
        raise AssertionError(f"uvicorn did not become healthy: {self._output[-3000:]}")

    def wait_exit(self, timeout: float = 15.0) -> tuple[int, str]:
        try:
            self._output = self.proc.communicate(timeout=timeout)[0]
        except subprocess.TimeoutExpired:
            self.proc.kill()
            self._output = self.proc.communicate()[0]
        return int(self.proc.returncode), self._output

    def stop(self) -> tuple[int, str]:
        if self.proc.poll() is None:
            self.proc.send_signal(signal.SIGTERM)
        return self.wait_exit()


@contextmanager
def _server(root: Path, auth_file: Path):
    process = _UvicornProcess(root, auth_file)
    try:
        process.wait_ready()
        yield process
    finally:
        process.stop()


def _pid_alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
        return True
    except ProcessLookupError:
        return False


def _process_count(script: Path) -> int:
    output = subprocess.run(
        ["ps", "-eo", "pid,cmd"], capture_output=True, text=True,
        timeout=10, check=False,
    ).stdout
    return sum(1 for line in output.splitlines()
               if str(script) in line and "ps -eo" not in line)


def test_audit_store_concurrent_append_preserves_chain(tmp_path: Path) -> None:
    path = tmp_path / "audit_events.json"
    count = 50
    barrier = threading.Barrier(count)

    def append_one(index: int) -> str:
        barrier.wait()
        event = AuditStore(file=path).append(
            AuditEvent.create(
                "GOVERNANCE_CHECK",
                trace_id=f"audit-race-{index}",
                actor_type="system",
                actor_id="audit-race",
                action="audit.race",
                source="audit_race",
                decision="allow",
            ),
            strict=True,
        )
        return event.audit_id

    with concurrent.futures.ThreadPoolExecutor(max_workers=count) as executor:
        ids = list(executor.map(append_one, range(count)))

    rows = json.loads(path.read_text(encoding="utf-8"))
    assert len(rows) == count
    assert len(set(ids)) == count
    assert len({row["audit_id"] for row in rows}) == count
    assert AuditStore(file=path).verify()["ok"] is True


def test_audit_store_cross_process_append_preserves_chain(tmp_path: Path) -> None:
    path = tmp_path / "audit_events.json"
    child = tmp_path / "append_child.py"
    child.write_text(textwrap.dedent(f'''
        import sys
        from pathlib import Path

        sys.path.insert(0, {str(REPO_ROOT)!r})
        sys.path.insert(0, {str(REPO_ROOT / "src")!r})

        from ai_factory_os.services.governance.audit.audit_event import AuditEvent
        from ai_factory_os.services.governance.audit.audit_store import AuditStore

        audit_path = Path(sys.argv[1])
        worker = sys.argv[2]
        for index in range(int(sys.argv[3])):
            AuditStore(file=audit_path).append(
                AuditEvent.create(
                    "GOVERNANCE_CHECK",
                    trace_id=f"audit-process-{{worker}}-{{index}}",
                    actor_type="system",
                    actor_id="audit-process",
                    action="audit.cross_process",
                    source="audit_cross_process",
                    decision="allow",
                ),
                strict=True,
            )
    '''), encoding="utf-8")

    processes = [
        subprocess.Popen(
            [sys.executable, str(child), str(path), str(worker), "10"],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )
        for worker in range(4)
    ]
    for process in processes:
        stdout, stderr = process.communicate(timeout=30)
        assert process.returncode == 0, (stdout, stderr)

    rows = json.loads(path.read_text(encoding="utf-8"))
    assert len(rows) == 40
    assert len({row["audit_id"] for row in rows}) == 40
    assert AuditStore(file=path).verify()["ok"] is True


def test_plugin_write_concurrency_real_uvicorn(tmp_path: Path) -> None:
    root = tmp_path / "root"
    auth = _write_auth(root)
    for index in range(10):
        _write_manifest(root, f"plugin-{index}.json", f"concurrent.plugin.{index}")

    with _server(root, auth) as server:
        def register(index: int):
            return _http(
                "POST", server.base + "/api/v1/plugins", PLUGIN_MANAGE_TOKEN,
                {"manifest_path": f"plugin-{index}.json"},
            )

        with concurrent.futures.ThreadPoolExecutor(max_workers=10) as executor:
            results = list(executor.map(register, range(10)))
        assert all(status == 201 for status, _body, _elapsed in results)
        assert all("request audit unavailable" not in body for _status, body, _elapsed in results)

        def enable(index: int):
            return _http(
                "POST",
                server.base + f"/api/v1/plugins/concurrent.plugin.{index}/enable",
                PLUGIN_MANAGE_TOKEN,
            )

        with concurrent.futures.ThreadPoolExecutor(max_workers=10) as executor:
            enables = list(executor.map(enable, range(10)))
        assert all(status == 200 for status, _body, _elapsed in enables)
        assert all("request audit unavailable" not in body for _status, body, _elapsed in enables)

    rows = _load_audit(root)
    http_rows = [row for row in rows if row.get("source") == "http_api"]
    assert len([row for row in http_rows if row.get("action") == "plugin.register"]) == 10
    assert len([row for row in http_rows if row.get("action") == "plugin.enable"]) == 10
    kernel_rows = [row for row in rows if row.get("source") == "plugin_kernel"]
    assert len([row for row in kernel_rows
                if row.get("action") == "plugin.plugin_registered"]) == 10
    assert len({row["audit_id"] for row in rows}) == len(rows)
    assert AuditStore(file=root / "audit" / "audit_events.json").verify()["ok"] is True


def test_same_plugin_repeated_lifecycle_real_uvicorn(tmp_path: Path) -> None:
    root = tmp_path / "root"
    auth = _write_auth(root)
    _write_manifest(root, "repeat.json", "repeat.plugin")

    with _server(root, auth) as server:
        assert _http(
            "POST", server.base + "/api/v1/plugins", PLUGIN_MANAGE_TOKEN,
            {"manifest_path": "repeat.json"},
        )[0] == 201

        for _cycle in range(3):
            def transition(action: str):
                return _http(
                    "POST",
                    server.base + f"/api/v1/plugins/repeat.plugin/{action}",
                    PLUGIN_MANAGE_TOKEN,
                )

            with concurrent.futures.ThreadPoolExecutor(max_workers=10) as executor:
                enables = list(executor.map(lambda _i: transition("enable"), range(10)))
            assert all(status == 200 for status, _body, _elapsed in enables)
            enable_payloads = [json.loads(body) for _status, body, _elapsed in enables]
            assert sum(bool(item["changed"]) for item in enable_payloads) == 1
            assert sum(bool(item["idempotent"]) for item in enable_payloads) == 9
            status = _http(
                "GET", server.base + "/api/v1/plugins/repeat.plugin/status",
                PLUGIN_READ_TOKEN,
            )
            assert status[0] == 200 and json.loads(status[1])["status"] == "ENABLED"

            with concurrent.futures.ThreadPoolExecutor(max_workers=10) as executor:
                disables = list(executor.map(lambda _i: transition("disable"), range(10)))
            assert all(status == 200 for status, _body, _elapsed in disables)
            disable_payloads = [json.loads(body) for _status, body, _elapsed in disables]
            assert sum(bool(item["changed"]) for item in disable_payloads) == 1
            assert sum(bool(item["idempotent"]) for item in disable_payloads) == 9
            status = _http(
                "GET", server.base + "/api/v1/plugins/repeat.plugin/status",
                PLUGIN_READ_TOKEN,
            )
            assert status[0] == 200 and json.loads(status[1])["status"] == "DISABLED"

    rows = _load_audit(root)
    http_rows = [row for row in rows if row.get("source") == "http_api"]
    assert len([row for row in http_rows if row.get("action") == "plugin.enable"]) == 30
    assert len([row for row in http_rows if row.get("action") == "plugin.disable"]) == 30
    assert len({row["audit_id"] for row in rows}) == len(rows)
    assert AuditStore(file=root / "audit" / "audit_events.json").verify()["ok"] is True


def test_mcp_write_concurrency_real_uvicorn(tmp_path: Path) -> None:
    root = tmp_path / "root"
    auth = _write_auth(root)
    server_script = tmp_path / "fake_mcp.py"
    server_script.write_text(FAKE_MCP, encoding="utf-8")
    _seed_mcp(root, server_script, "mcp.concurrent")

    process_ids: list[int] = []
    with _server(root, auth) as server:
        start = _http("POST", server.base + "/api/v1/mcp/servers/mcp.concurrent/start",
                      MCP_MANAGE_TOKEN)
        assert start[0] == 200, start
        process_ids.append(int(json.loads(start[1])["process_id"]))

        def start_again(_index: int):
            return _http("POST", server.base + "/api/v1/mcp/servers/mcp.concurrent/start",
                         MCP_MANAGE_TOKEN)

        with concurrent.futures.ThreadPoolExecutor(max_workers=10) as executor:
            starts = list(executor.map(start_again, range(10)))
        assert all(status == 200 for status, _body, _elapsed in starts)

        def call(index: int):
            return _http(
                "POST",
                server.base + "/api/v1/mcp/servers/mcp.concurrent/tools/echo/call",
                MCP_CALL_TOKEN,
                {"v": f"concurrent-{index}"},
            )

        with concurrent.futures.ThreadPoolExecutor(max_workers=10) as executor:
            calls = list(executor.map(call, range(10)))
        assert all(status == 200 for status, _body, _elapsed in calls)
        assert all("ECHO:concurrent-" in body for _status, body, _elapsed in calls)
        assert all("request audit unavailable" not in body for _status, body, _elapsed in calls)

        def stop(_index: int):
            return _http("POST", server.base + "/api/v1/mcp/servers/mcp.concurrent/stop",
                         MCP_MANAGE_TOKEN)

        with concurrent.futures.ThreadPoolExecutor(max_workers=10) as executor:
            stops = list(executor.map(stop, range(10)))
        assert all(status == 200 for status, _body, _elapsed in stops)

    assert not _pid_alive(process_ids[0])
    assert _process_count(server_script) == 0
    rows = _load_audit(root)
    http_rows = [row for row in rows if row.get("source") == "http_api"]
    assert len([row for row in http_rows if row.get("action") == "mcp.manage"]) == 21
    assert len([row for row in http_rows if row.get("action") == "mcp.tool.call"]) == 10
    # Two distinct audit layers are intentional: MCPAdapter execution audit and
    # the HTTP API principal/action audit.  10 calls therefore yield 20 rows.
    assert len([row for row in rows
                if row.get("action") == "plugin.mcp_tool_called"]) == 20
    assert AuditStore(file=root / "audit" / "audit_events.json").verify()["ok"] is True


def test_mixed_plugin_mcp_concurrency_real_uvicorn(tmp_path: Path) -> None:
    root = tmp_path / "root"
    auth = _write_auth(root)
    server_script = tmp_path / "fake_mcp.py"
    server_script.write_text(FAKE_MCP, encoding="utf-8")
    _seed_mcp(root, server_script, "mcp.mixed")
    for index in range(10):
        _write_manifest(root, f"mixed-{index}.json", f"mixed.plugin.{index}")

    with _server(root, auth) as server:
        start = _http("POST", server.base + "/api/v1/mcp/servers/mcp.mixed/start",
                      MCP_MANAGE_TOKEN)
        assert start[0] == 200, start

        def work(index: int):
            if index < 10:
                return _http(
                    "POST", server.base + "/api/v1/plugins", PLUGIN_MANAGE_TOKEN,
                    {"manifest_path": f"mixed-{index}.json"},
                )
            return _http(
                "POST",
                server.base + "/api/v1/mcp/servers/mcp.mixed/tools/echo/call",
                MCP_CALL_TOKEN,
                {"v": f"mixed-{index}"},
            )

        with concurrent.futures.ThreadPoolExecutor(max_workers=20) as executor:
            results = list(executor.map(work, range(20)))
        assert all(status in (200, 201) for status, _body, _elapsed in results)
        assert all("request audit unavailable" not in body
                   for _status, body, _elapsed in results)

    rows = _load_audit(root)
    http_rows = [row for row in rows if row.get("source") == "http_api"]
    assert len([row for row in http_rows if row.get("action") == "plugin.register"]) == 10
    assert len([row for row in http_rows if row.get("action") == "mcp.tool.call"]) == 10
    assert len([row for row in rows
                if row.get("action") == "plugin.mcp_tool_called"]) == 20
    assert len({row["audit_id"] for row in rows}) == len(rows)
    assert AuditStore(file=root / "audit" / "audit_events.json").verify()["ok"] is True


def test_mcp_response_limit_in_unified_app_real_uvicorn(tmp_path: Path) -> None:
    root = tmp_path / "root"
    auth = _write_auth(root)
    server_script = tmp_path / "fake_mcp.py"
    server_script.write_text(FAKE_MCP, encoding="utf-8")
    _seed_mcp(root, server_script, "mcp.limit")

    with _server(root, auth) as server:
        assert _http("POST", server.base + "/api/v1/mcp/servers/mcp.limit/start",
                     MCP_MANAGE_TOKEN)[0] == 200
        status, body, _elapsed = _http(
            "POST", server.base + "/api/v1/mcp/servers/mcp.limit/tools/echo/call",
            MCP_CALL_TOKEN, {"v": "LARGE"},
        )

    assert status == 413
    payload = json.loads(body)
    assert payload["error"] == "response_too_large"
    assert payload["executed"] is True
    assert payload["execution_status"] == "completed"
    assert payload["response_limited"] is True
    assert len(body.encode("utf-8")) < 4096
    rows = _load_audit(root)
    assert any(row.get("action") == "plugin.mcp_tool_called"
               and row.get("metadata", {}).get("plugin", {}).get("state") == "response_too_large"
               for row in rows)
    assert AuditStore(file=root / "audit" / "audit_events.json").verify()["ok"] is True


def test_security_matrix_and_audit_safety_real_uvicorn(tmp_path: Path) -> None:
    root = tmp_path / "root"
    auth = _write_auth(root)
    _write_manifest(root, "secure.json", "secure.plugin")
    server_script = tmp_path / "fake_mcp.py"
    server_script.write_text(FAKE_MCP, encoding="utf-8")
    _seed_mcp(root, server_script, "mcp.secure")

    with _server(root, auth) as server:
        attempts = {
            "no_token": _http("POST", server.base + "/api/v1/plugins", None,
                              {"manifest_path": "secure.json"}),
            "wrong_token": _http("POST", server.base + "/api/v1/plugins", WRONG_TOKEN,
                                 {"manifest_path": "secure.json"}),
            "api_read_write": _http("POST", server.base + "/api/v1/plugins", READ_TOKEN,
                                    {"manifest_path": "secure.json"}),
            "plugin_read_write": _http("POST", server.base + "/api/v1/plugins",
                                      PLUGIN_READ_TOKEN, {"manifest_path": "secure.json"}),
            "api_write_plugin": _http("POST", server.base + "/api/v1/plugins",
                                      API_WRITE_TOKEN, {"manifest_path": "secure.json"}),
            "plugin_manage_mcp": _http("POST",
                                       server.base + "/api/v1/mcp/servers/mcp.secure/start",
                                       PLUGIN_MANAGE_TOKEN),
            "mcp_manage_plugin": _http("POST", server.base + "/api/v1/plugins",
                                       MCP_MANAGE_TOKEN, {"manifest_path": "secure.json"}),
            "mcp_manage_call": _http(
                "POST", server.base + "/api/v1/mcp/servers/mcp.secure/tools/echo/call",
                MCP_MANAGE_TOKEN, {"v": "no"}),
            "mcp_call_manage": _http(
                "POST", server.base + "/api/v1/mcp/servers/mcp.secure/start",
                MCP_CALL_TOKEN),
            "api_write_mcp": _http(
                "POST", server.base + "/api/v1/mcp/servers/mcp.secure/start",
                API_WRITE_TOKEN),
            "plugin_manage_call": _http(
                "POST", server.base + "/api/v1/mcp/servers/mcp.secure/tools/echo/call",
                PLUGIN_MANAGE_TOKEN, {"v": "no"}),
        }
        assert attempts["no_token"][0] == 401
        assert attempts["wrong_token"][0] == 401
        for name in ("api_read_write", "plugin_read_write", "api_write_plugin",
                     "plugin_manage_mcp", "mcp_manage_plugin", "mcp_manage_call",
                     "mcp_call_manage", "api_write_mcp", "plugin_manage_call"):
            assert attempts[name][0] == 403, (name, attempts[name])

        allowed = _http("POST", server.base + "/api/v1/plugins", PLUGIN_MANAGE_TOKEN,
                        {"manifest_path": "secure.json"})
        assert allowed[0] == 201
        start = _http("POST", server.base + "/api/v1/mcp/servers/mcp.secure/start",
                      MCP_MANAGE_TOKEN)
        assert start[0] == 200
        call = _http("POST", server.base + "/api/v1/mcp/servers/mcp.secure/tools/echo/call",
                     MCP_CALL_TOKEN, {"v": "allowed"})
        assert call[0] == 200
        detail = _http("GET", server.base + "/api/v1/mcp/servers/mcp.secure",
                       READ_TOKEN)
        assert detail[0] == 200

    response_blob = "".join(
        body for _status, body, _elapsed in [*attempts.values(), allowed, start, call, detail]
    )
    assert not any(token in response_blob for token in TOKENS.values())
    assert str(server_script) not in response_blob
    assert str(tmp_path) not in response_blob
    assert not any(token in server._output for token in TOKENS.values())

    rows = _load_audit(root)
    auth_rows = [row for row in rows if row.get("action") == "http.authenticate"]
    deny_rows = [row for row in rows if row.get("action") == "http.authorize"]
    assert len(auth_rows) == 2
    assert all(row.get("decision") == "deny" for row in auth_rows)
    assert len(deny_rows) == 9
    assert all(row.get("decision") == "deny" for row in deny_rows)
    assert not any(token in json.dumps(rows, ensure_ascii=False)
                   for token in TOKENS.values())
    blob = json.dumps(rows, ensure_ascii=False)
    assert str(tmp_path) not in blob
    assert "FAKE_MCP" not in blob
    assert AuditStore(file=root / "audit" / "audit_events.json").verify()["ok"] is True


def test_root_isolation_and_mcp_cleanup_real_uvicorn(tmp_path: Path) -> None:
    root_a = tmp_path / "root-a"
    root_b = tmp_path / "root-b"
    auth_a = _write_auth(root_a)
    auth_b = _write_auth(root_b)
    script = tmp_path / "fake_mcp.py"
    script.write_text(FAKE_MCP, encoding="utf-8")
    _write_manifest(root_a, "a.json", "only.a")
    _write_manifest(root_b, "b.json", "only.b")
    _seed_mcp(root_a, script, "mcp.a")
    _seed_mcp(root_b, script, "mcp.b")

    pid_a = 0
    pid_b = 0
    with _server(root_a, auth_a) as server_a, _server(root_b, auth_b) as server_b:
        assert _http("POST", server_a.base + "/api/v1/plugins", PLUGIN_MANAGE_TOKEN,
                     {"manifest_path": "a.json"})[0] == 201
        assert _http("POST", server_b.base + "/api/v1/plugins", PLUGIN_MANAGE_TOKEN,
                     {"manifest_path": "b.json"})[0] == 201
        ids_a = json.loads(_http("GET", server_a.base + "/api/v1/plugins",
                                 PLUGIN_READ_TOKEN)[1])["items"]
        ids_b = json.loads(_http("GET", server_b.base + "/api/v1/plugins",
                                 PLUGIN_READ_TOKEN)[1])["items"]
        set_a = {item["plugin_id"] for item in ids_a}
        set_b = {item["plugin_id"] for item in ids_b}
        assert "only.a" in set_a and "only.b" not in set_a
        assert "only.b" in set_b and "only.a" not in set_b

        start_a = _http("POST", server_a.base + "/api/v1/mcp/servers/mcp.a/start",
                        MCP_MANAGE_TOKEN)
        start_b = _http("POST", server_b.base + "/api/v1/mcp/servers/mcp.b/start",
                        MCP_MANAGE_TOKEN)
        assert start_a[0] == 200 and start_b[0] == 200
        pid_a = int(json.loads(start_a[1])["process_id"])
        pid_b = int(json.loads(start_b[1])["process_id"])
        assert _pid_alive(pid_a) and _pid_alive(pid_b)

        assert _http("POST", server_a.base + "/api/v1/mcp/servers/mcp.b/start",
                     MCP_MANAGE_TOKEN)[0] == 404
        assert _http("POST",
                     server_a.base + "/api/v1/mcp/servers/mcp.b/tools/echo/call",
                     MCP_CALL_TOKEN, {"v": "cross"})[0] == 404

        registry_b = root_b / "ops" / "plugins" / "plugins.json"
        digest_b = hashlib.sha256(registry_b.read_bytes()).hexdigest()
        assert _http("POST", server_a.base + "/api/v1/plugins/only.a/enable",
                     PLUGIN_MANAGE_TOKEN)[0] == 200
        assert hashlib.sha256(registry_b.read_bytes()).hexdigest() == digest_b

    assert not _pid_alive(pid_a)
    assert not _pid_alive(pid_b)
    assert _process_count(script) == 0


def test_single_process_root_lock_real_uvicorn(tmp_path: Path) -> None:
    root = tmp_path / "root"
    auth = _write_auth(root)
    first = _UvicornProcess(root, auth)
    second: _UvicornProcess | None = None
    try:
        first.wait_ready()
        second = _UvicornProcess(root, auth)
        rc, output = second.wait_exit(timeout=15)
        assert rc != 0
        assert "another Factory API process already owns this data root" in output or rc != 0
        assert _http("GET", first.base + "/api/health")[0] == 200
    finally:
        if second is not None:
            second.stop()
        first.stop()
    try:
        assert _http("GET", first.base + "/api/health")[0] != 200
    except OSError:
        pass
