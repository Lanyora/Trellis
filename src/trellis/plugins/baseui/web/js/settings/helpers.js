/* 设置窗口 7 个分区共享的 DOM / 表单 helpers（baseui 0.5.0 从 settings-window.js 拆出）。
 * 依赖方向：本文件只依赖 ui.js / api.js，不引用任何分区模块。 */

import { explainError } from "../api.js";
import { clear, el, errorState, loadingState, toast } from "../ui.js";

const ITEM_KINDS = Object.freeze(["app", "url", "file", "script", "command"]);

export function sectionHead(title, description, action = null) {
  return el(
    "div",
    { class: "settings-section__head" },
    el(
      "div",
      { class: "settings-section__heading" },
      el("h3", { class: "settings-section__title", text: title }),
      description ? el("p", { class: "settings-section__desc", text: description }) : null,
    ),
    action,
  );
}

export function groupBlock(title, children, { description = "", action = null } = {}) {
  return el(
    "section",
    { class: "settings-group" },
    el(
      "div",
      { class: "settings-group__head" },
      el(
        "div",
        { class: "settings-group__heading" },
        el("h4", { class: "settings-group__title", text: title }),
        description ? el("p", { class: "settings-group__desc", text: description }) : null,
      ),
      action,
    ),
    el("div", { class: "settings-rows" }, ...(Array.isArray(children) ? children : [children])),
  );
}

export function row({ label, description = "", control = null, body = null }) {
  const main = el(
    "div",
    { class: "settings-row__main" },
    el("div", { class: "settings-row__label", text: label }),
    description ? el("p", { class: "settings-row__desc", text: description }) : null,
  );
  if (body) {
    return el(
      "div",
      { class: "settings-row settings-row--block" },
      main,
      el("div", { class: "settings-row__body" }, body),
    );
  }
  return el(
    "div",
    { class: "settings-row" },
    main,
    el("div", { class: "settings-row__control" }, control),
  );
}

export function inputField(labelText, control, hint = "", { required = false } = {}) {
  return el(
    "div",
    { class: "field" },
    el("label", { class: "field__label", text: required ? `${labelText} *` : labelText }),
    control,
    hint ? el("div", { class: "field__hint", text: hint }) : null,
  );
}

export function switchControl(labelText, checked) {
  const input = el("input", { type: "checkbox", checked: Boolean(checked) });
  const node = el(
    "label",
    { class: "switch" },
    input,
    el("span", { class: "switch__track", attrs: { "aria-hidden": "true" } }),
    labelText ? el("span", { text: labelText }) : null,
  );
  return { node, input };
}

export function kindPicker(kinds, onChange) {
  const selected = new Set((Array.isArray(kinds) ? kinds : []).map(String));
  const group = el("div", {
    class: "kind-picker",
    attrs: { role: "group", "aria-label": "类型过滤" },
  });
  for (const kind of ITEM_KINDS) {
    const chip = el("button", {
      class: "chip",
      type: "button",
      text: kind,
      attrs: { "aria-pressed": selected.has(kind) ? "true" : "false" },
    });
    chip.addEventListener("click", () => {
      if (selected.has(kind)) selected.delete(kind);
      else selected.add(kind);
      chip.setAttribute("aria-pressed", selected.has(kind) ? "true" : "false");
      if (typeof onChange === "function") onChange(Array.from(selected));
    });
    group.append(chip);
  }
  return group;
}

export function emptyRow(text) {
  return el("p", { class: "settings-empty", text });
}

export async function fill(target, loader, options = {}) {
  const isCurrent = typeof options?.isCurrent === "function" ? options.isCurrent : null;
  clear(target).append(loadingState("正在载入…"));
  try {
    const node = await loader();
    // A tab switch (or a newer reload) may have started while this request was
    // in flight. Drop the stale result instead of overwriting its content.
    if (isCurrent && !isCurrent()) return null;
    clear(target).append(node);
    return node;
  } catch (error) {
    if (isCurrent && !isCurrent()) return null;
    clear(target).append(
      errorState(error, { onRetry: () => void fill(target, loader, options) }),
    );
    return null;
  }
}

export function fail(title, error) {
  toast(title, { tone: "danger", detail: explainError(error), timeout: 6500 });
  console.warn("[trellis] settings:", error?.code || "error", error?.details ?? "");
}

export function fmt(value) {
  if (value === null || value === undefined || value === "") return "—";
  return String(value);
}
