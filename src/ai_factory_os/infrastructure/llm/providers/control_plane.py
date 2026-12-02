"""src/ai_factory_os/infrastructure/llm/providers/control_plane.py — LLM Control Plane v1 (S10-021 Phase 1)。

Provider 配置管理面: providers.json 持久化 (~/.factory/providers.json) +
Credential api_key_ref 引用管理 + 装配决策 (workflow_runner 接线契约)。

设计依据: docs/sprint10/S10-021-phase1-design.md (Rev 2, 已确认)。
- D2: providers.json 存 ~/.factory/providers.json (HOME 可注入隔离 — 测试用 tmp)
- D3: api_key_ref 沿用现有 env:VAR 语义 (同 config.py:_resolve_env_ref)
- D4: 优先级 进程 env > 项目 .env > config.json > providers.json > 内置默认;
  workflow_runner 接线时 providers.json 的 enabled provider 优先, fallback
  现有 get_llm() 兼容不破坏
- D8: key 本体永不入 logger — 只输出 ref / configured=True|False
- ollama 语义: enabled 的 ollama 无 key 也算可用 (本地模型)

数据模型 (pydantic):
- ProviderConfig {id, enabled, models[], base_url?, api_key_ref?, metadata{}}
  — Provider 不绑单模型 (models 列表, Router Decision 兼容)
- ProviderConfigFile {version: 1, providers: {id: ProviderConfig}}
- ProviderSelection {provider_id, model_id?, source, reason, score?}
  — Routing Decision 预留结构 (Phase 4 Router 复用, 字段兼容扩展)

持久化: 原子写 (临时文件 + os.replace — 同 factory-core/providers/store.py
模式); 缺失文件 → 空配置; 损坏 JSON/结构不符/模型校验失败 → 响亮
CorruptProviderFileError (绝不静默返回空)。

铁律: api_key_ref 只存引用 (如 "env:DEEPSEEK_API_KEY"), 不存明文 key。
"""

from __future__ import annotations

import json
import logging
import os
from collections.abc import Mapping
from pathlib import Path
from typing import Any

from pydantic import BaseModel, Field, ValidationError

from ai_factory_os.infrastructure.config.provider import PROVIDER_DEFAULTS

logger = logging.getLogger("factory.llm_control")

#: providers.json 落盘格式版本
CONFIG_FILE_VERSION = 1


class ProviderConfig(BaseModel):
    """单个 Provider 的持久化配置 (providers.json 条目; 不绑单模型)。"""

    id: str  # provider id (deepseek/openai/anthropic/ollama)
    enabled: bool = False
    models: list[str] = Field(default_factory=list)  # 多模型列表 (Router Decision 兼容)
    base_url: str | None = None  # None → 用内置默认
    api_key_ref: str | None = None  # env:VAR 引用或空 (ollama 可空); 只存引用不存明文
    metadata: dict[str, Any] = Field(default_factory=dict)  # 扩展字段 (费率/display/未来路由元数据)


class ProviderConfigFile(BaseModel):
    """providers.json 落盘格式。"""

    version: int = CONFIG_FILE_VERSION
    providers: dict[str, ProviderConfig] = Field(default_factory=dict)
    #: 跨 provider 降级链（显式顺序；空 → 按 enabled+key 顺序自动降级）。
    #: 只存 provider id —— 不含任何凭据信息（key 永不落盘）。
    fallback_chain: list[str] = Field(default_factory=list)


class ProviderSelection(BaseModel):
    """Routing Decision 预留结构 (Phase 4 Router 复用, 字段兼容扩展)。"""

    provider_id: str
    model_id: str | None = None
    source: str = "control-plane"  # 决策来源 (用户指定/项目规则/系统推荐/默认/control-plane)
    reason: str = ""  # 决策理由
    score: float | None = None  # 未来 Router 打分 (当前 None)


class ProviderFileError(Exception):
    """providers.json 基础异常。"""


class CorruptProviderFileError(ProviderFileError):
    """providers.json 损坏 (JSON 解析失败 / 结构不符 / 模型校验失败)。"""


