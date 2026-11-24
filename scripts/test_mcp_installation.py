"""T2-C-05A: MCP Server installation lifecycle through CLI and HTTP API.

The fast tests use a local stdio MCP server so authentication, authorization,
audit, update and cleanup semantics can be asserted deterministically.  One
slow end-to-end test installs the official filesystem server, discovers and
calls a real tool, updates it, and uninstalls it.
"""

from __future__ import annotations

import hashlib
import json
import os
import shutil
import subprocess
import sys
import time
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT))
sys.path.insert(0, str(REPO_ROOT / "src"))

from ai_factory_os.infrastructure.plugins import kernel as K
from ai_factory_os.infrastructure.plugins.mcp_installer import (
    InstallationError,
    InstallSpec,
    get_installation,
    install_mcp_server,
    installation_record_path,
    list_installations,
    update_mcp_server,
)
from ai_factory_os.infrastructure.plugins.mcp_session_manager import (
    get_manager,
    shutdown_all_managers,
)
from apps.api.main import create_app

INSTALL_TOKEN = "mcp-install-" + "i" * 48
MANAGE_TOKEN = "mcp-manage-" + "m" * 48
CALL_TOKEN = "mcp-call-" + "c" * 48
READ_TOKEN = "api-read-" + "r" * 48
WRITE_TOKEN = "api-write-" + "w" * 48
WRONG_TOKEN = "mcp-wrong-" + "x" * 48

FAKE_SERVER = r'''
import json, os, sys

mode = os.environ.get("FAKE_MODE", "one")
for line in sys.stdin:
    try:
        msg = json.loads(line)
    except ValueError:
        continue
    mid = msg.get("id")
    if mid is None:
        continue
    method = msg.get("method")
    if method == "initialize":
        result = {"protocolVersion": "2024-11-05", "capabilities": {},
                  "serverInfo": {"name": "fake-" + mode}}
    elif method == "tools/list":
        result = {"tools": [
            {"name": "echo", "description": "echo env", "inputSchema": {"type": "object"}},
            {"name": "read_text_file", "description": "read", "inputSchema": {"type": "object"}},
        ] if mode == "one" else [
            {"name": "echo2", "description": "second", "inputSchema": {"type": "object"}},
        ]}
    elif method == "tools/call":
        params = msg.get("params") or {}
        name = params.get("name")
        args = params.get("arguments") or {}
        if name == "read_text_file":
            try:
                text = open(str(args.get("path")), encoding="utf-8").read()
            except OSError as exc:
                text = "ERR:" + str(exc)
        elif name == "echo2":
            text = "SECOND"
        else:
            text = os.environ.get("INSTALL_SECRET", "NOENV")
        result = {"content": [{"type": "text", "text": text}], "isError": False}
    else:
        result = {}
    print(json.dumps({"jsonrpc": "2.0", "id": mid, "result": result}), flush=True)
'''.lstrip()


def _write_auth(root: Path) -> Path:
    rows = [
        ("installer", INSTALL_TOKEN, ["api:read", "mcp:install"]),
        ("manager", MANAGE_TOKEN, ["api:read", "mcp:manage", "plugin:manage"]),
        ("caller", CALL_TOKEN, ["api:read", "mcp:call"]),
        ("reader", READ_TOKEN, ["api:read", "plugin:read"]),
        ("writer", WRITE_TOKEN, ["api:write"]),
    ]
    path = root / "api" / "auth.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({"version": 1, "principals": [
        {"principal_id": pid, "permissions": perms,
         "token_sha256": hashlib.sha256(token.encode()).hexdigest()}
        for pid, token, perms in rows
    ]}), encoding="utf-8")
    path.chmod(0o600)
    return path


def _app(root: Path):
    return create_app(root=root, auth_file=_write_auth(root))


def _headers(token: str, trace: str = "") -> dict[str, str]:
    headers = {"Authorization": f"Bearer {token}"}
    if trace:
        headers["X-Request-ID"] = trace
    return headers


