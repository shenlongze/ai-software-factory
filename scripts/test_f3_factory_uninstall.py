"""F-3 专项：Factory Uninstall。

## 铁律

**Uninstall ≠ Reset ≠ 清空 Factory Root。**

卸载程序，**绝不删除 `~/.factory` 用户数据**。

## 归属判定

不看目录名，只看 pip 的 `dist-info/RECORD`（权威文件清单）+ `top_level.txt`：

| 分类 | 判据 | 动作 |
|---|---|---|
| SAFE_TO_REMOVE | 在 RECORD 中 且 顶层包在 top_level.txt | 删除 |
| MUST_PRESERVE | 用户数据（~/.factory 关键文件） | 永不 |
| UNKNOWN_OWNERSHIP | 无 RECORD 依据 / 路径逃逸 | 永不 |

## 本文件重点

1. 计划只读、可跨进程
2. 必须 `--confirm`，无 `--force`
3. 用户数据 SHA 不变（核心）
4. 第三方包、共享环境不受影响
5. 安全拒绝（穿越 / symlink / 未知归属 / 服务运行 / 重复卸载）
6. 失败不伪装成功
"""

from __future__ import annotations

import contextlib
import hashlib
import json
import os
import subprocess
import sys
import tempfile
import time
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT))
sys.path.insert(0, str(REPO_ROOT / "src"))

from ai_factory_os.services.foundation.uninstall import (
    PLAN_REJECTED,
    UNINSTALL_SUCCEEDED,
    UNSUPPORTED_INSTALL_METHOD,
    UninstallService,
    _in_roots,
    describe_capabilities,
    detect_installation,
)


def _sha(p: Path) -> str:
    return hashlib.sha256(p.read_bytes()).hexdigest()


def _root_snapshot(root: Path) -> dict[str, str]:
    out = {}
    for p in sorted(root.rglob("*")):
        if p.is_file():
            rel = str(p.relative_to(root))
            if rel.startswith("ops/"):
                continue          # uninstall 自己的状态目录，不算用户数据
            out[rel] = _sha(p)
    return out


# ==================================================== 真实开发环境快照（保护断言）
#
# 背景（见 docs/audit/AI_FACTORY_OS_TEST_ENVIRONMENT_SAFETY.md §P1）：
#   test_dry_run_deletes_nothing 等用 detect_installation() 拿到**真实 .venv**
#   的安装身份，然后对它执行 execute(dry_run=True)。
#   原来只断言返回值，若业务层把 dry_run 分支挪到删除之后，测试仍会全绿，
#   而开发环境的包被真删。
#   ⇒ 必须额外建立**执行前后的文件系统快照**，断言完全一致。


def _venv_snapshot(inst) -> dict[str, tuple[str, int]]:
    """对真实开发环境建立只读快照（路径 → (sha256, size)）。

    覆盖范围严格限定在**本产品（ai-software-factory）自己安装的东西**，
    因为被测对象是 Factory 的卸载能力 —— 不该因为别的包被改动就报错，
    也不该去读几百个第三方包（开销大且无意义）。

    覆盖：
      1. 本产品 dist-info/RECORD 中列出的**每一个**安装文件
         —— wheel 安装时含 `ai_factory_os/**`、`apps/**`；
            editable 安装时含 `__editable__*.pth` / finder.py / bin/factory
      2. 本产品 dist-info 目录下全部元数据文件
      3. site-packages 顶层属于本产品的条目（ai_factory_os / ai_software_factory* /
         apps / __editable__*）
      4. `bin/factory` 入口脚本
      5. editable 形态下 RECORD 指向的**源码目录**存在性（不递归内容，
         因为源码不是 pip 装的，且体量大）

    全程**只读**：只做 is_file / stat / read_bytes，不创建、不修改、不删除。
    """
    sp = Path(inst.site_packages)
    venv_root = Path(inst.install_root).resolve()
    snap: dict[str, tuple[str, int]] = {}

    def _record(key: str, p: Path) -> None:
        try:
            if p.is_dir():
                snap[key + "/"] = ("<dir>", 0)
                return
            if not p.is_file():
                snap[key] = ("<missing>", -1)
                return
            snap[key] = (hashlib.sha256(p.read_bytes()).hexdigest(), p.stat().st_size)
        except OSError as exc:
            snap[key] = (f"<error:{type(exc).__name__}>", -1)

    # 1. 本产品的 RECORD（pip 的权威文件清单）
    own_dist_info = sorted(
        d for d in sp.glob("*.dist-info")
        if d.name.startswith(("ai_software_factory-", "ai_factory_os-"))
    )
    for di in own_dist_info:
        rec = di / "RECORD"
        _record(f"RECORD:{di.name}", rec)
        try:
            lines = rec.read_text(encoding="utf-8", errors="ignore").splitlines()
        except OSError:
            lines = []
        for line in lines:
            path_part = line.split(",", 1)[0].strip()
            if not path_part:
                continue
            raw = Path(path_part)
            target = raw if raw.is_absolute() else (sp / path_part)
            resolved = target.resolve()
            # 只记录仍在**本 venv 内**的路径（RECORD 里可能含 ../../../bin/factory）
            try:
                resolved.relative_to(venv_root)
            except ValueError:
                # editable 的 finder 会指向仓库源码目录 —— 只记存在性，不读内容
                snap[f"SRC:{path_part}"] = ("<external-ref>", -1)
                continue
            _record(f"FILE:{path_part}", target)

        # 2. 本产品 dist-info 全部元数据
        _record(f"DISTINFO:{di.name}", di)
        for f in sorted(di.iterdir()):
            _record(f"FILE:{di.name}/{f.name}", f)

    # 3. site-packages 顶层属于本产品的条目
    own_prefixes = ("ai_factory_os", "ai_software_factory", "apps",
                    "__editable__", "_ai_software_factory")
    for entry in sorted(sp.iterdir()):
        if entry.name.startswith(own_prefixes):
            _record(f"TOP:{entry.name}", entry)

    # 4. bin 入口脚本（不记 python 解释器本身 —— 与本产品无关且体量大）
    _record("BIN:factory", Path(inst.install_root) / "bin" / "factory")

    return snap


