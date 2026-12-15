/* 设置分区子标签页：工作台（T6 控制面）。
 *
 * 只通过 /api/workbenches* 读取与切换；预设/插件 id 全部来自 API，前端不
 * 硬编码任何业务名称。切换是一次 POST apply，不需要逐个开关插件。
 *
 * Rules encoded here:
 *   - every failure branches on error.code, never on message text;
 *   - a preflight/apply failure (HTTP 200 + applied=false) and an HTTP error
 *     envelope both stay visible inline with the error code and rollback
 *     details (attempted/complete/errors);
 *   - a busy 503 means "the request never ran" only when both
 *     `details.rollback` and `details.changes` are absent: use the shared
 *     explainWriteBusy holder sentence and leave the list untouched. If either
 *     is present the backend already attempted rollback, so keep the
 *     busy/holder info but show an inline failure with rollback details
 *     (attempted/complete/errors) and changes, then refresh list/plugin state;
 *   - reload_required means the current UI may be the losing webui provider:
 *     trigger a page refresh instead of claiming a final success in the old UI
 *     (this applies to failure results too).
 */

import {
  api,
  explainError,
  explainWriteBusy,
  isConflict,
  isWriteBusy,
} from "../../api.js";
import { badge, el, emptyState, iconBadge, toast } from "../../ui.js";
import { fmt } from "../helpers.js";

const RELOAD_DELAY_MS = 250;

function textList(value) {
  if (Array.isArray(value)) {
    return value.map((item) => String(item)).filter((item) => item.length > 0);
  }
  if (typeof value === "string" && value.trim()) return [value.trim()];
  return [];
}

function codeNode(value, fallback = "—") {
  const text = value === null || value === undefined || value === "" ? fallback : String(value);
  return el("code", { class: "code", text });
}

// ── workbench tab body ─────────────────────────────────────────────────────

export function workbenchesNode(payload, ctx, options = {}) {
  const state = options.state || {};
  const workbenches = Array.isArray(payload?.workbenches) ? [...payload.workbenches] : [];
  const stateIssues = Array.isArray(payload?.state_issues) ? payload.state_issues : [];
  const wrap = el("div", { class: "settings-groups workbenches" });

  if (state.failure) wrap.append(workbenchFailureNode(state.failure, options));
  if (stateIssues.length) wrap.append(stateIssueWarning(stateIssues));

  if (!workbenches.length) {
    wrap.append(
      el(
        "div",
        { class: "workbench-empty" },
        emptyState({
          title: "没有工作台预设",
          hint: "在 Home 的 workbenches 目录添加 .yml 预设文件后，重新打开此分区即可切换。",
        }),
      ),
    );
    return wrap;
  }

  const validCount = workbenches.filter((preset) => preset.valid === true).length;
  const summary = el(
    "div",
    { class: "plugin-summary" },
    badge(`共 ${workbenches.length} 个工作台`, "accent"),
    badge(`可用 ${validCount}`, "ok"),
    validCount < workbenches.length
      ? badge(`不可用 ${workbenches.length - validCount}`, "danger")
      : null,
  );

  const cards = el("div", { class: "settings-plugins workbench-list" });
  for (const preset of workbenches) cards.append(workbenchCard(preset, ctx, options));
  wrap.append(summary, cards);
  return wrap;
}

function stateIssueWarning(issues) {
  return el(
    "div",
    {
      class: "note note--warn workbench-state-issues",
      attrs: { role: "alert" },
    },
    el("strong", { text: "工作台状态文件异常" }),
    el(
      "ul",
      { class: "plugin-detail__diagnostics" },
      ...issues.map((issue) =>
        el(
          "li",
          {},
          badge(String(issue?.code || "workbench_state_invalid"), "warn"),
          el("span", { text: ` ${issue?.message || "状态文件不可用"}` }),
        ),
      ),
    ),
  );
}

