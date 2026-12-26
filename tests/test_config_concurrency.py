"""Deterministic tests for the config single-writer lock + content-revision CAS.

Contract: ``docs/http-api.md`` §4 (CAS conflict and HTTP surface). Determinism rules used throughout this module:

* concurrency is started with :class:`threading.Barrier` — every worker enters the
  critical section at the same instant instead of racing a timer;
* assertions only run after every worker thread has been joined;
* no ``sleep`` anywhere, and every wait has an explicit timeout so a regression
  fails loudly instead of hanging the suite.
"""

from __future__ import annotations

import hashlib
import json
import threading
from collections.abc import Callable
from functools import partial
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
import yaml
from pydantic import BaseModel, ConfigDict

from support import AppClient, PluginFactory, make_kernel
from trellis.services.config import (
    ConfigConflictError,
    DefaultConfigService,
)
from trellis.services.http import DefaultHttpHost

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


# ── helpers ─────────────────────────────────────────────────────────────────


def _documented_revision(value: Any) -> str:
    """The exact canonical SHA-256 prefix revision formula."""
    canonical = json.dumps(value, sort_keys=True, ensure_ascii=False, separators=(",", ":"))
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()[:16]


def _write(path: Path, document: object) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        yaml.safe_dump(document, allow_unicode=True, sort_keys=False), encoding="utf-8"
    )


def _env(root: Path) -> SimpleNamespace:
    data_dir = root / "data"
    data_dir.mkdir(parents=True, exist_ok=True)
    return SimpleNamespace(
        data_dir=data_dir,
        defaults=root / "launcher.default.yml",
        profile=data_dir / "launcher.yml",
        user=data_dir / "launcher.local.yml",
    )


def build_service(
    env: SimpleNamespace,
    *,
    defaults: dict | None = None,
    profile: dict | None = None,
    user: dict | None = None,
    model: type[BaseModel] | None = DemoConfig,
) -> DefaultConfigService:
    _write(env.defaults, DEFAULTS_DOC if defaults is None else defaults)
    if profile is not None:
        _write(env.profile, profile)
    if user is not None:
        _write(env.user, user)
    service = DefaultConfigService(env.data_dir, defaults_path=env.defaults)
    if model is not None:
        service.register_config_model("acme.demo", model)
    return service


def _barriered(barrier: threading.Barrier, action: Callable[[], None]) -> Callable[[], None]:
    """Wrap ``action`` so all workers meet at ``barrier`` before touching state."""

    def run() -> None:
        barrier.wait(timeout=30)
        action()

    return run


def _run_workers(
    workers: list[Callable[[], None]], *, timeout: float = 180.0
) -> list[BaseException]:
    """Run every worker in its own thread, join deterministically, collect errors."""
    errors: list[BaseException] = []

    def guarded(action: Callable[[], None]) -> None:
        try:
            action()
        except BaseException as exc:
            errors.append(exc)

    threads = [
        threading.Thread(target=guarded, args=(worker,), daemon=True) for worker in workers
    ]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout)
    assert not any(thread.is_alive() for thread in threads), "a worker thread is stuck"
    return errors


@pytest.fixture
def env(tmp_path: Path) -> SimpleNamespace:
    return _env(tmp_path)


# ── 1. revision stability / formula ─────────────────────────────────────────


def test_revision_matches_the_documented_content_hash(env: SimpleNamespace) -> None:
    service = build_service(env)
    revision = service.revision("acme.demo")
    assert len(revision) == 16
    assert revision == _documented_revision(service.plugin("acme.demo"))
    assert service.revision("unknown.plugin") == _documented_revision({})
    assert service.revision("acme.demo") == revision, "same content → same revision"


def test_revision_changes_when_the_content_changes(env: SimpleNamespace) -> None:
    service = build_service(env)
    before = service.revision("acme.demo")
    service.set_plugin("acme.demo", {"theme": "next"})
    after = service.revision("acme.demo")
    assert after != before
    assert after == _documented_revision(service.plugin("acme.demo"))


def test_revision_survives_a_fresh_reload(env: SimpleNamespace) -> None:
    service = build_service(env)
    service.set_plugin("acme.demo", {"theme": "persisted", "mode": "light"})
    revision = service.revision("acme.demo")

    fresh = DefaultConfigService(env.data_dir, defaults_path=env.defaults)
    fresh.register_config_model("acme.demo", DemoConfig)
    assert fresh.revision("acme.demo") == revision
    assert fresh.plugin("acme.demo") == {"theme": "persisted", "mode": "light"}