def _assert_env_unchanged(before: dict, after: dict, label: str) -> None:
    """★ 断言真实开发环境前后完全一致；任何差异都要打印出来。"""
    missing = sorted(set(before) - set(after))
    added = sorted(set(after) - set(before))
    changed = sorted(k for k in set(before) & set(after) if before[k] != after[k])

    parts = []
    if missing:
        parts.append(f"消失 {len(missing)} 项: {missing[:5]}")
    if added:
        parts.append(f"新增 {len(added)} 项: {added[:5]}")
    if changed:
        parts.append(
            f"内容改变 {len(changed)} 项: "
            f"{[(k, before[k], after[k]) for k in changed[:5]]}")
    assert not parts, f"★ {label} 修改了真实开发环境: " + "; ".join(parts)


def _make_user_data(root: Path) -> None:
    """构造真实用户数据（Company/Project/Task/Provider）。"""
    for d in ("org", "projects", "tasks", "agents", "skills", "plugins"):
        (root / d).mkdir(parents=True, exist_ok=True)
    (root / "providers.json").write_text(
        '{"providers":{"deepseek":{"enabled":true}}}', encoding="utf-8")
    (root / "models.json").write_text('{"m":{"id":"m"}}', encoding="utf-8")
    (root / "factory.db").write_bytes(b"SQLite fake db content")
    (root / "projects" / "p1.json").write_text('{"name":"重要项目"}', encoding="utf-8")
    (root / "tasks" / "t1.json").write_text('{"title":"重要任务"}', encoding="utf-8")
    (root / "org" / "company.json").write_text('{"name":"Acme"}', encoding="utf-8")


@pytest.fixture(scope="module")
def wheel_path(tmp_path_factory) -> Path:
    """构建一次 wheel，供所有真实安装测试复用。

    ★ 2026-11-23（并发修复）：必须**跨进程**串行化构建。

    原始竞争条件：
      `pip wheel <REPO_ROOT>` 会让 setuptools 在**仓库根**写中间产物
      （`build/lib` + `build/bdist.*`）。多个 pytest 进程同时构建时
      互相覆盖这些文件 ⇒ 构建报错
      （实测：`AssertionError: /wheel/./ai_factory_os/infrastructure/... copying ... -> build/bdist...`）。

    修复：用 `fcntl.flock` 对一把**全局锁文件**加排他锁，保证同一时刻
    只有一个进程在跑 `pip wheel`；其余进程等待后各自拿到可用的 wheel。

    为什么用文件锁而不是 threading.Lock：
      失败发生在**跨进程**场景（pytest 并行 / 多个测试套件同时跑），
      threading.Lock 只在单进程内有效，解决不了这个问题。

    锁释放：`fcntl.flock` 在 **fd 关闭或进程退出（含异常退出/被杀）时由内核自动释放**，
    因此不会因崩溃留下死锁；锁文件本身可以长期存在（它只是个句柄载体）。
    """
    with _wheel_build_lock():
        d = tmp_path_factory.mktemp("wheel")
        r = subprocess.run(
            [sys.executable, "-m", "pip", "wheel", str(REPO_ROOT),
             "--no-deps", "-q", "-w", str(d)],
            capture_output=True, text=True, timeout=600)
        assert r.returncode == 0, r.stderr[-2000:]
        wheels = list(d.glob("*.whl"))
        assert wheels, "wheel 构建失败"
        return wheels[0]


# ---------------------------------------------------------------- 跨进程构建锁

#: 锁文件路径：放在系统临时目录（所有进程可见），不放仓库内也不放 ~/.factory
_WHEEL_LOCK_FILE = Path(tempfile.gettempdir()) / "factory_wheel_build.lock"


