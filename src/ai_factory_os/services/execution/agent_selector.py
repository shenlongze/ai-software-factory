"""AgentSelector — 真实 Agent 发现、能力匹配与派活判定（S1 / T5）。

## 解决什么问题

`factory run --employee X` 只是把名字传下去，**没有**：
  · 从真实 AgentRegistry 发现"谁在册"
  · 判断某个 Agent 的能力是否满足任务要求
  · 判断 Agent 当前是否可派（AVAILABLE 而非 WORKING）
  · 在找不到可用 Agent 时**明确报告**而不是静默失败

本模块补上这一层，让"有一个 Agent 配置"≠"能派活"这件事变成可验证的。

## 核心原则

★ **只认真实注册表**：`AgentRegistry.list()` 读出来的才算数。
  配置文件里写了但没 register 的，不算。
★ **不做猜测**：能力不匹配 ⇒ 明确返回 mismatch 原因，不"差不多就派"。
★ **状态优先**：WORKING / 不在 AVAILABLE 的 Agent 不可派（除非显式 allow_busy）。

## 边界

- 只读为主：选择过程不修改任何状态
- 派活后的状态变更由调用方（run）负责，本模块只提供 `mark_working/available` 的薄封装
- 不实现调度算法（那是 scheduler 的事）；本模块只回答"谁可以干这件事"
"""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

#: 派活失败原因（稳定字符串，供 CLI/API/审计使用）
NO_AGENTS = "NO_AGENTS_REGISTERED"       # 注册表为空
NO_MATCH = "NO_CAPABILITY_MATCH"         # 都不可派（能力/状态不符）
BEST_EFFORT = "BEST_EFFORT"              # 有可用但能力非完全匹配


@dataclass(frozen=True)
class AgentCandidate:
    """一个候选 Agent 及其匹配评估。"""

    agent_id: str
    name: str
    role: str
    status: str
    skills: tuple[str, ...] = ()
    company_id: str = ""
    #: 命中要求的能力
    matched: tuple[str, ...] = ()
    #: 缺失的要求能力
    missing: tuple[str, ...] = ()
    #: 是否**可被派活**（allow_busy 时为 True，即便原生状态是 WORKING）
    available: bool = True
    #: ★ 原生状态是否 AVAILABLE（不受 allow_busy 影响）—— 排序用这个
    native_available: bool = True

    @property
    def perfect(self) -> bool:
        return self.available and not self.missing

    def to_dict(self) -> dict[str, Any]:
        return {
            "agent_id": self.agent_id,
            "name": self.name,
            "role": self.role,
            "status": self.status,
            "skills": list(self.skills),
            "company_id": self.company_id,
            "matched": list(self.matched),
            "missing": list(self.missing),
            "available": self.available,
            "perfect": self.perfect,
        }


@dataclass(frozen=True)
class SelectionResult:
    """一次派活判定的结果。**失败必须带 reason，不得静默。**"""

    ok: bool
    reason: str = ""
    chosen: AgentCandidate | None = None
    candidates: tuple[AgentCandidate, ...] = ()
    detail: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "ok": self.ok,
            "reason": self.reason,
            "detail": self.detail,
            "chosen": self.chosen.to_dict() if self.chosen else None,
            "candidates": [c.to_dict() for c in self.candidates],
        }


# ----------------------------------------------------------------- 状态归一

#: 可派的 Agent 状态（来自 AgentStatus）
_AVAILABLE_STATES = frozenset({"available"})


def _status_str(agent: Any) -> str:
    st = getattr(agent, "status", "")
    return str(getattr(st, "value", st) or "").lower()


def _skills_of(agent: Any) -> tuple[str, ...]:
    raw = getattr(agent, "skills", None) or []
    return tuple(str(s) for s in raw)


# --------------------------------------------------------------------- 选择器


