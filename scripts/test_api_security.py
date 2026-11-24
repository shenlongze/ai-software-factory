"""T2-C-04A: HTTP API authentication, authorization, audit and root isolation.

Every test uses a pytest ``tmp_path`` root.  Production ``~/.factory`` is never
used; one test actively makes ``Path.home()`` raise to prove the API does not
fall back to a home-directory data root.
"""

from __future__ import annotations

import hashlib
import json
import logging
import sys
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT))
sys.path.insert(0, str(REPO_ROOT / "src"))

from apps.api.main import create_app  # noqa: E402
from apps.api.security import ApiConfigError  # noqa: E402

READ_TOKEN = "read-" + "r" * 48
WRITE_TOKEN = "write-" + "w" * 48
WRITER_ONLY_TOKEN = "verify-" + "v" * 48
FILE_TOKEN = "file-" + "f" * 48
ENV_OVERRIDE_TOKEN = "override-" + "o" * 48
UNKNOWN_TOKEN = "wrong-" + "x" * 48


def _env(
    token: str = READ_TOKEN,
    *,
    principal: str = "reader",
    permissions: str = "api:read",
    expires_at: str = "",
) -> dict[str, str]:
    env = {
        "FACTORY_API_TOKEN": token,
        "FACTORY_API_PRINCIPAL_ID": principal,
        "FACTORY_API_PERMISSIONS": permissions,
    }
    if expires_at:
        env["FACTORY_API_TOKEN_EXPIRES_AT"] = expires_at
    return env


def _app(root: Path, **kwargs):
    kwargs.setdefault("environ", _env())
    return create_app(root=root, **kwargs)


def _bearer(token: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}"}


