"""T2 managed background jobs.

Covers ``docs/ctx-contracts.md`` §1.5, ``docs/plugin-api.md`` §4.1 and
``docs/http-api.md`` §9.4.  Concurrency tests coordinate with ``Event`` and
bounded waits; only timeout tests rely on a short real deadline.
"""

from __future__ import annotations

import threading
from collections.abc import Callable
from typing import Any

import pytest

import support
from support import AppClient, PluginFactory
from trellis.kernel import jobs as jobs_module
from trellis.kernel.errors import (
    ActivationClosedError,
    JobError,
    JobQueueFullError,
    JobTimeoutError,
)
from trellis.kernel.jobs import JobState
from trellis.services.http import DefaultHttpHost


class _Calls:
    """Run calls with a deadline so a regression fails instead of hanging."""

    def __init__(self) -> None:
        self._threads: list[threading.Thread] = []

    def run(self, action: Callable[[], object], *, deadline: float = 3.0) -> BaseException | None:
        results: list[BaseException | None] = []

        def runner() -> None:
            try:
                action()
            except BaseException as exc:
                results.append(exc)
            else:
                results.append(None)

        thread = threading.Thread(target=runner, daemon=True)
        self._threads.append(thread)
        thread.start()
        thread.join(deadline)
        assert not thread.is_alive(), "call did not return within the deadline"
        assert len(results) == 1, "call finished without an outcome"
        return results[0]

    def join_all(self, timeout: float = 5.0) -> None:
        for thread in self._threads:
            thread.join(timeout)
            assert not thread.is_alive(), "a call never finished"


@pytest.fixture
def gate_factory() -> Any:
    """Named Events imported by generated plugins; cleaned up per test."""
    created: list[str] = []

    def make(name: str) -> threading.Event:
        event = threading.Event()
        support.PLUGIN_GATE_ENTERED[name] = event
        created.append(name)
        return event

    yield make
    for name in created:
        support.PLUGIN_GATE_ENTERED.pop(name, None)


def _job_plugin(
    plugin_factory: PluginFactory,
    plugin_id: str,
    *,
    key: str,
    extra_body: str = "",
) -> Any:
    body = (
        "    service.jobs = ctx.jobs\n"
        "    service.handles = []\n"
        f"{extra_body}"
        f'    return ctx.provide("{key}", service, priority=PLUGIN.priority)\n'
    )
    return plugin_factory(plugin_id, key=key, apply_body=body)


def _job_threads(plugin_id: str) -> list[threading.Thread]:
    prefix = f"trellis-job-{plugin_id}-"
    return [thread for thread in threading.enumerate() if thread.name.startswith(prefix)]


# ── Job API ─────────────────────────────────────────────────────────────────


def test_job_states_errors_result_and_cancel(
    kernel_factory: Any, plugin_factory: PluginFactory, tmp_path: Any
) -> None:
    path = _job_plugin(plugin_factory, "acme.jobs", key="demo")
    kernel = kernel_factory(tmp_path / "kernel", plugins=[("acme.jobs", path)])
    jobs = kernel.ctx.get("demo").jobs

    success = jobs.submit("returns-a-value", lambda job: "ok")
    success_info = success.wait(2)
    assert success_info.state is JobState.SUCCEEDED
    assert success.result == "ok"
    assert jobs.get(success.id) is not None
    assert success_info.plugin_id == "acme.jobs"

    def boom(job: Any) -> None:
        raise RuntimeError("boom")

    failed = jobs.submit("fails", boom)
    failed_info = failed.wait(2)
    assert failed_info.state is JobState.FAILED
    assert failed_info.error is not None
    assert failed_info.error.code == "job_failed"
    assert "boom" in failed_info.error.message
    with pytest.raises(JobError):
        _ = failed.result

    entered = threading.Event()
    timeout_entered = threading.Event()

    def blocked(job: Any) -> None:
        entered.set()
        job.sleep(30)

    def timeout_blocked(job: Any) -> None:
        timeout_entered.set()
        job.sleep(30)

    cancelled = jobs.submit("blocked", blocked)
    assert entered.wait(5), "the job never started"
    assert cancelled.cancel() is True
    cancelled_info = cancelled.wait(2)
    assert cancelled_info.state is JobState.CANCELLED
    assert cancelled_info.cancel_requested is True
    assert cancelled_info.cancel_reason == "user"
    assert cancelled_info.error is not None
    assert cancelled_info.error.code == "job_cancelled"

    timed_out = jobs.submit("times-out", timeout_blocked, timeout=0.1)
    assert timeout_entered.wait(5), "the timeout job never started"
    timed_info = timed_out.wait(2)
    assert timed_info.state is JobState.TIMED_OUT
    assert timed_info.cancel_requested is True
    assert timed_info.cancel_reason == "timeout"
    assert timed_info.error is not None
    assert timed_info.error.code == "job_timeout"
    assert timed_info.timeout_s == 0.1

    assert jobs.counts()["succeeded"] == 1
    assert jobs.counts()["failed"] == 1
    assert jobs.counts()["cancelled"] == 1
    assert jobs.counts()["timed_out"] == 1

    def raises_timeout(job: Any) -> None:
        raise JobTimeoutError("forced")

    timeout_exc = jobs.submit("raises-timeout", raises_timeout, timeout=5).wait(2)
    assert timeout_exc.state is JobState.TIMED_OUT


