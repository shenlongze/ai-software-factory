"""Capability Contract —— 能力词表唯一权威 + 三来源校验（D3，2026-11-22）。

## 为什么要这个模块

系统里存在**三类**与 capability 有关的数据，语义不同，但必须共用**同一份词表**：

| 类型 | 位置 | 语义 | 主体 |
|---|---|---|---|
| A | `definitions.DEFAULT_CAPABILITY_PROFILES` | Provider 级**估算质量分** 0-1 | Provider |
| B | `models.json[*].capabilities` | 模型级**能力标签** | Model |
| C | `GENERATION_TYPES[*].capabilities` | 业务任务**能力需求** | Task |

历史上三处各自维护，已经出现真实不一致：
`A` 的 hermes 矩阵含 `"analysis"`，而 `B` 的模型从不声明它，
`C` 的 `research` 却要求 `"analysis"` ⇒ `research` 永远无法匹配 ⇒
上一轮被静默降级成"通用推荐"。

## 唯一权威

`CAPABILITY_VOCABULARY` 定义在
`ai_factory_os/infrastructure/llm/providers/router.py`（L5 实际消费它的地方），
本模块**引用**它，不另立一份（逻辑唯一性）。

## 校验什么

1. **集合校验**：三个来源用到的 capability 必须 ⊆ 词表。
2. **主体校验**（不只是字符串集合）：
   - Provider 估算矩阵的键必须 |allowed_providers|（模型能力不对 Provider 有意义时排除）
   - 模型声明必须是 |can_be_model_declared
   - 任务需求必须是 |can_be_task_requirement
3. **冲突分类**：区分 `ILLEGAL`（词表外）与 `NOT_APPLICABLE`（词表内但主体不适用）。

## 不做什么

- 不修改任何数据（只报告）。
- 不裁决 `analysis` 是否合法（那是产品语义，见 CONTRACT_BLOCKED）。
"""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass, field

# ------------------------------------------------------------------ 唯一词表引用
#: ★ 唯一权威词表（引用 router 处的定义，不复制）
from ai_factory_os.infrastructure.llm.providers.router import (
    CAPABILITY_VOCABULARY,
    GENERATION_TYPES_CAPABILITIES,
)

# ------------------------------------------------------------------ 契约定义

#: capability → 契约元数据。
#: `can_be_model_declared` / `can_be_provider_estimated` / `can_be_task_requirement`
#: 是**主体适用性**，不是同义词——同一标签在不同主体下含义不同。
CAPABILITY_CONTRACT: dict[str, dict[str, object]] = {
    "chat": {
        "name": "对话",
        "semantics": "多轮自然语言对话",
        "can_be_model_declared": True,
        "can_be_provider_estimated": True,
        "can_be_task_requirement": True,
        "lifecycle": "ACTIVE",
    },
    "generation": {
        "name": "生成",
        "semantics": "产出较长结构化文本（文档/PRD/设计）",
        "can_be_model_declared": True,
        "can_be_provider_estimated": True,
        "can_be_task_requirement": True,
        "lifecycle": "ACTIVE",
    },
    "code": {
        "name": "编码",
        "semantics": "读懂与生成源代码",
        "can_be_model_declared": True,
        "can_be_provider_estimated": True,
        "can_be_task_requirement": True,
        "lifecycle": "ACTIVE",
    },
    "reasoning": {
        "name": "推理",
        "semantics": "多步逻辑推演、问题分解与因果判断",
        "can_be_model_declared": True,
        "can_be_provider_estimated": True,
        "can_be_task_requirement": True,
        "lifecycle": "ACTIVE",
    },
    "vision": {
        "name": "视觉",
        "semantics": "理解图像输入",
        "can_be_model_declared": True,
        "can_be_provider_estimated": True,
        "can_be_task_requirement": True,
        "lifecycle": "ACTIVE",
    },
    "tool_use": {
        "name": "工具调用",
        "semantics": "按结构化 schema 发起工具/函数调用",
        "can_be_model_declared": True,
        "can_be_provider_estimated": True,
        "can_be_task_requirement": True,
        "lifecycle": "ACTIVE",
    },
}

