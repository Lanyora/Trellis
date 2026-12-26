"""``ctx.config`` contract tests: layering, strict patch, atomic writes, schema."""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace

import pytest
import yaml
from pydantic import BaseModel, ConfigDict, Field

from trellis.kernel.errors import (
    ConfigInvalidError,
    ConfigVersionError,
    UnknownEntityError,
)
from trellis.services.config import (
    MASK,
    ConfigLayer,
    DefaultConfigService,
    cli_layer_from_argv,
    mask_model_payload,
)

DEFAULTS_DOC = {
    "schema_version": 1,
    "server": {"host": "127.0.0.1", "port": 47600, "port_scan_limit": 100, "token": None},
    "data": {"workspace": None, "portable": None},
    "logging": {"level": "info", "file": True},
    "disabled": [],
    "insert": [],
    "plugins": {"acme.demo": {"theme": "defaults-theme", "mode": "dark"}},
}


class DemoConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")

    theme: str = "default"
    mode: str = "auto"
    token: str = Field("", repr=False)
    port: int = Field(1, json_schema_extra={"restart_required": True})


def _write(path: Path, document: object) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(yaml.safe_dump(document, allow_unicode=True, sort_keys=False), encoding="utf-8")


@pytest.fixture
def env(tmp_path: Path) -> SimpleNamespace:
    data_dir = tmp_path / "data"
    data_dir.mkdir(parents=True, exist_ok=True)
    return SimpleNamespace(
        data_dir=data_dir,
        defaults=tmp_path / "launcher.default.yml",
        profile=data_dir / "launcher.yml",
        user=data_dir / "launcher.local.yml",
    )


def build_service(
    env: SimpleNamespace,
    *,
    defaults: dict | None = None,
    profile: dict | None = None,
    user: dict | None = None,
    cli: dict | None = None,
    model: type[BaseModel] | None = None,
) -> DefaultConfigService:
    _write(env.defaults, DEFAULTS_DOC if defaults is None else defaults)
    if profile is not None:
        _write(env.profile, profile)
    if user is not None:
        _write(env.user, user)
    service = DefaultConfigService(env.data_dir, defaults_path=env.defaults, cli=cli)
    if model is not None:
        service.register_config_model("acme.demo", model)
    return service


# ── bundled defaults ─────────────────────────────────────────────────────────


def test_bundled_defaults_file_exists_and_is_valid() -> None:
    from trellis.services.config import CONFIG_SCHEMA_VERSION, bundled_defaults_path

    path = bundled_defaults_path()
    assert path.is_file(), f"missing bundled defaults: {path}"
    document = yaml.safe_load(path.read_text(encoding="utf-8"))
    assert document["schema_version"] == CONFIG_SCHEMA_VERSION
    assert document["server"]["host"] == "127.0.0.1"
    assert document["server"]["port"] == 47600
    assert document["data"]["portable"] is None
    assert document["logging"]["level"] == "info"
    assert isinstance(document["plugins"], dict)


# ── layering ────────────────────────────────────────────────────────────────


def test_layers_compose_in_priority_order(env: SimpleNamespace) -> None:
    service = build_service(
        env,
        profile={"schema_version": 1, "server": {"port": 48000}},
        user={"schema_version": 1, "server": {"port": 49000}},
        cli={"server": {"port": 50000}},
    )
    assert service.effective().server.port == 50000
    dump = service.dump()
    assert [source.layer for source in dump.sources] == [
        ConfigLayer.DEFAULTS,
        ConfigLayer.PROFILE,
        ConfigLayer.USER,
        ConfigLayer.CLI,
    ]
    assert [source.exists for source in dump.sources] == [True, True, True, True]
    assert dump.sources[-1].path is None


def test_scalar_sections_merge_per_key(env: SimpleNamespace) -> None:
    service = build_service(env, profile={"schema_version": 1, "server": {"port": 48123}})
    effective = service.effective()
    assert effective.server.port == 48123
    assert effective.server.host == "127.0.0.1", "later layer must not wipe untouched keys"


def test_plugin_config_is_replaced_whole_not_deep_merged(env: SimpleNamespace) -> None:
    service = build_service(
        env,
        profile={"schema_version": 1, "plugins": {"acme.demo": {"theme": "profile-theme"}}},
        model=DemoConfig,
    )
    config = service.plugin("acme.demo")
    assert config["theme"] == "profile-theme"
    assert config["mode"] == "auto", "mode must fall back to the model default, not defaults.dark"
    assert service.layer_of("acme.demo") is ConfigLayer.PROFILE


