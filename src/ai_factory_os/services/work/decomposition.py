"""services.work.decomposition — 任务拆解（产品环 ④→⑤ 的衔接层）。

★ 2026-09-15 新增。服务域 `work` · 域 `decomposition`（对齐 docs/design/domain-alignment.md:69）。

【为什么是"衔接"而不是"再拆一次"】
 环④ 架构设计产出的 Design Artifact 里，`task_breakdown` 已经是**模块级的任务种子**
 （LLM 在架构阶段拆过一层）。若在本环再跑一次 LLM 分解，同一需求会被拆两遍
 ⇒ 必然出现"架构说 11 个模块、任务树说 8 个"的不一致。
 所以本域做的是【把种子物化成多级树 + 补齐执行字段 + 加边界纪律】，不重跑 LLM。

【对齐 Founder 设计（原文出处）】
 · 每任务 = 做什么 / 改哪些文件 / 验收断言 / 依赖 / 归属
   （docs/sprint10/S10-088-hermes-next-sprint-prompt.md:41）
 · 节点模型 = Project → Domain → Leaf 多级 + change_type + expected_files + depends_on
   （task_decomposition 的 canonical 定义）
 · 「任务拆解自动生成」（docs/sprint7/sprint7-backlog.md:47）
 · 产出**候选** → **人工确认** → 才进执行（docs/archive/legacy-docs/lifecycle-model.md:88）
 · 「属于项目的文件必须在项目目录下」（Founder 铁律）

【★ 与历史 4 套的关系（docs/audits/2026-09-08-full-body-ct.md "家族 A"）】
  本模块是 canonical 的**新地基实现**，边界收紧为一句:
    · 它是【计划层组织结构】；执行语义由 production_run + node_runtime 承担（不越界）
    · 借 decomposer 的**边界纪律**（depth / leaves / cycle），但不搬它的旧存储
    · 不新造第 5 套存储 —— 沿用 canonical 的 `task_trees/{plan_id}.json`
      （且遵守项目文件在项目目录的铁律）

【存储】projects/<project_id>/tasks/{plan_id}.json 优先（项目内）
        回落 <root>/task_trees/{plan_id}.json（进度视图 progress_view 读这里）
"""

from __future__ import annotations

import json
import os
import re
import threading
import uuid
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

__all__ = [
    "CLAIMABLE",
    "DECOMPOSE_LIMITS",
    "claim_leaf",
    "confirm_tree",
    "decompose_from_design",
    "file_conflicts",
    "list_trees",
    "load_tree",
    "parallel_groups",
    "release_leaf",
    "topological_order",
    "tree_leaves",
    "tree_summary",
]

_lock = threading.RLock()

#: 节点 kind 白名单（同 canonical）
NODE_KINDS = ("project", "domain", "module", "capability", "task")
#: 叶任务变更类型
CHANGE_TYPES = ("NEW_FILE", "MODIFY")

#: ★ 边界纪律（借老区 decomposer 的智慧: depth≤5 / tasks≤64 / 环检测）
DECOMPOSE_LIMITS = {
    "max_depth": 5,        # 树深上限
    "max_leaves": 200,     # 叶子数上限（★ 2026-09-19 由 64 提高: 实测 13 模块
                        #   × 6-8 子任务 = 80+ 就撞顶了 —— 64 是"未拆解时代的
                        #   默认值"; 提高后既有保护又有空间, 仍不算无界）
    "max_title": 200,
}


#: CAS 认领的进程内互斥（保证"读-判-写"三步原子）。
#: ⚠ 跨进程不在当前形态内 —— 与 services/work/store.py 的约定一致（单 CLI 进程）。
_CLAIM_LOCK = threading.Lock()


def _now_iso() -> str:
    return datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%S.%fZ")


def _tree_file(root: Path | str, plan_id: str, project_id: str = "") -> Path:
    """树文件: 优先项目目录（Founder 铁律）→ 回落全局 task_trees/。"""
    base = Path(root)
    if project_id:
        d = base / "projects" / project_id / "tasks"
        if d.parent.is_dir():          # 项目存在 ⇒ 放项目内
            return d / f"{plan_id}.json"
    return base / "task_trees" / f"{plan_id}.json"


def _read(root: Path | str, plan_id: str, project_id: str = "") -> dict[str, Any] | None:
    """读树: 指定项目 → 项目内; 否则【全局搜】（task_trees/ + projects/*/tasks/）。

    全局搜索是必要的 —— 调用方（如 `tasktree show PLAN-x`）通常只有 plan_id,
    而树可以落在两处**合法**位置: 有项目的落 `projects/<P>/tasks/`（Founder 铁律）,
    无项目的落 `task_trees/`（实测真数据: 6 棵树其中 4 棵 project_id 为空 ⇒ 该回落是合法场景）。

    ★ R27（同一数据的读写路径必须一致）: **同一个 plan 只应存在一处**。
      多处同时存在 ⇒ 响亮报错（`TreeDuplicatedError`），**绝不静默取一份** ——
      否则就会出现"回写写 A 处、驱动读 B 处 ⇒ 回写看不见 ⇒ 无限重建执行"
      （实测: run --plan 空转 50 轮）。报错信息里给出全部路径与修法。
    """
    base = Path(root)
    # ★ 2026-09-21 修（误报）: 候选里同一文件会被列两次（显式路径 + `projects/*/tasks/` 通配）
    #   ⇒ 加载器报"存在副本（权威在……同一路径）"这种自己指自己的假告警。去重即可。
    cands: list[Path] = []
    if project_id:
        cands.append(base / "projects" / project_id / "tasks" / f"{plan_id}.json")
    cands.append(base / "task_trees" / f"{plan_id}.json")
    pj = base / "projects"
    if pj.is_dir():
        cands += [d / "tasks" / f"{plan_id}.json" for d in pj.iterdir() if d.is_dir()]

    found: list[tuple[Path, dict[str, Any]]] = []
    seen: set[str] = set()
    for p in dict.fromkeys(cands):
        if not p.is_file() or str(p) in seen:
            continue
        seen.add(str(p))
        try:
            d = json.loads(p.read_text(encoding="utf-8"))
        except Exception:  # noqa: BLE001 — 损坏 → 跳过（继续找下一个）
            continue
        if isinstance(d, dict) and d.get("plan_id") == plan_id:
            found.append((p, d))

    if len(found) > 1:
        where = "\n".join(f"  · {p}" for p, _ in found)
        raise TreeDuplicatedError(
            f"同一个 plan 存在多处树文件（plan_id={plan_id}）—— 违反 R27"
            f"（同一数据的读写路径必须一致）:\n{where}\n"
            f"修法: 只保留**权威位置**那一份（有项目的在 projects/<P>/tasks/;"
            f" 无项目的在 task_trees/），删除其余副本后重试。"
        )
    return found[0][1] if found else None


def _save(root: Path | str, plan_id: str, tree: dict[str, Any], project_id: str = "") -> Path:
    """写树 —— ★ 路径只认【树自己的 project_id】（调用方漏传也不许写到回落位置）。

    实测踩到（第二轮全链路实跑）: 执行回写时 project_id 传空 ⇒ 同一棵树被写到 `task_trees/`
    （无项目的回落位置）, 与 `projects/<P>/tasks/` 那份并存 ⇒ 读树的 R27 守卫直接拒绝
    ⇒ 监控/完成证据全崩（而且被上层的"失败安全" except 静默吞成"0 个任务"）。
    ⇒ 根治: 位置由 **tree["project_id"]** 决定（数据自己说了算, 不依赖调用方传参）;
      写完顺手检查回落位置有没有【历史 bug 留下的同名副本】, 有就**显式告警**（不静默, 也不替人删）。
    """
    pid = str(project_id or tree.get("project_id") or "")
    p = _tree_file(root, plan_id, pid)
    with _lock:
        p.parent.mkdir(parents=True, exist_ok=True)
        tmp = p.with_suffix(".tmp")
        tmp.write_text(json.dumps(tree, ensure_ascii=False, indent=2), encoding="utf-8")
        os.replace(tmp, p)
    # ★ 副本告警: 有 pid 的树不该出现在回落位置
    if pid:
        stale = Path(root) / "task_trees" / f"{plan_id}.json"
        # 注: 只有【真的落在别处】才算副本 —— 项目目录不存在时树会落到回落位置,
        #     那时 stale 与 p 是同一个文件, 报自己指自己的告警会误导（实测踩到）。
        if stale.is_file() and stale != p:
            import sys as _sys
            print(f"⚠ 同一棵树存在副本: {stale}（权威在 {p}）—— 违反 R27, 请删掉副本后重试读树",
                  file=_sys.stderr)
    return p


# ------------------------------------------------------------------ 角色/文件 推导

#: ★ 2026-09-21（Founder 看树时指出"能力标得偏"）: 界面词的判据。
#:   叶标题里**没有**这些词 ⇒ 它是后端/数据/脚本类, 不该标 ui-designer。
#:   真树实测: 52/83 叶标了 ui-designer, 连 "实现消课记录接口 GET /admin/consumption" 这种
#:   纯后端接口也标 ⇒ 派活会去找 UI 设计师（人找错 = 白等一轮）。
_UI_WORDS: tuple[str, ...] = (
    "页面", "界面", "UI", "视图", "表单", "弹窗", "日历展示", "前端", "小程序端", "组件",
)


def prune_caps(title: str, caps: list[str]) -> list[str]:
    """按标题把明显标错的能力去掉（判据可解释; 只去不增 —— 不猜该加什么）。"""
    t = str(title or "")
    if any(w in t for w in _UI_WORDS):
        return list(caps)
    return [c for c in caps if str(c) != "ui-designer"]


