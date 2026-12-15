"""``ctx.http`` implementation: bind, mount routes, dispatch every request.

Part of the :mod:`trellis.services.http` package; the public protocol is
:class:`trellis.services.http.HttpHost`.
"""

from __future__ import annotations

import contextlib
import logging
import os
import threading
import time
from collections.abc import Callable, Mapping
from email.message import Message
from pathlib import Path
from typing import TYPE_CHECKING, Any
from urllib.parse import parse_qs, unquote, urlsplit

from ...kernel.effect import Disposer
from ...kernel.errors import (
    HttpError,
    InvalidRequestError,
    MissingParamError,
    PluginError,
    ServiceUnavailableError,
    TrellisError,
)
from ...kernel.jobs import JobState
from ...kernel.plugin import validate_plugin_id
from ..paths import PATH_KEYS, OpenAction, parse_open_action, parse_path_key
from .contract import (
    _UNSAFE_METHODS,
    CSP_POLICY,
    CSRF_HEADER,
    CSS_MEDIA_TYPE,
    HTML_MEDIA_TYPE,
    JS_MEDIA_TYPE,
    JSON_MEDIA_TYPE,
    MAX_BODY_BYTES,
    TEXT_MEDIA_TYPE,
    TOKEN_HEADER,
    HttpRequest,
    HttpResponse,
    _new_request_id,
    _request_id_var,
)
from .responses import bytes_response, error_response, http_status_for, json_response
from .router import HttpRouter, _RouteTable
from .security import _constant_time_equals, _origin_allowed, _split_authority, is_loopback_host
from .server import _RequestHandler, _ThreadingHTTPServer

if TYPE_CHECKING:  # pragma: no cover - typing only
    from ...kernel.context import Context

logger = logging.getLogger("trellis.services.http")

#: URL prefix of directory-plugin static assets (``plugin-api.md`` §6).
PLUGIN_ASSETS_PREFIX = "/plugin-assets/"

#: Media types served for plugin assets (unknown suffixes fall back to octet-stream).
PLUGIN_ASSET_MEDIA_TYPES: dict[str, str] = {
    ".js": JS_MEDIA_TYPE,
    ".mjs": JS_MEDIA_TYPE,
    ".css": CSS_MEDIA_TYPE,
    ".html": HTML_MEDIA_TYPE,
    ".json": JSON_MEDIA_TYPE,
    ".map": JSON_MEDIA_TYPE,
    ".txt": TEXT_MEDIA_TYPE,
    ".svg": "image/svg+xml",
    ".png": "image/png",
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".gif": "image/gif",
    ".webp": "image/webp",
    ".ico": "image/x-icon",
    ".woff2": "font/woff2",
    ".woff": "font/woff",
    ".ttf": "font/ttf",
    ".wasm": "application/wasm",
}


def plugin_asset_media_type(suffix: str) -> str:
    """Media type for one plugin-asset suffix (``.js`` → ``text/javascript``)."""
    return PLUGIN_ASSET_MEDIA_TYPES.get(str(suffix or "").lower(), "application/octet-stream")


