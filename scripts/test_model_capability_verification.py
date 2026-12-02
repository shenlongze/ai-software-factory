"""Model Capability Verification v1 —— 契约测试。

## 守的东西

    ① 复用**唯一** Verification/Evidence Store（不新建第二套事实）
    ② UNKNOWN 绝不被伪装成 PASS（未验证 / 已过期 / 探针异常 ⇒ UNKNOWN）
    ③ 每种能力**独立真调**，不用 chat 成功推断 tool_calling
    ④ 每次验证都落 ver-* + EVD-*，失败同样留证
    ⑤ 记录绑定 provider/model/capability/suite_version/config_fingerprint
    ⑥ 配置变化 ⇒ 旧结论自动过期（指纹变），不继续当 PASS 用
    ⑦ 推理模型的 token 用尽（finish_reason=length）判 UNKNOWN，不判 FAIL
    ⑧ 判定逻辑不依赖网络：这里用本地 HTTP 桩验证"真发出请求 + 真解析响应"

★ 为什么这里可以用本地桩:
  本文件的被测对象是**判定逻辑**（怎么根据响应下结论），桩能精确构造各种响应形态
  （空 content / 62 块流 / 无 tool_calls / 500 …）。
  真实模型调用的证据在隔离 root 的端到端验证里（见交付报告），两者不可互相替代。
"""

from __future__ import annotations

import json
import sys
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from ai_factory_os.infrastructure.llm.providers import capability_verification as CV  # noqa: E402


# ------------------------------------------------------------------ 本地桩


class _Handler(BaseHTTPRequestHandler):
    """按路径返回预设响应的 HTTP 桩（记录收到的请求体，供断言）。"""

    mode = "chat_ok"
    seen: list[dict] = []

    def log_message(self, *a):  # noqa: D401 — 静音
        pass

    def do_POST(self):  # noqa: N802
        n = int(self.headers.get("Content-Length") or 0)
        body = json.loads(self.rfile.read(n) or b"{}")
        type(self).seen.append({"body": body,
                                "auth": self.headers.get("Authorization", "")})
        mode = type(self).mode

        def send(payload: str, code: int = 200, ctype: str = "application/json"):
            raw = payload.encode("utf-8")
            self.send_response(code)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

        if mode == "http500":
            return send('{"error":"boom"}', 500)
        if mode == "chat_ok":
            return send(json.dumps({"choices": [{"message": {"role": "assistant",
                                                             "content": "PONG"},
                                                 "finish_reason": "stop"}],
                                    "usage": {"completion_tokens_details":
                                              {"reasoning_tokens": 0}}}))
        if mode == "chat_empty":
            return send(json.dumps({"choices": [{"message": {"role": "assistant",
                                                             "content": ""},
                                                 "finish_reason": "stop"}]}))
        if mode == "chat_reasoning_length":
            return send(json.dumps({"choices": [{"message": {"role": "assistant",
                                                             "content": "",
                                                             "reasoning_content": "thinking"},
                                                 "finish_reason": "length"}],
                                    "usage": {"completion_tokens_details":
                                              {"reasoning_tokens": 15}}}))
        if mode == "stream_ok_text":
            chunks = []
            for piece in ["Hel", "lo ", "world"]:
                chunks.append("data: " + json.dumps(
                    {"choices": [{"delta": {"content": piece}}]}) + "\n\n")
            chunks.append("data: [DONE]\n\n")
            return send("".join(chunks), ctype="text/event-stream")
        if mode == "stream_ok_reasoning":
            chunks = ["data: " + json.dumps(
                {"choices": [{"delta": {"reasoning_content": "let me think"}}]}) + "\n\n",
                "data: " + json.dumps(
                    {"choices": [{"delta": {"reasoning_content": " more"}}]}) + "\n\n",
                "data: [DONE]\n\n"]
            return send("".join(chunks), ctype="text/event-stream")
        if mode == "stream_single":
            # 降级成一次性返回（只有 1 个块）⇒ 不算真流式
            return send("data: " + json.dumps(
                {"choices": [{"delta": {"content": "all at once"}}]}) + "\n\ndata: [DONE]\n\n",
                ctype="text/event-stream")
        if mode == "tool_ok":
            return send(json.dumps({"choices": [{"message": {
                "role": "assistant", "content": "",
                "tool_calls": [{"id": "t1", "type": "function",
                                "function": {"name": "get_weather",
                                             "arguments": '{"city": "Beijing"}'}}]}}]}))
        if mode == "tool_none":
            return send(json.dumps({"choices": [{"message": {
                "role": "assistant", "content": "I can't use tools."}}]}))
        if mode == "tool_badargs":
            return send(json.dumps({"choices": [{"message": {
                "role": "assistant", "content": "",
                "tool_calls": [{"id": "t1", "type": "function",
                                "function": {"name": "get_weather",
                                             "arguments": "{not json"}}]}}]}))
        return send('{"error":"unhandled"}', 404)


