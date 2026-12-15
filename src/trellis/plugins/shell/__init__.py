"""``shell`` — optional native window shell on top of the HTTP UI (``required=False``).

Contract: ``docs/architecture.md`` §2 (L5 optional desktop shell), §8 step 10,
§13 (``app/main_loop`` + ``app/stop/request``) and ``docs/plugin-api.md`` §4.

Behaviour:

* **disabled by default** (``enabled: false``): the launcher opens the browser tab,
  exactly as in M0. Enable it with ``--set plugins.shell.enabled=true``;
* when enabled *and* ``pywebview`` is importable, the plugin creates the window
  during ``apply`` (main thread) and claims the main thread with the documented
  ``app/main_loop`` bail so ``webview.start()`` can run its native run loop
  (WebView2 on Windows, WKWebView on macOS, GTK/Qt on Linux) — pywebview refuses
  to run anywhere else;
* closing the window hides it and keeps the process (and tray) alive; the tray
  emits ``app/show/request`` to show the hidden window again. Only an explicit
  app stop (tray Exit, ``SIGINT``/``SIGTERM``, or a macOS quit) destroys the
  window and lets the ordered shutdown run;
* every degradation is a diagnostic, never an exception: a missing dependency
  (``shell_unavailable``), a non-main thread (``shell_main_thread_required``) or a
  failed window (``shell_start_failed``) all leave the launcher running with the
  browser tab.
"""

from __future__ import annotations

import inspect
import logging
import sys
import threading
from typing import Any

from pydantic import BaseModel, ConfigDict, Field

from ...kernel.errors import PluginError
from ...kernel.plugin import PluginMeta

__all__ = ["PLUGIN", "Config", "apply"]

logger = logging.getLogger("trellis.plugins.shell")

#: How long ``close()`` waits for the watcher / window teardown.
SHUTDOWN_TIMEOUT_S = 2.0

#: Poll interval of the stop watcher (``architecture.md`` §11.6: joined on exit).
WATCH_INTERVAL_S = 0.2


class Config(BaseModel):
    """原生窗口选项（默认关闭：默认走浏览器标签）。

    pywebview can only create its window and own the main loop at launch, so
    every field is startup-only: saving a change returns ``restart_required``
    instead of hot-reloading the plugin (a reload would call ``create_window``
    from the plugin lane and could tear down the running main loop).
    """

    model_config = ConfigDict(extra="forbid", title="原生窗口壳")

    enabled: bool = Field(
        False,
        description="是否启用 pywebview 原生窗口；关闭时使用浏览器标签打开启动页。",
        json_schema_extra={"restart_required": True},
    )
    title: str = Field(
        "Trellis", description="窗口标题。", json_schema_extra={"restart_required": True}
    )
    width: int = Field(
        1180,
        ge=320,
        le=7680,
        description="窗口宽度（像素）。",
        json_schema_extra={"restart_required": True},
    )
    height: int = Field(
        760,
        ge=240,
        le=4320,
        description="窗口高度（像素）。",
        json_schema_extra={"restart_required": True},
    )
    resizable: bool = Field(
        True, description="是否允许调整窗口大小。", json_schema_extra={"restart_required": True}
    )
    frameless: bool = Field(
        False, description="无边框窗口（自绘标题栏）。", json_schema_extra={"restart_required": True}
    )


PLUGIN = PluginMeta(
    id="shell",
    name="原生窗口壳",
    version="0.1.0",
    description="可选 pywebview 独立窗口：连接本地 HTTP 启动页，关闭窗口隐藏到托盘，显式退出时才结束进程。",
    author="Lanyora",
    icon="window",
    requires_launcher=">=0.1.0",
    provides=(),
    inject=("http",),
    priority=0,
)


def _mac_app_is_quitting() -> bool:
    """True when pywebview's ``closing`` event is part of a macOS app quit.

    On macOS the red close button and Cmd+Q both arrive through pywebview's
    single ``closing`` event. ``applicationShouldTerminate_`` is only in the
    call stack for a real app quit (Cmd+Q / Dock Quit / logout), so let those
    through instead of hiding the window and cancelling the quit.
    """
    if sys.platform != "darwin":
        return False
    return any(frame.function == "applicationShouldTerminate_" for frame in inspect.stack()[:12])


def _diagnose(
    ctx: Any,
    code: str,
    message: str,
    *,
    level: str = "info",
    details: dict[str, Any] | None = None,
) -> None:
    add = getattr(ctx, "add_diagnostic", None)
    if not callable(add):
        return
    try:
        add(PLUGIN.id, code, message, level=level, details=details or {})
    except Exception:
        logger.debug("shell diagnostic failed code=%s", code, exc_info=True)


