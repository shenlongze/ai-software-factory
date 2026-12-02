"""N-14 Provider Model Discovery —— 契约测试。

## 本轮的核心边界

    Discovery 是**只读观察**，不是 SSOT：
      · 不注册、不启用、不删除模型
      · 不改 providers.json / models.json / catalog.json / fallback_chain
      · 不把"发现了"当成"运行时可用"，更不当成"能力已验证"
    四态独立：discovered(本模块) / declared(providers.json) /
              registered(models.json) / verified(verification_store)

## 守的关键行为

    ① 每种错误分类可区分（auth/not_found/rate_limit/server/network/timeout/
       bad_json/no_data/bad_format/config）
    ② 失败**不抹掉**上一次成功结果（429 不等于"Provider 没有模型"）
    ③ 空列表 ≠ 解析失败（前者是事实，后者是我们看不懂）
    ④ 重复 id 如实报告，不去重后假装干净
    ⑤ append-only：历史永不覆盖
    ⑥ 不产生任何注册/启用副作用
"""

from __future__ import annotations

import json
import socket
import sys
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from ai_factory_os.infrastructure.llm.providers import discovery as D  # noqa: E402


class _H(BaseHTTPRequestHandler):
    mode = "ok"
    seen: list[dict] = []

    def log_message(self, *a):
        pass

    def do_GET(self):  # noqa: N802
        type(self).seen.append({"path": self.path,
                                "auth": self.headers.get("Authorization", "")})
        m = type(self).mode

        def send(payload: str, code: int = 200):
            raw = payload.encode()
            self.send_response(code)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

        if m == "ok":
            return send(json.dumps({"object": "list", "data": [
                {"id": "m-alpha", "object": "model"},
                {"id": "m-beta", "object": "model"},
            ]}))
        if m == "empty":
            return send(json.dumps({"object": "list", "data": []}))
        if m == "duplicates":
            return send(json.dumps({"object": "list", "data": [
                {"id": "m-alpha"}, {"id": "m-alpha"}, {"id": "m-beta"},
            ]}))
        if m == "401":
            return send('{"error":"unauthorized"}', 401)
        if m == "403":
            return send('{"error":"forbidden"}', 403)
        if m == "404":
            return send('{"error":"not found"}', 404)
        if m == "429":
            return send('{"error":"rate limited"}', 429)
        if m == "500":
            return send('{"error":"boom"}', 500)
        if m == "badjson":
            return send("{not json")
        if m == "nodata":
            return send(json.dumps({"object": "list"}))
        if m == "data_not_list":
            return send(json.dumps({"object": "list", "data": {"a": 1}}))
        if m == "bad_items":
            return send(json.dumps({"object": "list", "data": [{"noid": 1}, {"noid": 2}]}))
        if m == "slow":
            import time as _t
            _t.sleep(5)
            return send(json.dumps({"object": "list", "data": [{"id": "late"}]}))
        return send('{"error":"unhandled"}', 400)


@pytest.fixture()
def server():
    srv = HTTPServer(("127.0.0.1", 0), _H)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    _H.seen = []
    yield srv
    srv.shutdown()


def _mkroot(tmp_path: Path, *, base_url: str | None = None,
            provider_models: list[str] | None = None,
            enabled: bool = True, key: str = "sk-test",
            registered: list[tuple[str, str]] | None = None) -> Path:
    r = tmp_path / "root"
    (r / "providers").mkdir(parents=True, exist_ok=True)
    (r / ".env").write_text(f"K={key}\n" if key else "", encoding="utf-8")
    (r / "providers.json").write_text(json.dumps({
        "version": 1,
        "providers": {"p": {"id": "p", "enabled": enabled,
                            "models": provider_models if provider_models is not None else ["m-alpha"],
                            "base_url": base_url or "https://example.invalid/v1/chat/completions",
                            "api_key_ref": "env:K", "metadata": {}}},
        "fallback_chain": ["p"],
    }), encoding="utf-8")
    # ★ 唯一键 model_id ⇒ 同一模型只能归一个 provider；
    #   这里保留先出现的（p），后出现的 other 会覆盖，所以要手工控制
    models: dict = {}
    for mid, pid in (registered or []):
        models.setdefault(mid, {"model_id": mid, "provider_id": pid,
                                "capabilities": ["chat"], "enabled": True, "metadata": {}})
    (r / "models.json").write_text(json.dumps({"version": 1, "models": models}),
                                   encoding="utf-8")
    return r


@pytest.fixture()
def root(tmp_path: Path, server) -> Path:
    port = server.server_address[1]
    return _mkroot(tmp_path,
                   base_url=f"http://127.0.0.1:{port}/v1/chat/completions")


# ============================================================ URL 推导


