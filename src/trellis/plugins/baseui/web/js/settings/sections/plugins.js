/* 设置分区：插件与版本（插件卡片网格 + 详情弹层；工作台 / 面板 / 服务覆盖标签页）。
 *
 * 布局（baseui 0.7.0）：插件清单是两列网格卡片（图标 / 名称 / 状态 / 开关 / 一行描述），
 * 窄屏单列；点卡片开详情弹层，里面放完整信息与配置表单。启停开关留在卡片上。
 *
 * Rules encoded here so the section can never forget them:
 *   - plugin config is a full replacement AND CAS-guarded: the `config` +
 *     `config_revision` of the `/api/plugins` snapshot is frozen when the detail
 *     layer opens, the form draft is merged over that baseline and PUT with the
 *     baseline revision (铁律 3); a stale token is reported as a conflict, never
 *     silently overwritten and never replayed;
 *   - the two plugin CAS tokens live in different domains and must not be mixed:
 *     config PUT uses `plugin.config_revision`, toggle uses the global
 *     `disabled_revision` from the same list snapshot;
 *   - every failure branches on `error.code`, never on message text.
 *
 * 面板标签页复用 ./panels.js 的 panelsNode，工作台标签页复用 ./workbenches.js 的
 * workbenchesNode（单向依赖，无环）。 */

import { api, explainError, explainWriteBusy, isConflict, isWriteBusy } from "../../api.js";
import { renderSchemaForm } from "../../schema-form.js";
import {
  badge,
  confirmDialog,
  el,
  emptyState,
  openModal,
  pluginIcon,
  stateBadge,
  toast,
} from "../../ui.js";
import { fail, fill, fmt, sectionHead } from "../helpers.js";
import { panelsNode } from "./panels.js";
import { workbenchesNode } from "./workbenches.js";

const PLUGIN_TABS = Object.freeze([
  Object.freeze({ id: "web", label: "插件" }),
  Object.freeze({ id: "workbenches", label: "工作台" }),
  Object.freeze({ id: "panels", label: "面板" }),
  Object.freeze({ id: "services", label: "服务覆盖" }),
]);

const PLUGIN_STATE_ORDER = Object.freeze({
  failed: 0,
  waiting: 1,
  overridden: 2,
  applying: 3,
  reloading: 3,
  active: 4,
  disabled: 5,
});

/** Human words for the kernel's own vocabulary (raw ids stay in the API/docs). */
const PLUGIN_STATE_LABELS = Object.freeze({
  active: "运行",
  overridden: "被覆盖",
  disabled: "停用",
  failed: "失败",
  waiting: "等待",
  applying: "应用中",
  reloading: "重载中",
});
const CONFIG_LAYER_LABELS = Object.freeze({
  defaults: "默认",
  profile: "配置文件",
  user: "界面保存",
  cli: "启动参数",
});
const SOURCE_LABELS = Object.freeze({
  builtin: "内置",
  entry_point: "安装包",
  directory: "目录插件",
  insert: "附加",
});

const stateLabel = (state) => PLUGIN_STATE_LABELS[state] || String(state || "");

function pluginTitle(plugin) {
  return plugin.name || plugin.id;
}

/** A busy write was rejected before it ran: keep the current UI, but name the holder. */
function notifyWriteBusy(error) {
  const { title, detail } = explainWriteBusy(error);
  toast(title, {
    tone: "warn",
    detail,
    timeout: 6500,
  });
}

// ── section: plugins & version ──────────────────────────────────────────────

