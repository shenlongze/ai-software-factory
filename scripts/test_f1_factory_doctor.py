"""F-1 专项：Factory Doctor 只读诊断。

## 契约

Doctor = Diagnose，**不是 Repair**。
只检查、不修改；发现问题只报告，不执行修复。

## 只读性

最关键的一条：诊断前后**所有文件**（SHA256 / mtime / size / 数量）必须完全不变，
且不得产生 SQLite 的 `-wal` / `-shm`。

本测试对每个场景都做前后快照比对，**不依赖 mock**。
"""

from __future__ import annotations

import hashlib
import json
import os
import sqlite3
import sys
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT))
sys.path.insert(0, str(REPO_ROOT / "src"))

from ai_factory_os.services.foundation.diagnose import (
    FAIL,
    PASS,
    SKIPPED,
    UNKNOWN,
    WARN,
    DiagnosticResult,
    Doctor,
    exit_code,
    summarize,
)


def _snap(root: Path) -> dict:
    """完整快照：所有文件的 sha/mtime/size + 目录清单。"""
    files = {}
    dirs = []
    for p in sorted(root.rglob("*")):
        if p.is_file():
            st = p.stat()
            files[str(p.relative_to(root))] = (
                hashlib.sha256(p.read_bytes()).hexdigest()[:16],
                st.st_mtime_ns, st.st_size,
            )
        elif p.is_dir():
            dirs.append(str(p.relative_to(root)))
    return {"files": files, "dirs": sorted(dirs)}


def _by_id(report: dict, cid: str) -> dict:
    return next(r for r in report["results"] if r["check_id"] == cid)


def _healthy_root(tmp: Path) -> Path:
    """构造一个健康的 Root（含 db、配置、5 个目录）。"""
    root = tmp / "root"
    for d in ("tasks", "agents", "skills", "workflows", "events"):
        (root / d).mkdir(parents=True, exist_ok=True)
    db = root / "factory.db"
    conn = sqlite3.connect(db)
    conn.execute("CREATE TABLE events (seq INTEGER PRIMARY KEY, kind TEXT)")
    conn.execute("INSERT INTO events (kind) VALUES ('x')")
    conn.commit()
    conn.close()
    (root / "providers.json").write_text(json.dumps({
        "providers": {"p1": {"enabled": True, "api_key_ref": "env:F1_TEST_KEY",
                             "base_url": "https://x", "models": ["m"]}},
    }), encoding="utf-8")
    (root / "models.json").write_text(json.dumps({"m": {"id": "m"}}),
                                      encoding="utf-8")
    return root


# ============================================================ 契约：结果结构


def test_result_has_all_required_fields(tmp_path: Path) -> None:
    rep = Doctor(_healthy_root(tmp_path)).run()
    r = rep["results"][0]
    for key in ("check_id", "category", "name", "status", "severity",
                "message", "details", "remediation", "checked_at",
                "duration_ms"):
        assert key in r, f"缺字段 {key}"


def test_status_and_severity_vocab() -> None:
    r = DiagnosticResult(check_id="x", category="c", name="n",
                         status="BOGUS", severity="BOGUS")
    assert r.status == UNKNOWN          # 非法值归一为 UNKNOWN
    assert r.severity == "INFO"


# ============================================================ 摘要规则（确定性）


def _mk(status: str, sev: str = "INFO") -> DiagnosticResult:
    return DiagnosticResult(check_id="x", category="c", name="n",
                            status=status, severity=sev)


def test_summary_all_pass() -> None:
    s = summarize([_mk(PASS), _mk(SKIPPED)])
    assert s["overall_status"] == PASS
    assert s["skipped"] == 1


def test_summary_warn() -> None:
    s = summarize([_mk(PASS), _mk(WARN)])
    assert s["overall_status"] == WARN


def test_summary_fail() -> None:
    s = summarize([_mk(PASS), _mk(FAIL, "LOW")])
    assert s["overall_status"] == FAIL


def test_summary_fail_beats_warn() -> None:
    s = summarize([_mk(WARN), _mk(FAIL, "MEDIUM")])
    assert s["overall_status"] == FAIL


def test_summary_unknown_only_when_no_harder_signal() -> None:
    s = summarize([_mk(PASS), _mk(UNKNOWN)])
    assert s["overall_status"] == UNKNOWN
    s2 = summarize([_mk(UNKNOWN), _mk(WARN)])
    assert s2["overall_status"] == WARN, "WARN 应压过 UNKNOWN"


