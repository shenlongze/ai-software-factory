"""RC-03 专项：Plugin Kernel 审计 actor / trace 贯通。

## 缺陷（已修复）

`kernel._audit()` 硬编码三处：

```python
trace_id=payload.get("plugin_id") or "",     # ← 用 plugin_id 冒充 trace
actor_type="system", actor_id="plugin_kernel",  # ← 永远记成系统
result={"ok": True},                          # ← 无论成败都写"成功"
```

后果：
1. **HTTP 经 Bearer 认证后 Principal 完全丢失** —— alice 和 bob 的操作在审计里
   是同一条"plugin_kernel 干的"。
2. `request_id` 无法与同一请求的其他审计事件（GOVERNANCE_CHECK）关联。
3. 系统后台任务与真实用户调用**无法区分**。
4. 审计写入失败时，事件里仍写 `result.ok=True`（伪装成功）。

## 修复

- 新增 `AuditContext`：actor_type / actor_id / trace_id / request_id / project_id
  + `actor_asserted`（是否由调用方显式声明）
- `_audit()` 从 payload 解析上下文，**不再硬编码**
- `_audit()` 返回 `{"audited": bool, "reason", "context", "file"}`
- 五个变更操作（register / unregister / status / configuration / execute）
  接受 `context=` 参数；返回值携带 `audit` 摘要

## 主体语义

| 场景 | actor_type | actor_id | actor_asserted |
|---|---|---|---|
| HTTP Bearer 调用 | `user` | Principal ID | True |
| 显式传入上下文 | 按传入 | 按传入 | True |
| 无 actor 的内部调用 | `system` | `plugin_kernel` | True |
| 非法 actor_type | `system` | — | False |

★ 无 actor 时**不得伪造用户身份** —— 老实记成 system。
★ 非法 actor_type 降级为 system 并把 `actor_asserted` 置 False，让审计读者知道这是降级结果。
"""

from __future__ import annotations

import hashlib
import json
import os
import sys
import threading
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT))
sys.path.insert(0, str(REPO_ROOT / "src"))

from ai_factory_os.infrastructure.plugins import kernel as K

TOKEN_A = "rc03-alice-aaaa1111bbbb2222cccc3333"
TOKEN_B = "rc03-bob-dddd4444eeee5555ffff6666"


def _events(root: Path, event_type: str | None = None) -> list[dict]:
    f = root / "audit" / "audit_events.json"
    if not f.exists():
        return []
    raw = json.loads(f.read_text(encoding="utf-8"))
    items = raw if isinstance(raw, list) else raw.get("events", [])
    if event_type:
        items = [e for e in items if e.get("event_type") == event_type]
    return items


def _ctx(**kw) -> K.AuditContext:
    return K.AuditContext(**kw)


# ============================================================ AuditContext 契约


def test_context_requires_explicit_actor() -> None:
    """无 actor_id ⇒ 降级 system，不得冒充用户。"""
    c = _ctx(actor_type="user", actor_id="")
    assert c.actor_type == "system"
    assert c.actor_asserted is False


def test_invalid_actor_type_falls_back() -> None:
    c = _ctx(actor_type="superuser", actor_id="x", actor_asserted=True)
    assert c.actor_type == "system"
    assert c.actor_asserted is False


@pytest.mark.parametrize("at", ["user", "system", "agent", "llm", "tool"])
def test_valid_actor_types_accepted(at: str) -> None:
    c = _ctx(actor_type=at, actor_id="x", actor_asserted=True)
    assert c.actor_type == at


def test_actor_default_system_string_is_not_user() -> None:
    """★ actor="system" 不能推断成 user/system。"""
    c = K.AuditContext.from_actor("system")
    assert c.actor_type == "system"
    assert c.actor_id == "plugin_kernel"


def test_system_context_helper() -> None:
    c = K.AuditContext.system()
    assert (c.actor_type, c.actor_id, c.actor_asserted) == ("system", "plugin_kernel", True)


# ============================================================ 真实 actor 贯通


def test_status_change_records_real_actor(tmp_path: Path) -> None:
    """★ 核心：显式 actor 必须出现在落盘审计中（修复前永远是 plugin_kernel）。"""
    K.register_plugin(tmp_path, plugin_id="p.one", name="P", version="1", type="tool")
    K.plugin_status(tmp_path, "p.one", target="ENABLED",
                    context=_ctx(actor_type="user", actor_id="alice",
                                 request_id="req-1", actor_asserted=True))
    ev = _events(tmp_path, "PLUGIN_STATUS_CHANGED")[-1]
    assert ev["actor_type"] == "user"
    assert ev["actor_id"] == "alice"


def test_trace_and_request_id_propagate(tmp_path: Path) -> None:
    """★ trace_id 不再等于 plugin_id；request_id 进入 correlation_id。"""
    K.register_plugin(tmp_path, plugin_id="p.two", name="P", version="1", type="tool")
    K.plugin_status(tmp_path, "p.two", target="ENABLED",
                    context=_ctx(actor_type="user", actor_id="bob",
                                 trace_id="trace-xyz", request_id="req-xyz",
                                 actor_asserted=True))
    ev = _events(tmp_path, "PLUGIN_STATUS_CHANGED")[-1]
    assert ev["trace_id"] == "trace-xyz"
    assert ev.get("correlation_id") == "req-xyz"
    assert ev["trace_id"] != "p.two", "trace 不得再用 plugin_id 冒充"


