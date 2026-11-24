"""AI Factory OS — Foundation Startup Lifecycle（F-4）。

## 管理的对象

**只管理 Factory 自身的 API 服务进程。** 不管理：
  · 当前 CLI 进程本身
  · MCP Server 子进程
  · 外部 Agent 进程

## 进程身份（最关键的安全边界）

PID 文件**不是**身份的唯一事实来源。真实身份 =
`(pid, starttime, cmdline 特征, root)` 四元组。

| 元素 | 来源 | 作用 |
|---|---|---|
| pid | 子进程 PID | 定位 |
| **starttime** | `/proc/<pid>/stat` 第 22 字段 | **防 PID 重用** |
| cmdline | `/proc/<pid>/cmdline` | 防"别的程序占了这个 PID" |
| root | 启动参数里的 `--root` | 防跨 Root 误杀 |

判定 `is_ours()` 必须**四项全对**才认为是我们的进程。
任一项不符 ⇒ 拒绝操作，报告原因，**绝不 kill**。

## 状态机

```
STOPPED ──start──► STARTING ──healthy──► RUNNING
                      │                     │
                      └──fail──► FAILED     ├── unhealthy ──► UNHEALTHY
                                            └──stop──► STOPPING ──► STOPPED
```

`UNKNOWN` = 无法判断（PID 文件损坏 / 权限不足 / 身份无法确认）。

## Status 只读

`status()` 不创建目录、不启动服务、不改配置。只有 `start/stop/restart` 写状态文件。

## 状态文件位置

```
<root>/ops/service/service.json    ← 本 Root 独有，不是全局固定路径
<root>/ops/service/service.log     ← 服务日志
```
"""

from __future__ import annotations

import json
import os
import signal
import socket
import subprocess
import sys
import time
import urllib.error
import urllib.request
import uuid
from dataclasses import asdict, dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

# ---- 状态 ----
STOPPED = "STOPPED"
STARTING = "STARTING"
RUNNING = "RUNNING"
UNHEALTHY = "UNHEALTHY"
STOPPING = "STOPPING"
FAILED = "FAILED"
UNKNOWN = "UNKNOWN"

# ---- 结果 ----
OK = "OK"
ALREADY_RUNNING = "ALREADY_RUNNING"
ALREADY_STOPPED = "ALREADY_STOPPED"
PORT_IN_USE = "PORT_IN_USE"
START_FAILED = "START_FAILED"
STOP_FAILED = "STOP_FAILED"
IDENTITY_MISMATCH = "IDENTITY_MISMATCH"
REFUSED = "REFUSED"

DEFAULT_PORT = 8011


def _now() -> str:
    return datetime.now(UTC).isoformat()


# ------------------------------------------------------------------ 进程身份


@dataclass(frozen=True)
class ProcessIdentity:
    """进程身份四元组。全部一致才算"是我们的"。"""

    pid: int
    starttime: str          # /proc/<pid>/stat 第 22 字段
    root: str
    port: int

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def _read_stat(pid: int) -> tuple[str, str] | None:
    """读 /proc/<pid>/stat → (state, starttime)。进程不存在返回 None。"""
    try:
        raw = Path(f"/proc/{pid}/stat").read_text(errors="ignore")
    except OSError:
        return None
    # comm 字段可能含空格/括号，从最后一个 ')' 之后切
    idx = raw.rfind(")")
    if idx < 0:
        return None
    parts = raw[idx + 2:].split()
    if len(parts) < 20:
        return None
    state = parts[0]
    starttime = parts[19]      # 第 22 字段（0-based 索引 19）
    return state, starttime


def _read_cmdline(pid: int) -> str:
    try:
        return Path(f"/proc/{pid}/cmdline").read_bytes().replace(
            b"\x00", b" ").decode(errors="ignore").strip()
    except OSError:
        return ""


def process_starttime(pid: int) -> str | None:
    st = _read_stat(pid)
    return st[1] if st else None


def is_process_alive(pid: int) -> bool:
    """进程存在且不是僵尸。"""
    st = _read_stat(pid)
    if st is None:
        return False
    return st[0] not in ("Z", "X")


