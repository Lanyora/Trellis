/* View-level palette (baseui 0.8.0, T10).
 *
 * A view contribution may carry a palette on the bootstrap entry
 * (`register_view({..., theme, palette, scope})`, contract:
 * `docs/ctx-contracts.md` §5.2):
 *
 *   theme   — id of a registered theme whose tokens this view borrows;
 *   palette — inline `--trellis-*` overrides per mode (`*` / `light` / `dark`);
 *   scope   — `"main"` (default, `#shell-main` only) or `"page"` (`:root`).
 *
 * The shell paints the resolved declarations into one `<style>` slot per scope
 * and clears the other one, so switching views is a text swap, never a
 * stylesheet load. Each theme's stylesheet is fetched once per mode and cached;
 * a theme change marks the cache stale and the next use revalidates with
 * `If-None-Match`, so an unchanged theme costs one 304 and no re-download.
 *
 * The palette only ever carries custom properties (plus the content-surface
 * tokens `base.css` re-derives on `#shell-main`); it never rewrites theme CSS
 * rules, so a view palette cannot leak `body`/`html` decoration into the shell.
 */

const SEGMENTS = Object.freeze(["*", "light", "dark"]);
const SCOPES = Object.freeze(["main", "page"]);
const NAME_RE = /^--[A-Za-z0-9_-]{1,64}$/;
const VALUE_FORBIDDEN = Object.freeze(["{", "}", "<", ">", ";", "\\", "\n", "\r"]);
const MAX_VARS = 64;
const MAX_VALUE = 200;
const CACHE_LIMIT = 32;
const MAIN_SELECTOR = "#shell-main";
const THEME_CSS_PATH = "/api/theme.css";

/** Resolve the mode preference (`auto`) to the mode a palette must paint. */
export function resolveMode(preference, media) {
  const wanted = typeof preference === "string" ? preference.trim().toLowerCase() : "";
  if (wanted === "light" || wanted === "dark") return wanted;
  return media?.matches ? "dark" : "light";
}

/** Defensive client-side copy of the server validation (a third-party host may
 *  send an unvalidated bootstrap). Invalid entries are dropped, never thrown. */
function sanitizePalette(raw) {
  if (!raw || typeof raw !== "object") return null;
  const cleaned = {};
  let total = 0;
  for (const segment of SEGMENTS) {
    const declarations = raw[segment];
    if (!declarations || typeof declarations !== "object") continue;
    const bucket = {};
    for (const [name, value] of Object.entries(declarations)) {
      if (!NAME_RE.test(name) || typeof value !== "string") continue;
      const text = value.trim();
      if (!text || text.length > MAX_VALUE) continue;
      if (VALUE_FORBIDDEN.some((char) => text.includes(char)) || text.includes("/*")) continue;
      bucket[name] = text;
      total += 1;
    }
    if (Object.keys(bucket).length) cleaned[segment] = Object.freeze(bucket);
  }
  if (!total || total > MAX_VARS) return null;
  return Object.freeze(cleaned);
}

/**
 * Normalize one bootstrap contribution into a palette spec, or `null` when the
 * view has no palette at all (the shell then returns to the base theme).
 *
 * @param {object|null|undefined} spec
 * @returns {{theme: string|null, palette: object|null, scope: string}|null}
 */
export function normalizeViewPalette(spec) {
  if (!spec || typeof spec !== "object") return null;
  const theme = typeof spec.theme === "string" && spec.theme.trim() ? spec.theme.trim() : null;
  const palette = sanitizePalette(spec.palette);
  const scope = SCOPES.includes(spec.scope) ? spec.scope : "main";
  if (!theme && !palette) return null;
  return Object.freeze({ theme, palette, scope });
}

/**
 * Parse the `:root{…}` token block out of one theme stylesheet.
 *
 * The server renders that block deterministically (`services/themes.py::css()`);
 * a value is allowed to contain `;` (theme variables do not forbid it), so a
 * fragment that is not a new `--name:value` declaration is appended to the
 * previous value instead of being dropped.
 *
 * @param {string} cssText
 * @returns {Record<string, string>}
 */
export function parseRootVariables(cssText) {
  const vars = {};
  const match = /:root\{([^}]*)\}/.exec(String(cssText || ""));
  if (!match) return vars;
  let current = null;
  for (const fragment of match[1].split(";")) {
    if (!fragment) continue;
    const index = fragment.indexOf(":");
    if (index < 0) continue;
    const name = fragment.slice(0, index).trim();
    const value = fragment.slice(index + 1).trim();
    if (name.startsWith("--")) {
      vars[name] = value;
      current = name;
    } else if (current) {
      vars[current] = `${vars[current]};${fragment}`;
    }
  }
  return vars;
}

async function defaultFetchCss(themeId, mode, etag) {
  const url = new URL(THEME_CSS_PATH, window.location.origin);
  url.searchParams.set("theme", themeId);
  url.searchParams.set("mode", mode);
  const headers = { Accept: "text/css" };
  if (etag) headers["If-None-Match"] = etag;
  const response = await fetch(url, { headers, cache: "no-store", credentials: "same-origin" });
  if (response.status === 304) return { status: 304, text: "", etag };
  if (!response.ok) throw new Error(`theme.css ${response.status}`);
  return { status: 200, text: await response.text(), etag: response.headers.get("ETag") };
}

/**
 * Create the palette controller owned by the shell.
 *
 * @param {object} [options]
 * @param {(theme: string, mode: string, etag: string|null) => Promise<{status: number, text: string, etag: string|null}>} [options.fetchCss]
 * @param {MediaQueryList} [options.media]
 */
