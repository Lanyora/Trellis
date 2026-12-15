"""Tray menu actions exposed by the built-in tray plugin."""

from __future__ import annotations

import types
from pathlib import Path
from typing import Any

import pytest


class _FakePaths:
    def __init__(self, calls: list[tuple[str, Any]]) -> None:
        self.calls = calls

    def resolve(self, key: str) -> Path:
        self.calls.append(("resolve", key))
        return Path("C:/trellis-data")

    def open_path(self, path: Path) -> None:
        self.calls.append(("open", path))


class _FakeCtx:
    def __init__(self, paths: _FakePaths) -> None:
        self._paths = paths

    def require(self, key: str) -> Any:
        if key != "paths":
            raise LookupError(key)
        return self._paths


def test_tray_menu_has_open_data_dir_and_action_opens_home(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from trellis.plugins import tray

    calls: list[tuple[str, Any]] = []
    fake_paths = _FakePaths(calls)
    ctx = _FakeCtx(fake_paths)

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
    config = tray.Config(enabled=True, tooltip="Trellis")
    controller = tray._TrayController(ctx, config, fake_pystray)

    assert controller.start() is True
    thread = controller._thread
    if thread is not None:
        thread.join(timeout=2)
    menu_items = [item for item in controller._icon.menu.items if isinstance(item, FakeMenuItem)]
    target = next(item for item in menu_items if item.text == "打开数据目录")
    target.action()
    assert calls == [("resolve", "home_dir"), ("open", Path("C:/trellis-data"))]
    controller.close()
