"""Locate the default UI assets that ship inside the ``baseui`` plugin package."""

from __future__ import annotations

import logging
import sys
from importlib.resources import files as _resource_files
from pathlib import Path

logger = logging.getLogger("trellis.plugins.baseui")

__all__ = ["web_root"]


def web_root() -> Path:
    """Resolve the packaged ``web`` directory in source, wheel and frozen shapes."""
    meipass = getattr(sys, "_MEIPASS", None)
    if meipass:
        candidate = Path(str(meipass)) / "trellis" / "plugins" / "baseui" / "web"
        if candidate.is_dir():
            return candidate
    try:
        resource = _resource_files("trellis.plugins.baseui").joinpath("web")
        candidate = Path(str(resource))
        if candidate.is_dir():
            return candidate
    except Exception:
        logger.debug("importlib.resources lookup for baseui/web failed", exc_info=True)
    return Path(__file__).resolve().parent / "web"
