"""services/organization/project_detail.py — 项目详情**诚实聚合**（一能力一处）。

【为什么有这个模块】
    `cmd_project_show` 原来在 CLI 里现拼各字段，且有三类失真：

      ① **把"查不到"写成 0** —— 每个数据源都 `except: pass` 然后记 0/空
         ⇒ 磁盘坏了、权限不对、格式变了，在界面上和"真的没有"长得一模一样 ✗
      ② **把"有 Plan 没叶"写成没有任务树** —— 只统计 `leaf_rows`（叶），
         一棵已建好但尚未拆出叶的树完全隐形 ✗（实测复现：list_trees 有 1 棵，
         leaf_rows 返回 [] ⇒ 界面显示"树：（还没有）"）
      ③ **把"项目关联 0"写成"系统没有能力"** —— agents/skills/workflows 直接硬编码
         `[]`，既没查系统注册表，也没区分"系统有(未关联本项目)"与"系统根本没有" ✗

    ⇒ 本模块的职责就是**区分这几种状态**，让界面不再用 0 掩盖"不知道"。

【状态契约】（每个字段都带 state，展示层据此措辞）
    "present"     真实存在（附证据：数量/路径/名称）
    "empty"       已查询且确实为空（**有把握**）
    "missing"     目标不存在（如仓库目录不存在 / 不是 git 仓库）
    "unscanned"   存在但尚未扫描/索引（**存在 ≠ 不存在**）
    "unknown"     查询失败或无法判定（**绝不当 0**）
    "error"       查询抛异常（附异常摘要，**不吞**）

【不改任何数据】本模块只读（ADR-0013）。
"""

from __future__ import annotations

import json
import subprocess
from pathlib import Path
from typing import Any

# ---------------------------------------------------------------- 状态常量

PRESENT, EMPTY, MISSING = "present", "empty", "missing"
UNSCANNED, UNKNOWN, ERROR = "unscanned", "unknown", "error"

#: 状态 → 中文措辞（展示层统一用这一套，避免各写各的）
STATE_TEXT = {
    PRESENT: "",
    EMPTY: "（已查，确实为空）",
    MISSING: "（不存在）",
    UNSCANNED: "（存在但尚未扫描）",
    UNKNOWN: "（无法判定）",
    ERROR: "（查询失败）",
}


def _field(state: str, value: Any = None, *, note: str = "",
           evidence: Any = None, error: str = "") -> dict[str, Any]:
    """统一字段形态：state + value + note + evidence（+ error）。"""
    out: dict[str, Any] = {"state": state, "value": value, "note": note,
                           "evidence": evidence}
    if error:
        out["error"] = error
    return out


# ---------------------------------------------------------------- ① 仓库


def repo_status(repo_path: str) -> dict[str, Any]:
    """仓库实况：路径是否存在 / 是否 git / 有多少文件。

    ★ 这条专门防止"把登记路径当成仓库状态"——原来只显示路径字符串，
      空目录和不存在的目录显示完全一样 ✗
    """
    raw = str(repo_path or "").strip()
    if not raw:
        return _field(MISSING, {"path": ""}, note="项目未登记仓库路径")

    p = Path(raw)
    try:
        exists = p.exists()
        is_dir = p.is_dir()
    except OSError as exc:  # 权限/路径异常 → 不许当"不存在"
        return _field(ERROR, {"path": raw}, error=f"{type(exc).__name__}: {exc}")

    if not exists:
        return _field(MISSING, {"path": raw, "exists": False},
                      note="登记的仓库路径**不存在**")
    if not is_dir:
        return _field(MISSING, {"path": raw, "exists": True, "is_dir": False},
                      note="登记的路径不是目录")

    # git 判定（真实调用 git，不猜 .git 目录）
    is_git = False
    branch = ""
    head = ""
    git_err = ""
    try:
        r = subprocess.run(["git", "-C", raw, "rev-parse", "--is-inside-work-tree"],
                           capture_output=True, text=True, timeout=10)
        is_git = r.returncode == 0 and r.stdout.strip() == "true"
        if is_git:
            b = subprocess.run(["git", "-C", raw, "branch", "--show-current"],
                               capture_output=True, text=True, timeout=10)
            branch = b.stdout.strip()
            h = subprocess.run(["git", "-C", raw, "rev-parse", "--short", "HEAD"],
                               capture_output=True, text=True, timeout=10)
            head = h.stdout.strip()
    except (FileNotFoundError, subprocess.TimeoutExpired, OSError) as exc:
        git_err = f"{type(exc).__name__}: {exc}"

    # 文件统计（跳过 .git/node_modules 这类噪音）
    try:
        files = 0
        for q in p.rglob("*"):
            if q.is_file() and ".git" not in q.parts and "node_modules" not in q.parts:
                files += 1
                if files > 20000:      # 上限，避免大仓库卡住只读命令
                    break
    except OSError as exc:
        return _field(ERROR, {"path": raw, "exists": True, "is_git": is_git},
                      error=f"文件扫描失败: {type(exc).__name__}: {exc}")

    ev = {"path": raw, "exists": True, "is_dir": True, "is_git": is_git,
          "branch": branch, "head": head, "files": files, "git_error": git_err}
    if not is_git:
        return _field(MISSING, ev, note="路径存在，但**不是 git 仓库**")
    if files == 0:
        return _field(EMPTY, ev, note="git 仓库存在，但**没有任何文件**（空仓库）")
    return _field(PRESENT, ev)


