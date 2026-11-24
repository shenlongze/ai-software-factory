"""Plugin Kernel 专项测试（T2-A / P-078 / P-079 / P-080）。

## 为什么有这个文件

T1 报告指出 `scripts/` 下**没有任何 plugin kernel 专项测试**（P-078），
而本轮的排查又发现两个真实缺陷：

- **P-079** 只读命令写盘：`list_plugins` / `get_plugin` / `resolve_plugin` 都调
  `bootstrap()`，而 `bootstrap()` 无条件 `_save()` ⇒ 每次只读查询都重写
  `ops/plugins/plugins.json`（内容一样但 **mtime 变**），空 root 还会凭空建目录。
- **P-080** 审计从未写入：`_audit()` 用 `from .audit.audit_event import ...`
  解析到不存在的 `infrastructure/plugins/audit/` ⇒ ImportError 被
  `except Exception: pass` 吞掉 ⇒ 注册/启停**一条审计都没落过盘**。

## 测试纪律

- 每个用例用独立 `tmp_path`（真实临时目录，不 mock 文件系统）。
- 断言真实文件状态 / 真实 SHA / 真实 mtime / 真实异常类型。
- 绝不触碰生产 `~/.factory`。
"""

from __future__ import annotations

import hashlib
import json
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from ai_factory_os.infrastructure.plugins import kernel as K

# ------------------------------------------------------------------ helpers

def _reg(root: Path) -> Path:
    return root / "ops" / "plugins" / "plugins.json"


def _audit(root: Path) -> Path:
    return root / "audit" / "audit_events.json"


def _digest(p: Path) -> str:
    return hashlib.sha256(p.read_bytes()).hexdigest()


def _mtimes(root: Path) -> tuple[int | None, int | None]:
    r = _reg(root)
    a = _audit(root)
    return (r.stat().st_mtime_ns if r.exists() else None,
            a.stat().st_mtime_ns if a.exists() else None)


def _audit_events(root: Path) -> list[dict]:
    p = _audit(root)
    if not p.exists():
        return []
    d = json.loads(p.read_text(encoding="utf-8"))
    return d if isinstance(d, list) else (d.get("events") or [])


def _write_registry(root: Path, records: list[dict]) -> None:
    p = _reg(root)
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(json.dumps(records, ensure_ascii=False, indent=2), encoding="utf-8")


def _rec(pid: str, *, type: str = "tool", status: str = "REGISTERED",
         caps: list[str] | None = None, deps: list[str] | None = None,
         perms: list[str] | None = None) -> dict:
    return {"plugin_id": pid, "name": pid, "version": "1.0.0", "type": type,
            "vendor": "", "description": "", "capabilities": caps or [],
            "dependencies": deps or [], "permissions": perms or [],
            "configuration_schema": {}, "status": status, "health": "OK",
            "history": [], "created_at": "2026-01-01T00:00:00+00:00",
            "updated_at": "2026-01-01T00:00:00+00:00"}


# ================================================================== A. Registry


def test_empty_root_lists_builtin_view_without_writing(tmp_path: Path) -> None:
    """★ 空 root：能查到内置插件，但**不产生任何文件**（P-079 核心）。"""
    assert not (tmp_path / "ops").exists()
    got = K.list_plugins(tmp_path)
    assert len(got) == len(K.BUILTIN_PROVIDER_PLUGINS)
    assert {p["plugin_id"] for p in got} == set(K.BUILTIN_PROVIDER_PLUGINS)
    assert not (tmp_path / "ops").exists(), "只读查询不得创建 ops/"


def test_existing_registry_is_read(tmp_path: Path) -> None:
    _write_registry(tmp_path, [_rec("custom.a"), _rec("custom.b")])
    ids = {p["plugin_id"] for p in K.list_plugins(tmp_path)}
    assert {"custom.a", "custom.b"} <= ids


