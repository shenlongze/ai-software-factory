"""F-4 专项：Factory Startup Lifecycle。

## 管理的对象

**只管理 Factory 自身的 API 服务进程。** 不管理 CLI 自身 / MCP / Agent。

## 进程身份（核心安全边界）

PID 文件**不是**唯一身份依据。真实身份 = 四元组：
`(pid, starttime, root, port)`。任一项不符 ⇒ 拒绝操作，**绝不 kill**。

## 本文件重点

1. 真实进程生命周期（start/stop/restart/status）
2. **PID 重用不得误判**（starttime 校验）
3. **不得误杀其他进程**（cmdline / root 校验）
4. 端口被占 ≠ Factory 运行
5. 多 Root 隔离
6. 幂等
7. 无孤儿进程
8. Status 只读
"""

from __future__ import annotations

import hashlib
import json
import os
import socket
import subprocess
import sys
import time
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT))
sys.path.insert(0, str(REPO_ROOT / "src"))

from ai_factory_os.services.foundation.lifecycle import (
    ALREADY_RUNNING,
    ALREADY_STOPPED,
    OK,
    PORT_IN_USE,
    REFUSED,
    RUNNING,
    STOPPED,
    UNKNOWN,
    LifecycleService,
    ProcessIdentity,
    ServiceState,
    is_process_alive,
    port_in_use,
    process_starttime,
    verify_identity,
)

_PORT_BASE = 18950


def _free_port(start: int = _PORT_BASE) -> int:
    """找一个当前空闲的端口。"""
    for p in range(start, start + 200):
        s = socket.socket()
        try:
            s.bind(("127.0.0.1", p))
            return p
        except OSError:
            continue
        finally:
            s.close()
    raise RuntimeError("无空闲端口")


def _mkroot(p: Path) -> Path:
    p.mkdir(parents=True, exist_ok=True)
    (p / "api").mkdir(exist_ok=True)
    af = p / "api" / "auth.json"
    af.write_text(json.dumps({"version": 1, "principals": [{
        "principal_id": "t",
        "token_sha256": hashlib.sha256(b"x" * 40).hexdigest(),
        "permissions": ["api:read"]}]}), encoding="utf-8")
    os.chmod(af, 0o600)
    return p


@pytest.fixture()
def svc(tmp_path: Path):
    """隔离 Root + 独立端口。测试后强制清理，绝不留孤儿进程。"""
    root = _mkroot(tmp_path / "root")
    port = _free_port()
    s = LifecycleService(root)
    s._test_port = port
    yield s
    # 清理：只通过**受身份校验保护**的 stop()，绝不对裸 PID 下手。
    #   ★ 曾经这里写的是 `os.kill(st.pid, 9)` —— 而某些测试故意把
    #     pytest 自己的 PID 写进状态文件（模拟 PID 重用），
    #     无差别 kill 就把测试进程自己杀了（exit 137 / Killed）。
    #   stop() 内部有 verify_identity 保护，身份不符会 REFUSED，不会误伤外来进程。
    try:
        s.stop(timeout=8)
    except Exception:  # noqa: BLE001
        pass


# ============================================================ 状态机基础


def test_initial_status_is_stopped(svc) -> None:
    st = svc.status()
    assert st["status"] == STOPPED
    assert st["readonly"] is True


def test_status_is_readonly(svc) -> None:
    """★ Status 不得创建目录/文件。"""
    assert not svc.state_dir.exists()
    svc.status()
    assert not svc.state_dir.exists(), "★ status 创建了状态目录"


# ============================================================ 完整生命周期


def test_full_lifecycle(svc) -> None:
    """★ 场景 A：start → status → stop → 幂等 → 再 start。"""
    port = svc._test_port
    r = svc.start(port=port)
    assert r["result"] == OK, r
    assert r["status"] == RUNNING
    pid = r["pid"]
    assert is_process_alive(pid)

    st = svc.status()
    assert st["status"] == RUNNING
    assert st["pid"] == pid
    assert st["health"] is True

    stopped = svc.stop()
    assert stopped["result"] == OK
    assert stopped["status"] == STOPPED
    assert stopped["port_released"] is True
    assert not is_process_alive(pid), "★ 进程未真正退出"

    again = svc.stop()
    assert again["result"] == ALREADY_STOPPED
    assert svc.status()["status"] == STOPPED

    # 能再次恢复
    r2 = svc.start(port=port)
    assert r2["result"] == OK
    assert svc.status()["status"] == RUNNING


