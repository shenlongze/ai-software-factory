"""LLM Provider / Model 管理 v1 —— 契约测试（2026-11-21 第八轮）。

## 本轮的 SSOT 裁决（测试守着，防止以后有人偷偷加第二个权威）

    Provider 运行时配置唯一权威 = providers.json
      默认 Provider 唯一权威     = providers.json.fallback_chain[0]（P-054）
      catalog.json.default      **不是**运行时权威 ⇒ 本模块永不写它
    Model 元数据唯一权威        = models.json（ModelCatalog）
    Secret 唯一权威             = .env（只存 env:NAME 引用）

## Model 的真实身份（不要假定它是 Provider 的子字段）

    `ModelInfo` 是独立实体，唯一键 = model_id，通过 provider_id 归属 Provider。
    ⇒ 同名模型在不同 Provider 下是**两条独立记录**，展示时**必须同时给出 provider_id**。

## 守的规矩

    ① 注册/更新/启停/删除都要校验；无效配置明确拒绝
    ② Secret 只接受 env:NAME；明文一律拒绝且不回显
    ③ 禁用默认 Provider 要拒绝（否则默认指向不可用）
    ④ 被引用的 Provider/模型不许静默删除（需 --force）
    ⑤ fallback 只允许真实存在且 enabled 的 Provider
    ⑥ 能力报告四层分离，元数据不得当真实能力；未采集 ⇒ UNKNOWN
    ⑦ CLI 与 API 共用同一服务（API 不许自己实现）
    ⑧ 不得写 catalog.json.default
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from ai_factory_os.infrastructure.llm.providers import management as M  # noqa: E402


@pytest.fixture()
def root(tmp_path: Path) -> Path:
    """隔离数据根：两个 provider（deepseek 默认 + ollama 备用）+ 一点模型元数据。"""
    r = tmp_path / "root"
    r.mkdir(parents=True)
    (r / ".env").write_text("DEEPSEEK_KEY=sk-test-123456\n", encoding="utf-8")
    (r / "providers.json").write_text(json.dumps({
        "version": 1,
        "providers": {
            "deepseek": {"id": "deepseek", "enabled": True,
                         "models": ["ds-main", "ds-mini"],
                         "base_url": "https://api.deepseek.com/v1/chat/completions",
                         "api_key_ref": "env:DEEPSEEK_KEY",
                         "metadata": {"display": "deepseek"}},
            "ollama": {"id": "ollama", "enabled": True, "models": ["qwen3.5:9b"],
                       "base_url": "http://127.0.0.1:11434/v1/chat/completions",
                       "api_key_ref": "", "metadata": {"display": "ollama"}},
        },
        "fallback_chain": ["deepseek", "ollama"],
    }, ensure_ascii=False), encoding="utf-8")
    (r / "models.json").write_text(json.dumps({
        "version": 1,
        "models": {
            "ds-main": {"model_id": "ds-main", "provider_id": "deepseek",
                        "capabilities": ["chat", "code"], "context_window": 65536,
                        "cost": {"input_per_1k": 0.001, "output_per_1k": 0.002},
                        "enabled": True, "metadata": {}},
        },
    }, ensure_ascii=False), encoding="utf-8")
    return r


# ============================================================ Provider 读


def test_provider_list_shows_default_and_chain(root: Path) -> None:
    r = M.provider_list(root)
    assert r["count"] == 2
    assert r["default_provider"] == "deepseek"
    assert r["fallback_chain"] == ["deepseek", "ollama"]
    ds = next(p for p in r["providers"] if p["id"] == "deepseek")
    assert ds["is_default"] is True and ds["fallback_index"] == 0


def test_provider_show_never_leaks_secret(root: Path) -> None:
    """★ Secret 不泄露：只能看到 env:NAME 与掩码，看不到明文。"""
    r = M.provider_show(root, "deepseek")
    p = r["provider"]
    assert p["secret_ref"] == "env:DEEPSEEK_KEY"
    assert p["secret_configured"] is True
    blob = json.dumps(r, ensure_ascii=False)
    assert "sk-test-123456" not in blob, "明文密钥泄露了！"
    assert p["secret_preview"].startswith("***")


def test_provider_show_unknown(root: Path) -> None:
    with pytest.raises(M.ManagementError, match="不存在"):
        M.provider_show(root, "nope")


# ============================================================ Provider 写


def test_provider_add_validates_required_fields(root: Path) -> None:
    with pytest.raises(M.ManagementError, match="id 必填"):
        M.provider_add(root, "", base_url="https://x/v1", models=["m"])
    with pytest.raises(M.ManagementError, match="至少给一个模型"):
        M.provider_add(root, "p2", base_url="https://x/v1", models=[])
    with pytest.raises(M.ManagementError, match="base_url 必填"):
        M.provider_add(root, "p2", base_url="", models=["m"])


def test_provider_add_rejects_plaintext_secret(root: Path) -> None:
    """★ 明文密钥必须拒绝，且错误信息里不得回显内容。"""
    with pytest.raises(M.ManagementError) as ei:
        M.provider_add(root, "p2", base_url="https://x/v1", models=["m"],
                       env_ref="sk-abcdefghijklmnop1234")
    assert "abcdefghijklmnop" not in str(ei.value), "错误信息泄露了密钥"


def test_provider_add_rejects_duplicate(root: Path) -> None:
    with pytest.raises(M.ManagementError, match="已存在"):
        M.provider_add(root, "deepseek", base_url="https://x/v1", models=["m"])


def test_provider_add_success(root: Path) -> None:
    r = M.provider_add(root, "openai", base_url="https://api.openai.com/v1/chat/completions",
                       models=["gpt-x"], env_ref="env:OPENAI_KEY")
    assert r["ok"] and r["provider"] == "openai"
    lst = M.provider_list(root)
    assert "openai" in [p["id"] for p in lst["providers"]]
    # 新加的默认不开默认（未给 make_default）
    assert lst["default_provider"] == "deepseek"


def test_provider_add_can_be_default(root: Path) -> None:
    M.provider_add(root, "openai", base_url="https://x/v1", models=["m"],
                   env_ref="env:K", make_default=True)
    r = M.provider_list(root)
    assert r["default_provider"] == "openai"
    assert r["fallback_chain"][0] == "openai"
    assert "deepseek" in r["fallback_chain"], "旧默认应降级保留在链里"


def test_provider_update_fields(root: Path) -> None:
    r = M.provider_update(root, "deepseek", models=["ds-main"])
    assert r["ok"] and r["changed"] == ["models"]
    assert M.provider_show(root, "deepseek")["provider"]["models"] == ["ds-main"]


def test_provider_update_rejects_bad_fields(root: Path) -> None:
    with pytest.raises(M.ManagementError, match="不支持的字段"):
        M.provider_update(root, "deepseek", nope=1)
    with pytest.raises(M.ManagementError, match="不能为空"):
        M.provider_update(root, "deepseek", models=[])
    with pytest.raises(M.ManagementError, match="http"):
        M.provider_update(root, "deepseek", base_url="ftp://x")


def test_provider_update_secret_ref_check(root: Path) -> None:
    r = M.provider_update(root, "deepseek", api_key_ref="env:NEW_KEY")
    assert r["ok"]
    assert M.provider_show(root, "deepseek")["provider"]["secret_ref"] == "env:NEW_KEY"
    with pytest.raises(M.ManagementError):
        M.provider_update(root, "deepseek", api_key_ref="env:bad name")


def test_provider_enable_disable(root: Path) -> None:
    M.provider_disable(root, "ollama")
    assert M.provider_list(root)["providers"][1]["enabled"] is False
    M.provider_enable(root, "ollama")
    assert M.provider_list(root)["providers"][1]["enabled"] is True


def test_disable_default_provider_is_refused(root: Path) -> None:
    """★ 禁用默认 Provider 会让"默认"指向不可用 ⇒ 必须拒绝并给修法。"""
    with pytest.raises(M.ManagementError, match="不能禁用当前默认 Provider"):
        M.provider_disable(root, "deepseek")
    # 非默认的可以禁用
    r = M.provider_disable(root, "ollama")
    assert r["enabled"] is False


# ============================================================ 引用保护


def test_remove_used_provider_is_refused(root: Path) -> None:
    """★ 被引用的 Provider 不许静默删除。"""
    with pytest.raises(M.ManagementError) as ei:
        M.provider_remove(root, "deepseek")
    msg = str(ei.value)
    assert "默认 Provider" in msg
    assert "fallback_chain" in msg
    assert "ds-main" in msg          # 模型引用也要列出来


def test_remove_provider_force_releases_refs(root: Path) -> None:
    r = M.provider_remove(root, "deepseek", force=True)
    assert r["ok"] and r["forced"] is True
    assert M.provider_list(root)["providers"][0]["id"] == "ollama"
    assert "deepseek" not in M.provider_list(root)["fallback_chain"]
    # 归属它的模型也应随之移除（不留下悬空引用）
    assert "ds-main" not in [m["model_id"] for m in M.model_list(root)["models"]]


def test_remove_unused_provider_ok(root: Path) -> None:
    """没被引用的可以直接删（这里先把 ollama 从链里摘掉）。"""
    M.provider_fallback(root, set_chain=["deepseek"])
    M.model_register(root, "qwen3.5:9b", provider_id="ollama", capabilities=["chat"])
    with pytest.raises(M.ManagementError):
        M.provider_remove(root, "ollama")     # 有模型引用
    r = M.provider_remove(root, "ollama", force=True)
    assert r["ok"]


# ============================================================ fallback


def test_fallback_get_and_set(root: Path) -> None:
    r = M.provider_fallback(root)
    assert r["fallback_chain"] == ["deepseek", "ollama"]
    r2 = M.provider_fallback(root, set_chain=["ollama", "deepseek"])
    assert r2["ok"] and r2["default_provider"] == "ollama"
    assert M.provider_list(root)["default_provider"] == "ollama"


def test_fallback_rejects_unknown_or_disabled(root: Path) -> None:
    """★ 只允许真实存在且 enabled 的 Provider。"""
    with pytest.raises(M.ManagementError, match="不存在"):
        M.provider_fallback(root, set_chain=["ghost"])
    M.provider_disable(root, "ollama")
    with pytest.raises(M.ManagementError, match="已禁用"):
        M.provider_fallback(root, set_chain=["deepseek", "ollama"])


def test_fallback_rejects_empty(root: Path) -> None:
    with pytest.raises(M.ManagementError, match="不能为空"):
        M.provider_fallback(root, set_chain=[])


def test_default_only_via_fallback_chain(root: Path) -> None:
    """★ P-054：默认 Provider 只能靠 fallback_chain[0] 变，不碰 catalog.json.default。"""
    M.provider_fallback(root, set_chain=["ollama"])
    assert M.provider_list(root)["default_provider"] == "ollama"
    assert not (root / "providers" / "catalog.json").exists(), \
        "管理操作不该创建/写入 catalog.json"


# ============================================================ Model


def test_model_list_always_carries_provider_id(root: Path) -> None:
    r = M.model_list(root)
    assert r["count"] >= 1
    assert all("provider_id" in m for m in r["models"])


def test_model_show(root: Path) -> None:
    r = M.model_show(root, "ds-main")
    assert r["model"]["provider_id"] == "deepseek"
    assert r["model"]["context_window"] == 65536


def test_model_show_unknown(root: Path) -> None:
    with pytest.raises(M.ManagementError, match="不存在"):
        M.model_show(root, "ghost")


def test_same_model_id_different_providers(root: Path) -> None:
    """★ 同名模型在不同 Provider 下：唯一键是 model_id ⇒ 只有一条记录。

    ★ 2026-11-21（N-16/N-18）语义变更：注册**不再**允许静默改挂 Provider。
      原来后者覆盖前者，会悄悄把模型归属改掉，破坏历史验证的归属语义 ✗
      现在第二次注册（不同 provider）响亮拒绝，需要显式 remove 后重注册。
    """
    M.model_register(root, "shared-name", provider_id="deepseek", capabilities=["chat"])
    with pytest.raises(M.ManagementError, match="不能直接改挂"):
        M.model_register(root, "shared-name", provider_id="ollama", capabilities=["reasoning"])
    all_models = M.model_list(root)["models"]
    same = [m for m in all_models if m["model_id"] == "shared-name"]
    assert len(same) == 1
    assert same[0]["provider_id"] == "deepseek", "归属不应被静默改掉"
    # 展示层必须带 provider_id，不能让人误以为是同一个跨 provider 的模型
    assert "provider_id" in same[0]


def test_model_register_requires_existing_provider(root: Path) -> None:
    with pytest.raises(M.ManagementError):
        M.model_register(root, "m1", provider_id="ghost")
    with pytest.raises(M.ManagementError, match="provider_id 必填"):
        M.model_register(root, "m1", provider_id="")


def test_model_update(root: Path) -> None:
    r = M.model_update(root, "ds-main", capabilities=["chat"], context_window=32000)
    assert r["ok"]
    m = M.model_show(root, "ds-main")["model"]
    assert m["capabilities"] == ["chat"] and m["context_window"] == 32000


def test_model_update_rejects_provider_change(root: Path) -> None:
    with pytest.raises(M.ManagementError, match="provider_id 不可改"):
        M.model_update(root, "ds-main", provider_id="ollama")


def test_model_update_rejects_bad_field(root: Path) -> None:
    with pytest.raises(M.ManagementError, match="不支持的字段"):
        M.model_update(root, "ds-main", weird=1)


def test_model_enable_disable(root: Path) -> None:
    M.model_set_enabled(root, "ds-main", False)
    assert M.model_show(root, "ds-main")["model"]["enabled"] is False
    # 默认 list 不含禁用
    assert "ds-main" not in [m["model_id"] for m in M.model_list(root, include_disabled=False)["models"]]
    M.model_set_enabled(root, "ds-main", True)
    assert M.model_show(root, "ds-main")["model"]["enabled"] is True


def test_model_remove_protected_by_provider_config(root: Path) -> None:
    """★ 模型被 providers.json 引用 ⇒ 不许静默删除。"""
    with pytest.raises(M.ManagementError) as ei:
        M.model_remove(root, "ds-main")
    assert "providers.json" in str(ei.value)
    r = M.model_remove(root, "ds-main", force=True)
    assert r["ok"] and r["forced"] is True
    # 同时从 providers.json.models 摘掉，不留悬空
    assert "ds-main" not in M.provider_show(root, "deepseek")["provider"]["models"]


# ============================================================ 能力四层


def test_capabilities_separates_layers(root: Path) -> None:
    """★ 元数据声明的能力不得当作真实能力：discovered/verified 必须是 UNKNOWN。"""
    r = M.model_capability_report(root, "ds-main")
    assert r["claimed"] == ["chat", "code"]
    assert r["layers"]["claimed"]["value"] == ["chat", "code"]
    assert r["layers"]["declared"]["value"] is True        # providers.json 里确实有
    assert r["layers"]["discovered"]["value"] == "UNKNOWN"
    # ★ 2026-11-21: verified 现在是**按能力**的真实结论字典（来自真实调用记录）；
    #   没有验证记录的能力一律 UNKNOWN —— 依然不许把"未验证"说成 PASS。
    verified = r["layers"]["verified"]["value"]
    assert isinstance(verified, dict)
    assert verified["chat"] == "UNKNOWN", "没验证过就不能报 PASS"
    assert verified["tool_calling"] == "UNKNOWN"


def test_capabilities_declared_false_when_not_in_provider(root: Path) -> None:
    M.model_register(root, "only-meta", provider_id="deepseek", capabilities=["chat"])
    r = M.model_capability_report(root, "only-meta")
    assert r["layers"]["declared"]["value"] is False


# ============================================================ 一致性


def test_consistency_reports_gaps(root: Path) -> None:
    """★ 生产真实缺口：providers.json 有、models.json 没有 ⇒ 如实报告，不自动改写。"""
    c = M.model_consistency(root)
    gaps = {(g["provider_id"], g["model_id"]) for g in c["gaps"]}
    assert ("deepseek", "ds-mini") in gaps
    assert ("ollama", "qwen3.5:9b") in gaps
    assert c["gap_count"] == 2
    assert "没有能力/上下文/费用元数据" in c["note"]


def test_consistency_clean_when_aligned(root: Path) -> None:
    M.model_register(root, "ds-mini", provider_id="deepseek", capabilities=["chat"])
    M.model_register(root, "qwen3.5:9b", provider_id="ollama", capabilities=["chat"])
    c = M.model_consistency(root)
    assert c["gap_count"] == 0
    assert "一致" in c["note"]


# ============================================================ test 四类失败


def test_test_result_categories(root: Path) -> None:
    """★ test 必须区分配置 / 认证 / 网络 / 模型不可用。"""
    ok = M.provider_test_result(root, "deepseek")
    assert ok["ok"] and ok["category"] == "ready"

    bad_model = M.provider_test_result(root, "deepseek", model="not-in-list")
    assert not bad_model["ok"] and bad_model["category"] == "model"

    assert M.classify_error("401 Unauthorized") == "auth"
    assert M.classify_error("HTTP 403 forbidden") == "auth"
    assert M.classify_error("model not found") == "model"
    assert M.classify_error("connection timed out") == "network"
    assert M.classify_error("weird thing") == "unknown"


def test_test_result_rejects_disabled_provider(root: Path) -> None:
    M.provider_disable(root, "ollama")
    r = M.provider_test_result(root, "ollama")
    assert not r["ok"] and r["category"] == "config"


def test_test_result_rejects_missing_secret(root: Path) -> None:
    """配置引用了 Secret 但环境里解析不到 ⇒ config 类失败（不是伪装成功）。"""
    (root / ".env").write_text("", encoding="utf-8")
    r = M.provider_test_result(root, "deepseek")
    assert not r["ok"] and r["category"] == "config"
    assert "Secret 未就绪" in r["reason"]


# ============================================================ 共用与不退化


def test_cli_and_api_share_one_service() -> None:
    """★ CLI 与 API 都必须调 management 服务（API 不许自己实现逻辑）。"""
    base = Path(__file__).resolve().parents[1]
    cli = (base / "apps" / "cli" / "main.py").read_text(encoding="utf-8")
    api = (base / "apps" / "api" / "main.py").read_text(encoding="utf-8")
    assert "infrastructure.llm.providers import management" in cli
    assert "infrastructure.llm.providers import management" in api
    # API 不许自己摆弄 providers.json / models.json
    assert "providers.json" not in api.split("/api/llm")[-1], "API 在直接动 providers.json"
    assert "ModelCatalog(" not in api, "API 自己构造了 ModelCatalog（绕过服务层）"


def test_extra_body_metadata_preserved(root: Path) -> None:
    """★ extra_body 不得被管理操作弄丢（既有修复不能退化）。"""
    M.provider_update(root, "deepseek", metadata={"display": "deepseek",
                                                  "extra_body": {"reasoning_effort": "none"}})
    p = M.provider_show(root, "deepseek")["provider"]
    assert p["metadata"]["extra_body"] == {"reasoning_effort": "none"}


def test_secret_write_goes_to_env_not_config(root: Path) -> None:
    """给了 --key 时必须写 .env，配置里只留 env:NAME。"""
    M.provider_add(root, "newp", base_url="https://x/v1", models=["m"],
                   env_ref="env:NEWP_KEY", secret="sk-brand-new-secret")
    cfg = (root / "providers.json").read_text(encoding="utf-8")
    assert "sk-brand-new-secret" not in cfg, "明文密钥写进 providers.json！"
    env = (root / ".env").read_text(encoding="utf-8")
    assert "NEWP_KEY=sk-brand-new-secret" in env
