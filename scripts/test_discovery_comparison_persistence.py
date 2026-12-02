"""Discovery comparison 持久化缺陷修复 —— 回归测试。

## 缺陷

    `_record()` 原来先 `_append_log(rec)` 落盘，**之后**才算 comparison 并只拼进返回值
    ⇒ CLI 当场能看到四组差异集，但历史文件里的记录**没有 comparison**。
    ⇒ 事后复查只能拿当前 models.json 重算 —— 那不是"当时"的观察，是"现在"的状态 ✗

## 修复

    先算 comparison（基于本次的 Registry + 本次的 Provider 声明 + 本次发现结果）
    → 写进 rec → 一次性原子追加 → 返回 rec。
    计算逻辑仍然只有 `_compare` 一处（不复制规则）。

## 守的规矩

    ① 新记录必须持久化完整 comparison（四组差异 + in_sync + duplicates）
    ② 旧记录缺 comparison ⇒ 标 `comparison_missing=True`，
       **绝不**用当前 Registry 补算冒充历史
    ③ Registry 事后变化不影响已存记录里的 comparison
    ④ 追加失败不产生半条记录
    ⑤ Secret 不进 comparison / 观察记录
"""

from __future__ import annotations

import json
import sys
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from ai_factory_os.infrastructure.llm.providers import discovery as D  # noqa: E402


class _H(BaseHTTPRequestHandler):
    mode = "ok"
    seen: list = []

    def log_message(self, *a):
        pass

    def do_GET(self):  # noqa: N802
        type(self).seen.append(self.path)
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
                {"id": "m-alpha"}, {"id": "m-beta"}]}))
        if m == "ok_third":
            return send(json.dumps({"object": "list", "data": [
                {"id": "m-alpha"}, {"id": "m-beta"}, {"id": "m-gamma"}]}))
        if m == "duplicates":
            return send(json.dumps({"object": "list", "data": [
                {"id": "m-alpha"}, {"id": "m-alpha"}, {"id": "m-beta"}]}))
        if m == "500":
            return send('{"error":"boom"}', 500)
        if m == "empty":
            return send(json.dumps({"object": "list", "data": []}))
        return send("{}", 400)


@pytest.fixture()
def server():
    srv = HTTPServer(("127.0.0.1", 0), _H)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    _H.seen = []
    yield srv
    srv.shutdown()


def _mkroot(tmp_path: Path, *, provider_models=None, registered=None) -> Path:
    r = tmp_path / "root"
    (r / "providers").mkdir(parents=True, exist_ok=True)
    (r / ".env").write_text("K=sk-topsecret\n", encoding="utf-8")
    models = {}
    for mid, pid in (registered or []):
        models.setdefault(mid, {"model_id": mid, "provider_id": pid,
                                "capabilities": ["chat"], "enabled": True, "metadata": {}})
    (r / "providers.json").write_text(json.dumps({
        "version": 1,
        "providers": {"p": {"id": "p", "enabled": True,
                            "models": provider_models if provider_models is not None else [],
                            "base_url": "", "api_key_ref": "env:K", "metadata": {}}},
        "fallback_chain": ["p"],
    }), encoding="utf-8")
    (r / "models.json").write_text(json.dumps({"version": 1, "models": models}),
                                   encoding="utf-8")
    return r


@pytest.fixture()
def root(tmp_path: Path, server) -> Path:
    port = server.server_address[1]
    r = _mkroot(tmp_path)
    cfg = json.loads((r / "providers.json").read_text())
    cfg["providers"]["p"]["base_url"] = f"http://127.0.0.1:{port}/v1/chat/completions"
    (r / "providers.json").write_text(json.dumps(cfg))
    return r


# ============================================================ ① 持久化


def test_new_record_persists_comparison(root: Path) -> None:
    """★ 核心：落盘记录里必须真的有 comparison。"""
    _H.mode = "ok"
    out = D.discover(root, "p")
    assert out["comparison"] is not None

    raw = json.loads((root / "providers" / "model_discovery.json").read_text())
    stored = raw["records"][0]
    assert "comparison" in stored, "comparison 没有落盘！"
    assert stored["comparison"]["discovered_count"] == 2
    assert stored["comparison"]["in_sync"] is not None


