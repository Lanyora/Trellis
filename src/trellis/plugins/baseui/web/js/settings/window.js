/* 设置窗口壳（baseui 0.5.0）— 窗口 chrome、分区导航 roving、焦点陷阱、开关与分区派发。
 *
 * Contract:
 *   createSettingsWindow({ root, sections, open?, close?, isOpen?,
 *                          onThemeChange?, onChanged? })
 *     root            — the `#settings-window` element (chrome in index.html)
 *     sections        — [{ id, title, icon }] in nav order
 *     open/close      — shell hooks invoked after open/close
 *     isOpen          — optional visibility predicate (defaults to the DOM)
 *     onThemeChange   — (themeId, mode) => void; shell reloads /api/theme.css
 *     onChanged       — () => void; shell refreshes health/widgets state
 *   returns { open, close, isOpen, selectSection, setSectionContent,
 *             registerSection, currentSection, sections, destroy }
 *
 *   分区持久化（0.5.0）：`trellis.settings.section` 记录最后一次成功打开的分区，
 *   读取时按当前分区列表白名单校验，非法/过期值回退首个分区；显式
 *   `open(sectionId)` 优先。只持久化分区，不持久化滚动位置。
 *
 * 分区内容由 ./sections/* 提供，经 SECTION_BUILDERS 派发；依赖方向单向：
 * window.js → sections/* → helpers.js + ui.js/api.js/schema-form.js/boot.js。 */

import { sectionHead } from "./helpers.js";
import { mountAppearance } from "./sections/appearance.js";
import { mountPlugins } from "./sections/plugins.js";
import { mountPanels } from "./sections/panels.js";
import { mountSystem } from "./sections/system.js";
import { clear, confirmDialog, el, readStore, writeStore } from "../ui.js";

/** 16px inline icons for the section list (no external .svg, no sprite file). */
const ICONS = Object.freeze({
  appearance:
    '<svg viewBox="0 0 16 16" width="16" height="16" fill="none" stroke="currentColor" stroke-width="1.4" aria-hidden="true"><circle cx="8" cy="8" r="3"/><path d="M8 1.4v1.7M8 12.9v1.7M1.4 8h1.7M12.9 8h1.7M3.3 3.3l1.2 1.2M11.5 11.5l1.2 1.2M12.7 3.3l-1.2 1.2M4.5 11.5l-1.2 1.2" stroke-linecap="round"/></svg>',
  search:
    '<svg viewBox="0 0 16 16" width="16" height="16" fill="none" stroke="currentColor" stroke-width="1.4" aria-hidden="true"><circle cx="7" cy="7" r="4.2"/><path d="m10.4 10.4 3.1 3.1" stroke-linecap="round"/></svg>',
  folders:
    '<svg viewBox="0 0 16 16" width="16" height="16" fill="none" stroke="currentColor" stroke-width="1.4" aria-hidden="true"><path d="M2 4.6c0-.6.5-1.1 1.1-1.1h2.7l1.2 1.4h4.9c.6 0 1.1.5 1.1 1.1v5.4c0 .6-.5 1.1-1.1 1.1H3.1c-.6 0-1.1-.5-1.1-1.1V4.6Z"/></svg>',
  browsers:
    '<svg viewBox="0 0 16 16" width="16" height="16" fill="none" stroke="currentColor" stroke-width="1.4" aria-hidden="true"><circle cx="8" cy="8" r="6"/><path d="M2 8h12M8 2c1.9 1.7 2.9 3.7 2.9 6S9.9 12.3 8 14c-1.9-1.7-2.9-3.7-2.9-6S6.1 3.7 8 2Z"/></svg>',
  plugins:
    '<svg viewBox="0 0 16 16" width="16" height="16" fill="none" stroke="currentColor" stroke-width="1.4" aria-hidden="true"><rect x="2.6" y="6.2" width="10.8" height="7.2" rx="1.8"/><path d="M5.8 6.2V4.4M10.2 6.2V4.4" stroke-linecap="round"/></svg>',
  panels:
    '<svg viewBox="0 0 16 16" width="16" height="16" fill="none" stroke="currentColor" stroke-width="1.4" aria-hidden="true"><rect x="2" y="2.75" width="5" height="5" rx="1"/><rect x="9" y="2.75" width="5" height="5" rx="1"/><rect x="2" y="9.25" width="5" height="5" rx="1"/><rect x="9" y="9.25" width="5" height="5" rx="1"/></svg>',
  system:
    '<svg viewBox="0 0 16 16" width="16" height="16" fill="none" stroke="currentColor" stroke-width="1.4" aria-hidden="true"><rect x="1.8" y="2.8" width="12.4" height="8.6" rx="1.5"/><path d="M5.2 14h5.6M8 11.4V14"/></svg>',
});

