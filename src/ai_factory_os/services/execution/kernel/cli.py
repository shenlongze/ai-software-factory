"""src/ai_factory_os/services/execution/kernel/cli.py — 执行 CLI (`factory-exec` console script + 主 CLI 共享命令)。

命令 (Phase A 任务清单):
```
factory-exec exec run --project DIR --task T [--objective O] [--requirement R]
                      [--employee EID] [--agent AID] [--provider P] [--test-cmd CMD]
factory-exec exec status [--id RESULT_ID]
factory-exec exec providers [--provider P]
factory-exec exec approval approve --id APR --by NAME [--comment C]
factory-exec exec approval deny    --id APR --by NAME [--comment C]
factory-exec exec approval apply   --id APR [--project DIR]
factory-exec exec approval list [--status pending|approved|rejected]
```

架构 (同 factory-org/org/cli.py):
- cmd_* 函数签名 (root: Path, args) → dict — 主 CLI (factory-core/cli) 延迟
  import 本模块后复用同一实现 (exec 命令并入主 CLI, 单一实现零复制)。
- 每命令在 logger_scope 内打开事件库 (root/factory.db) + EventLogger,
  event_seq 在块内取 (WAL 关闭陷阱)。
- 错误映射: NotFoundError 类 → exit_code 7 (未找到), 其余业务错误 → 1;
  cmd_* 捕获返回错误 dict, 不抛。
- 只读命令发审计事件 (ADR-0002: 所有 CLI 行为必须产生 Event —
  exec status/approval list 发 org.execution.viewed)。

Removal Isolation: 本模块只依赖 factory-core events/intelligence 层 + 可选
factory-org (Employee 解析); factory-core 零顶层 imports 本包。
"""

from __future__ import annotations

import argparse
import subprocess
import sys
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any

from ai_factory_os.infrastructure.events.logger import EventLogger
from ai_factory_os.infrastructure.events.store import EventStore
from ai_factory_os.infrastructure.events.types import EventType
from ai_factory_os.infrastructure.llm.provider import ProviderRegistry
from ai_factory_os.services.execution.types import (
    AgentInstance,
    ExecutionRequest,
    ExecutionResult,
    new_id,
)
from ai_factory_os.services.governance import ApprovalRuntimeError
from ai_factory_os.services.governance.service import ApprovalGate as _GovApprovalGate
from ai_factory_os.services.governance.store import ApprovalStore

from . import events as exec_events
from .agent_runtime import AgentRuntime
from .experience import ExperienceRecorder
from .store import ExecStore

DEFAULT_ROOT = Path.home() / ".factory"


class ExecCliError(Exception):
    """CLI 业务错误 (携带退出码; 未找到=7 / 其余=1)。"""

    def __init__(self, message: str, exit_code: int = 1):
        super().__init__(message)
        self.message = message
        self.exit_code = exit_code


@contextmanager
def _logger_scope(root: Path) -> Iterator[EventLogger]:
    """打开事件库 + EventLogger 作用域 (退出关闭连接, 同 ctx.logger_scope)。"""
    store = EventStore(root / "factory.db")
    try:
        yield EventLogger(store)
    finally:
        store.close()


def _exec_store(root: Path) -> ExecStore:
    return ExecStore(root / "exec")


def _error(message: str, exit_code: int = 1) -> dict:
    return {"ok": False, "error": message, "exit_code": exit_code}


def _import_llm_control_module() -> Any:
    """加载 LLMControlPlane 模块 (双名解析: wheel → factory_console / 源码 → factory-console)。

    S10-031 (First User Release): 发布包经 package_dir 映射为合法包名 factory_console
    (目录 factory-console 含连字符, 无法直接 import); 源码运行仍用 factory-console.
    两者取其一, 失败回退 (调用方失败安全)。
    """
    import importlib

    # ★ 2026-09-15: llm_control 已迁入新地基（infrastructure/llm/providers/control_plane.py）
    #   ⇒ 这里改指新位置; 旧路径保留一档兜底（老区若仍在, 不打断）。
    for name in (
        "ai_factory_os.infrastructure.llm.providers.control_plane",
        "factory_console.llm_control",
        "factory-console.llm_control",
    ):
        try:
            return importlib.import_module(name)
        except (ImportError, ModuleNotFoundError):
            continue
    raise ImportError("LLMControlPlane unavailable (infrastructure.llm.providers.control_plane)")