def test_persisted_comparison_has_all_four_diff_sets(root: Path) -> None:
    _H.mode = "ok"
    D.discover(root, "p")
    c = json.loads((root / "providers" / "model_discovery.json").read_text()
                   )["records"][0]["comparison"]
    for key in ("discovered_not_declared", "declared_not_discovered",
                "discovered_not_registered", "registered_not_discovered"):
        assert key in c, f"缺差异集 {key}"
        assert isinstance(c[key], list)


def test_returned_matches_persisted(root: Path) -> None:
    """返回值与落盘内容必须一致（不能一个有一个没有）。"""
    _H.mode = "ok"
    out = D.discover(root, "p")
    stored = json.loads((root / "providers" / "model_discovery.json").read_text()
                        )["records"][0]
    assert out["comparison"] == stored["comparison"]


# ============================================================ ② 四组差异正确


def test_four_diff_sets_correct(root: Path) -> None:
    """Provider 返回 m-alpha,m-beta；声明 m-alpha,m-gone；登记 m-alpha,m-orphan。"""
    cfg = json.loads((root / "providers.json").read_text())
    cfg["providers"]["p"]["models"] = ["m-alpha", "m-gone"]
    (root / "providers.json").write_text(json.dumps(cfg))
    (root / "models.json").write_text(json.dumps({"version": 1, "models": {
        "m-alpha": {"model_id": "m-alpha", "provider_id": "p", "capabilities": [],
                    "enabled": True, "metadata": {}},
        "m-orphan": {"model_id": "m-orphan", "provider_id": "p", "capabilities": [],
                     "enabled": True, "metadata": {}},
    }}))
    _H.mode = "ok"
    c = D.discover(root, "p")["comparison"]
    assert c["discovered_not_declared"] == ["m-beta"]
    assert c["declared_not_discovered"] == ["m-gone"]
    assert c["discovered_not_registered"] == ["m-beta"]
    assert c["registered_not_discovered"] == ["m-orphan"]
    assert c["in_sync"] is False
    # 落盘里也是同样的值
    stored = json.loads((root / "providers" / "model_discovery.json").read_text()
                        )["records"][0]["comparison"]
    assert stored == c


def test_in_sync_true_when_aligned(tmp_path: Path, server) -> None:
    port = server.server_address[1]
    r = _mkroot(tmp_path, provider_models=["m-alpha", "m-beta"],
                registered=[("m-alpha", "p"), ("m-beta", "p")])
    cfg = json.loads((r / "providers.json").read_text())
    cfg["providers"]["p"]["base_url"] = f"http://127.0.0.1:{port}/v1/chat/completions"
    (r / "providers.json").write_text(json.dumps(cfg))
    _H.mode = "ok"
    out = D.discover(r, "p")
    assert out["comparison"]["in_sync"] is True
    stored = json.loads((r / "providers" / "model_discovery.json").read_text()
                        )["records"][0]["comparison"]
    assert stored["in_sync"] is True


def test_duplicates_still_present(root: Path) -> None:
    _H.mode = "duplicates"
    out = D.discover(root, "p")
    assert out["duplicates"] == ["m-alpha"]
    stored = json.loads((root / "providers" / "model_discovery.json").read_text()
                        )["records"][0]
    assert stored["duplicates"] == ["m-alpha"]
    assert stored["comparison"] is not None


# ============================================================ ③ list / latest


def test_list_returns_comparison(root: Path) -> None:
    _H.mode = "ok"
    D.discover(root, "p")
    rows = D.list_discoveries(root, provider_id="p")["discoveries"]
    assert rows[0]["comparison"] is not None
    assert rows[0]["comparison_missing"] is False
    assert rows[0]["comparison"]["discovered_count"] == 2


def test_latest_returns_comparison(root: Path) -> None:
    _H.mode = "ok"
    D.discover(root, "p")
    L = D.latest_observation(root, "p")
    assert L["comparison"] is not None
    assert L["comparison_missing"] is False
    assert L["comparison"]["discovered_count"] == 2


# ============================================================ ④ 旧记录兼容


