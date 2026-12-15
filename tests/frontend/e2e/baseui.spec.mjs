import { expect } from "@playwright/test";

import { test } from "./fixtures.mjs";

test.describe.configure({ mode: "serial" });

test.beforeEach(async ({ page, server }) => {
  await page.goto(`${server.baseURL}/`);
  await expect(page.locator("#app")).toHaveAttribute("data-ready", "true");
});

function pluginCard(page, name) {
  return page
    .locator(".plugin-card")
    .filter({ has: page.locator(".plugin-card__name", { hasText: name }) });
}

async function openSettingsSection(page, section) {
  await expect(page.locator("#settings-window")).toBeHidden();
  await page.locator("#settings-btn").click();
  await expect(page.locator("#settings-window")).toBeVisible();
  await page.locator(`.settings-nav__item[data-section-id="${section}"]`).click();
}

async function openPluginSettings(page) {
  await openSettingsSection(page, "plugins");
  await expect(pluginCard(page, "E2E Demo")).toBeVisible();
}

async function pluginSnapshot(page, server) {
  const response = await page.request.get(`${server.baseURL}/api/plugins`);
  expect(response.ok()).toBe(true);
  return await response.json();
}

function toastWithText(page, text) {
  return page.locator(".toast").filter({ hasText: text });
}

test("homepage loads the shell, mounts the system view and shows the failure card", async ({
  page,
  server,
}) => {
  await expect(page).toHaveTitle(/系统 · Trellis/);
  await expect(page.locator("#shell-nav")).toContainText("系统");
  await expect(page.locator("#view-title")).toHaveText("系统");
  await expect(page.locator("#shell-main .view-system")).toBeVisible();

  // The e2e.jobs plugin submitted a managed job during apply; the system view
  // renders it after a refresh once the history entry has settled.
  await expect
    .poll(async () => {
      const response = await page.request.get(`${server.baseURL}/api/jobs`);
      const payload = await response.json();
      return payload.jobs.find(
        (job) => job.plugin_id === "e2e.jobs" && job.name === "e2e-task",
      )?.state;
    })
    .toBe("succeeded");
  await page.locator("#shell-main .view-system").getByRole("button", { name: "刷新" }).click();
  const backgroundJobs = page.locator(".view-system .sys-group").filter({
    has: page.locator("h2", { hasText: "后台任务" }),
  });
  await expect(backgroundJobs).toContainText("e2e.jobs · e2e-task");
  await expect(backgroundJobs).toContainText("已完成");

  // The e2e.brokenui plugin registered a view whose ES module is missing. It is
  // isolated to a contribution error card; the shell and built-in view still boot.
  const failureCard = page.locator('.contrib-error[data-contrib-id="e2e-broken"]');
  await expect(failureCard).toBeVisible();
  await expect(failureCard).toContainText("contrib_import_failed");
});

test("the settings window mounts every built-in section", async ({ page }) => {
  await page.locator("#settings-btn").click();
  await expect(page.locator("#settings-window")).toBeVisible();

  for (const [section, heading] of [
    ["appearance", "外观"],
    ["plugins", "插件与版本"],
    ["panels", "面板"],
    ["system", "系统"],
  ]) {
    await page.locator(`.settings-nav__item[data-section-id="${section}"]`).click();
    await expect(
      page.locator(`#settings-section-${section} .settings-section__title`),
    ).toHaveText(heading);
    await expect(page.locator(`#settings-section-${section}`)).toBeVisible();
  }

  await page.locator('.settings-nav__item[data-section-id="plugins"]').click();
  await expect(pluginCard(page, "E2E Demo")).toBeVisible();
  await expect(pluginCard(page, "E2E Slow")).toBeVisible();
  await expect(pluginCard(page, "E2E Failed")).toBeVisible();
  await expect(
    page.locator('.plugin-card[data-state="failed"]', { hasText: "E2E Failed" }),
  ).toContainText("失败");
});

