"""Per-plugin activation context facade (T1b).

``PluginContext`` carries plugin id + activation generation explicitly instead of
relying on "whatever thread-local happens to be installed".  Reads may happen on
any thread and use one immutable Publication snapshot.  Registration/teardown
writes (``provide`` / ``on`` / ``off`` / ``effect`` / ``adopt``) are only allowed
on the owning plugin's execution lane for the current, open generation.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping
from pathlib import Path
from typing import TYPE_CHECKING, Any, TypeVar

from .effect import Disposer, EffectStack
from .errors import ReservedServiceError
from .plugin import validate_service_key

if TYPE_CHECKING:  # pragma: no cover - typing only
    from ..services.config import ConfigService
    from ..services.http import HttpHost
    from ..services.paths import PathsService
    from ..services.plugins import PluginManager
    from ..services.themes import ThemeService
    from ..services.webui import WebUIHost
    from .context import Context, ReloadQueue, ServiceRecord
    from .jobs import PluginJobs

__all__ = ["PluginContext"]

T = TypeVar("T")


class PluginContext:
    """Facade passed to ``apply(ctx, config)`` for one plugin activation."""

    def __init__(
        self,
        ctx: Context,
        plugin_id: str,
        generation: int,
        stack: EffectStack,
    ) -> None:
        self._ctx = ctx
        self._plugin_id = plugin_id
        self._generation = generation
        self._stack = stack

    # ── identity / basic properties ───────────────────────────────────────

    @property
    def plugin_id(self) -> str:
        return self._plugin_id

    @property
    def generation(self) -> int:
        return self._generation

    @property
    def launcher_version(self) -> str:
        return self._ctx.launcher_version

    @property
    def data_dir(self) -> Path:
        return self._ctx.data_dir

    @property
    def home_dir(self) -> Path:
        return self._ctx.home_dir

    @property
    def cache_dir(self) -> Path:
        return self._ctx.cache_dir

    @property
    def closed(self) -> bool:
        return self._ctx.closed

    @property
    def reload_queue(self) -> ReloadQueue:
        return self._ctx.reload_queue

    @property
    def jobs(self) -> PluginJobs:
        """Managed background jobs bound to this plugin activation."""

        def run_on_lane(fn: Callable[[], Any], name: str) -> Any:
            def guarded() -> Any:
                self._ctx.validate_activation(
                    self._plugin_id, self._generation, operation=name
                )
                return fn()

            return self._ctx.lanes.submit_lifecycle(
                self._plugin_id, guarded, operation=name
            )

        return self._ctx.job_registry.bind(
            self._plugin_id, self._generation, lane_runner=run_on_lane
        )

    @property
    def config(self) -> ConfigService:
        return self._ctx.config

    @property
    def plugins(self) -> PluginManager:
        return self._ctx.plugins

    @property
    def http(self) -> HttpHost:
        return self._ctx.http

    @property
    def paths(self) -> PathsService:
        return self._ctx.paths

    @property
    def webui(self) -> WebUIHost:
        return self._ctx.webui

    @property
    def themes(self) -> ThemeService:
        return self._ctx.themes

    # ── reads (any thread, immutable snapshot) ────────────────────────────

    def get(self, key: str) -> Any | None:
        return self._ctx.get(key)

    def require(self, key: str) -> Any:
        return self._ctx.require(key)

    def services(self) -> Mapping[str, ServiceRecord]:
        return self._ctx.services()

    def service_record(self, key: str) -> ServiceRecord | None:
        return self._ctx.service_record(key)

    def elections(self) -> dict[str, ServiceRecord]:
        return self._ctx.elections()

    def has_listeners(self, event: str) -> bool:
        return self._ctx.has_listeners(event)

    def plugin_data_dir(self, plugin_id: str | None = None) -> Path:
        return self._ctx.plugin_data_dir(plugin_id or self._plugin_id)

    # ── event dispatch (synchronous extension points keep their contract) ─

    def emit(self, event: str, payload: Any = None) -> None:
        self._ctx.emit(event, payload)

    def waterfall(self, event: str, value: T, *args: Any) -> T:
        return self._ctx.waterfall(event, value, *args)

    def serial(self, event: str, value: T, *args: Any) -> T:
        return self._ctx.serial(event, value, *args)

    def bail(self, event: str, *args: Any) -> Any | None:
        return self._ctx.bail(event, *args)

    def parallel(self, event: str, *args: Any, timeout: float | None = None) -> None:
        self._ctx.parallel(event, *args, timeout=timeout)

    # ── writes: owning lane + current generation only ─────────────────────

    def _writable(self, operation: str) -> None:
        self._ctx.validate_activation(
            self._plugin_id, self._generation, operation=operation
        )

    def provide(self, key: str, service: object, *, priority: int = 0) -> Disposer:
        self._writable("provide")
        validate_service_key(key)
        if key in self._ctx_reserved_keys():
            raise ReservedServiceError(
                f"service key {key!r} is reserved for the kernel and cannot be provided "
                "by a plugin",
                details={"key": key},
            )
        self._ctx._validate_priority(priority, owner=self._plugin_id)
        return self._ctx._add_provider(
            key,
            self._plugin_id,
            service,
            priority=priority,
            adopt_stack=self._stack,
            generation=self._generation,
            check_reserved=True,
        )

    def on(
        self, event: str, callback: Callable[..., Any], *, prepend: bool = False
    ) -> Disposer:
        self._writable("on")
        disposer = self._ctx._register_listener(
            event,
            callback,
            prepend=prepend,
            owner=self._plugin_id,
            generation=self._generation,
        )
        return self._stack.add(disposer)

    def off(self, event: str, callback: Callable[..., Any]) -> None:
        self._writable("off")
        self._ctx.off(event, callback)

    def effect(self, setup: Callable[[], Disposer | None]) -> Disposer:
        self._writable("effect")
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
        return self._stack.add(disposer)

    def adopt(self, disposer: Disposer) -> Disposer:
        self._writable("adopt")
        if not callable(disposer):
            raise TypeError("ctx.adopt() expects a callable disposer")
        return self._stack.add(disposer)

    # ── internals ─────────────────────────────────────────────────────────

    def _ctx_reserved_keys(self) -> frozenset[str]:
        from .context import RESERVED_SERVICE_KEYS

        return RESERVED_SERVICE_KEYS

    def __repr__(self) -> str:  # pragma: no cover - debugging aid
        return (
            f"PluginContext(plugin_id={self._plugin_id!r}, "
            f"generation={self._generation})"
        )


def _noop() -> None:
    """Disposer for ``effect()`` when the setup returned ``None``."""
