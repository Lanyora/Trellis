"""Workbench control-plane tests: manifest validation, apply and rollback.

Covers ``docs/workbenches.md`` and the backend half of T6.  These tests assemble
the real ``Context`` / ``DefaultConfigService`` / ``Loader`` /
``DefaultPluginManager`` stack; only the plugin sources are generated.
"""

from __future__ import annotations

import threading
import time
from pathlib import Path
from typing import Any

import pytest

import support
from support import PluginFactory, make_kernel
from trellis.kernel.effect import EffectStack
from trellis.kernel.errors import PluginError, PluginWriteBusyError
from trellis.kernel.loader import PluginEntry
from trellis.kernel.plugin import KERNEL_PRIORITY
from trellis.services.workbenches import WorkbenchService
from trellis.testing._kernel import build_kernel


def _workbench_dir(kernel: Any) -> Path:
    path = kernel.ctx.home_dir / "workbenches"
    path.mkdir(parents=True, exist_ok=True)
    return path


def _write(kernel: Any, name: str, text: str) -> Path:
    path = _workbench_dir(kernel) / f"{name}.yml"
    path.write_text(text, encoding="utf-8")
    return path


def _service(kernel: Any, **kwargs: Any) -> WorkbenchService:
    return WorkbenchService(
        kernel.ctx,
        loader=kernel.loader,
        manager=kernel.manager,
        settle_timeout=kwargs.pop("settle_timeout", 1.0),
        **kwargs,
    )


def _yaml_scalar(value: Any) -> str:
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, (int, float)):
        return str(value)
    return '"' + str(value).replace("\\", "\\\\").replace('"', '\\"') + '"'


def _preset(
    name: str,
    *,
    enable: list[str] | None = None,
    config: dict[str, dict[str, Any]] | None = None,
    priority: dict[str, int] | None = None,
    required_services: list[str] | None = None,
) -> str:
    lines = [
        "schema_version: 1",
        f"id: {name}",
        f"title: {name}",
        "plugins:",
        f"  enable: [{', '.join(enable or [])}]",
    ]
    if config:
        lines.append("  config:")
        for plugin_id, body in config.items():
            rendered = ", ".join(
                f"{key}: {_yaml_scalar(value)}" for key, value in body.items()
            )
            lines.append(f"    {plugin_id}: {{{rendered}}}")
    if priority:
        lines.append("  priority:")
        for plugin_id, value in priority.items():
            lines.append(f"    {plugin_id}: {value}")
    if required_services is not None:
        lines.append("services:")
        lines.append(f"  required: [{', '.join(required_services)}]")
    return "\n".join(lines) + "\n"


def _issues(summary: Any) -> dict[str, dict[str, Any]]:
    return {issue.code: issue.details for issue in summary.issues}


# ── manifest / file isolation ────────────────────────────────────────────────


def test_list_isolates_bad_files_and_reports_stable_issue_codes(
    kernel_factory: Any, plugin_factory: PluginFactory, tmp_path: Path
) -> None:
    one = plugin_factory("acme.one", key="one", config_fields="    mode: str = 'auto'")
    two = plugin_factory("acme.two", key="two")
    kernel = kernel_factory(tmp_path / "kernel", plugins=[("acme.one", one), ("acme.two", two)])

    _write(
        kernel,
        "good",
        _preset(
            "good",
            enable=["acme.one"],
            config={"acme.one": {"label": "CONFIG-VALUE-DO-NOT-LEAK"}},
            priority={"acme.one": 10},
            required_services=["one"],
        ),
    )
    _write(kernel, "broken", "schema_version: [unclosed\n")
    _write(kernel, "extra", "schema_version: 1\nid: extra\ntitle: Extra\nunknown: true\n")
    _write(kernel, "idmis", "schema_version: 1\nid: other\ntitle: Id\nplugins:\n  enable: []\n")
    _write(
        kernel,
        "dup",
        "schema_version: 1\nid: dup\ntitle: Dup\nplugins:\n  enable: [acme.one, acme.one]\n",
    )
    _write(
        kernel,
        "unknown",
        "schema_version: 1\nid: unknown\ntitle: Unknown\nplugins:\n  enable: [ghost]\n",
    )
    _write(
        kernel,
        "notenabled",
        _preset("notenabled", enable=["acme.one"], config={"acme.two": {"label": "x"}}),
    )
    _write(
        kernel,
        "badprio",
        _preset("badprio", enable=["acme.one"], priority={"acme.one": 1_000_000}),
    )
    _write(
        kernel,
        "badtype",
        "schema_version: 1\nid: badtype\ntitle: BadType\nplugins:\n"
        "  enable: [acme.one]\n  priority:\n    acme.one: high\n",
    )
    _write(
        kernel,
        "dupkey",
        "schema_version: 1\nid: dupkey\ntitle: DupKey\nplugins:\n"
        "  enable: [acme.one]\n  config:\n    acme.one: {label: a}\n"
        "    acme.one: {label: b}\n",
    )
    _write(
        kernel,
        "notenabledprio",
        _preset("notenabledprio", enable=["acme.one"], priority={"acme.two": 5}),
    )

    service = _service(kernel)
    listing = service.list_presets()
    by_id = {item.id: item for item in listing.workbenches}
    assert set(by_id) == {
        "good", "broken", "extra", "idmis", "dup", "unknown", "notenabled",
        "badprio", "badtype", "dupkey", "notenabledprio",
    }
    assert by_id["good"].valid is True
    assert by_id["good"].issues == []
    assert by_id["broken"].valid is False
    assert "invalid_manifest" in _issues(by_id["broken"])
    assert "invalid_manifest" in _issues(by_id["extra"])
    assert _issues(by_id["idmis"])["id_mismatch"]["declared_id"] == "other"
    assert _issues(by_id["dup"])["duplicate_plugin_id"]["plugin_id"] == "acme.one"
    assert _issues(by_id["unknown"])["unknown_plugin"]["plugin_id"] == "ghost"
    assert _issues(by_id["notenabled"])["plugin_not_enabled"]["plugin_id"] == "acme.two"
    assert _issues(by_id["notenabledprio"])["plugin_not_enabled"]["plugin_id"] == "acme.two"
    assert _issues(by_id["badprio"])["invalid_priority"]["priority"] == 1_000_000
    assert "invalid_priority" in _issues(by_id["badtype"])
    assert "duplicate_key" in _issues(by_id["dupkey"])
    # No config value leaks into the list projection.
    assert "CONFIG-VALUE-DO-NOT-LEAK" not in listing.model_dump_json()


