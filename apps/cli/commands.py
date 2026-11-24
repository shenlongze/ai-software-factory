"""cli/commands.py — 命令处理器 (薄层, 无 argparse 依赖, 可直接单测)。

铁律 (cli-design §1.3 + phase2 指令): 每个命令的唯一副作用是发布事件;
业务状态 (任务文件) 由命令先落地, 再发事件记录该行为。读命令也发事件
(task.viewed / system.logs_viewed / system.status_viewed) — phase2 指令
"所有 CLI 行为必须产生 Event" 优先于 cli-design "读命令不发事件" (ADR-0002)。

每个处理器返回 dict (CLI --json 直接输出; 人类可读由 main 格式化)。
"""

from __future__ import annotations

import json
import os
import sys
from collections import Counter
from datetime import UTC
from functools import partial
from pathlib import Path
from typing import Any

from assignment.allocator import (
    AgentAllocator,
    AgentAllocatorError,
    AssignmentNotFoundError,
)
from assignment.store import AssignmentStore
from assignment.types import AssignmentStatus
from changeflow.engine import ChangeWorkflowEngine  # Phase 6E (ADR-0020)
from changeflow.events import record_change_trigger_viewed  # Phase 6E (ADR-0020)
from changeflow.triggers import (  # Phase 6E (ADR-0020)
    ChangeTriggerExistsError,
    ChangeTriggerRegistry,
)
from changeflow.types import ChangeTrigger  # Phase 6E (ADR-0020)
from dashboard.collector import DashboardCollector
from dashboard.renderer import VIEWS as DASHBOARD_VIEWS
from metrics.collectors import MetricsCollector
from metrics.workspace import WorkspaceCollector
from orchestration.pipeline import execute_workflow as run_orchestration
from recovery.checkpoint import CheckpointStore
from recovery.service import RecoveryError, RecoveryService, TaskNotFoundError
from validation.engine import ValidationEngine
from validation.reports import render_checks
from validation.types import ValidationStatus
from workflows.definitions import get_builtin
from workflows.engine import (
    StepNotFoundError,
    StepNotReadyError,
    WorkflowAlreadyStartedError,
    WorkflowEngine,
    WorkflowEngineError,
    WorkflowExistsError,
    WorkflowNotFoundError,
    WorkflowRunNotFoundError,
    WorkflowStateError,
)
from workflows.store import WorkflowStore
from workflows.types import Workflow, WorkflowStep

from ai_factory_os.infrastructure.events.types import EventType
from ai_factory_os.infrastructure.git.client import GitClient
from ai_factory_os.infrastructure.git.service import GitChangeStore, GitService
from ai_factory_os.infrastructure.storage.loader import (
    load_project_definition,
    resolve_projects_root,
)
from ai_factory_os.infrastructure.storage.manager import (
    ProjectExistsError,
    ProjectNotFoundError,
    WorkspaceConfigError,
    WorkspaceExistsError,
    WorkspaceManager,
    WorkspaceNotFoundError,
)
from ai_factory_os.plugins.agents.registry import (
    AgentExistsError,
    AgentNotFoundError,
    AgentRegistry,
    SkillExistsError,
    SkillRegistry,
)
from ai_factory_os.plugins.agents.types import Agent, AgentStatus, Skill
from ai_factory_os.plugins.factories.loader import (
    ProjectLoadError,
    default_examples_dir,
    discover_projects,
    load_project,
)
from ai_factory_os.services.conversation.events import (
    record_understanding_viewed,  # Phase 7 (ADR-0021)
)
from ai_factory_os.services.conversation.service import (  # Phase 7 (ADR-0021)
    UnderstandingError,
    UnderstandingService,
)
from ai_factory_os.services.execution.catalog import RuntimeCatalog
from ai_factory_os.services.execution.dispatcher import (
    ExecutionDispatcherError,
)
from ai_factory_os.services.execution.runner import ExecutionNotFoundError, ExecutionRunnerError
from ai_factory_os.services.execution.runtime.adapters import BUILTIN_ADAPTERS
from ai_factory_os.services.execution.runtime.registry import (
    RuntimeExistsError,
    RuntimeNotFoundError,
    RuntimeRegistry,
)
from ai_factory_os.services.execution.runtime.store import (
    RuntimeStore,
    open_runtime_store,
)
from ai_factory_os.services.execution.runtime.types import (
    ExecutionRequest,
    ExecutionStatus,
    RuntimeInfo,
    RuntimeStatus,
)
from ai_factory_os.services.execution.service import ExecutionService
from ai_factory_os.services.execution.store import CatalogStore
from ai_factory_os.services.work.change.service import (  # Phase 6D (ADR-0019)
    ChangeService,
    ChangeStore,
)
from ai_factory_os.services.work.store import TaskExistsError, TaskStore
from ai_factory_os.services.work.types import Task, TaskStatus

from .context import FactoryContext

SOURCE = "cli"


class CliError(Exception):
    """命令级错误: 携带退出码 (cli-design §5: 1 一般错误 / 2 用法 / 3 验证失败 / 7 未找到)。"""

    def __init__(self, message: str, exit_code: int = 1):
        super().__init__(message)
        self.message = message
        self.exit_code = exit_code


def _parse_status(value: str | None) -> TaskStatus | None:
    if value is None:
        return None
    try:
        return TaskStatus.parse(value)
    except ValueError as exc:
        raise CliError(str(exc), exit_code=2) from exc


def _parse_agent_status(value: str | None) -> AgentStatus | None:
    if value is None:
        return None
    try:
        return AgentStatus.parse(value)
    except ValueError as exc:
        raise CliError(str(exc), exit_code=2) from exc


def _parse_csv(value: str | None) -> list[str]:
    """逗号分隔列表 → 去空串列表 (skills/capabilities 共用)。"""
    return [s.strip() for s in (value or "").split(",") if s.strip()]


# ------------------------------------------------------------------ factory init

def cmd_init(ctx: FactoryContext) -> dict:
    """初始化工厂: 幂等建目录骨架 + 事件库, 发 system.init。"""
    ctx.ensure_dirs()
    dirs = [d.name for d in ctx.subdirs()]
    with ctx.logger_scope() as logger:
        ev = logger.record(
            EventType.SYSTEM_INIT, source=SOURCE, action="init factory", result="OK",
            payload={"root": str(ctx.root), "db": str(ctx.db_path), "dirs": dirs},
        )
    return {
        "ok": True,
        "root": str(ctx.root),
        "db": str(ctx.db_path),
        "dirs": dirs,
        "event_seq": ev.seq,
    }


# ------------------------------------------------------------------ task 子命令

def cmd_task_create(ctx: FactoryContext, args: Any) -> dict:
    """factory task create — 定义任务, 发 task.created。"""
    task_id = args.id or ctx.open_task_store().next_id()
    task = Task(
        id=task_id,
        title=args.title,
        project=args.project or "default",
        type=args.type or "feature",
        owner=args.owner,
        workflow=args.workflow or "feature-delivery",
    )
    try:
        ctx.open_task_store().create(task)
    except TaskExistsError as exc:
        raise CliError(str(exc), exit_code=1) from exc
    with ctx.logger_scope() as logger:
        ev = logger.record(
            EventType.TASK_CREATED, source=SOURCE, project_id=task.project, task_id=task.id,
            stage=task.status.value.lower(), action="create task", result="OK",
            payload={"title": task.title, "type": task.type, "workflow": task.workflow, "owner": task.owner},
        )
    return {"ok": True, "task": task.to_dict(), "event_seq": ev.seq}


def cmd_task_list(ctx: FactoryContext, args: Any) -> dict:
    """factory task list — 任务列表 (可过滤), 发 task.viewed。

    ★ 2026-09-20（两套任务账本的**读侧归一**）: 原来只列【域账本】(tasks/<T-id>.json)
      ⇒ 实测同一句"任务": `kanban` 显示 14 条、这里显示 **0 条** —— 同一概念两个答案 ✗。
    现在两套都列、且**标签写清**（存储不合并 —— 两者语义不同）:
      · 台账任务（域, T-*）: 人工定义 / 带 workflow 的工厂任务
      · 开发任务（任务树的叶, PLAN-*-t-*）: 拆解产出、被调度执行的真实账本
    判据仍只一份（progress.leaf_rows ⇒ 与 kanban/status 同源）。
    """
    status = _parse_status(args.status)
    tasks = ctx.open_task_store().list(status=status, project=args.project)
    dev: list[dict[str, Any]] = []
    try:
        from ai_factory_os.services.work import progress as _prog

        dev = _prog.leaf_rows(ctx.root)
        if args.project:
            dev = [d for d in dev if str(args.project) in str(d.get("project") or "")]
        if status:
            want = str(getattr(status, "value", status)).lower()
            dev = [d for d in dev if str(d.get("status") or "").lower() == want]
    except Exception as exc:  # noqa: BLE001 — 失败安全, 但**必须可见**（禁静默: 曾把坏掉显示成"0 条"）
        import sys as _sys
        print(f"⚠ 任务树读取失败（列表会少掉'开发任务'那一部分）: {type(exc).__name__}",
              file=_sys.stderr)
    with ctx.logger_scope() as logger:
        ev = logger.record(
            EventType.TASK_VIEWED, source=SOURCE, project_id=args.project, action="list tasks",
            result="OK", payload={"count": len(tasks) + len(dev), "ledger": len(tasks),
                                  "dev": len(dev), "status": args.status, "project": args.project},
        )
    return {"ok": True, "count": len(tasks) + len(dev), "tasks": [t.to_dict() for t in tasks],
            "dev_tasks": dev, "event_seq": ev.seq}


def cmd_task_status(ctx: FactoryContext, args: Any) -> dict:
    """factory task status <id> — 任务详情 + 最近事件时间线, 发 task.viewed。"""
    store = ctx.open_task_store()
    task = store.get(args.task_id)
    if task is None:
        raise CliError(f"task not found: {args.task_id}", exit_code=7)
    with ctx.logger_scope() as logger:
        ev = logger.record(
            EventType.TASK_VIEWED, source=SOURCE, project_id=task.project, task_id=task.id,
            stage=task.status.value.lower(), action="show task", result="OK",
        )
        events = logger.store.query(task_id=task.id)
    timeline = [e.model_dump(mode="json") for e in events[-5:][::-1]]
    return {"ok": True, "task": task.to_dict(), "timeline": timeline, "event_seq": ev.seq}


def cmd_task_update(ctx: FactoryContext, args: Any) -> dict:
    """factory task update <id> --status S — 状态流转, 发 task.updated。"""
    new_status = _parse_status(args.status)
    assert new_status is not None
    store = ctx.open_task_store()
    old = store.get(args.task_id)
    if old is None:
        raise CliError(f"task not found: {args.task_id}", exit_code=7)
    task = store.update_status(args.task_id, new_status)
    with ctx.logger_scope() as logger:
        ev = logger.record(
            EventType.TASK_UPDATED, source=SOURCE, project_id=task.project, task_id=task.id,
            stage=task.status.value.lower(), action="update task status", result="OK",
            payload={"from": old.status.value, "to": task.status.value},
        )
    return {"ok": True, "task": task.to_dict(), "event_seq": ev.seq}


# ------------------------------------------------------------------ event 子命令

def cmd_event_logs(ctx: FactoryContext, args: Any) -> dict:
    """factory event logs — 事件日志查询 (倒序, 可过滤), 发 system.logs_viewed;
    --workspace → 跨项目事件时间线 (全量最近事件, 含 project 列), 发 workspace.events.viewed。

    workspace 时间线 = EventStore.recent 全量倒序 (跨项目, 不做 project 过滤),
    project_id 为空的事件 (全局/未归属) 原样展示 — 事件时间线的完整投影。
    """
    limit = args.limit or 20
    workspace = getattr(args, "workspace", False)
    with ctx.logger_scope() as logger:
        if workspace:
            events = logger.store.recent(limit)  # 跨项目: 按 seq 倒序
            ev = logger.record(
                EventType.WORKSPACE_EVENTS_VIEWED, source=SOURCE,
                action="view workspace timeline", result="OK",
                payload={"limit": limit, "count": len(events)},
            )
        else:
            events = logger.store.query(project_id=args.project, task_id=args.task)
            events = events[-limit:][::-1]
            ev = logger.record(
                EventType.SYSTEM_LOGS_VIEWED, source=SOURCE, action="view event logs", result="OK",
                payload={"limit": limit, "count": len(events), "project": args.project, "task": args.task},
            )
    return {
        "ok": True,
        "workspace": workspace,
        "count": len(events),
        "events": [e.model_dump(mode="json") for e in events],
        "event_seq": ev.seq,
    }


# ------------------------------------------------------------------ factory status

def cmd_status(ctx: FactoryContext, args: Any | None = None) -> dict:
    """factory status — 工厂总览 (Projects/Tasks/Agents/Events 计数), 发 system.status_viewed。

    ★ 全链路实跑踩到（卡点 1/5）: 原来 projects/tasks 只数【任务域】、agents 只数【事件里出现过的】,
      ⇒ 真实在跑（1 个项目 / 17 个叶 / 53 名员工）时 status 显示 0/0/0 —— 监控看不见执行。
    现在: 开发任务与项目取自**任务树**（`services/work/progress.py`: 执行的真实账本）,
      员工取自**舰队**（agents.json, 与 dashboard 同一份）; 任务域那份照旧单列（来源分开报, 不混）。
    """
    import json as _json

    from ai_factory_os.services.work import progress as _prog

    store = ctx.open_task_store()
    tasks = store.list()
    by_status = Counter(t.status.value for t in tasks)
    # ★ 2026-09-24（丙, Founder「全做」✓）: --project ⇒ 只看该项目
    #   （_prog.summary 本就支持 project_id ⇒ 直接过滤, 不另造口径 ✓）
    _proj_want = str(getattr(args, "project", "") or "") if args is not None else ""
    _pid_scope = resolve_project_id(ctx, _proj_want) if _proj_want else ""
    if _proj_want and not _pid_scope:
        raise CliError(f"project not found: {_proj_want}", exit_code=7)
    tree = _prog.summary(ctx.root, project_id=_pid_scope)  # ★ 开发任务（任务树; 可限定项目 ✓）
    fleet: list[str] = []
    _af = ctx.root / "agents" / "agents.json"
    if _af.is_file():
        try:
            _d = _json.loads(_af.read_text(encoding="utf-8"))
            _rows = _d if isinstance(_d, list) else list(_d.values())
            fleet = [str(r.get("name") or r.get("id") or "") for r in _rows if isinstance(r, dict)]
        except Exception:  # noqa: BLE001 — 读不到舰队不编（下面 agents_count=0 会显出来）
            fleet = []
    projects = sorted({t.project for t in tasks} | set(tree["projects"]))
    # ★ B4 修复(2026-11-21): 并入 **org 项目库**（`factory project list` 的真源）。
    #   原来只数 tasks ∪ 任务树 ⇒ 任务域为空时 status 报 0 个项目,
    #   而 dashboard/project list 读 org 报 2 个 ⇒ 同一事实两个数
    #   （实测 `projects: dashboard=2 ≠ status=0`，5 个 smoke 因此失败）。
    #   现在三处同源：org 项目库 ∪ 任务域 ∪ 任务树。
    try:
        from ai_factory_os.services.organization.projects import ProjectStore

        _org_ids = {str(p.id) for p in ProjectStore(ctx.root / "org").list_projects()}
        projects = sorted(set(projects) | _org_ids)
    except Exception:  # noqa: BLE001 — org 不可用 ⇒ 保持原口径（不引入新失败）
        pass
    if _pid_scope:                                   # ★ 只看该项目 ✓
        projects = [p for p in projects if str(p) == _pid_scope] or [_pid_scope]
    with ctx.logger_scope() as logger:
        all_events = logger.store.query()
        event_count = len(all_events)
        agents = sorted({e.agent_id for e in all_events if e.agent_id})
        ev = logger.record(
            EventType.SYSTEM_STATUS_VIEWED, source=SOURCE, action="factory status", result="OK",
            payload={
                "projects": projects,
                "tasks_total": len(tasks),
                "tasks_by_status": dict(by_status),
                "dev_tasks_leaves": tree["leaves"],
                "dev_tasks_done": tree["done"],
                "agents": agents,
                "fleet_total": len(fleet),
                "events_total": event_count,
            },
        )
    return {
        "ok": True,
        "root": str(ctx.root),
        "projects": projects,
        "projects_count": len(projects),
        "tasks_count": len(tasks),
        "tasks_by_status": dict(by_status),
        "dev_tasks": tree,
        "fleet": fleet,
        "fleet_count": len(fleet),
        "agents": agents,
        "agents_count": len(agents),
        "events_count": event_count,
        "event_seq": ev.seq,
    }


# ------------------------------------------------------------------ validate

def cmd_validate(ctx: FactoryContext, args: Any) -> dict:
    """factory validate <id> — 三层验证引擎 (L1 Factory / L2 Workflow / L3 Artifact Hook)。

    流程 (铁律): validation.started → rule.started → rule.completed → validation.completed;
    失败追加 validation.failed。所有验证行为经 EventLogger。
    退出码 (cli-design §5): 0 通过 / 3 验证失败 / 7 任务不存在 / 1 规则内部错误。
    """
    expect_status = _parse_status(args.expect_status)
    level = args.level or "L2"
    store = ctx.open_task_store()
    with ctx.logger_scope() as logger:
        engine = ValidationEngine(task_store=store, logger=logger, source=SOURCE)
        report = engine.validate(args.task_id, level=level, expect_status=expect_status)

    if not report.task_found:
        exit_code = 7   # 未找到 (cli-design §5) 优先于验证失败
    elif report.result is ValidationStatus.FAIL:
        exit_code = 3   # 验证失败
    elif report.result is ValidationStatus.ERROR:
        exit_code = 1   # 规则内部错误 → 一般错误
    else:
        exit_code = 0
    return {
        "ok": report.passed,
        "task_id": report.task_id,
        "level": report.level,
        "result": report.result.value,
        "checks": render_checks(report.results),
        "reason": report.reason,
        "exit_code": exit_code,
        "report": report.model_dump(mode="json"),
        "report_text": report.to_text(),
    }


# ------------------------------------------------------------------ agent 子命令

def cmd_agent_add(ctx: FactoryContext, args: Any) -> dict:
    """factory agent add — 注册 Agent, 发 agent.registered。"""
    agent = Agent(
        id=args.id,
        name=args.name or args.id,
        role=args.role,
        description=args.description or "",
        skills=_parse_csv(args.skills),
    )
    with ctx.logger_scope() as logger:
        registry = AgentRegistry(ctx.open_agent_store(), logger=logger)
        try:
            agent, ev = registry.register(agent)
        except AgentExistsError as exc:
            raise CliError(str(exc), exit_code=1) from exc
    return {"ok": True, "agent": agent.to_dict(), "event_seq": ev.seq if ev else None}


def cmd_agent_list(ctx: FactoryContext, args: Any) -> dict:
    """factory agent list — Agent 列表 (可过滤), 发 agent.viewed。"""
    status = _parse_agent_status(args.status)
    with ctx.logger_scope() as logger:
        registry = AgentRegistry(ctx.open_agent_store(), logger=logger)
        agents = registry.list(status=status, role=args.role, skill=args.skill)
        ev = logger.record(
            EventType.AGENT_VIEWED, source=SOURCE, action="list agents", result="OK",
            payload={"count": len(agents), "status": args.status, "role": args.role, "skill": args.skill},
        )
    return {
        "ok": True, "count": len(agents),
        "agents": [a.to_dict() for a in agents], "event_seq": ev.seq,
    }


# ------------------------------------------------------------------ agent assignment 子命令

def _open_assignment_store(ctx: FactoryContext) -> AssignmentStore:
    """装配 AssignmentStore (路径 = <root>/assignments, 目录由 store 首次原子写自动创建,
    同 runtime 模式 ADR-0006 决策 5 — 不依赖 context.py 骨架)。"""
    return AssignmentStore(ctx.root / "assignments")


def _parse_assignment_status(value: str | None) -> AssignmentStatus | None:
    if value is None:
        return None
    try:
        return AssignmentStatus.parse(value)
    except ValueError as exc:
        raise CliError(str(exc), exit_code=2) from exc


def _assignment_cli_error(exc: Exception) -> CliError:
    """assignment 域异常 → CliError (cli-design §5: 7 未找到 / 1 状态冲突或不可用)。"""
    if isinstance(exc, (AssignmentNotFoundError, AgentNotFoundError)):
        return CliError(str(exc), exit_code=7)
    return CliError(str(exc), exit_code=1)


def _resolve_step(ctx: FactoryContext, task_id: str, step_id: str):
    """解析任务关联工作流中的步骤定义 (task.workflow → 定义 → 步骤), 供分配匹配。"""
    task = ctx.open_task_store().get(task_id)
    if task is None:
        raise CliError(f"task not found: {task_id}", exit_code=7)
    workflow_id = task.workflow
    if not workflow_id:
        raise CliError(f"task has no workflow: {task_id}", exit_code=7)
    engine = WorkflowEngine(WorkflowStore(ctx.workflows_dir), task_store=ctx.open_task_store())
    workflow = engine.get_workflow(workflow_id)
    if workflow is None:
        raise CliError(
            f"workflow not registered: {workflow_id!r} (task {task_id}; "
            f"run 'factory workflow add' first)",
            exit_code=7,
        )
    for step in workflow.steps:
        if step.id == step_id:
            return step
    raise CliError(f"step not found: {step_id!r} in workflow {workflow_id!r}", exit_code=7)


def cmd_agent_assign(ctx: FactoryContext, args: Any) -> dict:
    """factory agent assign --task T-001 --step development [--agent A-001]
    — 分配 Agent (自动匹配或显式指定), 发 agent.assignment.created (+ Agent→WORKING)。

    退出码: 7 任务/工作流/步骤/Agent 未找到; 1 无可用 Agent / Agent 不可用 / 执行不存在。
    """
    if not args.step and not args.agent:
        raise CliError("assign requires --step or --agent", exit_code=2)
    task = ctx.open_task_store().get(args.task)
    if task is None:
        raise CliError(f"task not found: {args.task}", exit_code=7)
    step = None
    workflow_id = task.workflow
    if args.step:
        step = _resolve_step(ctx, args.task, args.step)
    with ctx.logger_scope() as logger:
        allocator = AgentAllocator(
            _open_assignment_store(ctx),
            AgentRegistry(ctx.open_agent_store(), logger=logger),
            logger=logger,
            runtime_store=_open_runtime_store(ctx),
        )
        try:
            assignment, ev = allocator.assign(
                args.task, step=step, agent_id=args.agent, workflow_id=workflow_id,
                execution_id=args.execution,
            )
        except (AgentAllocatorError, AgentNotFoundError) as exc:
            raise _assignment_cli_error(exc) from exc
        agent = AgentRegistry(ctx.open_agent_store(), logger=logger).get(assignment.agent_id)
    return {
        "ok": True,
        "assignment": assignment.to_dict(),
        "agent": agent.to_dict() if agent is not None else None,
        "event_seq": ev.seq if ev else None,
    }


def cmd_agent_assignments(ctx: FactoryContext, args: Any) -> dict:
    """factory agent assignments — Assignment 列表 (可过滤), 发 agent.assignment.viewed。"""
    status = _parse_assignment_status(args.status)
    with ctx.logger_scope() as logger:
        allocator = AgentAllocator(_open_assignment_store(ctx), AgentRegistry(ctx.open_agent_store()))
        assignments = allocator.list(task_id=args.task, agent_id=args.agent, status=status)
        ev = logger.record(
            EventType.ASSIGNMENT_VIEWED, source=SOURCE, task_id=args.task,
            action="list assignments", result="OK",
            payload={"count": len(assignments), "task": args.task, "agent": args.agent,
                     "status": args.status},
        )
    return {
        "ok": True, "count": len(assignments),
        "assignments": [a.to_dict() for a in assignments], "event_seq": ev.seq,
    }


def cmd_agent_release(ctx: FactoryContext, args: Any) -> dict:
    """factory agent release ASSIGNMENT_ID — 解除分配, Agent 回 AVAILABLE, 发 agent.released。"""
    with ctx.logger_scope() as logger:
        allocator = AgentAllocator(
            _open_assignment_store(ctx),
            AgentRegistry(ctx.open_agent_store(), logger=logger),
            logger=logger,
        )
        try:
            assignment, ev = allocator.release(args.assignment_id)
        except AgentAllocatorError as exc:
            raise _assignment_cli_error(exc) from exc
    return {
        "ok": True,
        "assignment": assignment.to_dict(),
        "agent_id": assignment.agent_id,
        "event_seq": ev.seq if ev else None,
    }


# ------------------------------------------------------------------ skill 子命令

def cmd_skill_add(ctx: FactoryContext, args: Any) -> dict:
    """factory skill add — 注册 Skill (能力目录), 发 skill.registered。"""
    skill = Skill(
        id=args.id,
        name=args.name or args.id,
        category=args.category or "general",
        description=args.description or "",
        capabilities=_parse_csv(args.capabilities),
        version=args.version or "1.0.0",
    )
    with ctx.logger_scope() as logger:
        registry = SkillRegistry(ctx.open_skill_store(), logger=logger)
        try:
            skill, ev = registry.register(skill)
        except SkillExistsError as exc:
            raise CliError(str(exc), exit_code=1) from exc
    return {"ok": True, "skill": skill.to_dict(), "event_seq": ev.seq if ev else None}


def cmd_skill_list(ctx: FactoryContext, args: Any) -> dict:
    """factory skill list — Skill 列表 (可过滤), 发 skill.viewed。"""
    with ctx.logger_scope() as logger:
        registry = SkillRegistry(ctx.open_skill_store(), logger=logger)
        skills = registry.list(category=args.category)
        ev = logger.record(
            EventType.SKILL_VIEWED, source=SOURCE, action="list skills", result="OK",
            payload={"count": len(skills), "category": args.category},
        )
    return {
        "ok": True, "count": len(skills),
        "skills": [s.to_dict() for s in skills], "event_seq": ev.seq,
    }


# ------------------------------------------------------------------ workflow 子命令

def _open_workflow_engine(ctx: FactoryContext, logger) -> WorkflowEngine:
    """装配 WorkflowEngine (store 路径 = <root>/workflows/workflows.json, 不经 context.py)。"""
    return WorkflowEngine(
        WorkflowStore(ctx.workflows_dir),
        task_store=ctx.open_task_store(),
        logger=logger,
    )


def _wf_cli_error(exc: WorkflowEngineError) -> CliError:
    """engine 异常 → CliError (cli-design §5: 7 未找到 / 1 一般错误 / 2 用法)。"""
    if isinstance(exc, (WorkflowRunNotFoundError, WorkflowNotFoundError)):
        return CliError(str(exc), exit_code=7)
    if isinstance(exc, (WorkflowExistsError, WorkflowAlreadyStartedError,
                        WorkflowStateError, StepNotFoundError, StepNotReadyError)):
        return CliError(str(exc), exit_code=1)
    return CliError(str(exc), exit_code=1)


def cmd_workflow_list(ctx: FactoryContext, args: Any) -> dict:
    """factory workflow list — 工作流定义列表, 发 workflow.viewed。"""
    with ctx.logger_scope() as logger:
        engine = _open_workflow_engine(ctx, logger)
        workflows = engine.list_workflows()
        ev = logger.record(
            EventType.WORKFLOW_VIEWED, source=SOURCE, action="list workflows", result="OK",
            payload={"count": len(workflows)},
        )
    return {
        "ok": True, "count": len(workflows),
        "workflows": [w.to_dict() for w in workflows], "event_seq": ev.seq,
    }


def cmd_workflow_add(ctx: FactoryContext, args: Any) -> dict:
    """factory workflow add — 注册工作流定义 (--steps 自定义或内置定义), 发 workflow.created。"""
    if args.steps:
        names = _parse_csv(args.steps)
        if not names:
            raise CliError("--steps requires at least one step", exit_code=2)
        steps = [
            WorkflowStep(id=s, name=s, order=i + 1) for i, s in enumerate(names)
        ]
        workflow = Workflow(
            id=args.id, name=args.name or args.id,
            description=args.description or "", steps=steps,
        )
    else:
        builtin = get_builtin(args.id)
        if builtin is None:
            raise CliError(
                f"no builtin workflow: {args.id} (pass --steps a,b,c to define custom)",
                exit_code=2,
            )
        workflow = Workflow(
            id=args.id, name=args.name or builtin.name,
            description=args.description or builtin.description,
            steps=builtin.steps,
        )
    with ctx.logger_scope() as logger:
        engine = _open_workflow_engine(ctx, logger)
        try:
            wf, ev = engine.create_workflow(workflow)
        except WorkflowExistsError as exc:
            raise _wf_cli_error(exc) from exc
    return {"ok": True, "workflow": wf.to_dict(), "event_seq": ev.seq if ev else None}


def cmd_workflow_run(ctx: FactoryContext, args: Any) -> dict:
    """factory workflow run TASK_ID [--auto] — 启动任务对应工作流 (发 workflow.started);
    --auto 自动执行完整链路 (Workflow→Matcher→Allocator→Execution→Runner→推进),
    发 orchestration.* 事件; 失败 → Workflow FAILED (无半完成状态)。"""
    if getattr(args, "auto", False):
        return _cmd_workflow_run_auto(ctx, args)
    with ctx.logger_scope() as logger:
        engine = _open_workflow_engine(ctx, logger)
        try:
            run, ev = engine.start_workflow(args.task_id)
        except WorkflowEngineError as exc:
            raise _wf_cli_error(exc) from exc
    return {
        "ok": True,
        "task_id": args.task_id,
        "run": run.to_dict(),
        "workflow": {"id": run.workflow_id, "name": run.workflow_name},
        "current_step": run.current_step,
        "event_seq": ev.seq if ev else None,
    }


def _record_workflow_experience(ctx: FactoryContext, args: Any, run: Any) -> None:
    """把一次 workflow run 的结果记成**workflow 域**的经验（Failed-safe ✓）。

    ★ 2026-09-22（Founder 点单第 6 件: 学习自治扩展到其它域）:
      `ExperienceDomain` 六域（provider/agent/skill/workflow/project/decision）**早就声明了** ✓,
      但真实链路里只有执行内核写 `subject_type="agent"`（写死的 ✗）
      ⇒ workflow 跑完一条经验都不落 ⇒ "学习自治"对工作流域等于没有 ✗
      这里补 workflow 域的收尾钩子（与执行内核同款: 失败安全, 学习故障不阻断 ✓）。
    """
    try:
        with ctx.logger_scope() as logger:
            analyzer = _open_experience_analyzer(ctx, logger)
            if analyzer is None:
                return
            steps = list(getattr(run, "step_states", []) or [])
            failed = [s for s in steps if str(getattr(s, "result", "")) == "FAILED"
                      or str(getattr(s, "status", "")) == "FAILED"]
            done = [s for s in steps if str(getattr(s, "status", "")) == "COMPLETED"]
            _ok = bool(steps) and not failed and len(done) == len(steps)
            analyzer.record_experience(
                subject_id=str(getattr(run, "workflow_id", "") or "workflow"),
                subject_type="workflow",                       # ★ 关键: 不再一律 agent ✗
                task_type=str(getattr(args, "task_id", "") or "orchestration")[:60],
                capability=[],
                result="success" if _ok else "failure",
                score=1.0 if _ok else 0.5,
                evidence=[str(getattr(run, "run_id", "") or "")],
            )
    except Exception:  # noqa: BLE001 — 学习故障不阻断执行 ✓
        pass


