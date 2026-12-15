/* Built-in view: read-only system snapshot.
 *
 * Data comes exclusively from the documented HTTP API (`/api/health`,
 * `/api/plugins`, `/api/jobs`, `/api/folders`); nothing is cached across sessions. The view
 * is a second contribution registered exactly like a plugin would register one,
 * which is what proves the shell stays thin (U1 acceptance).
 *
 * Visual contract (baseui 0.3.0): settings-window-style row lists (`.kv--rows`
 * + hairline separators), never a stack of cards. `props.api` /
 * `props.explainError` are plain derived props (INV-4).
 */

import { hasCapability } from "../../js/boot.js";
import { badge, clear, el, fmtAgo, fmtDuration, fmtNumber, pathActions, pluginIcon } from "../../js/ui.js";
import { startUptimeTicker } from "../../js/uptime.js";

export const UI_API = 1;
export const id = "system";

const STATE_TONES = {
  active: "ok",
  overridden: "warn",
  disabled: "",
  failed: "danger",
  waiting: "accent",
};

/** Human labels: the UI never shows the kernel's raw state ids. */
const STATE_LABELS = {
  active: "运行",
  overridden: "被覆盖",
  disabled: "停用",
  failed: "失败",
  waiting: "等待",
};

const STATUS_LABELS = { ok: "正常", degraded: "部分可用", starting: "启动中" };

/** Managed background jobs (T2): state words and badge tones. */
const JOB_STATE_LABELS = {
  queued: "排队",
  running: "运行中",
  succeeded: "已完成",
  failed: "失败",
  cancelled: "已取消",
  timed_out: "超时",
};
const JOB_STATE_TONES = {
  queued: "accent",
  running: "accent",
  succeeded: "ok",
  failed: "danger",
  cancelled: "warn",
  timed_out: "danger",
};

export function apply(ui) {
  return ui.register("main", {
    id,
    title: "系统",
    subtitle: "本机运行状态",
    order: 20,
    nav: true,
    icon: "monitor",
    mount,
  });
}

