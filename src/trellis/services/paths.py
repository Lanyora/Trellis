"""``ctx.paths`` — opening and revealing files/directories in the desktop shell.

Contract: ``docs/ctx-contracts.md`` §13 and ``docs/http-api.md`` §9.3.

Design notes
------------

* **Kernel capability.** Opening a folder in Explorer (or Finder, or the Linux file
  manager) is a stable base-platform ability, not an integration feature: every
  plugin needs it and every UI exposes a button for it. That is why the key is
  reserved for the kernel (``RESERVED_SERVICE_KEYS``) and assembled by
  :mod:`trellis.app` right next to ``config`` / ``plugins`` / ``http``.
* **Python is unrestricted.** :meth:`DefaultPathsService.open_path` and
  :meth:`DefaultPathsService.reveal_path` accept *any* absolute path; a plugin that
  already knows a concrete target does not have to jump through an enum. The
  restriction to the documented :class:`PathKey` values exists only at the HTTP
  boundary (``POST /api/shell/open``), because that surface is reachable from a
  browser tab and must not become an "open arbitrary local file" gadget.
* **No shell.** Every launch goes through ``subprocess.Popen(argv, close_fds=True)``
  (or ``os.startfile`` on Windows) with stdout/stderr detached — never
  ``shell=True``, so user paths cannot inject commands.
* **Best effort.** A session without a desktop shell (headless CI, a Windows
  service, a Linux box without ``xdg-open``) gets a single
  :class:`CapabilityUnavailableError`; nothing raises ``OSError`` into the caller and
  the HTTP envelope stays a normal ``capability_unavailable`` error.
* **Thread safety: T.** Every method is stateless apart from the immutable path
  map, so the HTTP request threads may call it concurrently.
"""

from __future__ import annotations

import logging
import os
import subprocess
import sys
from collections.abc import Callable
from enum import Enum
from pathlib import Path
from typing import Protocol, runtime_checkable

from ..kernel.errors import (
    CapabilityUnavailableError,
    InvalidRequestError,
    OpenFailedError,
)

__all__ = [
    "PATH_KEYS",
    "DefaultPathsService",
    "OpenAction",
    "PathKey",
    "PathsService",
    "Spawn",
    "parse_open_action",
    "parse_path_key",
]

logger = logging.getLogger("trellis.services.paths")

#: Every key the HTTP surface accepts (and therefore every key a UI can send).
PATH_KEYS: tuple[str, ...] = (
    "home_dir",
    "data_dir",
    "plugins_dir",
    "plugin_data_dir",
    "config_file",
    "log_file",
)

#: ``Spawn(argv)`` — how a child process is started; injectable for tests.
Spawn = Callable[[list[str]], None]

_WINDOWS_PREFIXES = ("win",)


class PathKey(str, Enum):
    """The well-known locations a UI may ask the kernel to open."""

    HOME_DIR = "home_dir"
    DATA_DIR = "data_dir"
    PLUGINS_DIR = "plugins_dir"
    PLUGIN_DATA_DIR = "plugin_data_dir"
    CONFIG_FILE = "config_file"
    LOG_FILE = "log_file"


class OpenAction(str, Enum):
    """What to do with a path: open it, or reveal it in the containing folder."""

    OPEN = "open"
    REVEAL = "reveal"


def parse_path_key(value: object) -> PathKey:
    """Coerce a wire value to :class:`PathKey` or raise ``InvalidRequestError``."""
    try:
        return PathKey(value)
    except (TypeError, ValueError):
        raise InvalidRequestError(
            f"unknown path key: {value!r}",
            details={"field": "key", "allowed": list(PATH_KEYS)},
        ) from None


def parse_open_action(value: object = OpenAction.OPEN) -> OpenAction:
    """Coerce a wire value to :class:`OpenAction` or raise ``InvalidRequestError``."""
    candidate = value.value if isinstance(value, OpenAction) else value
    if isinstance(candidate, str):
        candidate = candidate.strip().lower()
    try:
        return OpenAction(candidate)
    except (TypeError, ValueError):
        raise InvalidRequestError(
            f"unknown open action: {value!r}",
            details={"field": "action", "allowed": [item.value for item in OpenAction]},
        ) from None


@runtime_checkable
class PathsService(Protocol):
    """Open / reveal entry point handed to plugins as ``ctx.require("paths")``."""

    def resolve(self, key: PathKey | str) -> Path:
        """Map a documented key to its absolute path (unknown key → 400 error). T"""

    def open_path(self, path: str | os.PathLike[str]) -> None:
        """Open ``path`` with the platform's default handler. T

        Works for directories *and* files; the target must exist
        (:class:`~trellis.kernel.errors.OpenFailedError`, 404 ``target_missing``).
        """

    def reveal_path(self, path: str | os.PathLike[str]) -> None:
        """Show ``path`` inside its containing folder. T

        Windows ``explorer /select,`` / macOS ``open -R``; on Linux, where no
        portable "select this item" primitive exists, the containing folder is
        opened instead.
        """


def _coerce_path(path: str | os.PathLike[str]) -> Path:
    """Normalise a caller supplied path; empty / wrong types are a 400."""
    if isinstance(path, Path):
        return path.expanduser()
    if isinstance(path, str) and path.strip():
        return Path(path).expanduser()
    raise InvalidRequestError(
        "path must be a non-empty string",
        details={"field": "path", "value": repr(path)},
    )


