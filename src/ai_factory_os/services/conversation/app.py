"""src/ai_factory_os/services/conversation/app.py — Conversation Application Layer (S49/Phase 5)。

CLI / API / WebUI 的**唯一**业务入口 (S49 §十三/§十四):
```
CLI ───┐
       │
WebUI ─┼──→ ConversationApplicationService / ProductUnderstandingService
       │
API ───┘
```

组件:
- ConversationApplicationService — conversation 生命周期 (create/get/messages/close)
- ProductUnderstandingService — 自然语言 → Understanding 更新 (唯一解释入口):
    process_user_message(text) = 追加消息 → interpreter 抽取 facts → upsert → 回复
- InterpretationResult / Interpreter — 解释协议 (测试注入确定性 interpreter;
  生产接 LLM 适配器, 见 real-llm-execution-validation 经验: 解释失败必须显式降级)
- default_interpreter — 无 LLM 兜底: 确定性中文规则抽取 (Internal Structured,
  External Natural — 不要求用户 keyword; 规则只是内部实现)
- sufficiency / adaptive clarification — 从 snapshot 发现真正缺失, 自然提问
  (替代固定 problem→user→core_features 问卷; S49 §五)

边界:
- 本模块只 import factory_console.product_understanding (domain); 不触碰
  conversation_os/session/legacy (S49 §十禁令)。
- 无 LLM 依赖: interpreter 注入; None → default_interpreter (确定性, 可测试)。
- 回复文本由 interpreter 提供 (reply) — 规则兜底时给出基于 Understanding 的诚实回复。
"""

from __future__ import annotations

import re
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any

from ai_factory_os.services.conversation import understanding as pu
from ai_factory_os.services.conversation.proposal import (
    apply_operations,
    validate_proposal,
)

# 延迟 import (避免顶层循环): llm_semantic_interpreter / build_llm_prompt 供默认语义解释


# ------------------------------------------------------------------ 解释协议

@dataclass
class InterpretationResult:
    """一轮自然语言输入的解释结果 (facts 增量 + 回复)。"""

    facts: list[dict[str, Any]] = field(default_factory=list)
    reply: str = ""
    question: str = ""  # 若需要用户澄清, 非空
    summary: str = ""


#: Interpreter 协议: (root, conversation_id, text, snapshot) -> InterpretationResult
Interpreter = Callable[[str, str, str, dict[str, Any]], InterpretationResult]

#: 关键维度缺失标签 (sufficiency) — 中文, 供提问直接使用
DIMENSION_LABELS: dict[str, str] = {
    "name": "产品叫什么",
    "platform": "运行平台 (手机/PC/网页?)",
    "operation": "操作方式",
    "core_flow": "核心玩法或主流程",
    "no_login": "是否需要登录",
}


# ------------------------------------------------------------------ 确定性规则解释器 (兜底)

