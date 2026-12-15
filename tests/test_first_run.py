"""First-run data-directory prompt behaviour."""

from __future__ import annotations

import io
import sys
import types
from pathlib import Path
from typing import Any

import pytest

from trellis import first_run


class _Tty:
    def isatty(self) -> bool:
        return True


class _FakeRoot:
    def __init__(self) -> None:
        self.withdrawn = False
        self.destroyed = False

    def withdraw(self) -> None:
        self.withdrawn = True

    def destroy(self) -> None:
        self.destroyed = True


def _install_fake_tk(
    monkeypatch: Any, selections: list[str]
) -> dict[str, list[Any]]:
    """Install a fake Tkinter that answers folder dialogs from ``selections``."""
    state: dict[str, list[Any]] = {"roots": [], "dialogs": [], "errors": []}
    pending = list(selections)

    def askdirectory(**options: Any) -> str:
        state["dialogs"].append(options)
        return pending.pop(0) if pending else ""

    def showerror(title: str, message: str, **options: Any) -> None:
        state["errors"].append((title, message, options))

    class FakeTk(_FakeRoot):
        def __init__(self) -> None:
            super().__init__()
            state["roots"].append(self)

    tkinter = types.ModuleType("tkinter")
    tkinter.Tk = FakeTk  # type: ignore[attr-defined]
    filedialog = types.ModuleType("tkinter.filedialog")
    filedialog.askdirectory = askdirectory  # type: ignore[attr-defined]
    messagebox = types.ModuleType("tkinter.messagebox")
    messagebox.showerror = showerror  # type: ignore[attr-defined]
    tkinter.filedialog = filedialog  # type: ignore[attr-defined]
    tkinter.messagebox = messagebox  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "tkinter", tkinter)
    monkeypatch.setitem(sys.modules, "tkinter.filedialog", filedialog)
    monkeypatch.setitem(sys.modules, "tkinter.messagebox", messagebox)
    return state


def test_prompt_is_allowed_for_frozen_build_and_interactive_source(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv(first_run.NO_PROMPT_ENV, raising=False)
    monkeypatch.delattr(sys, "frozen", raising=False)
    monkeypatch.setattr(sys, "stdin", _Tty())
    monkeypatch.setattr(sys, "stdout", _Tty())
    assert first_run.prompt_is_allowed() is True

    monkeypatch.setattr(sys, "stdin", io.StringIO())
    monkeypatch.setattr(sys, "stdout", io.StringIO())
    assert first_run.prompt_is_allowed() is False

    monkeypatch.setattr(sys, "frozen", True, raising=False)
    assert first_run.prompt_is_allowed() is True

    monkeypatch.setenv(first_run.NO_PROMPT_ENV, "1")
    assert first_run.prompt_is_allowed() is False


def test_ask_home_directory_returns_the_selected_folder(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    default = tmp_path / "default-home"
    selected = tmp_path / "custom-home"
    state = _install_fake_tk(monkeypatch, [str(selected)])

    result = first_run.ask_home_directory(default)

    assert result == selected
    assert state["dialogs"][0]["initialdir"] == str(default)
    assert state["dialogs"][0]["title"] == "选择 Trellis 数据目录"
    assert default.is_dir(), "the default directory is offered as the initial folder"
    assert state["roots"][0].withdrawn is True
    assert state["roots"][0].destroyed is True
    assert state["errors"] == []


def test_ask_home_directory_cancel_uses_default(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    default = tmp_path / "default-home"
    state = _install_fake_tk(monkeypatch, [])

    assert first_run.ask_home_directory(default) == default
    assert default.is_dir()
    assert state["roots"][0].destroyed is True


def test_ask_home_directory_reprompts_for_unwritable_choice(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    default = tmp_path / "default-home"
    valid = tmp_path / "valid-home"
    not_a_directory = tmp_path / "not-a-directory"
    not_a_directory.write_text("not a folder", encoding="utf-8")
    state = _install_fake_tk(monkeypatch, [str(not_a_directory), str(valid)])

    result = first_run.ask_home_directory(default)

    assert result == valid
    assert len(state["errors"]) == 1
    assert "目录不可写" in state["errors"][0][1]
    assert len(state["dialogs"]) == 2


def test_ask_home_directory_without_tkinter_falls_back(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setitem(sys.modules, "tkinter", None)
    assert first_run.ask_home_directory(tmp_path / "default-home") is None
