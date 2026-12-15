"""Microkernel — no privileged application logic lives here.

Modules (see ``docs/architecture.md`` § "微内核" and ``docs/plugin-api.md``):

* ``context``  — ``Context``: service registry, ``get``/``require``, scoped effects.
* ``effect``   — ``Disposer``, ``EffectStack`` (LIFO, idempotent, error-isolating).
* ``events``   — ``emit`` / ``waterfall`` / ``serial`` / ``bail`` / ``parallel``.
* ``jobs``     — per-plugin managed background jobs, cooperative cancel/timeout (T2).
* ``plugin``   — ``PluginMeta``, ``Plugin`` protocol, validation rules.
* ``loader``   — plugin discovery, dependency (``inject``) resolution, lifecycle.
* ``errors``   — exception taxonomy shared by kernel, services and HTTP layer.
"""