function workbenchCard(preset, ctx, options) {
  const id = String(preset?.id || "");
  const title = String(preset?.title || id || "未命名工作台");
  const valid = preset?.valid === true;
  const issues = Array.isArray(preset?.issues) ? preset.issues : [];
  const button = el("button", {
    class: "btn btn--primary btn--sm workbench-card__apply",
    type: "button",
    text: valid ? "切换到此工作台" : "无法切换",
    disabled: !valid,
    attrs: {
      "aria-label": valid ? `切换到工作台：${title}` : `无法切换工作台：${title}`,
      title: valid ? null : "请先修复下方问题后再切换",
    },
  });
  if (valid) {
    button.addEventListener("click", () => {
      void applyWorkbench(preset, button, ctx, options);
    });
  }

  const card = el("div", {
    class: "settings-plugin workbench-card",
    dataset: { workbenchId: id, valid: valid ? "true" : "false" },
  });
  card.append(
    el(
      "div",
      { class: "settings-plugin__head" },
      el(
        "span",
        { class: "settings-plugin__icon" },
        iconBadge(title, id),
      ),
      el(
        "div",
        { class: "settings-plugin__identity" },
        el(
          "div",
          { class: "settings-plugin__name" },
          el("span", { text: title }),
          badge(valid ? "可用" : "不可用", valid ? "ok" : "danger"),
        ),
        el("div", { class: "settings-plugin__id", text: id }),
      ),
      button,
    ),
    el("p", {
      class: "settings-plugin__desc",
      text: preset?.description || "暂无描述",
    }),
  );

  if (issues.length) {
    card.append(
      el(
        "ul",
        { class: "plugin-detail__diagnostics workbench-issues" },
        ...issues.map(issueItem),
      ),
    );
  }
  return card;
}

function issueItem(issue) {
  const item = el(
    "li",
    { class: "workbench-issue" },
    badge(String(issue?.code || "issue"), "danger"),
    el("span", { class: "workbench-issue__message", text: String(issue?.message || "") }),
  );
  const detail = missingProviderDetail(issue);
  if (detail) item.append(detail);
  return item;
}

/** Consumer/required-by/candidates are explicit API fields, never parsed from message. */
function missingProviderDetail(issue) {
  if (issue?.code !== "missing_provider") return null;
  const details = issue?.details && typeof issue.details === "object" ? issue.details : {};
  const service = typeof details.service === "string" ? details.service : "";
  if (!service) return null;
  const requiredBy = textList(details.required_by);
  const candidates = textList(details.candidates);
  const requiredText = requiredBy.length ? requiredBy.join("、") : "未指明";
  const candidateText = candidates.length
    ? candidates.join("、")
    : "无（请先安装提供该服务的插件）";
  return el(
    "div",
    { class: "workbench-issue__detail" },
    el("span", { text: "缺少服务 " }),
    codeNode(service),
    el("span", { text: `（被 ${requiredText} 需要；候选：${candidateText}）` }),
  );
}

// ── apply one preset ───────────────────────────────────────────────────────