#: 模块名 → 承担角色（诚实规则, 不是猜测: 按【词边界】判定, 防 "ui" 命中 "rout/e" 之类子串）
_ROLE_RULES: list[tuple[re.Pattern[str], str]] = [
    (re.compile(r"\b(test|tests|testing|spec|verify|verification|check)\b"), "tester"),
    (re.compile(r"\b(ui|ux|render|rendering|view|views|template|style|frontend|wireframe)\b"), "ui_designer"),
    (re.compile(r"\b(doc|docs|readme|guide)\b"), "technical_writer"),
    (re.compile(r"\b(infra|deploy|docker|ci|build|scaffold|module)\b"), "devops"),
]
_DEFAULT_ROLE = "unassigned"   # ★ 不猜: 种子里没给就诚实留空


def _role_hint(module: str, text: str) -> str:
    """角色**提示**（不是事实）—— 关键字推导不可靠（"render" 可能是 CLI 渲染而非 UI），
    所以只作 hint 供执行层参考；`required_role` 一律诚实留 `unassigned` 除非种子显式给。
    """
    hay = re.sub(r"[-_/]", " ", f"{module}").lower()      # 只看模块名, 不看描述（描述噪声大）
    for pat, role in _ROLE_RULES:
        if pat.search(hay):
            return role
    return ""


#: 文件扩展名白名单 —— ★ 按长度倒序拼进正则（防 .js 抢先匹配 .json）
_FILE_EXTS = ("json", "yaml", "yml", "toml", "tsx", "sql", "jsx", "go", "py", "ts", "js", "rs", "java", "kt", "md")
_FILE_RE = re.compile(r"[\w./-]+\.(?:" + "|".join(sorted(_FILE_EXTS, key=len, reverse=True)) + r")\b", re.IGNORECASE)


def _files_for(module: str, text: str, stack: str = "") -> list[str]:
    """推 expected_files: 从模块名与描述里抽路径样式的 token（诚实: 抽不到就留空）。"""
    found: list[str] = []
    for m in _FILE_RE.finditer(f"{module} {text}"):
        tok = m.group(0).lstrip(".") if m.group(0).startswith("./") else m.group(0)
        if tok not in found:
            found.append(tok)
    for m in re.finditer(r"\b(?:cmd|internal|src|app|lib|pkg|services?)/[\w./-]+", text):
        tok = m.group(0).rstrip(".,;")
        if tok not in found:
            found.append(tok)
    return found[:8]


# ------------------------------------------------------------------ 核心: 种子 → 多级树


class TreeDuplicatedError(Exception):
    """同一个 plan 存在**多处**树文件（违反 R27: 同一数据的读写路径必须一致）。

    为什么响亮报错而不是"取一份": 实测过后果 —— 回写写 A 处、驱动读 B 处 ⇒
    回写"看不见" ⇒ 每轮 tick 又建新执行 ⇒ **空转 50 轮 / 52 个执行**。
    静默取一份只会把这种 bug 藏起来。
    """


class DecomposeLimitError(Exception):
    """超出拆解边界（depth/leaves）—— 响亮报错, 不静默硬拆。"""


_PUNCT = " \t\n，。、；：（）()【】[]《》<>·-—_/\\\"'“”‘’!？?！"


def _norm(s: object) -> str:
    """归一化: 去空白与标点（用于"出处是否真的在需求里"的核对）。"""
    return "".join(ch for ch in str(s or "") if ch not in _PUNCT).lower()


def _segments(s: str, *, least: int = 8) -> list[str]:
    """把一句出处切成若干片段（按标点/顿号）, 取长度 ≥ least 的 —— 用于宽松匹配。"""
    out, cur = [], ""
    for ch in str(s or ""):
        if ch in _PUNCT:
            if len(cur) >= least:
                out.append(cur)
            cur = ""
        else:
            cur += ch
    if len(cur) >= least:
        out.append(cur)
    return out


def prd_text(root: Path | str, design_metadata: dict[str, Any]) -> str:
    """取 PRD/需求原文（归一化后）, 供核对"出处"是不是**编的**。

    实测病（2026-09-21）: 只要求填 traces_to ⇒ 模型**把出处也编出来**（例: "登录 API" 的出处写成
      "微信小程序登录与角色区分" —— 需求里根本没这句）⇒ 光有字段 = 装饰 ⇒ 必须能对回原文。
    取法: 设计血缘 lineage[0] = 产品/PRD 制品（A-17…）⇒ 取它的载荷文本。
    """
    # ★ 2026-09-21 修正（我第一版取错了"原文"）: 该比对的是**需求原话（会话里用户说的那句）**,
    #   不是产品/PRD 制品 —— 制品本身已被上游"补全"过（实测它自己就写了"登录"✗）, 拿它当标尺
    #   只会把编的东西放行、把真需求误杀（实测: 真的"提交预约"被误判, 编的"微信登录"被放行 ✗）。
    try:
        proj = str(design_metadata.get("project_id") or "")
        conv = Path(root) / "projects" / proj / "conversations"
        if not conv.is_dir():
            # 兼容: 目录名可能是项目 id 的短名（历史数据）
            cand = [d for d in (Path(root) / "projects").glob("*/conversations") if d.is_dir()]
            conv = cand[0] if len(cand) == 1 else conv
        texts: list[str] = []
        if conv.is_dir():
            for f in sorted(conv.glob("*.json")):
                try:
                    d = json.loads(f.read_text(encoding="utf-8"))
                except Exception:  # noqa: BLE001
                    continue
                for m in (d.get("messages") or []):
                    if str(m.get("role")) in ("human", "user"):
                        texts.append(str(m.get("content") or ""))
        if texts:
            return _norm(" ".join(texts))
        # 退路: 会话取不到 ⇒ 用设计血缘里的**产品制品**（虽不理想, 聊胜于无）
        lineage = [str(x) for x in (design_metadata.get("lineage") or []) if str(x)]
        if lineage:
            from ai_factory_os.services.organization.projects import ProjectStore

            for a in ProjectStore(Path(root) / "org").list_artifacts() or []:
                if str(getattr(a, "id", "")) == lineage[0]:
                    blob = json.dumps(getattr(a, "payload", None) or getattr(a, "metadata", None) or {},
                                      ensure_ascii=False)
                    return _norm(blob)
    except Exception:  # noqa: BLE001 — 取不到 ⇒ 视为"没有可核对的原文"（traced_ok 会放行, 不误杀）
        pass
    return ""


def traced_ok(traces: str, prd: str, design_text: str = "") -> bool:
    """出处是否**可核对**: 归一化后整体出现在 PRD 里, 或它的某个 ≥8 字片段出现在 PRD 里。

    prd 为空 ⇒ 无法核对 ⇒ 视为 True（不因为"取不到原文"误杀; 但调用方会记一条提示）。

    ★ 2026-11-21 修（B1 收尾 · 实测 8 种子被误杀 7 个）:
      架构模型实际写的 `traces_to` 大量是**架构自身章节引用**
      （如 `api_design endpoints[0]` / `wireframe actions(delete)` /
        `component_definition[0]` / `technical_stack`），
      而本函数原来只拿它去 **PRD 原文**里找 ⇒ 全部对不上 ⇒ 7/8 任务被判"编的"
      踢出树（实测：8 个种子 → 树里只剩 1 个叶，`excluded_no_trace=7`）。
      ⇒ 现在多认一类合法出处：**能在 design 元数据里找到对应章节/条目**。
        判据不放松成"随便写都行"—— 仍然要求可定位：
          ① PRD 命中（原语义，不变）
          ② traces_to 的某个 ≥8 字段落 出现在 design_text 里
          ③ traces_to 里点名的节名是 design 真实存在的键
             （如 `api_design`、`wireframe`、`component_definition`）
      两者都没有 ⇒ 仍判 False（架构真编的照样挡在外面）。
    """
    tn = _norm(traces)
    if not tn:
        return False
    if not prd:
        return True
    # ★ 2026-11-21 修（原缺陷）: 两侧都必须归一化 —— 原来拿**归一化的 tn**
    #   去比**带标点的原文 prd** ⇒ 只要出处里有顿号/冒号就永远匹配不上（实测暴露）。
    _pn = _norm(prd)
    if tn in _pn:
        return True
    if any(_norm(seg) in _pn for seg in _segments(str(traces))):
        return True
    # ── ② 架构自身章节引用（合法溯源，见 docstring）──
    # ★ 判据必须**可定位到真实键**，不能"只要撞上某个英文词就放行"
    #   （实测反例：`完全不存在的章节 xyz-unknown-section` 曾因撞词被误判为可溯源）
    dn = _norm(design_text)
    if not dn:
        return False
    if any(_norm(seg) in dn for seg in _segments(str(traces))):
        return True
    import re as _re

    # 把 traces_to 里点名的标识逐个查：必须在 design 里**作为章节键或条目键**出现
    keys = _design_keys(design_text)
    for word in _re.findall(r"[A-Za-z_][A-Za-z0-9_]{2,}", str(traces or "")):
        if word in keys:
            return True
    return False


def _design_keys(design_text: str) -> set[str]:
    """design 元数据里**真实存在**的顶层/次层键名集合（用于出处核对）。

    只取 JSON 的 key，不取 value 里的散词 —— 这样 `api_design` / `wireframe` /
    `component_definition` 这类真章节能命中，而编造的串名对不上。
    """
    try:
        data = json.loads(design_text) if design_text else {}
    except (TypeError, ValueError):
        return set()
    out: set[str] = set()

    def _walk(node: object, depth: int = 0) -> None:
        if depth > 2:
            return
        if isinstance(node, dict):
            for k, v in node.items():
                out.add(str(k))
                _walk(v, depth + 1)
        elif isinstance(node, list):
            for v in node[:20]:
                _walk(v, depth + 1)

    _walk(data)
    return out


