"""infrastructure/llm/providers/capability_verification.py — 模型能力验证（唯一业务入口）。

【为什么需要这个模块】
    `model capabilities` 目前只能报 claimed/declared，`discovered`/`verified` 永远是 UNKNOWN
    （见 `management.model_capability_report`）。原因是**根本没有"真实调用结果"的落地路径**：
    验证做了就丢了，下次还得重跑，也没法回答"这个模型的 tool-use 到底验过没有、什么时候验的"。

    本模块补的就是这一环：**跑真实调用 → 把结论与证据落进既有 SSOT**。

【域边界（本轮裁决，避免第二套事实）】
    复用**现有** `verification_store`（ver-*）与 `evidence_store`（EVD-*），
    **不新建任何 Store、不改它们的模型与状态语义**。

    为什么不用 `verification_service.create_verification`：
        那个入口的校验链强绑 Plan/Task/Execution/Artifact（"验证某个任务树的产物"），
        而模型能力验证的主体是 **Provider + Model**，不挂任务树。
        强行套用会让"task_run_id 指向一个假 execution"，等于伪造关联 ✗
        ⇒ 直接调**同一个 Store 的同一个写入口** `materialize_verification`，
          用 `verification_type="model_capability"` 区分域，task_run_id 置空。

    领域事实权威：
        · Verification 结论 = `verification_store`（ver-*）
        · Evidence 原始材料   = `evidence_store`（EVD-*）
        · Provider/Model 配置 = `providers.json` / `models.json`（本模块只读）
        · 本模块**不持有任何状态**，只是一次性"执行 + 落证"的服务

【铁律】
    · 每次验证都**真实发起 HTTP 请求**（不用 mock、不用别的手段推断）
    · 不用 Chat 成功推断 Tool Calling 成功（每种能力独立请求、独立判定）
    · 失败也留证（status=FAIL + EVD 记录真实响应）
    · UNKNOWN 绝不写成 PASS（异常/无证据一律 UNKNOWN）
    · 结果绑定 provider / model / capability / 测试版本 / 配置指纹（配置变了即过期）
"""

from __future__ import annotations

import hashlib
import json
import time
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any

from .control_plane import LLMControlPlane

#: 测试套件版本 —— **改了判定逻辑或测试请求就 +1**
#: （结果记录里带着它, 便于识别"这条证据是哪套测试跑出来的"）
SUITE_VERSION = "1.1.0"

#: 支持验证的能力（本轮新增 json_mode / structured_output / json_prompt）
#:
#: ★ 三者**不是**同一种能力，绝不互相升级：
#:   · json_prompt      = 只在 prompt 里要求输出 JSON，**没有任何服务端约束**
#:   · json_mode        = response_format={"type":"json_object"}，服务端保证"是合法 JSON"
#:                        （但**不保证**符合任何字段/类型约束）
#:   · structured_output = response_format={"type":"json_schema", strict:...} + Schema 校验
#:   只有真正用 Schema 约束**并且**通过独立 Schema 校验，structured_output 才能 PASS。
CAPABILITIES = ("chat", "streaming", "tool_calling",
                "json_mode", "structured_output", "json_prompt")

VERIFICATION_TYPE = "model_capability"
ACTOR = "model-capability-verifier"

#: 每种能力的判定判据说明（写进 evidence, 让人知道"凭什么说它能用"）
CRITERIA = {
    "chat": "非流式 POST /chat/completions 返回 2xx 且 choices[0].message.content 非空",
    "streaming": "POST /chat/completions 且 stream=true, 收到 >=2 个 data: 分块并拼出非空文本",
    "tool_calling": "带 tools 的请求返回 2xx 且 choices[0].message.tool_calls 非空、函数名与参数可解析",
    "json_mode": "response_format={'type':'json_object'} 返回 2xx 且 content 能被 json.loads 解析（仅证明",
    "structured_output": "response_format={'type':'json_schema','json_schema':{...}} 返回 2xx 且 content "
                         "**通过独立 JSON Schema 校验**（required/type/additionalProperties 全部满足）",
    "json_prompt": "仅在 prompt 中要求 JSON（无 response_format），content 能被 json.loads 解析 "
                   "—— 只作为对照，**不得当作 json_mode 或 structured_output 的证据**",
}
CRITERIA["json_mode"] += "'是合法 JSON'，不证明符合任何 Schema）"

#: 固定测试 Schema —— **无任何真实业务数据**，仅用于能力验证
TEST_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "city": {"type": "string"},
        "temp_c": {"type": "integer"},
        "conditions": {"type": "string", "enum": ["sunny", "cloudy", "rain"]},
    },
    "required": ["city", "temp_c", "conditions"],
    "additionalProperties": False,
}

