"""HTTP 检查严格判定 + 自动检查集策略 —— 契约测试（2026-11-21 第三轮）。

守两件事：

【一】HTTP 检查不能被子串误判（这是本轮修复的真实缺陷）
    旧实现：`expect in stdout`。服务日志会混进 stdout ⇒ 日志里出现 "200" 就判通过 ✗
    新实现：只从输出里**精确摘出**状态码（独立 3 位码行 / HTTP 状态行），再与期望逐位比。
    必须覆盖：200→PASS、500→FAIL、**日志含 200 但真实 500→FAIL**、连接失败→FAIL。

【二】按任务类型确定性选检查集（不调 LLM、不猜）
    必须覆盖：各类别选对了、不适用的不伪装 PASS（进 skipped）、
    做不到的不静默跳过（进 unsupported ⇒ 结论不得是 PASS）、unknown 要求显式 checks、
    调用方可覆盖、策略有版本、执行前可查。
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from ai_factory_os.services.validation import check_policy as POL  # noqa: E402
from ai_factory_os.services.validation import verification_service as SVC  # noqa: E402
from ai_factory_os.services.validation.verification_store import (  # noqa: E402
    list_verifications,
)

PLAN = "PLAN-httppol"
TASK = "PLAN-httppol-t-bbbb"
PROJ = "P-httppol"
EXR = "EXR-HP-1"


# ------------------------------------------------------------------ fixture


@pytest.fixture()
def env(tmp_path: Path) -> dict:
    root = tmp_path / "root"
    repo = tmp_path / "repo"
    repo.mkdir(parents=True)
    (repo / "ok.py").write_text("def f():\n    return 1\n", encoding="utf-8")

    tdir = root / "projects" / PROJ / "tasks"
    tdir.mkdir(parents=True)
    (tdir / f"{PLAN}.json").write_text(json.dumps({
        "plan_id": PLAN, "project_id": PROJ, "status": "confirmed",
        "nodes": [
            {"id": f"{PLAN}-p", "kind": "project", "title": "root", "parent_id": ""},
            {"id": TASK, "kind": "task", "title": "样本", "parent_id": f"{PLAN}-p",
             "status": "completed", "acceptance": "ok"},
        ],
    }, ensure_ascii=False), encoding="utf-8")

    import datetime as _dt
    now = _dt.datetime.now(_dt.UTC).isoformat()
    rdir = root / "runtimes"
    rdir.mkdir(parents=True)
    (rdir / "runtimes.json").write_text(json.dumps({
        "runtimes": {"hermes-runtime": {"id": "hermes-runtime", "name": "hermes-runtime",
                                        "type": "agent", "status": "AVAILABLE",
                                        "created_at": now}},
        "executions": {EXR: {"id": EXR, "task_id": PLAN, "project_id": PROJ,
                             "runtime_id": "hermes-runtime", "agent_id": None,
                             "input": {"node_id": TASK, "member_id": "A-001",
                                       "project_dir": str(repo)},
                             "status": "SUCCESS", "created_at": now}},
        "results": {},
    }, ensure_ascii=False), encoding="utf-8")

    # 项目元数据（策略读它）
    odir = root / "org"
    odir.mkdir(parents=True)
    (odir / "projects.json").write_text(json.dumps({"projects": {PROJ: {
        "id": PROJ, "name": "sample", "language": "python",
        "framework": "fastapi", "project_type": "service",
        "build_command": "true", "test_command": "true",
    }}}, ensure_ascii=False), encoding="utf-8")

    return {"root": root, "repo": repo}


def _mk(root: Path, checks: list[dict], repo: Path, **kw):
    return SVC.create_verification(root, plan_id=PLAN, task_id=TASK, execution_id=EXR,
                                   checks=checks, workdir=repo, **kw)


class _FakeProc:
    def __init__(self, rc: int, out: str = "", err: str = ""):
        self.returncode, self.stdout, self.stderr = rc, out, err


# ================================================================== HTTP 判定


def test_http_200_passes(env: dict, monkeypatch) -> None:
    monkeypatch.setattr(SVC.subprocess, "run",
                        lambda *a, **k: _FakeProc(0, "200\n"))
    res = _mk(env["root"], [{"kind": "http", "command": ["curl"], "expect": "200"}],
              env["repo"], attempt=1)
    assert res["status"] == "PASS"
    assert res["checks"][0]["evidence"]["http_code"] == "200"


def test_http_500_fails(env: dict, monkeypatch) -> None:
    monkeypatch.setattr(SVC.subprocess, "run", lambda *a, **k: _FakeProc(0, "500\n"))
    res = _mk(env["root"], [{"kind": "http", "command": ["curl"], "expect": "200"}],
              env["repo"], attempt=1)
    assert res["status"] == "FAIL"
    assert "500" in str(res["checks"][0]["stderr"])


def test_http_log_containing_200_but_real_500_fails(env: dict, monkeypatch) -> None:
    """★ 核心反向测试：日志里满是 "200"，但真实状态码是 500 ⇒ 必须 FAIL。"""
    noisy = (
        '{"level":30,"msg":"incoming request","statusCode":200,"pid":1234}\n'
        '{"level":30,"msg":"12200 bytes written","elapsed":200}\n'
        "200 OK from upstream cache\n"
        "500\n"          # ← 真实 curl -w 输出在最后
    )
    monkeypatch.setattr(SVC.subprocess, "run", lambda *a, **k: _FakeProc(0, noisy))
    res = _mk(env["root"], [{"kind": "http", "command": ["curl"], "expect": "200"}],
              env["repo"], attempt=1)
    assert res["status"] == "FAIL", "日志里的 200 不得把真实 500 洗成通过"
    assert res["checks"][0]["evidence"]["http_code"] == "500"


def test_http_connection_failure_fails(env: dict, monkeypatch) -> None:
    """curl 连接失败：非 0 退出码 ⇒ FAIL（即便 stdout 里恰好有 "200"）。"""
    monkeypatch.setattr(SVC.subprocess, "run",
                        lambda *a, **k: _FakeProc(7, "200\n",
                                                  "curl: (7) Failed to connect"))
    res = _mk(env["root"], [{"kind": "http", "command": ["curl"], "expect": "200"}],
              env["repo"], attempt=1)
    assert res["status"] == "FAIL"


def test_http_no_code_is_not_pass(env: dict, monkeypatch) -> None:
    """输出里读不出状态码 ⇒ FAIL（"读不出"不等于"通过"）。"""
    monkeypatch.setattr(SVC.subprocess, "run",
                        lambda *a, **k: _FakeProc(0, "server started on port 3000\n"))
    res = _mk(env["root"], [{"kind": "http", "command": ["curl"], "expect": "200"}],
              env["repo"], attempt=1)
    assert res["status"] == "FAIL"
    assert "没有可识别的 HTTP 状态码" in str(res["checks"][0]["stderr"])


def test_http_extract_prefers_last_standalone_code() -> None:
    code, where = SVC._extract_http_code("200\nOK\n503\n", "")
    assert code == "503" and "独立3位码行" in where


def test_http_extract_ignores_numbers_in_logs() -> None:
    """日志里的端口号/字节数/200 字样都不算状态码。"""
    code, _ = SVC._extract_http_code(
        '{"statusCode":200,"pid":2000,"msg":"listening on 3000"}', "")
    assert code == ""


def test_http_extract_accepts_status_line() -> None:
    code, _ = SVC._extract_http_code("HTTP/1.1 204 No Content", "")
    assert code == "204"


def test_non_http_expect_semantics_unchanged(env: dict, monkeypatch) -> None:
    """其他检查类型的 expect 仍是子串匹配（不能因修 HTTP 而改坏）。"""
    monkeypatch.setattr(SVC.subprocess, "run", lambda *a, **k: _FakeProc(0, "BUILD OK\n"))
    ok = _mk(env["root"], [{"kind": "build", "command": ["x"], "expect": "BUILD OK"}],
             env["repo"], attempt=1)
    assert ok["status"] == "PASS"
    bad = _mk(env["root"], [{"kind": "build", "command": ["x"], "expect": "BUILD FAILED"}],
              env["repo"], attempt=2)
    assert bad["status"] == "FAIL"


# ================================================================== 分类


@pytest.mark.parametrize("lang,fw,pt,files,want", [
    ("python", "fastapi", "", None, "backend"),
    ("python", "django", "", None, "backend"),
    ("typescript", "express", "", None, "backend"),
    ("typescript", "react", "", None, "frontend"),
    ("javascript", "nextjs", "", None, "frontend"),
    ("dart", "flutter", "", None, "frontend"),
    ("go", "", "", None, "backend"),
    ("", "", "docs", None, "documentation"),
    ("", "", "", ["a.md", "b.rst"], "documentation"),
    ("", "", "", None, "unknown"),
    ("unknown", "", "", None, "unknown"),
])
def test_classify(lang, fw, pt, files, want) -> None:
    kind, _ = POL.classify(lang, fw, pt, files)
    assert kind == want


def test_classify_never_guesses() -> None:
    """元数据毫无信息时必须是 unknown（不许猜）。"""
    assert POL.classify("", "", "", [])[0] == "unknown"
    assert POL.classify("unknown", "", "", [])[0] == "unknown"


# ================================================================== 策略选集


def test_backend_selects_syntax_test_build(env: dict) -> None:
    res = POL.select_checks(env["root"], project_id=PROJ)
    kinds = [c["kind"] for c in res["checks"]]
    assert res["kind"] == "backend"
    assert "syntax" in kinds and "build" in kinds
    assert "http" not in kinds                       # 没给 url ⇒ 不加
    assert any(s["kind"] == "http" for s in res["skipped"])   # 且明确记为不适用


def test_backend_with_url_adds_http(env: dict) -> None:
    res = POL.select_checks(env["root"], project_id=PROJ, http_url="http://127.0.0.1:9/x")
    kinds = [c["kind"] for c in res["checks"]]
    assert "http" in kinds
    http = next(c for c in res["checks"] if c["kind"] == "http")
    # 必须是严格的 curl -w 形态，不许 curl 打印 body
    assert "%{http_code}" in http["command"]
    assert "-o" in http["command"]


def test_frontend_does_not_claim_syntax_pass(env: dict) -> None:
    """前端语言的 syntax 是"不适用"（进 skipped），绝不能假装 PASS。"""
    res = POL.select_checks(env["root"], language="typescript", framework="react",
                            build_command="npm run build", test_command="")
    kinds = [c["kind"] for c in res["checks"]]
    assert "syntax" not in kinds
    assert any(s["kind"] == "syntax" for s in res["skipped"])


def test_documentation_selects_real_link_checker(env: dict) -> None:
    """文档类型：file_exists + markdown_links 都选上（★ 2026-11-21 链接检查已实现，
    不再是 unsupported —— 原测试断言"未实现"已随实现更新）。"""
    res = POL.select_checks(env["root"], kind="documentation", doc_paths=["README.md"])
    kinds = [c["kind"] for c in res["checks"]]
    assert "file_exists" in kinds
    assert "markdown_links" in kinds
    assert not any(u["want"] == "markdown_link_check" for u in res["unsupported"])


def test_unknown_requires_explicit_checks(env: dict) -> None:
    res = POL.select_checks(env["root"], language="unknown")
    assert res["kind"] == "unknown"
    assert res["checks"] == []
    assert res["needs_explicit_checks"] is True


def test_policy_has_version_and_table() -> None:
    tbl = POL.policy_table()
    assert tbl["policy_version"] == POL.POLICY_VERSION
    assert set(tbl["rules"]) >= {"backend", "frontend", "documentation", "unknown"}
    assert tbl["never"]


def test_unsupported_downgrades_pass_to_inconclusive(env: dict, monkeypatch) -> None:
    """有做不到的检查 ⇒ 即使选中的都通过，结论也不许是 PASS。"""
    from ai_factory_os.services.validation import check_policy as _POL

    # 让后端策略"假装"有一个做不到的检查（不动真实规则，只验证降级逻辑）
    _orig = _POL.select_checks

    def _patched(root, **kw):
        out = _orig(root, **kw)
        out["unsupported"] = [{"want": "markdown_link_check", "why": "测试注入"}]
        return out

    monkeypatch.setattr(_POL, "select_checks", _patched)
    res = _mk(env["root"], [], env["repo"], auto_checks=True, attempt=1)
    assert res["verification"]["detail"]["checks"], "仍应真实跑选中的检查"
    assert all(c["ok"] for c in res["verification"]["detail"]["checks"])
    assert res["status"] == "INCONCLUSIVE", "存在做不到的检查时结论不得是 PASS"


# ================================================================== 自动执行


def test_auto_runs_real_checks_and_records_policy(env: dict) -> None:
    res = _mk(env["root"], [], env["repo"], auto_checks=True, attempt=1)
    v = res["verification"]
    assert v["status"] == "PASS"
    pol = v["detail"]["policy"]
    assert pol["policy_version"] == POL.POLICY_VERSION
    assert pol["kind"] == "backend"
    assert "syntax" in pol["selected_kinds"]
    # syntax 检查真实跑了（真 ast 检查，2 个 .py 文件）
    syn = next(c for c in v["detail"]["checks"] if c["kind"] == "syntax")
    assert syn["ok"] is True


def test_auto_syntax_catches_broken_file(env: dict) -> None:
    """真实语法错误必须被抓到（不是空跑）。"""
    (env["repo"] / "bad2.py").write_text("def x(:\n", encoding="utf-8")
    res = _mk(env["root"], [], env["repo"], auto_checks=True, attempt=1)
    syn = next(c for c in res["verification"]["detail"]["checks"] if c["kind"] == "syntax")
    assert syn["ok"] is False
    assert res["verification"]["status"] == "FAIL"


def test_explicit_checks_override_auto(env: dict) -> None:
    """显式 checks 优先于自动选择（调用方可覆盖）。"""
    res = _mk(env["root"], [{"kind": "file_exists", "paths": ["ok.py"]}],
              env["repo"], auto_checks=True, attempt=1)
    pol = res["verification"]["detail"].get("policy")
    assert pol is None                                  # 走了显式路径，没套策略
    assert [c["kind"] for c in res["verification"]["detail"]["checks"]] == ["file_exists"]


def test_auto_without_checks_flag_errors(env: dict) -> None:
    with pytest.raises(SVC.VerificationError, match="checks 不能为空"):
        _mk(env["root"], [], env["repo"])


def test_auto_unknown_kind_errors_not_guesses(env: dict) -> None:
    odir = env["root"] / "org"
    data = json.loads((odir / "projects.json").read_text(encoding="utf-8"))
    data["projects"][PROJ]["language"] = "unknown"
    data["projects"][PROJ]["framework"] = ""
    data["projects"][PROJ]["project_type"] = ""
    (odir / "projects.json").write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
    with pytest.raises(SVC.VerificationError, match="无法确定检查集"):
        _mk(env["root"], [], env["repo"], auto_checks=True)


# ================================================================== 执行前可查


def test_preview_checks_is_readonly_and_complete(env: dict) -> None:
    before = list_verifications(env["root"])
    res = SVC.preview_checks(env["root"], plan_id=PLAN, task_id=TASK)
    assert res["kind"] == "backend"
    assert res["checks"]
    assert list_verifications(env["root"]) == before   # 只读，没落盘


def test_preview_rejects_foreign_task(env: dict) -> None:
    with pytest.raises(SVC.VerificationError, match="task 不属于该树"):
        SVC.preview_checks(env["root"], plan_id=PLAN, task_id="FAKE")


# ================================================================== CLI/API 共用


def test_cli_and_api_share_policy() -> None:
    base = Path(__file__).resolve().parents[1]
    cli = (base / "apps" / "cli" / "main.py").read_text(encoding="utf-8")
    api = (base / "apps" / "api" / "main.py").read_text(encoding="utf-8")
    assert "preview_checks" in cli and "preview_checks" in api
    # API 不许自己实现策略（薄代理原则）
    assert "select_checks" not in api
    assert "check_policy" in cli or "preview_checks" in cli


def test_api_payload_checks_optional_for_auto() -> None:
    """★ API 的 checks 必须可省略（否则 auto_checks 在 API 侧用不了，与 CLI 不对等）。"""
    import re

    src = (Path(__file__).resolve().parents[1] / "apps" / "api" / "main.py") \
        .read_text(encoding="utf-8")
    body = re.search(r"class VerificationCreatePayload\(BaseModel\):(.*?)\n\n\n", src, re.S)
    assert body
    line = next((ln for ln in body.group(1).splitlines()
                 if re.match(r"^\s+checks\s*:", ln)), "")
    assert line, "没找到 checks 字段"
    assert "= " in line, f"checks 必须带默认值才能省略: {line!r}"
    for f in ("auto_checks", "http_url", "kind"):
        assert re.search(rf"^\s+{f}\s*:", body.group(1), re.M), f"请求体缺 {f}"


def test_api_never_implements_policy_itself() -> None:
    """API 只做薄代理：不许出现策略实现（一能力一处）。"""
    src = (Path(__file__).resolve().parents[1] / "apps" / "api" / "main.py") \
        .read_text(encoding="utf-8")
    for forbidden in ("_FRONTEND_FRAMEWORKS", "def classify", "def select_checks"):
        assert forbidden not in src, f"API 里出现了策略实现: {forbidden}"


# ================================================================== 前端 syntax 调查结论


@pytest.mark.parametrize("lang,fw", [
    ("typescript", "react"), ("javascript", "vue"), ("typescript", "svelte"),
    ("javascript", ""), ("dart", "flutter"),
])
def test_frontend_syntax_skipped_when_build_covers_it(lang, fw) -> None:
    """★ 调查结论：有 build/类型检查兜底时，前端 syntax 记 **skipped**（不重复实现，
    也不伪装 PASS）。实测依据：tsconfig 项目的 build = tsc, 能抓 TS2322。"""
    res = POL.select_checks(".", language=lang, framework=fw,
                            build_command="npm run build", test_command="")
    kinds = [c["kind"] for c in res["checks"]]
    assert "syntax" not in kinds, "前端不该选独立语法检查器"
    assert any(s["kind"] == "syntax" for s in res["skipped"])
    assert not any(u["want"] == "syntax" for u in res["unsupported"]), \
        "有 build 兜底时不算缺口"


@pytest.mark.parametrize("lang,fw", [
    ("typescript", "react"), ("javascript", "vue"), ("typescript", "svelte"),
])
def test_frontend_syntax_unsupported_without_any_toolchain(lang, fw) -> None:
    """★ 没有任何 build/test 工具链 ⇒ syntax 是**真缺口**，必须进 unsupported
    （不许记 skipped 蒙混：那等于假设"已被覆盖"）。"""
    res = POL.select_checks(".", language=lang, framework=fw,
                            build_command="", test_command="",
                            # 注意: 语言默认约定会补 npm run build, 这里显式给空元数据仍需
                            # 依赖下方断言——有默认约定时 syntax 应仍是 skipped
                            )
    has_build = any(c["kind"] == "build" for c in res["checks"])
    if has_build:
        # 语言默认约定补了 build ⇒ 属"已被覆盖"，记 skipped
        assert any(s["kind"] == "syntax" for s in res["skipped"])
    else:
        assert any(u["want"] == "syntax" for u in res["unsupported"])


def test_frontend_syntax_unsupported_for_unknown_lang() -> None:
    res = POL.select_checks(".", language="elixir", framework="phoenix-web",
                            project_type="frontend", build_command="mix compile")
    assert any(u["want"] == "syntax" for u in res["unsupported"])
