"""Close-to-tray and show-on-tray behavior of the optional shell plugin.

Uses fakes instead of a real pywebview window so it runs headless.
"""

from __future__ import annotations

import sys
import types
from types import SimpleNamespace
from typing import Any

import pytest


class _Event:
    def __init__(self) -> None:
        self.handlers: list[Any] = []

    def __iadd__(self, handler: Any) -> "_Event":
        self.handlers.append(handler)
        return self

    def __add__(self, handler: Any) -> "_Event":
        self.handlers.append(handler)
        return self


class _Window:
    def __init__(self) -> None:
        self.events = SimpleNamespace(closing=_Event(), closed=_Event())
        self.hidden = 0
        self.shown = 0
        self.destroyed = False

    def hide(self) -> None:
        self.hidden += 1

    def show(self) -> None:
        self.shown += 1

    def destroy(self) -> None:
        self.destroyed = True


class _Webview:
    def __init__(self) -> None:
        self.window = _Window()
        self.started = False

    def create_window(self, *_args: Any, **_kwargs: Any) -> _Window:
        return self.window

    def start(self) -> None:
        self.started = True


def _controller(ctx: Any = None) -> Any:
    from trellis.plugins import shell

    controller = shell._ShellWindow(
        ctx or SimpleNamespace(emit=lambda *_args: None),
        shell.Config(enabled=True),
        "http://127.0.0.1:47777/",
        _Webview(),
    )
    assert controller.create() is True
    return controller


def test_close_hides_the_window_instead_of_stopping() -> None:
    controller = _controller()
    window = controller._window

    assert window.events.closing.handlers[0]() is False
    assert window.hidden == 1
    assert window.destroyed is False

    controller.show()
    assert window.shown == 1


def test_explicit_exit_allows_the_window_to_close() -> None:
    controller = _controller()
    window = controller._window

    controller._destroy_window()
    assert window.destroyed is True
    assert window.events.closing.handlers[0]() is None


def test_macos_quit_path_is_not_swallowed(monkeypatch: pytest.MonkeyPatch) -> None:
    from trellis.plugins import shell

    events: list[tuple[str, Any]] = []
    ctx = SimpleNamespace(emit=lambda event, payload=None: events.append((event, payload)))
    controller = _controller(ctx)
    window = controller._window
    monkeypatch.setattr(shell, "_mac_app_is_quitting", lambda: True)

    assert window.events.closing.handlers[0]() is None
    assert window.hidden == 0
    assert events == [("app/stop/request", {"reason": "app_quit"})]


def test_claim_falls_back_when_window_was_destroyed_without_stop() -> None:
    from trellis.plugins import shell

    controller = _controller()
    controller._destroy_window()
    launcher = SimpleNamespace(stop_requested=lambda: False)

    assert controller.claim(launcher) is None


def test_claim_reports_app_exit_when_loop_ends_with_window_open() -> None:
    from trellis.plugins import shell

    controller = _controller()
    launcher = SimpleNamespace(stop_requested=lambda: False)

    # macOS Cmd+Q can stop the loop without going through closing/destroy.
    assert controller.claim(launcher) is True


def test_claim_reports_shutdown_when_stop_was_requested() -> None:
    from trellis.plugins import shell

    controller = _controller()
    launcher = SimpleNamespace(stop_requested=lambda: True)

    assert controller.claim(launcher) is True


def test_shell_config_changes_require_restart() -> None:
    from trellis.plugins import shell

    properties = shell.Config.model_json_schema()["properties"]
    assert properties
    assert all(field.get("restart_required") is True for field in properties.values())


def test_apply_refuses_to_start_a_window_after_launch() -> None:
    from trellis.plugins import shell
    from trellis.sdk import PluginError

    ctx = SimpleNamespace(
        require=lambda key: SimpleNamespace(base_url="http://127.0.0.1:47777", ready=True)
        if key == "http"
        else None,
        effect=lambda setup: (lambda: None),
        on=lambda event, callback: (lambda: None),
    )

    with pytest.raises(PluginError, match="restart Trellis"):
        shell.apply(ctx, shell.Config(enabled=True))


def test_apply_registers_show_listener(monkeypatch: pytest.MonkeyPatch) -> None:
    from trellis.plugins import shell

    webview = _Webview()
    fake_webview = types.ModuleType("webview")
    fake_webview.create_window = webview.create_window
    fake_webview.start = webview.start
    monkeypatch.setitem(sys.modules, "webview", fake_webview)
    listeners: dict[str, Any] = {}
    effects: list[Any] = []
    ctx = SimpleNamespace(
        require=lambda key: SimpleNamespace(base_url="http://127.0.0.1:47777")
        if key == "http"
        else None,
        effect=lambda setup: effects.append(setup()) or (lambda: None),
        on=lambda event, callback: listeners.__setitem__(event, callback) or (lambda: None),
    )

    shell.apply(ctx, shell.Config(enabled=True))
    assert set(listeners) == {"app/main_loop", "app/show/request"}
    listeners["app/show/request"]()
    assert webview.window.shown == 1
    assert effects  # the controller owns its own close disposer