# ---------------------------------------------------------------- ② 语言


def language_status(repo_path: str) -> dict[str, Any]:
    """语言识别 —— **区分"识别失败"与"确实没有代码"**。

    原来 `detect_language` 对"目录不存在"和"空目录"都返回 "unknown"，
    界面照抄成 `unknown（自动识别）` ⇒ 读者无法知道是没代码还是没跑到 ✗
    """
    raw = str(repo_path or "").strip()
    if not raw:
        return _field(MISSING, {"language": "", "framework": ""}, note="没有仓库路径可识别")
    p = Path(raw)
    if not p.is_dir():
        return _field(UNKNOWN, {"language": "", "framework": ""},
                      note="仓库路径不存在/不可读 ⇒ 无法识别（不等于没有语言）")
    try:
        from ai_factory_os.services.execution.kernel.project_adoption import (
            detect_framework,
            detect_language,
        )

        lang = detect_language(raw)
        fw = detect_framework(raw, lang)
    except Exception as exc:  # noqa: BLE001 — 识别器自身出错要可见
        return _field(ERROR, {"language": "", "framework": ""},
                      error=f"{type(exc).__name__}: {exc}")

    ev = {"language": lang, "framework": fw}
    if lang == "unknown":
        # 目录可读但识别不出 ⇒ 真·没有可识别源码（有把握，因为识别器跑过了）
        return _field(EMPTY, ev, note="目录可读，但没有可识别的源码或清单文件")
    return _field(PRESENT, ev)


# ---------------------------------------------------------------- ③ 需求事实


def facts_status(root: Path, project_id: str) -> dict[str, Any]:
    """需求事实 —— 只在**项目域**找，并明确"没有该域"与"域内为空"的区别。

    原实现只读 `projects/<P>/knowledge/facts.json` 一个文件，
    读不到就记 0 ⇒ 无法区分"文件缺失（可能需求在别处）"和"确实 0 条" ✗
    """
    base = Path(root) / "projects" / str(project_id)
    cands = [base / "knowledge" / "facts.json",
             base / "product_truth" / "facts.json"]
    found_any = False
    total = 0
    files: list[str] = []
    errors: list[str] = []
    for f in cands:
        if not f.is_file():
            continue
        found_any = True
        try:
            d = json.loads(f.read_text(encoding="utf-8"))
            rows = d.get("facts") if isinstance(d, dict) else d
            total += len(rows or [])
            files.append(str(f.relative_to(Path(root))))
        except (OSError, json.JSONDecodeError) as exc:
            errors.append(f"{f.name}: {type(exc).__name__}")
    ev = {"files": files, "count": total, "errors": errors}
    if errors:
        return _field(ERROR, ev, error="; ".join(errors))
    if not found_any:
        return _field(MISSING, ev, note="该项目**还没有知识库文件**（需求可能未采集）")
    if total == 0:
        return _field(EMPTY, ev, note="知识库文件存在，但 0 条事实")
    return _field(PRESENT, ev)


# ---------------------------------------------------------------- ④ 任务树


