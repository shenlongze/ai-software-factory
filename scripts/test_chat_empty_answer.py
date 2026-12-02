"""chat_turn 空响应 / 异常 —— 回归测试（2026-11-21 第五轮）。

## 真实故障（用户实测）

    用户 1: factory project list          成功
    用户 2: factory project show P-5fd7dba6  成功（工具输出已上屏）
    崩溃:   apps/cli/domains/chat.py:527
            U.append_message(root, conv, role="assistant", content=answer)
            ValueError: message content required

## 根因（代码路径，非猜测）

`chat.py` 末尾的清洗顺序反了：

    # 旧代码
    answer = "\\n".join(ln for ln in answer.splitlines()
                       if not ln.strip().startswith("RUN:") ...)      # ① 先整行删掉 RUN:
    answer = _re.sub(r"`?RUN:\\s*([^`\\n]+)`?", ..., answer)          # ② 再对剩下的替换

模型若**整条回复只有** `RUN: project show P-5fd7dba6`，① 就把内容全删光，② 无内容可换
⇒ `answer == ""` ⇒ `append_message` 里 `if not str(content or "").strip(): raise ValueError`
⇒ 异常冒泡到 `welcome.run_shell` 的对话分支，那里**只捕获 KeyboardInterrupt**
⇒ 整个交互式 Shell 退出 ✗

## 本文件守什么

    ① 正常文本响应 → 原样返回并持久化
    ② 流式 on_delta 之后仍取到最终响应
    ③ 工具调用后有最终文本 → 正常
    ④ 工具调用后最终文本为空 → 不崩, 不写空消息, 给可持久化的交代
    ⑤ LLM 返回空响应 → 同上
    ⑥ LLM 请求异常 → 异常**不被伪装成成功**（照实抛给上层）
    ⑦ 消息持久化异常 → 本轮仍返回答案, 错误记进 meta
    ⑧ 空响应后继续下一轮 → 会话正常, 消息序列无空内容
    ⑨ RUN:/SESSION: 清洗不丢信息（整条只有 RUN: 也要有交代）
"""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from ai_factory_os.services.conversation import understanding as U  # noqa: E402


@pytest.fixture()
def root(tmp_path: Path) -> Path:
    return tmp_path / "root"


@pytest.fixture()
def chat(monkeypatch):
    """导入 chat 模块并把 LLM 调用替换成可控桩（不联网）。"""
    from apps.cli.domains import chat as C

    state: dict = {"reply": "好的", "raise": None, "deltas": []}

    def _fake_ask(prov, messages, root=None, on_delta=None):
        if state["raise"] is not None:
            raise state["raise"]
        if on_delta is not None:
            for d in state["deltas"]:
                on_delta(d)
        return state["reply"], {"prompt_tokens": 1, "completion_tokens": 1}

    monkeypatch.setattr(C, "_ask_llm2", _fake_ask)
    # provider 构造：返回一个带 provider_id/model 的最小替身（chat_turn 会调 provider_info）
    class _Prov:
        provider_id = "test-provider"
        model = "test-model"
        id = "test-provider"

    monkeypatch.setattr(C, "_provider", lambda *a, **k: _Prov())
    monkeypatch.setattr(C, "provider_info", lambda p: {"provider": "test-provider",
                                                       "model": "test-model"})
    return C, state


def _turn(C, root, text, **kw):
    return C.chat_turn(str(root), text, **kw)


def _msgs(root, conv):
    return U.messages(root, conv)


# ------------------------------------------------------------------ ① 正常


def test_normal_text_reply_persisted(chat, root: Path) -> None:
    C, st = chat
    st["reply"] = "这是正常回答"
    ans, conv, meta = _turn(C, root, "你好")
    assert ans == "这是正常回答"
    msgs = _msgs(root, conv)
    assert [m["role"] for m in msgs] == ["human", "assistant"]
    assert msgs[0]["content"] == "你好"
    assert msgs[1]["content"] == "这是正常回答"
    assert not meta.get("empty_answer")


