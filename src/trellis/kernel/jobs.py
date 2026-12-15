"""Per-plugin managed background jobs (T2).

The lifecycle lane is for short control work: ``apply``, disposers, control
events.  This module adds a separate, per-plugin worker pool for longer work
(network, scans, maintenance).  A plugin's job pool is bound to its activation
generation; disposing that activation cancels queued/running jobs and stops the
pool, and an old context can never submit into a newer generation.

Cancellation and timeouts are cooperative.  Python cannot kill a thread, so a
job function must observe its :class:`Job` token (``checkpoint()`` / ``sleep()``)
or return on its own.  A job that ignores cancellation stays ``running`` with
``cancel_requested=true`` until it returns; its late result is discarded.
"""

from __future__ import annotations

import itertools
import logging
import math
import threading
import time
from collections import deque
from collections.abc import Callable
from datetime import datetime, timezone
from enum import Enum
from typing import Any, Literal

from pydantic import BaseModel

from .errors import (
    ActivationClosedError,
    InvalidRequestError,
    JobCancelledError,
    JobError,
    JobQueueFullError,
    JobTimeoutError,
    TrellisError,
)
from .plugin import validate_plugin_id

__all__ = [
    "DEFAULT_CLOSE_TIMEOUT_S",
    "DEFAULT_HISTORY_LIMIT",
    "DEFAULT_MAX_QUEUE",
    "DEFAULT_MAX_WORKERS",
    "Job",
    "JobErrorInfo",
    "JobHub",
    "JobInfo",
    "JobState",
    "PluginJobs",
]

logger = logging.getLogger("trellis.kernel.jobs")

#: Each plugin gets its own bounded worker pool.  Two workers let a plugin keep
#: one slow job from blocking its second independent task; other plugins have
#: their own workers and are not part of this budget.
DEFAULT_MAX_WORKERS = 2

#: Waiting jobs per plugin (jobs already running are not counted).
DEFAULT_MAX_QUEUE = 32

#: Bounded job history per plugin, oldest terminal entries are pruned first.
DEFAULT_HISTORY_LIMIT = 100

#: How long activation teardown waits for cooperative job workers to leave.
DEFAULT_CLOSE_TIMEOUT_S = 2.0

class JobState(str, Enum):
    """Lifecycle of one managed job."""

    QUEUED = "queued"
    RUNNING = "running"
    SUCCEEDED = "succeeded"
    FAILED = "failed"
    CANCELLED = "cancelled"
    TIMED_OUT = "timed_out"


CancelReason = Literal["user", "timeout", "plugin_unloaded"]


class JobErrorInfo(BaseModel):
    """A job failure/cancellation projected for status queries."""

    code: str
    message: str


class JobInfo(BaseModel):
    """Immutable snapshot of one job (safe to serialize in a JSON response)."""

    id: str
    plugin_id: str
    name: str
    state: JobState
    created_at: str
    started_at: str | None = None
    finished_at: str | None = None
    timeout_s: float | None = None
    cancel_requested: bool = False
    cancel_reason: CancelReason | None = None
    error: JobErrorInfo | None = None


def _now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _validate_name(name: str) -> str:
    if not isinstance(name, str) or not name.strip():
        raise InvalidRequestError(
            "job name must be a non-empty string", details={"field": "name"}
        )
    if len(name) > 128:
        raise InvalidRequestError(
            "job name must be at most 128 characters",
            details={"field": "name", "max_length": 128},
        )
    return name


def _validate_timeout(timeout: float | None) -> float | None:
    if timeout is None:
        return None
    if isinstance(timeout, bool) or not isinstance(timeout, (int, float)):
        raise InvalidRequestError(
            "job timeout must be a positive number of seconds or null",
            details={"field": "timeout"},
        )
    value = float(timeout)
    if not math.isfinite(value) or value <= 0:
        raise InvalidRequestError(
            "job timeout must be a positive number of seconds or null",
            details={"field": "timeout"},
        )
    return value


