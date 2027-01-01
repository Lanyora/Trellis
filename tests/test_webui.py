"""``ctx.webui`` / ``baseui`` contract tests.

Covers ``docs/ctx-contracts.md`` §5, ``docs/http-api.md`` §3/§5.3/§5.4/§6.2 and
``docs/architecture.md`` §6 (UI override semantics).
"""

from __future__ import annotations

import base64
import json
import os
import re
from dataclasses import dataclass, field
from http.client import HTTPConnection
from pathlib import Path
from typing import Any

import pytest
import yaml
from pydantic import ValidationError

from support import Kernel
from trellis.kernel.effect import EffectStack
from trellis.kernel.errors import (
    CapabilityUnavailableError,
    InvalidRequestError,
    PluginError,
)
from trellis.kernel.loader import PluginEntry
from trellis.plugins import baseui
from trellis.plugins.baseui.assets import web_root as baseui_web_root
from trellis.plugins.core_themes.palettes import builtin_themes
from trellis.services.config import bundled_defaults_path
from trellis.services.http import CSP_POLICY, DefaultHttpHost
from trellis.services.plugins import PluginState
from trellis.services.themes import (
    DefaultThemeService,
    ThemeManifest,
    etag_for,
    theme_payload,
)
from trellis.services.webui import (
    SLOT_KEYS,
    DefaultWebUIHost,
    SettingPanel,
    ThemeMode,
    Widget,
)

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
class WebHarness:
    kernel: Kernel
    host: DefaultHttpHost
    stacks: list[EffectStack] = field(default_factory=list)

    def request(
        self,
        path: str,
        method: str = "GET",
        *,
        headers: dict[str, str] | None = None,
        body: Any = None,
    ) -> Response:
        hdrs = dict(headers or {})
        payload: bytes | None = None
        if body is not None:
            payload = json.dumps(body).encode("utf-8")
            hdrs.setdefault("Content-Type", "application/json")
            hdrs.setdefault("X-Trellis-Client", "webui")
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

    def apply(self, entries: list[tuple[str, str]]) -> None:
        self.kernel.loader.apply_all(
            [PluginEntry(id=plugin_id, module=module, source="insert") for plugin_id, module in entries]
        )

    def close(self) -> None:
        for stack in reversed(self.stacks):
            stack.dispose()
        self.stacks.clear()
        self.host.stop()
        self.kernel.close()


@pytest.fixture
def web(kernel_factory: Any, tmp_path: Path) -> Any:
    kernel = kernel_factory(tmp_path / "webui")
    host = DefaultHttpHost(kernel.ctx, port=0)
    kernel.ctx.provide_kernel("http", host)
    harness = WebHarness(kernel=kernel, host=host)
    try:
        yield harness
    finally:
        harness.close()


def apply_baseui(web: WebHarness, **config: Any) -> DefaultWebUIHost:
    """Run the real ``baseui.apply`` inside a plugin scope, then return its host."""
    ctx = web.kernel.ctx
    stack = EffectStack(owner="baseui")
    with ctx.plugin_scope("baseui", stack):
        baseui.apply(ctx, baseui.Config(**config))
    web.stacks.append(stack)
    host = ctx.require("webui")
    assert isinstance(host, DefaultWebUIHost)
    return host


def test_baseui_host_uses_its_packaged_web_root(web: WebHarness) -> None:
    host = apply_baseui(web)
    assert host.web_root == baseui_web_root()
    assert web.request("/assets/js/app.js").status == 200


# ── models / plugin metadata ────────────────────────────────────────────────


def test_baseui_config_matches_bundled_defaults() -> None:
    document = yaml.safe_load(bundled_defaults_path().read_text(encoding="utf-8"))
    bundled = document["plugins"]["baseui"]

    config = baseui.Config(**bundled)
    assert config.brand.name == "Trellis"
    assert config.brand.version_label is None
    assert config.brand.mark is None
    assert config.brand.title_template == "{view} · {name}"
    assert config.background.image is None
    assert config.background.opacity == 0.35
    assert config.background.blur == 0
    assert config.background.position == "center"
    assert config.show_system is True
    assert config.show_widgets is True
    assert config.grid_columns == 0
    assert baseui.Config.model_config["extra"] == "forbid"

    with pytest.raises(ValidationError):
        baseui.Config(typo_field=True)
    with pytest.raises(ValidationError):
        baseui.Config(brand={"name": "ok", "typo": True})

    # baseui 0.8.0: the theme choice belongs to ``core.themes`` only. The old
    # ``plugins.baseui.theme`` / ``.mode`` keys are accepted so an existing
    # launcher.local.yml keeps booting, but their values are ignored.
    assert "theme" not in bundled and "mode" not in bundled
    assert document["plugins"]["core.themes"] == {"active": "default", "mode": "auto"}
    legacy = baseui.Config(theme="yora.lastlight", mode="dark", density="compact")
    assert legacy.density == "compact"
    assert not hasattr(legacy, "theme") and not hasattr(legacy, "mode")


def test_baseui_plugin_meta_contract() -> None:
    meta = baseui.PLUGIN
    assert meta.id == "baseui"
    assert meta.version == "0.8.1"
    assert meta.provides == ("webui",)
    assert meta.priority == 0
    assert meta.inject == (
        "http",
        "themes",
    )


# ── built-in system view (baseui 0.7.0: server-side registration) ────────────


def test_baseui_registers_the_builtin_system_view(web: WebHarness) -> None:
    """The system view is a server-side contribution, not a shell hard-code."""
    host = apply_baseui(web)
    assert host.bootstrap()["contributions"] == [
        {
            "id": "system",
            "title": "系统",
            "order": 20,
            "nav": True,
            "icon": None,
            "es_module": "/assets/contrib/views/system.js",
            "theme": None,
            "palette": None,
            "scope": "main",
        }
    ]

    page = web.request("/")
    assert page.status == 200
    # The page boots from the same payload: no static view list in the shell.
    assert b'"contributions":[{"id":"system"' in page.body
    assert web.request("/assets/contrib/views/system.js").status == 200


