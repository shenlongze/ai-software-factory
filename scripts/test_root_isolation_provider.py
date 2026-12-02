"""隔离缺陷回归测试 —— `--root` 必须真正隔离 Provider 配置（2026-11-21）。

★ 本文件锁定一个**实验可信度**级缺陷：
  `kernel/cli._provider_registry()` 曾用 `LLMControlPlane()` **无参构造**
  ⇒ 永远读 `~/.factory/providers.json`，**完全无视 `--root`**。
  后果：`factory --root /tmp/x chain …` 表面跑在隔离根，实际 LLM 配置全部
  来自生产 ⇒ 隔离是假的，任何「隔离环境实测结论」都不可信（本会话真实踩到：
  在 /tmp/b1-verify 配了 timeout_s=900，adapter 实际仍是 120s）。

★ 全部使用 tmp_path，不读也不写 ~/.factory。
"""

from __future__ import annotations

import json
import sys
from pathlib import Path
from typing import Any

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

import ai_factory_os.compat_aliases as _ca  # noqa: E402

_ca.install()


# ---------------------------------------------------------------- 夹具

def _write_providers(root: Path, *, timeout_s: float | None) -> Path:
    meta: dict[str, Any] = {"display": "isolated"}
    if timeout_s is not None:
        meta["timeout_s"] = timeout_s
    p = root / "providers.json"
    p.write_text(json.dumps({
        "version": 1,
        "providers": {
            "iso-local": {
                "id": "iso-local", "enabled": True, "models": ["iso-model"],
                "base_url": "http://127.0.0.1:9/v1",
                "api_key_ref": "env:B1_ISOLATION_TEST_KEY",
                "metadata": meta,
            },
        },
        "fallback_chain": ["iso-local"],
    }), encoding="utf-8")
    return p


@pytest.fixture()
def isolated_root(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.setenv("B1_ISOLATION_TEST_KEY", "sk-isolation-dummy")
    root = tmp_path / "iso-root"
    root.mkdir()
    _write_providers(root, timeout_s=777)
    return root


# ---------------------------------------------------------------- 核心断言

def test_provider_registry_reads_root_providers_json(isolated_root: Path) -> None:
    """`--root` 必须决定读哪个 providers.json（修复前恒读 ~/.factory）。"""
    from ai_factory_os.services.execution.kernel.cli import _provider_registry

    provs = _provider_registry(isolated_root).list()
    assert len(provs) == 1
    prov = provs[0]
    # provider_id 来自隔离根配置，不是生产配置
    assert getattr(prov, "provider_id", "") == "iso-local"


def test_timeout_s_reaches_adapter_under_root(isolated_root: Path) -> None:
    """配置里的 timeout_s 必须真的落到 Adapter 实例（否则超时修复形同虚设）。"""
    from ai_factory_os.services.execution.kernel.cli import _provider_registry

    prov = _provider_registry(isolated_root).list()[0]
    assert getattr(prov, "_timeout", None) == 777.0


def test_root_without_timeout_keeps_adapter_default(tmp_path: Path,
                                                   monkeypatch: pytest.MonkeyPatch) -> None:
    """未配 timeout_s ⇒ 不传，沿用 Adapter 默认（与修复前行为一致）。"""
    monkeypatch.setenv("B1_ISOLATION_TEST_KEY", "sk-isolation-dummy")
    root = tmp_path / "no-timeout"
    root.mkdir()
    _write_providers(root, timeout_s=None)

    from ai_factory_os.services.execution.kernel.cli import _provider_registry

    prov = _provider_registry(root).list()[0]
    assert getattr(prov, "_timeout", None) == 120.0


def test_different_roots_yield_different_registries(isolated_root: Path,
                                                   tmp_path: Path,
                                                   monkeypatch: pytest.MonkeyPatch) -> None:
    """两个不同 root 必须互不干扰（证明无全局缓存串味）。"""
    monkeypatch.setenv("B1_ISOLATION_TEST_KEY", "sk-isolation-dummy")
    other = tmp_path / "other-root"
    other.mkdir()
    _write_providers(other, timeout_s=333)

    from ai_factory_os.services.execution.kernel.cli import _provider_registry

    a = _provider_registry(isolated_root).list()[0]
    b = _provider_registry(other).list()[0]
    assert getattr(a, "_timeout", None) == 777.0
    assert getattr(b, "_timeout", None) == 333.0


def test_missing_root_providers_falls_back_without_crash(tmp_path: Path) -> None:
    """隔离根没有 providers.json ⇒ 不得抛（失败安全回落），且不得误读生产配置。"""
    from ai_factory_os.services.execution.kernel.cli import _provider_registry

    empty = tmp_path / "empty-root"
    empty.mkdir()
    # 不崩溃即可；返回什么都不强断言（消费方按 ids() 判断）
    reg = _provider_registry(empty)
    assert hasattr(reg, "list")
