"""Tray menu: only “打开启动页” and “退出”.

“打开启动页” shows a hidden native window when the shell plugin is active;
without a native window it falls back to opening the browser.
"""

from __future__ import annotations

import types
import webbrowser
from typing import Any

import pytest


class _FakeCtx:
    def __init__(self, *, native: bool = False) -> None:
        self.native = native
        self.events: list[tuple[str, Any]] = []
        self.http = types.SimpleNamespace(base_url="http://127.0.0.1:47777")

    def has_listeners(self, event: str) -> bool:
        return self.native and event == "app/show/request"

    def emit(self, event: str, payload: Any = None) -> None:
        self.events.append((event, payload))

    def require(self, key: str) -> Any:
        if key == "http":
            return self.http
        raise LookupError(key)


def _controller(monkeypatch: pytest.MonkeyPatch, ctx: _FakeCtx) -> Any:
    from trellis.plugins import tray

    class FakeMenuItem:
        def __init__(self, text: str, action: Any, default: bool = False) -> None:
            self.text = text
            self.action = action
            self.default = default

    class FakeMenu:
        SEPARATOR = object()

        def __init__(self, *items: Any) -> None:
            self.items = items

    class FakeIcon:
        def __init__(self, name: str, image: Any, tooltip: str, menu: FakeMenu) -> None:
            self.name = name
            self.image = image
            self.tooltip = tooltip
            self.menu = menu
            self.stopped = False

        def run(self) -> None:
            return None

        def stop(self) -> None:
            self.stopped = True

    fake_pystray = types.SimpleNamespace(
        Menu=FakeMenu, MenuItem=FakeMenuItem, Icon=FakeIcon
    )
    monkeypatch.setattr(tray, "_build_image", lambda _title: object())
    controller = tray._TrayController(
        ctx, tray.Config(enabled=True, tooltip="Trellis"), fake_pystray
    )
    assert controller.start() is True
    thread = controller._thread
    if thread is not None:
        thread.join(timeout=2)
    return controller


def _menu_items(controller: Any) -> list[Any]:
    return [
        item
        for item in controller._icon.menu.items
        if hasattr(item, "text")
    ]


def test_tray_menu_has_only_open_and_quit(monkeypatch: pytest.MonkeyPatch) -> None:
    controller = _controller(monkeypatch, _FakeCtx())
    try:
        items = _menu_items(controller)
        assert [item.text for item in items] == ["打开启动页", "退出"]
        assert items[0].default is True
    finally:
        controller.close()


def test_open_shows_native_window_when_shell_is_available(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ctx = _FakeCtx(native=True)
    opened: list[str] = []
    monkeypatch.setattr(webbrowser, "open", lambda url: opened.append(url) or True)
    controller = _controller(monkeypatch, ctx)
    try:
        _menu_items(controller)[0].action()
        assert ctx.events == [("app/show/request", {})]
        assert opened == []
    finally:
        controller.close()


def test_open_falls_back_to_browser_without_native_window(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ctx = _FakeCtx(native=False)
    opened: list[str] = []
    monkeypatch.setattr(webbrowser, "open", lambda url: opened.append(url) or True)
    controller = _controller(monkeypatch, ctx)
    try:
        _menu_items(controller)[0].action()
        assert ctx.events == []
        assert opened == ["http://127.0.0.1:47777/"]
    finally:
        controller.close()


def test_quit_requests_app_stop(monkeypatch: pytest.MonkeyPatch) -> None:
    ctx = _FakeCtx()
    controller = _controller(monkeypatch, ctx)
    try:
        _menu_items(controller)[1].action()
        assert ctx.events == [("app/stop/request", {"reason": "tray"})]
    finally:
        controller.close()
