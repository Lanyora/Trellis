/* Application shell entry point (baseui 0.8.0 / UI_API = 1).
 *
 * The shell owns exactly this and nothing more:
 *   1. boot payload (theme/mode/density/capabilities/token) and shell chrome;
 *   2. the seat table: `declare()` every seat, then project nav from views;
 *   3. the contribution loader (`js/contrib.js`) — the contribution list itself
 *      comes from the bootstrap payload (`contributions`): baseui 0.7.0 registers
 *      its built-in `system` view server-side, so this file references **no**
 *      contribution at all;
 *   4. view activation with a per-mount error boundary, hash deep links
 *      (`#/view/<id>`) and the startup audit (INV-7);
 *   5. the YoraH-style shell: a collapsible left sidebar (expanded / collapsed /
 *      hidden), the content header (title + search + actions) and the independent
 *      settings window (`js/settings-window.js`), whose 7 section bodies are
 *      filled by that module from the documented HTTP API.
 *
 * Hard rule: no `ItemsController`/`Items` import lives in this file any more —
 * the launch-item workspace is the `items` contribution. Adding a page means
 * registering a contribution; it never means editing the shell.
 */

import { BOOT, applyBootMeta, capabilities, density, hasCapability } from "./boot.js";
import { api, explainError, request } from "./api.js";
import { clear, debounce, el, qs, readStore, toast, writeStore } from "./ui.js";
import { WidgetController } from "./widgets.js";
import { createSettingsWindow } from "./settings-window.js";
import { startEventStream } from "./events.js";
import { SEATS, SeatRegistry, UI_API, createUiFacade } from "./contract.js";
import { loadContributions, sameOriginUrl, teardownContributions } from "./contrib.js";
import { createViewPalette, normalizeViewPalette } from "./palette.js";

const SHELL_HOST = Object.freeze({ id: "baseui", version: BOOT.version });

// Shell-owned inline icons for the nav seat (no .svg files, no external icons).
const NAV_ICONS = Object.freeze({
  grid: '<svg viewBox="0 0 16 16" width="16" height="16" fill="none" stroke="currentColor" stroke-width="1.4"><rect x="2" y="2" width="5" height="5" rx="1"/><rect x="9" y="2" width="5" height="5" rx="1"/><rect x="2" y="9" width="5" height="5" rx="1"/><rect x="9" y="9" width="5" height="5" rx="1"/></svg>',
  monitor:
    '<svg viewBox="0 0 16 16" width="16" height="16" fill="none" stroke="currentColor" stroke-width="1.4"><rect x="1.5" y="2.5" width="13" height="9" rx="1.5"/><path d="M5 14h6M8 11.5V14"/></svg>',
});
const DEFAULT_NAV_ICON =
  '<svg viewBox="0 0 16 16" width="16" height="16" fill="none" stroke="currentColor" stroke-width="1.4"><path d="M3 8h10M8 3v10"/></svg>';

// Settings window sections (baseui 0.4.0). The section list stays a shell
// constant; `js/settings-window.js` maps every id to its real body.
const SETTINGS_SECTIONS = Object.freeze([
  Object.freeze({ id: "appearance", title: "外观", icon: "appearance" }),
  Object.freeze({ id: "plugins", title: "插件与版本", icon: "plugins" }),
  Object.freeze({ id: "panels", title: "面板", icon: "panels" }),
  Object.freeze({ id: "system", title: "系统", icon: "system" }),
]);

const SIDEBAR_STATES = Object.freeze(["expanded", "collapsed", "hidden"]);

// Sidebar geometry + preference keys (baseui 0.5.0). `expanded` is the only
// state with a user width; collapsed/hidden stay fixed shell states.
const SIDEBAR_MIN = 220;
const SIDEBAR_MAX = 460;
const SIDEBAR_WIDTH_DEFAULT = 264;
const SIDEBAR_KEY_STEP = 8;
const SIDEBAR_DRAG_THRESHOLD = 4; // px the pointer must travel before a drag starts
const SIDEBAR_MAX_VIEWPORT_RATIO = 0.45;
const SIDEBAR_STORE_KEY = "trellis.shell.sidebar";
const SIDEBAR_WIDTH_STORE_KEY = "trellis.shell.sidebar-width";
const NARROW_QUERY = "(max-width: 620px)";

// ── shell state ─────────────────────────────────────────────────────────────

const shell = {
  registry: null,
  /** @type {ReturnType<typeof createUiFacade>|null} */
  ui: null,
  activeViewId: null,
  activeCleanup: null,
  widgets: null,
  settings: null,
  /** Section list for the settings window (base + integration package). */
  settingsSections: SETTINGS_SECTIONS,
  /** Preloaded ES modules for integration-package settings sections. */
  sectionModules: new Map(),
  /** Preloaded shell-chrome behaviour modules (e.g. the header search field). */
  chromeModules: new Map(),
  chromeCleanup: null,
  /** @type {Map<string, {theme: string|null, palette: object|null, scope: string}>} */
  viewPalettes: new Map(),
  /** View-level palette controller (`js/palette.js`, baseui 0.8.0). */
  palette: null,
  search: null,
  stopEvents: null,
  healthTimer: 0,
  sidebar: "expanded",
  sidebarWidth: SIDEBAR_WIDTH_DEFAULT,
  narrow: false,
  ready: false,
};

const mainEl = () => qs("#shell-main");
const auditEl = () => qs("#shell-audit");

// ── chrome helpers ──────────────────────────────────────────────────────────

function setConnection(status) {
  const dot = qs("#conn-dot");
  const label = qs("#conn-state");
  if (!dot || !label) return;
  const tone = status === "live" ? "ok" : status === "offline" ? "danger" : "warn";
  dot.dataset.tone = tone;
  // Human words only: the implementation detail (SSE/polling) stays in docs/.
  label.textContent =
    status === "live" ? "已连接" : status === "offline" ? "连接中断" : "连接中…";
}