class AgentSelector:
    """从真实 AgentRegistry 选择可派活的 Agent。

    用法：

        sel = AgentSelector(root)
        res = sel.select(required_skills=["frontend"], role="developer")
        if not res.ok:
            raise ...   # res.reason 说明是"没人"还是"能力不符"
    """

    def __init__(self, root: Path | str) -> None:
        self.root = Path(root)

    # --------------------------------------------------------------- 注册表

    def _registry(self) -> Any:
        """取真实注册表。失败 ⇒ 抛异常（调用方据此报告，不静默）。"""
        from ai_factory_os.plugins.agents.registry import AgentRegistry  # noqa: PLC0415
        from ai_factory_os.plugins.agents.store import AgentStore  # noqa: PLC0415

        return AgentRegistry(AgentStore(self.root / "agents"))

    def list_agents(self) -> list[Any]:
        """真实在册的 Agent（读不到 ⇒ 空列表，不是编造）。"""
        try:
            return list(self._registry().list() or [])
        except Exception:  # noqa: BLE001 — 注册表损坏 ⇒ 视为空，由 reason 说明
            return []

    def count(self) -> int:
        return len(self.list_agents())

    # ----------------------------------------------------------------- 评估

    def evaluate(self, *,
                 required_skills: list[str] | tuple[str, ...] = (),
                 role: str = "",
                 company_id: str = "",
                 agent_id: str = "",
                 allow_busy: bool = False) -> tuple[AgentCandidate, ...]:
        """评估全部 Agent，返回按匹配度排序的候选列表。

        排序：perfect（能力全中且可用）> 可用但有缺失 > 不可用。
        """
        need = [str(s).strip().lower() for s in required_skills if str(s).strip()]
        role_l = str(role or "").strip().lower()
        out: list[AgentCandidate] = []

        for a in self.list_agents():
            aid = str(getattr(a, "id", "") or "")
            if agent_id and aid != agent_id:
                continue
            cid = str(getattr(a, "company_id", "") or "")
            if company_id and cid and cid != company_id:
                continue

            skills = _skills_of(a)
            skills_l = {s.lower() for s in skills}
            matched = tuple(s for s in need if s in skills_l)
            missing = tuple(s for s in need if s not in skills_l)

            status = _status_str(a)
            native_available = status in _AVAILABLE_STATES
            available = native_available or allow_busy

            # 角色过滤：指定了角色且 Agent 角色不符 ⇒ 记为缺失
            if role_l and str(getattr(a, "role", "") or "").lower() != role_l:
                missing = tuple(list(missing) + [f"role:{role_l}"])

            out.append(AgentCandidate(
                agent_id=aid,
                name=str(getattr(a, "name", "") or ""),
                role=str(getattr(a, "role", "") or ""),
                status=status,
                skills=skills,
                company_id=cid,
                matched=matched,
                missing=missing,
                available=available,
                native_available=native_available,
            ))

        def _rank(c: AgentCandidate) -> tuple[int, int, int, str]:
            # 越小越优。
            # ★ 修正（实测发现两处排序缺陷）：
            #   ① 原生空闲必须先于"allow_busy 放行的忙碌者"（否则忙的抢走活）
            #   ② 能力缺失数在同档内再比较
            tier = 0 if (c.available and not c.missing) else (1 if c.available else 2)
            return (tier, 0 if c.native_available else 1,
                    len(c.missing), c.agent_id)

        return tuple(sorted(out, key=_rank))

    # ----------------------------------------------------------------- 选择

    def select(self, *,
               required_skills: list[str] | tuple[str, ...] = (),
               role: str = "",
               company_id: str = "",
               agent_id: str = "",
               allow_busy: bool = False,
               require_perfect: bool = True) -> SelectionResult:
        """选择一个可派活的 Agent。

        Args:
            require_perfect: True ⇒ 能力必须**完全**满足（默认，安全）
                             False ⇒ 允许"部分匹配"的降级派活（显式要求才降级）

        返回：
            ok=True   ⇒ chosen 非空
            ok=False  ⇒ reason ∈ {NO_AGENTS, NO_MATCH} + detail 说明原因
        """
        agents = self.list_agents()
        if not agents:
            return SelectionResult(
                ok=False, reason=NO_AGENTS,
                detail=(f"{self.root / 'agents'} 下没有任何已注册 Agent"
                        "（配置文件存在 ≠ 已 register）"))

        cands = self.evaluate(required_skills=required_skills, role=role,
                              company_id=company_id, agent_id=agent_id,
                              allow_busy=allow_busy)

        if not cands:
            return SelectionResult(
                ok=False, reason=NO_MATCH,
                detail=(f"有 {len(agents)} 个已注册 Agent，但都不符合筛选条件"
                        f"（agent_id={agent_id!r} company={company_id!r}）"))

        if require_perfect:
            for c in cands:
                if c.perfect:
                    return SelectionResult(ok=True, chosen=c, candidates=cands)
            # 没有完美匹配 ⇒ 如实报告谁差什么
            detail = "; ".join(
                f"{c.name}({c.agent_id}): 缺 {list(c.missing) or '可用性'}"
                for c in cands[:3])
            return SelectionResult(
                ok=False, reason=NO_MATCH, candidates=cands,
                detail=f"{len(cands)} 个候选均不完全匹配 — {detail}")

        # 降级：取最优可用者
        for c in cands:
            if c.available:
                return SelectionResult(
                    ok=True, reason=BEST_EFFORT, chosen=c, candidates=cands,
                    detail=f"降级派活：{c.name} 缺 {list(c.missing) or '无'}")
        return SelectionResult(
            ok=False, reason=NO_MATCH, candidates=cands,
            detail=f"{len(cands)} 个候选全部不可用（状态非 AVAILABLE）")

    # --------------------------------------------------------- 状态薄封装

    def mark_working(self, agent_id: str, task_id: str = "") -> bool:
        """标记 Agent 工作中。**失败返回 False，不抛**（调用方决定是否致命）。"""
        try:
            self._registry().mark_working(agent_id, task_id or None)
            return True
        except Exception:  # noqa: BLE001
            return False

    def mark_available(self, agent_id: str) -> bool:
        try:
            self._registry().mark_available(agent_id)
            return True
        except Exception:  # noqa: BLE001
            return False


# ---------------------------------------------------------------- 便捷入口


def capability_report(root: Path | str) -> dict[str, Any]:
    """给 CLI/UI 用的 Agent 能力概览（真实读取，不编造）。"""
    sel = AgentSelector(root)
    agents = sel.list_agents()
    rows = []
    for a in agents:
        rows.append({
            "id": str(getattr(a, "id", "") or ""),
            "name": str(getattr(a, "name", "") or ""),
            "role": str(getattr(a, "role", "") or ""),
            "status": _status_str(a),
            "skills": list(_skills_of(a)),
            "company_id": str(getattr(a, "company_id", "") or ""),
        })
    by_status: dict[str, int] = {}
    for r in rows:
        by_status[r["status"]] = by_status.get(r["status"], 0) + 1
    return {
        "count": len(rows),
        "by_status": by_status,
        "agents": rows,
        "root": str(root),
    }
