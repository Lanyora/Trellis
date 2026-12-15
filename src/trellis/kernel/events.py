"""The five event dispatch modes (``docs/ctx-contracts.md`` §1.3).

| mode | waits | order | returns |
|---|---|---|---|
| ``emit`` | no | registration order | nothing |
| ``waterfall`` | no | registration order, receives ``next`` | value |
| ``serial`` | yes | registration order | value |
| ``bail`` | no | registration order, first non-``None`` wins | value |
| ``parallel`` | yes | concurrent | nothing |

Invariants:

* a raising listener **never** interrupts the other listeners: it is logged with
  ``logger.exception`` and skipped;
* inside a ``waterfall`` a raising listener passes the incoming value to the next
  listener unchanged;
* listeners registered (or removed) while a dispatch is in flight do not affect
  that dispatch — every dispatch works on a snapshot.
"""

from __future__ import annotations

import inspect
import logging
import queue
import threading
import time
from collections.abc import Callable, Iterable
from concurrent.futures import Future
from concurrent.futures import TimeoutError as FuturesTimeoutError
from typing import Any, TypeVar, cast

from .effect import Disposer

__all__ = [
    "EventRegistry",
    "Listener",
    "WaterfallListener",
]

logger = logging.getLogger("trellis.kernel.events")

T = TypeVar("T")

Listener = Callable[..., Any]
WaterfallListener = Callable[[T, Callable[[T], T]], T]

#: Upper bound for the ``parallel`` fan-out; keeps a misbehaving plugin from
#: spawning one OS thread per listener.
_PARALLEL_WORKERS = 8


def _invoke(listener: Listener, args: tuple[Any, ...]) -> Any:
    """Call ``listener`` with as many of ``args`` as its signature accepts.

    The events table mixes zero-argument listeners (``("app/ready")``) with
    payload listeners, so arity is adapted per listener instead of forcing every
    plugin author to accept a payload it does not care about.
    """
    if not args:
        return listener()
    try:
        signature = inspect.signature(listener)
    except (TypeError, ValueError):  # pragma: no cover - builtins / C callables
        return listener(*args)

    positional = 0
    variadic = False
    for parameter in signature.parameters.values():
        if parameter.kind in (
            inspect.Parameter.POSITIONAL_ONLY,
            inspect.Parameter.POSITIONAL_OR_KEYWORD,
        ):
            positional += 1
        elif parameter.kind is inspect.Parameter.VAR_POSITIONAL:
            variadic = True
    if variadic or positional >= len(args):
        return listener(*args)
    return listener(*args[:positional])


def _as_list(value: Iterable[Listener] | None) -> list[Listener]:
    return list(value or ())


