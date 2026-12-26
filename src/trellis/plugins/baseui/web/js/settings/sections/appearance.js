/* 设置分区：外观（主题皮肤列表 + 浅色/深色/跟随系统模式）。 */

import { api, explainError, isConflict } from "../../api.js";
import { BOOT } from "../../boot.js";
import { badge, el, emptyState, toast } from "../../ui.js";
import { fail, fill, groupBlock, sectionHead } from "../helpers.js";

//: Import policy (baseui 0.8.1): a PNG/JPEG/WebP file up to 10 MiB is uploaded
//: as-is (no recompression, no quality loss); larger files are canvas-downscaled
//: and re-encoded first. The kernel accepts 16 MiB JSON bodies, so base64 of a
//: 10 MiB file (~13.4 MiB) still fits with room to spare.
const BACKGROUND_TYPES = Object.freeze(["image/png", "image/jpeg", "image/webp"]);
const BACKGROUND_MAX_FILE_BYTES = 10 * 1024 * 1024;
const BACKGROUND_MAX_EDGE = 1920;
const BACKGROUND_MAX_ENCODED = 900_000;
//: Hard stop for the original-bytes path (base64 of 10 MiB + small margin).
const BACKGROUND_ENCODED_CEILING = 14_000_000;

/** The three documented theme modes (http-api.md §5.2). */
const MODE_OPTIONS = Object.freeze([
  {
    id: "light",
    label: "浅色",
    icon: '<svg viewBox="0 0 16 16" width="16" height="16" fill="none" stroke="currentColor" stroke-width="1.4" aria-hidden="true"><circle cx="8" cy="8" r="3"/><path d="M8 1.6v1.5M8 12.9v1.5M1.6 8h1.5M12.9 8h1.5M3.4 3.4l1.1 1.1M11.5 11.5l1.1 1.1M12.6 3.4l-1.1 1.1M4.5 11.5l-1.1 1.1" stroke-linecap="round"/></svg>',
  },
  {
    id: "dark",
    label: "深色",
    icon: '<svg viewBox="0 0 16 16" width="16" height="16" fill="none" stroke="currentColor" stroke-width="1.4" aria-hidden="true"><path d="M13.2 9.5A5.4 5.4 0 0 1 6.5 2.8 5.4 5.4 0 1 0 13.2 9.5Z" stroke-linejoin="round"/></svg>',
  },
  {
    id: "auto",
    label: "跟随系统",
    icon: '<svg viewBox="0 0 16 16" width="16" height="16" fill="none" stroke="currentColor" stroke-width="1.4" aria-hidden="true"><rect x="1.8" y="2.8" width="12.4" height="8.6" rx="1.5"/><path d="M5.2 14h5.6M8 11.4V14"/></svg>',
  },
]);

// ── section: appearance ─────────────────────────────────────────────────────

export function mountAppearance(host, ctx) {
  host.append(
    sectionHead("外观", "选择皮肤与明暗模式，切换后立即生效。"),
  );
  const body = el("div", { class: "settings-section__body" });
  host.append(body);
  const reload = () =>
    fill(body, async () => {
      const [themes, plugins] = await Promise.all([
        api.themes(),
        api.plugins().catch((error) => {
          console.info("[trellis] plugin snapshot unavailable for backgrounds", error?.code);
          return null;
        }),
      ]);
      return appearanceNode(themes, ctx, { plugins, reload });
    });
  return { reload, isDirty: () => false };
}

