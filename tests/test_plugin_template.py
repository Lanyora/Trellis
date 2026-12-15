"""Root-only meta-test: copy/rename the template and add a relative import.

The template's own test must stay a generic contract test that a user can keep
after customizing the plugin.  This test owns the copy/rename/package-relative
import verification and works only in a temporary copy.
"""

from __future__ import annotations

import importlib.util
import shutil
import sys
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from types import ModuleType

from trellis.testing import PluginHarness

REPO_ROOT = Path(__file__).resolve().parents[1]
TEMPLATE_ROOT = REPO_ROOT / "templates" / "plugin"
_MODULE_NAME = "trellis_template_root_meta"


@contextmanager
def _package_module(root: Path) -> Iterator[ModuleType]:
    """Import ``root/__init__.py`` as a package (relative imports work)."""
    name = _MODULE_NAME
    spec = importlib.util.spec_from_file_location(
        name,
        root / "__init__.py",
        submodule_search_locations=[str(root)],
    )
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    previous = sys.modules.get(name)
    sys.modules[name] = module
    try:
        spec.loader.exec_module(module)
        yield module
    finally:
        for key in [key for key in sys.modules if key == name or key.startswith(name + ".")]:
            sys.modules.pop(key, None)
        if previous is not None:
            sys.modules[name] = previous


def test_copied_renamed_template_with_relative_helper_greeter(tmp_path: Path) -> None:
    copied = tmp_path / "renamed_plugin"
    shutil.copytree(
        TEMPLATE_ROOT,
        copied,
        ignore=shutil.ignore_patterns("__pycache__", "*.pyc", ".pytest_cache"),
    )
    (copied / "helper.py").write_text(
        "class Greeter:\n"
        "    def __init__(self, greeting: str) -> None:\n"
        "        self.greeting = greeting\n"
        "\n"
        "    def greet(self, name: str) -> str:\n"
        '        return f"{self.greeting} [helper], {name}"\n',
        encoding="utf-8",
    )
    source = (copied / "__init__.py").read_text(encoding="utf-8")
    marker = "def apply(ctx: PluginContext, config: Config) -> None:"
    assert marker in source
    # Importing the helper's Greeter before apply shadows the template's local
    # class, so both the source import and runtime route use the relative import.
    source = source.replace(marker, "from .helper import Greeter\n\n\n" + marker, 1)
    source = source.replace("example.template", "acme.renamed")
    source = source.replace("/api/template/greet", "/api/renamed/greet")
    (copied / "__init__.py").write_text(source, encoding="utf-8")

    with _package_module(copied) as plugin:
        assert plugin.PLUGIN.id == "acme.renamed"
        assert plugin.PLUGIN.provides == ("acme.renamed",)
        assert plugin.ROUTE == "/api/renamed/greet"
        plugin_id = plugin.PLUGIN.id
        service_key = plugin.PLUGIN.provides[0]
        route = plugin.ROUTE
        assert plugin.Greeter("hi").greet("X") == "hi [helper], X"

    with PluginHarness(tmp_path / "home", http=True) as harness:
        harness.load(copied, plugin_id=plugin_id)
        harness.wait(plugin_id)
        service = harness.service(service_key)
        assert service is not None
        assert service.greet("Trellis") == "hello [helper], Trellis"
        response = harness.client.get(f"{route}?name=Trellis")
        assert response.status == 200
        assert response.json == {"message": "hello [helper], Trellis"}

        assert harness.manager.disable(plugin_id).applied is True
        harness.assert_clean(plugin_id)
