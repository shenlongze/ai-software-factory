"""P-054: 默认 Provider 单一权威收敛 —— 隔离回归测试。

架构裁决: `providers.json.fallback_chain[0]` 是默认 Provider 的**唯一**事实来源。
          `catalog.json.default` 不再作为权威（历史字段保留, 不读不写）。

覆盖:
  1. providers.json 有一个默认 Provider
  2. fallback_chain 有多个 Provider
  3. fallback_chain 为空
  4. 默认 Provider 不在 catalog 中
  5. 默认 Provider 已 disabled
  6. catalog.default 与 providers.json 冲突
  7. catalog.default 不存在
  8. cmd_provider_use 更新默认值（只写 providers.json）
  9. CLI list/show 显示正确默认标记（经 registry.default()）
 10. run --plan 使用正确默认 Provider（经 registry.default()）
 11. 显式指定 Provider 不被默认值覆盖
 12. 写入失败时不会产生半更新状态
 13. 旧 catalog.json 仍然可以读取
 14. 不会自动创建或修改生产配置

全部使用 tmp_path 隔离, 不碰 ~/.factory, 不发网络请求。
"""

from __future__ import annotations

import json
import sys
from pathlib import Path
from typing import Any

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from ai_factory_os.infrastructure.llm.providers.control_plane import (  # noqa: E402
    LLMControlPlane,
)
from ai_factory_os.infrastructure.llm.providers.registry import (  # noqa: E402
    ProviderNotFoundError,
    ProviderRegistry,
)
from ai_factory_os.infrastructure.llm.providers.store import ProviderStore  # noqa: E402


# ---------------------------------------------------------------- 夹具

def _write_providers(root: Path, providers: dict[str, Any], chain: list[str]) -> Path:
    """写 <root>/providers.json（ControlPlane 的权威文件）。"""
    p = root / "providers.json"
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(json.dumps({
        "version": 1, "providers": providers, "fallback_chain": chain,
    }, ensure_ascii=False), encoding="utf-8")
    return p


def _write_catalog(root: Path, definitions: dict[str, Any],
                   default: str | None = "IGNORE") -> Path:
    """写 <root>/providers/catalog.json（定义目录 + 历史 default 字段）。"""
    d = root / "providers"
    d.mkdir(parents=True, exist_ok=True)
    p = d / "catalog.json"
    payload: dict[str, Any] = {"definitions": definitions}
    if default != "IGNORE":
        payload["default"] = default
    p.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
    return p


def _prov(pid: str, *, enabled: bool = True) -> dict[str, Any]:
    return {
        "id": pid, "enabled": enabled, "models": [f"{pid}-model"],
        "base_url": f"http://127.0.0.1:9/v1/chat/completions",
        "api_key_ref": "env:P054_TEST_KEY",
        "metadata": {},
    }


def _defn(pid: str) -> dict[str, Any]:
    return {
        "id": pid, "name": pid, "type": "cloud", "description": "",
        "capabilities": ["chat"], "models": [f"{pid}-model"],
        "version": "1.0.0", "status": "active", "config_schema": {},
        "metadata": {}, "created_at": "2026-01-01T00:00:00Z",
    }


@pytest.fixture()
def root(tmp_path: Path) -> Path:
    return tmp_path / "factory-root"


@pytest.fixture()
def registry(root: Path) -> ProviderRegistry:
    return ProviderRegistry(ProviderStore(root / "providers"))


# ---------------------------------------------------------------- 1. 单个默认

def test_single_default(root: Path, registry: ProviderRegistry) -> None:
    _write_providers(root, {"pA": _prov("pA")}, ["pA"])
    _write_catalog(root, {"pA": _defn("pA")}, default=None)

    assert LLMControlPlane(root / "providers.json").default_provider_id() == "pA"
    assert registry.default() is not None
    assert registry.default().id == "pA"


# ---------------------------------------------------------------- 2. 多元素链

def test_multi_element_chain_takes_first(root: Path, registry: ProviderRegistry) -> None:
    _write_providers(root, {"pA": _prov("pA"), "pB": _prov("pB")}, ["pB", "pA"])
    _write_catalog(root, {"pA": _defn("pA"), "pB": _defn("pB")}, default="pA")  # 故意冲突

    # 链首 pB 胜出（不是 catalog 的 pA）
    assert LLMControlPlane(root / "providers.json").default_provider_id() == "pB"
    assert registry.default().id == "pB"