def _cmd_workflow_run_auto(ctx: FactoryContext, args: Any) -> dict:
    """workflow run --auto: 完整自动执行链路 (经 orchestration.pipeline 单一组合根)。

    输出 Workflow/Step/Agent/Runtime/Result (phase4c2-status §3 CLI)。
    退出码: 0 COMPLETED; 7 任务未找到; 1 执行失败 (无 Agent/无 Runtime/执行 FAILED/
    前置错误 → Workflow FAILED 或编排失败)。

    Phase 8B-1 Provider 集成 (ADR-0023, 可选注入): 装配 execute_workflow 时经
    context 传递 provider 选择 (Executor 注入模式, Phase 6E) — 项目配置选中
    provider 时, adapters 参数注入 ProviderCarrierAdapter 载波映射 (引擎创建的
    每次执行在派发点注入 input.provider_id + 发 provider.* 事件); 无 provider
    配置 → adapters=None → 既有 --auto 行为逐位不变。
    """
    task = ctx.open_task_store().get(args.task_id)
    if task is None:
        raise CliError(f"task not found: {args.task_id}", exit_code=7)
    with ctx.logger_scope() as logger:
        # ★ 2026-11-22（F1）: 收敛到统一路由，ProviderSelector 不再独立决策。
        _decision = _route_for_task(ctx, task=task)
        provider_context = _provider_context_from_decision(_decision)
        outcome = run_orchestration(
            args.task_id,
            workflow_store=WorkflowStore(ctx.workflows_dir),
            task_store=ctx.open_task_store(),
            agent_store=ctx.open_agent_store(),
            assignment_store=_open_assignment_store(ctx),
            runtime_store=_open_runtime_store(ctx),
            logger=logger,
            adapters=(
                _provider_carrier_adapters(ctx, provider_context, logger)
                if provider_context is not None else None
            ),
        )
    data = {
        "ok": outcome.ok,
        "auto": True,
        "task_id": args.task_id,
        "workflow": {
            "id": outcome.workflow_id,
            "name": outcome.run.workflow_name if outcome.run is not None else None,
        },
        "run_id": outcome.run_id,
        "status": outcome.status.value,
        "steps": [s.to_dict() for s in outcome.steps],
        "error": outcome.error,
        "events": [e.type.value for e in outcome.events],
        "event_seq": outcome.events[-1].seq if outcome.events else None,
    }
    if outcome.run is not None:
        data["run"] = outcome.run.to_dict()
    if not outcome.ok:
        data["exit_code"] = 1  # 执行失败: workflow 未能 COMPLETED (cli-design §5: 1 一般错误)
    return data


def cmd_workflow_status(ctx: FactoryContext, args: Any) -> dict:
    """factory workflow status TASK_ID — 步骤进度 (✓/▶/○/✘), 发 workflow.viewed。"""
    with ctx.logger_scope() as logger:
        engine = _open_workflow_engine(ctx, logger)
        run = engine.status(args.task_id)
        if run is None:
            task = ctx.open_task_store().get(args.task_id)
            if task is None:
                raise CliError(f"task not found: {args.task_id}", exit_code=7)
            raise CliError(
                f"task has no workflow run: {args.task_id} "
                f"(run 'factory workflow run {args.task_id}' first)",
                exit_code=1,
            )
        ev = logger.record(
            EventType.WORKFLOW_VIEWED, source=SOURCE, task_id=args.task_id,
            stage=run.status.value.lower(), action="show workflow status", result="OK",
            payload={"workflow_id": run.workflow_id, "run_id": run.run_id},
        )
    symbols = {  # ✓ 完成 / ▶ 当前 / ○ 待办 / ✘ 失败
        "COMPLETED": "✓", "RUNNING": "▶", "PENDING": "○", "FAILED": "✘",
    }
    steps = [
        {
            "step_id": st.step_id,
            "status": st.status.value,
            "symbol": symbols.get(st.status.value, "?"),
        }
        for st in run.step_states
    ]
    # current_step 为 PENDING 时标记 ▶ (run 启动后第一步尚未 start_step, 仍属"当前待办")
    for st in steps:
        if st["status"] == "PENDING" and st["step_id"] == run.current_step:
            st["symbol"] = "▶"
    _record_workflow_experience(ctx, args, run)   # ★ workflow 域经验（失败安全 ✓）
    return {
        "ok": True,
        "task_id": args.task_id,
        "run": run.to_dict(),
        "steps": steps,
        "event_seq": ev.seq,
    }


# ------------------------------------------------------------------ runtime 子命令

def _open_runtime_store(ctx: FactoryContext) -> RuntimeStore:
    """装配 RuntimeStore —— ★ 已改为复用 src 的唯一点 `open_runtime_store`。

    历史: 本函数原先是"CLI 侧的独立装配"（`RuntimeStore(ctx.root / "runtimes")`）,
    而其它 6 处（pump/舰队/自愈）各自裸 new 且写错目录名（`runtime` 少一个 s）
    ⇒ 三个能力静默失效。2026-09-19 统一: 装配点下移到
    `services/execution/runtime/store.py::open_runtime_store`, 此处只做转调。
    保留本函数名是为了不动 14 处调用点（改的是定义, 不是每个调用者）。
    """
    return open_runtime_store(ctx.root)


def _parse_runtime_status(value: str | None) -> RuntimeStatus | None:
    if value is None:
        return None
    try:
        return RuntimeStatus.parse(value)
    except ValueError as exc:
        raise CliError(str(exc), exit_code=2) from exc


def cmd_runtime_add(ctx: FactoryContext, args: Any) -> dict:
    """factory runtime add — 注册 Runtime 身份, 发 runtime.registered。"""
    runtime = RuntimeInfo(
        id=args.id,
        name=args.name or args.id,
        type=args.type,
        description=args.description or "",
    )
    with ctx.logger_scope() as logger:
        registry = RuntimeRegistry(_open_runtime_store(ctx), logger=logger)
        try:
            runtime, ev = registry.register(runtime)
        except RuntimeExistsError as exc:
            raise CliError(str(exc), exit_code=1) from exc
    return {"ok": True, "runtime": runtime.to_dict(), "event_seq": ev.seq if ev else None}


def cmd_runtime_list(ctx: FactoryContext, args: Any) -> dict:
    """factory runtime list — Runtime 列表 (可过滤), 发 runtime.viewed。"""
    status = _parse_runtime_status(args.status)
    with ctx.logger_scope() as logger:
        registry = RuntimeRegistry(_open_runtime_store(ctx), logger=logger)
        runtimes = registry.list(status=status)
        ev = logger.record(
            EventType.RUNTIME_VIEWED, source=SOURCE, action="list runtimes", result="OK",
            payload={"count": len(runtimes), "status": args.status},
        )
    return {
        "ok": True, "count": len(runtimes),
        "runtimes": [r.to_dict() for r in runtimes], "event_seq": ev.seq,
    }


SMOKE_INSTRUCTION = "Reply with exactly: OK"  # runtime test 默认冒烟指令 (最小 Hermes 调用)


def cmd_runtime_test(ctx: FactoryContext, args: Any) -> dict:
    """factory runtime test <runtime_id> — smoke test: 构造最小 execution →
    内置 Adapter.execute → 输出 Runtime/Status (SUCCESS/FAILED), 发 runtime.viewed。

    前置 (ADR-0007 决策 3): runtime 身份须已注册 (registry 是派发解析的唯一事实源);
    已注册但无 Adapter 实现 → 配置缺口 (rc 1, 同 cmd_execution_run 契约)。
    退出码: 0 smoke SUCCESS / 1 smoke FAILED (runtime 不健康) 或配置缺口 /
    7 runtime 未注册。
    副作用边界: smoke 为临时执行 — 不落库 (runtimes.json 无 executions/results 残留)、
    Adapter 不写 Event (ADR-0006 解耦铁律); 本命令仅发 runtime.viewed 审计事件
    (ADR-0002: 所有 CLI 行为必须产生 Event)。
    """
    with ctx.logger_scope() as logger:
        registry = RuntimeRegistry(_open_runtime_store(ctx), logger=logger)
        runtime = registry.get(args.runtime_id)
        if runtime is None:
            raise CliError(f"runtime not found: {args.runtime_id}", exit_code=7)
        adapter = BUILTIN_ADAPTERS.get(args.runtime_id)
        if adapter is None:
            raise CliError(
                f"no adapter implementation for runtime: {args.runtime_id} "
                f"(registered but not built-in)",
                exit_code=1,
            )
        request = ExecutionRequest(
            id=f"EX-SMOKE-{args.runtime_id}",
            task_id="SMOKE",
            runtime_id=args.runtime_id,
            input={"instruction": args.instruction or SMOKE_INSTRUCTION},
        )
        result = adapter.execute(request)
        ev = logger.record(
            EventType.RUNTIME_VIEWED, source=SOURCE, task_id=request.task_id,
            stage=runtime.status.value.lower(), action="test runtime", result="OK",
            payload={
                "runtime_id": args.runtime_id,
                "execution_id": request.id,
                "smoke_status": result.status.value,
                "error": result.error,
            },
        )
    data = {
        "ok": result.status is ExecutionStatus.SUCCESS,
        "runtime": args.runtime_id,
        "status": result.status.value,
        "execution_id": request.id,
        "result": result.to_dict(),
        "event_seq": ev.seq,
    }
    if result.status is not ExecutionStatus.SUCCESS:
        data["exit_code"] = 1  # smoke FAILED = runtime 不健康 → rc 1
    return data


# ------------------------------------------------------------------ runtime catalog 子命令 (Phase 5A.1, ADR-0014)

def _open_catalog_store(ctx: FactoryContext) -> CatalogStore:
    """装配 CatalogStore (路径 = <root>/runtimes/catalog.json — 与实例库
    runtimes.json 独立文件, phase5a1-status.md 注意; 目录由首次原子写自动创建)。"""
    return CatalogStore(ctx.root / "runtimes")


def cmd_runtime_catalog_list(ctx: FactoryContext, args: Any) -> dict:
    """factory runtime catalog list — 能力目录列表 (默认定义基线 + 注册定义,
    只读), 发 runtime.catalog.viewed。"""
    with ctx.logger_scope() as logger:
        catalog = RuntimeCatalog(_open_catalog_store(ctx), logger=logger)
        definitions = catalog.list(type=args.type)
        ev = logger.record(
            EventType.RUNTIME_CATALOG_VIEWED, source=SOURCE,
            action="list runtime catalog", result="OK",
            payload={"count": len(definitions), "type": args.type},
        )
    return {
        "ok": True, "count": len(definitions),
        "definitions": [d.to_dict() for d in definitions], "event_seq": ev.seq,
    }


def cmd_runtime_catalog_show(ctx: FactoryContext, args: Any) -> dict:
    """factory runtime catalog show <id> — 定义详情 (默认定义或已注册定义, 只读),
    发 runtime.catalog.viewed; 未找到 → 退出码 7。"""
    with ctx.logger_scope() as logger:
        catalog = RuntimeCatalog(_open_catalog_store(ctx), logger=logger)
        definition = catalog.get(args.definition_id)
        if definition is None:
            raise CliError(
                f"runtime definition not found: {args.definition_id}", exit_code=7
            )
        ev = logger.record(
            EventType.RUNTIME_CATALOG_VIEWED, source=SOURCE,
            action="show runtime definition", result="OK",
            payload={
                "definition_id": definition.id,
                "type": definition.type,
                "version": definition.version,
                "status": definition.status.value,
            },
        )
    return {"ok": True, "definition": definition.to_dict(), "event_seq": ev.seq}


# ------------------------------------------------------------------ provider 子命令 (Phase 8A, ADR-0022 / 8B-2, ADR-0024)

PROVIDER_SMOKE_INSTRUCTION = "Reply with exactly: OK"  # provider test 默认冒烟提示词


def _open_provider_store(ctx: FactoryContext):
    """装配 ProviderStore (路径 = <root>/providers/catalog.json — 独立数据空间,
    与 runtime catalog (runtimes/catalog.json) / 实例库 (runtimes/runtimes.json)
    完全分离; 目录由首次原子写自动创建)。

    延迟导入 providers.store: 删除 providers 不影响本模块加载 (Removal Isolation
    — 核心命令不依赖 Provider 层, phase8a-status.md 冻结约束)。
    """
    from providers.store import ProviderStore

    return ProviderStore(ctx.root / "providers")


def _open_provider_usage_store(ctx: FactoryContext):
    """装配 UsageStore (路径 = <root>/providers/usage.json — 独立数据空间,
    与 Provider 定义 catalog.json 同目录不同文件, phase8b2-plan.md §7)。

    延迟导入 providers.usage: 删除 providers 不影响本模块加载 (Removal Isolation)。
    """
    from providers.usage import UsageStore

    return UsageStore(ctx.root / "providers")


def _parse_provider_status(value: str | None):
    if value is None:
        return None
    from providers.types import ProviderStatus

    try:
        return ProviderStatus.parse(value)
    except ValueError as exc:
        raise CliError(str(exc), exit_code=2) from exc


def _control_plane_providers(ctx: FactoryContext) -> list[dict[str, Any]]:
    """读**真实生效**的 provider 配置（`<root>/providers.json`，即 chat/run 用的那一套）。

    ★ P0 根因: 系统里有两套互不相通的 provider 配置 ——
      A) `<root>/providers.json` (LLMControlPlane) —— `factory provider add` 写这里，
         chat / 执行 / 流式全部读这里 ⇒ **这才是生效的那套**；
      B) `<root>/providers/catalog.json` (ProviderStore) —— `provider list/show/test` 读这里，
         只有内置的 hermes ⇒ **用户配完 deepseek 后 list 仍看不到**，以为没配上。
    本函数把 A 摊平成 list 的展示行，供 `provider list` 合并输出（不新建第三套存储）。
    """
    out: list[dict[str, Any]] = []
    try:
        from ai_factory_os.infrastructure.llm.providers.control_plane import LLMControlPlane

        plane = LLMControlPlane(ctx.root / "providers.json")
        selected = plane.selected_provider_id()
        for p in plane.list_providers():
            out.append({
                "id": p.id,
                "name": str((p.metadata or {}).get("display") or p.id),
                "type": "llm",
                "capabilities": ["chat", "generation"],
                "models": list(p.models or []),
                "version": "",
                "status": "ACTIVE" if p.enabled else "DISABLED",
                "enabled": bool(p.enabled),
                "base_url": p.base_url or "",
                "api_key_ref": p.api_key_ref or "",
                "default": (selected == p.id),
                "source": "providers.json",
            })
    except Exception:  # noqa: BLE001 — 控制面不可用不影响旧的目录视图
        return []
    return out


def cmd_provider_list(ctx: FactoryContext, args: Any) -> dict:
    """factory provider list — Provider 目录列表 (真实生效配置 + 内置目录, 可过滤),
    发 provider.viewed; 结果含 default 标记。"""
    from ai_factory_os.infrastructure.llm.providers.registry import ProviderRegistry

    status = _parse_provider_status(args.status)
    with ctx.logger_scope() as logger:
        registry = ProviderRegistry(_open_provider_store(ctx), logger=logger)
        providers = registry.list(type=args.type, status=status)
        default = registry.default()
        default_id = default.id if default is not None else None
        # ★ P0 修复: 合并「真实生效的 providers.json」——否则用户配了也看不见
        live = _control_plane_providers(ctx)
        live_ids = {r["id"] for r in live}
        rows = live + [
            p.to_dict() for p in providers
            if str(getattr(p, "id", "")) not in live_ids
        ]
        # ★ 权威: providers.json 的 selected_provider_id（chat/执行真正用的那个）
        try:
            from ai_factory_os.infrastructure.llm.providers.control_plane import LLMControlPlane

            _sel = LLMControlPlane(ctx.root / "providers.json").selected_provider_id()
        except Exception:  # noqa: BLE001
            _sel = None
        if _sel:
            for r0 in rows:
                r0["default"] = (r0.get("id") == _sel)
            default_id = _sel
        elif any(r.get("default") for r in live):
            default_id = next(r["id"] for r in live if r.get("default"))
        ev = logger.record(
            EventType.PROVIDER_VIEWED, source=SOURCE, action="list providers", result="OK",
            payload={"count": len(rows), "type": args.type,
                     "status": args.status, "default": default_id,
                     "live": len(live)},
        )
    return {
        "ok": True, "count": len(rows),
        "providers": rows,
        "default": default_id, "event_seq": ev.seq,
        "hint": "" if live else "还没有可用 LLM provider —— 运行 `factory provider add` 配置一个",
    }


def cmd_provider_show(ctx: FactoryContext, args: Any) -> dict:
    """factory provider show <id> — Provider 定义详情 (默认定义或已注册定义, 只读),
    发 provider.viewed; 未找到 → 退出码 7。"""
    from ai_factory_os.infrastructure.llm.providers.registry import ProviderRegistry

    with ctx.logger_scope() as logger:
        registry = ProviderRegistry(_open_provider_store(ctx), logger=logger)
        definition = registry.get(args.provider_id)
        if definition is None:
            raise CliError(f"provider not found: {args.provider_id}", exit_code=7)
        default = registry.default()
        is_default = default is not None and default.id == definition.id
        ev = logger.record(
            EventType.PROVIDER_VIEWED, source=SOURCE, action="show provider", result="OK",
            payload={
                "provider_id": definition.id,
                "type": definition.type,
                "version": definition.version,
                "status": definition.status.value,
                "default": is_default,
            },
        )
    return {
        "ok": True, "provider": definition.to_dict(),
        "default": is_default, "event_seq": ev.seq,
    }


def cmd_provider_test(ctx: FactoryContext, args: Any) -> dict:
    """factory provider test <id> — smoke test: 最小生成调用 (adapter.generate),
    发 provider.selected → provider.execution.started → completed|failed →
    provider.viewed。

    前置: provider 定义须在目录合并视图中 (默认 hermes 常驻; 自定义经注册);
    已注册但无内置实现 → 配置缺口 rc 1 (同 cmd_runtime_test 契约)。
    退出码: 0 smoke SUCCESS / 1 smoke FAILED (provider 不健康) 或配置缺口 /
    7 provider 未找到。
    副作用边界: smoke 为临时调用 — 不落任何 Provider 状态 (目录零残留);
    Adapter 不写 Event (ADR-0006 解耦铁律); 本命令的事件全部经 EventLogger
    (ADR-0002: 所有 CLI 行为必须产生 Event)。
    """
    from providers.adapters import BUILTIN_PROVIDER_ADAPTERS
    from providers.types import ProviderRequest, ProviderResponse

    from ai_factory_os.infrastructure.llm.providers.registry import ProviderRegistry

    # ★ P0 修复: 先看**真实生效**的 providers.json（provider add 配的那套）。
    #   原实现只查 providers/catalog.json（内置 hermes）⇒ 用户配完 deepseek
    #   再 test 会得到 "provider not found: deepseek"（配置明明刚成功）。
    #   生效配置优先；命中则走真实 HTTP 冒烟（复用 streaming.stream_chat，与 chat 同一条路）。
    try:
        from ai_factory_os.infrastructure.llm.providers import streaming as _streaming

        _live = _streaming.resolve_direct_provider(ctx.root, args.provider_id)
    except Exception:  # noqa: BLE001 — 控制面不可用 ⇒ 回落旧目录
        _streaming = None  # type: ignore[assignment]
        _live = {}
    if _live and _streaming is not None:
        model = args.model or _live.get("model") or ""
        prompt = args.prompt or PROVIDER_SMOKE_INSTRUCTION
        with ctx.logger_scope() as logger:
            logger.record(
                EventType.PROVIDER_SELECTED, source=SOURCE, stage="selected",
                action="select provider", result="OK",
                payload={"provider_id": args.provider_id, "model": model,
                         "source": "providers.json"},
            )
            logger.record(
                EventType.PROVIDER_EXECUTION_STARTED, source=SOURCE, stage="running",
                action="execute provider", result="OK",
                payload={"provider_id": args.provider_id, "model": model},
            )
            ok, err, text = True, "", ""
            try:
                r = _streaming.stream_chat(
                    ctx.root, [{"role": "user", "content": prompt}],
                    provider_id=args.provider_id,
                )
                ok = bool(r.get("ok"))
                err = str(r.get("error") or "")
                text = str(r.get("content") or "")[:200]
            except Exception as exc:  # noqa: BLE001 — 稳定响应
                ok, err = False, f"{type(exc).__name__}: {exc}"
            if ok:
                logger.record(
                    EventType.PROVIDER_EXECUTION_COMPLETED, source=SOURCE, stage="completed",
                    action="execute provider", result="OK",
                    payload={"provider_id": args.provider_id, "model": model},
                )
            else:
                logger.record(
                    EventType.PROVIDER_EXECUTION_FAILED, source=SOURCE, stage="failed",
                    action="execute provider", result="ERROR",
                    payload={"provider_id": args.provider_id, "model": model, "error": err},
                )
            ev = logger.record(
                EventType.PROVIDER_VIEWED, source=SOURCE, action="test provider", result="OK",
                payload={"provider_id": args.provider_id, "ok": ok},
            )
        if not ok:
            raise CliError(
                f"provider 冒烟失败: {args.provider_id} — {err}\n"
                f"  常见原因: key 无效(401) / base_url 不对 / 模型名不存在 / 网络不通",
                exit_code=1,
            )
        return {
            "ok": True, "provider": args.provider_id, "model": model,
            "status": "SUCCESS",
            "source": "providers.json",
            "response": {"content": text, "error": ""},
            "events": ["selected", "execution.started", "execution.completed", "viewed"],
            "event_seq": ev.seq,
        }

    with ctx.logger_scope() as logger:
        registry = ProviderRegistry(_open_provider_store(ctx), logger=logger)
        definition = registry.get(args.provider_id)
        if definition is None:
            raise CliError(f"provider not found: {args.provider_id}", exit_code=7)
        adapter = BUILTIN_PROVIDER_ADAPTERS.get(args.provider_id)
        if adapter is None:
            raise CliError(
                f"no adapter implementation for provider: {args.provider_id} "
                f"(registered but not built-in)",
                exit_code=1,
            )
        model = args.model or (definition.models[0] if definition.models else None)
        request = ProviderRequest(
            provider_id=args.provider_id,
            prompt=args.prompt or PROVIDER_SMOKE_INSTRUCTION,
            model=model,
            metadata={"smoke": True, "task_id": "SMOKE"},
        )
        # 事件序 (provider.* 生命周期): selected → execution.started →
        # completed|failed → viewed (审计)
        logger.record(
            EventType.PROVIDER_SELECTED, source=SOURCE, stage="selected",
            action="select provider", result="OK",
            payload={"provider_id": args.provider_id, "model": model},
        )
        logger.record(
            EventType.PROVIDER_EXECUTION_STARTED, source=SOURCE, stage="running",
            action="execute provider", result="OK",
            payload={"provider_id": args.provider_id, "model": model},
        )
        try:
            response = adapter.generate(request)
        except Exception as exc:  # 意外异常 → 稳定响应 (不抛, 同 ADR-0007 决策 4)
            response = ProviderResponse(
                provider_id=args.provider_id, model=model,
                error=f"{type(exc).__name__}: {exc}",
            )
        if response.ok:
            logger.record(
                EventType.PROVIDER_EXECUTION_COMPLETED, source=SOURCE, stage="completed",
                action="execute provider", result="OK",
                payload={"provider_id": args.provider_id, "model": response.model,
                         "usage": response.usage},
            )
        else:
            logger.record(
                EventType.PROVIDER_EXECUTION_FAILED, source=SOURCE, stage="failed",
                action="execute provider", result="ERROR",
                payload={"provider_id": args.provider_id, "model": response.model,
                         "error": response.error},
            )
        ev = logger.record(
            EventType.PROVIDER_VIEWED, source=SOURCE, action="test provider", result="OK",
            payload={"provider_id": args.provider_id, "model": response.model,
                     "smoke_status": "SUCCESS" if response.ok else "FAILED",
                     "error": response.error},
        )
    data = {
        "ok": response.ok,
        "provider": args.provider_id,
        "status": "SUCCESS" if response.ok else "FAILED",
        "model": response.model,
        "response": response.to_dict(),
        "events": [
            "provider.selected", "provider.execution.started",
            "provider.execution.completed" if response.ok else "provider.execution.failed",
            "provider.viewed",
        ],
        "event_seq": ev.seq,
    }
    if not response.ok:
        data["exit_code"] = 1  # smoke FAILED = provider 不健康 → rc 1
    return data


def cmd_provider_usage(ctx: FactoryContext, args: Any) -> dict:
    """factory provider usage [--provider X] [--period day|week|all] — 使用记录
    (估算成本, 非真实计费), 发 provider.viewed (只读审计, ADR-0002)。

    数据源 = <root>/providers/usage.json (UsageStore 独立数据空间); 记录按
    recorded_at 升序; --provider 过滤 provider 维度; --period 过滤聚合周期
    (day=今天 / week=最近 7 天 / all=全部)。
    """
    from providers.usage import filter_by_period

    with ctx.logger_scope() as logger:
        store = _open_provider_usage_store(ctx)
        records = store.list()
        if args.provider is not None:
            records = [r for r in records if r.provider_id == args.provider]
        records = filter_by_period(records, args.period)
        ev = logger.record(
            EventType.PROVIDER_VIEWED, source=SOURCE, action="list provider usage", result="OK",
            payload={
                "count": len(records), "provider": args.provider, "period": args.period,
                "total_cost": round(sum(r.estimated_cost for r in records), 6),
            },
        )
    return {
        "ok": True, "count": len(records),
        "records": [r.to_dict() for r in records],
        "provider": args.provider, "period": args.period, "event_seq": ev.seq,
    }


def cmd_provider_stats(ctx: FactoryContext, args: Any) -> dict:
    """factory provider stats [--provider X] [--period day|week|all] — 性能聚合
    (provider/model/version/period 维度: calls/success_rate/avg_latency/total_cost),
    发 provider.viewed (只读审计)。

    聚合从 usage 记录计算 (不落库, phase8b2-plan.md §7 存储边界); 统计口径见
    providers/usage.py stats_from_usage docstring。
    """
    from providers.usage import stats_from_usage

    with ctx.logger_scope() as logger:
        store = _open_provider_usage_store(ctx)
        stats = stats_from_usage(store.list(), provider_id=args.provider, period=args.period)
        ev = logger.record(
            EventType.PROVIDER_VIEWED, source=SOURCE, action="view provider stats", result="OK",
            payload={
                "count": len(stats), "provider": args.provider, "period": args.period,
                "total_cost": round(sum(s.total_cost for s in stats), 6),
            },
        )
    return {
        "ok": True, "count": len(stats),
        "stats": [s.to_dict() for s in stats],
        "provider": args.provider, "period": args.period, "event_seq": ev.seq,
    }


def cmd_provider_compare(ctx: FactoryContext, args: Any) -> dict:
    """factory provider compare <a> <b> — 能力/成本对比 (估算模型, 非真实计费),
    发 provider.viewed; 任一未找到 → 退出码 7。

    对比列: 定义 (capabilities/models/type) + 能力矩阵 (默认基线, 无 → None) +
    成本模式 (默认基线, 无 → None) + 估算调用成本 (estimate_call_cost 归一)。
    """
    from providers.costs import estimate_call_cost
    from providers.definitions import DEFAULT_CAPABILITY_PROFILES, DEFAULT_COST_MODELS

    from ai_factory_os.infrastructure.llm.providers.registry import ProviderRegistry

    with ctx.logger_scope() as logger:
        registry = ProviderRegistry(_open_provider_store(ctx), logger=logger)
        a = registry.get(args.a)
        if a is None:
            raise CliError(f"provider not found: {args.a}", exit_code=7)
        b = registry.get(args.b)
        if b is None:
            raise CliError(f"provider not found: {args.b}", exit_code=7)
        pa = DEFAULT_CAPABILITY_PROFILES.get(a.id)
        pb = DEFAULT_CAPABILITY_PROFILES.get(b.id)
        ca = DEFAULT_COST_MODELS.get(a.id)
        cb = DEFAULT_COST_MODELS.get(b.id)
        ev = logger.record(
            EventType.PROVIDER_VIEWED, source=SOURCE, action="compare providers", result="OK",
            payload={
                "a": a.id, "b": b.id,
                "a_estimated_cost": estimate_call_cost(ca),
                "b_estimated_cost": estimate_call_cost(cb),
            },
        )
    return {
        "ok": True,
        "providers": [a.to_dict(), b.to_dict()],
        "capability": {
            a.id: pa.to_dict() if pa is not None else None,
            b.id: pb.to_dict() if pb is not None else None,
        },
        "cost": {
            a.id: ca.to_dict() if ca is not None else None,
            b.id: cb.to_dict() if cb is not None else None,
        },
        "estimated_call_cost": {
            a.id: estimate_call_cost(ca),
            b.id: estimate_call_cost(cb),
        },
        "event_seq": ev.seq,
    }


def cmd_provider_recommend(ctx: FactoryContext, args: Any) -> dict:
    """factory provider recommend --task <type> [--capabilities a,b] [--min-quality F]
    [--budget F] — TaskRequirement → 能力匹配 + 成本感知 + 性能感知推荐
    (只推荐不自动切换), 发 provider.viewed + provider.selected (source=recommendation)。

    选择流程 (phase8b2-plan.md §4 + phase8b3-status.md §3): 能力过滤 (quality >=
    min_quality, budget 上限) → 配置优先 (默认基线外无项目配置; 未来接
    Project>Agent>Runtime>Default 链) → 三分数加权 (capability 0.4 + cost 0.3 +
    performance 0.3) → 成本感知排序 (token/request/time/free 模式归一估算,
    同成本性能分降序)。Phase 8B-3 (ADR-0025): 注入 UsageStore 实测统计
    (stats_by_provider 合并桶) — 有 usage 数据时 performance_score 反映实测
    表现, 无数据 → 0.5 中性 (8B-2 兼容)。推荐不修改任何配置 (评审调整 4);
    无通过候选 → 推荐为空 (rc 0)。
    """
    from providers.definitions import DEFAULT_CAPABILITY_PROFILES, DEFAULT_COST_MODELS
    from providers.selector import CostAwareSelector
    from providers.types import TaskRequirement
    from providers.usage import stats_by_provider

    from ai_factory_os.infrastructure.llm.providers.registry import ProviderRegistry

    capabilities = [c.strip() for c in args.capabilities.split(",") if c.strip()]
    with ctx.logger_scope() as logger:
        registry = ProviderRegistry(_open_provider_store(ctx), logger=logger)
        selector = CostAwareSelector(
            registry, DEFAULT_CAPABILITY_PROFILES, DEFAULT_COST_MODELS,
            usage_stats=stats_by_provider(
                _open_provider_usage_store(ctx).list(), period="all",
            ),
        )
        requirement = TaskRequirement(
            task_type=args.task,
            required_capabilities=capabilities,
            min_quality=args.min_quality or 0.0,
            budget=args.budget,
        )
        recommendation = selector.recommend(requirement)
        ev = logger.record(
            EventType.PROVIDER_VIEWED, source=SOURCE, action="recommend provider", result="OK",
            payload={
                "task_type": args.task,
                "capabilities": capabilities,
                "recommended": recommendation.provider_id if recommendation is not None else None,
            },
        )
        if recommendation is not None:
            # 推荐审计: provider.selected (source=recommendation) — 只审计,
            # 不自动切换任何配置 (评审调整 4)
            logger.record(
                EventType.PROVIDER_SELECTED, source=SOURCE, stage="recommended",
                action="recommend provider", result="OK",
                payload={
                    "provider_id": recommendation.provider_id,
                    "source": "recommendation",
                    "score": recommendation.score,
                    "estimated_cost": recommendation.estimated_cost,
                },
            )
    return {
        "ok": True,
        "task": args.task,
        "recommended": recommendation.to_dict() if recommendation is not None else None,
        "event_seq": ev.seq,
    }


