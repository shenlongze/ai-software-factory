"""ReleaseService — Release Manifest 的获取与校验（Foundation P1 / T-03）。

## 职责

1. 从**发布源**取得 Release Manifest
2. 在**真实制品文件**上校验 SHA256 与大小
3. 报告 Release 状态（published / deprecated / yanked）

## 边界

- **本模块不下载制品**（下载属 Upstream 的 ReleaseSource，且升级编排在 T-13）
- **本模块不验签**（R2 未裁决；只如实报告"未签名"）
- **只读为主**：`fetch` 会读远端/本地源；`verify` 只读文件，零写盘
- 不缓存、不落盘（缓存属 P1-2，需明确"零写盘"约束的设计）

## 发布源抽象（R1 裁决）

```
ReleaseSource (Protocol)
  ├── LocalDirSource   —— 本地目录（离线 / 测试 / 内部发布）
  ├── GitHubReleaseSource —— GitHub Releases（第一阶段默认公开发布源）
  └── (未来) PrivateRegistrySource —— 私有 registry
```

**关键约束**：GitHub 特定逻辑**不得**耦合进 Upgrade 核心。
Upgrade 只认 `ReleaseSource` 接口，不认 GitHub。

## R1 / R2 决策落地

| 决策 | 本模块体现 |
|---|---|
| R1 GitHub Releases 为默认源 | `GitHubReleaseSource`，但通过抽象访问 |
| R1 本地目录支持 | `LocalDirSource` |
| R1 保留私有源扩展 | `ReleaseSource` 是 Protocol，新源只需实现该协议 |
| R2 暂不裁决签名 | `Signature` 字段保留、解析支持、**不做验签**、明确报告未签名 |
"""

from __future__ import annotations

import json
import urllib.error
import urllib.request
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Protocol, runtime_checkable

from ai_factory_os.contracts.release import (
    CHANNELS,
    ManifestError,
    ReleaseManifest,
)


# --------------------------------------------------------------------------- 结果


@dataclass(frozen=True)
class FetchResult:
    """一次 manifest 获取的结果。失败时必须带 `error`，不得静默返回空。"""

    ok: bool
    manifest: ReleaseManifest | None
    source_kind: str
    source_ref: str
    error: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "ok": self.ok,
            "source_kind": self.source_kind,
            "source_ref": self.source_ref,
            "error": self.error,
            "release_version": self.manifest.release_version if self.manifest else None,
        }


@dataclass(frozen=True)
class VerifyResult:
    """制品验证结果。"""

    ok: bool
    release_version: str
    artifacts_verified: int
    artifacts_declared: int
    signed: bool
    signature_note: str
    failures: tuple[str, ...] = ()

    def to_dict(self) -> dict[str, Any]:
        return {
            "ok": self.ok,
            "release_version": self.release_version,
            "artifacts_verified": self.artifacts_verified,
            "artifacts_declared": self.artifacts_declared,
            "signed": self.signed,
            "signature_note": self.signature_note,
            "failures": list(self.failures),
        }


# ---------------------------------------------------------------------- 发布源


@runtime_checkable
class ReleaseSource(Protocol):
    """发布源契约。

    实现者只需回答一个问题：**给定版本（或"最新"），manifest 在哪？**

    不得在此接口中暴露任何源特有的概念（如 GitHub 的 asset id、私有源的 token）。
    Upgrade 核心只依赖本协议。
    """

    kind: str

    def describe(self) -> str:
        """人类可读的源描述，用于审计与错误信息。"""
        ...

    def fetch_manifest(self, version: str | None = None,
                       channel: str = "stable") -> FetchResult:
        """取得 manifest。

        Args:
            version: 精确版本；为 None 时取该 channel 的最新版
            channel: 发布通道
        """
        ...


