"""N-16 / N-18 —— Model Registry 与 Provider models 一致性回归测试。

## 问题本质（本轮查清）

    providers.json.models      = "这家 Provider 声明能用哪些模型"（运行时配置权威）
    models.json                = "这个模型的元数据是什么"（Model 元数据权威）
    两者**都没有对方的外键**，靠 model_id 字符串对应。

    ⇒ 「Provider 声明了」≠「Model 已注册」。这是设计如此，不是 bug。
       但它带来一个真实后果：没注册的模型，`model capabilities/show` 一律报"不存在"，
       哪怕 Verification 里躺着它的真实记录（Verification 只认 detail.model_id，不查 models.json）。

    ⇒ N-16（capabilities 查不到）与 N-18（两份清单不对称）**是同一根因**：
       Model 注册这一侧缺失，而不是 Provider 配置错了。

## 本轮修掉的两个真实缺陷

    ① `model register` 是**整条覆盖**：重复注册不带元数据 ⇒ capabilities/context_window 被清空 ✗
       （用户只想"确保它注册了"，结果把元数据抹了 —— 静默数据丢失）
       ⇒ 改为保守合并：存在则只覆盖显式给出的字段
    ② CLI 未给 `--capabilities` 时传**空列表**而不是 None ⇒ 上面那个覆盖必然触发
       ⇒ 未给时传 None（= 不动）

## 守的规矩

    · 不得为同一 model_id 静默改挂 Provider（会破坏历史验证的归属语义）
    · 重复注册不得产生重复实体（唯一键 model_id）
    · 注册后历史 Verification 必须立刻可查（不迁移、不改写）
    · Provider / Model 不一致必须**如实报告**，不自动"修好"
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from ai_factory_os.infrastructure.llm.providers import management as M  # noqa: E402
from ai_factory_os.services.validation.verification_store import (  # noqa: E402
    materialize_verification,
)


def _mkroot(tmp_path: Path, *, models: dict | None = None,
            provider_models: list[str] | None = None) -> Path:
    r = tmp_path / "root"
    (r / "verifications").mkdir(parents=True, exist_ok=True)
    (r / ".env").write_text("K=sk-test\n", encoding="utf-8")
    (r / "providers.json").write_text(json.dumps({
        "version": 1,
        "providers": {
            "prov": {"id": "prov", "enabled": True,
                     "models": provider_models if provider_models is not None
                     else ["declared-only", "registered-model"],
                     "base_url": "https://x/v1/chat/completions",
                     "api_key_ref": "env:K", "metadata": {}},
            "other": {"id": "other", "enabled": True, "models": ["shared"],
                      "base_url": "https://y/v1/chat/completions",
                      "api_key_ref": "env:K", "metadata": {}},
        },
        "fallback_chain": ["prov", "other"],
    }, ensure_ascii=False), encoding="utf-8")
    (r / "models.json").write_text(json.dumps({
        "version": 1,
        "models": models if models is not None else {
            "registered-model": {"model_id": "registered-model", "provider_id": "prov",
                                 "capabilities": ["chat"], "context_window": 8192,
                                 "enabled": True, "metadata": {}},
        },
    }, ensure_ascii=False), encoding="utf-8")
    return r


def _seed_verification(root: Path, model_id: str, provider_id: str = "prov",
                       capability: str = "chat", status: str = "PASS") -> str:
    """造一条历史验证记录（模拟生产里已存在的真实记录）。

    ★ 必须用**当前真实指纹**，否则 `_is_stale` 会判它过期 ⇒ verified 层回到 UNKNOWN，
      测试就测不到"注册后历史验证可查"这件事了。
    """
    from ai_factory_os.infrastructure.llm.providers.capability_verification import (
        SUITE_VERSION,
        config_fingerprint,
    )
    fp = config_fingerprint(root, provider_id, model_id)
    v = materialize_verification(
        root, task_run_id="", exs_id="", status=status,
        verification_type="model_capability", method=f"real_probe:{capability}",
        result="seeded", attempt=0,
        detail={"domain": "model_capability", "provider_id": provider_id,
                "model_id": model_id, "capability": capability,
                "suite_version": SUITE_VERSION, "config_fingerprint": fp, "seq": 1},
        actor="test", note="", artifact_ids=[])
    return v["verification_id"]


# ============================================================ 核心场景


def test_declared_but_unregistered_is_missing(tmp_path: Path) -> None:
    """★ Provider 声明了 ≠ Model 已注册：capabilities 必须报 missing（如实）。"""
    r = _mkroot(tmp_path)
    with pytest.raises(M.ManagementError, match="不存在"):
        M.model_capability_report(r, "declared-only")


def test_registered_and_associated(tmp_path: Path) -> None:
    r = _mkroot(tmp_path)
    rep = M.model_capability_report(r, "registered-model")
    assert rep["provider_id"] == "prov"
    assert rep["layers"]["declared"]["value"] is True


def test_register_makes_declared_model_visible(tmp_path: Path) -> None:
    """★ N-16 的修复路径：注册后立刻可查。"""
    r = _mkroot(tmp_path)
    M.model_register(r, "declared-only", provider_id="prov",
                     capabilities=["chat"], context_window=1000)
    rep = M.model_capability_report(r, "declared-only")
    assert rep["provider_id"] == "prov"


def test_historical_verification_visible_after_register(tmp_path: Path) -> None:
    """★ 注册后历史 Verification 必须立刻可查（不迁移、不改写记录）。"""
    r = _mkroot(tmp_path)
    vid = _seed_verification(r, "declared-only")

    with pytest.raises(M.ManagementError):
        M.model_capability_report(r, "declared-only")

    M.model_register(r, "declared-only", provider_id="prov", capabilities=["chat"])
    rep = M.model_capability_report(r, "declared-only")
    assert rep["layers"]["verified"]["value"]["chat"] == "PASS"

    # 原记录分毫未动
    from ai_factory_os.services.validation.verification_store import get_verification
    assert get_verification(r, vid) is not None


def test_duplicate_register_no_duplicate_entity(tmp_path: Path) -> None:
    """★ 重复注册不得产生重复实体（唯一键 model_id）。"""
    r = _mkroot(tmp_path)
    M.model_register(r, "brand-new", provider_id="prov", capabilities=["chat"])
    M.model_register(r, "brand-new", provider_id="prov", capabilities=["chat"])
    ids = [m["model_id"] for m in M.model_list(r)["models"]]
    assert ids.count("brand-new") == 1
    raw = json.loads((r / "models.json").read_text(encoding="utf-8"))["models"]
    assert list(raw).count("brand-new") == 1


def test_register_preserves_existing_metadata(tmp_path: Path) -> None:
    """★ 回归: 重复注册（不带元数据）不得清空已有 capabilities/context_window。"""
    r = _mkroot(tmp_path)
    M.model_register(r, "keep-me", provider_id="prov",
                     capabilities=["chat", "code"], context_window=4096,
                     cost_input=0.1, cost_output=0.2)
    before = M.model_show(r, "keep-me")["model"]

    M.model_register(r, "keep-me", provider_id="prov")     # 什么都没给

    after = M.model_show(r, "keep-me")["model"]
    assert after["capabilities"] == before["capabilities"], "能力被清空了"
    assert after["context_window"] == before["context_window"], "上下文被清空了"
    assert after["cost"]["input_per_1k"] == before["cost"]["input_per_1k"]


def test_register_explicit_field_does_override(tmp_path: Path) -> None:
    """显式给的字段必须生效（合并 ≠ 忽略）。"""
    r = _mkroot(tmp_path)
    M.model_register(r, "keep-me", provider_id="prov",
                     capabilities=["chat"], context_window=4096)
    M.model_register(r, "keep-me", provider_id="prov", capabilities=["code"])
    m = M.model_show(r, "keep-me")["model"]
    assert m["capabilities"] == ["code"], "显式给的能力应覆盖"
    assert m["context_window"] == 4096, "没给的字段应保留"


def test_register_refuses_provider_reassignment(tmp_path: Path) -> None:
    """★ 不得为同一 model_id 静默改挂 Provider（破坏历史验证归属语义）。"""
    r = _mkroot(tmp_path)
    M.model_register(r, "shared", provider_id="prov", capabilities=["chat"])
    with pytest.raises(M.ManagementError, match="不能直接改挂"):
        M.model_register(r, "shared", provider_id="other")
    # 原归属未变
    assert M.model_show(r, "shared")["model"]["provider_id"] == "prov"


def test_same_model_id_two_providers_is_one_record(tmp_path: Path) -> None:
    """★ Model 唯一键是 model_id：两 Provider 声明同名模型仍是一条记录。

    展示时必须带 provider_id（否则会误以为是同一个），这点由 model list 保证。
    """
    r = _mkroot(tmp_path)
    M.model_register(r, "shared", provider_id="prov", capabilities=["chat"])
    rows = [m for m in M.model_list(r)["models"] if m["model_id"] == "shared"]
    assert len(rows) == 1
    assert rows[0]["provider_id"] == "prov"


def test_registered_but_provider_disabled(tmp_path: Path) -> None:
    """★ Model 已注册、Provider 被禁用/未声明该模型 ⇒ 能查到，但如实反映。"""
    r = _mkroot(tmp_path)
    _disable_provider(r, "other")
    M.model_register(r, "lonely", provider_id="other", capabilities=["chat"])
    m = M.model_show(r, "lonely")["model"]
    assert m["model_id"] == "lonely"
    rep = M.model_capability_report(r, "lonely")
    assert rep["provider_id"] == "other"
    # other 的 models 只有 ["shared"] ⇒ lonely 未被声明：如实报 False，不糊弄成 True
    assert rep["layers"]["declared"]["value"] is False
    # 但它确实注册了，元数据在
    assert rep["layers"]["claimed"]["value"] == ["chat"]


def _disable_provider(root: Path, pid: str) -> None:
    cfg = json.loads((root / "providers.json").read_text(encoding="utf-8"))
    cfg["providers"][pid]["enabled"] = False
    (root / "providers.json").write_text(json.dumps(cfg, ensure_ascii=False), encoding="utf-8")


# ============================================================ 一致性报告


def test_consistency_reports_both_directions(tmp_path: Path) -> None:
    """★ 不一致必须如实报告，不自动修好。"""
    r = _mkroot(tmp_path, models={
        "registered-model": {"model_id": "registered-model", "provider_id": "prov",
                             "capabilities": ["chat"], "enabled": True, "metadata": {}},
        "orphan": {"model_id": "orphan", "provider_id": "prov",
                   "capabilities": ["chat"], "enabled": True, "metadata": {}},
    }, provider_models=["declared-only", "registered-model"])
    c = M.model_consistency(r)
    gaps = {(g["provider_id"], g["model_id"]) for g in c["gaps"]}
    assert ("prov", "declared-only") in gaps, "Provider 声明但未注册"
    # orphan 在 models.json 也缺能力元数据；更重要的是它没被 providers.json 声明
    assert any(o["model_id"] == "orphan" for o in c.get("orphans") or []), \
        "models.json 注册但 Provider 未声明的模型必须报出"
    assert c["consistent"] is False


def test_consistency_clean_when_aligned(tmp_path: Path) -> None:
    r = _mkroot(tmp_path, models={
        "m1": {"model_id": "m1", "provider_id": "prov", "capabilities": ["chat"],
               "context_window": 8192, "cost": {"input_per_1k": 0.001},
               "enabled": True, "metadata": {}},
        "shared": {"model_id": "shared", "provider_id": "other", "capabilities": ["chat"],
                   "enabled": True, "metadata": {}},
    }, provider_models=["m1"])
    c = M.model_consistency(r)
    assert c["gap_count"] == 0
    assert c["orphan_count"] == 0, "shared 已被 other 声明，不该算 orphan"
    assert c["consistent"] is True


# ============================================================ 保护


def test_remove_protected_when_referenced(tmp_path: Path) -> None:
    """★ 被 providers.json 引用的 Model 不许静默删除。"""
    r = _mkroot(tmp_path)
    with pytest.raises(M.ManagementError, match="providers.json"):
        M.model_remove(r, "registered-model")
    ok = M.model_remove(r, "registered-model", force=True)
    assert ok["ok"]


def test_remove_unreferenced_ok(tmp_path: Path) -> None:
    r = _mkroot(tmp_path)
    M.model_register(r, "free", provider_id="prov", capabilities=["chat"])
    assert M.model_remove(r, "free")["ok"]


def test_unknown_remove_is_missing(tmp_path: Path) -> None:
    r = _mkroot(tmp_path)
    with pytest.raises(M.ManagementError, match="不存在"):
        M.model_remove(r, "ghost")


def test_register_rejects_unknown_provider(tmp_path: Path) -> None:
    r = _mkroot(tmp_path)
    with pytest.raises(M.ManagementError):
        M.model_register(r, "x", provider_id="ghost")


def test_register_requires_ids(tmp_path: Path) -> None:
    r = _mkroot(tmp_path)
    with pytest.raises(M.ManagementError, match="model_id 必填"):
        M.model_register(r, "", provider_id="prov")
    with pytest.raises(M.ManagementError, match="provider_id 必填"):
        M.model_register(r, "x", provider_id="")


# ============================================================ SSOT 边界


def test_providers_json_is_provider_authority(tmp_path: Path) -> None:
    """Provider 提供哪些模型 = providers.json（不由 models.json 决定）。"""
    r = _mkroot(tmp_path, provider_models=["a", "b"])
    M.model_register(r, "c", provider_id="prov")
    declared = M.provider_show(r, "prov")["provider"]["models"]
    assert declared == ["a", "b"], "注册 Model 不得往 providers.json 里写"
    assert "c" not in declared


def test_models_json_is_metadata_authority(tmp_path: Path) -> None:
    """Model 元数据 = models.json（providers.json 里没有 capabilities 之类）。"""
    r = _mkroot(tmp_path)
    M.model_register(r, "md", provider_id="prov", capabilities=["chat"], context_window=77)
    raw = json.loads((r / "models.json").read_text(encoding="utf-8"))["models"]
    assert raw["md"]["capabilities"] == ["chat"]
    prov = json.loads((r / "providers.json").read_text(encoding="utf-8"))
    assert "capabilities" not in prov["providers"]["prov"]


def test_no_second_registry_created(tmp_path: Path) -> None:
    """不得产生第二份模型清单文件。"""
    r = _mkroot(tmp_path)
    M.model_register(r, "x", provider_id="prov", capabilities=["chat"])
    names = sorted(p.name for p in r.rglob("*.json"))
    assert "models.json" in names
    assert not any(n in ("model_registry.json", "registry.json", "models.index.json")
                   for n in names)