test("plugin config save and enable/disable use the baseui settings flow", async ({
  page,
  server,
}) => {
  await openPluginSettings(page);

  await pluginCard(page, "E2E Demo").locator(".plugin-card__name").click();
  const dialog = page.getByRole("dialog", { name: "E2E Demo" });
  await expect(dialog).toBeVisible();
  await dialog.locator('input[aria-label="标签"]').fill("beta");
  await dialog.getByRole("button", { name: "保存配置" }).click();

  await expect(toastWithText(page, "配置已保存并生效")).toBeVisible();
  await expect(dialog).toBeHidden();
  await expect
    .poll(async () => {
      const payload = await pluginSnapshot(page, server);
      return payload.plugins.find((plugin) => plugin.id === "e2e.demo")?.config?.label;
    })
    .toBe("beta");

  const toggle = pluginCard(page, "E2E Demo").locator('input[type="checkbox"]');
  await expect(toggle).toBeChecked();
  await pluginCard(page, "E2E Demo").locator(".switch").click();
  await expect(toastWithText(page, "E2E Demo：停用")).toBeVisible();
  await expect
    .poll(async () => {
      const payload = await pluginSnapshot(page, server);
      return payload.plugins.find((plugin) => plugin.id === "e2e.demo")?.enabled;
    })
    .toBe(false);
});

test("503 plugin_write_busy from a same-plugin write becomes a specific toast", async ({
  page,
  server,
}) => {
  await openPluginSettings(page);
  await expect(pluginCard(page, "E2E Slow")).toBeVisible();

  const payload = await pluginSnapshot(page, server);
  const slow = payload.plugins.find((plugin) => plugin.id === "e2e.slow");
  expect(slow).toBeTruthy();
  const slowWrite = page.request.put(`${server.baseURL}/api/plugins/e2e.slow/config`, {
    headers: { "X-Trellis-Client": "webui" },
    data: {
      config: { delay_seconds: 4.0 },
      ...(slow.config_revision ? { expected_revision: slow.config_revision } : {}),
    },
  });

  await expect
    .poll(async () => {
      const current = await pluginSnapshot(page, server);
      return current.plugins.find((plugin) => plugin.id === "e2e.slow")?.state;
    })
    .toBe("reloading");

  const toggle = pluginCard(page, "E2E Slow").locator('input[type="checkbox"]');
  await expect(toggle).toBeChecked();
  await pluginCard(page, "E2E Slow").locator(".switch").click();

  const toast = toastWithText(page, "正在应用配置");
  await expect(toast).toContainText("插件 e2e.slow 正在应用配置，请稍候");
  await expect(toast).toContainText("本次请求未执行");
  await expect(toast).toContainText("不会自动重试");

  const response = await slowWrite;
  expect(response.ok()).toBe(true);
  await expect
    .poll(async () => {
      const current = await pluginSnapshot(page, server);
      const plugin = current.plugins.find((item) => item.id === "e2e.slow");
      return plugin?.state === "active" && plugin?.enabled === true;
    })
    .toBe(true);
  await expect(pluginCard(page, "E2E Slow").locator('input[type="checkbox"]')).toBeChecked();
});

test("theme and mode changes reach the document and persist through the API", async ({
  page,
  server,
}) => {
  await openSettingsSection(page, "appearance");
  const appearance = page.locator("#settings-section-appearance");
  await expect(appearance.locator(".theme-tile")).toHaveCount(2);

  await appearance.locator('.theme-tile[data-theme-id="yora.lastlight"]').click();
  await expect(page.locator("html")).toHaveAttribute("data-theme", "yora.lastlight");
  await expect(toastWithText(page, "主题已更新")).toBeVisible();

  await appearance.getByRole("button", { name: "深色" }).click();
  await expect(page.locator("html")).toHaveAttribute("data-mode", "dark");

  const response = await page.request.get(`${server.baseURL}/api/themes`);
  const themes = await response.json();
  expect(themes.active).toBe("yora.lastlight");
  expect(themes.mode).toBe("dark");
});
