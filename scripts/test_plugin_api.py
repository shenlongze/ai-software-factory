"""T2-C-04C-P: real HTTP tests for the read-only Plugin API.

Every test uses ``tmp_path`` as its data root.  The tests exercise the actual
FastAPI middleware, authorization rules and AuditStore-backed request audit.
"""

from __future__ import annotations

import hashlib
import json
import sys
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT))
sys.path.insert(0, str(REPO_ROOT / "src"))

from ai_factory_os.infrastructure.plugins import kernel as K  # noqa: E402
from apps.api.main import create_app  # noqa: E402

READ_TOKEN = "plugin-read-" + "r" * 48
WRONG_TOKEN = "plugin-wrong-" + "w" * 48
SECRET_TOKEN = "SECRET-CONFIG-TOKEN-9f4e"
SECRET_API_KEY = "SECRET-API-KEY-a812"
SECRET_PATH = "/home/alice/private/plugins/tool-bin"


def _env(
    token: str = READ_TOKEN,
    *,
    principal: str = "plugin-reader",
    permissions: str = "plugin:read",
) -> dict[str, str]:
    return {
        "FACTORY_API_TOKEN": token,
        "FACTORY_API_PRINCIPAL_ID": principal,
        "FACTORY_API_PERMISSIONS": permissions,
    }


def _app(root: Path, **kwargs):
    kwargs.setdefault("environ", _env())
    return create_app(root=root, **kwargs)


def _bearer(token: str = READ_TOKEN) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}"}


def _registry(root: Path) -> Path:
    return root / "ops" / "plugins" / "plugins.json"


def _audit_file(root: Path) -> Path:
    return root / "audit" / "audit_events.json"


def _digest(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _record(
    plugin_id: str,
    *,
    plugin_type: str = "tool",
    status: str = "ENABLED",
    capabilities: list[str] | None = None,
    dependencies: list[str] | None = None,
    permissions: list[str] | None = None,
    configuration: dict | None = None,
    schema: dict | None = None,
    history: list[dict] | None = None,
) -> dict:
    return {
        "plugin_id": plugin_id,
        "name": f"Name {plugin_id}",
        "version": "2.3.4",
        "type": plugin_type,
        "vendor": "Acme",
        "description": f"Description for {plugin_id}",
        "capabilities": capabilities or ["work.execute"],
        "dependencies": dependencies or [],
        "permissions": permissions or ["read_files"],
        "configuration_schema": schema or {},
        "configuration": configuration or {},
        "status": status,
        "health": "OK",
        "history": history or [],
        "created_at": "2026-11-01T10:00:00+00:00",
        "updated_at": "2026-11-02T11:00:00+00:00",
    }


def _write_registry(root: Path, records: list[dict]) -> Path:
    path = _registry(root)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(records, ensure_ascii=False, indent=2), encoding="utf-8")
    return path


def _audit_rows(root: Path) -> list[dict]:
    path = _audit_file(root)
    if not path.is_file():
        return []
    rows = json.loads(path.read_text(encoding="utf-8"))
    assert isinstance(rows, list)
    return rows


def _audit_by_trace(root: Path, trace_id: str) -> dict:
    rows = [row for row in _audit_rows(root) if row.get("trace_id") == trace_id]
    assert len(rows) == 1, rows
    return rows[0]


def _plugin_event_rows(root: Path) -> list[dict]:
    return [
        row for row in _audit_rows(root)
        if str(row.get("event_type") or "").startswith("PLUGIN_")
    ]


def test_missing_and_wrong_tokens_are_rejected_and_audited(tmp_path: Path) -> None:
    root = tmp_path / "root"
    app = _app(root)
    missing_trace = "plugin-auth-missing-0001"
    wrong_trace = "plugin-auth-wrong-0002"

    with TestClient(app) as client:
        missing = client.get("/api/v1/plugins", headers={"X-Request-ID": missing_trace})
        wrong = client.get(
            "/api/v1/plugins",
            headers={**_bearer(WRONG_TOKEN), "X-Request-ID": wrong_trace},
        )

    assert missing.status_code == 401
    assert wrong.status_code == 401
    assert missing.headers["X-Request-ID"] == missing_trace
    assert wrong.headers["X-Request-ID"] == wrong_trace

    for trace, status in ((missing_trace, "missing"), (wrong_trace, "invalid")):
        row = _audit_by_trace(root, trace)
        assert row["action"] == "http.authenticate"
        assert row["decision"] == "deny"
        assert row["metadata"]["authentication_status"] == status

    audit_text = _audit_file(root).read_text(encoding="utf-8")
    assert READ_TOKEN not in audit_text
    assert WRONG_TOKEN not in audit_text


