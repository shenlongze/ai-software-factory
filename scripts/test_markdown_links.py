"""Markdown 链接检查器 —— 契约测试（2026-11-21 第四轮）。

守的规矩（对应本轮裁决）：
    ① 本地相对链接 / 图片 / 文件引用要真检查
    ② 标题锚点引用要真检查（含 GitHub slug 与显式 <a name>）
    ③ **代码块与行内代码里的链接不算链接**（markdown-it 天然保证，测试必须守）
    ④ 记录 文件路径 + 行号 + 原始链接 + 结果
    ⑤ 外部 URL 与本地检查**分离**；网络不可达 **≠** 无效（判 UNKNOWN 不判 FAIL）
    ⑥ PASS/FAIL/UNKNOWN/INCONCLUSIVE 四种结论严格区分
    ⑦ 不支持的语法（Wiki 链接等）明确标记，**不得静默通过**
    ⑧ 接入 check_policy 的 documentation 规则

★ 全部在 tmp_path 里跑；外部探测用 has_network=False 或 check_external=False 规避真实网络。
"""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from ai_factory_os.services.validation import check_policy as POL  # noqa: E402
from ai_factory_os.services.validation.markdown_links import (  # noqa: E402
    check_markdown_links,
)


@pytest.fixture()
def doc(tmp_path: Path) -> Path:
    """一个典型文档仓库：有图片、目标页、锚点。"""
    (tmp_path / "img").mkdir()
    (tmp_path / "img" / "a.png").write_bytes(b"PNG")
    (tmp_path / "docs").mkdir()
    (tmp_path / "docs" / "target.md").write_text(
        "# 目标页\n\n## 小节标题\n\n<a name=\"manual-anchor\"></a>\n", encoding="utf-8")
    return tmp_path


def _write(root: Path, name: str, text: str) -> Path:
    p = root / name
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(text, encoding="utf-8")
    return p


# ---------------------------------------------------------------- 本地链接


def test_valid_relative_link_passes(doc: Path) -> None:
    _write(doc, "README.md", "[目标](docs/target.md)\n")
    r = check_markdown_links(doc)
    assert r["state"] == "PASS"
    assert r["records"][0]["state"] == "PASS"


def test_broken_relative_link_fails(doc: Path) -> None:
    _write(doc, "README.md", "[坏的](docs/missing.md)\n")
    r = check_markdown_links(doc)
    assert r["state"] == "FAIL"
    assert "目标不存在" in r["records"][0]["why"]
    assert r["records"][0]["raw"] == "docs/missing.md"


def test_image_reference_checked(doc: Path) -> None:
    _write(doc, "README.md", "![图](img/a.png)\n![坏图](img/nope.png)\n")
    r = check_markdown_links(doc)
    assert r["state"] == "FAIL"
    kinds = {x["kind"] for x in r["records"]}
    assert kinds == {"image"}
    ok = [x for x in r["records"] if x["state"] == "PASS"]
    bad = [x for x in r["records"] if x["state"] == "FAIL"]
    assert len(ok) == 1 and len(bad) == 1


def test_parent_relative_link(doc: Path) -> None:
    _write(doc, "docs/sub.md", "[上一级](../img/a.png)\n")
    assert check_markdown_links(doc)["state"] == "PASS"


def test_absolute_path_link(doc: Path) -> None:
    target = doc / "docs" / "target.md"
    _write(doc, "README.md", f"[绝对]({target})\n")
    assert check_markdown_links(doc)["state"] == "PASS"


# ---------------------------------------------------------------- 锚点


def test_heading_anchor_passes(doc: Path) -> None:
    _write(doc, "README.md", "[小节](docs/target.md#小节标题)\n")
    r = check_markdown_links(doc)
    assert r["state"] == "PASS"
    assert "锚点存在" in r["records"][0]["why"]


def test_missing_anchor_fails(doc: Path) -> None:
    _write(doc, "README.md", "[没有](docs/target.md#不存在的标题)\n")
    r = check_markdown_links(doc)
    assert r["state"] == "FAIL"
    assert "锚点不存在" in r["records"][0]["why"]


