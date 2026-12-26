"""T1b control-plane isolation tests (RFC §11.1, B1–B14).

Concurrency correctness is driven by ``threading.Event`` / ``Barrier`` with
bounded joins; no test sleeps to guess an ordering.
"""

from __future__ import annotations

import threading
from collections.abc import Callable
from typing import Any

import pytest

import support
from support import PluginFactory, make_kernel
from trellis.kernel.errors import PluginRequiredError
from trellis.kernel.loader import PluginEntry


class _BusyCalls:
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
        assert not thread.is_alive(), "call did not return within the deadline"
        assert len(results) == 1, "call finished without an outcome"
        return results[0]

    def join_all(self, timeout: float = 5.0) -> None:
        for thread in self._threads:
            thread.join(timeout)
            assert not thread.is_alive(), "a call never finished"


@pytest.fixture
def gate_factory() -> Any:
    created: list[str] = []

    def make(name: str) -> tuple[threading.Event, threading.Event]:
        release = threading.Event()
        entered = threading.Event()
        support.PLUGIN_GATES[name] = release
        support.PLUGIN_GATE_ENTERED[name] = entered
        created.append(name)
        return release, entered

    yield make
    for name in created:
        release = support.PLUGIN_GATES.pop(name, None)
        if release is not None:
            release.set()
        support.PLUGIN_GATE_ENTERED.pop(name, None)


def _listener_plugin(
    plugin_factory: PluginFactory,
    plugin_id: str,
    *,
    key: str,
    event: str,
    gate_name: str,
) -> Any:
    """A plugin whose control-event listener blocks on ``gate_name``."""
    body = (
        "    import support as _test_support\n"
        "    import threading\n"
        "    def _listener(_payload):\n"
        f"        _test_support.PLUGIN_GATE_ENTERED[{gate_name!r}].set()\n"
        f"        _test_support.PLUGIN_GATES[{gate_name!r}].wait(30)\n"
        f"        _test_support.PLUGIN_OBSERVATIONS.setdefault({plugin_id!r}, []).append(\n"
        "            threading.current_thread().name\n"
        "        )\n"
        f"    ctx.on({event!r}, _listener)\n"
        f"    return ctx.provide({key!r}, service, priority=PLUGIN.priority)\n"
    )
    return plugin_factory(plugin_id, key=key, apply_body=body)


def _write_while_listener_blocked(kernel: Any, entered: threading.Event) -> None:
    """B writes must not wait for A's blocked control-event listener."""
    calls = _BusyCalls()
    try:
        assert entered.wait(5), "the blocked control listener never started"
        error = calls.run(
            lambda: kernel.manager.set_config("acme.b", {"label": "while-a-listener-blocked"})
        )
        assert error is None, f"B's write waited for A's listener: {error!r}"
        assert kernel.manager.get("acme.b").config["label"] == "while-a-listener-blocked"
        # Reads and status queries are consistent snapshots, never blocked by A.
        assert kernel.manager.get("acme.b").state.value == "active"
        assert kernel.ctx.get("demo.b") is not None
    finally:
        calls.join_all()


@pytest.mark.parametrize(
    ("event", "trigger"),
    [
        ("service/elect", "startup"),
        ("config/changed", "own-config"),
        ("plugin/state", "startup"),
    ],
)
def test_slow_control_listener_does_not_block_another_plugin_write(
    kernel_factory: Any,
    tmp_path: Any,
    gate_factory: Any,
    event: str,
    trigger: str,
) -> None:
    """B5/B6/B7/B9 combined: the listener runs off the producer and off B."""
    release, entered = gate_factory("control-listener")
    plugin_factory = PluginFactory(tmp_path / "a-src")
    path = _listener_plugin(
        plugin_factory,
        "acme.a",
        key="demo.a",
        event=event,
        gate_name="control-listener",
    )
    b_plugin = plugin_factory(
        "acme.b", key="demo.b", config_fields="    mode: str = 'auto'"
    )
    kernel = kernel_factory(
        tmp_path / "kernel",
        plugins=[("acme.a", path), ("acme.b", b_plugin)],
    )
    try:
        if trigger == "own-config":
            result = kernel.manager.set_config("acme.a", {"label": "changed"})
            assert result.applied is True
        _write_while_listener_blocked(kernel, entered)
    finally:
        release.set()
        assert kernel.ctx.wait_idle("acme.a", 5), "the blocked listener did not finish"
        support.PLUGIN_OBSERVATIONS.pop("acme.a", None)


