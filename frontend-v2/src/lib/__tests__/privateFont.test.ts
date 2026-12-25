import { mkdirSync, mkdtempSync, rmSync, writeFileSync } from "node:fs";
import { tmpdir } from "node:os";
import { join } from "node:path";
import { afterEach, beforeEach, expect, it } from "vitest";
import { privateFont } from "@/lib/privateFont";

let dir = "";
const put = (weight: number) => writeFileSync(join(dir, "fonts/private", `GeneralSans-${weight}.woff2`), "x");
beforeEach(() => {
  dir = mkdtempSync(join(tmpdir(), "font-"));
  mkdirSync(join(dir, "fonts/private"), { recursive: true });
});
afterEach(() => rmSync(dir, { recursive: true, force: true }));

it("without the files: Geist, and nothing asks for a file that is not there", () => {
  expect(privateFont(dir)).toEqual({ css: null, preload: ["/fonts/Geist-Variable.woff2"] });
});

it("a missing weight counts as no font: never half of it", () => {
  put(400);
  put(500);
  expect(privateFont(dir).css).toBeNull();
});

it("with all three weights: declared and preloaded", () => {
  [400, 500, 600].forEach(put);
  const font = privateFont(dir);
  for (const w of [400, 500, 600]) expect(font.css).toContain(`/fonts/private/GeneralSans-${w}.woff2`);
  expect(font.preload).toEqual(["/fonts/private/GeneralSans-400.woff2", "/fonts/private/GeneralSans-500.woff2"]);
});
