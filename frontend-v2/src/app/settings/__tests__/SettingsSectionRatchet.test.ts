/**
 * Extension point `settings.section` (ADR-107 §2.8, declared exception).
 *
 * `SECTIONS` (sections.ts) stays the one data list. A NEW section gets its
 * body from `SECTION_BODIES` (sectionBodies.tsx); the older sections keep
 * their `activeSection === "…"` branch in app/settings/page.tsx until they
 * are touched — and that chain may only shrink.
 *
 * Sabotage probes: add an `activeSection === "navigation"` branch to the page
 * (→ ratchet red); add a section to SECTIONS without a body (→ "every
 * section has a body" red); drop `sections.navigation` from de.json (→
 * catalogs red).
 */
import { describe, expect, it } from "vitest";
import { readFileSync } from "node:fs";
import { join } from "node:path";
import en from "../../../../messages/en.json";
import de from "../../../../messages/de.json";
import { SECTIONS } from "@/components/settings/sections";
import { SECTION_BODIES } from "@/components/settings/sectionBodies";

/** Counted on origin/main 4890d5ccc when PR C2 was built. Lower it when a branch leaves; never raise it. */
const LEGACY_BRANCHES_MAX = 18;

/** The sections whose body is still a branch in the page (plus `more`, which forwards to /more). */
const LEGACY_IDS = [
  "more",
  "profile", "security", "appearance", "language", "shortcuts",
  "autonomy", "intelligence", "costs", "night-shift",
  "claude", "github", "slack", "telegram", "ai-providers",
  "apikeys", "credentials",
  "users", "about",
];

const page = readFileSync(join(__dirname, "..", "page.tsx"), "utf8");

function has(catalog: unknown, key: string): boolean {
  let node: unknown = catalog;
  for (const part of key.split(".")) {
    if (node === null || typeof node !== "object" || !(part in node)) return false;
    node = (node as Record<string, unknown>)[part];
  }
  return typeof node === "string" && node.length > 0;
}

describe("settings.section", () => {
  it(`the legacy body chain does not grow (at most ${LEGACY_BRANCHES_MAX} branches)`, () => {
    const count = page.split('activeSection === "').length - 1;
    expect(count).toBeLessThanOrEqual(LEGACY_BRANCHES_MAX);
  });

  it("the page renders SECTION_BODIES before the legacy chain", () => {
    expect(page).toMatch(/SECTION_BODIES\[activeSection\]/);
  });

  it("every body belongs to a section, and no section has two bodies", () => {
    const ids = SECTIONS.map((s) => s.id);
    for (const key of Object.keys(SECTION_BODIES)) {
      expect(ids, `${key} has a body but no SECTIONS entry`).toContain(key);
      expect(LEGACY_IDS, `${key} is in SECTION_BODIES and in the legacy chain`).not.toContain(key);
    }
  });

  it("every section has a body: in SECTION_BODIES, or one of the pinned legacy branches", () => {
    for (const s of SECTIONS) {
      expect(s.id in SECTION_BODIES || LEGACY_IDS.includes(s.id), `${s.id} has no body`).toBe(true);
    }
  });

  it.each(SECTIONS.map((s) => s.labelKey))("settings.%s is in en.json and de.json", (key) => {
    expect(has(en, `settings.${key}`), `en.json misses settings.${key}`).toBe(true);
    expect(has(de, `settings.${key}`), `de.json misses settings.${key}`).toBe(true);
  });
});
