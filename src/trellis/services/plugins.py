"""``ctx.plugins`` — plugin inventory, enable/disable and override chains.

Contract: ``docs/ctx-contracts.md`` §3 and ``docs/plugin-api.md`` §7–§9.

The manager owns exactly one piece of state: the override chain's ``since`` /
``reason`` bookkeeping. Everything else (states, order, config) is read live from
the loader and ``ctx.config`` — there is no second copy of the truth.
"""

from __future__ import annotations

import builtins
import logging
import threading
from collections.abc import Callable, Mapping
from datetime import datetime, timezone
from enum import Enum
from typing import Any, Literal, Protocol, TypeVar, runtime_checkable

from pydantic import BaseModel, Field

from ..kernel.context import RESERVED_SERVICE_KEYS, Context, ServiceRecord
from ..kernel.errors import (
    ConfigInvalidError,
    IncompatibleError,
    PluginWriteBusyError,
    ServiceUnavailableError,
    TrellisError,
    UnknownEntityError,
)
from ..kernel.loader import Loader
from ..kernel.plugin import build_plugin_config, check_requires_launcher
from ..kernel.publication import PluginView, Publication
from .config import ConfigChange, ConfigConflictError, ConfigLayer

__all__ = [
    "ChangeResult",
    "CompatibilityReport",
    "DefaultPluginManager",
    "Diagnostic",
    "OverrideEntry",
    "PluginErrorInfo",
    "PluginManager",
    "PluginRecord",
    "PluginState",
    "ServicesSnapshot",
    "mount_plugin_api",
    "utc_now_iso",
]

logger = logging.getLogger("trellis.services.plugins")

R = TypeVar("R")

#: Admission deadline for every plugin write. Python cannot cancel a running
#: ``apply()``; this only bounds how long the *same* plugin waits before failing
#: with ``503 plugin_write_busy``. It never applies across plugins.
_WRITE_LOCK_TIMEOUT_S = 2.0


def utc_now_iso() -> str:
    """ISO-8601 UTC with a trailing ``Z`` (``ctx-contracts.md`` §0.5)."""
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


# ── models (ctx-contracts.md §3.1) ───────────────────────────────────────────


class PluginState(str, Enum):
    """The seven states exposed to the API.

    ``applying`` / ``reloading`` are real transient states while a lifecycle
    write executes; only genuinely mounted providers report ``active`` /
    ``overridden``.
    """

    ACTIVE = "active"
    OVERRIDDEN = "overridden"
    DISABLED = "disabled"
    FAILED = "failed"
    WAITING = "waiting"
    APPLYING = "applying"
    RELOADING = "reloading"


class Diagnostic(BaseModel):
    code: str
    level: Literal["info", "warning", "error"] = "warning"
    message: str
    details: dict[str, Any] = Field(default_factory=dict)


class PluginErrorInfo(BaseModel):
    code: str
    message: str
    traceback: str | None = None


OverrideReason = Literal[
    "initial",
    "higher_priority",
    "tie_first_loaded",
    "winner_disabled",
    "winner_failed",
]


class OverrideEntry(BaseModel):
    key: str
    plugin_id: str
    priority: int
    load_order: int
    state: Literal["active", "overridden"]
    overridden_by: str | None = None
    since: str
    reason: OverrideReason


class CompatibilityReport(BaseModel):
    plugin_id: str
    plugin_version: str
    launcher_version: str
    requires_launcher: str
    compatible: bool
    code: Literal["ok", "incompatible", "invalid_specifier"]
    reasons: list[str] = Field(default_factory=list)


class ChangeResult(BaseModel):
    plugin_id: str
    applied: bool
    state: PluginState
    restart_required: bool = False
    restart_reason: Literal["no_hot_reload", "field_restart_required", "code_changed"] | None = None
    saved_path: str | None = None
    warnings: list[str] = Field(default_factory=list)
    overrides: list[str] = Field(default_factory=list)
    error: PluginErrorInfo | None = None


class ServicesSnapshot(BaseModel):
    services: dict[str, ServiceRecord] = Field(default_factory=dict)


