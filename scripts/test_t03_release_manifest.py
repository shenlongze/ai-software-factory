"""T-03 专项：Release Manifest 契约与 ReleaseService。

## 验收目标（冻结计划 §6 T-03）

1. 合法 manifest 解析成功
2. `release_version != source_version` ⇒ 拒绝
3. 缺必填字段 ⇒ 明确错误，不返回部分数据
4. Artifact sha256 格式非法 ⇒ 拒绝
5. 未知字段保留（前向兼容）

附加（本文件补强）：
6. **Manifest 可验证** —— 不是"有个 JSON 就算数"：在真实文件上校验 sha256
7. 本地目录源 / GitHub 源的失败路径都必须明确报错
8. **零写盘**：解析与校验不产生任何文件

## 铁律

★ 不得伪造已发布的 Release。所有测试数据都在 tmp_path 内构造，
  不读取仓库中的任何真实制品。
"""

from __future__ import annotations

import hashlib
import json
import sys
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT / "src"))

from ai_factory_os.contracts.release import (  # noqa: E402
    MANIFEST_VERSION,
    Artifact,
    Compatibility,
    ManifestError,
    ReleaseManifest,
    SchemaCompat,
    SemVer,
    Signature,
)
from ai_factory_os.services.foundation import (  # noqa: E402
    GitHubReleaseSource,
    LocalDirSource,
    ReleaseService,
)


# --------------------------------------------------------------------- 工具


def _sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _make_wheel(tmp: Path, version: str = "1.5.0",
                payload: bytes = b"fake wheel bytes") -> tuple[Path, Artifact]:
    name = f"ai_software_factory-{version}-py3-none-any.whl"
    p = tmp / name
    p.write_bytes(payload)
    return p, Artifact(name=name, kind="wheel", sha256=_sha(payload),
                       size=len(payload))


def _manifest_dict(tmp: Path, *, version: str = "1.5.0",
                   source_version: str | None = None,
                   channel: str = "stable", state: str = "published",
                   extra_top: dict | None = None) -> dict:
    _, art = _make_wheel(tmp, version)
    d = {
        "manifest_version": MANIFEST_VERSION,
        "release_version": version,
        "source_version": source_version if source_version is not None else version,
        "channel": channel,
        "state": state,
        "git_commit": "955b2384",
        "released_at": "2026-11-25T10:00:00Z",
        "artifacts": [{
            "name": art.name, "kind": art.kind,
            "sha256": art.sha256, "size": art.size,
            "python_requires": ">=3.12",
        }],
        "compatibility": {
            "schema": {"reads": [1], "writes": [1], "migrates_from": []},
            "plugin_api": "1.x",
            "python_min": "3.12",
            "node_min": "20.0.0",
        },
    }
    if extra_top:
        d.update(extra_top)
    return d


# ------------------------------------------------------------- 1. 合法解析


def test_valid_manifest_parses(tmp_path: Path) -> None:
    """★ 验收 1：合法 manifest 解析成功。"""
    m = ReleaseManifest.from_dict(_manifest_dict(tmp_path))
    assert m.release_version == "1.5.0"
    assert m.source_version == "1.5.0"
    assert m.channel == "stable"
    assert m.state == "published"
    assert m.git_commit == "955b2384"
    assert len(m.artifacts) == 1
    assert m.artifacts[0].kind == "wheel"
    assert m.compatibility.schema.reads == (1,)


def test_manifest_json_roundtrip(tmp_path: Path) -> None:
    """序列化 → 反序列化后语义不变。"""
    d = _manifest_dict(tmp_path)
    m1 = ReleaseManifest.from_dict(d)
    m2 = ReleaseManifest.from_json(m1.to_json())
    assert m1.to_dict() == m2.to_dict()


# ------------------------------------------- 2. release != source 必须拒绝


def test_release_version_mismatch_rejected(tmp_path: Path) -> None:
    """★ 验收 2：`release_version != source_version` ⇒ 拒绝。

    这是防止「制品说的版本和源码不一样」的核心约束
    （F-5 曾出现 install.sh 1.1.15 vs pyproject 1.4.0）。
    """
    d = _manifest_dict(tmp_path, version="1.5.0", source_version="1.4.0")
    with pytest.raises(ManifestError, match="release_version 必须等于 source_version"):
        ReleaseManifest.from_dict(d)


