import assert from "node:assert/strict";
import { afterEach, beforeEach, test } from "node:test";

import { installDom, waitFor } from "./dom.mjs";

installDom();

const { loadContributions, sameOriginUrl, teardownContributions } = await import(
  "../../../src/trellis/plugins/baseui/web/js/contrib.js"
);
const { SeatRegistry, createUiFacade } = await import(
  "../../../src/trellis/plugins/baseui/web/js/contract.js"
);

function makeUi() {
  const registry = new SeatRegistry();
  registry.declare("main");
  return {
    registry,
    ui: createUiFacade(registry, { host: { id: "baseui", version: "0.8.1" } }),
  };
}

function loaderFor(modules) {
  return (url) => {
    const module = modules[url.pathname];
    if (!module) throw new Error(`no fake module for ${url.pathname}`);
    return module;
  };
}

beforeEach(() => {
  installDom();
});

afterEach(() => {
  teardownContributions();
});

test("sameOriginUrl refuses cross-origin contribution modules", () => {
  assert.throws(
    () => sameOriginUrl("https://evil.example/app.js"),
    (error) => {
      assert.equal(error.name, "ContributionError");
      assert.equal(error.phase, "validate");
      assert.equal(error.code, "contrib_cross_origin");
      return true;
    },
  );
  assert.throws(
    () => sameOriginUrl("", { field: "styles" }),
    (error) => error.code === "contrib_invalid_url" && error.details.field === "styles",
  );
});

test("a valid contribution is mounted and its disposer is called on teardown", async () => {
  const { registry, ui } = makeUi();
  let disposed = 0;
  const modules = {
    "/assets/plugins/ok.js": {
      UI_API: 1,
      apply: (facade) => {
        const dispose = facade.register("main", { id: "ok", es_module: "/ok.js" });
        return () => {
          disposed += 1;
          dispose();
        };
      },
    },
  };

  const result = await loadContributions(
    [{ id: "ok", es_module: "/assets/plugins/ok.js" }],
    ui,
    { importModule: loaderFor(modules) },
  );

  assert.deepEqual(result.mounted, ["ok"]);
  assert.deepEqual(result.failed, []);
  assert.equal(registry.entriesOf("main").length, 1);
  teardownContributions();
  assert.equal(disposed, 1);
  assert.equal(registry.entriesOf("main").length, 0);
});

test("UI_API handshake failures render an isolated error card", async () => {
  const { ui } = makeUi();
  const result = await loadContributions(
    [
      { id: "missing-api", es_module: "/missing-api.js" },
      { id: "too-new", es_module: "/too-new.js" },
    ],
    ui,
    {
      importModule: loaderFor({
        "/missing-api.js": { apply: () => {} },
        "/too-new.js": { UI_API: 2, apply: () => {} },
      }),
    },
  );

  assert.deepEqual(result.mounted, []);
  assert.deepEqual(
    result.failed.map((item) => [item.id, item.phase, item.error.code]),
    [
      ["missing-api", "handshake", "contrib_ui_api_missing"],
      ["too-new", "handshake", "contrib_ui_api_mismatch"],
    ],
  );

  const card = document.querySelector('.contrib-error[data-contrib-id="missing-api"]');
  assert.ok(card);
  assert.match(card.textContent, /贡献加载失败：missing-api/);
  assert.match(card.textContent, /contrib_ui_api_missing/);
  assert.equal(document.getElementById("shell-audit").hidden, false);
});

test("apply failures roll back half-registered contributions", async () => {
  const { registry, ui } = makeUi();
  const result = await loadContributions(
    [{ id: "rollback", es_module: "/rollback.js" }],
    ui,
    {
      importModule: loaderFor({
        "/rollback.js": {
          UI_API: 1,
          apply: (facade) => {
            facade.register("main", { id: "half", es_module: "/half.js" });
            throw new Error("boom");
          },
        },
      }),
    },
  );

  assert.equal(result.failed[0].phase, "apply");
  assert.equal(result.failed[0].error.code, "contrib_apply_failed");
  assert.deepEqual(registry.entriesOf("main"), []);
  assert.equal(document.querySelectorAll(".contrib-error").length, 1);

  const missingApply = await loadContributions(
    [{ id: "no-apply", es_module: "/no-apply.js" }],
    ui,
    { importModule: loaderFor({ "/no-apply.js": { UI_API: 1 } }) },
  );
  assert.equal(missingApply.failed[0].error.code, "contrib_apply_missing");
});

test("a failed contribution can be retried from its error card", async () => {
  const { registry, ui } = makeUi();
  let attempts = 0;
  const module = {
    UI_API: 1,
    apply: (facade) => facade.register("main", { id: "retry", es_module: "/retry.js" }),
  };
  const result = await loadContributions(
    [{ id: "retry", es_module: "/retry.js" }],
    ui,
    {
      importModule: () => {
        attempts += 1;
        if (attempts === 1) throw new Error("transient import failure");
        return module;
      },
    },
  );

  assert.equal(result.failed[0].phase, "import");
  const retryButton = document.querySelector(
    '.contrib-error[data-contrib-id="retry"] button',
  );
  assert.ok(retryButton);
  retryButton.click();
  await waitFor(() => registry.entriesOf("main").length === 1);
  assert.deepEqual(result.mounted, ["retry"]);
  assert.equal(document.querySelector(".contrib-error"), null);
});
