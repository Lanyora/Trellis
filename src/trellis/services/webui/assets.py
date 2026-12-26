"""Media-type lookup for the build-less client assets.

The asset root is owned by the UI provider (``baseui`` resolves its packaged
``web`` directory) and passed to :class:`DefaultWebUIHost`; this kernel module
never guesses a default UI location.
"""

from __future__ import annotations

from pathlib import Path

from ..http import CSS_MEDIA_TYPE, HTML_MEDIA_TYPE, JS_MEDIA_TYPE

_MEDIA_TYPES: dict[str, str] = {
    ".html": HTML_MEDIA_TYPE,
    ".htm": HTML_MEDIA_TYPE,
    ".css": CSS_MEDIA_TYPE,
    ".js": JS_MEDIA_TYPE,
    ".mjs": JS_MEDIA_TYPE,
    ".json": "application/json; charset=utf-8",
    ".map": "application/json; charset=utf-8",
    ".webmanifest": "application/manifest+json; charset=utf-8",
    ".svg": "image/svg+xml",
    ".png": "image/png",
    ".ico": "image/x-icon",
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".webp": "image/webp",
    ".gif": "image/gif",
    ".woff2": "font/woff2",
    ".woff": "font/woff",
    ".ttf": "font/ttf",
    ".txt": "text/plain; charset=utf-8",
    ".md": "text/markdown; charset=utf-8",
}
_DEFAULT_MEDIA_TYPE = "application/octet-stream"
_IMAGE_MEDIA_TYPE = "image/png"


def _media_type_for(path: Path) -> str:
    return _MEDIA_TYPES.get(path.suffix.lower(), _DEFAULT_MEDIA_TYPE)
