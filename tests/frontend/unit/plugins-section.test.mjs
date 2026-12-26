import assert from "node:assert/strict";
import { afterEach, beforeEach, test } from "node:test";

import { installDom, waitFor } from "./dom.mjs";

installDom();

const { api } = await import("../../../src/trellis/plugins/baseui/web/js/api.js");
const { mountPlugins } = await import(
  "../../../src/trellis/plugins/baseui/web/js/settings/sections/plugins.js"
);

const originalPlugins = api.plugins;
const originalToggle = api.togglePlugin;

function payload() {
  return {
    launcher_version: "0.1.0",
    disabled_revision: "disabled-r1",
    services: {},
    counts: {
      active: 2,
      overridden: 0,
      disabled: 0,
      failed: 1,
      waiting: 0,
      applying: 0,
      reloading: 1,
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
        enabled: true,
        required: false,
        state: "active",
        provides: [],
        inject: [],
        priority: 0,
        load_order: 1,
      },
      {
        id: "e2e.slow",
        name: "E2E Slow",
        version: "1.0.0",
        description: "正在应用配置",
        author: "test",
        enabled: true,
        required: false,
        state: "reloading",
        provides: [],
        inject: [],
        priority: 0,
        load_order: 2,
      },
      {
        id: "e2e.failed",
        name: "E2E Failed",
        version: "1.0.0",
        description: "故意失败",
        author: "test",
        enabled: false,
        required: false,
        state: "failed",
        provides: [],
        inject: [],
        priority: 0,
        load_order: 3,
        error: { code: "plugin_apply_failed", message: "boom" },
      },
    ],
  };
}

function findCard(host, name) {
  return [...host.querySelectorAll(".plugin-card")].find(
    (card) => card.querySelector(".plugin-card__name")?.textContent === name,
  );
}

async function renderPlugins() {
  const host = document.createElement("div");
  document.body.append(host);
  api.plugins = async () => payload();
  const section = mountPlugins(host, { refreshShell: () => {} });
  await section.reload();
  return { host, section };
}

beforeEach(() => {
  installDom();
  api.plugins = originalPlugins;
  api.togglePlugin = originalToggle;
});

afterEach(() => {
  api.plugins = originalPlugins;
  api.togglePlugin = originalToggle;
});

test("plugin cards render state labels, counts and deterministic order", async () => {
  const { host } = await renderPlugins();

  assert.deepEqual(
    [...host.querySelectorAll(".plugin-card__name")].map((node) => node.textContent),
    ["基础 UI", "E2E Demo", "E2E Slow", "E2E Failed"],
  );

  const summary = host.querySelector(".plugin-summary").textContent;
  assert.match(summary, /重载中 1/);
  assert.match(summary, /失败 1/);
  assert.match(summary, /应用中 0/);

  const slow = findCard(host, "E2E Slow");
  assert.equal(slow.dataset.state, "reloading");
  assert.match(slow.textContent, /重载中/);

  const failed = findCard(host, "E2E Failed");
  assert.equal(failed.dataset.state, "failed");
  assert.match(failed.textContent, /失败/);
});

test("the sole enabled webui provider cannot be switched off", async () => {
  const { host } = await renderPlugins();
  const card = findCard(host, "基础 UI");
  const input = card.querySelector('input[type="checkbox"]');
  const lock = card.querySelector(".switch--locked");

  assert.equal(input.disabled, true);
  assert.equal(input.checked, true);
  assert.ok(lock);
  assert.match(card.textContent, /界面必需/);
});

test("toggle uses the global disabled revision and reloads after success", async () => {
  const calls = [];
  const { host } = await renderPlugins();
  api.togglePlugin = async (id, enabled, options) => {
    calls.push({ id, enabled, options });
    return { applied: true, state: enabled ? "active" : "disabled" };
  };

  const input = findCard(host, "E2E Demo").querySelector('input[type="checkbox"]');
  input.checked = false;
  input.dispatchEvent(new Event("change", { bubbles: true }));

  await waitFor(() => calls.length === 1);
  assert.deepEqual(calls[0], {
    id: "e2e.demo",
    enabled: false,
    options: { expectedRevision: "disabled-r1" },
  });
  await waitFor(() =>
    [...document.querySelectorAll(".toast__message")].some((node) =>
      node.textContent.includes("E2E Demo：停用"),
    ),
  );
});

test("busy toggle restores the switch and names the holder", async () => {
  const { host } = await renderPlugins();
  api.togglePlugin = async () => {
    const error = new Error("busy");
    error.code = "plugin_write_busy";
    error.details = {
      plugin_id: "e2e.demo",
      operation: "disable",
      timeout_seconds: 2.0,
      holder: {
        plugin_id: "holder",
        operation: "set_config",
        started_at: "2026-12-15T04:00:00Z",
        state: "reloading",
      },
    };
    throw error;
  };

  const input = findCard(host, "E2E Demo").querySelector('input[type="checkbox"]');
  input.checked = false;
  input.dispatchEvent(new Event("change", { bubbles: true }));

  await waitFor(() =>
    [...document.querySelectorAll(".toast__message")].some(
      (node) => node.textContent === "插件 holder 正在应用配置，请稍候",
    ),
  );
  const detail = document.querySelector(".toast__detail");
  assert.match(detail.textContent, /本次请求未执行/);
  assert.equal(input.checked, true);
  assert.equal(input.disabled, false);
});
