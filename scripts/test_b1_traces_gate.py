"""B1 收尾回归 —— 拆解门不得误杀「架构内部章节引用」作为出处（2026-11-21）。

实测缺陷：chain 第⑥步产出的树**只有 1 个叶**，而 design 的 task_breakdown 有 8 项。
根因：架构模型写的 `traces_to` 大量是**架构自身章节引用**
（`api_design endpoints[0]` / `wireframe actions(delete)` / `component_definition[0]`），
而 `traced_ok()` 只拿它去 **PRD 原文**里核对 ⇒ 8 个种子里 7 个被判"编的"
⇒ `excluded_no_trace=7`，树里只剩 1 叶（任务树形同废纸）。

修复：`traced_ok(traces, prd, design_text)` 增认"可定位到 design 真实键"的出处。
★ 判据**不得放松**成"随便写都行" —— 编造的串名必须仍被挡住。

不联网、不碰 ~/.factory。
"""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from ai_factory_os.services.work import decomposition as D  # noqa: E402


DESIGN = {
    "system_architecture": {"summary": "前后端分离"},
    "technical_stack": {"frontend": "vanilla", "backend": "node"},
    "database_design": {"entities": [{"name": "task", "fields": ["id", "text"]}]},
    "api_design": {"endpoints": [{"method": "GET", "path": "/api/tasks", "contract": "list"}]},
    "wireframe": {"screens": [{"name": "home", "actions": ["delete", "add"]}]},
    "component_definition": [{"name": "Input", "props": ["text"]}],
}
DESIGN_TEXT = D.json.dumps(DESIGN, ensure_ascii=False)
PRD = "做一个待办清单网页：能添加、完成、删除任务。"


# ---------------------------------------------------------------- 应放行

@pytest.mark.parametrize("traces", [
    "api_design endpoints[0]",
    "wireframe actions(delete)",
    "component_definition[0]",
    "technical_stack",
    "database_design / entities[0]",
])
def test_arch_section_references_are_accepted(traces: str) -> None:
    """架构内部章节引用是**合法溯源**，必须放行（修复前全被误杀）。"""
    assert D.traced_ok(traces, PRD, DESIGN_TEXT) is True


def test_prd_hit_still_accepted() -> None:
    """原有语义不变：命中 PRD 原文仍然通过。"""
    assert D.traced_ok("添加、完成、删除任务", PRD, DESIGN_TEXT) is True


# ---------------------------------------------------------------- 必须挡住

@pytest.mark.parametrize("traces", [
    "完全不存在的章节 xyz-fake-section",
    "unknown_module_that_never_existed",
    "totally-made-up-section",
])
def test_fabricated_traces_are_rejected(traces: str) -> None:
    """编造出处必须仍被挡住（修复不能把拆解门废掉）。"""
    assert D.traced_ok(traces, PRD, DESIGN_TEXT) is False


def test_empty_traces_rejected() -> None:
    assert D.traced_ok("", PRD, DESIGN_TEXT) is False


def test_no_design_text_keeps_old_behaviour() -> None:
    """不给 design_text ⇒ 退回只对 PRD 核对（原行为，不引入放宽）。"""
    assert D.traced_ok("api_design endpoints[0]", PRD, "") is False


def test_empty_prd_still_lenient() -> None:
    """PRD 取不到 ⇒ 不误杀（原语义：无法核对则放行）。"""
    assert D.traced_ok("api_design endpoints[0]", "", DESIGN_TEXT) is True


# ---------------------------------------------------------------- 端到端：树不再只剩 1 叶

def test_decompose_keeps_all_traced_seeds(tmp_path: Path) -> None:
    """8 个可溯源种子 ⇒ 树里必须出现 8 个叶（修复前只剩 1 个）。"""
    seeds = [
        {"module": "backend-infrastructure", "task": "初始化后端运行时",
         "traces_to": "technical_stack", "acceptance": "npm install 成功"},
        {"module": "database-schema", "task": "建 Task 存储模型",
         "traces_to": "database_design entities[0]", "acceptance": "表建好"},
        {"module": "api-gateway", "task": "实现 GET /api/tasks",
         "traces_to": "api_design endpoints[0]", "acceptance": "能列出待办"},
        {"module": "api-create", "task": "实现 POST /api/tasks",
         "traces_to": "api_design endpoints[0]", "acceptance": "能新增待办"},
        {"module": "api-delete", "task": "实现 DELETE /api/tasks/:id",
         "traces_to": "wireframe actions(delete)", "acceptance": "能删除待办"},
        {"module": "frontend-layout", "task": "页面骨架",
         "traces_to": "wireframe screens[0]", "acceptance": "页面能打开"},
        {"module": "frontend-input", "task": "输入组件",
         "traces_to": "component_definition[0]", "acceptance": "能输入"},
        {"module": "frontend-list", "task": "列表渲染",
         "traces_to": "wireframe", "acceptance": "能显示列表"},
    ]
    meta = dict(DESIGN)
    meta["task_breakdown"] = seeds

    tree = D.decompose_from_design(
        tmp_path, project_id="P-test", design_metadata=meta,
        intent="新项目",
    )
    leaves = [n for n in tree["nodes"] if n.get("kind") == "task"]
    assert len(leaves) == 8, f"应保留 8 个叶，实际 {len(leaves)}"
    assert not (tree.get("excluded_no_trace") or []), "可溯源种子不应被排除"
