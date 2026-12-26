import assert from "node:assert/strict";
import { afterEach, beforeEach, test } from "node:test";

import { installDom, waitFor } from "./dom.mjs";

installDom();

const { api } = await import("../../../src/trellis/plugins/baseui/web/js/api.js");
const { mountPlugins } = await import(
  "../../../src/trellis/plugins/baseui/web/js/settings/sections/plugins.js"
);

const originalPlugins = api.plugins;
const originalWorkbenches = api.workbenches;
const originalApplyWorkbench = api.applyWorkbench;

function pluginPayload({ demoEnabled = true } = {}) {
  return {
    launcher_version: "0.1.0",
    disabled_revision: "disabled-r1",
    services: {},
    counts: {
      active: demoEnabled ? 2 : 1,
      overridden: 0,
      disabled: demoEnabled ? 0 : 1,
      failed: 0,
      waiting: 0,
      applying: 0,
      reloading: 0,
    },
    plugins: [
      {
        id: "baseui",
        name: "基础 UI",
        version: "0.8.1",
        description: "默认 UI",
        author: "test",
        enabled: true,
        required: true,
        state: "active",
        provides: ["webui"],
        inject: ["http", "themes"],
        priority: 0,
        load_order: 0,
      },
      {
        id: "e2e.demo",
        name: "E2E Demo",
        version: "1.0.0",
        description: "可编辑的演示插件",
        author: "test",
        enabled: demoEnabled,
        required: false,
        state: demoEnabled ? "active" : "disabled",
        provides: [],
        inject: [],
        priority: 0,
        load_order: 1,
      },
    ],
  };
}

function workbenchPayload({ stateIssues = [] } = {}) {
  return {
    workbenches: [
      {
        id: "wb.one",
        title: "工作台一",
        description: "第一套插件集合",
        valid: true,
        issues: [],
      },
      {
        id: "wb.two",
        title: "工作台二",
        description: "",
        valid: true,
        issues: [],
      },
      {
        id: "wb.broken",
        title: "坏工作台",
        description: "缺少必需服务",
        valid: false,
        issues: [
          {
            code: "missing_provider",
            message: "required service 'tools.search' has no provider in the desired enabled set",
            details: {
              service: "tools.search",
              required_by: ["acme.consumer"],
              candidates: ["acme.provider"],
            },
          },
        ],
      },
    ],
    priority_overrides: {},
    state_issues: stateIssues,
    launcher_version: "0.1.0",
  };
}

function successResult(overrides = {}) {
  return {
    id: "wb.one",
    applied: true,
    success: true,
    error: null,
    rollback: { attempted: false, complete: true, errors: [] },
    changes: {
      enabled: [],
      disabled: ["e2e.demo"],
      configured: [],
      reloaded: [],
      priority: [],
    },
    warnings: [],
    reload_required: false,
    reload_reasons: [],
    ...overrides,
  };
}

function findCard(host, id) {
  return host.querySelector(`.workbench-card[data-workbench-id="${id}"]`);
}

function toastTexts() {
  return [...document.querySelectorAll(".toast__message")].map((node) => node.textContent);
}

async function renderWorkbenches({
  ctx = {},
  pluginsImpl = async () => pluginPayload(),
  workbenchesImpl = async () => workbenchPayload(),
} = {}) {
  const host = document.createElement("div");
  document.body.append(host);
  api.plugins = pluginsImpl;
  api.workbenches = workbenchesImpl;
  const section = mountPlugins(host, {
    refreshShell: () => {},
    reloadPage: () => {},
    ...ctx,
  });
  await section.reload();
  const tab = [...host.querySelectorAll(".settings-tab")].find(
    (button) => button.textContent === "工作台",
  );
  assert.ok(tab, "工作台标签页应存在");
  tab.click();
  await waitFor(() => host.querySelector(".workbench-card, .workbench-empty, .error-state"));
  return { host, section, tab };
}

beforeEach(() => {
  installDom();
  api.plugins = originalPlugins;
  api.workbenches = originalWorkbenches;
  api.applyWorkbench = originalApplyWorkbench;
});

afterEach(() => {
  api.plugins = originalPlugins;
  api.workbenches = originalWorkbenches;
  api.applyWorkbench = originalApplyWorkbench;
});