# ------------------------------------------------------------------ execution 子命令

def cmd_execution_list(ctx: FactoryContext, args: Any) -> dict:
    """factory execution list — 执行记录列表 (可过滤), 发 execution.viewed。"""
    with ctx.logger_scope() as logger:
        store = _open_runtime_store(ctx)
        requests = store.list_executions(task_id=args.task)
        results = {res.request_id: res for res in store.list_results()}
        executions = []
        for req in requests:
            item = req.to_dict()
            res = results.get(req.id)
            item["result"] = res.to_dict() if res is not None else None
            executions.append(item)
        ev = logger.record(
            EventType.EXECUTION_VIEWED, source=SOURCE, task_id=args.task,
            action="list executions", result="OK",
            payload={"count": len(executions), "task": args.task},
        )
    return {
        "ok": True, "count": len(executions),
        "executions": executions, "event_seq": ev.seq,
    }



# ------------------------------------------------------------------ run --plan (第 1 刀)

def cmd_run_plan(ctx: FactoryContext, args: Any) -> dict:
    """★ `factory run --plan <PLAN-id>` —— 按拓扑序跑**完整棵任务树**（一条命令）。

    【为什么需要】此前只能 `run --task <单个>` ⇒ 13 个任务 = 13 次人工调用;
    调度器 `drive()` 存在但**零调用者**（实测）⇒ 平台的"调度"这一环没接上。

    【★ 与 `factory run`（无 --plan）的区别 —— 两条执行平面】
      · `run --task`        → 走 `exec.cli`（旧 factory-exec 域）
      · `run --plan`（本函数）→ 走 **scheduler 平面**（wire_scheduler + drive）
        ⇒ 任务树 / 依赖 / 调度 / 舰队视图 同一套（执行存储已统一, 舰队看得到）。

    【两个安全前提（同刀已修, 否则跑起来更糟）】
      · cr-4: 执行返回 FAILED **结果**时归还被认领的叶（否则永久 claimed = 静默卡死）
      · cr-5: 批内**文件冲突降级串行**（否则并行写同一文件静默互相覆盖）
    """
    from ai_factory_os.bootstrap.scheduler_pump import drive
    from ai_factory_os.bootstrap.scheduler_wiring import wire_scheduler

    plan_id = str(getattr(args, "plan", "") or "")
    if not plan_id:
        raise CliError("--plan 必填（任务树 id, 见 factory tasktree list）", exit_code=2)
    project_id = str(getattr(args, "project", "") or "")

    # ★ 2026-09-19（实测修正）: 缺 project_id 时**从树里取**。
    #   为什么必须: `decomposition._tree_file` 按"项目优先"落盘（Founder 铁律: 树在
    #   projects/<P>/tasks/）, 而 `_read` 在**无 project_id 时**会先看全局 `task_trees/`
    #   ⇒ 若两处都有同名树, 驱动读到的与回写写的**不是同一份** ⇒ 回写"看不见" ⇒
    #   无限重建执行（实测: 50 轮 / 50 个执行）。
    #   取到 project_id 后, 读写都锁定项目内那一份（权威位置）。
    if not project_id:
        try:
            from ai_factory_os.services.work import decomposition as _D

            _t = _D.load_tree(ctx.root, plan_id) or {}
            project_id = str(_t.get("project_id") or "")
        except Exception:  # noqa: BLE001 — 取不到就按原样（全局搜索）
            pass
    max_parallel = int(getattr(args, "parallel", 3) or 3)

    ports = wire_scheduler(ctx.root, plan_id=plan_id, project_id=project_id,
                           budget=float(getattr(args, "budget", 1.0e9) or 1.0e9))   # ★ 预算门接真数据
    with ctx.logger_scope() as logger:
        service = _open_execution_service(ctx, logger=logger)
        store = _open_runtime_store(ctx)          # 失败回写用（与 service 同一个装配点）

        def _run_one(execution_id: str) -> Any:
            """跑一个执行 —— 异常也转成 FAILED **并落盘**（让 drive/捡取有依据, 不裸抛断整批）。

            ★ 实测教训: 只返回 dict{"status":"FAILED"} **不够** ——
              执行请求在 RuntimeStore 里仍是 PENDING ⇒ 下一轮又被捡起 ⇒ 失败 ⇒ 再捡 ⇒
              **打满 max_ticks 空转**（实测 50 轮）。失败必须**写回存储**, 重试才有依据。
            """
            try:
                return service.run(execution_id)
            except Exception as exc:  # noqa: BLE001 — 单叶失败不终止整棵树
                err = f"{type(exc).__name__}: {exc}"
                try:
                    from ai_factory_os.services.execution.runtime.types import ExecutionStatus

                    req = store.get_execution(execution_id)
                    if req is not None:
                        req.status = ExecutionStatus.FAILED
                        store.save_execution(req)
                except Exception:  # noqa: BLE001 — 落盘失败也不该炸掉整棵树
                    pass
                return {"status": "FAILED", "error": err}

        rep = drive(ports, run_execution=_run_one, max_parallel=max_parallel,
                    limit=int(getattr(args, "limit", 0) or 0))
        # ★ 第 5 件·监控不能骗人: 派活/验证落成事件（metrics 的 Agents / Validation 两段读它们）
        _emit_execution_events(logger, ctx.root, rep)
        # ★ 核心第 5 条·学习自治: 把本批经验落进经验库（失败也记 · 幂等 · 只追加）
        _n_exp = _record_experiences(ctx.root, rep) + _record_provider_experiences(ctx.root)
        if _n_exp:
            logger.record(EventType.EXPERIENCE_RECORDED if hasattr(EventType, "EXPERIENCE_RECORDED")
                          else EventType.SYSTEM_INIT, source=SOURCE, action="record experiences",
                          result="OK", payload={"count": _n_exp})

    return {
        "ok": True, "plan_id": plan_id, "ticks": rep.ticks,
        "scheduled": list(rep.scheduled), "outcomes": list(rep.outcomes),
        "deferred": list(rep.deferred), "stopped_because": rep.stopped_because,
    }

def _open_execution_service(
    ctx: FactoryContext, logger, provider_context=None,
) -> ExecutionService:
    """装配 ExecutionService: RuntimeStore + Registry (同事件库) + 内置 Adapter + Workflow 联动。

    内置 Adapter (BUILTIN_ADAPTERS: echo) 提供实现; runtime 身份 (RuntimeInfo) 须
    经 `factory runtime add` 显式注册 — registry 是派发解析的唯一事实源 (ADR-0007 决策 3)。
    Workflow 联动经 _open_workflow_engine (complete_step/fail_workflow 不需 runtime_store)。

    Phase 8B-1 (ADR-0023): provider_context 非 None 时全部内置 Adapter 经
    ProviderCarrierAdapter 载波包装 (派发时注入 input.provider_id + 发 provider.*
    审计事件); None → 原装配 (旧链路零变化)。
    """
    store = _open_runtime_store(ctx)
    registry = RuntimeRegistry(store, logger=logger)
    engine = _open_workflow_engine(ctx, logger)
    adapters = BUILTIN_ADAPTERS
    if provider_context is not None:
        adapters = _provider_carrier_adapters(ctx, provider_context, logger)
    return ExecutionService(
        store, registry, adapters=adapters, logger=logger, workflow_engine=engine,
    )


# ------------------------------------------------------------------ Phase 8B-1: Provider 选择 + 执行集成 (ADR-0023)


def _project_runtime_preferences(ctx: FactoryContext, task) -> dict | None:
    """project.yaml runtime_preferences (Phase 6A 字段, 8B-1 生效); 任务/项目
    缺失或配置损坏 → None (选择链降级, 不破坏执行)。"""
    if task is None or not getattr(task, "project", None):
        return None
    try:
        definition = load_project_definition(ctx.root, task.project)
    except WorkspaceConfigError:
        return None
    if definition is None:
        return None
    prefs = getattr(definition, "runtime_preferences", None)
    return prefs if isinstance(prefs, dict) else None


def _runtime_definition(ctx: FactoryContext, runtime_id: str | None):
    """Runtime 目录定义 (runtime_default 层数据源); 未指定/未注册 → None (降级)。"""
    if not runtime_id:
        return None
    return RuntimeCatalog(_open_catalog_store(ctx)).get(runtime_id)


def _resolve_provider_selection(
    ctx: FactoryContext,
    *,
    task,
    explicit: str | None = None,
    preferred_runtime: str | None = None,
):
    """四层优先级选择 (Phase 8B-1, ADR-0023): explicit > 项目 > Agent > Runtime > Default。

    - 无任何 provider 配置 → None (旧链路行为不变, 零 provider 事件)。
    - 显式 --provider 未注册/禁用 → CliError rc 7 (同 cmd_provider_test 契约,
      在 CLI 层转换 — 选择层抛 ProviderNotFoundError)。
    - Agent 层: Agent 模型无 runtime_preferences 字段 (角色级偏好留待未来),
      恒 None — 选择链自动降级到 Runtime/Default 层。
    - Removal Isolation: 延迟导入 providers + ImportError 兜底 → 无 providers
      层时等同无配置, Factory 正常。
    """
    try:
        from providers.config import parse_runtime_preferences, runtime_default_provider
        from providers.registry import ProviderNotFoundError, ProviderRegistry
        from providers.selector import ProviderSelector
    except ImportError:
        return None  # Removal Isolation: 无 providers 层 → 旧链路
    project_prefs = _project_runtime_preferences(ctx, task)
    task_type = getattr(task, "type", None) or "feature"
    prefs = parse_runtime_preferences(project_prefs, task_type)
    registry = ProviderRegistry(_open_provider_store(ctx))
    default_def = registry.default()
    selector = ProviderSelector(registry)
    try:
        return selector.resolve(
            task_type=task_type,
            explicit=explicit,
            project_prefs=project_prefs,
            agent_prefs=None,  # Agent 角色级偏好 (模型无此字段, 未来扩展)
            runtime_default=runtime_default_provider(
                _runtime_definition(ctx, preferred_runtime or prefs["runtime"])
            ),
            registry_default=default_def.id if default_def is not None else None,
        )
    except ProviderNotFoundError as exc:
        raise CliError(str(exc), exit_code=7) from exc


def _provider_carrier_adapters(ctx: FactoryContext, provider_context, logger) -> dict:
    """装配 Provider 载波 Adapter 映射 (Phase 8B-1/8B-3); 仅 provider_context
    非 None 时调用。

    provider_context 非 None ⇒ providers 层必然可导入 (选择已成功) — 延迟导入
    保持 Removal Isolation (删除 providers 不影响其他命令)。

    Phase 8B-3 (ADR-0025): 注入 usage_store + DEFAULT_COST_MODELS — 每次
    执行自动落库 usage 记录 (provider.usage.recorded 事件, 终态后追加);
    estimated_cost 用默认成本基线估算 (非真实计费)。
    """
    from providers.definitions import DEFAULT_COST_MODELS
    from providers.integration import wrap_adapters_with_provider

    return wrap_adapters_with_provider(
        BUILTIN_ADAPTERS, provider_context, logger=logger,
        usage_store=_open_provider_usage_store(ctx),
        cost_models=DEFAULT_COST_MODELS,
    )


def _provider_context_from_selection(selection):
    """ProviderSelection → ProviderContext (延迟导入, 供装配点消费)。

    Removal Isolation: providers 层不可导入 → None (等同无配置, 旧链路 —
    与 _resolve_provider_selection 的 ImportError 兜底对称; --auto 装配点
    对 None 直接跳过载波)。
    """
    try:
        from providers.integration import provider_context_from_selection
    except ImportError:
        return None

    return provider_context_from_selection(selection)


def _resolve_execution_provider(
    ctx: FactoryContext, logger, execution_id: str, explicit: str | None = None,
):
    """执行前 Provider 选择 + input 携带 (Phase 8B-1, ADR-0023)。

    - 执行请求不存在 → ExecutionNotFoundError (rc 7, 同 runner 契约)。
    - 无 provider 配置 → None (旧链路: 零 provider 事件、input 零注入)。
    - 选中 → 选择结果经 ExecutionRequest.input dict 携带 provider_id (调用方
      构造, 不改模型; HermesRuntimeAdapter 忽略未知键, 兼容) + 返回
      ProviderContext (ExecutionService 载波装配 — 派发点发 provider.selected →
      provider.execution.started → completed|failed, payload 含 execution_id)。
    - 仅 PENDING 请求做 input 携带 (非 PENDING 由 runner 拒执行 rc 1, 不改写
      已落盘请求)。
    """
    store = _open_runtime_store(ctx)
    request = store.get_execution(execution_id)
    if request is None:
        raise ExecutionNotFoundError(f"execution not found: {execution_id}")
    task = ctx.open_task_store().get(request.task_id) if request.task_id else None

    # ★ 2026-11-22（R-01 六层裁决）: **统一路由是唯一决策权威**。
    #   原来走 `ProviderSelector`（explicit>project>agent>runtime>default）
    #   + `integration.py` 的 `models[0]` 选模型 ⇒ 第二套决策权威，且模型永不来自路由 ✗
    #   现在: 把原四层的**输入语义**喂给 LLMRouter，由它同时决定 Provider 和 Model。
    #     · explicit  → route(explicit_provider=…)
    #     · project   → route(project_dir=<OS 项目目录>, task_type=…)
    #     · agent     → route(agent_id=…)
    #     · runtime   → route(runtime_default=…)
    #     · default   → L6 fallback（fallback_chain[0]）
    _decision = _route_for_task(
        ctx, task=task, explicit=explicit,
        preferred_runtime=request.runtime_id,
    )
    if _decision is None:
        return None

    if request.status is ExecutionStatus.PENDING:
        # 决策四要素全部注入 —— 子进程据此用 `--provider` / `-m` 执行，
        # 不得自己再选（`HermesRuntimeAdapter._route_hint` 读这些键）。
        request = request.model_copy(update={
            "input": {
                **request.input,
                "provider_id": _decision.provider_id,
                "model_id": _decision.model_id or "",
                "decision_id": _decision.decision_id or "",
                "routing_policy": _decision.routing_policy or "",
            },
        })
        store.save_execution(request)
    return _provider_context_from_decision(_decision)


def _route_for_task(
    ctx: FactoryContext, *, task, explicit: str | None = None,
    preferred_runtime: str | None = None,
):
    """把原 ProviderSelector 四层的输入语义喂给 **统一路由** → RouteDecision | None。

    ★ 2026-11-22（R-01 六层裁决）: 本函数**不自己做选择**，只负责收集输入。
      决策完全由 `LLMRouter.route()` 给出（Provider + Model 一次决定）。

    输入映射（原四层 → 六层）:
      · explicit                     → L1
      · project.yaml 的 llm.routing  → L2（权威位置 = <root>/projects/<pid>/）
      · agent.yaml 的 llm.routing    → L3
      · Runtime metadata.default_provider → L4
      · （无）                        → L5 suggest() / L6 fallback
    """
    try:
        from ai_factory_os.infrastructure.llm.providers.config import (
            runtime_default_provider,
        )
        from ai_factory_os.infrastructure.llm.providers.control_plane import (
            LLMControlPlane,
        )
        from ai_factory_os.infrastructure.llm.providers.model_catalog import ModelCatalog
        from ai_factory_os.infrastructure.llm.providers.router import LLMRouter
    except ImportError:
        return None                       # Removal Isolation: 无 providers 层

    plane = LLMControlPlane(ctx.root / "providers.json")
    models_file = ctx.root / "models.json"
    catalog = (ModelCatalog(models_file, control_plane=plane)
               if models_file.is_file() else None)

    task_type = str(getattr(task, "type", None) or "") or None
    agent_id = str(getattr(task, "agent", None) or "") or None
    project_id = str(getattr(task, "project", None) or "") or None
    # L2 权威位置：OS 项目目录（不是仓库工作目录）
    project_dir = (ctx.root / "projects" / project_id) if project_id else None
    # L4：Runtime 定义声明的默认 provider（未声明 → None → 跳过本层）
    rt_default = None
    try:
        rt_id = preferred_runtime
        if rt_id:
            rt_def = _runtime_definition(ctx, rt_id)
            rt_default = runtime_default_provider(rt_def)
    except Exception:  # noqa: BLE001 — Runtime 读取失败 ⇒ 跳过 L4
        rt_default = None

    router = LLMRouter(
        control_plane=plane, model_catalog=catalog,
        agents_dir=ctx.root / "agents", skills_dir=ctx.root / "skills",
        factory_root=ctx.root,
    )
    return router.route(
        task_type=task_type,
        agent_id=agent_id,
        project_dir=project_dir,
        explicit_provider=explicit,
        runtime_default=rt_default,
    )


def _provider_context_from_decision(decision):
    """RouteDecision → ProviderContext（执行派发点用的载波对象）。

    ★ 与 `_provider_context_from_selection` 的区别: 那个从 `ProviderSelection`
      取 `models[0]` 作模型；这里**直接取路由决策的 model**，不再二次选择。
    """
    if decision is None:
        return None
    try:
        from providers.integration import ProviderContext
    except ImportError:
        return None
    return ProviderContext(
        provider_id=decision.provider_id,
        model=decision.model_id,
        source=f"router:{decision.layer.value if hasattr(decision.layer, 'value') else decision.layer}",
        decision_id=decision.decision_id or "",
        routing_policy=decision.routing_policy or "",
    )


def _exec_cli_error(exc: Exception) -> CliError:
    """execution 域异常 → CliError (cli-design §5: 7 未找到 / 1 状态冲突)。"""
    if isinstance(exc, (ExecutionNotFoundError, RuntimeNotFoundError)):
        return CliError(str(exc), exit_code=7)
    return CliError(str(exc), exit_code=1)


def cmd_execution_run(ctx: FactoryContext, args: Any) -> dict:
    """factory execution run EXECUTION_ID [--provider ID] — 执行 pending execution
    (发 execution.started/completed/failed)。

    退出码: 0 成功 (含执行结果为 FAILED 的业务失败 — run 命令本身成功);
    7 执行/runtime 未找到 / --provider 未注册; 1 状态冲突 (非 PENDING /
    无可用 runtime / 无 Adapter 实现)。

    Phase 8B-1 Provider 集成 (ADR-0023): --provider 显式指定或项目配置
    (runtime_preferences.<task_type>.provider) 选中后, 选择结果经
    ExecutionRequest.input dict 携带 provider_id (调用方构造, 不改模型 —
    HermesRuntimeAdapter 忽略未知键, 兼容), 执行派发点发 provider.selected →
    provider.execution.started → completed|failed 审计事件 (payload 含
    execution_id); 无 provider 配置 → 旧链路零变化。

    Phase 6D 快照钩子 (ADR-0019 决策 7): 执行完成后在 CLI 层关联 Execution Git
    Snapshot (ChangeStore, <root>/change/snapshots.json) — 不改 execution 核心;
    失败安全: git 查询/存储异常 → snapshot=None, run 结果不受影响 (快照是审计增强)。
    """
    with ctx.logger_scope() as logger:
        try:
            provider_context = _resolve_execution_provider(
                ctx, logger, args.execution_id,
                explicit=getattr(args, "provider", None),
            )
            service = _open_execution_service(ctx, logger, provider_context=provider_context)
            outcome = service.run(args.execution_id)
        except (ExecutionRunnerError, ExecutionDispatcherError, RuntimeNotFoundError) as exc:
            raise _exec_cli_error(exc) from exc
    # 快照钩子 (CLI 层, 执行核心零改动): 非 git 目录 → after_commit=None/files=[]
    # 照常记录\"执行发生在无仓库环境\"的事实; 任何异常 → 快照 None (不破坏 run)。
    snapshot = None
    try:
        change = ChangeService(
            client=GitClient(str(ctx.root)),
            change_store=ChangeStore(ctx.root / "change"),
            git_changes_store=GitChangeStore(ctx.root / "git"),
        )
        snapshot = change.snapshot_execution(
            execution_id=args.execution_id,
            task_id=outcome.request.task_id,
        )
    except Exception:
        snapshot = None  # 失败安全: 快照是审计增强, 不因 git 问题破坏 run
    return {
        "ok": True,
        "execution_id": args.execution_id,
        "runtime": outcome.request.runtime_id,
        "status": outcome.request.status.value,
        "execution": outcome.request.to_dict(),
        "result": outcome.result.to_dict() if outcome.result is not None else None,
        "workflow": {
            "step_completed": outcome.workflow_step_completed,
            "workflow_failed": outcome.workflow_failed,
            "error": outcome.workflow_error,
        },
        "events": [e.type.value for e in outcome.events],
        "event_seq": outcome.events[-1].seq if outcome.events else None,
        "snapshot": snapshot.to_dict() if snapshot is not None else None,
    }


def cmd_execution_status(ctx: FactoryContext, args: Any) -> dict:
    """factory execution status EXECUTION_ID — 查看执行状态/结果 (发 execution.viewed)。"""
    with ctx.logger_scope() as logger:
        service = _open_execution_service(ctx, logger)
        request, result = service.status(args.execution_id)
        if request is None:
            raise CliError(f"execution not found: {args.execution_id}", exit_code=7)
        ev = logger.record(
            EventType.EXECUTION_VIEWED, source=SOURCE, task_id=request.task_id,
            stage=request.status.value.lower(), action="show execution status", result="OK",
            payload={"execution_id": request.id},
        )
    return {
        "ok": True,
        "execution_id": args.execution_id,
        "execution": request.to_dict(),
        "result": result.to_dict() if result is not None else None,
        "event_seq": ev.seq,
    }


# ------------------------------------------------------------------ checkpoint / recover 子命令

def _open_checkpoint_store(ctx: FactoryContext) -> CheckpointStore:
    """装配 CheckpointStore (路径 = <root>/checkpoints, 目录由 store 首次原子写自动创建,
    同 runtime/assignments 模式 ADR-0006 决策 5 — 不依赖 context.py 骨架)。"""
    return CheckpointStore(ctx.root / "checkpoints")


def _open_recovery_service(ctx: FactoryContext, logger) -> RecoveryService:
    """装配 RecoveryService: 事件库 (logger.store) + 全存储 + CheckpointStore + 同一 logger。"""
    return RecoveryService(
        task_store=ctx.open_task_store(),
        workflow_store=WorkflowStore(ctx.workflows_dir),
        assignment_store=_open_assignment_store(ctx),
        runtime_store=_open_runtime_store(ctx),
        agent_registry=AgentRegistry(ctx.open_agent_store(), logger=logger),
        event_store=logger.store,
        checkpoint_store=_open_checkpoint_store(ctx),
        logger=logger,
    )


def _recovery_cli_error(exc: RecoveryError) -> CliError:
    """recovery 域异常 → CliError (cli-design §5: 7 未找到 / 1 一般错误)。"""
    if isinstance(exc, TaskNotFoundError):
        return CliError(str(exc), exit_code=7)
    return CliError(str(exc), exit_code=1)


def cmd_checkpoint_create(ctx: FactoryContext, args: Any) -> dict:
    """factory checkpoint create TASK_ID — 创建任务 checkpoint 快照
    (发 recovery.started + recovery.completed)。退出码: 0 成功 / 7 任务不存在。"""
    with ctx.logger_scope() as logger:
        service = _open_recovery_service(ctx, logger)
        try:
            checkpoint, ev = service.checkpoint(args.task_id)
        except RecoveryError as exc:
            raise _recovery_cli_error(exc) from exc
    return {"ok": True, "checkpoint": checkpoint.to_dict(), "event_seq": ev.seq if ev else None}


def cmd_checkpoint_list(ctx: FactoryContext, args: Any) -> dict:
    """factory checkpoint list — checkpoint 列表 (发 recovery.started 审计, ADR-0002 铁律)。"""
    with ctx.logger_scope() as logger:
        store = _open_checkpoint_store(ctx)
        checkpoints = store.list()
        ev = logger.record(
            EventType.RECOVERY_STARTED, source=SOURCE, action="list checkpoints", result="OK",
            payload={"count": len(checkpoints)},
        )
    return {
        "ok": True, "count": len(checkpoints),
        "checkpoints": [c.to_dict() for c in checkpoints], "event_seq": ev.seq,
    }


def cmd_recover(ctx: FactoryContext, args: Any) -> dict:
    """factory recover TASK_ID — 恢复中断任务: 事件回放 + 状态纠正
    (发 recovery.started → completed|failed)。

    退出码 (同 execution run 契约): 0 恢复操作完成 — resume_ok 携带于结果
    (True 可继续 / False 已终态拒绝, 操作本身成功); 7 任务不存在; 1 恢复内部错误。
    """
    with ctx.logger_scope() as logger:
        service = _open_recovery_service(ctx, logger)
        try:
            result, ev = service.recover(args.task_id)
        except RecoveryError as exc:
            raise _recovery_cli_error(exc) from exc
    return {
        "ok": True,
        "task_id": result.task_id,
        "recovery": result.to_dict(),
        "event_seq": ev.seq if ev else None,
    }


# ------------------------------------------------------------------ dashboard

def _open_git_services(ctx: FactoryContext, projects: list) -> list[GitService]:
    """按项目装配 GitService 列表 (Git View 数据源, Phase 6C, ADR-0018)。

    只取有 repository 字段的项目 (本地路径或远程 URL 均可 — GitClient 失败
    安全, 非 git/远程 URL → error 上下文照常入表); 无 repository 的项目跳过。
    store = <root>/git/changes.json (关联持久化, 不依赖 cwd)。
    """
    services: list[GitService] = []
    for p in projects:
        repo = (getattr(p, "repository", "") or "").strip()
        if not repo:
            continue
        services.append(GitService(
            GitClient(os.path.expanduser(repo)),
            project_id=getattr(p, "id", None) or getattr(p, "name", None),
            changes_store=GitChangeStore(ctx.root / "git"),
        ))
    return services


def _with_dev_tasks(ctx: FactoryContext, snapshot: Any) -> Any:
    """把【开发任务（任务树 = 执行真账本）】填进 dashboard 快照 —— 口径归一到权威源。

    背景（实测）: dashboard 的 Tasks 一直显示 0（数的是**旧任务表**）, 而工厂在干活 ⇒ 数字骗人 ✗。
    这里把真账本（`services/work/progress.summary`：任务树的叶）也喂进去, 两个口径并列可见。
    """
    try:
        from ai_factory_os.services.work import progress as _prog

        snapshot.dev_tasks = dict(_prog.summary(ctx.root) or {})
    except Exception:  # noqa: BLE001 — 拿不到就留空（视图里会显示"暂无"）, 不挡 dashboard
        pass
    return snapshot