class PluginRecord(BaseModel):
    id: str
    name: str
    version: str
    description: str = ""
    author: str = ""
    #: Identity glyph (baseui 0.8.1): same-origin image path or builtin icon name.
    icon: str | None = None
    priority: int = 0
    provides: list[str] = Field(default_factory=list)
    inject: list[str] = Field(default_factory=list)
    platforms: list[str] = Field(default_factory=list)
    requires_launcher: str = ">=0.0.0"
    version_compatible: bool = True
    state: PluginState = PluginState.DISABLED
    enabled: bool = False
    required: bool = False
    source: Literal["builtin", "entry_point", "directory", "insert"] = "builtin"
    module: str = ""
    load_order: int = -1
    error: PluginErrorInfo | None = None
    overrides: list[str] = Field(default_factory=list)
    overridden_by: str | None = None
    overridden_keys: list[str] = Field(default_factory=list)
    winning_keys: list[str] = Field(default_factory=list)
    config: dict[str, Any] = Field(default_factory=dict)
    config_schema: dict[str, Any] = Field(default_factory=dict)
    config_layer: ConfigLayer = ConfigLayer.DEFAULTS
    config_revision: str = ""
    diagnostics: list[Diagnostic] = Field(default_factory=list)
    capabilities: list[str] = Field(default_factory=list)


@runtime_checkable
class PluginManager(Protocol):
    """``ctx.plugins`` contract (``ctx-contracts.md`` §3.2)."""

    launcher_version: str

    def list(self) -> builtins.list[PluginRecord]: ...

    def get(self, plugin_id: str) -> PluginRecord: ...

    def services(self) -> ServicesSnapshot: ...

    def enable(self, plugin_id: str) -> ChangeResult: ...

    def disable(self, plugin_id: str) -> ChangeResult: ...

    def set_config(self, plugin_id: str, config: Mapping[str, Any]) -> ChangeResult: ...

    def reload(self, plugin_id: str) -> ChangeResult: ...

    def check_compatibility(
        self, plugin_id: str, version: str | None = None
    ) -> CompatibilityReport: ...

    def counts(self) -> dict[str, int]: ...

    def override_chain(self, key: str) -> builtins.list[OverrideEntry]: ...

    def override_chains(self) -> dict[str, builtins.list[OverrideEntry]]: ...


_STATE_MAP: dict[str, PluginState] = {
    "active": PluginState.ACTIVE,
    "overridden": PluginState.OVERRIDDEN,
    "disabled": PluginState.DISABLED,
    "failed": PluginState.FAILED,
    "waiting": PluginState.WAITING,
    "applying": PluginState.APPLYING,
    "reloading": PluginState.RELOADING,
    "discovered": PluginState.WAITING,
}


# ── implementation ───────────────────────────────────────────────────────────