def test_no_workbench_directory_is_not_an_error(
    kernel_factory: Any, tmp_path: Path
) -> None:
    kernel = kernel_factory(tmp_path / "kernel")
    service = _service(kernel)
    assert service.list_presets().workbenches == []


def test_corrupt_state_is_isolated_and_diagnosed(
    kernel_factory: Any, tmp_path: Path
) -> None:
    kernel = kernel_factory(tmp_path / "kernel")
    (kernel.ctx.home_dir / "workbench-state.yml").write_text(
        "schema_version: 1\npriority: [not, a, map]\n", encoding="utf-8"
    )
    service = _service(kernel)
    assert service.priority_overrides() == {}
    assert kernel.ctx.priority_overrides() == {}
    assert service.state_issue is not None
    assert service.state_issue.code == "workbench_state_invalid"
    assert any(
        item["code"] == "workbench_state_invalid" for item in kernel.ctx.diagnostics()
    )
    listing = service.list_presets()
    assert listing.state_issues
    assert listing.state_issues[0].code == "workbench_state_invalid"


# ── complete-set semantics / required plugins ────────────────────────────────


def test_complete_set_disables_unlisted_optional_but_keeps_required(
    plugin_factory: PluginFactory, tmp_path: Path
) -> None:
    required = plugin_factory("acme.req", key="req")
    keep = plugin_factory("acme.keep", key="keep")
    drop = plugin_factory("acme.drop", key="drop")
    kernel = build_kernel(
        tmp_path / "kernel",
        plugins=[
            ("acme.req", required),
            ("acme.keep", keep),
            ("acme.drop", drop),
        ],
        required_ids=("acme.req",),
    )
    try:
        assert kernel.manager.get("acme.req").required is True

        _write(
            kernel,
            "only",
            _preset(
                "only",
                enable=["acme.keep"],
                config={"acme.req": {"label": "required-kept"}},
            ),
        )
        service = _service(kernel)
        result = service.apply("only")
        assert result.applied is True, result.model_dump()
        assert kernel.manager.get("acme.req").state.value == "active"
        assert kernel.manager.get("acme.req").config["label"] == "required-kept"
        assert kernel.manager.get("acme.keep").state.value == "active"
        assert kernel.manager.get("acme.drop").state.value == "disabled"
        assert "acme.drop" in result.changes.disabled
        assert "acme.req" not in result.changes.disabled
    finally:
        kernel.close()


# ── preflight: missing providers / ties / zero changes ───────────────────────


