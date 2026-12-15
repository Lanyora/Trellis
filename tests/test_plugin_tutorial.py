"""The working plugin tutorial: real example plugin + loopback HTTP server."""

from __future__ import annotations

import json
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

import pytest

from trellis.sdk import JobState, PluginState
from trellis.testing import PluginHarness

REPO_ROOT = Path(__file__).resolve().parents[1]
FETCH_PLUGIN = REPO_ROOT / "examples" / "plugins" / "fetch"
TEMPLATE_PLUGIN = REPO_ROOT / "templates" / "plugin"


class _LoopbackServer(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True


class _Loopback:
    """Tiny `http.server` with deterministic success/failure/slow endpoints."""

    def __init__(self) -> None:
        self.stop_event = threading.Event()
        owner = self

        class Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, format: str, *args: Any) -> None:
                return

            def _send(self, status: int, body: bytes, content_type: str) -> None:
                self.send_response(status)
                self.send_header("Content-Type", content_type)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def do_GET(self) -> None:
                try:
                    if self.path == "/ok":
                        self._send(
                            200,
                            json.dumps({"message": "hello"}).encode("utf-8"),
                            "application/json",
                        )
                    elif self.path == "/fail":
                        self._send(500, b'{"error": "boom"}', "application/json")
                    elif self.path == "/hang":
                        owner.stop_event.wait(2.0)
                        if not owner.stop_event.is_set():
                            self._send(200, b"too late", "text/plain")
                    elif self.path == "/stream":
                        self.send_response(200)
                        self.send_header("Content-Type", "application/octet-stream")
                        self.send_header("Content-Length", "1000000")
                        self.end_headers()
                        for _ in range(500):
                            if owner.stop_event.is_set():
                                return
                            self.wfile.write(b"x" * 1024)
                            self.wfile.flush()
                            time.sleep(0.01)
                    else:
                        self._send(404, b"not found", "text/plain")
                except (BrokenPipeError, ConnectionResetError, OSError):
                    return

        self.server = _LoopbackServer(("127.0.0.1", 0), Handler)
        self.thread = threading.Thread(
            target=self.server.serve_forever,
            name="tutorial-loopback",
            daemon=True,
        )
        self.thread.start()

    @property
    def url(self) -> str:
        host, port = self.server.server_address[:2]
        return f"http://{host}:{port}"

    def close(self) -> None:
        self.stop_event.set()
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(3.0)


@pytest.fixture
def loopback() -> Any:
    server = _Loopback()
    try:
        yield server
    finally:
        server.close()


def _wait_for(predicate, *, timeout: float = 3.0, message: str = "condition not met"):
    deadline = time.monotonic() + timeout
    while True:
        value = predicate()
        if value:
            return value
        if time.monotonic() >= deadline:
            raise AssertionError(message)
        time.sleep(0.01)


def _start_fetch(harness: PluginHarness) -> dict[str, Any]:
    response = harness.client.post("/api/fetch/run")
    assert response.status == 202, response.text
    return response.json


def _terminal_job(harness: PluginHarness, job_id: str, timeout: float = 3.0) -> Any:
    def find() -> Any:
        for job in harness.jobs("example.fetch"):
            if job.id == job_id and job.state not in (JobState.QUEUED, JobState.RUNNING):
                return job
        return None

    return _wait_for(find, timeout=timeout, message=f"job {job_id} did not settle")


def test_example_fetch_success_uses_default_five_second_timeout(
    tmp_path: Path, loopback: _Loopback
) -> None:
    with PluginHarness(tmp_path / "home", http=True) as harness:
        harness.load(
            FETCH_PLUGIN,
            plugin_id="example.fetch",
            config={"url": f"{loopback.url}/ok"},
        )
        record = harness.wait("example.fetch")
        assert record.state is PluginState.ACTIVE
        assert record.config["timeout_s"] == 5.0
        assert harness.service("fetch") is not None

        started = _start_fetch(harness)
        job = _terminal_job(harness, started["id"])
        assert job.name == "fetch"
        assert job.state is JobState.SUCCEEDED
        assert job.timeout_s == 5.0

        service = harness.service("fetch")
        assert service is not None
        snapshot = service.snapshot()
        assert snapshot["state"] == "done"
        assert snapshot["status"] == 200
        assert snapshot["bytes"] == len(b'{"message": "hello"}')

        status = harness.client.get("/api/fetch/status")
        assert status.status == 200
        assert status.json["service"]["state"] == "done"
        assert status.json["job"]["id"] == started["id"]


