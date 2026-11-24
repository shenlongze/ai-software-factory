"""T2-C-04D-P: real HTTP tests for controlled Plugin write APIs.

All roots are pytest temporary directories.  The tests exercise FastAPI
middleware, authorization, Kernel writes, request audit and registry state.
"""

from __future__ import annotations

import hashlib
import json
import os
import sys
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT))
sys.path.insert(0, str(REPO_ROOT / "src"))

from ai_factory_os.infrastructure.plugins import kernel as K  # noqa: E402
from apps.api.main import create_app  # noqa: E402

MANAGE_TOKEN = "plugin-manage-" + "m" * 48
READ_TOKEN = "plugin-read-" + "r" * 48
API_READ_TOKEN = "api-read-" + "a" * 48
ADMIN_TOKEN = "plugin-admin-" + "d" * 48
MCP_MANAGE_TOKEN = "mcp-manage-" + "c" * 48
OTHER_TOKEN = "other-scope-" + "o" * 48
WRONG_TOKEN = "plugin-wrong-" + "w" * 48


def _env(
    token: str = MANAGE_TOKEN,
    *,
    principal: str = "plugin-manager",
    permissions: str = "plugin:manage",
) -> dict[str, str]:
    return {
        "FACTORY_API_TOKEN": token,
        "FACTORY_API_PRINCIPAL_ID": principal,
        "FACTORY_API_PERMISSIONS": permissions,
    }


def _app(root: Path, **kwargs):
    kwargs.setdefault("environ", _env())
    return create_app(root=root, **kwargs)


def _bearer(token: str = MANAGE_TOKEN) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}"}


def _manifest(plugin_id: str, **overrides) -> dict:
    data = {
        "plugin_id": plugin_id,
        "name": f"Name {plugin_id}",
        "version": "1.2.3",
        "type": "tool",
        "vendor": "Acme",
        "description": f"Description for {plugin_id}",
        "capabilities": ["demo.run"],
        "dependencies": [],
        "permissions": ["read_files"],
        "configuration_schema": {"endpoint": "str"},
    }
    data.update(overrides)
    return data


def _manifest_dir(root: Path) -> Path:
    path = root / "ops" / "plugins" / "manifests"
    path.mkdir(parents=True, exist_ok=True)
    return path


def _write_manifest(root: Path, filename: str, payload: dict) -> Path:
    path = _manifest_dir(root) / filename
    path.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    return path


def _write_raw_manifest(root: Path, filename: str, text: str) -> Path:
    path = _manifest_dir(root) / filename
    path.write_text(text, encoding="utf-8")
    return path


def _registry(root: Path) -> Path:
    return root / "ops" / "plugins" / "plugins.json"


def _digest(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _audit_file(root: Path) -> Path:
    return root / "audit" / "audit_events.json"


def _audit_rows(root: Path) -> list[dict]:
    path = _audit_file(root)
    if not path.is_file():
        return []
    rows = json.loads(path.read_text(encoding="utf-8"))
    assert isinstance(rows, list)
    return rows


def _audit_by_trace(root: Path, trace_id: str, *, action: str | None = None) -> dict:
    """按 trace_id 取审计行。

    ★ RC-03: 同一 HTTP 请求现在会产生**两条**共享 trace_id 的事件：
      · HTTP 层 `plugin.register`（含 permission / high_risk 等）
      · 治理层 `PLUGIN_REGISTERED`（Kernel 审计，含 actor / audit_context）
    这是**期望行为** —— 二者按 trace 可关联。定位具体一行时传 action。
    """
    rows = [row for row in _audit_rows(root) if row.get("trace_id") == trace_id]
    if action is not None:
        rows = [r for r in rows if r.get("action") == action]
    assert len(rows) == 1, rows
    return rows[0]


def _register(client: TestClient, manifest_name: str = "demo.json",
              *, token: str = MANAGE_TOKEN, trace_id: str = "") -> object:
    headers = _bearer(token)
    if trace_id:
        headers["X-Request-ID"] = trace_id
    return client.post(
        "/api/v1/plugins",
        headers=headers,
        json={"manifest_path": manifest_name},
    )


def _direct_record(plugin_id: str, *, plugin_type: str = "tool",
                   status: str = "REGISTERED") -> dict:
    return {
        "plugin_id": plugin_id,
        "name": plugin_id,
        "version": "1.0.0",
        "type": plugin_type,
        "vendor": "",
        "description": "",
        "capabilities": [],
        "dependencies": [],
        "permissions": [],
        "configuration_schema": {},
        "configuration": {},
        "status": status,
        "health": "OK",
        "history": [],
        "created_at": "2026-11-22T00:00:00+00:00",
        "updated_at": "2026-11-22T00:00:00+00:00",
    }


def _write_registry(root: Path, records: list[dict]) -> Path:
    path = _registry(root)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(records, ensure_ascii=False, indent=2), encoding="utf-8")
    return path


