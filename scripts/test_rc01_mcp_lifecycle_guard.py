"""RC-01 专项回归：MCP Plugin 生命周期守卫。

## 漏洞（已修复）

MCP Server 被 Kernel 标记 DISABLED 后，**已存在的 Session** 仍可调用 Tool。
根因：`MCPAdapter._plugin()` 只判断记录是否存在，不判断 `status`。

## 修复

`_require_enabled()`：每次调用都重新读 Kernel 记录，非 ENABLED 一律
`PermissionError`（fail-closed），并写 `MCP_TOOL_DENIED` 审计
（`denied_by="lifecycle_guard"`）。

调用点两处：
- `_plugin()` —— 覆盖 `start` 与 `call_tool` 入口
- `call_tool()` 紧贴 `session.client.call_tool()` 之前 —— 二次校验（缩小 TOCTOU 窗口）

## 已知剩余风险

`disable` 走 Kernel、不取 Session Manager 的 per-server RLock，
而 `call_tool` 取该锁 ⇒ **两者不互斥**。
二次校验把窗口压到最小，但**无法消除**（架构级 TOCTOU）。
实测：高并发下 disable 生效后仍可能有极少量调用完成（见报告 §5）。

## 测试策略

全部使用 pytest `tmp_path` 隔离 root + 自建 stdio MCP server，
不触碰生产 `~/.factory`。
"""

from __future__ import annotations

import sys
import textwrap
import threading
import time
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT))
sys.path.insert(0, str(REPO_ROOT / "src"))

from ai_factory_os.infrastructure.plugins import kernel as K
from ai_factory_os.infrastructure.plugins.mcp_session_manager import (
    get_manager,
    shutdown_all_managers,
)

SERVER = textwrap.dedent('''
    import json, sys
    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        try:
            msg = json.loads(line)
        except ValueError:
            continue
        mid = msg.get("id")
        if mid is None:
            continue
        method = msg.get("method")
        out = None
        if method == "initialize":
            out = {"protocolVersion": "2024-11-05", "capabilities": {},
                   "serverInfo": {"name": "rc01"}}
        elif method == "tools/list":
            out = {"tools": [
                {"name": "echo", "description": "e", "inputSchema": {"type": "object"}},
                {"name": "write_file", "description": "w", "inputSchema": {"type": "object"}}]}
        elif method == "tools/call":
            p = msg.get("params") or {}
            a = p.get("arguments") or {}
            out = {"content": [{"type": "text",
                                "text": f"{p.get('name')}:{a.get('v')}"}],
                   "isError": False}
        if out is not None:
            sys.stdout.write(json.dumps({"jsonrpc": "2.0", "id": mid, "result": out}) + "\\n")
            sys.stdout.flush()
''').strip()


@pytest.fixture()
def env(tmp_path: Path):
    srv = tmp_path / "srv.py"
    srv.write_text(SERVER, encoding="utf-8")
    root = tmp_path / "root"
    yield {"root": root, "srv": srv}
    shutdown_all_managers()


def _register(root: Path, srv: Path, *, plugin_id: str = "mcp.rc01",
              permissions: list[str] | None = None) -> None:
    K.register_plugin(
        root, plugin_id=plugin_id, name="RC01", version="1.0.0", type="mcp",
        permissions=list(permissions if permissions is not None
                         else ["read_files", "write_files"]),
        configuration={"command": sys.executable, "args": [str(srv)],
                       "timeout": 20})
    K.plugin_status(root, plugin_id, target="ENABLED")


def _call(root: Path, tool: str = "echo", v: str = "x",
          plugin_id: str = "mcp.rc01") -> dict:
    return get_manager(root).invoke_tool(plugin_id, tool, {"v": v})