def test_example_fetch_short_timeout_fails_without_waiting_five_seconds(
    tmp_path: Path, loopback: _Loopback
) -> None:
    with PluginHarness(tmp_path / "home", http=True) as harness:
        harness.load(
            FETCH_PLUGIN,
            plugin_id="example.fetch",
            config={"url": f"{loopback.url}/hang", "timeout_s": 0.2},
        )
        harness.wait("example.fetch")
        started_at = time.monotonic()
        started = _start_fetch(harness)
        job = _terminal_job(harness, started["id"], timeout=3.0)
        assert job.state in (JobState.TIMED_OUT, JobState.FAILED)
        assert job.timeout_s == 0.2
        assert job.error is not None
        assert time.monotonic() - started_at < 2.5

        assert harness.manager.disable("example.fetch").applied is True
        harness.assert_clean("example.fetch")


def test_example_fetch_http_failure_is_a_failed_job(
    tmp_path: Path, loopback: _Loopback
) -> None:
    with PluginHarness(tmp_path / "home", http=True) as harness:
        harness.load(
            FETCH_PLUGIN,
            plugin_id="example.fetch",
            config={"url": f"{loopback.url}/fail", "timeout_s": 1.0},
        )
        harness.wait("example.fetch")
        started = _start_fetch(harness)
        job = _terminal_job(harness, started["id"])
        assert job.state is JobState.FAILED
        assert job.error is not None
        assert "500" in job.error.message or job.error.code == "job_failed"

        service = harness.service("fetch")
        assert service is not None
        assert service.snapshot()["state"] == "error"

        assert harness.manager.disable("example.fetch").applied is True
        harness.assert_clean("example.fetch")


def test_example_fetch_job_cancels_cooperatively(
    tmp_path: Path, loopback: _Loopback
) -> None:
    with PluginHarness(tmp_path / "home", http=True) as harness:
        harness.load(
            FETCH_PLUGIN,
            plugin_id="example.fetch",
            config={"url": f"{loopback.url}/stream", "timeout_s": 2.0},
        )
        harness.wait("example.fetch")
        service = harness.service("fetch")
        assert service is not None

        _start_fetch(harness)
        _wait_for(
            lambda: (
                handle
                if (handle := service.last_job) is not None
                and any(job.state is JobState.RUNNING for job in harness.jobs("example.fetch"))
                else None
            ),
            message="fetch job never started",
        )
        handle = service.last_job
        assert handle is not None
        assert handle.cancel() is True
        info = handle.wait(2.0)
        assert info.state is JobState.CANCELLED
        assert info.cancel_reason == "user"

        assert harness.manager.disable("example.fetch").applied is True
        harness.assert_clean("example.fetch")


def test_example_fetch_disable_cleans_routes_service_jobs_and_threads(
    tmp_path: Path, loopback: _Loopback
) -> None:
    with PluginHarness(tmp_path / "home", http=True) as harness:
        harness.load(
            FETCH_PLUGIN,
            plugin_id="example.fetch",
            config={"url": f"{loopback.url}/stream", "timeout_s": 2.0},
        )
        harness.wait("example.fetch")
        service = harness.service("fetch")
        assert service is not None
        assert harness.http is not None

        _start_fetch(harness)
        _wait_for(
            lambda: (
                handle
                if (handle := service.last_job) is not None
                and any(job.state is JobState.RUNNING for job in harness.jobs("example.fetch"))
                else None
            ),
            message="fetch job never started",
        )
        handle = service.last_job
        assert handle is not None

        assert harness.manager.disable("example.fetch").applied is True
        info = handle.wait(2.0)
        assert info.state is JobState.CANCELLED
        assert info.cancel_reason == "plugin_unloaded"

        harness.assert_clean("example.fetch", timeout=3.0)
        assert harness.service("fetch") is None
        assert harness.jobs("example.fetch") == []
        assert all(
            owner != "example.fetch" for _method, _path, owner in harness.http.routes()
        )
        assert harness.client.get("/api/fetch/status").status == 404
        assert not [
            thread
            for thread in threading.enumerate()
            if thread.name.startswith("trellis-job-example.fetch-")
        ]


def test_template_plugin_loads_and_serves_greeting(tmp_path: Path) -> None:
    with PluginHarness(tmp_path / "home", http=True) as harness:
        record = harness.load(TEMPLATE_PLUGIN, plugin_id="example.template")
        assert record.state is PluginState.ACTIVE
        harness.wait("example.template")
        response = harness.client.get("/api/template/greet?name=Trellis")
        assert response.status == 200
        assert response.json == {"message": "hello, Trellis!"}
        assert harness.manager.disable("example.template").applied is True
        harness.assert_clean("example.template")