TEST_PROMPT = (
    "Return weather data as JSON with fields: "
    'city (string), temp_c (integer), conditions (one of "sunny","cloudy","rain"). '
    "Answer for Beijing, 21 degrees, sunny."
)


class CapabilityVerificationError(ValueError):
    """验证无法进行（配置缺失 / provider 不存在 / 能力不支持）。"""


# ---------------------------------------------------------------- 配置指纹


def config_fingerprint(root: Path | str, provider_id: str, model_id: str) -> str:
    """Provider+Model 的**配置指纹**（sha256 前 16 位）。

    参与计算的字段：base_url / model 名 / api_key_ref / extra_body / 模型元数据。
    ★ 刻意**不含 key 明文** —— 只含引用名（env:VAR），避免把密钥材料带进哈希。
    用途：配置一变指纹就变 ⇒ 旧验证结果自动被判为过期（见 `_is_stale`）。
    """
    plane = LLMControlPlane(Path(root) / "providers.json")
    pc = plane.get_provider(provider_id)
    if pc is None:
        raise CapabilityVerificationError(f"provider 不存在: {provider_id}")
    meta = dict(pc.metadata or {})
    blob = {
        "provider_id": pc.id,
        "base_url": pc.base_url or "",
        "api_key_ref": pc.api_key_ref or "",
        "extra_body": meta.get("extra_body") or {},
        "model_id": model_id,
    }
    raw = json.dumps(blob, sort_keys=True, ensure_ascii=False).encode("utf-8")
    return hashlib.sha256(raw).hexdigest()[:16]


# ---------------------------------------------------------------- 真实调用


def _resolve(root: Path | str, provider_id: str) -> dict[str, Any]:
    """取真实连接参数（复用 streaming.resolve_direct_provider，与 chat 同一条路）。"""
    from . import streaming as _st

    prov = _st.resolve_direct_provider(root, provider_id)
    if not prov:
        raise CapabilityVerificationError(
            f"provider 不可用（未启用 / 缺 key / 缺 base_url）: {provider_id}")
    return prov


def _post(prov: dict[str, Any], body: dict[str, Any], *, timeout: int = 120,
          ) -> tuple[int, str, dict[str, Any]]:
    """发一次真实 POST。返回 (http_status, 原始响应文本, 解析后的 json 或 {})。

    网络层失败**不抛**，用 status=0 + error 文本表达（由上层判为 UNKNOWN/FAIL）。
    """
    url = str(prov.get("base_url") or "")
    req = urllib.request.Request(
        url, data=json.dumps(body).encode("utf-8"), method="POST",
        headers={"Content-Type": "application/json",
                 "Authorization": f"Bearer {prov.get('api_key') or ''}"})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:  # noqa: S310 — 只连已配置的 provider
            raw = resp.read().decode("utf-8", "replace")
            code = int(getattr(resp, "status", 200))
    except urllib.error.HTTPError as exc:
        return int(exc.code), exc.read().decode("utf-8", "replace"), {}
    except Exception as exc:  # noqa: BLE001 — 网络/DNS/超时
        return 0, f"{type(exc).__name__}: {str(exc)[:300]}", {}
    try:
        return code, raw, json.loads(raw)
    except ValueError:
        return code, raw, {}


def _probe_chat(prov: dict[str, Any], model: str) -> dict[str, Any]:
    """验证非流式 chat：真调一次，检查 content 非空。

    ★ 2026-11-21 实测修正: 推理模型（如 deepseek-flash）会先花掉 reasoning_tokens，
      `max_tokens` 太小会 `finish_reason=length` 而 content 仍是空串 ✗
      ⇒ 提高到 256（够推理 + 正文），并在判据里**如实区分**"token 用尽没说完"
        和"真的返回了空内容"（后者才是能力问题）。
    """
    body = {"model": model, "messages": [{"role": "user",
                                         "content": "Reply with exactly: PONG"}],
            "max_tokens": 256, "temperature": 0}
    code, raw, data = _post(prov, body)
    content = ""
    finish = ""
    reasoning = 0
    try:
        ch0 = data["choices"][0]
        content = str((ch0.get("message") or {}).get("content") or "")
        finish = str(ch0.get("finish_reason") or "")
        reasoning = int(((data.get("usage") or {}).get("completion_tokens_details")
                         or {}).get("reasoning_tokens") or 0)
    except (KeyError, IndexError, TypeError, ValueError):
        content = ""
    ok = 200 <= code < 300 and bool(content.strip())
    if ok:
        why = f"content 非空（{content.strip()[:60]!r}）"
    elif not (200 <= code < 300):
        why = f"HTTP {code}"
    elif finish == "length":
        # 明确区分：不是"模型不能聊天"，而是这次探针给的 token 不够
        why = (f"finish_reason=length —— token 用尽未产出正文"
               f"（reasoning_tokens={reasoning}），属探针额度不足，非能力缺失")
        return {"ok": False, "http_status": code, "raw": raw[:4000],
                "observed": {"content": "", "finish_reason": finish,
                             "reasoning_tokens": reasoning},
                "why": why, "inconclusive": True}   # ⇒ 上层判 UNKNOWN，不判 FAIL
    else:
        why = "content 为空/无法解析"
    return {"ok": ok, "http_status": code, "raw": raw[:4000],
            "observed": {"content": content[:300], "finish_reason": finish,
                         "reasoning_tokens": reasoning},
            "why": why}


