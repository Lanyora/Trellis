"""``Context``: the service registry, event bus and effect scope of the kernel.

Contract: ``docs/ctx-contracts.md`` §1.1/§1.4 and ``docs/architecture.md`` §3.1.

T1b makes the control plane explicit:

* one non-reentrant :class:`ControlLock` protects service/election metadata,
  LSP publications, control subscriptions and diagnostics;
* readers take one immutable :class:`~trellis.kernel.publication.Publication`
  reference and work on that snapshot;
* plugin code never runs while :class:`ControlLock` is held;
* control events are queued to the owner's execution lane (T1b);
* kernel-internal observers (the override-chain projection) run synchronously
  in the commit transaction but must never call plugin code.

Service election (exclusive semantics) — unchanged:

1. candidates are every *registered* provider of a key;
2. sort key is ``(priority DESC, load_order ASC)``, the head wins;
3. equal priority → the earlier ``load_order`` wins and the loser gets a
   ``W-AMBIGUOUS-PRIORITY`` diagnostic;
4. losers stay mounted (their disposer is kept) and are only marked
   ``overridden`` — every non-winning key of a multi-key plugin is still
   resolvable;
5. every change re-elects without re-mounting;
6. the kernel owns ``config``/``plugins``/``http``/``paths``.
"""

from __future__ import annotations

import contextlib
import importlib
import itertools
import logging
import queue
import threading
from collections.abc import Callable, Iterator, Mapping
from concurrent.futures import Future
from dataclasses import dataclass, replace
from pathlib import Path
from types import MappingProxyType
from typing import TYPE_CHECKING, Any, Literal, TypeVar, cast, overload

from pydantic import BaseModel, Field

from .effect import Disposer, EffectStack
from .errors import (
    ActivationClosedError,
    ActivationScopeError,
    PluginError,
    PluginRequiredError,
    ReservedServiceError,
    ServiceMismatchError,
    ServiceUnavailableError,
)
from .events import EventRegistry, _invoke
from .jobs import JobHub
from .lanes import LaneHub
from .plugin import (
    KERNEL_PRIORITY,
    PRIORITY_MAX,
    PRIORITY_MIN,
    validate_plugin_id,
    validate_service_key,
)
from .publication import PluginView, ProviderView, Publication, ServiceView, empty_publication

if TYPE_CHECKING:  # pragma: no cover - typing only
    from ..services.config import ConfigService
    from ..services.http import HttpHost
    from ..services.paths import PathsService
    from ..services.plugins import PluginManager
    from ..services.themes import ThemeService
    from ..services.webui import WebUIHost
    from .plugin_context import PluginContext

__all__ = [
    "CONTROL_EVENTS",
    "KERNEL_PRIORITY",
    "RESERVED_SERVICE_KEYS",
    "SERVICE_PROTOCOLS",  # noqa: F822 - provided by the module-level __getattr__
    "Context",
    "ReloadQueue",
    "ServiceCandidate",
    "ServiceKey",
    "ServiceRecord",
    "register_service_protocol",
    "reset_service_protocols",
    "service_protocols",
]

logger = logging.getLogger("trellis.kernel.context")

ServiceKey = str
R = TypeVar("R")
T = TypeVar("T")

#: Keys owned by the kernel; no plugin may provide them.
RESERVED_SERVICE_KEYS: frozenset[str] = frozenset({"config", "plugins", "http", "paths"})

#: Kernel services are registered with this owner / priority.
KERNEL_OWNER = "kernel"

#: Non-plugin owners whose service priority must never be overridden by a
#: control-plane workbench table.
RESERVED_OWNER_IDS: frozenset[str] = frozenset({KERNEL_OWNER, "app"})

#: Kernel facts that are delivered asynchronously to owner lanes in T1b.
CONTROL_EVENTS: frozenset[str] = frozenset({"service/elect", "plugin/state", "config/changed"})

#: ``service key -> protocol`` for ``ctx.require`` contract checks.
_SERVICE_PROTOCOL_MODULES: dict[str, tuple[str, str]] = {
    "config": ("config", "ConfigService"),
    "plugins": ("plugins", "PluginManager"),
    "http": ("http", "HttpHost"),
    "paths": ("paths", "PathsService"),
    "webui": ("webui", "WebUIHost"),
    "themes": ("themes", "ThemeService"),
}

_PROTOCOLS: dict[str, type] | None = None
_PROTOCOL_LOCK = threading.RLock()


def service_protocols() -> dict[str, type]:
    """Return the live ``SERVICE_PROTOCOLS`` mapping (built on first use)."""
    global _PROTOCOLS
    with _PROTOCOL_LOCK:
        if _PROTOCOLS is None:
            built: dict[str, type] = {}
            for key, (module_name, attribute) in _SERVICE_PROTOCOL_MODULES.items():
                try:
                    module = importlib.import_module(f"trellis.services.{module_name}")
                except Exception:
                    logger.debug("service protocol module %r unavailable", module_name)
                    continue
                protocol = getattr(module, attribute, None)
                if isinstance(protocol, type):
                    built[key] = protocol
            _PROTOCOLS = built
        return _PROTOCOLS


def register_service_protocol(key: ServiceKey, protocol: type) -> None:
    """Register (or override) the protocol used for ``ctx.require(key)`` checks."""
    validate_service_key(key)
    if not isinstance(protocol, type):
        raise TypeError("protocol must be a class")
    service_protocols()[key] = protocol


def reset_service_protocols() -> None:
    """Drop the protocol cache (tests / late plugin registration)."""
    global _PROTOCOLS
    with _PROTOCOL_LOCK:
        _PROTOCOLS = None


