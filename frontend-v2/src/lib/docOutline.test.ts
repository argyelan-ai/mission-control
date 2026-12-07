import { describe, it, expect } from "vitest";
import { parseDocOutline } from "./docOutline";

/** Shortened, but structure 1:1 from a real run (22.08.2026) — including
 *  the preamble quote that the engine writes into the scaffold. Recorded data, so the content stays German.  */
const REAL_DOCUMENT = `# Kürze-Probe: Ergebnis-Dokument im Handy-Panel

> Lebendes Ergebnis-Dokument dieser Gruppe. Es schreibt NUR der Lead-Agent —
> im Synthese-Turn am Ende jeder Runde.

## Ziel

Wie sollte das Ergebnis-Dokument auf dem Handy dargestellt werden?

## Stand nach Runde 1

**Empfehlung: Kopfzone mit Verdikt + darunter aufklappbare Abschnitte.**

### Beiträge

**@researcher:** Progressive Disclosure senkt die kognitive Last.

## Dissens-Protokoll

Kein offener Dissens.
`;

describe("parseDocOutline", () => {
  it("keeps the heading and does not drop the preamble, but shows it separately", () => {
    // The quote is an instruction to the lead agent, not text for the
    // reader. It used to sit at the very top of the panel and pushed the actual
    // answer below the fold (operator finding 22.08.2026). It disappears
    // from the flow — but is not lost.
    const o = parseDocOutline(REAL_DOCUMENT);
    expect(o.title).toBe("Kürze-Probe: Ergebnis-Dokument im Handy-Panel");
    expect(o.note).toContain("Lead-Agent");
    expect(o.sections.some((s) => s.body.includes("Lebendes Ergebnis-Dokument"))).toBe(false);
  });

  it("takes the verdict from the first section that is not the goal", () => {
    const o = parseDocOutline(REAL_DOCUMENT);
    expect(o.lead).toContain("Kopfzone mit Verdikt");
    expect(o.lead).not.toContain("**"); // cleaned for the eye, not raw
  });

  it("puts the goal at the end — the reader typed it themselves", () => {
    const o = parseDocOutline(REAL_DOCUMENT);
    expect(o.sections.map((s) => s.title)).toEqual([
      "Stand nach Runde 1",
      "Dissens-Protokoll",
      "Ziel",
    ]);
    expect(o.sections.find((s) => s.title === "Ziel")?.isGoal).toBe(true);
  });

  it("gives each section a preview line without markdown characters", () => {
    const o = parseDocOutline(REAL_DOCUMENT);
    const stand = o.sections.find((s) => s.title === "Stand nach Runde 1")!;
    expect(stand.preview).toContain("Empfehlung: Kopfzone mit Verdikt");
    expect(stand.preview).not.toContain("**");
  });

  it("keeps subsections inside the section instead of turning them into entries", () => {
    // `###` belongs to the content of its `##`. Pulled up, a
    // section would fall apart into fragments that say nothing on their own.
    const o = parseDocOutline(REAL_DOCUMENT);
    const stand = o.sections.find((s) => s.title === "Stand nach Runde 1")!;
    expect(stand.body).toContain("### Beiträge");
    expect(o.sections.some((s) => s.title === "Beiträge")).toBe(false);
  });

  it("treats hashes in code blocks as code, not as headings", () => {
    // Otherwise a shell comment cuts the document at a place
    // where there is no heading at all.
    const o = parseDocOutline(
      "# T\n\n## Eins\n\n```bash\n## kein Abschnitt\necho hi\n```\n\nText.\n",
    );
    expect(o.sections.map((s) => s.title)).toEqual(["Eins"]);
    expect(o.sections[0].body).toContain("## kein Abschnitt");
  });

  it("reports an empty document as empty instead of building an empty frame", () => {
    expect(parseDocOutline("").empty).toBe(true);
    expect(parseDocOutline("   \n\n").empty).toBe(true);
  });

  it("works without headings — then the whole text is one section", () => {
    const o = parseDocOutline("Nur ein Absatz ohne jede Struktur.");
    expect(o.empty).toBe(false);
    expect(o.sections).toHaveLength(1);
    expect(o.sections[0].body).toContain("Nur ein Absatz");
  });
});
