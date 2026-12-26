/* 设置分区：面板（WebUI 设置面板 + 第三方 panel 模块挂载）。 */

import { api } from "../../api.js";
import { renderSchemaForm } from "../../schema-form.js";
import { badge, el, emptyState, iconBadge, toast } from "../../ui.js";
import { fail, fill, groupBlock, sectionHead } from "../helpers.js";

// ── section: extension panels ──────────────────────────────────────────────

export function mountPanels(host, ctx) {
  host.append(sectionHead("面板", "第三方插件提供的设置面板。"));
  const body = el("div", { class: "settings-section__body" });
  host.append(body);
  const reload = () => fill(body, () => panelsNode(ctx, { reload }));
  return { reload, isDirty: () => false };
}

export async function panelsNode(ctx, { reload }) {
  const payload = await api.webuiSettings();
  const panels = Array.isArray(payload?.panels) ? payload.panels : [];
  const wrap = el("div", { class: "settings-groups" });
  if (!payload?.supported) {
    wrap.append(
      el("div", {
        class: "note note--warn",
        text: "当前界面不支持第三方设置面板。",
      }),
    );
  }
  if (!panels.length) {
    wrap.append(
      emptyState({
        title: "没有第三方设置面板",
        hint: "安装提供设置面板的插件后会显示在这里。",
      }),
    );
    return wrap;
  }
  const cards = el("div", { class: "settings-plugins" });
  for (const panel of panels) cards.append(panelCard(panel, ctx, { reload }));
  wrap.append(
    groupBlock("扩展面板", [cards], {
      description: `共 ${panels.length} 个面板；提交由面板自述的 api 端点处理。`,
    }),
  );
  return wrap;
}

function panelCard(panel, ctx, { reload }) {
  const card = el("div", { class: "settings-plugin" });
  card.append(
    el(
      "div",
      { class: "settings-plugin__head" },
      el(
        "span",
        { class: "settings-plugin__icon" },
        iconBadge(panel.title || panel.id, panel.id),
      ),
      el(
        "div",
        { class: "settings-plugin__identity" },
        el(
          "div",
          { class: "settings-plugin__name" },
          el("span", { text: panel.title || panel.id }),
          badge(panel.id, "accent"),
          panel.api ? badge("可写", "ok") : badge("只读"),
        ),
        panel.description
          ? el("p", { class: "settings-row__desc", text: panel.description })
          : null,
      ),
    ),
  );

  const body = el("div", { class: "settings-plugin__panel-body" });
  card.append(body);
  if (typeof panel.html === "string" && panel.html.length) {
    body.append(el("div", { class: "widget__body", html: panel.html }));
  }
  const hasSchema =
    panel.form_schema &&
    typeof panel.form_schema === "object" &&
    Object.keys(panel.form_schema).length > 0;
  if (hasSchema) {
    const form = renderSchemaForm(panel.form_schema, panel.values || {});
    body.append(form.element);
    if (panel.api) {
      const saveButton = el("button", {
        class: "btn btn--primary btn--sm",
        type: "button",
        text: "提交",
      });
      saveButton.addEventListener("click", async () => {
        saveButton.disabled = true;
        try {
          await api.panelSubmit(panel, form.getValues());
          toast(`${panel.title || panel.id} 已提交`, { tone: "ok" });
          if (typeof reload === "function") await reload();
          else saveButton.disabled = false;
        } catch (error) {
          if (error?.code === "config_invalid" && error?.details?.pointer) {
            form.markError(error.details.pointer);
          }
          fail("提交面板失败", error);
          saveButton.disabled = false;
        }
      });
      body.append(
        el(
          "div",
          { class: "settings-actions" },
          saveButton,
        ),
      );
    }
  } else if (!panel.html && !panel.es_module) {
    body.append(el("pre", { class: "code", text: JSON.stringify(panel.values || {}, null, 2) }));
  }
  if (panel.es_module) {
    const moduleHost = el("div", { class: "widget__body" });
    body.append(moduleHost);
    void mountPanelModule(panel, moduleHost);
  }
  return card;
}

async function mountPanelModule(panel, host) {
  try {
    const url = new URL(String(panel.es_module), window.location.href);
    if (url.origin !== window.location.origin) {
      throw new Error("module must be same-origin");
    }
    const module = await import(url.href);
    if (typeof module?.mount !== "function") {
      throw new Error("module does not export mount(root, props)");
    }
    await module.mount(host, { api, panel, values: panel.values || {} });
  } catch (error) {
    host.append(
      el("p", {
        class: "widget__error",
        text: `面板模块加载失败：${error?.message || error}`,
      }),
    );
  }
}
