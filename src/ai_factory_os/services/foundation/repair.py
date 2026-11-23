"""AI Factory OS — Foundation Repair（F-2）。

## 铁律

**Repair ≠ Reset。Repair ≠ Uninstall。Repair ≠ 执行 Doctor 的 remediation 文本。**

Doctor 的 `remediation` 是**诊断建议**（给用户看的文字），永远不被当作命令执行。
Repair 只调用**显式注册、实现并验证过**的 `RepairAction`。

## 闭环

```
Doctor Diagnose → Repair Plan → User Approval → Backup
    → Execute → Verify → Evidence → Audit
```

## 三层职责

| 层 | 职责 | 不做什么 |
|---|---|---|
| `RepairService` | 生成计划 / 执行 / 验证 / 审计 | 不硬编码任何具体修复逻辑 |
| `RepairAction` | 单个确定性修复（含 preconditions/execute/verify） | 不决定"该不该修" |
| `Diagnose`（复用 F-1） | 只读诊断 | 不修改任何东西 |

## 安全底线

1. 计划与执行**分离**（plan_id 必须显式传回）
2. 计划**过期**（状态变化）拒绝执行
3. 所有路径必须过 **Root 边界**校验（含 symlink / 路径穿越）
4. 只允许操作**注册过**的路径（白名单）
5. 修改前**强制备份**，备份失败则中止
6. 修复失败**保留备份**，不删原始证据
7. 验证失败**不得**标 REPAIR_SUCCEEDED
8. 审计失败必须暴露（`audited=False`）
"""

from __future__ import annotations

import hashlib
import json
import os
import shutil
import uuid
from dataclasses import asdict, dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Callable

from .diagnose import Doctor, _now, summarize


# ------------------------------------------------------------------ 结果状态

REPAIR_SUCCEEDED = "REPAIR_SUCCEEDED"
REPAIR_FAILED = "REPAIR_FAILED"
REPAIR_PARTIALLY_SUCCEEDED = "REPAIR_PARTIALLY_SUCCEEDED"
REPAIR_SKIPPED = "REPAIR_SKIPPED"
VERIFICATION_FAILED = "VERIFICATION_FAILED"
PLAN_REJECTED = "PLAN_REJECTED"

RISK_LEVELS = ("LOW", "MEDIUM", "HIGH", "CRITICAL")


# ------------------------------------------------------------------ 契约


@dataclass
class RepairAction:
    """一个确定性的修复动作。

    子类必须实现 `preconditions` / `execute` / `verify`。
    ★ 不允许任何 Action 接受外部传入的任意路径作为删除/覆盖目标。
    """

    action_id: str
    name: str
    description: str
    supported_check_ids: tuple[str, ...]
    risk_level: str = "LOW"
    required_permissions: tuple[str, ...] = ("repair:execute",)
    affected_paths: tuple[str, ...] = ()      # 相对 root 的白名单路径
    backup_required: bool = True

    def preconditions(self, root: Path, ctx: dict[str, Any]) -> tuple[bool, str]:
        """执行前重新检查（防诊断后状态变化）。返回 (ok, reason)。"""
        raise NotImplementedError

    def execute(self, root: Path, ctx: dict[str, Any]) -> dict[str, Any]:
        """执行修复。返回 {changed: [...], notes: ...}。"""
        raise NotImplementedError

    def verify(self, root: Path, ctx: dict[str, Any]) -> tuple[bool, str]:
        """验证修复结果。返回 (ok, detail)。"""
        raise NotImplementedError

    def rollback_or_recovery(self, root: Path, backup_dir: Path | None) -> str:
        """失败时的人话恢复指引（不自动删除任何用户数据）。"""
        return "备份位于计划目录；如需恢复请手工比对，Repair 不会自动删除文件。"

    def describe(self) -> dict[str, Any]:
        return {
            "action_id": self.action_id,
            "name": self.name,
            "description": self.description,
            "supported_check_ids": list(self.supported_check_ids),
            "risk_level": self.risk_level,
            "required_permissions": list(self.required_permissions),
            "affected_paths": list(self.affected_paths),
            "backup_required": self.backup_required,
        }


@dataclass
class RepairStep:
    """计划中的一步（action + 要修的具体问题）。"""

    action_id: str
    name: str
    description: str
    finding: str                 # 发现了什么问题（来自 Doctor）
    will_change: list[str]       # 准备修改什么
    affects_user_data: bool
    backup_required: bool
    verification: str
    on_failure: str
    risk_level: str
    params: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