export function mountPlugins(host, ctx) {
  host.append(
    sectionHead("插件与版本", "点开卡片可查看详情、启停与编辑配置。"),
  );
  const tabsHost = el("div", {
    class: "settings-tabs",
    attrs: { role: "tablist", "aria-label": "插件分区视图" },
  });
  const panelHost = el("div", {
    class: "settings-section__body",
    attrs: { role: "tabpanel", id: "settings-plugin-tabpanel" },
  });
  host.append(tabsHost, panelHost);

  let activeTab = "web";
  // A slow request from an earlier tab/reload must never overwrite the panel
  // that a newer switch/reload already rendered.
  let loadToken = 0;
  const tabButtons = new Map();
  // 工作台切换失败的内联提示在列表重载后仍要保留（失败后需要刷新插件状态）。
  const workbenchState = { failure: null };

  function syncTabs() {
    for (const [id, button] of tabButtons) {
      button.setAttribute("aria-selected", id === activeTab ? "true" : "false");
    }
  }

  async function loadTab() {
    const token = ++loadToken;
    const tab = activeTab;
    const isCurrent = () => token === loadToken && tab === activeTab;
    if (tab === "panels") {
      await fill(panelHost, () => panelsNode(ctx, { reload: loadTab }), { isCurrent });
      return;
    }
    if (tab === "workbenches") {
      await fill(
        panelHost,
        async () => {
          const payload = await api.workbenches();
          return workbenchesNode(payload, ctx, {
            reload: loadTab,
            state: workbenchState,
            onDismissFailure: () => {
              workbenchState.failure = null;
              void loadTab();
            },
          });
        },
        { isCurrent },
      );
      return;
    }
    await fill(
      panelHost,
      async () => {
        const payload = await api.plugins();
        if (tab === "services") return pluginsServicesNode(payload);
        return pluginsWebNode(payload, ctx, { reloadTab: loadTab });
      },
      { isCurrent },
    );
  }

  async function switchTab(tabId) {
    if (tabId === activeTab) return;
    if (activeTab === "workbenches") workbenchState.failure = null;
    activeTab = tabId;
    syncTabs();
    await loadTab();
  }

  for (const tab of PLUGIN_TABS) {
    const button = el("button", {
      class: "settings-tab",
      type: "button",
      text: tab.label,
      attrs: {
        role: "tab",
        id: `settings-plugin-tab-${tab.id}`,
        "aria-selected": tab.id === activeTab ? "true" : "false",
        "aria-controls": "settings-plugin-tabpanel",
      },
    });
    button.addEventListener("click", () => {
      switchTab(tab.id).catch((error) =>
        console.error("[trellis] settings tab switch failed", error),
      );
    });
    tabButtons.set(tab.id, button);
    tabsHost.append(button);
  }
  syncTabs();

  // 配置表单现在在详情弹层里：关闭弹层即丢弃草稿，分区内部没有"未保存"状态。
  return { reload: loadTab, isDirty: () => false };
}

// ── plugin grid ────────────────────────────────────────────────────────────

function pluginsWebNode(payload, ctx, options) {
  const plugins = Array.isArray(payload?.plugins) ? [...payload.plugins] : [];
  // CAS token 域 B：toggle 的 expected_revision 是全局 disabled 列表的内容 hash，
  // 只能取自本次列表快照的 `disabled_revision`，不能拿某个插件的 config_revision。
  const disabledRevision =
    typeof payload?.disabled_revision === "string" ? payload.disabled_revision : "";
  const cardOptions = { ...options, disabledRevision, plugins };
  const wrap = el("div", { class: "settings-groups" });
  wrap.append(pluginSummary(payload));

  plugins.sort(
    (left, right) =>
      (left.load_order ?? 9999) - (right.load_order ?? 9999) ||
      (PLUGIN_STATE_ORDER[left.state] ?? 9) - (PLUGIN_STATE_ORDER[right.state] ?? 9) ||
      String(left.id).localeCompare(String(right.id)),
  );
  const grid = el("div", { class: "plugin-grid" });
  if (!plugins.length) {
    grid.append(emptyState({ title: "没有可显示的插件" }));
  }
  for (const plugin of plugins) grid.append(pluginCard(plugin, ctx, cardOptions));
  wrap.append(grid);
  return wrap;
}

/** Compact header strip: launcher version + live state counts (no prose). */
function pluginSummary(payload) {
  const counts = payload?.counts || {};
  const strip = el("div", { class: "plugin-summary" });
  strip.append(badge(`启动器 v${payload?.launcher_version || "—"}`, "accent"));
  const tones = {
    active: "ok",
    overridden: "warn",
    failed: "danger",
    waiting: "accent",
    applying: "accent",
    reloading: "accent",
  };
  for (const state of [
    "active",
    "overridden",
    "disabled",
    "failed",
    "waiting",
    "applying",
    "reloading",
  ]) {
    const count = counts[state] ?? 0;
    strip.append(badge(`${PLUGIN_STATE_LABELS[state] || state} ${count}`, count ? tones[state] || "" : ""));
  }
  return strip;
}

