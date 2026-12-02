"""services/validation/markdown_links.py — Markdown 链接/引用真实检查器。

【为什么单独成模块】
    Verification Service 是"跑检查 + 落盘"的业务层; 具体怎么判定一类检查属于**检查器**。
    本模块就是一个真检查器（与 `verification.verify_python_syntax` 同级），由
    `verification_service._run_check` 在 `kind == "markdown_links"` 时调用。

【为什么用 markdown-it-py 而不手写正则】
    CommonMark 有大量边界：代码块里的 `[x](y)` 不是链接、转义、引用式链接、自动链接、
    嵌套括号…… 手写正则必然误判。仓库已有 `markdown-it-py`（4.2.0）⇒ 直接复用。

【判定语义（严格区分四种结论）】
    PASS         所有本地链接/引用都指向真实存在的目标；外部 URL 全部正常（或没有）
    FAIL         至少一个本地链接/引用无效（目标不存在 / 锚点不存在）
    UNKNOWN      无法判定：有外部 URL 但网络探测没做成（**不能算无效**，也不算通过）
    INCONCLUSIVE 目标存在但当前无法验证（如目标是目录/二进制/锚点位于被 include 的文件）

【铁律】
    · 代码块/行内代码里的链接**不算链接**（markdown-it 天然不产 link token ⇒ 自动忽略）
    · 外部 URL 与本地文件**分开统计**: 网络暂时不可达 **≠** 链接无效
    · 不支持的语法（如 Wiki 链接 `[[x]]`）**明确标记**，不得静默跳过
"""

from __future__ import annotations

import re
import urllib.parse
from pathlib import Path
from typing import Any

#: 判定常量（与 verification_store.VERIFY_STATUS 对齐）
PASS, FAIL, UNKNOWN, INCONCLUSIVE = "PASS", "FAIL", "UNKNOWN", "INCONCLUSIVE"

#: 视为"外部"的 scheme
_EXTERNAL_SCHEMES = ("http", "https", "ftp", "ftps")

#: 视为"本地但无需检查存在性"的 scheme（mailto/tel/数据 URI 等）
_IGNORED_SCHEMES = ("mailto", "tel", "data", "javascript", "sms", "irc", "news")

#: 不支持的 Markdown 扩展语法（出现 ⇒ 明确标记，不静默通过）
_UNSUPPORTED_PATTERNS = (
    (re.compile(r"\[\[[^\]\n]+\]\]"), "wiki_link", "Wiki 风格 `[[链接]]`（非 CommonMark，本检查器不支持）"),
    (re.compile(r"^\s*\[[^\]]+\]:\s*\S+.*\{[^}]*\}", re.M),
     "attribute_list", "链接属性语法 `{: .class }`（扩展语法，不解析）"),
)


def _slugify(text: str) -> str:
    """GitHub 风格锚点（够用即可：小写、空格→连字符、去标点）。"""
    s = text.strip().lower()
    s = re.sub(r"[^\w\s\u4e00-\u9fff-]", "", s)      # 保留字母数字/下划线/中文/连字符
    return re.sub(r"\s+", "-", s)


def _collect_headings(md_text: str) -> tuple[set[str], set[str]]:
    """抽取文件内所有标题锚点 —— 返回 (显式锚点, 标题 slug 集合)。

    显式锚点: `<a name="x">` / `<a id="x">` / `{: #x }` 这类（HTML 内联锚点）
    """
    explicit = set(re.findall(r"""<a\s+[^>]*(?:name|id)\s*=\s*["']([^"']+)["']""", md_text, re.I))
    explicit |= set(re.findall(r"\{:\s*#([\w-]+)\s*\}", md_text))
    slugs: set[str] = set()
    for m in re.finditer(r"^(#{1,6})\s+(.+?)\s*$", md_text, re.M):
        raw = m.group(2)
        raw = re.sub(r"\s*\{:[^}]*\}", "", raw)       # 去掉属性后缀再 slugify
        slugs.add(_slugify(raw))
    return explicit, slugs


