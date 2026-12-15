import { JSDOM } from "jsdom";

const DEFAULT_HTML =
  "<!doctype html><html><head></head><body>" +
  '<div id="toasts"></div><div id="shell-audit" hidden></div>' +
  "</body></html>";

/** Install a fresh JSDOM window on globalThis for a build-less browser module. */
export function installDom({
  html = DEFAULT_HTML,
  url = "http://127.0.0.1:47890/",
} = {}) {
  const dom = new JSDOM(html, { url });
  const { window } = dom;
  const names = [
    "window",
    "document",
    "HTMLElement",
    "Element",
    "Node",
    "Event",
    "CustomEvent",
    "MouseEvent",
    "KeyboardEvent",
    "localStorage",
    "sessionStorage",
    "getComputedStyle",
    "requestAnimationFrame",
    "cancelAnimationFrame",
  ];
  for (const name of names) {
    const value = name === "window" ? window : window[name] ?? globalThis[name];
    Object.defineProperty(globalThis, name, {
      configurable: true,
      writable: true,
      value,
    });
  }
  // jsdom may not implement CSS.escape; contrib's error-card cleanup needs it.
  const css = { ...(window.CSS || {}) };
  if (typeof css.escape !== "function") {
    css.escape = (value) =>
      String(value).replace(/[^a-zA-Z0-9_-]/g, (char) => `\\${char}`);
  }
  Object.defineProperty(globalThis, "CSS", {
    configurable: true,
    writable: true,
    value: css,
  });
  return dom;
}

/** Poll a predicate until it is true, failing after `timeoutMs`. */
export async function waitFor(predicate, { timeoutMs = 1500, intervalMs = 10 } = {}) {
  const deadline = Date.now() + timeoutMs;
  for (;;) {
    const value = predicate();
    if (value) return value;
    if (Date.now() >= deadline) {
      throw new Error(`condition not met within ${timeoutMs}ms`);
    }
    await new Promise((resolve) => setTimeout(resolve, intervalMs));
  }
}
