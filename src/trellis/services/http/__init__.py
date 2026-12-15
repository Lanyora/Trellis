"""``ctx.http`` — the loopback transport host.

Contract: ``docs/http-api.md`` §1–§2/§4/§6.1 and ``docs/ctx-contracts.md`` §4.

Design notes:

* ``ThreadingHTTPServer`` bound to ``127.0.0.1`` only (never ``0.0.0.0``), one
  thread per request, no asyncio anywhere;
* routes are grouped per ``owner`` (plugin id) so unloading a plugin can drop
  every route it registered; a duplicate ``method + path`` fails immediately
  (``PluginError``) instead of silently overwriting;
* matching order is ``exact`` → longest ``prefix`` → global ``fallback``;
* every guard (``Host`` / ``Origin`` / ``X-Trellis-Client`` / ``X-Trellis-Token``
  / 16 MiB body cap / JSON content type) produces the documented 403/413/415
  envelope;
* ``GET /api/health`` is mounted by the kernel and cannot be overridden: any
  plugin that registers the same method+path hits a route conflict at apply
  time.

Layout of this package: one concern per module; the public surface stays exactly the names re-exported
below.

* :mod:`.contract`  — request/response types, protocols, wire constants;
* :mod:`.responses` — response builders + the exception → status mapping;
* :mod:`.router`    — per-owner route table and :class:`HttpRouter`;
* :mod:`.security`  — ``Host``/``Origin``/loopback guards;
* :mod:`.server`    — ``ThreadingHTTPServer`` + the per-request handler;
* :mod:`.host`      — :class:`DefaultHttpHost`.

Importers keep using ``from trellis.services.http import X``: this module is a
façade, never a second implementation.
"""

from __future__ import annotations

from .contract import (
    CSP_POLICY,
    CSRF_HEADER,
    CSS_MEDIA_TYPE,
    HTML_MEDIA_TYPE,
    JS_MEDIA_TYPE,
    JSON_MEDIA_TYPE,
    MAX_BODY_BYTES,
    TEXT_MEDIA_TYPE,
    TOKEN_HEADER,
    Handler,
    HttpHost,
    HttpRequest,
    HttpResponse,
    Router,
    current_request_id,
)
from .host import (
    PLUGIN_ASSET_MEDIA_TYPES,
    PLUGIN_ASSETS_PREFIX,
    DefaultHttpHost,
    plugin_asset_media_type,
)
from .responses import (
    ERROR_STATUS,
    bytes_response,
    error_envelope,
    error_response,
    http_status_for,
    json_response,
    redirect,
    text_response,
)
from .router import HttpRouter
from .security import is_loopback_host

# Re-exported so contract tests can drive the raw handler directly.
from .server import _RequestHandler  # noqa: F401

__all__ = [
    "CSP_POLICY",
    "CSRF_HEADER",
    "CSS_MEDIA_TYPE",
    "ERROR_STATUS",
    "HTML_MEDIA_TYPE",
    "JSON_MEDIA_TYPE",
    "JS_MEDIA_TYPE",
    "MAX_BODY_BYTES",
    "PLUGIN_ASSETS_PREFIX",
    "PLUGIN_ASSET_MEDIA_TYPES",
    "TEXT_MEDIA_TYPE",
    "TOKEN_HEADER",
    "DefaultHttpHost",
    "Handler",
    "HttpHost",
    "HttpRequest",
    "HttpResponse",
    "HttpRouter",
    "Router",
    "bytes_response",
    "current_request_id",
    "error_envelope",
    "error_response",
    "http_status_for",
    "is_loopback_host",
    "json_response",
    "plugin_asset_media_type",
    "redirect",
    "text_response",
]
