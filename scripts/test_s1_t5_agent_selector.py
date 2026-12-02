"""S1 专项：T5 Agent 注册与真实派活。

## 验收目标

1. 能发现**真实注册**的 Agent（配置文件 ≠ 已注册）
2. 能判断能力是否满足任务要求（不做"差不多就派"）
3. 能在无人可派时**明确报告**（NO_AGENTS / NO_MATCH），不静默
4. 状态不匹配（WORKING）不可派，除非显式 allow_busy
5. 派活判定不修改状态（纯只读）；状态变更由显式方法承担

## 铁律

★ 全部使用隔离 tmp root（`AgentStore(root/"agents")`），不读生产 `~/.factory`。
"""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT))
sys.path.insert(0, str(REPO_ROOT / "src"))

from ai_factory_os.plugins.agents.registry import AgentRegistry  # noqa: E402
from ai_factory_os.plugins.agents.store import AgentStore  # noqa: E402
from ai_factory_os.plugins.agents.types import Agent, AgentStatus  # noqa: E402
from ai_factory_os.services.execution.agent_selector import (  # noqa: E402
    NO_AGENTS,
    NO_MATCH,
    AgentSelector,
    capability_report,
)


# ------------------------------------------------------------------ fixtures


@pytest.fixture()
def reg(tmp_path: Path) -> AgentRegistry:
    """真实 AgentRegistry（隔离 root）。"""
    (tmp_path / "agents").mkdir(parents=True, exist_ok=True)
    return AgentRegistry(AgentStore(tmp_path / "agents"))


def _make(agent_id: str, name: str, *, role: str = "developer",
          skills: list[str] | None = None,
          status: AgentStatus = AgentStatus.AVAILABLE,
          company_id: str = "") -> Agent:
    return Agent(id=agent_id, name=name, role=role,
                 skills=skills or [], status=status, company_id=company_id)


# ------------------------------------------------------- 1. 真实注册表发现


def test_empty_registry_reports_no_agents(tmp_path: Path) -> None:
    """★ 验收 3：没有注册 Agent ⇒ 明确 NO_AGENTS，不是静默失败。"""
    sel = AgentSelector(tmp_path)
    res = sel.select(required_skills=["python"])
    assert res.ok is False
    assert res.reason == NO_AGENTS
    assert "没有任何已注册 Agent" in res.detail
    # 关键：明确区分"配置文件"与"已注册"
    assert "register" in res.detail


def test_registered_agent_is_discovered(tmp_path: Path, reg: AgentRegistry) -> None:
    """★ 验收 1：register 之后能被发现。"""
    reg.register(_make("A-001", "backend-dev", skills=["python", "api"]))

    sel = AgentSelector(tmp_path)
    assert sel.count() == 1
    agents = sel.list_agents()
    assert agents[0].id == "A-001"
    assert agents[0].name == "backend-dev"


def test_unregistered_config_not_counted(tmp_path: Path) -> None:
    """★ 关键：只在文件里写了但没走 register 的不算 —— 不能"创建一个配置就宣称派活成功"。"""
    # 直接写 store 之外的路径，模拟"配置文件存在但未注册"
    (tmp_path / "agents").mkdir(parents=True, exist_ok=True)
    sel = AgentSelector(tmp_path)
    assert sel.count() == 0, "空注册表必须报 0，不能因为目录存在就认为有 Agent"


# ------------------------------------------------------- 2. 能力匹配


def test_capability_match_selects_right_agent(tmp_path: Path,
                                              reg: AgentRegistry) -> None:
    """★ 验收 2：能力匹配选对人。"""
    reg.register(_make("A-001", "backend", skills=["python", "api"]))
    reg.register(_make("A-002", "frontend", skills=["react", "css"]))

    sel = AgentSelector(tmp_path)
    res = sel.select(required_skills=["react"])
    assert res.ok is True
    assert res.chosen is not None
    assert res.chosen.agent_id == "A-002"
    assert res.chosen.perfect is True


def test_capability_mismatch_reports_detail(tmp_path: Path,
                                            reg: AgentRegistry) -> None:
    """★ 验收 3：能力不符 ⇒ NO_MATCH + 说明谁缺什么（不静默）。"""
    reg.register(_make("A-001", "backend", skills=["python"]))

    sel = AgentSelector(tmp_path)
    res = sel.select(required_skills=["rust"])
    assert res.ok is False
    assert res.reason == NO_MATCH
    assert "rust" in res.detail
    assert res.candidates, "应返回候选清单供诊断"
    assert res.candidates[0].missing == ("rust",)


def test_partial_match_requires_explicit_downgrade(tmp_path: Path,
                                                   reg: AgentRegistry) -> None:
    """★ 默认不降级：部分匹配必须显式 require_perfect=False。"""
    reg.register(_make("A-001", "generalist", skills=["python"]))

    sel = AgentSelector(tmp_path)
    strict = sel.select(required_skills=["python", "kubernetes"])
    assert strict.ok is False, "默认必须拒绝部分匹配"

    loose = sel.select(required_skills=["python", "kubernetes"],
                       require_perfect=False)
    assert loose.ok is True
    assert loose.chosen is not None
    assert "kubernetes" in loose.chosen.missing