def _default_provider_id(root: Path | str | None = None) -> str | None:
    """默认 provider id: 由**调用方 root** 的 providers.json 决定 —— 返回 None 表示无可用者。

    ★ 2026-11-22（P-069 修复）:
      原来 `LLMControlPlane()` **无参构造** ⇒ 永远读 `~/.factory/providers.json`，
      **完全无视调用方的 `--root`**；且失败时 `or "anthropic"` 把默认值硬编码成
      anthropic ⇒ 隔离运行会拿生产配置、配置坏了会静默换 provider ✗
      现在:
        · 传 root ⇒ 读 `<root>/providers.json`
        · 传 None ⇒ 读生产（仅兼容旧调用者；CLI 一律传 root）
        · 无可用 provider / 配置读取失败 ⇒ 返回 **None**，由调用方明确报错
      注意: 这里不再有任何隐式 provider 回退。显式选择 anthropic 仍然合法
      （那是用户的意图，由 Provider 专用适配分支处理，见 _provider_registry）。
    """
    try:
        mod = _import_llm_control_module()
        if root is not None:
            plane = mod.LLMControlPlane(Path(root) / "providers.json")
        else:
            plane = mod.LLMControlPlane()
        return plane.selected_provider_id()
    except Exception:  # noqa: BLE001 — 配置不可读 ⇒ 无默认（调用方必须明确失败）
        return None


# ------------------------------------------------------------------ 统一路由入口

def _route_for_execution(root: Path | str | None = None,
                         explicit_provider: str | None = None,
                         explicit_model: str | None = None,
                         required_capabilities: list[str] | None = None) -> Any:
    """调统一路由 `LLMRouter.route()` → `RouteDecision`（执行层唯一决策来源）。

    ★ 2026-11-22（R-01 架构裁决）: 所有执行入口必须经此处拿决策，
      **不得**再用 `selected_provider_id()` / `models[0]` 自行挑选。

    返回 None 表示路由未产出决策（没有可用 provider）——
      调用方必须把它转成明确错误，不能隐式兜底到任何 provider。

    失败语义: L1 显式指定非法 ⇒ 抛 `UserExplicitError`（由调用方转为明确错误）。
    """
    from ai_factory_os.infrastructure.llm.providers.model_catalog import ModelCatalog
    from ai_factory_os.infrastructure.llm.providers.router import LLMRouter

    llm_control = _import_llm_control_module()
    if root is not None:
        _root = Path(root)
        plane = llm_control.LLMControlPlane(_root / "providers.json")
        _models_file = _root / "models.json"
    else:
        plane = llm_control.LLMControlPlane()
        from ai_factory_os.infrastructure.llm.providers.control_plane import (
            LLMControlPlane as _CP,
        )
        _models_file = Path(plane._providers_file).parent / "models.json"  # noqa: SLF001

    catalog = (ModelCatalog(_models_file, control_plane=plane)
               if _models_file.is_file() else None)
    router = LLMRouter(control_plane=plane, model_catalog=catalog)
    return router.route(
        explicit_provider=explicit_provider or None,
        explicit_model=explicit_model or None,
        required_capabilities=required_capabilities or None,
    )


# ------------------------------------------------------------------ 装配点

def _provider_registry(root: Path | str | None = None,
                       decision: Any = None) -> ProviderRegistry:
    """Provider 注册表装配点 (延迟 import; 测试 monkeypatch 注入 mock)。

    ★ 2026-11-21 修（隔离缺陷）: root 非空时读 `<root>/providers.json`。

    ★ 2026-11-22（R-01）: 新增 `decision` 参数 —— 传入 `RouteDecision` 时，
      **模型由路由决定**，不再取 `models[0]`。
      原来这里只按 `selected_provider_id()` + `resolve_runtime_config()` 装配，
      装配出的 model 永远是 providers.json 里声明的第一个 ⇒ 路由结论被丢弃 ✗
      现在 `resolve_runtime_config(pid, decision.model_id)` 会做归属校验，
      不属于该 Provider 则返回 None ⇒ 走下面明确的失败分支，不静默换模型。
    """
    try:

        llm_control = _import_llm_control_module()
        if root is not None:
            plane = llm_control.LLMControlPlane(Path(root) / "providers.json")
        else:
            plane = llm_control.LLMControlPlane()
        pid = getattr(decision, "provider_id", None) or plane.selected_provider_id()
        _mid = getattr(decision, "model_id", None)
        if pid is not None:
            cfg = plane.resolve_runtime_config(pid, model_id=_mid)
            if cfg:
                registry = ProviderRegistry()
                if pid == "anthropic":
                    from .providers.anthropic import (
                        DEFAULT_BASE_URL,
                        DEFAULT_MODEL,
                        AnthropicProvider,
                    )

                    provider = AnthropicProvider(
                        api_key=cfg.get("api_key") or None,
                        model=cfg.get("model") or DEFAULT_MODEL,
                        base_url=cfg.get("base_url") or DEFAULT_BASE_URL,
                    )
                else:
                    # deepseek/openai/ollama → OpenAI 兼容 Chat Completions 端点
                    from .providers.openai import (
                        DEFAULT_BASE_URL,
                        DEFAULT_MODEL,
                        OpenAIProvider,
                    )

                    kwargs: dict[str, Any] = {
                        "model": cfg.get("model") or DEFAULT_MODEL,
                        "base_url": cfg.get("base_url") or DEFAULT_BASE_URL,
                        "input_rate_per_1k": cfg.get("input_rate_per_1k"),
                        "output_rate_per_1k": cfg.get("output_rate_per_1k"),
                        "extra_body": cfg.get("extra_body"),
                    }
                    # ★ B1 修复: 超时随配置走 (未配置 ⇒ 不传, 沿用 Adapter 默认 120s)
                    if cfg.get("timeout_s"):
                        kwargs["timeout"] = float(cfg["timeout_s"])
                    if pid == "ollama":
                        kwargs["api_key"] = "ollama"  # 本地占位 (同 workflow_runner)
                    else:
                        kwargs["api_key"] = cfg.get("api_key") or None
                    provider = OpenAIProvider(**kwargs)
                provider.provider_id = pid  # 实例级覆盖 → registry.get(pid) 命中
                registry.register(provider)
                return registry
    except Exception:  # noqa: BLE001 — 失败安全: ControlPlane 不可用 → 回退不抛
        pass
    from ai_factory_os.infrastructure.llm.provider import default_registry

    return default_registry()