def test_disabled_revision_is_a_sorted_union_content_hash(tmp_path: Path) -> None:
    first = build_service(
        _env(tmp_path / "first"), user={"schema_version": 1, "disabled": ["acme.a", "acme.b"]}
    )
    second = build_service(
        _env(tmp_path / "second"), user={"schema_version": 1, "disabled": ["acme.b", "acme.a"]}
    )
    expected = _documented_revision(["acme.a", "acme.b"])
    assert first.disabled_revision() == second.disabled_revision() == expected
    assert first.disabled_revision() != _documented_revision([]), "order-independent hash"
    assert _documented_revision([]) == build_service(_env(tmp_path / "empty")).disabled_revision()


# ── 2. CAS success / conflict at the service layer ──────────────────────────


def test_matching_revision_allows_the_write(env: SimpleNamespace) -> None:
    service = build_service(env)
    revision = service.revision("acme.demo")
    change = service.set_plugin(
        "acme.demo", {"theme": "cas-ok", "mode": "light"}, expected_revision=revision
    )
    assert change.applied is True
    assert service.plugin("acme.demo") == {"theme": "cas-ok", "mode": "light"}
    assert service.revision("acme.demo") != revision


def test_stale_revision_raises_conflict_and_leaves_the_file_untouched(
    env: SimpleNamespace,
) -> None:
    service = build_service(env)
    service.set_plugin("acme.demo", {"theme": "before"})
    stale = service.revision("acme.demo")

    service.set_plugin("acme.demo", {"theme": "concurrent-writer"})
    current = service.revision("acme.demo")
    before_bytes = env.user.read_bytes()

    with pytest.raises(ConfigConflictError) as info:
        service.set_plugin(
            "acme.demo", {"theme": "stale-writer"}, expected_revision=stale
        )

    assert info.value.code == "config_conflict"
    assert info.value.details == {
        "plugin_id": "acme.demo",
        "expected_revision": stale,
        "current_revision": current,
    }
    assert env.user.read_bytes() == before_bytes, "a conflict must not touch the file"
    assert service.plugin("acme.demo")["theme"] == "concurrent-writer"


def test_expected_revision_none_keeps_the_legacy_behaviour(env: SimpleNamespace) -> None:
    service = build_service(env)
    change = service.set_plugin("acme.demo", {"theme": "legacy"})
    assert change.applied is True
    config = service.plugin("acme.demo")
    assert config["theme"] == "legacy"
    assert config["mode"] == "auto", "omitted fields still fall back to model defaults"


def test_toggle_cas_success_and_stale_conflict(env: SimpleNamespace) -> None:
    service = build_service(env)
    initial = service.disabled_revision()
    assert initial == _documented_revision([])

    change = service.set_plugin_enabled("acme.demo", False, expected_revision=initial)
    assert change.applied is True
    assert "acme.demo" in service.effective().disabled
    current = service.disabled_revision()
    assert current == _documented_revision(sorted(service.effective().disabled))

    before_bytes = env.user.read_bytes()
    with pytest.raises(ConfigConflictError) as info:
        service.set_plugin_enabled("other.plugin", False, expected_revision=initial)
    assert info.value.details["plugin_id"] == "other.plugin"
    assert info.value.details["expected_revision"] == initial
    assert info.value.details["current_revision"] == current
    assert env.user.read_bytes() == before_bytes


# ── 3. deterministic concurrency: no lost updates ───────────────────────────


def test_concurrent_set_plugin_never_loses_an_update(env: SimpleNamespace) -> None:
    """4 writers × 20 rounds, all started by one Barrier per round."""
    service = build_service(env, model=None)
    plugin_ids = [f"acme.w{index}" for index in range(4)]
    rounds = 20

    for round_no in range(rounds):
        barrier = threading.Barrier(len(plugin_ids))
        workers: list[Callable[[], None]] = []
        for index, plugin_id in enumerate(plugin_ids):
            workers.append(
                _barriered(
                    barrier,
                    partial(
                        service.set_plugin,
                        plugin_id,
                        {"round": round_no, "value": f"{round_no}-{index}"},
                    ),
                )
            )
        errors = _run_workers(workers)
        assert errors == [], f"round {round_no} workers failed: {errors!r}"
        for index, plugin_id in enumerate(plugin_ids):
            config = service.plugin(plugin_id)
            assert config["round"] == round_no, f"lost update for {plugin_id} in round {round_no}"
            assert config["value"] == f"{round_no}-{index}"

    document = yaml.safe_load(env.user.read_text(encoding="utf-8"))
    assert set(document["plugins"]) == set(plugin_ids), "all four writes are in the USER file"
    assert all(
        document["plugins"][plugin_id]["round"] == rounds - 1 for plugin_id in plugin_ids
    )


