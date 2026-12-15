/* The one and only transport to the launcher (http-api.md §1, §10).
 *
 * Rules encoded here so no caller can forget them:
 *  - every non-GET/HEAD request carries `X-Trellis-Client: webui` (CSRF guard);
 *  - every request carries `X-Trellis-Token` when the bootstrap token is set;
 *  - request bodies are JSON with `Content-Type: application/json`;
 *  - errors are surfaced as ApiError with the stable `code` from the envelope —
 *    the UI branches on `code`, never on the message text.
 */

import { BOOT, TOKEN } from "./boot.js";

const SAFE_METHODS = new Set(["GET", "HEAD", "OPTIONS"]);

export class ApiError extends Error {
  constructor({ status = 0, code = "network_error", message = "请求失败", details = null, requestId = null } = {}) {
    super(message);
    this.name = "ApiError";
    this.status = status;
    this.code = code;
    this.details = details;
    this.requestId = requestId;
  }
}

function buildUrl(path, query) {
  const url = new URL(path, window.location.origin);
  if (query && typeof query === "object") {
    for (const [key, value] of Object.entries(query)) {
      if (value === undefined || value === null || value === "") continue;
      if (Array.isArray(value)) {
        for (const item of value) url.searchParams.append(key, String(item));
      } else {
        url.searchParams.set(key, String(value));
      }
    }
  }
  return url;
}

export async function request(path, options = {}) {
  const { method = "GET", body, query, headers = {}, signal, accept = "json" } = options;
  const verb = String(method).toUpperCase();
  const url = buildUrl(path, query);
  const finalHeaders = { ...headers };
  if (TOKEN) finalHeaders["X-Trellis-Token"] = TOKEN;
  const init = {
    method: verb,
    headers: finalHeaders,
    credentials: "same-origin",
    cache: "no-store",
    signal,
  };
  if (!SAFE_METHODS.has(verb)) {
    init.headers["X-Trellis-Client"] = "webui";
    init.headers["Content-Type"] = "application/json";
    init.body = JSON.stringify(body === undefined ? {} : body);
  } else if (body !== undefined) {
    init.body = JSON.stringify(body);
  }

  let response;
  try {
    response = await fetch(url, init);
  } catch (error) {
    if (error?.name === "AbortError") throw error;
    throw new ApiError({
      code: "network_error",
      message: "无法连接本地启动器服务",
      details: { cause: String(error?.message || error) },
    });
  }

  const contentType = response.headers.get("content-type") || "";
  let payload = null;
  if (response.status !== 204) {
    if (contentType.includes("application/json")) {
      payload = await response.json().catch(() => null);
    } else if (accept === "text" || contentType.startsWith("text/")) {
      payload = await response.text().catch(() => "");
    }
  }

  if (!response.ok) {
    const envelope = payload && typeof payload === "object" ? payload.error : null;
    throw new ApiError({
      status: response.status,
      code: envelope?.code || `http_${response.status}`,
      message: envelope?.message || `请求失败（HTTP ${response.status}）`,
      details: envelope?.details ?? null,
      requestId: envelope?.request_id || response.headers.get("x-request-id"),
    });
  }
  return payload;
}