async function applyWorkbench(preset, button, ctx, options) {
  const state = options.state || {};
  if (state.applying) return;
  state.applying = true;
  const label = button.textContent;
  let keepBusy = false;

  // Section-level in-flight: one workbench switch at a time, so every card's
  // switch button is disabled until this attempt finishes (not just the
  // clicked one).
  const scope = typeof button.closest === "function" ? button.closest(".workbenches") : null;
  const buttons = scope ? [...scope.querySelectorAll(".workbench-card__apply")] : [button];
  const initiallyDisabled = new Map(buttons.map((item) => [item, item.disabled]));
  for (const item of buttons) item.disabled = true;
  button.setAttribute("aria-busy", "true");
  button.textContent = "应用中…";

  try {
    const result = await api.applyWorkbench(preset.id);
    if (!result || result.applied !== true) {
      const failure = failureFromResult(result);
      state.failure = failure;
      console.warn(
        "[trellis] workbench apply failed",
        failure.error?.code || "error",
        failure.error?.details ?? "",
      );
      if (typeof ctx.refreshShell === "function") ctx.refreshShell();
      if (result?.reload_required) {
        // A failed/rolled-back switch can still change the webui winner. Do
        // not leave the old UI behind: show the failure, refresh the list, and
        // reload the page.
        keepBusy = true;
        toast("工作台切换失败，界面提供者已变化，正在刷新界面…", {
          tone: "danger",
          detail: [explainError(failure.error), reloadReasonText(result.reload_reasons)]
            .filter(Boolean)
            .join(" · "),
          timeout: 0,
        });
        try {
          await options.reload();
        } catch (reloadError) {
          console.warn(
            "[trellis] workbench list reload failed",
            reloadError?.code || reloadError,
          );
        }
        schedulePageReload(ctx);
        return;
      }
      toast("工作台切换失败", {
        tone: "danger",
        detail: explainError(failure.error),
        timeout: 6500,
      });
      await options.reload();
      return;
    }

    state.failure = null;
    if (typeof ctx.refreshShell === "function") ctx.refreshShell();

    if (result.reload_required) {
      // Do not show a durable "success" in the old UI: the webui provider may
      // have changed, so this view is about to be replaced by the reload.
      // Keep the buttons busy until the page actually goes away.
      keepBusy = true;
      toast("工作台已切换，正在刷新界面…", {
        tone: "ok",
        detail: reloadReasonText(result.reload_reasons),
        timeout: 0,
      });
      schedulePageReload(ctx);
      return;
    }

    const detailParts = [];
    const changes = changesText(result.changes);
    if (changes) detailParts.push(changes);
    if (Array.isArray(result.warnings) && result.warnings.length) {
      detailParts.push(result.warnings.join("；"));
    }
    toast(`已切换到工作台「${preset.title || preset.id}」`, {
      tone: "ok",
      detail: detailParts.join(" · "),
      timeout: 5200,
    });
    await options.reload();
  } catch (error) {
    const details = error?.details && typeof error.details === "object" ? error.details : {};
    const busy = isWriteBusy(error);
    if (busy && !hasRollbackOrChanges(details)) {
      // The request never ran: keep the list as-is and name the holder.
      const { title, detail } = explainWriteBusy(error);
      toast(title, { tone: "warn", detail, timeout: 6500 });
      return;
    }

    const failure = failureFromError(error);
    if (busy) {
      // Mid-apply lane busy: the backend already rolled back. Keep the holder
      // context, but never claim the request "never ran".
      failure.busyTitle = explainWriteBusy(error).title;
    }
    state.failure = failure;
    if (isConflict(error)) {
      toast("工作台配置已在别处修改，已刷新", {
        tone: "danger",
        detail: explainError(error),
        timeout: 6500,
      });
    } else if (busy) {
      toast("工作台切换失败", {
        tone: "danger",
        detail: `${failure.busyTitle}；${explainError(error)}`,
        timeout: 6500,
      });
    } else {
      toast("工作台切换失败", {
        tone: "danger",
        detail: explainError(error),
        timeout: 6500,
      });
    }
    console.warn(
      "[trellis] workbench apply error",
      error?.code || "error",
      error?.details ?? "",
    );
    if (typeof ctx.refreshShell === "function") ctx.refreshShell();
    try {
      await options.reload();
    } catch (reloadError) {
      console.warn(
        "[trellis] workbench list reload failed",
        reloadError?.code || reloadError,
      );
    }
  } finally {
    state.applying = false;
    if (!keepBusy) {
      if (button.isConnected) {
        button.disabled = initiallyDisabled.get(button) === true;
        button.textContent = label;
        button.removeAttribute("aria-busy");
      }
      for (const item of buttons) {
        if (item === button || !item.isConnected) continue;
        item.disabled = initiallyDisabled.get(item) === true;
      }
    }
  }
}

function hasRollbackOrChanges(details) {
  return Boolean(
    details &&
      typeof details === "object" &&
      ((details.rollback && typeof details.rollback === "object") ||
        (details.changes && typeof details.changes === "object")),
  );
}

function failureFromResult(result) {
  return {
    error: result?.error || { code: "internal_error", message: "切换未生效" },
    rollback: result?.rollback || null,
    changes: result?.changes || null,
  };
}

function failureFromError(error) {
  const details = error?.details && typeof error.details === "object" ? error.details : {};
  return {
    error: {
      code: error?.code || "network_error",
      message: error?.message || "切换失败",
      details,
    },
    rollback: details.rollback && typeof details.rollback === "object" ? details.rollback : null,
    changes: details.changes && typeof details.changes === "object" ? details.changes : null,
  };
}

// ── failure / rollback explanation ─────────────────────────────────────────