def test_generic_api_read_does_not_grant_plugin_metadata(tmp_path: Path) -> None:
    root = tmp_path / "root"
    _write_registry(root, [_record("custom.one")])
    app = _app(
        root,
        environ=_env(
            "generic-read-" + "g" * 48,
            principal="generic-reader",
            permissions="api:read",
        ),
    )
    trace_id = "plugin-denied-read-0001"

    with TestClient(app) as client:
        response = client.get(
            "/api/v1/plugins",
            headers={**_bearer("generic-read-" + "g" * 48), "X-Request-ID": trace_id},
        )

    assert response.status_code == 403
    assert "plugin:read" in response.json()["detail"]
    row = _audit_by_trace(root, trace_id)
    assert row["action"] == "http.authorize"
    assert row["decision"] == "deny"
    assert row["metadata"]["permission"] == "plugin:read"


def test_list_matches_kernel_authoritative_view_and_type_filter(tmp_path: Path) -> None:
    root = tmp_path / "root"
    _write_registry(
        root,
        [
            _record("custom.tool", plugin_type="tool"),
            _record("custom.mcp", plugin_type="mcp"),
            _record("custom.disabled", plugin_type="tool", status="DISABLED"),
        ],
    )
    expected = {record["plugin_id"]: record for record in K.list_plugins(root)}
    app = _app(root)

    with TestClient(app) as client:
        response = client.get("/api/v1/plugins", headers=_bearer())
        filtered = client.get(
            "/api/v1/plugins?type=tool",
            headers=_bearer(),
        )

    assert response.status_code == 200
    payload = response.json()
    assert payload["count"] == len(expected)
    assert {item["plugin_id"] for item in payload["items"]} == set(expected)
    by_id = {item["plugin_id"]: item for item in payload["items"]}
    for plugin_id, record in expected.items():
        item = by_id[plugin_id]
        assert item["name"] == record["name"]
        assert item["version"] == record["version"]
        assert item["type"] == record["type"]
        assert item["status"] == record["status"]
        assert item["enabled"] is (record["status"] == "ENABLED")

    assert filtered.status_code == 200
    assert {item["type"] for item in filtered.json()["items"]} == {"tool"}


def test_inspect_matches_manifest_and_redacts_sensitive_values(tmp_path: Path) -> None:
    root = tmp_path / "root"
    record = _record(
        "custom.sensitive",
        configuration={
            "token": SECRET_TOKEN,
            "api_key": SECRET_API_KEY,
            "env": {"DB_PASSWORD": "db-password-value"},
            "command": SECRET_PATH,
        },
        schema={
            "endpoint": "str",
            "api_key_env": "PLUGIN_API_KEY",
            "install_path": SECRET_PATH,
            "default_value": SECRET_TOKEN,
            "nested_shape": {"secret_example": SECRET_API_KEY},
        },
        history=[
            {
                "from": "REGISTERED",
                "to": "ENABLED",
                "at": "2026-11-03T00:00:00+00:00",
                "actor": "operator",
                "note": f"binary installed at {SECRET_PATH}",
            }
        ],
    )
    _write_registry(root, [record])
    app = _app(root)

    with TestClient(app) as client:
        response = client.get("/api/v1/plugins/custom.sensitive", headers=_bearer())

    assert response.status_code == 200
    payload = response.json()
    for field in (
        "plugin_id",
        "name",
        "version",
        "type",
        "vendor",
        "description",
        "capabilities",
        "dependencies",
        "permissions",
        "status",
    ):
        assert payload[field] == record[field]
    assert payload["configuration"] == {"configured": True, "key_count": 4}
    assert payload["configuration_schema"]["endpoint"] == "str"
    assert "api_key_env" not in payload["configuration_schema"]
    assert payload["configuration_schema"]["install_path"] == "[path omitted]"
    assert payload["configuration_schema"]["default_value"] == "[schema value omitted]"
    assert payload["configuration_schema"]["nested_shape"] == "[structured]"
    assert payload["history"][0]["note"] == "binary installed at [path omitted]"

    body = response.text
    audit_text = _audit_file(root).read_text(encoding="utf-8")
    for secret in (SECRET_TOKEN, SECRET_API_KEY, "db-password-value", SECRET_PATH):
        assert secret not in body
        assert secret not in audit_text


