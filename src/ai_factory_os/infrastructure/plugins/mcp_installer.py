"""MCP Server installation lifecycle (T2-C-05A).

This module adds **installation evidence and package lifecycle** around the
existing governance path.  It deliberately does not implement a second MCP
registry or a second session manager:

* the server registry remains ``kernel.plugins.json``;
* process/session state remains ``MCPSessionManager``;
* registration always goes through ``kernel.register_plugin()``;
* updates go through ``kernel.update_plugin_configuration()``;
* uninstall goes through Kernel disable/unregister;
* execution remains ``MCPAdapter`` / ``StdioMCPClient``.

The JSON records under ``<root>/ops/mcp/installations/<plugin_id>/`` are
installation evidence (source, managed files, resolved package version and
rollback history), not a server registry.  Server listing and start/stop never
read those files as authority.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import subprocess
import tempfile
import threading
import uuid
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

try:  # POSIX cross-process lifecycle lock.
    import fcntl
except ImportError:  # pragma: no cover - Windows fallback is thread-only.
    fcntl = None  # type: ignore[assignment]

from ai_factory_os.infrastructure.plugins import kernel as K
from ai_factory_os.infrastructure.plugins.mcp_session_manager import (
    MCPManagerError,
    get_manager,
)
from ai_factory_os.services.governance.audit.audit_event import AuditEvent
from ai_factory_os.services.governance.audit.audit_store import AuditStore

INSTALLATIONS_REL = Path("ops") / "mcp" / "installations"
NPM_CACHE_REL = Path("ops") / "mcp" / "npm-cache"
LOCK_REL = Path("ops") / "mcp" / "install.lock"
RECORD_NAME = "installation.json"

MAX_LIST_ITEMS = 128
MAX_ARG_CHARS = 4096
MAX_ENV_VALUE_CHARS = 8192
MAX_ERROR_CHARS = 4000
DEFAULT_TIMEOUT = 60.0
MIN_TIMEOUT = 1.0
MAX_TIMEOUT = 300.0

MCP_PERMISSIONS = frozenset({"read_files", "write_files"})
LOCAL_WRAPPERS = frozenset({"npx", "npm", "pnpm", "yarn", "bunx"})

_PLUGIN_ID = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:-]{0,127}$")
_PACKAGE = re.compile(r"^(?:@[a-z0-9][a-z0-9._-]*/)?[a-z0-9][a-z0-9._-]*$")
_VERSION = re.compile(r"^(?:latest|next|[0-9][0-9A-Za-z.+_-]{0,63})$")
_ENV_KEY = re.compile(r"^[A-Za-z_][A-Za-z0-9_]{0,127}$")
_PUBLIC_PATH_TOKEN = re.compile(
    r"(?<![\w:./-])(?:~?/|[A-Za-z]:[\\/])[^\s\"'<>]+"
)
_SENSITIVE_KEY = re.compile(
    r"(?:token|secret|password|passwd|api[_-]?key|access[_-]?key|credential|authorization|bearer)",
    re.IGNORECASE,
)
_SECRET_ARG_FLAGS = frozenset({
    "--token", "-token", "--auth-token", "--secret", "--password", "--passwd",
    "--api-key", "--apikey", "--access-key", "--client-secret", "--credential",
    "--authorization", "--bearer",
})

_THREAD_LOCKS: dict[str, threading.RLock] = {}
_THREAD_LOCKS_GUARD = threading.Lock()
_AUDIT_LOCKS: dict[str, threading.RLock] = {}
_AUDIT_LOCKS_GUARD = threading.Lock()


def _sanitize_public(value: Any) -> Any:
    if isinstance(value, str):
        return _PUBLIC_PATH_TOKEN.sub("[path omitted]", value)
    if isinstance(value, dict):
        return {
            str(key): "[redacted]" if _SENSITIVE_KEY.search(str(key)) else _sanitize_public(item)
            for key, item in value.items()
        }
    if isinstance(value, list):
        return [_sanitize_public(item) for item in value]
    return value


class InstallationError(RuntimeError):
    """A stable, client-visible installation lifecycle failure."""

    def __init__(self, code: str, message: str, *, status_code: int = 400,
                 plugin_id: str = "", details: dict[str, Any] | None = None):
        super().__init__(message)
        self.code = code
        self.status_code = int(status_code)
        self.plugin_id = plugin_id
        self.details = details or {}

    def to_dict(self) -> dict[str, Any]:
        out = {"code": self.code, "error": _sanitize_public(str(self))}
        if self.plugin_id:
            out["plugin_id"] = self.plugin_id
        if self.details:
            out["details"] = _sanitize_public(self.details)
        return out


@dataclass
class InstallSpec:
    """Normalized installation request.

    ``env`` contains values for the installed server.  API/CLI responses only
    expose key names, never values.  The Kernel record keeps the values because
    MCPAdapter needs them to launch the server.
    """

    source: str
    package: str = ""
    version: str = ""
    command: str = ""
    server_args: list[str] = field(default_factory=list)
    env: dict[str, str] = field(default_factory=dict)
    permissions: list[str] = field(default_factory=lambda: ["read_files"])
    timeout: float = DEFAULT_TIMEOUT
    name: str = ""


def _now() -> str:
    from datetime import UTC, datetime

    return datetime.now(UTC).isoformat(timespec="seconds")


def _root_path(root: Path | str) -> Path:
    path = Path(root).expanduser().resolve(strict=False)
    if path.exists() and not path.is_dir():
        raise InstallationError("root_invalid", "Factory root 不是目录", status_code=422)
    return path


def _installations_root(root: Path) -> Path:
    base = root / INSTALLATIONS_REL
    root_resolved = root.resolve(strict=False)
    if not base.is_relative_to(root):
        raise InstallationError("managed_path_invalid", "安装目录越出 Factory Root",
                                status_code=500)
    cursor = base
    while cursor != root:
        if cursor.is_symlink():
            raise InstallationError("managed_path_symlink", "安装目录不得经过符号链接",
                                    status_code=500)
        if cursor.parent == cursor:
            break
        cursor = cursor.parent
    if base.resolve(strict=False) != (root_resolved / INSTALLATIONS_REL):
        raise InstallationError("managed_path_symlink", "安装目录不得经过符号链接",
                                status_code=500)
    return base


def _plugin_dir(root: Path, plugin_id: str) -> Path:
    if not _PLUGIN_ID.fullmatch(plugin_id):
        raise InstallationError("plugin_id_invalid", "plugin_id 非法", status_code=422)
    base = _installations_root(root)
    path = base / plugin_id
    if path.is_symlink():
        raise InstallationError(
            "managed_path_symlink", "Plugin 安装目录不得是符号链接",
            status_code=500, plugin_id=plugin_id,
        )
    resolved = path.resolve(strict=False)
    base_resolved = base.resolve(strict=False)
    if resolved.parent != base_resolved or resolved.name != plugin_id:
        raise InstallationError(
            "managed_path_invalid", "Plugin 安装目录校验失败",
            status_code=500, plugin_id=plugin_id,
        )
    return path


def _record_path(root: Path, plugin_id: str) -> Path:
    return _plugin_dir(root, plugin_id) / RECORD_NAME


def _thread_lock_for(path: Path) -> threading.RLock:
    key = str(path.resolve(strict=False))
    with _THREAD_LOCKS_GUARD:
        lock = _THREAD_LOCKS.get(key)
        if lock is None:
            lock = threading.RLock()
            _THREAD_LOCKS[key] = lock
        return lock


@contextmanager
def _lifecycle_lock(root: Path):
    """Serialize install/update/uninstall for one root across CLI/API processes."""

    # Validate the installation tree before creating the lock so a symlinked
    # ops/mcp cannot redirect either the lock or later evidence writes.
    _installations_root(root)
    lock_path = root / LOCK_REL
    try:
        lock_path.parent.mkdir(parents=True, exist_ok=True)
        flags = os.O_RDWR | os.O_CREAT
        if hasattr(os, "O_NOFOLLOW"):
            flags |= os.O_NOFOLLOW
        fd = os.open(lock_path, flags, 0o600)
    except OSError as exc:
        raise InstallationError(
            "installation_lock_unavailable",
            "无法创建 MCP 安装锁",
            status_code=500,
        ) from exc
    try:
        with _thread_lock_for(lock_path):
            if fcntl is not None:
                try:
                    fcntl.flock(fd, fcntl.LOCK_EX)
                except OSError as exc:
                    raise InstallationError(
                        "installation_lock_unavailable",
                        "无法获取 MCP 安装锁",
                        status_code=500,
                    ) from exc
            yield
    finally:
        if fcntl is not None:
            try:
                fcntl.flock(fd, fcntl.LOCK_UN)
            except OSError:
                pass
        os.close(fd)


def _write_json(path: Path, payload: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=str(path.parent), prefix=f".{path.name}.", suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump(payload, handle, ensure_ascii=False, indent=2)
            handle.write("\n")
            handle.flush()
            os.fsync(handle.fileno())
        os.chmod(tmp, 0o600)
        os.replace(tmp, path)
    except Exception:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def _read_record(root: Path, plugin_id: str) -> dict[str, Any] | None:
    path = _record_path(root, plugin_id)
    if not path.exists():
        return None
    if path.is_symlink():
        raise InstallationError(
            "managed_path_symlink", "安装记录文件不得是符号链接",
            status_code=500, plugin_id=plugin_id,
        )
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise InstallationError(
            "installation_record_corrupt",
            f"安装记录损坏: {plugin_id}",
            status_code=500,
            plugin_id=plugin_id,
        ) from exc
    if not isinstance(value, dict):
        raise InstallationError(
            "installation_record_corrupt",
            f"安装记录格式非法: {plugin_id}",
            status_code=500,
            plugin_id=plugin_id,
        )
    return value


def _redact(text: str, secrets: list[str]) -> str:
    out = str(text or "")
    for value in secrets:
        if value:
            out = out.replace(value, "[redacted]")
    return out[:MAX_ERROR_CHARS]


def _run(argv: list[str], *, env: dict[str, str], timeout: float,
         secrets: list[str]) -> subprocess.CompletedProcess[str]:
    try:
        result = subprocess.run(
            argv,
            capture_output=True,
            text=True,
            timeout=timeout,
            env=env,
            check=False,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        raise InstallationError(
            "command_execution_failed",
            f"执行安装命令失败: {type(exc).__name__}",
            status_code=500,
            details={"argv0": argv[0] if argv else ""},
        ) from exc
    if result.returncode != 0:
        detail = _redact((result.stderr or result.stdout or "").strip(), secrets)
        raise InstallationError(
            "command_failed",
            f"命令退出码 {result.returncode}",
            status_code=422,
            details={"argv0": argv[0] if argv else "", "output": detail},
        )
    return result


def _validate_text_list(value: Any, *, field_name: str,
                        max_items: int = MAX_LIST_ITEMS) -> list[str]:
    if value is None:
        return []
    if not isinstance(value, (list, tuple)):
        raise InstallationError(f"{field_name}_invalid", f"{field_name} 必须是数组",
                                status_code=422)
    if len(value) > max_items:
        raise InstallationError(f"{field_name}_too_many", f"{field_name} 项数过多",
                                status_code=422)
    out: list[str] = []
    for item in value:
        if not isinstance(item, str) or "\x00" in item or len(item) > MAX_ARG_CHARS:
            raise InstallationError(f"{field_name}_invalid", f"{field_name} 项非法",
                                    status_code=422)
        out.append(item)
    return out


def _validate_env(value: Any) -> dict[str, str]:
    if value is None:
        return {}
    if not isinstance(value, dict):
        raise InstallationError("env_invalid", "env 必须是对象", status_code=422)
    if len(value) > 64:
        raise InstallationError("env_too_many", "env 项数过多", status_code=422)
    out: dict[str, str] = {}
    for key, raw in value.items():
        key_s = str(key)
        if not _ENV_KEY.fullmatch(key_s):
            raise InstallationError("env_key_invalid", f"环境变量名非法: {key_s}",
                                    status_code=422)
        if not isinstance(raw, str) or "\x00" in raw or "\n" in raw or "\r" in raw:
            raise InstallationError("env_value_invalid", f"环境变量值非法: {key_s}",
                                    status_code=422)
        if len(raw) > MAX_ENV_VALUE_CHARS:
            raise InstallationError("env_value_too_large", f"环境变量值过大: {key_s}",
                                    status_code=422)
        out[key_s] = raw
    return out


def _normalize_spec(plugin_id: str, spec: InstallSpec) -> InstallSpec:
    if not _PLUGIN_ID.fullmatch(plugin_id):
        raise InstallationError("plugin_id_invalid", "plugin_id 非法", status_code=422)
    source = str(spec.source or "").strip().lower()
    if source not in {"npm", "local"}:
        raise InstallationError("source_invalid", "source 必须是 npm 或 local",
                                status_code=422)
    permissions = _validate_text_list(spec.permissions, field_name="permissions")
    if not permissions:
        permissions = ["read_files"]
    unknown = sorted(set(permissions) - MCP_PERMISSIONS)
    if unknown:
        raise InstallationError(
            "permissions_invalid",
            "MCP 安装只允许 read_files / write_files",
            status_code=422,
            details={"permissions": unknown},
        )
    try:
        timeout = float(spec.timeout)
    except (TypeError, ValueError) as exc:
        raise InstallationError("timeout_invalid", "timeout 非法", status_code=422) from exc
    if not MIN_TIMEOUT <= timeout <= MAX_TIMEOUT:
        raise InstallationError("timeout_invalid", "timeout 超出允许范围", status_code=422)
    env = _validate_env(spec.env)
    server_args = _validate_text_list(spec.server_args, field_name="server_args")

    if source == "npm":
        package = str(spec.package or "").strip()
        version = str(spec.version or "latest").strip()
        if not _PACKAGE.fullmatch(package):
            raise InstallationError("package_invalid", "npm 包名非法", status_code=422)
        if not _VERSION.fullmatch(version):
            raise InstallationError(
                "version_invalid",
                "npm 版本只接受 latest/next 或显式版本号；不接受范围、URL、git/file spec",
                status_code=422,
            )
        command = ""
    else:
        package = ""
        version = str(spec.version or "local").strip()
        command = str(spec.command or "").strip()
        if not command or "\x00" in command or len(command) > MAX_ARG_CHARS:
            raise InstallationError("command_required", "local 安装必须提供 command",
                                    status_code=422)
        if Path(command).name in LOCAL_WRAPPERS:
            raise InstallationError(
                "temporary_runner_rejected",
                "local source 不允许 npx/npm/pnpm/yarn/bunx；请使用 npm source 做持久安装",
                status_code=422,
            )
    return InstallSpec(
        source=source,
        package=package,
        version=version,
        command=command,
        server_args=server_args,
        env=env,
        permissions=permissions,
        timeout=timeout,
        name=str(spec.name or "").strip(),
    )


def _request_fingerprint(plugin_id: str, spec: InstallSpec) -> str:
    payload = {
        "plugin_id": plugin_id,
        "source": spec.source,
        "package": spec.package,
        "version": spec.version,
        "command": spec.command,
        "server_args": spec.server_args,
        "env": spec.env,
        "permissions": sorted(spec.permissions),
        "timeout": spec.timeout,
        "name": spec.name,
    }
    raw = json.dumps(payload, ensure_ascii=False, sort_keys=True).encode("utf-8")
    return hashlib.sha256(raw).hexdigest()


def _runtime_versions(secrets: list[str]) -> dict[str, str]:
    node = shutil.which("node")
    npm = shutil.which("npm")
    if not node or not npm:
        raise InstallationError(
            "runtime_missing",
            "npm 安装需要 Node.js 与 npm",
            status_code=422,
            details={"node": bool(node), "npm": bool(npm)},
        )
    env = os.environ.copy()
    node_ver = _run([node, "--version"], env=env, timeout=10, secrets=secrets).stdout.strip()
    npm_ver = _run([npm, "--version"], env=env, timeout=10, secrets=secrets).stdout.strip()
    return {"node_path": node, "node_version": node_ver,
            "npm_path": npm, "npm_version": npm_ver}


def _npm_env(root: Path, secrets: list[str]) -> dict[str, str]:
    cache = root / NPM_CACHE_REL
    if cache.is_symlink():
        raise InstallationError("managed_path_symlink", "npm cache 不得是符号链接",
                                status_code=500)
    expected = root.resolve(strict=False) / NPM_CACHE_REL
    if cache.resolve(strict=False) != expected:
        raise InstallationError("managed_path_symlink", "npm cache 路径越出 Factory Root",
                                status_code=500)
    cache.mkdir(parents=True, exist_ok=True)
    env = os.environ.copy()
    env.update({
        "npm_config_cache": str(cache),
        "npm_config_update_notifier": "false",
        "npm_config_fund": "false",
        "npm_config_audit": "false",
        "npm_config_ignore_scripts": "true",
        "NO_COLOR": "1",
    })
    return env


def _resolve_npm_version(npm: str, spec: InstallSpec, env: dict[str, str],
                         secrets: list[str]) -> str:
    result = _run(
        [npm, "view", f"{spec.package}@{spec.version}", "version", "--json"],
        env=env,
        timeout=45,
        secrets=secrets,
    )
    raw = (result.stdout or "").strip()
    try:
        value = json.loads(raw)
    except ValueError:
        value = raw.strip('"')
    if isinstance(value, list):
        value = value[-1] if value else ""
    version = str(value or "").strip()
    if not version:
        raise InstallationError("package_version_unresolved", "无法解析 npm 包版本",
                                status_code=422)
    return version


def _local_command_evidence(root: Path, command: str) -> dict[str, Any]:
    candidate = Path(command).expanduser()
    if candidate.is_absolute() or "/" in command or os.sep in command:
        resolved = candidate.resolve(strict=False)
    else:
        found = shutil.which(command)
        if not found:
            raise InstallationError("command_not_found", f"命令不存在: {command}",
                                    status_code=422)
        resolved = Path(found).resolve(strict=False)
    try:
        st = resolved.stat()
    except OSError as exc:
        raise InstallationError("command_not_found", f"命令不存在: {command}",
                                status_code=422) from exc
    if not resolved.is_file() or not os.access(resolved, os.X_OK):
        raise InstallationError("command_not_executable", f"命令不可执行: {command}",
                                status_code=422)
    evidence: dict[str, Any] = {
        "path": str(resolved),
        "size": int(st.st_size),
        "mtime": int(st.st_mtime),
    }
    if st.st_size <= 16 * 1024 * 1024:
        digest = hashlib.sha256()
        with resolved.open("rb") as handle:
            for chunk in iter(lambda: handle.read(1024 * 1024), b""):
                digest.update(chunk)
        evidence["sha256"] = digest.hexdigest()
    return evidence


def _package_metadata(package_root: Path, expected_name: str) -> dict[str, Any]:
    manifest = package_root / "package.json"
    try:
        payload = json.loads(manifest.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise InstallationError("package_metadata_invalid", "安装包缺少有效 package.json",
                                status_code=500) from exc
    if not isinstance(payload, dict) or str(payload.get("name") or "") != expected_name:
        raise InstallationError("package_metadata_mismatch", "安装包名称与请求不一致",
                                status_code=500)
    version = str(payload.get("version") or "").strip()
    if not version:
        raise InstallationError("package_metadata_invalid", "安装包缺少 version",
                                status_code=500)
    bin_value = payload.get("bin")
    if isinstance(bin_value, str):
        bin_rel = bin_value
    elif isinstance(bin_value, dict) and bin_value:
        preferred = expected_name.split("/")[-1]
        bin_rel = str(bin_value.get(preferred) or next(iter(bin_value.values())))
    else:
        raise InstallationError("package_bin_missing", "安装包没有可执行 bin",
                                status_code=422)
    bin_path = (package_root / bin_rel).resolve(strict=False)
    if not bin_path.is_relative_to(package_root.resolve(strict=False)):
        raise InstallationError("package_bin_escape", "安装包 bin 越出包目录",
                                status_code=422)
    if not bin_path.is_file():
        raise InstallationError("package_bin_missing", "安装包 bin 文件不存在",
                                status_code=500)
    return {"name": expected_name, "version": version, "bin_path": bin_path,
            "package_root": package_root, "manifest": payload}


def _version_tuple(value: str) -> tuple[int, int, int] | None:
    match = re.match(r"^v?(\d+)(?:\.(\d+))?(?:\.(\d+))?", str(value).strip())
    if not match:
        return None
    return tuple(int(part or 0) for part in match.groups())


def _node_engine_compatible(engines: Any, node_version: str) -> tuple[bool, str]:
    """Check the common npm ``engines.node`` forms without adding a dependency.

    Unknown range syntax is recorded but not treated as a hard failure.  A
    clearly parsed minimum (``>=24``, ``^24``, ``24.x``) is enforced.
    """

    if not isinstance(engines, dict):
        return True, ""
    raw = str(engines.get("node") or "").strip()
    if not raw:
        return True, ""
    actual = _version_tuple(node_version)
    match = re.fullmatch(r"(>=|\^|~)?\s*v?(\d+)(?:\.(\d+|x|\*))?(?:\.(\d+|x|\*))?",
                         raw)
    if actual is None or match is None:
        return True, ""
    minimum = (
        int(match.group(2)),
        int(match.group(3)) if match.group(3) and match.group(3).isdigit() else 0,
        int(match.group(4)) if match.group(4) and match.group(4).isdigit() else 0,
    )
    major_only = match.group(3) in (None, "x", "*")
    if major_only:
        ok = actual[0] == minimum[0] if match.group(1) in (None, "^", "~") else actual[0] >= minimum[0]
    else:
        ok = actual >= minimum
    return ok, raw


def _probe_payload(spec: InstallSpec, payload: dict[str, Any]) -> dict[str, Any]:
    """Start the installed server once, initialize, list tools, and stop.

    This is installation evidence, not a persistent runtime start.  The
    subprocess is always disconnected in ``finally``.
    """

    from ai_factory_os.plugins.mcp.client import MCPConnectionError, MCPToolError, StdioMCPClient

    secrets = list(spec.env.values())
    client = StdioMCPClient(
        command=str(payload["command"]),
        args=[str(x) for x in payload["command_args"]],
        timeout=float(spec.timeout),
        env=dict(spec.env),
    )
    try:
        client.connect()
        tools = client.list_tools()
        names = [str(getattr(tool, "name", "")) for tool in tools]
        return {
            "protocol": "stdio",
            "initialized": True,
            "tool_count": len(names),
            "tools": names[:64],
            "tools_truncated": len(names) > 64,
        }
    except (MCPConnectionError, MCPToolError, OSError, ValueError) as exc:
        raise InstallationError(
            "installation_probe_failed",
            "安装包无法通过 MCP initialize/tools/list 探活: "
            + _redact(f"{type(exc).__name__}: {exc}", secrets),
            status_code=422,
        ) from exc
    except Exception as exc:
        raise InstallationError(
            "installation_probe_failed",
            "安装包探活失败: " + _redact(f"{type(exc).__name__}: {exc}", secrets),
            status_code=422,
        ) from exc
    finally:
        client.disconnect()


def _cleanup_payload(root: Path, plugin_id: str, payload: dict[str, Any] | None) -> None:
    """Remove only directories created for a failed transaction."""

    if not payload:
        return
    plugin_dir = _plugin_dir(root, plugin_id).resolve(strict=False)
    for path in payload.get("managed_paths") or []:
        candidate = Path(path).resolve(strict=False)
        if candidate.parent != plugin_dir or candidate.name in {"", ".", ".."}:
            continue
        if candidate.exists() and candidate.is_dir():
            shutil.rmtree(candidate, ignore_errors=True)


def _install_npm_payload(root: Path, plugin_id: str, spec: InstallSpec,
                         actor: str) -> dict[str, Any]:
    secrets = list(spec.env.values())
    runtime = _runtime_versions(secrets)
    env = _npm_env(root, secrets)
    resolved_requested = _resolve_npm_version(runtime["npm_path"], spec, env, secrets)

    plugin_dir = _plugin_dir(root, plugin_id)
    plugin_dir.mkdir(parents=True, exist_ok=True)
    staging = plugin_dir / f".staging-{uuid.uuid4().hex}"
    staging.mkdir(mode=0o700)
    final_dir: Path | None = None
    try:
        _run(
            [
                runtime["npm_path"], "install",
                "--prefix", str(staging),
                "--ignore-scripts",
                "--no-audit",
                "--no-fund",
                f"{spec.package}@{resolved_requested}",
            ],
            env=env,
            timeout=max(120.0, spec.timeout * 3),
            secrets=secrets,
        )
        package_root = staging / "node_modules" / Path(*spec.package.split("/"))
        meta = _package_metadata(package_root, spec.package)
        if meta["version"] != resolved_requested:
            raise InstallationError("package_version_mismatch", "安装版本与解析版本不一致",
                                    status_code=500)
        compatible, engine_range = _node_engine_compatible(
            meta["manifest"].get("engines"), runtime["node_version"]
        )
        if not compatible:
            raise InstallationError(
                "runtime_incompatible",
                f"包要求 Node {engine_range}，当前为 {runtime['node_version']}",
                status_code=422,
            )
        safe_version = re.sub(r"[^A-Za-z0-9._-]+", "_", meta["version"])
        final_dir = plugin_dir / f"{safe_version}-{uuid.uuid4().hex[:10]}"
        os.replace(staging, final_dir)
        package_root = final_dir / "node_modules" / Path(*spec.package.split("/"))
        meta = _package_metadata(package_root, spec.package)
        bin_path = meta["bin_path"]
        if bin_path.suffix.lower() in {".js", ".mjs", ".cjs"}:
            command = runtime["node_path"]
            command_args = [str(bin_path), *spec.server_args]
        else:
            command = str(bin_path)
            command_args = list(spec.server_args)
        return {
            "runtime": runtime,
            "resolved_version": meta["version"],
            "requested_resolved_version": resolved_requested,
            "install_dir": final_dir,
            "package_root": package_root,
            "command": command,
            "command_args": command_args,
            "managed_paths": [final_dir],
            "evidence": {
                "package_json": str(package_root / "package.json"),
                "bin_path": str(bin_path),
                "npm_cache": str(root / NPM_CACHE_REL),
                "node_version": runtime["node_version"],
                "npm_version": runtime["npm_version"],
                "engines_node": engine_range or None,
            },
            "actor": actor,
        }
    except Exception:
        if staging.exists():
            shutil.rmtree(staging, ignore_errors=True)
        if final_dir is not None and final_dir.exists():
            shutil.rmtree(final_dir, ignore_errors=True)
        raise


def _install_local_payload(root: Path, plugin_id: str, spec: InstallSpec,
                           actor: str) -> dict[str, Any]:
    evidence = _local_command_evidence(root, spec.command)
    command = str(evidence["path"])
    return {
        "runtime": {"local_command": True},
        "resolved_version": spec.version or "local",
        "requested_resolved_version": spec.version or "local",
        "install_dir": None,
        "package_root": None,
        "command": command,
        "command_args": list(spec.server_args),
        "managed_paths": [],
        "evidence": {"local_command": evidence},
        "actor": actor,
    }


def _plugin_configuration(plugin_id: str, spec: InstallSpec,
                          payload: dict[str, Any]) -> dict[str, Any]:
    install_dir = payload.get("install_dir")
    return {
        "command": payload["command"],
        "args": list(payload["command_args"]),
        "env": dict(spec.env),
        "timeout": float(spec.timeout),
        "installation": {
            "managed_by": "mcp_installer",
            "source": spec.source,
            "package": spec.package or None,
            "requested_version": spec.version,
            "installed_version": payload["resolved_version"],
            "install_dir": str(install_dir) if install_dir is not None else None,
        },
    }


def _record_rel_paths(root: Path, paths: list[Path]) -> list[str]:
    out = []
    for path in paths:
        resolved = path.resolve(strict=False)
        if not resolved.is_relative_to(root.resolve(strict=False)):
            raise InstallationError("managed_path_outside_root", "安装目录越出 Factory Root",
                                    status_code=500)
        out.append(str(resolved.relative_to(root.resolve(strict=False))))
    return out


def _base_record(plugin_id: str, spec: InstallSpec, fingerprint: str,
                 actor: str) -> dict[str, Any]:
    return {
        "schema_version": 1,
        "plugin_id": plugin_id,
        "source": spec.source,
        "package": spec.package or None,
        "requested_version": spec.version,
        "installed_version": None,
        "status": "PENDING",
        "request_fingerprint": fingerprint,
        "permissions": sorted(spec.permissions),
        "timeout": spec.timeout,
        "env_keys": sorted(spec.env),
        "server_args": list(spec.server_args),
        "name": spec.name or plugin_id,
        "request_name": spec.name,
        "request_command": spec.command,
        "command": None,
        "command_args_count": 0,
        "install_dir": None,
        "package_root": None,
        "managed_paths": [],
        "evidence": {},
        "created_by": actor,
        "created_at": _now(),
        "updated_at": _now(),
        "history": [],
        "error": None,
    }


def _record_from_payload(record: dict[str, Any], root: Path, spec: InstallSpec,
                         payload: dict[str, Any], action: str, actor: str) -> dict[str, Any]:
    install_dir = payload.get("install_dir")
    package_root = payload.get("package_root")
    old_paths = list(record.get("managed_paths") or [])
    new_paths = _record_rel_paths(root, list(payload.get("managed_paths") or []))
    record.update({
        "status": "INSTALLED",
        "installed_version": payload["resolved_version"],
        "command": payload["command"],
        "command_args_count": len(payload["command_args"]),
        "install_dir": str(install_dir.relative_to(root.resolve(strict=False)))
        if install_dir is not None else None,
        "package_root": str(package_root.relative_to(root.resolve(strict=False)))
        if package_root is not None else None,
        "managed_paths": sorted(set(old_paths) | set(new_paths)),
        "evidence": {**(payload.get("evidence") or {}),
                     "probe": dict(payload.get("probe") or {})},
        "updated_at": _now(),
        "error": None,
    })
    record.setdefault("history", []).append({
        "action": action,
        "at": _now(),
        "actor": actor,
        "source": spec.source,
        "package": spec.package or None,
        "requested_version": spec.version,
        "installed_version": payload["resolved_version"],
        "install_dir": record.get("install_dir"),
    })
    return record


def _failure_record(existing: dict[str, Any] | None, plugin_id: str,
                    spec: InstallSpec, fingerprint: str, actor: str,
                    action: str, exc: Exception) -> dict[str, Any]:
    record = dict(existing or _base_record(plugin_id, spec, fingerprint, actor))
    record["status"] = "FAILED"
    record["updated_at"] = _now()
    record["error"] = {
        "action": action,
        "at": _now(),
        "type": type(exc).__name__,
        "code": getattr(exc, "code", "installation_failed"),
        "message": _redact(str(exc), list(spec.env.values())),
    }
    record.setdefault("history", []).append({
        "action": f"{action}_failed",
        "at": _now(),
        "actor": actor,
        "error": record["error"]["code"],
    })
    return record


def _audit_lock(root: Path) -> threading.RLock:
    key = str((root / "audit" / "audit_events.json").resolve(strict=False))
    with _AUDIT_LOCKS_GUARD:
        lock = _AUDIT_LOCKS.get(key)
        if lock is None:
            lock = threading.RLock()
            _AUDIT_LOCKS[key] = lock
        return lock


def _audit(root: Path, event: str, payload: dict[str, Any], *,
           request_id: str = "") -> None:
    """Write installer evidence to the authoritative AuditStore.

    This path is strict: a successful install must not be reported when its
    audit event could not be persisted.  Callers handling an earlier failure use
    ``_audit_failure`` so the original error remains authoritative.
    """

    audit_file = root / "audit" / "audit_events.json"
    clean = dict(payload)
    clean["request_id"] = request_id or str(clean.get("plugin_id") or "")
    failed = "FAILED" in event
    event_obj = AuditEvent.create(
        event,
        trace_id=clean["request_id"],
        actor_type="user" if clean.get("actor") not in (None, "", "cli", "system") else "system",
        actor_id=str(clean.get("actor") or "mcp_installer"),
        action=f"mcp.installation.{event.removeprefix('MCP_').lower()}",
        source="mcp_installer",
        decision="deny" if failed else "allow",
        decision_reason=str(clean.get("error") or "")[:400] if failed else "",
        policy="mcp_installation_lifecycle",
        policy_result="deny" if failed else "allow",
        result={"ok": not failed},
        status="failed" if failed else "success",
        evidence=[clean],
        metadata={"mcp_installation": clean},
    )
    with _audit_lock(root):
        try:
            store = AuditStore(workspace=None, file=str(audit_file))
            written = store.append(event_obj, strict=True)
            if store.get(written.audit_id) is None:
                raise InstallationError(
                    "installation_audit_unavailable",
                    "安装审计无法确认落盘",
                    status_code=500,
                )
        except InstallationError:
            raise
        except Exception as exc:
            raise InstallationError(
                "installation_audit_unavailable",
                f"安装审计无法落盘: {type(exc).__name__}",
                status_code=500,
            ) from exc


def _audit_failure(root: Path, event: str, payload: dict[str, Any], *,
                   request_id: str = "") -> None:
    try:
        _audit(root, event, payload, request_id=request_id)
    except Exception as exc:
        import logging

        logging.getLogger(__name__).warning(
            "MCP installation failure audit unavailable (%s): %s", event, exc,
            exc_info=True,
        )


def install_mcp_server(root: Path | str, plugin_id: str, spec: InstallSpec,
                       *, actor: str = "cli", request_id: str = "") -> dict[str, Any]:
    """Install package/local command, register via Kernel, and verify evidence.

    The server is **never started** here.  Installation and execution are
    separate operations; start/stop remains the MCP Session Manager's job.
    """

    root_path = _root_path(root)
    spec = _normalize_spec(plugin_id, spec)
    fingerprint = _request_fingerprint(plugin_id, spec)
    with _lifecycle_lock(root_path):
        existing_record = _read_record(root_path, plugin_id)
        existing_plugin = K.get_plugin(root_path, plugin_id)
        if existing_record and existing_record.get("status") == "INSTALLED":
            if existing_record.get("request_fingerprint") != fingerprint:
                raise InstallationError(
                    "installation_conflict",
                    "该 plugin_id 已有不同来源/版本的安装；请使用 update",
                    status_code=409,
                    plugin_id=plugin_id,
                )
            if existing_plugin is None:
                raise InstallationError(
                    "installation_record_desync",
                    "安装记录存在但 Plugin Kernel 记录缺失；请修复或卸载",
                    status_code=409,
                    plugin_id=plugin_id,
                )
            result = public_installation(existing_record, root_path, reveal_paths=False)
            result.update({"ok": True, "created": False, "idempotent": True})
            return result
        if existing_plugin is not None:
            raise InstallationError(
                "unmanaged_plugin_exists",
                "Plugin 已由 Kernel 注册但不是本安装器管理的记录",
                status_code=409,
                plugin_id=plugin_id,
            )

        created_plugin = False
        payload: dict[str, Any] | None = None
        try:
            _audit(root_path, "MCP_INSTALL_STARTED", {
                "plugin_id": plugin_id,
                "source": spec.source,
                "package": spec.package or None,
                "requested_version": spec.version,
                "actor": actor,
                "env_keys": sorted(spec.env),
            }, request_id=request_id)
            payload = (_install_npm_payload(root_path, plugin_id, spec, actor)
                       if spec.source == "npm"
                       else _install_local_payload(root_path, plugin_id, spec, actor))
            payload["probe"] = _probe_payload(spec, payload)
            config = _plugin_configuration(plugin_id, spec, payload)
            K.register_plugin(
                root_path,
                plugin_id=plugin_id,
                name=spec.name or plugin_id,
                version=payload["resolved_version"],
                type="mcp",
                vendor="mcp",
                description=f"Installed MCP server ({spec.source})",
                permissions=list(spec.permissions),
                configuration_schema={
                    "command": "str",
                    "args": "list[str]",
                    "env": "object[str,str]",
                    "timeout": "float",
                },
                configuration=config,
            )
            created_plugin = True
            verified = K.get_plugin(root_path, plugin_id)
            if verified is None or str(verified.get("type")) != "mcp":
                raise InstallationError(
                    "registration_verification_failed",
                    "Kernel 注册后无法回读 MCP Plugin",
                    status_code=500,
                    plugin_id=plugin_id,
                )
            record = _record_from_payload(
                _base_record(plugin_id, spec, fingerprint, actor),
                root_path, spec, payload, "install", actor,
            )
            _write_json(_record_path(root_path, plugin_id), record)
            _audit(root_path, "MCP_INSTALLED", {
                "plugin_id": plugin_id,
                "source": spec.source,
                "package": spec.package or None,
                "installed_version": payload["resolved_version"],
                "actor": actor,
                "managed_paths": record["managed_paths"],
                "probe": dict(payload.get("probe") or {}),
            }, request_id=request_id)
            result = public_installation(record, root_path, reveal_paths=False)
            result.update({"ok": True, "created": True, "idempotent": False})
            return result
        except Exception as exc:
            if created_plugin:
                try:
                    current = K.get_plugin(root_path, plugin_id)
                    if current is not None and current.get("status") != "ENABLED":
                        K.unregister_plugin(root_path, plugin_id)
                except Exception as rollback_exc:  # noqa: BLE001 - logged, not hidden
                    _audit_failure(root_path, "MCP_INSTALL_ROLLBACK_FAILED", {
                        "plugin_id": plugin_id,
                        "error": f"{type(rollback_exc).__name__}: {rollback_exc}"[:400],
                    }, request_id=request_id)
            _cleanup_payload(root_path, plugin_id, payload)
            failure = _failure_record(
                existing_record, plugin_id, spec, fingerprint, actor, "install", exc,
            )
            try:
                _write_json(_record_path(root_path, plugin_id), failure)
            except Exception as record_exc:  # noqa: BLE001 - original error wins
                _audit_failure(root_path, "MCP_INSTALL_EVIDENCE_FAILED", {
                    "plugin_id": plugin_id,
                    "error": f"{type(record_exc).__name__}: {record_exc}"[:400],
                }, request_id=request_id)
            _audit_failure(root_path, "MCP_INSTALL_FAILED", {
                "plugin_id": plugin_id,
                "source": spec.source,
                "package": spec.package or None,
                "actor": actor,
                "error": failure["error"]["message"],
            }, request_id=request_id)
            if isinstance(exc, InstallationError):
                exc.plugin_id = plugin_id
                raise
            raise InstallationError(
                "installation_failed", str(exc), status_code=500, plugin_id=plugin_id,
            ) from exc


def _stop_if_running(root: Path, plugin_id: str) -> bool:
    try:
        manager = get_manager(root)
        state = manager.get_server_status(plugin_id).get("state")
        if state == "RUNNING":
            manager.stop_server(plugin_id, reason="installation_update")
            return True
    except MCPManagerError:
        return False
    except Exception as exc:
        raise InstallationError(
            "server_stop_failed",
            f"更新前停止运行中 Server 失败: {type(exc).__name__}: {exc}",
            status_code=500,
            plugin_id=plugin_id,
        ) from exc
    return False


def update_mcp_server(root: Path | str, plugin_id: str,
                      spec: InstallSpec | None = None, *,
                      overrides: dict[str, Any] | None = None,
                      actor: str = "cli", request_id: str = "") -> dict[str, Any]:
    """Install a new payload first, then atomically switch Kernel configuration.

    The previous version directory is retained for rollback.  If the new server
    cannot be started, the previous Kernel configuration is restored.
    """

    root_path = _root_path(root)
    with _lifecycle_lock(root_path):
        record = _read_record(root_path, plugin_id)
        if record is None or record.get("status") != "INSTALLED":
            raise InstallationError(
                "installation_not_found",
                "未找到由安装器管理的 MCP Server",
                status_code=404,
                plugin_id=plugin_id,
            )
        current = K.get_plugin(root_path, plugin_id)
        if current is None:
            raise InstallationError(
                "installation_record_desync",
                "安装记录存在但 Plugin Kernel 记录缺失",
                status_code=409,
                plugin_id=plugin_id,
            )

        requested = spec or InstallSpec(
            source=str(record.get("source") or ""),
            package=str(record.get("package") or ""),
            version=str(record.get("requested_version") or ""),
            command=str(record.get("request_command") or ""),
            server_args=list(record.get("server_args") or []),
            env={},
            permissions=list(record.get("permissions") or ["read_files"]),
            timeout=float(record.get("timeout") or DEFAULT_TIMEOUT),
            name=str(record.get("request_name") or ""),
        )
        env_explicit = bool(overrides and "env" in overrides and overrides["env"] is not None)
        if overrides:
            allowed = {
                "source", "package", "version", "command", "server_args",
                "env", "permissions", "timeout", "name",
            }
            unknown = sorted(set(overrides) - allowed)
            if unknown:
                raise InstallationError(
                    "update_field_invalid",
                    f"update 不支持字段: {', '.join(unknown)}",
                    status_code=422,
                    plugin_id=plugin_id,
                )
            for key in allowed:
                if key in overrides and overrides[key] is not None:
                    setattr(requested, key, overrides[key])
        requested = _normalize_spec(plugin_id, requested)
        if requested.source != record.get("source"):
            raise InstallationError(
                "source_change_unsupported",
                "本轮 update 不允许改变 source；请卸载后重新安装",
                status_code=409,
                plugin_id=plugin_id,
            )
        if requested.env == {} and not env_explicit:
            existing_cfg = current.get("configuration") or {}
            stored_env = existing_cfg.get("env") if isinstance(existing_cfg, dict) else {}
            if isinstance(stored_env, dict):
                requested.env = {str(k): str(v) for k, v in stored_env.items()}
        new_fingerprint = _request_fingerprint(plugin_id, requested)
        if new_fingerprint == record.get("request_fingerprint") and record.get("status") == "INSTALLED":
            result = public_installation(record, root_path, reveal_paths=False)
            result.update({"ok": True, "updated": False, "idempotent": True})
            return result

        was_running = False
        old_config = dict(current.get("configuration") or {})
        old_version = str(current.get("version") or "")
        old_record = json.loads(json.dumps(record))
        payload: dict[str, Any] | None = None
        try:
            payload = (_install_npm_payload(root_path, plugin_id, requested, actor)
                       if requested.source == "npm"
                       else _install_local_payload(root_path, plugin_id, requested, actor))
            payload["probe"] = _probe_payload(requested, payload)
            new_config = _plugin_configuration(plugin_id, requested, payload)
            was_running = _stop_if_running(root_path, plugin_id)
            K.update_plugin_configuration(
                root_path,
                plugin_id,
                version=payload["resolved_version"],
                configuration=new_config,
                actor=actor,
                note="MCP installation update",
            )
            verified = K.get_plugin(root_path, plugin_id)
            if verified is None or str((verified.get("configuration") or {}).get("command") or "") != payload["command"]:
                raise InstallationError(
                    "update_verification_failed",
                    "Kernel 更新后无法回读新 MCP 配置",
                    status_code=500,
                    plugin_id=plugin_id,
                )
            if was_running:
                started = get_manager(root_path).start_server(plugin_id)
                if not started.get("ok"):
                    raise InstallationError(
                        "updated_server_start_failed",
                        f"新版本启动失败: {started.get('error')}",
                        status_code=500,
                        plugin_id=plugin_id,
                    )
            record = _record_from_payload(
                record, root_path, requested, payload, "update", actor,
            )
            record["request_fingerprint"] = new_fingerprint
            record["source"] = requested.source
            record["package"] = requested.package or None
            record["name"] = requested.name or plugin_id
            record["requested_version"] = requested.version
            record["request_command"] = requested.command
            record["request_name"] = requested.name
            record["server_args"] = list(requested.server_args)
            record["permissions"] = sorted(requested.permissions)
            record["timeout"] = requested.timeout
            record["env_keys"] = sorted(requested.env)
            _write_json(_record_path(root_path, plugin_id), record)
            _audit(root_path, "MCP_UPDATED", {
                "plugin_id": plugin_id,
                "source": requested.source,
                "package": requested.package or None,
                "from_version": record.get("history", [{}])[-2].get("installed_version")
                if len(record.get("history", [])) >= 2 else old_version,
                "to_version": payload["resolved_version"],
                "actor": actor,
                "probe": dict(payload.get("probe") or {}),
            }, request_id=request_id)
            result = public_installation(record, root_path, reveal_paths=False)
            result.update({"ok": True, "updated": True, "idempotent": False,
                           "restarted": was_running})
            return result
        except Exception as exc:
            rollback_error = ""
            try:
                if was_running:
                    # A failure may happen after the new version was started
                    # (record/audit persistence).  Never leave the new process
                    # running while restoring the old Kernel configuration.
                    _stop_if_running(root_path, plugin_id)
                K.update_plugin_configuration(
                    root_path,
                    plugin_id,
                    version=old_version,
                    configuration=old_config,
                    actor=actor,
                    note="rollback after failed MCP update",
                )
                if was_running:
                    restarted = get_manager(root_path).start_server(plugin_id)
                    if not restarted.get("ok"):
                        rollback_error = str(restarted.get("error") or "restart failed")
            except Exception as rollback_exc:  # noqa: BLE001 - reported below
                rollback_error = f"{type(rollback_exc).__name__}: {rollback_exc}"
            _cleanup_payload(root_path, plugin_id, payload)
            record = old_record
            record.setdefault("history", []).append({
                "action": "update_failed",
                "at": _now(),
                "actor": actor,
                "requested_version": requested.version,
                "error": getattr(exc, "code", "update_failed"),
                "rollback_error": rollback_error or None,
            })
            record["updated_at"] = _now()
            record["error"] = {
                "action": "update",
                "at": _now(),
                "code": getattr(exc, "code", "update_failed"),
                "message": _redact(str(exc), list(requested.env.values())),
                "rolled_back": not bool(rollback_error),
                "rollback_error": rollback_error or None,
            }
            _write_json(_record_path(root_path, plugin_id), record)
            _audit_failure(root_path, "MCP_UPDATE_FAILED", {
                "plugin_id": plugin_id,
                "actor": actor,
                "error": record["error"]["message"],
                "rolled_back": record["error"]["rolled_back"],
            }, request_id=request_id)
            if isinstance(exc, InstallationError):
                exc.plugin_id = plugin_id
                raise
            raise InstallationError(
                "update_failed", str(exc), status_code=500, plugin_id=plugin_id,
            ) from exc


def _safe_managed_dir(root: Path, plugin_id: str) -> Path:
    path = _plugin_dir(root, plugin_id).resolve(strict=False)
    base = _installations_root(root).resolve(strict=False)
    if path.parent != base or path.name != plugin_id:
        raise InstallationError("managed_path_invalid", "安装目录校验失败",
                                status_code=500, plugin_id=plugin_id)
    return path


def uninstall_mcp_server(root: Path | str, plugin_id: str, *,
                         actor: str = "cli", request_id: str = "") -> dict[str, Any]:
    """Stop, unregister and remove only installer-managed files for a plugin."""

    root_path = _root_path(root)
    with _lifecycle_lock(root_path):
        record = _read_record(root_path, plugin_id)
        if record is None or record.get("status") not in {"INSTALLED", "FAILED"}:
            raise InstallationError(
                "installation_not_found",
                "未找到由安装器管理的 MCP Server",
                status_code=404,
                plugin_id=plugin_id,
            )
        stopped = False
        try:
            stopped = _stop_if_running(root_path, plugin_id)
            current = K.get_plugin(root_path, plugin_id)
            if current is not None:
                if current.get("status") == "ENABLED":
                    K.plugin_status(root_path, plugin_id, target="DISABLED", actor=actor)
                K.unregister_plugin(root_path, plugin_id)
            managed_dir = _safe_managed_dir(root_path, plugin_id)
            if managed_dir.exists():
                shutil.rmtree(managed_dir)
            _audit(root_path, "MCP_UNINSTALLED", {
                "plugin_id": plugin_id,
                "actor": actor,
                "stopped": stopped,
                "source": record.get("source"),
                "managed_paths": record.get("managed_paths") or [],
            }, request_id=request_id)
            return {
                "ok": True,
                "plugin_id": plugin_id,
                "uninstalled": True,
                "stopped": stopped,
                "source": record.get("source"),
                "shared_npm_cache_preserved": True,
            }
        except Exception as exc:
            try:
                record.setdefault("history", []).append({
                    "action": "uninstall_failed",
                    "at": _now(),
                    "actor": actor,
                    "error": getattr(exc, "code", "uninstall_failed"),
                })
                record["error"] = {
                    "action": "uninstall",
                    "at": _now(),
                    "code": getattr(exc, "code", "uninstall_failed"),
                    "message": _redact(str(exc), []),
                    "stopped": stopped,
                }
                _write_json(_record_path(root_path, plugin_id), record)
            except Exception as record_exc:
                import logging

                logging.getLogger(__name__).warning(
                    "MCP uninstall failure evidence unavailable: %s", record_exc,
                    exc_info=True,
                )
            _audit_failure(root_path, "MCP_UNINSTALL_FAILED", {
                "plugin_id": plugin_id,
                "actor": actor,
                "error": str(exc)[:400],
            }, request_id=request_id)
            if isinstance(exc, InstallationError):
                exc.plugin_id = plugin_id
                raise
            raise InstallationError(
                "uninstall_failed", str(exc), status_code=500, plugin_id=plugin_id,
            ) from exc


def _redact_argument(value: str) -> str:
    if not value:
        return value
    if value.startswith(("/", "~", ".")) or (len(value) > 1 and value[1] == ":"):
        return "[path omitted]"
    return value


def _redact_server_args(values: list[Any]) -> list[str]:
    out: list[str] = []
    hide_next = False
    for raw in values:
        value = str(raw)
        if hide_next:
            out.append("[redacted]")
            hide_next = False
            continue
        name, separator, _ = value.partition("=")
        normalized_name = name.lower().replace("_", "-")
        if normalized_name in _SECRET_ARG_FLAGS or (separator and _SENSITIVE_KEY.search(name)):
            out.append(f"{name}=[redacted]" if separator else value)
            hide_next = not bool(separator)
            continue
        out.append(_redact_argument(value))
    return out


def _public_rel_path(root: Path, value: Any) -> str | None:
    if value in (None, ""):
        return None
    raw = Path(str(value)).expanduser()
    root_resolved = root.resolve(strict=False)
    path = raw.resolve(strict=False) if raw.is_absolute() else (root_resolved / raw).resolve(strict=False)
    if path.is_relative_to(root_resolved):
        return str(path.relative_to(root_resolved))
    return None


def _safe_evidence(record: dict[str, Any]) -> dict[str, Any]:
    evidence = record.get("evidence") if isinstance(record.get("evidence"), dict) else {}
    local = evidence.get("local_command") if isinstance(evidence.get("local_command"), dict) else {}
    probe = evidence.get("probe") if isinstance(evidence.get("probe"), dict) else {}
    safe: dict[str, Any] = {
        "node_version": evidence.get("node_version"),
        "npm_version": evidence.get("npm_version"),
        "engines_node": evidence.get("engines_node"),
        "probe": {
            "protocol": probe.get("protocol"),
            "initialized": bool(probe.get("initialized")),
            "tool_count": int(probe.get("tool_count") or 0),
            "tools": list(probe.get("tools") or [])[:64],
            "tools_truncated": bool(probe.get("tools_truncated")),
        } if probe else {},
    }
    if local:
        safe["local_command"] = {
            "size": local.get("size"),
            "mtime": local.get("mtime"),
            "sha256": local.get("sha256"),
        }
    return {key: value for key, value in safe.items() if value not in (None, {}, "")}


def _safe_error(root: Path, error: Any) -> Any:
    if not isinstance(error, dict):
        return error
    clean = dict(_sanitize_public(dict(error)))
    message = str(clean.get("message") or "")
    root_text = str(root.resolve(strict=False))
    if root_text:
        message = message.replace(root_text, "[root]")
    clean["message"] = _sanitize_public(message)[:MAX_ERROR_CHARS]
    return clean


def public_installation(record: dict[str, Any], root: Path,
                        *, reveal_paths: bool = False) -> dict[str, Any]:
    """Return a response-safe installation view (never exposes env values)."""

    command = record.get("command")
    if command and not reveal_paths:
        command_name = Path(str(command)).name
    else:
        command_name = command
    server_args = [str(x) for x in (record.get("server_args") or [])]
    if not reveal_paths:
        server_args = _redact_server_args(server_args)
    kernel = K.get_plugin(root, str(record.get("plugin_id") or ""))
    history = []
    for item in record.get("history") or []:
        if not isinstance(item, dict):
            continue
        clean_item = _sanitize_public(dict(item))
        clean_item["install_dir"] = _public_rel_path(root, clean_item.get("install_dir"))
        history.append(clean_item)
    return {
        "plugin_id": record.get("plugin_id"),
        "name": record.get("name"),
        "source": record.get("source"),
        "package": record.get("package"),
        "requested_version": record.get("requested_version"),
        "installed_version": record.get("installed_version"),
        "status": record.get("status"),
        "permissions": list(record.get("permissions") or []),
        "timeout": record.get("timeout"),
        "command": command_name,
        "server_args": server_args,
        "env_keys": list(record.get("env_keys") or []),
        "install_dir": _public_rel_path(root, record.get("install_dir")),
        "managed_paths": list(record.get("managed_paths") or []),
        "evidence": _safe_evidence(record),
        "created_at": record.get("created_at"),
        "updated_at": record.get("updated_at"),
        "history": history,
        "error": _safe_error(root, record.get("error")),
        "kernel": {
            "registered": kernel is not None,
            "status": kernel.get("status") if kernel else None,
            "version": kernel.get("version") if kernel else None,
        },
    }


def list_installations(root: Path | str, *, actor: str = "cli") -> dict[str, Any]:
    root_path = _root_path(root)
    base = _installations_root(root_path)
    if not base.is_dir():
        return {"count": 0, "items": []}
    items: list[dict[str, Any]] = []
    errors: list[dict[str, str]] = []
    for child in sorted(base.iterdir(), key=lambda p: p.name):
        if not child.is_dir() or not (child / RECORD_NAME).is_file():
            continue
        plugin_id = child.name
        try:
            record = _read_record(root_path, plugin_id)
        except InstallationError as exc:
            errors.append({"plugin_id": plugin_id, "error": exc.code})
            continue
        if record:
            items.append(public_installation(record, root_path, reveal_paths=False))
    return {"count": len(items), "items": items, "errors": errors}


def get_installation(root: Path | str, plugin_id: str, *, actor: str = "cli",
                     reveal_paths: bool = False) -> dict[str, Any]:
    if not _PLUGIN_ID.fullmatch(plugin_id):
        raise InstallationError("plugin_id_invalid", "plugin_id 非法", status_code=422)
    root_path = _root_path(root)
    record = _read_record(root_path, plugin_id)
    if record is None:
        raise InstallationError(
            "installation_not_found",
            "安装记录不存在",
            status_code=404,
            plugin_id=plugin_id,
        )
    return public_installation(record, root_path, reveal_paths=reveal_paths)


def installation_record_path(root: Path | str, plugin_id: str) -> Path:
    """Evidence path for tests/diagnostics; not an authority for server listing."""

    return _record_path(_root_path(root), plugin_id)
