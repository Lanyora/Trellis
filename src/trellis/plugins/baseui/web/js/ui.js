/* Small DOM kit: elements, toasts, modal, badges, formatting.
 * No framework, no build step — ES modules only.
 */

import { api, explainError, explainOpenError } from "./api.js";

export const qs = (selector, root = document) => root.querySelector(selector);
export const qsa = (selector, root = document) => Array.from(root.querySelectorAll(selector));

export function el(tag, props = {}, ...children) {
  const node = document.createElement(tag);
  for (const [key, value] of Object.entries(props || {})) {
    if (value === undefined || value === null || value === false) continue;
    if (key === "class") node.className = value;
    else if (key === "text") node.textContent = String(value);
    else if (key === "html") node.innerHTML = String(value);
    else if (key === "attrs") {
      for (const [name, raw] of Object.entries(value)) {
        if (raw === undefined || raw === null || raw === false) continue;
        node.setAttribute(name, raw === true ? "" : String(raw));
      }
    } else if (key === "on") {
      for (const [type, handler] of Object.entries(value)) {
        if (typeof handler === "function") node.addEventListener(type, handler);
      }
    } else if (key === "dataset") {
      Object.assign(node.dataset, value);
    } else if (key === "style" && typeof value === "object") {
      Object.assign(node.style, value);
    } else if (key in node) {
      try {
        node[key] = value;
      } catch {
        node.setAttribute(key, String(value));
      }
    } else {
      node.setAttribute(key, String(value));
    }
  }
  append(node, children);
  return node;
}

export function append(node, children) {
  for (const child of (children || []).flat(Infinity)) {
    if (child === undefined || child === null || child === false) continue;
    node.append(child instanceof Node ? child : document.createTextNode(String(child)));
  }
  return node;
}

export function clear(node) {
  while (node && node.firstChild) node.removeChild(node.firstChild);
  return node;
}

export function setChildren(node, ...children) {
  clear(node);
  append(node, children);
  return node;
}

export function escapeHtml(value) {
  return String(value ?? "")
    .replaceAll("&", "&amp;")
    .replaceAll("<", "&lt;")
    .replaceAll(">", "&gt;")
    .replaceAll('"', "&quot;")
    .replaceAll("'", "&#39;");
}

export function debounce(fn, wait = 120) {
  let timer = 0;
  return (...args) => {
    window.clearTimeout(timer);
    timer = window.setTimeout(() => fn(...args), wait);
  };
}

// ── formatting ──────────────────────────────────────────────────────────────

export function fmtNumber(value) {
  const number = Number(value);
  return Number.isFinite(number) ? number.toLocaleString("zh-CN") : "—";
}

export function fmtTime(value) {
  if (!value) return "—";
  const date = value instanceof Date ? value : new Date(value);
  if (Number.isNaN(date.getTime())) return String(value);
  const pad = (part) => String(part).padStart(2, "0");
  return `${date.getFullYear()}-${pad(date.getMonth() + 1)}-${pad(date.getDate())} ${pad(
    date.getHours(),
  )}:${pad(date.getMinutes())}:${pad(date.getSeconds())}`;
}

export function fmtAgo(value) {
  if (!value) return "—";
  const date = value instanceof Date ? value : new Date(value);
  if (Number.isNaN(date.getTime())) return String(value);
  const seconds = Math.max(0, Math.round((Date.now() - date.getTime()) / 1000));
  if (seconds < 45) return "刚刚";
  if (seconds < 3600) return `${Math.round(seconds / 60)} 分钟前`;
  if (seconds < 86400) return `${Math.round(seconds / 3600)} 小时前`;
  return `${Math.round(seconds / 86400)} 天前`;
}

export function fmtDuration(seconds) {
  const total = Math.max(0, Number(seconds) || 0);
  if (total < 60) return `${Math.round(total)} 秒`;
  if (total < 3600) return `${Math.floor(total / 60)} 分 ${Math.round(total % 60)} 秒`;
  const hours = Math.floor(total / 3600);
  const minutes = Math.floor((total % 3600) / 60);
  return `${hours} 小时 ${minutes} 分`;
}

export function hashHue(seed) {
  let hash = 0;
  const text = String(seed || "");
  for (let index = 0; index < text.length; index += 1) {
    hash = (hash * 31 + text.charCodeAt(index)) % 360;
  }
  return hash;
}

export function iconBadge(title, seed) {
  const text = String(title || "?").trim();
  const glyph = text ? Array.from(text)[0].toUpperCase() : "?";
  const badge = el("span", { class: "icon-letter", text: glyph, attrs: { "aria-hidden": "true" } });
  badge.style.setProperty("--letter-hue", String(hashHue(seed || text)));
  return badge;
}

// ── plugin identity icon (baseui 0.8.1 / plugin-api.md §2 `icon`) ───────────

