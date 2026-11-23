"""AI Factory OS — Foundation 诊断服务（F-1 Factory Doctor）。

## 契约

**Doctor = Diagnose，不是 Repair。**

本模块只做**只读检查**，永不：
  · 创建/删除/修改用户数据
  · 自动安装依赖
  · 初始化数据库
  · 启动/停止/重启服务
  · 清理缓存
  · 覆盖任何现有状态

发现问题只**报告**（原因 + 建议操作），不执行修复。

## 只读实现要点

1. **SQLite**：必须用 `mode=ro` URI 打开。普通 `connect()` 在库不存在时会
   **创建文件**，打开 WAL 模式库会生成 `-wal`/`-shm` —— 那是写操作。
2. **目录**：只用 `exists()` / `is_dir()` / `iterdir()`，不用 `mkdir`。
3. **配置**：只解析，不写回。
4. **MCP**：只读注册表，**不启动** Server 探活。
5. **服务**：只读端口/进程，不发请求、不起进程。

## 诊断结果契约（DiagnosticResult）

每个检查项至少包含：
  check_id / category / name / status / severity / message /
  details / remediation / checked_at / duration_ms

status:   PASS / WARN / FAIL / SKIPPED / UNKNOWN
severity: CRITICAL / HIGH / MEDIUM / LOW / INFO

整体摘要由**确定性规则**计算（见 `summarize`），不由任何模型判断。

## 敏感信息

`details` 中禁止出现 api key / token / password / 私钥的真实值。
统一经 `_redact()` 处理。
"""

from __future__ import annotations

import hashlib
import json
import os
import shutil
import sqlite3
import sys
import time
from dataclasses import asdict, dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

# ------------------------------------------------------------------ 常量

PASS, WARN, FAIL, SKIPPED, UNKNOWN = "PASS", "WARN", "FAIL", "SKIPPED", "UNKNOWN"
SEVERITIES = ("CRITICAL", "HIGH", "MEDIUM", "LOW", "INFO")
STATUSES = (PASS, WARN, FAIL, SKIPPED, UNKNOWN)

#: 敏感键名（子串匹配，命中即脱敏）
_SENSITIVE = ("key", "token", "secret", "password", "passwd", "credential",
              "private", "api_key", "apikey", "auth", "cookie", "session")

#: ★ 白名单：键名虽含敏感词，但值是**状态标记**而非密钥本身，不得脱敏。
#:   （实测踩到：key_status 整块被脱敏成 "<redacted>"，诊断信息反而丢了）
_NOT_SECRET_KEYS = ("key_status", "has_key", "key_present", "key_source",
                    "key_required", "keys_missing", "missing_keys")

#: Factory Root 必备目录（由 ensure_dirs 创建的那 5 个）
REQUIRED_SUBDIRS = ("tasks", "agents", "skills", "workflows", "events")

#: 关键配置文件（相对 root）
KEY_CONFIG_FILES = ("providers.json", "models.json")


def _now() -> str:
    return datetime.now(UTC).isoformat()


def _redact(value: Any) -> Any:
    """递归脱敏：敏感键的值一律替换成占位符，绝不返回真实内容。"""
    if isinstance(value, dict):
        out = {}
        for k, v in value.items():
            if isinstance(k, str) and k.lower() in _NOT_SECRET_KEYS:
                out[k] = _redact(v)          # 状态标记：递归处理但不整体替换
                continue
            if isinstance(k, str) and any(s in k.lower() for s in _SENSITIVE):
                # 只暴露"是否设置"，不暴露值本身
                out[k] = "<redacted>" if v else "<empty>"
            else:
                out[k] = _redact(v)
        return out
    if isinstance(value, (list, tuple)):
        return [_redact(v) for v in value]
    if isinstance(value, str) and len(value) > 200:
        return value[:200] + "…(truncated)"
    return value


# ------------------------------------------------------------------ 契约


