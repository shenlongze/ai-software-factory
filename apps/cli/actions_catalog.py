"""ActionCatalog 生成器 —— 从真实命令注册机制生成动作清单（S1 / T1）。

## 为什么不手写清单

手写清单必然与真实命令漂移 ⇒ 模型调用了不存在的命令 ⇒ 执行失败。
本模块**从 argparse parser 现场读取**（`build_parser()` 的 choices），
命令表变了清单跟着变，不存在第二个真相源。

## 与 READONLY_PREFIXES 的关系

只读判定沿用 `apps/cli/domains/chat.py::READONLY_PREFIXES`（已是权威），
本模块只**引用**，不复制、不重定义。

## 边界

- 本模块依赖 CLI 层（parser + READONLY_PREFIXES），属生成器而非契约
- 无副作用：只读 parser 对象，不执行任何命令
"""

from __future__ import annotations

from typing import Any

from ai_factory_os.contracts.actions import (
    ActionArg,
    ActionCatalog,
    ActionSpec,
)


def _value_type_of(action: Any) -> str:
    """从 argparse action 推断值类型（保守：认不出就当 str）。"""
    t = getattr(action, "type", None)
    if t is bool or isinstance(action, type(_store_true_sentinel())):
        return "bool"
    if t is int:
        return "int"
    if t is float:
        return "float"
    return "str"


def _store_true_sentinel() -> Any:  # pragma: no cover — 仅用于类型哨兵
    return None


def _is_flag(action: Any) -> bool:
    """True 表示这是 `--flag`（不需要值），而非 `--opt VALUE`。"""
    import argparse

    return isinstance(action, (argparse._StoreTrueAction,
                               argparse._StoreFalseAction,
                               argparse._CountAction))


def _args_of(parser: Any) -> tuple[ActionArg, ...]:
    """从一个子 parser 提取参数描述（跳过 argparse 内部项）。"""
    from ai_factory_os.contracts.actions import _INTERNAL_DESTS

    out: list[ActionArg] = []
    for a in getattr(parser, "_actions", []):
        dest = str(getattr(a, "dest", "") or "")
        if not dest or dest.startswith("_") or dest in _INTERNAL_DESTS:
            continue
        opts = list(getattr(a, "option_strings", []) or [])
        if opts:
            if _is_flag(a):
                out.append(ActionArg(
                    name=dest, kind="option", value_type="bool",
                    required=False, has_default=True))
                continue
            default = getattr(a, "default", None)
            import argparse

            has_default = not (
                default is argparse.SUPPRESS or default is None)
            choices = tuple(str(c) for c in (getattr(a, "choices", None) or ()))
            out.append(ActionArg(
                name=dest, kind="option", value_type=_value_type_of(a),
                required=bool(getattr(a, "required", False)),
                has_default=has_default, choices=choices))
        else:
            # positional —— 通常是子命令容器（nargs=PARSER）或自由文本
            nargs = getattr(a, "nargs", None)
            choices = tuple(str(c) for c in (getattr(a, "choices", None) or ()))
            required = nargs not in ("?", "*")
            if nargs is None:
                required = True
            out.append(ActionArg(
                name=dest, kind="positional",
                value_type="command" if choices else "str",
                required=required, choices=choices))
    return tuple(out)


def _subcommands_of(parser: Any) -> tuple[str, ...]:
    """取子命令名列表（如 project → list/show/docs）。"""
    for a in getattr(parser, "_actions", []):
        choices = getattr(a, "choices", None)
        if isinstance(choices, dict):
            return tuple(sorted(str(k) for k in choices))
    return ()


def _top_choices(parser: Any) -> dict[str, Any]:
    """取顶层命令 → 子 parser 的映射（与 `_top_command_names()` 同源）。"""
    for a in getattr(parser, "_actions", []):
        choices = getattr(a, "choices", None)
        if isinstance(choices, dict) and "status" in choices:
            return {str(k): v for k, v in choices.items()}
    return {}


def build_action_catalog(*, parser: Any = None,
                         readonly_prefixes: tuple[str, ...] = (),
                         readonly_shell: tuple[str, ...] = ()) -> ActionCatalog:
    """★ 从真实 parser 生成动作清单。

    Args:
        parser: argparse 顶层 parser；None ⇒ 现场 import 并构建
        readonly_prefixes: 只读命令前缀（来自 chat.READONLY_PREFIXES）
        readonly_shell: 只读 shell 前缀（来自 chat._READONLY_SHELL）

    Returns:
        ActionCatalog —— 内容完全来自 parser，无手写条目
    """
    if parser is None:
        from apps.cli.main import build_parser  # noqa: PLC0415 — 延迟导入避免循环

        parser = build_parser()

    top = _top_choices(parser)
    if not top:
        # 读不到 parser 结构 ⇒ 返回空清单。
        # **不编造**：宁可让模型没有动作可用，也不能给它假清单。
        return ActionCatalog(
            actions=(), readonly_shell=readonly_shell,
            generated_from="empty(parser-structure-unavailable)")

    actions: list[ActionSpec] = []
    for name, sub in top.items():
        try:
            args = _args_of(sub)
            subs = _subcommands_of(sub)
            summary = str(getattr(sub, "description", "") or "")
        except Exception:  # noqa: BLE001 — 单个命令解析失败不影响其余
            continue

        # ★ 只读判定：READONLY_PREFIXES 是**命令级 + 子命令级混合粒度**
        #   （如 "project list" 是只读，但 "project" 不是）。
        #   因此逐个子命令判定：
        #     · 顶层命令本身在表里且无子命令 ⇒ 整体只读
        #     · 有子命令 ⇒ 逐个查 "name sub"，全只读才算整体只读
        readonly_subs: list[str] = []
        for s in subs:
            probe = f"{name} {s}"
            hit = any(probe == p or probe.startswith(p + " ")
                      for p in readonly_prefixes)
            if hit:
                readonly_subs.append(s)

        whole_readonly = False
        if not subs:
            whole_readonly = any(name == p or name.startswith(p + " ")
                                 for p in readonly_prefixes)
        elif subs and len(readonly_subs) == len(subs):
            whole_readonly = True

        actions.append(ActionSpec(
            name=name,
            summary=summary,
            subcommands=subs,
            args=args,
            readonly=whole_readonly,
            source="factory",
            requires_approval=not whole_readonly,
            readonly_subcommands=tuple(sorted(readonly_subs)),
        ))

    actions.sort(key=lambda a: a.name)
    return ActionCatalog(
        actions=tuple(actions),
        readonly_shell=readonly_shell,
        generated_from=f"argparse:{getattr(parser, 'prog', 'factory')}",
    )


def build_catalog_from_chat() -> ActionCatalog:
    """便捷入口：从 chat 域取只读前缀，生成清单。

    ★ 只读前缀的**唯一来源**是 `apps.cli.domains.chat` —— 本函数不重定义。
    """
    from apps.cli.domains import chat as _chat  # noqa: PLC0415

    return build_action_catalog(
        readonly_prefixes=tuple(_chat.READONLY_PREFIXES),
        readonly_shell=tuple(_chat._READONLY_SHELL),  # noqa: SLF001 — 同包内约定
    )