# ------------------------------------------------------------------ authentication


def test_write_requires_authentication_and_is_audited(tmp_path: Path) -> None:
    root = tmp_path / "root"
    _write_manifest(root, "demo.json", _manifest("demo.plugin"))
    app = _app(root)
    missing_trace = "plugin-write-missing-0001"
    wrong_trace = "plugin-write-wrong-0002"

    with TestClient(app) as client:
        missing = client.post(
            "/api/v1/plugins",
            headers={"X-Request-ID": missing_trace},
            json={"manifest_path": "demo.json"},
        )
        wrong = client.post(
            "/api/v1/plugins",
            headers={**_bearer(WRONG_TOKEN), "X-Request-ID": wrong_trace},
            json={"manifest_path": "demo.json"},
        )

    assert missing.status_code == 401
    assert wrong.status_code == 401
    assert _audit_by_trace(root, missing_trace)["action"] == "http.authenticate"
    assert _audit_by_trace(root, wrong_trace)["decision"] == "deny"


@pytest.mark.parametrize("suffix", ["", "/enable", "/disable"])
@pytest.mark.parametrize(
    "headers",
    [{}, {"Authorization": f"Bearer {WRONG_TOKEN}"}],
    ids=["missing", "wrong"],
)
def test_all_write_routes_reject_missing_or_wrong_token(
    tmp_path: Path, suffix: str, headers: dict[str, str]
) -> None:
    root = tmp_path / "root"
    app = _app(root)
    path = "/api/v1/plugins" + ("" if not suffix else f"/demo.plugin{suffix}")

    with TestClient(app) as client:
        response = client.post(path, headers=headers)

    assert response.status_code == 401


@pytest.mark.parametrize(
    ("token", "permissions"),
    [
        (API_READ_TOKEN, "api:read"),
        (READ_TOKEN, "plugin:read"),
        (ADMIN_TOKEN, "plugin:admin"),
        (MCP_MANAGE_TOKEN, "mcp:manage"),
        (OTHER_TOKEN, "other:scope"),
    ],
)
def test_write_scopes_do_not_grant_plugin_manage(
    tmp_path: Path, token: str, permissions: str
) -> None:
    root = tmp_path / ("root-" + permissions.replace(":", "-"))
    _write_manifest(root, "demo.json", _manifest("demo.plugin"))
    app = _app(
        root,
        environ=_env(token, principal="non-manager", permissions=permissions),
    )
    trace_id = "plugin-write-denied-" + permissions.replace(":", "-")

    with TestClient(app) as client:
        response = client.post(
            "/api/v1/plugins",
            headers={**_bearer(token), "X-Request-ID": trace_id},
            json={"manifest_path": "demo.json"},
        )

    assert response.status_code == 403
    assert "plugin:manage" in response.json()["detail"]
    row = _audit_by_trace(root, trace_id, action="http.authorize")
    assert row["action"] == "http.authorize"
    assert row["metadata"]["permission"] == "plugin:manage"


def test_enable_authorization_denial_audits_plugin_id(tmp_path: Path) -> None:
    root = tmp_path / "root"
    _write_registry(root, [_direct_record("demo.plugin")])
    app = _app(
        root,
        environ=_env(READ_TOKEN, principal="reader", permissions="plugin:read"),
    )
    trace_id = "plugin-enable-denied-0001"

    with TestClient(app) as client:
        response = client.post(
            "/api/v1/plugins/demo.plugin/enable",
            headers={**_bearer(READ_TOKEN), "X-Request-ID": trace_id},
        )

    assert response.status_code == 403
    row = _audit_by_trace(root, trace_id, action="http.authorize")
    assert row["metadata"]["plugin_id"] == "demo.plugin"
    assert row["metadata"]["permission"] == "plugin:manage"


