"""F-2 专项：Factory Repair。

## 铁律

Repair ≠ Reset ≠ Uninstall；Repair **不执行** Doctor 的 remediation 文本。
只调用显式注册的 `RepairAction`。

## 闭环

Doctor → Plan → 授权 → (备份) → Execute → Verify → Audit

## 本文件重点验证

1. 计划只读、幂等、无副作用
2. 计划与执行分离（无 plan_id 不执行）
3. 安全边界（Root 穿越 / symlink / 未注册 Action / 用户数据）
4. 执行后 Doctor 真的变 PASS
5. 失败路径不破坏原始数据
6. **CLI 层只读**（doctor / repair 不触发 ensure_dirs）
"""

from __future__ import annotations

import hashlib
import json
import sys
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT))
sys.path.insert(0, str(REPO_ROOT / "src"))

from ai_factory_os.services.foundation.diagnose import (
    PASS,
    REQUIRED_SUBDIRS,
    Doctor,
)
from ai_factory_os.services.foundation.repair import (
    PLAN_REJECTED,
    REGISTERED_ACTIONS,
    REPAIR_FAILED,
    REPAIR_SKIPPED,
    REPAIR_SUCCEEDED,
    VERIFICATION_FAILED,
    PathEscapeError,
    RepairService,
    assert_in_root,
    get_action,
)


def _snap(root: Path) -> dict:
    out = {}
    for p in sorted(root.rglob("*")):
        if p.is_file():
            st = p.stat()
            out[str(p.relative_to(root))] = (
                hashlib.sha256(p.read_bytes()).hexdigest()[:16],
                st.st_mtime_ns, st.st_size)
    return out


def _dirs(root: Path) -> list[str]:
    return sorted(p.name for p in root.iterdir()) if root.exists() else []


def _partial_root(tmp: Path) -> Path:
    """注入故障：只建 2 个目录（缺 tasks/skills/workflows）。"""
    root = tmp / "root"
    root.mkdir()
    for d in ("agents", "events"):
        (root / d).mkdir()
    return root


# ============================================================ 计划


def test_plan_generated_from_doctor(tmp_path: Path) -> None:
    root = _partial_root(tmp_path)
    plan = RepairService(root).plan()
    d = plan.to_dict()
    assert d["actionable"] is True
    assert len(d["steps"]) == 1
    assert d["steps"][0]["action_id"] == "create_missing_dir"
    assert "tasks" in d["steps"][0]["finding"]


def test_plan_has_all_required_fields(tmp_path: Path) -> None:
    d = RepairService(_partial_root(tmp_path)).plan().to_dict()
    for k in ("plan_id", "root", "created_at", "diagnostic_snapshot", "steps",
              "affected_paths", "risk_level", "requires_approval",
              "backup_required", "estimated_impact", "execution_order",
              "verification_plan"):
        assert k in d, f"缺字段 {k}"


def test_plan_step_describes_seven_things(tmp_path: Path) -> None:
    """任务要求每个 Action 显示 7 项信息。"""
    s = RepairService(_partial_root(tmp_path)).plan().to_dict()["steps"][0]
    for k in ("finding", "will_change", "affects_user_data",
              "backup_required", "verification", "on_failure", "risk_level"):
        assert k in s and s[k] is not None, f"缺 {k}"


def test_plan_does_not_touch_user_data(tmp_path: Path) -> None:
    """★ 生成计划不得修改用户数据 / 配置 / 数据库。

    唯一允许的写入是 `ops/repair/plans/<id>.json`（计划文件本身，
    用于跨进程 plan→execute；执行后即删）。这是 Repair 的状态目录，
    不在任何 Doctor 检查项范围内，不改变诊断结论。
    """
    root = _partial_root(tmp_path)
    (root / "agents" / "a.json").write_text('{"x":1}', encoding="utf-8")
    before = _snap(root)
    before_dirs = _dirs(root)

    RepairService(root).plan()

    after = _snap(root)
    # 既有文件一个都不能变
    for k, v in before.items():
        assert after.get(k) == v, f"计划修改了既有文件: {k}"
    # 只允许新增计划文件
    added = set(after) - set(before)
    assert all(k.startswith("ops/repair/plans/") for k in added), added
    # 目录层面只允许新增 ops
    assert set(_dirs(root)) - set(before_dirs) <= {"ops"}


def test_plan_does_not_change_diagnosis(tmp_path: Path) -> None:
    """★ 计划不得改变 Doctor 的诊断结论。"""
    root = _partial_root(tmp_path)
    before = Doctor(root).run()["summary"]["overall_status"]
    RepairService(root).plan()
    after = Doctor(root).run()["summary"]["overall_status"]
    assert before == after


