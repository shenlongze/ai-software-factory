"""交互式 Shell 补全菜单布局 —— 回归测试（2026-11-21 第七轮）。

## 真实根因（代码证据）

`apps/cli/domains/welcome.py` 的 `_make_session()` 里写死：

    reserve_space_for_menu=4

prompt_toolkit 用它决定主布局给补全菜单预留多少行
（`prompt_toolkit/shortcuts/prompt.py:1307` → `Dimension(min=space)`）。
而 `/` 的候选有 **62 个**（13 个会话命令 + 49 个 factory 命令）

⇒ 主布局只保证 4 行 ⇒ 其余候选被裁进菜单内部滚动条，
   菜单紧贴输入框/状态栏，可视区域极小（正是用户截图的现象）。

## 本文件守什么

    ① 菜单行数随终端高度变化（不再写死 4）
    ② 永远给输入行 + 底部工具栏留出空间（不遮挡）
    ③ 小终端也不塌成 0 行（保底可操作）
    ④ 大终端能铺开（容纳更多候选）
    ⑤ 每次 prompt 前重算（resize 后有效）
    ⑥ 不影响非 `/` 输入路径与原有交互
"""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from apps.cli.domains import welcome as W  # noqa: E402


class _FakeSession:
    """最小替身：只需要能读写 reserve_space_for_menu。"""

    def __init__(self, value: int = 4) -> None:
        self.reserve_space_for_menu = value


# ------------------------------------------------------------------ ① 动态高度


@pytest.mark.parametrize("rows", [8, 10, 12, 20, 24, 40, 60, 100])
def test_menu_height_tracks_terminal_rows(rows: int) -> None:
    s = _FakeSession()
    n = W._fit_menu_height(s, rows=rows)
    assert n >= W._MENU_MIN_ROWS, f"{rows} 行终端给出的菜单太小: {n}"
    assert s.reserve_space_for_menu == n, "必须写回 session（否则不生效）"
    # 给输入区/工具栏留的空间必须够
    assert rows - n >= W._CHROME_ROWS or n == W._MENU_MIN_ROWS


def test_big_terminal_gets_more_rows_than_small() -> None:
    small = W._fit_menu_height(_FakeSession(), rows=12)
    big = W._fit_menu_height(_FakeSession(), rows=80)
    assert big > small, f"大终端应比小终端能显示更多（实得 {small} vs {big}）"


def test_big_terminal_can_show_many_candidates() -> None:
    """★ 大终端要能铺开 —— 62 个候选不该只能看 4 个。"""
    n = W._fit_menu_height(_FakeSession(), rows=60)
    assert n >= 20, f"60 行终端只给 {n} 行菜单，仍然看不全"


def test_small_terminal_never_collapses() -> None:
    """★ 小终端也不能塌成 0/1 行（那样没法选）。"""
    for rows in (5, 6, 7, 8):
        n = W._fit_menu_height(_FakeSession(), rows=rows)
        assert n >= W._MENU_MIN_ROWS, f"{rows} 行终端菜单塌成 {n}"


def test_result_never_overflows_terminal() -> None:
    """★ 菜单 + 输入区不得超出终端行数（否则会被裁 / 遮挡状态栏）。"""
    for rows in range(5, 121, 7):
        n = W._fit_menu_height(_FakeSession(), rows=rows)
        assert n + W._CHROME_ROWS <= max(rows, W._MENU_MIN_ROWS + W._CHROME_ROWS)


# ------------------------------------------------------------------ ② 不遮挡


def test_reserves_space_for_input_and_toolbar() -> None:
    """★ 必须始终给输入行 + 底部工具栏留地方（不遮挡光标/状态栏）。"""
    for rows in (10, 16, 24, 40, 60):
        s = _FakeSession()
        n = W._fit_menu_height(s, rows=rows)
        left = rows - n
        assert left >= W._CHROME_ROWS, f"{rows} 行终端下只剩 {left} 行给输入区（需 >= {W._CHROME_ROWS}）"


def test_chrome_rows_covers_prompt_and_toolbar() -> None:
    """_CHROME_ROWS 至少要覆盖「提示行 + 工具栏」。"""
    assert W._CHROME_ROWS >= 2