@pytest.fixture()
def fake(tmp_path: Path) -> dict[str, Path]:
    first = tmp_path / "fake-one.py"
    second = tmp_path / "fake-two.py"
    first.write_text(FAKE_SERVER, encoding="utf-8")
    second.write_text(
        FAKE_SERVER.replace('os.environ.get("FAKE_MODE", "one")', '"two"'),
        encoding="utf-8",
    )
    root = tmp_path / "root"
    root.mkdir()
    yield {"root": root, "first": first, "second": second, "tmp": tmp_path}
    shutdown_all_managers()


def _install_body(fake: dict[str, Path], *, plugin_id: str = "mcp.fake",
                  command: Path | None = None, secret: str = "do-not-leak") -> dict:
    return {
        "plugin_id": plugin_id,
        "source": "local",
        "command": sys.executable,
        "args": [str(command or fake["first"])],
        "env": {"INSTALL_SECRET": secret},
        "permissions": ["read_files"],
        "timeout": 10,
        "name": "Fake MCP",
    }




def _enable(client, plugin_id: str = "mcp.fake") -> None:
    """★ 产品契约：Install / Register / Enable 三者独立。

    安装器只负责装好并登记为 REGISTERED；执行前必须**显式 Enable**。
    本辅助把所有"安装后要跑"的测试改成显式启用的写法。
    """
    r = client.post(f"/api/v1/plugins/{plugin_id}/enable",
                    headers=_headers(MANAGE_TOKEN))
    assert r.status_code == 200, r.text


def _events(root: Path) -> list[dict]:
    path = root / "audit" / "audit_events.json"
    if not path.is_file():
        return []
    return json.loads(path.read_text(encoding="utf-8"))


def _pid_alive(pid: int | None) -> bool:
    if not pid:
        return False
    try:
        os.kill(pid, 0)
        return True
    except OSError:
        return False


def test_installation_authentication_and_scope_matrix(fake) -> None:
    root = fake["root"]
    body = _install_body(fake)
    routes = [
        ("POST", "/api/v1/mcp/installations", body),
        ("POST", "/api/v1/mcp/installations/mcp.fake/update", {}),
        ("DELETE", "/api/v1/mcp/installations/mcp.fake", None),
        ("GET", "/api/v1/mcp/installations", None),
        ("GET", "/api/v1/mcp/installations/mcp.fake", None),
    ]
    with TestClient(_app(root)) as client:
        for method, path, payload in routes:
            kwargs = {"json": payload} if payload is not None else {}
            assert client.request(method, path, **kwargs).status_code == 401
            wrong = client.request(method, path, headers=_headers(WRONG_TOKEN), **kwargs)
            assert wrong.status_code == 401, (method, path, wrong.text)
            for token in (READ_TOKEN, WRITE_TOKEN, MANAGE_TOKEN, CALL_TOKEN):
                trace = "mcp-install-scope-denied-0002" if (
                    method == "POST" and path == "/api/v1/mcp/installations"
                    and token == READ_TOKEN
                ) else ""
                response = client.request(
                    method, path, headers=_headers(token, trace), **kwargs,
                )
                assert response.status_code == 403, (token, method, path, response.text)
                assert "mcp:install" in response.text
        missing_trace = "mcp-install-auth-missing-0001"
        assert client.get(
            "/api/v1/mcp/installations",
            headers={"X-Request-ID": missing_trace},
        ).status_code == 401
        denied_trace = "mcp-install-scope-denied-0002"
    rows = _events(root)
    missing = [r for r in rows if r.get("trace_id") == missing_trace]
    assert missing and missing[0]["action"] == "http.authenticate"
    denied = [r for r in rows if r.get("trace_id") == denied_trace]
    assert denied
    assert denied[0]["action"] == "http.authorize"
    assert denied[0]["metadata"]["permission"] == "mcp:install"