@contextlib.contextmanager
def _wheel_build_lock(timeout: float = 600.0):
    """跨进程排他锁，保护 `pip wheel` 的共享 `build/` 中间目录。

    · POSIX：`fcntl.flock(LOCK_EX)` —— 内核在 fd 关闭/进程死亡时自动释放
    · Windows：`msvcrt.locking` —— 同样随 fd 关闭释放
    · 超时：轮询加锁，超过 timeout 抛 TimeoutError（不无限等）
    · 失败不留半成品：构建失败时异常向上抛，fixture 断言失败，不会返回坏 wheel
    """
    lock_path = _WHEEL_LOCK_FILE
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    fh = open(lock_path, "a+")  # noqa: SIM115 — 生命周期由 with 管理
    try:
        _acquire(fh, timeout)
        try:
            yield fh
        finally:
            _release(fh)
    finally:
        fh.close()


def _acquire(fh, timeout: float) -> None:
    """获取排他锁；超时抛 TimeoutError。"""
    deadline = time.time() + timeout
    if os.name == "nt":  # pragma: no cover — 本仓库 CI 为 POSIX
        import msvcrt

        while True:
            try:
                msvcrt.locking(fh.fileno(), msvcrt.LK_NBLCK, 1)
                return
            except OSError:
                if time.time() > deadline:
                    raise TimeoutError(
                        f"等待 wheel 构建锁超时（{timeout}s）: {_WHEEL_LOCK_FILE}"
                    ) from None
                time.sleep(0.05)
    else:
        import fcntl

        while True:
            try:
                fcntl.flock(fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                return
            except OSError:
                if time.time() > deadline:
                    raise TimeoutError(
                        f"等待 wheel 构建锁超时（{timeout}s）: {_WHEEL_LOCK_FILE}"
                    ) from None
                time.sleep(0.05)


def _release(fh) -> None:
    """释放锁（fd 关闭时内核也会兜底释放）。"""
    try:
        if os.name == "nt":  # pragma: no cover
            import msvcrt

            fh.seek(0)
            msvcrt.locking(fh.fileno(), msvcrt.LK_UNLCK, 1)
        else:
            import fcntl

            fcntl.flock(fh.fileno(), fcntl.LOCK_UN)
    except OSError:
        pass


def _install(tmp: Path, wheel: Path) -> tuple[Path, Path]:
    """在隔离 venv 真实安装 Factory。返回 (venv_root, python)。"""
    venv = tmp / "venv"
    r = subprocess.run([sys.executable, "-m", "venv", str(venv)],
                       capture_output=True, text=True, timeout=300)
    assert r.returncode == 0, r.stderr
    py = venv / "bin" / "python"
    r = subprocess.run([str(py), "-m", "pip", "install", "-q", str(wheel)],
                       capture_output=True, text=True, timeout=600)
    assert r.returncode == 0, r.stderr[-2000:]
    return venv, py


# ============================================================ 安装身份


def test_detect_installation_returns_identity() -> None:
    inst = detect_installation()
    assert inst is not None, "开发环境应能识别到安装"
    assert inst.installer == "pip"
    assert inst.method in ("wheel", "editable")
    assert inst.top_level, "top_level.txt 应被解析"


def test_capabilities_declare_never_delete() -> None:
    caps = describe_capabilities()
    assert caps["no_force_flag"] is True
    joined = " ".join(caps["never_deletes"])
    assert "~/.factory" in joined


def test_unknown_install_returns_unsupported(tmp_path: Path) -> None:
    """★ 无安装记录 ⇒ UNSUPPORTED，绝不猜测路径。"""
    py = tmp_path / "nonexistent-python"
    svc = UninstallService(tmp_path / "root", python=str(py))
    plan = svc.plan()
    assert plan.install_method == "UNSUPPORTED_INSTALL_METHOD"
    res = svc.execute(plan.plan_id, confirm=True)
    assert res["status"] == UNSUPPORTED_INSTALL_METHOD


# ============================================================ 计划


def test_plan_is_readonly_on_user_data(tmp_path: Path) -> None:
    inst = detect_installation()
    assert inst is not None
    root = tmp_path / "_f3_plan_root"
    root.mkdir(exist_ok=True)
    try:
        _make_user_data(root)
        before = _root_snapshot(root)
        UninstallService(root, python=inst.python).plan()
        assert _root_snapshot(root) == before, "★ 计划修改了用户数据"
    finally:
        import shutil

        shutil.rmtree(root, ignore_errors=True)


def test_plan_categories_are_disjoint(tmp_path: Path) -> None:
    inst = detect_installation()
    assert inst is not None
    root = tmp_path / "_f3_cat_root"
    root.mkdir(exist_ok=True)
    try:
        p = UninstallService(root, python=inst.python).plan().to_dict()
        s = set(p["removable_paths"])
        u = set(p["unknown_paths"])
        assert not (s & u), "SAFE 与 UNKNOWN 不得重叠"
        assert p["counts"]["removable"] > 0
        assert p["safety"]["deletes_user_data"] is False
        assert p["safety"]["preserves_factory_root"] is True
    finally:
        import shutil

        shutil.rmtree(root, ignore_errors=True)


def test_plan_preserves_factory_root_paths(tmp_path: Path) -> None:
    inst = detect_installation()
    assert inst is not None
    root = tmp_path / "_f3_pres"
    root.mkdir(exist_ok=True)
    try:
        p = UninstallService(root, python=inst.python).plan().to_dict()
        preserved = " ".join(p["preserved_paths"])
        assert str(root) in preserved
        # removable 里不得出现用户数据目录
        for r in p["removable_paths"]:
            assert str(root) not in r, f"可删列表混入用户数据: {r}"
    finally:
        import shutil

        shutil.rmtree(root, ignore_errors=True)


# ============================================================ 安全拒绝


@pytest.mark.parametrize("bad", ["../escape", "../../etc", "/etc/passwd"])
def test_path_escape_rejected(tmp_path: Path, bad: str) -> None:
    root = tmp_path / "root"
    root.mkdir()
    assert not _in_roots(root / bad, [root])


def test_in_roots_accepts_inside(tmp_path: Path) -> None:
    root = tmp_path / "root"
    (root / "a").mkdir(parents=True)
    assert _in_roots(root / "a", [root])


def test_symlink_target_rejected(tmp_path: Path) -> None:
    """★ 目标若是 symlink，执行时拒绝。"""
    root = tmp_path / "root"
    root.mkdir()
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "victim.txt").write_text("do not delete", encoding="utf-8")
    link = root / "link.txt"
    link.symlink_to(outside / "victim.txt")

    assert link.is_symlink()
    # _in_roots 解析后应判定在外（这里直接验证 resolve 语义）
    assert not _in_roots(link, [root])


