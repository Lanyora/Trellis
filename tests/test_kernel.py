"""Kernel contract tests: effects, events, context/election, queue, plugin meta.

Everything asserted here is a literal clause of ``docs/ctx-contracts.md`` §0–§1
and ``docs/architecture.md`` §3.
"""

from __future__ import annotations

import logging
import threading
import time
from types import ModuleType
from typing import Protocol, runtime_checkable

import pytest
from pydantic import BaseModel, ConfigDict, Field, ValidationError

from trellis.kernel.context import (
    RESERVED_SERVICE_KEYS,
    Context,
    ReloadQueue,
    ServiceRecord,
    register_service_protocol,
    service_protocols,
)
from trellis.kernel.effect import EffectStack
from trellis.kernel.errors import (
    ConfigInvalidError,
    EffectClosedError,
    LauncherError,
    PluginError,
    PluginMetaError,
    PluginRequiredError,
    PluginWriteBusyError,
    ReservedServiceError,
    ServiceMismatchError,
    ServiceUnavailableError,
    TrellisError,
)
from trellis.kernel.events import EventRegistry
from trellis.kernel.plugin import (
    InvalidSpecifierError,
    PluginMeta,
    SpecifierSet,
    build_plugin_config,
    build_plugin_meta,
    check_requires_launcher,
    field_restart_required,
    matches_platform,
    resolve_plugin_definition,
    validate_specifier,
)

# ── errors ───────────────────────────────────────────────────────────────────


def test_errors_expose_trellis_base_and_silent_legacy_alias() -> None:
    import trellis.kernel.errors as errors

    assert LauncherError is TrellisError
    assert issubclass(ConfigInvalidError, TrellisError)
    assert issubclass(PluginRequiredError, PluginError)
    assert issubclass(PluginWriteBusyError, PluginError)
    assert PluginWriteBusyError.code == "plugin_write_busy"
    assert "PluginRequiredError" in errors.__all__


# ── EffectStack ──────────────────────────────────────────────────────────────


def test_effect_stack_disposes_lifo_and_is_idempotent() -> None:
    calls: list[str] = []
    stack = EffectStack(owner="acme.demo")
    stack.add(lambda: calls.append("a"))
    stack.add(lambda: calls.append("b"))
    stack.add(lambda: calls.append("c"))

    report = stack.dispose()
    assert calls == ["c", "b", "a"]
    assert report.ok is True
    assert report.errors == []
    assert stack.disposed is True
    assert len(stack) == 0

    again = stack.dispose()
    assert again.errors == []
    assert calls == ["c", "b", "a"], "a second dispose must not re-run anything"


def test_effect_stack_isolates_disposer_errors() -> None:
    calls: list[str] = []
    stack = EffectStack(owner="acme.demo")
    stack.add(lambda: calls.append("first"))

    def explode() -> None:
        raise RuntimeError("kaboom")

    stack.add(explode)
    stack.add(lambda: calls.append("third"))

    report = stack.dispose()
    assert calls == ["third", "first"], "a failing disposer must not stop the rollback"
    assert len(report.errors) == 1
    error = report.errors[0]
    assert error.owner == "acme.demo"
    assert "kaboom" in error.message
    assert error.traceback is not None and "RuntimeError" in error.traceback


def test_effect_stack_rejects_add_after_dispose() -> None:
    stack = EffectStack(owner="acme.demo")
    stack.dispose()
    with pytest.raises(EffectClosedError) as info:
        stack.add(lambda: None)
    assert info.value.code == "effect_closed"


def test_effect_stack_single_handle_is_one_shot() -> None:
    calls: list[int] = []
    stack = EffectStack()
    handle = stack.add(lambda: calls.append(1))
    handle()
    handle()
    assert calls == [1]
    assert len(stack) == 0
    stack.dispose()
    assert calls == [1]


def test_effect_stack_extend_registers_in_order() -> None:
    calls: list[int] = []
    stack = EffectStack()
    stack.extend([lambda: calls.append(1), lambda: calls.append(2)])
    stack.dispose()
    assert calls == [2, 1]


def test_effect_stack_rejects_non_callable() -> None:
    stack = EffectStack()
    with pytest.raises(TypeError):
        stack.add("not a callable")  # type: ignore[arg-type]


# ── Events ───────────────────────────────────────────────────────────────────


