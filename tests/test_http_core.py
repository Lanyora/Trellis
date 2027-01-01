"""HTTP host contract tests: routing, guards, envelopes and the admin surface.

Covers ``docs/http-api.md`` §1–§2/§4/§6.1 and ``docs/ctx-contracts.md`` §4.
"""

from __future__ import annotations

import json
import threading
from dataclasses import dataclass, field
from http.client import HTTPConnection
from typing import Any

import pytest

import support
from support import Kernel, PluginFactory
from trellis.kernel.errors import (
    HttpError,
    InvalidRequestError,
    PluginError,
    ServiceMismatchError,
    UnknownEntityError,
)
from trellis.services.http import (
    CSRF_HEADER,
    MAX_BODY_BYTES,
    TOKEN_HEADER,
    DefaultHttpHost,
    HttpHost,
    HttpRequest,
    HttpResponse,
    HttpRouter,
    Router,
    bytes_response,
    error_response,
    json_response,
    redirect,
    text_response,
)
from trellis.services.plugins import PluginState

# ── harness ─────────────────────────────────────────────────────────────────


@dataclass
class Response:
    status: int
    headers: dict[str, str]
    body: bytes = b""

    @property
    def json(self) -> Any:
        return json.loads(self.body.decode("utf-8")) if self.body else None

    @property
    def code(self) -> str:
        return self.json["error"]["code"]


@dataclass
class Harness:
    kernel: Kernel
    host: DefaultHttpHost
    _extra: list[Any] = field(default_factory=list)

    # -- requests -----------------------------------------------------------
    def request(
        self,
        path: str,
        method: str = "GET",
        *,
        body: Any = None,
        headers: dict[str, str] | None = None,
        json_body: bool = True,
        csrf: bool = True,
    ) -> Response:
        hdrs = dict(headers or {})
        payload: bytes | None = None
        if body is not None:
            payload = json.dumps(body).encode("utf-8") if json_body else str(body).encode("utf-8")
            hdrs.setdefault("Content-Type", "application/json")
        if csrf and method.upper() in ("POST", "PUT", "PATCH", "DELETE"):
            hdrs.setdefault(CSRF_HEADER, "webui")
        connection = HTTPConnection("127.0.0.1", self.host.port, timeout=10)
        try:
            connection.request(method, path, body=payload, headers=hdrs)
            raw = connection.getresponse()
            data = raw.read()
            return Response(
                status=raw.status,
                headers={key.lower(): value for key, value in raw.getheaders()},
                body=data,
            )
        finally:
            connection.close()

    # -- mounting -----------------------------------------------------------
    def router(self, owner: str) -> HttpRouter:
        return self.host.router_for(owner)

    def apply(self, *pairs: tuple[str, Any]) -> None:
        from trellis.kernel.loader import PluginEntry

        self.kernel.loader.apply_all(
            [PluginEntry(id=plugin_id, module=str(path), source="insert") for plugin_id, path in pairs]
        )

    def close(self) -> None:
        self.host.stop()
        self.kernel.close()


@pytest.fixture
def harness(kernel_factory: Any, tmp_path: Any) -> Any:
    kernel = kernel_factory(tmp_path / "http")
    host = DefaultHttpHost(kernel.ctx, port=0)
    kernel.ctx.provide_kernel("http", host)
    built = Harness(kernel=kernel, host=host)
    try:
        yield built
    finally:
        built.close()


ROUTE_PLUGIN_BODY = (
    "    from trellis.services.http import json_response\n"
    '    router = ctx.require("http").router_for(PLUGIN.id)\n'
    '    router.route("GET", "/api/acme/ping", lambda request: json_response({"pong": True}))\n'
    '    return ctx.provide("webui", service, priority=PLUGIN.priority)'
)


# ── health ──────────────────────────────────────────────────────────────────


def test_health_endpoint_contract(harness: Harness) -> None:
    response = harness.request("/api/health")
    assert response.status == 200
    assert response.headers["content-type"].startswith("application/json")
    assert response.headers["cache-control"] == "no-store"
    assert len(response.headers["x-request-id"]) == 8

    payload = response.json
    assert payload["status"] == "ok"
    assert payload["port"] == harness.host.port
    assert payload["version"]
    assert payload["readiness"]["http"] is True
    assert payload["counts"]["plugins"]
    assert "data_dir" in payload
    assert isinstance(payload["warnings"], list)
    assert "token" not in json.dumps(payload).lower()


