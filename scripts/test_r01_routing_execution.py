"""R-01：路由决策 → Runtime 执行一致性（请求捕获级验证）。

## 核心铁律

    LLMRouter.route() 是唯一生产路由决策权威。
    Runtime / Adapter / 子进程**不得**再用 models[0] 独立选模型。

## 本文件的验证方式

    ★ 不只断言 `route()` 的返回值 —— 而是**捕获最终发出的 HTTP 请求体**，
      证明 `"model"` 字段确实等于路由决策的 `model_id`。
      这是"路由结论真的被执行了"的唯一硬证据。

## 契约

    RouteDecision（contracts/llm/routing.py，纯 dataclass）:
      provider_id / model_id / layer / reason / fallback_from / cost_estimate_usd
      / routing_policy / decision_id / fallback_detail
    · decision_id 创建时生成一次，转兼容视图不重生
    · fallback_from 只记**路由层级降级**，不记执行期失败
    · fallback_detail 无结构化信息时留空，不编造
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
    new_decision_id,
)
from ai_factory_os.infrastructure.llm.providers.control_plane import LLMControlPlane
from ai_factory_os.infrastructure.llm.providers.model_catalog import ModelCatalog
from ai_factory_os.infrastructure.llm.providers.router import LLMRouter


class _Capture(BaseHTTPRequestHandler):
    """捕获真实请求体的 HTTP 桩 —— 用来证明最终 model 是什么。"""

    bodies: ClassVar[list[dict]] = []

    def log_message(self, *a):
        pass

    def do_POST(self):
        n = int(self.headers.get("Content-Length") or 0)
        body = json.loads(self.rfile.read(n) or b"{}")
        type(self).bodies.append(body)
        raw = json.dumps({
            "id": "x", "object": "chat.completion",
            "choices": [{"index": 0, "finish_reason": "stop",
                         "message": {"role": "assistant", "content": "PONG"}}],
            "usage": {"prompt_tokens": 1, "completion_tokens": 1, "total_tokens": 2},
        }).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)


@pytest.fixture()
def capture():
    srv = HTTPServer(("127.0.0.1", 0), _Capture)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    _Capture.bodies = []
    yield srv
    srv.shutdown()


def _root(tmp_path: Path, port: int, *, models=("m-first", "m-second"),
          declared=None) -> Path:
    r = tmp_path / "root"
    r.mkdir(parents=True)
    (r / ".env").write_text("K=sk-test\n", encoding="utf-8")
    decl = list(declared if declared is not None else models)
    (r / "providers.json").write_text(json.dumps({
        "version": 1,
        "providers": {"p1": {"id": "p1", "enabled": True, "models": decl,
                             "base_url": f"http://127.0.0.1:{port}/v1/chat/completions",
                             "api_key_ref": "env:K", "metadata": {}}},
        "fallback_chain": ["p1"],
    }, ensure_ascii=False), encoding="utf-8")
    md = {m: {"model_id": m, "provider_id": "p1", "capabilities": ["chat"],
              "context_window": 8192, "enabled": True, "metadata": {}} for m in models}
    (r / "models.json").write_text(json.dumps({"version": 1, "models": md}),
                                   encoding="utf-8")
    return r


def _router(root: Path) -> LLMRouter:
    plane = LLMControlPlane(root / "providers.json")
    cat = ModelCatalog(root / "models.json", control_plane=plane)
    return LLMRouter(control_plane=plane, model_catalog=cat)


# ============================================================ 契约


def test_contract_is_pure_dataclass() -> None:
    """★ Core 契约不得 import pydantic / 实现类（只查 import 语句，跳过说明文字）。"""
    import ast

    src = Path(__file__).resolve().parents[1] / "src" / "ai_factory_os" / \
        "contracts" / "llm" / "routing.py"
    tree = ast.parse(src.read_text(encoding="utf-8"))
    imported: list[str] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            imported += [a.name for a in node.names]
        elif isinstance(node, ast.ImportFrom) and node.module:
            imported.append(node.module)
    for bad in ("pydantic", "ai_factory_os.infrastructure", "model_catalog"):
        assert not any(bad in m for m in imported), \
            f"契约层 import 了实现依赖: {bad}（全部: {imported}）"


def test_decision_fields_present(tmp_path: Path, capture) -> None:
    root = _root(tmp_path, capture.server_address[1])
    d = _router(root).route()
    assert isinstance(d, RouteDecision)
    for f in ("provider_id", "model_id", "layer", "reason", "fallback_from",
              "routing_policy", "decision_id", "fallback_detail"):
        assert hasattr(d, f), f"缺字段 {f}"
    assert d.decision_id.startswith("RTD-")
    assert d.routing_policy  # 必须非空且对应真实策略


def test_decision_id_stable_across_views(tmp_path: Path, capture) -> None:
    """★ decision_id 创建时生成一次，转兼容视图/序列化都不重生。"""
    root = _root(tmp_path, capture.server_address[1])
    d = _router(root).route()
    ids = {d.decision_id}
    for _ in range(3):
        d.to_model_choice()
        d.to_dict()
        ids.add(d.decision_id)
    assert len(ids) == 1


def test_new_decision_gets_new_id(tmp_path: Path, capture) -> None:
    root = _root(tmp_path, capture.server_address[1])
    r = _router(root)
    assert r.route().decision_id != r.route().decision_id


def test_new_decision_id_format() -> None:
    a, b = new_decision_id(), new_decision_id()
    assert a.startswith("RTD-") and len(a) == 14
    assert a != b


def test_to_model_choice_compat(tmp_path: Path, capture) -> None:
    """旧 ModelChoice 五字段必须全部映射得到。"""
    root = _root(tmp_path, capture.server_address[1])
    v = _router(root).route().to_model_choice()
    for k in ("model_id", "provider_id", "score", "reasons", "source"):
        assert k in v, f"兼容视图缺 {k}"


def test_fallback_detail_empty_when_l1_hits(tmp_path: Path, capture) -> None:
    """★ L1 直接命中 ⇒ 没降级 ⇒ fallback_detail 必须为空（不编造）。"""
    root = _root(tmp_path, capture.server_address[1])
    d = _router(root).route(explicit_provider="p1", explicit_model="m-second")
    assert d.layer is RouteLayer.USER_EXPLICIT
    assert d.fallback_from == ()
    assert d.fallback_detail == ()


def test_fallback_detail_present_when_l5(tmp_path: Path, capture) -> None:
    """落到 L5 时，前面未命中的层要被如实记录。"""
    root = _root(tmp_path, capture.server_address[1])
    d = _router(root).route()
    assert d.fallback_from, "跨层降级必须记录来源层"
    assert d.fallback_detail, "有降级就该有明细"
    assert all("layer" in x and "outcome" in x for x in d.fallback_detail)


def test_todict_serializable(tmp_path: Path, capture) -> None:
    root = _root(tmp_path, capture.server_address[1])
    blob = json.dumps(_router(root).route().to_dict(), ensure_ascii=False)
    assert "RTD-" in blob


# ============================================================ 请求捕获（核心）


def test_runtime_uses_router_selected_model_a(tmp_path: Path, capture) -> None:
    """★ 场景 A：Router 选 m-second，**真实请求体**必须是 m-second。"""
    root = _root(tmp_path, capture.server_address[1])
    d = _router(root).route(explicit_provider="p1", explicit_model="m-second")
    assert d.model_id == "m-second"

    from ai_factory_os.infrastructure.llm.providers.streaming import stream_chat
    res = stream_chat(root, [{"role": "user", "content": "hi"}],
                      provider_id=d.provider_id, model=d.model_id or "")
    assert _Capture.bodies, "没有发出请求"
    assert _Capture.bodies[-1]["model"] == "m-second", "★ 实际请求没跟随路由"
    assert res.get("model") == "m-second"


def test_runtime_uses_router_selected_model_b(tmp_path: Path, capture) -> None:
    """★ 场景 B：Router 选 m-first（models[0] 恰好也是它），仍要走决策。"""
    root = _root(tmp_path, capture.server_address[1])
    d = _router(root).route(explicit_provider="p1", explicit_model="m-first")
    from ai_factory_os.infrastructure.llm.providers.streaming import stream_chat
    stream_chat(root, [{"role": "user", "content": "hi"}],
                provider_id=d.provider_id, model=d.model_id or "")
    assert _Capture.bodies[-1]["model"] == "m-first"


def test_default_route_model_not_models_zero(tmp_path: Path, capture) -> None:
    """★ 关键反例：决策 model 若非 models[0]，执行不得回落到 models[0]。

    构造：models[0] 是 m-first，但 catalog 里 m-second 成本更低 ⇒ L4 选 m-second。
    """
    root = _root(tmp_path, capture.server_address[1],
                 models=("m-first", "m-second"), declared=("m-first", "m-second"))
    md = json.loads((root / "models.json").read_text())
    md["models"]["m-first"]["cost"] = {"input_per_1k": 5.0, "output_per_1k": 5.0}
    md["models"]["m-second"]["cost"] = {"input_per_1k": 0.001, "output_per_1k": 0.001}
    (root / "models.json").write_text(json.dumps(md))

    d = _router(root).route()
    assert d.model_id == "m-second", f"L4 应选便宜的，实际 {d.model_id}"
    assert d.model_id != "m-first", "这正是 R-01 反例的前提"

    from ai_factory_os.infrastructure.llm.providers.streaming import stream_chat
    stream_chat(root, [{"role": "user", "content": "hi"}],
                provider_id=d.provider_id, model=d.model_id or "")
    assert _Capture.bodies[-1]["model"] == "m-second", \
        "★ 执行层又用 models[0] 覆盖了路由决策（R-01 未修复）"


# ============================================================ 失败关闭


def test_undeclared_model_rejected_by_runtime(tmp_path: Path, capture) -> None:
    """★ 场景 C：路由给 Provider 不认的 model ⇒ Runtime 拒绝，不换 models[0]。"""
    root = _root(tmp_path, capture.server_address[1],
                 models=("m-first",), declared=("m-first",))
    from ai_factory_os.infrastructure.llm.providers.streaming import (
        resolve_direct_provider,
    )
    # 强制传一个不在声明集合里的 model
    got = resolve_direct_provider(root, "p1", model_id="m-ghost")
    assert got == {}, "不属于 Provider 的 model 必须被拒绝"


def test_resolve_runtime_config_validates_model(tmp_path: Path, capture) -> None:
    root = _root(tmp_path, capture.server_address[1],
                 models=("m-first",), declared=("m-first",))
    plane = LLMControlPlane(root / "providers.json")
    assert plane.resolve_runtime_config("p1", model_id="m-ghost") is None
    ok = plane.resolve_runtime_config("p1", model_id="m-first")
    assert ok and ok["model"] == "m-first"


def test_resolve_runtime_config_backward_compat(tmp_path: Path, capture) -> None:
    """不传 model_id ⇒ 回落 models[0]（兼容旧调用者）。"""
    root = _root(tmp_path, capture.server_address[1])
    plane = LLMControlPlane(root / "providers.json")
    cfg = plane.resolve_runtime_config("p1")
    assert cfg["model"] == "m-first"


def test_router_rejects_undeclared_explicit_model(tmp_path: Path, capture) -> None:
    root = _root(tmp_path, capture.server_address[1],
                 models=("m-first",), declared=("m-first",))
    with pytest.raises(Exception, match="声明"):
        _router(root).route(explicit_provider="p1", explicit_model="m-ghost")


def test_no_decision_when_nothing_usable(tmp_path: Path) -> None:
    """没有可用 provider ⇒ route() 返回 None（调用方必须明确失败）。"""
    root = _root(tmp_path, 1)
    LLMControlPlane(root / "providers.json").disable("p1")
    assert _router(root).route() is None


# ============================================================ 入口一致性


def test_exec_run_routes_then_uses_decision(tmp_path: Path, capture) -> None:
    """★ exec run 的装配 model 必须等于路由决策 model。"""
    from ai_factory_os.services.execution.kernel import cli as K

    root = _root(tmp_path, capture.server_address[1],
                 models=("m-first", "m-second"), declared=("m-first", "m-second"))
    md = json.loads((root / "models.json").read_text())
    md["models"]["m-first"]["cost"] = {"input_per_1k": 9.0, "output_per_1k": 9.0}
    md["models"]["m-second"]["cost"] = {"input_per_1k": 0.001, "output_per_1k": 0.001}
    (root / "models.json").write_text(json.dumps(md))

    d = K._route_for_execution(root)
    assert d.model_id == "m-second"
    reg = K._provider_registry(root, decision=d)
    prov = reg.get(d.provider_id)
    assert prov is not None
    actual = getattr(prov, "model", None) or getattr(prov, "_model", None)
    assert actual == d.model_id, f"★ 装配 model={actual} ≠ 路由 {d.model_id}"


def test_exec_run_explicit_provider_respected(tmp_path: Path, capture) -> None:
    from ai_factory_os.services.execution.kernel import cli as K

    root = _root(tmp_path, capture.server_address[1])
    d = K._route_for_execution(root, explicit_provider="p1", explicit_model="m-second")
    assert d.provider_id == "p1" and d.model_id == "m-second"


def test_complete_text_uses_router_model(tmp_path: Path, capture) -> None:
    """complete_text 也走统一路由（其配置解析必须与决策一致）。"""
    root = _root(tmp_path, capture.server_address[1])
    plane = LLMControlPlane(root / "providers.json")
    d = LLMRouter(control_plane=plane).route()
    cfg = plane.resolve_runtime_config(d.provider_id, model_id=d.model_id)
    assert cfg and cfg["model"] == d.model_id


def test_hermes_adapter_passes_route_flags(tmp_path: Path) -> None:
    """★ run --plan 子进程：必须用正式 CLI flag 注入，不写进 prompt。"""
    from ai_factory_os.services.execution.runtime.adapters.hermes import (
        HermesRuntimeAdapter,
    )
    from ai_factory_os.services.execution.types import ExecutionRequest

    ad = HermesRuntimeAdapter()
    req = ExecutionRequest(id="EXR-1", task_id="T1", objective="x",
                           input={"provider_id": "p1", "model_id": "m-second"})
    pid, mid = ad._route_hint(req)
    assert (pid, mid) == ("p1", "m-second")


def test_hermes_route_hint_missing_is_empty(tmp_path: Path) -> None:
    from ai_factory_os.services.execution.runtime.adapters.hermes import (
        HermesRuntimeAdapter,
    )
    from ai_factory_os.services.execution.types import ExecutionRequest

    ad = HermesRuntimeAdapter()
    req = ExecutionRequest(id="EXR-2", task_id="T1", objective="x", input={})
    assert ad._route_hint(req) == ("", "")


def test_hermes_cli_supports_flags() -> None:
    """确认注入用的是 hermes 正式支持的 flag（不是自造约定）。"""
    src = Path(__file__).resolve().parents[1] / "src" / "ai_factory_os" / \
        "services" / "execution" / "runtime" / "adapters" / "hermes.py"
    text = src.read_text(encoding="utf-8")
    assert '"--provider"' in text
    assert '"-m"' in text


# ============================================================ select_decision 委托


def test_select_decision_delegates(tmp_path: Path, capture) -> None:
    """★ select_decision 不再是独立决策器，必须与 route() 结论一致。"""
    root = _root(tmp_path, capture.server_address[1])
    plane = LLMControlPlane(root / "providers.json")
    via_select = plane.select_decision()
    via_route = _router(root).route()
    assert via_select.provider_id == via_route.provider_id
    assert via_select.model_id == via_route.model_id
    assert via_select.routing_policy == via_route.routing_policy


def test_select_decision_rejects_bad_explicit(tmp_path: Path, capture) -> None:
    """委托后仍保持原有 ValueError 契约。"""
    from ai_factory_os.contracts.llm.routing import RouteRequest

    root = _root(tmp_path, capture.server_address[1])
    plane = LLMControlPlane(root / "providers.json")
    with pytest.raises(ValueError):
        plane.select_decision(RouteRequest(explicit_provider="ghost"))


def test_two_roots_isolated(tmp_path: Path, capture) -> None:
    """多 root 隔离：各自路由各自的模型。"""
    p1 = capture.server_address[1]
    rx = _root(tmp_path / "x", p1, models=("mx-1",), declared=("mx-1",))
    ry = _root(tmp_path / "y", p1, models=("my-1",), declared=("my-1",))
    assert _router(rx).route().model_id == "mx-1"
    assert _router(ry).route().model_id == "my-1"