def test_baseui_system_view_disposer_belongs_to_the_plugin(web: WebHarness) -> None:
    host = apply_baseui(web)
    assert host.views()
    web.stacks[-1].dispose()
    web.stacks.clear()
    assert host.views() == []
    assert host.bootstrap()["contributions"] == []


def test_baseui_show_system_false_registers_no_view(web: WebHarness) -> None:
    host = apply_baseui(web, show_system=False)
    assert host.bootstrap()["contributions"] == []
    page = web.request("/")
    assert page.status == 200
    assert b'"contributions":[]' in page.body


# ── brand identity (baseui 0.7.0: server-side registration) ─────────────────


def test_register_branding_latest_wins_and_disposer_falls_back(web: WebHarness) -> None:
    host = DefaultWebUIHost(
        web.kernel.ctx,
        plugin_id="baseui",
        version="9.9.9",
        web_root=baseui_web_root(),
    )
    assert host.branding() is None
    assert host.bootstrap()["branding"] is None

    dispose_base = host.register_branding(
        {
            "name": "Trellis",
            "mark": "/assets/favicon.png",
            "title_template": "{view} · {name}",
        }
    )
    # An omitted version label is resolved from the host version.
    assert host.bootstrap()["branding"] == {
        "name": "Trellis",
        "version_label": "v9.9.9",
        "mark": "/assets/favicon.png",
        "title_template": "{view} · {name}",
    }

    # A later registration (integration package) wins …
    dispose_pack = host.register_branding(
        {
            "name": "Acme",
            "version_label": "2026.1",
            "title_template": "{name} — {view}",
        }
    )
    assert host.bootstrap()["branding"] == {
        "name": "Acme",
        "version_label": "2026.1",
        "mark": None,
        "title_template": "{name} — {view}",
    }

    # … disposing it falls back to the previous brand, idempotently.
    dispose_pack()
    dispose_pack()
    assert host.bootstrap()["branding"]["name"] == "Trellis"
    assert host.bootstrap()["branding"]["mark"] == "/assets/favicon.png"
    dispose_base()
    assert host.bootstrap()["branding"] is None


def test_register_branding_validation(web: WebHarness) -> None:
    host = DefaultWebUIHost(web.kernel.ctx, version="1.2.3", web_root=baseui_web_root())
    for bad in (
        {},
        {"name": "   "},
        {"name": "ok", "version_label": 3},
        {"name": "ok", "mark": "https://evil.example/logo.png"},
        {"name": "ok", "mark": "//evil.example/logo.png"},
        {"name": "ok", "mark": 42},
        {"name": "ok", "title_template": "line\nbreak"},
        {"name": "x" * 81},
        {"name": "ok", "version_label": "v" * 41},
        {"name": "ok", "title_template": "t" * 121},
    ):
        with pytest.raises(PluginError):
            host.register_branding(bad)
    assert host.branding() is None


def test_baseui_registers_the_default_brand(web: WebHarness) -> None:
    host = apply_baseui(web)
    assert host.bootstrap()["branding"] == {
        "name": "Trellis",
        "version_label": f"v{web.kernel.ctx.launcher_version}",
        "mark": None,
        "title_template": "{view} · {name}",
    }


def test_baseui_brand_config_reaches_the_bootstrap(web: WebHarness) -> None:
    host = apply_baseui(
        web,
        brand={
            "name": "Acme Studio",
            "version_label": "2026.1",
            "mark": "/assets/brand.svg",
            "title_template": "{name} — {view}",
        },
    )
    assert host.bootstrap()["branding"] == {
        "name": "Acme Studio",
        "version_label": "2026.1",
        "mark": "/assets/brand.svg",
        "title_template": "{name} — {view}",
    }


# ── background image (baseui 0.7.0: T09) ────────────────────────────────────


def test_baseui_default_background_prefs(web: WebHarness) -> None:
    host = apply_baseui(web)
    assert host.bootstrap()["prefs"]["background"] == {
        "url": None,
        "opacity": 0.35,
        "blur": 0,
        "position": "center",
    }


def test_baseui_background_config_reaches_the_bootstrap(web: WebHarness) -> None:
    host = apply_baseui(
        web,
        background={
            "image": "0123456789abcdef.png",
            "opacity": 0.6,
            "blur": 8,
            "position": "top",
        },
    )
    assert host.bootstrap()["prefs"]["background"] == {
        "url": "/api/baseui/backgrounds/0123456789abcdef.png",
        "opacity": 0.6,
        "blur": 8,
        "position": "top",
    }


def test_background_upload_serve_and_delete(web: WebHarness) -> None:
    apply_baseui(web)
    payload = b"\x89PNG\r\n\x1a\n" + b"background-bytes" * 256
    encoded = base64.b64encode(payload).decode("ascii")

    created = web.request(
        "/api/baseui/backgrounds",
        "POST",
        body={"content_type": "image/png", "data": encoded},
    )
    assert created.status == 201
    record = created.json
    assert record["bytes"] == len(payload)
    assert record["content_type"] == "image/png"
    assert record["url"] == f"/api/baseui/backgrounds/{record['id']}"

    served = web.request(record["url"])
    assert served.status == 200
    assert served.body == payload
    assert served.headers["content-type"].startswith("image/png")
    assert served.headers["cache-control"] == "public, max-age=31536000, immutable"

    # Re-importing identical bytes is content-addressed: same id, no duplicate.
    again = web.request(
        "/api/baseui/backgrounds",
        "POST",
        body={"content_type": "image/png", "data": encoded},
    )
    assert again.json["id"] == record["id"]

    deleted = web.request(
        record["url"], "DELETE", headers={"X-Trellis-Client": "webui"}
    )
    assert deleted.status == 200
    assert deleted.json == {"id": record["id"], "deleted": True}
    assert web.request(record["url"]).status == 404


def _noise_png(width: int, height: int) -> bytes:
    """A PNG whose pixel bytes are incompressible, so its size is predictable."""
    import random
    import struct
    import zlib

    rng = random.Random(20261214)
    raw = bytearray()
    for _row in range(height):
        raw.append(0)
        raw += rng.randbytes(width * 3)

    def chunk(tag: bytes, data: bytes) -> bytes:
        return (
            struct.pack(">I", len(data))
            + tag
            + data
            + struct.pack(">I", zlib.crc32(tag + data) & 0xFFFFFFFF)
        )

    header = struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0)
    return (
        b"\x89PNG\r\n\x1a\n"
        + chunk(b"IHDR", header)
        + chunk(b"IDAT", zlib.compress(bytes(raw), 0))
        + chunk(b"IEND", b"")
    )