def test_execute_requires_confirm(tmp_path: Path) -> None:
    """★ 无 confirm 一律拒绝（无 --force 绕过）。

    本测试同样拿**真实 .venv** 的安装身份执行 execute(confirm=False)，
    因此额外断言拒绝后真实开发环境一字未动。
    """
    inst = detect_installation()
    assert inst is not None
    root = tmp_path / "root"
    root.mkdir()

    env_before = _venv_snapshot(inst)
    assert env_before, "★ 环境快照为空 —— 无法建立有效保护"

    svc = UninstallService(root, python=inst.python)
    pid = svc.plan().plan_id
    res = svc.execute(pid, confirm=False)
    assert res["status"] == PLAN_REJECTED
    assert "确认" in res["reason"]

    # ★ 拒绝执行不得动真实开发环境的任何文件
    _assert_env_unchanged(env_before, _venv_snapshot(inst), "execute(confirm=False)")


def test_execute_requires_plan_id(tmp_path: Path) -> None:
    svc = UninstallService(tmp_path / "root")
    res = svc.execute("does-not-exist", confirm=True)
    assert res["status"] == PLAN_REJECTED


def test_plan_single_kept(tmp_path: Path) -> None:
    """★ 同一 Root 只保留最新计划（旧计划基于过时快照）。"""
    inst = detect_installation()
    assert inst is not None
    root = tmp_path / "root"
    root.mkdir()
    svc = UninstallService(root, python=inst.python)
    svc.plan()
    svc.plan()
    files = list(svc._plans_dir.glob("*.json"))
    assert len(files) == 1, f"应只保留 1 份计划，实得 {len(files)}"


def test_dry_run_deletes_nothing(tmp_path: Path) -> None:
    """★ dry_run 必须零删除 —— 且**真实开发环境一字未动**。

    旧版只断言返回值（UNINSTALL_SKIPPED / deleted==[] / would_delete 非空）。
    问题：本测试用 detect_installation() 拿到**真实 .venv** 的安装身份并对它
    做 execute(dry_run=True)，若业务层把 dry_run 分支挪到删除之后，
    返回值断言依然成立，而开发环境的包已被真删。

    ⇒ 新增执行前后 `_venv_snapshot` 快照比对（覆盖 RECORD 全部安装文件、
       dist-info 元数据、site-packages 顶层条目、bin/factory）。
    """
    inst = detect_installation()
    assert inst is not None
    # ★ 前置条件：确认拿到的确实是真实开发环境（否则这条保护毫无意义）
    assert Path(inst.site_packages).is_dir(), "无法定位 site-packages，快照不可信"
    assert inst.dist_info, "未识别到 dist-info，快照不可信"
    assert Path(inst.dist_info).is_dir(), f"dist-info 目录不存在: {inst.dist_info}"

    root = tmp_path / "_f3_dry"
    root.mkdir(exist_ok=True)
    try:
        env_before = _venv_snapshot(inst)
        assert env_before, "★ 环境快照为空 —— 无法建立有效保护"
        # 必须真的覆盖到本产品的安装记录
        assert any(k.startswith("RECORD:") for k in env_before), \
            "★ 快照未涵盖 RECORD 安装记录"
        assert any(k.startswith("FILE:") for k in env_before), \
            "★ 快照未涵盖任何安装文件"

        svc = UninstallService(root, python=inst.python)
        pid = svc.plan().plan_id
        res = svc.execute(pid, confirm=True, dry_run=True)

        # 原有断言：dry_run 的返回契约
        assert res["status"] == "UNINSTALL_SKIPPED"
        assert res["deleted"] == []
        assert res["would_delete"]

        # ★ 新增断言：真实开发环境前后完全一致
        env_after = _venv_snapshot(inst)
        _assert_env_unchanged(env_before, env_after, "dry_run=True")
    finally:
        import shutil

        shutil.rmtree(root, ignore_errors=True)


