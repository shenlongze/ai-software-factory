"""Provider 级 extra_body 透传 (reasoning_effort 等) — 单元测试。

覆盖:
  1. 未配置 extra_body      ⇒ 请求体与原行为逐字节一致
  2. 配置 extra_body        ⇒ 正确注入 stream_chat / generate
  3. 尝试覆盖 model         ⇒ 明确报错 (流式 ValueError / generate ProviderError)
  4. 尝试覆盖 messages / stream / max_tokens ⇒ 明确报错
  5. 非 dict extra_body     ⇒ 明确报错
  6. 一个 Provider 的配置不污染另一个 (实例隔离)
  7. 显式传参优先于 metadata
  8. ProviderRequest 语义不变 (默认 max_tokens=4096)

全部使用隔离 tmp HOME + 独立数据根, 不碰 ~/.factory, 不发真实网络请求。
"""

from __future__ import annotations

import json
import sys
import urllib.request
from pathlib import Path
from typing import Any

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

# ---------------------------------------------------------------- 工具

_API_KEY_ENV = "TEST_EXTRABODY_API_KEY"


def _write_providers(root: Path, *, extra_body: Any = None, provider_id: str = "p1") -> None:
    """在独立数据根写 providers.json (可选带 extra_body)。"""
    meta: dict[str, Any] = {"display": provider_id}
    if extra_body is not None:
        meta["extra_body"] = extra_body
    data = {
        "version": 1,
        "providers": {
            provider_id: {
                "id": provider_id,
                "enabled": True,
                "models": ["m1"],
                "base_url": "http://127.0.0.1:9/v1/chat/completions",
                "api_key_ref": f"env:{_API_KEY_ENV}",
                "metadata": meta,
            }
        },
        "fallback_chain": [provider_id],
    }
    root.mkdir(parents=True, exist_ok=True)
    (root / "providers.json").write_text(json.dumps(data), encoding="utf-8")


