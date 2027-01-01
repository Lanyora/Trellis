"""``ctx.webui`` implementation: bootstrap, assets, registries and endpoints.

Part of the :mod:`trellis.services.webui` package; the public protocol is
:class:`trellis.services.webui.WebUIHost`.
"""

from __future__ import annotations

import contextlib
import hashlib
import json
import logging
import re
import threading
from collections.abc import Iterable, Mapping
from pathlib import Path
from typing import Any
from urllib.parse import unquote

from ...kernel.effect import Disposer
from ...kernel.errors import (
    CapabilityUnavailableError,
    InvalidRequestError,
    PluginError,
    ServiceUnavailableError,
)
from ..http import (
    CSP_POLICY,
    CSS_MEDIA_TYPE,
    HTML_MEDIA_TYPE,
    HttpRequest,
    HttpResponse,
    Router,
    bytes_response,
    json_response,
    text_response,
)
from ..themes import ThemeMode
from .assets import _IMAGE_MEDIA_TYPE, _media_type_for
from .contract import (
    _DRIVE_RE,
    DEFAULT_THEME_ID,
    DEFAULT_WEBUI_CAPABILITIES,
    SLOT_KEYS,
    SettingPanel,
    WebUICapability,
    Widget,
    _enum_value,
)
from .events import DEFAULT_PING_INTERVAL, EventStream, _noop
from .validators import (
    _UI_ID_RE,
    _coerce_branding,
    _coerce_contribution,
    _coerce_model,
    _config_value,
    _event_cursor,
    _event_wait,
    _safe_json_text,
)

logger = logging.getLogger("trellis.services.webui")

#: The index page marker replaced by the serialized bootstrap.
BOOT_MARKER = "__TRELLIS_BOOT_JSON__"


# ── implementation ───────────────────────────────────────────────────────────


