"""B1 性能修复回归 —— 架构分节**并发**（2026-11-21）。

问题：`_gen_sections_individually` 原为 7 节**串行**，本地慢模型单节 ~65s
⇒ 总耗时 1000~1600s，`chain` 第⑤步必超时（实测 292 / 355 / 555 / 615s）。

修复：各节互不依赖 ⇒ 用线程池并发（默认 4，可用
`FACTORY_ARCH_SECTION_CONCURRENCY` 覆盖；=1 退回串行）。

★ 用假 provider 计数 + 计时，不联网、不碰 ~/.factory。
"""

from __future__ import annotations

import json
import sys
import threading
import time
from pathlib import Path
from typing import Any

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from ai_factory_os.plugins.agents import architect as A  # noqa: E402


class _Resp:
    def __init__(self, content: str = "", error: str | None = None) -> None:
        self.content = content
        self.error = error

    @property
    def ok(self) -> bool:
        return self.error is None


def _section_value(key: str) -> Any:
    """按 SECTION 真实契约造最小合法值。"""
    if key == "task_breakdown":
        return [{"module": "m1", "task": "t1", "api_contract": "c1", "ui_guidance": "u1"}]
    if key == "api_design":
        return {"endpoints": [{"method": "GET", "path": "/todos", "contract": "list"}]}
    if key in ("technical_stack", "system_architecture"):
        return {"summary": f"{key} content"}
    return {f"{key}_item": "value"}


class _SlowProvider:
    """每个请求 sleep 固定时长，并记录并发峰值。"""

    def __init__(self, delay: float = 0.2, fail_keys: set[str] | None = None) -> None:
        self.delay = delay
        self.fail_keys = fail_keys or set()
        self.calls: list[str] = []
        self.peak = 0
        self._cur = 0
        self._lock = threading.Lock()

    def generate(self, request: Any) -> _Resp:
        ctx = str(getattr(request, "task_context", "") or "")
        # 先按「只输出 `key` 这一节」匹配；分片路径（api_design / task_breakdown）
        # 的 prompt 不带反引号标记 ⇒ 按各自的特征词识别。
        if "端点清单" in ctx or "API 设计" in ctx:
            key = "api_design"
        elif "模块清单" in ctx or "任务拆分" in ctx:
            key = "task_breakdown"
        else:
            key = next((k for k in A.SECTION_KEYS if f"`{k}`" in ctx), "?")
        with self._lock:
            self._cur += 1
            self.peak = max(self.peak, self._cur)
            self.calls.append(key)
        try:
            time.sleep(self.delay)
            if key in self.fail_keys:
                return _Resp(error=f"boom {key}")
            if key == "api_design":
                # 分片第一步要 endpoints 清单；后续批次要详情 —— 同一个形状即可
                return _Resp(content=json.dumps({"endpoints": [
                    {"method": "GET", "path": "/todos", "purpose": "列出",
                     "contract": "list", "request": {}, "response": {}},
                ]}, ensure_ascii=False))
            if key == "task_breakdown":
                if "模块清单" in ctx:
                    return _Resp(content=json.dumps({"modules": [
                        {"module": "m1", "scope": "待办核心逻辑"},
                    ]}, ensure_ascii=False))
                # 第二步：按模块要任务拆分
                return _Resp(content=json.dumps({"tasks": [
                    {"module": "m1", "task": "实现待办列表", "api_contract": "GET /todos",
                     "ui_guidance": "单列列表", "acceptance": "能看到全部待办"},
                ]}, ensure_ascii=False))
            return _Resp(content=json.dumps({key: _section_value(key)}, ensure_ascii=False))
        finally:
            with self._lock:
                self._cur -= 1


def _product() -> dict[str, Any]:
    return {"summary": "待办清单网页"}


# ---------------------------------------------------------------- 并发行为

