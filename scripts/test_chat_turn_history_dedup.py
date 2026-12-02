"""chat_turn() 多轮历史去重 —— 回归测试。

修的是: 加载持久化历史时用 `content != text` 判"是不是本轮消息",
导致**相同文本的历史消息被一并删除** (实测: 第 2 轮丢第 1 轮 human ✗)。

修复: 捕获 append_message 返回的 msg-id, 按 ID 只排除本轮那一条。

约束 (见任务书):
  · mock `_ask_llm2()` 截获实际提交的 messages
  · 独立 tmp 数据根, 不碰 ~/.factory
  · 不调用真实 Ollama / 不依赖外部服务
"""

from __future__ import annotations

import sys
from pathlib import Path
from typing import Any

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "apps"))

from apps.cli.domains import chat as C  # noqa: E402


# ------------------------------------------------------------------ 工具

class _FakeProvider:
    provider_id = "fake"
    model = "fake-model"


@pytest.fixture()
def root(tmp_path: Path) -> Path:
    """独立数据根 (tmp_path/model/cfg) —— 绝不指向 ~/.factory。"""
    r = tmp_path / "factory-root"
    r.mkdir(parents=True, exist_ok=True)
    return r


@pytest.fixture()
def capture(root: Path, monkeypatch: pytest.MonkeyPatch) -> list[list[dict[str, str]]]:
    """截获每次 _ask_llm2 实际收到的 messages (只保留 role/content, 去掉 system)。"""
    seen: list[list[dict[str, str]]] = []

    def fake_ask(prov: Any, messages: list[dict[str, str]], root: Any = None,
                 on_delta: Any = None) -> tuple[str, dict[str, Any]]:
        seen.append([
            {"role": m.get("role", ""), "content": m.get("content", "")}
            for m in messages if m.get("role") != "system"
        ])
        return f"答{len(seen)}", {}

    monkeypatch.setattr(C, "_ask_llm2", fake_ask)
    monkeypatch.setattr(C, "_provider", lambda: _FakeProvider())
    monkeypatch.setattr(C, "_system_prompt", lambda *a, **k: "SYS")
    return seen


def _turn(root: Path, text: str, conv: str = "") -> tuple[str, str]:
    ans, conv_id, _meta = C.chat_turn(root, text, conv_id=conv, history=[])
    return ans, conv_id


def _roles(msgs: list[dict[str, str]]) -> list[str]:
    return [m["role"] for m in msgs]


def _contents(msgs: list[dict[str, str]]) -> list[str]:
    return [m["content"] for m in msgs]


# ------------------------------------------------------------------ 1. 两轮相同文本

def test_same_text_twice_keeps_first_turn(root: Path, capture: list[Any]) -> None:
    """第 2 轮与第 1 轮文本完全相同时, 第 1 轮 human 必须保留。"""
    q = "你好，请说明你是什么模型。"
    _ans1, conv = _turn(root, q)

    _ans2, _conv2 = _turn(root, q, conv=conv)

    # 第 2 轮请求: [user(第1轮), assistant(第1轮), user(第2轮)]
    assert _roles(capture[1]) == ["user", "assistant", "user"], capture[1]
    assert _contents(capture[1])[:2] == [q, "答1"]
    assert _contents(capture[1])[2] == q


# ------------------------------------------------------------------ 2. 两轮不同文本顺序

def test_different_text_preserves_order(root: Path, capture: list[Any]) -> None:
    """不同文本: 历史 human、assistant、本轮 human 顺序正确。"""
    _a, conv = _turn(root, "第一问")
    _b, _c = _turn(root, "第二问", conv=conv)

    assert _roles(capture[1]) == ["user", "assistant", "user"], capture[1]
    assert _contents(capture[1]) == ["第一问", "答1", "第二问"]


# ------------------------------------------------------------------ 3. assistant 文本 == 用户文本

