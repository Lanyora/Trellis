"""Process-level runtime plumbing: home dirs, single instance, state files, logs.

Contract: ``docs/architecture.md`` §8 (startup sequence), §9 (shutdown sequence),
§11.1 (home directory & portable mode), §11.3 (single-instance lock),
§11.4 (port strategy) and §12 (logging & observability).

Everything in here is *process*, not *kernel*: the kernel (:mod:`trellis.kernel`)
never imports this module, and this module never mounts plugins. The composite root
(:mod:`trellis.app`) is the only caller.

Design notes
------------
* Everything lives in **one self-contained home** (``~/.yora/trellis`` by default):
  ``launcher.yml``, ``launcher.local.yml``, ``plugins/``, ``plugin-data/``, ``cache/``,
  ``runtime/`` and ``logs/``. The legacy ``%APPDATA%`` / ``~/Library`` paths are only
  kept in :func:`platform_dirs` for migration tooling.
* Precedence: explicit home (CLI ``--home`` / ``--data-dir`` / ``data.home``) →
  ``YORA_HOME`` (fallback ``TRELLIS_HOME``) → portable mode → saved first-run
  choice (``~/.yora/trellis-location.txt``) → default home.
* Portable mode is **best effort**: when ``<app_home>/data`` cannot be created or
  written, the launcher falls back to the default home and records the
  ``portable_dir_unwritable`` warning (surfaced through ``/api/health.warnings``)
  instead of failing silently or dying.
* The single-instance lock is a *process* lock: Windows uses the named mutex
  ``Global\\Trellis-<hash8>`` (``ERROR_ALREADY_EXISTS`` == 183), POSIX uses
  ``fcntl.flock`` on ``runtime/instance.lock``. Both keep the handle/file open for
  the whole process lifetime; releasing is idempotent. Different homes hash to
  different names, so ``--home ~/.yora-work`` and ``--home ~/.yora-game`` can run
  side by side.
"""

from __future__ import annotations

import contextlib
import hashlib
import json
import logging
import logging.handlers
import os
import sys
import tempfile
import threading
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Literal

from .kernel.errors import TrellisError

__all__ = [
    "CACHE_DIR_NAME",
    "DATA_DIR_NAME",
    "DEFAULT_HOME_DIR_NAME",
    "DEFAULT_LOG_BACKUP_COUNT",
    "DEFAULT_LOG_MAX_BYTES",
    "ERROR_ALREADY_EXISTS",
    "HOME_CHOICE_DIR_NAME",
    "HOME_CHOICE_FILENAME",
    "HOME_ENV_VARS",
    "HOME_SOURCES",
    "INSTANCE_LOCK_FILENAME",
    "INSTANCE_STATE_FILENAME",
    "LOG_FILENAME",
    "LOG_NAMESPACE",
    "PLUGIN_DATA_DIR_NAME",
    "PORTABLE_FLAG_FILENAME",
    "PORTABLE_UNWRITABLE_WARNING",
    "PORT_FILENAME",
    "DataDirectoryError",
    "InstanceState",
    "RuntimePaths",
    "SingleInstanceLock",
    "clear_instance_state",
    "configure_logging",
    "configure_stdio",
    "default_home",
    "home_choice_file",
    "home_from_env",
    "instance_key",
    "launcher_home",
    "mutex_name",
    "platform_dirs",
    "read_instance_state",
    "read_port_file",
    "release_logging",
    "resolve_paths",
    "save_home_choice",
    "saved_home",
    "wait_for_instance",
    "write_runtime_state",
]

logger = logging.getLogger("trellis.runtime")

#: Default self-contained home directory (``~/.yora/trellis``).
DEFAULT_HOME_DIR_NAME = ".yora/trellis"

#: Vendor-level folder for the saved first-run choice. It is deliberately the
#: parent of the default home so the choice survives even when the user picks a
#: custom location.
HOME_CHOICE_DIR_NAME = ".yora"
HOME_CHOICE_FILENAME = "trellis-location.txt"

#: Environment variables that may point at the home directory (first non-empty wins).
HOME_ENV_VARS: tuple[str, ...] = ("YORA_HOME", "TRELLIS_HOME")

#: Where a resolved home came from (``RuntimePaths.home_source``).
HOME_SOURCES: tuple[str, ...] = (
    "cli",
    "env",
    "config",
    "portable",
    "saved",
    "default_home",
)

#: Per-plugin private data directory below the home (``ctx.plugin_data_dir()``).
PLUGIN_DATA_DIR_NAME = "plugin-data"

