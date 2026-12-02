"""project show 真实性 —— 回归测试（2026-11-21 第六轮）。

## 审计发现的三类失真（都有实测证据）

① **把"查不到"写成 0**：`cmd_project_show` 里每个数据源都 `except: pass` 后记 0/空，
   磁盘/权限/格式问题在界面上和"真的没有"完全一样。
② **把"有 Plan 没叶"写成没有任务树**：只统计 `leaf_rows`（叶）。
   实测复现：`list_trees` 返回 1 棵，`leaf_rows` 返回 [] ⇒ 界面显示"（还没有）"。
③ **把"项目关联 0"写成"系统没有能力"**：`agents/skills/workflows` 是硬编码 `[]`。

## 本文件守什么

    state 契约: present / empty / missing / unscanned / unknown / error
    · 仓库不存在 / 存在但非 git / git 空仓库 / 正常仓库 —— 四种说法各不相同
    · 语言：识别出来了 / 识别过但没有源码 / 无法识别 —— 三者也不同
    · 任务树：无 Plan / 有 Plan 无叶 / 有叶 —— 三者也不同
    · 能力：系统注册数 与 项目关联数 分开
    · 查询失败必须是 error（可见），不能变 0
"""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from ai_factory_os.services.organization import project_detail as PD  # noqa: E402

PID = "P-showtest"


@pytest.fixture()
def root(tmp_path: Path) -> Path:
    r = tmp_path / "root"
    (r / "org").mkdir(parents=True)
    (r / "projects" / PID / "tasks").mkdir(parents=True)
    return r


def _mk_git_repo(path: Path, files: dict[str, str] | None = None) -> Path:
    path.mkdir(parents=True, exist_ok=True)
    subprocess.run(["git", "init", "-q"], cwd=path, check=True,
                   capture_output=True)
    for name, body in (files or {}).items():
        f = path / name
        f.parent.mkdir(parents=True, exist_ok=True)
        f.write_text(body, encoding="utf-8")
    subprocess.run(["git", "add", "-A"], cwd=path, check=True, capture_output=True)
    subprocess.run(["git", "-c", "user.email=t@t", "-c", "user.name=t",
                    "commit", "-qm", "init"], cwd=path, check=True, capture_output=True)
    return path


# ============================================================ 1. 仓库


def test_repo_missing(root: Path, tmp_path: Path) -> None:
    f = PD.repo_status(str(tmp_path / "nope"))
    assert f["state"] == PD.MISSING
    assert "不存在" in f["note"]
    assert f["value"]["exists"] is False


def test_repo_exists_but_not_git(root: Path, tmp_path: Path) -> None:
    """★ 关键：目录存在但不是 git ⇒ missing（不是 present，也不当成"不存在"）。"""
    d = tmp_path / "plain"
    d.mkdir()
    (d / "a.txt").write_text("x", encoding="utf-8")
    f = PD.repo_status(str(d))
    assert f["state"] == PD.MISSING
    assert "不是 git 仓库" in f["note"]
    assert f["value"]["exists"] is True
    assert f["value"]["is_git"] is False
    assert f["value"]["files"] == 1


def test_repo_empty_git(root: Path, tmp_path: Path) -> None:
    """git 仓库但没有任何文件 ⇒ empty（不是 present）。"""
    d = tmp_path / "emptygit"
    d.mkdir()
    subprocess.run(["git", "init", "-q"], cwd=d, check=True, capture_output=True)
    f = PD.repo_status(str(d))
    assert f["state"] == PD.EMPTY
    assert f["value"]["is_git"] is True and f["value"]["files"] == 0


def test_repo_healthy(root: Path, tmp_path: Path) -> None:
    d = _mk_git_repo(tmp_path / "repo", {"main.py": "print(1)\n"})
    f = PD.repo_status(str(d))
    assert f["state"] == PD.PRESENT
    assert f["value"]["is_git"] is True
    assert f["value"]["files"] >= 1
    assert f["value"]["head"]


def test_repo_no_path_registered(root: Path) -> None:
    f = PD.repo_status("")
    assert f["state"] == PD.MISSING
    assert "未登记" in f["note"]


# ============================================================ 2. 语言


def test_language_detected(root: Path, tmp_path: Path) -> None:
    d = _mk_git_repo(tmp_path / "py", {"main.py": "x=1\n", "util.py": "y=2\n"})
    f = PD.language_status(str(d))
    assert f["state"] == PD.PRESENT
    assert f["value"]["language"] == "python"