def __getattr__(name: str) -> Any:  # pragma: no cover - module attribute shim
    if name == "SERVICE_PROTOCOLS":
        return service_protocols()
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")


# ── records ──────────────────────────────────────────────────────────────────


class ServiceCandidate(BaseModel):
    """One registered provider of a service key."""

    plugin_id: str
    priority: int
    load_order: int
    state: Literal["active", "overridden"]


class ServiceRecord(BaseModel):
    """Election result for one service key (``ctx-contracts.md`` §1.1)."""

    key: str
    winner: str | None = None
    candidates: list[ServiceCandidate] = Field(default_factory=list)

    def candidate(self, plugin_id: str) -> ServiceCandidate | None:
        for item in self.candidates:
            if item.plugin_id == plugin_id:
                return item
        return None


# ── reload queue ─────────────────────────────────────────────────────────────


@dataclass
class _Job:
    name: str
    fn: Callable[[], Any]
    future: Future[Any]


class ReloadQueue:
    """A single worker thread that serialises short kernel jobs.

    Kept for network/scan tasks and historical callers; plugin lifecycle no
    longer goes through this queue (T1b).
    """

    def __init__(self, name: str = "trellis-reload") -> None:
        self._lock = threading.RLock()
        self._name = name
        self._queue: queue.Queue[Any] = queue.Queue()
        self._thread: threading.Thread | None = None
        self._closed = False
        self._timers: set[threading.Timer] = set()

    @property
    def name(self) -> str:
        return self._name

    @property
    def closed(self) -> bool:
        with self._lock:
            return self._closed

    @property
    def pending(self) -> int:
        return self._queue.qsize()

    @property
    def worker_alive(self) -> bool:
        thread = self._thread
        return bool(thread is not None and thread.is_alive())

    def submit(self, fn: Callable[[], R], *, name: str = "job") -> Future[Any]:
        """Queue ``fn`` on the worker thread and return its ``Future``."""
        if not callable(fn):
            raise TypeError("ReloadQueue.submit() expects a callable")
        with self._lock:
            if self._closed:
                raise RuntimeError(f"reload queue {self._name!r} is closed")
            future: Future[Any] = Future()
            self._queue.put(_Job(name=name or "job", fn=fn, future=future))
            self._ensure_worker_locked()
        return future

    def submit_later(self, fn: Callable[[], R], delay: float, *, name: str = "") -> Disposer:
        """Schedule ``fn`` on the worker thread after ``delay`` seconds."""
        if not callable(fn):
            raise TypeError("ReloadQueue.submit_later() expects a callable")
        if delay < 0:
            raise ValueError("delay must be >= 0")

        def fire() -> None:
            with self._lock:
                self._timers.discard(timer)
                closed = self._closed
            if closed:
                return
            try:
                self.submit(fn, name=name or "delay")
            except RuntimeError:  # pragma: no cover - raced with drain()
                logger.debug("reload queue closed before delayed job %r ran", name)

        timer = threading.Timer(delay, fire)
        timer.daemon = True
        with self._lock:
            if self._closed:
                raise RuntimeError(f"reload queue {self._name!r} is closed")
            self._timers.add(timer)
        timer.start()

        def cancel() -> None:
            with self._lock:
                self._timers.discard(timer)
            timer.cancel()

        return cancel

    def drain(self, timeout: float = 3.0) -> None:
        """Stop accepting work, then wait for in-flight jobs (idempotent)."""
        with self._lock:
            if self._closed and not self.worker_alive:
                return
            self._closed = True
            timers = list(self._timers)
            self._timers.clear()
            thread = self._thread
        for timer in timers:
            timer.cancel()
        if thread is None:
            return
        self._queue.put(None)
        thread.join(timeout)
        if thread.is_alive():
            logger.warning("reload queue %r did not drain within %.1fs", self._name, timeout)

    close = drain

    def _ensure_worker_locked(self) -> None:
        if self._thread is not None and self._thread.is_alive():
            return
        thread = threading.Thread(target=self._run, name=self._name, daemon=True)
        self._thread = thread
        thread.start()

    def _run(self) -> None:
        while True:
            job = self._queue.get()
            if job is None:
                self._queue.task_done()
                return
            assert isinstance(job, _Job)
            try:
                if not job.future.set_running_or_notify_cancel():
                    continue
                try:
                    result = job.fn()
                except BaseException as exc:
                    logger.debug("reload job %r failed: %s", job.name, exc, exc_info=True)
                    job.future.set_exception(exc)
                else:
                    job.future.set_result(result)
            finally:
                self._queue.task_done()


# ── subscriptions / activation records ───────────────────────────────────────


class _Subscription:
    """One listener registration with an owner, generation and active token."""

    __slots__ = ("callback", "closed", "event", "generation", "owner", "token", "wrapper")

    def __init__(
        self,
        *,
        token: int,
        event: str,
        owner: str,
        generation: int | None,
        callback: Callable[..., Any],
    ) -> None:
        self.token = token
        self.event = event
        self.owner = owner
        self.generation = generation
        self.callback = callback
        self.closed = threading.Event()
        self.wrapper: Callable[..., Any] | None = None

    def is_active(self) -> bool:
        return not self.closed.is_set()

    def close(self) -> None:
        self.closed.set()

    def invoke(self, args: tuple[Any, ...]) -> Any:
        if not self.is_active():
            return None
        return _invoke(self.callback, args)


@dataclass
class _Activation:
    plugin_id: str
    generation: int
    stack: EffectStack
    lane_id: str
    open: bool = True


# ── context ──────────────────────────────────────────────────────────────────