def test_registry_disk_record_wins_over_builtin(tmp_path: Path) -> None:
    """磁盘记录优先于内置定义（用户改过的 status 不能被 bootstrap 覆盖）。"""
    _write_registry(tmp_path, [_rec("provider.deepseek", type="provider",
                                    status="DISABLED")])
    p = K.get_plugin(tmp_path, "provider.deepseek")
    assert p is not None and p["status"] == "DISABLED"


def test_duplicate_register_raises(tmp_path: Path) -> None:
    K.register_plugin(tmp_path, plugin_id="dup.one", name="D", version="1",
                      type="tool")
    with pytest.raises(ValueError, match="已存在"):
        K.register_plugin(tmp_path, plugin_id="dup.one", name="D", version="1",
                          type="tool")


def test_register_unknown_type_raises(tmp_path: Path) -> None:
    with pytest.raises(ValueError, match="未知 plugin type"):
        K.register_plugin(tmp_path, plugin_id="x", name="X", version="1",
                          type="not-a-type")


def test_unregister_removes_record(tmp_path: Path) -> None:
    K.register_plugin(tmp_path, plugin_id="gone.one", name="G", version="1",
                      type="tool")
    K.unregister_plugin(tmp_path, "gone.one")
    assert K.get_plugin(tmp_path, "gone.one") is None


def test_unregister_enabled_raises(tmp_path: Path) -> None:
    K.register_plugin(tmp_path, plugin_id="busy.one", name="B", version="1",
                      type="tool")
    K.plugin_status(tmp_path, "busy.one", target="ENABLED")
    with pytest.raises(ValueError, match="启用中不可注销"):
        K.unregister_plugin(tmp_path, "busy.one")


def test_unregister_missing_raises(tmp_path: Path) -> None:
    with pytest.raises(ValueError, match="不存在"):
        K.unregister_plugin(tmp_path, "nope")


def test_corrupt_registry_raises_not_silently_empty(tmp_path: Path) -> None:
    """★ 损坏的注册表必须报错，不能伪装成"空"（否则会看起来像没插件）。"""
    p = _reg(tmp_path)
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text("{ this is not json", encoding="utf-8")
    with pytest.raises(ValueError, match="损坏"):
        K.list_plugins(tmp_path)


def test_registry_wrong_shape_raises(tmp_path: Path) -> None:
    p = _reg(tmp_path)
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text('{"not": "a list"}', encoding="utf-8")
    with pytest.raises(ValueError, match="顶层应是数组"):
        K.list_plugins(tmp_path)


def test_registry_record_without_id_raises(tmp_path: Path) -> None:
    _write_registry(tmp_path, [{"name": "no id"}])
    with pytest.raises(ValueError, match="缺 plugin_id"):
        K.list_plugins(tmp_path)


# ================================================================== B. Manifest


def test_scan_without_manifest_dir_creates_nothing(tmp_path: Path) -> None:
    """★ 投放目录不存在 ⇒ 返回空结果，**不创建目录**。"""
    out = K.scan_manifests(tmp_path)
    assert out == {"registered": [], "skipped": [], "errors": []}
    assert not (tmp_path / "ops").exists()


def test_scan_valid_manifest_registers(tmp_path: Path) -> None:
    d = K.ensure_manifest_dir(tmp_path)
    (d / "p1.json").write_text(json.dumps(
        {"plugin_id": "from.manifest", "type": "tool",
         "capabilities": ["does.thing"]}), encoding="utf-8")
    out = K.scan_manifests(tmp_path)
    assert out["registered"] == ["from.manifest"]
    assert out["errors"] == []
    assert K.get_plugin(tmp_path, "from.manifest") is not None


def test_scan_is_idempotent(tmp_path: Path) -> None:
    d = K.ensure_manifest_dir(tmp_path)
    (d / "p1.json").write_text(json.dumps(
        {"plugin_id": "idem.one", "type": "tool"}), encoding="utf-8")
    first = K.scan_manifests(tmp_path)
    second = K.scan_manifests(tmp_path)
    assert first["registered"] == ["idem.one"]
    assert second["registered"] == []
    assert second["skipped"] == ["idem.one"]


