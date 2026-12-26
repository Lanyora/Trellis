"""HTTP surface for workbench presets (``/api/workbenches``)."""

from __future__ import annotations

import threading
from pathlib import Path
from typing import Any

import support
from support import AppClient, PluginFactory, boot_app


def _write(home: Path, name: str, text: str) -> None:
    directory = home / "workbenches"
    directory.mkdir(parents=True, exist_ok=True)
    (directory / f"{name}.yml").write_text(text, encoding="utf-8")


def _secret_preset() -> str:
    return (
        "schema_version: 1\n"
        "id: secret\n"
        "title: Secret\n"
        "plugins:\n"
        "  enable: [acme.secret]\n"
        "  config:\n"
        "    acme.secret: {label: via-workbench, token: top-secret}\n"
        "services:\n"
        "  required: [secret.svc]\n"
    )


def test_http_list_apply_unknown_body_csrf_and_no_config_leak(tmp_path: Path) -> None:
    home = tmp_path / "home"
    factory = PluginFactory(home / "plugins")
    factory(
        "acme.secret",
        key="secret.svc",
        config_fields="    token: str = Field('', repr=False)",
    )
    _write(home, "secret", _secret_preset())
    _write(
        home,
        "bad",
        "schema_version: 1\nid: bad\ntitle: Bad\nplugins:\n"
        "  enable: [acme.secret]\nservices:\n  required: [missing.svc]\n",
    )
    launcher = boot_app(home)
    try:
        client = AppClient(launcher.port)
        listing = client.get("/api/workbenches")
        assert listing.status == 200
        assert "top-secret" not in listing.text
        assert "via-workbench" not in listing.text
        by_id = {item["id"]: item for item in listing.json["workbenches"]}
        assert by_id["secret"]["valid"] is True
        assert by_id["secret"]["issues"] == []
        assert by_id["bad"]["valid"] is False
        assert by_id["bad"]["issues"][0]["code"] == "missing_provider"
        assert by_id["bad"]["issues"][0]["details"]["service"] == "missing.svc"
        assert listing.json["priority_overrides"] == {}

        detail = client.get("/api/workbenches/secret")
        assert detail.status == 200
        assert detail.json["id"] == "secret"

        applied = client.post("/api/workbenches/secret/apply")
        assert applied.status == 200
        payload = applied.json
        assert payload["id"] == "secret"
        assert payload["applied"] is True
        assert payload["success"] is True
        assert payload["error"] is None
        assert payload["rollback"] == {
            "attempted": False,
            "complete": True,
            "errors": [],
        }
        assert payload["reload_required"] is False
        assert payload["reload_reasons"] == []
        records = {
            item["id"]: item for item in client.get("/api/plugins").json["plugins"]
        }
        assert records["acme.secret"]["config"]["label"] == "via-workbench"
        assert records["acme.secret"]["config"]["token"] == "***"
        assert "top-secret" not in client.get("/api/workbenches").text

        unknown = client.post("/api/workbenches/ghost/apply")
        assert unknown.status == 404
        assert unknown.code == "unknown_workbench"

        invalid_body = client.post(
            "/api/workbenches/secret/apply", {"unexpected": True}
        )
        assert invalid_body.status == 400
        assert invalid_body.code == "invalid_request"

        invalid_id = client.post("/api/workbenches/Bad-Id/apply")
        assert invalid_id.status == 400
        assert invalid_id.code == "invalid_request"

        no_csrf = client.post("/api/workbenches/secret/apply", csrf=False)
        assert no_csrf.status == 403
        assert no_csrf.code == "forbidden"

        bad_apply = client.post("/api/workbenches/bad/apply")
        assert bad_apply.status == 200
        assert bad_apply.json["applied"] is False
        assert bad_apply.json["success"] is False
        assert bad_apply.json["error"]["code"] == "workbench_invalid"
        assert bad_apply.json["error"]["details"]["issues"][0]["code"] == "missing_provider"
        assert bad_apply.json["rollback"]["attempted"] is False
        after_bad = {
            item["id"]: item for item in client.get("/api/plugins").json["plugins"]
        }
        assert after_bad["acme.secret"]["config"]["token"] == "***"
    finally:
        launcher.stop()


def test_http_apply_can_enable_a_plugin_disabled_at_startup(tmp_path: Path) -> None:
    home = tmp_path / "home"
    factory = PluginFactory(home / "plugins")
    factory("acme.off", key="off")
    (home / "launcher.local.yml").write_text(
        "schema_version: 1\ndisabled: [acme.off]\n", encoding="utf-8"
    )
    _write(
        home,
        "back",
        "schema_version: 1\nid: back\ntitle: Back\nplugins:\n"
        "  enable: [acme.off]\n",
    )
    launcher = boot_app(home)
    try:
        client = AppClient(launcher.port)
        before = {
            item["id"]: item for item in client.get("/api/plugins").json["plugins"]
        }
        assert before["acme.off"]["state"] == "disabled"

        applied = client.post("/api/workbenches/back/apply")
        assert applied.status == 200
        assert applied.json["applied"] is True, applied.json
        after = {
            item["id"]: item for item in client.get("/api/plugins").json["plugins"]
        }
        assert after["acme.off"]["state"] == "active"
    finally:
        launcher.stop()


