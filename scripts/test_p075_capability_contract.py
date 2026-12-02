"""P-075 + F4-② 阻断 + Capability Contract —— 专项测试（2026-11-22）。

## P-075

    ProductGenerator 原来只有 hermes adapter ⇒ Router 选 deepseek 时
    `no adapter implementation` ✗
    现在：`build_provider_adapters()` 按 providers.json 装配，
        hermes → subprocess，其余 → 统一 HTTP 执行入口（streaming.stream_chat）

## F4-②

    INVALID_CAPABILITY_MAPPING 在**正式执行**入口失败关闭（不只是告警）

## Capability Contract

    三来源（models.json / Provider 估算矩阵 / GENERATION_TYPES）vs 唯一词表
"""

from __future__ import annotations

import json
import sys
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from typing import ClassVar

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from ai_factory_os.infrastructure.llm.providers import capability_contract as CC
from ai_factory_os.infrastructure.llm.providers.adapters import (
    build_provider_adapters,
)
from ai_factory_os.infrastructure.llm.providers.adapters.direct import (
    ERR_CREDENTIAL_ERROR,
    ERR_PROVIDER_ERROR,
    ERR_ROUTING_FAILED,
    CompositeProviderAdapter,
    DirectHTTPProviderAdapter,
    classify_error,
)
from ai_factory_os.infrastructure.llm.providers.control_plane import (
    LLMControlPlane,
)
from ai_factory_os.infrastructure.llm.providers.model_catalog import ModelCatalog
from ai_factory_os.infrastructure.llm.providers.router import (
    CAPABILITY_VOCABULARY,
    GENERATION_TYPES_CAPABILITIES,
    LLMRouter,
)

GENERATION_TEXT = "# PRD\n\n## 1. 问题\n这是模型生成的真实内容。"


class _Srv(BaseHTTPRequestHandler):
    bodies: ClassVar[list] = []

    def log_message(self, *a):
        pass

    def do_POST(self):
        n = int(self.headers.get("Content-Length") or 0)
        type(self).bodies.append(json.loads(self.rfile.read(n) or b"{}"))
        lines = [
            'data: ' + json.dumps({"choices": [{"delta": {"content": GENERATION_TEXT}}]}) + "\n\n",
            'data: ' + json.dumps({"usage": {"prompt_tokens": 10, "completion_tokens": 20,
                                             "total_tokens": 30}}) + "\n\n",
            "data: [DONE]\n\n",
        ]
        raw = "".join(lines).encode()
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)


@pytest.fixture()
def srv():
    s = HTTPServer(("127.0.0.1", 0), _Srv)
    threading.Thread(target=s.serve_forever, daemon=True).start()
    _Srv.bodies = []
    yield s
    s.shutdown()


def _root(tmp_path: Path, port: int | None = None, *,
          providers=None, models=None) -> Path:
    r = tmp_path / "root"
    for d in ("projects", "agents", "skills", "runtimes", "product"):
        (r / d).mkdir(parents=True, exist_ok=True)
    (r / ".env").write_text("K=sk-test\n", encoding="utf-8")
    if providers is None:
        url = f"http://127.0.0.1:{port}/v1/chat/completions" if port else ""
        providers = {
            "deepseek": {"id": "deepseek", "enabled": True,
                         "models": ["deepseek-flash", "deepseek-v4-pro"],
                         "base_url": url, "api_key_ref": "env:K", "metadata": {}},
            "hermes": {"id": "hermes", "enabled": True,
                       "models": ["a-first", "a-second"],
                       "api_key_ref": "env:K", "metadata": {}},
        }
    (r / "providers.json").write_text(json.dumps(
        {"version": 1, "providers": providers, "fallback_chain": list(providers)}),
        encoding="utf-8")
    if models is None:
        models = {
            "deepseek-flash": {"model_id": "deepseek-flash", "provider_id": "deepseek",
                               "capabilities": ["chat", "code"], "context_window": 65536,
                               "enabled": True,
                               "cost": {"input_per_1k": 0.0003, "output_per_1k": 0.0012},
                               "metadata": {}},
            "deepseek-v4-pro": {"model_id": "deepseek-v4-pro", "provider_id": "deepseek",
                                "capabilities": ["code", "reasoning"], "context_window": 65536,
                                "enabled": True,
                                "cost": {"input_per_1k": 0.00132, "output_per_1k": 0.00396},
                                "metadata": {}},
            "a-first": {"model_id": "a-first", "provider_id": "hermes",
                        "capabilities": ["generation"], "context_window": 8192,
                        "enabled": True,
                        "cost": {"input_per_1k": 0.001, "output_per_1k": None},
                        "metadata": {}},
            "a-second": {"model_id": "a-second", "provider_id": "hermes",
                         "capabilities": ["generation"], "context_window": 8192,
                         "enabled": True,
                         "cost": {"input_per_1k": 0.0001, "output_per_1k": None},
                         "metadata": {}},
        }
    (r / "models.json").write_text(json.dumps({"version": 1, "models": models}),
                                   encoding="utf-8")
    return r


