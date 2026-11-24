"""services/validation/verification_service.py — Verification 正式写入服务（唯一业务入口）。

【为什么有这个模块】
    `verification_store.materialize_verification()` / `evidence_store.materialize_evidence()`
    早已存在（P0-F3 / P0-F4 的唯一写入口），但**没有任何公众入口暴露它们**：
    `factory verification` 与 `factory evd` 只有 list/get，`apps/api` 没有 verification 路由。
    结果：真实产物可以生成、可以跑测试，却**无法留下一条可追溯的 Verification 事实** ✗

    本模块不是第二套存储 —— 它是那唯一 Store 之上的**业务层**，只做三件事：
      ① 校验关联（Task / Execution / Artifact 必须真实存在且相互匹配）
      ② 跑真实检查（真 subprocess / 真文件系统，不预置结果）
      ③ 把真实输出经既有 SSOT 写入口落盘（Verification + Evidence）

【状态权威：调用者不能直接指定 ACCEPTED】
    `status` 一律由**实际执行结果**算出来（PASS/FAIL/INCONCLUSIVE/BLOCKED），
    服务签名里根本没有 `status` 参数 —— 想伪造, 得绕开本模块去直接改 JSON,
    而那就是"伪造证据", 明确禁止。
    注意本域的合法状态是 PASS/FAIL/UNKNOWN/INCONCLUSIVE/BLOCKED（见 verification_store 冻结语义）,
    **不存在 ACCEPTED 这个词** —— 它是 Artifact 审批域的词汇, 不能混进来。

【不碰已冻结契约】
    · 不改 verification_store / evidence_store 的模型与状态语义
    · 不改 Task 状态机：本服务只回报 "这条 Verification 的结论", 是否据此推进 Task 由既有
      契约决定（见 `docs/audit/product-system-baseline/STEP10_DOMAIN_FREEZE.md` INV-006/007）。
    · 不写项目内第二份记录
"""

from __future__ import annotations

import json
import subprocess
import time
from pathlib import Path
from typing import Any

from .evidence_store import materialize_evidence
from .verification_store import (
    VERIFY_STATUS,
    get_verification,
    materialize_verification,
)

#: 本域合法状态（与 verification_store.VERIFY_STATUS 同源，不另立一套）
_ALLOWED = frozenset(VERIFY_STATUS)

#: 检查种类 → (evidence_type, 默认方法名)
_CHECKS = {
    "build": "build_output",
    "command": "verifier_log",
    "file_exists": "artifact_snapshot",
    "http": "verifier_log",
    "markdown_links": "link_report",
    "pytest": "pytest_output",
    "syntax": "syntax_report",
}


class VerificationError(ValueError):
    """Verification 写入被拒（关联不存在 / 不匹配 / 参数非法）。

    刻意用 ValueError 家族：调用方（CLI/API）据此返回"用户输入问题"而非系统故障。
    """


# ---------------------------------------------------------------- 关联解析


def _runtime_store(root: Path | str) -> Any:
    from ai_factory_os.services.execution.runtime.store import open_runtime_store

    return open_runtime_store(root)


def _find_execution(root: Path | str, execution_id: str) -> Any:
    """按 EXR-* 取执行请求（不存在 → None）。"""
    store = _runtime_store(root)
    for req in store.list_executions():
        if str(getattr(req, "id", "") or "") == execution_id:
            return req
    return None


def _load_tree(root: Path | str, plan_id: str, project_id: str = "") -> dict[str, Any] | None:
    from ai_factory_os.services.work import decomposition as D

    try:
        return D.load_tree(root, plan_id, project_id) or None
    except Exception:  # noqa: BLE001 — 树不可读 ⇒ 调用方按"关联不上"处理
        return None