function reloadThemeStylesheet() {
  const link = qs("#theme-stylesheet");
  if (!link) return;
  const url = new URL("/api/theme.css", window.location.origin);
  url.searchParams.set("v", String(Date.now()));
  link.href = url.href;
}

// ── brand (baseui 0.7.0) ────────────────────────────────────────────────────
//
// The host registers the brand (`register_branding()` → bootstrap `branding`);
// the shell renders exactly those four values and never invents a product name.
// The fallback matches the values baked into index.html, so a host that does not
// register anything keeps the documented pre-branding behaviour.

const BRAND_FALLBACK = Object.freeze({
  name: "Trellis",
  mark: null,
  title_template: "{view} · {name}",
});

function brandSpec() {
  const raw = BOOT.branding && typeof BOOT.branding === "object" ? BOOT.branding : {};
  const text = (value) => (typeof value === "string" ? value.trim() : "");
  const name = text(raw.name) || BRAND_FALLBACK.name;
  return Object.freeze({
    name,
    versionLabel: text(raw.version_label) || `v${BOOT.version}`,
    mark: text(raw.mark) || null,
    template: text(raw.title_template) || BRAND_FALLBACK.title_template,
  });
}

const BRAND = brandSpec();

/** Render the window title from the registered template ({view} / {name}). */
function brandTitle(viewTitle) {
  return BRAND.template
    .replace(/\{view\}/g, String(viewTitle || "启动页"))
    .replace(/\{name\}/g, BRAND.name);
}

function applyBranding() {
  const nameNode = qs("#brand-name");
  if (nameNode) nameNode.textContent = BRAND.name;
  const versionNode = qs("#brand-version");
  if (versionNode) versionNode.textContent = BRAND.versionLabel;

  const markNode = qs("#brand-mark");
  if (markNode && BRAND.mark) {
    // Keep the built-in glyph as the fallback if the registered image 404s:
    // a broken brand asset must never leave the sidebar with a hole.
    const fallback = markNode.firstElementChild;
    const image = el("img", { attrs: { src: BRAND.mark, alt: "" } });
    image.addEventListener(
      "error",
      () => {
        console.warn("[trellis] brand mark failed to load", BRAND.mark);
        if (fallback) markNode.replaceChildren(fallback);
        markNode.dataset.customMark = "false";
      },
      { once: true },
    );
    markNode.replaceChildren(image);
    markNode.dataset.customMark = "true";
  }

  const icon = document.querySelector('link[rel="icon"]');
  if (icon && BRAND.mark) {
    icon.href = BRAND.mark;
    // Let the browser sniff the type: a registered mark may be png/svg/ico.
    icon.removeAttribute("type");
  }
  document.title = brandTitle("启动页");
}

// ── background (baseui 0.7.0) ───────────────────────────────────────────────
//
// The theme owns `--trellis-bg-image` (rendered by /api/theme.css); the bootstrap
// `prefs.background` adds the user override URL plus opacity / blur / position.
// The shell only writes CSS variables on <html>; the fixed .bg-layer paints them
// (one layer below #app, above the theme backdrop — see css/base.css).

const BACKGROUND_DEFAULT = Object.freeze({
  url: null,
  opacity: 0.35,
  blur: 0,
  position: "center",
});
const BACKGROUND_POSITIONS = Object.freeze(["center", "top", "bottom"]);

function backgroundSpec(raw) {
  const source = raw && typeof raw === "object" ? raw : {};
  const clamp = (value, min, max, fallback) => {
    const numeric = Number(value);
    if (!Number.isFinite(numeric)) return fallback;
    return Math.min(max, Math.max(min, numeric));
  };
  const url = typeof source.url === "string" && source.url.trim() ? source.url.trim() : null;
  return Object.freeze({
    url,
    opacity: clamp(source.opacity, 0, 1, BACKGROUND_DEFAULT.opacity),
    blur: clamp(source.blur, 0, 40, BACKGROUND_DEFAULT.blur),
    position: BACKGROUND_POSITIONS.includes(source.position)
      ? source.position
      : BACKGROUND_DEFAULT.position,
  });
}

let currentBackground = backgroundSpec(BOOT.prefs?.background);

/** Paint the background tokens (called on boot and by the appearance section). */
function applyBackground(background = currentBackground) {
  currentBackground = backgroundSpec(background);
  const style = document.documentElement.style;
  style.setProperty("--trellis-bg-opacity", String(currentBackground.opacity));
  style.setProperty("--trellis-bg-blur", `${currentBackground.blur}px`);
  style.setProperty("--trellis-bg-position", currentBackground.position);
  if (currentBackground.url) {
    style.setProperty("--trellis-bg-image", `url("${currentBackground.url}")`);
  } else {
    // No user override: the theme stylesheet (or `none`) decides the image.
    style.removeProperty("--trellis-bg-image");
  }
}

function applyThemeMeta(themeId, mode) {
  if (mode) document.documentElement.dataset.mode = String(mode);
  if (themeId) document.documentElement.dataset.theme = String(themeId);
}

// ── view-level palette (baseui 0.8.0) ──────────────────────────────────────
//
// A view contribution may carry `theme` / `palette` / `scope` on its bootstrap
// entry (`register_view`). The shell paints those tokens into a <style> slot
// scoped to #shell-main (default) or :root, and returns to the base theme for
// views without a palette. See `js/palette.js` for the cache contract.

function currentModePreference() {
  return document.documentElement.dataset.mode || BOOT.mode || "auto";
}

function viewPaletteFor(viewId) {
  const id = typeof viewId === "string" ? viewId.trim() : "";
  return id ? shell.viewPalettes.get(id) || null : null;
}