#: Legacy OS-specific directory names (kept for ``platform_dirs`` / migration tools).
VENDOR_DIR = "Trellis"
DATA_DIR_NAME = "Launcher"
CACHE_DIR_NAME = "cache"

PORTABLE_FLAG_FILENAME = "portable.flag"

PORT_FILENAME = "port.txt"
INSTANCE_STATE_FILENAME = "instance.json"
INSTANCE_LOCK_FILENAME = "instance.lock"

LOG_NAMESPACE = "trellis"
LOG_FILENAME = "launcher.log"
DEFAULT_LOG_MAX_BYTES = 2 * 1024 * 1024
DEFAULT_LOG_BACKUP_COUNT = 3

#: Exposed through ``/api/health.warnings`` (``architecture.md`` §11.1).
PORTABLE_UNWRITABLE_WARNING = "portable_dir_unwritable"
DATA_DIR_UNAVAILABLE_WARNING = "data_dir_unavailable"

#: Win32 ``CreateMutexW`` "the object already existed" (``GetLastError``).
ERROR_ALREADY_EXISTS = 183

_WINDOWS_PREFIXES = ("win",)


# ── errors ──────────────────────────────────────────────────────────────────


class DataDirectoryError(TrellisError):
    """The data directory could not be created or written (exit code 5)."""

    code = "data_dir_unavailable"


# ── data / cache directories ────────────────────────────────────────────────


@dataclass(frozen=True, slots=True)
class RuntimePaths:
    """Every filesystem location the launcher process needs, resolved once.

    ``data_dir`` and :attr:`home_dir` are **the same directory**: the self-contained
    home (``~/.yora/trellis`` by default) that holds config, plugins, plugin data, cache,
    runtime state and logs (``architecture.md`` §11.1).
    """

    data_dir: Path
    cache_dir: Path
    portable: bool
    app_dir: Path
    host_platform: str
    warnings: tuple[str, ...] = ()
    portable_candidate: Path | None = None
    details: Mapping[str, Any] = field(default_factory=dict)

    # ── well-known children (``architecture.md`` §11.1) ──────────────────
    @property
    def home_dir(self) -> Path:
        """The instance root (``~/.yora/trellis``); a 1:1 alias of :attr:`data_dir`."""
        return self.data_dir

    @property
    def home_source(self) -> str:
        """Where the home came from: ``cli`` / ``env`` / ``config`` / ``portable`` / ``default_home``."""
        return str(self.details.get("home_source") or self.details.get("source") or "default_home")

    @property
    def plugin_data_dir(self) -> Path:
        """``<home>/plugin-data``: the parent of every ``<plugin_id>/`` private dir."""
        return self.data_dir / PLUGIN_DATA_DIR_NAME

    @property
    def runtime_dir(self) -> Path:
        return self.data_dir / "runtime"

    @property
    def plugins_dir(self) -> Path:
        return self.data_dir / "plugins"

    @property
    def icons_dir(self) -> Path:
        return self.cache_dir / "icons"

    @property
    def logs_dir(self) -> Path:
        return self.data_dir / "logs"

    @property
    def profile_file(self) -> Path:
        return self.data_dir / "launcher.yml"

    @property
    def user_file(self) -> Path:
        return self.data_dir / "launcher.local.yml"

    @property
    def port_file(self) -> Path:
        return self.runtime_dir / PORT_FILENAME

    @property
    def instance_file(self) -> Path:
        return self.runtime_dir / INSTANCE_STATE_FILENAME

    @property
    def lock_file(self) -> Path:
        return self.runtime_dir / INSTANCE_LOCK_FILENAME

    @property
    def log_file(self) -> Path:
        return self.logs_dir / LOG_FILENAME

    def has_warning(self, code: str) -> bool:
        return code in self.warnings

    def ensure_layout(self) -> tuple[Path, ...]:
        """Create the documented home layout (``architecture.md`` §11.1).

        Best effort: a directory that cannot be created is logged and skipped —
        the plugin that needs it reports the failure against itself.
        """
        created: list[Path] = []
        for directory in (
            self.data_dir,
            self.runtime_dir,
            self.logs_dir,
            self.plugins_dir,
            self.plugin_data_dir,
            self.icons_dir,
        ):
            try:
                directory.mkdir(parents=True, exist_ok=True)
            except OSError:
                logger.warning("runtime directory could not be created: %s", directory, exc_info=True)
                continue
            created.append(directory)
        return tuple(created)


