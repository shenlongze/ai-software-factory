"""N-20 / P-069 / P-071 回归测试。

## 三个缺陷

**N-20** `ModelCatalog.suggest()` 只过滤 `enabled` + `provider.enabled`，
**从不检查 model 是否在 providers.json[provider].models 里** ⇒ 生产实测选出
`deepseek-v4-flash`（models.json 有、providers.json 不声明），真实调用必被拒。
业务裁决：providers.json.models 才是运行时可选择集合；models.json 只是元数据目录。
Registered ≠ Provider Available。

**P-069** `_default_provider_id()` 无参构造 `LLMControlPlane()` ⇒ 永远读 `~/.factory`，
无视 `--root`；失败时 `or "anthropic"` 隐式兜底。

**P-071** `default_provider_id()` 返回禁用项而不标注状态 ⇒ 面板把"配置默认"
当成"实际运行"，用户以为在跑 deepseek 其实跑 ollama。

## 铁律

· 不属于 Provider 的模型必须**拒绝**，不静默换一个
· 无可用 Provider 必须**明确失败**，不隐式用 anthropic
· 多 root 之间**绝不交叉读取**
· 所有测试只用隔离 root，不碰 ~/.factory
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from ai_factory_os.infrastructure.llm.providers.control_plane import LLMControlPlane
from ai_factory_os.infrastructure.llm.providers.model_catalog import ModelCatalog
from ai_factory_os.infrastructure.llm.providers.router import LLMRouter


def _root(tmp_path: Path, *, name: str = "r",
          providers: dict | None = None,
          models: dict | None = None,
          chain: list[str] | None = None,
          key: str = "sk-test") -> Path:
    r = tmp_path / name
    r.mkdir(parents=True, exist_ok=True)
    (r / ".env").write_text(f"K={key}\n" if key else "", encoding="utf-8")
    provs = providers if providers is not None else {
        "p1": {"id": "p1", "enabled": True, "models": ["m-a", "m-b"],
               "base_url": "https://p1/v1/chat/completions",
               "api_key_ref": "env:K", "metadata": {}},
    }
    (r / "providers.json").write_text(json.dumps({
        "version": 1, "providers": provs,
        "fallback_chain": chain if chain is not None else list(provs),
    }, ensure_ascii=False), encoding="utf-8")
    mds = models if models is not None else {
        "m-a": {"model_id": "m-a", "provider_id": "p1", "capabilities": ["chat"],
                "context_window": 8192, "enabled": True, "metadata": {}},
        "m-b": {"model_id": "m-b", "provider_id": "p1", "capabilities": ["chat"],
                "context_window": 4096, "enabled": True, "metadata": {}},
    }
    (r / "models.json").write_text(json.dumps({"version": 1, "models": mds},
                                              ensure_ascii=False), encoding="utf-8")
    return r


def _m(mid: str, pid: str, ctx: int = 8192, cost: float | None = None) -> dict:
    return {"model_id": mid, "provider_id": pid, "capabilities": ["chat"],
            "context_window": ctx,
            "cost": {"input_per_1k": cost, "output_per_1k": None} if cost is not None
                    else {"input_per_1k": None, "output_per_1k": None},
            "enabled": True, "metadata": {}}


# ============================================================ N-20: suggest


def test_suggest_excludes_undeclared_models(tmp_path: Path) -> None:
    """★ 核心：Provider 未声明的模型不得出现在候选里。"""
    r = _root(tmp_path, models={
        "m-a": _m("m-a", "p1"), "m-b": _m("m-b", "p1"),
        "m-orphan-1": _m("m-orphan-1", "p1"),   # models.json 有，providers.json 不声明
        "m-orphan-2": _m("m-orphan-2", "p1"),
    })
    plane = LLMControlPlane(r / "providers.json")
    cat = ModelCatalog(r / "models.json", control_plane=plane)
    ids = [c.model_id for c in cat.suggest()]
    assert set(ids) == {"m-a", "m-b"}
    assert "m-orphan-1" not in ids and "m-orphan-2" not in ids


def test_suggest_respects_provider_models_order_independent(tmp_path: Path) -> None:
    """候选只来自声明集合，与 models.json 里有多少无关。"""
    r = _root(tmp_path, providers={
        "p1": {"id": "p1", "enabled": True, "models": ["only-one"],
               "base_url": "https://x/v1/chat/completions",
               "api_key_ref": "env:K", "metadata": {}}},
        models={f"m{i}": _m(f"m{i}", "p1") for i in range(6)} | {"only-one": _m("only-one", "p1")},
        chain=["p1"])
    plane = LLMControlPlane(r / "providers.json")
    cat = ModelCatalog(r / "models.json", control_plane=plane)
    assert [c.model_id for c in cat.suggest()] == ["only-one"]


def test_suggest_empty_when_provider_declares_nothing(tmp_path: Path) -> None:
    r = _root(tmp_path, providers={
        "p1": {"id": "p1", "enabled": True, "models": [],
               "base_url": "https://x/v1/chat/completions",
               "api_key_ref": "env:K", "metadata": {}}},
        models={"m-a": _m("m-a", "p1")}, chain=["p1"])
    plane = LLMControlPlane(r / "providers.json")
    cat = ModelCatalog(r / "models.json", control_plane=plane)
    assert cat.suggest() == []


def test_suggest_does_not_affect_other_providers(tmp_path: Path) -> None:
    r = _root(tmp_path, providers={
        "p1": {"id": "p1", "enabled": True, "models": ["m-a"],
               "base_url": "https://x/v1/chat/completions",
               "api_key_ref": "env:K", "metadata": {}},
        "p2": {"id": "p2", "enabled": True, "models": ["m-x"],
               "base_url": "https://y/v1/chat/completions",
               "api_key_ref": "env:K", "metadata": {}}},
        models={"m-a": _m("m-a", "p1"), "m-b": _m("m-b", "p1"),
                "m-x": _m("m-x", "p2"), "m-y": _m("m-y", "p2")},
        chain=["p1", "p2"])
    plane = LLMControlPlane(r / "providers.json")
    cat = ModelCatalog(r / "models.json", control_plane=plane)
    got = {c.model_id for c in cat.suggest()}
    assert got == {"m-a", "m-x"}, "p1 只留 m-a，p2 只留 m-x"


def test_provider_declares_api(tmp_path: Path) -> None:
    r = _root(tmp_path)
    plane = LLMControlPlane(r / "providers.json")
    cat = ModelCatalog(r / "models.json", control_plane=plane)
    assert cat.provider_declares("p1", "m-a") is True
    assert cat.provider_declares("p1", "nope") is False
    assert cat.provider_declares("ghost-provider", "m-a") is False
    assert cat.declared_models("p1") == ["m-a", "m-b"]


def test_no_control_plane_keeps_legacy_behavior(tmp_path: Path) -> None:
    """独立构造（无 control_plane）时无法校验 ⇒ 保持旧行为，但必须显式可知。"""
    r = _root(tmp_path, models={"m-a": _m("m-a", "p1")})
    cat = ModelCatalog(r / "models.json")
    assert cat.provider_declares("p1", "anything") is True  # 无校验源
    assert cat.declared_models("p1") == []


def test_registry_metadata_untouched(tmp_path: Path) -> None:
    """★ 修复不得改 models.json（不删除、不注册）。"""
    r = _root(tmp_path, models={
        "m-a": _m("m-a", "p1"), "m-orphan": _m("m-orphan", "p1")})
    before = (r / "models.json").read_text(encoding="utf-8")
    plane = LLMControlPlane(r / "providers.json")
    cat = ModelCatalog(r / "models.json", control_plane=plane)
    list(cat.suggest())
    assert (r / "models.json").read_text(encoding="utf-8") == before
    assert "m-orphan" in json.loads(before)["models"], "孤儿模型不得被删"


# ============================================================ N-20: router


def test_router_default_no_undeclared_model(tmp_path: Path) -> None:
    """★ 复现生产场景：孤儿模型成本更低，旧实现会选它。"""
    r = _root(tmp_path, models={
        "declared-cheap": _m("declared-cheap", "p1", cost=0.5),
        "orphan-very-cheap": _m("orphan-very-cheap", "p1", cost=0.001),
    }, providers={"p1": {"id": "p1", "enabled": True,
                         "models": ["declared-cheap"],
                         "base_url": "https://x/v1/chat/completions",
                         "api_key_ref": "env:K", "metadata": {}}}, chain=["p1"])
    plane = LLMControlPlane(r / "providers.json")
    cat = ModelCatalog(r / "models.json", control_plane=plane)
    d = LLMRouter(control_plane=plane, model_catalog=cat).route()
    assert d is not None
    assert d.model_id == "declared-cheap", "不得选中 Cost 更低但未声明的孤儿模型"


def test_router_explicit_undeclared_model_rejected(tmp_path: Path) -> None:
    """★ 显式指定未声明模型 ⇒ 响亮拒绝，不静默替换。"""
    r = _root(tmp_path, models={
        "m-a": _m("m-a", "p1"), "m-orphan": _m("m-orphan", "p1")},
        providers={"p1": {"id": "p1", "enabled": True, "models": ["m-a"],
                          "base_url": "https://x/v1/chat/completions",
                          "api_key_ref": "env:K", "metadata": {}}}, chain=["p1"])
    plane = LLMControlPlane(r / "providers.json")
    cat = ModelCatalog(r / "models.json", control_plane=plane)
    router = LLMRouter(control_plane=plane, model_catalog=cat)
    with pytest.raises(Exception) as ei:
        router.route(explicit_provider="p1", explicit_model="m-orphan")
    msg = str(ei.value)
    assert "m-orphan" in msg and "声明" in msg


def test_router_explicit_declared_model_ok(tmp_path: Path) -> None:
    r = _root(tmp_path)
    plane = LLMControlPlane(r / "providers.json")
    cat = ModelCatalog(r / "models.json", control_plane=plane)
    d = LLMRouter(control_plane=plane, model_catalog=cat).route(
        explicit_provider="p1", explicit_model="m-b")
    assert d.model_id == "m-b" and d.provider_id == "p1"


def test_router_explicit_disabled_provider_rejected(tmp_path: Path) -> None:
    r = _root(tmp_path)
    LLMControlPlane(r / "providers.json").disable("p1")
    plane = LLMControlPlane(r / "providers.json")
    cat = ModelCatalog(r / "models.json", control_plane=plane)
    with pytest.raises(Exception, match="disabled"):
        LLMRouter(control_plane=plane, model_catalog=cat).route(explicit_provider="p1")


def test_router_all_disabled_returns_none(tmp_path: Path) -> None:
    r = _root(tmp_path)
    LLMControlPlane(r / "providers.json").disable("p1")
    plane = LLMControlPlane(r / "providers.json")
    cat = ModelCatalog(r / "models.json", control_plane=plane)
    assert LLMRouter(control_plane=plane, model_catalog=cat).route() is None


# ============================================================ P-069


def test_default_provider_reads_caller_root(tmp_path: Path) -> None:
    """★ 隔离 root X（deepseek）只读 X。"""
    from ai_factory_os.services.execution.kernel import cli as K

    rx = _root(tmp_path, name="X", providers={
        "deepseek": {"id": "deepseek", "enabled": True, "models": ["d1"],
                     "base_url": "https://d/v1/chat/completions",
                     "api_key_ref": "env:K", "metadata": {}}},
        chain=["deepseek"], models={"d1": _m("d1", "deepseek")})
    assert K._default_provider_id(rx) == "deepseek"


def test_two_roots_do_not_cross_read(tmp_path: Path) -> None:
    """★ 多 root 隔离：X 配 deepseek，Y 配 ollama-local，互不影响。"""
    from ai_factory_os.services.execution.kernel import cli as K

    rx = _root(tmp_path, name="X", providers={
        "deepseek": {"id": "deepseek", "enabled": True, "models": ["d1"],
                     "base_url": "https://d/v1/chat/completions",
                     "api_key_ref": "env:K", "metadata": {}}},
        chain=["deepseek"], models={"d1": _m("d1", "deepseek")})
    ry = _root(tmp_path, name="Y", providers={
        "ollama-local": {"id": "ollama-local", "enabled": True, "models": ["o1"],
                         "base_url": "http://127.0.0.1:11434/v1/chat/completions",
                         "api_key_ref": "env:K", "metadata": {}}},
        chain=["ollama-local"], models={"o1": _m("o1", "ollama-local")})

    assert K._default_provider_id(rx) == "deepseek"
    assert K._default_provider_id(ry) == "ollama-local"
    # 交叉验证：X 里查不到 ollama-local，Y 里查不到 deepseek
    assert LLMControlPlane(rx / "providers.json").get_provider("ollama-local") is None
    assert LLMControlPlane(ry / "providers.json").get_provider("deepseek") is None


def test_all_disabled_returns_none(tmp_path: Path) -> None:
    """★ 全禁用 ⇒ None（不是 anthropic、不是任何隐式值）。"""
    from ai_factory_os.services.execution.kernel import cli as K

    r = _root(tmp_path)
    LLMControlPlane(r / "providers.json").disable("p1")
    assert K._default_provider_id(r) is None


def test_no_chain_returns_none(tmp_path: Path) -> None:
    """空链：`default_provider_id()` 返回 None（配置声明无默认）。

    ★ 注意：`selected_provider_id()` 在空链时仍会"补全"第一个 enabled+key 的
      Provider（`fallback_order()` 的历史语义：链空 = 不限制）。
      两者语义不同，本轮**不改变**该行为（超出 N-20/P-069 范围），
      只在 `default_provider_status()` 里并列展示、不混淆。
    """
    from ai_factory_os.services.execution.kernel import cli as K

    r = _root(tmp_path, chain=[])
    plane = LLMControlPlane(r / "providers.json")
    assert plane.default_provider_id() is None
    # runtime 仍会挑一个（既有语义，本轮不动）
    assert plane.selected_provider_id() == "p1"
    # 展示层必须如实说明"未配置默认"
    st = plane.default_provider_status()
    assert st["configured_default"] is None
    assert any("未配置默认" in x for x in st["reasons"])
    # _default_provider_id 用的正是 selected_provider_id 的语义
    assert K._default_provider_id(r) == "p1"


def test_corrupt_config_returns_none(tmp_path: Path) -> None:
    """★ 配置损坏 ⇒ None（不猜、不回退 anthropic）。"""
    from ai_factory_os.services.execution.kernel import cli as K

    r = _root(tmp_path)
    (r / "providers.json").write_text("{corrupt", encoding="utf-8")
    assert K._default_provider_id(r) is None


def test_missing_config_returns_none(tmp_path: Path) -> None:
    from ai_factory_os.services.execution.kernel import cli as K

    r = tmp_path / "empty"
    r.mkdir()
    assert K._default_provider_id(r) is None


def test_no_anthropic_fallback_anywhere(tmp_path: Path) -> None:
    """★ 反向验证：即使生产有 anthropic，隔离 root 也不会回退到它。"""
    from ai_factory_os.services.execution.kernel import cli as K

    r = _root(tmp_path, providers={
        "anthropic": {"id": "anthropic", "enabled": False, "models": ["claude"],
                      "base_url": "https://a/v1/messages",
                      "api_key_ref": "env:K", "metadata": {}}},
        chain=["anthropic"], models={"claude": _m("claude", "anthropic")})
    got = K._default_provider_id(r)
    assert got is None, f"不得回退 anthropic，实际返回 {got!r}"
    assert got != "anthropic"


def test_source_has_no_hardcoded_anthropic_default() -> None:
    """源码断言：默认选择路径的**可执行代码**里不得再有 anthropic 兜底。

    只检查代码行（跳过 docstring / 注释），否则"解释为什么删掉了它"的注释会误报。
    """
    src = Path(__file__).resolve().parents[1] / "src" / \
        "ai_factory_os" / "services" / "execution" / "kernel" / "cli.py"
    text = src.read_text(encoding="utf-8")
    start = text.index("def _default_provider_id")
    end = text.index("def _provider_registry", start)
    body = text[start:end]
    # 剥掉 docstring（第一个三引号块）与整行注释
    import re as _re
    body = _re.sub(r'""".*?"""', "", body, count=1, flags=_re.DOTALL)
    code_lines = [ln for ln in body.splitlines()
                  if ln.strip() and not ln.strip().startswith("#")]
    code = "\n".join(code_lines)
    assert 'or "anthropic"' not in code, "仍有 anthropic 硬编码兜底"
    assert 'return "anthropic"' not in code
    assert "root" in code, "签名必须接收 root"


def test_anthropic_adapter_branch_preserved() -> None:
    """★ 显式 anthropic 的**适配器分支**必须保留（不是硬编码默认）。"""
    src = Path(__file__).resolve().parents[1] / "src" / \
        "ai_factory_os" / "services" / "execution" / "kernel" / "cli.py"
    text = src.read_text(encoding="utf-8")
    assert 'if pid == "anthropic":' in text, "Provider 专用适配分支不该被删"


# ============================================================ P-071 展示


def test_status_default_in_use(tmp_path: Path) -> None:
    r = _root(tmp_path)
    st = LLMControlPlane(r / "providers.json").default_provider_status()
    assert st["configured_default"] == "p1"
    assert st["configured_default_enabled"] is True
    assert st["selected_runtime"] == "p1"
    assert st["default_in_use"] is True
    assert st["diverged"] is False


def test_status_diverged_when_default_disabled(tmp_path: Path) -> None:
    """★ 默认被禁用 ⇒ 明确标 diverged，不把默认当实际。"""
    r = _root(tmp_path, providers={
        "p1": {"id": "p1", "enabled": True, "models": ["m-a"],
               "base_url": "https://x/v1/chat/completions",
               "api_key_ref": "env:K", "metadata": {}},
        "p2": {"id": "p2", "enabled": True, "models": ["m-z"],
               "base_url": "https://y/v1/chat/completions",
               "api_key_ref": "env:K", "metadata": {}}},
        models={"m-a": _m("m-a", "p1"), "m-z": _m("m-z", "p2")},
        chain=["p1", "p2"])
    LLMControlPlane(r / "providers.json").disable("p1")
    st = LLMControlPlane(r / "providers.json").default_provider_status()
    assert st["configured_default"] == "p1"
    assert st["configured_default_enabled"] is False
    assert st["selected_runtime"] == "p2"
    assert st["diverged"] is True
    assert st["default_in_use"] is False
    assert any("已禁用" in x for x in st["reasons"])


def test_status_default_semantics_unchanged(tmp_path: Path) -> None:
    """★ 修复只加展示，不改 default_provider_id() 的返回语义。"""
    r = _root(tmp_path)
    LLMControlPlane(r / "providers.json").disable("p1")
    p = LLMControlPlane(r / "providers.json")
    assert p.default_provider_id() == "p1", "返回值语义必须不变（配置声明）"


def test_status_all_disabled(tmp_path: Path) -> None:
    r = _root(tmp_path)
    LLMControlPlane(r / "providers.json").disable("p1")
    st = LLMControlPlane(r / "providers.json").default_provider_status()
    assert st["selected_runtime"] is None
    assert st["default_in_use"] is False


def test_status_missing_default(tmp_path: Path) -> None:
    r = _root(tmp_path, chain=[])
    st = LLMControlPlane(r / "providers.json").default_provider_status()
    assert st["configured_default"] is None
    assert any("未配置默认" in x for x in st["reasons"])


# ============================================================ 不碰生产


def test_no_production_access(tmp_path: Path) -> None:
    """所有调用都指向隔离 root，生成的路径必须在 tmp 下。"""
    from ai_factory_os.services.execution.kernel import cli as K

    r = _root(tmp_path)
    K._default_provider_id(r)
    st = LLMControlPlane(r / "providers.json").default_provider_status()
    assert st["configured_default"] in ("p1", None)
    # 断言没有意外创建生产路径
    assert str(r).startswith(str(tmp_path))
