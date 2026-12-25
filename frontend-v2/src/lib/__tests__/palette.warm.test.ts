import { readFileSync } from "node:fs";
import { join } from "node:path";
import { describe, expect, it } from "vitest";
import manifest from "../../app/manifest";
import { THEME_COLOR } from "../themeScript";
import { blockVars, cssText, resolveVar } from "./cssTokens";

/**
 * Palette pins: dark = neutral grey after the Claude desktop app (operator
 * 01.12.2026), light = warm paper (28.11.2026). Pins the agreed key
 * values so a later palette change has to touch this file on purpose — and
 * the agreed ratios are re-computed from globals.css, not copied.
 */

const css = cssText();
const dark = blockVars(":root", css);
const light = new Map([...dark, ...blockVars(':root[data-theme="light"]', css)]);
const col = (vars: Map<string, string>, t: string) => resolveVar(`var(${t})`, vars).toLowerCase();

function lum(h: string): number {
  const [r, g, b] = [1, 3, 5].map((i) => parseInt(h.slice(i, i + 2), 16) / 255)
    .map((c) => (c <= 0.03928 ? c / 12.92 : ((c + 0.055) / 1.055) ** 2.4));
  return 0.2126 * r + 0.7152 * g + 0.0722 * b;
}
const ratio = (a: string, b: string) => {
  const [x, y] = [lum(a), lum(b)];
  return (Math.max(x, y) + 0.05) / (Math.min(x, y) + 0.05);
};

describe("warm neutral palette", () => {
  it("dark: page, shell and card tones are the agreed values", () => {
    expect(col(dark, "--color-bg-deep")).toBe("#131311"); // = the template's --ui-background
    expect(col(dark, "--color-p2-bg")).toBe("#131311"); // AppShell paints the page with p2-bg
    expect(col(dark, "--color-p2-pan")).toBe("#191917"); // sidebar / chat drawer
    expect(col(dark, "--color-bg-surface")).toBe("#131311");
    expect(col(dark, "--color-text-primary")).toBe("#efefef");
  });

  it("light: page, shell and card tones are the agreed values", () => {
    expect(col(light, "--color-bg-deep")).toBe("#f7f6f1");
    expect(col(light, "--color-p2-pan")).toBe("#f2f0ea");
    expect(col(light, "--color-bg-surface")).toBe("#ffffff");
    expect(col(light, "--color-text-primary")).toBe("#141413");
  });

  it("browser chrome colour (theme-color, PWA manifest) equals the page token in both modes", () => {
    expect(THEME_COLOR.dark.toLowerCase()).toBe(col(dark, "--color-bg-deep"));
    expect(THEME_COLOR.light.toLowerCase()).toBe(col(light, "--color-bg-deep"));
    const m = manifest();
    expect(m.theme_color?.toLowerCase()).toBe(col(dark, "--color-bg-deep"));
    expect(m.background_color?.toLowerCase()).toBe(col(dark, "--color-bg-deep"));
  });

  it("the accent is the template's bone in both modes (24.12.2026), the same as --ui-primary — never clay, never cyan", () => {
    const ui = readFileSync(join(__dirname, "../../styles/ui-foundation.css"), "utf8");
    const uiPrimary = (block: string) => /--ui-primary:\s*(#[0-9a-f]{6})/i.exec(block)![1].toLowerCase();
    const [uiDark, uiLight] = ui.split(/\[data-theme="light"\]/);
    expect(col(dark, "--color-accent")).toBe(uiPrimary(uiDark));
    expect(col(light, "--color-accent")).toBe(uiPrimary(uiLight));
    for (const vars of [dark, light]) {
      const a = col(vars, "--color-accent");
      const [r, g, b] = [1, 3, 5].map((i) => parseInt(a.slice(i, i + 2), 16));
      expect(r - b, `${a} is coloured`).toBeLessThan(20); // achromatic: no clay, no cyan
    }
  });

  it("the accent reads on its own ink and on the page (AA)", () => {
    for (const vars of [dark, light]) {
      expect(ratio(col(vars, "--color-on-accent"), col(vars, "--color-accent"))).toBeGreaterThanOrEqual(4.5);
      expect(ratio(col(vars, "--color-accent"), col(vars, "--color-bg-deep"))).toBeGreaterThanOrEqual(4.5);
    }
  });

  it.each([["dark", dark], ["light", light]] as const)("%s: primary/secondary/dim text clear AA on the page", (_m, vars) => {
    const page = col(vars, "--color-bg-deep");
    for (const t of ["--color-text-primary", "--color-text-secondary", "--color-text-dim"]) {
      expect(ratio(col(vars, t), page), t).toBeGreaterThanOrEqual(4.5);
    }
  });

  it("dark: hover / chip fill LIFTS above page and card (a resting fill never sinks into a black hole)", () => {
    const hover = lum(col(dark, "--color-bg-hover"));
    expect(hover).toBeGreaterThan(lum(col(dark, "--color-bg-deep")));
    expect(hover).toBeGreaterThan(lum(col(dark, "--color-bg-surface")));
    expect(ratio(col(dark, "--color-bg-hover"), col(dark, "--color-bg-surface"))).toBeGreaterThanOrEqual(1.1);
  });

  it("selection / active-chip fill (accent-subtle) is a neutral overlay, not a clay tint", () => {
    for (const block of [":root", ':root[data-theme="light"]']) {
      const v = blockVars(block, css).get("--color-accent-subtle") ?? dark.get("--color-accent-subtle") ?? "";
      expect(v, block).toMatch(/var\(--color-overlay\)/);
      expect(v, block).not.toMatch(/--color-accent\b/);
    }
  });

  it("accent-deep is the deeper step in both modes, and AA as text in light", () => {
    expect(lum(col(light, "--color-accent-deep"))).toBeLessThan(lum(col(light, "--color-accent")));
    expect(lum(col(dark, "--color-accent-deep"))).toBeLessThan(lum(col(dark, "--color-accent")));
    for (const s of ["--color-bg-deep", "--color-bg-base", "--color-bg-surface", "--color-bg-elevated", "--color-bg-hover"]) {
      expect(ratio(col(light, "--color-accent-deep"), col(light, s)), s).toBeGreaterThanOrEqual(4.5);
    }
  });

  it.each([["dark", dark], ["light", light]] as const)("%s: text-muted is its own step between secondary and dim", (_m, vars) => {
    const [sec, mut, dim] = ["--color-text-secondary", "--color-text-muted", "--color-text-dim"].map((t) => col(vars, t));
    expect(mut).not.toBe(sec);
    expect(mut).not.toBe(dim);
    const [ls, lm, ld] = [sec, mut, dim].map(lum);
    expect(Math.min(ls, ld) < lm && lm < Math.max(ls, ld)).toBe(true);
  });
});
