"""``ctx.config`` — layered configuration with whole-replace patches.

Contract: ``docs/ctx-contracts.md`` §2 and ``docs/architecture.md`` §7.

Layers, lowest priority first::

    defaults  data/launcher.default.yml (+ per-plugin Config field defaults)
    profile   <data_dir>/launcher.yml          (hand written / first run)
    user      <data_dir>/launcher.local.yml    (UI + HTTP API writes)
    cli       --set a.b=c / --port / --portable

Patch rules (verbatim from ``architecture.md`` §7):

1. ``plugins.<id>`` is **replaced as a whole** by a later layer — no deep merge,
   fields that must survive have to be restated;
2. keys absent from a later layer keep the earlier value, scalars are overridden;
3. ``disabled`` accumulates as a **union** (disabling is the safe direction);
4. ``insert`` **appends**, a later entry with the same ``id`` replaces the former;
5. ``server.port`` / ``data.workspace`` / ``logging.level`` are scalar overrides;
6. a parse/validation failure raises :class:`ConfigInvalidError` with the source
   file and a JSON Pointer.

Writes are atomic (temp file + ``os.replace``), validated by pydantic
(``extra="forbid"``) and never migrate ``schema_version`` implicitly.
"""

from __future__ import annotations

import contextlib
import copy
import hashlib
import json
import logging
import os
import tempfile
import threading
from collections.abc import Mapping, Sequence
from enum import Enum
from pathlib import Path
from typing import Any, Literal, Protocol, runtime_checkable

import yaml
from pydantic import BaseModel, ConfigDict, Field, ValidationError, model_validator

from ..kernel.errors import (
    ConfigInvalidError,
    ConfigVersionError,
    TrellisError,
    UnknownEntityError,
)
from ..kernel.plugin import (
    build_plugin_config,
    changed_restart_fields,
    field_is_secret,
    json_pointer,
    validate_plugin_id,
)

__all__ = [
    "CONFIG_SCHEMA_VERSION",
    "MASK",
    "PROFILE_FILENAME",
    "USER_FILENAME",
    "ConfigChange",
    "ConfigConflictError",
    "ConfigDump",
    "ConfigLayer",
    "ConfigService",
    "ConfigSource",
    "DataConfig",
    "DefaultConfigService",
    "EffectiveConfig",
    "InsertEntry",
    "LoggingConfig",
    "ServerConfig",
    "bundled_defaults_path",
    "cli_layer_from_argv",
    "mask_mapping",
    "mask_model_payload",
]

logger = logging.getLogger("trellis.services.config")

CONFIG_SCHEMA_VERSION = 1
PROFILE_FILENAME = "launcher.yml"
USER_FILENAME = "launcher.local.yml"
DEFAULTS_FILENAME = "launcher.default.yml"

#: Anything sensitive is replaced by this literal in dumps/HTTP payloads.
MASK = "***"

#: Keys allowed at the document root; anything else is a user error.
TOP_LEVEL_KEYS: frozenset[str] = frozenset(
    {"schema_version", "server", "data", "logging", "disabled", "insert", "plugins"}
)
SECTION_KEYS: frozenset[str] = frozenset({"server", "data", "logging"})

#: ``plugins.<id>`` keys interpreted by the kernel, not by the plugin's ``Config``
#: (``architecture.md`` §10: ``required`` promotes an optional plugin).
PLUGIN_META_KEYS: frozenset[str] = frozenset({"required"})

_SECRET_HINTS = ("token", "secret", "password", "passwd", "apikey", "api_key", "credential")


class ConfigLayer(str, Enum):
    """The four configuration layers, lowest priority first."""

    DEFAULTS = "defaults"
    PROFILE = "profile"
    USER = "user"
    CLI = "cli"

    def __str__(self) -> str:  # pragma: no cover - display helper
        return self.value

    @property
    def priority(self) -> int:
        return _LAYER_ORDER.index(self)


_LAYER_ORDER: tuple[ConfigLayer, ...] = (
    ConfigLayer.DEFAULTS,
    ConfigLayer.PROFILE,
    ConfigLayer.USER,
    ConfigLayer.CLI,
)


# ── errors (kept in this module: the kernel is frozen) ───────────────────────


class ConfigConflictError(TrellisError):
    """Optimistic-concurrency conflict on a configuration write.

    The caller passed an ``expected_revision`` that no longer matches the
    effective content revision, so another writer changed the value first. The
    write is rejected *before* touching the filesystem. ``details`` carries the
    three contract keys (``plugin_id`` / ``expected_revision`` /
    ``current_revision``) documented in ``docs/http-api.md`` §4.
    """

    code = "config_conflict"

    def __init__(
        self,
        plugin_id: str,
        *,
        expected_revision: str,
        current_revision: str,
        scope: str = "plugin",
    ) -> None:
        target = (
            f"plugins.{plugin_id}"
            if scope == "plugin"
            else f"the disabled list (toggle of {plugin_id!r})"
        )
        super().__init__(
            f"configuration conflict: {target} was modified concurrently "
            f"(expected revision {expected_revision}, current {current_revision})",
            details={
                "plugin_id": plugin_id,
                "expected_revision": expected_revision,
                "current_revision": current_revision,
            },
        )


