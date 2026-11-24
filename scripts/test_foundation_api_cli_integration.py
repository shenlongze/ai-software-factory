"""F-1~F-4 Foundation API/CLI integration.

These tests exercise the real FastAPI app and the real CLI entry point against
isolated temporary roots.  They intentionally avoid service-private mocks so a
broken API -> service or CLI -> service wiring is visible here.
"""

from __future__ import annotations

import hashlib
import json
import os
import socket
import subprocess
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any

from fastapi.testclient import TestClient

REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT))
sys.path.insert(0, str(REPO_ROOT / "src"))

from ai_factory_os.services.foundation.diagnose import (
    PASS,
    REQUIRED_SUBDIRS,
    Doctor,
)
from ai_factory_os.services.foundation.lifecycle import (
    ALREADY_RUNNING,
    OK,
    REFUSED,
    RUNNING,
    LifecycleService,
    is_process_alive,
)
from apps.api.main import create_app
from apps.api.security import authorization_rule

TOKENS = {
    "reader": "foundation-reader-" + "a" * 40,
    "foundation_reader": "foundation-repair-uninstall-service-read-" + "b" * 40,
    "repair_executor": "foundation-repair-execute-" + "c" * 40,
    "uninstall_executor": "foundation-uninstall-execute-" + "d" * 40,
    "service_manager": "foundation-service-manage-" + "e" * 40,
    "plugin_reader": "foundation-plugin-read-" + "f" * 40,
}

PERMISSIONS = {
    "reader": ["api:read"],
    "foundation_reader": ["api:read", "repair:read", "uninstall:read", "service:read"],
    "repair_executor": ["api:read", "repair:read", "repair:execute"],
    "uninstall_executor": ["api:read", "uninstall:read", "uninstall:execute"],
    "service_manager": ["api:read", "service:read", "service:manage"],
    "plugin_reader": ["plugin:read"],
}


def _auth(root: Path) -> Path:
    root.mkdir(parents=True, exist_ok=True)
    auth_dir = root / "api"
    auth_dir.mkdir()
    path = auth_dir / "auth.json"
    path.write_text(
        json.dumps(
            {
                "version": 1,
                "principals": [
                    {
                        "principal_id": principal_id,
                        "token_sha256": hashlib.sha256(token.encode()).hexdigest(),
                        "permissions": PERMISSIONS[principal_id],
                    }
                    for principal_id, token in TOKENS.items()
                ],
            }
        ),
        encoding="utf-8",
    )
    os.chmod(path, 0o600)
    return path