def test_scan_bad_json_reports_error(tmp_path: Path) -> None:
    d = K.ensure_manifest_dir(tmp_path)
    (d / "bad.json").write_text("{oops", encoding="utf-8")
    out = K.scan_manifests(tmp_path)
    assert out["registered"] == []
    assert any("JSON" in e for e in out["errors"])


def test_scan_missing_required_fields_reports_error(tmp_path: Path) -> None:
    d = K.ensure_manifest_dir(tmp_path)
    (d / "nofields.json").write_text(json.dumps({"name": "x"}), encoding="utf-8")
    out = K.scan_manifests(tmp_path)
    assert any("缺必填字段" in e for e in out["errors"])


def test_scan_unknown_type_reports_error(tmp_path: Path) -> None:
    d = K.ensure_manifest_dir(tmp_path)
    (d / "badtype.json").write_text(json.dumps(
        {"plugin_id": "z", "type": "not-real"}), encoding="utf-8")
    out = K.scan_manifests(tmp_path)
    assert any("未知 type" in e for e in out["errors"])


def test_scan_duplicate_plugin_id_between_two_files_skips_second(tmp_path: Path) -> None:
    d = K.ensure_manifest_dir(tmp_path)
    (d / "a.json").write_text(json.dumps({"plugin_id": "same.id", "type": "tool"}),
                              encoding="utf-8")
    (d / "b.json").write_text(json.dumps({"plugin_id": "same.id", "type": "tool"}),
                              encoding="utf-8")
    out = K.scan_manifests(tmp_path)
    assert out["registered"] == ["same.id"]
    assert "same.id" in out["skipped"]


# ================================================================== C. Resolver


def test_resolve_by_capability(tmp_path: Path) -> None:
    r = K.resolve_plugin(tmp_path, required_capability="llm.complete")
    assert r["resolved"] is True
    assert r["plugin_id"] == "provider.deepseek"


def test_resolve_miss_returns_not_resolved(tmp_path: Path) -> None:
    r = K.resolve_plugin(tmp_path, required_capability="no.such.cap")
    assert r["resolved"] is False
    assert "无 ENABLED plugin" in r["reason"]


def test_resolve_filters_by_type(tmp_path: Path) -> None:
    r = K.resolve_plugin(tmp_path, required_capability="llm.complete", type="executor")
    assert r["resolved"] is False


def test_resolve_skips_disabled_plugin(tmp_path: Path) -> None:
    """★ 禁用插件不得被选中。"""
    _write_registry(tmp_path, [_rec("only.one", status="DISABLED",
                                    caps=["solo.cap"])])
    r = K.resolve_plugin(tmp_path, required_capability="solo.cap")
    assert r["resolved"] is False


def test_resolve_skips_self_elevate_permission(tmp_path: Path) -> None:
    """★ 带 self_elevate 权限的插件不参与解析。"""
    _write_registry(tmp_path, [_rec("evil.one", status="ENABLED",
                                    caps=["evil.cap"], perms=["self_elevate"])])
    r = K.resolve_plugin(tmp_path, required_capability="evil.cap")
    assert r["resolved"] is False
    assert "permission" in r["reason"]


# ================================================================== D. Lifecycle


def test_lifecycle_legal_transition(tmp_path: Path) -> None:
    K.register_plugin(tmp_path, plugin_id="lc.one", name="L", version="1", type="tool")
    p = K.plugin_status(tmp_path, "lc.one", target="ENABLED")
    assert p["status"] == "ENABLED"
    assert p["history"][-1]["to"] == "ENABLED"