# ── models ───────────────────────────────────────────────────────────────────


class ConfigSource(BaseModel):
    """Where one layer came from (``path`` is ``None`` for the CLI layer)."""

    layer: ConfigLayer
    path: str | None = None
    exists: bool = False


class ConfigDump(BaseModel):
    """Stable, diffable projection of the composed configuration."""

    schema_version: int = CONFIG_SCHEMA_VERSION
    sources: list[ConfigSource] = Field(default_factory=list)
    values: dict[str, Any] = Field(default_factory=dict)
    plugin_origin: dict[str, ConfigLayer] = Field(default_factory=dict)


class ConfigChange(BaseModel):
    """Result of a layered-configuration write."""

    plugin_id: str | None = None
    layer: ConfigLayer = ConfigLayer.USER
    applied: bool = True
    restart_required: bool = False
    saved_path: str | None = None
    warnings: list[str] = Field(default_factory=list)


class ServerConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")

    host: str = "127.0.0.1"
    port: int = Field(47600, json_schema_extra={"restart_required": True})
    port_scan_limit: int = Field(100, json_schema_extra={"restart_required": True})
    token: str | None = Field(
        None, repr=False, json_schema_extra={"restart_required": True, "secret": True}
    )


class DataConfig(BaseModel):
    """Where the launcher keeps its state (``~/.yora/trellis`` by default).

    ``workspace`` is the canonical key. The removed ``home`` / ``dir`` keys fail with
    a migration hint instead of being silently accepted or ignored.
    """

    model_config = ConfigDict(extra="forbid")

    workspace: str | None = Field(None, json_schema_extra={"restart_required": True})
    portable: bool | None = Field(None, json_schema_extra={"restart_required": True})

    @model_validator(mode="before")
    @classmethod
    def _reject_removed_home_keys(cls, data: Any) -> Any:
        if isinstance(data, Mapping):
            removed = [key for key in ("home", "dir") if key in data]
            if removed:
                keys = " / ".join(f"data.{key}" for key in removed)
                raise ValueError(f"{keys} 已移除，请改用 data.workspace")
        return data


class LoggingConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")

    level: Literal["debug", "info", "warning", "error"] = Field(
        "info", json_schema_extra={"restart_required": True}
    )
    file: bool = True


class InsertEntry(BaseModel):
    """One ``insert:`` document entry (highest discovery precedence)."""

    model_config = ConfigDict(extra="forbid")

    id: str
    module: str
    config: dict[str, Any] = Field(default_factory=dict)


class EffectiveConfig(BaseModel):
    """Strongly typed, fully composed configuration."""

    model_config = ConfigDict(extra="forbid")

    schema_version: int = CONFIG_SCHEMA_VERSION
    # ``ServerConfig`` etc. have defaults on every field; pydantic accepts the
    # class itself as the factory even though mypy reads it as a required-arg call.
    server: ServerConfig = Field(default_factory=ServerConfig)  # type: ignore[arg-type]
    data: DataConfig = Field(default_factory=DataConfig)  # type: ignore[arg-type]
    logging: LoggingConfig = Field(default_factory=LoggingConfig)  # type: ignore[arg-type]
    disabled: list[str] = Field(default_factory=list)
    insert: list[InsertEntry] = Field(default_factory=list)


@runtime_checkable
class ConfigService(Protocol):
    """``ctx.config`` contract (``ctx-contracts.md`` §2)."""

    schema_version: int
    data_dir: Path
    cache_dir: Path

    def effective(self) -> EffectiveConfig: ...

    def plugin(self, plugin_id: str) -> dict[str, Any]: ...

    def revision(self, plugin_id: str) -> str: ...

    def disabled_revision(self) -> str: ...

    def layer_of(self, plugin_id: str) -> ConfigLayer: ...

    def set_plugin(
        self, plugin_id: str, config: Mapping[str, Any], *, save: bool = True
    ) -> ConfigChange: ...

    def reset_plugin(
        self, plugin_id: str, *, expected_revision: str | None = None
    ) -> ConfigChange: ...

    def set_plugin_enabled(self, plugin_id: str, enabled: bool) -> ConfigChange: ...

    def dump(self) -> ConfigDump: ...

    def schema(self, plugin_id: str | None = None) -> dict[str, Any]: ...

    def reload(self) -> ConfigChange: ...

    def path_of(self, layer: ConfigLayer) -> Path: ...


# ── helpers ──────────────────────────────────────────────────────────────────


def bundled_defaults_path() -> Path:
    """Locate ``data/launcher.default.yml`` (works from a PyInstaller bundle)."""
    try:
        from importlib.resources import files

        resource = files("trellis").joinpath("data").joinpath(DEFAULTS_FILENAME)
        path = Path(str(resource))
        if path.is_file():
            return path
    except Exception:
        logger.debug("importlib.resources lookup failed", exc_info=True)
    return Path(__file__).resolve().parents[1] / "data" / DEFAULTS_FILENAME