function applyViewPalette(viewId) {
  if (!shell.palette) return Promise.resolve();
  return shell.palette.apply(viewPaletteFor(viewId), currentModePreference());
}

function prefetchViewPalette(viewId) {
  shell.palette?.prefetch(viewPaletteFor(viewId), currentModePreference());
}

function clearViewPalette() {
  if (!shell.palette) return Promise.resolve();
  return shell.palette.apply(null, currentModePreference());
}

function reapplyViewPalette() {
  return applyViewPalette(shell.activeViewId).catch((error) =>
    console.warn("[trellis] view palette repaint failed", error),
  );
}

/** Re-apply <html data-*> + the base stylesheet + every view palette. */
function refreshTheme(themeId, mode) {
  applyThemeMeta(themeId, mode);
  reloadThemeStylesheet();
  shell.palette?.invalidate();
  return reapplyViewPalette();
}

/** U0-b: hide what the host does not declare instead of assuming it exists. */
function applyCapabilities() {
  if (!hasCapability("search")) {
    qs("#search-form")?.setAttribute("hidden", "");
    qs("#search-kbd-hint")?.setAttribute("hidden", "");
    qs("#sidebar-search")?.setAttribute("hidden", "");
  }
  if (!hasCapability("settings")) {
    qs("#settings-btn")?.setAttribute("hidden", "");
    qs("#content-settings")?.setAttribute("hidden", "");
  }
}

function focusPrimary() {
  if (hasCapability("search")) {
    const input = qs("#search-input");
    input?.focus?.();
    input?.select?.();
    return;
  }
  // No search capability: the shortcut still moves focus into the page.
  qs("#shell-main")?.focus?.();
}

/** Single settings entry point for every trigger (gated by the host capability). */
function openSettings(sectionId) {
  if (!hasCapability("settings")) return false;
  return Boolean(shell.settings?.open(sectionId));
}

// ── sidebar (expanded --sidebar-w / collapsed 64 / hidden 0) ───────────────
//
// Three shell states stay fixed (expanded uses the user width, collapsed 64px,
// hidden 0); only `expanded` is draggable and resizable. The width lives in two
// CSS variables (base.css): JS writes `--sidebar-w` as an inline style on #app,
// and `.app[data-sidebar="expanded"]` maps it to `--shell-sidebar-w`. The
// collapsed/hidden rules keep writing 64/0 directly, so an inline width can
// never break them.

const narrowMedia =
  typeof window.matchMedia === "function" ? window.matchMedia(NARROW_QUERY) : null;

const drag = {
  pointerId: null,
  startX: 0,
  startWidth: SIDEBAR_WIDTH_DEFAULT,
  active: false,
};

/** Stored preference: a finite number clamped to 220–460 (no viewport clamp).
 *  Anything else (missing, null, boolean, object, non-numeric string) falls back
 *  to the 264px default, so injected dirty values can never break the layout. */
function sanitizeStoredWidth(value) {
  let width;
  if (typeof value === "number") width = value;
  else if (typeof value === "string" && value.trim() !== "") width = Number(value);
  else return SIDEBAR_WIDTH_DEFAULT;
  if (!Number.isFinite(width)) return SIDEBAR_WIDTH_DEFAULT;
  return Math.min(SIDEBAR_MAX, Math.max(SIDEBAR_MIN, Math.round(width)));
}

/** Visual width: preference clamped to 45vw so a narrow-but-desktop window is
 *  never squeezed. This clamp is visual only — storage keeps the preference. */
function visualSidebarWidth(preferred = shell.sidebarWidth) {
  const limit = Math.min(
    SIDEBAR_MAX,
    Math.floor(window.innerWidth * SIDEBAR_MAX_VIEWPORT_RATIO),
  );
  return Math.min(limit, Math.max(SIDEBAR_MIN, Math.round(preferred)));
}

function readStoredSidebar() {
  const stored = readStore(SIDEBAR_STORE_KEY, null);
  return SIDEBAR_STATES.includes(stored) ? stored : "expanded";
}

function readStoredSidebarWidth() {
  return sanitizeStoredWidth(readStore(SIDEBAR_WIDTH_STORE_KEY, SIDEBAR_WIDTH_DEFAULT));
}

function persistSidebarWidth(width = shell.sidebarWidth) {
  writeStore(SIDEBAR_WIDTH_STORE_KEY, sanitizeStoredWidth(width));
}

/** Writes ONLY `--sidebar-w` inline; `--shell-sidebar-w` stays CSS-computed. */
function applySidebarWidth() {
  const app = qs("#app");
  if (!app) return;
  app.style.setProperty("--sidebar-w", `${visualSidebarWidth()}px`);
  // aria-valuenow always reports the stored preference, which by construction
  // stays inside aria-valuemin/max (the visual 45vw clamp may be smaller).
  qs("#sidebar-resizer")?.setAttribute(
    "aria-valuenow",
    String(sanitizeStoredWidth(shell.sidebarWidth)),
  );
}

/** `<620px`: the expanded sidebar is an overlay drawer, so it gets a scrim. */
function syncSidebarScrim() {
  const scrim = qs("#sidebar-scrim");
  if (!scrim) return;
  scrim.hidden = !(shell.narrow && shell.sidebar === "expanded");
}

function applySidebarState() {
  const app = qs("#app");
  if (!app) return;
  app.dataset.sidebar = shell.sidebar;
  applySidebarWidth();
  syncSidebarScrim();
  const toggle = qs("#sidebar-toggle");
  if (toggle) {
    toggle.setAttribute("aria-expanded", shell.sidebar === "expanded" ? "true" : "false");
    toggle.setAttribute("aria-label", shell.sidebar === "expanded" ? "折叠侧栏" : "展开侧栏");
  }
  const show = qs("#sidebar-show");
  if (show) show.hidden = shell.sidebar !== "hidden";
}