@dataclass
class DiagnosticResult:
    """单条诊断结果。"""

    check_id: str
    category: str
    name: str
    status: str = UNKNOWN
    severity: str = "INFO"
    message: str = ""
    details: dict[str, Any] = field(default_factory=dict)
    remediation: str = ""
    checked_at: str = field(default_factory=_now)
    duration_ms: float = 0.0

    def __post_init__(self) -> None:
        if self.status not in STATUSES:
            self.status = UNKNOWN
        if self.severity not in SEVERITIES:
            self.severity = "INFO"
        self.details = _redact(self.details)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def summarize(results: list[DiagnosticResult]) -> dict[str, Any]:
    """计算整体摘要 —— **确定性规则**，不含任何 LLM 判断。

    规则（按优先级）：
      1. 任一 CRITICAL/HIGH 的 FAIL  ⇒ overall = FAIL
      2. 任一 FAIL                    ⇒ overall = FAIL
      3. 任一 WARN                    ⇒ overall = WARN
      4. 有 UNKNOWN 且无 FAIL/WARN    ⇒ overall = UNKNOWN（信息不全，不下结论）
      5. 全部 PASS（可含 SKIPPED）    ⇒ overall = PASS
    """
    counts = {
        "total": len(results),
        "passed": sum(1 for r in results if r.status == PASS),
        "warnings": sum(1 for r in results if r.status == WARN),
        "failed": sum(1 for r in results if r.status == FAIL),
        "skipped": sum(1 for r in results if r.status == SKIPPED),
        "unknown": sum(1 for r in results if r.status == UNKNOWN),
    }
    fails = [r for r in results if r.status == FAIL]
    critical_fails = [r for r in fails if r.severity in ("CRITICAL", "HIGH")]

    if critical_fails:
        overall, reason = FAIL, f"{len(critical_fails)} 项严重失败"
    elif fails:
        overall, reason = FAIL, f"{len(fails)} 项失败"
    elif counts["warnings"]:
        overall, reason = WARN, f"{counts['warnings']} 项警告"
    elif counts["unknown"]:
        overall, reason = UNKNOWN, f"{counts['unknown']} 项无法检查"
    else:
        overall, reason = PASS, "全部通过"

    return {**counts, "overall_status": overall, "reason": reason}


def exit_code(summary: dict[str, Any]) -> int:
    """CLI 退出码契约。

    0 = 全部正常（可含 SKIPPED）
    1 = 存在警告（无失败）
    2 = 存在失败
    3 = 诊断本身无法完成（例如结果为空）
    """
    overall = summary.get("overall_status")
    if overall == PASS:
        return 0
    if overall == WARN:
        return 1
    if overall == FAIL:
        return 2
    return 3


# ------------------------------------------------------------------ 执行器