def decompose_from_design(
    root: Path | str,
    *,
    project_id: str,
    design_metadata: dict[str, Any],
    plan_id: str = "",
    prd_ref: str = "",
    created_by: str = "decomposition",
    # ★ 2026-09-19 增（承接传进拆解 —— Founder 定的设计）:
    #   定位（①）的产物传到这里, 影响拆解的**粒度与可见性**:
    #     · intent=问答 ⇒ 拒绝生成任务树（问答不该进流水线 —— 响亮报错, 不静默产出）
    #     · intent=一次性 ⇒ 只出单层（不拆细: 一次性的事不值得多级）
    #     · 新项目/改现有 ⇒ 正常拆
    #   并把 intent/suggested_role 记进树元数据（可追溯"这棵树为什么这么拆"）
    intent: str = "",
    suggested_role: str = "",
) -> dict[str, Any]:
    """Design Artifact（含 task_breakdown 种子）→ 多级任务树（候选态）。

    种子形态（架构阶段产出）: [{"module": str, "task": str, "api_contract"?: str}, ...]

    产出结构（对齐 canonical, 并让 progress_view 可读）:
      {plan_id, project_id, status: "candidate", created_at, created_by, prd_ref,
       nodes: [{id, kind, title, parent_id, prd_ref, change_type, expected_files,
                depends_on, scope, required_role, acceptance}], limits: {...}}
    """
    if intent == "问答":
        raise ValueError(
            "定位判定为【问答】⇒ 不该生成任务树（问答直接回答即可）。\n"
            "  若要强行拆解, 请先纠正定位: factory conversation locate <conv> \"…\" --type 新项目"
        )
    seeds = design_metadata.get("task_breakdown") or []
    if not isinstance(seeds, list) or not seeds:
        raise ValueError("design 没有 task_breakdown 种子 —— 先跑 arch design（任务拆解需要架构产出作输入）")

    plan_id = plan_id or f"PLAN-{uuid.uuid4().hex[:10]}"
    tree_id = plan_id
    stack = str(design_metadata.get("technical_stack") or "")
    sysarch = design_metadata.get("system_architecture")
    stack_note = (json.dumps(sysarch, ensure_ascii=False)[:300] if sysarch else stack[:300])

    nodes: list[dict[str, Any]] = []

    def _node(kind: str, title: str, parent: str = "", **kw: Any) -> dict[str, Any]:
        return {
            "id": f"{tree_id}-{kind[:1]}-{uuid.uuid4().hex[:8]}",
            "kind": kind,
            "title": str(title)[: DECOMPOSE_LIMITS["max_title"]],
            "parent_id": parent,
            "prd_ref": prd_ref,
            "change_type": kw.get("change_type", "") if kw.get("change_type") in CHANGE_TYPES else "",
            "expected_files": list(kw.get("expected_files") or []),
            "depends_on": list(kw.get("depends_on") or []),
            "scope": str(kw.get("scope") or "")[:500],
            # ★ 2026-09-21（Founder 要的"出处"那一栏）: 该任务对应需求/PRD 里的哪一句。
            #   空 = **填不出出处** ⇒ 架构自己加的（消费方: 拆解门挡在树外 + confirm 前单列给人看）。
            "traces_to": str(kw.get("traces_to") or "")[:300],
            "required_role": kw.get("required_role") or _DEFAULT_ROLE,
            # ★ 2026-09-19 加（M3 调度前置）: 该叶【需要什么能力】——
            #   由架构阶段给（与 depends_on 同理: 依赖/能力都是架构设计的产物）。
            #   消费方: bootstrap/scheduler_wiring.OrgResource（按能力命中选人）→ core/scheduler.evaluate
            "required_capabilities": [str(c) for c in (kw.get("required_capabilities") or []) if str(c).strip()],
            "role_hint": str(kw.get("role_hint") or ""),      # ★ 提示（非事实）
            "acceptance": str(kw.get("acceptance") or "")[:300],
        }

    # 根: 计划（Project 层）
    root_node = _node("project", f"计划 {plan_id}", scope=stack_note)
    nodes.append(root_node)

    # 中间层: 按种子出现顺序归组
    # ★ 2026-09-19 修（M3 并行调度 · Founder 裁决方案 A）:
    #   依赖由【架构阶段给】—— 种子里带 depends_on（模块名数组）。
    #   之前的两种写法都错（实测暴露）:
    #     · 链式依赖 prev_leaf  ⇒ 并行度 1（全串行）
    #     · "落地型→其余"启发式 ⇒ 并行度 11（全并行）
    #   现在: 种子给什么就是什么; **没给就不连边**（不猜 —— 不猜是纪律, 不是懒惰）。
    #   跨域先决的落点: 叶依赖【自己的 domain 节点】= 层级归属; 域间由种子 depends_on 表达。
    #
    # ★★ 2026-09-19 增（Founder 指出"任务→子任务→子子任务"的递归分解丢失了）:
    #   本函数现在支持**种子嵌套** —— 种子的 `children` 会被递归物化:
    #     有 children ⇒ kind=domain（容器）; 无 children ⇒ kind=task（叶子, 可执行）。
    #   ⇒ 树深由【需求复杂度】决定, 不再固定 3 层。
    #   依据: 老区曾实现过（ee84bc18 "递归分解（不限层数）", Founder 要求"层数不限,
    #     只在确有必要时继续往下拆 —— 不要把每层都硬拆平"），绞杀老区时随 104,618 行一起丢失。
    #   ★ 向后兼容: 种子无 children 时行为与旧版**完全一致**（每 seed = 1 domain + 1 leaf）。
    seed_order: dict[str, str] = {}          # 模块名 → domain 节点 id
    for idx, seed in enumerate(seeds, 1):
        if isinstance(seed, dict):
            mod = str(seed.get("module") or f"module-{idx}").strip()
            seed_order[mod] = ""                 # 先占位, 下面填 id

    def _seed_node(seed: dict[str, Any], parent_id: str, idx: int,
                   *, depth: int = 0) -> None:
        """物化一个种子（含其 children 递归）。有 children ⇒ domain; 无 ⇒ task。"""
        module = str(seed.get("module") or seed.get("task") or f"module-{idx}").strip()
        desc = str(seed.get("task") or "").strip()
        contract = str(seed.get("api_contract") or "").strip()
        children = seed.get("children")
        has_kids = isinstance(children, list) and bool(children)

        if has_kids:
            # 容器层（模块/阶段）—— 不再产叶, 叶在 children 里
            dom = _node("domain", f"模块 {idx}: {module}", parent=parent_id,
                        scope=(desc or contract)[:300])
            seed_deps = [str(d).strip() for d in (seed.get("depends_on") or []) if str(d).strip()]
            dom["depends_on"] = [i for i in (seed_order.get(d, "") for d in seed_deps) if i]
            nodes.append(dom)
            seed_order[module] = dom["id"]
            for j, kid in enumerate(children or [], 1):
                if isinstance(kid, dict) and depth + 1 <= DECOMPOSE_LIMITS["max_depth"]:
                    _seed_node(kid, dom["id"], j, depth=depth + 1)
            return

        # 叶子任务（可执行）—— 与旧版行为一致
        deps = [parent_id]
        seed_deps = [str(d).strip() for d in (seed.get("depends_on") or []) if str(d).strip()]
        deps += [i for i in (seed_order.get(d, "") for d in seed_deps) if i]
        leaf = _node(
            "task", desc or module, parent=parent_id,
            change_type=str(seed.get("change_type") or "NEW_FILE"),
            expected_files=_files_for(module, f"{desc} {contract}", stack),
            depends_on=deps,
            scope=contract[:300],
            required_role=_DEFAULT_ROLE,
            role_hint=_role_hint(module, desc),
            required_capabilities=prune_caps(
                desc or module,
                [str(c).strip() for c in (seed.get("required_capabilities") or []) if str(c).strip()],
            ),
            traces_to=str(seed.get("traces_to") or ""),
            acceptance=str(seed.get("acceptance") or contract or f"{module} 实现完成且可验证"),
        )
        nodes.append(leaf)

    # ★ 2026-09-21 修（Founder 纠正: "任务拆解就不够细啊"）: 按【模块】归组 ——
    #   一个模块 = 一个 domain; 该模块的 N 个原子任务 = N 个叶。
    #   原实现是"每 seed = 1 domain + 1 leaf"（自述的向后兼容）⇒ 一个任务里塞 3~7 件事时
    #   就变成 1 个粗叶（实测: 13 模块 → 13 粗叶; 那个"7 合 1"的叶 900 秒超时跑不完）。
    #   现在: 同一 module 出现多次 ⇒ 归到一个 domain 下, 每个 seed 一个叶;
    #        叶的 acceptance 取【种子自带的】(架构契约已必填); 没有 ⇒ **不编, 留空**让判据抓。
    # ★ 2026-09-21 拆解门（Founder: "缺的是任务出处这一栏"）:
    #   架构给的每条任务若**填不出出处**（traces_to 空）⇒ 那是架构自己加的 ⇒ **不进树**,
    #   单独记在 tree["excluded_no_trace"] 里, 由 `tasktree confirm` 单列给人看。
    #   兼容旧设计: 若**一条都没有出处** ⇒ 视为旧格式, 不过滤（但记一条提示, 不静默）。
    _seeds = [s for s in seeds if isinstance(s, dict)]
    _prd = prd_text(root, design_metadata)
    # ★ 2026-11-21: 合法出处也可以是**架构自身章节引用** ⇒ 把 design 全文纳入核对
    #   （实测 8 个种子 7 个写的是 `api_design endpoints[0]` 这类内部引用，
    #    只对 PRD 核对 ⇒ 7 个全被踢出树，树里只剩 1 叶）
    # ★ 关键: 核对基准**必须剔除 task_breakdown 自身** —— 否则种子里的文字
    #   （模块名/任务名）会把「编造的出处」自证为真（实测守卫抓到：
    #   编的出处 "微信小程序登录与角色区分" 因 task_breakdown 里有"微信 code2session"而放行）。
    try:
        _design_for_trace = {k: v for k, v in dict(design_metadata).items()
                             if k != "task_breakdown"}
        _design_text = json.dumps(_design_for_trace, ensure_ascii=False)
    except Exception:  # noqa: BLE001 — 序列化不了 ⇒ 退回只对 PRD 核对（原行为）
        _design_text = ""
    _ok = [s for s in _seeds if traced_ok(str(s.get("traces_to") or ""), _prd, _design_text)]
    _excluded: list[dict[str, Any]] = []
    if _ok:
        # ★ 出处必须**可核对**（在需求/PRD 原文里查得到）—— 只写字段不核对 = 装饰（实测模型会编出处 ✗）
        _excluded = [dict(s, _why=("无出处" if not str(s.get("traces_to") or "").strip()
                                   else "出处对不回需求原文（编的）")) for s in _seeds
                     if not traced_ok(str(s.get("traces_to") or ""), _prd, _design_text)]
        seeds = [s for s in seeds if not isinstance(s, dict)
                 or traced_ok(str(s.get("traces_to") or ""), _prd, _design_text)]

    by_module: dict[str, list[dict[str, Any]]] = {}
    order: list[str] = []
    for idx, seed in enumerate(seeds, 1):
        if not isinstance(seed, dict):
            continue
        module = str(seed.get("module") or f"module-{idx}").strip()
        if module not in by_module:
            by_module[module] = []
            order.append(module)
        by_module[module].append(seed)

    for m_i, module in enumerate(order, 1):
        group = by_module[module]
        # ★ 2026-09-21 修（Founder 看树时指出"层级冗余"）:
        #   该模块只有【一个种子】且它自带 children ⇒ 那个种子**就是本模块的容器** ——
        #   直接用它自己的标题当模块层（不再套一层"模块 N: …"）⇒ 少一层同义容器。
        #   真树实测的冗余链: 模块 1: 基础设施与脚手架 → 初始化微信小程序与后端服务仓库结构… → 叶
        _solo_container = (len(group) == 1 and isinstance(group[0].get("children"), list)
                           and bool(group[0].get("children")))
        _title = (str(group[0].get("task") or module).strip()[:80] if _solo_container
                  else f"模块 {m_i}: {module}")
        dom = _node("domain", _title, parent=root_node["id"],
                    scope=str(group[0].get("task") or "").strip()[:300])
        deps: list[str] = []
        for seed in group:
            for d in (seed.get("depends_on") or []):
                did = seed_order.get(str(d).strip(), "")
                if did and did not in deps:
                    deps.append(did)
        dom["depends_on"] = deps
        nodes.append(dom)
        seed_order[module] = dom["id"]           # 登记本模块 → 供后续模块引用
        for seed in group:
            kids = seed.get("children")
            if isinstance(kids, list) and kids:
                # ★ 2026-09-21 修（Founder 看树时指出: 层级冗余）:
                #   该模块只有这一个种子, 且它自带 children ⇒ 它**就是本模块的容器** ——
                #   直接把叶挂到"模块 N"这一层, 不再套一层同名容器。
                #   （真树实测: "模块 1: 基础设施与脚手架" → "初始化微信小程序与后端服务仓库结构…" → 叶,
                #     同一个模块出现两层, 用户视图很难读）
                for k, kid in enumerate(kids, 1):
                    if isinstance(kid, dict):
                        _seed_node(kid, dom["id"], k)
                continue
            desc = str(seed.get("task") or "").strip()
            contract = str(seed.get("api_contract") or "").strip()
            leaf = _node(
                "task", desc or module, parent=dom["id"],
                change_type="NEW_FILE",
                expected_files=_files_for(module, f"{desc} {contract}", stack),
                # 叶只依赖自己的域（层级归属）—— 模块间的先决在 domain 层表达
                depends_on=[dom["id"]],
                scope=contract[:300],
                traces_to=str(seed.get("traces_to") or ""),
                required_role=_DEFAULT_ROLE,
                role_hint=_role_hint(module, desc),
                required_capabilities=prune_caps(
                    desc or module,
                    [str(c).strip() for c in (seed.get("required_capabilities") or []) if str(c).strip()],
                ),
                acceptance=str(seed.get("acceptance") or "").strip(),
            )
            nodes.append(leaf)

    leaves = [n for n in nodes if n["kind"] == "task"]
    # ── 边界纪律（超出 → 响亮拒绝, 不静默硬拆）
    if len(nodes) > DECOMPOSE_LIMITS["max_leaves"] * 3:
        raise DecomposeLimitError(
            f"节点数 {len(nodes)} 超出上限 —— 种子过大, 请先精简架构的 task_breakdown")
    if depth_of(nodes, root_node["id"]) > DECOMPOSE_LIMITS["max_depth"]:
        raise DecomposeLimitError(
            f"树深超过 {DECOMPOSE_LIMITS['max_depth']} —— 拆解层级过深")
    cycles = detect_cycles(nodes)
    if cycles:
        raise DecomposeLimitError(f"依赖存在环: {cycles[:3]}")

    tree = {
        "plan_id": plan_id,
        "project_id": project_id,
        "status": "candidate",            # ★ 候选 —— 需人工确认才进执行
        "created_at": _now_iso(),
        "created_by": created_by,
        "prd_ref": prd_ref,
        "design_ref": str(design_metadata.get("artifact_refs") or ""),
        # ★ 血缘（product → ux_ui）另存 —— 原 design_ref 存的其实是它们（语义错位, 见卡点 8）
        "artifact_lineage": list(design_metadata.get("lineage") or []),
        "limits": dict(DECOMPOSE_LIMITS),
        # ★ 定位（①）的产物 —— 可追溯"这棵树为什么这么拆"
        "location": {"intent": intent, "suggested_role": suggested_role},
        "counts": {"nodes": len(nodes), "leaves": len(leaves)},
        # ★ 2026-09-21: 架构想加、但**填不出出处**的任务（已挡在树外）—— confirm 前单列给人看
        "excluded_no_trace": [
            {"module": str(s.get("module") or ""), "task": str(s.get("task") or "")[:200],
             "why": str(s.get("_why") or "无出处")}
            for s in _excluded
        ],
        "nodes": nodes,
    }
    tree["_saved_to"] = str(_save(root, plan_id, tree, project_id))
    return tree