function mount(root, props = {}) {
  const api = props.api;
  const section = el("section", {
    class: "view view-system",
    attrs: { "aria-label": "系统" },
  });
  const meta = el("p", {
    class: "view-subtitle muted",
    attrs: { role: "status", "aria-live": "polite" },
    text: "正在读取系统状态…",
  });
  const refreshButton = el("button", {
    class: "btn btn--ghost btn--sm",
    type: "button",
    text: "刷新",
  });
  const body = el("div", { class: "sys" });
  section.append(
    el(
      "div",
      { class: "section-head" },
      meta,
      el("div", { class: "section-head__tools" }, refreshButton),
    ),
    body,
  );
  root.append(section);

  let epoch = 0;
  let disposed = false;
  let ticker = null;

  const stopTicker = () => {
    if (ticker) {
      ticker.stop();
      ticker = null;
    }
  };

  const setMeta = (text) => {
    meta.textContent = text;
  };

  const group = (title, rows, { empty = "" } = {}) => {
    const box = el("section", { class: "sys-group" });
    box.append(el("h2", { class: "sys-group__title", text: title }));
    if (rows.length) {
      box.append(el("dl", { class: "kv kv--rows" }, ...rows));
    } else {
      box.append(el("p", { class: "sys-group__empty", text: empty || "暂无数据。" }));
    }
    return box;
  };

  const row = (label, value) =>
    el("div", { class: "kv__row" }, el("dt", { text: label }), el("dd", {}, value));

  // Every directory row is one semantic: the path itself (hover = full text,
  // click = copy) plus a single folder glyph that reveals it in the file
  // manager. Arbitrary paths (scan roots below) cannot use the enum-keyed HTTP
  // surface, so they keep the copy affordance and lose the glyph.
  const dirRow = (label, key, value) => row(label, [pathActions({ key, path: value })]);

  const errorBlock = (error) =>
    el(
      "div",
      { class: "error-state", attrs: { role: "alert" } },
      el("div", { class: "error-state__title", text: "系统信息读取失败" }),
      el("span", { class: "error-state__code", text: String(error?.code || "network_error") }),
      el("p", {
        class: "error-state__detail",
        text: String(props.explainError ? props.explainError(error) : error?.message || error),
      }),
    );

  async function reload({ silent = false } = {}) {
    const ticket = ++epoch;
    if (!silent) {
      refreshButton.disabled = true;
      setMeta("正在刷新…");
    }
    // `/api/folders` belongs to the integration package (Trellis-work). The base
    // shell must not call a route no plugin serves (browser console 404), so the
    // scan-directory block is only fetched when the host declares the capability.
    const foldersRequest = hasCapability("folders") ? api.folders() : Promise.resolve(null);
    const [health, plugins, folders, jobs] = await Promise.allSettled([
      api.health(),
      api.plugins(),
      foldersRequest,
      api.jobs(),
    ]);
    if (disposed || ticket !== epoch) return;
    refreshButton.disabled = false;

    const results = [health, plugins, folders, jobs];
    const failure = results.find((item) => item.status === "rejected");
    if (!results.some((item) => item.status === "fulfilled")) {
      if (silent) {
        // A background refresh must never wipe a readable snapshot.
        console.warn("[trellis] silent system refresh failed", failure?.reason);
        return;
      }
      stopTicker();
      clear(body);
      body.append(errorBlock(failure?.reason));
      setMeta("读取失败");
      return;
    }

    const healthData = health.status === "fulfilled" ? health.value : null;
    const pluginData = plugins.status === "fulfilled" ? plugins.value : null;
    const folderData = folders.status === "fulfilled" ? folders.value : null;
    const jobData = jobs.status === "fulfilled" ? jobs.value : null;
    render(healthData, pluginData, folderData, jobData);
    const stamp = new Date();
    setMeta(
      `${stamp.toLocaleTimeString("zh-CN")} · ${
        STATUS_LABELS[healthData?.status] || healthData?.status || "部分可用"
      }`,
    );
  }

  function render(healthData, pluginData, folderData, jobData) {
    stopTicker();
    clear(body);
    const counts = healthData?.counts || {};
    const pluginCounts = counts.plugins || {};
    const scan = healthData?.scan || {};
    // 运行时长：快照值 + 本地 1s 走字（T03）；30s 后静默重拉整份快照。
    const uptimeText = el("span", { text: fmtDuration(healthData?.uptime_s) });

    // ── runtime ───────────────────────────────────────────────────────────
    body.append(
      group("运行状态", [
        row("版本", String(healthData?.version || "—")),
        row("端口", String(healthData?.port ?? "—")),
        row("运行时长", uptimeText),
        row("启动项", fmtNumber(counts.items ?? 0)),
        row(
          "插件",
          `${pluginCounts.active ?? 0} 运行 / ${pluginCounts.overridden ?? 0} 覆盖 / ${
            pluginCounts.failed ?? 0
          } 失败`,
        ),
        row(
          "扫描",
          scan.watching
            ? `监听中 · 上次完成 ${fmtAgo(scan.last_finished_at)}`
            : "未监听",
        ),
        dirRow("Home", "home_dir", healthData?.home_dir),
        dirRow("数据目录", "data_dir", healthData?.data_dir),
        dirRow("插件目录", "plugins_dir", healthData?.plugins_dir),
        dirRow("插件数据", "plugin_data_dir", healthData?.plugin_data_dir),
      ]),
    );

    // ── warnings ──────────────────────────────────────────────────────────
    const warnings = Array.isArray(healthData?.warnings) ? healthData.warnings : [];
    body.append(
      group(
        "告警",
        warnings.map((warning) => row("告警", String(warning))),
        { empty: "没有告警。" },
      ),
    );

    // ── scan roots ────────────────────────────────────────────────────────
    const roots = Array.isArray(folderData?.roots) ? folderData.roots : [];
    body.append(
      group(
        "扫描目录",
        roots.map((item) => {
          const path = String(item?.path ?? "");
          return el(
            "div",
            { class: "kv__row" },
            el(
              "dt",
              {},
              item?.enabled === false ? badge("已禁用", "warn") : badge("启用中", "ok"),
            ),
            el(
              "dd",
              {},
              item?.enabled === false ? badge("已禁用", "warn") : badge("启用中", "ok"),
              pathActions({ path }),
            ),
          );
        }),
        { empty: "尚未添加扫描目录。" },
      ),
    );

    // ── plugins ───────────────────────────────────────────────────────────
    const pluginList = Array.isArray(pluginData?.plugins) ? pluginData.plugins : [];
    body.append(
      group(
        "插件",
        pluginList.map((plugin) => {
          const state = String(plugin?.state || "unknown");
          return el(
            "div",
            { class: "kv__row" },
            el("dt", { text: String(plugin?.name || plugin?.id || "?") }),
            el(
              "dd",
              {},
              pluginIcon(plugin?.name, plugin?.id, plugin?.icon),
              badge(STATE_LABELS[state] || state, STATE_TONES[state] || ""),
              plugin?.required ? badge("必需") : null,
              el("code", {
                class: "code",
                text: `${plugin?.id ?? "?"} · v${plugin?.version ?? "?"}`,
              }),
              Array.isArray(plugin?.winning_keys) && plugin.winning_keys.length
                ? el("span", {
                    class: "sys-group__meta",
                    text: `服务：${plugin.winning_keys.join(", ")}`,
                  })
                : null,
            ),
          );
        }),
        { empty: "没有插件记录。" },
      ),
    );

    // ── managed background jobs ───────────────────────────────────────────
    const jobList = Array.isArray(jobData?.jobs) ? jobData.jobs : [];
    body.append(
      group(
        "后台任务",
        jobList.map((job) => {
          const state = String(job?.state || "unknown");
          const value = [badge(JOB_STATE_LABELS[state] || state, JOB_STATE_TONES[state] || "")];
          if (state === "failed" || state === "timed_out") {
            value.push(
              el("code", {
                class: "code",
                text: String(job?.error?.code || "job_failed"),
                attrs: { title: String(job?.error?.message || "") },
              }),
            );
          }
          return row(`${job?.plugin_id || "?"} · ${job?.name || "?"}`, value);
        }),
        { empty: "没有后台任务。" },
      ),
    );

    if (healthData) {
      ticker = startUptimeTicker({
        uptimeSeconds: healthData.uptime_s,
        render: (seconds) => {
          uptimeText.textContent = fmtDuration(seconds);
        },
        refresh: () => reload({ silent: true }),
        isVisible: () => !document.hidden && section.isConnected,
      });
    }
  }

  refreshButton.addEventListener("click", () => {
    reload().catch((error) => console.error("[trellis] system view refresh failed", error));
  });

  reload().catch((error) => {
    if (disposed) return;
    clear(body);
    body.append(errorBlock(error));
  });

  return () => {
    disposed = true;
    epoch += 1;
    stopTicker();
    clear(section);
    section.remove();
  };
}