function appearanceNode(snapshot, ctx, { plugins = null, reload = null } = {}) {
  const themes = Array.isArray(snapshot?.themes) ? snapshot.themes : [];
  const active = String(snapshot?.active || BOOT.theme || "default");
  let currentMode = String(snapshot?.mode || BOOT.mode || "auto");
  const wrap = el("div", { class: "settings-groups" });

  const cards = new Map();
  const grid = el("div", { class: "theme-grid theme-grid--settings" });
  for (const theme of themes) {
    const card = el(
      "button",
      {
        class: "theme-tile",
        type: "button",
        dataset: { themeId: String(theme.id) },
        attrs: {
          "aria-pressed": theme.id === active ? "true" : "false",
          title: theme.id,
        },
      },
      el("strong", { text: theme.name || theme.id }),
      el("small", { text: `v${theme.version || "0.0.0"}` }),
      el(
        "span",
        { class: "theme-tile__modes" },
        ...(Array.isArray(theme.modes)
          ? theme.modes.map((item) =>
              badge(String(item), item === currentMode ? "accent" : ""),
            )
          : []),
        theme.exists === false ? badge("缺失", "danger") : null,
      ),
    );
    card.addEventListener("click", () => void applyTheme(theme.id, currentMode));
    cards.set(String(theme.id), card);
    grid.append(card);
  }
  if (!themes.length) {
    grid.append(
      emptyState({ title: "没有可用的主题", hint: "安装提供皮肤的插件后会显示在这里。" }),
    );
  }
  wrap.append(
    groupBlock("主题", [grid], {
      description: "点击即可切换。",
    }),
  );

  const segmented = el("div", {
    class: "settings-segmented",
    attrs: { role: "group", "aria-label": "明暗模式" },
  });
  const modeButtons = new Map();
  for (const option of MODE_OPTIONS) {
    const button = el(
      "button",
      {
        class: "settings-segmented__option",
        type: "button",
        attrs: { "aria-pressed": option.id === currentMode ? "true" : "false" },
      },
      el("span", { class: "settings-segmented__icon", html: option.icon }),
      el("span", { class: "settings-segmented__label", text: option.label }),
    );
    button.addEventListener("click", () =>
      void applyTheme(currentThemeId(), option.id),
    );
    modeButtons.set(option.id, button);
    segmented.append(button);
  }
  wrap.append(
    groupBlock("明暗模式", [segmented], {
      description: "「跟随系统」会随系统外观自动切换。",
    }),
  );

  const background = backgroundGroup(snapshot, plugins, ctx, { reload });
  if (background) wrap.append(background);

  function currentThemeId() {
    for (const [id, card] of cards) {
      if (card.getAttribute("aria-pressed") === "true") return id;
    }
    return active;
  }

  async function applyTheme(themeId, nextMode) {
    try {
      const next = await api.setTheme(themeId, nextMode);
      const resolvedTheme = String(next?.active || themeId);
      const resolvedMode = String(next?.mode || nextMode);
      currentMode = resolvedMode;
      for (const [id, card] of cards) {
        card.setAttribute("aria-pressed", id === resolvedTheme ? "true" : "false");
      }
      for (const [id, button] of modeButtons) {
        button.setAttribute("aria-pressed", id === resolvedMode ? "true" : "false");
      }
      if (typeof ctx.themeChanged === "function") ctx.themeChanged(resolvedTheme, resolvedMode);
      toast("主题已更新", { tone: "ok" });
    } catch (error) {
      const supported = Array.isArray(error?.details?.supported)
        ? error.details.supported
        : null;
      const detail =
        error?.code === "invalid_request" && supported
          ? `该主题支持：${supported.join(" / ")}`
          : explainError(error);
      toast("切换主题失败", { tone: "danger", detail, timeout: 6500 });
    }
  }

  return wrap;
}

// ── background group (baseui 0.7.0, T09) ───────────────────────────────────

function clampNumber(value, min, max, fallback) {
  const numeric = Number(value);
  if (!Number.isFinite(numeric)) return fallback;
  return Math.min(max, Math.max(min, numeric));
}

function backgroundUrl(backgroundId) {
  return backgroundId ? `/api/baseui/backgrounds/${encodeURIComponent(backgroundId)}` : null;
}

function readAsDataUrl(file) {
  return new Promise((resolve, reject) => {
    const reader = new FileReader();
    reader.onload = () => resolve(String(reader.result || ""));
    reader.onerror = () => reject(new Error("无法读取这个文件"));
    reader.readAsDataURL(file);
  });
}

function base64Payload(dataUrl) {
  const marker = String(dataUrl || "").indexOf(",");
  if (marker < 0) throw new Error("无法读取这个文件");
  return dataUrl.slice(marker + 1);
}

/** ≤10 MiB accepted format: upload the original bytes, no recompression. */
async function originalBackground(file) {
  const data = base64Payload(await readAsDataUrl(file));
  if (data.length > BACKGROUND_ENCODED_CEILING) {
    throw Object.assign(new Error("图片超过 10 MB，请换一张更小的图片"), {
      code: "background_too_large",
    });
  }
  return { contentType: file.type, data };
}

function loadImageFile(file) {
  return new Promise((resolve, reject) => {
    const url = URL.createObjectURL(file);
    const image = new Image();
    image.onload = () => {
      URL.revokeObjectURL(url);
      resolve(image);
    };
    image.onerror = () => {
      URL.revokeObjectURL(url);
      reject(new Error("无法读取这张图片（格式可能不受支持）"));
    };
    image.src = url;
  });
}