def test_missing_provider_details_and_preflight_zero_changes(
    kernel_factory: Any, plugin_factory: PluginFactory, tmp_path: Path
) -> None:
    provider = plugin_factory("acme.provider", key="svc", priority=10)
    consumer = plugin_factory(
        "acme.consumer", key="consumer", inject=("svc",), priority=0
    )
    kernel = kernel_factory(
        tmp_path / "kernel",
        plugins=[("acme.provider", provider), ("acme.consumer", consumer)],
    )
    assert kernel.ctx.service_record("svc").winner == "acme.provider"
    _write(kernel, "onlyconsumer", _preset("onlyconsumer", enable=["acme.consumer"]))
    _write(
        kernel,
        "needsvc",
        _preset("needsvc", enable=[], required_services=["svc"]),
    )
    service = _service(kernel)

    summary = service.get("onlyconsumer")
    assert summary.valid is False
    missing = _issues(summary)["missing_provider"]
    assert missing["service"] == "svc"
    assert missing["required_by"] == ["acme.consumer"]
    assert missing["candidates"] == ["acme.provider"]

    result = service.apply("onlyconsumer")
    assert result.applied is False
    assert result.success is False
    assert result.error is not None and result.error.code == "workbench_invalid"
    assert result.rollback.attempted is False
    assert result.rollback.complete is True
    assert kernel.manager.get("acme.provider").state.value == "active"
    assert kernel.manager.get("acme.consumer").state.value == "active"
    assert kernel.ctx.priority_overrides() == {}
    assert not (kernel.ctx.home_dir / "workbench-state.yml").exists()

    need = _issues(service.get("needsvc"))["missing_provider"]
    assert need["required_by"] == ["services.required"]
    assert need["candidates"] == ["acme.provider"]


def test_required_service_top_priority_tie_is_a_defect(
    kernel_factory: Any, plugin_factory: PluginFactory, tmp_path: Path
) -> None:
    first = plugin_factory("acme.first", key="tie", priority=10)
    second = plugin_factory("acme.second", key="tie", priority=20)
    kernel = kernel_factory(
        tmp_path / "kernel",
        plugins=[("acme.first", first), ("acme.second", second)],
    )
    _write(
        kernel,
        "tie",
        _preset(
            "tie",
            enable=["acme.first", "acme.second"],
            priority={"acme.first": 20, "acme.second": 20},
            required_services=["tie"],
        ),
    )
    service = _service(kernel)
    summary = service.get("tie")
    issue = _issues(summary)["required_service_tie"]
    assert issue["service"] == "tie"
    assert issue["priority"] == 20
    assert issue["providers"] == ["acme.first", "acme.second"]
    result = service.apply("tie")
    assert result.applied is False
    assert result.rollback.attempted is False

    # A distinguishable pair is allowed and follows the normal election rule.
    _write(
        kernel,
        "ok",
        _preset(
            "ok",
            enable=["acme.first", "acme.second"],
            priority={"acme.first": 30, "acme.second": 20},
            required_services=["tie"],
        ),
    )
    ok = service.apply("ok")
    assert ok.applied is True
    assert kernel.ctx.service_record("tie").winner == "acme.first"


# ── topo order / config application ──────────────────────────────────────────


def test_enable_and_disable_follow_inject_dependency_order(
    kernel_factory: Any, plugin_factory: PluginFactory, tmp_path: Path
) -> None:
    apply_body_provider = (
        "    import support as _s\n"
        '    _s.PLUGIN_OBSERVATIONS.setdefault("events", []).append("apply:" + PLUGIN.id)\n'
        '    ctx.provide("svc", service, priority=PLUGIN.priority)\n'
        "    def _dispose():\n"
        '        _s.PLUGIN_OBSERVATIONS.setdefault("events", []).append("dispose:" + PLUGIN.id)\n'
        "    return _dispose\n"
    )
    apply_body_consumer = (
        "    import support as _s\n"
        '    _s.PLUGIN_OBSERVATIONS.setdefault("events", []).append("apply:" + PLUGIN.id)\n'
        '    ctx.require("svc")\n'
        '    ctx.provide("consumer", service, priority=PLUGIN.priority)\n'
        "    def _dispose():\n"
        '        _s.PLUGIN_OBSERVATIONS.setdefault("events", []).append("dispose:" + PLUGIN.id)\n'
        "    return _dispose\n"
    )
    provider = plugin_factory(
        "acme.provider",
        key="svc",
        config_fields="    mode: str = 'auto'",
        apply_body=apply_body_provider,
    )
    consumer = plugin_factory(
        "acme.consumer",
        key="consumer",
        inject=("svc",),
        config_fields="    mode: str = 'auto'",
        apply_body=apply_body_consumer,
    )
    kernel = kernel_factory(
        tmp_path / "kernel",
        plugins=[("acme.provider", provider), ("acme.consumer", consumer)],
    )
    kernel.manager.disable("acme.consumer")
    kernel.manager.disable("acme.provider")
    support.PLUGIN_OBSERVATIONS.clear()

    _write(
        kernel,
        "both",
        _preset(
            "both",
            enable=["acme.provider", "acme.consumer"],
            config={
                "acme.provider": {"mode": "new"},
                "acme.consumer": {"mode": "new"},
            },
        ),
    )
    service = _service(kernel)
    try:
        result = service.apply("both")
        assert result.applied is True, result.model_dump()
        events = support.PLUGIN_OBSERVATIONS["events"]
        assert events.index("apply:acme.provider") < events.index("apply:acme.consumer")
        assert kernel.manager.get("acme.provider").config["mode"] == "new"
        assert kernel.manager.get("acme.consumer").config["mode"] == "new"

        support.PLUGIN_OBSERVATIONS.clear()
        _write(kernel, "none", _preset("none", enable=[]))
        result = service.apply("none")
        assert result.applied is True, result.model_dump()
        events = support.PLUGIN_OBSERVATIONS["events"]
        assert events.index("dispose:acme.consumer") < events.index("dispose:acme.provider")
    finally:
        support.PLUGIN_OBSERVATIONS.clear()


