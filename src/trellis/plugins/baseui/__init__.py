"""``baseui`` — the built-in start page UI (``ctx.webui`` owner).

Contract: ``docs/architecture.md`` §6, ``docs/ctx-contracts.md`` §5 and
``docs/http-api.md`` §3/§8/§9.2.

Responsibilities, kept deliberately thin:

* resolve its own packaged ``web/`` asset root and build the default
  :class:`~trellis.services.webui.DefaultWebUIHost` from this plugin's ``Config``;
* register the shell brand identity (name / version label / mark / window-title
  template) through ``webui.register_branding()``, defaulted from
  ``plugins.baseui.brand``;
* register the built-in ``system`` view through the very same server-side
  ``webui.register_view()`` surface an integration package uses. There is no
  privileged built-in view list in the shell any more (``contrib/builtin.js``
  is gone); ``plugins.baseui.show_system`` is the single switch — when it is
  false the view is never registered, so the nav entry and the page both
  disappear;
* register the ``webui`` service at ``priority=0`` (the documented primary
  override point);
* mount the host's route set **while — and only while — ``baseui`` wins the
  ``webui`` election**. A third-party UI registering the same ``GET /`` at a
  higher ``priority`` would otherwise hit a route conflict, so the mount is
  re-elected on every ``service/elect`` event: the moment another provider wins,
  ``baseui`` releases its routes and is reported as ``overridden`` by the loader;
  the moment that provider is disabled or fails, ``baseui`` re-mounts instantly
  without a restart.

Items, icons, browsers, opener and search are reached by the client through the
documented HTTP API when an integration package provides them; themes come from
the bundled ``core.themes`` plugin. ``apply`` only *reads* the base services
defensively — a missing or partial service never fails the plugin.

The header search container stays in the shell markup as the mount point for an
integration package's ``chrome: search`` behaviour, but it is only shown when a
``tools.search`` provider exists: the host drops the ``search`` capability from
bootstrap when that service is absent, and the shell hides the form, shortcut hint
and sidebar entry accordingly.
"""

from __future__ import annotations

import base64
import binascii
import hashlib
import logging
import os
import re
import threading
from collections.abc import Callable, Mapping
from pathlib import Path
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator

from ...kernel.effect import Disposer
from ...kernel.errors import InvalidRequestError
from ...kernel.plugin import PluginMeta
from ...services.http import bytes_response, error_response, json_response
from ...services.webui import DefaultWebUIHost
from .assets import web_root as _baseui_web_root

__all__ = ["PLUGIN", "SYSTEM_VIEW", "BackgroundConfig", "BrandConfig", "Config", "apply"]

logger = logging.getLogger("trellis.plugins.baseui")

#: The built-in read-only system view (baseui 0.7.0). It is registered through
#: the same ``ctx.webui.register_view()`` surface an integration package uses, so
#: the shell keeps no static view list: bootstrap ``contributions`` is the only
#: list of modules to load. The fields mirror the seat entry that the module
#: itself registers in ``apply(ui)`` (``contrib/views/system.js``).
SYSTEM_VIEW: Mapping[str, Any] = {
    "id": "system",
    "title": "系统",
    "order": 20,
    "nav": True,
    "es_module": "/assets/contrib/views/system.js",
}

#: Imported-background storage (baseui 0.7.0, T09; 10 MiB since 0.8.1). Files live
#: under ``<home>/plugin-data/baseui/backgrounds/`` and are content-addressed, so
#: one id can be served with an immutable cache header and re-importing the same
#: bytes never writes twice. The 10 MiB decoded cap stays below the kernel's
#: 16 MiB JSON body cap (a 10 MiB file is ~13.4 MiB base64).
BACKGROUND_MAX_BYTES = 10 * 1024 * 1024
BACKGROUND_PREFIX = "/api/baseui/backgrounds/"
BACKGROUND_CONTENT_TYPES: Mapping[str, str] = {
    "image/png": ".png",
    "image/jpeg": ".jpg",
    "image/webp": ".webp",
}
BACKGROUND_EXTENSIONS: Mapping[str, str] = {
    ".png": "image/png",
    ".jpg": "image/jpeg",
    ".webp": "image/webp",
}
BACKGROUND_ID_RE = re.compile(r"^[0-9a-f]{16}\.(?:png|jpg|webp)$")

