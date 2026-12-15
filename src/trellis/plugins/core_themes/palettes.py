"""Bundled theme data owned by the ``core.themes`` plugin (baseui 0.8.0).

``services/themes.py`` is a *generic* registry/renderer: it no longer carries a
palette of its own. The two shipped skins (``default``, ``yora.lastlight``) live
here, next to the plugin that registers them, so there is exactly one source of
truth for the builtin tokens. ``services/webui.py`` used to keep a second,
stale copy as a "no themes service" fallback; that duplicate is gone.

Data only: this module imports the public manifest types from
``trellis.services.themes`` and nothing else (never the service implementation
itself), so it stays importable without pulling the HTTP surface in.
"""

from __future__ import annotations

from ...services.themes import (
    DEFAULT_THEME_ID,
    LASTLIGHT_THEME_ID,
    ThemeManifest,
    ThemeMode,
)

__all__ = ["BUILTIN_THEME_IDS", "builtin_themes"]

# ── builtin skins ────────────────────────────────────────────────────────────

_DEFAULT_CSS = """
/* 暖纸：纸张纤维与柔和投影 */
body{background-attachment:fixed;}
::selection{background:var(--trellis-accent-soft);color:var(--trellis-ink);}
"""

_LASTLIGHT_CSS = """
/* 夜光：一层自左下向右上晕开的琥珀光 */
body::after{
  content:"";
  position:fixed;
  inset:0;
  pointer-events:none;
  z-index:0;
  background:
    radial-gradient(120% 90% at 12% 8%, var(--trellis-glow), transparent 62%),
    radial-gradient(80% 60% at 92% 96%, var(--trellis-accent-soft), transparent 70%);
  mix-blend-mode:screen;
}
::selection{background:var(--trellis-accent-soft);color:var(--trellis-ink);}
"""

#: Shared stacks so every skin exposes the same typographic tokens.
_FONT_SANS = (
    '"Segoe UI", "PingFang SC", "Hiragino Sans GB", "Microsoft YaHei", system-ui, sans-serif'
)
_FONT_MONO = (
    '"Cascadia Code", "JetBrains Mono", ui-monospace, SFMono-Regular, Consolas, monospace'
)


