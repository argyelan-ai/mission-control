/**
 * `extensionPoints/index.ts` lists every registry (ADR-107 §2.8), so an
 * overview reads them all and a new registry cannot hide. Sabotage probe:
 * add `createRegistry("x.y")` in a new file of this directory without an
 * index row → red; remove the chat.panel row → red.
 */
import { describe, it, expect } from "vitest";
import { readFileSync, readdirSync } from "node:fs";
import { join } from "node:path";
import { EXTENSION_POINTS } from "../index";

const DIR = join(__dirname, "..");
const REGISTRY_FILES = readdirSync(DIR)
  .filter((n) => /\.tsx?$/.test(n) && n !== "registry.ts" && n !== "index.ts")
  .filter((n) => /\bcreateRegistry\s*[<(]/.test(readFileSync(join(DIR, n), "utf8")));

describe("the extension point index", () => {
  it("finds at least the chat.panel registry file", () => {
    expect(REGISTRY_FILES).toContain("chatPanels.tsx");
  });

  it.each(REGISTRY_FILES)("%s is listed in index.ts", (file) => {
    expect(EXTENSION_POINTS.map((p) => p.file)).toContain(file);
  });

  it("each listed id is the registry's own id, unique, and its file exists", () => {
    const ids = EXTENSION_POINTS.map((p) => p.id);
    expect(new Set(ids).size).toBe(ids.length);
    for (const p of EXTENSION_POINTS) {
      expect(p.registry.id).toBe(p.id);
      expect(readdirSync(DIR)).toContain(p.file);
    }
  });

  it("the built-in building blocks are all known", () => {
    const blocks = new Set(
      EXTENSION_POINTS.flatMap((p) => p.registry.all().map((e) => e.buildingBlock)),
    );
    expect([...blocks].sort()).toEqual(["bench-studio", "browser", "changes", "core", "group-result", "seal"]);
  });
});