class Doctor:
    """只读诊断执行器。"""

    def __init__(self, root: Path | str | None = None) -> None:
        self.root = Path(root) if root is not None else Path.home() / ".factory"
        self.results: list[DiagnosticResult] = []

    # -- 内部：统一记录 --
    def _add(self, check_id: str, category: str, name: str, status: str,
             severity: str, message: str, *, details: dict | None = None,
             remediation: str = "", started: float | None = None) -> None:
        dur = (time.perf_counter() - started) * 1000 if started else 0.0
        self.results.append(DiagnosticResult(
            check_id=check_id, category=category, name=name,
            status=status, severity=severity, message=message,
            details=details or {}, remediation=remediation, duration_ms=round(dur, 2),
        ))

    def _guard(self, check_id: str, category: str, name: str, fn) -> None:
        """执行单项检查；检查自身抛错 ⇒ FAIL（诊断失败也是诊断结果）。"""
        t0 = time.perf_counter()
        try:
            fn(t0)
        except Exception as exc:  # noqa: BLE001 — 诊断器自身异常必须如实报告
            self._add(check_id, category, name, FAIL, "MEDIUM",
                      f"检查执行异常: {type(exc).__name__}: {exc}",
                      remediation="这是 Doctor 自身缺陷，请报告",
                      started=t0)

    # ============================================================ F1-01 运行环境
    def check_runtime(self) -> None:
        cat = "F1-01 运行环境"

        def _python(t0: float) -> None:
            v = sys.version_info
            ok = v >= (3, 12)
            self._add("F1-01-01", cat, "Python 版本",
                      PASS if ok else FAIL, "CRITICAL" if not ok else "INFO",
                      f"{v.major}.{v.minor}.{v.micro}" + ("" if ok else "（需要 ≥3.12）"),
                      details={"required": ">=3.12", "version": f"{v.major}.{v.minor}.{v.micro}"},
                      remediation="" if ok else "升级 Python 到 3.12+",
                      started=t0)
        self._guard("F1-01-01", cat, "Python 版本", _python)

        def _interp(t0: float) -> None:
            self._add("F1-01-02", cat, "解释器路径",
                      PASS, "INFO", sys.executable,
                      details={"executable": sys.executable, "prefix": sys.prefix},
                      started=t0)
        self._guard("F1-01-02", cat, "解释器路径", _interp)

        def _venv(t0: float) -> None:
            in_venv = sys.prefix != getattr(sys, "base_prefix", sys.prefix)
            self._add("F1-01-03", cat, "虚拟环境",
                      PASS if in_venv else WARN, "LOW" if not in_venv else "INFO",
                      "在虚拟环境中" if in_venv else "未在虚拟环境中运行",
                      details={"prefix": sys.prefix,
                               "base_prefix": getattr(sys, "base_prefix", "")},
                      remediation="" if in_venv else "建议在 venv 中运行（不影响诊断）",
                      started=t0)
        self._guard("F1-01-03", cat, "虚拟环境", _venv)

        def _pkg_ver(t0: float) -> None:
            try:
                from importlib.metadata import version
                ver = version("ai-software-factory")
                self._add("F1-01-04", cat, "安装版本",
                          PASS, "INFO", f"v{ver}",
                          details={"version": ver}, started=t0)
            except Exception as exc:  # noqa: BLE001
                self._add("F1-01-04", cat, "安装版本",
                          FAIL, "HIGH",
                          f"版本元数据不可读: {type(exc).__name__}",
                          remediation="重装: bash scripts/install.sh",
                          started=t0)
        self._guard("F1-01-04", cat, "安装版本", _pkg_ver)

        def _deps(t0: float) -> None:
            # 只检查可 import，不安装
            required = ("pydantic", "yaml", "fastapi", "uvicorn")
            missing = []
            for mod in required:
                try:
                    __import__(mod)
                except Exception:  # noqa: BLE001
                    missing.append(mod)
            self._add("F1-01-05", cat, "必要依赖",
                      PASS if not missing else FAIL,
                      "HIGH" if missing else "INFO",
                      "齐全" if not missing else f"缺失: {', '.join(missing)}",
                      details={"required": list(required), "missing": missing},
                      remediation="" if not missing
                      else f"pip install {' '.join(missing)}",
                      started=t0)
        self._guard("F1-01-05", cat, "必要依赖", _deps)

    # ============================================================ F1-02 Factory Root
    def check_root(self) -> None:
        cat = "F1-02 Factory Root"

        def _exists(t0: float) -> None:
            exists = self.root.exists()
            self._add("F1-02-01", cat, "Root 存在",
                      PASS if exists else FAIL,
                      "CRITICAL" if not exists else "INFO",
                      str(self.root) + ("" if exists else " —— 不存在"),
                      details={"root": str(self.root), "exists": exists},
                      remediation="" if exists else "运行 `factory init` 创建骨架",
                      started=t0)
        self._guard("F1-02-01", cat, "Root 存在", _exists)

        if not self.root.exists():
            # 后续检查依赖 root 存在；不创建、不继续
            self._add("F1-02-02", cat, "目录结构", SKIPPED, "INFO",
                      "Root 不存在，跳过", remediation="先修复 Root")
            self._add("F1-02-03", cat, "可读写性", SKIPPED, "INFO",
                      "Root 不存在，跳过")
            return

        def _isdir(t0: float) -> None:
            if not self.root.is_dir():
                self._add("F1-02-01b", cat, "Root 是目录", FAIL, "CRITICAL",
                          "Root 路径存在但不是目录", started=t0)
                return
        self._guard("F1-02-01b", cat, "Root 是目录", _isdir)

        def _dirs(t0: float) -> None:
            missing = [d for d in REQUIRED_SUBDIRS if not (self.root / d).is_dir()]
            self._add("F1-02-02", cat, "目录结构",
                      PASS if not missing else WARN,
                      "MEDIUM" if missing else "INFO",
                      "齐全" if not missing else f"缺失 {len(missing)} 个: {', '.join(missing)}",
                      details={"required": list(REQUIRED_SUBDIRS), "missing": missing},
                      remediation="" if not missing else "运行 `factory init`（幂等，不会删数据）",
                      started=t0)
        self._guard("F1-02-02", cat, "目录结构", _dirs)

        def _perm(t0: float) -> None:
            r = os.access(self.root, os.R_OK)
            w = os.access(self.root, os.W_OK)
            mode = oct(self.root.stat().st_mode & 0o777)
            st = PASS if (r and w) else (WARN if r else FAIL)
            self._add("F1-02-03", cat, "可读写性", st,
                      "HIGH" if not r else ("MEDIUM" if not w else "INFO"),
                      f"读={'✓' if r else '✗'} 写={'✓' if w else '✗'} 权限={mode}",
                      details={"readable": r, "writable": w, "mode": mode},
                      remediation="" if (r and w) else "检查目录权限",
                      started=t0)
        self._guard("F1-02-03", cat, "可读写性", _perm)

        def _symlink(t0: float) -> None:
            is_link = self.root.is_symlink()
            real = self.root.resolve()
            self._add("F1-02-04", cat, "软链接逃逸",
                      WARN if is_link else PASS,
                      "LOW" if is_link else "INFO",
                      f"Root 是软链接 → {real}" if is_link else "非软链接",
                      details={"is_symlink": is_link, "resolved": str(real)},
                      remediation="" if not is_link else "确认软链接目标可信",
                      started=t0)
        self._guard("F1-02-04", cat, "软链接逃逸", _symlink)

    # ============================================================ F1-03 配置
    def check_config(self) -> None:
        cat = "F1-03 配置"

        if not self.root.exists():
            self._add("F1-03-00", cat, "配置文件", SKIPPED, "INFO",
                      "Root 不存在，跳过")
            return

        for fname in KEY_CONFIG_FILES:
            cid = f"F1-03-{KEY_CONFIG_FILES.index(fname) + 1:02d}"

            def _cfg(t0: float, fname=fname, cid=cid) -> None:
                p = self.root / fname
                if not p.exists():
                    # models.json 缺失不一定致命（可按 providers.json 推断）
                    sev = "MEDIUM" if fname == "providers.json" else "LOW"
                    self._add(cid, cat, fname, WARN, sev,
                              "不存在",
                              details={"path": str(p), "exists": False},
                              remediation=("`factory provider add` 创建"
                                           if fname == "providers.json"
                                           else "可选文件，缺失不影响基础运行"),
                              started=t0)
                    return
                try:
                    data = json.loads(p.read_text(encoding="utf-8"))
                    n = len(data) if isinstance(data, (dict, list)) else 1
                    self._add(cid, cat, fname, PASS, "INFO",
                              f"可解析（{n} 个顶层项）",
                              details={"path": str(p), "size": p.stat().st_size,
                                       "top_level": n},
                              started=t0)
                except json.JSONDecodeError as exc:
                    self._add(cid, cat, fname, FAIL, "HIGH",
                              f"JSON 损坏: 第 {exc.lineno} 行 {exc.msg}",
                              details={"path": str(p)},
                              remediation="修复或从备份恢复该文件",
                              started=t0)
            self._guard(cid, cat, fname, _cfg)

        def _perm(t0: float) -> None:
            # .env 与 provider 配置不应全局可读
            risky = []
            for fname in (".env", "providers.json"):
                p = self.root / fname
                if not p.exists():
                    continue
                mode = p.stat().st_mode & 0o777
                if mode & 0o077:
                    risky.append({"file": fname, "mode": oct(mode)})
            self._add("F1-03-10", cat, "配置文件权限",
                      WARN if risky else PASS, "LOW" if risky else "INFO",
                      f"{len(risky)} 个文件对组/其他用户可读" if risky else "权限正常",
                      details={"risky": risky},
                      remediation="" if not risky else "chmod 600 这些文件",
                      started=t0)
        self._guard("F1-03-10", cat, "配置文件权限", _perm)

        self._check_providers(cat)

    def _check_providers(self, cat: str) -> None:
        """Provider 有效性（沿用原 doctor 语义，不输出密钥）。"""

        def _prov(t0: float) -> None:
            p = self.root / "providers.json"
            if not p.exists():
                self._add("F1-07-01", cat, "Provider 配置", SKIPPED, "INFO",
                          "providers.json 不存在", started=t0)
                return
            data = json.loads(p.read_text(encoding="utf-8"))
            provs = data.get("providers") or {}
            if not isinstance(provs, dict):
                self._add("F1-07-01", cat, "Provider 配置", FAIL, "HIGH",
                          "providers 字段结构非法", started=t0)
                return
            enabled = [k for k, v in provs.items()
                       if not isinstance(v, dict) or v.get("enabled", True)]
            # 只报"是否设置"，绝不输出 key 值
            key_status = {}
            for pid, cfg in provs.items():
                if not isinstance(cfg, dict):
                    continue
                ref = str(cfg.get("api_key_ref") or "")
                name = ref[4:] if ref.startswith("env:") else ""
                if not name:
                    key_status[pid] = "no_ref"
                    continue
                key_status[pid] = "set" if (os.environ.get(name)
                                            or self._env_file_has(name)) else "missing"
            missing_keys = [k for k, v in key_status.items() if v == "missing"]
            self._add("F1-07-01", cat, "Provider 配置",
                      PASS if enabled and not missing_keys else WARN,
                      "MEDIUM" if (not enabled or missing_keys) else "INFO",
                      f"{len(provs)} 个 provider，{len(enabled)} 个启用"
                      + (f"，{len(missing_keys)} 个缺 key" if missing_keys else ""),
                      details={"total": len(provs), "enabled": len(enabled),
                               "key_status": key_status},
                      remediation="" if (enabled and not missing_keys)
                      else "导出缺少的环境变量 或 `factory provider add`",
                      started=t0)
        self._guard("F1-07-01", cat, "Provider 配置", _prov)

    def _env_file_has(self, name: str) -> bool:
        """只读判断 .env 中是否设置了某个键（不返回其值）。"""
        p = self.root / ".env"
        if not p.exists():
            return False
        try:
            for line in p.read_text(encoding="utf-8").splitlines():
                line = line.strip()
                if line.startswith("#") or "=" not in line:
                    continue
                k, _, v = line.partition("=")
                if k.strip() == name and v.strip():
                    return True
        except Exception:  # noqa: BLE001
            return False
        return False

    # ============================================================ F1-04 数据
    def check_data(self) -> None:
        cat = "F1-04 数据完整性"

        if not self.root.exists():
            self._add("F1-04-00", cat, "数据库", SKIPPED, "INFO",
                      "Root 不存在，跳过")
            return

        db = self.root / "factory.db"

        def _exists(t0: float) -> None:
            self._add("F1-04-01", cat, "数据库存在",
                      PASS if db.exists() else WARN,
                      "MEDIUM" if not db.exists() else "INFO",
                      str(db) + ("" if db.exists() else " —— 不存在"),
                      details={"path": str(db), "exists": db.exists()},
                      remediation="" if db.exists() else "运行 `factory init` 创建",
                      started=t0)
        self._guard("F1-04-01", cat, "数据库存在", _exists)

        if not db.exists():
            return

        def _ro(t0: float) -> None:
            """★ 真正只读：mode=ro URI + 前后快照比对，证明零副作用。"""
            before = _snapshot(db)
            try:
                conn = sqlite3.connect(f"file:{db.resolve()}?mode=ro", uri=True)
                try:
                    integrity = conn.execute("PRAGMA integrity_check").fetchone()
                    tables = [r[0] for r in conn.execute(
                        "SELECT name FROM sqlite_master WHERE type='table' "
                        "ORDER BY name").fetchall()]
                finally:
                    conn.close()
            except sqlite3.DatabaseError as exc:
                # ★ 文件不是合法 SQLite / 结构损坏 —— 这是**结论**，不是 Doctor 异常
                after = _snapshot(db)
                self._add("F1-04-02", cat, "数据库可读", FAIL, "CRITICAL",
                          f"数据库损坏: {exc}",
                          details={"path": str(db), "error": str(exc),
                                   "readonly_unchanged": before == after},
                          remediation="该文件不是有效的 SQLite 数据库；"
                                      "从备份恢复，或确认路径是否正确",
                          started=t0)
                self._add("F1-04-03", cat, "只读性自证",
                          PASS if before == after else FAIL,
                          "INFO" if before == after else "CRITICAL",
                          "诊断前后文件未变" if before == after else "**诊断修改了文件**",
                          details={"before": before, "after": after,
                                   "wal_shm": _wal_shm(db)},
                          started=t0)
                return
            after = _snapshot(db)

            ok_integrity = bool(integrity and integrity[0] == "ok")
            unchanged = before == after

            self._add("F1-04-02", cat, "数据库可读",
                      PASS if ok_integrity else FAIL,
                      "CRITICAL" if not ok_integrity else "INFO",
                      f"integrity={integrity[0] if integrity else 'unknown'}，"
                      f"{len(tables)} 张表",
                      details={"integrity": integrity[0] if integrity else None,
                               "tables": tables, "readonly_unchanged": unchanged},
                      remediation="" if ok_integrity else "数据库损坏，需从备份恢复",
                      started=t0)

            # 只读性自证：若前后不一致就是 Doctor 自身违规
            self._add("F1-04-03", cat, "只读性自证",
                      PASS if unchanged else FAIL,
                      "CRITICAL" if not unchanged else "INFO",
                      "诊断前后文件未变" if unchanged else "**诊断修改了文件**",
                      details={"before": before, "after": after,
                               "wal_shm": _wal_shm(db)},
                      remediation="" if unchanged else "Doctor 存在写副作用，须修复",
                      started=t0)
        self._guard("F1-04-02", cat, "数据库可读", _ro)

        def _json_store(t0: float) -> None:
            broken = []
            checked = 0
            for sub in ("tasks", "agents", "skills", "workflows"):
                d = self.root / sub
                if not d.is_dir():
                    continue
                for f in d.glob("*.json"):
                    checked += 1
                    try:
                        json.loads(f.read_text(encoding="utf-8"))
                    except Exception as exc:  # noqa: BLE001
                        broken.append({"file": str(f.relative_to(self.root)),
                                       "error": type(exc).__name__})
            self._add("F1-04-04", cat, "JSON Store",
                      PASS if not broken else FAIL,
                      "HIGH" if broken else "INFO",
                      f"{checked} 个文件"
                      + (f"，{len(broken)} 个损坏" if broken else "，全部可解析"),
                      details={"checked": checked, "broken": broken[:10]},
                      remediation="" if not broken else "修复或恢复损坏的 JSON 文件",
                      started=t0)
        self._guard("F1-04-04", cat, "JSON Store", _json_store)

    # ============================================================ F1-05 外部依赖
    def check_external(self) -> None:
        cat = "F1-05 外部依赖"

        # (check_id, 命令, 分类, 说明)
        tools = [
            ("F1-05-01", "git", "REQUIRED", "Git（版本控制/项目分析）"),
            ("F1-05-02", "node", "OPTIONAL", "Node.js（MCP Server 需要）"),
            ("F1-05-03", "npm", "OPTIONAL", "npm（MCP Server 安装需要）"),
        ]
        for cid, cmd, req, desc in tools:
            def _tool(t0: float, cmd=cmd, req=req, desc=desc, cid=cid) -> None:
                path = shutil.which(cmd)
                if path:
                    self._add(cid, cat, desc, PASS, "INFO", f"已安装: {path}",
                              details={"command": cmd, "path": path,
                                       "requirement": req},
                              started=t0)
                else:
                    # OPTIONAL 缺失不算故障
                    sev = "MEDIUM" if req == "REQUIRED" else "LOW"
                    st = WARN if req == "REQUIRED" else SKIPPED
                    self._add(cid, cat, desc, st, sev,
                              "未找到" + ("（必需）" if req == "REQUIRED"
                                          else "（可选，仅部分功能需要）"),
                              details={"command": cmd, "path": None,
                                       "requirement": req},
                              remediation="" if req != "REQUIRED"
                              else f"安装 {cmd}",
                              started=t0)
            self._guard(cid, cat, desc, _tool)

    # ============================================================ F1-06 服务
    def check_service(self, port: int = 8011) -> None:
        cat = "F1-06 运行服务"

        def _port(t0: float) -> None:
            """只探测端口是否被监听，**不**认定是 Factory 自身。"""
            listening = _port_listening(port)
            self._add("F1-06-01", cat, f"端口 {port}",
                      PASS, "INFO",
                      "已监听" if listening else "未监听",
                      details={"port": port, "listening": listening,
                               "note": "端口监听不代表是 Factory 进程"},
                      started=t0)
        self._guard("F1-06-01", cat, f"端口 {port}", _port)

        def _procs(t0: float) -> None:
            pids = _factory_processes()
            self._add("F1-06-02", cat, "Factory 进程",
                      PASS, "INFO",
                      f"{len(pids)} 个" if pids else "未发现",
                      details={"pids": pids[:10], "count": len(pids)},
                      remediation="" if pids else "服务未运行（用 `factory start --serve` 启动）",
                      started=t0)
        self._guard("F1-06-02", cat, "Factory 进程", _procs)

    # ============================================================ F1-07 Plugin / MCP
    def check_plugins(self) -> None:
        cat = "F1-07 Plugin / MCP"

        def _kernel(t0: float) -> None:
            """只读注册表；写入性 bootstrap **不**调用。"""
            reg = self.root / "ops" / "plugins" / "plugins.json"
            if not reg.exists():
                self._add("F1-07-02", cat, "Plugin Kernel",
                          SKIPPED, "INFO", "插件注册表不存在（未注册任何插件）",
                          details={"path": str(reg)}, started=t0)
                return
            data = json.loads(reg.read_text(encoding="utf-8"))
            recs = data if isinstance(data, list) else data.get("plugins", [])
            by_status: dict[str, int] = {}
            for r in recs:
                if isinstance(r, dict):
                    s = str(r.get("status") or "UNKNOWN")
                    by_status[s] = by_status.get(s, 0) + 1
            self._add("F1-07-02", cat, "Plugin Kernel",
                      PASS, "INFO",
                      f"{len(recs)} 个插件",
                      details={"count": len(recs), "by_status": by_status},
                      started=t0)
        self._guard("F1-07-02", cat, "Plugin Kernel", _kernel)

        def _mcp(t0: float) -> None:
            """只读 MCP 安装记录；**不**启动 Server 探活。"""
            from ai_factory_os.infrastructure.plugins import mcp_installer as MI

            res = MI.list_installations(self.root, actor="doctor")
            items = res.get("items") if isinstance(res, dict) else None
            if not items:
                self._add("F1-07-03", cat, "MCP Server",
                          SKIPPED, "INFO", "未安装任何 MCP Server",
                          started=t0)
                return
            states: dict[str, int] = {}
            for it in items:
                s = str(it.get("status") or "UNKNOWN")
                states[s] = states.get(s, 0) + 1
            self._add("F1-07-03", cat, "MCP Server",
                      PASS, "INFO", f"{len(items)} 个已安装",
                      details={"count": len(items), "by_status": states,
                               "note": "仅注册状态；未启动 Server 探活"},
                      started=t0)
        self._guard("F1-07-03", cat, "MCP Server", _mcp)

    # ============================================================ 运行
    def run(self, *, categories: list[str] | None = None,
            port: int = 8011) -> dict[str, Any]:
        """执行全部（或指定类别）检查，返回统一诊断报告。"""
        self.results = []
        suite = [
            ("F1-01", self.check_runtime),
            ("F1-02", self.check_root),
            ("F1-03", self.check_config),
            ("F1-04", self.check_data),
            ("F1-05", self.check_external),
            ("F1-06", lambda: self.check_service(port=port)),
            ("F1-07", self.check_plugins),
        ]
        for key, fn in suite:
            if categories and key not in categories:
                continue
            fn()

        summary = summarize(self.results)
        return {
            "root": str(self.root),
            "generated_at": _now(),
            "readonly": True,
            "results": [r.to_dict() for r in self.results],
            "summary": summary,
            "exit_code": exit_code(summary),
        }