# ------------------------------------------------- 3. 缺必填字段 ⇒ 明确错误


@pytest.mark.parametrize("missing", [
    "release_version", "source_version", "channel", "artifacts", "compatibility",
])
def test_missing_required_field_rejected(tmp_path: Path, missing: str) -> None:
    """★ 验收 3：缺必填字段 ⇒ 明确错误，**不返回部分数据**。"""
    d = _manifest_dict(tmp_path)
    del d[missing]
    with pytest.raises(ManifestError, match="缺少必填字段"):
        ReleaseManifest.from_dict(d)


def test_broken_json_rejected() -> None:
    """损坏 JSON ⇒ ManifestError，不是返回空对象。"""
    with pytest.raises(ManifestError, match="不是合法 JSON"):
        ReleaseManifest.from_json("{not json")


def test_non_object_json_rejected() -> None:
    """JSON 数组不是 Manifest。"""
    with pytest.raises(ManifestError, match="必须是 JSON 对象"):
        ReleaseManifest.from_json("[1,2,3]")


# ------------------------------------------------------- 4. sha256 格式非法


@pytest.mark.parametrize("bad_sha", [
    "",                                   # 空
    "abc",                                # 太短
    "A" * 64,                             # 大写
    "z" * 64,                             # 非十六进制
    "a" * 63,                             # 63 位
    "a" * 65,                             # 65 位
])
def test_invalid_sha256_rejected(tmp_path: Path, bad_sha: str) -> None:
    """★ 验收 4：Artifact sha256 格式非法 ⇒ 拒绝。"""
    d = _manifest_dict(tmp_path)
    d["artifacts"][0]["sha256"] = bad_sha
    with pytest.raises(ManifestError, match="sha256 非法"):
        ReleaseManifest.from_dict(d)


def test_unknown_artifact_kind_rejected(tmp_path: Path) -> None:
    d = _manifest_dict(tmp_path)
    d["artifacts"][0]["kind"] = "exe"
    with pytest.raises(ManifestError, match="未知制品类型"):
        ReleaseManifest.from_dict(d)


def test_manifest_requires_wheel(tmp_path: Path) -> None:
    """只有 sdist 的 manifest 不可安装 ⇒ 拒绝。"""
    d = _manifest_dict(tmp_path)
    d["artifacts"][0]["kind"] = "sdist"
    with pytest.raises(ManifestError, match="必须包含至少一个 wheel"):
        ReleaseManifest.from_dict(d)


# ---------------------------------------------------- 5. 未知字段前向兼容


def test_unknown_fields_preserved(tmp_path: Path) -> None:
    """★ 验收 5：未知字段保留在 `extra`，不因新增字段而解析失败。

    与 `AuditEvent.from_dict` 同一策略 —— 旧版本程序读新 Manifest 不崩。
    """
    d = _manifest_dict(tmp_path, extra_top={
        "future_field": {"nested": [1, 2, 3]},
        "another_new_thing": "hello",
    })
    m = ReleaseManifest.from_dict(d)
    assert m.extra["future_field"] == {"nested": [1, 2, 3]}
    assert m.extra["another_new_thing"] == "hello"
    # 保留后重新序列化仍在
    assert m.to_dict()["extra"]["future_field"] == {"nested": [1, 2, 3]}


def test_future_manifest_version_rejected(tmp_path: Path) -> None:
    """Manifest 结构版本高于程序支持 ⇒ 明确报错并提示升级。"""
    d = _manifest_dict(tmp_path)
    d["manifest_version"] = MANIFEST_VERSION + 1
    with pytest.raises(ManifestError, match="高于本程序支持"):
        ReleaseManifest.from_dict(d)


# -------------------------------------------- 6. ★ 可验证（真实文件校验）


def test_verify_artifact_on_real_file_passes(tmp_path: Path) -> None:
    """★ 在真实文件上校验 sha256 通过。"""
    wheel, art = _make_wheel(tmp_path)
    ok, reason = art.verify_file(wheel)
    assert ok, reason


