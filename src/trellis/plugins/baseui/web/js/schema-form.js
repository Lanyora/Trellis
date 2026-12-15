/* JSON Schema (2020-12 subset) → DOM form.
 *
 * Plugin configs and third-party `SettingPanel.form_schema` are rendered from the
 * schema the server publishes, so no field shape is hard-coded in the UI. Covers
 * what plugin configs actually use: object/string/number/integer/boolean/enum,
 * arrays of scalars, nested objects and `default`/`title`/`description`.
 */

import { el, clear } from "./ui.js";

const clone = (value) => {
  if (value === undefined) return undefined;
  return JSON.parse(JSON.stringify(value));
};

function normalize(schema) {
  if (!schema || typeof schema !== "object") return { type: "object", properties: {} };
  if (schema.type === "object" || schema.properties) return schema;
  // A bare property schema (no wrapper) is still usable as a one-field form.
  return { type: "object", properties: { value: schema } };
}

function humanize(name) {
  return String(name)
    .replace(/[_-]+/g, " ")
    .replace(/\b\w/g, (char) => char.toUpperCase());
}

/** Resolve local `#/...` JSON pointers (`$defs` for enums/literals). */
function makeDeref(root) {
  return function deref(input) {
    let node = input && typeof input === "object" ? input : {};
    for (let depth = 0; depth < 8; depth += 1) {
      const ref = node.$ref;
      if (typeof ref !== "string" || !ref.startsWith("#/")) break;
      const path = ref
        .slice(2)
        .split("/")
        .map((part) => decodeURIComponent(part));
      let target = root;
      for (const part of path) {
        target = target && typeof target === "object" ? target[part] : undefined;
      }
      if (!target || typeof target !== "object") break;
      const siblings = Object.fromEntries(Object.entries(node).filter(([key]) => key !== "$ref"));
      node = { ...target, ...siblings };
    }
    return node;
  };
}

function getByPath(target, path) {
  let cursor = target;
  for (const part of path) {
    if (cursor === null || typeof cursor !== "object") return undefined;
    cursor = cursor[part];
  }
  return cursor;
}

function setByPath(target, path, value) {
  if (!path.length) return;
  let cursor = target;
  for (let index = 0; index < path.length - 1; index += 1) {
    const part = path[index];
    if (cursor[part] === null || typeof cursor[part] !== "object") cursor[part] = {};
    cursor = cursor[part];
  }
  cursor[path[path.length - 1]] = value;
}

function pointerOf(path) {
  return (
    "/" +
    path
      .map((part) => String(part).replaceAll("~", "~0").replaceAll("/", "~1"))
      .join("/")
  );
}

function scalarType(schema) {
  const type = schema?.type;
  if (Array.isArray(type)) return type[0];
  if (type) return type;
  if (schema?.enum) return typeof schema.enum[0] === "number" ? "number" : "string";
  if (schema?.anyOf || schema?.oneOf) {
    for (const branch of schema.anyOf || schema.oneOf) {
      const resolved = scalarType(branch);
      if (resolved) return resolved;
    }
  }
  return "string";
}

function enumValues(schema) {
  if (Array.isArray(schema?.enum)) return schema.enum;
  const branches = schema?.anyOf || schema?.oneOf;
  if (Array.isArray(branches)) {
    const values = [];
    for (const branch of branches) {
      if (branch && "const" in branch) values.push(branch.const);
      else if (Array.isArray(branch?.enum)) values.push(...branch.enum);
    }
    if (values.length) return values;
  }
  if ("const" in (schema || {})) return [schema.const];
  return null;
}