def test_background_upload_accepts_a_multi_mebibyte_image(web: WebHarness) -> None:
    """baseui 0.8.1: files up to 10 MiB import (the old body cap was 1 MiB)."""
    apply_baseui(web)
    payload = _noise_png(900, 700)  # ~1.9 MiB raw → ~2.5 MiB base64 JSON body
    encoded = base64.b64encode(payload).decode("ascii")
    assert len(encoded) > 1024 * 1024, "the old 1 MiB body cap would have refused this"

    created = web.request(
        "/api/baseui/backgrounds",
        "POST",
        body={"content_type": "image/png", "data": encoded},
    )
    assert created.status == 201
    assert created.json["bytes"] == len(payload)

    served = web.request(created.json["url"])
    assert served.status == 200
    assert served.body == payload


def test_background_upload_limits_are_ten_mebibytes(web: WebHarness, monkeypatch) -> None:
    from trellis.plugins import baseui as baseui_module
    from trellis.services.http import MAX_BODY_BYTES

    assert baseui_module.BACKGROUND_MAX_BYTES == 10 * 1024 * 1024
    # A 10 MiB file travels base64-encoded (~4/3) and must still fit the body cap.
    assert MAX_BODY_BYTES >= (10 * 1024 * 1024) * 4 // 3 + 64 * 1024

    apply_baseui(web)
    monkeypatch.setattr(baseui_module, "BACKGROUND_MAX_BYTES", 1024)
    payload = b"\x89PNG\r\n\x1a\n" + b"x" * 2048
    oversized = web.request(
        "/api/baseui/backgrounds",
        "POST",
        body={
            "content_type": "image/png",
            "data": base64.b64encode(payload).decode("ascii"),
        },
    )
    assert oversized.status == 400
    assert oversized.code == "invalid_request"
    assert oversized.json["error"]["details"]["max_bytes"] == 1024


def test_background_upload_validation(web: WebHarness) -> None:
    apply_baseui(web)
    unsupported = web.request(
        "/api/baseui/backgrounds",
        "POST",
        body={"content_type": "image/gif", "data": "AAAA"},
    )
    assert unsupported.status == 400
    assert unsupported.code == "invalid_request"

    bad_base64 = web.request(
        "/api/baseui/backgrounds",
        "POST",
        body={"content_type": "image/png", "data": "not base64!!"},
    )
    assert bad_base64.status == 400

    invalid_id = web.request("/api/baseui/backgrounds/not-a-background")
    assert invalid_id.status == 400

    missing = web.request("/api/baseui/backgrounds/0123456789abcdef.png")
    assert missing.status == 404


def test_theme_background_reaches_the_theme_css() -> None:
    service = DefaultThemeService()
    service.register(
        ThemeManifest(
            id="acme.dawn",
            name="Acme Dawn",
            background="/assets/plugins/acme/dawn.png",
        )
    )
    service.set_active("acme.dawn")
    css = service.css()
    assert '--trellis-bg-image:url("/assets/plugins/acme/dawn.png")' in css

    payload = theme_payload(service)
    dawn = next(theme for theme in payload["themes"] if theme["id"] == "acme.dawn")
    assert dawn["background"] == "/assets/plugins/acme/dawn.png"

    with pytest.raises(ValidationError):
        ThemeManifest(id="acme.bad", name="Bad", background="https://evil.example/bg.png")
    with pytest.raises(ValidationError):
        ThemeManifest(id="acme.bad", name="Bad", background='"/><script>alert(1)</script>')


def test_hot_reload_applies_the_saved_plugin_config(
    web: WebHarness, plugin_factory: Any
) -> None:
    """A config PUT must re-apply the new values, not the discovery snapshot.

    Regression: ``_config_for()`` used to prefer ``entry.config`` (captured at
    discovery) for *every* source, so a hot reload re-applied stale values.
    """
    path = plugin_factory(
        "acme.reload",
        config_fields='    theme: str = "first"',
        apply_body='    ctx.emit("probe/config", config.theme)\n    return None',
    )
    seen: list[str] = []
    web.kernel.ctx.on("probe/config", seen.append)
    web.kernel.loader.apply_all(
        [PluginEntry(id="acme.reload", module=str(path), source="builtin")]
    )
    assert seen == ["first"]

    result = web.kernel.manager.set_config("acme.reload", {"theme": "second"})
    assert result.applied is True
    assert seen[-1] == "second"


# ── DefaultWebUIHost ────────────────────────────────────────────────────────


def test_index_html_injects_bootstrap(tmp_path: Path) -> None:
    root = tmp_path / "web"
    root.mkdir()
    (root / "index.html").write_text(
        '<!doctype html><html><head><script type="application/json" '
        'id="trellis-boot-json">__TRELLIS_BOOT_JSON__</script></head></html>',
        encoding="utf-8",
    )
    token = "tok</script><script>alert(1)</script>"
    host = DefaultWebUIHost(
        version="9.8.7",
        theme="yora.lastlight",
        mode=ThemeMode.DARK,
        token=token,
        port=47999,
        web_root=root,
    )
    markup = host.index_html()
    assert "__TRELLIS_BOOT_JSON__" not in markup

    match = re.search(r'id="trellis-boot-json">(\{.*?\})</script>', markup, re.S)
    assert match is not None
    payload = json.loads(match.group(1))
    assert payload == {
        "version": "9.8.7",
        "port": 47999,
        "token": token,
        "theme": "yora.lastlight",
        "mode": "dark",
        "capabilities": ["settings", "themes", "widgets"],
        "prefs": {"density": "comfortable"},
        "branding": None,
        "contributions": [],
        "settings_sections": [],
        "chrome": {},
    }
    # A token can never break out of the data island either.
    assert "</script>" not in match.group(1)
    assert "\\u003c" in match.group(1)
    # CSP: the bootstrap is a data island, never executable inline JavaScript.
    assert "<script>window.__TRELLIS_BOOT__" not in markup