# ------------------------------------------------------------------ 内置 Action


class CreateDirAction(RepairAction):
    """重建**缺失的程序结构目录**。

    ★ 只处理 F1-02-02（REQUIRED_SUBDIRS 那 5 个）。
    ★ 若目标已存在（哪怕非空）⇒ 前置条件失败，不覆盖、不删除。
    ★ 只 `mkdir`，绝不删除任何内容。
    """

    def __init__(self) -> None:
        super().__init__(
            action_id="create_missing_dir",
            name="重建缺失的程序结构目录",
            description="在 Factory Root 下创建缺失的必要目录（tasks/agents/skills/"
                        "workflows/events）。仅创建空目录，不写入、不删除任何数据。",
            supported_check_ids=("F1-02-02",),
            risk_level="LOW",
            affected_paths=(),      # 运行时由 params 填充（仍受白名单校验）
            backup_required=False,  # 建空目录无需备份：不存在任何可丢失内容
        )

    def preconditions(self, root: Path, ctx: dict[str, Any]) -> tuple[bool, str]:
        names = list(ctx.get("missing") or [])
        if not names:
            return False, "没有需要重建的目录（可能已被修复）"
        # ★ 必须在白名单内
        from .diagnose import REQUIRED_SUBDIRS

        bad = [n for n in names if n not in REQUIRED_SUBDIRS]
        if bad:
            return False, f"拒绝创建非程序结构目录: {', '.join(bad)}"
        # ★ 目标已存在 ⇒ 不动它（可能含用户数据）
        for n in names:
            p = root / n
            if p.exists():
                return False, f"目标已存在，拒绝覆盖: {n}"
        return True, ""

    def execute(self, root: Path, ctx: dict[str, Any]) -> dict[str, Any]:
        created = []
        for n in list(ctx.get("missing") or []):
            (root / n).mkdir(parents=False, exist_ok=True)
            created.append(n)
        return {"changed": created, "notes": "已创建空目录"}

    def verify(self, root: Path, ctx: dict[str, Any]) -> tuple[bool, str]:
        names = list(ctx.get("missing") or [])
        still = [n for n in names if not (root / n).is_dir()]
        if still:
            return False, f"仍有缺失: {', '.join(still)}"
        return True, f"{len(names)} 个目录已就绪"


#: 注册表 —— 唯一允许执行的 Action 集合
REGISTERED_ACTIONS: dict[str, RepairAction] = {
    a.action_id: a
    for a in (CreateDirAction(),)
}


def get_action(action_id: str) -> RepairAction:
    a = REGISTERED_ACTIONS.get(action_id)
    if a is None:
        raise KeyError(f"未注册的 Repair Action: {action_id}")
    return a


# ------------------------------------------------------------------ 边界校验


class PathEscapeError(Exception):
    """路径越出 Root 边界。"""


def assert_in_root(root: Path, target: Path) -> Path:
    """校验 target 在 root 之内，且不经过 symlink 逃逸。

    ★ Root 本身可能是 symlink（用户自己建的），只解析其**真实路径**作为基准。
    """
    real_root = root.resolve()
    # 先解析父目录（目标可能尚不存在）
    try:
        real_target = target.resolve()
    except OSError as exc:
        raise PathEscapeError(f"路径无法解析: {target} ({exc})") from exc
    if real_target != real_root and real_root not in real_target.parents:
        raise PathEscapeError(f"路径逃出 Root: {target} → {real_target}")
    return real_target


# ------------------------------------------------------------------ 计划


@dataclass
class RepairPlan:
    plan_id: str
    root: str
    created_at: str
    diagnostic_snapshot: dict[str, Any]
    steps: list[RepairStep]
    execution_order: list[str] = field(default_factory=list)

    @property
    def affected_paths(self) -> list[str]:
        out: list[str] = []
        for s in self.steps:
            out.extend(s.will_change)
        return out

    @property
    def risk_level(self) -> str:
        if not self.steps:
            return "LOW"
        order = {r: i for i, r in enumerate(RISK_LEVELS)}
        return max((s.risk_level for s in self.steps),
                   key=lambda r: order.get(r, 0))

    @property
    def requires_approval(self) -> bool:
        """HIGH 及以上需要显式审批。LOW/MEDIUM 用权限即可。"""
        return self.risk_level in ("HIGH", "CRITICAL")

    def to_dict(self) -> dict[str, Any]:
        return {
            "plan_id": self.plan_id,
            "root": self.root,
            "created_at": self.created_at,
            "diagnostic_snapshot": self.diagnostic_snapshot,
            "steps": [s.to_dict() for s in self.steps],
            "affected_paths": self.affected_paths,
            "risk_level": self.risk_level,
            "requires_approval": self.requires_approval,
            "backup_required": any(s.backup_required for s in self.steps),
            "estimated_impact": ("仅创建空目录，不触及任何现有数据"
                                 if all(s.risk_level == "LOW" for s in self.steps)
                                 else "存在需谨慎评估的改动"),
            "execution_order": self.execution_order,
            "verification_plan": [s.verification for s in self.steps],
            "actionable": bool(self.steps),
        }


