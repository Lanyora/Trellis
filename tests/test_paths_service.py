"""``ctx.paths`` contract tests: enum resolution, platform dispatch, failure mapping.

Covers ``docs/ctx-contracts.md`` §13 and the service half of ``docs/http-api.md``
§9.3. Every desktop interaction is injected (``spawn`` / ``startfile``) so the
suite never opens a real Explorer window.
"""

from __future__ import annotations

import os
from pathlib import Path

import pytest

from trellis.kernel.errors import (
    CapabilityUnavailableError,
    InvalidRequestError,
    OpenFailedError,
)
from trellis.services.paths import (
    PATH_KEYS,
    DefaultPathsService,
    OpenAction,
    PathKey,
    PathsService,
    parse_open_action,
    parse_path_key,
)


def make_service(
    tmp_path: Path,
    *,
    platform_name: str = "win32",
    **kwargs: object,
) -> tuple[DefaultPathsService, list[list[str]]]:
    """A service whose desktop calls are recorded instead of executed."""
    recorded: list[list[str]] = []
    (tmp_path / "home").mkdir(parents=True, exist_ok=True)

    def spawn(argv: list[str]) -> None:
        recorded.append(list(argv))

    def startfile(path: str) -> None:
        recorded.append(["startfile", path])

    service = DefaultPathsService(
        home_dir=tmp_path / "home",
        platform_name=platform_name,
        spawn=spawn,
        startfile=startfile,
        **kwargs,  # type: ignore[arg-type]
    )
    return service, recorded


# ── resolve ────────────────────────────────────────────────────────────────


def test_resolve_documented_keys(tmp_path: Path) -> None:
    service = make_service(tmp_path)[0]
    home = tmp_path / "home"
    assert service.resolve(PathKey.HOME_DIR) == home
    assert service.resolve("home_dir") == home
    # data_dir defaults to home_dir, exactly like ctx.data_dir / ctx.home_dir.
    assert service.resolve(PathKey.DATA_DIR) == home
    assert service.resolve("plugins_dir") == home / "plugins"
    assert service.resolve("plugin_data_dir") == home / "plugin-data"
    assert service.resolve("config_file") == home / "launcher.local.yml"
    assert service.resolve("log_file") == home / "logs" / "launcher.log"
    assert list(service.paths) == list(PATH_KEYS)


def test_resolve_accepts_explicit_directories(tmp_path: Path) -> None:
    data = tmp_path / "data"
    service = DefaultPathsService(
        home_dir=tmp_path / "home",
        data_dir=data,
        plugins_dir=tmp_path / "plug",
        plugin_data_dir=tmp_path / "pdata",
        config_file=tmp_path / "cfg.yml",
        log_file=tmp_path / "launcher.log",
    )
    assert service.resolve("data_dir") == data
    assert service.resolve("home_dir") == tmp_path / "home"
    assert service.resolve("plugins_dir") == tmp_path / "plug"
    assert service.resolve("plugin_data_dir") == tmp_path / "pdata"
    assert service.resolve("config_file") == tmp_path / "cfg.yml"
    assert service.resolve("log_file") == tmp_path / "launcher.log"


def test_resolve_unknown_key_is_invalid_request(tmp_path: Path) -> None:
    service = make_service(tmp_path)[0]
    with pytest.raises(InvalidRequestError) as caught:
        service.resolve("C:\\Windows\\notepad.exe")
    assert caught.value.code == "invalid_request"
    assert caught.value.details["field"] == "key"
    assert caught.value.details["allowed"] == list(PATH_KEYS)


def test_parse_helpers_accept_enums_and_wire_strings() -> None:
    assert parse_path_key(PathKey.HOME_DIR) is PathKey.HOME_DIR
    assert parse_path_key("plugin_data_dir") is PathKey.PLUGIN_DATA_DIR
    assert parse_open_action(OpenAction.REVEAL) is OpenAction.REVEAL
    assert parse_open_action(" REVEAL ") is OpenAction.REVEAL
    with pytest.raises(InvalidRequestError):
        parse_open_action("delete")
    with pytest.raises(InvalidRequestError):
        parse_path_key(None)


def test_defaults_match_runtime_layout(tmp_path: Path) -> None:
    """The kernel wiring must hand over exactly the documented home layout."""
    from trellis.runtime import RuntimePaths

    paths = RuntimePaths(
        data_dir=tmp_path / "home",
        cache_dir=tmp_path / "home" / "cache",
        portable=False,
        app_dir=tmp_path,
        host_platform="win32",
    )
    service = DefaultPathsService(
        home_dir=paths.home_dir,
        data_dir=paths.data_dir,
        plugins_dir=paths.plugins_dir,
        plugin_data_dir=paths.plugin_data_dir,
        config_file=paths.user_file,
        log_file=paths.log_file,
    )
    assert service.resolve("config_file") == tmp_path / "home" / "launcher.local.yml"
    assert service.resolve("log_file") == tmp_path / "home" / "logs" / "launcher.log"
    assert service.resolve("plugins_dir") == tmp_path / "home" / "plugins"
    assert isinstance(service, PathsService)


# ── open ───────────────────────────────────────────────────────────────────