/** >10 MiB: canvas-downscale to ≤1920px and JPEG ≤~900 KB of base64. */
async function compressBackground(file) {
  const image = await loadImageFile(file);
  const scale = Math.min(1, BACKGROUND_MAX_EDGE / Math.max(image.width, image.height));
  const canvas = document.createElement("canvas");
  canvas.width = Math.max(1, Math.round(image.width * scale));
  canvas.height = Math.max(1, Math.round(image.height * scale));
  const context = canvas.getContext("2d");
  if (!context) throw new Error("当前浏览器不支持图片压缩");
  context.drawImage(image, 0, 0, canvas.width, canvas.height);
  let quality = 0.85;
  let dataUrl = canvas.toDataURL("image/jpeg", quality);
  while (dataUrl.length > BACKGROUND_MAX_ENCODED && quality > 0.5) {
    quality -= 0.08;
    dataUrl = canvas.toDataURL("image/jpeg", quality);
  }
  if (dataUrl.length > BACKGROUND_MAX_ENCODED) {
    throw Object.assign(new Error("图片太大，压缩后仍然超过限制，请换一张更小的图片"), {
      code: "background_too_large",
    });
  }
  return { contentType: "image/jpeg", data: base64Payload(dataUrl) };
}

/** Validate the file, then pick the no-loss or the downscale path. */
async function encodeBackground(file) {
  const type = String(file?.type || "").toLowerCase();
  if (!BACKGROUND_TYPES.includes(type)) {
    throw Object.assign(new Error("请选择 PNG / JPEG / WebP 图片"), {
      code: "background_type",
    });
  }
  if (file.size <= BACKGROUND_MAX_FILE_BYTES) return originalBackground(file);
  return compressBackground(file);
}