class DefaultPluginManager:
    """Live projection of the loader plus override-chain bookkeeping."""

    def __init__(
        self,
        ctx: Context,
        loader: Loader | None = None,
        *,
        launcher_version: str | None = None,
    ) -> None:
        self._ctx = ctx
        self._loader = loader if loader is not None else Loader(ctx)
        self.launcher_version = launcher_version or self._loader.launcher_version
        self._lock = threading.RLock()
        #: Override-chain projection only; **not** a write serialisation lock.
        #: Lifecycle admission lives on each plugin's execution lane.
        self._overrides: dict[str, dict[str, OverrideEntry]] = {}
        # The chain is kernel-derived state: update it synchronously inside the
        # service-election control transaction (no plugin code here).
        self._unsubscribe: Callable[[], None] | None = self._ctx.observe_control(
            "service/elect", self._on_election
        )
        self._seed()

    # ── wiring ───────────────────────────────────────────────────────────

    @property
    def loader(self) -> Loader:
        return self._loader

    @property
    def ctx(self) -> Context:
        return self._ctx

    def close(self) -> None:
        """Detach from the event bus (shutdown / tests)."""
        unsubscribe = getattr(self, "_unsubscribe", None)
        if callable(unsubscribe):
            unsubscribe()
        self._unsubscribe = None

    # ── read-only projection ─────────────────────────────────────────────

    def list(self) -> builtins.list[PluginRecord]:
        publication = self._ctx.publication
        views = sorted(
            publication.plugins.values(),
            key=lambda view: (view.load_order, view.entry.id),
        )
        return [
            self._build_record(view.entry.id, view=view, publication=publication)
            for view in views
        ]

    def get(self, plugin_id: str) -> PluginRecord:
        publication = self._ctx.publication
        view = publication.plugins.get(plugin_id)
        if view is None:
            self._require_known(plugin_id)
            raise UnknownEntityError(
                f"unknown plugin id: {plugin_id!r}",
                details={"plugin_id": plugin_id, "code": "unknown_plugin"},
            )
        return self._build_record(plugin_id, view=view, publication=publication)

    def services(self) -> ServicesSnapshot:
        publication = self._ctx.publication
        return ServicesSnapshot(
            services={
                key: view.record.model_copy(deep=True)
                for key, view in publication.services.items()
            }
        )

    def counts(self) -> dict[str, int]:
        publication = self._ctx.publication
        counts = {state.value: 0 for state in PluginState}
        for view in publication.plugins.values():
            state = self._state_of_view(view, publication)
            counts[state.value] = counts.get(state.value, 0) + 1
        return counts

    def diagnostics(self, plugin_id: str) -> builtins.list[Diagnostic]:
        items = self._ctx.diagnostics(plugin_id)
        return [
            Diagnostic(
                code=str(item.get("code", "diagnostic")),
                level=item.get("level", "warning"),
                message=str(item.get("message", "")),
                details=dict(item.get("details") or {}),
            )
            for item in items
        ]

    # ── mutations ────────────────────────────────────────────────────────

    def _run_write(
        self,
        plugin_id: str,
        operation: str,
        action: Callable[[], R],
    ) -> R:
        """Run one manager write on the **plugin's** execution lane.

        Admission is bounded by ``_WRITE_LOCK_TIMEOUT_S`` *before* enqueueing:
        a busy plugin fails fast and this request never executes later.  Once
        accepted, the command is not cancelled by a caller timeout.
        """
        try:
            return self._ctx.lanes.submit_lifecycle(
                plugin_id,
                action,
                operation=operation,
                timeout=_WRITE_LOCK_TIMEOUT_S,
            )
        except PluginWriteBusyError as exc:
            self._annotate_busy_holder(exc)
            raise

    def _annotate_busy_holder(self, exc: PluginWriteBusyError) -> None:
        """Add the holder's public state to a lane admission-timeout error.

        The holder identity/action/start time come from the lane snapshot; this
        only adds the same public state the plugin list/detail API reports, so
        a client can render ``applying`` / ``reloading`` without guessing.
        """
        holder = exc.details.get("holder")
        if not isinstance(holder, dict):
            return
        holder_id = holder.get("plugin_id")
        if isinstance(holder_id, str):
            holder["state"] = self._state_of(holder_id).value

    def enable(
        self, plugin_id: str, *, expected_revision: str | None = None
    ) -> ChangeResult:
        return self._toggle(plugin_id, enabled=True, expected_revision=expected_revision)

    def disable(
        self, plugin_id: str, *, expected_revision: str | None = None
    ) -> ChangeResult:
        return self._toggle(plugin_id, enabled=False, expected_revision=expected_revision)

    def toggle(
        self, plugin_id: str, enabled: bool, *, expected_revision: str | None = None
    ) -> ChangeResult:
        """Enable/disable one plugin, optionally guarded by a CAS revision.

        ``expected_revision`` is compared against ``config.disabled_revision()``
        inside the write lock; a stale value raises
        :class:`~trellis.services.config.ConfigConflictError` and the
        HTTP layer maps it to ``409 config_conflict``.

        Disabling the **only enabled provider of ``webui``** raises
        :class:`~trellis.kernel.errors.PluginRequiredError` (``409
        plugin_required``, baseui 0.8.1): it would remove every route the page
        needs and there is no way back through the UI.
        """
        self._require_known(plugin_id)
        return self._toggle(plugin_id, enabled=enabled, expected_revision=expected_revision)

    def _toggle(
        self,
        plugin_id: str,
        *,
        enabled: bool,
        expected_revision: str | None = None,
    ) -> ChangeResult:
        self._require_known(plugin_id)
        return self._run_write(
            plugin_id,
            "enable" if enabled else "disable",
            lambda: self._toggle_command(
                plugin_id, enabled=enabled, expected_revision=expected_revision
            ),
        )

    def _toggle_command(
        self,
        plugin_id: str,
        *,
        enabled: bool,
        expected_revision: str | None = None,
    ) -> ChangeResult:
        config = self._config()
        reservation: Callable[[], None] | None = None
        try:
            if not enabled:
                # Check + reserve in one short control transaction.  Two
                # concurrent disables can no longer both read two providers and
                # then remove both (RFC §4.3).
                reservation = self._ctx.reserve_ui_removal(plugin_id)
            warnings: list[str] = []
            previously_enabled = self._loader.enabled(plugin_id)
            try:
                change: ConfigChange = config.set_plugin_enabled(
                    plugin_id, enabled, expected_revision=expected_revision
                )
                warnings.extend(change.warnings)
                self._loader.set_disabled(plugin_id, not enabled)
                if enabled:
                    activated = self._loader.activate(plugin_id)
                    if not activated:
                        state = self._state_of(plugin_id)
                        if state in (PluginState.WAITING,):
                            warnings.append(
                                "plugin is waiting for: "
                                + ", ".join(self._loader.waiting_for(plugin_id))
                            )
                        elif state is PluginState.FAILED:
                            info = self._error_info(plugin_id)
                            # Transactional: undo the disabled flag and the config write.
                            self._restore_enabled(plugin_id, previously_enabled)
                            self._loader.deactivate(plugin_id)
                            return self._failure(plugin_id, info)
                else:
                    self._loader.deactivate(plugin_id)
                    if self._loader.required(plugin_id):
                        warnings.append("required plugin disabled")
            except ConfigConflictError:
                # CAS mismatch happened before any write: surface the conflict
                # instead of degrading it into ``applied=false`` + HTTP 200.
                raise
            except TrellisError as exc:
                self._restore_enabled(plugin_id, previously_enabled)
                return self._failure(plugin_id, _info_from_error(exc))

            overrides = self._affected_winners(plugin_id)
            state = self._state_of(plugin_id)
            logger.info(
                "plugins.toggle id=%s enabled=%s state=%s", plugin_id, enabled, state.value
            )
            return ChangeResult(
                plugin_id=plugin_id,
                applied=True,
                state=state,
                restart_required=False,
                restart_reason=None,
                saved_path=str(config.path_of(ConfigLayer.USER)),
                warnings=warnings,
                overrides=overrides,
                error=None,
            )
        finally:
            if reservation is not None:
                reservation()

    def set_config(
        self,
        plugin_id: str,
        config: Mapping[str, Any],
        *,
        expected_revision: str | None = None,
    ) -> ChangeResult:
        """Whole-replace a plugin config; validate, persist, then re-apply.

        The whole operation is one plugin-lane command.  Other plugins' config
        writes are serialised only by the configuration layer's own commit lock.
        """
        self._require_known(plugin_id)
        if not isinstance(config, Mapping):
            raise ConfigInvalidError(
                f"plugins.{plugin_id}: expected an object, got {type(config).__name__}",
                details={"plugin_id": plugin_id, "pointer": ""},
            )
        return self._run_write(
            plugin_id,
            "set_config",
            lambda: self._set_config_command(
                plugin_id, config, expected_revision=expected_revision
            ),
        )

    def _set_config_command(
        self,
        plugin_id: str,
        config: Mapping[str, Any],
        *,
        expected_revision: str | None = None,
    ) -> ChangeResult:
        service = self._config()
        model = service.config_model(plugin_id)
        # Validate before touching the filesystem (no writes on invalid input).
        if model is not None:
            build_plugin_config(model, config, plugin_id=plugin_id)
        snapshot = self._config_snapshot(plugin_id)

        change = service.set_plugin(
            plugin_id, config, expected_revision=expected_revision
        )
        warnings = list(change.warnings)
        if change.restart_required:
            logger.info("plugins.set_config id=%s restart_required", plugin_id)
            return ChangeResult(
                plugin_id=plugin_id,
                applied=False,
                state=self._state_of(plugin_id),
                restart_required=True,
                restart_reason="field_restart_required",
                saved_path=change.saved_path,
                warnings=warnings,
                overrides=[],
                error=None,
            )

        after_revision = service.revision(plugin_id)
        reloaded = self._loader.reload(plugin_id) if self._loader.known(plugin_id) else False
        if not reloaded:
            state = self._state_of(plugin_id)
            if state in (PluginState.DISABLED,):
                warnings.append("plugin is disabled; stored config takes effect when enabled")
            else:
                # Roll back only while the revision we wrote is still current:
                # a newer concurrent value must win (RFC §4.3).
                self._restore_config(
                    plugin_id, snapshot, expected_revision=after_revision
                )
                return self._failure(plugin_id, self._error_info(plugin_id))

        self._ctx.emit(
            "config/changed",
            {"plugin_id": plugin_id, "layer": "user", "restart_required": False},
        )
        overrides = self._affected_winners(plugin_id)
        logger.info("plugins.set_config id=%s applied", plugin_id)
        return ChangeResult(
            plugin_id=plugin_id,
            applied=True,
            state=self._state_of(plugin_id),
            restart_required=False,
            restart_reason=None,
            saved_path=change.saved_path,
            warnings=warnings,
            overrides=overrides,
            error=None,
        )

    def reload(self, plugin_id: str) -> ChangeResult:
        """Re-import and re-apply one plugin on its own execution lane."""
        self._require_known(plugin_id)
        return self._run_write(
            plugin_id,
            "reload",
            lambda: self._reload_command(plugin_id),
        )

    def _reload_command(self, plugin_id: str) -> ChangeResult:
        service = self._config()
        snapshot = self._config_snapshot(plugin_id)
        revision = service.revision(plugin_id)
        applied = self._loader.reload(plugin_id)
        if not applied:
            state = self._state_of(plugin_id)
            if state is PluginState.FAILED:
                self._restore_config(
                    plugin_id, snapshot, expected_revision=revision
                )
                return self._failure(plugin_id, self._error_info(plugin_id))
            return ChangeResult(
                plugin_id=plugin_id,
                applied=False,
                state=state,
                restart_required=False,
                restart_reason=None,
                saved_path=None,
                warnings=["plugin is not applied (disabled, waiting or failed)"],
                overrides=[],
                error=self._error_info(plugin_id),
            )
        return ChangeResult(
            plugin_id=plugin_id,
            applied=True,
            state=self._state_of(plugin_id),
            restart_required=False,
            restart_reason=None,
            saved_path=None,
            warnings=[],
            overrides=self._affected_winners(plugin_id),
            error=None,
        )

    def check_compatibility(
        self, plugin_id: str, version: str | None = None
    ) -> CompatibilityReport:
        self._require_known(plugin_id)
        meta = self._loader.meta(plugin_id)
        requires_launcher = meta.requires_launcher if meta is not None else ">=0.0.0"
        plugin_version = version or (meta.version if meta is not None else "0.0.0")
        compatible, code, reason = check_requires_launcher(
            requires_launcher, self.launcher_version
        )
        return CompatibilityReport(
            plugin_id=plugin_id,
            plugin_version=plugin_version,
            launcher_version=self.launcher_version,
            requires_launcher=requires_launcher,
            compatible=compatible,
            code=code,  # type: ignore[arg-type]
            reasons=[reason],
        )

    # ── override chain ───────────────────────────────────────────────────

    def override_chain(self, key: str) -> builtins.list[OverrideEntry]:
        with self._lock:
            chain = self._overrides.get(key, {})
            entries = [entry.model_copy(deep=True) for entry in chain.values()]
        entries.sort(key=lambda entry: (-entry.priority, entry.load_order, entry.plugin_id))
        return entries

    def override_chains(self) -> dict[str, builtins.list[OverrideEntry]]:
        with self._lock:
            keys = sorted(self._overrides)
        return {key: self.override_chain(key) for key in keys}

    def _seed(self) -> None:
        for key, record in self._ctx.elections().items():
            if key in RESERVED_SERVICE_KEYS:
                continue
            self._apply_election(key, record, initial=True)

    def _on_election(self, record: Any) -> None:
        if not isinstance(record, ServiceRecord):
            return
        if record.key in RESERVED_SERVICE_KEYS:
            # Kernel keys can never be overridden, so they have no override chain.
            return
        self._apply_election(record.key, record, initial=False)

    def _apply_election(
        self, key: str, record: ServiceRecord, *, initial: bool
    ) -> None:
        now = utc_now_iso()
        winner = record.winner
        winner_candidate = record.candidate(winner) if winner is not None else None
        with self._lock:
            chain = self._overrides.setdefault(key, {})
            previous_winner = next(
                (
                    entry.plugin_id
                    for entry in chain.values()
                    if entry.state == "active"
                ),
                None,
            )
            present: set[str] = set()
            for candidate in record.candidates:
                present.add(candidate.plugin_id)
                existing = chain.get(candidate.plugin_id)
                if (
                    existing is not None
                    and existing.state == candidate.state
                    and existing.priority == candidate.priority
                ):
                    chain[candidate.plugin_id] = existing.model_copy(
                        update={
                            "load_order": candidate.load_order,
                            "overridden_by": winner if candidate.state == "overridden" else None,
                        }
                    )
                    continue
                reason = self._reason_for(
                    candidate.plugin_id,
                    candidate.state,
                    candidate.priority,
                    winner,
                    winner_candidate.priority if winner_candidate is not None else None,
                    previous_winner,
                    existing,
                    initial=initial and existing is None,
                    chain=chain,
                )
                chain[candidate.plugin_id] = OverrideEntry(
                    key=key,
                    plugin_id=candidate.plugin_id,
                    priority=candidate.priority,
                    load_order=candidate.load_order,
                    state=candidate.state,
                    overridden_by=winner if candidate.state == "overridden" else None,
                    since=now,
                    reason=reason,
                )
            for plugin_id in [pid for pid in chain if pid not in present]:
                chain.pop(plugin_id, None)
            if not chain:
                self._overrides.pop(key, None)

    def _reason_for(
        self,
        plugin_id: str,
        state: str,
        priority: int,
        winner: str | None,
        winner_priority: int | None,
        previous_winner: str | None,
        existing: OverrideEntry | None,
        *,
        initial: bool,
        chain: Mapping[str, OverrideEntry],
    ) -> OverrideReason:
        if existing is not None and previous_winner == plugin_id and state == "active":
            return existing.reason
        if initial:
            return "initial"
        if state == "overridden":
            if winner is None or winner_priority is None:
                return "initial"
            if winner_priority > priority:
                return "higher_priority"
            if winner_priority == priority:
                return "tie_first_loaded"
            return "initial"
        if previous_winner is None or previous_winner == plugin_id:
            return existing.reason if existing is not None else "initial"
        removed = chain.get(previous_winner)
        previous_state = self._state_of(previous_winner)
        if previous_state is PluginState.DISABLED:
            return "winner_disabled"
        if previous_state is PluginState.FAILED:
            return "winner_failed"
        previous_priority = removed.priority if removed is not None else None
        if previous_priority is not None and priority > previous_priority:
            return "higher_priority"
        if previous_priority is not None and priority == previous_priority:
            return "tie_first_loaded"
        return "higher_priority"

    # ── record building ──────────────────────────────────────────────────

    def _build_record(
        self,
        plugin_id: str,
        *,
        view: PluginView | None = None,
        publication: Publication | None = None,
    ) -> PluginRecord:
        publication = publication or self._ctx.publication
        view = view or publication.plugins.get(plugin_id)
        if view is None:
            self._require_known(plugin_id)
            raise UnknownEntityError(
                f"unknown plugin id: {plugin_id!r}",
                details={"plugin_id": plugin_id, "code": "unknown_plugin"},
            )
        entry = view.entry
        meta = view.meta
        error = view.error
        provides = list(meta.provides) if meta is not None else []
        state = self._state_of_view(view, publication)
        winning_keys: list[str] = []
        overridden_keys: list[str] = []
        overridden_by: str | None = None
        overrides: list[str] = []
        for key in provides:
            service_view = publication.services.get(key)
            record = service_view.record if service_view is not None else None
            if record is None or record.winner is None:
                continue
            if record.winner == plugin_id:
                winning_keys.append(key)
                for candidate in record.candidates:
                    if candidate.plugin_id != plugin_id and candidate.plugin_id not in overrides:
                        overrides.append(candidate.plugin_id)
            else:
                overridden_keys.append(key)
                if overridden_by is None:
                    overridden_by = record.winner

        config_service = self._config_or_none()
        config: dict[str, Any] = {}
        config_schema: dict[str, Any] = {}
        config_layer = ConfigLayer.DEFAULTS
        config_revision = ""
        if config_service is not None:
            try:
                config = config_service.masked_plugin_config(plugin_id)
            except TrellisError as exc:
                logger.debug("masked config lookup failed id=%s: %s", plugin_id, exc)
                config = {}
            try:
                config_schema = config_service.schema(plugin_id)
            except TrellisError:
                config_schema = {}
            config_layer = config_service.layer_of(plugin_id)
            try:
                # Read-only content hash used as the ``expected_revision`` token
                # for writes (``http-api.md`` §4.1).
                config_revision = config_service.revision(plugin_id)
            except TrellisError as exc:
                logger.debug("config revision lookup failed id=%s: %s", plugin_id, exc)
                config_revision = ""

        capabilities = self._capabilities(plugin_id, winning_keys)
        version_compatible = True
        if meta is not None:
            version_compatible, _code, _reason = check_requires_launcher(
                meta.requires_launcher, self.launcher_version
            )

        return PluginRecord(
            id=plugin_id,
            name=meta.name if meta is not None else plugin_id,
            version=meta.version if meta is not None else "0.0.0",
            description=meta.description if meta is not None else "",
            author=meta.author if meta is not None else "",
            icon=meta.icon if meta is not None else None,
            priority=self._ctx.effective_priority(
                plugin_id, meta.priority if meta is not None else 0
            ),
            provides=provides,
            inject=list(meta.inject) if meta is not None else [],
            platforms=list(meta.platforms) if meta is not None else [],
            requires_launcher=meta.requires_launcher if meta is not None else ">=0.0.0",
            version_compatible=version_compatible,
            state=state,
            enabled=view.enabled,
            required=view.required,
            source=entry.source if entry is not None else "builtin",
            module=entry.module if entry is not None else "",
            load_order=view.load_order,
            error=PluginErrorInfo(**dict(error)) if error else None,
            overrides=overrides,
            overridden_by=overridden_by,
            overridden_keys=overridden_keys,
            winning_keys=winning_keys,
            config=config,
            config_schema=config_schema,
            config_layer=config_layer,
            config_revision=config_revision,
            diagnostics=self.diagnostics(plugin_id),
            capabilities=capabilities,
        )

    def _capabilities(self, plugin_id: str, winning_keys: builtins.list[str]) -> builtins.list[str]:
        if "webui" not in winning_keys:
            return []
        service = self._ctx.get("webui")
        raw = getattr(service, "capabilities", None)
        if raw is None:
            return []
        try:
            return sorted(str(item) for item in raw)
        except TypeError:  # pragma: no cover - defensive
            return []

    def _state_of(self, plugin_id: str) -> PluginState:
        # Lock-free: internal control observers call this while ControlLock is
        # held (the override-chain projection), so it must read the atomic
        # publication reference only.
        publication = self._ctx.publication
        view = publication.plugins.get(plugin_id)
        if view is None:
            return PluginState.WAITING
        return self._state_of_view(view, publication)

    def _state_of_view(self, view: PluginView, publication: Publication) -> PluginState:
        raw = self._loader.state_for_view(view, publication)
        return _STATE_MAP.get(raw, PluginState.WAITING)

    def _error_info(self, plugin_id: str) -> PluginErrorInfo | None:
        error = self._loader.error(plugin_id)
        return PluginErrorInfo(**error) if error else None

    # ── helpers ──────────────────────────────────────────────────────────

    def _require_known(self, plugin_id: str) -> None:
        if not self._loader.known(plugin_id):
            raise UnknownEntityError(
                f"unknown plugin id: {plugin_id!r}",
                details={"plugin_id": plugin_id, "code": "unknown_plugin"},
            )

    def _config(self) -> Any:
        service = self._ctx.get("config")
        if service is None:
            raise ServiceUnavailableError(
                "ctx.config is not available", details={"key": "config"}
            )
        return service

    def _config_or_none(self) -> Any | None:
        return self._ctx.get("config")

    def _config_snapshot(self, plugin_id: str) -> dict[str, Any]:
        service = self._config_or_none()
        if service is None:
            return {}
        try:
            return dict(service.raw_plugin(plugin_id))
        except TrellisError:  # pragma: no cover - defensive
            return {}

    def _restore_config(
        self,
        plugin_id: str,
        snapshot: Mapping[str, Any],
        *,
        expected_revision: str | None = None,
    ) -> None:
        service = self._config_or_none()
        if service is None:
            return
        try:
            if snapshot:
                service.set_plugin(
                    plugin_id,
                    dict(snapshot),
                    expected_revision=expected_revision,
                )
            else:
                service.reset_plugin(plugin_id, expected_revision=expected_revision)
        except ConfigConflictError:
            logger.warning(
                "config rollback skipped id=%s: a newer value is current", plugin_id
            )
        except TrellisError:  # pragma: no cover - rollback is best effort
            logger.exception("config rollback failed id=%s", plugin_id)

    def _restore_enabled(self, plugin_id: str, enabled: bool) -> None:
        service = self._config_or_none()
        if service is None:
            return
        try:
            service.set_plugin_enabled(plugin_id, enabled)
            self._loader.set_disabled(plugin_id, not enabled)
        except TrellisError:  # pragma: no cover - rollback is best effort
            logger.exception("enabled rollback failed id=%s", plugin_id)

    def _affected_winners(self, plugin_id: str) -> builtins.list[str]:
        """Winners of every key this plugin participates in, excluding itself."""
        publication = self._ctx.publication
        view = publication.plugins.get(plugin_id)
        meta = view.meta if view is not None else None
        keys: set[str] = set(meta.provides) if meta is not None else set()
        for key, candidate_view in publication.services.items():
            record = candidate_view.record
            for candidate in record.candidates:
                if candidate.plugin_id == plugin_id:
                    keys.add(key)
                    break
        winners: list[str] = []
        for key in sorted(keys):
            service_view = publication.services.get(key)
            service_record = service_view.record if service_view is not None else None
            if service_record is None or service_record.winner is None:
                continue
            if service_record.winner not in winners:
                winners.append(service_record.winner)
        return winners

    def _failure(self, plugin_id: str, error: PluginErrorInfo | None) -> ChangeResult:
        return ChangeResult(
            plugin_id=plugin_id,
            applied=False,
            state=self._state_of(plugin_id),
            restart_required=False,
            restart_reason=None,
            saved_path=None,
            warnings=[],
            overrides=[],
            error=error,
        )