def cmd_dashboard(ctx: FactoryContext, args: Any) -> dict:
    """factory dashboard — 只读控制台总览 (Rich 视图), 发 dashboard.viewed;
    --workspace → Workspace Summary (跨项目运营视图组), 发 workspace.dashboard.viewed。

    只读铁律 (phase4c4-status.md / ADR-0017): 收集器只调用各 store 读接口,
    本命令唯一的副作用是审计事件 (ADR-0002: 所有 CLI 行为必须产生 Event)。
    非法 --view → 用法错误 (退出码 2)。
    """
    workspace = getattr(args, "workspace", False)
    view = args.view or ("workspace" if workspace else "all")
    if view != "all" and view not in DASHBOARD_VIEWS:
        raise CliError(
            f"invalid view: {view!r} (expected one of: all, {', '.join(DASHBOARD_VIEWS)})",
            exit_code=2,
        )
    # workspace 专属视图 (workspace 组/agents_utilization/runtime_usage/workspace_events)
    # 需要 collector workspace 模式聚合; 经 --view 单独指定时自动启用 (数据完整),
    # 但事件类型仍按 --workspace 标志区分 (只读审计, ADR-0017 决策 4)。
    workspace_views = {"workspace", "agents_utilization", "runtime_usage", "workspace_events"}
    with ctx.logger_scope() as logger:
        # Phase 6A Projects View 数据源: workspace 项目定义 (无 workspace/损坏 →
        # 空列表, Dashboard 永不因 workspace 配置问题失败 — 只读兜底)。用
        # load_workspace() 而非 list_projects(): 后者在无 workspace.yaml 时自动
        # 发现 (managed ∪ examples), 会把内置示例项目泄漏进 workspace 聚合 —
        # 无 workspace 时项目集应完全由任务/事件数据推导 (ADR-0017 决策 6)。
        try:
            ws_projects = _open_workspace_manager(ctx).load_workspace().projects
        except (WorkspaceNotFoundError, WorkspaceConfigError):
            ws_projects = []
        # Phase 6C Git View: 仅 --view git 聚合 (include_git 默认关闭, 既有
        # dashboard 行为/成本不变; 数据源 = 项目 repository 的 GitService 列表)。
        git_services = _open_git_services(ctx, ws_projects) if view == "git" else []
        # Phase 6D Change View: 仅 --view change 聚合 (include_change 默认关闭,
        # 数据源 = ChangeStore <root>/change/snapshots.json + change.validation 事件)。
        change_store = ChangeStore(ctx.root / "change") if view == "change" else None
        # Phase 6E Change Flow View: 仅 --view changeflow 聚合 (include_changeflow
        # 默认关闭, 数据源 = ChangeTriggerRegistry <root>/changeflow/triggers.json
        # + change.trigger.evaluated / change.workflow.started|completed 事件)。
        change_trigger_registry = (
            ChangeTriggerRegistry(ctx.root / "changeflow") if view == "changeflow" else None
        )
        # Phase 7 Understanding View: 仅 --view understanding 聚合
        # (include_understanding 默认关闭, 数据源 = workspace 项目 repository
        # 本地目录, 每项目跑一次只读理解分析; 失败安全 — 缺失/非本地目录跳过)。
        understanding_paths: list[tuple[str, str]] = []
        if view == "understanding":
            for p in ws_projects:
                repo = (getattr(p, "repository", "") or "").strip()
                if not repo:
                    continue
                expanded = os.path.expanduser(repo)
                if os.path.isdir(expanded):
                    understanding_paths.append((p.id, expanded))
        # Phase 8A Provider View: 仅 --view provider 聚合 (include_provider 默认
        # 关闭, 数据源 = ProviderRegistry <root>/providers 只读合并视图: 默认
        # 定义基线 hermes + 已持久化定义)。延迟导入 providers (Removal Isolation
        # — 删除 providers 不影响本模块加载, phase8a-status.md 冻结约束)。
        provider_registry = None
        if view == "provider":
            from ai_factory_os.infrastructure.llm.providers.registry import ProviderRegistry

            provider_registry = ProviderRegistry(_open_provider_store(ctx))
        # Phase 9A Product View: 仅 --view product 聚合 (include_product 默认
        # 关闭, 数据源 = ProductStore 独立空间 <root>/product/ 只读:
        # ideas/artifacts/approvals/workflows)。Phase 9d Lifecycle View: 同数据源
        # (include_lifecycle 默认关闭, 复用 ProductStore 读接口聚合生命周期)。
        # 延迟导入 product (Removal Isolation — 删除 product 不影响本模块加载,
        # 同 provider 模式; 显式 --view lifecycle 时装配点响亮 rc 1)。
        product_store = None
        if view in ("product", "lifecycle"):
            from ai_factory_os.services.work.product.store import ProductStore

            product_store = ProductStore(ctx.root / "product")
        collector = DashboardCollector(
            task_store=ctx.open_task_store(),
            agent_registry=AgentRegistry(ctx.open_agent_store()),
            workflow_store=WorkflowStore(ctx.workflows_dir),
            runtime_store=_open_runtime_store(ctx),
            catalog_store=_open_catalog_store(ctx),
            event_store=logger.store,
            checkpoint_store=_open_checkpoint_store(ctx),
            project_id=args.project,
            projects=ws_projects,
            recent_limit=args.limit,
            include_workspace=workspace or view in workspace_views,
            git_services=git_services,
            include_git=view == "git",
            change_store=change_store,
            include_change=view == "change",
            change_trigger_registry=change_trigger_registry,
            include_changeflow=view == "changeflow",
            understanding_paths=understanding_paths,
            include_understanding=view == "understanding",
            provider_registry=provider_registry,
            include_provider=view == "provider",
            product_store=product_store,
            include_product=view == "product",
            include_lifecycle=view == "lifecycle",  # Phase 9d (ADR-0029)
        )
        snapshot = collector.collect()
        # ★ 2026-09-22（Founder 点单: "dashboard 六个视图口径全归一"）:
        #   projects / tasks 两处计数历史上各读各的（workspace 定义 + 旧 TaskStore 空表）
        #   ⇒ dashboard 说"0 个项目 / 0 个任务", 而 status 说"3 个 / 1000 叶" ✗
        #   这里用**权威源**（与 status / project list / kanban 同源）覆盖, 口径才对得上 ✓。
        try:
            from ai_factory_os.services.organization.projects import ProjectStore
            from ai_factory_os.services.work import progress as _prog

            _org = ProjectStore(ctx.root / "org").list_projects() or []
            from dashboard.models import (
                ProjectSnapshot as _PS,  # ★ 用模型对象（塞 dict 会触发 pydantic 告警 ✗）
            )

            _prows = [_PS(id=str(getattr(r, "id", "") or ""), name=str(getattr(r, "name", "") or ""),
                          status=str(getattr(r, "status", "") or "") or "active") for r in _org]
            _sm = _prog.summary(ctx.root)
            _by = dict(_sm.get("by_status") or {})
            for _fld, _val in (("total", len(_prows)),):
                try:
                    setattr(snapshot.projects, _fld, _val)
                except Exception:  # noqa: BLE001
                    pass
            try:
                snapshot.projects.items = _prows
            except Exception:  # noqa: BLE001
                pass
            for _fld, _val in (("total", int(_sm.get("leaves") or _sm.get("total") or 0)),
                               ("done", int(_by.get("completed") or 0)),
                               ("active", int(_by.get("pending") or 0) + int(_by.get("claimed") or 0))):
                try:
                    setattr(snapshot.tasks, _fld, _val)
                except Exception:  # noqa: BLE001
                    pass
            try:
                snapshot.tasks.by_status = _by
            except Exception:  # noqa: BLE001
                pass
        except Exception:  # noqa: BLE001 — 覆盖失败保持原样（不编 ✗）
            pass
        ev = logger.record(
            EventType.WORKSPACE_DASHBOARD_VIEWED if workspace else EventType.DASHBOARD_VIEWED,
            source=SOURCE, project_id=args.project,
            stage="viewed",
            action="view workspace dashboard" if workspace else "view dashboard",
            result="OK",
            payload={
                "view": view,
                "workspace": workspace,
                "tasks_total": snapshot.tasks.total,
                "agents_total": snapshot.agents.total,
                "agents_utilized": snapshot.agent_utilization.total,
                "workflow_runs": snapshot.workflows.runs_total,
                "executions_total": snapshot.executions.total,
                "execution_success": snapshot.executions.success,
                "execution_failed": snapshot.executions.failed,
                "runtimes_used": snapshot.runtime_usage.total,
                "checkpoints_total": snapshot.checkpoints.total,
                "catalog_definitions": snapshot.catalog.total,
                "projects_total": snapshot.projects.total,
                "events_total": snapshot.metrics.event_count,
                "git_repositories": snapshot.git.total,   # Phase 6C (ADR-0018)
                "git_changes": len(snapshot.git.changes),
                "git_commits": len(snapshot.git.commits),
                "change_snapshots": snapshot.change.total,  # Phase 6D (ADR-0019)
                "change_validations": snapshot.change.validation_total,
                "changeflow_triggers": snapshot.changeflow.trigger_total,  # Phase 6E (ADR-0020)
                "changeflow_evaluations": snapshot.changeflow.evaluation_total,
                "changeflow_links": snapshot.changeflow.workflow_links_total,
                "understanding_projects": snapshot.understanding.total,  # Phase 7 (ADR-0021)
                "providers_total": snapshot.providers.total,  # Phase 8A (ADR-0022)
                "providers_default": snapshot.providers.default,
                "product_ideas": snapshot.product.idea_total,  # Phase 9A (ADR-0026)
                "product_artifacts": snapshot.product.artifact_total,
                "product_approvals_pending": snapshot.product.approval_pending,
                "product_workflows": snapshot.product.workflow_total,
                "lifecycle_total": snapshot.product.lifecycle.lifecycle_total,  # Phase 9d (ADR-0029)
                "lifecycle_paused": snapshot.product.lifecycle.by_status.get("paused", 0),
                "lifecycle_completed": snapshot.product.lifecycle.by_status.get("completed", 0),
            },
        )
    return {
        "ok": True,
        "view": view,
        "workspace": workspace,
        "snapshot": _with_dev_tasks(ctx, snapshot).to_dict(),
        "event_seq": ev.seq,
    }


# ------------------------------------------------------------------ metrics (Phase 5B, ADR-0015)

def _progress_summary(ctx: FactoryContext, project_id: str = "") -> dict:
    """开发任务汇总（任务树）—— 只读。

    ★ 读不到就返回 {}（不编数字, 也不拖垮 metrics）: 监控类命令**失败安全**, 但它会用
      "开发任务" 那一节显示 0 的事实告诉人"这里没数据"。
    """
    try:
        from ai_factory_os.services.work import progress as _prog
        return _prog.summary(ctx.root, project_id=str(project_id or ""))
    except Exception:  # noqa: BLE001
        return {}


def cmd_metrics(ctx: FactoryContext, args: Any) -> dict:
    """factory metrics — 工厂生产指标 (六域 + 失败原因, 只读), 发 metrics.viewed;
    --workspace → 项目对比 (复用 MetricsCollector 每项目聚合), 发 workspace.metrics.viewed。

    只读铁律 (phase5b-status.md / ADR-0017): 收集器只调用各 store 读接口
    (query/list/count), 本命令唯一的副作用是审计事件 (ADR-0002: 所有 CLI 行为必须
    产生 Event, 同 dashboard.viewed)。指标纯计算不持久化 (ADR-0015 决策 2)。
    """
    if getattr(args, "workspace", False):
        return _cmd_metrics_workspace(ctx, args)
    project_id = getattr(args, "project", None)
    with ctx.logger_scope() as logger:
        collector = MetricsCollector(
            event_store=logger.store,
            task_store=ctx.open_task_store(),
            agent_registry=AgentRegistry(ctx.open_agent_store()),
            workflow_store=WorkflowStore(ctx.workflows_dir),
            runtime_store=_open_runtime_store(ctx),
            project_id=project_id,
        )
        metrics = collector.collect()
        ev = logger.record(
            EventType.METRICS_VIEWED, source=SOURCE, project_id=project_id,
            stage="viewed", action="view metrics", result="OK",
            payload={
                "tasks_total": metrics.tasks.total,
                "tasks_completed": metrics.tasks.completed,
                "tasks_failed": metrics.tasks.failed,
                "executions_total": metrics.executions.total,
                "executions_success": metrics.executions.success,
                "executions_failed": metrics.executions.failed,
                "first_attempt_success_rate": metrics.executions.first_attempt_success_rate,
                "agents_total": metrics.agents_total,
                "workflow_runs": metrics.workflows.run_count,
                "workflow_success_rate": metrics.workflows.success_rate,
                "validation_pass_rate": metrics.validation.pass_rate,
                "failure_reasons": len(metrics.failures.failure_reason_count),
            },
        )
    return {
        "ok": True,
        "metrics": metrics.to_dict(),
        # ★ 开发任务（任务树）—— 与上面【任务域】分开报（两套账本各自可见, 不混口径）
        "tasks_tree": _progress_summary(ctx, str(project_id or "")),
        "event_seq": ev.seq,
    }


def _cmd_metrics_workspace(ctx: FactoryContext, args: Any) -> dict:
    """metrics --workspace: 项目对比表 (WorkspaceComparison) + workspace.metrics.viewed。

    项目集 = workspace 项目定义 ∪ 任务 project 值 ∪ 事件 project_id 值
    (WorkspaceCollector.comparison 合并推导, 同 Dashboard Projects View 语义);
    每项目行直接复用 MetricsCollector(project_id) 核心计算 (ADR-0017 决策 1),
    汇总行 = 全局聚合。无 workspace/配置损坏 → 缺省推导 (任务/事件维度,
    兼容 Phase 5A 无 workspace 场景, Dashboard 同款只读兜底)。
    """
    try:
        # load_workspace() 而非 list_projects(): 无 workspace.yaml 时后者自动
        # 发现 examples, 会把内置示例项目 (markpad) 泄漏进对比表 — 缺省推导
        # (任务 project ∪ 事件 project_id) 才是无 workspace 的契约 (ADR-0017 决策 6)。
        ws_projects = [p.id for p in _open_workspace_manager(ctx).load_workspace().projects]
    except (WorkspaceNotFoundError, WorkspaceConfigError):
        ws_projects = None
    with ctx.logger_scope() as logger:
        collector = WorkspaceCollector(
            event_store=logger.store,
            task_store=ctx.open_task_store(),
            agent_registry=AgentRegistry(ctx.open_agent_store()),
            workflow_store=WorkflowStore(ctx.workflows_dir),
            runtime_store=_open_runtime_store(ctx),
        )
        comparison = collector.comparison(project_ids=ws_projects)
        t = comparison.totals
        ev = logger.record(
            EventType.WORKSPACE_METRICS_VIEWED, source=SOURCE,
            stage="viewed", action="view workspace metrics", result="OK",
            payload={
                "projects_total": comparison.total,
                "tasks_total": t.tasks_total,
                "tasks_completed": t.tasks_completed,
                "tasks_failed": t.tasks_failed,
                "task_success_rate": t.task_success_rate,
                "executions_total": t.execution_count,
                "executions_success": t.execution_success,
                "executions_failed": t.execution_failed,
                "workflow_runs": t.workflow_runs,
                "validation_rules": t.validation_rules,
                "validation_pass_rate": t.validation_pass_rate,
            },
        )
    return {
        "ok": True,
        "workspace": True,
        "comparison": comparison.to_dict(),
        "event_seq": ev.seq,
    }


# ------------------------------------------------------------------ workspace 子命令 (Phase 6A, ADR-0016)

def _open_workspace_manager(ctx: FactoryContext) -> WorkspaceManager:
    """装配 WorkspaceManager (examples_dir = 内置示例源, FACTORY_EXAMPLES_DIR 覆盖)。"""
    return WorkspaceManager(ctx.root, examples_dir=default_examples_dir())


def _ws_cli_error(exc: Exception) -> CliError:
    """workspace 域异常 → CliError (cli-design §5: 7 未找到 / 1 配置错误)。"""
    if isinstance(exc, WorkspaceNotFoundError):
        return CliError(str(exc), exit_code=7)
    if isinstance(exc, (WorkspaceExistsError, ProjectExistsError, ProjectNotFoundError,
                        WorkspaceConfigError)):
        return CliError(str(exc), exit_code=1)
    return CliError(str(exc), exit_code=1)


def cmd_workspace_init(ctx: FactoryContext, args: Any) -> dict:
    """factory workspace init — 创建 workspace.yaml (含示例项目引用), 发 workspace.created。

    项目引用默认 = 自动发现 (managed projects 目录 ∪ examples 内置示例源);
    已存在且未 --force → 退出码 1; 引用项目配置损坏 → 退出码 1 (先解析后落盘,
    不留下半写配置)。只创建 workspace.yaml, 不复制/修改任何项目配置 (KISS)。
    """
    manager = _open_workspace_manager(ctx)
    with ctx.logger_scope() as logger:
        try:
            workspace, ev = manager.create_workspace(
                name=args.name, logger=logger, force=args.force,
            )
        except (WorkspaceExistsError, WorkspaceConfigError) as exc:
            raise _ws_cli_error(exc) from exc
    return {
        "ok": True,
        "workspace": workspace.to_dict(),
        "workspace_file": str(manager.workspace_path),
        "event_seq": ev.seq if ev else None,
    }


def cmd_workspace_show(ctx: FactoryContext, args: Any) -> dict:
    """factory workspace show — Workspace 详情 + 项目列表 (含状态), 发 workspace.viewed。

    退出码: 7 未初始化 (无 workspace.yaml); 1 配置损坏/引用项目缺失。
    """
    manager = _open_workspace_manager(ctx)
    try:
        workspace = manager.load_workspace()
    except (WorkspaceNotFoundError, WorkspaceConfigError) as exc:
        raise _ws_cli_error(exc) from exc
    with ctx.logger_scope() as logger:
        ev = logger.record(
            EventType.WORKSPACE_VIEWED, source=SOURCE, stage="viewed",
            action="show workspace", result="OK",
            payload={
                "name": workspace.name,
                "version": workspace.version,
                "projects": workspace.project_ids(),
                "projects_count": len(workspace.projects),
            },
        )
    return {
        "ok": True,
        "workspace": workspace.to_dict(),
        "workspace_file": str(manager.workspace_path),
        "event_seq": ev.seq,
    }


# ------------------------------------------------------------------ project 子命令 (Phase 5A + Phase 6A 增强)

def cmd_project_list(ctx: FactoryContext, args: Any) -> dict:
    """factory project list — 项目列表 (Project/Language/Status/Repository), 发 project.viewed。

    数据源 (Phase 6A 增强): 有 workspace → workspace.projects (注册列表, 含
    status/runtime_preferences 增强字段); 无 workspace → 回落扫描 examples
    (Phase 5A 兼容行为)。配置损坏 → 退出码 1 (不静默跳过)。
    """
    # ★ 2026-09-21 统一权威源（Founder 实测: `project list` 说 1 个(markpad, 示例源),
    #   `status` 说 3 个(org 项目库) ⇒ 同一问题两个答案 ✗ 违反"一数据一权威源"）。
    #   现在: 默认读 **org 项目库**（与 status 同源 ⇒ 两边必然一致）;
    #   想看工作区/示例那份, 显式 `--source workspace|examples`。
    _src = str(getattr(args, "source", "") or "").strip().lower()
    if _src in ("", "org"):
        from ai_factory_os.services.organization.projects import ProjectStore

        rows = ProjectStore(ctx.root / "org").list_projects() or []

        _notes = _project_notes(ctx.root, rows)
        out_rows = [{
            "name": str(getattr(r, "name", "") or getattr(r, "id", "")),
            "note": _notes.get(str(getattr(r, "id", "")), ""),
            "id": str(getattr(r, "id", "")),
            "status": str(getattr(r, "status", "") or "active"),
            "language": str(getattr(r, "language", "") or getattr(r, "project_type", "") or "-"),
            "repository": str(getattr(r, "repo_path", "") or ""),
            "tech_stack": [str(getattr(r, "project_type", "") or "")] if getattr(r, "project_type", "") else [],
        } for r in rows]
        return {"ok": True, "command": "project list", "count": len(out_rows),
                "source": "org 项目库（与 status 同源）", "projects": out_rows,
                "exit_code": 0, "args": args}
    manager = _open_workspace_manager(ctx)
    try:
        workspace = manager.load_workspace()
        projects = workspace.projects
        source, source_path = "workspace", str(manager.workspace_path)
    except WorkspaceNotFoundError:
        examples_dir = default_examples_dir()
        try:
            projects = discover_projects(examples_dir)
        except ProjectLoadError as exc:
            raise CliError(str(exc), exit_code=1) from exc
        source, source_path = "examples", str(examples_dir)
    except WorkspaceConfigError as exc:
        raise CliError(str(exc), exit_code=1) from exc
    with ctx.logger_scope() as logger:
        ev = logger.record(
            EventType.PROJECT_VIEWED, source=SOURCE, action="list projects", result="OK",
            payload={
                "count": len(projects),
                "source": source,
                "source_path": source_path,
                "projects": [getattr(p, "id", None) or p.name for p in projects],
            },
        )
    return {
        "ok": True, "count": len(projects),
        "projects": [p.to_dict() for p in projects],
        "source": source, "source_path": source_path,
        "examples_dir": source_path,  # 兼容 Phase 5A 输出键
        "event_seq": ev.seq,
    }


def _project_notes(root: Path, rows: list[Any]) -> dict[str, str]:
    """每个项目的**中文说明** —— 找不到就说没有, 绝不编 ✓。

    ★ 2026-09-21（Founder: "没有中文说明, 我都不知道是什么项目"）:
      来源优先级: ① org 记录里的 description/标题; ② 该项目**会话里的第一句需求**（真实原话, 截断显示）。
    """
    out: dict[str, str] = {}
    for r in rows or []:
        pid = str(getattr(r, "id", "") or "")
        if not pid:
            continue
        note = str(getattr(r, "description", "") or getattr(r, "title", "") or "").strip()
        if not note:
            try:
                # ★ 2026-09-24 修: 会话实际在**全局** `conversations/`（项目目录里没有 ✗）
                #   ⇒ 两处都找（全局优先, 项目目录兜底）, 只认属于本项目的会话 ✓
                files = []

                def _scan(_d: Path, *, strict: bool) -> None:
                    """strict=True ⇒ 只在**全局**目录用: 认不出归属的会话不认 ✗
                    （项目目录里的会话天然属于本项目 ⇒ 不要求带 project_id ✓）"""
                    for _f in sorted(_d.glob("*.json"), key=lambda q: q.stat().st_mtime):
                        try:
                            _j = json.loads(_f.read_text(encoding="utf-8"))
                        except Exception:  # noqa: BLE001
                            continue
                        _op = str(_j.get("project_id") or _j.get("project") or "")
                        if _op and _op != pid:
                            continue
                        if strict and not _op:
                            continue          # 全局目录里认不出归属的, 不认 ✗
                        files.append(_f)

                _scan(Path(root) / "conversations", strict=True)
                _scan(Path(root) / "projects" / pid / "conversations", strict=False)
                for f in files:
                    try:
                        d = json.loads(f.read_text(encoding="utf-8"))
                    except Exception:  # noqa: BLE001
                        continue
                    for m in (d.get("messages") or []):
                        if str(m.get("role")) in ("human", "user") and str(m.get("content") or "").strip():
                            note = " ".join(str(m["content"]).split())
                            break
                    if note:
                        break
            except Exception:  # noqa: BLE001 — 读不到就没说明, 不编
                note = ""
        out[pid] = note[:60]
    return out


def resolve_project_id(ctx: FactoryContext, token: str) -> str:
    """把「用户口中的项目」（id / 名字 / 仓库目录名 / 片段）统一解析成**项目 id**。

    ★ 2026-09-21（Founder 实测）: `project list` 列得出 community-library, 但
      `project show community-library` 说 "project not found" ✗、看树说 "任务树不存在" ✗
      —— **列得出来就该查得到**。权威源: org 项目库（与 `project list`/`status` 同源）。
    返回 "" = 没解析出来（调用方按平实信息报错, 不要编）。
    """
    try:
        from ai_factory_os.services.organization.projects import ProjectStore

        rows = ProjectStore(ctx.root / "org").list_projects() or []
    except Exception:  # noqa: BLE001 — 拿不到就当没解析出来
        return ""
    tk = str(token or "").strip().lower()
    if not tk:
        return ""

    # ★ 2026-09-25（Founder 实测:「不用命令直接说能不能进入」）:
    #   老板按**他自己的话**叫项目（"飞机大战"）而项目名是 plane-shooter ✗
    #   ⇒ **说明（需求原话）也必须能匹配** ✓（优先级最低 ⇒ 放最后 ✓ 不抢 id/名字的匹配 ✓）
    try:
        _notes = _project_notes(ctx.root, rows) or {}
    except Exception:  # noqa: BLE001
        _notes = {}

    def _note(r: Any) -> str:
        return str(_notes.get(str(getattr(r, "id", "") or ""), "") or "").lower()

    def _pid(r: Any) -> str:
        return str(getattr(r, "id", "") or "")

    def _name(r: Any) -> str:
        return str(getattr(r, "name", "") or "").lower()

    def _base(r: Any) -> str:
        return str(getattr(r, "repo_path", "") or "").rstrip("/").split("/")[-1].lower()

    for r in rows:                      # ① id
        if _pid(r).lower() == tk:
            return _pid(r)
    for r in rows:                      # ② 名字
        if _name(r) == tk:
            return _pid(r)
    for r in rows:                      # ③ 仓库目录名
        if _base(r) == tk:
            return _pid(r)
    for r in rows:                      # ④ 片段（用户常说 library, 不说 community-library）
        if tk and (_name(r).find(tk) >= 0 or _base(r).find(tk) >= 0 or tk in _pid(r).lower()):
            return _pid(r)
    for r in rows:                      # ⑤ 说明（需求原话 ⇒ 老板按他的话叫项目 ✓ 优先级最低）
        if tk and tk in _note(r):
            return _pid(r)
    return ""



def cmd_project_docs(ctx: FactoryContext, args: Any) -> dict:
    """factory project docs <项目> [--show <名字>] —— 按项目看文档（**只读** ✓）。

    ★ 2026-09-24（Founder: 「项目相关的文档」能不能查 ✓ 批准加这个只读入口）:
      此前的痛点: `project show` 只说"有几份" ✗、`factory product` 那一族只有**生成**子命令 ✗、
      产物记录里的 ref 是**悬空**的 `file:///docs/product.json` ✗ ⇒ 用户看不到任何内容 ✓。
      这里从**真源**读并把内容打出来（PRD 的 content / 产物的 metadata / 事实 / 仓库 md 的真实路径 ✓）。
    """
    name = str(getattr(args, "name", "") or "")
    pid = resolve_project_id(ctx, name)
    if not pid:
        raise CliError(f"project not found: {name}", exit_code=7)
    base = Path(ctx.root) / "projects" / pid
    want = str(getattr(args, "show", "") or "").strip().lower()

    docs: list[dict[str, Any]] = []
    # PRD（product_truth/prds.json: 条目里有 content/structured_content ✓）
    try:
        prds = json.loads((base / "product_truth" / "prds.json").read_text(encoding="utf-8"))
    except Exception:  # noqa: BLE001
        prds = {}
    for k, v in (prds or {}).items():
        docs.append({"kind": "prd", "id": str(k), "title": str(v.get("title") or ""),
                     "status": str(v.get("status") or ""), "source": "product_truth/prds.json",
                     "content": v.get("structured_content") or v.get("content") or {}})
    # 分析产物（artifacts.json: 内容在 metadata ✓; ref 可能是悬空的 ⇒ 如实标注 ✗）
    try:
        arts = json.loads((base / "artifacts.json").read_text(encoding="utf-8")).get("artifacts") or {}
    except Exception:  # noqa: BLE001
        arts = {}
    for a in (arts or {}).values():
        _ref = str(a.get("ref") or "")
        _dangling = _ref.startswith("file:///") and not Path(_ref.replace("file://", "")).exists()
        docs.append({"kind": str(a.get("type") or "artifact"), "id": str(a.get("id") or ""),
                     "title": "", "status": str(a.get("status") or ""),
                     "source": "artifacts.json", "content": a.get("metadata") or {},
                     "ref": _ref, "ref_dangling": bool(_dangling)})
    # 需求事实
    try:
        facts = json.loads((base / "knowledge" / "facts.json").read_text(encoding="utf-8")).get("facts") or []
    except Exception:  # noqa: BLE001
        facts = []
    # 仓库文档（真实路径 ✓ 可直接打开）
    repo_docs: list[str] = []
    _pid_repo = ""
    try:
        from ai_factory_os.services.organization.projects import ProjectStore

        _rec = next((r for r in ProjectStore(Path(ctx.root) / "org").list_projects() or []
                     if str(getattr(r, "id", "")) == pid), None)
        _pid_repo = str(getattr(_rec, "repo_path", "") or "") if _rec is not None else ""
        _rp = Path(_pid_repo) if _pid_repo else None
        if _rp and _rp.is_dir():
            repo_docs = sorted(str(q) for q in _rp.rglob("*.md") if ".git" not in q.parts)
    except Exception:  # noqa: BLE001
        repo_docs = []
    out: dict[str, Any] = {"ok": True, "command": "project docs", "project_id": pid,
                           "docs": docs, "facts": len(facts),
                           "repo_docs": repo_docs, "show": want}
    if want:
        picked = [d for d in docs if d["kind"] == want or d["id"].lower() == want]
        out["picked"] = picked
    return out

def cmd_project_show(ctx: FactoryContext, args: Any) -> dict:
    """factory project show <name> — 项目详情: 技术栈/状态/运行偏好/Agent/技能/工作流。

    数据源 (Phase 6A 增强): managed projects 目录优先, examples 兜底 (workspace
    是上层组织单位); 详情含 ProjectDef 增强字段 (status/runtime_preferences)。
    退出码: 7 项目不存在; 1 配置解析/校验失败; 0 成功。只读 (ADR-0013)。
    """
    # ★ 先走权威源（org 项目库）: 名字/id/仓库名/片段都能认 —— 列得出来就查得到
    _pid_org = resolve_project_id(ctx, str(getattr(args, "name", "") or ""))
    if _pid_org:
        try:
            from ai_factory_os.services.organization.projects import ProjectStore

            _rec = next((r for r in (ProjectStore(ctx.root / "org").list_projects() or [])
                         if str(getattr(r, "id", "")) == _pid_org), None)
            if _rec is not None:
                _repo = str(getattr(_rec, "repo_path", "") or "")
                _note = _project_notes(ctx.root, [_rec]).get(_pid_org, "")
                # ★ 2026-09-24（Founder 实测: 「不能进入到项目看详情」✗）:
                #   项目详情必须带上**它的任务树与进度** —— 否则用户看到"项目"却看不到"做到哪了" ✗
                _trees: list[dict[str, Any]] = []
                try:
                    from ai_factory_os.services.work import progress as _pg

                    # ★ 实测: leaf_rows 的字段是 `project`（不是 project_id ✗）
                    _rows = [r for r in _pg.leaf_rows(ctx.root)
                             if str(r.get("project") or r.get("project_id") or "") == _pid_org]
                    _by: dict[str, dict[str, Any]] = {}
                    for _r in _rows:
                        _b = _by.setdefault(str(_r.get("plan_id") or ""),
                                            {"plan_id": str(_r.get("plan_id") or ""), "leaves": 0, "done": 0})
                        _b["leaves"] += 1
                        # ★ 实测: 真实 status 是 done/todo/in_progress（不是 "completed" ✗）
                        if str(_r.get("status") or "") in ("done", "completed"):
                            _b["done"] += 1
                    for _b in _by.values():
                        _b["percent"] = round(100.0 * _b["done"] / max(_b["leaves"], 1), 1)
                    _trees = sorted(_by.values(), key=lambda x: str(x["plan_id"]))
                except Exception:  # noqa: BLE001 — 拿不到就不写, 不编 ✓
                    _trees = []
                # ★ 2026-09-24（Founder: "language 还是空" ✗）:
                #   库里存的是创建时的值（可能 unknown）⇒ 这里对仓库**实时识别**并展示 ✓
                #   只读命令不写库（ADR-0013）⇒ 只补显示, 不改数据 ✓
                _lang, _fw = "", ""
                try:
                    from ai_factory_os.services.execution.kernel.project_adoption import (
                        detect_framework as _df,
                    )
                    from ai_factory_os.services.execution.kernel.project_adoption import (
                        detect_language as _dl,
                    )

                    _lang = _dl(_repo) if _repo else ""
                    _fw = _df(_repo, _lang) if _repo else ""
                except Exception:  # noqa: BLE001 — 识别不了就不显示, 不编 ✗
                    _lang, _fw = "", ""
                # ★ 2026-09-24（Founder: 要"真实展示项目情况/任务情况/文档情况"✓）:
                #   下面全部从**真源文件**读, 读不到就如实留空 —— 绝不编 ✗
                _base = ctx.root / "projects" / _pid_org
                _prds: list[dict[str, Any]] = []
                try:
                    _pj = json.loads((_base / "product_truth" / "prds.json").read_text(encoding="utf-8"))
                    _prds = [{"id": str(k), "status": str(v.get("status") or ""),
                              "conversation_id": str(v.get("conversation_id") or "")}
                             for k, v in _pj.items()]
                except Exception:  # noqa: BLE001
                    _prds = []
                _facts = 0
                try:
                    _f = json.loads((_base / "knowledge" / "facts.json").read_text(encoding="utf-8"))
                    _facts = len(_f.get("facts") or [])
                except Exception:  # noqa: BLE001
                    _facts = 0
                _arts: list[dict[str, str]] = []
                try:
                    _aj = json.loads((_base / "artifacts.json").read_text(encoding="utf-8"))
                    for _a in (_aj.get("artifacts") or {}).values():
                        _arts.append({"id": str(_a.get("id") or ""), "type": str(_a.get("type") or ""),
                                      "ref": str(_a.get("ref") or "")})
                except Exception:  # noqa: BLE001
                    _arts = []
                # 树的**状态分布**（真实 status: done/todo/in_progress ✓）
                _dist: dict[str, int] = {}
                for _r in _rows:
                    _s = str(_r.get("status") or "?")
                    _dist[_s] = _dist.get(_s, 0) + 1
                # 仓库文档 + 自检脚本（读仓库 ✓）
                _docs: list[str] = []
                _verifs: list[str] = []
                _rp = Path(_repo) if _repo else None
                if _rp and _rp.is_dir():
                    _docs = sorted(str(q.relative_to(_rp)) for q in _rp.rglob("*.md")
                                   if ".git" not in q.parts)[:12]
                    _verifs = sorted(str(q.relative_to(_rp)) for q in _rp.rglob("verify-*.*")
                                     if ".git" not in q.parts)
                # ★ 2026-11-21（项目详情真实性审计）: 各字段改由 project_detail 诚实聚合，
                #   区分 present/empty/missing/unscanned/unknown/error —— 不再用 0 掩盖"查不到"。
                #   旧字段（trees/facts/prds/artifacts/repo_docs/agents…）**保持不变**以兼容调用方，
                #   新增 `detail` 携带状态证据，打印器据此措辞。
                try:
                    from ai_factory_os.services.organization import project_detail as _PD

                    _detail = _PD.build(ctx.root, _pid_org, repo_path=_repo, description=_note)
                except Exception as _dexc:  # noqa: BLE001 — 聚合失败要可见, 但不挡旧字段
                    _detail = {"error": f"{type(_dexc).__name__}: {_dexc}"}
                return {"ok": True, "command": "project show", "source": "org 项目库",
                        "trees": _trees, "detected_language": _lang, "detected_framework": _fw,
                        "prds": _prds, "facts": _facts, "artifacts": _arts,
                        "status_dist": _dist, "repo_docs": _docs, "verify_scripts": _verifs,
                        "detail": _detail,
                        # 打印器要的字段一个不少（实测: 少 description 就 KeyError ✗）
                        "project": {"name": str(getattr(_rec, "name", "") or _pid_org),
                                    "id": _pid_org, "project_id": _pid_org,
                                    "description": _note,
                                    "status": str(getattr(_rec, "status", "") or "active"),
                                    "language": str(getattr(_rec, "language", "") or "-"),
                                    "repository": _repo, "repo_path": _repo,
                                    "tech_stack": [str(getattr(_rec, "project_type", "") or "")]},
                        "agents": [], "skills": [], "workflows": [],
                        "exit_code": 0, "args": args}
        except Exception as _exc:  # noqa: BLE001
            # ★ 2026-11-21（审计）: 原来 `except: pass` 把项目库里**真实存在的记录**
            #   因为某一步查询失败（实测: TreeDuplicatedError）而整体丢弃，
            #   最后报「project not found」——**误导性极强**（项目明明在列表里）。
            #   现在：记录确实存在 ⇒ 用**最小信息**回退，并把失败原因如实带出去；
            #   只有当记录本身不存在时才落到老路径。
            import sys as _sys

            print(f"⚠ 项目 {_pid_org} 的详细查询部分失败（用最小信息回退）: "
                  f"{type(_exc).__name__}: {str(_exc)[:160]}", file=_sys.stderr)
            return {"ok": True, "command": "project show", "source": "org 项目库（降级）",
                    "detail": {"error": f"{type(_exc).__name__}: {_exc}"},
                    "trees": [], "detected_language": "", "detected_framework": "",
                    "prds": [], "facts": 0, "artifacts": [], "status_dist": {},
                    "repo_docs": [], "verify_scripts": [],
                    "project": {"name": _pid_org, "id": _pid_org, "project_id": _pid_org,
                                "description": "", "status": "active", "language": "-",
                                "repository": "", "repo_path": "", "tech_stack": []},
                    "agents": [], "skills": [], "workflows": [],
                    "exit_code": 0, "args": args}
    examples_dir = default_examples_dir()
    src = resolve_projects_root(ctx.root, args.name, examples_dir)
    if src is None:
        raise CliError(
            f"project not found: {args.name} "
            f"(no project.yaml in workspace projects or examples)",
            exit_code=7,
        )
    try:
        config = load_project(src, args.name)
    except ProjectLoadError as exc:
        raise CliError(str(exc), exit_code=1) from exc
    if config is None:  # resolve 已确认 project.yaml 存在, 理论不可达
        raise CliError(f"project not found: {args.name}", exit_code=7)
    with ctx.logger_scope() as logger:
        ev = logger.record(
            EventType.PROJECT_VIEWED, source=SOURCE, project_id=config.project.name,
            action="show project", result="OK",
            payload={
                "project": config.project.name,
                "language": config.project.language,
                "status": config.project.status,
                "agents": len(config.agents),
                "skills": len(config.skills),
                "workflows": len(config.workflows),
            },
        )
    return {
        "ok": True,
        "project": config.project.to_dict(),
        "agents": [a.to_dict() for a in config.agents],
        "skills": [s.to_dict() for s in config.skills],
        "workflows": [w.to_dict() for w in config.workflows],
        "examples_dir": str(src),
        "event_seq": ev.seq,
    }