def launcher_home() -> Path:
    """Directory the launcher "lives" in (``portable.flag`` lookup base).

    Frozen builds (PyInstaller ``--onedir``) use the executable directory; a
    source checkout uses the repository root (``src/trellis/../../``).
    """
    if getattr(sys, "frozen", False):  # PyInstaller
        return Path(sys.executable).resolve().parent
    return Path(__file__).resolve().parents[2]


def _home_dir(env: Mapping[str, str]) -> Path:
    candidate = env.get("HOME") or env.get("USERPROFILE")
    if candidate:
        return Path(candidate)
    return Path.home()


def default_home(env: Mapping[str, str] | None = None) -> Path:
    """The default home directory: ``<user home>/.yora/trellis``.

    ``env`` is honoured so tests can inject a fake ``HOME``/``USERPROFILE`` on any
    platform instead of touching the real user profile.
    """
    environ: Mapping[str, str] = os.environ if env is None else env
    return _home_dir(environ) / DEFAULT_HOME_DIR_NAME


def home_choice_file(env: Mapping[str, str] | None = None) -> Path:
    """Persisted first-run data-directory choice (``<user>/.yora/trellis-location.txt``)."""
    environ: Mapping[str, str] = os.environ if env is None else env
    return _home_dir(environ) / HOME_CHOICE_DIR_NAME / HOME_CHOICE_FILENAME


def saved_home(env: Mapping[str, str] | None = None) -> Path | None:
    """Return the valid path saved by the first-run dialog, else ``None``.

    The choice file is plain UTF-8 text with one absolute path. A missing,
    unreadable, empty, multi-line, or relative value is treated as "no choice";
    the caller can then fall back to the default home. The file itself is never
    removed by the application.
    """
    try:
        raw = home_choice_file(env).read_text(encoding="utf-8-sig").strip()
    except OSError:
        return None
    if not raw or "\x00" in raw or "\n" in raw or "\r" in raw:
        return None
    candidate = Path(raw).expanduser()
    if not candidate.is_absolute():
        return None
    return _absolute(candidate)


def save_home_choice(
    home: str | os.PathLike[str], env: Mapping[str, str] | None = None
) -> Path:
    """Persist an absolute home choice and return the choice-file path."""
    chosen = _absolute(Path(home).expanduser())
    target = home_choice_file(env)
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(f"{chosen}\n", encoding="utf-8")
    return target


def home_from_env(env: Mapping[str, str] | None = None) -> tuple[Path, str] | None:
    """``(path, variable)`` from ``YORA_HOME`` (fallback ``TRELLIS_HOME``).

    Only a non-empty value counts; an empty/whitespace variable is ignored exactly
    like an unset one.
    """
    environ: Mapping[str, str] = os.environ if env is None else env
    for name in HOME_ENV_VARS:
        raw = str(environ.get(name) or "").strip()
        if raw:
            return _absolute(raw), name
    return None


def platform_dirs(
    *,
    host_platform: str | None = None,
    env: Mapping[str, str] | None = None,
) -> tuple[Path, Path]:
    """Legacy OS-specific ``(data_dir, cache_dir)`` (pre-``~/.yora/trellis`` layout).

    Kept for migration tooling and older documentation; the launcher itself now
    defaults to a single self-contained home (:func:`default_home`).

    Windows  ``%APPDATA%\\Trellis\\Launcher`` / ``%LOCALAPPDATA%\\Trellis\\Launcher\\cache``
    macOS    ``~/Library/Application Support/Trellis/Launcher`` / ``~/Library/Caches/Trellis/Launcher``
    other    ``$XDG_DATA_HOME/trellis`` / ``$XDG_CACHE_HOME/trellis``
    """
    platform_name = (host_platform or sys.platform).lower()
    environ: Mapping[str, str] = os.environ if env is None else env
    home = _home_dir(environ)

    if platform_name.startswith(_WINDOWS_PREFIXES):
        roaming = environ.get("APPDATA") or str(home / "AppData" / "Roaming")
        local = environ.get("LOCALAPPDATA") or str(home / "AppData" / "Local")
        data = Path(roaming) / VENDOR_DIR / DATA_DIR_NAME
        cache = Path(local) / VENDOR_DIR / DATA_DIR_NAME / CACHE_DIR_NAME
        return data, cache

    if platform_name == "darwin":
        support = home / "Library" / "Application Support"
        caches = home / "Library" / "Caches"
        return support / VENDOR_DIR / DATA_DIR_NAME, caches / VENDOR_DIR / DATA_DIR_NAME

    xdg_data = environ.get("XDG_DATA_HOME") or str(home / ".local" / "share")
    xdg_cache = environ.get("XDG_CACHE_HOME") or str(home / ".cache")
    return Path(xdg_data) / "trellis", Path(xdg_cache) / "trellis"


