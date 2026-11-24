"""Factory API —— 视图接口（供 Web/HTML 调用）。

★ 原则（Founder 定的）:
  · **CLI 是地基; API 由 CLI 派生** —— 本服务不重写业务逻辑, 只把
    `services/work/*` 已经算好的**视图数据**序列化出去。
  · 一能力一处: 视图逻辑归服务层（`user_view` / `data_flow` / `keypath` / `priority`）,
    CLI 与 API 共用 —— 不各写一套。
  · ★ 唯一例外（也是同一条原则）: `POST …/priority` —— 人工改优先级要能从页面点
    （Founder: "支持人为干预"）; 它同样只是**薄代理**到服务层函数, 不新造规则、不落第二份数据。

接口:
  GET  /                        → HTML 页面（用户视图演示）
  GET  /api/health               → {"ok": true}
  GET  /api/trees                → 任务树列表
  GET  /api/trees/{plan_id}      → 任务树原始数据
  GET  /api/trees/{plan_id}/todo → ★ 投影 A: 层级待办清单（看进度）
  GET  /api/trees/{plan_id}/flow → ★ 投影 B: 功能链路图（看关系）
  GET  /api/trees/{plan_id}/dataflow → ★ 投影 C: 数据流程图（看数据: 实体 + 谁碰它 + 实体间关系）
  GET  /api/trees/{plan_id}/both → 三个投影一起（页面一次拉完）
  POST /api/trees/{plan_id}/priority → ★ 唯一写口: 人工改优先级（P0~P3 / "auto"=回到自动）

安全:
  · GET /api/health 是唯一匿名业务探活口（只返回 ok/service）。
  · 其他路由默认要求 Authorization: Bearer <token>；未知写入口默认要求 api:write。
  · 每个受保护请求写 <root>/audit/audit_events.json（GOVERNANCE_CHECK）。

运行:
  FACTORY_API_TOKEN=... FACTORY_API_PRINCIPAL_ID=local \
  .venv/bin/python -m apps.api.main --root <data-root> --port 8787
"""

from __future__ import annotations

import argparse
import logging
import os
import sys
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

try:  # POSIX single-process root lock.
    import fcntl
except ImportError:  # pragma: no cover - Windows uses msvcrt below.
    fcntl = None  # type: ignore[assignment]

try:  # Windows single-process root lock.
    import msvcrt
except ImportError:  # pragma: no cover - POSIX path above is authoritative.
    msvcrt = None  # type: ignore[assignment]

from fastapi import APIRouter, Depends, FastAPI, HTTPException, Request
from fastapi.responses import HTMLResponse, JSONResponse
from pydantic import BaseModel

from ai_factory_os.services.work import data_flow as DF
from ai_factory_os.services.work import decomposition as D
from ai_factory_os.services.work import user_view as UV
from apps.api.mcp_install import MCP_INSTALL_ROUTER
from apps.api.mcp_read import MCP_READ_ROUTER
from apps.api.mcp_write import MCP_WRITE_ROUTER
from apps.api.plugins import plugin_router
from apps.api.security import (
    ApiConfig,
    ApiConfigError,
    Principal,
    current_api_config,
    install_security,
    load_api_config,
    require_principal_for_route,
    unconfigured_api_config,
)

public_router = APIRouter()
protected_router = APIRouter(dependencies=[Depends(require_principal_for_route)])
LOGGER = logging.getLogger("factory.api.main")


class ApiInstanceLock:
    """Exclusive per-root API instance lock held for the app lifespan.

    The MCP Session Manager and AuditStore are single-process by design.  A
    file lock makes that deployment constraint executable: a second API process
    pointing at the same root fails startup instead of silently splitting MCP
    session ownership and audit writes.
    """

    def __init__(self, root: Path):
        self.root = Path(root)
        self.path = self.root / "api" / "server.lock"
        self._fd: int | None = None

    def acquire(self) -> "ApiInstanceLock":
        self.path.parent.mkdir(parents=True, exist_ok=True)
        flags = os.O_RDWR | os.O_CREAT | getattr(os, "O_NOFOLLOW", 0)
        try:
            fd = os.open(self.path, flags, 0o600)
        except OSError as exc:
            raise ApiConfigError("API single-process lock is not acquireable") from exc
        try:
            if fcntl is not None:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            elif msvcrt is not None:  # pragma: no cover - Windows only
                msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
            else:  # pragma: no cover - neither supported platform API exists
                raise ApiConfigError("API single-process locking is unavailable")
            os.ftruncate(fd, 0)
            os.write(fd, f"{os.getpid()}\n".encode("ascii"))
            os.fsync(fd)
        except OSError as exc:
            os.close(fd)
            raise ApiConfigError(
                "another Factory API process already owns this data root"
            ) from exc
        except Exception:
            os.close(fd)
            raise
        self._fd = fd
        return self

    def release(self) -> None:
        fd, self._fd = self._fd, None
        if fd is None:
            return
        try:
            if fcntl is not None:
                fcntl.flock(fd, fcntl.LOCK_UN)
            elif msvcrt is not None:  # pragma: no cover - Windows only
                os.lseek(fd, 0, os.SEEK_SET)
                msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)
        finally:
            os.close(fd)


