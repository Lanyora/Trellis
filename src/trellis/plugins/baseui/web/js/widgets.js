/* Slot widgets from `GET /api/webui/widgets` (http-api.md §8.3).
 *
 * A widget is data (html/api) or code (`es_module` exporting mount(el, ctx)).
 * Third-party module URLs are same-origin by contract; the check below makes
 * sure the CSP can never be bypassed by a hostile plugin.
 */

import { api, request } from "./api.js";
import { clear, el, qs } from "./ui.js";

// Widget mount points (mirrors `SLOT_KEYS` in services/webui.py). Setting
// extensions are NOT widgets: they come from `GET /api/webui/settings` and are
// rendered by the settings drawer, so there is deliberately no `settings.panels`
// entry here (U0-c).
const SLOT_SELECTORS = {
  "workspace.top": "#slot-workspace-top",
  "workspace.cards": "#item-grid",
  "sidebar.bottom": "#slot-sidebar-bottom",
};

export class WidgetController {
  constructor() {
    this.widgets = [];
    this.supported = false;
    this._nodes = [];
    this._timers = [];
    this._modules = new Map();
  }

  async load() {
    try {
      const payload = await api.widgets();
      this.supported = Boolean(payload?.supported);
      this.widgets = Array.isArray(payload?.widgets) ? payload.widgets : [];
    } catch (error) {
      this.supported = false;
      this.widgets = [];
      console.info("[trellis] /api/webui/widgets unavailable", error?.code);
    }
    this.render();
  }

  render() {
    this.teardown();
    for (const widget of this.widgets) {
      const selector = SLOT_SELECTORS[widget.slot];
      if (!selector) continue;
      const container = qs(selector);
      if (!container) continue;
      container.hidden = false;
      const node = this.buildWidget(widget);
      container.append(node);
      this._nodes.push(node);
      const body = node.querySelector(".widget__body");
      if (widget.es_module) this.mountModule(widget, body);
      if (widget.api && widget.refresh_ms) this.pollWidget(widget, body);
    }
  }

  buildWidget(widget) {
    const node = el("section", {
      class: "widget",
      dataset: { widgetId: widget.id, slot: widget.slot },
      attrs: { "aria-label": widget.title || widget.id },
    });
    const head = el(
      "div",
      { class: "widget__head" },
      el("div", { class: "widget__title", text: widget.title || widget.id }),
      widget.api ? el("span", { class: "badge", text: "live" }) : null,
    );
    const body = el("div", { class: "widget__body" });
    if (typeof widget.html === "string" && widget.html.length) {
      body.innerHTML = widget.html;
    } else if (!widget.es_module) {
      body.append(el("p", { class: "muted small", text: "该插件未提供内容。" }));
    }
    node.append(head, body);
    return node;
  }

  async mountModule(widget, body) {
    let url;
    try {
      url = new URL(widget.es_module, window.location.href);
    } catch {
      body.append(el("p", { class: "widget__error", text: `无效的模块地址：${widget.es_module}` }));
      return;
    }
    if (url.origin !== window.location.origin) {
      body.append(el("p", { class: "widget__error", text: "模块必须同源，已拒绝加载。" }));
      return;
    }
    try {
      const module = await import(url.href);
      this._modules.set(widget.id, module);
      if (typeof module.mount === "function") {
        await module.mount(body, {
          api,
          request,
          widget,
          slot: widget.slot,
          props: widget.props || {},
        });
      } else {
        body.append(el("p", { class: "widget__error", text: "模块没有导出 mount(el, ctx)。" }));
      }
    } catch (error) {
      console.warn("[trellis] widget module failed", widget.id, error);
      body.append(
        el("p", {
          class: "widget__error",
          text: `模块加载失败：${error?.message || error}`,
        }),
      );
    }
  }

  pollWidget(widget, body) {
    const interval = Math.max(500, Number(widget.refresh_ms) || 5000);
    let stopped = false;
    const tick = async () => {
      if (stopped || document.hidden) return;
      try {
        const data = await request(widget.api);
        const module = this._modules.get(widget.id);
        if (typeof module?.update === "function") module.update(body, data);
        else body.dispatchEvent(new CustomEvent("trellis:data", { detail: data }));
      } catch (error) {
        console.debug("[trellis] widget api failed", widget.id, error?.code);
      }
    };
    const timer = window.setInterval(tick, interval);
    this._timers.push(() => {
      stopped = true;
      window.clearInterval(timer);
    });
    tick();
  }

  teardown() {
    for (const stop of this._timers.splice(0)) {
      try {
        stop();
      } catch {
        /* ignore */
      }
    }
    for (const node of this._nodes.splice(0)) node.remove();
    for (const widget of this.widgets) {
      const module = this._modules.get(widget.id);
      try {
        module?.unmount?.();
      } catch {
        /* ignore */
      }
    }
    this._modules.clear();
  }

  /** Clear a slot (used when the settings drawer closes). */
  static clearSlot(selector) {
    const node = qs(selector);
    if (node) clear(node);
  }
}