export const api = {
  // items / scan / open (http-api.md §4)
  items: (query) => request("/api/items", { query }),
  scan: (body = { reason: "manual" }) => request("/api/scan", { method: "POST", body }),
  open: (body) => request("/api/open", { method: "POST", body }),

  // search engines / deep links (http-api.md §5)
  engines: (query) => request("/api/search/engines", { query }),
  saveEngine: (engine) => request("/api/search/engines", { method: "POST", body: engine }),
  deleteEngine: (engineId) =>
    request(`/api/search/engines/${encodeURIComponent(engineId)}`, { method: "DELETE" }),
  launch: (engineId, values) =>
    request("/api/search/launch", {
      method: "POST",
      body: { engine_id: engineId, values: values || {} },
    }),

  // browsers / folders (http-api.md §6)
  browsers: (refresh = false) =>
    request("/api/browsers", refresh ? { query: { refresh: "true" } } : undefined),
  setDefaultBrowser: (body) => request("/api/browsers/default", { method: "PUT", body }),
  folders: () => request("/api/folders"),
  saveFolders: (roots) => request("/api/folders", { method: "PUT", body: { roots } }),

  // plugins / themes (http-api.md §7, §8)
  plugins: () => request("/api/plugins"),
  // Optional CAS token (`http-api.md` §7.1). The two plugin writes use different
  // token domains: toggle = global `disabled` list revision, config = that
  // plugin's `config_revision`. An empty/missing string means "no config service"
  // and keeps the legacy body without the CAS field.
  togglePlugin: (pluginId, enabled, { expectedRevision } = {}) => {
    const body = { enabled: Boolean(enabled) };
    if (typeof expectedRevision === "string" && expectedRevision.length > 0) {
      body.expected_revision = expectedRevision;
    }
    return request(`/api/plugins/${encodeURIComponent(pluginId)}/toggle`, {
      method: "POST",
      body,
    });
  },
  savePluginConfig: (pluginId, config, { expectedRevision } = {}) => {
    const body = { config };
    if (typeof expectedRevision === "string" && expectedRevision.length > 0) {
      body.expected_revision = expectedRevision;
    }
    return request(`/api/plugins/${encodeURIComponent(pluginId)}/config`, {
      method: "PUT",
      body,
    });
  },

  // workbench presets (http-api.md §7.4, workbenches.md)
  workbenches: () => request("/api/workbenches"),
  workbench: (workbenchId) =>
    request(`/api/workbenches/${encodeURIComponent(workbenchId)}`),
  applyWorkbench: (workbenchId) =>
    request(`/api/workbenches/${encodeURIComponent(workbenchId)}/apply`, {
      method: "POST",
      body: {},
    }),

  // Imported backgrounds (baseui 0.7.0, http-api.md §8.5): one content-addressed
  // file per image; the client downsizes with canvas before uploading.
  uploadBackground: ({ contentType, data }) =>
    request("/api/baseui/backgrounds", {
      method: "POST",
      body: { content_type: contentType, data },
    }),
  deleteBackground: (backgroundId) =>
    request(`/api/baseui/backgrounds/${encodeURIComponent(backgroundId)}`, {
      method: "DELETE",
    }),

  themes: () => request("/api/themes"),
  setTheme: (themeId, mode) =>
    request("/api/themes/active", {
      method: "PUT",
      body: mode ? { theme_id: themeId, mode } : { theme_id: themeId },
    }),

  // webui slots / system (http-api.md §8.3, §9)
  widgets: () => request("/api/webui/widgets"),
  webuiSettings: () => request("/api/webui/settings"),
  health: () => request("/api/health"),
  jobs: () => request("/api/jobs"),

  // kernel open / reveal of a well-known location (http-api.md §9.3).
  // Only the documented enum keys are accepted — never an arbitrary path.
  openPath: (key, action = "open") =>
    request("/api/shell/open", { method: "POST", body: { key, action } }),

  panelSubmit: (panel, values) => {
    if (!panel?.api) throw new ApiError({ code: "capability_unavailable", message: "面板未声明提交端点" });
    return request(panel.api, { method: "PUT", body: values || {} });
  },
};