def test_real_http_install_probe_start_call_stop_and_audit(fake) -> None:
    root = fake["root"]
    secret = "t2c05a-env-secret-value"
    arg_secret = "t2c05a-arg-secret-value"
    trace = "mcp-install-api-trace-0001"
    body = _install_body(fake, secret=secret)
    body["args"].extend(["--token", arg_secret, "--api-key=arg-api-key-value"])
    with TestClient(_app(root)) as client:
        created = client.post(
            "/api/v1/mcp/installations",
            headers=_headers(INSTALL_TOKEN, trace),
            json=body,
        )
        assert created.status_code == 201, created.text
        installed = created.json()
        assert installed["status"] == "INSTALLED"
        assert installed["evidence"]["probe"]["tool_count"] == 2
        assert secret not in created.text
        assert arg_secret not in created.text
        assert installed["env_keys"] == ["INSTALL_SECRET"]

        listing = client.get(
            "/api/v1/mcp/installations", headers=_headers(INSTALL_TOKEN),
        )
        assert listing.status_code == 200
        assert listing.json()["count"] == 1
        assert listing.json()["items"][0]["plugin_id"] == "mcp.fake"
        assert secret not in listing.text
        assert arg_secret not in listing.text

        detail = client.get(
            "/api/v1/mcp/installations/mcp.fake", headers=_headers(INSTALL_TOKEN),
        )
        assert detail.status_code == 200
        assert detail.json()["kernel"]["registered"] is True
        assert detail.json()["install_dir"] is None
        assert secret not in detail.text
        assert arg_secret not in detail.text
        discovered = client.get(
            "/api/v1/mcp/servers", headers=_headers(INSTALL_TOKEN),
        )
        assert discovered.status_code == 200
        assert any(s["server_id"] == "mcp.fake" for s in discovered.json()["servers"])

        # ★ 产品契约：安装后仍是 REGISTERED，执行前必须显式 Enable
        _enable(client)
        started = client.post(
            "/api/v1/mcp/servers/mcp.fake/start", headers=_headers(MANAGE_TOKEN),
        )
        assert started.status_code == 200, started.text
        pid = started.json()["process_id"]
        assert _pid_alive(pid)

        called = client.post(
            "/api/v1/mcp/servers/mcp.fake/tools/echo/call",
            headers=_headers(CALL_TOKEN), json={},
        )
        assert called.status_code == 200, called.text
        assert secret in json.dumps(called.json())

        stopped = client.post(
            "/api/v1/mcp/servers/mcp.fake/stop", headers=_headers(MANAGE_TOKEN),
        )
        assert stopped.status_code == 200
        assert stopped.json()["stopped"] is True
        assert not _pid_alive(pid)

    rows = _events(root)
    install_rows = [r for r in rows if r.get("trace_id") == trace]
    assert any(r.get("event_type") == "MCP_INSTALLED" for r in install_rows)
    assert any(r.get("action") == "mcp.install" for r in install_rows)
    assert any(r.get("metadata", {}).get("plugin_id") == "mcp.fake" for r in install_rows)
    audit_text = (root / "audit" / "audit_events.json").read_text(encoding="utf-8")
    assert secret not in audit_text
    assert INSTALL_TOKEN not in audit_text


def test_install_idempotence_conflict_and_failure_cleanup(fake) -> None:
    root = fake["root"]
    body = _install_body(fake)
    with TestClient(_app(root)) as client:
        first = client.post(
            "/api/v1/mcp/installations", headers=_headers(INSTALL_TOKEN), json=body,
        )
        assert first.status_code == 201
        again = client.post(
            "/api/v1/mcp/installations", headers=_headers(INSTALL_TOKEN), json=body,
        )
        assert again.status_code == 200
        assert again.json()["idempotent"] is True
        assert again.json()["created"] is False

        conflict = client.post(
            "/api/v1/mcp/installations",
            headers=_headers(INSTALL_TOKEN),
            json=_install_body(fake, command=fake["second"]),
        )
        assert conflict.status_code == 409
        assert conflict.json()["code"] == "installation_conflict"

        missing = _install_body(fake, plugin_id="mcp.missing")
        missing["command"] = str(fake["tmp"] / "does-not-exist")
        failed = client.post(
            "/api/v1/mcp/installations",
            headers=_headers(INSTALL_TOKEN), json=missing,
        )
        assert failed.status_code == 422
        assert failed.json()["code"] == "command_not_found"
        assert K.get_plugin(root, "mcp.missing") is None
        record = json.loads(
            installation_record_path(root, "mcp.missing").read_text(encoding="utf-8")
        )
        assert record["status"] == "FAILED"
        assert record["error"]["code"] == "command_not_found"
        assert not list((root / "ops" / "mcp" / "installations" / "mcp.missing").glob("*/node_modules"))