def _validate_seconds(seconds: float) -> float:
    if isinstance(seconds, bool) or not isinstance(seconds, (int, float)):
        raise InvalidRequestError(
            "job sleep duration must be a non-negative number of seconds",
            details={"field": "seconds"},
        )
    value = float(seconds)
    if not math.isfinite(value) or value < 0:
        raise InvalidRequestError(
            "job sleep duration must be a non-negative number of seconds",
            details={"field": "seconds"},
        )
    return value


def _exception_for_reason(job: _JobRecord, reason: CancelReason) -> TrellisError:
    details = {"job_id": job.id, "plugin_id": job.plugin_id, "reason": reason}
    if reason == "timeout":
        return JobTimeoutError(
            f"job {job.name!r} exceeded its {job.timeout_s} second timeout",
            details=details,
        )
    if reason == "plugin_unloaded":
        return JobCancelledError(
            f"job {job.name!r} was cancelled because its plugin activation closed",
            details=details,
        )
    return JobCancelledError(f"job {job.name!r} was cancelled", details=details)


class _JobRecord:
    """Internal mutable state guarded by its pool's condition."""

    __slots__ = (
        "cancel_event",
        "cancel_reason",
        "cancel_requested",
        "created_at",
        "deadline",
        "error",
        "finished_at",
        "fn",
        "id",
        "name",
        "plugin_id",
        "result",
        "sequence",
        "started_at",
        "state",
        "timeout_s",
        "timer",
    )

    def __init__(
        self,
        *,
        job_id: str,
        sequence: int,
        plugin_id: str,
        name: str,
        fn: Callable[[Job], Any],
        timeout_s: float | None,
    ) -> None:
        self.id = job_id
        self.sequence = sequence
        self.plugin_id = plugin_id
        self.name = name
        self.fn: Callable[[Job], Any] | None = fn
        self.timeout_s = timeout_s
        self.created_at = _now_iso()
        self.started_at: str | None = None
        self.finished_at: str | None = None
        self.state: JobState = JobState.QUEUED
        self.cancel_requested = False
        self.cancel_reason: CancelReason | None = None
        self.error: JobErrorInfo | None = None
        self.result: Any = None
        self.deadline: float | None = None
        self.cancel_event = threading.Event()
        self.timer: threading.Timer | None = None


class Job:
    """Handle passed to a job function and returned by :meth:`PluginJobs.submit`."""

    __slots__ = ("_pool", "_record")

    def __init__(self, pool: _PluginJobPool, record: _JobRecord) -> None:
        self._pool = pool
        self._record = record

    @property
    def id(self) -> str:
        return self._record.id

    @property
    def plugin_id(self) -> str:
        return self._record.plugin_id

    @property
    def name(self) -> str:
        return self._record.name

    @property
    def timeout_s(self) -> float | None:
        return self._record.timeout_s

    @property
    def state(self) -> JobState:
        return self._pool.info(self).state

    @property
    def cancelled(self) -> bool:
        """True as soon as cancellation or timeout has been requested."""
        return self._record.cancel_event.is_set()

    @property
    def remaining(self) -> float | None:
        """Seconds left in the execution budget, or ``None`` without a timeout."""
        return self._pool.remaining(self._record)

    @property
    def info(self) -> JobInfo:
        return self._pool.info(self)

    @property
    def result(self) -> Any:
        """Return the function result, or fail with the job's final state."""
        return self._pool.result(self._record)

    def checkpoint(self) -> None:
        """Cooperatively raise if cancellation or timeout was requested."""
        self._pool.checkpoint(self._record)

    def sleep(self, seconds: float) -> None:
        """Sleep up to ``seconds``, waking immediately on cancel/timeout."""
        delay = _validate_seconds(seconds)
        end = time.monotonic() + delay
        while True:
            self._pool.checkpoint(self._record)
            remaining = end - time.monotonic()
            if remaining <= 0:
                return
            job_remaining = self._pool.remaining(self._record)
            if job_remaining is not None:
                if job_remaining <= 0:
                    self._pool.checkpoint(self._record)
                    return
                remaining = min(remaining, job_remaining)
            if self._record.cancel_event.wait(remaining):
                self._pool.checkpoint(self._record)

    def cancel(self) -> bool:
        """Ask the job to stop; queued jobs are cancelled before they run."""
        return self._pool.cancel(self._record.id)

    def wait(self, timeout: float | None = None) -> JobInfo:
        """Wait up to ``timeout`` for a terminal state and return a snapshot."""
        if timeout is not None and (
            isinstance(timeout, bool)
            or not isinstance(timeout, (int, float))
            or not math.isfinite(float(timeout))
            or float(timeout) < 0
        ):
            raise InvalidRequestError(
                "job wait timeout must be a non-negative number of seconds or null",
                details={"field": "timeout"},
            )
        return self._pool.wait(self._record, timeout=None if timeout is None else float(timeout))


