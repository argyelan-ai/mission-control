import { describe, expect, it } from "vitest";
import { LANE } from "../colors";
import { RUNTIME_TYPE_COLOR } from "../../components/shared/RuntimePill";
import { TYPE_COLORS } from "../../components/memory/graphConfig";
import { buildSegments } from "../../components/chat/ContextPanel";
import { CHAT_STATE_COLOR } from "../../components/layout/ChatList";
import { blockVars, cssText, resolveVar } from "./cssTokens";

/**
 * Category maps (lanes, runtime types, vault node types, context segments)
 * must keep their meaning when the palette changes. The warm palette made
 * the accent clay, which sits close to the error red (dE ≈ 18) — so the
 * accent may appear in a category map at most once, and never on a state
 * that has to read differently from "blocked/failed". Distances are CIE76
 * dE on the real values in globals.css, in both modes.
 */

const css = cssText();
const dark = blockVars(":root", css);
const light = new Map([...dark, ...blockVars(':root[data-theme="light"]', css)]);
const MODES = [["dark", dark], ["light", light]] as const;

function lab(hex: string): [number, number, number] {
  const [r, g, b] = [1, 3, 5].map((i) => parseInt(hex.slice(i, i + 2), 16) / 255)
    .map((c) => (c <= 0.04045 ? c / 12.92 : ((c + 0.055) / 1.055) ** 2.4));
  const f = (t: number) => (t > 0.008856 ? Math.cbrt(t) : 7.787 * t + 16 / 116);
  const X = (0.4124 * r + 0.3576 * g + 0.1805 * b) / 0.95047;
  const Y = 0.2126 * r + 0.7152 * g + 0.0722 * b;
  const Z = (0.0193 * r + 0.1192 * g + 0.9505 * b) / 1.08883;
  return [116 * f(Y) - 16, 500 * (f(X) - f(Y)), 200 * (f(Y) - f(Z))];
}
function dE(vars: Map<string, string>, a: string, b: string): number {
  const [x, y] = [a, b].map((c) => lab(resolveVar(c, vars).trim().toLowerCase()));
  return Math.hypot(x[0] - y[0], x[1] - y[1], x[2] - y[2]);
}

describe("category colours keep their meaning (warm palette)", () => {
  it.each(MODES)("%s: 'waiting for you' (user_test) never looks like blocked/failed", (_m, vars) => {
    expect(dE(vars, LANE.user_test, LANE.blocked)).toBeGreaterThanOrEqual(30);
    expect(dE(vars, LANE.user_test, LANE.review)).toBeGreaterThanOrEqual(30);
    expect(dE(vars, LANE.user_test, LANE.inbox)).toBeGreaterThanOrEqual(20);
  });

  it.each(MODES)("%s: runtime type pills are pairwise distinct", (_m, vars) => {
    const entries = Object.entries(RUNTIME_TYPE_COLOR);
    for (let i = 0; i < entries.length; i++) {
      for (let j = i + 1; j < entries.length; j++) {
        const d = dE(vars, entries[i][1], entries[j][1]);
        expect(d, `${entries[i][0]} vs ${entries[j][0]}`).toBeGreaterThanOrEqual(20);
      }
    }
  });

  it.each(MODES)("%s: vault node types — reference, deliverable and weekly_review stay apart", (_m, vars) => {
    expect(dE(vars, TYPE_COLORS.reference, TYPE_COLORS.deliverable)).toBeGreaterThanOrEqual(30);
    expect(dE(vars, TYPE_COLORS.reference, TYPE_COLORS.weekly_review)).toBeGreaterThanOrEqual(30);
    expect(dE(vars, TYPE_COLORS.reference, TYPE_COLORS.note)).toBeGreaterThanOrEqual(20);
    // clay vs red is the palette's closest chromatic pair (~17–18); pinned so it cannot get closer
    expect(dE(vars, TYPE_COLORS.deliverable, TYPE_COLORS.weekly_review)).toBeGreaterThanOrEqual(15);
  });

  it.each(MODES)("%s: context-window segments are pairwise distinct from the cache-read segment", (_m, vars) => {
    const segs = buildSegments({ input: 1, cacheRead: 1, cacheCreation: 1, output: 1 } as never);
    const cache = segs.find((s) => s.key === "cacheRead")!;
    for (const s of segs.filter((x) => x.key !== "cacheRead")) {
      expect(dE(vars, cache.color, s.color), s.key).toBeGreaterThanOrEqual(20);
    }
  });

  it.each(MODES)("%s: chat list 'waiting for you' dot matches the user_test lane, apart from errors and working", (_m, vars) => {
    expect(dE(vars, CHAT_STATE_COLOR.waiting, LANE.user_test)).toBeLessThan(1);
    expect(dE(vars, CHAT_STATE_COLOR.waiting, LANE.blocked)).toBeGreaterThanOrEqual(30);
    expect(dE(vars, CHAT_STATE_COLOR.waiting, CHAT_STATE_COLOR.working)).toBeGreaterThanOrEqual(20);
  });
});