test("workbench tab renders presets, valid flags, missing-provider details and state warnings", async () => {
  const { host } = await renderWorkbenches({
    workbenchesImpl: async () =>
      workbenchPayload({
        stateIssues: [
          {
            code: "workbench_state_invalid",
            message: "workbench state file is not valid YAML",
            details: {},
          },
        ],
      }),
  });

  const cards = [...host.querySelectorAll(".workbench-card")];
  assert.equal(cards.length, 3);
  assert.equal(
    [...host.querySelectorAll(".workbench-card .settings-plugin__name")].map(
      (node) => node.textContent,
    )[0],
    "工作台一可用",
  );

  const valid = findCard(host, "wb.one");
  assert.match(valid.textContent, /第一套插件集合/);
  assert.equal(valid.dataset.valid, "true");
  assert.equal(valid.querySelector(".workbench-card__apply").disabled, false);

  const broken = findCard(host, "wb.broken");
  assert.equal(broken.dataset.valid, "false");
  assert.match(broken.textContent, /不可用/);
  assert.equal(broken.querySelector(".workbench-card__apply").disabled, true);
  assert.match(broken.textContent, /missing_provider/);
  assert.match(broken.textContent, /tools\.search/);
  assert.match(broken.textContent, /acme\.consumer/);
  assert.match(broken.textContent, /acme\.provider/);

  const warning = host.querySelector(".workbench-state-issues");
  assert.ok(warning);
  assert.match(warning.textContent, /workbench_state_invalid/);
  assert.match(warning.textContent, /not valid YAML/);
});

test("an empty workbench list shows the empty state", async () => {
  const { host } = await renderWorkbenches({
    workbenchesImpl: async () => ({
      workbenches: [],
      priority_overrides: {},
      state_issues: [],
      launcher_version: "0.1.0",
    }),
  });

  assert.ok(host.querySelector(".workbench-empty"));
  assert.match(host.querySelector(".workbench-empty").textContent, /没有工作台预设/);
  assert.equal(host.querySelectorAll(".workbench-card").length, 0);
});

test("apply disables the button while busy, posts once, reloads the list and refreshes plugin data", async () => {
  let currentPlugins = pluginPayload({ demoEnabled: true });
  let pluginReads = 0;
  let workbenchReads = 0;
  const calls = [];
  let resolveApply;
  const refreshes = { count: 0 };

  const { host } = await renderWorkbenches({
    ctx: { refreshShell: () => (refreshes.count += 1) },
    pluginsImpl: async () => {
      pluginReads += 1;
      return currentPlugins;
    },
    workbenchesImpl: async () => {
      workbenchReads += 1;
      return workbenchPayload();
    },
  });
  api.applyWorkbench = (id) => {
    calls.push(id);
    return new Promise((resolve) => {
      resolveApply = resolve;
    });
  };

  const button = findCard(host, "wb.one").querySelector(".workbench-card__apply");
  const otherButton = findCard(host, "wb.two").querySelector(".workbench-card__apply");
  button.click();
  await waitFor(() => calls.length === 1 && typeof resolveApply === "function");

  assert.deepEqual(calls, ["wb.one"]);
  assert.equal(button.disabled, true);
  assert.equal(otherButton.disabled, true);
  assert.equal(button.getAttribute("aria-busy"), "true");
  assert.match(button.textContent, /应用中/);

  currentPlugins = pluginPayload({ demoEnabled: false });
  resolveApply(successResult());

  await waitFor(() => workbenchReads === 2);
  await waitFor(() => toastTexts().some((text) => text.includes("已切换到工作台「工作台一」")));
  assert.equal(refreshes.count, 1);
  assert.equal(
    findCard(host, "wb.two").querySelector(".workbench-card__apply").disabled,
    false,
  );

  // The plugin page is re-fetched when entered, so it shows the new state.
  const pluginsTab = [...host.querySelectorAll(".settings-tab")].find(
    (tab) => tab.textContent === "插件",
  );
  pluginsTab.click();
  await waitFor(() => host.querySelector(".plugin-card"));
  assert.equal(pluginReads, 2);
  const demoCard = [...host.querySelectorAll(".plugin-card")].find(
    (card) => card.querySelector(".plugin-card__name")?.textContent === "E2E Demo",
  );
  assert.match(demoCard.textContent, /已禁用/);
});

