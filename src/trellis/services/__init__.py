"""Built-in core services (one module or package per ``ctx`` key owner).

Every entry below implements exactly one ``ctx`` key. ``http`` and ``webui``
carry several concerns each, so they are **packages**; their public surface is
still the single module-level name set (``from trellis.services.http import
json_response`` keeps working, the kernel's dynamic protocol lookup included).

Implementations, all specified in ``docs/ctx-contracts.md``:

* ``config``   — ``ctx.config``   : layered config, whole-replace patches, atomic persist.
* ``plugins``  — ``ctx.plugins``  : inventory, enable/disable, config write, override chain.
* ``themes``   — ``ctx.themes``   : theme registry and active theme.
* ``paths``    — ``ctx.paths``    : kernel-reserved keys + open/reveal actions.
* ``http``     — ``ctx.http``     : loopback transport host. Package: ``contract`` /
  ``responses`` / ``router`` / ``security`` / ``server`` / ``host``.
* ``webui``    — ``ctx.webui``    : UI host contract + built-in implementation.
  Package: ``contract`` / ``events`` / ``assets`` / ``validators`` / ``host``.

The base ships exactly these six keys: ``config`` / ``plugins`` / ``http`` / ``paths``
(kernel-reserved) and ``webui`` / ``themes`` (provided by the bundled ``baseui`` /
``core.themes`` plugins). ``items`` / ``scanner`` / ``icons`` / ``browsers`` /
``opener`` / ``tools.search`` are **not** part of it: they belong to the integration
package and are re-specified when that package is rebuilt.
"""