#: 已知冲突：这些标签在**某来源**被使用，但尚未进入契约词表。
#: 登记为 PENDING_OWNER_DECISION，不是"合法"，也不是"可以自行加"。
PENDING_CAPABILITIES: dict[str, dict[str, str]] = {
    "analysis": {
        "used_in": "definitions.py DEFAULT_CAPABILITY_PROFILES['hermes'].matrix "
                   "= 0.6（Provider 级估算分）; "
                   "generation.py GENERATION_TYPES['research'].capabilities",
        "status": "PENDING_OWNER_DECISION",
        "why_blocked": (
            "① 没有模型在 models.json 中声明它，无法证明有任何模型具备该能力；"
            "② 无代码或文档证明 analysis ≡ reasoning，不能映射；"
            "③ 它是 Provider 级估算矩阵里的历史键，混入模型能力标签属跨主体误用。"
        ),
        "options": (
            "A. 把 analysis 正式纳入词表并为相关模型补声明（需产品裁决其语义）；"
            "B. 删除 hermes 矩阵里的 analysis 键，并把 research 的能力需求改为现有合法能力；"
            "C. research 保持 CONTRACT_BLOCKED，正式执行阻断直到裁决。"
        ),
        "recommended": "C（本轮实现）+ 长期选 A 或 B 需所有者决定",
    },
}

# ------------------------------------------------------------------ 校验实现


@dataclass
class CapabilityIssue:
    """一条契约违规。"""

    severity: str           # ILLEGAL | NOT_APPLICABLE | PENDING
    source: str             # 来源标识（文件/结构名）
    subject: str            # 主体（provider id / model id / task_type）
    capability: str
    detail: str

    def to_dict(self) -> dict[str, str]:
        return {
            "severity": self.severity, "source": self.source,
            "subject": self.subject, "capability": self.capability,
            "detail": self.detail,
        }


@dataclass
class CapabilityReport:
    """校验结果汇总。"""

    issues: list[CapabilityIssue] = field(default_factory=list)

    @property
    def illegal(self) -> list[CapabilityIssue]:
        return [i for i in self.issues if i.severity == "ILLEGAL"]

    @property
    def not_applicable(self) -> list[CapabilityIssue]:
        return [i for i in self.issues if i.severity == "NOT_APPLICABLE"]

    @property
    def pending(self) -> list[CapabilityIssue]:
        return [i for i in self.issues if i.severity == "PENDING"]

    @property
    def has_blocking_issue(self) -> bool:
        """ILLEGAL / NOT_APPLICABLE 是硬违规；PENDING 是待裁决，不算违规。"""
        return bool(self.illegal or self.not_applicable)

    def to_dict(self) -> dict[str, object]:
        return {
            "vocabulary": sorted(CAPABILITY_VOCABULARY),
            "illegal": [i.to_dict() for i in self.illegal],
            "not_applicable": [i.to_dict() for i in self.not_applicable],
            "pending": [i.to_dict() for i in self.pending],
            "blocking": self.has_blocking_issue,
        }


#: ★ 能力标签别名表（2026-11-22 实测发现的真实分裂）。
#:
#: 历史原因：Provider 能力矩阵（`definitions.py` / `gateway.py`）用**连字符**
#: `tool-use`，而模型声明（生产 `models.json`）用**下划线** `tool_use`。
#: 二者指同一能力，但字符串不同 ⇒ 跨来源比较必然误判。
#:
#: 处理原则：
#:   · **不迁移生产数据**（providers.json/models.json 不动）
#:   · 校验时把别名归一到规范名（`tool_use`），于是两套写法都能被正确识别
#:   · 归一后的能力必须都在 `CAPABILITY_VOCABULARY` 内
CAPABILITY_ALIASES: dict[str, str] = {
    "tool-use": "tool_use",
    "tooluse": "tool_use",
}


