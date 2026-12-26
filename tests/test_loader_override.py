"""Loader lifecycle + service override tests.

Covers ``docs/architecture.md`` §3.4/§10, ``docs/plugin-api.md`` §5–§7 and the
``ctx.plugins`` behaviours required by ``docs/ctx-contracts.md`` §3.
"""

from __future__ import annotations

import threading
from pathlib import Path

import pytest

from support import PluginFactory, make_kernel
from trellis.kernel.context import Context
from trellis.kernel.errors import ConfigInvalidError, PluginRequiredError, UnknownEntityError
from trellis.kernel.loader import DEFAULT_REQUIRED_IDS, Loader, PluginEntry
from trellis.kernel.plugin import current_platform
from trellis.services import plugins as plugins_service
from trellis.services.config import ConfigLayer
from trellis.services.plugins import PluginState


def entries_for(*pairs: tuple[str, Path]) -> list[PluginEntry]:
    return [PluginEntry(id=plugin_id, module=str(path), source="insert") for plugin_id, path in pairs]


def other_platform() -> str:
    for candidate in ("linux", "darwin", "windows"):
        if candidate != current_platform():
            return candidate
    return "linux"  # pragma: no cover - unreachable


def test_default_required_ids_contain_only_plugins_the_base_ships() -> None:
    """Integration-package ids must not be hard-coded in the base.

    Another distribution declares its own requiredness with
    ``plugins.<id>.required: true``; renaming one of its ids must not silently
    drop it from the base's required set.
    """
    assert frozenset({"baseui", "core.themes"}) == DEFAULT_REQUIRED_IDS


# ── ordering ────────────────────────────────────────────────────────────────


def test_loader_applies_providers_before_consumers(plugin_factory: PluginFactory, tmp_path: Path) -> None:
    provider = plugin_factory("core.items", key="items", priority=0)
    consumer = plugin_factory("baseui", key="webui", inject=("items",), priority=0)
    kernel = make_kernel(tmp_path / "k", plugins=[("core.items", provider), ("baseui", consumer)])
    try:
        first = kernel.loader.load_order("core.items")
        second = kernel.loader.load_order("baseui")
        assert first < second, "inject creates a hard ordering constraint"
        assert kernel.manager.get("baseui").state is PluginState.ACTIVE
    finally:
        kernel.close()


def test_load_order_is_deterministic_for_the_same_set(plugin_factory: PluginFactory, tmp_path: Path) -> None:
    paths = [
        ("acme.b", plugin_factory("acme.b", key="demo.b", priority=5)),
        ("acme.a", plugin_factory("acme.a", key="demo.a", priority=5)),
        ("acme.c", plugin_factory("acme.c", key="demo.c", priority=50)),
    ]
    first = make_kernel(tmp_path / "one")
    second = make_kernel(tmp_path / "two")
    try:
        first.loader.apply_all(entries_for(*paths))
        second.loader.apply_all(entries_for(*paths))
        first_order = [record.id for record in first.manager.list()]
        second_order = [record.id for record in second.manager.list()]
        assert first_order == second_order
        # higher priority loads first; ties fall back to the id
        assert first_order[0] == "acme.c"
    finally:
        first.close()
        second.close()


def test_loader_detects_dependency_cycles(plugin_factory: PluginFactory, tmp_path: Path) -> None:
    a = plugin_factory("acme.a", key="demo.a", inject=("demo.b",))
    b = plugin_factory("acme.b", key="demo.b", inject=("demo.a",))
    kernel = make_kernel(tmp_path / "k", plugins=[("acme.a", a), ("acme.b", b)])
    try:
        for plugin_id in ("acme.a", "acme.b"):
            record = kernel.manager.get(plugin_id)
            assert record.state is PluginState.FAILED
            assert record.error is not None
            assert record.error.code == "dependency_cycle"
        events = [item for item in kernel.ctx.diagnostics() if item["code"] == "dependency_cycle"]
        assert len(events) == 2
    finally:
        kernel.close()


