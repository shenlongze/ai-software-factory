"""dashboard/collector.py — DashboardCollector: 只读聚合全部 store → FactorySnapshot。

设计依据:
- phase4c4-status.md: DashboardCollector 读 TaskStore/AgentRegistry/WorkflowStore/
  RuntimeStore/EventStore/CheckpointStore → FactorySnapshot (只读, 不修改任何状态)
- dashboard-design.md §1.1: 只读投影 — 本类只调用各 store/registry 的读接口
  (list/get/count/query), 不调用任何写方法, 聚合期间不修改任何状态。

只读铁律 (工程规则): 聚合 = 纯查询函数组合, 无副作用; 事件审计 (dashboard.viewed)
由 CLI 命令层 (cmd_dashboard) 经 EventLogger 发出, 收集器自身不发事件
(模块解耦, 同 RecoveryService 装配模式 — 依赖注入 store 对象)。

project_id 过滤边界 (Phase 6A 增强): Task/Event/Execution/Workflow 运行实例有
项目维度 — Execution/WorkflowRun 无 project 字段, 经 task_id → task.project 归属
过滤 (孤儿记录不计入); Agent/Workflow 定义无项目维度, 恒为全局。Projects View
(Phase 6A) 按 workspace 项目定义 ∪ 任务 project 值聚合每项目计数。
"""

from __future__ import annotations

from collections import Counter
from typing import Any

from metrics.collectors import MetricsCollector
from metrics.types import AgentUtilizationSummary, FactoryMetrics, RuntimeUsageSummary
from metrics.workspace import WorkspaceCollector
from recovery.checkpoint import CheckpointStore
from workflows.store import WorkflowStore

from ai_factory_os.infrastructure.events.store import EventStore
from ai_factory_os.infrastructure.events.types import EventType
from ai_factory_os.plugins.agents.registry import AgentRegistry
from ai_factory_os.services.execution.catalog import RuntimeCatalog
from ai_factory_os.services.execution.runtime.store import RuntimeStore
from ai_factory_os.services.execution.store import CatalogStore
from ai_factory_os.services.work.store import TaskStore

from .models import (
    AgentSnapshot,
    ChangeFlowSnapshot,
    ChangeSnapshot,
    CheckpointSnapshot,
    ExecutionSnapshot,
    FactorySnapshot,
    GitSnapshot,
    LifecycleSnapshot,
    MetricsSnapshot,
    ProductSnapshot,
    ProjectSnapshot,
    ProjectsSnapshot,
    ProviderSnapshot,
    RuntimeCatalogSnapshot,
    TaskSnapshot,
    UnderstandingItem,
    UnderstandingSnapshot,
    ValidationSummary,
    WorkflowSnapshot,
)


def _required_action(status: str) -> str:
    """Approval Queue 的 required action (与 service._required_action 同构的纯函数
    副本 — collector 零 product imports 铁律 (Removal Isolation 源码级断言),
    不跨包引用; 通用决策系统: pending → decide / approved → none /
    rejected|changes_requested|denied → revise & re-request / delegated → await delegate。"""
    if status == "pending":
        return "decide"
    if status == "approved":
        return "none"
    if status == "delegated":
        return "await delegate"
    return "revise & re-request"


def _lifecycle_next_actions(idea_id: str, status: str, stage: dict | None,
                            pending: dict | None) -> list[str]:
    """生命周期下一步动作 (与 engine._next_actions 同构的纯函数副本 — collector
    零 product imports 铁律, 不跨包引用; Phase 9d ADR-0029)。Lifecycle View 与
    CLI status 共用同一形状 (idea 锚点进文案)。"""
    if status == "completed":
        return ["lifecycle completed — tasks are ready for Core Workflow execution"]
    if status == "paused":
        if pending is not None:
            return [
                f"decide approval {pending.get('id')} (product approval decide "
                f"{pending.get('id')} approve|reject|changes_requested|delegate)"
            ]
        if stage is not None and stage.get("kind") == "approval":
            return ["waiting for approval outcome (already decided — lifecycle will advance)"]
        return ["resume lifecycle (product lifecycle resume is engine API)"]
    if stage is None:
        return ["no current stage"]
    if stage.get("kind") == "approval":
        return ["approval stage entered — lifecycle paused"]
    if stage.get("kind") == "artifact_generation":
        return [
            f"generate {stage.get('artifact_type') or 'artifact'} artifact "
            f"(product generate --type {stage.get('artifact_type')} {idea_id}), "
            f"then advance (product lifecycle advance {idea_id})"
        ]
    if stage.get("kind") == "decision":
        return [f"advance to produce architecture decision (product lifecycle advance {idea_id})"]
    return [f"advance to produce task plan + tasks (product lifecycle advance {idea_id})"]