def depth_of(nodes: list[dict[str, Any]], root_id: str) -> int:
    by_id = {n["id"]: n for n in nodes}
    best = 0
    for n in nodes:
        d = 0
        cur = n
        seen = set()
        while cur and cur.get("parent_id") and cur["parent_id"] in by_id and cur["id"] not in seen:
            seen.add(cur["id"])
            cur = by_id[cur["parent_id"]]
            d += 1
        best = max(best, d)
    return best


def detect_cycles(nodes: list[dict[str, Any]]) -> list[list[str]]:
    """依赖环检测（只报, 不改）。"""
    by_id = {n["id"]: n for n in nodes}
    cycles: list[list[str]] = []
    WHITE, GRAY, BLACK = 0, 1, 2
    color = {n["id"]: WHITE for n in nodes}

    def visit(nid: str, path: list[str]) -> None:
        if color.get(nid) == GRAY:
            cycles.append(path[path.index(nid):] + [nid] if nid in path else path + [nid])
            return
        if color.get(nid) == BLACK:
            return
        color[nid] = GRAY
        for dep in (by_id.get(nid, {}).get("depends_on") or []):
            if dep in by_id:
                visit(dep, path + [nid])
        color[nid] = BLACK

    for n in nodes:
        visit(n["id"], [])
    return cycles


# ------------------------------------------------------------------ 读取面


#: 叶的可认领状态（CAS 的前提）——pending 才可被认领
CLAIMABLE = ("pending", "candidate")


def claim_leaf(
    root: Path | str,
    plan_id: str,
    node_id: str,
    member_id: str,
    *,
    project_id: str = "",
) -> dict[str, Any]:
    """★ CAS 认领一个叶 —— 「两个 agent 永不会拿同一张卡」（吸收自 amux）。

    为什么必须有它（并行正确性的硬保证）:
        调度器判定 READY 后到真正开始干活之间有时间窗 —— 若两个驱动/两轮 tick
        同时看见了同一个叶, 单靠"判定时是 pending"不足以防双领（判定与写入之间可穿插）。
        CAS = **写入时再校验一次状态**, 只有把 pending 改成 claimed 的那一方赢。

    实现（单进程本地形态, 与 services/work/store.py 的约定一致: 不做跨进程文件锁）:
        threading.Lock 保证本进程内"读-判-写"三步原子; 写入用 D._save（原子替换）。
        ⚠ 跨进程并发不在当前形态内（同 store.py 自述）。未授予跨进程语义, 不假装有。

    返回: {"ok": bool, "reason": str, "node": {...} | None}
      ok=True  ⇒ 认领成功（status 已置 claimed, 记 claimed_by / claimed_at）
      ok=False ⇒ 已被人领 / 状态不可领 / 找不到（reason 说明, 调用方换下一个叶）
    """
    with _CLAIM_LOCK:
        tree = _read(root, plan_id, project_id)
        if tree is None:
            # ★ 2026-09-24（Founder 实测: 会话里拿 P-id 查树 ⇒ 只回"不存在"骗人 ✗）
            #   传错 id 类型要给正确指引, 别让用户以为"项目没有树" ✗
            _hint = ""
            if str(plan_id).startswith("P-"):
                _hint = (f"（你给的是**项目 id** {plan_id}; 树要传 PLAN-xxx ⇒ "
                         f"用 `factory tasktree list --project {plan_id}` 看该项目的树 ✓）")
            return {"ok": False, "reason": f"任务树不存在: {plan_id} {_hint}".rstrip(), "node": None}
        node = next((n for n in (tree.get("nodes") or [])
                     if str(n.get("id") or "") == node_id), None)
        if node is None:
            return {"ok": False, "reason": f"叶不存在: {node_id}", "node": None}
        cur = str(node.get("status") or "pending").lower()
        if cur not in CLAIMABLE:
            return {"ok": False, "reason": f"已被认领或不可领（status={cur}）", "node": node}
        # ── CAS 提交点: 检查通过后立刻写（锁内, 中间无让出）
        node["status"] = "claimed"
        node["claimed_by"] = str(member_id)
        node["claimed_at"] = _now_iso()
        _save(root, plan_id, tree, project_id)
        return {"ok": True, "reason": "", "node": node}


