"""``ctx.themes`` — skin manifests, CSS rendering and persistence.

Contract: ``docs/ctx-contracts.md`` §6 and ``docs/http-api.md`` §3.4/§5.1/§5.2.

Design notes:

* the service is a **registry**: skins are registered by their owner (the
  ``core.themes`` plugin seeds the two bundled ones from
  ``plugins/core_themes/palettes.py``) and any plugin adds its own through
  :meth:`DefaultThemeService.register`, which
  hands back a :data:`~trellis.kernel.effect.Disposer` removing exactly
  that manifest again (last registration wins, unregistering restores the
  previous entry);
* the active skin and the mode preference live in the ``USER`` configuration
  layer (``plugins.core.themes``) so the choice survives a restart; a bare
  instance without a config service keeps them in memory only (unit tests);
* :meth:`DefaultThemeService.css` is a pure renderer: ``light``/``dark`` emit one
  ``:root{}`` block, ``auto`` emits the ``:root{}`` + ``@media
  (prefers-color-scheme: dark)`` pair required by ``http-api.md`` §3.4;
* an unknown theme id never raises while rendering: :meth:`active` and
  :meth:`css` fall back to the builtin ``default`` skin — the documented default
  behaviour of ``GET /api/theme.css`` (the alternative 404 is *not* used);
* CSS output is deterministic (sorted declarations), which keeps the ``ETag``
  stable for an unchanged state.
"""

from __future__ import annotations

import hashlib
import logging
import re
import threading
from collections.abc import Callable, Mapping, Sequence
from enum import Enum
from typing import TYPE_CHECKING, Any, Literal, Protocol, runtime_checkable

from pydantic import BaseModel, ConfigDict, Field, field_validator

from ..kernel.effect import Disposer
from ..kernel.errors import InvalidRequestError, TrellisError, UnknownEntityError
from .http import CSS_MEDIA_TYPE, Handler, HttpResponse, json_response, text_response

if TYPE_CHECKING:  # pragma: no cover - typing only
    from .config import ConfigService
    from .http import HttpRequest, Router

__all__ = [
    "DEFAULT_THEME_ID",
    "LASTLIGHT_THEME_ID",
    "DefaultThemeService",
    "ThemeManifest",
    "ThemeMode",
    "ThemeRecord",
    "ThemeService",
    "coerce_mode",
    "etag_for",
    "mount_theme_api",
    "theme_payload",
]

logger = logging.getLogger("trellis.services.themes")

DEFAULT_THEME_ID = "default"
LASTLIGHT_THEME_ID = "yora.lastlight"

#: Theme ids follow the global id grammar (``ctx-contracts.md`` §0.5).
THEME_ID_RE = re.compile(r"^[a-z0-9][a-z0-9._-]{0,127}$")

_SEGMENTS: tuple[str, ...] = ("*", "light", "dark")
_CSS_VALUE_FORBIDDEN = ("{", "}", "<", ">")


# ── models (ctx-contracts.md §6) ─────────────────────────────────────────────


class ThemeMode(str, Enum):
    """Mode preference (``light`` / ``dark`` / ``auto``)."""

    LIGHT = "light"
    DARK = "dark"
    AUTO = "auto"

    def __str__(self) -> str:  # pragma: no cover - display helper
        return self.value


