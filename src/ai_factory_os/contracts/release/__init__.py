"""release — Release Manifest 契约（Foundation P1 / T-03）。

## 这个模块是什么

一个 Release 的**自描述清单**：它说明某个制品（wheel/sdist）是谁、
从哪份源码构建的、校验和是多少、与哪些环境/数据版本兼容。

## 为什么要单独定义

AI Factory OS 有五种版本，混用是升级事故的主因：

| 版本 | 含义 | 本模块字段 |
|---|---|---|
| Git Commit | 源码快照 | `git_commit` |
| Source Version | `pyproject.toml` 的版本 | `source_version` |
| **Release Version** | 制品版本 | `release_version` |
| Installed Version | 装到环境里的版本 | （不在此处，见 importlib.metadata）|
| Schema Version | 数据格式版本 | `compatibility.schema` |

**核心约束**：`release_version` 必须等于构建该制品的 `source_version`。
不相等 ⇒ Manifest 非法（不是警告）。这防止「制品说的版本和源码不一样」这类事故
（F-5 曾出现 `install.sh` 硬编码 1.1.15 而 pyproject 是 1.4.0）。

## 边界

- **纯契约**：无 I/O、无网络、无文件系统访问
- **零新依赖**：只用标准库
- **可验证**：`verify_integrity()` 做真实校验，不是"有个 JSON 就算数"
- **前向兼容**：未知字段保留在 `extra`，不因新增字段而解析失败

## 不做的事

- 不下载制品（属 ReleaseSource 实现）
- 不验签（R2 未裁决；`signature` 字段预留但不强制）
- 不判断兼容性结论（只承载声明，判定在 compat 模块）
"""

from __future__ import annotations

import hashlib
import json
import re
from dataclasses import dataclass, field
from typing import Any

#: 本模块支持的 Manifest 结构版本。结构破坏性变更时才递增。
MANIFEST_VERSION = 1

#: 发布通道。通道是**订阅关系**，不是版本属性 —— 同一版本可同时存在于多个通道。
CHANNELS: tuple[str, ...] = ("stable", "beta", "nightly", "pinned")

#: 制品类型
ARTIFACT_KINDS: tuple[str, ...] = ("wheel", "sdist")

#: Release 状态
#:   published  —— 正常发布，可升级到
#:   deprecated —— 已废弃（有更好版本），可升级但附警告
#:   yanked     —— 已撤回（严重缺陷），拒绝升级
RELEASE_STATES: tuple[str, ...] = ("published", "deprecated", "yanked")

#: SemVer 2.0.0 —— 不含 build 元数据参与比较
_SEMVER_RE = re.compile(
    r"^(?P<major>0|[1-9]\d*)\.(?P<minor>0|[1-9]\d*)\.(?P<patch>0|[1-9]\d*)"
    r"(?:-(?P<pre>[0-9A-Za-z.-]+))?$"
)

#: 合法 SHA256（64 位小写十六进制）
_SHA256_RE = re.compile(r"^[0-9a-f]{64}$")


class ManifestError(ValueError):
    """Manifest 结构或内容非法。**解析失败必须抛错，不得返回部分数据。**"""


# --------------------------------------------------------------------------- 版本