def set_node_evidence(
    root: Path | str,
    plan_id: str,
    node_id: str,
    *,
    evidence: str,
    verify_needed: bool,
    project_id: str = "",
) -> bool:
    """★ 记【产出证据】（完成时附加信息; 只由调度器的完成判定调用, 写入口仍只这一处）。

    `evidence` ∈ {"repo-changed","no-change","unknown"}; `verify_needed=True` ⇒ 这条完成**要人看一眼**
    （无改动/判不出来 —— 可能是验证类任务, 也可能是执行体停手）。不动 status（终态集合不碰）。
    """
    tree = _read(root, plan_id, project_id)
    if tree is None:
        return False
    for n in tree.get("nodes") or []:
        if str(n.get("id") or "") != node_id:
            continue
        n["evidence"] = str(evidence)
        if verify_needed:
            n["verify_needed"] = True
        else:
            n.pop("verify_needed", None)
        _save(root, plan_id, tree, project_id)
        return True
    return False


def set_tree_workflow(root: Path | str, plan_id: str, workflow_id: str,
                      project_id: str = "") -> bool:
    """★ 把【流程】挂到任务树上（2026-09-21: "无固定流程(可编排)" → 主链的落点）。

    语义: 挂了流程的树, 其叶按该流程的【步骤顺序】推进（走完全部步骤才算完成）;
          不挂 = 现状（一叶一次派活即完成）—— 默认行为不变。
    """
    tree = _read(root, plan_id, project_id)
    if tree is None:
        return False
    if workflow_id:
        tree["workflow_id"] = str(workflow_id)
    else:
        tree.pop("workflow_id", None)
    _save(root, plan_id, tree, project_id)
    return True


def tree_workflow(root: Path | str, plan_id: str, project_id: str = "") -> str:
    """该树挂的流程 id（未挂 → ""）。"""
    tree = _read(root, plan_id, project_id) or {}
    return str(tree.get("workflow_id") or "")


def set_node_note(root: Path | str, plan_id: str, node_id: str, *, note: str,
                  project_id: str = "") -> bool:
    """★ 给叶写一句【人能看懂的说明】（不改状态）—— 供监控/进度显示"为什么标待核"。

    用例（2026-09-21 卡点4）: 执行体有产出但**没提交**（工作区脏）⇒ 证据记 `repo-uncommitted`
    + verify_needed, 这里写清"产出未提交（工作区有未提交文件）⇒ 待核"。
    """
    tree = _read(root, plan_id, project_id)
    if tree is None:
        return False
    for n in tree.get("nodes") or []:
        if str(n.get("id") or "") != node_id:
            continue
        n["status_note"] = str(note)[:300]
        _save(root, plan_id, tree, project_id)
        return True
    return False


def mark_needs_decision(
    root: Path | str,
    plan_id: str,
    node_id: str,
    *,
    verdict: str,
    reason: str,
    project_id: str = "",
) -> bool:
    """★ 记【执行体停手待裁决】（第 3 项）—— 写在叶上, 供监控/人看。

    为什么需要: 执行体"核验+停手、零改动"时, 从外面只看到"进程退出 0" ⇒ 曾被记成 completed
    （进度是假的）。现在执行体用 `EXEC-VERDICT: {...}` 显式表态, 调度器据此把叶终止并留下原因。
    """
    tree = _read(root, plan_id, project_id)
    if tree is None:
        return False
    for n in tree.get("nodes") or []:
        if str(n.get("id") or "") != node_id:
            continue
        n["needs_decision"] = True
        n["decision_kind"] = str(verdict)[:40]
        if reason:
            n["decision_reason"] = str(reason)[:300]
        _save(root, plan_id, tree, project_id)
        return True
    return False


def get_leaf(root: Path | str, plan_id: str, node_id: str, *, project_id: str = "") -> dict[str, Any] | None:
    """读一个节点（只读, 给调度器判"重试了几次"用）。"""
    tree = _read(root, plan_id, project_id)
    if tree is None:
        return None
    for n in tree.get("nodes") or []:
        if str(n.get("id") or "") == node_id:
            return n
    return None


def release_leaf(
    root: Path | str,
    plan_id: str,
    node_id: str,
    *,
    project_id: str = "",
    status: str = "pending",
    note: str = "",
    count_retry: bool = True,
) -> bool:
    """归还/推进一个已被认领的叶（执行完 → completed；失败 → 交回 pending 供重认）。

    ★ 状态语义（全链路实跑踩到后加的, 见 docs/实跑-全链路-20260920.md 卡点 3）:
      · status="pending" ⇒ 这是**交回重试** ⇒ `retry_count` +1（配合调用方的上限: 不能空转,
        也不能"环境性失败一次就永久取消"—— 两种病都踩过）
      · status="completed"/"cancelled" ⇒ 终态 ⇒ 清掉 retry_count
      · `note` ⇒ 记进 `status_note`（人能看到"为什么回到 pending / 为什么被终止"）
      · `count_retry=False` ⇒ 交回但**不算失败重试**（用于"陈旧认领"这种非失败场景,
        否则重试计数会被冤枉地吃掉重试额度）
    """
    with _CLAIM_LOCK:
        tree = _read(root, plan_id, project_id)
        if tree is None:
            return False
        for n in tree.get("nodes") or []:
            if str(n.get("id") or "") == node_id:
                n["status"] = status
                n.pop("claimed_by", None)
                n.pop("claimed_at", None)
                if status == "pending" and count_retry:
                    n["retry_count"] = int(n.get("retry_count") or 0) + 1
                elif status in ("completed", "cancelled"):
                    n.pop("retry_count", None)
                if note:
                    n["status_note"] = str(note)[:200]
                _save(root, plan_id, tree, project_id)
                return True
        return False


def parallel_groups(tree: dict[str, Any]) -> list[list[str]]:
    """按 DAG 拓扑分层 —— **同层可并行, 层间必须串行**（M3 并行调度的依据）。

    为什么必须有它（借鉴老区 task_decomposition.compute_parallel_groups 的设计洞察）:
        只把串行的 `for` 换成线程池 ⇒ 下游任务在上游产物还没写完时开跑
        ⇒ 从「确定性失败」变成「随机失败」（且难复现）
        ⇒ 先算出层级, 执行器才有**正确的并行边界**（只算不执行 ⇒ 零风险）。

    实现: Kahn 分层。
      · 无依赖的叶 → 第 0 层（可立即并行）
      · 某层全部完成后, 其下游才进下一层
      · 检测到环 → 环内整体放一层（**不阻塞 · 不静默丢弃**）
    返回: `[[本层 id...], ...]` 每层已排序（结果确定, 便于比对）。

    ⚠ 语义边界: 本函数只算"依赖允许的并行", **不含文件冲突** ——
      同层若两个任务写同一文件仍会互相踩。执行器必须同时用 `file_conflicts()` 收缩边界。
    """
    leaves = tree_leaves(tree)
    idset = {str(n.get("id") or "") for n in leaves if n.get("id")}
    deps: dict[str, set[str]] = {i: set() for i in idset}
    by_title = {str(n.get("title") or "").strip(): str(n.get("id") or "") for n in leaves}
    # ★ 2026-09-19: 依赖可能挂在 domain 节点上（架构给的模块级先决）——
    #   叶要**继承其祖先域的依赖**（域 A 依赖域 B ⇒ A 的叶依赖 B 的叶）。
    #   不继承的话叶之间无边 ⇒ 全部挤在第 0 层（实测暴露的坑）。
    nodes_all = list(tree.get("nodes") or [])
    by_id_all = {str(n.get("id") or ""): n for n in nodes_all}
    leaf_of: dict[str, list[str]] = {}          # 节点 id → 该子树下的叶 id
    for lf in leaves:
        cur = str(lf.get("id") or "")
        for _ in range(16):                     # 上溯到根（深度上限兜底）
            leaf_of.setdefault(cur, []).append(str(lf.get("id") or ""))
            par = str((by_id_all.get(cur) or {}).get("parent_id") or "")
            if not par or par == cur:
                break
            cur = par
    for n in nodes_all:                          # 把每个节点的 depends_on 摊到它的叶
        nid = str(n.get("id") or "")
        for d in (n.get("depends_on") or []):
            d = str(d).strip()
            for a in leaf_of.get(nid, []):       # 本节点的叶
                for b in leaf_of.get(d, []):     # 被依赖节点的叶
                    if a in deps and b in idset and a != b:
                        deps[a].add(b)
    for n in leaves:
        tid = str(n.get("id") or "")
        if tid not in deps:
            continue
        for d in (n.get("depends_on") or []):
            k = str(d).strip()
            if k in idset:
                deps[tid].add(k)
            elif k in by_title and by_title[k] in idset:
                deps[tid].add(by_title[k])       # depends_on 写标题也认
    levels: list[list[str]] = []
    remaining = dict(deps)
    done: set[str] = set()
    while remaining:
        layer = [n for n, d in remaining.items() if d <= done]
        if not layer:                            # 环 → 剩余整体一层, 不阻塞
            layer = sorted(remaining)
        levels.append(sorted(layer))
        done |= set(layer)
        for n in layer:
            remaining.pop(n, None)
    return levels