def test_explicit_html_anchor_passes(doc: Path) -> None:
    _write(doc, "README.md", "[手写锚点](docs/target.md#manual-anchor)\n")
    assert check_markdown_links(doc)["state"] == "PASS"


def test_same_file_anchor(doc: Path) -> None:
    _write(doc, "README.md", "# 顶部\n\n[去顶部](#顶部)\n")
    assert check_markdown_links(doc)["state"] == "PASS"


def test_anchor_on_non_markdown_is_inconclusive(doc: Path) -> None:
    """目标是图片/二进制 ⇒ 锚点无法验证 ⇒ INCONCLUSIVE（不是 PASS 也不是 FAIL）。"""
    _write(doc, "README.md", "[图锚点](img/a.png#frag)\n")
    r = check_markdown_links(doc)
    assert r["state"] == "INCONCLUSIVE"
    assert r["records"][0]["state"] == "INCONCLUSIVE"


# ---------------------------------------------------------------- 代码块必须忽略


def test_fenced_code_block_links_ignored(doc: Path) -> None:
    _write(doc, "README.md", "```\n[假链接](nope.md)\n```\n")
    r = check_markdown_links(doc)
    assert r["records"] == [], "围栏代码块里的链接不得被当成链接"
    assert r["state"] == "UNKNOWN"      # 没有可判定的链接


def test_indented_code_block_links_ignored(doc: Path) -> None:
    _write(doc, "README.md", "普通段落\n\n    [缩进代码块里的假链接](nope.md)\n")
    assert check_markdown_links(doc)["records"] == []


def test_inline_code_links_ignored(doc: Path) -> None:
    _write(doc, "README.md", "`[行内代码](nope.md)`\n")
    assert check_markdown_links(doc)["records"] == []


def test_link_outside_code_still_caught(doc: Path) -> None:
    """代码块里的被忽略，但块外的真链接仍必须被抓到（不能因忽略而漏检）。"""
    _write(doc, "README.md",
           "```\n[假](a.md)\n```\n\n[真坏链接](b.md)\n")
    r = check_markdown_links(doc)
    assert len(r["records"]) == 1
    assert r["records"][0]["raw"] == "b.md"
    assert r["state"] == "FAIL"


# ---------------------------------------------------------------- 记录完整性


def test_record_has_path_line_and_raw(doc: Path) -> None:
    _write(doc, "docs/page.md", "# 头\n\n内容\n\n[坏](gone.md)\n")
    r = check_markdown_links(doc)
    rec = r["records"][0]
    assert rec["file"] == "docs/page.md"
    assert rec["line"] == 5, f"行号必须精确, 实得 {rec['line']}"   # 该链接在第 5 行
    assert rec["raw"] == "gone.md"
    assert rec["state"] == "FAIL"
    assert rec["text"], "应带该行原文便于定位"


def test_multiple_files_scanned(doc: Path) -> None:
    _write(doc, "a.md", "[x](docs/target.md)\n")
    _write(doc, "b/c.md", "[y](docs/target.md)\n")
    r = check_markdown_links(doc)
    files = {x["file"] for x in r["records"]}
    assert files == {"a.md", "b/c.md"}


def test_excluded_dirs_skipped(doc: Path) -> None:
    _write(doc, "node_modules/x/README.md", "[坏](nowhere.md)\n")
    r = check_markdown_links(doc)
    assert all("node_modules" not in x["file"] for x in r["records"])


# ---------------------------------------------------------------- 外部 URL 分离


def test_external_not_probed_by_default(doc: Path) -> None:
    """默认不探测外部 ⇒ 判 UNKNOWN（既不是 PASS 也不是 FAIL）。"""
    _write(doc, "README.md", "[外链](https://example.invalid/x)\n")
    r = check_markdown_links(doc)          # check_external 默认 False
    assert r["records"][0]["state"] == "UNKNOWN"
    assert r["state"] == "UNKNOWN"
    assert r["stats"]["external"] == 1