def _open_experience_analyzer(root: Path, logger: Any) -> Any:
    """10A-4 ExperienceAnalyzer 装配点 (intelligence 缺失 → None, 失败安全)。"""
    try:
        from ai_factory_os.services.learning.experience import ExperienceAnalyzer
        from ai_factory_os.services.learning.store import ExperienceStore

        return ExperienceAnalyzer(ExperienceStore(root / "intelligence"), logger=logger)
    except ImportError:
        return None


def _resolve_employee(root: Path, employee_ref: str) -> Any:
    """员工解析 (org store; factory-org 缺失/员工不存在 → ExecCliError 7)。"""
    try:
        from ai_factory_os.services.organization.store import OrgStore
    except ImportError:
        raise ExecCliError("factory-org 未安装 (缺 factory-org/ 包)", exit_code=7)
    employee = OrgStore(root / "org").get_employee(employee_ref)
    if employee is None:
        raise ExecCliError(f"employee not found: {employee_ref}", exit_code=7)
    return employee


# ------------------------------------------------------------------ exec run

def cmd_exec_run(root: Path, args: Any) -> dict:
    """exec run — 执行请求 → Runtime (沙箱 + patch + 产物 + org.execution.* 链)。"""
    with _logger_scope(root) as logger:
        store = _exec_store(root)
        project_dir = Path(getattr(args, "project", "") or "")
        if not project_dir.is_dir():
            return _error(f"project dir not found: {project_dir}", exit_code=1)
        employee = None
        if getattr(args, "employee", None):
            try:
                employee = _resolve_employee(root, args.employee)
            except ExecCliError as exc:
                return _error(exc.message, exit_code=exc.exit_code)
        agent_id = getattr(args, "agent", None) or "developer-1"
        # S10-114: 从 agents.json 读该 Agent 的 skills (外部注册, 注入执行 prompt)
        agent_skills: list[str] = []
        try:
            import json as _json
            from pathlib import Path as _P
            ag_file = _P(root) / "agents" / "agents.json"
            if ag_file.is_file():
                _d = _json.loads(ag_file.read_text(encoding="utf-8")) or {}
                _agents = _d.get("agents") if isinstance(_d, dict) and "agents" in _d else _d
                if isinstance(_agents, dict) and agent_id in _agents:
                    _sk = _agents[agent_id].get("skills") or []
                    agent_skills = [str(x) for x in _sk]
        except Exception:  # noqa: BLE001 — 技能读取失败不影响执行
            pass
        agent = AgentInstance(id=agent_id, skills=agent_skills)
        # ★ 2026-11-22（R-01）: **先路由，再装配**。
        #   路由是所有执行入口的唯一决策权威；Runtime 不得独立选 model。
        _explicit = getattr(args, "provider", None)
        _explicit_model = getattr(args, "model", None)
        try:
            _decision = _route_for_execution(root, _explicit, _explicit_model)
        except Exception as exc:  # noqa: BLE001 — 路由失败 ⇒ 明确失败，不隐式兜底
            return _error(f"routing failed: {type(exc).__name__}: {exc}", exit_code=1)
        if _decision is None:
            return _error(
                "no usable provider/model: 该 root 下没有可路由的 Provider"
                "（检查 providers.json 的 enabled / api_key_ref，或显式给 --provider）",
                exit_code=1)
        try:
            registry = _provider_registry(root, decision=_decision)
            provider_id = _decision.provider_id
            provider = registry.get(provider_id)
        except ImportError:
            return _error("provider registry unavailable (factory-exec providers 缺失)", exit_code=1)
        if provider is None:
            # 路由给了 provider/model，但装配不出来 ⇒ 失败关闭（绝不换成别的模型）
            _pc_enabled = None
            try:
                from ai_factory_os.infrastructure.llm.providers.control_plane import (
                    LLMControlPlane as _CP,
                )
                _cfg = _CP(Path(root) / "providers.json").get_provider(provider_id)
                _pc_enabled = None if _cfg is None else bool(_cfg.enabled)
            except Exception:  # noqa: BLE001 — 诊断失败不影响主错误
                _pc_enabled = None
            _why = ("已禁用（factory provider enable 启用）" if _pc_enabled is False
                    else f"无法装配 provider={provider_id!r} model={_decision.model_id!r}"
                         f"（model 可能不在该 Provider 的 models 里）")
            return _error(
                f"provider {provider_id!r} {_why} (available: {registry.ids()})",
                exit_code=1,
            )
        capabilities = list(getattr(employee, "capabilities", None) or [])
        request = ExecutionRequest(
            id=new_id("EXR"),
            task_id=getattr(args, "task", "") or "",
            objective=getattr(args, "objective", None) or f"Complete task {args.task}",
            requirement=getattr(args, "requirement", "") or "",
            input={
                "project_dir": str(project_dir),
                "provider_id": provider.provider_id,
                # ★ 2026-11-22（R-01）: 路由决策的 model 与 decision_id 一起传给执行体。
                #   执行体（含 hermes 子进程）**不得**自行换模型；
                #   decision_id 供执行记录关联"这次调用按哪个决策发的"。
                "model_id": _decision.model_id or "",
                "decision_id": _decision.decision_id or "",
                "routing_policy": _decision.routing_policy or "",
                "employee_id": getattr(employee, "id", "") or "",
                "capabilities": capabilities,
            },
        )
        experience = ExperienceRecorder(_open_experience_analyzer(root, logger))
        runtime = AgentRuntime(
            provider,
            store=store,
            logger=logger,
            validation_command=getattr(args, "test_cmd", None),
            artifacts_dir=store.dir,
            experience=experience,
            # ★ 2026-11-21: 接入审批门 —— 否则 patch 生成后无人建审批记录，
            #   工作区文件永远不落地（approved gate 形同虚设）
            approval_gate=_approval_gate(root, logger),
        )
        result = runtime.execute(request, employee=employee, agent_instance=agent)

        # 学习钩子 (执行收尾, 失败安全): 经验入库 —— 与会话入口对齐。
        # 审计 2026-09-14: 本条路径(factory run)此前未接学习, 导致 CLI 跑任务零学习产出。
        # ★ 2026-09-15 已切新地基: services/learning 的 ExperienceAnalyzer.record_experience
        #   （Feedback Loop 入口; 老区 memory/learning_loop 整体要删, 不兼容）
        try:
            analyzer = _open_experience_analyzer(root, logger)
            if analyzer is not None:
                _ok = bool(result.is_success)
                analyzer.record_experience(
                    subject_id=str(getattr(args, "agent", "") or "developer"),
                    subject_type="agent",
                    task_type="development",   # 执行链目前只有开发类任务
                    capability=[],
                    result="success" if _ok else "failure",
                    score=1.0 if _ok else 0.5,
                    evidence=[],
                )
        except Exception:  # noqa: BLE001 — 失败安全: 学习故障不阻断执行
            pass
        # ★ 2026-09-22（Founder 点单第 6 件: 学习自治扩展到其它域）:
        #   上面只落 agent 域 ⇒ 这一跑用到的**技能**一条经验都不落 ✗
        #   这里按 agent.skills 逐个落 skill 域经验（同该次执行结果; 失败安全 ✓）
        try:
            from ai_factory_os.services.learning.types import Evidence, EvidenceSource

            analyzer_sk = _open_experience_analyzer(root, logger)
            if analyzer_sk is not None:
                _ok_sk = bool(result.is_success)
                for _sk in list(getattr(agent, "skills", None) or []):
                    _sid = getattr(_sk, "id", None) or getattr(_sk, "name", None) or str(_sk)
                    analyzer_sk.record_experience(
                        subject_id=str(_sid),
                        subject_type="skill",
                        task_type="development",
                        capability=[],
                        result="success" if _ok_sk else "failure",
                        score=1.0 if _ok_sk else 0.5,
                        evidence=[Evidence(source_type=EvidenceSource.EVENT,
                                           source_id=str(getattr(request, "execution_id", "") or ""),
                                           description="该次执行（本技能被用于其中）")],
                    )
        except Exception:  # noqa: BLE001 — 失败安全 ✓
            pass
        terminal = (
            EventType.ORG_EXECUTION_COMPLETED
            if result.is_success
            else EventType.ORG_EXECUTION_FAILED
        )
        event_seq = exec_events.last_seq(logger, terminal)
    return {
        "ok": True,
        "command": "run",
        "request_id": request.id,
        "result_id": result.id,
        "status": result.status.value,
        "error": result.error,
        "artifacts": [a.to_dict() for a in result.artifacts],
        "usage": result.usage,
        "report": result.report,
        "event_seq": event_seq,
        # S10-117 C-3: 多候选优选评估明细透出 (候选 >1 时非空; 单候选 → {})
        "evaluation": result.evaluation,
        "exit_code": 0 if result.is_success else 1,
    }


