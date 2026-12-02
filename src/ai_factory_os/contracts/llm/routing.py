"""llm.routing — 路由的【问】与【答】契约。零依赖。

RouteRequest 是**问**（这一次任务需要什么）；RouteDecision 是**答**
（用哪个 provider/model、按哪一层选的、为什么、降级路径）。

★ 核心只认这两个结构 —— 不认识 L1~L5 策略，也不 import 任何路由实现。
  智能路由因此是【可替换的决策器】: 换实现（或换成独立产品）核心零改动。
  RouteLayer 仅用于审计与解释（"按哪层选的"），不是策略本身的实现。
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass, field, replace
from enum import Enum

#: 六层决策链的层标（2026-11-22 R-01 六层裁决；仅作标记，不含策略逻辑）。
#:
#: ★ 层序不可更改（架构裁决）：
#:   L1 Explicit > L2 Project > L3 Agent > L4 Runtime > L5 System Recommend > L6 Fallback
#:   注意 Project **优先于** Agent（旧 ProviderSelector 是 project > agent，一致）；
#:   旧五层曾把 agent 排在 project 之前，本次按裁决纠正。
ROUTE_LAYERS: tuple[str, ...] = (
    "L1-user-explicit",
    "L2-project-rule",
    "L3-agent-policy",
    "L4-runtime-default",
    "L5-system-recommend",
    "L6-fallback",
)


class RouteLayer(str, Enum):
    """决策来自哪一层 —— 审计与可解释的载体。"""

    USER_EXPLICIT = "L1-user-explicit"
    PROJECT_RULE = "L2-project-rule"
    AGENT_POLICY = "L3-agent-policy"
    RUNTIME_DEFAULT = "L4-runtime-default"
    SYSTEM_RECOMMEND = "L5-system-recommend"
    FALLBACK = "L6-fallback"


#: 旧五层的层标 → 新六层层标（**只用于解释历史记录**，不用于产生新决策）。
#:
#: ★ 2026-11-22: 六层改造把 L2/L3 顺序对调、并插入 Runtime。
#:   历史 RouteDecision 记录里的 `layer` 字符串是**当时的真实语义**，
#:   转成新枚举时会给出错误的层号（旧 L2-agent-policy 在新体系里是 L3）。
#:   因此：
#:     · 新决策一律用新层标
#:     · 读历史记录时**保持原字符串**，不重写、不重新解释（见 `parse_layer_strict`）
LEGACY_LAYER_MAP: dict[str, str] = {
    "L1-user-explicit": "L1-user-explicit",      # 层号未变
    "L2-agent-policy": "L2-agent-policy",        # 旧 L2 = agent（新体系里是 L3）
    "L3-project-rule": "L3-project-rule",        # 旧 L3 = project（新体系里是 L2）
    "L4-system-recommend": "L4-system-recommend",  # 旧 L4 = recommend（新体系里是 L5）
    "L5-fallback": "L5-fallback",                # 旧 L5 = fallback（新体系里是 L6）
}


def parse_layer_strict(layer: str) -> RouteLayer | None:
    """把层标字符串解析成**当前**枚举；旧五层标 → None（不猜、不重映射）。

    ★ 历史记录的原字符串必须原样保留：
      旧 "L2-agent-policy" 在新体系里对应的是 L3，若强行映射成
      `RouteLayer.AGENT_POLICY`（值为 "L3-agent-policy"），
      那个历史记录的层标就被"改写"了 ⇒ 审计失真 ✗
      ⇒ 读历史时保留 raw 字符串，只对**新决策**做枚举化。
    """
    try:
        return RouteLayer(layer)
    except ValueError:
        return None


def is_legacy_layer(layer: str) -> bool:
    """该层标是否来自旧五层体系（历史记录）。"""
    return layer in LEGACY_LAYER_MAP and parse_layer_strict(layer) is None


@dataclass(frozen=True)
class RouteRequest:
    """路由的问 —— 这一次任务需要什么。"""

    task_type: str = ""
    #: 必需能力（如 ("reasoning",) / ("tool_call",)）—— 决策器据此筛模型。
    required_capabilities: tuple[str, ...] = ()
    #: L1 用户显式指定（显式但不存在/禁用 → 决策器应响亮报错，不静默降级）。
    explicit_provider: str | None = None
    explicit_model: str | None = None
    project_id: str = ""
    agent_id: str = ""
    skill_id: str = ""
    #: 预估上下文长度（用于挑上下文窗口足够的模型）。
    context_tokens: int | None = None
    #: 剩余预算（USD）；决策器可选据此降级到更便宜的模型。
    budget_remaining_usd: float | None = None

    @property
    def is_explicit(self) -> bool:
        """是否用户显式指定（决定"失败应响亮还是可降级"）。"""
        return bool(self.explicit_provider or self.explicit_model)


@dataclass(frozen=True)
class RouteDecision:
    """路由的答 —— 用哪个、按哪层选的、为什么、降级路径。

    ★ 2026-11-22（R-01 架构裁决）: 本类是**唯一**的生产路由决策契约。
      所有执行入口（exec run / chat / complete_text / run --plan）必须消费它，
      Runtime / Adapter / 子进程**不得**再独立选择 model。

    字段语义（不要混用）：
      · layer          决策来自哪一层（L1–L5）—— 审计与解释用
      · reason         为什么选它（人可读）
      · fallback_from  **路由层级降级**来源（如 L4 未命中 → 落到 L5）。只记层次，
                       **不记执行期失败**（执行期重试是独立立项，见 R-01 裁决）
      · fallback_detail 路由决策内部的降级结构化信息（逐层未命中的原因）。
                       **不与 fallback_from 重复表达**；没有结构化信息就留空，
                       绝不编造记录。
      · routing_policy 产生本决策时**实际生效**的策略版本标识。
                       必须对应真实执行的策略，不能写死字符串充数。
      · decision_id    一次决策**创建时**生成的稳定 id，写在执行记录里供追溯。
                       注意：读取 / 转换兼容视图**不得**重新生成。

    ★ Core 契约纯净性：本模块只用 stdlib dataclass，
      **不得** import pydantic / ModelCatalog / 任何实现类。
    """

    provider_id: str
    model_id: str | None
    layer: RouteLayer
    reason: str = ""
    #: 曾尝试但失败的 provider（降级链轨迹）—— 审计可查"为什么不是首选"。
    fallback_from: tuple[str, ...] = ()
    cost_estimate_usd: float | None = None
    metadata: dict[str, object] = field(default_factory=dict)
    #: ★ 2026-11-22 新增（全部有默认值 ⇒ 旧构造点无需改动）
    routing_policy: str = ""
    decision_id: str = ""
    fallback_detail: tuple[dict[str, object], ...] = ()

    @property
    def is_fallback(self) -> bool:
        """是否发生过降级（至少尝试过一个失败的候选）。"""
        return bool(self.fallback_from)

    def to_model_choice(self) -> dict[str, object]:
        """旧 `ModelChoice` 的**兼容视图**（返回纯 dict，不 import pydantic）。

        ★ 保留旧字段：`model_id` / `provider_id` / `score` / `reasons` / `source`。
          需要真 `ModelChoice` 对象的调用者自行 `ModelChoice(**d.to_model_choice())`，
          这样 Core 契约层不必认识 pydantic。

        ★ 视图是**只读投影**：不生成新 decision_id，字段全部从本对象映射而来。
        """
        md = self.metadata or {}
        _r = md.get("choice_reasons")
        reasons: list[object] = list(_r) if isinstance(_r, (list, tuple)) else []
        if not reasons and self.reason:
            reasons = [self.reason]
        return {
            "model_id": self.model_id or "",
            "provider_id": self.provider_id,
            "score": md.get("score"),
            "reasons": reasons,
            "source": str(md.get("choice_source") or self.layer.value),
        }

    def with_decision_id(self, decision_id: str) -> RouteDecision:
        """返回带 decision_id 的副本（用于创建时补 id；不改原对象）。"""
        return replace(self, decision_id=decision_id)

    def to_dict(self) -> dict[str, object]:
        """稳定序列化（供执行记录 / API / 审计落盘）。

        ★ `layer` 原样输出枚举值或原始字符串 —— 历史记录读出来再序列化时
          不得被"升级"成新层号。
        """
        return {
            "decision_id": self.decision_id,
            "provider_id": self.provider_id,
            "model_id": self.model_id,
            "layer": self.layer.value if isinstance(self.layer, RouteLayer) else str(self.layer),
            "reason": self.reason,
            "routing_policy": self.routing_policy,
            "fallback_from": list(self.fallback_from),
            "fallback_detail": [dict(x) for x in self.fallback_detail],
            "cost_estimate_usd": self.cost_estimate_usd,
            "metadata": dict(self.metadata),
        }


def new_decision_id() -> str:
    """生成稳定的决策 id（形如 `RTD-xxxxxxxxxx`）。

    ★ 只在**创建决策时**调用一次；读取 / 转兼容视图不得再调用，
      否则同一次决策会得到多个 id，执行记录就关联不上了。
    """
    return f"RTD-{uuid.uuid4().hex[:10]}"
