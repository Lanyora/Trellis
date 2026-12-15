"""Response builders and the exception → status mapping.

Part of the :mod:`trellis.services.http` package.  Every JSON envelope is
produced here (``docs/http-api.md`` §1.3/§1.4).
"""

from __future__ import annotations

import contextlib
import json
import logging
from collections.abc import Mapping
from pathlib import Path
from typing import Any

from pydantic import BaseModel

from ...kernel.errors import (
    CapabilityUnavailableError,
    ConfigInvalidError,
    HttpError,
    IncompatibleError,
    InvalidRequestError,
    MissingParamError,
    OpenFailedError,
    PluginRequiredError,
    PluginWriteBusyError,
    ServiceMismatchError,
    ServiceUnavailableError,
    TrellisError,
    UnknownEntityError,
)
from .contract import (
    JSON_MEDIA_TYPE,
    TEXT_MEDIA_TYPE,
    HttpResponse,
    _new_request_id,
    current_request_id,
)

logger = logging.getLogger("trellis.services.http")

# ── response helpers (ctx-contracts.md §4) ───────────────────────────────────


def _json_default(value: Any) -> Any:
    if isinstance(value, BaseModel):
        return value.model_dump(mode="json")
    if isinstance(value, Path):
        return str(value)
    if isinstance(value, (set, frozenset, tuple)):
        return list(value)
    enum_value = getattr(value, "value", None)
    if isinstance(enum_value, (str, int, float, bool)) and type(value).__name__ != "type":
        return enum_value
    isoformat = getattr(value, "isoformat", None)
    if callable(isoformat):
        with contextlib.suppress(Exception):
            return isoformat()
    return str(value)


def json_response(
    data: Any,
    status: int = 200,
    headers: Mapping[str, str] | None = None,
) -> HttpResponse:
    """Serialize ``data`` as UTF-8 JSON (``ensure_ascii=False``)."""
    body = json.dumps(data, ensure_ascii=False, default=_json_default).encode("utf-8")
    merged: dict[str, str] = {"Cache-Control": "no-store"}
    if headers:
        merged.update({str(key): str(value) for key, value in headers.items()})
    return HttpResponse(status=status, body=body, media_type=JSON_MEDIA_TYPE, headers=merged)


def text_response(
    text: str,
    status: int = 200,
    media_type: str = TEXT_MEDIA_TYPE,
    headers: Mapping[str, str] | None = None,
) -> HttpResponse:
    merged: dict[str, str] = {"Cache-Control": "no-store"}
    if headers:
        merged.update({str(key): str(value) for key, value in headers.items()})
    return HttpResponse(
        status=status,
        body=text.encode("utf-8"),
        media_type=media_type,
        headers=merged,
    )


def bytes_response(
    data: bytes,
    media_type: str,
    status: int = 200,
    headers: Mapping[str, str] | None = None,
) -> HttpResponse:
    merged: dict[str, str] = {"Cache-Control": "no-store"}
    if headers:
        merged.update({str(key): str(value) for key, value in headers.items()})
    return HttpResponse(status=status, body=bytes(data), media_type=media_type, headers=merged)


def error_envelope(
    code: str,
    message: str,
    details: Any = None,
    *,
    request_id: str | None = None,
) -> dict[str, Any]:
    """The one and only error shape (``http-api.md`` §1.3)."""
    error: dict[str, Any] = {"code": code, "message": message}
    if details is not None:
        error["details"] = details
    error["request_id"] = request_id or current_request_id() or _new_request_id()
    return {"error": error}


def error_response(
    code: str,
    message: str,
    status: int = 400,
    details: Any = None,
    *,
    headers: Mapping[str, str] | None = None,
) -> HttpResponse:
    """Build a JSON error response in the documented envelope."""
    return json_response(
        error_envelope(code, message, details), status=status, headers=headers
    )


def redirect(location: str, status: int = 302) -> HttpResponse:
    """A redirect response (mostly used by ``/`` fallbacks)."""
    return text_response(
        "",
        status=status,
        headers={"Location": location, "Cache-Control": "no-store"},
    )


# ── error mapping (http-api.md §1.4) ─────────────────────────────────────────

#: Exception type → ``(status, code)``; anything else keeps its own code at 500.
ERROR_STATUS: dict[type[TrellisError], tuple[int, str]] = {
    InvalidRequestError: (400, "invalid_request"),
    ConfigInvalidError: (400, "config_invalid"),
    MissingParamError: (400, "missing_param"),
    UnknownEntityError: (404, "not_found"),
    OpenFailedError: (404, "target_missing"),
    ServiceUnavailableError: (500, "service_unavailable"),
    CapabilityUnavailableError: (500, "capability_unavailable"),
    ServiceMismatchError: (422, "service_mismatch"),
    IncompatibleError: (422, "incompatible"),
    PluginRequiredError: (409, "plugin_required"),
    PluginWriteBusyError: (503, "plugin_write_busy"),
}


def http_status_for(exc: BaseException) -> tuple[int, str, Any]:
    """Map an exception onto ``(status, code, details)`` per ``http-api.md`` §1.4."""
    if isinstance(exc, HttpError):
        return exc.status, exc.code, exc.details or None
    for klass in type(exc).__mro__:
        if klass in ERROR_STATUS:
            status, code = ERROR_STATUS[klass]
            details = getattr(exc, "details", None) or None
            if (
                isinstance(exc, UnknownEntityError)
                and isinstance(details, Mapping)
                and isinstance(details.get("code"), str)
            ):
                # "UnknownEntityError（按上下文细化 code）"
                code = str(details["code"])
            return status, code, details
    details = getattr(exc, "details", None) or None
    fallback_code = getattr(exc, "code", None)
    return (
        500,
        fallback_code if isinstance(fallback_code, str) and fallback_code else "internal_error",
        details,
    )