def file_conflicts(tree: dict[str, Any]) -> list[dict[str, Any]]:
    """同层内写同一文件的冲突（并行安全边界）—— 返回 [{file, ids: [...]}]。

    为什么: `parallel_groups` 只保证依赖顺序, 不保证"不撞车" ——
      两个同层任务若 expected_files 有交集, 并行执行必然互相覆盖。
      ⇒ 执行器需按此把冲突任务**降级为串行**（或报给用户裁决）。
    只在**同一层**内检测（跨层有依赖约束, 不会同时跑）。
    """
    groups = parallel_groups(tree)
    leaves = {str(n.get("id") or ""): n for n in tree_leaves(tree)}
    out: list[dict[str, Any]] = []
    for layer in groups:
        owner: dict[str, list[str]] = {}
        for nid in layer:
            for f in (leaves.get(nid, {}).get("expected_files") or []):
                owner.setdefault(str(f), []).append(nid)
        for f, nids in sorted(owner.items()):
            if len(nids) > 1:
                out.append({"file": f, "ids": sorted(nids)})
    return out


def load_tree(root: Path | str, plan_id: str, project_id: str = "") -> dict[str, Any] | None:
    return _read(root, plan_id, project_id)


def list_trees(root: Path | str, project_id: str = "") -> list[dict[str, Any]]:
    """列出任务树（项目内 + 全局）。"""
    seen: dict[str, dict[str, Any]] = {}
    dirs = [Path(root) / "task_trees"]
    if project_id:
        dirs.insert(0, Path(root) / "projects" / project_id / "tasks")
    else:
        pj = Path(root) / "projects"
        if pj.is_dir():
            dirs += [d / "tasks" for d in pj.iterdir() if d.is_dir()]
    for d in dirs:
        if not d.is_dir():
            continue
        for f in d.glob("*.json"):
            try:
                x = json.loads(f.read_text(encoding="utf-8"))
            except Exception:  # noqa: BLE001
                continue
            if isinstance(x, dict) and x.get("plan_id"):
                seen.setdefault(str(x["plan_id"]), x)
    return sorted(seen.values(), key=lambda t: str(t.get("created_at") or ""), reverse=True)


def confirm_tree(root: Path | str, plan_id: str, project_id: str = "") -> dict[str, Any]:
    """人工确认 —— 候选 → 已确认（进入执行的前置门）。"""
    tree = _read(root, plan_id, project_id)
    if tree is None:
        raise FileNotFoundError(f"任务树不存在: {plan_id}")
    if tree.get("status") != "candidate":
        raise ValueError(f"只有候选态可确认; 当前: {tree.get('status')}")
    tree["status"] = "confirmed"
    tree["confirmed_at"] = _now_iso()
    tree.pop("_saved_to", None)
    tree["_saved_to"] = str(_save(root, plan_id, tree, tree.get("project_id", "") or project_id))
    return tree


def edit_node(
    root: Path | str,
    plan_id: str,
    *,
    node_id: str,
    project_id: str = "",
    title: str | None = None,
    acceptance: str | None = None,
    display_name: str | None = None,
    assignee: str | None = None,
    depends_on: list[str] | None = None,
    drop: bool = False,
) -> dict[str, Any]:
    """★ 逐节点编辑 —— Founder: "每一个子节点, 用户都有可能做修改"。

    与 `confirm_tree` 的分工（都作用于同一份树文件 —— 一数据一权威源）:
      · confirm_tree: 整树确认（候选 → 已确认）
      · edit_node:    改某个节点（改完回到候选态, ★ 需重新确认才进执行）

    ★ 为什么要回到候选态: 用户改完 ⇒ 与"刚才确认过的那棵树"不再是同一棵 ⇒
      必须重新走过确认门（否则"确认"这个门就形同虚设）。

    支持: 改 title / acceptance / display_name / 依赖 · 删除节点（drop, 连其子树）
    边界: 找不到节点 ⇒ 响亮报错（不静默）; display_name 为空 ⇒ 置空（回落派生）。
    """
    tree = _read(root, plan_id, project_id)
    if tree is None:
        raise FileNotFoundError(f"任务树不存在: {plan_id}")
    nodes: list[dict[str, Any]] = tree.get("nodes") or []
    target = None
    for n in nodes:
        nid = str(n.get("id") or "")
        # 支持【完整 id】或【短 id】（用户视图里显示的是短 id, 便于输入）
        if nid == node_id or nid.endswith(node_id):
            target = n
            break
    if target is None:
        raise ValueError(f"找不到节点: {node_id}（用 `tasktree show/todo` 看可用的 id）")

    if drop:
        # 删节点 + 其整棵子树（不留孤儿节点）
        doomed = {str(target.get("id") or "")}
        changed = True
        while changed:
            changed = False
            for n in nodes:
                p = str(n.get("parent_id") or "")
                if p in doomed and str(n.get("id") or "") not in doomed:
                    doomed.add(str(n.get("id") or ""))
                    changed = True
        kept = [n for n in nodes if str(n.get("id") or "") not in doomed]
        # 依赖里指向被删节点的引用也要清掉（否则留下悬空依赖 ⇒ 调度器判"前驱未验收"永不执行）
        for n in kept:
            deps = [str(x) for x in (n.get("depends_on") or []) if str(x) not in doomed]
            n["depends_on"] = deps
        tree["nodes"] = kept
        action = f"删除节点及其子树（{len(doomed)} 个）"
    else:
        if title is not None:
            target["title"] = str(title)[:500]
        if acceptance is not None:
            target["acceptance"] = str(acceptance)[:300]
        if display_name is not None:
            target["display_name"] = str(display_name)[:60]
        if assignee is not None:
            # ★ 谁在做（承接的落地）—— 定位给"建议角色", 这里给"实际指派"。
            #   空串 ⇒ 清掉指派（回到"待派"）。
            who = str(assignee).strip()
            if who:
                target["assignee"] = who[:80]
            else:
                target.pop("assignee", None)
        if depends_on is not None:
            target["depends_on"] = [str(x) for x in depends_on]
        action = "更新节点"

    tree["status"] = "candidate"                 # ★ 改完回到候选态, 需重新确认
    tree["edited_at"] = _now_iso()
    tree.pop("_saved_to", None)
    tree["_saved_to"] = str(_save(root, plan_id, tree, tree.get("project_id", "") or project_id))
    return {"tree": tree, "node": target, "action": action, "status": tree["status"]}


def split_node(
    root: Path | str,
    plan_id: str,
    *,
    node_id: str,
    children: list[str],
    project_id: str = "",
) -> dict[str, Any]:
    """★ 把一个叶【拆成多个子任务】—— Founder: "每一个子节点, 用户都有可能做修改"。

    语义: 被拆的叶**变成容器（kind=domain）**, 它的子任务是新叶 ⇒
      任务→子任务→子子任务 的层级由**用户**决定（不必等 LLM 自觉拆）。
    ★ 为什么这是对的解法: 实测证明"让 LLM 自觉拆细"无效（3330 tokens 余量下仍 0/14）;
      而"用户看得懂就去拆"是可控的 —— 拆解质量靠人机协作, 不靠模型自觉。

    边界:
      · 子任务标题为空 ⇒ 跳过（不造无名节点）
      · 超过 max_leaves ⇒ 响亮报错（不静默丢）
      · 拆后子叶继承父叶的 depends_on（原来等谁, 现在子叶还是等谁）
    """
    tree = _read(root, plan_id, project_id)
    if tree is None:
        raise FileNotFoundError(f"任务树不存在: {plan_id}")
    nodes: list[dict[str, Any]] = tree.get("nodes") or []
    target = next((n for n in nodes if str(n.get("id") or "") == node_id
                   or str(n.get("id") or "").endswith(node_id)), None)
    if target is None:
        raise ValueError(f"找不到节点: {node_id}")

    titles = [str(c).strip() for c in children if str(c).strip()]
    if not titles:
        raise ValueError("拆分必须给出至少一个子任务标题")
    leaves = len(tree_leaves(tree))
    if leaves + len(titles) > DECOMPOSE_LIMITS["max_leaves"]:
        raise ValueError(
            f"拆分后叶子数 {leaves + len(titles)} 超过上限 "
            f"{DECOMPOSE_LIMITS['max_leaves']}（不静默丢弃 —— 请分批拆）"
        )

    tid = str(tree.get("plan_id") or plan_id)
    parent_id = str(target.get("id") or "")
    # ★ 被拆的叶变成容器（它不再是"一件可执行的事", 而是"一组事"）
    target["kind"] = "domain"
    target["change_type"] = ""
    target["expected_files"] = []
    target["assignee"] = target.get("assignee") or ""
    inherited_deps = [str(x) for x in (target.get("depends_on") or [])]
    new_ids: list[str] = []
    for i, title in enumerate(titles, 1):
        nid = f"{tid}-t-{uuid.uuid4().hex[:8]}"
        nodes.append({
            "id": nid,
            "kind": "task",
            "title": title[: DECOMPOSE_LIMITS["max_title"]],
            "parent_id": parent_id,
            "prd_ref": str(target.get("prd_ref") or ""),
            "change_type": "NEW_FILE",
            "expected_files": [],
            "depends_on": [parent_id] + inherited_deps,
            "scope": "",
            "required_role": str(target.get("required_role") or _DEFAULT_ROLE),
            "required_capabilities": list(target.get("required_capabilities") or []),
            "role_hint": str(target.get("role_hint") or ""),
            "acceptance": "",
            "status": None,
        })
        new_ids.append(nid)

    tree["status"] = "candidate"
    tree["edited_at"] = _now_iso()
    tree.pop("_saved_to", None)
    tree["_saved_to"] = str(_save(root, plan_id, tree, tree.get("project_id", "") or project_id))
    return {"tree": tree, "node": target, "new_ids": new_ids,
            "action": f"拆成 {len(new_ids)} 个子任务"}


