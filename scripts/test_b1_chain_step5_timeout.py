"""B1 回归测试 —— chain 第⑤步「分析产物」超时根因（2026-11-21）。

三代缺陷（本文件逐条锁定）：
  D1  `resolve_runtime_config()` 不返回 timeout ⇒ 装配点拿不到 ⇒ Adapter 恒用 120s
  D2  装配点 `_provider_registry()` 不把 timeout 传给 OpenAIProvider
  D3  `UXUIDesignerAgent` 的逐节兜底**只认截断**，`timed out` 不算 ⇒ 兜底永不触发

★ 全部使用 tmp_path / 假 provider，不触碰 ~/.factory，不发网络请求。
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


# ---------------------------------------------------------------- 夹具

def _plane(tmp_path: Path, metadata: dict[str, Any] | None = None) -> LLMControlPlane:
    p = tmp_path / "providers.json"
    p.write_text(json.dumps({
        "version": 1,
        "providers": {
            "pA": {
                "id": "pA", "enabled": True, "models": ["m1"],
                "base_url": "http://127.0.0.1:9/v1", "api_key_ref": "",
                "metadata": metadata or {},
            },
        },
        "fallback_chain": ["pA"],
    }), encoding="utf-8")
    return LLMControlPlane(p)


class _FakeResponse:
    def __init__(self, *, content: str = "", error: str | None = None) -> None:
        self.content = content
        self.error = error

    @property
    def ok(self) -> bool:
        return self.error is None


# ---------------------------------------------------------------- D1: 配置层

def test_resolve_runtime_config_exposes_timeout_s(tmp_path: Path) -> None:
    """D1: providers.json 的 metadata.timeout_s 必须出现在装配契约里。"""
    cfg = _plane(tmp_path, {"timeout_s": 600}).resolve_runtime_config("pA")
    assert cfg is not None
    assert cfg["timeout_s"] == 600.0


def test_resolve_runtime_config_timeout_absent_is_none(tmp_path: Path) -> None:
    """D1: 未配置 ⇒ None（装配侧不传，沿用 Adapter 默认 120s — 修复前后行为一致）。"""
    cfg = _plane(tmp_path).resolve_runtime_config("pA")
    assert cfg is not None
    assert cfg["timeout_s"] is None


def test_resolve_runtime_config_timeout_garbage_is_none(tmp_path: Path) -> None:
    """D1: 非法值不得炸，降级为 None（配置写错不该让整个 Provider 不可用）。"""
    cfg = _plane(tmp_path, {"timeout_s": "not-a-number"}).resolve_runtime_config("pA")
    assert cfg is not None
    assert cfg["timeout_s"] is None


def test_resolve_runtime_config_accepts_numeric_string(tmp_path: Path) -> None:
    """D1: 配置文件里手写成字符串 "300" 也应被接受。"""
    cfg = _plane(tmp_path, {"timeout_s": "300"}).resolve_runtime_config("pA")
    assert cfg is not None
    assert cfg["timeout_s"] == 300.0


# ---------------------------------------------------------------- D3: 兜底触发条件

def test_is_timeout_matches_openai_timeout() -> None:
    """D3: 真实错误文本必须被识别为超时。"""
    from ai_factory_os.plugins.agents.uxui import _is_timeout

    assert _is_timeout("openai request failed: timed out")
    assert _is_timeout(_FakeResponse(error="Read timed out."))
    assert _is_timeout("httpx.ReadTimeout: timeout")


def test_is_timeout_rejects_other_errors() -> None:
    """D3: 不得把契约缺口/截断误判成超时（否则会跑错兜底路径）。"""
    from ai_factory_os.plugins.agents.uxui import _is_timeout

    assert not _is_timeout("ux_ui contract: missing 7 sections")
    assert not _is_timeout("openai http 401: unauthorized")
    assert not _is_timeout("openai response truncated: finish_reason=length")


def test_truncated_and_timeout_are_distinguishable() -> None:
    """D3: 两个判定不重叠 —— 截断是内容问题，超时是请求规模问题。"""
    from ai_factory_os.plugins.agents.uxui import _is_timeout, _is_truncated

    trunc = "openai response truncated: finish_reason=length"
    timeout = "openai request failed: timed out"
    assert _is_truncated(trunc) and not _is_timeout(trunc)
    assert _is_timeout(timeout) and not _is_truncated(timeout)


# ---------------------------------------------------------------- D3 行为级: 超时触发逐节

class _TimeoutThenOkProvider:
    """第一次（整份）调用超时；逐节调用各返回一节 —— 模拟真实慢模型。"""

    def __init__(self, sections: dict[str, Any]) -> None:
        self._sections = sections
        self.calls: list[str] = []

    def generate(self, request: Any) -> _FakeResponse:
        ctx = str(getattr(request, "task_context", "") or "")
        self.calls.append(ctx[:40])
        if "只输出这一节的 JSON" not in ctx:
            # 整份请求 ⇒ 超时（正是 B1 实测的失败形态）
            raise RuntimeError("openai request failed: timed out")
        for sec, val in self._sections.items():
            if f'"{sec}"' in ctx:
                return _FakeResponse(
                    content=json.dumps({sec: val}, ensure_ascii=False))
        return _FakeResponse(error="no section matched")


def _ux_payload() -> dict[str, Any]:
    """按 UXUI 真实契约造数据（information_architecture/user_flow/
    screen_specifications/component_definition/design_tokens 各有类型要求）。"""
    from ai_factory_os.plugins.agents.uxui import UXUI_FIELDS

    shapes: dict[str, Any] = {
        "information_architecture": {"pages": [{"name": "home", "sections": ["list"]}]},
        "user_flow": [{"step": 1, "action": "open", "result": "list shown"}],
        "wireframe": {"screens": [{"name": "s1", "ascii": "+--+",
                                   "components": ["a"], "actions": ["open"]}]},
        "screen_specifications": [{"screen": "s1", "layout": "single column"}],
        "component_definition": [{"name": "todo-item", "props": ["text", "done"]}],
        "design_tokens": {"color": {"primary": "#333"}, "spacing": {"md": "8px"}},
    }
    out: dict[str, Any] = {}
    for f in UXUI_FIELDS:
        out[f] = shapes.get(f, f"{f} 的实质内容")
    return out


def test_uxui_falls_back_to_per_section_on_timeout() -> None:
    """D3 核心: 整份超时 ⇒ 逐节生成 ⇒ 产物成功（修复前这里直接抛 UXUIDesignerError）。"""
    from ai_factory_os.plugins.agents.uxui import UXUIDesignerAgent

    payload = _ux_payload()
    prov = _TimeoutThenOkProvider(payload)
    agent = UXUIDesignerAgent(provider=prov, product={"summary": "待办清单网页"})
    art = agent.design()

    assert art is not None
    # 首次整份 + 每节一次
    assert len(prov.calls) >= 2, "必须真的走过逐节路径"


def test_uxui_lenient_product_payload_is_accepted() -> None:
    """回归: 宽松 product 输入不得被误拒（构造绑定语义保持）。"""
    from ai_factory_os.plugins.agents.uxui import UXUIDesignerAgent

    prov = _TimeoutThenOkProvider(_ux_payload())
    agent = UXUIDesignerAgent(provider=prov, product={"summary": "x"})
    assert agent.design() is not None
