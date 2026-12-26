"""Contribution validators: widgets, views, chrome, branding and palettes.

Part of the :mod:`trellis.services.webui` package.  Everything a plugin passes
to a ``register_*`` method is coerced here, so the host only ever stores
validated records (``docs/ctx-contracts.md`` §5.2).
"""

from __future__ import annotations

import json
import logging
import re
from collections.abc import Mapping
from typing import Any

from pydantic import BaseModel, ValidationError

from ...kernel.errors import PluginError
from ..http import HttpRequest
from .contract import _check_relative_url
from .events import DEFAULT_EVENT_WAIT

logger = logging.getLogger("trellis.services.webui")

# ── helpers ──────────────────────────────────────────────────────────────────


def _config_value(config: Any, name: str) -> Any:
    if config is None:
        return None
    value = getattr(config, name, None)
    if value is not None:
        return value
    getter = getattr(config, "get", None)
    if callable(getter):
        try:
            return getter(name)
        except Exception:
            return None
    return None


def _coerce_model(model: type[BaseModel], value: Any, *, field: str) -> Any:
    """Validate ``value`` against ``model``, surfacing failures as ``PluginError``."""
    try:
        if isinstance(value, model):
            return value
        if isinstance(value, BaseModel):
            return model.model_validate(value.model_dump(mode="python"))
        if isinstance(value, Mapping):
            return model.model_validate(dict(value))
        return model.model_validate(value)
    except ValidationError as exc:
        raise PluginError(
            f"invalid {field} definition: {exc}",
            details={"field": field, "errors": exc.errors(include_url=False)},
        ) from exc
    except Exception as exc:
        raise PluginError(
            f"invalid {field} definition: {type(exc).__name__}: {exc}",
            details={"field": field},
        ) from exc


_UI_ID_RE = re.compile(r"^[A-Za-z0-9._:-]{1,128}$")

#: View-level palette (baseui 0.8.0, T10). A view may borrow a registered theme's
#: tokens and/or ship inline ``--trellis-*`` overrides; the shell paints them on
#: ``#shell-main`` (``scope="main"``, the default) or on ``:root``
#: (``scope="page"``). Values end up inside a CSS declaration block, so block
#: delimiters and line breaks are refused here (``ctx-contracts.md`` §5.2).
_VIEW_SCOPES = ("main", "page")
_PALETTE_SEGMENTS = ("*", "light", "dark")
_PALETTE_NAME_RE = re.compile(r"^--[A-Za-z0-9_-]{1,64}$")
_PALETTE_MAX_VARS = 64
_PALETTE_VALUE_MAX = 200
_PALETTE_FORBIDDEN = ("{", "}", "<", ">", ";", "\\", "\n", "\r")
#: Same shape as ``ctx.themes`` ids (``services/themes.py``); a theme reference
#: that does not exist is not an error — the client falls back to the base theme.
_THEME_REF_RE = re.compile(r"^[a-z0-9][a-z0-9._-]{0,127}$")

#: Brand limits (baseui 0.7.0). A brand string is UI copy, never markup: control
#: characters and multi-line values are refused so nothing can break the sidebar
#: or the window title.
_BRAND_NAME_MAX = 80
_BRAND_VERSION_MAX = 40
_BRAND_TITLE_MAX = 120
_DEFAULT_TITLE_TEMPLATE = "{view} · {name}"


def _brand_text(value: Any, *, field: str, limit: int) -> str:
    """Trim one brand string and reject control characters / oversize values."""
    if not isinstance(value, str):
        raise PluginError(f"branding {field} must be a string", details={"field": field})
    text = value.strip()
    if any(ord(char) < 0x20 or ord(char) == 0x7F for char in text):
        raise PluginError(
            f"branding {field} must not contain control characters",
            details={"field": field},
        )
    if len(text) > limit:
        raise PluginError(
            f"branding {field} must be at most {limit} characters",
            details={"field": field, "length": len(text), "limit": limit},
        )
    return text