def _write_tree(root: Path, plan_id: str = "PLAN-security") -> Path:
    tree_dir = root / "task_trees"
    tree_dir.mkdir(parents=True, exist_ok=True)
    tree_file = tree_dir / f"{plan_id}.json"
    tree_file.write_text(
        json.dumps(
            {
                "plan_id": plan_id,
                "project_id": "",
                "status": "candidate",
                "nodes": [
                    {
                        "id": f"{plan_id}-task-1",
                        "title": "Security contract task",
                        "kind": "task",
                        "status": "todo",
                    }
                ],
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )
    return tree_file


def _audit_file(root: Path) -> Path:
    return root / "audit" / "audit_events.json"


def _audit_rows(root: Path) -> list[dict]:
    path = _audit_file(root)
    if not path.is_file():
        return []
    data = json.loads(path.read_text(encoding="utf-8"))
    assert isinstance(data, list)
    return data


def _audit_by_trace(root: Path, trace_id: str) -> dict:
    rows = [row for row in _audit_rows(root) if row.get("trace_id") == trace_id]
    assert len(rows) == 1, rows
    return rows[0]


def _write_hashed_auth_file(root: Path, entries: list[dict], mode: int = 0o600) -> Path:
    path = root / "api" / "auth.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        json.dumps({"version": 1, "principals": entries}, ensure_ascii=False),
        encoding="utf-8",
    )
    path.chmod(mode)
    return path


# ---------------------------------------------------------------- authentication


def test_health_is_minimal_and_anonymous(tmp_path: Path) -> None:
    root = tmp_path / "root"
    app = _app(root)

    with TestClient(app) as client:
        response = client.get("/api/health")

    assert response.status_code == 200
    assert response.json() == {"ok": True, "service": "factory-api"}
    body = response.text
    assert str(root) not in body
    assert READ_TOKEN not in body
    assert "FACTORY_API" not in body
    assert response.headers.get("X-Request-ID")


def test_missing_and_wrong_token_are_rejected_and_audited(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    root = tmp_path / "root"
    app = _app(root)
    trace_missing = "trace-auth-missing-0001"
    trace_wrong = "trace-auth-wrong-0002"

    caplog.set_level(logging.DEBUG)
    with TestClient(app) as client:
        missing = client.get("/api/trees", headers={"X-Request-ID": trace_missing})
        wrong = client.get(
            "/api/trees",
            headers={**_bearer(UNKNOWN_TOKEN), "X-Request-ID": trace_wrong},
        )

    for response, trace in ((missing, trace_missing), (wrong, trace_wrong)):
        assert response.status_code == 401
        assert response.headers.get("WWW-Authenticate") == "Bearer"
        assert response.headers.get("X-Request-ID") == trace
        assert response.json()["request_id"] == trace

    missing_row = _audit_by_trace(root, trace_missing)
    wrong_row = _audit_by_trace(root, trace_wrong)
    assert missing_row["action"] == "http.authenticate"
    assert missing_row["decision"] == "deny"
    assert missing_row["actor_id"] == "anonymous"
    assert missing_row["metadata"]["authentication_status"] == "missing"
    assert wrong_row["metadata"]["authentication_status"] == "invalid"

    audit_text = _audit_file(root).read_text(encoding="utf-8")
    assert READ_TOKEN not in audit_text
    assert UNKNOWN_TOKEN not in audit_text
    assert UNKNOWN_TOKEN not in caplog.text


def test_expired_token_is_rejected(tmp_path: Path) -> None:
    root = tmp_path / "root"
    app = create_app(
        root=root,
        environ=_env(expires_at="2000-01-01T00:00:00Z"),
    )

    with TestClient(app) as client:
        response = client.get("/api/trees", headers=_bearer(READ_TOKEN))

    assert response.status_code == 401
    assert response.json()["detail"] == "token_expired"
    row = _audit_by_trace(root, response.headers["X-Request-ID"])
    assert row["metadata"]["authentication_status"] == "expired"
    assert row["decision"] == "deny"


def test_missing_auth_configuration_is_fail_closed(tmp_path: Path) -> None:
    root = tmp_path / "root"
    root.mkdir()

    with pytest.raises(ApiConfigError, match="authentication is not configured"):
        create_app(root=root, environ={})

    app = create_app(root=root, environ={}, require_auth=False)
    with TestClient(app) as client:
        response = client.get("/api/trees", headers=_bearer(READ_TOKEN))

    assert response.status_code == 503
    assert response.json()["detail"] == "authentication_not_configured"


def test_auth_file_stores_hashes_and_env_wins_over_default_file(tmp_path: Path) -> None:
    root = tmp_path / "root"
    digest = hashlib.sha256(FILE_TOKEN.encode("utf-8")).hexdigest()
    auth_file = _write_hashed_auth_file(
        root,
        [
            {
                "principal_id": "file-user",
                "token_sha256": digest,
                "permissions": ["api:read"],
            }
        ],
    )
    assert FILE_TOKEN not in auth_file.read_text(encoding="utf-8")

    file_app = create_app(root=root, environ={})
    with TestClient(file_app) as client:
        assert client.get("/api/trees", headers=_bearer(FILE_TOKEN)).status_code == 200

    override_app = create_app(
        root=root,
        environ=_env(ENV_OVERRIDE_TOKEN, principal="env-user"),
    )
    with TestClient(override_app) as client:
        assert client.get("/api/trees", headers=_bearer(FILE_TOKEN)).status_code == 401
        assert (
            client.get("/api/trees", headers=_bearer(ENV_OVERRIDE_TOKEN)).status_code
            == 200
        )


def test_auth_file_with_unsafe_permissions_is_rejected(tmp_path: Path) -> None:
    root = tmp_path / "root"
    digest = hashlib.sha256(FILE_TOKEN.encode("utf-8")).hexdigest()
    _write_hashed_auth_file(
        root,
        [
            {
                "principal_id": "file-user",
                "token_sha256": digest,
                "permissions": ["api:read"],
            }
        ],
        mode=0o644,
    )

    with pytest.raises(ApiConfigError, match="0600"):
        create_app(root=root, environ={})


# ---------------------------------------------------------------- authorization


def test_read_permission_and_deny_by_default(tmp_path: Path) -> None:
    root = tmp_path / "root"
    _write_tree(root)
    app = _app(root)
    read_only_app = create_app(
        root=root,
        environ=_env(WRITER_ONLY_TOKEN, principal="verifier", permissions="verification:write"),
    )

    with TestClient(app) as client:
        assert client.get("/api/trees", headers=_bearer(READ_TOKEN)).status_code == 200
        denied_priority = client.post(
            "/api/trees/PLAN-security/priority",
            headers=_bearer(READ_TOKEN),
            json={"node_id": "PLAN-security-task-1", "priority": "P0"},
        )
        denied_unknown_write = client.post(
            "/api/future-write",
            headers=_bearer(READ_TOKEN),
            json={},
        )

    with TestClient(read_only_app) as client:
        denied_read = client.get("/api/trees", headers=_bearer(WRITER_ONLY_TOKEN))

    assert denied_priority.status_code == 403
    assert "tasktree:write" in denied_priority.json()["detail"]
    assert denied_unknown_write.status_code == 403
    assert "api:write" in denied_unknown_write.json()["detail"]
    assert denied_read.status_code == 403
    assert "api:read" in denied_read.json()["detail"]

    deny_rows = [
        row for row in _audit_rows(root)
        if row.get("action") == "http.authorize" and row.get("decision") == "deny"
    ]
    assert len(deny_rows) == 3
    assert {row["actor_id"] for row in deny_rows} == {"reader", "verifier"}


def test_authorized_write_succeeds_and_is_audited(tmp_path: Path) -> None:
    root = tmp_path / "root"
    tree_file = _write_tree(root)
    app = create_app(
        root=root,
        environ=_env(
            WRITE_TOKEN,
            principal="writer",
            permissions="api:read,tasktree:write",
        ),
    )
    trace_id = "trace-write-success-0001"

    with TestClient(app) as client:
        response = client.post(
            "/api/trees/PLAN-security/priority",
            headers={**_bearer(WRITE_TOKEN), "X-Request-ID": trace_id},
            json={
                "node_id": "PLAN-security-task-1",
                "priority": "P0",
                "reason": "security test",
            },
        )

    assert response.status_code == 200
    assert response.json()["ok"] is True
    assert response.headers["X-Request-ID"] == trace_id
    saved = json.loads(tree_file.read_text(encoding="utf-8"))
    assert saved["nodes"][0]["priority"] == "P0"
    assert saved["nodes"][0]["priority_source"] == "manual"

    row = _audit_by_trace(root, trace_id)
    assert row["actor_id"] == "writer"
    assert row["actor_type"] == "user"
    assert row["action"] == "tasktree.priority"
    assert row["decision"] == "allow"
    assert row["status"] == "success"
    assert row["metadata"]["http_method"] == "POST"
    assert row["metadata"]["resource"] == "/api/trees/PLAN-security/priority"
    assert row["metadata"]["http_status"] == 200
    assert row["metadata"]["request_id"] == trace_id
    assert row["result"] == {"ok": True, "http_status": 200}
    assert WRITE_TOKEN not in _audit_file(root).read_text(encoding="utf-8")


def test_business_failure_is_allowed_but_failed_in_audit(tmp_path: Path) -> None:
    root = tmp_path / "root"
    app = create_app(
        root=root,
        environ=_env(
            WRITE_TOKEN,
            principal="verifier",
            permissions="api:read,verification:write",
        ),
    )
    trace_id = "trace-business-failure-0001"

    with TestClient(app) as client:
        response = client.post(
            "/api/verifications",
            headers={**_bearer(WRITE_TOKEN), "X-Request-ID": trace_id},
            json={},
        )

    assert response.status_code == 422
    row = _audit_by_trace(root, trace_id)
    assert row["action"] == "verification.create"
    assert row["decision"] == "allow"
    assert row["status"] == "failed"
    assert row["metadata"]["http_status"] == 422


def test_trace_id_correlates_request_and_audit(tmp_path: Path) -> None:
    root = tmp_path / "root"
    app = _app(root)
    trace_id = "trace-correlation-0001"

    with TestClient(app) as client:
        response = client.get(
            "/api/trees",
            headers={**_bearer(READ_TOKEN), "X-Request-ID": trace_id},
        )

    assert response.status_code == 200
    assert response.headers["X-Request-ID"] == trace_id
    row = _audit_by_trace(root, trace_id)
    assert row["metadata"]["request_id"] == trace_id
    assert row["event_type"] == "GOVERNANCE_CHECK"
    assert row["source"] == "http_api"


# ---------------------------------------------------------------- roots / app lifecycle


def test_roots_are_isolated_between_app_instances(tmp_path: Path) -> None:
    root_a = tmp_path / "root-a"
    root_b = tmp_path / "root-b"
    _write_tree(root_a, "PLAN-root-a")
    app_a = _app(root_a)
    app_b = _app(root_b)

    with TestClient(app_a) as client:
        trees_a = client.get("/api/trees", headers=_bearer(READ_TOKEN))
    with TestClient(app_b) as client:
        trees_b = client.get("/api/trees", headers=_bearer(READ_TOKEN))
        missing_b = client.get("/api/trees/PLAN-root-a", headers=_bearer(READ_TOKEN))

    assert trees_a.json()["count"] == 1
    assert trees_b.json()["count"] == 0
    assert missing_b.status_code == 404
    assert (root_a / "task_trees" / "PLAN-root-a.json").is_file()
    assert not (root_b / "task_trees" / "PLAN-root-a.json").exists()
    assert trees_b.json() == {"trees": [], "count": 0}


def test_api_never_falls_back_to_home_directory(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    root = tmp_path / "root"
    _write_tree(root)

    def forbidden_home(cls=Path):  # noqa: ANN001
        raise AssertionError("API accessed Path.home(); production root fallback is forbidden")

    monkeypatch.setattr(Path, "home", classmethod(forbidden_home))
    app = create_app(
        root=root,
        environ=_env(WRITE_TOKEN, principal="writer", permissions="api:read,tasktree:write"),
    )

    with TestClient(app) as client:
        assert client.get("/api/health").status_code == 200
        assert client.get("/api/trees", headers=_bearer(WRITE_TOKEN)).status_code == 200
        assert (
            client.post(
                "/api/trees/PLAN-security/priority",
                headers=_bearer(WRITE_TOKEN),
                json={"node_id": "PLAN-security-task-1", "priority": "P1"},
            ).status_code
            == 200
        )


def test_invalid_or_missing_root_fails_explicitly(tmp_path: Path) -> None:
    with pytest.raises(ApiConfigError, match="data root is required"):
        create_app(root=None, environ=_env())

    file_root = tmp_path / "not-a-directory"
    file_root.write_text("not a root", encoding="utf-8")
    with pytest.raises(ApiConfigError, match="must be a directory"):
        create_app(root=file_root, environ=_env())


def test_app_restart_is_clean_and_has_no_temporary_artifacts(tmp_path: Path) -> None:
    root = tmp_path / "root"
    first = _app(root)
    with TestClient(first) as client:
        assert client.get("/api/trees", headers=_bearer(READ_TOKEN)).status_code == 200

    second = _app(root)
    assert second is not first
    with TestClient(second) as client:
        assert client.get("/api/trees", headers=_bearer(READ_TOKEN)).status_code == 200

    assert len(_audit_rows(root)) == 2
    assert list(root.rglob("*.tmp")) == []


# ---------------------------------------------------------------- OpenAPI / audit failure


def test_openapi_advertises_bearer_and_docs_are_public(tmp_path: Path) -> None:
    app = _app(tmp_path / "root")

    with TestClient(app) as client:
        schema_response = client.get("/openapi.json")
        docs_response = client.get("/docs")

    assert schema_response.status_code == 200
    assert docs_response.status_code == 200
    schema = schema_response.json()
    schemes = schema["components"]["securitySchemes"]
    assert schemes["FactoryBearer"] == {"type": "http", "scheme": "bearer"}
    assert schema["paths"]["/api/trees"]["get"]["security"] == [{"FactoryBearer": []}]
    assert "security" not in schema["paths"]["/api/health"]["get"]


def test_existing_html_pages_require_auth_and_work_with_it(tmp_path: Path) -> None:
    app = _app(tmp_path / "root")

    with TestClient(app) as client:
        assert client.get("/").status_code == 401
        for path in ("/", "/chat", "/status"):
            response = client.get(path, headers=_bearer(READ_TOKEN))
            assert response.status_code == 200
            assert "html" in response.text.lower()


def test_audit_persistence_failure_is_not_silent(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    root = tmp_path / "root"
    root.mkdir()
    (root / "audit").write_text("audit path is blocked", encoding="utf-8")
    app = _app(root)

    caplog.set_level(logging.DEBUG)
    with TestClient(app) as client:
        allowed = client.get("/api/trees", headers=_bearer(READ_TOKEN))
        denied = client.get("/api/trees")

    assert allowed.status_code == 500
    assert allowed.json()["detail"] == "request audit unavailable"
    assert denied.status_code == 401
    assert "HTTP request audit failed" in caplog.text


# ---------------------------------------------------------------- CLI parity / fail closed


def test_serve_and_start_use_the_same_explicit_root_contract(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    import uvicorn

    from apps.cli.main import main as cli_main

    root_a = tmp_path / "cli-root-a"
    root_b = tmp_path / "cli-root-b"
    root_c = tmp_path / "cli-root-c"
    monkeypatch.setenv("FACTORY_API_TOKEN", READ_TOKEN)
    monkeypatch.setenv("FACTORY_API_PRINCIPAL_ID", "cli-reader")
    monkeypatch.setenv("FACTORY_API_PERMISSIONS", "api:read")
    monkeypatch.delenv("FACTORY_API_AUTH_FILE", raising=False)
    monkeypatch.delenv("FACTORY_API_TOKEN_EXPIRES_AT", raising=False)

    captured = []

    def fake_run(app, *, host, port, **kwargs):  # noqa: ANN001
        captured.append((app, host, port, kwargs))

    monkeypatch.setattr(uvicorn, "run", fake_run)

    assert cli_main(["serve", "--root", str(root_a), "--port", "18991"]) == 0
    assert cli_main(["--root", str(root_b), "start", "--serve", "--port", "18992"]) == 0
    assert cli_main(["start", "--serve", "--root", str(root_c), "--port", "18993"]) == 0

    assert len(captured) == 3
    serve_app, serve_host, serve_port, _ = captured[0]
    start_app, start_host, start_port, _ = captured[1]
    start_local_app, _, start_local_port, _ = captured[2]
    assert serve_app is not start_app
    assert start_app is not start_local_app
    assert serve_app.state.api_config.root == root_a.resolve()
    assert start_app.state.api_config.root == root_b.resolve()
    assert start_local_app.state.api_config.root == root_c.resolve()
    assert serve_host == start_host == "127.0.0.1"
    assert (serve_port, start_port, start_local_port) == (18991, 18992, 18993)
    assert "只读" not in capsys.readouterr().out


@pytest.mark.parametrize("command", [["serve"], ["start", "--serve"]])
def test_cli_refuses_to_start_without_auth_config(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    command: list[str],
) -> None:
    import uvicorn

    from apps.cli.main import main as cli_main

    root = tmp_path / ("root-" + "-".join(command))
    for name in (
        "FACTORY_API_TOKEN",
        "FACTORY_API_PRINCIPAL_ID",
        "FACTORY_API_PERMISSIONS",
        "FACTORY_API_AUTH_FILE",
        "FACTORY_API_TOKEN_EXPIRES_AT",
    ):
        monkeypatch.delenv(name, raising=False)
    started = []
    monkeypatch.setattr(uvicorn, "run", lambda *a, **k: started.append((a, k)))

    code = cli_main(["--root", str(root), *command])

    assert code == 2
    assert started == []
    captured = capsys.readouterr()
    assert "API 安全配置无效" in captured.err
    assert READ_TOKEN not in captured.err