class DashboardCollector:
    """只读聚合器: 输入各 store, 输出 FactorySnapshot (查询时刻投影)。"""

    def __init__(
        self,
        *,
        task_store: TaskStore,
        agent_registry: AgentRegistry,
        workflow_store: WorkflowStore,
        runtime_store: RuntimeStore,
        catalog_store: CatalogStore | None = None,
        event_store: EventStore,
        checkpoint_store: CheckpointStore,
        project_id: str | None = None,
        projects: list | None = None,  # list[ProjectDefinition] (Phase 6A Projects View)
        recent_limit: int = 10,
        include_workspace: bool = False,  # Phase 6B: workspace 模式 (ADR-0017)
        git_services: list | None = None,  # Phase 6C: list[GitService] (Git View)
        include_git: bool = False,  # Phase 6C: Git View 聚合开关 (ADR-0018)
        git_commit_limit: int = 5,  # Phase 6C: 每仓库提交上限
        change_store: Any | None = None,  # Phase 6D: ChangeStore (Change View)
        include_change: bool = False,  # Phase 6D: Change View 聚合开关 (ADR-0019)
        change_trigger_registry: Any | None = None,  # Phase 6E: ChangeTriggerRegistry
        include_changeflow: bool = False,  # Phase 6E: Change Flow View 聚合开关 (ADR-0020)
        understanding_paths: list | None = None,  # Phase 7: list[(project_id, path)]
        include_understanding: bool = False,  # Phase 7: Understanding View 聚合开关 (ADR-0021)
        provider_registry: Any | None = None,  # Phase 8A: ProviderRegistry (Provider View)
        include_provider: bool = False,  # Phase 8A: Provider View 聚合开关 (ADR-0022)
        usage_store: Any | None = None,  # Phase 8B-2: UsageStore (Provider View 使用/成本/性能列)
        product_store: Any | None = None,  # Phase 9A: ProductStore (Product View)
        include_product: bool = False,  # Phase 9A: Product View 聚合开关 (ADR-0026)
        experience_store: Any | None = None,  # Phase 9B: ExperienceStore (Product View 经验计数)
        include_lifecycle: bool = False,  # Phase 9d: Lifecycle View 聚合开关 (ADR-0029)
    ) -> None:
        self._task_store = task_store
        self._agent_registry = agent_registry
        self._workflow_store = workflow_store
        self._runtime_store = runtime_store
        self._catalog_store = catalog_store
        self._event_store = event_store
        self._checkpoint_store = checkpoint_store
        self._project_id = project_id
        self._projects = projects or []
        self._recent_limit = max(1, recent_limit)
        # Workspace 运营视图 (Agent Utilization / Runtime Usage): 复用
        # metrics.workspace.WorkspaceCollector 只读聚合, 不复制核心逻辑;
        # 默认关闭 — 既有 dashboard 行为与成本完全不变 (ADR-0017 决策 3)。
        self._workspace = (
            WorkspaceCollector(
                event_store=event_store,
                task_store=task_store,
                agent_registry=agent_registry,
                workflow_store=workflow_store,
                runtime_store=runtime_store,
            )
            if include_workspace
            else None
        )
        # Git View (Phase 6C): 注入 GitService 列表 (CLI 命令层按项目装配),
        # 默认关闭 — 既有 dashboard 行为/成本完全不变 (同 include_workspace 模式)。
        self._git_services = git_services or []
        self._include_git = include_git
        self._git_commit_limit = max(1, git_commit_limit)
        # Change View (Phase 6D): 注入 ChangeStore (ExecutionGitSnapshot 关联
        # 存储), 默认关闭 — 既有 dashboard 行为/成本完全不变 (同 include_git 模式)。
        self._change_store = change_store
        self._include_change = include_change
        # Change Flow View (Phase 6E): 注入 ChangeTriggerRegistry (触发器只读
        # 快照) + 事件库 change.* 事件聚合, 默认关闭 — 既有 dashboard 行为/成本
        # 完全不变 (同 include_change 模式)。
        self._change_trigger_registry = change_trigger_registry
        self._include_changeflow = include_changeflow
        # Understanding View (Phase 7): 注入 (project_id, path) 分析对
        # (CLI 命令层按 workspace 项目 repository 本地目录装配), 默认关闭 —
        # 既有 dashboard 行为/成本完全不变 (同 include_git 模式)。
        self._understanding_paths = understanding_paths or []
        self._include_understanding = include_understanding
        # Provider View (Phase 8A/8B-2): registry + usage 数据源注入, 默认
        # 关闭 — 既有 dashboard 行为/成本完全不变 (同 include_git 模式);
        # 本模块零顶层 imports providers (Removal Isolation)。
        self._provider_registry = provider_registry
        self._include_provider = include_provider
        self._usage_store = usage_store
        # Product View (Phase 9A): 注入 ProductStore (独立空间 <root>/product/
        # 只读: ideas/artifacts/approvals/workflows), 默认关闭 — 既有 dashboard
        # 行为/成本完全不变 (同 include_provider 模式); 本模块零顶层 imports
        # product (Removal Isolation)。Phase 9B: experience_store (ExperienceStore,
        # 生成经验计数, 默认 None — 零回归)。
        self._product_store = product_store
        self._include_product = include_product
        self._experience_store = experience_store
        self._include_lifecycle = include_lifecycle

    # ------------------------------------------------------------------ 主入口

    def collect(self) -> FactorySnapshot:
        """聚合全部 store → FactorySnapshot (只读, 无副作用)。"""
        return FactorySnapshot(
            project_id=self._project_id,
            tasks=self._collect_tasks(),
            agents=self._collect_agents(),
            workflows=self._collect_workflows(),
            executions=self._collect_executions(),
            checkpoints=self._collect_checkpoints(),
            catalog=self._collect_catalog(),
            projects=self._collect_projects(),
            # ★ 2026-09-22（Founder 点单"dashboard 六个视图口径全归一"）: 下面用**权威源**覆盖
            #   projects/tasks 两处计数 —— 它们以前各读各的（旧 TaskStore 空表 + workspace 定义）
            #   导致 dashboard 说 0 个项目 / 0 个任务, 而 status 说 3 个 / 1000 叶 ✗。
            metrics=self._collect_metrics(),
            factory_metrics=self._collect_factory_metrics(),
            recent_events=self._collect_recent_events(),
            agent_utilization=self._collect_agent_utilization(),
            runtime_usage=self._collect_runtime_usage(),
            git=self._collect_git(),
            change=self._collect_change(),
            changeflow=self._collect_changeflow(),
            understanding=self._collect_understanding(),
            providers=self._collect_providers(),
            product=self._collect_product(),
        )

    # ------------------------------------------------------------------ 分域聚合

    def _collect_tasks(self) -> TaskSnapshot:
        tasks = self._task_store.list(project=self._project_id)
        by_status = Counter(t.status.value for t in tasks)
        by_project = Counter(t.project for t in tasks)
        done = by_status.get("DONE", 0)
        return TaskSnapshot(
            total=len(tasks),
            by_status=dict(sorted(by_status.items())),
            by_project=dict(sorted(by_project.items())),
            active=len(tasks) - done,
            done=done,
            items=[t.to_dict() for t in tasks],
        )

    def _collect_agents(self) -> AgentSnapshot:
        agents = self._agent_registry.list()
        by_status = Counter(a.status.value for a in agents)
        by_role = Counter(a.role for a in agents)
        return AgentSnapshot(
            total=len(agents),
            by_status=dict(sorted(by_status.items())),
            by_role=dict(sorted(by_role.items())),
            working=by_status.get("WORKING", 0),
            available=by_status.get("AVAILABLE", 0),
            items=[a.to_dict() for a in agents],
        )

    def _collect_workflows(self) -> WorkflowSnapshot:
        definitions = self._workflow_store.list_workflows()
        runs = self._workflow_store.list_runs()
        if self._project_id is not None:
            # Phase 6A 项目隔离: 运行实例按 run.task_id → task.project 归属过滤
            task_proj = self._task_project_map()
            runs = [r for r in runs if task_proj.get(r.task_id) == self._project_id]
        by_status = Counter(r.status.value for r in runs)
        return WorkflowSnapshot(
            definitions=len(definitions),
            runs_total=len(runs),
            runs_by_status=dict(sorted(by_status.items())),
            definitions_items=[w.to_dict() for w in definitions],
            runs_items=[r.to_dict() for r in runs],
        )

    def _collect_executions(self) -> ExecutionSnapshot:
        requests = self._runtime_store.list_executions()
        if self._project_id is not None:
            # Phase 6A 项目隔离: 执行请求按 req.task_id → task.project 归属过滤
            task_proj = self._task_project_map()
            requests = [r for r in requests if task_proj.get(r.task_id) == self._project_id]
        results = {res.request_id: res for res in self._runtime_store.list_results()}
        by_status = Counter(req.status.value for req in requests)
        success = by_status.get("SUCCESS", 0)
        failed = by_status.get("FAILED", 0)
        items = []
        for req in requests:
            item = req.to_dict()
            res = results.get(req.id)
            item["result"] = res.to_dict() if res is not None else None
            items.append(item)
        return ExecutionSnapshot(
            total=len(requests),
            by_status=dict(sorted(by_status.items())),
            success=success,
            failed=failed,
            success_rate=(success / len(requests)) if requests else 0.0,
            items=items,
        )

    def _collect_checkpoints(self) -> CheckpointSnapshot:
        checkpoints = self._checkpoint_store.list()
        return CheckpointSnapshot(
            total=len(checkpoints),
            tasks=[c.task_id for c in checkpoints],
            items=[c.to_dict() for c in checkpoints],
        )

    def _task_project_map(self) -> dict[str, str]:
        """task_id → project 归属映射 (Projects View 与项目隔离共用, 只读)。"""
        return {t.id: t.project for t in self._task_store.list()}

    def _collect_projects(self) -> ProjectsSnapshot:
        """Projects View (Phase 6A): workspace 定义 ∪ 任务 project 值的每项目计数。

        计数口径 (与 models.ProjectSnapshot docstring 一致): task_count 直接按
        Task.project; workflow/execution 经 task_id → project 归属 (无对应任务
        的运行/执行不计入 — 孤儿记录无法归属, KISS); success_rate = 该项目
        SUCCESS 执行 / 总执行。project_id 过滤时只保留该项目 (缺省补零行)。
        """
        rows: dict[str, dict] = {}
        for pd in self._projects:  # workspace 项目定义 (含 0 计数种子)
            rows[pd.id] = self._project_row(pd.id, name=pd.name, language=pd.language, status=pd.status)
        task_proj = self._task_project_map()
        for t in self._task_store.list():
            pid = t.project or "default"
            task_proj[t.id] = pid
            rows.setdefault(pid, self._project_row(pid))["task_count"] += 1
        for r in self._workflow_store.list_runs():
            pid = task_proj.get(r.task_id)
            if pid is not None:
                rows.setdefault(pid, self._project_row(pid))["workflow_count"] += 1
        for req in self._runtime_store.list_executions():
            pid = task_proj.get(req.task_id)
            if pid is None:
                continue
            row = rows.setdefault(pid, self._project_row(pid))
            row["execution_count"] += 1
            if req.status.value == "SUCCESS":
                row["execution_success"] += 1
            elif req.status.value == "FAILED":
                row["execution_failed"] += 1
        items = []
        for pid in sorted(rows):
            row = rows[pid]
            total = row["execution_count"]
            row["success_rate"] = (row["execution_success"] / total) if total else 0.0
            items.append(ProjectSnapshot(**row))
        if self._project_id is not None:
            items = [p for p in items if p.id == self._project_id]
            if not items:
                items = [ProjectSnapshot(id=self._project_id, name=self._project_id, status="unknown")]
        return ProjectsSnapshot(total=len(items), items=items)

    @staticmethod
    def _project_row(pid: str, *, name: str = "", language: str = "", status: str = "unknown") -> dict:
        return {
            "id": pid, "name": name or pid, "language": language, "status": status,
            "task_count": 0, "workflow_count": 0, "execution_count": 0,
            "execution_success": 0, "execution_failed": 0,
        }

    def _collect_catalog(self) -> RuntimeCatalogSnapshot:
        """能力目录汇总 (RuntimeCatalog 读路径, 含默认定义基线; 未装配 → 空快照)。

        只读: 仅调 catalog.list() 读接口; 不写 catalog.json、不发事件
        (与 dashboard.viewed 由 CLI 命令层发出同款边界, ADR-0014 决策 6)。
        """
        if self._catalog_store is None:
            return RuntimeCatalogSnapshot()
        catalog = RuntimeCatalog(self._catalog_store)
        definitions = catalog.list()
        by_type = Counter(d.type for d in definitions)
        by_status = Counter(d.status.value for d in definitions)
        return RuntimeCatalogSnapshot(
            total=len(definitions),
            by_type=dict(sorted(by_type.items())),
            by_status=dict(sorted(by_status.items())),
            items=[d.to_dict() for d in definitions],
        )

    def _collect_metrics(self) -> MetricsSnapshot:
        counts = self._event_store.count_by_type()
        # 验证汇总: rule.completed 的结果列 (PASS/FAIL/SKIP/ERROR) 为粒度数据,
        # 单次验证的每规则一条, 无重复计数 (validation.* 事件序见 phase3a-status.md)。
        rule_events = self._event_store.query(event_type=EventType.VALIDATION_RULE_COMPLETED)
        results = Counter(e.result or "" for e in rule_events)
        return MetricsSnapshot(
            event_count=self._event_store.count(),
            event_type_counts=counts,
            validation=ValidationSummary(
                total=len(rule_events),
                pass_count=results.get("PASS", 0),
                fail_count=results.get("FAIL", 0),
                skip_count=results.get("SKIP", 0),
                error_count=results.get("ERROR", 0),
                runs=counts.get(EventType.VALIDATION_COMPLETED.value, 0),
                failed_runs=counts.get(EventType.VALIDATION_FAILED.value, 0),
            ),
            recovery_started=counts.get(EventType.RECOVERY_STARTED.value, 0),
            recovery_completed=counts.get(EventType.RECOVERY_COMPLETED.value, 0),
            recovery_failed=counts.get(EventType.RECOVERY_FAILED.value, 0),
        )

    def _collect_factory_metrics(self) -> FactoryMetrics:
        """工厂生产指标 (Phase 5B, ADR-0015): 复用 MetricsCollector 只读聚合。

        只读: 仅调各 store 读接口; 不发事件 (metrics.viewed 由 CLI 命令层发出,
        同 dashboard.viewed 边界)。
        """
        return MetricsCollector(
            event_store=self._event_store,
            task_store=self._task_store,
            agent_registry=self._agent_registry,
            workflow_store=self._workflow_store,
            runtime_store=self._runtime_store,
            project_id=self._project_id,
        ).collect()

    def _collect_recent_events(self) -> list[dict[str, Any]]:
        """最近事件 (最近优先, 上限 recent_limit)。项目过滤时按项目时间线取尾段。"""
        if self._project_id is not None:
            events = self._event_store.query(project_id=self._project_id)
            tail = events[-self._recent_limit:][::-1]
        else:
            tail = self._event_store.recent(self._recent_limit)  # 已按 seq 倒序
        return [e.model_dump(mode="json") for e in tail]

    # ------------------------------------------------------------------ Workspace 运营视图 (Phase 6B, ADR-0017)

    def _collect_agent_utilization(self) -> AgentUtilizationSummary:
        """跨项目 Agent 使用统计 (仅 workspace 模式; 复用 WorkspaceCollector)。"""
        return self._workspace.agent_utilization() if self._workspace else AgentUtilizationSummary()

    def _collect_runtime_usage(self) -> RuntimeUsageSummary:
        """Runtime 使用统计 (仅 workspace 模式; 复用 WorkspaceCollector)。"""
        return self._workspace.runtime_usage() if self._workspace else RuntimeUsageSummary()

    # ------------------------------------------------------------------ Git View (Phase 6C, ADR-0018)

    def _collect_git(self) -> GitSnapshot:
        """Git View 聚合: 每项目仓库状态 + 跨项目变更/提交 (仅 include_git 模式)。

        只读: 仅调 GitService 只读接口 (get_status/get_changes/get_commits,
        subprocess git 读命令); 不发事件 (git.* 审计由 CLI 命令层发出, 同
        dashboard.viewed 边界)。失败安全: 非 git 目录 → error 上下文照常入表,
        聚合永不抛错。默认关闭 — 既有 dashboard 行为/成本完全不变。
        """
        if not self._include_git or not self._git_services:
            return GitSnapshot()
        repos: list = []
        changes: list = []
        commits: list = []
        for service in self._git_services:
            repos.append(service.get_status())
            changes.extend(service.get_changes())
            commits.extend(service.get_commits(limit=self._git_commit_limit))
        commits.sort(key=lambda c: c.created_at, reverse=True)
        return GitSnapshot(
            total=len(repos),
            repos=repos,
            changes=changes,
            commits=commits[:self._git_commit_limit],
        )

    # ------------------------------------------------------------------ Change View (Phase 6D, ADR-0019)

    def _collect_change(self) -> ChangeSnapshot:
        """Change View 聚合: Execution Git Snapshots + L4 验证判定 (仅 include_change 模式)。

        只读: 仅调 ChangeStore.list 读接口 + 事件库 query (change.validation.completed);
        不发事件 (change.* 审计由 CLI 命令层发出, 同 dashboard.viewed 边界)。
        失败安全: 未装配 change_store → 空快照; 事件缺失 → validations 空。
        默认关闭 — 既有 dashboard 行为/成本完全不变 (同 include_git 模式)。
        """
        if not self._include_change or self._change_store is None:
            return ChangeSnapshot()
        snapshots = self._change_store.list(project_id=self._project_id)
        validations = self._event_store.query(
            event_type=EventType.CHANGE_VALIDATION_COMPLETED
        )
        if self._project_id is not None:
            validations = [e for e in validations if (e.project_id or "") == self._project_id]
        return ChangeSnapshot(
            total=len(snapshots),
            snapshots=[s.to_dict() for s in snapshots],
            validation_total=len(validations),
            validations=[
                {
                    "task_id": e.task_id,
                    "status": e.result,
                    "message": (e.payload or {}).get("message", ""),
                    "seq": e.seq,
                }
                for e in validations
            ],
        )

    # ------------------------------------------------------------------ Change Flow View (Phase 6E, ADR-0020)

    def _collect_changeflow(self) -> ChangeFlowSnapshot:
        """Change Flow View 聚合: Triggers + Evaluations + Workflow Links。

        只读: 仅调 ChangeTriggerRegistry.list 读接口 + 事件库 query
        (change.trigger.evaluated / change.workflow.started|completed); 不发
        事件 (change.* 审计由 CLI 命令层发出, 同 dashboard.viewed 边界)。
        失败安全: 未装配注册表 → 空快照; 事件缺失 → 对应段空。workflow_links
        按 run_id 配对 started/completed (result 取最近终态, 未终态 = STARTED)。
        默认关闭 — 既有 dashboard 行为/成本完全不变 (同 include_change 模式)。
        """
        if not self._include_changeflow or self._change_trigger_registry is None:
            return ChangeFlowSnapshot()
        triggers = self._change_trigger_registry.list()
        evaluations = self._event_store.query(
            event_type=EventType.CHANGE_TRIGGER_EVALUATED
        )
        started = self._event_store.query(
            event_type=EventType.CHANGE_WORKFLOW_STARTED
        )
        completed = self._event_store.query(
            event_type=EventType.CHANGE_WORKFLOW_COMPLETED
        )
        if self._project_id is not None:
            # 项目隔离: change.trigger.evaluated 事件无 project_id 字段, 经
            # task_id → task.project 归属过滤 (孤儿记录不计入, 同 run/exec 口径)
            task_proj = self._task_project_map()
            evaluations = [
                e for e in evaluations if task_proj.get(e.task_id) == self._project_id
            ]
            started = [
                e for e in started if (e.project_id or "") == self._project_id
            ]
            completed = [
                e for e in completed if (e.project_id or "") == self._project_id
            ]
        by_status = Counter(e.result or "" for e in evaluations)
        # workflow_links: started 事件 → 行; completed 事件按 run_id 合并终态
        links: dict[str, dict] = {}
        for e in started:
            p = e.payload or {}
            links[p.get("run_id") or e.task_id] = {
                "task_id": e.task_id,
                "workflow_id": p.get("workflow_id", ""),
                "run_id": p.get("run_id"),
                "trigger_id": p.get("trigger_id"),
                "status": "STARTED",
            }
        for e in completed:
            p = e.payload or {}
            key = p.get("run_id") or e.task_id
            row = links.get(key)
            if row is None:
                row = {
                    "task_id": e.task_id,
                    "workflow_id": p.get("workflow_id", ""),
                    "run_id": p.get("run_id"),
                    "trigger_id": p.get("trigger_id"),
                    "status": "STARTED",
                }
                links[key] = row
            row["status"] = p.get("result") or row["status"]
        return ChangeFlowSnapshot(
            trigger_total=len(triggers),
            triggers=[t.to_dict() for t in triggers],
            evaluation_total=len(evaluations),
            evaluations=[
                {
                    "task_id": e.task_id,
                    "trigger_id": e.payload.get("trigger_id") if e.payload else None,
                    "status": e.result,
                    "rules": len((e.payload or {}).get("rules", [])),
                    "triggered_workflow": (e.payload or {}).get("triggered_workflow"),
                    "run_id": (e.payload or {}).get("run_id"),
                    "error": (e.payload or {}).get("error"),
                    "seq": e.seq,
                }
                for e in evaluations
            ],
            workflow_links_total=len(links),
            workflow_links=list(links.values()),
            by_status=dict(sorted(by_status.items())),
        )

    # ------------------------------------------------------------------ Understanding View (Phase 7, ADR-0021)

    def _collect_understanding(self) -> UnderstandingSnapshot:
        """Understanding View 聚合: 每项目阶段 + 置信度 + 缺失 (仅 include 模式)。

        只读: 每项目跑一次 UnderstandingService.analyze (无 logger — 收集器
        不发事件, 同 git/change view 边界); 失败安全: 目录缺失/分析异常 →
        跳过该项目, 聚合永不抛错。默认关闭 — 既有 dashboard 行为/成本完全
        不变 (同 include_git 模式)。
        """
        if not self._include_understanding or not self._understanding_paths:
            return UnderstandingSnapshot()
        from ai_factory_os.services.conversation.service import (
            UnderstandingService,  # 延迟导入: 零 Core 依赖
        )

        items: list[UnderstandingItem] = []
        for project_id, path in self._understanding_paths:
            try:
                report = UnderstandingService().analyze(path)
            except Exception:
                continue  # 失败安全: 单项目分析失败不影响整视图
            items.append(UnderstandingItem(
                project=project_id,
                path=report.path,
                stage=report.stage.stage,
                confidence=report.stage.confidence,
                present=[a.artifact for a in report.artifacts if a.present],
                missing=list(report.missing.missing),
            ))
        items.sort(key=lambda it: it.project)
        return UnderstandingSnapshot(total=len(items), items=items)

    # ------------------------------------------------------------------ Provider View (Phase 8A, ADR-0022)

    def _collect_providers(self) -> ProviderSnapshot:
        """Provider 目录汇总 (ProviderRegistry 只读合并视图; 未装配/未开启 → 空快照)。

        只读: 仅调 registry.list()/default() 读接口 (合并视图 = 默认定义基线
        hermes + 已持久化定义, 见 providers/registry.py); 不发事件
        (provider.viewed 由 CLI 命令层发出, 同 dashboard.viewed 边界)。
        Phase 8B-2 (ADR-0024) 增强: 装配 usage_store 时聚合使用/成本/性能
        汇总 (UsageStore.list + stats_from_usage 只读计算) — 默认空 (无
        usage 数据 → 既有 Provider View 逐位不变, 零回归)。
        失败安全: 未装配 registry / include_provider 关闭 → ProviderSnapshot()
        空快照, 聚合永不抛错; registry 异常 (如损坏 catalog.json) → 空快照
        (同 include_git 失败安全哲学)。默认关闭 — 既有 dashboard 行为/成本
        完全不变 (同 include_git 模式); 本模块零顶层 imports providers
        (Removal Isolation: 删除 providers 不影响 Factory)。
        """
        if not self._include_provider or self._provider_registry is None:
            return ProviderSnapshot()
        try:
            definitions = self._provider_registry.list()
            default = self._provider_registry.default()
        except Exception:
            return ProviderSnapshot()  # 失败安全: 目录异常不影响整视图
        by_type = Counter(d.type for d in definitions)
        by_status = Counter(d.status.value for d in definitions)
        snapshot = ProviderSnapshot(
            total=len(definitions),
            by_type=dict(sorted(by_type.items())),
            by_status=dict(sorted(by_status.items())),
            default=default.id if default is not None else None,
            items=[d.to_dict() for d in definitions],
        )
        self._collect_provider_usage(snapshot)
        return snapshot

    def _collect_provider_usage(self, snapshot: ProviderSnapshot) -> None:
        """Provider View 使用/成本/性能汇总 + 综合推荐 (Phase 8B-2/8B-3, 可选列默认空)。

        只读: UsageStore.list() + stats_from_usage() (从 usage 计算不落库);
        未装配 usage_store → 空 (默认, 零回归); 任何异常 → 空 (失败安全,
        usage 是审计增强数据, 不影响 Provider 目录视图)。
        Phase 8B-3 (ADR-0025): 追加失败率/平均时长聚合 + 三分数加权综合推荐
        (CostAwareSelector 空需求推荐 — 能力矩阵平均 + 成本分 + 实测性能分,
        只展示不自动切换); 能力/成本基线缺失或 usage 不足 → 推荐 None。
        """
        if self._usage_store is None:
            return
        try:
            from providers.usage import stats_from_usage

            stats = stats_from_usage(self._usage_store.list(), period="all")
        except Exception:
            return  # 失败安全: usage 聚合异常不影响整视图
        snapshot.usage_by_provider = {s.provider_id: s.to_dict() for s in stats}
        snapshot.usage_total_calls = sum(s.calls for s in stats)
        snapshot.usage_total_cost = round(sum(s.total_cost for s in stats), 6)
        calls = snapshot.usage_total_calls
        ok = sum(round(s.success_rate * s.calls) for s in stats)
        snapshot.usage_success_rate = round(ok / calls, 4) if calls else 0.0
        snapshot.usage_failure_rate = round(1.0 - (ok / calls), 4) if calls else 0.0
        weighted_latency = sum(s.avg_latency_ms * s.calls for s in stats)
        snapshot.usage_avg_latency_ms = round(weighted_latency / calls, 2) if calls else 0.0
        snapshot.usage_avg_duration_ms = snapshot.usage_avg_latency_ms  # 同口径别名
        if not calls:
            return  # 无执行经验 → 不推荐 (无性能证据)
        self._collect_provider_recommendation(snapshot, stats)

    def _collect_provider_recommendation(
        self, snapshot: ProviderSnapshot, stats: list,
    ) -> None:
        """Provider View 综合推荐 (Phase 8B-3, 默认关零回归)。

        复用 CostAwareSelector (空 TaskRequirement): capability 矩阵平均 +
        cost_score (默认成本基线) + performance_score (实测统计) 加权排序,
        取最优候选展示 — 只展示不自动切换 (评审调整 4)。能力/成本基线经
        providers.definitions 默认值 (自定义 Provider 无基线 → 不参与,
        无能力证据不推荐); 任何异常 → 推荐 None (失败安全)。
        """
        try:
            from providers.definitions import DEFAULT_CAPABILITY_PROFILES, DEFAULT_COST_MODELS
            from providers.selector import CostAwareSelector
            from providers.types import TaskRequirement
            from providers.usage import stats_by_provider

            if self._usage_store is None:
                return  # 未装配 usage_store → 不推荐 (调用方已前置, 防御性)
            selector = CostAwareSelector(
                self._provider_registry,
                DEFAULT_CAPABILITY_PROFILES,
                DEFAULT_COST_MODELS,
                usage_stats=stats_by_provider(
                    self._usage_store.list(), period="all",
                ),
            )
            recommendation = selector.recommend(
                TaskRequirement(task_type="dashboard", required_capabilities=[]),
            )
            if recommendation is not None:
                snapshot.usage_recommended = recommendation.provider_id
                snapshot.usage_recommended_score = recommendation.score
        except Exception:
            return  # 失败安全: 推荐是展示增强, 不影响 Provider 视图

    # ------------------------------------------------------------------ Product View (Phase 9A, ADR-0026)

    def _collect_product(self) -> ProductSnapshot:
        """Product Intelligence 汇总 (ProductStore 独立空间只读; 未装配/未开启 → 空快照)。

        只读: 仅调 ProductStore 读接口 (list_ideas/list_artifacts/list_requests/
        list_workflows/list_decisions); 不发事件 (idea.*/approval.* 审计由 CLI 命令层发出,
        同 dashboard.viewed 边界)。失败安全: 未装配 product_store /
        include_product 关闭 → ProductSnapshot() 空快照; store 异常 (如损坏
        文件) → 空快照 (同 include_git 失败安全哲学)。默认关闭 — 既有
        dashboard 行为/成本完全不变; 本模块零顶层 imports product (Removal
        Isolation: 删除 product 不影响 Factory)。

        Phase 9C (ADR-0028): approvals 行富化 artifact_type/artifact_version/
        confidence/required_action (与 service.approval_queue 同构, 纯只读联表)
        + 终态计数 + approval_history 联表 (请求 + 决定, 与 service.approval_history
        同构) — 默认空/0, 无 9c 数据时既有 Product View 输出逐位不变。
        """
        if self._product_store is None:
            return ProductSnapshot()
        if not self._include_product:
            # Phase 9d: include_lifecycle 独立开关 — Lifecycle View 不依赖
            # include_product (默认关, 零回归; 仅聚合生命周期段)。
            return ProductSnapshot(lifecycle=self._collect_lifecycle())
        try:
            ideas = self._product_store.list_ideas()
            artifacts = self._product_store.list_artifacts()
            requests = self._product_store.list_requests()
            workflows = self._product_store.list_workflows()
            decisions = self._product_store.list_decisions()
        except Exception:
            return ProductSnapshot()  # 失败安全: 产品数据异常不影响整视图
        by_type = Counter(a.type for a in artifacts)
        by_status = Counter(w.status for w in workflows)
        # Phase 9B: 生成产物 = 含 generation_context 的 Artifact (生成框架
        # 上下文记录), 按 status 计数 (completed/failed — generation 状态列);
        # experience 计数来自注入的 ExperienceStore (默认 None → 0, 零回归)。
        generations = [
            a for a in artifacts
            if isinstance(a.content, dict) and "generation_context" in a.content
        ]
        generations_by_status = Counter(a.status for a in generations)
        experiences: list = []
        if self._experience_store is not None:
            try:
                experiences = self._experience_store.list()
            except Exception:
                experiences = []  # 失败安全: 经验数据异常不影响整视图
        # Phase 9C: 审批行富化 + 历史联表 (纯只读, artifact 缺失失败安全)。
        artifact_by_id = {a.id: a for a in artifacts}
        approvals: list[dict[str, Any]] = []
        history_rows: list[dict[str, Any]] = []
        decision_by_request = {d.request_id: d for d in decisions}
        for rq in requests:
            art = artifact_by_id.get(rq.artifact_id)
            approvals.append({
                **rq.to_dict(),
                "artifact_type": art.type if art is not None else None,
                "artifact_version": art.version if art is not None else rq.artifact_version,
                "confidence": art.confidence if art is not None else 0.0,
                "required_action": _required_action(rq.status),
            })
            row = rq.to_dict()
            decision = decision_by_request.get(rq.id)
            row["decision"] = decision.to_dict() if decision is not None else None
            history_rows.append(row)
        return ProductSnapshot(
            idea_total=len(ideas),
            ideas=[i.to_dict() for i in ideas],
            artifact_total=len(artifacts),
            artifacts_by_type=dict(sorted(by_type.items())),
            artifacts=[a.to_dict() for a in artifacts],
            product_decisions=by_type.get("product_decision", 0),
            approval_pending=sum(1 for r in requests if r.status == "pending"),
            approval_approved=sum(1 for r in requests if r.status == "approved"),
            approval_denied=sum(1 for r in requests if r.status == "denied"),
            approvals=approvals,
            approval_rejected=sum(1 for r in requests if r.status == "rejected"),
            approval_changes_requested=sum(1 for r in requests if r.status == "changes_requested"),
            approval_delegated=sum(1 for r in requests if r.status == "delegated"),
            approval_history=history_rows,
            workflow_total=len(workflows),
            workflows_by_status=dict(sorted(by_status.items())),
            workflows=[w.to_dict() for w in workflows],
            generation_total=len(generations),
            generations_by_status=dict(sorted(generations_by_status.items())),
            generations=[a.to_dict() for a in generations],
            experience_total=len(experiences),
            experiences=[e.to_dict() for e in experiences],
            lifecycle=self._collect_lifecycle(),
        )

    def _collect_lifecycle(self) -> LifecycleSnapshot:
        """生命周期编排汇总 (Phase 9d, ADR-0029; lifecycle.json 双节只读)。

        只读: 仅调 ProductStore 读接口 (list_lifecycles/list_decision_artifacts/
        list_requests/list_artifacts); 不发事件 (product.lifecycle.* 审计由 CLI
        命令层发出, 同 dashboard.viewed 边界)。失败安全: 未装配 product_store /
        include_lifecycle 关闭 → LifecycleSnapshot() 空快照; store 异常 → 空
        快照 (同 include_product 失败安全哲学)。默认关闭 — 既有 dashboard 行为/
        成本完全不变; 本模块零顶层 imports product (Removal Isolation 源码级
        断言, 不跨包引用 — next_actions 与 engine._next_actions 同构的纯函数副本)。
        """
        if not self._include_lifecycle or self._product_store is None:
            return LifecycleSnapshot()
        try:
            lifecycles = self._product_store.list_lifecycles()
            decisions = self._product_store.list_decision_artifacts()
            requests = self._product_store.list_requests()
            artifacts = self._product_store.list_artifacts()
        except Exception:
            return LifecycleSnapshot()  # 失败安全: 生命周期数据异常不影响整视图
        by_status = Counter(lc.status for lc in lifecycles)
        idea_ids = {lc.idea_id for lc in lifecycles}
        request_by_id = {r.id: r for r in requests}
        current_stages: list[dict[str, Any]] = []
        pending_approvals: list[dict[str, Any]] = []
        next_actions: list[dict[str, Any]] = []
        for lc in lifecycles:
            stage = lc.current_stage
            stage_dict = stage.to_dict() if stage is not None else None
            pending = None
            if stage is not None and stage.kind == "approval":
                req = None
                if stage.approval_request_id is not None:
                    req = request_by_id.get(stage.approval_request_id)
                if req is not None and req.status == "pending":
                    pending = req.to_dict()
            # completed → 无当前阶段 (与 engine.status 同口径; 已交 Core 执行)。
            if stage is not None and lc.status != "completed":
                current_stages.append({
                    "lifecycle_id": lc.id,
                    "idea_id": lc.idea_id,
                    **(stage.to_dict()),
                })
            if pending is not None:
                pending_approvals.append(pending)
            next_actions.append({
                "idea_id": lc.idea_id,
                "lifecycle_id": lc.id,
                "status": lc.status,
                "current_stage": stage.name if stage is not None else None,
                "actions": _lifecycle_next_actions(lc.idea_id, lc.status, stage_dict, pending),
            })
        lifecycle_artifacts = [
            a for a in artifacts
            if isinstance(a.content, dict) and a.content.get("idea_id") in idea_ids
        ]
        lifecycle_decisions = [d for d in decisions if d.idea_id in idea_ids]
        return LifecycleSnapshot(
            lifecycle_total=len(lifecycles),
            by_status=dict(sorted(by_status.items())),
            lifecycles=[lc.to_dict() for lc in lifecycles],
            current_stages=current_stages,
            pending_approvals=pending_approvals,
            artifacts=[a.to_dict() for a in lifecycle_artifacts],
            decisions=[d.to_dict() for d in lifecycle_decisions],
            next_actions=next_actions,
        )
