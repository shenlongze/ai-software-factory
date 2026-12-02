"""S1 专项：T1 结构化动作清单 + T2 环境事实注入。

## 验收目标

T1：
  1. 动作清单**从真实 parser 生成**（不手抄）
  2. 不存在的命令 ⇒ lookup 返回 None（模型不得编造）
  3. 只读判定按**子命令粒度**（project list 只读 / project adopt 非只读）
  4. 向后兼容：生成失败不阻断会话

T2：
  5. 每个事实都有 provenance（verified / absent）
  6. **absent 事实不得携带值**（防编造默认值）
  7. 只渲染 verified；absent 明确写"未知"
  8. 用户文本/模型输出**不能**进入系统事实

## 铁律

★ 全部使用隔离 tmp root，不读生产 `~/.factory`。
"""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT))
sys.path.insert(0, str(REPO_ROOT / "src"))

from ai_factory_os.contracts.actions import (  # noqa: E402
    ActionArg,
    ActionCatalog,
    ActionSpec,
    normalize_action_name,
)
from ai_factory_os.contracts.envfacts import (  # noqa: E402
    EnvironmentFacts,
    Fact,
    collect_environment_facts,
)
from apps.cli.actions_catalog import (  # noqa: E402
    build_action_catalog,
    build_catalog_from_chat,
)


# ============================================================ T1 动作清单


def test_catalog_generated_from_real_parser() -> None:
    """★ T1-1：清单真实来自 parser，不是手抄。"""
    cat = build_catalog_from_chat()
    assert len(cat) > 20, f"动作数过少: {len(cat)}"
    assert cat.generated_from.startswith("argparse:"), cat.generated_from
    # 抽查几个一定存在的命令
    for must in ("status", "project", "run", "agent"):
        assert cat.has(must), f"缺失真实命令: {must}"


def test_catalog_matches_top_command_names() -> None:
    """★ 清单与 `_top_command_names()` **同源**（不漂移）。"""
    from apps.cli.main import _top_command_names  # noqa: PLC0415

    cat = build_catalog_from_chat()
    real = _top_command_names()
    assert real, "parser 读不到顶层命令"
    missing = real - set(cat.names())
    assert not missing, f"清单漏了真实命令: {sorted(missing)}"


def test_nonexistent_command_returns_none() -> None:
    """★ T1-2：不存在的命令 ⇒ None（模型不得编造）。"""
    cat = build_catalog_from_chat()
    for bogus in ("nosuchcmd", "fake_command", "project_nonexistent", "", "   "):
        assert cat.lookup(bogus) is None, f"不应存在: {bogus!r}"
        assert cat.has(bogus) is False


@pytest.mark.parametrize("raw,expect", [
    ("project", "project"),
    ("factory project", "project"),
    ("  PROJECT  ", "project"),
    ("`status`", "status"),
    ("$ run", "run"),
])
def test_normalize_action_name(raw: str, expect: str) -> None:
    """命令名归一化：容忍前缀/大小写/引号。"""
    assert normalize_action_name(raw) == expect


def test_normalize_rejects_empty() -> None:
    for raw in ("", "   ", "``"):
        assert normalize_action_name(raw) is None


def test_readonly_is_subcommand_granular() -> None:
    """★ T1-3：只读判定按**子命令粒度** —— 这是真实需求。

    `project list` 只读，但 `project adopt` 会写数据。
    如果把整个 project 标成只读 ⇒ 写命令被自动执行 ⇒ 安全事故。
    """
    cat = build_catalog_from_chat()
    p = cat.lookup("project")
    assert p is not None
    # project 整体不是只读（有 adopt 等写子命令）
    assert p.readonly is False
    # 但 list / show 是只读
    assert p.is_readonly_call("list") is True
    assert p.is_readonly_call("show") is True
    # adopt 不是
    assert p.is_readonly_call("adopt") is False


def test_whole_readonly_commands_are_marked() -> None:
    """整体只读的命令（status/dashboard/kanban）必须标对。"""
    cat = build_catalog_from_chat()
    for name in ("status", "dashboard", "kanban"):
        a = cat.lookup(name)
        assert a is not None, name
        assert a.readonly is True, f"{name} 应整体只读"
        assert a.requires_approval is False


def test_write_commands_require_approval() -> None:
    """写命令必须要求批准。"""
    cat = build_catalog_from_chat()
    for name in ("backup", "chain", "init"):
        a = cat.lookup(name)
        assert a is not None, name
        assert a.requires_approval is True, f"{name} 应需批准"


def test_args_extracted_from_parser() -> None:
    """参数从 parser 真实提取（不是空壳）。"""
    cat = build_catalog_from_chat()
    r = cat.lookup("run")
    assert r is not None
    assert len(r.args) > 0, "run 应解析出参数"
    names = {a.name for a in r.args}
    assert "project" in names, f"run 应含 --project: {names}"


def test_catalog_prompt_rendering_has_no_fabrication_hint() -> None:
    """提示词里必须明确"只能从这里选"。"""
    cat = build_catalog_from_chat()
    text = cat.render_for_prompt()
    assert "只读·自动执行" in text
    assert "需批准" in text
    # 只读 shell 前缀也要告知
    assert cat.readonly_shell, "只读 shell 前缀不应为空"


def test_catalog_duplicate_names_rejected() -> None:
    """重名会让模型选错 ⇒ 构造时拒绝。"""
    a = ActionSpec(name="dup")
    with pytest.raises(ValueError, match="重名"):
        ActionCatalog(actions=(a, ActionSpec(name="dup")))