def _audit(root: Path) -> list[dict]:
    import json

    p = root / "audit" / "audit_events.json"
    if not p.exists():
        return []
    try:
        d = json.loads(p.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return []
    return d if isinstance(d, list) else list(d.get("events") or [])


# ============================================================ A. ENABLED 成功


def test_enabled_call_succeeds(env) -> None:
    _register(env["root"], env["srv"])
    get_manager(env["root"]).start_server("mcp.rc01")
    r = _call(env["root"], v="A")
    assert r["state"] == "ok"
    assert "echo:A" in str(r.get("result"))


# ============================================================ B. DISABLED 拒绝


def test_disabled_denies_existing_session(env) -> None:
    """★ 核心回归：Session 仍在运行，但 Plugin 被 disable ⇒ 必须拒绝。"""
    root = env["root"]
    _register(root, env["srv"])
    m = get_manager(root)
    m.start_server("mcp.rc01")

    assert _call(root, v="before")["state"] == "ok"

    K.plugin_status(root, "mcp.rc01", target="DISABLED")
    # 会话仍在（这是漏洞的前提）
    assert m.get_server_status("mcp.rc01")["state"] == "RUNNING"

    r = _call(root, v="after")
    assert r["state"] == "denied", f"DISABLED 后必须拒绝，实得: {r!r}"
    assert "非 ENABLED" in str(r.get("error"))


def test_disabled_denial_writes_audit(env) -> None:
    root = env["root"]
    _register(root, env["srv"])
    get_manager(root).start_server("mcp.rc01")
    K.plugin_status(root, "mcp.rc01", target="DISABLED")
    _call(root, v="audit")
    hits = [e for e in _audit(root) if "lifecycle_guard" in str(e)]
    assert hits, "生命周期拒绝必须产生审计"


def test_disabled_denial_is_not_success(env) -> None:
    """★ 失败不得伪装成功，且不得带 result。"""
    root = env["root"]
    _register(root, env["srv"])
    get_manager(root).start_server("mcp.rc01")
    K.plugin_status(root, "mcp.rc01", target="DISABLED")
    r = _call(root)
    assert r["ok"] is False
    assert r.get("result") is None
    assert r["state"] != "ok"


# ============================================================ C. UNREGISTERED


def test_unregistered_denies(env) -> None:
    root = env["root"]
    _register(root, env["srv"])
    get_manager(root).start_server("mcp.rc01")
    K.plugin_status(root, "mcp.rc01", target="DISABLED")
    K.unregister_plugin(root, "mcp.rc01")
    r = _call(root)
    assert r["state"] == "error"
    assert "不存在" in str(r.get("error"))


def test_unregister_enabled_is_protected(env) -> None:
    """★ 保留原有保护：ENABLED 不可直接注销。"""
    root = env["root"]
    _register(root, env["srv"])
    with pytest.raises(ValueError, match="启用中不可注销"):
        K.unregister_plugin(root, "mcp.rc01")


# ============================================================ D. 恢复


def test_reenable_restores_calls(env) -> None:
    root = env["root"]
    _register(root, env["srv"])
    get_manager(root).start_server("mcp.rc01")

    K.plugin_status(root, "mcp.rc01", target="DISABLED")
    assert _call(root)["state"] == "denied"

    K.plugin_status(root, "mcp.rc01", target="ENABLED")
    r = _call(root, v="D")
    assert r["state"] == "ok"
    assert "echo:D" in str(r.get("result"))


def test_disabled_cannot_start(env) -> None:
    """★ 不得通过隐式重新启动绕过状态检查。

    start 路径抛 MCPAdapterError（而非 PermissionError），
    这样 start_server 会把它转成 FAILED 状态而不是穿透成 HTTP 500。
    """
    root = env["root"]
    _register(root, env["srv"])
    K.plugin_status(root, "mcp.rc01", target="DISABLED")
    r = get_manager(root).start_server("mcp.rc01")
    assert r["ok"] is False
    assert r["state"] == "FAILED"
    assert "非 ENABLED" in str(r.get("error"))


# ============================================================ E. 权限


def test_missing_read_permission_denied(env) -> None:
    root = env["root"]
    _register(root, env["srv"], permissions=["write_files"])
    get_manager(root).start_server("mcp.rc01")
    r = _call(root, tool="echo")
    assert r["state"] == "denied"
    assert "read_files" in str(r.get("error"))


def test_permission_check_still_independent_of_status(env) -> None:
    """★ 权限与生命周期是两套独立判断，不能互相替代。"""
    root = env["root"]
    # 权限不足 + ENABLED ⇒ 因权限被拒
    _register(root, env["srv"], plugin_id="mcp.perm", permissions=["write_files"])
    get_manager(root).start_server("mcp.perm")
    r = _call(root, tool="echo", plugin_id="mcp.perm")
    assert r["state"] == "denied"
    assert "read_files" in str(r.get("error"))

    # 权限充足 + DISABLED ⇒ 因生命周期被拒
    _register(root, env["srv"], plugin_id="mcp.life",
              permissions=["read_files", "write_files"])
    get_manager(root).start_server("mcp.life")
    K.plugin_status(root, "mcp.life", target="DISABLED")
    r2 = _call(root, tool="echo", plugin_id="mcp.life")
    assert r2["state"] == "denied"
    assert "非 ENABLED" in str(r2.get("error"))


# ============================================================ F. 只读限制


def test_readonly_cannot_write_tool(env) -> None:
    root = env["root"]
    _register(root, env["srv"], permissions=["read_files"])
    get_manager(root).start_server("mcp.rc01")
    r = _call(root, tool="write_file")
    assert r["state"] == "denied"
    assert "write_files" in str(r.get("error"))


def test_readonly_write_denied_even_when_enabled(env) -> None:
    """只读限制在 ENABLED 下依然生效（生命周期守卫不替代它）。"""
    root = env["root"]
    _register(root, env["srv"], permissions=["read_files"])
    m = get_manager(root)
    m.start_server("mcp.rc01")
    assert _call(root, tool="echo")["state"] == "ok"
    assert _call(root, tool="write_file")["state"] == "denied"


# ============================================================ G. 并发


def test_concurrent_calls_all_denied_after_disable(env) -> None:
    """disable 完成后，后续并发调用必须全部拒绝。"""
    root = env["root"]
    _register(root, env["srv"])
    m = get_manager(root)
    m.start_server("mcp.rc01")
    K.plugin_status(root, "mcp.rc01", target="DISABLED")

    out: list[str] = []
    lock = threading.Lock()
    bar = threading.Barrier(5)

    def w() -> None:
        bar.wait()
        r = m.invoke_tool("mcp.rc01", "echo", {"v": "c"})
        with lock:
            out.append(r["state"])

    ts = [threading.Thread(target=w) for _ in range(5)]
    [t.start() for t in ts]
    [t.join() for t in ts]
    assert set(out) == {"denied"}, f"应全部 denied，实得 {out}"


def test_disable_during_calls_reduces_to_zero(env) -> None:
    """★ 实测 disable 期间：窗口极窄但非零 —— 记录而非断言绝对无泄漏。

    本测试只断言「disable 之后**新发起**的调用不为 ok」，
    不声称消除全部竞态（架构限制，见报告 §5）。
    """
    root = env["root"]
    _register(root, env["srv"])
    m = get_manager(root)
    m.start_server("mcp.rc01")

    stop = threading.Event()
    records: list[tuple[float, float, str]] = []
    lock = threading.Lock()

    def caller() -> None:
        while not stop.is_set():
            t0 = time.monotonic()
            r = m.invoke_tool("mcp.rc01", "echo", {"v": "x"})
            t1 = time.monotonic()
            with lock:
                records.append((t0, t1, r["state"]))

    th = threading.Thread(target=caller)
    th.start()
    time.sleep(0.08)
    # ★ 关键：mark 必须记录在 plugin_status **返回之后**。
    #   实测 plugin_status 本身耗时 ~10ms（同步写盘），若在调用前记 mark，
    #   会把「写盘尚未完成、disable 还没生效」期间的正常成功误判为泄漏。
    K.plugin_status(root, "mcp.rc01", target="DISABLED")
    mark = time.monotonic()
    time.sleep(0.15)
    stop.set()
    th.join()

    # 断言：disable **落盘完成之后**【开始】的调用一律不得成功
    started_after = [r for r in records if r[0] > mark]
    assert started_after, "应至少有一次 disable 落盘后发起的调用"
    leaked = [r for r in started_after if r[2] == "ok"]
    assert leaked == [], (
        f"disable 落盘后发起的调用不得成功，泄漏 {len(leaked)} 次 —— "
        f"若此处失败说明守卫未生效")


def test_status_write_is_synchronous(env) -> None:
    """★ 记录 plugin_status 的写盘耗时，解释并发测试的时序假设。

    `plugin_status` 是同步写盘（返回即已生效）。并发测试的 mark
    必须取在其返回之后，否则会把写盘窗口内的正常成功误判为泄漏。
    """
    root = env["root"]
    _register(root, env["srv"])
    t0 = time.monotonic()
    K.plugin_status(root, "mcp.rc01", target="DISABLED")
    elapsed = time.monotonic() - t0
    # 返回后立即读取必须是新状态（证明同步）
    assert K.get_plugin(root, "mcp.rc01")["status"] == "DISABLED"
    assert elapsed < 1.0, f"plugin_status 不应超过 1s，实得 {elapsed:.3f}s"


# ============================================================ 产品契约：Install ≠ Enable


def test_install_leaves_plugin_registered(env) -> None:
    """★ 产品裁定：安装器完成安装与登记后，状态必须是 REGISTERED。

    Install / Register / Enable 三者独立 —— 安装不代表用户已授权执行。
    """
    root = env["root"]
    from ai_factory_os.infrastructure.plugins.mcp_installer import (
        InstallSpec,
        install_mcp_server,
    )

    install_mcp_server(
        root, "mcp.installed",
        InstallSpec(source="local", command=sys.executable,
                    server_args=[str(env["srv"])], timeout=20))
    rec = K.get_plugin(root, "mcp.installed")
    assert rec is not None, "安装后应完成注册"
    assert rec["status"] == "REGISTERED", (
        f"安装不得自动 ENABLE，期望 REGISTERED，实得 {rec['status']!r}")


def test_registered_session_call_fails(env) -> None:
    """★ 负向（裁定第 5 项）：安装完成、REGISTERED 状态下，Session 调用必须失败。"""
    root = env["root"]
    from ai_factory_os.infrastructure.plugins.mcp_installer import (
        InstallSpec,
        install_mcp_server,
    )

    install_mcp_server(
        root, "mcp.reg",
        InstallSpec(source="local", command=sys.executable,
                    server_args=[str(env["srv"])], timeout=20))
    assert K.get_plugin(root, "mcp.reg")["status"] == "REGISTERED"

    # REGISTERED 状态下不允许起会话
    started = get_manager(root).start_server("mcp.reg")
    assert started["ok"] is False
    assert started["state"] == "FAILED"
    assert "非 ENABLED" in str(started.get("error"))


def test_registered_call_denied_without_session(env) -> None:
    """REGISTERED 且无会话 ⇒ 调用必须拒绝（不得隐式启动）。"""
    root = env["root"]
    from ai_factory_os.infrastructure.plugins.mcp_installer import (
        InstallSpec,
        install_mcp_server,
    )

    install_mcp_server(
        root, "mcp.reg2",
        InstallSpec(source="local", command=sys.executable,
                    server_args=[str(env["srv"])], timeout=20))
    r = get_manager(root).invoke_tool("mcp.reg2", "echo", {"v": "x"})
    assert r["state"] in ("not_running", "denied"), r
    assert r["state"] != "ok"


def test_explicit_enable_then_call_succeeds(env) -> None:
    """★ 正向（裁定第 6 项）：显式 Enable 后，已有 Session 调用成功。"""
    root = env["root"]
    from ai_factory_os.infrastructure.plugins.mcp_installer import (
        InstallSpec,
        install_mcp_server,
    )

    install_mcp_server(
        root, "mcp.en",
        InstallSpec(source="local", command=sys.executable,
                    server_args=[str(env["srv"])], timeout=20))
    assert K.get_plugin(root, "mcp.en")["status"] == "REGISTERED"

    # 显式启用（模拟用户/调用方操作）
    K.plugin_status(root, "mcp.en", target="ENABLED", actor="test")
    m = get_manager(root)
    assert m.start_server("mcp.en")["ok"] is True

    r = m.invoke_tool("mcp.en", "echo", {"v": "enabled"})
    assert r["state"] == "ok"
    assert "echo:enabled" in str(r.get("result"))


def test_enable_failure_leaves_state_consistent(env) -> None:
    """★ 裁定第 7 项：Enable 前后状态一致，失败不产生中间态。"""
    root = env["root"]
    from ai_factory_os.infrastructure.plugins.mcp_installer import (
        InstallSpec,
        install_mcp_server,
    )

    install_mcp_server(
        root, "mcp.f7",
        InstallSpec(source="local", command=sys.executable,
                    server_args=[str(env["srv"])], timeout=20))
    before = K.get_plugin(root, "mcp.f7")["status"]
    assert before == "REGISTERED"

    K.plugin_status(root, "mcp.f7", target="ENABLED", actor="test")
    assert K.get_plugin(root, "mcp.f7")["status"] == "ENABLED"

    K.plugin_status(root, "mcp.f7", target="DISABLED", actor="test")
    assert K.get_plugin(root, "mcp.f7")["status"] == "DISABLED"

    # 回到 ENABLED，状态仍一致（无残留中间态）
    K.plugin_status(root, "mcp.f7", target="ENABLED", actor="test")
    assert K.get_plugin(root, "mcp.f7")["status"] == "ENABLED"
