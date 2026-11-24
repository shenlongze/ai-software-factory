"""RC-02 第二阶段专项：Plugin Health API 投影一致性。

## 缺陷（本阶段修复）

第一阶段修好了 `K.plugin_health()`，但**只有 `/health` 走新逻辑**：

| 入口 | 修复前 | 来源 |
|---|---|---|
| `GET /api/v1/plugins/{id}/health` | `NOT_RUNNING` ✅ | `K.plugin_health()` |
| `GET /api/v1/plugins` (list) | `OK` ❌ | 持久化 `record["health"]` |
| `GET /api/v1/plugins/{id}` (detail) | `OK` ❌ | 同上 |
| `GET /api/v1/plugins/{id}/status` | `OK` ❌ | 同上 |

根因：
1. `kernel.py` 注册时写死 `"health": "OK"`（两个构造点）
2. API 的 list/detail/status 直接读这个持久化字段

## 修复

- 移除持久化 `health` 快照（两处构造点）
- 新增 `K.plugin_health_projection()`，list/detail/status/health 共用
- API 返回 `health_source="plugin_kernel_live"` 与
  `persisted_health_stale`（历史记录残留值，仅供诊断，**不参与判定**）

## 核心反例

持久化里仍有 `health=OK`（历史数据）时，四个入口都必须返回实时真值。
"""

from __future__ import annotations

import hashlib
import json
import os
import sys
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT))
sys.path.insert(0, str(REPO_ROOT / "src"))

from fastapi import FastAPI
from fastapi.testclient import TestClient

from ai_factory_os.infrastructure.plugins import kernel as K

TOKEN = "rc02b-token-0000aaaa1111bbbb2222cccc"


@pytest.fixture()
def client(tmp_path: Path):
    root = tmp_path / "root"
    (root / "api").mkdir(parents=True)
    auth = root / "api" / "auth.json"
    auth.write_text(json.dumps({"version": 1, "principals": [{
        "principal_id": "tester",
        "token_sha256": hashlib.sha256(TOKEN.encode()).hexdigest(),
        "permissions": ["api:read", "plugin:read", "plugin:manage"],
    }]}), encoding="utf-8")
    os.chmod(auth, 0o600)

    from apps.api.plugins import plugin_router
    from apps.api.security import install_security, load_api_config

    app = FastAPI()
    install_security(app, load_api_config(root, auth_file=auth, require_auth=True))
    app.include_router(plugin_router)
    c = TestClient(app)
    yield {"root": root, "client": c, "auth": {"Authorization": f"Bearer {TOKEN}"}}
    for pid in list(K.PROVIDER_EXECUTORS):
        K.PROVIDER_EXECUTORS.pop(pid, None)


def _reg(root: Path, pid: str, *, ptype: str = "tool",
         deps: list[str] | None = None) -> None:
    K.register_plugin(root, plugin_id=pid, name=pid, version="1.0.0",
                      type=ptype, dependencies=list(deps or []))


def _health_everywhere(env: dict, pid: str) -> dict[str, str]:
    """取四个入口的 health 值。"""
    c, h = env["client"], env["auth"]
    items = c.get("/api/v1/plugins", headers=h).json()["items"]
    return {
        "list": next(x["health"] for x in items if x["plugin_id"] == pid),
        "detail": c.get(f"/api/v1/plugins/{pid}", headers=h).json()["health"],
        "status": c.get(f"/api/v1/plugins/{pid}/status", headers=h).json()["health"],
        "health": c.get(f"/api/v1/plugins/{pid}/health", headers=h).json()["health"],
    }


# ============================================================ 四入口一致性


def test_registered_consistent_across_all_entries(client) -> None:
    _reg(client["root"], "c.reg", ptype="agent")
    got = _health_everywhere(client, "c.reg")
    assert set(got.values()) == {"NOT_RUNNING"}, got


def test_enabled_no_executor_consistent(client) -> None:
    _reg(client["root"], "c.en", ptype="tool")
    K.plugin_status(client["root"], "c.en", target="ENABLED")
    got = _health_everywhere(client, "c.en")
    assert set(got.values()) == {"NOT_SUPPORTED"}, got


def test_enabled_with_executor_consistent(client) -> None:
    _reg(client["root"], "c.exec", ptype="provider")
    K.plugin_status(client["root"], "c.exec", target="ENABLED")
    K.register_executor("c.exec", lambda inp: {"ok": True})
    got = _health_everywhere(client, "c.exec")
    assert set(got.values()) == {"OK"}, got