def test_verify_artifact_detects_tampering(tmp_path: Path) -> None:
    """★ 篡改制品内容 ⇒ 校验失败（这是"可验证"而非"有 JSON"的关键）。"""
    d = _manifest_dict(tmp_path)
    m = ReleaseManifest.from_dict(d)
    wheel = tmp_path / m.artifacts[0].name
    assert wheel.is_file()

    # 篡改内容，但**保持字节长度不变** —— 这样只会被 sha256 检出，
    # 确保我们测的是完整性校验本身，而不是先被 size 检查拦下。
    original = wheel.read_bytes()
    tampered = bytes([original[0] ^ 0xFF]) + original[1:]
    assert len(tampered) == len(original)
    wheel.write_bytes(tampered)

    rep = m.verify_integrity(artifact_dir=tmp_path)
    assert rep["ok"] is False
    assert any("SHA256 不符" in f for f in rep["failures"]), rep["failures"]


def test_verify_artifact_detects_size_mismatch(tmp_path: Path) -> None:
    """大小不符单独被发现（即使 sha256 也会不符，报错要准确）。"""
    d = _manifest_dict(tmp_path)
    m = ReleaseManifest.from_dict(d)
    wheel = tmp_path / m.artifacts[0].name
    wheel.write_bytes(b"x" * (m.artifacts[0].size + 100))
    rep = m.verify_integrity(artifact_dir=tmp_path)
    assert rep["ok"] is False
    assert any("大小不符" in f for f in rep["failures"])


def test_verify_artifact_missing_file(tmp_path: Path) -> None:
    d = _manifest_dict(tmp_path)
    m = ReleaseManifest.from_dict(d)
    (tmp_path / m.artifacts[0].name).unlink()
    rep = m.verify_integrity(artifact_dir=tmp_path)
    assert rep["ok"] is False
    assert any("不存在" in f for f in rep["failures"])


def test_verify_without_dir_is_honest(tmp_path: Path) -> None:
    """★ 未给目录时**明确报告未做文件级校验**，不伪装成已验证。"""
    m = ReleaseManifest.from_dict(_manifest_dict(tmp_path))
    rep = m.verify_integrity()
    assert rep["ok"] is True                    # 结构没问题
    assert rep["file_check_performed"] is False  # 但没有校验文件
    assert rep["artifacts_verified"] == 0


def test_unsigned_manifest_reports_honestly(tmp_path: Path) -> None:
    """★ R2 未裁决：未签名必须**如实报告**，不算失败但也不说已验证。"""
    m = ReleaseManifest.from_dict(_manifest_dict(tmp_path))
    rep = m.verify_integrity()
    assert rep["signed"] is False
    assert "未签名" in rep["signature_note"]


def test_signature_field_parsed_but_not_verified(tmp_path: Path) -> None:
    """签名声明可解析（为 P1-6 预留），但当前**不做验签** —— 不谎称已验证。"""
    d = _manifest_dict(tmp_path)
    d["signature"] = {"algorithm": "ed25519", "key_id": "rel-2026",
                      "value": "base64:AAAA"}
    m = ReleaseManifest.from_dict(d)
    assert m.signature is not None
    assert m.signature.algorithm == "ed25519"
    rep = m.verify_integrity()
    assert rep["signed"] is False          # 尚未验签
    assert "尚未实现验签" in rep["signature_note"]


# --------------------------------------------------------- SemVer 语义


def test_semver_prerelease_sorts_below_release() -> None:
    """SemVer §11：预发布小于同号正式版。"""
    assert SemVer.parse("1.5.0-beta.1") < SemVer.parse("1.5.0")
    assert SemVer.parse("1.5.0-alpha") < SemVer.parse("1.5.0-beta")
    assert SemVer.parse("1.4.0") < SemVer.parse("1.5.0")


def test_semver_numeric_prerelease_ordering() -> None:
    """数字标识符按数值而非字典序。"""
    assert SemVer.parse("1.5.0-beta.2") < SemVer.parse("1.5.0-beta.10")


def test_semver_build_metadata_ignored() -> None:
    """`+build` 不参与比较。"""
    a = SemVer.parse("1.5.0+build.1")
    b = SemVer.parse("1.5.0+build.99")
    assert not (a < b) and not (b < a)


