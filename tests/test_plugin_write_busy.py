"""Per-plugin admission (T1b): same-plugin busy, cross-plugin isolation.

Contract: RFC §4.1/§4.2 and ``docs/http-api.md`` §1.4/§4.2/§4.3.

A blocked ``apply()`` occupies only its own plugin's execution lane.  A second
write to that *same* plugin fails before enqueueing and never runs later; a
different plugin's save/toggle proceeds normally.  The old test that demanded a
global 503 for every plugin was the lock being replaced.
"""

from __future__ import annotations

import logging
import threading
import time
from collections.abc import Callable
from typing import Any

import pytest

import support
from support import PluginFactory
from trellis.kernel.errors import PluginWriteBusyError
from trellis.kernel.loader import PluginEntry
from trellis.services import plugins as plugins_service
from trellis.services.plugins import PluginState


class _Calls:
    """Run calls with a deadline so a regression fails instead of hanging."""

    def __init__(self) -> None:
        self._threads: list[threading.Thread] = []

    def run(self, action: Callable[[], object], *, deadline: float = 3.0) -> BaseException | None:
        results: list[BaseException | None] = []

        def runner() -> None:
            try:
                action()
            except BaseException as exc:
                results.append(exc)
            else:
                results.append(None)

        thread = threading.Thread(target=runner, daemon=True)
        self._threads.append(thread)
        thread.start()
        thread.join(deadline)
        assert not thread.is_alive(), "write call did not return within the deadline"
        assert len(results) == 1, "write call finished without an outcome"
        return results[0]

    def join_all(self, timeout: float = 5.0) -> None:
        for thread in self._threads:
            thread.join(timeout)
            assert not thread.is_alive(), "a write call never finished"


@pytest.fixture
def gate() -> Any:
    """Armable apply gate.

    Arming happens *after* kernel assembly so the startup apply is not the
    blocked call. Tests then arm the gate before starting their own write.
    """
    release = threading.Event()
    entered = threading.Event()

    def arm() -> None:
        support.PLUGIN_GATES["blocked-apply"] = release
        support.PLUGIN_GATE_ENTERED["blocked-apply"] = entered

    try:
        yield release, entered, arm
    finally:
        release.set()
        support.PLUGIN_GATES.pop("blocked-apply", None)
        support.PLUGIN_GATE_ENTERED.pop("blocked-apply", None)


def test_blocked_plugin_does_not_block_another_plugin_save_or_toggle(
    kernel_factory: Any,
    plugin_factory: PluginFactory,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Any,
    gate: Any,
) -> None:
    release, entered, arm = gate
    monkeypatch.setattr(plugins_service, "_WRITE_LOCK_TIMEOUT_S", 0.05)
    first = plugin_factory(
        "acme.first",
        key="first",
        config_fields="    mode: str = 'auto'",
        apply_gate="blocked-apply",
    )
    second = plugin_factory(
        "acme.second", key="second", config_fields="    mode: str = 'auto'"
    )
    kernel = kernel_factory(
        tmp_path / "kernel",
        plugins=[("acme.first", first), ("acme.second", second)],
    )
    manager = kernel.manager
    arm()
    calls = _Calls()
    first_results: list[Any] = []
    first_errors: list[BaseException] = []

    def first_write() -> None:
        try:
            first_results.append(manager.set_config("acme.first", {"label": "updated"}))
        except BaseException as exc:  # pragma: no cover - surfaced by the test
            first_errors.append(exc)

    worker = threading.Thread(target=first_write, name="blocked-first-write")
    worker.start()
    try:
        assert entered.wait(5), "the blocked plugin never entered apply()"

        # A's read-only surface remains responsive while A is applying.
        records = manager.list()
        assert {item.id for item in records} == {"acme.first", "acme.second"}
        assert manager.get("acme.second").state is not None
        assert manager.services().services
        assert kernel.ctx.get("second") is not None

        # A different plugin writes on its own lane; it must not get the old
        # global 503 from A's blocked apply().
        started = time.monotonic()
        second_error = calls.run(
            lambda: manager.set_config("acme.second", {"label": "while-a-blocked"})
        )
        elapsed = time.monotonic() - started
        assert second_error is None, f"B's write failed while only A was blocked: {second_error!r}"
        assert elapsed < 2.0, "B's write waited for A's lane"
        assert manager.get("acme.second").config["label"] == "while-a-blocked"

        toggle_error = calls.run(lambda: manager.toggle("acme.second", False))
        assert toggle_error is None
        assert manager.get("acme.second").state.value == "disabled"
    finally:
        release.set()
        worker.join(5)
        calls.join_all()

    assert not worker.is_alive()
    assert first_errors == []
    assert len(first_results) == 1 and first_results[0].applied is True
    # A's write was accepted before the block and completed after release; B's
    # value was never overwritten by it.
    assert kernel.config.raw_plugin("acme.second").get("label") == "while-a-blocked"
    assert manager.get("acme.first").config["label"] == "updated"