def test_missing_dependency_marks_waiting_and_recovers(plugin_factory: PluginFactory, tmp_path: Path) -> None:
    # ``acme.broken`` provides demo.b but fails to import, so ``acme.consumer`` waits.
    broken = plugin_factory("acme.broken", key="demo.b")
    broken.write_text("this is not valid python !!!", encoding="utf-8")
    consumer = plugin_factory("acme.consumer", key="consumer", inject=("demo.b",))
    kernel = make_kernel(tmp_path / "k", plugins=[("acme.broken", broken), ("acme.consumer", consumer)])
    try:
        assert kernel.manager.get("acme.broken").state is PluginState.FAILED
        assert kernel.manager.get("acme.consumer").state is PluginState.WAITING
        assert kernel.loader.waiting_for("acme.consumer") == ("demo.b",)

        # Repair the provider in place and reload it: the consumer must activate.
        fixed = plugin_factory("acme.broken", key="demo.b", filename="acme_broken_fixed.py")
        broken.write_text(fixed.read_text(encoding="utf-8"), encoding="utf-8")
        assert kernel.loader.reload("acme.broken") is True
        kernel.loader.refresh_waiting()
        assert kernel.manager.get("acme.consumer").state is PluginState.ACTIVE
        assert kernel.ctx.get("consumer") is not None
    finally:
        kernel.close()


def test_failed_plugin_is_isolated_from_its_siblings(plugin_factory: PluginFactory, tmp_path: Path) -> None:
    good = plugin_factory("acme.good", key="demo.good")
    bad = plugin_factory("acme.bad", key="demo.bad", apply_body='    raise RuntimeError("boom")')
    kernel = make_kernel(tmp_path / "k", plugins=[("acme.good", good), ("acme.bad", bad)])
    try:
        assert kernel.manager.get("acme.good").state is PluginState.ACTIVE
        bad_record = kernel.manager.get("acme.bad")
        assert bad_record.state is PluginState.FAILED
        assert bad_record.error is not None and bad_record.error.code == "plugin_apply"
        assert "boom" in bad_record.error.message
        assert kernel.ctx.get("demo.good") is not None
        assert kernel.ctx.get("demo.bad") is None
    finally:
        kernel.close()


def test_apply_failure_rolls_back_registrations(plugin_factory: PluginFactory, tmp_path: Path) -> None:
    path = plugin_factory(
        "acme.leaky",
        key="demo.leaky",
        apply_body=(
            '    ctx.provide("demo.leaky", service, priority=0)\n'
            '    ctx.on("app/ready", lambda payload: None)\n'
            '    raise RuntimeError("late failure")'
        ),
    )
    kernel = make_kernel(tmp_path / "k", plugins=[("acme.leaky", path)])
    try:
        assert kernel.manager.get("acme.leaky").state is PluginState.FAILED
        assert kernel.ctx.get("demo.leaky") is None, "a failed apply must roll back its provides"
        assert kernel.ctx.has_listeners("app/ready") is False
    finally:
        kernel.close()


# ── gates ───────────────────────────────────────────────────────────────────


def test_platform_gate_marks_plugin_disabled(plugin_factory: PluginFactory, tmp_path: Path) -> None:
    path = plugin_factory("acme.mac", key="demo.mac", platforms=(other_platform(),))
    kernel = make_kernel(tmp_path / "k", plugins=[("acme.mac", path)])
    try:
        record = kernel.manager.get("acme.mac")
        assert record.state is PluginState.DISABLED
        assert record.error is None
        diagnostics = [item["code"] for item in kernel.ctx.diagnostics("acme.mac")]
        assert "unsupported_platform" in diagnostics
    finally:
        kernel.close()


def test_requires_launcher_gate_fails_with_incompatible(plugin_factory: PluginFactory, tmp_path: Path) -> None:
    path = plugin_factory("acme.future", key="demo.future", requires_launcher=">=9.0.0")
    kernel = make_kernel(tmp_path / "k", plugins=[("acme.future", path)], launcher_version="0.1.0")
    try:
        record = kernel.manager.get("acme.future")
        assert record.state is PluginState.FAILED
        assert record.error is not None and record.error.code == "incompatible"
        assert record.version_compatible is False
    finally:
        kernel.close()


def test_disabled_list_is_honoured_at_startup(plugin_factory: PluginFactory, tmp_path: Path) -> None:
    path = plugin_factory("acme.off", key="demo.off")
    kernel = make_kernel(tmp_path / "k", plugins=None)
    try:
        kernel.config.set_plugin_enabled("acme.off", False)
        kernel.loader.apply_all(entries_for(("acme.off", path)))
        record = kernel.manager.get("acme.off")
        assert record.state is PluginState.DISABLED
        assert record.enabled is False
        assert kernel.ctx.get("demo.off") is None
    finally:
        kernel.close()


