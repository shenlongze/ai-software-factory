"""services/validation/check_policy.py — 按任务类型**确定性**选择检查集（版本化策略）。

【为什么不用 LLM 决定】分类必须可复现、可审计、可在执行前查看。
    LLM 可能今天说 backend、明天说 service, 而且答不出"为什么选这几项"。
    这里全部用**已有任务元数据**（项目库的 language/framework/project_type/build_command/
    test_command + 叶节点的 expected_files）+ 固定规则表。

【策略版本】`POLICY_VERSION` 随规则变更递增，并写进每次 Verification 的 detail.policy,
    让"这条记录用哪套规则跑出来的"永远可追溯。

【核心铁律】
    · 不适用的检查**不伪装 PASS** —— 而是根本不出现在选中的检查集里, 并在 `skipped`
      里写明原因（"这项目没有前端"不是"前端检查通过了"）。
    · 不支持的检查**不静默跳过** —— 进 `unsupported`，由调用方决定（默认会让整体
      结论降级为 UNKNOWN，见 verification_service 的聚合）。
    · 无法确定类型 ⇒ 返回 UNKNOWN 且 **checks 为空**，强制调用方显式提供（不猜）。
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

#: 策略版本（规则一改就 +1；写进每次 Verification 的 detail 里做追溯）
POLICY_VERSION = "1.0.0"

#: 支持的任务类型（其余一律 unknown，不猜）
KINDS = ("backend", "frontend", "documentation", "unknown")

#: 语言 → 类型（顺序敏感：先比 framework，再比 language）
_FRONTEND_FRAMEWORKS = (
    "react", "vue", "nextjs", "next.js", "svelte", "angular", "nuxt", "vite",
    "flutter", "swiftui", "jetpack-compose",
)
_BACKEND_FRAMEWORKS = (
    "fastapi", "django", "flask", "express", "fastify", "koa", "nest", "spring",
    "spring-boot", "gin", "actix", "rocket", "laravel", "rails",
)
_FRONTEND_LANGS = ("javascript", "typescript", "dart", "html", "css", "vue", "svelte")
_BACKEND_LANGS = ("python", "go", "rust", "java", "kotlin", "csharp", "ruby", "php", "elixir")
_DOC_EXTS = (".md", ".markdown", ".rst", ".txt", ".adoc")


def _norm(v: Any) -> str:
    return str(v or "").strip().lower()


def classify(language: str = "", framework: str = "", project_type: str = "",
             expected_files: list[str] | None = None) -> tuple[str, str]:
    """确定任务类型 —— 返回 (kind, reason)。**判不出来就返回 unknown，绝不猜。**

    判据顺序（越具体越优先）:
      1. framework 命中（最可靠：express 一定是后端、react 一定是前端）
      2. project_type 显式声明（service/backend → backend; web/ui/app → frontend）
      3. language
      4. expected_files 扩展名（全是文档类 ⇒ documentation）
    """
    fw = _norm(framework)
    pt = _norm(project_type)
    lang = _norm(language)
    files = [str(x).lower() for x in (expected_files or [])]

    if fw:
        for f in _FRONTEND_FRAMEWORKS:
            if f in fw:
                return "frontend", f"framework={framework} 命中前端框架表"
        for f in _BACKEND_FRAMEWORKS:
            if f in fw:
                return "backend", f"framework={framework} 命中后端框架表"

    if pt in ("service", "backend", "api", "server", "cli", "library", "worker"):
        return "backend", f"project_type={project_type} 属后端/服务侧"
    if pt in ("web", "ui", "app", "frontend", "mobile"):
        return "frontend", f"project_type={project_type} 属前端/端侧"
    if pt in ("docs", "documentation"):
        return "documentation", f"project_type={project_type} 属文档"

    if lang in _FRONTEND_LANGS:
        # js/ts 既可能前端也可能后端 ⇒ 只有在没有后端框架证据时才当前端
        return "frontend", f"language={language} 属前端语言族（无后端框架证据）"
    if lang in _BACKEND_LANGS:
        return "backend", f"language={language} 属后端语言族"
    if lang in ("markdown", "asciidoc", "rst"):
        return "documentation", f"language={language} 属文档"

    if files and all(x.endswith(_DOC_EXTS) for x in files):
        return "documentation", "expected_files 全是文档类扩展名"

    return "unknown", "元数据不足以确定类型（language/framework/project_type 均无信息量）"


def _cmd(build_command: str, test_command: str, language: str) -> tuple[list[str] | None, list[str] | None]:
    """从项目元数据取构建/测试命令（没有 ⇒ None，**不编命令**）。"""
    lang = _norm(language)
    build: list[str] | None = None
    test: list[str] | None = None
    if build_command and str(build_command).strip():
        build = ["bash", "-lc", str(build_command).strip()]
    if test_command and str(test_command).strip():
        test = ["bash", "-lc", str(test_command).strip()]
    # 已知约定（只在元数据没给时补**通用**默认，且只补确实存在的工具链）
    if build is None:
        if lang in ("javascript", "typescript"):
            build = ["npm", "run", "build"]
        elif lang == "dart":
            build = ["dart", "analyze"]
        elif lang == "go":
            build = ["go", "build", "./..."]
        elif lang == "rust":
            build = ["cargo", "build"]
    if test is None:
        if lang == "python":
            test = ["python", "-m", "pytest", "-q"]
        elif lang in ("javascript", "typescript"):
            test = ["npm", "test"]
        elif lang == "dart":
            test = ["dart", "test"]
        elif lang == "go":
            test = ["go", "test", "./..."]
        elif lang == "rust":
            test = ["cargo", "test"]
    return build, test


def _read_project(root: Path, project_id: str) -> dict[str, Any]:
    """读项目库的项目元数据（取不到 ⇒ 空 dict，不编）。"""
    if not project_id:
        return {}
    try:
        data = json.loads((root / "org" / "projects.json").read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {}
    rows = data.get("projects") if isinstance(data, dict) else data
    if isinstance(rows, dict):
        rec = rows.get(project_id) or {}
    elif isinstance(rows, list):
        rec = next((r for r in rows if isinstance(r, dict)
                    and str(r.get("id")) == project_id), {})
    else:
        rec = {}
    return rec if isinstance(rec, dict) else {}


def select_checks(
    root: Path | str,
    *,
    project_id: str = "",
    language: str = "",
    framework: str = "",
    project_type: str = "",
    expected_files: list[str] | None = None,
    build_command: str = "",
    test_command: str = "",
    http_url: str = "",
    kind: str = "",
    doc_paths: list[str] | None = None,
    doc_check_external: bool = False,
) -> dict[str, Any]:
    """按任务类型选检查集（**执行前可查**）。

    参数里显式给了什么就用什么（caller override 优先级最高）；没给的从项目库补。

    返回:
      {
        policy_version, kind, kind_reason,
        checks: [ {kind, ...} ... ],          # 交给 verification_service 的检查定义
        skipped: [ {kind, why} ],            # 不适用（**不是 PASS**）
        unsupported: [ {want, why} ],        # 想要但当前检查器做不到（不静默丢）
        needs_explicit_checks: bool,         # True ⇒ 调用方必须自己给 checks
      }
    """
    r = Path(root)
    proj = _read_project(r, project_id) if project_id else {}

    lang = language or str(proj.get("language") or "")
    fw = framework or str(proj.get("framework") or "")
    pt = project_type or str(proj.get("project_type") or "")
    build_command = build_command or str(proj.get("build_command") or "")
    test_command = test_command or str(proj.get("test_command") or "")

    if not kind:
        kind, kind_reason = classify(lang, fw, pt, expected_files)
    else:
        k = _norm(kind)
        if k not in KINDS:
            raise ValueError(f"unknown kind: {kind!r}（可用: {', '.join(KINDS)}）")
        kind, kind_reason = k, "调用方显式指定"

    checks: list[dict[str, Any]] = []
    skipped: list[dict[str, str]] = []
    unsupported: list[dict[str, str]] = []

    if kind == "unknown":
        return {
            "policy_version": POLICY_VERSION, "kind": "unknown",
            "kind_reason": kind_reason, "checks": [], "skipped": skipped,
            "unsupported": unsupported, "needs_explicit_checks": True,
        }

    build_cmd, test_cmd = _cmd(build_command, test_command, lang)

    if kind == "backend":
        # ① syntax：Python 用真语法检查；其他语言当前无通用检查器 ⇒ 明确报不支持
        if _norm(lang) == "python":
            checks.append({"kind": "syntax", "command": None,
                           "note": "Python 语法检查（内置 ast）"})
        elif lang:
            unsupported.append({"want": "syntax",
                                "why": f"当前只有 Python 语法检查器, language={lang} 无对应实现"})
        else:
            unsupported.append({"want": "syntax", "why": "language 未知"})
        # ② pytest / 单元测试
        if test_cmd:
            checks.append({"kind": "pytest" if _norm(lang) == "python" else "command",
                           "command": test_cmd,
                           "note": f"单元测试（{lang or '元数据命令'}）"})
        else:
            skipped.append({"kind": "pytest",
                            "why": "项目没有 test_command 且语言无通用测试约定 ⇒ 不判定"})
        # ③ build
        if build_cmd:
            checks.append({"kind": "build", "command": build_cmd,
                           "note": f"构建（{build_command or '语言默认约定'}）"})
        else:
            skipped.append({"kind": "build", "why": "项目没有 build_command 且语言无默认构建约定"})
        # ④ http（适用时）
        if http_url:
            checks.append({"kind": "http", "command":
                           ["curl", "-sS", "-o", "/dev/null", "-w", "%{http_code}",
                            "--max-time", "15", http_url],
                           "expect": "200", "note": f"探活 {http_url}"})
        else:
            skipped.append({"kind": "http", "why": "调用方未提供服务地址（不猜端口/路径）"})

    elif kind == "frontend":
        if _norm(lang) == "python":
            checks.append({"kind": "syntax", "command": None, "note": "Python 语法检查"})
        elif lang in ("javascript", "typescript", "html", "css", "vue", "svelte", "dart"):
            # ★ 2026-11-21（本轮调查结论）: 前端**不单做语法检查器**。
            #   实测依据: TS 项目的 build 就是 `tsc -p tsconfig.json`, 故意写 `const x: number = "s"`
            #   会被 build 抓成 `TS2322` ⇒ 类型+语法已由 build 覆盖, 再写一套是重复实现。
            #   Vue/Svelte/React 同理由其各自 build(编译器)承担模板语法。
            #   但**只有在确实有 build/类型检查兜底时**才算"已被覆盖";
            #   连 build 都没有 ⇒ 这是真缺口, 必须报 unsupported（不许记 skipped 混过去）✗
            _has_toolchain = bool(build_cmd) or bool(test_cmd)
            if _has_toolchain:
                skipped.append({"kind": "syntax",
                                "why": f"前端语言 {lang} 的语法/类型由 build/类型检查覆盖"
                                       f"（实测 tsconfig 项目 build 能抓 TS2322）"})
            else:
                unsupported.append({"want": "syntax",
                                    "why": f"前端语言 {lang} 且项目无 build/test 命令 ⇒ "
                                           f"没有任何工具覆盖语法（真缺口, 不假设通过）"})
        else:
            unsupported.append({"want": "syntax", "why": f"language={lang or '未知'} 无对应检查器"})
        if test_cmd:
            checks.append({"kind": "pytest" if _norm(lang) == "python" else "command",
                           "command": test_cmd, "note": "前端测试"})
        else:
            skipped.append({"kind": "pytest", "why": "项目无 test_command ⇒ 不判定"})
        if build_cmd:
            checks.append({"kind": "build", "command": build_cmd, "note": "前端构建"})
        else:
            skipped.append({"kind": "build", "why": "项目无 build_command 且语言无默认约定"})

    elif kind == "documentation":
        paths = [str(x) for x in (doc_paths or expected_files or [])]
        if paths:
            checks.append({"kind": "file_exists", "paths": paths, "note": "文档文件存在性"})
        else:
            # ★ 2026-11-21: 没给路径 ⇒ 不猜文件名, 但要能扫全仓 .md（由检查器自己发现文件）
            skipped.append({"kind": "file_exists",
                            "why": "没有给出具体文档路径（不猜文件名）；链接检查会扫描仓库内全部 .md"})
        # 链接检查：★ 2026-11-21 已有真实现（markdown_links）⇒ 直接选上, 不再记 unsupported
        #   外部 URL 默认**不探测**（网络不可达 ≠ 链接无效）, 需要时限才开 check_external
        checks.append({"kind": "markdown_links", "paths": paths or None,
                       "check_external": bool(doc_check_external),
                       "note": "Markdown 链接/图片/锚点检查（外部链接默认只统计不探测）"})

    if not checks:
        # 一项都选不出来 ⇒ 不许退回"空验证"（空 checks 会被 service 拒绝），明确要求人工给
        return {
            "policy_version": POLICY_VERSION, "kind": kind, "kind_reason": kind_reason,
            "checks": [], "skipped": skipped, "unsupported": unsupported,
            "needs_explicit_checks": True,
            "why": "该类型的必要条件都不满足（缺命令/路径）⇒ 需调用方显式提供 checks",
        }

    return {
        "policy_version": POLICY_VERSION, "kind": kind, "kind_reason": kind_reason,
        "checks": checks, "skipped": skipped, "unsupported": unsupported,
        "needs_explicit_checks": False,
    }


def policy_table() -> dict[str, Any]:
    """策略全文（给 CLI `--show-policy` / API 查 —— 规则要能被人直接读）。"""
    return {
        "policy_version": POLICY_VERSION,
        "kinds": list(KINDS),
        "rules": {
            "backend": ["syntax(python)", "pytest/command(test_command)",
                        "build(build_command|lang-default)", "http(仅当给 url)"],
            "frontend": ["syntax(python 或由 build 覆盖)", "pytest/command(test_command)",
                         "build(build_command|lang-default)"],
            "documentation": ["file_exists(doc paths)",
                              "markdown_links(相对链接/图片/锚点; 外部默认不探测)"],
            "unknown": [],
        },
        "classify_order": ["framework", "project_type", "language", "expected_files"],
        "never": ["不适用的检查伪装 PASS", "不支持的检查静默跳过",
                  "类型不确定时猜测", "用 LLM 决定分类"],
    }