def verify_identity(expected: ProcessIdentity) -> tuple[bool, str]:
    """★ 核心安全校验：四元组全对才认。

    返回 (ok, reason)。任何一项不符都返回 False 并说明原因 ——
    **调用方据此拒绝操作，绝不 kill**。
    """
    st = _read_stat(expected.pid)
    if st is None:
        return False, f"进程 {expected.pid} 不存在"
    state, starttime = st
    if state in ("Z", "X"):
        return False, f"进程 {expected.pid} 已是僵尸/已退出 (state={state})"
    if starttime != expected.starttime:
        return False, (f"PID {expected.pid} 启动时间不符 —— "
                       f"进程已被重用 (期望 {expected.starttime}, 实际 {starttime})")
    cmd = _read_cmdline(expected.pid)
    if "factory" not in cmd:
        return False, f"进程 {expected.pid} 命令行不含 factory: {cmd[:80]}"
    # Root 校验：启动命令里应带 --root <expected.root>
    if expected.root and expected.root not in cmd:
        return False, (f"进程 {expected.pid} 的 --root 与期望不符 "
                       f"(期望 {expected.root}): {cmd[:120]}")
    return True, ""


def port_in_use(port: int, host: str = "127.0.0.1") -> bool:
    """端口是否被监听（不代表是 Factory）。"""
    s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    s.settimeout(0.3)
    try:
        return s.connect_ex((host, port)) == 0
    except OSError:
        return False
    finally:
        s.close()


def health_ok(port: int, host: str = "127.0.0.1", timeout: float = 2.0) -> bool:
    """HTTP health 探测。只认 Factory 自己的响应格式。"""
    try:
        with urllib.request.urlopen(
                f"http://{host}:{port}/api/health", timeout=timeout) as r:
            data = json.loads(r.read().decode())
            return bool(data.get("ok")) and data.get("service") == "factory-api"
    except (urllib.error.URLError, OSError, ValueError, json.JSONDecodeError):
        return False


# ------------------------------------------------------------------ 状态文件


@dataclass
class ServiceState:
    status: str = STOPPED
    pid: int = 0
    starttime: str = ""
    root: str = ""
    port: int = DEFAULT_PORT
    host: str = "127.0.0.1"
    started_at: str = ""
    stopped_at: str = ""
    last_error: str = ""
    instance_id: str = ""

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, d: dict[str, Any]) -> ServiceState:
        known = {f for f in cls.__dataclass_fields__}
        return cls(**{k: v for k, v in d.items() if k in known})


# ------------------------------------------------------------------ 服务