def _probe_writable(directory: Path) -> bool:
    """Create ``directory`` and prove it is writable; never raises."""
    try:
        directory.mkdir(parents=True, exist_ok=True)
    except OSError:
        return False
    probe = directory / f".trellis-write-probe-{os.getpid()}-{threading.get_ident()}"
    try:
        probe.write_text("ok", encoding="utf-8")
    except OSError:
        return False
    finally:
        with contextlib.suppress(OSError):
            probe.unlink()
    return True


def _absolute(raw: str | os.PathLike[str]) -> Path:
    path = Path(raw).expanduser()
    if not path.is_absolute():
        path = Path.cwd() / path
    return path


def resolve_paths(
    *,
    explicit_home: str | os.PathLike[str] | None = None,
    explicit_data_dir: str | os.PathLike[str] | None = None,
    explicit_source: str | None = None,
    portable: bool | None = None,
    app_dir: str | os.PathLike[str] | None = None,
    host_platform: str | None = None,
    env: Mapping[str, str] | None = None,
    home_chooser: Callable[[Path], str | os.PathLike[str] | None] | None = None,
) -> RuntimePaths:
    """Resolve the home/cache directories for this process (``architecture.md`` §11.1).

    Precedence (highest first):

    1. an explicit home — CLI ``--home``, CLI ``--data-dir`` (backward-compatible
       alias), or a ``data.home`` / ``data.dir`` value from the configuration layer
       (``explicit_source`` says which: ``"cli"`` or ``"config"``);
    2. ``YORA_HOME`` (fallback ``TRELLIS_HOME``), only when non-empty;
    3. portable mode (``--portable`` or ``portable.flag`` next to the executable /
       package) → ``<app_dir>/data``;
    4. the saved first-run choice (``~/.yora/trellis-location.txt``);
    5. ``home_chooser(default)`` when supplied, else the default home
       ``~/.yora/trellis``. A valid chooser result is persisted as layer 4.

    An unwritable portable directory falls back to the saved choice or default
    home and adds :data:`PORTABLE_UNWRITABLE_WARNING` (surfaced via
    ``/api/health.warnings``). The chooser is only called after the higher layers
    have not produced a home; ``None`` from the chooser means "use the default
    without recording a choice".
    """
    platform_name = (host_platform or sys.platform).lower()
    app_home = _absolute(Path(app_dir).expanduser()) if app_dir is not None else launcher_home()
    app_home = _absolute(app_home)

    flag_present = (app_home / PORTABLE_FLAG_FILENAME).is_file()
    want_portable = flag_present if portable is None else bool(portable)
    warnings: list[str] = []
    details: dict[str, Any] = {"portable_flag": flag_present, "app_dir": str(app_home)}

    explicit = explicit_home if _nonempty(explicit_home) else explicit_data_dir
    if _nonempty(explicit):
        resolved_home = _absolute(str(explicit))
        source = explicit_source if explicit_source in HOME_SOURCES else "cli"
        _require_writable(resolved_home, field="data.home", source=source)
        return _runtime_paths(
            resolved_home,
            portable=bool(want_portable),
            source=source,
            app_home=app_home,
            platform_name=platform_name,
            warnings=(),
            portable_candidate=app_home / "data" if want_portable else None,
            details=details,
        )

    env_home = home_from_env(env)
    if env_home is not None:
        resolved_home, variable = env_home
        _require_writable(resolved_home, field=variable, source="env")
        return _runtime_paths(
            resolved_home,
            portable=False,
            source="env",
            app_home=app_home,
            platform_name=platform_name,
            warnings=(),
            portable_candidate=app_home / "data" if want_portable else None,
            details={**details, "env_var": variable},
        )

    if want_portable:
        candidate = app_home / "data"
        if _probe_writable(candidate):
            return _runtime_paths(
                candidate,
                portable=True,
                source="portable",
                app_home=app_home,
                platform_name=platform_name,
                warnings=(),
                portable_candidate=candidate,
                details=details,
            )
        warnings.append(PORTABLE_UNWRITABLE_WARNING)
        logger.warning(
            "portable_dir_unwritable dir=%s; falling back to the saved/default home",
            candidate,
        )

    saved = saved_home(env)
    if saved is not None:
        _require_writable(saved, field="data.home", source="saved")
        return _runtime_paths(
            saved,
            portable=False,
            source="saved",
            app_home=app_home,
            platform_name=platform_name,
            warnings=tuple(warnings),
            portable_candidate=app_home / "data" if want_portable else None,
            details={
                **details,
                "home_choice_file": str(home_choice_file(env)),
                "portable_unwritable": PORTABLE_UNWRITABLE_WARNING in warnings,
            },
        )

    default_candidate = default_home(env)
    if home_chooser is not None:
        try:
            chosen = home_chooser(default_candidate)
        except Exception:
            logger.warning("home chooser failed; using the default home", exc_info=True)
            chosen = None
        if _nonempty(chosen):
            chosen_home = _absolute(str(chosen))
            if _probe_writable(chosen_home):
                try:
                    save_home_choice(chosen_home, env)
                except OSError:
                    logger.warning("could not persist the home directory choice", exc_info=True)
                return _runtime_paths(
                    chosen_home,
                    portable=False,
                    source="saved",
                    app_home=app_home,
                    platform_name=platform_name,
                    warnings=tuple(warnings),
                    portable_candidate=app_home / "data" if want_portable else None,
                    details={
                        **details,
                        "home_choice_file": str(home_choice_file(env)),
                        "portable_unwritable": PORTABLE_UNWRITABLE_WARNING in warnings,
                    },
                )
            logger.warning(
                "chosen home directory is not writable: %s; falling back to the default home",
                chosen_home,
            )

    resolved_home = default_candidate
    _require_writable(resolved_home, field="data.home", source="default_home")
    return _runtime_paths(
        resolved_home,
        portable=False,
        source="default_home",
        app_home=app_home,
        platform_name=platform_name,
        warnings=tuple(warnings),
        portable_candidate=app_home / "data" if want_portable else None,
        details={
            **details,
            "portable_unwritable": PORTABLE_UNWRITABLE_WARNING in warnings,
        },
    )