def test_index_html_injects_density_pref_from_config(tmp_path: Path) -> None:
    """U0-a: `baseui.Config.density` reaches the boot payload (``prefs.density``)."""

    class _Config:
        density = "compact"

    root = tmp_path / "web-density"
    root.mkdir()
    (root / "index.html").write_text("<head>__TRELLIS_BOOT_JSON__</head>", encoding="utf-8")
    host = DefaultWebUIHost(config=_Config(), web_root=root, port=1234)
    payload = host.bootstrap()
    assert payload["prefs"] == {"density": "compact"}

    # A host without the field keeps the documented default.
    assert DefaultWebUIHost(web_root=root).bootstrap()["prefs"] == {
        "density": "comfortable"
    }


def test_index_html_injects_declared_capabilities(tmp_path: Path) -> None:
    """U0-b: ``capabilities`` is part of the boot payload so the client can degrade."""
    root = tmp_path / "web-capabilities"
    root.mkdir()
    (root / "index.html").write_text("<head>__TRELLIS_BOOT_JSON__</head>", encoding="utf-8")
    host = DefaultWebUIHost(web_root=root, capabilities={"widgets"})
    assert host.bootstrap()["capabilities"] == ["widgets"]


def test_index_html_falls_back_to_head_injection(tmp_path: Path) -> None:
    root = tmp_path / "web-no-marker"
    root.mkdir()
    (root / "index.html").write_text("<html><head></head><body></body></html>", encoding="utf-8")
    host = DefaultWebUIHost(web_root=root, port=1234)
    markup = host.index_html()
    assert 'id="trellis-boot-json"' in markup
    assert '<script type="application/json"' in markup
    assert markup.index('id="trellis-boot-json"') < markup.index("</head>")
    # The fallback must stay CSP-safe: no executable inline bootstrap script.
    assert "window.__TRELLIS_BOOT__" not in markup


def test_shipped_index_has_boot_markers() -> None:
    host = DefaultWebUIHost(port=47001, web_root=baseui_web_root())
    markup = host.index_html()
    assert "__TRELLIS_BOOT_JSON__" not in markup
    assert 'id="trellis-boot-json"' in markup
    assert '<script type="module" src="/assets/js/app.js">' in markup
    # CSP `script-src 'self' 'wasm-unsafe-eval'`: the shipped page must not rely
    # on an executable inline bootstrap; the payload is the inert JSON island.
    assert "<script>window.__TRELLIS_BOOT__" not in markup
    island = re.search(r'id="trellis-boot-json">(\{.*?\})</script>', markup, re.S)
    assert island is not None
    assert json.loads(island.group(1))["port"] == host.bootstrap()["port"]
    # U1: the shell seats are the contract app.js mounts into; U0-b: the search
    # shortcut hint hook the capability degradation hides. U2: the YoraH-style
    # shell adds the content header and the independent settings window, and
    # removes the old settings drawer + right rail entirely. U2-B: every one of
    # the 7 settings sections has its own container in the shipped markup.
    for marker in (
        'id="shell-nav"',
        'id="shell-main"',
        'id="shell-audit"',
        'id="search-kbd-hint"',
        'id="content-header"',
        'id="settings-window"',
        'id="settings-nav"',
        'id="settings-panel"',
        'id="sidebar-toggle"',
        'id="sidebar-resizer"',
        'id="sidebar-scrim"',
    ):
        assert marker in markup
    for section in (
        "appearance",
        "plugins",
        "panels",
        "system",
    ):
        assert f'id="settings-section-{section}"' in markup
        assert f'data-settings-section="{section}"' in markup
    for removed in ('id="drawer"', 'id="settings-drawer"', 'id="drawer-backdrop"', 'class="rail"'):
        assert removed not in markup


def test_static_resolution_and_traversal_defence(tmp_path: Path) -> None:
    root = tmp_path / "web"
    (root / "assets").mkdir(parents=True)
    (root / "assets" / "app.css").write_text("body{color:red}", encoding="utf-8")
    (root / "index.html").write_text("<!doctype html>", encoding="utf-8")
    secret = tmp_path / "secret.txt"
    secret.write_text("do not serve", encoding="utf-8")

    host = DefaultWebUIHost(web_root=root)
    data, media_type = host.static("assets/app.css")
    assert data == b"body{color:red}"
    assert media_type.startswith("text/css")

    assert host.static("missing.css") is None
    assert host.static("assets") is None

    for bad in (
        "../secret.txt",
        "assets/../../secret.txt",
        "assets/%2e%2e/secret.txt",
        "/etc/passwd",
        "C:/Windows/win.ini",
        "\\\\server\\share\\file.txt",
        "assets/app.css\x00.txt",
    ):
        with pytest.raises(InvalidRequestError):
            host.static(bad)


def test_static_rejects_symlink_escape(tmp_path: Path) -> None:
    root = tmp_path / "web-symlink"
    root.mkdir()
    outside = tmp_path / "outside.txt"
    outside.write_text("outside", encoding="utf-8")
    link = root / "leak.txt"
    try:
        os.symlink(outside, link)
    except (OSError, NotImplementedError):
        pytest.skip("creating symlinks is not permitted in this environment")

    host = DefaultWebUIHost(web_root=root)
    with pytest.raises(InvalidRequestError):
        host.static("leak.txt")


def test_register_widget_ordering_and_disposer(web: WebHarness) -> None:
    ctx = web.kernel.ctx
    host = DefaultWebUIHost(ctx, plugin_id="baseui", web_root=baseui_web_root())

    dispose_b = host.register_widget(Widget(id="acme.b", title="B", slot="workspace.top", order=0))
    dispose_c = host.register_widget(Widget(id="acme.c", title="C", order=1))
    dispose_a = host.register_widget(Widget(id="acme.a", title="A", order=10))
    assert [item.id for item in host.widgets()] == ["acme.c", "acme.a", "acme.b"]

    replacement = Widget(id="acme.a", title="A2", order=0)
    dispose_replacement = host.register_widget(replacement)
    assert [item.title for item in host.widgets()] == ["A2", "C", "B"]
    # A stale disposer must not remove the later definition for the same id.
    dispose_a()
    assert any(item.id == "acme.a" for item in host.widgets())
    dispose_replacement()
    assert all(item.id != "acme.a" for item in host.widgets())

    assert {item["code"] for item in ctx.diagnostics()} >= {"widget_duplicate"}

    for disposer in (dispose_b, dispose_c):
        disposer()
    assert host.widgets() == []


