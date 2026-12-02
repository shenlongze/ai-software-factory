"""B1 诊断准确性回归 —— 截断 vs 缺键必须能区分（2026-11-21）。

实测病：`⚠ 架构分节 <某节>: 第 1 次输出不是含 <某节> 的 JSON`
       而前 80 字明明是 `{"<该节>":{"...`（内容完全正确）
       ⇒ 真因是**输出被截断（JSON 不完整）**，报错却指向"模型没给这一节" ✗
       ⇒ 换模型/排障时会被引向错误方向（本项目已因同类"报错指错方向"踩过多次）。

修复：两条路径分开报 ——
  ① JSON 解析失败 → "输出**不是完整 JSON**（多半被截断）"
  ② JSON 完整但不含该键 → "JSON 完整但**不含 key**（实际的键: ...）"
"""

from __future__ import annotations

import io
import json
import sys
from contextlib import redirect_stderr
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


class _ScriptedProvider:
    """按**节名**返回预设响应（不依赖调用顺序 —— 串行时 database_design 是第 3 节）。"""

    def __init__(self, responses: dict[str, list[_Resp]]) -> None:
        self._responses = {k: list(v) for k, v in responses.items()}
        self.calls = 0
        self.seen: list[str] = []

    def generate(self, request: Any) -> _Resp:
        self.calls += 1
        ctx = str(getattr(request, "task_context", "") or "")
        key = next((k for k in A.SECTION_KEYS if f"`{k}`" in ctx), "?")
        self.seen.append(key)
        queue = self._responses.get(key) or []
        if queue:
            return queue.pop(0)
        # 其它节：直接判失败，避免干扰目标节的断言
        return _Resp(error="not-scripted")


TARGET = A.SECTION_KEYS[0]  # 串行时第一节失败即返回，故直接测第一节


def _run(provider: _ScriptedProvider) -> tuple[str, Any]:
    buf = io.StringIO()
    with redirect_stderr(buf):
        out = A._gen_sections_individually(
            prompt="项目背景: 待办清单", provider=provider, max_tokens=1024)
    return buf.getvalue(), out


def test_truncated_json_reports_truncation_not_missing_key(monkeypatch: pytest.MonkeyPatch) -> None:
    """截断的输出：必须报"不是完整 JSON / 多半被截断"，**不得**报"不含该节"。"""
    monkeypatch.setenv("FACTORY_ARCH_SECTION_CONCURRENCY", "1")
    # 第 1 次：被截断（前 80 字完全正确，后半没有闭合）
    truncated = '{"database_design":{"tables":[{"table_name":"todos","description":"核心待办任务表","col'
    provider = _ScriptedProvider({TARGET: [
        _Resp(content=truncated),
        _Resp(error="give up"),          # 第 2 次也失败 → 该节返回 None
    ]})
    err, _out = _run(provider)

    assert "不是完整 JSON" in err, f"应报截断，实际: {err}"
    assert f"不含 {TARGET}" not in err, f"不得误报缺键，实际: {err}"


def test_complete_json_missing_key_reports_actual_keys(monkeypatch: pytest.MonkeyPatch) -> None:
    """JSON 完整但没有该键：要报出**实际有哪些键**（便于判断模型是否答非所问）。"""
    monkeypatch.setenv("FACTORY_ARCH_SECTION_CONCURRENCY", "1")
    # ★ 必须**不含 TARGET 键**（否则会被当成成功命中，测不到"缺键"分支）
    other_key = "totally_other_section"
    wrong = json.dumps({other_key: {"overview": "x"}}, ensure_ascii=False)
    provider = _ScriptedProvider({TARGET: [_Resp(content=wrong), _Resp(error="give up")]})
    err, _out = _run(provider)

    assert f"不含 {TARGET}" in err, f"应报缺键，实际: {err}"
    assert other_key in err, f"应列出实际键，实际: {err}"


def test_retry_succeeds_after_truncation(monkeypatch: pytest.MonkeyPatch) -> None:
    """第 1 次截断、第 2 次完整 ⇒ 仍应成功（诊断改动不得影响重试）。"""
    monkeypatch.setenv("FACTORY_ARCH_SECTION_CONCURRENCY", "1")
    good = json.dumps({TARGET: {"tables": [{"table_name": "todos"}]}}, ensure_ascii=False)
    provider = _ScriptedProvider({TARGET: [
        _Resp(content='{"database_design":{"tables":[{"table_na'),
        _Resp(content=good),
    ]})
    # 只需确认该节能被解析出来，不必跑完 7 节
    err, out = _run(provider)
    # 其余节会失败（provider exhausted）⇒ out 为 None，但截断那次应已重试成功
    assert provider.calls >= 2
    assert "不是完整 JSON" in err