def test_repeated_start_is_idempotent(svc) -> None:
    """★ 场景 B：重复 start 只有一个实例，无孤儿。"""
    port = svc._test_port
    r1 = svc.start(port=port)
    assert r1["result"] == OK
    pid1 = r1["pid"]

    r2 = svc.start(port=port)
    assert r2["result"] == ALREADY_RUNNING
    assert r2["pid"] == pid1, "★ 重复启动产生了新进程"

    st = svc._load_state()
    assert st.pid == pid1
    assert len(list(svc.state_dir.glob("*.json"))) == 1, "★ 产生了重复状态文件"


def test_restart(svc) -> None:
    """★ 重启：Stop → Verify → Start。"""
    port = svc._test_port
    r = svc.start(port=port)
    old_pid = r["pid"]

    res = svc.restart(port=port)
    assert res["result"] == OK, res
    new_pid = svc._load_state().pid
    assert new_pid != old_pid, "★ 重启没有换进程"
    assert not is_process_alive(old_pid), "★ 旧进程成了孤儿"
    assert svc.status()["status"] == RUNNING


# ============================================================ PID 安全（核心）


def test_stale_pidfile_with_dead_pid(svc) -> None:
    """★ 场景 D：PID 文件残留但进程已退出 ⇒ STOPPED，不 kill 任何东西。"""
    svc._save_state(ServiceState(
        status=RUNNING, pid=999999, starttime="1",
        root=str(svc.root), port=svc._test_port))
    st = svc.status()
    assert st["status"] == STOPPED
    assert st.get("stale_state") is True

    r = svc.stop()
    assert r["result"] == ALREADY_STOPPED


def test_pid_of_foreign_process_refused(svc) -> None:
    """★ 核心：PID 指向非 Factory 进程 ⇒ UNKNOWN + REFUSED，绝不 kill。"""
    me = os.getpid()
    svc._save_state(ServiceState(
        status=RUNNING, pid=me, starttime=process_starttime(me),
        root=str(svc.root), port=svc._test_port))

    st = svc.status()
    assert st["status"] == UNKNOWN
    assert st["owned"] is False

    r = svc.stop()
    assert r["result"] == REFUSED, "★ 必须拒绝停止外来进程"
    assert is_process_alive(me), "★ 误杀了外部进程！"


def test_pid_reuse_detected_by_starttime(svc) -> None:
    """★ 核心：PID 被重用（starttime 不符）⇒ 拒绝，绝不 kill。"""
    me = os.getpid()
    fake = ServiceState(status=RUNNING, pid=me, starttime="1",
                        root=str(svc.root), port=svc._test_port)
    svc._save_state(fake)

    ok, why = verify_identity(ProcessIdentity(
        pid=me, starttime="1", root=str(svc.root), port=svc._test_port))
    assert not ok
    assert "启动时间不符" in why or "重用" in why

    r = svc.stop()
    assert r["result"] == REFUSED
    assert is_process_alive(me), "★ PID 重用误杀！"


def test_wrong_root_refused(svc) -> None:
    """★ 其他 Root 的服务不得被本 Root 停掉。"""
    me = os.getpid()
    svc._save_state(ServiceState(
        status=RUNNING, pid=me, starttime=process_starttime(me),
        root="/some/other/root", port=svc._test_port))
    ok, why = verify_identity(ProcessIdentity(
        pid=me, starttime=process_starttime(me),
        root="/some/other/root", port=svc._test_port))
    # 当前进程 cmdline 里没有 --root /some/other/root ⇒ 校验失败
    assert not ok


def test_port_in_use_by_other_app(svc) -> None:
    """★ 端口被其他应用占用 ⇒ PORT_IN_USE，不改认成 Factory 在跑。"""
    port = svc._test_port
    s = socket.socket()
    s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    s.bind(("127.0.0.1", port))
    s.listen(1)
    try:
        r = svc.start(port=port)
        assert r["result"] == PORT_IN_USE
        assert svc.status()["status"] in (STOPPED, UNKNOWN)
        assert not svc.status().get("owned", True) or \
            svc.status()["status"] == STOPPED
    finally:
        s.close()


def test_port_open_alone_is_not_running(svc) -> None:
    """★ 只看端口不能判定服务在跑（无状态文件时）。"""
    port = svc._test_port
    s = socket.socket()
    s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    s.bind(("127.0.0.1", port))
    s.listen(1)
    try:
        # 手工写个状态说这条端口是它的 —— status 不能仅凭端口就 RUNNING
        svc._save_state(ServiceState(
            status=RUNNING, pid=999998, starttime="1",
            root=str(svc.root), port=port))
        st = svc.status()
        assert st["status"] != RUNNING, "★ 仅凭端口就判成 RUNNING"
    finally:
        s.close()