def test_register_setting_panel_ordering_and_disposer(web: WebHarness) -> None:
    host = DefaultWebUIHost(web.kernel.ctx, plugin_id="baseui", web_root=baseui_web_root())
    dispose_late = host.register_setting_panel(SettingPanel(id="acme.z", title="Z", order=100))
    dispose_early = host.register_setting_panel(SettingPanel(id="acme.a", title="A", order=10))
    assert [panel.id for panel in host.setting_panels()] == ["acme.a", "acme.z"]
    dispose_early()
    assert [panel.id for panel in host.setting_panels()] == ["acme.z"]
    dispose_late()
    assert host.setting_panels() == []


def test_register_view_and_settings_section_reach_the_bootstrap(web: WebHarness) -> None:
    """Additive frontend-extension surface: integration package registrations."""
    host = DefaultWebUIHost(
        web.kernel.ctx, plugin_id="acme.work", web_root=baseui_web_root()
    )

    dispose_view = host.register_view(
        {
            "id": "items",
            "title": "启动项",
            "order": 10,
            "nav": True,
            "es_module": "/assets/plugins/acme.work/views/items.js",
        }
    )
    dispose_engines = host.register_settings_section(
        {
            "id": "engines",
            "title": "搜索引擎",
            "order": 30,
            "es_module": "/assets/plugins/acme.work/sections/engines.js",
        }
    )
    dispose_appearance = host.register_settings_section(
        {
            "id": "appearance",
            "title": "外观",
            "order": 5,
            "es_module": "/assets/plugins/acme.work/sections/appearance.js",
        }
    )

    payload = host.bootstrap()
    assert payload["contributions"] == [
        {
            "id": "items",
            "title": "启动项",
            "order": 10,
            "nav": True,
            "icon": None,
            "es_module": "/assets/plugins/acme.work/views/items.js",
            # baseui 0.8.0 view-palette triple, always present on views.
            "theme": None,
            "palette": None,
            "scope": "main",
        }
    ]
    assert [item["id"] for item in payload["settings_sections"]] == ["appearance", "engines"]

    # Disposers remove the entries again; a stale disposer is a no-op.
    dispose_appearance()
    dispose_engines()
    dispose_view()
    assert host.bootstrap()["contributions"] == []
    assert host.bootstrap()["settings_sections"] == []


def test_register_view_palette_reaches_the_bootstrap(web: WebHarness) -> None:
    """A view may borrow a theme's tokens and/or ship inline per-mode overrides."""
    host = DefaultWebUIHost(
        web.kernel.ctx, plugin_id="acme.work", web_root=baseui_web_root()
    )
    dispose = host.register_view(
        {
            "id": "items",
            "title": "启动项",
            "es_module": "/assets/plugins/acme.work/views/items.js",
            "theme": "yora.lastlight",
            "scope": "page",
            "palette": {
                "*": {"--trellis-accent": "#ff8800"},
                "dark": {"--trellis-paper": "#111417", "--trellis-ink": " #f5efe6 "},
            },
        }
    )
    contribution = host.bootstrap()["contributions"][0]
    assert contribution["theme"] == "yora.lastlight"
    assert contribution["scope"] == "page"
    assert contribution["palette"] == {
        "*": {"--trellis-accent": "#ff8800"},
        "dark": {"--trellis-paper": "#111417", "--trellis-ink": "#f5efe6"},
    }

    # Defaults are explicit in the payload: the client never has to guess.
    dispose()
    dispose_default = host.register_view(
        {"id": "plain", "es_module": "/assets/plugins/acme.work/views/plain.js"}
    )
    plain = host.bootstrap()["contributions"][0]
    assert plain["theme"] is None and plain["palette"] is None and plain["scope"] == "main"
    dispose_default()


def test_register_view_palette_validation(web: WebHarness) -> None:
    host = DefaultWebUIHost(web.kernel.ctx, web_root=baseui_web_root())
    base = {"id": "v", "es_module": "/x.js"}
    for bad in (
        {**base, "theme": "Bad Theme"},
        {**base, "theme": 7},
        {**base, "scope": "sidebar"},
        {**base, "scope": ""},
        {**base, "palette": {"dim": {"--trellis-ink": "#fff"}}},
        {**base, "palette": {"*": {"color": "#fff"}}},
        {**base, "palette": {"*": {"--trellis-ink": 7}}},
        {**base, "palette": {"*": {"--trellis-ink": ""}}},
        {**base, "palette": {"*": {"--trellis-ink": "a}b"}}},
        {**base, "palette": {"*": {"--trellis-ink": "red;--x:y"}}},
        {**base, "palette": {"*": {"--trellis-ink": "x" * 201}}},
    ):
        with pytest.raises(PluginError):
            host.register_view(bad)

    # Settings sections stay palette-free: the triple is a view-only surface.
    host.register_settings_section(
        {
            "id": "section",
            "es_module": "/x.js",
            "theme": "yora.lastlight",
            "palette": {"*": {"--trellis-ink": "#fff"}},
            "scope": "page",
        }
    )
    section = host.bootstrap()["settings_sections"][0]
    assert "theme" not in section and "palette" not in section and "scope" not in section


def test_theme_css_exposes_the_segment_the_palette_parser_reads() -> None:
    """A view palette borrows tokens from ``/api/theme.css?theme=…&mode=…``.

    The client parses the leading ``:root{…}`` block of that response
    (`js/palette.js::parseRootVariables`), so an explicit mode must render a
    single, deterministic block per mode (no media query, distinct values).
    """
    service = DefaultThemeService(builtins=builtin_themes())
    light = service.css(mode=ThemeMode.LIGHT, theme_id="yora.lastlight")
    dark = service.css(mode=ThemeMode.DARK, theme_id="yora.lastlight")
    assert light.startswith(":root{")
    assert dark.startswith(":root{")
    assert "@media" not in light and "@media" not in dark
    assert "--trellis-accent:" in light
    assert light != dark
    assert service.etag(mode=ThemeMode.LIGHT, theme_id="yora.lastlight") != service.etag(
        mode=ThemeMode.DARK, theme_id="yora.lastlight"
    )