def _nonempty(value: str | os.PathLike[str] | None) -> bool:
    return value is not None and str(value).strip() != ""


def _require_writable(home: Path, *, field: str, source: str) -> None:
    """Create the home and prove it is writable, otherwise raise a clear error."""
    if _probe_writable(home):
        return
    hint = "--home PATH" if source in ("cli", "config") else "--home PATH or YORA_HOME"
    raise DataDirectoryError(
        f"home directory {home} cannot be created or written; pass {hint} or enable "
        "portable mode",
        details={"home": str(home), "home_dir": str(home), "field": field, "source": source},
    )


def _runtime_paths(
    home: Path,
    *,
    portable: bool,
    source: str,
    app_home: Path,
    platform_name: str,
    warnings: tuple[str, ...],
    portable_candidate: Path | None,
    details: Mapping[str, Any],
) -> RuntimePaths:
    """Build ``RuntimePaths`` for one resolved home (cache always lives inside)."""
    cache_dir = home / CACHE_DIR_NAME
    _probe_writable(cache_dir)
    logger.debug(
        "runtime.home path=%s source=%s portable=%s warnings=%s",
        home,
        source,
        portable,
        list(warnings),
    )
    return RuntimePaths(
        data_dir=home,
        cache_dir=cache_dir,
        portable=portable,
        app_dir=app_home,
        host_platform=platform_name,
        warnings=warnings,
        portable_candidate=portable_candidate,
        details={**details, "source": source, "home_source": source},
    )


# ── single instance lock (``architecture.md`` §11.3) ─────────────────────────


def instance_key(data_dir: str | os.PathLike[str]) -> str:
    """``sha256(absolute data dir)`` first 8 hex chars (portable & installed coexist)."""
    normalised = os.path.normcase(str(_absolute(str(data_dir))))
    return hashlib.sha256(normalised.encode("utf-8")).hexdigest()[:8]


def mutex_name(data_dir: str | os.PathLike[str]) -> str:
    """The Win32 named mutex of the data directory."""
    return f"Global\\Trellis-{instance_key(data_dir)}"