def test_same_plugin_concurrent_writes_are_serialized(
    kernel_factory: Any,
    plugin_factory: PluginFactory,
    tmp_path: Any,
    gate_factory: Any,
) -> None:
    """B4: the second accepted write runs after the first, never over its middle."""
    release, entered = gate_factory("serial-apply")
    path = plugin_factory(
        "acme.serial",
        key="demo",
        config_fields="    mode: str = 'auto'",
        apply_gate="serial-apply",
    )
    kernel = kernel_factory(tmp_path / "kernel", plugins=[("acme.serial", path)])
    manager = kernel.manager
    first: list[Any] = []
    second: list[Any] = []
    errors: list[BaseException] = []

    def write(target: list[Any], label: str) -> None:
        try:
            target.append(manager.set_config("acme.serial", {"label": label}))
        except BaseException as exc:  # pragma: no cover
            errors.append(exc)

    first_thread = threading.Thread(target=write, args=(first, "one"), daemon=True)
    second_thread = threading.Thread(target=write, args=(second, "two"), daemon=True)
    first_thread.start()
    try:
        assert entered.wait(5)
        second_thread.start()
    finally:
        release.set()
    first_thread.join(5)
    second_thread.join(5)
    assert not first_thread.is_alive() and not second_thread.is_alive()
    assert errors == []
    assert len(first) == 1 and first[0].applied is True
    assert len(second) == 1 and second[0].applied is True
    # The operation started second is the one that leaves the final value.
    assert manager.get("acme.serial").config["label"] == "two"


def test_control_events_reach_one_subscriber_in_commit_and_registration_order(
    kernel_factory: Any,
    plugin_factory: PluginFactory,
    tmp_path: Any,
) -> None:
    """B8: FIFO per lane, registration order inside one snapshot, prepend honored."""
    a = plugin_factory("acme.a", key="demo.a")
    b = plugin_factory("acme.b", key="demo.b")
    kernel = kernel_factory(tmp_path / "kernel", plugins=[("acme.a", a), ("acme.b", b)])
    ctx = kernel.ctx
    assert ctx.wait_idle("app", 5)

    order: list[tuple[str, str, str]] = []
    ctx.on(
        "plugin/state",
        lambda payload: order.append(
            ("first", payload["plugin_id"], payload["state"])
        ),
    )
    ctx.on(
        "plugin/state",
        lambda payload: order.append(
            ("second", payload["plugin_id"], payload["state"])
        ),
    )
    ctx.on(
        "plugin/state",
        lambda payload: order.append(
            ("prepend", payload["plugin_id"], payload["state"])
        ),
        prepend=True,
    )

    kernel.manager.reload("acme.a")
    kernel.manager.reload("acme.b")
    assert ctx.wait_idle("app", 5), "control events did not drain"

    expected: list[tuple[str, str, str]] = []
    for plugin_id in ("acme.a", "acme.b"):
        for state in ("reloading", "active"):
            expected.extend(
                (listener, plugin_id, state)
                for listener in ("prepend", "first", "second")
            )
    assert order == expected


def test_concurrent_last_two_webui_disables_leave_one_provider(
    kernel_factory: Any,
    plugin_factory: PluginFactory,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Any,
) -> None:
    """B10: two revocations race; the reservation lets only one through."""
    from trellis.services import plugins as plugins_service

    monkeypatch.setattr(plugins_service, "_WRITE_LOCK_TIMEOUT_S", 5.0)
    low = plugin_factory("acme.lowui", key="webui", priority=0)
    high = plugin_factory("acme.highui", key="webui", priority=1000)
    kernel = kernel_factory(tmp_path / "kernel", plugins=[("acme.lowui", low), ("acme.highui", high)])
    manager = kernel.manager
    barrier = threading.Barrier(2, timeout=5.0)
    outcomes: dict[str, str] = {}

    def disable(plugin_id: str) -> None:
        barrier.wait()
        try:
            manager.disable(plugin_id)
        except PluginRequiredError:
            outcomes[plugin_id] = "refused"
        else:
            outcomes[plugin_id] = "disabled"

    threads = [
        threading.Thread(target=disable, args=(plugin_id,), daemon=True)
        for plugin_id in ("acme.lowui", "acme.highui")
    ]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(15.0)
        assert not thread.is_alive(), "disable() never settled"

    assert sorted(outcomes.values()) == ["disabled", "refused"], outcomes
    enabled = [
        record
        for record in manager.list()
        if record.enabled and "webui" in record.provides
    ]
    assert len(enabled) == 1, "the last UI provider must survive"
    assert kernel.ctx.get("webui") is not None


