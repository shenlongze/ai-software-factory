"""infrastructure/llm/providers/discovery.py — Provider 模型发现（N-14）。

【它是什么】
    一次**只读观察**：问 Provider "你到底提供哪些模型"，把答案记下来，
    再跟 providers.json（声明）和 models.json（登记）三方对照，报差异。

【它不是什么】（本轮铁律，代码里逐条守着）
    ✗ 不是 SSOT。发现结果是**观察事实**，不参与任何运行时决策。
    ✗ 不自动注册、不自动启用、不自动删除模型。
    ✗ 不修改 providers.json / models.json / catalog.json / fallback_chain。
    ✗ 不把"发现了"等同于"运行时可用"，更不等同于"能力已验证"。

【四态独立（项目所有者 2026-11-22 裁决）】
    · discovered  Provider 接口**实际返回**（本模块产出，唯一来源）
    · declared    providers.json.models（运行时声明权威）
    · registered  models.json（Model 元数据权威）
    · verified    verification_store（能力验证，本模块**不碰、也不推断**）
    四者分别来自四个源，不得互相推导。本模块只读后三者。

【为什么结果要落盘】
    发现是"某时刻 Provider 说了什么"。不留时间点就无法判断信息是否还新鲜，
    也无法回答"上次发现是什么时候、结果如何、是不是失败了"。
    ⇒ 落一份 append-only 的观察日志。

【存储裁决】
    不新建 Store 类，不复用 Verification/Evidence（它们强绑 verification_id，
    发现不是验证，硬套等于伪造关联）。
    复用仓库既有**观测文件**范式（同 UsageStore：独立 JSON + 原子写 + 失败安全），
    落在 `<root>/providers/model_discovery.json`。
    生命周期：
      · append-only —— 每次发现追加一条，**永不覆盖历史**
      · 失败也记（status 标记 + error_category），因为"问过了但失败"本身是事实
      · 查询时取最新一条**成功**结果作为当前观察；失败不抹掉上一次成功
"""

from __future__ import annotations

import json
import os
import time
import urllib.error
import urllib.request
import uuid
from pathlib import Path
from typing import Any

from .control_plane import LLMControlPlane

#: 发现记录格式版本
DISCOVERY_VERSION = "1.0.0"

#: 单次发现的默认超时（秒）—— /models 是轻量 GET，不需要长超时
DEFAULT_TIMEOUT = 20

#: 错误分类（任务书 §3 要求逐项区分）
ERR_OK = ""                      # 成功
ERR_AUTH = "auth"                # 401 / 403
ERR_NOT_FOUND = "not_found"      # 404
ERR_RATE_LIMIT = "rate_limit"    # 429
ERR_SERVER = "server"            # 5xx
ERR_NETWORK = "network"          # 连不上
ERR_TIMEOUT = "timeout"          # 超时
ERR_BAD_JSON = "bad_json"        # 返回不是 JSON
ERR_NO_DATA = "no_data"          # 缺 models.data / data 不是数组
ERR_BAD_FORMAT = "bad_format"    # 结构对但条目无法解析
ERR_UNSUPPORTED = "unsupported"  # Provider 不支持标准 /models
ERR_CONFIG = "config"            # Provider 不存在 / 未启用 / 缺 base_url / 缺 key


class DiscoveryError(ValueError):
    """无法发起发现（配置层面的问题）。"""


# ---------------------------------------------------------------- 存储


def _discovery_file(root: Path | str) -> Path:
    return Path(root) / "providers" / "model_discovery.json"


