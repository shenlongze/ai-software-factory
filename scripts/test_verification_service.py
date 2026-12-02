"""Verification 正式写入入口 —— 契约测试（2026-11-21）。

背景：`verification_store.materialize_verification()` 早已是唯一写入口，但没有任何
公众入口暴露它（`factory verification` / `factory evd` 只有 list/get）。本文件守住
新加的 `verification_service.create_verification`（CLI 与 API **共用**同一函数）。

守的规矩（对应本轮裁决）：
    · 复用唯一 Store（verifications.json / evidence/EVD-*.json），不建第二套
    · 关联必须真实：Task 属树、Execution 存在、Execution↔Task 匹配、Artifact↔Execution 匹配
    · 状态由**实际检查结果**算出：调用者没有 status 参数，更不可能指定 ACCEPTED
    · 失败也要落盘（不许"失败就当没发生"）
    · 幂等：显式给 attempt 时同维度不重复创建
    · 隔离 root 不污染 ~/.factory

★ 全部在 tmp_path 里跑；只调用本地命令（python），不联网、不调 LLM。
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from ai_factory_os.services.validation import verification_service as SVC  # noqa: E402
from ai_factory_os.services.validation.evidence_store import list_evidence  # noqa: E402
from ai_factory_os.services.validation.verification_store import (  # noqa: E402
    get_verification,
    list_verifications,
)


# ------------------------------------------------------------------ fixture


PLAN = "PLAN-testsvc"
TASK = "PLAN-testsvc-t-aaaa"
PROJ = "P-testsvc"
EXR = "EXR-TEST-1"


@pytest.fixture()
def env(tmp_path: Path) -> dict:
    """造一个自洽的隔离工厂：一棵树 + 一条真实执行 + 一个带产物的项目仓库。"""
    root = tmp_path / "root"
    repo = tmp_path / "repo"
    repo.mkdir(parents=True)
    (repo / "ok.txt").write_text("hello\n", encoding="utf-8")
    (repo / "build.log").write_text("built\n", encoding="utf-8")

    # 任务树（项目内权威位置）
    tdir = root / "projects" / PROJ / "tasks"
    tdir.mkdir(parents=True)
    tree = {
        "plan_id": PLAN,
        "project_id": PROJ,
        "status": "confirmed",
        "nodes": [
            {"id": f"{PLAN}-p", "kind": "project", "title": "root", "parent_id": ""},
            {"id": TASK, "kind": "task", "title": "验收样本",
             "parent_id": f"{PLAN}-p", "status": "completed", "acceptance": "ok.txt 存在"},
        ],
    }
    (tdir / f"{PLAN}.json").write_text(json.dumps(tree, ensure_ascii=False), encoding="utf-8")

    # 真实执行（RuntimeStore 的格式）
    import datetime as _dt

    rdir = root / "runtimes"
    rdir.mkdir(parents=True)
    now = _dt.datetime.now(_dt.UTC).isoformat()
    (rdir / "runtimes.json").write_text(json.dumps({
        "runtimes": {"hermes-runtime": {"id": "hermes-runtime", "name": "hermes-runtime",
                                        "type": "agent", "status": "AVAILABLE",
                                        "created_at": now}},
        "executions": {
            EXR: {"id": EXR, "task_id": PLAN, "project_id": PROJ,
                  "runtime_id": "hermes-runtime", "agent_id": None,
                  "input": {"node_id": TASK, "member_id": "A-001", "project_dir": str(repo)},
                  "status": "SUCCESS", "created_at": now},
        },
        "results": {},
    }, ensure_ascii=False), encoding="utf-8")

    # 该执行名下的产物（Artifact.task_id == 执行 id）
    (root / "projects" / PROJ / "artifacts.json").write_text(json.dumps({
        "artifacts": {"art-good1": {"id": "art-good1", "type": "report", "task_id": EXR,
                                    "path": str(repo / "build.log")}},
    }, ensure_ascii=False), encoding="utf-8")

    return {"root": root, "repo": repo, "artifacts": ["art-good1"]}


def _checks_ok(repo: Path) -> list[dict]:
    return [{"kind": "file_exists", "paths": ["ok.txt", "build.log"], "note": "产物存在"}]


# ------------------------------------------------------------ 创建成功 / 落盘


def test_create_persists_passing_verification(env: dict) -> None:
    res = SVC.create_verification(
        env["root"], plan_id=PLAN, task_id=TASK, execution_id=EXR,
        artifact_ids=env["artifacts"], checks=_checks_ok(env["repo"]),
        workdir=env["repo"], actor="test-agent",
    )
    assert res["status"] == "PASS"
    ver_id = res["verification"]["verification_id"]
    assert ver_id.startswith("ver-")

    # 真的落到了唯一 Store 里（不是内存里返回一个对象）
    got = get_verification(env["root"], ver_id)
    assert got is not None and got["status"] == "PASS"
    assert got["task_run_id"] == EXR
    assert got["artifact_ids"] == env["artifacts"]
    assert got["detail"]["plan_id"] == PLAN
    assert got["detail"]["task_id"] == TASK
    assert got["detail"]["agent_id"] == "A-001"

    # 每项检查一条 EVD，且都能反查回这条 verification
    evds = list_evidence(env["root"], verification_id=ver_id)
    assert len(evds) == 1
    assert ver_id in evds[0]["verification_refs"]


def test_traceability_chain_is_complete(env: dict) -> None:
    """Task ↔ Execution ↔ Artifact ↔ Verification 四个方向都能走通。"""
    res = SVC.create_verification(
        env["root"], plan_id=PLAN, task_id=TASK, execution_id=EXR,
        artifact_ids=env["artifacts"], checks=_checks_ok(env["repo"]),
        workdir=env["repo"],
    )
    v = get_verification(env["root"], res["verification"]["verification_id"])
    d = v["detail"]
    # Verification → Execution / Task / Plan / Artifact
    assert v["task_run_id"] == EXR == d["execution_id"]
    assert d["task_id"] == TASK
    assert d["plan_id"] == PLAN
    assert v["artifact_ids"] == ["art-good1"]
    # 反向：按执行能查到这条 verification
    assert [x["verification_id"] for x in list_verifications(env["root"], task_run_id=EXR)] \
        == [v["verification_id"]]


# ------------------------------------------------------------ 关联拒绝


def test_rejects_unknown_execution(env: dict) -> None:
    with pytest.raises(SVC.VerificationError, match="执行不存在"):
        SVC.create_verification(
            env["root"], plan_id=PLAN, task_id=TASK, execution_id="EXR-NOPE",
            checks=_checks_ok(env["repo"]), workdir=env["repo"])
    assert list_verifications(env["root"]) == []      # 拒绝 ⇒ 一条都没落盘


def test_rejects_task_not_in_tree(env: dict) -> None:
    with pytest.raises(SVC.VerificationError, match="task 不属于该树"):
        SVC.create_verification(
            env["root"], plan_id=PLAN, task_id="FAKE-TASK", execution_id=EXR,
            checks=_checks_ok(env["repo"]), workdir=env["repo"])
    assert list_verifications(env["root"]) == []


def test_rejects_unknown_plan(env: dict) -> None:
    with pytest.raises(SVC.VerificationError, match="任务树不存在"):
        SVC.create_verification(
            env["root"], plan_id="PLAN-nope", task_id=TASK, execution_id=EXR,
            checks=_checks_ok(env["repo"]), workdir=env["repo"])


def test_rejects_execution_task_mismatch(env: dict) -> None:
    """执行归属别的树 ⇒ 拒绝（Execution↔Task 必须匹配）。"""
    p = env["root"] / "runtimes" / "runtimes.json"
    data = json.loads(p.read_text(encoding="utf-8"))
    data["executions"][EXR]["task_id"] = "PLAN-some-other"
    p.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
    with pytest.raises(SVC.VerificationError, match="Execution↔Task 不匹配"):
        SVC.create_verification(
            env["root"], plan_id=PLAN, task_id=TASK, execution_id=EXR,
            checks=_checks_ok(env["repo"]), workdir=env["repo"])


def test_rejects_artifact_not_of_execution(env: dict) -> None:
    """Artifact 必须是该执行名下的产物，不能随便挂一个。"""
    with pytest.raises(SVC.VerificationError, match="Artifact↔Execution 不匹配"):
        SVC.create_verification(
            env["root"], plan_id=PLAN, task_id=TASK, execution_id=EXR,
            artifact_ids=["art-belongs-elsewhere"],
            checks=_checks_ok(env["repo"]), workdir=env["repo"])
    assert list_verifications(env["root"]) == []


def test_rejects_empty_checks_and_bad_kind(env: dict) -> None:
    with pytest.raises(SVC.VerificationError, match="checks 不能为空"):
        SVC.create_verification(env["root"], plan_id=PLAN, task_id=TASK,
                                execution_id=EXR, checks=[], workdir=env["repo"])
    with pytest.raises(SVC.VerificationError, match="unknown check kind"):
        SVC.create_verification(env["root"], plan_id=PLAN, task_id=TASK,
                                execution_id=EXR, workdir=env["repo"],
                                checks=[{"kind": "telepathy"}])


def test_rejects_missing_workdir(env: dict) -> None:
    with pytest.raises(SVC.VerificationError, match="workdir 不是目录"):
        SVC.create_verification(env["root"], plan_id=PLAN, task_id=TASK, execution_id=EXR,
                                checks=_checks_ok(env["repo"]),
                                workdir=env["repo"] / "nope")


# ------------------------------------------------------------ 状态不可伪造


def test_status_is_derived_not_supplied(env: dict) -> None:
    """服务签名里**没有** status 参数 —— 想伪造 ACCEPTED 得绕开本模块。"""
    import inspect

    params = inspect.signature(SVC.create_verification).parameters
    assert "status" not in params
    # ACCEPTED 是 Artifact 审批域的词汇，绝不能成为本域状态
    from ai_factory_os.services.validation.verification_store import VERIFY_STATUS

    assert "ACCEPTED" not in VERIFY_STATUS


def test_failing_checks_produce_fail_status(env: dict) -> None:
    """真实失败的检查 ⇒ FAIL（由结果算出，不是调用者说了算）。"""
    res = SVC.create_verification(
        env["root"], plan_id=PLAN, task_id=TASK, execution_id=EXR,
        checks=[{"kind": "file_exists", "paths": ["ok.txt", "missing.txt"],
                 "note": "故意缺一个"}],
        workdir=env["repo"],
    )
    assert res["status"] == "FAIL"


def test_failure_is_persisted_with_evidence(env: dict) -> None:
    """失败必须**留记录**（不许静默丢弃）。"""
    res = SVC.create_verification(
        env["root"], plan_id=PLAN, task_id=TASK, execution_id=EXR,
        checks=[{"kind": "command", "command": [sys.executable, "-c", "raise SystemExit(3)"],
                 "note": "故意非零退出"}],
        workdir=env["repo"],
    )
    assert res["status"] == "FAIL"
    vid = res["verification"]["verification_id"]
    stored = get_verification(env["root"], vid)
    assert stored is not None and stored["status"] == "FAIL"
    assert stored["detail"]["checks"][0]["exit_code"] == 3        # 真实退出码
    evds = list_evidence(env["root"], verification_id=vid)
    assert len(evds) == 1 and "exit=3" in evds[0]["content"]      # 真实输出进证据


def test_blocked_when_command_missing(env: dict) -> None:
    """命令根本不存在 ⇒ BLOCKED（环境性），不是 FAIL，更不是 PASS。"""
    res = SVC.create_verification(
        env["root"], plan_id=PLAN, task_id=TASK, execution_id=EXR,
        checks=[{"kind": "command", "command": ["definitely-not-a-real-cmd-xyz"],
                 "note": "缺命令"}],
        workdir=env["repo"],
    )
    assert res["status"] == "BLOCKED"


# ------------------------------------------------------------ 幂等 / dry-run


def test_idempotent_when_attempt_given(env: dict) -> None:
    kw = dict(plan_id=PLAN, task_id=TASK, execution_id=EXR,
              checks=_checks_ok(env["repo"]), workdir=env["repo"], attempt=1)
    a = SVC.create_verification(env["root"], **kw)
    b = SVC.create_verification(env["root"], **kw)
    assert a["idempotent"] is False
    assert b["idempotent"] is True
    assert b["verification"]["verification_id"] == a["verification"]["verification_id"]
    assert len(list_verifications(env["root"])) == 1              # 没造出第二条


def test_distinct_attempt_creates_new_record(env: dict) -> None:
    kw = dict(plan_id=PLAN, task_id=TASK, execution_id=EXR,
              checks=_checks_ok(env["repo"]), workdir=env["repo"])
    SVC.create_verification(env["root"], attempt=1, **kw)
    SVC.create_verification(env["root"], attempt=2, **kw)
    assert len(list_verifications(env["root"])) == 2


def test_dry_run_writes_nothing(env: dict) -> None:
    res = SVC.create_verification(
        env["root"], plan_id=PLAN, task_id=TASK, execution_id=EXR,
        checks=_checks_ok(env["repo"]), workdir=env["repo"], dry_run=True)
    assert res["dry_run"] is True and res["status"] == "PASS"
    assert list_verifications(env["root"]) == []
    assert list_evidence(env["root"]) == []


# ------------------------------------------------------------ CLI / API 共用


def test_cli_and_api_share_one_service() -> None:
    """CLI 与 API 都必须调 `verification_service.create_verification`（一能力一处）。"""
    base = Path(__file__).resolve().parents[1]
    cli = (base / "apps" / "cli" / "main.py").read_text(encoding="utf-8")
    api = (base / "apps" / "api" / "main.py").read_text(encoding="utf-8")
    assert "verification_service import" in cli
    assert "create_verification" in cli
    assert "verification_service import" in api
    # API 不得自己写 Store（薄代理原则）
    assert "materialize_verification" not in api


def test_api_payload_has_no_status_field() -> None:
    """API 请求体也**不能**带 status（否则等于开了后门）。"""
    src = (Path(__file__).resolve().parents[1] / "apps" / "api" / "main.py") \
        .read_text(encoding="utf-8")
    import re

    body = re.search(r"class VerificationCreatePayload\(BaseModel\):(.*?)\n\n\n", src, re.S)
    assert body, "找不到 VerificationCreatePayload"
    # 只看**字段声明行**（docstring 里出现 "status" 字样是说明, 不是字段）
    fields = [ln.strip() for ln in body.group(1).splitlines()
              if re.match(r"^\s+\w+\s*:", ln) and not ln.strip().startswith("#")]
    assert fields, "请求体没有字段？"
    names = [f.split(":")[0].strip() for f in fields]
    assert "status" not in names, f"API 请求体出现了 status 字段: {names}"


# ------------------------------------------------------------ 隔离性


def test_isolation_does_not_touch_home_factory(env: dict) -> None:
    """隔离 root 跑完，~/.factory 的 verification 数量不得变化。"""
    home_root = Path.home() / ".factory"
    try:
        before = len(list_verifications(home_root))
    except Exception:  # noqa: BLE001 — 本机没有生产库也算通过（没有污染可言）
        before = 0
    SVC.create_verification(
        env["root"], plan_id=PLAN, task_id=TASK, execution_id=EXR,
        checks=_checks_ok(env["repo"]), workdir=env["repo"])
    try:
        after = len(list_verifications(home_root))
    except Exception:  # noqa: BLE001
        after = 0
    assert after == before


# ------------------------------------------------------------ 状态闭环（completed ≠ verified）


def test_view_separates_completed_from_verified(env: dict) -> None:
    """叶 status=completed 而 verification 未跑 ⇒ verified=unknown（两者不许混为一谈）。"""
    view = SVC.verification_view_for_task(env["root"], plan_id=PLAN, task_id=TASK)
    assert view["executions"] == [EXR]
    assert view["verifications"] == []
    assert view["verified"] == "unknown"          # completed 但没验过


def test_view_true_after_pass(env: dict) -> None:
    SVC.create_verification(env["root"], plan_id=PLAN, task_id=TASK, execution_id=EXR,
                            checks=_checks_ok(env["repo"]), workdir=env["repo"], attempt=1)
    view = SVC.verification_view_for_task(env["root"], plan_id=PLAN, task_id=TASK)
    assert view["verified"] == "true"
    assert view["latest"]["status"] == "PASS"


def test_view_false_after_fail(env: dict) -> None:
    SVC.create_verification(env["root"], plan_id=PLAN, task_id=TASK, execution_id=EXR,
                            checks=[{"kind": "file_exists", "paths": ["missing.txt"]}],
                            workdir=env["repo"], attempt=1)
    view = SVC.verification_view_for_task(env["root"], plan_id=PLAN, task_id=TASK)
    assert view["verified"] == "false"


def test_view_never_writes_task_node(env: dict) -> None:
    """投影查询**不得**改写任务树节点（STEP10 §16: Task 不许携带第二份验证事实）。"""
    tree_file = env["root"] / "projects" / PROJ / "tasks" / f"{PLAN}.json"
    before = tree_file.read_text(encoding="utf-8")
    SVC.create_verification(env["root"], plan_id=PLAN, task_id=TASK, execution_id=EXR,
                            checks=_checks_ok(env["repo"]), workdir=env["repo"], attempt=1)
    SVC.verification_view_for_task(env["root"], plan_id=PLAN, task_id=TASK)
    assert tree_file.read_text(encoding="utf-8") == before


def test_view_rejects_foreign_task(env: dict) -> None:
    with pytest.raises(SVC.VerificationError, match="task 不属于该树"):
        SVC.verification_view_for_task(env["root"], plan_id=PLAN, task_id="FAKE")