@asynccontextmanager
async def _app_lifespan(application: FastAPI):
    """Enforce single-process root ownership and close MCP sessions on exit."""

    config: ApiConfig = application.state.api_config
    instance_lock: ApiInstanceLock | None = None
    if config.root is not None:
        instance_lock = ApiInstanceLock(config.root).acquire()
    application.state.instance_lock = instance_lock
    try:
        yield
    finally:
        if config.root is not None:
            try:
                from ai_factory_os.infrastructure.plugins.mcp_session_manager import (
                    get_manager,
                )

                result = get_manager(config.root).shutdown()
                application.state.last_mcp_shutdown = result
            except Exception:  # noqa: BLE001 — cleanup failure is logged, not hidden
                LOGGER.exception("MCP manager shutdown failed during API lifespan")
        if instance_lock is not None:
            instance_lock.release()
            application.state.instance_lock = None


def _root() -> Path:
    """Current app-instance data root; never a process-global mutable root."""

    root = current_api_config().root
    if root is None:
        raise HTTPException(status_code=503, detail="api_not_configured")
    return root


class VerificationCreatePayload(BaseModel):
    """Verification 写入请求体（★ 刻意**没有 status 字段** —— 结论由实际检查算出）。"""

    plan_id: str
    task_id: str
    execution_id: str
    # ★ 2026-11-21: checks 可省略（auto_checks=True 时由确定性策略选）
    #   原为必填 ⇒ API 无法用自动选集，与 CLI `--auto` 能力不对等 ✗
    checks: list[dict[str, Any]] = []
    artifact_ids: list[str] = []
    workdir: str | None = None
    verification_type: str = "artifact_acceptance"
    method: str = ""
    actor: str = "verification"
    note: str = ""
    attempt: int | None = None
    dry_run: bool = False
    auto_checks: bool = False
    http_url: str = ""
    kind: str = ""


@protected_router.get("/api/verifications/plan")
def plan_checks(plan_id: str, task_id: str, http_url: str = "", kind: str = "") -> JSONResponse:
    """★ 执行前查"这条叶会用哪些检查"（只读；与 CLI `verification plan` 同一个服务）。"""
    from ai_factory_os.services.validation.verification_service import (
        VerificationError,
        preview_checks,
    )

    try:
        return JSONResponse(preview_checks(_root(), plan_id=plan_id, task_id=task_id,
                                          http_url=http_url, kind=kind))
    except VerificationError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc


@protected_router.get("/api/verifications/policy")
def policy() -> JSONResponse:
    """策略全文（版本 + 规则表）—— 规则要能被人直接读。"""
    from ai_factory_os.services.validation.check_policy import policy_table

    return JSONResponse(policy_table())


@protected_router.get("/api/verifications")
def list_verifications(task_run: str = "", exs: str = "") -> JSONResponse:
    """Verification SSOT 列表（可按 task_run / exs 过滤）。"""
    from ai_factory_os.services.validation.verification_store import list_verifications as _ls

    recs = _ls(_root(), task_run_id=task_run, exs_id=exs)
    return JSONResponse({"count": len(recs), "items": recs})


@protected_router.get("/api/verifications/{verification_id}")
def get_verification(verification_id: str) -> JSONResponse:
    from ai_factory_os.services.validation.verification_store import (
        get_verification as _get,
    )

    rec = _get(_root(), verification_id)
    if rec is None:
        raise HTTPException(status_code=404, detail=f"verification not found: {verification_id}")
    return JSONResponse(rec)


@protected_router.post("/api/verifications")
def create_verification(payload: VerificationCreatePayload,
                        principal: Principal = Depends(require_principal_for_route)) -> JSONResponse:
    """★ 正式写入入口：跑真实检查并经唯一服务 + 唯一 Store 落盘。

    与 `factory verification create` 调**同一个** `verification_service.create_verification`
    —— 不重写规则、不落第二份数据（同 `POST …/priority` 的薄代理原则）。
    """
    from ai_factory_os.services.validation.verification_service import (
        VerificationError,
    )
    from ai_factory_os.services.validation.verification_service import (
        create_verification as _create,
    )

    try:
        res = _create(
            _root(),
            plan_id=payload.plan_id,
            task_id=payload.task_id,
            execution_id=payload.execution_id,
            artifact_ids=payload.artifact_ids,
            checks=payload.checks,
            workdir=payload.workdir,
            verification_type=payload.verification_type,
            method=payload.method,
            actor=principal.principal_id,
            note=payload.note,
            attempt=payload.attempt,
            dry_run=payload.dry_run,
            auto_checks=payload.auto_checks,
            http_url=payload.http_url,
            kind=payload.kind,
        )
    except VerificationError as exc:
        # 关联不存在/不匹配 ⇒ 422（请求实体可解析但语义不成立），与 CLI 的 exit 1 同义
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    return JSONResponse(res)


