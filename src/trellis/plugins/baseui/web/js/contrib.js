/* Contribution loader (U1).
 *
 * A contribution is a same-origin ES module that exports:
 *   UI_API: number            — must satisfy Math.floor(UI_API) === UI_API_ROOT
 *   apply(ui): Function|void  — registers its seats; returned function = disposer
 *
 * The loader is deliberately paranoid but never fatal: every contribution is
 * loaded in its own try/catch, and a failure renders an error card (id + phase +
 * reason + retry) in the shell diagnostics region while the shell and the other
 * contributions keep working. Nothing here touches the network — modules are
 * fetched by the browser with the page's own CSP
 * (`script-src 'self' 'wasm-unsafe-eval'`).
 */

import { UI_API_ROOT } from "./contract.js";
import { el } from "./ui.js";

const LOAD_TIMEOUT_MS = 5000;
const ERROR_REGION_ID = "shell-audit";

const defaultImportModule = (url) => import(url.href);

/** Ledger of contribution-level disposers (module `apply` return values). */
const contributionDisposers = [];

function loaderError(phase, code, message, details = {}) {
  const error = new Error(message);
  error.name = "ContributionError";
  error.phase = phase;
  error.code = code;
  error.details = details;
  return error;
}

/** Resolve `raw` against the page origin and refuse anything cross-origin. */
export function sameOriginUrl(raw, { field = "es_module" } = {}) {
  if (typeof raw !== "string" || !raw.trim()) {
    throw loaderError("validate", "contrib_invalid_url", `${field} 必须是非空字符串`, { field });
  }
  let url;
  try {
    url = new URL(raw.trim(), window.location.origin);
  } catch (cause) {
    throw loaderError("validate", "contrib_invalid_url", `${field} 不是合法 URL：${raw}`, {
      field,
      cause: String(cause),
    });
  }
  if (url.origin !== window.location.origin) {
    throw loaderError("validate", "contrib_cross_origin", `${field} 必须同源，已拒绝：${raw}`, {
      field,
      origin: url.origin,
    });
  }
  return url;
}

function withTimeout(promise, ms, label) {
  if (!Number.isFinite(ms) || ms <= 0) return promise;
  return new Promise((resolve, reject) => {
    const timer = window.setTimeout(() => {
      reject(loaderError("import", "contrib_timeout", `${label} 加载超时（${ms}ms）`, {}));
    }, ms);
    promise.then(
      (value) => {
        window.clearTimeout(timer);
        resolve(value);
      },
      (error) => {
        window.clearTimeout(timer);
        reject(error);
      },
    );
  });
}

function errorRegion() {
  return document.getElementById(ERROR_REGION_ID);
}

function describeError(error) {
  const phase = error?.phase || "import";
  const code = error?.code || "contrib_failed";
  const message = error?.message || String(error);
  return { phase, code, message };
}

function renderErrorCard(spec, error, onRetry) {
  const host = errorRegion();
  if (!host) {
    console.error("[trellis] contribution failed (no diagnostics region)", spec?.id, error);
    return null;
  }
  const { phase, code, message } = describeError(error);
  const card = el(
    "div",
    {
      class: "contrib-error",
      dataset: { contribId: String(spec?.id ?? "?") },
      attrs: { role: "alert" },
    },
    el("div", { class: "contrib-error__title", text: `贡献加载失败：${spec?.id ?? "?"}` }),
    el("p", {
      class: "contrib-error__detail",
      text: `${phase} · ${code} · ${message}`,
    }),
    el("button", {
      class: "btn btn--ghost btn--sm",
      type: "button",
      text: "重试",
      on: {
        click: () => {
          card.remove();
          onRetry();
        },
      },
    }),
  );
  host.hidden = false;
  host.append(card);
  return card;
}

function removeErrorCard(id) {
  const host = errorRegion();
  if (!host) return;
  for (const node of host.querySelectorAll(`.contrib-error[data-contrib-id="${CSS.escape(id)}"]`)) {
    node.remove();
  }
  if (!host.querySelector(".contrib-error, .shell-audit__item")) host.hidden = true;
}

/** Inject (and remember) the contribution-scoped stylesheets. */
function applyStyles(spec) {
  const styles = Array.isArray(spec?.styles) ? spec.styles : [];
  const links = [];
  for (const raw of styles) {
    const url = sameOriginUrl(raw, { field: "styles" });
    const link = document.createElement("link");
    link.rel = "stylesheet";
    link.href = url.href;
    link.dataset.contribStyle = String(spec.id);
    document.head.append(link);
    links.push(link);
  }
  return () => {
    for (const link of links) link.remove();
  };
}

