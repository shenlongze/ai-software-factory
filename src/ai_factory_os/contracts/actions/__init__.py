"""actions — 结构化动作清单契约（S1 / T1）。

## 解决什么问题

会话层原先用**文本行协议**：模型必须在回答里写 `RUN: <命令>`，
系统再用字符串切分去解析。这带来三个真实故障（已实测）：

1. 模型把 `SESSION:` 包进 `RUN:` ⇒ 系统把会话指令当命令发出去
2. 模型编造不存在的命令（它手里没有命令清单）⇒ 执行必然失败
3. 失败判定靠"退出码 + 抓错字样" ⇒ 假成功

## 本模块提供什么

把「会话能做什么」变成**结构化动作清单**：

    ActionSpec(name, summary, args[...], readonly, source)

其中每一个都**从真实命令注册机制生成**（argparse parser 的 choices），
不手抄、不写死 —— 命令表变了它跟着变。

## 边界

- **纯契约**：无 I/O、无解析器依赖（生成器在 cli 层）
- 不认识的动作一律不输出（**不允许模型猜测不存在的命令**）
- 只描述"能做什么、要什么参数、要不要审批"，不执行
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

#: 动作来源。factory = 平台命令；shell = 通用 shell 命令（需审批）
ACTION_SOURCES: tuple[str, ...] = ("factory", "shell")

#: 参数名归一化时忽略的内部字段（argparse 自带）
_INTERNAL_DESTS = frozenset({
    "help", "json", "as_json", "version",
})


@dataclass(frozen=True)
class ActionArg:
    """一个动作参数。

    `required=True` 且无 `default` ⇒ 模型必须给出，否则该动作不可调用。
    """

    name: str
    kind: str            # "positional"（子命令）| "option"（--flag）
    value_type: str = "str"
    required: bool = False
    has_default: bool = False
    choices: tuple[str, ...] = ()

    def to_dict(self) -> dict[str, Any]:
        d: dict[str, Any] = {
            "name": self.name,
            "kind": self.kind,
            "type": self.value_type,
            "required": self.required,
        }
        if self.has_default:
            d["has_default"] = True
        if self.choices:
            d["choices"] = list(self.choices)
        return d


@dataclass(frozen=True)
class ActionSpec:
    """一个可调用动作的完整描述。

    ★ 这是**唯一**允许模型看到的动作来源。清单里没有的 ⇒ 模型不得调用。
    """

    name: str                       # 顶层命令名，如 "project"
    summary: str = ""
    subcommands: tuple[str, ...] = ()   # 子命令列表（如 project list/show/docs）
    args: tuple[ActionArg, ...] = ()
    readonly: bool = False          # True ⇒ **整体**只读，可自动执行
    source: str = "factory"         # factory | shell
    requires_approval: bool = True  # 与 readonly 互补，但显式表达
    #: ★ 只读的子命令（当顶层命令混合只读/写时，这里列出可自动跑的那些）
    readonly_subcommands: tuple[str, ...] = ()

    def is_readonly_call(self, subcommand: str = "") -> bool:
        """判断**具体调用**是否只读（区分 `project list` 与 `project adopt`）。"""
        if self.readonly:
            return True
        if subcommand and subcommand in self.readonly_subcommands:
            return True
        return False

    def to_dict(self) -> dict[str, Any]:
        d: dict[str, Any] = {
            "name": self.name,
            "source": self.source,
            "readonly": self.readonly,
            "requires_approval": self.requires_approval,
        }
        if self.summary:
            d["summary"] = self.summary
        if self.subcommands:
            d["subcommands"] = list(self.subcommands)
        if self.readonly_subcommands:
            d["readonly_subcommands"] = list(self.readonly_subcommands)
        opts = [a for a in self.args if a.kind == "option"]
        if opts:
            d["options"] = [a.to_dict() for a in opts]
        pos = [a for a in self.args if a.kind == "positional"]
        if pos:
            d["positional"] = [a.to_dict() for a in pos]
        return d

    def signature(self) -> str:
        """人类可读签名，用于提示词与 -h 提示。"""
        parts = [self.name]
        if self.subcommands:
            parts.append("<" + "|".join(self.subcommands[:6]) + ">")
        for a in self.args:
            if a.kind == "option":
                flag = f"--{a.name.replace('_', '-')}"
                parts.append(flag if a.has_default else f"{flag} VALUE")
        return " ".join(parts)


@dataclass
class ActionCatalog:
    """动作清单 —— 会话可调用动作的**全部**。

    生成后不可变；`lookup()` 是模型"能不能用某命令"的唯一判据。
    """

    actions: tuple[ActionSpec, ...] = ()
    #: 只读 shell 前缀白名单（供模型知道哪些 shell 免审批）
    readonly_shell: tuple[str, ...] = ()
    #: 生成来源说明（供审计/调试，说明清单是真从 parser 读的）
    generated_from: str = ""
    extra: dict[str, Any] = field(default_factory=dict)

    def __post_init__(self) -> None:
        # 名称唯一性：重复会导致模型选错
        names = [a.name for a in self.actions]
        dup = {n for n in names if names.count(n) > 1}
        if dup:
            raise ValueError(f"动作清单存在重名: {sorted(dup)}")

    # ------------------------------------------------------------------ 查询

    def lookup(self, name: str) -> ActionSpec | None:
        """按名字取动作。**不存在 ⇒ None**（调用方据此拒绝，不猜）。"""
        key = str(name or "").strip()
        if not key:
            return None
        for a in self.actions:
            if a.name == key:
                return a
        return None

    def has(self, name: str) -> bool:
        return self.lookup(name) is not None

    def readonly_names(self) -> tuple[str, ...]:
        return tuple(a.name for a in self.actions if a.readonly)

    def names(self) -> tuple[str, ...]:
        return tuple(a.name for a in self.actions)

    def __len__(self) -> int:
        return len(self.actions)

    # ------------------------------------------------------------ 提示词渲染

    def render_for_prompt(self, *, max_actions: int = 60) -> str:
        """渲染成提示词片段 —— **模型只能看到这里的命令**。

        格式刻意紧凑（每行一条），避免撑爆上下文。
        """
        lines: list[str] = []
        for a in self.actions[:max_actions]:
            if a.readonly:
                mark = "只读·自动执行"
            elif a.readonly_subcommands:
                mark = "混合"
            else:
                mark = "需批准"
            sub = ""
            if a.subcommands:
                sub = " 子命令: " + "/".join(a.subcommands[:8])
                if len(a.subcommands) > 8:
                    sub += f" …(+{len(a.subcommands) - 8})"
                if a.readonly_subcommands and not a.readonly:
                    sub += f" [其中只读: {','.join(a.readonly_subcommands[:6])}]"
            lines.append(f"- {a.name}  [{mark}]{sub}")
        if self.readonly_shell:
            lines.append(
                "- sh <命令>  [只读子集免批准] 允许的只读命令前缀: "
                + ", ".join(self.readonly_shell[:20]))
        return "\n".join(lines)

    def to_dict(self) -> dict[str, Any]:
        return {
            "actions": [a.to_dict() for a in self.actions],
            "readonly_shell": list(self.readonly_shell),
            "generated_from": self.generated_from,
            "count": len(self.actions),
        }


def normalize_action_name(raw: str) -> str | None:
    """把模型输出的命令名归一化；无法归一则返回 None。

    容忍的输入形态：
      · "project"            → project
      · "factory project"    → project
      · "  PROJECT  "        → project（小写）
    不容忍：不存在的命令（返回 None，调用方必须拒绝）。
    """
    s = str(raw or "").strip().strip("`'\"")
    if not s:
        return None
    # 去掉可执行文件前缀
    for prefix in ("factory ", "./factory ", "$ "):
        if s.lower().startswith(prefix):
            s = s[len(prefix):].strip()
            break
    # 只取第一段（命令名）；参数在调用方解析
    head = s.split()[0] if s.split() else ""
    return head.lower() or None