def test_emit_calls_listeners_in_order_with_payload() -> None:
    registry = EventRegistry()
    seen: list[object] = []
    registry.on("items/changed", lambda payload: seen.append(("first", payload)))
    registry.on("items/changed", lambda payload: seen.append(("second", payload)))

    registry.emit("items/changed", {"added": 1})
    assert seen == [("first", {"added": 1}), ("second", {"added": 1})]


def test_emit_supports_zero_argument_listeners() -> None:
    registry = EventRegistry()
    calls: list[str] = []
    registry.on("app/ready", lambda: calls.append("no-arg"))
    registry.emit("app/ready", {"port": 1})
    assert calls == ["no-arg"]


def test_emit_isolates_listener_exceptions() -> None:
    registry = EventRegistry()
    calls: list[str] = []
    registry.on("app/ready", lambda payload: calls.append("before"))

    def explode(payload: object) -> None:
        raise ValueError("boom")

    registry.on("app/ready", explode)
    registry.on("app/ready", lambda payload: calls.append("after"))
    registry.emit("app/ready", {})

    assert calls == ["before", "after"]


def test_waterfall_chains_values() -> None:
    registry = EventRegistry()
    registry.on("open/request", lambda value, nxt: nxt(value + "a"))
    registry.on("open/request", lambda value, nxt: nxt(value + "b"))
    assert registry.waterfall("open/request", "") == "ab"


def test_waterfall_short_circuits_when_next_is_not_called() -> None:
    registry = EventRegistry()
    seen: list[str] = []

    def takeover(value: str, nxt) -> str:
        seen.append("takeover")
        return "taken-over"

    def second(value: str, nxt) -> str:
        seen.append("second")
        return nxt(value)

    registry.on("open/request", takeover)
    registry.on("open/request", second)
    assert registry.waterfall("open/request", "original") == "taken-over"
    assert seen == ["takeover"]


def test_waterfall_skips_raising_listener_and_keeps_value() -> None:
    registry = EventRegistry()
    registry.on("open/request", lambda value, nxt: (_ for _ in ()).throw(RuntimeError("x")))
    registry.on("open/request", lambda value, nxt: nxt(value + "!"))
    assert registry.waterfall("open/request", "v") == "v!"


def test_waterfall_prepend_inserts_at_head() -> None:
    registry = EventRegistry()
    registry.on("evt", lambda value, nxt: nxt(value + "1"))
    registry.on("evt", lambda value, nxt: nxt(value + "2"), prepend=True)
    assert registry.waterfall("evt", "") == "2" + "1"


def test_serial_waits_and_transforms_value() -> None:
    registry = EventRegistry()
    order: list[str] = []
    registry.on("shutdown", lambda value: (order.append("one"), value + 1)[1])
    registry.on("shutdown", lambda value: (order.append("two"), value * 10)[1])
    result = registry.serial("shutdown", 1)
    assert order == ["one", "two"]
    assert result == 20


def test_serial_isolates_errors() -> None:
    registry = EventRegistry()
    registry.on("shutdown", lambda value: 1 / 0)
    registry.on("shutdown", lambda value: value + 1)
    assert registry.serial("shutdown", 1) == 2


def test_bail_returns_first_non_none_result() -> None:
    registry = EventRegistry()
    calls: list[str] = []
    registry.on("icon/before_fetch", lambda request: None)
    registry.on("icon/before_fetch", lambda request: b"payload")
    registry.on("icon/before_fetch", lambda request: b"later")

    assert registry.bail("icon/before_fetch", "request") == b"payload"
    assert registry.bail("nothing/here") is None
    assert calls == []


def test_bail_keeps_empty_bytes_as_a_result() -> None:
    registry = EventRegistry()
    registry.on("icon/before_fetch", lambda request: b"")
    assert registry.bail("icon/before_fetch", "request") == b""


def test_parallel_runs_listeners_concurrently() -> None:
    registry = EventRegistry()
    first_entered = threading.Event()
    second_done = threading.Event()

    def first() -> None:
        first_entered.set()
        second_done.wait(3)

    def second() -> None:
        first_entered.wait(3)
        second_done.set()

    registry.on("prefetch", first)
    registry.on("prefetch", second)
    started = time.monotonic()
    registry.parallel("prefetch")
    elapsed = time.monotonic() - started
    assert second_done.is_set()
    assert elapsed < 1.5, "listeners must not be serialised"


