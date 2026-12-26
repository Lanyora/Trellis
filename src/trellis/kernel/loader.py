"""Plugin discovery, gating, dependency ordering and lifecycle.

Contracts: ``docs/architecture.md`` §3.4/§10, ``docs/plugin-api.md`` §5–§6.

The loader is the *only* place that mounts plugins. It never caches service
truth: the mounted/unmounted fact plus the election records in
:class:`~trellis.kernel.context.Context` are the single source, and
``ctx.plugins`` projects them read-only.

Directory plugins (``<workspace>/plugins/<dir>/``) may be either a single ``.py`` file
or a standard Python package: ``__init__.py`` (or a ``plugin.yml`` ``entry``) is
imported under a private per-directory package name so ``from .helper import x``
works without colliding across plugins. A sibling ``assets/`` directory is
published at ``/plugin-assets/<plugin_id>/…``.

States used internally (``discovered`` is internal; ``applying`` / ``reloading``
are public transient states):
``discovered`` → ``waiting`` / ``applying`` / ``reloading`` → ``active`` /
``overridden`` / ``disabled`` / ``failed``.
"""

from __future__ import annotations

import contextlib
import hashlib
import heapq
import importlib
import importlib.util
import itertools
import logging
import re
import sys
import threading
import traceback
import types
from collections.abc import Callable, Iterable, Mapping, Sequence
from concurrent.futures import TimeoutError as FuturesTimeoutError
from dataclasses import dataclass, field
from functools import partial
from pathlib import Path
from types import MappingProxyType, ModuleType
from typing import Any, Literal, TypeVar

import yaml
from pydantic import BaseModel

from .context import RESERVED_SERVICE_KEYS, Context
from .effect import Disposer, DisposeReport, EffectStack
from .errors import (
    ConfigInvalidError,
    IncompatibleError,
    PluginApplyError,
    PluginError,
    PluginImportError,
    PluginMetaError,
    PluginWriteBusyError,
    TrellisError,
)
from .lanes import DEFAULT_ADMISSION_TIMEOUT_S
from .plugin import (
    PluginDefinition,
    PluginMeta,
    build_plugin_config,
    check_requires_launcher,
    matches_platform,
    resolve_plugin_definition,
    validate_plugin_id,
)
from .publication import PluginView

__all__ = [
    "DEFAULT_REQUIRED_IDS",
    "PLUGIN_ASSETS_DIRNAME",
    "PLUGIN_MANIFEST_FILENAME",
    "PLUGIN_MANIFEST_KEYS",
    "LoadSummary",
    "Loader",
    "PluginEntry",
    "PluginSource",
    "read_plugin_manifest",
]

logger = logging.getLogger("trellis.kernel.loader")

R = TypeVar("R")

PluginSource = Literal["builtin", "entry_point", "directory", "insert"]

#: Optional manifest of a standard directory plugin (``<workspace>/plugins/<dir>/plugin.yml``).
PLUGIN_MANIFEST_FILENAME = "plugin.yml"

#: Keys accepted in ``plugin.yml``. Behavioural fields (``provides`` / ``inject`` /
#: ``priority`` / ``platforms`` / ``requires_launcher``) must live in ``PLUGIN``:
#: one source of truth for the election and the dependency graph.
PLUGIN_MANIFEST_KEYS: frozenset[str] = frozenset(
    {"id", "entry", "name", "version", "description", "author"}
)

#: Manifest keys that may override the module's descriptive metadata.
_MANIFEST_META_KEYS: tuple[str, ...] = ("name", "version", "description", "author")

#: Static assets of a directory plugin, published under ``/plugin-assets/<id>/``.
PLUGIN_ASSETS_DIRNAME = "assets"

#: Default entry of a directory plugin.
_DEFAULT_ENTRY = "__init__.py"


#: Ids the base itself ships as ``required`` (``architecture.md`` §10). ``tray``
#: and ``shell`` are optional, as is every third-party plugin.
#:
#: A plugin that lives in another distribution declares its own requiredness
#: through ``plugins.<id>.required: true``; hard-coding foreign ids here meant
#: the base silently stopped treating them as required the moment that package
#: renamed one.
DEFAULT_REQUIRED_IDS: frozenset[str] = frozenset({"baseui", "core.themes"})

#: ``trellis.plugins`` is the entry-point group for third-party dists.
ENTRY_POINT_GROUP = "trellis.plugins"


@dataclass(frozen=True, slots=True)
class PluginEntry:
    """One discovered plugin (never mutated after discovery)."""

    id: str
    module: str
    config: dict[str, Any] = field(default_factory=dict)
    group: str | None = None
    disabled: bool = False
    source: PluginSource = "builtin"


@dataclass
class _Runtime:
    """Mutable lifecycle state of one entry (the loader's only state)."""

    entry: PluginEntry
    meta: PluginMeta | None = None
    config_model: type[BaseModel] | None = None
    apply_fn: Any = None
    form: str | None = None
    module: ModuleType | None = None
    state: str = "discovered"
    error: dict[str, Any] | None = None
    load_order: int = -1
    stack: EffectStack | None = None
    return_disposer: Disposer | None = None
    waiting_for: tuple[str, ...] = ()
    module_mtime: float | None = None
    generation: int = 0

    @property
    def plugin_id(self) -> str:
        return self.entry.id


@dataclass
class LoadSummary:
    """Outcome of :meth:`Loader.apply_all` (diagnostics, not API)."""

    order: list[str] = field(default_factory=list)
    states: dict[str, str] = field(default_factory=dict)
    reports: list[DisposeReport] = field(default_factory=list)


@dataclass
class _DefinitionSnapshot:
    """The imported definition of a plugin, kept for a failed upgrade rollback."""

    meta: PluginMeta | None
    config_model: type[BaseModel] | None
    apply_fn: Any
    module: ModuleType | None
    module_mtime: float | None

    @classmethod
    def of(cls, runtime: _Runtime) -> _DefinitionSnapshot:
        return cls(
            meta=runtime.meta,
            config_model=runtime.config_model,
            apply_fn=runtime.apply_fn,
            module=runtime.module,
            module_mtime=runtime.module_mtime,
        )

    def restore(self, runtime: _Runtime) -> None:
        runtime.meta = self.meta
        runtime.config_model = self.config_model
        runtime.apply_fn = self.apply_fn
        runtime.module = self.module
        runtime.module_mtime = self.module_mtime


