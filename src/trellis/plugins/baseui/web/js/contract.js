/* UI contribution protocol — shell owns the seats, contributions only register.
 *
 * ── Transitional contract note (baseui 0.2.0 / UI_API = 1) ───────────────────
 * This module is the code-side truth of the contribution protocol for U1,
 * matching the formal contract in `docs/ctx-contracts.md` §5.
 *
 * ── Invariants (formal wording: `docs/ctx-contracts.md` §5.1) ─────────────────
 * INV-1  The shell declares every seat (`declare`); contributions can only
 *        register entries into a seat that is already declared.
 * INV-2  Registration is fail-loud: a duplicate entry id names the current
 *        occupant, an undeclared seat names the known seats. Never "later wins".
 * INV-3  Every `register` returns an idempotent disposer; `teardown()` runs all
 *        disposers in reverse registration order.
 * INV-4  Components never receive this registry: the shell hands contribution
 *        modules a frozen `ui` facade, and `mount(root, props)` gets plain props.
 * INV-9  Missing required occupants are reported by the shell audit, not by a
 *        blank page.
 * INV-10 `UI_API` major mismatch is refused by the loader, never guessed.
 *
 * Seat table (shell-declared; contributions are read-only consumers):
 *   nav     list   navigation rows, PROJECTED from `main` views — there is no
 *                  independent nav registration, so "a nav row without a page"
 *                  cannot exist.
 *   main    keyed  content pages; one entry is active at a time, `id` doubles
 *                  as the hash key (`#/view/<id>`). An entry may carry an
 *                  optional `subtitle` (one line) that the shell renders next
 *                  to the content-header title (0.3.0).
 *   board   list   (reserved, U4) workbench area.
 *   sidebar list   (reserved) side rail area.
 *   status  list   (reserved) status bar area.
 */

export const UI_API = 1;

/** Major version the shell accepts (`Math.floor(contribution.UI_API)` must equal this). */
export const UI_API_ROOT = 1;

export const SEATS = Object.freeze({
  nav: Object.freeze({ kind: "list" }),
  main: Object.freeze({ kind: "keyed" }),
  board: Object.freeze({ kind: "list" }),
  sidebar: Object.freeze({ kind: "list" }),
  status: Object.freeze({ kind: "list" }),
});

const SEAT_IDS = Object.freeze(Object.keys(SEATS));
const MAX_ID_LENGTH = 128;

/** Registry failures carry a stable `code` (the shell branches on it, never text). */
export class SeatRegistryError extends Error {
  constructor(code, message, details = {}) {
    super(message);
    this.name = "SeatRegistryError";
    this.code = code;
    this.details = details;
  }
}

const hasOwn = (object, key) => Object.prototype.hasOwnProperty.call(object, key);

function assertSeatId(seatId) {
  if (typeof seatId !== "string" || !hasOwn(SEATS, seatId)) {
    throw new SeatRegistryError("unknown_seat", `未知座位：${String(seatId)}`, {
      seatId: String(seatId),
      knownSeats: SEAT_IDS,
    });
  }
}

function normalizeEntry(seatId, spec) {
  if (!spec || typeof spec !== "object") {
    throw new SeatRegistryError("invalid_entry", `座位 ${seatId} 的注册项必须是对象`, { seatId });
  }
  const id = typeof spec.id === "string" ? spec.id.trim() : "";
  if (!id) {
    throw new SeatRegistryError("invalid_entry", `${seatId} 注册项缺少必填字段 id`, { seatId });
  }
  if (id.length > MAX_ID_LENGTH) {
    throw new SeatRegistryError("invalid_entry", `id 超过 ${MAX_ID_LENGTH} 字符：${id}`, { seatId, id });
  }
  const mount = typeof spec.mount === "function" ? spec.mount : null;
  const esModule = typeof spec.es_module === "string" && spec.es_module.trim() ? spec.es_module.trim() : null;
  if (!mount && !esModule) {
    throw new SeatRegistryError(
      "invalid_entry",
      `${seatId}/${id} 必须提供 mount(root, props) 或 es_module`,
      { seatId, id },
    );
  }
  const order = Number.isFinite(spec.order) ? Number(spec.order) : 0;
  const nav = seatId === "main" ? spec.nav !== false : false;
  const styles = Array.isArray(spec.styles)
    ? Object.freeze(spec.styles.filter((item) => typeof item === "string" && item.trim()).map((item) => item.trim()))
    : Object.freeze([]);
  return Object.freeze({
    id,
    seatId,
    kind: SEATS[seatId].kind,
    title: typeof spec.title === "string" && spec.title.trim() ? spec.title.trim() : id,
    // Optional one-line descriptor rendered by the shell content header (0.3.0).
    subtitle:
      typeof spec.subtitle === "string" && spec.subtitle.trim() ? spec.subtitle.trim() : null,
    order,
    icon: typeof spec.icon === "string" && spec.icon.trim() ? spec.icon.trim() : null,
    nav,
    mount,
    es_module: esModule,
    unmount: typeof spec.unmount === "function" ? spec.unmount : null,
    styles,
    projected: false,
  });
}

