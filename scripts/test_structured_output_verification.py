"""Structured Output / JSON 能力验证 —— 契约测试（Capability Verification v1.1）。

## 本轮的核心裁决：三种 JSON 能力**不能混为一谈**

    json_prompt       只在 prompt 里要求 JSON     服务端无任何约束
    json_mode         response_format=json_object  保证"是合法 JSON"，不保证字段
    structured_output response_format=json_schema  必须**通过独立 Schema 校验**

关键规则（本文件守着）：
    ① json_prompt PASS 不得升级为 json_mode PASS
    ② json_mode PASS 不得升级为 structured_output PASS
    ③ HTTP 200 / 能 parse 都不等于 Schema 通过
    ④ Provider 不支持 json_schema ⇒ INCONCLUSIVE（不是 FAIL，也不是 PASS）
       细因留在 error_category=unsupported
    ⑤ token 用尽（finish_reason=length）⇒ UNKNOWN，不冤枉成能力缺失
    ⑥ Schema / 提示变化 ⇒ 旧 PASS 过期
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


class _H(BaseHTTPRequestHandler):
    """可切换模式的 HTTP 桩；记录请求体。"""

    mode = "json_ok"
    seen: list[dict] = []

    def log_message(self, *a):
        pass

    def do_POST(self):  # noqa: N802
        n = int(self.headers.get("Content-Length") or 0)
        body = json.loads(self.rfile.read(n) or b"{}")
        type(self).seen.append({"body": body,
                                "auth": self.headers.get("Authorization", "")})
        m = type(self).mode

        def send(payload: str, code: int = 200):
            raw = payload.encode("utf-8")
            self.send_response(code)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

        def chat(content: str, finish: str = "stop"):
            return send(json.dumps({"choices": [{"message": {"role": "assistant",
                                                             "content": content},
                                                 "finish_reason": finish}],
                                    "usage": {}}))

        good = {"city": "Beijing", "temp_c": 21, "conditions": "sunny"}

        # ---- json_schema 不支持（模拟 DeepSeek 真实行为）
        if m == "schema_unsupported":
            if body.get("response_format", {}).get("type") == "json_schema":
                return send(json.dumps({"error": {"message":
                                                  "This response_format type is unavailable now"}}),
                            400)
            return chat(json.dumps(good))
        # ---- 支持 json_schema 的 Provider
        if m == "schema_ok_but_wrong":
            # 声称支持，但返回不符合 Schema（缺 required + 多字段）
            if body.get("response_format", {}).get("type") == "json_schema":
                return chat(json.dumps({"city": "Beijing", "extra": 1}))
            return chat(json.dumps(good))
        if m == "schema_type_error":
            if body.get("response_format", {}).get("type") == "json_schema":
                return chat(json.dumps({"city": "Beijing", "temp_c": "warm",
                                        "conditions": "sunny"}))
            return chat(json.dumps(good))
        if m == "schema_enum_violation":
            if body.get("response_format", {}).get("type") == "json_schema":
                return chat(json.dumps({"city": "Beijing", "temp_c": 21,
                                        "conditions": "hurricane"}))
            return chat(json.dumps(good))
        if m == "schema_extra_field":
            if body.get("response_format", {}).get("type") == "json_schema":
                return chat(json.dumps({"city": "Beijing", "temp_c": 21,
                                        "conditions": "sunny", "humidity": 40}))
            return chat(json.dumps(good))
        if m == "schema_bool_as_int":
            if body.get("response_format", {}).get("type") == "json_schema":
                return chat(json.dumps({"city": "Beijing", "temp_c": True,
                                        "conditions": "sunny"}))
            return chat(json.dumps(good))
        if m == "invalid_json":
            return chat("{city: Beijing, temp_c: 21")
        if m == "empty":
            return chat("")
        if m == "length_cut":
            return chat("", "length")
        if m == "http401":
            return send('{"error":"unauthorized"}', 401)
        if m == "http500":
            return send('{"error":"boom"}', 500)
        if m == "fenced":
            return chat("```json\n" + json.dumps(good) + "\n```")
        # 默认：三种请求都返回合法 JSON
        return chat(json.dumps(good))


@pytest.fixture()
def server():
    srv = HTTPServer(("127.0.0.1", 0), _H)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    _H.seen = []
    yield srv
    srv.shutdown()


@pytest.fixture()
def root(tmp_path: Path, server) -> Path:
    r = tmp_path / "root"
    r.mkdir(parents=True)
    (r / ".env").write_text("K=sk-test\n", encoding="utf-8")
    port = server.server_address[1]
    (r / "providers.json").write_text(json.dumps({
        "version": 1,
        "providers": {"p": {"id": "p", "enabled": True, "models": ["m"],
                            "base_url": f"http://127.0.0.1:{port}/v1/chat/completions",
                            "api_key_ref": "env:K", "metadata": {}}},
        "fallback_chain": ["p"],
    }), encoding="utf-8")
    (r / "models.json").write_text(json.dumps({
        "version": 1,
        "models": {"m": {"model_id": "m", "provider_id": "p",
                         "capabilities": ["chat"], "context_window": 8192,
                         "enabled": True, "metadata": {}}},
    }), encoding="utf-8")
    return r


# ============================================================ Schema 校验器本身


def test_validator_accepts_good() -> None:
    assert CV.validate_json_schema(
        {"city": "B", "temp_c": 21, "conditions": "sunny"}, CV.TEST_SCHEMA) == []


def test_validator_rejects_missing_required() -> None:
    errs = CV.validate_json_schema({"city": "B"}, CV.TEST_SCHEMA)
    assert any("required" in e or "缺" in e for e in errs)


def test_validator_rejects_wrong_type() -> None:
    errs = CV.validate_json_schema(
        {"city": "B", "temp_c": "warm", "conditions": "sunny"}, CV.TEST_SCHEMA)
    assert any("temp_c" in e for e in errs)


def test_validator_rejects_extra_field() -> None:
    errs = CV.validate_json_schema(
        {"city": "B", "temp_c": 1, "conditions": "sunny", "x": 1}, CV.TEST_SCHEMA)
    assert any("多余字段" in e for e in errs)


def test_validator_rejects_enum_violation() -> None:
    errs = CV.validate_json_schema(
        {"city": "B", "temp_c": 1, "conditions": "hurricane"}, CV.TEST_SCHEMA)
    assert any("enum" in e for e in errs)


def test_validator_rejects_bool_as_integer() -> None:
    """★ bool 是 int 子类 —— 不排除的话 true 会被当成合法 integer。"""
    errs = CV.validate_json_schema(
        {"city": "B", "temp_c": True, "conditions": "sunny"}, CV.TEST_SCHEMA)
    assert any("temp_c" in e for e in errs), "True 不该被当作 integer"


def test_validator_rejects_unknown_type() -> None:
    """不支持的 schema 关键字 ⇒ 拒绝猜测（宁可失真报错，不可漏判）。"""
    errs = CV.validate_json_schema(1, {"type": "quantum"})
    assert errs and "不支持" in errs[0]


# ============================================================ 三能力真实路径


def test_json_mode_pass(root: Path) -> None:
    _H.mode = "json_ok"
    r = CV.verify(root, provider_id="p", model_id="m", capability="json_mode")
    assert r["state"] == "PASS"
    assert _H.seen[-1]["body"]["response_format"] == {"type": "json_object"}


def test_structured_output_pass_when_schema_respected(root: Path) -> None:
    _H.mode = "json_ok"
    r = CV.verify(root, provider_id="p", model_id="m", capability="structured_output")
    assert r["state"] == "PASS"
    body = _H.seen[-1]["body"]
    assert body["response_format"]["type"] == "json_schema"
    assert body["response_format"]["json_schema"]["schema"] == CV.TEST_SCHEMA
    assert r["observed"]["schema_errors"] == []


def test_json_prompt_pass(root: Path) -> None:
    _H.mode = "json_ok"
    r = CV.verify(root, provider_id="p", model_id="m", capability="json_prompt")
    assert r["state"] == "PASS"
    assert "response_format" not in _H.seen[-1]["body"], "对照组不该带 response_format"


# ============================================================ ★ 不许互相升级


def test_json_prompt_pass_not_upgraded_to_json_mode(root: Path) -> None:
    """★ prompt 让模型吐 JSON 成功 ≠ 服务端 JSON Mode 可用。"""
    _H.mode = "json_ok"
    p = CV.verify(root, provider_id="p", model_id="m", capability="json_prompt")
    assert p["state"] == "PASS"
    _H.mode = "schema_unsupported"      # 该桩对 json_object 也返回合法 JSON
    # 关键：json_prompt 的 PASS 没让 json_mode 自动 PASS —— 仍是独立记录
    st = CV.latest_status(root, provider_id="p", model_id="m")
    assert st["json_mode"]["state"] == "UNKNOWN", "没验过 json_mode 就不能有结论"


def test_json_mode_pass_not_upgraded_to_structured(root: Path) -> None:
    """★ 合法 JSON ≠ 符合 Schema。这条是任务书 2.5 的核心。"""
    _H.mode = "schema_ok_but_wrong"     # json_object 返回 good；json_schema 返回缺字段
    jm = CV.verify(root, provider_id="p", model_id="m", capability="json_mode")
    so = CV.verify(root, provider_id="p", model_id="m", capability="structured_output")
    assert jm["state"] == "PASS"
    assert so["state"] == "FAIL", "json_mode PASS 不得让 structured_output PASS"


def test_structured_output_fail_on_missing_required(root: Path) -> None:
    _H.mode = "schema_ok_but_wrong"
    r = CV.verify(root, provider_id="p", model_id="m", capability="structured_output")
    assert r["state"] == "FAIL"
    assert r["observed"]["schema_errors"]


def test_structured_output_fail_on_type_error(root: Path) -> None:
    _H.mode = "schema_type_error"
    r = CV.verify(root, provider_id="p", model_id="m", capability="structured_output")
    assert r["state"] == "FAIL"


def test_structured_output_fail_on_enum(root: Path) -> None:
    _H.mode = "schema_enum_violation"
    r = CV.verify(root, provider_id="p", model_id="m", capability="structured_output")
    assert r["state"] == "FAIL"


def test_structured_output_fail_on_extra_field(root: Path) -> None:
    _H.mode = "schema_extra_field"
    r = CV.verify(root, provider_id="p", model_id="m", capability="structured_output")
    assert r["state"] == "FAIL"
    assert any("多余字段" in e for e in r["observed"]["schema_errors"])


def test_structured_output_fail_on_bool_in_int(root: Path) -> None:
    _H.mode = "schema_bool_as_int"
    r = CV.verify(root, provider_id="p", model_id="m", capability="structured_output")
    assert r["state"] == "FAIL"


# ============================================================ 失败分类


def test_invalid_json_is_fail(root: Path) -> None:
    _H.mode = "invalid_json"
    for cap in ("json_mode", "structured_output"):
        r = CV.verify(root, provider_id="p", model_id="m", capability=cap)
        assert r["state"] == "FAIL", cap


def test_empty_response_is_fail(root: Path) -> None:
    _H.mode = "empty"
    r = CV.verify(root, provider_id="p", model_id="m", capability="json_mode")
    assert r["state"] == "FAIL"


def test_length_cut_is_unknown(root: Path) -> None:
    """★ token 用尽 ⇒ UNKNOWN（探针额度不足），不判 FAIL。"""
    _H.mode = "length_cut"
    for cap in ("json_mode", "structured_output", "json_prompt"):
        r = CV.verify(root, provider_id="p", model_id="m", capability=cap)
        assert r["state"] == "UNKNOWN", cap


def test_unsupported_provider_is_inconclusive(root: Path) -> None:
    """★ Provider 不支持 json_schema ⇒ INCONCLUSIVE + error_category=unsupported。

    Store 状态集不含 UNSUPPORTED（不得扩展冻结契约），
    但必须与普通 FAIL 区分开 —— 事实是"这家没提供"，不是"模型不能做"。
    """
    _H.mode = "schema_unsupported"
    r = CV.verify(root, provider_id="p", model_id="m", capability="structured_output")
    assert r["state"] == "INCONCLUSIVE"
    assert r["state"] != "PASS"
    assert r["verification"]["detail"]["error_category"] == "unsupported"
    assert "不支持" in r["why"]


def test_http_auth_and_500_are_fail(root: Path) -> None:
    for mode in ("http401", "http500"):
        _H.mode = mode
        r = CV.verify(root, provider_id="p", model_id="m", capability="json_mode")
        assert r["state"] == "FAIL"
        assert r["http_status"] in (401, 500)


def test_fenced_json_tolerated(root: Path) -> None:
    """```json 围栏可容忍（不是宽松修补，只是剥壳）。"""
    _H.mode = "fenced"
    r = CV.verify(root, provider_id="p", model_id="m", capability="structured_output")
    assert r["state"] == "PASS"


# ============================================================ 证据与指纹


def test_schema_fingerprint_recorded(root: Path) -> None:
    _H.mode = "json_ok"
    r = CV.verify(root, provider_id="p", model_id="m", capability="structured_output")
    assert r["schema_fingerprint"] and len(r["schema_fingerprint"]) == 16
    assert r["verification"]["detail"]["schema_fingerprint"] == r["schema_fingerprint"]
    assert r["evidence"]["metadata"]["schema_fingerprint"] == r["schema_fingerprint"]


def test_json_capabilities_have_schema_fp_chat_does_not(root: Path) -> None:
    _H.mode = "json_ok"
    a = CV.verify(root, provider_id="p", model_id="m", capability="json_mode")
    b = CV.verify(root, provider_id="p", model_id="m", capability="chat")
    assert a["schema_fingerprint"], "JSON 类能力必须有 schema 指纹"
    assert b["schema_fingerprint"] == "", "chat 与 Schema 无关，不该有"


def test_evidence_has_finish_reason(root: Path) -> None:
    _H.mode = "json_ok"
    r = CV.verify(root, provider_id="p", model_id="m", capability="json_mode")
    assert r["verification"]["detail"]["finish_reason"] == "stop"


def test_secret_not_leaked(root: Path) -> None:
    _H.mode = "json_ok"
    r = CV.verify(root, provider_id="p", model_id="m", capability="structured_output")
    assert "sk-test" not in json.dumps(r, ensure_ascii=False)


def test_every_result_has_verification_and_evidence(root: Path) -> None:
    _H.mode = "schema_ok_but_wrong"
    for cap in ("json_mode", "structured_output", "json_prompt"):
        r = CV.verify(root, provider_id="p", model_id="m", capability=cap)
        assert r["verification_id"].startswith("ver-")
        assert r["evidence_id"].startswith("EVD-")


# ============================================================ 过期


def test_schema_change_makes_old_result_stale(root: Path) -> None:
    """★ 测试 Schema 变了 ⇒ 旧 PASS 不再对应当前条件，必须过期。"""
    _H.mode = "json_ok"
    r = CV.verify(root, provider_id="p", model_id="m", capability="structured_output")
    assert CV.latest_status(root, provider_id="p", model_id="m")["structured_output"]["state"] == "PASS"

    original = CV.TEST_SCHEMA
    try:
        CV.TEST_SCHEMA = dict(original, required=["city", "temp_c", "conditions", "humidity"])
        st = CV.latest_status(root, provider_id="p", model_id="m")
        assert st["structured_output"]["state"] == "UNKNOWN"
        assert st["structured_output"]["stale"] is True
    finally:
        CV.TEST_SCHEMA = original


def test_suite_version_bump_invalidates(root: Path) -> None:
    _H.mode = "json_ok"
    CV.verify(root, provider_id="p", model_id="m", capability="json_mode")
    original = CV.SUITE_VERSION
    try:
        CV.SUITE_VERSION = "9.9.9"
        st = CV.latest_status(root, provider_id="p", model_id="m")
        assert st["json_mode"]["state"] == "UNKNOWN"
        assert any("套件版本" in x for x in st["json_mode"]["why"].split("; "))
    finally:
        CV.SUITE_VERSION = original


# ============================================================ 三态互不污染


def test_three_json_capabilities_independent(root: Path) -> None:
    """★ 三种能力各自独立出结论，一条 PASS 不带动其它。"""
    _H.mode = "schema_ok_but_wrong"
    CV.verify(root, provider_id="p", model_id="m", capability="json_mode")
    CV.verify(root, provider_id="p", model_id="m", capability="structured_output")
    st = CV.latest_status(root, provider_id="p", model_id="m")
    assert st["json_mode"]["state"] == "PASS"
    assert st["structured_output"]["state"] == "FAIL"
    assert st["json_prompt"]["state"] == "UNKNOWN"


def test_capability_list_covers_three_flavors() -> None:
    for c in ("json_prompt", "json_mode", "structured_output"):
        assert c in CV.CAPABILITIES
        assert c in CV.CRITERIA


def test_test_schema_has_no_business_data() -> None:
    """测试 Schema/提示必须无敏感业务数据。"""
    blob = json.dumps(CV.TEST_SCHEMA) + CV.TEST_PROMPT
    for bad in ("sk-", "password", "token", "@", "internal"):
        assert bad not in blob.lower() or bad == "@"