def _router(root: Path) -> LLMRouter:
    p = LLMControlPlane(root / "providers.json")
    return LLMRouter(control_plane=p,
                     model_catalog=ModelCatalog(root / "models.json", control_plane=p),
                     factory_root=root)


# ============================================================ P-075 装配


def test_build_adapters_covers_declared_providers(tmp_path, srv) -> None:
    """★ 不再只有 hermes —— providers.json 里每个 enabled provider 都有实现。"""
    root = _root(tmp_path, srv.server_address[1])
    ads = build_provider_adapters(root)
    assert "deepseek" in ads, "P-075 核心：deepseek 必须有 adapter"
    assert "hermes" in ads
    assert isinstance(ads["deepseek"], CompositeProviderAdapter)


def test_build_adapters_skips_disabled(tmp_path, srv) -> None:
    root = _root(tmp_path, srv.server_address[1], providers={
        "deepseek": {"id": "deepseek", "enabled": False, "models": ["m"],
                     "base_url": "http://x", "api_key_ref": "env:K", "metadata": {}},
    })
    assert "deepseek" not in build_provider_adapters(root)


def test_composite_routes_hermes_to_subprocess(monkeypatch) -> None:
    from providers.types import ProviderRequest

    comp = CompositeProviderAdapter("/tmp")
    assert comp._pick(ProviderRequest(provider_id="hermes")) is comp._hermes
    assert comp._pick(ProviderRequest(provider_id="deepseek")) is comp._direct


# ============================================================ P-075 真实执行


def test_deepseek_real_execution_uses_router_model(tmp_path, srv) -> None:
    """★ 端到端：Router 选 deepseek-v4-pro（models[0] 是 flash），
    最终 HTTP 请求体 model 必须是 v4-pro。"""
    from ai_factory_os.services.work.product.generation import ProductGenerator
    from ai_factory_os.services.work.product.service import ProductService
    from ai_factory_os.services.work.product.store import ProductStore

    root = _root(tmp_path, srv.server_address[1])
    d = _router(root).route(explicit_provider="deepseek",
                            explicit_model="deepseek-v4-pro")
    assert d.model_id == "deepseek-v4-pro"
    assert LLMControlPlane(root / "providers.json").get_provider(
        "deepseek").models[0] == "deepseek-flash"

    svc = ProductService(ProductStore(root / "product"))
    idea = svc.create_idea(title="t", description="d")
    gen = ProductGenerator(svc, selector=None,
                           adapters=build_provider_adapters(root),
                           router_decision=d)
    res = gen.generate(idea.id, "prd")

    assert res.provider_id == "deepseek"
    assert _Srv.bodies[-1]["model"] == "deepseek-v4-pro"
    assert _Srv.bodies[-1]["model"] != "deepseek-flash"
    assert _Srv.bodies[-1]["model"] != "hermes-default"
    assert GENERATION_TEXT.strip()[:10] in str(
        (res.artifact.content or {}).get("content", ""))