def trees_status(root: Path, project_id: str) -> dict[str, Any]:
    """任务树 —— **区分"没有 Plan"与"有 Plan 但没叶"**。

    原实现只用 `leaf_rows`（叶），一棵已建好但尚未拆叶的树完全隐形，
    界面显示"（还没有）" ⇒ 用户以为从没建过树 ✗（实测复现过）
    """
    try:
        from ai_factory_os.services.work import decomposition as D
        from ai_factory_os.services.work import progress as PG
    except Exception as exc:  # noqa: BLE001
        return _field(ERROR, {"plans": []}, error=f"{type(exc).__name__}: {exc}")

    try:
        metas = D.list_trees(root) or []
    except Exception as exc:  # noqa: BLE001 — 树索引读不出来必须可见
        return _field(ERROR, {"plans": []}, error=f"list_trees 失败: {type(exc).__name__}: {exc}")

    mine = [m for m in metas if str(m.get("project_id") or "") == str(project_id)]
    if not mine:
        return _field(MISSING, {"plans": [], "plans_total": len(metas)},
                      note="该项目**还没有任务树**")

    try:
        rows = PG.leaf_rows(root) or []
    except Exception as exc:  # noqa: BLE001
        return _field(ERROR, {"plans": [str(m.get("plan_id")) for m in mine]},
                      error=f"leaf_rows 失败: {type(exc).__name__}: {exc}")

    plans: list[dict[str, Any]] = []
    for m in mine:
        pid = str(m.get("plan_id") or "")
        leaves = [r for r in rows if str(r.get("plan_id") or "") == pid]
        done = sum(1 for r in leaves
                   if str(r.get("status") or "").lower() in ("done", "completed"))
        nodes_total = 0
        try:
            tree = D.load_tree(root, pid, str(project_id)) or {}
            nodes_total = len(tree.get("nodes") or [])
        except Exception:  # noqa: BLE001 — 节点数取不到不影响计划本身可见
            nodes_total = 0
        plans.append({
            "plan_id": pid, "status": str(m.get("status") or ""),
            "nodes": nodes_total, "leaves": len(leaves), "done": done,
            "percent": round(100.0 * done / len(leaves), 1) if leaves else 0.0,
        })
    plans.sort(key=lambda x: x["plan_id"])

    ev = {"plans": plans, "plans_total": len(metas)}
    if all(p["leaves"] == 0 for p in plans):
        # ★ 关键区分：树在，只是还没拆出叶
        return _field(UNSCANNED, ev,
                      note=f"有 {len(plans)} 棵树，但**尚未拆出可执行叶**"
                           f"（`factory tasktree expand` 可细拆）")
    return _field(PRESENT, ev)


# ---------------------------------------------------------------- ⑤ 文档/PRD


def docs_status(root: Path, project_id: str, repo_path: str) -> dict[str, Any]:
    """PRD / 分析产物 / 仓库文档 —— **区分"已登记"与"仓库里有但未索引"**。

    原实现三件事各自独立 `except: pass`，且仓库文档只扫 `*.md`（不认 .rst/.adoc），
    读不到就记 0 ⇒ 用户以为仓库里没有文档 ✗
    """
    base = Path(root) / "projects" / str(project_id)

    # PRD（项目域内登记）
    prds: list[dict[str, str]] = []
    prd_state = MISSING
    prd_err = ""
    for f in (base / "product_truth" / "prds.json", base / "prd" / "prds.json"):
        if not f.is_file():
            continue
        try:
            d = json.loads(f.read_text(encoding="utf-8"))
            rows = d.get("prds") if isinstance(d, dict) and "prds" in d else d
            if isinstance(rows, dict):
                prds = [{"id": str(k), "status": str((v or {}).get("status") or "")}
                        for k, v in rows.items()]
            elif isinstance(rows, list):
                prds = [{"id": str((x or {}).get("id") or ""),
                         "status": str((x or {}).get("status") or "")} for x in rows]
            prd_state = PRESENT if prds else EMPTY
        except (OSError, json.JSONDecodeError) as exc:
            prd_state, prd_err = ERROR, f"{type(exc).__name__}: {exc}"
        break

    # 分析产物（项目域内登记）
    arts: list[dict[str, str]] = []
    art_state = MISSING
    art_err = ""
    af = base / "artifacts.json"
    if af.is_file():
        try:
            d = json.loads(af.read_text(encoding="utf-8"))
            rows = d.get("artifacts") or {}
            if isinstance(rows, dict):
                arts = [{"id": str(k), "type": str((v or {}).get("type") or "")}
                        for k, v in rows.items()]
                art_state = PRESENT if arts else EMPTY
        except (OSError, json.JSONDecodeError) as exc:
            art_state, art_err = ERROR, f"{type(exc).__name__}: {exc}"

    # 仓库文档（**真实扫描**，扩展名放宽；存在 ≠ 已索引）
    repo_docs: list[str] = []
    doc_state = UNKNOWN
    doc_err = ""
    rp = Path(repo_path) if repo_path else None
    if rp is not None and rp.is_dir():
        try:
            exts = (".md", ".markdown", ".rst", ".adoc", ".txt")
            skip = {".git", "node_modules", "dist", "build", ".venv", "venv", "__pycache__"}
            ents = sorted(
                str(q.relative_to(rp)) for q in rp.rglob("*")
                if q.is_file() and q.suffix.lower() in exts and not (set(q.parts) & skip)
            )
            repo_docs = ents
            doc_state = PRESENT if ents else EMPTY
        except OSError as exc:
            doc_state, doc_err = ERROR, f"{type(exc).__name__}: {exc}"
    elif repo_path:
        doc_state, doc_err = MISSING, "仓库路径不存在，无法扫描文档"

    return {
        "prds": _field(prd_state, prds, error=prd_err),
        "artifacts": _field(art_state, arts, error=art_err),
        "repo_docs": _field(doc_state, repo_docs, error=doc_err,
                            note="" if doc_state != PRESENT else
                                 "仓库内文件（**扫描所得**，未必已进入项目索引）"),
    }