class LocalDirSource:
    """本地目录发布源。

    目录结构（约定）：

        <dir>/
          channel-index.json          # 可选：{"stable": {"latest": "1.5.0"}}
          1.5.0/release-manifest.json
          1.5.0/ai_software_factory-1.5.0-py3-none-any.whl
          1.4.0/release-manifest.json
          ...

    `channel-index.json` 缺失时，按目录名（语义版本）推断最新版。
    """

    kind = "local-dir"

    def __init__(self, path: Path | str) -> None:
        self.path = Path(path)

    def describe(self) -> str:
        return f"local-dir:{self.path}"

    def _latest_version(self, channel: str) -> str | None:
        idx = self.path / "channel-index.json"
        if idx.is_file():
            try:
                data = json.loads(idx.read_text(encoding="utf-8"))
            except (OSError, json.JSONDecodeError):
                data = {}
            entry = (data.get(channel) or {}) if isinstance(data, dict) else {}
            latest = entry.get("latest") if isinstance(entry, dict) else None
            if isinstance(latest, str) and latest:
                return latest
        # 回退：按目录名挑最大语义版本（只认目录名形如 X.Y.Z[-pre] 的）
        from ai_factory_os.contracts.release import SemVer

        candidates: list[tuple[SemVer, str]] = []
        if self.path.is_dir():
            for child in self.path.iterdir():
                if not child.is_dir():
                    continue
                try:
                    candidates.append((SemVer.parse(child.name), child.name))
                except ManifestError:
                    continue
        if not candidates:
            return None
        candidates.sort(key=lambda t: t[0]._sort_key())
        return candidates[-1][1]

    def fetch_manifest(self, version: str | None = None,
                       channel: str = "stable") -> FetchResult:
        if channel not in CHANNELS:
            return FetchResult(False, None, self.kind, self.describe(),
                               f"未知通道: {channel!r}")
        if not self.path.is_dir():
            return FetchResult(False, None, self.kind, self.describe(),
                               f"发布源目录不存在: {self.path}")

        target_version = version or self._latest_version(channel)
        if not target_version:
            return FetchResult(False, None, self.kind, self.describe(),
                               f"目录中找不到通道 {channel!r} 的最新版本")

        ref = self.path / target_version / "release-manifest.json"
        if not ref.is_file():
            return FetchResult(False, None, self.kind, str(ref),
                               f"manifest 不存在: {ref}")
        try:
            text = ref.read_text(encoding="utf-8")
            manifest = ReleaseManifest.from_json(text)
        except (OSError, ManifestError) as exc:
            return FetchResult(False, None, self.kind, str(ref),
                               f"manifest 解析失败: {exc}")

        # 通道一致性：manifest 声明的通道与请求的通道不符 ⇒ 视为不可信
        if manifest.channel != channel:
            return FetchResult(
                False, None, self.kind, str(ref),
                f"manifest 声明通道 {manifest.channel!r} 与请求 {channel!r} 不符")
        return FetchResult(True, manifest, self.kind, str(ref))


class GitHubReleaseSource:
    """GitHub Releases 发布源（第一阶段默认公开发布源）。

    **只做 manifest 获取**，不处理下载、不处理认证 token（公开仓库）。
    私有仓库的 token 支持属 P1-6 / T-26 的私有源抽象。

    manifest 存放约定：Release 的 asset 中包含 `release-manifest.json`。
    """

    kind = "github-release"

    def __init__(self, repo: str, *, api_base: str = "https://api.github.com",
                 timeout: float = 10.0) -> None:
        self.repo = repo
        self.api_base = api_base.rstrip("/")
        self.timeout = timeout

    def describe(self) -> str:
        return f"github-release:{self.repo}"

    def _get_json(self, url: str) -> tuple[Any, str]:
        req = urllib.request.Request(url, headers={
            "Accept": "application/vnd.github+json",
            "User-Agent": "ai-factory-os-release-service",
        })
        try:
            with urllib.request.urlopen(req, timeout=self.timeout) as resp:
                return json.loads(resp.read().decode("utf-8")), ""
        except urllib.error.HTTPError as exc:
            return None, f"HTTP {exc.code}: {exc.reason}"
        except (urllib.error.URLError, OSError) as exc:
            return None, f"网络错误: {exc}"
        except json.JSONDecodeError as exc:
            return None, f"响应不是合法 JSON: {exc}"

    def fetch_manifest(self, version: str | None = None,
                       channel: str = "stable") -> FetchResult:
        if channel not in CHANNELS:
            return FetchResult(False, None, self.kind, self.describe(),
                               f"未知通道: {channel!r}")

        tag = f"v{version}" if version else None
        if tag:
            url = f"{self.api_base}/repos/{self.repo}/releases/tags/{tag}"
        else:
            # 未指定版本：取该通道的最新 Release。
            # 约定：stable 用 latest，其它通道用 prerelease 标记 + 名称前缀筛选。
            url = f"{self.api_base}/repos/{self.repo}/releases/latest"

        data, err = self._get_json(url)
        if err:
            return FetchResult(False, None, self.kind, url, err)
        if not isinstance(data, dict):
            return FetchResult(False, None, self.kind, url, "响应结构非法")

        # 通道判定（明确比较，不靠猜）
        if channel == "stable" and data.get("prerelease"):
            return FetchResult(
                False, None, self.kind, url,
                "最新 Release 是预发布版，不属于 stable 通道")
        if channel in ("beta", "nightly") and not data.get("prerelease"):
            return FetchResult(
                False, None, self.kind, url,
                f"{channel} 通道需要预发布版，但最新 Release 是正式版")

        assets = data.get("assets") or []
        if not isinstance(assets, list):
            return FetchResult(False, None, self.kind, url, "assets 结构非法")
        manifest_url = None
        for a in assets:
            if isinstance(a, dict) and a.get("name") == "release-manifest.json":
                manifest_url = a.get("browser_download_url") or a.get("url")
                break
        if not manifest_url:
            return FetchResult(
                False, None, self.kind, url,
                "Release 中缺少 release-manifest.json 资产")

        raw, err = self._get_json(str(manifest_url))
        if err:
            return FetchResult(False, None, self.kind, str(manifest_url), err)
        try:
            manifest = ReleaseManifest.from_dict(raw)
        except ManifestError as exc:
            return FetchResult(False, None, self.kind, str(manifest_url),
                               f"manifest 解析失败: {exc}")

        if manifest.channel != channel:
            return FetchResult(
                False, None, self.kind, str(manifest_url),
                f"manifest 声明通道 {manifest.channel!r} 与请求 {channel!r} 不符")
        return FetchResult(True, manifest, self.kind, str(manifest_url))