# ============================================================ 多 Root 隔离


def test_multi_root_isolation(tmp_path: Path) -> None:
    """★ 场景 C：Root A/B 互不干扰。"""
    a = _mkroot(tmp_path / "A")
    b = _mkroot(tmp_path / "B")
    sa, sb = LifecycleService(a), LifecycleService(b)
    pa, pb = _free_port(19100), _free_port(19150)
    try:
        ra = sa.start(port=pa)
        rb = sb.start(port=pb)
        assert ra["result"] == OK and rb["result"] == OK
        assert ra["pid"] != rb["pid"]

        # 状态文件独立
        assert sa.state_file != sb.state_file
        assert str(a) in str(sa.state_file)
        assert str(b) in str(sb.state_file)

        # 停 A 不影响 B
        assert sa.stop()["result"] == OK
        assert sa.status()["status"] == STOPPED
        assert sb.status()["status"] == RUNNING, "★ 停 A 影响了 B"
        assert sb.status()["health"] is True
    finally:
        sa.stop(timeout=8)
        sb.stop(timeout=8)


def test_state_file_under_root(svc) -> None:
    """★ 状态文件必须在本 Root 内，不是全局固定路径。"""
    assert str(svc.root) in str(svc.state_file)
    assert svc.state_file.name == "service.json"


# ============================================================ 失败路径


def test_start_failure_leaves_no_state(tmp_path: Path) -> None:
    """★ 启动失败不得留下错误 PID 文件。"""
    root = _mkroot(tmp_path / "r")
    s = LifecycleService(root)
    # 用一个不存在的解释器强制失败
    r = s.start(port=_free_port(19200), python="/nonexistent/python-xyz")
    assert r["result"] != OK
    st = s._load_state()
    assert st is None, "★ 启动失败后残留了状态文件"


def test_start_timeout_cleanup(tmp_path: Path) -> None:
    """★ 就绪超时 ⇒ 清理本次进程，不留孤儿。"""
    root = _mkroot(tmp_path / "r2")
    s = LifecycleService(root)
    port = _free_port(19250)
    r = s.start(port=port, wait=0.3)   # 极短超时
    if r["result"] != OK:
        st = s._load_state()
        assert st is None
        assert not port_in_use(port)


def test_stop_when_never_started(svc) -> None:
    """★ 停止不存在的服务：幂等 STOPPED，不误杀。"""
    r = svc.stop()
    assert r["result"] == ALREADY_STOPPED
    assert r["status"] == STOPPED


def test_no_orphan_after_stop(svc) -> None:
    """★ 停止后不得有残留进程。"""
    port = svc._test_port
    r = svc.start(port=port)
    pid = r["pid"]
    svc.stop()
    time.sleep(0.5)
    assert not is_process_alive(pid)


# ============================================================ CLI 入口


def _cli(argv: list[str], root: Path) -> tuple[int, str]:
    code = ("import sys; sys.path.insert(0,'src'); sys.path.insert(0,'.');"
            "from apps.cli.main import main; sys.exit(main(sys.argv[1:]))")
    r = subprocess.run([sys.executable, "-c", code, "--root", str(root)] + argv,
                       cwd=str(REPO_ROOT), capture_output=True, text=True,
                       timeout=180)
    return r.returncode, r.stdout + r.stderr


def test_cli_status_stopped(tmp_path: Path) -> None:
    root = _mkroot(tmp_path / "c1")
    rc, out = _cli(["status", "--service"], root)
    assert rc == 0
    assert "STOPPED" in out


def test_cli_stop_idempotent(tmp_path: Path) -> None:
    root = _mkroot(tmp_path / "c2")
    rc, out = _cli(["stop"], root)
    assert rc == 0
    assert "ALREADY_STOPPED" in out


def test_cli_full_cycle(tmp_path: Path) -> None:
    """★ CLI 跨进程完整生命周期。"""
    root = _mkroot(tmp_path / "c3")
    port = _free_port(19300)
    try:
        rc, out = _cli(["start", "--serve", "--daemon", "--port", str(port)], root)
        assert rc == 0, out
        assert "RUNNING" in out

        rc, out = _cli(["status", "--service"], root)
        assert rc == 0
        assert "RUNNING" in out

        rc, out = _cli(["stop"], root)
        assert rc == 0
        assert "STOPPED" in out

        rc, out = _cli(["status", "--service"], root)
        assert "STOPPED" in out
    finally:
        LifecycleService(root).stop(timeout=8)