# ------------------------------------------------------------------ git 子命令 (Phase 6C, ADR-0018)

_REMOTE_URL_PREFIXES = ("http://", "https://", "git@", "ssh://", "git://")


def _is_remote_url(repository: str) -> bool:
    """repository 是否远程 URL (仅本地路径可读; URL 失败安全转错误)。"""
    return repository.startswith(_REMOTE_URL_PREFIXES)


def _git_resolve_repository(ctx: FactoryContext, args: Any) -> str:
    """解析仓库路径: --repo 显式 > --project 的 project.yaml repository。

    退出码: 2 两者皆缺 (用法); 7 项目不存在; 1 无 repository / 远程 URL。
    """
    repo = getattr(args, "repo", None)
    if repo:
        return os.path.expanduser(repo)
    project_id = getattr(args, "project", None)
    if not project_id:
        raise CliError("specify --project or --repo", exit_code=2)
    definition = load_project_definition(ctx.root, project_id)
    if definition is None:
        raise CliError(f"project not found: {project_id}", exit_code=7)
    if not definition.repository:
        raise CliError(f"project has no repository configured: {project_id}", exit_code=1)
    if _is_remote_url(definition.repository):
        raise CliError(
            f"repository is a remote URL, not a local path: {definition.repository}",
            exit_code=1,
        )
    return os.path.expanduser(definition.repository)


def _open_git_service(ctx: FactoryContext, args: Any) -> GitService:
    """装配 GitService (只读 client + project 维度; store = <root>/git/changes.json)。

    GitChangeStore 显式传路径 (不依赖 cwd); task_store 不装配 — CLI git 命令
    是纯只读查询 (bind_task_change 关联经服务层 API, 任务校验由调用方负责)。
    """
    repository = _git_resolve_repository(ctx, args)
    return GitService(
        GitClient(repository),
        project_id=getattr(args, "project", None),
        changes_store=GitChangeStore(ctx.root / "git"),
    )


def cmd_git_status(ctx: FactoryContext, args: Any) -> dict:
    """factory git status — 仓库状态 (branch/current_commit/changes), 发 git.status.viewed。

    失败安全: 非 git 目录/命令缺失 → status.is_repo=False + error 摘要, 退出码
    仍为 0 (只读查询执行成功, 错误经输出呈现 — phase6c-status.md §失败安全)。
    唯一副作用 = 审计事件 (ADR-0002); Git 零写命令 (只读铁律)。
    """
    with ctx.logger_scope() as logger:
        service = _open_git_service(ctx, args)
        status = service.get_status()
        ev = logger.record(
            EventType.GIT_STATUS_VIEWED, source=SOURCE, project_id=args.project,
            stage="viewed", action="view git status",
            result="OK" if status.is_repo else "ERROR",
            payload={
                "repository": status.repository,
                "branch": status.branch,
                "current_commit": status.current_commit,
                "changes": len(status.changes),
                "is_repo": status.is_repo,
                "error": status.error,
            },
        )
    return {
        "ok": True,
        "status": status.to_dict(),
        "error": status.error,
        "event_seq": ev.seq,
    }


def cmd_git_diff(ctx: FactoryContext, args: Any) -> dict:
    """factory git diff — 工作区变更列表 (逐文件 + 行数 + task 关联), 发 git.change.detected。

    失败安全: 非 git 目录 → changes 空列表, 退出码 0 (错误经 status.error 输出
    由 status 命令呈现; 此处记录 error 字段供审计)。只读 (零写命令)。
    """
    with ctx.logger_scope() as logger:
        service = _open_git_service(ctx, args)
        changes = service.get_changes()
        status = service.get_status()
        ev = logger.record(
            EventType.GIT_CHANGE_DETECTED, source=SOURCE, project_id=args.project,
            stage="detected", action="view git diff", result="OK",
            payload={
                "repository": service.client.repository,
                "count": len(changes),
                "error": status.error,
            },
        )
    return {
        "ok": True,
        "count": len(changes),
        "changes": [c.to_dict() for c in changes],
        "error": status.error,
        "event_seq": ev.seq,
    }


def cmd_git_commits(ctx: FactoryContext, args: Any) -> dict:
    """factory git commits — 提交历史 (hash/message/branch/task), 发 git.commit.viewed。

    失败安全: 非 git 目录/空仓库 → commits 空列表, 退出码 0。只读 (零写命令)。
    """
    limit = getattr(args, "limit", None) or 20
    with ctx.logger_scope() as logger:
        service = _open_git_service(ctx, args)
        commits = service.get_commits(limit=limit)
        status = service.get_status()
        ev = logger.record(
            EventType.GIT_COMMIT_VIEWED, source=SOURCE, project_id=args.project,
            stage="viewed", action="view git commits", result="OK",
            payload={
                "repository": service.client.repository,
                "count": len(commits),
                "limit": limit,
                "hashes": [c.hash for c in commits[:20]],
                "error": status.error,
            },
        )
    return {
        "ok": True,
        "count": len(commits),
        "commits": [c.to_dict() for c in commits],
        "error": status.error,
        "event_seq": ev.seq,
    }


# ------------------------------------------------------------------ change 子命令 (Phase 6D, ADR-0019)

def _open_change_service(
    ctx: FactoryContext, args: Any, logger: Any = None,
) -> ChangeService:
    """装配 ChangeService (Commit 解析 / 路径分析 / L4 验证 / 快照关联)。

    仓库路径: --repo 显式 > 缺省工厂根目录 (ctx.root) — Change Intelligence 以
    任务为中心, 工厂根即仓库是单仓冒烟/常规场景; 非 git 目录由服务层失败安全
    (is_repo=False → L4 SKIP / commits 空), 不抛错 (ADR-0019 决策 8)。
    存储路径全部显式传 <root>/ 下 (change/snapshots.json + git/changes.json),
    不依赖 cwd (backend-developer skill: store 默认路径禁用 cwd 相对)。
    task_store 装配 → L4 路径匹配可读取任务标题; logger 装配 → 审计事件。
    """
    repo = getattr(args, "repo", None)
    repository = os.path.expanduser(repo) if repo else str(ctx.root)
    return ChangeService(
        client=GitClient(repository),
        task_store=ctx.open_task_store(),
        logger=logger,
        change_store=ChangeStore(ctx.root / "change"),
        git_changes_store=GitChangeStore(ctx.root / "git"),
    )


def _change_last_seq(logger) -> int | None:
    """当前事件库最后一条 seq (命令结果 event_seq 审计锚点)。"""
    events = logger.store.query()
    return events[-1].seq if events else None


def cmd_change_commits(ctx: FactoryContext, args: Any) -> dict:
    """factory change commits — 提交 + 任务关联解析 (message > execution > branch),
    发 git.commit.linked (命中) + git.commit.viewed (审计)。

    失败安全: 非 git 目录/空仓库 → commits 空, 退出码 0 (错误经 status 呈现)。
    只读: 零仓库写命令 (Git 只读铁律)。
    """
    limit = getattr(args, "limit", None) or 20
    with ctx.logger_scope() as logger:
        service = _open_change_service(ctx, args, logger)
        commits = service.parse_commits(limit=limit)
        status = service.client.status()
        ev = logger.record(
            EventType.GIT_COMMIT_VIEWED, source=SOURCE, stage="viewed",
            action="view change commits", result="OK",
            payload={
                "repository": service.client.repository,
                "count": len(commits),
                "limit": limit,
                "hashes": [c.hash for c in commits[:20]],
                "linked": [c.task_id for c in commits if c.task_id],
                "error": status.error,
            },
        )
    return {
        "ok": True,
        "count": len(commits),
        "commits": [c.to_dict() for c in commits],
        "error": status.error,
        "event_seq": ev.seq,
    }


def cmd_change_analyze(ctx: FactoryContext, args: Any) -> dict:
    """factory change analyze TASK_ID — 任务变更路径分析 (Files/Insertions/
    Deletions/Affected modules), 发 git.commit.linked (命中) + change.analyzed。

    禁 LLM (ADR-0019 决策 2): 全部确定性规则 (路径分段/模块推断/行数对账)。
    失败安全: 非 git 目录 → 空分析, 退出码 0 (L4 语义: 无 git 关联 → SKIP)。
    """
    with ctx.logger_scope() as logger:
        service = _open_change_service(ctx, args, logger)
        analysis = service.analyze(args.task_id)
        event_seq = _change_last_seq(logger)  # 须在作用域内取 (退出即关库)
    return {
        "ok": True,
        "task_id": args.task_id,
        "analysis": analysis.to_dict(),
        "event_seq": event_seq,
    }


def cmd_change_validate(ctx: FactoryContext, args: Any) -> dict:
    """factory change validate TASK_ID — L4 Change Validation (Task 描述 vs Git
    变更证据 → PASS/FAIL/SKIP), 发 change.validation.completed。

    退出码 (ADR-0019 决策 8): 0 PASS/SKIP (SKIP = 无 git 关联, 旧 Task 兼容,
    非失败) / 3 FAIL (变更证据与任务不符) / 1 ERROR (规则内部错误)。
    失败安全: 内部异常 → ERROR 结果 (不抛, 同 ValidationEngine 规则兜底语义)。
    """
    with ctx.logger_scope() as logger:
        service = _open_change_service(ctx, args, logger)
        result = service.validate(args.task_id)
        event_seq = _change_last_seq(logger)  # 须在作用域内取 (退出即关库)
    exit_code = 0 if result.status in ("PASS", "SKIP") else (3 if result.status == "FAIL" else 1)
    return {
        "ok": result.status == "PASS",
        "task_id": args.task_id,
        "result": result.to_dict(),
        "exit_code": exit_code,
        "event_seq": event_seq,
    }


# ------------------------------------------------------------------ change triggers / evaluate / workflows (Phase 6E, ADR-0020)

def _open_changeflow_engine(
    ctx: FactoryContext, args: Any, logger: Any, *, execute: bool,
) -> ChangeWorkflowEngine:
    """装配 ChangeWorkflowEngine (Phase 6E, ADR-0020)。

    复用不复制 (ADR-0020 决策 2): 规则输入 = ChangeService (L4 判定/关联提交/
    变更文件, repo 缺省 = 工厂根 — 同 change validate 模式); 触发 = WorkflowEngine
    /WorkflowStore (run 落盘 + 状态机校验); 执行 = orchestration.pipeline
    .execute_workflow 部分应用 (run 已 RUNNING → OrchestrationEngine._ensure_run
    续跑分支, 天然支持 target != task.workflow)。execute=False → 不装配 executor
    (纯评估 / workflows 查询命令, 零执行副作用)。
    """
    executor = None
    if execute:
        executor = partial(
            run_orchestration,
            workflow_store=WorkflowStore(ctx.workflows_dir),
            task_store=ctx.open_task_store(),
            agent_store=ctx.open_agent_store(),
            assignment_store=_open_assignment_store(ctx),
            runtime_store=_open_runtime_store(ctx),
            logger=logger,
        )
    return ChangeWorkflowEngine(
        triggers=ChangeTriggerRegistry(ctx.root / "changeflow"),
        task_store=ctx.open_task_store(),
        change_service=_open_change_service(ctx, args, logger),
        workflow_engine=_open_workflow_engine(ctx, logger),
        workflow_store=WorkflowStore(ctx.workflows_dir),
        runtime_registry=RuntimeRegistry(_open_runtime_store(ctx), logger=logger),
        executor=executor,
        logger=logger,
    )


def cmd_change_triggers_list(ctx: FactoryContext, args: Any) -> dict:
    """factory change triggers list — 触发器列表 (只读), 发 change.trigger.viewed。

    数据源 = ChangeTriggerRegistry (<root>/changeflow/triggers.json, 只读);
    失败安全: 文件缺失/损坏 → 空列表 (失败安全, 同 registry 语义)。
    """
    with ctx.logger_scope() as logger:
        registry = ChangeTriggerRegistry(ctx.root / "changeflow")
        triggers = registry.list()
        ev = record_change_trigger_viewed(logger, count=len(triggers))
    return {
        "ok": True,
        "count": len(triggers),
        "triggers": [t.to_dict() for t in triggers],
        "event_seq": ev.seq,
    }


def cmd_change_triggers_register(ctx: FactoryContext, args: Any) -> dict:
    """factory change triggers register — 注册变更触发器, 发 change.trigger.created。

    声明式驱动规则: 事件类型 (workflow.completed 等) + 项目/任务类型限定 +
    目标工作流; 目标工作流存在性在 evaluate 触发时校验 (注册只落盘, KISS)。
    冲突 id → CliError 退出码 1。
    """
    trigger = ChangeTrigger(
        id=args.id,
        event_type=args.event_type,
        project_id=args.project,
        task_type=args.task_type,
        required_validation=args.required_validation,
        target_workflow=args.target_workflow,
    )
    with ctx.logger_scope() as logger:
        registry = ChangeTriggerRegistry(ctx.root / "changeflow")
        try:
            trigger, ev = registry.register(trigger, logger=logger)
        except ChangeTriggerExistsError as exc:
            raise CliError(str(exc), exit_code=1) from exc
    return {
        "ok": True,
        "trigger": trigger.to_dict(),
        "event_seq": ev.seq if ev is not None else None,
    }


def cmd_change_evaluate(ctx: FactoryContext, args: Any) -> dict:
    """factory change evaluate TASK_ID — Change 规则评估 + 触发执行, 发
    change.trigger.evaluated (+ 触发成功 change.workflow.started/completed)。

    装配 executor=orchestration pipeline (ADR-0020 决策 3): 4 规则全 PASS → 启动
    target_workflow 运行实例并执行 (run 已 RUNNING 续跑分支); FAIL/SKIP/ERROR
    不触发。失败恢复不级联: 触发/执行失败 → ERROR 评估 (含 error), 不抛。
    退出码 (同 validate 契约): PASS/SKIP → 0 (SKIP = 无匹配触发器, 非失败) /
    FAIL → 3 / ERROR → 1。
    """
    execute = None if args.execute else False  # 默认执行 (executor 已装配)
    with ctx.logger_scope() as logger:
        engine = _open_changeflow_engine(ctx, args, logger, execute=execute is not False)
        evaluation = engine.evaluate(args.task_id)
        event_seq = _change_last_seq(logger)  # 须在作用域内取 (退出即关库)
    exit_code = (
        0 if evaluation.status in ("PASS", "SKIP")
        else (3 if evaluation.status == "FAIL" else 1)
    )
    return {
        "ok": evaluation.status == "PASS",
        "task_id": args.task_id,
        "evaluation": evaluation.to_dict(),
        "exit_code": exit_code,
        "event_seq": event_seq,
    }


def cmd_change_workflows(ctx: FactoryContext, args: Any) -> dict:
    """factory change workflows TASK_ID — 任务关联 workflow 链 (只读), 审计经
    change.trigger.viewed 之外由 engine 查询 (无写路径, 不发业务事件)。

    链 = 任务工作流 (task.workflow → 定义/运行实例) + 触发工作流
    (change.workflow.started 事件: target workflow/run_id/状态)。无记录 → 空链
    (CLI 输出占位)。失败安全: 任务不存在 → 空链。
    """
    with ctx.logger_scope() as logger:
        engine = _open_changeflow_engine(ctx, args, logger, execute=False)
        chain = engine.workflow_chain(args.task_id)
        event_seq = _change_last_seq(logger)
    return {
        "ok": True,
        "task_id": args.task_id,
        "count": len(chain),
        "chain": chain,
        "event_seq": event_seq,
    }


# ------------------------------------------------------------------ understand (Phase 7, ADR-0021)

def cmd_understand(ctx: FactoryContext, args: Any) -> dict:
    """factory understand <path> — 项目理解报告 (只读, 规则分析, 禁 LLM)。

    编排 = UnderstandingService.analyze (基本信息 → 文档检测 → 产物检测 →
    阶段识别 → 缺失分析 → 建议); 服务层发 understanding.started/completed
    (失败 → failed), 命令层发 understanding.viewed (ADR-0002 读命令审计,
    source="cli", 经 events.py 辅助 — 载荷键契约与 CLI --json 出口一致)。
    退出码: 0 成功 / 1 路径无效或内部错误 (UnderstandingError → CliError)。
    --stage: 仅输出阶段识别 (--json 时结果只含 stage 段)。
    只读铁律: 分析不写任何文件 (字节级只读性由 tests/understanding 守住)。
    """
    path = os.path.expanduser(args.path)
    with ctx.logger_scope() as logger:
        service = UnderstandingService(logger=logger)
        try:
            report = service.analyze(path)
            # ★ 第 5 件·监控不能骗人: 实时报告**落盘**（原来只打印 ⇒ 档案停在 adopt 的快照, 会误导）
            try:
                _aid = _persist_analysis(ctx.root, path, report)
            except Exception as exc:  # noqa: BLE001 — 落盘失败不影响报告
                _aid = ""
                print(f"⚠ 理解产物落盘失败（不影响报告）: {type(exc).__name__}: {str(exc)[:80]}",
                      file=sys.stderr)
        except UnderstandingError as exc:
            raise CliError(str(exc), exit_code=1) from exc
        present = [a.artifact for a in report.artifacts if a.present]
        record_understanding_viewed(
            logger,
            path=report.path,
            stage=report.stage.stage,
            confidence=report.stage.confidence,
            present=len(present),
            missing=len(report.missing.missing),
        )
        event_seq = _change_last_seq(logger)  # 须在作用域内取 (退出即关库)
    if getattr(args, "stage", False):
        return {
            "ok": True,
            "path": path,
            "stage": report.stage.to_dict(),
            "stage_only": True,
            "event_seq": event_seq,
        }
    return {
        "ok": True,
        "path": path,
        "report": report.to_dict(),
        "stage_only": False,
        "event_seq": event_seq,
    }


# ------------------------------------------------------------------ product (Phase 9A, ADR-0026)

def _open_product_service(ctx: FactoryContext, logger: Any):
    """装配 ProductService (延迟导入 product 包 — Removal Isolation: 删除
    product/ 不影响本模块加载, 同 provider 延迟导入模式)。"""
    from product.service import ProductService

    from ai_factory_os.services.work.product.store import ProductStore

    return ProductService(ProductStore(ctx.root / "product"), logger=logger)


def _product_last_seq(logger: Any, type_: Any) -> int | None:
    """最后一条指定类型事件的 seq (写命令 event_seq 审计锚点)。"""
    events = logger.store.query(event_type=type_)
    return events[-1].seq if events else None


def _product_errors():
    """延迟导入异常类 (Removal Isolation: 无顶层 product imports)。"""
    from product.service import ProductError, ProductNotFoundError

    return ProductError, ProductNotFoundError


#: 9c 终态决定值 → CLI 审计锚点事件 (decide 命令 event_seq; 9a 兼容事件
#: granted/denied 由服务层同时发出, 不参与 CLI 取序)。
_DECISION_EVENT = {
    "approved": EventType.APPROVAL_APPROVED,
    "rejected": EventType.APPROVAL_REJECTED,
    "changes_requested": EventType.APPROVAL_CHANGES_REQUESTED,
    "delegated": EventType.APPROVAL_DELEGATED,
}


def cmd_product_idea_create(ctx: FactoryContext, args: Any) -> dict:
    """factory product idea create — 创建想法 (发 idea.created, source=product)。

    同步落 product_idea Artifact (Artifact 抽象: Idea 即 Artifact, 任何 Artifact
    可申请审批 — 返回 artifact_id 供 approval request 使用)。
    """
    with ctx.logger_scope() as logger:
        service = _open_product_service(ctx, logger)
        idea = service.create_idea(
            args.title,
            description=args.description or "",
            goals=_parse_csv(args.goals) if getattr(args, "goals", None) else [],
            created_by="cli",
        )
        artifact = service.get_artifact_by_idea(idea.id)
        event_seq = _product_last_seq(logger, EventType.IDEA_CREATED)
    return {
        "ok": True,
        "idea": idea.to_dict(),
        "artifact": artifact.to_dict() if artifact is not None else None,
        "event_seq": event_seq,
    }


def cmd_product_idea_list(ctx: FactoryContext, args: Any) -> dict:
    """factory product idea list — 想法列表 (发 idea.viewed, source=cli 审计)。"""
    from product.events import record_idea_viewed

    with ctx.logger_scope() as logger:
        service = _open_product_service(ctx, logger)
        ideas = service.list_ideas()
        record_idea_viewed(logger, count=len(ideas))
        event_seq = _product_last_seq(logger, EventType.IDEA_VIEWED)
    return {"ok": True, "count": len(ideas), "ideas": [i.to_dict() for i in ideas], "event_seq": event_seq}


def cmd_product_idea_show(ctx: FactoryContext, args: Any) -> dict:
    """factory product idea show <id> — 想法详情 (发 idea.viewed; 未找到 → 退出码 7)。"""
    from product.events import record_idea_viewed

    ProductError, ProductNotFoundError = _product_errors()
    with ctx.logger_scope() as logger:
        service = _open_product_service(ctx, logger)
        try:
            idea = service.get_idea(args.idea_id)
        except ProductNotFoundError as exc:
            raise CliError(str(exc), exit_code=7) from exc
        artifact = service.get_artifact_by_idea(idea.id)
        record_idea_viewed(logger, count=1, idea_id=idea.id)
        event_seq = _product_last_seq(logger, EventType.IDEA_VIEWED)
    return {
        "ok": True,
        "idea": idea.to_dict(),
        "artifact": artifact.to_dict() if artifact is not None else None,
        "event_seq": event_seq,
    }


def cmd_product_approval_request(ctx: FactoryContext, args: Any) -> dict:
    """factory product approval request <artifact_id> [--gate prd|ui|architecture]
    — 申请审批: 任何 Artifact 可申请 (发 approval.required; 关联 workflow 暂停)。

    门解析: --gate 显式指定 (门 id == artifact_type); 缺省按 artifact.type 匹配
    默认门 (prd/ui mandatory, architecture recommended); 无门 → 退出码 1。
    artifact 不存在 → 退出码 7。
    """
    ProductError, ProductNotFoundError = _product_errors()
    with ctx.logger_scope() as logger:
        service = _open_product_service(ctx, logger)
        try:
            request = service.request_approval(
                args.artifact_id,
                gate_id=getattr(args, "gate", None),
                by=getattr(args, "by", None) or "cli",
                note=getattr(args, "note", None),
            )
        except ProductNotFoundError as exc:
            raise CliError(str(exc), exit_code=7) from exc
        except ProductError as exc:
            raise CliError(str(exc), exit_code=1) from exc
        event_seq = _product_last_seq(logger, EventType.APPROVAL_REQUIRED)
    return {"ok": True, "approval": request.to_dict(), "event_seq": event_seq}


def cmd_product_approval_decide(ctx: FactoryContext, args: Any) -> dict:
    """factory product approval decide <request_id> approve|reject|changes_requested|delegate
    [--comment] [--by] — 审批决定 (发 approval.approved/rejected/changes_requested/delegated;
    approved 产生 Product Decision Artifact)。

    CLI 动词 → 服务层终态值映射 (Phase 9a 教训: 动词 ≠ 领域终态值); "deny" 为 9a
    兼容别名 → denied → 服务层映射 rejected (ADR-0028 决策 1)。状态机: pending →
    终态 (不可重复 decide, 重复决定 → 退出码 1); request 不存在 → 退出码 7。
    """
    ProductError, ProductNotFoundError = _product_errors()
    # CLI 动词 → 服务层语义终态值 (状态机契约; deny 保留 9a 兼容别名)
    decision_value = {
        "approve": "approved",
        "reject": "rejected",
        "changes_requested": "changes_requested",
        "delegate": "delegated",
        "deny": "denied",  # 9a 遗留别名 → 服务层映射 rejected
    }[args.decision]
    with ctx.logger_scope() as logger:
        service = _open_product_service(ctx, logger)
        try:
            request, decision, decision_artifact = service.decide_approval(
                args.request_id,
                decision_value,
                by=args.by or "cli",
                comment=args.comment or "",
            )
        except ProductNotFoundError as exc:
            raise CliError(str(exc), exit_code=7) from exc
        except ProductError as exc:
            raise CliError(str(exc), exit_code=1) from exc
        # Phase 9d (ADR-0029): 生命周期联动 — 审批终态同步生命周期 (approval 阶段
        # approved → 决策链记录 + 阶段完成 + 推进; 非 approved → 停留)。无生命
        # 周期 → no-op (9c 既有流程不变, 零回归)。
        engine = _open_lifecycle_engine(ctx, logger)
        lifecycle = engine.handle_approval_outcome(request.idea_id)
        # 9c 终态事件 (approval.approved/rejected/changes_requested/delegated) 为
        # CLI 审计锚点; 9a 兼容事件 (granted/denied) 由服务层同时发出, 不在此取序
        event_seq = _product_last_seq(logger, _DECISION_EVENT[decision.decision])
    # ★ 2026-09-22（Founder 点单第 6 件）: decision 域经验落点
    #   如实说明: 这里记的是"**做过的决策**"（id/类型/事件号）; 真实结果要等回头看 —— 那是下文 ✓
    #   所以 score 用**中性 0.5**, 不编"决策有多好" ✗; 失败安全 ✓
    try:
        from ai_factory_os.services.learning.types import Evidence, EvidenceSource

        with ctx.logger_scope() as _lg_d:
            _an_d = _open_experience_analyzer(ctx, _lg_d)
            if _an_d is not None:
                _an_d.record_experience(
                    subject_id=str(getattr(decision, "id", "") or "decision"),
                    subject_type="decision",
                    task_type=str(getattr(decision, "decision", "") or "decision")[:60],
                    capability=[],
                    result="success",
                    score=0.5,
                    evidence=[Evidence(source_type=EvidenceSource.EVENT,
                                       source_id=str(event_seq) if event_seq else "",
                                       description="决策事件（本决策的审计锚点）")],
                )
    except Exception:  # noqa: BLE001 — 失败安全 ✓
        pass
    return {
        "ok": True,
        "approval": request.to_dict(),
        "decision": decision.to_dict(),
        "product_decision": decision_artifact.to_dict() if decision_artifact is not None else None,
        "lifecycle": lifecycle.to_dict() if lifecycle is not None else None,
        "event_seq": event_seq,
    }


def cmd_product_approval_list(ctx: FactoryContext, args: Any) -> dict:
    """factory product approval list [--pending] [--status <status>] — 审批清单
    (发 approval.viewed 审计; --status 过滤 = Approval Queue 视图)。"""
    from product.events import record_approval_viewed

    status = getattr(args, "status", None)
    pending_only = getattr(args, "pending", False)
    with ctx.logger_scope() as logger:
        service = _open_product_service(ctx, logger)
        requests = service.list_approvals(pending_only=pending_only, status=status)
        record_approval_viewed(logger, count=len(requests), pending_only=pending_only, status=status)
        event_seq = _product_last_seq(logger, EventType.APPROVAL_VIEWED)
    return {
        "ok": True,
        "count": len(requests),
        "approvals": [r.to_dict() for r in requests],
        "event_seq": event_seq,
    }


def cmd_product_approval_history(ctx: FactoryContext, args: Any) -> dict:
    """factory product approval history <artifact_id> — Artifact 审批历史
    (全部请求 + 决定联表, 按 requested_at 升序; 发 approval.viewed 审计)。

    artifact 不存在 → 退出码 7; 无请求 → 空历史 (count 0)。
    """
    from product.events import record_approval_viewed

    ProductError, ProductNotFoundError = _product_errors()
    with ctx.logger_scope() as logger:
        service = _open_product_service(ctx, logger)
        try:
            history = service.approval_history(args.artifact_id)
        except ProductNotFoundError as exc:
            raise CliError(str(exc), exit_code=7) from exc
        record_approval_viewed(logger, count=len(history), artifact_id=args.artifact_id)
        event_seq = _product_last_seq(logger, EventType.APPROVAL_VIEWED)
    return {
        "ok": True,
        "artifact_id": args.artifact_id,
        "count": len(history),
        "history": history,
        "event_seq": event_seq,
    }


def cmd_product_workflow_start(ctx: FactoryContext, args: Any) -> dict:
    """factory product workflow start <idea_id> — 启动产品工作流 (发 product.workflow.started)。

    idea 不存在 → 退出码 7; 已启动 → 退出码 1 (一个 idea 至多一个 run)。
    """
    ProductError, ProductNotFoundError = _product_errors()
    with ctx.logger_scope() as logger:
        service = _open_product_service(ctx, logger)
        try:
            workflow = service.start_workflow(args.idea_id)
        except ProductNotFoundError as exc:
            raise CliError(str(exc), exit_code=7) from exc
        except ProductError as exc:
            raise CliError(str(exc), exit_code=1) from exc
        event_seq = _product_last_seq(logger, EventType.PRODUCT_WORKFLOW_STARTED)
    return {"ok": True, "workflow": workflow.to_dict(), "event_seq": event_seq}


