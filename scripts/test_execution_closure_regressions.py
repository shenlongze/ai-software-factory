"""执行闭环回归 —— 三个实测缺陷（2026-11-21）。

本文件守住本轮在**真实执行链路**上实测暴露并修掉的三个缺陷。每个都曾在真实
`factory run --plan` 里造成"看起来跑完了、实际没打通"：

缺陷 1（裁定读不到 ⇒ 停手被当成没表态）
    `scheduler_pump._verdict_of()` 原来只认 **dict** 形态的载荷。真实链路里
    `ExecutionRunOutcome.result` 是 **`ExecutionResult` 对象**（裁定在 `.output` dict 里）
    ⇒ 函数永远返回 `("", "")` ⇒ 下游 `needs_decision/blocked` 分支永不成立
    ⇒ 叶既不标 cancelled 也不打 needs_decision，回到 pending 无限重跑。
    实测：执行结果 error 里明明写着 `verdict=needs_decision: ...`，叶却是 pending。

缺陷 2（执行体在错目录里干活）
    `HermesRuntimeAdapter.execute()` 调 `subprocess.run` **不传 cwd** ⇒ 子进程继承
    调度器进程的当前目录。实测：执行体报告"建好后端骨架、npm install 通过、已提交"，
    而**项目仓库里一个文件都没变**（产物落到了数据根/别的地方）。
    ⇒ 现在从 `request.input["project_dir"]` 取仓库路径作 cwd。

缺陷 3（项目仓库路径没下沉到请求）
    `StoreExecution.create()` 只把仓库路径写进 instruction **文本**，适配器只读
    input 键 ⇒ 拿不到。同时 `StoreExecution` 构造时不收 `project_id` ⇒ `load_tree`
    走全局搜索（可能与回写不是同一份）。两处一起修。

★ 不联网、不调用真实 hermes/LLM：只测函数与适配器的目录解析。
"""

from __future__ import annotations

import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from ai_factory_os.bootstrap.scheduler_pump import _verdict_of  # noqa: E402
from ai_factory_os.bootstrap.scheduler_wiring import StoreExecution  # noqa: E402
from ai_factory_os.services.execution.runtime.adapters.hermes import (  # noqa: E402
    HermesRuntimeAdapter,
)
from ai_factory_os.services.execution.runtime.types import (  # noqa: E402
    ExecutionRequest,
    ExecutionStatus,
)


# --------------------------------------------------------------- 缺陷 1: 裁定读取


def test_verdict_of_reads_execution_result_object() -> None:
    """真实链路形态：ExecutionRunOutcome.result 是对象（不是 dict），裁定在 .output 里。"""
    result = SimpleNamespace(
        output={"verdict": "needs_decision", "verdict_reason": "验收标准不可判定"},
        status="FAILED",
    )
    outcome = SimpleNamespace(result=result, request=SimpleNamespace(status="FAILED"))
    assert _verdict_of(outcome) == ("needs_decision", "验收标准不可判定")


def test_verdict_of_still_reads_plain_dict() -> None:
    """老形态（dict 载荷）不能被这次修复弄坏。"""
    assert _verdict_of({"output": {"verdict": "done", "verdict_reason": "ok"}}) == ("done", "ok")


def test_verdict_of_blocked_and_silent() -> None:
    blocked = SimpleNamespace(result=SimpleNamespace(
        output={"verdict": "blocked", "verdict_reason": "缺依赖"}))
    assert _verdict_of(blocked)[0] == "blocked"
    silent = SimpleNamespace(result=SimpleNamespace(output={}))
    assert _verdict_of(silent) == ("", "")


def test_verdict_of_never_invents_a_verdict() -> None:
    """取不到 ⇒ 必须返回 ("","")（没表态），不许猜 done。"""
    for weird in (None, SimpleNamespace(), SimpleNamespace(result=None), {}, "done"):
        assert _verdict_of(weird) == ("", "")


# --------------------------------------------------------------- 缺陷 2: 工作目录


def _req(input_dict: dict) -> ExecutionRequest:
    return ExecutionRequest(id="EXR-T1", task_id="PLAN-x", input=input_dict,
                            status=ExecutionStatus.PENDING)


def test_workdir_uses_project_dir_from_input(tmp_path: Path) -> None:
    """input.project_dir 存在 ⇒ 作 cwd（这就是"在错目录里干活"的修法）。"""
    assert HermesRuntimeAdapter._workdir(_req({"project_dir": str(tmp_path)})) == str(tmp_path)


def test_workdir_accepts_legacy_keys(tmp_path: Path) -> None:
    for key in ("repo_path", "repo"):
        assert HermesRuntimeAdapter._workdir(_req({key: str(tmp_path)})) == str(tmp_path)


def test_workdir_none_when_missing_or_bogus(tmp_path: Path) -> None:
    """没给 / 给了不存在的路径 ⇒ None（继承当前目录，退回老行为，不编路径）。"""
    assert HermesRuntimeAdapter._workdir(_req({})) is None
    assert HermesRuntimeAdapter._workdir(_req({"project_dir": str(tmp_path / "nope")})) is None
    assert HermesRuntimeAdapter._workdir(_req({"project_dir": ""})) is None


# --------------------------------------------------------------- 缺陷 3: 装配接线


def test_store_execution_accepts_project_id() -> None:
    """StoreExecution 必须收 project_id —— 否则读写树走全局搜索，与回写不是同一份。"""
    import inspect

    sig = inspect.signature(StoreExecution.__init__)
    assert "project_id" in sig.parameters


def test_wire_scheduler_passes_project_id_to_execution_port(tmp_path: Path) -> None:
    """wire_scheduler 必须把 project_id 传给执行端口（不能只给 TaskTreeWork）。"""
    from ai_factory_os.bootstrap import scheduler_wiring as W

    src = Path(W.__file__).read_text(encoding="utf-8")
    assert "StoreExecution(root, plan_id=plan_id, project_id=project_id)" in src


def test_hermes_adapter_passes_cwd_to_subprocess() -> None:
    """适配器调 subprocess 必须带 cwd（否则执行体在调度器目录里干活）。"""
    _mod = sys.modules[HermesRuntimeAdapter.__module__]
    _file = getattr(_mod, "__file__", None)
    assert _file, "适配器模块没有 __file__（无法定位源码）"
    src = Path(_file).read_text(encoding="utf-8")
    assert "cwd=_cwd" in src
    assert "_workdir(request)" in src