def test_missing_plugin_returns_404_for_detail_status_and_health(tmp_path: Path) -> None:
    root = tmp_path / "root"
    app = _app(root)

    with TestClient(app) as client:
        detail = client.get("/api/v1/plugins/ghost.plugin", headers=_bearer())
        status = client.get("/api/v1/plugins/ghost.plugin/status", headers=_bearer())
        health = client.get("/api/v1/plugins/ghost.plugin/health", headers=_bearer())

    for response in (detail, status, health):
        assert response.status_code == 404
        assert response.json()["detail"] == "plugin_not_found"
        assert str(root) not in response.text


def test_disabled_plugin_is_not_reported_as_running(tmp_path: Path) -> None:
    root = tmp_path / "root"
    _write_registry(root, [_record("custom.disabled", status="DISABLED")])
    app = _app(root)

    with TestClient(app) as client:
        status = client.get("/api/v1/plugins/custom.disabled/status", headers=_bearer())
        health = client.get("/api/v1/plugins/custom.disabled/health", headers=_bearer())

    assert status.status_code == 200
    status_payload = status.json()
    assert status_payload["status"] == "DISABLED"
    assert status_payload["enabled"] is False
    assert status_payload["disabled"] is True
    assert status_payload["runtime"] == {
        "state": "UNKNOWN",
        "probed": False,
        "reason": "status is a registry read; use the health endpoint",
    }

    assert health.status_code == 200
    health_payload = health.json()
    assert health_payload["status"] == "DISABLED"
    assert health_payload["enabled"] is False
    assert health_payload["process_started"] is False
    assert "running" not in health_payload