def test_models_url_derivation() -> None:
    assert D.models_url_from_base("https://api.deepseek.com/v1/chat/completions") \
        == "https://api.deepseek.com/v1/models"
    assert D.models_url_from_base("https://x/v1/chat") == "https://x/v1/models"
    assert D.models_url_from_base("https://x/v1") == "https://x/v1/models"
    assert D.models_url_from_base("https://x/v1/models") == "https://x/v1/models"
    assert D.models_url_from_base("") == ""


# ============================================================ 正常路径


def test_discover_ok(root: Path) -> None:
    _H.mode = "ok"
    r = D.discover(root, "p")
    assert r["status"] == "ok"
    assert r["discovered_ids"] == ["m-alpha", "m-beta"]
    assert r["http_status"] == 200
    assert r["discovery_id"].startswith("DSC-")
    assert _H.seen[-1]["path"] == "/v1/models"
    assert _H.seen[-1]["auth"] == "Bearer sk-test"


def test_discover_empty_list_is_not_error(root: Path) -> None:
    """★ 空列表是事实，不是解析失败。"""
    _H.mode = "empty"
    r = D.discover(root, "p")
    assert r["status"] == "ok"
    assert r["discovered_ids"] == []
    assert r["comparison"]["discovered_count"] == 0


def test_discover_reports_duplicates(root: Path) -> None:
    """★ 重复 id 如实报告，不静默去重。"""
    _H.mode = "duplicates"
    r = D.discover(root, "p")
    assert r["status"] == "ok"
    assert r["duplicates"] == ["m-alpha"]
    assert r["discovered_ids"] == ["m-alpha", "m-beta"]


# ============================================================ 错误矩阵


@pytest.mark.parametrize("mode,expected", [
    ("401", D.ERR_AUTH),
    ("403", D.ERR_AUTH),
    ("404", D.ERR_NOT_FOUND),
    ("429", D.ERR_RATE_LIMIT),
    ("500", D.ERR_SERVER),
    ("badjson", D.ERR_BAD_JSON),
    ("nodata", D.ERR_NO_DATA),
    ("data_not_list", D.ERR_NO_DATA),
    ("bad_items", D.ERR_BAD_FORMAT),
])
def test_error_categories(root: Path, mode: str, expected: str) -> None:
    _H.mode = mode
    r = D.discover(root, "p")
    assert r["status"] == "failed"
    assert r["error_category"] == expected, f"{mode} → {r['error_category']}"
    assert r["comparison"] is None, "失败时不该给出对照（不是空=没有）"


def test_network_failure(tmp_path: Path) -> None:
    """连不上的端口 ⇒ network（不是"没有模型"）。"""
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    port = s.getsockname()[1]
    s.close()
    r = _mkroot(tmp_path, base_url=f"http://127.0.0.1:{port}/v1/chat/completions")
    out = D.discover(r, "p", timeout=2)
    assert out["status"] == "failed"
    assert out["error_category"] == D.ERR_NETWORK


def test_timeout(root: Path) -> None:
    _H.mode = "slow"
    r = D.discover(root, "p", timeout=1)
    assert r["status"] == "failed"
    assert r["error_category"] == D.ERR_TIMEOUT


def test_config_errors(tmp_path: Path) -> None:
    # 缺 key
    r1 = _mkroot(tmp_path / "a", key="")
    o1 = D.discover(r1, "p")
    assert o1["error_category"] == D.ERR_CONFIG
    # 禁用
    r2 = _mkroot(tmp_path / "b", enabled=False)
    o2 = D.discover(r2, "p")
    assert o2["error_category"] == D.ERR_CONFIG
    # 缺 base_url
    r3 = _mkroot(tmp_path / "c")
    cfg = json.loads((r3 / "providers.json").read_text())
    cfg["providers"]["p"]["base_url"] = ""
    (r3 / "providers.json").write_text(json.dumps(cfg))
    o3 = D.discover(r3, "p")
    assert o3["error_category"] == D.ERR_CONFIG


def test_unknown_provider_raises(tmp_path: Path) -> None:
    r = _mkroot(tmp_path)
    with pytest.raises(D.DiscoveryError, match="不存在"):
        D.discover(r, "ghost")


# ============================================================ 失败不清空历史


def test_failure_does_not_erase_success(root: Path) -> None:
    """★ 核心：429 之后 latest 仍能看到上一次成功结果。"""
    _H.mode = "ok"
    D.discover(root, "p")
    _H.mode = "429"
    D.discover(root, "p")

    L = D.latest_observation(root, "p")
    assert L["status"] == "ok", "失败不能把上一次成功抹掉"
    assert L["discovered_ids"] == ["m-alpha", "m-beta"]
    assert L["superseded_by_failure"] is True

    # 历史是 append-only，两条都在
    hist = D.list_discoveries(root, provider_id="p")
    assert hist["count"] == 2
    assert [x["status"] for x in hist["discoveries"]] == ["ok", "failed"]


def test_never_discovered_vs_failed(root: Path) -> None:
    """从未发现 ≠ 发现了却没模型。"""
    assert D.latest_observation(root, "p")["status"] == "never"
    _H.mode = "500"
    D.discover(root, "p")
    L = D.latest_observation(root, "p")
    assert L["status"] == "failed"
    assert L["discovered_ids"] == []
    assert "不能据此认为 Provider 没有模型" in L["note"]


