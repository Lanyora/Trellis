"""``tray`` — optional system tray / menu bar host (``required=False``).

Contract: ``docs/architecture.md`` §2 (L4 host), §11.5 ("a missing tray is *not* a
startup failure") and ``docs/plugin-api.md`` §4 (no unmanaged threads).

Behaviour:

* ``pystray`` + ``Pillow`` available **and** a desktop session present → the tray
  icon runs on its own daemon thread with the three documented actions
  (打开启动页 / 重新扫描 / 退出);
* dependency missing or no graphical session → degrade gracefully: one ``info``
  diagnostic (``tray_unavailable``) and no thread. Startup is **never** blocked
  or failed by the tray.
"""

from __future__ import annotations

import logging
import os
import sys
import threading
from typing import Any

from pydantic import BaseModel, ConfigDict, Field

from ...kernel.plugin import PluginMeta

__all__ = ["PLUGIN", "Config", "apply"]

logger = logging.getLogger("trellis.plugins.tray")

#: Icon size drawn for the tray (square, RGBA).
ICON_SIZE = 64

#: How long ``close()`` waits for the tray thread (``architecture.md`` §11.6).
SHUTDOWN_TIMEOUT_S = 2.0


class Config(BaseModel):
    """托盘显示选项（全部可选；缺依赖时自动降级）。"""

    model_config = ConfigDict(extra="forbid", title="系统托盘")

    enabled: bool = Field(
        True,
        description="是否尝试启动系统托盘；关闭后完全不创建托盘线程。",
    )
    tooltip: str = Field(
        "Trellis",
        description="鼠标悬停时显示的提示文本。",
    )
    open_on_click: bool = Field(
        True,
        description="左键单击图标时打开启动页。",
    )


PLUGIN = PluginMeta(
    id="tray",
    name="系统托盘",
    version="0.1.0",
    description="可选托盘/菜单栏图标：打开启动页、重新扫描、退出。缺少 pystray 时静默降级。",
    author="Lanyora",
    icon="tray",
    requires_launcher=">=0.1.0",
    provides=(),
    inject=(),
    priority=0,
)


def has_desktop_session(platform_name: str | None = None) -> bool:
    """``True`` when a graphical session could host a tray icon."""
    name = (platform_name or sys.platform).lower()
    if name.startswith("win") or name == "darwin":
        return True
    return bool(os.environ.get("DISPLAY") or os.environ.get("WAYLAND_DISPLAY"))


def _diagnose(ctx: Any, code: str, message: str, *, details: dict[str, Any] | None = None) -> None:
    add = getattr(ctx, "add_diagnostic", None)
    if not callable(add):
        return
    try:
        add(PLUGIN.id, code, message, level="info", details=details or {})
    except Exception:
        logger.debug("tray diagnostic failed code=%s", code, exc_info=True)


def _build_image(title: str) -> Any:
    """Draw a small warm-paper icon with the launcher initial (no font dependency)."""
    from PIL import Image, ImageDraw

    image = Image.new("RGBA", (ICON_SIZE, ICON_SIZE), (0, 0, 0, 0))
    draw = ImageDraw.Draw(image)
    draw.rounded_rectangle(
        (2, 2, ICON_SIZE - 3, ICON_SIZE - 3), radius=14, fill=(245, 239, 227, 255)
    )
    draw.rectangle((2, 2, ICON_SIZE - 3, 18), fill=(176, 80, 28, 255))
    initial = (title.strip()[:1] or "L").upper()
    draw.text((ICON_SIZE / 2 - 4, ICON_SIZE / 2 - 8), initial, fill=(34, 26, 18, 255))
    return image


