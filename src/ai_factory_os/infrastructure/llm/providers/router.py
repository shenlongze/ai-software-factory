"""src/ai_factory_os/infrastructure/llm/providers/router.py — LLM Router v1.1 (S10-024): 五层决策链。

统一 LLM 决策入口。输入: task / task_type / agent / skill / project / user
constraints; 输出: ModelChoice {model_id, provider_id, score, reasons, source}
(复用 model_catalog.ModelChoice — S10-022 兼容预留, 零新模型)。

决策链 (命中即返回, 禁止跳过高优先级):

    L1 User Explicit           用户直接指定 (explicit_provider/explicit_model)
    L2 Agent/Skill Policy      角色策略 (agent.yaml / skill.yaml — agent_policy.py)
    L3 Project Rule            项目规则 (project.yaml — llm.routing{default, task_types})
    L4 System Recommendation   系统推荐 (ModelCatalog.suggest())
    L5 Fallback                默认 (ControlPlane.selected_provider_id())

每层: 命中 (存在+enabled+key 可解析) → 返回 ModelChoice; 未命中/无 key →
降级下一层。L1 显式指定若 provider 不存在/禁用 → 响亮 UserExplicitError
(不静默降级, 用户意图优先)。

职责分离: agent_policy.py 读配置 (agent.yaml/skill.yaml → pydantic 模型);
本模块只做决策 (调用 policy_store 取 L2 数据)。Router 不负责 Provider 管理
/ API Key / HTTP 调用 / Runtime 生命周期 (S10-021/023 已由 ControlPlane/
Provider Adapter 承担)。

审计: route() 命中后 _emit_decided → 内存 decided_events (router.decided 事件
{provider_id, model_id, source, reason, score}) + 可选 event_logger 落库
(失败安全: 无 logger/落库异常 → 静默, 不影响决策)。

设计依据: docs/sprint10/S10-024-router-design-v1.1.md (已确认)。
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from enum import Enum
from pathlib import Path
from typing import Any

import yaml
from pydantic import BaseModel, Field, ValidationError

from ai_factory_os.contracts.llm.routing import (
    RouteDecision,
    RouteLayer,
    new_decision_id,
)
from ai_factory_os.infrastructure.llm.providers.agent_policy import AgentPolicyStore, RouterRule
from ai_factory_os.infrastructure.llm.providers.model_catalog import ModelChoice

logger = logging.getLogger("factory.llm_router")

#: ★ routing_policy 标识 —— **必须对应真实生效的策略**，不是写死充数。
#: 结构: `<层级范围>/<策略版本>`；版本随规则变更递增。
#: 2026-11-22: 五层 → 六层（Project 提到 Agent 之前 + 新增 Runtime 层）
#: + L5 改走 suggest() ⇒ 2.0
ROUTER_POLICY_LAYERS = "L1-L6"
ROUTER_POLICY_VERSION = "2.0"


def _current_policy_id() -> str:
    """当前生效的路由策略标识（由实际实现推导，不手写字符串常量）。"""
    return f"{ROUTER_POLICY_LAYERS}/{ROUTER_POLICY_VERSION}"


#: ★ 2026-11-22（F4-②）: 规范 task_type → 所需能力（L5 候选过滤）。
#:
#: 设计原则：
#:   · 复用 models.json 已有的 capability 词表（chat/code/reasoning/vision/tool-use/generation）
#:     —— 不新建第二套能力体系
#:   · 只收**确定**的映射；未知 task_type ⇒ 不做过滤（保持通用推荐），
#:     **不猜、不静默映射**（`task_type_requires` 明确返回 None）
#:   · 一个 task_type 可要求多个能力；`suggest()` 会要求**全部命中**
#:
#: 来源依据：
#:   feature/greenfield → 写代码（code）          —— kernel/budget.py 任务类型
#:   bug_fix            → 读代码 + 推理（code, reasoning）
#:   refactor           → 读改代码（code）
#:   prd                → 生成 + 推理（generation, reasoning）—— GENERATION_TYPES["prd"]
#:   ui                 → 生成（generation）                  —— GENERATION_TYPES["ui"]
#:   research           → 见 TASK_TYPE_CAPABILITY_CONFLICTS（当前无匹配能力，登记冲突）
TASK_TYPE_CAPABILITIES: dict[str, tuple[str, ...]] = {
    "feature": ("code",),
    "greenfield": ("code",),
    "development": ("code",),
    "bug_fix": ("code", "reasoning"),
    "refactor": ("code",),
    "prd": ("generation", "reasoning"),
    "ui": ("generation",),
}

#: ★ 已知冲突：这些 task_type 在业务侧被要求了 models.json 词表里**不存在**的能力。
#: 不做静默映射（会把"能力不匹配"伪装成"匹配"），登记在此并让 L5 退回无过滤推荐。
TASK_TYPE_CAPABILITY_CONFLICTS: dict[str, str] = {
    "research": (
        "GENERATION_TYPES['research'].capabilities=['analysis']，"
        "但 models.json 的 capability 词表里没有 'analysis' "
        "（现有: chat/code/reasoning/vision/tool-use/generation）"
        "—— 若按 analysis 过滤将永远无候选，故 L5 对该类型不做能力过滤（登记待裁决）"
    ),
}


class TaskTypeState(str, Enum):
    """task_type 解析结果状态（★ 2026-11-22 F4-② 五态，互不合并）。

    原实现把 4 种不同情况都退化成 `None`（= 不做过滤），导致：
      · 用户没给 task_type（正常）和
      · 映射引用非法能力（契约错误，应失败关闭）
    得到完全相同的处理 ⇒ **明确声明的能力要求被静默绕过** ✗
    """

    NOT_PROVIDED = "NOT_PROVIDED"
    """用户未提供 task_type ⇒ 通用候选行为（合法缺省）。"""

    MAPPED = "MAPPED"
    """已知类型且映射合法 ⇒ 执行能力过滤。"""

    UNKNOWN_TASK_TYPE = "UNKNOWN_TASK_TYPE"
    """类型不在映射表中 ⇒ 显式告警，保留诊断，不做能力过滤。"""

    UNMAPPED_TASK_TYPE = "UNMAPPED_TASK_TYPE"
    """已知业务类型但尚无映射 ⇒ 显式标记（当前词表内没有此类，预留）。"""

    INVALID_CAPABILITY_MAPPING = "INVALID_CAPABILITY_MAPPING"
    """映射引用了能力词表外的 capability ⇒ **不生效**，且不得伪装成通用任务。"""


#: ★ capability 能力词表（L5 侧的合法取值）。
#: 来源：`models.json` 中模型的 `capabilities` 字段实际使用的词（生产实测）。
#: ★ 注意：**不含 `analysis`** —— 见 `TASK_TYPE_CAPABILITY_CONFLICTS`。
CAPABILITY_VOCABULARY: frozenset[str] = frozenset({
    "chat", "code", "reasoning", "vision", "tool_use", "generation",
})


@dataclass(frozen=True)
class TaskTypeResolution:
    """task_type 解析结果（带状态 + 原因，供 Router 记录与诊断）。"""

    state: TaskTypeState
    task_type: str | None
    capabilities: tuple[str, ...] = ()
    reason: str = ""

    @property
    def applies_filter(self) -> bool:
        """是否应把 capabilities 传给 suggest() 做过滤。"""
        return self.state is TaskTypeState.MAPPED and bool(self.capabilities)


def resolve_task_type(task_type: str | None) -> TaskTypeResolution:
    """task_type → 带状态的解析结果（★ 五态，绝不合并成 None）。

    非法能力映射 **不静默降级**：状态标 INVALID_CAPABILITY_MAPPING，
    `applies_filter=False`（因为引用的是不存在的能力，按它过滤会永远无候选），
    但 Router 会把这个状态记进 RouteDecision.reasons 与日志，
    **不会伪装成"普通无过滤任务"**。
    """
    tt = str(task_type or "").strip().lower()
    if not tt:
        return TaskTypeResolution(TaskTypeState.NOT_PROVIDED, None,
                                  reason="未提供 task_type ⇒ 通用候选")

    caps = TASK_TYPE_CAPABILITIES.get(tt)
    if caps is None:
        conflict = TASK_TYPE_CAPABILITY_CONFLICTS.get(tt)
        if conflict:
            # 冲突类型的实际能力需求来自业务定义（GENERATION_TYPES），
            # 不在 TASK_TYPE_CAPABILITIES 里 ⇒ 从快照取，错误信息才能点名非法能力
            illegit = tuple(GENERATION_TYPES_CAPABILITIES.get(tt, ()))
            return TaskTypeResolution(TaskTypeState.INVALID_CAPABILITY_MAPPING, tt,
                                      illegit, reason=conflict)
        return TaskTypeResolution(TaskTypeState.UNKNOWN_TASK_TYPE, tt,
                                  reason=f"task_type={tt!r} 不在映射表中 ⇒ 不做能力过滤")

    illegal = tuple(c for c in caps if c not in CAPABILITY_VOCABULARY)
    if illegal:
        return TaskTypeResolution(
            TaskTypeState.INVALID_CAPABILITY_MAPPING, tt, caps,
            reason=(f"task_type={tt!r} 映射引用了词表外能力 {list(illegal)} "
                    f"(词表: {sorted(CAPABILITY_VOCABULARY)})"))

    return TaskTypeResolution(TaskTypeState.MAPPED, tt, tuple(caps),
                              reason=f"task_type={tt!r} ⇒ 能力过滤 {list(caps)}")


def task_type_requires(task_type: str | None) -> tuple[str, ...] | None:
    """task_type → 所需能力元组（兼容旧签名）。

    返回语义（三态）：
      · `None`  —— 未给 / 未知 / 非法映射 ⇒ 调用方不做能力过滤
                   （**诊断信息请用 `resolve_task_type`**，那里区分五种状态）
      · `(c,...)` —— 已知类型且映射合法

    ★ 2026-11-22: 本函数保留兼容；新代码应使用 `resolve_task_type`
      以便区分 UNKNOWN / UNMAPPED / INVALID 三种情况。
    """
    r = resolve_task_type(task_type)
    return r.capabilities if r.state is TaskTypeState.MAPPED else None


#: ★ 业务任务能力需求快照（供 capability_contract 校验用）。
#: 真正的权威定义在 `services/work/product/generation.py::GENERATION_TYPES`
#: （那里不能反向依赖 router，故此处以字面量镜像；测试 lock 两者一致）。
GENERATION_TYPES_CAPABILITIES: dict[str, tuple[str, ...]] = {
    "research": ("analysis",),
    "prd": ("generation", "reasoning"),
    "ui": ("generation",),
}


def _task_type_caps(task_type: str | None) -> tuple[str, ...]:
    """task_type → 用于 L5 的能力过滤元组（空元组 = 不做过滤）。"""
    r = resolve_task_type(task_type)
    return r.capabilities if r.applies_filter else ()

#: ModelChoice.source 取值 (决策层标识)
SOURCE_USER_EXPLICIT = "user-explicit"
SOURCE_PROJECT_RULE = "project-rule"
SOURCE_AGENT_SKILL_POLICY = "agent-skill-policy"
SOURCE_RUNTIME_DEFAULT = "runtime-default"
SOURCE_SYSTEM_RECOMMENDATION = "system-recommendation"
SOURCE_FALLBACK = "fallback"

#: router.decided 审计事件类型名
EVENT_DECIDED = "router.decided"


class RouterError(Exception):
    """Router 基础异常。"""


class UserExplicitError(RouterError):
    """L1 响亮错误: 用户显式指定的 provider 不存在/禁用 (不静默降级)。"""


class ProjectRoutingRules(BaseModel):
    """project.yaml 的 llm.routing 段 (S10-024 v1 格式, 保持兼容)。"""

    default: RouterRule | None = None
    task_types: dict[str, RouterRule] = Field(default_factory=dict)


class ProjectLlmConfig(BaseModel):
    """project.yaml 解析结果 (llm 段)。"""

    routing: ProjectRoutingRules = Field(default_factory=ProjectRoutingRules)


class LLMRouter:
    """统一 LLM 决策入口: L1 User > L2 Agent/Skill > L3 Project > L4 System > L5 Fallback。"""

    def __init__(
        self,
        control_plane: Any | None = None,
        model_catalog: Any | None = None,
        policy_store: AgentPolicyStore | None = None,
        event_logger: Any | None = None,
        agents_dir: str | Path | None = None,
        skills_dir: str | Path | None = None,
        factory_root: str | Path | None = None,
    ) -> None:
        """依赖可注入 (测试隔离); 缺省构造复用 ControlPlane/ModelCatalog 默认路径。

        - control_plane: LLMControlPlane (缺省 None — L5 不可用时 route 返回 None)
        - model_catalog: ModelCatalog (缺省 None — L4 跳过)
        - policy_store: AgentPolicyStore (缺省按 agents_dir/skills_dir 构造)
        - event_logger: 审计落库 (缺省 None — 只记内存 decided_events)
        """
        self._control_plane = control_plane
        self._model_catalog = model_catalog
        self._policy_store = policy_store or AgentPolicyStore(
            agents_dir=agents_dir, skills_dir=skills_dir
        )
        self._event_logger = event_logger
        #: ★ OS Project 配置权威根（`<root>/projects/<pid>/project.yaml`）。
        #:   缺省从 ControlPlane 的 providers.json 反推其父目录；都没有 ⇒ ~/.factory。
        self._factory_root = factory_root
        #: router.decided 审计事件 (内存 — 无 logger 也可查; G 验收)
        self.decided_events: list[dict[str, Any]] = []

    # ------------------------------------------------------------------ 决策入口

    def route(
        self,
        *,
        task_type: str | None = None,
        required_capabilities: list[str] | None = None,
        agent_id: str | None = None,
        skill_ids: list[str] | None = None,
        project_dir: str | Path | None = None,
        explicit_provider: str | None = None,
        explicit_model: str | None = None,
        runtime_default: str | None = None,
    ) -> RouteDecision | None:
        """六层决策链 → **RouteDecision**（唯一生产路由决策契约）；全未命中 → None。

        ★ 2026-11-22 六层裁决（层序不可更改）：
          L1 Explicit > L2 Project > L3 Agent > L4 Runtime
          > L5 System Recommend > L6 Fallback

        ★ 2026-11-22（R-01 架构裁决，A1 方案）: 返回 `RouteDecision`。
          旧调用者可用 `RouteDecision.to_model_choice()` 取兼容视图。

        每个决策在**创建时**生成一次 `decision_id`（不随读取/转换再生），
          执行记录用它关联"这次调用是按哪个决策发的"。
        """
        #: 记录本次实际走过的层（用于 fallback_from / fallback_detail，不编造）
        attempted: list[dict[str, object]] = []
        choice: ModelChoice | None = None
        layer_used = ""

        choice, layer_used, attempted = self._walk_layers(
            task_type=task_type,
            required_capabilities=required_capabilities,
            agent_id=agent_id,
            skill_ids=skill_ids,
            project_dir=project_dir,
            explicit_provider=explicit_provider,
            explicit_model=explicit_model,
            runtime_default=runtime_default,
        )
        if choice is None:
            return None

        decision = self._to_route_decision(choice, layer_used, attempted)
        self._emit_decided(choice, task_type)
        return decision

    def _walk_layers(
        self, *, task_type, required_capabilities, agent_id, skill_ids,
        project_dir, explicit_provider, explicit_model, runtime_default=None,
    ) -> tuple[ModelChoice | None, str, list[dict[str, object]]]:
        """逐层执行，返回 (命中的 choice, 命中层标, 逐层尝试记录)。

        ★ 尝试记录只记**路由层级**的未命中原因 —— 不记执行期失败（那是 Retry 的事）。

        ★ 2026-11-22 六层：Project **优先于** Agent（旧五层是 agent 先），
          Runtime 插在 Agent 之后、System Recommend 之前。
        """
        steps: list[tuple[str, Any]] = [
            ("L1-user-explicit",
             lambda: self._layer_user_explicit(explicit_provider, explicit_model)),
            ("L2-project-rule",
             lambda: self._layer_project_rule(project_dir, task_type)),
            ("L3-agent-policy",
             lambda: self._layer_agent_skill_policy(agent_id, skill_ids)),
            ("L4-runtime-default",
             lambda: self._layer_runtime_default(runtime_default)),
            ("L5-system-recommend",
             lambda: self._layer_system_recommendation(
                 required_capabilities,
                 _task_type_caps(task_type), task_type)),
            ("L6-fallback", lambda: self._layer_fallback()),
        ]
        attempted: list[dict[str, object]] = []
        for name, fn in steps:
            try:
                ch = fn()
            except UserExplicitError:
                raise                      # L1 非法 ⇒ 响亮抛出，不降级
            except Exception as exc:       # noqa: BLE001 — 单层异常 ⇒ 记原因后降级
                attempted.append({"layer": name, "outcome": "error",
                                  "reason": f"{type(exc).__name__}: {str(exc)[:160]}"})
                continue
            if ch is not None:
                return ch, name, attempted
            attempted.append({"layer": name, "outcome": "miss", "reason": "该层无命中"})
        return None, "", attempted

    def _to_route_decision(
        self, choice: ModelChoice, layer_used: str,
        attempted: list[dict[str, object]],
    ) -> RouteDecision:
        """ModelChoice → RouteDecision（本次唯一的转换点，decision_id 在此生成）。"""
        try:
            layer = RouteLayer(layer_used) if layer_used else RouteLayer.FALLBACK
        except ValueError:
            layer = RouteLayer.FALLBACK
        # 命中层之前的所有未命中层 = 路由层级降级来源
        fell_from = tuple(str(x["layer"]) for x in attempted
                          if x.get("outcome") in ("miss", "error"))
        est = None
        try:
            est = self._estimate_cost_for(choice.provider_id, choice.model_id)
        except Exception:  # noqa: BLE001 — 成本估算失败不影响决策
            est = None
        return RouteDecision(
            provider_id=choice.provider_id,
            model_id=choice.model_id,
            layer=layer,
            reason="; ".join(choice.reasons) if choice.reasons else "",
            fallback_from=fell_from,
            cost_estimate_usd=est,
            metadata={"score": choice.score, "choice_source": choice.source,
                      "choice_reasons": list(choice.reasons)},
            routing_policy=_current_policy_id(),
            decision_id=new_decision_id(),
            # ★ 只在真正降级过时才记明细；没降级就留空，不编造
            fallback_detail=tuple(attempted) if fell_from else (),
        )

    def _estimate_cost_for(self, provider_id: str, model_id: str | None) -> float | None:
        cat = self._model_catalog
        if cat is None or not model_id:
            return None
        info = cat.get_model(model_id)
        if info is None or info.cost is None:
            return None
        return info.cost.input_per_1k

    # ------------------------------------------------------------------ L1 User Explicit

    def _layer_user_explicit(
        self,
        explicit_provider: str | None,
        explicit_model: str | None,
    ) -> ModelChoice | None:
        """L1: 用户显式指定 → 校验存在+enabled+key → source="user-explicit"。

        provider 不存在/禁用 → 响亮 UserExplicitError (不静默降级);
        explicit_model 单独给出时经 ModelCatalog 反查 provider;
        provider 存在+enabled 但 key 缺失 → 降级下一层 (与其他层一致)。
        """
        if not explicit_provider and not explicit_model:
            return None
        plane = self._control_plane
        if plane is None:
            return None
        provider = explicit_provider
        model = explicit_model
        if provider is None and model:
            # 只给 model → 从 ModelCatalog 反查归属 provider
            info = self._model_catalog.get_model(model) if self._model_catalog else None
            if info is not None:
                provider = info.provider_id
        if not provider:
            return None
        pc = plane.get_provider(provider)
        if pc is None:
            raise UserExplicitError(
                f"L1: explicit provider {provider!r} not found in control plane"
            )
        if not pc.enabled:
            raise UserExplicitError(
                f"L1: explicit provider {provider!r} is disabled"
            )
        if not self._provider_usable(provider):
            return None  # 存在+enabled 但 key 缺失 → 降级 (与其他层一致)
        if model is None:
            cfg = plane.resolve_runtime_config(provider) or {}
            model = cfg.get("model")
        else:
            # ★ 2026-11-22（N-20）: 显式给的模型也必须属于该 Provider ——
            #   models.json 有 ≠ 这个 Provider 能用。不允许静默换一个模型 ✗
            cat = self._model_catalog
            if cat is not None and not cat.provider_declares(provider, str(model)):
                raise UserExplicitError(
                    f"L1: model {model!r} 不在 provider {provider!r} 声明的模型里"
                    f"（可用: {', '.join(cat.declared_models(provider)) or '无'}）")
        return self._make_choice(
            provider_id=provider,
            model_id=model,
            source=SOURCE_USER_EXPLICIT,
            reasons=[f"user explicit: provider={provider}, model={model or '(default)'}"],
        )

    # ------------------------------------------------------------------ L4 Runtime Default

    def _layer_runtime_default(self, runtime_default: str | None) -> ModelChoice | None:
        """L4: Runtime 目录定义声明的默认 provider（2026-11-22 新增层）。

        ★ 数据源复用 `providers.config.runtime_default_provider()`：
            `metadata.default_provider`（推荐）> 顶层 `provider`（历史兼容）
          两者都没有 ⇒ 调用方传 None ⇒ 本层跳过（生产 runtime 就是这种状态，
          **不得把"没配置"伪造成 L4 命中**）。

        ★ 只决定 Provider，Model 由该 Provider 声明集合内的路由规则选
          （不在这里用 models[0] 独立选模型）。
        """
        pid = str(runtime_default or "").strip()
        if not pid:
            return None                      # 未声明 ⇒ 跳过本层
        if not self._provider_usable(pid):
            return None                      # 不存在/禁用/key 不可解析 ⇒ 降级
        model = self._pick_model_for_provider(pid, None)
        if not model:
            return None
        return ModelChoice(
            provider_id=pid, model_id=model,
            reasons=[f"runtime default provider: {pid}"],
            source=SOURCE_RUNTIME_DEFAULT,
        )

    def _pick_model_for_provider(self, provider_id: str,
                                 preferred: str | None) -> str | None:
        """在该 Provider **声明集合**内选模型（不跨 Provider、不猜）。

        规则（确定性）：
          ① preferred 给了且合法 ⇒ 用它
          ② 否则用 catalog 里该 Provider 的声明模型（按 model_id 字典序，确定性）
          ③ 都没有 ⇒ None（调用方明确失败）
        ★ 与 L5 的 `suggest()` 不同：这里不按成本排序，只保证"是这个 Provider 的"。
        """
        plane = self._control_plane
        if plane is None:
            return None
        pc = plane.get_provider(provider_id)
        declared = [str(x) for x in ((pc.models if pc else None) or [])]
        if not declared:
            return None
        if preferred and str(preferred) in declared:
            return str(preferred)
        # catalog 里也登记过的优先（有元数据），否则退回声明顺序首个
        cat = self._model_catalog
        if cat is not None:
            for mid in sorted(declared):
                if cat.get_model(mid) is not None:
                    return mid
        return declared[0]

    # ------------------------------------------------------------------ L3 Agent/Skill Policy

    def _layer_agent_skill_policy(
        self,
        agent_id: str | None,
        skill_ids: list[str] | None,
    ) -> ModelChoice | None:
        """L2: Agent/Skill 策略 — Agent Policy > Skill Policy。

        决策语义 (设计 §3):
        1. agent.yaml preferred 可解析 → 用它
        2. 否则遍历 agent.skills[] 的 skill.yaml, 第一个 preferred 可解析 → 用它
        3. preferred 不可用 (key 缺失/禁用) → 该策略 fallback 链依次尝试
        4. 全部未命中 → None (降级 L3)
        """
        if not agent_id and not skill_ids:
            return None
        # 1+3: Agent 策略 (preferred → fallback 链)
        if agent_id:
            policy = self._policy_store.load_agent_policy(agent_id)
            if policy is not None:
                choice = self._try_rule(policy.preferred, SOURCE_AGENT_SKILL_POLICY)
                if choice is not None:
                    return choice
                for rule in policy.fallback:
                    choice = self._try_rule(rule, SOURCE_AGENT_SKILL_POLICY)
                    if choice is not None:
                        return choice
        # 2+3: Skill 策略 (按 skills 顺序, 第一个命中即返回)
        for skill_id in skill_ids or []:
            policy = self._policy_store.load_skill_policy(skill_id)
            if policy is None:
                continue
            choice = self._try_rule(policy.preferred, SOURCE_AGENT_SKILL_POLICY)
            if choice is not None:
                return choice
            for rule in policy.fallback:
                choice = self._try_rule(rule, SOURCE_AGENT_SKILL_POLICY)
                if choice is not None:
                    return choice
        return None

    # ------------------------------------------------------------------ L2 Project Rule

    def _layer_project_rule(
        self,
        project_dir: str | Path | None,
        task_type: str | None,
    ) -> ModelChoice | None:
        """L2: **OS Project 配置**的路由策略（2026-11-22 六层裁决）。

        ★ 权威位置（不可绕过）: `~/.factory/projects/<pid>/project.yaml`
          仓库目录下的 `<repo>/project.yaml` **不再是**路由策略权威
          （它只描述仓库自身的 language / tech_stack）。

        两套 schema（规范格式优先，**整体**优先不混字段）:
          ① `llm.routing`            —— 规范格式（能表达 provider + model + fallback）
          ② `runtime_preferences`    —— 旧格式（只有 provider / runtime）
          两者同时存在 ⇒ 用 ①，并对 ② 发明确告警（不删除、不迁移）

        旧格式只给 provider 时，Model 由 Router 在该 Provider **声明集合**内选
          （`_pick_model_for_provider`），不再用 models[0]。
        """
        pdir = self._resolve_os_project_dir(project_dir)
        if pdir is None:
            return None
        cfg = self._load_project_yaml(pdir)
        if cfg is None:
            return None

        legacy = cfg.get("runtime_preferences")
        modern = (cfg.get("llm") or {}).get("routing") if isinstance(
            cfg.get("llm"), dict) else None

        if isinstance(modern, dict) and modern:
            if isinstance(legacy, dict) and legacy:
                # ★ 冲突告警：两套 schema 同时存在，规范格式整体优先
                logger.warning(
                    "llm_router: project %s 同时存在 llm.routing 与 runtime_preferences "
                    "—— 按裁决使用 llm.routing（旧字段忽略，未删除）", pdir)
            return self._project_rule_from_modern(modern, task_type)

        if isinstance(legacy, dict) and legacy:
            return self._project_rule_from_legacy(legacy, task_type)
        return None

    def _resolve_os_project_dir(self, project_dir: str | Path | None) -> Path | None:
        """把调用方给的路径解析成 **OS 项目目录**（`~/.factory/projects/<pid>`）。

        接受三种输入：
          · 已是 OS 项目目录（含 project.yaml）⇒ 原样
          · 仓库工作目录 ⇒ 反查它属于哪个 OS 项目（按 `.factory` 项目库登记的仓库路径）
          · None ⇒ 不走本层

        ★ 绝不直接读仓库里的 project.yaml 当路由策略 —— 那是第二个权威 ✗
        """
        if project_dir is None:
            return None
        p = Path(project_dir)
        # ① 本身就是 OS 项目目录
        if (p / "project.yaml").is_file() and "projects" in str(p):
            return p
        # ② 仓库目录 ⇒ 找对应的 OS 项目
        try:
            root = self._factory_root
            if root is None:
                # 从 ControlPlane 的 providers.json 反推（<root>/providers.json）
                pf = getattr(self._control_plane, "_providers_file", None)
                root = (Path(pf).parent if pf else Path.home() / ".factory")
            projs = Path(root) / "projects"
            if not projs.is_dir():
                return None
            target = p.resolve()
            for cand in sorted(projs.iterdir()):
                y = cand / "project.yaml"
                if not y.is_file():
                    continue
                data = self._load_project_yaml(cand) or {}
                repo = str(data.get("repository") or "").strip()
                if repo and Path(repo).resolve() == target:
                    return cand
        except Exception:  # noqa: BLE001 — 反查失败 ⇒ 不走本层（不猜）
            return None
        return None

    def _load_project_yaml(self, project_dir: Path) -> dict[str, Any] | None:
        """读 OS 项目目录的 project.yaml（缺失/损坏 ⇒ None，失败安全）。"""
        path = Path(project_dir) / "project.yaml"
        if not path.is_file():
            return None
        try:
            raw = yaml.safe_load(path.read_text(encoding="utf-8"))
        except (OSError, yaml.YAMLError) as exc:
            logger.warning("llm_router: unreadable project.yaml %s: %s", path, exc)
            return None
        return raw if isinstance(raw, dict) else None

    def _project_rule_from_modern(self, routing: dict[str, Any],
                                  task_type: str | None) -> ModelChoice | None:
        """规范格式 `llm.routing`：task_types 优先，缺省 default。"""
        rule = None
        tt = (routing.get("task_types") or {})
        if task_type and isinstance(tt, dict) and task_type in tt:
            rule = tt[task_type]
        if rule is None:
            rule = routing.get("default")
        if not isinstance(rule, dict):
            return None
        return self._rule_to_choice(rule, SOURCE_PROJECT_RULE)

    def _project_rule_from_legacy(self, prefs: dict[str, Any],
                                  task_type: str | None) -> ModelChoice | None:
        """旧格式 `runtime_preferences.<task_type>.provider`（只有 provider / runtime）。

        ★ 只取 provider；Model 由 `_pick_model_for_provider` 在该 Provider
          的**声明集合**内选 —— 不再用 models[0] 兜底。
        """
        key = task_type or "feature"
        entry = prefs.get(key)
        if not isinstance(entry, dict):
            # 兼容：有些项目直接写 {"provider": "x"} 不按 task_type 分组
            entry = prefs if "provider" in prefs else None
        if not isinstance(entry, dict):
            return None
        pid = str(entry.get("provider") or "").strip()
        if not pid or not self._provider_usable(pid):
            return None
        model = self._pick_model_for_provider(pid, str(entry.get("model") or "") or None)
        if not model:
            return None
        return ModelChoice(
            provider_id=pid, model_id=model,
            reasons=[f"project runtime_preferences[{key}].provider={pid}"],
            source=SOURCE_PROJECT_RULE,
        )

    def _rule_to_choice(self, rule: dict[str, Any], source: str) -> ModelChoice | None:
        """{provider, model} dict → ModelChoice（provider/model 都要合法性校验）。"""
        pid = str(rule.get("provider") or "").strip()
        mid = str(rule.get("model") or "").strip() or None
        if pid:
            if not self._provider_usable(pid):
                return None
            chosen = self._pick_model_for_provider(pid, mid)
            if not chosen:
                return None
            return ModelChoice(provider_id=pid, model_id=chosen,
                               reasons=[f"{source}: provider={pid} model={mid or '(auto)'}"],
                               source=source)
        if mid:
            # 只给了 model ⇒ 反查归属 provider（必须合法且属于其声明集合）
            cat = self._model_catalog
            info = cat.get_model(mid) if cat is not None else None
            if info is None or not self._provider_usable(info.provider_id):
                return None
            if cat is not None and not cat.provider_declares(info.provider_id, mid):
                return None
            return ModelChoice(provider_id=info.provider_id, model_id=mid,
                               reasons=[f"{source}: model={mid}"], source=source)
        return None

    # ------------------------------------------------------------------ L5 System Recommendation

    def _layer_system_recommendation(
        self,
        required_capabilities: list[str] | None,
        task_type_caps: tuple[str, ...] = (),
        task_type: str | None = None,
    ) -> ModelChoice | None:
        """L5: `ModelCatalog.suggest()` 取第一个可用候选（2026-11-22 六层裁决）。

        ★ 裁决：L5 **正式使用 `suggest()`**，不保留 `models[0]` 作为业务模型选择规则。
          这是已批准的行为变更（`run --plan` 原先用 `models[0]`，现在走推荐）。

        排序真相（`model_catalog.py:suggest` 实测）：
          能力命中数降序 → 成本(input_per_1k, 缺失=+inf) 升序 → model_id 字典序
          ⇒ **成本是主要因素，能力命中数在严格过滤下恒等**
          ⇒ 因此**不能**把结果描述成"综合最优"，只能说"在当前过滤条件下的确定性首选项"。

        合法性：N-20 已令 `suggest()` 只返回 Provider **声明集合**内的模型；
          这里再筛一次 `_provider_usable`（enabled + key 可解析）。
        无候选 ⇒ 返回 None（不伪造推荐成功，不回落 models[0]）。
        """
        catalog = self._model_catalog
        if catalog is None:
            return None
        # ★ 2026-11-22（F4-②）: 合并调用方显式要求 + task_type 推导出的能力要求。
        #   两者取并集（都要求全部命中）；都为空 ⇒ 不做能力过滤（通用推荐）。
        _caps: list[str] = list(required_capabilities or [])
        for c in task_type_caps:
            if c not in _caps:
                _caps.append(c)
        try:
            candidates = catalog.suggest(required_capabilities=_caps or None)
        except Exception:  # noqa: BLE001 — 失败安全: 目录异常 → 降级 L6
            return None
        for cand in candidates:
            if self._provider_usable(cand.provider_id):
                _tt = resolve_task_type(task_type)
                _why = f"task_type 状态={_tt.state.value}: {_tt.reason}"
                return ModelChoice(
                    model_id=cand.model_id,
                    provider_id=cand.provider_id,
                    score=cand.score,
                    reasons=list(cand.reasons) + [
                        f"layer: {SOURCE_SYSTEM_RECOMMENDATION}",
                        f"policy: {_current_policy_id()} 排序=能力命中↓/成本↑/model_id↑，非综合最优评分",
                        _why,
                    ],
                    source=SOURCE_SYSTEM_RECOMMENDATION,
                )
        return None

    # ------------------------------------------------------------------ L6 Fallback

    def _layer_fallback(self) -> ModelChoice | None:
        """L6: `selected_provider_id()` → 链中第一个 enabled+key 的 Provider。

        ★ 2026-11-22（六层裁决）: **不再用 `models[0]` 选模型**。
          改为在该 Provider 的**声明集合**内选（`_pick_model_for_provider`）；
          没有合法模型 ⇒ 返回 None（由调用方明确失败，不伪造决策）。
        """
        plane = self._control_plane
        if plane is None:
            return None
        pid = plane.selected_provider_id()
        if pid is None:
            return None
        model = self._pick_model_for_provider(pid, None)
        if not model:
            return None
        return self._make_choice(
            provider_id=pid,
            model_id=model,
            source=SOURCE_FALLBACK,
            reasons=[f"fallback: first enabled provider {pid!r}（model 取自其声明集合）"],
        )

    # ------------------------------------------------------------------ 配置读取 (失败安全)

    def load_project_rules(self, project_dir: str | Path) -> ProjectLlmConfig | None:
        """project.yaml 读取: <project_dir>/project.yaml 的 llm.routing。

        缺失 → None; 损坏/非法 → warning + None (失败安全, 降级 L4)。
        """
        path = Path(project_dir) / "project.yaml"
        if not path.exists():
            return None
        try:
            text = path.read_text(encoding="utf-8")
        except OSError as exc:
            logger.warning("llm_router: unreadable project.yaml: %s (%s)", path, exc)
            return None
        try:
            raw = yaml.safe_load(text)
        except yaml.YAMLError as exc:
            logger.warning("llm_router: corrupt project.yaml: %s (%s)", path, exc)
            return None
        if not isinstance(raw, dict):
            return None
        llm = raw.get("llm")
        if not isinstance(llm, dict):
            return None
        try:
            return ProjectLlmConfig.model_validate(llm)
        except ValidationError as exc:
            logger.warning("llm_router: invalid project.yaml routing: %s (%s)", path, exc)
            return None

    # ------------------------------------------------------------------ 决策审计

    def _emit_decided(self, choice: ModelChoice, task_type: str | None) -> None:
        """router.decided 事件: {provider_id, model_id, source, reason, score}。

        内存 decided_events 恒记录 (G 验收); event_logger 落库失败安全。
        """
        event = {
            "provider_id": choice.provider_id,
            "model_id": choice.model_id,
            "source": choice.source,
            "reason": " | ".join(choice.reasons or []),
            "score": choice.score,
        }
        if task_type:
            event["task_type"] = task_type
        self.decided_events.append(event)
        if self._event_logger is None:
            return
        try:
            record = getattr(self._event_logger, "record", None)
            if record is None:
                return
            record(EVENT_DECIDED, source="router", payload=event)
        except Exception:  # noqa: BLE001 — 审计失败安全: 不拖垮决策
            logger.debug("llm_router: audit emit failed (ignored)")

    # ------------------------------------------------------------------ 内部

    def _try_rule(self, rule: RouterRule | None, source: str) -> ModelChoice | None:
        """单条规则尝试: provider 可用 (enabled+key) → ModelChoice; 否则 None。

        rule.provider 缺省 → ControlPlane 默认 (selected_provider_id);
        rule.model 缺省 → 该 provider 默认模型 (resolve_runtime_config)。
        """
        if rule is None:
            return None
        plane = self._control_plane
        if plane is None:
            return None
        provider = rule.provider
        if provider is None:
            provider = plane.selected_provider_id()  # ControlPlane 默认
            if provider is None:
                return None
        if not self._provider_usable(provider):
            return None
        model = rule.model
        if model is None:
            cfg = plane.resolve_runtime_config(provider) or {}
            model = cfg.get("model")
        return self._make_choice(
            provider_id=provider,
            model_id=model,
            source=source,
            reasons=[f"{source}: rule model={rule.model or '(default)'}"],
        )

    def _provider_usable(self, provider_id: str) -> bool:
        """provider 可用性: 存在 + enabled + key 可解析 (ollama 本地无需 key)。"""
        plane = self._control_plane
        if plane is None:
            return False
        pc = plane.get_provider(provider_id)
        if pc is None or not pc.enabled:
            return False
        if provider_id == "ollama":
            return True
        return bool(plane.resolve_api_key(provider_id))

    def _make_choice(
        self,
        *,
        provider_id: str,
        model_id: str | None,
        source: str,
        reasons: list[str],
    ) -> ModelChoice:
        """统一 ModelChoice 构造 (L1/L2/L3/L5: score=None, reasons 前缀 layer)。

        model_id 为空 → "" (ModelChoice.model_id 非空契约; 调用方装配时
        resolve_runtime_config 仍会取 provider 默认模型兜底)。
        """
        return ModelChoice(
            model_id=model_id or "",
            provider_id=provider_id,
            score=None,
            reasons=[f"layer: {source}"] + reasons,
            source=source,
        )