class Context:
    """The service registry handed to every plugin's ``apply``."""

    def __init__(
        self,
        *,
        data_dir: Path | str | None = None,
        cache_dir: Path | str | None = None,
        launcher_version: str | None = None,
    ) -> None:
        # One non-reentrant lock for metadata/publication only.  Never hold it
        # while calling plugin code, disposers or I/O.
        self._control = threading.Lock()
        self._events = EventRegistry()
        self._publication: Publication = empty_publication()
        self._control_subs: dict[str, list[_Subscription]] = {}
        self._normal_subs: dict[str, list[_Subscription]] = {}
        self._control_observers: dict[str, list[Callable[[Any], Any]]] = {}
        self._subscription_tokens = itertools.count(1)
        self._control_sequence = itertools.count(1)
        self._activations: dict[str, _Activation] = {}
        self._stacks: dict[str, EffectStack] = {}
        self._fallback_stack = EffectStack(owner="app")
        self._local = threading.local()
        self._load_orders: dict[str, int] = {}
        self._sequence = itertools.count()
        self._auto_order = itertools.count(1_000_000)
        self._diagnostics: list[dict[str, Any]] = []
        self._diagnostic_keys: set[tuple[str, str, str]] = set()
        # Control-plane effective priority overrides (workbenches).  Empty by
        # default, so a plugin without an override behaves exactly as before.
        self._priority_overrides: dict[str, int] = {}
        self._queue = ReloadQueue()
        self._lanes = LaneHub()
        self._jobs = JobHub()
        base = Path.cwd()
        self._data_dir = Path(data_dir) if data_dir is not None else base / "data"
        self._cache_dir = Path(cache_dir) if cache_dir is not None else base / "cache"
        self._launcher_version = launcher_version or _launcher_version()
        self._closed = False

    # ── basic properties ─────────────────────────────────────────────────

    @property
    def launcher_version(self) -> str:
        return self._launcher_version

    @property
    def data_dir(self) -> Path:
        return self._data_dir

    @property
    def home_dir(self) -> Path:
        """The self-contained home root (``~/.yora/trellis``); alias of :attr:`data_dir`."""
        return self._data_dir

    @property
    def cache_dir(self) -> Path:
        return self._cache_dir

    @property
    def control_lock(self) -> threading.Lock:
        """The short global control lock (kernel modules only)."""
        return self._control

    @property
    def publication(self) -> Publication:
        """The current immutable control-plane snapshot."""
        return self._publication

    @property
    def lanes(self) -> LaneHub:
        return self._lanes

    @property
    def job_registry(self) -> JobHub:
        """Kernel view of active plugin job pools (HTTP/T3 diagnostics)."""
        return self._jobs

    def plugin_data_dir(self, plugin_id: str | None = None) -> Path:
        """Private, persistent data directory of one plugin (created on demand)."""
        target = self.plugin_id if plugin_id is None else plugin_id
        if target is None:
            raise PluginError(
                "ctx.plugin_data_dir() needs a plugin id outside a plugin apply() scope",
                details={"field": "plugin_id"},
            )
        validate_plugin_id(target, field="plugin_id")
        directory = self._data_dir / "plugin-data" / target
        directory.mkdir(parents=True, exist_ok=True)
        return directory

    @property
    def reload_queue(self) -> ReloadQueue:
        return self._queue

    @property
    def events(self) -> EventRegistry:
        """The raw registry (kernel/loader diagnostics); plugins use ``on``/``emit``."""
        return self._events

    @property
    def plugin_id(self) -> str | None:
        """Plugin id while an internal activation scope is installed."""
        return getattr(self._local, "plugin_id", None)

    @property
    def closed(self) -> bool:
        with self._control:
            return self._closed

    # ── publication writes (loader/kernel modules) ───────────────────────

    def set_plugin_views_locked(self, views: Mapping[str, PluginView]) -> None:
        """Replace the plugin half of the publication; caller holds ControlLock."""
        self._publication = replace(
            self._publication,
            plugins=MappingProxyType(dict(views)),
        )

    def set_plugin_view(self, plugin_id: str, view: PluginView) -> None:
        with self._control:
            views = dict(self._publication.plugins)
            views[plugin_id] = view
            self._publication = replace(
                self._publication, plugins=MappingProxyType(views)
            )

    def remove_plugin_view(self, plugin_id: str) -> None:
        with self._control:
            views = dict(self._publication.plugins)
            views.pop(plugin_id, None)
            self._publication = replace(
                self._publication, plugins=MappingProxyType(views)
            )

    # ── kernel reserved services ─────────────────────────────────────────

    @property
    def config(self) -> ConfigService:
        return cast("ConfigService", self._kernel_service("config"))

    @property
    def plugins(self) -> PluginManager:
        return cast("PluginManager", self._kernel_service("plugins"))

    @property
    def http(self) -> HttpHost:
        return cast("HttpHost", self._kernel_service("http"))

    @property
    def paths(self) -> PathsService:
        return cast("PathsService", self._kernel_service("paths"))

    @property
    def webui(self) -> WebUIHost:
        return cast("WebUIHost", self._kernel_service("webui"))

    @property
    def themes(self) -> ThemeService:
        return cast("ThemeService", self._kernel_service("themes"))

    def _kernel_service(self, key: str) -> Any:
        service = self.get(key)
        if service is None:
            raise ServiceUnavailableError(
                f"kernel service {key!r} is not assembled yet",
                details={"key": key},
            )
        return service

    def provide_kernel(
        self, key: ServiceKey, service: object, *, priority: int = KERNEL_PRIORITY
    ) -> Disposer:
        """Register a kernel-reserved service (bootstrap only, owner ``kernel``)."""
        if key not in RESERVED_SERVICE_KEYS:
            raise PluginError(
                f"{key!r} is not a kernel-reserved key; use provide() instead",
                details={"key": key},
            )
        return self._add_provider(
            key,
            KERNEL_OWNER,
            service,
            priority=priority,
            adopt_stack=None,
            generation=None,
            check_reserved=False,
        )

    # ── service access ───────────────────────────────────────────────────

    @overload
    def get(self, key: Literal["config"]) -> ConfigService | None: ...
    @overload
    def get(self, key: Literal["plugins"]) -> PluginManager | None: ...
    @overload
    def get(self, key: Literal["http"]) -> HttpHost | None: ...
    @overload
    def get(self, key: Literal["paths"]) -> PathsService | None: ...
    @overload
    def get(self, key: Literal["webui"]) -> WebUIHost | None: ...
    @overload
    def get(self, key: Literal["themes"]) -> ThemeService | None: ...
    @overload
    def get(self, key: ServiceKey) -> Any | None: ...

    def get(self, key: ServiceKey) -> Any | None:
        """Return the winner from one publication snapshot; ``None`` when absent."""
        view = self._publication.services.get(key)
        if view is None:
            return None
        provider = view.winner()
        return None if provider is None else provider.service

    @overload
    def require(self, key: Literal["config"]) -> ConfigService: ...
    @overload
    def require(self, key: Literal["plugins"]) -> PluginManager: ...
    @overload
    def require(self, key: Literal["http"]) -> HttpHost: ...
    @overload
    def require(self, key: Literal["paths"]) -> PathsService: ...
    @overload
    def require(self, key: Literal["webui"]) -> WebUIHost: ...
    @overload
    def require(self, key: Literal["themes"]) -> ThemeService: ...
    @overload
    def require(self, key: ServiceKey) -> Any: ...

    def require(self, key: ServiceKey) -> Any:
        """Return the winner, checking it against its protocol (contract drift)."""
        service = self.get(key)
        if service is None:
            raise ServiceUnavailableError(
                f"service {key!r} is not available",
                details={"key": key},
            )
        protocol = service_protocols().get(key)
        if protocol is not None:
            try:
                matches = isinstance(service, protocol)
            except TypeError:  # pragma: no cover - non runtime-checkable protocol
                matches = True
            if not matches:
                record = self.service_record(key) or ServiceRecord(key=key)
                raise ServiceMismatchError(
                    f"service {key!r} provided by {record.winner!r} does not "
                    f"satisfy {protocol.__name__}",
                    details={"key": key, "protocol": protocol.__name__},
                )
        return service

    # ── control-plane effective priority overrides ───────────────────────
    #
    # ``PLUGIN.priority`` remains the declared default.  The workbench control
    # plane may install a per-plugin override; every ``provide`` from that plugin
    # (and the Loader's ordering) then uses the effective value.  These methods
    # are for the control plane and tests only — they are deliberately not on
    # ``PluginContext`` and not exported by ``trellis.sdk``.

    def priority_overrides(self) -> dict[str, int]:
        """Snapshot ``{plugin_id: priority}`` of active overrides."""
        with self._control:
            return dict(self._priority_overrides)

    def priority_override(self, plugin_id: str) -> int | None:
        if plugin_id in RESERVED_OWNER_IDS:
            return None
        with self._control:
            return self._priority_overrides.get(plugin_id)

    def effective_priority(self, plugin_id: str, declared: int) -> int:
        """Return the override for ``plugin_id`` when present, else ``declared``."""
        if plugin_id in RESERVED_OWNER_IDS:
            return declared
        with self._control:
            return self._priority_overrides.get(plugin_id, declared)

    def set_priority_overrides(self, overrides: Mapping[str, int]) -> None:
        """Replace the whole override table atomically.

        Every id/value is validated before the table is swapped, so a bad
        entry leaves the previous table untouched.  Existing provider records
        keep the priority captured when they registered; callers are expected
        to reload affected plugins (the workbench service does).
        """
        validated: dict[str, int] = {}
        for plugin_id, priority in overrides.items():
            validate_plugin_id(plugin_id)
            if plugin_id in RESERVED_OWNER_IDS:
                raise PluginError(
                    f"priority override for reserved owner {plugin_id!r} is not allowed",
                    details={
                        "plugin_id": plugin_id,
                        "field": "priority",
                        "reason": "reserved_owner",
                    },
                )
            if not isinstance(priority, int) or isinstance(priority, bool):
                raise PluginError(
                    f"plugin {plugin_id!r}: priority must be an int, got {priority!r}",
                    details={"plugin_id": plugin_id, "field": "priority"},
                )
            self._validate_priority(priority, owner=plugin_id)
            validated[plugin_id] = priority
        with self._control:
            self._priority_overrides = validated

    def clear_priority_overrides(self) -> None:
        with self._control:
            self._priority_overrides = {}

    def provide(self, key: ServiceKey, service: object, *, priority: int = 0) -> Disposer:
        """Register ``service`` for ``key`` and re-elect that key.

        Raw kernel/tests path: ownership comes from the installed internal
        activation scope.  Plugins receive a :class:`PluginContext` instead.
        """
        validate_service_key(key)
        if key in RESERVED_SERVICE_KEYS:
            raise ReservedServiceError(
                f"service key {key!r} is reserved for the kernel and cannot be provided "
                "by a plugin",
                details={"key": key},
            )
        owner = self.plugin_id or "app"
        generation = getattr(self._local, "generation", None)
        self._validate_priority(priority, owner=owner)
        return self._add_provider(
            key,
            owner,
            service,
            priority=priority,
            adopt_stack=self.current_stack(),
            generation=generation,
            check_reserved=False,
        )

    def _add_provider(
        self,
        key: ServiceKey,
        owner: str,
        service: object,
        *,
        priority: int,
        adopt_stack: EffectStack | None,
        generation: int | None,
        check_reserved: bool,
    ) -> Disposer:
        if check_reserved and key in RESERVED_SERVICE_KEYS:
            raise ReservedServiceError(
                f"service key {key!r} is reserved for the kernel and cannot be provided "
                "by a plugin",
                details={"key": key},
            )
        with self._control:
            view = self._publication.services.get(key)
            providers = list(view.providers) if view is not None else []
            if any(provider.plugin_id == owner for provider in providers):
                raise PluginError(
                    f"plugin {owner!r} already provides {key!r}; a plugin may register "
                    "a key only once",
                    details={"plugin_id": owner, "key": key},
                )
            load_order = self._load_orders.get(owner)
            if load_order is None:
                load_order = next(self._auto_order)
            effective_priority = (
                priority
                if owner in RESERVED_OWNER_IDS
                else self._priority_overrides.get(owner, priority)
            )
            provider = ProviderView(
                key=key,
                plugin_id=owner,
                service=service,
                priority=effective_priority,
                load_order=load_order,
                sequence=next(self._sequence),
                generation=generation,
            )
            providers.append(provider)
            previous_winner = view.record.winner if view is not None else None
            record = self._publish_service_locked(key, providers, emit=True)
            preempt_owner = (
                previous_winner
                if key == "webui"
                and record.winner == owner
                and previous_winner not in (None, owner)
                else None
            )

        # T1b compatibility bridge for replaceable UIs: the old winner owns the
        # page routes until its async ``service/elect`` listener removes them.
        # Let that lane catch up before the new UI mounts its own routes; T1c
        # replaces this with a commit-time contribution table.
        if preempt_owner is not None and not self._lanes.wait_idle(
            preempt_owner, timeout=5.0
        ):
            logger.warning(
                "webui preemption listener did not finish in time previous=%s new=%s",
                preempt_owner,
                owner,
            )

        def unregister() -> None:
            with self._control:
                current = self._publication.services.get(key)
                existing = list(current.providers) if current is not None else []
                remaining = [item for item in existing if item != provider]
                if len(remaining) == len(existing):
                    return
                self._publish_service_locked(key, remaining, emit=True)

        if adopt_stack is not None:
            return adopt_stack.add(unregister)
        return self._adopt(unregister)

    def services(self) -> Mapping[ServiceKey, ServiceRecord]:
        """Read-only snapshot ``{key: ServiceRecord}`` from one publication."""
        publication = self._publication
        return {
            key: view.record.model_copy(deep=True)
            for key, view in publication.services.items()
        }

    def service_record(self, key: ServiceKey) -> ServiceRecord | None:
        view = self._publication.services.get(key)
        return view.record.model_copy(deep=True) if view is not None else None

    def elections(self) -> dict[ServiceKey, ServiceRecord]:
        """Last election per key (seeded into ``ctx.plugins`` override chains)."""
        return {key: record.model_copy(deep=True) for key, record in self.services().items()}

    def _publish_service_locked(
        self, key: ServiceKey, providers: list[ProviderView], *, emit: bool
    ) -> ServiceRecord:
        ordered = sorted(
            providers,
            key=lambda item: (-item.priority, item.load_order, item.sequence),
        )
        winner = ordered[0] if ordered else None
        record = ServiceRecord(
            key=key,
            winner=winner.plugin_id if winner is not None else None,
            candidates=[
                ServiceCandidate(
                    plugin_id=provider.plugin_id,
                    priority=provider.priority,
                    load_order=provider.load_order,
                    state="active" if provider is winner else "overridden",
                )
                for provider in ordered
            ],
        )
        services = dict(self._publication.services)
        if providers:
            services[key] = ServiceView(key=key, record=record, providers=tuple(providers))
        else:
            services.pop(key, None)
        self._publication = replace(
            self._publication, services=MappingProxyType(services)
        )
        if winner is not None:
            for provider in ordered[1:]:
                if provider.priority == winner.priority:
                    self._add_diagnostic_locked(
                        provider.plugin_id,
                        "W-AMBIGUOUS-PRIORITY",
                        f"service {key!r}: equal priority {provider.priority} with "
                        f"{winner.plugin_id!r}; the earlier load_order wins — declare a "
                        "distinct priority to make the override explicit",
                        details={
                            "key": key,
                            "winner": winner.plugin_id,
                            "priority": provider.priority,
                        },
                    )
        if emit:
            self._dispatch_control_locked("service/elect", record)
        return record

    # ── load order / owner activation ────────────────────────────────────

    def set_load_order(self, plugin_id: str, load_order: int) -> None:
        """Tell the registry the deterministic load index of ``plugin_id``."""
        with self._control:
            self._load_orders[plugin_id] = int(load_order)
            for key in sorted(self._publication.services):
                view = self._publication.services[key]
                changed = [
                    replace(provider, load_order=int(load_order))
                    if provider.plugin_id == plugin_id
                    else provider
                    for provider in view.providers
                ]
                if changed != list(view.providers):
                    self._publish_service_locked(key, changed, emit=True)

    def load_order_of(self, plugin_id: str) -> int | None:
        with self._control:
            return self._load_orders.get(plugin_id)

    def open_activation(
        self, plugin_id: str, generation: int, stack: EffectStack, *, lane_id: str | None = None
    ) -> None:
        """Install the current activation of one plugin (lane worker only)."""
        with self._control:
            if self._closed:
                raise ActivationClosedError(
                    f"plugin {plugin_id!r} activation rejected: context is closed",
                    details={"plugin_id": plugin_id},
                )
            existing = self._activations.get(plugin_id)
            if existing is not None and existing.open:
                raise ActivationScopeError(
                    f"plugin {plugin_id!r} already has an open activation",
                    details={"plugin_id": plugin_id},
                )
            self._activations[plugin_id] = _Activation(
                plugin_id=plugin_id,
                generation=generation,
                stack=stack,
                lane_id=lane_id or plugin_id,
            )
        # The job pool is bound to the same generation.  Opening it is cheap and
        # does not start workers; a failed apply closes it through close_activation.
        try:
            self._jobs.open(plugin_id, generation)
        except BaseException:
            with self._control:
                current = self._activations.get(plugin_id)
                if current is not None and current.generation == generation:
                    current.open = False
            raise

    def close_activation(self, plugin_id: str, generation: int | None = None) -> None:
        closing_generation: int | None = None
        with self._control:
            current = self._activations.get(plugin_id)
            if current is None:
                return
            if generation is not None and current.generation != generation:
                return
            current.open = False
            closing_generation = current.generation
        # Cancel queued/running jobs and wait briefly for cooperative workers.
        # This deliberately happens outside ControlLock and before plugin-owned
        # disposers run, so jobs cannot use services after teardown starts.
        if closing_generation is not None:
            self._jobs.close(plugin_id, closing_generation)

    def validate_activation(
        self, plugin_id: str, generation: int, operation: str = "register"
    ) -> None:
        """Reject registrations/teardown writes from bare or stale threads."""
        lane = self._lanes.current_lane()
        if lane != plugin_id:
            raise ActivationScopeError(
                f"plugin {plugin_id!r} may not call {operation}() off its execution lane",
                details={
                    "plugin_id": plugin_id,
                    "operation": operation,
                    "thread": threading.current_thread().name,
                },
            )
        with self._control:
            current = self._activations.get(plugin_id)
            if current is None or not current.open or current.generation != generation:
                raise ActivationClosedError(
                    f"plugin {plugin_id!r} has no open activation for {operation}() "
                    f"(generation {generation})",
                    details={
                        "plugin_id": plugin_id,
                        "operation": operation,
                        "generation": generation,
                    },
                )

    def activation_stack(self, plugin_id: str, generation: int) -> EffectStack | None:
        with self._control:
            current = self._activations.get(plugin_id)
            if current is None or current.generation != generation or not current.open:
                return None
            return current.stack

    def plugin_context(
        self, plugin_id: str, generation: int, stack: EffectStack
    ) -> PluginContext:
        from .plugin_context import PluginContext

        return PluginContext(self, plugin_id, generation, stack)

    # ── events ───────────────────────────────────────────────────────────

    def _new_subscription(
        self,
        event: str,
        callback: Callable[..., Any],
        *,
        owner: str,
        generation: int | None,
    ) -> _Subscription:
        return _Subscription(
            token=next(self._subscription_tokens),
            event=event,
            owner=owner,
            generation=generation,
            callback=callback,
        )

    def _register_listener(
        self,
        event: str,
        callback: Callable[..., Any],
        *,
        prepend: bool,
        owner: str,
        generation: int | None,
    ) -> Disposer:
        if not event or not isinstance(event, str):
            raise ValueError("event name must be a non-empty string")
        if not callable(callback):
            raise TypeError("event listener must be callable")
        subscription = self._new_subscription(
            event, callback, owner=owner, generation=generation
        )
        with self._control:
            if self._closed:
                raise ActivationClosedError(
                    f"cannot subscribe to {event!r}: context is closed",
                    details={"event": event, "plugin_id": owner},
                )
            if event in CONTROL_EVENTS:
                bucket = self._control_subs.setdefault(event, [])
                if prepend:
                    bucket.insert(0, subscription)
                else:
                    bucket.append(subscription)
            else:
                bucket = self._normal_subs.setdefault(event, [])
                wrapper = subscription.wrapper = _normal_wrapper(subscription)
                self._events.on(event, wrapper, prepend=prepend)
                if prepend:
                    bucket.insert(0, subscription)
                else:
                    bucket.append(subscription)
        return self._listener_disposer(subscription)

    def _listener_disposer(self, subscription: _Subscription) -> Disposer:
        def dispose() -> None:
            subscription.close()
            with self._control:
                if subscription.event in CONTROL_EVENTS:
                    bucket = self._control_subs.get(subscription.event, [])
                    if subscription in bucket:
                        bucket.remove(subscription)
                    if not bucket:
                        self._control_subs.pop(subscription.event, None)
                else:
                    bucket = self._normal_subs.get(subscription.event, [])
                    if subscription in bucket:
                        bucket.remove(subscription)
                    if not bucket:
                        self._normal_subs.pop(subscription.event, None)
                    wrapper = subscription.wrapper
                    if wrapper is not None:
                        self._events.off(subscription.event, wrapper)

        return dispose

    def on(self, event: str, callback: Callable[..., Any], *, prepend: bool = False) -> Disposer:
        owner = self.plugin_id or "app"
        generation = getattr(self._local, "generation", None)
        disposer = self._register_listener(
            event, callback, prepend=prepend, owner=owner, generation=generation
        )
        return self._adopt(disposer)

    def off(self, event: str, callback: Callable[..., Any]) -> None:
        matched: list[_Subscription] = []
        with self._control:
            if event in CONTROL_EVENTS:
                bucket = self._control_subs.get(event, [])
            else:
                bucket = self._normal_subs.get(event, [])
            for subscription in list(bucket):
                if subscription.callback is callback:
                    subscription.close()
                    bucket.remove(subscription)
                    matched.append(subscription)
            if not bucket:
                if event in CONTROL_EVENTS:
                    self._control_subs.pop(event, None)
                else:
                    self._normal_subs.pop(event, None)
            if event not in CONTROL_EVENTS:
                for subscription in matched:
                    wrapper = subscription.wrapper
                    if wrapper is not None:
                        self._events.off(event, wrapper)

    def observe_control(self, event: str, callback: Callable[[Any], Any]) -> Disposer:
        """Register a kernel-internal, synchronous control observer.

        Only kernel modules use this.  The callback runs while ``ControlLock`` is
        held and therefore must not call plugin code, I/O, or acquire ControlLock
        indirectly (for example through :meth:`loader.state` on the locking path).
        """
        if not callable(callback):
            raise TypeError("control observer must be callable")
        with self._control:
            bucket = self._control_observers.setdefault(event, [])
            bucket.append(callback)

        def dispose() -> None:
            with self._control:
                bucket = self._control_observers.get(event, [])
                if callback in bucket:
                    bucket.remove(callback)
                if not bucket:
                    self._control_observers.pop(event, None)

        return dispose

    def emit(self, event: str, payload: Any = None) -> None:
        if event in CONTROL_EVENTS:
            self._emit_control(event, payload)
            return
        self._events.emit(event, payload)

    def _emit_control(self, event: str, payload: Any) -> None:
        with self._control:
            self._dispatch_control_locked(event, payload)

    def _dispatch_control_locked(self, event: str, payload: Any) -> None:
        sequence = next(self._control_sequence)
        for observer in list(self._control_observers.get(event, ())):
            try:
                observer(payload)
            except BaseException:
                logger.exception(
                    "control observer failed event=%s observer=%r", event, observer
                )
        for subscription in list(self._control_subs.get(event, ())):
            if not subscription.is_active():
                continue
            owner = subscription.owner or "app"

            def deliver(sub: _Subscription = subscription, data: Any = payload) -> Any:
                return sub.invoke((data,))

            try:
                dropped = self._lanes.enqueue_event(
                    owner,
                    deliver,
                    sequence=sequence,
                    event=event,
                    subscription=subscription,
                )
            except BaseException:
                logger.exception(
                    "control event could not be queued event=%s owner=%s", event, owner
                )
                continue
            for dropped_sequence, dropped_event in dropped:
                self._add_diagnostic_locked(
                    owner,
                    "W-CONTROL-EVENTS-DROPPED",
                    "control event mailbox overflow: dropped "
                    f"sequence {dropped_sequence} ({dropped_event})",
                    details={
                        "plugin_id": owner,
                        "event": dropped_event,
                        "dropped_sequence": dropped_sequence,
                        "mailbox_size": self._lanes.lane(owner).event_limit,
                    },
                )

    def waterfall(self, event: str, value: T, *args: Any) -> T:
        return self._events.waterfall(event, value, *args)

    def serial(self, event: str, value: T, *args: Any) -> T:
        return self._events.serial(event, value, *args)

    def bail(self, event: str, *args: Any) -> Any | None:
        return self._events.bail(event, *args)

    def parallel(self, event: str, *args: Any, timeout: float | None = None) -> None:
        self._events.parallel(event, *args, timeout=timeout)

    def has_listeners(self, event: str) -> bool:
        if event in CONTROL_EVENTS:
            with self._control:
                return any(
                    item.is_active() for item in self._control_subs.get(event, ())
                )
        return self._events.has_listeners(event)

    # ── effects / plugin scope ───────────────────────────────────────────

    def adopt(self, disposer: Disposer) -> Disposer:
        """Attach ``disposer`` to the current internal activation stack."""
        return self._adopt(disposer)

    def effect(self, setup: Callable[[], Disposer | None]) -> Disposer:
        """Run ``setup`` now and own the returned disposer until teardown."""
        if not callable(setup):
            raise TypeError("ctx.effect() expects a callable")
        disposer = setup()
        if disposer is None:
            return _noop
        if not callable(disposer):
            raise TypeError(
                "ctx.effect() setup must return None or a callable disposer, "
                f"got {type(disposer).__name__}"
            )
        stack = self.current_stack()
        if stack is None:
            return self._fallback_stack.add(disposer)
        return stack.add(disposer)

    def current_stack(self) -> EffectStack | None:
        """Effect stack of the current internal activation (``None`` outside)."""
        stack = getattr(self._local, "stack", None)
        return stack if isinstance(stack, EffectStack) else None

    def stack_for(self, plugin_id: str) -> EffectStack:
        """Get or create the effect stack owned by ``plugin_id``."""
        with self._control:
            stack = self._stacks.get(plugin_id)
            if stack is None:
                stack = EffectStack(owner=plugin_id)
                self._stacks[plugin_id] = stack
            return stack

    def bind_stack(self, plugin_id: str, stack: EffectStack) -> None:
        with self._control:
            self._stacks[plugin_id] = stack

    def drop_stack(self, plugin_id: str) -> None:
        with self._control:
            self._stacks.pop(plugin_id, None)

    @contextlib.contextmanager
    def plugin_scope(
        self,
        plugin_id: str,
        stack: EffectStack,
        *,
        generation: int | None = None,
    ) -> Iterator[EffectStack]:
        """Install the internal routing scope for one plugin activation.

        This is *not* the ownership authority: plugins receive a
        :class:`PluginContext` carrying plugin id + generation explicitly.  Raw
        kernel services still use this thread-local scope to attribute route or
        asset adoption.
        """
        previous_id = getattr(self._local, "plugin_id", None)
        previous_stack = getattr(self._local, "stack", None)
        previous_generation = getattr(self._local, "generation", None)
        self.bind_stack(plugin_id, stack)
        self._local.plugin_id = plugin_id
        self._local.stack = stack
        self._local.generation = generation
        try:
            yield stack
        finally:
            self._local.plugin_id = previous_id
            self._local.stack = previous_stack
            self._local.generation = previous_generation

    # ── UI-provider reservations (T1b intent) ────────────────────────────

    def reserve_ui_removal(self, plugin_id: str) -> Disposer:
        """Reserve a ``webui`` provider removal or refuse the last one."""
        with self._control:
            view = self._publication.plugins.get(plugin_id)
            providers: set[str] = set()
            for candidate_id, candidate in self._publication.plugins.items():
                meta = candidate.meta
                provides = tuple(getattr(meta, "provides", ()) or ())
                if candidate.enabled and "webui" in provides:
                    providers.add(candidate_id)
            if view is None:
                return _noop
            meta = view.meta
            provides = tuple(getattr(meta, "provides", ()) or ())
            if not view.enabled or "webui" not in provides:
                return _noop
            remaining = providers - set(self._publication.ui_removals) - {plugin_id}
            if not remaining:
                raise PluginRequiredError(
                    f"plugin {plugin_id!r} is the only enabled webui provider; "
                    "disabling it would leave the launcher without a UI",
                    details={
                        "plugin_id": plugin_id,
                        "reason": "only_ui_provider",
                        "hint": (
                            "启用或安装另一个提供 webui 的插件（以更高 priority 覆盖），"
                            "界面会切到新的 UI，之后才允许停用旧 UI"
                        ),
                    },
                )
            self._publication = replace(
                self._publication,
                ui_removals=self._publication.ui_removals | {plugin_id},
            )

        def release() -> None:
            with self._control:
                if not self._publication.ui_removals:
                    return
                self._publication = replace(
                    self._publication,
                    ui_removals=self._publication.ui_removals - {plugin_id},
                )

        return release

    def wait_idle(self, plugin_id: str, timeout: float = 5.0) -> bool:
        """Wait until one lane has no pending/running command (tests/shutdown)."""
        return self._lanes.wait_idle(plugin_id, timeout=timeout)

    # ── diagnostics ──────────────────────────────────────────────────────
    def add_diagnostic(
        self,
        plugin_id: str,
        code: str,
        message: str,
        *,
        level: Literal["info", "warning", "error"] = "warning",
        details: Mapping[str, Any] | None = None,
    ) -> None:
        with self._control:
            self._add_diagnostic_locked(
                plugin_id, code, message, level=level, details=details
            )

    def _add_diagnostic_locked(
        self,
        plugin_id: str,
        code: str,
        message: str,
        *,
        level: Literal["info", "warning", "error"] = "warning",
        details: Mapping[str, Any] | None = None,
    ) -> None:
        key = (plugin_id, code, message)
        if key in self._diagnostic_keys:
            return
        if len(self._diagnostics) >= 512:
            dropped = self._diagnostics.pop(0)
            self._diagnostic_keys.discard(
                (dropped["plugin_id"], dropped["code"], dropped["message"])
            )
        self._diagnostic_keys.add(key)
        self._diagnostics.append(
            {
                "plugin_id": plugin_id,
                "code": code,
                "level": level,
                "message": message,
                "details": dict(details or {}),
            }
        )

    def diagnostics(self, plugin_id: str | None = None) -> list[dict[str, Any]]:
        with self._control:
            items = [dict(item) for item in self._diagnostics]
        if plugin_id is None:
            return items
        return [item for item in items if item.get("plugin_id") == plugin_id]

    # ── lifecycle ────────────────────────────────────────────────────────

    def close(self, *, timeout: float = 3.0) -> None:
        """Drain the reload queue, dispose the app scope and stop lanes."""
        with self._control:
            if self._closed:
                return
            self._closed = True
            for bucket in self._control_subs.values():
                for subscription in bucket:
                    subscription.close()
            self._control_subs.clear()
            for bucket in self._normal_subs.values():
                for subscription in bucket:
                    subscription.close()
            self._normal_subs.clear()
            self._control_observers.clear()
        self._jobs.close_all(timeout=timeout)
        self._queue.drain(timeout)
        self._fallback_stack.dispose()
        self._events.clear()
        self._lanes.close(timeout=timeout)

    # ── internals ────────────────────────────────────────────────────────

    def _validate_priority(self, priority: int, *, owner: str) -> None:
        if not isinstance(priority, int) or isinstance(priority, bool):
            raise PluginError(
                f"plugin {owner!r}: priority must be an int, got {priority!r}",
                details={"plugin_id": owner, "field": "priority"},
            )
        if priority == KERNEL_PRIORITY:
            raise PluginError(
                f"plugin {owner!r}: priority {KERNEL_PRIORITY} is reserved for the kernel",
                details={"plugin_id": owner, "field": "priority"},
            )
        if not PRIORITY_MIN <= priority <= PRIORITY_MAX:
            raise PluginError(
                f"plugin {owner!r}: priority must be within "
                f"{PRIORITY_MIN}..{PRIORITY_MAX}, got {priority}",
                details={"plugin_id": owner, "field": "priority"},
            )

    def _adopt(self, disposer: Disposer) -> Disposer:
        """Attach ``disposer`` to the current internal activation stack."""
        stack = self.current_stack()
        if stack is None:
            return disposer
        return stack.add(disposer)


def _normal_wrapper(subscription: _Subscription) -> Callable[..., Any]:
    def wrapper(*args: Any) -> Any:
        return subscription.invoke(args)

    return wrapper


def _noop() -> None:
    """A disposer that does nothing (``ctx.effect`` returned ``None``)."""


def _launcher_version() -> str:
    try:
        from .. import __version__

        return str(__version__)
    except Exception:  # pragma: no cover - defensive
        return "0.0.0"