def mask_mapping(data: Mapping[str, Any]) -> dict[str, Any]:
    """Deep-copy ``data`` masking values whose key looks sensitive."""
    masked: dict[str, Any] = {}
    for key, value in data.items():
        lower = str(key).lower()
        if any(hint in lower for hint in _SECRET_HINTS) and isinstance(value, (str, int, float)):
            masked[key] = MASK
        elif isinstance(value, Mapping):
            masked[key] = mask_mapping(value)
        elif isinstance(value, list):
            masked[key] = [
                mask_mapping(item) if isinstance(item, Mapping) else item for item in value
            ]
        else:
            masked[key] = value
    return masked


def mask_model_payload(model: type[BaseModel], payload: Mapping[str, Any]) -> dict[str, Any]:
    """Mask the fields a plugin declared as secret on its ``Config`` model."""
    masked = dict(payload)
    for name, field in model.model_fields.items():
        if name in masked and field_is_secret(field):
            masked[name] = MASK
    return masked


def _parse_scalar(text: str) -> Any:
    """Interpret a ``--set key=value`` right-hand side as YAML."""
    try:
        return yaml.safe_load(text)
    except yaml.YAMLError:  # pragma: no cover - safe_load rarely raises
        return text


def cli_layer_from_argv(argv: Sequence[str]) -> dict[str, Any]:
    """Translate launcher argv switches into the CLI configuration layer.

    Recognised: ``--set a.b=c`` (repeatable), ``--port N``, ``--host H``,
    ``--workspace PATH`` (``data.workspace``), ``--portable`` / ``--no-portable``,
    ``--verbose`` / ``--log-level L``.

    Removed switches (``--home`` / ``--data-dir``) raise :class:`ValueError` so they
    cannot be silently ignored. Other unknown switches are ignored — argv parsing
    proper lives in :mod:`trellis.app`.
    """
    layer: dict[str, Any] = {}
    server: dict[str, Any] = {}
    data: dict[str, Any] = {}
    logging_section: dict[str, Any] = {}

    index = 0
    while index < len(argv):
        token = argv[index]
        if token == "--set" and index + 1 < len(argv):
            raw = argv[index + 1]
            index += 2
            key, _, value = raw.partition("=")
            key = key.strip()
            if not key:
                continue
            _apply_cli_set(layer, key, _parse_scalar(value))
            continue
        if token in ("--home", "--data-dir"):
            raise ValueError(f"{token} 已移除，请改用 --workspace PATH")
        if token in ("--port", "--host", "--log-level", "--workspace") and index + 1 < len(argv):
            value = argv[index + 1]
            index += 2
            if token == "--port":
                server["port"] = int(value)
            elif token == "--host":
                server["host"] = value
            elif token == "--workspace":
                data["workspace"] = value
            else:
                logging_section["level"] = value
            continue
        if token == "--portable":
            data["portable"] = True
        elif token == "--no-portable":
            data["portable"] = False
        elif token == "--verbose":
            logging_section["level"] = "debug"
        index += 1

    for key, section in (("server", server), ("data", data), ("logging", logging_section)):
        if section:
            layer.setdefault(key, {}).update(section)
    return layer


def _apply_cli_set(layer: dict[str, Any], key: str, value: Any) -> None:
    """Apply one ``--set dotted.path=value`` override.

    ``plugins.<plugin-id>.<field>`` is special-cased because plugin ids contain
    dots: the last segment is the field, everything between ``plugins.`` and that
    segment is the plugin id.
    """
    if key.startswith("plugins.") and key.count(".") >= 2:
        remainder = key[len("plugins.") :]
        plugin_id, _, field = remainder.rpartition(".")
        if plugin_id and field:
            section = layer.setdefault("plugins", {})
            plugin_section = section.get(plugin_id)
            if not isinstance(plugin_section, dict):
                plugin_section = {}
                section[plugin_id] = plugin_section
            plugin_section[field] = value
            return
    _assign_path(layer, key.split("."), value)


def _assign_path(target: dict[str, Any], path: list[str], value: Any) -> None:
    cursor = target
    for part in path[:-1]:
        nested = cursor.get(part)
        if not isinstance(nested, dict):
            nested = {}
            cursor[part] = nested
        cursor = nested
    cursor[path[-1]] = value


def _error_pointer(exc: ValidationError) -> str:
    errors = exc.errors()
    if not errors:
        return ""
    return json_pointer(errors[0].get("loc", ()))


def _content_revision(value: Any) -> str:
    """Stable content hash used as the optimistic-concurrency revision.

    Canonical JSON (sorted keys, compact separators) so equal content always
    yields the same revision across processes, restarts and Python versions.
    """
    canonical = json.dumps(value, sort_keys=True, ensure_ascii=False, separators=(",", ":"))
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()[:16]


# ── implementation ───────────────────────────────────────────────────────────


