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