# ------------------------------------------------------------------ ③ 写回


def test_writes_back_to_session() -> None:
    s = _FakeSession(value=4)
    W._fit_menu_height(s, rows=40)
    assert s.reserve_space_for_menu != 4, "值没变 ⇒ 修复无效"


def test_readonly_attribute_does_not_crash() -> None:
    """老版本 prompt_toolkit 该属性只读 ⇒ 不许抛异常把会话搞崩。"""

    class _RO:
        @property
        def reserve_space_for_menu(self):
            return 4

    assert W._fit_menu_height(_RO(), rows=40) >= W._MENU_MIN_ROWS


# ------------------------------------------------------------------ ④ 重算时机


def test_recalculated_on_every_prompt() -> None:
    """★ _read_input 必须每次 prompt 前重算（resize 后才有机会生效）。"""
    import inspect

    src = inspect.getsource(W._read_input)
    assert "_fit_menu_height" in src, "_read_input 里没有调用 _fit_menu_height"
    assert src.index("_fit_menu_height") < src.index(".prompt(prompt)"), \
        "必须在 prompt 之前调用"


def test_resize_produces_new_height() -> None:
    """模拟 resize：同一 session 两次调用，行数变化要反映出来。"""
    s = _FakeSession()
    a = W._fit_menu_height(s, rows=24)
    b = W._fit_menu_height(s, rows=60)
    c = W._fit_menu_height(s, rows=12)
    assert a != b and b != c
    assert s.reserve_space_for_menu == c, "最后一次尺寸必须生效"


# ------------------------------------------------------------------ ⑤ 候选不为掩盖问题而减少


def test_menu_records_full_candidate_count() -> None:
    """★ 不许靠"减少候选"掩盖布局问题 —— `/` 的候选必须保持完整。"""
    items = W._menu_for("/")
    assert len(items) >= 50, f"`/` 的候选只有 {len(items)} 个（疑似被砍）"
    names = [n for n, _ in items]
    assert len(names) == len(set(names)), "候选有重复"


def test_menu_filter_still_works() -> None:
    """过滤逻辑保持不变（打 `/h` 应只剩以 /h 开头的）。"""
    items = W._menu_for("/h")
    assert items, "`/h` 无候选"
    assert all(n.startswith("/h") for n, _ in items)


def test_descriptions_preserved() -> None:
    """描述样式不能顺手丢掉（要求 9：保持命令描述样式）。"""
    items = dict(W._menu_for("/"))
    assert items, "候选为空"
    assert any(bool(v) for v in items.values()), "候选都没有描述"


# ------------------------------------------------------------------ ⑥ 不碰其它路径


def test_completer_ignores_non_slash() -> None:
    """普通文本不触发补全 ⇒ 布局不受影响。"""
    from prompt_toolkit.completion import Completer  # noqa: F401
    from prompt_toolkit.document import Document

    sess_src = W._make_session
    # 用 _make_session 里的 completer 逻辑等价实现来验证"非 / 不产出候选"
    class _Doc:
        text_before_cursor = "hello"

    # 直接验证会话构造出的 completer 行为
    import tempfile

    with tempfile.TemporaryDirectory() as td:
        s = sess_src(td)
        got = list(s.completer.get_completions(Document("hello"), None))
    assert got == [], f"非斜杠输入不该产出候选，实得 {got}"


def test_completer_yields_for_slash() -> None:
    import tempfile

    from prompt_toolkit.document import Document

    with tempfile.TemporaryDirectory() as td:
        s = W._make_session(td)
        got = list(s.completer.get_completions(Document("/"), None))
    assert len(got) >= 50, f"`/` 应弹出全部候选，实得 {len(got)}"


def test_session_keeps_toolbar_and_style() -> None:
    """底栏与主题不能被这次修复弄丢。"""
    import tempfile

    with tempfile.TemporaryDirectory() as td:
        s = W._make_session(td)
    assert s.bottom_toolbar is not None, "底部工具栏没了"
    _cwt = s.complete_while_typing
    _val = _cwt() if callable(_cwt) else _cwt
    assert bool(_val) is True, "边打边提示被关了"
