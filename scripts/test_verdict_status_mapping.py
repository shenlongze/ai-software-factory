"""状态失真回归 —— Agent 的 verdict 必须决定执行状态（2026-11-21）。

实测缺陷：`hermes-runtime` 适配器**无条件**返回 `ExecutionStatus.SUCCESS`，
只把 Agent 的裁定塞进 output。实测一次真实执行：
    Agent 输出  `EXEC-VERDICT: {"verdict":"needs_decision","reason":"本任务无法按验收标准执行"}`
    系统记录    execution.status = SUCCESS · 事件 result = OK · 叶回写成"完成 100%"
⇒ 用户看到"干成了"，实际 Agent 说"做不了"。监控说谎。

`_parse_verdict()` 的 docstring 写着"绝不当作完成"，但下游无人消费 ⇒ 等于没写。

修复：只有 `done` / 未表态（""）算 SUCCESS；`needs_decision` / `blocked` 一律 FAILED，
且原因落 `error` 供追溯（保留原始 output 以便排查）。

★ 不调用真实 hermes（不联网、不跑 Agent）：直接测适配器的裁定分支。
"""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from ai_factory_os.services.execution.runtime import adapters as _adapters_mod  # noqa: E402
from ai_factory_os.services.execution.runtime.adapters.hermes import (  # noqa: E402
    HermesRuntimeAdapter,
    _parse_verdict,
)
from ai_factory_os.services.execution.runtime.types import (  # noqa: E402
    ExecutionRequest,
    ExecutionStatus,
)


# ---------------------------------------------------------------- 裁定的原始语义

@pytest.mark.parametrize("stdout,expect", [
    ('EXEC-VERDICT: {"verdict":"done","reason":"改完了"}', "done"),
    ('EXEC-VERDICT: {"verdict":"needs_decision","reason":"需人裁决"}', "needs_decision"),
    ('EXEC-VERDICT: {"verdict":"blocked","reason":"缺依赖"}', "blocked"),
])
def test_parse_verdict_reads_three_values(stdout: str, expect: str) -> None:
    assert _parse_verdict(stdout)["verdict"] == expect


def test_parse_verdict_missing_line_is_empty() -> None:
    """没写裁定行 ⇒ 空（未表态），不是 done。"""
    assert _parse_verdict("干完了，随便写点什么")["verdict"] == ""


# ---------------------------------------------------------------- 状态映射（本次修复的核心）

@pytest.mark.parametrize("verdict,expect_status", [
    ("done", ExecutionStatus.SUCCESS),
    ("", ExecutionStatus.SUCCESS),              # 未表态 ⇒ 维持原语义（不误判失败）
    ("needs_decision", ExecutionStatus.FAILED),  # ★ 本次修复：不再算成功
    ("blocked", ExecutionStatus.FAILED),         # ★ 本次修复：不再算成功
])
def test_verdict_decides_execution_status(
    verdict: str, expect_status: ExecutionStatus, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """★ 核心断言：Agent 说需要人裁决/被阻塞，执行状态**不得**是 SUCCESS。"""
    from ai_factory_os.services.execution.runtime.adapters import hermes as H

    stdout = ("完成。\nEXEC-VERDICT: " + '{"verdict":"%s","reason":"测试原因"}' % verdict) \
        if verdict else "完成。"
    adapter = HermesRuntimeAdapter()

    # 用模块级函数注入，避免依赖内部方法名
    monkeypatch.setattr(H, "_parse_verdict", H._parse_verdict)  # 保持真实解析

    class _CP:
        returncode = 0
        stderr = ""

    # ★ 类体里读不到函数局部变量 ⇒ 用实例属性注入
    _cp = _CP()
    _cp.stdout = stdout

    monkeypatch.setattr(H.subprocess, "run", lambda *a, **k: _cp, raising=False)

    req = ExecutionRequest(id="EXR-T", task_id="PLAN-T", input={"instruction": "测试"})
    result = adapter.execute(req)

    assert result.status is expect_status, (
        f"verdict={verdict!r} 应映射为 {expect_status.value}，实际 {result.status.value}")
    # 原始裁定必须保留在 output（可追溯）
    assert result.output.get("verdict") == verdict
    if expect_status is ExecutionStatus.FAILED:
        assert "测试原因" in (result.error or ""), "失败原因要落 error 供追溯"


def test_adapter_is_registered_under_hermes_runtime() -> None:
    """守护：修复不得改变 runtime id 绑定。"""
    assert HermesRuntimeAdapter.RUNTIME_ID in _adapters_mod.BUILTIN_ADAPTERS