class ThemeManifest(BaseModel):
    """One skin as declared by a plugin (``ctx-contracts.md`` §6)."""

    model_config = ConfigDict(extra="forbid")

    id: str
    name: str
    version: str = "1.0.0"
    author: str = ""
    modes: list[ThemeMode] = Field(
        default_factory=lambda: [ThemeMode.LIGHT, ThemeMode.DARK],
        description="modes this theme supports",
    )
    variables: dict[str, dict[str, str]] = Field(
        default_factory=dict,
        description='CSS custom properties per segment: {"light": {...}} / {"dark": {...}} / {"*": {...}}',
    )
    css: str | None = None
    url: str | None = None
    preview: str | None = None
    #: Optional same-origin background image (baseui 0.7.0); the client paints it
    #: behind the shell and uses the theme's variables for everything else.
    background: str | None = None

    @field_validator("id")
    @classmethod
    def _validate_id(cls, value: str) -> str:
        if not isinstance(value, str) or not THEME_ID_RE.match(value):
            raise ValueError(
                f"theme id must match {THEME_ID_RE.pattern} (e.g. 'default', 'yora.lastlight'), "
                f"got {value!r}"
            )
        return value

    @field_validator("name")
    @classmethod
    def _validate_name(cls, value: str) -> str:
        if not isinstance(value, str) or not value.strip():
            raise ValueError("theme name must be a non-empty string")
        return value.strip()

    @field_validator("modes")
    @classmethod
    def _validate_modes(cls, value: list[ThemeMode]) -> list[ThemeMode]:
        # ``auto`` is a *preference*, not a mode a skin can paint.
        ordered: list[ThemeMode] = []
        for mode in value or ():
            try:
                candidate = mode if isinstance(mode, ThemeMode) else ThemeMode(str(mode).lower())
            except ValueError as exc:
                raise ValueError(
                    f"modes: expected 'light' and/or 'dark', got {mode!r}"
                ) from exc
            if candidate is ThemeMode.AUTO or candidate in ordered:
                continue
            ordered.append(candidate)
        return ordered or [ThemeMode.LIGHT]

    @field_validator("variables")
    @classmethod
    def _validate_variables(cls, value: dict[str, dict[str, str]]) -> dict[str, dict[str, str]]:
        cleaned: dict[str, dict[str, str]] = {}
        for segment, declarations in (value or {}).items():
            if segment not in _SEGMENTS:
                raise ValueError(
                    f"variables: unsupported segment {segment!r}; expected one of {_SEGMENTS}"
                )
            if not isinstance(declarations, Mapping):
                raise ValueError(f"variables[{segment!r}] must be an object of CSS declarations")
            bucket: dict[str, str] = {}
            for name, declaration in declarations.items():
                if not isinstance(name, str) or not name.startswith("--"):
                    raise ValueError(
                        f"variables[{segment!r}]: custom properties must start with '--', "
                        f"got {name!r}"
                    )
                if not isinstance(declaration, str):
                    raise ValueError(f"variables[{segment!r}][{name!r}] must be a string")
                text = " ".join(declaration.split())
                if not text:
                    raise ValueError(f"variables[{segment!r}][{name!r}] must not be empty")
                if any(char in text for char in _CSS_VALUE_FORBIDDEN):
                    raise ValueError(
                        f"variables[{segment!r}][{name!r}] must not contain CSS block "
                        f"delimiters ({', '.join(_CSS_VALUE_FORBIDDEN)})"
                    )
                bucket[name] = text
            cleaned[segment] = bucket
        return cleaned

    @field_validator("url")
    @classmethod
    def _validate_url(cls, value: str | None) -> str | None:
        if value is None:
            return None
        text = value.strip()
        if not text:
            return None
        if "://" in text or text.startswith("//"):
            raise ValueError(
                "url must be a same-origin relative stylesheet path (CSP style-src 'self'), "
                f"got {value!r}"
            )
        return text

    @field_validator("background")
    @classmethod
    def _validate_background(cls, value: str | None) -> str | None:
        """Same-origin image path only; it is embedded in a CSS ``url("…")``."""
        if value is None:
            return None
        text = value.strip()
        if not text:
            return None
        if "://" in text or text.startswith("//"):
            raise ValueError(
                "background must be a same-origin image path (CSP img-src 'self'), "
                f"got {value!r}"
            )
        if any(char in text for char in '"\'\\<>\n\r\t'):
            raise ValueError(
                f"background contains characters not allowed in a CSS url: {value!r}"
            )
        return text


class ThemeRecord(BaseModel):
    """One registered skin plus its provenance (``ctx-contracts.md`` §6)."""

    manifest: ThemeManifest
    source: Literal["builtin", "plugin", "user_dir"] = "plugin"
    exists: bool = True
    is_active: bool = False


@runtime_checkable
class ThemeService(Protocol):
    """``ctx.themes`` contract (``ctx-contracts.md`` §6)."""

    def register(self, manifest: ThemeManifest) -> Disposer: ...

    def list(self) -> list[ThemeRecord]: ...

    def get(self, theme_id: str) -> ThemeRecord: ...

    def active(self) -> str: ...

    def mode(self) -> ThemeMode: ...

    def set_active(self, theme_id: str, *, mode: ThemeMode | None = None) -> None: ...

    def css(self, *, mode: ThemeMode | None = None, theme_id: str | None = None) -> str: ...


# ── helpers ──────────────────────────────────────────────────────────────────


