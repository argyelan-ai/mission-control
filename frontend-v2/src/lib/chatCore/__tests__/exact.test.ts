import { readFileSync } from "node:fs";
import { resolve } from "node:path";
import { describe, expect, it } from "vitest";
import { exact } from "@/lib/chatCore/steps";

/** What a person decides about is shown with every sign that cannot be seen
 *  written out: such a sign can hide text for a program, or make one name look
 *  like another. */
const written = (cp: number) => `⟨U+${cp.toString(16).toUpperCase().padStart(4, "0")}⟩`;

const HIDDEN: [string, number][] = [
  ["a tag sign (the block U+E0000..U+E007F carries text nobody sees)", 0xe0041],
  ["the first tag sign", 0xe0000],
  ["the last tag sign", 0xe007f],
  ["a variation selector", 0xfe00],
  ["a variation selector", 0xfe0d],
  ["a variation selector of the supplement", 0xe0100],
  ["the last variation selector of the supplement", 0xe01ef],
  ["Hangul filler", 0x3164],
  ["half-width Hangul filler", 0xffa0],
  ["Hangul choseong filler", 0x115f],
  ["Hangul jungseong filler", 0x1160],
  ["Khmer inherent vowel", 0x17b4],
  ["Khmer inherent vowel", 0x17b5],
  ["combining grapheme joiner", 0x034f],
  ["Mongolian free variation selector", 0x180b],
  ["Mongolian vowel separator", 0x180e],
  ["braille blank", 0x2800],
  ["interlinear annotation anchor", 0xfff9],
  ["object replacement", 0xfffc],
  ["musical formatting", 0x1d173],
  ["the old ones still go: bidi override", 0x202e],
  ["the old ones still go: zero width space", 0x200b],
  ["the old ones still go: a control sign", 0x0007],
];

describe("exact() writes out what cannot be seen", () => {
  it.each(HIDDEN)("%s: U+%#x", (_, cp) => {
    expect(exact(`a${String.fromCodePoint(cp)}b`)).toBe(`a${written(cp)}b`);
  });

  it("a whole run of tag signs is written out, sign by sign", () => {
    const run = [...("rm -rf")].map((c) => String.fromCodePoint(0xe0000 + c.charCodeAt(0))).join("");
    const out = exact(`ok${run}`);
    expect(out).not.toMatch(/[\u{e0000}-\u{e007f}]/u);
    expect(out.match(/⟨U\+E00/g)).toHaveLength(6);
  });

  it("what scripts and emoji need stays: joiners, an emoji with its presentation selector, plain text", () => {
    for (const ok of ["a‌b", "👨‍👩", "⚠️ careful", "✔︎", "1️⃣", "Grüße, 世界 שלום"]) expect(exact(ok)).toBe(ok);
  });

  it("a presentation selector with nothing before it that takes one is written out", () => {
    expect(exact("x️")).toBe(`x${written(0xfe0f)}`);
    expect(exact("️")).toBe(written(0xfe0f));
  });
});

/** The list the server keeps too (`_HIDDEN` in chat_core/values.py, tested in
 *  backend/tests/test_chat_core_hidden_signs.py from the same file): neither
 *  side can move without the other. */
const SIGNS = JSON.parse(
  // vitest runs in frontend-v2/
  readFileSync(resolve(process.cwd(), "../docs/specs/hidden-signs.json"), "utf8"),
) as {
  written: [string, string][];
  selectors: string[];
  selector_bases: [string, string][];
  kept: string[];
  stay: string[];
  selector_cases: [string, string][];
};
const cp = (h: string) => parseInt(h, 16);
const ends = (ranges: [string, string][]) =>
  ranges.flatMap(([a, b]) => [...new Set([cp(a), cp(b), Math.floor((cp(a) + cp(b)) / 2)])]);

describe("exact() agrees with the shared list docs/specs/hidden-signs.json", () => {
  it("the list is there", () => {
    expect(SIGNS.written.length).toBeGreaterThan(10);
    expect(SIGNS.selector_bases.length).toBeGreaterThan(10);
  });

  it.each(ends(SIGNS.written).map((c) => [c.toString(16).toUpperCase(), c] as const))("U+%s is written out", (_, c) => {
    expect(exact(`a${String.fromCodePoint(c)}b`)).toBe(`a${written(c)}b`);
  });

  it.each(SIGNS.stay.map((h) => [h, cp(h)] as const))("its neighbour U+%s stays", (_, c) => {
    const t = `a${String.fromCodePoint(c)}b`;
    expect(exact(t)).toBe(t);
  });

  it("the texts that must stay as they are stay", () => {
    for (const ok of SIGNS.kept) expect(exact(ok)).toBe(ok);
  });

  it("the cases of the selectors come out the same", () => {
    for (const [from, to] of SIGNS.selector_cases) expect(exact(from)).toBe(to);
  });

  it.each(ends(SIGNS.selector_bases).map((c) => [c.toString(16).toUpperCase(), c] as const))(
    "a selector after U+%s stays, in both forms",
    (_, c) => {
      for (const sel of SIGNS.selectors) {
        const t = `${String.fromCodePoint(c)}${String.fromCodePoint(cp(sel))}`;
        expect(exact(t)).toBe(t);
      }
    },
  );

  it("a selector after a sign just outside the bases is written out", () => {
    // 0x2B is a plus: no base. The server says the same.
    expect(exact("+\ufe0f")).toBe(`+${written(0xfe0f)}`);
    expect(exact("\u{1faff}\ufe0f")).toBe("\u{1faff}\ufe0f");
    expect(exact("\u{1fb00}\ufe0f")).toBe(`\u{1fb00}${written(0xfe0f)}`);
  });
});