function pluginCard(plugin, ctx, options) {
  const title = pluginTitle(plugin);
  const card = el("div", {
    class: "plugin-card",
    dataset: { state: String(plugin.state || "") },
    attrs: {
      role: "button",
      tabindex: "0",
      "aria-haspopup": "dialog",
      "aria-label": `${title}：详情与配置`,
    },
  });
  card.append(
    el("span", { class: "plugin-card__icon" }, pluginIcon(title, plugin.id, plugin.icon)),
    el(
      "div",
      { class: "plugin-card__main" },
      el(
        "div",
        { class: "plugin-card__title" },
        el("span", { class: "plugin-card__name", text: title }),
        stateBadge(plugin.state, stateLabel(plugin.state)),
        badge(`v${plugin.version || "0.0.0"}`),
        plugin.required ? badge("必需", "warn") : null,
        plugin.version_compatible === false ? badge("不兼容", "danger") : null,
      ),
      el("p", {
        class: "plugin-card__desc",
        text: plugin.description || "暂无描述",
        attrs: { title: plugin.description || "" },
      }),
    ),
    pluginToggle(plugin, ctx, options),
  );
  const open = () => openPluginDetail(plugin, ctx, options);
  card.addEventListener("click", (event) => {
    if (event.target.closest(".switch")) return;
    open();
  });
  card.addEventListener("keydown", (event) => {
    if (event.key !== "Enter" && event.key !== " ") return;
    event.preventDefault();
    open();
  });
  return card;
}

/**
 * Why a plugin's switch is locked, or `null` when it may be toggled.
 *
 * The server enforces the same invariant (409 `plugin_required`): a plugin that
 * is the **only enabled provider of `webui`** cannot be disabled — the shell
 * would render `404 no route for /` and the window becomes unusable. A
 * replacement UI plugin takes over by priority (baseui becomes `overridden`), and
 * only then may baseui be switched off as well.
 */
function uiProviderLock(plugin, allPlugins) {
  if (!plugin.enabled) return null;
  const provides = Array.isArray(plugin.provides) ? plugin.provides : [];
  if (!provides.includes("webui")) return null;
  const list = Array.isArray(allPlugins) ? allPlugins : [];
  const providers = list.filter(
    (item) => item.enabled && Array.isArray(item.provides) && item.provides.includes("webui"),
  );
  if (providers.length > 1) return null;
  return "界面必需：停用后启动页将无法打开。请先启用或安装另一个 UI 插件（它会覆盖 baseui）再操作。";
}