def coerce_mode(value: Any, *, field: str = "mode") -> ThemeMode:
    """Coerce ``value`` into a :class:`ThemeMode` or raise ``InvalidRequestError``."""
    if isinstance(value, ThemeMode):
        return value
    try:
        return ThemeMode(str(value).strip().lower())
    except (AttributeError, ValueError) as exc:
        raise InvalidRequestError(
            f"{field} must be one of 'light', 'dark', 'auto', got {value!r}",
            details={
                "field": field,
                "value": repr(value),
                "allowed": [mode.value for mode in ThemeMode],
            },
        ) from exc


def etag_for(css_text: str) -> str:
    """Strong ``ETag`` value (quoted) for a rendered stylesheet."""
    digest = hashlib.sha256(css_text.encode("utf-8")).hexdigest()[:16]
    return f'"{digest}"'


def _root_block(declarations: Mapping[str, str]) -> str:
    if not declarations:
        return ""
    body = "".join(f"{name}:{declarations[name]};" for name in sorted(declarations))
    return f":root{{{body}}}"


def theme_payload(service: ThemeService) -> dict[str, Any]:
    """``GET /api/themes`` / ``PUT /api/themes/active`` response body (``http-api.md`` §5.1)."""
    active = service.active()
    records = service.list()
    return {
        "active": active,
        "mode": service.mode().value,
        "themes": [
            {
                "id": record.manifest.id,
                "name": record.manifest.name,
                "version": record.manifest.version,
                "author": record.manifest.author,
                "modes": [mode.value for mode in record.manifest.modes],
                "source": record.source,
                "exists": record.exists,
                "is_active": record.manifest.id == active,
                "preview": record.manifest.preview,
                "background": record.manifest.background,
            }
            for record in records
        ],
    }


# ── implementation ───────────────────────────────────────────────────────────


class _Entry:
    """One registered skin."""

    __slots__ = ("exists", "manifest", "source")

    def __init__(
        self,
        manifest: ThemeManifest,
        source: Literal["builtin", "plugin", "user_dir"],
        exists: bool = True,
    ) -> None:
        self.manifest = manifest
        self.source = source
        self.exists = exists