def _scan_records(md_text: str, file_rel: str) -> tuple[list[dict[str, Any]], list[dict[str, str]]]:
    """用 markdown-it 解析出所有链接/图片 —— 返回 (记录列表, 不支持的语法列表)。

    markdown-it 把代码块/行内代码解析成独立 token ⇒ 里面的 `[...](...)` 不会变成
    link/image token ⇒ **自动满足"忽略代码块中的链接"**（有测试专门守这条）。
    """
    from markdown_it import MarkdownIt

    md = MarkdownIt("commonmark", {"html": True})
    tokens = md.parse(md_text)
    lines = md_text.splitlines()

    recs: list[dict[str, Any]] = []

    def _raw_source(ln_no: int, needle: str) -> str:
        """取该行原文（给记录用；行号要能被人在编辑器里直接跳过去 ✓）。"""
        if 0 < ln_no <= len(lines):
            return lines[ln_no - 1].strip()[:200]
        return ""

    def _walk(tokens_list: Any, parent_line: int) -> None:
        for tok in tokens_list:
            # ★ 行号: markdown-it 的子 token（link_open/image）**不带 map**,
            #   只有块级 inline token 带。真相是父 inline 的 map[0]+1。
            #   原来统一用 (tok.map or [0,0])[0]+1 ⇒ 子 token 全落成第 1 行 ✗（实测抓到）
            # ★ 顺序很关键: `image` token **自己也带 children**（alt 文本）,
            #   必须先判 link/image 再判 children, 否则图片会被当成容器跳过 ✗（实测抓到）
            if tok.type in ("link_open", "image"):
                href = ""
                if tok.type == "image":
                    href = str((tok.attrs or {}).get("src") or "")
                else:
                    href = str((tok.attrs or {}).get("href") or "")
                ln = parent_line or (int((tok.map or [0, 0])[0]) + 1)
                recs.append({
                    "file": file_rel,
                    "line": ln,
                    "kind": "image" if tok.type == "image" else "link",
                    "raw": href,
                    "text": _raw_source(ln, href),
                })
            elif tok.children:
                # 容器 token（inline/paragraph 等）⇒ 带上它自己的起始行递归
                _start = int((tok.map or [0, 0])[0]) + 1 if tok.map else parent_line
                _walk(tok.children, _start)

    _walk(tokens, 0)

    unsupported: list[dict[str, str]] = []
    for pat, name, why in _UNSUPPORTED_PATTERNS:
        for m in pat.finditer(md_text):
            line = md_text[:m.start()].count("\n") + 1
            unsupported.append({"file": file_rel, "line": str(line),
                                "syntax": name, "raw": m.group(0)[:80], "why": why})
    return recs, unsupported


def _resolve_local(
    root: Path, md_path: Path, target: str,
) -> dict[str, Any]:
    """判定一个本地目标（相对路径或绝对路径）是否有效。

    返回 {"state": PASS|FAIL|INCONCLUSIVE, "why": ..., "resolved": 路径, "anchor": 锚点}
    """
    # 拆出锚点 / 查询串
    raw = target.strip()
    frag = ""
    if "#" in raw:
        raw, frag = raw.split("#", 1)
    raw = raw.split("?", 1)[0]
    frag = urllib.parse.unquote(frag) if frag else ""

    if not raw:      # 纯 "#anchor" ⇒ 同文件锚点
        base = md_path
    else:
        decoded = urllib.parse.unquote(raw)
        cand = Path(decoded)
        base = cand if cand.is_absolute() else (md_path.parent / decoded)

    try:
        base = base.resolve()
    except OSError:
        return {"state": FAIL, "why": f"路径无法解析: {base}", "resolved": str(base),
                "anchor": frag}

    if not base.exists():
        return {"state": FAIL, "why": "目标不存在", "resolved": str(base), "anchor": frag}

    if frag:
        if base.is_dir():
            return {"state": INCONCLUSIVE, "why": "目标是目录, 锚点无法验证",
                    "resolved": str(base), "anchor": frag}
        if base.suffix.lower() not in (".md", ".markdown", ".mdx", ""):
            return {"state": INCONCLUSIVE, "why": f"目标不是 Markdown（{base.suffix}）, 锚点无法验证",
                    "resolved": str(base), "anchor": frag}
        try:
            target_text = base.read_text(encoding="utf-8", errors="replace")
        except OSError as exc:
            return {"state": INCONCLUSIVE, "why": f"目标不可读: {exc}",
                    "resolved": str(base), "anchor": frag}
        explicit, slugs = _collect_headings(target_text)
        if frag in explicit or _slugify(frag) in slugs or frag in slugs:
            return {"state": PASS, "why": "锚点存在", "resolved": str(base), "anchor": frag}
        return {"state": FAIL, "why": f"锚点不存在: #{frag}（该文件有 {len(slugs)} 个标题锚点）",
                "resolved": str(base), "anchor": frag}

    if base.is_dir():
        return {"state": PASS, "why": "目录存在", "resolved": str(base), "anchor": ""}
    return {"state": PASS, "why": "文件存在", "resolved": str(base), "anchor": ""}