/** Human-readable explanation for an envelope code (never matched on message text). */
export function explainError(error) {
  const code = error?.code || "network_error";
  const table = {
    network_error: "无法连接本地服务，请确认启动器仍在运行。",
    forbidden: "请求被拒绝：可能是 token 或客户端请求头缺失。",
    not_found: "服务或资源不存在（对应插件可能未启用）。",
    unknown_plugin: "未知插件 id。",
    unknown_engine: "未知搜索引擎。",
    builtin_engine_immutable: "内置引擎不可删除，可将其禁用。",
    unknown_theme: "未知主题。",
    missing_param: "缺少必填参数。",
    target_missing: "目标路径不存在（可能尚未生成）。",
    template_error: "URL 模板不合法。",
    invalid_request: "请求参数不合法。",
    config_invalid: "配置校验失败。",
    config_conflict: "配置已被其他会话修改，请刷新后再保存。",
    plugin_write_busy: "该插件的另一个操作仍在进行，请稍后重试；若长时间不恢复，可重启启动器。",
    incompatible: "插件与当前启动器版本不兼容。",
    workbench_invalid: "工作台预检未通过，未做任何改动。",
    unknown_workbench: "未知工作台预设。",
    workbench_state_invalid: "工作台状态文件有问题，优先级覆盖未生效。",
    capability_unavailable: "当前 UI 未声明该能力。",
    service_unavailable: "对应服务尚未就绪。",
    scan_in_progress: "已有扫描正在进行，请稍后再试。",
    payload_too_large: "上传内容超过服务端上限（16 MiB），请换一张更小的图片。",
    unsupported_media_type: "请求体必须是 application/json。",
    internal_error: "服务内部错误，详见启动器日志。",
  };
  return table[code] || error?.message || "未知错误";
}

/** Human-readable explanation for `POST /api/shell/open` failures (http-api.md §9.3). */
export function explainOpenError(error) {
  if (error?.code === "target_missing") return "目标路径还不存在（可能尚未生成）。";
  if (error?.code === "capability_unavailable") {
    return "当前会话无法打开文件管理器（无桌面环境或缺少系统工具）。";
  }
  return explainError(error);
}

/** True when a write was rejected because the caller's CAS token was stale (409). */
export function isConflict(error) {
  return error?.code === "config_conflict";
}

/** True when a write was rejected before it started because another write held the lock. */
export function isWriteBusy(error) {
  return error?.code === "plugin_write_busy";
}

const BUSY_ACTION_TEXT = Object.freeze({
  enable: "正在启用插件",
  disable: "正在停用插件",
  activate: "正在启用插件",
  deactivate: "正在停用插件",
  set_config: "正在应用配置",
  apply: "正在应用配置",
  applying: "正在应用配置",
  reload: "正在重载配置",
  reloading: "正在重载配置",
  dispose: "正在卸载插件",
  prepare: "正在准备插件",
  toggle: "正在切换插件状态",
});

/**
 * Turn a `503 plugin_write_busy` response into the concrete holder sentence
 * (http-api.md §7.2/§7.3). The rejected request's action and the holder's
 * action/state both come from `error.details`; never infer them from config.
 */
export function explainWriteBusy(error) {
  const details =
    error?.details && typeof error.details === "object" ? error.details : {};
  const holder =
    details.holder && typeof details.holder === "object" ? details.holder : {};
  const operation = typeof holder.operation === "string" ? holder.operation : "";
  const state = typeof holder.state === "string" ? holder.state : "";
  const holderId =
    typeof holder.plugin_id === "string" ? holder.plugin_id.trim() : "";
  const fallbackId =
    typeof details.plugin_id === "string" ? details.plugin_id.trim() : "";
  const action =
    BUSY_ACTION_TEXT[operation] ||
    BUSY_ACTION_TEXT[state] ||
    "当前正忙";
  const name = holderId || fallbackId;
  const detail =
    "本次请求未执行，也不会自动重试；请等待当前操作结束后再试。若长时间不恢复，可重启启动器。";
  // Workbench applies hold a service-level single-flight lock. Their holder
  // names a preset (`holder.scope="workbench"` / `holder.preset_id`), not a
  // plugin, so keep the same sentence shape but name the occupying workbench.
  const scope =
    typeof holder.scope === "string"
      ? holder.scope
      : typeof details.scope === "string"
        ? details.scope
        : "";
  const presetId =
    typeof holder.preset_id === "string" && holder.preset_id.trim()
      ? holder.preset_id.trim()
      : typeof details.preset_id === "string" && details.preset_id.trim()
        ? details.preset_id.trim()
        : "";
  if (!name && scope === "workbench") {
    const label = presetId ? `工作台 ${presetId}` : "工作台";
    return { title: `${label} 正在切换，请稍候`, detail };
  }
  return {
    title: name ? `插件 ${name} ${action}，请稍候` : `${action}，请稍候`,
    detail,
  };
}