class DefaultThemeService:
    """The core ``ctx.themes`` implementation.

    The service owns the registry and rendering only — the bundled skins are
    *data* owned by the ``core.themes`` plugin (``plugins/core_themes/palettes.py``)
    and handed in as ``builtins``. A bare instance without ``builtins`` has an
    empty registry; ``css()`` then renders an empty stylesheet instead of
    pretending a palette exists (one source of truth for the builtin tokens).
    """

    def __init__(
        self,
        config: ConfigService | None = None,
        *,
        emit: Callable[[str, Any], None] | None = None,
        configured: BaseModel | Mapping[str, Any] | None = None,
        builtins: Sequence[ThemeManifest] | None = None,
        plugin_id: str = "core.themes",
    ) -> None:
        self._lock = threading.RLock()
        self._config = config
        self._emit = emit
        self._plugin_id = plugin_id
        self._themes: dict[str, _Entry] = {}
        self._builtin_ids: frozenset[str] = frozenset(
            manifest.id for manifest in builtins or ()
        )
        self._seed_active = DEFAULT_THEME_ID
        self._seed_mode = ThemeMode.AUTO
        self._apply_seed(configured)
        with self._lock:
            for manifest in builtins or ():
                self._themes[manifest.id] = _Entry(manifest.model_copy(deep=True), "builtin")

    # ── seeding / configuration ─────────────────────────────────────────

    def _apply_seed(self, configured: BaseModel | Mapping[str, Any] | None) -> None:
        if configured is None:
            return
        data: Any = configured
        dump = getattr(configured, "model_dump", None)
        if callable(dump):
            try:
                data = dump(mode="json")
            except Exception:
                data = configured
        if not isinstance(data, Mapping):
            return
        active = data.get("active")
        if isinstance(active, str) and THEME_ID_RE.match(active):
            self._seed_active = active
        raw_mode = data.get("mode")
        if raw_mode is not None:
            try:
                self._seed_mode = coerce_mode(raw_mode)
            except InvalidRequestError:
                logger.warning("ignoring invalid seed theme mode %r", raw_mode)

    def _document(self) -> dict[str, Any]:
        """Current ``plugins.core.themes`` document (``{}`` when unavailable)."""
        if self._config is None:
            return {}
        try:
            data = self._config.plugin(self._plugin_id)
        except TrellisError as exc:
            logger.warning("reading plugins.%s failed: %s", self._plugin_id, exc)
            return {}
        return dict(data) if isinstance(data, Mapping) else {}

    def _preference(self) -> tuple[str, ThemeMode]:
        """``(active theme id, mode)`` with unknown/damaged values resolved."""
        active = self._seed_active
        mode = self._seed_mode
        document = self._document()
        candidate = document.get("active")
        if isinstance(candidate, str) and candidate:
            active = candidate
        raw_mode = document.get("mode")
        if raw_mode is not None:
            try:
                mode = coerce_mode(raw_mode)
            except InvalidRequestError:
                logger.warning("persisted theme mode %r is invalid; keeping %s", raw_mode, mode)
        with self._lock:
            if active not in self._themes:
                if active != DEFAULT_THEME_ID:
                    logger.debug("active theme %r is unknown; falling back to default", active)
                active = DEFAULT_THEME_ID
        return active, mode

    # ── ThemeService ────────────────────────────────────────────────────

    def register(self, manifest: ThemeManifest) -> Disposer:
        """Register a skin; the returned disposer removes exactly this entry."""
        if isinstance(manifest, ThemeManifest):
            entry_manifest = manifest
        else:
            try:
                entry_manifest = ThemeManifest.model_validate(manifest)
            except Exception as exc:
                raise InvalidRequestError(
                    f"invalid theme manifest: {exc}",
                    details={"field": "manifest"},
                ) from exc
        source: Literal["builtin", "plugin", "user_dir"] = (
            "builtin" if entry_manifest.id in self._builtin_ids else "plugin"
        )
        with self._lock:
            previous = self._themes.get(entry_manifest.id)
            self._themes[entry_manifest.id] = _Entry(entry_manifest, source)
        disposed = False

        def dispose() -> None:
            nonlocal disposed
            with self._lock:
                if disposed:
                    return
                disposed = True
                current = self._themes.get(entry_manifest.id)
                if current is None or current.manifest is not entry_manifest:
                    return
                if previous is not None:
                    self._themes[entry_manifest.id] = previous
                else:
                    self._themes.pop(entry_manifest.id, None)

        return dispose

    def list(self) -> list[ThemeRecord]:
        active, _mode = self._preference()
        with self._lock:
            entries = list(self._themes.items())
        return [
            ThemeRecord(
                manifest=entry.manifest.model_copy(deep=True),
                source=entry.source,
                exists=entry.exists,
                is_active=theme_id == active,
            )
            for theme_id, entry in entries
        ]

    def get(self, theme_id: str) -> ThemeRecord:
        active, _mode = self._preference()
        with self._lock:
            entry = self._themes.get(theme_id)
        if entry is None:
            raise UnknownEntityError(
                f"unknown theme id: {theme_id!r}",
                details={"code": "unknown_theme", "theme_id": theme_id},
            )
        return ThemeRecord(
            manifest=entry.manifest.model_copy(deep=True),
            source=entry.source,
            exists=entry.exists,
            is_active=theme_id == active,
        )

    def active(self) -> str:
        return self._preference()[0]

    def mode(self) -> ThemeMode:
        return self._preference()[1]

    def set_active(self, theme_id: str, *, mode: ThemeMode | None = None) -> None:
        """Persist the choice to the ``USER`` layer and emit ``theme/changed``."""
        record = self.get(theme_id)
        manifest = record.manifest
        if mode is not None:
            selected = coerce_mode(mode)
            if selected is not ThemeMode.AUTO and selected not in manifest.modes:
                raise InvalidRequestError(
                    f"theme {theme_id!r} does not support mode {selected.value!r}",
                    details={
                        "theme_id": theme_id,
                        "mode": selected.value,
                        "supported": [item.value for item in manifest.modes],
                    },
                )
        else:
            selected = self.mode()

        document = self._document()
        document["active"] = theme_id
        document["mode"] = selected.value
        with self._lock:
            self._seed_active = theme_id
            self._seed_mode = selected
        if self._config is not None:
            self._config.set_plugin(self._plugin_id, document)
        if self._emit is not None:
            self._emit("theme/changed", {"theme_id": theme_id, "mode": selected.value})
        logger.info("theme.changed id=%s mode=%s", theme_id, selected.value)

    def css(self, *, mode: ThemeMode | None = None, theme_id: str | None = None) -> str:
        """Render the stylesheet (deterministic; unknown ids fall back to ``default``)."""
        entry = self._resolve(theme_id)
        if entry is None:
            # No theme is registered at all: the host renders an empty stylesheet
            # rather than inventing a palette (single source: the core.themes plugin).
            return ""
        manifest = entry.manifest
        selected = self.mode() if mode is None else coerce_mode(mode)
        segments = manifest.variables
        shared = dict(segments.get("*", {}))
        light = {**shared, **segments.get("light", {})}
        dark = {**shared, **segments.get("dark", {})}
        if light and not dark:
            dark = dict(light)
        if dark and not light:
            light = dict(dark)

        parts: list[str] = []
        if selected is ThemeMode.LIGHT:
            parts.append(_root_block(light))
        elif selected is ThemeMode.DARK:
            parts.append(_root_block(dark))
        else:
            parts.append(_root_block(light))
            parts.append(
                "@media (prefers-color-scheme: dark){" + _root_block(dark) + "}"
            )

        # Theme-owned background image (baseui 0.7.0): one same-origin file, same
        # for both modes. The user can override it from the appearance settings,
        # which is a client-side inline-variable override, not another theme.
        if manifest.background:
            parts.append(f':root{{--trellis-bg-image:url("{manifest.background}")}}')

        css_text = manifest.css or ""
        if manifest.url:
            css_text = f'@import url("{manifest.url}");\n' + css_text
        if css_text.strip():
            parts.append(css_text.strip())
        rendered = "\n".join(part for part in parts if part)
        return f"{rendered}\n" if rendered else ""

    def etag(self, *, mode: ThemeMode | None = None, theme_id: str | None = None) -> str:
        """Stable ``ETag`` for the stylesheet :meth:`css` would return."""
        return etag_for(self.css(mode=mode, theme_id=theme_id))

    # ── internals ───────────────────────────────────────────────────────

    def _resolve(self, theme_id: str | None) -> _Entry | None:
        """Resolve ``theme_id`` (``None`` = active), falling back to ``default``.

        ``None`` means the registry has no such skin *and* no ``default`` skin,
        i.e. no theme provider registered the builtin data at all.
        """
        with self._lock:
            if theme_id is None:
                theme_id = self._preference()[0]
            entry = self._themes.get(theme_id)
            if entry is None:
                if theme_id != DEFAULT_THEME_ID:
                    logger.debug(
                        "theme %r is unknown; rendering the builtin default skin", theme_id
                    )
                entry = self._themes.get(DEFAULT_THEME_ID)
            return entry


