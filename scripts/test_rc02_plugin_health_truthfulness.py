"""RC-02 专项：Plugin Health 真实性。

## 缺陷（已修复）

`plugin_health()` 原来：

```python
executor_ok = plugin_id in PROVIDER_EXECUTORS or p["type"] in ("agent","skill","tool","model")
health = "OK" if executor_ok else "NO_EXECUTOR"
```

⇒ **类型名即健康**：`agent/skill/tool/model` 无论状态、无论有无执行器，
一律 `health=OK`。实测 `REGISTERED` + 零执行器也报 OK。

## 修复后的四维契约

| 维度 | 字段 | 取值 |
|---|---|---|
| 生命周期 | `status` / `lifecycle_state` / `enabled` | REGISTERED / ENABLED / DISABLED / FAILED |
| 执行能力 | `executor` | REGISTERED / NONE |
| 依赖 | `dependencies_ok` / `missing_dependencies` | bool / list |
| 健康结论 | `health` | OK / NOT_RUNNING / NOT_SUPPORTED / DEPENDENCY_MISSING / FAILED |

判定优先级（失败的说明优先）：
```
依赖缺失 > FAILED > 未启用(NOT_RUNNING) > 有执行器(OK) > 无执行器(NOT_SUPPORTED)
```

## 明确不做的事

- `REGISTERED` ≠ `HEALTHY`
- `ENABLED` ≠ `HEALTHY`（ENABLED 只表示允许执行）
- 不跨域探测 Agent/Skill/Tool/Model 的业务健康（如实返回 NOT_SUPPORTED）
- 不替代 `MCPAdapter.health()`（MCP 的进程级健康由领域层负责）
"""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT))
sys.path.insert(0, str(REPO_ROOT / "src"))

from ai_factory_os.infrastructure.plugins import kernel as K

PLUGIN_TYPES = ("agent", "skill", "tool", "model")


def _reg(root: Path, pid: str, *, ptype: str = "tool",
         deps: list[str] | None = None) -> None:
    K.register_plugin(root, plugin_id=pid, name=pid, version="1.0.0",
                      type=ptype, dependencies=list(deps or []))


def _h(root: Path, pid: str) -> dict:
    return K.plugin_health(root, pid)


# ============================================================ 生命周期维度


@pytest.mark.parametrize("ptype", PLUGIN_TYPES)
def test_registered_is_not_ok(tmp_path: Path, ptype: str) -> None:
    """★ 核心回归：REGISTERED + 无执行器 ⇒ 绝不 OK（原假阳性）。"""
    _reg(tmp_path, f"p.{ptype}", ptype=ptype)
    h = _h(tmp_path, f"p.{ptype}")
    assert h["health"] != "OK", f"{ptype} REGISTERED 不得报 OK"
    assert h["health"] == "NOT_RUNNING"
    assert h["status"] == "REGISTERED"
    assert h["enabled"] is False
    assert h["executor"] == "NONE"


@pytest.mark.parametrize("ptype", PLUGIN_TYPES)
def test_enabled_without_executor_is_not_supported(tmp_path: Path, ptype: str) -> None:
    """★ ENABLED ≠ HEALTHY：启用只表示"允许执行"，不代表"已有能力"。"""
    _reg(tmp_path, f"p.{ptype}", ptype=ptype)
    K.plugin_status(tmp_path, f"p.{ptype}", target="ENABLED")
    h = _h(tmp_path, f"p.{ptype}")
    assert h["status"] == "ENABLED"
    assert h["enabled"] is True
    assert h["health"] != "OK"
    assert h["health"] == "NOT_SUPPORTED"
    assert "领域" in h["reason"] or "执行器" in h["reason"]


def test_disabled_is_not_ok(tmp_path: Path) -> None:
    _reg(tmp_path, "p.dis")
    K.plugin_status(tmp_path, "p.dis", target="ENABLED")
    K.plugin_status(tmp_path, "p.dis", target="DISABLED")
    h = _h(tmp_path, "p.dis")
    assert h["health"] == "NOT_RUNNING"
    assert h["enabled"] is False


def test_enabled_with_executor_is_ok(tmp_path: Path) -> None:
    _reg(tmp_path, "p.exec", ptype="provider")
    K.plugin_status(tmp_path, "p.exec", target="ENABLED")
    K.register_executor("p.exec", lambda inp: {"ok": True, "result": "x"})
    try:
        h = _h(tmp_path, "p.exec")
        assert h["health"] == "OK"
        assert h["executor"] == "REGISTERED"
        assert h["enabled"] is True
    finally:
        K.PROVIDER_EXECUTORS.pop("p.exec", None)


def test_executor_without_enable_is_not_ok(tmp_path: Path) -> None:
    """有执行器但未启用 ⇒ 仍不是 OK（生命周期优先于能力）。"""
    _reg(tmp_path, "p.exec2", ptype="provider")
    K.register_executor("p.exec2", lambda inp: {"ok": True})
    try:
        assert _h(tmp_path, "p.exec2")["health"] == "NOT_RUNNING"
    finally:
        K.PROVIDER_EXECUTORS.pop("p.exec2", None)


