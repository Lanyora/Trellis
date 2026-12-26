"""Workbench presets: declarative plugin-set switching over the plugin control plane.

Contract: ``docs/workbenches.md``.

A workbench is a single YAML file under ``<workspace>/workbenches/*.yml``.  It names
the complete desired set of optional plugins, the config objects to write and
the effective priority overrides to install.  Applying one is a control-plane
operation, not a plugin service: it is deliberately **not** exposed as
``ctx.workbenches`` and not re-exported by ``trellis.sdk``.

The service owns only two pieces of state: the single-flight apply lock and the
persisted effective priority table under ``<workspace>/workbench-state.yml``.  Plugin
enable/disable, config and reload writes always go through the existing
``DefaultPluginManager`` / ``DefaultConfigService`` / ``Loader`` paths, so the
per-plugin execution lanes, CAS revisions and the loader's facts stay the source
of truth.  Priority overrides live in :class:`~trellis.kernel.context.Context`
(protected by its existing control lock); every ``provide`` from a plugin uses
the effective value, and the loader's ordering uses the same value.
"""

from __future__ import annotations

import contextlib
import logging
import os
import threading
import time
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, cast

import yaml
from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    StrictInt,
    ValidationError,
    field_validator,
    model_validator,
)

from ..kernel.context import RESERVED_OWNER_IDS, RESERVED_SERVICE_KEYS, Context
from ..kernel.errors import (
    ConfigInvalidError,
    InvalidRequestError,
    PluginWriteBusyError,
    TrellisError,
    UnknownEntityError,
)
from ..kernel.loader import Loader
from ..kernel.plugin import (
    KERNEL_PRIORITY,
    PRIORITY_MAX,
    PRIORITY_MIN,
    build_plugin_config,
    check_requires_launcher,
    is_valid_plugin_id,
    is_valid_service_key,
    matches_platform,
)
from .config import ConfigConflictError, ConfigLayer, DefaultConfigService
from .plugins import DefaultPluginManager, utc_now_iso

__all__ = [
    "DEFAULT_SETTLE_TIMEOUT_S",
    "STATE_FILENAME",
    "WORKBENCHES_DIRNAME",
    "WorkbenchApplyResult",
    "WorkbenchChanges",
    "WorkbenchError",
    "WorkbenchIssue",
    "WorkbenchList",
    "WorkbenchPriorityChange",
    "WorkbenchRollbackIssue",
    "WorkbenchRollbackResult",
    "WorkbenchService",
    "WorkbenchSummary",
    "mount_workbench_api",
]

logger = logging.getLogger("trellis.services.workbenches")

SCHEMA_VERSION = 1

#: ``<workspace>/workbenches/*.yml``: one preset per file, id == file stem.
WORKBENCHES_DIRNAME = "workbenches"

#: ``<workspace>/workbench-state.yml``: effective priority overrides only.
STATE_FILENAME = "workbench-state.yml"

#: How long a batch apply waits for transient activation/election to settle.
DEFAULT_SETTLE_TIMEOUT_S = 5.0


# ── public result models ─────────────────────────────────────────────────────


class WorkbenchIssue(BaseModel):
    """One stable, machine-readable reason a preset is not applyable."""

    code: str
    message: str
    details: dict[str, Any] = Field(default_factory=dict)


class WorkbenchSummary(BaseModel):
    """List/detail projection of one preset (never contains config values)."""

    id: str
    title: str
    description: str = ""
    valid: bool = True
    issues: list[WorkbenchIssue] = Field(default_factory=list)


class WorkbenchList(BaseModel):
    workbenches: list[WorkbenchSummary] = Field(default_factory=list)
    priority_overrides: dict[str, int] = Field(default_factory=dict)
    state_issues: list[WorkbenchIssue] = Field(default_factory=list)
    launcher_version: str = ""


class WorkbenchPriorityChange(BaseModel):
    plugin_id: str
    previous: int | None = None
    current: int | None = None


class WorkbenchChanges(BaseModel):
    """What forward steps ran (even if a later failure rolled them back)."""

    enabled: list[str] = Field(default_factory=list)
    disabled: list[str] = Field(default_factory=list)
    configured: list[str] = Field(default_factory=list)
    reloaded: list[str] = Field(default_factory=list)
    priority: list[WorkbenchPriorityChange] = Field(default_factory=list)


class WorkbenchError(BaseModel):
    code: str
    message: str
    details: dict[str, Any] = Field(default_factory=dict)


class WorkbenchRollbackIssue(BaseModel):
    step: str
    code: str
    message: str
    plugin_id: str | None = None
    details: dict[str, Any] = Field(default_factory=dict)


class WorkbenchRollbackResult(BaseModel):
    attempted: bool = False
    complete: bool = True
    errors: list[WorkbenchRollbackIssue] = Field(default_factory=list)


class WorkbenchApplyResult(BaseModel):
    id: str
    applied: bool
    #: Kept as an explicit alias of ``applied`` for simple UI conditionals.
    success: bool
    error: WorkbenchError | None = None
    rollback: WorkbenchRollbackResult = Field(default_factory=WorkbenchRollbackResult)
    changes: WorkbenchChanges = Field(default_factory=WorkbenchChanges)
    warnings: list[str] = Field(default_factory=list)
    reload_required: bool = False
    reload_reasons: list[str] = Field(default_factory=list)


# ── manifest / state models (strict: extra=forbid) ───────────────────────────