def test_concurrent_writers_with_the_same_revision_have_exactly_one_winner(
    env: SimpleNamespace,
) -> None:
    service = build_service(env)
    service.set_plugin("acme.demo", {"theme": "base"})
    base_revision = service.revision("acme.demo")

    barrier = threading.Barrier(2)
    successes: list[str] = []
    conflicts: list[ConfigConflictError] = []

    def writer(theme: str) -> None:
        try:
            service.set_plugin(
                "acme.demo", {"theme": theme}, expected_revision=base_revision
            )
            successes.append(theme)
        except ConfigConflictError as exc:
            conflicts.append(exc)

    errors = _run_workers(
        [_barriered(barrier, partial(writer, "from-a")), _barriered(barrier, partial(writer, "from-b"))]
    )
    assert errors == []
    assert len(successes) == 1, "exactly one CAS writer may win"
    assert len(conflicts) == 1
    assert conflicts[0].code == "config_conflict"

    final = service.plugin("acme.demo")["theme"]
    assert final == successes[0]
    assert conflicts[0].details["current_revision"] == service.revision("acme.demo")


def test_concurrent_toggles_keep_the_disabled_union(env: SimpleNamespace) -> None:
    service = build_service(env, model=None)
    plugin_ids: list[str] = []
    for round_no in range(3):
        ids = [f"acme.d{round_no}_{index}" for index in range(4)]
        plugin_ids.extend(ids)
        barrier = threading.Barrier(len(ids))
        workers = [
            _barriered(barrier, partial(service.set_plugin_enabled, plugin_id, False))
            for plugin_id in ids
        ]
        errors = _run_workers(workers)
        assert errors == [], f"disable round {round_no} failed: {errors!r}"
        assert set(ids) <= set(service.effective().disabled)

    document = yaml.safe_load(env.user.read_text(encoding="utf-8"))
    assert set(document["disabled"]) == set(plugin_ids), "every concurrent disable is persisted"

    for round_no in range(3):
        ids = plugin_ids[round_no * 4 : round_no * 4 + 4]
        barrier = threading.Barrier(len(ids))
        workers = [
            _barriered(barrier, partial(service.set_plugin_enabled, plugin_id, True))
            for plugin_id in ids
        ]
        errors = _run_workers(workers)
        assert errors == [], f"enable round {round_no} failed: {errors!r}"

    assert set(service.effective().disabled) == set()
    document = yaml.safe_load(env.user.read_text(encoding="utf-8"))
    assert document["disabled"] == [], "concurrent enables are not lost either"


# ── 4. HTTP surface (409 + additive fields) ─────────────────────────────────


@pytest.fixture
def surface(tmp_path: Path) -> Any:
    path = PluginFactory(tmp_path / "plugin-src")(
        "acme.demo", key="demo", config_fields="    mode: str = 'auto'"
    )
    kernel = make_kernel(tmp_path / "http", plugins=[("acme.demo", path)])
    host = DefaultHttpHost(kernel.ctx, port=0)
    try:
        yield SimpleNamespace(kernel=kernel, host=host, client=AppClient(host.port))
    finally:
        host.stop()
        kernel.close()


def _record(client: AppClient, plugin_id: str = "acme.demo") -> dict[str, Any]:
    return next(
        item for item in client.get("/api/plugins").json["plugins"] if item["id"] == plugin_id
    )


def test_plugins_endpoint_exposes_both_revisions(surface: SimpleNamespace) -> None:
    payload = surface.client.get("/api/plugins").json
    disabled_revision = payload["disabled_revision"]
    assert isinstance(disabled_revision, str) and len(disabled_revision) == 16
    assert disabled_revision == surface.kernel.config.disabled_revision()

    record = _record(surface.client)
    assert record["config_revision"] == surface.kernel.config.revision("acme.demo")
    assert len(record["config_revision"]) == 16

    single = surface.client.get("/api/plugins/acme.demo").json
    assert single["config_revision"] == record["config_revision"]