def test_sections_run_concurrently(monkeypatch: pytest.MonkeyPatch) -> None:
    """并发度 >1 时，实际并发峰值必须 >1（否则等于没改）。"""
    monkeypatch.delenv("FACTORY_ARCH_SECTION_CONCURRENCY", raising=False)
    prov = _SlowProvider(delay=0.25)
    t0 = time.monotonic()
    merged = A._gen_sections_individually(
        prompt="项目背景: 待办清单", provider=prov, max_tokens=1024)
    elapsed = time.monotonic() - t0

    assert merged is not None, "全部节成功时必须返回 dict"
    assert set(merged.keys()) == set(A.SECTION_KEYS)
    assert prov.peak > 1, f"并发峰值应 >1，实际 {prov.peak}"
    # 串行需要 7*0.25=1.75s；并发 4 应明显更快
    assert elapsed < 1.75, f"并发未生效（{elapsed:.2f}s ≈ 串行耗时）"


def test_result_order_follows_section_keys(monkeypatch: pytest.MonkeyPatch) -> None:
    """并发不改变产物结构/顺序 —— 必须按 SECTION_KEYS 顺序装配。"""
    monkeypatch.delenv("FACTORY_ARCH_SECTION_CONCURRENCY", raising=False)
    prov = _SlowProvider(delay=0.05)
    merged = A._gen_sections_individually(prompt="x", provider=prov, max_tokens=512)
    assert merged is not None
    assert list(merged.keys()) == list(A.SECTION_KEYS)


def test_concurrency_one_restores_serial(monkeypatch: pytest.MonkeyPatch) -> None:
    """=1 必须退回串行（可对照 / 排障）。"""
    monkeypatch.setenv("FACTORY_ARCH_SECTION_CONCURRENCY", "1")
    prov = _SlowProvider(delay=0.05)
    merged = A._gen_sections_individually(prompt="x", provider=prov, max_tokens=512)
    assert merged is not None
    assert prov.peak == 1, f"并发度=1 时峰值应恒为 1，实际 {prov.peak}"


def test_env_concurrency_is_honoured(monkeypatch: pytest.MonkeyPatch) -> None:
    """环境变量必须真的改变并发度上限。"""
    monkeypatch.setenv("FACTORY_ARCH_SECTION_CONCURRENCY", "2")
    prov = _SlowProvider(delay=0.2)
    merged = A._gen_sections_individually(prompt="x", provider=prov, max_tokens=512)
    assert merged is not None
    assert prov.peak <= 2, f"并发度上限 2，实际峰值 {prov.peak}"


def test_invalid_env_falls_back_to_default(monkeypatch: pytest.MonkeyPatch) -> None:
    """非法值不得炸，回落到默认并发度。"""
    monkeypatch.setenv("FACTORY_ARCH_SECTION_CONCURRENCY", "not-a-number")
    prov = _SlowProvider(delay=0.02)
    merged = A._gen_sections_individually(prompt="x", provider=prov, max_tokens=256)
    assert merged is not None


# ---------------------------------------------------------------- 失败语义不变

def test_any_section_failure_returns_none(monkeypatch: pytest.MonkeyPatch) -> None:
    """任一节失败 ⇒ None（并发不得把失败吞掉）。"""
    monkeypatch.delenv("FACTORY_ARCH_SECTION_CONCURRENCY", raising=False)
    target = A.SECTION_KEYS[0]
    prov = _SlowProvider(delay=0.02, fail_keys={target})
    assert A._gen_sections_individually(prompt="x", provider=prov, max_tokens=256) is None


def test_failure_still_retries_twice(monkeypatch: pytest.MonkeyPatch) -> None:
    """单节仍要重试 2 次（并发不改变重试语义）。"""
    monkeypatch.delenv("FACTORY_ARCH_SECTION_CONCURRENCY", raising=False)
    target = A.SECTION_KEYS[1]
    prov = _SlowProvider(delay=0.01, fail_keys={target})
    A._gen_sections_individually(prompt="x", provider=prov, max_tokens=256)
    assert prov.calls.count(target) == 2, f"{target} 应被调用 2 次，实际 {prov.calls.count(target)}"
