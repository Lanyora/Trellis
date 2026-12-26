"""Standard directory plugins (``<home>/plugins/<dir>/``) and their assets.

Covers ``docs/plugin-api.md`` §6: a directory plugin is a Python package imported
under a private name (relative imports work, no cross-plugin collisions), may carry
a ``plugin.yml`` (``id`` / ``entry`` / descriptive metadata), persists state through
``ctx.plugin_data_dir()`` and publishes ``assets/`` at
``GET /plugin-assets/<plugin_id>/<path>`` (with traversal defences).
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

from support import AppClient, boot_app

INIT_PY = '''\
"""Directory plugin package: proves relative imports run on package import."""

from __future__ import annotations

from .helper import LABEL, PACKAGE_MARKER

assert LABEL and PACKAGE_MARKER
'''

HELPER_PY = '''\
"""Sibling module reached with ``from .helper import ...``."""

LABEL = "acme-pkg"
PACKAGE_MARKER = "init-ok"
'''

MAIN_PY = '''\
"""Entry module of the directory plugin (``plugin.yml entry: main.py``)."""

from __future__ import annotations

from pydantic import BaseModel, ConfigDict, Field

from trellis.kernel.plugin import PluginMeta

from .helper import LABEL


class Config(BaseModel):
    model_config = ConfigDict(extra="forbid", title="Acme 目录插件")

    label: str = Field("pkg", description="写入 plugin-data 的值")


PLUGIN = PluginMeta(
    id="acme.pkg",
    name="Acme",
    version="1.0.0",
    description="standard directory plugin",
    author="tests",
    requires_launcher=">=0.1.0",
    provides=(),
    inject=(),
    priority=0,
)


def apply(ctx, config):
    data = ctx.plugin_data_dir()
    (data / "state.txt").write_text(f"{LABEL}:{config.label}", encoding="utf-8")
'''

PLAIN_INIT = '''\
"""Plain package directory plugin (no plugin.yml)."""

from __future__ import annotations

from pydantic import BaseModel, ConfigDict

from trellis.kernel.plugin import PluginMeta


class Config(BaseModel):
    model_config = ConfigDict(extra="forbid", title="Plain")


PLUGIN = PluginMeta(
    id="acme.plain",
    name="Plain",
    version="1.0.0",
    description="plain package plugin",
    author="tests",
    requires_launcher=">=0.0.0",
    provides=(),
    inject=(),
    priority=0,
)


def apply(ctx, config):
    (ctx.plugin_data_dir() / "plain.txt").write_text("plain", encoding="utf-8")
'''

CLASS_FORM_PY = '''\
"""Class-form directory plugin exported as ``plugin:AcmePlugin``."""

from __future__ import annotations

from pydantic import BaseModel, ConfigDict

from trellis.kernel.plugin import PluginMeta

from .helper import LABEL


class Config(BaseModel):
    model_config = ConfigDict(extra="forbid", title="Class form")


class AcmePlugin:
    PLUGIN = PluginMeta(
        id="acme.class",
        name="Class form",
        version="1.0.0",
        description="class-form directory plugin",
        author="tests",
        requires_launcher=">=0.0.0",
        provides=(),
        inject=(),
        priority=0,
    )
    Config = Config

    def apply(self, ctx, config):
        (ctx.plugin_data_dir() / "class.txt").write_text(LABEL, encoding="utf-8")
'''


def _write(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


def _acme_pkg(home: Path, *, manifest: str | None = None) -> Path:
    """Materialise ``<home>/plugins/acme_pkg`` with __init__.py + helper + assets."""
    plugin = home / "plugins" / "acme_pkg"
    _write(plugin / "__init__.py", INIT_PY)
    _write(plugin / "helper.py", HELPER_PY)
    _write(plugin / "main.py", MAIN_PY)
    _write(
        plugin / "plugin.yml",
        manifest
        if manifest is not None
        else "id: acme.pkg\nentry: main.py\nname: Acme 目录插件\nversion: 2.0.0\n",
    )
    _write(plugin / "assets" / "widget.js", "export function mount(el) { el.textContent = 'acme'; }\n")
    _write(plugin / "assets" / "nested" / "app.css", ".acme { color: #b0501c; }\n")
    return plugin


def _client(launcher: Any) -> AppClient:
    return AppClient(launcher.port)


def _record(client: AppClient, plugin_id: str) -> dict[str, Any]:
    return next(
        item for item in client.get("/api/plugins").json["plugins"] if item["id"] == plugin_id
    )


# ── full chain ─────────────────────────────────────────────────────────────


def test_directory_plugin_full_chain(tmp_path: Path) -> None:
    home = tmp_path / "home"
    plugin_dir = _acme_pkg(home)
    launcher = boot_app(home)
    try:
        client = _client(launcher)
        record = _record(client, "acme.pkg")
        assert record["source"] == "directory"
        assert record["state"] == "active"
        assert record["name"] == "Acme 目录插件", "plugin.yml may override descriptive metadata"
        assert record["version"] == "2.0.0"
        assert record["required"] is False
        assert record["config"] == {"label": "pkg"}

        # relative imports worked and state went to plugin-data, not the code dir
        state = home / "plugin-data" / "acme.pkg" / "state.txt"
        assert state.read_text(encoding="utf-8") == "acme-pkg:pkg"
        assert not (plugin_dir / "state.txt").exists()

        # assets are published under /plugin-assets/<plugin_id>/
        widget = client.get("/plugin-assets/acme.pkg/widget.js")
        assert widget.status == 200
        assert widget.headers["content-type"] == "text/javascript; charset=utf-8"
        assert b"mount" in widget.body
        nested = client.get("/plugin-assets/acme.pkg/nested/app.css")
        assert nested.status == 200
        assert nested.headers["content-type"] == "text/css; charset=utf-8"
        assert client.get("/plugin-assets/acme.pkg/widget.js?v=abc").headers[
            "cache-control"
        ].startswith("public, max-age=31536000")
        assert client.get("/plugin-assets/acme.pkg/widget.js").headers["cache-control"] == "no-cache"

        # traversal / unknown plugins / missing files never escape the assets root
        assert client.get("/plugin-assets/acme.pkg/..%2fplugin.yml").status == 400
        assert client.get("/plugin-assets/acme.pkg/..%2f..%2flauncher.yml").status == 400
        assert client.get("/plugin-assets/acme.pkg/%2e%2e/helper.py").status == 400
        unknown = client.get("/plugin-assets/acme.ghost/widget.js")
        assert unknown.status == 404
        assert unknown.code == "unknown_plugin_asset"
        assert client.get("/plugin-assets/acme.pkg/missing.js").status == 404
        assert launcher.http.plugin_assets() == {
            "acme.pkg": str(plugin_dir / "assets")
        }
    finally:
        launcher.stop()


def test_directory_plugin_without_manifest(tmp_path: Path) -> None:
    home = tmp_path / "home"
    _write(home / "plugins" / "plain_pkg" / "__init__.py", PLAIN_INIT)
    _write(home / "plugins" / "plain_pkg" / "assets" / "plain.txt", "plain")
    launcher = boot_app(home)
    try:
        record = _record(_client(launcher), "acme.plain")
        assert record["state"] == "active"
        assert record["source"] == "directory"
        assert (home / "plugin-data" / "acme.plain" / "plain.txt").is_file()
        assert _client(launcher).get("/plugin-assets/acme.plain/plain.txt").status == 200
    finally:
        launcher.stop()


def test_class_form_directory_plugin_entry(tmp_path: Path) -> None:
    home = tmp_path / "home"
    plugin = home / "plugins" / "class_pkg"
    _write(plugin / "helper.py", HELPER_PY)
    _write(plugin / "plugin.py", CLASS_FORM_PY)
    _write(plugin / "plugin.yml", "id: acme.class\nentry: plugin:AcmePlugin\n")
    launcher = boot_app(home)
    try:
        record = _record(_client(launcher), "acme.class")
        assert record["state"] == "active"
        assert (home / "plugin-data" / "acme.class" / "class.txt").read_text(
            encoding="utf-8"
        ) == "acme-pkg"
    finally:
        launcher.stop()


def test_namespace_directory_plugin_with_explicit_entry(tmp_path: Path) -> None:
    home = tmp_path / "home"
    plugin = home / "plugins" / "ns_pkg"
    _write(plugin / "helper.py", HELPER_PY)
    _write(plugin / "main.py", MAIN_PY)
    _write(plugin / "plugin.yml", "id: acme.pkg\nentry: main.py\n")
    # no __init__.py: the launcher still builds a namespace package for the entry
    launcher = boot_app(home)
    try:
        assert _record(_client(launcher), "acme.pkg")["state"] == "active"
        assert (home / "plugin-data" / "acme.pkg" / "state.txt").is_file()
    finally:
        launcher.stop()


def test_two_directory_plugins_do_not_collide_on_helper_modules(tmp_path: Path) -> None:
    home = tmp_path / "home"
    _acme_pkg(home)
    other = home / "plugins" / "other_pkg"
    _write(other / "helper.py", 'LABEL = "other"\nPACKAGE_MARKER = "init-ok"\n')
    _write(
        other / "__init__.py",
        '''\
from __future__ import annotations

from pydantic import BaseModel, ConfigDict

from trellis.kernel.plugin import PluginMeta

from .helper import LABEL


class Config(BaseModel):
    model_config = ConfigDict(extra="forbid", title="Other")


PLUGIN = PluginMeta(
    id="acme.other",
    name="Other",
    version="1.0.0",
    description="second directory plugin with the same helper name",
    author="tests",
    requires_launcher=">=0.0.0",
    provides=(),
    inject=(),
    priority=0,
)


def apply(ctx, config):
    (ctx.plugin_data_dir() / "label.txt").write_text(LABEL, encoding="utf-8")
''',
    )
    launcher = boot_app(home)
    try:
        client = _client(launcher)
        assert _record(client, "acme.other")["state"] == "active"
        assert (home / "plugin-data" / "acme.other" / "label.txt").read_text(
            encoding="utf-8"
        ) == "other"
        assert (home / "plugin-data" / "acme.pkg" / "state.txt").read_text(
            encoding="utf-8"
        ) == "acme-pkg:pkg"
    finally:
        launcher.stop()


# ── lifecycle: disable / reload ────────────────────────────────────────────


def test_disabling_a_directory_plugin_removes_its_assets(tmp_path: Path) -> None:
    home = tmp_path / "home"
    _acme_pkg(home)
    launcher = boot_app(home)
    try:
        client = _client(launcher)
        assert client.get("/plugin-assets/acme.pkg/widget.js").status == 200
        assert launcher.loader.state("acme.pkg") == "active"

        changed = launcher.manager.disable("acme.pkg")
        assert changed.applied is True
        assert launcher.loader.state("acme.pkg") == "disabled"
        assert launcher.http.plugin_assets() == {}
        assert client.get("/plugin-assets/acme.pkg/widget.js").status == 404

        re_enabled = launcher.manager.enable("acme.pkg")
        assert re_enabled.applied is True
        assert launcher.loader.state("acme.pkg") == "active"
        assert client.get("/plugin-assets/acme.pkg/widget.js").status == 200
    finally:
        launcher.stop()


def test_reloading_a_directory_plugin_keeps_assets_and_package_state(tmp_path: Path) -> None:
    home = tmp_path / "home"
    _acme_pkg(home)
    launcher = boot_app(home)
    try:
        client = _client(launcher)
        assert launcher.loader.reload("acme.pkg") is True
        assert _record(client, "acme.pkg")["state"] == "active"
        assert client.get("/plugin-assets/acme.pkg/widget.js").status == 200
        assert (home / "plugin-data" / "acme.pkg" / "state.txt").is_file()
    finally:
        launcher.stop()


# ── failure handling ───────────────────────────────────────────────────────


def test_broken_directory_plugin_is_optional_and_uses_the_manifest_id(tmp_path: Path) -> None:
    home = tmp_path / "home"
    plugin = home / "plugins" / "broken_pkg"
    _write(plugin / "plugin.yml", "id: acme.broken\nentry: main.py\n")
    _write(plugin / "main.py", 'raise RuntimeError("broken directory plugin")\n')
    launcher = boot_app(home)
    try:
        client = _client(launcher)
        record = _record(client, "acme.broken")
        assert record["state"] == "failed"
        assert record["required"] is False
        assert record["error"]["code"] == "plugin_import"
        assert "broken directory plugin" in record["error"]["message"]
        assert client.get("/api/health").json["status"] == "degraded"
        assert client.get("/").status == 200
    finally:
        launcher.stop()


def test_plugin_yml_id_mismatch_fails_loudly(tmp_path: Path) -> None:
    home = tmp_path / "home"
    _acme_pkg(home, manifest="id: acme.other\nentry: main.py\n")
    launcher = boot_app(home)
    try:
        # the manifest id names the failed entry (stable for disable lists/telemetry)
        record = _record(_client(launcher), "acme.other")
        assert record["state"] == "failed"
        assert record["error"]["code"] == "plugin_meta"
        assert "acme.other" in record["error"]["message"]
        assert "acme.pkg" in record["error"]["message"]
    finally:
        launcher.stop()


def test_plugin_yml_unknown_key_is_rejected(tmp_path: Path) -> None:
    home = tmp_path / "home"
    _acme_pkg(home, manifest="id: acme.pkg\nentry: main.py\nbogus: 1\n")
    launcher = boot_app(home)
    try:
        # an unreadable manifest means the package cannot be identified: fall back
        # to the sanitised directory name so the failure is still visible
        record = _record(_client(launcher), "acme_pkg")
        assert record["state"] == "failed"
        assert record["error"]["code"] == "plugin_meta"
        assert "unknown key" in record["error"]["message"]
        assert "bogus" in record["error"]["message"]
    finally:
        launcher.stop()


def test_single_file_and_directory_plugins_coexist(tmp_path: Path) -> None:
    home = tmp_path / "home"
    _acme_pkg(home)
    _write(
        home / "plugins" / "single.py",
        '''\
from __future__ import annotations

from pydantic import BaseModel, ConfigDict

from trellis.kernel.plugin import PluginMeta


class Config(BaseModel):
    model_config = ConfigDict(extra="forbid", title="Single")


PLUGIN = PluginMeta(
    id="acme.single",
    name="Single",
    version="1.0.0",
    description="single-file plugin next to a directory plugin",
    author="tests",
    requires_launcher=">=0.0.0",
    provides=(),
    inject=(),
    priority=0,
)


def apply(ctx, config):
    (ctx.plugin_data_dir() / "single.txt").write_text("single", encoding="utf-8")
''',
    )
    _write(home / "plugins" / "single_assets" / "assets" / "x.js", "// not a plugin")
    launcher = boot_app(home)
    try:
        client = _client(launcher)
        assert _record(client, "acme.single")["state"] == "active"
        assert _record(client, "acme.pkg")["state"] == "active"
        # a single-file plugin has no assets tree; only registered directory plugins count
        assert set(launcher.http.plugin_assets()) == {"acme.pkg"}
    finally:
        launcher.stop()


def test_ignored_directory_names(tmp_path: Path) -> None:
    home = tmp_path / "home"
    _acme_pkg(home)
    # underscore / dot prefixed directories and __pycache__ are never plugins
    for name in ("_disabled", ".hidden", "__pycache__"):
        _write(home / "plugins" / name / "__init__.py", 'raise RuntimeError("must not load")\n')
    launcher = boot_app(home)
    try:
        ids = {item["id"] for item in _client(launcher).get("/api/plugins").json["plugins"]}
        assert "acme.pkg" in ids
        assert not any(item.startswith(("_disabled", ".hidden", "__pycache__")) for item in ids)
        assert launcher.loader.state("acme.pkg") == "active"
    finally:
        launcher.stop()