test("a preflight failure shows the inline error and non-attempted rollback, then reloads", async () => {
  let workbenchReads = 0;
  const { host } = await renderWorkbenches({
    workbenchesImpl: async () => {
      workbenchReads += 1;
      return workbenchPayload();
    },
  });
  api.applyWorkbench = async () => ({
    id: "wb.one",
    applied: false,
    success: false,
    error: {
      code: "workbench_invalid",
      message: "workbench 'wb.one' is not applyable: missing provider",
      details: {
        issues: [
          {
            code: "missing_provider",
            message: "required service 'tools.search' has no provider",
            details: { service: "tools.search", required_by: ["services.required"], candidates: [] },
          },
        ],
      },
    },
    rollback: { attempted: false, complete: true, errors: [] },
    changes: { enabled: [], disabled: [], configured: [], reloaded: [], priority: [] },
    warnings: [],
    reload_required: false,
    reload_reasons: [],
  });

  findCard(host, "wb.one").querySelector(".workbench-card__apply").click();
  await waitFor(() => host.querySelector(".workbench-error"));

  const notice = host.querySelector(".workbench-error");
  assert.match(notice.textContent, /workbench_invalid/);
  assert.match(notice.textContent, /not applyable/);
  assert.match(notice.textContent, /attempted=false/);
  assert.match(notice.textContent, /未尝试/);
  assert.match(notice.textContent, /complete=true/);
  await waitFor(() => workbenchReads === 2);
  assert.ok(toastTexts().some((text) => text.includes("工作台切换失败")));
});

test("an execution failure shows rollback attempted/complete/errors in the inline notice", async () => {
  let workbenchReads = 0;
  const { host } = await renderWorkbenches({
    workbenchesImpl: async () => {
      workbenchReads += 1;
      return workbenchPayload();
    },
  });
  api.applyWorkbench = async () => ({
    id: "wb.one",
    applied: false,
    success: false,
    error: {
      code: "plugin_apply_failed",
      message: "plugin e2e.demo failed during apply",
      details: {},
    },
    rollback: {
      attempted: true,
      complete: false,
      errors: [
        {
          step: "restore_enabled",
          code: "plugin_apply_failed",
          message: "boom",
          plugin_id: "e2e.demo",
          details: {},
        },
      ],
    },
    changes: {
      enabled: ["e2e.demo"],
      disabled: [],
      configured: [],
      reloaded: [],
      priority: [{ plugin_id: "e2e.demo", previous: null, current: 900 }],
    },
    warnings: [],
    reload_required: false,
    reload_reasons: [],
  });

  findCard(host, "wb.one").querySelector(".workbench-card__apply").click();
  await waitFor(() => host.querySelector(".workbench-error"));

  const notice = host.querySelector(".workbench-error");
  assert.match(notice.textContent, /plugin_apply_failed/);
  assert.match(notice.textContent, /failed during apply/);
  assert.match(notice.textContent, /attempted=true/);
  assert.match(notice.textContent, /complete=false/);
  assert.match(notice.textContent, /未完整恢复/);
  assert.match(notice.textContent, /restore_enabled/);
  assert.match(notice.textContent, /e2e\.demo/);
  assert.match(notice.textContent, /boom/);
  assert.match(notice.textContent, /已执行的步骤：启用 e2e\.demo/);
  assert.match(notice.textContent, /优先级 e2e\.demo — → 900/);
  await waitFor(() => workbenchReads === 2);
});

test("409 config_conflict asks the user to refresh and keeps rollback details visible", async () => {
  let workbenchReads = 0;
  const { host } = await renderWorkbenches({
    workbenchesImpl: async () => {
      workbenchReads += 1;
      return workbenchPayload();
    },
  });
  api.applyWorkbench = async () => {
    const error = new Error("配置已被其他会话修改");
    error.status = 409;
    error.code = "config_conflict";
    error.details = {
      rollback: { attempted: true, complete: true, errors: [] },
      changes: { enabled: ["e2e.demo"], disabled: [], configured: [], reloaded: [], priority: [] },
    };
    throw error;
  };

  findCard(host, "wb.one").querySelector(".workbench-card__apply").click();
  await waitFor(() => host.querySelector(".workbench-error"));
  await waitFor(() => workbenchReads === 2);

  const notice = host.querySelector(".workbench-error");
  assert.match(notice.textContent, /config_conflict/);
  assert.match(notice.textContent, /已在别处修改/);
  assert.match(notice.textContent, /不会自动重试/);
  assert.match(notice.textContent, /attempted=true/);
  assert.ok(
    toastTexts().some((text) => text.includes("工作台配置已在别处修改，已刷新")),
  );
});