def test_lifecycle_illegal_transition_raises(tmp_path: Path) -> None:
    K.register_plugin(tmp_path, plugin_id="lc.two", name="L", version="1", type="tool")
    # REGISTERED → ENABLED 后不能再回 REGISTERED（状态机只允许前进）
    K.plugin_status(tmp_path, "lc.two", target="ENABLED")
    with pytest.raises(ValueError, match="非法状态迁移"):
        K.plugin_status(tmp_path, "lc.two", target="REGISTERED")


def test_lifecycle_unknown_state_raises(tmp_path: Path) -> None:
    K.register_plugin(tmp_path, plugin_id="lc.three", name="L", version="1", type="tool")
    with pytest.raises(ValueError, match="未知状态"):
        K.plugin_status(tmp_path, "lc.three", target="NOPE")


def test_lifecycle_repeat_enable_is_idempotent(tmp_path: Path) -> None:
    K.register_plugin(tmp_path, plugin_id="lc.four", name="L", version="1", type="tool")
    K.plugin_status(tmp_path, "lc.four", target="ENABLED")
    p = K.plugin_status(tmp_path, "lc.four", target="ENABLED")
    assert p["status"] == "ENABLED"


def test_lifecycle_illegal_leaves_state_unchanged(tmp_path: Path) -> None:
    """★ 非法迁移必须在**改状态之前**失败。"""
    K.register_plugin(tmp_path, plugin_id="lc.five", name="L", version="1", type="tool")
    K.plugin_status(tmp_path, "lc.five", target="ENABLED")
    before = K.get_plugin(tmp_path, "lc.five")["status"]
    with pytest.raises(ValueError):
        K.plugin_status(tmp_path, "lc.five", target="DISCOVERED")
    assert K.get_plugin(tmp_path, "lc.five")["status"] == before


def test_lifecycle_history_accumulates(tmp_path: Path) -> None:
    K.register_plugin(tmp_path, plugin_id="lc.six", name="L", version="1", type="tool")
    K.plugin_status(tmp_path, "lc.six", target="ENABLED")
    K.plugin_status(tmp_path, "lc.six", target="DISABLED")
    p = K.get_plugin(tmp_path, "lc.six")
    seq = [h["to"] for h in p["history"]]
    assert seq == ["REGISTERED", "ENABLED", "DISABLED"]


def test_lifecycle_missing_plugin_raises(tmp_path: Path) -> None:
    with pytest.raises(ValueError, match="不存在"):
        K.plugin_status(tmp_path, "ghost", target="ENABLED")


# ================================================================== E. Health


def test_health_registered_is_not_healthy(tmp_path: Path) -> None:
    """★ RC-02: REGISTERED 绝不等于 HEALTHY。

    原断言是 `health == "OK"`（"tool 类型无需执行器"）—— 那正是假阳性：
    只凭类型名就报健康，既不看生命周期也不看能否执行。
    """
    K.register_plugin(tmp_path, plugin_id="h.one", name="H", version="1", type="tool")
    h = K.plugin_health(tmp_path, "h.one")
    assert h["health"] != "OK", "REGISTERED 不得报 OK"
    assert h["health"] == "NOT_RUNNING"
    assert h["status"] == "REGISTERED"
    assert h["enabled"] is False
    assert h["dependencies_ok"] is True


def test_health_no_executor_for_provider_without_executor(tmp_path: Path) -> None:
    """内建 provider 未注册执行器 ⇒ 不是 OK。

    状态为 REGISTERED ⇒ NOT_RUNNING（未启用优先于无执行器）。
    启用后无执行器 ⇒ NOT_SUPPORTED（见下一条）。
    """
    h = K.plugin_health(tmp_path, "provider.ollama")
    assert h["health"] != "OK"
    assert h["executor"] == "NONE"