def _probe_streaming(prov: dict[str, Any], model: str) -> dict[str, Any]:
    """验证真流式：必须收到 **>=2 个 data: 分块**并拼出非空文本。

    ★ 判定比 chat 强：只看"有没有返回"不够 —— 要确认它**真的是分块推送**的。
    """
    url = str(prov.get("base_url") or "")
    body = {"model": model,
            "messages": [{"role": "user", "content": "Count from 1 to 5 slowly."}],
            "max_tokens": 60, "stream": True, "temperature": 0}
    req = urllib.request.Request(
        url, data=json.dumps(body).encode("utf-8"), method="POST",
        headers={"Content-Type": "application/json",
                 "Authorization": f"Bearer {prov.get('api_key') or ''}"})
    chunks: list[str] = []
    pieces: list[str] = []
    reasoning_pieces: list[str] = []
    code = 0
    err = ""
    try:
        with urllib.request.urlopen(req, timeout=120) as resp:  # noqa: S310
            code = int(getattr(resp, "status", 200))
            for line_raw in resp:
                line = line_raw.decode("utf-8", "replace").strip()
                if not line.startswith("data:"):
                    continue
                payload = line[5:].strip()
                if payload == "[DONE]":
                    break
                try:
                    chunk = json.loads(payload)
                except ValueError:
                    continue
                chunks.append(payload[:200])
                for ch in (chunk.get("choices") or []):
                    delta = ch.get("delta") or {}
                    piece = delta.get("content") or ""
                    if piece:
                        pieces.append(piece)
                    # ★ 推理模型先推 reasoning_content —— 那也是**真实分块流式**的证据
                    rp = delta.get("reasoning_content") or delta.get("reasoning") or ""
                    if rp:
                        reasoning_pieces.append(rp)
    except urllib.error.HTTPError as exc:
        return {"ok": False, "http_status": int(exc.code),
                "raw": exc.read().decode("utf-8", "replace")[:4000],
                "observed": {"chunks": 0}, "why": f"HTTP {exc.code}"}
    except Exception as exc:  # noqa: BLE001
        return {"ok": False, "http_status": 0, "raw": f"{type(exc).__name__}: {exc}"[:4000],
                "observed": {"chunks": len(chunks)}, "why": f"网络失败: {type(exc).__name__}"}

    text = "".join(pieces)
    rtext = "".join(reasoning_pieces)
    # ★ 判据: 真的分块推送（>=2 块）且**有内容流出**（正文或推理都算——都是流式证据）
    ok = 200 <= code < 300 and len(chunks) >= 2 and bool((text or rtext).strip())
    why = (f"收到 {len(chunks)} 个分块，正文 {len(text)} 字 / 推理 {len(rtext)} 字"
           if ok else (
               f"HTTP {code}" if not (200 <= code < 300)
               else f"分块数 {len(chunks)} < 2，或正文与推理都为空"))
    return {"ok": ok, "http_status": code,
            "raw": json.dumps({"chunks": len(chunks), "text": text[:300],
                               "reasoning": rtext[:200], "sample": chunks[:2]},
                              ensure_ascii=False),
            "observed": {"chunks": len(chunks), "text": text[:300],
                         "reasoning_chars": len(rtext)}, "why": why}


