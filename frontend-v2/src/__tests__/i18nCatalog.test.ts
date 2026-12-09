/**
 * CI guards for the UI catalogs (messages/en.json + messages/de.json): one
 * language per screen, no raw key path on screen.
 *
 * 1. Every translation key the code uses resolves in BOTH catalogs — a missing
 *    key renders as its raw path ("SESSIONS.VIEWLABEL" in the chat menu).
 * 2. en and de hold exactly the same keys.
 * 3. A de value identical to its en value is still English. Allowed only for
 *    the names, units, abbreviations and loanwords in `deSameAsEn.allow.json`;
 *    every other key must differ. Keys not fixed yet sit in
 *    `deSameAsEn.baseline.json`, which may only shrink.
 */
import fs from "node:fs";
import path from "node:path";
import { describe, it, expect } from "vitest";
import en from "../../messages/en.json";
import de from "../../messages/de.json";
import allow from "./i18n/deSameAsEn.allow.json";
import baseline from "./i18n/deSameAsEn.baseline.json";
import {
  flatten,
  sameAsEnglish,
  scanSource,
  sourceFiles,
  unresolved,
  type Tree,
} from "./i18n/catalogScan";

const SRC = path.resolve(__dirname, "..");
const EN = en as unknown as Tree;
const DE = de as unknown as Tree;

function allUses() {
  return sourceFiles(SRC).flatMap((f) => scanSource(fs.readFileSync(f, "utf8"), path.relative(SRC, f)));
}

describe("i18n catalog guard", () => {
  const uses = allUses();

  it("the scan sees the code (sanity: thousands of keys)", () => {
    expect(uses.length).toBeGreaterThan(3000);
  });

  it.each([
    ["en", EN],
    ["de", DE],
  ])("every key the code uses exists in %s.json", (_name, tree) => {
    const missing = unresolved(uses, tree).map((u) => `${u.file}:${u.line} ${u.key}${u.kind === "prefix" ? ".*" : ""}`);
    expect(missing).toEqual([]);
  });

  it("en.json and de.json hold the same keys", () => {
    const e = new Set(Object.keys(flatten(EN)));
    const d = new Set(Object.keys(flatten(DE)));
    expect({
      onlyInEn: [...e].filter((k) => !d.has(k)),
      onlyInDe: [...d].filter((k) => !e.has(k)),
    }).toEqual({ onlyInEn: [], onlyInDe: [] });
  });

  it("no de value is still the English text (beyond allow-list and shrinking baseline)", () => {
    const allowed = new Set([...(allow.keys as string[]), ...(baseline as string[])]);
    const offenders = sameAsEnglish(EN, DE).filter((k) => !allowed.has(k));
    expect(offenders).toEqual([]);
  });

  it("the baseline only shrinks: a key that is translated now leaves it", () => {
    const same = new Set(sameAsEnglish(EN, DE));
    expect((baseline as string[]).filter((k) => !same.has(k))).toEqual([]);
  });

  it("the allow-list holds no stale or doubled entries", () => {
    const same = new Set(sameAsEnglish(EN, DE));
    const keys = allow.keys as string[];
    expect(keys.filter((k) => !same.has(k))).toEqual([]);
    expect(keys.filter((k) => (baseline as string[]).includes(k))).toEqual([]);
  });
});

// Sabotage probes for the scanner itself: each shape must be caught.
describe("i18n catalog scan", () => {
  const tree: Tree = { sessions: { chat: "Chat", groups: { a: "A" } }, top: "Top" };

  it("finds a missing key under the translator's namespace (the viewLabel bug)", () => {
    const src = 'const t = useTranslations("sessions");\nexport const X = () => <b>{t("viewLabel")}</b>;';
    expect(unresolved(scanSource(src), tree).map((u) => u.key)).toEqual(["sessions.viewLabel"]);
  });

  it("resolves keys of several translators and of the root translator", () => {
    const src = [
      'const t = useTranslations("sessions");',
      "const tAll = useTranslations();",
      't("chat"); t.rich("chat"); tAll("top"); tAll("nope");',
    ].join("\n");
    expect(unresolved(scanSource(src), tree).map((u) => u.key)).toEqual(["nope"]);
  });

  it("does not count t.has() (probing a key is legal)", () => {
    const src = 'const t = useTranslations("sessions");\nif (t.has("maybe")) t("chat");';
    expect(unresolved(scanSource(src), tree)).toEqual([]);
  });

  it("checks the static prefix of a dynamic key", () => {
    const ok = 'const t = useTranslations("sessions");\nt(`groups.${k}`);';
    const bad = 'const t = useTranslations("sessions");\nt(`grups.${k}`);';
    expect(unresolved(scanSource(ok), tree)).toEqual([]);
    expect(unresolved(scanSource(bad), tree).map((u) => u.key)).toEqual(["sessions.grups"]);
  });

  it("flags a de value that equals the en value, but not a pure symbol or number", () => {
    const e: Tree = { a: "Timeline", b: "0 / {n}", c: "Zeit" };
    const d: Tree = { a: "Timeline", b: "0 / {n}", c: "Time" };
    expect(sameAsEnglish(e, d)).toEqual(["a"]);
  });
});
