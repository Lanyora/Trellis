import assert from "node:assert/strict";
import { afterEach, test } from "node:test";

import { installDom } from "./dom.mjs";

installDom();

const {
  ApiError,
  api,
  explainError,
  explainOpenError,
  explainWriteBusy,
  isConflict,
  isWriteBusy,
  request,
} = await import("../../../src/trellis/plugins/baseui/web/js/api.js");

const originalFetch = globalThis.fetch;

afterEach(() => {
  globalThis.fetch = originalFetch;
});

function jsonResponse(body, status = 200, headers = {}) {
  return new Response(JSON.stringify(body), {
    status,
    headers: { "content-type": "application/json", ...headers },
  });
}

test("write requests carry CSRF, JSON and the CAS token; GET stays clean", async () => {
  const calls = [];
  globalThis.fetch = async (url, init) => {
    calls.push({ url, init });
    return jsonResponse({ applied: true, state: "disabled" });
  };

  await api.togglePlugin("e2e.demo", false, { expectedRevision: "disabled-r1" });
  await api.plugins();

  assert.equal(calls.length, 2);
  const [write, read] = calls;
  assert.equal(write.url.pathname, "/api/plugins/e2e.demo/toggle");
  assert.equal(write.init.method, "POST");
  assert.equal(write.init.headers["X-Trellis-Client"], "webui");
  assert.equal(write.init.headers["Content-Type"], "application/json");
  assert.equal(write.init.credentials, "same-origin");
  assert.equal(write.init.cache, "no-store");
  assert.deepEqual(JSON.parse(write.init.body), {
    enabled: false,
    expected_revision: "disabled-r1",
  });

  assert.equal(read.url.pathname, "/api/plugins");
  assert.equal(read.init.method, "GET");
  assert.equal(read.init.headers["X-Trellis-Client"], undefined);
  assert.equal(read.init.body, undefined);
});

test("plugin config writes use their own CAS domain", async () => {
  let seen;
  globalThis.fetch = async (url, init) => {
    seen = { url, init };
    return jsonResponse({ applied: true });
  };

  await api.savePluginConfig("e2e.demo", { label: "beta" }, { expectedRevision: "cfg-7" });

  assert.equal(seen.url.pathname, "/api/plugins/e2e.demo/config");
  assert.equal(seen.init.method, "PUT");
  assert.deepEqual(JSON.parse(seen.init.body), {
    config: { label: "beta" },
    expected_revision: "cfg-7",
  });
});

test("workbench list, detail and apply use the documented endpoints", async () => {
  const calls = [];
  globalThis.fetch = async (url, init) => {
    calls.push({ url, init });
    return jsonResponse(
      url.pathname.endsWith("/apply")
        ? { id: "team.one", applied: true, success: true }
        : { workbenches: [] },
    );
  };

  await api.workbenches();
  await api.workbench("team.one");
  await api.applyWorkbench("team.one");

  assert.equal(calls.length, 3);
  const [list, detail, apply] = calls;
  assert.equal(list.url.pathname, "/api/workbenches");
  assert.equal(list.init.method, "GET");
  assert.equal(list.init.headers["X-Trellis-Client"], undefined);

  assert.equal(detail.url.pathname, "/api/workbenches/team.one");
  assert.equal(detail.init.method, "GET");

  assert.equal(apply.url.pathname, "/api/workbenches/team.one/apply");
  assert.equal(apply.init.method, "POST");
  assert.equal(apply.init.headers["X-Trellis-Client"], "webui");
  assert.equal(apply.init.headers["Content-Type"], "application/json");
  assert.equal(apply.init.credentials, "same-origin");
  assert.deepEqual(JSON.parse(apply.init.body), {});
});

test("error envelopes become ApiError with the stable code and details", async () => {
  const details = {
    plugin_id: "rejected",
    operation: "disable",
    timeout_seconds: 2.0,
    holder: {
      plugin_id: "holder",
      operation: "set_config",
      started_at: "2026-12-15T04:00:00Z",
      state: "reloading",
    },
  };
  globalThis.fetch = async () =>
    jsonResponse(
      {
        error: {
          code: "plugin_write_busy",
          message: "该插件的写操作仍忙",
          details,
          request_id: "req-9",
        },
      },
      503,
      { "x-request-id": "req-9" },
    );

  await assert.rejects(
    () => request("/api/plugins/rejected/toggle", { method: "POST", body: { enabled: false } }),
    (error) => {
      assert.ok(error instanceof ApiError);
      assert.equal(error.status, 503);
      assert.equal(error.code, "plugin_write_busy");
      assert.deepEqual(error.details, details);
      assert.equal(error.requestId, "req-9");
      return true;
    },
  );
});

test("network failures use the documented network_error code", async () => {
  globalThis.fetch = async () => {
    throw new TypeError("fetch failed");
  };
  await assert.rejects(
    () => api.health(),
    (error) => {
      assert.ok(error instanceof ApiError);
      assert.equal(error.code, "network_error");
      assert.match(error.message, /无法连接/);
      return true;
    },
  );
});

test("explainWriteBusy names the holder's action and falls back safely", () => {
  const detailed = explainWriteBusy({
    code: "plugin_write_busy",
    details: {
      plugin_id: "rejected",
      holder: {
        plugin_id: "holder",
        operation: "set_config",
        state: "reloading",
      },
    },
  });
  assert.equal(detailed.title, "插件 holder 正在应用配置，请稍候");
  assert.match(detailed.detail, /本次请求未执行/);
  assert.match(detailed.detail, /不会自动重试/);

  const stateOnly = explainWriteBusy({
    details: { holder: { plugin_id: "holder", state: "reloading" } },
  });
  assert.equal(stateOnly.title, "插件 holder 正在重载配置，请稍候");

  const fallback = explainWriteBusy({
    details: { plugin_id: "rejected", holder: { plugin_id: "holder" } },
  });
  assert.equal(fallback.title, "插件 holder 当前正忙，请稍候");

  const workbench = explainWriteBusy({
    code: "plugin_write_busy",
    details: {
      scope: "workbench",
      operation: "apply",
      preset_id: "team.one",
      holder: { scope: "workbench", operation: "apply", preset_id: "team.two" },
    },
  });
  assert.equal(workbench.title, "工作台 team.two 正在切换，请稍候");
  assert.match(workbench.detail, /本次请求未执行/);

  assert.equal(explainWriteBusy({}).title, "当前正忙，请稍候");
});

test("code helpers branch only on error codes", () => {
  assert.equal(isConflict({ code: "config_conflict" }), true);
  assert.equal(isConflict({ code: "plugin_write_busy" }), false);
  assert.equal(isWriteBusy({ code: "plugin_write_busy" }), true);
  assert.equal(explainOpenError({ code: "target_missing" }), "目标路径还不存在（可能尚未生成）。");
  assert.match(explainOpenError({ code: "capability_unavailable" }), /无法打开文件管理器/);
  assert.match(explainError({ code: "config_conflict" }), /已被其他会话修改/);
  assert.equal(explainError({ code: "not_a_code", message: "自定义错误" }), "自定义错误");
});
