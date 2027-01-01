/* Boot payload.
 *
 * The host page carries an inert JSON data island (`#trellis-boot-json`,
 * documented in http-api.md §3.1). Data blocks are never executed, so they are
 * not blocked by the documented `script-src 'self' 'wasm-unsafe-eval'` CSP and
 * produce no console noise — unlike the former inline `window.__TRELLIS_BOOT__`
 * script. A host
 * that still injects that executable global (legacy custom index pages) is
 * honored too: when present it wins over the island.
 *
 * Payload fields used by the shell:
 *   version, port, token, theme, mode           — identity / connection
 *   capabilities: string[]                      — what the host can serve
 *   prefs: { density: "comfortable"|"compact" } — UI preferences (U0-a)
 *   branding: { name, version_label, mark,      — brand identity (baseui 0.7.0;
 *               title_template } | null           null = shell fallback)
 *   contributions / settings_sections / chrome  — frontend extensions (0.6.0+)
 */

const ISLAND_ID = "trellis-boot-json";

/** Fallback capabilities when the host predates the field (never hide by accident). */
export const DEFAULT_CAPABILITIES = Object.freeze(["widgets", "settings", "themes", "search"]);

function readIsland() {
  try {
    const node = document.getElementById(ISLAND_ID);
    if (!node) return {};
    const text = (node.textContent || "").trim();
    if (!text) return {};
    const parsed = JSON.parse(text);
    return parsed && typeof parsed === "object" ? parsed : {};
  } catch (error) {
    console.warn("[trellis] bootstrap JSON island is invalid", error);
    return {};
  }
}

const inline =
  typeof window !== "undefined" &&
  window.__TRELLIS_BOOT__ &&
  typeof window.__TRELLIS_BOOT__ === "object"
    ? window.__TRELLIS_BOOT__
    : null;

const island = typeof document === "undefined" ? {} : readIsland();

export const BOOT = Object.freeze({
  version: "0.0.0",
  port: Number(globalThis.location?.port || 0) || 0,
  token: null,
  theme: "default",
  mode: "auto",
  capabilities: null,
  prefs: { density: "comfortable" },
  ...island,
  ...(inline || {}),
});

export const TOKEN = typeof BOOT.token === "string" && BOOT.token.length > 0 ? BOOT.token : "";

/** Host capabilities as a Set (missing field = assume every documented one). */
export function capabilities() {
  const declared = Array.isArray(BOOT.capabilities) ? BOOT.capabilities : DEFAULT_CAPABILITIES;
  return new Set(declared.map((item) => String(item)));
}

/** Whether the host serves capability `name` (unknown host field = permissive). */
export function hasCapability(name) {
  return capabilities().has(String(name));
}

/** Density preference, clamped to the two documented values (U0-a). */
export function density() {
  const prefs = BOOT.prefs && typeof BOOT.prefs === "object" ? BOOT.prefs : {};
  return prefs.density === "compact" ? "compact" : "comfortable";
}

/** Reflect the boot payload on `<html>` for CSS and diagnostics. */
export function applyBootMeta() {
  const root = document.documentElement;
  if (BOOT.theme) root.dataset.theme = String(BOOT.theme);
  if (BOOT.mode) root.dataset.mode = String(BOOT.mode);
  root.dataset.density = density();
  if (!root.dataset.mode) root.dataset.mode = "auto";
}
