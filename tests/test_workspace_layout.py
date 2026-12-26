"""Unified ``~/.yora/trellis`` workspace tests (``architecture.md`` §11.1).

Covers the resolution ladder (CLI ``--workspace`` → ``--set data.workspace`` →
``YORA_WORKSPACE`` / ``TRELLIS_WORKSPACE`` → portable → saved legacy choice →
``~/.yora/trellis``), removal errors for the old home spellings, the
``RuntimePaths`` aliases/layout, multi-workspace isolation (separate locks, ports,
configuration and instance state) and ``ctx.plugin_data_dir()``.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from support import AppClient, app_options, boot_app
from trellis import app, runtime
from trellis.kernel.context import Context
from trellis.kernel.errors import PluginError, PluginMetaError


def _fake_user(tmp_path: Path, monkeypatch: Any) -> Path:
    """Point ``HOME``/``USERPROFILE`` at a writable sandbox directory."""
    user = tmp_path / "user"
    user.mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("HOME", str(user))
    monkeypatch.setenv("USERPROFILE", str(user))
    for name in ("YORA_WORKSPACE", "TRELLIS_WORKSPACE", "YORA_HOME", "TRELLIS_HOME"):
        monkeypatch.delenv(name, raising=False)
    return user


# ── default + environment ──────────────────────────────────────────────────


def test_default_home_is_dot_yora_trellis(tmp_path: Path, monkeypatch: Any) -> None:
    user = _fake_user(tmp_path, monkeypatch)
    paths = runtime.resolve_paths()
    assert paths.home_dir == user / ".yora" / "trellis"
    assert paths.data_dir == paths.home_dir, "data_dir is the 1:1 alias of home_dir"
    assert paths.home_source == "default_home"
    assert paths.cache_dir == user / ".yora" / "trellis" / "cache"
    assert paths.portable is False
    assert paths.home_dir.is_dir()


def test_env_workspace_wins_over_the_default(tmp_path: Path, monkeypatch: Any) -> None:
    _fake_user(tmp_path, monkeypatch)
    env_workspace = tmp_path / "env-workspace"
    monkeypatch.setenv("YORA_WORKSPACE", str(env_workspace))
    paths = runtime.resolve_paths()
    assert paths.workspace_dir == env_workspace
    assert paths.home_dir == env_workspace
    assert paths.home_source == "env"
    assert paths.details.get("env_var") == "YORA_WORKSPACE"

    # empty/whitespace values are ignored rather than treated as a path
    monkeypatch.setenv("YORA_WORKSPACE", "   ")
    fallback = runtime.resolve_paths()
    assert fallback.home_source == "default_home"


def test_trellis_workspace_falls_back_and_yora_workspace_wins(
    tmp_path: Path, monkeypatch: Any
) -> None:
    _fake_user(tmp_path, monkeypatch)
    fallback = tmp_path / "legacy-workspace"
    monkeypatch.setenv("TRELLIS_WORKSPACE", str(fallback))
    assert runtime.resolve_paths().workspace_dir == fallback

    modern = tmp_path / "modern-workspace"
    monkeypatch.setenv("YORA_WORKSPACE", str(modern))
    resolved = runtime.resolve_paths()
    assert resolved.workspace_dir == modern
    assert resolved.details.get("env_var") == "YORA_WORKSPACE"


def test_legacy_saved_choice_is_used_when_no_higher_layer_wins(
    tmp_path: Path, monkeypatch: Any
) -> None:
    user = _fake_user(tmp_path, monkeypatch)
    chosen = tmp_path / "chosen-home"
    choice_file = runtime.home_choice_file()
    choice_file.parent.mkdir(parents=True, exist_ok=True)
    choice_file.write_text(f"{chosen}\n", encoding="utf-8")

    assert choice_file == user / ".yora" / "trellis-location.txt"
    assert choice_file.read_text(encoding="utf-8").strip() == str(chosen)
    assert runtime.saved_home() == chosen

    paths = runtime.resolve_paths()
    assert paths.home_dir == chosen
    assert paths.home_source == "saved"
    assert paths.cache_dir == chosen / "cache"


def test_invalid_saved_choice_is_ignored(tmp_path: Path, monkeypatch: Any) -> None:
    user = _fake_user(tmp_path, monkeypatch)
    choice_file = runtime.home_choice_file()
    choice_file.parent.mkdir(parents=True, exist_ok=True)
    choice_file.write_text("relative/home\n", encoding="utf-8")

    assert runtime.saved_home() is None
    paths = runtime.resolve_paths()
    assert paths.home_dir == user / ".yora" / "trellis"
    assert paths.home_source == "default_home"


def test_cli_env_and_portable_override_saved_choice(
    tmp_path: Path, monkeypatch: Any
) -> None:
    _fake_user(tmp_path, monkeypatch)
    chosen = tmp_path / "saved-home"
    choice_file = runtime.home_choice_file()
    choice_file.parent.mkdir(parents=True, exist_ok=True)
    choice_file.write_text(f"{chosen}\n", encoding="utf-8")

    env_workspace = tmp_path / "env-workspace"
    monkeypatch.setenv("YORA_WORKSPACE", str(env_workspace))
    env_paths = runtime.resolve_paths()
    assert env_paths.home_dir == env_workspace
    assert env_paths.home_source == "env"

    cli_workspace = tmp_path / "cli-workspace"
    cli_paths = app.resolve_options_paths(app.parse_argv(["--workspace", str(cli_workspace)]))
    assert cli_paths.home_dir == cli_workspace
    assert cli_paths.home_source == "cli"

    monkeypatch.delenv("YORA_WORKSPACE")
    app_home = tmp_path / "portable-app"
    app_home.mkdir()
    (app_home / runtime.PORTABLE_FLAG_FILENAME).write_text("", encoding="utf-8")
    portable_paths = runtime.resolve_paths(app_dir=app_home)
    assert portable_paths.home_dir == app_home / "data"
    assert portable_paths.home_source == "portable"


# ── CLI precedence ─────────────────────────────────────────────────────────


def test_cli_workspace_beats_env(tmp_path: Path, monkeypatch: Any) -> None:
    _fake_user(tmp_path, monkeypatch)
    env_workspace = tmp_path / "env-workspace"
    cli_workspace = tmp_path / "cli-workspace"
    monkeypatch.setenv("YORA_WORKSPACE", str(env_workspace))

    paths = app.resolve_options_paths(app.parse_argv(["--workspace", str(cli_workspace)]))
    assert paths.home_dir == cli_workspace
    assert paths.home_source == "cli"
    assert paths.details.get("workspace_layer") == "cli"


def test_cli_set_data_workspace_beats_env(tmp_path: Path, monkeypatch: Any) -> None:
    _fake_user(tmp_path, monkeypatch)
    monkeypatch.setenv("YORA_WORKSPACE", str(tmp_path / "env-workspace"))
    override = tmp_path / "set-workspace"
    paths = app.resolve_options_paths(
        app.parse_argv(["--set", f"data.workspace={override}"])
    )
    assert paths.home_dir == override
    assert paths.home_source == "cli"
    assert paths.details.get("workspace_layer") == "cli"


def test_data_workspace_from_the_config_layer_is_reported(tmp_path: Path) -> None:
    explicit = tmp_path / "config-workspace"
    paths = runtime.resolve_paths(
        explicit_workspace=explicit, explicit_source="config", env={"HOME": str(tmp_path)}
    )
    assert paths.home_dir == explicit
    assert paths.home_source == "config"


# ── portable interaction ───────────────────────────────────────────────────


def test_env_workspace_wins_over_portable(tmp_path: Path, monkeypatch: Any) -> None:
    _fake_user(tmp_path, monkeypatch)
    app_home = tmp_path / "portable-app"
    app_home.mkdir()
    (app_home / runtime.PORTABLE_FLAG_FILENAME).write_text("", encoding="utf-8")
    env_workspace = tmp_path / "env-workspace"
    monkeypatch.setenv("YORA_WORKSPACE", str(env_workspace))

    options = app.parse_argv(["--no-browser"])
    options.app_dir = str(app_home)
    paths = app.resolve_options_paths(options)
    assert paths.portable is False
    assert paths.home_dir == env_workspace
    assert paths.home_source == "env"


def test_portable_layout_keeps_the_same_structure(tmp_path: Path) -> None:
    app_home = tmp_path / "portable-app"
    app_home.mkdir()
    (app_home / runtime.PORTABLE_FLAG_FILENAME).write_text("", encoding="utf-8")
    paths = runtime.resolve_paths(app_dir=app_home, env={"HOME": str(tmp_path / "user")})
    assert paths.portable is True
    assert paths.home_dir == app_home / "data"
    assert paths.plugin_data_dir == app_home / "data" / "plugin-data"
    assert paths.logs_dir == app_home / "data" / "logs"


# ── layout + aliases ───────────────────────────────────────────────────────


def test_ensure_layout_creates_the_documented_home(tmp_path: Path) -> None:
    paths = runtime.resolve_paths(explicit_workspace=tmp_path / "home")
    created = paths.ensure_layout()
    assert paths.home_dir in created
    for directory in (
        paths.home_dir,
        paths.runtime_dir,
        paths.logs_dir,
        paths.plugins_dir,
        paths.plugin_data_dir,
        paths.cache_dir,
    ):
        assert directory.is_dir(), directory
    assert paths.plugin_data_dir == paths.home_dir / "plugin-data"
    assert paths.cache_dir == paths.home_dir / "cache"


# ── multi-home isolation ───────────────────────────────────────────────────


def test_two_homes_run_side_by_side(tmp_path: Path, monkeypatch: Any) -> None:
    home_a = tmp_path / "home-a"
    home_b = tmp_path / "home-b"
    launcher_a = boot_app(home_a)
    launcher_b = boot_app(home_b)
    try:
        client_a = AppClient(launcher_a.port)
        client_b = AppClient(launcher_b.port)

        assert launcher_a.port != launcher_b.port
        assert launcher_a.paths.home_dir == home_a
        assert launcher_b.paths.home_dir == home_b
        assert client_a.get("/api/health").json["home_dir"] == str(home_a)
        assert client_b.get("/api/health").json["home_dir"] == str(home_b)

        # different homes hash to different single-instance keys
        assert runtime.instance_key(home_a) != runtime.instance_key(home_b)
        lock_a = runtime.SingleInstanceLock(home_a)
        lock_b = runtime.SingleInstanceLock(home_b)
        assert lock_a.acquire() is True
        assert lock_b.acquire() is True, "different homes never share a lock"
        lock_a.release()
        lock_b.release()

        # each instance owns its own runtime state and configuration
        for home, launcher in ((home_a, launcher_a), (home_b, launcher_b)):
            state = json.loads((home / "runtime" / "instance.json").read_text(encoding="utf-8"))
            assert state["port"] == launcher.port
            assert state["data_dir"] == str(home)

        switched = client_a.put("/api/themes/active", {"theme_id": "default", "mode": "dark"})
        assert switched.status == 200
        assert (home_a / "launcher.local.yml").is_file()
        assert not (home_b / "launcher.local.yml").exists(), "homes do not share configuration"
    finally:
        launcher_b.stop()
        launcher_a.stop()


def test_second_instance_in_the_same_home_hands_off(
    tmp_path: Path, monkeypatch: Any, capsys: Any
) -> None:
    home = tmp_path / "single-home"
    launcher = boot_app(home)
    lock = runtime.SingleInstanceLock(home)
    assert lock.acquire() is True
    opened: list[str] = []
    monkeypatch.setattr(app.webbrowser, "open", lambda url, *a, **k: opened.append(url) or True)
    try:
        code = app.run(["--workspace", str(home)])
    finally:
        lock.release()
        launcher.stop()
    assert code == 0
    assert opened == [f"http://127.0.0.1:{launcher.port}/"]
    assert "已在运行" in capsys.readouterr().out


# ── ctx.plugin_data_dir ────────────────────────────────────────────────────


def test_plugin_data_dir_is_isolated_and_created(tmp_path: Path) -> None:
    ctx = Context(data_dir=tmp_path / "home", cache_dir=tmp_path / "home" / "cache")
    try:
        alpha = ctx.plugin_data_dir("acme.alpha")
        beta = ctx.plugin_data_dir("acme.beta")
        assert alpha == tmp_path / "home" / "plugin-data" / "acme.alpha"
        assert beta != alpha
        assert alpha.is_dir() and beta.is_dir()
        (alpha / "state.json").write_text("{}", encoding="utf-8")
        assert not (beta / "state.json").exists()
        assert ctx.home_dir == ctx.data_dir == tmp_path / "home"
    finally:
        ctx.close()


def test_plugin_data_dir_rejects_traversal_and_needs_an_id(tmp_path: Path) -> None:
    ctx = Context(data_dir=tmp_path / "home", cache_dir=tmp_path / "home" / "cache")
    try:
        for bad in ("../evil", "..", "acme/../evil", "Acme Upper", "", "a" * 200):
            with pytest.raises(PluginMetaError):
                ctx.plugin_data_dir(bad)
        # outside apply() an explicit plugin id is required
        with pytest.raises(PluginError):
            ctx.plugin_data_dir()
        assert not (tmp_path / "evil").exists()
    finally:
        ctx.close()


def test_plugin_data_dir_defaults_to_the_current_plugin(tmp_path: Path) -> None:
    ctx = Context(data_dir=tmp_path / "home", cache_dir=tmp_path / "home" / "cache")
    stack = ctx.stack_for("acme.inside")
    try:
        with ctx.plugin_scope("acme.inside", stack):
            assert ctx.plugin_data_dir() == tmp_path / "home" / "plugin-data" / "acme.inside"
    finally:
        stack.dispose()
        ctx.close()


def test_plugin_data_dir_is_writable_from_a_plugin(tmp_path: Path) -> None:
    home = tmp_path / "home"
    (home / "plugins").mkdir(parents=True, exist_ok=True)
    plugin_dir = home / "plugins" / "acme_store"
    plugin_dir.mkdir()
    (plugin_dir / "__init__.py").write_text(
        '"""Plugin that persists state through ctx.plugin_data_dir()."""\n'
        "from __future__ import annotations\n"
        "from pydantic import BaseModel, ConfigDict\n"
        "from trellis.kernel.plugin import PluginMeta\n"
        "\n"
        "class Config(BaseModel):\n"
        "    model_config = ConfigDict(extra='forbid', title='Store')\n"
        "\n"
        "PLUGIN = PluginMeta(\n"
        "    id='acme.store', name='Store', version='1.0.0', description='stores state',\n"
        "    author='tests', requires_launcher='>=0.1.0', provides=(), inject=(), priority=0,\n"
        ")\n"
        "\n"
        "def apply(ctx, config):\n"
        "    target = ctx.plugin_data_dir() / 'state.txt'\n"
        "    target.write_text('persisted', encoding='utf-8')\n",
        encoding="utf-8",
    )
    launcher = boot_app(home)
    try:
        assert launcher.loader.state("acme.store") == "active"
        state = home / "plugin-data" / "acme.store" / "state.txt"
        assert state.read_text(encoding="utf-8") == "persisted"
        assert not (plugin_dir / "state.txt").exists(), "code dir stays read-only"
    finally:
        launcher.stop()


def test_data_config_uses_workspace_and_rejects_removed_home_keys(tmp_path: Path) -> None:
    from pydantic import ValidationError

    from trellis.services.config import DataConfig

    config = DataConfig(workspace=str(tmp_path / "ws"), portable=None)
    assert config.workspace == str(tmp_path / "ws")
    for key in ("home", "dir"):
        with pytest.raises(ValidationError, match="data.workspace"):
            DataConfig(**{key: "C:/legacy"})


def test_cli_layer_parses_workspace_and_rejects_removed_home_flags() -> None:
    from trellis.services.config import cli_layer_from_argv

    layer = cli_layer_from_argv(["--workspace", "/tmp/ws"])
    assert layer["data"]["workspace"] == "/tmp/ws"
    for flag in ("--home", "--data-dir"):
        with pytest.raises(ValueError, match="--workspace"):
            cli_layer_from_argv([flag, "/tmp/old"])


def test_cli_rejects_removed_home_flags(capsys: Any) -> None:
    for flag in ("--home", "--data-dir"):
        with pytest.raises(SystemExit) as exc:
            app.parse_argv([flag, "/tmp/old"])
        assert exc.value.code == 2
        err = capsys.readouterr().err
        assert flag in err
        assert "--workspace" in err


def test_removed_home_env_vars_fail_loudly(tmp_path: Path, monkeypatch: Any) -> None:
    _fake_user(tmp_path, monkeypatch)
    for name in ("YORA_HOME", "TRELLIS_HOME"):
        monkeypatch.setenv(name, str(tmp_path / "old-workspace"))
        with pytest.raises(runtime.DataDirectoryError, match="YORA_WORKSPACE"):
            runtime.resolve_paths()
        monkeypatch.delenv(name)


def test_removed_data_home_config_key_fails_loudly(
    tmp_path: Path, monkeypatch: Any
) -> None:
    from trellis.kernel.errors import ConfigInvalidError

    _fake_user(tmp_path, monkeypatch)
    options = app.parse_argv(
        ["--workspace", str(tmp_path / "ws"), "--set", "data.home=/tmp/old"]
    )
    paths = app.resolve_options_paths(options)
    with pytest.raises(ConfigInvalidError, match="data.workspace"):
        app.build_config(paths, options)


def test_health_exposes_workspace_paths(tmp_path: Path) -> None:
    home = tmp_path / "health-workspace"
    launcher = boot_app(home)
    try:
        payload = AppClient(launcher.port).get("/api/health").json
        assert payload["home_dir"] == str(home)
        assert payload["data_dir"] == str(home)
        assert payload["plugins_dir"] == str(home / "plugins")
        assert payload["plugin_data_dir"] == str(home / "plugin-data")
    finally:
        launcher.stop()


def test_app_options_helper_uses_workspace(tmp_path: Path) -> None:
    options = app_options(tmp_path / "helper-workspace")
    assert options.workspace == str(tmp_path / "helper-workspace")