# ------------------------------------------------------------------ 工具函数


def _snapshot(db: Path) -> dict[str, Any]:
    """数据库文件 + 同名 -wal/-shm 的完整快照（用于只读性证明）。"""
    def _one(p: Path) -> dict | None:
        if not p.exists():
            return None
        st = p.stat()
        return {
            "sha256": hashlib.sha256(p.read_bytes()).hexdigest()[:16],
            "mtime_ns": st.st_mtime_ns,
            "size": st.st_size,
        }
    return {"db": _one(db),
            "wal": _one(Path(str(db) + "-wal")),
            "shm": _one(Path(str(db) + "-shm"))}


def _wal_shm(db: Path) -> list[str]:
    out = []
    for suf in ("-wal", "-shm"):
        p = Path(str(db) + suf)
        if p.exists():
            out.append(f"{p.name} ({p.stat().st_size} B)")
    return out


def _port_listening(port: int) -> bool:
    """只探测 TCP 端口是否被监听（不发业务请求）。"""
    import socket

    s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    s.settimeout(0.3)
    try:
        return s.connect_ex(("127.0.0.1", port)) == 0
    except OSError:
        return False
    finally:
        s.close()


def _factory_processes() -> list[int]:
    """扫描 /proc 找 factory 服务进程（只读，不杀）。"""
    pids: list[int] = []
    proc = Path("/proc")
    if not proc.is_dir():
        return pids
    for d in proc.iterdir():
        if not d.name.isdigit():
            continue
        try:
            cmd = (d / "cmdline").read_bytes().replace(b"\x00", b" ").decode(
                errors="ignore")
        except Exception:  # noqa: BLE001
            continue
        # 只认形如 "factory ... start --serve" 或 "uvicorn" 且带 factory 特征
        if "factory" in cmd and ("start" in cmd or "serve" in cmd):
            pids.append(int(d.name))
    return pids