class DefaultHttpHost:
    """The kernel ``ctx.http`` implementation."""

    def __init__(
        self,
        ctx: Context | None = None,
        *,
        host: str = "127.0.0.1",
        port: int = 47600,
        port_scan_limit: int = 100,
        token: str | None = None,
        ready: bool = True,
        with_admin_api: bool = True,
        health_provider: Callable[[], dict[str, Any]] | None = None,
        portable: bool = False,
    ) -> None:
        if not is_loopback_host(host):
            raise InvalidRequestError(
                f"refusing to bind {host!r}: the launcher only listens on loopback "
                "(127.0.0.1 / localhost / ::1)",
                details={"field": "server.host", "value": host},
            )
        self._ctx = ctx
        self.host = host
        self._requested_port = int(port)
        self._port_scan_limit = max(1, int(port_scan_limit))
        self._token = token
        self._ready = bool(ready)
        self._portable = bool(portable)
        self._health_provider = health_provider
        self._started_at = time.monotonic()
        self._table = _RouteTable()
        self._routers: dict[str, HttpRouter] = {}
        self._router_lock = threading.RLock()
        self._stopping = threading.Event()
        self._server: _ThreadingHTTPServer | None = None
        self._thread: threading.Thread | None = None
        self.port = 0
        self._admin_disposer: Disposer | None = None
        self._plugin_assets: dict[str, Path] = {}
        self._assets_lock = threading.RLock()
        self._bind()
        self._mount_kernel_routes()
        if with_admin_api:
            self._mount_admin_routes()

    # ── binding ──────────────────────────────────────────────────────────

    def _bind(self) -> None:
        candidates: list[int]
        if self._requested_port == 0:
            candidates = [0]
        else:
            candidates = list(
                range(self._requested_port, self._requested_port + self._port_scan_limit)
            )
        last_error: OSError | None = None
        for candidate in candidates:
            try:
                server = _ThreadingHTTPServer((self.host, candidate), _RequestHandler, self)
            except OSError as exc:
                last_error = exc
                logger.debug("http bind failed port=%s: %s", candidate, exc)
                continue
            with contextlib.suppress(Exception):  # pragma: no cover - best effort
                server.timeout = 1.0
            self._server = server
            self.port = int(server.server_address[1])
            break
        if self._server is None:
            raise OSError(
                f"could not bind {self.host}:{self._requested_port} within "
                f"{self._port_scan_limit} port(s): {last_error}"
            )
        thread = threading.Thread(
            target=self._server.serve_forever,
            name=f"trellis-http-{self.port}",
            daemon=True,
        )
        self._thread = thread
        thread.start()
        logger.info(
            "http.listen host=%s port=%d routes=%d",
            self.host,
            self.port,
            self._table.count(),
        )

    # ── protocol surface ─────────────────────────────────────────────────

    @property
    def base_url(self) -> str:
        display_host = self.host
        if ":" in display_host and not display_host.startswith("["):
            display_host = f"[{display_host}]"
        return f"http://{display_host}:{self.port}"

    @property
    def token(self) -> str | None:
        return self._token

    @property
    def ready(self) -> bool:
        return self._ready

    def set_ready(self, ready: bool) -> None:
        self._ready = bool(ready)

    def router_for(self, owner: str) -> HttpRouter:
        if not isinstance(owner, str) or not owner:
            raise ValueError("router owner must be a non-empty string")
        with self._router_lock:
            router = self._routers.get(owner)
            if router is None:
                router = HttpRouter(self._table, owner, ctx=self._ctx)
                self._routers[owner] = router
            return router

    def release_owner(self, owner: str) -> None:
        """Drop every route registered by ``owner`` (plugin unload)."""
        if owner == "kernel":
            raise PluginError(
                "the kernel route table cannot be released",
                details={"owner": owner, "code": "conflict"},
            )
        with self._router_lock:
            router = self._routers.pop(owner, None)
        if router is not None:
            router.dispose()

    def route_count(self) -> int:
        return self._table.count()

    def routes(self) -> list[tuple[str, str, str]]:
        """``(method, path, owner)`` for diagnostics / the UI contract check."""
        return [(route.method, route.path, route.owner) for route in self._table.routes()]

    def stop(self, *, timeout: float = 3.0) -> None:
        """Stop accepting connections and wait for in-flight requests."""
        if self._stopping.is_set():
            return
        self._stopping.set()
        if self._admin_disposer is not None:
            with contextlib.suppress(Exception):
                self._admin_disposer()
            self._admin_disposer = None
        server = self._server
        thread = self._thread
        if server is None:
            return
        if threading.current_thread() is thread:
            # Called from a request handler: never deadlock on ourselves.
            logger.debug("http.stop called from the serving thread; deferring shutdown")
            return
        try:
            server.shutdown()
        except Exception:  # pragma: no cover - defensive
            logger.debug("http shutdown raised", exc_info=True)
        with contextlib.suppress(Exception):
            server.server_close()
        if thread is not None:
            thread.join(timeout)
        logger.info("http.stopped port=%d", self.port)

    # ── kernel routes ────────────────────────────────────────────────────

    def _mount_kernel_routes(self) -> None:
        router = self.router_for("kernel")
        router.route("GET", "/api/health", self.handle_health)
        router.route("GET", "/api/jobs", self.handle_jobs)
        # Directory-plugin assets: ``/plugin-assets/<plugin_id>/<path…>``. Registered
        # as a prefix route because ``{path}`` route parameters match a single segment.
        router.route("GET", PLUGIN_ASSETS_PREFIX, self.handle_plugin_asset, match="prefix")
        # Kernel-owned open / reveal for the documented well-known locations. Never
        # ``/api/open``: that path is the integration package's CORE contract for
        # opening *items* (``docs/http-api.md`` §4.3).
        router.route("POST", "/api/shell/open", self.handle_shell_open)

    # ── directory-plugin assets (``plugin-api.md`` §6) ───────────────────
    def register_plugin_assets(
        self, plugin_id: str, directory: str | os.PathLike[str]
    ) -> Disposer:
        """Publish ``<plugin_dir>/assets`` at ``/plugin-assets/<plugin_id>/``.

        Returns a disposer that removes the mapping (the loader adopts it into the
        plugin's effect stack, so unloading a plugin drops its assets with it).
        """
        validate_plugin_id(plugin_id, field="plugin_id")
        base = Path(directory).expanduser()
        if not base.is_dir():
            raise InvalidRequestError(
                f"plugin assets directory does not exist: {base}",
                details={"field": "directory", "plugin_id": plugin_id},
            )
        base = base.resolve()
        with self._assets_lock:
            self._plugin_assets[plugin_id] = base

        def dispose() -> None:
            with self._assets_lock:
                if self._plugin_assets.get(plugin_id) == base:
                    self._plugin_assets.pop(plugin_id, None)

        return dispose

    def plugin_assets(self) -> dict[str, str]:
        """Read-only snapshot ``{plugin_id: assets_dir}`` (diagnostics/tests)."""
        with self._assets_lock:
            return {key: str(value) for key, value in self._plugin_assets.items()}

    def handle_plugin_asset(self, request: HttpRequest) -> HttpResponse:
        """Serve one file below a directory plugin's ``assets/`` (same-origin, no escape)."""
        relative = request.path[len(PLUGIN_ASSETS_PREFIX) :]
        segments = [unquote(part) for part in relative.split("/")]
        parts: list[str] = []
        for segment in segments:
            if segment in ("", "."):
                continue
            if segment == ".." or ":" in segment or "\\" in segment or "\x00" in segment:
                raise InvalidRequestError(
                    f"plugin asset path must not escape its plugin directory: {request.path!r}",
                    details={"field": "path"},
                )
            parts.append(segment)
        if len(parts) < 2:
            raise HttpError(404, "not_found", f"plugin asset not found: {request.path}")
        plugin_id, *rest = parts
        with self._assets_lock:
            base = self._plugin_assets.get(plugin_id)
        if base is None:
            raise HttpError(
                404,
                "unknown_plugin_asset",
                f"no assets are registered for plugin {plugin_id!r}",
                details={"plugin_id": plugin_id},
            )
        candidate = base.joinpath(*rest)
        try:
            resolved = candidate.resolve()
        except OSError:
            raise HttpError(404, "not_found", f"plugin asset not found: {request.path}") from None
        if resolved != base and base not in resolved.parents:
            raise InvalidRequestError(
                f"plugin asset path escapes the plugin directory: {request.path!r}",
                details={"field": "path", "plugin_id": plugin_id},
            )
        if not resolved.is_file():
            raise HttpError(404, "not_found", f"plugin asset not found: {request.path}")
        try:
            data = resolved.read_bytes()
        except OSError as exc:
            raise HttpError(
                500, "internal_error", f"plugin asset could not be read: {resolved.name}"
            ) from exc
        immutable = bool(request.query_one("v"))
        cache = "public, max-age=31536000, immutable" if immutable else "no-cache"
        return bytes_response(
            data,
            plugin_asset_media_type(resolved.suffix),
            headers={"Cache-Control": cache, "X-Content-Type-Options": "nosniff"},
        )

    # ── kernel: open / reveal a well-known path (``http-api.md`` §9.3) ────

    def handle_shell_open(self, request: HttpRequest) -> HttpResponse:
        """``POST /api/shell/open`` — enum-only open/reveal of a known location.

        The body is ``{"key": <path key>, "action": "open"|"reveal"}``; the action
        defaults to ``"open"``. Only the six documented :class:`PathKey` values are
        accepted — an arbitrary path can never be opened over HTTP.
        """
        body = request.json
        if not isinstance(body, Mapping):
            raise InvalidRequestError(
                "request body must be a JSON object",
                details={"field": "body"},
            )
        if "key" not in body:
            raise MissingParamError(
                "key is required", details={"param": "key", "allowed": list(PATH_KEYS)}
            )
        key = parse_path_key(body.get("key"))
        action = parse_open_action(body.get("action", OpenAction.OPEN.value))
        ctx = self._ctx
        if ctx is None:
            raise ServiceUnavailableError(
                "the 'paths' service is not assembled yet", details={"key": "paths"}
            )
        paths = ctx.require("paths")
        target = paths.resolve(key)
        if action is OpenAction.OPEN:
            paths.open_path(target)
        else:
            paths.reveal_path(target)
        return json_response(
            {"ok": True, "key": key.value, "action": action.value, "path": str(target)}
        )

    def _mount_admin_routes(self) -> None:
        self.mount_admin_api()

    def mount_admin_api(self) -> bool:
        """Mount ``/api/plugins*`` (idempotent).

        Called automatically when ``ctx.plugins`` is already assembled; the app
        bootstrap may also call it later if the host was created first.
        """
        if self._ctx is None or self._admin_disposer is not None:
            return self._admin_disposer is not None
        if self._ctx.get("plugins") is None:
            return False
        try:
            from ..plugins import mount_plugin_api

            self._admin_disposer = mount_plugin_api(self._ctx, self.router_for("kernel"))
            return True
        except TrellisError:
            logger.exception("failed to mount the /api/plugins surface")
            return False
        except Exception:
            logger.exception("unexpected failure mounting /api/plugins")
            return False

    def handle_health(self, request: HttpRequest) -> HttpResponse:
        if not self._ready:
            return json_response({"status": "starting"}, status=503)
        return json_response(self.health_payload())

    def handle_jobs(self, request: HttpRequest) -> HttpResponse:
        """Read-only snapshot of managed jobs on mounted plugin activations."""
        ctx = self._ctx
        jobs = ctx.job_registry.snapshot() if ctx is not None else []
        counts = {state.value: 0 for state in JobState}
        for job in jobs:
            counts[job.state.value] += 1
        return json_response(
            {
                "jobs": [job.model_dump(mode="json") for job in jobs],
                "counts": counts,
            }
        )

    def health_payload(self) -> dict[str, Any]:
        if self._health_provider is not None:
            with contextlib.suppress(Exception):
                return dict(self._health_provider())
        ctx = self._ctx
        home = ""
        if ctx is not None:
            home = str(getattr(ctx, "home_dir", None) or ctx.data_dir)
        payload: dict[str, Any] = {
            "status": "ok",
            "version": _launcher_version(),
            "pid": os.getpid(),
            "port": self.port,
            "uptime_s": int(time.monotonic() - self._started_at),
            "readiness": {"http": True, "plugins": "settled"},
            "home_dir": home,
            # ``data_dir`` stays for older clients; it is the same directory as ``home_dir``.
            "data_dir": str(ctx.data_dir) if ctx is not None else "",
            "plugins_dir": str(Path(home) / "plugins") if home else "",
            "plugin_data_dir": str(Path(home) / "plugin-data") if home else "",
            "portable": self._portable,
            "theme": "default",
            "counts": {"items": 0, "plugins": {}},
            "scan": {"watching": False, "watcher": "off", "last_finished_at": None},
            "warnings": [],
        }
        if ctx is None:
            return payload

        warnings: list[str] = []
        plugins = ctx.get("plugins")
        if plugins is not None:
            with contextlib.suppress(Exception):
                payload["counts"]["plugins"] = plugins.counts()
            with contextlib.suppress(Exception):
                plugin_counts = payload["counts"]["plugins"]
                if plugin_counts.get("failed", 0):
                    payload["status"] = "degraded"
                if plugin_counts.get("waiting", 0):
                    payload["readiness"]["plugins"] = "waiting"
        items = ctx.get("items")
        if items is not None:
            with contextlib.suppress(Exception):
                payload["counts"]["items"] = int(items.snapshot().count)
        themes = ctx.get("themes")
        if themes is not None:
            with contextlib.suppress(Exception):
                payload["theme"] = themes.active()
        scanner = ctx.get("scanner")
        if scanner is not None:
            with contextlib.suppress(Exception):
                status = scanner.status()
                last = getattr(status, "last", None)
                payload["scan"] = {
                    "watching": bool(getattr(status, "watching", False)),
                    "watcher": getattr(status, "watcher", "off"),
                    "last_finished_at": getattr(last, "finished_at", None) if last else None,
                }
        for diagnostic in ctx.diagnostics():
            if diagnostic.get("level") in ("warning", "error"):
                code = str(diagnostic.get("code") or "warning")
                if code not in warnings:
                    warnings.append(code)
        payload["warnings"] = warnings
        return payload

    # ── request handling ─────────────────────────────────────────────────

    def build_request(self, handler: _RequestHandler) -> tuple[HttpRequest, bool]:
        """Turn a stdlib handler into :class:`HttpRequest` (still unguarded)."""
        raw_path = handler.path or "/"
        parts = urlsplit(raw_path)
        query = parse_qs(parts.query, keep_blank_values=True)
        headers: dict[str, str] = {}
        message: Message = handler.headers
        for key, value in message.items():
            headers[key] = value
        body, too_large = handler._read_body(MAX_BODY_BYTES)
        return (
            HttpRequest(
                method=(handler.command or "GET").upper(),
                path=parts.path or "/",
                query=query,
                headers=headers,
                body=body,
                peer=(handler.client_address[0] if handler.client_address else ""),
            ),
            too_large,
        )

    def handle(self, request: HttpRequest, *, body_too_large: bool = False) -> HttpResponse:
        """Run the full guard → route → handler pipeline. Never raises."""
        request_id = _new_request_id()
        reset_token = _request_id_var.set(request_id)
        try:
            try:
                blocked = self.check_request(request, body_too_large=body_too_large)
                if blocked is not None:
                    return self._finalize(blocked, request_id)
                return self._finalize(self._dispatch(request), request_id)
            except TrellisError as exc:
                return self._finalize(self._error_from(exc), request_id)
            except Exception:
                logger.exception("http unhandled error path=%s", request.path)
                return self._finalize(
                    error_response(
                        "internal_error",
                        "unexpected server error; see the launcher log",
                        500,
                    ),
                    request_id,
                )
        finally:
            _request_id_var.reset(reset_token)

    def _finalize(self, response: HttpResponse, request_id: str) -> HttpResponse:
        headers = dict(response.headers or {})
        headers.setdefault("X-Request-Id", request_id)
        headers.setdefault("X-Content-Type-Options", "nosniff")
        if "Cache-Control" not in headers and (
            response.media_type == JSON_MEDIA_TYPE or response.status >= 400
        ):
            headers["Cache-Control"] = "no-store"
        if (
            str(response.media_type).startswith("text/html")
            and "Content-Security-Policy" not in headers
        ):
            headers["Content-Security-Policy"] = CSP_POLICY
        return HttpResponse(
            status=response.status,
            body=response.body,
            media_type=response.media_type,
            headers=headers,
        )

    def check_request(
        self, request: HttpRequest, *, body_too_large: bool = False
    ) -> HttpResponse | None:
        """Security guards; returns a response when the request must be rejected."""
        host_header = request.header("Host")
        if host_header:
            hostname, _port = _split_authority(host_header)
            if not is_loopback_host(hostname):
                return error_response(
                    "forbidden",
                    "Host header must resolve to a loopback address",
                    403,
                    {"field": "Host"},
                )
        if self._token and request.path != "/":
            supplied = request.header(TOKEN_HEADER)
            if not _constant_time_equals(supplied or "", self._token):
                return error_response(
                    "forbidden",
                    f"missing or invalid {TOKEN_HEADER} header",
                    403,
                    {"field": TOKEN_HEADER},
                )
        origin = request.header("Origin")
        if origin is not None and not _origin_allowed(origin, self.port):
            return error_response(
                "forbidden",
                "Origin header must match this launcher's loopback origin",
                403,
                {"field": "Origin"},
            )
        if request.method in _UNSAFE_METHODS:
            client = (request.header(CSRF_HEADER) or "").strip()
            if not client:
                return error_response(
                    "forbidden",
                    f"missing {CSRF_HEADER} header (CSRF protection)",
                    403,
                    {"field": CSRF_HEADER},
                )
        if body_too_large or len(request.body or b"") > MAX_BODY_BYTES:
            return error_response(
                "payload_too_large",
                f"request body exceeds the {MAX_BODY_BYTES} byte limit",
                413,
                {"limit": MAX_BODY_BYTES},
            )
        if request.body:
            content_type = (request.header("Content-Type") or "").lower()
            if not content_type.startswith("application/json"):
                return error_response(
                    "unsupported_media_type",
                    "request bodies must be application/json",
                    415,
                    {"field": "Content-Type"},
                )
        return None

    def _dispatch(self, request: HttpRequest) -> HttpResponse:
        method = request.method.upper()
        route, params, allowed = self._table.resolve(method, request.path)
        if route is None and method == "HEAD":
            route, params, allowed = self._table.resolve("GET", request.path)
        if route is None:
            fallback = self._table.fallback
            if fallback is not None:
                handler = fallback.handler
            elif allowed:
                return error_response(
                    "method_not_allowed",
                    f"{method} is not allowed for {request.path}",
                    405,
                    {"allow": allowed},
                    headers={"Allow": ", ".join(allowed)},
                )
            else:
                return error_response(
                    "not_found", f"no route for {request.path}", 404, {"path": request.path}
                )
        else:
            handler = route.handler

        bound = request
        if params:
            bound = HttpRequest(
                method=request.method,
                path=request.path,
                query=request.query,
                headers=request.headers,
                body=request.body,
                peer=request.peer,
                path_params=params,
            )
        try:
            response = handler(bound)
        except TrellisError as exc:
            return self._error_from(exc)
        if not isinstance(response, HttpResponse):
            logger.error(
                "handler returned %s instead of HttpResponse for %s %s",
                type(response).__name__,
                method,
                request.path,
            )
            return error_response("internal_error", "handler returned an invalid response", 500)
        return response

    def _error_from(self, exc: TrellisError) -> HttpResponse:
        status, code, details = http_status_for(exc)
        headers: dict[str, str] = {}
        if isinstance(details, Mapping) and isinstance(details.get("allow"), list):
            headers["Allow"] = ", ".join(str(item) for item in details["allow"])
        logger.debug("http error code=%s status=%d message=%s", code, status, exc)
        return error_response(code, str(exc), status, details, headers=headers)


def _launcher_version() -> str:
    try:
        from ... import __version__

        return str(__version__)
    except Exception:  # pragma: no cover - defensive
        return "0.0.0"