@pytest.mark.parametrize("suffix", ["enable", "disable"])
def test_lifecycle_write_denied_for_plugin_read(
    tmp_path: Path, suffix: str
) -> None:
    root = tmp_path / "root"
    _write_registry(root, [_direct_record("demo.plugin", status="ENABLED")])
    app = _app(
        root,
        environ=_env(READ_TOKEN, principal="reader", permissions="plugin:read"),
    )
    trace_id = f"plugin-{suffix}-read-denied-0001"

    with TestClient(app) as client:
        response = client.post(
            f"/api/v1/plugins/demo.plugin/{suffix}",
            headers={**_bearer(READ_TOKEN), "X-Request-ID": trace_id},
        )

    assert response.status_code == 403
    # 403 拒绝发生在 HTTP 授权层，action 为 plugin.<suffix>
    # 403 在 HTTP 授权层被拦，事件为 http.authorize（未到达 plugin.enable）
    row = _audit_by_trace(root, trace_id, action="http.authorize")
    assert row["metadata"]["permission"] == "plugin:manage"
    assert row["metadata"]["plugin_id"] == "demo.plugin"


def test_plugin_manage_does_not_grant_mcp_manage(tmp_path: Path) -> None:
    root = tmp_path / "root"
    app = _app(root)

    with TestClient(app) as client:
        response = client.post(
            "/api/v1/mcp/servers/demo/start",
            headers=_bearer(MANAGE_TOKEN),
        )

    assert response.status_code == 403
    assert "mcp:manage" in response.json()["detail"]


# ------------------------------------------------------------------ registration


def test_register_valid_manifest_and_audit(tmp_path: Path) -> None:
    root = tmp_path / "root"
    manifest = _manifest("demo.plugin")
    _write_manifest(root, "demo.json", manifest)
    app = _app(root)
    trace_id = "plugin-register-valid-0001"
    executed: list[str] = []

    def boom(*args, **kwargs):  # noqa: ANN001, ANN002
        executed.append("called")
        raise AssertionError("registration must not execute a plugin")

    import apps.api.plugins as plugin_api

    original_execute = plugin_api.K.execute_plugin
    plugin_api.K.execute_plugin = boom
    try:
        with TestClient(app) as client:
            response = _register(client, trace_id=trace_id)
    finally:
        plugin_api.K.execute_plugin = original_execute

    assert response.status_code == 201
    payload = response.json()
    assert payload["created"] is True
    assert payload["idempotent"] is False
    assert payload["plugin"]["status"] == "REGISTERED"

    saved = K.get_plugin(root, "demo.plugin")
    assert saved is not None
    for field in ("name", "version", "type", "vendor", "description",
                  "capabilities", "dependencies", "permissions"):
        assert saved[field] == manifest[field]
    assert saved["configuration"] == {}
    assert not executed

    row = _audit_by_trace(root, trace_id, action="plugin.register")
    assert row["decision"] == "allow"
    assert row["status"] == "success"
    assert row["metadata"]["plugin_id"] == "demo.plugin"
    assert row["metadata"]["created"] is True
    assert row["metadata"]["idempotent"] is False
    assert row["metadata"]["permission"] == "plugin:manage"
    assert row["metadata"]["high_risk"] is True


def test_duplicate_same_manifest_is_idempotent(tmp_path: Path) -> None:
    root = tmp_path / "root"
    _write_manifest(root, "demo.json", _manifest("demo.plugin"))
    app = _app(root)

    with TestClient(app) as client:
        first = _register(client)
        registry = _registry(root)
        digest_before = _digest(registry)
        history_before = len(K.get_plugin(root, "demo.plugin")["history"])
        second = _register(client, trace_id="plugin-register-idempotent-0001")

    assert first.status_code == 201
    assert second.status_code == 200
    assert second.json()["created"] is False
    assert second.json()["idempotent"] is True
    assert _digest(registry) == digest_before
    assert len(K.get_plugin(root, "demo.plugin")["history"]) == history_before
    row = _audit_by_trace(root, "plugin-register-idempotent-0001")
    assert row["metadata"]["created"] is False
    assert row["metadata"]["idempotent"] is True