/**
 * Manual state changes persist by default. Visual-only narrow-screen changes
 * (auto-collapse, scrim click) pass `{ persist: false }` so a phone-sized window
 * never rewrites the desktop preference.
 */
function setSidebarState(state, { persist = true } = {}) {
  shell.sidebar = SIDEBAR_STATES.includes(state) ? state : "expanded";
  applySidebarState();
  if (persist) writeStore(SIDEBAR_STORE_KEY, shell.sidebar);
}

function nextSidebarState() {
  const index = SIDEBAR_STATES.indexOf(shell.sidebar);
  return SIDEBAR_STATES[(index + 1) % SIDEBAR_STATES.length];
}

function toggleSidebarCollapsed() {
  setSidebarState(shell.sidebar === "expanded" ? "collapsed" : "expanded");
}

/** Restore both preferences before `applySidebarState()` runs (no first-paint jank). */
function applyStoredSidebarPrefs() {
  shell.sidebar = readStoredSidebar();
  shell.sidebarWidth = readStoredSidebarWidth();
  shell.narrow = Boolean(narrowMedia?.matches);
  // Narrow screens never show the expanded column: it is an overlay drawer.
  // Visual only — the stored preference is left untouched.
  if (shell.narrow && shell.sidebar === "expanded") shell.sidebar = "collapsed";
}

/** Entering `<620px` auto-collapses; leaving it restores the stored preference. */
function onNarrowChange(event) {
  shell.narrow = Boolean(event.matches);
  if (shell.narrow) {
    if (shell.sidebar === "expanded") setSidebarState("collapsed", { persist: false });
    else applySidebarState();
    return;
  }
  setSidebarState(readStoredSidebar(), { persist: false });
}

// ── sidebar resize: pointer drag + keyboard (expanded only) ─────────────────

function onResizerPointerDown(event) {
  const app = qs("#app");
  if (!app || app.dataset.sidebar !== "expanded" || shell.narrow) return;
  if (event.pointerType === "mouse" && event.button !== 0) return;
  drag.pointerId = event.pointerId;
  drag.startX = event.clientX;
  drag.startWidth = shell.sidebarWidth;
  drag.active = false;
  try {
    qs("#sidebar-resizer")?.setPointerCapture?.(event.pointerId);
  } catch {
    /* Pointer capture is an optimisation; the handle still receives events. */
  }
  event.preventDefault();
}

function onResizerPointerMove(event) {
  if (drag.pointerId === null || event.pointerId !== drag.pointerId) return;
  if (!drag.active) {
    // A sub-threshold move is a click, not a drag: it must not swallow dblclick.
    if (Math.abs(event.clientX - drag.startX) <= SIDEBAR_DRAG_THRESHOLD) return;
    drag.active = true;
    qs("#app")?.setAttribute("data-resizing", "true");
  }
  const app = qs("#app");
  if (!app) return;
  const rect = app.getBoundingClientRect();
  const limit = Math.min(
    SIDEBAR_MAX,
    Math.floor(window.innerWidth * SIDEBAR_MAX_VIEWPORT_RATIO),
  );
  const raw = event.clientX - rect.left;
  // Preference keeps the 220–460 range; the rendered width is the 45vw clamp.
  shell.sidebarWidth = sanitizeStoredWidth(raw);
  const width = Math.min(limit, Math.max(SIDEBAR_MIN, Math.round(raw)));
  app.style.setProperty("--sidebar-w", `${width}px`);
  qs("#sidebar-resizer")?.setAttribute(
    "aria-valuenow",
    String(sanitizeStoredWidth(shell.sidebarWidth)),
  );
}

/** Exit drag state and persist the final width (pointerup / pointercancel / lost capture). */
function finishResize(pointerId) {
  if (drag.pointerId === null) return;
  if (pointerId !== undefined && pointerId !== drag.pointerId) return;
  drag.pointerId = null;
  drag.active = false;
  qs("#app")?.removeAttribute("data-resizing");
  persistSidebarWidth();
  applySidebarWidth();
}

function onResizerPointerUp(event) {
  finishResize(event.pointerId);
}

function onResizerPointerCancel(event) {
  finishResize(event.pointerId);
}

function onResizerDoubleClick(event) {
  if (shell.narrow) return;
  event.preventDefault();
  shell.sidebarWidth = SIDEBAR_WIDTH_DEFAULT;
  persistSidebarWidth();
  applySidebarWidth();
}

function onResizerKeyDown(event) {
  if (shell.narrow) return;
  let next = null;
  if (event.key === "ArrowLeft") next = shell.sidebarWidth - SIDEBAR_KEY_STEP;
  else if (event.key === "ArrowRight") next = shell.sidebarWidth + SIDEBAR_KEY_STEP;
  else if (event.key === "Home") next = SIDEBAR_MIN;
  else if (event.key === "End") next = SIDEBAR_MAX;
  else return; // Enter and every other key: intentionally no-op
  event.preventDefault();
  shell.sidebarWidth = sanitizeStoredWidth(next);
  persistSidebarWidth();
  applySidebarWidth();
}

/** Window resize = visual clamp only: the stored preference is never rewritten. */
function onShellResize() {
  if (drag.active) return;
  applySidebarWidth();
}

function startSidebarResize() {
  const resizer = qs("#sidebar-resizer");
  resizer?.addEventListener("pointerdown", onResizerPointerDown);
  resizer?.addEventListener("pointermove", onResizerPointerMove);
  resizer?.addEventListener("pointerup", onResizerPointerUp);
  resizer?.addEventListener("pointercancel", onResizerPointerCancel);
  resizer?.addEventListener("lostpointercapture", () => finishResize());
  resizer?.addEventListener("dblclick", onResizerDoubleClick);
  resizer?.addEventListener("keydown", onResizerKeyDown);
  window.addEventListener("resize", onShellResize);
  if (narrowMedia) {
    if (typeof narrowMedia.addEventListener === "function") {
      narrowMedia.addEventListener("change", onNarrowChange);
    } else {
      // Safari < 14 / legacy engines: deprecated listener is still correct.
      narrowMedia.addListener?.(onNarrowChange);
    }
  }
}