def merge_nodes(
    root: Path | str,
    plan_id: str,
    *,
    node_ids: list[str],
    title: str = "",
    project_id: str = "",
) -> dict[str, Any]:
    """★ 把多个节点【合并成一个】—— 拆分/合并是同一个用户操作的两面。

    做法: 保留第一个, 把其余的**依赖引用改指到第一个**, 然后删掉其余（及其子树）,
    并把它们的子节点挂到保留者下。★ 与 drop 同策略: 不留悬空依赖。
    """
    tree = _read(root, plan_id, project_id)
    if tree is None:
        raise FileNotFoundError(f"任务树不存在: {plan_id}")
    nodes: list[dict[str, Any]] = tree.get("nodes") or []
    ids: list[str] = []
    for want in node_ids:
        hit = next((str(n.get("id") or "") for n in nodes
                    if str(n.get("id") or "") == want or str(n.get("id") or "").endswith(want)), "")
        if not hit:
            raise ValueError(f"找不到节点: {want}")
        ids.append(hit)
    if len(ids) < 2:
        raise ValueError("合并需要至少两个节点")
    keep, rest = ids[0], set(ids[1:])
    keeper = next(n for n in nodes if str(n.get("id") or "") == keep)
    if title:
        keeper["title"] = str(title)[: DECOMPOSE_LIMITS["max_title"]]

    # 其余的子树挂到保留者下
    for n in nodes:
        if str(n.get("parent_id") or "") in rest:
            n["parent_id"] = keep
    # 依赖引用改指到保留者（★ 不清就是悬空依赖 ⇒ 永不执行）
    for n in nodes:
        deps = [keep if str(x) in rest else str(x) for x in (n.get("depends_on") or [])]
        n["depends_on"] = list(dict.fromkeys(d for d in deps if d != str(n.get("id") or "")))
    kept_nodes = [n for n in nodes if str(n.get("id") or "") not in rest]
    tree["nodes"] = kept_nodes
    tree["status"] = "candidate"
    tree["edited_at"] = _now_iso()
    tree.pop("_saved_to", None)
    tree["_saved_to"] = str(_save(root, plan_id, tree, tree.get("project_id", "") or project_id))
    return {"tree": tree, "node": keeper, "action": f"合并 {len(ids)} 个节点（保留 {keep[-8:]}）"}



def apply_display_names(
    root: Path | str,
    plan_id: str,
    names: dict[str, str],
    *,
    project_id: str = "",
) -> dict[str, Any]:
    """★ 批量把 LLM 翻好的人话名写进节点的 `display_name` 字段。

    只写**翻成功的**（没翻到的保持空 ⇒ 用户视图自动回落规则派生 —— 不显示空白）。
    为什么写字段而不只在显示时算: ① 用户可在 `tasktree edit --display-name` 里改
    ② 两个投影（todo/flow）读同一份 ⇒ 一处翻译、两处生效（一数据一权威源）。
    """
    tree = _read(root, plan_id, project_id)
    if tree is None:
        raise FileNotFoundError(f"任务树不存在: {plan_id}")
    hit = 0
    for n in tree.get("nodes") or []:
        nm = names.get(str(n.get("id") or ""))
        if nm:
            n["display_name"] = str(nm)[:60]
            hit += 1
    tree["status"] = "candidate"
    tree["edited_at"] = _now_iso()
    tree.pop("_saved_to", None)
    tree["_saved_to"] = str(_save(root, plan_id, tree, tree.get("project_id", "") or project_id))
    return {"tree": tree, "action": f"写入人话名 {hit} 个", "applied": hit}

def expand_domain(
    root: Path | str,
    plan_id: str,
    *,
    node_id: str,
    kids: list[dict[str, Any]],
    project_id: str = "",
    drop_old: bool = True,
) -> dict[str, Any]:
    """★ 把一个 domain【展开】成多个子任务 —— 让树真的长出"子任务/子子任务"。

    【为什么需要】实测: arch 产的种子是**平的**（每模块 1 个任务）⇒ 树只有
    project→domain→task, 没有拆解。而"拆解"恰恰是这个平台的核心动作。
    调用方用 `services/work/expand.expand_module`（LLM 逐模块细拆）产出 `kids`,
    本函数负责把它们**落到树里**。

    `drop_old=True`（默认）: 删掉该 domain 原来的单一 task ——
      它是"模块级描述"（如"初始化 monorepo…"整段), 不是可执行任务;
      留着会与子任务重复。
    `kids[].depends_on_idx`: 同批序号（1-based）⇒ 翻译成真实 node id。
    """
    tree = _read(root, plan_id, project_id)
    if tree is None:
        raise FileNotFoundError(f"任务树不存在: {plan_id}")
    nodes: list[dict[str, Any]] = tree.get("nodes") or []
    dom = next((n for n in nodes if str(n.get("id") or "") == node_id
                or str(n.get("id") or "").endswith(node_id)), None)
    if dom is None:
        raise ValueError(f"找不到模块节点: {node_id}")
    if len(kids) < 2:
        # ★ 1 个 = LLM 判定"已经是一件事" ⇒ 不是错误, 是"到底了"（调用方据此停止递归）
        return {"tree": tree, "node": dom, "new_ids": [], "removed": [],
                "action": "已是一件事（到底）"}
    leaves = len(tree_leaves(tree))
    if leaves + len(kids) > DECOMPOSE_LIMITS["max_leaves"]:
        raise ValueError(
            f"展开后叶子数 {leaves + len(kids)} 超过上限 {DECOMPOSE_LIMITS['max_leaves']}"
            "（不静默丢弃 —— 请分批）"
        )

    tid = str(tree.get("plan_id") or plan_id)
    dom_id = str(dom.get("id") or "")
    # ① 删该节点下原有的 task（被替换成更细的子任务）
    #    ★ 对 domain: 删它的模块级描述; 对 task: 这个 task 自身【升级为容器】
    removed: list[str] = []
    if drop_old:
        for n in list(nodes):
            if str(n.get("parent_id") or "") == dom_id and n.get("kind") == "task":
                removed.append(str(n.get("id") or ""))
        nodes = [n for n in nodes if str(n.get("id") or "") not in removed]
    if dom.get("kind") == "task":
        dom["kind"] = "domain"        # 它从"一件事"变成"一组事" ⇒ 升级为容器

    # ② 建子任务（先建全部再连依赖 —— 依赖要引用真实 id）
    new_ids: list[str] = []
    for k in kids:
        nid = f"{tid}-t-{uuid.uuid4().hex[:8]}"
        new_ids.append(nid)
        nodes.append({
            "id": nid,
            "kind": "task",
            "title": str(k.get("title") or "")[: DECOMPOSE_LIMITS["max_title"]],
            "parent_id": dom_id,
            "prd_ref": str(dom.get("prd_ref") or ""),
            "change_type": str(dom.get("change_type") or "NEW_FILE"),
            "expected_files": [],
            "depends_on": [dom_id] + [str(x) for x in (dom.get("depends_on") or [])],
            "scope": "",
            "required_role": str(dom.get("required_role") or _DEFAULT_ROLE),
            "required_capabilities": list(dom.get("required_capabilities") or []),
            "role_hint": str(dom.get("role_hint") or ""),
            "acceptance": str(k.get("acceptance") or "")[:300],
            "status": None,
        })
    # ③ 同批依赖（序号 → 真实 id）
    for k, nid in zip(kids, new_ids):
        extra = [new_ids[i - 1] for i in (k.get("depends_on_idx") or [])
                 if isinstance(i, int) and 1 <= i <= len(new_ids)]
        if extra:
            node = next(n for n in nodes if str(n.get("id") or "") == nid)
            node["depends_on"] = list(dict.fromkeys(node["depends_on"] + extra))

    tree["nodes"] = nodes
    tree["status"] = "candidate"                 # ★ 改完回候选态, 需重新确认
    tree["edited_at"] = _now_iso()
    tree.pop("_saved_to", None)
    tree["_saved_to"] = str(_save(root, plan_id, tree, tree.get("project_id", "") or project_id))
    return {"tree": tree, "node": dom, "new_ids": new_ids, "removed": removed,
            "action": f"展开成 {len(new_ids)} 个子任务"}


def declare_node_entities(
    root: Path | str,
    plan_id: str,
    *,
    node_id: str,
    entities: list[dict[str, Any]],
    project_id: str = "",
) -> dict[str, Any]:
    """★ 给模块节点写【数据实体声明】—— 产线产出, 数据流程图据此把"线索"变"实线"。

    与 `edit_node` 同一纪律: 改的是同一份树文件（一数据一权威源）, 改完回 `candidate`。
    ★ 字段名固定 `data_entities`（`services/work/data_flow.py` 读的就是它）;
      空声明 ⇒ **清掉字段**（回落"线索"路径, 不留空壳、不留假数据）。
    """
    tree = _read(root, plan_id, project_id)
    if tree is None:
        raise FileNotFoundError(f"任务树不存在: {plan_id}")
    nodes: list[dict[str, Any]] = tree.get("nodes") or []
    node = next((n for n in nodes if str(n.get("id") or "") == node_id
                 or str(n.get("id") or "").endswith(node_id)), None)
    if node is None:
        raise ValueError(f"找不到节点: {node_id}")
    clean = [{"name": str(e.get("name") or "").strip(),
              "access": str(e.get("access") or "both")} for e in entities
             if isinstance(e, dict) and str(e.get("name") or "").strip()]
    if clean:
        node["data_entities"] = clean
    else:
        node.pop("data_entities", None)
    tree["status"] = "candidate"
    tree["edited_at"] = _now_iso()
    tree.pop("_saved_to", None)
    tree["_saved_to"] = str(_save(root, plan_id, tree, tree.get("project_id", "") or project_id))
    return {"tree": tree, "node": node, "entities": clean}


