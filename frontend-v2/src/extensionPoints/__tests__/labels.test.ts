/**
 * Every label in every registry, and every building-block name, exists in
 * BOTH catalogs (ADR-107 §2.4) — no English fallback leaks into the German
 * UI. Sabotage probes: delete `sessions.panels.browser` from de.json → red;
 * delete `cockpit.tabModels` (a menu label) from de.json → red.
 */
import { describe, it, expect } from "vitest";
import en from "../../../messages/en.json";
import de from "../../../messages/de.json";
import { BUILDING_BLOCKS, EXTENSION_POINTS } from "../index";
import type { Label } from "../types";

function has(catalog: unknown, key: string): boolean {
  let node: unknown = catalog;
  for (const part of key.split(".")) {
    if (node === null || typeof node !== "object" || !(part in node)) return false;
    node = (node as Record<string, unknown>)[part];
  }
  return typeof node === "string" && node.length > 0;
}

const keys = [
  ...BUILDING_BLOCKS.map((b) => b.name.key),
  ...EXTENSION_POINTS.map((p) => p.label.key),
  ...EXTENSION_POINTS.flatMap((p) => p.registry.all().map((e) => e.label.key)),
  // The menu name of a page (`nav.page` `menu.label`) — shown on every menu
  // surface since PR C2, so it must exist in both catalogs as well.
  ...EXTENSION_POINTS.flatMap((p) =>
    p.registry.all().flatMap((e) => {
      const menu = (e as { menu?: { label?: Label } }).menu;
      return menu?.label ? [menu.label.key] : [];
    }),
  ),
];

describe("extension point labels exist in both catalogs", () => {
  it("there is something to check", () => {
    expect(keys.length).toBeGreaterThan(5);
  });

  it.each(keys)("%s is in en.json and de.json", (key) => {
    expect(has(en, key), `en.json misses ${key}`).toBe(true);
    expect(has(de, key), `de.json misses ${key}`).toBe(true);
  });
});