def test_health_reports_ok_when_executor_registered(tmp_path: Path) -> None:
    """仅有执行器还不够 —— 还必须 ENABLED 才可能是 OK。"""
    K.register_plugin(tmp_path, plugin_id="h.exec", name="E", version="1",
                      type="provider")
    K.register_executor("h.exec", lambda inp: {"ok": True, "result": "x"})
    try:
        # 有执行器但未启用 ⇒ 仍不是 OK
        assert K.plugin_health(tmp_path, "h.exec")["health"] == "NOT_RUNNING"

        K.plugin_status(tmp_path, "h.exec", target="ENABLED")
        assert K.plugin_health(tmp_path, "h.exec")["health"] == "OK"
    finally:
        K.PROVIDER_EXECUTORS.pop("h.exec", None)


def test_health_missing_dependency(tmp_path: Path) -> None:
    """★ 依赖不存在 ⇒ dependencies_ok False。"""
    _write_registry(tmp_path, [_rec("needs.ghost", deps=["ghost.dep"])])
    h = K.plugin_health(tmp_path, "needs.ghost")
    assert h["dependencies_ok"] is False


def test_health_satisfied_dependency(tmp_path: Path) -> None:
    _write_registry(tmp_path, [_rec("dep.a"), _rec("needs.a", deps=["dep.a"])])
    h = K.plugin_health(tmp_path, "needs.a")
    assert h["dependencies_ok"] is True


def test_health_missing_plugin_raises(tmp_path: Path) -> None:
    with pytest.raises(ValueError, match="不存在"):
        K.plugin_health(tmp_path, "nobody")


# ================================================================== F. Audit


def test_register_writes_audit(tmp_path: Path) -> None:
    """★ P-080: 注册必须落一条审计（修复前一条都没有）。"""
    K.register_plugin(tmp_path, plugin_id="au.one", name="A", version="1", type="tool")
    evs = _audit_events(tmp_path)
    assert any(e.get("event_type") == "PLUGIN_REGISTERED" for e in evs)


def test_status_change_writes_audit(tmp_path: Path) -> None:
    K.register_plugin(tmp_path, plugin_id="au.two", name="A", version="1", type="tool")
    K.plugin_status(tmp_path, "au.two", target="ENABLED")
    evs = _audit_events(tmp_path)
    assert any(e.get("event_type") == "PLUGIN_STATUS_CHANGED" for e in evs)


def test_audit_record_has_required_fields(tmp_path: Path) -> None:
    K.register_plugin(tmp_path, plugin_id="au.three", name="A", version="1", type="tool")
    ev = [e for e in _audit_events(tmp_path)
          if e.get("event_type") == "PLUGIN_REGISTERED"][-1]
    for key in ("event_type", "actor_id", "action", "source", "trace_id"):
        assert ev.get(key), f"审计缺字段 {key}"


def test_readonly_operations_write_no_audit(tmp_path: Path) -> None:
    """★ 只读查询不得产生审计事件。"""
    K.register_plugin(tmp_path, plugin_id="au.four", name="A", version="1", type="tool")
    before = len(_audit_events(tmp_path))
    K.list_plugins(tmp_path)
    K.get_plugin(tmp_path, "au.four")
    K.resolve_plugin(tmp_path, required_capability="llm.complete")
    K.plugin_health(tmp_path, "au.four")
    assert len(_audit_events(tmp_path)) == before


# ================================================================== G. Read-only safety


def test_list_does_not_create_dir(tmp_path: Path) -> None:
    K.list_plugins(tmp_path)
    assert not (tmp_path / "ops").exists()


def test_get_does_not_create_dir(tmp_path: Path) -> None:
    K.get_plugin(tmp_path, "provider.deepseek")
    assert not (tmp_path / "ops").exists()


def test_resolve_does_not_create_dir(tmp_path: Path) -> None:
    K.resolve_plugin(tmp_path, required_capability="llm.complete")
    assert not (tmp_path / "ops").exists()


def test_health_does_not_create_dir(tmp_path: Path) -> None:
    K.plugin_health(tmp_path, "provider.deepseek")
    assert not (tmp_path / "ops").exists()