# ── priority overrides ───────────────────────────────────────────────────────


def test_priority_override_election_persistence_and_switch_clears_old(
    kernel_factory: Any, plugin_factory: PluginFactory, tmp_path: Path
) -> None:
    low = plugin_factory("acme.low", key="svc", priority=1)
    high = plugin_factory("acme.high", key="svc", priority=5)
    consumer = plugin_factory(
        "acme.cons", key="consumer", inject=("svc",), priority=0
    )
    kernel = kernel_factory(
        tmp_path / "kernel",
        plugins=[
            ("acme.low", low),
            ("acme.high", high),
            ("acme.cons", consumer),
        ],
    )
    assert kernel.ctx.service_record("svc").winner == "acme.high"
    _write(
        kernel,
        "a",
        _preset(
            "a",
            enable=["acme.low", "acme.high", "acme.cons"],
            priority={"acme.low": 900},
        ),
    )
    _write(
        kernel,
        "b",
        _preset(
            "b",
            enable=["acme.low", "acme.high", "acme.cons"],
            priority={"acme.high": 900},
        ),
    )
    service = _service(kernel)

    first = service.apply("a")
    assert first.applied is True, first.model_dump()
    assert kernel.ctx.service_record("svc").winner == "acme.low"
    assert kernel.manager.get("acme.low").priority == 900
    assert kernel.manager.get("acme.high").priority == 5
    assert kernel.ctx.priority_overrides() == {"acme.low": 900}
    state_text = (kernel.ctx.home_dir / "workbench-state.yml").read_text(encoding="utf-8")
    assert "acme.low: 900" in state_text
    assert "acme.high" not in state_text

    second = service.apply("b")
    assert second.applied is True, second.model_dump()
    assert kernel.ctx.service_record("svc").winner == "acme.high"
    assert kernel.manager.get("acme.low").priority == 1
    assert kernel.manager.get("acme.high").priority == 900
    assert kernel.ctx.priority_overrides() == {"acme.high": 900}
    final_state = (kernel.ctx.home_dir / "workbench-state.yml").read_text(encoding="utf-8")
    assert "acme.low" not in final_state
    assert "acme.high: 900" in final_state


def test_single_plugin_multiple_services_share_one_override(
    kernel_factory: Any, plugin_factory: PluginFactory, tmp_path: Path
) -> None:
    multi = plugin_factory(
        "acme.multi",
        provides=("left", "right"),
        priority=1,
        apply_body=(
            '    ctx.provide("left", service, priority=PLUGIN.priority)\n'
            '    return ctx.provide("right", service, priority=PLUGIN.priority)\n'
        ),
    )
    kernel = kernel_factory(tmp_path / "kernel", plugins=[("acme.multi", multi)])
    _write(
        kernel,
        "multi",
        _preset("multi", enable=["acme.multi"], priority={"acme.multi": 77}),
    )
    result = _service(kernel).apply("multi")
    assert result.applied is True
    assert kernel.manager.get("acme.multi").priority == 77
    for key in ("left", "right"):
        record = kernel.ctx.service_record(key)
        candidate = record.candidate("acme.multi")
        assert candidate is not None and candidate.priority == 77