def _builtin_manifests() -> list[ThemeManifest]:
    """The bundled skins (``default`` must always exist; ``yora.lastlight`` is the extra)."""
    return [
        ThemeManifest(
            id=DEFAULT_THEME_ID,
            name="默认 · 暖纸",
            version="0.1.0",
            author="Lanyora",
            modes=[ThemeMode.LIGHT, ThemeMode.DARK],
            variables={
                "*": {
                    "--trellis-radius": "16px",
                    "--trellis-radius-sm": "8px",
                    "--trellis-radius-md": "14px",
                    "--trellis-radius-lg": "22px",
                    "--trellis-font": _FONT_SANS,
                    "--trellis-font-sans": _FONT_SANS,
                    "--trellis-font-mono": _FONT_MONO,
                    "--trellis-transition": "180ms cubic-bezier(.22,.61,.36,1)",
                },
                "light": {
                    "--trellis-color-scheme": "light",
                    "--trellis-paper": "rgba(255, 250, 242, 0.72)",
                    "--trellis-paper-raised": "#fffdf7",
                    "--trellis-paper-sunken": "#f1e7d7",
                    "--trellis-ink": "#201610",
                    "--trellis-ink-soft": "#463a2d",
                    "--trellis-muted": "#6d5f55",
                    "--trellis-line": "rgba(60, 42, 30, 0.12)",
                    "--trellis-line-strong": "rgba(60, 42, 30, 0.24)",
                    "--trellis-border": "rgba(60, 42, 30, 0.12)",
                    "--trellis-card": "rgba(255, 255, 255, 0.72)",
                    "--trellis-card-hover": "rgba(255, 255, 255, 0.92)",
                    "--trellis-gold": "#b8843b",
                    "--trellis-accent": "#c2703d",
                    "--trellis-accent-hover": "#a95c2c",
                    "--trellis-accent-soft": "rgba(194, 112, 61, 0.14)",
                    "--trellis-accent-ink": "#fff9f3",
                    "--trellis-ok": "#2f7a52",
                    "--trellis-ok-soft": "rgba(47, 122, 82, 0.12)",
                    "--trellis-warn": "#a5761a",
                    "--trellis-warn-soft": "rgba(165, 118, 26, 0.14)",
                    "--trellis-danger": "#a83422",
                    "--trellis-danger-soft": "rgba(168, 52, 34, 0.12)",
                    "--trellis-shadow": "0 18px 48px rgba(60, 42, 30, 0.12)",
                    "--trellis-shadow-strong": (
                        "0 2px 8px rgba(60, 42, 30, 0.1), "
                        "0 36px 72px -32px rgba(60, 42, 30, 0.5)"
                    ),
                    "--trellis-glow": "rgba(184, 132, 59, 0.22)",
                    "--trellis-backdrop": (
                        "radial-gradient(1100px 560px at 8% -10%, rgba(184, 132, 59, 0.16), "
                        "transparent 62%), radial-gradient(900px 520px at 96% 8%, "
                        "rgba(194, 112, 61, 0.1), transparent 60%)"
                    ),
                },
                "dark": {
                    "--trellis-color-scheme": "dark",
                    "--trellis-paper": "rgba(22, 28, 34, 0.66)",
                    "--trellis-paper-raised": "#1d242b",
                    "--trellis-paper-sunken": "#0e1216",
                    "--trellis-ink": "#f4ece1",
                    "--trellis-ink-soft": "#d9cdb9",
                    "--trellis-muted": "#a6a29b",
                    "--trellis-line": "rgba(244, 236, 225, 0.14)",
                    "--trellis-line-strong": "rgba(244, 236, 225, 0.26)",
                    "--trellis-border": "rgba(244, 236, 225, 0.14)",
                    "--trellis-card": "rgba(32, 39, 46, 0.72)",
                    "--trellis-card-hover": "rgba(43, 52, 60, 0.9)",
                    "--trellis-gold": "#e0b26a",
                    "--trellis-accent": "#f08a5d",
                    "--trellis-accent-hover": "#f6a075",
                    "--trellis-accent-soft": "rgba(240, 138, 93, 0.18)",
                    "--trellis-accent-ink": "#1a120a",
                    "--trellis-ok": "#6cc79b",
                    "--trellis-ok-soft": "rgba(108, 199, 155, 0.14)",
                    "--trellis-warn": "#e0b463",
                    "--trellis-warn-soft": "rgba(224, 180, 99, 0.16)",
                    "--trellis-danger": "#f08e78",
                    "--trellis-danger-soft": "rgba(240, 142, 120, 0.16)",
                    "--trellis-shadow": "0 22px 56px rgba(0, 0, 0, 0.46)",
                    "--trellis-shadow-strong": (
                        "0 2px 10px rgba(0, 0, 0, 0.5), "
                        "0 40px 80px -36px rgba(0, 0, 0, 0.95)"
                    ),
                    "--trellis-glow": "rgba(224, 178, 106, 0.26)",
                    "--trellis-backdrop": (
                        "radial-gradient(1100px 560px at 8% -10%, rgba(224, 178, 106, 0.12), "
                        "transparent 62%), radial-gradient(900px 520px at 96% 8%, "
                        "rgba(240, 138, 93, 0.1), transparent 60%)"
                    ),
                },
            },
            css=_DEFAULT_CSS,
        ),
        ThemeManifest(
            id=LASTLIGHT_THEME_ID,
            name="余烬 · 夜光",
            version="1.0.0",
            author="Yora",
            modes=[ThemeMode.LIGHT, ThemeMode.DARK],
            variables={
                "*": {
                    "--trellis-radius": "20px",
                    "--trellis-radius-sm": "10px",
                    "--trellis-radius-md": "16px",
                    "--trellis-radius-lg": "26px",
                    "--trellis-font": _FONT_SANS,
                    "--trellis-font-sans": _FONT_SANS,
                    "--trellis-font-mono": _FONT_MONO,
                    "--trellis-transition": "220ms cubic-bezier(.22,.61,.36,1)",
                },
                "light": {
                    "--trellis-color-scheme": "light",
                    "--trellis-paper": "rgba(255, 246, 228, 0.78)",
                    "--trellis-paper-raised": "#fffbf1",
                    "--trellis-paper-sunken": "#f3e6cd",
                    "--trellis-ink": "#1d1710",
                    "--trellis-ink-soft": "#4a3b28",
                    "--trellis-muted": "#7a6448",
                    "--trellis-line": "rgba(120, 84, 32, 0.18)",
                    "--trellis-line-strong": "rgba(120, 84, 32, 0.32)",
                    "--trellis-border": "rgba(120, 84, 32, 0.18)",
                    "--trellis-card": "rgba(255, 251, 241, 0.8)",
                    "--trellis-card-hover": "rgba(255, 253, 246, 0.95)",
                    "--trellis-gold": "#c58a2c",
                    "--trellis-accent": "#c9762a",
                    "--trellis-accent-hover": "#b06320",
                    "--trellis-accent-soft": "rgba(201, 118, 42, 0.16)",
                    "--trellis-accent-ink": "#fffaf0",
                    "--trellis-ok": "#3c7a4a",
                    "--trellis-ok-soft": "rgba(60, 122, 74, 0.12)",
                    "--trellis-warn": "#a5761a",
                    "--trellis-warn-soft": "rgba(165, 118, 26, 0.16)",
                    "--trellis-danger": "#a83422",
                    "--trellis-danger-soft": "rgba(168, 52, 34, 0.14)",
                    "--trellis-shadow": "0 20px 52px rgba(120, 84, 32, 0.16)",
                    "--trellis-shadow-strong": (
                        "0 2px 8px rgba(120, 84, 32, 0.12), "
                        "0 38px 76px -34px rgba(120, 84, 32, 0.55)"
                    ),
                    "--trellis-glow": "rgba(230, 170, 80, 0.35)",
                    "--trellis-backdrop": (
                        "radial-gradient(1200px 620px at 10% -12%, rgba(230, 170, 80, 0.28), "
                        "transparent 60%), radial-gradient(900px 520px at 100% 10%, "
                        "rgba(201, 118, 42, 0.14), transparent 65%)"
                    ),
                },
                "dark": {
                    "--trellis-color-scheme": "dark",
                    "--trellis-paper": "rgba(14, 16, 22, 0.78)",
                    "--trellis-paper-raised": "#1a1c22",
                    "--trellis-paper-sunken": "#0a0b10",
                    "--trellis-ink": "#fff2d8",
                    "--trellis-ink-soft": "#e6d3b3",
                    "--trellis-muted": "#a89a80",
                    "--trellis-line": "rgba(255, 226, 168, 0.16)",
                    "--trellis-line-strong": "rgba(255, 226, 168, 0.3)",
                    "--trellis-border": "rgba(255, 226, 168, 0.16)",
                    "--trellis-card": "rgba(26, 25, 30, 0.78)",
                    "--trellis-card-hover": "rgba(38, 35, 40, 0.9)",
                    "--trellis-gold": "#ffc46b",
                    "--trellis-accent": "#ff9d4d",
                    "--trellis-accent-hover": "#ffb46f",
                    "--trellis-accent-soft": "rgba(255, 157, 77, 0.2)",
                    "--trellis-accent-ink": "#1a1206",
                    "--trellis-ok": "#74d0a0",
                    "--trellis-ok-soft": "rgba(116, 208, 160, 0.16)",
                    "--trellis-warn": "#ffc46b",
                    "--trellis-warn-soft": "rgba(255, 196, 107, 0.18)",
                    "--trellis-danger": "#ff8a70",
                    "--trellis-danger-soft": "rgba(255, 138, 112, 0.18)",
                    "--trellis-shadow": "0 24px 60px rgba(0, 0, 0, 0.6)",
                    "--trellis-shadow-strong": (
                        "0 2px 12px rgba(0, 0, 0, 0.6), "
                        "0 44px 88px -38px rgba(0, 0, 0, 0.95)"
                    ),
                    "--trellis-glow": "rgba(255, 196, 107, 0.38)",
                    "--trellis-backdrop": (
                        "radial-gradient(1200px 640px at 10% -12%, rgba(255, 196, 107, 0.2), "
                        "transparent 60%), radial-gradient(900px 560px at 100% 8%, "
                        "rgba(255, 157, 77, 0.14), transparent 65%)"
                    ),
                },
            },
            css=_LASTLIGHT_CSS,
        ),
    ]


_BUILTIN_MANIFESTS: tuple[ThemeManifest, ...] = tuple(_builtin_manifests())

#: Ids of the bundled skins (source ``builtin`` in :class:`ThemeRecord`).
BUILTIN_THEME_IDS: frozenset[str] = frozenset(manifest.id for manifest in _BUILTIN_MANIFESTS)


def builtin_themes() -> list[ThemeManifest]:
    """Deep copies of the bundled manifests (callers may mutate freely)."""
    return [manifest.model_copy(deep=True) for manifest in _BUILTIN_MANIFESTS]
