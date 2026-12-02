"""envfacts — 环境事实契约（S1 / T2）。

## 解决什么问题

模型不知道自己在哪、有什么可用、上一步结果如何 ⇒ 只能猜 ⇒ 编造。
实测故障（`docs/对比-Hermes-CLI-与AIFactoryOS-会话层.md`）：

- 「进入到项目」进了别的项目（不知道当前在哪个）
- 编「45 个自检脚本在根目录」（手里没有"仓库里有什么"）
- 要用户告诉它仓库路径（cwd/仓库路径没注入）

## 核心原则（★ 必须遵守）

**可信系统事实 与 模型生成内容 严格分离。**

本模块产出的每一个字段都来自**真实系统读取**（文件/DB/parser），
不来自用户文本、不来自模型输出。二者的容器类型不同，从类型上防止混用：

    SystemFact   —— 只由 envfacts 构造，值经真实读取
    UserInput    —— 用户原话，永不进入 SystemFact

## 边界

- 纯契约 + 收集器，无执行副作用（只读文件/DB）
- 收集失败 ⇒ 字段标 absent，**不编造默认值**
"""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

#: 事实可信度。verified = 系统真实读到；absent = 读取失败/不存在（不猜）
FACT_PROVENANCE: tuple[str, ...] = ("verified", "absent")


@dataclass(frozen=True)
class Fact:
    """一条系统事实。`provenance != verified` 时 `value` 必须为空。"""

    key: str
    value: Any
    provenance: str = "verified"

    def __post_init__(self) -> None:
        if self.provenance not in FACT_PROVENANCE:
            raise ValueError(f"未知 provenance: {self.provenance!r}")
        # ★ absent 事实不允许带值 —— 防止"读取失败却给了个默认值"
        if self.provenance == "absent" and self.value not in (None, "", (), 0, []):
            raise ValueError(
                f"absent 事实不得携带值: {self.key}={self.value!r}（否则就是编造）")

    def to_dict(self) -> dict[str, Any]:
        return {"key": self.key, "value": self.value,
                "provenance": self.provenance}


@dataclass
class EnvironmentFacts:
    """一次会话的**真实**环境快照。

    所有字段要么 verified（真实读到），要么 absent（读不到）。
    **不存在"默认值"这一档** —— 读不到就是读不到。
    """

    facts: tuple[Fact, ...] = ()
    #: 动作清单的提示词渲染（来自 T1 的真实 catalog）
    actions_prompt: str = ""
    #: 生成时间戳（真实 clock）
    generated_at: str = ""

    # ------------------------------------------------------------------ 查询

    def get(self, key: str, default: Any = None) -> Any:
        for f in self.facts:
            if f.key == key:
                return f.value if f.provenance == "verified" else default
        return default

    def is_verified(self, key: str) -> bool:
        for f in self.facts:
            if f.key == key:
                return f.provenance == "verified"
        return False

    def to_dict(self) -> dict[str, Any]:
        return {
            "facts": [f.to_dict() for f in self.facts],
            "generated_at": self.generated_at,
        }

    # ------------------------------------------------------------ 提示词渲染

    def render_for_prompt(self) -> str:
        """渲染成提示词片段。

        只渲染 verified 事实；absent 明确写"未知"，让模型知道别猜。
        """
        lines: list[str] = ["【系统事实 — 以下均由系统真实读取，不是猜测】"]
        for f in self.facts:
            if f.provenance == "verified":
                if f.value in (None, "", (), [], {}):
                    lines.append(f"- {f.key}: （已确认，但为空）")
                else:
                    lines.append(f"- {f.key}: {_fmt(f.value)}")
            else:
                lines.append(f"- {f.key}: **未知**（系统无法读取，不要猜测）")

        if self.actions_prompt:
            lines.append("")
            lines.append("【可执行动作 — 只能从这里选，不得编造】")
            lines.append(self.actions_prompt)
        return "\n".join(lines)


def _fmt(v: Any) -> str:
    if isinstance(v, (list, tuple)):
        items = [str(x) for x in v]
        if not items:
            return "（空）"
        head = ", ".join(items[:12])
        return head + (f" …(+{len(items) - 12})" if len(items) > 12 else "")
    if isinstance(v, dict):
        return ", ".join(f"{k}={v[k]}" for k in list(v)[:8])
    return str(v)


# ---------------------------------------------------------------------- 收集