def test_app_starts_with_corrupt_workbench_state(tmp_path: Path) -> None:
    home = tmp_path / "home"
    factory = PluginFactory(home / "plugins")
    factory("acme.one", key="one")
    _write(
        home,
        "one",
        "schema_version: 1\nid: one\ntitle: One\nplugins:\n  enable: [acme.one]\n",
    )
    (home / "workbench-state.yml").write_text(
        "schema_version: 1\npriority: [broken\n", encoding="utf-8"
    )
    launcher = boot_app(home)
    try:
        client = AppClient(launcher.port)
        health = client.get("/api/health")
        assert health.status == 200
        listing = client.get("/api/workbenches")
        assert listing.status == 200
        assert listing.json["workbenches"][0]["valid"] is True
        assert listing.json["state_issues"][0]["code"] == "workbench_state_invalid"
        assert listing.json["priority_overrides"] == {}

        applied = client.post("/api/workbenches/one/apply")
        assert applied.status == 200
        assert applied.json["applied"] is True
        assert client.get("/api/workbenches").json["state_issues"] == []
        state_text = (home / "workbench-state.yml").read_text(encoding="utf-8")
        assert "schema_version: 1" in state_text
        assert "priority: {}" in state_text
    finally:
        launcher.stop()


def test_http_apply_config_conflict_returns_409_with_rollback(tmp_path: Path) -> None:
    home = tmp_path / "home"
    factory = PluginFactory(home / "plugins")
    factory("acme.a", key="a", apply_gate="http-wb-conflict")
    factory("acme.b", key="b", config_fields="    mode: str = 'auto'")
    _write(
        home,
        "conflict",
        "schema_version: 1\nid: conflict\ntitle: Conflict\nplugins:\n"
        "  enable: [acme.a, acme.b]\n  config:\n"
        "    acme.b: {label: from-workbench, mode: from-workbench}\n",
    )
    launcher = boot_app(home)
    try:
        client = AppClient(launcher.port)
        disabled = client.post("/api/plugins/acme.a/toggle", {"enabled": False})
        assert disabled.status == 200

        release = threading.Event()
        entered = threading.Event()
        support.PLUGIN_GATES["http-wb-conflict"] = release
        support.PLUGIN_GATE_ENTERED["http-wb-conflict"] = entered
        results: list[Any] = []
        errors: list[BaseException] = []

        def apply_later() -> None:
            try:
                results.append(client.post("/api/workbenches/conflict/apply"))
            except BaseException as exc:  # pragma: no cover - asserted below
                errors.append(exc)

        worker = threading.Thread(target=apply_later, name="http-wb-conflict")
        worker.start()
        try:
            assert entered.wait(5), "the plugin never entered its gated apply()"
            changed = client.put(
                "/api/plugins/acme.b/config",
                {"config": {"label": "outside", "mode": "outside"}},
            )
            assert changed.status == 200
        finally:
            release.set()
            worker.join(5)
            support.PLUGIN_GATES.pop("http-wb-conflict", None)
            support.PLUGIN_GATE_ENTERED.pop("http-wb-conflict", None)

        assert not worker.is_alive()
        assert errors == []
        assert len(results) == 1
        conflict = results[0]
        assert conflict.status == 409
        assert conflict.code == "config_conflict"
        details = conflict.json["error"]["details"]
        assert details["plugin_id"] == "acme.b"
        assert details["rollback"]["attempted"] is True
        assert details["rollback"]["complete"] is True
        assert "acme.a" in details["changes"]["enabled"]

        records = {
            item["id"]: item for item in client.get("/api/plugins").json["plugins"]
        }
        assert records["acme.a"]["state"] == "disabled"
        assert records["acme.b"]["config"]["mode"] == "outside"
    finally:
        launcher.stop()


def test_http_busy_apply_returns_503_with_holder(tmp_path: Path) -> None:
    home = tmp_path / "home"
    factory = PluginFactory(home / "plugins")
    factory("acme.gate", key="gate", apply_gate="http-wb-busy")
    _write(
        home,
        "gate",
        "schema_version: 1\nid: gate\ntitle: Gate\nplugins:\n"
        "  enable: [acme.gate]\n",
    )
    launcher = boot_app(home)
    try:
        client = AppClient(launcher.port)
        disabled = client.post(
            "/api/plugins/acme.gate/toggle", {"enabled": False}
        )
        assert disabled.status == 200
        assert disabled.json["state"] == "disabled"

        release = threading.Event()
        entered = threading.Event()
        support.PLUGIN_GATES["http-wb-busy"] = release
        support.PLUGIN_GATE_ENTERED["http-wb-busy"] = entered
        results: list[Any] = []
        errors: list[BaseException] = []

        def first_apply() -> None:
            try:
                results.append(client.post("/api/workbenches/gate/apply"))
            except BaseException as exc:  # pragma: no cover - asserted below
                errors.append(exc)

        worker = threading.Thread(target=first_apply, name="http-wb-apply")
        worker.start()
        try:
            assert entered.wait(5), "the plugin never entered its gated apply()"
            busy = client.post("/api/workbenches/gate/apply")
            assert busy.status == 503
            assert busy.code == "plugin_write_busy"
            details = busy.json["error"]["details"]
            assert details["scope"] == "workbench"
            assert details["operation"] == "apply"
            assert details["preset_id"] == "gate"
            assert details["holder"]["preset_id"] == "gate"
            assert details["holder"]["operation"] == "apply"
            assert details["holder"]["started_at"].endswith("Z")
        finally:
            release.set()
            worker.join(5)
            support.PLUGIN_GATES.pop("http-wb-busy", None)
            support.PLUGIN_GATE_ENTERED.pop("http-wb-busy", None)

        assert not worker.is_alive()
        assert errors == []
        assert len(results) == 1
        assert results[0].status == 200
        assert results[0].json["applied"] is True
    finally:
        launcher.stop()