# ── isolation / lifecycle ───────────────────────────────────────────────────


def test_slow_job_is_isolated_and_reload_queue_stays_responsive(
    kernel_factory: Any,
    plugin_factory: PluginFactory,
    tmp_path: Any,
    gate_factory: Any,
) -> None:
    entered = gate_factory("job-running")
    first_path = _job_plugin(
        plugin_factory,
        "acme.a",
        key="demo.a",
        extra_body=(
            "    def _slow(job):\n"
            "        import support as _test_support\n"
            "        _test_support.PLUGIN_GATE_ENTERED['job-running'].set()\n"
            "        job.sleep(30)\n"
            "    service.handles.append(ctx.jobs.submit('slow', _slow))\n"
        ),
    )
    second_path = _job_plugin(plugin_factory, "acme.b", key="demo.b")
    kernel = kernel_factory(
        tmp_path / "kernel",
        plugins=[("acme.a", first_path), ("acme.b", second_path)],
    )
    first_service = kernel.ctx.get("demo.a")
    slow_job = first_service.handles[0]
    assert entered.wait(5), "the slow job did not start"

    calls = _Calls()
    try:
        # B's lifecycle write runs on B's lane while A's job occupies A's pool.
        error = calls.run(
            lambda: kernel.manager.set_config("acme.b", {"label": "while-a-job-runs"})
        )
        assert error is None, f"B's write waited for A's job: {error!r}"
        assert kernel.manager.get("acme.b").config["label"] == "while-a-job-runs"

        # The bounded kernel queue is independent of the plugin job pools.
        future = kernel.ctx.reload_queue.submit(lambda: "queue-ok")
        assert future.result(timeout=2) == "queue-ok"

        # B's new activation has its own facade and job pool; the write above
        # reloaded B, so capture the current service instead of the old one.
        second_service = kernel.ctx.get("demo.b")
        b_job = second_service.jobs.submit("quick", lambda job: 7)
        assert b_job.wait(2).state is JobState.SUCCEEDED
        assert b_job.result == 7
    finally:
        assert slow_job.cancel() is True
        assert slow_job.wait(2).state is JobState.CANCELLED
        calls.join_all()