#: ``launcher.default.yml`` ships the same keys under ``plugins.baseui``.
PLUGIN = PluginMeta(
    id="baseui",
    name="基础 UI",
    version="0.8.1",
    description="内置启动页工作台：视图宿主、品牌外观、背景导入与插件设置面板",
    author="Lanyora",
    icon="layout",
    requires_launcher=">=0.1.0",
    provides=("webui",),
    inject=(
        "http",
        "themes",
    ),
    priority=0,
)


class BrandConfig(BaseModel):
    """Shell brand identity rendered by the client (baseui 0.7.0).

    Contract: ``docs/ctx-contracts.md`` §5.2. The client renders exactly these
    four values (sidebar name / version label / mark image + favicon /
    ``document.title`` template); ``mark`` must be a same-origin URL.
    """

    model_config = ConfigDict(extra="forbid")

    name: str = Field(
        default="Trellis",
        title="品牌名",
        description="侧栏与窗口标题显示的名称",
    )
    version_label: str | None = Field(
        default=None,
        title="版本文案",
        description="侧栏品牌名后的文案；null 时自动用 v<启动页版本>",
    )
    mark: str | None = Field(
        default=None,
        title="品牌图标",
        description="同源图片路径（同时用作 favicon）；null 时用内置图标与 favicon",
    )
    title_template: str = Field(
        default="{view} · {name}",
        title="窗口标题模板",
        description="{view} 为当前视图标题，{name} 为品牌名",
    )


class BackgroundConfig(BaseModel):
    """User background preferences (baseui 0.7.0, T09).

    ``image`` references one imported file (``/api/baseui/backgrounds/<id>``);
    ``None`` means "use the active theme's background, or none". Opacity / blur
    apply to whichever background is in effect and are rendered as client-side
    CSS variables; the theme itself owns ``--trellis-bg-image`` unless overridden.
    """

    model_config = ConfigDict(extra="forbid")

    image: str | None = Field(
        default=None,
        title="背景图片",
        description="已导入图片的 id；null 时跟随当前主题",
        pattern=BACKGROUND_ID_RE.pattern,
    )
    opacity: float = Field(
        default=0.35,
        title="背景不透明度",
        description="0（完全隐藏）到 1（完全不透明）",
        ge=0.0,
        le=1.0,
    )
    blur: int = Field(
        default=0,
        title="背景模糊",
        description="像素半径，0–40",
        ge=0,
        le=40,
    )
    position: Literal["center", "top", "bottom"] = Field(
        default="center",
        title="背景位置",
        description="center / top / bottom",
    )


#: baseui ≤0.7 kept its own ``theme`` / ``mode`` config. Since baseui 0.8.0 the
#: theme choice is owned by ``ctx.themes`` (``plugins.core.themes``) only; the
#: legacy keys are still accepted so an existing ``launcher.local.yml`` keeps
#: booting, but their values are ignored (one warning per load).
_LEGACY_THEME_KEYS: tuple[str, ...] = ("theme", "mode")