# ------------------------------------------------------------------ exec status

def cmd_exec_status(root: Path, args: Any) -> dict:
    """exec status — 执行结果清单/详情 (发 org.execution.viewed 审计)。"""
    with _logger_scope(root) as logger:
        store = _exec_store(root)
        result_id = getattr(args, "id", None)
        if result_id:
            result = store.get_result(result_id)
            if result is None:
                return _error(f"result not found: {result_id}", exit_code=7)
            results = [result]
        else:
            results = store.list_results()
        approvals = store.list_approvals()
        exec_events.record_execution_viewed(
            logger, count=len(results) + len(approvals)
        )
        event_seq = exec_events.last_seq(logger, EventType.ORG_EXECUTION_VIEWED)
    return {
        "ok": True,
        "command": "status",
        "count": len(results),
        "results": [r.to_dict() for r in results],
        "approval_count": len(approvals),
        "event_seq": event_seq,
        "exit_code": 0,
    }


def cmd_exec_providers(root: Path, args: Any) -> dict:
    """exec providers — Provider 配置预检 (key 缺失 → 明确提示 + 指引, BLOCKED 标注)。

    检查内置 Provider 的 API key 环境变量是否设置 (不假装成功: configured=True
    仅表示 key 已设置, 真实调用仍需 run/Benchmark 验证)。发 org.execution.viewed
    审计 (ADR-0002 只读命令)。
    """
    from ai_factory_os.infrastructure.llm.provider import ProviderConfigChecker

    with _logger_scope(root) as logger:
        checker = ProviderConfigChecker()
        statuses = checker.check(getattr(args, "provider", None) or None)
        summary = checker.summary()
        exec_events.record_execution_viewed(logger, count=len(statuses))
        event_seq = exec_events.last_seq(logger, EventType.ORG_EXECUTION_VIEWED)
    return {
        "ok": True,
        "command": "providers",
        "providers": summary["providers"],
        "configured_ids": summary["configured_ids"],
        "blocked": summary["blocked"],
        "any_configured": summary["any_configured"],
        "message": summary["message"],
        "event_seq": event_seq,
        "exit_code": 0,
    }