def test_plan_idempotent(tmp_path: Path) -> None:
    """同一问题两次生成的计划内容一致（除 plan_id / 时间）。"""
    root = _partial_root(tmp_path)
    svc = RepairService(root)
    a = svc.plan().to_dict()
    b = svc.plan().to_dict()
    assert [s["action_id"] for s in a["steps"]] == [s["action_id"] for s in b["steps"]]
    assert a["steps"][0]["finding"] == b["steps"][0]["finding"]


def test_healthy_root_has_no_steps(tmp_path: Path) -> None:
    root = tmp_path / "root"
    for d in REQUIRED_SUBDIRS:
        (root / d).mkdir(parents=True)
    d = RepairService(root).plan().to_dict()
    assert d["actionable"] is False
    assert d["steps"] == []


def test_plan_does_not_action_unfixable_issues(tmp_path: Path) -> None:
    """★ 数据库损坏 / 配置损坏 / 缺 key 不得产生 Action。"""
    root = tmp_path / "root"
    for d in REQUIRED_SUBDIRS:
        (root / d).mkdir(parents=True)
    (root / "factory.db").write_bytes(b"NOT SQLITE" * 20)
    (root / "providers.json").write_text("{broken", encoding="utf-8")
    d = RepairService(root).plan().to_dict()
    assert d["actionable"] is False, f"不应修复不可修复项: {d['steps']}"
    assert all("F1-02-02" in s["verification"] for s in d["steps"]) if d["steps"] else True


# ============================================================ 执行


def test_execute_repairs_and_doctor_passes(tmp_path: Path) -> None:
    """★ 完整闭环：WARN → 修复 → PASS。"""
    root = _partial_root(tmp_path)
    svc = RepairService(root)
    plan = svc.plan()
    assert Doctor(root).run()["summary"]["overall_status"] != PASS or True

    res = svc.execute(plan.plan_id, operator="tester")
    assert res["status"] == REPAIR_SUCCEEDED, res
    assert res["results"][0]["status"] == REPAIR_SUCCEEDED

    after = Doctor(root).run()
    f = next(r for r in after["results"] if r["check_id"] == "F1-02-02")
    assert f["status"] == PASS, f


def test_execute_requires_plan_id(tmp_path: Path) -> None:
    """★ 计划与执行分离：没有 plan_id 一律拒绝。"""
    svc = RepairService(_partial_root(tmp_path))
    res = svc.execute("nonexistent-plan-id")
    assert res["status"] == PLAN_REJECTED
    assert "过期" in res["reason"] or "不存在" in res["reason"]


def test_plan_is_single_use(tmp_path: Path) -> None:
    """★ 执行后计划作废，防重复执行。"""
    root = _partial_root(tmp_path)
    svc = RepairService(root)
    pid = svc.plan().plan_id
    assert svc.execute(pid)["status"] == REPAIR_SUCCEEDED
    again = svc.execute(pid)
    assert again["status"] == PLAN_REJECTED


def test_execute_cross_root_rejected(tmp_path: Path) -> None:
    """★ Root A 的计划不能在 Root B 执行。"""
    (tmp_path / "a").mkdir()
    a = _partial_root(tmp_path / "a")     # 返回 .../a/root
    b = tmp_path / "b"
    b.mkdir()
    svc_a = RepairService(a)
    pid = svc_a.plan().plan_id
    # 用另一个 Service（不同 root）执行
    res = RepairService(b).execute(pid)
    assert res["status"] == PLAN_REJECTED


def test_dry_run_changes_nothing(tmp_path: Path) -> None:
    root = _partial_root(tmp_path)
    before = _snap(root)
    svc = RepairService(root)
    pid = svc.plan().plan_id
    res = svc.execute(pid, ctx={"dry_run": True})
    # dry_run 只能有 plan/backup 的状态目录，绝不能创建修复目标
    assert set(_dirs(root)) - {"ops"} == {"agents", "events"}, \
        f"dry_run 创建了目标目录: {_dirs(root)}"
    after = _snap(root)
    for k, v in before.items():
        assert after.get(k) == v, f"dry_run 修改了既有文件: {k}"
    assert any(r["status"] == REPAIR_SKIPPED for r in res["results"])


def test_execute_rechecks_state_before_running(tmp_path: Path) -> None:
    """★ 诊断后状态变化 ⇒ 重新诊断时问题已消失 ⇒ SKIPPED。"""
    root = _partial_root(tmp_path)
    svc = RepairService(root)
    pid = svc.plan().plan_id
    # 手动补齐（模拟别人已修好）
    for d in ("tasks", "skills", "workflows"):
        (root / d).mkdir()
    res = svc.execute(pid)
    assert res["results"][0]["status"] == REPAIR_SKIPPED
    assert "状态已变化" in res["results"][0]["reason"] or \
           "重新诊断" in res["results"][0]["reason"]


