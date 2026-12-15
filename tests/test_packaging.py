"""Packaging contract (baseui 0.8.0, T11).

The four built-in plugins are **standard packages** (``__init__.py`` +
co-located data/resources) and the build-less client must stay readable in the
three shapes this project ships: a source checkout, an installed wheel
(``importlib.resources``) and a frozen PyInstaller bundle (``sys._MEIPASS``).
"""

from __future__ import annotations

import importlib
import pkgutil
import sys
from pathlib import Path

import pytest

BUILTIN_PACKAGES = ("baseui", "core_themes", "shell", "tray")


def test_builtin_plugins_are_standard_packages() -> None:
    package = importlib.import_module("trellis.plugins")
    discovered = {
        info.name for info in pkgutil.iter_modules(package.__path__) if not info.name.startswith("_")
    }
    assert set(BUILTIN_PACKAGES) <= discovered

    for name in BUILTIN_PACKAGES:
        module = importlib.import_module(f"trellis.plugins.{name}")
        assert Path(module.__file__).name == "__init__.py", name
        # The directory-plugin loader relies on these two attributes too.
        assert module.PLUGIN.id, name
        assert callable(module.apply), name


def test_core_themes_palette_data_lives_in_the_package() -> None:
    """One source of truth for the builtin tokens (no copy in services/)."""
    from trellis.plugins.core_themes import palettes

    assert Path(palettes.__file__).name == "palettes.py"
    themes = palettes.builtin_themes()
    assert [theme.id for theme in themes] == ["default", "yora.lastlight"]
    assert {"default", "yora.lastlight"} == palettes.BUILTIN_THEME_IDS
    assert all(theme.variables.get("light") for theme in themes)

    # ``services/webui/`` must not keep a second copy of the default palette.
    import trellis.services.webui as webui

    assert not hasattr(webui, "render_theme_css")
    assert not hasattr(webui, "_LIGHT_VARS")
    assert not hasattr(webui, "_DARK_VARS")


def test_core_service_packages_keep_a_single_module_facade() -> None:
    """``services/http`` and ``services/webui`` are packages, not new import paths.

    The split (baseui 0.8.2) moved implementation detail into submodules; the
    kernel resolves ``ctx.http`` / ``ctx.webui`` by importing
    ``trellis.services.<key>`` and reading the protocol attribute, so every
    documented name must stay reachable from the package itself.
    """
    import trellis.services.http as http_module
    import trellis.services.webui as webui_module

    for module in (http_module, webui_module):
        for name in module.__all__:
            assert hasattr(module, name), f"{module.__name__}.{name} is missing"

    from trellis.kernel.context import service_protocols

    protocols = service_protocols()
    assert protocols["http"] is http_module.HttpHost
    assert protocols["webui"] is webui_module.WebUIHost

    # The façade re-exports the implementation instead of duplicating it.
    from trellis.services.http import host as http_host
    from trellis.services.webui import host as webui_host

    assert http_host.DefaultHttpHost is http_module.DefaultHttpHost
    assert webui_host.DefaultWebUIHost is webui_module.DefaultWebUIHost


def test_baseui_web_root_resolves_source_wheel_and_frozen(
    monkeypatch, tmp_path: Path
) -> None:
    from trellis.plugins.baseui import assets

    # Source tree / installed wheel: importlib.resources points at the package data.
    root = assets.web_root()
    assert (root / "index.html").is_file()
    assert (root / "js" / "app.js").is_file()
    assert (root / "css" / "base.css").is_file()

    # An installed wheel resolves its own package directory through resources.
    wheel_root = tmp_path / "site-packages" / "trellis" / "plugins" / "baseui"
    (wheel_root / "web").mkdir(parents=True)
    (wheel_root / "web" / "index.html").write_text("<!doctype html>", encoding="utf-8")
    monkeypatch.delattr(sys, "_MEIPASS", raising=False)
    monkeypatch.setattr(assets, "_resource_files", lambda package: wheel_root)
    assert assets.web_root() == wheel_root / "web"

    # Frozen bundle: ``sys._MEIPASS/trellis/plugins/baseui/web`` wins.
    frozen = tmp_path / "meipass"
    target = frozen / "trellis" / "plugins" / "baseui" / "web"
    target.mkdir(parents=True)
    (target / "index.html").write_text("<!doctype html>", encoding="utf-8")
    monkeypatch.setattr(sys, "_MEIPASS", str(frozen), raising=False)
    assert assets.web_root() == target

    # A frozen bundle without the assets falls back to the resource lookup
    # instead of crashing the launcher.
    monkeypatch.setattr(sys, "_MEIPASS", str(tmp_path / "empty"), raising=False)
    assert (assets.web_root() / "index.html").is_file()


def test_baseui_web_root_last_resort_fallback(monkeypatch) -> None:
    """Without frozen or resource data, stay inside the baseui package."""
    from trellis.plugins.baseui import assets

    def _no_resources(*args, **kwargs):
        raise RuntimeError("no resources")

    monkeypatch.delattr(sys, "_MEIPASS", raising=False)
    monkeypatch.setattr(assets, "_resource_files", _no_resources)

    root = assets.web_root()
    assert root == Path(assets.__file__).resolve().parent / "web"
    assert (root / "index.html").is_file()


def test_default_webui_host_requires_an_explicit_asset_root() -> None:
    from trellis.services import webui

    assert not hasattr(webui, "bundled_web_root")
    with pytest.raises(TypeError):
        webui.DefaultWebUIHost()