@protected_router.get("/api/evidence")
def list_evidence(verification: str = "") -> JSONResponse:
    """Evidence SSOT 列表（可按 verification_id 过滤）。"""
    from ai_factory_os.services.validation.evidence_store import list_evidence as _ls

    evs = _ls(_root(), verification_id=verification)
    return JSONResponse({"count": len(evs), "items": evs})




# ============================================================ LLM 管理 v1
#   与 CLI 调**同一个** `management` 服务（一能力一处，薄代理原则）
#   与 CLI 调**同一个** `management` 服务（一能力一处，薄代理原则）
@protected_router.get("/api/llm/providers")
def llm_provider_list() -> JSONResponse:
    from ai_factory_os.infrastructure.llm.providers import management as M

    return JSONResponse(M.provider_list(_root()))


@protected_router.get("/api/foundation/diagnose")
def foundation_diagnose(category: str | None = None, port: int = 8011) -> JSONResponse:
    """★ F-1: 只读系统诊断（Diagnose，不含 Repair）。

    复用现有的 protected_router（Bearer + Principal + Authorization + HTTP 审计），
    不新建认证/授权体系；Root 走 current_api_config().root，与 CLI 同一契约。

    ★ 只读保证：
      · 不写配置、不建目录、不初始化 db、不起进程
      · 返回的 DiagnosticResult 已脱敏（不含 key/token 明文）

    查询参数：
      category  — 只检查某类（F1-01 … F1-07），可重复用逗号分隔
      port      — 服务检查用端口（默认 8011）
    """
    from ai_factory_os.services.foundation.diagnose import Doctor

    cats = [c.strip() for c in category.split(",") if c.strip()] if category else None
    report = Doctor(_root()).run(categories=cats, port=int(port))
    return JSONResponse(report)


@protected_router.get("/api/foundation/repair/actions")
def foundation_repair_actions() -> JSONResponse:
    """★ F-2: 列出已注册的 Repair Action（唯一可执行集合）。"""
    from ai_factory_os.services.foundation.repair import list_actions

    return JSONResponse({"actions": list_actions()})


@protected_router.get("/api/foundation/repair/plan")
def foundation_repair_plan(check: str | None = None) -> JSONResponse:
    """★ F-2: 生成修复计划（只读，不修改任何文件）。

    权限：`repair:read`。注意 POST 同一路径也映射到 repair:read（只生成计划），
    真正的执行必须 POST /execute（`repair:execute`）。
    """
    from ai_factory_os.services.foundation.repair import RepairService

    ids = [c.strip() for c in check.split(",") if c.strip()] if check else None
    plan = RepairService(_root()).plan(check_ids=ids)
    return JSONResponse(plan.to_dict())


@protected_router.post("/api/foundation/repair/plan")
def foundation_repair_plan_post(body: dict | None = None) -> JSONResponse:
    """生成修复计划（POST 版本，便于传复杂过滤条件）。仍只读。"""
    from ai_factory_os.services.foundation.repair import RepairService

    b = body or {}
    plan = RepairService(_root()).plan(check_ids=b.get("check_ids") or None)
    return JSONResponse(plan.to_dict())


@protected_router.post("/api/foundation/repair/execute")
def foundation_repair_execute(body: dict | None = None) -> JSONResponse:
    """★ F-2: 执行修复计划。

    权限：`repair:execute`（**独立于 api:write / repair:read**）。

    ★ 计划必须先由 plan 接口生成，本接口**不会**自动生成再执行。
    ★ 高风险动作还必须带 approved_by。
    """
    from ai_factory_os.services.foundation.repair import RepairService

    b = body or {}
    plan_id = str(b.get("plan_id") or "")
    if not plan_id:
        return JSONResponse({"status": "PLAN_REJECTED",
                             "reason": "必须显式提供 plan_id（计划与执行分离）",
                             "results": []}, status_code=400)

    # 用请求上下文里的 principal 作为操作者（可追溯）
    operator = ""
    try:
        from apps.api.security import current_principal

        p = current_principal()
        operator = p.principal_id if p else ""
    except Exception:  # noqa: BLE001
        operator = ""

    res = RepairService(_root()).execute(
        plan_id,
        ctx={"dry_run": bool(b.get("dry_run", False)),
             "approved_by": str(b.get("approved_by") or "")},
        operator=operator,
    )
    code = 200 if res.get("status") in ("REPAIR_SUCCEEDED", "REPAIR_SKIPPED") else (
        409 if res.get("status") == "PLAN_REJECTED" else 500)
    return JSONResponse(res, status_code=code)

@protected_router.get("/api/foundation/uninstall/info")
def foundation_uninstall_info() -> JSONResponse:
    """★ F-3: 当前安装信息（只读）。"""
    from ai_factory_os.services.foundation.uninstall import UninstallService

    inst = UninstallService(_root()).installation()
    if inst is None:
        return JSONResponse({"error": "no_installation_record",
                             "reason": "未找到 pip 安装记录，拒绝猜测"},
                            status_code=404)
    return JSONResponse(inst.to_dict())