def cmd_product_workflow_status(ctx: FactoryContext, args: Any) -> dict:
    """factory product workflow status <idea_id> — 工作流状态 (发 product.workflow.status_viewed)。

    无工作流 → 退出码 7。
    """
    from product.events import record_workflow_status_viewed

    ProductError, ProductNotFoundError = _product_errors()
    with ctx.logger_scope() as logger:
        service = _open_product_service(ctx, logger)
        try:
            workflow = service.workflow_status(args.idea_id)
        except ProductNotFoundError as exc:
            raise CliError(str(exc), exit_code=7) from exc
        record_workflow_status_viewed(logger, workflow=workflow)
        event_seq = _product_last_seq(logger, EventType.PRODUCT_WORKFLOW_STATUS_VIEWED)
    return {"ok": True, "workflow": workflow.to_dict(), "event_seq": event_seq}


def cmd_product_workflow_resume(ctx: FactoryContext, args: Any) -> dict:
    """factory product workflow resume <idea_id> — 手动恢复暂停的工作流
    paused → running (发 approval.resumed reason=manual)。

    通用决策系统的恢复入口: 审批终态 (rejected/changes_requested) 后用户决定
    不重审直接推进时使用。无工作流 → 退出码 7; 未暂停 → 退出码 1。
    """
    ProductError, ProductNotFoundError = _product_errors()
    with ctx.logger_scope() as logger:
        service = _open_product_service(ctx, logger)
        try:
            workflow = service.workflow_resume(args.idea_id)
        except ProductNotFoundError as exc:
            raise CliError(str(exc), exit_code=7) from exc
        except ProductError as exc:
            raise CliError(str(exc), exit_code=1) from exc
        event_seq = _product_last_seq(logger, EventType.APPROVAL_RESUMED)
    return {"ok": True, "workflow": workflow.to_dict(), "event_seq": event_seq}


# ------------------------------------------------------------------ product generate/experience (Phase 9B, ADR-0027)


def _open_product_generator(ctx: FactoryContext, logger: Any, *,
                            experience_store: Any = None,
                            explicit_provider: str | None = None):
    """装配 ProductGenerator (延迟导入 product + providers — Removal Isolation)。

    生成编排复用 Phase 8: CostAwareSelector (默认能力/成本基线 + UsageStore 实测
    统计) + BUILTIN_PROVIDER_ADAPTERS 实现映射; 删除 providers 包 → selector/
    adapters/usage_store 为 None → generate 抛明确错误 (配置缺口响亮暴露, 同
    dashboard --view provider 删包模式)。experience_store 独立装配 (product 包内,
    删 providers 不影响经验记录)。
    """
    from product.experience import ExperienceStore
    from product.generation import ProductGenerator
    from product.service import ProductService

    from ai_factory_os.services.work.product.store import ProductStore

    service = ProductService(ProductStore(ctx.root / "product"), logger=logger)
    try:
        from providers.adapters import build_provider_adapters
        from providers.definitions import DEFAULT_CAPABILITY_PROFILES, DEFAULT_COST_MODELS
        from providers.selector import CostAwareSelector
        from providers.usage import stats_by_provider

        from ai_factory_os.infrastructure.llm.providers.registry import ProviderRegistry

        registry = ProviderRegistry(_open_provider_store(ctx), logger=logger)
        selector = CostAwareSelector(
            registry, DEFAULT_CAPABILITY_PROFILES, DEFAULT_COST_MODELS,
            usage_stats=stats_by_provider(
                _open_provider_usage_store(ctx).list(), period="all",
            ),
        )
        # ★ 2026-11-22（P-075）: 不再只注入 BUILTIN_PROVIDER_ADAPTERS（只有 hermes）。
        #   改为按 providers.json 装配：hermes 走 subprocess，其余走统一 HTTP 执行入口。
        adapters = build_provider_adapters(ctx.root)
        usage_store = _open_provider_usage_store(ctx)
    except ImportError:
        selector = adapters = usage_store = None
    return ProductGenerator(
        service, logger=logger,
        selector=selector, adapters=adapters, usage_store=usage_store,
        experience_store=experience_store if experience_store is not None else ExperienceStore(ctx.root / "product"),
        # ★ 2026-11-22（F1）: 统一路由决策（首选）；取不到才回退 selector（已登记遗留）
        router_decision=_route_for_task(ctx, task=None, explicit=explicit_provider),
    )


def cmd_product_generate(ctx: FactoryContext, args: Any) -> dict:
    """factory product generate <idea_id> --type research|prd|ui [--provider <id>]
    — AI 生成产品 Artifact (TaskRequirement → CostAwareSelector → ProviderAdapter)。

    选择: --provider 显式覆盖 (未注册/禁用 → 退出码 1); 缺省经 CostAwareSelector
    推荐 (能力过滤 + 配置优先 + 成本排序, 复用 Phase 8, 禁硬编码)。产出 Artifact
    (GeneratedArtifactContext + Lineage) + PRD/UI 自动申请审批 (mandatory, 生成后
    等待人工批准)。事件链: product.generation.started → provider.selected →
    provider.execution.started|completed → product.generation.completed →
    approval.required。退出码: 0 成功 / 1 无 Provider/无 Adapter/生成失败/无效类型
    / 2 用法 / 7 idea 未找到。无 Provider 可用 → 明确错误 (不静默)。
    """
    ProductError, ProductNotFoundError = _product_errors()
    with ctx.logger_scope() as logger:
        generator = _open_product_generator(
            ctx, logger, explicit_provider=getattr(args, "provider", None))
        try:
            result = generator.generate(
                args.idea_id,
                args.type,
                provider_id=getattr(args, "provider", None),
                created_by="cli",
            )
        except ProductNotFoundError as exc:
            raise CliError(str(exc), exit_code=7) from exc
        except ProductError as exc:
            raise CliError(str(exc), exit_code=1) from exc
        event_seq = _product_last_seq(logger, EventType.PRODUCT_GENERATION_COMPLETED)
    return {
        "ok": True,
        "artifact": result.artifact.to_dict(),
        "context": result.context.to_dict(),
        "approval": result.approval_request.to_dict() if result.approval_request is not None else None,
        "provider_id": result.provider_id,
        "recommendation": result.recommendation,
        "event_seq": event_seq,
    }


def cmd_product_experience_list(ctx: FactoryContext, args: Any) -> dict:
    """factory product experience list [--artifact-type X] — 生成经验清单 (发
    product.experience.viewed 审计; ADR-0002: 所有 CLI 行为必须产生 Event)。"""
    from product.events import record_experience_viewed

    with ctx.logger_scope() as logger:
        generator = _open_product_generator(ctx, logger)
        experiences = generator.list_experiences(
            artifact_type=getattr(args, "artifact_type", None),
        )
        record_experience_viewed(
            logger, count=len(experiences),
            artifact_type=getattr(args, "artifact_type", None),
        )
        event_seq = _product_last_seq(logger, EventType.PRODUCT_EXPERIENCE_VIEWED)
    return {
        "ok": True,
        "count": len(experiences),
        "experiences": [e.to_dict() for e in experiences],
        "event_seq": event_seq,
    }


def cmd_product_experience_record(ctx: FactoryContext, args: Any) -> dict:
    """factory product experience record <artifact_id> --rating 1-5 [--comment]
    [--approved true|false] — 记录人工对生成产物的经验 (数据接口, 不实现优化逻辑)。

    从 Artifact Lineage 推导 provider_id/confidence/generated_at; 落 ExperienceStore
    + 发 product.experience.recorded。artifact 不存在 → 退出码 7; 经验库未装配 →
    退出码 1。rating 越界 (非 1-5) → 模型校验错误 → 退出码 1。
    """
    ProductError, ProductNotFoundError = _product_errors()
    with ctx.logger_scope() as logger:
        generator = _open_product_generator(ctx, logger)
        try:
            experience = generator.record_experience(
                args.artifact_id,
                rating=args.rating,
                comment=getattr(args, "comment", None) or "",
                approved=getattr(args, "approved", None),
                by=getattr(args, "by", None) or "cli",
            )
        except ProductNotFoundError as exc:
            raise CliError(str(exc), exit_code=7) from exc
        except ProductError as exc:
            raise CliError(str(exc), exit_code=1) from exc
        event_seq = _product_last_seq(logger, EventType.PRODUCT_EXPERIENCE_RECORDED)
    return {"ok": True, "experience": experience.to_dict(), "event_seq": event_seq}


# ------------------------------------------------------------------ product lifecycle (Phase 9d, ADR-0029)


def _open_lifecycle_engine(ctx: FactoryContext, logger: Any, *, task_store: Any = None):
    """装配 ProductLifecycleEngine (延迟导入 product + tasks — Removal Isolation)。

    task_store: task 阶段经 TaskStore.create 生成 Core Task (复用既有 API, 禁
    修改 Core); 缺省按 ctx.root/tasks 装配 — task 阶段无 task_store 时引擎
    响亮报错 (配置缺口, 同 9b 装配点模式)。
    """
    from product.lifecycle import ProductLifecycleEngine
    from product.service import ProductService

    from ai_factory_os.services.work.product.store import ProductStore

    service = ProductService(ProductStore(ctx.root / "product"), logger=logger)
    ts = task_store if task_store is not None else TaskStore(ctx.root / "tasks")
    return ProductLifecycleEngine(
        ProductStore(ctx.root / "product"), service, task_store=ts, logger=logger,
    )


def cmd_product_lifecycle_start(ctx: FactoryContext, args: Any) -> dict:
    """factory product lifecycle start <idea_id> [--template software_project]
    — 启动生命周期 (发 product.lifecycle.started + product.stage.entered)。

    idea 不存在 → 退出码 7; 已启动/模板未注册 → 退出码 1。启动后当前阶段 =
    首阶段 (idea — product_idea Artifact 已存在, 可直接 advance)。
    """
    ProductError, ProductNotFoundError = _product_errors()
    with ctx.logger_scope() as logger:
        engine = _open_lifecycle_engine(ctx, logger)
        try:
            lifecycle = engine.start_lifecycle(
                args.idea_id,
                template=getattr(args, "template", None) or "software_project",
                by="cli",
            )
        except ProductNotFoundError as exc:
            raise CliError(str(exc), exit_code=7) from exc
        except ProductError as exc:
            raise CliError(str(exc), exit_code=1) from exc
        event_seq = _product_last_seq(logger, EventType.PRODUCT_LIFECYCLE_STARTED)
    return {
        "ok": True,
        "lifecycle": lifecycle.to_dict(),
        "current_stage": (
            lifecycle.current_stage.to_dict() if lifecycle.current_stage is not None else None
        ),
        "event_seq": event_seq,
    }


def cmd_product_lifecycle_status(ctx: FactoryContext, args: Any) -> dict:
    """factory product lifecycle status <idea_id> — 生命周期状态: 当前阶段/
    待审批/产物/决策链/下一步动作 (发 product.lifecycle.status_viewed 审计)。

    无生命周期 → 退出码 7。Dashboard Lifecycle View 与 CLI status 消费同一
    快照形状 (engine.status)。
    """
    from product.events import record_lifecycle_status_viewed

    ProductError, ProductNotFoundError = _product_errors()
    with ctx.logger_scope() as logger:
        engine = _open_lifecycle_engine(ctx, logger)
        try:
            snapshot = engine.status(args.idea_id)
        except ProductNotFoundError as exc:
            raise CliError(str(exc), exit_code=7) from exc
        record_lifecycle_status_viewed(
            logger, lifecycle=snapshot["lifecycle"]["id"] and _load_lifecycle_for_view(ctx, logger, args.idea_id),
        )
        event_seq = _product_last_seq(logger, EventType.PRODUCT_LIFECYCLE_STATUS_VIEWED)
    return {"ok": True, **snapshot, "event_seq": event_seq}


def _load_lifecycle_for_view(ctx: FactoryContext, logger: Any, idea_id: str):
    """status 读审计的 lifecycle 对象 (从 store 重取, 事件 payload 需领域对象)。"""
    from ai_factory_os.services.work.product.store import ProductStore

    return ProductStore(ctx.root / "product").get_lifecycle_by_idea(idea_id)


def cmd_product_lifecycle_advance(ctx: FactoryContext, args: Any) -> dict:
    """factory product lifecycle advance <idea_id> — 手动推进当前阶段 (非 approval
    阶段; 发 product.stage.completed + product.stage.entered)。

    artifact_generation 阶段须先有产物 (product generate --type <type>); decision
    阶段须前序决策链完整; task 阶段生成 task_plan + Core Task (TaskStore.create)
    并完成生命周期。approval 阶段 → 退出码 1 (经审批决定推进, 见 decide 联动);
    无生命周期 → 退出码 7; 生命周期非 running → 退出码 1。
    """
    ProductError, ProductNotFoundError = _product_errors()
    with ctx.logger_scope() as logger:
        engine = _open_lifecycle_engine(ctx, logger)
        try:
            lifecycle = engine.advance(args.idea_id, by="cli")
        except ProductNotFoundError as exc:
            raise CliError(str(exc), exit_code=7) from exc
        except ProductError as exc:
            raise CliError(str(exc), exit_code=1) from exc
        event_seq = _product_last_seq(logger, EventType.PRODUCT_STAGE_COMPLETED)
    return {
        "ok": True,
        "lifecycle": lifecycle.to_dict(),
        "current_stage": (
            lifecycle.current_stage.to_dict() if lifecycle.current_stage is not None else None
        ),
        "event_seq": event_seq,
    }


def cmd_product_lifecycle_templates(ctx: FactoryContext, args: Any) -> dict:
    """factory product lifecycle templates — 生命周期模板列表 (声明式解析; 发
    product.lifecycle.templates_viewed 审计, ADR-0002)。"""
    from product.events import record_lifecycle_templates_viewed

    with ctx.logger_scope() as logger:
        engine = _open_lifecycle_engine(ctx, logger)
        templates = engine.templates()
        record_lifecycle_templates_viewed(
            logger, count=len(templates),
            template_names=[t["name"] for t in templates],
        )
        event_seq = _product_last_seq(logger, EventType.PRODUCT_LIFECYCLE_TEMPLATES_VIEWED)
    return {
        "ok": True,
        "count": len(templates),
        "templates": templates,
        "event_seq": event_seq,
    }


# ------------------------------------------------------------------ Phase 10A-2: Intelligence Decision (ADR-0031)


def _open_intelligence_engine(ctx: FactoryContext, logger: Any, approval_service: Any = None):
    """装配 DecisionIntelligence (延迟导入 intelligence 包 — Removal Isolation:
    删除 intelligence/ 不影响本模块加载, 同 product/provider 延迟导入模式)。"""
    from ai_factory_os.services.learning.decision import DecisionIntelligence
    from ai_factory_os.services.learning.store import DecisionStore

    return DecisionIntelligence(
        DecisionStore(ctx.root / "intelligence"),
        logger=logger,
        approval_service=approval_service,
    )


def _intelligence_last_seq(logger: Any, type_: Any) -> int | None:
    """最后一条指定类型事件的 seq (写命令 event_seq 审计锚点)。"""
    events = logger.store.query(event_type=type_)
    return events[-1].seq if events else None


def _parse_evidence_spec(spec: str) -> dict:
    """解析证据规格 TYPE:ID[:DESC] (六来源: artifact/event/experience/
    external_data/human_input/provider_output) → Evidence 字段 dict。"""
    parts = spec.split(":", 2)
    if len(parts) < 2 or not parts[0] or not parts[1]:
        raise CliError(
            f"evidence must be TYPE:ID[:DESC], got {spec!r} "
            f"(types: artifact/event/experience/external_data/human_input/provider_output)",
            exit_code=2,
        )
    return {
        "source_type": parts[0],
        "source_id": parts[1],
        "description": parts[2] if len(parts) > 2 else "",
    }


def _parse_option_spec(spec: str) -> dict:
    """解析选项规格 NAME:SCORE[:reason[:EVIDENCE]]。

    - SCORE: 0-1 单值 (context 评估分) 或四因素逗号分隔
      capability,cost,performance,experience (规则评分输入, 每项 0-1)。
    - reason: 选项描述/理由 (可选)。
    - EVIDENCE: 可选证据引用 TYPE:ID[:DESC] (缺省继承 context 证据链)。
    """
    parts = spec.split(":", 3)
    if len(parts) < 2 or not parts[0] or not parts[1]:
        raise CliError(
            f"option must be NAME:SCORE[:reason[:EVIDENCE]], got {spec!r} "
            f"(SCORE = 0-1 or capability,cost,performance,experience)",
            exit_code=2,
        )
    name, score_part = parts[0], parts[1]
    reason = parts[2] if len(parts) > 2 else ""
    evidence_ref = parts[3] if len(parts) > 3 else None
    option: dict = {"id": name, "name": name, "description": reason}
    if "," in score_part:
        values = [float(v) for v in score_part.split(",")]
        if len(values) != 4:
            raise CliError(
                f"option {name!r}: SCORE must be 0-1 or 4 factors "
                f"capability,cost,performance,experience, got {score_part!r}",
                exit_code=2,
            )
        option["factors"] = dict(zip(("capability", "cost", "performance", "experience"), values))
    else:
        option["score"] = float(score_part)
    if evidence_ref:
        option["evidence"] = [_parse_evidence_spec(evidence_ref)]
    return option


def _build_decision_context(args: Any) -> dict:
    """组装 DecisionContext 字段 dict (CLI 输入 → 模型):

    - --context FILE: JSON 基座 (subject/decision_type/objective/constraints/
      options/evidence_sources/approval), CLI 显式标志逐字段覆盖, 列表标志
      (--option/--evidence/--constraint) 追加。
    - --option/--evidence/--constraint: 追加式。
    - --approval-artifact: 9c 审批绑定点 (高风险时经 ApprovalGate 提交请求)。
    """
    base: dict = {}
    context_file = getattr(args, "context", None)
    if context_file:
        import json
        from pathlib import Path

        path = Path(context_file)
        if not path.exists():
            raise CliError(f"context file not found: {context_file}", exit_code=7)
        try:
            base = json.loads(path.read_text(encoding="utf-8"))
        except json.JSONDecodeError as exc:
            raise CliError(f"invalid context file {context_file}: {exc}", exit_code=1) from exc
        if not isinstance(base, dict):
            raise CliError(f"context file must contain a JSON object: {context_file}", exit_code=1)

    fields: dict = dict(base)
    if args.type:
        fields["decision_type"] = args.type
    if args.subject:
        fields["subject"] = args.subject
    if args.objective:
        fields["objective"] = args.objective

    options = list(fields.get("available_options") or [])
    options.extend(_parse_option_spec(s) for s in getattr(args, "option", None) or [])
    if options:
        fields["available_options"] = options

    constraints = list(fields.get("constraints") or [])
    constraints.extend(getattr(args, "constraint", None) or [])
    if constraints:
        fields["constraints"] = constraints

    evidence = list(fields.get("evidence_sources") or [])
    evidence.extend(_parse_evidence_spec(s) for s in getattr(args, "evidence", None) or [])
    if evidence:
        fields["evidence_sources"] = evidence

    artifact = getattr(args, "approval_artifact", None)
    if artifact:
        binding = dict(fields.get("approval") or {})
        binding["artifact_id"] = artifact
        if getattr(args, "gate", None):
            binding["gate"] = args.gate
        fields["approval"] = binding
    return fields


def cmd_intelligence_decision_create(ctx: FactoryContext, args: Any) -> dict:
    """factory intelligence decision create — 决策链: 分析→选项→评分→推荐→
    风险→Approval (发 intelligence.decision.* 事件; 高风险经 9c ApprovalGate
    提交审批, approval_request_id 回填)。

    选项评分: 规则四因素加权 (capability/cost/performance/experience, 不绑定
    LLM); 禁无证据: context 无证据 → 拒绝创建。--approval-artifact 指定
    product Artifact id 作为 9c 审批绑定点 (仅高风险决策提交请求)。
    """
    from ai_factory_os.services.learning.decision import DecisionIntelligenceError, NoEvidenceError
    from ai_factory_os.services.learning.types import DecisionContext

    with ctx.logger_scope() as logger:
        approval_service = None
        if getattr(args, "approval_artifact", None):
            from product.service import ProductService

            from ai_factory_os.services.work.product.store import ProductStore

            approval_service = ProductService(
                ProductStore(ctx.root / "product"), logger=logger
            )
        engine = _open_intelligence_engine(ctx, logger, approval_service)
        try:
            context = DecisionContext.model_validate(_build_decision_context(args))
            decision = engine.decide(context)
        except NoEvidenceError as exc:
            raise CliError(str(exc), exit_code=1) from exc
        except DecisionIntelligenceError as exc:
            raise CliError(str(exc), exit_code=1) from exc
        result = engine.result(decision)
        event_seq = _intelligence_last_seq(logger, EventType.INTELLIGENCE_DECISION_CREATED)
    return {
        "ok": True,
        "decision": decision.to_dict(),
        "result": result.to_dict(),
        "event_seq": event_seq,
    }


# ------------------------------------------------------------------ Phase 10A-3: Intelligence Recommend (ADR-0032)


def _parse_candidate_spec(spec: str) -> dict:
    """解析候选规格 ID:CAP:PERF:COST:EXP[:TYPE]。

    - 前 4 值: 四因素 0-1 (capability/performance/cost/experience — 规则评分
      输入, 每项 0-1)。
    - 可选第 6 段 TYPE: 四类型 (provider/agent/skill/workflow, 缺省 provider)。
    """
    parts = spec.split(":")
    if len(parts) < 5 or not parts[0].strip():
        raise CliError(
            f"candidate must be ID:CAP:PERF:COST:EXP[:TYPE], got {spec!r} "
            f"(four factors 0-1; TYPE = provider/agent/skill/workflow, default provider)",
            exit_code=2,
        )
    cid = parts[0].strip()
    try:
        cap, perf, cost, exp = (float(v) for v in parts[1:5])
    except ValueError as exc:
        raise CliError(
            f"candidate {cid!r}: factors must be numbers, got {spec!r}", exit_code=2
        ) from exc
    candidate: dict = {
        "id": cid,
        "capability": cap,
        "performance": perf,
        "cost": cost,
        "experience": exp,
    }
    if len(parts) > 5:
        ctype = parts[5].strip()
        if ctype not in ("provider", "agent", "skill", "workflow"):
            raise CliError(
                f"candidate {cid!r}: unknown type {ctype!r} "
                f"(provider/agent/skill/workflow)",
                exit_code=2,
            )
        candidate["type"] = ctype
    return candidate


def _parse_weights(spec: str | None) -> dict[str, float] | None:
    """解析推荐权重 W1:W2:W3:W4 (capability:performance:cost:experience)。

    None → 缺省 0.35:0.30:0.20:0.15 (引擎 normalize 归一)。
    """
    if not spec:
        return None
    parts = spec.split(":")
    if len(parts) != 4:
        raise CliError(
            f"--weights must be W1:W2:W3:W4 "
            f"(capability:performance:cost:experience), got {spec!r}",
            exit_code=2,
        )
    try:
        values = [float(v) for v in parts]
    except ValueError as exc:
        raise CliError(f"--weights must be numbers, got {spec!r}", exit_code=2) from exc
    return dict(zip(("capability", "performance", "cost", "experience"), values))


def _build_recommendation_context(args: Any) -> dict:
    """组装 RecommendationContext 字段 dict (CLI 输入 → 模型)。"""
    fields: dict = {"task_type": args.task}
    caps = getattr(args, "capability", "") or ""
    if caps.strip():
        fields["required_capabilities"] = [
            c.strip() for c in caps.split(",") if c.strip()
        ]
    constraints = getattr(args, "constraint", None) or []
    if constraints:
        fields["constraints"] = list(constraints)
    candidates = [
        _parse_candidate_spec(s) for s in getattr(args, "candidate", None) or []
    ]
    if candidates:
        fields["candidates"] = candidates
    if getattr(args, "budget", None) is not None:
        fields["budget"] = args.budget
    if getattr(args, "quality", None) is not None:
        fields["quality_target"] = args.quality
    artifact = getattr(args, "approval_artifact", None)
    if artifact:
        binding: dict = {"artifact_id": artifact}
        if getattr(args, "gate", None):
            binding["gate"] = args.gate
        fields["approval"] = binding
    return fields


def cmd_intelligence_recommend(ctx: FactoryContext, args: Any) -> dict:
    """factory intelligence recommend — 多因素评分推荐 (能力/性能/成本/经验,
    权重配置化; Reasoning 解释正负向; 冷启动中性; **只推荐不执行**)。

    - 候选: --candidate ID:CAP:PERF:COST:EXP[:TYPE] (四类型统一抽象, 缺省
      provider); 过滤: --quality 能力门槛 / --budget 成本分门槛。
    - 权重: --weights W1:W2:W3:W4 (capability:performance:cost:experience,
      缺省 0.35:0.30:0.20:0.15)。
    - Decision 集成 (10A-2 复用): 生成 Decision Artifact (recommendation 类型);
      高风险 (requires_approval) + --approval-artifact → 9c ApprovalGate 提交
      审批请求, approval_request_id 回填。
    - 发 intelligence.recommendation.* 事件链 (started → candidate.evaluated×N
      → explained → completed; 落库时含 recommendation.created)。
    """
    from ai_factory_os.services.learning.decision import DecisionIntelligenceError
    from ai_factory_os.services.learning.recommend import (
        RecommendationEngine,
        RecommendationEngineError,
    )
    from ai_factory_os.services.learning.store import (
        DecisionStore,
        ExperienceStore,
        RecommendationStore,
    )
    from ai_factory_os.services.learning.types import RecommendationContext

    with ctx.logger_scope() as logger:
        approval_service = None
        if getattr(args, "approval_artifact", None):
            from product.service import ProductService

            from ai_factory_os.services.work.product.store import ProductStore

            approval_service = ProductService(
                ProductStore(ctx.root / "product"), logger=logger
            )
        engine = RecommendationEngine(
            RecommendationStore(ctx.root / "intelligence"),
            logger=logger,
            weights=_parse_weights(getattr(args, "weights", None)),
            # ★ 接上 ExperienceStore —— 否则 Experience×0.15 那一项恒 0（我上一条实测发现的写读断层）
            experience_store=ExperienceStore(ctx.root / "intelligence"),
            approval_service=approval_service,
        )
        try:
            context = RecommendationContext.model_validate(
                _build_recommendation_context(args)
            )
            result = engine.recommend(context)
            decision = engine.to_decision(result, context)
            if decision is not None:
                DecisionStore(ctx.root / "intelligence").save(decision)
        except (RecommendationEngineError, DecisionIntelligenceError) as exc:
            # DecisionIntelligenceError = to_decision 审批绑定失败 (9c 集成,
            # 独立异常层级) — 同为推荐链可预期错误, 响亮转 CLI rc 1
            raise CliError(str(exc), exit_code=1) from exc
        event_seq = _intelligence_last_seq(
            logger, EventType.INTELLIGENCE_RECOMMENDATION_COMPLETED
        )
    return {
        "ok": True,
        "recommendation": result.to_dict(),
        "decision": decision.to_dict() if decision is not None else None,
        "event_seq": event_seq,
    }


# ------------------------------------------------------------------ Phase 10A-4: Intelligence Experience (ADR-0033)


def _open_experience_analyzer(ctx: FactoryContext, logger: Any):
    """装配 ExperienceAnalyzer (延迟导入 intelligence 包 — Removal Isolation:
    删除 intelligence/ 不影响模块加载, 命令调用时响亮失败, 同 product/provider
    模式)。"""
    from ai_factory_os.services.learning.experience import ExperienceAnalyzer
    from ai_factory_os.services.learning.store import ExperienceStore

    return ExperienceAnalyzer(
        ExperienceStore(ctx.root / "intelligence"),
        logger=logger,
    )


def cmd_intelligence_experience_list(ctx: FactoryContext, args: Any) -> dict:
    """factory intelligence experience list [--subject-type X] [--subject-id Y]
    — 经验记录清单 (只读查询, 发 intelligence.viewed 审计; ADR-0002: 所有 CLI
    行为必须产生 Event)。

    - 过滤: --subject-type (六域 provider/agent/skill/workflow/project/decision)
      / --subject-id (经验对象 id, 如 hermes)。
    - 只读不执行: 列表不修改任何状态/权重/配置 (经验分析 ≠ 自我修改)。
    """
    from ai_factory_os.services.learning.events import record_intelligence_viewed

    with ctx.logger_scope() as logger:
        analyzer = _open_experience_analyzer(ctx, logger)
        experiences = analyzer.records(
            subject_type=getattr(args, "subject_type", None),
            subject_id=getattr(args, "subject_id", None),
        )
        record_intelligence_viewed(
            logger, view="experience", count=len(experiences)
        )
        event_seq = _intelligence_last_seq(logger, EventType.INTELLIGENCE_VIEWED)
    return {
        "ok": True,
        "count": len(experiences),
        "experiences": [e.to_dict() for e in experiences],
        "event_seq": event_seq,
    }


def cmd_intelligence_experience_evaluate(ctx: FactoryContext, args: Any) -> dict:
    """factory intelligence experience evaluate --task T [--capability C] —
    任务评估: 基于历史经验推荐执行资源 (发 intelligence.task.evaluated)。

    - --task: 任务类型 (如 development/testing); --capability: 逗号分隔能力
      清单 (如 code,reasoning) — 按 task_type+capability 过滤历史经验。
    - 输出 TaskEvaluation: 按 subject_type 分组的推荐 (agent/provider/skill,
      有效分 ≥ 0.5 中性门槛, 每类封顶 5 个) + 置信度 + 风险 (冷启动/负经验
      主导/低置信度)。
    - 只读评估: 不触发任何任务/Provider 切换/执行 (经验分析 ≠ 自我修改)。
    """
    from ai_factory_os.services.learning.evaluate import TaskEvaluator
    from ai_factory_os.services.learning.types import TaskRequirement

    with ctx.logger_scope() as logger:
        caps = [
            c.strip() for c in (getattr(args, "capability", "") or "").split(",") if c.strip()
        ]
        from ai_factory_os.services.learning.store import ExperienceStore

        store = ExperienceStore(ctx.root / "intelligence")
        evaluator = TaskEvaluator(store, logger=logger)
        requirement = TaskRequirement(
            task_type=args.task,
            required_capabilities=caps,
        )
        evaluation = evaluator.evaluate(requirement)
        event_seq = _intelligence_last_seq(logger, EventType.INTELLIGENCE_TASK_EVALUATED)
    return {
        "ok": True,
        "evaluation": evaluation.to_dict(),
        "event_seq": event_seq,
    }


# ------------------------------------------------------------------ Phase 11A: Human Console (ADR-0034)