def test_install_rejects_symlinked_plugin_directory(fake) -> None:
    root = fake["root"]
    outside = fake["tmp"] / "outside-installations"
    outside.mkdir()
    base = root / "ops" / "mcp" / "installations"
    base.mkdir(parents=True)
    (base / "mcp.link").symlink_to(outside, target_is_directory=True)

    with pytest.raises(InstallationError) as caught:
        install_mcp_server(root, "mcp.link", InstallSpec(
            source="local",
            command=sys.executable,
            server_args=[str(fake["first"])],
            timeout=10,
        ))

    assert caught.value.code == "managed_path_symlink"
    assert list(outside.iterdir()) == []

    record_dir = base / "mcp.record"
    record_dir.mkdir()
    outside_record = outside / "installation.json"
    outside_record.write_text('{"status": "INSTALLED"}', encoding="utf-8")
    (record_dir / "installation.json").symlink_to(outside_record)
    with pytest.raises(InstallationError) as record_caught:
        get_installation(root, "mcp.record")
    assert record_caught.value.code == "managed_path_symlink"

    linked_root = fake["tmp"] / "root-linked-base"
    (linked_root / "ops" / "mcp").mkdir(parents=True)
    (linked_root / "ops" / "mcp" / "installations").symlink_to(outside)
    with pytest.raises(InstallationError) as base_caught:
        install_mcp_server(linked_root, "mcp.base", InstallSpec(
            source="local", command=sys.executable, timeout=10,
        ))
    assert base_caught.value.code == "managed_path_symlink"


def test_update_restarts_running_server_and_uninstall_keeps_source(fake) -> None:
    root = fake["root"]
    with TestClient(_app(root)) as client:
        assert client.post(
            "/api/v1/mcp/installations",
            headers=_headers(INSTALL_TOKEN), json=_install_body(fake),
        ).status_code == 201
        # ★ 产品契约：安装后仍是 REGISTERED，执行前必须显式 Enable
        _enable(client)
        started = client.post(
            "/api/v1/mcp/servers/mcp.fake/start", headers=_headers(MANAGE_TOKEN),
        )
        old_pid = started.json()["process_id"]

        updated = client.post(
            "/api/v1/mcp/installations/mcp.fake/update",
            headers=_headers(INSTALL_TOKEN),
            json={"args": [str(fake["second"])], "name": "Fake MCP v2"},
        )
        assert updated.status_code == 200, updated.text
        assert updated.json()["updated"] is True
        assert updated.json()["restarted"] is True
        assert updated.json()["name"] == "Fake MCP v2"
        assert updated.json()["history"][-1]["action"] == "update"
        assert not _pid_alive(old_pid)
        state = client.get(
            "/api/v1/mcp/servers/mcp.fake", headers=_headers(MANAGE_TOKEN),
        )
        assert state.status_code == 200
        assert state.json()["state"] == "RUNNING"
        new_pid = state.json()["process_id"]
        assert _pid_alive(new_pid)
        called = client.post(
            "/api/v1/mcp/servers/mcp.fake/tools/echo2/call",
            headers=_headers(CALL_TOKEN), json={},
        )
        assert called.status_code == 200
        assert "SECOND" in json.dumps(called.json())

        removed = client.delete(
            "/api/v1/mcp/installations/mcp.fake", headers=_headers(INSTALL_TOKEN),
        )
        assert removed.status_code == 200
        assert removed.json()["stopped"] is True
        assert not _pid_alive(new_pid)
        assert fake["second"].is_file(), "卸载不得删除用户已有本地命令"
        assert K.get_plugin(root, "mcp.fake") is None
        assert list_installations(root)["count"] == 0


