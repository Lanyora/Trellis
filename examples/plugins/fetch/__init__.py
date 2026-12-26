"""Example plugin: fetch a URL in a managed background job.

This directory is a loadable standard-package plugin.  Its code imports only
``trellis.sdk`` plus the standard library; it never touches ``trellis.kernel.*``
or ``trellis.services.*``.

What it demonstrates:

* a real HTTP request (``urllib.request``) with a 5 second default socket/job
  timeout that tests can shorten through ``Config.timeout_s``;
* the request runs in ``ctx.jobs``, never inside ``apply``;
* cooperative cancellation: the job checks its ``Job`` token between chunks;
* route registration happens once in ``apply`` through the injected ``http``
  service (``ctx.require("http").router_for(ctx.plugin_id)``), never in a job
  thread;
* service, routes, jobs and worker threads are owned by the plugin activation:
  disabling/unloading removes service/routes and requests job cancellation, but
  worker exit is cooperative.  A task blocked in ``urlopen``/socket ``read``
  only observes cancellation after control returns (bounded by the socket
  ``timeout``); the loader waits about two seconds and cannot promise that a
  blocked daemon thread exits immediately.
"""

from __future__ import annotations

import threading
import time
import urllib.request
from collections.abc import Mapping
from typing import Any

from pydantic import Field

from trellis.sdk import (
    HttpRequest,
    HttpResponse,
    Job,
    PluginConfig,
    PluginContext,
    PluginMeta,
    json_response,
)

__all__ = ["PLUGIN", "Config", "FetchService", "apply"]


class Config(PluginConfig):
    """User configuration: the URL to fetch and its timeout budget."""

    url: str = Field(
        default="https://example.invalid/data",
        title="URL",
        description="HTTP(S) URL fetched by the background job",
    )
    timeout_s: float = Field(
        default=5.0,
        gt=0.0,
        le=60.0,
        title="Timeout (seconds)",
        description="Socket and job timeout; defaults to 5 seconds",
    )


PLUGIN = PluginMeta(
    id="example.fetch",
    name="Fetch example",
    version="1.0.0",
    description="Fetch a URL in a managed background job with a 5 second default timeout",
    author="Trellis examples",
    icon="plugin",
    requires_launcher="~=0.1.0",
    provides=("fetch",),
    inject=("http",),
    priority=0,
)


class FetchService:
    """Small thread-safe state holder exposed as the ``fetch`` service."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._state: dict[str, Any] = {
            "state": "idle",
            "job_id": None,
            "url": None,
            "status": None,
            "bytes": None,
            "elapsed_s": None,
            "error": None,
        }
        self.last_job: Job | None = None

    def snapshot(self) -> dict[str, Any]:
        with self._lock:
            return dict(self._state)

    def set_job(self, job: Job) -> None:
        with self._lock:
            self.last_job = job

    def begin(self, job_id: str, url: str) -> None:
        with self._lock:
            self._state = {
                "state": "running",
                "job_id": job_id,
                "url": url,
                "status": None,
                "bytes": None,
                "elapsed_s": None,
                "error": None,
            }

    def succeed(self, job_id: str, *, status: int, size: int, elapsed_s: float) -> None:
        with self._lock:
            self._state = {
                "state": "done",
                "job_id": job_id,
                "url": self._state.get("url"),
                "status": status,
                "bytes": size,
                "elapsed_s": elapsed_s,
                "error": None,
            }

    def fail(self, job_id: str, message: str) -> None:
        with self._lock:
            self._state = {
                "state": "error",
                "job_id": job_id,
                "url": self._state.get("url"),
                "status": None,
                "bytes": None,
                "elapsed_s": None,
                "error": message,
            }


def _latest_job(ctx: PluginContext) -> Mapping[str, Any] | None:
    jobs = ctx.jobs.list()
    if not jobs:
        return None
    return jobs[-1].model_dump(mode="json")


def apply(ctx: PluginContext, config: Config) -> None:
    """Register the service/routes and return immediately; no network here."""
    service = FetchService()
    ctx.provide("fetch", service, priority=PLUGIN.priority)

    router = ctx.require("http").router_for(ctx.plugin_id)

    def fetch(job: Job) -> dict[str, Any]:
        """Run in the plugin's managed worker pool, never on the lifecycle lane."""
        started = time.monotonic()
        service.begin(job.id, config.url)
        job.checkpoint()
        request = urllib.request.Request(
            config.url,
            headers={"User-Agent": "trellis-fetch-example/1.0"},
        )
        try:
            # The socket timeout bounds one blocking read; the job budget set by
            # ``timeout=config.timeout_s`` bounds total execution and is
            # cooperative.  Both default to 5 seconds.
            with urllib.request.urlopen(request, timeout=config.timeout_s) as response:
                status = int(getattr(response, "status", None) or response.getcode())
                chunks: list[bytes] = []
                while True:
                    job.checkpoint()
                    chunk = response.read(65536)
                    if not chunk:
                        break
                    chunks.append(chunk)
            body = b"".join(chunks)
        except BaseException as exc:
            service.fail(job.id, f"{type(exc).__name__}: {exc}")
            raise
        elapsed = time.monotonic() - started
        service.succeed(job.id, status=status, size=len(body), elapsed_s=elapsed)
        return {
            "url": config.url,
            "status": status,
            "bytes": len(body),
            "elapsed_s": elapsed,
        }

    def start_job() -> Job:
        job = ctx.jobs.submit("fetch", fetch, timeout=config.timeout_s)
        service.set_job(job)
        return job

    def handle_start(_request: HttpRequest) -> HttpResponse:
        job = start_job()
        return json_response(job.info.model_dump(mode="json"), status=202)

    def handle_status(_request: HttpRequest) -> HttpResponse:
        return json_response(
            {
                "plugin_id": ctx.plugin_id,
                "service": service.snapshot(),
                "job": _latest_job(ctx),
            }
        )

    router.route("GET", "/api/fetch/status", handle_status)
    router.route("POST", "/api/fetch/run", handle_start)