class PluginJobs:
    """Per-activation facade exposed as ``ctx.jobs``."""

    def __init__(
        self,
        hub: JobHub,
        plugin_id: str,
        generation: int,
        *,
        lane_runner: Callable[[Callable[[], Any], str], Any] | None = None,
    ) -> None:
        self._hub = hub
        self._plugin_id = plugin_id
        self._generation = generation
        self._lane_runner = lane_runner

    @property
    def plugin_id(self) -> str:
        return self._plugin_id

    @property
    def generation(self) -> int:
        return self._generation

    def submit(
        self,
        name: str,
        fn: Callable[[Job], Any],
        *,
        timeout: float | None = None,
    ) -> Job:
        """Start ``fn(job)`` on this plugin's own worker pool.

        The timeout budget starts when the worker picks the job up, not while
        it waits in the queue.  The call returns immediately.
        """
        clean_name = _validate_name(name)
        clean_timeout = _validate_timeout(timeout)
        if not callable(fn):
            raise InvalidRequestError(
                "job function must be callable", details={"field": "fn"}
            )
        scope = self._scope()
        if scope is None:
            raise self._closed()
        return scope.submit(clean_name, fn, timeout=clean_timeout)

    def list(self) -> list[JobInfo]:
        """Return the current activation's live and recent jobs."""
        scope = self._scope()
        return [] if scope is None else scope.list()

    def get(self, job_id: str) -> JobInfo | None:
        scope = self._scope()
        return None if scope is None else scope.get(job_id)

    def cancel(self, job_id: str) -> bool:
        scope = self._scope()
        return False if scope is None else scope.cancel(job_id)

    def counts(self) -> dict[str, int]:
        """Counts by job state for this activation (all six states present)."""
        return _counts(self.list())

    def run_on_lane(
        self,
        fn: Callable[[], Any],
        *,
        name: str = "job-callback",
    ) -> Any:
        """Run a short callback on this plugin's lifecycle lane.

        Job threads are deliberately not the plugin lane: they may read services
        but cannot register/dispose.  A job that needs to publish a registration
        can use this bridge; the callback still goes through the lane's admission
        budget and the activation-generation check.  Do not put long work here.
        """
        clean_name = _validate_name(name)
        if not callable(fn):
            raise InvalidRequestError(
                "lane callback must be callable", details={"field": "fn"}
            )
        if self._lane_runner is None:
            raise JobError(
                "this job facade is not bound to an execution lane",
                details={"plugin_id": self._plugin_id},
            )
        if self._scope() is None:
            raise self._closed()
        return self._lane_runner(fn, clean_name)

    def _scope(self) -> _PluginJobPool | None:
        return self._hub.scope(self._plugin_id, self._generation)

    def _closed(self) -> ActivationClosedError:
        return ActivationClosedError(
            f"plugin {self._plugin_id!r} has no open activation for ctx.jobs "
            f"(generation {self._generation})",
            details={
                "plugin_id": self._plugin_id,
                "operation": "jobs",
                "generation": self._generation,
            },
        )