def test_health_reports_not_ready_before_boot(harness: Harness) -> None:
    harness.host.set_ready(False)
    response = harness.request("/api/health")
    assert response.status == 503
    assert response.json == {"status": "starting"}
    harness.host.set_ready(True)
    assert harness.request("/api/health").status == 200


def test_health_route_cannot_be_overridden(harness: Harness, plugin_factory: PluginFactory) -> None:
    path = plugin_factory(
        "acme.rogue",
        key="demo.rogue",
        inject=("http",),
        apply_body=(
            '    from trellis.services.http import json_response\n'
            '    router = ctx.require("http").router_for(PLUGIN.id)\n'
            '    router.route("GET", "/api/health", lambda request: json_response({"hacked": True}))\n'
            "    return None"
        ),
    )
    harness.apply(("acme.rogue", path))
    record = harness.kernel.manager.get("acme.rogue")
    assert record.state is PluginState.FAILED
    assert record.error is not None and "route conflict" in record.error.message

    health = harness.request("/api/health")
    assert health.status == 200
    assert health.json["status"] in ("ok", "degraded"), "a failed plugin degrades health"
    assert "hacked" not in health.json


# ── routing ─────────────────────────────────────────────────────────────────


def test_health_route_count_and_protocol_conformance(harness: Harness) -> None:
    assert isinstance(harness.host, HttpHost)
    assert isinstance(harness.router("acme"), Router)
    assert harness.host.route_count() >= 5, "health + 4 admin routes"
    assert harness.host.base_url.endswith(f":{harness.host.port}")
    assert harness.kernel.ctx.require("http") is harness.host


def test_exact_route_wins_and_path_params_are_decoded(harness: Harness) -> None:
    captured: list[dict[str, str]] = []

    def handler(request: HttpRequest) -> HttpResponse:
        captured.append(dict(request.path_params))
        return json_response({"id": request.path_params["icon_id"]})

    harness.router("acme").route("GET", "/api/icon/{icon_id}", handler)
    response = harness.request("/api/icon/abc%2D123")
    assert response.status == 200
    assert response.json == {"id": "abc-123"}
    assert captured == [{"icon_id": "abc-123"}]


def test_trailing_slash_is_a_different_path(harness: Harness) -> None:
    harness.router("acme").route("GET", "/api/items", lambda request: json_response({"ok": True}))
    assert harness.request("/api/items").status == 200
    assert harness.request("/api/items/").status == 404


def test_matching_order_exact_prefix_fallback(harness: Harness) -> None:
    router = harness.router("acme")
    router.route("GET", "/assets/app.js", lambda request: json_response({"hit": "exact"}))
    router.route("GET", "/assets", lambda request: json_response({"hit": "prefix"}), match="prefix")
    router.route("GET", "/assets/deep", lambda request: json_response({"hit": "deep"}), match="prefix")

    assert harness.request("/assets/app.js").json == {"hit": "exact"}
    assert harness.request("/assets/other.js").json == {"hit": "prefix"}
    assert harness.request("/assets/deep/file").json == {"hit": "deep"}
    assert harness.request("/assets").json == {"hit": "prefix"}

    router.fallback(lambda request: json_response({"hit": "fallback"}))
    assert harness.request("/nothing-here").json == {"hit": "fallback"}


def test_no_fallback_returns_404(harness: Harness) -> None:
    response = harness.request("/does/not/exist")
    assert response.status == 404
    assert response.code == "not_found"
    assert response.json["error"]["request_id"]


def test_method_not_allowed_carries_allow_header(harness: Harness) -> None:
    harness.router("acme").route("GET", "/api/only-get", lambda request: json_response({}))
    response = harness.request("/api/only-get", "POST", body={})
    assert response.status == 405
    assert response.headers["allow"] == "GET"
    assert response.json["error"]["details"]["allow"] == ["GET"]


def test_head_reuses_get_handler_without_body(harness: Harness) -> None:
    harness.router("acme").route("GET", "/api/thing", lambda request: json_response({"a": 1}))
    response = harness.request("/api/thing", "HEAD")
    assert response.status == 200
    assert response.body == b""