# ---------------------------------------------------------------------- 服务


class ReleaseService:
    """Release Manifest 的读取与校验。

    **只读服务**：`fetch` 读源、`verify` 读文件，均不写任何东西。
    """

    def __init__(self, source: ReleaseSource | None = None) -> None:
        if source is None:
            raise ValueError(
                "ReleaseService 必须显式指定发布源（R1：不得硬编码默认源）")
        self.source = source

    # ------------------------------------------------------------------ 读取

    def fetch(self, version: str | None = None,
              channel: str = "stable") -> FetchResult:
        return self.source.fetch_manifest(version=version, channel=channel)

    # ------------------------------------------------------------------ 校验

    def verify(self, manifest: ReleaseManifest,
               artifact_dir: Path | str | None = None) -> VerifyResult:
        """★ 校验 manifest 完整性，并在给出目录时校验**真实制品文件**。

        没有 `artifact_dir` 时明确报告"未做文件级校验" —— 不伪装成已验证。
        """
        report = manifest.verify_integrity(artifact_dir=artifact_dir)
        return VerifyResult(
            ok=bool(report["ok"]),
            release_version=str(report["release_version"]),
            artifacts_verified=int(report["artifacts_verified"]),
            artifacts_declared=int(report["artifacts_declared"]),
            signed=bool(report["signed"]),
            signature_note=str(report["signature_note"]),
            failures=tuple(report["failures"]),
        )

    def verify_artifacts_in(self, manifest: ReleaseManifest,
                            artifact_dir: Path | str) -> VerifyResult:
        """比 `verify()` 更强：**要求**做文件级校验。"""
        return self.verify(manifest, artifact_dir=artifact_dir)

    # ------------------------------------------------------------- 状态查询

    def is_installable(self, manifest: ReleaseManifest) -> tuple[bool, str]:
        """该 Release 是否允许升级到。

        `yanked` ⇒ 拒绝（严重缺陷已撤回）。
        `deprecated` ⇒ 允许但提示（有更好版本）。
        """
        if manifest.state == "yanked":
            return False, "该 Release 已撤回（yanked），拒绝升级"
        if manifest.state == "deprecated":
            return True, "该 Release 已废弃（deprecated），存在更新的推荐版本"
        if manifest.state == "published":
            return True, ""
        return False, f"未知 Release 状态: {manifest.state!r}"


def find_artifact_path(manifest: ReleaseManifest, artifact_dir: Path | str,
                       kind: str = "wheel") -> Path | None:
    """在目录中定位 manifest 声明的制品（按文件名精确匹配，不猜）。"""
    art = manifest.artifact_of(kind)
    if art is None:
        return None
    p = Path(artifact_dir) / art.name
    return p if p.is_file() else None