# ------------------------------------------------------------------ exec approval

def _patch_artifact_path(result: ExecutionResult) -> str:
    """执行结果的 patch Artifact 落盘路径 (缺失 → 响亮错误)。

    ★ 2026-09-15 自 kernel/approval.py 搬入（那套 ApprovalGate 已由 governance 统一）。
    """
    for artifact in result.artifacts:
        if artifact.type.value == "patch" and artifact.path:
            return artifact.path
    raise ApprovalRuntimeError(f"execution result has no patch artifact: {result.id}")


def _git_apply(target: Path, patch_path: str, *, git_bin: str = "git") -> None:
    """git apply 写入目标项目 (非 git 仓库 → 响亮错误, 不静默降级)。

    ★ 2026-09-15 自 kernel/approval.py 搬入 —— 这是**执行域职责**
      （治理域只管"标记已应用", 真应用在 exec 域）。
    """
    try:
        check = subprocess.run(
            [git_bin, "-C", str(target), "rev-parse", "--git-dir"],
            capture_output=True, text=True, timeout=60,
        )
    except FileNotFoundError as exc:
        raise ApprovalRuntimeError(f"git command not found: {git_bin}") from exc
    if check.returncode != 0:
        raise ApprovalRuntimeError(
            f"target is not a git repository: {target} — 应用前须可审计")
    proc = subprocess.run(
        [git_bin, "-C", str(target), "apply", str(patch_path)],
        capture_output=True, text=True, timeout=60,
    )
    if proc.returncode != 0:
        raise ApprovalRuntimeError(
            f"git apply failed (rc {proc.returncode}): {proc.stderr.strip()[:300]}")