function sortEntries(entries) {
  return entries.sort((left, right) => left.order - right.order || left.id.localeCompare(right.id));
}

/**
 * The shell-owned seat registry.
 *
 * A single instance is created by `app.js`. Contribution modules never touch it
 * directly: they receive the frozen facade built in `app.js` (see `createUiFacade`).
 */
export class SeatRegistry {
  constructor() {
    /** @type {Map<string, {seatId: string, kind: string, ownerId: string}>} */
    this._declared = new Map();
    /** @type {Map<string, Map<string, object>>} */
    this._entries = new Map();
    /** @type {Map<string, Set<{callback: Function, disposed: boolean}>>} */
    this._pending = new Map();
    /** @type {Map<string, Set<Function>>} */
    this._listeners = new Map();
    /** @type {object[]} */
    this._order = [];
    /** @type {Function[]} */
    this._injections = [];
    this._tornDown = false;
  }

  // ── declare (shell only) ─────────────────────────────────────────────────

  /** Claim a seat. Throws on unknown seats and on a second declaration. */
  declare(seatId, ownerId = "shell") {
    this._assertAlive();
    assertSeatId(seatId);
    const previous = this._declared.get(seatId);
    if (previous) {
      throw new SeatRegistryError(
        "seat_already_declared",
        `座位 ${seatId} 已被 ${previous.ownerId} 声明`,
        { seatId, ownerId: previous.ownerId },
      );
    }
    const record = Object.freeze({
      seatId,
      kind: SEATS[seatId].kind,
      ownerId: typeof ownerId === "string" && ownerId ? ownerId : "shell",
    });
    this._declared.set(seatId, record);
    const pending = this._pending.get(seatId);
    if (pending) {
      this._pending.delete(seatId);
      for (const registration of [...pending]) {
        if (registration.disposed) continue;
        try {
          const result = registration.callback(record);
          if (typeof result === "function") this._injections.push(result);
        } catch (error) {
          console.error(`[trellis] whenSeat(${seatId}) callback failed`, error);
        }
      }
    }
    return record;
  }

  // ── register (contributions) ─────────────────────────────────────────────

  /**
   * Register one entry into a declared seat.
   *
   * @returns {() => void} idempotent disposer
   */
  register(seatId, spec) {
    this._assertAlive();
    assertSeatId(seatId);
    if (seatId === "nav") {
      // INV-2 / nav projection: navigation is derived from `main` views. A direct
      // nav registration would allow "有导航无内容", so it fails loud instead.
      throw new SeatRegistryError(
        "projected_seat",
        "nav 是视图投影座位：请注册 main 视图并保持 nav !== false",
        { seatId },
      );
    }
    const declared = this._declared.get(seatId);
    if (!declared) {
      throw new SeatRegistryError(
        "seat_not_declared",
        `座位 ${seatId} 尚未声明（只有壳可以 declare）`,
        { seatId, declaredSeats: [...this._declared.keys()] },
      );
    }
    const entry = normalizeEntry(seatId, spec);
    const occupant = this._findEntryById(entry.id);
    if (occupant) {
      throw new SeatRegistryError(
        "duplicate_entry",
        `贡献 id '${entry.id}' 已被座位 ${occupant.seatId} 占用（title=${occupant.title}）`,
        { seatId, id: entry.id, occupantSeat: occupant.seatId },
      );
    }

    const bucket = this._entries.get(seatId) || new Map();
    this._entries.set(seatId, bucket);
    bucket.set(entry.id, entry);
    this._order.push(entry);
    if (seatId === "main" && entry.nav) this._projectNav(entry);
    this._notify(seatId);
    if (seatId === "main" && entry.nav) this._notify("nav");

    let disposed = false;
    return () => {
      if (disposed) return;
      disposed = true;
      const current = this._entries.get(seatId);
      if (!current || current.get(entry.id) !== entry) return;
      current.delete(entry.id);
      const index = this._order.indexOf(entry);
      if (index >= 0) this._order.splice(index, 1);
      if (seatId === "main" && entry.nav) {
        this._unprojectNav(entry.id);
        this._notify("nav");
      }
      this._notify(seatId);
    };
  }

  // ── inject (whenSeat) ────────────────────────────────────────────────────

  /**
   * Run `callback(seat)` once the seat is declared (immediately when it already
   * is). Returns an `off()` that cancels the pending callback or its disposer.
   */
  whenSeat(seatId, callback) {
    this._assertAlive();
    assertSeatId(seatId);
    if (typeof callback !== "function") {
      throw new SeatRegistryError("invalid_callback", `whenSeat(${seatId}) 需要函数回调`, { seatId });
    }
    const declared = this._declared.get(seatId);
    if (declared) {
      let off = null;
      try {
        const result = callback(declared);
        if (typeof result === "function") {
          off = result;
          this._injections.push(result);
        }
      } catch (error) {
        console.error(`[trellis] whenSeat(${seatId}) callback failed`, error);
      }
      let cancelled = false;
      return () => {
        if (cancelled) return;
        cancelled = true;
        if (typeof off !== "function") return;
        try {
          off();
        } catch (error) {
          console.error(`[trellis] whenSeat(${seatId}) disposer failed`, error);
        }
      };
    }
    const pending = this._pending.get(seatId) || new Set();
    this._pending.set(seatId, pending);
    const registration = { callback, disposed: false };
    pending.add(registration);
    return () => {
      registration.disposed = true;
      pending.delete(registration);
    };
  }

