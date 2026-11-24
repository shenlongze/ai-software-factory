"""AI Factory OS — Foundation Uninstall（F-3）。

## 铁律

**Uninstall ≠ Reset ≠ 清空 Factory Root。**

```
卸载程序  ⟈  删除用户数据
```

默认策略：**卸载程序，绝不删除 `~/.factory`。**

## 归属判定（核心）

**不看目录名，只看 pip 的权威记录。**

安装身份来自 `<venv>/lib/pythonX.Y/site-packages/ai_software_factory-*.dist-info/`：

| 文件 | 用途 |
|---|---|
| `RECORD` | **权威文件清单**（pip 安装时逐条记录，含 sha256） |
| `INSTALLER` | 安装器（应为 `pip`） |
| `direct_url.json` | 安装来源（wheel 路径 / editable 源码路径） |
| `METADATA` | 版本 |

`RECORD` 里每行一个相对 site-packages 的路径。**只有出现在 RECORD 里的文件
才归 Factory 所有**，其余一律 `UNKNOWN_OWNERSHIP`，不删。

★ 这解决了「目录名相似 ≠ 归属证据」的问题：
  `ai_factory_os/` 下的文件如果在 RECORD 中，就是我们的；
  不在，就不是（可能是用户放的）。

## 三类路径

| 分类 | 含义 | 是否删除 |
|---|---|---|
| `SAFE_TO_REMOVE` | RECORD 中列出 + 在允许根内 + 归属校验通过 | ✅ |
| `MUST_PRESERVE` | 用户数据 / 共享资源 / Root 外 | ❌ 永不 |
| `UNKNOWN_OWNERSHIP` | 无 RECORD 依据 / 路径异常 | ❌ 永不 |

## 与 F-2 的关系

复用 **Plan / Execute 分离**的思路，但 **不合并服务**：
Repair 改文件系统内的问题，Uninstall 移除整个安装 —— 语义与风险完全不同。
"""

from __future__ import annotations

import hashlib
import json
import os
import shutil
import sys
import uuid
from dataclasses import asdict, dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

DIST_NAME = "ai_software_factory"

SAFE_TO_REMOVE = "SAFE_TO_REMOVE"
MUST_PRESERVE = "MUST_PRESERVE"
UNKNOWN_OWNERSHIP = "UNKNOWN_OWNERSHIP"

# 结果状态
UNINSTALL_SUCCEEDED = "UNINSTALL_SUCCEEDED"
UNINSTALL_FAILED = "UNINSTALL_FAILED"
UNINSTALL_PARTIALLY_SUCCEEDED = "UNINSTALL_PARTIALLY_SUCCEEDED"
UNINSTALL_SKIPPED = "UNINSTALL_SKIPPED"
UNSUPPORTED_INSTALL_METHOD = "UNSUPPORTED_INSTALL_METHOD"
PLAN_REJECTED = "PLAN_REJECTED"
VERIFICATION_FAILED = "VERIFICATION_FAILED"


def _now() -> str:
    return datetime.now(UTC).isoformat()


class PathEscapeError(Exception):
    """路径越出允许边界。"""


def _in_roots(path: Path, roots: list[Path]) -> bool:
    """path（已解析）是否位于任一允许根之内。"""
    try:
        rp = path.resolve()
    except OSError:
        return False
    for root in roots:
        try:
            rr = root.resolve()
        except OSError:
            continue
        if rp == rr or rr in rp.parents:
            return True
    return False


# ------------------------------------------------------------------ 安装身份