def test_startup_state_is_loaded_before_plugin_apply_and_loader_order(
    kernel_factory: Any, plugin_factory: PluginFactory, tmp_path: Path
) -> None:
    low = plugin_factory("acme.low", key="low", priority=1)
    high = plugin_factory("acme.high", key="high", priority=5)
    kernel = kernel_factory(tmp_path / "kernel")
    (kernel.ctx.home_dir / "workbench-state.yml").write_text(
        "schema_version: 1\npriority:\n  acme.low: 100\n", encoding="utf-8"
    )
    # Assemble the service (and load the state) BEFORE entries are applied.
    service = _service(kernel)
    assert service.priority_overrides() == {"acme.low": 100}
    assert kernel.ctx.priority_overrides() == {"acme.low": 100}
    kernel.loader.apply_all(
        [
            PluginEntry(id="acme.low", module=str(low), source="insert"),
            PluginEntry(id="acme.high", module=str(high), source="insert"),
        ]
    )
    assert kernel.loader.load_order("acme.low") < kernel.loader.load_order("acme.high")
    assert kernel.manager.get("acme.low").priority == 100
    assert kernel.manager.get("acme.high").priority == 5


def test_priority_state_survives_restart(
    plugin_factory: PluginFactory, tmp_path: Path
) -> None:
    low = plugin_factory("acme.low", key="svc", priority=1)
    high = plugin_factory("acme.high", key="svc", priority=5)
    root = tmp_path / "shared-home"

    first = make_kernel(
        root,
        plugins=[("acme.low", low), ("acme.high", high)],
    )
    try:
        _workbench_dir(first)
        (first.ctx.home_dir / "workbenches" / "a.yml").write_text(
            _preset(
                "a",
                enable=["acme.low", "acme.high"],
                priority={"acme.low": 900},
            ),
            encoding="utf-8",
        )
        assert _service(first).apply("a").applied is True
        assert first.ctx.service_record("svc").winner == "acme.low"
    finally:
        first.close()

    second = make_kernel(root)
    try:
        service = _service(second)
        assert second.ctx.priority_overrides() == {"acme.low": 900}
        second.loader.apply_all(
            [
                PluginEntry(id="acme.low", module=str(low), source="insert"),
                PluginEntry(id="acme.high", module=str(high), source="insert"),
            ]
        )
        assert second.ctx.service_record("svc").winner == "acme.low"
        assert second.manager.get("acme.low").priority == 900
        assert service.priority_overrides() == {"acme.low": 900}
    finally:
        second.close()


# ── rollback ─────────────────────────────────────────────────────────────────


def _failing_plugin_body() -> str:
    return (
        "    if config.fail:\n"
        '        raise RuntimeError("configured failure")\n'
        "    if PLUGIN.provides:\n"
        "        ctx.provide(PLUGIN.provides[0], service, priority=PLUGIN.priority)\n"
    )


def test_apply_failure_rolls_back_config_priority_and_enabled(
    kernel_factory: Any, plugin_factory: PluginFactory, tmp_path: Path
) -> None:
    good = plugin_factory(
        "acme.good",
        key="first",
        priority=1,
        apply_body=(
            '    ctx.provide("first", service, priority=PLUGIN.priority)\n'
            '    def _dispose():\n'
            '        import support as _s\n'
            '        _s.PLUGIN_OBSERVATIONS.setdefault("events", []).append("dispose:" + PLUGIN.id)\n'
            "    return _dispose\n"
        ),
    )
    bad = plugin_factory(
        "acme.bad",
        key="second",
        inject=("first",),
        config_fields="    fail: bool = False",
        priority=2,
        apply_body=_failing_plugin_body(),
    )
    kernel = kernel_factory(
        tmp_path / "kernel",
        plugins=[("acme.good", good), ("acme.bad", bad)],
    )
    kernel.manager.disable("acme.bad")
    kernel.manager.disable("acme.good")
    kernel.manager.set_config("acme.bad", {"label": "acme.bad", "fail": True})
    _write(
        kernel,
        "break",
        _preset(
            "break",
            enable=["acme.good", "acme.bad"],
            priority={"acme.good": 900},
        ),
    )
    result = _service(kernel).apply("break")
    assert result.applied is False
    assert result.success is False
    assert result.error is not None
    assert result.rollback.attempted is True
    assert result.rollback.complete is True, result.rollback.model_dump()
    assert result.rollback.errors == []
    assert kernel.manager.get("acme.good").state.value == "disabled"
    assert kernel.manager.get("acme.bad").state.value == "disabled"
    assert kernel.ctx.priority_overrides() == {}
    assert not (kernel.ctx.home_dir / "workbench-state.yml").exists()