/** The card's enable/disable switch (CAS on the global disabled revision). */
function pluginToggle(plugin, ctx, options) {
  const toggle = el("input", { type: "checkbox", checked: Boolean(plugin.enabled) });
  const lock = uiProviderLock(plugin, options.plugins);
  if (lock) {
    toggle.disabled = true;
    toggle.checked = true;
    return el(
      "label",
      {
        class: "switch switch--locked",
        attrs: { title: lock, "aria-label": lock },
      },
      toggle,
      el("span", { class: "switch__track", attrs: { "aria-hidden": "true" } }),
      el("span", { text: "界面必需" }),
    );
  }
  const switchLabel = el(
    "label",
    { class: "switch", attrs: { title: "启用 / 禁用该插件" } },
    toggle,
    el("span", { class: "switch__track", attrs: { "aria-hidden": "true" } }),
    el("span", { text: plugin.enabled ? "已启用" : "已禁用" }),
  );
  toggle.addEventListener("change", async () => {
    if (!toggle.checked && plugin.required) {
      const confirmed = await confirmDialog({
        title: "禁用必需插件",
        message: `「${pluginTitle(plugin)}」是必需插件，禁用后界面可能不可用。继续？`,
        confirmLabel: "仍然禁用",
        danger: true,
      });
      if (!confirmed) {
        toggle.checked = true;
        return;
      }
    }
    toggle.disabled = true;
    try {
      // CAS token 域 B：用快照里的全局 disabled_revision；空串（无 config 服务）
      // 由 api.js 走 legacy 不带 expected_revision 的请求体。
      const result = await api.togglePlugin(plugin.id, toggle.checked, {
        expectedRevision: options.disabledRevision,
      });
      if (result && result.applied === false) {
        fail("切换插件失败", result.error || { code: "internal_error", message: "切换未生效" });
        toggle.checked = !toggle.checked;
        toggle.disabled = false;
        return;
      }
      const detail = [];
      if (Array.isArray(result?.warnings) && result.warnings.length) {
        detail.push(result.warnings.join("；"));
      }
      if (Array.isArray(result?.overrides) && result.overrides.length) {
        detail.push(`当前生效：${result.overrides.join(", ")}`);
      }
      if (result?.restart_required) detail.push("需要重启启动器");
      const stateWord = stateLabel(result?.state) || (toggle.checked ? "已启用" : "已停用");
      toast(`${pluginTitle(plugin)}：${stateWord}`, {
        tone: result?.state === "failed" ? "danger" : "ok",
        detail: detail.join(" · "),
      });
      if (typeof ctx.refreshShell === "function") ctx.refreshShell();
      // 写成功返回的 ChangeResult 不含新 revision，必须重取列表换新 token。
      await options.reloadTab();
    } catch (error) {
      toggle.checked = Boolean(plugin.enabled);
      toggle.disabled = false;
      if (isConflict(error)) {
        // 冲突不自动重放写请求：刷新列表让用户基于最新状态重试。
        toast("插件启停状态已在别处修改，已刷新", { tone: "danger" });
        await options.reloadTab();
        return;
      }
      if (isWriteBusy(error)) {
        notifyWriteBusy(error);
        return;
      }
      fail("切换插件失败", error);
    }
  });
  return switchLabel;
}

// ── plugin detail layer ────────────────────────────────────────────────────

function openPluginDetail(plugin, ctx, options) {
  let modal = null;
  const body = el("div", { class: "plugin-detail" });
  body.append(pluginDetailHead(plugin), pluginFacts(plugin));
  if (plugin.error) {
    body.append(
      el(
        "div",
        { class: "note note--danger" },
        el("strong", { text: `${plugin.error.code}: ` }),
        el("span", { text: plugin.error.message }),
      ),
    );
  }
  const diagnostics = Array.isArray(plugin.diagnostics) ? plugin.diagnostics : [];
  if (diagnostics.length) {
    body.append(
      el(
        "section",
        { class: "plugin-detail__block" },
        el("h4", { class: "plugin-detail__block-title", text: "诊断" }),
        el(
          "ul",
          { class: "plugin-detail__diagnostics" },
          ...diagnostics.map((diagnostic) =>
            el("li", {}, badge(diagnostic.level || "info", diagnostic.level === "error" ? "danger" : "warn"),
              el("span", { text: ` ${diagnostic.code}: ${diagnostic.message}` })),
          ),
        ),
      ),
    );
  }
  body.append(pluginConfigPanel(plugin, ctx, options, () => modal?.close?.()));
  modal = openModal({
    title: pluginTitle(plugin),
    description: plugin.id,
    body,
    wide: true,
    actions: [{ label: "关闭" }],
  });
}

function pluginDetailHead(plugin) {
  return el(
    "div",
    { class: "plugin-detail__head" },
    el(
      "span",
      { class: "plugin-detail__icon" },
      pluginIcon(pluginTitle(plugin), plugin.id, plugin.icon),
    ),
    el(
      "div",
      { class: "plugin-detail__identity" },
      el(
        "div",
        { class: "plugin-detail__title" },
        el("span", { class: "plugin-detail__name", text: pluginTitle(plugin) }),
        stateBadge(plugin.state, stateLabel(plugin.state)),
        badge(`v${plugin.version || "0.0.0"}`),
        plugin.required ? badge("必需", "warn") : null,
        plugin.version_compatible === false ? badge("不兼容", "danger") : null,
      ),
      el("p", { class: "plugin-detail__desc", text: plugin.description || "暂无描述" }),
    ),
  );
}