def test_streaming_deltas_then_final(chat, root: Path) -> None:
    """② 流式回调触发了 **且** 最终响应仍被取到。"""
    C, st = chat
    st["deltas"] = ["你", "好", "呀"]
    st["reply"] = "你好呀"
    seen: list[str] = []
    ans, conv, _ = _turn(C, root, "打招呼", on_delta=seen.append)
    assert seen == ["你", "好", "呀"]
    assert ans == "你好呀"
    assert _msgs(root, conv)[-1]["content"] == "你好呀"


# ------------------------------------------------------------------ ③ 工具后正常


def test_tool_call_with_final_text(chat, root: Path) -> None:
    """③ 第一轮只发 RUN:，第二轮给正文 ⇒ 正常（这条路径本来就是好的）。"""
    C, st = chat
    calls = {"n": 0}

    def _seq_ask(prov, messages, root=None, on_delta=None):
        calls["n"] += 1
        return ("RUN: project list" if calls["n"] == 1 else "项目列表如上。"), {}

    import apps.cli.domains.chat as _C
    orig = _C._ask_llm2
    _C._ask_llm2 = _seq_ask
    try:
        ans, conv, meta = _turn(C, root, "看看项目",
                                on_run=lambda argv: "P-1  demo\nP-2  demo2")
    finally:
        _C._ask_llm2 = orig
    assert ans == "项目列表如上。"
    assert not meta.get("empty_answer")
    msgs = _msgs(root, conv)
    assert [m["role"] for m in msgs] == ["human", "assistant"]
    assert all(m["content"].strip() for m in msgs), "不得出现空消息"


# ------------------------------------------------------------------ ④ 工具后空


def test_tool_only_reply_does_not_crash(chat, root: Path) -> None:
    """★ 故障复现：模型每次都只回 `RUN: project show X`。

    修复后这类回复被换成「（已跑 `factory …`）」的中文交代 ⇒ **不再是空消息**，
    既不崩也不写空内容。这正是原来崩溃的场景。
    """
    C, st = chat
    st["reply"] = "RUN: project show P-5fd7dba6"
    ans, conv, meta = _turn(C, root, "看看这个项目", on_run=lambda argv: "项目详情……")
    assert ans.strip(), "必须有可展示、可持久化的文本"
    assert "RUN:" not in ans, "内部指令不得露给用户"
    msgs = _msgs(root, conv)
    assert all(m["content"].strip() for m in msgs), "不得持久化空 assistant 消息"
    assert msgs[-1]["role"] == "assistant"
    assert "已跑" in msgs[-1]["content"] or "没有返回可用文字" in msgs[-1]["content"]


def test_tool_output_not_glued_into_assistant_text(chat, root: Path) -> None:
    """★ 铁律：不许把工具输出拼成 assistant 正文。"""
    C, st = chat
    st["reply"] = "RUN: project show P-5fd7dba6"
    tool_out = "ID  Name\nP-5fd7dba6  demo-project"
    ans, conv, _ = _turn(C, root, "查项目", on_run=lambda argv: tool_out)
    assert "P-5fd7dba6  demo-project" not in ans, "工具输出不得进入 assistant 正文"
    assert "demo-project" not in _msgs(root, conv)[-1]["content"]


# ------------------------------------------------------------------ ⑤ 空响应


def test_empty_llm_reply_handled(chat, root: Path) -> None:
    """⑤ LLM 直接返回空串 ⇒ 同样兜底，不崩。"""
    C, st = chat
    st["reply"] = ""
    ans, conv, meta = _turn(C, root, "说点什么")
    assert ans.strip()
    assert meta.get("empty_answer") is True
    assert all(m["content"].strip() for m in _msgs(root, conv))


def test_whitespace_only_reply_handled(chat, root: Path) -> None:
    C, st = chat
    st["reply"] = "   \n\n\t  "
    ans, conv, meta = _turn(C, root, "hi")
    assert ans.strip()
    assert meta.get("empty_answer") is True


# ------------------------------------------------------------------ ⑥ LLM 异常