def test_plugin_origin_tracks_the_winning_layer(env: SimpleNamespace) -> None:
    service = build_service(
        env,
        profile={"schema_version": 1, "plugins": {"acme.demo": {"theme": "p"}}},
        user={"schema_version": 1, "plugins": {"acme.demo": {"theme": "u"}}},
    )
    assert service.layer_of("acme.demo") is ConfigLayer.USER
    assert service.dump().plugin_origin["acme.demo"] is ConfigLayer.USER


def test_unknown_plugin_layer_defaults_to_defaults(env: SimpleNamespace) -> None:
    service = build_service(env)
    assert service.layer_of("unknown.plugin") is ConfigLayer.DEFAULTS
    assert service.plugin("unknown.plugin") == {}


def test_disabled_is_a_union_across_layers(env: SimpleNamespace) -> None:
    service = build_service(
        env,
        defaults={**DEFAULTS_DOC, "disabled": ["core.folders"]},
        profile={"schema_version": 1, "disabled": ["acme.a"]},
        user={"schema_version": 1, "disabled": ["acme.b", "acme.a"]},
    )
    assert service.effective().disabled == ["core.folders", "acme.a", "acme.b"]


def test_insert_appends_and_same_id_replaces(env: SimpleNamespace) -> None:
    service = build_service(
        env,
        defaults={
            **DEFAULTS_DOC,
            "insert": [{"id": "acme.up", "module": "acme.up", "config": {"a": 1}}],
        },
        profile={
            "schema_version": 1,
            "insert": [
                {"id": "acme.up", "module": "acme.up.v2"},
                {"id": "acme.other", "module": "acme.other"},
            ],
        },
    )
    insert = service.effective().insert
    assert [entry.id for entry in insert] == ["acme.up", "acme.other"], "same id stays in place"
    assert insert[0].module == "acme.up.v2", "later layer replaces the entry"
    assert insert[1].module == "acme.other"


# ── validation ──────────────────────────────────────────────────────────────


def test_schema_version_mismatch_raises_config_version_error(env: SimpleNamespace) -> None:
    with pytest.raises(ConfigVersionError) as info:
        build_service(env, profile={"schema_version": 2})
    assert info.value.details.get("pointer") == "/schema_version"
    assert "2" in str(info.value)


def test_schema_version_must_be_an_integer(env: SimpleNamespace) -> None:
    with pytest.raises(ConfigVersionError):
        build_service(env, user={"schema_version": "1"})


def test_unknown_top_level_key_is_rejected_with_pointer(env: SimpleNamespace) -> None:
    with pytest.raises(ConfigInvalidError) as info:
        build_service(env, profile={"schema_version": 1, "servers": {}})
    assert info.value.details.get("pointer") == "/servers"
    assert info.value.details.get("layer") == "profile"


def test_invalid_yaml_is_reported_with_the_file(env: SimpleNamespace) -> None:
    env.profile.parent.mkdir(parents=True, exist_ok=True)
    env.profile.write_text("server: [unclosed\n", encoding="utf-8")
    _write(env.defaults, DEFAULTS_DOC)
    with pytest.raises(ConfigInvalidError) as info:
        DefaultConfigService(env.data_dir, defaults_path=env.defaults)
    assert info.value.details.get("layer") == "profile"
    assert str(env.profile) in str(info.value)


def test_unknown_field_in_section_is_rejected(env: SimpleNamespace) -> None:
    with pytest.raises(ConfigInvalidError) as info:
        build_service(env, profile={"schema_version": 1, "server": {"bogus": 1}})
    assert info.value.details.get("pointer") == "/server/bogus"


def test_plugin_section_must_be_a_mapping(env: SimpleNamespace) -> None:
    with pytest.raises(ConfigInvalidError) as info:
        build_service(env, profile={"schema_version": 1, "plugins": ["acme.demo"]})
    assert info.value.details.get("pointer") == "/plugins"


def test_invalid_plugin_id_in_config_is_rejected(env: SimpleNamespace) -> None:
    with pytest.raises(ConfigInvalidError) as info:
        build_service(env, profile={"schema_version": 1, "plugins": {"Acme Demo": {}}})
    assert info.value.details.get("pointer", "").startswith("/plugins")


def test_plugin_config_is_validated_against_its_model(env: SimpleNamespace) -> None:
    service = build_service(
        env,
        profile={"schema_version": 1, "plugins": {"acme.demo": {"bogus": 1}}},
        model=DemoConfig,
    )
    with pytest.raises(ConfigInvalidError) as info:
        service.plugin("acme.demo")
    assert info.value.details.get("pointer") == "/bogus"