/** Built-in glyph names a plugin may reference instead of shipping an image. */
const PLUGIN_ICONS = Object.freeze({
  palette:
    '<svg viewBox="0 0 16 16" width="16" height="16" fill="none" stroke="currentColor" stroke-width="1.35" aria-hidden="true"><path d="M8 1.8a6.2 6.2 0 0 0 0 12.4c1 0 1.5-.7 1.5-1.4 0-.6-.4-1-.4-1.5 0-.6.5-1 1.2-1h.9c1.3 0 2.1-.9 2.1-2.1A6.3 6.3 0 0 0 8 1.8Z" stroke-linejoin="round"/><circle cx="5.4" cy="6" r=".9" fill="currentColor" stroke="none"/><circle cx="8" cy="4.6" r=".9" fill="currentColor" stroke="none"/><circle cx="10.6" cy="6.2" r=".9" fill="currentColor" stroke="none"/></svg>',
  layout:
    '<svg viewBox="0 0 16 16" width="16" height="16" fill="none" stroke="currentColor" stroke-width="1.35" aria-hidden="true"><rect x="2" y="2.4" width="12" height="11.2" rx="1.5"/><path d="M6.2 2.4v11.2M6.2 6.3h7.8"/></svg>',
  window:
    '<svg viewBox="0 0 16 16" width="16" height="16" fill="none" stroke="currentColor" stroke-width="1.35" aria-hidden="true"><rect x="1.8" y="2.6" width="12.4" height="10.8" rx="1.6"/><path d="M1.8 5.6h12.4"/><circle cx="4" cy="4.1" r=".7" fill="currentColor" stroke="none"/></svg>',
  tray:
    '<svg viewBox="0 0 16 16" width="16" height="16" fill="none" stroke="currentColor" stroke-width="1.35" aria-hidden="true"><path d="M2 9.2h3l1 1.8h4l1-1.8h3" stroke-linejoin="round"/><path d="M2 9.2V12a1.2 1.2 0 0 0 1.2 1.2h9.6A1.2 1.2 0 0 0 14 12V9.2M4.2 6.3 8 2.8l3.8 3.5" stroke-linecap="round"/></svg>',
  plugin:
    '<svg viewBox="0 0 16 16" width="16" height="16" fill="none" stroke="currentColor" stroke-width="1.35" aria-hidden="true"><path d="M6 2.2v1.6a1.8 1.8 0 0 0 3.6 0V2.2h2.2v2.2a1.8 1.8 0 0 0 0 3.6h2v5.8h-3.4v-2a1.8 1.8 0 1 0-3.6 0v2H2.2V6.6h2a1.8 1.8 0 0 0 0-3.6V2.2Z" stroke-linejoin="round"/></svg>',
});

/**
 * The identity glyph for a plugin record: a registered same-origin image, one
 * of the builtin icon names, or the letter fallback used before 0.8.1.
 *
 * @param {string} title display name (letter fallback)
 * @param {string} seed stable id (hue)
 * @param {string|null|undefined} icon `/assets/...` path or builtin name
 */
export function pluginIcon(title, seed, icon) {
  const raw = typeof icon === "string" ? icon.trim() : "";
  if (raw.startsWith("/")) {
    const wrapper = el("span", { class: "plugin-icon", attrs: { "aria-hidden": "true" } });
    const image = el("img", { attrs: { src: raw, alt: "", loading: "lazy" } });
    image.addEventListener(
      "error",
      () => {
        console.warn("[trellis] plugin icon failed to load", raw);
        wrapper.replaceChildren(iconBadge(title, seed));
      },
      { once: true },
    );
    wrapper.append(image);
    return wrapper;
  }
  if (PLUGIN_ICONS[raw]) {
    return el("span", {
      class: "plugin-icon plugin-icon--builtin",
      attrs: { "aria-hidden": "true" },
      html: PLUGIN_ICONS[raw],
    });
  }
  return el(
    "span",
    { class: "plugin-icon", attrs: { "aria-hidden": "true" } },
    iconBadge(title, seed),
  );
}

// ── toasts ─────────────────────────────────────────────────────────────────

const MAX_TOASTS = 4;

export function toast(message, { tone = "info", detail = "", timeout = 4400 } = {}) {
  const root = qs("#toasts");
  if (!root) return () => {};
  const node = el(
    "div",
    { class: "toast", dataset: { tone }, attrs: { role: "status" } },
    el("span", { class: "toast__icon", attrs: { "aria-hidden": "true" } }),
    el(
      "div",
      {},
      el("div", { class: "toast__message", text: message }),
      detail ? el("div", { class: "toast__detail", text: detail }) : null,
    ),
  );
  let timer = 0;
  const dismiss = () => {
    window.clearTimeout(timer);
    node.remove();
  };
  node.addEventListener("click", dismiss);
  root.append(node);
  while (root.children.length > MAX_TOASTS) root.firstElementChild?.remove();
  if (timeout > 0) timer = window.setTimeout(dismiss, timeout);
  return dismiss;
}