def test_history_append_only(root: Path) -> None:
    _H.mode = "ok"
    for _ in range(3):
        D.discover(root, "p")
    assert D.list_discoveries(root, provider_id="p")["count"] == 3


# ============================================================ 三方对照


def test_comparison_three_way(tmp_path: Path, server) -> None:
    port = server.server_address[1]
    r = _mkroot(tmp_path,
                base_url=f"http://127.0.0.1:{port}/v1/chat/completions",
                provider_models=["m-alpha", "m-gone"],
                registered=[("m-alpha", "p"), ("m-orphan", "p"), ("m-alpha", "other")])
    _H.mode = "ok"          # 提供 m-alpha, m-beta
    out = D.discover(r, "p")
    c = out["comparison"]
    assert c["discovered_not_declared"] == ["m-beta"]
    assert c["declared_not_discovered"] == ["m-gone"]
    assert "m-alpha" in c["discovered_and_registered"]
    assert c["discovered_not_registered"] == ["m-beta"]
    assert c["registered_not_discovered"] == ["m-orphan"]
    assert c["in_sync"] is False


def test_comparison_ignores_other_providers_models(tmp_path: Path, server) -> None:
    """★ 别的 provider 下的同名模型不算本 provider 已登记。"""
    port = server.server_address[1]
    r = _mkroot(tmp_path, base_url=f"http://127.0.0.1:{port}/v1/chat/completions",
                provider_models=["m-alpha"], registered=[("m-alpha", "other-provider")])
    _H.mode = "ok"
    c = D.discover(r, "p")["comparison"]
    assert "m-alpha" in c["discovered_not_registered"]


def test_comparison_in_sync(tmp_path: Path, server) -> None:
    port = server.server_address[1]
    r = _mkroot(tmp_path, base_url=f"http://127.0.0.1:{port}/v1/chat/completions",
                provider_models=["m-alpha", "m-beta"],
                registered=[("m-alpha", "p"), ("m-beta", "p")])
    _H.mode = "ok"
    c = D.discover(r, "p")["comparison"]
    assert c["in_sync"] is True
    assert c["note"] == "三方一致"


# ============================================================ 无副作用


def test_no_registration_side_effects(root: Path) -> None:
    """★ 发现绝不注册/启用/删除任何模型。"""
    _H.mode = "ok"
    before_models = (root / "models.json").read_text(encoding="utf-8")
    before_providers = (root / "providers.json").read_text(encoding="utf-8")
    D.discover(root, "p")
    assert (root / "models.json").read_text(encoding="utf-8") == before_models
    assert (root / "providers.json").read_text(encoding="utf-8") == before_providers


def test_only_writes_own_log_file(root: Path) -> None:
    _H.mode = "ok"
    D.discover(root, "p")
    files = sorted(str(p.relative_to(root)) for p in root.rglob("*.json"))
    assert "providers/model_discovery.json" in files
    # 没新增别的清单文件
    assert not any("registry" in f or "index" in f for f in files)


def test_no_second_registry_created(root: Path) -> None:
    _H.mode = "ok"
    D.discover(root, "p")
    txt = (root / "providers" / "model_discovery.json").read_text(encoding="utf-8")
    assert "discovered_ids" in txt
    # 日志里不得出现"已启用/已注册"这类副作用痕迹
    assert "enabled\": true" not in txt.replace('"declared_enabled"', "")


def test_fallback_chain_untouched(root: Path) -> None:
    _H.mode = "ok"
    D.discover(root, "p")
    cfg = json.loads((root / "providers.json").read_text())
    assert cfg["fallback_chain"] == ["p"]


# ============================================================ 存储健壮性


def test_corrupt_log_is_read_safe(root: Path) -> None:
    """日志损坏 ⇒ 读命令不崩（空结果），发现仍能写入。"""
    p = root / "providers" / "model_discovery.json"
    p.write_text("{corrupt", encoding="utf-8")
    assert D.list_discoveries(root)["count"] == 0
    _H.mode = "ok"
    assert D.discover(root, "p")["status"] == "ok"


def test_secret_not_persisted(root: Path) -> None:
    """★ 观察日志不得写入明文密钥。"""
    _H.mode = "ok"
    D.discover(root, "p")
    blob = (root / "providers" / "model_discovery.json").read_text(encoding="utf-8")
    assert "sk-test" not in blob


def test_raw_detail_kept_but_not_auto_applied(root: Path) -> None:
    """Provider 返回的丰富元数据可留存参考，但绝不自动进 models.json。"""
    _H.mode = "ok"
    r = D.discover(root, "p")
    assert "m-alpha" in r["discovered_detail"]
    models = json.loads((root / "models.json").read_text())["models"]
    assert models == {}, "发现结果不得自动注册"