# ── writing ─────────────────────────────────────────────────────────────────


def test_set_plugin_writes_atomically_and_replaces_whole_config(env: SimpleNamespace) -> None:
    service = build_service(env, model=DemoConfig)
    change = service.set_plugin("acme.demo", {"theme": "user-theme", "mode": "light"})
    assert change.applied is True
    assert change.saved_path == str(env.user)
    assert service.plugin("acme.demo")["theme"] == "user-theme"
    assert service.layer_of("acme.demo") is ConfigLayer.USER

    leftovers = [item.name for item in env.data_dir.iterdir() if item.name.endswith(".tmp")]
    assert leftovers == [], "the atomic write must not leave temp files behind"

    text = env.user.read_text(encoding="utf-8")
    assert "\r\n" not in text, "configuration is written with newline='\\n'"
    document = yaml.safe_load(text)
    assert document["schema_version"] == 1
    assert document["plugins"]["acme.demo"]["theme"] == "user-theme"


def test_set_plugin_is_not_a_merge(env: SimpleNamespace) -> None:
    service = build_service(env, model=DemoConfig)
    service.set_plugin("acme.demo", {"theme": "first", "mode": "light"})
    service.set_plugin("acme.demo", {"theme": "second"})
    config = service.plugin("acme.demo")
    assert config["theme"] == "second"
    assert config["mode"] == "auto", "omitted fields fall back to defaults, not to old values"


def test_set_plugin_invalid_config_does_not_touch_disk(env: SimpleNamespace) -> None:
    service = build_service(env, model=DemoConfig)
    before = env.user.read_bytes() if env.user.exists() else None
    before_effective = service.plugin("acme.demo")

    with pytest.raises(ConfigInvalidError) as info:
        service.set_plugin("acme.demo", {"bogus": True})
    assert info.value.details.get("pointer") == "/bogus"

    after = env.user.read_bytes() if env.user.exists() else None
    assert after == before
    assert service.plugin("acme.demo") == before_effective


def test_set_plugin_reports_restart_required_fields(env: SimpleNamespace) -> None:
    service = build_service(env, model=DemoConfig)
    change = service.set_plugin("acme.demo", {"port": 9999})
    assert change.restart_required is True
    assert any("port" in warning for warning in change.warnings)
    assert service.plugin("acme.demo")["port"] == 9999


def test_set_plugin_without_save_keeps_the_file_untouched(env: SimpleNamespace) -> None:
    service = build_service(env, model=DemoConfig)
    change = service.set_plugin("acme.demo", {"theme": "memory"}, save=False)
    assert change.saved_path is None
    assert service.plugin("acme.demo")["theme"] == "memory"
    assert not env.user.exists()


def test_reset_plugin_falls_back_to_defaults(env: SimpleNamespace) -> None:
    service = build_service(env, model=DemoConfig)
    service.set_plugin("acme.demo", {"theme": "user-theme"})
    assert service.plugin("acme.demo")["theme"] == "user-theme"

    change = service.reset_plugin("acme.demo")
    assert change.applied is True
    assert service.plugin("acme.demo")["theme"] == "defaults-theme"
    assert service.layer_of("acme.demo") is ConfigLayer.DEFAULTS
    assert "plugins" not in (yaml.safe_load(env.user.read_text(encoding="utf-8")) or {})


def test_set_plugin_enabled_manages_the_user_disabled_union(env: SimpleNamespace) -> None:
    service = build_service(env, model=DemoConfig)
    disabled = service.set_plugin_enabled("acme.demo", False)
    assert disabled.applied is True
    assert "acme.demo" in service.effective().disabled

    enabled = service.set_plugin_enabled("acme.demo", True)
    assert enabled.applied is True
    assert "acme.demo" not in service.effective().disabled


def test_enabling_warns_when_a_lower_layer_still_disables(env: SimpleNamespace) -> None:
    service = build_service(
        env,
        profile={"schema_version": 1, "disabled": ["acme.demo"]},
        model=DemoConfig,
    )
    change = service.set_plugin_enabled("acme.demo", True)
    assert any("still disabled" in warning for warning in change.warnings)
    assert "acme.demo" in service.effective().disabled


# ── reload ──────────────────────────────────────────────────────────────────