test("503 plugin_write_busy names the occupying workbench and keeps the list", async () => {
  let workbenchReads = 0;
  const { host } = await renderWorkbenches({
    workbenchesImpl: async () => {
      workbenchReads += 1;
      return workbenchPayload();
    },
  });
  api.applyWorkbench = async () => {
    const error = new Error("another workbench apply is already in progress");
    error.status = 503;
    error.code = "plugin_write_busy";
    error.details = {
      scope: "workbench",
      operation: "apply",
      preset_id: "wb.one",
      holder: {
        scope: "workbench",
        operation: "apply",
        preset_id: "wb.two",
        started_at: "2026-12-15T04:00:00Z",
      },
    };
    throw error;
  };

  const button = findCard(host, "wb.one").querySelector(".workbench-card__apply");
  const otherButton = findCard(host, "wb.two").querySelector(".workbench-card__apply");
  button.click();
  await waitFor(() =>
    toastTexts().some((text) => text === "工作台 wb.two 正在切换，请稍候"),
  );

  const toasts = [...document.querySelectorAll(".toast")];
  const busy = toasts.find((node) =>
    node.querySelector(".toast__message")?.textContent.includes("正在切换"),
  );
  assert.match(busy.textContent, /本次请求未执行/);
  assert.match(busy.textContent, /不会自动重试/);
  assert.equal(workbenchReads, 1);
  assert.equal(host.querySelector(".workbench-error"), null);
  assert.equal(button.disabled, false);
  assert.equal(otherButton.disabled, false);
  assert.match(button.textContent, /切换到此工作台/);
});

test("reload_required refreshes the page without reloading the old list as a success", async () => {
  let workbenchReads = 0;
  const reloads = { count: 0 };
  const refreshes = { count: 0 };
  const { host } = await renderWorkbenches({
    ctx: {
      refreshShell: () => (refreshes.count += 1),
      reloadPage: () => (reloads.count += 1),
    },
    workbenchesImpl: async () => {
      workbenchReads += 1;
      return workbenchPayload();
    },
  });
  api.applyWorkbench = async () => successResult({ reload_required: true, reload_reasons: ["webui_winner_changed"] });

  const button = findCard(host, "wb.one").querySelector(".workbench-card__apply");
  button.click();
  await waitFor(() => reloads.count === 1);

  assert.equal(workbenchReads, 1);
  assert.equal(refreshes.count, 1);
  assert.equal(button.disabled, true);
  assert.match(button.textContent, /应用中/);
  const messages = toastTexts();
  assert.ok(messages.some((text) => text.includes("正在刷新界面")));
  assert.ok(!messages.some((text) => text.includes("已切换到工作台")));
});

test("missing_provider accepts the scalar required_by form", async () => {
  const { host } = await renderWorkbenches({
    workbenchesImpl: async () => ({
      workbenches: [
        {
          id: "wb.scalar",
          title: "标量依赖",
          description: "",
          valid: false,
          issues: [
            {
              code: "missing_provider",
              message: "required service 'tools.search' has no provider",
              details: {
                service: "tools.search",
                required_by: "acme.consumer",
                candidates: ["acme.provider"],
              },
            },
          ],
        },
      ],
      priority_overrides: {},
      state_issues: [],
      launcher_version: "0.1.0",
    }),
  });

  const card = findCard(host, "wb.scalar");
  assert.match(card.textContent, /被 acme\.consumer 需要/);
  assert.match(card.textContent, /候选：acme\.provider/);
  assert.equal(card.querySelector(".workbench-card__apply").disabled, true);
});

test("a failed workbench list load renders the error state and retries", async () => {
  let workbenchReads = 0;
  const { host } = await renderWorkbenches({
    workbenchesImpl: async () => {
      workbenchReads += 1;
      if (workbenchReads === 1) {
        const error = new Error("无法连接本地启动器服务");
        error.code = "network_error";
        throw error;
      }
      return workbenchPayload();
    },
  });

  const failure = host.querySelector(".error-state");
  assert.ok(failure);
  assert.match(failure.textContent, /network_error/);
  const retry = [...failure.querySelectorAll("button")].find(
    (button) => button.textContent === "重试",
  );
  assert.ok(retry);
  retry.click();
  await waitFor(() => host.querySelectorAll(".workbench-card").length === 3);
  assert.equal(workbenchReads, 2);
});

