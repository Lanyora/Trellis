"""Loopback HTTP helpers for plugin contract tests (no pytest dependency)."""

from __future__ import annotations

import json
from dataclasses import dataclass
from http.client import HTTPConnection, HTTPSConnection
from typing import Any
from urllib.parse import urlsplit

#: Same header the browser UI and the existing test client send on writes
#: (``docs/http-api.md`` §1.5).
CSRF_HEADER = "X-Trellis-Client"

__all__ = ["HttpClient", "HttpResult"]


@dataclass
class HttpResult:
    """One HTTP response with the projections contract tests need."""

    status: int
    headers: dict[str, str]
    body: bytes = b""

    @property
    def json(self) -> Any:
        return json.loads(self.body.decode("utf-8")) if self.body else None

    @property
    def text(self) -> str:
        return self.body.decode("utf-8", errors="replace")

    @property
    def code(self) -> str:
        payload = self.json
        return str(payload["error"]["code"])


class HttpClient:
    """Minimal loopback client (``http.client``: no proxy, no keep-alive).

    ``target`` may be a TCP port or a base URL such as
    ``http://127.0.0.1:47600``.  Non-GET/HEAD requests carry
    ``X-Trellis-Client: webui`` automatically, matching the CSRF guard.
    """

    def __init__(
        self,
        target: int | str,
        *,
        host: str = "127.0.0.1",
        timeout: float = 20.0,
    ) -> None:
        if isinstance(target, bool):
            raise TypeError("target must be a port number or a base URL")
        scheme = "http"
        if isinstance(target, int):
            resolved_host = host
            resolved_port = target
        elif isinstance(target, str):
            if target.isdigit():
                resolved_host = host
                resolved_port = int(target)
            else:
                parsed = urlsplit(target)
                if parsed.scheme not in ("http", "https") or not parsed.hostname:
                    raise ValueError(
                        "target must be a port number or an http(s) base URL, "
                        f"got {target!r}"
                    )
                scheme = parsed.scheme
                resolved_host = parsed.hostname
                default_port = 443 if scheme == "https" else 80
                resolved_port = parsed.port or default_port
        else:
            raise TypeError("target must be a port number or a base URL")
        self.scheme = scheme
        self.host = resolved_host
        self.port = int(resolved_port)
        self.timeout = float(timeout)

    @property
    def base_url(self) -> str:
        return f"{self.scheme}://{self.host}:{self.port}"

    def request(
        self,
        path: str,
        method: str = "GET",
        *,
        body: Any = None,
        headers: dict[str, str] | None = None,
        csrf: bool = True,
        json_body: bool = True,
    ) -> HttpResult:
        sent = dict(headers or {})
        payload: bytes | None = None
        if body is not None:
            if json_body:
                payload = json.dumps(body, ensure_ascii=False).encode("utf-8")
                sent.setdefault("Content-Type", "application/json")
            else:
                payload = str(body).encode("utf-8")
        if csrf and method.upper() not in ("GET", "HEAD"):
            sent.setdefault(CSRF_HEADER, "webui")
        connection_type = HTTPSConnection if self.scheme == "https" else HTTPConnection
        connection = connection_type(self.host, self.port, timeout=self.timeout)
        try:
            connection.request(method, path, body=payload, headers=sent)
            raw = connection.getresponse()
            return HttpResult(
                status=raw.status,
                headers={key.lower(): value for key, value in raw.getheaders()},
                body=raw.read(),
            )
        finally:
            connection.close()

    def get(self, path: str, **kwargs: Any) -> HttpResult:
        return self.request(path, "GET", **kwargs)

    def post(self, path: str, body: Any = None, **kwargs: Any) -> HttpResult:
        return self.request(path, "POST", body={} if body is None else body, **kwargs)

    def put(self, path: str, body: Any = None, **kwargs: Any) -> HttpResult:
        return self.request(path, "PUT", body={} if body is None else body, **kwargs)

    def delete(self, path: str, **kwargs: Any) -> HttpResult:
        return self.request(path, "DELETE", **kwargs)