def _open_console_service(ctx: FactoryContext) -> Any:
    """装配 Human Console 只读视图（新地基 services/metrics/console_view.ConsoleView）。

    ★ 2026-09-15: 老区 factory-console 包已整体删除 ⇒ 本函数**不再依赖它**。
      历史沿革: 原先找 REPO_ROOT/"factory-console" 目录（已删）⇒ 命令永远报"未安装";
      后改为按包名 import（pyproject 映射）⇒ 现包也没了。
      现在: 直接用新地基视图, 全部 store 依赖可选（缺任一 → 该域空数据, 失败安全）。
    """
    # 只读聚合装配（全部可选; 延迟导入 Core 包保 Removal Isolation）。
    from ai_factory_os.infrastructure.events.store import EventStore
    from ai_factory_os.infrastructure.llm.providers.registry import ProviderRegistry
    from ai_factory_os.plugins.agents.registry import AgentRegistry
    from ai_factory_os.services.learning.store import (
        DecisionStore,
        ExperienceStore,
        RecommendationStore,
    )
    from ai_factory_os.services.metrics.console_view import ConsoleView
    from ai_factory_os.services.organization.projects import ProjectStore
    from ai_factory_os.services.work.product.store import ProductStore

    return ConsoleView(
        root=ctx.root,
        workspace_manager=_open_workspace_manager(ctx),
        task_store=ctx.open_task_store(),
        agent_registry=AgentRegistry(ctx.open_agent_store()),
        product_store=ProductStore(ctx.root / "product"),
        decision_store=DecisionStore(ctx.root / "intelligence"),
        recommendation_store=RecommendationStore(ctx.root / "intelligence"),
        experience_store=ExperienceStore(ctx.root / "intelligence"),
        usage_store=_open_provider_usage_store(ctx),
        provider_registry=ProviderRegistry(_open_provider_store(ctx)),
        event_store=EventStore(ctx.root / "factory.db"),
        project_store=ProjectStore(ctx.root / "org"),
    )


def cmd_console_dashboard(ctx: FactoryContext, args: Any) -> dict:
    """factory console dashboard — Human Console 七域汇总 (只读, 发
    console.dashboard.viewed 审计)。

    七域 (phase11a-status.md §范围): projects / approvals / agents /
    decisions / cost / experience / activity — ConsoleService.dashboard()
    一次装配只读快照。只读铁律: 本命令唯一的副作用是审计事件, 不自动
    执行/不自动批准 (决策权永远在 9c Approval 状态机)。
    """
    from ai_factory_os.infrastructure.events.types import EventType

    with ctx.logger_scope() as logger:
        service = _open_console_service(ctx)
        if service is None:
            raise CliError("factory-console 未安装 (缺 factory-console/ 包)", exit_code=7)
        dashboard = service.dashboard(recent_limit=getattr(args, "limit", 10))
        event_seq = None
        ev = logger.record(
            EventType.CONSOLE_DASHBOARD_VIEWED,
            source=SOURCE,
            stage="viewed",
            action="view console dashboard",
            result="OK",
            payload={
                # ★ 2026-09-15: dashboard 现为 dict（新区 ConsoleView 只读视图）
                "projects": len(dashboard["projects"]),
                "pending_approvals": sum(
                    1 for a in dashboard["approvals"] if str(a.get("status")) == "pending"),
                "running_agents": sum(
                    1 for a in dashboard["agents"] if str(a.get("status")) == "WORKING"),
                "decisions": len(dashboard["decisions"]),
                "total_cost": round(float((dashboard["cost"] or {}).get("total_cost", 0.0)), 6),
                "experiences": int((dashboard["experience"] or {}).get("total", 0)),
                "events": len(dashboard["activity"]),
            },
        )
        if ev is not None:
            event_seq = ev.seq
    return {
        "ok": True,
        "dashboard": dashboard,   # 新区视图已是 dict
        "event": "console.dashboard.viewed",
        "event_seq": event_seq,
    }


def cmd_console_approvals(ctx: FactoryContext, args: Any) -> dict:
    """factory console approvals — 待人工审批清单 (只读, 发 console.viewed 审计)。

    Console 只读不决定: 打开审批 ≠ 决定审批 — approve/reject/
    changes_requested/delegated 决策权永远在 9c Approval 状态机
    (product approval decide), 本命令零写操作。
    """
    from ai_factory_os.infrastructure.events.types import EventType

    with ctx.logger_scope() as logger:
        service = _open_console_service(ctx)
        if service is None:
            raise CliError("factory-console 未安装 (缺 factory-console/ 包)", exit_code=7)
        approvals = service.list_approvals()
        pending_only = bool(getattr(args, "pending", False))
        if pending_only:
            approvals = [a for a in approvals if a["status"] == "pending"]
        event_seq = None
        ev = logger.record(
            EventType.CONSOLE_VIEWED,
            source=SOURCE,
            stage="viewed",
            action="view console approvals",
            result="OK",
            payload={
                "view": "approvals",
                "count": len(approvals),
                "pending": sum(1 for a in approvals if a["status"] == "pending"),
                "pending_only": pending_only,
            },
        )
        if ev is not None:
            event_seq = ev.seq
    return {
        "ok": True,
        "approvals": approvals,       # 新区 ConsoleView 已是 dict 列表
        "count": len(approvals),
        "pending": sum(1 for a in approvals if a["status"] == "pending"),
        "pending_only": pending_only,
        "event": "console.viewed",
        "event_seq": event_seq,
    }


# ------------------------------------------------------------------ demo (Phase 13A: Demo Productization)


def cmd_demo_markpad(ctx: FactoryContext, args: Any) -> dict:
    """factory demo markpad — MarkPad 完整生命周期演示 (Phase 13A)。

    从 examples/markpad-demo/ 读 idea.json/requirements.json → 临时工厂根
    (tempfile.mkdtemp, 不依赖 /tmp 固定路径) → 注入 Mock Provider (Phase 12B
    模式, MockSelector + MockAdapter 只生成内容) → 跑完整生命周期
    (idea→research→prd→[approve]→ui→[approve]→architecture→task→experience)。

    生命周期/审批/决策/Task/经验全部走真实逻辑 (demo 是调用链, 不是新架构);
    输出每个阶段 Artifact/Event/Decision 日志; --json 输出完整摘要。
    退出码: 0 成功 / 1 演示失败 (输入缺失/编排失败) / 2 用法。
    """
    from demo.markpad import DemoError, run_markpad_demo

    try:
        return run_markpad_demo(
            demo_dir=getattr(args, "demo_dir", None),
            approver=getattr(args, "approver", None) or "shenlongze",
            keep_root=bool(getattr(args, "keep_root", False)),
        )
    except DemoError as exc:
        raise CliError(str(exc), exit_code=1) from exc


# ------------------------------------------------------------------ org (Phase 16A: factory-org Extension, ADR-0036)
#
# factory-org 是独立 Extension 包 (factory-org/org/)。org 命令复用 org/cli.py
# 的 cmd_* 函数 (单一实现零复制): 本文件只做延迟装配 + 分发, 零顶层 imports
# org (Removal Isolation — 删 factory-org 不影响 Factory 其余命令, 同
# factory-console 模式)。


def _factory_org_pkg_dir() -> Any:
    """★ 2026-09-15 修: 旧 `factory-org/` 目录已随迁移删除（现由
    ai_factory_os.services.organization.cli 承担）⇒ 不再做目录检查。
    原先的 `REPO_ROOT/"factory-org"` 检查恒为 None ⇒ org 类命令全误报"未安装"。
    """
    return True


def _open_org_cli() -> Any:
    """延迟 import factory-org/org.cli (包名 `org`, 把 factory-org/ 挂 sys.path)。

    未安装/导入失败 → None (调用方报 CliError 7 未找到 — 同 factory-console
    装配点模式, 配置缺口响亮暴露; Factory 其余命令零感知)。
    """
    import sys

    pkg_dir = _factory_org_pkg_dir()
    if pkg_dir is None:
        return None
    if str(pkg_dir) not in sys.path:
        sys.path.insert(0, str(pkg_dir))
    try:
        from ai_factory_os.services.organization import cli as _org_cli

        return _org_cli     # F821: 原写 org.cli ✗ 名字不存在 ✓
    except ImportError:
        return None


def _org_call(ctx: FactoryContext, args: Any, fn_name: str) -> dict:
    """org 命令统一装配点: 缺 factory-org 包 → rc 7 (响亮配置缺口)。"""
    module = _open_org_cli()
    if module is None:
        raise CliError("factory-org 未安装 (缺 factory-org/ 包)", exit_code=7)
    return getattr(module, fn_name)(ctx.root, args)


def cmd_org_company_create(ctx: FactoryContext, args: Any) -> dict:
    """factory org company create — 模板实例化公司 (org.company.created 链)。"""
    return _org_call(ctx, args, "cmd_company_create")


def cmd_org_company_show(ctx: FactoryContext, args: Any) -> dict:
    """factory org company show — 公司详情 + 部门/角色 (org.company.viewed)。"""
    return _org_call(ctx, args, "cmd_company_show")


def cmd_org_employee_hire(ctx: FactoryContext, args: Any) -> dict:
    """factory org employee hire — 入职 (org.employee.joined 链)。"""
    return _org_call(ctx, args, "cmd_employee_hire")


def cmd_org_employee_list(ctx: FactoryContext, args: Any) -> dict:
    """factory org employee list — 员工清单 (org.employee.viewed)。"""
    return _org_call(ctx, args, "cmd_employee_list")


def cmd_org_authority_check(ctx: FactoryContext, args: Any) -> dict:
    """factory org authority check — 权限校验 Default Deny (org.authority.checked)。"""
    return _org_call(ctx, args, "cmd_authority_check")


def cmd_org_knowledge_add(ctx: FactoryContext, args: Any) -> dict:
    """factory org knowledge add — 知识入库 (org.knowledge.bound)。"""
    return _org_call(ctx, args, "cmd_knowledge_add")


def cmd_org_knowledge_list(ctx: FactoryContext, args: Any) -> dict:
    """factory org knowledge list — 公司知识清单 (org.knowledge.viewed)。"""
    return _org_call(ctx, args, "cmd_knowledge_list")


# ------------------------------------------------------------------ exec (Phase A: factory-exec Extension, ADR-0037)
#
# factory-exec 是独立 Extension 包 (factory-exec/exec/)。exec 命令复用 exec/cli.py
# 的 cmd_exec_* 函数 (单一实现零复制): 本文件只做延迟装配 + 分发, 零顶层 imports
# exec (Removal Isolation — 删 factory-exec 不影响 Factory 其余命令, 同
# factory-org/factory-console 模式)。


def _factory_exec_pkg_dir() -> Any:
    """★ 2026-09-15 修: 旧 `factory-exec/` 目录已随迁移删除（`exec` 包经
    compat_aliases 指向 ai_factory_os.services.execution.kernel）⇒ 不再做目录检查。
    原先的检查恒为 None ⇒ exec 类命令全误报"未安装"。
    """
    return True


def _open_exec_cli() -> Any:
    """延迟 import factory-exec/exec.cli (包名 `exec`, 把 factory-exec/ 挂 sys.path)。

    未安装/导入失败 → None (调用方报 CliError 7 未找到 — 同 factory-org
    装配点模式, 配置缺口响亮暴露; Factory 其余命令零感知)。
    """
    import sys

    pkg_dir = _factory_exec_pkg_dir()
    if pkg_dir is None:
        return None
    if str(pkg_dir) not in sys.path:
        sys.path.insert(0, str(pkg_dir))
    try:
        import exec.cli

        return exec.cli
    except ImportError:
        return None


def _exec_call(ctx: FactoryContext, args: Any, fn_name: str) -> dict:
    """exec 命令统一装配点: 缺 factory-exec 包 → rc 7 (响亮配置缺口)。"""
    module = _open_exec_cli()
    if module is None:
        raise CliError("factory-exec 未安装 (缺 factory-exec/ 包)", exit_code=7)
    return getattr(module, fn_name)(ctx.root, args)


def cmd_exec_run(ctx: FactoryContext, args: Any) -> dict:
    """factory exec run — 执行请求 → Runtime (沙箱 + patch + 产物 + org.execution.* 链)。"""
    return _exec_call(ctx, args, "cmd_exec_run")


def cmd_exec_status(ctx: FactoryContext, args: Any) -> dict:
    """factory exec status — 执行结果清单/详情 (org.execution.viewed 审计)。"""
    return _exec_call(ctx, args, "cmd_exec_status")


def cmd_exec_approval_approve(ctx: FactoryContext, args: Any) -> dict:
    """factory exec approval approve — 审批通过 (org.execution.approved)。"""
    return _exec_call(ctx, args, "cmd_exec_approval_approve")


def cmd_exec_approval_deny(ctx: FactoryContext, args: Any) -> dict:
    """factory exec approval deny — 审批拒绝 (comment 反馈; 不发 approved 事件)。"""
    return _exec_call(ctx, args, "cmd_exec_approval_deny")


def cmd_exec_approval_apply(ctx: FactoryContext, args: Any) -> dict:
    """factory exec approval apply — 应用已批准 patch (未批 → 硬拒绝; org.execution.applied)。"""
    return _exec_call(ctx, args, "cmd_exec_approval_apply")


def cmd_exec_approval_list(ctx: FactoryContext, args: Any) -> dict:
    """factory exec approval list — 审批记录清单 (org.execution.viewed 审计)。"""
    return _exec_call(ctx, args, "cmd_exec_approval_list")

# ------------------------------------------------------------------ Provider 配置引导（照 Hermes/OpenClaw 标准）

#: 预置 provider 模板（引导用: 选一个即可, 不用背 base_url）
PROVIDER_PRESETS: dict[str, dict[str, Any]] = {
    "1": {"id": "deepseek", "label": "DeepSeek（性价比高）",
          "base_url": "https://api.deepseek.com/v1/chat/completions",
          "models": ["deepseek-chat", "deepseek-reasoner"], "env": "DEEPSEEK_API_KEY"},
    "2": {"id": "openai", "label": "OpenAI（GPT 系列）",
          "base_url": "https://api.openai.com/v1/chat/completions",
          "models": ["gpt-4o", "gpt-4o-mini"], "env": "OPENAI_API_KEY"},
    "3": {"id": "anthropic", "label": "Anthropic（Claude 系列）",
          "base_url": "https://api.anthropic.com/v1/messages",
          "models": ["claude-sonnet-4-20250514"], "env": "ANTHROPIC_API_KEY"},
    "4": {"id": "moonshot", "label": "Moonshot / Kimi",
          "base_url": "https://api.moonshot.cn/v1/chat/completions",
          "models": ["moonshot-v1-8k", "moonshot-v1-32k"], "env": "MOONSHOT_API_KEY"},
    "5": {"id": "custom", "label": "自定义（OpenAI 兼容端点）",
          "base_url": "", "models": [], "env": ""},
}


def _ask(prompt: str, default: str = "") -> str:
    """交互式问一句（stdin 关了/非 tty ⇒ 返回默认值, 不阻塞脚本）。"""
    import sys

    if not sys.stdin.isatty():
        return default
    try:
        got = input(f"  {prompt}" + (f" [{default}]: " if default else ": ")).strip()
    except (EOFError, KeyboardInterrupt):
        print()
        return default
    return got or default


def cmd_provider_add(ctx: FactoryContext, args: Any) -> dict:
    """factory provider add —— 配置引导（照 Hermes `setup model` / OpenClaw `configure`）。

    ★ 三步走（与 Hermes 一致: 交互式 + 非交互参数都支持）:
      ① 选 provider（预设模板或自定义）
      ② 提供 key ⇒ **只写进环境变量, 不落 providers.json**（本仓铁律: key 只存 env）
      ③ **试连**（真调一次）⇒ 通过才落库（避免"配了但不能用"）
    """
    noninteractive = bool(getattr(args, "non_interactive", False)) or not sys.stdin.isatty()
    pid = str(getattr(args, "provider_id", "") or "")
    base_url = str(getattr(args, "base_url", "") or "")
    models = [m.strip() for m in str(getattr(args, "models", "") or "").split(",") if m.strip()]
    env_name = str(getattr(args, "env", "") or "")
    key = str(getattr(args, "key", "") or "")
    preset: dict[str, Any] = {}

    if not noninteractive and not pid:
        print("\n  配置 LLM provider（照 Hermes 的三步: 选 → 填 key → 试连）\n")
        for k, v in PROVIDER_PRESETS.items():
            print(f"    {k}. {v['label']}")
        pick = _ask("选一个 (1-5)", "1")
        preset = PROVIDER_PRESETS.get(pick) or PROVIDER_PRESETS["1"]
        pid = str(preset.get("id") or "")
        if pid == "custom":
            pid = _ask("provider id（如 myllm）", "myllm")
            base_url = _ask("base_url（OpenAI 兼容的 /chat/completions）", base_url)
            models = [m.strip() for m in _ask("模型名（逗号分隔）", "").split(",") if m.strip()]
            env_name = _ask("环境变量名（存 key）", f"{pid.upper()}_API_KEY")
        else:
            base_url = base_url or str(preset.get("base_url") or "")
            models = models or list(preset.get("models") or [])
            env_name = env_name or str(preset.get("env") or f"{pid.upper()}_API_KEY")
        if not key and not os.environ.get(env_name):
            key = _ask(f"粘贴 {env_name} 的值（不会写进 providers.json）", "")
    else:
        env_name = env_name or f"{pid.upper().replace('-', '_')}_API_KEY" if pid else env_name

    if not pid:
        raise CliError("缺少 provider id（非交互模式请用 --id）", exit_code=2)
    if not env_name:
        env_name = f"{pid.upper().replace('-', '_')}_API_KEY"

    # ② key 落环境（★ 不进 providers.json）
    key_written = ""
    if key:
        key_written = _write_env_key(env_name, key, root=ctx.root)
        os.environ[env_name] = key            # 本次进程内立即可用（便于试连）
    have_key = bool(os.environ.get(env_name)) or bool(_read_env_key(ctx.root, env_name))

    # ③ 落库 + **可选真实试连**（★ P0.2: 不再硬编码成功）
    #
    # 两处状态必须分开报, 不许混:
    #   SAVED              = providers.json 写入成功（本地事实）
    #   CREDENTIAL_PRESENT = 能解析出 key（本地事实）
    #   CONNECTION_SUCCESS = 真实 HTTP 请求有响应（远端事实 ← 只有它算"通了"）
    #   MODEL_CALL_SUCCESS = 真实模型返回了内容（远端事实 ← 最高级）
    #   FAILED / BLOCKED   = 明确失败 / 无法验证
    status: list[str] = []
    smoke: dict[str, Any] = {"attempted": False}
    try:
        from ai_factory_os.infrastructure.llm.providers.control_plane import LLMControlPlane

        plane = LLMControlPlane(ctx.root / "providers.json")
        plane.add_provider(pid, base_url=base_url, models=models,
                           env_ref=f"env:{env_name}", display=pid)
        status.append("SAVED")
        # ★ 同步登记到 catalog（执行/看板/派工读的是它）——否则 `run --plan` 解析不到
        _sync_provider_catalog(ctx, pid, base_url=base_url, models=models)
    except Exception as exc:  # noqa: BLE001 — 诚实报告
        raise CliError(f"写入 provider 失败: {exc}", exit_code=1) from exc

    if have_key:
        status.append("CREDENTIAL_PRESENT")
    else:
        status.append("BLOCKED")     # 无 key: 连不上是必然, 不该报"成功"

    skip = bool(getattr(args, "skip_test", False)) or not have_key
    if skip:
        smoke = {"attempted": False,
                 "reason": ("--skip-test" if getattr(args, "skip_test", False)
                            else "没有 key ⇒ 无法发起真实请求")}
    else:
        # 真连：走与 chat 完全相同的 streaming 路径（同一个解析器 + 同一个端点）
        smoke = {"attempted": True}
        try:
            from ai_factory_os.infrastructure.llm.providers import streaming as _st

            # key 刚写进 .env, 但本次进程要能读到
            if key:
                try:
                    _st.load_env(ctx.root)  # 预热（不影响解析，解析从文件读）
                except Exception:  # noqa: BLE001
                    pass
            _r = _st.stream_chat(ctx.root, [{"role": "user", "content": PROVIDER_SMOKE_INSTRUCTION}],
                                 provider_id=pid, timeout=int(getattr(args, "timeout", 90) or 90))
            if _r.get("ok") and str(_r.get("content") or "").strip():
                status.append("CONNECTION_SUCCESS")
                status.append("MODEL_CALL_SUCCESS")
                smoke.update({"ok": True, "reply": str(_r.get("content"))[:200],
                              "model": _r.get("model") or ""})
            else:
                err = str(_r.get("error") or "no content")
                # 400/401/403 是"连上了但被拒" ⇒ CONNECTION_SUCCESS + FAILED(模型调用)
                if any(k in err for k in ("401", "403", "400", "404")):
                    status.append("CONNECTION_SUCCESS")
                status.append("FAILED")
                smoke.update({"ok": False, "error": err})
        except Exception as exc:  # noqa: BLE001
            status.append("FAILED")
            smoke.update({"ok": False, "error": f"{type(exc).__name__}: {exc}"})

    return {
        "provider": pid, "base_url": base_url, "models": models,
        "env_ref": f"env:{env_name}", "key_source": key_written or ("已在环境中" if have_key else "未提供"),
        "status": status, "smoke": smoke,
        "next": ("无需操作（已真连成功）" if "MODEL_CALL_SUCCESS" in status
                 else f"factory provider test {pid}  # 真调一次确认可用"),
    }


def _read_env_key(root: Path | str, env_name: str) -> str:
    """从 `<root>/.env` 读 key（只返回值给内部使用, 不打印）。"""
    try:
        from ai_factory_os.infrastructure.llm.providers.streaming import load_env

        return str(load_env(root).get(env_name) or "")
    except Exception:  # noqa: BLE001
        return ""


def cmd_provider_use(ctx: FactoryContext, args: Any) -> dict:
    """factory provider use <id> — 切换默认 provider。

    ★ P0.2: 系统里"默认 provider"原本有两个来源 ——
      · `providers.json` 的 `fallback_chain[0]`（chat / 执行 真正用的）
      · `providers/catalog.json` 的 `default`（list 的星号标的）
      ⇒ 改一个另一个不动, 用户切了却没生效（实测复现）。
    本命令把两者**一起写**，并把 `providers.json` 作为权威（先写它，catalog 跟随）。
    """
    pid = str(getattr(args, "provider_id", "") or "").strip()
    if not pid:
        raise CliError("缺少 provider id", exit_code=2)
    from ai_factory_os.infrastructure.llm.providers.control_plane import LLMControlPlane

    plane = LLMControlPlane(ctx.root / "providers.json")
    if plane.get_provider(pid) is None:
        raise CliError(
            f"provider 不存在: {pid}（先 `factory provider add` 或 `provider list` 看有哪些）",
            exit_code=7,
        )
    # 权威: 把目标放到降级链首位（selected_provider_id 取 order[0]）
    old = list(plane.fallback_chain() or [])
    new_chain = [pid] + [p for p in old if p != pid]
    plane.set_fallback_chain(new_chain)
    # ★ P-054: 默认值的**唯一权威**就是上面这条 fallback_chain（providers.json）。
    #   不再同步写 catalog.default —— 双写会产生"一边成功一边失败"的分叉状态 ✗
    return {
        "ok": True, "default": pid, "fallback_chain": new_chain,
        "previous_chain": old,
        "note": "已切换（providers.json.fallback_chain[0] 是默认值的唯一来源）",
    }


def _sync_provider_catalog(ctx: FactoryContext, pid: str, *, base_url: str = "",
                           models: list[str] | None = None) -> None:
    """把 `providers.json` 的 provider **同步登记进 catalog**（执行路径读的是它）。

    ★ P0.2 根因: 两套存储本来就该是"配置(providers.json) + 元数据目录(catalog.json)",
      但 `provider add` 只写前者 ⇒ `ProviderStore.default()` 永远 None ⇒
      `run --plan` 的 `_resolve_execution_provider` 解析不到, 回退硬编码 anthropic。
      ⇒ 用户配的 deepseek 在**执行路径**上等于没配。
    本函数是"一次写入、两处登记"的连接点（不新建第三套存储）。
    """
    try:
        from providers.store import ProviderStore  # type: ignore[import-not-found]
        from providers.types import ProviderDefinition  # type: ignore[import-not-found]

        store = ProviderStore(Path(ctx.root) / "providers")
        store.save_definition(ProviderDefinition(
            id=pid, name=pid, type="cloud",
            description="configured via `factory provider add`",
            capabilities=["chat", "generation"],
            models=list(models or []),
            metadata={"base_url": base_url, "source": "providers.json"},
        ))
        # ★ P-054: 首次默认判断走**唯一权威** `providers.json.fallback_chain`
        #   （不再读 catalog.default —— 那是历史字段, 不作事实）
        from ai_factory_os.infrastructure.llm.providers.control_plane import LLMControlPlane

        plane = LLMControlPlane(Path(ctx.root) / "providers.json")
        if plane.default_provider_id() is None:      # 链空 ⇒ 首个成为默认
            plane.set_fallback_chain([pid])
    except Exception:  # noqa: BLE001 — 目录层不可用不该阻断主流程（诚实降级）
        pass


def _write_env_key(env_name: str, key: str, root: Path | str | None = None) -> str:
    """把 key 写进 **factory 自己的** `<root>/.env`（权限 600）。

    ★ 2026-09-21 修（Founder: 「配置不应该在 AI Factory OS 自己的配置文件么，和 .hermes/.env 有什么关系」）:
      原来写 `~/.hermes/.env` —— 那是 **Hermes（另一个系统）的地盘** ✗ 归属错,
      而 factory 自己的解析链（`_default_env_file()`）指向源码目录内的死路 ⇒ 写读不同源。
      约定: key 本体只存这里（600）; `providers.json` 只存 `env:VAR` 引用（不落明文）。
    ★ P0.2 修: 原来硬编码 `Path.home()/.factory`, **不跟 --root** ⇒ 用 --root/隔离 HOME
      时 key 写到别处, provider test 读不到。现在跟随 root。
    """
    try:
        f = Path(root) / ".env" if root is not None else Path.home() / ".factory" / ".env"
        f.parent.mkdir(parents=True, exist_ok=True)
        lines = f.read_text(encoding="utf-8").splitlines() if f.is_file() else []
        lines = [ln for ln in lines if not ln.startswith(f"{env_name}=")]
        lines.append(f"{env_name}={key}")
        f.write_text("\n".join(lines) + "\n", encoding="utf-8")
        try:
            f.chmod(0o600)          # 密钥文件: 仅本人可读写
        except OSError:
            pass
        return str(f)
    except Exception:  # noqa: BLE001 — 写不了就只留在本次进程环境
        return ""


def cmd_provider_doctor(ctx: FactoryContext, args: Any) -> dict:
    """factory provider doctor —— 体检（照 OpenClaw `doctor` / Hermes `doctor`）。

    检查四项（只读, 不修）:
      ① 配置可读? ② key 是否已设置? ③ base_url/模型是否齐全? ④ 降级链是否配?
    """
    from ai_factory_os.infrastructure.llm.providers.control_plane import LLMControlPlane

    checks: list[dict[str, Any]] = []
    try:
        plane = LLMControlPlane(ctx.root / "providers.json")
        data = plane.load()
        provs = dict(getattr(data, "providers", {}) or {})
        chain = list(getattr(data, "fallback_chain", []) or [])
        checks.append({"item": "配置文件可读", "ok": True,
                       "detail": f"{len(provs)} 个 provider · 降级链 {len(chain)} 个"})
    except Exception as exc:  # noqa: BLE001
        return {"ok": False, "checks": [{"item": "配置文件可读", "ok": False,
                                         "detail": f"{type(exc).__name__}: {exc}"}]}

    enabled = [pid for pid, c in provs.items() if getattr(c, "enabled", True)]
    checks.append({"item": "至少一个 enabled provider", "ok": bool(enabled),
                   "detail": ", ".join(enabled) or "无 —— 需 `factory provider add`"})

    for pid, c in provs.items():
        ref = str(getattr(c, "api_key_ref", "") or "")
        name = ref[4:] if ref.startswith("env:") else ""
        # ★ P0 修复: key 的真实来源有三处 —— 进程 env / `<root>/.env`（provider add 写这里）
        #   / 凭证池。原检查只看 os.environ ⇒ `factory provider add` 刚把 key 写进 .env，
        #   doctor 立刻报「未设置」，用户会以为自己配失败了（实测踩到）。
        has = False
        src = ""
        if name and os.environ.get(name):
            has, src = True, "进程环境变量"
        elif name:
            try:
                from ai_factory_os.infrastructure.llm.providers.streaming import load_env

                if load_env(ctx.root).get(name):
                    has, src = True, f"{ctx.root}/.env"
            except Exception:  # noqa: BLE001 — 读不到就按未设置
                pass
        checks.append({"item": f"{pid}: key 已设置", "ok": has,
                       "detail": (f"env:{name} " + (f"已设置 ✓（来源: {src}）" if has
                                                     else "**未设置** ⇒ 导出该环境变量 或 `factory provider add`"))
                       if name else "未配置 api_key_ref"})
        bu = str(getattr(c, "base_url", "") or "")
        ms = list(getattr(c, "models", []) or [])
        checks.append({"item": f"{pid}: base_url + 模型齐全", "ok": bool(bu and ms),
                       "detail": f"{bu or '缺 base_url'} · {len(ms)} 个模型"})

    # ★ P0 修复: 只有一个 provider 时，"降级链为空"是**正常配置**，不该判成失败 ——
    #   否则新用户配完第一个 provider 就看到一条红，误以为没配好。
    #   只有 provider ≥2 且没配链时才提示（那时降级才有意义）。
    _n_prov = len(provs)
    if _n_prov >= 2:
        checks.append({"item": "降级链已配置", "ok": bool(chain),
                       "detail": ", ".join(chain) if chain
                       else f"{_n_prov} 个 provider 但没配降级链 ⇒ 主挂了不会自动切（可选）"})
    else:
        checks.append({"item": "降级链（可选）", "ok": True,
                       "detail": "只有 1 个 provider ⇒ 无需降级链（多配几个时再配）"})
    bad = [c for c in checks if not c["ok"]]
    return {"ok": not bad, "checks": checks,
            "summary": f"{len(checks) - len(bad)}/{len(checks)} 项通过",
            "next": ("一切正常" if not bad else
                     "按上面的 detail 修；配新 provider: `factory provider add`")}

# --------------------------------------------------------------------------- project adopt


def cmd_project_adopt(ctx: FactoryContext, args: Any) -> dict:
    """factory project adopt <path> — 把一个【已有仓库】注册为项目（记忆链的上游）。

    ★ 2026-09-19 新增。为什么需要: `ProjectAdoption.register` 早就有（含 repo_path/语言/框架/
    基线/快照 + 事件审计）, 但**没有 CLI 入口** ⇒ 项目永远没有 repo_path ⇒
    知识索引不知道"项目文档在哪" ⇒ 知识记忆接不上。这是"记忆断链"的最上游一环。

    repo_path 必须为存在的目录（否则响亮失败 —— 不静默, 与既有语义一致）。
    """
    from ai_factory_os.services.organization.project_adoption import ProjectAdoption
    from ai_factory_os.services.organization.projects import ProjectStore

    repo = Path(str(getattr(args, "path", "") or "")).expanduser()
    if not repo.is_dir():
        raise CliError(f"不是存在的目录: {repo}", exit_code=2)
    store = ProjectStore(ctx.root / "org")
    adoption = ProjectAdoption(store, logger=None)
    try:
        proj = adoption.register(
            repo,
            name=str(getattr(args, "name", "") or ""),
            goal=str(getattr(args, "goal", "") or ""),
            user_id=str(getattr(args, "user_id", "") or ""),
        )
    except ValueError as exc:                       # 响亮失败（不静默）
        raise CliError(str(exc), exit_code=2) from exc
    data = {
        "project_id": getattr(proj, "id", ""),
        "name": getattr(proj, "name", ""),
        "repo_path": getattr(proj, "repo_path", ""),
        "language": getattr(proj, "language", ""),
        "framework": getattr(proj, "framework", ""),
    }

    # ★ 2026-09-19: adopt 时**顺手建知识索引**（记忆链一环, 否则"会话绑项目后能查项目文档"
    #   只是空话 —— 实测: 不建索引时提问答"还没有记录"）。
    #   扫描源 = 项目仓库; 索引存数据根（不污染仓库, 见 knowledge_store 的 index_root）。
    #   失败安全: 索引失败不影响 adopt（项目已注册成功, 如实报 indexed=False）。
    data["indexed"] = False
    try:
        from ai_factory_os.infrastructure.retrieval.knowledge_store import KnowledgeStore

        repo = Path(str(data["repo_path"]))
        if repo.is_dir():
            ks = KnowledgeStore(repo, repo.name, index_root=ctx.root)
            ks.ingest()
            data["indexed"] = True
            data["index_path"] = str(ks.index_path)
    except Exception as exc:  # noqa: BLE001 — 索引失败不阻断注册
        data["index_error"] = f"{type(exc).__name__}: {str(exc)[:80]}"
    with ctx.logger_scope() as logger:
        logger.record(
            EventType.ORG_PROJECT_CREATED, source=SOURCE, action="adopt project", result="OK",
            payload=data,
        )
    return data