function pluginFacts(plugin) {
  const dl = el("dl", { class: "plugin-facts" });
  const code = (text) => el("code", { class: "code", text: String(text) });
  const add = (label, value) => {
    if (value === null || value === undefined || value === "") return;
    dl.append(el("dt", { text: label }), el("dd", {}, value));
  };
  const badgeList = (values, tone) => {
    const list = Array.isArray(values) ? values.filter(Boolean) : [];
    if (!list.length) return null;
    return el("span", { class: "plugin-facts__badges" }, ...list.map((item) => badge(String(item), tone)));
  };
  add("标识", code(plugin.id));
  add("来源", code(SOURCE_LABELS[plugin.source] || fmt(plugin.source)));
  add("配置来源", code(CONFIG_LAYER_LABELS[plugin.config_layer] || fmt(plugin.config_layer)));
  add("作者", plugin.author ? el("span", { text: plugin.author }) : null);
  add("优先级", code(fmt(plugin.priority)));
  add("加载顺序", code(fmt(plugin.load_order)));
  add("最低启动器版本", plugin.requires_launcher ? code(plugin.requires_launcher) : null);
  if (Array.isArray(plugin.provides) && plugin.provides.length) {
    dl.append(
      el("dt", { text: "提供的能力" }),
      el(
        "dd",
        {},
        el(
          "span",
          { class: "plugin-facts__badges" },
          ...plugin.provides.map((key) => {
            const winner = plugin.winning_keys?.includes(key);
            const loser = plugin.overridden_keys?.includes(key);
            return badge(`${key}${winner ? " ✓" : loser ? " ✗" : ""}`, winner ? "ok" : loser ? "warn" : "");
          }),
        ),
      ),
    );
  }
  add("生效的服务", badgeList(plugin.winning_keys, "ok"));
  add("被覆盖的服务", badgeList(plugin.overridden_keys, "warn"));
  add("覆盖的插件", badgeList(plugin.overrides));
  add("被谁覆盖", plugin.overridden_by ? code(plugin.overridden_by) : null);
  return dl;
}

// ── config form + CAS conflict flow ────────────────────────────────────────