def test_http_config_put_returns_409_on_a_stale_revision(surface: SimpleNamespace) -> None:
    client = surface.client
    original = _record(client)["config_revision"]

    changed = client.put(
        "/api/plugins/acme.demo/config",
        {"config": {"label": "first"}, "expected_revision": original},
    )
    assert changed.status == 200
    assert changed.json["applied"] is True
    updated = _record(client)["config_revision"]
    assert updated != original

    stale = client.put(
        "/api/plugins/acme.demo/config",
        {"config": {"label": "second"}, "expected_revision": original},
    )
    assert stale.status == 409
    assert stale.code == "config_conflict"
    details = stale.json["error"]["details"]
    assert details == {
        "plugin_id": "acme.demo",
        "expected_revision": original,
        "current_revision": updated,
    }
    assert _record(client)["config"]["label"] == "first", "a conflict must not be applied"

    legacy = client.put("/api/plugins/acme.demo/config", {"config": {"label": "third"}})
    assert legacy.status == 200, "omitting expected_revision keeps the legacy behaviour"


def test_http_toggle_returns_409_on_a_stale_disabled_revision(
    surface: SimpleNamespace,
) -> None:
    client = surface.client
    original = client.get("/api/plugins").json["disabled_revision"]

    disabled = client.post(
        "/api/plugins/acme.demo/toggle",
        {"enabled": False, "expected_revision": original},
    )
    assert disabled.status == 200
    assert disabled.json["state"] == "disabled"
    updated = client.get("/api/plugins").json["disabled_revision"]
    assert updated != original

    stale = client.post(
        "/api/plugins/acme.demo/toggle",
        {"enabled": True, "expected_revision": original},
    )
    assert stale.status == 409
    assert stale.code == "config_conflict"
    details = stale.json["error"]["details"]
    assert details["plugin_id"] == "acme.demo"
    assert details["expected_revision"] == original
    assert details["current_revision"] == updated
    assert _record(client)["state"] == "disabled", "a conflict must not toggle the plugin"

    legacy = client.post("/api/plugins/acme.demo/toggle", {"enabled": True})
    assert legacy.status == 200
    assert legacy.json["state"] == "active"


def test_http_expected_revision_must_be_a_string(surface: SimpleNamespace) -> None:
    client = surface.client
    config = client.put(
        "/api/plugins/acme.demo/config",
        {"config": {}, "expected_revision": 123},
    )
    assert config.status == 400
    assert config.code == "invalid_request"
    assert config.json["error"]["details"]["field"] == "expected_revision"

    toggle = client.post(
        "/api/plugins/acme.demo/toggle",
        {"enabled": False, "expected_revision": True},
    )
    assert toggle.status == 400
    assert toggle.code == "invalid_request"


def test_http_validation_precedes_the_cas_check(surface: SimpleNamespace) -> None:
    """The documented order is 400/404/422 before 409 (http-api.md §4.2/§4.3)."""
    client = surface.client
    stale = _record(client)["config_revision"]
    assert (
        client.put(
            "/api/plugins/acme.demo/config",
            {"config": {"label": "moved-on"}, "expected_revision": stale},
        ).status
        == 200
    )

    invalid = client.put(
        "/api/plugins/acme.demo/config",
        {"config": {"label": 123}, "expected_revision": stale},
    )
    assert invalid.status == 400
    assert invalid.code == "config_invalid", "model validation runs before the CAS check"

    unknown = client.put(
        "/api/plugins/no.such/config", {"config": {}, "expected_revision": stale}
    )
    assert unknown.status == 404
    assert unknown.code == "unknown_plugin"

    unknown_toggle = client.post(
        "/api/plugins/no.such/toggle", {"enabled": False, "expected_revision": stale}
    )
    assert unknown_toggle.status == 404
    assert unknown_toggle.code == "unknown_plugin"


def test_manager_conflict_is_not_downgraded_to_applied_false(surface: SimpleNamespace) -> None:
    manager = surface.kernel.manager
    manager.set_config("acme.demo", {"label": "base"})
    stale = surface.kernel.config.revision("acme.demo")
    manager.set_config("acme.demo", {"label": "winner"})

    with pytest.raises(ConfigConflictError):
        manager.set_config("acme.demo", {"label": "loser"}, expected_revision=stale)
    assert manager.get("acme.demo").config["label"] == "winner"