class SingleInstanceLock:
    """One process per data directory.

    ``backend`` may be ``"auto"`` (mutex on Windows, file lock elsewhere),
    ``"mutex"`` (Windows only) or ``"file"`` (a ``flock``/``msvcrt.locking`` on
    ``runtime/instance.lock``, also used as the Windows fallback).

    ``acquire()`` is idempotent for the same object: a second call returns the
    cached result. ``release()`` is idempotent and safe from any thread.
    """

    def __init__(
        self,
        data_dir: str | os.PathLike[str],
        *,
        backend: Literal["auto", "mutex", "file"] = "auto",
        host_platform: str | None = None,
    ) -> None:
        self.data_dir = _absolute(str(data_dir))
        self.host_platform = (host_platform or sys.platform).lower()
        self.name = mutex_name(self.data_dir)
        self.lock_path = self.data_dir / "runtime" / INSTANCE_LOCK_FILENAME
        self._requested_backend = backend
        self.backend: str | None = None
        self._handle: Any = None
        self._fd: int | None = None
        self._acquired = False
        self._lock = threading.RLock()

    # ── introspection ────────────────────────────────────────────────────
    @property
    def acquired(self) -> bool:
        with self._lock:
            return self._acquired

    @property
    def key(self) -> str:
        return instance_key(self.data_dir)

    # ── lifecycle ────────────────────────────────────────────────────────
    def acquire(self) -> bool:
        """Return ``True`` when this process owns the lock."""
        with self._lock:
            if self._acquired:
                return True
            backend = self._requested_backend
            if backend == "auto":
                backend = "mutex" if self.host_platform.startswith(_WINDOWS_PREFIXES) else "file"

            if backend == "mutex":
                result = self._acquire_mutex()
                if result is not None:
                    if result:
                        self.backend = "mutex"
                        self._acquired = True
                    return result
                # ctypes unavailable / denied (sandbox, Wine, odd session):
                # degrade to the file lock instead of refusing to start.
                logger.warning("mutex lock unavailable; falling back to a lock file")
                backend = "file"

            acquired = self._acquire_file()
            if acquired:
                self.backend = backend
                self._acquired = True
            return acquired

    def release(self) -> None:
        """Drop the lock (idempotent)."""
        with self._lock:
            acquired, self._acquired = self._acquired, False
            handle, self._handle = self._handle, None
            fd, self._fd = self._fd, None
            backend, self.backend = self.backend, None
        if not acquired:
            return
        if backend == "mutex":
            self._release_mutex(handle)
            return
        self._release_file(fd)

    # ── Windows named mutex ──────────────────────────────────────────────
    def _acquire_mutex(self) -> bool | None:
        """``True`` acquired / ``False`` already running / ``None`` unavailable."""
        try:
            import ctypes
            from ctypes import wintypes
        except Exception:  # pragma: no cover - not Windows
            return None
        try:
            kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        except Exception:  # pragma: no cover - restricted environment
            logger.debug("kernel32 unavailable for the single-instance mutex", exc_info=True)
            return None
        create_mutex = kernel32.CreateMutexW
        create_mutex.restype = wintypes.HANDLE
        create_mutex.argtypes = (wintypes.LPVOID, wintypes.BOOL, wintypes.LPCWSTR)
        ctypes.set_last_error(0)
        try:
            handle = create_mutex(None, True, self.name)
        except Exception:  # pragma: no cover - defensive
            logger.debug("CreateMutexW raised", exc_info=True)
            return None
        if not handle:
            logger.warning(
                "CreateMutexW failed name=%s err=%s", self.name, ctypes.get_last_error()
            )
            return None
        if ctypes.get_last_error() == ERROR_ALREADY_EXISTS:
            with contextlib.suppress(Exception):
                kernel32.CloseHandle(handle)
            return False
        self._handle = (kernel32, handle)
        return True

    @staticmethod
    def _release_mutex(handle: Any) -> None:
        if handle is None:
            return
        kernel32, raw = handle
        # The mutex is owned by the acquiring thread; ReleaseMutex from another
        # thread fails harmlessly (ERROR_NOT_OWNER) and CloseHandle still frees
        # the name for the next process.
        with contextlib.suppress(Exception):
            kernel32.ReleaseMutex(raw)
        with contextlib.suppress(Exception):
            kernel32.CloseHandle(raw)

    # ── file lock (flock / msvcrt.locking) ───────────────────────────────
    def _acquire_file(self) -> bool:
        try:
            self.lock_path.parent.mkdir(parents=True, exist_ok=True)
        except OSError:
            logger.warning("runtime dir unavailable for the lock file", exc_info=True)
            return False
        try:
            fd = os.open(str(self.lock_path), os.O_RDWR | os.O_CREAT, 0o600)
        except OSError:
            logger.warning("lock file could not be opened: %s", self.lock_path, exc_info=True)
            return False
        try:
            if not self._lock_fd(fd):
                os.close(fd)
                return False
            payload = json.dumps(
                {"pid": os.getpid(), "data_dir": str(self.data_dir)}, ensure_ascii=False
            ).encode("utf-8")
            os.lseek(fd, 0, os.SEEK_SET)
            os.truncate(fd, 0)
            os.write(fd, payload)
            os.fsync(fd)
        except OSError:
            with contextlib.suppress(OSError):
                os.close(fd)
            logger.warning("lock file could not be written: %s", self.lock_path, exc_info=True)
            return False
        self._fd = fd
        return True

    def _lock_fd(self, fd: int) -> bool:
        if self.host_platform.startswith(_WINDOWS_PREFIXES):
            try:
                import msvcrt
            except Exception:  # pragma: no cover - not Windows
                return False
            try:
                os.lseek(fd, 0, os.SEEK_SET)
                msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
            except OSError:
                return False
            return True
        try:
            import fcntl
        except Exception:  # pragma: no cover - Windows without msvcrt
            logger.warning("fcntl unavailable; single-instance lock disabled")
            return True
        # ``fcntl`` does not exist in the Windows typeshed stubs; the branch above
        # has already established we are on POSIX, so dynamic access is safe here.
        unix_fcntl: Any = fcntl
        try:
            unix_fcntl.flock(fd, unix_fcntl.LOCK_EX | unix_fcntl.LOCK_NB)
        except OSError:
            return False
        return True

    def _release_file(self, fd: int | None) -> None:
        if fd is None:
            return
        if self.host_platform.startswith(_WINDOWS_PREFIXES):
            try:
                import msvcrt

                os.lseek(fd, 0, os.SEEK_SET)
                with contextlib.suppress(OSError):
                    msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)
            except Exception:  # pragma: no cover - defensive
                logger.debug("msvcrt unlock failed", exc_info=True)
        else:
            try:
                import fcntl

                unix_fcntl: Any = fcntl
                with contextlib.suppress(OSError):
                    unix_fcntl.flock(fd, unix_fcntl.LOCK_UN)
            except Exception:  # pragma: no cover - defensive
                logger.debug("flock unlock failed", exc_info=True)
        with contextlib.suppress(OSError):
            os.close(fd)