class Loader:
    """Discovers plugin entries, then mounts them in dependency order."""

    def __init__(
        self,
        ctx: Context,
        *,
        launcher_version: str | None = None,
        builtin_modules: Sequence[str] | None = None,
        entry_points: Iterable[tuple[str, str]] | None = None,
        plugin_dir: Path | str | None = None,
        required_ids: Iterable[str] | None = None,
    ) -> None:
        self._ctx = ctx
        self._launcher_version = launcher_version or ctx.launcher_version
        self._builtin_modules = tuple(builtin_modules) if builtin_modules is not None else None
        self._entry_points = tuple(entry_points) if entry_points is not None else None
        self._plugin_dir = Path(plugin_dir) if plugin_dir is not None else None
        self._required_ids = (
            frozenset(required_ids) if required_ids is not None else DEFAULT_REQUIRED_IDS
        )
        self._runtime: dict[str, _Runtime] = {}
        self._entries: list[PluginEntry] = []
        self._disabled: set[str] = set()
        self._discovery_errors: dict[str, dict[str, Any]] = {}
        self._waiting_lock = threading.Lock()
        self._waiting_running = False

    # ── introspection ────────────────────────────────────────────────────

    @property
    def ctx(self) -> Context:
        return self._ctx

    @property
    def launcher_version(self) -> str:
        return self._launcher_version

    def entries(self) -> list[PluginEntry]:
        """Discovered entries in load order (from one publication snapshot)."""
        publication = self._ctx.publication
        views = sorted(
            publication.plugins.values(),
            key=lambda view: (
                view.load_order if view.load_order >= 0 else 10**9,
                view.entry.id,
            ),
        )
        return [view.entry for view in views]

    def entry(self, plugin_id: str) -> PluginEntry | None:
        view = self._ctx.publication.plugins.get(plugin_id)
        return view.entry if view is not None else None

    def known(self, plugin_id: str) -> bool:
        return plugin_id in self._ctx.publication.plugins

    def meta(self, plugin_id: str) -> PluginMeta | None:
        view = self._ctx.publication.plugins.get(plugin_id)
        return view.meta if view is not None else None

    def config_model(self, plugin_id: str) -> type[BaseModel] | None:
        with self._ctx.control_lock:
            runtime = self._runtime.get(plugin_id)
            return runtime.config_model if runtime is not None else None

    def error(self, plugin_id: str) -> dict[str, Any] | None:
        view = self._ctx.publication.plugins.get(plugin_id)
        return dict(view.error) if view is not None and view.error else None

    def load_order(self, plugin_id: str) -> int:
        view = self._ctx.publication.plugins.get(plugin_id)
        return view.load_order if view is not None else -1

    def required(self, plugin_id: str) -> bool:
        """Required plugin (``architecture.md`` §10)."""
        view = self._ctx.publication.plugins.get(plugin_id)
        if view is not None:
            return view.required
        return plugin_id in self._required_ids

    def enabled(self, plugin_id: str) -> bool:
        view = self._ctx.publication.plugins.get(plugin_id)
        return view.enabled if view is not None else False

    def waiting_for(self, plugin_id: str) -> tuple[str, ...]:
        view = self._ctx.publication.plugins.get(plugin_id)
        return view.waiting_for if view is not None else ()

    def is_mounted(self, plugin_id: str) -> bool:
        view = self._ctx.publication.plugins.get(plugin_id)
        return view is not None and view.state in ("active", "overridden")

    def state(self, plugin_id: str) -> str:
        """Live state: mounted plugins report per-key election facts."""
        publication = self._ctx.publication
        view = publication.plugins.get(plugin_id)
        if view is None:
            return "disabled"
        return self.state_for_view(view, publication)

    def state_for_view(self, view: PluginView, publication: Any) -> str:
        """Derive ``active``/``overridden`` without taking any lock."""
        if view.state in ("active", "overridden"):
            meta = view.meta
            if meta is None or not meta.provides:
                return "active"
            for key in meta.provides:
                service = publication.services.get(key)
                if service is None or service.record.winner is None:
                    continue
                if service.record.winner != view.entry.id:
                    return "overridden"
            return "active"
        return view.state

    def plugin_ids(self) -> list[str]:
        return [entry.id for entry in self.entries()]

    def summary(self) -> LoadSummary:
        publication = self._ctx.publication
        states = {
            plugin_id: self.state_for_view(view, publication)
            for plugin_id, view in publication.plugins.items()
        }
        order = [
            view.entry.id
            for view in sorted(
                publication.plugins.values(),
                key=lambda item: item.load_order,
            )
            if view.state in ("active", "overridden")
        ]
        return LoadSummary(order=order, states=states)

    # ── publication maintenance ──────────────────────────────────────────

    def _view_for(self, runtime: _Runtime) -> PluginView:
        error = (
            MappingProxyType(dict(runtime.error))
            if runtime.error is not None
            else None
        )
        return PluginView(
            entry=runtime.entry,
            meta=runtime.meta,
            state=runtime.state,
            error=error,
            load_order=runtime.load_order,
            waiting_for=tuple(runtime.waiting_for),
            generation=runtime.generation,
            enabled=self._enabled_for(runtime),
            required=self._required_for(runtime.entry.id),
        )

    def _publish(self, runtime: _Runtime) -> None:
        view = self._view_for(runtime)
        self._ctx.set_plugin_view(runtime.entry.id, view)

    def _publish_runtimes(self, runtimes: Iterable[_Runtime]) -> None:
        views = {runtime.entry.id: self._view_for(runtime) for runtime in runtimes}
        with self._ctx.control_lock:
            existing = dict(self._ctx.publication.plugins)
            existing.update(views)
            self._ctx.set_plugin_views_locked(existing)

    def _publish_all(self) -> None:
        self._publish_runtimes(list(self._runtime.values()))

    def _enabled_for(self, runtime: _Runtime) -> bool:
        if runtime.entry.disabled:
            return False
        with self._ctx.control_lock:
            if runtime.entry.id in self._disabled:
                return False
        return not self._is_disabled(runtime.entry.id)

    def _required_for(self, plugin_id: str) -> bool:
        if plugin_id in self._required_ids:
            return True
        raw = self._config_for(plugin_id)
        return raw.get("required") is True

    # ── discovery ────────────────────────────────────────────────────────

    def discover(
        self,
        *,
        insert: Iterable[PluginEntry] | None = None,
        reset: bool = True,
    ) -> list[PluginEntry]:
        """Discover entries from the four sources (later overrides earlier)."""
        if reset:
            if any(
                runtime.state in ("active", "overridden") for runtime in self._runtime.values()
            ):
                self.dispose_all()
            with self._ctx.control_lock:
                self._runtime = {}
            self._discovery_errors = {}
        ordered: dict[str, PluginEntry] = {}

        for module_ref in self._builtin_refs():
            entry = self._entry_for_module(module_ref, source="builtin")
            ordered[entry.id] = entry
        for module_ref in self._entry_point_refs():
            entry = self._entry_for_module(module_ref, source="entry_point")
            ordered[entry.id] = entry
        for module_ref in self._directory_refs():
            entry = self._entry_for_module(module_ref, source="directory")
            ordered[entry.id] = entry
        for entry in insert if insert is not None else self._insert_entries():
            ordered[entry.id] = PluginEntry(
                id=entry.id,
                module=entry.module,
                config=dict(entry.config),
                group=entry.group,
                disabled=entry.disabled,
                source="insert",
            )

        self._entries = list(ordered.values())
        with self._ctx.control_lock:
            for entry in self._entries:
                runtime = _Runtime(entry=entry)
                error = self._discovery_errors.get(entry.id)
                if error is not None:
                    runtime.state = "failed"
                    runtime.error = error
                self._runtime[entry.id] = runtime
        self._publish_all()
        logger.debug(
            "loader.discover entries=%d ids=%s",
            len(self._entries),
            [entry.id for entry in self._entries],
        )
        return list(self._entries)

    def _builtin_refs(self) -> list[str]:
        if self._builtin_modules is not None:
            return list(self._builtin_modules)
        try:
            package = importlib.import_module("trellis.plugins")
        except Exception:
            logger.debug("builtin plugins package unavailable", exc_info=True)
            return []
        modules: list[str] = []
        package_path = getattr(package, "__path__", None)
        if not package_path:
            return []
        import pkgutil

        for module_info in pkgutil.iter_modules(package_path):
            if module_info.name.startswith("_"):
                continue
            modules.append(f"trellis.plugins.{module_info.name}")
        return modules

    def _entry_point_refs(self) -> list[str]:
        if self._entry_points is not None:
            return [value for _name, value in self._entry_points]
        try:
            from importlib import metadata
        except Exception:  # pragma: no cover - stdlib always present
            return []
        try:
            # ``requires-python >= 3.10``: ``EntryPoints.select`` is always available.
            selected = metadata.entry_points().select(group=ENTRY_POINT_GROUP)
            return [f"{item.module}:{item.attr}" if item.attr else item.value for item in selected]
        except Exception:
            logger.debug("entry point discovery failed", exc_info=True)
            return []

    def _directory_refs(self) -> list[str]:
        """``<workspace>/plugins`` entries: single ``.py``/``.pyz`` files *and* package dirs.

        A directory counts as a plugin when it has an ``__init__.py`` (standard
        package) or a ``plugin.yml`` manifest. Names starting with ``_``/``.`` and
        ``__pycache__`` are skipped, mirroring the builtin discovery rules.
        """
        directory = self._plugin_dir
        if directory is None:
            data_dir = self._ctx.data_dir
            directory = Path(data_dir) / "plugins"
        if not directory.is_dir():
            return []
        refs: list[str] = []
        for path in sorted(directory.iterdir()):
            name = path.name
            if name.startswith(("_", ".")) or name == "__pycache__":
                continue
            if path.is_file() and path.suffix in (".py", ".pyz"):
                refs.append(str(path))
                continue
            if path.is_dir() and (
                (path / _DEFAULT_ENTRY).is_file()
                or (path / PLUGIN_MANIFEST_FILENAME).is_file()
            ):
                refs.append(str(path))
        return refs

    def _insert_entries(self) -> list[PluginEntry]:
        config = self._ctx.get("config")
        if config is None:
            return []
        try:
            effective = config.effective()
        except Exception:
            logger.debug("insert discovery skipped: config unavailable", exc_info=True)
            return []
        entries: list[PluginEntry] = []
        for item in getattr(effective, "insert", ()) or ():
            entries.append(
                PluginEntry(
                    id=item.id,
                    module=item.module,
                    config=dict(getattr(item, "config", {}) or {}),
                    source="insert",
                )
            )
        return entries

    def _entry_for_module(self, module_ref: str, *, source: PluginSource) -> PluginEntry:
        try:
            module = self._import_module_ref(module_ref)
            definition = self._definition_with_manifest(resolve_plugin_definition(module), module_ref)
        except PluginMetaError as exc:
            plugin_id = self._fallback_entry_id(module_ref)
            self._discovery_errors[plugin_id] = _error_info(exc)
            return PluginEntry(id=plugin_id, module=module_ref, source=source)
        except Exception as exc:
            plugin_id = self._fallback_entry_id(module_ref)
            self._discovery_errors[plugin_id] = _error_info(
                PluginImportError(
                    f"plugin module {module_ref!r} could not be imported: "
                    f"{type(exc).__name__}: {exc}",
                    details={"module": module_ref},
                )
            )
            logger.debug("plugin import failed ref=%s", module_ref, exc_info=True)
            return PluginEntry(id=plugin_id, module=module_ref, source=source)
        entry = PluginEntry(
            id=definition.meta.id,
            module=module_ref,
            config=self._config_for(definition.meta.id),
            # A config-layer disable is a *gate fact* evaluated on every
            # publish/gate pass; it must not be baked into the immutable entry.
            # Otherwise a runtime enable could never clear a plugin that was
            # disabled at startup (``Loader.is_disabled`` checks both).
            disabled=False,
            source=source,
        )
        return entry

    def _fallback_entry_id(self, module_ref: str) -> str:
        """Entry id when the plugin could not be introspected.

        A directory plugin's ``plugin.yml`` may declare its ``id``, which keeps the
        failure report (and the disable list) stable even when the import broke.
        """
        path = Path(module_ref)
        if path.is_dir():
            try:
                manifest = read_plugin_manifest(path)
            except PluginMetaError:
                manifest = {}
            declared = manifest.get("id")
            if isinstance(declared, str) and declared.strip():
                try:
                    return validate_plugin_id(declared.strip())
                except PluginMetaError:
                    logger.debug("plugin.yml id %r is not a legal plugin id", declared)
        return _fallback_id(module_ref)

    def _definition_with_manifest(
        self, definition: PluginDefinition, module_ref: str
    ) -> PluginDefinition:
        """Apply ``plugin.yml`` identity/description overrides for a directory plugin."""
        path = Path(module_ref)
        if not path.is_dir():
            return definition
        manifest = read_plugin_manifest(path)
        if not manifest:
            return definition
        declared = manifest.get("id")
        if declared is not None and str(declared).strip() != definition.meta.id:
            raise PluginMetaError(
                f"plugin {path.name!r}: plugin.yml declares id {str(declared).strip()!r} but the "
                f"entry module exports PLUGIN.id={definition.meta.id!r}",
                details={
                    "plugin_id": definition.meta.id,
                    "declared_id": str(declared).strip(),
                    "manifest": str(path / PLUGIN_MANIFEST_FILENAME),
                },
            )
        overlay = {key: manifest[key] for key in _MANIFEST_META_KEYS if key in manifest}
        if not overlay:
            return definition
        meta = PluginMeta(**{**definition.meta.model_dump(), **overlay})
        return PluginDefinition(
            meta=meta,
            config_model=definition.config_model,
            apply=definition.apply,
            form=definition.form,
            module=definition.module,
        )

    # ── load / apply ─────────────────────────────────────────────────────

    def apply_all(self, entries: Iterable[PluginEntry] | None = None) -> LoadSummary:
        """Gate, order and mount every entry. Never raises for a plugin failure.

        Calling it again mounts only entries that are not mounted yet (waiting
        plugins get another chance); plugins that are already ``active`` /
        ``overridden`` are never re-applied — reload does that.
        """
        if entries is not None:
            if any(
                runtime.state in ("active", "overridden") for runtime in self._runtime.values()
            ):
                # Never leak mounted providers when the entry set is replaced.
                self.dispose_all()
            with self._ctx.control_lock:
                self._runtime = {}
            self._replace_entries(list(entries))
            self._publish_all()
        elif not self._runtime:
            self.discover()

        summary = LoadSummary()
        mounted = {
            plugin_id
            for plugin_id, runtime in self._runtime.items()
            if runtime.state in ("active", "overridden")
        }
        gated: list[_Runtime] = []
        for runtime in list(self._runtime.values()):
            if runtime.plugin_id in mounted:
                continue
            if runtime.state == "failed" and runtime.error is not None:
                summary.states[runtime.plugin_id] = self.state(runtime.plugin_id)
                continue
            if not self._prepare(runtime):
                summary.states[runtime.plugin_id] = self.state(runtime.plugin_id)
                continue
            if not self._gate(runtime):
                summary.states[runtime.plugin_id] = self.state(runtime.plugin_id)
                continue
            runtime.state = "discovered"
            gated.append(runtime)
        self._publish_runtimes(gated)

        ordered, blocked = self._order(gated)
        self._publish_all()
        for runtime in blocked:
            summary.states[runtime.plugin_id] = runtime.state

        next_order = max(
            (runtime.load_order for runtime in self._runtime.values()), default=-1
        ) + 1
        for runtime in ordered:
            runtime.load_order = next_order
            next_order += 1
            self._publish(runtime)
            self._ctx.set_load_order(runtime.plugin_id, runtime.load_order)
            self._ctx.lanes.submit_lifecycle(
                runtime.plugin_id,
                partial(self._activate_runtime, runtime),
                operation="activate",
                timeout=DEFAULT_ADMISSION_TIMEOUT_S,
            )
            summary.states[runtime.plugin_id] = self.state(runtime.plugin_id)

        self._refresh_waiting(summary)

        for runtime in sorted(self._runtime.values(), key=lambda item: item.plugin_id):
            if runtime.load_order < 0:
                runtime.load_order = next_order
                next_order += 1
        self._publish_all()

        for plugin_id in self._runtime:
            summary.states.setdefault(plugin_id, self.state(plugin_id))
        summary.order = [entry.id for entry in self.entries() if self.is_mounted(entry.id)]
        logger.info(
            "loader.applied loaded=%d states=%s",
            len(summary.order),
            {plugin_id: summary.states[plugin_id] for plugin_id in summary.order},
        )
        return summary

    def _replace_entries(self, entries: list[PluginEntry]) -> None:
        for entry in entries:
            runtime = self._runtime.get(entry.id)
            if runtime is None:
                self._runtime[entry.id] = _Runtime(entry=entry)
            else:
                runtime.entry = entry
        self._entries = [runtime.entry for runtime in self._runtime.values()]

    def _order(self, runtimes: list[_Runtime]) -> tuple[list[_Runtime], list[_Runtime]]:
        """Return ``(ordered, blocked)`` using ``inject`` (``plugin-api.md`` §6)."""
        by_id = {runtime.plugin_id: runtime for runtime in runtimes}
        provides: dict[str, list[str]] = {}
        for runtime in runtimes:
            assert runtime.meta is not None
            for key in runtime.meta.provides:
                provides.setdefault(key, []).append(runtime.plugin_id)

        dependencies: dict[str, set[str]] = {}
        for runtime in runtimes:
            assert runtime.meta is not None
            resolved: set[str] = set()
            missing: list[str] = []
            for key in runtime.meta.inject:
                if key in RESERVED_SERVICE_KEYS:
                    if self._ctx.get(key) is None:
                        missing.append(key)
                    continue
                candidates = [pid for pid in provides.get(key, ()) if pid != runtime.plugin_id]
                if not candidates:
                    missing.append(key)
                    continue
                resolved.update(candidates)
            if missing:
                runtime.state = "waiting"
                runtime.waiting_for = tuple(missing)
                self._ctx.add_diagnostic(
                    runtime.plugin_id,
                    "dependency_missing",
                    f"waiting for unavailable service(s): {', '.join(missing)}",
                    level="info",
                    details={"inject": list(runtime.meta.inject), "missing": missing},
                )
                continue
            dependencies[runtime.plugin_id] = resolved

        adjacency: dict[str, list[str]] = {plugin_id: [] for plugin_id in dependencies}
        indegree: dict[str, int] = {plugin_id: 0 for plugin_id in dependencies}
        for consumer, producers in dependencies.items():
            for producer in producers:
                if producer not in adjacency:  # pragma: no cover - defensive
                    continue
                adjacency[producer].append(consumer)
                indegree[consumer] += 1

        heap: list[tuple[int, str]] = []
        for plugin_id, degree in indegree.items():
            if degree == 0:
                runtime = by_id[plugin_id]
                assert runtime.meta is not None
                heapq.heappush(
                    heap,
                    (
                        -self._ctx.effective_priority(plugin_id, runtime.meta.priority),
                        plugin_id,
                    ),
                )

        ordered_ids: list[str] = []
        while heap:
            _neg_priority, plugin_id = heapq.heappop(heap)
            ordered_ids.append(plugin_id)
            for consumer in adjacency.get(plugin_id, ()):
                indegree[consumer] -= 1
                if indegree[consumer] == 0:
                    runtime = by_id[consumer]
                    assert runtime.meta is not None
                    heapq.heappush(
                        heap,
                        (
                            -self._ctx.effective_priority(consumer, runtime.meta.priority),
                            consumer,
                        ),
                    )

        remaining = [plugin_id for plugin_id in dependencies if plugin_id not in ordered_ids]
        if remaining:
            cycles = _find_cycles(remaining, adjacency)
            for plugin_id in remaining:
                runtime = by_id[plugin_id]
                if plugin_id in cycles:
                    runtime.state = "failed"
                    runtime.error = {
                        "code": "dependency_cycle",
                        "message": (
                            "dependency cycle detected via inject: "
                            + self._describe_cycle(plugin_id, dependencies)
                        ),
                        "traceback": None,
                    }
                    self._ctx.add_diagnostic(
                        plugin_id,
                        "dependency_cycle",
                        runtime.error["message"],
                        level="error",
                        details={"cycle": sorted(cycles)},
                    )
                else:
                    runtime.state = "waiting"
                    runtime.waiting_for = ("dependency_cycle",)
                    self._ctx.add_diagnostic(
                        plugin_id,
                        "dependency_failed",
                        "waiting because a dependency is part of a dependency cycle",
                        level="info",
                        details={"cycle": sorted(cycles)},
                    )

        ordered = [by_id[plugin_id] for plugin_id in ordered_ids]
        blocked = [runtime for runtime in runtimes if runtime.state in ("failed", "waiting")]
        return ordered, blocked

    def _describe_cycle(self, plugin_id: str, dependencies: Mapping[str, set[str]]) -> str:
        seen: list[str] = []
        frontier = [plugin_id]
        while frontier:
            current = frontier.pop()
            if current in seen:
                continue
            seen.append(current)
            for dependency in dependencies.get(current, ()):
                if dependency not in seen:
                    frontier.append(dependency)
        return " -> ".join([*seen, plugin_id])

    def _prepare(self, runtime: _Runtime, *, force: bool = False) -> bool:
        """Import the module and resolve ``PLUGIN``/``Config``/``apply``."""
        if runtime.meta is not None and runtime.apply_fn is not None and not force:
            return True
        try:
            module = self._import_entry(runtime.entry, force=force)
        except TrellisError as exc:
            self._fail(runtime, exc.code, str(exc))
            return False
        except Exception as exc:
            self._fail(
                runtime,
                "plugin_import",
                f"plugin module {runtime.entry.module!r} could not be imported: "
                f"{type(exc).__name__}: {exc}",
            )
            return False
        runtime.module = module
        try:
            definition: PluginDefinition = self._definition_with_manifest(
                resolve_plugin_definition(module), runtime.entry.module
            )
        except PluginMetaError as exc:
            self._fail(runtime, exc.code, str(exc))
            return False

        if definition.meta.id != runtime.entry.id:
            self._fail(
                runtime,
                "plugin_meta",
                f"plugin id mismatch: entry {runtime.entry.id!r} loaded module declaring "
                f"{definition.meta.id!r}",
            )
            return False

        runtime.meta = definition.meta
        runtime.config_model = definition.config_model
        runtime.apply_fn = definition.apply
        runtime.form = definition.form
        runtime.module_mtime = _module_mtime(runtime.entry.module)
        self._register_config_model(definition.meta.id, definition.config_model)
        self._publish(runtime)
        return True

    def _gate(self, runtime: _Runtime) -> bool:
        """Apply ``disabled`` / ``platforms`` / ``requires_launcher`` gates."""
        meta = runtime.meta
        assert meta is not None
        if self.is_disabled(meta.id):
            runtime.state = "disabled"
            runtime.error = None
            self._publish(runtime)
            self._emit_state(runtime, reason="disabled")
            return False
        if not matches_platform(meta.platforms):
            runtime.state = "disabled"
            runtime.error = None
            self._publish(runtime)
            self._ctx.add_diagnostic(
                meta.id,
                "unsupported_platform",
                f"plugin {meta.id!r} does not support this platform "
                f"({', '.join(meta.platforms)}); skipped",
                level="info",
                details={"platforms": list(meta.platforms)},
            )
            self._emit_state(runtime, reason="unsupported_platform")
            return False
        compatible, code, reason = check_requires_launcher(
            meta.requires_launcher, self._launcher_version
        )
        if not compatible:
            runtime.state = "failed"
            runtime.error = {
                "code": "incompatible" if code == "incompatible" else "plugin_meta",
                "message": reason,
                "traceback": None,
            }
            self._publish(runtime)
            self._emit_state(runtime, reason="incompatible")
            return False
        return True

    def _activate_runtime(self, runtime: _Runtime, *, state: str = "applying") -> bool:
        """Run ``apply`` on the plugin's lane (private; the lane is mandatory).

        ``state`` lets reload keep reporting ``reloading`` across the
        prepare/unmount/re-apply steps instead of briefly collapsing into
        ``active`` or an unrelated intermediate state.
        """
        if runtime.state in ("active", "overridden"):
            return True
        if (runtime.meta is None or runtime.apply_fn is None) and not self._prepare(runtime):
            return False
        meta = runtime.meta
        assert meta is not None

        missing = [key for key in meta.inject if self._ctx.get(key) is None]
        if missing:
            runtime.state = "waiting"
            runtime.waiting_for = tuple(missing)
            self._publish(runtime)
            return False

        try:
            raw_config = self._config_for(runtime.entry.id, entry=runtime.entry)
            # ``plugins.<id>.required`` is a failure-matrix knob, not plugin config.
            raw_config.pop("required", None)
            assert runtime.config_model is not None
            config = build_plugin_config(
                runtime.config_model, raw_config, plugin_id=runtime.entry.id
            )
        except ConfigInvalidError as exc:
            self._fail(runtime, "config_invalid", str(exc))
            return False
        except TrellisError as exc:
            self._fail(runtime, exc.code, str(exc))
            return False
        stack = EffectStack(owner=runtime.entry.id)
        runtime.generation += 1
        generation = runtime.generation
        previous_state = runtime.state
        runtime.state = state
        runtime.stack = stack
        self._publish(runtime)
        if previous_state != state:
            self._emit_state(
                runtime,
                reason="reload_started" if state == "reloading" else "apply_started",
            )
        plugin_ctx = self._ctx.plugin_context(runtime.entry.id, generation, stack)
        activation_open = False
        try:
            self._ctx.open_activation(runtime.entry.id, generation, stack)
            activation_open = True
            with self._ctx.plugin_scope(
                runtime.entry.id, stack, generation=generation
            ):
                self._register_plugin_assets(runtime, plugin_ctx)
                result = runtime.apply_fn(plugin_ctx, config)
        except BaseException as exc:
            info = _error_info(exc)
            runtime.state = "failed"
            runtime.error = info
            runtime.waiting_for = ()
            self._publish(runtime)
            if activation_open:
                self._ctx.close_activation(runtime.entry.id, generation)
            report = stack.dispose()
            runtime.stack = None
            self._ctx.drop_stack(runtime.entry.id)
            self._emit_state(runtime, reason="apply_failed")
            self._ctx.add_diagnostic(
                runtime.entry.id,
                "apply_failed",
                f"apply() raised {info['code']}: {info['message']}",
                level="error",
                details={"errors": len(report.errors)},
            )
            return False

        runtime.stack = stack
        runtime.return_disposer = result if callable(result) else None
        runtime.waiting_for = ()
        runtime.error = None
        runtime.state = "active"
        self._publish(runtime)
        self._verify_declared_services(runtime)
        self._emit_state(runtime, reason="applied")
        return True

    def _register_plugin_assets(self, runtime: _Runtime, plugin_ctx: Any) -> None:
        """Publish ``<plugin_dir>/assets`` at ``/plugin-assets/<plugin_id>/``.

        Called inside the plugin's effect scope, so unloading removes the mapping
        together with the rest of the plugin's registrations. Single-file plugins
        keep their assets unreachable on purpose (only standard directory plugins
        own an assets tree).
        """
        entry = runtime.entry
        if entry.source != "directory":
            return
        path = Path(entry.module)
        if not path.is_dir():
            return
        assets = path / PLUGIN_ASSETS_DIRNAME
        if not assets.is_dir():
            return
        host = self._ctx.get("http")
        register = getattr(host, "register_plugin_assets", None)
        if not callable(register):
            logger.debug("plugin assets unsupported by this http host id=%s", entry.id)
            return
        try:
            disposer = register(entry.id, assets)
        except TrellisError as exc:
            logger.warning("plugin assets registration failed id=%s: %s", entry.id, exc)
            return
        except Exception:
            logger.warning("plugin assets registration failed id=%s", entry.id, exc_info=True)
            return
        plugin_ctx.adopt(disposer)
        logger.debug(
            "plugin.assets id=%s dir=%s url=/plugin-assets/%s/", entry.id, assets, entry.id
        )

    def _verify_declared_services(self, runtime: _Runtime) -> None:
        """Record ``W-DECLARED-MISMATCH`` when ``provides`` was not honoured."""
        meta = runtime.meta
        if meta is None or not meta.provides:
            return
        missing = [
            key
            for key in meta.provides
            if self._ctx.service_record(key) is None
            or self._ctx.service_record(key).winner is None  # type: ignore[union-attr]
        ]
        if missing:
            self._ctx.add_diagnostic(
                runtime.entry.id,
                "W-DECLARED-MISMATCH",
                f"declared provides={sorted(meta.provides)} but never registered "
                f"{sorted(missing)}",
                details={"missing": missing},
            )

    # ── lifecycle operations ─────────────────────────────────────────────

    def prepare(self, plugin_id: str) -> bool:
        """Import + resolve one entry's definition *without* gating or applying it.

        Runs on the plugin's execution lane (a bare import can still block that
        plugin, but not the rest of the platform).
        """
        runtime = self._require_runtime(plugin_id)
        return self._run_on_lane(
            plugin_id,
            "prepare",
            lambda: True
            if runtime.meta is not None and runtime.apply_fn is not None
            else self._prepare(runtime),
        )

    def _run_on_lane(
        self, plugin_id: str, operation: str, fn: Callable[[], R]
    ) -> R:
        return self._ctx.lanes.submit_lifecycle(
            plugin_id,
            fn,
            operation=operation,
            timeout=DEFAULT_ADMISSION_TIMEOUT_S,
        )

    def _activate_command(self, runtime: _Runtime) -> bool:
        if runtime.state in ("active", "overridden"):
            return True
        if not self._prepare(runtime):
            return False
        if not self._gate(runtime):
            return False
        runtime.state = "discovered"
        runtime.error = None
        self._publish(runtime)
        return self._activate_runtime(runtime)

    def activate(self, plugin_id: str) -> bool:
        """Mount a known plugin on its own lane (used by ``ctx.plugins.enable``)."""
        runtime = self._require_runtime(plugin_id)
        activated = self._run_on_lane(
            plugin_id, "activate", lambda: self._activate_command(runtime)
        )
        if activated:
            self._schedule_waiting_async()
        return bool(activated)

    def _deactivate_command(self, runtime: _Runtime, state: str) -> DisposeReport:
        # Publish the intent before unmounting: service elections (and therefore
        # the override chain's ``reason``) must see the new state while providers
        # are being removed.
        runtime.state = state
        runtime.waiting_for = ()
        self._publish(runtime)
        report = self._unmount(runtime)
        self._emit_state(runtime, reason=state)
        return report

    def deactivate(self, plugin_id: str, *, state: str = "disabled") -> DisposeReport:
        runtime = self._require_runtime(plugin_id)
        return self._run_on_lane(
            plugin_id, "deactivate", lambda: self._deactivate_command(runtime, state)
        )

    def _unmount(self, runtime: _Runtime) -> DisposeReport:
        # Close the generation before invoking plugin-owned disposers: late
        # writes from the old context must fail rather than re-attach.
        self._ctx.close_activation(runtime.plugin_id, runtime.generation)
        disposer = runtime.return_disposer
        runtime.return_disposer = None
        if disposer is not None:
            try:
                disposer()
            except BaseException:
                logger.exception("plugin.return_disposer failed id=%s", runtime.plugin_id)
        stack = runtime.stack
        runtime.stack = None
        self._ctx.drop_stack(runtime.plugin_id)
        if stack is None:
            return DisposeReport()
        report = stack.dispose()
        if report.errors:
            logger.warning(
                "plugin.dispose id=%s failed=%d", runtime.plugin_id, len(report.errors)
            )
        return report

    def set_disabled(self, plugin_id: str, disabled: bool) -> None:
        """Mark a plugin as disabled for the next gating pass/published view."""
        with self._ctx.control_lock:
            if disabled:
                self._disabled.add(plugin_id)
            else:
                self._disabled.discard(plugin_id)
            runtime = self._runtime.get(plugin_id)
        if runtime is not None:
            self._publish(runtime)

    def is_disabled(self, plugin_id: str) -> bool:
        """Disabled by the entry, an explicit toggle, or the configuration layer."""
        with self._ctx.control_lock:
            runtime = self._runtime.get(plugin_id)
            explicit = plugin_id in self._disabled
        if runtime is not None and runtime.entry.disabled:
            return True
        if explicit:
            return True
        return self._is_disabled(plugin_id)

    def _reload_command(self, runtime: _Runtime) -> bool:
        plugin_id = runtime.plugin_id
        was_mounted = runtime.state in ("active", "overridden")
        snapshot = _DefinitionSnapshot.of(runtime)
        previous_state = runtime.state
        runtime.state = "reloading"
        self._publish(runtime)
        if previous_state != "reloading":
            self._emit_state(runtime, reason="reload_started")

        if not self._prepare(runtime, force=True):
            return self._reload_aborted(runtime, snapshot, was_mounted, runtime.error)

        meta = runtime.meta
        assert meta is not None
        if not matches_platform(meta.platforms):
            error = {
                "code": "plugin_meta",
                "message": f"plugin {meta.id!r} no longer supports this platform "
                f"({', '.join(meta.platforms)})",
                "traceback": None,
            }
            return self._reload_aborted(runtime, snapshot, was_mounted, error)
        compatible, code, reason = check_requires_launcher(
            meta.requires_launcher, self._launcher_version
        )
        if not compatible:
            error = {
                "code": "incompatible" if code == "incompatible" else "plugin_meta",
                "message": reason,
                "traceback": None,
            }
            return self._reload_aborted(runtime, snapshot, was_mounted, error)

        if self.is_disabled(plugin_id):
            runtime.state = "disabled"
            self._publish(runtime)
            self._unmount(runtime)
            self._emit_state(runtime, reason="disabled")
            return False

        self._unmount(runtime)
        runtime.error = None
        return self._activate_runtime(runtime, state="reloading")

    def reload(self, plugin_id: str) -> bool:
        """Re-import and re-apply one plugin on its lane (``plugin-api.md`` §7.3).

        Import/definition failures keep the running instance; an ``apply()``
        failure does not (break-before-make, RFC §6.3).
        """
        runtime = self._require_runtime(plugin_id)
        activated = self._run_on_lane(
            plugin_id, "reload", lambda: self._reload_command(runtime)
        )
        if activated:
            self._schedule_waiting_async()
        return bool(activated)

    def _reload_aborted(
        self,
        runtime: _Runtime,
        snapshot: _DefinitionSnapshot,
        was_mounted: bool,
        error: dict[str, Any] | None,
    ) -> bool:
        """Keep the previous definition (and instance) after a failed upgrade."""
        snapshot.restore(runtime)
        if runtime.config_model is not None:
            self._register_config_model(runtime.plugin_id, runtime.config_model)
        runtime.error = error
        if was_mounted:
            runtime.state = "active"
            self._publish(runtime)
            self._emit_state(runtime, reason="reload_failed")
            logger.warning(
                "plugin.reload kept the running instance id=%s error=%s",
                runtime.plugin_id,
                (error or {}).get("code"),
            )
        else:
            runtime.state = "failed"
            self._publish(runtime)
            self._emit_state(runtime, reason="reload_failed")
        return False

    def refresh_waiting(self) -> list[str]:
        """Activate waiting plugins whose dependencies appeared meanwhile."""
        report = LoadSummary()
        self._refresh_waiting(report)
        return [plugin_id for plugin_id, state in report.states.items() if state == "active"]

    def _refresh_waiting(self, summary: LoadSummary) -> None:
        progressed = True
        while progressed:
            progressed = False
            awaitable = [
                runtime
                for runtime in list(self._runtime.values())
                if runtime.state == "waiting"
            ]
            for runtime in awaitable:
                try:
                    activated = self._ctx.lanes.submit_lifecycle(
                        runtime.plugin_id,
                        partial(self._activate_runtime, runtime),
                        operation="activate",
                        timeout=DEFAULT_ADMISSION_TIMEOUT_S,
                    )
                except PluginWriteBusyError:
                    # The target plugin is occupied; it is not ours to block on.
                    continue
                summary.states[runtime.plugin_id] = self.state(runtime.plugin_id)
                if activated:
                    progressed = True

    def _schedule_waiting_async(self) -> None:
        with self._waiting_lock:
            if self._waiting_running:
                return
            self._waiting_running = True

        def worker() -> None:
            try:
                self._refresh_waiting(LoadSummary())
            except Exception:  # pragma: no cover - background diagnostics
                logger.exception("plugin.waiting refresh failed")
            finally:
                with self._waiting_lock:
                    self._waiting_running = False

        threading.Thread(
            target=worker, name="trellis-plugin-waiting", daemon=True
        ).start()

    def _dispose_on_lane(self, runtime: _Runtime, state: str) -> DisposeReport | None:
        """Run one teardown with bounded *waiting*; never kill the lane thread."""
        plugin_id = runtime.plugin_id
        if self._ctx.lanes.current_lane() == plugin_id:
            return self._deactivate_command(runtime, state)
        future = self._ctx.lanes.lane(plugin_id).enqueue_lifecycle(
            partial(self._deactivate_command, runtime, state),
            operation="dispose",
            timeout=DEFAULT_ADMISSION_TIMEOUT_S,
        )
        try:
            result: DisposeReport = future.result(timeout=DEFAULT_ADMISSION_TIMEOUT_S)
        except FuturesTimeoutError:
            logger.warning(
                "plugin.dispose cleanup_incomplete id=%s: execution lane did not settle",
                plugin_id,
            )
            return None
        return result

    def dispose_all(self, *, state: str = "disabled") -> DisposeReport:
        """Dispose every mounted plugin in reverse load order (architecture §9)."""
        with self._ctx.control_lock:
            mounted = [
                runtime
                for runtime in self._runtime.values()
                if runtime.state in ("active", "overridden") or runtime.stack is not None
            ]
        mounted.sort(key=lambda runtime: runtime.load_order, reverse=True)
        combined = DisposeReport()
        for runtime in mounted:
            try:
                report = self._dispose_on_lane(runtime, state)
            except PluginWriteBusyError:
                logger.warning(
                    "plugin.dispose cleanup_incomplete id=%s: execution lane is busy",
                    runtime.plugin_id,
                )
                continue
            if report is not None:
                combined.errors.extend(report.errors)
        return combined

    # ── helpers ──────────────────────────────────────────────────────────

    def _require_runtime(self, plugin_id: str) -> _Runtime:
        with self._ctx.control_lock:
            runtime = self._runtime.get(plugin_id)
        if runtime is None:
            raise PluginError(
                f"unknown plugin id: {plugin_id!r}",
                details={"plugin_id": plugin_id},
            )
        return runtime

    def _config_for(
        self, plugin_id: str, *, entry: PluginEntry | None = None
    ) -> dict[str, Any]:
        """Raw (un-validated) composed config of a plugin.

        Validation happens in :func:`build_plugin_config` so a bad value is
        reported against the plugin, not against the config layer.
        """
        # An ``insert`` entry carries its config inline in ``launcher.yml``; every
        # other source must read the *live* composed config, otherwise a hot
        # reload (``plugins.set_config`` → ``reload``) would keep re-applying the
        # config snapshot captured at discovery.
        if entry is not None and entry.source == "insert" and entry.config:
            return dict(entry.config)
        config = self._ctx.get("config")
        if config is not None:
            raw_plugin = getattr(config, "raw_plugin", None)
            try:
                if callable(raw_plugin):
                    return dict(raw_plugin(plugin_id))
                return dict(config.plugin(plugin_id))
            except TrellisError:
                raise
            except Exception:
                logger.debug("config lookup failed for %r", plugin_id, exc_info=True)
        return {}

    def _is_disabled(self, plugin_id: str) -> bool:
        with self._ctx.control_lock:
            explicit = plugin_id in self._disabled
        config = self._ctx.get("config")
        if config is None:
            return explicit
        try:
            effective = config.effective()
            disabled = set(getattr(effective, "disabled", ()) or ())
        except Exception:
            disabled = set()
        return plugin_id in disabled or explicit

    def _register_config_model(self, plugin_id: str, model: type[BaseModel]) -> None:
        config = self._ctx.get("config")
        if config is None:
            return
        register = getattr(config, "register_config_model", None)
        if callable(register):
            try:
                register(plugin_id, model)
            except Exception:
                logger.debug("config model registration failed id=%s", plugin_id, exc_info=True)

    def _election_state(self, runtime: _Runtime) -> str:
        meta = runtime.meta
        if meta is None or not meta.provides:
            return "active"
        lost: list[str] = []
        for key in meta.provides:
            record = self._ctx.service_record(key)
            if record is None or record.winner is None:
                continue
            if record.winner != runtime.plugin_id:
                lost.append(key)
        return "overridden" if lost else "active"

    def _fail(self, runtime: _Runtime, code: str, message: str) -> None:
        runtime.state = "failed"
        runtime.error = {"code": code, "message": message, "traceback": None}
        runtime.waiting_for = ()
        self._publish(runtime)
        self._emit_state(runtime, reason="failed")
        logger.warning("plugin.failed id=%s code=%s message=%s", runtime.plugin_id, code, message)

    def _emit_state(self, runtime: _Runtime, *, reason: str) -> None:
        payload: dict[str, Any] = {
            "plugin_id": runtime.plugin_id,
            "state": self.state(runtime.plugin_id),
            "reason": reason,
        }
        if runtime.error:
            payload["error"] = dict(runtime.error)
        try:
            self._ctx.emit("plugin/state", payload)
        except Exception:  # pragma: no cover - listeners are isolated already
            logger.debug("plugin/state emit failed", exc_info=True)

    # ── module import ────────────────────────────────────────────────────

    def _import_entry(self, entry: PluginEntry, *, force: bool) -> ModuleType:
        return self._import_module_ref(entry.module, force=force, plugin_id=entry.id)

    def _import_module_ref(
        self, module_ref: str, *, force: bool = False, plugin_id: str | None = None
    ) -> ModuleType:
        if not isinstance(module_ref, str) or not module_ref.strip():
            raise PluginImportError(
                "plugin entry has no import target",
                details={"plugin_id": plugin_id},
            )
        reference = module_ref.strip()
        path = Path(reference)
        looks_like_path = (
            reference.endswith((".py", ".pyz"))
            or "/" in reference
            or "\\" in reference
            or path.is_file()
            or path.is_dir()
        )
        if not looks_like_path:
            try:
                module = importlib.import_module(reference)
            except Exception as exc:
                raise PluginImportError(
                    f"cannot import plugin module {reference!r}: "
                    f"{type(exc).__name__}: {exc}",
                    details={"module": reference, "plugin_id": plugin_id},
                ) from exc
            if force:
                try:
                    module = importlib.reload(module)
                except Exception as exc:
                    raise PluginImportError(
                        f"cannot reload plugin module {reference!r}: "
                        f"{type(exc).__name__}: {exc}",
                        details={"module": reference, "plugin_id": plugin_id},
                    ) from exc
            return module

        resolved = path if path.is_absolute() else (Path.cwd() / path)
        resolved = resolved.resolve()
        if not resolved.exists():
            raise PluginImportError(
                f"plugin module path does not exist: {resolved}",
                details={"module": reference, "plugin_id": plugin_id},
            )
        if resolved.is_dir():
            return self._import_directory_plugin(
                resolved, plugin_id=plugin_id, force=force
            )
        if resolved.suffix == ".pyz":
            return self._import_zip_module(resolved, plugin_id=plugin_id, force=force)
        return self._import_file_module(resolved, plugin_id=plugin_id, force=force)

    def _import_file_module(
        self, path: Path, *, plugin_id: str | None, force: bool
    ) -> ModuleType:
        digest = hashlib.sha256(str(path).encode("utf-8")).hexdigest()[:10]
        module_name = f"_trellis_plugin_{digest}"
        existing = sys.modules.get(module_name)
        if existing is not None and not force and getattr(existing, "__file__", None) == str(path):
            return existing
        spec = importlib.util.spec_from_file_location(module_name, str(path))
        if spec is None or spec.loader is None:
            raise PluginImportError(
                f"cannot create an import spec for {path}",
                details={"module": str(path), "plugin_id": plugin_id},
            )
        module = importlib.util.module_from_spec(spec)
        sys.modules[module_name] = module
        try:
            spec.loader.exec_module(module)
        except BaseException as exc:
            sys.modules.pop(module_name, None)
            raise PluginImportError(
                f"plugin module {path} failed to import: {type(exc).__name__}: {exc}",
                details={"module": str(path), "plugin_id": plugin_id},
            ) from exc
        return module

    def _import_directory_plugin(
        self, directory: Path, *, plugin_id: str | None, force: bool
    ) -> ModuleType:
        """Import a standard directory plugin as a private Python package.

        The package name is derived from the directory path (``_trellis_plugin_pkg_<hash>``)
        and registered in ``sys.modules`` with ``__path__`` pointing at the directory,
        so plugins can freely use ``from .helper import x`` / ``from .sub import y``
        without colliding with another plugin's modules of the same name.
        """
        manifest = read_plugin_manifest(directory)
        entry = str(manifest.get("entry") or _DEFAULT_ENTRY).strip() or _DEFAULT_ENTRY
        module_name, attribute = _split_plugin_entry(entry)
        digest = hashlib.sha256(str(directory).encode("utf-8")).hexdigest()[:10]
        package_name = f"_trellis_plugin_pkg_{digest}"
        if force:
            _purge_module_tree(package_name)
        package = self._import_plugin_package(
            directory, package_name, plugin_id=plugin_id, force=force
        )
        if module_name in ("", "__init__", "__init__.py", "."):
            target: ModuleType = package
        else:
            relative = module_name.strip().replace("\\", "/").strip("/")
            if relative.endswith(".py"):
                relative = relative[:-3]
            relative = relative.replace("/", ".")
            if relative.startswith(package_name + "."):
                relative = relative[len(package_name) + 1 :]
            full_name = f"{package_name}.{relative}"
            try:
                target = importlib.import_module(full_name)
            except Exception as exc:
                raise PluginImportError(
                    f"directory plugin {directory.name!r}: cannot import entry module "
                    f"{relative!r} (plugin.yml entry={entry!r}): {type(exc).__name__}: {exc}",
                    details={"module": str(directory), "plugin_id": plugin_id, "entry": entry},
                ) from exc
        if attribute:
            return _plugin_attribute(target, attribute, plugin_id=plugin_id, entry=entry)
        return target

    def _import_plugin_package(
        self, directory: Path, package_name: str, *, plugin_id: str | None, force: bool
    ) -> ModuleType:
        init = directory / _DEFAULT_ENTRY
        existing = sys.modules.get(package_name)
        if existing is not None and not force and str(directory) in list(
            getattr(existing, "__path__", [])
        ):
            return existing
        if not init.is_file():
            # Namespace-style package: no __init__.py to execute, but the entry
            # module can still use relative imports.
            package = types.ModuleType(package_name)
            package.__path__ = [str(directory)]
            package.__package__ = package_name
            package.__file__ = str(init)
            sys.modules[package_name] = package
            return package
        spec = importlib.util.spec_from_file_location(
            package_name, str(init), submodule_search_locations=[str(directory)]
        )
        if spec is None or spec.loader is None:
            raise PluginImportError(
                f"cannot create an import spec for directory plugin {directory}",
                details={"module": str(directory), "plugin_id": plugin_id},
            )
        package = importlib.util.module_from_spec(spec)
        sys.modules[package_name] = package
        try:
            spec.loader.exec_module(package)
        except BaseException as exc:
            _purge_module_tree(package_name)
            raise PluginImportError(
                f"directory plugin {directory.name!r} failed to import its package: "
                f"{type(exc).__name__}: {exc}",
                details={"module": str(directory), "plugin_id": plugin_id},
            ) from exc
        return package

    def _import_zip_module(
        self, path: Path, *, plugin_id: str | None, force: bool
    ) -> ModuleType:
        parent = str(path.parent)
        inserted = False
        if parent not in sys.path:
            sys.path.insert(0, parent)
            inserted = True
        try:
            name = path.stem
            if name in sys.modules and force:
                return importlib.reload(sys.modules[name])
            try:
                return importlib.import_module(name)
            except Exception as exc:
                raise PluginImportError(
                    f"plugin archive {path} failed to import module {name!r}: "
                    f"{type(exc).__name__}: {exc}",
                    details={"module": str(path), "plugin_id": plugin_id},
                ) from exc
        finally:
            if inserted:
                with contextlib.suppress(ValueError):  # pragma: no cover - defensive
                    sys.path.remove(parent)


