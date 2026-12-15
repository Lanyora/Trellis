"""Reversible registrations: ``Disposer`` + ``EffectStack``.

Contract: ``docs/ctx-contracts.md`` §1.2 and ``docs/architecture.md`` §3.2.

Guarantees, in order of importance:

1. **LIFO** — disposers run in reverse registration order.
2. **Idempotent** — a second ``dispose()`` (or a second call of a single
   disposer handle) never runs anything twice.
3. **Error isolating** — one failing disposer never stops the rollback; every
   failure is captured in a :class:`DisposeReport` and logged.
4. **Closed stack rejects work** — ``add()`` after ``dispose()`` raises
   :class:`~trellis.kernel.errors.EffectClosedError`, so a plugin that
   is being torn down can never leak a registration into the next one.
"""

from __future__ import annotations

import contextlib
import logging
import threading
import traceback
from collections.abc import Callable, Iterable
from typing import Any

from pydantic import BaseModel, Field

from .errors import EffectClosedError

__all__ = [
    "DisposeError",
    "DisposeReport",
    "Disposer",
    "EffectStack",
]

logger = logging.getLogger("trellis.kernel.effect")

#: A function that undoes one registration. Must tolerate being called once.
Disposer = Callable[[], None]


class DisposeError(BaseModel):
    """One failure captured while rolling a stack back."""

    owner: str = "anonymous"
    message: str
    traceback: str | None = None


class DisposeReport(BaseModel):
    """Aggregated outcome of :meth:`EffectStack.dispose`."""

    errors: list[DisposeError] = Field(default_factory=list)

    @property
    def ok(self) -> bool:
        """``True`` when every disposer succeeded."""
        return not self.errors

    @property
    def count(self) -> int:
        return len(self.errors)


class _Entry:
    __slots__ = ("called", "disposer", "owner")

    def __init__(self, disposer: Disposer, owner: str) -> None:
        self.disposer = disposer
        self.called = False
        self.owner = owner


class EffectStack:
    """An ordered bag of disposers belonging to one plugin (or the kernel).

    ``owner`` is the plugin id; it is only used for logging and for the
    ``DisposeError.owner`` field.
    """

    __slots__ = ("_disposed", "_entries", "_lock", "_owner")

    def __init__(self, owner: str = "anonymous") -> None:
        self._owner = owner
        self._entries: list[_Entry] = []
        self._lock = threading.RLock()
        self._disposed = False

    # ── introspection ────────────────────────────────────────────────────

    @property
    def owner(self) -> str:
        return self._owner

    @property
    def disposed(self) -> bool:
        with self._lock:
            return self._disposed

    @property
    def size(self) -> int:
        with self._lock:
            return len(self._entries)

    def __len__(self) -> int:
        return self.size

    def __repr__(self) -> str:  # pragma: no cover - debugging aid
        return f"EffectStack(owner={self._owner!r}, size={self.size}, disposed={self.disposed})"

    # ── registration ─────────────────────────────────────────────────────

    def add(self, disposer: Disposer) -> Disposer:
        """Register ``disposer`` and return a one-shot handle that runs it.

        Raises :class:`EffectClosedError` when the stack was already disposed.
        """
        if not callable(disposer):
            raise TypeError("EffectStack.add() expects a callable disposer")
        entry = _Entry(disposer, self._owner)
        with self._lock:
            if self._disposed:
                raise EffectClosedError(
                    f"effect stack {self._owner!r} is already disposed; "
                    "cannot register new effects",
                    details={"owner": self._owner},
                )
            self._entries.append(entry)

        def once() -> None:
            with self._lock:
                if entry.called:
                    return
                entry.called = True
                with contextlib.suppress(ValueError):  # pragma: no cover - already rolled back
                    self._entries.remove(entry)
            entry.disposer()

        return once

    def extend(self, disposers: Iterable[Disposer]) -> None:
        """Register many disposers in iteration order."""
        for disposer in disposers:
            self.add(disposer)

    # ── teardown ─────────────────────────────────────────────────────────

    def dispose(self) -> DisposeReport:
        """Roll the stack back LIFO. Idempotent; never raises."""
        with self._lock:
            if self._disposed:
                return DisposeReport()
            self._disposed = True
            entries = self._entries
            self._entries = []

        errors: list[DisposeError] = []
        for entry in reversed(entries):
            if entry.called:
                continue
            entry.called = True
            try:
                entry.disposer()
            except BaseException as exc:
                if isinstance(exc, (KeyboardInterrupt, SystemExit)):
                    errors.append(
                        DisposeError(
                            owner=entry.owner,
                            message=f"{type(exc).__name__}: interrupted",
                            traceback=traceback.format_exc(),
                        )
                    )
                    logger.error(
                        "effect.dispose interrupted owner=%s exc=%s",
                        entry.owner,
                        type(exc).__name__,
                    )
                    continue
                errors.append(
                    DisposeError(
                        owner=entry.owner,
                        message=f"{type(exc).__name__}: {exc}",
                        traceback=traceback.format_exc(),
                    )
                )
                logger.exception("effect.dispose failed owner=%s", entry.owner)

        if errors:
            logger.warning(
                "effect.dispose owner=%s failed=%d total=%d",
                self._owner,
                len(errors),
                len(entries),
            )
        return DisposeReport(errors=errors)

    def __enter__(self) -> EffectStack:
        return self

    def __exit__(self, *exc_info: Any) -> None:
        self.dispose()