def test_health_and_resolve_never_start_or_execute_plugin(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    root = tmp_path / "root"
    registry = _write_registry(
        root,
        [
            _record(
                "custom.mcp",
                plugin_type="mcp",
                status="ENABLED",
                capabilities=["mcp.filesystem"],
                configuration={"command": "node", "args": ["server.js"]},
            ),
            _record(
                "custom.disabled",
                status="DISABLED",
                capabilities=["mcp.filesystem"],
            ),
        ],
    )
    before = _digest(registry)
    app = _app(root)

    def boom(*args, **kwargs):  # noqa: ANN001, ANN002
        raise AssertionError("read-only Plugin API must not call a mutating Kernel function")

    for name in (
        "bootstrap",
        "scan_manifests",
        "register_plugin",
        "unregister_plugin",
        "plugin_status",
        "execute_plugin",
        "register_executor",
        "_save",
    ):
        monkeypatch.setattr(K, name, boom)

    with TestClient(app) as client:
        health = client.get("/api/v1/plugins/custom.mcp/health", headers=_bearer())
        resolved = client.post(
            "/api/v1/plugins/resolve",
            headers=_bearer(),
            json={"capability": "mcp.filesystem"},
        )

    assert health.status_code == 200
    assert health.json()["plugin_id"] == "custom.mcp"
    assert health.json()["process_started"] is False
    assert resolved.status_code == 200
    assert resolved.json()["resolved"] is True
    assert resolved.json()["plugin_id"] == "custom.mcp"
    assert resolved.json()["executed"] is False
    assert _digest(registry) == before
    assert _plugin_event_rows(root) == []


def test_resolve_is_deterministic_and_skips_disabled_plugins(tmp_path: Path) -> None:
    root = tmp_path / "root"
    registry = _write_registry(
        root,
        [
            _record("custom.disabled", status="DISABLED", capabilities=["solo.cap"]),
        ],
    )
    before = _digest(registry)
    app = _app(root)

    with TestClient(app) as client:
        first = client.post(
            "/api/v1/plugins/resolve",
            headers=_bearer(),
            json={"capability": "solo.cap"},
        )
        second = client.post(
            "/api/v1/plugins/resolve",
            headers=_bearer(),
            json={"capability": "solo.cap"},
        )

    assert first.status_code == 200
    assert first.json()["resolved"] is False
    assert first.json() == second.json()
    assert _digest(registry) == before


def test_resolve_rejects_blank_capability(tmp_path: Path) -> None:
    root = tmp_path / "root"
    app = _app(root)
    trace_id = "plugin-resolve-invalid-0001"

    with TestClient(app) as client:
        missing = client.post("/api/v1/plugins/resolve", headers=_bearer(), json={})
        blank = client.post(
            "/api/v1/plugins/resolve",
            headers={**_bearer(), "X-Request-ID": trace_id},
            json={"capability": "   "},
        )

    assert missing.status_code == 422
    assert blank.status_code == 422
    row = _audit_by_trace(root, trace_id)
    assert row["action"] == "plugin.resolve"
    assert row["decision"] == "allow"
    assert row["status"] == "failed"
    assert row["metadata"]["http_status"] == 422


def test_empty_root_queries_create_no_plugin_state(tmp_path: Path) -> None:
    root = tmp_path / "root"
    app = _app(root)

    with TestClient(app) as client:
        listed = client.get("/api/v1/plugins", headers=_bearer())
        health = client.get("/api/v1/plugins/provider.deepseek/health", headers=_bearer())
        resolved = client.post(
            "/api/v1/plugins/resolve",
            headers=_bearer(),
            json={"capability": "llm.complete"},
        )

    assert listed.status_code == 200
    assert health.status_code == 200
    assert resolved.status_code == 200
    assert not (root / "ops").exists()
    assert _plugin_event_rows(root) == []


def test_each_plugin_request_has_traceable_audit(tmp_path: Path) -> None:
    root = tmp_path / "root"
    _write_registry(
        root,
        [_record("custom.audit", capabilities=["audit.cap"])],
    )
    app = _app(root)
    requests = [
        ("plugin.list", "GET", "/api/v1/plugins", None, "plugin-list-0001"),
        ("plugin.inspect", "GET", "/api/v1/plugins/custom.audit", None, "plugin-inspect-0002"),
        ("plugin.status.read", "GET", "/api/v1/plugins/custom.audit/status", None, "plugin-status-0003"),
        ("plugin.health", "GET", "/api/v1/plugins/custom.audit/health", None, "plugin-health-0004"),
        ("plugin.resolve", "POST", "/api/v1/plugins/resolve", {"capability": "audit.cap"}, "plugin-resolve-0005"),
    ]

    with TestClient(app) as client:
        for _, method, path, body, trace_id in requests:
            response = client.request(
                method,
                path,
                headers={**_bearer(), "X-Request-ID": trace_id},
                json=body,
            )
            assert response.status_code == 200, response.text

    for action, method, path, _, trace_id in requests:
        row = _audit_by_trace(root, trace_id)
        assert row["actor_id"] == "plugin-reader"
        assert row["actor_type"] == "user"
        assert row["action"] == action
        assert row["decision"] == "allow"
        assert row["status"] == "success"
        assert row["metadata"]["request_id"] == trace_id
        assert row["metadata"]["http_method"] == method
        assert row["metadata"]["resource"] == path
        assert row["metadata"]["permission"] == "plugin:read"
        assert row["metadata"]["high_risk"] is False


def test_audit_failure_is_not_reported_as_success(tmp_path: Path) -> None:
    root = tmp_path / "root"
    _write_registry(root, [_record("custom.audit")])
    root.mkdir(exist_ok=True)
    (root / "audit").write_text("blocked", encoding="utf-8")
    app = _app(root)

    with TestClient(app) as client:
        response = client.get("/api/v1/plugins", headers=_bearer())

    assert response.status_code == 500
    assert response.json()["detail"] == "request audit unavailable"


def test_plugin_roots_are_isolated(tmp_path: Path) -> None:
    root_a = tmp_path / "root-a"
    root_b = tmp_path / "root-b"
    _write_registry(root_a, [_record("only.in.a")])
    _write_registry(root_b, [_record("only.in.b")])

    with TestClient(_app(root_a)) as client:
        list_a = client.get("/api/v1/plugins", headers=_bearer())
        detail_b_in_a = client.get("/api/v1/plugins/only.in.b", headers=_bearer())

    with TestClient(_app(root_b)) as client:
        list_b = client.get("/api/v1/plugins", headers=_bearer())
        detail_a_in_b = client.get("/api/v1/plugins/only.in.a", headers=_bearer())

    ids_a = {item["plugin_id"] for item in list_a.json()["items"]}
    ids_b = {item["plugin_id"] for item in list_b.json()["items"]}
    assert "only.in.a" in ids_a and "only.in.a" not in ids_b
    assert "only.in.b" in ids_b and "only.in.b" not in ids_a
    assert detail_b_in_a.status_code == 404
    assert detail_a_in_b.status_code == 404


def test_openapi_advertises_plugin_routes_and_bearer_security(tmp_path: Path) -> None:
    app = _app(tmp_path / "root")

    with TestClient(app) as client:
        response = client.get("/openapi.json")

    assert response.status_code == 200
    schema = response.json()
    assert schema["components"]["securitySchemes"]["FactoryBearer"] == {
        "type": "http",
        "scheme": "bearer",
    }
    plugin_paths = {
        "/api/v1/plugins": "get",
        "/api/v1/plugins/resolve": "post",
        "/api/v1/plugins/{plugin_id}": "get",
        "/api/v1/plugins/{plugin_id}/status": "get",
        "/api/v1/plugins/{plugin_id}/health": "get",
    }
    for path, method in plugin_paths.items():
        assert schema["paths"][path][method]["security"] == [{"FactoryBearer": []}]
    assert "security" not in schema["paths"]["/api/health"]["get"]


def test_corrupt_registry_fails_closed_without_leaking_path(tmp_path: Path) -> None:
    root = tmp_path / "root"
    registry = _registry(root)
    registry.parent.mkdir(parents=True, exist_ok=True)
    registry.write_text("not-json", encoding="utf-8")
    app = _app(root)
    trace_id = "plugin-corrupt-registry-0001"

    with TestClient(app) as client:
        response = client.get(
            "/api/v1/plugins",
            headers={**_bearer(), "X-Request-ID": trace_id},
        )

    assert response.status_code == 500
    assert response.json()["detail"] == "plugin_registry_unavailable"
    assert str(root) not in response.text
    row = _audit_by_trace(root, trace_id)
    assert row["decision"] == "allow"
    assert row["status"] == "failed"
    assert row["metadata"]["http_status"] == 500


def test_existing_cli_plugin_list_still_works(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    from apps.cli.main import main as cli_main

    root = tmp_path / "cli-root"
    _write_registry(root, [_record("custom.cli")])

    code = cli_main(["--root", str(root), "--json", "plugin", "list"])

    assert code == 0
    captured = capsys.readouterr()
    assert "custom.cli" in captured.out


def test_main_app_assembles_hermes_mcp_read_router(tmp_path: Path) -> None:
    """Main entry owns router assembly; Hermes owns the MCP router contract."""

    app = _app(tmp_path / "root")
    routes = {
        (route.path, method)
        for route in app.routes
        for method in getattr(route, "methods", set())
    }
    expected_mcp_routes = {
        ("/api/v1/mcp/servers", "GET"),
        ("/api/v1/mcp/servers/{server_id}", "GET"),
        ("/api/v1/mcp/servers/{server_id}/status", "GET"),
        ("/api/v1/mcp/servers/{server_id}/tools", "GET"),
    }
    assert expected_mcp_routes <= routes

    with TestClient(app) as client:
        no_auth = client.get("/api/v1/mcp/servers")
        plugin_only = client.get("/api/v1/mcp/servers", headers=_bearer())
        schema = client.get("/openapi.json").json()
    for path in {path for path, _ in expected_mcp_routes}:
        assert schema["paths"][path]["get"]["security"] == [{"FactoryBearer": []}]
    assert no_auth.status_code == 401
    assert plugin_only.status_code == 403

    mcp_token = "mcp-read-" + "m" * 48
    mcp_app = _app(
        tmp_path / "root",
        environ=_env(mcp_token, principal="mcp-reader", permissions="api:read"),
    )
    with TestClient(mcp_app) as client:
        allowed = client.get("/api/v1/mcp/servers", headers=_bearer(mcp_token))
    assert allowed.status_code == 200