def _headers(principal: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {TOKENS[principal]}"}


def _cli(root: Path, tmp_path: Path, *argv: str) -> subprocess.CompletedProcess[str]:
    home = tmp_path / "cli-home"
    home.mkdir(exist_ok=True)
    env = os.environ.copy()
    env.update(
        {
            "HOME": str(home),
            "XDG_CONFIG_HOME": str(tmp_path / "cli-xdg-config"),
            "XDG_DATA_HOME": str(tmp_path / "cli-xdg-data"),
            "PYTHONDONTWRITEBYTECODE": "1",
        }
    )
    for key in (
        "FACTORY_API_TOKEN",
        "FACTORY_API_PRINCIPAL_ID",
        "FACTORY_API_PERMISSIONS",
        "FACTORY_API_AUTH_FILE",
        "FACTORY_ROOT",
    ):
        env.pop(key, None)
    factory = REPO_ROOT / ".venv" / "bin" / "factory"
    command = [str(factory)] if factory.is_file() else [sys.executable, "-m", "apps.cli.main"]
    return subprocess.run(
        [*command, "--root", str(root), *argv],
        cwd=REPO_ROOT,
        env=env,
        capture_output=True,
        text=True,
        timeout=120,
        check=False,
    )


def _json_stdout(result: subprocess.CompletedProcess[str]) -> dict[str, Any]:
    assert result.returncode in (0, 10), result.stderr or result.stdout
    return json.loads(result.stdout)


def _required_dirs(root: Path) -> list[str]:
    return [name for name in REQUIRED_SUBDIRS if (root / name).exists()]


def _audit_rows(root: Path) -> list[dict[str, Any]]:
    path = root / "audit" / "audit_events.json"
    if not path.is_file():
        return []
    payload = json.loads(path.read_text(encoding="utf-8"))
    return payload if isinstance(payload, list) else list(payload.get("events") or [])


def _free_port(start: int = 19750) -> int:
    for port in range(start, start + 100):
        sock = socket.socket()
        try:
            sock.bind(("127.0.0.1", port))
            return port
        except OSError:
            continue
        finally:
            sock.close()
    raise RuntimeError("no free port")


def _http_json(
    method: str,
    url: str,
    *,
    principal: str,
    payload: dict[str, Any] | None = None,
) -> tuple[int, dict[str, Any]]:
    body = None if payload is None else json.dumps(payload).encode("utf-8")
    request = urllib.request.Request(
        url,
        data=body,
        method=method,
        headers={
            "Authorization": f"Bearer {TOKENS[principal]}",
            "Content-Type": "application/json",
        },
    )
    try:
        with urllib.request.urlopen(request, timeout=5) as response:
            return response.status, json.loads(response.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        return exc.code, json.loads(exc.read().decode("utf-8"))


def test_api_requires_bearer_and_openapi_declares_security(tmp_path: Path) -> None:
    root = tmp_path / "root"
    _auth(root)

    with TestClient(create_app(root=root)) as client:
        health = client.get("/api/health")
        assert health.status_code == 200
        assert health.json() == {"ok": True, "service": "factory-api"}

        assert client.get("/api/foundation/diagnose").status_code == 401
        wrong = client.get(
            "/api/foundation/diagnose",
            headers={"Authorization": "Bearer " + "z" * 40},
        )
        assert wrong.status_code == 401

        openapi = client.get("/openapi.json")
        assert openapi.status_code == 200
        schema = openapi.json()
        assert schema["components"]["securitySchemes"]["FactoryBearer"] == {
            "type": "http",
            "scheme": "bearer",
        }
        assert schema["paths"]["/api/foundation/diagnose"]["get"]["security"] == [
            {"FactoryBearer": []}
        ]
        assert "security" not in schema["paths"]["/api/health"]["get"]


def test_foundation_routes_are_complete_and_unique(tmp_path: Path) -> None:
    root = tmp_path / "root"
    _auth(root)
    app = create_app(root=root)

    expected = {
        ("GET", "/api/foundation/diagnose"),
        ("GET", "/api/foundation/repair/actions"),
        ("GET", "/api/foundation/repair/plan"),
        ("POST", "/api/foundation/repair/plan"),
        ("POST", "/api/foundation/repair/execute"),
        ("GET", "/api/foundation/uninstall/info"),
        ("GET", "/api/foundation/uninstall/plan"),
        ("POST", "/api/foundation/uninstall/execute"),
        ("GET", "/api/foundation/service/status"),
        ("POST", "/api/foundation/service/start"),
        ("POST", "/api/foundation/service/stop"),
        ("POST", "/api/foundation/service/restart"),
    }
    seen: dict[tuple[str, str], int] = {}
    duplicates: list[tuple[str, str]] = []
    for route in app.routes:
        path = getattr(route, "path", "")
        for method in getattr(route, "methods", ()) or ():
            key = (method, path)
            if key in seen:
                duplicates.append(key)
            seen[key] = seen.get(key, 0) + 1

    assert duplicates == []
    assert expected <= set(seen)


def test_foundation_permission_matrix(tmp_path: Path) -> None:
    root = tmp_path / "root"
    _auth(root)

    with TestClient(create_app(root=root)) as client:
        assert (
            client.get(
                "/api/foundation/diagnose?category=F1-01", headers=_headers("reader")
            ).status_code
            == 200
        )

        denied = [
            ("get", "/api/foundation/repair/actions", None),
            ("get", "/api/foundation/repair/plan", None),
            ("get", "/api/foundation/uninstall/info", None),
            ("get", "/api/foundation/uninstall/plan", None),
            ("get", "/api/foundation/service/status", None),
            ("post", "/api/foundation/repair/execute", {}),
            ("post", "/api/foundation/uninstall/execute", {}),
            ("post", "/api/foundation/service/stop", {}),
        ]
        for method, path, body in denied:
            response = client.request(method.upper(), path, headers=_headers("reader"), json=body)
            assert response.status_code == 403, (path, response.text)

        assert (
            client.get(
                "/api/foundation/repair/actions", headers=_headers("foundation_reader")
            ).status_code
            == 200
        )
        assert (
            client.get(
                "/api/foundation/repair/plan", headers=_headers("foundation_reader")
            ).status_code
            == 200
        )
        assert (
            client.get(
                "/api/foundation/uninstall/info", headers=_headers("foundation_reader")
            ).status_code
            == 200
        )
        assert (
            client.get(
                "/api/foundation/uninstall/plan", headers=_headers("foundation_reader")
            ).status_code
            == 200
        )
        assert (
            client.get(
                "/api/foundation/service/status", headers=_headers("foundation_reader")
            ).status_code
            == 200
        )

        repair_missing_id = client.post(
            "/api/foundation/repair/execute",
            headers=_headers("repair_executor"),
            json={},
        )
        assert repair_missing_id.status_code == 400
        uninstall_missing_id = client.post(
            "/api/foundation/uninstall/execute",
            headers=_headers("uninstall_executor"),
            json={},
        )
        assert uninstall_missing_id.status_code == 400
        start = client.post(
            "/api/foundation/service/start",
            headers=_headers("service_manager"),
            json={},
        )
        assert start.status_code == 200
        assert start.json()["result"] == ALREADY_RUNNING
        assert start.json()["pid"] == os.getpid()

        stop = client.post(
            "/api/foundation/service/stop", headers=_headers("service_manager"), json={}
        )
        assert stop.status_code == 409
        assert stop.json()["result"] == REFUSED
        assert is_process_alive(os.getpid())

        restart = client.post(
            "/api/foundation/service/restart",
            headers=_headers("service_manager"),
            json={},
        )
        assert restart.status_code == 409
        assert restart.json()["result"] == REFUSED
        assert is_process_alive(os.getpid())

        plugin_no_token = client.get("/api/v1/plugins")
        assert plugin_no_token.status_code == 401
        assert client.get("/api/v1/plugins", headers=_headers("reader")).status_code == 403
        assert client.get("/api/v1/plugins", headers=_headers("plugin_reader")).status_code == 200

    assert authorization_rule("POST", "/api/v1/plugins")[0] == "plugin:manage"
    assert authorization_rule("POST", "/api/v1/mcp/servers/x/start")[0] == "mcp:manage"
    assert authorization_rule("POST", "/api/v1/mcp/servers/x/tools/y/call")[0] == "mcp:call"
    assert authorization_rule("POST", "/api/foundation/service/start")[0] == "service:manage"
    assert authorization_rule("POST", "/api/foundation/repair/execute")[0] == "repair:execute"
    assert authorization_rule("POST", "/api/foundation/uninstall/execute")[0] == "uninstall:execute"


def test_doctor_api_and_cli_share_root_and_readonly_contract(tmp_path: Path) -> None:
    root = tmp_path / "root"
    _auth(root)
    before = set(_required_dirs(root))

    with TestClient(create_app(root=root)) as client:
        response = client.get("/api/foundation/diagnose?category=F1-01", headers=_headers("reader"))
        assert response.status_code == 200
        api_report = response.json()

    cli = _cli(root, tmp_path, "doctor", "--json", "--category", "F1-01")
    cli_report = _json_stdout(cli)

    assert cli.returncode == 0
    assert api_report["root"] == str(root)
    assert cli_report["root"] == str(root)
    assert api_report["readonly"] is True
    assert cli_report["readonly"] is True
    assert {row["check_id"] for row in api_report["results"]} == {
        row["check_id"] for row in cli_report["results"]
    }
    assert set(_required_dirs(root)) == before


def test_repair_cli_plan_and_api_execute_share_service(tmp_path: Path) -> None:
    root = tmp_path / "root"
    _auth(root)

    cli_plan = _cli(root, tmp_path, "repair", "plan", "--json")
    plan = _json_stdout(cli_plan)
    assert cli_plan.returncode == 10
    assert plan["actionable"] is True
    assert [step["action_id"] for step in plan["steps"]] == ["create_missing_dir"]

    with TestClient(create_app(root=root)) as client:
        response = client.post(
            "/api/foundation/repair/execute",
            headers=_headers("repair_executor"),
            json={"plan_id": plan["plan_id"]},
        )
        assert response.status_code == 200, response.text
        assert response.json()["status"] == "REPAIR_SUCCEEDED"
        request_id = response.headers["X-Request-ID"]

    after = Doctor(root).run(categories=["F1-02"])
    dir_check = next(row for row in after["results"] if row["check_id"] == "F1-02-02")
    assert dir_check["status"] == PASS

    audit = next(row for row in _audit_rows(root) if row.get("action") == "repair.execute")
    assert audit["actor_id"] == "repair_executor"
    assert audit["trace_id"] == request_id
    assert audit["metadata"]["request_id"] == request_id
    assert audit["result"]["ok"] is True


def test_uninstall_api_and_cli_use_same_installation_facts(tmp_path: Path) -> None:
    root = tmp_path / "root"
    _auth(root)

    with TestClient(create_app(root=root)) as client:
        api_plan_response = client.get(
            "/api/foundation/uninstall/plan", headers=_headers("uninstall_executor")
        )
        assert api_plan_response.status_code == 200
        api_plan = api_plan_response.json()
        api_info = client.get(
            "/api/foundation/uninstall/info", headers=_headers("uninstall_executor")
        )
        assert api_info.status_code == 200

    cli_plan_result = _cli(root, tmp_path, "uninstall", "plan", "--json")
    cli_plan = _json_stdout(cli_plan_result)
    cli_info_result = _cli(root, tmp_path, "uninstall", "info", "--json")
    cli_info = _json_stdout(cli_info_result)

    assert cli_plan_result.returncode == (10 if cli_plan["counts"]["removable"] else 0)
    assert cli_info_result.returncode == 0
    assert api_plan["installation_id"] == cli_plan["installation_id"]
    assert api_plan["install_root"] == cli_plan["install_root"]
    assert api_info.json()["installation_id"] == cli_info["installation_id"]
    assert str(root) in cli_plan["preserved_paths"]
    assert set(_required_dirs(root)) == set()


def test_lifecycle_api_and_cli_status_are_readonly(tmp_path: Path) -> None:
    root = tmp_path / "root"
    _auth(root)

    cli = _cli(root, tmp_path, "status", "--service", "--json")
    status = _json_stdout(cli)
    assert cli.returncode == 0
    assert status["status"] == "STOPPED"
    assert status["readonly"] is True
    assert set(_required_dirs(root)) == set()

    with TestClient(create_app(root=root)) as client:
        response = client.get("/api/foundation/service/status", headers=_headers("service_manager"))
        assert response.status_code == 200
        assert response.json()["status"] == "STOPPED"
        assert response.json()["readonly"] is True

    assert not (root / "ops" / "service").exists()
    assert set(_required_dirs(root)) == set()


def test_real_lifecycle_api_self_management_is_refused_without_process_loss(
    tmp_path: Path,
) -> None:
    root = tmp_path / "root"
    _auth(root)
    port = _free_port()
    svc = LifecycleService(root)
    pid = 0
    try:
        started = svc.start(port=port, wait=30.0)
        assert started["result"] == OK, started
        pid = int(started["pid"])
        base = f"http://127.0.0.1:{port}/api/foundation/service"

        status_code, status = _http_json(
            "GET", f"{base}/status", principal="service_manager"
        )
        assert status_code == 200
        assert status["status"] == RUNNING
        assert status["pid"] == pid

        start_code, start = _http_json(
            "POST", f"{base}/start", principal="service_manager", payload={"port": port}
        )
        assert start_code == 200
        assert start["result"] == ALREADY_RUNNING
        assert start["pid"] == pid
        assert start["self_process"] is True
        assert is_process_alive(pid)

        stop_code, stop = _http_json(
            "POST", f"{base}/stop", principal="service_manager", payload={}
        )
        assert stop_code == 409
        assert stop["result"] == REFUSED
        assert stop["self_process"] is True
        assert is_process_alive(pid), "API killed the process serving its own request"

        restart_code, restart = _http_json(
            "POST",
            f"{base}/restart",
            principal="service_manager",
            payload={"port": port},
        )
        assert restart_code == 409
        assert restart["result"] == REFUSED
        assert is_process_alive(pid), "API restarted the process serving its own request"

        time.sleep(0.2)
        assert svc.status()["status"] == RUNNING
        audits = _audit_rows(root)
        assert any(
            row.get("action") == "service.manage"
            and row.get("result", {}).get("ok") is False
            for row in audits
        ), "self-management refusals were not audited"
    finally:
        svc.stop(timeout=10.0)
    if pid:
        assert not is_process_alive(pid), "lifecycle test left an orphan API process"


def test_foundation_apps_are_root_isolated(tmp_path: Path) -> None:
    root_a = tmp_path / "root-a"
    root_b = tmp_path / "root-b"
    _auth(root_a)
    _auth(root_b)
    for name in REQUIRED_SUBDIRS:
        (root_a / name).mkdir()

    with TestClient(create_app(root=root_a)) as client_a:
        report_a = client_a.get(
            "/api/foundation/diagnose?category=F1-02", headers=_headers("reader")
        )
        plan_a = client_a.get("/api/foundation/repair/plan", headers=_headers("repair_executor"))
        assert report_a.json()["root"] == str(root_a)
        assert plan_a.json()["root"] == str(root_a)
        assert plan_a.json()["actionable"] is False

    with TestClient(create_app(root=root_b)) as client_b:
        report_b = client_b.get(
            "/api/foundation/diagnose?category=F1-02", headers=_headers("reader")
        )
        plan_b = client_b.get("/api/foundation/repair/plan", headers=_headers("repair_executor"))
        assert report_b.json()["root"] == str(root_b)
        assert plan_b.json()["root"] == str(root_b)
        assert plan_b.json()["actionable"] is True

    assert (root_a / "tasks").is_dir()
    assert not (root_b / "tasks").exists()