test("a mid-apply 503 with rollback/changes is shown inline instead of 'request not executed'", async () => {
  let workbenchReads = 0;
  const { host } = await renderWorkbenches({
    workbenchesImpl: async () => {
      workbenchReads += 1;
      return workbenchPayload();
    },
  });
  api.applyWorkbench = async () => {
    const error = new Error("plugin lane busy during apply");
    error.status = 503;
    error.code = "plugin_write_busy";
    error.details = {
      plugin_id: "e2e.demo",
      operation: "enable",
      holder: {
        plugin_id: "holder",
        operation: "set_config",
        state: "reloading",
      },
      rollback: {
        attempted: true,
        complete: false,
        errors: [
          {
            step: "restore_enabled",
            code: "plugin_write_busy",
            message: "lane still busy",
            plugin_id: "e2e.demo",
            details: {},
          },
        ],
      },
      changes: {
        enabled: ["e2e.demo"],
        disabled: [],
        configured: [],
        reloaded: [],
        priority: [],
      },
    };
    throw error;
  };

  findCard(host, "wb.one").querySelector(".workbench-card__apply").click();
  await waitFor(() => host.querySelector(".workbench-error"));

  const notice = host.querySelector(".workbench-error");
  assert.match(notice.textContent, /plugin_write_busy/);
  assert.match(notice.textContent, /插件 holder 正在应用配置，请稍候/);
  assert.match(notice.textContent, /attempted=true/);
  assert.match(notice.textContent, /complete=false/);
  assert.match(notice.textContent, /未完整恢复/);
  assert.match(notice.textContent, /restore_enabled/);
  assert.match(notice.textContent, /lane still busy/);
  assert.match(notice.textContent, /已执行的步骤：启用 e2e\.demo/);
  assert.ok(!notice.textContent.includes("本次请求未执行"));
  assert.ok(!document.body.textContent.includes("本次请求未执行"));
  assert.ok(toastTexts().some((text) => text.includes("工作台切换失败")));
  await waitFor(() => workbenchReads === 2);
});

test("applied=false with reload_required shows the failure and refreshes the page", async () => {
  let workbenchReads = 0;
  const reloads = { count: 0 };
  const { host } = await renderWorkbenches({
    ctx: { reloadPage: () => (reloads.count += 1) },
    workbenchesImpl: async () => {
      workbenchReads += 1;
      return workbenchPayload();
    },
  });
  api.applyWorkbench = async () => ({
    id: "wb.one",
    applied: false,
    success: false,
    error: {
      code: "workbench_apply_failed",
      message: "rollback incomplete",
      details: {},
    },
    rollback: {
      attempted: true,
      complete: false,
      errors: [
        {
          step: "restore_enabled",
          code: "plugin_apply_failed",
          message: "still failed",
          plugin_id: "e2e.demo",
          details: {},
        },
      ],
    },
    changes: { enabled: ["e2e.demo"], disabled: [], configured: [], reloaded: [], priority: [] },
    warnings: [],
    reload_required: true,
    reload_reasons: ["webui_winner_changed"],
  });

  findCard(host, "wb.one").querySelector(".workbench-card__apply").click();
  await waitFor(() => reloads.count === 1);

  assert.ok(workbenchReads >= 2);
  const notice = host.querySelector(".workbench-error");
  assert.ok(notice);
  assert.match(notice.textContent, /workbench_apply_failed/);
  assert.match(notice.textContent, /rollback incomplete/);
  assert.match(notice.textContent, /attempted=true/);
  const messages = toastTexts();
  assert.ok(messages.some((text) => text.includes("工作台切换失败")));
  assert.ok(messages.some((text) => text.includes("正在刷新界面")));
});

test("a slow earlier tab request cannot overwrite the active tab", async () => {
  let pluginReads = 0;
  let resolvePlugins;
  const slowPlugins = new Promise((resolve) => {
    resolvePlugins = resolve;
  });
  const { host } = await renderWorkbenches({
    pluginsImpl: async () => {
      pluginReads += 1;
      if (pluginReads === 1) return pluginPayload({ demoEnabled: true });
      return slowPlugins;
    },
  });

  const pluginsTab = [...host.querySelectorAll(".settings-tab")].find(
    (tab) => tab.textContent === "插件",
  );
  const workbenchTab = [...host.querySelectorAll(".settings-tab")].find(
    (tab) => tab.textContent === "工作台",
  );
  pluginsTab.click();
  await waitFor(() => pluginReads === 2);
  workbenchTab.click();
  await waitFor(() => host.querySelector(".workbench-card"));

  resolvePlugins(pluginPayload({ demoEnabled: false }));
  await new Promise((resolve) => setTimeout(resolve, 40));

  assert.ok(host.querySelector(".workbench-card"));
  assert.equal(host.querySelectorAll(".plugin-card").length, 0);
});