def test_role_filter(tmp_path: Path, reg: AgentRegistry) -> None:
    """角色不符 ⇒ 视为缺失。"""
    reg.register(_make("A-001", "dev", role="developer", skills=["python"]))
    reg.register(_make("A-002", "qa", role="tester", skills=["python"]))

    sel = AgentSelector(tmp_path)
    res = sel.select(required_skills=["python"], role="tester")
    assert res.ok is True
    assert res.chosen is not None
    assert res.chosen.agent_id == "A-002"


# ------------------------------------------------------- 3. 状态判断


def test_busy_agent_not_selectable(tmp_path: Path, reg: AgentRegistry) -> None:
    """★ 验收 4：WORKING 状态不可派。"""
    reg.register(_make("A-001", "busy-dev", skills=["python"],
                       status=AgentStatus.WORKING))

    sel = AgentSelector(tmp_path)
    res = sel.select(required_skills=["python"])
    assert res.ok is False
    assert res.reason == NO_MATCH
    # 忙碌 Agent 能力是全中的，失败原因是"可用性"而非能力
    assert "可用性" in res.detail or "不可用" in res.detail


def test_busy_agent_selectable_with_allow_busy(tmp_path: Path,
                                               reg: AgentRegistry) -> None:
    """显式 allow_busy 才允许派给忙碌 Agent。"""
    reg.register(_make("A-001", "busy-dev", skills=["python"],
                       status=AgentStatus.WORKING))
    sel = AgentSelector(tmp_path)
    res = sel.select(required_skills=["python"], allow_busy=True)
    assert res.ok is True
    assert res.chosen is not None


def test_available_preferred_over_busy(tmp_path: Path,
                                       reg: AgentRegistry) -> None:
    """有可用者时，优先选可用的。"""
    reg.register(_make("A-001", "busy", skills=["python"],
                       status=AgentStatus.WORKING))
    reg.register(_make("A-002", "free", skills=["python"],
                       status=AgentStatus.AVAILABLE))

    sel = AgentSelector(tmp_path)
    res = sel.select(required_skills=["python"], allow_busy=True)
    assert res.ok is True
    assert res.chosen is not None
    assert res.chosen.agent_id == "A-002", "应优先选 AVAILABLE 的"


# ------------------------------------------------------- 4. 公司隔离


def test_company_filter(tmp_path: Path, reg: AgentRegistry) -> None:
    """按公司过滤（多公司隔离基础）。"""
    reg.register(_make("A-001", "c1-dev", skills=["python"], company_id="C-aaa"))
    reg.register(_make("A-002", "c2-dev", skills=["python"], company_id="C-bbb"))

    sel = AgentSelector(tmp_path)
    res = sel.select(required_skills=["python"], company_id="C-bbb")
    assert res.ok is True
    assert res.chosen is not None
    assert res.chosen.company_id == "C-bbb"


# ------------------------------------------------------- 5. 只读与状态变更


def test_select_is_readonly(tmp_path: Path, reg: AgentRegistry) -> None:
    """★ 验收 5：选择过程不修改 Agent 状态。"""
    reg.register(_make("A-001", "dev", skills=["python"]))
    before = [(a.id, a.status) for a in reg.list()]

    sel = AgentSelector(tmp_path)
    sel.select(required_skills=["python"])

    after = [(a.id, a.status) for a in reg.list()]
    assert before == after, "选择过程修改了 Agent 状态"


def test_mark_working_and_available(tmp_path: Path, reg: AgentRegistry) -> None:
    """派活后的状态变更走显式方法。"""
    reg.register(_make("A-001", "dev", skills=["python"]))
    sel = AgentSelector(tmp_path)

    assert sel.mark_working("A-001", "T-001") is True
    busy = sel.select(required_skills=["python"])
    assert busy.ok is False, "工作中不应再被选中"

    assert sel.mark_available("A-001") is True
    free = sel.select(required_skills=["python"])
    assert free.ok is True


def test_mark_working_failure_returns_false(tmp_path: Path) -> None:
    """不存在/注册表异常 ⇒ 返回 False，不抛（调用方决定是否致命）。"""
    sel = AgentSelector(tmp_path)
    assert sel.mark_working("A-nonexistent", "T-1") is False


# ------------------------------------------------------- 6. 报告


def test_capability_report(tmp_path: Path, reg: AgentRegistry) -> None:
    """能力概览给 CLI/UI 用（真实读取）。"""
    reg.register(_make("A-001", "dev1", skills=["python"]))
    reg.register(_make("A-002", "dev2", skills=["go"],
                       status=AgentStatus.WORKING))

    rep = capability_report(tmp_path)
    assert rep["count"] == 2
    assert rep["by_status"].get("available") == 1
    assert rep["by_status"].get("working") == 1
    assert len(rep["agents"]) == 2


def test_capability_report_on_empty_root(tmp_path: Path) -> None:
    """空 root ⇒ count=0，不抛。"""
    rep = capability_report(tmp_path)
    assert rep["count"] == 0
    assert rep["agents"] == []


def test_selection_result_serializable(tmp_path: Path, reg: AgentRegistry) -> None:
    """结果可序列化（给 API/UI 用，防止内部对象泄漏）。"""
    reg.register(_make("A-001", "dev", skills=["python"]))
    sel = AgentSelector(tmp_path)
    res = sel.select(required_skills=["python"])
    d = res.to_dict()
    assert d["ok"] is True
    assert d["chosen"]["agent_id"] == "A-001"
    import json
    json.dumps(d)  # 必须可 JSON 序列化