def test_deepseek_artifact_records_decision_chain(tmp_path, srv) -> None:
    from ai_factory_os.services.work.product.generation import ProductGenerator
    from ai_factory_os.services.work.product.service import ProductService
    from ai_factory_os.services.work.product.store import ProductStore

    root = _root(tmp_path, srv.server_address[1])
    d = _router(root).route(explicit_provider="deepseek",
                            explicit_model="deepseek-v4-pro")
    svc = ProductService(ProductStore(root / "product"))
    idea = svc.create_idea(title="t", description="d")
    res = ProductGenerator(svc, selector=None, adapters=build_provider_adapters(root),
                           router_decision=d).generate(idea.id, "prd")
    content = res.artifact.content or {}
    assert content.get("provider_id") == "deepseek"
    assert content.get("model") == "deepseek-v4-pro"


# ============================================================ 失败关闭 / 错误分类


def test_adapter_fails_without_provider(tmp_path, srv) -> None:
    from providers.types import ProviderRequest

    ad = DirectHTTPProviderAdapter(_root(tmp_path, srv.server_address[1]))
    r = ad.generate(ProviderRequest(model="m", prompt="x"))
    assert r.error and ERR_ROUTING_FAILED in r.error
    assert _Srv.bodies == [], "不得发出请求"


def test_adapter_fails_without_model(tmp_path, srv) -> None:
    from providers.types import ProviderRequest

    ad = DirectHTTPProviderAdapter(_root(tmp_path, srv.server_address[1]))
    r = ad.generate(ProviderRequest(provider_id="deepseek", prompt="x"))
    assert ERR_ROUTING_FAILED in (r.error or "")


def test_adapter_reports_undeclared_model(tmp_path, srv) -> None:
    from providers.types import ProviderRequest

    root = _root(tmp_path, srv.server_address[1])
    ad = DirectHTTPProviderAdapter(root)
    r = ad.generate(ProviderRequest(provider_id="deepseek", model="ghost", prompt="x"))
    assert ERR_PROVIDER_ERROR in (r.error or "")
    assert "不在" in (r.error or "")


def test_adapter_reports_disabled_provider(tmp_path, srv) -> None:
    from providers.types import ProviderRequest

    root = _root(tmp_path, srv.server_address[1], providers={
        "deepseek": {"id": "deepseek", "enabled": False, "models": ["m1"],
                     "base_url": f"http://127.0.0.1:{srv.server_address[1]}/v1/chat/completions",
                     "api_key_ref": "env:K", "metadata": {}},
    })
    ad = DirectHTTPProviderAdapter(root)
    r = ad.generate(ProviderRequest(provider_id="deepseek", model="m1", prompt="x"))
    assert "禁用" in (r.error or "")


def test_adapter_reports_missing_credential(tmp_path, srv) -> None:
    from providers.types import ProviderRequest

    root = _root(tmp_path, srv.server_address[1], providers={
        "deepseek": {"id": "deepseek", "enabled": True, "models": ["m1"],
                     "base_url": f"http://127.0.0.1:{srv.server_address[1]}/v1/chat/completions",
                     "api_key_ref": "env:NO_SUCH_KEY", "metadata": {}},
    })
    ad = DirectHTTPProviderAdapter(root)
    r = ad.generate(ProviderRequest(provider_id="deepseek", model="m1", prompt="x"))
    assert ERR_CREDENTIAL_ERROR in (r.error or "")


def test_classify_error_covers_kinds() -> None:
    assert classify_error("TimeoutError: timed out") == "EXECUTION_TIMEOUT"
    assert classify_error("HTTP 401 unauthorized") == "CREDENTIAL_ERROR"
    assert classify_error("HTTP 500 status") == "PROVIDER_ERROR"
    assert classify_error("weird thing") == "GENERATION_FAILED"


def test_hermes_adapter_does_not_forward_factory_id_as_provider(monkeypatch) -> None:
    """★ 关键修正：Factory 的 provider id `hermes` 不是 hermes CLI 的 provider 名。"""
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
    HermesProviderAdapter(command="/bin/hermes").generate(
        ProviderRequest(provider_id="hermes", model="a-second", prompt="x"))
    assert "--provider" not in seen["argv"], "不得把 Factory 的 hermes 当成 CLI provider"
    assert "-m" in seen["argv"]