class LifecycleService:
    """统一的 Factory 服务生命周期管理。

    ★ CLI 与 API **共用本类**，不存在第二套 PID/进程控制逻辑。
    ★ 本类只管 Factory API 服务进程，不管 MCP / Agent 子进程。
    """

    def __init__(self, root: Path | str) -> None:
        self.root = Path(root)
        self.state_dir = self.root / "ops" / "service"
        self.state_file = self.state_dir / "service.json"
        self.log_file = self.state_dir / "service.log"

    # ---------------------------------------------------------- 状态读取
    def _load_state(self) -> ServiceState | None:
        """只读。不存在返回 None；损坏返回 None（调用方按 UNKNOWN 处理）。"""
        if not self.state_file.is_file():
            return None
        try:
            return ServiceState.from_dict(
                json.loads(self.state_file.read_text(encoding="utf-8")))
        except Exception:  # noqa: BLE001
            return None

    def _save_state(self, st: ServiceState) -> None:
        """仅 start/stop/restart 调用（status 不写）。"""
        self.state_dir.mkdir(parents=True, exist_ok=True)
        tmp = self.state_file.with_suffix(".tmp")
        tmp.write_text(json.dumps(st.to_dict(), ensure_ascii=False, indent=2),
                       encoding="utf-8")
        os.replace(tmp, self.state_file)

    def _clear_state(self) -> None:
        try:
            self.state_file.unlink(missing_ok=True)
        except OSError:
            pass

    # ---------------------------------------------------------- 身份
    def expected_identity(self) -> ProcessIdentity | None:
        st = self._load_state()
        if st is None or not st.pid:
            return None
        return ProcessIdentity(pid=st.pid, starttime=st.starttime,
                               root=st.root or str(self.root), port=st.port)

    def is_our_process(self) -> tuple[bool, str]:
        ident = self.expected_identity()
        if ident is None:
            return False, "无状态记录"
        return verify_identity(ident)

    def _state_targets_current_process(self, st: ServiceState | None = None) -> bool:
        """True only when persisted state names this exact process incarnation."""

        state = st if st is not None else self._load_state()
        if state is None or state.pid != os.getpid():
            return False
        return bool(state.starttime) and state.starttime == process_starttime(os.getpid())

    # ---------------------------------------------------------- Status（只读）
    def status(self) -> dict[str, Any]:
        """★ 只读：不建目录、不启动服务、不改配置。

        判定顺序（必须结合真实进程 + HTTP）：
          1. 无状态文件          → STOPPED（或端口被别人占）
          2. 有状态但进程已不在   → STOPPED（残留 PID 文件，不算运行）
          3. 进程在但身份不符     → UNKNOWN（PID 被重用，绝不认）
          4. 身份正确 + health ok → RUNNING
          5. 身份正确 + health 失败→ UNHEALTHY
        """
        st = self._load_state()
        port = st.port if st else DEFAULT_PORT
        host = st.host if st else "127.0.0.1"

        if st is None:
            # 无状态：如果端口有服务，不认领（可能是别人的）
            if port_in_use(port, host):
                return {"status": UNKNOWN, "pid": 0, "port": port,
                        "reason": "端口被占用但无本服务状态记录 —— "
                                  "不认领为 Factory 服务",
                        "owned": False, "readonly": True}
            return {"status": STOPPED, "pid": 0, "port": port,
                    "reason": "未运行", "owned": True, "readonly": True}

        if st.status in (STARTING, STOPPING):
            # 中间态：仍校验进程
            pass

        ok, reason = verify_identity(
            ProcessIdentity(pid=st.pid, starttime=st.starttime,
                            root=st.root or str(self.root), port=port))
        if not ok:
            # ★ 进程不在或身份不符 —— 状态文件是残留
            if "不存在" in reason or "僵尸" in reason:
                return {"status": STOPPED, "pid": 0, "port": port,
                        "reason": f"进程已退出（残留状态文件）: {reason}",
                        "owned": True, "stale_state": True, "readonly": True}
            return {"status": UNKNOWN, "pid": st.pid, "port": port,
                    "reason": f"身份无法确认，拒绝认领: {reason}",
                    "owned": False, "readonly": True}

        if health_ok(port, host):
            return {"status": RUNNING, "pid": st.pid, "port": port,
                    "host": host, "root": st.root, "instance_id": st.instance_id,
                    "started_at": st.started_at, "owned": True,
                    "health": True, "readonly": True}

        return {"status": UNHEALTHY, "pid": st.pid, "port": port,
                "reason": "进程存活但 HTTP health 不可用",
                "owned": True, "health": False, "readonly": True}

    # ---------------------------------------------------------- Start
    def start(self, *, port: int = DEFAULT_PORT, host: str = "127.0.0.1",
              wait: float = 20.0, python: str | None = None) -> dict[str, Any]:
        """后台启动 Factory API 服务。幂等。"""
        # 1) 已有服务？
        cur = self.status()
        if cur["status"] == RUNNING and cur.get("owned"):
            return {"result": ALREADY_RUNNING, **cur,
                    "reason": "服务已在本 Root 运行且健康"}
        if cur["status"] == UNHEALTHY and cur.get("owned"):
            return {"result": ALREADY_RUNNING, **cur,
                    "reason": "服务进程已存在但健康检查失败；"
                              "先 stop 再 start，或检查端口/配置"}
        if cur["status"] == UNKNOWN and not cur.get("owned"):
            # 状态残留但无法确认 —— 允许清理后重启（不 kill 任何进程）
            self._clear_state()

        # 2) 端口检查（★ 端口占用 ≠ Factory 在跑）
        if port_in_use(port, host):
            return {"result": PORT_IN_USE, "status": REFUSED, "port": port,
                    "reason": f"端口 {port} 已被占用（非本 Root 的 Factory 服务）—— "
                              f"拒绝启动，也不会 kill 占用者"}

        # 3) 环境检查
        py = python or sys.executable
        try:
            import uvicorn  # noqa: F401
        except ImportError:
            return {"result": START_FAILED, "status": FAILED,
                    "reason": "缺少 uvicorn —— pip install uvicorn"}

        # 4) 启动
        self.state_dir.mkdir(parents=True, exist_ok=True)
        instance_id = f"svc-{uuid.uuid4().hex[:12]}"
        st = ServiceState(status=STARTING, root=str(self.root), port=port,
                          host=host, started_at=_now(), instance_id=instance_id)
        self._save_state(st)

        # 引导脚本需要能从源码/安装位置 import apps.api.main
        _src = str(Path(__file__).resolve().parents[3])          # .../src
        _proj = str(Path(__file__).resolve().parents[4])         # 项目根（含 apps/）
        bootstrap = (_SERVER_BOOTSTRAP
                     .replace("__SRC__", _src)
                     .replace("__ROOT__", _proj))
        cmd = [py, "-c", bootstrap, str(self.root), str(host), str(port)]
        env = dict(os.environ)
        env["FACTORY_SERVICE_INSTANCE"] = instance_id
        logf = None
        try:
            logf = open(self.log_file, "ab")  # noqa: SIM115
            proc = subprocess.Popen(  # noqa: S603 — 参数为固定模板，root/host/port 经校验
                cmd, stdout=logf, stderr=logf, stdin=subprocess.DEVNULL,
                start_new_session=True, env=env, cwd="/")
        except Exception as exc:  # noqa: BLE001
            self._clear_state()
            return {"result": START_FAILED, "status": FAILED,
                    "reason": f"{type(exc).__name__}: {exc}"}
        finally:
            # ★ 父进程必须关掉自己的日志句柄：
            #   子进程已 dup 了 fd，父进程继续持有会让 Popen 的管道长期存活，
            #   某些场景下（测试进程、被 SIGTERM 的父进程）表现为"退不出去"。
            if logf is not None:
                try:
                    logf.close()
                except OSError:
                    pass

        # 5) 真实进程身份（★ 立刻读 starttime，防 PID 重用）
        st.pid = proc.pid
        st.starttime = process_starttime(proc.pid) or ""
        self._save_state(st)

        # 6) 等健康
        deadline = time.time() + wait
        while time.time() < deadline:
            if proc.poll() is not None:
                # 进程已退出 ⇒ 启动失败，清理
                self._cleanup_failed(st)
                tail = self._log_tail()
                return {"result": START_FAILED, "status": FAILED,
                        "reason": f"服务进程启动后立即退出（exit={proc.returncode}）",
                        "log_tail": tail}
            if health_ok(port, host):
                st.status = RUNNING
                self._save_state(st)
                return {"result": OK, "status": RUNNING, "pid": proc.pid,
                        "port": port, "host": host, "root": str(self.root),
                        "instance_id": instance_id, "owned": True,
                        "health": True}
            time.sleep(0.2)

        # 7) 超时 ⇒ 清理本次创建的进程
        self._cleanup_failed(st)
        return {"result": START_FAILED, "status": FAILED,
                "reason": f"启动超时（{wait}s 内未就绪）",
                "log_tail": self._log_tail()}

    def start_from_running_api(self, *, port: int = DEFAULT_PORT,
                               host: str = "127.0.0.1") -> dict[str, Any]:
        """Idempotent start from inside the API process serving this Root.

        A reachable lifecycle endpoint already proves that an API instance owns
        this Root.  Launching another process would violate the per-Root single
        instance lock, so this method only reports the existing instance and
        never spawns a child or writes lifecycle state.
        """

        st = self._load_state()
        managed = self._state_targets_current_process(st)
        result: dict[str, Any] = {
            "result": ALREADY_RUNNING,
            "status": RUNNING,
            "pid": os.getpid(),
            "port": st.port if managed and st is not None else port,
            "host": st.host if managed and st is not None else host,
            "root": str(self.root),
            "owned": True,
            "self_process": True,
            "managed": managed,
            "health": True,
            "readonly": True,
            "reason": "当前 HTTP 请求已由本 Root 的 API 实例处理；不会启动第二个实例",
        }
        if managed and st is not None:
            result["instance_id"] = st.instance_id
            result["started_at"] = st.started_at
        return result

    def stop_from_running_api(self, *, timeout: float = 15.0) -> dict[str, Any]:
        """Refuse an HTTP request that would terminate its own serving process."""

        st = self._load_state()
        return {
            "result": REFUSED,
            "status": RUNNING,
            "pid": os.getpid(),
            "root": str(self.root),
            "owned": True,
            "self_process": True,
            "managed": self._state_targets_current_process(st),
            "readonly": True,
            "reason": "拒绝通过当前 API 请求停止承载该请求的进程；"
                      "请使用 CLI 或外部 supervisor 执行 stop",
        }

    def restart_from_running_api(self, *, port: int = DEFAULT_PORT,
                                 host: str = "127.0.0.1") -> dict[str, Any]:
        """Refuse self-restart; a second same-Root API would violate the root lock."""

        st = self._load_state()
        return {
            "result": REFUSED,
            "status": RUNNING,
            "pid": os.getpid(),
            "port": st.port if st is not None else port,
            "host": st.host if st is not None else host,
            "root": str(self.root),
            "owned": True,
            "self_process": True,
            "managed": self._state_targets_current_process(st),
            "readonly": True,
            "reason": "拒绝从当前 API 进程内部重启自身；"
                      "请使用 CLI 或外部 supervisor 执行 restart",
        }

    def _cleanup_failed(self, st: ServiceState) -> None:
        """启动失败 ⇒ 杀掉**本次创建的**进程并清状态（不碰别人的）。"""
        if st.pid:
            ok, _ = verify_identity(ProcessIdentity(
                pid=st.pid, starttime=st.starttime,
                root=st.root or str(self.root), port=st.port))
            if ok:
                try:
                    os.kill(st.pid, signal.SIGTERM)
                    for _ in range(25):
                        if not is_process_alive(st.pid):
                            break
                        time.sleep(0.2)
                    if is_process_alive(st.pid):
                        os.kill(st.pid, signal.SIGKILL)
                except OSError:
                    pass
        self._clear_state()

    def _log_tail(self, n: int = 12) -> str:
        try:
            lines = self.log_file.read_text(errors="ignore").splitlines()
            return "\n".join(lines[-n:])
        except OSError:
            return ""

    # ---------------------------------------------------------- Stop
    def stop(self, *, timeout: float = 15.0) -> dict[str, Any]:
        """安全停止。幂等：没在跑返回 ALREADY_STOPPED。"""
        st = self._load_state()
        if st is None:
            return {"result": ALREADY_STOPPED, "status": STOPPED,
                    "reason": "服务未运行"}

        # ★ 最后一道自进程保护：即使状态文件被误写成本进程，也绝不 kill 自己。
        if st.pid == os.getpid():
            return {"result": REFUSED,
                    "status": st.status if st.status in {
                        STARTING, RUNNING, UNHEALTHY, STOPPING, FAILED
                    } else UNKNOWN,
                    "pid": st.pid, "root": str(self.root), "self_process": True,
                    "reason": "★ 拒绝停止当前管理进程自身；"
                              "请从 CLI 或外部 supervisor 执行。"}

        ident = ProcessIdentity(pid=st.pid, starttime=st.starttime,
                                root=st.root or str(self.root), port=st.port)
        ok, reason = verify_identity(ident)
        if not ok:
            # ★ 身份不符：拒绝 kill，只清理自己写下的状态文件
            if "不存在" in reason or "僵尸" in reason:
                self._clear_state()
                return {"result": ALREADY_STOPPED, "status": STOPPED,
                        "reason": f"进程已退出，清理残留状态: {reason}"}
            return {"result": REFUSED, "status": UNKNOWN, "pid": st.pid,
                    "reason": f"★ 拒绝停止：进程身份无法确认（{reason}）。"
                              f"不会 kill 任何进程。"}

        st.status = STOPPING
        self._save_state(st)

        try:
            os.kill(st.pid, signal.SIGTERM)
        except OSError as exc:
            self._clear_state()
            return {"result": ALREADY_STOPPED, "status": STOPPED,
                    "reason": f"发送 SIGTERM 失败（进程可能已退出）: {exc}"}

        # 等待优雅退出
        deadline = time.time() + timeout
        forced = False
        while time.time() < deadline:
            if not is_process_alive(st.pid):
                break
            time.sleep(0.2)
        else:
            # 超时：先再确认身份（防 PID 期间被重用），才允许 SIGKILL
            ok2, _ = verify_identity(ident)
            if ok2:
                of = open(self.state_file.with_suffix(".osig"), "w")  # noqa: SIM115
                of.write(f"sigkill {_now()} reason=graceful_timeout\n")
                of.close()
                try:
                    os.kill(st.pid, signal.SIGKILL)
                except OSError:
                    pass
                forced = True
                for _ in range(25):
                    if not is_process_alive(st.pid):
                        break
                    time.sleep(0.2)

        alive = is_process_alive(st.pid)
        self._clear_state()
        if alive:
            return {"result": STOP_FAILED, "status": UNKNOWN, "pid": st.pid,
                    "reason": "进程仍未退出（SIGKILL 后仍存活）"}

        # 端口释放验证
        wait_port = time.time() + 5
        while time.time() < wait_port and port_in_use(st.port, st.host):
            time.sleep(0.1)

        return {"result": OK, "status": STOPPED, "pid": st.pid,
                "port": st.port, "forced": forced,
                "port_released": not port_in_use(st.port, st.host),
                "reason": "已强制终止（SIGTERM 超时）" if forced else "已优雅停止"}

    # ---------------------------------------------------------- Restart
    def restart(self, *, port: int = DEFAULT_PORT, host: str = "127.0.0.1",
                wait: float = 20.0) -> dict[str, Any]:
        """Stop → Verify → Start → Verify。Stop 失败不继续 Start。"""
        stopped = self.stop()
        if stopped["result"] == REFUSED:
            return {"result": REFUSED, "status": stopped.get("status", UNKNOWN),
                    "reason": f"重启拒绝：停止阶段被安全策略拒绝 —— "
                              f"{stopped.get('reason')}", "stop": stopped}
        if stopped["status"] not in (STOPPED,) or stopped["result"] == STOP_FAILED:
            return {"result": STOP_FAILED, "status": UNKNOWN,
                    "reason": f"重启中止：停止阶段失败 —— {stopped.get('reason')}",
                    "stop": stopped}
        # 确认真的停了
        if port_in_use(port, host):
            return {"result": STOP_FAILED, "status": UNKNOWN,
                    "reason": f"重启中止：端口 {port} 仍被占用",
                    "stop": stopped}

        started = self.start(port=port, host=host, wait=wait)
        return {"result": started["result"], "status": started["status"],
                "stop": stopped, "start": started,
                "reason": "重启成功" if started["result"] == OK
                else f"重启失败：{started.get('reason')}"}


# ------------------------------------------------------------------ 服务引导

_SERVER_BOOTSTRAP = r"""
import sys
sys.path.insert(0, "__SRC__")
sys.path.insert(0, "__ROOT__")
root, host, port = sys.argv[1], sys.argv[2], int(sys.argv[3])
import uvicorn
from apps.api.main import create_app
app = create_app(root)
uvicorn.run(app, host=host, port=port, workers=1, log_level="warning")
"""