# ── helpers ──────────────────────────────────────────────────────────────────


def read_plugin_manifest(directory: str | Path) -> dict[str, Any]:
    """Read ``<dir>/plugin.yml`` (``{}`` when absent).

    Allowed keys: ``id`` (must match ``PLUGIN.id`` when both are present), ``entry``
    (``main.py`` / ``plugin:MyPlugin``, default ``__init__.py``) and the descriptive
    ``name`` / ``version`` / ``description`` / ``author`` overrides. Unknown keys are
    rejected loudly — a typo in a manifest must not be silently ignored.
    """
    path = Path(directory) / PLUGIN_MANIFEST_FILENAME
    if not path.is_file():
        return {}
    try:
        raw = path.read_text(encoding="utf-8")
    except OSError as exc:
        raise PluginMetaError(
            f"plugin manifest {path} could not be read: {exc}",
            details={"manifest": str(path)},
        ) from exc
    try:
        data = yaml.safe_load(raw)
    except yaml.YAMLError as exc:
        raise PluginMetaError(
            f"plugin manifest {path} is not valid YAML: {exc}",
            details={"manifest": str(path)},
        ) from exc
    if data is None:
        return {}
    if not isinstance(data, Mapping):
        raise PluginMetaError(
            f"plugin manifest {path} must be a mapping, got {type(data).__name__}",
            details={"manifest": str(path)},
        )
    unknown = sorted(str(key) for key in data if key not in PLUGIN_MANIFEST_KEYS)
    if unknown:
        raise PluginMetaError(
            f"plugin manifest {path} has unknown key(s) {unknown}; allowed: "
            f"{sorted(PLUGIN_MANIFEST_KEYS)}",
            details={"manifest": str(path), "unknown": unknown},
        )
    manifest = {str(key): value for key, value in data.items()}
    for key in ("id", "entry", "name", "version", "description", "author"):
        if key not in manifest or manifest[key] is None:
            continue
        if not isinstance(manifest[key], str):
            raise PluginMetaError(
                f"plugin manifest {path}: {key!r} must be a string, "
                f"got {type(manifest[key]).__name__}",
                details={"manifest": str(path), "field": key},
            )
        if not manifest[key].strip():
            raise PluginMetaError(
                f"plugin manifest {path}: {key!r} must not be empty",
                details={"manifest": str(path), "field": key},
            )
        manifest[key] = manifest[key].strip()
    return manifest


