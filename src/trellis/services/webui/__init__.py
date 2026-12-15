"""``ctx.webui`` — the UI host contract and the built-in implementation.

Contract: ``docs/ctx-contracts.md`` §5, ``docs/architecture.md`` §6 and
``docs/http-api.md`` §3/§8/§9.2.

``DefaultWebUIHost`` owns everything ``baseui`` serves:

* ``index_html()`` reads ``index.html`` under the UI provider's explicit
  ``web_root`` and injects the bootstrap payload as an inert JSON data island
  (JSON-escaped so a token can never break out of the element; a data block is
  never executed, so the documented ``script-src 'self'`` CSP stays intact);
* ``static()`` resolves a client asset under that ``web_root`` and refuses ``..``,
  absolute paths, drive letters, ``file:`` style schemes and symlink/junction
  escapes;
* ``mount(router)`` registers ``GET /``, ``GET /assets/`` (prefix),
  ``GET /favicon.ico``, ``GET /api/webui/widgets``, ``GET /api/webui/settings``
  and ``GET /api/events``. ``GET /api/theme.css`` is served by the ``core.themes``
  plugin (baseui 0.8.0); the host's ``theme_css()`` reads ``ctx.themes`` and
  renders an empty stylesheet when no theme provider is mounted — there is no
  second palette in this module (single source:
  ``plugins/core_themes/palettes.py``);
* ``register_widget`` / ``register_setting_panel`` are the *local* extension
  points: a plugin adds a card or a settings panel without replacing the whole UI.
* ``register_branding`` (baseui 0.7.0) sets the shell's name / version label /
  mark / ``document.title`` template. Registrations stack: the latest wins and
  disposing it falls back to the previous one.

Transport note: ``services.http`` writes one complete ``Content-Length``
response, so ``/api/events`` cannot keep a socket open forever. The endpoint
long-polls for at most ``PING_INTERVAL`` seconds and emits an SSE comment line
(``: ping``) when idle; ``retry:`` makes ``EventSource`` reconnect immediately
while the 2 s ``/api/items`` polling stays the documented baseline
(``http-api.md`` §9.2: polling is the baseline, SSE is the optimization).

Layout of this package: one concern per module; the public surface stays exactly the names re-exported
below.

* :mod:`.contract`   — capabilities, slots, ``Widget``/``SettingPanel``,
  the ``WebUIHost`` protocol and the theme/icon type fallbacks;
* :mod:`.events`     — the SSE hub (``GET /api/events``);
* :mod:`.assets`     — media-type lookup only (no implicit UI asset root);
* :mod:`.validators` — contribution/branding/palette coercion;
* :mod:`.host`       — :class:`DefaultWebUIHost`.

Importers keep using ``from trellis.services.webui import X``: this module is a
façade, never a second implementation.
"""

from __future__ import annotations

from ..themes import ThemeMode
from .contract import (
    DEFAULT_THEME_ID,
    DEFAULT_WEBUI_CAPABILITIES,
    SLOT_KEYS,
    IconRef,
    SettingPanel,
    SlotKey,
    WebUICapability,
    WebUIHost,
    Widget,
)
from .events import DEFAULT_PING_INTERVAL, SSE_EVENTS, EventStream, StreamEvent
from .host import DefaultWebUIHost

__all__ = [
    "DEFAULT_PING_INTERVAL",
    "DEFAULT_THEME_ID",
    "DEFAULT_WEBUI_CAPABILITIES",
    "SLOT_KEYS",
    "SSE_EVENTS",
    "DefaultWebUIHost",
    "EventStream",
    "IconRef",
    "SettingPanel",
    "SlotKey",
    "StreamEvent",
    "ThemeMode",
    "WebUICapability",
    "WebUIHost",
    "Widget",
]