#: 想法触发 (Idea — 首次描述产品)
_IDEA_PATTERNS = [
    (r"(?:我想|我要|想做|打算做|准备做|希望做|想开发|想写|做一个|做一款|开发一个|开发一款|写一个|搞一个)(.{2,60})", "想法"),
]
#: 平台 → Requirement/Constraint
_PLATFORM_PATTERNS = [
    (r"手机|移动端|安卓|android|ios", "手机端"),
    (r"网页?|web|浏览器|h5", "网页端"),
    (r"桌面|电脑|pc|mac|windows|linux", "桌面端"),
]
#: 登录约束
_NO_LOGIN_PATTERNS = [
    (r"不要登录|不用登录|无需登录|免登录|不用注册|不需要登录|不登录", "无需登录, 打开即可使用"),
]
#: 一般否定约束 (不要/禁止/不能 X — 登录已由 _NO_LOGIN 覆盖)
_BAN_PATTERNS = [
    (r"不要([^,。;；，]{2,30})", "禁止{0}"),
    (r"禁止([^,。;；，]{2,30})", "禁止{0}"),
    (r"不能(?:做|加|有)?([^,。;；，]{2,30})", "禁止{0}"),
    (r"不做(?:付费|内购|广告)?", "禁止付费内购"),
]
#: 未来想法 (FUTURE_IDEA)
_FUTURE_PATTERNS = [
    (r"以后(?:可以|再加|再|想)?(?:加|做|上|支持|要)?(?:一个|个|的)?([^,。;；]{2,40})", None),
    (r"未来(?:可以|再)?(?:加|做|上|支持|要)?([^,。;；]{2,40})", None),
    (r"(先不做|暂时不做|暂不考虑)([^,。;；]{2,40})", None),
]
#: 决策触发 (DECISION — 用户拍板"就用 X")
_DECISION_PATTERNS = [
    (r"(?:操作|操控)(?:方式|上)?(?:就|用|采用|选择|用)?([^,。;；]{1,20})?(?:虚拟摇杆|摇杆|按键|点按|点击|拖动|滑屏|触屏)", None),
    (r"(?:就|决定|采用|选择|用|改成|改为)([^,。;；]{2,30})(?:吧|好了|就行|即可)?$", None),
]


def _extract_first(text: str, patterns: list[tuple[str, Any]]) -> str:
    for pat, _ in patterns:
        m = re.search(pat, text)
        if m:
            return m.group(1).strip()
    return ""


def _norm_fact_type(fact_type: str) -> str:
    t = str(fact_type or "").strip().upper()
    return t if t in pu.FACT_TYPES else "REQUIREMENT"


def default_interpreter(root: str, conversation_id: str, text: str,
                        snapshot: dict[str, Any]) -> InterpretationResult:
    """确定性中文规则解释 (无 LLM 兜底; 规则内部实现, 不要求用户 keyword)。

    语义 (对应 S49 §四 场景):
    - 想法描述 → IDEA
    - 平台/登录 → CONSTRAINT/REQUIREMENT
    - "以后可以加 X" → FUTURE_IDEA
    - "就用 X / 虚拟摇杆吧" → DECISION
    同内容重复 → 不新增 (domain supersession, Test D)。
    """
    raw = str(text or "").strip()
    result = InterpretationResult()
    if not raw:
        result.reply = "请告诉我你的想法。"
        return result
    existing = {f"{f.get('type')}:{pu.normalize_content(f.get('content'))}"
                for f in snapshot.get("facts", [])}

    def _add(fact_type: str, content: str, confidence: float = 1.0) -> None:
        key = f"{fact_type}:{pu.normalize_content(content)}"
        if key in existing:
            return
        existing.add(key)
        result.facts.append({"type": fact_type, "content": content,
                             "confidence": confidence, "provenance": "rule"})

    # 1. 平台 (最具体词 → content 中文标签)
    plat_content = ""
    for pat, label in _PLATFORM_PATTERNS:
        if re.search(pat, raw, re.IGNORECASE):
            plat_content = label
            break
    if plat_content:
        _add("REQUIREMENT", f"运行平台: {plat_content}")

    # 2. 无需登录 (命中即不再走一般否定 2b — 重申场景 2b 会误抽"登录")
    no_login_hit = False
    for pat, label in _NO_LOGIN_PATTERNS:
        if re.search(pat, raw):
            no_login_hit = True
            _add("CONSTRAINT", label)
            break
    # 2b. 一般否定约束 (不要内购/不要广告…) — 仅当本句未命中登录约束
    if not no_login_hit:
        for pat, label_tpl in _BAN_PATTERNS:
            m = re.search(pat, raw)
            if m:
                word = m.group(1).strip() if m.lastindex else ""
                content = label_tpl.format(word) if word else label_tpl
                _add("CONSTRAINT", content)
                break

    # 3. 未来想法 (含"以后/未来/先不做" → FUTURE_IDEA)
    future = _extract_future(raw)
    if future:
        _add("FUTURE_IDEA", future, confidence=0.8)

    # 4. 操作/交互决策
    op = _extract_operation(raw)
    if op:
        _add("DECISION", f"操作方式: {op}")

    # 5. 其它明确决策 (就用/决定/采用 X)
    dec = _extract_decision(raw)
    if dec and not op:
        _add("DECISION", dec, confidence=0.9)

    # 6. 想法 (无任何已抽事实且像初次描述 → IDEA; 或显式"做X"整句)
    has_any = bool(result.facts)
    idea = _extract_idea(raw)
    if idea and not _has_idea(snapshot):
        _add("IDEA", idea, confidence=0.9)
    elif idea and not has_any:
        _add("IDEA", idea, confidence=0.6)

    # 回复: 基于 Understanding 增量
    if result.facts:
        parts = []
        for f in result.facts:
            label = {"IDEA": "我记下了想法", "REQUIREMENT": "好的, 平台",
                     "CONSTRAINT": "明白, 约束", "DECISION": "好的, 决定",
                     "FUTURE_IDEA": "记下, 未来可以考虑"}.get(
                f["type"], f["type"])
            parts.append(f"{label}: {f['content']}")
        result.reply = "；".join(parts) + "。"
        result.summary = "已更新产品理解。"
    else:
        result.reply = _continuity_reply(snapshot, raw)
    return result