def set_node_priority(
    root: Path | str,
    plan_id: str,
    *,
    node_id: str,
    priority: str,
    source: str,
    reason: str = "",
    project_id: str = "",
) -> dict[str, Any]:
    """★ 给节点写优先级（三个来源共用这一处落盘: 人工 / 产线声明 / 关键路径自动）。

    ★ 仲裁铁律（Founder: "ABC都要, 支持人为干预"）: **人工最高, 自动不许覆盖人工**——
      调用方用 `services/work/priority.would_override` 先问一句; 本函数只负责写。
    值域 = P0..P3（别的值抛错, 不静默接受）。
    """
    from ai_factory_os.services.work import priority as _pri

    val = _pri.normalize(priority)
    src = str(source or "").strip()
    if src not in _pri.SOURCE_RANK:
        raise ValueError(f"来源只能是 {'/'.join(_pri.SOURCE_RANK)} 之一, 收到: {source!r}")
    tree = _read(root, plan_id, project_id)
    if tree is None:
        raise FileNotFoundError(f"任务树不存在: {plan_id}")
    nodes: list[dict[str, Any]] = tree.get("nodes") or []
    node = next((n for n in nodes if str(n.get("id") or "") == node_id
                 or str(n.get("id") or "").endswith(node_id)), None)
    if node is None:
        raise ValueError(f"找不到节点: {node_id}")
    node["priority"] = val
    old_src = str(node.get("priority_source") or "")
    node["priority_source"] = src
    if reason:
        node["priority_reason"] = str(reason)[:200]
    elif old_src != src:
        node.pop("priority_reason", None)      # ★ 换了来源又没给新理由 ⇒ 不留旧理由（免得张冠李戴）
    tree["status"] = "candidate"               # 与 edit_node 同纪律: 改完回候选态
    tree["edited_at"] = _now_iso()
    tree.pop("_saved_to", None)
    tree["_saved_to"] = str(_save(root, plan_id, tree, tree.get("project_id", "") or project_id))
    return {"tree": tree, "node": node, "priority": val, "source": src}


def set_priorities(
    root: Path | str,
    plan_id: str,
    *,
    items: dict[str, dict[str, str]],
    project_id: str = "",
) -> dict[str, Any]:
    """★ 批量写优先级（一次落盘 —— 199 个叶逐个存盘太慢, 但**写入口仍然只有这一处**）。

    `items`: {节点 id: {priority, source, reason?}}。
    ★ 仲裁由调用方先做（`priority.would_override`）: 人工已定的不会进 items。
    返回 {written, missing, skipped_invalid}（★ 不静默: 找不到的/值非法的都要报数）。
    """
    from ai_factory_os.services.work import priority as _pri

    tree = _read(root, plan_id, project_id)
    if tree is None:
        raise FileNotFoundError(f"任务树不存在: {plan_id}")
    nodes: list[dict[str, Any]] = tree.get("nodes") or []
    by_id = {str(n.get("id") or ""): n for n in nodes}
    written, missing, invalid = 0, [], []
    for nid, spec in items.items():
        node = by_id.get(str(nid)) if str(nid) in by_id else next(
            (n for n in nodes if str(n.get("id") or "").endswith(str(nid))), None)
        if node is None:
            missing.append(str(nid))
            continue
        try:
            val = _pri.normalize(str(spec.get("priority") or ""))
        except ValueError:
            invalid.append(str(nid))
            continue
        node["priority"] = val
        node["priority_source"] = str(spec.get("source") or "keypath")
        if spec.get("reason"):
            node["priority_reason"] = str(spec["reason"])[:200]
        written += 1
    if written:
        tree["status"] = "candidate"
        tree["edited_at"] = _now_iso()
        tree.pop("_saved_to", None)
        tree["_saved_to"] = str(_save(root, plan_id, tree, tree.get("project_id", "") or project_id))
    return {"tree": tree, "written": written, "missing": missing, "invalid": invalid}


def clear_node_priority(
    root: Path | str,
    plan_id: str,
    *,
    node_id: str,
    project_id: str = "",
) -> dict[str, Any]:
    """★ 清除人工/声明的优先级 ⇒ 回到"自动兜底"（关键路径导出）。

    用途: 人工改错了要退回、或想让这条重新跟随关键路径（页面点一圈回到"自动"）。
    ★ 只清 priority_source 属于本人为/声明的值; 不动别的字段。
    """
    tree = _read(root, plan_id, project_id)
    if tree is None:
        raise FileNotFoundError(f"任务树不存在: {plan_id}")
    nodes: list[dict[str, Any]] = tree.get("nodes") or []
    node = next((n for n in nodes if str(n.get("id") or "") == node_id
                 or str(n.get("id") or "").endswith(node_id)), None)
    if node is None:
        raise ValueError(f"找不到节点: {node_id}")
    before = {"priority": node.get("priority"), "source": node.get("priority_source")}
    for k in ("priority", "priority_source", "priority_reason"):
        node.pop(k, None)
    tree["status"] = "candidate"
    tree["edited_at"] = _now_iso()
    tree.pop("_saved_to", None)
    tree["_saved_to"] = str(_save(root, plan_id, tree, tree.get("project_id", "") or project_id))
    return {"tree": tree, "node": node, "before": before}


def set_node_staffing(
    root: Path | str,
    plan_id: str,
    *,
    node_id: str,
    role: str,
    capabilities: list[str],
    project_id: str = "",
    cascade: bool = True,
) -> dict[str, Any]:
    """★ 声明"谁做": 写节点的 `required_role` + `required_capabilities`（调度器靠后者匹配成员）。

    ★★ `cascade=True` 是关键（实测踩过）: 调度器读的是**叶自己**的 required_capabilities,
      所以声明在模块上【不会自动继承】⇒ 必须级联写到该节点下所有 task 叶, 否则执行依旧
      一个叶都派不出去（模块有角色、叶还是空）。
    ★ 值必须是【真实角色清单】里的（见 `services/work/staffing.py`）—— 调用方负责校验;
      本函数只写（写入口一处, 一次落盘, 改完回候选态）。
    空 capabilities ⇒ 清掉字段（回落"没声明", 由调度器报 unresolved —— 不假装能派）。
    """
    tree = _read(root, plan_id, project_id)
    if tree is None:
        raise FileNotFoundError(f"任务树不存在: {plan_id}")
    nodes: list[dict[str, Any]] = list(tree.get("nodes") or [])
    target = next((n for n in nodes if str(n.get("id") or "") == node_id
                   or str(n.get("id") or "").endswith(node_id)), None)
    if target is None:
        raise ValueError(f"找不到节点: {node_id}")
    caps = [str(c).strip() for c in capabilities if str(c).strip()]
    r_role = str(role or "").strip() or "unassigned"

    # 收集要写的节点: 自己 + （cascade 时）整棵子树里的叶
    write_to: list[dict[str, Any]] = [target]
    if cascade:
        stack = [str(target.get("id") or "")]
        seen = set(stack)
        while stack:
            cur = stack.pop()
            for n in nodes:
                if str(n.get("parent_id") or "") != cur:
                    continue
                nid = str(n.get("id") or "")
                if nid in seen:
                    continue
                seen.add(nid)
                if n.get("kind") == "task":
                    write_to.append(n)
                stack.append(nid)
    for n in write_to:
        n["required_role"] = r_role
        if caps:
            n["required_capabilities"] = list(caps)
        else:
            n.pop("required_capabilities", None)
    tree["nodes"] = nodes
    tree["status"] = "candidate"
    tree["edited_at"] = _now_iso()
    tree.pop("_saved_to", None)
    tree["_saved_to"] = str(_save(root, plan_id, tree, tree.get("project_id", "") or project_id))
    return {"tree": tree, "node": target, "role": r_role, "capabilities": caps,
            "written": len(write_to)}


def tree_leaves(tree: dict[str, Any]) -> list[dict[str, Any]]:
    return [n for n in (tree.get("nodes") or []) if n.get("kind") == "task"]


def topological_order(tree: dict[str, Any]) -> list[str]:
    """叶任务的拓扑序（依赖先）—— 执行层按它串行/并行。"""
    leaves = tree_leaves(tree)
    by_id = {n["id"]: n for n in leaves}
    out: list[str] = []
    seen: set[str] = set()

    def _visit(nid: str) -> None:
        if nid in seen or nid not in by_id:
            return
        seen.add(nid)
        for dep in (by_id[nid].get("depends_on") or []):
            _visit(dep)
        out.append(nid)

    for n in leaves:
        _visit(n["id"])
    return out


def tree_summary(tree: dict[str, Any] | None) -> dict[str, Any]:
    """进度投影（不开第二套事实 —— 从树本身算）。"""
    if not tree:
        return {"exists": False, "leaves": 0, "done": 0, "percent": 0.0}
    leaves = tree_leaves(tree)
    done = sum(1 for n in leaves if str(n.get("status") or "").upper() in ("DONE", "COMPLETED"))
    total = len(leaves)
    return {
        "exists": True,
        "plan_id": tree.get("plan_id"),
        "status": tree.get("status"),
        "kinds": {k: sum(1 for n in tree.get("nodes", []) if n.get("kind") == k) for k in NODE_KINDS},
        "leaves": total,
        "done": done,
        "percent": round(done / total * 100, 1) if total else 0.0,
        "roles": sorted({str(n.get("required_role") or "") for n in leaves}),
    }