class Config(BaseModel):
    """基础 UI 偏好：品牌、背景与显示密度（主题归 ``core.themes``）。"""

    model_config = ConfigDict(extra="forbid")

    brand: BrandConfig = Field(
        default_factory=BrandConfig,
        title="品牌",
        description="名称、版本文案、图标与窗口标题模板",
    )
    background: BackgroundConfig = Field(
        default_factory=BackgroundConfig,
        title="背景",
        description="背景图片、不透明度、模糊与位置",
    )
    # Additional UI preferences, all defaulted so an existing config keeps working.
    density: Literal["comfortable", "compact"] = Field(
        default="comfortable",
        title="显示密度",
        description="comfortable（舒适）或 compact（紧凑）",
    )
    show_system: bool = Field(
        default=True,
        title="显示系统视图",
        description="关闭后侧栏不再出现「系统」视图（集成包自带视图时可关闭）",
    )
    show_widgets: bool = Field(
        default=True,
        title="显示插件小组件",
        description="关闭后工作站槽位中的第三方 widget 不再渲染",
    )
    grid_columns: int = Field(
        default=0,
        title="网格列数",
        description="0 表示按可用宽度自动排列",
        ge=0,
        le=12,
    )

    @model_validator(mode="before")
    @classmethod
    def _drop_legacy_theme_keys(cls, data: Any) -> Any:
        """Accept (and ignore) the baseui ≤0.7 ``theme`` / ``mode`` keys."""
        if not isinstance(data, Mapping):
            return data
        dropped = [key for key in _LEGACY_THEME_KEYS if key in data]
        if not dropped:
            return data
        cleaned = {key: value for key, value in data.items() if key not in _LEGACY_THEME_KEYS}
        logger.warning(
            "baseui: 忽略已废弃的配置键 %s —— 主题与明暗模式统一由 core.themes 管理",
            ", ".join(f"plugins.baseui.{key}" for key in dropped),
        )
        return cleaned


def _safe_dispose(disposer: Disposer) -> None:
    try:
        disposer()
    except Exception:
        logger.exception("baseui: route disposal failed")


def _background_prefs(background: BackgroundConfig) -> dict[str, Any]:
    """The shape the client renders from the bootstrap ``prefs.background``."""
    image = background.image
    return {
        "url": f"{BACKGROUND_PREFIX}{image}" if image else None,
        "opacity": background.opacity,
        "blur": background.blur,
        "position": background.position,
    }