def test_legacy_record_without_comparison(root: Path) -> None:
    """★ 模拟 DSC-c94e2a5523 那种修复前写入的记录。"""
    legacy = {
        "discovery_id": "DSC-legacy0001", "provider_id": "p", "status": "ok",
        "error_category": "", "message": "发现 2 个模型",
        "url": "http://x/v1/models", "http_status": 200, "duration_s": 0.1,
        "discovered_ids": ["m-alpha", "m-beta"], "discovered_detail": {},
        "duplicates": [], "declared_ids": ["m-alpha"], "declared_enabled": True,
        "declared_base_url": "", "discovery_version": "1.0.0",
        "observed_at": "2026-11-22T02:52:56+0800", "actor": "model-discovery",
    }
    p = root / "providers" / "model_discovery.json"
    p.write_text(json.dumps({"version": "1.0.0", "records": [legacy]}))

    rows = D.list_discoveries(root)["discoveries"]
    assert rows[0]["comparison"] is None
    assert rows[0]["comparison_missing"] is True
    assert "修复之前" in rows[0]["comparison_note"]

    L = D.latest_observation(root, "p")
    assert L["status"] == "ok"
    assert L["comparison"] is None
    assert L["comparison_missing"] is True


def test_legacy_not_backfilled_from_current_registry(root: Path) -> None:
    """★ 最关键：旧记录不得用当前 Registry 静默补算。"""
    legacy = {
        "discovery_id": "DSC-legacy0002", "provider_id": "p", "status": "ok",
        "error_category": "", "message": "", "url": "", "http_status": 200,
        "duration_s": 0.1, "discovered_ids": ["m-alpha"], "discovered_detail": {},
        "duplicates": [], "declared_ids": [], "declared_enabled": True,
        "declared_base_url": "", "discovery_version": "1.0.0",
        "observed_at": "2026-01-01T00:00:00+0800", "actor": "x",
    }
    p = root / "providers" / "model_discovery.json"
    p.write_text(json.dumps({"version": "1.0.0", "records": [legacy]}))
    # 现在 Registry 里塞一堆模型 —— 如果实现会补算，comparison 就会有值
    (root / "models.json").write_text(json.dumps({"version": 1, "models": {
        f"m{i}": {"model_id": f"m{i}", "provider_id": "p", "capabilities": [],
                  "enabled": True, "metadata": {}} for i in range(5)}}))
    rows = D.list_discoveries(root)["discoveries"]
    assert rows[0]["comparison"] is None, "不得用当前 Registry 补算历史对照"
    assert rows[0]["comparison_missing"] is True


def test_mixed_legacy_and_new(root: Path) -> None:
    """旧新混存：各自正确，互不影响。"""
    legacy = {
        "discovery_id": "DSC-old", "provider_id": "p", "status": "ok",
        "error_category": "", "message": "", "url": "", "http_status": 200,
        "duration_s": 1, "discovered_ids": ["old-model"], "discovered_detail": {},
        "duplicates": [], "declared_ids": [], "declared_enabled": True,
        "declared_base_url": "", "discovery_version": "1.0.0",
        "observed_at": "2026-01-01T00:00:00+0800", "actor": "x",
    }
    p = root / "providers" / "model_discovery.json"
    p.write_text(json.dumps({"version": "1.0.0", "records": [legacy]}))
    _H.mode = "ok"
    D.discover(root, "p")

    rows = D.list_discoveries(root, provider_id="p")["discoveries"]
    assert len(rows) == 2
    assert rows[0]["comparison_missing"] is True
    assert rows[1]["comparison_missing"] is False
    assert rows[1]["comparison"] is not None


def test_legacy_record_untouched_on_disk(root: Path) -> None:
    """★ append-only：新发现不得改写旧记录内容。"""
    legacy = {
        "discovery_id": "DSC-keepme", "provider_id": "p", "status": "ok",
        "error_category": "", "message": "", "url": "", "http_status": 200,
        "duration_s": 1, "discovered_ids": ["old"], "discovered_detail": {},
        "duplicates": [], "declared_ids": [], "declared_enabled": True,
        "declared_base_url": "", "discovery_version": "1.0.0",
        "observed_at": "2026-01-01T00:00:00+0800", "actor": "x",
    }
    p = root / "providers" / "model_discovery.json"
    p.write_text(json.dumps({"version": "1.0.0", "records": [legacy]}))
    before = json.loads(p.read_text())["records"][0]
    _H.mode = "ok"
    D.discover(root, "p")
    after = json.loads(p.read_text())["records"][0]
    assert after == before, "旧记录被改动了"

    # 快照型保护：断言旧记录里确实还没有 comparison 键
    assert "comparison" not in after


