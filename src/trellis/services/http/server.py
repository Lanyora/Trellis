"""Socket plumbing: one thread per request, one complete response.

Part of the :mod:`trellis.services.http` package; the body cap and its 413
drain live here (``docs/http-api.md`` §1.5 rule 6).
"""

from __future__ import annotations

import contextlib
import logging
import sys
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import TYPE_CHECKING, Any

from .contract import _DRAIN_TIMEOUT, _MAX_DRAIN_BYTES, HttpResponse

if TYPE_CHECKING:  # pragma: no cover - typing only
    from .host import DefaultHttpHost

logger = logging.getLogger("trellis.services.http")

# ── server ───────────────────────────────────────────────────────────────────


class _ThreadingHTTPServer(ThreadingHTTPServer):
    daemon_threads = True
    # Windows ``SO_REUSEADDR`` lets a *second* process bind a port that is already
    # listening, which is exactly the "you are looking at somebody else's page"
    # bug ``architecture.md`` §11.4 calls out. Only POSIX needs the flag (TIME_WAIT).
    allow_reuse_address = not sys.platform.startswith("win")

    def __init__(
        self,
        address: tuple[str, int],
        handler: type[BaseHTTPRequestHandler],
        host_impl: DefaultHttpHost,
    ):
        self.host_impl = host_impl
        super().__init__(address, handler)


class _RequestHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    server_version = "Trellis"
    sys_version = ""

    def log_message(self, fmt: str, *args: Any) -> None:
        logger.debug("http %s - %s", self.address_string(), fmt % args)

    def log_error(self, fmt: str, *args: Any) -> None:
        logger.warning("http %s - %s", self.address_string(), fmt % args)

    def do_GET(self) -> None:
        self._dispatch_request()

    def do_HEAD(self) -> None:
        self._dispatch_request()

    def do_POST(self) -> None:
        self._dispatch_request()

    def do_PUT(self) -> None:
        self._dispatch_request()

    def do_PATCH(self) -> None:
        self._dispatch_request()

    def do_DELETE(self) -> None:
        self._dispatch_request()

    def do_OPTIONS(self) -> None:
        self._dispatch_request()

    # ── plumbing ─────────────────────────────────────────────────────────

    def _read_body(self, limit: int) -> tuple[bytes, bool]:
        raw_length = self.headers.get("Content-Length")
        if raw_length is None:
            return b"", False
        try:
            length = int(raw_length)
        except ValueError:
            return b"", True
        if length < 0 or length > limit:
            self._drain_body(length)
            return b"", True
        return self.rfile.read(length), False

    def _drain_body(self, length: int) -> None:
        """Consume an oversized body (bounded) so the client can read the 413."""
        if length <= 0 or length > _MAX_DRAIN_BYTES:
            return
        remaining = length
        try:
            previous = self.connection.gettimeout()
        except OSError:  # pragma: no cover - defensive
            previous = None
        try:
            self.connection.settimeout(_DRAIN_TIMEOUT)
            while remaining > 0:
                chunk = self.rfile.read(min(remaining, 256 * 1024))
                if not chunk:
                    break
                remaining -= len(chunk)
        except OSError:
            # Client stopped sending (or the peer vanished): answer 413 anyway.
            pass
        finally:
            with contextlib.suppress(OSError):  # pragma: no cover - defensive
                self.connection.settimeout(previous)

    def _dispatch_request(self) -> None:
        server = self.server
        if not isinstance(server, _ThreadingHTTPServer):
            raise RuntimeError("request handler attached to an unexpected HTTP server")
        host = server.host_impl
        request, too_large = host.build_request(self)
        response = host.handle(request, body_too_large=too_large)
        self._write_response(response, head_only=self.command == "HEAD")

    def _write_response(self, response: HttpResponse, *, head_only: bool) -> None:
        body = response.body or b""
        try:
            self.send_response(response.status)
            sent_content_type = False
            for key, value in (response.headers or {}).items():
                if str(key).lower() == "content-type":
                    sent_content_type = True
                self.send_header(str(key), str(value))
            if not sent_content_type and response.status not in (204, 304):
                self.send_header("Content-Type", response.media_type)
            if response.status in (204, 304):
                body = b""
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Connection", "close")
            self.end_headers()
            if body and not head_only:
                self.wfile.write(body)
        except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError):
            # The browser went away mid-response: that is normal (page reload, a
            # theme stylesheet superseded by a newer one, a closed tab) and must not
            # spam the log with an unhandled-exception traceback from socketserver.
            logger.debug("http client disconnected mid-response")
        finally:
            self.close_connection = True