const DEFAULT_ICON = ICONS.system;

const MODAL_ROOT_ID = "modal-root";

// Persisted section preference (baseui 0.5.0). Values are always validated
// against the live section list on read: a stale/renamed id falls back to the
// first section instead of opening an empty window. Scroll position is NOT
// persisted (out of scope).
const SETTINGS_SECTION_STORE_KEY = "trellis.settings.section";

const FOCUSABLE =
  'a[href], button:not([disabled]), input:not([disabled]), select:not([disabled]), textarea:not([disabled]), [tabindex]:not([tabindex="-1"])';

// ── generic helpers ─────────────────────────────────────────────────────────

function focusables(node) {
  return Array.from(node.querySelectorAll(FOCUSABLE)).filter(
    (item) => item.offsetParent !== null || item === document.activeElement,
  );
}

function normalizeSections(sections) {
  const list = Array.isArray(sections) ? sections : [];
  const seen = new Set();
  const result = [];
  for (const raw of list) {
    if (!raw || typeof raw !== "object") continue;
    const id = typeof raw.id === "string" ? raw.id.trim() : "";
    if (!id || seen.has(id)) continue;
    seen.add(id);
    result.push(
      Object.freeze({
        id,
        title:
          typeof raw.title === "string" && raw.title.trim() ? raw.title.trim() : id,
        icon: typeof raw.icon === "string" && raw.icon.trim() ? raw.icon.trim() : null,
      }),
    );
  }
  return result;
}

// ── section registry ───────────────────────────────────────────────────────

const SECTION_BUILDERS = Object.freeze({
  appearance: mountAppearance,
  plugins: mountPlugins,
  panels: mountPanels,
  system: mountSystem,
});

// ── window factory ─────────────────────────────────────────────────────────

/**
 * @param {{
 *   root: HTMLElement,
 *   sections?: Array<{id: string, title: string, icon?: string}>,
 *   open?: ((sectionId: string) => void) | null,
 *   close?: (() => void) | null,
 *   isOpen?: (() => boolean) | null,
 *   onThemeChange?: ((themeId: string, mode: string) => void) | null,
 *   onBackgroundChange?: ((prefs: object) => void) | null,
 *   onChanged?: (() => void) | null,
 *   sectionModules?: Map<string, {mount?: Function}> | null,
 * }} options
 */