class BackgroundStore:
    """Content-addressed imported backgrounds with their same-origin routes.

    Contract: ``docs/http-api.md`` §8.5 / ``docs/ctx-contracts.md`` §5.3. The
    routes mount only while ``baseui`` wins ``ctx.webui`` (same lifecycle as the
    page routes), so a replacement UI never inherits them.
    """

    def __init__(self, ctx: Any, directory: Path) -> None:
        self._ctx = ctx
        self._directory = Path(directory)

    @property
    def directory(self) -> Path:
        return self._directory

    # ── storage ──────────────────────────────────────────────────────────

    def prune(self, keep: str | None = None) -> None:
        """Delete every stored file except the one ``keep`` references."""
        try:
            entries = list(self._directory.iterdir())
        except OSError:
            return
        for entry in entries:
            if entry.name == keep or not entry.is_file():
                continue
            try:
                entry.unlink()
            except OSError:  # pragma: no cover - a locked file is not fatal
                logger.debug("baseui: could not prune background %s", entry, exc_info=True)

    def _resolve(self, background_id: str) -> Path | None:
        if not isinstance(background_id, str) or not BACKGROUND_ID_RE.match(background_id):
            raise InvalidRequestError(
                "invalid background id", details={"id": background_id}
            )
        root = self._directory.resolve()
        target = (root / background_id).resolve()
        if target.parent != root or not target.is_file():
            return None
        return target

    # ── HTTP ─────────────────────────────────────────────────────────────

    def mount(self, router: Any) -> Disposer:
        disposers = [
            router.route("POST", "/api/baseui/backgrounds", self.handle_upload),
            router.route("GET", f"{BACKGROUND_PREFIX}{{background_id}}", self.handle_get),
            router.route(
                "DELETE", f"{BACKGROUND_PREFIX}{{background_id}}", self.handle_delete
            ),
        ]

        def dispose() -> None:
            for disposer in reversed(disposers):
                _safe_dispose(disposer)

        return dispose

    def handle_upload(self, request: Any) -> Any:
        body = request.json
        if not isinstance(body, Mapping):
            raise InvalidRequestError(
                "background upload body must be a JSON object", details={"field": "body"}
            )
        raw_type = body.get("content_type")
        content_type = ""
        if isinstance(raw_type, str):
            content_type = raw_type.split(";")[0].strip().lower()
        extension = BACKGROUND_CONTENT_TYPES.get(content_type)
        if extension is None:
            raise InvalidRequestError(
                "unsupported background image type",
                details={"field": "content_type", "allowed": sorted(BACKGROUND_CONTENT_TYPES)},
            )
        encoded = body.get("data")
        if not isinstance(encoded, str) or not encoded.strip():
            raise InvalidRequestError(
                "background upload needs base64 data", details={"field": "data"}
            )
        try:
            payload = base64.b64decode(encoded, validate=True)
        except (binascii.Error, ValueError) as exc:
            raise InvalidRequestError(
                "background data is not valid base64", details={"field": "data"}
            ) from exc
        if not payload:
            raise InvalidRequestError("background data is empty", details={"field": "data"})
        if len(payload) > BACKGROUND_MAX_BYTES:
            raise InvalidRequestError(
                "background image is too large",
                details={
                    "field": "data",
                    "bytes": len(payload),
                    "max_bytes": BACKGROUND_MAX_BYTES,
                },
            )
        digest = hashlib.sha256(payload).hexdigest()[:16]
        background_id = f"{digest}{extension}"
        self._directory.mkdir(parents=True, exist_ok=True)
        target = self._directory / background_id
        if not target.is_file():
            temporary = self._directory / f".{background_id}.tmp"
            temporary.write_bytes(payload)
            os.replace(temporary, target)
        return json_response(
            {
                "id": background_id,
                "url": f"{BACKGROUND_PREFIX}{background_id}",
                "bytes": len(payload),
                "content_type": content_type,
            },
            201,
        )

    def handle_get(self, request: Any) -> Any:
        background_id = request.path_params.get("background_id", "")
        path = self._resolve(background_id)
        if path is None:
            return error_response(
                "not_found", f"background {background_id!r} not found", 404
            )
        try:
            data = path.read_bytes()
        except OSError:  # pragma: no cover - raced with a delete
            return error_response(
                "not_found", f"background {background_id!r} not found", 404
            )
        return bytes_response(
            data,
            BACKGROUND_EXTENSIONS.get(path.suffix.lower(), "application/octet-stream"),
            headers={"Cache-Control": "public, max-age=31536000, immutable"},
        )

    def handle_delete(self, request: Any) -> Any:
        background_id = request.path_params.get("background_id", "")
        path = self._resolve(background_id)
        deleted = False
        if path is not None:
            try:
                path.unlink()
                deleted = True
            except OSError:  # pragma: no cover - a locked file is not fatal
                logger.debug("baseui: could not delete background %s", path, exc_info=True)
        return json_response({"id": background_id, "deleted": deleted})