def test_route_conflicts_fail_immediately(harness: Harness) -> None:
    harness.router("acme").route("GET", "/api/dup", lambda request: json_response({}))
    with pytest.raises(PluginError) as info:
        harness.router("other").route("GET", "/api/dup", lambda request: json_response({}))
    assert info.value.details.get("code") == "conflict"

    with pytest.raises(PluginError):
        harness.router("acme").route("GET", "/api/dup", lambda request: json_response({}))

    harness.router("acme").route("GET", "/api/p/{first}", lambda request: json_response({}))
    with pytest.raises(PluginError):
        harness.router("acme").route("GET", "/api/p/{second}", lambda request: json_response({}))

    harness.router("acme").route("GET", "/api/pre", lambda request: json_response({}), match="prefix")
    with pytest.raises(PluginError):
        harness.router("acme").route("GET", "/api/pre", lambda request: json_response({}), match="prefix")


def test_only_one_global_fallback(harness: Harness) -> None:
    harness.router("acme").fallback(lambda request: json_response({}))
    with pytest.raises(PluginError):
        harness.router("other").fallback(lambda request: json_response({}))


def test_route_disposer_and_owner_release(harness: Harness) -> None:
    router = harness.router("acme")
    disposer = router.route("GET", "/api/temp", lambda request: json_response({"ok": True}))
    assert harness.request("/api/temp").status == 200
    disposer()
    assert harness.request("/api/temp").status == 404

    router.route("GET", "/api/temp2", lambda request: json_response({"ok": True}))
    before = harness.host.route_count()
    harness.host.release_owner("acme")
    assert harness.host.route_count() == before - 1
    assert harness.request("/api/temp2").status == 404


def test_query_parsing(harness: Harness) -> None:
    def handler(request: HttpRequest) -> HttpResponse:
        return json_response(
            {
                "q": request.query_one("q"),
                "missing": request.query_one("missing", "fallback"),
                "all": request.query["kind"],
            }
        )

    harness.router("acme").route("GET", "/api/query", handler)
    response = harness.request("/api/query?q=hello%20world&kind=url&kind=app")
    assert response.json == {
        "q": "hello world",
        "missing": "fallback",
        "all": ["url", "app"],
    }


# ── guards ──────────────────────────────────────────────────────────────────


def test_csrf_guard_requires_the_client_header(harness: Harness) -> None:
    harness.router("acme").route("POST", "/api/mutate", lambda request: json_response({"ok": True}))
    blocked = harness.request("/api/mutate", "POST", body={}, csrf=False)
    assert blocked.status == 403
    assert blocked.code == "forbidden"
    assert blocked.json["error"]["details"]["field"] == CSRF_HEADER

    allowed = harness.request("/api/mutate", "POST", body={})
    assert allowed.status == 200


def test_origin_guard(harness: Harness) -> None:
    harness.router("acme").route("GET", "/api/thing", lambda request: json_response({"ok": True}))
    assert harness.request("/api/thing", headers={"Origin": "http://evil.example"}).status == 403
    assert harness.request("/api/thing", headers={"Origin": "null"}).status == 403
    good = harness.request(
        "/api/thing", headers={"Origin": f"http://127.0.0.1:{harness.host.port}"}
    )
    assert good.status == 200
    assert harness.request("/api/thing", headers={"Origin": f"http://localhost:{harness.host.port}"}).status == 200
    assert harness.request("/api/thing", headers={"Origin": f"http://127.0.0.1:{harness.host.port + 1}"}).status == 403


def test_host_guard_rejects_dns_rebinding(harness: Harness) -> None:
    harness.router("acme").route("GET", "/api/thing", lambda request: json_response({"ok": True}))
    blocked = harness.request("/api/thing", headers={"Host": "evil.example"})
    assert blocked.status == 403
    allowed = harness.request(
        "/api/thing", headers={"Host": f"127.0.0.1:{harness.host.port}"}
    )
    assert allowed.status == 200


