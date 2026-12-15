"""``core.themes`` — the built-in ``ctx.themes`` provider.

Contract: ``docs/ctx-contracts.md`` §6/§13.2, ``docs/http-api.md`` §3.4/§8.1/§8.2
and ``docs/plugin-api.md`` §1–§4.

The plugin is a thin shell: it owns the service instance, seeds the two bundled
skins from its own data module (:mod:`.palettes` — the single source of the
builtin tokens), mounts ``/api/theme.css`` + ``/api/themes`` and lets a sibling
plugin add more skins with ``ctx.themes.register(...)``.
"""

from __future__ import annotations

from pydantic import BaseModel, ConfigDict, Field

from ...kernel.context import Context
from ...kernel.plugin import PluginMeta
from ...services.themes import DefaultThemeService, ThemeMode, mount_theme_api
from .._mount import mount_when_ready
from .palettes import builtin_themes

__all__ = ["PLUGIN", "Config", "apply"]


class Config(BaseModel):
    """``plugins.core.themes`` (mirrors ``data/launcher.default.yml``)."""

    model_config = ConfigDict(extra="forbid", title="core.themes 配置")

    active: str = Field(
        "default",
        description="当前激活的主题 id（见 GET /api/themes）",
    )
    mode: ThemeMode = Field(
        ThemeMode.AUTO,
        description="模式偏好：light / dark / auto；auto 由 prefers-color-scheme 决定",
    )


PLUGIN = PluginMeta(
    id="core.themes",
    name="核心主题",
    version="0.1.0",
    description="内置暖纸皮肤与夜光皮肤，注册/切换/渲染 CSS 并持久化到 USER 层",
    author="Lanyora",
    icon="palette",
    requires_launcher=">=0.1.0",
    provides=("themes",),
    inject=(),
    priority=0,
)


def apply(ctx: Context, config: Config) -> None:
    """Provide ``ctx.themes`` and mount ``/api/theme.css`` + ``/api/themes``."""
    service = DefaultThemeService(
        ctx.config,
        emit=ctx.emit,
        configured=config,
        builtins=builtin_themes(),
    )
    mount_when_ready(ctx, PLUGIN.id, lambda router: mount_theme_api(service, router))
    ctx.provide("themes", service, priority=PLUGIN.priority)