def _coerce_branding(value: Mapping[str, Any]) -> dict[str, Any]:
    """Validate one ``register_branding()`` registration (``ctx-contracts.md`` §5.2)."""
    if not isinstance(value, Mapping):
        raise PluginError("branding registration requires a mapping")
    spec = dict(value)
    raw_name = spec.get("name")
    if raw_name is None:
        raise PluginError(
            "branding registration requires a non-empty name", details={"field": "name"}
        )
    name = _brand_text(raw_name, field="name", limit=_BRAND_NAME_MAX)
    if not name:
        raise PluginError(
            "branding registration requires a non-empty name", details={"field": "name"}
        )
    raw_version = spec.get("version_label")
    version_label = (
        None
        if raw_version is None
        else _brand_text(raw_version, field="version_label", limit=_BRAND_VERSION_MAX) or None
    )
    raw_mark = spec.get("mark")
    if raw_mark is not None and not isinstance(raw_mark, str):
        raise PluginError("branding mark must be a string", details={"field": "mark"})
    try:
        mark = _check_relative_url(raw_mark, field="mark")
    except ValueError as exc:
        raise PluginError(f"invalid branding mark: {exc}", details={"field": "mark"}) from exc
    raw_template = spec.get("title_template")
    if raw_template is None:
        template = _DEFAULT_TITLE_TEMPLATE
    else:
        template = (
            _brand_text(raw_template, field="title_template", limit=_BRAND_TITLE_MAX)
            or _DEFAULT_TITLE_TEMPLATE
        )
    return {
        "name": name,
        "version_label": version_label,
        "mark": mark,
        "title_template": template,
    }


def _coerce_palette(value: Any) -> dict[str, dict[str, str]]:
    """Validate one view palette (``ctx-contracts.md`` §5.2, baseui 0.8.0)."""
    if not isinstance(value, Mapping):
        raise PluginError(
            "view palette must be a mapping of segment -> declarations",
            details={"field": "palette"},
        )
    cleaned: dict[str, dict[str, str]] = {}
    total = 0
    for segment, declarations in value.items():
        if segment not in _PALETTE_SEGMENTS:
            raise PluginError(
                f"view palette segment {segment!r} must be one of {list(_PALETTE_SEGMENTS)}",
                details={"field": "palette", "allowed": list(_PALETTE_SEGMENTS)},
            )
        if not isinstance(declarations, Mapping):
            raise PluginError(
                f"view palette[{segment!r}] must map custom properties to strings",
                details={"field": "palette", "segment": segment},
            )
        bucket: dict[str, str] = {}
        for name, raw in declarations.items():
            if not isinstance(name, str) or not _PALETTE_NAME_RE.match(name):
                raise PluginError(
                    "view palette property names must look like '--trellis-accent'",
                    details={"field": "palette", "name": name},
                )
            if not isinstance(raw, str):
                raise PluginError(
                    f"view palette[{segment!r}][{name!r}] must be a string",
                    details={"field": "palette", "name": name},
                )
            text = " ".join(raw.split())
            if not text:
                raise PluginError(
                    f"view palette[{segment!r}][{name!r}] must not be empty",
                    details={"field": "palette", "name": name},
                )
            if len(text) > _PALETTE_VALUE_MAX:
                raise PluginError(
                    f"view palette[{segment!r}][{name!r}] must be at most "
                    f"{_PALETTE_VALUE_MAX} characters",
                    details={"field": "palette", "name": name, "limit": _PALETTE_VALUE_MAX},
                )
            if any(char in text for char in _PALETTE_FORBIDDEN) or "/*" in text:
                raise PluginError(
                    f"view palette[{segment!r}][{name!r}] contains CSS block delimiters "
                    "or line breaks",
                    details={"field": "palette", "name": name},
                )
            bucket[name] = text
            total += 1
        if bucket:
            cleaned[segment] = bucket
    if total > _PALETTE_MAX_VARS:
        raise PluginError(
            f"view palette may declare at most {_PALETTE_MAX_VARS} properties",
            details={"field": "palette", "count": total, "limit": _PALETTE_MAX_VARS},
        )
    return cleaned