def _has_idea(snapshot: dict[str, Any]) -> bool:
    return any(f.get("type") == "IDEA" for f in snapshot.get("facts", []))


def _has_platform(contents: str) -> bool:
    """是否已确定平台 (内容里含平台/端词, 或已有运行平台 REQUIREMENT)。"""
    return bool(re.search(r"平台|手机|网页|桌面|运行平台", contents or ""))


def _has_interaction(contents: str) -> bool:
    """是否已确定交互/操作方式。"""
    return bool(re.search(r"操作|摇杆|点击|拖动|交互|按键|触屏", contents or ""))


def _extract_idea(text: str) -> str:
    for pat, _ in _IDEA_PATTERNS:
        m = re.search(pat, text)
        if m:
            return m.group(1).strip(" ，,。.;；:：")
    return ""


def _extract_future(text: str) -> str:
    m = re.search(r"(?:以后|未来|将来|之后再|先不做|暂时不做)(?:可以|想|要|再)?"
                  r"(?:加|做|上|支持|要|考虑)?(?:一个|个|的)?([^,。;；，]{2,40})", text)
    if m:
        return m.group(1).strip()
    return ""


def _extract_operation(text: str) -> str:
    m = re.search(r"(?:操作|操控)(?:方式|上)?(?:就|用|采用|选择)?"
                  r"(虚拟摇杆|摇杆|按键|点按|点击|拖动|滑屏|触屏|重力感应|键盘|鼠标)", text)
    if m:
        return m.group(1)
    # "操作就用虚拟摇杆吧"
    m = re.search(r"操作.{0,4}(?:就|用)(.{2,12})", text)
    if m:
        return m.group(1).strip("吧。.,， ")
    return ""


def _extract_decision(text: str) -> str:
    # 排除已当作 idea 的"做X"句 (决策常含 用/采用/决定)
    m = re.search(r"(?:用|采用|就用|决定|选择|改成|改为|定位为|面向)([^,。;；，]{2,40})"
                  r"(?:吧|好了|就行|即可|为目标|用户)?$", text)
    if m:
        return m.group(1).strip()
    return ""