def _validate_id_field(value: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ValueError("workbench id must be a non-empty string")
    if not is_valid_plugin_id(value):
        raise ValueError(
            "workbench id must match ^[a-z][a-z0-9_]*(\\.[a-z][a-z0-9_]*)*$ (max 64)"
        )
    return value


class _WorkbenchPlugins(BaseModel):
    model_config = ConfigDict(extra="forbid")

    enable: list[str] = Field(default_factory=list)
    config: dict[str, dict[str, Any]] = Field(default_factory=dict)
    # Values are validated semantically so every bad priority yields the same
    # stable ``invalid_priority`` issue code (including wrong types).
    priority: dict[str, Any] = Field(default_factory=dict)

    @field_validator("enable", mode="before")
    @classmethod
    def _check_enable(cls, value: Any) -> Any:
        if value is None:
            return []
        if not isinstance(value, list):
            raise ValueError("plugins.enable must be a list of plugin ids")
        for item in value:
            if not isinstance(item, str) or not item.strip():
                raise ValueError("plugins.enable entries must be non-empty strings")
            if not is_valid_plugin_id(item):
                raise ValueError(f"plugins.enable: invalid plugin id {item!r}")
        return value

    @field_validator("config", mode="before")
    @classmethod
    def _check_config(cls, value: Any) -> Any:
        if value is None:
            return {}
        if not isinstance(value, Mapping):
            raise ValueError("plugins.config must be a mapping of plugin id -> object")
        for key, body in value.items():
            if not isinstance(key, str) or not is_valid_plugin_id(key):
                raise ValueError(f"plugins.config: invalid plugin id {key!r}")
            if not isinstance(body, Mapping):
                raise ValueError(f"plugins.config.{key} must be an object")
        return value

    @field_validator("priority", mode="before")
    @classmethod
    def _check_priority_map(cls, value: Any) -> Any:
        if value is None:
            return {}
        if not isinstance(value, Mapping):
            raise ValueError("plugins.priority must be a mapping of plugin id -> int")
        for key in value:
            if not isinstance(key, str) or not is_valid_plugin_id(key):
                raise ValueError(f"plugins.priority: invalid plugin id {key!r}")
            if key in RESERVED_OWNER_IDS:
                raise ValueError(
                    f"plugins.priority: {key!r} is a reserved kernel owner, not a plugin"
                )
        return value


class _WorkbenchServices(BaseModel):
    model_config = ConfigDict(extra="forbid")

    required: list[str] = Field(default_factory=list)

    @field_validator("required", mode="before")
    @classmethod
    def _check_required(cls, value: Any) -> Any:
        if value is None:
            return []
        if not isinstance(value, list):
            raise ValueError("services.required must be a list of service keys")
        for item in value:
            if not isinstance(item, str) or not is_valid_service_key(item):
                raise ValueError(f"services.required: invalid service key {item!r}")
        return value


class _WorkbenchManifest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    schema_version: StrictInt
    id: str
    title: str
    description: str = ""
    plugins: _WorkbenchPlugins = Field(default_factory=_WorkbenchPlugins)
    services: _WorkbenchServices = Field(default_factory=_WorkbenchServices)

    @field_validator("id")
    @classmethod
    def _check_id(cls, value: str) -> str:
        return _validate_id_field(value)

    @field_validator("title")
    @classmethod
    def _check_title(cls, value: str) -> str:
        if not isinstance(value, str) or not value.strip():
            raise ValueError("title must be a non-empty string")
        return value

    @model_validator(mode="after")
    def _check_version(self) -> _WorkbenchManifest:
        if self.schema_version != SCHEMA_VERSION:
            raise ValueError(
                f"schema_version must be {SCHEMA_VERSION}, got {self.schema_version}"
            )
        return self


class _StateDocument(BaseModel):
    model_config = ConfigDict(extra="forbid")

    schema_version: StrictInt
    priority: dict[str, StrictInt] = Field(default_factory=dict)

    @model_validator(mode="after")
    def _check_version(self) -> _StateDocument:
        if self.schema_version != SCHEMA_VERSION:
            raise ValueError(
                f"schema_version must be {SCHEMA_VERSION}, got {self.schema_version}"
            )
        return self


# ── YAML loading (duplicate keys are rejected, not silently overwritten) ─────


class _UniqueKeyLoader(yaml.SafeLoader):  # type: ignore[misc]
    pass


def _construct_mapping_unique(
    loader: yaml.Loader, node: yaml.MappingNode, deep: bool = False
) -> dict[Any, Any]:
    mapping: dict[Any, Any] = {}
    for key_node, value_node in node.value:
        key = loader.construct_object(key_node, deep=deep)
        try:
            hash(key)
        except TypeError:
            raise yaml.constructor.ConstructorError(
                "while constructing a mapping",
                node.start_mark,
                "found unhashable key",
                key_node.start_mark,
            ) from None
        if key in mapping:
            raise yaml.constructor.ConstructorError(
                "while constructing a mapping",
                node.start_mark,
                f"found duplicate key {key!r}",
                key_node.start_mark,
            )
        mapping[key] = loader.construct_object(value_node, deep=deep)
    return mapping


_UniqueKeyLoader.add_constructor(
    yaml.resolver.BaseResolver.DEFAULT_MAPPING_TAG, _construct_mapping_unique
)


def _load_yaml(text: str) -> Any:
    return yaml.load(text, Loader=_UniqueKeyLoader)


def _validation_issue(exc: ValidationError) -> WorkbenchIssue:
    errors: list[dict[str, str]] = []
    for error in exc.errors():
        location = ".".join(str(part) for part in error.get("loc", ())) or "<root>"
        errors.append(
            {
                "loc": location,
                "msg": str(error.get("msg", "")),
                "type": str(error.get("type", "")),
            }
        )
    rendered = "; ".join(f"{item['loc']}: {item['msg']}" for item in errors) or str(exc)
    return WorkbenchIssue(
        code="invalid_manifest",
        message=f"workbench manifest is invalid: {rendered}",
        details={"errors": errors},
    )


@dataclass
class _LoadedManifest:
    stem: str
    path: Path
    title: str
    description: str
    manifest: _WorkbenchManifest | None
    issues: list[WorkbenchIssue] = field(default_factory=list)


# ── snapshots / internal execution state ─────────────────────────────────────


@dataclass
class _Snapshot:
    enabled: dict[str, bool]
    mounted: dict[str, bool]
    configs: dict[str, dict[str, Any]]
    revisions: dict[str, str]
    overrides: dict[str, int]
    webui_winner: str | None
    inject_winners: dict[str, dict[str, str | None]]
    ignored: set[str] = field(default_factory=set)


@dataclass
class _Forward:
    changes: WorkbenchChanges = field(default_factory=WorkbenchChanges)
    touched_configs: dict[str, str] = field(default_factory=dict)
    activation_winners: dict[str, dict[str, str | None]] = field(default_factory=dict)
    dirty: bool = False


class _ApplyFailure(Exception):
    def __init__(self, code: str, message: str, details: Mapping[str, Any] | None = None) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.details = dict(details or {})


class _StateLoadError(Exception):
    def __init__(self, issue: WorkbenchIssue) -> None:
        super().__init__(issue.message)
        self.issue = issue


# ── service ──────────────────────────────────────────────────────────────────


class WorkbenchService:
    """Discover, validate, apply and roll back declarative workbench presets."""

    def __init__(
        self,
        ctx: Context,
        *,
        loader: Loader,
        manager: DefaultPluginManager,
        home_dir: Path | str | None = None,
        state_path: Path | str | None = None,
        settle_timeout: float = DEFAULT_SETTLE_TIMEOUT_S,
    ) -> None:
        self._ctx = ctx
        self._loader = loader
        self._manager: DefaultPluginManager = manager
        self._home = Path(home_dir) if home_dir is not None else ctx.home_dir
        self._presets_dir = self._home / WORKBENCHES_DIRNAME
        self._state_path = (
            Path(state_path) if state_path is not None else self._home / STATE_FILENAME
        )
        self._settle_timeout = max(0.0, float(settle_timeout))
        self._apply_lock = threading.Lock()
        self._holder_lock = threading.Lock()
        self._holder: dict[str, Any] | None = None
        self._state_issue: WorkbenchIssue | None = None
        self._load_state_at_startup()

    # ── properties ───────────────────────────────────────────────────────

    @property
    def home_dir(self) -> Path:
        return self._home

    @property
    def presets_dir(self) -> Path:
        return self._presets_dir

    @property
    def state_path(self) -> Path:
        return self._state_path

    @property
    def state_issue(self) -> WorkbenchIssue | None:
        return self._state_issue.model_copy(deep=True) if self._state_issue else None

    def priority_overrides(self) -> dict[str, int]:
        return self._ctx.priority_overrides()

    # ── startup state (priority overrides only) ──────────────────────────

    def _load_state_at_startup(self) -> None:
        overrides: dict[str, int] = {}
        try:
            if self._state_path.is_file():
                overrides = self._read_state_file()
            self._ctx.set_priority_overrides(overrides)
        except Exception as exc:
            # A broken state file must never abort startup.  Keep the previous
            # (empty) table, record a clear diagnostic and expose the issue in
            # the HTTP list response.
            overrides = {}
            with contextlib.suppress(Exception):
                self._ctx.set_priority_overrides({})
            self._state_issue = self._state_issue_for(exc)
            self._record_state_diagnostic(self._state_issue)
        else:
            self._state_issue = None

    def _read_state_file(self) -> dict[str, int]:
        def invalid(message: str, **details: Any) -> _StateLoadError:
            return _StateLoadError(
                WorkbenchIssue(
                    code="workbench_state_invalid",
                    message=message,
                    details={"path": str(self._state_path), **details},
                )
            )

        try:
            text = self._state_path.read_text(encoding="utf-8")
        except OSError as exc:
            raise invalid(f"workbench state file could not be read: {exc}") from exc
        try:
            raw = _load_yaml(text)
        except yaml.YAMLError as exc:
            raise invalid(f"workbench state file is not valid YAML: {exc}") from exc
        if raw is None:
            raise invalid("workbench state file is empty")
        if not isinstance(raw, Mapping):
            raise invalid("workbench state file must be a mapping at the root")
        try:
            document = _StateDocument.model_validate(dict(raw))
        except ValidationError as exc:
            issue = _validation_issue(exc)
            raise invalid(
                f"workbench state file is invalid: {issue.message}",
                errors=issue.details.get("errors", []),
            ) from exc
        overrides: dict[str, int] = {}
        for plugin_id, priority in document.priority.items():
            if not isinstance(plugin_id, str) or not is_valid_plugin_id(plugin_id):
                raise invalid(
                    f"workbench state has an invalid plugin id: {plugin_id!r}",
                    plugin_id=str(plugin_id),
                )
            if plugin_id in RESERVED_OWNER_IDS:
                raise invalid(
                    f"workbench state priority override for reserved owner {plugin_id!r} "
                    "is not allowed",
                    plugin_id=plugin_id,
                    reason="reserved_owner",
                )
            priority_issue = _priority_value_issue(plugin_id, priority)
            if priority_issue is not None:
                raise invalid(
                    f"workbench state is invalid: {priority_issue.message}",
                    **priority_issue.details,
                )
            overrides[plugin_id] = priority
        return overrides

    @staticmethod
    def _state_issue_for(exc: BaseException) -> WorkbenchIssue:
        if isinstance(exc, _StateLoadError):
            return exc.issue
        if isinstance(exc, WorkbenchIssue):  # pragma: no cover - defensive
            return exc
        return WorkbenchIssue(
            code="workbench_state_invalid",
            message=f"workbench state could not be loaded: {type(exc).__name__}: {exc}",
            details={},
        )

    def _record_state_diagnostic(self, issue: WorkbenchIssue) -> None:
        self._ctx.add_diagnostic(
            "workbenches",
            issue.code,
            issue.message,
            level="warning",
            details=issue.details,
        )
        logger.warning("workbench state invalid path=%s message=%s", self._state_path, issue.message)

    def _write_state_file(self, overrides: Mapping[str, int]) -> None:
        directory = self._state_path.parent
        try:
            directory.mkdir(parents=True, exist_ok=True)
            document = {
                "schema_version": SCHEMA_VERSION,
                "priority": {key: overrides[key] for key in sorted(overrides)},
            }
            text = yaml.safe_dump(
                document,
                allow_unicode=True,
                sort_keys=False,
                default_flow_style=False,
            )
            temporary = self._state_path.with_name(self._state_path.name + ".tmp")
            temporary.write_text(text, encoding="utf-8")
            os.replace(temporary, self._state_path)
        except OSError as exc:
            raise _ApplyFailure(
                "workbench_state_write_failed",
                f"workbench state could not be written: {exc}",
                {"path": str(self._state_path)},
            ) from exc

    # ── presets (list/detail) ────────────────────────────────────────────

    def list_presets(self) -> WorkbenchList:
        summaries: list[WorkbenchSummary] = []
        if self._presets_dir.is_dir():
            paths = sorted(
                (path for path in self._presets_dir.iterdir() if path.is_file() and path.suffix == ".yml"),
                key=lambda item: item.name,
            )
            for path in paths:
                loaded = self._load_manifest(path, path.stem)
                summaries.append(self._summary(loaded))
        state_issues: list[WorkbenchIssue] = []
        if self._state_issue is not None:
            state_issues.append(self._state_issue.model_copy(deep=True))
        return WorkbenchList(
            workbenches=summaries,
            priority_overrides=self._ctx.priority_overrides(),
            state_issues=state_issues,
            launcher_version=self._loader.launcher_version,
        )

    def get(self, preset_id: str) -> WorkbenchSummary:
        path = self._preset_path(preset_id)
        if path is None or not path.is_file():
            raise UnknownEntityError(
                f"unknown workbench preset: {preset_id!r}",
                details={"id": preset_id, "code": "unknown_workbench"},
            )
        return self._summary(self._load_manifest(path, preset_id))

    def _preset_path(self, preset_id: str) -> Path | None:
        if not is_valid_plugin_id(preset_id):
            return None
        return self._presets_dir / f"{preset_id}.yml"

    def _load_manifest(self, path: Path, stem: str) -> _LoadedManifest:
        loaded = _LoadedManifest(
            stem=stem,
            path=path,
            title=stem,
            description="",
            manifest=None,
        )
        try:
            text = path.read_text(encoding="utf-8")
        except OSError as exc:
            loaded.issues.append(
                WorkbenchIssue(
                    code="file_unreadable",
                    message=f"workbench preset {path.name!r} could not be read: {exc}",
                    details={"file": path.name},
                )
            )
            return loaded
        try:
            raw = _load_yaml(text)
        except yaml.YAMLError as exc:
            code = "duplicate_key" if "duplicate key" in str(exc) else "invalid_manifest"
            loaded.issues.append(
                WorkbenchIssue(
                    code=code,
                    message=f"workbench preset {path.name!r} is not valid YAML: {exc}",
                    details={"file": path.name},
                )
            )
            return loaded
        if not isinstance(raw, Mapping):
            loaded.issues.append(
                WorkbenchIssue(
                    code="invalid_manifest",
                    message=f"workbench preset {path.name!r} must be a mapping at the root",
                    details={"file": path.name},
                )
            )
            return loaded
        if isinstance(raw.get("title"), str):
            loaded.title = str(raw["title"])
        if isinstance(raw.get("description"), str):
            loaded.description = str(raw["description"])
        try:
            manifest = _WorkbenchManifest.model_validate(dict(raw))
        except ValidationError as exc:
            loaded.issues.append(_validation_issue(exc))
            return loaded
        loaded.manifest = manifest
        loaded.title = manifest.title
        loaded.description = manifest.description
        if manifest.id != stem:
            loaded.issues.append(
                WorkbenchIssue(
                    code="id_mismatch",
                    message=(
                        f"workbench preset {path.name!r} declares id {manifest.id!r}; "
                        f"the id must equal the file stem {stem!r}"
                    ),
                    details={"file": path.name, "declared_id": manifest.id, "expected_id": stem},
                )
            )
        return loaded

    def _summary(self, loaded: _LoadedManifest) -> WorkbenchSummary:
        issues = [issue.model_copy(deep=True) for issue in loaded.issues]
        if loaded.manifest is not None:
            issues.extend(self._validate_manifest(loaded.manifest))
        return WorkbenchSummary(
            id=loaded.stem,
            title=loaded.title,
            description=loaded.description,
            valid=not issues,
            issues=issues,
        )

    # ── preflight validation ─────────────────────────────────────────────

    def _validate_manifest(self, manifest: _WorkbenchManifest) -> list[WorkbenchIssue]:
        issues: list[WorkbenchIssue] = []
        known_ids = set(self._loader.plugin_ids())
        seen_enable: set[str] = set()
        for plugin_id in manifest.plugins.enable:
            if plugin_id in seen_enable:
                issues.append(
                    WorkbenchIssue(
                        code="duplicate_plugin_id",
                        message=f"plugins.enable lists {plugin_id!r} more than once",
                        details={"plugin_id": plugin_id, "field": "plugins.enable"},
                    )
                )
            seen_enable.add(plugin_id)

        required_ids = {plugin_id for plugin_id in known_ids if self._loader.required(plugin_id)}
        desired = set(manifest.plugins.enable) | required_ids

        for plugin_id in manifest.plugins.enable:
            if plugin_id not in known_ids:
                issues.append(_unknown_plugin(plugin_id, "plugins.enable"))

        for plugin_id in sorted(set(manifest.plugins.config) | set(manifest.plugins.priority)):
            if plugin_id not in known_ids:
                issues.append(_unknown_plugin(plugin_id, "plugins.config/priority"))
            elif plugin_id not in desired:
                issues.append(
                    WorkbenchIssue(
                        code="plugin_not_enabled",
                        message=(
                            f"plugin {plugin_id!r} is not in the desired enabled set; "
                            "config/priority keys must name an enabled plugin"
                        ),
                        details={"plugin_id": plugin_id, "desired_enabled": sorted(desired)},
                    )
                )

        seen_services: set[str] = set()
        for service_key in manifest.services.required:
            if service_key in seen_services:
                issues.append(
                    WorkbenchIssue(
                        code="duplicate_service_id",
                        message=f"services.required lists {service_key!r} more than once",
                        details={"service": service_key},
                    )
                )
            seen_services.add(service_key)

        for plugin_id, priority in manifest.plugins.priority.items():
            if plugin_id in known_ids and plugin_id in desired:
                problem = _priority_value_issue(plugin_id, priority)
                if problem is not None:
                    issues.append(problem)

        # Resolve metadata for every desired plugin; unavailable/disabled ones
        # cannot become active no matter what the preset says.
        metas: dict[str, Any] = {}
        for plugin_id in sorted(desired):
            if plugin_id not in known_ids:
                continue
            meta = self._loader.meta(plugin_id)
            error = self._loader.error(plugin_id)
            if meta is None:
                code = str((error or {}).get("code", "plugin_unavailable"))
                message = str(
                    (error or {}).get(
                        "message",
                        f"plugin {plugin_id!r} could not be resolved (not installed/prepared)",
                    )
                )
                issues.append(
                    WorkbenchIssue(
                        code="plugin_unavailable",
                        message=f"plugin {plugin_id!r} is unavailable: {message}",
                        details={
                            "plugin_id": plugin_id,
                            "cause": code,
                            "message": message,
                        },
                    )
                )
                continue
            metas[plugin_id] = meta
            forced = self._forced_disabled(plugin_id)
            if forced:
                issues.append(
                    WorkbenchIssue(
                        code="plugin_disabled_by_layer",
                        message=(
                            f"plugin {plugin_id!r} cannot be enabled by a workbench: "
                            f"disabled by {', '.join(forced)}"
                        ),
                        details={"plugin_id": plugin_id, "layers": forced},
                    )
                )
            if not matches_platform(meta.platforms):
                issues.append(
                    WorkbenchIssue(
                        code="unsupported_platform",
                        message=(
                            f"plugin {plugin_id!r} does not support this platform "
                            f"({', '.join(meta.platforms)})"
                        ),
                        details={"plugin_id": plugin_id, "platforms": list(meta.platforms)},
                    )
                )
            compatible, code, reason = check_requires_launcher(
                meta.requires_launcher, self._loader.launcher_version
            )
            if not compatible:
                issues.append(
                    WorkbenchIssue(
                        code="incompatible",
                        message=f"plugin {plugin_id!r} is incompatible: {reason}",
                        details={
                            "plugin_id": plugin_id,
                            "cause": code,
                            "requires_launcher": meta.requires_launcher,
                            "launcher_version": self._loader.launcher_version,
                        },
                    )
                )

        for plugin_id, config in manifest.plugins.config.items():
            if plugin_id not in desired or plugin_id not in metas:
                continue
            model = self._loader.config_model(plugin_id)
            if model is None:
                continue
            try:
                build_plugin_config(model, config, plugin_id=plugin_id)
            except ConfigInvalidError as exc:
                details = dict(exc.details)
                issues.append(
                    WorkbenchIssue(
                        code="config_invalid",
                        message=f"plugins.config.{plugin_id}: {exc}",
                        details={"plugin_id": plugin_id, **details},
                    )
                )

        effective: dict[str, int] = {}
        for plugin_id, meta in metas.items():
            candidate = manifest.plugins.priority.get(plugin_id, meta.priority)
            effective[plugin_id] = (
                candidate
                if isinstance(candidate, int) and not isinstance(candidate, bool)
                else meta.priority
            )

        # Providers available inside the desired set (no automatic provider
        # pulling: every optional provider must be listed explicitly).
        provides: dict[str, list[str]] = {}
        for plugin_id, meta in metas.items():
            for key in meta.provides:
                provides.setdefault(key, []).append(plugin_id)

        missing: dict[str, set[str]] = {}
        required_set = set(manifest.services.required)
        for key in manifest.services.required:
            if key in RESERVED_SERVICE_KEYS:
                if self._ctx.get(key) is None:
                    missing.setdefault(key, set()).add("services.required")
                continue
            if not provides.get(key):
                missing.setdefault(key, set()).add("services.required")

        for plugin_id, meta in metas.items():
            for key in meta.inject:
                if key in RESERVED_SERVICE_KEYS:
                    if self._ctx.get(key) is None:
                        missing.setdefault(key, set()).add(plugin_id)
                    continue
                candidates = [pid for pid in provides.get(key, ()) if pid != plugin_id]
                if not candidates:
                    missing.setdefault(key, set()).add(plugin_id)

        for key in sorted(missing):
            known_candidates = sorted(
                pid
                for pid in known_ids
                if self._meta(pid) is not None and key in self._meta(pid).provides
            )
            issues.append(
                WorkbenchIssue(
                    code="missing_provider",
                    message=(
                        f"required service {key!r} has no provider in the desired "
                        f"enabled set (required by {', '.join(sorted(missing[key]))})"
                    ),
                    details={
                        "service": key,
                        "required_by": sorted(missing[key]),
                        "candidates": known_candidates,
                    },
                )
            )

        # A top-priority tie for a required service is a defect, matching the
        # election contract that ties are never a valid configuration.
        for service_key in sorted(required_set):
            if service_key in RESERVED_SERVICE_KEYS:
                continue
            provider_ids = provides.get(service_key, [])
            if not provider_ids:
                continue
            top = max(effective[pid] for pid in provider_ids)
            winners = sorted(pid for pid in provider_ids if effective[pid] == top)
            if len(winners) > 1:
                issues.append(
                    WorkbenchIssue(
                        code="required_service_tie",
                        message=(
                            f"required service {service_key!r} has a top-priority tie "
                            f"at {top}: {', '.join(winners)}"
                        ),
                        details={
                            "service": service_key,
                            "priority": top,
                            "providers": winners,
                            "required_by": ["services.required"],
                        },
                    )
                )

        cycle = self._find_desired_cycles(desired, metas, provides)
        if cycle:
            issues.append(
                WorkbenchIssue(
                    code="dependency_cycle",
                    message=(
                        "desired plugins contain an inject dependency cycle: "
                        + ", ".join(sorted(cycle))
                    ),
                    details={"plugins": sorted(cycle)},
                )
            )
        return issues

    def _meta(self, plugin_id: str) -> Any:
        return self._loader.meta(plugin_id)

    def _forced_disabled(self, plugin_id: str) -> list[str]:
        layers: list[str] = []
        entry = self._loader.entry(plugin_id)
        if entry is not None and entry.disabled:
            layers.append("entry")
        config = self._config_service()
        if config is None:
            return layers
        try:
            documents = config.layers
        except Exception:  # pragma: no cover - custom config service without layers
            return layers
        for layer in (ConfigLayer.DEFAULTS, ConfigLayer.PROFILE, ConfigLayer.CLI):
            document = documents.get(layer) or {}
            disabled = document.get("disabled") if isinstance(document, Mapping) else None
            if isinstance(disabled, (list, tuple, set)) and plugin_id in disabled:
                layers.append(layer.value)
        return layers

    def _find_desired_cycles(
        self,
        desired: set[str],
        metas: Mapping[str, Any],
        provides: Mapping[str, list[str]],
    ) -> set[str]:
        dependencies: dict[str, set[str]] = {}
        for plugin_id in desired:
            meta = metas.get(plugin_id)
            if meta is None:
                continue
            resolved: set[str] = set()
            for key in meta.inject:
                if key in RESERVED_SERVICE_KEYS:
                    continue
                resolved.update(
                    pid for pid in provides.get(key, ()) if pid != plugin_id
                )
            dependencies[plugin_id] = resolved
        adjacency: dict[str, list[str]] = {pid: [] for pid in dependencies}
        indegree: dict[str, int] = {pid: 0 for pid in dependencies}
        for consumer, producers in dependencies.items():
            for producer in producers:
                if producer not in adjacency:
                    continue
                adjacency[producer].append(consumer)
                indegree[consumer] += 1
        queue = [pid for pid, degree in indegree.items() if degree == 0]
        visited = 0
        while queue:
            current = queue.pop()
            visited += 1
            for consumer in adjacency.get(current, ()):
                indegree[consumer] -= 1
                if indegree[consumer] == 0:
                    queue.append(consumer)
        if visited == len(dependencies):
            return set()
        remaining = {pid for pid in dependencies if indegree[pid] > 0}
        return remaining

    # ── apply ────────────────────────────────────────────────────────────

    def apply(self, preset_id: str) -> WorkbenchApplyResult:
        holder = self._acquire_apply(preset_id)
        try:
            return self._apply_locked(preset_id, holder)
        finally:
            self._release_apply(holder)

    def _acquire_apply(self, preset_id: str) -> dict[str, Any]:
        if not self._apply_lock.acquire(blocking=False):
            with self._holder_lock:
                holder = dict(self._holder or {})
            raise PluginWriteBusyError(
                "another workbench apply is already in progress",
                details={
                    "scope": "workbench",
                    "operation": "apply",
                    "preset_id": preset_id,
                    "holder": holder,
                },
            )
        holder = {
            "scope": "workbench",
            "operation": "apply",
            "preset_id": preset_id,
            "started_at": utc_now_iso(),
        }
        with self._holder_lock:
            self._holder = holder
        return holder

    def _release_apply(self, holder: dict[str, Any]) -> None:
        with self._holder_lock:
            if self._holder is holder:
                self._holder = None
        self._apply_lock.release()

    def _apply_locked(
        self, preset_id: str, holder: dict[str, Any]
    ) -> WorkbenchApplyResult:
        path = self._preset_path(preset_id)
        if path is None or not path.is_file():
            raise UnknownEntityError(
                f"unknown workbench preset: {preset_id!r}",
                details={"id": preset_id, "code": "unknown_workbench"},
            )
        loaded = self._load_manifest(path, preset_id)
        issues = [issue.model_copy(deep=True) for issue in loaded.issues]
        manifest = loaded.manifest
        if manifest is not None:
            issues.extend(self._validate_manifest(manifest))
        if manifest is None or issues:
            return self._preflight_failure(preset_id, issues)

        snapshot = self._snapshot(manifest)
        forward = _Forward()
        new_overrides = self._desired_overrides(manifest)
        previous_webui = snapshot.webui_winner
        try:
            self._execute(manifest, snapshot, forward, new_overrides)
            self._final_verify(manifest)
            self._write_state_file(new_overrides)
            self._state_issue = None
        except PluginWriteBusyError as exc:
            rollback = self._rollback_safely(snapshot, forward, new_overrides)
            self._annotate_error(exc, rollback, forward)
            raise
        except ConfigConflictError as exc:
            rollback = self._rollback_safely(snapshot, forward, new_overrides)
            self._annotate_error(exc, rollback, forward)
            raise
        except _ApplyFailure as exc:
            rollback = self._rollback_safely(snapshot, forward, new_overrides)
            extra = dict(exc.details)
            return self._failure_result(
                preset_id,
                WorkbenchError(code=exc.code, message=exc.message, details=extra),
                rollback,
                forward,
                previous_webui,
            )
        except TrellisError as exc:
            rollback = self._rollback_safely(snapshot, forward, new_overrides)
            return self._failure_result(
                preset_id,
                WorkbenchError(
                    code=exc.code,
                    message=str(exc),
                    details=dict(exc.details),
                ),
                rollback,
                forward,
                previous_webui,
            )
        except Exception as exc:
            logger.exception("workbench apply failed id=%s", preset_id)
            rollback = self._rollback_safely(snapshot, forward, new_overrides)
            return self._failure_result(
                preset_id,
                WorkbenchError(
                    code="workbench_apply_failed",
                    message=f"{type(exc).__name__}: {exc}",
                    details={},
                ),
                rollback,
                forward,
                previous_webui,
            )

        reload_required, reasons = self._reload_requirement(previous_webui)
        return WorkbenchApplyResult(
            id=preset_id,
            applied=True,
            success=True,
            error=None,
            rollback=WorkbenchRollbackResult(attempted=False, complete=True, errors=[]),
            changes=forward.changes,
            warnings=[],
            reload_required=reload_required,
            reload_reasons=reasons,
        )

    def _preflight_failure(
        self, preset_id: str, issues: list[WorkbenchIssue]
    ) -> WorkbenchApplyResult:
        first = issues[0] if issues else None
        message = (
            f"workbench {preset_id!r} is not applyable: "
            + (first.message if first is not None else "invalid manifest")
        )
        return WorkbenchApplyResult(
            id=preset_id,
            applied=False,
            success=False,
            error=WorkbenchError(
                code="workbench_invalid",
                message=message,
                details={"issues": [issue.model_dump(mode="json") for issue in issues]},
            ),
            rollback=WorkbenchRollbackResult(attempted=False, complete=True, errors=[]),
            changes=WorkbenchChanges(),
            warnings=[],
            reload_required=False,
            reload_reasons=[],
        )

    def _failure_result(
        self,
        preset_id: str,
        error: WorkbenchError,
        rollback: WorkbenchRollbackResult,
        forward: _Forward,
        previous_webui: str | None,
    ) -> WorkbenchApplyResult:
        reload_required, reasons = self._reload_requirement(previous_webui)
        return WorkbenchApplyResult(
            id=preset_id,
            applied=False,
            success=False,
            error=error,
            rollback=rollback,
            changes=forward.changes,
            warnings=[],
            reload_required=reload_required,
            reload_reasons=reasons,
        )

    @staticmethod
    def _annotate_error(
        exc: TrellisError,
        rollback: WorkbenchRollbackResult,
        forward: _Forward,
    ) -> None:
        details = dict(exc.details)
        details["rollback"] = rollback.model_dump(mode="json")
        details["changes"] = forward.changes.model_dump(mode="json")
        exc.details = details

    def _reload_requirement(
        self, previous_webui: str | None
    ) -> tuple[bool, list[str]]:
        current = self._winner("webui")
        if current != previous_webui:
            return True, ["webui_winner_changed"]
        return False, []

    # ── snapshot ─────────────────────────────────────────────────────────

    def _snapshot(self, manifest: _WorkbenchManifest) -> _Snapshot:
        config = self._config_service()
        known = list(self._loader.plugin_ids())
        enabled: dict[str, bool] = {}
        mounted: dict[str, bool] = {}
        configs: dict[str, dict[str, Any]] = {}
        revisions: dict[str, str] = {}
        inject_winners: dict[str, dict[str, str | None]] = {}
        for plugin_id in known:
            state = self._loader.state(plugin_id)
            enabled[plugin_id] = self._loader.enabled(plugin_id)
            mounted[plugin_id] = state in ("active", "overridden")
            if config is not None:
                with contextlib.suppress(TrellisError):
                    configs[plugin_id] = dict(config.raw_plugin(plugin_id))
                with contextlib.suppress(TrellisError):
                    revisions[plugin_id] = config.revision(plugin_id)
            meta = self._loader.meta(plugin_id)
            if meta is not None:
                inject_winners[plugin_id] = {
                    key: self._winner(key)
                    for key in meta.inject
                    if key not in RESERVED_SERVICE_KEYS
                }
        return _Snapshot(
            enabled=enabled,
            mounted=mounted,
            configs=configs,
            revisions=revisions,
            overrides=self._ctx.priority_overrides(),
            webui_winner=self._winner("webui"),
            inject_winners=inject_winners,
        )

    def _desired_overrides(self, manifest: _WorkbenchManifest) -> dict[str, int]:
        return {plugin_id: int(value) for plugin_id, value in manifest.plugins.priority.items()}

    # ── execution ────────────────────────────────────────────────────────

    def _execute(
        self,
        manifest: _WorkbenchManifest,
        snapshot: _Snapshot,
        forward: _Forward,
        new_overrides: dict[str, int],
    ) -> None:
        desired = self._desired_sets(manifest)
        old_overrides = snapshot.overrides
        # Any execution failure is followed by a best-effort rollback pass,
        # even if the first write failed before changing the persisted value
        # (a failed reload can still leave a plugin in ``failed``).
        forward.dirty = True
        if new_overrides != old_overrides:
            self._ctx.set_priority_overrides(new_overrides)
            forward.dirty = True
            for plugin_id in sorted(set(old_overrides) | set(new_overrides)):
                previous = old_overrides.get(plugin_id)
                current = new_overrides.get(plugin_id)
                if previous != current:
                    forward.changes.priority.append(
                        WorkbenchPriorityChange(
                            plugin_id=plugin_id, previous=previous, current=current
                        )
                    )

        desired_order = self._order_ids(desired)
        forward.activation_winners = {
            plugin_id: dict(winners)
            for plugin_id, winners in snapshot.inject_winners.items()
        }

        # Forward operations for desired plugins, in dependency order
        # (provider before consumer).
        for plugin_id in desired_order:
            self._apply_desired_plugin(plugin_id, manifest, snapshot, forward)

        # Disable every optional plugin that is not in the desired set, in
        # reverse dependency order (consumer before provider).
        target_disable = {
            plugin_id
            for plugin_id in self._loader.plugin_ids()
            if plugin_id not in desired
            and not self._loader.required(plugin_id)
            and (
                self._loader.state(plugin_id) != "disabled"
                or self._loader.enabled(plugin_id)
            )
        }
        for plugin_id in reversed(self._order_ids(target_disable)):
            result = self._manager.disable(plugin_id, expected_revision=self._toggle_revision())
            if not result.applied:
                raise self._change_failure(plugin_id, "disable", result)
            forward.changes.disabled.append(plugin_id)
            forward.dirty = True

        # Providers removed above can change which candidate a consumer sees.
        # Reload desired plugins whose injected-service winners differ from the
        # pre-apply baseline, so no consumer keeps a stale service reference.
        self._reload_changed_consumers(desired, snapshot, forward)

    def _apply_desired_plugin(
        self,
        plugin_id: str,
        manifest: _WorkbenchManifest,
        snapshot: _Snapshot,
        forward: _Forward,
    ) -> None:
        meta = self._loader.meta(plugin_id)
        if meta is None:
            raise _ApplyFailure(
                "plugin_unavailable",
                f"plugin {plugin_id!r} is unavailable",
                {"plugin_id": plugin_id},
            )
        config_value = manifest.plugins.config.get(plugin_id)
        has_config = plugin_id in manifest.plugins.config
        state = self._loader.state(plugin_id)
        mounted = state in ("active", "overridden")
        enabled = self._loader.enabled(plugin_id)
        priority_changed = snapshot.overrides.get(plugin_id) != self._ctx.priority_override(
            plugin_id
        )

        if has_config:
            if not enabled and not mounted:
                self._set_config(plugin_id, dict(config_value or {}), snapshot, forward)
                result = self._manager.enable(
                    plugin_id, expected_revision=self._toggle_revision()
                )
                if not result.applied:
                    raise self._change_failure(plugin_id, "enable", result)
                forward.changes.enabled.append(plugin_id)
                forward.dirty = True
                self._record_activation(plugin_id, forward)
                return
            self._set_config(plugin_id, dict(config_value or {}), snapshot, forward)
            state = self._loader.state(plugin_id)
            mounted = state in ("active", "overridden")
            if mounted:
                self._record_activation(plugin_id, forward)
                return
            if self._loader.enabled(plugin_id):
                result = self._manager.reload(plugin_id)
                if not result.applied:
                    raise self._change_failure(plugin_id, "reload", result)
                forward.changes.reloaded.append(plugin_id)
                forward.dirty = True
                self._record_activation(plugin_id, forward)
                return
            result = self._manager.enable(
                plugin_id, expected_revision=self._toggle_revision()
            )
            if not result.applied:
                raise self._change_failure(plugin_id, "enable", result)
            forward.changes.enabled.append(plugin_id)
            forward.dirty = True
            self._record_activation(plugin_id, forward)
            return

        if mounted:
            if priority_changed:
                result = self._manager.reload(plugin_id)
                if not result.applied:
                    raise self._change_failure(plugin_id, "reload", result)
                forward.changes.reloaded.append(plugin_id)
                forward.dirty = True
                self._record_activation(plugin_id, forward)
            return

        if enabled:
            result = self._manager.reload(plugin_id)
            if not result.applied:
                raise self._change_failure(plugin_id, "reload", result)
            forward.changes.reloaded.append(plugin_id)
            forward.dirty = True
            self._record_activation(plugin_id, forward)
            return

        result = self._manager.enable(plugin_id, expected_revision=self._toggle_revision())
        if not result.applied:
            raise self._change_failure(plugin_id, "enable", result)
        forward.changes.enabled.append(plugin_id)
        forward.dirty = True
        self._record_activation(plugin_id, forward)

    def _set_config(
        self,
        plugin_id: str,
        config_value: dict[str, Any],
        snapshot: _Snapshot,
        forward: _Forward,
    ) -> None:
        expected = snapshot.revisions.get(plugin_id)
        result = self._manager.set_config(
            plugin_id,
            config_value,
            expected_revision=expected,
        )
        if not result.applied:
            if result.restart_required:
                # The config was persisted but cannot be hot-applied.  Mark it
                # touched so rollback restores the previous value.
                config = self._config_service()
                if config is not None:
                    with contextlib.suppress(TrellisError):
                        forward.touched_configs[plugin_id] = config.revision(plugin_id)
                forward.dirty = True
                raise _ApplyFailure(
                    "restart_required",
                    f"plugin {plugin_id!r} requires a restart to apply the workbench config",
                    {
                        "plugin_id": plugin_id,
                        "warnings": list(result.warnings),
                    },
                )
            raise self._change_failure(plugin_id, "set_config", result)
        forward.changes.configured.append(plugin_id)
        forward.dirty = True
        config = self._config_service()
        if config is not None:
            with contextlib.suppress(TrellisError):
                forward.touched_configs[plugin_id] = config.revision(plugin_id)
        if self._loader.state(plugin_id) in ("active", "overridden"):
            self._record_activation(plugin_id, forward)

    def _record_activation(self, plugin_id: str, forward: _Forward) -> None:
        meta = self._loader.meta(plugin_id)
        if meta is None:
            return
        forward.activation_winners[plugin_id] = {
            key: self._winner(key)
            for key in meta.inject
            if key not in RESERVED_SERVICE_KEYS
        }

    def _reload_changed_consumers(
        self,
        desired: set[str],
        snapshot: _Snapshot,
        forward: _Forward,
    ) -> None:
        reload_needed: set[str] = set()
        for plugin_id in desired:
            meta = self._loader.meta(plugin_id)
            if meta is None:
                continue
            if self._loader.state(plugin_id) not in ("active", "overridden"):
                continue
            current = {
                key: self._winner(key)
                for key in meta.inject
                if key not in RESERVED_SERVICE_KEYS
            }
            baseline = forward.activation_winners.get(
                plugin_id, snapshot.inject_winners.get(plugin_id, {})
            )
            if current != baseline:
                reload_needed.add(plugin_id)
        for plugin_id in self._order_ids(reload_needed):
            if self._loader.state(plugin_id) not in ("active", "overridden"):
                continue
            result = self._manager.reload(plugin_id)
            if not result.applied:
                raise self._change_failure(plugin_id, "reload", result)
            forward.changes.reloaded.append(plugin_id)
            forward.dirty = True
            self._record_activation(plugin_id, forward)

    def _final_verify(self, manifest: _WorkbenchManifest) -> None:
        desired = self._desired_sets(manifest)
        required_services = list(manifest.services.required)
        deadline = time.monotonic() + self._settle_timeout
        while True:
            self._loader.refresh_waiting()
            issues, transient = self._verify_state(desired, required_services)
            if not issues:
                return
            now = time.monotonic()
            if not transient or now >= deadline:
                raise _ApplyFailure(
                    "workbench_apply_failed",
                    "workbench apply did not settle: "
                    + "; ".join(issue.message for issue in issues),
                    {"issues": [issue.model_dump(mode="json") for issue in issues]},
                )
            time.sleep(min(0.02, max(0.0, deadline - now)))

    def _verify_state(
        self, desired: set[str], required_services: list[str]
    ) -> tuple[list[WorkbenchIssue], bool]:
        issues: list[WorkbenchIssue] = []
        transient = False
        for plugin_id in sorted(desired):
            state = self._loader.state(plugin_id)
            if state in ("active", "overridden"):
                continue
            if state in ("applying", "reloading", "waiting"):
                transient = True
            issues.append(
                WorkbenchIssue(
                    code="plugin_not_active",
                    message=f"plugin {plugin_id!r} is {state} after apply",
                    details={
                        "plugin_id": plugin_id,
                        "state": state,
                        "error": self._loader.error(plugin_id),
                    },
                )
            )
        for plugin_id in sorted(self._loader.plugin_ids()):
            if plugin_id in desired or self._loader.required(plugin_id):
                continue
            state = self._loader.state(plugin_id)
            if state == "disabled":
                continue
            if state in ("applying", "reloading"):
                transient = True
            issues.append(
                WorkbenchIssue(
                    code="plugin_not_disabled",
                    message=(
                        f"optional plugin {plugin_id!r} is {state} but is not part "
                        "of the workbench"
                    ),
                    details={"plugin_id": plugin_id, "state": state},
                )
            )
        for service_key in required_services:
            if service_key in RESERVED_SERVICE_KEYS:
                if self._ctx.get(service_key) is None:
                    issues.append(
                        WorkbenchIssue(
                            code="service_unavailable",
                            message=f"required service {service_key!r} is unavailable",
                            details={
                                "service": service_key,
                                "required_by": ["services.required"],
                                "candidates": [],
                            },
                        )
                    )
                continue
            record = self._ctx.service_record(service_key)
            if record is None or record.winner is None:
                issues.append(
                    WorkbenchIssue(
                        code="service_unavailable",
                        message=f"required service {service_key!r} has no winner",
                        details={
                            "service": service_key,
                            "required_by": ["services.required"],
                            "candidates": [
                                candidate.plugin_id
                                for candidate in (record.candidates if record else [])
                            ],
                        },
                    )
                )
            elif record.winner not in desired:
                issues.append(
                    WorkbenchIssue(
                        code="service_winner_not_desired",
                        message=(
                            f"required service {service_key!r} is won by "
                            f"{record.winner!r}, which is not in the workbench"
                        ),
                        details={
                            "service": service_key,
                            "winner": record.winner,
                            "required_by": ["services.required"],
                        },
                    )
                )
        return issues, transient

    # ── rollback (best effort, reverse order, CAS-aware) ─────────────────

    def _rollback_safely(
        self,
        snapshot: _Snapshot,
        forward: _Forward,
        new_overrides: dict[str, int],
    ) -> WorkbenchRollbackResult:
        """Run rollback without ever losing the original apply error.

        Individual steps catch their own failures; this outer guard covers an
        unexpected exception raised while building the compensation plan.
        """
        try:
            return self._rollback(snapshot, forward, new_overrides)
        except Exception as exc:
            logger.exception("workbench rollback crashed")
            return WorkbenchRollbackResult(
                attempted=True,
                complete=False,
                errors=[
                    WorkbenchRollbackIssue(
                        step="rollback",
                        code="rollback_failed",
                        message=f"{type(exc).__name__}: {exc}",
                    )
                ],
            )

    def _rollback(
        self,
        snapshot: _Snapshot,
        forward: _Forward,
        new_overrides: dict[str, int],
    ) -> WorkbenchRollbackResult:
        if (
            not forward.dirty
            and not forward.touched_configs
            and not forward.changes.configured
        ):
            return WorkbenchRollbackResult(attempted=False, complete=True, errors=[])
        errors: list[WorkbenchRollbackIssue] = []
        reenabled: set[str] = set()
        config_restored: set[str] = set()

        # 1. Restore the effective priority table first, so re-enables and
        #    reloads below observe the previous values.
        if self._ctx.priority_overrides() != snapshot.overrides:
            try:
                self._ctx.set_priority_overrides(snapshot.overrides)
            except Exception as exc:
                errors.append(
                    WorkbenchRollbackIssue(
                        step="restore_priority",
                        code="priority_restore_failed",
                        message=f"{type(exc).__name__}: {exc}",
                    )
                )

        # 2. Restore touched plugin configs through the config service with a
        #    revision check, so a concurrent user edit is never overwritten.
        for plugin_id, after_revision in forward.touched_configs.items():
            config = self._config_service()
            if config is None:
                errors.append(
                    WorkbenchRollbackIssue(
                        step="restore_config",
                        plugin_id=plugin_id,
                        code="config_unavailable",
                        message="config service is not available",
                    )
                )
                continue
            try:
                current = config.revision(plugin_id)
            except TrellisError as exc:
                errors.append(
                    WorkbenchRollbackIssue(
                        step="restore_config",
                        plugin_id=plugin_id,
                        code=exc.code,
                        message=str(exc),
                    )
                )
                continue
            except Exception as exc:
                errors.append(
                    WorkbenchRollbackIssue(
                        step="restore_config",
                        plugin_id=plugin_id,
                        code="restore_config_failed",
                        message=f"{type(exc).__name__}: {exc}",
                    )
                )
                continue
            if current != after_revision:
                errors.append(
                    WorkbenchRollbackIssue(
                        step="restore_config",
                        plugin_id=plugin_id,
                        code="config_conflict",
                        message=(
                            "config changed after the workbench write; preserving the "
                            "newer value instead of overwriting it"
                        ),
                        details={
                            "plugin_id": plugin_id,
                            "expected_revision": after_revision,
                            "current_revision": current,
                        },
                    )
                )
                continue
            previous = snapshot.configs.get(plugin_id, {})
            try:
                if previous:
                    config.set_plugin(
                        plugin_id, dict(previous), expected_revision=current
                    )
                else:
                    config.reset_plugin(plugin_id, expected_revision=current)
            except ConfigConflictError as exc:
                errors.append(
                    WorkbenchRollbackIssue(
                        step="restore_config",
                        plugin_id=plugin_id,
                        code="config_conflict",
                        message=str(exc),
                        details=dict(exc.details),
                    )
                )
                continue
            except TrellisError as exc:
                errors.append(
                    WorkbenchRollbackIssue(
                        step="restore_config",
                        plugin_id=plugin_id,
                        code=exc.code,
                        message=str(exc),
                    )
                )
                continue
            except Exception as exc:
                errors.append(
                    WorkbenchRollbackIssue(
                        step="restore_config",
                        plugin_id=plugin_id,
                        code="restore_config_failed",
                        message=f"{type(exc).__name__}: {exc}",
                    )
                )
                continue
            config_restored.add(plugin_id)

        # 3. Restore enabled/disabled flags for plugins whose flag differs from
        #    the snapshot (re-enable providers first, re-disable consumers first).
        enabled_now = {
            plugin_id: self._loader.enabled(plugin_id)
            for plugin_id in self._loader.plugin_ids()
        }
        to_enable = {
            plugin_id
            for plugin_id, was_enabled in snapshot.enabled.items()
            if was_enabled and plugin_id in enabled_now and not enabled_now[plugin_id]
        }
        to_disable = {
            plugin_id
            for plugin_id, was_enabled in snapshot.enabled.items()
            if not was_enabled and plugin_id in enabled_now and enabled_now[plugin_id]
        }
        toggle_revision = self._disabled_revision()
        for plugin_id in self._order_ids(to_enable):
            result = self._rollback_toggle(plugin_id, True, toggle_revision, errors)
            if result is None:
                continue
            toggle_revision = self._disabled_revision()
            reenabled.add(plugin_id)
        for plugin_id in reversed(self._order_ids(to_disable)):
            result = self._rollback_toggle(plugin_id, False, toggle_revision, errors)
            if result is None:
                continue
            toggle_revision = self._disabled_revision()

        # 4. Reload plugins that remain mounted and whose restored config or
        #    priority differs from what is currently captured by the provider.
        reload_needed = set(config_restored) | {
            plugin_id
            for plugin_id in set(snapshot.overrides) | set(new_overrides)
            if snapshot.overrides.get(plugin_id) != new_overrides.get(plugin_id)
        }
        reload_needed |= {
            plugin_id
            for plugin_id, was_mounted in snapshot.mounted.items()
            if was_mounted
            and plugin_id in self._loader.plugin_ids()
            and self._loader.enabled(plugin_id)
            and self._loader.state(plugin_id) not in ("active", "overridden")
        }
        reload_needed -= reenabled
        for plugin_id in self._order_ids(reload_needed):
            if plugin_id not in self._loader.plugin_ids():
                continue
            state = self._loader.state(plugin_id)
            if state not in ("active", "overridden") and not (
                snapshot.mounted.get(plugin_id, False)
                and self._loader.enabled(plugin_id)
                and state != "disabled"
            ):
                continue
            try:
                result = self._manager.reload(plugin_id)
            except TrellisError as exc:
                errors.append(
                    WorkbenchRollbackIssue(
                        step="reload",
                        plugin_id=plugin_id,
                        code=exc.code,
                        message=str(exc),
                        details=dict(exc.details),
                    )
                )
                continue
            except Exception as exc:
                errors.append(
                    WorkbenchRollbackIssue(
                        step="reload",
                        plugin_id=plugin_id,
                        code="reload_failed",
                        message=f"{type(exc).__name__}: {exc}",
                    )
                )
                continue
            if not result.applied:
                errors.append(
                    WorkbenchRollbackIssue(
                        step="reload",
                        plugin_id=plugin_id,
                        code="reload_failed",
                        message=f"plugin {plugin_id!r} could not be reloaded during rollback",
                        details={"state": self._loader.state(plugin_id)},
                    )
                )

        # 5. Honest completion check: enabled flags and the priority table must
        #    match the snapshot.  Mounted-state drift from an original
        #    failed/waiting plugin is reported too instead of claiming success.
        for plugin_id, was_enabled in snapshot.enabled.items():
            if plugin_id not in self._loader.plugin_ids():
                continue
            if self._loader.enabled(plugin_id) != was_enabled:
                errors.append(
                    WorkbenchRollbackIssue(
                        step="verify",
                        plugin_id=plugin_id,
                        code="enabled_state_mismatch",
                        message=(
                            f"plugin {plugin_id!r} enabled flag is "
                            f"{self._loader.enabled(plugin_id)}, expected {was_enabled}"
                        ),
                    )
                )
            was_mounted = snapshot.mounted.get(plugin_id, False)
            now_mounted = self._loader.state(plugin_id) in ("active", "overridden")
            if was_mounted != now_mounted:
                errors.append(
                    WorkbenchRollbackIssue(
                        step="verify",
                        plugin_id=plugin_id,
                        code="mounted_state_mismatch",
                        message=(
                            f"plugin {plugin_id!r} mounted state is {now_mounted}, "
                            f"expected {was_mounted}"
                        ),
                    )
                )
        if self._ctx.priority_overrides() != snapshot.overrides:
            errors.append(
                WorkbenchRollbackIssue(
                    step="verify",
                    code="priority_state_mismatch",
                    message="priority override table was not fully restored",
                )
            )
        return WorkbenchRollbackResult(
            attempted=True,
            complete=not errors,
            errors=errors,
        )

    def _rollback_toggle(
        self,
        plugin_id: str,
        enabled: bool,
        expected_revision: str | None,
        errors: list[WorkbenchRollbackIssue],
    ) -> Any | None:
        try:
            result = (
                self._manager.enable(plugin_id, expected_revision=expected_revision)
                if enabled
                else self._manager.disable(plugin_id, expected_revision=expected_revision)
            )
        except ConfigConflictError as exc:
            errors.append(
                WorkbenchRollbackIssue(
                    step="restore_enabled",
                    plugin_id=plugin_id,
                    code="config_conflict",
                    message=str(exc),
                    details=dict(exc.details),
                )
            )
            return None
        except PluginWriteBusyError as exc:
            errors.append(
                WorkbenchRollbackIssue(
                    step="restore_enabled",
                    plugin_id=plugin_id,
                    code="plugin_write_busy",
                    message=str(exc),
                    details=dict(exc.details),
                )
            )
            return None
        except TrellisError as exc:
            errors.append(
                WorkbenchRollbackIssue(
                    step="restore_enabled",
                    plugin_id=plugin_id,
                    code=exc.code,
                    message=str(exc),
                )
            )
            return None
        except Exception as exc:
            errors.append(
                WorkbenchRollbackIssue(
                    step="restore_enabled",
                    plugin_id=plugin_id,
                    code="restore_failed",
                    message=f"{type(exc).__name__}: {exc}",
                )
            )
            return None
        if not result.applied:
            info = result.error
            errors.append(
                WorkbenchRollbackIssue(
                    step="restore_enabled",
                    plugin_id=plugin_id,
                    code=info.code if info is not None else "state_restore_failed",
                    message=(
                        info.message
                        if info is not None
                        else f"plugin {plugin_id!r} could not be restored"
                    ),
                )
            )
            return None
        return result

    # ── ordering / helpers ───────────────────────────────────────────────

    def _desired_sets(self, manifest: _WorkbenchManifest) -> set[str]:
        required = {
            plugin_id
            for plugin_id in self._loader.plugin_ids()
            if self._loader.required(plugin_id)
        }
        return set(manifest.plugins.enable) | required

    def _order_ids(self, ids: Iterable[str]) -> list[str]:
        """Topological order over ``ids`` using the loader's inject/provides rules.

        Edges go provider -> consumer.  Independent plugins are ordered by
        ``(-effective_priority, plugin_id)`` like ``Loader._order``.  Providers
        outside ``ids`` are assumed to be already active (no edge needed).
        """
        selected = {
            plugin_id for plugin_id in ids if self._loader.known(plugin_id)
        }
        by_id = {plugin_id: self._loader.meta(plugin_id) for plugin_id in selected}
        provides: dict[str, list[str]] = {}
        for plugin_id, meta in by_id.items():
            if meta is None:
                continue
            for key in meta.provides:
                provides.setdefault(key, []).append(plugin_id)
        dependencies: dict[str, set[str]] = {}
        for plugin_id, meta in by_id.items():
            if meta is None:
                continue
            resolved: set[str] = set()
            for key in meta.inject:
                if key in RESERVED_SERVICE_KEYS:
                    continue
                resolved.update(
                    pid
                    for pid in provides.get(key, ())
                    if pid != plugin_id and pid in selected
                )
            dependencies[plugin_id] = resolved
        adjacency: dict[str, list[str]] = {pid: [] for pid in dependencies}
        indegree: dict[str, int] = {pid: 0 for pid in dependencies}
        for consumer, producers in dependencies.items():
            for producer in producers:
                if producer not in adjacency:
                    continue
                adjacency[producer].append(consumer)
                indegree[consumer] += 1
        import heapq

        heap: list[tuple[int, str]] = []
        for plugin_id, degree in indegree.items():
            if degree == 0:
                meta = by_id[plugin_id]
                declared = meta.priority if meta is not None else 0
                heapq.heappush(
                    heap,
                    (
                        -self._ctx.effective_priority(plugin_id, declared),
                        plugin_id,
                    ),
                )
        ordered: list[str] = []
        while heap:
            _priority, plugin_id = heapq.heappop(heap)
            ordered.append(plugin_id)
            for consumer in adjacency.get(plugin_id, ()):
                indegree[consumer] -= 1
                if indegree[consumer] == 0:
                    meta = by_id[consumer]
                    declared = meta.priority if meta is not None else 0
                    heapq.heappush(
                        heap,
                        (
                            -self._ctx.effective_priority(consumer, declared),
                            consumer,
                        ),
                    )
        remaining = [plugin_id for plugin_id in selected if plugin_id not in ordered]
        if remaining:
            def _fallback_key(plugin_id: str) -> tuple[int, str]:
                meta = by_id.get(plugin_id)
                declared = meta.priority if meta is not None else 0
                return (
                    -self._ctx.effective_priority(plugin_id, declared),
                    plugin_id,
                )

            remaining.sort(key=_fallback_key)
            ordered.extend(remaining)
        return ordered

    def _winner(self, key: str) -> str | None:
        record = self._ctx.service_record(key)
        return record.winner if record is not None else None

    def _config_service(self) -> DefaultConfigService | None:
        service = self._ctx.get("config")
        if service is None:
            return None
        return cast(DefaultConfigService, service)

    def _toggle_revision(self) -> str | None:
        return self._disabled_revision()

    def _disabled_revision(self) -> str | None:
        config = self._config_service()
        if config is None:
            return None
        try:
            return config.disabled_revision()
        except TrellisError:
            return None

    def _change_failure(
        self, plugin_id: str, operation: str, result: Any
    ) -> _ApplyFailure:
        info = getattr(result, "error", None)
        if info is not None:
            details = {
                "plugin_id": plugin_id,
                "operation": operation,
                "plugin_error": {
                    "code": info.code,
                    "message": info.message,
                },
                "state": getattr(getattr(result, "state", None), "value", None),
            }
            return _ApplyFailure(info.code, info.message, details)
        return _ApplyFailure(
            "workbench_apply_failed",
            f"plugin {plugin_id!r} {operation} did not succeed",
            {
                "plugin_id": plugin_id,
                "operation": operation,
                "state": getattr(getattr(result, "state", None), "value", None),
            },
        )


def _unknown_plugin(plugin_id: str, field: str) -> WorkbenchIssue:
    return WorkbenchIssue(
        code="unknown_plugin",
        message=f"plugin {plugin_id!r} is not installed/discovered",
        details={"plugin_id": plugin_id, "field": field},
    )


def _priority_value_issue(plugin_id: str, priority: Any) -> WorkbenchIssue | None:
    if not isinstance(priority, int) or isinstance(priority, bool):
        return WorkbenchIssue(
            code="invalid_priority",
            message=f"plugins.priority.{plugin_id} must be an int",
            details={"plugin_id": plugin_id, "field": "plugins.priority", "value": repr(priority)},
        )
    if priority == KERNEL_PRIORITY:
        return WorkbenchIssue(
            code="invalid_priority",
            message=(
                f"plugins.priority.{plugin_id}: {KERNEL_PRIORITY} is reserved for the kernel"
            ),
            details={"plugin_id": plugin_id, "priority": priority, "reason": "kernel_reserved"},
        )
    if not PRIORITY_MIN <= priority <= PRIORITY_MAX:
        return WorkbenchIssue(
            code="invalid_priority",
            message=(
                f"plugins.priority.{plugin_id}: expected {PRIORITY_MIN}..{PRIORITY_MAX}, "
                f"got {priority}"
            ),
            details={
                "plugin_id": plugin_id,
                "priority": priority,
                "min": PRIORITY_MIN,
                "max": PRIORITY_MAX,
            },
        )
    return None


# ── HTTP presentation (thin; mounted by app next to the kernel routes) ───────


def mount_workbench_api(service: WorkbenchService, router: Any) -> Any:
    """Mount ``/api/workbenches`` on the kernel router and return a disposer."""
    from .http import error_response, json_response

    def _preset_id(request: Any) -> str:
        preset_id = str(request.path_params.get("id", ""))
        if not is_valid_plugin_id(preset_id):
            raise InvalidRequestError(
                "invalid workbench id",
                details={"field": "id", "value": preset_id},
            )
        return preset_id

    def handle_list(request: Any) -> Any:
        return json_response(service.list_presets().model_dump(mode="json"))

    def handle_get(request: Any) -> Any:
        preset_id = _preset_id(request)
        return json_response(service.get(preset_id).model_dump(mode="json"))

    def handle_apply(request: Any) -> Any:
        preset_id = _preset_id(request)
        body = request.json
        if body is not None:
            if not isinstance(body, Mapping):
                raise InvalidRequestError(
                    "apply body must be an empty object or omitted",
                    details={"field": "body"},
                )
            if body:
                raise InvalidRequestError(
                    "apply body accepts no fields",
                    details={"field": "body", "unknown": sorted(str(key) for key in body)},
                )
        try:
            result = service.apply(preset_id)
        except ConfigConflictError as exc:
            return error_response(exc.code, exc.message, 409, exc.details)
        return json_response(result.model_dump(mode="json"))

    disposers = [
        router.route("GET", "/api/workbenches", handle_list),
        router.route("GET", "/api/workbenches/{id}", handle_get),
        router.route("POST", "/api/workbenches/{id}/apply", handle_apply),
    ]

    def dispose() -> None:
        for disposer in reversed(disposers):
            try:
                disposer()
            except Exception:
                logger.exception("workbench api route removal failed")

    return dispose
