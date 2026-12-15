"""Built-in plugins shipped as submodules of ``trellis.plugins``.

The loader discovers built-ins by scanning this package; third-party distributions
use the ``trellis.plugins`` entry-point group instead.

Implemented set (see ``docs/architecture.md`` §5):

* ``baseui``     — provides ``ctx.webui`` at priority 0; assets in ``baseui/web``.
* ``core.themes``— provides ``ctx.themes``; palettes in ``palettes.py``.
* ``tray``       — optional tray/menubar host (degrades when pystray is missing).
* ``shell``      — optional native window (pywebview) claiming the app main loop.

``baseui`` and ``core.themes`` are ``required``; ``tray`` and ``shell`` are not.
Anything else (``items`` / ``scanner`` / ``icons`` / ``browsers`` / ``opener`` /
``tools.search`` and their providers) belongs to the integration package, not to
the base.
"""