def test_update_failure_preserves_running_old_server(fake) -> None:
    root = fake["root"]
    with TestClient(_app(root)) as client:
        assert client.post(
            "/api/v1/mcp/installations",
            headers=_headers(INSTALL_TOKEN), json=_install_body(fake),
        ).status_code == 201
        # ★ 安装后是 REGISTERED，执行前显式 Enable
        _enable(client, "mcp.fake")
        pid = client.post(
            "/api/v1/mcp/servers/mcp.fake/start", headers=_headers(MANAGE_TOKEN),
        ).json()["process_id"]
        before = client.get(
            "/api/v1/mcp/installations/mcp.fake", headers=_headers(INSTALL_TOKEN),
        ).json()

        failed = client.post(
            "/api/v1/mcp/installations/mcp.fake/update",
            headers=_headers(INSTALL_TOKEN),
            json={"command": str(fake["tmp"] / "missing-update-command")},
        )
        assert failed.status_code == 422
        assert _pid_alive(pid), "更新前失败不得停止旧版本"
        after = client.get(
            "/api/v1/mcp/installations/mcp.fake", headers=_headers(INSTALL_TOKEN),
        ).json()
        assert after["installed_version"] == before["installed_version"]
        assert after["command"] == before["command"]
        assert after["error"]["action"] == "update"


def test_persistence_failure_after_update_restores_old_process(fake) -> None:
    root = fake["root"]
    install_mcp_server(
        root, "mcp.rollback",
        InstallSpec(source="local", command=sys.executable,
                    server_args=[str(fake["first"])], timeout=10),
    )
    # ★ 产品契约：安装后是 REGISTERED，执行前必须显式 Enable
    K.plugin_status(root, "mcp.rollback", target="ENABLED", actor="test")
    manager = get_manager(root)
    assert manager.start_server("mcp.rollback")["ok"] is True

    audit_file = root / "audit" / "audit_events.json"
    audit_file.unlink()
    audit_file.mkdir()
    with pytest.raises(InstallationError, match="审计"):
        update_mcp_server(
            root, "mcp.rollback",
            overrides={"server_args": [str(fake["second"])]},
        )

    status = manager.get_server_status("mcp.rollback")
    assert status["state"] == "RUNNING"
    tools = manager.peek_tools("mcp.rollback")
    names = [tool["name"] for tool in tools["tools"]]
    assert "echo" in names
    assert "echo2" not in names


def test_audit_failure_cannot_return_success(fake) -> None:
    root = fake["root"]
    audit_path = root / "audit" / "audit_events.json"
    audit_path.parent.mkdir(parents=True, exist_ok=True)
    audit_path.mkdir()
    with TestClient(_app(root)) as client:
        response = client.post(
            "/api/v1/mcp/installations",
            headers=_headers(INSTALL_TOKEN), json=_install_body(fake),
        )
    assert response.status_code == 500
    assert "audit" in response.text.lower()
    assert K.get_plugin(root, "mcp.fake") is None