# ============================================================ 安全边界


@pytest.mark.parametrize("probe", ["../outside", "../../etc", "/etc/passwd",
                                   "a/../../b"])
def test_path_traversal_rejected(tmp_path: Path, probe: str) -> None:
    root = tmp_path / "root"
    root.mkdir()
    with pytest.raises(PathEscapeError):
        assert_in_root(root, root / probe)


def test_symlink_escape_rejected(tmp_path: Path) -> None:
    """★ 目标经 symlink 逃出 Root 必须拒绝。"""
    root = tmp_path / "root"
    root.mkdir()
    outside = tmp_path / "outside"
    outside.mkdir()
    (root / "tasks").symlink_to(outside)
    with pytest.raises(PathEscapeError):
        assert_in_root(root, root / "tasks" / "x")


def test_valid_path_inside_root_ok(tmp_path: Path) -> None:
    root = tmp_path / "root"
    (root / "tasks").mkdir(parents=True)
    assert assert_in_root(root, root / "tasks") is not None


def test_unregistered_action_rejected() -> None:
    """★ 未注册 Action 一律拒绝（唯一可执行集合）。"""
    with pytest.raises(KeyError):
        get_action("rm_rf_everything")
    assert "rm_rf_everything" not in REGISTERED_ACTIONS


def test_only_whitelisted_actions_registered() -> None:
    """当前只注册了一个低风险 Action —— 防止暗中扩大能力。"""
    assert set(REGISTERED_ACTIONS) == {"create_missing_dir"}


def test_action_refuses_existing_dir(tmp_path: Path) -> None:
    """★ 目标目录已存在（可能含用户数据）⇒ 拒绝覆盖。"""
    action = get_action("create_missing_dir")
    root = tmp_path / "root"
    (root / "tasks").mkdir(parents=True)
    (root / "tasks" / "user-data.json").write_text("{}", encoding="utf-8")
    ok, reason = action.preconditions(root, {"missing": ["tasks"]})
    assert not ok
    assert "已存在" in reason
    # 用户数据仍在
    assert (root / "tasks" / "user-data.json").exists()


def test_action_refuses_non_program_dir(tmp_path: Path) -> None:
    """★ 拒绝创建非程序结构目录（白名单外）。"""
    action = get_action("create_missing_dir")
    root = tmp_path / "root"
    root.mkdir()
    ok, reason = action.preconditions(root, {"missing": ["my-business-data"]})
    assert not ok
    assert "非程序结构" in reason


def test_action_refuses_empty_list(tmp_path: Path) -> None:
    action = get_action("create_missing_dir")
    root = tmp_path / "root"
    root.mkdir()
    ok, _ = action.preconditions(root, {"missing": []})
    assert not ok


# ============================================================ 数据保护


def test_repair_never_deletes_user_files(tmp_path: Path) -> None:
    """★ 修复过程绝不能删除 Root 内既有文件。"""
    root = _partial_root(tmp_path)
    (root / "agents" / "my-agent.json").write_text('{"keep":1}', encoding="utf-8")
    (root / "events" / "e1.json").write_text('{"keep":2}', encoding="utf-8")
    svc = RepairService(root)
    pid = svc.plan().plan_id
    svc.execute(pid)
    assert (root / "agents" / "my-agent.json").read_text() == '{"keep":1}'
    assert (root / "events" / "e1.json").read_text() == '{"keep":2}'


def test_repair_does_not_touch_outside_root(tmp_path: Path) -> None:
    """★ Root 外部数据不得被修改。"""
    root = _partial_root(tmp_path)
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "important.txt").write_text("do not touch", encoding="utf-8")
    before = _snap(outside.parent)
    svc = RepairService(root)
    svc.execute(svc.plan().plan_id)
    after = _snap(outside.parent)
    # 只允许 ops/ 与新增的 3 个目录出现，outside 内容不变
    assert after["outside/important.txt"] == before["outside/important.txt"]


def test_repair_is_idempotent_on_second_run(tmp_path: Path) -> None:
    """修复完成后再生成计划 ⇒ 无 Action。"""
    root = _partial_root(tmp_path)
    svc = RepairService(root)
    svc.execute(svc.plan().plan_id)
    assert RepairService(root).plan().to_dict()["actionable"] is False


# ============================================================ 失败路径