def canonical_capability(cap: str) -> str:
    """能力标签 → 规范名（★ 必须用于任何跨来源比较）。"""
    c = str(cap or "").strip()
    return CAPABILITY_ALIASES.get(c, c)


def _subject_rule(kind: str) -> str:
    return {
        "model": "can_be_model_declared",
        "provider": "can_be_provider_estimated",
        "task": "can_be_task_requirement",
    }.get(kind, "can_be_task_requirement")


def check_capabilities(
    caps: Iterable[str], *, source: str, subject: str, kind: str,
) -> list[CapabilityIssue]:
    """校验一组 capability（★ 集合 + 主体适用性双重校验）。

    Args:
        caps: 待校验的 capability 标签
        source: 来源标识（如 "models.json" / "GENERATION_TYPES"）
        subject: 主体（model_id / provider_id / task_type）
        kind: "model" | "provider" | "task"
    """
    rule_key = _subject_rule(kind)
    out: list[CapabilityIssue] = []
    for c in caps:
        raw = str(c).strip()
        if not raw:
            continue
        # ★ 先归一别名（tool-use → tool_use），再做词表与主体校验
        cap = canonical_capability(raw)
        if cap in PENDING_CAPABILITIES:
            out.append(CapabilityIssue(
                "PENDING", source, subject, cap,
                PENDING_CAPABILITIES[cap]["status"] + " —— "
                + PENDING_CAPABILITIES[cap]["why_blocked"]))
            continue
        if cap not in CAPABILITY_VOCABULARY:
            out.append(CapabilityIssue(
                "ILLEGAL", source, subject, cap,
                f"不在 CAPABILITY_VOCABULARY {sorted(CAPABILITY_VOCABULARY)} 内"))
            continue
        meta = CAPABILITY_CONTRACT.get(cap) or {}
        if not meta.get(rule_key, False):
            out.append(CapabilityIssue(
                "NOT_APPLICABLE", source, subject, cap,
                f"{cap!r} 不适用于主体类型 {kind!r}（{rule_key}=False）"))
    return out


def validate_model_capabilities(models: dict[str, dict]) -> CapabilityReport:
    """校验 models.json 的模型能力声明。"""
    rep = CapabilityReport()
    for mid, m in (models or {}).items():
        for c in (m or {}).get("capabilities") or []:
            rep.issues.extend(check_capabilities(
                [c], source="models.json", subject=str(mid), kind="model"))
    return rep


def validate_provider_profiles(profiles: dict[str, object]) -> CapabilityReport:
    """校验 DEFAULT_CAPABILITY_PROFILES 的能力键。

    ★ 这是最早发现冲突的地方：hermes matrix 的 `analysis` 不在词表内。
    """
    rep = CapabilityReport()
    for pid, prof in (profiles or {}).items():
        matrix = getattr(prof, "matrix", None) or {}
        for c in matrix:
            rep.issues.extend(check_capabilities(
                [c], source="DEFAULT_CAPABILITY_PROFILES",
                subject=str(pid), kind="provider"))
    return rep


def validate_generation_types(gen_types: dict[str, dict] | None = None) -> CapabilityReport:
    """校验 GENERATION_TYPES 的任务能力需求。"""
    rep = CapabilityReport()
    src = gen_types if gen_types is not None else GENERATION_TYPES_CAPABILITIES
    for tt, caps in (src or {}).items():
        for c in caps or []:
            rep.issues.extend(check_capabilities(
                [c], source="GENERATION_TYPES", subject=str(tt), kind="task"))
    return rep


def validate_all(
    *, models: dict[str, dict] | None = None,
    profiles: dict[str, object] | None = None,
    gen_types: dict[str, dict] | None = None,
) -> CapabilityReport:
    """三来源统一校验（CI 入口）。"""
    rep = CapabilityReport()
    if models is not None:
        rep.issues.extend(validate_model_capabilities(models).issues)
    if profiles is not None:
        rep.issues.extend(validate_provider_profiles(profiles).issues)
    r3 = validate_generation_types(gen_types)
    rep.issues.extend(r3.issues)
    return rep