def _approval_gate(root: Path, logger: Any) -> _GovApprovalGate:
    """审批门（★ 2026-09-15 合并: 记录统一落 <root>/governance/）。

    原先用 exec 域的 ApprovalStore（落 exec/approvals.json）—— 那是第 4 套审批,
    与治理域各写各的。现统一到 governance; exec 域只保留"审批 ↔ 执行请求"的关联
    （request → project_dir / evidence_bundle_id）。
    """
    return _GovApprovalGate(ApprovalStore(root / "governance"), logger=logger)


def _decide(root: Path, args: Any, decision: str) -> dict:
    """approve|deny 共用: 动词 → 语义终态 (approved|rejected), 服务层零动词。"""
    with _logger_scope(root) as logger:
        try:
            record = _approval_gate(root, logger).decide(
                args.id,
                "approved" if decision == "approve" else "rejected",
                decided_by=getattr(args, "by", "") or "",
                comment=getattr(args, "comment", "") or "",
            )
        except ApprovalRuntimeError as exc:
            code = 7 if "not found" in str(exc) else 1
            return _error(str(exc), exit_code=code)
        event_type = EventType.ORG_EXECUTION_APPROVED
        event_seq = exec_events.last_seq(logger, event_type)
    return {
        "ok": True,
        "command": f"approval {decision}",
        "approval": _rec_as_dict(record),
        "event_seq": event_seq,
        "exit_code": 0,
    }


def cmd_exec_approval_approve(root: Path, args: Any) -> dict:
    """exec approval approve — 审批通过 (org.execution.approved)。"""
    return _decide(root, args, "approve")


def cmd_exec_approval_deny(root: Path, args: Any) -> dict:
    """exec approval deny — 审批拒绝 (comment 反馈; 不发 approved 事件)。"""
    return _decide(root, args, "deny")


def cmd_exec_approval_apply(root: Path, args: Any) -> dict:
    """exec approval apply — 应用已批准 patch (未批 → 硬拒绝; org.execution.applied)。

    ★ 2026-09-15 合并后的职责划分:
       治理域（governance）: 审批记录 + 校验"已批/未应用" + 标记 applied
       执行域（本函数）:     取执行结果的 patch artifact → **真 git apply** → 发 exec 事件
    """
    with _logger_scope(root) as logger:
        store = _exec_store(root)
        gate = _approval_gate(root, logger)
        approval = gate.store.get(args.id)          # ← 审批记录已在 governance/
        if approval is None:
            return _error(f"approval not found: {args.id}", exit_code=7)
        target = getattr(args, "project", None)
        if not target:
            request = store.get_request(approval.request_id)
            if request is not None:
                target = request.input.get("project_dir", "")
        if not target:
            return _error("target project dir unknown: pass --project", exit_code=1)
        # 执行域: 取 patch artifact → 真 apply
        result = store.get_result_by_request(approval.request_id)
        if result is None:
            return _error(f"execution result not found for request {approval.request_id}", exit_code=1)
        try:
            patch_path = _patch_artifact_path(result)
            if not Path(target).is_dir():
                return _error(f"target project dir not found: {target}", exit_code=1)
            _git_apply(Path(target), patch_path)
            _applied = gate.apply(args.id, target=target)    # 治理域: 标记 applied
            # ★ 2026-11-21: apply() 只返回 {ok, approval_id, applied_at}（无 id）
            #   ⇒ 展示层 `ap['id']` 会 KeyError。回读完整记录，拿不到就用返回值。
            try:
                record = gate.store.get(args.id) or _applied
            except Exception:  # noqa: BLE001 — 回读失败不影响"已应用"这一事实
                record = _applied
        except ApprovalRuntimeError as exc:
            code = 7 if "not found" in str(exc) else 1
            return _error(str(exc), exit_code=code)
        patch_text = Path(patch_path).read_text(encoding="utf-8")
        event_seq = exec_events.last_seq(logger, EventType.ORG_EXECUTION_APPLIED)
    return {
        "ok": True,
        "command": "approval apply",
        # ★ 2026-11-21 修: `record` 来自 governance ApprovalGate，可能是 **dict**
        #   （实测 `error: AttributeError: 'dict' object has no attribute 'to_dict'`
        #    ⇒ apply 明明成功落盘、命令却报错 ⇒ 用户以为失败）。两种形态都接受。
        "approval": _rec_as_dict(record),
        "patch_lines": len(patch_text.splitlines()),
        "event_seq": event_seq,
        "exit_code": 0,
    }


def _rec_as_dict(record: Any) -> dict:
    """审批记录 → dict（★ 2026-11-21: governance ApprovalGate 可能返回 **dict** 而非对象
    —— 实测 approve/apply 成功落库却因 `record.to_dict()` 抛 AttributeError 报错，
    用户以为失败。两种形态都接受，拿不到就返回 {}（不因展示失败谎报错误）。"""
    if isinstance(record, dict):
        return record
    if hasattr(record, "to_dict"):
        try:
            return dict(record.to_dict())
        except Exception:  # noqa: BLE001
            return {}
    return {}