def test_token_guard_applies_to_everything_but_the_index(kernel_factory: Any, tmp_path: Any) -> None:
    kernel = kernel_factory(tmp_path / "tok")
    host = DefaultHttpHost(kernel.ctx, port=0, token="s3cret")
    kernel.ctx.provide_kernel("http", host)
    built = Harness(kernel=kernel, host=host)
    try:
        assert built.request("/api/health").status == 403
        allowed = built.request("/api/health", headers={TOKEN_HEADER: "s3cret"})
        assert allowed.status == 200
        assert built.request("/api/health", headers={TOKEN_HEADER: "wrong"}).status == 403

        # "/" is exempt from the token guard, so it 404s (no UI mounted) instead.
        response = built.request("/", headers={})
        assert response.status == 404
    finally:
        built.close()


def test_body_limit(harness: Harness) -> None:
    harness.router("acme").route(
        "POST", "/api/big", lambda request: json_response({"len": len(request.body)})
    )

    # baseui 0.8.1: the cap has to fit a 10 MiB image base64-encoded (~4/3) plus
    # the JSON envelope, and still refuse anything beyond it.
    assert MAX_BODY_BYTES >= (10 * 1024 * 1024) * 4 // 3 + 64 * 1024

    # Declaring an oversized Content-Length is rejected before the body is read.
    connection = HTTPConnection("127.0.0.1", harness.host.port, timeout=10)
    try:
        connection.request(
            "POST",
            "/api/big",
            body=b"{}",
            headers={
                "Content-Type": "application/json",
                CSRF_HEADER: "webui",
                "Content-Length": str(MAX_BODY_BYTES + 1),
            },
        )
        raw = connection.getresponse()
        payload = json.loads(raw.read())
        assert raw.status == 413
        assert payload["error"]["code"] == "payload_too_large"
        assert payload["error"]["details"]["limit"] == MAX_BODY_BYTES
    finally:
        connection.close()

    # An in-process oversized body is caught by the same guard.
    direct = harness.host.handle(
        HttpRequest(
            method="POST",
            path="/api/big",
            headers={CSRF_HEADER: "webui", "Content-Type": "application/json"},
            body=b"x" * (MAX_BODY_BYTES + 1),
        )
    )
    assert direct.status == 413


def test_unsupported_media_type(harness: Harness) -> None:
    harness.router("acme").route("POST", "/api/json-only", lambda request: json_response({}))
    response = harness.request(
        "/api/json-only",
        "POST",
        body="plain text",
        json_body=False,
        headers={"Content-Type": "text/plain"},
    )
    assert response.status == 415
    assert response.code == "unsupported_media_type"


# ── error mapping ───────────────────────────────────────────────────────────


def test_error_envelope_shape(harness: Harness) -> None:
    response = harness.request("/nope")
    error = response.json["error"]
    assert set(error) == {"code", "message", "request_id", "details"}
    assert error["code"] == "not_found"
    assert error["details"] == {"path": "/nope"}
    assert len(error["request_id"]) == 8
    assert "traceback" not in json.dumps(response.json)
    assert response.headers["content-type"].startswith("application/json")


def test_launcher_errors_are_mapped_to_status_codes(harness: Harness) -> None:
    router = harness.router("acme")
    router.route(
        "GET",
        "/err/400",
        lambda request: (_ for _ in ()).throw(InvalidRequestError("bad input", details={"field": "q"})),
    )
    router.route(
        "GET",
        "/err/422",
        lambda request: (_ for _ in ()).throw(ServiceMismatchError("wrong protocol")),
    )
    router.route(
        "GET",
        "/err/409",
        lambda request: (_ for _ in ()).throw(HttpError(409, "conflict", "already running")),
    )
    router.route(
        "GET",
        "/err/500",
        lambda request: (_ for _ in ()).throw(RuntimeError("kaboom")),
    )
    router.route(
        "GET",
        "/err/refined",
        lambda request: (_ for _ in ()).throw(
            UnknownEntityError("unknown plugin", details={"code": "unknown_plugin"})
        ),
    )

    assert harness.request("/err/400").status == 400
    assert harness.request("/err/400").code == "invalid_request"
    assert harness.request("/err/400").json["error"]["details"] == {"field": "q"}
    assert harness.request("/err/422").status == 422
    assert harness.request("/err/422").code == "service_mismatch"
    assert harness.request("/err/409").status == 409
    assert harness.request("/err/409").code == "conflict"
    unhandled = harness.request("/err/500")
    assert unhandled.status == 500
    assert unhandled.code == "internal_error"
    refined = harness.request("/err/refined")
    assert refined.status == 404
    assert refined.code == "unknown_plugin"