class EventRegistry:
    """Thread-safe, error-isolating event bus."""

    __slots__ = ("_listeners", "_lock")

    def __init__(self) -> None:
        self._lock = threading.RLock()
        self._listeners: dict[str, list[Listener]] = {}

    # ── subscription ─────────────────────────────────────────────────────

    def on(self, event: str, listener: Listener, *, prepend: bool = False) -> Disposer:
        """Subscribe ``listener``; the returned disposer unsubscribes it."""
        if not event or not isinstance(event, str):
            raise ValueError("event name must be a non-empty string")
        if not callable(listener):
            raise TypeError("event listener must be callable")
        with self._lock:
            bucket = self._listeners.setdefault(event, [])
            if prepend:
                bucket.insert(0, listener)
            else:
                bucket.append(listener)

        def off() -> None:
            self.off(event, listener)

        return off

    def off(self, event: str, listener: Listener) -> None:
        """Remove every registration of ``listener`` for ``event``."""
        with self._lock:
            bucket = self._listeners.get(event)
            if not bucket:
                return
            remaining = [item for item in bucket if item is not listener]
            if remaining:
                self._listeners[event] = remaining
            else:
                self._listeners.pop(event, None)

    def has_listeners(self, event: str) -> bool:
        with self._lock:
            return bool(self._listeners.get(event))

    def listener_count(self, event: str) -> int:
        with self._lock:
            return len(self._listeners.get(event, ()))

    def events(self) -> list[str]:
        """Event names with at least one listener (sorted, for diagnostics)."""
        with self._lock:
            return sorted(name for name, bucket in self._listeners.items() if bucket)

    def clear(self) -> None:
        """Drop every listener (kernel shutdown / tests)."""
        with self._lock:
            self._listeners.clear()

    def _snapshot(self, event: str) -> list[Listener]:
        with self._lock:
            return list(self._listeners.get(event, ()))

    # ── dispatch ─────────────────────────────────────────────────────────

    def emit(self, event: str, payload: Any = None) -> None:
        """Notify every listener in registration order; return ``None``."""
        for listener in self._snapshot(event):
            try:
                _invoke(listener, (payload,))
            except BaseException:
                logger.exception("event.emit failed event=%s listener=%r", event, listener)

    def waterfall(self, event: str, value: T, *args: Any) -> T:
        """Chain listeners as ``listener(value, next)``.

        A listener that does not call ``next()`` short-circuits the chain: its
        own return value becomes the result (this is the runtime override
        point). Extra positional ``args`` are forwarded to listeners whose
        signature can accept them.
        """
        listeners = self._snapshot(event)

        def dispatch(index: int, current: T) -> T:
            if index >= len(listeners):
                return current
            listener = listeners[index]
            called = False
            held = current

            def nxt(new_value: T) -> T:
                nonlocal called, held
                if called:
                    return held
                called = True
                held = dispatch(index + 1, new_value)
                return held

            try:
                result = cast("T", _invoke(listener, (current, nxt, *args)))
            except BaseException:
                logger.exception("event.waterfall failed event=%s listener=%r", event, listener)
                if called:
                    return held
                return dispatch(index + 1, current)
            if called:
                return held
            return result

        return dispatch(0, value)

    def serial(self, event: str, value: T, *args: Any) -> T:
        """Run listeners one at a time; a non-``None`` return replaces the value."""
        current = value
        for listener in self._snapshot(event):
            try:
                result = _invoke(listener, (current, *args))
            except BaseException:
                logger.exception("event.serial failed event=%s listener=%r", event, listener)
                continue
            if result is not None:
                current = result
        return current

    def bail(self, event: str, *args: Any) -> Any | None:
        """Return the first non-``None`` result; ``None`` when nobody claims it."""
        for listener in self._snapshot(event):
            try:
                result = _invoke(listener, args)
            except BaseException:
                logger.exception("event.bail failed event=%s listener=%r", event, listener)
                continue
            if result is not None:
                return result
        return None

    def parallel(self, event: str, *args: Any, timeout: float | None = None) -> None:
        """Fan out concurrently and wait for every listener to settle.

        ``timeout`` bounds the whole fan-out (seconds). A listener that is still
        running when it expires is left behind and logged: Python cannot kill a
        thread, so the caller gets control back and the listener finishes (or
        hangs) on its own. The workers are daemon threads, so a hung listener can
        never keep the process from exiting either. ``None`` (the default) keeps
        the historical "wait for everyone" behaviour.
        """
        listeners = _as_list(self._snapshot(event))
        if not listeners:
            return
        futures: list[Future[Any]] = [Future() for _ in listeners]
        pending: queue.SimpleQueue[tuple[int, Listener]] = queue.SimpleQueue()
        for index, listener in enumerate(listeners):
            pending.put((index, listener))

        def worker() -> None:
            while True:
                try:
                    index, listener = pending.get_nowait()
                except queue.Empty:
                    return
                try:
                    result = _invoke(listener, args)
                except BaseException as exc:
                    # Log here rather than in the caller: if the fan-out times out
                    # the caller is gone, and a late failure must still be visible.
                    logger.exception("event.parallel failed event=%s", event)
                    futures[index].set_exception(exc)
                else:
                    futures[index].set_result(result)

        prefix = f"trellis-event-{event.replace('/', '-')}"
        for number in range(min(_PARALLEL_WORKERS, len(listeners))):
            threading.Thread(
                target=worker, name=f"{prefix}-{number}", daemon=True
            ).start()

        deadline = None if timeout is None else time.monotonic() + timeout
        for future in futures:
            remaining = None if deadline is None else max(0.0, deadline - time.monotonic())
            try:
                # The worker already logged any failure; exception() is only used
                # as a timeout-aware wait and its return value is irrelevant.
                future.exception(timeout=remaining)
            except FuturesTimeoutError:
                logger.warning(
                    "event.parallel timed out event=%s timeout=%s (listeners keep running)",
                    event,
                    timeout,
                )
                return