def test_request_id_used_as_trace_when_no_explicit_trace(tmp_path: Path) -> None:
    K.register_plugin(tmp_path, plugin_id="p.three", name="P", version="1", type="tool")
    K.plugin_status(tmp_path, "p.three", target="ENABLED",
                    context=_ctx(actor_type="user", actor_id="u",
                                 request_id="req-only", actor_asserted=True))
    ev = _events(tmp_path, "PLUGIN_STATUS_CHANGED")[-1]
    assert ev["trace_id"] == "req-only"


def test_no_actor_records_system_honestly(tmp_path: Path) -> None:
    """★ 无 actor ⇒ 诚实记 system，不得伪造用户。"""
    K.register_plugin(tmp_path, plugin_id="p.four", name="P", version="1", type="tool")
    K.plugin_status(tmp_path, "p.four", target="ENABLED")
    ev = _events(tmp_path, "PLUGIN_STATUS_CHANGED")[-1]
    assert ev["actor_type"] == "system"
    assert ev["actor_id"] == "plugin_kernel"


def test_audit_metadata_carries_context(tmp_path: Path) -> None:
    K.register_plugin(tmp_path, plugin_id="p.five", name="P", version="1", type="tool")
    K.plugin_status(tmp_path, "p.five", target="ENABLED",
                    context=_ctx(actor_type="user", actor_id="carol",
                                 request_id="rq", project_id="proj-1",
                                 actor_asserted=True))
    md = _events(tmp_path, "PLUGIN_STATUS_CHANGED")[-1]["metadata"]
    assert md["audit_context"]["actor_id"] == "carol"
    assert md["audit_context"]["project_id"] == "proj-1"
    assert md["request_id"] == "rq"
    assert md["actor_asserted"] is True


def test_register_and_unregister_accept_context(tmp_path: Path) -> None:
    r = K.register_plugin(tmp_path, plugin_id="p.six", name="P", version="1",
                          type="tool",
                          context=_ctx(actor_type="user", actor_id="dave",
                                       actor_asserted=True))
    assert r["audit"]["audited"] is True
    ev = _events(tmp_path, "PLUGIN_REGISTERED")[-1]
    assert ev["actor_id"] == "dave"

    K.unregister_plugin(tmp_path, "p.six",
                        context=_ctx(actor_type="user", actor_id="dave",
                                     actor_asserted=True))
    ev2 = _events(tmp_path, "PLUGIN_UNREGISTERED")[-1]
    assert ev2["actor_id"] == "dave"


def test_configuration_update_accepts_context(tmp_path: Path) -> None:
    K.register_plugin(tmp_path, plugin_id="p.seven", name="P", version="1", type="tool")
    K.update_plugin_configuration(tmp_path, "p.seven", configuration={"a": 1},
                                  context=_ctx(actor_type="user", actor_id="erin",
                                               actor_asserted=True))
    ev = _events(tmp_path, "PLUGIN_CONFIGURATION_UPDATED")[-1]
    assert ev["actor_id"] == "erin"


def test_execute_plugin_accepts_context(tmp_path: Path) -> None:
    K.register_plugin(tmp_path, plugin_id="p.eight", name="P", version="1",
                      type="provider")
    K.plugin_status(tmp_path, "p.eight", target="ENABLED")
    K.register_executor("p.eight", lambda inp: {"ok": True, "result": "x"})
    try:
        K.execute_plugin(tmp_path, "p.eight", input={},
                         context=_ctx(actor_type="user", actor_id="frank",
                                      actor_asserted=True))
        ev = _events(tmp_path, "PLUGIN_EXECUTED")[-1]
        assert ev["actor_id"] == "frank"
    finally:
        K.PROVIDER_EXECUTORS.pop("p.eight", None)


# ============================================================ 审计失败不伪装成功


def test_audit_failure_is_reported(tmp_path: Path, monkeypatch) -> None:
    """★ 审计写入失败必须如实返回，不得伪装成功。"""
    import ai_factory_os.services.governance.audit.audit_store as AS

    def _boom(self, event, *, strict=False):
        raise OSError("disk full (simulated)")

    monkeypatch.setattr(AS.AuditStore, "append", _boom)
    r = K.register_plugin(tmp_path, plugin_id="p.nine", name="N", version="1",
                          type="tool")
    assert r["plugin_id"] == "p.nine", "业务仍应完成"
    assert r["audit"]["audited"] is False
    assert "OSError" in r["audit"]["reason"]


def test_audit_success_reports_true(tmp_path: Path) -> None:
    r = K.register_plugin(tmp_path, plugin_id="p.ok", name="P", version="1", type="tool")
    assert r["audit"]["audited"] is True
    assert r["audit"]["reason"] == ""


# ============================================================ 隔离与并发