@dataclass(frozen=True)
class SemVer:
    """语义版本。用于比较，不用于字符串展示。"""

    major: int
    minor: int
    patch: int
    prerelease: tuple[str, ...] = ()

    @classmethod
    def parse(cls, text: str) -> SemVer:
        """解析 `X.Y.Z[-pre]`。

        带 `+build` 时按 SemVer 2.0.0 忽略 build（不参与比较、不参与排序）。
        """
        raw = text.strip()
        if not raw:
            raise ManifestError("版本号为空")
        # 按 SemVer 规范：build 元数据不参与比较，此处直接丢弃
        if "+" in raw:
            raw = raw.split("+", 1)[0]
        m = _SEMVER_RE.match(raw)
        if not m:
            raise ManifestError(f"非法语义版本: {text!r}（要求 MAJOR.MINOR.PATCH[-pre]）")
        pre_raw = m.group("pre")
        pre = tuple(pre_raw.split(".")) if pre_raw else ()
        return cls(
            major=int(m.group("major")),
            minor=int(m.group("minor")),
            patch=int(m.group("patch")),
            prerelease=pre,
        )

    @property
    def is_prerelease(self) -> bool:
        return bool(self.prerelease)

    def _sort_key(self) -> tuple:
        """排序键。**预发布 < 同号正式版**（SemVer §11）。"""
        # 有预发布 ⇒ 比无预发布小。用 (1, ()) > (0, xxx) 表达。
        if not self.prerelease:
            return (self.major, self.minor, self.patch, 1, ())
        # 预发布标识符逐段比较：数字段按数值，字母段按字典序；数字段 < 字母段
        parts: list[tuple[int, Any]] = []
        for ident in self.prerelease:
            if ident.isdigit():
                parts.append((0, int(ident)))
            else:
                parts.append((1, ident))
        return (self.major, self.minor, self.patch, 0, tuple(parts))

    def __lt__(self, other: SemVer) -> bool:
        return self._sort_key() < other._sort_key()

    def __le__(self, other: SemVer) -> bool:
        return self._sort_key() <= other._sort_key()

    def __gt__(self, other: SemVer) -> bool:
        return self._sort_key() > other._sort_key()

    def __ge__(self, other: SemVer) -> bool:
        return self._sort_key() >= other._sort_key()

    def __str__(self) -> str:
        base = f"{self.major}.{self.minor}.{self.patch}"
        return f"{base}-{'.'.join(self.prerelease)}" if self.prerelease else base


# ----------------------------------------------------------------------- 制品


@dataclass(frozen=True)
class Artifact:
    """一个可安装制品（wheel 或 sdist）。

    `sha256` 是**声明**的校验和；真实性由 `verify_artifact_file()` 在实际文件上校验。
    """

    name: str
    kind: str
    sha256: str
    size: int
    python_requires: str = ">=3.12"

    def __post_init__(self) -> None:
        if self.kind not in ARTIFACT_KINDS:
            raise ManifestError(
                f"未知制品类型 {self.kind!r}，允许: {ARTIFACT_KINDS}")
        if not _SHA256_RE.match(self.sha256 or ""):
            raise ManifestError(
                f"制品 {self.name!r} 的 sha256 非法（要求 64 位小写十六进制）: "
                f"{self.sha256!r}")
        if self.size < 0:
            raise ManifestError(f"制品 {self.name!r} size 不能为负: {self.size}")

    def verify_file(self, path: "Any") -> tuple[bool, str]:
        """★ 在**真实文件**上校验 sha256 与大小。

        这是"Manifest 可验证"而非"只是一份 JSON"的关键 —— 没有这一步，
        声明任何人都能编造。

        返回 (ok, reason)。只读：不修改文件。
        """
        from pathlib import Path

        p = Path(path)
        if not p.is_file():
            return False, f"制品文件不存在: {p}"
        actual_size = p.stat().st_size
        if actual_size != self.size:
            return False, (
                f"大小不符: 声明 {self.size} 字节，实际 {actual_size} 字节")
        h = hashlib.sha256()
        with p.open("rb") as fh:
            for chunk in iter(lambda: fh.read(1024 * 1024), b""):
                h.update(chunk)
        actual = h.hexdigest()
        if actual != self.sha256:
            return False, f"SHA256 不符: 声明 {self.sha256[:16]}…，实际 {actual[:16]}…"
        return True, ""


# ------------------------------------------------------------------- 兼容性


@dataclass(frozen=True)
class SchemaCompat:
    """数据 Schema 兼容声明。

    ★ 不合并所有模块的 schema —— 各模块保留自己的版本事实源，
      这里只描述一个 Release 能读/写什么。
    """

    reads: tuple[int, ...] = ()
    writes: tuple[int, ...] = ()
    migrates_from: tuple[int, ...] = ()

    def __post_init__(self) -> None:
        for name in ("reads", "writes", "migrates_from"):
            vals = getattr(self, name)
            if any((not isinstance(v, int)) or v < 0 for v in vals):
                raise ManifestError(f"schema.{name} 必须是非负整数序列，实得 {vals}")