def test_summary_counts_consistent() -> None:
    items = [_mk(PASS), _mk(PASS), _mk(WARN), _mk(FAIL), _mk(SKIPPED), _mk(UNKNOWN)]
    s = summarize(items)
    assert s["total"] == 6
    assert s["passed"] == 2 and s["warnings"] == 1 and s["failed"] == 1
    assert s["skipped"] == 1 and s["unknown"] == 1
    assert s["total"] == (s["passed"] + s["warnings"] + s["failed"]
                          + s["skipped"] + s["unknown"])


def test_exit_codes() -> None:
    assert exit_code({"overall_status": PASS}) == 0
    assert exit_code({"overall_status": WARN}) == 1
    assert exit_code({"overall_status": FAIL}) == 2
    assert exit_code({"overall_status": UNKNOWN}) == 3
    assert exit_code({}) == 3


# ============================================================ 场景 1：健康环境


def test_healthy_root_passes_core_checks(tmp_path: Path) -> None:
    root = _healthy_root(tmp_path)
    rep = Doctor(root).run()
    assert _by_id(rep, "F1-02-01")["status"] == PASS, "Root 存在"
    assert _by_id(rep, "F1-02-02")["status"] == PASS, "目录齐全"
    assert _by_id(rep, "F1-04-02")["status"] == PASS, "数据库可读"
    assert _by_id(rep, "F1-04-04")["status"] == PASS, "JSON Store"
    assert rep["readonly"] is True


# ============================================================ 场景 2-6：Root 故障


def test_missing_root_fails(tmp_path: Path) -> None:
    root = tmp_path / "nope"
    rep = Doctor(root).run()
    assert _by_id(rep, "F1-02-01")["status"] == FAIL
    assert _by_id(rep, "F1-02-01")["severity"] == "CRITICAL"
    assert rep["summary"]["overall_status"] == FAIL
    assert not root.exists(), "★ 诊断不得创建 Root"


def test_missing_subdirs_warns(tmp_path: Path) -> None:
    root = tmp_path / "root"
    root.mkdir()
    rep = Doctor(root).run()
    d = _by_id(rep, "F1-02-02")
    assert d["status"] == WARN
    assert len(d["details"]["missing"]) == 5
    # ★ 不得创建缺失目录
    assert sorted(p.name for p in root.iterdir()) == []


def test_unreadable_root(tmp_path: Path) -> None:
    """权限 0300（可执行不可读）应被识别。"""
    root = _healthy_root(tmp_path)
    os.chmod(root, 0o300)
    try:
        rep = Doctor(root).run()
        d = _by_id(rep, "F1-02-03")
        assert d["status"] in (WARN, FAIL), d
    finally:
        os.chmod(root, 0o700)


# ============================================================ 场景 7-9：配置


def test_missing_config_warns(tmp_path: Path) -> None:
    root = tmp_path / "root"
    for d in ("tasks", "agents", "skills", "workflows", "events"):
        (root / d).mkdir(parents=True)
    rep = Doctor(root).run()
    assert _by_id(rep, "F1-03-01")["status"] == WARN   # providers.json
    assert _by_id(rep, "F1-03-02")["status"] == WARN   # models.json


def test_corrupt_json_fails(tmp_path: Path) -> None:
    root = _healthy_root(tmp_path)
    (root / "providers.json").write_text("{not json", encoding="utf-8")
    rep = Doctor(root).run()
    d = _by_id(rep, "F1-03-01")
    assert d["status"] == FAIL
    assert "JSON" in d["message"]


def test_provider_missing_key_warns(tmp_path: Path) -> None:
    root = _healthy_root(tmp_path)
    rep = Doctor(root).run()
    d = _by_id(rep, "F1-07-01")
    assert d["status"] == WARN
    assert "缺 key" in d["message"]


def test_insecure_config_permissions_warn(tmp_path: Path) -> None:
    root = _healthy_root(tmp_path)
    (root / ".env").write_text("F1_TEST_KEY=abc\n", encoding="utf-8")
    os.chmod(root / ".env", 0o644)
    rep = Doctor(root).run()
    assert _by_id(rep, "F1-03-10")["status"] == WARN


# ============================================================ 场景 10-11：数据


def test_missing_db_warns(tmp_path: Path) -> None:
    root = tmp_path / "root"
    for d in ("tasks", "agents", "skills", "workflows", "events"):
        (root / d).mkdir(parents=True)
    rep = Doctor(root).run()
    assert _by_id(rep, "F1-04-01")["status"] == WARN