def test_duplicate_conflicting_manifest_is_rejected(tmp_path: Path) -> None:
    root = tmp_path / "root"
    _write_manifest(root, "one.json", _manifest("demo.plugin", name="One"))
    _write_manifest(root, "two.json", _manifest("demo.plugin", name="Two"))
    app = _app(root)
    trace_id = "plugin-register-conflict-0001"

    with TestClient(app) as client:
        first = _register(client, "one.json")
        registry = _registry(root)
        digest_before = _digest(registry)
        second = _register(client, "two.json", trace_id=trace_id)

    assert first.status_code == 201
    assert second.status_code == 409
    assert second.json()["detail"] == "plugin_already_exists"
    assert _digest(registry) == digest_before
    assert K.get_plugin(root, "demo.plugin")["name"] == "One"
    row = _audit_by_trace(root, trace_id, action="plugin.register")
    assert row["status"] == "failed"
    assert row["decision_reason"] == "plugin_already_exists"
    assert row["metadata"]["plugin_id"] == "demo.plugin"


def test_missing_manifest_is_not_registered(tmp_path: Path) -> None:
    root = tmp_path / "root"
    app = _app(root)

    with TestClient(app) as client:
        response = _register(client, "missing.json")

    assert response.status_code == 404
    assert response.json()["detail"] == "manifest_not_found"
    assert not _registry(root).exists()


def test_invalid_manifest_forms_are_rejected(tmp_path: Path) -> None:
    root = tmp_path / "root"
    _write_raw_manifest(root, "syntax.json", "{not-json")
    _write_manifest(root, "shape.json", {"plugin_id": "demo.plugin"})
    _write_manifest(root, "unknown-type.json", _manifest("demo.plugin", type="not-real"))
    _write_manifest(root, "unknown-field.json", _manifest("demo.plugin", command="x"))
    app = _app(root)

    with TestClient(app) as client:
        syntax = _register(client, "syntax.json")
        shape = _register(client, "shape.json")
        unknown_type = _register(client, "unknown-type.json")
        unknown_field = _register(client, "unknown-field.json")

    assert (syntax.status_code, syntax.json()["detail"]) == (422, "manifest_invalid_json")
    assert (shape.status_code, shape.json()["detail"]) == (422, "manifest_type_invalid")
    assert (unknown_type.status_code, unknown_type.json()["detail"]) == (
        422, "manifest_type_invalid"
    )
    assert (unknown_field.status_code, unknown_field.json()["detail"]) == (
        422, "manifest_field_not_allowed"
    )
    assert not _registry(root).exists()


def test_unsafe_manifest_paths_are_rejected(tmp_path: Path) -> None:
    root = tmp_path / "root"
    outside = tmp_path / "outside.json"
    outside.write_text(json.dumps(_manifest("outside.plugin")), encoding="utf-8")
    app = _app(root)
    paths = ["../plugins.json", str(outside), "sub/../../outside.json", "C:\\temp\\x.json"]

    with TestClient(app) as client:
        responses = [_register(client, path) for path in paths]

    for response in responses:
        assert response.status_code == 422
        assert response.json()["detail"] == "manifest_path_invalid"
        assert str(outside) not in response.text


def test_symlink_escape_is_rejected(tmp_path: Path) -> None:
    root = tmp_path / "root"
    outside = tmp_path / "outside.json"
    outside.write_text(json.dumps(_manifest("outside.plugin")), encoding="utf-8")
    manifest_dir = _manifest_dir(root)
    (manifest_dir / "link.json").symlink_to(outside)
    app = _app(root)

    with TestClient(app) as client:
        response = _register(client, "link.json")

    assert response.status_code == 422
    assert response.json()["detail"] == "manifest_symlink_rejected"
    assert str(outside) not in response.text


