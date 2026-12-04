/**
 * The registry core of ADR-107: one door for built-ins, tests and any later
 * source. Sabotage probes: drop the duplicate check, the building-block
 * lookup, the `enabled` skip or the order sort in `registry.ts` → the
 * matching case goes red.
 */
import { describe, it, expect } from "vitest";
import { FlaskConical } from "lucide-react";
import { createRegistry } from "../registry";
import type { BuildingBlockMeta, EntryBase } from "../types";

const BLOCKS: BuildingBlockMeta[] = [
  { id: "on", name: { key: "x.on", fallback: "On" }, source: "builtin", enabled: true },
  { id: "off", name: { key: "x.off", fallback: "Off" }, source: "builtin", enabled: false },
];
const lookup = (id: string) => BLOCKS.find((b) => b.id === id);
const entry = (id: string, extra: Partial<EntryBase> = {}): EntryBase => ({
  id,
  buildingBlock: "on",
  label: { key: `x.${id}`, fallback: id },
  icon: FlaskConical,
  ...extra,
});

describe("createRegistry", () => {
  it("carries its extension point id", () => {
    expect(createRegistry("test.point", lookup).id).toBe("test.point");
  });

  it("registers, finds and lists an entry", () => {
    const r = createRegistry<EntryBase>("test.point", lookup);
    r.register(entry("alpha"));
    expect(r.has("alpha")).toBe(true);
    expect(r.get("alpha")?.id).toBe("alpha");
    expect(r.all().map((e) => e.id)).toEqual(["alpha"]);
  });

  it("throws on a duplicate id", () => {
    const r = createRegistry<EntryBase>("test.point", lookup);
    r.register(entry("alpha"));
    expect(() => r.register(entry("alpha"))).toThrow(/duplicate/);
  });

  it("throws on an unknown building block", () => {
    const r = createRegistry<EntryBase>("test.point", lookup);
    expect(() => r.register(entry("alpha", { buildingBlock: "nobody" }))).toThrow(/unknown building block/);
  });

  it("throws on a malformed id", () => {
    const r = createRegistry<EntryBase>("test.point", lookup);
    expect(() => r.register(entry("Has Space"))).toThrow(/malformed/);
    expect(() => r.register(entry("-lead"))).toThrow(/malformed/);
  });

  it("skips an entry of a disabled building block silently — it appears nowhere", () => {
    const r = createRegistry<EntryBase>("test.point", lookup);
    const off = r.register(entry("ghost", { buildingBlock: "off" }));
    expect(typeof off).toBe("function");
    expect(() => off()).not.toThrow();
    expect(r.has("ghost")).toBe(false);
    expect(r.get("ghost")).toBeUndefined();
    expect(r.all()).toHaveLength(0);
  });

  it("sorts by order, ties keep registration order, no order = last", () => {
    const r = createRegistry<EntryBase>("test.point", lookup);
    r.register(entry("late"));
    r.register(entry("b", { order: 20 }));
    r.register(entry("a", { order: 10 }));
    r.register(entry("c", { order: 20 }));
    expect(r.all().map((e) => e.id)).toEqual(["a", "b", "c", "late"]);
  });

  it("unregister removes the entry and frees its id", () => {
    const r = createRegistry<EntryBase>("test.point", lookup);
    const off = r.register(entry("alpha"));
    off();
    expect(r.has("alpha")).toBe(false);
    expect(r.all()).toHaveLength(0);
    expect(() => r.register(entry("alpha"))).not.toThrow();
  });
});
