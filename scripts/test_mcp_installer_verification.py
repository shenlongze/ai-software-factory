"""MCP 安装引擎真实验证测试（T2-C-05A-H）。

## 被测对象

`src/ai_factory_os/infrastructure/plugins/mcp_installer.py`
—— 由 **Codex（T2-C-05A）** 实现，本任务负责**独立真实验证**。

## 本文件的性质

**验证性测试**，不是该模块的作者测试。目的是：
  · 用真实 npm 安装证明它真的能装东西（不是只登记配置）
  · 证明安装结果能被现有 MCP Runtime 真正使用
  · 证明失败/卸载/Root 隔离的行为符合任务要求
  · 锁死本次修复的审计词表缺口（`MCP_INSTALL_*` 未注册会崩）

## 与 Codex 的边界

本测试**不修改** `mcp_installer.py`。
T2-C-05A-H 对仓库的唯一代码改动是
`services/governance/audit/audit_event.py` 补 9 个 `MCP_INSTALL*` 事件类型
（缺了就 `AuditEvent.create()` 抛 ValueError，安装中途崩溃）。
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import time
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from ai_factory_os.infrastructure.plugins.mcp_installer import (
    InstallationError,
    InstallSpec,
    get_installation,
    install_mcp_server,
    list_installations,
    uninstall_mcp_server,
    update_mcp_server,
)
from ai_factory_os.infrastructure.plugins.mcp_session_manager import (
    get_manager,
    shutdown_all_managers,
)
from ai_factory_os.services.governance.audit.audit_event import (
    EVENT_TYPES,
)

PKG = "@modelcontextprotocol/server-filesystem"
VER = "2.4.0"

needs_npm = pytest.mark.skipif(
    shutil.which("npm") is None or shutil.which("node") is None,
    reason="npm/node 不可用，无法做真实安装",
)


def _spec(ws: Path, version: str = VER, name: str = "FS",
          plugin_id_hint: str = "") -> InstallSpec:
    return InstallSpec(
        source="npm", package=PKG, version=version,
        server_args=("--read-only", str(ws)),
        permissions=["read_files"], name=name,
    )


@pytest.fixture()
def root(tmp_path: Path) -> Path:
    r = tmp_path / "root"
    r.mkdir(parents=True)
    return r


@pytest.fixture()
def ws(tmp_path: Path) -> Path:
    w = tmp_path / "ws"
    w.mkdir()
    (w / "doc.txt").write_text("INSTALLER-TEST-2k8x\n", encoding="utf-8")
    return w


def _rec(root: Path, pid: str) -> dict:
    return get_installation(root, pid)


def _events(root: Path) -> list[dict]:
    p = root / "audit" / "audit_events.json"
    if not p.exists():
        return []
    try:
        d = json.loads(p.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return []
    return d if isinstance(d, list) else list(d.get("events") or [])


def _real_count(fragment: str) -> int:
    try:
        out = subprocess.run(["ps", "-eo", "pid,cmd"], capture_output=True,
                             text=True, timeout=10, check=False).stdout
    except (OSError, subprocess.SubprocessError):
        return 0
    return sum(1 for ln in out.splitlines()
               if fragment in ln and "ps -eo" not in ln)


# ============================================================ 审计词表回归


def test_install_audit_events_are_registered() -> None:
    """★ 回归锁：安装器用的 9 个事件类型必须在词表里。

    缺任何一个 ⇒ AuditEvent.create() 抛 ValueError ⇒ 安装中途崩溃。
    这是 T2-C-05A-H 修复的真实缺陷。
    """
    required = [
        "MCP_INSTALL_STARTED", "MCP_INSTALLED", "MCP_INSTALL_FAILED",
        "MCP_INSTALL_EVIDENCE_FAILED", "MCP_INSTALL_ROLLBACK_FAILED",
        "MCP_UPDATED", "MCP_UPDATE_FAILED",
        "MCP_UNINSTALLED", "MCP_UNINSTALL_FAILED",
    ]
    missing = [e for e in required if e not in EVENT_TYPES]
    assert missing == [], f"审计词表缺事件类型: {missing}"


# ============================================================ 来源校验


def test_npx_source_rejected(root: Path) -> None:
    with pytest.raises(InstallationError):
        install_mcp_server(root, "mcp.npx", InstallSpec(
            source="npx", package=PKG, version=VER))


def test_invalid_plugin_id_rejected(root: Path) -> None:
    for pid in ("../evil", "a/b", ""):
        with pytest.raises(InstallationError):
            install_mcp_server(root, pid, InstallSpec(
                source="npm", package=PKG, version=VER))


@needs_npm
def test_version_resolved_to_pinned(root: Path, ws: Path) -> None:
    """★ 即使传 latest，落盘记录必须是**解析后的确定版本**。"""
    install_mcp_server(root, "mcp.fs", _spec(ws, version="latest"))
    rec = _rec(root, "mcp.fs")
    assert rec["installed_version"] == VER, \
        f"应记录确定版本，实得 {rec['installed_version']!r}"


# ============================================================ 真实安装


@needs_npm
def test_real_npm_install(root: Path, ws: Path) -> None:
    r = install_mcp_server(root, "mcp.fs", _spec(ws))
    assert r["status"] == "INSTALLED"
    rec = _rec(root, "mcp.fs")
    d = root / rec["install_dir"]
    # ★ 真的把包文件装下来了（不是只写配置）
    assert (d / "node_modules" / PKG).is_dir()
    assert rec["installed_version"] == VER
    assert rec["package"] == PKG


@needs_npm
def test_install_writes_audit_events(root: Path, ws: Path) -> None:
    install_mcp_server(root, "mcp.fs", _spec(ws))
    names = [e.get("event_type") for e in _events(root)]
    assert "MCP_INSTALL_STARTED" in names
    assert "MCP_INSTALLED" in names


@needs_npm
def test_install_is_idempotent(root: Path, ws: Path) -> None:
    """★ 完全相同的请求重复安装 ⇒ 幂等。"""
    a = install_mcp_server(root, "mcp.fs", _spec(ws))
    b = install_mcp_server(root, "mcp.fs", _spec(ws))
    assert a["status"] == b["status"] == "INSTALLED"


@needs_npm
def test_install_does_not_start_server(root: Path, ws: Path) -> None:
    """★ 安装 ≠ 运行。安装过程不得留下进程。"""
    install_mcp_server(root, "mcp.fs", _spec(ws))
    assert _real_count("server-filesystem/dist/index.js") == 0


@needs_npm
def test_install_records_not_trusted_by_default(root: Path, ws: Path) -> None:
    """★ 安装不等于可信。"""
    install_mcp_server(root, "mcp.fs", _spec(ws))
    rec = _rec(root, "mcp.fs")
    # 不得出现声称可信/已验证运行的字段被置 true
    for key in ("trusted", "runtime_verified"):
        if key in rec:
            assert rec[key] is not True, f"{key} 不得因安装而置 true"


# ============================================================ 失败与清理


@needs_npm
def test_install_failure_clean_or_explicit(root: Path, ws: Path) -> None:
    """★ 安装不存在版本 ⇒ 明确失败，不伪装成功。"""
    with pytest.raises(InstallationError) as ei:
        install_mcp_server(root, "mcp.bad", _spec(ws, version="99.99.99"))
    assert ei.value.code
    # 要么没有可用安装，要么状态明确标失败
    try:
        rec = _rec(root, "mcp.bad")
    except InstallationError:
        return
    assert rec.get("status") != "INSTALLED", "失败不得标记为 INSTALLED"


@needs_npm
def test_update_failure_preserves_existing(root: Path, ws: Path) -> None:
    """★ 更新失败必须保留原版本与安装目录。"""
    install_mcp_server(root, "mcp.fs", _spec(ws))
    before = _rec(root, "mcp.fs")
    d = root / before["install_dir"]
    assert d.is_dir()

    with pytest.raises(InstallationError):
        update_mcp_server(root, "mcp.fs", _spec(ws, version="99.99.99"))

    after = _rec(root, "mcp.fs")
    assert after["installed_version"] == VER, "原版本被破坏"
    assert d.is_dir(), "原安装目录被删除"


# ============================================================ 卸载


@needs_npm
def test_uninstall_removes_only_owned(root: Path, ws: Path) -> None:
    """★ 卸载只删安装器拥有的目录，Root 其他内容不动。"""
    user_dir = root / "projects"
    user_dir.mkdir()
    (user_dir / "keep.txt").write_text("KEEP", encoding="utf-8")

    install_mcp_server(root, "mcp.fs", _spec(ws))
    d = root / _rec(root, "mcp.fs")["install_dir"]
    assert d.is_dir()

    uninstall_mcp_server(root, "mcp.fs")

    assert not d.exists(), "安装目录应被删除"
    assert (user_dir / "keep.txt").read_text() == "KEEP", "用户文件被误删"


@needs_npm
def test_uninstall_preserves_shared_npm_cache(root: Path, ws: Path) -> None:
    """★ 不得删除共享 npm 缓存。"""
    cache_before = Path.home() / ".npm"
    existed = cache_before.exists()
    install_mcp_server(root, "mcp.fs", _spec(ws))
    uninstall_mcp_server(root, "mcp.fs")
    if existed:
        assert cache_before.exists(), "共享 npm 缓存被删除了"


def test_uninstall_unknown_is_safe(root: Path) -> None:
    with pytest.raises(InstallationError):
        uninstall_mcp_server(root, "never-installed")


# ============================================================ 本地命令


def test_local_command_not_deleted_on_uninstall(root: Path, tmp_path: Path) -> None:
    """★ 本地已有 MCP Server 不被误删（须能通过探活）。"""
    exe = tmp_path / "realmcp.py"
    exe.write_text(
        "#!/usr/bin/env python3\n"
        "import json,sys\n"
        "for line in sys.stdin:\n"
        "    line=line.strip()\n"
        "    if not line: continue\n"
        "    try: m=json.loads(line)\n"
        "    except ValueError: continue\n"
        "    i=m.get('id')\n"
        "    if i is None: continue\n"
        "    me=m.get('method'); out=None\n"
        "    if me=='initialize': out={'protocolVersion':'2024-11-05',"
        "'capabilities':{},'serverInfo':{'name':'local'}}\n"
        "    elif me=='tools/list': out={'tools':[{'name':'ping',"
        "'description':'p','inputSchema':{'type':'object'}}]}\n"
        "    if out is not None:\n"
        "        sys.stdout.write(json.dumps({'jsonrpc':'2.0','id':i,"
        "'result':out})+'\\n'); sys.stdout.flush()\n",
        encoding="utf-8")
    os.chmod(exe, 0o755)

    r = install_mcp_server(root, "mcp.local",
                           InstallSpec(source="local", command=str(exe)))
    assert r["status"] == "INSTALLED"

    uninstall_mcp_server(root, "mcp.local")
    assert exe.exists(), "★ 卸载不得删除用户自带的本地命令"


# ============================================================ Root 隔离


@needs_npm
def test_root_isolation(tmp_path: Path, ws: Path) -> None:
    a = tmp_path / "A"
    b = tmp_path / "B"
    a.mkdir()
    b.mkdir()
    install_mcp_server(a, "mcp.fs", _spec(ws))
    la = list_installations(a)
    lb = list_installations(b)
    assert la["count"] == 1
    assert lb["count"] == 0, "★ Root B 不应看到 Root A 的安装"


# ============================================================ 与 Runtime 集成


@needs_npm
def test_installed_server_usable_by_runtime(root: Path, ws: Path) -> None:
    """★ 安装后能被现有 MCP Runtime 真正启动并调用。"""
    from ai_factory_os.infrastructure.plugins import kernel as K

    install_mcp_server(root, "mcp.fs", _spec(ws))
    plugin = K.get_plugin(root, "mcp.fs")
    assert plugin is not None, "安装后应已注册到 Kernel"
    # ★ 产品契约：安装只到 REGISTERED；执行前必须显式 Enable
    assert plugin["status"] == "REGISTERED", (
        f"安装后状态应为 REGISTERED（Install ≠ Enable），实得 {plugin['status']!r}")
    K.plugin_status(root, "mcp.fs", target="ENABLED", actor="test")
    cfg = plugin.get("configuration") or {}
    # ★ 关键：不是 npx 临时下载
    assert "npx" not in str(cfg.get("command") or "")

    try:
        m = get_manager(root)
        st = m.start_server("mcp.fs")
        assert st.get("ok") is True
        assert len(st.get("tools") or []) == 10
        out = m.invoke_tool("mcp.fs", "read_text_file",
                            {"path": str(ws / "doc.txt")})
        assert out["state"] == "ok"
        assert "INSTALLER-TEST-2k8x" in json.dumps(out)
    finally:
        shutdown_all_managers()
        time.sleep(0.8)
    assert _real_count("server-filesystem/dist/index.js") == 0