def test_invalid_plugin_config_fails_the_plugin(plugin_factory: PluginFactory, tmp_path: Path) -> None:
    path = plugin_factory("acme.cfg", key="demo.cfg", config_fields="    mode: str = 'auto'")
    kernel = make_kernel(tmp_path / "k")
    try:
        # Persist an unknown field before the plugin's Config model is known.
        kernel.config.set_plugin("acme.cfg", {"bogus": True}, save=False)
        kernel.loader.apply_all(entries_for(("acme.cfg", path)))
        record = kernel.manager.get("acme.cfg")
        assert record.state is PluginState.FAILED
        assert record.error is not None and record.error.code == "config_invalid"
    finally:
        kernel.close()


# ── override election ───────────────────────────────────────────────────────


def test_priority_wins_and_losers_stay_mounted(plugin_factory: PluginFactory, tmp_path: Path) -> None:
    low = plugin_factory("acme.lowui", key="webui", priority=0)
    high = plugin_factory("acme.highui", key="webui", priority=1000)
    kernel = make_kernel(tmp_path / "k", plugins=[("acme.lowui", low), ("acme.highui", high)])
    try:
        services = kernel.manager.services().services
        assert services["webui"].winner == "acme.highui"
        assert kernel.manager.get("acme.lowui").state is PluginState.OVERRIDDEN
        assert kernel.manager.get("acme.highui").state is PluginState.ACTIVE

        low_record = kernel.manager.get("acme.lowui")
        assert low_record.overridden_keys == ["webui"]
        assert low_record.overridden_by == "acme.highui"
        assert low_record.winning_keys == []
        high_record = kernel.manager.get("acme.highui")
        assert high_record.winning_keys == ["webui"]
        assert high_record.overrides == ["acme.lowui"]

        # The loser is still mounted: its effect stack and listeners stay alive.
        assert "acme.lowui" in kernel.loader.plugin_ids()
    finally:
        kernel.close()


def test_override_chain_is_sorted_and_explained(plugin_factory: PluginFactory, tmp_path: Path) -> None:
    entries = [
        ("acme.lowui", plugin_factory("acme.lowui", key="webui", priority=0)),
        ("acme.highui", plugin_factory("acme.highui", key="webui", priority=1000)),
    ]
    kernel = make_kernel(tmp_path / "k", plugins=entries)
    try:
        chain = kernel.manager.override_chain("webui")
        assert [entry.plugin_id for entry in chain] == ["acme.highui", "acme.lowui"]
        assert [entry.state for entry in chain] == ["active", "overridden"]
        assert chain[1].overridden_by == "acme.highui"
        assert chain[1].reason in ("higher_priority", "tie_first_loaded")
        assert all(entry.since.endswith("Z") for entry in chain)
        assert set(kernel.manager.override_chains()) == {"webui"}
        assert kernel.manager.override_chain("unknown.key") == []
    finally:
        kernel.close()


def test_equal_priority_warns_and_first_loaded_wins(plugin_factory: PluginFactory, tmp_path: Path) -> None:
    first = plugin_factory("acme.aaa", key="webui", priority=0)
    second = plugin_factory("acme.zzz", key="webui", priority=0)
    kernel = make_kernel(tmp_path / "k", plugins=[("acme.aaa", first), ("acme.zzz", second)])
    try:
        assert kernel.manager.services().services["webui"].winner == "acme.aaa"
        diagnostics = kernel.manager.get("acme.zzz").diagnostics
        assert any(item.code == "W-AMBIGUOUS-PRIORITY" and item.level == "warning" for item in diagnostics)
        chain = kernel.manager.override_chain("webui")
        assert chain[1].reason == "tie_first_loaded"
    finally:
        kernel.close()