def _default_providers_file() -> Path:
    """默认落盘位置 ~/.factory/providers.json (HOME 重定向即隔离 — 冒烟/测试用)。"""
    return Path.home() / ".factory" / "providers.json"


def _parse_env_file(path: Path) -> dict[str, str]:
    """项目 .env 解析 (同 config.py 语义: KEY=VALUE; # 注释; export 前缀; 引号剥离)。

    独立构造 ControlPlane (无 ConfigProvider 注入) 时用于 .env 兜底层;
    失败安全: 缺失/不可读 → 空层。
    """
    values: dict[str, str] = {}
    try:
        text = path.read_text(encoding="utf-8")
    except OSError:
        return values
    for raw in text.splitlines():
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        if line.startswith("export "):
            line = line[7:].strip()
        if "=" not in line:
            continue
        key, _, value = line.partition("=")
        key = key.strip()
        value = value.strip()
        if not key:
            continue
        if len(value) >= 2 and value[0] == value[-1] and value[0] in ("'", '"'):
            value = value[1:-1]
        values[key] = value
    return values


class LLMControlPlane:
    """Provider 配置管理面: 持久化 providers.json + 解析 + 装配决策。

    构造参数均可注入 (测试/冒烟用):
    - providers_file: 落盘路径 (缺省 ~/.factory/providers.json)
    - environ: 进程环境映射 (缺省 os.environ 实时读取 — monkeypatch.setenv 可见)
    - config: ConfigProvider (可选; 提供时 .env 层复用其已解析值 — 与
      config.py 同源, D4 优先级一致; 独立构造时自解析项目 .env)
    """

    def __init__(
        self,
        providers_file: str | Path | None = None,
        environ: Mapping[str, str] | None = None,
        config: Any | None = None,
    ) -> None:
        self._providers_file = (
            Path(providers_file)
            if providers_file is not None
            else _default_providers_file()
        )
        self._environ = os.environ if environ is None else environ
        self._config = config
        self._data = self.load()

    # ------------------------------------------------------------------ 持久化

    @property
    def path(self) -> Path:
        """providers.json 落盘路径。"""
        return self._providers_file

    def load(self) -> ProviderConfigFile:
        """原子读 providers.json; 缺失 → 空配置; 损坏 → 响亮错误 (不静默)。"""
        path = self._providers_file
        if not path.exists():
            self._data = ProviderConfigFile()
            return self._data
        try:
            raw = json.loads(path.read_text(encoding="utf-8"))
        except json.JSONDecodeError as exc:
            raise CorruptProviderFileError(
                f"corrupt provider file: {path}: {exc}"
            ) from exc
        except OSError as exc:
            raise ProviderFileError(f"provider file unreadable: {path}: {exc}") from exc
        if not isinstance(raw, dict):
            raise CorruptProviderFileError(
                f"corrupt provider file: {path}: expected JSON object"
            )
        try:
            data = ProviderConfigFile.model_validate(raw)
        except ValidationError as exc:
            raise CorruptProviderFileError(
                f"corrupt provider file: {path}: {exc}"
            ) from exc
        self._data = data
        return self._data

    def save(self, data: ProviderConfigFile) -> None:
        """原子写 (临时文件 + os.replace — 同 factory-core/providers/store.py 模式)。"""
        path = self._providers_file
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.parent / f".{path.name}.{os.getpid()}.tmp"
        tmp.write_text(
            json.dumps(data.model_dump(), ensure_ascii=False, indent=2),
            encoding="utf-8",
        )
        os.replace(tmp, path)
        self._data = data

    def reload(self) -> ProviderConfigFile:
        """重读磁盘 (重启恢复验证入口: save → 新实例构造/reload 往返一致)。"""
        return self.load()

    # ------------------------------------------------------------------ 查询

    def list_providers(self) -> list[ProviderConfig]:
        """全部 Provider 配置 (含 disabled)。"""
        return list(self._data.providers.values())

    def get_provider(self, provider_id: str) -> ProviderConfig | None:
        """按 id 取 Provider 配置 (不存在 → None)。"""
        return self._data.providers.get(provider_id)

    def enabled_providers(self) -> list[ProviderConfig]:
        """enabled 的 Provider 配置列表。"""
        return [p for p in self._data.providers.values() if p.enabled]

    def is_enabled(self, provider_id: str) -> bool:
        """Provider 是否启用 (不存在 → False)。"""
        p = self.get_provider(provider_id)
        return bool(p is not None and p.enabled)

    # ------------------------------------------------------------------ 变更

    def enable(self, provider_id: str, **overrides: Any) -> ProviderConfig:
        """启用 provider (不存在则创建); 返回保存后状态。"""
        return self._upsert(provider_id, enabled=True, overrides=overrides)

    def disable(self, provider_id: str) -> ProviderConfig:
        """禁用 provider (不存在则创建 disabled 条目); 返回保存后状态。"""
        return self._upsert(provider_id, enabled=False, overrides={})

    def set_config(self, provider_id: str, **overrides: Any) -> ProviderConfig:
        """更新 provider 配置 (enabled/models/base_url/api_key_ref/metadata);
        返回保存后状态。不改变既有 enabled 状态 (除非显式传入 enabled=)。"""
        return self._upsert(provider_id, enabled=None, overrides=overrides)

    def _upsert(
        self,
        provider_id: str,
        *,
        enabled: bool | None,
        overrides: dict[str, Any],
    ) -> ProviderConfig:
        existing = self.get_provider(provider_id)
        data = existing.model_dump() if existing is not None else {"id": provider_id}
        for key, value in overrides.items():
            if key not in {"enabled", "models", "base_url", "api_key_ref", "metadata"}:
                raise ValueError(f"llm_control: unknown provider field {key!r}")
            data[key] = value
        if enabled is not None:
            data["enabled"] = enabled
        data["id"] = provider_id  # id 恒等于字典键 (overrides 不允许覆盖 id)
        pc = ProviderConfig.model_validate(data)
        self._data.providers[provider_id] = pc
        self.save(self._data)
        return pc

    # ------------------------------------------------------------------ key 解析 (禁明文日志)

    def pool_for(self, provider_id: str):
        """该 provider 的凭据池（<data_dir>/credentials/<provider>.json；不存在→空池）。

        池里只存环境变量名，不存 key 本体 —— key 永不落盘（D8 同口径）。
        """
        try:
            from ai_factory_os.infrastructure.llm.credential_pool import CredentialPool
            return CredentialPool.load(
                provider_id, Path(self.path).parent / "credentials" / f"{provider_id}.json")
        except Exception:  # noqa: BLE001 — 池不可用 → 走单条回落（失败安全）
            return None

    def _resolve_from_pool(self, provider_id: str) -> str:
        """池优先: 有池且有可用条目 → 用 peek 选中的 env 变量取 key（peek 无副作用）。

        用 peek 而非 select: resolve_api_key 会被 doctor/status 频繁调用，
        不能让它消耗轮转计数（真正的轮转由调用方显式 acquire）。
        """
        pool = self.pool_for(provider_id)
        if pool is None or not pool.has_credentials():
            return ""
        env = {e.env_var: self._resolve_env_ref(f"env:{e.env_var}") for e in pool.entries}
        picked = pool.peek()
        return env.get(picked.env_var, "") if picked else ""

    def resolve_api_key(self, provider_id: str) -> str:
        """key 解析（池优先 → 单条回落）: 池有可用条目 → 用它选中的 env 变量；
        否则 "env:VAR" → 进程 env → 项目 .env → 空串。

        ollama / 未配置 ref → 空串 (本地模型无需 key)。任何 logger 只输出
        ref 或 configured=True/False, 绝不输出 key 本体 (D8)。
        """
        pc = self.get_provider(provider_id)
        if pc is None:
            return ""
        pooled = self._resolve_from_pool(provider_id)
        if pooled:
            return pooled
        if not pc.api_key_ref:
            return ""
        ref = pc.api_key_ref
        key = self._resolve_env_ref(ref)
        logger.debug(
            "llm_control: resolve_api_key provider=%s ref=%s configured=%s",
            provider_id,
            ref,
            bool(key),
        )
        return key

    def _resolve_env_ref(self, raw: str) -> str:
        """env:VAR 引用解析: 进程环境 → .env 层 → 空串 (同 config.py 语义, D3)。

        非 env: 前缀原样返回 (兼容 config.py 语义; 正常配置只存 env: 引用 —
        明文 key 不入 providers.json)。
        """
        if not raw.startswith("env:"):
            return raw
        name = raw[4:].strip()
        if not name:
            return ""
        val = self._environ.get(name, "")
        if val:
            return val
        return self._env_layer().get(name, "")

    def _env_layer(self) -> dict[str, str]:
        """.env 层: 优先复用 ConfigProvider 已解析值 (同源); 否则读 **factory 自己的** .env。

        ★ 2026-09-21 修: 原来回落读 `control_plane.py 自己所在目录/.env`（源码目录内 = 死路）
          ⇒ 而 `factory provider add` 把 key 写在别处 ⇒ 写读不同源 ⇒ "配了 key 却不生效"。
          现在与 `_write_env_key()` 对齐到同一处: 配置模块的 `_default_env_file()`
          = `~/.factory/.env`。

        ★ 2026-11-21 修（--root 假隔离，同 N-05 那类问题）:
          原来只读 `~/.factory/.env`，**无视 config 文件所在目录** ⇒ 隔离 root 下
          （`--root /tmp/x` 配了 providers.json + .env）key 永远解析不到，
          `provider test` / `model test` 会把"环境里没 key"误报成"配置有问题" ✗
          现在: 先试 `<config 所在目录>/.env`（即 `<root>/.env`），没有再回落 ~/.factory。
        """
        cfg = self._config
        if cfg is not None:
            values = getattr(cfg, "_env_values", None)
            if isinstance(values, dict) and values:
                return values
        # ① 与本 ControlPlane 的 providers.json 同目录的 .env（隔离 root 的正确来源）
        try:
            local = Path(self._providers_file).parent / ".env"
            if local.is_file():
                return _parse_env_file(local)
        except Exception:  # noqa: BLE001 — 路径异常就继续回落
            pass
        # ② 回落全局 ~/.factory/.env
        try:
            from ai_factory_os.infrastructure.config.provider import _default_env_file
            return _parse_env_file(_default_env_file())
        except Exception:  # noqa: BLE001 — 路径助手不可用 ⇒ 不再瞎猜目录
            return {}

    # ------------------------------------------------------------------ 降级链

    def fallback_chain(self) -> list[str]:
        """跨 provider 降级链（providers.json 的 fallback_chain；空 → 只有默认顺序）。

        语义: 主 provider 不可用（无 key / 池全耗尽 / 被停用）→ 按链依次尝试下一个。
        """
        try:
            return [str(x) for x in self.load().fallback_chain]
        except Exception:  # noqa: BLE001 — 读不到 → 空链（回落既有行为）
            return []

    def set_fallback_chain(self, chain: list[str]) -> list[str]:
        """写入降级链（只保留真实存在的 provider id；返回实际写入的链）。"""
        known = {pc.id for pc in self.list_providers()}
        clean: list[str] = []
        for pid in chain:
            pid = str(pid).strip()
            if pid and pid in known and pid not in clean:
                clean.append(pid)
        try:
            data = self.load()
            data.fallback_chain = clean          # 改模型字段（不绕 schema）
            self.save(data)
        except Exception:  # noqa: BLE001
            return []
        return clean

    def fallback_order(self) -> list[str]:
        """候选顺序: 降级链中可用者优先 → 其余 enabled+key 者补齐（去重）。

        这是"主不可用就下一个"的实际取值来源。
        """
        usable = [pc.id for pc in self.enabled_providers()
                  if pc.id == "ollama" or self.resolve_api_key(pc.id)]
        chain = [p for p in self.fallback_chain() if p in usable]
        return chain + [p for p in usable if p not in chain]

    # ------------------------------------------------------------ provider 增删

    def add_provider(self, provider_id: str, *, base_url: str = "",
                     models: list[str] | None = None, env_ref: str = "",
                     display: str = "") -> ProviderConfig:
        """新增/更新 provider。env_ref 只接受 env: 前缀（明文 key 不入配置）。"""
        if env_ref and not env_ref.startswith("env:"):
            raise ValueError("env_ref 只接受 env:VAR 引用（明文 key 不入 providers.json）")
        overrides: dict[str, Any] = {
            "models": list(models or []),
            "base_url": base_url,
            "api_key_ref": env_ref,
            "metadata": {"display": display or provider_id},
        }
        return self._upsert(provider_id, enabled=True, overrides=overrides)

    def remove_provider(self, provider_id: str) -> bool:
        """删除 provider（不存在 → False）。同时从降级链里摘掉。"""
        try:
            data = self.load()
            if provider_id not in data.providers:
                return False
            data.providers.pop(provider_id)
            data.fallback_chain = [p for p in data.fallback_chain if p != provider_id]
            self.save(data)
            return True
        except Exception:  # noqa: BLE001
            return False

    # ------------------------------------------------------------------ 装配决策

    def any_enabled_with_key(self) -> bool:
        """至少一个 enabled provider 且 key 可解析 (ollama 本地无需 key → True)。"""
        for pc in self.enabled_providers():
            if pc.id == "ollama":
                return True
            if self.resolve_api_key(pc.id):
                return True
        return False

    def selected_provider_id(self) -> str | None:
        """选中的 provider id —— 【降级链优先】: 链中第一个可用者；链空/全不可用
        → 回落"第一个 enabled 且 key 可解析"(ollama 含; 无 → None)。
        """
        order = self.fallback_order()
        return order[0] if order else None

    def default_provider_id(self) -> str | None:
        """**默认 Provider 的唯一事实权威**（P-054 收敛）。

        ★ 架构裁决: `providers.json.fallback_chain[0]` 是默认 Provider 的**唯一**来源。
          catalog.json 的 `default` 字段**不再作为事实**（历史字段保留但不读不写 ✓）。
          ⇒ CLI list/show、dashboard、run --plan 全部走本方法, 不各自解析 catalog。

        与 `selected_provider_id()` 的区别（★ 别混用）:
          · `default_provider_id()` = **配置声明**的默认（链首, 不看可用性）——用于展示/选择
          · `selected_provider_id()` = **运行时实际选中**（链中第一个**可用**者）——用于发起调用
        链空 → None（调用方自行明确失败, 不静默替换 ✓）。
        """
        try:
            chain = [str(x) for x in self.fallback_chain() if str(x).strip()]
        except Exception:  # noqa: BLE001 — 配置不可读 ⇒ 无默认（不猜）
            return None
        return chain[0] if chain else None

    def default_provider_status(self) -> dict[str, Any]:
        """默认 Provider 的**展示状态**（P-071 展示层修复）。

        ★ 区分两个概念（原来混淆，导致"默认显示 deepseek、实际跑 ollama"）：
          · configured default = `default_provider_id()` = fallback_chain[0]
            —— 是**配置声明**，不看可用性，返回值语义不变
          · selected runtime   = `selected_provider_id()` —— 实际会被选中的
            —— 链中第一个 enabled + 凭据可解析者

        本方法只**读出并并列展示**两者与默认项的真实状态，不改变任何选择逻辑。
        """
        configured = self.default_provider_id()
        selected = self.selected_provider_id()
        pc = self.get_provider(configured) if configured else None
        enabled = None if pc is None else bool(pc.enabled)
        has_key = (None if pc is None or not configured
                   else (bool(self.resolve_api_key(str(configured))) if pc.enabled else False))
        # 默认项是否真的会被用上
        in_use = bool(configured and configured == selected)
        reasons: list[str] = []
        if configured is None:
            reasons.append("未配置默认 Provider（fallback_chain 为空）")
        else:
            if pc is None:
                reasons.append(f"默认 Provider {configured!r} 在配置中不存在")
            elif not pc.enabled:
                reasons.append(f"默认 Provider {configured!r} 已禁用")
            elif not has_key:
                reasons.append(f"默认 Provider {configured!r} 凭据不可解析")
        if configured and selected and configured != selected:
            reasons.append(f"实际运行时选中 {selected!r}（已按可用性切换）")
        return {
            "configured_default": configured,
            "configured_default_enabled": enabled,
            "configured_default_key_ok": has_key,
            "selected_runtime": selected,
            "default_in_use": in_use,
            "diverged": bool(configured and selected and configured != selected),
            "fallback_chain": self.fallback_chain(),
            "reasons": reasons,
        }

    # ---------------------------------------------------------------- R4: 契约化兜底
    def select_decision(self, request: Any = None) -> Any:
        """【兼容委托】→ 统一路由入口 `LLMRouter.route()`。

        ★ 2026-11-22（R-01 架构裁决）: 本方法**不再独立实现** L1/L5。
          裁决明确「LLMRouter.route() 是唯一生产路由决策权威」「select_decision()
          不再作为独立决策器，后续收敛为兼容委托入口」。
          原来这里自带的 L1（只校验 provider 存在/启用）+ L5（models[0]）是
          **第二套决策实现** ⇒ 与 Router 的 L1 会给出不同结论（例如 Router 会做
          model 归属校验，这里不会）。现已全部删除，改为委托。

        保留理由：它是公开 API，可能被外部调用；改为委托后语义**变强**（L1 多了
        model 归属校验、L5 走同一套），返回值仍是 `RouteDecision`，契约兼容。

        失败语义：Router 的 L1 非法会抛 `UserExplicitError`（RouterError 子类）；
        此处转成 `ValueError` 以保持本方法原有契约（调用方按 ValueError 捕获）。
        """
        from ai_factory_os.contracts.llm.routing import RouteRequest
        from ai_factory_os.infrastructure.llm.providers.model_catalog import ModelCatalog
        from ai_factory_os.infrastructure.llm.providers.router import (
            LLMRouter,
            RouterError,
        )

        req = request if isinstance(request, RouteRequest) else RouteRequest()
        # ModelCatalog 与 ControlPlane 同根（<root>/models.json）
        _models_file = Path(self._providers_file).parent / "models.json"
        try:
            catalog = (ModelCatalog(_models_file, control_plane=self)
                       if _models_file.is_file() else None)
            router = LLMRouter(control_plane=self, model_catalog=catalog)
            return router.route(
                task_type=req.task_type or None,
                required_capabilities=list(req.required_capabilities or ()) or None,
                explicit_provider=req.explicit_provider,
                explicit_model=req.explicit_model,
            )
        except RouterError as exc:
            raise ValueError(str(exc)) from exc

    def _estimate_cost(self, spec: Any, req: Any) -> float | None:
        """估 prompt 侧成本 —— ★ 诚实原则: 缺 spec / 未给 token 数 → None。

        为什么不用 0.0（本次真跑发现 ✗）: 0.0 会被读成「免费」，而 None 才是「未知」。
        """
        if spec is None:
            return None
        ctx = getattr(req, "context_tokens", None)
        if ctx is None:
            return None
        return spec.estimate_cost_usd(int(ctx), 0)

    def _spec_for(self, pc: Any, model_id: str) -> Any:
        """把 ProviderConfig + model 映射为契约 ModelSpec（含费率 → 可算成本 ✓）。

        ★ 未知模型 / 未知窗口 → 单价与窗口一律 None ✗ 不透传 0（本次真跑发现 ✗）:
           契约 docstring 承诺「缺单价 → None（不臆造）」，而 _model_prices 对未知模型
           返回 (0.0, 0.0) —— 直接透传会被契约当成「真单价 0」→ 报「成本 $0」✓✗
        """
        try:
            from ai_factory_os.contracts.llm.provider import ModelSpec
            from ai_factory_os.infrastructure.llm.gateway import _model_prices, model_context_window
            _p, _c = _model_prices(model_id)
            _known = bool(_p) or bool(_c)
            return ModelSpec(
                id=model_id, provider_id=str(getattr(pc, "id", "")),
                display=model_id, context_window=(model_context_window(model_id) or None),
                capabilities=(),
                input_rate_per_1k=(_p / 1000.0) if _known else None,
                output_rate_per_1k=(_c / 1000.0) if _known else None,
            )
        except Exception:  # noqa: BLE001 — 规格缺失不影响决策 ✓
            return None

    def select(
        self,
        task_type: str | None = None,
        required_capabilities: list[str] | None = None,
    ) -> ProviderSelection | None:
        """装配决策 (v1): 第一个 enabled + key 可解析的 ProviderSelection。

        source="control-plane"; task_type/required_capabilities 为 Router
        预留参数 (Phase 4 在此扩展 source/reason/score, 签名兼容)。
        """
        pid = self.selected_provider_id()
        if pid is None:
            return None
        pc = self.get_provider(pid)
        assert pc is not None
        return ProviderSelection(
            provider_id=pid,
            model_id=pc.models[0] if pc.models else None,
            source="control-plane",
            reason="first enabled provider with resolvable key (v1, no router)",
        )

    def resolve_runtime_config(self, provider_id: str, model_id: str | None = None) -> dict[str, Any] | None:
        """ControlPlane → workflow_runner 装配契约。

        返回 {provider, model, base_url, api_key, key_env, 费率}; 无此 provider → None。

        ★ 2026-11-22（R-01）: 新增 `model_id` 参数。
          原来 model **固定取 `pc.models[0]`** —— 这正是 R-01 的根因：
          路由层已经决定了用哪个 model，执行层却在这里又用 models[0] 覆盖 ✗
          现在: 显式给了 model_id 就用它（路由决定的），没给才回落 models[0]
          （兼容旧调用者）；且**校验 model_id 属于该 Provider 声明集合**，
          不属于则返回 None（调用方必须明确失败，不能静默换模型）。
        """
        pc = self.get_provider(provider_id)
        if pc is None:
            return None
        defaults = PROVIDER_DEFAULTS.get(provider_id, {})
        declared = [str(x) for x in (pc.models or [])]
        if model_id is not None:
            mid = str(model_id)
            if mid and mid not in declared:
                # ★ 路由给了 Provider 不认的模型 ⇒ 失败关闭（不回落 models[0]）
                logger.warning(
                    "llm_control: model %r 不在 provider %r 的声明集合 %s 内 —— 拒绝装配",
                    mid, provider_id, declared)
                return None
            model = mid or (declared[0] if declared else defaults.get("model"))
        else:
            model = declared[0] if declared else defaults.get("model")
        base_url = pc.base_url or defaults.get("base_url")
        meta = pc.metadata or {}
        input_rate = meta.get("input_rate_per_1k")
        if input_rate is None:
            input_rate = defaults.get("input_rate_per_1k")
        output_rate = meta.get("output_rate_per_1k")
        if output_rate is None:
            output_rate = defaults.get("output_rate_per_1k")
        # ★ B1 修复(2026-11-21): 请求超时可配置 —— 原来装配点从不传 timeout,
        #   OpenAIProvider 吃默认 120s; 本地慢模型(实测 89.5s 才出 63 字)生成
        #   7 节结构化产物必然超时 ⇒ chain 第⑤步必挂(实测 292s 才报 timed out)。
        #   来源优先级: providers.json metadata.timeout_s > 内置默认(120 ≈ 原行为)。
        timeout_s = meta.get("timeout_s")
        try:
            timeout_s = float(timeout_s) if timeout_s is not None else None
        except (TypeError, ValueError):
            timeout_s = None
        return {
            "provider": provider_id,
            "model": model,
            "base_url": base_url,
            "api_key": self.resolve_api_key(provider_id),
            "key_env": defaults.get("key_env"),
            "input_rate_per_1k": input_rate,
            "output_rate_per_1k": output_rate,
            # Provider 级扩展请求体 (如 ollama reasoning_effort="none");
            # 未配置 ⇒ None (装配侧不传, 请求体不变 ✓)
            "extra_body": meta.get("extra_body"),
            # 未配置 ⇒ None (装配侧沿用 Adapter 默认 120s, 与修复前逐字节一致)
            "timeout_s": timeout_s,
        }