def test_corrupt_db_fails_clearly(tmp_path: Path) -> None:
    root = _healthy_root(tmp_path)
    (root / "factory.db").write_bytes(b"NOT A SQLITE FILE" * 20)
    rep = Doctor(root).run()
    d = _by_id(rep, "F1-04-02")
    assert d["status"] == FAIL
    assert d["severity"] == "CRITICAL"
    assert "损坏" in d["message"]


def test_corrupt_json_store_fails(tmp_path: Path) -> None:
    root = _healthy_root(tmp_path)
    (root / "tasks" / "bad.json").write_text("{broken", encoding="utf-8")
    rep = Doctor(root).run()
    d = _by_id(rep, "F1-04-04")
    assert d["status"] == FAIL
    assert d["details"]["checked"] >= 1


# ============================================================ 场景 12：只读性（核心）


@pytest.mark.parametrize("scenario", [
    "healthy", "no_db", "corrupt_db", "corrupt_json", "missing_dirs",
])
def test_diagnose_is_readonly(tmp_path: Path, scenario: str) -> None:
    """★ 核心：任何场景下诊断都不得改变任何文件，也不得新增 WAL/SHM。"""
    root = _healthy_root(tmp_path)
    if scenario == "no_db":
        (root / "factory.db").unlink()
    elif scenario == "corrupt_db":
        (root / "factory.db").write_bytes(b"garbage" * 10)
    elif scenario == "corrupt_json":
        (root / "providers.json").write_text("{bad", encoding="utf-8")
    elif scenario == "missing_dirs":
        for d in ("tasks", "agents", "skills"):
            (root / d).rmdir()

    before = _snap(root)
    rep = Doctor(root).run()
    after = _snap(root)

    assert after == before, "★ 诊断改变了文件系统"
    assert rep["readonly"] is True
    # 明确不得产生 WAL/SHM
    assert not (root / "factory.db-wal").exists()
    assert not (root / "factory.db-shm").exists()


def test_readonly_check_self_proves(tmp_path: Path) -> None:
    """F1-04-03 是 Doctor 自证项：前后快照一致即为 PASS。"""
    root = _healthy_root(tmp_path)
    rep = Doctor(root).run()
    d = _by_id(rep, "F1-04-03")
    assert d["status"] == PASS
    assert d["details"]["before"] == d["details"]["after"]


def test_diagnose_on_missing_root_creates_nothing(tmp_path: Path) -> None:
    target = tmp_path / "will-not-exist"
    Doctor(target).run()
    assert not target.exists()


# ============================================================ 场景 13：外部依赖


def test_external_deps_check_present_or_skip(tmp_path: Path) -> None:
    rep = Doctor(_healthy_root(tmp_path)).run()
    ids = {r["check_id"] for r in rep["results"]}
    assert {"F1-05-01", "F1-05-02", "F1-05-03"} <= ids
    # OPTIONAL 缺失必须是 SKIPPED，不能是 FAIL
    node = _by_id(rep, "F1-05-02")
    assert node["status"] in (PASS, SKIPPED)


def test_optional_dep_not_treated_as_failure() -> None:
    """约定：npm 缺失 → SKIPPED + LOW，绝不是 FAIL。"""
    d = Doctor(Path("/nonexistent-xyz"))
    d.check_external()
    npm = next(r for r in d.results if r.check_id == "F1-05-03")
    assert npm.status in (PASS, SKIPPED)
    assert npm.status != FAIL


# ============================================================ 场景 14-16：服务


def test_service_checks_do_not_start_anything(tmp_path: Path) -> None:
    root = _healthy_root(tmp_path)
    before = _snap(root)
    rep = Doctor(root).run(port=59999)
    assert _by_id(rep, "F1-06-01")["details"]["listening"] is False
    assert _snap(root) == before


def test_port_check_does_not_claim_ownership(tmp_path: Path) -> None:
    rep = Doctor(_healthy_root(tmp_path)).run()
    note = _by_id(rep, "F1-06-01")["details"]["note"]
    assert "不代表" in note, "端口监听不得被认定为 Factory 进程"


# ============================================================ 场景 17-18：Plugin/MCP


def test_no_plugins_is_skipped(tmp_path: Path) -> None:
    rep = Doctor(_healthy_root(tmp_path)).run()
    assert _by_id(rep, "F1-07-02")["status"] == SKIPPED