def test_repeated_list_keeps_sha_and_mtime(tmp_path: Path) -> None:
    """★ P-079 核心：重复 list 不得改变文件内容或 mtime。"""
    K.register_plugin(tmp_path, plugin_id="ro.one", name="R", version="1", type="tool")
    reg = _reg(tmp_path)
    sha0, mt0 = _digest(reg), reg.stat().st_mtime_ns
    for _ in range(3):
        K.list_plugins(tmp_path)
    assert _digest(reg) == sha0
    assert reg.stat().st_mtime_ns == mt0


def test_mixed_readonly_keeps_sha_and_mtime(tmp_path: Path) -> None:
    K.register_plugin(tmp_path, plugin_id="ro.two", name="R", version="1", type="tool")
    reg = _reg(tmp_path)
    sha0, mt0 = _digest(reg), reg.stat().st_mtime_ns
    K.list_plugins(tmp_path)
    K.get_plugin(tmp_path, "ro.two")
    K.resolve_plugin(tmp_path, required_capability="llm.complete")
    K.plugin_health(tmp_path, "ro.two")
    assert _digest(reg) == sha0
    assert reg.stat().st_mtime_ns == mt0


def test_write_operation_does_change_mtime(tmp_path: Path) -> None:
    """反向：写操作**应该**改文件（证明上面的断言不是因为文件只读）。"""
    K.register_plugin(tmp_path, plugin_id="rw.one", name="R", version="1", type="tool")
    reg = _reg(tmp_path)
    mt0 = reg.stat().st_mtime_ns
    import time
    time.sleep(0.01)
    K.plugin_status(tmp_path, "rw.one", target="ENABLED")
    assert reg.stat().st_mtime_ns != mt0


# ================================================================== H. Isolation


def test_tests_never_touch_production_root(tmp_path: Path) -> None:
    """本测试只操作 tmp_path；生产 root 路径不应出现在任何写入里。"""
    assert "shenl/.factory" not in str(tmp_path)
    K.register_plugin(tmp_path, plugin_id="iso.one", name="I", version="1", type="tool")
    assert _reg(tmp_path).exists()


def test_custom_root_isolated_from_other_root(tmp_path: Path) -> None:
    """两个 root 互不影响（多 root 隔离）。"""
    a = tmp_path / "a"
    b = tmp_path / "b"
    a.mkdir()
    b.mkdir()
    K.register_plugin(a, plugin_id="only.in.a", name="A", version="1", type="tool")
    assert K.get_plugin(a, "only.in.a") is not None
    assert K.get_plugin(b, "only.in.a") is None


def test_execute_requires_enabled(tmp_path: Path) -> None:
    """未启用插件不得执行。"""
    K.register_plugin(tmp_path, plugin_id="ex.one", name="E", version="1", type="tool")
    with pytest.raises(PermissionError, match="未启用"):
        K.execute_plugin(tmp_path, "ex.one", input={})


def test_execute_without_executor_raises(tmp_path: Path) -> None:
    K.register_plugin(tmp_path, plugin_id="ex.two", name="E", version="1", type="tool")
    K.plugin_status(tmp_path, "ex.two", target="ENABLED")
    with pytest.raises(ValueError, match="无执行器"):
        K.execute_plugin(tmp_path, "ex.two", input={})


def test_execute_rejects_self_elevate(tmp_path: Path) -> None:
    K.register_plugin(tmp_path, plugin_id="ex.evil", name="E", version="1", type="tool",
                      permissions=["self_elevate"])
    K.plugin_status(tmp_path, "ex.evil", target="ENABLED")
    K.register_executor("ex.evil", lambda inp: {"ok": True})
    try:
        with pytest.raises(PermissionError, match="自提升"):
            K.execute_plugin(tmp_path, "ex.evil", input={})
    finally:
        K.PROVIDER_EXECUTORS.pop("ex.evil", None)