/** The background controls; ``null`` when no ``baseui`` plugin record is visible. */
function backgroundGroup(themesSnapshot, pluginsPayload, ctx, { reload = null } = {}) {
  const plugins = Array.isArray(pluginsPayload?.plugins) ? pluginsPayload.plugins : [];
  const record = plugins.find((plugin) => plugin.id === "baseui") || null;
  if (!record) return null;
  let config = record.config && typeof record.config === "object" ? { ...record.config } : {};
  let revision = typeof record.config_revision === "string" ? record.config_revision : "";
  const raw =
    config.background && typeof config.background === "object" ? config.background : {};
  const state = {
    image: typeof raw.image === "string" && raw.image ? raw.image : null,
    opacity: clampNumber(raw.opacity, 0, 1, 0.35),
    blur: clampNumber(raw.blur, 0, 40, 0),
    position: ["center", "top", "bottom"].includes(raw.position) ? raw.position : "center",
  };
  let savedImage = state.image;
  const themes = Array.isArray(themesSnapshot?.themes) ? themesSnapshot.themes : [];
  const activeTheme = themes.find((theme) => theme.is_active) || null;
  const themeBackground =
    typeof activeTheme?.background === "string" && activeTheme.background
      ? activeTheme.background
      : null;

  const previewImage = el("div", { class: "bg-preview__image" });
  const previewNote = el("span", { class: "bg-preview__note" });
  const preview = el("div", { class: "bg-preview" }, previewImage, previewNote);

  const opacityInput = el("input", {
    type: "range",
    min: "0",
    max: "90",
    step: "5",
    value: String(Math.round(state.opacity * 100)),
    attrs: { "aria-label": "背景不透明度" },
  });
  const opacityValue = el("span", { class: "bg-control__value" });
  const blurInput = el("input", {
    type: "range",
    min: "0",
    max: "30",
    step: "1",
    value: String(Math.round(state.blur)),
    attrs: { "aria-label": "背景模糊" },
  });
  const blurValue = el("span", { class: "bg-control__value" });

  const fileInput = el("input", {
    type: "file",
    accept: BACKGROUND_TYPES.join(","),
    attrs: { hidden: "", "aria-hidden": "true" },
  });
  const importButton = el("button", {
    class: "btn btn--ghost btn--sm",
    type: "button",
    text: "导入图片…",
  });
  const removeButton = el("button", {
    class: "btn btn--ghost btn--sm",
    type: "button",
    text: "跟随主题",
  });
  const saveButton = el("button", {
    class: "btn btn--primary btn--sm",
    type: "button",
    text: "保存背景",
  });

  function previewUrl() {
    return backgroundUrl(state.image) || themeBackground;
  }

  function renderPreview() {
    const url = previewUrl();
    previewImage.style.backgroundImage = url ? `url("${url}")` : "none";
    previewNote.textContent = state.image
      ? "自定义图片"
      : themeBackground
        ? "跟随主题（主题自带背景）"
        : "跟随主题（当前主题没有背景）";
    removeButton.disabled = !state.image;
  }

  function syncControls() {
    opacityValue.textContent = `${Math.round(state.opacity * 100)}%`;
    blurValue.textContent = `${Math.round(state.blur)}px`;
    opacityInput.value = String(Math.round(state.opacity * 100));
    blurInput.value = String(Math.round(state.blur));
  }

  function emitPreview() {
    if (typeof ctx.backgroundChanged !== "function") return;
    ctx.backgroundChanged({
      url: backgroundUrl(state.image),
      opacity: state.opacity,
      blur: state.blur,
      position: state.position,
    });
  }

  opacityInput.addEventListener("input", () => {
    state.opacity = clampNumber(opacityInput.value, 0, 90, 35) / 100;
    opacityValue.textContent = `${Math.round(state.opacity * 100)}%`;
    emitPreview();
  });
  blurInput.addEventListener("input", () => {
    state.blur = clampNumber(blurInput.value, 0, 30, 0);
    blurValue.textContent = `${Math.round(state.blur)}px`;
    emitPreview();
  });
  importButton.addEventListener("click", () => fileInput.click());
  fileInput.addEventListener("change", async () => {
    const file = fileInput.files?.[0];
    fileInput.value = "";
    if (!file) return;
    importButton.disabled = true;
    toast("正在处理图片…", { tone: "info", timeout: 2000 });
    try {
      const encoded = await encodeBackground(file);
      const uploaded = await api.uploadBackground(encoded);
      state.image = uploaded.id;
      renderPreview();
      emitPreview();
      toast("图片已就绪，保存后生效", { tone: "ok" });
    } catch (error) {
      fail("导入图片失败", error);
    } finally {
      importButton.disabled = false;
    }
  });
  removeButton.addEventListener("click", () => {
    state.image = null;
    renderPreview();
    emitPreview();
  });
  saveButton.addEventListener("click", async () => {
    saveButton.disabled = true;
    try {
      const merged = {
        ...config,
        background: {
          image: state.image,
          opacity: state.opacity,
          blur: state.blur,
          position: state.position,
        },
      };
      const result = await api.savePluginConfig("baseui", merged, {
        expectedRevision: revision,
      });
      if (result?.applied === false) {
        fail(
          "背景设置未生效",
          result.error || { code: "internal_error", message: "背景设置未生效" },
        );
        saveButton.disabled = false;
        return;
      }
      config = merged;
      const replaced = savedImage;
      savedImage = state.image;
      if (replaced && replaced !== state.image) {
        api.deleteBackground(replaced).catch((error) => {
          console.info("[trellis] old background cleanup failed", error?.code);
        });
      }
      toast("背景设置已保存", { tone: "ok" });
      // Saving re-applies the plugin; re-read the snapshot for the next CAS token.
      try {
        const payload = await api.plugins();
        const fresh = (payload?.plugins || []).find((item) => item.id === "baseui");
        if (fresh) {
          revision = typeof fresh.config_revision === "string" ? fresh.config_revision : "";
          config = fresh.config && typeof fresh.config === "object" ? { ...fresh.config } : config;
        }
      } catch (error) {
        console.info("[trellis] background baseline refresh failed", error?.code);
      }
      if (typeof ctx.refreshShell === "function") ctx.refreshShell();
      saveButton.disabled = false;
    } catch (error) {
      saveButton.disabled = false;
      if (isConflict(error)) {
        toast("背景设置已在别处修改，已重新载入", { tone: "danger" });
        if (typeof reload === "function") await reload();
        return;
      }
      fail("保存背景设置失败", error);
    }
  });

  syncControls();
  renderPreview();

  const controls = el(
    "div",
    { class: "bg-controls" },
    el(
      "label",
      { class: "bg-control" },
      el("span", { class: "bg-control__label", text: "不透明度" }),
      opacityInput,
      opacityValue,
    ),
    el(
      "label",
      { class: "bg-control" },
      el("span", { class: "bg-control__label", text: "模糊" }),
      blurInput,
      blurValue,
    ),
  );
  fileInput.style.display = "none";

  return el(
    "section",
    { class: "settings-group" },
    el(
      "div",
      { class: "settings-group__head" },
      el(
        "div",
        { class: "settings-group__heading" },
        el("h4", { class: "settings-group__title", text: "背景" }),
        el("p", {
          class: "settings-group__desc",
          text: "选择一张图片作为页面背景；「跟随主题」使用当前皮肤自带的背景。",
        }),
      ),
    ),
    el(
      "div",
      { class: "settings-rows" },
      el(
        "div",
        { class: "bg-panel" },
        preview,
        controls,
        el(
          "div",
          { class: "settings-actions" },
          importButton,
          fileInput,
          removeButton,
          saveButton,
        ),
      ),
    ),
  );
}
