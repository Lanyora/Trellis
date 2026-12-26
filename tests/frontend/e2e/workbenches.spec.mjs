import { expect } from "@playwright/test";

import { test } from "./fixtures.mjs";

test.describe.configure({ mode: "serial" });

test.beforeEach(async ({ page, workbenchServer }) => {
  await page.goto(`${workbenchServer.baseURL}/`);
  await expect(page.locator("#app")).toHaveAttribute("data-ready", "true");
});

function workbenchCard(page, id) {
  return page.locator(`.workbench-card[data-workbench-id="${id}"]`);
}

function pluginCard(page, name) {
  return page
    .locator(".plugin-card")
    .filter({ has: page.locator(".plugin-card__name", { hasText: name }) });
}

async function openWorkbenchTab(page) {
  await expect(page.locator("#settings-window")).toBeHidden();
  await page.locator("#settings-btn").click();
  await expect(page.locator("#settings-window")).toBeVisible();
  await page.locator('.settings-nav__item[data-section-id="plugins"]').click();
  const workbenchTab = page.getByRole("tab", { name: "工作台", exact: true });
  await expect(workbenchTab).toBeVisible();
  await workbenchTab.click();
  await expect(workbenchCard(page, "wb.one")).toBeVisible();
}

async function pluginSnapshot(page, server) {
  const response = await page.request.get(`${server.baseURL}/api/plugins`);
  expect(response.ok()).toBe(true);
  return await response.json();
}

async function enabledById(page, server, id) {
  const payload = await pluginSnapshot(page, server);
  return payload.plugins.find((plugin) => plugin.id === id)?.enabled;
}

function toastWithText(page, text) {
  return page.locator(".toast").filter({ hasText: text });
}

test("workbench tab lists presets and keeps the missing-provider preset disabled", async ({
  page,
}) => {
  await openWorkbenchTab(page);

  await expect(workbenchCard(page, "wb.one")).toContainText("工作台一");
  await expect(workbenchCard(page, "wb.two")).toContainText("工作台二");
  await expect(workbenchCard(page, "wb.invalid")).toContainText("缺少提供者的工作台");
  await expect(workbenchCard(page, "wb.fail")).toContainText("失败回滚示例");

  const invalid = workbenchCard(page, "wb.invalid");
  await expect(invalid).toHaveAttribute("data-valid", "false");
  await expect(invalid).toContainText("不可用");
  await expect(invalid).toContainText("missing_provider");
  await expect(invalid).toContainText("tools.search");
  await expect(invalid).toContainText("services.required");
  await expect(invalid).toContainText("候选：无");
  await expect(invalid.locator(".workbench-card__apply")).toBeDisabled();

  await expect(workbenchCard(page, "wb.one").locator(".workbench-card__apply")).toBeEnabled();
  await expect(workbenchCard(page, "wb.two").locator(".workbench-card__apply")).toBeEnabled();
});

test("two valid workbenches switch plugin sets in one click each", async ({
  page,
  workbenchServer,
}) => {
  await openWorkbenchTab(page);
  expect(await enabledById(page, workbenchServer, "e2e.demo")).toBe(true);
  expect(await enabledById(page, workbenchServer, "e2e.jobs")).toBe(true);

  await workbenchCard(page, "wb.one").locator(".workbench-card__apply").click();
  await expect(toastWithText(page, "已切换到工作台「工作台一」")).toBeVisible();
  await expect
    .poll(async () => ({
      demo: await enabledById(page, workbenchServer, "e2e.demo"),
      jobs: await enabledById(page, workbenchServer, "e2e.jobs"),
    }))
    .toEqual({ demo: true, jobs: false });

  await workbenchCard(page, "wb.two").locator(".workbench-card__apply").click();
  await expect(toastWithText(page, "已切换到工作台「工作台二」")).toBeVisible();
  await expect
    .poll(async () => ({
      demo: await enabledById(page, workbenchServer, "e2e.demo"),
      jobs: await enabledById(page, workbenchServer, "e2e.jobs"),
    }))
    .toEqual({ demo: false, jobs: true });

  // The plugin page reloads from the new state when entered (no per-plugin
  // toggles were used to switch the workbench).
  await page.getByRole("tab", { name: "插件", exact: true }).click();
  await expect(pluginCard(page, "E2E Demo").locator('input[type="checkbox"]')).not.toBeChecked();
  await expect(pluginCard(page, "E2E Jobs").locator('input[type="checkbox"]')).toBeChecked();
});

test("a valid preset whose apply fails shows error and rollback details inline", async ({
  page,
  workbenchServer,
}) => {
  await openWorkbenchTab(page);

  await workbenchCard(page, "wb.fail").locator(".workbench-card__apply").click();

  const error = page.locator(".workbench-error");
  await expect(error).toBeVisible();
  await expect(error).toContainText("工作台切换失败");
  await expect(error.locator(".workbench-error__head .code")).toHaveText("plugin_apply");
  const rollback = error.locator(".workbench-error__rollback");
  await expect(rollback).toContainText("attempted=true");
  await expect(rollback).toContainText("complete=true");
  await expect(rollback).toContainText("回滚错误（errors）：无");
  await expect(error.locator(".workbench-error__changes")).toContainText("启用 e2e.demo");
  await expect(error).toContainText("e2e.failed");

  // The failure path still leaves a usable plugin API and workbench list, and
  // rollback restores the plugin enabled set from before this apply
  // (the serial suite's previous state was wb.two: demo off / jobs on).
  await expect(workbenchCard(page, "wb.one")).toBeVisible();
  await expect
    .poll(async () => ({
      demo: await enabledById(page, workbenchServer, "e2e.demo"),
      jobs: await enabledById(page, workbenchServer, "e2e.jobs"),
    }))
    .toEqual({ demo: false, jobs: true });
});