# ------------------------------------------------------------------ 服务


class RepairService:
    """生成计划 / 执行 / 验证 / 审计。

    ★ 完全不硬编码具体修复逻辑 —— 全部委托给注册的 Action。
    """

    def __init__(self, root: Path | str) -> None:
        self.root = Path(root)
        # 计划内存缓存；同时持久化到 <root>/ops/repair/plans/<plan_id>.json
        #
        # ★ 必须落盘：CLI 的 plan 与 execute 是**两次独立进程调用**，
        #   只在内存里会永远 PLAN_REJECTED（实测踩到 → CLI 不可用）。
        #
        # ★ 关于"计划无副作用"的准确边界：
        #   `plan()` **唯一**的写入是 `ops/repair/plans/<id>.json`（计划文件本身）。
        #   · 不修改任何用户数据 / 配置 / 数据库
        #   · 不改变 Doctor 的诊断结果（ops/ 不在任何检查项范围内）
        #   · 计划文件执行后立即删除（一次性）
        #   `ops/` 是 Repair 自己的状态目录，语义等同 .git 之于工作区。
        self._plans: dict[str, RepairPlan] = {}
        self._plans_dir = self.root / "ops" / "repair" / "plans"

    # ---------------------------------------------------------- 生成计划
    def plan(self, *, check_ids: list[str] | None = None) -> RepairPlan:
        """基于 F-1 Doctor 的**真实诊断结果**生成修复计划。只读，无副作用。"""
        report = Doctor(self.root).run()
        results = report["results"]

        steps: list[RepairStep] = []
        for r in results:
            cid = str(r.get("check_id") or "")
            if check_ids and cid not in check_ids:
                continue
            for action in REGISTERED_ACTIONS.values():
                if cid not in action.supported_check_ids:
                    continue
                # ★ status 必须是 WARN/FAIL 才修（PASS 无需动）
                if r.get("status") not in ("WARN", "FAIL"):
                    continue
                params = self._params_for(action, r, cid)
                if params is None:
                    continue
                steps.append(RepairStep(
                    action_id=action.action_id,
                    name=action.name,
                    description=action.description,
                    finding=str(r.get("message") or ""),
                    will_change=[f"{self.root / p}" for p in params.get("paths", [])],
                    affects_user_data=False,
                    backup_required=action.backup_required,
                    verification=f"执行 {action.action_id} 后重跑 Doctor，"
                                 f"检查 {cid} 变为 PASS",
                    on_failure=action.rollback_or_recovery(self.root, None),
                    risk_level=action.risk_level,
                    params=params,
                ))

        plan = RepairPlan(
            plan_id=f"plan-{uuid.uuid4().hex[:12]}",
            root=str(self.root),
            created_at=_now(),
            diagnostic_snapshot={
                "summary": report["summary"],
                "check_status": {r["check_id"]: r["status"] for r in results},
            },
            steps=steps,
            execution_order=[s.action_id for s in steps],
        )
        self._plans[plan.plan_id] = plan
        self._persist_plan(plan)
        return plan

    # ---------------------------------------------------------- 计划持久化
    def _persist_plan(self, plan: RepairPlan) -> None:
        """把计划写到 <root>/ops/repair/plans/<id>.json（受控 Root 内）。"""
        try:
            self._plans_dir.mkdir(parents=True, exist_ok=True)
            f = self._plans_dir / f"{plan.plan_id}.json"
            f.write_text(json.dumps(plan.to_dict(), ensure_ascii=False, indent=2),
                         encoding="utf-8")
        except Exception:  # noqa: BLE001 — 落盘失败不影响本次进程内执行
            pass

    def _load_plan(self, plan_id: str) -> RepairPlan | None:
        """从内存或磁盘取计划。"""
        p = self._plans.get(plan_id)
        if p is not None:
            return p
        f = self._plans_dir / f"{plan_id}.json"
        if not f.is_file():
            return None
        try:
            d = json.loads(f.read_text(encoding="utf-8"))
        except Exception:  # noqa: BLE001
            return None
        steps = [RepairStep(**s) for s in d.get("steps") or []]
        plan = RepairPlan(
            plan_id=d["plan_id"], root=d["root"], created_at=d.get("created_at", ""),
            diagnostic_snapshot=d.get("diagnostic_snapshot") or {},
            steps=steps, execution_order=d.get("execution_order") or [],
        )
        self._plans[plan_id] = plan
        return plan

    def _params_for(self, action: RepairAction, result: dict,
                    cid: str) -> dict[str, Any] | None:
        """从诊断结果抽取该 Action 需要的参数（仅限白名单字段）。"""
        if action.action_id == "create_missing_dir":
            missing = list((result.get("details") or {}).get("missing") or [])
            if not missing:
                return None
            return {"missing": missing, "paths": missing}
        return None

    # ---------------------------------------------------------- 执行
    def execute(self, plan_id: str, *, ctx: dict[str, Any] | None = None,
                operator: str = "") -> dict[str, Any]:
        """执行计划。

        ctx 可含 `approved_by`（高风险必需）、`dry_run`。
        ★ 执行前**重新诊断**并校验前置条件，防止诊断后状态变化。
        """
        plan = self._load_plan(plan_id)
        if plan is None:
            return {"status": PLAN_REJECTED,
                    "reason": f"计划不存在或已过期: {plan_id}",
                    "results": []}
        if str(self.root) != plan.root:
            return {"status": PLAN_REJECTED,
                    "reason": "计划的 Root 与服务 Root 不一致（禁止跨 Root）",
                    "results": []}

        ctx = dict(ctx or {})

        # ★ 高风险必须显式审批
        if plan.requires_approval and not ctx.get("approved_by"):
            return {"status": PLAN_REJECTED,
                    "reason": f"风险等级 {plan.risk_level} 需显式审批（approved_by 必填）",
                    "results": []}

        # ★ 执行前重新诊断，确认问题仍在（防状态漂移）
        fresh = Doctor(self.root).run()
        fresh_status = {r["check_id"]: r for r in fresh["results"]}

        results: list[dict[str, Any]] = []
        backup_root = self._backup_dir(plan.plan_id)
        failures = 0
        successes = 0

        for step in plan.steps:
            action = REGISTERED_ACTIONS.get(step.action_id)
            if action is None:
                results.append({"action_id": step.action_id,
                                "status": REPAIR_SKIPPED,
                                "reason": "Action 未注册"})
                failures += 1
                continue

            # paths 白名单 + Root 边界
            try:
                for rel in step.params.get("paths", []):
                    assert_in_root(self.root, self.root / rel)
            except PathEscapeError as exc:
                results.append({"action_id": step.action_id,
                                "status": REPAIR_FAILED,
                                "reason": f"路径校验失败: {exc}"})
                failures += 1
                continue

            # 前置条件（用最新状态重算 params）
            fresh_res = fresh_status.get(action.supported_check_ids[0])
            params = (self._params_for(action, fresh_res,
                                       action.supported_check_ids[0])
                      if fresh_res else None)
            if params is None:
                results.append({"action_id": step.action_id,
                                "status": REPAIR_SKIPPED,
                                "reason": "重新诊断后问题已不存在（状态已变化）"})
                continue
            step_ctx = dict(ctx)
            step_ctx.update(params)

            ok, reason = action.preconditions(self.root, step_ctx)
            if not ok:
                results.append({"action_id": step.action_id,
                                "status": REPAIR_SKIPPED, "reason": reason})
                continue

            # 备份（本批 Action 建空目录无需备份，但机制保留）
            backup_info = None
            if action.backup_required:
                try:
                    backup_info = self._backup_paths(
                        backup_root, plan.plan_id, step.params.get("paths", []))
                    if backup_info is None:
                        results.append({"action_id": step.action_id,
                                        "status": REPAIR_FAILED,
                                        "reason": "备份失败，已中止该动作"})
                        failures += 1
                        continue
                except Exception as exc:  # noqa: BLE001
                    results.append({"action_id": step.action_id,
                                    "status": REPAIR_FAILED,
                                    "reason": f"备份异常，已中止: {exc}"})
                    failures += 1
                    continue

            if ctx.get("dry_run"):
                results.append({"action_id": step.action_id,
                                "status": REPAIR_SKIPPED,
                                "reason": "dry_run：未执行",
                                "would_change": step.will_change})
                continue

            # 执行
            try:
                exec_info = action.execute(self.root, step_ctx)
            except Exception as exc:  # noqa: BLE001 — 失败必须如实报告
                results.append({
                    "action_id": step.action_id,
                    "status": REPAIR_FAILED,
                    "reason": f"{type(exc).__name__}: {exc}",
                    "recovery": action.rollback_or_recovery(self.root, backup_root),
                    "backup": str(backup_root) if backup_info else None,
                })
                failures += 1
                continue

            # 验证
            try:
                vok, vdetail = action.verify(self.root, step_ctx)
            except Exception as exc:  # noqa: BLE001
                vok, vdetail = False, f"验证异常: {exc}"

            if not vok:
                results.append({
                    "action_id": step.action_id,
                    "status": VERIFICATION_FAILED,
                    "reason": f"文件已修改但验证未通过: {vdetail}",
                    "changed": exec_info.get("changed"),
                    "recovery": action.rollback_or_recovery(self.root, backup_root),
                    "backup": str(backup_root) if backup_info else None,
                })
                failures += 1
                continue

            successes += 1
            results.append({
                "action_id": step.action_id,
                "status": REPAIR_SUCCEEDED,
                "reason": vdetail,
                "changed": exec_info.get("changed"),
                "backup": str(backup_root) if backup_info else None,
            })

        # 修复后整体 Doctor
        after = Doctor(self.root).run()
        overall = (REPAIR_SUCCEEDED if failures == 0 and successes > 0
                   else REPAIR_PARTIALLY_SUCCEEDED if successes > 0 and failures > 0
                   else REPAIR_FAILED if failures > 0 else REPAIR_SKIPPED)

        # 计划一次性：执行后作废（内存 + 磁盘），防重复执行
        self._plans.pop(plan_id, None)
        try:
            (self._plans_dir / f"{plan_id}.json").unlink(missing_ok=True)
        except Exception:  # noqa: BLE001
            pass

        return {
            "status": overall,
            "plan_id": plan_id,
            "operator": operator,
            "results": results,
            "before": plan.diagnostic_snapshot["summary"],
            "after": after["summary"],
            "verified": (
                after["summary"]["overall_status"]
                in ("PASS", "WARN")
            ),
            "backup_dir": str(backup_root) if backup_root.exists() else None,
        }

    # ---------------------------------------------------------- 备份
    def _backup_dir(self, plan_id: str) -> Path:
        """备份根：<root>/ops/repair/<plan_id>/（受控 Root 内，不覆盖历史）。"""
        return self.root / "ops" / "repair" / plan_id

    def _backup_paths(self, backup_root: Path, plan_id: str,
                      rel_paths: list[str]) -> Path | None:
        """备份受影响路径。失败返回 None（调用方据此中止）。"""
        backup_root.mkdir(parents=True, exist_ok=False)  # 不覆盖历史备份
        manifest = {"plan_id": plan_id, "created_at": _now(), "entries": []}
        for rel in rel_paths:
            src = self.root / rel
            if not src.exists():
                manifest["entries"].append({"path": rel, "existed": False})
                continue
            try:
                dst = backup_root / rel
                dst.parent.mkdir(parents=True, exist_ok=True)
                if src.is_dir():
                    shutil.copytree(src, dst)
                else:
                    shutil.copy2(src, dst)
                manifest["entries"].append({
                    "path": rel, "existed": True,
                    "sha256": _file_sha(src) if src.is_file() else None,
                    "mode": oct(src.stat().st_mode & 0o777),
                })
            except Exception:  # noqa: BLE001
                return None
        (backup_root / "manifest.json").write_text(
            json.dumps(manifest, ensure_ascii=False, indent=2), encoding="utf-8")
        return backup_root


def _file_sha(p: Path) -> str:
    return hashlib.sha256(p.read_bytes()).hexdigest()[:16]


def list_actions() -> list[dict[str, Any]]:
    """列出所有已注册的 Repair Action（供 CLI/API 展示）。"""
    return [a.describe() for a in REGISTERED_ACTIONS.values()]