// ── content header ─────────────────────────────────────────────────────────

function setPageHeader(entry) {
  const title = qs("#view-title");
  const subtitle = qs("#view-subtitle");
  const nextTitle = entry?.title || "启动页";
  if (title) title.textContent = nextTitle;
  if (subtitle) {
    const text = typeof entry?.subtitle === "string" ? entry.subtitle.trim() : "";
    subtitle.textContent = text;
    subtitle.hidden = !text;
  }
  document.title = brandTitle(nextTitle);
}

// ── seats ──────────────────────────────────────────────────────────────────

function declareSeats(registry) {
  for (const seatId of Object.keys(SEATS)) registry.declare(seatId, SHELL_HOST.id);
}

function views() {
  return shell.registry ? shell.registry.entriesOf("main") : [];
}

function viewEntry(viewId) {
  return views().find((entry) => entry.id === viewId) || null;
}

function navEntries() {
  return shell.registry ? shell.registry.entriesOf("nav") : [];
}

// ── hash deep links (#/view/<id>, INV-11) ──────────────────────────────────

function viewHash(viewId) {
  return `#/view/${encodeURIComponent(viewId)}`;
}

function viewIdFromHash() {
  const match = /^#\/view\/(.+)$/.exec(window.location.hash || "");
  if (!match) return null;
  try {
    return decodeURIComponent(match[1]);
  } catch {
    return match[1];
  }
}

function writeHash(viewId, replace) {
  const next = viewHash(viewId);
  if (window.location.hash === next) return;
  if (replace) {
    try {
      window.history.replaceState(null, "", next);
      return;
    } catch {
      /* history API unavailable (file://) — fall through to the hash assignment */
    }
  }
  window.location.hash = next;
}

// ── nav projection rendering ───────────────────────────────────────────────

function renderNav() {
  const nav = qs("#shell-nav");
  if (!nav) return;
  clear(nav);
  const entries = navEntries();
  if (!entries.length) {
    nav.append(el("p", { class: "shell-nav__empty", text: "没有可进入的视图" }));
    return;
  }
  nav.append(el("p", { class: "shell-nav__title", text: "视图" }));
  for (const entry of entries) {
    const active = entry.viewId === shell.activeViewId;
    const button = el("button", {
      class: "shell-nav__item",
      type: "button",
      attrs: { "aria-current": active ? "page" : null, title: entry.title },
    });
    const icon = el("span", { class: "shell-nav__icon", attrs: { "aria-hidden": "true" } });
    icon.innerHTML = NAV_ICONS[entry.icon] || DEFAULT_NAV_ICON;
    button.append(icon, el("span", { class: "shell-nav__label", text: entry.title }));
    button.addEventListener("click", () => {
      navigateTo(entry.viewId);
      // `<620px`: the sidebar is an overlay drawer, so picking a view closes it
      // visually (never persisted: it is a layout behaviour, not a preference).
      if (shell.narrow) setSidebarState("collapsed", { persist: false });
    });
    // Prefetch the view palette on hover/focus so the first switch paints from
    // cache instead of waiting for `/api/theme.css?theme=…`.
    button.addEventListener("pointerenter", () => prefetchViewPalette(entry.viewId));
    button.addEventListener("focus", () => prefetchViewPalette(entry.viewId));
    nav.append(button);
  }
}

/** Public navigation entry: validates the target, so nav can never point nowhere. */
function navigateTo(viewId) {
  const target = viewEntry(String(viewId));
  if (!target) {
    toast(`视图 ${viewId} 不存在`, { tone: "warn" });
    return false;
  }
  activateView(target.id).catch((error) => console.error("[trellis] navigation failed", error));
  return true;
}

// ── view activation + error boundary ───────────────────────────────────────

function mountProps() {
  return Object.freeze({
    uiApi: UI_API,
    host: SHELL_HOST,
    api,
    request,
    explainError,
    toast,
    openSettings: (tab) => openSettings(tab),
    navigate: (viewId) => navigateTo(viewId),
    refreshStatus: () => refreshHealth(),
    capabilities: [...capabilities()],
    prefs: Object.freeze({ density: density() }),
  });
}

function applyEntryStyles(container, entry) {
  const links = [];
  if (!entry.styles || !entry.styles.length) return () => {};
  for (const raw of entry.styles) {
    try {
      const url = sameOriginUrl(raw, { field: "styles" });
      const link = document.createElement("link");
      link.rel = "stylesheet";
      link.href = url.href;
      link.dataset.contribStyle = entry.id;
      document.head.append(link);
      links.push(link);
    } catch (error) {
      console.error(`[trellis] view ${entry.id} style rejected`, error);
    }
  }
  return () => {
    for (const link of links) link.remove();
  };
}

async function mountEntry(entry, container) {
  // Contribution scoping hook: [data-contrib="<id>"] styles + diagnostics.
  container.dataset.contrib = entry.id;
  const removeStyles = applyEntryStyles(container, entry);
  try {
    if (typeof entry.mount === "function") {
      const result = await entry.mount(container, mountProps());
      return () => {
        removeStyles();
        if (typeof result === "function") result();
      };
    }
    // Seat entries may declare `es_module` instead of a local mount function
    // (the U2 plugin path); same-origin only, same error boundary.
    const url = sameOriginUrl(entry.es_module);
    const module = await import(url.href);
    if (typeof module?.mount !== "function") {
      throw new Error(`贡献模块 ${entry.es_module} 没有导出 mount(root, props)`);
    }
    const result = await module.mount(container, mountProps());
    return () => {
      removeStyles();
      module?.unmount?.();
      if (typeof result === "function") result();
    };
  } catch (error) {
    removeStyles();
    throw error;
  }
}