def _load_log(root: Path | str) -> list[dict[str, Any]]:
    """读观察日志。损坏 → 空列表（读命令永不因日志问题失败）。"""
    p = _discovery_file(root)
    if not p.is_file():
        return []
    try:
        raw = json.loads(p.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return []
    recs = raw.get("records") if isinstance(raw, dict) else None
    return [r for r in (recs or []) if isinstance(r, dict)]


def _append_log(root: Path | str, rec: dict[str, Any]) -> None:
    """追加一条观察记录（原子写，永不覆盖历史）。"""
    p = _discovery_file(root)
    p.parent.mkdir(parents=True, exist_ok=True)
    recs = _load_log(root)
    recs.append(rec)
    tmp = p.with_suffix(".tmp")
    tmp.write_text(json.dumps({"version": DISCOVERY_VERSION, "records": recs},
                              ensure_ascii=False, indent=2), encoding="utf-8")
    os.replace(tmp, p)


# ---------------------------------------------------------------- URL 推导


def models_url_from_base(base_url: str) -> str:
    """从 provider 的 base_url 推导模型列表地址。

    providers.json 里的 base_url 是**完整 chat 端点**（如
    `https://api.deepseek.com/v1/chat/completions`），而模型列表在
    `.../v1/models` ⇒ 去掉 `/chat/completions` 再加 `/models`。

    兼容几种写法：
      · .../v1/chat/completions  → .../v1/models
      · .../v1/chat              → .../v1/models
      · .../v1                   → .../v1/models
      · .../v1/models            → 原样
    """
    b = (base_url or "").strip().rstrip("/")
    if not b:
        return ""
    for suffix in ("/chat/completions", "/chat", "/completions"):
        if b.endswith(suffix):
            b = b[: -len(suffix)]
            break
    if b.endswith("/models"):
        return b
    return b + "/models"


# ---------------------------------------------------------------- HTTP


def _classify_http_error(code: int, body: str) -> str:
    if code in (401, 403):
        return ERR_AUTH
    if code == 404:
        # 404 含义取决于内容：有些 provider 用 404 表示"没有这个接口"
        low = (body or "").lower()
        if any(k in low for k in ("model", "not found", "unknown", "unsupported")):
            return ERR_NOT_FOUND
        return ERR_NOT_FOUND
    if code == 429:
        return ERR_RATE_LIMIT
    if 500 <= code < 600:
        return ERR_SERVER
    if 400 <= code < 500:
        return ERR_UNSUPPORTED
    return ERR_SERVER


def _fetch_models(url: str, api_key: str, timeout: int) -> tuple[int, str, str]:
    """GET 模型列表。返回 (http_code, 原始文本, 错误分类)。

    ★ 刻意**不重试**：发现是观察，重试会把"当时它拒绝我"这个事实糊掉，
      也会在 429 时放大对 provider 的压力。失败如实记录即可。
    """
    req = urllib.request.Request(
        url, method="GET",
        headers={"Authorization": f"Bearer {api_key}",
                 "Accept": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:  # noqa: S310 — 只连已配置 provider
            return int(getattr(resp, "status", 200)), resp.read().decode("utf-8", "replace"), ERR_OK
    except urllib.error.HTTPError as exc:
        body = ""
        try:
            body = exc.read().decode("utf-8", "replace")
        except Exception:  # noqa: BLE001
            body = ""
        return int(exc.code), body, _classify_http_error(int(exc.code), body)
    except TimeoutError:
        return 0, "timeout", ERR_TIMEOUT
    except urllib.error.URLError as exc:
        reason = str(getattr(exc, "reason", exc))
        if "timed out" in reason.lower() or "timeout" in reason.lower():
            return 0, reason, ERR_TIMEOUT
        return 0, reason, ERR_NETWORK
    except Exception as exc:  # noqa: BLE001 — 任何其他异常都不许冒泡成"Provider 没模型"
        return 0, f"{type(exc).__name__}: {str(exc)[:300]}", ERR_NETWORK


def _parse_models(raw: str) -> tuple[list[dict[str, Any]], str, str]:
    """解析响应。返回 (模型条目列表, 错误分类, 说明)。

    ★ 空列表**不是错误**（Provider 确实可能一个模型都不给），
      但要与"解析失败"严格区分 —— 前者是事实，后者是我们看不懂。
    """
    text = (raw or "").strip()
    if not text:
        return [], ERR_BAD_JSON, "响应为空"
    try:
        data = json.loads(text)
    except ValueError as exc:
        return [], ERR_BAD_JSON, f"json 解析失败: {str(exc)[:160]}"
    if not isinstance(data, dict):
        return [], ERR_BAD_FORMAT, f"响应顶层不是对象（{type(data).__name__}）"
    items = data.get("data")
    if items is None:
        # 有些实现直接返回数组或 models 字段
        if isinstance(data.get("models"), list):
            items = data["models"]
        elif isinstance(data, list):
            items = data
        else:
            return [], ERR_NO_DATA, "响应缺少 data 字段（标准 OpenAI 形状为 {object,data}）"
    if not isinstance(items, list):
        return [], ERR_NO_DATA, f"data 不是数组（{type(items).__name__}）"

    out: list[dict[str, Any]] = []
    for it in items:
        if isinstance(it, str):
            out.append({"id": it.strip(), "_raw_type": "string"})
            continue
        if isinstance(it, dict):
            mid = str(it.get("id") or it.get("name") or "").strip()
            if not mid:
                continue
            out.append({"id": mid, "raw": dict(it)})
            continue
        # 其他形状跳过但不致命
    if items and not out:
        return [], ERR_BAD_FORMAT, "data 有条目但没有任何可解析的模型 id"
    return out, ERR_OK, ""


# ---------------------------------------------------------------- 主入口


def _provider_config(root: Path | str, provider_id: str) -> dict[str, Any]:
    """取 Provider 现有配置（只读）。"""
    plane = LLMControlPlane(Path(root) / "providers.json")
    pc = plane.get_provider(provider_id)
    if pc is None:
        raise DiscoveryError(f"provider 不存在: {provider_id}")
    return {"id": pc.id, "enabled": bool(pc.enabled),
            "base_url": str(pc.base_url or ""),
            "api_key_ref": str(pc.api_key_ref or ""),
            "models": list(pc.models or [])}


def _resolve_key(root: Path | str, provider_id: str) -> str:
    """复用既有凭据解析（与 chat 同一条路），不另建 Secret 通道。"""
    from . import streaming as _st

    prov = _st.resolve_direct_provider(root, provider_id)
    return str((prov or {}).get("api_key") or "")


def discover(root: Path | str, provider_id: str, *, timeout: int = DEFAULT_TIMEOUT,
             actor: str = "model-discovery") -> dict[str, Any]:
    """对某个 Provider 做一次模型发现，记录并返回三方对照。

    **只读**：不写 providers.json / models.json，不注册、不启用、不删除。
    """
    pid = str(provider_id or "").strip()
    if not pid:
        raise DiscoveryError("provider_id 必填")
    r = Path(root)

    cfg = _provider_config(r, pid)          # 不存在 ⇒ DiscoveryError（配置问题，不是发现结果）
    url = models_url_from_base(cfg["base_url"])

    # 无法发起的情况：如实记为一次失败的观察（不是"它没有模型"）
    if not url:
        return _record(r, pid, status="failed", error_category=ERR_CONFIG,
                       message="Provider 未配置 base_url，无法推导 /models 地址",
                       url="", discovered=None, cfg=cfg, actor=actor, http_code=0)
    if not cfg["enabled"]:
        return _record(r, pid, status="failed", error_category=ERR_CONFIG,
                       message="Provider 已禁用，本轮不发起发现（不改其状态）",
                       url=url, discovered=None, cfg=cfg, actor=actor, http_code=0)

    key = _resolve_key(r, pid)
    if not key:
        return _record(r, pid, status="failed", error_category=ERR_CONFIG,
                       message=f"Secret 未能解析（api_key_ref={cfg['api_key_ref'] or '(空)'}）",
                       url=url, discovered=None, cfg=cfg, actor=actor, http_code=0)

    t0 = time.monotonic()
    code, raw, err = _fetch_models(url, key, timeout)
    duration = round(time.monotonic() - t0, 2)

    if err:
        return _record(r, pid, status="failed", error_category=err,
                       message=_err_message(err, code, raw), url=url, discovered=None,
                       cfg=cfg, actor=actor, http_code=code, duration=duration,
                       raw=raw)

    items, perr, pmsg = _parse_models(raw)
    if perr:
        return _record(r, pid, status="failed", error_category=perr, message=pmsg,
                       url=url, discovered=None, cfg=cfg, actor=actor,
                       http_code=code, duration=duration, raw=raw)

    ids = [it["id"] for it in items]
    dup = sorted({i for i in ids if ids.count(i) > 1})
    uniq = sorted(set(ids))
    return _record(r, pid, status="ok", error_category=ERR_OK,
                   message=("发现 %d 个模型" % len(uniq)) if uniq else "发现结果为空列表",
                   url=url, discovered=uniq, cfg=cfg, actor=actor, http_code=code,
                   duration=duration,
                   raw_detail={it["id"]: it.get("raw") or {} for it in items},
                   duplicates=dup)


def _err_message(err: str, code: int, raw: str) -> str:
    base = {
        ERR_AUTH: "认证失败（key 无效或无权限）",
        ERR_NOT_FOUND: "接口不存在（该 Provider 可能不提供标准 /models）",
        ERR_RATE_LIMIT: "被限流",
        ERR_SERVER: "Provider 服务端错误",
        ERR_NETWORK: "网络连接失败",
        ERR_TIMEOUT: "请求超时",
    }.get(err, "请求失败")
    tail = (raw or "").strip()[:160]
    return f"{base}（HTTP {code}）" + (f": {tail}" if tail else "")


def _record(root: Path, pid: str, *, status: str, error_category: str, message: str,
            url: str, discovered: list[str] | None, cfg: dict[str, Any], actor: str,
            http_code: int = 0, duration: float = 0.0, raw: str = "",
            raw_detail: dict[str, Any] | None = None,
            duplicates: list[str] | None = None) -> dict[str, Any]:
    """写入一条观察记录，并返回带三方对照的结果。"""
    now = time.strftime("%Y-%m-%dT%H:%M:%S%z")
    rec = {
        "discovery_id": f"DSC-{uuid.uuid4().hex[:10]}",
        "provider_id": pid,
        "status": status,                      # ok / failed
        "error_category": error_category,
        "message": message,
        "url": url,
        "http_status": http_code,
        "duration_s": duration,
        "discovered_ids": discovered or [],
        "discovered_detail": raw_detail or {},
        "duplicates": duplicates or [],
        "declared_ids": list(cfg.get("models") or []),
        "declared_enabled": bool(cfg.get("enabled")),
        "declared_base_url": cfg.get("base_url") or "",
        "discovery_version": DISCOVERY_VERSION,
        "observed_at": now,
        "actor": actor,
    }
    if raw:
        rec["raw_response"] = (raw or "")[:2000]

    # ★ 2026-11-22 修复: comparison 必须在**落盘之前**算好并写进记录本身。
    #   原来先 _append_log 再算 comparison 并只拼进返回值 ⇒ 历史文件里没有对照结果，
    #   事后复查只能拿当前 models.json 重算，那已经不是"当时"的观察了 ✗
    #   现在: 先算（基于本次的 Registry + 本次的 Provider 声明 + 本次发现结果）→ 写进 rec
    #        → 一次性原子追加。计算逻辑仍然只有 `_compare` 一处，不复制规则。
    if status == "ok":
        rec["comparison"] = _compare(root, pid, discovered or [],
                                     list(cfg.get("models") or []))
    else:
        # 失败时没有对照 —— 明确写 None，不要留空让读方自己猜
        rec["comparison"] = None

    _append_log(root, rec)
    return rec


def _compare(root: Path, pid: str, discovered: list[str],
             declared: list[str]) -> dict[str, Any]:
    """三方对照：discovered / declared / registered。

    ★ 只报告，不改任何一边。verification 不在本模块处理（四态独立）。
    """
    from .management import _catalog  # 复用唯一目录读取

    cat = _catalog(root)
    registered_all = {m.model_id: m.provider_id
                      for m in cat.list_models(include_disabled=True)}
    registered = {mid for mid, owner in registered_all.items() if owner == pid}

    d = set(discovered)
    dec = set(declared)

    return {
        "discovered_count": len(d),
        "declared_count": len(dec),
        "registered_count": len(registered),
        # Provider 实际提供、但我们没声明 → 运行时用不上（漏配）
        "discovered_not_declared": sorted(d - dec),
        # 我们声明了、Provider 却没有 → 声明过期或打错（真会调用失败）
        "declared_not_discovered": sorted(dec - d),
        # 发现且已登记元数据 → 完整
        "discovered_and_registered": sorted(d & registered),
        # 发现但模型无元数据
        "discovered_not_registered": sorted(d - registered),
        # 登记了但 Provider 没提供（含 orphan 情形）
        "registered_not_discovered": sorted(registered - d),
        "in_sync": bool(d == dec == registered),
        "note": _compare_note(d, dec, registered),
    }


def _compare_note(d: set[str], dec: set[str], reg: set[str]) -> str:
    parts: list[str] = []
    if d - dec:
        parts.append(f"{len(d - dec)} 个模型 Provider 实际提供但 providers.json 未声明"
                     f"（运行时不会选中）")
    if dec - d:
        parts.append(f"{len(dec - d)} 个模型已在 providers.json 声明但 Provider 未返回"
                     f"（调用可能失败）")
    if d - reg:
        parts.append(f"{len(d - reg)} 个模型已发现但 models.json 无元数据")
    if reg - d:
        parts.append(f"{len(reg - d)} 个模型已登记但 Provider 未返回")
    return "；".join(parts) if parts else "三方一致"


# ---------------------------------------------------------------- 历史查询


def list_discoveries(root: Path | str, *, provider_id: str = "",
                     ok_only: bool = False, limit: int = 0) -> dict[str, Any]:
    """查发现历史（append-only，永不覆盖）。

    ★ 2026-11-22: 旧记录（修复前写入的）没有 `comparison` 字段。
      这里**如实标记**为缺失，**绝不**拿当前 models.json 重算冒充当时的对照 ——
      那会让人以为看到的是历史事实，实际是现在的状态。
    """
    recs = _load_log(root)
    if provider_id:
        recs = [x for x in recs if str(x.get("provider_id") or "") == provider_id]
    if ok_only:
        recs = [x for x in recs if x.get("status") == "ok"]
    recs = sorted(recs, key=lambda x: str(x.get("observed_at") or ""))
    if limit > 0:
        recs = recs[-limit:]
    out: list[dict[str, Any]] = []
    for rec in recs:
        item = dict(rec)
        if "comparison" not in rec:
            # 历史字段缺失：明确标注，不补算
            item["comparison"] = None
            item["comparison_missing"] = True
            item["comparison_note"] = (
                "该记录写入于 comparison 持久化修复之前，"
                "当时的三方对照未保存（不可由当前 Registry 重算还原）")
        else:
            item["comparison_missing"] = False
        out.append(item)
    return {"count": len(out), "discoveries": out}


def latest_observation(root: Path | str, provider_id: str) -> dict[str, Any]:
    """某 Provider 的**当前观察**（最近一次成功发现）。

    ★ 失败的发现不抹掉上一次成功 —— 否则"Provider 临时 429"会让面板显示"没有模型"。
      若从未成功过，如实返回 status=never（≠ 空列表）。
    """
    recs = list_discoveries(root, provider_id=provider_id)["discoveries"]
    if not recs:
        return {"provider_id": provider_id, "status": "never",
                "discovered_ids": [], "note": "从未发现过"}
    ok = [x for x in recs if x.get("status") == "ok"]
    last_attempt = recs[-1]
    if not ok:
        return {"provider_id": provider_id, "status": "failed",
                "discovered_ids": [],
                "last_error": last_attempt.get("error_category"),
                "last_message": last_attempt.get("message"),
                "note": "从未成功发现；最近一次失败（不能据此认为 Provider 没有模型）"}
    cur = ok[-1]
    stale = cur is not last_attempt
    return {"provider_id": provider_id, "status": "ok",
            "discovery_id": cur.get("discovery_id"),
            "discovered_ids": cur.get("discovered_ids") or [],
            "observed_at": cur.get("observed_at"),
            "declared_ids": cur.get("declared_ids") or [],
            "comparison": cur.get("comparison"),
            # ★ 用 list_discoveries 已经判好的标记（它知道该键是原本缺失还是显式 None）
            "comparison_missing": bool(cur.get("comparison_missing")),
            "superseded_by_failure": stale,
            "note": ("最近一次发现失败，下面是上一次成功结果"
                     if stale else "最近一次发现成功")}