def _info_from_error(exc: TrellisError) -> PluginErrorInfo:
    return PluginErrorInfo(code=exc.code, message=str(exc), traceback=None)


# ── HTTP admin routes (http-api.md §4) ───────────────────────────────────────


def mount_plugin_api(ctx: Context, router: Any) -> Any:
    """Mount ``/api/plugins*`` on ``router`` (kernel/admin surface).

    Returns a combined disposer. The handlers are thin: they validate the request
    shape, delegate to ``ctx.plugins`` and let the HTTP layer map ``TrellisError``
    onto the documented status codes.
    """
    from ..kernel.errors import InvalidRequestError
    from .http import error_response, json_response

    def _manager() -> Any:
        return ctx.require("plugins")

    def _payload(request: Any) -> Any:
        return request.json

    def _expected_revision(body: Mapping[str, Any]) -> str | None:
        """Optional CAS token shared by the toggle and config PUT bodies."""
        expected = body.get("expected_revision")
        if expected is None:
            return None
        if not isinstance(expected, str):
            raise InvalidRequestError(
                "'expected_revision' must be a string",
                details={"field": "expected_revision"},
            )
        return expected

    def handle_list(request: Any) -> Any:
        manager = _manager()
        plugins = manager.list()
        disabled_revision = ""
        config_service = ctx.get("config")
        if config_service is not None:
            try:
                disabled_revision = config_service.disabled_revision()
            except TrellisError:
                disabled_revision = ""
        return json_response(
            {
                "launcher_version": manager.launcher_version,
                "plugins": [record.model_dump(mode="json") for record in plugins],
                "services": {
                    key: record.model_dump(mode="json")
                    for key, record in manager.services().services.items()
                },
                "counts": manager.counts(),
                "disabled_revision": disabled_revision,
            }
        )

    def handle_get(request: Any) -> Any:
        plugin_id = request.path_params.get("id", "")
        record = _manager().get(plugin_id)
        return json_response(record.model_dump(mode="json"))

    def handle_toggle(request: Any) -> Any:
        body = _payload(request)
        if not isinstance(body, Mapping) or "enabled" not in body:
            raise InvalidRequestError(
                "body must be {\"enabled\": true|false}",
                details={"field": "enabled"},
            )
        enabled = body["enabled"]
        if not isinstance(enabled, bool):
            raise InvalidRequestError(
                "'enabled' must be a boolean", details={"field": "enabled"}
            )
        expected_revision = _expected_revision(body)
        manager = _manager()
        plugin_id = request.path_params.get("id", "")
        try:
            result = manager.toggle(plugin_id, enabled, expected_revision=expected_revision)
        except ConfigConflictError as exc:
            return error_response(exc.code, exc.message, 409, exc.details)
        return json_response(result.model_dump(mode="json"))

    def handle_config(request: Any) -> Any:
        body = _payload(request)
        if not isinstance(body, Mapping) or "config" not in body:
            raise InvalidRequestError(
                "body must be {\"config\": {...}}", details={"field": "config"}
            )
        config = body["config"]
        if not isinstance(config, Mapping):
            raise InvalidRequestError(
                "'config' must be an object", details={"field": "config"}
            )
        expected_revision = _expected_revision(body)
        manager = _manager()
        plugin_id = request.path_params.get("id", "")
        record = manager.get(plugin_id)
        if not record.version_compatible:
            raise IncompatibleError(
                f"plugin {plugin_id!r} requires launcher {record.requires_launcher}, "
                f"this build is {manager.launcher_version}",
                details={
                    "plugin_id": plugin_id,
                    "requires_launcher": record.requires_launcher,
                    "launcher_version": manager.launcher_version,
                },
            )
        try:
            result = manager.set_config(
                plugin_id, config, expected_revision=expected_revision
            )
        except ConfigConflictError as exc:
            return error_response(exc.code, exc.message, 409, exc.details)
        return json_response(result.model_dump(mode="json"))

    disposers = [
        router.route("GET", "/api/plugins", handle_list),
        router.route("GET", "/api/plugins/{id}", handle_get),
        router.route("POST", "/api/plugins/{id}/toggle", handle_toggle),
        router.route("PUT", "/api/plugins/{id}/config", handle_config),
    ]

    def dispose() -> None:
        for disposer in reversed(disposers):
            try:
                disposer()
            except Exception:
                logger.exception("plugin api route removal failed")

    return dispose
