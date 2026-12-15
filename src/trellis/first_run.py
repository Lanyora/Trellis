"""First-run data-directory picker for the desktop launcher.

The dialog is intentionally launched from the CLI entry point only, after the
home resolution layers that do not depend on it (CLI flags, environment,
portable mode) have had their chance to win. Programmatic embeddings and tests
keep using the pure resolver in :mod:`trellis.runtime` directly.
"""

from __future__ import annotations

import logging
import os
import sys
from pathlib import Path

from .runtime import _probe_writable

logger = logging.getLogger("trellis.first_run")

#: Set to a non-empty value to suppress the first-run directory dialog
#: (unattended launches and tests).
NO_PROMPT_ENV = "TRELLIS_NO_HOME_PROMPT"

__all__ = ["NO_PROMPT_ENV", "ask_home_directory", "prompt_is_allowed"]


def prompt_is_allowed() -> bool:
    """Whether a first-run directory dialog may be shown.

    Frozen GUI builds always qualify; a source checkout qualifies only when both
    stdin and stdout are attached to an interactive terminal. Automation can
    force the issue either way with ``TRELLIS_NO_HOME_PROMPT=1`` or by passing
    ``--home`` / ``YORA_HOME``.
    """
    if os.environ.get(NO_PROMPT_ENV, "").strip():
        return False
    if getattr(sys, "frozen", False):
        return True
    stdin = getattr(sys, "stdin", None)
    stdout = getattr(sys, "stdout", None)
    return bool(
        stdin is not None
        and stdout is not None
        and callable(getattr(stdin, "isatty", None))
        and callable(getattr(stdout, "isatty", None))
        and stdin.isatty()
        and stdout.isatty()
    )


def ask_home_directory(default: Path) -> Path | None:
    """Show a folder picker and return a writable data directory.

    The dialog opens at ``default`` (creating it when possible). Cancelling uses
    that default. ``None`` is returned only when the GUI itself cannot start or
    the dialog raises; the caller then falls back to the default without
    recording a choice.
    """
    try:
        import tkinter as tk
        from tkinter import filedialog, messagebox
    except Exception:
        logger.warning("tkinter is unavailable; using the default home", exc_info=True)
        return None

    root = None
    try:
        root = tk.Tk()
        root.withdraw()
        default = default.expanduser()
        try:
            default.mkdir(parents=True, exist_ok=True)
            initial = default
        except OSError:
            initial = default.parent if default.parent.is_dir() else Path.home()
        while True:
            selected = filedialog.askdirectory(
                parent=root,
                title="选择 Trellis 数据目录",
                initialdir=str(initial),
                mustexist=False,
            )
            if not selected:
                logger.info("first_run.data_dir=%s (default, cancelled)", default)
                return default
            chosen = Path(selected).expanduser()
            if not chosen.is_absolute():
                chosen = (Path.cwd() / chosen).resolve()
            if _probe_writable(chosen):
                logger.info("first_run.data_dir=%s", chosen)
                return chosen
            messagebox.showerror(
                "Trellis",
                f"目录不可写：\n{chosen}\n\n请选择其他目录。",
                parent=root,
            )
    except Exception:
        logger.warning("first-run directory dialog failed; using the default home", exc_info=True)
        return None
    finally:
        if root is not None:
            try:
                root.destroy()
            except Exception:  # pragma: no cover - Tk teardown during shutdown
                pass
