"""RC-03 最终修复专项：审计失败语义 / trace 顺序 / 证据序列化。

## Codex 复核发现的三个问题

### P1 审计失败必须让 HTTP 失败
`_audit()` 已经返回 `{"audited": bool, "reason": ...}`，但：
1. HTTP 写路由**完全没检查** `audit.audited` —— 领域审计失败了照样返回 200/201
2. 后续 HTTP request audit 把该请求记成 `success` —— 与领域审计失败自相矛盾
3. `update_plugin_configuration()` / `execute_plugin()` 直接丢弃返回值

### P2 trace 生成顺序
原实现 `ctx.trace_id or ctx.request_id or target` —— **用 plugin_id 冒充 trace**，
导致同一插件的所有历史事件共享一个"trace"，是假关联。

正确顺序：显式 trace → request_id → trace_context → 新生成。

### P3 证据序列化
`evidence=[payload]` 直接放 Python 对象，落盘成
`<AuditContext object at 0x761c4fa5ade0>` —— 内存地址既无信息量又不可复现。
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

TOKEN_A = "rc03f-alice-aaaa1111bbbb2222cccc3333"
TOKEN_B = "rc03f-bob-dddd4444eeee5555ffff6666"


def _events(root: Path, event_type: str | None = None) -> list[dict]:
    f = root / "audit" / "audit_events.json"
    if not f.exists():
        return []
    raw = json.loads(f.read_text(encoding="utf-8"))
    items = raw if isinstance(raw, list) else raw.get("events", [])
    return [e for e in items if not event_type or e.get("event_type") == event_type]


def _ctx(**kw) -> K.AuditContext:
    kw.setdefault("actor_type", "user")
    kw.setdefault("actor_id", "tester")
    kw.setdefault("actor_asserted", True)
    return K.AuditContext(**kw)


@pytest.fixture()
def audit_down(monkeypatch):
    """★ 注入**领域审计**失败，但 HTTP 层 GOVERNANCE_CHECK 仍成功。

    任务明确要求验证"领域审计失败 + HTTP 审计成功"这一组合下的行为，
    所以只能拦 Plugin Kernel 写的事件（source=plugin_kernel），
    不能连 HTTP 审计一起打断（那会变成 500 request audit unavailable）。
    """

    import ai_factory_os.services.governance.audit.audit_store as AS

    original = AS.AuditStore.append

    def _append(self, event, *, strict=False):
        if getattr(event, "source", "") == "plugin_kernel":
            raise OSError("domain audit down (simulated)")
        return original(self, event, strict=strict)

    monkeypatch.setattr(AS.AuditStore, "append", _append)
    yield {"plugin_id": "boom.plugin"}


# ============================================================ P1: HTTP 必须失败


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


def test_enable_returns_503_when_domain_audit_fails(api, audit_down) -> None:
    """★ P1-1: 领域审计失败 ⇒ HTTP 503，绝不是 200。"""
    r = api["client"].post("/api/v1/plugins/h.one/enable", headers=api["A"])
    assert r.status_code == 503, r.text
    detail = r.json().get("detail") or {}
    assert detail.get("code") == "plugin_audit_unavailable"
    assert detail.get("audit_reason"), "必须暴露真实原因"


def test_disable_returns_503_when_domain_audit_fails(api, audit_down) -> None:
    r = api["client"].post("/api/v1/plugins/h.one/disable", headers=api["A"])
    assert r.status_code == 503


def test_http_audit_records_failure_not_success(api, audit_down) -> None:
    """★ P1-3: HTTP request audit 不得把失败的请求记成 success。"""
    api["client"].post("/api/v1/plugins/h.one/enable", headers=api["A"])
    rows = [e for e in _events(api["root"]) if e.get("action") == "plugin.enable"]
    assert rows, "应有 HTTP 层审计"
    assert all(r.get("status") == "failed" for r in rows), rows


def test_status_200_when_audit_succeeds(api) -> None:
    """对照：审计正常时仍是 200（没有把成功也弄坏）。"""
    r = api["client"].post("/api/v1/plugins/h.one/enable", headers=api["A"])
    assert r.status_code == 200


# ============================================================ P1-4: 不丢弃


def test_update_configuration_returns_audit(tmp_path: Path, audit_down) -> None:
    """★ P1-4a: update_plugin_configuration 不得丢弃审计结果。"""
    K.register_plugin(tmp_path, plugin_id="boom.plugin", name="B", version="1",
                      type="tool")
    r = K.update_plugin_configuration(tmp_path, "boom.plugin", configuration={"a": 1})
    assert "audit" in r
    assert r["audit"]["audited"] is False
    assert r["configuration"] == {"a": 1}, "配置本身仍应生效"


def test_execute_returns_audit(tmp_path: Path, audit_down) -> None:
    """★ P1-4b: execute_plugin 不得丢弃审计结果。"""
    K.register_plugin(tmp_path, plugin_id="boom.plugin", name="B", version="1",
                      type="provider")
    K.plugin_status(tmp_path, "boom.plugin", target="ENABLED")
    K.register_executor("boom.plugin", lambda i: {"ok": True, "result": "x"})
    try:
        r = K.execute_plugin(tmp_path, "boom.plugin", input={})
        assert "audit" in r
        assert r["audit"]["audited"] is False
        assert r["ok"] is True, "执行本身仍成功"
    finally:
        K.PROVIDER_EXECUTORS.pop("boom.plugin", None)


def test_register_returns_audit(tmp_path: Path, audit_down) -> None:
    r = K.register_plugin(tmp_path, plugin_id="boom.plugin", name="B", version="1",
                          type="tool")
    assert r["audit"]["audited"] is False
    assert r["plugin_id"] == "boom.plugin"


def test_unregister_returns_audit(tmp_path: Path, audit_down) -> None:
    r = K.register_plugin(tmp_path, plugin_id="boom.plugin", name="B", version="1",
                          type="tool")
    assert r["audit"]["audited"] is False
    r2 = K.unregister_plugin(tmp_path, "boom.plugin")
    assert r2["audit"]["audited"] is False


# ============================================================ P2: trace 顺序


def _last_trace(root: Path, pid: str) -> tuple[str, str]:
    xs = [e for e in _events(root, "PLUGIN_STATUS_CHANGED")
          if (e.get("metadata") or {}).get("plugin", {}).get("plugin_id") == pid]
    e = xs[-1]
    return e["trace_id"], e["metadata"].get("trace_source", "")


def test_trace_explicit_wins(tmp_path: Path) -> None:
    K.register_plugin(tmp_path, plugin_id="t.one", name="T", version="1", type="tool")
    K.plugin_status(tmp_path, "t.one", target="ENABLED",
                    context=_ctx(trace_id="EXPLICIT-1", request_id="REQ-1"))
    assert _last_trace(tmp_path, "t.one") == ("EXPLICIT-1", "explicit")


def test_trace_request_id_second(tmp_path: Path) -> None:
    K.register_plugin(tmp_path, plugin_id="t.two", name="T", version="1", type="tool")
    K.plugin_status(tmp_path, "t.two", target="ENABLED",
                    context=_ctx(request_id="REQ-2"))
    assert _last_trace(tmp_path, "t.two") == ("REQ-2", "request_id")


def test_trace_context_third(tmp_path: Path) -> None:
    from ai_factory_os.services.governance.audit import trace_context as TC

    K.register_plugin(tmp_path, plugin_id="t.three", name="T", version="1", type="tool")
    with TC.trace_context("CTX-9"):
        K.plugin_status(tmp_path, "t.three", target="ENABLED", context=_ctx())
    assert _last_trace(tmp_path, "t.three") == ("CTX-9", "trace_context")


def test_trace_never_uses_plugin_id(tmp_path: Path) -> None:
    """★ P2-2: 任何路径都禁止 plugin_id 冒充 trace_id。"""
    K.register_plugin(tmp_path, plugin_id="t.four", name="T", version="1", type="tool")
    K.plugin_status(tmp_path, "t.four", target="ENABLED", context=_ctx())
    tid, src = _last_trace(tmp_path, "t.four")
    assert tid != "t.four"
    assert src == "generated"
    assert tid


def test_trace_generated_is_unique_per_call(tmp_path: Path) -> None:
    """两次无上下文的调用不应共享同一 trace（否则又是假关联）。"""
    K.register_plugin(tmp_path, plugin_id="t.five", name="T", version="1", type="tool")
    K.plugin_status(tmp_path, "t.five", target="ENABLED")
    a, _ = _last_trace(tmp_path, "t.five")
    K.plugin_status(tmp_path, "t.five", target="DISABLED")
    b, _ = _last_trace(tmp_path, "t.five")
    assert a != b


def test_cli_style_trace_not_plugin_id(tmp_path: Path) -> None:
    """CLI 无 trace 上下文时，trace 也不得等于 plugin_id。"""
    K.register_plugin(tmp_path, plugin_id="cli.one", name="C", version="1", type="tool")
    K.plugin_status(tmp_path, "cli.one", target="ENABLED")
    tid, _ = _last_trace(tmp_path, "cli.one")
    assert tid != "cli.one"


# ============================================================ P2-3/4: actor_asserted


def test_default_downgrade_actor_asserted_false() -> None:
    """★ P2-3: 默认系统降级必须 actor_asserted=False。"""
    c = K.AuditContext(actor_type="user", actor_id="")
    assert c.actor_type == "system"
    assert c.actor_asserted is False


def test_no_actor_at_all_actor_asserted_false() -> None:
    c = K.AuditContext()
    assert c.actor_asserted is False


def test_explicit_system_allows_true() -> None:
    """★ P2-4: 只有显式构造的系统身份才允许 actor_asserted=True。"""
    s = K.AuditContext.system()
    assert s.actor_type == "system"
    assert s.actor_asserted is True


def test_invalid_actor_type_downgrades_false() -> None:
    b = K.AuditContext(actor_type="root", actor_id="x", actor_asserted=True)
    assert b.actor_type == "system"
    assert b.actor_asserted is False


def test_from_actor_system_string_not_user() -> None:
    c = K.AuditContext.from_actor("system")
    assert c.actor_type == "system"
    assert c.actor_id == "plugin_kernel"


# ============================================================ P3: 证据序列化


def test_evidence_has_no_object_address(tmp_path: Path) -> None:
    """★ P3: 落盘证据不得含 `<object at 0x...>`。"""
    K.register_plugin(tmp_path, plugin_id="p3.one", name="P", version="1", type="tool",
                      context=_ctx())
    ev = _events(tmp_path, "PLUGIN_REGISTERED")[0]
    blob = json.dumps(ev, ensure_ascii=False)
    assert "object at 0x" not in blob, blob[:400]
    assert "AuditContext object" not in blob


def test_evidence_context_is_dict(tmp_path: Path) -> None:
    K.register_plugin(tmp_path, plugin_id="p3.two", name="P", version="1", type="tool",
                      context=_ctx(actor_id="alice", project_id="proj-1"))
    ev = _events(tmp_path, "PLUGIN_REGISTERED")[0]
    ctx = (ev.get("evidence") or [{}])[0].get("context")
    assert isinstance(ctx, dict), ctx
    assert ctx["actor_id"] == "alice"
    assert ctx["project_id"] == "proj-1"


def test_evidence_serialization_is_stable(tmp_path: Path) -> None:
    """同一输入两次调用，证据结构应完全同形（不含地址/时间随机成分）。"""
    outs = []
    for _ in range(2):
        root = tmp_path / f"r{len(outs)}"
        K.register_plugin(root, plugin_id="p3.three", name="P", version="1",
                          type="tool",
                          context=_ctx(actor_id="bob", request_id="R"))
        ev = _events(root, "PLUGIN_REGISTERED")[0]
        outs.append((ev["evidence"][0]["context"], ev["actor_id"],
                     ev["metadata"]["trace_source"]))
    assert outs[0] == outs[1]


# ============================================================ 保留既有能力


def test_actor_distinction_preserved(api) -> None:
    """Alice / Bob 主体区分不得回退。"""
    c = api["client"]
    assert c.post("/api/v1/plugins/h.one/enable", headers=api["A"]).status_code == 200
    assert c.post("/api/v1/plugins/h.one/disable", headers=api["B"]).status_code == 200
    actors = [e["actor_id"] for e in _events(api["root"], "PLUGIN_STATUS_CHANGED")]
    assert actors == ["alice", "bob"]


def test_concurrency_preserved(tmp_path: Path) -> None:
    K.register_plugin(tmp_path, plugin_id="cc", name="C", version="1", type="tool")
    errs = []

    def _w(i: int) -> None:
        try:
            K.plugin_status(tmp_path, "cc",
                            target="ENABLED" if i % 2 else "DISABLED",
                            context=_ctx(actor_id=f"u{i}", request_id=f"rq{i}"))
        except Exception as exc:  # noqa: BLE001
            errs.append(exc)

    ts = [threading.Thread(target=_w, args=(i,)) for i in range(8)]
    for t in ts:
        t.start()
    for t in ts:
        t.join()
    assert errs == []
    sts = _events(tmp_path, "PLUGIN_STATUS_CHANGED")
    assert {e["actor_id"] for e in sts} == {f"u{i}" for i in range(8)}


def test_root_isolation_preserved(tmp_path: Path) -> None:
    a, b = tmp_path / "A", tmp_path / "B"
    for r, who in ((a, "alice"), (b, "bob")):
        K.register_plugin(r, plugin_id="same", name="S", version="1", type="tool")
        K.plugin_status(r, "same", target="ENABLED", context=_ctx(actor_id=who))
    assert _events(a, "PLUGIN_STATUS_CHANGED")[-1]["actor_id"] == "alice"
    assert _events(b, "PLUGIN_STATUS_CHANGED")[-1]["actor_id"] == "bob"


def test_rc01_disabled_guard_preserved(tmp_path: Path) -> None:
    """★ RC-01 DISABLED 执行守卫不得回退。"""
    K.register_plugin(tmp_path, plugin_id="g.one", name="G", version="1",
                      type="provider")
    K.register_executor("g.one", lambda i: {"ok": True})
    try:
        K.plugin_status(tmp_path, "g.one", target="ENABLED")
        K.plugin_status(tmp_path, "g.one", target="DISABLED")
        with pytest.raises((PermissionError, ValueError), match="未启用|DISABLED|disabled"):
            K.execute_plugin(tmp_path, "g.one", input={})
    finally:
        K.PROVIDER_EXECUTORS.pop("g.one", None)