def test_config_apply_failure_restores_previous_config_and_active_plugin(
    kernel_factory: Any, plugin_factory: PluginFactory, tmp_path: Path
) -> None:
    one = plugin_factory(
        "acme.one",
        key="one",
        config_fields="    mode: str = 'good'\n    fail: bool = False",
        apply_body=_failing_plugin_body(),
    )
    two = plugin_factory("acme.two", key="two", priority=5)
    kernel = kernel_factory(
        tmp_path / "kernel",
        plugins=[("acme.one", one), ("acme.two", two)],
    )
    _write(
        kernel,
        "bad",
        _preset(
            "bad",
            enable=["acme.one"],
            config={"acme.one": {"mode": "bad", "fail": True}},
            priority={"acme.one": 900},
        ),
    )
    result = _service(kernel).apply("bad")
    assert result.applied is False
    assert result.error is not None and result.error.code == "plugin_apply"
    assert result.rollback.attempted is True
    assert result.rollback.complete is True, result.rollback.model_dump()
    assert kernel.manager.get("acme.one").state.value == "active"
    assert kernel.manager.get("acme.one").config["fail"] is False
    assert kernel.manager.get("acme.two").state.value == "active"
    assert kernel.ctx.priority_overrides() == {}
    assert not (kernel.ctx.home_dir / "workbench-state.yml").exists()