def test_disabled_consistent(client) -> None:
    _reg(client["root"], "c.dis", ptype="mcp")
    K.plugin_status(client["root"], "c.dis", target="ENABLED")
    K.plugin_status(client["root"], "c.dis", target="DISABLED")
    got = _health_everywhere(client, "c.dis")
    assert set(got.values()) == {"NOT_RUNNING"}, got


def test_dependency_missing_consistent(client) -> None:
    _reg(client["root"], "c.dep", ptype="tool", deps=["ghost.dep"])
    K.plugin_status(client["root"], "c.dep", target="ENABLED")
    got = _health_everywhere(client, "c.dep")
    assert set(got.values()) == {"DEPENDENCY_MISSING"}, got


def test_executor_raises_does_not_flip_health(client) -> None:
    """执行器存在但调用会抛错 —— health 仍按契约报 OK（可执行 ≠ 每次调用都成功）。"""
    _reg(client["root"], "c.boom", ptype="provider")
    K.plugin_status(client["root"], "c.boom", target="ENABLED")

    def _boom(inp):
        raise RuntimeError("executor failed")

    K.register_executor("c.boom", _boom)
    try:
        got = _health_everywhere(client, "c.boom")
        # 契约：health 判断「能否执行」而非「上次执行是否成功」；四入口仍须一致
        assert len(set(got.values())) == 1, got
        assert got["health"] == "OK"
    finally:
        K.PROVIDER_EXECUTORS.pop("c.boom", None)


# ============================================================ 核心反例


def test_stale_persisted_ok_is_overridden(client) -> None:
    """★ 核心反例：持久化残留 health=OK，实时必须为 NOT_RUNNING。"""
    root = client["root"]
    _reg(root, "s.one", ptype="tool")

    # 人为注入陈旧值（模拟升级前的历史数据）
    data = K._load(root, "plugins")
    for rec in data:
        if rec["plugin_id"] == "s.one":
            rec["health"] = "OK"
    K._save(root, "plugins", data)

    got = _health_everywhere(client, "s.one")
    assert set(got.values()) == {"NOT_RUNNING"}, (
        f"持久化 OK 不得泄漏到任何入口，实得 {got}")

    # 陈旧值必须可见（供诊断），但不得参与判定
    detail = client["client"].get("/api/v1/plugins/s.one",
                                  headers=client["auth"]).json()
    assert detail["persisted_health_stale"] == "OK"
    assert detail["health"] == "NOT_RUNNING"
    assert detail["health_source"] == "plugin_kernel_live"


def test_stale_ok_visible_but_not_authoritative(client) -> None:
    root = client["root"]
    _reg(root, "s.two", ptype="agent")
    data = K._load(root, "plugins")
    for rec in data:
        if rec["plugin_id"] == "s.two":
            rec["health"] = "OK"
    K._save(root, "plugins", data)

    st = client["client"].get("/api/v1/plugins/s.two/status",
                              headers=client["auth"]).json()
    assert st["persisted_health_stale"] == "OK"
    assert st["health"] == "NOT_RUNNING"
    assert st["health_source"] == "plugin_kernel_live"


# ============================================================ 持久化不再写入 health


def test_registration_does_not_persist_health(tmp_path: Path) -> None:
    """★ 新注册记录不得再持久化 health 快照。"""
    r = tmp_path / "r"
    _reg(r, "n.one", ptype="tool")
    rec = K.get_plugin(r, "n.one")
    assert "health" not in rec, f"注册记录不应含 health 快照: {rec.get('health')!r}"


def test_builtin_record_has_no_health(tmp_path: Path) -> None:
    """★ 内置插件记录同样不得持久化 health。"""
    r = tmp_path / "r"
    K.bootstrap(r)
    for p in K.list_plugins(r):
        assert "health" not in p, f"{p['plugin_id']} 仍持久化了 health"


# ============================================================ 契约边界


def test_health_does_not_change_lifecycle(client) -> None:
    """health 查询是只读投影，不得改变生命周期（RC-01 契约）。"""
    root = client["root"]
    _reg(root, "x.guard", ptype="tool")
    _health_everywhere(client, "x.guard")
    assert K.get_plugin(root, "x.guard")["status"] == "REGISTERED"


def test_list_does_not_mutate_registry(client) -> None:
    root = client["root"]
    _reg(root, "x.ro")
    reg = root / "ops" / "plugins" / "plugins.json"
    sha0 = reg.read_bytes()
    mt0 = reg.stat().st_mtime_ns
    for _ in range(3):
        client["client"].get("/api/v1/plugins", headers=client["auth"])
    assert reg.read_bytes() == sha0
    assert reg.stat().st_mtime_ns == mt0


def test_unknown_plugin_detail_404(client) -> None:
    r = client["client"].get("/api/v1/plugins/nope", headers=client["auth"])
    assert r.status_code == 404