# --------------------------------------------------------------------------- knowledge (记忆 · 索引)


def _knowledge_stores(ctx: FactoryContext, project_id: str) -> list[Any]:
    """按 project_id（或全部项目）构造 KnowledgeStore 列表（扫描源=repo_path, 索引根=数据根）。"""
    from ai_factory_os.infrastructure.retrieval.knowledge_store import KnowledgeStore

    stores: list[Any] = []
    for f in (ctx.root / "org").rglob("projects.json"):
        try:
            data = json.loads(f.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        def _walk(o: Any) -> list[dict]:
            out = []
            if isinstance(o, list):
                out += [x for x in o if isinstance(x, dict)]
            elif isinstance(o, dict):
                for k in ("items", "projects", "project"):
                    v = o.get(k)
                    if isinstance(v, list):
                        out += [x for x in v if isinstance(x, dict)]
                    elif isinstance(v, dict):
                        out += [x for x in v.values() if isinstance(x, dict)]
            return out
        for it in _walk(data):
            pid = str(it.get("id") or "")
            rp = str(it.get("repo_path") or "")
            if not pid or not rp or (project_id and pid != project_id):
                continue
            if Path(rp).is_dir():
                stores.append((pid, KnowledgeStore(Path(rp), Path(rp).name, index_root=ctx.root)))
    return stores


def cmd_knowledge_status(ctx: FactoryContext, args: Any) -> dict:
    """factory knowledge status — 看每个项目的知识索引是否【过期】（记忆会不会记错）。

    ★ 2026-09-19 新增（mem-6）。判据: 有文档比索引更新时间更晚 ⇒ 过期。
    """
    rows = []
    for pid, ks in _knowledge_stores(ctx, str(getattr(args, "project", "") or "")):
        stale, newer = ks.is_stale()
        rows.append({
            "project_id": pid, "slug": ks.slug, "index_path": str(ks.index_path),
            "exists": ks.index_path.is_file(), "stale": stale, "newer_docs": newer,
        })
    return {"projects": rows, "count": len(rows),
            "stale_count": sum(1 for r in rows if r["stale"])}


def cmd_knowledge_reindex(ctx: FactoryContext, args: Any) -> dict:
    """factory knowledge reindex — 重建项目知识索引（增量或全量）。

    ★ 2026-09-19 新增（mem-6 的显式入口）。全量 = ingest(); 增量 = incremental_ingest()。
    """
    incremental = not bool(getattr(args, "full", False))
    out = []
    for pid, ks in _knowledge_stores(ctx, str(getattr(args, "project", "") or "")):
        try:
            res = ks.incremental_ingest() if incremental else ks.ingest()
            out.append({
                "project_id": pid, "slug": ks.slug, "incremental": incremental,
                "changed": len(getattr(res, "changed_files", []) or []),
                "removed": len(getattr(res, "removed_files", []) or []),
                "chunks": int(getattr(res, "chunks_indexed", 0) or 0),
                "tiers": getattr(res, "tiers", {}) or {},
            })
        except Exception as exc:  # noqa: BLE001 — 单项目失败不影响其它
            out.append({"project_id": pid, "error": f"{type(exc).__name__}: {str(exc)[:90]}"})
    return {"projects": out, "count": len(out)}

# --------------------------------------------------------------------------- change plan (影响面)


def _adopted_repos(ctx: FactoryContext) -> list[tuple[str, str]]:
    """已采纳项目 (project_id, repo_path) 列表 —— 读 org/projects.json（adopt 写入的）。"""
    out: list[tuple[str, str]] = []
    for f in (ctx.root / "org").rglob("projects.json"):
        try:
            data = json.loads(f.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        def _walk(o: Any) -> list[dict]:
            r = []
            if isinstance(o, list):
                r += [x for x in o if isinstance(x, dict)]
            elif isinstance(o, dict):
                for k in ("items", "projects", "project"):
                    v = o.get(k)
                    if isinstance(v, list):
                        r += [x for x in v if isinstance(x, dict)]
                    elif isinstance(v, dict):
                        r += [x for x in v.values() if isinstance(x, dict)]
            return r
        for it in _walk(data):
            pid, rp = str(it.get("id") or ""), str(it.get("repo_path") or "")
            if pid and rp and Path(rp).is_dir():
                out.append((pid, rp))
    return out


def cmd_change_plan(ctx: FactoryContext, args: Any) -> dict:
    """factory change plan <符号> — 影响面分析（只分析, 不改动）。

    ★ 2026-09-19 新增（mem-7 · 记忆主线第 4 环收尾）。

    Founder 问「项目需要改一段代码, 如何才能改全?」的答案落地:
      ① 定位: 符号全名（★ 有同名异物时全部列出 —— 裸名搜索分不清谁是谁）
      ② 静态: 调用方（AST 精确, 同文件 + 跨文件）+ 受影响文件
      ③ 测试: 覆盖情况（没测试的地方最危险）
      ④ 风险: 显式列出"没测到" ⇒ 从隐形风险变成可见清单
    ⇒ "改全"靠的不是搜索命中数, 而是【影响面清单 + 验证 + 显式风险】。
    """
    sym = str(getattr(args, "symbol", "") or "").strip()
    if not sym:
        raise CliError("需要符号名（如 conversation.upsert_fact 或 upsert_fact）", exit_code=2)
    repo = str(getattr(args, "repo", "") or "")
    if not repo:
        for pid, rp in _adopted_repos(ctx):
            repo = rp
            break
    if not repo or not Path(repo).is_dir():
        raise CliError("找不到项目仓库（先 factory project adopt <path>, 或传 --repo）", exit_code=2)

    from ai_factory_os.services.execution.kernel.repo_intelligence import RepositoryIntelligence

    ri = RepositoryIntelligence(repo)
    ri.analyze()
    # ① 定位（全名优先: "mod.sub.sym" 只取最后一段做符号名, 前缀做过滤）
    leaf = sym.split(".")[-1]
    prefix = sym[: -len(leaf) - 1] if "." in sym else ""
    defs = [(f, ln) for (f, ln) in (ri.symbol_definition(leaf) or [])
            if not prefix or prefix.replace(".", "/") in f]
    # ② 静态: 调用方（AST 精确）
    edges = [e for e in ri.call_graph.edges if e.callee_symbol == leaf]
    if prefix:
        edges = [e for e in edges if prefix.replace(".", "/") in e.callee_file]
    callers = sorted({(e.caller_file, e.caller_symbol, e.line) for e in edges})
    affected = sorted({e.caller_file for e in edges})
    # ③ 测试覆盖
    tests: list[str] = []
    for f, _ln in defs:
        try:
            tests.extend(ri.tests_for(f) or [])
        except Exception:  # noqa: BLE001 — 无测试映射不算错
            pass
    tests = sorted(set(tests))
    # ④ 受影响文件的连锁影响（L3）
    chain: list[str] = []
    for f in affected[:20]:
        try:
            chain.extend(ri.impact_of(f) or [])
        except Exception:  # noqa: BLE001
            pass

    risk = []
    if not tests:
        risk.append("★ 该符号**无测试覆盖** ⇒ 改完无法自动证明没改坏, 需人工核对调用方")
    if len(defs) > 1:
        risk.append(f"★ 有 {len(defs)} 处同名定义 ⇒ 确认要改哪一个（调用方已按全名过滤）")
    if not callers:
        risk.append("未找到调用方 ⇒ 可能是入口/死码/动态调用（字符串/反射）—— 需人工确认")

    return {
        "symbol": sym, "leaf": leaf, "repo": repo,
        "definitions": [{"file": f, "line": ln} for f, ln in defs],
        "callers": [{"file": f, "symbol": s, "line": ln} for f, s, ln in callers],
        "callers_count": len(callers),
        "affected_files": affected, "affected_count": len(affected),
        "tests": tests, "tests_count": len(tests),
        "impact_chain": sorted(set(chain)),
        "risks": risk,
    }



# ------------------------------------------------------------------ org member (舰队成员归属: 多公司/多部门落到执行)

def _fleet_registry(root: Any) -> Any:
    """舰队注册表（agents.json 的正规入口 —— 与派活/调度器读同一份账本）。"""
    from ai_factory_os.plugins.agents.registry import AgentRegistry
    from ai_factory_os.plugins.agents.store import AgentStore

    return AgentRegistry(AgentStore(Path(str(root)) / "agents"))


def cmd_org_member_list(ctx: FactoryContext, args: Any) -> dict:
    """factory org member list — 舰队成员的【归属】清单（公司/部门）。

    ★ 2026-09-21（四维"多公司/多部门落到执行"）: 派活要按公司的成员筛人, 前提是成员**有归属**。
      数据源: `~/.factory/agents/agents.json`（与派活同一份 —— 一处账本, 不另起）。
    """
    co = str(getattr(args, "company", "") or "")
    items = []
    for a in _fleet_registry(ctx.root).list():
        items.append({
            "id": a.id, "name": a.name, "role": a.role,
            "company_id": str(getattr(a, "company_id", "") or ""),
            "department_id": str(getattr(a, "department_id", "") or ""),
            "status": str(getattr(a.status, "value", a.status)),
        })
    if co:
        items = [x for x in items if x["company_id"] == co]
    unassigned = sum(1 for x in items if not x["company_id"])
    return {"ok": True, "action": "org-member-list", "company": co,
            "count": len(items), "unassigned": unassigned, "members": items}


def cmd_org_member_set(ctx: FactoryContext, args: Any) -> dict:
    """factory org member set [<member_id>] --company <C> [--department <D>] [--all]

    给成员设归属。`--all` = 把所有【未归属】成员一次设到该公司（存量 53 人的迁移就用它）。
    合法值: 公司/部门 id 必须已存在（不猜 —— 拼错会响亮报错）。
    """
    co = str(getattr(args, "company", "") or "")
    dep = str(getattr(args, "department", "") or "")
    if not co:
        raise CliError("必须给 --company <公司 id>（先 `factory org company show <id>` 看有哪些）", exit_code=2)
    org = Path(str(ctx.root)) / "org"
    try:
        companies = json.loads((org / "companies.json").read_text(encoding="utf-8")).get("companies") or {}
    except (OSError, ValueError):
        companies = {}
    if companies and co not in companies:
        raise CliError(f"公司不存在: {co}（现有: {', '.join(list(companies)[:5])}）", exit_code=2)
    if dep:
        try:
            deps = json.loads((org / "departments.json").read_text(encoding="utf-8")).get("departments") or {}
        except (OSError, ValueError):
            deps = {}
        if deps and dep not in deps:
            raise CliError(f"部门不存在: {dep}", exit_code=2)

    reg = _fleet_registry(ctx.root)
    mid = str(getattr(args, "member_id", "") or "")
    if bool(getattr(args, "all", False)):
        targets = [a for a in reg.list() if not str(getattr(a, "company_id", "") or "")]
    elif mid:
        a = reg.get(mid)
        if a is None:
            raise CliError(f"成员不存在: {mid}（`factory org member list` 看舰队）", exit_code=2)
        targets = [a]
    else:
        raise CliError("要么给 <member_id>, 要么用 --all（把未归属成员一次设好）", exit_code=2)

    changed: list[str] = []
    for a in targets:
        a.company_id = co
        a.department_id = dep
        reg.update(a)
        changed.append(a.id)
    return {"ok": True, "action": "org-member-set", "company": co, "department": dep,
            "changed": changed, "count": len(changed)}


def cmd_project_org(ctx: FactoryContext, args: Any) -> dict:
    """factory project org <project_id> [--company <C>] [--department <D>]

    给【项目】设归属公司/部门（多公司/多部门落到执行的第一格: 派活按项目归属筛人）。
    不给任何参数 ⇒ 摘掉归属（回到"不筛"的现状）。
    合法值校验: 公司/部门 id 必须已存在（不猜）。
    """
    from ai_factory_os.services.organization.projects import ProjectStore

    store = ProjectStore(Path(str(ctx.root)) / "org")
    pid = str(getattr(args, "project_id", "") or "")
    proj = store.get_project(pid)
    if proj is None:
        raise CliError(f"项目不存在: {pid}（`factory project list` 看有哪些）", exit_code=2)
    co = str(getattr(args, "company", "") or "")
    dep = str(getattr(args, "department", "") or "")
    org = Path(str(ctx.root)) / "org"
    try:
        companies = json.loads((org / "companies.json").read_text(encoding="utf-8")).get("companies") or {}
    except (OSError, ValueError):
        companies = {}
    if co and companies and co not in companies:
        raise CliError(f"公司不存在: {co}（现有: {', '.join(list(companies)[:5])}）", exit_code=2)
    proj.company_id = co
    proj.department_ids = [dep] if dep else []
    store.save_project(proj)
    return {"ok": True, "action": "project-org", "project_id": pid,
            "company_id": co, "department_ids": list(proj.department_ids)}


def cmd_recover_plan(ctx: FactoryContext, args: Any) -> dict:
    """factory recover --plan <树> —— 按【检查点】恢复中断的树执行（人主动 · 幂等）。

    ★ 2026-09-21（第 4 件之③"失败恢复接树"）: 进程被中断后, 叶会停在 claimed。
      · 自动路径: 下次 `factory run` 的 sweep_stale_claims 按"无活跃执行"交回
      · 本命令: 人主动 —— 读检查点当证据, 把"claimed 且没有活跃执行"的叶交回 pending, 并报出证据
      两条路共用 `D.release_leaf(...)` ⇒ 谁先跑谁生效, 另一个无事可做（幂等, 不双写）。
    --dry-run: 只报告不落盘。
    """
    from ai_factory_os.services.execution.recovery.checkpoint import CheckpointStore
    from ai_factory_os.services.work import decomposition as D

    plan_id = str(getattr(args, "plan", "") or "")
    project_id = str(getattr(args, "project", "") or "")
    tree = D.load_tree(ctx.root, plan_id, project_id) if project_id else D.load_tree(ctx.root, plan_id)
    if not tree:
        _h = ""
        if str(plan_id).startswith("P-"):
            _h = (f" ← 你给的是**项目 id**; 树要传 PLAN-xxx ⇒ "
                  f"`factory tasktree list --project {plan_id}` 看该项目的树 ✓")
        raise CliError(f"任务树不存在: {plan_id}（`factory tasktree list` 看有哪些）{_h}", exit_code=1)
    pj = str(tree.get("project_id") or project_id or "")

    cp = CheckpointStore(ctx.root / "checkpoints").load(plan_id)
    # ★ 与自动 sweep 共用一处判据（含陈旧窗口: 被 kill 留下的 PENDING 不算活跃）
    from ai_factory_os.bootstrap.scheduler_pump import live_node_ids

    try:
        live = live_node_ids(ctx.root, stale_after_sec=float(getattr(args, "stale_after", 1800.0) or 1800.0))
    except Exception as exc:
        raise CliError(f"读不到执行存储 ⇒ 不恢复（不能瞎动数据）: {type(exc).__name__}", exit_code=1) from exc

    resumed, busy = [], []
    for n in tree.get("nodes") or []:
        if str(n.get("kind") or "") != "task":
            continue
        if str(n.get("status") or "") != "claimed":
            continue
        nid = str(n.get("id") or "")
        if nid in live:
            busy.append({"node_id": nid, "title": str(n.get("title") or "")[:40]})
            continue
        if not bool(getattr(args, "dry_run", False)):
            D.release_leaf(ctx.root, plan_id, nid, status="pending", project_id=pj,
                           note="按检查点恢复（进程中断遗留）⇒ 交回, 不计重试", count_retry=False)
        resumed.append({"node_id": nid, "title": str(n.get("title") or "")[:40]})
    return {
        "ok": True, "action": "recover-plan", "plan_id": plan_id, "project_id": pj,
        "dry_run": bool(getattr(args, "dry_run", False)),
        "resumed": resumed, "busy": busy,
        "checkpoint": ({"executions": len(cp.executions or {}),
                        "node_status": (cp.workflow_state or {}).get("node_status"),
                        "at": str(cp.created_at)} if cp else None),
    }


def _emit_execution_events(logger: Any, root: Path, rep: Any) -> None:
    """★ 把"派活 / 验证"落成事件 —— metrics 的 Agents 与 Validation 两段读的就是它们。

    实测病（第 5 件·监控不能骗人）: 这两段数的是 `ASSIGNMENT_CREATED/COMPLETED/FAILED`
    与 `VALIDATION_RULE_COMPLETED/VALIDATION_COMPLETED` 事件, 而**全仓没有任何地方发过它们**
    ⇒ 结构性空白: 表在、数恒 0, 你分不清"真的没干"还是"没接线"。

    映射（全部来自真实执行结果, 不编）:
      · ASSIGNMENT_CREATED   ← 本轮新建的执行（rep.scheduled）
      · ASSIGNMENT_COMPLETED ← 该执行成功 · ASSIGNMENT_FAILED ← 失败
      · VALIDATION_RULE_COMPLETED（规则 id = leaf-evidence）:
          产出已提交(repo-changed) ⇒ PASS;  待核(未提交/无改动/判不出/未表态) ⇒ SKIP;  执行失败 ⇒ FAIL
      · VALIDATION_COMPLETED ← 每批一次（runs/failed_runs 口径）
    失败安全: 事件发不出去不影响执行结果（只记 stderr 一行）。
    """
    try:
        from ai_factory_os.infrastructure.events.types import EventType
        from ai_factory_os.services.execution.runtime.store import open_runtime_store
        from ai_factory_os.services.work import decomposition as _D

        store = open_runtime_store(root)
        ex_by_id = {str(e.id): e for e in store.list_executions()}

        def _member(eid: str) -> str:
            e = ex_by_id.get(str(eid))
            return str(((getattr(e, "input", None) or {}) if e else {}).get("member_id") or "")

        def _info(eid: str) -> tuple[str, str]:
            e = ex_by_id.get(str(eid))
            inp = (getattr(e, "input", None) or {}) if e else {}
            return str(getattr(e, "task_id", "") or ""), str(inp.get("node_id") or "")

        for eid in list(getattr(rep, "scheduled", []) or []):
            task_id, node = _info(eid)
            logger.record(EventType.ASSIGNMENT_CREATED, source=SOURCE, task_id=task_id or None,
                          agent_id=_member(eid) or None, stage="assigned",
                          action=f"dispatch {eid}", result="OK",
                          payload={"execution_id": eid, "node_id": node})

        # ★ 每条执行**只发一次**结果事件, 且成败取【执行库里的真实终态】（不取 outcome 的 ok 标记）:
        #   实测踩到过 —— 一次执行会产生多条 outcome（跑完了 + "流程推进中"）⇒ 按 ok 逐条发
        #   会把同一次执行既记成功又记失败（Agents 里 success=1/failed=1 的怪数就是这么来的）。
        _seen: set[str] = set()
        for o in list(getattr(rep, "outcomes", []) or []):
            eid = str(o.get("execution_id") or "")
            if not eid or "," in eid or eid in _seen:      # 汇总行/已发过的跳过
                continue
            _seen.add(eid)
            task_id, node = _info(eid)
            _ex = ex_by_id.get(eid)
            _st_raw = getattr(_ex, "status", "") if _ex is not None else ""
            _st = str(getattr(_st_raw, "value", _st_raw) or "").upper()
            if _st not in ("SUCCESS", "FAILED"):
                continue                                   # 还没到终态 ⇒ 不发（不猜成败）
            ok = _st == "SUCCESS"
            mem = _member(eid)
            logger.record(
                EventType.ASSIGNMENT_COMPLETED if ok else EventType.ASSIGNMENT_FAILED,
                source=SOURCE, task_id=task_id or None, agent_id=mem or None,
                stage="completed" if ok else "failed", action=f"run {eid}",
                result="OK" if ok else "FAIL", payload={"execution_id": eid, "node_id": node})
            # 验证（规则 = 产出证据）: 读叶上的证据标记
            ev, need = "", False
            try:
                tree = _D.load_tree(root, task_id) if task_id else None
                for n in (tree or {}).get("nodes") or []:
                    if str(n.get("id") or "") == node:
                        ev, need = str(n.get("evidence") or ""), bool(n.get("verify_needed"))
                        break
            except Exception:  # noqa: BLE001 — 读不到证据 ⇒ 按待核
                ev, need = "", True
            if not ok:
                vres = "FAIL"
            elif ev == "repo-changed" and not need:
                vres = "PASS"
            else:
                vres = "SKIP"                              # 待核（未提交/无改动/未表态）
            logger.record(EventType.VALIDATION_RULE_COMPLETED, source=SOURCE,
                          task_id=task_id or None, stage="validated",
                          action=f"validate {eid}", result=vres,
                          evidence=ev or None,
                          payload={"execution_id": eid, "node_id": node, "rule": "leaf-evidence",
                                   "verify_needed": need})
        if list(getattr(rep, "outcomes", []) or []):
            logger.record(EventType.VALIDATION_COMPLETED, source=SOURCE, stage="validated",
                          action="batch validation", result="OK",
                          payload={"plan_id": str(getattr(rep, "stopped_because", "") or "")})
    except Exception as exc:  # noqa: BLE001 — 事件不影响执行结果
        print(f"⚠ 派活/验证事件发送失败（不影响执行）: {type(exc).__name__}: {str(exc)[:80]}",
              file=sys.stderr)


def _persist_analysis(root: Path, path: str, report: Any) -> str:
    """★ 把 `understand` 的**实时报告**落盘成项目的分析记录（第 5 件·监控不能骗人）。

    实测病: 档案里的分析记录是 adopt 时写的 —— 而那条路依赖未安装的 exec 扩展
      ⇒ 载荷是 "unavailable" 桩（language=unknown 等）;  而 `factory understand` 算出的**真报告
      从不落盘** ⇒ 档案永远停在旧快照, 与实时报告不一致（我全量测试时正是这么发现的）。

    做: 按仓库路径找到项目 ⇒ 写一条新分析记录（载荷 = 实时报告）+ 把项目的 analysis_ref 指过去。
    不做/找不到项目 ⇒ 返回 ""（不编 —— 没归属的仓库路径本来就没有"项目档案"可落）。
    """
    import json as _json
    import uuid as _uuid

    from ai_factory_os.services.organization.project_adoption import (
        ProjectAdoptionStore,
        ProjectAnalysisRecord,
    )
    from ai_factory_os.services.organization.projects import ProjectStore

    pj_path = Path(root) / "org" / "projects.json"
    try:
        rows = (_json.loads(pj_path.read_text(encoding="utf-8")).get("projects") or {})
    except (OSError, ValueError):
        return ""
    target = str(Path(path).resolve())
    pid = ""
    for k, v in rows.items():
        rp = str(v.get("repo_path") or "")
        if rp and str(Path(rp).resolve()) == target:
            pid = str(v.get("id") or k)
            break
    if not pid:
        return ""
    raw = report.to_dict() if hasattr(report, "to_dict") else dict(report or {})
    bi = raw.get("basic_info") or {}
    st = raw.get("stage") or {}
    # 按契约形状落（language/framework/files… 是消费方直接读的键; 原样塞 raw 会让它们读到 None）
    payload = {
        "source": "factory understand（实时报告）",
        "path": raw.get("path"),
        "generated_at": raw.get("generated_at"),
        "language": bi.get("languages"),
        "framework": bi.get("tech_stack"),
        "files": bi.get("file_count"),
        "dirs": bi.get("dir_count"),
        "project_type": bi.get("type"),
        "state": bi.get("status"),
        "scale": bi.get("scale"),
        "stage": st.get("stage"),
        "confidence": st.get("confidence"),
        "artifacts": raw.get("artifacts"),
        "missing": raw.get("missing"),
        "next_actions": raw.get("next_actions"),
    }
    rec = ProjectAnalysisRecord(id=f"PA-{_uuid.uuid4().hex[:10]}", project_id=pid,
                                payload=payload, valid=True, errors=[])
    ProjectAdoptionStore(Path(root) / "org").save_analysis(rec)
    try:
        proj = ProjectStore(Path(root) / "org").get_project(pid)
        if proj is not None:
            proj.analysis_ref = rec.id
            ProjectStore(Path(root) / "org").save_project(proj)
    except Exception:  # noqa: BLE001 — 指针更新失败不影响记录本身
        pass
    return rec.id


def _record_experiences(root: Path, rep: Any) -> int:
    """★ 学习自治（核心第 5 条）: 把本批执行的**经验**落进经验库（agent 域）。

    实测病: `intelligence experience list` 恒 0 条 —— 机制齐（ExperienceRecord/Store/Analyzer
      + 六域 + freshness/decay + 负样本）, **但没有任何地方写**（0 个 save 调用者）⇒ 学习没有输入。

    依 ExperienceRecord 自述执行:
      · **失败也记**（负样本, 防"只记成功"的自我循环偏差）
      · 幂等: 同一 execution_id 已有记录 ⇒ 跳过（重复驱动不会灌水）
      · 只追加 —— 不改任何权重/配置（与"经验分析 ≠ 自我修改"的既有边界一致）
    返回: 新写入条数。
    """
    from ai_factory_os.services.execution.runtime.store import open_runtime_store
    from ai_factory_os.services.learning.store import ExperienceStore
    from ai_factory_os.services.learning.types import (
        Evidence,
        EvidenceSource,
        ExperienceDomain,
        ExperienceRecord,
    )
    from ai_factory_os.services.work import decomposition as _D

    try:
        store_rt = open_runtime_store(root)
        ex = {str(e.id): e for e in store_rt.list_executions()}
        exp = ExperienceStore(root / "intelligence")
        # 幂等键 = 已有经验里记录的执行 id（evidence 是 Evidence 列表, 取 source_id）
        seen = {str(ev.source_id)
                for rec in exp.list_by_domain(ExperienceDomain.AGENT)
                for ev in (rec.evidence or [])}
        written = 0
        ids: set[str] = set()
        for o in list(getattr(rep, "outcomes", []) or []):
            eid = str(o.get("execution_id") or "")
            if not eid or "," in eid or eid in ids:
                continue
            ids.add(eid)
            if eid in seen or eid not in ex:
                continue
            req = ex[eid]
            raw = getattr(req.status, "value", req.status)
            st = str(raw or "").upper()
            if st not in ("SUCCESS", "FAILED"):
                continue
            inp = dict(getattr(req, "input", None) or {})
            node_id = str(inp.get("node_id") or "")
            member_id = str(inp.get("member_id") or "")
            caps: list[str] = []
            try:
                tree = _D.load_tree(root, str(getattr(req, "task_id", "") or ""))
                for n in (tree or {}).get("nodes") or []:
                    if str(n.get("id") or "") == node_id:
                        caps = [str(x) for x in (n.get("required_capabilities") or [])]
                        break
            except Exception:  # noqa: BLE001 — 读不到能力 ⇒ 空（不编）
                caps = []
            dur = 0.0
            try:
                from datetime import datetime

                dur = max(0.0, (datetime.now(UTC) - req.created_at).total_seconds())
            except Exception:  # noqa: BLE001
                dur = 0.0
            exp.save(ExperienceRecord(
                domain=ExperienceDomain.AGENT,
                subject_id=member_id or "unknown",
                subject_type="agent",
                task_type=(caps[0] if caps else "unknown"),
                capability=caps,
                result="success" if st == "SUCCESS" else "failure",
                score=1.0 if st == "SUCCESS" else 0.0,
                cost=None, duration=dur, confidence=1.0,
                evidence=[Evidence(source_type=EvidenceSource.EVENT, source_id=eid,
                                   description=f"plan={getattr(req, 'task_id', '')} node={node_id} "
                                               f"产出={inp.get('repo_evidence') or '-'}")],
            ))
            written += 1
        return written
    except Exception as exc:  # noqa: BLE001 — 经验写不上不影响执行（但要说出来）
        print(f"⚠ 经验写入失败（不影响执行）: {type(exc).__name__}: {str(exc)[:80]}", file=sys.stderr)
        return 0


def _record_provider_experiences(root: Path) -> int:
    """★ 补齐 provider 域经验（核心第 5 条的另一半）: 用量记录 ⇒ 经验记录。

    为什么: agent 域经验只喂"按任务选人"; `intelligence recommend`（推荐引擎, Experience×0.15）
      的候选是 **provider** ⇒ 它读的是 PROVIDER 域、subject_id = provider_id 的经验
      —— 原来那条域**从没有数据**（我上一刀声明过这个边界）。
    做: 扫 `providers/usage.json` 里还没有经验的用量记录 ⇒ 落一条（成功/失败都落, 失败=负样本）;
      幂等按 usage id（同一条用量不重复落）; 成本/耗时照实落（estimated_cost / latency_ms/1000）,
      **不编归一化分数**（cost 分留空, 数字进证据）。
    返回: 新写入条数。
    """
    from ai_factory_os.infrastructure.llm.providers.usage import UsageStore
    from ai_factory_os.services.learning.store import ExperienceStore
    from ai_factory_os.services.learning.types import (
        Evidence,
        EvidenceSource,
        ExperienceDomain,
        ExperienceRecord,
    )

    try:
        exp = ExperienceStore(root / "intelligence")
        seen = {str(ev.source_id)
                for rec in exp.list_by_domain(ExperienceDomain.PROVIDER)
                for ev in (rec.evidence or [])}
        written = 0
        for u in UsageStore(root / "providers").list():
            uid = str(getattr(u, "id", "") or "")
            if not uid or uid in seen:
                continue
            pid = str(getattr(u, "provider_id", "") or "unknown")
            ok = bool(getattr(u, "success", False))
            try:
                lat = float(getattr(u, "latency_ms", 0) or 0) / 1000.0
            except (TypeError, ValueError):
                lat = 0.0
            exp.save(ExperienceRecord(
                domain=ExperienceDomain.PROVIDER,
                subject_id=pid, subject_type="provider",
                task_type=str(getattr(u, "model", "") or "unknown"),
                capability=[],
                result="success" if ok else "failure",
                score=1.0 if ok else 0.0,
                cost=None, duration=lat, confidence=1.0,
                evidence=[Evidence(source_type=EvidenceSource.EVENT, source_id=uid,
                                   description=f"usage: model={getattr(u, 'model', '')} "
                                               f"cost={getattr(u, 'estimated_cost', 0)} "
                                               f"err={str(getattr(u, 'error', '') or '')[:40]}")],
            ))
            written += 1
        return written
    except Exception as exc:  # noqa: BLE001 — 经验写不上不影响执行（说出来）
        print(f"⚠ provider 经验写入失败（不影响执行）: {type(exc).__name__}: {str(exc)[:80]}",
              file=sys.stderr)
        return 0