class DefaultWebUIHost:
    """The built-in ``ctx.webui`` implementation (see the module docstring)."""

    def __init__(
        self,
        ctx: Any = None,
        *,
        plugin_id: str = "baseui",
        name: str = "Trellis Base UI",
        version: str | None = None,
        config: Any = None,
        theme: str | None = None,
        mode: ThemeMode | str | None = None,
        token: str | None = None,
        port: int | None = None,
        web_root: Path | str,
        capabilities: Iterable[str] | None = None,
        ping_interval: float = DEFAULT_PING_INTERVAL,
        prefs: Mapping[str, Any] | None = None,
    ) -> None:
        self._ctx = ctx
        self.plugin_id = plugin_id
        self.name = name
        self.version = version or self._launcher_version()
        self._config = config
        self._theme = theme or _config_value(config, "theme") or DEFAULT_THEME_ID
        self._mode = mode if mode is not None else _config_value(config, "mode")
        self._mode = _enum_value(self._mode) or ThemeMode.AUTO.value
        self._token = token
        self._port = int(port) if port is not None else None
        # The host never guesses where a UI's static assets live: the owning
        # plugin resolves its own package resources and passes the root here.
        self._web_root = Path(web_root)
        declared = capabilities if capabilities is not None else DEFAULT_WEBUI_CAPABILITIES
        self.capabilities = frozenset(str(item) for item in declared)
        self._widgets: dict[str, Widget] = {}
        self._panels: dict[str, SettingPanel] = {}
        # Frontend contributions from integration plugins:
        # views projected into the nav seat, settings sections loaded on demand,
        # and extra static roots served under /assets/plugins/<plugin_id>/…
        self._views: dict[str, dict[str, Any]] = {}
        self._sections: dict[str, dict[str, Any]] = {}
        self._asset_roots: dict[str, Path] = {}
        # Shell-chrome behaviour modules (e.g. the header search field): the base
        # shell owns the container, the integration package owns the behaviour.
        self._chrome: dict[str, dict[str, Any]] = {}
        # Brand registrations (baseui 0.7.0): a stack, latest wins, dispose falls back.
        self._brandings: list[dict[str, Any]] = []
        # Extra UI preferences supplied by the host (baseui 0.7.0: background).
        # Merged into the bootstrap ``prefs`` object next to ``density``.
        self._prefs: dict[str, Any] = dict(prefs or {})
        self._lock = threading.RLock()
        self._events = EventStream(ctx, ping_interval=ping_interval)
        self._events_started = False

    # ── identity ─────────────────────────────────────────────────────────

    def __repr__(self) -> str:  # pragma: no cover - debugging aid
        return f"DefaultWebUIHost(plugin_id={self.plugin_id!r}, version={self.version!r})"

    @property
    def config(self) -> Any:
        return self._config

    @property
    def web_root(self) -> Path:
        return self._web_root

    def _launcher_version(self) -> str:
        ctx = self._ctx
        version = getattr(ctx, "launcher_version", None)
        if isinstance(version, str) and version:
            return version
        try:
            from ... import __version__

            return str(__version__)
        except Exception:  # pragma: no cover - defensive
            return "0.0.0"

    # ── extensions ───────────────────────────────────────────────────────

    def register_widget(self, widget: Widget | Mapping[str, Any]) -> Disposer:
        """Add (or replace) a widget; the returned disposer removes it again."""
        self._require_capability(WebUICapability.WIDGETS)
        definition: Widget = _coerce_model(Widget, widget, field="widget")
        owner = self._current_owner(definition.id)
        with self._lock:
            previous = self._widgets.get(definition.id)
            self._widgets[definition.id] = definition
        if previous is not None:
            self._diagnose(
                owner,
                "widget_duplicate",
                f"widget {definition.id!r} was registered twice; the later definition wins",
                details={"widget_id": definition.id, "slot": definition.slot},
            )

        def dispose() -> None:
            with self._lock:
                if self._widgets.get(definition.id) is definition:
                    del self._widgets[definition.id]

        return dispose

    def register_setting_panel(self, panel: SettingPanel | Mapping[str, Any]) -> Disposer:
        """Add (or replace) a settings panel; the disposer removes it again."""
        self._require_capability(WebUICapability.SETTINGS)
        definition: SettingPanel = _coerce_model(SettingPanel, panel, field="panel")
        owner = self._current_owner(definition.id)
        with self._lock:
            previous = self._panels.get(definition.id)
            self._panels[definition.id] = definition
        if previous is not None:
            self._diagnose(
                owner,
                "setting_panel_duplicate",
                f"setting panel {definition.id!r} was registered twice; the later definition wins",
                details={"panel_id": definition.id},
            )

        def dispose() -> None:
            with self._lock:
                if self._panels.get(definition.id) is definition:
                    del self._panels[definition.id]

        return dispose

    def widgets(self) -> list[Widget]:
        """Snapshot sorted by ``(slot, order, id)`` (``http-api.md`` §5.3)."""
        with self._lock:
            definitions = list(self._widgets.values())
        return sorted(definitions, key=lambda item: (item.slot, item.order, item.id))

    def setting_panels(self) -> list[SettingPanel]:
        with self._lock:
            definitions = list(self._panels.values())
        return sorted(definitions, key=lambda item: (item.order, item.id))

    # ── frontend contributions (additive; baseui 0.6.0) ─────────────────

    def declare_capability(self, name: str) -> None:
        """Add one capability bit (``bootstrap()`` still filters absent providers)."""
        capability = str(name or "").strip()
        if not capability:
            raise PluginError("declare_capability() requires a non-empty name")
        with self._lock:
            self.capabilities = self.capabilities | {capability}

    # ── brand identity (additive; baseui 0.7.0) ─────────────────────────

    def register_branding(self, spec: Mapping[str, Any]) -> Disposer:
        """Register the shell brand identity; the **latest** registration wins.

        Unlike the other registries this is a stack on purpose: an integration
        package can override ``baseui``'s default brand, and disposing its
        registration must fall back to the previous one (documented in
        ``ctx-contracts.md`` §5.2).
        """
        definition = _coerce_branding(spec)
        if not definition["version_label"]:
            definition["version_label"] = f"v{self.version}"
        with self._lock:
            self._brandings.append(definition)

        def dispose() -> None:
            with self._lock:
                for index in range(len(self._brandings) - 1, -1, -1):
                    if self._brandings[index] is definition:
                        del self._brandings[index]
                        return

        return dispose

    def branding(self) -> dict[str, Any] | None:
        """The brand currently in effect (latest registration) or ``None``."""
        with self._lock:
            top = self._brandings[-1] if self._brandings else None
        return dict(top) if top is not None else None

    def register_view(self, contribution: Mapping[str, Any]) -> Disposer:
        """Register one shell view contribution; the disposer removes it again."""
        definition = _coerce_contribution(contribution, field="view", view_layer=True)
        with self._lock:
            previous = self._views.get(definition["id"])
            self._views[definition["id"]] = definition
        if previous is not None:
            self._diagnose(
                self._current_owner(definition["id"]),
                "view_duplicate",
                f"view {definition['id']!r} was registered twice; the later definition wins",
                details={"view_id": definition["id"]},
            )

        def dispose() -> None:
            with self._lock:
                if self._views.get(definition["id"]) is definition:
                    del self._views[definition["id"]]

        return dispose

    def views(self) -> list[dict[str, Any]]:
        """Snapshot sorted by ``(order, id)`` (the shell's nav projection order)."""
        with self._lock:
            definitions = [dict(item) for item in self._views.values()]
        return sorted(definitions, key=lambda item: (item["order"], item["id"]))

    def register_settings_section(self, section: Mapping[str, Any]) -> Disposer:
        """Register one settings section; the disposer removes it again."""
        definition = _coerce_contribution(section, field="settings section")
        with self._lock:
            previous = self._sections.get(definition["id"])
            self._sections[definition["id"]] = definition
        if previous is not None:
            self._diagnose(
                self._current_owner(definition["id"]),
                "settings_section_duplicate",
                f"settings section {definition['id']!r} was registered twice; the later wins",
                details={"section_id": definition["id"]},
            )

        def dispose() -> None:
            with self._lock:
                if self._sections.get(definition["id"]) is definition:
                    del self._sections[definition["id"]]

        return dispose

    def settings_sections(self) -> list[dict[str, Any]]:
        with self._lock:
            definitions = [dict(item) for item in self._sections.values()]
        return sorted(definitions, key=lambda item: (item["order"], item["id"]))

    def register_asset_root(self, plugin_id: str, directory: Path | str) -> Disposer:
        """Serve ``<directory>`` under ``/assets/plugins/<plugin_id>/…``."""
        identifier = str(plugin_id or "").strip()
        if not _UI_ID_RE.match(identifier):
            raise PluginError(
                "register_asset_root() requires an id of [A-Za-z0-9._:-]{1,128}",
                details={"plugin_id": identifier},
            )
        try:
            root = Path(directory).resolve()
        except OSError as exc:
            raise PluginError(f"cannot resolve asset root: {exc}") from exc
        if not root.is_dir():
            raise PluginError(f"asset root is not a directory: {root}")
        with self._lock:
            self._asset_roots[identifier] = root

        def dispose() -> None:
            with self._lock:
                if self._asset_roots.get(identifier) == root:
                    del self._asset_roots[identifier]

        return dispose

    def register_chrome(self, name: str, spec: Mapping[str, Any]) -> Disposer:
        """Register one shell-chrome behaviour module (additive, baseui 0.6.0).

        ``name`` is the chrome slot (currently ``search``); ``spec`` needs a
        same-origin ``es_module`` exporting ``mount(options)``. The base shell
        keeps the DOM container and calls the module only when the matching
        capability is advertised.
        """
        identifier = str(name or "").strip()
        if not _UI_ID_RE.match(identifier):
            raise PluginError(
                "register_chrome() requires an id of [A-Za-z0-9._:-]{1,128}",
                details={"name": identifier},
            )
        if not isinstance(spec, Mapping):
            raise PluginError("chrome registration requires a mapping")
        module = str(spec.get("es_module") or "").strip()
        if not module.startswith("/"):
            raise PluginError(
                f"chrome {identifier!r} needs a same-origin es_module starting with '/'",
                details={"name": identifier, "es_module": module},
            )
        definition = {"name": identifier, "es_module": module}
        with self._lock:
            self._chrome[identifier] = definition

        def dispose() -> None:
            with self._lock:
                if self._chrome.get(identifier) is definition:
                    del self._chrome[identifier]

        return dispose

    def chrome(self) -> dict[str, dict[str, Any]]:
        with self._lock:
            return {name: dict(spec) for name, spec in self._chrome.items()}

    # ── page + assets ────────────────────────────────────────────────────

    #: Capability → ctx service that must be mounted for it to be advertised.
    #: A UI bundle can declare "search" without the search provider installed
    #: (Trellis base); the client must then degrade instead of calling a route
    #: that no plugin serves. Non-mapped capabilities are always advertised.
    _CAPABILITY_SERVICES: Mapping[str, str] = {"search": "tools.search"}

    def _declared_capabilities(self) -> list[str]:
        declared = set(self.capabilities)
        ctx = self._ctx
        for capability, service in self._CAPABILITY_SERVICES.items():
            if capability not in declared:
                continue
            try:
                available = ctx.get(service) is not None
            except Exception:
                available = False
            if not available:
                declared.discard(capability)
        return sorted(declared)

    def bootstrap(self) -> dict[str, Any]:
        """The bootstrap payload served to the client (``http-api.md`` §3.1)."""
        theme, mode = self._theme_and_mode()
        http = self._service("http")
        port = self._port
        if port is None:
            raw_port = getattr(http, "port", 0)
            try:
                port = int(raw_port or 0)
            except (TypeError, ValueError):  # pragma: no cover - defensive
                port = 0
        token = self._token if self._token is not None else getattr(http, "token", None)
        # UI preferences: defensive ``getattr`` because the host must not import
        # the ``baseui`` pydantic model (a replacement UI may pass any config).
        density = _config_value(self._config, "density")
        if not isinstance(density, str) or not density.strip():
            density = "comfortable"
        # Host-supplied preferences (baseui 0.7.0: background image/opacity/blur)
        # merge into the documented ``prefs`` object; density stays the base key.
        prefs: dict[str, Any] = {"density": density.strip()}
        prefs.update(self._prefs)
        return {
            "version": self.version,
            "port": port,
            "token": token,
            "theme": theme,
            "mode": mode,
            # Declared capabilities let the client degrade instead of assuming:
            # no ``themes`` → hide the theme card, no ``search`` → hide the form.
            "capabilities": self._declared_capabilities(),
            "prefs": prefs,
            # Additive (baseui 0.7.0): the brand the shell must render. ``None``
            # keeps the client's documented fallback (bundled name/mark).
            "branding": self.branding(),
            # Additive (baseui 0.6.0): launcher/integration frontend pieces.
            # Absent/empty keeps the base shell behaviour unchanged.
            "contributions": self.views(),
            "settings_sections": self.settings_sections(),
            "chrome": self.chrome(),
        }

    def index_html(self) -> str:
        """Read ``index.html`` and inject the escaped bootstrap payload.

        The payload travels in an inert JSON data island (``#trellis-boot-json``)
        instead of an executable inline script: the documented
        ``script-src 'self' 'wasm-unsafe-eval'`` CSP blocks inline execution and
        logs a console error, while a ``type="application/json"`` block is never executed at
        all. Pages that already carry the ``__TRELLIS_BOOT_JSON__`` marker keep
        working; a custom index without the marker gets the island injected
        before ``</head>``.
        """
        path = self.web_root / "index.html"
        try:
            markup = path.read_text(encoding="utf-8")
        except OSError as exc:
            raise ServiceUnavailableError(
                f"the built-in UI index cannot be read from {path}",
                details={"path": str(path), "key": "webui"},
            ) from exc

        payload = _safe_json_text(self.bootstrap())
        if BOOT_MARKER in markup:
            return markup.replace(BOOT_MARKER, payload)
        island = (
            '<script type="application/json" id="trellis-boot-json">'
            f"{payload}</script>"
        )
        head_end = markup.lower().find("</head>")
        if head_end >= 0:
            return markup[:head_end] + island + "\n" + markup[head_end:]
        return island + "\n" + markup

    def static(self, path: str) -> tuple[bytes, str] | None:
        """Resolve ``path`` under the client root or a registered plugin root."""
        target = self._resolve_asset(path)
        if target is None:
            target = self._resolve_plugin_asset(path)
        if target is None:
            return None
        try:
            data = target.read_bytes()
        except OSError:
            return None
        return data, _media_type_for(target)

    def _resolve_asset(self, path: str) -> Path | None:
        raw = "" if path is None else str(path)
        if "\x00" in raw:
            raise InvalidRequestError("asset path contains NUL", details={"field": "path"})
        try:
            decoded = unquote(raw, errors="strict")
        except (UnicodeDecodeError, ValueError) as exc:
            raise InvalidRequestError(
                "asset path is not valid percent-encoding",
                details={"field": "path", "value": raw},
            ) from exc
        if not decoded:
            return None
        if decoded.startswith(("/", "\\")) or _DRIVE_RE.match(decoded):
            raise InvalidRequestError(
                f"asset path must be relative: {path!r}", details={"field": "path"}
            )
        parts: list[str] = []
        for part in re.split(r"[\\/]+", decoded):
            if part in ("", "."):
                continue
            if part == "..":
                raise InvalidRequestError(
                    f"asset path must not escape the client root: {path!r}",
                    details={"field": "path"},
                )
            if ":" in part:
                raise InvalidRequestError(
                    f"asset path contains an illegal segment: {part!r}",
                    details={"field": "path"},
                )
            parts.append(part)
        if not parts:
            return None
        root = self.web_root.resolve()
        candidate = root.joinpath(*parts)
        try:
            resolved = candidate.resolve()
        except OSError:
            return None
        if resolved != root and root not in resolved.parents:
            raise InvalidRequestError(
                f"asset path escapes the client root: {path!r}", details={"field": "path"}
            )
        if not resolved.is_file():
            return None
        return resolved

    def _resolve_plugin_asset(self, path: str) -> Path | None:
        """Resolve ``plugins/<plugin_id>/<rest>`` against a registered asset root."""
        raw = "" if path is None else str(path)
        try:
            decoded = unquote(raw, errors="strict")
        except (UnicodeDecodeError, ValueError) as exc:
            raise InvalidRequestError(
                "asset path is not valid percent-encoding",
                details={"field": "path", "value": raw},
            ) from exc
        parts = [part for part in re.split(r"[\\/]+", decoded) if part not in ("", ".")]
        if len(parts) < 3 or parts[0] != "plugins":
            return None
        plugin_id, rest = parts[1], parts[2:]
        if any(part == ".." or ":" in part for part in rest):
            raise InvalidRequestError(
                f"asset path must not escape the plugin root: {path!r}",
                details={"field": "path"},
            )
        with self._lock:
            root = self._asset_roots.get(plugin_id)
        if root is None:
            return None
        candidate = root.joinpath(*rest)
        try:
            resolved = candidate.resolve()
        except OSError:
            return None
        if resolved != root and root not in resolved.parents:
            raise InvalidRequestError(
                f"asset path escapes the plugin root: {path!r}", details={"field": "path"}
            )
        if not resolved.is_file():
            return None
        return resolved

    # ── theme ────────────────────────────────────────────────────────────

    def theme_css(
        self,
        *,
        mode: ThemeMode | str | None = None,
        theme_id: str | None = None,
    ) -> str:
        """Current theme CSS (single source: ``ctx.themes``; empty when absent)."""
        themes = self._service("themes")
        css = getattr(themes, "css", None)
        if callable(css):
            kwargs: dict[str, Any] = {}
            resolved_mode = _enum_value(mode)
            if resolved_mode is not None:
                kwargs["mode"] = resolved_mode
            if theme_id:
                kwargs["theme_id"] = theme_id
            try:
                rendered = css(**kwargs)
            except Exception:
                logger.debug("ctx.themes.css failed", exc_info=True)
            else:
                if isinstance(rendered, str):
                    return rendered
        # No theme provider: render nothing rather than keeping a second palette
        # here. The tokens live in ``plugins/core_themes/palettes.py`` only.
        return ""

    def _theme_and_mode(self) -> tuple[str, str]:
        theme = self._theme
        mode = self._mode
        themes = self._service("themes")
        if themes is not None:
            active = getattr(themes, "active", None)
            if callable(active):
                try:
                    value = active()
                except Exception:
                    value = None
                if isinstance(value, str) and value:
                    theme = value
            mode_fn = getattr(themes, "mode", None)
            if callable(mode_fn):
                with contextlib.suppress(Exception):
                    mode = _enum_value(mode_fn()) or mode
        return theme or DEFAULT_THEME_ID, _enum_value(mode) or ThemeMode.AUTO.value

    # ── HTTP surface ─────────────────────────────────────────────────────

    def mount(self, router: Router) -> Disposer:
        """Register every UI route on ``router`` (``http-api.md`` §2).

        Registration is atomic: when one route conflicts, the routes registered
        so far are released again before the error propagates, so a losing
        ``baseui`` can never leave a half-mounted route table behind.
        """
        if router is None:  # pragma: no cover - defensive
            raise PluginError("webui.mount() requires a router")
        disposers: list[Disposer] = []
        try:
            disposers.append(router.route("GET", "/", self.handle_index))
            disposers.append(router.route("GET", "/assets/", self.handle_asset, match="prefix"))
            disposers.append(router.route("GET", "/favicon.ico", self.handle_favicon))
            disposers.append(router.route("GET", "/api/webui/widgets", self.handle_widgets))
            disposers.append(router.route("GET", "/api/webui/settings", self.handle_settings))
            disposers.append(router.route("GET", "/api/events", self.handle_events))
            if self._service("themes") is None:
                disposers.append(router.route("GET", "/api/theme.css", self.handle_theme_css))
            disposers.append(self._start_events())
        except BaseException:
            for disposer in reversed(disposers):
                try:
                    disposer()
                except Exception:
                    logger.debug("webui mount rollback failed", exc_info=True)
            raise

        def dispose() -> None:
            for disposer in reversed(disposers):
                try:
                    disposer()
                except Exception:
                    logger.debug("webui route removal failed", exc_info=True)

        return dispose

    def close(self) -> None:
        """Stop the event hub (route teardown is the router's job)."""
        self._events.close()

    def handle_index(self, request: HttpRequest) -> HttpResponse:
        markup = self.index_html()
        return bytes_response(
            markup.encode("utf-8"),
            HTML_MEDIA_TYPE,
            headers={"Cache-Control": "no-store", "Content-Security-Policy": CSP_POLICY},
        )

    def handle_asset(self, request: HttpRequest) -> HttpResponse:
        prefix = "/assets/"
        relative = request.path[len(prefix) :] if request.path.startswith(prefix) else ""
        resolved = self.static(relative)
        if resolved is None:
            return text_response(f"asset not found: {relative}", 404)
        data, media_type = resolved
        immutable = bool(request.query_one("v"))
        cache = "public, max-age=31536000, immutable" if immutable else "no-cache"
        return bytes_response(data, media_type, headers={"Cache-Control": cache})

    def handle_favicon(self, request: HttpRequest) -> HttpResponse:
        for name in ("favicon.ico", "favicon.png", "favicon.svg"):
            try:
                resolved = self.static(name)
            except InvalidRequestError:  # pragma: no cover - static names are safe
                resolved = None
            if resolved is not None:
                data, media_type = resolved
                return bytes_response(
                    data,
                    media_type or _IMAGE_MEDIA_TYPE,
                    headers={"Cache-Control": "public, max-age=604800"},
                )
        return HttpResponse(status=204, headers={"Cache-Control": "no-store"})

    def handle_theme_css(self, request: HttpRequest) -> HttpResponse:
        mode = request.query_one("mode")
        theme_id = request.query_one("theme")
        try:
            css = self.theme_css(mode=mode, theme_id=theme_id)
        except InvalidRequestError:
            css = self.theme_css()
        etag = '"' + hashlib.sha256(css.encode("utf-8")).hexdigest()[:16] + '"'
        if request.header("If-None-Match") == etag:
            return HttpResponse(status=304, headers={"ETag": etag, "Cache-Control": "no-cache"})
        return text_response(
            css,
            200,
            CSS_MEDIA_TYPE,
            headers={"Cache-Control": "no-cache", "ETag": etag},
        )

    def handle_widgets(self, request: HttpRequest) -> HttpResponse:
        supported = WebUICapability.WIDGETS.value in self.capabilities
        return json_response(
            {
                "capabilities": sorted(self.capabilities),
                "supported": supported,
                "slots": list(SLOT_KEYS),
                "widgets": [item.model_dump(mode="json") for item in self.widgets()]
                if supported
                else [],
            }
        )

    def handle_settings(self, request: HttpRequest) -> HttpResponse:
        supported = WebUICapability.SETTINGS.value in self.capabilities
        return json_response(
            {
                "supported": supported,
                "panels": [item.model_dump(mode="json") for item in self.setting_panels()]
                if supported
                else [],
            }
        )

    def handle_events(self, request: HttpRequest) -> HttpResponse:
        cursor = _event_cursor(request)
        timeout = _event_wait(request, self._events.ping_interval)
        events = self._events.wait(cursor, timeout)
        chunks = ["retry: 2000\n\n"]
        for event in events:
            data = json.dumps(event.data, ensure_ascii=False, separators=(",", ":"))
            chunks.append(f"id: {event.id}\nevent: {event.event}\ndata: {data}\n\n")
        if not events:
            chunks.append(": ping\n\n")
        return bytes_response(
            "".join(chunks).encode("utf-8"),
            "text/event-stream; charset=utf-8",
            headers={
                "Cache-Control": "no-store",
                "X-Accel-Buffering": "no",
            },
        )

    # ── internals ────────────────────────────────────────────────────────

    def _start_events(self) -> Disposer:
        with self._lock:
            if self._events_started:
                return _noop
            disposer = self._events.start()
            self._events_started = True
        adopt = getattr(self._ctx, "adopt", None)
        if callable(adopt):
            try:
                disposer = adopt(disposer)
            except Exception:
                logger.debug("webui event adoption failed", exc_info=True)

        def stop() -> None:
            # A route teardown (baseui losing the webui election) must leave the
            # host reusable: the next mount subscribes again.
            with self._lock:
                self._events_started = False
            try:
                disposer()
            except Exception:
                logger.debug("webui event stream stop failed", exc_info=True)

        return stop

    def _service(self, key: str) -> Any:
        ctx = self._ctx
        getter = getattr(ctx, "get", None)
        if not callable(getter):
            return None
        try:
            return getter(key)
        except Exception:
            return None

    def _current_owner(self, fallback: str) -> str:
        ctx = self._ctx
        plugin_id = getattr(ctx, "plugin_id", None)
        if isinstance(plugin_id, str) and plugin_id:
            return plugin_id
        if "." in fallback:
            return fallback.split(".", 1)[0] or self.plugin_id
        return self.plugin_id

    def _diagnose(
        self,
        plugin_id: str,
        code: str,
        message: str,
        *,
        details: Mapping[str, Any] | None = None,
    ) -> None:
        add = getattr(self._ctx, "add_diagnostic", None)
        if not callable(add):
            return
        try:
            add(plugin_id, code, message, details=dict(details or {}))
        except Exception:
            logger.debug("webui diagnostic failed code=%s", code, exc_info=True)

    def _require_capability(self, capability: WebUICapability) -> None:
        if capability.value not in self.capabilities:
            raise CapabilityUnavailableError(
                f"this webui host does not declare the {capability.value!r} capability",
                details={"capability": capability.value, "plugin_id": self.plugin_id},
            )
