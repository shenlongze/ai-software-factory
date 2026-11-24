"""Safe manifest loading and validation for the Plugin write HTTP API.

The HTTP surface accepts only a manifest path below the app-instance root's
Plugin manifest directory.  It never accepts inline command/environment
configuration: this round registers metadata-only plugins.
"""

from __future__ import annotations

import errno
import json
import os
import re
import stat
from pathlib import Path, PurePosixPath
from typing import Any

from ai_factory_os.infrastructure.plugins import kernel as K

MAX_MANIFEST_BYTES = 1024 * 1024
MAX_PATH_CHARS = 1024
MAX_ID_CHARS = 128
MAX_LIST_ITEMS = 200
MAX_ITEM_CHARS = 256
MAX_TEXT_CHARS = 4096

_PLUGIN_ID = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:-]{0,127}$")
_ALLOWED_FIELDS = frozenset({
    "plugin_id",
    "name",
    "version",
    "type",
    "vendor",
    "description",
    "capabilities",
    "dependencies",
    "permissions",
    "configuration_schema",
    "configuration",
})
_COMPARE_FIELDS = (
    "plugin_id",
    "name",
    "version",
    "type",
    "vendor",
    "description",
    "capabilities",
    "dependencies",
    "permissions",
    "configuration_schema",
    "configuration",
)


class ManifestError(ValueError):
    """A safe, client-visible manifest validation failure."""

    def __init__(self, code: str, status_code: int = 422,
                 plugin_id: str | None = None):
        super().__init__(code)
        self.code = code
        self.status_code = status_code
        self.plugin_id = plugin_id


def _relative_path(raw: object) -> PurePosixPath:
    text = str(raw or "").strip()
    if not text:
        raise ManifestError("manifest_path_required")
    if len(text) > MAX_PATH_CHARS or "\x00" in text or "\\" in text or "://" in text:
        raise ManifestError("manifest_path_invalid")
    requested = PurePosixPath(text)
    if requested.is_absolute():
        raise ManifestError("manifest_path_invalid")
    if any(part in {"", ".", ".."} for part in requested.parts):
        raise ManifestError("manifest_path_invalid")
    return requested


def _assert_no_symlink(base: Path, requested: PurePosixPath) -> None:
    if base.is_symlink():
        raise ManifestError("manifest_symlink_rejected")
    current = base
    for part in requested.parts:
        current = current / part
        try:
            st = current.lstat()
        except FileNotFoundError:
            return
        if stat.S_ISLNK(st.st_mode):
            raise ManifestError("manifest_symlink_rejected")


def _manifest_file(root: Path, raw_path: object) -> Path:
    requested = _relative_path(raw_path)
    root_resolved = root.resolve(strict=False)
    base = K.manifest_dir(root_resolved)
    _assert_no_symlink(base, requested)
    base_resolved = base.resolve(strict=False)
    if not base_resolved.is_relative_to(root_resolved):
        raise ManifestError("manifest_directory_outside_root")
    candidate = (base_resolved / requested).resolve(strict=False)
    if not candidate.is_relative_to(base_resolved) or not candidate.is_relative_to(root_resolved):
        raise ManifestError("manifest_path_outside_root")
    return candidate


def _read_json_object(path: Path) -> dict[str, Any]:
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
    try:
        fd = os.open(path, flags)
    except FileNotFoundError as exc:
        raise ManifestError("manifest_not_found", 404) from exc
    except OSError as exc:
        if exc.errno == errno.ELOOP:
            raise ManifestError("manifest_symlink_rejected") from exc
        raise ManifestError("manifest_not_readable") from exc

    try:
        with os.fdopen(fd, "rb") as handle:
            st = os.fstat(handle.fileno())
            if not stat.S_ISREG(st.st_mode):
                raise ManifestError("manifest_not_regular_file")
            if st.st_size > MAX_MANIFEST_BYTES:
                raise ManifestError("manifest_too_large")
            raw = handle.read(MAX_MANIFEST_BYTES + 1)
    except ManifestError:
        raise
    except OSError as exc:
        raise ManifestError("manifest_not_readable") from exc

    if len(raw) > MAX_MANIFEST_BYTES:
        raise ManifestError("manifest_too_large")
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise ManifestError("manifest_invalid_encoding") from exc
    try:
        payload = json.loads(text)
    except ValueError as exc:
        raise ManifestError("manifest_invalid_json") from exc
    if not isinstance(payload, dict):
        raise ManifestError("manifest_invalid_shape")
    return payload


