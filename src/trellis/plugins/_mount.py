"""Private helper shared by the built-in service plugins (not a plugin itself).

Modules whose name starts with ``_`` are skipped by the loader's builtin
discovery, so this file never becomes a plugin entry.
"""

from __future__ import annotations

from collections.abc import Callable
from typing import Any


class CurrentService:
    """Forward every call to the key's current winner (fallback: our instance).

    HTTP routes outlive the election that created them: when a higher-priority
    plugin overrides the service, the ``/api/*`` surface mounted here must serve
    the new winner without re-mounting anything.
    """

    def __init__(self, ctx: Any, key: str, fallback: Any) -> None:
        self._ctx = ctx
        self._key = key
        self._fallback = fallback

    def __getattr__(self, name: str) -> Any:
        service = self._ctx.get(self._key)
        if service is None:
            service = self._fallback
        return getattr(service, name)


def mount_when_ready(ctx: Any, plugin_id: str, mount: Callable[[Any], Any]) -> bool:
    """Mount HTTP routes now when ``ctx.http`` exists, else when it appears.

    A plugin that serves routes does not have to declare ``http`` in ``inject``
    (the kernel owns that key), yet it must still get its routes mounted. The
    helper mounts eagerly and, if the transport host is assembled later, listens
    for the ``service/elect`` event once. Every disposer is adopted by the
    current plugin's effect stack, so unloading removes the routes.
    """
    state = {"mounted": False}

    def attempt(*_args: Any) -> None:
        if state["mounted"]:
            return
        host = ctx.get("http")
        if host is None:
            return
        mount(host.router_for(plugin_id))
        state["mounted"] = True

    attempt()
    if not state["mounted"]:
        ctx.on("service/elect", attempt)
    return state["mounted"]