# ============================================================ ⑤ Registry 变化不影响历史


def test_registry_change_does_not_alter_stored_comparison(root: Path) -> None:
    """★ 发现后改 Registry，旧记录的 comparison 必须保持不变。"""
    _H.mode = "ok"
    D.discover(root, "p")
    stored_before = json.loads((root / "providers" / "model_discovery.json").read_text()
                               )["records"][0]["comparison"]

    (root / "models.json").write_text(json.dumps({"version": 1, "models": {
        "m-alpha": {"model_id": "m-alpha", "provider_id": "p", "capabilities": [],
                    "enabled": True, "metadata": {}}}}))

    stored_after = json.loads((root / "providers" / "model_discovery.json").read_text()
                              )["records"][0]["comparison"]
    assert stored_after == stored_before, "历史对照被 Registry 变化影响了"

    rows = D.list_discoveries(root, provider_id="p")["discoveries"]
    assert rows[0]["comparison"] == stored_before


def test_provider_declaration_change_does_not_alter_history(root: Path) -> None:
    _H.mode = "ok"
    D.discover(root, "p")
    before = json.loads((root / "providers" / "model_discovery.json").read_text()
                        )["records"][0]["comparison"]
    cfg = json.loads((root / "providers.json").read_text())
    cfg["providers"]["p"]["models"] = ["completely-different"]
    (root / "providers.json").write_text(json.dumps(cfg))
    after = json.loads((root / "providers" / "model_discovery.json").read_text()
                       )["records"][0]["comparison"]
    assert after == before


# ============================================================ ⑥ 失败路径


def test_failure_record_has_explicit_none(root: Path) -> None:
    """失败时 comparison 明确写 None（不是缺字段）。"""
    _H.mode = "500"
    D.discover(root, "p")
    stored = json.loads((root / "providers" / "model_discovery.json").read_text()
                        )["records"][0]
    assert "comparison" in stored, "失败记录也应明确写 comparison=None"
    assert stored["comparison"] is None
    assert stored["status"] == "failed"


def test_append_failure_leaves_no_partial_record(root: Path, monkeypatch) -> None:
    """★ 追加失败不产生半条记录。"""
    def _boom(*a, **k):
        raise OSError("disk full")
    monkeypatch.setattr(D.os, "replace", _boom)
    _H.mode = "ok"
    with pytest.raises(OSError):
        D.discover(root, "p")
    p = root / "providers" / "model_discovery.json"
    # 要么文件不存在，要么内容里没有这条记录（.tmp 可能有残留但不计入日志）
    if p.exists():
        recs = json.loads(p.read_text()).get("records") or []
        assert recs == [], "追加失败后不该出现半条记录"


def test_failure_after_success_keeps_history(root: Path) -> None:
    _H.mode = "ok"
    D.discover(root, "p")
    _H.mode = "500"
    D.discover(root, "p")
    recs = json.loads((root / "providers" / "model_discovery.json").read_text())["records"]
    assert len(recs) == 2
    assert recs[0]["comparison"] is not None
    assert recs[1]["comparison"] is None


# ============================================================ ⑦ Secret


def test_secret_not_in_comparison_or_record(root: Path) -> None:
    _H.mode = "ok"
    D.discover(root, "p")
    blob = (root / "providers" / "model_discovery.json").read_text()
    assert "sk-topsecret" not in blob
    rec = json.loads(blob)["records"][0]
    assert "sk-topsecret" not in json.dumps(rec.get("comparison"), ensure_ascii=False)


def test_comparison_has_no_url_or_key(root: Path) -> None:
    _H.mode = "ok"
    c = D.discover(root, "p")["comparison"]
    blob = json.dumps(c, ensure_ascii=False).lower()
    assert "bearer" not in blob
    assert "sk-" not in blob