export function createViewPalette({ fetchCss = defaultFetchCss, media } = {}) {
  const query =
    media ||
    (typeof window.matchMedia === "function"
      ? window.matchMedia("(prefers-color-scheme: dark)")
      : null);

  /** @type {Map<string, {vars: Record<string,string>, etag: string|null, stale: boolean}>} */
  const cache = new Map();
  /** @type {Map<string, Promise<object>>} */
  const inflight = new Map();
  /** @type {Map<string, HTMLStyleElement>} */
  const slots = new Map();
  /** @type {{theme: string|null, palette: object|null, scope: string}|null} */
  let lastSpec = null;
  let lastMode = "auto";
  /** @type {Record<string,string>} */
  let applied = {};

  function slot(name) {
    let node = slots.get(name);
    if (!node) {
      node = document.createElement("style");
      node.dataset.viewPalette = name;
      document.head.append(node);
      slots.set(name, node);
    }
    return node;
  }

  function paint(scope, vars) {
    const body = Object.keys(vars)
      .sort()
      .map((name) => `${name}:${vars[name]};`)
      .join("");
    const text = body ? `${scope === "page" ? ":root" : MAIN_SELECTOR}{${body}}` : "";
    for (const name of ["main", "page"]) slot(name).textContent = name === scope ? text : "";
    applied = vars;
  }

  async function themeVariables(themeId, mode) {
    const key = `${themeId}|${mode}`;
    const entry = cache.get(key);
    if (entry && !entry.stale) return entry.vars;
    const pending = inflight.get(key);
    if (pending) return (await pending).vars;
    const request = (async () => {
      try {
        const result = await fetchCss(themeId, mode, entry?.etag || null);
        if (result.status === 304 && entry) {
          entry.stale = false;
          return entry;
        }
        const fresh = {
          vars: parseRootVariables(result.text),
          etag: result.etag || null,
          stale: false,
        };
        cache.delete(key);
        cache.set(key, fresh);
        if (cache.size > CACHE_LIMIT) {
          const oldest = cache.keys().next().value;
          if (oldest !== undefined) cache.delete(oldest);
        }
        return fresh;
      } finally {
        inflight.delete(key);
      }
    })();
    inflight.set(key, request);
    return (await request).vars;
  }

  function merge(themeVars, palette, mode, scope) {
    const vars = {};
    for (const [name, value] of Object.entries(themeVars || {})) vars[name] = value;
    for (const segment of [palette?.["*"], palette?.[mode]]) {
      if (!segment) continue;
      for (const [name, value] of Object.entries(segment)) vars[name] = value;
    }
    if (scope !== "page" && Object.keys(vars).length) {
      // `base.css` derives the content-surface tokens on `#shell-main` itself so
      // a view palette tints the content area; keep those definitions explicit
      // here for the same reason (`--nx-*` inherited from `:root` are already
      // resolved against the page theme and would ignore the palette).
      const paper = vars["--trellis-paper"] ?? "var(--trellis-paper)";
      const line = vars["--trellis-line"] ?? "var(--trellis-line)";
      const lineStrong = vars["--trellis-line-strong"] ?? "var(--trellis-line-strong)";
      const ink = vars["--trellis-ink"] ?? "var(--trellis-ink)";
      vars["--nx-content-bg"] = `color-mix(in srgb, ${paper} 86%, transparent)`;
      vars["--nx-hairline"] = `1px solid color-mix(in srgb, ${line} 70%, transparent)`;
      vars["--nx-hairline-strong"] = `1px solid ${lineStrong}`;
      vars["--nx-tint"] = `color-mix(in srgb, ${ink} 5%, transparent)`;
      vars["--nx-tint-strong"] = `color-mix(in srgb, ${ink} 9%, transparent)`;
    }
    return vars;
  }

  /**
   * Apply a view palette (or clear it when `spec` is null).
   *
   * @param {object|null} spec normalized palette spec
   * @param {string} modePreference `light` / `dark` / `auto`
   */
  async function apply(spec, modePreference = "auto") {
    lastSpec = spec || null;
    lastMode = modePreference;
    if (!spec) {
      paint("main", {});
      return;
    }
    const mode = resolveMode(modePreference, query);
    let themeVars = {};
    if (spec.theme) {
      try {
        themeVars = await themeVariables(spec.theme, mode);
      } catch (error) {
        // A palette must never break navigation: fall back to the base theme.
        console.warn("[trellis] view palette unavailable", spec.theme, error?.message || error);
      }
    }
    // A newer apply() may have won while the theme CSS was in flight.
    if (lastSpec !== spec) return;
    paint(spec.scope, merge(themeVars, spec.palette, mode, spec.scope));
  }

  /** Warm the cache without blocking the current view (nav hover / focus). */
  function prefetch(spec, modePreference = "auto") {
    if (!spec?.theme) return;
    const mode = resolveMode(modePreference, query);
    themeVariables(spec.theme, mode).catch(() => {});
  }

  /** Mark every cached theme stale; the next use revalidates with `If-None-Match`. */
  function invalidate() {
    for (const entry of cache.values()) entry.stale = true;
  }

  /** Re-apply the last spec after the base theme / mode changed. */
  async function reapply(modePreference = lastMode) {
    if (!lastSpec) return;
    await apply(lastSpec, modePreference);
  }

  function current() {
    return { spec: lastSpec, mode: lastMode, vars: applied };
  }

  // `auto` follows the OS; re-paint the active view when the OS scheme flips.
  const onSchemeChange = () => {
    if (lastMode === "light" || lastMode === "dark") return;
    reapply(lastMode).catch((error) => console.warn("[trellis] view palette repaint failed", error));
  };
  if (query && typeof query.addEventListener === "function") {
    query.addEventListener("change", onSchemeChange);
  } else {
    query?.addListener?.(onSchemeChange);
  }

  return { apply, prefetch, invalidate, reapply, current };
}