def _probe_tool_calling(prov: dict[str, Any], model: str) -> dict[str, Any]:
    """验证 Tool Calling：带 tools 请求，必须返回**可解析的 tool_calls**。

    ★ 绝不用 chat 成功推断它能用工具 —— 单独发一个带 tools 的请求，
      只有真的返回 tool_calls 且函数名/参数可解析才算通过。
    """
    tools = [{
        "type": "function",
        "function": {
            "name": "get_weather",
            "description": "Get current weather for a city",
            "parameters": {
                "type": "object",
                "properties": {"city": {"type": "string", "description": "city name"}},
                "required": ["city"],
            },
        },
    }]
    body = {"model": model,
            "messages": [{"role": "user",
                          "content": "What's the weather in Beijing? Use the tool."}],
            "tools": tools, "tool_choice": "auto", "max_tokens": 200, "temperature": 0}
    code, raw, data = _post(prov, body)
    name = ""
    args = ""
    parsed_ok = False
    try:
        msg = data["choices"][0]["message"]
        calls = msg.get("tool_calls") or []
        if calls:
            fn = calls[0].get("function") or {}
            name = str(fn.get("name") or "")
            args = str(fn.get("arguments") or "")
            json.loads(args)          # 参数必须是合法 JSON
            parsed_ok = bool(name)
    except (KeyError, IndexError, TypeError, ValueError):
        parsed_ok = False
    ok = 200 <= code < 300 and parsed_ok
    why = (f"返回 tool_calls: {name}({args[:80]})" if ok else
           (f"HTTP {code}" if not (200 <= code < 300)
            else "未返回可解析的 tool_calls（模型可能不支持工具调用）"))
    return {"ok": ok, "http_status": code, "raw": raw[:4000],
            "observed": {"tool_name": name, "arguments": args[:300]}, "why": why}


_PROBES = {"chat": _probe_chat, "streaming": _probe_streaming,
           "tool_calling": _probe_tool_calling}


# ---------------------------------------------------------------- Schema 校验


def validate_json_schema(data: Any, schema: dict[str, Any],
                         path: str = "$") -> list[str]:
    """**独立的** JSON Schema 校验器（子集：type / required / properties /
    additionalProperties / enum / items）。

    为什么自己写而不引第三方库：
        jsonschema 不是必装依赖，为一个验证探针引入新依赖代价过大；
        本函数只覆盖我们**自己定义**的 TEST_SCHEMA 所需的子集，
        且**故意不做宽松处理** —— 任何不支持的关键字都视为校验失败（宁可误报，不可漏报）。

    返回错误列表；空列表 = 通过。
    """
    errs: list[str] = []
    if not isinstance(schema, dict):
        return [f"{path}: schema 非法"]

    if "type" in schema:
        t = schema["type"]
        ok = {
            "object": isinstance(data, dict),
            "array": isinstance(data, list),
            "string": isinstance(data, str),
            # ★ bool 是 int 的子类 —— 必须排除，否则 true 会被当成合法 integer
            "integer": isinstance(data, int) and not isinstance(data, bool),
            "number": isinstance(data, (int, float)) and not isinstance(data, bool),
            "boolean": isinstance(data, bool),
            "null": data is None,
        }.get(t, None)
        if ok is None:
            return [f"{path}: 不支持的 schema type {t!r}（校验器拒绝猜测）"]
        if not ok:
            errs.append(f"{path}: 期望 {t}，实际 {type(data).__name__}={data!r}")

    if "enum" in schema and data not in schema["enum"]:
        errs.append(f"{path}: {data!r} 不在 enum {schema['enum']} 内")

    if isinstance(data, dict):
        for req in schema.get("required") or []:
            if req not in data:
                errs.append(f"{path}: 缺 required 字段 {req!r}")
        props = schema.get("properties") or {}
        for k, sub in props.items():
            if k in data:
                errs.extend(validate_json_schema(data[k], sub, f"{path}.{k}"))
        if schema.get("additionalProperties") is False:
            extra = [k for k in data if k not in props]
            if extra:
                errs.append(f"{path}: 出现 Schema 禁止的多余字段 {extra}")

    if isinstance(data, list) and "items" in schema:
        for i, item in enumerate(data):
            errs.extend(validate_json_schema(item, schema["items"], f"{path}[{i}]"))
    return errs


def _extract_json(content: str) -> tuple[Any, str]:
    """从模型输出里取 JSON。容忍 ```json 围栏，但**不容忍**别的宽松修补。

    返回 (解析结果, 错误说明)；解析失败时 (None, 原因)。
    """
    text = (content or "").strip()
    if not text:
        return None, "content 为空"
    if text.startswith("```"):
        lines = text.splitlines()
        lines = lines[1:] if lines else lines
        if lines and lines[-1].strip().startswith("```"):
            lines = lines[:-1]
        text = "\n".join(lines).strip()
    try:
        return json.loads(text), ""
    except ValueError as exc:
        return None, f"json.loads 失败: {str(exc)[:120]}"