# ============================================================ 真实安装卸载（场景 A/B/C）


def test_real_install_then_uninstall(tmp_path: Path, wheel_path: Path) -> None:
    """★ 场景 A/B/C 合一：真实安装 → 计划 → 卸载 → 用户数据完整。"""
    venv, py = _install(tmp_path / "inst", wheel_path)
    root = tmp_path / "factory_root"
    _make_user_data(root)

    before = _root_snapshot(root)
    sp = next(venv.glob("lib/python*/site-packages"))
    assert (sp / "ai_factory_os").is_dir(), "安装应成功"

    svc = UninstallService(root, python=str(py))
    inst = svc.installation()
    assert inst is not None and inst.method == "wheel"

    p = svc.plan().to_dict()
    assert p["counts"]["removable"] > 100
    assert _root_snapshot(root) == before, "计划阶段不得动用户数据"

    res = svc.execute(p["plan_id"], confirm=True, operator="test")
    assert res["status"] == UNINSTALL_SUCCEEDED, res.get("failures")
    assert res["verification"]["package_removed"] is True
    assert res["verification"]["factory_root_unchanged"] is True

    # 程序文件已删
    assert not (sp / "ai_factory_os").exists()
    assert not (sp / "apps").exists()
    assert not list(sp.glob("ai_software_factory*"))
    assert not (venv / "bin" / "factory").exists()

    # ★ 用户数据一字未动
    assert _root_snapshot(root) == before

    # 第三方包保留
    assert list(sp.glob("fastapi*")), "★ 第三方包被误删"
    assert list(sp.glob("pip*")), "★ pip 被误删"


def test_uninstall_second_time_rejected(tmp_path: Path, wheel_path: Path) -> None:
    """★ 重复卸载：第二次必然 PLAN_REJECTED（安装已不存在）。"""
    venv, py = _install(tmp_path / "i2", wheel_path)
    root = tmp_path / "r2"
    root.mkdir()
    svc = UninstallService(root, python=str(py))
    p = svc.plan()
    first = svc.execute(p.plan_id, confirm=True)
    assert first["status"] == UNINSTALL_SUCCEEDED

    second = svc.execute(p.plan_id, confirm=True)
    assert second["status"] == PLAN_REJECTED, "重复执行必须拒绝"


def test_uninstall_does_not_touch_other_packages(tmp_path: Path,
                                                 wheel_path: Path) -> None:
    """★ 相邻第三方包（含名称相似者）必须保留。"""
    venv, py = _install(tmp_path / "i3", wheel_path)
    sp = next(venv.glob("lib/python*/site-packages"))
    # 造一个名字相似的"别人的包"
    fake = sp / "ai_factory_os_extra"
    fake.mkdir()
    (fake / "__init__.py").write_text("# 别人的包", encoding="utf-8")

    root = tmp_path / "r3"
    root.mkdir()
    svc = UninstallService(root, python=str(py))
    svc.execute(svc.plan().plan_id, confirm=True)

    assert fake.is_dir(), "★ 名字相似的其他包被误删"
    assert (fake / "__init__.py").exists()


def test_unknown_files_inside_package_are_preserved(tmp_path: Path,
                                                    wheel_path: Path) -> None:
    """★ 用户手动放进包目录的文件（不在 RECORD）不得被删。"""
    venv, py = _install(tmp_path / "i4", wheel_path)
    sp = next(venv.glob("lib/python*/site-packages"))
    pkg = sp / "ai_factory_os"
    user_file = pkg / "MY_CUSTOM_NOTES.txt"
    user_file.write_text("用户自己放的", encoding="utf-8")

    root = tmp_path / "r4"
    root.mkdir()
    svc = UninstallService(root, python=str(py))
    svc.execute(svc.plan().plan_id, confirm=True)

    # 不在 RECORD 的文件不会被删除；包目录因非空也不会被 rmdir
    assert user_file.exists(), "★ 未登记的用户文件被删了"
    assert user_file.read_text(encoding="utf-8") == "用户自己放的"


# ============================================================ CLI 真实入口


def _cli(argv: list[str], root: Path) -> tuple[int, str]:
    code = ("import sys; sys.path.insert(0,'src'); sys.path.insert(0,'.');"
            "from apps.cli.main import main; sys.exit(main(sys.argv[1:]))")
    r = subprocess.run([sys.executable, "-c", code, "--root", str(root)] + argv,
                       cwd=str(REPO_ROOT), capture_output=True, text=True,
                       timeout=180)
    return r.returncode, r.stdout + r.stderr


def test_cli_capabilities(tmp_path: Path) -> None:
    rc, out = _cli(["uninstall", "capabilities"], tmp_path)
    assert rc == 0
    assert "永不删除" in out


def test_cli_execute_without_confirm_refused(tmp_path: Path) -> None:
    root = tmp_path / "root"
    root.mkdir()
    rc, out = _cli(["uninstall", "execute", "--plan-id", "x"], root)
    assert rc == 2
    assert "confirm" in out