def test_control_event_mailbox_is_bounded_and_records_dropped_sequences(
    kernel_factory: Any,
    tmp_path: Any,
    gate_factory: Any,
) -> None:
    """B11: a stuck subscriber drops oldest events, records gaps, never blocks B."""
    release, entered = gate_factory("mailbox-listener")
    plugin_factory = PluginFactory(tmp_path / "a-src")
    path = _listener_plugin(
        plugin_factory,
        "acme.a",
        key="demo.a",
        event="plugin/state",
        gate_name="mailbox-listener",
    )
    b_plugin = plugin_factory("acme.b", key="demo.b")
    kernel = kernel_factory(
        tmp_path / "kernel",
        plugins=[("acme.a", path), ("acme.b", b_plugin)],
    )
    calls = _BusyCalls()
    try:
        assert entered.wait(5), "the listener never blocked the lane"
        ctx = kernel.ctx
        for index in range(100):
            ctx.emit(
                "plugin/state",
                {"plugin_id": "acme.a", "state": "active", "reason": f"fill-{index}"},
            )

        dropped = [
            item
            for item in ctx.diagnostics("acme.a")
            if item["code"] == "W-CONTROL-EVENTS-DROPPED"
        ]
        assert dropped, "mailbox overflow must be diagnosed"
        sequences = [item["details"]["dropped_sequence"] for item in dropped]
        assert sequences == sorted(set(sequences)), "each dropped sequence is recorded once"
        assert all(item["details"]["mailbox_size"] > 0 for item in dropped)

        # B's write cannot be blocked by A's full mailbox.
        assert calls.run(lambda: kernel.manager.set_config("acme.b", {"label": "ok"})) is None
        assert kernel.manager.get("acme.b").config["label"] == "ok"
    finally:
        release.set()
        calls.join_all()
        assert kernel.ctx.wait_idle("acme.a", 5)
        support.PLUGIN_OBSERVATIONS.pop("acme.a", None)


def test_failed_apply_rollback_does_not_overwrite_a_newer_revision(
    kernel_factory: Any,
    plugin_factory: PluginFactory,
    tmp_path: Any,
    gate_factory: Any,
) -> None:
    """B12: CAS protects the compensating rollback from clobbering a newer write."""
    release, entered = gate_factory("rollback-apply")
    body = (
        "    import support as _test_support\n"
        '    if config.label == "boom":\n'
        "        _test_support.PLUGIN_GATE_ENTERED['rollback-apply'].set()\n"
        "        _test_support.PLUGIN_GATES['rollback-apply'].wait(30)\n"
        '        raise RuntimeError("config rejected")\n'
        '    return ctx.provide("demo", service, priority=PLUGIN.priority)\n'
    )
    path = plugin_factory("acme.demo", key="demo", apply_body=body)
    kernel = kernel_factory(tmp_path / "kernel", plugins=[("acme.demo", path)])
    outcomes: list[Any] = []
    errors: list[BaseException] = []

    def write_boom() -> None:
        try:
            outcomes.append(kernel.manager.set_config("acme.demo", {"label": "boom"}))
        except BaseException as exc:  # pragma: no cover
            errors.append(exc)

    worker = threading.Thread(target=write_boom, name="rollback-writer")
    worker.start()
    try:
        assert entered.wait(5)
        # A second writer advances the revision while the invalid apply is blocked.
        kernel.config.set_plugin("acme.demo", {"label": "newer"})
    finally:
        release.set()
        worker.join(5)
    assert not worker.is_alive()
    assert errors == []
    assert len(outcomes) == 1 and outcomes[0].applied is False
    assert outcomes[0].error is not None and outcomes[0].error.code == "plugin_apply"
    assert kernel.config.raw_plugin("acme.demo").get("label") == "newer"