def _probe_external(url: str, timeout: float) -> dict[str, Any]:
    """探测外部 URL —— **网络不可达不算链接无效**（判 UNKNOWN 而非 FAIL）。"""
    import urllib.error
    import urllib.request

    req = urllib.request.Request(url, method="HEAD",
                                 headers={"User-Agent": "ai-factory-verifier/1.0"})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:  # noqa: S310 — 只 HEAD
            return {"state": PASS, "status": int(resp.status), "why": f"HTTP {resp.status}"}
    except urllib.error.HTTPError as exc:
        code = int(exc.code)
        if code in (405, 501):        # 服务器不支持 HEAD ⇒ 用 GET 再来一次
            try:
                req2 = urllib.request.Request(url, method="GET",
                                              headers={"User-Agent": "ai-factory-verifier/1.0"})
                with urllib.request.urlopen(req2, timeout=timeout) as resp2:  # noqa: S310
                    return {"state": PASS, "status": int(resp2.status),
                            "why": f"HTTP {resp2.status}"}
            except Exception as exc2:  # noqa: BLE001
                return {"state": UNKNOWN, "status": 0, "why": f"探测失败: {type(exc2).__name__}"}
        if 400 <= code < 500 and code != 408:
            return {"state": FAIL, "status": code, "why": f"HTTP {code}（4xx 视为无效）"}
        return {"state": UNKNOWN, "status": code, "why": f"HTTP {code}（5xx/限流 ⇒ 不可判定）"}
    except Exception as exc:  # noqa: BLE001 — 超时/DNS/网络不可达
        return {"state": UNKNOWN, "status": 0,
                "why": f"网络不可达/超时（{type(exc).__name__}）—— 不算链接无效"}