def test_root_isolation(tmp_path: Path) -> None:
    a, b = tmp_path / "A", tmp_path / "B"
    K.register_plugin(a, plugin_id="same", name="S", version="1", type="tool")
    K.register_plugin(b, plugin_id="same", name="S", version="1", type="tool")
    K.plugin_status(a, "same", target="ENABLED",
                    context=_ctx(actor_type="user", actor_id="alice", actor_asserted=True))
    K.plugin_status(b, "same", target="ENABLED",
                    context=_ctx(actor_type="user", actor_id="bob", actor_asserted=True))

    assert _events(a, "PLUGIN_STATUS_CHANGED")[-1]["actor_id"] == "alice"
    assert _events(b, "PLUGIN_STATUS_CHANGED")[-1]["actor_id"] == "bob"


def test_concurrent_actors_not_mixed(tmp_path: Path) -> None:
    """★ 并发不同 Principal：每个 actor 都要落盘，不得串味。"""
    K.register_plugin(tmp_path, plugin_id="cc", name="C", version="1", type="tool")
    errs: list[Exception] = []

    def _work(i: int) -> None:
        try:
            K.plugin_status(
                tmp_path, "cc",
                target="ENABLED" if i % 2 else "DISABLED",
                context=_ctx(actor_type="user", actor_id=f"u{i}",
                             request_id=f"rq{i}", actor_asserted=True),
            )
        except Exception as exc:  # noqa: BLE001
            errs.append(exc)

    threads = [threading.Thread(target=_work, args=(i,)) for i in range(8)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()

    assert errs == []
    sts = _events(tmp_path, "PLUGIN_STATUS_CHANGED")
    assert len(sts) == 8
    assert {e["actor_id"] for e in sts} == {f"u{i}" for i in range(8)}


# ============================================================ HTTP 端到端


@pytest.fixture()
def api(tmp_path: Path):
    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    root = tmp_path / "root"
    (root / "api").mkdir(parents=True)
    auth = root / "api" / "auth.json"
    auth.write_text(json.dumps({"version": 1, "principals": [
        {"principal_id": "alice",
         "token_sha256": hashlib.sha256(TOKEN_A.encode()).hexdigest(),
         "permissions": ["api:read", "plugin:read", "plugin:manage"]},
        {"principal_id": "bob",
         "token_sha256": hashlib.sha256(TOKEN_B.encode()).hexdigest(),
         "permissions": ["api:read", "plugin:read", "plugin:manage"]},
    ]}), encoding="utf-8")
    os.chmod(auth, 0o600)

    from apps.api.plugins import plugin_router
    from apps.api.security import install_security, load_api_config

    app = FastAPI()
    install_security(app, load_api_config(root, auth_file=auth, require_auth=True))
    app.include_router(plugin_router)
    K.register_plugin(root, plugin_id="h.one", name="H", version="1", type="tool")
    return {"root": root, "client": TestClient(app),
            "A": {"Authorization": f"Bearer {TOKEN_A}"},
            "B": {"Authorization": f"Bearer {TOKEN_B}"}}


def test_http_principal_recorded(api) -> None:
    """★ 核心：HTTP 认证的 Principal 必须进入审计。"""
    c = api["client"]
    assert c.post("/api/v1/plugins/h.one/enable", headers=api["A"]).status_code == 200
    assert c.post("/api/v1/plugins/h.one/disable", headers=api["B"]).status_code == 200

    sts = _events(api["root"], "PLUGIN_STATUS_CHANGED")
    assert [e["actor_id"] for e in sts] == ["alice", "bob"]
    assert all(e["actor_type"] == "user" for e in sts)


def test_http_request_id_links_events(api) -> None:
    """★ 同一 HTTP 请求的 plugin 审计与 GOVERNANCE_CHECK 共享 request_id。"""
    r = api["client"].post("/api/v1/plugins/h.one/enable", headers=api["A"])
    rid = r.headers.get("X-Request-ID")
    assert rid

    ev = _events(api["root"], "PLUGIN_STATUS_CHANGED")[-1]
    assert ev["metadata"]["request_id"] == rid
    assert ev["trace_id"] == rid

    gov = [e for e in _events(api["root"], "GOVERNANCE_CHECK")
           if e.get("trace_id") == rid]
    assert gov, "HTTP 层审计应能按 request_id 关联到 plugin 审计"


def test_different_principals_distinguishable(api) -> None:
    c = api["client"]
    c.post("/api/v1/plugins/h.one/enable", headers=api["A"])
    c.post("/api/v1/plugins/h.one/disable", headers=api["B"])
    actors = {e["actor_id"] for e in _events(api["root"], "PLUGIN_STATUS_CHANGED")}
    assert actors == {"alice", "bob"}


def test_cli_style_call_marks_system(tmp_path: Path) -> None:
    """CLI/内部调用无 Principal ⇒ system，不得冒充用户。"""
    K.register_plugin(tmp_path, plugin_id="cli.one", name="C", version="1", type="tool")
    K.plugin_status(tmp_path, "cli.one", target="ENABLED")
    ev = _events(tmp_path, "PLUGIN_STATUS_CHANGED")[-1]
    assert ev["actor_type"] == "system"
    assert ev["actor_id"] == "plugin_kernel"
