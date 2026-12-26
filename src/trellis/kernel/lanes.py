"""Per-plugin serial execution lanes and the bounded control-event mailbox (T1b).

One daemon thread owns one plugin's lifecycle work and control-event callbacks.
Different plugins run on different threads, so one blocked ``apply()`` or event
listener cannot serialise the whole plugin platform.  Python threads cannot be
killed; the lane therefore only guarantees *admission* and *ordering*.

Lifecycle commands are admitted with a deadline: when the plugin already has an
accepted-but-unfinished lifecycle command, a new command fails fast and is never
queued for later execution.  Control events share the same FIFO but have their
own bounded mailbox; an overflowing mailbox drops its oldest unexecuted event.
"""

from __future__ import annotations

import logging
import threading
from collections import deque
from collections.abc import Callable
from concurrent.futures import Future
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any, Literal, TypeVar, cast

from .errors import PluginWriteBusyError

__all__ = ["DEFAULT_ADMISSION_TIMEOUT_S", "LaneHub", "PluginLane"]

logger = logging.getLogger("trellis.kernel.lanes")

R = TypeVar("R")

#: How long a new lifecycle command waits for the plugin's lifecycle slot.
DEFAULT_ADMISSION_TIMEOUT_S = 2.0

#: Upper bound of unexecuted control events per lane (T1b mailbox).
DEFAULT_EVENT_MAILBOX_SIZE = 64


@dataclass
class _Task:
    kind: Literal["lifecycle", "event"]
    fn: Callable[[], Any]
    future: Future[Any] | None = None
    operation: str = ""
    sequence: int | None = None
    event: str | None = None
    subscription: Any | None = None


@dataclass(frozen=True)
class _Drop:
    sequence: int | None
    event: str | None