@pytest.fixture()
def server():
    srv = HTTPServer(("127.0.0.1", 0), _Handler)
    t = threading.Thread(target=srv.serve_forever, daemon=True)
    t.start()
    _Handler.seen = []
    yield srv
    srv.shutdown()


@pytest.fixture()
def root(tmp_path: Path, server) -> Path:
    """隔离 root：provider 指向本地桩，模型已声明。"""
    r = tmp_path / "root"
    r.mkdir(parents=True)
    (r / ".env").write_text("PROBE_KEY=sk-local-probe\n", encoding="utf-8")
    port = server.server_address[1]
    (r / "providers.json").write_text(json.dumps({
        "version": 1,
        "providers": {"probe": {
            "id": "probe", "enabled": True, "models": ["m1"],
            "base_url": f"http://127.0.0.1:{port}/v1/chat/completions",
            "api_key_ref": "env:PROBE_KEY", "metadata": {"display": "probe"}}},
        "fallback_chain": ["probe"],
    }, ensure_ascii=False), encoding="utf-8")
    (r / "models.json").write_text(json.dumps({
        "version": 1,
        "models": {"m1": {"model_id": "m1", "provider_id": "probe",
                          "capabilities": ["chat", "code", "tool_use"],
                          "context_window": 8192, "enabled": True, "metadata": {}}},
    }, ensure_ascii=False), encoding="utf-8")
    return r


# ============================================================ 正向：三能力


def test_chat_pass_and_records_written(root: Path) -> None:
    _Handler.mode = "chat_ok"
    r = CV.verify(root, provider_id="probe", model_id="m1", capability="chat")
    assert r["state"] == "PASS" and r["ok"] is True
    assert r["http_status"] == 200
    assert r["verification_id"].startswith("ver-")
    assert r["evidence_id"].startswith("EVD-")
    # 真发出了请求（不是凭空判定）
    assert _Handler.seen and _Handler.seen[-1]["body"]["model"] == "m1"
    assert _Handler.seen[-1]["auth"] == "Bearer sk-local-probe"


def test_streaming_pass_with_text(root: Path) -> None:
    _Handler.mode = "stream_ok_text"
    r = CV.verify(root, provider_id="probe", model_id="m1", capability="streaming")
    assert r["state"] == "PASS"
    assert r["observed"]["chunks"] >= 2
    assert _Handler.seen[-1]["body"]["stream"] is True


def test_streaming_pass_with_reasoning_only(root: Path) -> None:
    """★ 推理模型只推 reasoning_content 也是真流式（实测 deepseek-flash 就是这样）。"""
    _Handler.mode = "stream_ok_reasoning"
    r = CV.verify(root, provider_id="probe", model_id="m1", capability="streaming")
    assert r["state"] == "PASS"
    assert r["observed"]["text"] == ""
    assert r["observed"]["reasoning_chars"] > 0


def test_tool_calling_pass(root: Path) -> None:
    _Handler.mode = "tool_ok"
    r = CV.verify(root, provider_id="probe", model_id="m1", capability="tool_calling")
    assert r["state"] == "PASS"
    assert r["observed"]["tool_name"] == "get_weather"
    assert "city" in r["observed"]["arguments"]
    # 请求里真的带了 tools
    assert _Handler.seen[-1]["body"]["tools"][0]["function"]["name"] == "get_weather"


# ============================================================ 反向：不许蒙混


def test_chat_success_does_not_imply_tool_calling(root: Path) -> None:
    """★ 铁律：chat 通过 ≠ tool calling 通过。"""
    _Handler.mode = "chat_ok"
    c = CV.verify(root, provider_id="probe", model_id="m1", capability="chat")
    assert c["state"] == "PASS"
    _Handler.mode = "tool_none"      # 同一模型，工具请求不给 tool_calls
    t = CV.verify(root, provider_id="probe", model_id="m1", capability="tool_calling")
    assert t["state"] == "FAIL", "不能用 chat 成功推断工具调用成功"
    assert "tool_calls" in t["why"]


def test_tool_calling_bad_args_is_fail(root: Path) -> None:
    _Handler.mode = "tool_badargs"
    r = CV.verify(root, provider_id="probe", model_id="m1", capability="tool_calling")
    assert r["state"] == "FAIL"