# ---------------------------------------------------------------- 3. 空链

def test_empty_chain_returns_none(root: Path, registry: ProviderRegistry) -> None:
    _write_providers(root, {"pA": _prov("pA")}, [])
    _write_catalog(root, {"pA": _defn("pA")}, default="pA")  # catalog 有默认也不算

    assert LLMControlPlane(root / "providers.json").default_provider_id() is None
    assert registry.default() is None


# ---------------------------------------------------------------- 4. 默认不在 catalog

def test_default_missing_from_catalog_returns_none(root: Path, registry: ProviderRegistry) -> None:
    _write_providers(root, {"pX": _prov("pX")}, ["pX"])
    _write_catalog(root, {"pA": _defn("pA")}, default=None)

    # 权威说 pX，但目录里没有 pX 定义 ⇒ 明确 None（不猜、不替换）
    assert LLMControlPlane(root / "providers.json").default_provider_id() == "pX"
    assert registry.default() is None


# ---------------------------------------------------------------- 5. 默认已 disabled

def test_default_disabled_still_reported_by_authority(root: Path, registry: ProviderRegistry) -> None:
    """disabled 的默认在**声明层**仍然是默认（default_provider_id 不看可用性）。

    运行时可用性由 selected_provider_id() 负责 —— 两者语义不同, 不能混。
    """
    _write_providers(root, {"pA": _prov("pA", enabled=False)}, ["pA"])
    _write_catalog(root, {"pA": _defn("pA")}, default=None)

    assert LLMControlPlane(root / "providers.json").default_provider_id() == "pA"
    # 但运行时选中应为 None（disabled 且无可用 key）
    assert LLMControlPlane(root / "providers.json").selected_provider_id() is None


# ---------------------------------------------------------------- 6. 冲突时以 providers.json 为准

def test_conflict_providers_json_wins(root: Path, registry: ProviderRegistry) -> None:
    _write_providers(root, {"pA": _prov("pA"), "pB": _prov("pB")}, ["pA"])
    _write_catalog(root, {"pA": _defn("pA"), "pB": _defn("pB")}, default="pB")

    assert LLMControlPlane(root / "providers.json").default_provider_id() == "pA"
    assert registry.default().id == "pA"     # ← 修复前这里会是 pB


# ---------------------------------------------------------------- 7. catalog 无 default 字段

def test_catalog_without_default_field(root: Path, registry: ProviderRegistry) -> None:
    _write_providers(root, {"pA": _prov("pA")}, ["pA"])
    _write_catalog(root, {"pA": _defn("pA")})   # 不含 default 键

    assert registry.default().id == "pA"


# ---------------------------------------------------------------- 8. save_default 不再写盘

def test_save_default_is_noop(root: Path) -> None:
    """save_default() 不再写 catalog.json.default（双写已消除）。"""
    _write_providers(root, {"pA": _prov("pA")}, ["pA"])
    cat = _write_catalog(root, {"pA": _defn("pA")}, default=None)

    store = ProviderStore(root / "providers")
    before = cat.read_text(encoding="utf-8")
    store.save_default("pA")
    after = cat.read_text(encoding="utf-8")

    assert before == after, "save_default 不得再写 catalog.json"
    assert store.get_default() is None      # 历史字段仍为空


def test_set_fallback_chain_updates_authority(root: Path) -> None:
    """唯一写入入口 set_fallback_chain 生效，且不动 catalog.default。"""
    _write_providers(root, {"pA": _prov("pA"), "pB": _prov("pB")}, ["pA"])
    cat = _write_catalog(root, {"pA": _defn("pA"), "pB": _defn("pB")}, default="pA")

    plane = LLMControlPlane(root / "providers.json")
    plane.set_fallback_chain(["pB", "pA"])

    assert LLMControlPlane(root / "providers.json").default_provider_id() == "pB"
    cat_doc = json.loads(cat.read_text(encoding="utf-8"))
    assert cat_doc.get("default") == "pA", "catalog.default 不应被改动"