async function loadOne(spec, ui, importModule) {
  if (!spec || typeof spec !== "object" || typeof spec.id !== "string" || !spec.id.trim()) {
    throw loaderError("validate", "contrib_invalid_spec", "贡献定义缺少 id", {});
  }
  const contributionId = spec.id.trim();
  const url = sameOriginUrl(spec.es_module);
  let module;
  try {
    module = await withTimeout(
      Promise.resolve().then(() => importModule(url)),
      LOAD_TIMEOUT_MS,
      `贡献 ${contributionId}`,
    );
  } catch (error) {
    if (error?.name === "ContributionError") throw error;
    throw loaderError("import", "contrib_import_failed", `模块加载失败：${error?.message || error}`, {
      url: url.href,
    });
  }

  // ── handshake: major version only, no best-effort compatibility (INV-10) ──
  const declaredApi = module?.UI_API;
  if (typeof declaredApi !== "number" || !Number.isFinite(declaredApi)) {
    throw loaderError(
      "handshake",
      "contrib_ui_api_missing",
      `贡献 ${contributionId} 必须导出数字型 UI_API（shell=${UI_API_ROOT}）`,
      {},
    );
  }
  if (Math.floor(declaredApi) !== UI_API_ROOT) {
    throw loaderError(
      "handshake",
      "contrib_ui_api_mismatch",
      `贡献 ${contributionId} 的 UI_API=${declaredApi} 与 shell 主版本 ${UI_API_ROOT} 不兼容`,
      { contributionUiApi: declaredApi, shellUiApiRoot: UI_API_ROOT },
    );
  }

  if (typeof module.apply !== "function") {
    throw loaderError("apply", "contrib_apply_missing", `贡献 ${contributionId} 没有导出 apply(ui)`, {});
  }

  // Per-contribution effect ledger: when `apply` throws half-way through, the
  // registrations it already made are rolled back instead of leaking (INV-3).
  const scopedDisposers = [];
  const scopedUi = Object.freeze({
    ...ui,
    register: (seatId, spec) => {
      const dispose = ui.register(seatId, spec);
      scopedDisposers.push(dispose);
      return dispose;
    },
    whenSeat: (seatId, callback) => {
      const off = ui.whenSeat(seatId, callback);
      scopedDisposers.push(off);
      return off;
    },
  });

  const removeStyles = applyStyles(spec);
  let disposer = null;
  try {
    const result = await module.apply(scopedUi);
    if (typeof result === "function") disposer = result;
  } catch (error) {
    removeStyles();
    for (const dispose of scopedDisposers.reverse()) {
      try {
        dispose();
      } catch (rollbackError) {
        console.error(`[trellis] contribution ${contributionId} rollback failed`, rollbackError);
      }
    }
    throw loaderError("apply", error?.code || "contrib_apply_failed", `apply(ui) 失败：${error?.message || error}`, {});
  }
  // The returned wrapper owns the module-level disposer so teardownContributions()
  // cannot dispose the same contribution twice.
  return () => {
    removeStyles();
    if (typeof disposer === "function") {
      try {
        disposer();
      } catch (error) {
        console.error(`[trellis] contribution ${contributionId} disposer failed`, error);
      }
    }
  };
}

/**
 * Load every contribution in order; failures are isolated per contribution.
 *
 * @param {Array<object>} specs contribution descriptors
 * @param {object} ui frozen facade created by `createUiFacade`
 * @param {{importModule?: (url: URL) => Promise<object>|object}} [options]
 *   injectable module importer for tests (defaults to dynamic `import`)
 * @returns {Promise<{mounted: string[], failed: Array<{id: string, phase: string, error: Error}>}>}
 */
export async function loadContributions(specs, ui, { importModule = defaultImportModule } = {}) {
  const list = Array.isArray(specs) ? specs.filter(Boolean) : [];
  const mounted = [];
  const failed = [];
  for (const spec of list) {
    const contributionId = String(spec?.id ?? "?");
    try {
      const dispose = await loadOne(spec, ui, importModule);
      contributionDisposers.push(dispose);
      mounted.push(contributionId);
      removeErrorCard(contributionId);
      console.info(`[trellis] contribution loaded: ${contributionId}`);
    } catch (error) {
      const info = describeError(error);
      failed.push({ id: contributionId, phase: info.phase, error });
      console.error(`[trellis] contribution failed: ${contributionId}`, info.phase, info.code, error);
      renderErrorCard(spec, error, () => retry(spec, ui, mounted, importModule));
    }
  }
  return { mounted, failed };
}

async function retry(spec, ui, mounted, importModule) {
  const contributionId = String(spec?.id ?? "?");
  try {
    const dispose = await loadOne(spec, ui, importModule);
    contributionDisposers.push(dispose);
    if (Array.isArray(mounted) && !mounted.includes(contributionId)) mounted.push(contributionId);
    removeErrorCard(contributionId);
    console.info(`[trellis] contribution retried successfully: ${contributionId}`);
    window.dispatchEvent(new CustomEvent("trellis:contributions-changed", { detail: { id: contributionId } }));
  } catch (error) {
    const info = describeError(error);
    console.error(`[trellis] contribution retry failed: ${contributionId}`, info.phase, info.code, error);
    renderErrorCard(spec, error, () => retry(spec, ui, mounted, importModule));
  }
}

/** Dispose every loaded contribution (reverse order) — called on page unload. */
export function teardownContributions() {
  for (const disposer of contributionDisposers.splice(0).reverse()) {
    try {
      disposer();
    } catch (error) {
      console.error("[trellis] contribution teardown failed", error);
    }
  }
}