def test_configuration_and_secret_injection_is_rejected(tmp_path: Path) -> None:
    root = tmp_path / "root"
    secret = "SECRET-CONFIG-TOKEN-1234"
    path_value = "/home/private/plugin-binary"
    _write_manifest(
        root,
        "unsafe.json",
        _manifest(
            "unsafe.plugin",
            configuration={
                "command": path_value,
                "token": secret,
                "env": {"DB_PASSWORD": secret},
            },
        ),
    )
    app = _app(root)
    trace_id = "plugin-register-unsafe-0001"

    with TestClient(app) as client:
        response = _register(client, "unsafe.json", trace_id=trace_id)

    assert response.status_code == 422
    assert response.json()["detail"] == "manifest_configuration_not_allowed"
    assert secret not in response.text
    assert path_value not in response.text
    assert K.get_plugin(root, "unsafe.plugin") is None
    audit_text = _audit_file(root).read_text(encoding="utf-8")
    assert secret not in audit_text
    assert path_value not in audit_text
    row = _audit_by_trace(root, trace_id, action="plugin.register")
    assert row["decision_reason"] == "manifest_configuration_not_allowed"
    assert row["metadata"]["plugin_id"] == "unsafe.plugin"


def test_self_elevate_permission_is_rejected(tmp_path: Path) -> None:
    root = tmp_path / "root"
    _write_manifest(
        root,
        "unsafe.json",
        _manifest("unsafe.plugin", permissions=["self_elevate"]),
    )
    app = _app(root)

    with TestClient(app) as client:
        response = _register(client, "unsafe.json")

    assert response.status_code == 422
    assert response.json()["detail"] == "manifest_self_elevate_rejected"
    assert K.get_plugin(root, "unsafe.plugin") is None


def test_oversized_manifest_is_rejected(tmp_path: Path) -> None:
    root = tmp_path / "root"
    raw = json.dumps(_manifest("huge.plugin")) + (" " * (1024 * 1024 + 1))
    _write_raw_manifest(root, "huge.json", raw)
    app = _app(root)

    with TestClient(app) as client:
        response = _register(client, "huge.json")

    assert response.status_code == 422
    assert response.json()["detail"] == "manifest_too_large"


def test_registration_verification_failure_rolls_back(tmp_path: Path) -> None:
    root = tmp_path / "root"
    _write_manifest(root, "demo.json", _manifest("demo.plugin"))
    app = _app(root)
    real_get = K.get_plugin
    calls = 0

    def flaky_get(root_arg: Path, plugin_id: str):  # noqa: ANN001
        nonlocal calls
        calls += 1
        if calls == 1:
            return None
        record = real_get(root_arg, plugin_id)
        if record is not None:
            record = dict(record)
            record["name"] = "tampered"
        return record

    import apps.api.plugins as plugin_api

    original = plugin_api.K.get_plugin
    plugin_api.K.get_plugin = flaky_get
    try:
        with TestClient(app) as client:
            response = _register(client)
    finally:
        plugin_api.K.get_plugin = original

    assert response.status_code == 500
    assert response.json()["detail"] == "plugin_registration_verification_failed"
    assert K.get_plugin(root, "demo.plugin") is None


def test_registration_rolls_back_when_verification_cannot_read(tmp_path: Path) -> None:
    root = tmp_path / "root"
    _write_manifest(root, "demo.json", _manifest("demo.plugin"))
    app = _app(root)

    def unreadable(*args, **kwargs):  # noqa: ANN001, ANN002
        return None

    import apps.api.plugins as plugin_api

    original_get = plugin_api.K.get_plugin
    plugin_api.K.get_plugin = unreadable
    try:
        with TestClient(app) as client:
            response = _register(client)
    finally:
        plugin_api.K.get_plugin = original_get

    assert response.status_code == 500
    assert response.json()["detail"] == "plugin_registration_verification_failed"
    assert K.get_plugin(root, "demo.plugin") is None


# ------------------------------------------------------------------ lifecycle