def _legacy_to_proposal(legacy_interp: Callable[..., Any]) -> Callable[..., dict[str, Any]]:
    """把旧 Interpreter (返回 InterpretationResult) 适配为 semantic proposal 协议。

    供无 LLM 环境的确定性兜底/旧测试兼容: 旧规则抽取的 facts → ADD operations,
    经与生产完全相同的 validate_proposal/apply_operations 管道落 Truth (Golden Path
    §8: 测试可注入 deterministic, 但必须经过同一 Domain Validation / Mutation)。
    本适配**不扩张规则**: 只转译旧规则已有输出; 语义理解主路径是 LLM。
    """

    def _adapter(root: str, conversation_id: str, text: str,
                 snapshot: dict[str, Any]) -> dict[str, Any]:
        interp = legacy_interp(root, conversation_id, text, snapshot)
        ops = []
        for f in interp.facts:
            ops.append({"op": "ADD", "fact_type": f["type"],
                        "content": f["content"],
                        "confidence": float(f.get("confidence") or 1.0)})
        return {
            "operations": ops,
            "reply": interp.reply or "",
            "question": interp.question or "",
            "summary": interp.summary or "",
            "show_understanding": False,
        }

    return _adapter


def _continuity_reply(snapshot: dict[str, Any], text: str) -> str:
    """无新 fact 时的连续性回复: 引用已有 Understanding, 不假装知道。

    S49 §七: Session 2 继续对话必须基于持久化 Understanding 回答, 不能
    "不知道你说的是什么项目"。
    """
    facts = snapshot.get("facts", [])
    if not facts:
        return "我还没记录到具体的产品想法 —— 你可以直接说想做什么, 例如「我想做一个飞机大战小游戏」。"
    idea = next((f for f in facts if f.get("type") == "IDEA"), None)
    head = f"我们聊的是「{idea['content']}」。" if idea else "基于之前聊的: "
    lines = [head]
    for f in facts:
        if f.get("type") != "IDEA":
            lines.append(f"- {f.get('type').lower()}: {f.get('content')}")
    lines.append("你可以继续补充或修改。")
    return "\n".join(lines)


# ------------------------------------------------------------------ 服务

class ConversationApplicationService:
    """Conversation 生命周期 (Application Layer 入口之一; 无业务状态机)。"""

    def __init__(self, root: str | Any) -> None:
        self.root = str(root)

    def create(self, *, title: str = "新会话", created_by: str = "human") -> dict[str, Any]:
        return pu.create_conversation(self.root, title=title, created_by=created_by)

    def get(self, conversation_id: str) -> dict[str, Any] | None:
        return pu.get_conversation(self.root, conversation_id)

    def list(self) -> list[dict[str, Any]]:
        return pu.conversations(self.root)

    def messages(self, conversation_id: str) -> list[dict[str, Any]]:
        return pu.messages(self.root, conversation_id)

    def close(self, conversation_id: str) -> dict[str, Any]:
        return pu.close_conversation(self.root, conversation_id)