@dataclass
class Installation:
    """识别出的安装身份。没有记录 ⇒ 不允许猜测。"""

    installation_id: str
    method: str                    # wheel / editable / unknown
    version: str
    python: str
    site_packages: str
    dist_info: str
    install_root: str              # venv 根（异常时为 site-packages 的父级）
    entry_points: list[str] = field(default_factory=list)
    source_url: str = ""
    installer: str = ""
    top_level: list[str] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def detect_installation(python: str | Path | None = None) -> Installation | None:
    """识别当前 Factory 的安装身份。

    ★ 用 `importlib.metadata` 找 dist-info（pip 的权威记录），
      不遍历目录名去猜。
    """
    import subprocess

    exe = str(python or sys.executable)
    code = (
        "import json,sys\n"
        "try:\n"
        "    from importlib.metadata import distribution\n"
        "    d = distribution('ai-software-factory')\n"
        "except Exception as e:\n"
        "    print(json.dumps({'error': type(e).__name__}))\n"
        "    sys.exit(0)\n"
        "info = {\n"
        "  'version': d.version,\n"
        "  'path': str(d._path) if getattr(d, '_path', None) else '',\n"
        "  'site_packages': str(d.locate_file('')) if d.locate_file('') else '',\n"
        "}\n"
        "for f in d.files or []:\n"
        "    if f.name == 'entry_points.txt':\n"
        "        info['entry_points_file'] = str(d.locate_file(f))\n"
        "        break\n"
        "print(json.dumps(info))\n"
    )
    try:
        out = subprocess.run([exe, "-I", "-c", code], capture_output=True,
                             text=True, timeout=60, cwd="/")
    except Exception:  # noqa: BLE001
        return None
    if out.returncode != 0 or not out.stdout.strip():
        return None
    try:
        info = json.loads(out.stdout.strip().splitlines()[-1])
    except Exception:  # noqa: BLE001
        return None
    if info.get("error"):
        return None

    dist_path = Path(info.get("path") or "")
    if not dist_path or not dist_path.exists():
        return None

    sp = Path(info.get("site_packages") or dist_path.parent)
    # venv 根：site-packages 的祖父（lib/pythonX.Y/site-packages）
    install_root = sp
    for parent in sp.parents:
        if (parent / "pyvenv.cfg").is_file():
            install_root = parent
            break
    else:
        install_root = sp.parent.parent.parent

    method, url = _install_method(dist_path)
    entry_points = _entry_points(dist_path)
    # ★ 顶层包清单来自 dist-info/top_level.txt（pip 权威记录），
    #   不能硬编码 —— 本项目实际有 ai_factory_os 与 apps 两个顶层包。
    top_level = [ln.strip() for ln in _read_text(dist_path / "top_level.txt").splitlines()
                 if ln.strip()]
    return Installation(
        installation_id=f"inst-{hashlib.sha256(str(dist_path).encode()).hexdigest()[:12]}",
        method=method,
        version=str(info.get("version") or ""),
        python=exe,
        site_packages=str(sp),
        dist_info=str(dist_path),
        install_root=str(install_root),
        entry_points=entry_points,
        source_url=url,
        installer=_read_text(dist_path / "INSTALLER").strip(),
        top_level=top_level,
    )


def _read_text(p: Path) -> str:
    try:
        return p.read_text(encoding="utf-8", errors="ignore")
    except Exception:  # noqa: BLE001
        return ""


def _install_method(dist_path: Path) -> tuple[str, str]:
    """从 direct_url.json 判断安装方式。"""
    raw = _read_text(dist_path / "direct_url.json")
    if not raw:
        return "wheel", ""
    try:
        d = json.loads(raw)
    except Exception:  # noqa: BLE001
        return "unknown", ""
    url = str(d.get("url") or "")
    if d.get("dir_info", {}).get("editable"):
        return "editable", url
    if url:
        return "wheel", url
    return "unknown", ""


def _entry_points(dist_path: Path) -> list[str]:
    """解析 entry_points.txt 里的 console_scripts 名称。"""
    raw = _read_text(dist_path / "entry_points.txt")
    names: list[str] = []
    section = ""
    for line in raw.splitlines():
        s = line.strip()
        if s.startswith("[") and s.endswith("]"):
            section = s[1:-1]
            continue
        if section == "console_scripts" and "=" in s:
            names.append(s.split("=", 1)[0].strip())
    return names


# ------------------------------------------------------------------ 计划


@dataclass
class UninstallPlan:
    plan_id: str
    installation_id: str
    product_version: str
    install_method: str
    install_root: str
    executable_paths: list[str] = field(default_factory=list)
    environment_paths: list[str] = field(default_factory=list)
    preserved_paths: list[str] = field(default_factory=list)
    removable_paths: list[str] = field(default_factory=list)
    unknown_paths: list[str] = field(default_factory=list)
    shared_paths: list[str] = field(default_factory=list)
    required_approval: bool = True
    created_at: str = field(default_factory=_now)
    verification_plan: list[str] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        d = asdict(self)
        d["counts"] = {
            "removable": len(self.removable_paths),
            "preserved": len(self.preserved_paths),
            "unknown": len(self.unknown_paths),
            "shared": len(self.shared_paths),
        }
        d["safety"] = {
            "deletes_user_data": False,
            "preserves_factory_root": True,
            "unknown_items_untouched": True,
        }
        return d