def test_reload_keeps_previous_values_when_a_layer_breaks(env: SimpleNamespace) -> None:
    service = build_service(env, profile={"schema_version": 1, "server": {"port": 48001}})
    assert service.effective().server.port == 48001

    env.user.write_text("schema_version: 99\n", encoding="utf-8")
    with pytest.raises(ConfigVersionError):
        service.reload()
    assert service.effective().server.port == 48001, "a broken layer must not apply half-way"


def test_reload_picks_up_new_layer_content(env: SimpleNamespace) -> None:
    service = build_service(env)
    assert service.effective().server.port == 47600
    _write(env.user, {"schema_version": 1, "server": {"port": 47777}})
    service.reload()
    assert service.effective().server.port == 47777


# ── dump / schema / masking ─────────────────────────────────────────────────


def test_dump_masks_the_server_token(env: SimpleNamespace) -> None:
    service = build_service(env, profile={"schema_version": 1, "server": {"token": "s3cret"}})
    dump = service.dump()
    assert dump.values["server"]["token"] == MASK
    assert "s3cret" not in yaml.safe_dump(dump.values)


def test_masked_plugin_config_hides_repr_false_fields(env: SimpleNamespace) -> None:
    service = build_service(env, model=DemoConfig)
    service.set_plugin("acme.demo", {"theme": "x", "token": "top-secret"})
    masked = service.masked_plugin_config("acme.demo")
    assert masked["token"] == MASK
    assert masked["theme"] == "x"
    assert service.plugin("acme.demo")["token"] == "top-secret"


def test_mask_model_payload_only_masks_declared_secrets() -> None:
    payload = {"theme": "t", "token": "secret"}
    assert mask_model_payload(DemoConfig, payload) == {"theme": "t", "token": MASK}


def test_schema_exports_top_level_and_plugin_models(env: SimpleNamespace) -> None:
    service = build_service(env, model=DemoConfig)
    top = service.schema()
    assert {"server", "data", "logging", "disabled", "insert"} <= set(top["properties"])
    assert top["$schema"].endswith("2020-12/schema")

    server_schema = top["properties"]["server"]
    if "$ref" in server_schema:
        server_schema = top["$defs"][server_schema["$ref"].rsplit("/", 1)[-1]]
    assert server_schema["properties"]["port"]["restart_required"] is True

    plugin_schema = service.schema("acme.demo")
    assert set(plugin_schema["properties"]) == {"theme", "mode", "token", "port"}

    with pytest.raises(UnknownEntityError):
        service.schema("unknown.plugin")


def test_dump_reports_paths_and_origins(env: SimpleNamespace) -> None:
    service = build_service(env, profile={"schema_version": 1, "plugins": {"acme.demo": {}}})
    dump = service.dump()
    paths = {source.layer: source.path for source in dump.sources}
    assert paths[ConfigLayer.DEFAULTS] == str(env.defaults)
    assert paths[ConfigLayer.PROFILE] == str(env.profile)
    assert paths[ConfigLayer.USER] == str(env.user)
    assert dump.plugin_origin["acme.demo"] is ConfigLayer.PROFILE


def test_path_of_cli_layer_has_no_file(env: SimpleNamespace) -> None:
    service = build_service(env)
    with pytest.raises(ValueError):
        service.path_of(ConfigLayer.CLI)
    assert service.path_of(ConfigLayer.USER) == env.user


# ── CLI layer ───────────────────────────────────────────────────────────────


def test_cli_layer_from_argv() -> None:
    layer = cli_layer_from_argv(
        ["--port", "50000", "--host", "127.0.0.1", "--set", "logging.level=debug", "--portable"]
    )
    assert layer["server"]["port"] == 50000
    assert layer["logging"]["level"] == "debug"
    assert layer["data"]["portable"] is True


def test_cli_layer_can_replace_a_plugin_config() -> None:
    layer = cli_layer_from_argv(["--set", "plugins.acme.demo.theme=cli-theme"])
    assert layer["plugins"]["acme.demo"]["theme"] == "cli-theme"


def test_cli_layer_wins_over_files(env: SimpleNamespace) -> None:
    service = build_service(
        env,
        profile={"schema_version": 1, "server": {"port": 48000}},
        cli=cli_layer_from_argv(["--port", "50123"]),
    )
    assert service.effective().server.port == 50123
    assert service.layer_of("acme.demo") is ConfigLayer.DEFAULTS


def test_cli_unknown_top_level_key_is_rejected(env: SimpleNamespace) -> None:
    _write(env.defaults, DEFAULTS_DOC)
    with pytest.raises(ConfigInvalidError):
        DefaultConfigService(env.data_dir, defaults_path=env.defaults, cli={"bogus": 1})