def test_enable_disable_transitions_and_real_status(tmp_path: Path) -> None:
    root = tmp_path / "root"
    _write_manifest(root, "demo.json", _manifest("demo.plugin"))
    app = _app(root)
    enable_trace = "plugin-enable-valid-0001"
    disable_trace = "plugin-disable-valid-0002"

    with TestClient(app) as client:
        assert _register(client).status_code == 201
        enabled = client.post(
            "/api/v1/plugins/demo.plugin/enable",
            headers={**_bearer(), "X-Request-ID": enable_trace},
        )
        assert K.get_plugin(root, "demo.plugin")["status"] == "ENABLED"
        disabled = client.post(
            "/api/v1/plugins/demo.plugin/disable",
            headers={**_bearer(), "X-Request-ID": disable_trace},
        )

    assert enabled.status_code == 200
    assert enabled.json()["changed"] is True
    assert enabled.json()["status"] == "ENABLED"
    assert disabled.status_code == 200
    assert disabled.json()["changed"] is True
    assert disabled.json()["status"] == "DISABLED"
    saved = K.get_plugin(root, "demo.plugin")
    assert saved is not None and saved["status"] == "DISABLED"

    enable_row = _audit_by_trace(root, enable_trace, action="plugin.enable")
    assert enable_row["action"] == "plugin.enable"
    assert enable_row["metadata"]["plugin_id"] == "demo.plugin"
    assert enable_row["metadata"]["changed"] is True
    assert enable_row["metadata"]["permission"] == "plugin:manage"
    disable_row = _audit_by_trace(root, disable_trace, action="plugin.disable")
    assert disable_row["action"] == "plugin.disable"
    assert disable_row["metadata"]["changed"] is True


def test_repeated_enable_and_disable_are_idempotent(tmp_path: Path) -> None:
    root = tmp_path / "root"
    _write_manifest(root, "demo.json", _manifest("demo.plugin"))
    app = _app(root)

    with TestClient(app) as client:
        assert _register(client).status_code == 201
        assert client.post(
            "/api/v1/plugins/demo.plugin/enable", headers=_bearer()
        ).status_code == 200
        registry = _registry(root)
        enabled_digest = _digest(registry)
        enabled_history = len(K.get_plugin(root, "demo.plugin")["history"])
        repeated_enable = client.post(
            "/api/v1/plugins/demo.plugin/enable", headers=_bearer()
        )
        assert _digest(registry) == enabled_digest
        assert len(K.get_plugin(root, "demo.plugin")["history"]) == enabled_history

        assert client.post(
            "/api/v1/plugins/demo.plugin/disable", headers=_bearer()
        ).status_code == 200
        disabled_digest = _digest(registry)
        disabled_history = len(K.get_plugin(root, "demo.plugin")["history"])
        repeated_disable = client.post(
            "/api/v1/plugins/demo.plugin/disable", headers=_bearer()
        )

    assert repeated_enable.status_code == 200
    assert repeated_enable.json()["changed"] is False
    assert repeated_enable.json()["idempotent"] is True
    assert repeated_disable.status_code == 200
    assert repeated_disable.json()["changed"] is False
    assert repeated_disable.json()["idempotent"] is True
    assert _digest(registry) == disabled_digest
    assert len(K.get_plugin(root, "demo.plugin")["history"]) == disabled_history


def test_enable_missing_plugin_returns_404(tmp_path: Path) -> None:
    root = tmp_path / "root"
    app = _app(root)

    with TestClient(app) as client:
        response = client.post(
            "/api/v1/plugins/ghost.plugin/enable", headers=_bearer()
        )

    assert response.status_code == 404
    assert response.json()["detail"] == "plugin_not_found"


def test_enable_checks_dependencies(tmp_path: Path) -> None:
    root = tmp_path / "root"
    _write_manifest(root, "needs.json", _manifest("needs.plugin", dependencies=["dep.plugin"]))
    _write_manifest(root, "dep.json", _manifest("dep.plugin"))
    app = _app(root)
    trace_id = "plugin-enable-dependency-0001"

    with TestClient(app) as client:
        assert _register(client, "needs.json").status_code == 201
        assert _register(client, "dep.json").status_code == 201
        missing_or_disabled = client.post(
            "/api/v1/plugins/needs.plugin/enable",
            headers={**_bearer(), "X-Request-ID": trace_id},
        )
        assert K.get_plugin(root, "needs.plugin")["status"] == "REGISTERED"
        assert client.post(
            "/api/v1/plugins/dep.plugin/enable", headers=_bearer()
        ).status_code == 200
        enabled = client.post(
            "/api/v1/plugins/needs.plugin/enable", headers=_bearer()
        )

    assert missing_or_disabled.status_code == 409
    assert missing_or_disabled.json()["detail"]["code"] == "plugin_dependencies_not_ready"
    assert missing_or_disabled.json()["detail"]["not_enabled"] == ["dep.plugin"]
    assert enabled.status_code == 200
    assert K.get_plugin(root, "needs.plugin")["status"] == "ENABLED"
    row = _audit_by_trace(root, trace_id, action="plugin.enable")
    assert row["decision_reason"] == "plugin_dependencies_not_ready"
    assert row["metadata"]["plugin_id"] == "needs.plugin"


