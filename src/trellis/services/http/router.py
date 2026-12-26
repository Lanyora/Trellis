"""Per-owner route table and the router handed to plugins.

Part of the :mod:`trellis.services.http` package.  Matching order is
``exact`` → longest ``prefix`` → fallback (``docs/http-api.md`` §1.2).
"""

from __future__ import annotations

import contextlib
import logging
import re
import threading
from dataclasses import dataclass
from typing import TYPE_CHECKING, Literal, cast
from urllib.parse import unquote

from ...kernel.effect import Disposer
from ...kernel.errors import PluginError, TrellisError
from .contract import Handler

if TYPE_CHECKING:  # pragma: no cover - typing only
    from ...kernel.context import Context

logger = logging.getLogger("trellis.services.http")

# ── route table ──────────────────────────────────────────────────────────────

_PATH_PARAM_RE = re.compile(r"\{([a-zA-Z_][a-zA-Z0-9_]*)\}")
_ROUTE_PARAM_NAME_RE = re.compile(r"^[a-z][a-z0-9_]*$")


@dataclass
class _Route:
    owner: str
    method: str
    path: str
    handler: Handler
    match: Literal["exact", "prefix"]
    normalized: str
    regex: re.Pattern[str] | None = None
    param_names: tuple[str, ...] = ()


def _normalize_path(path: str) -> tuple[str, re.Pattern[str] | None, tuple[str, ...]]:
    """Validate ``path`` and build its normalized key + regex for ``{param}``."""
    if not isinstance(path, str) or not path.startswith("/"):
        raise ValueError(f"route path must be absolute and start with '/': {path!r}")
    if "?" in path or "#" in path:
        raise ValueError(f"route path must not contain a query or fragment: {path!r}")
    parameter_names: list[str] = []

    def replace(match: re.Match[str]) -> str:
        name = match.group(1)
        if not _ROUTE_PARAM_NAME_RE.match(name):
            raise ValueError(
                f"route parameter {{{name}}} must match {_ROUTE_PARAM_NAME_RE.pattern}"
            )
        if name in parameter_names:
            raise ValueError(f"duplicate route parameter {{{name}}} in {path!r}")
        parameter_names.append(name)
        return f"(?P<{name}>[^/]+)"

    if re.search(r"[{}]", _PATH_PARAM_RE.sub("", path)):
        raise ValueError(f"malformed route path: {path!r}")
    pattern = "^" + _PATH_PARAM_RE.sub(replace, path) + "$"
    normalized = _PATH_PARAM_RE.sub("{}", path)
    if not parameter_names:
        return path, None, ()
    return normalized, re.compile(pattern), tuple(parameter_names)


class _RouteTable:
    """The single, owner-agnostic route table shared by every router."""

    def __init__(self) -> None:
        self._lock = threading.RLock()
        self._static: dict[str, dict[str, _Route]] = {}
        self._dynamic: list[_Route] = []
        self._prefix: list[_Route] = []
        self._fallback: _Route | None = None

    # ── mutation ─────────────────────────────────────────────────────────

    def add(self, route: _Route) -> None:
        with self._lock:
            if route.match == "prefix":
                for existing in self._prefix:
                    if existing.method == route.method and existing.path == route.path:
                        raise _conflict(route, existing)
                self._prefix.append(route)
                self._prefix.sort(key=lambda item: (-len(item.path), item.path))
                return
            if route.regex is None:
                bucket = self._static.setdefault(route.path, {})
                existing_route = bucket.get(route.method)
                if existing_route is not None:
                    raise _conflict(route, existing_route)
                bucket[route.method] = route
                return
            for existing in self._dynamic:
                if existing.method == route.method and existing.normalized == route.normalized:
                    raise _conflict(route, existing)
            self._dynamic.append(route)

    def remove(self, route: _Route) -> None:
        with self._lock:
            if route.match == "prefix":
                with contextlib.suppress(ValueError):
                    self._prefix.remove(route)
                return
            if route.regex is None:
                bucket = self._static.get(route.path)
                if bucket is not None:
                    bucket.pop(route.method, None)
                    if not bucket:
                        self._static.pop(route.path, None)
                return
            with contextlib.suppress(ValueError):
                self._dynamic.remove(route)

    def set_fallback(self, route: _Route) -> None:
        with self._lock:
            if self._fallback is not None:
                raise _conflict(route, self._fallback)
            self._fallback = route

    def clear_fallback(self, route: _Route) -> None:
        with self._lock:
            if self._fallback is route:
                self._fallback = None

    def remove_owner(self, owner: str) -> None:
        with self._lock:
            for bucket in list(self._static.values()):
                for method, route in list(bucket.items()):
                    if route.owner == owner:
                        del bucket[method]
            for path in [key for key, value in self._static.items() if not value]:
                self._static.pop(path, None)
            self._dynamic = [route for route in self._dynamic if route.owner != owner]
            self._prefix = [route for route in self._prefix if route.owner != owner]
            if self._fallback is not None and self._fallback.owner == owner:
                self._fallback = None

    # ── lookup ───────────────────────────────────────────────────────────

    def count(self) -> int:
        with self._lock:
            total = sum(len(bucket) for bucket in self._static.values())
            total += len(self._dynamic) + len(self._prefix)
            if self._fallback is not None:
                total += 1
            return total

    def routes(self) -> list[_Route]:
        with self._lock:
            found = [route for bucket in self._static.values() for route in bucket.values()]
            found.extend(self._dynamic)
            found.extend(self._prefix)
            if self._fallback is not None:
                found.append(self._fallback)
            return found

    def resolve(
        self, method: str, path: str
    ) -> tuple[_Route | None, dict[str, str], list[str]]:
        """Return ``(route, path_params, allowed_methods)``."""
        with self._lock:
            allowed: list[str] = []
            bucket = self._static.get(path)
            if bucket:
                route = bucket.get(method)
                if route is not None:
                    return route, {}, []
                allowed.extend(bucket.keys())
            for route in self._dynamic:
                match = route.regex.fullmatch(path) if route.regex is not None else None
                if match is None:
                    continue
                if route.method != method:
                    allowed.append(route.method)
                    continue
                params = {
                    name: unquote(value) for name, value in match.groupdict().items()
                }
                return route, params, []
            for route in self._prefix:
                if not _prefix_matches(route.path, path):
                    continue
                if route.method != method:
                    allowed.append(route.method)
                    continue
                return route, {}, []
            if allowed:
                return None, {}, sorted(set(allowed))
            return None, {}, []

    @property
    def fallback(self) -> _Route | None:
        with self._lock:
            return self._fallback


