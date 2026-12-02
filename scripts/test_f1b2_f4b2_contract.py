"""F1-② 最终请求验收 + F4-② task_type 五态语义 —— 专项测试。

## F1-② 铁律

    product generate 的真实调用链是：
        RouteDecision → ProviderRequest.model → ProviderAdapter
    而 `BUILTIN_PROVIDER_ADAPTERS` 里**只有 hermes**，它走 subprocess 调
    `hermes -z`，**不发 HTTP**。所以"最终 HTTP 请求体"这个验收对象对
    product generate **不存在** —— 等价的可观测终点是子进程 argv。

    本文件用**捕获 argv** 证明 model 真的到达了实际调用。

## F4-② 铁律

    五种 task_type 状态必须互不合并：
        NOT_PROVIDED / MAPPED / UNKNOWN_TASK_TYPE /
        UNMAPPED_TASK_TYPE / INVALID_CAPABILITY_MAPPING
    非法能力映射不得伪装成"通用无过滤任务"。
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from ai_factory_os.infrastructure.llm.providers.control_plane import (
    LLMControlPlane,
)
from ai_factory_os.infrastructure.llm.providers.model_catalog import ModelCatalog
from ai_factory_os.infrastructure.llm.providers.router import (
    CAPABILITY_VOCABULARY,
    TASK_TYPE_CAPABILITIES,
    TASK_TYPE_CAPABILITY_CONFLICTS,
    LLMRouter,
    TaskTypeState,
    resolve_task_type,
)


def _root(tmp_path: Path, *, declared=None, caps=None, cost=None) -> Path:
    """隔离 root: 单 provider hermes，声明 [a-first, a-second]。"""
    r = tmp_path / "root"
    for s in ("projects", "agents", "skills", "runtimes"):
        (r / s).mkdir(parents=True, exist_ok=True)
    (r / ".env").write_text("K=sk-test\n", encoding="utf-8")
    decl = declared or ["a-first", "a-second"]
    (r / "providers.json").write_text(json.dumps({
        "version": 1,
        "providers": {"hermes": {"id": "hermes", "enabled": True, "models": decl,
                                 "api_key_ref": "env:K", "metadata": {}}},
        "fallback_chain": ["hermes"],
    }), encoding="utf-8")
    c = caps or {"a-first": ["generation"], "a-second": ["generation"]}
    p = cost or {"a-first": 0.001, "a-second": 0.0001}
    md = {m: {"model_id": m, "provider_id": "hermes",
              "capabilities": c.get(m, ["generation"]),
              "context_window": 8192, "enabled": True,
              "cost": {"input_per_1k": p.get(m), "output_per_1k": None},
              "metadata": {}} for m in decl}
    (r / "models.json").write_text(json.dumps({"version": 1, "models": md}),
                                   encoding="utf-8")
    return r


# ============================================================ F1-② 端到端


def test_product_generate_reaches_adapter_with_router_model(tmp_path, monkeypatch) -> None:
    """★ 核心：RouteDecision.model 必须到达 ProviderAdapter 的实际调用。

    三者互不相同：RouteDecision=a-second / models[0]=a-first / DEFAULT=hermes-default
    """
    from ai_factory_os.services.work.product.generation import ProductGenerator
    from ai_factory_os.services.work.product.service import ProductService
    from ai_factory_os.services.work.product.store import ProductStore

    root = _root(tmp_path)
    p = LLMControlPlane(root / "providers.json")
    d = LLMRouter(control_plane=p,
                  model_catalog=ModelCatalog(root / "models.json", control_plane=p),
                  factory_root=root).route()
    assert d.model_id == "a-second", "L5 应选更便宜的 a-second"
    assert p.get_provider("hermes").models[0] == "a-first"

    captured: dict = {}

    class _SpyAdapter:
        PROVIDER_ID = "hermes"

        def generate(self, request):
            from providers.types import ProviderResponse
            captured["provider_id"] = request.provider_id
            captured["model"] = request.model
            captured["metadata"] = dict(request.metadata)
            return ProviderResponse(provider_id="hermes", content="ok",
                                    model=request.model, usage={})

    svc = ProductService(ProductStore(root / "product"))
    idea = svc.create_idea(title="t", description="d")
    gen = ProductGenerator(svc, selector=None,
                           adapters={"hermes": _SpyAdapter()},
                           router_decision=d)
    gen.generate(idea.id, "prd")

    assert captured["model"] == "a-second", "ProviderRequest.model 必须是路由决策"
    assert captured["model"] != p.get_provider("hermes").models[0]
    assert captured["model"] != "hermes-default"
    assert captured["provider_id"] == d.provider_id
    assert captured["metadata"]["decision_id"] == d.decision_id
    assert captured["metadata"]["routing_policy"] == d.routing_policy


def test_hermes_provider_adapter_forwards_model_to_argv(tmp_path, monkeypatch) -> None:
    """★ 回归：HermesProviderAdapter 必须把 model/provider 传进 hermes CLI argv。

    修复前 `argv = [cmd, "-z", prompt]` —— model 只用于标注响应，从未到达调用 ✗
    """
    from providers.types import ProviderRequest

    from ai_factory_os.infrastructure.llm.providers.adapters.hermes import (
        HermesProviderAdapter,
    )

    seen: dict = {}

    class _R:
        returncode = 0
        stdout = "ok"
        stderr = ""

    def _fake_run(argv, **kw):
        seen["argv"] = argv
        return _R()

    monkeypatch.setattr("subprocess.run", _fake_run)
    ad = HermesProviderAdapter(command="/bin/hermes")
    ad.generate(ProviderRequest(provider_id="hermes", model="a-second", prompt="hi"))
    argv = seen["argv"]
    assert "-m" in argv and argv[argv.index("-m") + 1] == "a-second"
    # ★ 2026-11-22（P-075 修正）: Factory 的 provider id `hermes` 不是 hermes CLI
    #   的 provider 名，转发会被 CLI 拒绝（"Unknown provider 'hermes'" exit 2）
    #   ⇒ 这种情况**不转发** --provider，只传 model。
    assert "--provider" not in argv


def test_hermes_provider_adapter_no_model_keeps_old_argv(tmp_path, monkeypatch) -> None:
    """未给 model/provider ⇒ 不加参数（不伪造 hermes-default）。"""
    from providers.types import ProviderRequest

    from ai_factory_os.infrastructure.llm.providers.adapters.hermes import (
        HermesProviderAdapter,
    )

    seen: dict = {}

    class _R:
        returncode = 0
        stdout = "ok"
        stderr = ""

    monkeypatch.setattr("subprocess.run", lambda argv, **kw: (seen.update(argv=argv), _R())[1])
    ad = HermesProviderAdapter(command="/bin/hermes")
    ad.generate(ProviderRequest(prompt="hi"))
    assert "-m" not in seen["argv"]
    assert "--provider" not in seen["argv"]


def test_product_generate_fails_closed_without_model(tmp_path) -> None:
    """★ 路由无 model ⇒ 失败关闭，不调用 adapter。"""
    from ai_factory_os.contracts.llm.routing import RouteDecision, RouteLayer
    from ai_factory_os.services.work.product.generation import (
        ProductGenerationNoProviderError,
        ProductGenerator,
    )
    from ai_factory_os.services.work.product.service import ProductService
    from ai_factory_os.services.work.product.store import ProductStore

    root = _root(tmp_path)
    called = {"n": 0}

    class _A:
        def generate(self, request):
            called["n"] += 1
            raise AssertionError("不应被调用")

    svc = ProductService(ProductStore(root / "product"))
    idea = svc.create_idea(title="t", description="d")
    gen = ProductGenerator(
        svc, selector=None, adapters={"hermes": _A()},
        router_decision=RouteDecision(provider_id="hermes", model_id=None,
                                      layer=RouteLayer.FALLBACK))
    with pytest.raises(ProductGenerationNoProviderError):
        gen.generate(idea.id, "prd")
    assert called["n"] == 0


def test_product_generate_explicit_provider_goes_through_router(tmp_path) -> None:
    """显式 --provider 走 L1 校验（不绕过合法性）。"""
    from ai_factory_os.contracts.llm.routing import RouteLayer

    root = _root(tmp_path)
    p = LLMControlPlane(root / "providers.json")
    r = LLMRouter(control_plane=p,
                  model_catalog=ModelCatalog(root / "models.json", control_plane=p),
                  factory_root=root)
    d = r.route(explicit_provider="hermes", explicit_model="a-first")
    assert d.layer is RouteLayer.USER_EXPLICIT
    assert d.model_id == "a-first"
    with pytest.raises(Exception, match="声明"):
        r.route(explicit_provider="hermes", explicit_model="ghost")


# ============================================================ F4-② 五态语义


def test_state_not_provided() -> None:
    r = resolve_task_type(None)
    assert r.state is TaskTypeState.NOT_PROVIDED
    assert not r.applies_filter
    assert resolve_task_type("").state is TaskTypeState.NOT_PROVIDED


def test_state_mapped() -> None:
    r = resolve_task_type("bug_fix")
    assert r.state is TaskTypeState.MAPPED
    assert r.capabilities == ("code", "reasoning")
    assert r.applies_filter


def test_state_unknown_task_type() -> None:
    r = resolve_task_type("totally-new-thing")
    assert r.state is TaskTypeState.UNKNOWN_TASK_TYPE
    assert not r.applies_filter


def test_state_invalid_capability_mapping() -> None:
    """★ research → analysis 是 INVALID，不是 NOT_PROVIDED。"""
    r = resolve_task_type("research")
    assert r.state is TaskTypeState.INVALID_CAPABILITY_MAPPING
    assert "analysis" in r.reason
    assert r.applies_filter is False, "按不存在的能力过滤会永远无候选"


def test_research_does_not_degrade_to_generic_silently() -> None:
    """★ research 的状态必须与"未提供 task_type"不同（不能都退化成 None）。"""
    a = resolve_task_type("research")
    b = resolve_task_type(None)
    assert a.state is not b.state
    assert a.reason != b.reason
    assert a.task_type == "research"


def test_capability_vocabulary_excludes_analysis() -> None:
    """本轮不擅自新增 analysis。"""
    assert "analysis" not in CAPABILITY_VOCABULARY
    assert "reasoning" in CAPABILITY_VOCABULARY


def test_all_mapped_caps_in_vocabulary() -> None:
    """映射表里除已登记冲突外，其余能力都必须在词表内。"""
    for tt, caps in TASK_TYPE_CAPABILITIES.items():
        if tt in TASK_TYPE_CAPABILITY_CONFLICTS:
            continue
        bad = [c for c in caps if c not in CAPABILITY_VOCABULARY]
        assert not bad, f"{tt} 引用了词表外能力 {bad}"


def test_conflicts_registered() -> None:
    assert "research" in TASK_TYPE_CAPABILITY_CONFLICTS
    assert "analysis" in TASK_TYPE_CAPABILITY_CONFLICTS["research"]


# ============================================================ F4-② 过滤行为


def test_mapped_task_type_filters_before_cost(tmp_path) -> None:
    """★ 能力过滤优先于成本排序。"""
    root = _root(tmp_path, declared=["a-cheap", "a-rich"],
                 caps={"a-cheap": ["generation"], "a-rich": ["generation", "reasoning"]},
                 cost={"a-cheap": 0.00001, "a-rich": 1.0})
    p = LLMControlPlane(root / "providers.json")
    r = LLMRouter(control_plane=p,
                  model_catalog=ModelCatalog(root / "models.json", control_plane=p),
                  factory_root=root)
    assert r.route(task_type="prd").model_id == "a-rich"
    assert r.route().model_id == "a-cheap"


def test_unknown_task_type_keeps_generic_behaviour(tmp_path) -> None:
    root = _root(tmp_path)
    p = LLMControlPlane(root / "providers.json")
    r = LLMRouter(control_plane=p,
                  model_catalog=ModelCatalog(root / "models.json", control_plane=p),
                  factory_root=root)
    assert r.route(task_type="weird").model_id == r.route().model_id


def test_route_reasons_record_task_type_state(tmp_path) -> None:
    """★ 状态必须进 RouteDecision.reasons，可诊断。"""
    root = _root(tmp_path)
    p = LLMControlPlane(root / "providers.json")
    r = LLMRouter(control_plane=p,
                  model_catalog=ModelCatalog(root / "models.json", control_plane=p),
                  factory_root=root)
    d = r.route(task_type="research")
    assert d is not None
    joined = d.reason
    assert "INVALID_CAPABILITY_MAPPING" in joined


def test_unknown_state_recorded_not_silent(tmp_path) -> None:
    root = _root(tmp_path)
    p = LLMControlPlane(root / "providers.json")
    r = LLMRouter(control_plane=p,
                  model_catalog=ModelCatalog(root / "models.json", control_plane=p),
                  factory_root=root)
    d = r.route(task_type="weird")
    assert "UNKNOWN_TASK_TYPE" in d.reason


def test_research_still_returns_a_model(tmp_path) -> None:
    """research 不做能力过滤 ⇒ 仍能选出模型（不因冲突而完全不可用）。"""
    root = _root(tmp_path)
    p = LLMControlPlane(root / "providers.json")
    r = LLMRouter(control_plane=p,
                  model_catalog=ModelCatalog(root / "models.json", control_plane=p),
                  factory_root=root)
    d = r.route(task_type="research")
    assert d is not None and d.model_id