class _MountController:
    """Keeps ``baseui``'s routes mounted exactly while it wins ``webui``."""

    def __init__(
        self,
        ctx: Any,
        host: DefaultWebUIHost,
        router: Any,
        *,
        extra: Callable[[Any], Disposer] | None = None,
    ) -> None:
        self._ctx = ctx
        self._host = host
        self._router = router
        # Product-specific route set that shares the page routes' lifecycle
        # (baseui 0.7.0: imported backgrounds under /api/baseui/backgrounds/…).
        self._extra = extra
        self._lock = threading.RLock()
        self._mounted: tuple[Disposer, ...] | None = None
        self._closed = False

    # ── election ─────────────────────────────────────────────────────────

    def winner(self) -> str | None:
        record_of = getattr(self._ctx, "service_record", None)
        if not callable(record_of):
            return None
        try:
            record = record_of("webui")
        except Exception:
            return None
        winner = getattr(record, "winner", None)
        return winner if isinstance(winner, str) else None

    def on_elect(self, record: Any) -> None:
        if getattr(record, "key", None) != "webui":
            return
        try:
            self.sync()
        except Exception:
            logger.exception("baseui: webui election handling failed")

    def sync(self) -> None:
        with self._lock:
            if self._closed:
                return
            mounted = self._mounted is not None
        if self.winner() == self._host.plugin_id:
            if not mounted:
                self._mount()
        elif mounted:
            self._unmount()

    # ── mounting ─────────────────────────────────────────────────────────

    def _mount(self) -> None:
        with self._lock:
            if self._mounted is not None or self._closed:
                return
        disposers: list[Disposer] = []
        try:
            disposers.append(self._host.mount(self._router))
            if self._extra is not None:
                disposers.append(self._extra(self._router))
        except Exception as exc:
            for disposer in reversed(disposers):
                _safe_dispose(disposer)
            logger.exception("baseui: mounting the UI routes failed")
            add = getattr(self._ctx, "add_diagnostic", None)
            if callable(add):
                add(
                    PLUGIN.id,
                    "webui_mount_failed",
                    f"baseui could not mount its routes: {type(exc).__name__}: {exc}",
                    level="error",
                    details={"plugin_id": PLUGIN.id},
                )
            return
        with self._lock:
            if self._mounted is None and not self._closed:
                self._mounted = tuple(disposers)
                return
        for disposer in reversed(disposers):
            _safe_dispose(disposer)

    def _unmount(self) -> None:
        with self._lock:
            mounted, self._mounted = self._mounted, None
        for disposer in reversed(mounted or ()):
            _safe_dispose(disposer)

    # ── lifecycle ────────────────────────────────────────────────────────

    def close(self) -> None:
        with self._lock:
            self._closed = True
        self._unmount()
        try:
            self._host.close()
        except Exception:
            logger.debug("baseui: host close failed", exc_info=True)


def apply(ctx: Any, config: Config | Mapping[str, Any] | None = None) -> None:
    """Mount the built-in UI and register ``ctx.webui``."""
    resolved = config if isinstance(config, Config) else Config(**(config or {}))
    http = ctx.require("http")
    router = http.router_for(PLUGIN.id)
    # Imported backgrounds (baseui 0.7.0): one content-addressed file each under
    # <home>/plugin-data/baseui/backgrounds/. The startup prune drops files the
    # current config no longer references (failed imports, replaced images).
    store = BackgroundStore(ctx, Path(ctx.plugin_data_dir()) / "backgrounds")
    store.prune(resolved.background.image)
    host = DefaultWebUIHost(
        ctx,
        plugin_id=PLUGIN.id,
        name=PLUGIN.name,
        # Deliberately *not* PLUGIN.version: the documented bootstrap `version`
        # field (http-api.md §3.1) is the launcher build the page talks to, not
        # the UI bundle version (that one lives in /api/plugins records only).
        config=resolved,
        web_root=_baseui_web_root(),
        prefs={"background": _background_prefs(resolved.background)},
    )
    # Brand identity is registered through the same surface an integration
    # package uses, so a replacement brand stacks on top and falls back on
    # dispose (ctx-contracts.md §5.2).
    ctx.effect(lambda: host.register_branding(resolved.brand.model_dump()))
    # The built-in system view is registered exactly like an integration package
    # would register its own: owned by this plugin's effect stack, so disabling
    # baseui (or failing later in apply) removes the view with everything else.
    if resolved.show_system:
        ctx.effect(lambda: host.register_view(SYSTEM_VIEW))
    controller = _MountController(ctx, host, router, extra=store.mount)

    # Own both the teardown hook and the election subscription through the plugin
    # effect stack: one dispose() removes every registration this plugin made.
    ctx.effect(lambda: controller.close)
    ctx.on("service/elect", controller.on_elect)
    ctx.provide("webui", host, priority=PLUGIN.priority)
    # ``provide`` already elected and the listener mounted; this is idempotent and
    # covers the case where the election payload was not delivered.
    controller.sync()