# ── runtime state files (``architecture.md`` §11.4) ─────────────────────────


def _utc_now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


@dataclass(frozen=True, slots=True)
class InstanceState:
    """The ``runtime/instance.json`` payload (``architecture.md`` §11.3)."""

    pid: int
    port: int
    started_at: str
    version: str
    token: str | None = None
    data_dir: str | None = None
    portable: bool = False

    def as_dict(self) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "pid": self.pid,
            "port": self.port,
            "started_at": self.started_at,
            "version": self.version,
        }
        if self.token is not None:
            payload["token"] = self.token
        if self.data_dir is not None:
            payload["data_dir"] = self.data_dir
        payload["portable"] = self.portable
        return payload

    @classmethod
    def from_mapping(cls, data: Mapping[str, Any]) -> InstanceState | None:
        try:
            port = int(data["port"])
            pid = int(data.get("pid") or 0)
        except (KeyError, TypeError, ValueError):
            return None
        token = data.get("token")
        return cls(
            pid=pid,
            port=port,
            started_at=str(data.get("started_at") or ""),
            version=str(data.get("version") or ""),
            token=str(token) if isinstance(token, str) else None,
            data_dir=str(data["data_dir"]) if data.get("data_dir") else None,
            portable=bool(data.get("portable")),
        )


def _atomic_write_text(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    handle, temporary = tempfile.mkstemp(
        prefix=f".{path.name}.", suffix=".tmp", dir=str(path.parent)
    )
    try:
        with os.fdopen(handle, "w", encoding="utf-8", newline="\n") as stream:
            stream.write(text)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, path)
    except BaseException:
        with contextlib.suppress(OSError):
            os.unlink(temporary)
        raise


def write_runtime_state(
    paths: RuntimePaths,
    *,
    port: int,
    version: str,
    pid: int | None = None,
    token: str | None = None,
    started_at: str | None = None,
) -> InstanceState:
    """Write ``runtime/port.txt`` then ``runtime/instance.json`` (atomic)."""
    state = InstanceState(
        pid=int(pid if pid is not None else os.getpid()),
        port=int(port),
        started_at=started_at or _utc_now(),
        version=str(version),
        token=token,
        data_dir=str(paths.data_dir),
        portable=paths.portable,
    )
    try:
        _atomic_write_text(paths.port_file, str(state.port))
        _atomic_write_text(
            paths.instance_file,
            json.dumps(state.as_dict(), ensure_ascii=False, indent=2) + "\n",
        )
    except OSError as exc:
        raise DataDirectoryError(
            f"runtime state could not be written below {paths.runtime_dir}: {exc}",
            details={"runtime_dir": str(paths.runtime_dir)},
        ) from exc
    logger.info(
        "http.listen pid=%d port=%d data_dir=%s portable=%s",
        state.pid,
        state.port,
        paths.data_dir,
        paths.portable,
    )
    return state