def _artifacts_for(root: Path | str, execution_id: str) -> dict[str, Any]:
    """该执行名下的 Artifact（art-* → 记录）。

    归属判据用 Artifact.task_id == 执行 id（产物由该运行产出, 见 execution/types.py 自述）。
    同时兼容 artifacts.json 里以 execution_id 显式标注的写法。
    """
    out: dict[str, Any] = {}
    base = Path(root)
    cands = [*sorted(base.glob("projects/*/artifacts.json")), base / "artifacts.json"]
    for p in cands:
        if not p.is_file():
            continue
        try:
            data = json.loads(p.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            continue
        rows = data.get("artifacts") if isinstance(data, dict) else data
        if isinstance(rows, dict):
            iterable = rows.values()
        elif isinstance(rows, list):
            iterable = rows
        else:
            continue
        for a in iterable:
            if not isinstance(a, dict):
                continue
            _aid = str(a.get("id") or a.get("artifact_id") or "")
            if not _aid:
                continue
            _owner = str(a.get("task_id") or a.get("execution_id") or "")
            if _owner == execution_id:
                out[_aid] = a
    return out


# ---------------------------------------------------------------- 真实检查


def _run_check(check: dict[str, Any], *, workdir: Path) -> dict[str, Any]:
    """执行**一项**真实检查，返回 {ok, kind, command, exit_code, stdout, stderr, evidence, note}。

    任何被列举的失败都返回 ok=False 而**不抛异常**（单检查失败不该炸掉整次验证），
    但异常事实必须如实进 stdout/stderr —— 不许静默当成通过。
    """
    kind = str(check.get("kind") or "").strip()
    if kind not in _CHECKS:
        raise VerificationError(
            f"unknown check kind: {kind!r}（可用: {', '.join(sorted(_CHECKS))}）")

    cmd_raw = check.get("command") or []
    cmd = [cmd_raw] if isinstance(cmd_raw, str) else [str(x) for x in cmd_raw]
    t0 = time.time()
    base = {
        "kind": kind,
        "note": str(check.get("note") or ""),
        "command": " ".join(cmd) if cmd else "",
        "exit_code": None,
        "stdout": "",
        "stderr": "",
        "evidence": {},
    }

    try:
        # ---- 文件存在性：纯文件系统事实，无子进程
        if kind == "file_exists":
            targets = [str(x) for x in (check.get("paths") or [])]
            if not targets:
                raise VerificationError("file_exists 检查必须给 paths")
            missing = [t for t in targets if not (workdir / t).exists()]
            base.update(
                ok=not missing,
                exit_code=0 if not missing else 1,
                stdout="\n".join(f"{'OK  ' if (workdir / t).exists() else 'MISS'} {t}"
                                 for t in targets),
                stderr="missing: " + ", ".join(missing) if missing else "",
                evidence={"paths": targets, "missing": missing,
                          "sizes": {t: ((workdir / t).stat().st_size
                                        if (workdir / t).is_file() else None)
                                    for t in targets if (workdir / t).exists()}},
            )
            return base

        # ---- Python 语法检查（复用已有的真实现 services/validation/verification.verify_python_syntax）
        #   ★ 2026-11-21: `_CHECKS` 里早就声明了 syntax, 却没有实现分支 ⇒ 选了就撞
        #   "syntax 检查必须给 command"。现接上既有真检查器, 不另写一套 AST 逻辑。
        if kind == "syntax":
            from .verification import verify_python_syntax

            targets = [str(x) for x in (check.get("paths") or [])] or None
            _r = verify_python_syntax(workdir, targets)
            base.update(
                ok=_r["status"] == "PASS",
                exit_code=_r["exit_code"],
                stdout=_r["command"],
                stderr=str(_r.get("stderr") or "")[-6000:],
                evidence=dict(_r.get("evidence") or {}),
            )
            return base

        # ---- Markdown 链接检查（复用真检查器 services/validation/markdown_links）
        #   ★ 2026-11-21: 原来是 unsupported。现为真实现, 且**四种结论严格区分**:
        #     PASS / FAIL / UNKNOWN / INCONCLUSIVE —— 只有 PASS 记 ok,
        #     UNKNOWN/INCONCLUSIVE 记 ok=False 且带 `state`, 由 _aggregate 决定整体结论
        #     （不许把"没判定出来"当通过）。
        if kind == "markdown_links":
            from .markdown_links import check_markdown_links

            _r = check_markdown_links(
                workdir,
                [str(x) for x in (check.get("paths") or [])] or None,
                check_external=bool(check.get("check_external")),
                external_timeout=float(check.get("external_timeout") or 5.0),
                has_network=check.get("has_network"),
            )
            _state = _r["state"]
            base.update(
                ok=_state == "PASS",
                exit_code=0 if _state == "PASS" else (1 if _state == "FAIL" else -1),
                stdout=f"[{_state}] {_r['why']}\n" + "\n".join(
                    f"  {rec.get('file')}:{rec.get('line')}  {rec.get('state'):<12} "
                    f"{rec.get('raw')}  ({rec.get('why')})"
                    for rec in (_r["records"] or [])[:200]),
                stderr="\n".join(
                    f"{rec.get('file')}:{rec.get('line')} {rec.get('syntax')}: {rec.get('why')}"
                    for rec in (_r["unsupported"] or [])),
                evidence={"md_state": _state, "why": _r["why"],
                          "stats": _r["stats"],
                          "failures": [x for x in (_r["records"] or [])
                                       if x.get("state") == "FAIL"][:50],
                          "unsupported": (_r["unsupported"] or [])[:50]},
            )
            # ★ 非 PASS 的具体状态要能传出去（_aggregate 才知道该给 FAIL 还是 INCONCLUSIVE/UNKNOWN）
            base["md_state"] = _state
            return base

        # ---- 真命令（build / pytest / http / 任意 command）
        if not cmd:
            raise VerificationError(f"{kind} 检查必须给 command")
        proc = subprocess.run(
            cmd, cwd=str(workdir), capture_output=True, text=True,
            timeout=int(check.get("timeout") or 300),
        )
        base.update(
            ok=proc.returncode == 0,
            exit_code=proc.returncode,
            stdout=(proc.stdout or "")[-6000:],
            stderr=(proc.stderr or "")[-6000:],
            evidence={"exit_code": proc.returncode,
                      "stdout_tail": (proc.stdout or "")[-1000:]},
        )

        # ★ HTTP 检查：**只信真实状态码**, 不信 stdout 里的字符串
        #   （2026-11-21 修）原来用 `expect in stdout` 子串匹配 —— 服务日志会混进 stdout,
        #   日志里出现 "200" 就会被误判成通过。实测踩到: Fastify 日志 + curl 输出同流。
        #   现在: 从 stdout/stderr 里**精确摘出** HTTP 状态码（curl -w 的最后一行或 http:// 行）,
        #   与期望码逐位比对; 摘不到码 ⇒ 判 FAIL（不许把"读不出"当成通过）。
        #   其他检查类型（build/command/pytest）的 expect 语义保持不变。
        if kind == "http":
            _http = _http_verdict(check, proc.returncode, proc.stdout or "", proc.stderr or "")
            base.update(ok=_http["ok"], stderr=_http["stderr"],
                        evidence={**base["evidence"], **_http["evidence"]})
            return base

        # 其余类型: 通用的"必须出现的信号"（保持原语义，只对非 http 生效）
        expect = str(check.get("expect") or "")
        if expect and expect not in (proc.stdout or ""):
            base["ok"] = False
            base["stderr"] = (base["stderr"] + f"\n[expect 未出现] {expect!r}")[-6000:]
        return base
    except subprocess.TimeoutExpired:
        base.update(ok=False, exit_code=-1,
                    stderr=f"timeout after {check.get('timeout') or 300}s")
        return base
    except FileNotFoundError as exc:
        base.update(ok=False, exit_code=-1, stderr=f"命令不存在: {exc}")
        return base
    finally:
        base["duration_s"] = round(time.time() - t0, 3)


def _extract_http_code(stdout: str, stderr: str) -> tuple[str, str]:
    """从命令输出里**精确**摘出 HTTP 状态码 —— 返回 (code, 来源说明)。

    只认两种可信形态（其余一律不当状态码）:
      ① 独立成行的 3 位数字（`curl -w '%{http_code}'` 的典型输出，且必须是**最后一个**这样的行）
      ② `http://… 200` / `HTTP/1.1 200 OK` 形态里的状态码
    这么做是因为服务日志会混进同一路输出：日志里随便出现 "200" 绝不能当探活结果 ✗
    摘不到 ⇒ 返回 ("", "")，由调用方判 FAIL（"读不出"不等于"通过"）。
    """
    import re

    lines = [ln.strip() for ln in (stdout or "").splitlines() if ln.strip()]
    # ① 独立成行的 3 位码：从后往前找（curl -w 通常最后打印）
    for ln in reversed(lines):
        if re.fullmatch(r"[1-5]\d{2}", ln):
            return ln, "stdout:独立3位码行"
    # ② HTTP 状态行 / curl -w 带前缀形态
    for ln in reversed(lines):
        m = re.search(r"\bHTTP/\d(?:\.\d)?\s+([1-5]\d{2})\b", ln)
        if m:
            return m.group(1), "stdout:HTTP状态行"
        m = re.search(r"\b([1-5]\d{2})\b\s*$", ln)
        if m and ("http://" in ln or "https://" in ln):
            return m.group(1), "stdout:含URL行末尾码"
    # ③ stderr 里的状态行（curl -sS 把连接错误写 stderr）
    for ln in reversed([x.strip() for x in (stderr or "").splitlines() if x.strip()]):
        m = re.search(r"\bHTTP/\d(?:\.\d)?\s+([1-5]\d{2})\b", ln)
        if m:
            return m.group(1), "stderr:HTTP状态行"
    return "", ""


def _http_verdict(check: dict[str, Any], rc: int, stdout: str, stderr: str) -> dict[str, Any]:
    """HTTP 检查的判定 —— **只依据真实状态码**，绝不让日志内容影响结论。

    判据（全部满足才 ok）:
      1. 命令退出码为 0（curl 连接失败会给非 0：7=连不上 / 6=域名解析失败 …）
      2. 能从输出里摘出**真实**状态码（摘不到 ⇒ 失败）
      3. 该状态码 == expect（缺省 expect="200"）
    """
    want = str(check.get("expect") or "200").strip()
    code, where = _extract_http_code(stdout, stderr)
    ev: dict[str, Any] = {"expect": want, "http_code": code, "code_source": where}

    if rc != 0:
        ev["why"] = f"命令退出码 {rc}（连接失败/超时等），未得到可用状态码"
        return {"ok": False, "evidence": ev,
                "stderr": (stderr.strip() or ev["why"])[-6000:]}
    if not code:
        ev["why"] = "输出里没有可识别的 HTTP 状态码（拒绝把'读不出'当通过）"
        return {"ok": False, "evidence": ev, "stderr": ev["why"]}
    if code != want:
        ev["why"] = f"实际 HTTP {code} ≠ 期望 {want}"
        return {"ok": False, "evidence": ev, "stderr": ev["why"]}
    ev["why"] = f"HTTP {code} == 期望 {want}"
    return {"ok": True, "evidence": ev, "stderr": stderr[-6000:] if stderr else ""}


def _aggregate(rows: list[dict[str, Any]]) -> str:
    """把逐项检查结果汇总成一个本域合法状态（**由实际结果算出**, 调用者无权指定）。

    ★ 2026-11-21 细化: 区分"失败"与"没判定"。
      · 全部 ok                ⇒ PASS
      · 有明确失败(FAIL)        ⇒ FAIL
      · 无失败但有 UNKNOWN/INCONCLUSIVE（如 markdown 外部链接没探测、语法不支持）
                              ⇒ INCONCLUSIVE（**不是 PASS**）
      · 全是环境性不可执行      ⇒ BLOCKED
      · 什么都没查              ⇒ UNKNOWN（不许当 PASS）
    """
    if not rows:
        return "UNKNOWN"

    def _st(r: dict[str, Any]) -> str:
        return str(r.get("md_state") or "").upper()

    if all(r.get("ok") for r in rows):
        return "PASS"
    # 任何一项明确 FAIL（含 markdown 检查判 FAIL）⇒ 整体 FAIL
    if any(_st(r) == "FAIL" for r in rows):
        return "FAIL"
    if any(r.get("exit_code") not in (None, -1) for r in rows):
        return "FAIL"
    # 有"没判定出来"的检查 ⇒ 不得升级为 PASS
    if any(_st(r) in ("UNKNOWN", "INCONCLUSIVE") for r in rows):
        return "INCONCLUSIVE"
    return "BLOCKED"


# ---------------------------------------------------------------- 公众入口


def preview_checks(
    root: Path | str, *, plan_id: str, task_id: str,
    http_url: str = "", kind: str = "",
) -> dict[str, Any]:
    """**执行前**就能查"这条叶会用哪些检查"（只读，不跑任何检查）。

    CLI `verification plan --plan ... --task ...` / API `GET /api/verifications/plan`
    都调它 —— 自动选择结果必须可事先查看（这是"确定性"能被信任的前提）。
    """
    from .check_policy import select_checks

    r = Path(root)
    tree = _load_tree(r, plan_id) if plan_id else None
    if tree is None:
        raise VerificationError(f"任务树不存在: {plan_id or '(空)'}")
    node = next((n for n in (tree.get("nodes") or [])
                 if str(n.get("id") or "") == task_id), None)
    if node is None:
        raise VerificationError(f"task 不属于该树: {task_id}（树 {plan_id}）")
    project_id = str(tree.get("project_id") or "")
    return select_checks(
        r, project_id=project_id,
        expected_files=[str(x) for x in (node.get("expected_files") or [])],
        http_url=http_url, kind=kind,
    )


def create_verification(
    root: Path | str,
    *,
    plan_id: str,
    task_id: str,
    execution_id: str,
    artifact_ids: list[str] | None = None,
    checks: list[dict[str, Any]] | None = None,
    workdir: str | Path | None = None,
    verification_type: str = "artifact_acceptance",
    method: str = "",
    actor: str = "verification",
    note: str = "",
    attempt: int | None = None,
    dry_run: bool = False,
    auto_checks: bool = False,
    http_url: str = "",
    kind: str = "",
) -> dict[str, Any]:
    """跑真实验证并落盘为 ver-*（+ 每项检查一条 EVD-*）。**这是唯一业务入口**（CLI/API 共用）。

    校验链（任一不成立 ⇒ VerificationError，绝不落一条假记录）：
      1. plan_id 的树必须存在，且 task_id 是该树里的真实节点
      2. execution_id 的**真实执行**必须存在
      3. 该执行的 task_id 必须指向同一棵树（Execution↔Task 匹配）
      4. artifact_ids 必须全部真实存在，且属于该执行（Artifact↔Execution 匹配）
      5. checks 非空，且 workdir 必须是真实目录

    ★ `auto_checks=True`（2026-11-21）: 由 `check_policy.select_checks` 按任务类型
      **确定性**选检查集。此时 `checks` 可为空；调用方显式给了 checks ⇒ 以调用方为准
      （"覆盖自动选择"由这个优先级天然实现）。选不出 ⇒ VerificationError，不猜。
      选中的检查集与策略版本写进 detail（执行前可用 `preview_checks` 查）。

    幂等：同 (plan_id, task_id, attempt, verification_type) 已有记录（且 attempt 显式给出）
          时返回已有记录，不重复创建 —— 与 Store 的幂等口径一致，但把维度换成任务树的 id。

    `dry_run=True` ⇒ 只跑检查、不落盘（用于先看会得出什么结论）。
    """
    r = Path(root)
    auto_info: dict[str, Any] | None = None
    checks = list(checks or [])
    if not checks:
        # 没给 checks ⇒ 只有显式要求 auto 才自动选（绝不"没给就随便跑一个"）
        if not auto_checks:
            raise VerificationError(
                "checks 不能为空（没有检查就没有验证）；如要用确定性策略自动选，"
                "请传 auto_checks=True / CLI 加 --auto")
        auto_info = preview_checks(r, plan_id=plan_id, task_id=task_id,
                                   http_url=http_url, kind=kind)
        if auto_info.get("needs_explicit_checks"):
            raise VerificationError(
                f"自动策略无法确定检查集（kind={auto_info.get('kind')}）: "
                f"{auto_info.get('why') or auto_info.get('kind_reason')} ⇒ 请显式提供 checks")
        checks = list(auto_info["checks"])
    if not checks:
        raise VerificationError("checks 不能为空（没有检查就没有验证）")
    if not execution_id:
        raise VerificationError("execution_id 必填（Verification 必须挂到真实执行上）")
    if not task_id:
        raise VerificationError("task_id 必填")

    # ① 树与叶
    tree = None
    if not plan_id:
        raise VerificationError("plan_id 必填")
    tree = _load_tree(r, plan_id)
    if tree is None:
        raise VerificationError(f"任务树不存在: {plan_id}")
    node = next((n for n in (tree.get("nodes") or [])
                 if str(n.get("id") or "") == task_id), None)
    if node is None:
        raise VerificationError(f"task 不属于该树: {task_id}（树 {plan_id}）")

    # ② 真实执行
    exe = _find_execution(r, execution_id)
    if exe is None:
        raise VerificationError(f"执行不存在: {execution_id}")

    # ③ Execution ↔ Task：执行的 task_id 指向的树必须就是这棵
    exe_task = str(getattr(exe, "task_id", "") or "")
    if exe_task != plan_id:
        raise VerificationError(
            f"Execution↔Task 不匹配: 执行 {execution_id} 归属任务 {exe_task or '(空)'}，"
            f"与本树的 plan_id {plan_id} 不同")

    # ④ Artifact ↔ Execution
    arts = _artifacts_for(r, execution_id)
    want_arts = [str(x) for x in (artifact_ids or [])]
    if want_arts:
        unknown = [a for a in want_arts if a not in arts]
        if unknown:
            raise VerificationError(
                f"Artifact↔Execution 不匹配: {', '.join(unknown)} 不属于执行 {execution_id}"
                f"（该执行名下: {', '.join(sorted(arts)) or '无'}）")

    # ⑤ 工作目录
    wd = Path(workdir) if workdir else Path(
        str((getattr(exe, "input", {}) or {}).get("project_dir") or "") or ".")
    if not wd.is_dir():
        raise VerificationError(f"workdir 不是目录: {wd}")

    # ---- 跑真实检查
    t0 = time.time()
    rows: list[dict[str, Any]] = []
    for i, chk in enumerate(checks, 1):
        row = _run_check(chk, workdir=wd)
        row["index"] = i
        rows.append(row)
    status = _aggregate(rows)
    # ★ 有 unsupported 检查 ⇒ 结论不得是 PASS（"做不到的检查"不能算通过）
    if auto_info and auto_info.get("unsupported") and status == "PASS":
        status = "INCONCLUSIVE"
    if status not in _ALLOWED:  # 防御: 聚合结果必须落在本域合法状态里
        raise VerificationError(f"内部错误: 聚合状态非法 {status!r}")

    # ---- 幂等（只有调用方显式给 attempt 时才按它收敛, 避免"没问就合并"）
    if attempt is not None and not dry_run:
        from ai_factory_os.services.validation.verification_store import list_verifications

        for v in list_verifications(r, task_run_id=execution_id):
            if (v.get("attempt") == int(attempt)
                    and v.get("verification_type") == verification_type
                    and str((v.get("detail") or {}).get("plan_id") or "") == plan_id):
                return {"ok": True, "idempotent": True, "existing": v,
                        "verification": v, "evidence": [], "checks": []}

    summary = "\n".join(
        f"[{r_['kind']}] {'PASS' if r_['ok'] else 'FAIL'} "
        f"exit={r_['exit_code']} {r_['note'] or r_['command']} "
        f"({r_['duration_s']}s)"
        for r_ in rows
    )
    detail = {
        "plan_id": plan_id,
        "task_id": task_id,
        "execution_id": execution_id,
        "project_id": str(tree.get("project_id") or getattr(exe, "project_id", "") or ""),
        "agent_id": str((getattr(exe, "input", {}) or {}).get("member_id")
                        or getattr(exe, "agent_id", "") or ""),
        "workdir": str(wd),
        "artifact_ids": want_arts,
        "checks": rows,
        "summary": summary,
        "duration_s": round(time.time() - t0, 3),
        "executed_at": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
    }
    if auto_info:
        # ★ 可追溯: 这次用的是哪版策略、选了什么、跳了什么、什么做不到
        detail["policy"] = {
            "policy_version": auto_info.get("policy_version"),
            "kind": auto_info.get("kind"),
            "kind_reason": auto_info.get("kind_reason"),
            "skipped": auto_info.get("skipped") or [],
            "unsupported": auto_info.get("unsupported") or [],
            "selected_kinds": [str(c.get("kind")) for c in checks],
        }

    if dry_run:
        return {"ok": status == "PASS", "dry_run": True, "status": status,
                "detail": detail, "checks": rows}

    # ---- 落盘：先 Verification（拿到 ver-*），再逐项 Evidence
    ver = materialize_verification(
        r,
        task_run_id=execution_id,
        exs_id=execution_id,          # 同一次运行; exs_id 由调用方另有真值时可通过 note 说明
        status=status,
        verification_type=verification_type,
        method=method or "real_checks:" + ",".join(sorted({x["kind"] for x in rows})),
        result=summary[:500],
        attempt=int(attempt if attempt is not None else 0),
        detail=detail,
        actor=actor,
        note=note,
        artifact_ids=want_arts,
    )
    ver_id = str(ver.get("verification_id") or "")
    evds: list[dict[str, Any]] = []
    for row in rows:
        evds.append(materialize_evidence(
            r,
            verification_id=ver_id,
            evidence_type=_CHECKS.get(str(row["kind"]), "verifier_log"),
            source_ref=f"{execution_id}#check{row['index']}:{row['command'] or row['kind']}",
            content=(
                f"kind={row['kind']} ok={row['ok']} exit={row['exit_code']}\n"
                f"cmd={row['command']}\n--- stdout ---\n{row['stdout']}\n"
                f"--- stderr ---\n{row['stderr']}"
            ),
            metadata={"index": row["index"], "ok": row["ok"],
                      "exit_code": row["exit_code"], "duration_s": row["duration_s"],
                      "plan_id": plan_id, "task_id": task_id,
                      "execution_id": execution_id, "workdir": str(wd)},
            actor=actor,
        ))
    return {
        "ok": status == "PASS",
        "idempotent": False,
        "status": status,
        "verification": ver,
        "evidence": evds,
        "checks": rows,
    }


def task_state_after_verification(verification: dict[str, Any]) -> dict[str, str]:
    """按既有冻结语义, 给出"这条 Verification 对 Task 状态的**建议**"（不改状态）。

    ★ 刻意只给建议、不直接写：STEP10 INV-006/007 规定 Artifact/Verification 属 Run/Record 域,
      Task 经 Run 间接可达; Task 状态的权威仍是 Task SSOT, 推进必须走既有契约
      （`decomposition` 的回写 + `completion_contract` 判定）, 不能由验证域越权改写。
    ★ STEP10 §16 Forbidden States 第 1 条明确禁止「Task 携带第二份 Artifact/Verification 事实」
      ⇒ 本函数**绝不**把结论回写进任务树节点; 需要看"验过没有"时用下面那个投影查询。
    """
    st = str(verification.get("status") or "").upper()
    if st == "PASS":
        return {"verified": "true", "task_status_hint": "completed",
                "why": "Verification PASS ⇒ 该运行的产物通过验收"}
    if st == "FAIL":
        return {"verified": "false", "task_status_hint": "failed",
                "why": "Verification FAIL ⇒ 产物未通过验收（保留失败记录, 不推进完成）"}
    return {"verified": "unknown", "task_status_hint": "unchanged",
            "why": f"Verification {st or 'UNKNOWN'} ⇒ 结论不足, 不改变任务状态"}


def verification_view_for_task(
    root: Path | str, *, plan_id: str, task_id: str,
) -> dict[str, Any]:
    """把「这棵树的叶子各自验过没有」投影出来 —— **只读聚合, 不写任何事实**。

    为什么用投影而不是回写:
        Task 节点只有 `status/evidence`（Task SSOT）; Verification 是 Run/Record 域的事实
        （STEP10 INV-006/007）。把 PASS 塞进叶节点 = 制造第二份 Verification 事实,
        或被 §16 明令禁止（"Task 携带第二份 Artifact/Verification 事实"）。
        ⇒ 所以「completed ≠ verified」这件事实**由这张视图表达**:
          叶子 status=completed 但 verification=PASS 是两件事, 视图并排显示, 谁也不冒充谁。

    返回: {plan_id, task_id, executions: [EXR...], verifications: [...],
           verified: "true"|"false"|"unknown", latest: <ver-*> | None}
    """
    from .verification_store import list_verifications

    r = Path(root)
    tree = _load_tree(r, plan_id)
    if tree is not None:
        ids = {str(n.get("id") or "") for n in (tree.get("nodes") or [])}
        if task_id not in ids:
            raise VerificationError(f"task 不属于该树: {task_id}（树 {plan_id}）")

    # 该任务名下的执行（执行归属 = 这棵树的 plan_id; 节点在 input.node_id）
    exrs: list[str] = []
    try:
        store = _runtime_store(r)
        for req in store.list_executions():
            inp = getattr(req, "input", {}) or {}
            if str(getattr(req, "task_id", "") or "") != plan_id:
                continue
            if str(inp.get("node_id") or "") != task_id:
                continue
            exrs.append(str(getattr(req, "id", "") or ""))
    except Exception:  # noqa: BLE001 — 执行库不可读 ⇒ 没有执行可追溯（不编）
        exrs = []

    vers: list[dict[str, Any]] = []
    for eid in exrs:
        vers.extend(list_verifications(r, task_run_id=eid))
    vers.sort(key=lambda v: str(v.get("created_at") or ""))

    passed = [v for v in vers if str(v.get("status") or "").upper() == "PASS"]
    failed = [v for v in vers if str(v.get("status") or "").upper() == "FAIL"]
    if passed:
        verified = "true"
    elif failed:
        verified = "false"
    else:
        verified = "unknown"

    return {
        "plan_id": plan_id,
        "task_id": task_id,
        "executions": exrs,
        "verifications": vers,
        "verified": verified,
        "latest": vers[-1] if vers else None,
    }