def test_plugin_status_not_equated_with_healthy(tmp_path: Path) -> None:
    """★ ENABLED ≠ HEALTHY：doctor 只报生命周期计数，不做健康推断。"""
    root = _healthy_root(tmp_path)
    reg = root / "ops" / "plugins"
    reg.mkdir(parents=True)
    (reg / "plugins.json").write_text(json.dumps([
        {"plugin_id": "a", "status": "REGISTERED"},
        {"plugin_id": "b", "status": "ENABLED"},
        {"plugin_id": "c", "status": "DISABLED"},
    ]), encoding="utf-8")
    rep = Doctor(root).run()
    d = _by_id(rep, "F1-07-02")
    assert d["details"]["by_status"] == {"REGISTERED": 1, "ENABLED": 1, "DISABLED": 1}
    blob = json.dumps(d, ensure_ascii=False)
    assert "HEALTHY" not in blob


def test_mcp_check_does_not_start_server(tmp_path: Path) -> None:
    """MCP 检查只读安装记录；若抛错也必须是 SKIPPED/FAIL，绝不能起进程。"""
    import subprocess

    before = subprocess.run(["ps", "-eo", "cmd"], capture_output=True,
                            text=True).stdout.count("mcp-server")
    Doctor(_healthy_root(tmp_path)).run()
    after = subprocess.run(["ps", "-eo", "cmd"], capture_output=True,
                           text=True).stdout.count("mcp-server")
    assert after <= before, "★ 诊断不得启动 MCP Server"


# ============================================================ 场景 19：脱敏


def test_sensitive_values_never_leak(tmp_path: Path) -> None:
    """★ 敏感值不得出现在任何 details 中。"""
    root = _healthy_root(tmp_path)
    secret = "sk-SUPERSECRET-DO-NOT-LEAK-12345"
    (root / ".env").write_text(f"F1_TEST_KEY={secret}\n", encoding="utf-8")
    rep = Doctor(root).run()
    blob = json.dumps(rep, ensure_ascii=False)
    assert secret not in blob, "★ 密钥泄漏到诊断结果"
    assert "SUPERSECRET" not in blob


def test_redact_helper_covers_nested() -> None:
    from ai_factory_os.services.foundation.diagnose import _redact

    out = _redact({"a": {"api_key": "secret1", "nested": {"token": "t1"}},
                   "list": [{"password": "p1"}]})
    assert out["a"]["api_key"] == "<redacted>"
    assert out["a"]["nested"]["token"] == "<redacted>"
    assert out["list"][0]["password"] == "<redacted>"


def test_provider_key_status_reports_presence_not_value(tmp_path: Path) -> None:
    root = _healthy_root(tmp_path)
    (root / ".env").write_text("F1_TEST_KEY=realkeyvalue\n", encoding="utf-8")
    rep = Doctor(root).run()
    d = _by_id(rep, "F1-07-01")
    assert d["details"]["key_status"] == {"p1": "set"}
    assert "realkeyvalue" not in json.dumps(d, ensure_ascii=False)


# ============================================================ 场景 20：无副作用


def test_diagnose_does_not_write_anywhere(tmp_path: Path) -> None:
    root = _healthy_root(tmp_path)
    before = _snap(root)
    rep1 = Doctor(root).run()
    rep2 = Doctor(root).run()
    assert _snap(root) == before
    # 两次结果结构一致（除时间/耗时）
    s1 = {r["check_id"]: r["status"] for r in rep1["results"]}
    s2 = {r["check_id"]: r["status"] for r in rep2["results"]}
    assert s1 == s2, "诊断结果应可复现"


def test_category_filter(tmp_path: Path) -> None:
    rep = Doctor(_healthy_root(tmp_path)).run(categories=["F1-01"])
    cats = {r["category"] for r in rep["results"]}
    assert cats == {"F1-01 运行环境"}


def test_doctor_self_exception_reported_not_swallowed(tmp_path: Path,
                                                      monkeypatch) -> None:
    """检查项自身抛错必须记为 FAIL，不能静默吞掉。"""
    d = Doctor(_healthy_root(tmp_path))

    def _boom(t0):
        raise RuntimeError("simulated internal error")

    d._guard("X-01", "测试", "故意失败", _boom)
    assert d.results[-1].status == FAIL
    assert "simulated internal error" in d.results[-1].message
