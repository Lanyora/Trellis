/* 设置分区：系统（只读 health / plugins 快照展示 + 复制诊断信息）。 */

import { api } from "../../api.js";
import { badge, clear, el, fmtDuration, fmtNumber, fmtTime, pathActions } from "../../ui.js";
import { startUptimeTicker } from "../../uptime.js";
import { fill, groupBlock, row, sectionHead } from "../helpers.js";

/** Human labels for the kernel's state values (technical values stay in docs/). */
const STATUS_LABELS = Object.freeze({ ok: "正常", degraded: "部分可用", starting: "启动中" });
const PLUGIN_STATE_LABELS = Object.freeze({
  active: "运行",
  overridden: "覆盖",
  disabled: "停用",
  failed: "失败",
  waiting: "等待",
  applying: "应用中",
  reloading: "重载中",
});

// ── section: system ────────────────────────────────────────────────────────

export function mountSystem(host, ctx) {
  host.append(
    sectionHead(
      "系统",
      "本机运行状态与目录。",
      el("button", {
        class: "btn btn--ghost btn--sm",
        type: "button",
        text: "刷新",
        on: { click: () => void reload() },
      }),
    ),
  );
  const body = el("div", { class: "settings-section__body" });
  host.append(body);
  let ticker = null;

  function stopTicker() {
    if (ticker) {
      ticker.stop();
      ticker = null;
    }
  }

  // 运行时长：快照值 + 本地 1s 走字（T03）；30s 后静默重拉整份快照。
  function startUptime(seconds, node) {
    stopTicker();
    ticker = startUptimeTicker({
      uptimeSeconds: seconds,
      render: (value) => {
        node.textContent = fmtDuration(value);
      },
      refresh: () => refreshSnapshot(),
      isVisible: () => !document.hidden && !host.hidden && node.isConnected,
    });
  }

  /** Fetch a fresh snapshot and return the new node (the caller decides where it goes). */
  async function renderBody() {
    const [healthResult, pluginResult] = await Promise.allSettled([
      api.health(),
      api.plugins(),
    ]);
    if (healthResult.status !== "fulfilled") throw healthResult.reason;
    stopTicker();
    return systemNode(healthResult.value, pluginResult, ctx, { startUptime });
  }

  /** Background refresh: replace the body in place, never show the loading state. */
  async function refreshSnapshot() {
    try {
      const node = await renderBody();
      clear(body).append(node);
    } catch (error) {
      console.warn("[trellis] settings system refresh failed", error?.code || error);
    }
  }

  const reload = () => fill(body, () => renderBody());
  return { reload, isDirty: () => false };
}

function systemNode(health, pluginResult, ctx, { startUptime } = {}) {
  const counts = health?.counts || {};
  const pluginCounts = counts.plugins || {};
  const scan = health?.scan || {};
  const warnings = Array.isArray(health?.warnings) ? health.warnings : [];
  const wrap = el("div", { class: "settings-groups" });
  const uptimeText = el("span", { text: fmtDuration(health?.uptime_s) });

  wrap.append(
    groupBlock("运行状态", [
      row({
        label: "状态",
        control: badge(
          STATUS_LABELS[health?.status] || health?.status || "未知",
          health?.status === "ok" ? "ok" : "warn",
        ),
      }),
      row({ label: "版本", control: el("span", { text: String(health?.version || "—") }) }),
      row({
        label: "端口 / PID",
        control: el("span", { text: `${health?.port ?? "—"} / ${health?.pid ?? "—"}` }),
      }),
      row({ label: "运行时长", control: uptimeText }),
      row({ label: "启动项", control: el("span", { text: fmtNumber(counts.items ?? 0) }) }),
      row({
        label: "扫描监听",
        control: badge(scan.watching ? "监听中" : "未监听", scan.watching ? "ok" : ""),
      }),
    ]),
  );

  wrap.append(
    groupBlock(
      "插件",
      [
        row({
          label: "插件计数",
          control: el(
            "div",
            { class: "settings-row__control" },
            ...[
              "active",
              "overridden",
              "disabled",
              "failed",
              "waiting",
              "applying",
              "reloading",
            ].map((state) =>
              badge(
                `${PLUGIN_STATE_LABELS[state] || state} ${pluginCounts[state] ?? 0}`,
                state === "failed" && pluginCounts.failed ? "danger" : "",
              ),
            ),
          ),
        }),
        row({
          label: "启动器版本",
          control:
            pluginResult.status === "fulfilled"
              ? badge(
                  String(pluginResult.value?.launcher_version || health?.version || "—"),
                  "accent",
                )
              : badge(`不可用：${pluginResult.reason?.code || "error"}`, "warn"),
        }),
      ],
      { description: "插件启停与配置在「插件与版本」。" },
    ),
  );

  const dirRows = [];
  const directories = [
    ["Home", "home_dir", "自包含 Home 目录"],
    ["数据目录", "data_dir", "与 Home 相同"],
    ["插件目录", "plugins_dir", "外置插件源码目录"],
    ["插件数据", "plugin_data_dir", "插件可写数据目录"],
  ];
  for (const [label, key, description] of directories) {
    const value = String(health?.[key] || "—");
    dirRows.push(
      row({
        label,
        description,
        control: el(
          "div",
          { class: "settings-row__control" },
          pathActions({ key, path: value, limit: 44 }),
        ),
      }),
    );
  }
  wrap.append(groupBlock("目录", dirRows));

  if (warnings.length) {
    wrap.append(
      el(
        "div",
        { class: "note note--warn" },
        el("div", { text: "告警" }),
        el(
          "div",
          { class: "row" },
          ...warnings.slice(0, 8).map((warning) => badge(String(warning), "warn")),
        ),
      ),
    );
  }
  wrap.append(
    el("p", {
      class: "field__hint",
      text: `更新于 ${fmtTime(new Date())}`,
    }),
  );
  if (typeof startUptime === "function" && health) {
    startUptime(health.uptime_s, uptimeText);
  }
  return wrap;
}