def test_core_themes_plugin_serves_the_builtin_palette(web: WebHarness) -> None:
    """The bundled palette lives in the ``core.themes`` package (T11).

    The plugin hands its data module to the generic registry service, seeds both
    skins (``source="builtin"``) and mounts the documented theme routes — no
    palette copy lives in ``services/webui.py`` any more.
    """
    web.apply([("core.themes", "trellis.plugins.core_themes")])

    payload = web.request("/api/themes").json
    assert [item["id"] for item in payload["themes"]] == ["default", "yora.lastlight"]
    assert [item["source"] for item in payload["themes"]] == ["builtin", "builtin"]
    assert payload["active"] == "default"

    auto = web.request("/api/theme.css")
    assert auto.status == 200
    assert b"--trellis-paper" in auto.body
    assert b"@media (prefers-color-scheme: dark)" in auto.body
    dark = web.request("/api/theme.css?mode=dark")
    assert dark.status == 200
    assert dark.body != auto.body
    lastlight = web.request("/api/theme.css?theme=yora.lastlight&mode=light")
    assert lastlight.status == 200
    assert lastlight.body != web.request("/api/theme.css?mode=light").body


def test_theme_service_without_builtins_has_no_palette() -> None:
    """``DefaultThemeService`` is a registry: no data in, no palette out.

    This is the deliberate consequence of deleting the duplicated fallback in
    ``services/webui.py`` — an empty registry renders an empty stylesheet instead
    of a second, drifting copy of the default palette.
    """
    service = DefaultThemeService()
    assert service.list() == []
    assert service.css() == ""
    assert service.etag() == etag_for("")


def test_register_chrome_reaches_the_bootstrap(web: WebHarness) -> None:
    host = DefaultWebUIHost(
        web.kernel.ctx, plugin_id="acme.work", web_root=baseui_web_root()
    )
    dispose = host.register_chrome(
        "search", {"es_module": "/assets/plugins/acme.work/chrome-search.js"}
    )
    assert host.bootstrap()["chrome"] == {
        "search": {
            "name": "search",
            "es_module": "/assets/plugins/acme.work/chrome-search.js",
        }
    }
    with pytest.raises(PluginError):
        host.register_chrome("search", {"es_module": "https://evil.example/x.js"})
    with pytest.raises(PluginError):
        host.register_chrome("bad name", {"es_module": "/x.js"})
    dispose()
    assert host.bootstrap()["chrome"] == {}


def test_contribution_validation_and_capability_declaration(web: WebHarness) -> None:
    host = DefaultWebUIHost(web.kernel.ctx, web_root=baseui_web_root())

    for bad_view in (
        {"id": "bad id", "es_module": "/x.js"},
        {"id": "ok", "es_module": "https://evil.example/x.js"},
        {"id": "ok", "es_module": ""},
    ):
        with pytest.raises(PluginError):
            host.register_view(bad_view)

    host.declare_capability("search")
    # The mapped provider is absent, so bootstrap must not advertise it …
    assert "search" not in host.bootstrap()["capabilities"]
    host.declare_capability("studio")
    # … while unmapped capabilities are advertised as-is.
    assert "studio" in host.bootstrap()["capabilities"]
    with pytest.raises(PluginError):
        host.declare_capability("   ")


def test_register_asset_root_serves_plugin_assets(web: WebHarness, tmp_path: Path) -> None:
    host = DefaultWebUIHost(web.kernel.ctx, web_root=baseui_web_root())
    root = tmp_path / "acme-work-web"
    (root / "views").mkdir(parents=True)
    (root / "views" / "items.js").write_text("export const x = 1;", encoding="utf-8")
    (tmp_path / "outside.txt").write_text("secret", encoding="utf-8")

    dispose = host.register_asset_root("acme.work", root)
    data, media_type = host.static("plugins/acme.work/views/items.js")
    assert data == b"export const x = 1;"
    assert media_type.startswith("text/javascript")

    assert host.static("plugins/unknown/views/items.js") is None
    assert host.static("plugins/acme.work/views/missing.js") is None
    with pytest.raises(InvalidRequestError):
        host.static("plugins/acme.work/../outside.txt")
    with pytest.raises(PluginError):
        host.register_asset_root("bad id", root)
    with pytest.raises(PluginError):
        host.register_asset_root("acme.other", tmp_path / "missing")

    dispose()
    assert host.static("plugins/acme.work/views/items.js") is None


def test_widget_contract_validation(web: WebHarness) -> None:
    host = DefaultWebUIHost(web.kernel.ctx, plugin_id="baseui", web_root=baseui_web_root())
    with pytest.raises(ValidationError):
        Widget(id="acme.x", title="X", es_module="https://evil.example/x.js")
    with pytest.raises(ValidationError):
        Widget(id="acme.x", title="X", es_module="//evil.example/x.js")
    with pytest.raises(ValidationError):
        Widget(id="acme.x", title="X", slot="not-a-slot")
    # U0-c: setting extensions are not widget slots.
    with pytest.raises(ValidationError):
        Widget(id="acme.x", title="X", slot="settings.panels")

    with pytest.raises(PluginError):
        host.register_widget({"id": "acme.x", "title": "X", "es_module": "https://evil.example/x.js"})

    limited = DefaultWebUIHost(
        web.kernel.ctx, capabilities={"themes"}, web_root=baseui_web_root()
    )
    with pytest.raises(CapabilityUnavailableError):
        limited.register_widget(Widget(id="acme.x", title="X"))
    with pytest.raises(CapabilityUnavailableError):
        limited.register_setting_panel(SettingPanel(id="acme.p", title="P"))