class DefaultConfigService:
    """The kernel's layered configuration service."""

    def __init__(
        self,
        data_dir: Path | str,
        cache_dir: Path | str | None = None,
        *,
        defaults_path: Path | str | None = None,
        cli: Mapping[str, Any] | None = None,
        profile_path: Path | str | None = None,
        user_path: Path | str | None = None,
        launcher_version: str | None = None,
    ) -> None:
        self.schema_version = CONFIG_SCHEMA_VERSION
        self._write_lock = threading.RLock()
        self._data_dir = Path(data_dir)
        self._cache_dir = Path(cache_dir) if cache_dir is not None else self._data_dir / "cache"
        self._defaults_path = (
            Path(defaults_path) if defaults_path is not None else bundled_defaults_path()
        )
        self._profile_path = (
            Path(profile_path)
            if profile_path is not None
            else self._data_dir / PROFILE_FILENAME
        )
        self._user_path = (
            Path(user_path) if user_path is not None else self._data_dir / USER_FILENAME
        )
        self._cli_layer: dict[str, Any] = dict(cli or {})
        self._launcher_version = launcher_version
        self._models: dict[str, type[BaseModel]] = {}
        self._layers: dict[ConfigLayer, dict[str, Any]] = {}
        self._sources: list[ConfigSource] = []
        self._merged: dict[str, Any] = {}
        self._plugin_origin: dict[str, ConfigLayer] = {}
        self._effective = EffectiveConfig()
        self.reload()

    # ── protocol attributes ──────────────────────────────────────────────

    @property
    def data_dir(self) -> Path:
        return self._data_dir

    @property
    def cache_dir(self) -> Path:
        return self._cache_dir

    @property
    def launcher_version(self) -> str | None:
        return self._launcher_version

    @property
    def layers(self) -> dict[ConfigLayer, dict[str, Any]]:
        """Snapshot of the raw document of every layer (read-only copy)."""
        return {layer: copy.deepcopy(doc) for layer, doc in self._layers.items()}

    # ── model registry (wired by the loader) ─────────────────────────────

    def register_config_model(self, plugin_id: str, model: type[BaseModel]) -> None:
        """Remember a plugin's ``Config`` model so its config can be validated."""
        self._models[plugin_id] = model

    def unregister_config_model(self, plugin_id: str) -> None:
        self._models.pop(plugin_id, None)

    def config_model(self, plugin_id: str) -> type[BaseModel] | None:
        return self._models.get(plugin_id)

    def known_plugins(self) -> list[str]:
        return sorted(self._models)

    # ── reading ──────────────────────────────────────────────────────────

    def effective(self) -> EffectiveConfig:
        """Fully composed, validated configuration."""
        return self._effective.model_copy(deep=True)

    def plugin(self, plugin_id: str) -> dict[str, Any]:
        """Effective config of one plugin (validated when a model is known)."""
        raw = self._merged.get("plugins", {}).get(plugin_id)
        if raw is None:
            model = self._models.get(plugin_id)
            if model is None:
                return {}
            validated = build_plugin_config(model, {}, plugin_id=plugin_id)
            return validated.model_dump(mode="json")
        if not isinstance(raw, Mapping):
            raise ConfigInvalidError(
                f"plugins.{plugin_id}: expected an object, got {type(raw).__name__}",
                details={"layer": "composed", "pointer": f"/plugins/{plugin_id}"},
            )
        _meta, body = self._split_meta(raw)
        model = self._models.get(plugin_id)
        if model is None:
            return copy.deepcopy(body)
        validated = build_plugin_config(model, body, plugin_id=plugin_id)
        return validated.model_dump(mode="json")

    @staticmethod
    def _split_meta(raw: Mapping[str, Any]) -> tuple[dict[str, Any], dict[str, Any]]:
        """Separate kernel plugin-meta keys from the plugin's own config object."""
        meta = {key: raw[key] for key in raw if key in PLUGIN_META_KEYS}
        body = {key: value for key, value in raw.items() if key not in PLUGIN_META_KEYS}
        return meta, body

    def masked_plugin_config(self, plugin_id: str) -> dict[str, Any]:
        """``plugin()`` with secret fields replaced by ``***`` (HTTP/records)."""
        data = self.plugin(plugin_id)
        model = self._models.get(plugin_id)
        if model is not None:
            return mask_model_payload(model, data)
        return mask_mapping(data)

    def raw_plugin(self, plugin_id: str) -> dict[str, Any]:
        """Un-validated, un-masked config exactly as composed (debugging aid)."""
        raw = self._merged.get("plugins", {}).get(plugin_id)
        return copy.deepcopy(dict(raw)) if isinstance(raw, Mapping) else {}

    def layer_of(self, plugin_id: str) -> ConfigLayer:
        return self._plugin_origin.get(plugin_id, ConfigLayer.DEFAULTS)

    def dump(self) -> ConfigDump:
        return ConfigDump(
            schema_version=self.schema_version,
            sources=[source.model_copy(deep=True) for source in self._sources],
            values=mask_mapping(copy.deepcopy(self._merged)),
            plugin_origin=dict(self._plugin_origin),
        )

    def schema(self, plugin_id: str | None = None) -> dict[str, Any]:
        if plugin_id is None:
            schema = EffectiveConfig.model_json_schema(mode="validation")
            schema.setdefault("$schema", "https://json-schema.org/draft/2020-12/schema")
            return schema
        model = self._models.get(plugin_id)
        if model is None:
            raise UnknownEntityError(
                f"unknown plugin id: {plugin_id!r}",
                details={"plugin_id": plugin_id, "code": "unknown_plugin"},
            )
        schema = model.model_json_schema(mode="validation")
        schema.setdefault("$schema", "https://json-schema.org/draft/2020-12/schema")
        return schema

    def path_of(self, layer: ConfigLayer) -> Path:
        if layer == ConfigLayer.DEFAULTS:
            return self._defaults_path
        if layer == ConfigLayer.PROFILE:
            return self._profile_path
        if layer == ConfigLayer.USER:
            return self._user_path
        raise ValueError("the CLI layer has no file path")

    # ── revisions (read-only CAS tokens) ─────────────────────────────────

    def revision(self, plugin_id: str) -> str:
        """Content revision of the *effective* ``plugins.<id>`` (read-only).

        Equal content → equal revision, including across restarts and fresh
        instances. An unknown plugin hashes the empty document, so toggling a
        never-configured plugin still has a stable revision.
        """
        with self._write_lock:
            return _content_revision(self.plugin(plugin_id))

    def disabled_revision(self) -> str:
        """Content revision of the effective ``disabled`` union, sorted (read-only)."""
        with self._write_lock:
            return _content_revision(sorted(str(item) for item in self._effective.disabled))

    # ── writing ──────────────────────────────────────────────────────────

    def set_plugin(
        self,
        plugin_id: str,
        config: Mapping[str, Any],
        *,
        save: bool = True,
        expected_revision: str | None = None,
    ) -> ConfigChange:
        """Whole-replace a plugin's config, validate it, then persist to USER.

        ``expected_revision`` is optional optimistic concurrency: when given, it
        must equal :meth:`revision` at write time, otherwise
        :class:`ConfigConflictError` is raised **before** the filesystem is
        touched. ``None`` keeps the pre-CAS behaviour byte for byte.
        """
        validate_plugin_id(plugin_id)
        if not isinstance(config, Mapping):
            raise ConfigInvalidError(
                f"plugins.{plugin_id}: expected an object, got {type(config).__name__}",
                details={"pointer": f"/plugins/{plugin_id}"},
            )
        raw = dict(config)
        with self._write_lock:
            self._check_plugin_revision(plugin_id, expected_revision)
            model = self._models.get(plugin_id)
            if model is not None:
                _incoming_meta, body = self._split_meta(raw)
                validated = build_plugin_config(model, body, plugin_id=plugin_id)
                stored: dict[str, Any] = dict(validated.model_dump(mode="json"))
                try:
                    before = self.plugin(plugin_id)
                except ConfigInvalidError:  # pragma: no cover - previous config broken
                    before = {}
                restart_fields = changed_restart_fields(model, before, stored)
            else:
                stored = copy.deepcopy(raw)
                restart_fields = []
            # Kernel meta keys (``required``) survive a whole-replace of the plugin config.
            existing_meta, _existing_body = self._split_meta(self.raw_plugin(plugin_id))
            incoming_meta, _incoming_body = self._split_meta(raw)
            merged_meta = {**existing_meta, **incoming_meta}
            if merged_meta:
                stored = {**merged_meta, **stored}

            warnings: list[str] = []
            if restart_fields:
                warnings.append("restart required for field(s): " + ", ".join(restart_fields))

            if save:
                self._update_user_document({plugin_id: stored})
                self.reload()
                saved_path: str | None = str(self._user_path)
            else:
                user_doc = copy.deepcopy(self._layers.get(ConfigLayer.USER, {}))
                plugins = user_doc.setdefault("plugins", {})
                plugins[plugin_id] = stored
                user_doc.setdefault("schema_version", self.schema_version)
                composed, origin, effective = self._compose(
                    defaults=self._layers.get(ConfigLayer.DEFAULTS, {}),
                    profile=self._layers.get(ConfigLayer.PROFILE, {}),
                    user=user_doc,
                    cli=self._cli_layer,
                )
                self._layers[ConfigLayer.USER] = user_doc
                self._merged = composed
                self._plugin_origin = origin
                self._effective = effective
                saved_path = None

        logger.info("config.set_plugin id=%s saved=%s", plugin_id, saved_path)
        return ConfigChange(
            plugin_id=plugin_id,
            layer=ConfigLayer.USER,
            applied=True,
            restart_required=bool(restart_fields),
            saved_path=saved_path,
            warnings=warnings,
        )

    def reset_plugin(
        self, plugin_id: str, *, expected_revision: str | None = None
    ) -> ConfigChange:
        """Drop ``plugins.<id>`` from USER and PROFILE so DEFAULTS applies again.

        ``expected_revision`` makes a compensating rollback explicit: if a newer
        value won the race, the reset is rejected instead of overwriting it.
        """
        validate_plugin_id(plugin_id)
        with self._write_lock:
            if expected_revision is not None:
                current = self.revision(plugin_id)
                if current != expected_revision:
                    raise ConfigConflictError(
                        plugin_id,
                        expected_revision=expected_revision,
                        current_revision=current,
                    )
            return self._reset_plugin_locked(plugin_id)

    def _reset_plugin_locked(self, plugin_id: str) -> ConfigChange:
        saved_path: str | None = None
        changed_any = False
        for layer in (ConfigLayer.USER, ConfigLayer.PROFILE):
            doc = copy.deepcopy(self._layers.get(layer, {}))
            plugins = doc.get("plugins")
            if not isinstance(plugins, dict) or plugin_id not in plugins:
                continue
            plugins.pop(plugin_id, None)
            if not plugins:
                doc.pop("plugins", None)
            self._write_layer(layer, doc)
            changed_any = True
            if layer == ConfigLayer.USER:
                saved_path = str(self._user_path)
        self.reload()
        warnings = [] if changed_any else [f"no persisted configuration for {plugin_id!r}"]
        return ConfigChange(
            plugin_id=plugin_id,
            layer=ConfigLayer.USER,
            applied=True,
            restart_required=False,
            saved_path=saved_path,
            warnings=warnings,
        )

    def set_plugin_enabled(
        self,
        plugin_id: str,
        enabled: bool,
        *,
        expected_revision: str | None = None,
    ) -> ConfigChange:
        """Add/remove ``plugins.<id>`` in the USER ``disabled`` union.

        ``expected_revision`` (optional) is compared against
        :meth:`disabled_revision` inside the write lock; a mismatch raises
        :class:`ConfigConflictError` without writing anything.
        """
        validate_plugin_id(plugin_id)
        with self._write_lock:
            if expected_revision is not None:
                current = self.disabled_revision()
                if current != expected_revision:
                    raise ConfigConflictError(
                        plugin_id,
                        expected_revision=expected_revision,
                        current_revision=current,
                        scope="disabled",
                    )
            return self._set_plugin_enabled_locked(plugin_id, enabled)

    def _set_plugin_enabled_locked(self, plugin_id: str, enabled: bool) -> ConfigChange:
        user_doc = copy.deepcopy(self._layers.get(ConfigLayer.USER, {}))
        disabled = [str(item) for item in (user_doc.get("disabled") or [])]
        warnings: list[str] = []
        if enabled:
            disabled = [item for item in disabled if item != plugin_id]
        elif plugin_id not in disabled:
            disabled.append(plugin_id)
        user_doc["disabled"] = disabled
        user_doc.setdefault("schema_version", self.schema_version)
        self._write_layer(ConfigLayer.USER, user_doc)
        self.reload()

        if enabled:
            lower_layers = {
                layer
                for layer in (ConfigLayer.DEFAULTS, ConfigLayer.PROFILE)
                if plugin_id in (self._layers.get(layer, {}).get("disabled") or [])
            }
            if lower_layers:
                warnings.append(
                    "still disabled by layer(s): "
                    + ", ".join(sorted(layer.value for layer in lower_layers))
                )
        logger.info("config.set_plugin_enabled id=%s enabled=%s", plugin_id, enabled)
        return ConfigChange(
            plugin_id=plugin_id,
            layer=ConfigLayer.USER,
            applied=True,
            restart_required=False,
            saved_path=str(self._user_path),
            warnings=warnings,
        )

    def _check_plugin_revision(
        self, plugin_id: str, expected_revision: str | None
    ) -> None:
        """Raise :class:`ConfigConflictError` when ``expected_revision`` is stale.

        Called with ``self._write_lock`` held; ``None`` means "no CAS" (legacy
        callers).
        """
        if expected_revision is None:
            return
        current = self.revision(plugin_id)
        if current != expected_revision:
            raise ConfigConflictError(
                plugin_id,
                expected_revision=expected_revision,
                current_revision=current,
            )

    def reload(self) -> ConfigChange:
        """Re-read PROFILE/USER; a failure keeps the previous values and raises."""
        with self._write_lock:
            return self._reload_locked()

    def _reload_locked(self) -> ConfigChange:
        documents: dict[ConfigLayer, dict[str, Any]] = {}
        sources: list[ConfigSource] = []

        documents[ConfigLayer.DEFAULTS] = self._read_document(
            ConfigLayer.DEFAULTS, self._defaults_path
        )
        sources.append(
            ConfigSource(
                layer=ConfigLayer.DEFAULTS,
                path=str(self._defaults_path),
                exists=self._defaults_path.is_file(),
            )
        )
        for layer, path in (
            (ConfigLayer.PROFILE, self._profile_path),
            (ConfigLayer.USER, self._user_path),
        ):
            documents[layer] = self._read_document(layer, path)
            sources.append(
                ConfigSource(layer=layer, path=str(path), exists=path.is_file())
            )
        cli_document = copy.deepcopy(self._cli_layer)
        if cli_document:
            self._validate_document(ConfigLayer.CLI, None, cli_document)
        documents[ConfigLayer.CLI] = cli_document
        sources.append(
            ConfigSource(layer=ConfigLayer.CLI, path=None, exists=bool(cli_document))
        )

        # Compose first, publish afterwards: a broken layer never half-applies.
        composed, origin, effective = self._compose(
            defaults=documents[ConfigLayer.DEFAULTS],
            profile=documents[ConfigLayer.PROFILE],
            user=documents[ConfigLayer.USER],
            cli=documents[ConfigLayer.CLI],
        )
        self._layers = documents
        self._sources = sources
        self._merged = composed
        self._plugin_origin = origin
        self._effective = effective
        logger.debug(
            "config.reload layers=%s plugins=%s",
            [source.layer.value for source in sources if source.exists],
            sorted(origin),
        )
        return ConfigChange(
            plugin_id=None,
            layer=ConfigLayer.USER,
            applied=True,
            restart_required=False,
            saved_path=None,
            warnings=[],
        )

    # ── layer IO ─────────────────────────────────────────────────────────

    def _read_document(self, layer: ConfigLayer, path: Path | None) -> dict[str, Any]:
        if path is None:
            return {}
        if not path.is_file():
            return {}
        try:
            text = path.read_text(encoding="utf-8")
        except OSError as exc:
            raise ConfigInvalidError(
                f"{layer.value} configuration {path} could not be read: {exc}",
                details={"layer": layer.value, "path": str(path), "pointer": ""},
            ) from exc
        try:
            data = yaml.safe_load(text)
        except yaml.YAMLError as exc:
            raise ConfigInvalidError(
                f"{layer.value} configuration {path} is not valid YAML: {exc}",
                details={"layer": layer.value, "path": str(path), "pointer": ""},
            ) from exc
        if data is None:
            return {}
        if not isinstance(data, Mapping):
            raise ConfigInvalidError(
                f"{layer.value} configuration {path} must be a mapping at the document root, "
                f"got {type(data).__name__}",
                details={"layer": layer.value, "path": str(path), "pointer": ""},
            )
        document = dict(data)
        self._validate_document(layer, path, document)
        return document

    def _validate_document(
        self, layer: ConfigLayer, path: Path | None, document: Mapping[str, Any]
    ) -> None:
        details = {
            "layer": layer.value,
            "path": str(path) if path is not None else None,
        }
        unknown = [key for key in document if key not in TOP_LEVEL_KEYS]
        if unknown:
            raise ConfigInvalidError(
                f"{layer.value} configuration contains unknown top-level key(s) "
                f"{sorted(map(str, unknown))}; allowed: {sorted(TOP_LEVEL_KEYS)}",
                details={**details, "pointer": json_pointer([unknown[0]])},
            )
        if "schema_version" in document:
            version = document["schema_version"]
            if not isinstance(version, int) or isinstance(version, bool):
                raise ConfigVersionError(
                    f"{layer.value} configuration schema_version must be an integer, "
                    f"got {version!r}",
                    details={**details, "pointer": "/schema_version"},
                )
            if version != self.schema_version:
                raise ConfigVersionError(
                    f"{layer.value} configuration schema_version {version} is not supported "
                    f"by this build (only {self.schema_version}; no implicit migration)",
                    details={**details, "pointer": "/schema_version"},
                )
        for section in SECTION_KEYS:
            if section in document and not isinstance(document[section], Mapping):
                raise ConfigInvalidError(
                    f"{layer.value} configuration '{section}' must be a mapping, "
                    f"got {type(document[section]).__name__}",
                    details={**details, "pointer": f"/{section}"},
                )
        if "disabled" in document:
            disabled = document["disabled"]
            if not isinstance(disabled, list) or not all(
                isinstance(item, str) for item in disabled
            ):
                raise ConfigInvalidError(
                    f"{layer.value} configuration 'disabled' must be a list of plugin ids",
                    details={**details, "pointer": "/disabled"},
                )
        if "insert" in document:
            insert = document["insert"]
            if not isinstance(insert, list) or not all(
                isinstance(item, Mapping) for item in insert
            ):
                raise ConfigInvalidError(
                    f"{layer.value} configuration 'insert' must be a list of "
                    "{id, module, config} objects",
                    details={**details, "pointer": "/insert"},
                )
            for index, item in enumerate(insert):
                for required_key in ("id", "module"):
                    if not isinstance(item.get(required_key), str) or not item.get(required_key):
                        raise ConfigInvalidError(
                            f"{layer.value} configuration insert[{index}].{required_key} "
                            "must be a non-empty string",
                            details={
                                **details,
                                "pointer": f"/insert/{index}/{required_key}",
                            },
                        )
        if "plugins" in document:
            plugins = document["plugins"]
            if not isinstance(plugins, Mapping):
                raise ConfigInvalidError(
                    f"{layer.value} configuration 'plugins' must map plugin ids to objects",
                    details={**details, "pointer": "/plugins"},
                )
            for plugin_id, value in plugins.items():
                if not isinstance(plugin_id, str):
                    raise ConfigInvalidError(
                        f"{layer.value} configuration plugin ids must be strings, "
                        f"got {plugin_id!r}",
                        details={**details, "pointer": "/plugins"},
                    )
                try:
                    validate_plugin_id(plugin_id)
                except Exception as exc:  # PluginMetaError
                    raise ConfigInvalidError(
                        f"{layer.value} configuration key "
                        f"'plugins.{plugin_id}' is not a valid plugin id: {exc}",
                        details={**details, "pointer": json_pointer(["plugins", plugin_id])},
                    ) from exc
                if not isinstance(value, Mapping):
                    raise ConfigInvalidError(
                        f"{layer.value} configuration plugins.{plugin_id} must be an object, "
                        f"got {type(value).__name__}",
                        details={**details, "pointer": json_pointer(["plugins", plugin_id])},
                    )

    def _write_layer(self, layer: ConfigLayer, document: Mapping[str, Any]) -> None:
        path = self.path_of(layer)
        payload = copy.deepcopy(dict(document))
        payload.setdefault("schema_version", self.schema_version)
        text = yaml.safe_dump(
            payload,
            allow_unicode=True,
            sort_keys=False,
            default_flow_style=False,
        )
        self._atomic_write(path, text if text.endswith("\n") else text + "\n")

    def _update_user_document(self, plugin_configs: Mapping[str, Mapping[str, Any]]) -> None:
        user_doc = copy.deepcopy(self._layers.get(ConfigLayer.USER, {}))
        plugins = user_doc.get("plugins")
        if not isinstance(plugins, dict):
            plugins = {}
            user_doc["plugins"] = plugins
        for plugin_id, value in plugin_configs.items():
            plugins[plugin_id] = copy.deepcopy(dict(value))
        user_doc.setdefault("schema_version", self.schema_version)
        self._write_layer(ConfigLayer.USER, user_doc)

    @staticmethod
    def _atomic_write(path: Path, text: str) -> None:
        """Write ``text`` to ``path`` atomically (temp file in the same dir + replace)."""
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp_name = ""
        try:
            with tempfile.NamedTemporaryFile(
                mode="w",
                encoding="utf-8",
                newline="\n",
                dir=str(path.parent),
                prefix=f".{path.name}.",
                suffix=".tmp",
                delete=False,
            ) as handle:
                tmp_name = handle.name
                handle.write(text)
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(tmp_name, path)
        except BaseException:
            if tmp_name:
                with contextlib.suppress(OSError):
                    os.unlink(tmp_name)
            raise

    # ── composition ──────────────────────────────────────────────────────

    def _compose(
        self,
        *,
        defaults: Mapping[str, Any],
        profile: Mapping[str, Any],
        user: Mapping[str, Any],
        cli: Mapping[str, Any],
    ) -> tuple[dict[str, Any], dict[str, ConfigLayer], EffectiveConfig]:
        merged: dict[str, Any] = {}
        sections: dict[str, dict[str, Any]] = {name: {} for name in SECTION_KEYS}
        disabled: list[str] = []
        insert: list[dict[str, Any]] = []
        plugins: dict[str, Any] = {}
        origin: dict[str, ConfigLayer] = {}

        for layer, layer_document in (
            (ConfigLayer.DEFAULTS, defaults),
            (ConfigLayer.PROFILE, profile),
            (ConfigLayer.USER, user),
            (ConfigLayer.CLI, cli),
        ):
            for key, value in layer_document.items():
                if key == "schema_version":
                    merged["schema_version"] = value
                elif key in SECTION_KEYS:
                    sections[key].update(dict(value))
                elif key == "disabled":
                    for plugin_id in value:
                        if plugin_id not in disabled:
                            disabled.append(plugin_id)
                elif key == "insert":
                    for item in value:
                        entry = copy.deepcopy(dict(item))
                        existing = next(
                            (
                                index
                                for index, current in enumerate(insert)
                                if current.get("id") == entry.get("id")
                            ),
                            None,
                        )
                        if existing is None:
                            insert.append(entry)
                        else:
                            insert[existing] = entry
                elif key == "plugins":
                    for plugin_id, plugin_config in value.items():
                        # Whole replacement — never a deep merge.
                        plugins[plugin_id] = copy.deepcopy(dict(plugin_config))
                        origin[plugin_id] = layer
                else:  # pragma: no cover - rejected by _validate_document
                    merged[key] = value

        document: dict[str, Any] = {
            "schema_version": merged.get("schema_version", self.schema_version),
            "server": sections["server"],
            "data": sections["data"],
            "logging": sections["logging"],
            "disabled": disabled,
            "insert": insert,
        }
        # ``EffectiveConfig`` covers the kernel sections only; per-plugin objects
        # live in the composed document and are validated by their own models.
        composed = dict(document)
        composed["plugins"] = plugins

        try:
            effective = EffectiveConfig.model_validate(document)
        except ValidationError as exc:
            pointer = _error_pointer(exc)
            layer_name = "composed"
            parts = pointer.strip("/").split("/")
            if len(parts) >= 2 and parts[0] == "plugins":
                origin_layer = origin.get(parts[1])
                if origin_layer is not None:
                    layer_name = origin_layer.value
            raise ConfigInvalidError(
                f"composed configuration is invalid: {_flatten_validation(exc)}",
                details={"layer": layer_name, "pointer": pointer},
            ) from exc
        return composed, origin, effective


def _flatten_validation(exc: ValidationError) -> str:
    messages: list[str] = []
    for error in exc.errors():
        location = ".".join(str(part) for part in error.get("loc", ())) or "<root>"
        messages.append(f"{location}: {error.get('msg', '')}")
    return "; ".join(messages) or str(exc)