def _prefix_matches(prefix: str, path: str) -> bool:
    if prefix.endswith("/"):
        return path.startswith(prefix)
    return path == prefix or path.startswith(prefix + "/")


def _conflict(route: _Route, existing: _Route) -> TrellisError:

    return PluginError(
        f"route conflict: {route.method} {route.path} (owner={route.owner!r}) is already "
        f"registered by owner={existing.owner!r}",
        details={
            "method": route.method,
            "path": route.path,
            "owner": route.owner,
            "existing_owner": existing.owner,
            "code": "conflict",
        },
    )


class HttpRouter:
    """An owner-scoped view over :class:`_RouteTable`."""

    def __init__(
        self,
        table: _RouteTable,
        owner: str,
        *,
        ctx: Context | None = None,
    ) -> None:
        self.owner = owner
        self._table = table
        self._ctx = ctx
        self._lock = threading.RLock()
        self._routes: list[_Route] = []
        self._fallback: _Route | None = None
        self._disposed = False

    # ── registration ─────────────────────────────────────────────────────

    def route(
        self,
        method: str,
        path: str,
        handler: Handler,
        *,
        match: Literal["exact", "prefix"] = "exact",
    ) -> Disposer:
        if not callable(handler):
            raise TypeError("route handler must be callable")
        if match not in ("exact", "prefix"):
            raise ValueError(f"match must be 'exact' or 'prefix', got {match!r}")
        normalized, regex, param_names = _normalize_path(path)
        route = _Route(
            owner=self.owner,
            method=method.upper(),
            path=path,
            handler=handler,
            match=match,
            normalized=normalized,
            regex=regex,
            param_names=param_names,
        )
        with self._lock:
            if self._disposed:
                raise TrellisError(
                    f"router owner {self.owner!r} was released; cannot register routes",
                    details={"owner": self.owner},
                )
            self._table.add(route)
            self._routes.append(route)

        def dispose() -> None:
            with self._lock:
                if route in self._routes:
                    self._routes.remove(route)
            self._table.remove(route)

        return self._adopt(dispose)

    def fallback(self, handler: Handler) -> Disposer:
        if not callable(handler):
            raise TypeError("fallback handler must be callable")
        route = _Route(
            owner=self.owner,
            method="*",
            path="*",
            handler=handler,
            match="exact",
            normalized="*",
        )
        with self._lock:
            if self._disposed:
                raise TrellisError(
                    f"router owner {self.owner!r} was released; cannot register routes",
                    details={"owner": self.owner},
                )
            self._table.set_fallback(route)
            self._fallback = route

        def dispose() -> None:
            with self._lock:
                if self._fallback is route:
                    self._fallback = None
            self._table.clear_fallback(route)

        return self._adopt(dispose)

    def _adopt(self, disposer: Disposer) -> Disposer:
        ctx = self._ctx
        if ctx is None:
            return disposer
        adopt = getattr(ctx, "adopt", None)
        if callable(adopt):
            return cast("Disposer", adopt(disposer))
        return disposer

    # ── introspection / lifecycle ────────────────────────────────────────

    def routes(self) -> list[_Route]:
        with self._lock:
            return list(self._routes)

    def dispose(self) -> None:
        """Release every route owned by this router (plugin unload)."""
        with self._lock:
            self._disposed = True
            routes = list(self._routes)
            self._routes.clear()
            fallback = self._fallback
            self._fallback = None
        for route in routes:
            self._table.remove(route)
        if fallback is not None:
            self._table.clear_fallback(fallback)

    def __repr__(self) -> str:  # pragma: no cover - debugging aid
        return f"HttpRouter(owner={self.owner!r}, routes={len(self._routes)})"