# ---------------------------------------------------------------- ⑥ 能力


def capabilities_status(root: Path, project_id: str) -> dict[str, Any]:
    """系统已注册 vs 项目已关联 —— **绝不能把"未关联"说成"没有能力"**。

    Agent 模型没有 project 字段（系统级员工池）⇒ 本函数返回两个数：
      system_*  = 系统注册了多少（真实查询）
      linked_*  = 与该项目关联多少（当前契约下 agents 无项目字段 ⇒ 明确标 n/a）
    """
    out: dict[str, Any] = {}

    # --- agents
    try:
        from ai_factory_os.services.organization.capabilities import CapabilityRegistry

        agents = CapabilityRegistry(root / "org").list_agents() or []
        out["agents"] = _field(PRESENT if agents else EMPTY,
                               {"system": len(agents),
                                "names": [getattr(a, "id", "") for a in agents][:10],
                                "linked": None,
                                "linked_note": "Agent 是系统级员工池，暂无项目字段"},
                              )
    except Exception as exc:  # noqa: BLE001 — 读失败必须可见，不是 0
        out["agents"] = _field(ERROR, {"system": None, "linked": None},
                               error=f"{type(exc).__name__}: {exc}")

    # --- skills
    try:
        from ai_factory_os.services.organization.capabilities import CapabilityRegistry

        skills = CapabilityRegistry(root / "org").list_skills() or []
        out["skills"] = _field(PRESENT if skills else EMPTY,
                               {"system": len(skills),
                                "names": [getattr(s, "id", "") for s in skills][:10],
                                "linked": None,
                                "linked_note": "Skill 是系统级，暂无项目字段"})
    except Exception as exc:  # noqa: BLE001
        out["skills"] = _field(ERROR, {"system": None, "linked": None},
                               error=f"{type(exc).__name__}: {exc}")

    # --- workflows（这个**有** project_id，能真查关联）
    try:
        from ai_factory_os.services.organization.workflow import WorkflowSection
        from ai_factory_os.services.organization.workflow import Workflow

        _sec = WorkflowSection(root / "org")
        wf_all = list(_sec.list_all() or [])
        linked = [w for w in wf_all
                  if str(getattr(w, "project_id", "") or "") == str(project_id)]
        out["workflows"] = _field(
            PRESENT if wf_all else EMPTY,
            {"system": len(wf_all), "linked": len(linked),
             "names": [str(getattr(w, "id", "")) for w in wf_all][:10]})
    except Exception as exc:  # noqa: BLE001
        out["workflows"] = _field(ERROR, {"system": None, "linked": None},
                                  error=f"{type(exc).__name__}: {exc}")
    return out


# ---------------------------------------------------------------- 汇总


def build(root: Path | str, project_id: str, *, repo_path: str = "",
          description: str = "") -> dict[str, Any]:
    """一次算出项目详情（只读）。所有子项都带 state，**不用 0 掩盖未知**。"""
    r = Path(root)
    repo = repo_status(repo_path)
    lang = language_status(repo_path)
    return {
        "project_id": str(project_id),
        "description": _field(PRESENT if str(description or "").strip() else MISSING,
                              str(description or ""),
                              note="项目记录里没有说明，也未从会话中取到"),
        "repository": repo,
        "language": lang,
        "facts": facts_status(r, project_id),
        "trees": trees_status(r, project_id),
        "docs": docs_status(r, project_id, repo_path),
        "capabilities": capabilities_status(r, project_id),
    }