def _approval_dict_with_bundle(store: ExecStore, record: Any) -> dict:
    """审批记录 → dict + bundle_id (T4 交叉引用: 请求 input.evidence_bundle_id)。

    无关联证据包 → bundle_id "" (兼容非 backlog 审批/旧数据, 不伪造)。
    """
    data = _rec_as_dict(record)
    try:
        req = store.get_request(str(record.request_id or ""))
        data["bundle_id"] = str((req.input or {}).get("evidence_bundle_id") or "") if req is not None else ""
    except Exception:  # noqa: BLE001 — 交叉引用失败安全
        data["bundle_id"] = ""
    return data


def cmd_exec_approval_list(root: Path, args: Any) -> dict:
    """exec approval list — 审批记录清单 (发 org.execution.viewed 审计)。

    T4: 每行附 bundle_id (证据包交叉引用; 无 → "")。
    """
    with _logger_scope(root) as logger:
        store = _exec_store(root)
        records = _approval_gate(root, logger).list(
            status=getattr(args, "status", None) or None
        )
        exec_events.record_execution_viewed(logger, count=len(records))
        event_seq = exec_events.last_seq(logger, EventType.ORG_EXECUTION_VIEWED)
    return {
        "ok": True,
        "command": "approval list",
        "count": len(records),
        "approvals": [_approval_dict_with_bundle(store, r) for r in records],
        "event_seq": event_seq,
        "exit_code": 0,
    }


# ------------------------------------------------------------------ 独立 CLI

def _json_opt(parser: argparse.ArgumentParser) -> None:
    """每个子命令也接受 --json (全局选项须在子命令前, 此处双保险)。

    default 必须为 SUPPRESS: Python 3.12 的 _SubParsersAction.__call__ 会把子
    解析器结果解析进全新 namespace 再整体拷贝回原 namespace — 子解析器任何非
    SUPPRESS 默认值都会无条件覆盖已解析的全局 --json 值 (同主 CLI json_opt)。
    """
    parser.add_argument(
        "--json", action="store_true", default=argparse.SUPPRESS, help="JSON 输出"
    )


def build_parser() -> argparse.ArgumentParser:
    """factory-exec 独立 CLI parser (与主 CLI exec 命令组同构)。"""
    parser = argparse.ArgumentParser(prog="factory-exec", description="AI Software Factory — 执行闭环 CLI")
    parser.add_argument("--root", default=None, help="工厂数据根 (默认 ~/.factory)")
    sub = parser.add_subparsers(dest="command", required=True)
    _json_opt(parser)

    p_run = sub.add_parser("run", help="执行请求 → Runtime (沙箱 + patch + 产物)")
    _json_opt(p_run)
    p_run.add_argument("--project", required=True, help="项目目录 (沙箱副本源)")
    p_run.add_argument("--task", required=True, help="任务 ID (Task 锚点)")
    p_run.add_argument("--objective", default=None, help="目标描述 (默认派生自 task)")
    p_run.add_argument("--requirement", default="", help="验收标准/约束")
    p_run.add_argument("--employee", default=None, help="员工 ID (org store 解析)")
    p_run.add_argument("--agent", default=None, help="Agent 实例 ID (默认 developer-1)")
    p_run.add_argument("--provider", default=None, help="Provider id（缺省由统一路由决定）")
    p_run.add_argument("--test-cmd", default=None, help="沙箱内测试命令 (验证)")

    p_status = sub.add_parser("status", help="执行结果清单/详情")
    _json_opt(p_status)
    p_status.add_argument("--id", default=None, help="结果 ID (缺省列出全部)")

    p_providers = sub.add_parser("providers", help="Provider 配置预检 (key 缺失 → 明确提示)")
    _json_opt(p_providers)
    p_providers.add_argument("--provider", default=None, help="Provider id (缺省全部)")

    p_ap = sub.add_parser("approval", help="审批门禁 (应用 patch 前必批)")
    _json_opt(p_ap)
    asub = p_ap.add_subparsers(dest="approval_command", required=True)
    p_approve = asub.add_parser("approve", help="审批通过 (org.execution.approved)")
    _json_opt(p_approve)
    p_approve.add_argument("--id", required=True, help="审批记录 ID")
    p_approve.add_argument("--by", required=True, help="审批人 (Human 身份)")
    p_approve.add_argument("--comment", default="")
    p_deny = asub.add_parser("deny", help="审批拒绝 (comment 反馈)")
    _json_opt(p_deny)
    p_deny.add_argument("--id", required=True)
    p_deny.add_argument("--by", required=True)
    p_deny.add_argument("--comment", default="")
    p_apply = asub.add_parser("apply", help="应用已批准 patch (未批 → 硬拒绝)")
    _json_opt(p_apply)
    p_apply.add_argument("--id", required=True)
    p_apply.add_argument("--project", default=None, help="目标项目 (缺省取请求 project_dir)")
    p_list = asub.add_parser("list", help="审批记录清单")
    _json_opt(p_list)
    p_list.add_argument("--status", default=None, help="过滤: pending|approved|rejected")
    return parser


