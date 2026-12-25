import { readdirSync, readFileSync } from "fs";
import path from "path";
import { describe, expect, it } from "vitest";
import { countRules, countStyleA } from "../../../scripts/design/ratchet.mjs";
import { UI_FOUNDATION_CSS, blockVars, cssText } from "./cssTokens";

/**
 * Style A tokens (DESIGN.md, "Style A"): readable in both themes, complete in
 * both themes, and without any effect outside `.ui-scope`.
 */

const css = cssText(UI_FOUNDATION_CSS);
const dark = blockVars(".ui-scope", css);
const lightOnly = blockVars(':root[data-theme="light"] .ui-scope', css);
const THEMES = [["dark", dark], ["light", new Map([...dark, ...lightOnly])]] as const;

type Rgba = [number, number, number, number];
function rgba(hex: string): Rgba {
  if (!/^#([0-9a-f]{2}){3,4}$/.test(hex)) throw new Error(`not a hex colour: ${hex}`);
  const at = (i: number) => parseInt(hex.slice(i, i + 2), 16);
  return [at(1), at(3), at(5), hex.length === 9 ? at(7) / 255 : 1];
}
const mix = (top: Rgba, ground: Rgba, share: number) => [0, 1, 2].map((i) => top[i] * share + ground[i] * (1 - share)).concat(1) as Rgba;
const over = (top: Rgba, ground: Rgba) => mix(top, ground, top[3]);
function lum(c: Rgba): number {
  const [r, g, b] = c.slice(0, 3).map((v) => v / 255).map((v) => (v <= 0.03928 ? v / 12.92 : ((v + 0.055) / 1.055) ** 2.4));
  return 0.2126 * r + 0.7152 * g + 0.0722 * b;
}
function ratio(a: Rgba, b: Rgba): number {
  const [x, y] = [lum(a), lum(b)];
  return (Math.max(x, y) + 0.05) / (Math.min(x, y) + 0.05);
}

const SURFACES = ["background", "sidebar", "card", "popover", "secondary", "muted"];
const TEXT = ["foreground", "muted-foreground", "dim", "ok", "warn", "destructive", "info"];

describe.each(THEMES)("Style A contrast, %s", (_name, vars) => {
  const col = (t: string) => rgba(vars.get(`--ui-${t}`) ?? "missing");

  it("every text tone is ≥ 4.5:1 on every surface", () => {
    const low = SURFACES.flatMap((s) => TEXT.map((t) => [`${t} on ${s}`, ratio(col(t), col(s))] as const)).filter(([, r]) => r < 4.5);
    expect(low).toEqual([]);
  });

  it("the primary button is readable, also under the pointer (80 %)", () => {
    expect(ratio(col("primary-foreground"), col("primary"))).toBeGreaterThanOrEqual(4.5);
    for (const s of SURFACES) expect(ratio(col("primary-foreground"), mix(col("primary"), col(s), 0.8)), s).toBeGreaterThanOrEqual(4.5);
  });

  it("the destructive button is readable", () => {
    expect(ratio(col("primary-foreground"), col("destructive"))).toBeGreaterThanOrEqual(4.5);
  });

  it("the focus ring is ≥ 3:1 on every surface", () => {
    for (const s of SURFACES) expect(ratio(over(col("ring"), col(s)), col(s)), s).toBeGreaterThanOrEqual(3);
  });

  it("the word of every effort level is ≥ 4.5:1 on every surface", () => {
    const share = parseFloat(vars.get("--ui-effort-ink-share")!) / 100;
    for (const level of ["low", "medium", "high", "xhigh", "max"])
      for (const s of SURFACES) expect(ratio(mix(col("effort-ink"), col(`effort-${level}`), share), col(s)), `${level} on ${s}`).toBeGreaterThanOrEqual(4.5);
  });
});

describe("Style A token sheet", () => {
  it("every colour has a light value, except the effort levels (same in both)", () => {
    const missing = [...dark].filter(([k, v]) => v.startsWith("#") && !lightOnly.has(k)).map(([k]) => k);
    expect(missing).toEqual(["low", "medium", "high", "xhigh", "max"].map((l) => `--ui-effort-${l}`));
  });

  it("touches nothing outside the scope: every selector names a ui- class", () => {
    const selectors = [...css.matchAll(/([^{};]+)\{/g)]
      .map((m) => m[1].trim())
      .filter((s) => !s.startsWith("@") && !/^(from|to|[\d.]+%)$/.test(s));
    expect(selectors.length).toBeGreaterThan(20);
    expect(selectors.flatMap((s) => s.split(",")).filter((s) => !/\.ui-/.test(s))).toEqual([]);
  });

  it("the shared @theme block only adds ui- colours, no scale that existing pages read", () => {
    const names = [...blockVars("@theme inline", css).keys()];
    expect(names.length).toBeGreaterThan(10);
    expect(names.filter((n) => !n.startsWith("--color-ui-"))).toEqual([]);
  });
});

describe("Style A components", () => {
  const DIR = path.resolve(__dirname, "../../components/foundation");
  const files = readdirSync(DIR).filter((f) => f.endsWith(".tsx"));

  it.each(files)("%s holds no free value and nothing of the old set", (file) => {
    const src = readFileSync(path.join(DIR, file), "utf8");
    const { "space-offscale": _oldScale, ...free } = countRules(src) as Record<string, number>;
    const found = Object.entries({ ...free, ...countStyleA(`components/foundation/${file}`, src) }).filter(([, n]) => n);
    expect(found).toEqual([]);
  });

  it("violet stays in the effort slider", () => {
    const users = files.filter((f) => /ui-effort/.test(readFileSync(path.join(DIR, f), "utf8")));
    expect(users).toEqual(["EffortSlider.tsx"]);
  });
});