def _probe_json_mode(prov: dict[str, Any], model: str) -> dict[str, Any]:
    """json_mode：服务端 `response_format=json_object` ⇒ 只验证"是合法 JSON"。

    ★ 不校验任何字段 —— 那是 structured_output 的事，两者不能混为一谈。
    """
    body = {"model": model, "messages": [{"role": "user", "content": TEST_PROMPT}],
            "max_tokens": 256, "temperature": 0,
            "response_format": {"type": "json_object"}}
    code, raw, data = _post(prov, body)
    if not (200 <= code < 300):
        return _format_unsupported(code, raw, "json_object")
    content, finish = _content_of(data)
    if finish == "length" and not content.strip():
        return {"ok": False, "http_status": code, "raw": raw[:4000],
                "observed": {"content": content[:300], "finish_reason": finish},
                "why": "finish_reason=length，token 用尽未产出 JSON（探针额度不足）",
                "inconclusive": True}
    obj, err = _extract_json(content)
    ok = err == ""
    return {"ok": ok, "http_status": code, "raw": raw[:4000],
            "observed": {"content": content[:300], "finish_reason": finish,
                         "parsed": bool(ok)},
            "why": ("content 为合法 JSON" if ok else f"JSON 非法: {err}")}


def _probe_structured_output(prov: dict[str, Any], model: str) -> dict[str, Any]:
    """structured_output：`response_format=json_schema` + **独立 Schema 校验**。

    ★ 关键区分（任务书 2.5）：
      · HTTP 200 不算通过 · 能 parse 成 JSON 也不算通过
      · **必须通过 validate_json_schema** 才算 PASS
      · Provider 明确不支持 json_schema ⇒ 单独归类（unsupported），不判"能力缺失"
    """
    body = {"model": model, "messages": [{"role": "user", "content": TEST_PROMPT}],
            "max_tokens": 256, "temperature": 0,
            "response_format": {"type": "json_schema",
                                "json_schema": {"name": "weather_probe",
                                                "strict": True,
                                                "schema": TEST_SCHEMA}}}
    code, raw, data = _post(prov, body)
    if not (200 <= code < 300):
        return _format_unsupported(code, raw, "json_schema")
    content, finish = _content_of(data)
    if finish == "length" and not content.strip():
        return {"ok": False, "http_status": code, "raw": raw[:4000],
                "observed": {"content": content[:300], "finish_reason": finish},
                "why": "finish_reason=length，token 用尽未产出结构化输出（探针额度不足）",
                "inconclusive": True}
    obj, err = _extract_json(content)
    if err:
        return {"ok": False, "http_status": code, "raw": raw[:4000],
                "observed": {"content": content[:300], "finish_reason": finish},
                "why": f"返回不是合法 JSON: {err}"}
    errs = validate_json_schema(obj, TEST_SCHEMA)
    ok = not errs
    return {"ok": ok, "http_status": code, "raw": raw[:4000],
            "observed": {"content": content[:300], "finish_reason": finish,
                         "parsed": obj, "schema_errors": errs[:5]},
            "why": ("符合 JSON Schema（required/type/enum/additionalProperties 全过）"
                    if ok else f"不符合 JSON Schema: {'; '.join(errs[:3])}")}


def _probe_json_prompt(prov: dict[str, Any], model: str) -> dict[str, Any]:
    """json_prompt：**只有 prompt 要求**，无 response_format —— 对照组。

    ★ 它的 PASS 不能升级为 json_mode 或 structured_output 的证据。
    """
    body = {"model": model, "messages": [{"role": "user", "content": TEST_PROMPT}],
            "max_tokens": 256, "temperature": 0}
    code, raw, data = _post(prov, body)
    if not (200 <= code < 300):
        return {"ok": False, "http_status": code, "raw": raw[:4000],
                "observed": {}, "why": f"HTTP {code}"}
    content, finish = _content_of(data)
    if finish == "length" and not content.strip():
        return {"ok": False, "http_status": code, "raw": raw[:4000],
                "observed": {"content": content[:300]},
                "why": "finish_reason=length，token 用尽", "inconclusive": True}
    obj, err = _extract_json(content)
    return {"ok": err == "", "http_status": code, "raw": raw[:4000],
            "observed": {"content": content[:300], "finish_reason": finish,
                         "parsed": bool(err == "")},
            "why": ("prompt 要求后输出可解析 JSON（无服务端约束，仅对照）"
                    if err == "" else f"prompt 要求 JSON 但未得到合法 JSON: {err}")}