function pluginConfigPanel(plugin, ctx, options, closeModal) {
  const section = el("section", { class: "plugin-detail__block plugin-config" });
  section.append(el("h4", { class: "plugin-detail__block-title", text: "配置" }));
  const hasSchema =
    plugin.config_schema &&
    typeof plugin.config_schema === "object" &&
    Object.keys(plugin.config_schema).length > 0;
  if (!hasSchema) {
    section.append(
      el("p", { class: "field__hint", text: "该插件没有可编辑的配置，下面是当前值。" }),
      el("pre", { class: "code", text: JSON.stringify(plugin.config || {}, null, 2) }),
    );
    return section;
  }

  // 冻结基线：以打开详情时的快照为准。保存时不再 GET，否则每次都会拿到最新
  // revision，CAS 永远不会触发 409（TOCTOU 两套逻辑）。
  const baseline = plugin.config || {};
  // CAS token 域 A：`plugin.config_revision` 是该插件配置内容的 hash，只用于
  // PUT /api/plugins/{id}/config；空串 = 无 config 服务，走 legacy 不带 token。
  const expectedRevision =
    typeof plugin.config_revision === "string" ? plugin.config_revision : "";
  const form = renderSchemaForm(plugin.config_schema, baseline);
  // 409 inline 提示（复用既有 .note.note--warn）：可重复显示/隐藏，不写盘。
  const conflictText = el("span", { text: "" });
  const conflictNote = el(
    "div",
    { class: "note note--warn", hidden: true },
    conflictText,
    el(
      "div",
      { class: "settings-actions" },
      el("button", {
        class: "btn btn--ghost btn--sm",
        type: "button",
        text: "刷新最新配置",
        on: {
          click: async () => {
            const confirmed = await confirmDialog({
              title: "丢弃未保存的配置？",
              message: "刷新会丢弃当前表单里尚未保存的草稿，并重新读取磁盘上的最新配置。",
              confirmLabel: "丢弃并刷新",
              danger: true,
            });
            if (!confirmed) return;
            closeModal();
            await options.reloadTab();
          },
        },
      }),
      el("button", {
        class: "btn btn--ghost btn--sm",
        type: "button",
        text: "保留草稿",
        on: {
          click: () => {
            conflictNote.hidden = true;
          },
        },
      }),
    ),
  );
  const showConflict = () => {
    conflictText.textContent = "配置已在别处修改；刷新后可基于最新配置重新编辑。";
    conflictNote.hidden = false;
  };
  const saveButton = el("button", {
    class: "btn btn--primary btn--sm",
    type: "button",
    text: "保存配置",
  });
  saveButton.addEventListener("click", async () => {
    saveButton.disabled = true;
    try {
      // 铁律 3：配置整段替换。草稿合并到冻结基线后整体提交，点击时不再 GET。
      const merged = { ...baseline, ...form.getValues() };
      const result = await api.savePluginConfig(plugin.id, merged, { expectedRevision });
      if (result?.restart_required) {
        // The backend reports applied=false together with restart_required:
        // the config is persisted, but the plugin must not be hot-reloaded.
        toast("配置已保存，重启后生效", {
          tone: "warn",
          detail: result.restart_reason || "restart_required",
        });
      } else if (result?.applied === false) {
        fail("配置未生效", result.error || { code: "internal_error", message: "配置未生效" });
        saveButton.disabled = false;
        return;
      } else {
        toast("配置已保存并生效", { tone: "ok" });
      }
      if (typeof ctx.refreshShell === "function") ctx.refreshShell();
      closeModal();
      await options.reloadTab();
    } catch (error) {
      if (isConflict(error)) {
        // 409：inline 提示 + 刷新动作；不标记表单字段错误、不自动重放写请求。
        showConflict();
        toast("配置已在别处修改", { tone: "danger", timeout: 6500 });
      } else if (isWriteBusy(error)) {
        notifyWriteBusy(error);
      } else if (error?.code === "config_invalid" && error?.details?.pointer) {
        form.markError(error.details.pointer);
        toast("配置校验失败", {
          tone: "danger",
          detail: explainError(error),
          timeout: 6500,
        });
      } else if (error?.code === "incompatible") {
        toast("插件与当前启动器版本不兼容", {
          tone: "danger",
          detail: explainError(error),
        });
      } else {
        fail("保存配置失败", error);
      }
      saveButton.disabled = false;
    }
  });

  section.append(
    form.element,
    conflictNote,
    el("p", {
      class: "field__hint",
      text: "保存时会检查配置是否已在别处修改。",
    }),
    el("div", { class: "settings-actions" }, saveButton),
  );
  return section;
}

// ── services tab (unchanged shape, copy lives in T07) ─────────────────────

function pluginsServicesNode(payload) {
  const services =
    payload?.services && typeof payload.services === "object"
      ? Object.entries(payload.services)
      : [];
  const interesting = services.filter(
    ([, record]) => Array.isArray(record?.candidates) && record.candidates.length,
  );
  const wrap = el("div", { class: "settings-groups" });
  if (!interesting.length) {
    wrap.append(emptyState({ title: "没有服务覆盖", hint: "当前没有服务发生覆盖。" }));
    return wrap;
  }
  for (const [key, record] of interesting) {
    const rows = [];
    for (const candidate of record.candidates || []) {
      rows.push(
        el(
          "div",
          { class: "settings-row" },
          el(
            "div",
            { class: "settings-row__main" },
            el("div", { class: "settings-row__label", text: String(candidate.plugin_id || "?") }),
            el("p", {
              class: "settings-row__desc",
              text: `优先级 ${fmt(candidate.priority)}`,
            }),
          ),
          el(
            "div",
            { class: "settings-row__control" },
            stateBadge(candidate.state, stateLabel(candidate.state)),
            record.winner === candidate.plugin_id
              ? badge("生效", "ok")
              : badge("备选"),
          ),
        ),
      );
    }
    wrap.append(
      el(
        "section",
        { class: "settings-group" },
        el(
          "div",
          { class: "settings-group__head" },
          el(
            "div",
            { class: "settings-group__heading" },
            el("h4", { class: "settings-group__title", text: String(key) }),
            el("p", {
              class: "settings-group__desc",
              text: `当前生效：${record.winner || "—"}`,
            }),
          ),
        ),
        el("div", { class: "settings-rows" }, ...rows),
      ),
    );
  }
  return wrap;
}