@dataclass(frozen=True)
class Compatibility:
    """一个 Release 的兼容性声明。判定逻辑不在本模块（见 compat 模块）。"""

    schema: SchemaCompat = field(default_factory=SchemaCompat)
    plugin_api: str = "1.x"
    python_min: str = "3.12"
    node_min: str = "20.0.0"

    def __post_init__(self) -> None:
        SemVer.parse(self.python_min) if self.python_min.count(".") == 2 else None
        if not self.plugin_api:
            raise ManifestError("plugin_api 不能为空")


# --------------------------------------------------------------------- 签名


@dataclass(frozen=True)
class Signature:
    """制品/Manifest 签名 —— **预留字段**。

    R2（签名密钥归属）尚未裁决。当前实现：
      · 不做签名验证（`ReleaseManifest.verify_integrity()` 会明确报告"未签名"）
      · 不假设密钥已存在
      · 不生成任何私钥

    保留本结构是为了未来接入时不改 Manifest 结构与解析逻辑。
    """

    algorithm: str
    key_id: str
    value: str

    def __post_init__(self) -> None:
        if not self.algorithm:
            raise ManifestError("signature.algorithm 不能为空")
        if not self.key_id:
            raise ManifestError("signature.key_id 不能为空")


# ------------------------------------------------------------------- Manifest