def test_cli_execute_without_plan_id_refused(tmp_path: Path) -> None:
    root = tmp_path / "root"
    root.mkdir()
    rc, out = _cli(["uninstall", "execute", "--confirm"], root)
    assert rc == 2
    assert "plan-id" in out


def test_cli_full_cycle(tmp_path: Path, wheel_path: Path) -> None:
    """★ CLI 跨进程完整卸载。"""
    venv, py = _install(tmp_path / "cli", wheel_path)
    root = tmp_path / "croot"
    _make_user_data(root)
    before = _root_snapshot(root)

    rc, out = _cli(["uninstall", "plan", "--python", str(py), "--json"], root)
    assert rc == 10, out
    plan = json.loads(out[out.index("{"):])
    assert plan["counts"]["removable"] > 100

    rc, out = _cli(["uninstall", "execute", "--plan-id", plan["plan_id"],
                    "--confirm", "--python", str(py)], root)
    assert rc == 0, out
    assert "UNINSTALL_SUCCEEDED" in out

    sp = next(venv.glob("lib/python*/site-packages"))
    assert not list(sp.glob("ai_factory_os"))
    assert not (venv / "bin" / "factory").exists()
    assert _root_snapshot(root) == before, "★ CLI 卸载动了用户数据"


# ============================================================ 构建锁（并发安全）
#
# 背景：`pip wheel <REPO_ROOT>` 让 setuptools 在**仓库根**写中间产物
# （build/lib + build/bdist.*）。多个 pytest 进程同时构建会互相覆盖。
# 下面验证锁真的能把这把"仓库级资源"串行化。


def test_lock_file_is_shared_across_processes() -> None:
    """★ 锁文件路径是全局可见的固定位置（不是每个进程各自一份）。"""
    from scripts.test_f3_factory_uninstall import _WHEEL_LOCK_FILE

    assert _WHEEL_LOCK_FILE.is_absolute()
    assert _WHEEL_LOCK_FILE.parent == Path(tempfile.gettempdir())


def test_lock_is_exclusive_across_processes() -> None:
    """★ 核心：两个**独立进程**不能同时持锁。

    子进程 A 持锁 → 主进程尝试非阻塞获取 → 必须失败；
    A 释放后主进程获取成功。
    """
    import fcntl

    lock_path = Path(tempfile.gettempdir()) / "factory_wheel_build.lock"
    holder = subprocess.Popen(
        [sys.executable, "-c", f'''
import fcntl, time, sys
fh = open({str(lock_path)!r}, "a+")
fcntl.flock(fh.fileno(), fcntl.LOCK_EX)
print("HELD", flush=True)
time.sleep(3)
fcntl.flock(fh.fileno(), fcntl.LOCK_UN)
fh.close()
print("RELEASED", flush=True)
'''],
        stdout=subprocess.PIPE, text=True,
    )
    try:
        assert holder.stdout is not None
        assert holder.stdout.readline().strip() == "HELD"

        # 子进程持锁期间，主进程非阻塞获取必须失败
        with open(lock_path, "a+") as fh, pytest.raises(OSError):
            fcntl.flock(fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)

        # 等子进程释放
        assert holder.stdout.readline().strip() == "RELEASED"
        holder.wait(timeout=10)

        # 现在可以拿到
        with open(lock_path, "a+") as fh:
            fcntl.flock(fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)  # 不抛即成功
            fcntl.flock(fh.fileno(), fcntl.LOCK_UN)
    finally:
        if holder.poll() is None:
            holder.kill()
            holder.wait(timeout=10)