def _coerce_view_palette(spec: Mapping[str, Any]) -> dict[str, Any]:
    """The optional ``theme`` / ``palette`` / ``scope`` triple of a view."""
    raw_theme = spec.get("theme")
    theme: str | None = None
    if raw_theme not in (None, ""):
        if not isinstance(raw_theme, str) or not _THEME_REF_RE.match(raw_theme.strip()):
            raise PluginError(
                "view theme must be a registered theme id (e.g. 'default', 'yora.lastlight')",
                details={"field": "theme", "theme": raw_theme},
            )
        theme = raw_theme.strip()
    raw_palette = spec.get("palette")
    palette = _coerce_palette(raw_palette) if raw_palette is not None else None
    raw_scope = spec.get("scope")
    if raw_scope is None:
        scope = "main"
    elif raw_scope not in _VIEW_SCOPES:
        raise PluginError(
            f"view scope must be one of {list(_VIEW_SCOPES)}",
            details={"field": "scope", "allowed": list(_VIEW_SCOPES), "scope": raw_scope},
        )
    else:
        scope = raw_scope
    return {"theme": theme, "palette": palette or None, "scope": scope}


def _coerce_contribution(
    value: Mapping[str, Any], *, field: str, view_layer: bool = False
) -> dict[str, Any]:
    """Validate one frontend contribution / settings-section registration."""
    if not isinstance(value, Mapping):
        raise PluginError(f"{field} registration requires a mapping")
    spec = dict(value)
    identifier = str(spec.get("id") or "").strip()
    if not _UI_ID_RE.match(identifier):
        raise PluginError(
            f"{field} registration requires an id of [A-Za-z0-9._:-]{{1,128}}",
            details={"id": identifier},
        )
    module = str(spec.get("es_module") or "").strip()
    if not module.startswith("/"):
        raise PluginError(
            f"{field} {identifier!r} needs a same-origin es_module starting with '/'",
            details={"id": identifier, "es_module": module},
        )
    order = spec.get("order", 0)
    try:
        numeric = float(order)
    except (TypeError, ValueError):
        numeric = 0.0
    if numeric != numeric:  # NaN
        numeric = 0.0
    icon = spec.get("icon")
    definition = {
        "id": identifier,
        "title": str(spec.get("title") or identifier),
        "order": int(numeric),
        "nav": bool(spec.get("nav", False)),
        "icon": str(icon) if isinstance(icon, str) and icon else None,
        "es_module": module,
    }
    if view_layer:
        # Only views carry a palette; settings sections stay palette-free.
        definition.update(_coerce_view_palette(spec))
    return definition


def _safe_json_text(payload: Mapping[str, Any]) -> str:
    """Serialize ``payload`` so it can never terminate the host ``<script>``."""
    text = json.dumps(payload, ensure_ascii=False, separators=(",", ":"))
    return (
        text.replace("<", "\\u003c")
        .replace(">", "\\u003e")
        .replace("&", "\\u0026")
        .replace("\u2028", "\\u2028")
        .replace("\u2029", "\\u2029")
    )


def _event_cursor(request: HttpRequest) -> int | None:
    raw = request.header("Last-Event-ID") or request.query_one("after")
    if raw is None or not str(raw).strip():
        return None
    try:
        return max(0, int(str(raw).strip()))
    except (TypeError, ValueError):
        return None


def _event_wait(request: HttpRequest, ceiling: float) -> float:
    raw = request.query_one("wait")
    timeout = DEFAULT_EVENT_WAIT
    if raw is not None and str(raw).strip():
        try:
            timeout = float(str(raw).strip())
        except (TypeError, ValueError):
            timeout = DEFAULT_EVENT_WAIT
    return max(0.0, min(float(ceiling), timeout))