def test_streaming_single_chunk_is_fail(root: Path) -> None:
    """★ 一次性返回（仅 1 块）不算真流式。"""
    _Handler.mode = "stream_single"
    r = CV.verify(root, provider_id="probe", model_id="m1", capability="streaming")
    assert r["state"] == "FAIL"
    assert "分块数 1" in r["why"]


def test_http_error_is_fail_with_evidence(root: Path) -> None:
    _Handler.mode = "http500"
    r = CV.verify(root, provider_id="probe", model_id="m1", capability="chat")
    assert r["state"] == "FAIL"
    assert r["http_status"] == 500
    assert r["evidence_id"].startswith("EVD-")


def test_empty_content_is_fail_not_unknown(root: Path) -> None:
    """真返回空内容 = 能力问题 ⇒ FAIL（不是 UNKNOWN）。"""
    _Handler.mode = "chat_empty"
    r = CV.verify(root, provider_id="probe", model_id="m1", capability="chat")
    assert r["state"] == "FAIL"


def test_finish_reason_length_is_unknown(root: Path) -> None:
    """★ token 用尽未产出正文 ⇒ UNKNOWN（探针额度不足），不冤枉成 FAIL。"""
    _Handler.mode = "chat_reasoning_length"
    r = CV.verify(root, provider_id="probe", model_id="m1", capability="chat")
    assert r["state"] == "UNKNOWN", "finish_reason=length 不该判成能力缺失"
    assert "reasoning_tokens" in r["why"]


def test_unknown_is_never_pass(root: Path) -> None:
    for mode in ("chat_reasoning_length",):
        _Handler.mode = mode
        r = CV.verify(root, provider_id="probe", model_id="m1", capability="chat")
        assert r["state"] != "PASS"
        assert r["ok"] is False


# ============================================================ 参数校验


def test_rejects_unsupported_capability(root: Path) -> None:
    with pytest.raises(CV.CapabilityVerificationError, match="不支持的能力"):
        CV.verify(root, provider_id="probe", model_id="m1", capability="vision")


def test_rejects_unknown_provider(root: Path) -> None:
    with pytest.raises(CV.CapabilityVerificationError, match="不存在"):
        CV.verify(root, provider_id="ghost", model_id="m1", capability="chat")


def test_rejects_model_not_in_provider(root: Path) -> None:
    with pytest.raises(CV.CapabilityVerificationError, match="不在 provider"):
        CV.verify(root, provider_id="probe", model_id="not-listed", capability="chat")


def test_rejects_empty_ids(root: Path) -> None:
    with pytest.raises(CV.CapabilityVerificationError, match="都必填"):
        CV.verify(root, provider_id="", model_id="m1", capability="chat")


# ============================================================ 溯源与查询


def test_every_verification_has_evidence(root: Path) -> None:
    _Handler.mode = "chat_ok"
    r = CV.verify(root, provider_id="probe", model_id="m1", capability="chat")
    from ai_factory_os.services.validation.evidence_store import get_evidence
    evd = get_evidence(root, r["evidence_id"])
    assert evd is not None
    assert r["verification_id"] in evd["verification_refs"]
    assert "PONG" in evd["content"]          # 原始响应真的存进去了
    assert evd["metadata"]["capability"] == "chat"


def test_record_binds_fingerprint_and_suite(root: Path) -> None:
    _Handler.mode = "chat_ok"
    r = CV.verify(root, provider_id="probe", model_id="m1", capability="chat")
    assert r["config_fingerprint"] and len(r["config_fingerprint"]) == 16
    assert r["suite_version"] == CV.SUITE_VERSION
    d = r["verification"]["detail"]
    assert d["config_fingerprint"] == r["config_fingerprint"]
    assert d["suite_version"] == CV.SUITE_VERSION
    assert d["provider_id"] == "probe" and d["model_id"] == "m1"


def test_list_and_latest_status(root: Path) -> None:
    _Handler.mode = "chat_ok"
    CV.verify(root, provider_id="probe", model_id="m1", capability="chat")
    _Handler.mode = "tool_ok"
    CV.verify(root, provider_id="probe", model_id="m1", capability="tool_calling")

    ls = CV.list_verifications(root, provider_id="probe", model_id="m1")
    assert ls["count"] == 2
    assert all(v["verification_type"] == CV.VERIFICATION_TYPE for v in ls["verifications"])

    st = CV.latest_status(root, provider_id="probe", model_id="m1")
    assert st["chat"]["state"] == "PASS"
    assert st["tool_calling"]["state"] == "PASS"
    assert st["streaming"]["state"] == "UNKNOWN", "没验过的能力必须 UNKNOWN"