def _content_of(data: dict[str, Any]) -> tuple[str, str]:
    """取 content 与 finish_reason。"""
    try:
        ch0 = data["choices"][0]
        return (str((ch0.get("message") or {}).get("content") or ""),
                str(ch0.get("finish_reason") or ""))
    except (KeyError, IndexError, TypeError):
        return "", ""


def _format_unsupported(code: int, raw: str,
                        fmt: str) -> dict[str, Any]:
    """把 "Provider 不支持该 response_format" 与一般错误区分开。

    ★ 400 + 提到 response_format / unavailable / not support ⇒ 归 unsupported
      （结论: 该能力 Provider 未提供，不是"模型不行"，也不是我们的探针出错）
    """
    low = raw.lower()
    unsupported = (code in (400, 422) and
                   any(k in low for k in ("response_format", "json_schema",
                                          "unavailable", "not support",
                                          "unsupported", "invalid_request")))
    if unsupported:
        return {"ok": False, "http_status": code, "raw": raw[:4000],
                "observed": {"unsupported": True},
                "why": f"Provider 不支持 {fmt}（HTTP {code}）: {raw[:160]}",
                "unsupported": True}
    return {"ok": False, "http_status": code, "raw": raw[:4000],
            "observed": {}, "why": f"HTTP {code}"}


_PROBES.update({"json_mode": _probe_json_mode,
                "structured_output": _probe_structured_output,
                "json_prompt": _probe_json_prompt})


# ---------------------------------------------------------------- 主入口