def test_waiting_plugin_activates_on_its_own_lane_not_the_provider_lane(
    kernel_factory: Any,
    plugin_factory: PluginFactory,
    tmp_path: Any,
    gate_factory: Any,
) -> None:
    """B14: dependency wakeups run on the waiter's lane, never re-entrantly."""
    release, entered = gate_factory("provider-apply")
    support.PLUGIN_GATE_ENTERED["consumer-ran"] = threading.Event()
    consumer_ran = support.PLUGIN_GATE_ENTERED["consumer-ran"]
    provider_body = (
        "    import support as _test_support\n"
        "    import threading\n"
        "    _test_support.PLUGIN_OBSERVATIONS.setdefault('provider', []).append(\n"
        "        threading.current_thread().name\n"
        "    )\n"
        '    result = ctx.provide("demo.wait", service, priority=PLUGIN.priority)\n'
        "    _test_support.PLUGIN_GATE_ENTERED['provider-apply'].set()\n"
        "    _test_support.PLUGIN_GATES['provider-apply'].wait(30)\n"
        "    return result\n"
    )
    consumer_body = (
        "    import support as _test_support\n"
        "    import threading\n"
        "    _test_support.PLUGIN_OBSERVATIONS.setdefault('consumer', []).append(\n"
        "        threading.current_thread().name\n"
        "    )\n"
        "    _test_support.PLUGIN_GATE_ENTERED['consumer-ran'].set()\n"
        "    return None\n"
    )
    provider = plugin_factory(
        "acme.provider", key="demo.wait", apply_body=provider_body
    )
    consumer = plugin_factory(
        "acme.consumer",
        key="",
        provides=(),
        inject=("demo.wait",),
        apply_body=consumer_body,
    )

    kernel = kernel_factory(tmp_path / "kernel")
    kernel.config.set_plugin_enabled("acme.provider", False)
    kernel.loader.apply_all(
        [
            PluginEntry(id="acme.provider", module=str(provider), source="insert"),
            PluginEntry(id="acme.consumer", module=str(consumer), source="insert"),
        ]
    )
    assert kernel.manager.get("acme.consumer").state.value == "waiting"

    result: list[bool] = []

    def enable_provider() -> None:
        result.append(kernel.manager.enable("acme.provider").applied)

    thread = threading.Thread(target=enable_provider, name="enable-provider", daemon=True)
    thread.start()
    try:
        assert entered.wait(5), "provider apply did not reach its gate"
        assert not consumer_ran.is_set(), "consumer ran re-entrantly in the provider apply"
    finally:
        release.set()
        thread.join(5)
    assert not thread.is_alive()
    assert result == [True]

    assert consumer_ran.wait(5), "the waiting consumer was not awakened on its lane"
    assert support.PLUGIN_OBSERVATIONS["provider"] == ["trellis-plugin-acme.provider"]
    assert support.PLUGIN_OBSERVATIONS["consumer"] == ["trellis-plugin-acme.consumer"]
    assert support.PLUGIN_OBSERVATIONS["provider"] != support.PLUGIN_OBSERVATIONS["consumer"]
    support.PLUGIN_GATE_ENTERED.pop("consumer-ran", None)
    support.PLUGIN_OBSERVATIONS.pop("provider", None)
    support.PLUGIN_OBSERVATIONS.pop("consumer", None)


def test_plugin_context_rejects_registration_from_a_bare_thread(
    kernel_factory: Any,
    plugin_factory: PluginFactory,
    tmp_path: Any,
) -> None:
    """T1b ownership rule: a plugin thread cannot silently register off-lane."""
    body = (
        "    import support as _test_support\n"
        "    import threading\n"
        "    errors = []\n"
        "    def later():\n"
        "        try:\n"
        '            ctx.provide("illegal.key", object())\n'
        "        except Exception as exc:\n"
        '            errors.append(type(exc).__name__ + ":" + getattr(exc, "code", ""))\n'
        "    thread = threading.Thread(target=later, name='bare-plugin-thread')\n"
        "    thread.start()\n"
        "    thread.join(5)\n"
        "    assert not thread.is_alive()\n"
        "    _test_support.PLUGIN_OBSERVATIONS['fence'] = errors\n"
        '    return ctx.provide("demo", service, priority=PLUGIN.priority)\n'
    )
    path = plugin_factory("acme.fence", key="demo", apply_body=body)
    kernel = kernel_factory(tmp_path / "kernel", plugins=[("acme.fence", path)])
    try:
        assert support.PLUGIN_OBSERVATIONS["fence"] == [
            "ActivationScopeError:activation_scope"
        ]
        assert kernel.ctx.get("illegal.key") is None
        assert kernel.ctx.get("demo") is not None
    finally:
        support.PLUGIN_OBSERVATIONS.pop("fence", None)


def test_startup_load_order_is_deterministic_across_kernels(
    plugin_factory: PluginFactory,
    tmp_path: Any,
) -> None:
    """B13: deterministic startup order is preserved after lanes were introduced."""
    sources = [
        ("acme.c", plugin_factory("acme.c", key="demo.c", priority=50)),
        ("acme.a", plugin_factory("acme.a", key="demo.a", priority=5)),
        ("acme.b", plugin_factory("acme.b", key="demo.b", priority=5)),
    ]
    first = make_kernel(tmp_path / "one")
    second = make_kernel(tmp_path / "two")
    try:
        for kernel in (first, second):
            kernel.loader.apply_all(
                [
                    PluginEntry(id=plugin_id, module=str(path), source="insert")
                    for plugin_id, path in sources
                ]
            )
        first_order = [record.id for record in first.manager.list()]
        second_order = [record.id for record in second.manager.list()]
        assert first_order == second_order
        assert first_order == ["acme.c", "acme.a", "acme.b"]
    finally:
        first.close()
        second.close()