def test_disabling_the_winner_falls_back_without_restart(plugin_factory: PluginFactory, tmp_path: Path) -> None:
    low = plugin_factory("acme.lowui", key="webui", priority=0)
    high = plugin_factory("acme.highui", key="webui", priority=1000)
    kernel = make_kernel(tmp_path / "k", plugins=[("acme.lowui", low), ("acme.highui", high)])
    try:
        winner = kernel.ctx.get("webui")
        assert winner is not None
        result = kernel.manager.disable("acme.highui")

        assert result.applied is True
        assert result.state is PluginState.DISABLED
        assert result.restart_required is False
        assert kernel.manager.services().services["webui"].winner == "acme.lowui"
        fallback = kernel.ctx.get("webui")
        assert fallback is not None and fallback is not winner
        assert kernel.manager.get("acme.lowui").state is PluginState.ACTIVE

        chain = kernel.manager.override_chain("webui")
        assert [entry.plugin_id for entry in chain] == ["acme.lowui"]
        assert chain[0].reason == "winner_disabled"

        re_enabled = kernel.manager.enable("acme.highui")
        assert re_enabled.applied is True
        assert kernel.manager.services().services["webui"].winner == "acme.highui"
        assert kernel.ctx.get("webui") is not None

        kernel.manager.disable("acme.highui")
        assert kernel.ctx.get("webui") is fallback, "the runner-up is never re-mounted"
    finally:
        kernel.close()


def test_disabling_the_only_ui_provider_is_refused(plugin_factory: PluginFactory, tmp_path: Path) -> None:
    """baseui 0.8.1: the last enabled ``webui`` provider cannot be switched off."""
    path = plugin_factory("baseui", key="webui", priority=0)
    kernel = make_kernel(tmp_path / "k", plugins=[("baseui", path)])
    try:
        with pytest.raises(PluginRequiredError) as info:
            kernel.manager.disable("baseui")
        assert info.value.code == "plugin_required"
        assert info.value.details["reason"] == "only_ui_provider"
        assert info.value.details["plugin_id"] == "baseui"
        # Nothing changed: the UI provider is still active and serving.
        assert kernel.manager.get("baseui").state is PluginState.ACTIVE
        assert kernel.manager.get("baseui").enabled is True
        assert kernel.ctx.get("webui") is not None
    finally:
        kernel.close()


def test_disable_is_allowed_once_a_replacement_ui_is_enabled(
    plugin_factory: PluginFactory, tmp_path: Path
) -> None:
    low = plugin_factory("acme.lowui", key="webui", priority=0)
    high = plugin_factory("acme.highui", key="webui", priority=1000)
    kernel = make_kernel(tmp_path / "k", plugins=[("acme.lowui", low), ("acme.highui", high)])
    try:
        # Two enabled providers: disabling one is safe (the other keeps serving)…
        result = kernel.manager.disable("acme.highui")
        assert result.applied is True
        assert kernel.manager.services().services["webui"].winner == "acme.lowui"
        # …but the remaining one is now the only provider and becomes protected.
        with pytest.raises(PluginRequiredError):
            kernel.manager.disable("acme.lowui")
        assert kernel.manager.get("acme.lowui").state is PluginState.ACTIVE
    finally:
        kernel.close()