export function createSettingsWindow({
  root,
  sections = [],
  open: onOpen = null,
  close: onClose = null,
  isOpen: stateProvider = null,
  onThemeChange = null,
  onBackgroundChange = null,
  onChanged = null,
  sectionModules = null,
} = {}) {
  if (!(root instanceof HTMLElement)) {
    throw new Error("createSettingsWindow 需要 #settings-window 根元素");
  }
  const doc = root.ownerDocument;
  const nav = root.querySelector("#settings-nav");
  const panel = root.querySelector("#settings-panel");
  const closeButton = root.querySelector("#settings-close");
  const backdrop = doc.getElementById("settings-backdrop");
  if (!nav || !panel) {
    throw new Error("settings-window 结构不完整：缺少 #settings-nav / #settings-panel");
  }

  const list = normalizeSections(sections);
  // Restore the last section before the nav renders: an explicit `open(id)`
  // still wins, but a bare `open()` reopens where the user left off.
  const storedSection = readStore(SETTINGS_SECTION_STORE_KEY, null);
  const initialSection =
    typeof storedSection === "string" && list.some((section) => section.id === storedSection)
      ? storedSection
      : null;
  /** @type {Map<string, {container: HTMLElement, state: {reload?: Function, isDirty?: Function}}>} */
  const mounted = new Map();
  let currentId = null;
  let lastOpened = initialSection || list[0]?.id || null;
  let previousFocus = null;
  let listening = false;

  const ctx = {
    themeChanged: (themeId, mode) => {
      if (typeof onThemeChange === "function") onThemeChange(themeId, mode);
    },
    backgroundChanged: (prefs) => {
      if (typeof onBackgroundChange === "function") onBackgroundChange(prefs);
    },
    refreshShell: () => {
      if (typeof onChanged === "function") onChanged();
    },
    // Page-level refresh hook for operations that change the UI provider
    // (workbench reload_required). Kept injectable so section tests can observe
    // it without navigating jsdom.
    reloadPage: () => {
      window.location.reload();
    },
  };

  const sectionById = (id) => list.find((section) => section.id === id) || null;

  function sectionContainer(id) {
    return panel.querySelector(`[data-settings-section="${CSS.escape(String(id))}"]`);
  }

  function ensureContainer(id) {
    const existing = sectionContainer(id);
    if (existing) return existing;
    const node = el("section", {
      class: "settings-section",
      dataset: { settingsSection: String(id) },
      attrs: { id: `settings-section-${id}` },
    });
    panel.append(node);
    return node;
  }

  function ensureMounted(section) {
    const existing = mounted.get(section.id);
    if (existing) return existing;
    const container = ensureContainer(section.id);
    // Integration packages (Trellis-work) ship their section body as a same-origin
    // ES module preloaded by app.js: `mount(root, ctx)` fills the container.
    const module = sectionModules?.get?.(section.id) || null;
    const dynamicMount =
      typeof module?.mount === "function"
        ? module.mount
        : typeof module?.default?.mount === "function"
          ? module.default.mount
          : null;
    const builder = SECTION_BUILDERS[section.id];
    let state;
    if (dynamicMount) {
      state = dynamicMount(container, ctx) || {};
    } else if (typeof builder === "function") {
      state = builder(container, ctx) || {};
    } else {
      container.append(sectionHead(section.title, "该分区暂未实现。"));
      state = { reload: async () => {}, isDirty: () => false };
    }
    const entry = { container, state };
    mounted.set(section.id, entry);
    return entry;
  }

  function isOpen() {
    if (typeof stateProvider === "function") return Boolean(stateProvider());
    return !root.hidden;
  }

  function hasModalOpen() {
    const modalRoot = doc.getElementById(MODAL_ROOT_ID);
    return Boolean(modalRoot && modalRoot.childElementCount);
  }

  function focusRow(id) {
    nav
      .querySelector(`.settings-nav__item[data-section-id="${CSS.escape(String(id))}"]`)
      ?.focus?.();
  }

  function markNav() {
    for (const item of nav.querySelectorAll(".settings-nav__item")) {
      const selected = item.dataset.sectionId === currentId;
      if (selected) item.setAttribute("aria-current", "page");
      else item.removeAttribute("aria-current");
    }
  }

  async function selectSection(sectionId, { focus = false, force = false } = {}) {
    const section = sectionById(sectionId);
    if (!section) return false;
    if (section.id === currentId && mounted.has(section.id)) {
      if (focus) focusRow(section.id);
      return true;
    }
    const previousId = currentId;
    const previous = previousId ? mounted.get(previousId) : null;
    if (!force && previous?.state?.isDirty?.()) {
      const confirmed = await confirmDialog({
        title: "放弃未保存的更改？",
        message: "切换到其它设置分区会丢弃当前分区尚未保存的修改。",
        confirmLabel: "放弃更改",
        danger: true,
      });
      if (!confirmed) return false;
      // Discard for real: unmount the abandoned body so re-entering it rebuilds
      // from the API instead of showing edits the user just agreed to drop.
      previous.container.hidden = true;
      clear(previous.container);
      mounted.delete(previousId);
    }
    currentId = section.id;
    lastOpened = section.id;
    markNav();
    for (const [id, entry] of mounted) entry.container.hidden = id !== currentId;
    panel.scrollTop = 0;
    const entry = ensureMounted(section);
    entry.container.hidden = false;
    if (!entry.state?.isDirty?.()) {
      try {
        await entry.state?.reload?.();
      } catch (error) {
        console.error(`[trellis] settings section ${section.id} failed`, error);
      }
    }
    if (focus) focusRow(section.id);
    // Only a completed switch is persisted: a cancelled dirty-guard returns
    // above and must not rewrite the preference.
    writeStore(SETTINGS_SECTION_STORE_KEY, section.id);
    return true;
  }

  function renderNav() {
    clear(nav);
    for (const section of list) {
      const icon = el("span", { class: "settings-nav__icon", attrs: { "aria-hidden": "true" } });
      icon.innerHTML = ICONS[section.icon] || DEFAULT_ICON;
      const item = el(
        "button",
        {
          class: "settings-nav__item",
          type: "button",
          dataset: { sectionId: section.id },
          attrs: { title: section.title },
        },
        icon,
        el("span", { class: "settings-nav__label", text: section.title }),
      );
      item.addEventListener("click", () => {
        selectSection(section.id)
          .then((ok) => {
            if (ok) return;
            const selected = nav.querySelector('.settings-nav__item[aria-current="page"]');
            selected?.focus?.();
          })
          .catch((error) => console.error("[trellis] settings nav failed", error));
      });
      nav.append(item);
    }
    markNav();
  }

  function onKeyDown(event) {
    if (!isOpen()) return;
    // A confirm/editor modal stacked over the window owns Escape and the focus
    // ring; the settings window must not trap keys while it is open.
    if (hasModalOpen()) return;
    if (event.key === "Escape") {
      event.preventDefault();
      event.stopPropagation();
      close();
      return;
    }
    if (event.key === "Tab") {
      const items = focusables(root);
      if (!items.length) {
        event.preventDefault();
        panel.focus?.();
        return;
      }
      const first = items[0];
      const last = items[items.length - 1];
      const active = doc.activeElement;
      if (!root.contains(active)) {
        event.preventDefault();
        (event.shiftKey ? last : first).focus();
        return;
      }
      if (event.shiftKey && active === first) {
        event.preventDefault();
        last.focus();
      } else if (!event.shiftKey && active === last) {
        event.preventDefault();
        first.focus();
      }
      return;
    }
    // Roving list navigation inside the section list (reference behaviour).
    if (event.key === "ArrowDown" || event.key === "ArrowUp") {
      if (!nav.contains(event.target)) return;
      const rows = Array.from(nav.querySelectorAll(".settings-nav__item"));
      if (!rows.length) return;
      const index = rows.indexOf(doc.activeElement);
      const delta = event.key === "ArrowDown" ? 1 : -1;
      const next = rows[(index + delta + rows.length) % rows.length];
      if (!next) return;
      event.preventDefault();
      const previousRow = rows[index];
      selectSection(next.dataset.sectionId, { focus: true })
        .then((ok) => {
          if (!ok) previousRow?.focus?.();
        })
        .catch((error) => console.error("[trellis] settings roving failed", error));
    }
  }

  function startListening() {
    if (listening) return;
    listening = true;
    doc.addEventListener("keydown", onKeyDown, true);
  }

  function stopListening() {
    if (!listening) return;
    listening = false;
    doc.removeEventListener("keydown", onKeyDown, true);
  }

  function restoreFocus() {
    const target = previousFocus;
    previousFocus = null;
    if (target && target.isConnected && typeof target.focus === "function") {
      try {
        target.focus({ preventScroll: true });
      } catch {
        /* focus is a nicety: a detached trigger must never throw */
      }
    }
  }

  function open(sectionId) {
    if (isOpen()) {
      if (sectionId) {
        selectSection(sectionId).catch((error) =>
          console.error("[trellis] settings section switch failed", error),
        );
      }
      return true;
    }
    previousFocus = doc.activeElement instanceof HTMLElement ? doc.activeElement : null;
    if (sectionId && sectionById(sectionId)) lastOpened = sectionId;
    root.hidden = false;
    if (backdrop) backdrop.hidden = false;
    doc.documentElement.dataset.settings = "open";
    startListening();
    const target = sectionById(lastOpened) ? lastOpened : list[0]?.id || null;
    if (target) {
      selectSection(target).catch((error) =>
        console.error("[trellis] settings open failed", error),
      );
      focusRow(target);
    } else {
      clear(panel).append(
        el("p", { class: "settings-empty", text: "没有可用的设置分区。" }),
      );
      closeButton?.focus?.();
    }
    if (typeof onOpen === "function") onOpen(currentId);
    return true;
  }

  function close() {
    if (!isOpen()) return false;
    stopListening();
    root.hidden = true;
    if (backdrop) backdrop.hidden = true;
    delete doc.documentElement.dataset.settings;
    if (currentId) lastOpened = currentId;
    // Closing is a deliberate finish point: persist whichever section was last
    // shown (also covers `open()` → immediate close without a reload race).
    if (lastOpened) writeStore(SETTINGS_SECTION_STORE_KEY, lastOpened);
    currentId = null;
    restoreFocus();
    if (typeof onClose === "function") onClose();
    return true;
  }

  function setSectionContent(sectionId, node) {
    const section = sectionById(sectionId);
    if (!section) return false;
    const container = ensureContainer(section.id);
    if (node === null || node === undefined) {
      mounted.delete(section.id);
      container.hidden = true;
      return true;
    }
    if (!(node instanceof HTMLElement)) {
      throw new Error("setSectionContent 需要 HTMLElement 或 null");
    }
    clear(container);
    container.append(node);
    mounted.set(section.id, {
      container,
      state: { reload: async () => {}, isDirty: () => false },
    });
    if (currentId === section.id) {
      void selectSection(section.id, { force: true });
    }
    return true;
  }

  function registerSection(spec) {
    const added = normalizeSections([spec])[0];
    if (!added || sectionById(added.id)) return null;
    list.push(added);
    renderNav();
    return added;
  }

  const onCloseClick = () => close();
  const onBackdropDown = (event) => {
    if (event.target === backdrop) close();
  };

  renderNav();
  closeButton?.addEventListener("click", onCloseClick);
  backdrop?.addEventListener("mousedown", onBackdropDown);

  return Object.freeze({
    root,
    open,
    close,
    isOpen,
    selectSection: (sectionId) => selectSection(sectionId),
    setSectionContent,
    registerSection,
    currentSection: () => currentId || lastOpened,
    sections: () => list.map((section) => ({ ...section })),
    destroy() {
      stopListening();
      closeButton?.removeEventListener("click", onCloseClick);
      backdrop?.removeEventListener("mousedown", onBackdropDown);
      for (const [, entry] of mounted) {
        try {
          entry.state?.destroy?.();
        } catch (error) {
          console.error("[trellis] settings section teardown failed", error);
        }
        entry.container.remove?.();
      }
      mounted.clear();
      root.hidden = true;
      if (backdrop) backdrop.hidden = true;
      delete doc.documentElement.dataset.settings;
    },
  });
}