def check_markdown_links(
    root: Path | str,
    files: list[str] | None = None,
    *,
    check_external: bool = False,
    external_timeout: float = 5.0,
    exclude_dirs: tuple[str, ...] = ("node_modules", ".git", "dist", "build", ".venv",
                                     "venv", "__pycache__"),
    has_network: bool | None = None,
) -> dict[str, Any]:
    """检查 Markdown 链接/引用 —— 返回与 `_run_check` 同形的检查结果。

    `check_external=False`（默认）: 外部 URL **只统计不探测** ⇒ 它们既不算 PASS 也不算 FAIL，
                                   整体结论若只靠它们则降为 UNKNOWN。
    `has_network=False`: 明确告知"当前没有网络" ⇒ 外部链接一律 UNKNOWN（不判 FAIL）。
    """
    base = Path(root)
    if files:
        md_files = [base / f for f in files]
    else:
        md_files = [p for p in base.rglob("*")
                    if p.is_file() and p.suffix.lower() in (".md", ".markdown", ".mdx")
                    and not any(part in exclude_dirs for part in p.parts)]
    md_files = sorted(p for p in md_files if p.is_file())

    if not md_files:
        return {
            "state": UNKNOWN,
            "why": "没有找到可检查的 Markdown 文件（不是通过，是无法判定）",
            "records": [], "unsupported": [], "stats": {},
        }

    records: list[dict[str, Any]] = []
    all_unsupported: list[dict[str, str]] = []
    counts = {"local": 0, "external": 0, "ignored": 0,
              PASS: 0, FAIL: 0, UNKNOWN: 0, INCONCLUSIVE: 0}
    external_probed: list[dict[str, Any]] = []

    for md in md_files:
        try:
            text = md.read_text(encoding="utf-8", errors="replace")
        except OSError as exc:
            records.append({"file": str(md), "line": 0, "kind": "file",
                            "raw": "", "state": INCONCLUSIVE,
                            "why": f"文件不可读: {exc}"})
            continue
        file_rel = str(md.relative_to(base)) if str(md).startswith(str(base)) else str(md)
        found, unsupported = _scan_records(text, file_rel)
        all_unsupported.extend(unsupported)

        for rec in found:
            target = str(rec["raw"] or "").strip()
            if not target:
                continue
            low = target.lower()

            # 纯锚点 / 本地
            #   ★ scheme 判定要认 `data:` / `mailto:` 这类（它们的冒号紧贴内容,
            #     原来的"以 / 或 ./ 开头才算本地"判据会把 data: 误当本地路径 ✗）
            _SCHEME_RE = re.compile(r"^([a-zA-Z][a-zA-Z0-9+.-]*):")
            _m = _SCHEME_RE.match(target)
            scheme = (_m.group(1).lower() if _m else "")
            if scheme and scheme != "file":
                # 带 scheme 的一律走下面的 scheme 分支（不按本地路径解析）
                pass
            else:
                counts["local"] += 1
                if scheme == "file":
                    target = urllib.parse.urlparse(target).path or ""
                verdict = _resolve_local(base, md, target)
                rec.update(state=verdict["state"], why=verdict["why"],
                           resolved=verdict.get("resolved", ""))
                counts[verdict["state"]] = counts.get(verdict["state"], 0) + 1
                records.append(rec)
                continue

            if scheme in _IGNORED_SCHEMES:
                counts["ignored"] += 1
                rec.update(state="IGNORED", why=f"{scheme}: 不检查存在性")
                records.append(rec)
                continue

            if scheme in _EXTERNAL_SCHEMES:
                counts["external"] += 1
                if has_network is False:
                    rec.update(state=UNKNOWN, why="当前环境无网络 ⇒ 外部链接不可判定（不算无效）")
                    counts[UNKNOWN] += 1
                elif not check_external:
                    rec.update(state=UNKNOWN,
                               why="未开启外部探测（check_external=False）⇒ 只统计不判定")
                    counts[UNKNOWN] += 1
                else:
                    v = _probe_external(target, external_timeout)
                    rec.update(state=v["state"], why=v["why"], http_status=v.get("status", 0))
                    counts[v["state"]] = counts.get(v["state"], 0) + 1
                    external_probed.append({**rec})
                records.append(rec)
                continue

            # 其他未知 scheme（如 obsidian://）⇒ 明确标记为不支持，不静默通过
            rec.update(state=INCONCLUSIVE, why=f"不支持的链接 scheme: {scheme}")
            counts[INCONCLUSIVE] += 1
            all_unsupported.append({"file": file_rel, "line": str(rec["line"]),
                                    "syntax": "unknown_scheme", "raw": target[:80],
                                    "why": f"未识别的 scheme {scheme}（不判定）"})
            records.append(rec)

    # ---- 汇总结论
    if counts[FAIL]:
        state = FAIL
        why = f"{counts[FAIL]} 个本地链接/引用无效"
    elif all_unsupported:
        state = INCONCLUSIVE
        why = f"{len(all_unsupported)} 处语法当前检查器不支持（不得静默通过）"
    elif counts[INCONCLUSIVE]:
        state = INCONCLUSIVE
        why = f"{counts[INCONCLUSIVE]} 处目标存在但无法验证"
    elif counts[UNKNOWN]:
        state = UNKNOWN
        why = (f"{counts[UNKNOWN]} 个外部链接未判定"
               + ("（关闭了外部探测）" if not check_external else "（网络不可达/无法判定）"))
    elif counts["local"]:
        state = PASS
        why = f"{counts['local']} 个本地链接/引用全部有效"
    else:
        state = UNKNOWN
        why = "没有可判定的链接"

    return {
        "state": state,
        "why": why,
        "records": records,
        "unsupported": all_unsupported,
        "stats": {**counts, "files": len(md_files),
                  "external_probed": len(external_probed)},
    }