class _ShellWindow:
    """Owns the pywebview window, its main loop claim and the stop watcher."""

    def __init__(self, ctx: Any, config: Config, url: str, webview_module: Any) -> None:
        self._ctx = ctx
        self._config = config
        self._url = url
        self._webview = webview_module
        self._window: Any = None
        self._lock = threading.RLock()
        self._stop_watch = threading.Event()
        self._allow_close = threading.Event()
        self._watcher: threading.Thread | None = None
        self._started = False

    # ── creation (apply, main thread) ────────────────────────────────────
    def create(self) -> bool:
        try:
            self._window = self._webview.create_window(
                self._config.title,
                self._url,
                width=int(self._config.width),
                height=int(self._config.height),
                resizable=bool(self._config.resizable),
                frameless=bool(self._config.frameless),
            )
            self._window.events.closing += self._on_closing
            self._window.events.closed += self._on_window_closed
        except Exception:
            logger.exception("shell: creating the native window failed")
            self._window = None
            return False
        logger.info("shell.window.created url=%s", self._url)
        return True

    # ── main loop claim (app/main_loop bail) ─────────────────────────────
    def claim(self, launcher: Any = None) -> bool | None:
        """Run ``webview.start()`` on the main thread; ``None`` to decline."""
        if threading.current_thread() is not threading.main_thread():  # pragma: no cover
            _diagnose(
                self._ctx,
                "shell_main_thread_required",
                "pywebview must own the process main thread; the browser tab is used instead",
            )
            return None
        self._started = True
        self._spawn_watcher(launcher)
        try:
            self._webview.start()
        except Exception:
            logger.exception("shell: the webview main loop failed")
            _diagnose(
                self._ctx,
                "shell_loop_failed",
                "the native window loop could not run; the browser tab is used instead",
                level="warning",
            )
            return None
        finally:
            self._stop_watcher()
        logger.info("shell.window.loop_end")
        requested = getattr(launcher, "stop_requested", None)
        if callable(requested):
            requested = requested()
        if requested:
            return True
        with self._lock:
            window_still_exists = self._window is not None
        # A destroyed window means the shell was disabled/reloaded: return None
        # so the composite root falls back to the browser/tray instead of
        # treating it as a shutdown. A still-existing window means pywebview's
        # loop ended itself (e.g. macOS Cmd+Q calls NSApplication.stop_ without
        # firing closing), so this is a real app exit.
        return True if window_still_exists else None

    def _spawn_watcher(self, launcher: Any) -> None:
        if launcher is None:
            return
        self._stop_watch.clear()
        watcher = threading.Thread(
            target=self._watch_stop, args=(launcher,), name="trellis-shell-stop", daemon=True
        )
        self._watcher = watcher
        watcher.start()

    def _stop_watcher(self) -> None:
        self._stop_watch.set()
        watcher, self._watcher = self._watcher, None
        if watcher is not None and watcher.is_alive():
            watcher.join(SHUTDOWN_TIMEOUT_S)

    def _watch_stop(self, launcher: Any) -> None:
        """Destroy the window when a stop is requested elsewhere (tray/signal)."""
        while not self._stop_watch.wait(WATCH_INTERVAL_S):
            requested = getattr(launcher, "stop_requested", None)
            if callable(requested):
                requested = requested()
            if requested:
                logger.info("shell.window.destroy reason=stop_requested")
                self._destroy_window()
                return

    def _on_closing(self, *_args: Any) -> bool | None:
        """Hide on the close button; allow only explicit app termination."""
        if self._allow_close.is_set():
            return None
        if _mac_app_is_quitting():
            try:
                self._ctx.emit("app/stop/request", {"reason": "app_quit"})
            except Exception:
                logger.exception("shell: emitting the app quit request failed")
            return None
        with self._lock:
            window = self._window
        if window is not None:
            try:
                window.hide()
            except Exception:
                logger.exception("shell: hiding the window failed")
        logger.info("shell.window.hidden")
        return False

    def _on_window_closed(self, *_args: Any) -> None:
        logger.info("shell.window.closed")

    def show(self, *_args: Any) -> None:
        """Show the hidden native window again (tray "打开启动页")."""
        with self._lock:
            window = self._window
        if window is None:
            return
        try:
            window.show()
            logger.info("shell.window.shown")
        except Exception:
            logger.exception("shell: showing the window failed")

    def _destroy_window(self) -> None:
        self._allow_close.set()
        with self._lock:
            window, self._window = self._window, None
        if window is None:
            return
        try:
            window.destroy()
        except Exception:
            logger.debug("shell: window.destroy() failed", exc_info=True)

    def close(self) -> None:
        self._stop_watcher()
        self._destroy_window()
        logger.info("shell.stop")


def apply(ctx: Any, config: Config) -> None:
    """Create the native window when enabled; degrade with a diagnostic otherwise."""
    if not config.enabled:
        _diagnose(
            ctx,
            "shell_disabled",
            "the native window shell is disabled; the launcher opens a browser tab instead",
            details={"hint": "--set plugins.shell.enabled=true"},
        )
        return

    try:
        http = ctx.require("http")
    except Exception:
        _diagnose(ctx, "shell_unavailable", "ctx.http is not available; native window skipped")
        logger.exception("shell: ctx.http unavailable")
        return
    if getattr(http, "ready", False):
        # A running app has already offered app/main_loop; pywebview cannot
        # create its master window from the plugin lane after launch. Refuse
        # cleanly instead of raising inside pywebview's signal setup.
        raise PluginError(
            "the native window can only be started at launch; restart Trellis to apply the shell plugin",
            details={"plugin_id": PLUGIN.id, "restart_required": True},
        )

    try:
        import webview
    except Exception as exc:
        _diagnose(
            ctx,
            "shell_unavailable",
            f"pywebview is not usable ({type(exc).__name__}: {exc}); "
            "the launcher keeps opening the page in the default browser",
            details={"dependency": "pywebview", "install": "pip install trellis[desktop]"},
        )
        logger.info("shell.unavailable reason=%s", exc)
        return

    controller = _ShellWindow(ctx, config, f"{http.base_url}/", webview)
    if not controller.create():
        _diagnose(
            ctx,
            "shell_start_failed",
            "the native window could not be created; the browser tab is used instead",
            level="warning",
        )
        return
    # ``ctx.effect(setup)`` runs setup now and keeps what it *returns* as the
    # disposer, so the factory must return ``close`` rather than call it.
    ctx.effect(lambda: controller.close)
    ctx.on("app/main_loop", controller.claim)
    ctx.on("app/show/request", controller.show)