# ── HTTP surface (http-api.md §3.4/§5.1/§5.2) ────────────────────────────────


def mount_theme_api(service: ThemeService, router: Router) -> Disposer:
    """Mount ``/api/theme.css`` + ``/api/themes`` on ``router``; returns a disposer."""

    def handle_theme_css(request: HttpRequest) -> HttpResponse:
        raw_mode = request.query_one("mode")
        mode = None if raw_mode in (None, "") else coerce_mode(raw_mode)
        theme_id = request.query_one("theme") or None
        css_text = service.css(mode=mode, theme_id=theme_id)
        etag = etag_for(css_text)
        headers = {"Cache-Control": "no-cache", "ETag": etag}
        if (request.header("If-None-Match") or "").strip() == etag:
            return HttpResponse(status=304, body=b"", headers=headers)
        return text_response(css_text, media_type=CSS_MEDIA_TYPE, headers=headers)

    def handle_themes(request: HttpRequest) -> HttpResponse:
        return json_response(theme_payload(service))

    def handle_active(request: HttpRequest) -> HttpResponse:
        body = request.json
        if not isinstance(body, Mapping):
            raise InvalidRequestError(
                'body must be {"theme_id": "...", "mode": "light|dark|auto"}',
                details={"field": "body"},
            )
        theme_id = body.get("theme_id")
        if not isinstance(theme_id, str) or not theme_id.strip():
            raise InvalidRequestError(
                "'theme_id' must be a non-empty string", details={"field": "theme_id"}
            )
        raw_mode = body.get("mode")
        mode = None if raw_mode is None else coerce_mode(raw_mode)
        service.set_active(theme_id.strip(), mode=mode)
        return json_response(theme_payload(service))

    handlers: tuple[tuple[str, str, Handler], ...] = (
        ("GET", "/api/theme.css", handle_theme_css),
        ("GET", "/api/themes", handle_themes),
        ("PUT", "/api/themes/active", handle_active),
    )
    disposers = [router.route(method, path, handler) for method, path, handler in handlers]

    def dispose() -> None:
        for disposer in reversed(disposers):
            try:
                disposer()
            except Exception:
                logger.exception("theme api route removal failed")

    return dispose