def test_mount_releases_partial_routes_on_conflict(web: WebHarness) -> None:
    from trellis.services.http import json_response

    router = web.host.router_for("acme.rival")
    router.route("GET", "/api/webui/widgets", lambda request: json_response({"rival": True}))

    host = DefaultWebUIHost(web.kernel.ctx, plugin_id="baseui", web_root=baseui_web_root())
    with pytest.raises(PluginError):
        host.mount(router)

    # The already-registered routes were rolled back: GET / is not served.
    assert web.request("/").status == 404
    assert web.request("/favicon.ico").status == 404


# ── HTTP surface ────────────────────────────────────────────────────────────


def test_index_route_csp_and_no_store(web: WebHarness) -> None:
    host = apply_baseui(web)
    assert host.bootstrap()["port"] == web.host.port

    response = web.request("/")
    assert response.status == 200
    assert response.headers["content-type"] == "text/html; charset=utf-8"
    assert response.headers["cache-control"] == "no-store"
    csp = response.headers["content-security-policy"]
    assert csp == CSP_POLICY
    assert "script-src 'self' 'wasm-unsafe-eval'" in csp
    assert "'unsafe-eval'" not in csp
    body = response.body.decode("utf-8")
    assert 'id="trellis-boot-json"' in body
    assert "<script>window.__TRELLIS_BOOT__" not in body
    assert f'"port":{web.host.port}' in body
    assert f'"version":"{web.kernel.ctx.launcher_version}"' in body
    assert '"token":null' in body


def test_assets_route_cache_and_traversal(web: WebHarness) -> None:
    apply_baseui(web)

    response = web.request("/assets/js/app.js")
    assert response.status == 200
    assert response.headers["content-type"].startswith("text/javascript")
    assert response.headers["cache-control"] == "no-cache"
    assert b"import" in response.body

    immutable = web.request("/assets/js/app.js?v=deadbeef")
    assert immutable.status == 200
    assert immutable.headers["cache-control"] == "public, max-age=31536000, immutable"
    assert immutable.body == response.body

    missing = web.request("/assets/js/does-not-exist.js")
    assert missing.status == 404
    assert missing.headers["content-type"].startswith("text/plain")

    blocked = web.request("/assets/%2e%2e/%2e%2e/launcher.default.yml")
    assert blocked.status == 400
    assert blocked.code == "invalid_request"


def test_favicon_and_theme_css(web: WebHarness) -> None:
    # baseui 0.8.0: the palette (and /api/theme.css) belong to core.themes.
    web.apply([("core.themes", "trellis.plugins.core_themes")])
    apply_baseui(web)

    favicon = web.request("/favicon.ico")
    assert favicon.status == 200
    assert favicon.headers["content-type"].startswith("image/png")
    assert favicon.headers["cache-control"] == "public, max-age=604800"
    assert favicon.body[:8] == b"\x89PNG\r\n\x1a\n"

    css = web.request("/api/theme.css")
    assert css.status == 200
    assert css.headers["content-type"].startswith("text/css")
    assert css.headers["cache-control"] == "no-cache"
    assert b"--trellis-paper" in css.body
    assert b"@media (prefers-color-scheme: dark)" in css.body

    etag = css.headers["etag"]
    assert etag
    conditional = web.request("/api/theme.css", headers={"If-None-Match": etag})
    assert conditional.status == 304
    assert conditional.body == b""


def test_widgets_and_settings_endpoints(web: WebHarness) -> None:
    host = apply_baseui(web)

    payload = web.request("/api/webui/widgets").json
    assert payload["supported"] is True
    assert payload["slots"] == list(SLOT_KEYS)
    assert payload["slots"] == ["workspace.cards", "workspace.top", "sidebar.bottom"]
    assert "settings.panels" not in payload["slots"]
    assert set(payload["capabilities"]) >= {"widgets", "settings", "themes", "search"}
    assert payload["widgets"] == []

    host.register_widget(
        Widget(
            id="acme.clock",
            title="时钟",
            slot="workspace.top",
            order=5,
            html='<div class="clock"></div>',
            api="/api/plugins/acme.clock/now",
        )
    )
    payload = web.request("/api/webui/widgets").json
    assert [widget["id"] for widget in payload["widgets"]] == ["acme.clock"]
    assert payload["widgets"][0]["slot"] == "workspace.top"
    assert payload["widgets"][0]["api"] == "/api/plugins/acme.clock/now"

    panels = web.request("/api/webui/settings").json
    assert panels == {"supported": True, "panels": []}
    host.register_setting_panel(
        SettingPanel(
            id="acme.settings",
            title="Acme",
            order=100,
            form_schema={"type": "object", "properties": {"enabled": {"type": "boolean"}}},
            values={"enabled": True},
            api="/api/plugins/acme/settings",
        )
    )
    panels = web.request("/api/webui/settings").json
    assert [panel["id"] for panel in panels["panels"]] == ["acme.settings"]
    assert panels["panels"][0]["values"] == {"enabled": True}


def test_events_stream_forwards_whitelist(web: WebHarness) -> None:
    apply_baseui(web)

    idle = web.request("/api/events?wait=0.05")
    assert idle.status == 200
    assert idle.headers["content-type"].startswith("text/event-stream")
    assert idle.headers["cache-control"] == "no-store"
    assert b"retry: 2000" in idle.body
    assert b": ping" in idle.body

    ctx = web.kernel.ctx
    ctx.emit("items/changed", {"generation": 7, "count": 3})
    ctx.emit("app/ready", {"not": "whitelisted"})

    # No Last-Event-ID: the bounded backlog is replayed (reconnect gap safety).
    stream = web.request("/api/events?wait=0.05")
    body = stream.body.decode("utf-8")
    assert "event: items/changed" in body
    assert '"generation":7' in body
    assert "app/ready" not in body
    assert "id: 1" in body

    # A cursor suppresses everything already delivered.
    quiet = web.request("/api/events?wait=0.05", headers={"Last-Event-ID": "1"})
    assert b": ping" in quiet.body
    assert b"items/changed" not in quiet.body


# ── override semantics ──────────────────────────────────────────────────────

STUB_SERVICES = ("items", "scanner", "icons", "themes", "browsers", "opener", "tools.search")