def test_latest_status_uses_latest_not_history(root: Path) -> None:
    """★ 曾经 PASS、后来 FAIL ⇒ 结论是 FAIL（不拿历史最好成绩充数）。"""
    _Handler.mode = "chat_ok"
    CV.verify(root, provider_id="probe", model_id="m1", capability="chat")
    _Handler.mode = "chat_empty"
    CV.verify(root, provider_id="probe", model_id="m1", capability="chat")
    st = CV.latest_status(root, provider_id="probe", model_id="m1")
    assert st["chat"]["state"] == "FAIL"


# ============================================================ 过期


def test_config_change_makes_result_stale(root: Path) -> None:
    """★ Provider 配置一变，旧结论自动过期 ⇒ verified 回到 UNKNOWN。"""
    _Handler.mode = "chat_ok"
    CV.verify(root, provider_id="probe", model_id="m1", capability="chat")
    assert CV.latest_status(root, provider_id="probe", model_id="m1")["chat"]["state"] == "PASS"

    cfg = json.loads((root / "providers.json").read_text(encoding="utf-8"))
    cfg["providers"]["probe"]["metadata"]["extra_body"] = {"new": 1}
    (root / "providers.json").write_text(json.dumps(cfg, ensure_ascii=False), encoding="utf-8")

    st = CV.latest_status(root, provider_id="probe", model_id="m1")
    assert st["chat"]["state"] == "UNKNOWN", "配置变了还报 PASS 就是骗人"
    assert st["chat"]["stale"] is True
    ls = CV.list_verifications(root, model_id="m1")
    assert ls["verifications"][0]["stale"] is True
    assert any("配置指纹已变" in x for x in ls["verifications"][0]["stale_reasons"])
    # fresh-only 里就不该有它了
    fresh = CV.list_verifications(root, model_id="m1", include_stale=False)
    assert fresh["count"] == 0


def test_base_url_change_makes_result_stale(root: Path) -> None:
    _Handler.mode = "chat_ok"
    CV.verify(root, provider_id="probe", model_id="m1", capability="chat")
    cfg = json.loads((root / "providers.json").read_text(encoding="utf-8"))
    cfg["providers"]["probe"]["base_url"] = "http://127.0.0.1:9/v1/chat/completions"
    (root / "providers.json").write_text(json.dumps(cfg, ensure_ascii=False), encoding="utf-8")
    assert CV.latest_status(root, provider_id="probe", model_id="m1")["chat"]["stale"] is True


def test_fingerprint_never_contains_secret(root: Path) -> None:
    """★ 指纹只含 env:引用名，不含密钥材料。"""
    fp = CV.config_fingerprint(root, "probe", "m1")
    assert "sk-local-probe" not in fp
    assert fp != CV.config_fingerprint(root, "probe", "other-model")  # 模型名参与计算


def test_reverify_after_change_refreshes(root: Path) -> None:
    """配置变了以后**重新验证**，结论应恢复为有效。"""
    _Handler.mode = "chat_ok"
    CV.verify(root, provider_id="probe", model_id="m1", capability="chat")
    cfg = json.loads((root / "providers.json").read_text(encoding="utf-8"))
    cfg["providers"]["probe"]["metadata"]["extra_body"] = {"v": 2}
    (root / "providers.json").write_text(json.dumps(cfg, ensure_ascii=False), encoding="utf-8")
    assert CV.latest_status(root, provider_id="probe", model_id="m1")["chat"]["state"] == "UNKNOWN"
    CV.verify(root, provider_id="probe", model_id="m1", capability="chat")
    st = CV.latest_status(root, provider_id="probe", model_id="m1")
    assert st["chat"]["state"] == "PASS" and st["chat"]["stale"] is False


# ============================================================ 域边界


def test_reuses_single_store_not_new_one(root: Path) -> None:
    """★ 不许出现第二套 Evidence/Verification Store。"""
    src = Path(CV.__file__).read_text(encoding="utf-8")
    assert "verification_store import" in src
    assert "evidence_store import" in src
    assert "class VerificationStore" not in src
    assert "class EvidenceStore" not in src
    # 写入走既有 Store 的 write 入口
    assert "materialize_verification" in src
    assert "materialize_evidence" in src


def test_marked_with_domain_type(root: Path) -> None:
    """本域记录用 verification_type 区分，task_run_id 为空（不伪造任务关联）。"""
    _Handler.mode = "chat_ok"
    r = CV.verify(root, provider_id="probe", model_id="m1", capability="chat")
    v = r["verification"]
    assert v["verification_type"] == "model_capability"
    assert not v.get("task_run_id")
    assert v.get("method", "").startswith("real_probe:")


def test_criteria_documented_for_each_capability() -> None:
    for cap in CV.CAPABILITIES:
        assert CV.CRITERIA.get(cap), f"{cap} 缺判据说明"
