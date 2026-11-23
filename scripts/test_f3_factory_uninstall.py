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

import hashlib
import json
import subprocess
import sys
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
    """构建一次 wheel，供所有真实安装测试复用。"""
    d = tmp_path_factory.mktemp("wheel")
    r = subprocess.run(
        [sys.executable, "-m", "pip", "wheel", str(REPO_ROOT),
         "--no-deps", "-q", "-w", str(d)],
        capture_output=True, text=True, timeout=600)
    assert r.returncode == 0, r.stderr[-2000:]
    wheels = list(d.glob("*.whl"))
    assert wheels, "wheel 构建失败"
    return wheels[0]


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


def test_plan_is_readonly_on_user_data() -> None:
    inst = detect_installation()
    assert inst is not None
    root = Path(inst.install_root).parent / "_f3_plan_root"
    root.mkdir(exist_ok=True)
    try:
        _make_user_data(root)
        before = _root_snapshot(root)
        UninstallService(root, python=inst.python).plan()
        assert _root_snapshot(root) == before, "★ 计划修改了用户数据"
    finally:
        import shutil

        shutil.rmtree(root, ignore_errors=True)


def test_plan_categories_are_disjoint() -> None:
    inst = detect_installation()
    assert inst is not None
    root = Path(inst.install_root).parent / "_f3_cat_root"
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


def test_plan_preserves_factory_root_paths() -> None:
    inst = detect_installation()
    assert inst is not None
    root = Path(inst.install_root).parent / "_f3_pres"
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
    """★ 无 confirm 一律拒绝（无 --force 绕过）。"""
    inst = detect_installation()
    assert inst is not None
    root = tmp_path / "root"
    root.mkdir()
    svc = UninstallService(root, python=inst.python)
    pid = svc.plan().plan_id
    res = svc.execute(pid, confirm=False)
    assert res["status"] == PLAN_REJECTED
    assert "确认" in res["reason"]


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


def test_dry_run_deletes_nothing() -> None:
    inst = detect_installation()
    assert inst is not None
    root = Path(inst.install_root).parent / "_f3_dry"
    root.mkdir(exist_ok=True)
    try:
        svc = UninstallService(root, python=inst.python)
        pid = svc.plan().plan_id
        res = svc.execute(pid, confirm=True, dry_run=True)
        assert res["status"] == "UNINSTALL_SKIPPED"
        assert res["deleted"] == []
        assert res["would_delete"]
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