async function deactivateView() {
  const previous = shell.activeViewId;
  const cleanup = shell.activeCleanup;
  shell.activeViewId = null;
  shell.activeCleanup = null;
  try {
    shell.widgets?.teardown();
  } catch (error) {
    console.error("[trellis] widget teardown failed", error);
  }
  if (typeof cleanup === "function") {
    try {
      await cleanup();
    } catch (error) {
      console.error(`[trellis] view ${previous} cleanup failed`, error);
    }
  } else if (previous) {
    const entry = viewEntry(previous);
    if (entry && typeof entry.unmount === "function") {
      try {
        await entry.unmount();
      } catch (error) {
        console.error(`[trellis] view ${previous} unmount failed`, error);
      }
    }
  }
  const host = mainEl();
  if (host) clear(host);
}

function renderMountError(entry, error) {
  const host = mainEl();
  if (!host) return;
  clear(host);
  // The view never mounted: never leave its palette on the shell.
  clearViewPalette();
  setPageHeader(null);
  host.append(
    el(
      "div",
      { class: "view-message" },
      el(
        "div",
        { class: "error-state", attrs: { role: "alert" } },
        el("div", { class: "error-state__title", text: `视图「${entry.title}」挂载失败` }),
        el("span", { class: "error-state__code", text: String(error?.code || "view_mount_failed") }),
        el("p", { class: "error-state__detail", text: String(error?.message || error) }),
        el("button", {
          class: "btn btn--ghost btn--sm",
          type: "button",
          text: "重试",
          on: { click: () => activateView(entry.id).catch(() => {}) },
        }),
      ),
    ),
  );
  console.error(`[trellis] view ${entry.id} mount failed`, error);
}

function renderMainEmpty(reason = "没有任何可用的视图") {
  const host = mainEl();
  if (!host) return;
  clear(host);
  setPageHeader(null);
  host.append(
    el(
      "div",
      { class: "view-message" },
      el(
        "div",
        { class: "empty", attrs: { role: "alert" } },
        el("div", { class: "empty__title", text: reason }),
        el("p", {
          class: "empty__hint",
          text: "视图由插件注册：启用一个提供视图的插件后即可使用。",
        }),
      ),
    ),
  );
}

async function activateView(viewId, { replace = false } = {}) {
  const entries = views();
  if (!entries.length) {
    await deactivateView();
    await clearViewPalette();
    renderMainEmpty();
    renderNav();
    return false;
  }
  let entry = entries.find((item) => item.id === viewId) || null;
  if (!entry) {
    // Unknown hash/view: fall back to the lowest-ordered view instead of throwing.
    const fallback = entries[0];
    if (viewId) toast(`视图 ${viewId} 不存在，已回落到「${fallback.title}」`, { tone: "warn" });
    entry = fallback;
  }
  if (entry.id === shell.activeViewId) {
    renderNav();
    return true;
  }

  await deactivateView();
  // Paint the view palette before mounting content: a cache hit is synchronous,
  // and a cold miss resolves before the first content frame (no colour flash).
  await applyViewPalette(entry.id);
  const host = mainEl();
  if (!host) return false;
  const container = el("div", { class: "shell-view", dataset: { viewId: entry.id } });
  host.append(container);

  let mounted = false;
  try {
    const cleanup = await mountEntry(entry, container);
    shell.activeCleanup = typeof cleanup === "function" ? cleanup : null;
    mounted = true;
  } catch (error) {
    renderMountError(entry, error);
  }
  shell.activeViewId = mounted ? entry.id : null;
  renderNav();
  if (mounted) {
    setPageHeader(entry);
    writeHash(entry.id, replace);
    host.scrollTop = 0;
  }
  try {
    await shell.widgets?.load();
  } catch (error) {
    console.info("[trellis] widgets unavailable after view switch", error?.code);
  }
  return mounted;
}

/** Keep the active view valid when contributions register/unregister. */
async function syncActiveView() {
  const entries = views();
  if (!entries.length) {
    await deactivateView();
    await clearViewPalette();
    renderMainEmpty();
    renderNav();
    reportAudit();
    return;
  }
  if (!viewEntry(shell.activeViewId)) {
    await activateView(entries[0].id);
    reportAudit();
  }
}

// ── startup audit (INV-7: never a blank page) ──────────────────────────────

function renderAudit(issues) {
  const host = auditEl();
  if (!host) return;
  const previous = host.querySelector(".shell-audit__item");
  if (previous) previous.remove();
  if (issues.length) {
    host.append(
      el(
        "div",
        { class: "shell-audit__item", attrs: { role: "alert" } },
        el("div", { class: "shell-audit__title", text: "启动审计未通过" }),
        el(
          "ul",
          { class: "shell-audit__list" },
          ...issues.map((issue) => el("li", { text: issue })),
        ),
      ),
    );
    for (const issue of issues) console.error("[trellis] audit:", issue);
  }
  host.hidden = !host.querySelector(".shell-audit__item, .contrib-error");
}

function reportAudit() {
  const issues = [];
  const entries = views();
  // An empty contribution list is a legitimate configuration (baseui 0.7.0:
  // `plugins.baseui.show_system=false` without an integration package): the
  // empty states already say so, and real load failures are rendered as error
  // cards by the contribution loader itself. Only a projection that has views
  // but cannot resolve the active one is an audit issue (INV-7: never a blank
  // page — that is what the empty/error states are for).
  if (entries.length && (!shell.activeViewId || !viewEntry(shell.activeViewId))) {
    issues.push("main 无法解析到激活视图：当前没有已挂载的页面。");
  }
  renderAudit(issues);
  return issues;
}

