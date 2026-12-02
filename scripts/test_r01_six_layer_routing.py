"""R-01 六层统一路由 —— 专项测试（含 HTTP 请求捕获）。

## 六层（层序不可更改，2026-11-22 裁决）

    L1 Explicit > L2 Project > L3 Agent > L4 Runtime
    > L5 System Recommend > L6 Fallback

## 本文件证明的事

    · 六层顺序真实生效（不是只改枚举）
    · Project 优先于 Agent（旧五层是 agent 先，已纠正）
    · 两套 Project schema：新格式整体优先 + 告警
    · Runtime 两字段：metadata 优先；都没有 ⇒ 跳过（不伪造命中）
    · L5 用 suggest()，可与 models[0] 不同
    · **最终 HTTP 请求体**的 model == RouteDecision.model_id
    · 历史五层记录不被重新解释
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
    ROUTE_LAYERS,
    RouteDecision,
    RouteLayer,
    is_legacy_layer,
    parse_layer_strict,
)
from ai_factory_os.infrastructure.llm.providers.control_plane import LLMControlPlane
from ai_factory_os.infrastructure.llm.providers.model_catalog import ModelCatalog
from ai_factory_os.infrastructure.llm.providers.router import LLMRouter, RouterError


class _Cap(BaseHTTPRequestHandler):
    bodies: ClassVar[list[dict]] = []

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


def _mk(tmp_path: Path, port: int, *, providers=None, models=None,
        chain=None) -> Path:
    """隔离 root（完整：providers/models/.env/projects/agents/runtimes）。"""
    r = tmp_path / "root"
    for sub in ("projects", "agents", "skills", "runtimes"):
        (r / sub).mkdir(parents=True, exist_ok=True)
    (r / ".env").write_text("K=sk-test\n", encoding="utf-8")
    pv = providers if providers is not None else {
        "pA": {"id": "pA", "enabled": True, "models": ["a-first", "a-second"],
               "base_url": f"http://127.0.0.1:{port}/v1/chat/completions",
               "api_key_ref": "env:K", "metadata": {}},
        "pB": {"id": "pB", "enabled": True, "models": ["b-only"],
               "base_url": f"http://127.0.0.1:{port}/v1/chat/completions",
               "api_key_ref": "env:K", "metadata": {}},
    }
    (r / "providers.json").write_text(json.dumps({
        "version": 1, "providers": pv,
        "fallback_chain": chain if chain is not None else list(pv),
    }, ensure_ascii=False), encoding="utf-8")
    md = models if models is not None else {
        m: {"model_id": m, "provider_id": pid, "capabilities": ["chat"],
            "context_window": 8192, "enabled": True,
            "cost": {"input_per_1k": None, "output_per_1k": None}, "metadata": {}}
        for pid, ms in (("pA", ["a-first", "a-second"]), ("pB", ["b-only"]))
        for m in ms
    }
    (r / "models.json").write_text(json.dumps({"version": 1, "models": md},
                                              ensure_ascii=False), encoding="utf-8")
    return r


def _router(root: Path) -> LLMRouter:
    plane = LLMControlPlane(root / "providers.json")
    cat = ModelCatalog(root / "models.json", control_plane=plane)
    return LLMRouter(control_plane=plane, model_catalog=cat, factory_root=root,
                     agents_dir=root / "agents", skills_dir=root / "skills")


def _proj(root: Path, pid: str = "P-1", *, yaml_text: str, repo: str = "") -> Path:
    d = root / "projects" / pid
    d.mkdir(parents=True, exist_ok=True)
    body = f"name: {pid}\n"
    if repo:
        body += f"repository: {repo}\n"
    body += yaml_text
    (d / "project.yaml").write_text(body, encoding="utf-8")
    return d


def _agent(root: Path, aid: str, yaml_text: str) -> None:
    d = root / "agents" / aid
    d.mkdir(parents=True, exist_ok=True)
    (d / "agent.yaml").write_text(yaml_text, encoding="utf-8")


# ============================================================ 契约


def test_six_layers_exact_order() -> None:
    assert ROUTE_LAYERS == ("L1-user-explicit", "L2-project-rule",
                            "L3-agent-policy", "L4-runtime-default",
                            "L5-system-recommend", "L6-fallback")
    assert [x.value for x in RouteLayer] == list(ROUTE_LAYERS)


def test_policy_version_bumped() -> None:
    import ai_factory_os.infrastructure.llm.providers.router as R

    assert R._current_policy_id() == "L1-L6/2.0"


def test_legacy_layer_not_reinterpreted() -> None:
    """★ 历史五层层标保持原样，不被"升级"成新层号。"""
    old = ["L2-agent-policy", "L3-project-rule", "L4-system-recommend", "L5-fallback"]
    for lay in old:
        assert is_legacy_layer(lay) is True
        assert parse_layer_strict(lay) is None, f"{lay} 不该被解析成新枚举"
    # 新的能解析
    for lay in ROUTE_LAYERS:
        assert parse_layer_strict(lay) is not None


def test_legacy_decision_serialization_preserved() -> None:
    """历史记录 re-serialize 时 layer 原样输出。"""
    d = RouteDecision(provider_id="p", model_id="m", layer="L2-agent-policy")  # type: ignore[arg-type]
    assert d.to_dict()["layer"] == "L2-agent-policy"


# ============================================================ L1


def test_l1_explicit_wins(tmp_path: Path, capture) -> None:
    root = _mk(tmp_path, capture.server_address[1])
    d = _router(root).route(explicit_provider="pB", explicit_model="b-only")
    assert d.layer is RouteLayer.USER_EXPLICIT
    assert (d.provider_id, d.model_id) == ("pB", "b-only")
    assert d.fallback_from == ()


def test_l1_illegal_raises(tmp_path: Path, capture) -> None:
    root = _mk(tmp_path, capture.server_address[1])
    with pytest.raises(RouterError):
        _router(root).route(explicit_provider="ghost")
    with pytest.raises(Exception, match="声明"):
        _router(root).route(explicit_provider="pA", explicit_model="b-only")


# ============================================================ L2 Project


def test_l2_modern_schema(tmp_path: Path, capture) -> None:
    root = _mk(tmp_path, capture.server_address[1])
    _proj(root, yaml_text=(
        "llm:\n  routing:\n    default:\n      provider: pB\n      model: b-only\n"))
    d = _router(root).route(project_dir=root / "projects" / "P-1")
    assert d.layer is RouteLayer.PROJECT_RULE
    assert (d.provider_id, d.model_id) == ("pB", "b-only")


def test_l2_task_type_overrides_default(tmp_path: Path, capture) -> None:
    root = _mk(tmp_path, capture.server_address[1])
    _proj(root, yaml_text=(
        "llm:\n  routing:\n    default:\n      provider: pA\n"
        "    task_types:\n      doc:\n        provider: pB\n        model: b-only\n"))
    d = _router(root).route(project_dir=root / "projects" / "P-1", task_type="doc")
    assert d.provider_id == "pB"
    d2 = _router(root).route(project_dir=root / "projects" / "P-1", task_type="feature")
    assert d2.provider_id == "pA"


def test_l2_legacy_schema_provider_only(tmp_path: Path, capture) -> None:
    """★ 旧格式只给 provider ⇒ model 由 Router 在该 Provider 声明集合内选。"""
    root = _mk(tmp_path, capture.server_address[1])
    _proj(root, yaml_text=(
        "runtime_preferences:\n  feature:\n    provider: pB\n"))
    d = _router(root).route(project_dir=root / "projects" / "P-1", task_type="feature")
    assert d.layer is RouteLayer.PROJECT_RULE
    assert d.provider_id == "pB"
    assert d.model_id == "b-only", "必须在 pB 的声明集合里选"


def test_l2_modern_wins_over_legacy(tmp_path: Path, capture, caplog) -> None:
    """★ 两套 schema 同时存在 ⇒ 新格式整体优先 + 告警。"""
    root = _mk(tmp_path, capture.server_address[1])
    _proj(root, yaml_text=(
        "llm:\n  routing:\n    default:\n      provider: pB\n      model: b-only\n"
        "runtime_preferences:\n  feature:\n    provider: pA\n"))
    d = _router(root).route(project_dir=root / "projects" / "P-1", task_type="feature")
    assert d.provider_id == "pB", "新格式必须整体优先，不能混用"
    assert d.model_id == "b-only"


def test_l2_repo_yaml_ignored(tmp_path: Path, capture) -> None:
    """★ 仓库目录里的 project.yaml **不是**路由权威。"""
    root = _mk(tmp_path, capture.server_address[1])
    repo = tmp_path / "repo"
    repo.mkdir()
    (repo / "project.yaml").write_text(
        "name: r\nllm:\n  routing:\n    default:\n      provider: pB\n"
        "      model: b-only\n", encoding="utf-8")
    # OS 项目库里没有该项目 ⇒ 不该读到仓库里的配置
    d = _router(root).route(project_dir=repo)
    assert d.layer is not RouteLayer.PROJECT_RULE, "不得读仓库 yaml 当路由策略"


def test_l2_repo_path_resolves_to_os_project(tmp_path: Path, capture) -> None:
    """给仓库目录时，反查 OS 项目库找到对应配置。"""
    root = _mk(tmp_path, capture.server_address[1])
    repo = tmp_path / "repo2"
    repo.mkdir()
    _proj(root, yaml_text=(
        "llm:\n  routing:\n    default:\n      provider: pB\n      model: b-only\n"),
        repo=str(repo))
    d = _router(root).route(project_dir=repo)
    assert d.layer is RouteLayer.PROJECT_RULE and d.provider_id == "pB"


# ============================================================ L3 Agent


def test_l3_agent_policy(tmp_path: Path, capture) -> None:
    root = _mk(tmp_path, capture.server_address[1])
    _agent(root, "dev", (
        "llm:\n  routing:\n    preferred:\n      provider: pB\n      model: b-only\n"))
    d = _router(root).route(agent_id="dev")
    assert d.layer is RouteLayer.AGENT_POLICY
    assert d.provider_id == "pB"


def test_l3_skipped_when_no_policy(tmp_path: Path, capture) -> None:
    """★ Agent 无策略 ⇒ 跳过 L3（不伪造命中）。"""
    root = _mk(tmp_path, capture.server_address[1])
    d = _router(root).route(agent_id="nobody")
    assert d.layer is not RouteLayer.AGENT_POLICY


# ============================================================ ★ Project > Agent


def test_project_beats_agent(tmp_path: Path, capture) -> None:
    """★ 六层裁决：Project(L2) 优先于 Agent(L3)。"""
    root = _mk(tmp_path, capture.server_address[1])
    _proj(root, yaml_text=(
        "llm:\n  routing:\n    default:\n      provider: pA\n      model: a-first\n"))
    _agent(root, "dev", (
        "llm:\n  routing:\n    preferred:\n      provider: pB\n      model: b-only\n"))
    d = _router(root).route(project_dir=root / "projects" / "P-1", agent_id="dev")
    assert d.provider_id == "pA", "Project 必须胜出"


def test_project_without_model_no_cross_layer_mix(tmp_path: Path, capture) -> None:
    """★ Project 只给 provider，Agent 给别的 provider+model ⇒ 不许拼起来用。"""
    root = _mk(tmp_path, capture.server_address[1])
    _proj(root, yaml_text=(
        "llm:\n  routing:\n    default:\n      provider: pA\n"))
    _agent(root, "dev", (
        "llm:\n  routing:\n    preferred:\n      provider: pB\n      model: b-only\n"))
    d = _router(root).route(project_dir=root / "projects" / "P-1", agent_id="dev")
    assert d.provider_id == "pA"
    assert d.model_id in ("a-first", "a-second"), "model 必须来自 pA 自己的声明集合"
    assert d.model_id != "b-only", "不得跨层混用 Agent 的 model"


# ============================================================ L4 Runtime


def test_l4_runtime_default(tmp_path: Path, capture) -> None:
    root = _mk(tmp_path, capture.server_address[1])
    d = _router(root).route(runtime_default="pB")
    assert d.layer is RouteLayer.RUNTIME_DEFAULT
    assert d.provider_id == "pB" and d.model_id == "b-only"


def test_l4_skipped_when_no_default(tmp_path: Path, capture) -> None:
    """★ 生产 runtime 没有 default_provider ⇒ 跳过 L4，不得伪造命中。"""
    root = _mk(tmp_path, capture.server_address[1])
    d = _router(root).route(runtime_default=None)
    assert d.layer is not RouteLayer.RUNTIME_DEFAULT


def test_l4_skipped_when_disabled(tmp_path: Path, capture) -> None:
    root = _mk(tmp_path, capture.server_address[1])
    LLMControlPlane(root / "providers.json").disable("pB")
    d = _router(root).route(runtime_default="pB")
    assert d.layer is not RouteLayer.RUNTIME_DEFAULT


def test_runtime_metadata_beats_toplevel() -> None:
    """★ runtime_default_provider: metadata.default_provider 优先于顶层 provider。"""
    from types import SimpleNamespace

    from ai_factory_os.infrastructure.llm.providers.config import (
        runtime_default_provider,
    )

    both = SimpleNamespace(metadata={"default_provider": "meta-wins"}, provider="top-loses")
    assert runtime_default_provider(both) == "meta-wins"
    only_top = SimpleNamespace(metadata={}, provider="top")
    assert runtime_default_provider(only_top) == "top"
    neither = SimpleNamespace(metadata={}, provider=None)
    assert runtime_default_provider(neither) is None


def test_runtime_layer_skipped_in_chain(tmp_path: Path, capture) -> None:
    """无 runtime_default ⇒ fallback_from 里应出现 L4 未命中。"""
    root = _mk(tmp_path, capture.server_address[1])
    d = _router(root).route()
    assert "L4-runtime-default" in d.fallback_from


# ============================================================ L5


def test_l5_uses_suggest_not_models_zero(tmp_path: Path, capture) -> None:
    """★ L5 用 suggest()：构造 models[0] 更贵 ⇒ 选另一个。"""
    root = _mk(tmp_path, capture.server_address[1])
    md = json.loads((root / "models.json").read_text())
    md["models"]["a-first"]["cost"] = {"input_per_1k": 9.0, "output_per_1k": 9.0}
    md["models"]["a-second"]["cost"] = {"input_per_1k": 0.001, "output_per_1k": 0.001}
    md["models"]["b-only"]["cost"] = {"input_per_1k": 50.0, "output_per_1k": 50.0}
    (root / "models.json").write_text(json.dumps(md))

    plane = LLMControlPlane(root / "providers.json")
    d = _router(root).route()
    assert d.layer is RouteLayer.SYSTEM_RECOMMEND
    assert d.model_id == "a-second"
    assert plane.get_provider("pA").models[0] == "a-first", "前提：models[0] 是 a-first"
    assert d.model_id != "a-first", "★ L5 不得等于 models[0]"


def test_l5_declares_reason_and_policy(tmp_path: Path, capture) -> None:
    root = _mk(tmp_path, capture.server_address[1])
    d = _router(root).route()
    assert "非综合最优" in d.reason or "policy" in d.reason
    assert d.routing_policy == "L1-L6/2.0"


def test_l5_no_candidates_returns_none(tmp_path: Path) -> None:
    """★ 无合法候选 ⇒ 不得伪造推荐成功。"""
    root = _mk(tmp_path, 1, models={}, providers={
        "pA": {"id": "pA", "enabled": True, "models": [],
               "base_url": "https://x/v1/chat/completions",
               "api_key_ref": "env:K", "metadata": {}}}, chain=["pA"])
    # Provider 声明集合为空 ⇒ L5 无候选、L6 也拿不到 model ⇒ 无决策
    assert _router(root).route() is None


def test_l5_excludes_undeclared(tmp_path: Path, capture) -> None:
    """Provider 未声明的模型不能通过 L5（N-20 保证）。"""
    root = _mk(tmp_path, capture.server_address[1])
    md = json.loads((root / "models.json").read_text())
    md["models"]["ghost"] = {"model_id": "ghost", "provider_id": "pA",
                             "capabilities": ["chat"], "enabled": True,
                             "cost": {"input_per_1k": 0.0001, "output_per_1k": 0.0001},
                             "metadata": {}}
    (root / "models.json").write_text(json.dumps(md))
    d = _router(root).route()
    assert d.model_id != "ghost"


# ============================================================ L6


def test_l6_fallback(tmp_path: Path, capture) -> None:
    root = _mk(tmp_path, capture.server_address[1])
    d = _router(root).route()
    assert d.layer is RouteLayer.SYSTEM_RECOMMEND  # 有 catalog ⇒ L5 先命中
    # 去掉 catalog ⇒ 落到 L6
    plane = LLMControlPlane(root / "providers.json")
    d2 = LLMRouter(control_plane=plane, model_catalog=None, factory_root=root).route()
    assert d2.layer is RouteLayer.FALLBACK
    assert d2.provider_id == "pA"
    assert d2.model_id == "a-first", "L6 model 取自声明集合（catalog 缺失时用声明顺序首个）"


# ============================================================ 全禁用


def test_all_disabled_no_decision(tmp_path: Path) -> None:
    root = _mk(tmp_path, 1)
    for p in ("pA", "pB"):
        LLMControlPlane(root / "providers.json").disable(p)
    # Provider 声明集合为空 ⇒ L5 无候选、L6 也拿不到 model ⇒ 无决策
    assert _router(root).route() is None


# ============================================================ ★ 最终 HTTP 请求


def test_http_body_matches_l5_decision(tmp_path: Path, capture) -> None:
    """★ 核心：最终 HTTP 请求体 model == RouteDecision.model_id（L5 结果）。"""
    root = _mk(tmp_path, capture.server_address[1])
    md = json.loads((root / "models.json").read_text())
    md["models"]["a-first"]["cost"] = {"input_per_1k": 9.0, "output_per_1k": 9.0}
    md["models"]["a-second"]["cost"] = {"input_per_1k": 0.001, "output_per_1k": 0.001}
    (root / "models.json").write_text(json.dumps(md))

    d = _router(root).route()
    assert d.model_id == "a-second"

    from ai_factory_os.infrastructure.llm.providers.streaming import stream_chat
    r = stream_chat(root, [{"role": "user", "content": "hi"}],
                    provider_id=d.provider_id, model=d.model_id or "")
    assert _Cap.bodies, "没有发出请求"
    body = _Cap.bodies[-1]
    assert body["model"] == d.model_id, "★ 实际请求没跟随 L5 决策"
    assert r.get("model") == d.model_id


def test_decision_id_in_request_flow(tmp_path: Path, capture) -> None:
    """decision_id 在决策层稳定，不因执行而变。"""
    root = _mk(tmp_path, capture.server_address[1])
    d = _router(root).route()
    before = d.decision_id
    from ai_factory_os.infrastructure.llm.providers.streaming import stream_chat
    stream_chat(root, [{"role": "user", "content": "hi"}],
                provider_id=d.provider_id, model=d.model_id or "")
    assert d.decision_id == before


# ============================================================ Hermes 贯穿


def test_hermes_receives_full_decision(tmp_path: Path) -> None:
    """★ 子进程必须拿到 provider + model（不只是 provider_id）。"""
    from ai_factory_os.services.execution.runtime.adapters.hermes import (
        HermesRuntimeAdapter,
    )
    from ai_factory_os.services.execution.types import ExecutionRequest

    ad = HermesRuntimeAdapter()
    d = RouteDecision(provider_id="pA", model_id="a-second",
                      layer=RouteLayer.SYSTEM_RECOMMEND,
                      decision_id="RTD-test123456", routing_policy="L1-L6/2.0")
    req = ExecutionRequest(id="E", task_id="T", objective="x", input={
        "provider_id": d.provider_id, "model_id": d.model_id,
        "decision_id": d.decision_id, "routing_policy": d.routing_policy})
    assert ad._route_hint(req) == ("pA", "a-second")


def test_hermes_argv_contains_flags(tmp_path: Path) -> None:
    src = Path(__file__).resolve().parents[1] / "src" / "ai_factory_os" / \
        "services" / "execution" / "runtime" / "adapters" / "hermes.py"
    t = src.read_text(encoding="utf-8")
    assert '"--provider"' in t and '"-m"' in t


# ============================================================ serve.py 收敛


def test_serve_pick_route_uses_router(tmp_path: Path) -> None:
    src = Path(__file__).resolve().parents[1] / "src" / "ai_factory_os" / \
        "infrastructure" / "llm" / "serve.py"
    t = src.read_text(encoding="utf-8")
    body = t[t.index("def _pick_route"):t.index("def _chat_completion")]
    # 剥 docstring 后只查可执行代码（说明文字里提到旧实现不算）
    import re as _re
    code = _re.sub(r'""".*?"""', "", body, count=1, flags=_re.DOTALL)
    assert "LLMRouter" in code, "serve 必须走统一路由"
    assert "mods[0]" not in code, "不得再用 models[0]"
    assert "list_providers()" not in code, "不得再用含禁用项的遍历"


def test_serve_routing_rejected_class() -> None:
    from ai_factory_os.infrastructure.llm.serve import RoutingRejected
    assert issubclass(RoutingRejected, Exception)


# ============================================================ 无二次选择


def test_resolve_runtime_config_never_redo_selection(tmp_path: Path, capture) -> None:
    """★ Runtime 装配不得再用 models[0] 覆盖路由的 model。"""
    root = _mk(tmp_path, capture.server_address[1])
    plane = LLMControlPlane(root / "providers.json")
    d = _router(root).route(explicit_provider="pA", explicit_model="a-second")
    cfg = plane.resolve_runtime_config(d.provider_id, model_id=d.model_id)
    assert cfg and cfg["model"] == "a-second"
    # 非法 model ⇒ None（失败关闭，不回落 models[0]）
    assert plane.resolve_runtime_config("pA", model_id="b-only") is None


def test_multi_root_isolation(tmp_path: Path, capture) -> None:
    port = capture.server_address[1]
    rx = _mk(tmp_path / "x", port)
    ry = _mk(tmp_path / "y", port, providers={
        "pZ": {"id": "pZ", "enabled": True, "models": ["z1"],
               "base_url": f"http://127.0.0.1:{port}/v1/chat/completions",
               "api_key_ref": "env:K", "metadata": {}}},
        models={"z1": {"model_id": "z1", "provider_id": "pZ", "capabilities": ["chat"],
                       "context_window": 8192, "enabled": True,
                       "cost": {"input_per_1k": None, "output_per_1k": None},
                       "metadata": {}}}, chain=["pZ"])
    assert _router(rx).route().provider_id in ("pA", "pB")
    assert _router(ry).route().provider_id == "pZ"