class ProductUnderstandingService:
    """Product Understanding 应用服务 (唯一解释入口 + sufficiency/adaptive)。"""

    def __init__(self, root: str | Any, *,
                 interpreter: Callable[..., Any] | None = None,
                 semantic: bool = False) -> None:
        """root: workspace root; semantic=True → 默认 LLM Semantic Interpreter。

        interpreter 注入 (协议: (root, conv_id, text, snapshot) -> proposal dict,
        其中 proposal 含 operations 列表 — 见 semantic_proposal.validate_proposal):
        - None + semantic=True  → llm_semantic_interpreter (生产; LLM 不可用自动降级)
        - None + semantic=False → deterministic default_interpreter (测试/无 LLM,
          输出自动转 proposal 经同一 validate/apply 管道)
        - 显式注入          → 测试注入 (deterministic semantic interpreter)
        """
        self.root = str(root)
        if interpreter is not None:
            self._interpreter = interpreter
        elif semantic:
            try:
                from ai_factory_os.services.conversation.interpreter import (
                    llm_semantic_interpreter as _llm,
                )
                self._interpreter = _llm
            except Exception:  # noqa: BLE001 — import 失败 → 确定性兜底
                self._interpreter = _legacy_to_proposal(default_interpreter)
        else:
            self._interpreter = _legacy_to_proposal(default_interpreter)

    # ---- 自然语言增量更新 (Golden Path: Semantic Proposal 管道) ----
    def process_user_message(self, conversation_id: str, text: str) -> dict[str, Any]:
        """用户自然语言 → message 落盘 → Semantic Proposal → Domain Validation → Truth。

        管道 (Golden Path §7):
          User Message → Context Assembly (persistent Understanding)
          → interpreter (LLM 或 deterministic) → Semantic Proposal
          → validate_proposal (Domain Validation) → apply_operations (唯一写路径)
          → reply/question

        返回 {message, reply, question, proposal, operations_applied,
              understanding_version, show_understanding}
        """
        if pu.get_conversation(self.root, conversation_id) is None:
            raise ValueError(f"conversation 不存在: {conversation_id}")
        msg = pu.append_message(self.root, conversation_id,
                                role="human", content=text)
        snap = pu.understanding_snapshot(self.root, conversation_id)
        # 1) interpreter → proposal (LLM 语义理解, 或注入 deterministic)
        proposal = self._interpreter(self.root, conversation_id, text, snap)
        # 2) Domain Validation (proposal 未通过 → 拒绝, 不写 Truth)
        validated = validate_proposal(proposal)
        ops = validated["operations"]
        # 3) 唯一 Truth 写路径
        applied = apply_operations(
            self.root, conversation_id, ops,
            source_message_id=msg["id"], fallback_actor="human")
        # M2a: 理解事实变更审计事件 (PRODUCT_INTELLIGENCE — 语义理解写入后)
        # 选型理由: DISCOVERY_CONFIRMED 语义为"发现确认"; 此处为通用理解变更
        # (含 ADD/UPDATE/NEGATE/DEFER), PRODUCT_INTELLIGENCE 更贴切。
        if applied:
            try:
                from .audit.audit_event import EVENT_TYPES, AuditEvent
                from .audit.audit_store import AuditStore
                if "PRODUCT_INTELLIGENCE" in EVENT_TYPES:
                    store = AuditStore(workspace=self.root)
                    store.append(AuditEvent.create(
                        "PRODUCT_INTELLIGENCE",
                        trace_id=str(conversation_id),
                        project_id=str(conversation_id),
                        actor_id="human", actor_type="human",
                        action="cognitive", source="conversation_app",
                        decision="allow",
                        decision_reason="understanding_updated",
                        # evidence 是 list 语义; dict 详情存 metadata
                        metadata={"message_id": msg.get("id"),
                                  "ops_applied": len(applied),
                                  "fact_types": sorted(
                                      {str(o.get("type", "")) for o in applied})},
                        result={"ok": True}))
            except Exception:  # noqa: BLE001 — 审计故障不中断业务
                pass
        # 4) 落 assistant 消息 + 回复
        show_u = bool(validated.get("show_understanding"))
        statement = self.understanding_statement(conversation_id) if show_u else ""
        reply = validated.get("reply") or ""
        if not reply and not show_u:
            reply = self._fallback_reply(snap, text, applied)
        if show_u:
            # Golden Path §12: 用户可见理解 — 结构化陈述 (非表单)
            reply = statement if not reply else f"{reply}\n\n{statement}"
        if reply:
            pu.append_message(self.root, conversation_id,
                              role="assistant", content=reply)
        return {
            "message": msg,
            "reply": reply,
            "question": validated.get("question", ""),
            "summary": validated.get("summary", ""),
            "proposal": validated,
            "operations_applied": applied,
            "show_understanding": bool(validated.get("show_understanding")),
            "understanding_version": pu.understanding_version(self.root, conversation_id),
        }

    @staticmethod
    def _fallback_reply(snapshot: dict[str, Any], text: str,
                        applied: list[dict[str, Any]]) -> str:
        if applied:
            parts = []
            for r in applied:
                f = r.get("fact") or {}
                label = {"IDEA": "记下想法", "REQUIREMENT": "平台/需求",
                         "CONSTRAINT": "约束", "DECISION": "决定",
                         "FUTURE_IDEA": "未来考虑", "QUESTION": "问题"}.get(
                    f.get("type", ""), f.get("type", ""))
                parts.append(f"{label}: {f.get('content')}")
            return "；".join(parts) + "。" if parts else "已更新产品理解。"
        return _continuity_reply(snapshot, text)

    # ---- 只读 (context/PRD 输入) ----
    def snapshot(self, conversation_id: str) -> dict[str, Any]:
        return pu.understanding_snapshot(self.root, conversation_id)

    def context(self, conversation_id: str, *, recent_messages: int = 8) -> dict[str, Any]:
        return pu.build_context(self.root, conversation_id,
                                recent_messages=recent_messages)

    def facts(self, conversation_id: str, *, fact_type: str = "",
              include_inactive: bool = False) -> list[dict[str, Any]]:
        return pu.list_facts(self.root, conversation_id, fact_type=fact_type,
                             include_inactive=include_inactive)

    # ---- Sufficiency / Adaptive Clarification (S49 §五 + Golden Path §10/§11) ----
    def sufficiency_gaps(self, conversation_id: str) -> list[str]:
        """当前产品定义下真正缺失且影响决策的维度 (非固定问卷)。

        Golden Path §10: 动态缺口库按已记录事实判断, 不是固定 problem→user→
        core_features 问卷。缺失且影响产品决策才问。
        """
        snap = self.snapshot(conversation_id)
        facts = snap.get("facts", [])
        types = {f.get("type") for f in facts}
        contents = " ".join(str(f.get("content", "")) for f in facts)
        if not types:
            return ["想做一个什么样的产品? 可以先说说你的想法。"]
        gaps = []
        if "IDEA" not in types:
            gaps.append("先确定核心想法: 你想做什么?")
        if not _has_platform(contents):
            gaps.append("运行平台还没定 (手机 / 网页 / 桌面?)。")
        if not _has_interaction(contents):
            gaps.append("交互方式还没定 (会影响后续设计; 例如点按 / 拖动 / 摇杆)。")
        # Golden Path §11: 主动发现问题 — 按当前理解判断真正缺口
        if "REQUIREMENT" in types and not re.search(
                r"结束|胜利|失败|关卡|难度|计分|分数|血量", contents):
            gaps.append("游戏结束条件或胜负判定还没定。")
        if "IDEA" in types and not re.search(
                r"横屏|竖屏|屏幕", contents):
            # 只有移动端才问屏幕方向 (网页/桌面不问)
            if re.search(r"手机|移动|安卓|ios|平板", contents):
                gaps.append("横屏还是竖屏? (影响布局与操作设计)")
        return gaps

    def adaptive_question(self, conversation_id: str,
                          asked: list[str] | None = None) -> str:
        """基于具体产品判断的下一个问题 (只问影响决策的; 不问已答)。"""
        asked = [str(x).strip() for x in (asked or [])]
        for gap in self.sufficiency_gaps(conversation_id):
            if gap not in asked:
                return gap
        return ""

    def understanding_statement(self, conversation_id: str) -> str:
        """用户可见的当前理解陈述 (Golden Path §12 Confirmation Loop)。

        文本形式 (非表单): 用户可以自然回答 \"对 / 不是, 改成… / 排行榜还是保留…\"。
        含: 核心想法 + 事实分组 + 延后/否决项 + 待确认缺口。
        """
        snap = self.snapshot(conversation_id)
        facts = snap.get("facts", [])
        if not facts and not snap.get("deferred") and not snap.get("rejected"):
            return "我目前还没有形成产品理解 —— 你可以先说说想法, 例如「我想做一个飞机大战小游戏」。"
        lines = ["我目前理解的是:\n"]
        # 核心想法
        idea = next((f for f in facts if f.get("type") == "IDEA"), None)
        if idea:
            lines.append(f"做一个{idea['content'].lstrip('做款个一款')}\n")
        non_idea = [f for f in facts if f.get("type") != "IDEA"]
        # 已确认项 (优先级最高)
        confirmed = [f for f in non_idea if f.get("status") == "CONFIRMED"]
        proposed = [f for f in non_idea if f.get("status") == "PROPOSED"]
        if confirmed:
            lines.append("已确认:")
            for f in confirmed:
                lines.append(f"- {f['content']}")
        if proposed:
            lines.append("待你确认:")
            for f in proposed:
                lines.append(f"- {f['content']}")
        if snap.get("deferred"):
            lines.append("\n暂缓 (以后可做):")
            for f in snap["deferred"]:
                lines.append(f"- {f['content']}")
        if snap.get("rejected"):
            lines.append("\n已否决:")
            for f in snap["rejected"]:
                lines.append(f"- {f['content']}")
        # 缺口 (C3 post-cut3: 产品定义已确认 — approved PRD/Plan 存在 — 不再在
        # statement 末尾追问缺口; 已确认的东西不反复"待确认")
        try:
            # ★ 2026-09-15 归位: 原走老区 `golden_path.path_status`, 但这里只用它
            #   **一个字段**（approved PRD 是否存在）⇒ 直接用自己的域查即可,
            #   去掉对老区的依赖（迁移 conversation_app 的前提）。
            from ai_factory_os.services.conversation import formalization as _fmt
            _confirmed_prd = any(
                str(p.get("status")) == "approved"
                for p in _fmt.list_prds(self.root, conversation_id))
        except Exception:  # noqa: BLE001 — 阶段读取失败 → 保守继续展示缺口
            _confirmed_prd = False
        gaps = self.sufficiency_gaps(conversation_id) if not _confirmed_prd else []
        if gaps:
            lines.append("\n还有一个问题: " + gaps[0])
        lines.append("\n你可以直接告诉我哪里不对, 或继续补充。")
        return "\n".join(lines)

    def analysis_gaps(self, conversation_id: str) -> list[str]:
        """主动缺口分析 (Golden Path §11: 用户问\"你觉得还有什么问题?\")。

        返回真正影响产品定义、尚未被当前事实覆盖的缺口问题 (动态, 非模板)。
        """
        snap = self.snapshot(conversation_id)
        facts = snap.get("facts", [])
        if not facts:
            return ["先说说你想做什么? 这样我才能帮你发现问题。"]
        contents = " ".join(str(f.get("content", "")) for f in facts)
        idea = next((f["content"] for f in facts if f.get("type") == "IDEA"),
                    None)
        # 动态领域问题库 (按类型启用 — 不是对每个产品问全部)
        checks: list[tuple[str, str, str]] = [
            ("单局怎么玩 / 一局大概多久", r"单局|一局|回合|关卡", "REQUIREMENT"),
            ("结束条件: 什么算赢/输", r"结束|胜利|失败|game over", "REQUIREMENT"),
            ("难度是否递增", r"难度", "DECISION"),
            ("是否需要暂停功能", r"暂停", "REQUIREMENT"),
            ("本地最高分是否保留", r"最高分|历史.*分|记录", "REQUIREMENT"),
            ("横屏还是竖屏", r"横屏|竖屏", "REQUIREMENT"),
            ("是否需要音效/音乐", r"音效|音乐|声音", "REQUIREMENT"),
            ("是否要分享/截图传播", r"分享|截图", "FUTURE_IDEA"),
        ]
        if idea:
            qs = []
            for question, hit_pat, _ftype in checks:
                if not re.search(hit_pat, contents):
                    qs.append(question)
            # 限 3 个最影响定义的 (不一次问十几个 — Golden Path §11)
            return qs[:3]
        return ["先确定核心想法吧——你想做什么?"]


__all__ = [
    "ConversationApplicationService",
    "InterpretationResult",
    "Interpreter",
    "ProductUnderstandingService",
    "_legacy_to_proposal",
    "default_interpreter",
]