def test_language_unidentified_but_scanned(root: Path, tmp_path: Path) -> None:
    """★ 目录可读、识别器跑过、但没有源码 ⇒ empty（不是 unknown/识别失败）。"""
    d = tmp_path / "nocode"
    d.mkdir()
    (d / "readme.txt").write_text("hi", encoding="utf-8")
    f = PD.language_status(str(d))
    assert f["state"] == PD.EMPTY
    assert "没有可识别的源码" in f["note"]


def test_language_unknown_when_repo_missing(root: Path, tmp_path: Path) -> None:
    """★ 仓库不存在 ⇒ unknown（无法判定），**不能**说"确实没有语言"。"""
    f = PD.language_status(str(tmp_path / "gone"))
    assert f["state"] == PD.UNKNOWN
    assert "不等于没有语言" in f["note"]


# ============================================================ 3. Facts


def test_facts_missing_files(root: Path) -> None:
    f = PD.facts_status(root, PID)
    assert f["state"] == PD.MISSING
    assert "还没有知识库文件" in f["note"]


def test_facts_file_exists_but_zero(root: Path) -> None:
    """★ 文件在、但 0 条 ⇒ empty（有把握），与"文件都没有"区分开。"""
    k = root / "projects" / PID / "knowledge"
    k.mkdir(parents=True)
    (k / "facts.json").write_text(json.dumps({"facts": []}), encoding="utf-8")
    f = PD.facts_status(root, PID)
    assert f["state"] == PD.EMPTY
    assert "0 条事实" in f["note"]


def test_facts_present(root: Path) -> None:
    k = root / "projects" / PID / "knowledge"
    k.mkdir(parents=True)
    (k / "facts.json").write_text(
        json.dumps({"facts": [{"id": "f1"}, {"id": "f2"}]}), encoding="utf-8")
    f = PD.facts_status(root, PID)
    assert f["state"] == PD.PRESENT
    assert f["value"]["count"] == 2


def test_facts_corrupt_is_error_not_zero(root: Path) -> None:
    """★ 文件损坏 ⇒ error（可见），**不许**静默变成 0。"""
    k = root / "projects" / PID / "knowledge"
    k.mkdir(parents=True)
    (k / "facts.json").write_text("{ not json", encoding="utf-8")
    f = PD.facts_status(root, PID)
    assert f["state"] == PD.ERROR
    assert f.get("error")


# ============================================================ 4. TaskTree


def _write_tree(root: Path, plan_id: str, nodes: list[dict]) -> None:
    p = root / "projects" / PID / "tasks" / f"{plan_id}.json"
    p.write_text(json.dumps({"plan_id": plan_id, "project_id": PID,
                             "status": "confirmed", "nodes": nodes},
                            ensure_ascii=False), encoding="utf-8")


def test_trees_none(root: Path) -> None:
    f = PD.trees_status(root, PID)
    assert f["state"] == PD.MISSING
    assert "还没有任务树" in f["note"]


def test_trees_plan_without_leaves_is_unscanned(root: Path) -> None:
    """★ 核心缺陷复现：有 Plan、没有叶 ⇒ unscanned，**不能**报"没有树"。"""
    _write_tree(root, "PLAN-noleaf", [
        {"id": "PLAN-noleaf-p", "kind": "project", "title": "根", "parent_id": ""},
        {"id": "PLAN-noleaf-d", "kind": "domain", "title": "模块", "parent_id": "PLAN-noleaf-p"},
    ])
    f = PD.trees_status(root, PID)
    assert f["state"] == PD.UNSCANNED
    assert len(f["value"]["plans"]) == 1
    assert f["value"]["plans"][0]["leaves"] == 0
    assert f["value"]["plans"][0]["nodes"] == 2
    assert "尚未拆出" in f["note"]


def test_trees_with_leaves_is_present(root: Path) -> None:
    _write_tree(root, "PLAN-ok", [
        {"id": "PLAN-ok-p", "kind": "project", "title": "根", "parent_id": ""},
        {"id": "PLAN-ok-t1", "kind": "task", "title": "do", "parent_id": "PLAN-ok-p",
         "status": "done"},
        {"id": "PLAN-ok-t2", "kind": "task", "title": "todo", "parent_id": "PLAN-ok-p",
         "status": "todo"},
    ])
    f = PD.trees_status(root, PID)
    assert f["state"] == PD.PRESENT
    p = f["value"]["plans"][0]
    assert p["leaves"] == 2 and p["done"] == 1
    assert p["percent"] == 50.0