def test_root_isolation_and_cli_api_consistency(fake) -> None:
    root_a = fake["root"]
    root_b = fake["tmp"] / "root-b"
    env = os.environ.copy()
    env.update({"npm_config_cache": str(fake["tmp"] / "npm-cache")})
    cmd = [
        str(REPO_ROOT / ".venv" / "bin" / "factory"),
        "--root", str(root_a), "--json", "mcp", "install", "mcp.cli",
        "--source", "local", "--command", sys.executable,
        "--arg", str(fake["first"]), "--env", "INSTALL_SECRET=cli-secret",
        "--timeout", "10",
    ]
    cli = subprocess.run(cmd, capture_output=True, text=True, env=env, timeout=60)
    assert cli.returncode == 0, cli.stderr
    cli_result = json.loads(cli.stdout)
    assert cli_result["status"] == "INSTALLED"
    assert "cli-secret" not in cli.stdout

    with TestClient(_app(root_a)) as client:
        api_result = client.get(
            "/api/v1/mcp/installations/mcp.cli", headers=_headers(INSTALL_TOKEN),
        )
        assert api_result.status_code == 200
        assert api_result.json()["installed_version"] == cli_result["installed_version"]
        assert api_result.json()["source"] == cli_result["source"]
        assert api_result.json()["evidence"]["probe"]["tool_count"] == 2

    with TestClient(_app(root_b)) as client:
        assert client.get(
            "/api/v1/mcp/installations/mcp.cli", headers=_headers(INSTALL_TOKEN),
        ).status_code == 404
        assert client.get(
            "/api/v1/mcp/installations", headers=_headers(INSTALL_TOKEN),
        ).json()["count"] == 0

    cli_list = subprocess.run(
        [str(REPO_ROOT / ".venv" / "bin" / "factory"), "--root", str(root_a),
         "--json", "mcp", "list"],
        capture_output=True, text=True, env=env, timeout=60,
    )
    assert cli_list.returncode == 0, cli_list.stderr
    assert any(
        row.get("plugin_id") == "mcp.cli"
        for row in json.loads(cli_list.stdout).get("plugins", [])
    )

    cli_installed = subprocess.run(
        [str(REPO_ROOT / ".venv" / "bin" / "factory"), "--root", str(root_a),
         "--json", "mcp", "installed"],
        capture_output=True, text=True, env=env, timeout=60,
    )
    assert cli_installed.returncode == 0, cli_installed.stderr
    assert json.loads(cli_installed.stdout)["count"] == 1
    assert "cli-secret" not in cli_installed.stdout

    cli_detail = subprocess.run(
        [str(REPO_ROOT / ".venv" / "bin" / "factory"), "--root", str(root_a),
         "--json", "mcp", "installation", "mcp.cli"],
        capture_output=True, text=True, env=env, timeout=60,
    )
    assert cli_detail.returncode == 0, cli_detail.stderr
    cli_detail_json = json.loads(cli_detail.stdout)
    assert cli_detail_json["plugin_id"] == "mcp.cli"
    assert cli_detail_json["installed_version"] == cli_result["installed_version"]
    assert cli_detail_json["env_keys"] == ["INSTALL_SECRET"]
    assert "cli-secret" not in cli_detail.stdout

    cli_update = subprocess.run(
        [str(REPO_ROOT / ".venv" / "bin" / "factory"), "--root", str(root_a),
         "--json", "mcp", "update", "mcp.cli", "--arg", str(fake["second"])],
        capture_output=True, text=True, env=env, timeout=60,
    )
    assert cli_update.returncode == 0, cli_update.stderr
    assert json.loads(cli_update.stdout)["updated"] is True

    cli_remove = subprocess.run(
        [str(REPO_ROOT / ".venv" / "bin" / "factory"), "--root", str(root_a),
         "--json", "mcp", "uninstall", "mcp.cli"],
        capture_output=True, text=True, env=env, timeout=60,
    )
    assert cli_remove.returncode == 0, cli_remove.stderr
    assert json.loads(cli_remove.stdout)["uninstalled"] is True


def test_update_can_clear_environment(fake) -> None:
    root = fake["root"]
    with TestClient(_app(root)) as client:
        assert client.post(
            "/api/v1/mcp/installations",
            headers=_headers(INSTALL_TOKEN),
            json=_install_body(fake, secret="clear-me"),
        ).status_code == 201

        updated = client.post(
            "/api/v1/mcp/installations/mcp.fake/update",
            headers=_headers(INSTALL_TOKEN), json={"env": {}},
        )
        assert updated.status_code == 200, updated.text
        assert updated.json()["env_keys"] == []
        assert (K.get_plugin(root, "mcp.fake") or {}).get("configuration", {}).get("env") == {}

        # ★ 产品契约：安装后仍是 REGISTERED，执行前必须显式 Enable
        _enable(client)
        started = client.post(
            "/api/v1/mcp/servers/mcp.fake/start", headers=_headers(MANAGE_TOKEN),
        )
        assert started.status_code == 200, started.text
        called = client.post(
            "/api/v1/mcp/servers/mcp.fake/tools/echo/call",
            headers=_headers(CALL_TOKEN), json={},
        )
        assert called.status_code == 200, called.text
        assert "NOENV" in json.dumps(called.json())
        client.post("/api/v1/mcp/servers/mcp.fake/stop", headers=_headers(MANAGE_TOKEN))