def _fact(key: str, value: Any) -> Fact:
    """safe wrapper：任何异常 ⇒ absent（不编造）。"""
    try:
        if value is None:
            return Fact(key=key, value=None, provenance="absent")
        return Fact(key=key, value=value, provenance="verified")
    except Exception:  # noqa: BLE001
        return Fact(key=key, value=None, provenance="absent")


def collect_environment_facts(*, root: Path | str,
                              cwd: Path | str | None = None,
                              company: str = "",
                              project: str = "",
                              session: str = "",
                              last_result: dict[str, Any] | None = None,
                              actions_prompt: str = "") -> EnvironmentFacts:
    """收集真实环境事实。**每个字段都真实读取，失败即 absent。**

    Args:
        root: Factory Root（真实数据根）
        cwd: 当前工作目录（默认 os.getcwd()）
        company / project / session: 当前上下文（调用方传入**已验证**的 id）
        last_result: 上一步执行结果（来自真实执行，不是模型输出）
        actions_prompt: T1 catalog 的渲染结果
    """
    import os
    from datetime import UTC, datetime

    facts: list[Fact] = []
    root_p = Path(root)

    # ---- 工作目录（真实 os.getcwd）
    try:
        cwd_p = Path(cwd) if cwd else Path(os.getcwd())
        facts.append(_fact("工作目录", str(cwd_p.resolve())))
    except Exception:  # noqa: BLE001
        facts.append(Fact("工作目录", None, "absent"))

    # ---- Factory Root（确认它真实存在）
    facts.append(_fact("Factory Root", str(root_p.resolve()) if root_p.exists() else None))

    # ---- 当前上下文（company/project/session，只回填非空）
    facts.append(_fact("当前公司", company or None))
    facts.append(_fact("当前项目", project or None))
    facts.append(_fact("当前会话", session or None))

    # ---- 数据概览（复用 welcome._data_overview 的真实读取）
    try:
        from apps.cli.domains.welcome import _data_overview  # noqa: PLC0415

        d = _data_overview(root_p)
        facts.append(_fact("数据概览", {
            "项目": d.get("projects", 0),
            "任务树": d.get("trees", 0),
            "完成/叶": f"{d.get('done', 0)}/{d.get('leaves', 0)}",
            "经验": d.get("exp", 0),
        }))
    except Exception:  # noqa: BLE001
        facts.append(Fact("数据概览", None, "absent"))

    # ---- 项目清单（真实读 org 项目库，最多 10 个）
    try:
        from ai_factory_os.services.organization.projects import ProjectStore  # noqa: PLC0415

        recs = ProjectStore(root_p / "org").list_projects() or []
        names = []
        for r in recs[:10]:
            pid = str(getattr(r, "id", "") or "")
            nm = str(getattr(r, "name", "") or "")
            rp = str(getattr(r, "repo_path", "") or "")
            names.append(f"{nm}({pid})" + (f" @ {rp}" if rp else ""))
        facts.append(_fact("已知项目", names if names else None))
    except Exception:  # noqa: BLE001
        facts.append(Fact("已知项目", None, "absent"))

    # ---- Agent 清单（真实读 agents store）
    try:
        from ai_factory_os.plugins.agents.registry import AgentRegistry  # noqa: PLC0415
        from ai_factory_os.plugins.agents.store import AgentStore  # noqa: PLC0415

        # ★ 真实接口：AgentRegistry(store)，store 指向 <root>/agents
        registry = AgentRegistry(AgentStore(root_p / "agents"))
        rows = registry.list() or []
        facts.append(_fact("已注册 Agent", [
            str(getattr(a, "name", None) or getattr(a, "id", a)) for a in rows
        ] if rows else None))
    except Exception:  # noqa: BLE001
        facts.append(Fact("已注册 Agent", None, "absent"))

    # ---- 上一步执行结果（来自真实执行记录）
    if last_result:
        facts.append(_fact("上一步执行结果", {
            "ok": last_result.get("ok"),
            "命令": last_result.get("argv") or last_result.get("command"),
            "退出码": last_result.get("code"),
            "错误": (last_result.get("stderr") or "")[:200] or None,
        }))
    else:
        facts.append(Fact("上一步执行结果", None, "absent"))

    return EnvironmentFacts(
        facts=tuple(facts),
        actions_prompt=actions_prompt,
        generated_at=datetime.now(UTC).isoformat(timespec="seconds"),
    )