class PluginLane:
    """Serial worker for one plugin (or the kernel ``app`` pseudo-plugin)."""

    def __init__(
        self,
        plugin_id: str,
        *,
        event_limit: int = DEFAULT_EVENT_MAILBOX_SIZE,
        set_current: Callable[[str | None], None] | None = None,
    ) -> None:
        self.plugin_id = plugin_id
        self._event_limit = max(1, int(event_limit))
        self._cond = threading.Condition(threading.Lock())
        self._tasks: deque[_Task] = deque()
        self._event_count = 0
        self._lifecycle_busy = False
        # The accepted lifecycle command that owns the lane's admission slot.
        # It is recorded at admission (before the worker runs it) so a rejected
        # same-plugin write can name the holder even while event callbacks are
        # still ahead of it in the lane FIFO.
        self._lifecycle_operation: str | None = None
        self._lifecycle_started_at: str | None = None
        self._running = False
        self._current_operation: str | None = None
        self._current_started: float | None = None
        self._thread: threading.Thread | None = None
        self._closed = False
        self._quarantined = False
        self._last_error: str | None = None
        self._set_current = set_current

    # ── introspection ────────────────────────────────────────────────────

    @property
    def thread(self) -> threading.Thread | None:
        return self._thread

    @property
    def event_limit(self) -> int:
        return self._event_limit

    @property
    def quarantined(self) -> bool:
        with self._cond:
            return self._quarantined

    @property
    def idle(self) -> bool:
        with self._cond:
            return not self._tasks and not self._running and not self._lifecycle_busy

    def snapshot(self) -> dict[str, Any]:
        """Read-only scheduling state (T3 will expose this as JSON)."""
        import time

        with self._cond:
            return {
                "plugin_id": self.plugin_id,
                "state": (
                    "quarantined"
                    if self._quarantined
                    else "running"
                    if self._current_operation is not None
                    else "idle"
                ),
                "current_operation": self._current_operation,
                "started_at": self._current_started,
                "lifecycle_operation": self._lifecycle_operation,
                "lifecycle_started_at": self._lifecycle_started_at,
                "pending_events": self._event_count,
                "lifecycle_busy": self._lifecycle_busy,
                "thread_alive": bool(self._thread and self._thread.is_alive()),
                "last_error": self._last_error,
                "now": time.monotonic(),
            }

    def _lifecycle_holder_locked(self) -> dict[str, Any] | None:
        """The accepted lifecycle command holding the admission slot (lock held)."""
        if not self._lifecycle_busy or self._lifecycle_operation is None:
            return None
        return {
            "plugin_id": self.plugin_id,
            "operation": self._lifecycle_operation,
            "started_at": self._lifecycle_started_at,
        }

    # ── admission ────────────────────────────────────────────────────────

    def enqueue_lifecycle(
        self,
        fn: Callable[[], Any],
        *,
        operation: str,
        timeout: float = DEFAULT_ADMISSION_TIMEOUT_S,
    ) -> Future[Any]:
        """Admit one lifecycle command or fail before enqueueing it."""
        future: Future[Any] = Future()
        deadline = None if timeout is None else _monotonic() + max(0.0, float(timeout))
        with self._cond:
            if self._closed:
                raise PluginWriteBusyError(
                    f"plugin {self.plugin_id!r} execution lane is closed",
                    details={
                        "plugin_id": self.plugin_id,
                        "operation": operation,
                        "reason": "lane_closed",
                    },
                )
            if self._quarantined:
                raise PluginWriteBusyError(
                    f"plugin {self.plugin_id!r} execution lane is quarantined; "
                    "the previous operation has not returned",
                    details={
                        "plugin_id": self.plugin_id,
                        "operation": operation,
                        "reason": "lane_quarantined",
                    },
                )
            while self._lifecycle_busy:
                if self._closed or self._quarantined:
                    raise PluginWriteBusyError(
                        f"plugin {self.plugin_id!r} write is busy",
                        details={
                            "plugin_id": self.plugin_id,
                            "operation": operation,
                            "timeout_seconds": timeout,
                        },
                    )
                remaining = None if deadline is None else deadline - _monotonic()
                if remaining is not None and remaining <= 0:
                    raise _busy(
                        self.plugin_id,
                        operation,
                        timeout,
                        holder=self._lifecycle_holder_locked(),
                    )
                self._cond.wait(remaining)
            self._lifecycle_busy = True
            self._lifecycle_operation = operation
            self._lifecycle_started_at = _iso_now()
            self._tasks.append(
                _Task(kind="lifecycle", fn=fn, future=future, operation=operation)
            )
            self._ensure_thread_locked()
            self._cond.notify_all()
        return future

    def enqueue_event(
        self,
        callback: Callable[[], Any],
        *,
        sequence: int,
        event: str,
        subscription: Any,
    ) -> list[tuple[int, str]]:
        """Append one control-event task, dropping the oldest event on overflow."""
        dropped: list[_Drop] = []
        with self._cond:
            if self._closed or self._quarantined:
                return []
            while self._event_count >= self._event_limit:
                victim = self._oldest_event_locked()
                if victim is None:
                    break
                self._tasks.remove(victim)
                self._event_count -= 1
                dropped.append(_Drop(victim.sequence, victim.event))
            self._tasks.append(
                _Task(
                    kind="event",
                    fn=callback,
                    sequence=sequence,
                    event=event,
                    subscription=subscription,
                )
            )
            self._event_count += 1
            self._ensure_thread_locked()
            self._cond.notify_all()
        return [(item.sequence or 0, item.event or "") for item in dropped]

    # ── wait / shutdown ──────────────────────────────────────────────────

    def wait_idle(self, timeout: float = 5.0) -> bool:
        if self._set_current is not None and _threading_ident() == self.worker_ident:
            return False
        deadline = _monotonic() + max(0.0, float(timeout))
        with self._cond:
            while self._tasks or self._running or self._lifecycle_busy:
                remaining = deadline - _monotonic()
                if remaining <= 0:
                    return False
                self._cond.wait(remaining)
            return True

    @property
    def worker_ident(self) -> int | None:
        thread = self._thread
        return None if thread is None else thread.ident

    def close(self, *, timeout: float = 3.0) -> None:
        """Stop accepting work and let the worker leave (idempotent)."""
        with self._cond:
            if self._closed and not (self._thread and self._thread.is_alive()):
                return
            self._closed = True
            # Control events are best effort at shutdown; lifecycle futures get a
            # clear failure instead of hanging a caller that is shutting down.
            remaining: deque[_Task] = deque()
            for task in self._tasks:
                if task.kind == "event":
                    self._event_count = max(0, self._event_count - 1)
                    continue
                if task.future is not None and not task.future.done():
                    task.future.set_exception(RuntimeError("plugin lane closed"))
                remaining.append(task)
            self._tasks = remaining
            self._cond.notify_all()
            thread = self._thread
        if thread is not None and thread is not threading.current_thread():
            thread.join(max(0.0, float(timeout)))

    # ── worker ───────────────────────────────────────────────────────────

    def _ensure_thread_locked(self) -> None:
        if self._thread is not None and self._thread.is_alive():
            return
        thread = threading.Thread(
            target=self._run,
            name=f"trellis-plugin-{self.plugin_id}",
            daemon=True,
        )
        self._thread = thread
        thread.start()

    def _oldest_event_locked(self) -> _Task | None:
        for task in self._tasks:
            if task.kind == "event":
                return task
        return None

    def _run(self) -> None:
        if self._set_current is not None:
            self._set_current(self.plugin_id)
        try:
            while True:
                with self._cond:
                    while not self._tasks and not self._closed:
                        self._cond.wait()
                    if not self._tasks and self._closed:
                        return
                    task = self._tasks.popleft()
                    if task.kind == "event":
                        self._event_count = max(0, self._event_count - 1)
                    self._running = True
                    self._current_operation = (
                        task.operation if task.kind == "lifecycle" else (task.event or "event")
                    )
                    self._current_started = _monotonic()
                try:
                    if task.kind == "event":
                        subscription = task.subscription
                        if subscription is None or subscription.is_active():
                            task.fn()
                        result: Any = None
                    else:
                        result = task.fn()
                except BaseException as exc:  # a plugin failure must not kill the lane
                    self._last_error = f"{type(exc).__name__}: {exc}"
                    if task.future is not None:
                        if not task.future.done():
                            task.future.set_exception(exc)
                    else:
                        logger.exception(
                            "plugin.lane event failed plugin=%s event=%s",
                            self.plugin_id,
                            task.event,
                        )
                else:
                    if task.future is not None and not task.future.done():
                        task.future.set_result(result)
                finally:
                    with self._cond:
                        self._running = False
                        self._current_operation = None
                        self._current_started = None
                        if task.kind == "lifecycle":
                            self._lifecycle_busy = False
                            self._lifecycle_operation = None
                            self._lifecycle_started_at = None
                        self._cond.notify_all()
        except BaseException:
            # Infrastructure code failed (not a plugin task).  Do not silently
            # replace the lane with a second thread: the plugin is quarantined.
            with self._cond:
                self._quarantined = True
                self._last_error = "lane worker crashed"
                self._cond.notify_all()
            logger.exception("plugin.lane crashed plugin=%s", self.plugin_id)