@pytest.mark.slow
def test_official_filesystem_full_lifecycle(tmp_path: Path) -> None:
    if shutil.which("npm") is None or shutil.which("node") is None:
        pytest.skip("node/npm unavailable")
    root = tmp_path / "root"
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    marker = "T2C05A-OFFICIAL-FILE-9f7c"
    (workspace / "evidence.txt").write_text(marker + "\n", encoding="utf-8")
    with TestClient(_app(root)) as client:
        body = {
            "plugin_id": "mcp.filesystem",
            "source": "npm",
            "package": "@modelcontextprotocol/server-filesystem",
            "version": "2.4.0",
            "args": ["--read-only", str(workspace)],
            "permissions": ["read_files"],
            "timeout": 30,
            "name": "Official Filesystem",
        }
        created = client.post(
            "/api/v1/mcp/installations",
            headers=_headers(INSTALL_TOKEN), json=body,
        )
        assert created.status_code == 201, created.text
        installed = created.json()
        assert installed["installed_version"] == "2.4.0"
        assert installed["evidence"]["probe"]["tool_count"] >= 10
        assert str(tmp_path) not in created.text
        discovered = client.get(
            "/api/v1/mcp/servers", headers=_headers(INSTALL_TOKEN),
        )
        assert discovered.status_code == 200
        assert any(
            s["server_id"] == "mcp.filesystem"
            for s in discovered.json()["servers"]
        )

        # ★ 安装后是 REGISTERED，执行前显式 Enable

        _enable(client, "mcp.filesystem")

        started = client.post(

            "/api/v1/mcp/servers/mcp.filesystem/start",
            headers=_headers(MANAGE_TOKEN),
        )
        assert started.status_code == 200, started.text
        pid = started.json()["process_id"]
        assert _pid_alive(pid)
        assert started.json()["tool_count"] >= 10

        called = client.post(
            "/api/v1/mcp/servers/mcp.filesystem/tools/read_text_file/call",
            headers=_headers(CALL_TOKEN),
            json={"path": str(workspace / "evidence.txt")},
        )
        assert called.status_code == 200, called.text
        assert marker in json.dumps(called.json())

        stopped = client.post(
            "/api/v1/mcp/servers/mcp.filesystem/stop",
            headers=_headers(MANAGE_TOKEN),
        )
        assert stopped.status_code == 200
        assert not _pid_alive(pid)

        updated = client.post(
            "/api/v1/mcp/installations/mcp.filesystem/update",
            headers=_headers(INSTALL_TOKEN),
            json={"version": "2025.8.18", "args": [str(workspace)]},
        )
        assert updated.status_code == 200, updated.text
        assert updated.json()["installed_version"] == "2025.8.18"
        assert len(updated.json()["managed_paths"]) >= 2, "更新必须保留回滚版本目录"

        removed = client.delete(
            "/api/v1/mcp/installations/mcp.filesystem",
            headers=_headers(INSTALL_TOKEN),
        )
        assert removed.status_code == 200
        assert removed.json()["shared_npm_cache_preserved"] is True
        assert (root / "ops" / "mcp" / "npm-cache").is_dir(), "共享缓存被误删"
        assert (workspace / "evidence.txt").read_text(encoding="utf-8").strip() == marker
    shutdown_all_managers()
    time.sleep(0.5)
    assert _pid_alive(pid) is False


def test_existing_plugin_read_api_still_works(fake) -> None:
    root = fake["root"]
    with TestClient(_app(root)) as client:
        client.post(
            "/api/v1/mcp/installations",
            headers=_headers(INSTALL_TOKEN), json=_install_body(fake),
        )
        response = client.get("/api/v1/plugins", headers=_headers(READ_TOKEN))
        assert response.status_code == 200
        assert any(p["plugin_id"] == "mcp.fake" for p in response.json()["items"])
        detail = client.get(
            "/api/v1/plugins/mcp.fake", headers=_headers(READ_TOKEN),
        )
        assert detail.status_code == 200
        assert detail.json()["plugin_id"] == "mcp.fake"