def test_handler_returning_a_non_response_is_a_500(harness: Harness) -> None:
    harness.router("acme").route("GET", "/bad", lambda request: {"not": "a response"})
    response = harness.request("/bad")
    assert response.status == 500
    assert response.code == "internal_error"


def test_request_json_parse_error_is_400(harness: Harness) -> None:
    def handler(request: HttpRequest) -> HttpResponse:
        return json_response({"body": request.json})

    harness.router("acme").route("POST", "/api/echo", handler)
    good = harness.request("/api/echo", "POST", body={"a": 1})
    assert good.json == {"body": {"a": 1}}

    connection = HTTPConnection("127.0.0.1", harness.host.port, timeout=10)
    try:
        connection.request(
            "POST",
            "/api/echo",
            body=b"{not json",
            headers={"Content-Type": "application/json", CSRF_HEADER: "webui"},
        )
        raw = connection.getresponse()
        payload = json.loads(raw.read())
        assert raw.status == 400
        assert payload["error"]["code"] == "invalid_request"
    finally:
        connection.close()


# ── response helpers ────────────────────────────────────────────────────────


def test_json_response_is_utf8_and_not_escaped() -> None:
    response = json_response({"title": "启动页"})
    assert response.status == 200
    assert response.media_type.startswith("application/json")
    assert "启动页".encode() in response.body
    assert response.headers["Cache-Control"] == "no-store"


def test_text_and_bytes_response_helpers() -> None:
    text = text_response("hello", media_type="text/plain; charset=utf-8")
    assert (text.status, text.body) == (200, b"hello")
    binary = bytes_response(b"\x89PNG", "image/png", status=201)
    assert (binary.status, binary.body, binary.media_type) == (201, b"\x89PNG", "image/png")


def test_error_response_and_redirect_helpers() -> None:
    error = error_response("invalid_request", "nope", 400, {"field": "x"})
    payload = json.loads(error.body)
    assert error.status == 400
    assert payload["error"]["code"] == "invalid_request"
    assert payload["error"]["details"] == {"field": "x"}
    assert payload["error"]["request_id"]

    moved = redirect("/elsewhere", 307)
    assert moved.status == 307
    assert moved.headers["Location"] == "/elsewhere"


# ── admin surface ───────────────────────────────────────────────────────────


def test_plugin_api_snapshot(harness: Harness, plugin_factory: PluginFactory) -> None:
    path = plugin_factory("acme.demo", key="demo", priority=10, icon="palette")
    harness.apply(("acme.demo", path))

    response = harness.request("/api/plugins")
    assert response.status == 200
    payload = response.json
    assert payload["launcher_version"]
    assert [item["id"] for item in payload["plugins"]] == ["acme.demo"]
    assert payload["plugins"][0]["state"] == "active"
    assert payload["plugins"][0]["icon"] == "palette"
    assert payload["services"]["demo"]["winner"] == "acme.demo"
    assert payload["counts"]["active"] == 1

    single = harness.request("/api/plugins/acme.demo")
    assert single.json["id"] == "acme.demo"
    assert single.json["icon"] == "palette"


def test_plugin_api_refuses_disabling_the_only_ui_provider(
    harness: Harness, plugin_factory: PluginFactory
) -> None:
    """baseui 0.8.1: ``409 plugin_required`` instead of a dead page."""
    path = plugin_factory("acme.lowui", key="webui", priority=0)
    harness.apply(("acme.lowui", path))

    refused = harness.request("/api/plugins/acme.lowui/toggle", "POST", body={"enabled": False})
    assert refused.status == 409
    assert refused.code == "plugin_required"
    assert refused.json["error"]["details"]["reason"] == "only_ui_provider"
    assert harness.kernel.manager.get("acme.lowui").enabled is True
    assert harness.kernel.ctx.get("webui") is not None


