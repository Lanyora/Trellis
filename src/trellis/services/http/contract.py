"""Wire types and wire constants of ``ctx.http``.

Part of the :mod:`trellis.services.http` package; the public surface lives in
``trellis/services/http/__init__.py``.  Contract: ``docs/ctx-contracts.md`` §4
and ``docs/http-api.md`` §1.
"""

from __future__ import annotations

import contextvars
import json
import logging
import uuid
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from typing import Any, Literal, Protocol, runtime_checkable

from ...kernel.effect import Disposer
from ...kernel.errors import InvalidRequestError

logger = logging.getLogger("trellis.services.http")

JSON_MEDIA_TYPE = "application/json; charset=utf-8"
HTML_MEDIA_TYPE = "text/html; charset=utf-8"
CSS_MEDIA_TYPE = "text/css; charset=utf-8"
JS_MEDIA_TYPE = "text/javascript; charset=utf-8"
TEXT_MEDIA_TYPE = "text/plain; charset=utf-8"


#: ``http-api.md`` §1.5 — custom header no cross-site form can set.
CSRF_HEADER = "X-Trellis-Client"
#: Optional shared-secret guard (``server.token``).
TOKEN_HEADER = "X-Trellis-Token"
#: Hard request-body cap (``http-api.md`` §1.5 rule 6).
#: Maximum request body the kernel reads for one request. Raised from 1 MiB to
#: 16 MiB in baseui 0.8.1: imported backgrounds accept files up to 10 MiB, and a
#: JSON body carries them base64-encoded (~4/3 → ~13.4 MiB). Loopback only plus
#: the ``X-Trellis-Client`` CSRF guard keeps this bounded and non-remote (the
#: server never binds anything but 127.0.0.1/::1, see ``http-api.md`` §1).
MAX_BODY_BYTES = 16 * 1024 * 1024

#: When a client declares a larger body, how much of it we still read and throw
#: away before answering 413. Draining matters: if the server closes the socket
#: while the browser is still writing, fetch reports a *network* error and the
#: user never sees the documented ``payload_too_large`` envelope.
_MAX_DRAIN_BYTES = 64 * 1024 * 1024
_DRAIN_TIMEOUT = 1.0

#: Documented CSP for the index page (``http-api.md`` §1.5 rule 5).
#: ``'wasm-unsafe-eval'`` lets already-loaded same-origin scripts instantiate
#: WebAssembly (e.g. speech synthesis or offline inference in directory plugins)
#: without opening JS ``eval``/``Function``; that would still require
#: ``'unsafe-eval'``, which this policy deliberately omits.
CSP_POLICY = (
    "default-src 'self'; img-src 'self' data:; style-src 'self' 'unsafe-inline'; "
    "script-src 'self' 'wasm-unsafe-eval'; connect-src 'self'"
)

LOOPBACK_HOSTNAMES = frozenset({"127.0.0.1", "localhost", "::1", "[::1]"})
_UNSAFE_METHODS = frozenset({"POST", "PUT", "PATCH", "DELETE"})

_request_id_var: contextvars.ContextVar[str | None] = contextvars.ContextVar(
    "trellis_request_id", default=None
)


def current_request_id() -> str | None:
    """Request id of the request being served in this thread, if any."""
    return _request_id_var.get()


def _new_request_id() -> str:
    return uuid.uuid4().hex[:8]


# ── data types (ctx-contracts.md §4) ─────────────────────────────────────────


@dataclass(frozen=True, slots=True)
class HttpRequest:
    """An immutable, already-parsed inbound request."""

    method: str
    path: str
    query: dict[str, list[str]] = field(default_factory=dict)
    headers: Mapping[str, str] = field(default_factory=dict)
    body: bytes = b""
    peer: str = ""
    path_params: Mapping[str, str] = field(default_factory=dict)

    @property
    def json(self) -> Any:
        """Parsed JSON body; an unparseable body raises ``InvalidRequestError``."""
        if not self.body:
            return None
        try:
            return json.loads(self.body.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise InvalidRequestError(
                f"request body is not valid JSON: {exc}",
                details={"field": "body"},
            ) from exc

    def query_one(self, name: str, default: str | None = None) -> str | None:
        values = self.query.get(name)
        if not values:
            return default
        return values[0]

    def header(self, name: str, default: str | None = None) -> str | None:
        target = name.lower()
        for key, value in self.headers.items():
            if str(key).lower() == target:
                return value
        return default

    def header_list(self, name: str) -> list[str]:
        target = name.lower()
        return [value for key, value in self.headers.items() if str(key).lower() == target]


@dataclass(frozen=True, slots=True)
class HttpResponse:
    """An immutable response ready to be written to the socket."""

    status: int = 200
    body: bytes = b""
    media_type: str = JSON_MEDIA_TYPE
    headers: Mapping[str, str] = field(default_factory=dict)


Handler = Callable[[HttpRequest], HttpResponse]


@runtime_checkable
class Router(Protocol):
    """Per-owner route table (``ctx-contracts.md`` §4)."""

    owner: str

    def route(
        self,
        method: str,
        path: str,
        handler: Handler,
        *,
        match: Literal["exact", "prefix"] = "exact",
    ) -> Disposer: ...

    def fallback(self, handler: Handler) -> Disposer: ...


@runtime_checkable
class HttpHost(Protocol):
    """``ctx.http`` contract (``ctx-contracts.md`` §4)."""

    host: str
    port: int
    base_url: str

    def router_for(self, owner: str) -> Router: ...

    def route_count(self) -> int: ...

    def stop(self, *, timeout: float = 3.0) -> None: ...