def _text(value: object, *, default: str = "", max_chars: int = MAX_TEXT_CHARS) -> str:
    if value is None:
        return default
    if not isinstance(value, str):
        raise ManifestError("manifest_field_invalid")
    text = value.strip()
    if not text and default:
        return default
    if len(text) > max_chars or "\x00" in text:
        raise ManifestError("manifest_field_invalid")
    return text


def _string_list(value: object) -> list[str]:
    if value is None:
        return []
    if not isinstance(value, list) or len(value) > MAX_LIST_ITEMS:
        raise ManifestError("manifest_field_invalid")
    result: list[str] = []
    for item in value:
        if not isinstance(item, str):
            raise ManifestError("manifest_field_invalid")
        text = item.strip()
        if not text or len(text) > MAX_ITEM_CHARS or "\x00" in text:
            raise ManifestError("manifest_field_invalid")
        result.append(text)
    return result


def _configuration_schema(value: object) -> dict[str, Any]:
    if value is None:
        return {}
    if not isinstance(value, dict):
        raise ManifestError("manifest_field_invalid")
    return value


def normalize_manifest(payload: dict[str, Any]) -> dict[str, Any]:
    unknown = set(payload) - _ALLOWED_FIELDS
    if unknown:
        raise ManifestError("manifest_field_not_allowed")

    plugin_id = _text(payload.get("plugin_id"), max_chars=MAX_ID_CHARS)
    if not plugin_id or not _PLUGIN_ID.fullmatch(plugin_id):
        raise ManifestError("manifest_plugin_id_invalid")

    try:
        plugin_type = _text(payload.get("type"), max_chars=64)
        if plugin_type not in K.PLUGIN_TYPES:
            raise ManifestError("manifest_type_invalid")

        permissions = _string_list(payload.get("permissions"))
        if "self_elevate" in permissions:
            raise ManifestError("manifest_self_elevate_rejected")

        configuration = payload.get("configuration")
        if configuration is None:
            configuration = {}
        if not isinstance(configuration, dict):
            raise ManifestError("manifest_field_invalid")
        if configuration:
            raise ManifestError("manifest_configuration_not_allowed")

        return {
            "plugin_id": plugin_id,
            "name": _text(payload.get("name"), default=plugin_id, max_chars=256),
            "version": _text(payload.get("version"), default="0.0.0", max_chars=64),
            "type": plugin_type,
            "vendor": _text(payload.get("vendor"), max_chars=256),
            "description": _text(payload.get("description"), max_chars=MAX_TEXT_CHARS),
            "capabilities": _string_list(payload.get("capabilities")),
            "dependencies": _string_list(payload.get("dependencies")),
            "permissions": permissions,
            "configuration_schema": _configuration_schema(payload.get("configuration_schema")),
            "configuration": {},
        }
    except ManifestError as exc:
        if exc.plugin_id is None:
            exc.plugin_id = plugin_id
        raise


def load_manifest(root: Path, manifest_path: object) -> dict[str, Any]:
    """Load and validate one manifest below ``<root>/ops/plugins/manifests``."""

    path = _manifest_file(root, manifest_path)
    return normalize_manifest(_read_json_object(path))


def record_matches_manifest(record: dict[str, Any], manifest: dict[str, Any]) -> bool:
    """Whether an existing Kernel record is equivalent for idempotent registration."""

    for field in _COMPARE_FIELDS:
        default: object = {} if field in {"configuration", "configuration_schema"} else []
        if field in {"plugin_id", "name", "version", "type", "vendor", "description"}:
            default = ""
        if record.get(field, default) != manifest.get(field, default):
            return False
    return True