def test_concurrent_disables_cannot_remove_every_ui_provider(
    plugin_factory: PluginFactory,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The "somebody else still provides webui" check has to be serialised.

    Two disables that both read the provider list before either writes can each
    see two providers and then switch both off, leaving the app without any UI
    and no way back through the page.

    The write path is gated until *both* guards have read, so the interleaving is
    deterministic instead of timing-dependent: with the guard outside the write
    lock both reads happen first and both plugins end up disabled; with the guard
    inside it the second thread cannot reach the read at all, the gate times out,
    and the second disable is refused.
    """
    low = plugin_factory("acme.lowui", key="webui", priority=0)
    high = plugin_factory("acme.highui", key="webui", priority=1000)
    kernel = make_kernel(tmp_path / "k", plugins=[("acme.lowui", low), ("acme.highui", high)])
    manager = kernel.manager
    # This test isolates the UI-provider guard, whose gate below waits 2s; give
    # the second disable time to reach the guard instead of failing as busy.
    monkeypatch.setattr(plugins_service, "_WRITE_LOCK_TIMEOUT_S", 5.0)
    original_list = manager.list
    original_config = manager._config
    both_starting = threading.Barrier(2, timeout=5.0)
    read_lock = threading.Lock()
    reads = 0
    both_read = threading.Event()

    def counting_list():
        nonlocal reads
        records = original_list()
        with read_lock:
            reads += 1
            if reads >= 2:
                both_read.set()
        return records

    class _GatedConfig:
        """Holds the first write back until both guards have read (or time out)."""

        def __init__(self, inner: object) -> None:
            self._inner = inner

        def set_plugin_enabled(self, *args: object, **kwargs: object) -> object:
            both_read.wait(timeout=2.0)
            return self._inner.set_plugin_enabled(*args, **kwargs)  # type: ignore[attr-defined]

        def __getattr__(self, name: str) -> object:
            return getattr(self._inner, name)

    gated = _GatedConfig(original_config())
    outcomes: dict[str, str] = {}

    def disable(plugin_id: str) -> None:
        both_starting.wait()
        try:
            manager.disable(plugin_id)
        except PluginRequiredError:
            outcomes[plugin_id] = "refused"
        except BaseException as exc:
            outcomes[plugin_id] = f"error:{type(exc).__name__}"
        else:
            outcomes[plugin_id] = "disabled"

    try:
        monkeypatch.setattr(manager, "list", counting_list)
        monkeypatch.setattr(manager, "_config", lambda: gated)
        threads = [
            threading.Thread(target=disable, args=(plugin_id,), daemon=True)
            for plugin_id in ("acme.lowui", "acme.highui")
        ]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(timeout=15.0)
            assert not thread.is_alive(), "disable() never settled"

        assert sorted(outcomes.values()) == ["disabled", "refused"], outcomes
        assert kernel.ctx.get("webui") is not None, "the app lost its last UI provider"
    finally:
        kernel.close()


def test_dispose_all_removes_services_in_reverse_load_order(
    plugin_factory: PluginFactory, tmp_path: Path
) -> None:
    entries = [
        ("acme.one", plugin_factory("acme.one", key="demo.one", priority=0)),
        ("acme.two", plugin_factory("acme.two", key="demo.two", priority=0)),
        ("acme.three", plugin_factory("acme.three", key="demo.three", priority=0)),
    ]
    kernel = make_kernel(tmp_path / "k", plugins=entries)
    order: list[str] = []
    kernel.ctx.on("plugin/state", lambda payload: order.append(payload["plugin_id"]))
    expected = list(reversed(kernel.loader.plugin_ids()))
    try:
        report = kernel.loader.dispose_all()
        assert report.ok is True
        assert kernel.ctx.wait_idle("app", 5), "state notifications did not drain"
        assert order == expected, "disposal is reverse load order"
        for key in ("demo.one", "demo.two", "demo.three"):
            assert kernel.ctx.get(key) is None
            assert key not in kernel.ctx.services()
    finally:
        kernel.close()


# ── manager surface ─────────────────────────────────────────────────────────


def test_plugin_record_shape(plugin_factory: PluginFactory, tmp_path: Path) -> None:
    path = plugin_factory(
        "acme.demo",
        key="demo",
        priority=100,
        config_fields="    token: str = Field('', repr=False)",
    )
    kernel = make_kernel(tmp_path / "k", plugins=[("acme.demo", path)])
    try:
        record = kernel.manager.get("acme.demo")
        assert record.id == "acme.demo"
        assert record.version == "1.0.0"
        assert record.provides == ["demo"]
        assert record.priority == 100
        assert record.source == "insert"
        assert record.module == str(path)
        assert record.enabled is True
        assert record.state is PluginState.ACTIVE
        assert record.config_layer is ConfigLayer.DEFAULTS
        assert record.config_schema["properties"].keys() >= {"label", "token"}
        assert record.config == {"label": "acme.demo", "token": "***"}, "secret fields are masked"

        listed = kernel.manager.list()
        assert [item.id for item in listed] == [record.id]
        assert kernel.manager.counts()["active"] == 1
    finally:
        kernel.close()


def test_unknown_plugin_raises_unknown_entity(plugin_factory: PluginFactory, tmp_path: Path) -> None:
    kernel = make_kernel(tmp_path / "k")
    try:
        with pytest.raises(UnknownEntityError) as info:
            kernel.manager.get("ghost")
        assert info.value.details.get("code") == "unknown_plugin"
        for call in (
            lambda: kernel.manager.enable("ghost"),
            lambda: kernel.manager.disable("ghost"),
            lambda: kernel.manager.set_config("ghost", {}),
            lambda: kernel.manager.reload("ghost"),
            lambda: kernel.manager.check_compatibility("ghost"),
        ):
            with pytest.raises(UnknownEntityError):
                call()
    finally:
        kernel.close()


def test_set_config_replaces_whole_config_and_reapplies(
    plugin_factory: PluginFactory, tmp_path: Path
) -> None:
    path = plugin_factory(
        "acme.demo",
        key="demo",
        config_fields="    mode: str = 'auto'\n    token: str = Field('', repr=False)",
    )
    kernel = make_kernel(tmp_path / "k", plugins=[("acme.demo", path)])
    try:
        result = kernel.manager.set_config("acme.demo", {"label": "hello", "token": "top-secret"})
        assert result.applied is True
        assert result.restart_required is False
        assert result.saved_path == str(kernel.config.path_of(ConfigLayer.USER))

        record = kernel.manager.get("acme.demo")
        assert record.config["label"] == "hello"
        assert record.config["mode"] == "auto", "omitted fields fall back to defaults"
        assert record.config["token"] == "***", "secret fields are masked in records"
        assert record.config_layer is ConfigLayer.USER
        assert kernel.config.plugin("acme.demo")["token"] == "top-secret"
    finally:
        kernel.close()


def test_set_config_invalid_is_rejected_before_persisting(
    plugin_factory: PluginFactory, tmp_path: Path
) -> None:
    path = plugin_factory("acme.demo", key="demo")
    kernel = make_kernel(tmp_path / "k", plugins=[("acme.demo", path)])
    try:
        with pytest.raises(ConfigInvalidError) as info:
            kernel.manager.set_config("acme.demo", {"nope": 1})
        assert info.value.details.get("pointer") == "/nope"
        assert kernel.manager.get("acme.demo").state is PluginState.ACTIVE
        assert not kernel.config.path_of(ConfigLayer.USER).exists()
    finally:
        kernel.close()


def test_set_config_restart_required_field_is_saved_but_not_applied(
    plugin_factory: PluginFactory, tmp_path: Path
) -> None:
    path = plugin_factory(
        "acme.demo",
        key="demo",
        config_fields="    port: int = Field(1, json_schema_extra={'restart_required': True})",
    )
    kernel = make_kernel(tmp_path / "k", plugins=[("acme.demo", path)])
    try:
        result = kernel.manager.set_config("acme.demo", {"port": 9})
        assert result.applied is False
        assert result.restart_required is True
        assert result.restart_reason == "field_restart_required"
        assert kernel.config.plugin("acme.demo")["port"] == 9, "it is persisted"
    finally:
        kernel.close()


def test_set_config_rolls_back_when_apply_fails(plugin_factory: PluginFactory, tmp_path: Path) -> None:
    body = (
        '    if config.label == "boom":\n'
        '        raise RuntimeError("config rejected")\n'
        '    return ctx.provide("demo", service, priority=PLUGIN.priority)'
    )
    path = plugin_factory("acme.demo", key="demo", apply_body=body)
    kernel = make_kernel(tmp_path / "k", plugins=[("acme.demo", path)])
    try:
        result = kernel.manager.set_config("acme.demo", {"label": "boom"})
        assert result.applied is False
        assert result.error is not None
        assert kernel.config.raw_plugin("acme.demo").get("label") != "boom", "config rolled back"
    finally:
        kernel.close()


def test_reload_reimports_the_plugin(plugin_factory: PluginFactory, tmp_path: Path) -> None:
    path = plugin_factory("acme.demo", key="demo", label="first")
    kernel = make_kernel(tmp_path / "k", plugins=[("acme.demo", path)])
    try:
        before = kernel.ctx.get("demo")
        kernel.manager.set_config("acme.demo", {"label": "second"})
        after = kernel.ctx.get("demo")
        assert after is not before, "set_config disposes and re-applies the plugin"

        result = kernel.loader.reload("acme.demo")
        assert result is True
        assert kernel.manager.get("acme.demo").state is PluginState.ACTIVE
    finally:
        kernel.close()


def test_failed_upgrade_keeps_the_running_instance(plugin_factory: PluginFactory, tmp_path: Path) -> None:
    path = plugin_factory("acme.demo", key="demo")
    kernel = make_kernel(tmp_path / "k", plugins=[("acme.demo", path)])
    try:
        running = kernel.ctx.get("demo")
        assert running is not None

        # A broken upgrade must not take the working instance down (no silent downgrade).
        path.write_text("raise RuntimeError('broken upgrade')", encoding="utf-8")
        result = kernel.manager.reload("acme.demo")

        assert result.applied is False
        assert result.error is not None and result.error.code == "plugin_import"
        assert kernel.ctx.get("demo") is running
        record = kernel.manager.get("acme.demo")
        assert record.state is PluginState.ACTIVE
        assert record.error is not None and record.error.code == "plugin_import"
    finally:
        kernel.close()


def test_config_can_promote_a_plugin_to_required(plugin_factory: PluginFactory, tmp_path: Path) -> None:
    path = plugin_factory("acme.optional", key="demo.optional")
    kernel = make_kernel(tmp_path / "k")
    try:
        (kernel.data_dir / "launcher.local.yml").write_text(
            "schema_version: 1\nplugins:\n  acme.optional:\n    required: true\n",
            encoding="utf-8",
        )
        kernel.config.reload()
        kernel.loader.apply_all(entries_for(("acme.optional", path)))
        record = kernel.manager.get("acme.optional")
        assert record.required is True
        assert record.state is PluginState.ACTIVE, "'required' must not leak into the plugin Config"
        assert record.config == {"label": "acme.optional"}
    finally:
        kernel.close()


def test_compatibility_report(plugin_factory: PluginFactory, tmp_path: Path) -> None:
    path = plugin_factory("acme.demo", key="demo", requires_launcher=">=0.1.0,<1.0.0")
    kernel = make_kernel(tmp_path / "k", plugins=[("acme.demo", path)], launcher_version="0.1.0")
    try:
        report = kernel.manager.check_compatibility("acme.demo")
        assert report.compatible is True
        assert report.code == "ok"
        assert report.launcher_version == "0.1.0"
        assert report.requires_launcher == ">=0.1.0,<1.0.0"

        other = kernel.manager.check_compatibility("acme.demo", version="0.1.0")
        assert other.plugin_version == "0.1.0"
    finally:
        kernel.close()


def test_services_snapshot_matches_context(plugin_factory: PluginFactory, tmp_path: Path) -> None:
    path = plugin_factory("acme.demo", key="demo")
    kernel = make_kernel(tmp_path / "k", plugins=[("acme.demo", path)])
    try:
        snapshot = kernel.manager.services()
        assert {"demo", "config", "plugins"} <= set(snapshot.services)
        assert snapshot.services["demo"].winner == "acme.demo"
        assert snapshot.services["config"].winner == "kernel"
        assert kernel.manager.counts()["active"] == 1
    finally:
        kernel.close()


# ── discovery ───────────────────────────────────────────────────────────────


def test_discovery_precedence_insert_overrides_builtin(plugin_factory: PluginFactory, tmp_path: Path) -> None:
    builtin = plugin_factory("acme.demo", key="demo", label="builtin", filename="builtin_demo.py")
    inserted = plugin_factory("acme.demo", key="demo", label="inserted", filename="inserted_demo.py")

    ctx = Context(data_dir=tmp_path / "data", cache_dir=tmp_path / "cache")
    loader = Loader(ctx, builtin_modules=[str(builtin)])
    try:
        discovered = loader.discover(
            insert=[PluginEntry(id="acme.demo", module=str(inserted), source="insert")]
        )
        assert [entry.id for entry in discovered] == ["acme.demo"]
        assert discovered[0].source == "insert"
        assert discovered[0].module == str(inserted)
    finally:
        ctx.close()


def test_discovery_finds_plugin_directory(plugin_factory: PluginFactory, tmp_path: Path) -> None:
    directory = tmp_path / "plugins"
    directory.mkdir()
    source = plugin_factory("acme.demo", key="demo")
    (directory / source.name).write_text(source.read_text(encoding="utf-8"), encoding="utf-8")

    ctx = Context(data_dir=tmp_path / "data", cache_dir=tmp_path / "cache")
    # Isolate directory discovery from the bundled ``trellis.plugins``
    # modules (adding a built-in plugin must not break this test).
    loader = Loader(ctx, builtin_modules=[], plugin_dir=directory)
    try:
        discovered = loader.discover()
        assert [entry.id for entry in discovered] == ["acme.demo"]
        assert discovered[0].source == "directory"
    finally:
        ctx.close()


def test_import_failure_is_recorded_with_a_stable_id(tmp_path: Path) -> None:
    broken = tmp_path / "broken_plugin.py"
    broken.write_text("raise RuntimeError('no import for you')", encoding="utf-8")
    ctx = Context(data_dir=tmp_path / "data", cache_dir=tmp_path / "cache")
    loader = Loader(ctx)
    try:
        loader.apply_all([PluginEntry(id="broken_plugin", module=str(broken), source="insert")])
        record_state = loader.state("broken_plugin")
        assert record_state == "failed"
        assert (loader.error("broken_plugin") or {}).get("code") == "plugin_import"
    finally:
        ctx.close()