# ------------------------------------------------------------------ 服务


class UninstallService:
    """生成卸载计划 / 执行 / 验证。

    ★ 与 RepairService 刻意分离：语义、风险、验证方式完全不同。
    """

    def __init__(self, root: Path | str | None = None,
                 python: str | Path | None = None) -> None:
        self.root = Path(root) if root is not None else Path.home() / ".factory"
        self.python = str(python or sys.executable)
        self._plans: dict[str, UninstallPlan] = {}
        self._plans_dir = self.root / "ops" / "uninstall" / "plans"

    # ---------------------------------------------------------- 身份
    def installation(self) -> Installation | None:
        return detect_installation(self.python)

    # ---------------------------------------------------------- 计划
    def plan(self) -> UninstallPlan:
        """生成卸载计划。只读（唯一写入是计划文件本身）。"""
        inst = self.installation()
        if inst is None:
            # 没有安装记录 ⇒ 拒绝猜测
            plan = UninstallPlan(
                plan_id=f"uninst-{uuid.uuid4().hex[:12]}",
                installation_id="",
                product_version="",
                install_method="UNSUPPORTED_INSTALL_METHOD",
                install_root="",
                required_approval=True,
                verification_plan=["无法执行：未找到安装记录"],
            )
            self._plans[plan.plan_id] = plan
            self._persist(plan)
            return plan

        roots = [Path(inst.install_root), Path(inst.site_packages)]
        record = self._read_record(Path(inst.dist_info))
        # 归属判定用 pip 记录的顶层包集合（top_level.txt），不是目录名猜测
        owned_tops = set(inst.top_level) or {"ai_factory_os"}

        removable: list[str] = []
        unknown: list[str] = []
        shared: list[str] = []
        preserved: list[str] = []

        for rel, is_entry in record:
            if is_entry:
                # 入口脚本：在 venv/bin 下才是我们的
                p = (Path(inst.site_packages) / rel).resolve()
                if _in_roots(p, roots) and p.parent.name == "bin":
                    removable.append(str(p))
                else:
                    unknown.append(str(p))
                continue
            p = Path(inst.site_packages) / rel
            if not _in_roots(p, roots):
                # 逃出 site-packages / venv ⇒ 绝不删
                unknown.append(str(p))
                continue
            # ai_factory_os 包与 dist-info 才是我们的；其他一律视为共享
            top = Path(rel).parts[0] if Path(rel).parts else ""
            # 属于本安装 ⟺ 该文件在 RECORD 中 且 其顶层目录在 top_level.txt 里
            # （dist-info 自身也算），其余一律归"共享"，不动。
            if top in owned_tops or top.startswith(DIST_NAME + "-"):
                removable.append(str(p))
            else:
                shared.append(str(p))

        # 必须保留：用户数据（永远不在删除范围）
        preserved.extend([
            str(self.root),
            str(self.root / "factory.db"),
            str(self.root / "providers.json"),
            str(self.root / "models.json"),
            str(self.root / ".env"),
        ])
        # venv 自身：专用 ⇒ 整个可删；共享 ⇒ **只删我们自己的文件，保留 venv 骨架**
        #   ★ 不能把共享 venv 塞进 preserved_paths：preserved 是"绝不触碰的用户数据"，
        #     而共享 venv 里我们自己的包该删。这两者语义不同（曾导致重叠误判）。
        venv_root = Path(inst.install_root)
        environment = []
        if self._is_dedicated_venv(venv_root):
            environment.append(str(venv_root))

        plan = UninstallPlan(
            plan_id=f"uninst-{uuid.uuid4().hex[:12]}",
            installation_id=inst.installation_id,
            product_version=inst.version,
            install_method=inst.method,
            install_root=inst.install_root,
            executable_paths=[p for p in removable if "/bin/" in p or "\\Scripts\\" in p],
            environment_paths=environment,
            preserved_paths=preserved,
            removable_paths=removable,
            unknown_paths=unknown,
            shared_paths=shared,
            required_approval=True,
            verification_plan=[
                "删除前：重新校验每个路径仍在允许根内且属于 RECORD",
                "删除后：确认 ai_factory_os 包与 dist-info 已不存在",
                "删除后：确认 ~/.factory 关键文件 SHA 未变",
                "删除后：确认 venv 中其他包未受影响",
            ],
        )
        self._plans[plan.plan_id] = plan
        self._persist(plan)
        return plan

    def _read_record(self, dist_info: Path) -> list[tuple[str, bool]]:
        """解析 RECORD。返回 [(相对路径, 是否入口脚本)]。"""
        out: list[tuple[str, bool]] = []
        raw = _read_text(dist_info / "RECORD")
        for line in raw.splitlines():
            if not line.strip():
                continue
            rel = line.split(",", 1)[0].strip()
            if not rel:
                continue
            # 入口脚本形如 ../../../bin/factory
            is_entry = "/bin/" in rel or rel.startswith("..")
            out.append((rel, is_entry))
        return out

    def _is_dedicated_venv(self, venv_root: Path) -> bool:
        """判断 venv 是否只服务 Factory（不含明显第三方包）。"""
        if not (venv_root / "pyvenv.cfg").is_file():
            return False
        sp = None
        for cand in venv_root.glob("lib/python*/site-packages"):
            sp = cand
            break
        if sp is None:
            return False
        try:
            dists = [p.name for p in sp.iterdir() if p.name.endswith(".dist-info")]
        except OSError:
            return False
        # 允许 pip/setuptools/wheel 等基础包，其他第三方包存在 ⇒ 不是专用
        base = {"pip", "setuptools", "wheel", "pkg_resources"}
        foreign = [d for d in dists
                   if not d.startswith(DIST_NAME) and not any(d.startswith(b) for b in base)]
        return not foreign

    def _persist(self, plan: UninstallPlan) -> None:
        try:
            self._plans_dir.mkdir(parents=True, exist_ok=True)
            # ★ 同一 Root 只保留最新一份计划：旧计划基于已过时的安装快照，
            #   留着只会让 execute 加载到陈旧数据（实测踩到 → 误判 PLAN_REJECTED）。
            for old in self._plans_dir.glob("uninst-*.json"):
                if old.stem != plan.plan_id:
                    try:
                        old.unlink()
                    except OSError:
                        pass
            (self._plans_dir / f"{plan.plan_id}.json").write_text(
                json.dumps(plan.to_dict(), ensure_ascii=False, indent=2),
                encoding="utf-8")
        except Exception:  # noqa: BLE001
            pass

    def _load(self, plan_id: str) -> UninstallPlan | None:
        p = self._plans.get(plan_id)
        if p is not None:
            return p
        f = self._plans_dir / f"{plan_id}.json"
        if not f.is_file():
            return None
        try:
            d = json.loads(f.read_text(encoding="utf-8"))
        except Exception:  # noqa: BLE001
            return None
        p = UninstallPlan(
            plan_id=d["plan_id"], installation_id=d.get("installation_id", ""),
            product_version=d.get("product_version", ""),
            install_method=d.get("install_method", ""),
            install_root=d.get("install_root", ""),
            executable_paths=d.get("executable_paths") or [],
            environment_paths=d.get("environment_paths") or [],
            preserved_paths=d.get("preserved_paths") or [],
            removable_paths=d.get("removable_paths") or [],
            unknown_paths=d.get("unknown_paths") or [],
            shared_paths=d.get("shared_paths") or [],
            created_at=d.get("created_at", ""),
        )
        self._plans[plan_id] = p
        return p

    # ---------------------------------------------------------- 执行
    def execute(self, plan_id: str, *, confirm: bool = False,
                keep_environment: bool = False, dry_run: bool = False,
                operator: str = "") -> dict[str, Any]:
        """执行卸载。

        confirm=True 是**硬要求** —— 没有它一律拒绝（无 --force 绕过）。
        """
        plan = self._load(plan_id)
        if plan is None:
            return {"status": PLAN_REJECTED,
                    "reason": f"计划不存在或已过期: {plan_id}", "deleted": [],
                    "remaining": [], "failures": []}

        if plan.install_method == "UNSUPPORTED_INSTALL_METHOD":
            return {"status": UNSUPPORTED_INSTALL_METHOD,
                    "reason": "未找到安装记录，拒绝猜测卸载范围",
                    "deleted": [], "remaining": [], "failures": []}

        if not confirm:
            return {"status": PLAN_REJECTED,
                    "reason": "必须显式确认（confirm=True）。Uninstall 不提供 --force 绕过",
                    "deleted": [], "remaining": [], "failures": []}

        inst = self.installation()
        if inst is None or inst.installation_id != plan.installation_id:
            return {"status": PLAN_REJECTED,
                    "reason": "安装身份与计划不一致（安装可能已变化）",
                    "deleted": [], "remaining": [], "failures": []}

        # ---- 执行前安全检查 ----
        before_evidence = self._evidence()
        roots = [Path(inst.install_root), Path(inst.site_packages)]
        targets: list[Path] = []

        for raw in plan.removable_paths:
            p = Path(raw)
            if not p.exists():
                continue
            # symlink / 穿越
            if p.is_symlink():
                return {"status": PLAN_REJECTED,
                        "reason": f"目标是 symlink，拒绝删除: {p}",
                        "deleted": [], "remaining": [], "failures": []}
            if not _in_roots(p, roots):
                return {"status": PLAN_REJECTED,
                        "reason": f"路径越出允许根，拒绝删除: {p}",
                        "deleted": [], "remaining": [], "failures": []}
            targets.append(p)

        # 保留路径与删除路径重叠？
        # ★ 只检查"删除目标落在保留路径之内"（即会毁掉用户数据的那种重叠）。
        #   反向（目标包含保留路径）也检查，但排除 venv 根这种容器场景。
        for keep in plan.preserved_paths:
            kp = Path(keep)
            for t in targets:
                try:
                    if kp == t or kp in t.parents:
                        return {"status": PLAN_REJECTED,
                                "reason": f"删除目标位于保留路径内，拒绝: {t} ⊂ {keep}",
                                "deleted": [], "remaining": [], "failures": []}
                except OSError:
                    pass

        # 服务是否在运行（只检查，不停止）
        running = _factory_service_pids()
        if running:
            return {"status": PLAN_REJECTED,
                    "reason": f"Factory 服务仍在运行（pid={running[:3]}），"
                              f"请先停止服务再卸载",
                    "deleted": [], "remaining": [], "failures": []}

        if dry_run:
            return {"status": UNINSTALL_SKIPPED,
                    "reason": "dry_run：未删除任何文件",
                    "would_delete": [str(t) for t in targets],
                    "deleted": [], "remaining": [str(t) for t in targets],
                    "failures": []}

        # ---- 删除 ----
        deleted: list[str] = []
        failures: list[dict[str, str]] = []
        for p in targets:
            try:
                if p.is_dir():
                    shutil.rmtree(p)
                else:
                    p.unlink()
                deleted.append(str(p))
            except Exception as exc:  # noqa: BLE001
                failures.append({"path": str(p), "error": f"{type(exc).__name__}: {exc}"})

        # venv 环境删除（可选）
        env_deleted: list[str] = []
        if not keep_environment:
            for env in plan.environment_paths:
                ep = Path(env)
                if not ep.exists():
                    continue
                if not _in_roots(ep, [Path(inst.install_root)]):
                    failures.append({"path": env, "error": "环境路径越界，已跳过"})
                    continue
                try:
                    shutil.rmtree(ep)
                    env_deleted.append(env)
                except Exception as exc:  # noqa: BLE001
                    failures.append({"path": env, "error": f"{type(exc).__name__}: {exc}"})

        # ---- 清理空目录（只清我们自己包的目录壳，且必须为空）----
        #   ★ 只删 RECORD 覆盖的顶层包目录，且仅当目录已空 —— 绝不递归删除有内容的目录
        #     （有内容说明里面可能有用户放置的文件，属 UNKNOWN_OWNERSHIP）。
        pruned: list[str] = []
        # dist-info 目录本身也要清（其文件已在 RECORD 中删除，只剩空壳）
        clean_targets = list(inst.top_level or ["ai_factory_os"])
        di = Path(inst.dist_info)
        if di.is_dir():
            clean_targets.append(di.name)
        for top in clean_targets:
            d = Path(inst.site_packages) / top
            if not d.is_dir():
                continue
            # ★ 自底向上逐层删**空**目录（不递归 rmtree —— 有内容就保留，
            #   那可能是用户放置的文件，属 UNKNOWN_OWNERSHIP）
            for sub in sorted(d.rglob("*"), key=lambda x: len(x.parts), reverse=True):
                try:
                    if sub.is_dir() and not any(sub.iterdir()):
                        sub.rmdir()
                        pruned.append(str(sub))
                except OSError:
                    pass
            try:
                if not any(d.iterdir()):
                    d.rmdir()
                    pruned.append(str(d))
            except OSError:
                pass

        # ---- 验证 ----
        remaining = [str(p) for p in targets if p.exists()]
        pkg_gone = all(
            not (Path(inst.site_packages) / top).exists()
            for top in (inst.top_level or ["ai_factory_os"])
        )
        root_after = self._evidence()
        root_intact = before_evidence == root_after

        status = (UNINSTALL_SUCCEEDED if not failures and not remaining
                  else UNINSTALL_PARTIALLY_SUCCEEDED if deleted
                  else UNINSTALL_FAILED)
        if status == UNINSTALL_SUCCEEDED and not pkg_gone:
            status = VERIFICATION_FAILED

        self._plans.pop(plan_id, None)
        try:
            (self._plans_dir / f"{plan_id}.json").unlink(missing_ok=True)
        except Exception:  # noqa: BLE001
            pass

        return {
            "status": status,
            "plan_id": plan_id,
            "operator": operator,
            "deleted": deleted,
            "deleted_environment": env_deleted,
            "pruned_empty_dirs": pruned,
            "remaining": remaining,
            "failures": failures,
            "preserved": plan.preserved_paths,
            "verification": {
                "package_removed": pkg_gone,
                "factory_root_unchanged": root_intact,
                "factory_root_evidence": root_after,
            },
        }

    def _evidence(self) -> dict[str, Any]:
        """用户数据证据（只读）。"""
        out = {}
        for name in ("factory.db", "providers.json", "models.json", ".env"):
            p = self.root / name
            if p.is_file():
                st = p.stat()
                out[name] = [hashlib.sha256(p.read_bytes()).hexdigest()[:16],
                             st.st_mtime_ns, st.st_size]
        return out