// ── shell chrome ───────────────────────────────────────────────────────────

let refreshHealth = async () => {};

// SSE replays its bounded backlog on (re)connect (a fresh EventSource without a
// `Last-Event-ID` starts at 0) and startup emits several scan/plugin events, so
// a naive handler fires one `/api/health` per event within a few milliseconds.
// Collapse those into one trailing read — the same reason `reloadWidgets` below
// is debounced. The initial paint and the manual refresh stay immediate.
const scheduleHealthRefresh = debounce(() => refreshHealth(), 200);

function syncSettingsTriggers(open) {
  for (const button of [qs("#settings-btn"), qs("#content-settings")]) {
    if (button) button.setAttribute("aria-expanded", open ? "true" : "false");
  }
}

function startShellChrome() {
  // ── sidebar: expanded ↔ collapsed, hidden via the floating show button ──
  applySidebarState();
  qs("#sidebar-toggle")?.addEventListener("click", toggleSidebarCollapsed);
  qs("#sidebar-show")?.addEventListener("click", () => setSidebarState("expanded"));
  qs("#sidebar-search")?.addEventListener("click", focusPrimary);
  // Width drag handle + narrow-screen drawer wiring (baseui 0.5.0).
  startSidebarResize();
  qs("#sidebar-scrim")?.addEventListener("click", () => {
    if (shell.narrow) setSidebarState("collapsed", { persist: false });
  });

  // ── independent settings window (base sections; launcher-specific sections
  //    arrive from the integration package through the contribution protocol) ──
  shell.settings = createSettingsWindow({
    root: qs("#settings-window"),
    sections: shell.settingsSections,
    sectionModules: shell.sectionModules,
    open: () => syncSettingsTriggers(true),
    close: () => syncSettingsTriggers(false),
    // Theme switching stays a shell concern: the settings module only reports
    // the resolved theme/mode, the shell re-applies <html data-*> + reloads
    // /api/theme.css (and revalidates view palettes) so the page repaints.
    onThemeChange: (themeId, mode) => {
      refreshTheme(themeId, mode);
    },
    // Background preview: the appearance section reports unsaved opacity/blur/
    // image values so the shell can paint them live before the config is saved.
    onBackgroundChange: (background) => {
      applyBackground(background);
    },
    // Plugin toggles / scans may change what the shell reports; re-read health.
    onChanged: () => {
      scheduleHealthRefresh();
    },
  });
  qs("#settings-btn")?.addEventListener("click", () => openSettings());
  qs("#content-settings")?.addEventListener("click", () => openSettings());

  // ── shell chrome from the integration package (header search behaviour) ──
  const searchChrome = shell.chromeModules.get("search");
  if (hasCapability("search") && typeof searchChrome?.mount === "function") {
    try {
      shell.chromeCleanup =
        searchChrome.mount({
          form: qs("#search-form"),
          input: qs("#search-input"),
          engineButton: qs("#engine-toggle"),
          engineLabel: qs("#engine-label"),
          menu: qs("#engine-menu"),
          openSettings,
        }) || null;
    } catch (error) {
      console.warn("[trellis] search chrome failed to start", error);
    }
  }

  // ── widgets (3 documented slots, unchanged contract) ───────────────────
  shell.widgets = new WidgetController();
  loadWidgets();

  // ── sidebar footer status / health ─────────────────────────────────────
  refreshHealth = async () => {
    try {
      const health = await api.health();
      document.documentElement.dataset.health = health?.status || "unknown";
      return health;
    } catch (error) {
      console.debug("[trellis] health unavailable", error?.code);
      return null;
    }
  };

  refreshHealth();
  shell.healthTimer = window.setInterval(() => {
    if (!document.hidden) refreshHealth();
  }, 15000);

  qs("#content-refresh")?.addEventListener("click", async () => {
    await refreshHealth();
    toast("状态已刷新", { tone: "ok" });
  });

  // ── events (SSE is the optimization, polling is the baseline) ──────────
  shell.stopEvents = startEventStream({
    onStatus: (status) => setConnection(status),
    onEvent: (name, payload) => {
      switch (name) {
        case "scan/finished":
        case "items/changed":
          scheduleHealthRefresh();
          break;
        case "scan/started":
          setConnection("polling");
          break;
        case "theme/changed": {
          const themeId = payload?.theme || payload?.theme_id || BOOT.theme;
          const mode = payload?.mode || BOOT.mode;
          refreshTheme(themeId, mode);
          break;
        }
        case "service/elect":
          loadWidgets();
          break;
        case "plugin/state":
          scheduleHealthRefresh();
          reloadWidgets();
          break;
        default:
          break;
      }
    },
  });

  // ── global actions ──────────────────────────────────────────────────────
  document.addEventListener("keydown", (event) => {
    const target = event.target;
    const typing =
      target instanceof HTMLElement &&
      (target.matches("input, textarea, select") || target.isContentEditable);
    const command = event.ctrlKey || event.metaKey;
    if (command && event.key.toLowerCase() === "b") {
      event.preventDefault();
      if (!shell.settings?.isOpen()) setSidebarState(nextSidebarState());
      return;
    }
    if (command && event.key === ",") {
      event.preventDefault();
      openSettings();
      return;
    }
    if (command && event.key.toLowerCase() === "k") {
      event.preventDefault();
      if (!shell.settings?.isOpen()) focusPrimary();
      return;
    }
    if (typing || !hasCapability("search")) return;
    if (event.key === "/" && !event.altKey && command === false) {
      event.preventDefault();
      qs("#search-input")?.focus?.();
    }
  });

  window.addEventListener("unhandledrejection", (event) => {
    console.error("[trellis] unhandled rejection", event.reason);
  });
}

