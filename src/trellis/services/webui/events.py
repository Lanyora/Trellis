"""The SSE hub and its event model.

Part of the :mod:`trellis.services.webui` package; ``GET /api/events`` long-polls
this hub (``docs/http-api.md`` §9.2).
"""

from __future__ import annotations

import logging
import threading
import time
from collections import deque
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from typing import Any

from pydantic import BaseModel

from ...kernel.effect import Disposer

logger = logging.getLogger("trellis.services.webui")

#: SSE keep-alive cadence (``http-api.md`` §9.2: ``: ping`` every 15 s).
DEFAULT_PING_INTERVAL = 15.0
#: How long one ``GET /api/events`` request may wait for the first event.
DEFAULT_EVENT_WAIT = 5.0
#: Events forwarded to clients, verbatim from ``http-api.md`` §9.2.
SSE_EVENTS: tuple[str, ...] = (
    "items/changed",
    "scan/started",
    "scan/finished",
    "theme/changed",
    "plugin/state",
    "service/elect",
)


# ── SSE hub ──────────────────────────────────────────────────────────────────


@dataclass(frozen=True)
class StreamEvent:
    """One buffered SSE event."""

    id: int
    event: str
    data: dict[str, Any]


def _jsonable(value: Any) -> Any:
    """Project arbitrary event payloads onto JSON-safe structures."""
    if value is None or isinstance(value, (str, int, float, bool)):
        return value
    if isinstance(value, BaseModel):
        return value.model_dump(mode="json")
    if isinstance(value, Mapping):
        return {str(key): _jsonable(item) for key, item in value.items()}
    if isinstance(value, (list, tuple, set, frozenset)):
        return [_jsonable(item) for item in value]
    enum_value = getattr(value, "value", None)
    if isinstance(enum_value, (str, int, float, bool)):
        return enum_value
    return str(value)


class EventStream:
    """Buffered, whitelist-only fan-out for ``GET /api/events``.

    The kernel event bus is subscription based and synchronous; this hub keeps a
    bounded backlog so a reconnecting ``EventSource`` can catch up via
    ``Last-Event-ID`` without a session table.
    """

    def __init__(
        self,
        ctx: Any = None,
        *,
        events: Iterable[str] = SSE_EVENTS,
        capacity: int = 256,
        ping_interval: float = DEFAULT_PING_INTERVAL,
    ) -> None:
        self._ctx = ctx
        self._events = tuple(events)
        self._capacity = max(1, int(capacity))
        self._ping_interval = max(0.0, float(ping_interval))
        self._buffer: deque[StreamEvent] = deque(maxlen=self._capacity)
        self._lock = threading.RLock()
        self._condition = threading.Condition(self._lock)
        self._sequence = 0
        self._disposers: list[Disposer] = []
        self._closed = False

    # ── lifecycle ────────────────────────────────────────────────────────

    @property
    def ping_interval(self) -> float:
        return self._ping_interval

    @property
    def closed(self) -> bool:
        with self._lock:
            return self._closed

    def start(self) -> Disposer:
        """Subscribe to the whitelisted events; the disposer unsubscribes."""
        with self._lock:
            if self._closed:
                return _noop
            if self._disposers:
                return self._stop_all
            subscribe = getattr(self._ctx, "on", None)
            if not callable(subscribe):
                return _noop
            for name in self._events:
                try:
                    self._disposers.append(subscribe(name, self._make_listener(name)))
                except Exception:
                    logger.debug("event subscription failed event=%s", name, exc_info=True)
        return self._stop_all

    def _make_listener(self, name: str) -> Any:
        def listener(payload: Any = None) -> None:
            self.publish(name, payload)

        return listener

    def _stop_all(self) -> None:
        with self._lock:
            disposers, self._disposers = self._disposers, []
        for disposer in reversed(disposers):
            try:
                disposer()
            except Exception:
                logger.debug("event unsubscribe failed", exc_info=True)

    def close(self) -> None:
        self._stop_all()
        with self._condition:
            self._closed = True
            self._condition.notify_all()

    # ── publishing ───────────────────────────────────────────────────────

    def publish(self, event: str, payload: Any = None) -> None:
        """Append ``event`` to the backlog (whitelist enforced here too)."""
        if event not in self._events:
            return
        data = _jsonable(payload)
        if not isinstance(data, dict):
            data = {"value": data}
        with self._condition:
            if self._closed:
                return
            self._sequence += 1
            self._buffer.append(StreamEvent(id=self._sequence, event=event, data=data))
            self._condition.notify_all()

    # ── reading ──────────────────────────────────────────────────────────

    @property
    def latest_id(self) -> int:
        with self._lock:
            return self._sequence

    def snapshot(self) -> list[StreamEvent]:
        with self._lock:
            return list(self._buffer)

    def wait(self, after: int | None, timeout: float) -> list[StreamEvent]:
        """Block until an event newer than ``after`` exists, or ``timeout``.

        A client without ``Last-Event-ID`` starts at 0 and therefore receives the
        bounded backlog: replaying an idempotent event is cheaper than silently
        losing one that was published during a reconnect gap.
        """
        cursor = 0 if after is None else max(0, int(after))
        deadline = time.monotonic() + max(0.0, float(timeout))
        with self._condition:
            while True:
                pending = [event for event in self._buffer if event.id > cursor]
                if pending or self._closed:
                    return pending
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    return []
                self._condition.wait(min(remaining, 0.25))


def _noop() -> None:
    """A disposer that does nothing."""