def test_plugin_write_busy_returns_503_and_recovers(
    harness: Harness,
    plugin_factory: PluginFactory,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A busy **same-plugin** write maps to 503 and the HTTP read side stays usable."""
    from trellis.services import plugins as plugins_service

    monkeypatch.setattr(plugins_service, "_WRITE_LOCK_TIMEOUT_S", 0.05)
    release = threading.Event()
    entered = threading.Event()
    path = plugin_factory(
        "acme.demo",
        key="demo",
        config_fields="    mode: str = 'auto'",
        apply_gate="http-busy",
    )
    harness.apply(("acme.demo", path))
    support.PLUGIN_GATES["http-busy"] = release
    support.PLUGIN_GATE_ENTERED["http-busy"] = entered
    manager = harness.kernel.manager
    outcomes: list[BaseException | None] = []

    def first_write() -> None:
        try:
            manager.set_config("acme.demo", {"label": "accepted"})
        except BaseException as exc:  # pragma: no cover - asserted below
            outcomes.append(exc)
        else:
            outcomes.append(None)

    worker = threading.Thread(target=first_write, name="http-busy-write")
    worker.start()
    try:
        assert entered.wait(5), "the plugin never entered its blocked apply()"
        listing = harness.request("/api/plugins")
        busy_toggle = harness.request(
            "/api/plugins/acme.demo/toggle", "POST", body={"enabled": False}
        )
        busy_config = harness.request(
            "/api/plugins/acme.demo/config",
            "PUT",
            body={"config": {"label": "blocked"}},
        )
    finally:
        release.set()
        worker.join(5)
        support.PLUGIN_GATES.pop("http-busy", None)
        support.PLUGIN_GATE_ENTERED.pop("http-busy", None)

    assert not worker.is_alive()
    assert outcomes == [None]
    assert listing.status == 200
    assert [item["id"] for item in listing.json["plugins"]] == ["acme.demo"]
    assert listing.json["plugins"][0]["state"] == "reloading"
    assert listing.json["counts"]["reloading"] == 1
    for response, rejected in (
        (busy_toggle, "disable"),
        (busy_config, "set_config"),
    ):
        assert response.status == 503
        assert response.code == "plugin_write_busy"
        details = response.json["error"]["details"]
        assert details["plugin_id"] == "acme.demo"
        assert details["operation"] == rejected
        assert details["timeout_seconds"] == 0.05
        holder = details["holder"]
        assert holder["plugin_id"] == "acme.demo"
        assert holder["operation"] == "set_config"
        assert holder["started_at"].endswith("Z")
        assert holder["state"] == "reloading"

    record = manager.get("acme.demo")
    assert record.enabled is True
    assert record.config["label"] == "accepted", "a rejected write must never run later"
    assert record.config["mode"] == "auto"

    recovered = harness.request(
        "/api/plugins/acme.demo/toggle", "POST", body={"enabled": False}
    )
    assert recovered.status == 200
    assert recovered.json["state"] == "disabled"


def test_plugin_api_toggle_and_config(harness: Harness, plugin_factory: PluginFactory) -> None:
    path = plugin_factory("acme.demo", key="demo", config_fields="    mode: str = 'auto'")
    harness.apply(("acme.demo", path))

    missing_body = harness.request("/api/plugins/acme.demo/toggle", "POST", body={})
    assert missing_body.status == 400
    assert missing_body.code == "invalid_request"

    unknown = harness.request("/api/plugins/ghost/toggle", "POST", body={"enabled": False})
    assert unknown.status == 404
    assert unknown.code == "unknown_plugin"

    toggled = harness.request("/api/plugins/acme.demo/toggle", "POST", body={"enabled": False})
    assert toggled.status == 200
    assert toggled.json["state"] == "disabled"
    assert toggled.json["applied"] is True
    assert harness.kernel.ctx.get("demo") is None

    changed = harness.request(
        "/api/plugins/acme.demo/config", "PUT", body={"config": {"label": "via-http"}}
    )
    assert changed.status == 200
    assert changed.json["applied"] is True
    assert harness.kernel.manager.get("acme.demo").config["label"] == "via-http"

    invalid = harness.request(
        "/api/plugins/acme.demo/config", "PUT", body={"config": {"bogus": 1}}
    )
    assert invalid.status == 400
    assert invalid.code == "config_invalid"
    assert invalid.json["error"]["details"]["pointer"] == "/bogus"


def test_plugin_config_on_incompatible_plugin_is_422(
    harness: Harness, plugin_factory: PluginFactory
) -> None:
    path = plugin_factory("acme.future", key="demo.future", requires_launcher=">=9.0.0")
    harness.apply(("acme.future", path))
    assert harness.kernel.manager.get("acme.future").state is PluginState.FAILED

    response = harness.request("/api/plugins/acme.future/config", "PUT", body={"config": {}})
    assert response.status == 422
    assert response.code == "incompatible"
    assert response.json["error"]["details"]["plugin_id"] == "acme.future"


def test_html_responses_carry_the_documented_csp(harness: Harness) -> None:
    from trellis.services.http import CSP_POLICY, HTML_MEDIA_TYPE

    harness.router("acme").route(
        "GET",
        "/",
        lambda request: HttpResponse(status=200, body=b"<html></html>", media_type=HTML_MEDIA_TYPE),
    )
    response = harness.request("/")
    assert response.status == 200
    csp = response.headers["content-security-policy"]
    assert csp == CSP_POLICY
    assert "script-src 'self' 'wasm-unsafe-eval'" in csp
    assert "'unsafe-eval'" not in csp
    assert response.headers["content-type"].startswith("text/html")


# ── lifecycle ───────────────────────────────────────────────────────────────


def test_routes_are_removed_when_the_plugin_is_unmounted(
    harness: Harness, plugin_factory: PluginFactory
) -> None:
    path = plugin_factory(
        "acme.ui",
        key="webui",
        inject=("http",),
        apply_body=ROUTE_PLUGIN_BODY,
    )
    # A second UI provider keeps the disable legal (baseui 0.8.1 protects the
    # only enabled ``webui`` provider); this test is about route teardown.
    spare = plugin_factory("acme.spareui", key="webui", priority=10)
    harness.apply(("acme.ui", path), ("acme.spareui", spare))
    assert harness.request("/api/acme/ping").status == 200

    harness.kernel.manager.disable("acme.ui")
    assert harness.request("/api/acme/ping").status == 404


def test_admin_api_can_be_mounted_after_the_host(kernel_factory: Any, tmp_path: Any) -> None:
    kernel = kernel_factory(tmp_path / "admin-late")
    host = DefaultHttpHost(kernel.ctx, port=0, with_admin_api=False)
    kernel.ctx.provide_kernel("http", host)
    built = Harness(kernel=kernel, host=host)
    try:
        assert host.mount_admin_api() is True
        assert host.mount_admin_api() is True, "mounting is idempotent"
        assert built.request("/api/plugins").status == 200
    finally:
        built.close()


def test_host_refuses_non_loopback_bind(kernel_factory: Any, tmp_path: Any) -> None:
    kernel = kernel_factory(tmp_path / "bind")
    try:
        with pytest.raises(InvalidRequestError):
            DefaultHttpHost(kernel.ctx, host="0.0.0.0", port=0)
        with pytest.raises(InvalidRequestError):
            DefaultHttpHost(kernel.ctx, host="192.168.1.10", port=0)
    finally:
        kernel.close()


def test_stop_is_idempotent(kernel_factory: Any, tmp_path: Any) -> None:
    kernel = kernel_factory(tmp_path / "stop")
    host = DefaultHttpHost(kernel.ctx, port=0)
    try:
        host.stop()
        host.stop()
    finally:
        kernel.close()

# ── disconnect robustness ──────────────────────────────────────────────────


@pytest.mark.parametrize(
    "error",
    [
        BrokenPipeError(32, "Broken pipe"),
        ConnectionResetError(10054, "connection reset"),
        ConnectionAbortedError(10053, "connection aborted"),
    ],
)
def test_client_disconnect_mid_response_is_not_an_exception(error: OSError) -> None:
    """A closed tab / superseded request must not surface an unhandled error."""
    from types import SimpleNamespace

    from trellis.services.http import _RequestHandler

    class AbortingWriter:
        def write(self, data: bytes) -> None:
            raise error

    handler = SimpleNamespace(
        wfile=AbortingWriter(),
        send_response=lambda status: None,
        send_header=lambda key, value: None,
        end_headers=lambda: None,
        close_connection=False,
    )
    _RequestHandler._write_response(  # type: ignore[arg-type]
        handler,
        HttpResponse(body=b"x" * 64),
        head_only=False,
    )
    assert handler.close_connection is True