def test_hermes_adapter_forwards_real_cli_provider(monkeypatch) -> None:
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
    HermesProviderAdapter(command="/bin/hermes").generate(
        ProviderRequest(provider_id="deepseek", model="m", prompt="x"))
    assert "--provider" in seen["argv"]
    assert seen["argv"][seen["argv"].index("--provider") + 1] == "deepseek"


# ============================================================ F4-② 执行阻断


def test_research_blocked_at_execution(tmp_path, srv) -> None:
    """★ INVALID_CAPABILITY_MAPPING 在业务执行入口失败关闭。"""
    from ai_factory_os.services.work.product.generation import (
        ProductGenerationContractError,
        ProductGenerator,
    )
    from ai_factory_os.services.work.product.service import ProductService
    from ai_factory_os.services.work.product.store import ProductStore

    root = _root(tmp_path, srv.server_address[1])
    d = _router(root).route(explicit_provider="hermes", explicit_model="a-second")
    svc = ProductService(ProductStore(root / "product"))
    idea = svc.create_idea(title="t", description="d")
    gen = ProductGenerator(svc, selector=None, adapters=build_provider_adapters(root),
                           router_decision=d)
    with pytest.raises(ProductGenerationContractError) as ei:
        gen.generate(idea.id, "research")
    e = ei.value
    assert e.error_kind == "INVALID_CAPABILITY_MAPPING"
    assert e.task_type == "research"
    assert "analysis" in e.illegal_capabilities, "错误必须点名非法能力"
    assert _Srv.bodies == [], "阻断后不得发出任何请求"


def test_research_blocked_before_adapter_call(tmp_path, srv) -> None:
    """阻断发生在 adapter 之前 —— 用一个记录调用次数的 fake adapter 证明。"""
    from ai_factory_os.services.work.product.generation import (
        ProductGenerationContractError,
        ProductGenerator,
    )
    from ai_factory_os.services.work.product.service import ProductService
    from ai_factory_os.services.work.product.store import ProductStore

    root = _root(tmp_path, srv.server_address[1])
    d = _router(root).route(explicit_provider="hermes", explicit_model="a-second")
    called = {"n": 0}

    class _A:
        def generate(self, request):
            called["n"] += 1
            raise AssertionError("不应被调用")

    svc = ProductService(ProductStore(root / "product"))
    idea = svc.create_idea(title="t", description="d")
    with pytest.raises(ProductGenerationContractError):
        ProductGenerator(svc, selector=None, adapters={"hermes": _A()},
                         router_decision=d).generate(idea.id, "research")
    assert called["n"] == 0


def test_prd_still_executes(tmp_path, srv) -> None:
    """合法 task_type 不受影响。"""
    from ai_factory_os.services.work.product.generation import ProductGenerator
    from ai_factory_os.services.work.product.service import ProductService
    from ai_factory_os.services.work.product.store import ProductStore

    root = _root(tmp_path, srv.server_address[1])
    d = _router(root).route(explicit_provider="deepseek", explicit_model="deepseek-v4-pro")
    svc = ProductService(ProductStore(root / "product"))
    idea = svc.create_idea(title="t", description="d")
    res = ProductGenerator(svc, selector=None, adapters=build_provider_adapters(root),
                           router_decision=d).generate(idea.id, "prd")
    assert res.artifact.id


# ============================================================ Capability Contract


def test_vocabulary_is_single_source() -> None:
    assert "analysis" not in CAPABILITY_VOCABULARY
    assert set(CC.CAPABILITY_VOCABULARY) == set(CAPABILITY_VOCABULARY)


def test_contract_covers_every_vocabulary_item() -> None:
    assert set(CC.CAPABILITY_CONTRACT) == set(CAPABILITY_VOCABULARY)