def test_no_network_means_unknown_not_fail(doc: Path) -> None:
    """★ 核心：没有网络时外部链接判 UNKNOWN，绝不能判成"链接无效"。"""
    _write(doc, "README.md", "[外链](https://example.invalid/x)\n")
    r = check_markdown_links(doc, has_network=False)
    assert r["records"][0]["state"] == "UNKNOWN"
    assert "不算无效" in r["records"][0]["why"]
    assert r["state"] == "UNKNOWN"


def test_external_and_local_counted_separately(doc: Path) -> None:
    _write(doc, "README.md",
           "[本地好](docs/target.md)\n[外链](https://example.invalid/x)\n")
    r = check_markdown_links(doc)
    assert r["stats"]["local"] == 1 and r["stats"]["external"] == 1
    # 本地全过 + 外部未判定 ⇒ 整体 UNKNOWN（不因本地 OK 就报 PASS）
    assert r["state"] == "UNKNOWN"


def test_local_fail_wins_over_external_unknown(doc: Path) -> None:
    """本地有坏链接 ⇒ FAIL 优先于外部 UNKNOWN。"""
    _write(doc, "README.md",
           "[坏](gone.md)\n[外链](https://example.invalid/x)\n")
    r = check_markdown_links(doc)
    assert r["state"] == "FAIL"


def test_mailto_and_data_ignored(doc: Path) -> None:
    # ★ data: URI 若含裸逗号/空格, CommonMark 不会解析成链接（markdown-it 行为）⇒
    #   测试用带尖括号的合法写法, 专测"recognized 但无需检查存在性"的 scheme
    _write(doc, "README.md",
           "[邮件](mailto:a@b.c)\n[数据](<data:image/png;base64,iVBORw0KGgo=>)\n")
    r = check_markdown_links(doc)
    assert r["stats"]["ignored"] == 2, f"实得 {r['stats']}"
    assert r["state"] == "UNKNOWN"       # 全是忽略项 ⇒ 无可判定


# ---------------------------------------------------------------- 不支持语法


def test_wiki_link_marked_unsupported(doc: Path) -> None:
    """`[[双链]]` 不是 CommonMark ⇒ 必须明确标记，不得静默通过。"""
    _write(doc, "README.md", "见 [[另一个页面]]\n")
    r = check_markdown_links(doc)
    assert r["unsupported"], "Wiki 链接必须进 unsupported"
    assert r["unsupported"][0]["syntax"] == "wiki_link"
    assert r["state"] == "INCONCLUSIVE", "有不支持的语法时不得报 PASS"


def test_unknown_scheme_marked(doc: Path) -> None:
    _write(doc, "README.md", "[笔记](obsidian://open?vault=x)\n")
    r = check_markdown_links(doc)
    assert any(u["syntax"] == "unknown_scheme" for u in r["unsupported"])
    assert r["state"] in ("INCONCLUSIVE", "UNKNOWN")


def test_no_markdown_files_is_unknown(doc: Path) -> None:
    empty = doc / "empty"
    empty.mkdir()
    r = check_markdown_links(empty)
    assert r["state"] == "UNKNOWN"
    assert "无法判定" in r["why"]


# ---------------------------------------------------------------- 策略接入


def test_documentation_policy_includes_link_check(doc: Path) -> None:
    """★ documentation 规则必须选上 markdown_links（不再是 unsupported）。"""
    res = POL.select_checks(doc, kind="documentation", doc_paths=["README.md"])
    kinds = [c["kind"] for c in res["checks"]]
    assert "markdown_links" in kinds
    assert not any(u["want"] == "markdown_link_check" for u in res["unsupported"]), \
        "链接检查已实现, 不该再登记为 unsupported"


def test_policy_link_check_defaults_no_external_probe(doc: Path) -> None:
    res = POL.select_checks(doc, kind="documentation", doc_paths=["README.md"])
    c = next(x for x in res["checks"] if x["kind"] == "markdown_links")
    assert c["check_external"] is False, "默认不探测外部（网络问题不该判成坏链接）"


def test_policy_table_mentions_implemented_link_check() -> None:
    tbl = POL.policy_table()
    doc_rule = " ".join(tbl["rules"]["documentation"])
    assert "markdown_links" in doc_rule
    assert "unsupported" not in doc_rule, "已实现, 规则表不该再说 unsupported"