function workbenchFailureNode(failure, options) {
  const error = failure?.error || { code: "internal_error", message: "切换失败" };
  const code = String(error?.code || "internal_error");
  const message = String(error?.message || "切换失败");
  const conflict = code === "config_conflict";
  const details = error?.details && typeof error.details === "object" ? error.details : {};
  const block = el("div", {
    class: "note note--danger workbench-error",
    attrs: { role: "alert" },
  });
  block.append(
    el(
      "div",
      { class: "workbench-error__head" },
      el("strong", { text: conflict ? "工作台配置已在别处修改" : "工作台切换失败" }),
      codeNode(code),
    ),
    el("p", { class: "workbench-error__message", text: message }),
    el("p", { class: "workbench-error__hint", text: explainError({ code, message }) }),
  );
  if (conflict) {
    block.append(
      el("p", {
        class: "workbench-error__hint",
        text: "列表已刷新，请基于最新状态重试；本次操作不会自动重试。",
      }),
    );
  }
  if (typeof failure?.busyTitle === "string" && failure.busyTitle) {
    block.append(
      el("p", {
        class: "workbench-error__hint",
        text: `并发写忙：${failure.busyTitle}`,
      }),
    );
  }
  const failedPlugin = typeof details.plugin_id === "string" ? details.plugin_id : "";
  if (failedPlugin) {
    const operation = typeof details.operation === "string" ? `${details.operation} ` : "";
    block.append(
      el("p", {
        class: "workbench-error__hint",
        text: `失败步骤：${operation}插件 ${failedPlugin}`,
      }),
    );
  }
  const issues = Array.isArray(details.issues) ? details.issues : [];
  if (issues.length) {
    block.append(
      el(
        "ul",
        { class: "plugin-detail__diagnostics workbench-issues workbench-error__issues" },
        ...issues.map(issueItem),
      ),
    );
  }
  block.append(rollbackNode(failure?.rollback));
  const changes = changesText(failure?.changes);
  if (changes) {
    block.append(
      el("p", { class: "workbench-error__changes", text: `已执行的步骤：${changes}` }),
    );
  }
  if (typeof options.onDismissFailure === "function") {
    block.append(
      el(
        "div",
        { class: "settings-actions" },
        el("button", {
          class: "btn btn--ghost btn--sm",
          type: "button",
          text: "关闭提示",
          on: { click: options.onDismissFailure },
        }),
      ),
    );
  }
  return block;
}

function rollbackNode(rollback) {
  if (!rollback || typeof rollback !== "object") {
    return el("p", {
      class: "workbench-error__rollback",
      text: "回滚：服务端未返回回滚信息。",
    });
  }
  const attempted = rollback.attempted === true;
  const complete = rollback.complete === true;
  const completeText =
    rollback.complete === true ? "已完整恢复" : rollback.complete === false ? "未完整恢复" : "未知";
  const errors = Array.isArray(rollback.errors) ? rollback.errors : [];
  const wrap = el("div", { class: "workbench-error__rollback" });
  wrap.append(
    el("p", {
      text: `回滚：attempted=${attempted}（${attempted ? "已尝试" : "未尝试"}），complete=${complete}（${completeText}）`,
    }),
  );
  if (errors.length) {
    wrap.append(
      el(
        "ul",
        { class: "plugin-detail__diagnostics" },
        ...errors.map((item) => el("li", { text: rollbackErrorText(item) })),
      ),
    );
  } else if (attempted) {
    wrap.append(el("p", { text: "回滚错误（errors）：无。" }));
  }
  return wrap;
}

function rollbackErrorText(item) {
  const step = item?.step || "rollback";
  const code = item?.code || "error";
  const plugin = item?.plugin_id ? `（插件 ${item.plugin_id}）` : "";
  const message = item?.message ? `：${item.message}` : "";
  return `${step} / ${code}${plugin}${message}`;
}

function changesText(changes) {
  if (!changes || typeof changes !== "object") return "";
  const parts = [];
  const addList = (label, key) => {
    const list = textList(changes[key]);
    if (list.length) parts.push(`${label} ${list.join("、")}`);
  };
  addList("启用", "enabled");
  addList("停用", "disabled");
  addList("配置", "configured");
  addList("重载", "reloaded");
  const priority = Array.isArray(changes.priority) ? changes.priority : [];
  if (priority.length) {
    parts.push(
      `优先级 ${priority
        .map((item) => `${item?.plugin_id || "?"} ${fmt(item?.previous)} → ${fmt(item?.current)}`)
        .join("、")}`,
    );
  }
  return parts.join("；");
}

function reloadReasonText(reasons) {
  const list = textList(reasons);
  if (!list.length) return "";
  return list
    .map((reason) =>
      reason === "webui_winner_changed"
        ? "界面提供者发生变化，当前页面将被刷新"
        : reason,
    )
    .join("；");
}

function schedulePageReload(ctx) {
  window.setTimeout(() => {
    if (typeof ctx?.reloadPage === "function") ctx.reloadPage();
    else window.location.reload();
  }, RELOAD_DELAY_MS);
}
