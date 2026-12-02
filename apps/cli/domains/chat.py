"""CLI 里的【会话】—— 直接说话就能用（Founder: "我要在 cli 中可以使用会话功能, 并且可以使用 / 使用命令, 像 Hermes 一样"）。

规矩（照 Hermes 的手感）:
  · `/xxx` 开头          ⇒ 当成命令跑（`/status`、`/tasktree todo PLAN-x`）
  · 裸词且是已知命令      ⇒ 也当命令跑（向后兼容: 以前的 `status` 照旧）
  · 其它任何一句话        ⇒ **会话**: 走 LLM + 本平台数据, 该查就查、该答就答、拿不准就问
  · 会话**持久化**在平台的会话存储里（`conversation` 那套: conv-*.json + 消息）——不是我在内存里自说自话

安全: 会话里只自动执行**只读**命令（白名单）; 会改数据的（run/chain/confirm/decompose/backup…）
      一律不自动跑, 只把命令**念给用户**让他自己确认 ⇒ 聊天不会偷偷改东西。
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

#: 会话里可以**自动执行**的只读命令（白名单; 想加就加只读的, 别加会写数据的 ✗）
#: 每条只读命令的**用法**（必填参数写清楚 —— Founder 实测: 模型不知道必填 ⇒ 空跑报错给他看 ✗）
READONLY_USAGE: dict[str, str] = {
    "status": "status",
    "metrics": "metrics",
    "dashboard": "dashboard",
    "kanban": "kanban",
    "console dashboard": "console dashboard",
    "console approvals": "console approvals",
    "project list": "project list",
    "project show": "project show <项目名或 id>          ← 必填",
    "tasktree list": "tasktree list",
    "tasktree show": "tasktree show <PLAN-id 或 项目名>   ← 必填",
    "tasktree todo": "tasktree todo <PLAN-id 或 项目名>   ← 必填",
    "tasktree flow": "tasktree flow <PLAN-id 或 项目名>",
    "tasktree priority": "tasktree priority <PLAN-id 或 项目名>",
    "agent list": "agent list",
    "intelligence experience list": "intelligence experience list",
    "intelligence recommend": "intelligence recommend",
    "provider list": "provider list",
    "memory list": "memory list",
    "plugin list": "plugin list",
    "execution list": "execution list",
    "event list": "event list",
    "history": "history",
    "run-status": "run-status",
}


READONLY_PREFIXES: tuple[str, ...] = (
    "status", "metrics", "dashboard", "kanban", "console dashboard", "console approvals",
    "project list", "project show", "tasktree show", "tasktree todo", "tasktree flow",
    "tasktree dataflow", "tasktree priority", "agent list", "approval list",
    "intelligence experience list", "intelligence experience evaluate", "intelligence recommend",
    "provider list", "memory list", "knowledge status", "plugin list", "execution list",
    "event list", "history", "run-status", "recover --dry-run", "experiment list",
)

_MAX_ROUNDS = 2          # 最多两轮"查数据 → 再回答"（别让它自己转圈）

#: 模型这一轮真的没给可用文本时的**可持久化**交代（不能写空消息，也不能编造答案）
_EMPTY_ANSWER_HINT = (
    "（这一轮模型没有返回可用文字{rounds_suffix}——可能是只发了内部指令、"
    "或上游返回了空内容。工具执行结果已显示在上面；你可以直接再说一次，"
    "或输入 `/retry` 重试这一轮。）"
)


def is_readonly(argv: list[str]) -> bool:
    """这条命令是不是只读白名单里的（会话里只自动跑这类）。"""
    head = " ".join(str(x) for x in argv).strip()
    return any(head == p or head.startswith(p + " ") for p in READONLY_PREFIXES)


_YES = ("好", "好的", "行", "可以", "同意", "确认", "执行", "跑吧", "跑", "开始", "y", "yes", "ok", "okay", "go")
_NO = ("不", "不要", "不用", "取消", "算了", "别", "n", "no", "cancel", "stop")


# ★ 2026-09-26（Founder 实测: 「只有命令才能执行么？？」✗ —— 连 ls/find 都要点头 ✗）:
#   **只读 shell 命令免审批**（不碰文件系统写入、不联网）⇒ 直接跑 ✓
#   其余（rm/mv/curl/npm install/任意脚本…）照旧**必须点头** ✓（安全不放松 ✓）
_READONLY_SHELL = (
    "ls", "find", "cat", "head", "tail", "wc", "stat", "file", "du", "df",
    "grep", "rg", "pwd", "whoami", "date", "echo", "which", "type",
    "git status", "git log", "git diff", "git show", "git branch", "git remote",
    "node --version", "python3 --version", "pytest --collect-only",
)


def is_readonly_shell(cmd: str) -> bool:
    """只读 shell 命令？（保守白名单 ✓ 认不出就**照样问** ✗ 不赌 ✓）"""
    s = str(cmd or "").strip()
    # ★ 2026-09-26（实验实测）: 会话传过来的是 "sh ls …"（带前缀 ✗）⇒ 去掉前缀再判 ✓
    for _p in ("sh ", "bash ", "sh -c ", "bash -c ", "zsh "):
        if s.startswith(_p):
            s = s[len(_p):].strip().strip('"\'')
            break
    if not s:
        return False
    # 多段（&&/;/|）逐段看, 每段都只读才算只读 ✓（保守 ✓）
    for part in s.replace("|", "&&").split("&&"):
        seg = part.strip()
        if not seg:
            continue
        if not any(seg == p or seg.startswith(p + " ") for p in _READONLY_SHELL):
            return False
        low = seg.lower()
        if any(b in low for b in (">", ">>", "rm ", "mv ", "cp ", "chmod", "sudo", "curl", "wget",
                                  "npm ", "pip ", "install", "kill", "dd ", "mkfs", "tee ")):
            return False                       # 写入/联网/危险 ⇒ 不免 ✓
    return True


def approval(text: str) -> bool | None:
    """用户这一句是不是"点头/摇头"。True=点头, False=摇头, None=都不是（当普通消息处理）。"""
    t = str(text or "").strip().lower().rstrip("!。.~ ")
    if t in _YES:
        return True
    if t in _NO:
        return False
    return None


def to_argv(cmd_line: str) -> list[str]:
    """把模型念出来的命令行变成 argv（去掉可能的 `factory ` 前缀）。"""
    argv = str(cmd_line or "").split()
    if argv and argv[0] == "factory":
        argv = argv[1:]
    return argv


def _snapshot(root: Path | str, project: str = "") -> str:
    """给 LLM 的一页数据摘要（平台自己的口径, 不编）。

    ★ 2026-09-22: 支持**会话归属项目**（Founder 点单）—— 盯住一个项目时把它的名字/需求/树数写进去 ✓。
    """
    from apps.cli.domains.welcome import _data_overview

    d = _data_overview(root)
    base = (f"项目 {d['projects']} 个 · 任务树 {d['trees']} 棵 · 叶 {d['done']}/{d['leaves']} 完成 · "
            f"经验 {d['exp']} 条")
    if project:
        base += f"\n当前会话**归属项目**: {project}（老板已经把话题锁在它身上 —— 默认按它来 ✓）"
    return base


def _provider(root: Any = None) -> Any:
    """本平台自己的 LLM（与架构师同一个 registry, 不另外配置）。

    ★ 2026-11-21: 传 root ⇒ 读 `<root>/providers.json`（隔离根不再偷读生产配置）。
    """
    from ai_factory_os.services.execution.kernel.cli import _provider_registry

    provs = _provider_registry(root).list()  # ★ 注册表本身不是列表, 要先 .list()（抄架构师的同一句）
    return provs[0] if provs else None


def _ask_llm2(prov: Any, messages: list[dict[str, str]], root: Any = None,
              on_delta: Any = None) -> tuple[str, dict[str, Any]]:
    """一轮问答。★ 2026-09-22（Founder 选 A′ 真流式）: 给了 `on_delta` 且能直连 ⇒ 走**真流式**;
    任何失败 ⇒ **回退**到原来的 `generate()`（不许因为流式把会话搞坏 ✗）。"""
    if on_delta is not None and root is not None:
        try:
            from ai_factory_os.infrastructure.llm.providers import streaming as _st

            # ★ P0 修复（多轮上下文丢失）: 原实现把**所有**非 system 消息拼成一个
            #   大字符串再当一条 user 发 ⇒ LLM 看不到 turn 边界，历史对话结构全丢。
            #   现按原 role 逐条传（这是 OpenAI 兼容接口的标准做法）。
            _sys_prompt = next((m.get("content", "") for m in messages if m.get("role") == "system"), "")
            _chat = []
            for m in messages:
                _r = str(m.get("role") or "")
                if _r == "system":
                    continue
                _chat.append({
                    "role": "user" if _r in ("human", "user") else "assistant",
                    "content": str(m.get("content") or ""),
                })
            # ★ P0 修复: 显式传控制面选中的 provider（fallback_chain 优先），
            #   否则 stream_chat 只按 providers.json 的文件顺序取第一个 ⇒ 与
            #   `_provider_registry`(selected_provider_id) 及 provider list 的 default
            #   出现"三个地方三个答案"。统一到一个决策源。
            _pid = ""
            try:
                from ai_factory_os.infrastructure.llm.providers.control_plane import LLMControlPlane

                _pid = str(LLMControlPlane(Path(root) / "providers.json").selected_provider_id() or "")
            except Exception:  # noqa: BLE001 — 取不到就按原行为（不阻断对话）
                _pid = ""
            _r2 = _st.stream_chat(root, [{"role": "system", "content": _sys_prompt}] + _chat,
                                  provider_id=_pid, on_delta=on_delta)
            if _r2.get("ok") and _r2.get("content"):
                return str(_r2["content"]), dict(_r2.get("usage") or {})
        except Exception:  # noqa: BLE001 — 流式失败就回退, 不抛给老板 ✗
            pass
    ctx = "\n\n".join(f"[{m['role']}] {m['content']}" for m in messages)
    from ai_factory_os.infrastructure.llm.provider import (
        ProviderRequest,  # ★ 对的那个（带 task_context/max_tokens ✓）
    )

    # ★ P0 修复（多轮上下文丢失，第二条路）: 非流式回退走 `generate()`，而
    #   OpenAIProvider.generate 只会发**一条** `messages:[{role:user, content:task_context}]`
    #   ⇒ 历史被压平、role 结构丢失，模型看到的仍是"单轮"。这里先试 stream_chat
    #   的**非流式变体**（不传 on_delta ⇒ 一次性收全），它按原 role 逐条发。
    if root is not None:
        try:
            from ai_factory_os.infrastructure.llm.providers import streaming as _st2

            _pid2 = ""
            try:
                from ai_factory_os.infrastructure.llm.providers.control_plane import LLMControlPlane

                _pid2 = str(LLMControlPlane(Path(root) / "providers.json").selected_provider_id() or "")
            except Exception:  # noqa: BLE001
                _pid2 = ""
            _chat2 = [m for m in messages if str(m.get("role")) != "system"]
            _sys2 = next((m.get("content", "") for m in messages if m.get("role") == "system"), "")
            _r3 = _st2.stream_chat(
                root,
                ([{"role": "system", "content": _sys2}] if _sys2 else [])
                + [{"role": str(m.get("role")), "content": str(m.get("content") or "")} for m in _chat2],
                provider_id=_pid2,
            )
            if _r3.get("ok") and _r3.get("content"):
                return str(_r3["content"]).strip(), dict(_r3.get("usage") or {})
        except Exception:  # noqa: BLE001 — 失败则用原来的 generate（单轮, 但不断线）
            pass

    resp = prov.generate(ProviderRequest(task_context=ctx, max_tokens=1200))
    return str(getattr(resp, "content", "") or "").strip(), dict(getattr(resp, "usage", None) or {})


def provider_info(prov: Any) -> dict[str, str]:
    """这次用的是什么（模型/供应商）—— 如实读, 读不到就留空（不编）。"""
    return {
        "provider": str(getattr(prov, "provider_id", "") or ""),
        "model": str(getattr(prov, "_model", "") or getattr(prov, "model", "") or ""),
    }


def turn_header(meta: dict[str, Any], *, width: int = 66) -> str:
    """Hermes 那样的一行回合信息（分界线 + 模型/用量/成本/用时）。"""
    u = meta.get("usage") or {}
    bits: list[str] = []
    if meta.get("model"):
        bits.append(f"模型 {meta['model']}")
    if meta.get("provider"):
        bits.append(f"供应商 {meta['provider']}")
    pt, ct = u.get("prompt_tokens"), u.get("completion_tokens")
    if pt is not None or ct is not None:
        bits.append(f"tokens {pt if pt is not None else '?'}↑/{ct if ct is not None else '?'}↓")
    cost = u.get("estimated_cost_usd")
    if cost is not None:
        bits.append(f"成本 ${float(cost):.6f}")
    if meta.get("elapsed") is not None:
        bits.append(f"用时 {float(meta['elapsed']):.1f}s")
    if meta.get("rounds"):
        bits.append(f"查了 {int(meta['rounds'])} 次")
    info = " · ".join(bits)
    return "  " + "─" * width + ("\n  " + info if info else "")


def _has_required_args(argv: list[str]) -> bool:
    """这条只读命令的参数够不够（用法里带 `<…>` 的必须有值）—— 不够就**别跑** ✗。

    Founder 实测: 模型空跑 `tasktree todo` / `project show` ⇒ argparse 报错直接端给老板看 ✗。
    """
    cmd = " ".join(argv).strip()
    for usage, need in ((u, "<" in u) for u in READONLY_USAGE.values()):
        if not need:
            continue
        head = usage.split("<")[0].strip()
        if cmd == head or cmd.startswith(head + " "):
            rest = cmd[len(head):].strip()
            return bool(rest)
    return True


def _system_prompt(root: Path | str, project: str = "") -> str:
    # ★ S1/T1：只读命令列表改为**从真实 parser 生成**（不再手抄 14 条就会漂移）。
    #   生成失败 ⇒ 退回旧的硬编码列表（向后兼容，不让孩子饿死）。
    try:
        from apps.cli.actions_catalog import build_catalog_from_chat  # noqa: PLC0415

        _catalog = build_catalog_from_chat()
        _catalog_prompt = _catalog.render_for_prompt()
        _n_total = len(_catalog)
    except Exception:  # noqa: BLE001 — 生成器出问题不阻断会话
        _catalog = None
        _catalog_prompt = ""
        _n_total = 0

    cmds = "\n".join(f"  - {p}" for p in READONLY_PREFIXES[:14])
    # ★ 2026-09-26（Founder 实测: 它不知道项目仓库路径 ⇒ `ls plane-shooter` 找不到 ✗）:
    #   工作目录要注入**仓库绝对路径**（+ 需求原话）⇒ 它直接用真路径 ✓ 不再猜 ✗
    _proj_path, _proj_note = "", ""
    if project:
        try:
            import re as _re2
            from pathlib import Path as _P2

            _m2 = _re2.search(r"（(P-[0-9a-f]+)）", project)
            _pid2 = _m2.group(1) if _m2 else ""
            if _pid2:
                from ai_factory_os.services.organization.projects import ProjectStore as _PS2

                _rec2 = next((r for r in _PS2(_P2(root) / "org").list_projects() or []
                              if str(getattr(r, "id", "")) == _pid2), None)
                if _rec2 is not None:
                    _proj_path = str(getattr(_rec2, "repo_path", "") or "")
                try:
                    from apps.cli.commands import _project_notes as _pn2

                    _proj_note = str((_pn2(_P2(root), _PS2(_P2(root) / "org").list_projects() or [])
                                      or {}).get(_pid2, "") or "")
                except Exception:  # noqa: BLE001
                    _proj_note = ""
        except Exception:  # noqa: BLE001
            _proj_path, _proj_note = "", ""
    _proj_extra = ""
    if _proj_path:
        _proj_extra += f"1a2 ★ **项目仓库的真实绝对路径 = {_proj_path}** ⇒ 要看代码/跑测试一律用**它** ✓"
        _proj_extra += "（**别拿项目名当路径** ✗ 实测 `ls plane-shooter` 会失败 ✗）\n"
    if _proj_note:
        _proj_extra += f"1a3 ★ 项目需求原话（说明）: {_proj_note[:220]}\n"
    _proj_line = (f"1a ★ 会话已归属项目 **{project}** ⇒ 默认按它回答/查它的数据; 要换项目老板会说 ✓\n"
                  f"{_proj_extra}"
                  if project else "")

    # ★ S1/T2：注入**真实环境事实**（cwd / root / 上下文 / 项目 / Agent / 上一步结果）
    #   以及 T1 的**真实动作清单**。二者都来自系统读取，不是猜测。
    _env_block = ""
    try:
        from ai_factory_os.contracts.envfacts import collect_environment_facts  # noqa: PLC0415

        _facts = collect_environment_facts(
            root=root,
            project=project,
            actions_prompt=_catalog_prompt,
        )
        _env_block = "\n" + _facts.render_for_prompt() + "\n"
    except Exception:  # noqa: BLE001 — 注入失败退回旧行为（不阻断会话）
        _env_block = ""

    _actions_block = ""
    if _catalog_prompt:
        _actions_block = (
            f"\n★ 动作清单共 {_n_total} 条，**已在上方列出**。\n"
            "  · 清单里**没有**的命令 = 不存在，**不得调用**（禁止编造命令名 ✗）\n"
            "  · 标 [只读·自动执行] 的：直接 `RUN:` 跑，系统不问你\n"
            "  · 标 [混合] 的：只有列出的只读子命令免批准，其余需老板点头\n"
            "  · 标 [需批准] 的：写清楚会改什么，等老板点头\n"
        )

    return (
        "你是 AI Factory OS 的终端助手, 正在跟老板对话。\n"
        f"当前数据: {_snapshot(root, project)}\n"
        f"{_env_block}"
        "你能自己跑这些【只读】命令（一次最多 2 条）; **带 ← 必填 的那几个必须给参数**, 缺参数别跑 ✗:\n"
        f"{cmds}\n"
        f"{_actions_block}\n"
        "回答规则:\n"
        "1 用中文, **最多 3 行**（老板要结论, 不是你的计划 ✗）。\n"
        "1b ★ 不许问「要不要我跑 X」—— **只读命令直接跑**（工具结果会自动显示给老板）;\n"
        "   参数不全（如缺 P-xxx / 路径）⇒ 先**问老板要参数**, 不要念带占位符的命令 ✗\n"
        "1d ★ 被问「你能不能改代码 / 会不会写代码」时, 答**平台整体**: "
        "这层只跑只读查询+提交写命令 \"你点头才跑\" ✓, 但**平台会真正写代码** —— 走 `run`/`chain` 派活, "
        "由 agent 在**项目仓库**里改并自己提交 ✓（别说成\"系统不会写代码\" ✗）。\n"
        "1e ★ 老板**点名了对象**（项目管理/某项目名/某个树 id）⇒ **直接跑对应的那条命令** ✓\n"
        "   **不要**先 `project list` / `tasktree list` 铺垫 ✗（Founder 实测: 点名了 plane-shooter\n"
        "   还先列一遍清单 ⇒ 「这里理解有问题啊, 只要项目详情就可以了」✗）; 拿不准 id 时才列 ✓\n"
        "1f ★ 老板说「进入/切到/只看某个项目/进入某项目」时 ⇒ **用 `SESSION: project <名字|id|片段>`**\n"
        "   替他进入工作目录 ✓（一行, 例: `SESSION: project plane-shooter`）——\n"
        "   ★ `SESSION:` **必须独占一行、不许包在 RUN: 里** ✗（包了系统会当命令发出去 ⇒ 弹审批卡住 ✗）;\n"
        "   ★ 只在**真需要切换**时才发 ✗（老板已经在目标项目里就别再切 ✓ 实测它多切一次把会话卡死 ✗）\n"
        "   **不许**让老板自己去敲 `/project` ✗（Founder 实测: 说「进入飞机大战项目」时你只会找、不会进 ✗）;\n"
        "   项目名对不上他口头叫法时, 先用**说明（需求原话）**匹配 ✓（如「飞机大战」⇒ plane-shooter ✓）, 再进 ✓。\n"
        "1c ★ 讲「要哪几个参数」之前, **先 `RUN: factory <该命令> -h` 看一眼** ——\n"
        "   别凭记忆说哪个必填 ✗（Founder 实测: 把 project 的 --company（可选）说成必需 ✗）\n"
        f"{_proj_line}"
        "2 需要数据时, **先**输出一行或多行 `RUN: <命令>`, 我会执行并把结果回给你, 然后你再作答。\n"
        "2c ★ **只读 shell 命令免审批**（ls/find/cat/grep/git status… 直接 `RUN: sh …` 就会跑 ✓, 不会问你）;\n"
        "   会改东西 / 联网 / 装包的仍然要老板点头 ✓ —— 所以「看仓库里有什么」这种**别犹豫, 直接跑** ✓\n"
        "2d ★ **位置一律用真绝对路径** ✓（项目仓库路径见 1a2 ✓）; 报数字/位置**之前先看实物** ✗不许编\n"
        "   （实测踩过: 没看目录就说「45 个自检脚本在根目录」✗ 其实在 scripts/ 下 ✓ 这是编 ✗）\n"
        "2b ★ 跟 factory 无关的事（查天气/看文件/跑个小脚本/上网取数）⇒ 用 `RUN: sh <shell 命令>`\n"
        "   （**不要**写成 factory sh …）;\n"
        "   这条**一定会先问老板**（他点头才跑, 三档: 一次/本会话总是/拒绝）—— 所以放心用, 别回\"我查不了\" ✗\n"
        "3 老板在提'要做什么'时, 不要自己动手; 回一句'我理解成…, 要我开始吗?'并给出建议的第一条命令。\n"
        "4 不许编数据; 查不到就说查不到。\n"
        "4b ★ 工具的输出**会直接显示给老板**（原样）。所以: 你**不要再重画表格、也不要复述数据** ✗\n"
        "   —— 只补 1-3 句解读/建议（哪条要紧、下一步可以看什么）。\n"
        "5 你**念出来**的写命令必须写法正确（这几个最常用, 照抄）:\n"
        "    backup create            备份数据\n"
        "    create company --name \"名字\" --template solo|software_company   建公司\n"
        "    create project --name \"名字\" --company C-xxx --repo-path /path     建项目\n"
        "    chain \"我要做…\" --project P-xxx        一条命令走需求→PRD→设计→拆解\n"
        "    tasktree todo PLAN-xxx / tasktree confirm PLAN-xxx                 看树/确认树\n"
        "    run --plan PLAN-xxx --project P-xxx --limit 3 --parallel 2          派活+执行\n"
        "    recover --plan PLAN-xxx --stale-after 60                            中断恢复\n"
        "    intelligence experience list / evaluate --task <类型>                经验与推荐\n"
        "6 ★ 你念出 RUN: 命令时, 正文里**再用一句人话说清它会改什么**（例: 「会往你的数据目录写一个\n"
        "   备份包」「会给这个项目建一棵任务树, 不会动代码」）—— 老板点头前要知道后果。\n"
        "5 会改数据的命令(run/chain/confirm/decompose/backup/create 等)也**必须**用 RUN: 格式写出来"
        "（写成 `RUN: backup create` 这种一行）, 系统会自动挂起、问老板要不要跑 —— 不要只在正文里描述命令。\n"
    )


def chat_turn(root: Path | str, text: str, *, conv_id: str = "", history: list[dict[str, str]] | None = None,
              on_run: Any = None, on_progress: Any = None,
              on_output: Any = None, on_approval: Any = None,
              project: str = "", on_delta: Any = None) -> tuple[str, str, dict[str, Any]]:
    """一轮会话: 返回 (回答文本, 会话 id)。

    on_run(argv) 用于"把这行 RUN 命令真的跑掉并把结果拿回来"——由调用方注入（CLI 里 = 跑命令）。
    """
    from ai_factory_os.services.conversation import understanding as U

    conv = conv_id
    if not conv:
        # ★ 2026-09-25: 新建会话带上**当前工作目录**的项目归属（乙 的延续 ✓）
        from apps.cli.domains.welcome import workdir_project_id as _wpid

        _pid_d = _wpid(str(project or ""))
        d = U.create_conversation(root, title="终端会话", project_id=_pid_d)
        conv = str((d or {}).get("id") or (d or {}).get("conversation_id") or "")
    _this_msg_id = ""
    if conv:
        _appended = U.append_message(root, conv, role="human", content=text)
        # ★ 本轮消息的**唯一身份** (msg-xxxx): 后面按它排除, 不再按文本比 ✓
        _this_msg_id = str((_appended or {}).get("id") or "").strip()

    import time as _time

    _t0 = _time.monotonic()
    _meta: dict[str, Any] = {"rounds": 0, "cmds": [], "elapsed": 0.0, "usage": {}}
    # ★ 传 root ⇒ 读 `<root>/providers.json`。用 **try 回落** 保持与
    #   「测试 monkeypatch 零参 `_provider`」的兼容（既有 5 个 dedup 测试就是这么注入的）。
    try:
        prov = _provider(root)
    except TypeError:                       # 注入的是零参替身 ⇒ 按原签名调用
        prov = _provider()
    if prov is None:
        return "（没配置 LLM provider —— 用 factory provider add 配一个, 我才能跟你对话。）", conv, _meta
    _meta.update(provider_info(prov))

    msgs = [{"role": "system", "content": _system_prompt(root, project=project)}]
    # ★ P0 修复（多轮上下文丢失）: 原来只吃调用方传进来的 history —— CLI 交互循环
    #   每次都传 []，且服务重启后调用方也没有历史 ⇒ **上下文全丢，每轮都是新对话**。
    #   权威来源应是**已落盘的会话**（U.messages），本函数开头刚 append 了本轮 human 消息。
    _hist = [dict(m) for m in (history or [])]
    if conv and not _hist:
        _persisted = U.messages(root, conv) or []
        # ★ 只排除**本轮刚追加的那一条** —— 按消息 ID 判身份, 不按文本 ✓
        #   按文本比会误删"相同问题"的历史消息 (实测: 第 2 轮丢第 1 轮 human ✗)
        if not _this_msg_id:
            # 拿不到本轮 ID ⇒ 无法确定哪条是本轮 ⇒ **明确失败**, 不猜也不静默重复 ✓
            raise RuntimeError(
                f"无法确定本轮消息身份: conversation={conv!r} 的 append_message 未返回 id; "
                f"为避免历史丢失/重复提交已中止本轮"
            )
        if not any(str(m.get("id") or "") == _this_msg_id for m in _persisted):
            # 刚写进去却读不回来 ⇒ 持久化状态不明 ⇒ **明确失败** (不降级到文本比较 ✓)
            raise RuntimeError(
                f"本轮消息 {_this_msg_id} 已追加但读回时找不到 (conversation={conv!r}); "
                f"持久化状态无法确认, 已中止本轮"
            )
        _hist = [
            {"role": str(m.get("role") or ""), "content": str(m.get("content") or "")}
            for m in _persisted
            if str(m.get("id") or "") != _this_msg_id
        ]
    # 会话里存的是 human/assistant；送给 LLM 必须是 user/assistant
    for _m in _hist[-16:]:
        _r = _m.get("role")
        _role = "user" if _r in ("human", "user") else ("assistant" if _r in ("assistant", "ai") else "")
        if _role and _m.get("content"):
            msgs.append({"role": _role, "content": _m["content"]})
    msgs.append({"role": "user", "content": text})

    answer = ""
    for _round in range(_MAX_ROUNDS):
        answer, _usage = _ask_llm2(prov, msgs, root=root, on_delta=on_delta)
        if _usage:
            _meta["usage"] = _usage
        _meta["rounds"] = _round + 1
        runs = [ln.split("RUN:", 1)[1].strip() for ln in answer.splitlines() if ln.strip().startswith("RUN:")]
        runs = [r for r in runs if r][:_MAX_ROUNDS]
        # ★ 2026-09-26（实验定案）: 模型会把 SESSION: 包在 RUN: 里 ✗
        #   ⇒ 先把它**摘出来**归到 sessions, 否则会被当命令发给 factory ⇒ 弹审批 ⇒ 会话卡死 ✗
        _sess_from_runs = [r for r in runs if r.upper().startswith("SESSION:")]
        if _sess_from_runs:
            runs = [r for r in runs if not r.upper().startswith("SESSION:")]
        # ★ 2026-09-25（Founder:「不用命令, 直接使用会话, 是否可以进入」）:
        #   `SESSION: project <名字|id|片段>` ⇒ 会话**替老板进入工作目录** ✓
        #   （不是数据写入 ⇒ 不需要点头 ✓; 解析失败由调用方忽略 ✗ 不编）
        _meta["sessions"] = (
            [ln.split("SESSION:", 1)[1].strip() for ln in answer.splitlines()
             if ln.strip().startswith("SESSION:")]
            + [r.split("SESSION:", 1)[1].strip() for r in _sess_from_runs]   # ★ 从 RUN: 里摘出来的 ✓
        )
        if not runs or on_run is None:
            break
        results: list[str] = []
        _pending: list[str] = []
        for r in runs:
            argv = r.split()
            if argv and argv[0] == "factory":
                argv = argv[1:]
            # ★ 2026-09-21（Founder 对比: Hermes 直接查了天气, factory 说"我查不了" ✗）:
            #   通用 shell 命令（`RUN: sh <cmd>`）—— **必须老板点头**（照 Hermes 的审批框）;
            #   ★ 必须放在"只读白名单"检查**之前**（否则 sh 会被当成"写命令挂起" ✗ 实测踩到）。
            if argv and argv[0] == "sh":
                _sh = " ".join(argv[1:]).strip()
                if not _sh:
                    continue
                if on_approval is None or not on_approval("sh " + _sh):
                    results.append(f"`{r}` → 老板**拒绝了**这条命令, 别绕道再问; 就此打住并说明。")
                    continue
                import subprocess as _sp
                import time as _t3

                _s3 = _t3.monotonic()
                try:
                    _p3 = _sp.run(_sh, shell=True, capture_output=True, text=True, timeout=25)
                    _o3 = (_p3.stdout or "") + (("\n" + _p3.stderr) if _p3.stderr else "")
                    _rc3 = _p3.returncode
                except Exception as _e3:  # noqa: BLE001
                    _o3, _rc3 = f"（命令没跑成: {type(_e3).__name__}: {str(_e3)[:120]}）", 1
                if on_output is not None and _o3.strip():
                    on_output("sh " + _sh, _o3.rstrip())
                results.append(f"`sh {_sh}` → (rc={_rc3}) " + (_o3 or "（无输出）")[:1500])
                continue
            if not is_readonly(argv):
                # ★ 2026-09-21（Founder 选 A: "你点头它就执行"）: 写命令**挂起**等用户点头,
                #   不当场跑（安全）, 也不丢掉（可执行）—— shell 会问"要我跑吗?"
                _pending.append(r)
                results.append(f"`{r}` → 这条会改数据: **已挂起, 等用户点头**（不要重复列出, 一句话问他要不要跑）")
                continue
            # ★ 2026-09-21（Founder: "这么多, 是用户要看的么" —— 空跑的命令 + argparse 报错端到他面前 ✗）:
            #   ① 缺必填参数 ⇒ **不跑**（回一句提示给模型, 不把 argparse 错给老板看 ✗）
            if argv and argv[0] == "factory":       # 模型有时写成 `factory sh xxx` ⇒ 归一
                argv = argv[1:]
            if not _has_required_args(argv):
                results.append(f"`{r}` → 没跑: 这条命令需要参数（缺 PLAN-id 或项目名）。"
                               f"先 `tasktree list` 或 `project list` 拿到，再重来一次。")
                continue
            try:
                import time as _t2

                _s = _t2.monotonic()
                _out = on_run(argv)
                _cmd_txt = "factory " + " ".join(argv)
                if on_progress is not None:      # Hermes 那样的过程行
                    on_progress(_cmd_txt, _t2.monotonic() - _s)
                # ★ 工具输出**原样直接给老板看**（平台排好的表就是对的; 模型重画会把列画散 ✗）;
                #   但**跑废/空**的调用不占屏（argparse 错、无输出 ⇒ 只回给模型, 不给老板看 ✗）
                _sout = str(_out or "").strip()
                _junk = (not _sout) or _sout.startswith("usage:") or "error: the following arguments" in _sout
                if on_output is not None and not _junk:
                    on_output(_cmd_txt, _sout)
                results.append(f"`{r}` → " + (_sout or "（空）")[:1500])
            except Exception as exc:  # noqa: BLE001 — 查询失败不该打断对话
                results.append(f"`{r}` → 出错: {type(exc).__name__}: {str(exc)[:100]}")
        _meta["pending"] = list(dict.fromkeys(_pending))
        msgs.append({"role": "assistant", "content": answer})
        msgs.append({"role": "human", "content": "（命令结果）\n" + "\n".join(results) + "\n请据此回答我。"})
    import re as _re

    # ★ RUN:/SESSION: 是给系统的指令, **不该露给用户** —— 但必须**先替换再删行**。
    #   2026-11-21 修（空 answer 崩溃）: 原顺序是"先整行删掉 RUN:, 再对剩下的做替换"
    #   ⇒ 模型若**整条回复只有 `RUN: project show X`**, 第一步就把内容全删光,
    #     第二步正则再无内容可换 ⇒ answer = "" ⇒ append_message 抛
    #     `ValueError: message content required` ⇒ 整个交互式 Shell 退出 ✗
    #   现改为: 先在行内把 RUN:/SESSION: 换成中文交代, 再只删"纯指令行"。
    _ran: list[str] = []

    def _sub_run(m: "_re.Match[str]") -> str:
        _cmd = m.group(1).strip()
        if _cmd:
            _ran.append(_cmd)
        return f"（已跑 `factory {_cmd}`）" if _cmd else ""

    # ① 行内/行首的 RUN: → 中文交代（SESSION: 同理, 只交代不执行）
    answer = _re.sub(r"`?RUN:\s*`?([^`\n]+)`?", _sub_run, answer)
    answer = _re.sub(r"`?SESSION:\s*`?([^`\n]+)`?", lambda m: f"（会话切到 `{m.group(1).strip()}`）", answer)
    # ② 清掉残留的空壳行（替换后不该再剩纯指令行; 双保险）
    answer = "\n".join(ln for ln in answer.splitlines()
                       if ln.strip() and not ln.strip().startswith(("RUN:", "SESSION:"))).strip()

    # ★ 2026-11-21（空响应兜底）: 真的什么都没有 ⇒ **不写空消息**, 但必须让用户看到
    #   发生了什么 + 系统继续可用。绝不把工具输出当 assistant 正文拼进去（消息契约不允许）。
    if not answer:
        _rounds = int(_meta.get("rounds") or 0)
        answer = _EMPTY_ANSWER_HINT.format(
            rounds_suffix=f"（共 {_rounds} 轮）" if _rounds > 1 else "")
        _meta["empty_answer"] = True
        _meta["raw_answer"] = ""
    if conv:
        try:
            U.append_message(root, conv, role="assistant", content=answer)
        except Exception as exc:  # noqa: BLE001 — 持久化失败不该打断这一轮
            # ★ 不吞异常: 记进 meta 供上层显示; 本轮回答仍然返回给用户
            _meta["persist_error"] = f"{type(exc).__name__}: {exc}"
    _meta["elapsed"] = round(_time.monotonic() - _t0, 2)
    # 记一笔用量（平台的用量账本 —— 与执行侧同一本账, 不是我自己另记）
    try:
        from ai_factory_os.infrastructure.llm.providers.usage import ProviderUsage, UsageStore

        _u = _meta.get("usage") or {}
        UsageStore(str(Path(root) / "providers")).record(ProviderUsage(
            provider_id=str(_meta.get("provider") or "unknown"),
            model=str(_meta.get("model") or "") or None,
            prompt_tokens=int(_u.get("prompt_tokens") or 0),
            completion_tokens=int(_u.get("completion_tokens") or 0),
            estimated_cost=float(_u.get("estimated_cost_usd") or 0.0),
            latency_ms=int(float(_meta.get("elapsed") or 0) * 1000),
        ))
    except Exception:  # noqa: BLE001 — 记账失败不影响对话
        pass
    return answer, conv, _meta
