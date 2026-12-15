import assert from "node:assert/strict";
import { test } from "node:test";

import {
  SEATS,
  SeatRegistry,
  SeatRegistryError,
  UI_API,
  createUiFacade,
} from "../../../src/trellis/plugins/baseui/web/js/contract.js";

function declareAll(registry = new SeatRegistry()) {
  for (const seat of Object.keys(SEATS)) registry.declare(seat);
  return registry;
}

function expectRegistryError(fn, code) {
  assert.throws(fn, (error) => {
    assert.ok(error instanceof SeatRegistryError);
    assert.equal(error.code, code);
    return true;
  });
}

test("main views sort deterministically and project into nav", () => {
  const registry = declareAll();
  registry.register("main", { id: "b", title: "B", order: 10, es_module: "/b.js" });
  registry.register("main", {
    id: "a",
    title: "A",
    order: 5,
    icon: "monitor",
    mount: () => () => {},
  });
  registry.register("main", { id: "c", title: "C", order: 5, es_module: "/c.js" });

  assert.deepEqual(
    registry.entriesOf("main").map((entry) => entry.id),
    ["a", "c", "b"],
  );
  assert.deepEqual(
    registry.entriesOf("nav").map((entry) => entry.id),
    ["a", "c", "b"],
  );
  assert.equal(registry.entriesOf("main")[0].title, "A");

  const hidden = registry.register("main", {
    id: "hidden",
    nav: false,
    es_module: "/hidden.js",
  });
  assert.ok(!registry.entriesOf("nav").some((entry) => entry.id === "hidden"));
  hidden();
});

test("registration fails loud for projected, undeclared and duplicate seats", () => {
  const registry = declareAll();
  expectRegistryError(
    () => registry.register("nav", { id: "n", es_module: "/n.js" }),
    "projected_seat",
  );
  registry.register("main", { id: "a", es_module: "/a.js" });
  expectRegistryError(
    () => registry.register("board", { id: "a", es_module: "/a.js" }),
    "duplicate_entry",
  );

  const partial = new SeatRegistry();
  partial.declare("main");
  expectRegistryError(
    () => partial.register("board", { id: "b", es_module: "/b.js" }),
    "seat_not_declared",
  );
});

test("disposers are idempotent and remove nav projections", () => {
  const registry = declareAll();
  const dispose = registry.register("main", { id: "a", es_module: "/a.js" });

  assert.equal(registry.entriesOf("main").length, 1);
  assert.equal(registry.entriesOf("nav").length, 1);
  dispose();
  dispose();
  assert.deepEqual(registry.entriesOf("main"), []);
  assert.deepEqual(registry.entriesOf("nav"), []);
});

test("whenSeat runs pending callbacks once the seat is declared", () => {
  const registry = new SeatRegistry();
  const seen = [];
  const offPending = registry.whenSeat("main", (seat) => {
    seen.push(seat);
    return () => seen.push("disposed");
  });
  offPending();
  registry.declare("main");

  let immediate = 0;
  const offImmediate = registry.whenSeat("main", () => {
    immediate += 1;
    return () => seen.push("immediate-disposed");
  });
  assert.equal(immediate, 1);
  offImmediate();
  assert.deepEqual(seen, ["immediate-disposed"]);
});

test("teardown unmounts entries, runs injections and blocks reuse", () => {
  const registry = declareAll();
  const calls = [];
  registry.register("main", {
    id: "a",
    unmount: () => calls.push("unmount"),
    mount: () => () => {},
  });
  registry.whenSeat("main", () => () => calls.push("injection"));

  registry.teardown();
  assert.deepEqual(calls, ["unmount", "injection"]);
  expectRegistryError(
    () => registry.register("main", { id: "late", es_module: "/late.js" }),
    "registry_torn_down",
  );
});

test("the frozen UI facade exposes registration but not shell-only controls", () => {
  const registry = declareAll();
  const facade = createUiFacade(registry, {
    host: { id: "baseui", version: "0.8.1" },
    navigate: (id) => id,
  });

  assert.equal(facade.uiApi, UI_API);
  assert.equal(facade.host.id, "baseui");
  assert.equal("declare" in facade, false);
  assert.equal("teardown" in facade, false);
  assert.equal(Object.isFrozen(facade), true);
  assert.equal(facade.navigate("system"), "system");

  const dispose = facade.register("main", { id: "v", es_module: "/v.js" });
  assert.equal(facade.entriesOf("main").length, 1);
  assert.equal(facade.declarationOf("main").ownerId, "shell");
  dispose();
  assert.equal(facade.entriesOf("main").length, 0);
});