def test_assistant_same_as_user_not_dropped(root: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """assistant 回复内容与用户输入相同时, 不得被删除。"""
    echo = "OK"
    seen: list[list[dict[str, str]]] = []

    def fake_ask(prov: Any, messages: list[dict[str, str]], root: Any = None,
                 on_delta: Any = None) -> tuple[str, dict[str, Any]]:
        seen.append([{"role": m["role"], "content": m["content"]}
                     for m in messages if m["role"] != "system"])
        return echo, {}          # assistant 回复 == 用户文本

    monkeypatch.setattr(C, "_ask_llm2", fake_ask)
    monkeypatch.setattr(C, "_provider", lambda: _FakeProvider())
    monkeypatch.setattr(C, "_system_prompt", lambda *a, **k: "SYS")

    _a, conv = _turn(root, echo)      # 第 1 轮: user="OK", assistant="OK"
    _b, _c = _turn(root, "你好", conv=conv)

    # 第 2 轮: 必须看到 user=OK, assistant=OK, user=你好 (三个都在)
    assert _roles(seen[1]) == ["user", "assistant", "user"], seen[1]
    assert _contents(seen[1]) == [echo, echo, "你好"], seen[1]


# ------------------------------------------------------------------ 4. 连续五轮相同文本

def test_five_identical_turns_accumulate(root: Path, capture: list[Any]) -> None:
    """连续 5 轮同一句话: 每轮历史完整, user 数量 = 轮数。"""
    q = "同一个问题"
    conv = ""
    for _ in range(5):
        _a, conv = _turn(root, q, conv=conv)

    for round_no, msgs in enumerate(capture, start=1):
        users = sum(1 for m in msgs if m["role"] == "user")
        assert users == round_no, f"第{round_no}轮 user 数应为 {round_no}, 实际 {users}"
        # 顺序严格 user/assistant 交替
        expected = ["user", "assistant"] * (round_no - 1) + ["user"]
        assert _roles(msgs) == expected, f"第{round_no}轮: {_roles(msgs)}"


# ------------------------------------------------------------------ 5. 本轮 human 只出现一次

def test_current_human_appears_exactly_once(root: Path, capture: list[Any]) -> None:
    """本轮用户输入在提交给模型的 messages 里只出现一次。"""
    _a, conv = _turn(root, "甲")
    _b, _c = _turn(root, "乙", conv=conv)
    _d, _e = _turn(root, "甲", conv=conv)   # 第 3 轮又回到"甲"

    msgs = capture[-1]
    assert msgs.count({"role": "user", "content": "甲"}) == 2, msgs   # 第1轮 + 第3轮
    # 本轮(第3轮)那条只出现一次 —— 即最新的那条
    assert _contents(msgs)[-1] == "甲"
    assert _roles(msgs) == ["user", "assistant", "user", "assistant", "user"]


# ------------------------------------------------------------------ 6. ID 缺失 / 读不回来 ⇒ 明确失败

def test_missing_id_raises_explicitly(root: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """append_message 不返回 id ⇒ 明确失败, 不降级到文本比较, 不静默重复。"""
    from ai_factory_os.services.conversation import understanding as U

    monkeypatch.setattr(C, "_ask_llm2", lambda p, m, **k: ("答", {}))
    monkeypatch.setattr(C, "_provider", lambda: _FakeProvider())
    monkeypatch.setattr(C, "_system_prompt", lambda *a, **k: "SYS")

    # 先正常建一个会话 (用真实 append, 拿 conv id)
    _a, conv = _turn(root, "第一问")

    # 之后每次 append 都不返回 id ⇒ 拿不到本轮身份
    real_append = U.append_message

    def append_without_id(*a: Any, **k: Any) -> dict[str, Any]:
        rec = real_append(*a, **k)
        rec.pop("id", None)          # 模拟拿不到 id
        return rec

    monkeypatch.setattr(U, "append_message", append_without_id)

    with pytest.raises(RuntimeError, match="无法确定本轮消息身份"):
        _turn(root, "第二问", conv=conv)


def test_id_not_readable_back_raises(root: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """本轮消息写进去却读不回来 ⇒ 明确失败 (持久化状态不明)。"""
    from ai_factory_os.services.conversation import understanding as U

    monkeypatch.setattr(C, "_ask_llm2", lambda p, m, **k: ("答", {}))
    monkeypatch.setattr(C, "_provider", lambda: _FakeProvider())
    monkeypatch.setattr(C, "_system_prompt", lambda *a, **k: "SYS")

    _a, conv = _turn(root, "第一问")

    real_messages = U.messages
    monkeypatch.setattr(U, "messages",
                        lambda r, c: [m for m in real_messages(r, c) if m.get("role") == "assistant"])

    with pytest.raises(RuntimeError, match="读回时找不到"):
        _turn(root, "第二问", conv=conv)


# ------------------------------------------------------------------ 数据完整性

def test_message_ids_and_conversation_id_unchanged(root: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """原有消息 ID、conversation ID、内容、顺序均不变。"""
    from ai_factory_os.services.conversation import understanding as U

    _n = {"i": 0}

    def _fake(p: Any, m: list[Any], **k: Any) -> tuple[str, dict[str, Any]]:
        _n["i"] += 1
        return f"答{_n['i']}", {}

    monkeypatch.setattr(C, "_ask_llm2", _fake)
    monkeypatch.setattr(C, "_provider", lambda: _FakeProvider())
    monkeypatch.setattr(C, "_system_prompt", lambda *a, **k: "SYS")

    _a, conv = _turn(root, "甲")
    _b, _c = _turn(root, "乙", conv=conv)

    msgs = U.messages(root, conv)
    assert [m["role"] for m in msgs] == ["human", "assistant", "human", "assistant"]
    assert [m["content"] for m in msgs] == ["甲", "答1", "乙", "答2"]
    ids = [m["id"] for m in msgs]
    assert all(i.startswith("msg-") for i in ids), ids
    assert len(set(ids)) == 4, "消息 ID 必须唯一"
    assert conv.startswith("conv-")