class JobHub:
    """Registry of active per-plugin job pools (kernel/internal + HTTP view)."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._scopes: dict[str, _PluginJobPool] = {}
        self._sequence = itertools.count(1)

    def bind(
        self,
        plugin_id: str,
        generation: int,
        *,
        lane_runner: Callable[[Callable[[], Any], str], Any] | None = None,
    ) -> PluginJobs:
        validate_plugin_id(plugin_id)
        return PluginJobs(
            self, plugin_id, generation, lane_runner=lane_runner
        )

    def open(self, plugin_id: str, generation: int) -> None:
        validate_plugin_id(plugin_id)
        with self._lock:
            old = self._scopes.get(plugin_id)
            if old is not None and old.generation == generation:
                return
            self._scopes.pop(plugin_id, None)
        if old is not None:
            old.close(timeout=DEFAULT_CLOSE_TIMEOUT_S)
        with self._lock:
            self._scopes[plugin_id] = _PluginJobPool(self, plugin_id, generation)

    def scope(self, plugin_id: str, generation: int) -> _PluginJobPool | None:
        with self._lock:
            pool = self._scopes.get(plugin_id)
            if pool is None or pool.generation != generation or pool.closed:
                return None
            return pool

    def close(self, plugin_id: str, generation: int, *, timeout: float | None = None) -> int:
        with self._lock:
            pool = self._scopes.get(plugin_id)
            if pool is None or pool.generation != generation:
                return 0
            self._scopes.pop(plugin_id, None)
        return pool.close(
            timeout=DEFAULT_CLOSE_TIMEOUT_S if timeout is None else timeout
        )

    def close_all(self, *, timeout: float = DEFAULT_CLOSE_TIMEOUT_S) -> None:
        with self._lock:
            pools = list(self._scopes.values())
            self._scopes.clear()
        for pool in pools:
            pool.close(timeout=timeout)

    def snapshot(self) -> list[JobInfo]:
        """All jobs across currently mounted plugin activations."""
        with self._lock:
            pools = sorted(self._scopes.values(), key=lambda pool: pool.plugin_id)
        jobs: list[JobInfo] = []
        for pool in pools:
            jobs.extend(pool.list())
        return jobs

    def get(self, job_id: str) -> JobInfo | None:
        with self._lock:
            pools = list(self._scopes.values())
        for pool in pools:
            found = pool.get(job_id)
            if found is not None:
                return found
        return None

    def counts(self) -> dict[str, int]:
        return _counts(self.snapshot())

    def _new_job(self) -> tuple[str, int]:
        with self._lock:
            sequence = next(self._sequence)
        return f"job-{sequence}", sequence


class _PluginJobPool:
    """One activation's daemon worker pool + queue + bounded history."""

    def __init__(self, hub: JobHub, plugin_id: str, generation: int) -> None:
        self._hub = hub
        self.plugin_id = plugin_id
        self.generation = generation
        self._max_workers = max(1, int(DEFAULT_MAX_WORKERS))
        self._max_queue = max(1, int(DEFAULT_MAX_QUEUE))
        self._history_limit = max(1, int(DEFAULT_HISTORY_LIMIT))
        self._cond = threading.Condition(threading.Lock())
        self._queue: deque[_JobRecord] = deque()
        self._records: dict[str, _JobRecord] = {}
        self._history: list[_JobRecord] = []
        self._threads: list[threading.Thread] = []
        self._worker_counter = 0
        self._running = 0
        self._closed = False
        self._local = threading.local()

    @property
    def closed(self) -> bool:
        with self._cond:
            return self._closed

    # ── submission ───────────────────────────────────────────────────────

    def submit(
        self,
        name: str,
        fn: Callable[[Job], Any],
        *,
        timeout: float | None,
    ) -> Job:
        with self._cond:
            if self._closed:
                raise ActivationClosedError(
                    f"plugin {self.plugin_id!r} job pool is closed",
                    details={"plugin_id": self.plugin_id, "generation": self.generation},
                )
            if len(self._queue) >= self._max_queue:
                raise JobQueueFullError(
                    f"plugin {self.plugin_id!r} job queue is full",
                    details={
                        "plugin_id": self.plugin_id,
                        "max_workers": self._max_workers,
                        "max_queue": self._max_queue,
                    },
                )
            job_id, sequence = self._hub._new_job()
            record = _JobRecord(
                job_id=job_id,
                sequence=sequence,
                plugin_id=self.plugin_id,
                name=name,
                fn=fn,
                timeout_s=timeout,
            )
            handle = Job(self, record)
            self._records[job_id] = record
            self._history.append(record)
            self._queue.append(record)
            self._ensure_worker_locked()
            self._cond.notify_all()
            return handle

    # ── queries ──────────────────────────────────────────────────────────

    def info(self, job: Job) -> JobInfo:
        with self._cond:
            return self._snapshot_locked(job._record)

    def remaining(self, record: _JobRecord) -> float | None:
        with self._cond:
            if record.deadline is None:
                return record.timeout_s
            return max(0.0, record.deadline - time.monotonic())

    def result(self, record: _JobRecord) -> Any:
        with self._cond:
            if record.state is JobState.SUCCEEDED:
                return record.result
            if record.state in (JobState.QUEUED, JobState.RUNNING):
                raise JobError(
                    f"job {record.id} has not finished",
                    details={"job_id": record.id, "state": record.state.value},
                )
            raise JobError(
                f"job {record.id} ended in state {record.state.value}",
                details={
                    "job_id": record.id,
                    "state": record.state.value,
                    "reason": record.cancel_reason,
                },
            )

    def list(self) -> list[JobInfo]:
        with self._cond:
            return [self._snapshot_locked(record) for record in self._history]

    def get(self, job_id: str) -> JobInfo | None:
        with self._cond:
            record = self._records.get(job_id)
            return None if record is None else self._snapshot_locked(record)

    def wait(self, record: _JobRecord, timeout: float | None) -> JobInfo:
        if getattr(self._local, "record", None) is record:
            raise JobError(
                "a job cannot wait for itself",
                details={"job_id": record.id},
            )
        deadline = None if timeout is None else time.monotonic() + timeout
        with self._cond:
            while record.state not in (JobState.SUCCEEDED, JobState.FAILED, JobState.CANCELLED, JobState.TIMED_OUT):
                remaining = None if deadline is None else deadline - time.monotonic()
                if remaining is not None and remaining <= 0:
                    break
                self._cond.wait(remaining)
            return self._snapshot_locked(record)

    def cancel(self, job_id: str) -> bool:
        with self._cond:
            record = self._records.get(job_id)
            if record is None:
                return False
            return self._request_cancel_locked(record, "user")

    # ── cooperative checks ───────────────────────────────────────────────

    def checkpoint(self, record: _JobRecord) -> None:
        with self._cond:
            if record.state in (JobState.QUEUED, JobState.RUNNING):
                self._expire_if_due_locked(record)
                if record.cancel_requested and record.cancel_reason is not None:
                    raise _exception_for_reason(record, record.cancel_reason)

    # ── shutdown ─────────────────────────────────────────────────────────

    def close(self, *, timeout: float) -> int:
        with self._cond:
            if self._closed and not any(thread.is_alive() for thread in self._threads):
                return 0
            self._closed = True
            for record in list(self._queue):
                self._cancel_queued_locked(record, "plugin_unloaded")
            for record in self._records.values():
                if record.state is JobState.RUNNING:
                    self._request_cancel_locked(record, "plugin_unloaded")
            threads = list(self._threads)
            self._cond.notify_all()

        deadline = time.monotonic() + max(0.0, timeout)
        current = threading.current_thread()
        for thread in threads:
            if thread is current:
                continue
            remaining = max(0.0, deadline - time.monotonic())
            thread.join(remaining)
        lingering = [thread.name for thread in threads if thread.is_alive()]
        if lingering:
            logger.warning(
                "plugin.jobs_lingering plugin=%s generation=%s threads=%s",
                self.plugin_id,
                self.generation,
                ", ".join(lingering),
            )
        return len(lingering)

    # ── worker ───────────────────────────────────────────────────────────

    def _ensure_worker_locked(self) -> None:
        if not self._queue or len(self._threads) >= self._max_workers:
            return
        self._worker_counter += 1
        thread = threading.Thread(
            target=self._worker,
            name=f"trellis-job-{self.plugin_id}-{self._worker_counter}",
            daemon=True,
        )
        self._threads.append(thread)
        thread.start()

    def _worker(self) -> None:
        while True:
            with self._cond:
                while not self._queue and not self._closed:
                    self._cond.wait()
                if not self._queue:
                    return
                record = self._queue.popleft()
                if record.state is not JobState.QUEUED:
                    continue
                record.state = JobState.RUNNING
                record.started_at = _now_iso()
                self._running += 1
                if record.timeout_s is not None:
                    record.deadline = time.monotonic() + record.timeout_s
                    self._arm_timer_locked(record)
                self._ensure_worker_locked()
                self._cond.notify_all()
            self._local.record = record
            outcome: Any = None
            failure: BaseException | None = None
            try:
                if record.fn is not None:
                    outcome = record.fn(Job(self, record))
            except BaseException as exc:  # job code must not kill the worker
                failure = exc
            finally:
                self._local.record = None
            with self._cond:
                self._finish_locked(record, outcome, failure)
                self._running = max(0, self._running - 1)
                self._cond.notify_all()

    # ── state transitions (caller holds ``_cond``) ───────────────────────

    def _finish_locked(
        self,
        record: _JobRecord,
        result: Any,
        failure: BaseException | None,
    ) -> None:
        if record.state is not JobState.RUNNING:
            return
        record.fn = None
        record.finished_at = _now_iso()
        self._cancel_timer_locked(record)
        self._expire_if_due_locked(record)

        if isinstance(failure, JobTimeoutError):
            record.cancel_requested = True
            if record.cancel_reason is None:
                record.cancel_reason = "timeout"
            record.cancel_event.set()
        elif isinstance(failure, JobCancelledError):
            record.cancel_requested = True
            if record.cancel_reason is None:
                record.cancel_reason = "user"
            record.cancel_event.set()

        if record.cancel_requested and record.cancel_reason is not None:
            if record.cancel_reason == "timeout":
                record.state = JobState.TIMED_OUT
                record.error = _error_from_exception(
                    _exception_for_reason(record, "timeout")
                )
            else:
                record.state = JobState.CANCELLED
                record.error = _error_from_exception(
                    _exception_for_reason(record, record.cancel_reason)
                )
            record.result = None
        elif failure is None:
            record.state = JobState.SUCCEEDED
            record.error = None
            record.result = result
        else:
            record.state = JobState.FAILED
            record.error = _error_from_exception(failure)
            record.result = None
            if isinstance(failure, TrellisError):
                logger.warning(
                    "plugin.job_failed id=%s job=%s code=%s message=%s",
                    record.id,
                    record.name,
                    failure.code,
                    failure.message,
                )
            else:
                logger.error(
                    "plugin.job_failed id=%s job=%s error=%s",
                    record.id,
                    record.name,
                    type(failure).__name__,
                    exc_info=(type(failure), failure, failure.__traceback__),
                )
        if record.state is JobState.CANCELLED and record.cancel_reason == "plugin_unloaded":
            record.error = JobErrorInfo(
                code="job_cancelled",
                message=f"job {record.name!r} was cancelled because its plugin activation closed",
            )
        self._prune_locked()
        self._cond.notify_all()

    def _request_cancel_locked(self, record: _JobRecord, reason: CancelReason) -> bool:
        if record.state in (JobState.SUCCEEDED, JobState.FAILED, JobState.CANCELLED, JobState.TIMED_OUT):
            return False
        if not record.cancel_requested:
            record.cancel_requested = True
            record.cancel_reason = reason
        record.cancel_event.set()
        self._cancel_timer_locked(record)
        if record.state is JobState.QUEUED:
            self._cancel_queued_locked(record, record.cancel_reason or reason)
        self._cond.notify_all()
        return True

    def _cancel_queued_locked(self, record: _JobRecord, reason: CancelReason) -> None:
        if record.state is not JobState.QUEUED:
            return
        try:
            self._queue.remove(record)
        except ValueError:
            return
        record.cancel_requested = True
        if record.cancel_reason is None:
            record.cancel_reason = reason
        record.cancel_event.set()
        record.state = JobState.CANCELLED
        record.finished_at = _now_iso()
        record.fn = None
        record.error = _error_from_exception(_exception_for_reason(record, reason))
        self._cond.notify_all()

    def _expire_if_due_locked(self, record: _JobRecord) -> None:
        if record.cancel_requested or record.deadline is None:
            return
        if record.state not in (JobState.QUEUED, JobState.RUNNING):
            return
        if time.monotonic() < record.deadline:
            return
        self._request_cancel_locked(record, "timeout")

    def _arm_timer_locked(self, record: _JobRecord) -> None:
        if record.timeout_s is None or record.deadline is None:
            return
        delay = max(0.0, record.deadline - time.monotonic())
        timer = threading.Timer(delay, self._on_timer, args=(record,))
        timer.name = f"trellis-job-timeout-{record.id}"
        timer.daemon = True
        record.timer = timer
        timer.start()

    def _on_timer(self, record: _JobRecord) -> None:
        with self._cond:
            if record.state is not JobState.RUNNING or record.cancel_requested:
                return
            deadline = record.deadline
            if deadline is None:
                return
            now = time.monotonic()
            if now < deadline:
                # Timer wakeups can land marginally early on some platforms; do
                # not silently lose the timeout in that case.
                self._arm_timer_locked(record)
                return
            self._request_cancel_locked(record, "timeout")

    def _cancel_timer_locked(self, record: _JobRecord) -> None:
        if record.timer is not None:
            record.timer.cancel()
            record.timer = None

    def _prune_locked(self) -> None:
        while len(self._history) > self._history_limit:
            victim = next(
                (
                    item
                    for item in self._history
                    if item.state in (JobState.SUCCEEDED, JobState.FAILED, JobState.CANCELLED, JobState.TIMED_OUT)
                ),
                None,
            )
            if victim is None:
                return
            self._history.remove(victim)
            self._records.pop(victim.id, None)

    def _snapshot_locked(self, record: _JobRecord) -> JobInfo:
        return JobInfo(
            id=record.id,
            plugin_id=record.plugin_id,
            name=record.name,
            state=record.state,
            created_at=record.created_at,
            started_at=record.started_at,
            finished_at=record.finished_at,
            timeout_s=record.timeout_s,
            cancel_requested=record.cancel_requested,
            cancel_reason=record.cancel_reason,
            error=record.error,
        )


def _error_from_exception(exc: BaseException) -> JobErrorInfo:
    if isinstance(exc, TrellisError):
        return JobErrorInfo(code=exc.code, message=exc.message)
    return JobErrorInfo(code="job_failed", message=f"{type(exc).__name__}: {exc}")


def _counts(jobs: list[JobInfo]) -> dict[str, int]:
    counts = {state.value: 0 for state in JobState}
    for job in jobs:
        counts[job.state.value] += 1
    return counts