def _default_spawn(argv: list[str]) -> None:
    """Start a detached helper (Explorer / Finder / xdg-open)."""
    subprocess.Popen(
        argv,
        close_fds=True,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )


class DefaultPathsService:
    """The kernel ``ctx.paths`` implementation (``docs/ctx-contracts.md`` §13)."""

    def __init__(
        self,
        *,
        home_dir: str | os.PathLike[str],
        data_dir: str | os.PathLike[str] | None = None,
        plugins_dir: str | os.PathLike[str] | None = None,
        plugin_data_dir: str | os.PathLike[str] | None = None,
        config_file: str | os.PathLike[str] | None = None,
        log_file: str | os.PathLike[str] | None = None,
        platform_name: str | None = None,
        spawn: Spawn | None = None,
        startfile: Callable[[str], None] | None = None,
    ) -> None:
        home = Path(home_dir).expanduser()
        data = Path(data_dir).expanduser() if data_dir is not None else home
        self._paths: dict[PathKey, Path] = {
            PathKey.HOME_DIR: home,
            PathKey.DATA_DIR: data,
            PathKey.PLUGINS_DIR: (
                Path(plugins_dir).expanduser() if plugins_dir is not None else data / "plugins"
            ),
            PathKey.PLUGIN_DATA_DIR: (
                Path(plugin_data_dir).expanduser()
                if plugin_data_dir is not None
                else data / "plugin-data"
            ),
            PathKey.CONFIG_FILE: (
                Path(config_file).expanduser()
                if config_file is not None
                else data / "launcher.local.yml"
            ),
            PathKey.LOG_FILE: (
                Path(log_file).expanduser() if log_file is not None else data / "logs" / "launcher.log"
            ),
        }
        self._platform = (platform_name or sys.platform).lower()
        self._spawn: Spawn = spawn or _default_spawn
        self._startfile: Callable[[str], None] = startfile or _os_startfile

    # ── introspection ────────────────────────────────────────────────────

    @property
    def platform_name(self) -> str:
        """The platform string the service dispatches on (``win32`` / ``darwin`` / …)."""
        return self._platform

    @property
    def paths(self) -> dict[str, str]:
        """Snapshot ``{key: path}`` (diagnostics / tests). T"""
        return {key.value: str(value) for key, value in self._paths.items()}

    def resolve(self, key: PathKey | str) -> Path:
        normalized = parse_path_key(key)
        return self._paths[normalized]

    # ── actions ──────────────────────────────────────────────────────────

    def open_path(self, path: str | os.PathLike[str]) -> None:
        target = self._existing(path)
        if self._is_windows:
            try:
                self._startfile(str(target))
            except OSError as exc:
                raise self._unavailable("open", target, exc) from exc
            logger.debug("paths.open target=%s via=startfile", target)
            return
        opener = "open" if self._is_macos else "xdg-open"
        self._launch([opener, str(target)], action="open")
        logger.debug("paths.open target=%s via=%s", target, opener)

    def reveal_path(self, path: str | os.PathLike[str]) -> None:
        target = self._existing(path)
        if self._is_windows:
            # ``explorer /select, <path>`` — the comma/space form is the documented
            # one and is passed as two argv tokens so quoting stays intact.
            self._launch(["explorer.exe", "/select,", str(target)], action="reveal")
            logger.debug("paths.reveal target=%s via=explorer", target)
            return
        if self._is_macos:
            self._launch(["open", "-R", str(target)], action="reveal")
            logger.debug("paths.reveal target=%s via=open -R", target)
            return
        # Linux: no portable "select" verb; open the containing folder instead.
        container = target.parent
        self._launch(["xdg-open", str(container)], action="reveal")
        logger.debug("paths.reveal target=%s via=xdg-open container=%s", target, container)

    # ── internals ────────────────────────────────────────────────────────

    @property
    def _is_windows(self) -> bool:
        return self._platform.startswith(_WINDOWS_PREFIXES)

    @property
    def _is_macos(self) -> bool:
        return self._platform == "darwin"

    def _existing(self, path: str | os.PathLike[str]) -> Path:
        target = _coerce_path(path)
        try:
            exists = target.exists()
        except OSError:  # pragma: no cover - unreadable/odd path
            exists = False
        if not exists:
            raise OpenFailedError(
                f"target does not exist: {target}",
                details={"path": str(target), "code": "target_missing"},
            )
        return target

    def _launch(self, argv: list[str], *, action: str) -> None:
        try:
            self._spawn(argv)
        except OSError as exc:
            raise self._unavailable(action, Path(argv[-1]), exc, program=argv[0]) from exc

    def _unavailable(
        self,
        action: str,
        target: Path,
        exc: OSError,
        *,
        program: str | None = None,
    ) -> CapabilityUnavailableError:
        logger.warning(
            "paths.%s unavailable platform=%s target=%s error=%s",
            action,
            self._platform,
            target,
            exc,
        )
        details: dict[str, str] = {
            "action": action,
            "path": str(target),
            "platform": self._platform,
            "reason": type(exc).__name__,
        }
        if program:
            details["program"] = program
        return CapabilityUnavailableError(
            f"this session cannot {action} {target} ({self._platform}): {exc}",
            details=details,
        )


def _os_startfile(path: str) -> None:  # pragma: no cover - Windows only
    """``os.startfile`` behind a seam so tests never touch the desktop."""
    startfile = getattr(os, "startfile", None)
    if startfile is None:  # pragma: no cover - non-Windows interpreter
        raise OSError("os.startfile is only available on Windows")
    startfile(path)