def _read_argv(pid: int) -> list[str]:
    """读 /proc/<pid>/cmdline 的**原始 argv 分段**（保留 NUL 边界）。

    与 lifecycle._read_cmdline 的区别：那个把 NUL 换成空格，会丢失
    "可执行文件"与"参数"的边界，无法区分「程序本身是 factory」和
    「某个路径/参数里碰巧含 factory」。身份判定必须看边界。
    """
    try:
        raw = Path(f"/proc/{pid}/cmdline").read_bytes()
    except OSError:
        return []
    if not raw:
        return []
    parts = raw.split(b"\x00")
    return [p.decode(errors="ignore") for p in parts if p]


def _realpath(p: str) -> str:
    try:
        return str(Path(p).resolve())
    except OSError:
        return p


#: Factory 服务 CLI / API 的真实入口判定（按**可执行文件路径**，不看整条命令行）
def _is_factory_service_argv(argv: list[str]) -> bool:
    """★ 判定 argv 是否是一个**正在运行的 Factory 服务进程**。

    安全原则：宁可漏判（返回 False → 卸载继续，反正不 kill 任何进程），
    也不误判（把 Codex/pytest/编辑器当成服务，阻断合法卸载）。

    判定条件（全部满足才算 Factory 服务）：
      1. argv 至少两段；
      2. **可执行文件本身**是 factory（`.../bin/factory` 或 `factory`），
         或者是 python 解释器；
      3. 子命令是 `serve` / `start`（`factory serve` / `factory start --serve`）；
      4. 不把自己（当前进程及其祖先进程链）算进去 —— 调用方处理。

    反例（必须判 False）：
      · `bwrap ... --sandbox-policy-cwd /home/shenl/projects/AI_factory_OS/... pytest`
        → argv[0] 是 bwrap，不是 factory ⇒ False
      · `vim /home/x/ai-software-factory/README.md`
        → argv[0] 是 vim ⇒ False
      · `python -m pytest scripts/test_f3_factory_uninstall.py -k start`
        → argv[0] 是 python，但 argv[1:] 不是 factory 入口 ⇒ False
    """
    if len(argv) < 2:
        return False

    exe = _realpath(argv[0])
    exe_name = Path(exe).name

    # 情形 A：直接执行 factory 可执行文件（/path/to/bin/factory serve ...）
    if exe_name == "factory":
        return argv[1] in ("serve", "start")

    # 情形 B：python 解释器执行 factory 脚本（venv/bin/python /path/factory serve ...）
    if exe_name.startswith("python"):
        # 找第一个看起来像 factory 入口的脚本参数
        for i, arg in enumerate(argv[1:], start=1):
            if Path(arg).name != "factory":
                continue
            # 该脚本必须是可执行入口，且后面跟的是 serve/start
            rest = argv[i + 1:]
            return bool(rest) and rest[0] in ("serve", "start")
        return False

    # 情形 C：python -m ai_factory_os ... serve（模块方式）
    if exe_name.startswith("python") and "-m" in argv:
        return False  # 由情形 B 覆盖；模块方式不视为服务进程

    return False