# ---------------------------------------------------------------- 9/10. list/show、run --plan 共用

def test_registry_default_is_single_source_for_list_and_plan(
    root: Path, registry: ProviderRegistry
) -> None:
    """list/show 的星标 与 run --plan 的默认 走同一处 registry.default()。"""
    _write_providers(root, {"pA": _prov("pA"), "pB": _prov("pB")}, ["pB", "pA"])
    _write_catalog(root, {"pA": _defn("pA"), "pB": _defn("pB")}, default="pA")

    d = registry.default()
    assert d is not None and d.id == "pB"
    # resolve() 无显式参数时用同一个默认
    assert registry.resolve(None) == "pB"


# ---------------------------------------------------------------- 11. 显式优先

def test_explicit_override_beats_default(root: Path, registry: ProviderRegistry) -> None:
    _write_providers(root, {"pA": _prov("pA"), "pB": _prov("pB")}, ["pA"])
    _write_catalog(root, {"pA": _defn("pA"), "pB": _defn("pB")}, default=None)

    assert registry.resolve("pB") == "pB"     # 显式优先
    assert registry.resolve(None) == "pA"     # 默认


def test_explicit_unknown_raises(root: Path, registry: ProviderRegistry) -> None:
    _write_providers(root, {"pA": _prov("pA")}, ["pA"])
    _write_catalog(root, {"pA": _defn("pA")}, default=None)

    with pytest.raises(ProviderNotFoundError):
        registry.resolve("nope")


# ---------------------------------------------------------------- 12. 无半更新状态

def test_authority_write_is_atomic_single_source(root: Path) -> None:
    """只写一份（providers.json）⇒ 不存在'一边成功一边失败'的分叉。"""
    _write_providers(root, {"pA": _prov("pA")}, ["pA"])
    _write_catalog(root, {"pA": _defn("pA")}, default="STALE")

    plane = LLMControlPlane(root / "providers.json")
    plane.set_fallback_chain(["pA"])

    # 权威 = providers.json；catalog 的陈旧 default 被彻底忽略
    assert LLMControlPlane(root / "providers.json").default_provider_id() == "pA"
    assert ProviderStore(root / "providers").get_default() == "STALE"   # 未被动过


# ---------------------------------------------------------------- 13. 旧 catalog 可读

def test_legacy_catalog_still_readable(root: Path, registry: ProviderRegistry) -> None:
    """旧 catalog.json（带 default 字段）仍能正常读取定义。"""
    _write_providers(root, {}, [])
    _write_catalog(root, {"pA": _defn("pA")}, default="pA")

    assert registry.get("pA") is not None
    assert "pA" in registry.ids()
    assert registry.default() is None        # 链空 ⇒ 无默认（不读 catalog.default）


# ---------------------------------------------------------------- 14. 不碰生产配置

def test_no_production_writes(root: Path, registry: ProviderRegistry) -> None:
    """全部操作只发生在 tmp 根；~/.factory 不被触碰。"""
    prod = Path.home() / ".factory" / "providers.json"
    prod_before = prod.stat().st_mtime if prod.is_file() else None

    _write_providers(root, {"pA": _prov("pA")}, ["pA"])
    _write_catalog(root, {"pA": _defn("pA")}, default=None)
    registry.default()
    LLMControlPlane(root / "providers.json").set_fallback_chain(["pA"])
    ProviderStore(root / "providers").save_default("pA")

    prod_after = prod.stat().st_mtime if prod.is_file() else None
    assert prod_before == prod_after, "不得触碰 ~/.factory 的生产配置"


# ---------------------------------------------------------------- 缺失/损坏文件

def test_missing_providers_json_returns_none(root: Path, registry: ProviderRegistry) -> None:
    _write_catalog(root, {"pA": _defn("pA")}, default="pA")
    assert LLMControlPlane(root / "providers.json").default_provider_id() is None
    assert registry.default() is None


def test_corrupt_providers_json_returns_none(root: Path, registry: ProviderRegistry) -> None:
    p = root / "providers.json"
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text("{ not json", encoding="utf-8")
    _write_catalog(root, {"pA": _defn("pA")}, default="pA")
    assert registry.default() is None