STUB_PROVIDER = '''
"""Test stub provider for baseui's non-http dependencies."""

from pydantic import BaseModel, ConfigDict

from trellis.kernel.plugin import PluginMeta


class Config(BaseModel):
    model_config = ConfigDict(extra="forbid")


class _Stub:
    """Deliberately attribute-free: baseui must read services defensively."""


PLUGIN = PluginMeta(
    id="acme.services",
    name="Stub services",
    version="1.0.0",
    description="test stub provider",
    author="tests",
    provides={provides!r},
    priority=0,
)


def apply(ctx, config):
    for key in {provides!r}:
        ctx.provide(key, _Stub(), priority=PLUGIN.priority)
'''

HIGH_UI = '''
"""A product-level UI replacement used to prove the override contract."""

from pydantic import BaseModel, ConfigDict

from trellis.kernel.errors import CapabilityUnavailableError
from trellis.kernel.plugin import PluginMeta
from trellis.services.http import HTML_MEDIA_TYPE, text_response

INDEX = "<!doctype html><title>acme</title><main>acme ui</main>"


class Config(BaseModel):
    model_config = ConfigDict(extra="forbid")


class Host:
    plugin_id = "acme.darkui"
    name = "Acme Dark UI"
    version = "1.0.0"
    capabilities = frozenset()

    def mount(self, router):
        return router.route("GET", "/", self.index)

    def index(self, request):
        return text_response(INDEX, 200, HTML_MEDIA_TYPE)

    def index_html(self):
        return INDEX

    def static(self, path):
        return None

    def register_widget(self, widget):
        raise CapabilityUnavailableError("acme.darkui has no widget capability")

    def register_setting_panel(self, panel):
        raise CapabilityUnavailableError("acme.darkui has no settings capability")

    def widgets(self):
        return []

    def setting_panels(self):
        return []

    # Additive frontend-extension surface (baseui 0.6.0): the override protocol
    # must satisfy it; a replacement UI without these registrations is a no-op.
    def declare_capability(self, name):
        return None

    def register_view(self, contribution):
        return lambda: None

    def views(self):
        return []

    def register_settings_section(self, section):
        return lambda: None

    def settings_sections(self):
        return []

    def register_asset_root(self, plugin_id, directory):
        return lambda: None

    def register_chrome(self, name, spec):
        return lambda: None

    def chrome(self):
        return {}

    # Additive brand surface (baseui 0.7.0): a replacement UI may ignore it.
    def register_branding(self, spec):
        return lambda: None

    def branding(self):
        return None


PLUGIN = PluginMeta(
    id="acme.darkui",
    name="Acme Dark UI",
    version="1.0.0",
    description="test UI override",
    author="tests",
    provides=("webui",),
    inject=("http",),
    priority=1000,
)


def apply(ctx, config):
    host = Host()
    router = ctx.require("http").router_for(PLUGIN.id)
    ctx.provide("webui", host, priority=PLUGIN.priority)
    host.mount(router)
'''


def test_high_priority_ui_overrides_baseui_and_falls_back(
    web: WebHarness, tmp_path: Path
) -> None:
    stub_path = tmp_path / "acme_services.py"
    stub_path.write_text(STUB_PROVIDER.format(provides=STUB_SERVICES), encoding="utf-8")
    high_path = tmp_path / "acme_darkui.py"
    high_path.write_text(HIGH_UI, encoding="utf-8")

    web.apply(
        [
            ("acme.darkui", str(high_path)),
            ("acme.services", str(stub_path)),
            ("baseui", "trellis.plugins.baseui"),
        ]
    )

    manager = web.kernel.manager
    ctx = web.kernel.ctx

    assert manager.get("acme.darkui").state is PluginState.ACTIVE
    assert manager.get("acme.darkui").winning_keys == ["webui"]
    overridden = manager.get("baseui")
    assert overridden.state is PluginState.OVERRIDDEN
    assert overridden.overridden_by == "acme.darkui"
    assert overridden.overridden_keys == ["webui"]

    winner = ctx.require("webui")
    assert winner.plugin_id == "acme.darkui"

    overridden_ui = web.request("/")
    assert overridden_ui.status == 200
    assert b"acme ui" in overridden_ui.body
    assert b"__TRELLIS_BOOT__" not in overridden_ui.body

    chain = manager.override_chain("webui")
    assert [entry.plugin_id for entry in chain] == ["acme.darkui", "baseui"]
    assert chain[0].state == "active"
    assert chain[1].state == "overridden"
    assert chain[1].overridden_by == "acme.darkui"
    assert chain[1].reason == "higher_priority"

    # ── disable the winner: baseui returns without a restart ──────────────
    result = manager.disable("acme.darkui")
    assert result.applied is True
    assert manager.get("acme.darkui").state is PluginState.DISABLED
    restored = manager.get("baseui")
    assert restored.state is PluginState.ACTIVE
    assert restored.winning_keys == ["webui"]
    assert restored.overridden_keys == []

    winner = ctx.get("webui")
    assert winner is not None
    assert winner.plugin_id == "baseui"
    assert web.kernel.ctx.wait_idle("baseui", 5), "baseui did not process the fallback event"

    restored_page = web.request("/")
    assert restored_page.status == 200
    assert b'id="trellis-boot-json"' in restored_page.body
    assert b"acme ui" not in restored_page.body

    widgets = web.request("/api/webui/widgets").json
    assert widgets["supported"] is True

    # The event hub must subscribe again after the fallback re-mount.
    ctx.emit("items/changed", {"generation": 11})
    stream = web.request("/api/events?wait=0.2", headers={"Last-Event-ID": "0"})
    assert stream.status == 200
    assert "event: items/changed" in stream.body.decode("utf-8")

    # ── enable it again: the override is re-established instantly ─────────
    again = manager.enable("acme.darkui")
    assert again.applied is True
    assert manager.get("baseui").state is PluginState.OVERRIDDEN
    assert ctx.get("webui").plugin_id == "acme.darkui"
    assert b"acme ui" in web.request("/").body


def test_baseui_mounts_its_own_routes_when_it_wins(web: WebHarness) -> None:
    host = apply_baseui(web)
    assert web.kernel.ctx.get("webui").plugin_id == "baseui"
    assert host.widgets() == []
    response = web.request("/api/webui/settings")
    assert response.status == 200
    assert response.json == {"supported": True, "panels": []}