@protected_router.get("/api/foundation/uninstall/plan")
def foundation_uninstall_plan(python: str | None = None) -> JSONResponse:
    """★ F-3: 生成卸载计划（只读，不删任何文件）。

    `python` 缺省 = API 服务自身所在的解释器（即"卸载我自己"）。
    显式指定时用于**隔离测试/多安装场景**；生产调用不要传。
    """
    from ai_factory_os.services.foundation.uninstall import UninstallService

    return JSONResponse(UninstallService(_root(), python=python).plan().to_dict())


@protected_router.post("/api/foundation/uninstall/execute")
def foundation_uninstall_execute(body: dict | None = None) -> JSONResponse:
    """★ F-3: 执行卸载。

    权限：`uninstall:execute`（**独立于 api:write / repair:execute**）。
    必须显式 {plan_id, confirm: true}；不提供 force 绕过。
    """
    from ai_factory_os.services.foundation.uninstall import UninstallService

    b = body or {}
    plan_id = str(b.get("plan_id") or "")
    if not plan_id:
        return JSONResponse({"status": "PLAN_REJECTED",
                             "reason": "必须显式提供 plan_id（计划与执行分离）",
                             "deleted": [], "remaining": [], "failures": []},
                            status_code=400)
    if not b.get("confirm"):
        return JSONResponse({"status": "PLAN_REJECTED",
                             "reason": "必须显式 confirm=true（无 force 绕过）",
                             "deleted": [], "remaining": [], "failures": []},
                            status_code=400)
    operator = ""
    try:
        from apps.api.security import current_principal

        p = current_principal()
        operator = p.principal_id if p else ""
    except Exception:  # noqa: BLE001
        operator = ""
    res = UninstallService(_root(), python=b.get("python")).execute(
        plan_id, confirm=True, dry_run=bool(b.get("dry_run", False)),
        operator=operator)
    code = 200 if res.get("status") in ("UNINSTALL_SUCCEEDED", "UNINSTALL_SKIPPED") else (
        409 if res.get("status") == "PLAN_REJECTED" else 500)
    return JSONResponse(res, status_code=code)

@protected_router.get("/api/foundation/service/status")
def foundation_service_status() -> JSONResponse:
    """★ F-4: 服务状态（只读，不改任何东西）。"""
    from ai_factory_os.services.foundation.lifecycle import LifecycleService

    return JSONResponse(LifecycleService(_root()).status())


@protected_router.post("/api/foundation/service/start")
def foundation_service_start(request: Request, body: dict | None = None) -> JSONResponse:
    """★ F-4: 从 API 内启动时只确认当前实例，拒绝第二实例。

    HTTP lifecycle endpoints execute inside the API process itself.  Since a
    reachable request already proves that this Root has a live API instance,
    start is idempotent and never spawns a second process.
    """
    from ai_factory_os.services.foundation.lifecycle import LifecycleService

    b = body or {}
    res = LifecycleService(_root()).start_from_running_api(
        port=int(b.get("port") or request.url.port or 8011),
        host=str(b.get("host") or request.url.hostname or "127.0.0.1"))
    return JSONResponse(res, status_code=200)


@protected_router.post("/api/foundation/service/stop")
def foundation_service_stop(body: dict | None = None) -> JSONResponse:
    """★ F-4: 拒绝从承载当前请求的 API 内部停止自身。"""
    from ai_factory_os.services.foundation.lifecycle import LifecycleService

    b = body or {}
    res = LifecycleService(_root()).stop_from_running_api(
        timeout=float(b.get("timeout") or 15.0))
    return JSONResponse(res, status_code=409)


@protected_router.post("/api/foundation/service/restart")
def foundation_service_restart(body: dict | None = None) -> JSONResponse:
    """★ F-4: 拒绝从当前 API 进程内部重启自身。"""
    from ai_factory_os.services.foundation.lifecycle import LifecycleService

    b = body or {}
    res = LifecycleService(_root()).restart_from_running_api(
        port=int(b.get("port") or 8011),
        host=str(b.get("host") or "127.0.0.1"))
    return JSONResponse(res, status_code=409)

@protected_router.get("/api/llm/providers/{provider_id}")
def llm_provider_show(provider_id: str) -> JSONResponse:
    from ai_factory_os.infrastructure.llm.providers import management as M

    try:
        return JSONResponse(M.provider_show(_root(), provider_id))
    except M.ManagementError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc

@protected_router.post("/api/llm/providers/{provider_id}/update")
def llm_provider_update(provider_id: str, payload: dict[str, Any]) -> JSONResponse:
    from ai_factory_os.infrastructure.llm.providers import management as M

    allowed = {"base_url", "models", "api_key_ref", "metadata"}
    bad = set(payload) - allowed
    if bad:
        raise HTTPException(status_code=422,
                            detail=f"不支持的字段: {', '.join(sorted(bad))}")
    try:
        return JSONResponse(M.provider_update(_root(), provider_id, **payload))
    except M.ManagementError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc

@protected_router.post("/api/llm/providers/{provider_id}/enable")
def llm_provider_enable(provider_id: str) -> JSONResponse:
    from ai_factory_os.infrastructure.llm.providers import management as M

    try:
        return JSONResponse(M.provider_enable(_root(), provider_id))
    except M.ManagementError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc

@protected_router.post("/api/llm/providers/{provider_id}/disable")
def llm_provider_disable(provider_id: str) -> JSONResponse:
    from ai_factory_os.infrastructure.llm.providers import management as M

    try:
        return JSONResponse(M.provider_disable(_root(), provider_id))
    except M.ManagementError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc

@protected_router.post("/api/llm/providers/{provider_id}/remove")
def llm_provider_remove(provider_id: str, payload: dict[str, Any] | None = None) -> JSONResponse:
    from ai_factory_os.infrastructure.llm.providers import management as M

    force = bool((payload or {}).get("force"))
    try:
        return JSONResponse(M.provider_remove(_root(), provider_id, force=force))
    except M.ManagementError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc

@protected_router.get("/api/llm/fallback")
def llm_fallback_get() -> JSONResponse:
    from ai_factory_os.infrastructure.llm.providers import management as M

    return JSONResponse(M.provider_fallback(_root()))

@protected_router.post("/api/llm/fallback")
def llm_fallback_set(payload: dict[str, Any]) -> JSONResponse:
    from ai_factory_os.infrastructure.llm.providers import management as M

    chain = payload.get("chain") or []
    if not isinstance(chain, list):
        raise HTTPException(status_code=422, detail="chain 必须是字符串数组")
    try:
        return JSONResponse(M.provider_fallback(_root(), set_chain=[str(x) for x in chain]))
    except M.ManagementError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc

@protected_router.get("/api/llm/models")
def llm_model_list(provider: str = "", all: bool = True) -> JSONResponse:
    from ai_factory_os.infrastructure.llm.providers import management as M

    return JSONResponse(M.model_list(_root(), provider_id=provider, include_disabled=all))

@protected_router.get("/api/llm/models/consistency")
def llm_model_consistency() -> JSONResponse:
    from ai_factory_os.infrastructure.llm.providers import management as M

    return JSONResponse(M.model_consistency(_root()))

# ★ 2026-11-21（Capability Verification v1）: 真实验证 + 记录查询（与 CLI 同一服务）
@protected_router.post("/api/llm/models/{model_id}/verify")
async def llm_model_verify(model_id: str, request: Request) -> JSONResponse:
    from ai_factory_os.infrastructure.llm.providers import capability_verification as CV

    try:
        body = await request.json()
    except Exception:  # noqa: BLE001
        body = {}
    provider_id = str((body or {}).get("provider_id") or "")
    capability = str((body or {}).get("capability") or "chat")
    note = str((body or {}).get("note") or "")
    if not provider_id:
        return JSONResponse({"detail": "provider_id 必填"}, status_code=422)
    try:
        if capability == "all":
            res = [CV.verify(_root(), provider_id=provider_id, model_id=model_id,
                             capability=c, note=note) for c in CV.CAPABILITIES]
            return JSONResponse({"ok": all(x["ok"] for x in res), "results": res})
        return JSONResponse(CV.verify(_root(), provider_id=provider_id, model_id=model_id,
                                      capability=capability, note=note))
    except CV.CapabilityVerificationError as exc:
        return JSONResponse({"detail": str(exc)}, status_code=422)

@protected_router.get("/api/llm/models/verifications")
def llm_model_verifications(provider: str = "", model: str = "", capability: str = "",
                            fresh_only: bool = False) -> JSONResponse:
    from ai_factory_os.infrastructure.llm.providers import capability_verification as CV

    return JSONResponse(CV.list_verifications(
        _root(), provider_id=provider, model_id=model, capability=capability,
        include_stale=not fresh_only))

# ★ 2026-11-22（N-14）: Provider 模型发现（只读，与 CLI 同一服务）
@protected_router.post("/api/llm/providers/{provider_id}/discover")
def llm_provider_discover(provider_id: str, timeout: int = 20) -> JSONResponse:
    from ai_factory_os.infrastructure.llm.providers import discovery as D

    try:
        r = D.discover(_root(), provider_id, timeout=timeout)
    except D.DiscoveryError as exc:
        return JSONResponse({"detail": str(exc)}, status_code=404)
    # ★ 失败不是 HTTP 失败：请求本身成功了，只是"发现失败"这个事实要如实返回
    return JSONResponse(r)

@protected_router.get("/api/llm/discoveries")
def llm_discoveries(provider: str = "", ok_only: bool = False,
                    limit: int = 0) -> JSONResponse:
    from ai_factory_os.infrastructure.llm.providers import discovery as D

    return JSONResponse(D.list_discoveries(_root(), provider_id=provider,
                                           ok_only=ok_only, limit=limit))

@protected_router.get("/api/llm/discoveries/latest")
def llm_discovery_latest(provider: str = "") -> JSONResponse:
    from ai_factory_os.infrastructure.llm.providers import discovery as D

    if not provider:
        return JSONResponse({"detail": "provider 必填"}, status_code=422)
    return JSONResponse(D.latest_observation(_root(), provider))

@protected_router.get("/api/llm/models/{model_id}")
def llm_model_show(model_id: str, provider: str = "") -> JSONResponse:
    from ai_factory_os.infrastructure.llm.providers import management as M

    try:
        return JSONResponse(M.model_show(_root(), model_id, provider_id=provider))
    except M.ManagementError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc

@protected_router.get("/api/llm/models/{model_id}/capabilities")
def llm_model_capabilities(model_id: str, provider: str = "") -> JSONResponse:
    from ai_factory_os.infrastructure.llm.providers import management as M

    try:
        return JSONResponse(M.model_capability_report(_root(), model_id, provider_id=provider))
    except M.ManagementError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc

@protected_router.post("/api/llm/models")
def llm_model_register(payload: dict[str, Any]) -> JSONResponse:
    from ai_factory_os.infrastructure.llm.providers import management as M

    try:
        return JSONResponse(M.model_register(
            _root(), str(payload.get("model_id") or ""),
            provider_id=str(payload.get("provider_id") or ""),
            capabilities=list(payload.get("capabilities") or []),
            context_window=payload.get("context_window"),
            cost_input=payload.get("cost_input"),
            cost_output=payload.get("cost_output"),
            metadata=payload.get("metadata")))
    except M.ManagementError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc

@protected_router.post("/api/llm/models/{model_id}/update")
def llm_model_update(model_id: str, payload: dict[str, Any]) -> JSONResponse:
    from ai_factory_os.infrastructure.llm.providers import management as M

    try:
        return JSONResponse(M.model_update(_root(), model_id, **payload))
    except M.ManagementError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc

@protected_router.post("/api/llm/models/{model_id}/{action}")
def llm_model_action(model_id: str, action: str,
                     payload: dict[str, Any] | None = None) -> JSONResponse:
    """enable / disable / remove —— 同一服务，动作靠路径区分。"""
    from ai_factory_os.infrastructure.llm.providers import management as M

    if action not in ("enable", "disable", "remove"):
        raise HTTPException(status_code=404, detail=f"unknown action: {action}")
    try:
        if action == "remove":
            force = bool((payload or {}).get("force"))
            return JSONResponse(M.model_remove(_root(), model_id, force=force))
        return JSONResponse(M.model_set_enabled(_root(), model_id, action == "enable"))
    except M.ManagementError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc


def _find_tree(plan_id: str) -> dict[str, Any]:
    """★ 按 plan_id 找树 —— 复用 decomposition 的读取（含 R27 的"两处"检测）。"""
    tree = D.load_tree(_root(), plan_id)
    if not tree:
        raise HTTPException(status_code=404, detail=f"任务树不存在: {plan_id}")
    return tree


@public_router.get("/api/health")
def health() -> dict[str, Any]:
    """Minimal anonymous liveness probe: no paths, tokens or configuration."""

    return {"ok": True, "service": "factory-api"}


@protected_router.get("/api/trees")
def list_trees() -> dict[str, Any]:
    """任务树列表（含项目、状态、叶数与进度 —— 供首页选择）。"""
    out: list[dict[str, Any]] = []
    for t in D.list_trees(_root()):
        try:
            s = D.tree_summary(t)
        except Exception:  # noqa: BLE001 — 单棵树损坏不影响列表
            continue
        out.append({
            "plan_id": str(t.get("plan_id") or ""),
            "project_id": str(t.get("project_id") or ""),
            "status": str(t.get("status") or ""),
            "leaves": s.get("leaves", 0),
            "done": s.get("done", 0),
            "percent": s.get("percent", "0"),
        })
    return {"trees": out, "count": len(out)}


@protected_router.get("/api/trees/{plan_id}")
def get_tree(plan_id: str) -> JSONResponse:
    return JSONResponse(_find_tree(plan_id))


@protected_router.get("/api/trees/{plan_id}/todo")
def get_todo(plan_id: str) -> JSONResponse:
    """★ 投影 A: 层级待办清单（看"要做啥、到哪了"）。"""
    return JSONResponse(UV.build_todo(_find_tree(plan_id)))


@protected_router.get("/api/trees/{plan_id}/flow")
def get_flow(plan_id: str) -> JSONResponse:
    """★ 投影 B: 功能链路图（看"有什么、怎么串"）。"""
    return JSONResponse(UV.build_flow(_find_tree(plan_id)))


@protected_router.get("/api/trees/{plan_id}/dataflow")
def get_dataflow(plan_id: str) -> JSONResponse:
    """★ 投影 C: 数据流程图（看数据 —— 只画真实来源, 见 services/work/data_flow.py）。"""
    tree = _find_tree(plan_id)
    pid = str(tree.get("project_id") or "")
    return JSONResponse(DF.build_data_flow(tree, (_root() / "projects" / pid) if pid else None))