def test_llm_exception_not_disguised_as_success(chat, root: Path) -> None:
    """⑥ LLM 请求异常 ⇒ 必须**抛给上层**（由 Shell 如实报错），不得伪装成成功回答。"""
    C, st = chat
    st["raise"] = RuntimeError("upstream 502")
    with pytest.raises(RuntimeError, match="upstream 502"):
        _turn(C, root, "你好")
    # 且不得留下半截消息
    convs = U.list_conversations(str(root)) if hasattr(U, "list_conversations") else []
    for c in convs:
        assert all(m["content"].strip() for m in U.messages(str(root), c.get("id") or c))


# ------------------------------------------------------------------ ⑦ 持久化异常


def test_persist_failure_does_not_lose_answer(chat, root: Path, monkeypatch) -> None:
    """⑦ 消息持久化失败 ⇒ 本轮答案仍返回给用户, 错误记进 meta（不吞、不崩）。"""
    C, st = chat
    st["reply"] = "答案还是要给用户的"

    _orig = U.append_message

    def _boom(root_, conv_, *, role, content):
        # 只让 **assistant** 那条写入失败（human 那条照常，模拟"追加 assistant 时出错"）
        if role == "assistant":
            raise OSError("disk full")
        return _orig(root_, conv_, role=role, content=content)

    monkeypatch.setattr(U, "append_message", _boom)
    ans, conv, meta = _turn(C, root, "你好")
    assert ans == "答案还是要给用户的"
    assert "persist_error" in meta and "disk full" in meta["persist_error"]


# ------------------------------------------------------------------ ⑧ 连续多轮


def test_shell_survives_and_second_turn_works(chat, root: Path) -> None:
    """★ 核心验收：空响应之后**再输入一条**仍然正常工作。"""
    C, st = chat
    st["reply"] = ""
    a1, conv, m1 = _turn(C, root, "第一条会空")
    assert m1.get("empty_answer") is True

    st["reply"] = "第二条正常"
    a2, conv2, m2 = _turn(C, root, "第二条", conv_id=conv)
    assert conv2 == conv, "应继续同一个会话"
    assert a2 == "第二条正常"
    assert not m2.get("empty_answer")

    msgs = _msgs(root, conv)
    assert all(m["content"].strip() for m in msgs)
    roles = [m["role"] for m in msgs]
    assert roles == ["human", "assistant", "human", "assistant"], f"实际 {roles}"


# ------------------------------------------------------------------ ⑨ 清洗语义


def test_run_instruction_becomes_visible_note(chat, root: Path) -> None:
    """整条只有 RUN: ⇒ 必须换成中文交代（信息不丢, 也不把指令露给用户）。"""
    C, st = chat
    st["reply"] = "RUN: project list"
    ans, conv, _ = _turn(C, root, "列项目", on_run=lambda argv: "P-1")
    assert "RUN:" not in ans, "内部指令不得露给用户"
    assert "已跑" in ans or "没有返回可用文字" in ans


def test_mixed_text_and_run_keeps_text(chat, root: Path) -> None:
    C, st = chat
    st["reply"] = "我先查一下。\nRUN: project list"
    ans, conv, _ = _turn(C, root, "看看", on_run=lambda argv: "P-1")
    assert "我先查一下。" in ans
    assert "RUN:" not in ans


def test_no_empty_messages_ever(chat, root: Path) -> None:
    """横扫多种病态输入, 断言持久化里**永远**没有空内容。"""
    C, st = chat
    for reply in ("", "   ", "\n\n", "RUN: x", "SESSION: project a", "RUN: a\nRUN: b"):
        st["reply"] = reply
        _turn(C, root, f"输入-{reply!r}", on_run=lambda argv: "")
    for conv_doc in _all_convs(root):
        for m in conv_doc:
            assert str(m.get("content") or "").strip(), f"出现空消息: {m}"


def _all_convs(root: Path) -> list[list[dict]]:
    """把 root 下所有会话的消息抓出来（目录结构不依赖内部实现细节）。"""
    out: list[list[dict]] = []
    cdir = root / "conversations"
    if not cdir.is_dir():
        return out
    import json
    for p in cdir.rglob("*.json"):
        try:
            d = json.loads(p.read_text(encoding="utf-8"))
        except Exception:  # noqa: BLE001
            continue
        if isinstance(d, dict) and isinstance(d.get("messages"), list):
            out.append(d["messages"])
    return out
