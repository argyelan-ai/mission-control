/** One font family for the whole app: General Sans for text and titles
 *  (Geist where its files are missing), Geist Mono for code and numbers, the symbols font only after Geist Mono
 *  for terminal icons. No other face is declared, preloaded or named in a
 *  component. */
import { readFileSync, readdirSync, statSync } from "node:fs";
import { join } from "node:path";
import { describe, expect, it } from "vitest";

const SRC = join(__dirname, "..");
const ALLOWED = new Set(["General Sans", "Geist", "Geist Mono", "Symbols Nerd Font Mono"]);
const GENERIC = /^(ui-sans-serif|ui-monospace|system-ui|sans-serif|monospace|SFMono-Regular|inherit|var\(.*\))$/;

const files: string[] = [];
const walk = (dir: string) => {
  for (const name of readdirSync(dir)) {
    const p = join(dir, name);
    if (name === "node_modules" || name === "__tests__") continue;
    if (statSync(p).isDirectory()) walk(p);
    else if (/\.(css|tsx?|mjs)$/.test(name)) files.push(p);
  }
};
walk(SRC);

/** Every family named in a font-family / fontFamily value or a font token. */
function familiesIn(src: string): string[] {
  const out: string[] = [];
  const values = [
    ...src.matchAll(/font-family:\s*([^;}]+)[;}]/g),
    ...src.matchAll(/--font-[a-z0-9-]+:\s*([^;]+);/g),
    ...src.matchAll(/fontFamily:\s*(["'`])(.*?)\1/g),
  ].map((m) => m[m.length - 1]);
  for (const v of values) {
    if (/^\d|^var\(--font-weight/.test(v.trim())) continue; // a weight token, not a family
    for (const part of v.split(",")) {
      const name = part.trim().replace(/^["']|["']$/g, "");
      if (name && !GENERIC.test(name)) out.push(name);
    }
  }
  return out;
}

describe("one font family", () => {
  it("names only General Sans, Geist, Geist Mono and the terminal symbols", () => {
    const strays = files.flatMap((f) => familiesIn(readFileSync(f, "utf8")).filter((n) => !ALLOWED.has(n)).map((n) => `${f.slice(SRC.length + 1)}: ${n}`));
    expect(strays).toEqual([]);
  });

  it("ships no other font file", () => {
    const fonts = readdirSync(join(SRC, "../public/fonts")).filter((f) => /\.(woff2?|ttf|otf)$/.test(f)).sort();
    expect(fonts).toEqual([
      "Geist-Variable.woff2",
      "GeistMono-Variable.woff2",
      "SymbolsNerdFontMono-Regular.ttf",
    ]);
  });
});