@protected_router.post("/api/trees/{plan_id}/priority")
def set_priority(plan_id: str, payload: dict[str, Any]) -> JSONResponse:
    """★ 唯一的【写】接口: 人工改优先级（Founder: "支持人为干预"）。

    与 CLI 同源 —— 走同一个服务层函数（`decomposition.set_node_priority` / `clear_node_priority`）,
    本接口不重写规则、不落第二份数据（API 由 CLI 派生 —— 这条原则对写接口同样成立）。
    payload: {"node_id": "…", "priority": "P0"|"P1"|"P2"|"P3"|"auto", "reason": "…"}
      priority="auto" ⇒ 清除人工值, 回到自动兜底（关键路径）。
    """
    tree = _find_tree(plan_id)
    pid = str(tree.get("project_id") or "")
    node_id = str(payload.get("node_id") or "")
    want = str(payload.get("priority") or "").strip()
    if not node_id or not want:
        raise HTTPException(status_code=400, detail="需要 node_id 与 priority")
    try:
        if want.lower() == "auto":
            D.clear_node_priority(_root(), plan_id, node_id=node_id, project_id=pid)
        else:
            D.set_node_priority(_root(), plan_id, node_id=node_id, priority=want,
                                source="manual", reason=str(payload.get("reason") or ""),
                                project_id=pid)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except FileNotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    fresh = _find_tree(plan_id)
    return JSONResponse({"ok": True, "todo": UV.build_todo(fresh)})


@protected_router.get("/api/trees/{plan_id}/both")
def get_both(plan_id: str) -> JSONResponse:
    """三个投影一起 —— 页面一次拉完（★ 说的是同一件事, 一起给才不会不一致）。"""
    tree = _find_tree(plan_id)
    pid = str(tree.get("project_id") or "")
    return JSONResponse({
        "plan_id": plan_id,
        "todo": UV.build_todo(tree),
        "flow": UV.build_flow(tree),
        "dataflow": DF.build_data_flow(tree, (_root() / "projects" / pid) if pid else None),
    })


@protected_router.get("/status", response_class=HTMLResponse)
def status_page() -> HTMLResponse:
    """状态页 —— 活清单 + 工作日志 + 实时读数（由 scripts/build_status.py 生成 ✓; 没生成就提示怎么生成 ✓）。

    ★ 2026-09-22（Founder: "添加到 html 和 todolist 中, 要留痕"）
    """
    page = Path(__file__).parent / "status.html"
    if not page.is_file():
        return HTMLResponse(
            "<h1>状态页还没生成</h1><p>跑一下: <code>python scripts/build_status.py</code></p>",
            status_code=200,
        )
    return HTMLResponse(page.read_text(encoding="utf-8"))


# ---------------------------------------------------------------- 聊天（唯一写口）
# ★ P0 修复: Web 端此前**没有任何聊天能力** —— 只有只读视图。用户在浏览器里
#   无法跟系统说话, 而 CLI 里可以。这里把 CLI 的同一套语义暴露成三个端点
#   （**不新写会话逻辑**: 全部委托 apps.cli.domains.chat, 与 CLI 共用一份实现）。

class ChatIn(BaseModel):  # type: ignore[misc]
    text: str
    conversation_id: str = ""
    project: str = ""


@protected_router.get("/api/chat/health")
def chat_health() -> dict[str, Any]:
    """聊天可用性 —— 真实探测 provider 是否能解析出 key（不是只看服务活着）。"""
    try:
        from ai_factory_os.infrastructure.llm.providers.streaming import resolve_direct_provider

        prov = resolve_direct_provider(_root())
        return {
            "ok": bool(prov),
            "provider": prov.get("id") or "",
            "model": prov.get("model") or "",
            "hint": "" if prov else "还没有可用 LLM —— 终端里跑 `factory provider add`",
        }
    except Exception as exc:  # noqa: BLE001 — 诚实报告
        return {"ok": False, "provider": "", "model": "", "hint": f"探测失败: {exc}"}


@protected_router.get("/api/conversations")
def list_conversations() -> dict[str, Any]:
    """会话列表（与 CLI `factory conversation list` 同源）。"""
    from ai_factory_os.services.conversation import understanding as U

    rows = U.conversations(_root()) or []
    return {"conversations": [
        {"id": c.get("id"), "title": c.get("title"), "status": c.get("status"),
         "updated_at": c.get("updated_at"), "project_id": c.get("project_id")}
        for c in rows
    ], "count": len(rows)}


@protected_router.get("/api/conversations/{conv_id}")
def get_conversation(conv_id: str) -> JSONResponse:
    """单个会话的全部消息（刷新页面后恢复历史靠它）。"""
    from ai_factory_os.services.conversation import understanding as U

    conv = U.get_conversation(_root(), conv_id)
    if not conv:
        raise HTTPException(status_code=404, detail=f"会话不存在: {conv_id}")
    return JSONResponse({
        "id": conv.get("id"), "title": conv.get("title"),
        "messages": U.messages(_root(), conv_id) or [],
        "project_id": conv.get("project_id") or "",
    })


@protected_router.post("/api/chat")
def chat(payload: ChatIn) -> JSONResponse:
    """一轮对话 —— 委托 CLI 同一个 chat_turn（同一套 provider/持久化/上下文语义）。

    ★ 关键约束: 不在这里另写会话逻辑。CLI 与 Web 必须共用一份实现，
      否则两边行为会漂（这正是本仓库反复出现的那类缺陷）。
    """
    from apps.cli.domains import chat as CH

    if not (payload.text or "").strip():
        raise HTTPException(status_code=400, detail="text 不能为空")
    try:
        answer, conv_id, meta = CH.chat_turn(
            _root(), payload.text,
            conv_id=payload.conversation_id or "",
            history=[],
            project=payload.project or "",
        )
    except Exception as exc:  # noqa: BLE001 — 把真实错误给到界面
        raise HTTPException(status_code=500, detail=f"{type(exc).__name__}: {exc}") from exc
    return JSONResponse({
        "answer": answer,
        "conversation_id": conv_id,
        "meta": {k: meta.get(k) for k in ("provider", "model", "usage", "rounds", "elapsed")},
    })