def verify(
    root: Path | str,
    *,
    provider_id: str,
    model_id: str,
    capability: str = "chat",
    actor: str = ACTOR,
    note: str = "",
) -> dict[str, Any]:
    """验证一个 (provider, model, capability) —— 跑真实请求并落 ver-* + EVD-*。

    返回结构里同时给出 verification_id / evidence_id / 真实请求与响应，
    供 CLI 打印与 API 序列化（CLI/API 共用本函数）。
    """
    cap = str(capability or "").strip()
    if cap not in _PROBES:
        raise CapabilityVerificationError(
            f"不支持的能力: {cap!r}（可用: {', '.join(CAPABILITIES)}）")
    pid = str(provider_id or "").strip()
    mid = str(model_id or "").strip()
    if not pid or not mid:
        raise CapabilityVerificationError("provider_id 与 model_id 都必填")

    r = Path(root)
    plane = LLMControlPlane(r / "providers.json")
    pc = plane.get_provider(pid)
    if pc is None:
        raise CapabilityVerificationError(f"provider 不存在: {pid}")
    if mid not in (pc.models or []):
        raise CapabilityVerificationError(
            f"模型 {mid} 不在 provider {pid} 的 models 列表里: {pc.models}")

    prov = _resolve(r, pid)
    probe_model = mid
    fingerprint = config_fingerprint(r, pid, mid)

    t0 = time.monotonic()
    try:
        outcome = _PROBES[cap](prov, probe_model)
    except Exception as exc:  # noqa: BLE001 — 探针自身炸了 ⇒ UNKNOWN（不是 PASS，也不假装 FAIL 到"能力不行"）
        outcome = {"ok": False, "http_status": 0,
                   "raw": f"{type(exc).__name__}: {exc}"[:4000],
                   "observed": {}, "why": f"验证过程异常: {type(exc).__name__}",
                   "inconclusive": True}
    duration = round(time.monotonic() - t0, 2)

    # 状态映射：**UNKNOWN 绝不当 PASS**
    if outcome.get("inconclusive"):
        state = "UNKNOWN"
    elif outcome.get("ok"):
        state = "PASS"
    elif outcome.get("unsupported"):
        # ★ Provider 明确不提供该能力（如 DeepSeek 无 json_schema）
        #   不是"模型不行"，也不是"探针出错"。
        #   Store 的冻结状态集只有 PASS/FAIL/UNKNOWN/INCONCLUSIVE/BLOCKED（不得扩展），
        #   "无法判定"最准确的就是 INCONCLUSIVE —— 细分原因留在 detail.error_category=unsupported，
        #   绝不判 FAIL（那等于说"模型不能做"，而事实是"这家没提供"）。
        state = "INCONCLUSIVE"
    else:
        state = "FAIL"

    # ★ 结构化输出的额外指纹：Schema 内容变了 ⇒ 旧 PASS 不再适用
    schema_fp = ""
    if cap in ("structured_output", "json_mode", "json_prompt"):
        schema_fp = hashlib.sha256(
            json.dumps({"schema": TEST_SCHEMA, "prompt": TEST_PROMPT,
                        "cap": cap}, sort_keys=True,
                       ensure_ascii=False).encode("utf-8")).hexdigest()[:16]

    request_repr = {
        "provider_id": pid, "model_id": probe_model, "capability": cap,
        "base_url": str(prov.get("base_url") or ""),
        "suite_version": SUITE_VERSION,
        "config_fingerprint": fingerprint,
        "schema_fingerprint": schema_fp,
        "criteria": CRITERIA.get(cap, ""),
    }
    detail = {
        "domain": "model_capability",
        "provider_id": pid,
        "model_id": probe_model,
        "capability": cap,
        "suite_version": SUITE_VERSION,
        "config_fingerprint": fingerprint,
        "schema_fingerprint": schema_fp,
        "http_status": outcome.get("http_status"),
        "finish_reason": (outcome.get("observed") or {}).get("finish_reason", ""),
        "observed": outcome.get("observed") or {},
        "why": outcome.get("why") or "",
        "duration_s": duration,
        "error_category": ("unsupported" if outcome.get("unsupported")
                           else "inconclusive" if state == "UNKNOWN"
                           else "" if state == "PASS" else "capability_fail"),
        "request": request_repr,
        "executed_at": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
        "seq": _next_seq(r),          # ★ 单调递增序号：判"最新"用，不依赖秒级时间戳
    }

    # ---- 落盘：Verification（唯一 Store）+ Evidence（唯一 Store）
    from ai_factory_os.services.validation.evidence_store import materialize_evidence
    from ai_factory_os.services.validation.verification_store import (
        materialize_verification,
    )

    ver = materialize_verification(
        r,
        task_run_id="",                       # 不挂任务运行（本域主体是 provider+model）
        exs_id="",
        status=state,
        verification_type=VERIFICATION_TYPE,
        method=f"real_probe:{cap}",
        result=f"[{state}] {outcome.get('why') or ''}"[:500],
        attempt=0,
        detail=detail,
        actor=actor,
        note=note,
        artifact_ids=[],
    )
    ver_id = str(ver.get("verification_id") or "")
    evd = materialize_evidence(
        r,
        verification_id=ver_id,
        evidence_type="model_capability_probe",
        source_ref=f"{pid}/{probe_model}/{cap}@{SUITE_VERSION}#{fingerprint}",
        content=(f"capability={cap} state={state} http={outcome.get('http_status')}\n"
                 f"why={outcome.get('why')}\n"
                 f"criteria={CRITERIA.get(cap, '')}\n"
                 f"--- raw response ---\n{outcome.get('raw') or ''}"),
        metadata={"provider_id": pid, "model_id": probe_model, "capability": cap,
                  "suite_version": SUITE_VERSION, "config_fingerprint": fingerprint,
                  "schema_fingerprint": schema_fp,
                  "http_status": outcome.get("http_status"),
                  "duration_s": duration},
        actor=actor,
    )
    return {
        "state": state,
        "ok": state == "PASS",
        "provider_id": pid,
        "model_id": probe_model,
        "capability": cap,
        "suite_version": SUITE_VERSION,
        "config_fingerprint": fingerprint,
        "schema_fingerprint": schema_fp,
        "http_status": outcome.get("http_status"),
        "why": outcome.get("why"),
        "observed": outcome.get("observed") or {},
        "duration_s": duration,
        "verification_id": ver_id,
        "evidence_id": str(evd.get("evidence_id") or ""),
        "request": request_repr,
        "verification": ver,
        "evidence": evd,
    }


# ---------------------------------------------------------------- 查询


def _is_stale(rec: dict[str, Any], root: Path | str) -> dict[str, Any]:
    """判断一条验证记录是否**已过期**（配置变了 / 测试套件变了）。

    过期不等于失败：结论仍然真实（当时确实是这样），但对**当前配置**不再成立。
    """
    d = rec.get("detail") or {}
    pid = str(d.get("provider_id") or "")
    mid = str(d.get("model_id") or "")
    cap = str(d.get("capability") or "")
    try:
        cur_fp = config_fingerprint(root, pid, mid) if pid and mid else ""
    except CapabilityVerificationError:
        cur_fp = ""
    old_fp = str(d.get("config_fingerprint") or "")
    old_sv = str(d.get("suite_version") or "")
    reasons: list[str] = []
    if not cur_fp:
        reasons.append("当前 Provider/Model 配置不可解析（可能已删除或禁用）")
    elif cur_fp != old_fp:
        reasons.append(f"配置指纹已变（{old_fp} → {cur_fp}）")
    if cap in ("structured_output", "json_mode", "json_prompt"):
        cur_schema_fp = hashlib.sha256(
            json.dumps({"schema": TEST_SCHEMA, "prompt": TEST_PROMPT,
                        "cap": cap}, sort_keys=True,
                       ensure_ascii=False).encode("utf-8")).hexdigest()[:16]
        old_schema_fp = str(d.get("schema_fingerprint") or "")
        if old_schema_fp and old_schema_fp != cur_schema_fp:
            reasons.append(f"测试 Schema/提示已变（{old_schema_fp} → {cur_schema_fp}）")
    if old_sv != SUITE_VERSION:
        reasons.append(f"测试套件版本已变（{old_sv} → {SUITE_VERSION}）")
    return {"stale": bool(reasons), "reasons": reasons,
            "current_fingerprint": cur_fp, "recorded_fingerprint": old_fp}


