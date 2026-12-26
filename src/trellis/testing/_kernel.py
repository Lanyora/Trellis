"""Internal kernel assembly shared by the test kit and test support helpers.

This module is not part of the public plugin surface.  ``trellis.testing``
re-exports only the harness/client helpers; the ``Kernel`` container exists so
``tests/support.py`` can stay a thin compatibility wrapper.
"""

from __future__ import annotations

from collections.abc import Iterable, Sequence
from pathlib import Path
from typing import Any

from trellis.kernel.context import Context
from trellis.kernel.loader import Loader, PluginEntry
from trellis.services.config import DefaultConfigService
from trellis.services.paths import DefaultPathsService
from trellis.services.plugins import DefaultPluginManager

__all__ = ["Kernel", "build_kernel"]


class Kernel:
    """Small container so callers can reach every assembled kernel piece."""

    def __init__(
        self,
        *,
        ctx: Context,
        config: DefaultConfigService,
        loader: Loader,
        manager: DefaultPluginManager,
        data_dir: Path,
    ) -> None:
        self.ctx = ctx
        self.config = config
        self.loader = loader
        self.manager = manager
        self.data_dir = data_dir

    def close(self) -> None:
        self.loader.dispose_all()
        self.manager.close()
        self.ctx.close()


def build_kernel(
    directory: Path,
    *,
    plugins: list[tuple[str, Path]] | None = None,
    cli: dict[str, Any] | None = None,
    launcher_version: str = "0.1.0",
    with_paths: bool = False,
    plugin_dir: Path | None = None,
    builtin_modules: Sequence[str] | None = None,
    entry_points: Iterable[tuple[str, str]] | None = None,
    required_ids: Iterable[str] | None = None,
) -> Kernel:
    """Assemble a real kernel: Context + config + plugin manager + loader.

    ``with_paths`` adds the kernel ``paths`` service (used by the plugin
    harness).  The remaining keyword arguments are forwarded to ``Loader`` for
    isolated test hosts that must not discover the built-in plugins.
    """
    root = Path(directory)
    data_dir = root / "data"
    data_dir.mkdir(parents=True, exist_ok=True)
    configured_plugin_dir = plugin_dir if plugin_dir is not None else root / "plugins"
    ctx = Context(
        data_dir=data_dir,
        cache_dir=root / "cache",
        launcher_version=launcher_version,
    )
    config = DefaultConfigService(
        data_dir,
        defaults_path=root / "launcher.default.yml",
        cli=cli,
    )
    ctx.provide_kernel("config", config)
    if with_paths:
        ctx.provide_kernel(
            "paths",
            DefaultPathsService(
                home_dir=root,
                data_dir=data_dir,
                plugins_dir=configured_plugin_dir,
                plugin_data_dir=data_dir / "plugin-data",
                config_file=data_dir / "launcher.local.yml",
                log_file=data_dir / "trellis.log",
            ),
        )
    loader = Loader(
        ctx,
        launcher_version=launcher_version,
        plugin_dir=configured_plugin_dir,
        builtin_modules=builtin_modules,
        entry_points=entry_points,
        required_ids=required_ids,
    )
    manager = DefaultPluginManager(ctx, loader, launcher_version=launcher_version)
    ctx.provide_kernel("plugins", manager)
    if plugins:
        loader.apply_all(
            [
                PluginEntry(id=plugin_id, module=str(path), source="insert")
                for plugin_id, path in plugins
            ]
        )
    return Kernel(ctx=ctx, config=config, loader=loader, manager=manager, data_dir=data_dir)
