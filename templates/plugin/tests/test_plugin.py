"""Contract test for the copyable plugin template.

Runs from the repository root with:

    python -m pytest templates/plugin
"""

from __future__ import annotations

import importlib.util
import sys
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from types import ModuleType

from trellis.testing import PluginHarness

PLUGIN_ROOT = Path(__file__).resolve().parents[1]
_MODULE_NAME = "trellis_template_contract_source"


@contextmanager
def _template_module(root: Path) -> Iterator[ModuleType]:
    """Import the plugin as a package, including relative submodules.

    ``submodule_search_locations`` makes ``from .helper import ...`` work, and
    the registered name is removed from ``sys.modules`` afterwards so the test
    does not leak a module into other tests.
    """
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


def test_template_plugin_serves_greeting(tmp_path: Path) -> None:
    with _template_module(PLUGIN_ROOT) as plugin:
        plugin_id = plugin.PLUGIN.id
        service_key = plugin.PLUGIN.provides[0]
        route = plugin.ROUTE

    with PluginHarness(tmp_path / "workspace", http=True) as harness:
        record = harness.load(PLUGIN_ROOT, plugin_id=plugin_id)
        harness.wait(plugin_id)
        assert record.state.value == "active"

        service = harness.service(service_key)
        assert service is not None
        assert service.greet("Trellis") == "hello, Trellis!"

        response = harness.client.get(f"{route}?name=Trellis")
        assert response.status == 200
        assert response.json == {"message": "hello, Trellis!"}

        assert harness.manager.disable(plugin_id).applied is True
        harness.assert_clean(plugin_id)
        assert harness.service(service_key) is None