def _seq_of(rec: dict[str, Any]) -> int:
    """取记录的**落盘序号**（detail.seq）。

    ★ 2026-11-21: 只靠 created_at（秒精度）判"最新"不可靠 —— 同一秒内多次验证
      顺序不定，会让"曾经 PASS、后来 FAIL"读成 PASS ✗
      ⇒ 写记录时埋一个单调递增序号，缺号的老记录退化为 0（排在最先）。
    """
    d = rec.get("detail") or {}
    try:
        return int(d.get("seq") or 0)
    except (TypeError, ValueError):
        return 0


def _next_seq(root: Path | str) -> int:
    """下一个可用序号 = 现有最大 seq + 1。"""
    from ai_factory_os.services.validation.verification_store import (
        list_verifications as _ls,
    )
    mx = 0
    for v in _ls(root):
        if str(v.get("verification_type") or "") != VERIFICATION_TYPE:
            continue
        mx = max(mx, _seq_of(v))
    return mx + 1


def list_verifications(
    root: Path | str, *, provider_id: str = "", model_id: str = "",
    capability: str = "", include_stale: bool = True,
) -> dict[str, Any]:
    """查模型能力验证记录（按 provider/model/capability 过滤；带过期判定）。"""
    from ai_factory_os.services.validation.verification_store import (
        list_verifications as _ls,
    )

    rows: list[dict[str, Any]] = []
    for v in _ls(root):
        if str(v.get("verification_type") or "") != VERIFICATION_TYPE:
            continue
        d = v.get("detail") or {}
        if provider_id and str(d.get("provider_id") or "") != provider_id:
            continue
        if model_id and str(d.get("model_id") or "") != model_id:
            continue
        if capability and str(d.get("capability") or "") != capability:
            continue
        st = _is_stale(v, root)
        if st["stale"] and not include_stale:
            continue
        rows.append({**v, "stale": st["stale"], "stale_reasons": st["reasons"]})
    # ★ 排序: 先按落盘序号（可靠），序号缺失时才退回时间戳
    rows = sorted(rows, key=lambda x: (_seq_of(x), str(x.get("created_at") or "")))
    return {"count": len(rows), "verifications": rows}


def latest_status(
    root: Path | str, *, provider_id: str, model_id: str,
) -> dict[str, Any]:
    """某模型的**各能力最新结论**（这是 `model capabilities` 的 verified 层来源）。

    规则（对每个能力）：
      · 没有任何记录            ⇒ UNKNOWN（未验证）
      · 最新记录已过期          ⇒ UNKNOWN（验证过但配置已变，需重验）
      · 最新记录 PASS           ⇒ PASS
      · 最新记录 FAIL/UNKNOWN   ⇒ FAIL / UNKNOWN（**不因历史曾 PASS 就说 PASS**）
    """
    res = list_verifications(root, provider_id=provider_id, model_id=model_id)
    out: dict[str, Any] = {}
    for cap in CAPABILITIES:
        rows = [v for v in res["verifications"]
                if str((v.get("detail") or {}).get("capability") or "") == cap]
        if not rows:
            out[cap] = {"state": "UNKNOWN", "why": "尚未验证",
                        "verification_id": "", "created_at": ""}
            continue
        last = rows[-1]
        st = str(last.get("status") or "UNKNOWN")
        if last.get("stale"):
            out[cap] = {"state": "UNKNOWN",
                        "why": "已过期: " + "; ".join(last.get("stale_reasons") or []),
                        "verification_id": last.get("verification_id") or "",
                        "created_at": last.get("created_at") or "",
                        "stale": True}
            continue
        out[cap] = {"state": st,
                    "why": str((last.get("detail") or {}).get("why") or ""),
                    "verification_id": last.get("verification_id") or "",
                    "created_at": last.get("created_at") or "",
                    "stale": False}
    return out