let reloadWidgets = () => {};

function loadWidgets() {
  shell.widgets?.load?.().catch((error) => {
    console.info("[trellis] /api/webui/widgets unavailable", error?.code);
  });
}

// ── boot ───────────────────────────────────────────────────────────────────

async function main() {
  applyBootMeta();
  applyCapabilities();
  applyBranding();
  applyBackground();
  applyThemeMeta(BOOT.theme, BOOT.mode);
  // Preferences are read synchronously, before the first sidebar/nav paint, so
  // the restored three-state + width appear without a layout jump.
  applyStoredSidebarPrefs();
  applySidebarState();

  // 1. seats are declared by the shell before any contribution is loaded
  const registry = new SeatRegistry();
  declareSeats(registry);
  shell.registry = registry;
  shell.ui = createUiFacade(registry, { host: SHELL_HOST, navigate: (viewId) => navigateTo(viewId) });

  // 1b. frontend contributions arrive through the bootstrap payload
  //     (`contributions` / `settings_sections`, baseui 0.6.0+). baseui registers
  //     its own built-in `system` view the same way (baseui 0.7.0), so the shell
  //     keeps no static view list: an empty payload simply means "no views".
  const extraViews = Array.isArray(BOOT.contributions) ? BOOT.contributions : [];
  const extraSections = Array.isArray(BOOT.settings_sections) ? BOOT.settings_sections : [];

  // View palettes (`theme` / `palette` / `scope`) travel with the contribution,
  // not with the seat entry: one source, validated server-side. A contribution
  // without a palette simply maps to nothing and the shell stays on the base
  // theme when that view is active.
  for (const contribution of extraViews) {
    const palette = normalizeViewPalette(contribution);
    if (palette) shell.viewPalettes.set(String(contribution.id), palette);
  }
  shell.palette = createViewPalette();
  if (extraSections.length) {
    shell.settingsSections = [
      ...SETTINGS_SECTIONS,
      ...extraSections.map((section) => ({
        id: String(section.id),
        title: String(section.title || section.id),
        icon: section.icon || "plugins",
        es_module: String(section.es_module || ""),
      })),
    ];
    for (const section of extraSections) {
      if (!section?.es_module) continue;
      try {
        shell.sectionModules.set(section.id, await import(section.es_module));
      } catch (error) {
        console.warn(`[trellis] settings section ${section.id} failed to load`, error);
      }
    }
  }

  // 1c. shell-chrome behaviours (additive `chrome` map): the base shell owns the
  //     container (e.g. #search-form), the integration package owns the behaviour.
  const chromeSpecs = BOOT.chrome && typeof BOOT.chrome === "object" ? BOOT.chrome : {};
  for (const [name, spec] of Object.entries(chromeSpecs)) {
    if (!spec?.es_module) continue;
    try {
      shell.chromeModules.set(name, await import(spec.es_module));
    } catch (error) {
      console.warn(`[trellis] chrome ${name} failed to load`, error);
    }
  }

  // 2. load contributions (one protocol for built-in and integration-package views)
  const result = await loadContributions(extraViews, shell.ui);
  console.info(
    `[trellis] contributions mounted=${result.mounted.length} failed=${result.failed.length}`,
  );

  // 3. nav projection + initial view (hash → first view)
  renderNav();
  const initialId = viewIdFromHash() || views()[0]?.id || null;
  await activateView(initialId, { replace: true });

  // 4. keep projections live for later register/unregister cycles
  registry.subscribe("nav", () => renderNav());
  registry.subscribe("main", () => {
    syncActiveView().catch((error) => console.error("[trellis] view sync failed", error));
  });
  window.addEventListener("hashchange", () => {
    const target = viewIdFromHash();
    if (target && target !== shell.activeViewId) {
      activateView(target).catch((error) => console.error("[trellis] hash navigation failed", error));
    }
  });

  // 5. shell chrome + status
  reloadWidgets = debounce(() => loadWidgets(), 400);
  startShellChrome();

  // 6. startup audit: required seats occupied, active view resolvable
  reportAudit();

  window.addEventListener("beforeunload", () => {
    window.clearInterval(shell.healthTimer);
    try {
      shell.widgets?.teardown();
    } catch (error) {
      console.error("[trellis] widget teardown failed", error);
    }
    if (typeof shell.activeCleanup === "function") {
      try {
        shell.activeCleanup();
      } catch (error) {
        console.error("[trellis] active view cleanup failed", error);
      }
    }
    try {
      registry.teardown();
    } catch (error) {
      console.error("[trellis] registry teardown failed", error);
    }
    shell.settings?.destroy?.();
    teardownContributions();
    try {
      shell.chromeCleanup?.();
    } catch (error) {
      console.error("[trellis] chrome teardown failed", error);
    }
    shell.stopEvents?.();
  });

  shell.ready = true;
  qs("#app")?.setAttribute("data-ready", "true");
  document.documentElement.dataset.booted = "true";
  if (!BOOT.token) {
    console.info("[trellis] no server token configured (X-Trellis-Token omitted)");
  }
}

main().catch((error) => {
  console.error("[trellis] boot failed", error);
  // The shell itself must never end in a white page: show a safe banner + toast.
  try {
    const host = auditEl();
    if (host) {
      host.hidden = false;
      host.append(
        el(
          "div",
          { class: "shell-audit__item", attrs: { role: "alert" } },
          el("div", { class: "shell-audit__title", text: "启动页初始化失败" }),
          el("p", { class: "shell-audit__detail", text: explainError(error) }),
        ),
      );
    }
  } catch (fallbackError) {
    console.error("[trellis] audit banner failed", fallbackError);
  }
  toast("启动页初始化失败", { tone: "danger", detail: explainError(error), timeout: 0 });
});