def test_enable_rejects_incompatible_existing_type(tmp_path: Path) -> None:
    root = tmp_path / "root"
    _write_registry(root, [_direct_record("demo.plugin", plugin_type="not-real")])
    app = _app(root)

    with TestClient(app) as client:
        response = client.post(
            "/api/v1/plugins/demo.plugin/enable", headers=_bearer()
        )

    assert response.status_code == 409
    assert response.json()["detail"] == "plugin_type_incompatible"
    assert K.get_plugin(root, "demo.plugin")["status"] == "REGISTERED"


def test_lifecycle_does_not_execute_plugin(tmp_path: Path) -> None:
    root = tmp_path / "root"
    _write_manifest(root, "demo.json", _manifest("demo.plugin"))
    app = _app(root)
    executed: list[str] = []

    import apps.api.plugins as plugin_api

    original = plugin_api.K.execute_plugin
    plugin_api.K.execute_plugin = lambda *a, **k: executed.append("called") or {"ok": True}
    try:
        with TestClient(app) as client:
            assert _register(client).status_code == 201
            assert client.post(
                "/api/v1/plugins/demo.plugin/enable", headers=_bearer()
            ).status_code == 200
            assert client.post(
                "/api/v1/plugins/demo.plugin/disable", headers=_bearer()
            ).status_code == 200
    finally:
        plugin_api.K.execute_plugin = original

    assert executed == []


def test_disable_does_not_delete_registry_record(tmp_path: Path) -> None:
    root = tmp_path / "root"
    _write_manifest(root, "demo.json", _manifest("demo.plugin"))
    app = _app(root)

    with TestClient(app) as client:
        assert _register(client).status_code == 201
        assert client.post(
            "/api/v1/plugins/demo.plugin/enable", headers=_bearer()
        ).status_code == 200
        assert client.post(
            "/api/v1/plugins/demo.plugin/disable", headers=_bearer()
        ).status_code == 200

    saved = K.get_plugin(root, "demo.plugin")
    assert saved is not None
    assert saved["status"] == "DISABLED"
    assert any(record["plugin_id"] == "demo.plugin" for record in K.list_plugins(root))


# ------------------------------------------------------------------ audit / regression


def test_audit_failure_does_not_report_success(tmp_path: Path) -> None:
    root = tmp_path / "root"
    _write_manifest(root, "demo.json", _manifest("demo.plugin"))
    root.mkdir(exist_ok=True)
    (root / "audit").write_text("blocked", encoding="utf-8")
    app = _app(root)

    with TestClient(app) as client:
        response = _register(client)

    assert response.status_code == 500
    assert response.json()["detail"] == "request audit unavailable"
    assert K.get_plugin(root, "demo.plugin") is not None


def test_plugin_read_api_still_works_after_write(tmp_path: Path) -> None:
    root = tmp_path / "root"
    _write_manifest(root, "demo.json", _manifest("demo.plugin"))
    write_app = _app(root)
    read_app = _app(
        root,
        environ=_env(READ_TOKEN, principal="plugin-reader", permissions="plugin:read"),
    )

    with TestClient(write_app) as client:
        assert _register(client).status_code == 201
    with TestClient(read_app) as client:
        listed = client.get("/api/v1/plugins", headers=_bearer(READ_TOKEN))
        detail = client.get("/api/v1/plugins/demo.plugin", headers=_bearer(READ_TOKEN))
        status = client.get(
            "/api/v1/plugins/demo.plugin/status", headers=_bearer(READ_TOKEN)
        )
        health = client.get(
            "/api/v1/plugins/demo.plugin/health", headers=_bearer(READ_TOKEN)
        )

    assert listed.status_code == 200
    assert any(item["plugin_id"] == "demo.plugin" for item in listed.json()["items"])
    assert detail.status_code == 200
    assert detail.json()["name"] == "Name demo.plugin"
    assert status.status_code == 200
    assert status.json()["status"] == "REGISTERED"
    assert health.status_code == 200
    assert health.json()["status"] == "REGISTERED"