def test_same_plugin_write_is_busy_without_side_effects_or_late_execution(
    kernel_factory: Any,
    plugin_factory: PluginFactory,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Any,
    gate: Any,
    caplog: pytest.LogCaptureFixture,
) -> None:
    release, entered, arm = gate
    monkeypatch.setattr(plugins_service, "_WRITE_LOCK_TIMEOUT_S", 0.05)
    path = plugin_factory(
        "acme.one",
        key="demo",
        config_fields="    mode: str = 'auto'\n    token: str = Field('', repr=False)",
        apply_gate="blocked-apply",
    )
    kernel = kernel_factory(tmp_path / "kernel", plugins=[("acme.one", path)])
    manager = kernel.manager
    arm()
    calls = _Calls()
    outcomes: list[Any] = []
    errors: list[BaseException] = []

    def first_write() -> None:
        try:
            outcomes.append(
                manager.set_config(
                    "acme.one", {"label": "accepted", "token": "top-secret"}
                )
            )
        except BaseException as exc:  # pragma: no cover
            errors.append(exc)

    worker = threading.Thread(target=first_write, name="blocked-same-plugin-write")
    worker.start()
    try:
        with caplog.at_level(logging.WARNING, logger="trellis"):
            assert entered.wait(5)
            assert manager.get("acme.one").state is PluginState.RELOADING
            before = time.monotonic()
            busy = calls.run(
                lambda: manager.set_config("acme.one", {"label": "must-not-run"})
            )
            elapsed = time.monotonic() - before
            assert isinstance(busy, PluginWriteBusyError)
            assert busy.code == "plugin_write_busy"
            assert busy.details["plugin_id"] == "acme.one"
            assert busy.details["operation"] == "set_config"
            holder = busy.details["holder"]
            assert set(holder) == {"plugin_id", "operation", "started_at", "state"}
            assert holder["plugin_id"] == "acme.one"
            assert holder["operation"] == "set_config"
            assert isinstance(holder["started_at"], str)
            assert holder["started_at"].endswith("Z")
            assert holder["state"] == "reloading"
            assert "top-secret" not in str(busy)
            assert "top-secret" not in str(busy.details)
            assert "top-secret" not in caplog.text
            lane_snapshot = kernel.ctx.lanes.lane("acme.one").snapshot()
            assert lane_snapshot["lifecycle_operation"] == "set_config"
            assert lane_snapshot["lifecycle_started_at"] == holder["started_at"]
            assert elapsed < 1.0, "admission was not bounded"

            toggle_busy = calls.run(lambda: manager.toggle("acme.one", False))
            assert isinstance(toggle_busy, PluginWriteBusyError)
            assert toggle_busy.details["operation"] == "disable"
            assert toggle_busy.details["holder"]["operation"] == "set_config"
            assert toggle_busy.details["holder"]["state"] == "reloading"

            # The rejected request has not touched the persisted or composed config.
            assert kernel.config.raw_plugin("acme.one").get("label") == "accepted"
    finally:
        release.set()
        worker.join(5)
        calls.join_all()

    assert not worker.is_alive()
    assert errors == []
    assert len(outcomes) == 1 and outcomes[0].applied is True
    # The rejected write was never queued for later execution.
    assert kernel.config.raw_plugin("acme.one").get("label") == "accepted"
    assert manager.get("acme.one").config["label"] == "accepted"
    assert manager.get("acme.one").state is PluginState.ACTIVE

    recovered = manager.set_config("acme.one", {"label": "after"})
    assert recovered.applied is True
    assert manager.get("acme.one").config["label"] == "after"


def test_enable_exposes_applying_state_and_busy_holder(
    kernel_factory: Any,
    plugin_factory: PluginFactory,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Any,
    gate: Any,
) -> None:
    release, entered, arm = gate
    monkeypatch.setattr(plugins_service, "_WRITE_LOCK_TIMEOUT_S", 0.05)
    path = plugin_factory(
        "acme.apply",
        key="demo",
        config_fields="    mode: str = 'auto'",
        apply_gate="blocked-apply",
    )
    kernel = kernel_factory(tmp_path / "kernel")
    manager = kernel.manager
    kernel.config.set_plugin_enabled("acme.apply", False)
    kernel.loader.apply_all(
        [PluginEntry(id="acme.apply", module=str(path), source="insert")]
    )
    assert manager.get("acme.apply").state is PluginState.DISABLED
    arm()

    calls = _Calls()
    errors: list[BaseException] = []
    outcomes: list[Any] = []

    def enable_plugin() -> None:
        try:
            outcomes.append(manager.enable("acme.apply"))
        except BaseException as exc:  # pragma: no cover - asserted below
            errors.append(exc)

    worker = threading.Thread(target=enable_plugin, name="blocked-enable-write")
    worker.start()
    try:
        assert entered.wait(5)
        assert manager.get("acme.apply").state is PluginState.APPLYING
        busy = calls.run(lambda: manager.set_config("acme.apply", {"label": "late"}))
        assert isinstance(busy, PluginWriteBusyError)
        holder = busy.details["holder"]
        assert holder["plugin_id"] == "acme.apply"
        assert holder["operation"] == "enable"
        assert holder["state"] == "applying"
        assert holder["started_at"].endswith("Z")
    finally:
        release.set()
        worker.join(5)
        calls.join_all()

    assert not worker.is_alive()
    assert errors == []
    assert len(outcomes) == 1 and outcomes[0].state is PluginState.ACTIVE
    assert manager.get("acme.apply").state is PluginState.ACTIVE
    assert manager.get("acme.apply").config["label"] == "acme.apply"