export function renderSchemaForm(schema, values = {}, { onChange = null } = {}) {
  const draft = clone(values && typeof values === "object" ? values : {});
  const element = el("div", { class: "config-form" });
  const controls = new Map();
  const rootSchema = normalize(schema);
  const deref = makeDeref(rootSchema);

  const notify = () => {
    if (typeof onChange === "function") onChange(clone(draft));
  };

  function register(path, node) {
    controls.set(pointerOf(path), node);
    return node;
  }

  function renderField(path, property, requiredFlag) {
    const pointer = pointerOf(path);
    const schemaNode = deref(property);
    const type = scalarType(schemaNode);
    const options = enumValues(schemaNode);
    const current = getByPath(draft, path);
    const label = schemaNode.title || humanize(path[path.length - 1]);
    let control = null;

    if (options) {
      control = el("select", { class: "select", attrs: { "aria-label": label } });
      for (const option of options) {
        const value = option && typeof option === "object" ? option.value ?? option.const : option;
        const text = option && typeof option === "object" ? option.label ?? option.title ?? value : option;
        control.append(
          el("option", { value: String(value), text: String(text), selected: String(current) === String(value) }),
        );
      }
      if (current === undefined && schemaNode.default !== undefined) {
        control.value = String(schemaNode.default);
      }
      control.addEventListener("change", () => {
        setByPath(draft, path, control.value);
        notify();
      });
    } else if (type === "boolean") {
      const checked = current === undefined ? Boolean(schemaNode.default) : Boolean(current);
      control = el("label", { class: "switch" });
      const input = el("input", { type: "checkbox", checked });
      control.append(input, el("span", { class: "switch__track", attrs: { "aria-hidden": "true" } }), "启用");
      input.addEventListener("change", () => {
        setByPath(draft, path, input.checked);
        notify();
      });
    } else if (type === "integer" || type === "number") {
      control = el("input", {
        class: "input",
        type: "number",
        value: current ?? schemaNode.default ?? "",
        attrs: {
          "aria-label": label,
          step: type === "integer" ? (schemaNode.multipleOf ?? 1) : (schemaNode.multipleOf ?? "any"),
          min: schemaNode.minimum ?? schemaNode.exclusiveMinimum ?? null,
          max: schemaNode.maximum ?? schemaNode.exclusiveMaximum ?? null,
        },
      });
      control.addEventListener("change", () => {
        const raw = control.value.trim();
        if (raw === "") {
          setByPath(draft, path, undefined);
        } else {
          const numeric = Number(raw);
          setByPath(draft, path, type === "integer" ? Math.trunc(numeric) : numeric);
        }
        notify();
      });
    } else if (type === "array") {
      const itemSchema = deref(schemaNode.items && typeof schemaNode.items === "object" ? schemaNode.items : {});
      const itemOptions = enumValues(itemSchema);
      if (itemOptions) {
        const selected = new Set((Array.isArray(current) ? current : []).map(String));
        const group = el("div", { class: "kind-picker", attrs: { role: "group", "aria-label": label } });
        for (const option of itemOptions) {
          const value = option && typeof option === "object" ? option.value ?? option.const : option;
          const chip = el("button", {
            class: "chip",
            type: "button",
            text: String(value),
            attrs: { "aria-pressed": selected.has(String(value)) ? "true" : "false" },
          });
          chip.addEventListener("click", () => {
            if (selected.has(String(value))) selected.delete(String(value));
            else selected.add(String(value));
            chip.setAttribute("aria-pressed", selected.has(String(value)) ? "true" : "false");
            setByPath(draft, path, Array.from(selected));
            notify();
          });
          group.append(chip);
        }
        control = group;
      } else if (scalarType(itemSchema) === "object") {
        const area = el("textarea", {
          class: "textarea",
          attrs: { "aria-label": `${label}（JSON 数组）`, spellcheck: "false" },
        });
        area.value = JSON.stringify(Array.isArray(current) ? current : schemaNode.default ?? [], null, 2);
        const error = el("div", { class: "field__error", text: "" });
        area.addEventListener("change", () => {
          try {
            const parsed = JSON.parse(area.value || "[]");
            setByPath(draft, path, Array.isArray(parsed) ? parsed : []);
            error.textContent = "";
            notify();
          } catch {
            error.textContent = "必须是合法的 JSON 数组";
          }
        });
        control = el("div", { class: "schema-array" }, area, error);
      } else {
        const list = el("div", { class: "schema-array" });
        const valuesNow = Array.isArray(current) ? current : Array.isArray(schemaNode.default) ? [...schemaNode.default] : [];
        const rowsContainer = el("div", { class: "stack" });
        const rebuild = () => {
          clear(rowsContainer);
          valuesNow.forEach((value, index) => {
            const input = el("input", {
              class: "input",
              type: scalarType(itemSchema) === "number" || scalarType(itemSchema) === "integer" ? "number" : "text",
              value: value ?? "",
              attrs: { "aria-label": `${label} 第 ${index + 1} 项` },
            });
            input.addEventListener("input", () => {
              const raw = input.value;
              valuesNow[index] =
                scalarType(itemSchema) === "number" || scalarType(itemSchema) === "integer"
                  ? raw === ""
                    ? undefined
                    : Number(raw)
                  : raw;
              setByPath(draft, path, valuesNow.filter((item) => item !== undefined));
              notify();
            });
            const remove = el("button", {
              class: "icon-btn",
              type: "button",
              text: "✕",
              attrs: { "aria-label": `移除第 ${index + 1} 项` },
            });
            remove.addEventListener("click", () => {
              valuesNow.splice(index, 1);
              setByPath(draft, path, [...valuesNow]);
              rebuild();
              notify();
            });
            rowsContainer.append(el("div", { class: "schema-array__row" }, input, remove));
          });
          setByPath(draft, path, valuesNow.filter((item) => item !== undefined));
        };
        const add = el("button", {
          class: "btn btn--ghost btn--sm",
          type: "button",
          text: "+ 添加",
        });
        add.addEventListener("click", () => {
          valuesNow.push("");
          rebuild();
          notify();
        });
        rebuild();
        list.append(rowsContainer, add);
        control = list;
      }
    } else if (type === "object") {
      const nested = el("fieldset", { class: "schema-fieldset" });
      nested.append(el("legend", { text: label }));
      buildObject(nested, schemaNode, path, schemaNode.required || []);
      control = nested;
    } else {
      const isSecret = schemaNode.format === "password" || schemaNode.writeOnly === true;
      control = el("input", {
        class: "input",
        type: isSecret ? "password" : "text",
        value: current ?? schemaNode.default ?? "",
        attrs: {
          "aria-label": label,
          placeholder: schemaNode.examples?.[0] ?? "",
          autocomplete: "off",
          spellcheck: "false",
        },
      });
      control.addEventListener("input", () => {
        setByPath(draft, path, control.value);
        notify();
      });
    }

    const wrapper = el(
      "div",
      { class: "field", dataset: { pointer } },
      el("label", { class: "field__label", text: requiredFlag ? `${label} *` : label }),
      control,
      schemaNode.description ? el("div", { class: "field__hint", text: schemaNode.description }) : null,
    );
    register(path, wrapper);
    return wrapper;
  }

  function buildObject(container, objectSchema, basePath, requiredNames) {
    const resolved = deref(objectSchema);
    const properties = resolved.properties || {};
    const required = new Set(requiredNames || []);
    const names = Object.keys(properties);
    if (!names.length) {
      container.append(el("p", { class: "field__hint", text: "该对象没有可编辑字段。" }));
      return;
    }
    if (resolved.additionalProperties === false && resolved.description) {
      container.append(el("p", { class: "field__hint", text: resolved.description }));
    }
    for (const name of names) {
      const property = properties[name];
      if (property?.deprecated === true) continue;
      container.append(renderField([...basePath, name], property, required.has(name)));
    }
  }

  buildObject(element, rootSchema, [], rootSchema.required || []);

  return {
    element,
    getValues: () => clone(draft),
    pointerOf,
    /** Highlight the field an API `config_invalid` error points at. */
    markError(pointer) {
      for (const [key, node] of controls) {
        const target = pointer && (key === pointer || key.startsWith(`${pointer}/`));
        node.dataset.invalid = target ? "true" : "false";
        node.style.outline = target ? `1px solid var(--trellis-danger)` : "";
        node.style.borderRadius = target ? "8px" : "";
      }
    },
  };
}