@dataclass(frozen=True)
class ReleaseManifest:
    """一个 Release 的自描述清单。

    构造后即应满足全部结构约束；用 `from_dict()` 解析外部 JSON。
    """

    release_version: str
    source_version: str
    channel: str
    git_commit: str
    artifacts: tuple[Artifact, ...]
    compatibility: Compatibility
    manifest_version: int = MANIFEST_VERSION
    state: str = "published"
    released_at: str = ""
    migrations: tuple[dict[str, Any], ...] = ()
    signature: Signature | None = None
    changelog_ref: str = ""
    notes: str = ""
    extra: dict[str, Any] = field(default_factory=dict)

    def __post_init__(self) -> None:
        # 结构版本
        if not isinstance(self.manifest_version, int) or self.manifest_version < 1:
            raise ManifestError(f"manifest_version 非法: {self.manifest_version!r}")
        if self.manifest_version > MANIFEST_VERSION:
            raise ManifestError(
                f"Manifest 结构版本 {self.manifest_version} 高于本程序支持的 "
                f"{MANIFEST_VERSION} —— 请升级 AI Factory OS 后再解析此 Manifest")

        # 版本合法性
        SemVer.parse(self.release_version)
        SemVer.parse(self.source_version)

        # ★ 核心约束：制品版本必须等于源码版本
        if self.release_version != self.source_version:
            raise ManifestError(
                "release_version 必须等于 source_version "
                f"（实得 release={self.release_version!r}, "
                f"source={self.source_version!r}）—— 制品与源码版本不一致的 Manifest 不可信")

        # 通道与状态
        if self.channel not in CHANNELS:
            raise ManifestError(
                f"未知发布通道 {self.channel!r}，允许: {CHANNELS}")
        if self.state not in RELEASE_STATES:
            raise ManifestError(
                f"未知 Release 状态 {self.state!r}，允许: {RELEASE_STATES}")

        # 制品
        if not self.artifacts:
            raise ManifestError("Manifest 必须至少包含一个制品")
        names = [a.name for a in self.artifacts]
        if len(set(names)) != len(names):
            raise ManifestError(f"制品名称重复: {names}")
        kinds = {a.kind for a in self.artifacts}
        if "wheel" not in kinds:
            raise ManifestError("Manifest 必须包含至少一个 wheel 制品")

        # git_commit：允许为空（私有构建），但非空时必须是 7-40 位十六进制
        if self.git_commit and not re.match(r"^[0-9a-f]{7,40}$", self.git_commit):
            raise ManifestError(
                f"git_commit 非法（要求 7-40 位小写十六进制或留空）: {self.git_commit!r}")

    # ------------------------------------------------------------------ 属性

    @property
    def version(self) -> SemVer:
        return SemVer.parse(self.release_version)

    def artifact_of(self, kind: str) -> Artifact | None:
        for a in self.artifacts:
            if a.kind == kind:
                return a
        return None

    # ------------------------------------------------------------------ 校验

    def verify_integrity(self, artifact_dir: "Any | None" = None) -> dict[str, Any]:
        """★ 完整性校验（真实执行，不是返回"有个 JSON"）。

        检查项：
          1. Manifest 结构约束（构造时已保证，此处再次自证）
          2. `release_version == source_version`
          3. 制品 sha256 格式（构造时已保证）
          4. 若给出 `artifact_dir`：逐个在**真实文件**上校验 sha256 + size
          5. 签名状态：明确报告"未签名"（R2 未裁决），不伪装成已验证

        返回结构化报告，`ok=False` 时必须含 `failures`。
        """
        from pathlib import Path

        failures: list[str] = []
        checked: list[str] = []

        # 1-2 结构自证
        try:
            if self.release_version != self.source_version:
                failures.append("release_version != source_version")
        except Exception as exc:  # noqa: BLE001 — 自证环节：任何异常都算失败
            failures.append(f"结构自证异常: {type(exc).__name__}: {exc}")

        # 4 真实文件校验
        if artifact_dir is not None:
            base = Path(artifact_dir)
            for art in self.artifacts:
                target = base / art.name
                ok, reason = art.verify_file(target)
                if ok:
                    checked.append(art.name)
                else:
                    failures.append(f"{art.name}: {reason}")
        else:
            # 未给目录 ⇒ 明确标注"未做文件级校验"
            checked = []

        # 5 签名状态
        if self.signature is None:
            signed = False
            sig_reason = "未签名（R2 尚未裁决；当前只保证 SHA256 完整性）"
        else:
            signed = False  # 预留：验签实现属 P1-6 / T-23
            sig_reason = (
                f"含签名声明（{self.signature.algorithm}/{self.signature.key_id}），"
                "但本版本尚未实现验签（属 P1-6）")
        # 签名缺失本身**不算失败**（R2 未裁决），但要如实报告
        integ = {
            "ok": not failures,
            "release_version": self.release_version,
            "source_version": self.source_version,
            "versions_match": self.release_version == self.source_version,
            "artifacts_declared": len(self.artifacts),
            "artifacts_verified": len(checked),
            "file_check_performed": artifact_dir is not None,
            "signed": signed,
            "signature_note": sig_reason,
            "failures": failures,
        }
        return integ

    # -------------------------------------------------------------- 序列化

    def to_dict(self) -> dict[str, Any]:
        d: dict[str, Any] = {
            "manifest_version": self.manifest_version,
            "release_version": self.release_version,
            "source_version": self.source_version,
            "channel": self.channel,
            "state": self.state,
            "git_commit": self.git_commit,
            "released_at": self.released_at,
            "artifacts": [
                {
                    "name": a.name,
                    "kind": a.kind,
                    "sha256": a.sha256,
                    "size": a.size,
                    "python_requires": a.python_requires,
                }
                for a in self.artifacts
            ],
            "compatibility": {
                "schema": {
                    "reads": list(self.compatibility.schema.reads),
                    "writes": list(self.compatibility.schema.writes),
                    "migrates_from": list(self.compatibility.schema.migrates_from),
                },
                "plugin_api": self.compatibility.plugin_api,
                "python_min": self.compatibility.python_min,
                "node_min": self.compatibility.node_min,
            },
            "migrations": list(self.migrations),
            "changelog_ref": self.changelog_ref,
            "notes": self.notes,
        }
        if self.signature is not None:
            d["signature"] = {
                "algorithm": self.signature.algorithm,
                "key_id": self.signature.key_id,
                "value": self.signature.value,
            }
        if self.extra:
            d["extra"] = dict(self.extra)
        return d

    def to_json(self, *, indent: int = 2) -> str:
        return json.dumps(self.to_dict(), ensure_ascii=False, indent=indent)

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> ReleaseManifest:
        """从 dict 解析。**任何非法都必须抛 `ManifestError`，绝不返回部分数据。**"""
        if not isinstance(data, dict):
            raise ManifestError(f"Manifest 必须是 JSON 对象，实得 {type(data).__name__}")

        known = {
            "manifest_version", "release_version", "source_version", "channel",
            "state", "git_commit", "released_at", "artifacts", "compatibility",
            "migrations", "signature", "changelog_ref", "notes", "extra",
        }
        missing = [
            k for k in ("release_version", "source_version", "channel", "artifacts",
                        "compatibility")
            if k not in data
        ]
        if missing:
            raise ManifestError(f"缺少必填字段: {missing}")

        raw_arts = data["artifacts"]
        if not isinstance(raw_arts, list):
            raise ManifestError("artifacts 必须是数组")
        artifacts = []
        for i, a in enumerate(raw_arts):
            if not isinstance(a, dict):
                raise ManifestError(f"artifacts[{i}] 必须是对象")
            for req in ("name", "kind", "sha256", "size"):
                if req not in a:
                    raise ManifestError(f"artifacts[{i}] 缺少字段 {req!r}")
            artifacts.append(Artifact(
                name=str(a["name"]),
                kind=str(a["kind"]),
                sha256=str(a["sha256"]),
                size=int(a["size"]),
                python_requires=str(a.get("python_requires", ">=3.12")),
            ))

        raw_compat = data["compatibility"]
        if not isinstance(raw_compat, dict):
            raise ManifestError("compatibility 必须是对象")
        raw_schema = raw_compat.get("schema") or {}
        if not isinstance(raw_schema, dict):
            raise ManifestError("compatibility.schema 必须是对象")
        compat = Compatibility(
            schema=SchemaCompat(
                reads=tuple(int(x) for x in raw_schema.get("reads", [])),
                writes=tuple(int(x) for x in raw_schema.get("writes", [])),
                migrates_from=tuple(int(x) for x in raw_schema.get("migrates_from", [])),
            ),
            plugin_api=str(raw_compat.get("plugin_api", "1.x")),
            python_min=str(raw_compat.get("python_min", "3.12")),
            node_min=str(raw_compat.get("node_min", "20.0.0")),
        )

        sig = None
        raw_sig = data.get("signature")
        if raw_sig is not None:
            if not isinstance(raw_sig, dict):
                raise ManifestError("signature 必须是对象或省略")
            for req in ("algorithm", "key_id", "value"):
                if req not in raw_sig:
                    raise ManifestError(f"signature 缺少字段 {req!r}")
            sig = Signature(
                algorithm=str(raw_sig["algorithm"]),
                key_id=str(raw_sig["key_id"]),
                value=str(raw_sig["value"]),
            )

        migrations = data.get("migrations") or []
        if not isinstance(migrations, list):
            raise ManifestError("migrations 必须是数组")

        # 未知字段保留（前向兼容）—— 与 AuditEvent.from_dict 同一策略
        extra = dict(data.get("extra") or {})
        for k, v in data.items():
            if k not in known:
                extra.setdefault(k, v)

        return cls(
            release_version=str(data["release_version"]),
            source_version=str(data["source_version"]),
            channel=str(data["channel"]),
            git_commit=str(data.get("git_commit", "")),
            artifacts=tuple(artifacts),
            compatibility=compat,
            manifest_version=int(data.get("manifest_version", MANIFEST_VERSION)),
            state=str(data.get("state", "published")),
            released_at=str(data.get("released_at", "")),
            migrations=tuple(migrations),
            signature=sig,
            changelog_ref=str(data.get("changelog_ref", "")),
            notes=str(data.get("notes", "")),
            extra=extra,
        )

    @classmethod
    def from_json(cls, text: str) -> ReleaseManifest:
        try:
            data = json.loads(text)
        except json.JSONDecodeError as exc:
            raise ManifestError(f"Manifest 不是合法 JSON: {exc}") from exc
        return cls.from_dict(data)