def _split_plugin_entry(entry: str) -> tuple[str, str | None]:
    """``"plugin:MyPlugin"`` → ``("plugin", "MyPlugin")``; plain entries keep ``None``."""
    text = entry.strip()
    if ":" in text:
        head, _, attribute = text.partition(":")
        candidate = attribute.strip()
        if head.strip() and "." not in head.strip() and _is_identifier(candidate):
            return head.strip(), candidate
    return text, None


def _is_identifier(value: str) -> bool:
    return bool(value) and value.isidentifier()


def _plugin_attribute(
    target: ModuleType, attribute: str, *, plugin_id: str | None, entry: str
) -> ModuleType:
    """Resolve ``entry: plugin:MyPlugin`` — a module or a class-form plugin export."""
    value = getattr(target, attribute, None)
    if value is None:
        raise PluginMetaError(
            f"plugin entry {entry!r}: module {target.__name__!r} has no attribute "
            f"{attribute!r}",
            details={"plugin_id": plugin_id, "entry": entry, "attribute": attribute},
        )
    if isinstance(value, ModuleType):
        return value
    if isinstance(value, type) and all(
        hasattr(value, name) for name in ("PLUGIN", "Config", "apply")
    ):
        shim = types.ModuleType(target.__name__)
        shim.PLUGIN = value.PLUGIN  # type: ignore[attr-defined]
        shim.Config = value.Config  # type: ignore[attr-defined]
        try:
            instance = value()
        except Exception as exc:
            raise PluginMetaError(
                f"plugin entry {entry!r}: class {attribute!r} could not be instantiated: "
                f"{type(exc).__name__}: {exc}",
                details={"plugin_id": plugin_id, "entry": entry, "attribute": attribute},
            ) from exc
        shim.apply = instance.apply  # type: ignore[attr-defined]
        return shim
    raise PluginMetaError(
        f"plugin entry {entry!r}: attribute {attribute!r} is neither a module nor a "
        "class exporting PLUGIN / Config / apply",
        details={"plugin_id": plugin_id, "entry": entry, "attribute": attribute},
    )