def test_open_path_windows_uses_startfile(tmp_path: Path) -> None:
    service, recorded = make_service(tmp_path, platform_name="win32")
    target = tmp_path / "note.txt"
    target.write_text("hi", encoding="utf-8")
    service.open_path(target)
    assert recorded == [["startfile", str(target)]]


def test_open_path_darwin_uses_open(tmp_path: Path) -> None:
    service, recorded = make_service(tmp_path, platform_name="darwin")
    service.open_path(tmp_path / "home")
    assert recorded == [["open", str(tmp_path / "home")]]


def test_open_path_linux_uses_xdg_open(tmp_path: Path) -> None:
    service, recorded = make_service(tmp_path, platform_name="linux")
    service.open_path(tmp_path / "home")
    assert recorded == [["xdg-open", str(tmp_path / "home")]]


def test_open_path_accepts_os_pathlike(tmp_path: Path) -> None:
    service, recorded = make_service(tmp_path, platform_name="darwin")
    service.open_path(os.fspath(tmp_path / "home"))
    assert recorded == [["open", str(tmp_path / "home")]]


def test_open_path_missing_target_is_target_missing(tmp_path: Path) -> None:
    service, recorded = make_service(tmp_path)
    with pytest.raises(OpenFailedError) as caught:
        service.open_path(tmp_path / "nope")
    assert caught.value.code == "open_failed"
    assert caught.value.details["code"] == "target_missing"
    assert recorded == []


def test_open_path_empty_is_invalid_request(tmp_path: Path) -> None:
    service = make_service(tmp_path)[0]
    with pytest.raises(InvalidRequestError):
        service.open_path("   ")


# ── reveal ─────────────────────────────────────────────────────────────────


def test_reveal_path_windows_selects_in_explorer(tmp_path: Path) -> None:
    service, recorded = make_service(tmp_path, platform_name="win32")
    target = tmp_path / "note.txt"
    target.write_text("hi", encoding="utf-8")
    service.reveal_path(target)
    assert recorded == [["explorer.exe", "/select,", str(target)]]


def test_reveal_path_darwin_uses_reveal_flag(tmp_path: Path) -> None:
    service, recorded = make_service(tmp_path, platform_name="darwin")
    service.reveal_path(tmp_path / "home")
    assert recorded == [["open", "-R", str(tmp_path / "home")]]


def test_reveal_path_linux_opens_containing_folder(tmp_path: Path) -> None:
    service, recorded = make_service(tmp_path, platform_name="linux")
    nested = tmp_path / "home" / "sub" / "note.txt"
    nested.parent.mkdir(parents=True)
    nested.write_text("hi", encoding="utf-8")
    service.reveal_path(nested)
    assert recorded == [["xdg-open", str(nested.parent)]]
    service.reveal_path(tmp_path / "home" / "sub")
    assert recorded[-1] == ["xdg-open", str(tmp_path / "home")]


def test_reveal_path_missing_target_is_target_missing(tmp_path: Path) -> None:
    service, recorded = make_service(tmp_path)
    with pytest.raises(OpenFailedError):
        service.reveal_path(tmp_path / "nope")
    assert recorded == []


# ── headless / restricted sessions ─────────────────────────────────────────


def test_spawn_failure_becomes_capability_unavailable(tmp_path: Path) -> None:
    (tmp_path / "home").mkdir(parents=True, exist_ok=True)

    def failing_spawn(argv: list[str]) -> None:
        raise FileNotFoundError(2, "No such file or directory", argv[0])

    service = DefaultPathsService(
        home_dir=tmp_path / "home",
        platform_name="linux",
        spawn=failing_spawn,
    )
    with pytest.raises(CapabilityUnavailableError) as caught:
        service.open_path(tmp_path / "home")
    assert caught.value.code == "capability_unavailable"
    assert caught.value.details["action"] == "open"
    assert caught.value.details["platform"] == "linux"


def test_startfile_failure_becomes_capability_unavailable(tmp_path: Path) -> None:
    (tmp_path / "home").mkdir(parents=True, exist_ok=True)

    def failing_startfile(path: str) -> None:
        raise OSError(5, "Access is denied", path)

    service = DefaultPathsService(
        home_dir=tmp_path / "home",
        platform_name="win32",
        startfile=failing_startfile,
    )
    with pytest.raises(CapabilityUnavailableError) as caught:
        service.open_path(tmp_path / "home")
    assert caught.value.details["action"] == "open"


# ── kernel wiring ──────────────────────────────────────────────────────────


def test_paths_is_a_kernel_reserved_key() -> None:
    from trellis.kernel.context import RESERVED_SERVICE_KEYS

    assert "paths" in RESERVED_SERVICE_KEYS


def test_context_paths_property_requires_assembly(tmp_path: Path) -> None:
    from trellis.kernel.context import Context
    from trellis.kernel.errors import ServiceUnavailableError

    ctx = Context(data_dir=tmp_path / "home", cache_dir=tmp_path / "cache")
    try:
        with pytest.raises(ServiceUnavailableError):
            _ = ctx.paths
        service = DefaultPathsService(home_dir=tmp_path / "home")
        ctx.provide_kernel("paths", service)
        assert ctx.require("paths") is service
        assert ctx.paths is service
    finally:
        ctx.close()
