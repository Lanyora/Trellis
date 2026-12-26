"""Immutable control-plane snapshots (T1b).

The kernel publishes exactly one :class:`Publication` at a time.  Readers take a
single reference and use that view for the whole API call; writers build a new
immutable value under the short ``ControlLock`` and swap the reference once.

T1b covers loader state and service elections.  Routes/assets/WebUI contribution
visibility remains separate from ``Publication``.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field
from types import MappingProxyType
from typing import Any

__all__ = [
    "PluginView",
    "ProviderView",
    "Publication",
    "ServiceView",
    "empty_publication",
]


@dataclass(frozen=True, slots=True)
class PluginView:
    """Public, immutable view of one plugin (no runtime/apply data)."""

    entry: Any
    meta: Any | None
    state: str
    error: Mapping[str, Any] | None
    load_order: int
    waiting_for: tuple[str, ...]
    generation: int
    enabled: bool
    required: bool


@dataclass(frozen=True, slots=True)
class ProviderView:
    """One registered provider captured for readers."""

    key: str
    plugin_id: str
    service: object
    priority: int
    load_order: int
    sequence: int
    generation: int | None = None


@dataclass(frozen=True, slots=True)
class ServiceView:
    """One key's providers plus its election result."""

    key: str
    record: Any
    providers: tuple[ProviderView, ...] = ()

    def winner(self) -> ProviderView | None:
        record = self.record
        winner = getattr(record, "winner", None)
        if winner is None:
            return None
        for provider in self.providers:
            if provider.plugin_id == winner:
                return provider
        return None


@dataclass(frozen=True, slots=True)
class Publication:
    """Immutable control-plane snapshot shared by loader and context readers."""

    plugins: Mapping[str, PluginView] = field(default_factory=dict)
    services: Mapping[str, ServiceView] = field(default_factory=dict)
    #: Plugins whose removal of a ``webui`` provider is in flight (T1b intent).
    ui_removals: frozenset[str] = frozenset()


def empty_publication() -> Publication:
    """A fresh empty publication (never share mutable mappings)."""
    return Publication(
        plugins=MappingProxyType({}),
        services=MappingProxyType({}),
        ui_removals=frozenset(),
    )