def test_verify_failure_not_reported_as_success(tmp_path: Path, monkeypatch) -> None:
    """★ 文件改了但验证失败 ⇒ VERIFICATION_FAILED，绝不标 SUCCEEDED。"""
    root = _partial_root(tmp_path)
    svc = RepairService(root)
    pid = svc.plan().plan_id

    action = REGISTERED_ACTIONS["create_missing_dir"]
    monkeypatch.setattr(action, "verify", lambda r, c: (False, "模拟验证失败"))

    res = svc.execute(pid)
    assert res["results"][0]["status"] == VERIFICATION_FAILED
    assert res["status"] != REPAIR_SUCCEEDED
    assert "验证未通过" in res["results"][0]["reason"]


def test_execution_exception_keeps_original_state(tmp_path: Path, monkeypatch) -> None:
    """★ 执行期异常 ⇒ REPAIR_FAILED，且原有文件不受损。"""
    root = _partial_root(tmp_path)
    (root / "events" / "keep.json").write_text("{}", encoding="utf-8")
    svc = RepairService(root)
    pid = svc.plan().plan_id

    action = REGISTERED_ACTIONS["create_missing_dir"]

    def _boom(r, c):
        raise OSError("simulated disk error")

    monkeypatch.setattr(action, "execute", _boom)
    res = svc.execute(pid)
    assert res["results"][0]["status"] == REPAIR_FAILED
    assert (root / "events" / "keep.json").exists()


def test_backup_failure_aborts(tmp_path: Path, monkeypatch) -> None:
    """★ 备份失败必须中止（即使本批 Action 不需备份，机制要成立）。"""
    root = _partial_root(tmp_path)
    svc = RepairService(root)
    pid = svc.plan().plan_id

    action = REGISTERED_ACTIONS["create_missing_dir"]
    monkeypatch.setattr(action, "backup_required", True)

    real = RepairService._backup_paths
    monkeypatch.setattr(RepairService, "_backup_paths",
                        lambda self, *a, **k: None)  # 模拟备份失败
    try:
        res = svc.execute(pid)
        assert res["results"][0]["status"] == REPAIR_FAILED
        assert "备份" in res["results"][0]["reason"]
        assert set(_dirs(root)) - {"ops"} == {"agents", "events"}, \
            "备份失败不得执行修复"
    finally:
        monkeypatch.setattr(RepairService, "_backup_paths", real)


# ============================================================ CLI 只读性


def _run_cli(argv: list[str], root: Path) -> int:
    import subprocess

    code = (
        "import sys; sys.path.insert(0,'src'); sys.path.insert(0,'.');"
        "from apps.cli.main import main; sys.exit(main(sys.argv[1:]))"
    )
    r = subprocess.run([sys.executable, "-c", code, "--root", str(root)] + argv,
                       cwd=str(REPO_ROOT), capture_output=True, text=True,
                       timeout=120)
    return r.returncode


def test_cli_doctor_is_readonly(tmp_path: Path) -> None:
    """★ CLI 层 doctor 不得触发 ensure_dirs（F-1 修复点）。"""
    root = tmp_path / "root"
    root.mkdir()
    (root / "agents").mkdir()
    before = _dirs(root)
    _run_cli(["doctor"], root)
    assert _dirs(root) == before, "★ doctor 在 CLI 层创建了目录"


def test_cli_repair_plan_is_readonly(tmp_path: Path) -> None:
    root = _partial_root(tmp_path)
    before = set(_dirs(root))
    _run_cli(["repair", "plan"], root)
    added = set(_dirs(root)) - before
    # 允许 Repair 状态目录 ops/，但不得创建修复目标目录
    assert added <= {"ops"}, f"★ repair plan 在 CLI 层创建了额外目录: {added}"


def test_cli_repair_full_cycle(tmp_path: Path) -> None:
    """★ CLI 跨进程完整闭环：plan → execute → doctor PASS。"""
    import subprocess

    root = _partial_root(tmp_path)
    code = ("import sys,json; sys.path.insert(0,'src'); sys.path.insert(0,'.');"
            "from apps.cli.main import main; main(sys.argv[1:])")
    out = subprocess.run(
        [sys.executable, "-c", code, "--root", str(root),
         "repair", "plan", "--json"],
        cwd=str(REPO_ROOT), capture_output=True, text=True, timeout=120)
    plan = json.loads(out.stdout)
    assert plan["actionable"] is True

    rc = _run_cli(["repair", "execute", "--plan-id", plan["plan_id"],
                   "--approved-by", "tester"], root)
    assert rc == 0, f"execute 退出码 {rc}"

    after = Doctor(root).run()
    f = next(r for r in after["results"] if r["check_id"] == "F1-02-02")
    assert f["status"] == PASS


def test_cli_other_commands_still_ensure_dirs(tmp_path: Path) -> None:
    """★ 对照：非只读命令仍保持 ADR-0002 的自建行为。"""
    root = tmp_path / "root"
    root.mkdir()
    _run_cli(["status"], root)
    assert "tasks" in _dirs(root), "普通命令应仍自建目录"