@pytest.fixture()
def root(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.setenv(_API_KEY_ENV, "dummy-key-for-test")
    return tmp_path / "data"


class _FakeStreamResp:
    """模拟 urlopen 返回的流式响应 (可逐行迭代)。"""

    status = 200

    def __init__(self) -> None:
        self._lines = [
            b'data: {"choices":[{"delta":{"content":"ok"}}]}\n',
            b"data: [DONE]\n",
        ]

    def __enter__(self) -> _FakeStreamResp:
        return self

    def __exit__(self, *a: Any) -> bool:
        return False

    def __iter__(self) -> Any:
        return iter(self._lines)

    def read(self, *a: Any) -> bytes:
        return b"".join(self._lines)


def _capture_stream_body(monkeypatch: pytest.MonkeyPatch) -> list[dict[str, Any]]:
    """截获 stream_chat 实际要发出的 JSON body (不发网络)。

    ★ stream_chat 内部 `import urllib.request as _u` 后调 `_u.urlopen`,
      所以必须 patch `urllib.request.urlopen` 本身。
    """
    captured: list[dict[str, Any]] = []

    def fake_urlopen(req: Any, timeout: Any = None) -> _FakeStreamResp:
        data = req.data if hasattr(req, "data") else None
        if data:
            captured.append(json.loads(data.decode("utf-8")))
        return _FakeStreamResp()

    monkeypatch.setattr(urllib.request, "urlopen", fake_urlopen)
    return captured


# ---------------------------------------------------------------- 1/2: 有无 extra_body

def test_stream_chat_without_extra_body_unchanged(root: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """未配置 extra_body ⇒ body 只有原来 4 个字段, 行为完全不变。"""
    _write_providers(root)
    cap = _capture_stream_body(monkeypatch)
    from ai_factory_os.infrastructure.llm.providers import streaming as st

    r = st.stream_chat(root, [{"role": "user", "content": "hi"}])
    assert r["ok"] is True, r.get("error")
    assert len(cap) == 1
    assert set(cap[0]) == {"model", "messages", "stream", "max_tokens"}
    assert "reasoning_effort" not in cap[0]


def test_stream_chat_injects_extra_body(root: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """配置了 metadata.extra_body ⇒ 自动注入 reasoning_effort。"""
    _write_providers(root, extra_body={"reasoning_effort": "none"})
    cap = _capture_stream_body(monkeypatch)
    from ai_factory_os.infrastructure.llm.providers import streaming as st

    r = st.stream_chat(root, [{"role": "user", "content": "hi"}])
    assert r["ok"] is True, r.get("error")
    assert cap[0]["reasoning_effort"] == "none"
    assert set(cap[0]) >= {"model", "messages", "stream", "max_tokens"}


def test_stream_chat_explicit_arg_overrides_metadata(root: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """显式传 extra_body 时优先于 metadata。"""
    _write_providers(root, extra_body={"reasoning_effort": "none"})
    cap = _capture_stream_body(monkeypatch)
    from ai_factory_os.infrastructure.llm.providers import streaming as st

    st.stream_chat(root, [{"role": "user", "content": "hi"}],
                   extra_body={"temperature": 0.1})
    assert cap[0]["temperature"] == 0.1
    assert "reasoning_effort" not in cap[0]


# ---------------------------------------------------------------- 3/4/5: 保护字段

@pytest.mark.parametrize("field", ["model", "messages", "stream", "max_tokens"])
def test_stream_chat_rejects_protected_keys(
    root: Path, monkeypatch: pytest.MonkeyPatch, field: str
) -> None:
    """extra_body 覆盖关键字段 ⇒ 明确 ValueError (不静默忽略)。"""
    _write_providers(root)
    _capture_stream_body(monkeypatch)
    from ai_factory_os.infrastructure.llm.providers import streaming as st

    with pytest.raises(ValueError, match="不得覆盖关键字段"):
        st.stream_chat(root, [{"role": "user", "content": "hi"}],
                       extra_body={field: "x"})


def test_stream_chat_rejects_non_dict_extra_body(root: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """非 dict ⇒ 明确 ValueError。"""
    _write_providers(root)
    _capture_stream_body(monkeypatch)
    from ai_factory_os.infrastructure.llm.providers import streaming as st

    with pytest.raises(ValueError, match="必须是 dict"):
        st.stream_chat(root, [{"role": "user", "content": "hi"}],
                       extra_body="not-a-dict")  # type: ignore[arg-type]


# ---------------------------------------------------------------- 6: Provider 隔离

def test_extra_body_does_not_leak_across_providers(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """A 配了 extra_body, B 没配 ⇒ B 的请求体不受影响。"""
    monkeypatch.setenv(_API_KEY_ENV, "dummy")
    data = {
        "version": 1,
        "providers": {
            "with-eb": {
                "id": "with-eb", "enabled": True, "models": ["m1"],
                "base_url": "http://127.0.0.1:9/v1/chat/completions",
                "api_key_ref": f"env:{_API_KEY_ENV}",
                "metadata": {"extra_body": {"reasoning_effort": "none"}},
            },
            "without-eb": {
                "id": "without-eb", "enabled": True, "models": ["m2"],
                "base_url": "http://127.0.0.1:9/v1/chat/completions",
                "api_key_ref": f"env:{_API_KEY_ENV}",
                "metadata": {"display": "plain"},
            },
        },
    }
    root = tmp_path / "data"
    root.mkdir()
    (root / "providers.json").write_text(json.dumps(data), encoding="utf-8")

    cap = _capture_stream_body(monkeypatch)
    from ai_factory_os.infrastructure.llm.providers import streaming as st

    st.stream_chat(root, [{"role": "user", "content": "hi"}], provider_id="with-eb")
    st.stream_chat(root, [{"role": "user", "content": "hi"}], provider_id="without-eb")

    assert cap[0]["reasoning_effort"] == "none"
    assert "reasoning_effort" not in cap[1]
    assert cap[1]["model"] == "m2"


# ---------------------------------------------------------------- 7: generate 实例配置

class _FakeResp:
    def __init__(self, payload: dict[str, Any]) -> None:
        self.status_code = 200
        self._payload = payload
        self.text = json.dumps(payload)

    def json(self) -> dict[str, Any]:
        return self._payload


class _FakeClient:
    def __init__(self) -> None:
        self.calls: list[dict[str, Any]] = []

    def post(self, url: str, json: dict[str, Any], headers: dict[str, str], timeout: Any) -> _FakeResp:
        self.calls.append(json)
        return _FakeResp({"choices": [{"message": {"content": "ok"}, "finish_reason": "stop"}]})


def _mk_provider(extra_body: Any = None) -> Any:
    from ai_factory_os.services.execution.kernel.providers.openai import OpenAIProvider

    return OpenAIProvider(
        api_key="dummy", model="m1",
        base_url="http://127.0.0.1:9/v1/chat/completions",
        client=_FakeClient(),  # type: ignore[arg-type]
        extra_body=extra_body,
    )


def test_generate_without_extra_body_unchanged() -> None:
    """generate 未配置 ⇒ body 与原行为一致。"""
    from ai_factory_os.contracts.llm.provider import ProviderRequest

    p = _mk_provider()
    p.generate(ProviderRequest(task_context="hi", max_tokens=1200))
    body = p._client.calls[0]
    assert set(body) == {"model", "max_tokens", "messages"}
    assert body["max_tokens"] == 1200


def test_generate_injects_extra_body() -> None:
    """generate 使用当前实例的 extra_body。"""
    from ai_factory_os.contracts.llm.provider import ProviderRequest

    p = _mk_provider(extra_body={"reasoning_effort": "none"})
    p.generate(ProviderRequest(task_context="hi", max_tokens=1200))
    body = p._client.calls[0]
    assert body["reasoning_effort"] == "none"
    assert body["max_tokens"] == 1200  # 未被改动


@pytest.mark.parametrize("field", ["model", "messages", "stream", "max_tokens"])
def test_generate_rejects_protected_keys(field: str) -> None:
    """generate 保护字段规则与 streaming 一致。"""
    from ai_factory_os.contracts.llm.provider import ProviderError, ProviderRequest

    p = _mk_provider(extra_body={field: "x"})
    with pytest.raises(ProviderError, match="不得覆盖关键字段"):
        p.generate(ProviderRequest(task_context="hi", max_tokens=1200))


def test_generate_rejects_non_dict_extra_body() -> None:
    from ai_factory_os.contracts.llm.provider import ProviderError, ProviderRequest

    p = _mk_provider(extra_body="oops")
    with pytest.raises(ProviderError, match="必须是 dict"):
        p.generate(ProviderRequest(task_context="hi", max_tokens=1200))


def test_generate_instance_isolation() -> None:
    """两个实例互不影响。"""
    from ai_factory_os.contracts.llm.provider import ProviderRequest

    a = _mk_provider(extra_body={"reasoning_effort": "none"})
    b = _mk_provider()
    a.generate(ProviderRequest(task_context="hi", max_tokens=1200))
    b.generate(ProviderRequest(task_context="hi", max_tokens=1200))
    assert a._client.calls[0]["reasoning_effort"] == "none"
    assert "reasoning_effort" not in b._client.calls[0]


# ---------------------------------------------------------------- 8: ProviderRequest 兼容

def test_provider_request_defaults_unchanged() -> None:
    """ProviderRequest 语义未变: 默认 max_tokens=4096, sandbox_path=''。"""
    from ai_factory_os.contracts.llm.provider import ProviderRequest

    r = ProviderRequest(task_context="x")
    assert r.max_tokens == 4096
    assert r.sandbox_path == ""
    assert not hasattr(r, "extra_body")