def test_catalog_degrades_gracefully_on_parser_failure() -> None:
    """★ T1-4 向后兼容：parser 结构读不到 ⇒ 空清单，**不编造**。"""

    class _NoChoices:
        _actions: list = []

    cat = build_action_catalog(parser=_NoChoices())
    assert len(cat) == 0, "读不到结构时必须返回空，而不是编造"
    assert "empty" in cat.generated_from


def test_action_spec_signature_readable() -> None:
    """签名可读（供提示词/调试）。"""
    a = ActionSpec(
        name="run",
        subcommands=(),
        args=(ActionArg(name="project", kind="option", has_default=False),))
    s = a.signature()
    assert "run" in s and "--project" in s


# ============================================================ T2 环境事实


def test_absent_fact_must_not_carry_value() -> None:
    """★ T2-6：absent 事实**不得携带值** —— 这是防编造的类型级保险。"""
    with pytest.raises(ValueError, match="absent 事实不得携带值"):
        Fact(key="项目数", value=42, provenance="absent")


def test_absent_fact_with_none_is_ok() -> None:
    f = Fact(key="x", value=None, provenance="absent")
    assert f.provenance == "absent"


def test_unknown_provenance_rejected() -> None:
    with pytest.raises(ValueError, match="未知 provenance"):
        Fact(key="x", value=1, provenance="guessed")


def test_collect_reads_real_cwd(tmp_path: Path) -> None:
    """★ T2-1：工作目录真实来自 os.getcwd，不是编的。"""
    facts = collect_environment_facts(root=tmp_path)
    cwd = facts.get("工作目录")
    assert cwd, "工作目录必须真实读到"
    assert Path(cwd).is_absolute()


def test_collect_marks_unreadable_as_absent(tmp_path: Path) -> None:
    """★ 读不到的项目/会话 ⇒ absent，不是空字符串冒充。"""
    facts = collect_environment_facts(root=tmp_path, project="", company="")
    assert facts.is_verified("当前项目") is False
    assert facts.get("当前项目") is None


def test_collect_reads_real_projects(tmp_path: Path) -> None:
    """★ 已知项目来自真实 org 项目库。"""
    from ai_factory_os.services.organization.projects import (  # noqa: PLC0415
        Project,
        ProjectStore,
    )

    org = tmp_path / "org"
    org.mkdir(parents=True)
    store = ProjectStore(org)
    # ★ ProjectStore 的真实写入口是 save_project(Project)（无 create_project）
    store.save_project(Project(id="P-probe001", name="probe-proj",
                               goal="gap test"))

    facts = collect_environment_facts(root=tmp_path)
    projects = facts.get("已知项目")
    assert projects, "应读到刚创建的项目"
    assert any("probe-proj" in str(p) for p in projects), projects


def test_render_marks_absent_as_unknown(tmp_path: Path) -> None:
    """★ T2-7：absent 渲染成"未知"，明确告诉模型别猜。"""
    facts = collect_environment_facts(root=tmp_path)
    text = facts.render_for_prompt()
    assert "未知" in text
    assert "不要猜测" in text


def test_render_includes_actions_section(tmp_path: Path) -> None:
    """动作清单与事实渲染在同一块（模型一次看到）。"""
    cat = build_catalog_from_chat()
    facts = collect_environment_facts(
        root=tmp_path, actions_prompt=cat.render_for_prompt())
    text = facts.render_for_prompt()
    assert "【系统事实" in text
    assert "【可执行动作" in text


def test_render_omits_value_for_absent(tmp_path: Path) -> None:
    """absent 事实不能把值渲染出来（哪怕内部有残留）。"""
    facts = EnvironmentFacts(facts=(
        Fact("有值", "real-value", "verified"),
        Fact("没值", None, "absent"),
    ))
    text = facts.render_for_prompt()
    assert "real-value" in text
    assert "没值: **未知**" in text


def test_last_result_is_injected_when_given(tmp_path: Path) -> None:
    """上一步执行结果来自真实执行记录（调用方传入），不是模型输出。"""
    facts = collect_environment_facts(
        root=tmp_path,
        last_result={"ok": False, "argv": ["project", "list"], "code": 1,
                     "stderr": "boom"})
    last = facts.get("上一步执行结果")
    assert last is not None
    assert last["ok"] is False
    assert last["退出码"] == 1


def test_system_prompt_contains_facts_and_catalog(tmp_path: Path) -> None:
    """★ 端到端：会话提示词里真的注入了事实块与动作清单。"""
    from apps.cli.domains.chat import _system_prompt  # noqa: PLC0415

    p = _system_prompt(tmp_path)
    assert "【系统事实" in p
    assert "【可执行动作" in p
    assert "工作目录" in p
    assert "不得调用" in p or "不得编造" in p


def test_system_prompt_survives_catalog_failure(tmp_path: Path,
                                               monkeypatch: pytest.MonkeyPatch) -> None:
    """★ 向后兼容：生成器炸了，会话仍可用（退回旧提示词）。"""
    import apps.cli.actions_catalog as ac  # noqa: PLC0415

    def _boom(*a, **k):
        raise RuntimeError("catalog exploded")

    monkeypatch.setattr(ac, "build_catalog_from_chat", _boom)
    from apps.cli.domains.chat import _system_prompt  # noqa: PLC0415

    p = _system_prompt(tmp_path)
    assert "你是 AI Factory OS 的终端助手" in p, "提示词本体必须还在"
    assert "【可执行动作" not in p, "失败时不应有动作块"