export function toastError(error, fallback = "操作失败") {
  const detail = explainError(error);
  toast(fallback, { tone: "danger", detail, timeout: 6500 });
  if (error?.code) console.warn("[trellis]", error.code, error.details ?? "");
}

// ── clipboard ───────────────────────────────────────────────────────────────

/** Copy text through the async clipboard API (localhost is a secure context). */
export async function copyText(text) {
  if (navigator.clipboard && typeof navigator.clipboard.writeText === "function") {
    await navigator.clipboard.writeText(text);
    return;
  }
  throw new Error("clipboard unavailable");
}

// ── path rows (POST /api/shell/open, http-api.md §6.3) ─────────────────────

/** Keep both ends of a long path; the middle is what a narrow column can lose. */
export function middleTruncate(text, limit = 52) {
  const value = String(text || "");
  if (value.length <= limit || limit < 8) return value;
  const head = Math.ceil((limit - 1) / 2);
  const tail = limit - 1 - head;
  return `${value.slice(0, head)}…${value.slice(value.length - tail)}`;
}

/**
 * A path as one compact, copyable unit.
 *
 * The full path lives in the `title` (hover) and is copied on click; the visible
 * text keeps both ends so a truncated row still reads like a real path.
 */
export function pathValue(path, { limit = 44 } = {}) {
  const full = String(path || "");
  const button = el(
    "button",
    {
      class: "path-value",
      type: "button",
      attrs: { title: full, "data-path": full, "aria-label": `复制路径：${full}` },
    },
    el("code", { class: "code", text: middleTruncate(full, limit) }),
  );
  button.addEventListener("click", async () => {
    try {
      await copyText(full);
      toast("已复制路径", { tone: "ok", detail: middleTruncate(full, 80) });
    } catch (error) {
      console.warn("[trellis] clipboard unavailable", error);
      toast("复制失败，请手动选择路径", { tone: "warn", detail: full });
    }
  });
  return button;
}

/** One folder glyph = one documented semantic: reveal the target in its folder. */
export function pathRevealButton(key, { onError = null } = {}) {
  return el("button", {
    class: "icon-btn path-reveal",
    type: "button",
    attrs: { title: "在文件夹中显示", "aria-label": "在文件夹中显示", "data-path-action": "reveal" },
    html: '<svg viewBox="0 0 16 16" width="15" height="15" fill="none" stroke="currentColor" stroke-width="1.4" aria-hidden="true"><path d="M1.8 4.2h4l1.3 1.5h7.1v7.1a1 1 0 0 1-1 1H2.8a1 1 0 0 1-1-1V4.2Z" stroke-linejoin="round"/><path d="M1.8 6.2h12.4" stroke-linecap="round"/></svg>',
    on: {
      click: async (event) => {
        const button = event.currentTarget;
        button.disabled = true;
        try {
          await api.openPath(key, "reveal");
        } catch (error) {
          const detail = explainOpenError(error);
          if (typeof onError === "function") onError(error, "reveal");
          else toast("无法在文件夹中显示", { tone: "warn", detail, timeout: 6500 });
        } finally {
          button.disabled = false;
        }
      },
    },
  });
}

/**
 * The complete directory row content: copyable path + (for documented keys) the
 * single reveal glyph. Arbitrary paths cannot go through ``/api/shell/open``
 * (enum keys only), so they keep the copy affordance and lose the glyph.
 */
export function pathActions({ key = null, path = "", limit = 44 } = {}) {
  return el(
    "span",
    { class: "path-actions" },
    pathValue(path, { limit }),
    key ? pathRevealButton(key) : null,
  );
}

// ── modal ──────────────────────────────────────────────────────────────────