def test_lock_released_when_holder_killed() -> None:
    """★ 持锁进程被 SIGKILL ⇒ 内核自动释放锁（不留死锁）。"""
    import fcntl

    lock_path = Path(tempfile.gettempdir()) / "factory_wheel_build.lock"
    holder = subprocess.Popen(
        [sys.executable, "-c", f'''
import fcntl, time
fh = open({str(lock_path)!r}, "a+")
fcntl.flock(fh.fileno(), fcntl.LOCK_EX)
print("HELD", flush=True)
time.sleep(60)
'''],
        stdout=subprocess.PIPE, text=True,
    )
    try:
        assert holder.stdout is not None
        assert holder.stdout.readline().strip() == "HELD"

        holder.kill()
        holder.wait(timeout=10)

        # 进程死了，锁必须已由内核释放
        with open(lock_path, "a+") as fh:
            fcntl.flock(fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            fcntl.flock(fh.fileno(), fcntl.LOCK_UN)
    finally:
        if holder.poll() is None:
            holder.kill()
            holder.wait(timeout=10)


def test_lock_context_manager_releases_on_exception() -> None:
    """★ 异常退出时锁也要释放（不靠 finally 之外的运气）。"""
    import fcntl

    from scripts.test_f3_factory_uninstall import _wheel_build_lock

    lock_path = Path(tempfile.gettempdir()) / "factory_wheel_build.lock"
    with pytest.raises(RuntimeError, match="boom"), _wheel_build_lock(timeout=5):
        raise RuntimeError("boom")

    # 异常后锁必须已释放
    with open(lock_path, "a+") as fh:
        fcntl.flock(fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        fcntl.flock(fh.fileno(), fcntl.LOCK_UN)


def test_lock_timeout_raises() -> None:
    """★ 拿不到锁时按超时抛错，不无限等待。"""
    import fcntl

    from scripts.test_f3_factory_uninstall import _wheel_build_lock

    lock_path = Path(tempfile.gettempdir()) / "factory_wheel_build.lock"
    blocker = open(lock_path, "a+")  # noqa: SIM115
    try:
        fcntl.flock(blocker.fileno(), fcntl.LOCK_EX)
        with pytest.raises(TimeoutError, match="超时"), _wheel_build_lock(timeout=0.3):
            pytest.fail("不应拿到锁")
    finally:
        fcntl.flock(blocker.fileno(), fcntl.LOCK_UN)
        blocker.close()


# ============================================================ 进程身份判定（误判修复）
#
# 背景：F-3 卸载前会扫描 /proc 判断"Factory 服务是否仍在运行"。
# 旧实现 `"factory" in cmd and ("start" in cmd or "serve" in cmd)` 是裸子串匹配，
# 会把任何在含 factory 的路径下运行、且参数带 start/serve 的程序误判为服务
# （实测：并行 Codex 沙箱进程阻断卸载，报 "Factory 服务仍在运行 pid=[...]"）。
#
# 修复后按 **argv 边界**判定：只有可执行文件本身是 factory、且子命令是 serve/start 才算。


@pytest.fixture()
def _pid_helpers():
    from ai_factory_os.services.foundation.uninstall import (
        _is_factory_service_argv,
    )

    return _is_factory_service_argv


def test_codex_sandbox_not_misjudged(_pid_helpers) -> None:
    """★ Codex 沙箱进程（bwrap 包裹，命令行含仓库路径 pytest）不得被误判。"""
    argv = [
        "bwrap", "--as-pid-1", "--new-session",
        "--sandbox-policy-cwd", "/home/shenl/projects/AI_factory_OS/ai-software-factory",
        "--command-cwd", "/home/shenl/projects/AI_factory_OS/ai-software-factory",
        "/bin/bash", "-c",
        "cd /home/shenl/projects/AI_factory_OS/ai-software-factory && .venv/bin/python -m pytest -q",
    ]
    assert _pid_helpers(argv) is False


def test_pytest_process_not_misjudged(_pid_helpers) -> None:
    """★ pytest 进程（参数含 test_f3_..._uninstall.py）不得被误判。"""
    argv = [
        "/home/shenl/projects/AI_factory_OS/ai-software-factory/.venv/bin/python",
        "-m", "pytest", "scripts/test_f3_factory_uninstall.py", "-q",
    ]
    assert _pid_helpers(argv) is False


def test_repo_path_containing_factory_not_misjudged(_pid_helpers) -> None:
    """★ 仓库路径含 factory（ai-software-factory / ai_factory_os）不得触发误判。"""
    cases = [
        ["vim", "/home/shenl/projects/AI_factory_OS/ai-software-factory/README.md"],
        ["less", "/home/shenl/projects/AI_factory_OS/ai-software-factory/docs/audit/x.md"],
        ["cat", "/home/shenl/projects/AI_factory_OS/ai-software-factory/pyproject.toml"],
        ["/usr/bin/python3", "/home/shenl/projects/AI_factory_OS/some_factory_script.py"],
    ]
    for argv in cases:
        assert _pid_helpers(argv) is False, f"误判: {argv}"


def test_start_or_serve_in_args_not_misjudged(_pid_helpers) -> None:
    """★ 普通命令参数含 start / serve 不得触发误判。"""
    cases = [
        ["grep", "factory", "start"],
        ["node", "/usr/lib/systemd/server-serve.js"],
        ["python3", "-m", "http.server", "serve"],
        ["bash", "-c", "systemctl start nginx"],
        ["git", "log", "--grep", "factory serve"],
    ]
    for argv in cases:
        assert _pid_helpers(argv) is False, f"误判: {argv}"


def test_real_factory_service_detected(_pid_helpers) -> None:
    """★ 真正的 Factory 服务进程必须能被识别（不漏判）。"""
    cases = [
        ["/home/shenl/factory-venv/bin/factory", "serve", "--root", "/tmp/x"],
        ["/home/shenl/factory-venv/bin/factory", "start", "--serve", "--daemon"],
        ["factory", "serve"],
        ["factory", "start"],
    ]
    for argv in cases:
        assert _pid_helpers(argv) is True, f"漏判: {argv}"


def test_factory_without_serve_start_detected(_pid_helpers) -> None:
    """factory 的只读子命令（doctor/status）不算服务进程。"""
    cases = [
        ["/home/shenl/factory-venv/bin/factory", "doctor"],
        ["/home/shenl/factory-venv/bin/factory", "status"],
        ["/home/shenl/factory-venv/bin/factory", "uninstall", "plan"],
    ]
    for argv in cases:
        assert _pid_helpers(argv) is False, f"不应算服务: {argv}"


def test_empty_and_short_argv_safe(_pid_helpers) -> None:
    """空 argv / 单段 argv 不得抛异常，一律 False（安全拒绝）。"""
    assert _pid_helpers([]) is False
    assert _pid_helpers(["factory"]) is False


def test_self_process_excluded_from_service_scan() -> None:
    """★ 当前进程及其祖先链不得被算作"正在运行的服务"。

    卸载检查如果把发起者自己算进去是自指的 —— 它绝不可能是待卸载的服务。
    """
    from ai_factory_os.services.foundation.uninstall import (
        _factory_service_pids,
        _self_and_ancestor_pids,
    )

    ancestors = _self_and_ancestor_pids()
    assert os.getpid() in ancestors
    assert len(ancestors) >= 2, "至少包含自己和父进程"

    found = set(_factory_service_pids())
    assert not (found & ancestors), f"服务扫描包含了自身/祖先: {found & ancestors}"


def test_real_proc_scan_does_not_flag_test_runner() -> None:
    """★ 真实 /proc 扫描：pytest 自身不得出现在"服务在跑"列表里。"""
    from ai_factory_os.services.foundation.uninstall import (
        _factory_service_pids,
    )

    pids = _factory_service_pids()
    assert os.getpid() not in pids, "扫描把自己当成 Factory 服务"


def test_uninstall_not_blocked_by_parallel_tools(tmp_path: Path) -> None:
    """★ 端到端：机器上跑着其他工具（含 factory 字样路径）时，计划不得被误拒。"""
    from ai_factory_os.services.foundation.uninstall import (
        _factory_service_pids,
    )

    # 当前环境（含并行 Codex / pytest）不应识别出任何 Factory 服务
    fake_pids = _factory_service_pids()
    assert fake_pids == [], (
        f"当前环境无真实 Factory 服务，但扫描出 {fake_pids} —— "
        "说明仍在误判普通进程"
    )


# ============================================ 环境快照自检（保护断言本身可信）
#
# 上面两处保护依赖 _venv_snapshot / _assert_env_unchanged。
# 如果这两个 helper 是"永远返回一致"的空壳，保护就是假的。
# 下面用**人工构造的差异**证明它真的能检出删除/修改/新增。
# 注意：只操作字典副本，不触碰任何真实文件。


def test_env_snapshot_covers_product_installation() -> None:
    """★ 快照必须真正覆盖本产品的安装记录与文件。"""
    inst = detect_installation()
    assert inst is not None
    snap = _venv_snapshot(inst)

    assert any(k.startswith("RECORD:") for k in snap), "未覆盖 RECORD"
    assert any(k.startswith("FILE:") for k in snap), "未覆盖安装文件"
    assert any("dist-info/METADATA" in k for k in snap), "未覆盖 METADATA"
    assert "BIN:factory" in snap, "未覆盖 bin/factory"

    # editable 形态下 RECORD 指向仓库源码 —— 必须是明确的外部引用标记
    # （否则说明我们把仓库源码当成了 venv 内容，判定逻辑有误）
    assert not any(
        v[0] == "<missing>" and k.startswith("FILE:")
        for k, v in snap.items()
    ), f"存在记录为 missing 的安装文件: {[k for k,v in snap.items() if v[0]=='<missing>']}"


def test_env_snapshot_detects_deletion() -> None:
    """★ 自检：删除一个条目必须被检出（证明保护断言不是空壳）。"""
    inst = detect_installation()
    assert inst is not None
    before = _venv_snapshot(inst)
    victim = next(k for k in before if k.startswith("FILE:"))
    after = dict(before)
    del after[victim]

    with pytest.raises(AssertionError, match="消失"):
        _assert_env_unchanged(before, after, "自检")


def test_env_snapshot_detects_modification() -> None:
    """★ 自检：内容改变必须被检出。"""
    inst = detect_installation()
    assert inst is not None
    before = _venv_snapshot(inst)
    victim = next(k for k in before if before[k][1] > 0)
    after = dict(before)
    after[victim] = ("0" * 64, before[victim][1])

    with pytest.raises(AssertionError, match="内容改变"):
        _assert_env_unchanged(before, after, "自检")


def test_env_snapshot_detects_addition() -> None:
    """★ 自检：新增条目必须被检出。"""
    inst = detect_installation()
    assert inst is not None
    before = _venv_snapshot(inst)
    after = dict(before)
    after["FILE:__planted_should_not_exist__"] = ("deadbeef", 1)

    with pytest.raises(AssertionError, match="新增"):
        _assert_env_unchanged(before, after, "自检")


def test_env_snapshot_is_idempotent_and_readonly() -> None:
    """★ 快照本身只读：连续两次结果一致，且不产生任何文件改动。"""
    inst = detect_installation()
    assert inst is not None
    a = _venv_snapshot(inst)
    b = _venv_snapshot(inst)
    assert a == b, "快照不可重复 —— 说明存在非只读副作用或读取不稳定"
    _assert_env_unchanged(a, b, "重复快照")