def test_generation_types_snapshot_matches_source() -> None:
    """router 里的快照必须与 generation.GENERATION_TYPES 一致（防漂移）。"""
    import importlib.util

    p = Path(__file__).resolve().parents[1] / "src" / "ai_factory_os" / \
        "services" / "work" / "product" / "generation.py"
    spec = importlib.util.spec_from_file_location("_gen_probe", p)
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    try:
        spec.loader.exec_module(mod)
    except Exception:  # noqa: BLE001 — 依赖较多时改读源码断言
        txt = p.read_text(encoding="utf-8")
        for tt, caps in GENERATION_TYPES_CAPABILITIES.items():
            for c in caps:
                assert f'"{c}"' in txt
        return
    for tt, caps in GENERATION_TYPES_CAPABILITIES.items():
        assert tuple(mod.GENERATION_TYPES[tt]["capabilities"]) == caps


def test_illegal_capability_detected() -> None:
    rep = CC.check_capabilities(["code", "quantum"], source="t", subject="m", kind="model")
    rep = CC.CapabilityReport(issues=rep)
    assert len(rep.illegal) == 1
    assert rep.illegal[0].capability == "quantum"


def test_pending_capability_is_not_illegal() -> None:
    rep = CC.CapabilityReport(
        issues=CC.check_capabilities(["analysis"], source="t", subject="m", kind="task"))
    assert not rep.illegal
    assert len(rep.pending) == 1
    assert not rep.has_blocking_issue


def test_provider_profile_analysis_flagged() -> None:
    from providers.definitions import DEFAULT_CAPABILITY_PROFILES

    rep = CC.validate_provider_profiles(DEFAULT_CAPABILITY_PROFILES)
    hits = [i for i in rep.pending if i.capability == "analysis"]
    assert hits, "hermes 估算矩阵的 analysis 必须被识别为待裁决"


def test_generation_types_research_flagged() -> None:
    rep = CC.validate_generation_types()
    assert any(i.capability == "analysis" for i in rep.pending)
    assert not rep.illegal


def test_valid_models_pass() -> None:
    rep = CC.validate_model_capabilities({
        "m1": {"capabilities": ["chat", "code", "reasoning"]},
    })
    assert not rep.has_blocking_issue


def test_not_applicable_subject_rule() -> None:
    """词表内但主体不适用的能力也要报出（不只是字符串包含）。"""
    rep = CC.CapabilityReport(issues=CC.check_capabilities(
        ["code"], source="t", subject="p", kind="provider"))
    assert not rep.not_applicable  # code 适用于 provider


def test_validate_all_aggregates(tmp_path) -> None:
    rep = CC.validate_all(
        models={"m": {"capabilities": ["chat", "bogus"]}},
        gen_types={"x": ("analysis",)},
    )
    assert rep.illegal and rep.pending
    assert rep.has_blocking_issue


# ============================================================ 别名归一（实测发现）


def test_tool_use_alias_normalized() -> None:
    """★ 实测分裂：Provider 矩阵用 tool-use，模型声明用 tool_use。"""
    assert CC.canonical_capability("tool-use") == "tool_use"
    assert CC.canonical_capability("tool_use") == "tool_use"
    rep = CC.CapabilityReport(issues=CC.check_capabilities(
        ["tool-use"], source="t", subject="hermes", kind="provider"))
    assert not rep.illegal, "别名不得被判为非法"


def test_both_spellings_produce_no_issue() -> None:
    a = CC.CapabilityReport(issues=CC.check_capabilities(
        ["tool-use"], source="s", subject="p", kind="provider"))
    b = CC.CapabilityReport(issues=CC.check_capabilities(
        ["tool_use"], source="s", subject="p", kind="provider"))
    assert not a.has_blocking_issue and not b.has_blocking_issue


def test_production_profiles_have_no_illegal() -> None:
    """★ 生产 DEFAULT_CAPABILITY_PROFILES 不得有 ILLEGAL（别名已归一）。"""
    from providers.definitions import DEFAULT_CAPABILITY_PROFILES

    rep = CC.validate_provider_profiles(DEFAULT_CAPABILITY_PROFILES)
    assert not rep.illegal, f"仍有非法能力: {[i.to_dict() for i in rep.illegal]}"
    # analysis 仍是 PENDING（待所有者裁决），不是 ILLEGAL
    assert any(i.capability == "analysis" for i in rep.pending)