export function openModal({
  title,
  description = "",
  body = null,
  actions = [],
  wide = false,
  initialFocus = null,
  onClose = null,
  dismissible = true,
} = {}) {
  const root = qs("#modal-root");
  const backdrop = el("div", { class: "modal-backdrop" });
  const modal = el("div", {
    class: `modal${wide ? " modal--wide" : ""}`,
    attrs: { role: "dialog", "aria-modal": "true", "aria-label": title || "对话框" },
  });
  const bodyNode = el("div", { class: "modal__body" });
  append(bodyNode, [body]);

  let closed = false;
  let dismiss = () => {};

  const head = el(
    "div",
    { class: "modal__head" },
    el(
      "div",
      {},
      el("div", { class: "modal__title", text: title || "" }),
      description ? el("div", { class: "modal__desc", text: description }) : null,
    ),
    el(
      "button",
      {
        class: "icon-btn",
        type: "button",
        attrs: { "aria-label": "关闭对话框" },
        text: "✕",
        on: { click: () => dismiss() },
      },
    ),
  );

  const foot = el("div", { class: "modal__foot" });
  dismiss = () => {
    if (closed) return;
    closed = true;
    document.removeEventListener("keydown", onKey, true);
    backdrop.remove();
    if (typeof onClose === "function") onClose();
  };
  const onKey = (event) => {
    if (event.key !== "Escape") return;
    event.stopPropagation();
    event.preventDefault();
    dismiss();
  };

  for (const action of actions) {
    const button = el("button", {
      class: `btn ${action.className || "btn--ghost"}`,
      type: action.type || "button",
      text: action.label,
      attrs: action.attrs || {},
    });
    button.addEventListener("click", async () => {
      if (typeof action.onClick !== "function") {
        dismiss();
        return;
      }
      try {
        const keepOpen = await action.onClick(button);
        if (keepOpen === false) return;
        dismiss();
      } catch (error) {
        toastError(error);
      }
    });
    if (action.primary) button.classList.add("btn--primary");
    foot.append(button);
  }
  if (!actions.length) {
    foot.append(
      el("button", { class: "btn btn--ghost", type: "button", text: "关闭", on: { click: () => dismiss() } }),
    );
  }

  modal.append(head, bodyNode, foot);
  backdrop.append(modal);
  root.append(backdrop);
  document.addEventListener("keydown", onKey, true);
  if (dismissible) {
    backdrop.addEventListener("mousedown", (event) => {
      if (event.target === backdrop) dismiss();
    });
  }
  const focusTarget =
    initialFocus ||
    bodyNode.querySelector("input:not([type=hidden]), select, textarea, button") ||
    foot.querySelector("button");
  window.setTimeout(() => focusTarget?.focus?.(), 30);

  return { close: dismiss, body: bodyNode, footer: foot, modal, backdrop };
}

export function confirmDialog({
  title = "确认操作",
  message = "",
  confirmLabel = "确认",
  cancelLabel = "取消",
  danger = false,
} = {}) {
  return new Promise((resolve) => {
    let settled = false;
    const finish = (value) => {
      if (settled) return;
      settled = true;
      resolve(value);
    };
    openModal({
      title,
      body: el("p", { class: "muted", text: message }),
      onClose: () => finish(false),
      actions: [
        { label: cancelLabel, onClick: () => finish(false) },
        {
          label: confirmLabel,
          className: danger ? "btn--danger" : "btn--primary",
          primary: !danger,
          onClick: () => finish(true),
        },
      ],
    });
  });
}

// ── states ─────────────────────────────────────────────────────────────────

export function emptyState({ title, hint = "", action = null } = {}) {
  return el(
    "div",
    { class: "empty" },
    el("div", { class: "empty__title", text: title }),
    hint ? el("p", { class: "empty__hint", text: hint }) : null,
    action,
  );
}

export function errorState(error, { onRetry = null } = {}) {
  const code = error?.code || "network_error";
  const node = el(
    "div",
    { class: "error-state", attrs: { role: "alert" } },
    el("div", { class: "error-state__title", text: "无法加载" }),
    el("span", { class: "error-state__code", text: code }),
    el("p", { class: "error-state__detail", text: explainError(error) }),
  );
  if (onRetry) {
    node.append(
      el("button", { class: "btn btn--ghost btn--sm", type: "button", text: "重试", on: { click: onRetry } }),
    );
  }
  return node;
}

export function loadingState(label = "正在载入…") {
  return el(
    "div",
    { class: "empty" },
    el("span", { class: "spinner", attrs: { "aria-hidden": "true" } }),
    el("div", { class: "empty__hint", text: label }),
  );
}

export function badge(text, tone = "") {
  return el("span", { class: `badge${tone ? ` badge--${tone}` : ""}`, text: text });
}

export const STATE_TONES = {
  active: "ok",
  overridden: "warn",
  disabled: "",
  failed: "danger",
  waiting: "accent",
  applying: "accent",
  reloading: "accent",
};

export function stateBadge(state, label = null) {
  return badge(label || String(state || "unknown"), STATE_TONES[state] || "");
}

// ── storage ────────────────────────────────────────────────────────────────

export function readStore(key, fallback = null) {
  try {
    const raw = window.localStorage.getItem(key);
    if (raw === null) return fallback;
    return JSON.parse(raw);
  } catch {
    return fallback;
  }
}

export function writeStore(key, value) {
  try {
    if (value === undefined || value === null) window.localStorage.removeItem(key);
    else window.localStorage.setItem(key, JSON.stringify(value));
  } catch {
    /* private mode / quota: preferences are a nicety, never a failure */
  }
}