@protected_router.get("/chat", response_class=HTMLResponse)
def chat_page() -> HTMLResponse:
    page = Path(__file__).parent / "chat.html"
    if not page.is_file():
        return HTMLResponse("<h1>chat.html 缺失</h1>", status_code=500)
    return HTMLResponse(page.read_text(encoding="utf-8"))


@protected_router.get("/", response_class=HTMLResponse)
def index() -> HTMLResponse:
    page = Path(__file__).parent / "index.html"
    if not page.is_file():
        return HTMLResponse("<h1>Factory</h1><p>index.html 缺失</p>", status_code=500)
    return HTMLResponse(page.read_text(encoding="utf-8"))


def _build_app(config: ApiConfig) -> FastAPI:
    """Build one isolated FastAPI application from immutable runtime config."""

    application = FastAPI(
        title="Factory API",
        version="0.1.0",
        description="Authenticated HTTP surface derived from the same Factory services as the CLI.",
        lifespan=_app_lifespan,
    )
    install_security(application, config)
    # MCP routers are supplied by the parallel workstreams; this entry point
    # only assembles their agreed exported Router contracts.
    for router in (
        public_router,
        protected_router,
        plugin_router,
        MCP_READ_ROUTER,
        MCP_WRITE_ROUTER,
        MCP_INSTALL_ROUTER,
    ):
        # FastAPI 0.162 keeps include_router() lazy as an _IncludedRouter, so
        # app.routes no longer exposes endpoint paths immediately.  Existing
        # release guards inspect app.routes; register concrete APIRoutes.
        for route in router.routes:
            application.router.add_api_route(
                route.path,
                route.endpoint,
                response_model=route.response_model,
                status_code=route.status_code,
                tags=route.tags,
                dependencies=route.dependencies,
                summary=route.summary,
                description=route.description,
                response_description=route.response_description,
                responses=route.responses,
                deprecated=route.deprecated,
                methods=route.methods,
                operation_id=route.operation_id,
                response_model_include=route.response_model_include,
                response_model_exclude=route.response_model_exclude,
                response_model_by_alias=route.response_model_by_alias,
                response_model_exclude_unset=route.response_model_exclude_unset,
                response_model_exclude_defaults=route.response_model_exclude_defaults,
                response_model_exclude_none=route.response_model_exclude_none,
                include_in_schema=route.include_in_schema,
                response_class=route.response_class,
                name=route.name,
                callbacks=route.callbacks,
                openapi_extra=route.openapi_extra,
                generate_unique_id_function=route.generate_unique_id_function,
                strict_content_type=route.strict_content_type,
            )
    return application


def create_app(
    root: str | Path | None = None,
    *,
    auth_file: str | Path | None = None,
    environ: dict[str, str] | None = None,
    require_auth: bool = True,
) -> FastAPI:
    """Create an app-instance-scoped API with an explicit data root.

    ``root`` must be supplied by the launcher.  There is intentionally no
    fallback to ``~/.factory``: a missing or invalid root is a startup error.
    Credentials come from an explicit auth file, ``FACTORY_API_TOKEN`` or
    ``<root>/api/auth.json``; missing credentials fail closed by default.
    """

    config = load_api_config(
        root,
        auth_file=auth_file,
        environ=environ,
        require_auth=require_auth,
    )
    return _build_app(config)


# Import-time compatibility for existing tooling that does ``from apps.api.main
# import app``.  It deliberately has neither a data root nor credentials, so
# protected requests fail closed instead of touching the production root.
app = _build_app(unconfigured_api_config("import_time_app_has_no_runtime_config"))


def main() -> None:
    ap = argparse.ArgumentParser(prog="factory-api", description="Factory HTTP API")
    ap.add_argument("--root", required=True, help="数据根（必填; 不回退到 ~/.factory）")
    ap.add_argument("--auth-file", default=None, help="Bearer 凭证文件（0600, 哈希 token）")
    ap.add_argument("--host", default="127.0.0.1")
    ap.add_argument("--port", type=int, default=8787)
    args = ap.parse_args()
    try:
        application = create_app(root=args.root, auth_file=args.auth_file)
    except ApiConfigError as exc:
        print(f"Factory API 未启动: {exc}", file=sys.stderr)
        raise SystemExit(2) from exc
    config = application.state.api_config
    import uvicorn
    print(f"  Factory API  ·  root={config.root}")
    print(f"  http://{args.host}:{args.port}/")
    uvicorn.run(
        application,
        host=args.host,
        port=args.port,
        log_level="warning",
        workers=1,
    )


if __name__ == "__main__":
    main()
