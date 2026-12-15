"""``ctx.webui`` types: capabilities, slots, models and the host protocol.

Part of the :mod:`trellis.services.webui` package; the public surface lives in
``trellis/services/webui/__init__.py``.  Contract: ``docs/ctx-contracts.md`` §5.
"""

from __future__ import annotations

import logging
import re
from collections.abc import Mapping
from enum import Enum
from pathlib import Path
from typing import Any, Literal, Protocol, runtime_checkable

from pydantic import BaseModel, ConfigDict, Field, field_validator

from ...kernel.effect import Disposer
from ..http import Router

logger = logging.getLogger("trellis.services.webui")

try:  # ``core.themes`` owns the canonical enum; stay importable without it.
    from ..themes import ThemeMode
except Exception:

    class ThemeMode(str, Enum):  # type: ignore[no-redef]
        """Colour-scheme preference (``ctx-contracts.md`` §6)."""

        LIGHT = "light"
        DARK = "dark"
        AUTO = "auto"


class IconRef(BaseModel):
    """Icon reference model owned by ``ctx.webui`` and carried by widgets.

    The base no longer ships an icon service; integration packages may populate
    this model from their own icon provider.
    """

    model_config = ConfigDict(extra="ignore")

    icon_id: str = ""
    url: str = ""
    source: str = "cache"
    media_type: str = "image/png"


DEFAULT_THEME_ID = "default"


#: Widget mount points. ``settings.panels`` used to be listed here but is not a
#: widget slot at all — setting extensions are served by ``GET /api/webui/settings``
#: as ``SettingPanel`` records (``http-api.md`` §5.3/§5.4).
SLOT_KEYS: tuple[str, ...] = (
    "workspace.cards",
    "workspace.top",
    "sidebar.bottom",
)
DEFAULT_WEBUI_CAPABILITIES: frozenset[str] = frozenset(
    {"widgets", "settings", "themes", "search"}
)


_SCHEME_RE = re.compile(r"^[a-zA-Z][a-zA-Z0-9+.\-]*:")
_DRIVE_RE = re.compile(r"^[a-zA-Z]:")
_UNSAFE_URL_CHARS = frozenset('"\'<>\n\r\x00\t ')


# ── capabilities / slots ─────────────────────────────────────────────────────


class WebUICapability(str, Enum):
    """Local extension capabilities (``ctx-contracts.md`` §5)."""

    WIDGETS = "widgets"
    SETTINGS = "settings"
    THEMES = "themes"
    SEARCH = "search"


SlotKey = Literal[
    "workspace.cards",
    "workspace.top",
    "sidebar.bottom",
]


def _enum_value(value: Any) -> str | None:
    """Best-effort ``str`` projection for enums and plain values."""
    if value is None:
        return None
    raw = getattr(value, "value", value)
    return raw if isinstance(raw, str) else str(raw)


# ── models ───────────────────────────────────────────────────────────────────


def _check_relative_url(value: str | None, *, field: str = "es_module") -> str | None:
    """Reject anything that is not a same-origin relative URL (CSP §1.5)."""
    if value is None:
        return None
    text = value.strip()
    if not text:
        return None
    if "\\" in text or _SCHEME_RE.match(text) or text.startswith("//"):
        raise ValueError(f"{field} must be a same-origin relative URL, got {value!r}")
    if any(char in _UNSAFE_URL_CHARS for char in text):
        raise ValueError(f"{field} contains characters not allowed in a URL: {value!r}")
    return text


class Widget(BaseModel):
    """One workstation slot contribution (``ctx-contracts.md`` §5)."""

    model_config = ConfigDict(extra="ignore")

    id: str = Field(min_length=1, max_length=128)
    title: str = Field(min_length=1, max_length=200)
    slot: SlotKey = "workspace.cards"
    order: int = 0
    icon: IconRef | None = None
    html: str | None = None
    es_module: str | None = None
    api: str | None = None
    props: dict[str, Any] = Field(default_factory=dict)
    refresh_ms: int | None = Field(default=None, ge=0)

    @field_validator("id", "title")
    @classmethod
    def _strip_text(cls, value: str) -> str:
        stripped = value.strip()
        if not stripped:
            raise ValueError("must not be blank")
        return stripped

    @field_validator("es_module", mode="before")
    @classmethod
    def _validate_es_module(cls, value: Any) -> Any:
        return _check_relative_url(value, field="es_module")

    @field_validator("api", mode="before")
    @classmethod
    def _validate_api(cls, value: Any) -> Any:
        return _check_relative_url(value, field="api")


class SettingPanel(BaseModel):
    """One settings panel contribution (``ctx-contracts.md`` §5)."""

    model_config = ConfigDict(extra="ignore")

    id: str = Field(min_length=1, max_length=128)
    title: str = Field(min_length=1, max_length=200)
    order: int = 0
    description: str = ""
    form_schema: dict[str, Any] | None = None
    values: dict[str, Any] = Field(default_factory=dict)
    api: str | None = None
    html: str | None = None
    es_module: str | None = None

    @field_validator("id", "title")
    @classmethod
    def _strip_text(cls, value: str) -> str:
        stripped = value.strip()
        if not stripped:
            raise ValueError("must not be blank")
        return stripped

    @field_validator("es_module", mode="before")
    @classmethod
    def _validate_es_module(cls, value: Any) -> Any:
        return _check_relative_url(value, field="es_module")

    @field_validator("api", mode="before")
    @classmethod
    def _validate_api(cls, value: Any) -> Any:
        return _check_relative_url(value, field="api")


@runtime_checkable
class WebUIHost(Protocol):
    """``ctx.webui`` contract (``ctx-contracts.md`` §5)."""

    plugin_id: str
    name: str
    version: str
    capabilities: frozenset[str]

    def mount(self, router: Router) -> Disposer: ...

    def index_html(self) -> str: ...

    def static(self, path: str) -> tuple[bytes, str] | None: ...

    def register_widget(self, widget: Widget) -> Disposer: ...

    def register_setting_panel(self, panel: SettingPanel) -> Disposer: ...

    def widgets(self) -> list[Widget]: ...

    def setting_panels(self) -> list[SettingPanel]: ...

    # Additive frontend-extension surface (baseui 0.6.0): integration packages
    # (integration plugins) register views / settings sections / asset roots here.
    def declare_capability(self, name: str) -> None: ...

    def register_view(self, contribution: Mapping[str, Any]) -> Disposer: ...

    def views(self) -> list[dict[str, Any]]: ...

    def register_settings_section(self, section: Mapping[str, Any]) -> Disposer: ...

    def settings_sections(self) -> list[dict[str, Any]]: ...

    def register_asset_root(self, plugin_id: str, directory: Path | str) -> Disposer: ...

    def register_chrome(self, name: str, spec: Mapping[str, Any]) -> Disposer: ...

    def chrome(self) -> dict[str, dict[str, Any]]: ...

    # Additive (baseui 0.7.0): shell brand identity (name / version label /
    # mark / document.title template). Registrations stack, latest wins.
    def register_branding(self, spec: Mapping[str, Any]) -> Disposer: ...

    def branding(self) -> dict[str, Any] | None: ...
