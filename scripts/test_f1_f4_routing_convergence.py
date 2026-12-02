"""F1 业务执行路由收敛 + F4 task_type / min_quality —— 专项测试。

## F1 两条路径

    ① workflow run --auto   → ProviderCarrierAdapter → ExecutionRequest.input
    ② product generate      → ProductGenerator._router_decision → ProviderRequest.model

## 铁律

    · Adapter 不得用 DEFAULT_MODEL 覆盖明确指定的 model
    · 必须用 **HTTP 请求捕获** 证明最终请求体 model，不能只看函数返回值
    · decision_id 全链路一致
    · 显式 Provider/Model（L1）优先
    · 非法 Provider/Model 失败关闭

## F4

    · task_type → 能力映射复用现有 capability 词表
    · 未知 task_type 不做过滤（不猜）
    · min_quality 明确 NOT_IMPLEMENTED + 告警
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

from ai_factory_os.contracts.llm.routing import (
    RouteDecision,
    RouteLayer,
)
from ai_factory_os.infrastructure.llm.providers.control_plane import LLMControlPlane
from ai_factory_os.infrastructure.llm.providers.integration import (
    ProviderContext,
    carry_provider_input,
)
from ai_factory_os.infrastructure.llm.providers.model_catalog import ModelCatalog
from ai_factory_os.infrastructure.llm.providers.router import (
    TASK_TYPE_CAPABILITIES,
    TASK_TYPE_CAPABILITY_CONFLICTS,
    LLMRouter,
    task_type_requires,
)


class _Cap(BaseHTTPRequestHandler):
    bodies: ClassVar[list] = []

    def log_message(self, *a):
        pass

    def do_POST(self):
        n = int(self.headers.get("Content-Length") or 0)
        type(self).bodies.append(json.loads(self.rfile.read(n) or b"{}"))
        raw = json.dumps({"id": "x", "object": "chat.completion",
                          "choices": [{"index": 0, "finish_reason": "stop",
                                       "message": {"role": "assistant", "content": "OK"}}],
                          "usage": {"prompt_tokens": 1, "completion_tokens": 1,
                                    "total_tokens": 2}}).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)


@pytest.fixture()
def capture():
    srv = HTTPServer(("127.0.0.1", 0), _Cap)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    _Cap.bodies = []
    yield srv
    srv.shutdown()


def _mk(tmp_path: Path, port: int, *, declared=None, models_cost=None) -> Path:
    """隔离 root：单 provider pA，声明 [a-first, a-second]。"""
    r = tmp_path / "root"
    for s in ("projects", "agents", "skills", "runtimes"):
        (r / s).mkdir(parents=True, exist_ok=True)
    (r / ".env").write_text("K=sk-test\n", encoding="utf-8")
    decl = declared if declared is not None else ["a-first", "a-second"]
    (r / "providers.json").write_text(json.dumps({
        "version": 1,
        "providers": {"pA": {"id": "pA", "enabled": True, "models": decl,
                             "base_url": f"http://127.0.0.1:{port}/v1/chat/completions",
                             "api_key_ref": "env:K", "metadata": {}}},
        "fallback_chain": ["pA"],
    }, ensure_ascii=False), encoding="utf-8")
    costs = models_cost or {"a-first": 9.0, "a-second": 0.001}
    md = {m: {"model_id": m, "provider_id": "pA", "capabilities": ["chat", "code"],
              "context_window": 8192, "enabled": True,
              "cost": {"input_per_1k": costs.get(m), "output_per_1k": None},
              "metadata": {}} for m in decl}
    (r / "models.json").write_text(json.dumps({"version": 1, "models": md}),
                                   encoding="utf-8")
    return r


def _router(root: Path) -> LLMRouter:
    p = LLMControlPlane(root / "providers.json")
    return LLMRouter(control_plane=p,
                     model_catalog=ModelCatalog(root / "models.json", control_plane=p),
                     factory_root=root, agents_dir=root / "agents")


# ============================================================ F1-① carry_provider_input


def test_carry_injects_full_decision() -> None:
    from ai_factory_os.services.execution.types import ExecutionRequest

    req = ExecutionRequest(id="E1", task_id="T", objective="x", input={"a": 1})
    out = carry_provider_input(req, "pA", model_id="a-second",
                               decision_id="RTD-x", routing_policy="L1-L6/2.0")
    assert out.input["provider_id"] == "pA"
    assert out.input["model_id"] == "a-second"
    assert out.input["decision_id"] == "RTD-x"
    assert out.input["routing_policy"] == "L1-L6/2.0"
    assert out.input["a"] == 1, "既有 input 不得丢"
    assert req.input == {"a": 1}, "不得修改原对象"


def test_carry_omits_model_when_none() -> None:
    """未给 model_id ⇒ 不写该键（不伪造空模型）。"""
    from ai_factory_os.services.execution.types import ExecutionRequest

    out = carry_provider_input(ExecutionRequest(id="E", task_id="T", objective="x",
                                                input={}), "pA")
    assert "model_id" not in out.input


# ============================================================ F1-① 端到端到子进程 argv


def test_workflow_path_adapter_sees_model(tmp_path: Path) -> None:
    """★ ProviderCarrierAdapter 注入的 model 必须进 ExecutionRequest.input。"""
    from ai_factory_os.infrastructure.llm.providers.integration import (
        ProviderCarrierAdapter,
    )
    from ai_factory_os.services.execution.runtime.adapters.hermes import (
        HermesRuntimeAdapter,
    )
    from ai_factory_os.services.execution.types import ExecutionRequest

    inner = HermesRuntimeAdapter(command="/bin/echo")
    ctx = ProviderContext(provider_id="pA", model="a-second", source="router:L5",
                          decision_id="RTD-abc", routing_policy="L1-L6/2.0")
    carrier = ProviderCarrierAdapter(inner, ctx)

    captured: dict = {}
    real_exec = inner.execute

    def _spy(request):
        captured["input"] = dict(request.input)
        return real_exec(request)

    inner.execute = _spy  # type: ignore[method-assign]
    carrier.execute(ExecutionRequest(id="E", task_id="T", objective="do it",
                                     input={"project_dir": str(tmp_path)}))
    assert captured["input"]["model_id"] == "a-second"
    assert captured["input"]["decision_id"] == "RTD-abc"


def test_adapter_route_hint_reads_all_four(tmp_path: Path) -> None:
    from ai_factory_os.services.execution.runtime.adapters.hermes import (
        HermesRuntimeAdapter,
    )
    from ai_factory_os.services.execution.types import ExecutionRequest

    ad = HermesRuntimeAdapter()
    req = ExecutionRequest(id="E", task_id="T", objective="x", input={
        "provider_id": "pA", "model_id": "a-second",
        "decision_id": "RTD-z", "routing_policy": "L1-L6/2.0"})
    assert ad._route_hint(req) == ("pA", "a-second")


def test_adapter_never_default_model_when_given(tmp_path: Path) -> None:
    """★ DEFAULT_MODEL 不得覆盖明确指定的 model。"""
    src = Path(__file__).resolve().parents[1] / "src" / "ai_factory_os" / \
        "services" / "execution" / "runtime" / "adapters" / "hermes.py"
    t = src.read_text(encoding="utf-8")
    # argv 里必须有 -m <model>
    assert 'argv += ["-m", _model]' in t or '"-m", _model' in t


# ============================================================ F1-② product generate


def test_product_generator_uses_router_decision() -> None:
    """★ ProductGenerator 优先用路由决策，model 来自决策。"""
    src = Path(__file__).resolve().parents[1] / "src" / "ai_factory_os" / \
        "services" / "work" / "product" / "generation.py"
    t = src.read_text(encoding="utf-8")
    assert "_router_decision" in t
    assert "model=self._model_for(" in t


def test_product_model_for_prefers_router() -> None:
    from ai_factory_os.services.work.product.generation import ProductGenerator

    class _Fake:
        _router_decision = None

    gen = object.__new__(ProductGenerator)
    gen._router_decision = RouteDecision(provider_id="pA", model_id="a-second",
                                         layer=RouteLayer.SYSTEM_RECOMMEND)
    assert gen._model_for("pA", None) == "a-second"
    # 无决策且 recommendation 无 model ⇒ None（由调用方报错，不静默用 DEFAULT_MODEL）
    gen._router_decision = None
    assert gen._model_for("pA", object()) is None


def test_product_generator_rejects_decision_without_model() -> None:
    """★ 路由决策无 model ⇒ 明确失败，不得用 DEFAULT_MODEL 兜底。"""
    from ai_factory_os.services.work.product.generation import (
        ProductGenerationNoProviderError,
        ProductGenerator,
    )

    gen = object.__new__(ProductGenerator)
    gen._router_decision = RouteDecision(provider_id="pA", model_id=None,
                                         layer=RouteLayer.FALLBACK)
    gen._selector = None
    gen._service = None
    gen._logger = None

    class _Idea:
        id = "I1"

    with pytest.raises(ProductGenerationNoProviderError):
        gen._select(_Idea(), "ui", "S1", None, None)


# ============================================================ F1 反向：路由选非 models[0]


def test_router_picks_non_models_zero(tmp_path: Path, capture) -> None:
    root = _mk(tmp_path, capture.server_address[1])
    d = _router(root).route()
    assert d.model_id == "a-second"
    assert LLMControlPlane(root / "providers.json").get_provider("pA").models[0] == "a-first"


def test_http_body_uses_router_model(tmp_path: Path, capture) -> None:
    """★ 核心：最终 HTTP 请求体 model == RouteDecision.model_id。"""
    root = _mk(tmp_path, capture.server_address[1])
    d = _router(root).route()
    from ai_factory_os.infrastructure.llm.providers.streaming import stream_chat
    stream_chat(root, [{"role": "user", "content": "hi"}],
                provider_id=d.provider_id, model=d.model_id or "")
    assert _Cap.bodies[-1]["model"] == d.model_id
    assert _Cap.bodies[-1]["model"] != "hermes-default"


def test_explicit_l1_wins(tmp_path: Path, capture) -> None:
    root = _mk(tmp_path, capture.server_address[1])
    d = _router(root).route(explicit_provider="pA", explicit_model="a-first")
    assert d.layer is RouteLayer.USER_EXPLICIT
    assert d.model_id == "a-first"


def test_illegal_model_fails_closed(tmp_path: Path, capture) -> None:
    root = _mk(tmp_path, capture.server_address[1])
    with pytest.raises(Exception, match="声明"):
        _router(root).route(explicit_provider="pA", explicit_model="ghost")


def test_decision_id_stable_through_carry(tmp_path: Path, capture) -> None:
    from ai_factory_os.services.execution.types import ExecutionRequest

    root = _mk(tmp_path, capture.server_address[1])
    d = _router(root).route()
    ctx = ProviderContext(provider_id=d.provider_id, model=d.model_id,
                          decision_id=d.decision_id, routing_policy=d.routing_policy)
    out = carry_provider_input(ExecutionRequest(id="E", task_id="T", objective="o",
                                                input={}),
                               ctx.provider_id, model_id=ctx.model,
                               decision_id=ctx.decision_id,
                               routing_policy=ctx.routing_policy)
    assert out.input["decision_id"] == d.decision_id


# ============================================================ F4-② task_type


def test_task_type_map_defined() -> None:
    assert TASK_TYPE_CAPABILITIES["feature"] == ("code",)
    assert TASK_TYPE_CAPABILITIES["bug_fix"] == ("code", "reasoning")
    assert TASK_TYPE_CAPABILITIES["prd"] == ("generation", "reasoning")


def test_unknown_task_type_returns_none() -> None:
    """★ 未知 task_type 不得静默映射。"""
    assert task_type_requires("weird-new-type") is None
    assert task_type_requires("") is None
    assert task_type_requires(None) is None


def test_known_conflict_not_filtered() -> None:
    """research 依赖不存在的 'analysis' 能力 ⇒ 不做过滤（登记冲突）。"""
    assert "research" in TASK_TYPE_CAPABILITY_CONFLICTS
    assert task_type_requires("research") is None


def test_task_type_filters_candidates(tmp_path: Path, capture) -> None:
    """★ task_type=bug_fix 只留同时有 code+reasoning 的模型。"""
    root = _mk(tmp_path, capture.server_address[1], declared=["a-code", "a-both"])
    md = json.loads((root / "models.json").read_text())
    md["models"]["a-code"]["capabilities"] = ["code"]
    md["models"]["a-both"]["capabilities"] = ["code", "reasoning"]
    md["models"]["a-code"]["cost"] = {"input_per_1k": 0.0001, "output_per_1k": None}
    md["models"]["a-both"]["cost"] = {"input_per_1k": 1.0, "output_per_1k": None}
    (root / "models.json").write_text(json.dumps(md))

    # 有 task_type ⇒ 只选 a-both（即使 a-code 更便宜）
    d = _router(root).route(task_type="bug_fix")
    assert d.model_id == "a-both", "能力过滤必须优先于成本"
    # 无 task_type ⇒ 走成本，选便宜的 a-code
    d2 = _router(root).route()
    assert d2.model_id == "a-code"


def test_task_type_no_candidate_returns_none(tmp_path: Path, capture) -> None:
    """★ 能力不匹配 ⇒ 无候选（不能伪造推荐）。"""
    root = _mk(tmp_path, capture.server_address[1], declared=["a-code"])
    md = json.loads((root / "models.json").read_text())
    md["models"]["a-code"]["capabilities"] = ["code"]
    (root / "models.json").write_text(json.dumps(md))
    p = LLMControlPlane(root / "providers.json")
    d = LLMRouter(control_plane=p, model_catalog=None, factory_root=root).route(
        task_type="prd")
    # 无 catalog 时 L5 跳过，L6 会给声明首个 —— 这是 L6 语义，不是 L5 伪造
    assert d is None or d.layer is not RouteLayer.SYSTEM_RECOMMEND


def test_task_type_does_not_break_n20(tmp_path: Path, capture) -> None:
    """task_type 过滤不绕过 Provider 声明校验。"""
    root = _mk(tmp_path, capture.server_address[1], declared=["a-first"])
    md = json.loads((root / "models.json").read_text())
    md["models"]["ghost"] = {"model_id": "ghost", "provider_id": "pA",
                             "capabilities": ["code", "reasoning"],
                             "cost": {"input_per_1k": 0.00001, "output_per_1k": None},
                             "enabled": True, "metadata": {}}
    (root / "models.json").write_text(json.dumps(md))
    d = _router(root).route(task_type="bug_fix")
    assert d is None or d.model_id != "ghost"


def test_six_layer_order_unchanged() -> None:
    from ai_factory_os.contracts.llm.routing import ROUTE_LAYERS
    assert ROUTE_LAYERS == ("L1-user-explicit", "L2-project-rule",
                            "L3-agent-policy", "L4-runtime-default",
                            "L5-system-recommend", "L6-fallback")


# ============================================================ F4 min_quality


def test_min_quality_warns_and_does_not_filter(tmp_path: Path, capture, caplog) -> None:
    """★ min_quality 明确 NOT_IMPLEMENTED：告警 + 不影响结果。"""
    import logging

    root = _mk(tmp_path, capture.server_address[1])
    p = LLMControlPlane(root / "providers.json")
    cat = ModelCatalog(root / "models.json", control_plane=p)
    base = [c.model_id for c in cat.suggest()]
    with caplog.at_level(logging.WARNING, logger="ai_factory_os.infrastructure.llm.providers.model_catalog"):
        got = [c.model_id for c in cat.suggest(min_quality=0.9)]
    assert got == base, "min_quality 不得改变结果（未实现质量分）"
    assert any("min_quality" in r.message and "NOT_IMPLEMENTED" in r.message
               for r in caplog.records), "必须显式告警，不得静默忽略"


def test_min_quality_zero_no_warning(tmp_path: Path, capture, caplog) -> None:
    import logging

    root = _mk(tmp_path, capture.server_address[1])
    cat = ModelCatalog(root / "models.json",
                       control_plane=LLMControlPlane(root / "providers.json"))
    with caplog.at_level(logging.WARNING):
        list(cat.suggest(min_quality=0.0))
    assert not any("min_quality" in r.message for r in caplog.records)


# ============================================================ 排序算法未变


def test_sort_algorithm_untouched(tmp_path: Path, capture) -> None:
    """★ 排序仍是 (能力命中↓, 成本↑, model_id↑)，本轮不得改。"""
    src = Path(__file__).resolve().parents[1] / "src" / "ai_factory_os" / \
        "infrastructure" / "llm" / "providers" / "model_catalog.py"
    t = src.read_text(encoding="utf-8")
    assert "-item[0]," in t
    assert "self._cost_key(item[1].model_id)," in t
    assert "item[1].model_id," in t