@pytest.mark.parametrize("bad", ["1.5", "1", "v1.5.0", "1.5.0.1", "abc"])
def test_semver_rejects_invalid(bad: str) -> None:
    with pytest.raises(ManifestError, match="非法语义版本"):
        SemVer.parse(bad)


def test_semver_rejects_empty() -> None:
    """空字符串有专门的错误信息（更准确），不是"非法语义版本"。"""
    with pytest.raises(ManifestError, match="版本号为空"):
        SemVer.parse("")


# ------------------------------------------------- 通道与状态合法性


def test_unknown_channel_rejected(tmp_path: Path) -> None:
    d = _manifest_dict(tmp_path, channel="canary")
    with pytest.raises(ManifestError, match="未知发布通道"):
        ReleaseManifest.from_dict(d)


def test_unknown_state_rejected(tmp_path: Path) -> None:
    d = _manifest_dict(tmp_path, state="deleted")
    with pytest.raises(ManifestError, match="未知 Release 状态"):
        ReleaseManifest.from_dict(d)


def test_yanked_is_not_installable(tmp_path: Path) -> None:
    """yanked ⇒ 拒绝升级到该版本。"""
    m = ReleaseManifest.from_dict(_manifest_dict(tmp_path, state="yanked"))
    svc = ReleaseService(LocalDirSource(tmp_path))
    ok, reason = svc.is_installable(m)
    assert ok is False
    assert "撤回" in reason


def test_deprecated_is_installable_with_warning(tmp_path: Path) -> None:
    m = ReleaseManifest.from_dict(_manifest_dict(tmp_path, state="deprecated"))
    svc = ReleaseService(LocalDirSource(tmp_path))
    ok, reason = svc.is_installable(m)
    assert ok is True
    assert "废弃" in reason


# -------------------------------------------------- 本地目录源


def _build_local_source(tmp: Path, versions: list[str],
                        channel: str = "stable") -> LocalDirSource:
    src = tmp / "releases"
    src.mkdir()
    for v in versions:
        vdir = src / v
        vdir.mkdir()
        d = _manifest_dict(vdir, version=v, channel=channel)
        (vdir / "release-manifest.json").write_text(
            json.dumps(d, ensure_ascii=False), encoding="utf-8")
    return LocalDirSource(src)


def test_local_source_fetches_latest(tmp_path: Path) -> None:
    """本地源按语义版本挑最新（不是按目录名字典序）。"""
    src = _build_local_source(tmp_path, ["1.4.0", "1.5.0", "1.4.10"])
    res = src.fetch_manifest()
    assert res.ok, res.error
    assert res.manifest is not None
    assert res.manifest.release_version == "1.5.0"


def test_local_source_fetches_specific_version(tmp_path: Path) -> None:
    src = _build_local_source(tmp_path, ["1.4.0", "1.5.0"])
    res = src.fetch_manifest(version="1.4.0")
    assert res.ok, res.error
    assert res.manifest is not None
    assert res.manifest.release_version == "1.4.0"


def test_local_source_missing_dir_fails_clearly(tmp_path: Path) -> None:
    """目录不存在 ⇒ 明确错误，不返回空 manifest。"""
    res = LocalDirSource(tmp_path / "nope").fetch_manifest()
    assert res.ok is False
    assert "目录不存在" in res.error


def test_local_source_missing_version_fails_clearly(tmp_path: Path) -> None:
    src = _build_local_source(tmp_path, ["1.4.0"])
    res = src.fetch_manifest(version="9.9.9")
    assert res.ok is False
    assert "manifest 不存在" in res.error


def test_local_source_channel_mismatch_rejected(tmp_path: Path) -> None:
    """manifest 声明通道与请求不符 ⇒ 不可信，拒绝。"""
    src = _build_local_source(tmp_path, ["1.5.0"], channel="beta")
    res = src.fetch_manifest(channel="stable")
    assert res.ok is False
    assert "通道" in res.error