  // ── read / subscribe ─────────────────────────────────────────────────────

  /** Read-only snapshot of a seat, sorted by `(order, id)`. */
  entriesOf(seatId) {
    assertSeatId(seatId);
    const bucket = this._entries.get(seatId);
    return bucket ? sortEntries([...bucket.values()]) : [];
  }

  /** Subscribe to registrations/unregistrations of a seat; returns `off()`. */
  subscribe(seatId, listener) {
    assertSeatId(seatId);
    if (typeof listener !== "function") {
      throw new SeatRegistryError("invalid_callback", `subscribe(${seatId}) 需要函数监听器`, { seatId });
    }
    const listeners = this._listeners.get(seatId) || new Set();
    this._listeners.set(seatId, listeners);
    listeners.add(listener);
    let removed = false;
    return () => {
      if (removed) return;
      removed = true;
      listeners.delete(listener);
    };
  }

  /** Is `seatId` declared, and by whom? (read-only shell diagnostics) */
  declarationOf(seatId) {
    assertSeatId(seatId);
    return this._declared.get(seatId) || null;
  }

  /** Reverse-order teardown of every registration and pending injection. */
  teardown() {
    if (this._tornDown) return;
    this._tornDown = true;
    const entries = [...this._order].reverse();
    for (const entry of entries) {
      try {
        if (entry.seatId === "main" && entry.nav) this._unprojectNav(entry.id);
      } catch (error) {
        console.error("[trellis] nav projection teardown failed", error);
      }
    }
    for (const entry of entries) {
      if (typeof entry.unmount !== "function") continue;
      try {
        entry.unmount();
      } catch (error) {
        console.error(`[trellis] unmount(${entry.id}) failed`, error);
      }
    }
    for (const injection of [...this._injections].reverse()) {
      try {
        injection();
      } catch (error) {
        console.error("[trellis] injected disposer failed", error);
      }
    }
    this._injections = [];
    this._order = [];
    this._entries.clear();
    this._pending.clear();
    this._listeners.clear();
    this._declared.clear();
  }

  // ── internals ────────────────────────────────────────────────────────────

  _assertAlive() {
    if (this._tornDown) {
      throw new SeatRegistryError("registry_torn_down", "座位注册表已销毁，不能继续注册", {});
    }
  }

  _findEntryById(id) {
    for (const bucket of this._entries.values()) {
      for (const entry of bucket.values()) {
        if (!entry.projected && entry.id === id) return entry;
      }
    }
    return null;
  }

  _projectNav(view) {
    const bucket = this._entries.get("nav") || new Map();
    this._entries.set("nav", bucket);
    bucket.set(
      view.id,
      Object.freeze({
        id: view.id,
        viewId: view.id,
        seatId: "nav",
        kind: "list",
        title: view.title,
        order: view.order,
        icon: view.icon,
        nav: true,
        mount: null,
        es_module: null,
        unmount: null,
        styles: Object.freeze([]),
        projected: true,
      }),
    );
  }

  _unprojectNav(id) {
    this._entries.get("nav")?.delete(id);
  }

  _notify(seatId) {
    const listeners = this._listeners.get(seatId);
    if (!listeners || !listeners.size) return;
    const snapshot = this.entriesOf(seatId);
    for (const listener of [...listeners]) {
      try {
        listener(snapshot, seatId);
      } catch (error) {
        console.error(`[trellis] seat ${seatId} listener failed`, error);
      }
    }
  }
}

/**
 * The frozen object handed to a contribution module's `apply(ui)`.
 *
 * Deliberately absent: `declare` (INV-1), `teardown`, registry internals. The
 * shell keeps those; contributions can only read declarations and register in.
 */
export function createUiFacade(registry, { host = null, navigate = null } = {}) {
  if (!(registry instanceof SeatRegistry)) {
    throw new SeatRegistryError("invalid_registry", "createUiFacade 需要 SeatRegistry", {});
  }
  const facade = {
    uiApi: UI_API,
    host: Object.freeze({ id: host?.id || "unknown", version: String(host?.version || "0.0.0") }),
    seats: Object.freeze(SEAT_IDS.reduce((table, seatId) => ({ ...table, [seatId]: SEATS[seatId] }), {})),
    register: (seatId, spec) => registry.register(seatId, spec),
    whenSeat: (seatId, callback) => registry.whenSeat(seatId, callback),
    entriesOf: (seatId) => registry.entriesOf(seatId),
    subscribe: (seatId, listener) => registry.subscribe(seatId, listener),
    declarationOf: (seatId) => registry.declarationOf(seatId),
    navigate: (viewId) => (typeof navigate === "function" ? navigate(String(viewId)) : false),
  };
  return Object.freeze(facade);
}