class _TrayController:
    """Owns the pystray icon thread and every menu action."""

    def __init__(self, ctx: Any, config: Config, pystray_module: Any) -> None:
        self._ctx = ctx
        self._config = config
        self._pystray = pystray_module
        self._icon: Any = None
        self._thread: threading.Thread | None = None
        self._lock = threading.RLock()
        self._closed = False

    # ── lifecycle ────────────────────────────────────────────────────────
    def start(self) -> bool:
        pystray = self._pystray
        try:
            image = _build_image(self._config.tooltip or PLUGIN.name)
            menu = pystray.Menu(
                pystray.MenuItem(
                    "打开启动页", self._open_launcher, default=bool(self._config.open_on_click)
                ),
                pystray.MenuItem("打开数据目录", self._open_data_dir),
                pystray.MenuItem("重新扫描", self._rescan),
                pystray.Menu.SEPARATOR,
                pystray.MenuItem("退出", self._quit),
            )
            self._icon = pystray.Icon(
                "trellis", image, self._config.tooltip or PLUGIN.name, menu
            )
        except Exception:
            logger.exception("tray: building the icon failed")
            return False
        thread = threading.Thread(target=self._run, name="trellis-tray", daemon=True)
        self._thread = thread
        thread.start()
        logger.info("tray.start tooltip=%s", self._config.tooltip)
        return True

    def _run(self) -> None:
        try:
            self._icon.run()
        except Exception:
            logger.exception("tray: icon loop failed")
        finally:
            self._closed = True
            logger.debug("tray.stopped")

    def close(self) -> None:
        with self._lock:
            if self._closed:
                return
        icon, self._icon = self._icon, None
        if icon is not None:
            try:
                icon.stop()
            except Exception:
                logger.debug("tray: icon.stop() failed", exc_info=True)
        thread = self._thread
        if thread is not None and thread.is_alive():
            thread.join(SHUTDOWN_TIMEOUT_S)
            if thread.is_alive():  # pragma: no cover - pystray blocking on the platform
                logger.warning("tray: icon thread did not stop within %.1fs", SHUTDOWN_TIMEOUT_S)
        self._closed = True
        logger.info("tray.stop")

    # ── menu actions ─────────────────────────────────────────────────────
    def _open_launcher(self, *_args: Any) -> None:
        try:
            url = self._ctx.require("http").base_url
        except Exception:
            logger.debug("tray: http host unavailable", exc_info=True)
            return
        try:
            import webbrowser

            webbrowser.open(f"{url}/")
        except Exception:
            logger.exception("tray: opening the launcher URL failed")

    def _open_data_dir(self, *_args: Any) -> None:
        try:
            paths = self._ctx.require("paths")
            paths.open_path(paths.resolve("home_dir"))
        except Exception:
            logger.exception("tray: opening the data directory failed")

    def _rescan(self, *_args: Any) -> None:
        scanner = self._ctx.get("scanner")
        if scanner is None:
            _diagnose(self._ctx, "tray_scan_unavailable", "no scanner service is mounted")
            return
        try:
            self._ctx.reload_queue.submit(
                lambda: scanner.scan(reason="tray"), name="tray-scan"
            )
        except RuntimeError:  # pragma: no cover - shutdown race
            logger.debug("tray: reload queue already closed")
        except Exception:
            logger.exception("tray: rescan request failed")

    def _quit(self, *_args: Any) -> None:
        logger.info("tray.quit requested")
        try:
            self._ctx.emit("app/stop/request", {"reason": "tray"})
        except Exception:
            logger.exception("tray: emitting the shutdown request failed")


def apply(ctx: Any, config: Config) -> None:
    """Start the tray when possible; degrade with a diagnostic otherwise."""
    if not config.enabled:
        _diagnose(ctx, "tray_disabled", "tray is disabled by configuration")
        logger.info("tray.disabled")
        return

    try:
        import pystray
    except Exception as exc:
        _diagnose(
            ctx,
            "tray_unavailable",
            f"pystray is not usable ({type(exc).__name__}: {exc}); "
            "the launcher keeps running without a tray icon",
            details={"dependency": "pystray", "requires": ["pystray", "Pillow"]},
        )
        logger.info("tray.unavailable reason=%s", exc)
        return

    if not has_desktop_session():
        _diagnose(
            ctx,
            "tray_unavailable",
            "no graphical session detected; the tray icon is skipped",
            details={"display": os.environ.get("DISPLAY"), "dependency": "pystray"},
        )
        logger.info("tray.unavailable reason=headless")
        return

    controller = _TrayController(ctx, config, pystray)
    if not controller.start():
        _diagnose(
            ctx,
            "tray_start_failed",
            "the tray icon could not be created; the launcher keeps running without it",
        )
        return
    # ``ctx.effect(setup)`` runs setup now and keeps what it *returns* as the
    # disposer, so the factory must return ``close`` rather than call it.
    ctx.effect(lambda: controller.close)