def _purge_module_tree(name: str) -> None:
    """Drop ``name`` and every ``name.*`` submodule from ``sys.modules`` (reload)."""
    stale = [key for key in list(sys.modules) if key == name or key.startswith(name + ".")]
    for key in stale:
        sys.modules.pop(key, None)


def _fallback_id(module_ref: str) -> str:
    """Build a legal plugin id for a module that could not be introspected."""
    candidate = Path(module_ref).stem if module_ref else "plugin"
    candidate = re.sub(r"[^a-z0-9_.]+", "_", candidate.lower()).strip("._") or "plugin"
    if not candidate[0].isalpha():
        candidate = f"plugin_{candidate}"
    if len(candidate) > 64:
        digest = hashlib.sha256(candidate.encode("utf-8")).hexdigest()[:8]
        candidate = f"{candidate[:50]}_{digest}"
    return candidate


def _module_mtime(module_ref: str) -> float | None:
    try:
        path = Path(module_ref)
        if path.is_file():
            return path.stat().st_mtime
    except OSError:  # pragma: no cover - defensive
        return None
    return None


def _error_info(exc: BaseException) -> dict[str, Any]:
    code = getattr(exc, "code", None)
    if not isinstance(code, str) or not code:
        if isinstance(exc, PluginMetaError):
            code = "plugin_meta"
        elif isinstance(exc, ConfigInvalidError):
            code = "config_invalid"
        elif isinstance(exc, IncompatibleError):
            code = "incompatible"
        elif isinstance(exc, PluginApplyError):
            code = "plugin_apply"
        elif isinstance(exc, PluginError):
            code = exc.code
        else:
            code = "plugin_apply"
    message = str(exc) or type(exc).__name__
    return {
        "code": code,
        "message": message,
        "traceback": "".join(
            traceback.format_exception(type(exc), exc, exc.__traceback__)
        ),
    }


def _find_cycles(nodes: Iterable[str], adjacency: Mapping[str, Sequence[str]]) -> set[str]:
    """Return every node that is part of a dependency cycle (Tarjan SCC)."""
    index_counter = itertools.count()
    indices: dict[str, int] = {}
    lowlink: dict[str, int] = {}
    stack: list[str] = []
    on_stack: set[str] = set()
    cyclic: set[str] = set()

    def strongconnect(node: str) -> None:
        indices[node] = next(index_counter)
        lowlink[node] = indices[node]
        stack.append(node)
        on_stack.add(node)
        for neighbour in adjacency.get(node, ()):
            if neighbour not in indices:
                strongconnect(neighbour)
                lowlink[node] = min(lowlink[node], lowlink[neighbour])
            elif neighbour in on_stack:
                lowlink[node] = min(lowlink[node], indices[neighbour])
        if lowlink[node] == indices[node]:
            component: list[str] = []
            while True:
                member = stack.pop()
                on_stack.discard(member)
                component.append(member)
                if member == node:
                    break
            if len(component) > 1 or node in adjacency.get(node, ()):
                cyclic.update(component)

    for node in nodes:
        if node not in indices:
            strongconnect(node)
    return cyclic