def test_mcp_read_api_still_works(tmp_path: Path) -> None:
    root = tmp_path / "root"
    app = _app(
        root,
        environ=_env(API_READ_TOKEN, principal="api-reader", permissions="api:read"),
    )

    with TestClient(app) as client:
        response = client.get("/api/v1/mcp/servers", headers=_bearer(API_READ_TOKEN))

    assert response.status_code == 200


def test_root_isolation_for_plugin_writes(tmp_path: Path) -> None:
    root_a = tmp_path / "root-a"
    root_b = tmp_path / "root-b"
    _write_manifest(root_a, "a.json", _manifest("only.in.a"))
    _write_manifest(root_b, "b.json", _manifest("only.in.b"))

    with TestClient(_app(root_a)) as client:
        assert _register(client, "a.json").status_code == 201
    with TestClient(_app(root_b)) as client:
        assert _register(client, "b.json").status_code == 201
        missing = client.post(
            "/api/v1/plugins/only.in.a/enable", headers=_bearer()
        )

    read_a = _app(
        root_a,
        environ=_env(READ_TOKEN, principal="reader-a", permissions="plugin:read"),
    )
    read_b = _app(
        root_b,
        environ=_env(READ_TOKEN, principal="reader-b", permissions="plugin:read"),
    )
    with TestClient(read_a) as client:
        ids_a = {x["plugin_id"] for x in client.get(
            "/api/v1/plugins", headers=_bearer(READ_TOKEN)
        ).json()["items"]}
    with TestClient(read_b) as client:
        ids_b = {x["plugin_id"] for x in client.get(
            "/api/v1/plugins", headers=_bearer(READ_TOKEN)
        ).json()["items"]}

    assert "only.in.a" in ids_a and "only.in.a" not in ids_b
    assert "only.in.b" in ids_b and "only.in.b" not in ids_a
    assert missing.status_code == 404


def test_cli_plugin_commands_still_work(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    from apps.cli.main import main as cli_main

    root = tmp_path / "cli-root"
    _write_manifest(root, "demo.json", _manifest("cli.plugin"))
    app = _app(root)
    with TestClient(app) as client:
        assert _register(client).status_code == 201

    assert cli_main(["--root", str(root), "--json", "plugin", "list"]) == 0
    listing = capsys.readouterr().out
    assert "cli.plugin" in listing
    assert cli_main(["--root", str(root), "plugin", "enable", "cli.plugin"]) == 0
    assert cli_main(["--root", str(root), "plugin", "status", "cli.plugin"]) == 0
    assert "ENABLED" in capsys.readouterr().out
    assert cli_main(["--root", str(root), "plugin", "disable", "cli.plugin"]) == 0
    assert K.get_plugin(root, "cli.plugin")["status"] == "DISABLED"


def test_openapi_write_routes_require_bearer(tmp_path: Path) -> None:
    app = _app(tmp_path / "root")

    with TestClient(app) as client:
        schema = client.get("/openapi.json").json()

    expected = {
        "/api/v1/plugins": "post",
        "/api/v1/plugins/{plugin_id}/enable": "post",
        "/api/v1/plugins/{plugin_id}/disable": "post",
        "/api/v1/mcp/servers/{server_id}/start": "post",
        "/api/v1/mcp/servers/{server_id}/stop": "post",
        "/api/v1/mcp/servers/{server_id}/tools/{tool_name}/call": "post",
    }
    for path, method in expected.items():
        assert schema["paths"][path][method]["security"] == [{"FactoryBearer": []}]


def test_manage_cannot_use_admin_only_plugin_write(tmp_path: Path) -> None:
    root = tmp_path / "root"
    app = _app(root)

    with TestClient(app) as client:
        response = client.post(
            "/api/v1/plugins/demo.plugin/retire", headers=_bearer()
        )

    assert response.status_code == 403
    assert "plugin:admin" in response.json()["detail"]