def test_failed_status_is_failed(tmp_path: Path) -> None:
    """生命周期 FAILED ⇒ health FAILED（不伪装成其他状态）。"""
    _reg(tmp_path, "p.fail", ptype="provider")
    # 直接把注册表里的状态改成 FAILED（模拟运行失败后的治理状态）
    from ai_factory_os.infrastructure.plugins import kernel as _K

    data = _K._load(tmp_path, "plugins")
    for rec in data:
        if rec["plugin_id"] == "p.fail":
            rec["status"] = "FAILED"
    _K._save(tmp_path, "plugins", data)

    h = _h(tmp_path, "p.fail")
    assert h["status"] == "FAILED"
    assert h["health"] == "FAILED"


# ============================================================ 依赖维度


def test_missing_dependency_dominates(tmp_path: Path) -> None:
    """依赖缺失优先于"无执行器"——它更根本。"""
    _reg(tmp_path, "p.need", ptype="tool", deps=["ghost.dep"])
    K.plugin_status(tmp_path, "p.need", target="ENABLED")
    h = _h(tmp_path, "p.need")
    assert h["health"] == "DEPENDENCY_MISSING"
    assert h["dependencies_ok"] is False
    assert h["missing_dependencies"] == ["ghost.dep"]


def test_satisfied_dependency(tmp_path: Path) -> None:
    _reg(tmp_path, "dep.a")
    _reg(tmp_path, "p.ok", ptype="tool", deps=["dep.a"])
    h = _h(tmp_path, "p.ok")
    assert h["dependencies_ok"] is True
    assert h["missing_dependencies"] == []


def test_missing_dep_beats_ok(tmp_path: Path) -> None:
    """即使有执行器且已启用，依赖缺失也必须报 DEPENDENCY_MISSING。"""
    _reg(tmp_path, "p.both", ptype="provider", deps=["ghost.x"])
    K.plugin_status(tmp_path, "p.both", target="ENABLED")
    K.register_executor("p.both", lambda inp: {"ok": True})
    try:
        assert _h(tmp_path, "p.both")["health"] == "DEPENDENCY_MISSING"
    finally:
        K.PROVIDER_EXECUTORS.pop("p.both", None)


# ============================================================ 契约完整性


@pytest.mark.parametrize("ptype", PLUGIN_TYPES + ("provider", "mcp"))
def test_health_payload_shape(tmp_path: Path, ptype: str) -> None:
    """四维字段必须齐全，且可在 responses 中被独立消费。"""
    _reg(tmp_path, f"s.{ptype}", ptype=ptype)
    h = _h(tmp_path, f"s.{ptype}")
    for key in ("plugin_id", "type", "status", "lifecycle_state", "enabled",
                "executor", "dependencies_ok", "missing_dependencies",
                "health", "reason", "domain_probe_supported",
                "domain_note", "checked_at"):
        assert key in h, f"缺字段 {key}"
    assert h["status"] == h["lifecycle_state"]
    assert h["domain_probe_supported"] is False


def test_mcp_points_to_domain_health(tmp_path: Path) -> None:
    """★ 不抹平 MCP 语义：Kernel 明确指向 MCPAdapter.health()。"""
    _reg(tmp_path, "p.mcp", ptype="mcp")
    h = _h(tmp_path, "p.mcp")
    assert "MCPAdapter.health()" in h["domain_note"]
    assert h["health"] != "OK"


def test_missing_plugin_raises(tmp_path: Path) -> None:
    with pytest.raises(ValueError, match="不存在"):
        K.plugin_health(tmp_path, "nobody")


def test_health_does_not_create_files(tmp_path: Path) -> None:
    """★ 只读：health 查询不得写盘（承接 P-079 要求）。"""
    _reg(tmp_path, "p.ro")
    reg = tmp_path / "ops" / "plugins" / "plugins.json"
    sha0 = reg.read_bytes()
    mt0 = reg.stat().st_mtime_ns
    for _ in range(3):
        _h(tmp_path, "p.ro")
    assert reg.read_bytes() == sha0
    assert reg.stat().st_mtime_ns == mt0


# ============================================================ 与 RC-01 契约共存


def test_health_does_not_grant_execution(tmp_path: Path) -> None:
    """★ health 是只读投影，不得改变生命周期（ENABLED 仍只看 enable）。"""
    _reg(tmp_path, "p.guard", ptype="tool")
    _h(tmp_path, "p.guard")
    rec = K.get_plugin(tmp_path, "p.guard")
    assert rec["status"] == "REGISTERED", "health 查询不得隐式 enable"


def test_install_register_enable_still_independent(tmp_path: Path) -> None:
    """★ 保留 Install ≠ Register ≠ Enable：健康查询不参与三者转换。"""
    _reg(tmp_path, "p.ire", ptype="mcp")
    assert _h(tmp_path, "p.ire")["status"] == "REGISTERED"
    K.plugin_status(tmp_path, "p.ire", target="ENABLED")
    assert _h(tmp_path, "p.ire")["status"] == "ENABLED"
    K.plugin_status(tmp_path, "p.ire", target="DISABLED")
    assert _h(tmp_path, "p.ire")["status"] == "DISABLED"