def _dispatch(root: Path, args: Any) -> dict:
    if args.command == "run":
        return cmd_exec_run(root, args)
    if args.command == "status":
        return cmd_exec_status(root, args)
    if args.command == "providers":
        return cmd_exec_providers(root, args)
    if args.command == "approval":
        if args.approval_command == "approve":
            return cmd_exec_approval_approve(root, args)
        if args.approval_command == "deny":
            return cmd_exec_approval_deny(root, args)
        if args.approval_command == "apply":
            return cmd_exec_approval_apply(root, args)
        if args.approval_command == "list":
            return cmd_exec_approval_list(root, args)
        return _error(f"unknown approval command: {args.approval_command}", exit_code=2)
    return _error(f"unknown exec command: {args.command}", exit_code=2)


def _print_result(args: Any, r: dict) -> None:
    """非 JSON 文本输出 (与主 CLI _print_exec 同构; 错误 dict → stderr)。"""
    if not r.get("ok"):
        print(f"error: {r.get('error')}", file=sys.stderr)
        return
    if r.get("command") == "run":
        print("✔ 执行完成" if r["status"] == "success" else "✘ 执行失败")
        print(f"  request_id  {r['request_id']}")
        print(f"  result_id   {r['result_id']}")
        print(f"  status      {r['status']}")
        if r.get("error"):
            print(f"  error       {r['error']}")
        for a in r.get("artifacts", []):
            print(f"  artifact    {a['type']:<12} {a['path']}")
        if r.get("usage"):
            print(f"  usage       {r['usage']}")
        if r.get("event_seq") is not None:
            print(f"  event_seq   {r['event_seq']}")
    elif r.get("command") == "status":
        print(f"执行结果 {r['count']} 条 (审批 {r.get('approval_count', 0)} 条)")
        for res in r.get("results", []):
            print(f"  {res['id']}  {res['status']:<8} {res['request_id']}")
        if r.get("event_seq") is not None:
            print(f"  event_seq   {r['event_seq']}")
    elif r.get("command") == "providers":
        print("Provider 配置预检:")
        for p in r.get("providers", []):
            mark = "✓" if p["configured"] else "✗"
            print(f"  [{mark}] {p['provider_id']:<10} key={p['key_var']}")
        for pid in r.get("blocked", []):
            print(f"      → {pid} 未配置: key 缺失 → 真实调用 BLOCKED (设置指引见 JSON 输出)")
        print(f"  → {r.get('message', '')}")
        if r.get("event_seq") is not None:
            print(f"  event_seq   {r['event_seq']}")
    elif r.get("command") in ("approval approve", "approval deny"):
        ap = r["approval"]
        print(f"审批 {ap['decision']}: {ap['id']}")
        print(f"  request_id  {ap['request_id']}")
        print(f"  decided_by  {ap['decided_by']}")
        if ap.get("comment"):
            print(f"  comment     {ap['comment']}")
        if r.get("event_seq") is not None:
            print(f"  event_seq   {r['event_seq']}")
    elif r.get("command") == "approval apply":
        ap = r["approval"]
        print(f"✔ patch 已应用: {ap['id']} (diff {r['patch_lines']} 行)")
        if r.get("event_seq") is not None:
            print(f"  event_seq   {r['event_seq']}")
    elif r.get("command") == "approval list":
        print(f"审批记录 {r['count']} 条")
        for ap in r.get("approvals", []):
            print(f"  {ap['id']}  {ap['decision']:<10} {ap['request_id']}  by {ap['decided_by']}")
        if r.get("event_seq") is not None:
            print(f"  event_seq   {r['event_seq']}")


def main(argv: list[str] | None = None) -> int:
    """factory-exec CLI 入口 (console script `factory-exec` 以返回值作退出码)。"""
    parser = build_parser()
    args = parser.parse_args(argv)
    root = Path(args.root) if args.root else DEFAULT_ROOT
    root.mkdir(parents=True, exist_ok=True)
    result = _dispatch(root, args)
    exit_code = int(result.get("exit_code", 0))
    if getattr(args, "json", False) and result.get("ok"):
        import json as _json

        print(_json.dumps(result, ensure_ascii=False, indent=2))
    elif exit_code != 2:
        _print_result(args, result)
    return exit_code


if __name__ == "__main__":
    sys.exit(main())