def test_parallel_timeout_hands_control_back_to_the_caller(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """A hung listener must not pin the caller (or the process) forever."""
    registry = EventRegistry()
    release = threading.Event()
    quick_finished = threading.Event()

    def hangs() -> None:
        release.wait(10)

    def quick() -> None:
        quick_finished.set()

    registry.on("prefetch", hangs)
    registry.on("prefetch", quick)
    started = time.monotonic()
    try:
        with caplog.at_level(logging.WARNING, logger="trellis.kernel.events"):
            registry.parallel("prefetch", timeout=0.3)
        elapsed = time.monotonic() - started
    finally:
        release.set()  # let the abandoned worker finish

    assert quick_finished.wait(2.0), "the fast listener still ran"
    assert elapsed < 2.0, "the caller must not wait for the hung listener"
    assert any(
        "event.parallel timed out" in record.getMessage() for record in caplog.records
    ), "the timeout must be logged as a warning"


def test_parallel_workers_are_daemon_threads() -> None:
    """A hung listener must not keep the interpreter alive at exit."""
    registry = EventRegistry()
    release = threading.Event()
    entered = threading.Event()
    workers: list[threading.Thread] = []

    def hangs() -> None:
        workers.append(threading.current_thread())
        entered.set()
        release.wait(5)

    registry.on("prefetch", hangs)
    try:
        registry.parallel("prefetch", timeout=0.2)
        assert entered.wait(2.0), "the worker never started the listener"
    finally:
        release.set()

    assert workers, "the listener ran on a worker thread"
    assert all(worker.daemon for worker in workers)
    assert workers[0].name.startswith("trellis-event-prefetch-")


def test_on_off_and_has_listeners() -> None:
    registry = EventRegistry()

    def listener(payload: object) -> None: ...

    disposer = registry.on("evt", listener)
    assert registry.has_listeners("evt") is True
    assert registry.listener_count("evt") == 1

    disposer()
    disposer()  # idempotent
    assert registry.has_listeners("evt") is False

    registry.on("evt", listener)
    registry.off("evt", listener)
    assert registry.has_listeners("evt") is False


# ── Context: registry + election ─────────────────────────────────────────────


def test_context_provide_get_require_and_dispose() -> None:
    ctx = Context()
    service = object()

    disposer = ctx.provide("demo", service, priority=0)
    assert ctx.get("demo") is service
    assert ctx.require("demo") is service

    record = ctx.services()["demo"]
    assert isinstance(record, ServiceRecord)
    assert record.winner == "app"
    assert [(c.state, c.priority) for c in record.candidates] == [("active", 0)]

    disposer()
    assert ctx.get("demo") is None
    assert "demo" not in ctx.services(), "a disposed service must disappear"
    with pytest.raises(ServiceUnavailableError):
        ctx.require("demo")


def test_context_rejects_invalid_service_keys() -> None:
    ctx = Context()
    for bad in ("Demo", "demo.", "demo..x", "9demo", "demo-x", "a" * 65):
        with pytest.raises(PluginMetaError):
            ctx.provide(bad, object())


def test_context_rejects_reserved_keys() -> None:
    ctx = Context()
    for key in RESERVED_SERVICE_KEYS:
        with pytest.raises(ReservedServiceError) as info:
            ctx.provide(key, object())
        assert info.value.code == "reserved_service"


def test_kernel_services_are_given_kernel_priority() -> None:
    ctx = Context()
    service = object()
    ctx.provide_kernel("config", service)
    record = ctx.services()["config"]
    assert record.winner == "kernel"
    assert record.candidates[0].priority == 1_000_000


def test_context_duplicate_provide_same_plugin_is_an_error() -> None:
    ctx = Context()
    ctx.provide("demo", object())
    with pytest.raises(PluginError):
        ctx.provide("demo", object())


def test_context_election_prefers_higher_priority() -> None:
    ctx = Context()
    ctx.set_load_order("acme.low", 0)
    ctx.set_load_order("acme.high", 1)
    low = object()
    high = object()
    with ctx.plugin_scope("acme.low", ctx.stack_for("acme.low")):
        ctx.provide("ui", low, priority=0)
    with ctx.plugin_scope("acme.high", ctx.stack_for("acme.high")):
        ctx.provide("ui", high, priority=1000)

    assert ctx.get("ui") is high
    record = ctx.services()["ui"]
    assert record.winner == "acme.high"
    states = {candidate.plugin_id: candidate.state for candidate in record.candidates}
    assert states == {"acme.high": "active", "acme.low": "overridden"}


def test_context_election_orders_by_priority_desc_then_load_order() -> None:
    ctx = Context()
    ctx.set_load_order("acme.a", 0)
    ctx.set_load_order("acme.b", 5)
    ctx.set_load_order("acme.c", 2)
    for plugin_id, priority in (("acme.a", 10), ("acme.b", 20), ("acme.c", 20)):
        with ctx.plugin_scope(plugin_id, ctx.stack_for(plugin_id)):
            ctx.provide("demo", object(), priority=priority)

    record = ctx.services()["demo"]
    assert record.winner == "acme.c", "same priority → lower load_order wins"
    assert [candidate.plugin_id for candidate in record.candidates] == [
        "acme.c",
        "acme.b",
        "acme.a",
    ]
    assert [candidate.priority for candidate in record.candidates] == [20, 20, 10]


def test_context_tie_is_broken_by_load_order_with_diagnostic() -> None:
    ctx = Context()
    ctx.set_load_order("acme.first", 0)
    ctx.set_load_order("acme.second", 1)

    events: list[ServiceRecord] = []
    ctx.on("service/elect", lambda record: events.append(record))

    first = object()
    second = object()
    with ctx.plugin_scope("acme.first", ctx.stack_for("acme.first")):
        ctx.provide("demo", first, priority=0)
    with ctx.plugin_scope("acme.second", ctx.stack_for("acme.second")):
        ctx.provide("demo", second, priority=0)
    assert ctx.wait_idle("app", 5), "control events did not drain"

    record = ctx.services()["demo"]
    assert record.winner == "acme.first", "the earlier load_order wins the tie"
    assert [c.plugin_id for c in record.candidates] == ["acme.first", "acme.second"]
    assert [c.state for c in record.candidates] == ["active", "overridden"]

    diagnostics = ctx.diagnostics("acme.second")
    assert any(item["code"] == "W-AMBIGUOUS-PRIORITY" for item in diagnostics)
    assert any(item["details"].get("key") == "demo" for item in diagnostics)

    elect_events = [event for event in events if event.key == "demo"]
    assert elect_events and elect_events[-1].winner == "acme.first"


def test_context_falls_back_to_runner_up_when_winner_disposed() -> None:
    ctx = Context()
    ctx.set_load_order("acme.low", 1)
    ctx.set_load_order("acme.high", 0)
    low = object()
    high = object()
    with ctx.plugin_scope("acme.low", ctx.stack_for("acme.low")):
        low_disposer = ctx.provide("demo", low, priority=0)
    with ctx.plugin_scope("acme.high", ctx.stack_for("acme.high")):
        high_disposer = ctx.provide("demo", high, priority=100)
    assert ctx.get("demo") is high

    high_disposer()
    assert ctx.get("demo") is low, "election re-runs without re-mounting"
    low_disposer()
    assert ctx.get("demo") is None


def test_context_require_detects_protocol_mismatch() -> None:
    @runtime_checkable
    class DemoProtocol(Protocol):
        def ping(self) -> str: ...

    register_service_protocol("demo.protocol", DemoProtocol)
    try:
        good_context = Context()
        good_context.provide("demo.protocol", _Pinger())
        assert good_context.require("demo.protocol").ping() == "pong"

        bad_context = Context()
        bad_context.provide("demo.protocol", object())
        with pytest.raises(ServiceMismatchError) as info:
            bad_context.require("demo.protocol")
        assert info.value.code == "service_mismatch"
    finally:
        service_protocols().pop("demo.protocol", None)


class _Pinger:
    def ping(self) -> str:
        return "pong"


def test_context_require_unknown_key_raises_service_unavailable() -> None:
    ctx = Context()
    with pytest.raises(ServiceUnavailableError):
        ctx.require("nope")


def test_context_effect_is_owned_by_current_plugin_scope() -> None:
    ctx = Context()
    calls: list[str] = []
    stack = ctx.stack_for("acme.demo")
    with ctx.plugin_scope("acme.demo", stack):
        assert ctx.plugin_id == "acme.demo"
        ctx.effect(lambda: calls.append("setup") or (lambda: calls.append("teardown")))
    assert ctx.plugin_id is None
    assert calls == ["setup"]

    stack.dispose()
    assert calls == ["setup", "teardown"]


def test_context_on_inside_plugin_scope_is_auto_disposed() -> None:
    ctx = Context()
    seen: list[object] = []
    stack = ctx.stack_for("acme.demo")
    with ctx.plugin_scope("acme.demo", stack):
        ctx.on("app/ready", lambda payload: seen.append(payload))
    ctx.emit("app/ready", {"port": 1})
    assert seen == [{"port": 1}]

    stack.dispose()
    ctx.emit("app/ready", {"port": 2})
    assert seen == [{"port": 1}], "disposing the plugin must unsubscribe its listeners"


def test_context_provide_inside_plugin_scope_unmounts_with_the_stack() -> None:
    ctx = Context()
    stack = ctx.stack_for("acme.demo")
    with ctx.plugin_scope("acme.demo", stack):
        ctx.provide("demo", object())
    assert ctx.get("demo") is not None

    stack.dispose()
    assert ctx.get("demo") is None


def test_context_services_snapshot_is_a_copy() -> None:
    ctx = Context()
    ctx.provide("demo", object())
    snapshot = ctx.services()
    snapshot.pop("demo")
    assert "demo" in ctx.services()


# ── ReloadQueue ──────────────────────────────────────────────────────────────


def test_reload_queue_uses_a_single_worker_thread() -> None:
    reload_queue = ReloadQueue(name="test-reload")
    try:
        threads: set[str] = set()

        def job() -> int:
            threads.add(threading.current_thread().name)
            return 42

        futures = [reload_queue.submit(job) for _ in range(3)]
        assert [future.result(5) for future in futures] == [42, 42, 42]
        assert threads == {"test-reload"}
    finally:
        reload_queue.drain(timeout=5)


def test_reload_queue_propagates_exceptions_to_the_future() -> None:
    reload_queue = ReloadQueue(name="test-reload-errors")
    try:
        future = reload_queue.submit(lambda: 1 / 0)
        with pytest.raises(ZeroDivisionError):
            future.result(5)
    finally:
        reload_queue.drain(timeout=5)


def test_reload_queue_submit_later_runs_and_can_be_cancelled() -> None:
    reload_queue = ReloadQueue(name="test-reload-later")
    try:
        fired = threading.Event()
        cancelled = threading.Event()
        disposer = reload_queue.submit_later(fired.set, 0.01)
        assert fired.wait(5) is True

        cancel = reload_queue.submit_later(cancelled.set, 0.2)
        cancel()
        cancel()  # idempotent
        assert cancelled.wait(0.3) is False
    finally:
        disposer()
        reload_queue.drain(timeout=5)


def test_reload_queue_drain_waits_for_in_flight_jobs_and_closes() -> None:
    reload_queue = ReloadQueue(name="test-reload-drain")
    started = threading.Event()
    release = threading.Event()

    def slow() -> str:
        started.set()
        release.wait(5)
        return "done"

    future = reload_queue.submit(slow)
    assert started.wait(5)
    threading.Timer(0.05, release.set).start()
    reload_queue.drain(timeout=5)

    assert future.result(1) == "done"
    assert reload_queue.closed is True
    assert reload_queue.worker_alive is False
    with pytest.raises(RuntimeError):
        reload_queue.submit(lambda: None)
    with pytest.raises(RuntimeError):
        reload_queue.submit_later(lambda: None, 0.01)


# ── PluginMeta: identifiers, SemVer, PEP 440 ─────────────────────────────────


def test_plugin_meta_accepts_a_minimal_valid_declaration() -> None:
    meta = PluginMeta(id="acme.darkui", name="Acme Dark UI", version="1.2.3-rc.1+build.7")
    assert meta.provides == ()
    assert meta.inject == ()
    assert meta.priority == 0
    assert meta.platforms == ()
    assert meta.requires_launcher == ">=0.0.0"
    assert meta.icon is None
    # Identity glyph (baseui 0.8.1): builtin name or same-origin image path.
    assert PluginMeta(id="acme.a", name="A", version="1.0.0", icon="palette").icon == "palette"
    assert (
        PluginMeta(id="acme.b", name="B", version="1.0.0", icon="/assets/x/icon.svg").icon
        == "/assets/x/icon.svg"
    )


@pytest.mark.parametrize(
    "field,value",
    [
        ("id", "Acme"),
        ("id", "acme."),
        ("id", "1acme"),
        ("id", "a" * 65),
        ("version", "1.0"),
        ("version", "v1.0.0"),
        ("version", "1.0.0.0"),
        ("name", ""),
        ("name", "x" * 65),
        ("priority", 1_000_000),
        ("priority", -10_001),
        ("priority", 1_000_000 + 1),
        ("platforms", ("win32",)),
        ("provides", ("Bad-Key",)),
        ("inject", ("tools/search",)),
        ("requires_launcher", ">="),
        ("requires_launcher", "1.0"),
        ("icon", "https://evil.example/icon.svg"),
        ("icon", "//evil.example/icon.svg"),
        ("icon", "/assets/a b.svg"),
        ("icon", "/assets/a\\b.svg"),
        ("icon", "Bad Name"),
        ("icon", ""),
    ],
)
def test_plugin_meta_rejects_invalid_values(field: str, value: object) -> None:
    kwargs: dict[str, object] = {"id": "acme.demo", "name": "Demo", "version": "1.0.0"}
    kwargs[field] = value
    with pytest.raises(PluginMetaError):
        PluginMeta(**kwargs)  # type: ignore[arg-type]


def test_plugin_meta_is_frozen() -> None:
    meta = PluginMeta(id="acme.demo", name="Demo", version="1.0.0")
    with pytest.raises(ValidationError):
        meta.version = "2.0.0"  # type: ignore[misc]


def test_build_plugin_meta_wraps_validation_errors() -> None:
    with pytest.raises(PluginMetaError) as info:
        build_plugin_meta(id="not valid", name="x", version="1.0.0")
    assert info.value.details.get("field") in {"id", None} or "id" in str(info.value)


def test_semver_accepts_prerelease_and_build_metadata() -> None:
    for version in ("0.0.1", "10.20.30", "1.0.0-alpha.1", "1.0.0+20130313144700", "1.0.0-rc.1+build-5"):
        PluginMeta(id="acme.demo", name="Demo", version=version)


@pytest.mark.parametrize(
    "spec,version,expected",
    [
        (">=0.1.0", "0.1.0", True),
        (">=0.1.0", "1.2.3", True),
        (">=0.2.0", "0.1.9", False),
        (">0.1.0", "0.1.0", False),
        (">0.1.0", "0.1.1", True),
        ("<1.0.0", "0.9.9", True),
        ("<1.0.0", "1.0.0", False),
        ("<=1.0.0", "1.0.0", True),
        ("==1.2.3", "1.2.3", True),
        ("==1.2.3", "1.2.4", False),
        ("!=1.2.3", "1.2.4", True),
        ("!=1.2.3", "1.2.3", False),
        ("~=1.4.5", "1.4.9", True),
        ("~=1.4.5", "1.5.0", False),
        ("~=2.2", "2.9.1", True),
        ("~=2.2", "3.0.0", False),
        ("==1.2.*", "1.2.9", True),
        ("==1.2.*", "1.3.0", False),
        ("===1.0.0", "1.0.0", True),
        (">=0.1,<0.2", "0.1.9", True),
        (">=0.1,<0.2", "0.2.0", False),
        ("", "9.9.9", True),
    ],
)
def test_pep440_specifier_set(spec: str, version: str, expected: bool) -> None:
    assert SpecifierSet.parse(spec).contains(version) is expected


def test_pep440_prerelease_policy() -> None:
    assert SpecifierSet.parse(">=1.0").contains("1.1.0rc1") is False
    assert SpecifierSet.parse(">=1.0").contains("1.1.0rc1", prereleases=True) is True
    assert SpecifierSet.parse(">=1.0rc1").contains("1.0rc2") is True


@pytest.mark.parametrize("spec", ["=>1.0", ">=one", "~=1", "..", "==1.0,,"])
def test_pep440_rejects_malformed_specifiers(spec: str) -> None:
    with pytest.raises(InvalidSpecifierError):
        SpecifierSet.parse(spec)
    with pytest.raises(PluginMetaError):
        validate_specifier(spec)


def test_check_requires_launcher_reports_codes() -> None:
    compatible, code, _ = check_requires_launcher(">=0.1.0,<1.0.0", "0.1.0")
    assert (compatible, code) == (True, "ok")

    compatible, code, reason = check_requires_launcher(">=9.0.0", "0.1.0")
    assert (compatible, code) == (False, "incompatible")
    assert "9.0.0" in reason

    compatible, code, _ = check_requires_launcher("not a specifier", "0.1.0")
    assert (compatible, code) == (False, "invalid_specifier")


def test_matches_platform_semantics() -> None:
    assert matches_platform(()) is True
    assert matches_platform((), current="win32") is True
    assert matches_platform(("windows",), current="win32") is True
    assert matches_platform(("darwin",), current="win32") is False
    assert matches_platform(("linux", "darwin"), current="darwin") is True


# ── Plugin shape resolution ──────────────────────────────────────────────────


class DemoConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")
    label: str = "demo"
    token: str = Field("", repr=False)


def _fake_module(**attributes: object) -> ModuleType:
    module = ModuleType("fake_plugin_module")
    for name, value in attributes.items():
        setattr(module, name, value)
    return module


def _meta() -> PluginMeta:
    return PluginMeta(id="acme.demo", name="Demo", version="1.0.0", provides=("demo",))


def _apply(ctx: object, config: object) -> None: ...


def test_resolve_module_form() -> None:
    module = _fake_module(PLUGIN=_meta(), Config=DemoConfig, apply=_apply)
    definition = resolve_plugin_definition(module)
    assert definition.form == "module"
    assert definition.meta.id == "acme.demo"
    assert definition.config_model is DemoConfig


def test_resolve_class_form() -> None:
    def apply(self, ctx: object, config: object) -> None: ...

    plugin_class = type(
        "AcmeDemo",
        (),
        {"__module__": "fake_plugin_module", "PLUGIN": _meta(), "Config": DemoConfig, "apply": apply},
    )
    module = _fake_module(AcmeDemo=plugin_class)
    definition = resolve_plugin_definition(module)
    assert definition.form == "class"
    assert callable(definition.apply)


def test_resolve_rejects_mixed_forms() -> None:
    def apply(self, ctx: object, config: object) -> None: ...

    plugin_class = type(
        "AcmeDemo",
        (),
        {"__module__": "fake_plugin_module", "PLUGIN": _meta(), "Config": DemoConfig, "apply": apply},
    )
    module = _fake_module(PLUGIN=_meta(), Config=DemoConfig, apply=_apply, AcmeDemo=plugin_class)
    with pytest.raises(PluginMetaError) as info:
        resolve_plugin_definition(module)
    assert "mixes" in str(info.value)


def test_resolve_rejects_missing_exports() -> None:
    module = _fake_module(PLUGIN=_meta())
    with pytest.raises(PluginMetaError) as info:
        resolve_plugin_definition(module)
    assert "missing" in str(info.value)


def test_resolve_rejects_config_without_forbid() -> None:
    class LooseConfig(BaseModel):
        label: str = "x"

    module = _fake_module(PLUGIN=_meta(), Config=LooseConfig, apply=_apply)
    with pytest.raises(PluginMetaError) as info:
        resolve_plugin_definition(module)
    assert "extra" in str(info.value)


def test_resolve_rejects_non_model_config() -> None:
    module = _fake_module(PLUGIN=_meta(), Config=dict, apply=_apply)
    with pytest.raises(PluginMetaError):
        resolve_plugin_definition(module)


def test_resolve_rejects_non_callable_apply() -> None:
    module = _fake_module(PLUGIN=_meta(), Config=DemoConfig, apply="nope")
    with pytest.raises(PluginMetaError):
        resolve_plugin_definition(module)


def test_build_plugin_config_reports_json_pointer() -> None:
    with pytest.raises(ConfigInvalidError) as info:
        build_plugin_config(DemoConfig, {"label": "ok", "bogus": 1}, plugin_id="acme.demo")
    assert info.value.code == "config_invalid"
    assert info.value.details.get("pointer") == "/bogus"


def test_build_plugin_config_fills_defaults() -> None:
    config = build_plugin_config(DemoConfig, {}, plugin_id="acme.demo")
    assert config.label == "demo"
    assert config.token == ""


def test_field_restart_required_reads_json_schema_extra() -> None:
    class Config(BaseModel):
        model_config = ConfigDict(extra="forbid")
        port: int = Field(1, json_schema_extra={"restart_required": True})
        theme: str = "default"

    assert field_restart_required(Config, "port") is True
    assert field_restart_required(Config, "theme") is False