def test_trees_other_project_not_counted(root: Path) -> None:
    p = root / "projects" / "P-other" / "tasks"
    p.mkdir(parents=True)
    (p / "PLAN-x.json").write_text(json.dumps({
        "plan_id": "PLAN-x", "project_id": "P-other", "status": "confirmed",
        "nodes": [{"id": "PLAN-x-t", "kind": "task", "title": "t", "status": "todo"}]}),
        encoding="utf-8")
    f = PD.trees_status(root, PID)
    assert f["state"] == PD.MISSING
    assert f["value"]["plans_total"] == 1     # 系统里确实有树，但不是本项目的


# ============================================================ 5. 文档


def test_repo_docs_scanned_not_assumed(root: Path, tmp_path: Path) -> None:
    """★ 仓库里有 README/docs ⇒ 必须被发现（不能因为"没索引"就报 0）。"""
    d = _mk_git_repo(tmp_path / "docrepo", {
        "README.md": "# hi\n", "docs/guide.rst": "g\n", "notes.adoc": "n\n"})
    out = PD.docs_status(root, PID, str(d))
    st = out["repo_docs"]
    assert st["state"] == PD.PRESENT
    assert any("README.md" in x for x in st["value"])


def test_repo_docs_missing_repo(root: Path, tmp_path: Path) -> None:
    out = PD.docs_status(root, PID, str(tmp_path / "gone"))
    assert out["repo_docs"]["state"] == PD.MISSING


def test_prd_registered(root: Path) -> None:
    d = root / "projects" / PID / "product_truth"
    d.mkdir(parents=True)
    (d / "prds.json").write_text(json.dumps({"PRD-1": {"status": "approved"}}),
                                 encoding="utf-8")
    out = PD.docs_status(root, PID, "")
    assert out["prds"]["state"] == PD.PRESENT
    assert out["prds"]["value"][0]["id"] == "PRD-1"


def test_prd_absent_is_missing_not_zero(root: Path) -> None:
    out = PD.docs_status(root, PID, "")
    assert out["prds"]["state"] == PD.MISSING


# ============================================================ 6. 能力


def test_capabilities_separates_system_from_linked(root: Path) -> None:
    """★ agents 无项目字段 ⇒ linked 必须为 None（不是 0），并给出说明。"""
    cap = PD.capabilities_status(root, PID)
    for k in ("agents", "skills"):
        assert cap[k]["state"] in (PD.EMPTY, PD.PRESENT, PD.ERROR)
        if cap[k]["state"] != PD.ERROR:
            assert cap[k]["value"]["linked"] is None
            assert "linked_note" in cap[k]["value"]


def test_capabilities_empty_is_queried_empty(root: Path) -> None:
    """系统池真空 ⇒ empty（已查过），措辞与"查不到"不同。"""
    cap = PD.capabilities_status(root, PID)
    assert cap["agents"]["state"] == PD.EMPTY
    assert cap["agents"]["value"]["system"] == 0


# ============================================================ 7. 汇总契约


def test_build_has_all_sections_with_state(root: Path, tmp_path: Path) -> None:
    d = tmp_path / "r"
    d.mkdir()
    r = PD.build(root, PID, repo_path=str(d), description="")
    for k in ("description", "repository", "language", "facts", "trees", "docs",
              "capabilities"):
        assert k in r, f"缺 {k}"
    for k in ("repository", "language", "facts", "trees"):
        assert r[k]["state"] in (PD.PRESENT, PD.EMPTY, PD.MISSING,
                                 PD.UNSCANNED, PD.UNKNOWN, PD.ERROR)
    for k in ("prds", "artifacts", "repo_docs"):
        assert r["docs"][k]["state"]


def test_no_zero_masquerades_as_unknown(root: Path, tmp_path: Path) -> None:
    """★ 总纲：未知状态不得以 0 呈现 —— 每个 0 必须来自"已查询且为空"。"""
    r = PD.build(root, PID, repo_path=str(tmp_path / "gone"))
    # 仓库不存在 ⇒ 语言是 unknown 而不是 "empty"
    assert r["language"]["state"] == PD.UNKNOWN
    assert r["repository"]["state"] == PD.MISSING
    # facts 没文件 ⇒ missing 而不是 empty("0 条")
    assert r["facts"]["state"] == PD.MISSING


def test_state_text_covers_all(root: Path) -> None:
    for s in (PD.PRESENT, PD.EMPTY, PD.MISSING, PD.UNSCANNED, PD.UNKNOWN, PD.ERROR):
        assert s in PD.STATE_TEXT