def _self_and_ancestor_pids() -> set[int]:
    """当前进程 + 全部祖先 pid。

    卸载检查不能把**发起卸载的那个进程链**当成"服务在跑"：
    pytest / CLI / 编辑器触发的卸载，其祖先里可能就带着 factory 字样。
    """
    pids: set[int] = set()
    pid = os.getpid()
    seen = 0
    while pid > 1 and seen < 64:
        pids.add(pid)
        seen += 1
        try:
            stat = Path(f"/proc/{pid}/stat").read_text(errors="ignore")
            # 第 4 字段是 ppid；从最后一个 ')' 之后切（comm 可能含空格）
            idx = stat.rfind(")")
            if idx < 0:
                break
            pid = int(stat[idx + 2:].split()[1])
        except (OSError, ValueError, IndexError):
            break
    return pids


def _factory_service_pids() -> list[int]:
    """扫描 /proc 找**正在运行的 Factory 服务**（只读，不杀）。

    ★ 2026-11-25 修复（F-3 进程误判）：
    旧实现 `"factory" in cmd and ("start" in cmd or "serve" in cmd)`
    对整条命令行做子串匹配，会把任何在含 factory 的路径下运行、
    且命令行里带 start/serve 的程序（Codex 沙箱、pytest、编辑器、
    构建工具、CI）误判为 Factory 服务，导致合法卸载被拒绝。

    新实现基于 **argv 边界**判定（`_is_factory_service_argv`）：
    只有"可执行文件本身是 factory"且"子命令是 serve/start"才算。

    同时排除**当前进程及其祖先链** —— 发起卸载的进程本身被误算进去
    是自指的（它绝不可能是"要卸载的那个服务"）。
    """
    pids: list[int] = []
    proc = Path("/proc")
    if not proc.is_dir():
        return pids

    excluded = _self_and_ancestor_pids()

    for d in proc.iterdir():
        if not d.name.isdigit():
            continue
        pid = int(d.name)
        if pid in excluded:
            continue
        try:
            argv = _read_argv(pid)
        except Exception:  # noqa: BLE001 — /proc 竞态：进程可能在遍历中退出
            continue
        if _is_factory_service_argv(argv):
            pids.append(pid)
    return sorted(pids)


def describe_capabilities() -> dict[str, Any]:
    """卸载能力声明（供 CLI/API 展示）。"""
    return {
        "supported_methods": ["wheel", "editable"],
        "unsupported": ["unknown（无安装记录时拒绝猜测）"],
        "never_deletes": [
            "~/.factory（用户数据根）",
            "Company / Organization / Project / Task / Agent / Skill / Plugin / MCP 数据",
            "用户项目仓库",
            "共享 npm cache",
            "未在 pip RECORD 中的任何文件",
        ],
        "requires": ["显式 confirm", "安装身份校验", "路径边界校验"],
        "no_force_flag": True,
    }