class LaneHub:
    """Registry of per-plugin lanes plus thread-local lane identity."""

    def __init__(self, *, event_limit: int = DEFAULT_EVENT_MAILBOX_SIZE) -> None:
        self._event_limit = event_limit
        self._lock = threading.Lock()
        self._lanes: dict[str, PluginLane] = {}
        self._local = threading.local()

    # ── identity ─────────────────────────────────────────────────────────

    def current_lane(self) -> str | None:
        value = getattr(self._local, "lane_id", None)
        return value if isinstance(value, str) else None

    def _set_current(self, plugin_id: str | None) -> None:
        self._local.lane_id = plugin_id

    def lane(self, plugin_id: str) -> PluginLane:
        with self._lock:
            lane = self._lanes.get(plugin_id)
            if lane is None:
                lane = PluginLane(
                    plugin_id,
                    event_limit=self._event_limit,
                    set_current=self._set_current,
                )
                self._lanes[plugin_id] = lane
            return lane

    # ── submission ───────────────────────────────────────────────────────

    def submit_lifecycle(
        self,
        plugin_id: str,
        fn: Callable[[], R],
        *,
        operation: str,
        timeout: float = DEFAULT_ADMISSION_TIMEOUT_S,
    ) -> R:
        if self.current_lane() == plugin_id:
            return fn()
        future = self.lane(plugin_id).enqueue_lifecycle(
            fn, operation=operation, timeout=timeout
        )
        return cast("R", future.result())

    def enqueue_event(
        self,
        owner: str,
        callback: Callable[[], Any],
        *,
        sequence: int,
        event: str,
        subscription: Any,
    ) -> list[tuple[int, str]]:
        return self.lane(owner).enqueue_event(
            callback, sequence=sequence, event=event, subscription=subscription
        )

    # ── barriers / shutdown ──────────────────────────────────────────────

    def wait_idle(self, plugin_id: str, timeout: float = 5.0) -> bool:
        lane = self._lanes.get(plugin_id) or self.lane(plugin_id)
        return lane.wait_idle(timeout)

    def wait_all(self, timeout: float = 5.0) -> bool:
        with self._lock:
            lanes = list(self._lanes.values())
        deadline = _monotonic() + max(0.0, float(timeout))
        for lane in lanes:
            remaining = max(0.0, deadline - _monotonic())
            if not lane.wait_idle(remaining):
                return False
        return True

    def close(self, *, timeout: float = 3.0) -> None:
        with self._lock:
            lanes = list(self._lanes.values())
        for lane in lanes:
            lane.close(timeout=timeout)

    def snapshots(self) -> list[dict[str, Any]]:
        with self._lock:
            lanes = list(self._lanes.values())
        return [lane.snapshot() for lane in lanes]


# ── helpers ──────────────────────────────────────────────────────────────────


def _monotonic() -> float:
    import time

    return time.monotonic()


def _threading_ident() -> int:
    return threading.get_ident()


def _iso_now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _busy(
    plugin_id: str,
    operation: str,
    timeout: float | None,
    *,
    holder: dict[str, Any] | None = None,
) -> PluginWriteBusyError:
    holder_operation = holder.get("operation") if holder is not None else None
    logger.warning(
        "plugins.write_busy id=%s operation=%s holder_operation=%s holder_started_at=%s "
        "timeout=%s",
        plugin_id,
        operation,
        holder_operation,
        holder.get("started_at") if holder is not None else None,
        timeout,
    )
    details: dict[str, Any] = {
        "plugin_id": plugin_id,
        "operation": operation,
        "timeout_seconds": timeout,
    }
    if holder is not None:
        details["holder"] = holder
    message = f"plugin {plugin_id!r} write is busy: another write operation is still running"
    if holder_operation:
        message = (
            f"plugin {plugin_id!r} write is busy: "
            f"{holder_operation!r} is still running"
        )
    return PluginWriteBusyError(message, details=details)