def read_port_file(paths: RuntimePaths) -> int | None:
    """Read ``runtime/port.txt`` (pure digits, no newline)."""
    try:
        raw = paths.port_file.read_text(encoding="utf-8").strip()
    except OSError:
        return None
    if not raw.isdigit():
        return None
    return int(raw)


def read_instance_state(paths: RuntimePaths) -> InstanceState | None:
    """Read ``runtime/instance.json``; ``None`` when missing or malformed."""
    try:
        raw = paths.instance_file.read_text(encoding="utf-8")
    except OSError:
        return None
    try:
        data = json.loads(raw)
    except ValueError:
        return None
    if not isinstance(data, Mapping):
        return None
    return InstanceState.from_mapping(data)


def clear_instance_state(paths: RuntimePaths) -> None:
    """Remove ``runtime/instance.json`` (best effort; idempotent).

    ``port.txt`` is intentionally kept: it documents the last port the launcher
    bound and is the documented fallback when the next start races ``instance.json``.
    """
    with contextlib.suppress(OSError):
        paths.instance_file.unlink()


def wait_for_instance(
    paths: RuntimePaths,
    *,
    attempts: int = 3,
    delay: float = 0.2,
) -> InstanceState | None:
    """Poll ``instance.json`` a few times (the started instance writes it late)."""
    tries = max(1, int(attempts))
    for index in range(tries):
        state = read_instance_state(paths)
        if state is not None:
            return state
        if index + 1 < tries:
            threading.Event().wait(max(0.0, float(delay)))
    return None


# ── stdio + logging (``architecture.md`` §8 step 1, §12) ────────────────────


def configure_stdio() -> None:
    """Force UTF-8 stdio with a lossy fallback (CJK titles on a GBK console)."""
    for name in ("stdout", "stderr"):
        stream = getattr(sys, name, None)
        reconfigure = getattr(stream, "reconfigure", None)
        if not callable(reconfigure):
            continue
        with contextlib.suppress(Exception):
            reconfigure(encoding="utf-8", errors="replace")


def configure_logging(
    paths: RuntimePaths,
    *,
    level: str | int = "info",
    verbose: bool = False,
    file: bool = True,
    stream: bool = True,
) -> logging.Logger:
    """Configure the ``trellis.*`` namespace (UTF-8, rotating file handler).

    ``<data_dir>/logs/launcher.log`` with ``RotatingFileHandler`` (2 MB × 3).
    Re-calling it reconfigures in place (handlers are closed first), which is what
    the app does when the configuration layer overrides the CLI log level.
    """
    resolved_level = logging.DEBUG if verbose else _coerce_level(level)
    package_logger = logging.getLogger(LOG_NAMESPACE)
    _close_handlers(package_logger)
    package_logger.setLevel(resolved_level)
    package_logger.propagate = False

    formatter = logging.Formatter(
        "%(asctime)s %(levelname)-7s %(name)s %(message)s", datefmt="%Y-%m-%dT%H:%M:%S%z"
    )

    if stream:
        console = logging.StreamHandler(stream=sys.stderr)
        console.setLevel(resolved_level)
        console.setFormatter(formatter)
        package_logger.addHandler(console)

    if file:
        try:
            paths.logs_dir.mkdir(parents=True, exist_ok=True)
            file_handler = logging.handlers.RotatingFileHandler(
                str(paths.log_file),
                maxBytes=DEFAULT_LOG_MAX_BYTES,
                backupCount=DEFAULT_LOG_BACKUP_COUNT,
                encoding="utf-8",
                delay=True,
            )
            file_handler.setLevel(resolved_level)
            file_handler.setFormatter(formatter)
            package_logger.addHandler(file_handler)
        except OSError:
            package_logger.warning("log file %s is unavailable", paths.log_file, exc_info=True)

    package_logger.debug(
        "logging.configured level=%s file=%s path=%s",
        logging.getLevelName(resolved_level),
        file,
        paths.log_file,
    )
    return package_logger


def release_logging() -> None:
    """Close and drop every ``trellis.*`` handler (tests / re-boot)."""
    _close_handlers(logging.getLogger(LOG_NAMESPACE))


def _close_handlers(package_logger: logging.Logger) -> None:
    for handler in list(package_logger.handlers):
        package_logger.removeHandler(handler)
        with contextlib.suppress(Exception):
            handler.close()


def _coerce_level(level: str | int) -> int:
    if isinstance(level, int):
        return level
    text = str(level or "info").strip().upper()
    return getattr(logging, text, logging.INFO) if text != "WARN" else logging.WARNING