def test_rollback_failure_is_reported_not_hidden(
    kernel_factory: Any,
    plugin_factory: PluginFactory,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    good = plugin_factory("acme.good", key="first", priority=1)
    bad = plugin_factory(
        "acme.bad",
        key="second",
        inject=("first",),
        config_fields="    fail: bool = False",
        priority=2,
        apply_body=_failing_plugin_body(),
    )
    kernel = kernel_factory(
        tmp_path / "kernel",
        plugins=[("acme.good", good), ("acme.bad", bad)],
    )
    kernel.manager.disable("acme.bad")
    kernel.manager.disable("acme.good")
    kernel.manager.set_config("acme.bad", {"label": "acme.bad", "fail": True})
    _write(
        kernel,
        "break",
        _preset("break", enable=["acme.good", "acme.bad"]),
    )

    def busy_disable(plugin_id: str, **_: Any) -> Any:
        raise PluginWriteBusyError(
            "rollback lane is busy",
            details={"plugin_id": plugin_id, "operation": "disable"},
        )

    monkeypatch.setattr(kernel.manager, "disable", busy_disable)
    result = _service(kernel).apply("break")
    assert result.applied is False
    assert result.rollback.attempted is True
    assert result.rollback.complete is False
    codes = {item.code for item in result.rollback.errors}
    assert "plugin_write_busy" in codes
    assert "enabled_state_mismatch" in codes
    assert kernel.manager.get("acme.good").state.value == "active"


def test_single_flight_workbench_apply_is_busy_with_holder(
    kernel_factory: Any, plugin_factory: PluginFactory, tmp_path: Path
) -> None:
    path = plugin_factory(
        "acme.gate",
        key="gate",
        apply_body=(
            "    import support as _s\n"
            '    _gate = _s.PLUGIN_GATES.get("wb-busy")\n'
            '    if _gate is not None:\n'
            "        _entered = _s.PLUGIN_GATE_ENTERED.get('wb-busy')\n"
            "        if _entered is not None:\n"
            "            _entered.set()\n"
            "        _gate.wait(30)\n"
            '    return ctx.provide("gate", service, priority=PLUGIN.priority)\n'
        ),
    )
    kernel = kernel_factory(tmp_path / "kernel", plugins=[("acme.gate", path)])
    kernel.manager.disable("acme.gate")
    _write(kernel, "gate", _preset("gate", enable=["acme.gate"]))
    service = _service(kernel)
    release = threading.Event()
    entered = threading.Event()
    support.PLUGIN_GATES["wb-busy"] = release
    support.PLUGIN_GATE_ENTERED["wb-busy"] = entered
    results: list[Any] = []
    errors: list[BaseException] = []

    def first_apply() -> None:
        try:
            results.append(service.apply("gate"))
        except BaseException as exc:  # pragma: no cover - asserted below
            errors.append(exc)

    worker = threading.Thread(target=first_apply, name="wb-first-apply")
    worker.start()
    try:
        assert entered.wait(5), "the plugin never entered its gated apply()"
        before = time.monotonic()
        with pytest.raises(PluginWriteBusyError) as caught:
            service.apply("gate")
        elapsed = time.monotonic() - before
        assert elapsed < 1.0
        details = caught.value.details
        assert details["scope"] == "workbench"
        assert details["operation"] == "apply"
        assert details["preset_id"] == "gate"
        assert details["holder"]["preset_id"] == "gate"
        assert details["holder"]["operation"] == "apply"
        assert details["holder"]["started_at"].endswith("Z")
    finally:
        release.set()
        worker.join(5)
        support.PLUGIN_GATES.pop("wb-busy", None)
        support.PLUGIN_GATE_ENTERED.pop("wb-busy", None)

    assert not worker.is_alive()
    assert errors == []
    assert len(results) == 1 and results[0].applied is True
    assert kernel.manager.get("acme.gate").state.value == "active"


def test_webui_winner_change_marks_reload_required(
    kernel_factory: Any, plugin_factory: PluginFactory, tmp_path: Path
) -> None:
    first = plugin_factory("acme.firstui", key="webui", priority=1)
    second = plugin_factory("acme.secondui", key="webui", priority=2)
    kernel = kernel_factory(
        tmp_path / "kernel",
        plugins=[("acme.firstui", first), ("acme.secondui", second)],
    )
    assert kernel.ctx.service_record("webui").winner == "acme.secondui"
    _write(
        kernel,
        "other",
        _preset(
            "other",
            enable=["acme.firstui", "acme.secondui"],
            priority={"acme.firstui": 100},
        ),
    )
    result = _service(kernel).apply("other")
    assert result.applied is True
    assert result.reload_required is True
    assert result.reload_reasons == ["webui_winner_changed"]
    assert kernel.ctx.service_record("webui").winner == "acme.firstui"


# ── reserved owners / security ───────────────────────────────────────────────


def test_reserved_owner_priority_overrides_are_rejected_and_never_applied(
    kernel_factory: Any, tmp_path: Path
) -> None:
    kernel = kernel_factory(tmp_path / "kernel")
    with pytest.raises(PluginError):
        kernel.ctx.set_priority_overrides({"kernel": 0})
    with pytest.raises(PluginError):
        kernel.ctx.set_priority_overrides({"app": 0})
    assert kernel.ctx.priority_overrides() == {}

    # Even a corrupted in-memory table must not affect kernel/fallback owners.
    kernel.ctx._priority_overrides.update({"kernel": 0, "app": 0})
    kernel.ctx.set_load_order("kernel", 1)
    kernel.ctx.set_load_order("app", 2)
    kernel_provider = kernel.ctx.provide_kernel(
        "http", object(), priority=KERNEL_PRIORITY
    )
    stack = EffectStack(owner="app")
    with kernel.ctx.plugin_scope("app", stack):
        app_provider = kernel.ctx.provide("demo.reserved_owner", object(), priority=55)
    config_record = kernel.ctx.service_record("config")
    http_record = kernel.ctx.service_record("http")
    demo_record = kernel.ctx.service_record("demo.reserved_owner")
    assert config_record is not None and config_record.winner == "kernel"
    assert config_record.candidate("kernel").priority == KERNEL_PRIORITY
    assert http_record is not None and http_record.winner == "kernel"
    assert http_record.candidate("kernel").priority == KERNEL_PRIORITY
    assert demo_record is not None and demo_record.winner == "app"
    assert demo_record.candidate("app").priority == 55
    kernel_provider()
    app_provider()
    stack.dispose()


def test_manifest_and_state_reject_reserved_owner_priority(
    kernel_factory: Any, plugin_factory: PluginFactory, tmp_path: Path
) -> None:
    one = plugin_factory("acme.one", key="one")
    kernel = kernel_factory(tmp_path / "kernel", plugins=[("acme.one", one)])
    _write(
        kernel,
        "ownerprio",
        "schema_version: 1\nid: ownerprio\ntitle: Owner\nplugins:\n"
        "  enable: [acme.one]\n  priority:\n    kernel: 1\n",
    )
    _write(
        kernel,
        "ownerprioapp",
        "schema_version: 1\nid: ownerprioapp\ntitle: OwnerApp\nplugins:\n"
        "  enable: [acme.one]\n  priority:\n    app: 1\n",
    )
    service = _service(kernel)
    owner = service.get("ownerprio")
    owner_app = service.get("ownerprioapp")
    assert owner.valid is False and owner_app.valid is False
    assert _issues(owner)["invalid_manifest"]
    assert _issues(owner_app)["invalid_manifest"]

    (kernel.ctx.home_dir / "workbench-state.yml").write_text(
        "schema_version: 1\npriority:\n  kernel: 0\n  app: 0\n", encoding="utf-8"
    )
    restarted = _service(kernel)
    assert restarted.priority_overrides() == {}
    assert restarted.state_issue is not None
    assert restarted.state_issue.code == "workbench_state_invalid"
    assert "reserved owner" in restarted.state_issue.message


# ── defensive regressions ───────────────────────────────────────────────────


@pytest.mark.parametrize(
    ("layer", "expected_layer"),
    [("defaults", "defaults"), ("profile", "profile"), ("cli", "cli")],
)
def test_low_layer_disabled_cannot_be_enabled_by_user_or_workbench(
    layer: str,
    expected_layer: str,
    plugin_factory: PluginFactory,
    tmp_path: Path,
) -> None:
    root = tmp_path / "kernel"
    root.mkdir(parents=True, exist_ok=True)
    path = plugin_factory("acme.lowlayered", key="lowlayered")
    cli: dict[str, Any] | None = None
    if layer == "defaults":
        (root / "launcher.default.yml").write_text(
            "schema_version: 1\ndisabled: [acme.lowlayered]\n", encoding="utf-8"
        )
    elif layer == "profile":
        (root / "data").mkdir(parents=True, exist_ok=True)
        (root / "data" / "launcher.yml").write_text(
            "schema_version: 1\ndisabled: [acme.lowlayered]\n", encoding="utf-8"
        )
    else:
        cli = {"disabled": ["acme.lowlayered"]}
    kernel = make_kernel(
        root,
        plugins=[("acme.lowlayered", path)],
        cli=cli,
    )
    try:
        assert kernel.loader.state("acme.lowlayered") == "disabled"
        _write(
            kernel,
            "tryenable",
            _preset("tryenable", enable=["acme.lowlayered"]),
        )
        service = _service(kernel)
        issue = _issues(service.get("tryenable"))["plugin_disabled_by_layer"]
        assert expected_layer in issue["layers"]
        result = service.apply("tryenable")
        assert result.applied is False
        assert result.rollback.attempted is False
        assert kernel.loader.state("acme.lowlayered") == "disabled"

        # The existing user-layer write path cannot bypass a lower layer either.
        kernel.manager.enable("acme.lowlayered")
        assert kernel.loader.state("acme.lowlayered") == "disabled"
    finally:
        kernel.close()


def test_insert_entry_disabled_is_protected(
    kernel_factory: Any, plugin_factory: PluginFactory, tmp_path: Path
) -> None:
    path = plugin_factory("acme.inserted", key="inserted")
    kernel = kernel_factory(tmp_path / "kernel")
    kernel.loader.apply_all(
        [
            PluginEntry(
                id="acme.inserted",
                module=str(path),
                source="insert",
                disabled=True,
            )
        ]
    )
    try:
        assert kernel.loader.state("acme.inserted") == "disabled"
        _write(
            kernel,
            "tryinsert",
            _preset("tryinsert", enable=["acme.inserted"]),
        )
        service = _service(kernel)
        issue = _issues(service.get("tryinsert"))["plugin_disabled_by_layer"]
        assert "entry" in issue["layers"]
        result = service.apply("tryinsert")
        assert result.applied is False
        assert result.rollback.attempted is False
        assert kernel.loader.state("acme.inserted") == "disabled"
    finally:
        kernel.close()


@pytest.mark.parametrize(
    ("exc_factory", "expected_code"),
    [
        (
            lambda: PluginWriteBusyError("rollback reload busy", details={"operation": "reload"}),
            "plugin_write_busy",
        ),
        (lambda: PluginError("rollback reload failed"), "plugin_error"),
        (lambda: RuntimeError("rollback reload boom"), "reload_failed"),
    ],
    ids=["busy", "trellis", "unexpected"],
)
def test_rollback_reload_exceptions_become_rollback_errors(
    exc_factory: Any,
    expected_code: str,
    kernel_factory: Any,
    plugin_factory: PluginFactory,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    good = plugin_factory(
        "acme.a",
        key="first",
        config_fields="    mode: str = 'good'",
        priority=1,
    )
    bad = plugin_factory(
        "acme.b",
        key="second",
        inject=("first",),
        config_fields="    fail: bool = False",
        priority=2,
        apply_body=_failing_plugin_body(),
    )
    kernel = kernel_factory(
        tmp_path / "kernel",
        plugins=[("acme.a", good), ("acme.b", bad)],
    )
    kernel.manager.disable("acme.b")
    kernel.manager.set_config("acme.b", {"label": "acme.b", "fail": True})
    _write(
        kernel,
        "break",
        _preset(
            "break",
            enable=["acme.a", "acme.b"],
            config={"acme.a": {"mode": "changed"}},
        ),
    )

    def failing_reload(plugin_id: str, **_: Any) -> Any:
        raise exc_factory()

    # acme.a's forward config write uses Loader.reload internally (manager
    # set_config), so patching the manager reload only breaks rollback step 4.
    monkeypatch.setattr(kernel.manager, "reload", failing_reload)
    result = _service(kernel).apply("break")
    assert result.applied is False
    assert result.error is not None
    assert result.error.code == "plugin_apply"
    assert result.rollback.attempted is True
    assert result.rollback.complete is False
    assert "acme.a" in result.changes.configured
    reload_errors = [item for item in result.rollback.errors if item.step == "reload"]
    assert reload_errors
    assert any(item.code == expected_code for item in reload_errors)
    assert any(item.plugin_id == "acme.a" for item in reload_errors)
    assert kernel.manager.get("acme.a").config["mode"] == "good"