def test_local_source_corrupt_manifest_fails_clearly(tmp_path: Path) -> None:
    src = _build_local_source(tmp_path, ["1.5.0"])
    (src.path / "1.5.0" / "release-manifest.json").write_text("{broken", encoding="utf-8")
    res = src.fetch_manifest(version="1.5.0")
    assert res.ok is False
    assert "解析失败" in res.error


def test_local_source_uses_channel_index(tmp_path: Path) -> None:
    """channel-index.json 优先于目录名推断。"""
    src = _build_local_source(tmp_path, ["1.4.0", "1.5.0"])
    (src.path / "channel-index.json").write_text(
        json.dumps({"stable": {"latest": "1.4.0"}}), encoding="utf-8")
    res = src.fetch_manifest()
    assert res.ok, res.error
    assert res.manifest is not None
    assert res.manifest.release_version == "1.4.0"


# -------------------------------------------------- GitHub 源（失败路径）


def test_github_source_network_failure_is_clear() -> None:
    """★ 网络不可达 ⇒ 明确错误（不抛异常、不返回空 manifest）。"""
    src = GitHubReleaseSource("example/does-not-exist",
                              api_base="http://127.0.0.1:1",
                              timeout=2.0)
    res = src.fetch_manifest()
    assert res.ok is False
    assert res.error


def test_github_source_unknown_channel_rejected() -> None:
    src = GitHubReleaseSource("a/b")
    res = src.fetch_manifest(channel="canary")
    assert res.ok is False
    assert "未知通道" in res.error


def test_release_service_requires_explicit_source() -> None:
    """★ R1：不得硬编码默认源 —— 必须显式指定。"""
    with pytest.raises(ValueError, match="必须显式指定发布源"):
        ReleaseService(None)


# -------------------------------------------------- 零写盘


def test_parse_and_verify_write_nothing(tmp_path: Path) -> None:
    """★ 解析 + 校验全过程**零写盘**（只读自证）。"""
    d = _manifest_dict(tmp_path)
    before = {p.name: p.stat().st_mtime_ns for p in tmp_path.iterdir()}

    m = ReleaseManifest.from_dict(d)
    m.to_json()
    m.verify_integrity(artifact_dir=tmp_path)
    ReleaseService(LocalDirSource(tmp_path)).verify(m, artifact_dir=tmp_path)

    after = {p.name: p.stat().st_mtime_ns for p in tmp_path.iterdir()}
    assert before == after, f"校验过程产生了文件改动: {set(after) - set(before)}"


def test_local_source_fetch_writes_nothing(tmp_path: Path) -> None:
    """★ 本地源获取 manifest 不改动发布目录。"""
    src = _build_local_source(tmp_path, ["1.4.0", "1.5.0"])
    before = sorted(p.name for p in src.path.rglob("*"))
    res = src.fetch_manifest()
    assert res.ok, res.error
    after = sorted(p.name for p in src.path.rglob("*"))
    assert before == after


# --------------------------------------------- ReleaseService 端到端


def test_release_service_end_to_end(tmp_path: Path) -> None:
    """★ 端到端：本地源 → 获取 → 校验真实制品 → 判定可安装。"""
    src = _build_local_source(tmp_path, ["1.5.0"])
    svc = ReleaseService(src)

    fetched = svc.fetch()
    assert fetched.ok, fetched.error
    assert fetched.manifest is not None

    verified = svc.verify_artifacts_in(fetched.manifest, src.path / "1.5.0")
    assert verified.ok, verified.failures
    assert verified.artifacts_verified == 1
    assert verified.signed is False          # R2 未裁决，如实报告

    ok, _ = svc.is_installable(fetched.manifest)
    assert ok is True


def test_release_service_detects_tampered_artifact(tmp_path: Path) -> None:
    """★ 端到端：篡改制品后校验失败。"""
    src = _build_local_source(tmp_path, ["1.5.0"])
    svc = ReleaseService(src)
    fetched = svc.fetch(version="1.5.0")
    assert fetched.manifest is not None

    wheel = src.path / "1.5.0" / fetched.manifest.artifacts[0].name
    wheel.write_bytes(b"tampered")

    verified = svc.verify_artifacts_in(fetched.manifest, src.path / "1.5.0")
    assert verified.ok is False
    assert verified.failures
