"""Loopback / ``Host`` / ``Origin`` guards and constant-time comparison.

Part of the :mod:`trellis.services.http` package (``docs/http-api.md`` §1.5).
"""

from __future__ import annotations

import ipaddress
import logging
from urllib.parse import urlsplit

logger = logging.getLogger("trellis.services.http")

# ── loopback helpers ─────────────────────────────────────────────────────────


def is_loopback_host(value: str) -> bool:
    """``True`` for ``127.0.0.1`` / ``localhost`` / ``::1`` literals."""
    if not value:
        return False
    candidate = value.strip().lower()
    if candidate.startswith("[") and "]" in candidate:
        candidate = candidate[1 : candidate.index("]")]
    if candidate in ("localhost",):
        return True
    try:
        return ipaddress.ip_address(candidate).is_loopback
    except ValueError:
        return False


def _split_authority(value: str) -> tuple[str, int | None]:
    parts = urlsplit("//" + value.strip())
    host = parts.hostname or ""
    try:
        port = parts.port
    except ValueError:
        port = None
    return host, port


def _origin_allowed(origin: str, port: int) -> bool:
    origin = origin.strip()
    if not origin or origin.lower() == "null":
        return False
    parts = urlsplit(origin)
    if parts.scheme not in ("http", "https"):
        return False
    host = parts.hostname or ""
    if not is_loopback_host(host):
        return False
    try:
        origin_port = parts.port
    except ValueError:
        return False
    if origin_port is None:
        origin_port = 443 if parts.scheme == "https" else 80
    return origin_port == port


def _constant_time_equals(left: str, right: str) -> bool:
    import hmac

    return hmac.compare_digest(left.encode("utf-8"), right.encode("utf-8"))