def test_disable_cancels_queued_and_running_jobs_and_cleans_threads(
    kernel_factory: Any,
    plugin_factory: PluginFactory,
    tmp_path: Any,
    monkeypatch: pytest.MonkeyPatch,
    gate_factory: Any,
) -> None:
    monkeypatch.setattr(jobs_module, "DEFAULT_MAX_WORKERS", 1)
    monkeypatch.setattr(jobs_module, "DEFAULT_MAX_QUEUE", 1)
    entered = gate_factory("job-blocked")
    path = _job_plugin(
        plugin_factory,
        "acme.jobs",
        key="demo",
        extra_body=(
            "    def _blocked(job):\n"
            "        import support as _test_support\n"
            "        _test_support.PLUGIN_GATE_ENTERED['job-blocked'].set()\n"
            "        job.sleep(30)\n"
            "    def _queued(job):\n"
            "        import support as _test_support\n"
            "        _test_support.PLUGIN_OBSERVATIONS['job-ran'] = True\n"
            "    service.handles.append(ctx.jobs.submit('blocked', _blocked))\n"
            "    service.handles.append(ctx.jobs.submit('queued', _queued))\n"
        ),
    )
    kernel = kernel_factory(tmp_path / "kernel", plugins=[("acme.jobs", path)])
    service = kernel.ctx.get("demo")
    blocked, queued = service.handles
    assert entered.wait(5), "the blocking job did not start"

    with pytest.raises(JobQueueFullError):
        service.jobs.submit("overflow", lambda job: None)

    result = kernel.manager.disable("acme.jobs")
    assert result.applied is True
    assert blocked.wait(2).state is JobState.CANCELLED
    assert blocked.info.cancel_reason == "plugin_unloaded"
    assert queued.info.state is JobState.CANCELLED
    assert queued.info.cancel_reason == "plugin_unloaded"
    support.PLUGIN_OBSERVATIONS.pop("job-ran", None)
    assert _job_threads("acme.jobs") == []

    with pytest.raises(ActivationClosedError):
        service.jobs.submit("late", lambda job: None)


def test_job_can_send_registration_work_back_to_its_lane(
    kernel_factory: Any, plugin_factory: PluginFactory, tmp_path: Any
) -> None:
    path = plugin_factory(
        "acme.jobs",
        key="demo",
        apply_body=(
            "    import threading\n"
            "    service.jobs = ctx.jobs\n"
            "    service.lane_calls = []\n"
            "    def _register():\n"
            "        service.lane_calls.append(threading.current_thread().name)\n"
            "        ctx.on('acme/from-job', lambda payload: service.lane_calls.append('event'))\n"
            "    def _work(job):\n"
            "        service.lane_calls.append(threading.current_thread().name)\n"
            "        ctx.jobs.run_on_lane(_register, name='register-from-job')\n"
            "    service.handle = ctx.jobs.submit('register', _work)\n"
            "    return ctx.provide('demo', service, priority=PLUGIN.priority)\n"
        ),
    )
    kernel = kernel_factory(tmp_path / "kernel", plugins=[("acme.jobs", path)])
    service = kernel.ctx.get("demo")
    result = service.handle.wait(2)
    assert result.state is JobState.SUCCEEDED
    assert service.lane_calls[0].startswith("trellis-job-acme.jobs-")
    assert service.lane_calls[1].startswith("trellis-plugin-acme.jobs")
    assert kernel.ctx.has_listeners("acme/from-job") is True

    # The listener registered from the lane handles normal synchronous events.
    kernel.ctx.emit("acme/from-job", None)
    assert service.lane_calls[-1] == "event"

    assert kernel.manager.disable("acme.jobs").applied is True
    assert kernel.ctx.has_listeners("acme/from-job") is False


# ── HTTP / baseui data source ───────────────────────────────────────────────


def test_http_jobs_snapshot_contract(
    kernel_factory: Any, plugin_factory: PluginFactory, tmp_path: Any
) -> None:
    path = _job_plugin(plugin_factory, "acme.jobs", key="demo")
    kernel = kernel_factory(tmp_path / "kernel", plugins=[("acme.jobs", path)])
    host = DefaultHttpHost(kernel.ctx, port=0)
    kernel.ctx.provide_kernel("http", host)
    client = AppClient(host.port)
    started = threading.Event()

    def blocked(job: Any) -> None:
        started.set()
        job.sleep(30)

    handle = kernel.ctx.get("demo").jobs.submit("http-visible", blocked, timeout=30)
    try:
        assert started.wait(5), "the job never started"
        response = client.get("/api/jobs")
        assert response.status == 200
        payload = response.json
        assert payload["counts"]["running"] == 1
        assert payload["jobs"][0]["id"] == handle.id
        assert payload["jobs"][0]["plugin_id"] == "acme.jobs"
        assert payload["jobs"][0]["name"] == "http-visible"
        assert payload["jobs"][0]["state"] == "running"
        assert payload["jobs"][0]["timeout_s"] == 30.0
        assert "result" not in payload["jobs"][0]
    finally:
        handle.cancel()
        handle.wait(2)
        host.stop()
        kernel.close()
