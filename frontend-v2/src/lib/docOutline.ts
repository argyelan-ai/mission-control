/**
 * Gliederung eines Gruppen-Ergebnisdokuments (ADR-075).
 *
 * Until 22.08.2026 the panel showed the raw markdown flow. At the very top was
 * the preamble quote (an instruction to the lead agent that is none of the
 * reader's business), then the goal the operator typed themselves —
 * and the actual answer only in third place, two screens deep on a phone.
 * Operator finding: "very clear … it should really be
 * clearer."
 *
 * So nothing is rendered here, first things are SORTED: verdict to the
 * top, sections as collapsible entries, goal at the end. Deliberately a
 * pure function without React — so the sorting is testable without mounting a
 * component.
 *
 * No markdown parser: we need the outline, not the syntax tree.
 * The only subtlety that really matters is code blocks — a hash sign in
 * a shell example is not a heading.
 */

export interface DocSection {
  /** Stable across reloads (title + position) — usable as a React key
   *  and as a marker of which entry is open. */
  id: string;
  title: string;
  /** Raw markdown body WITHOUT its own heading; `###` stays in. */
  body: string;
  /** Erste Inhaltszeile, von Markdown-Zeichen befreit. */
  preview: string;
  isGoal: boolean;
}

export interface DocOutline {
  title: string | null;
  /** The preamble quote. Not shown in the flow, but not
   *  thrown away either — whoever wants to see it can fetch it. */
  note: string | null;
  /** The answer in one sentence: first paragraph of the first section that
   *  is not the goal. `null` if there is none yet. */
  lead: string | null;
  sections: DocSection[];
  empty: boolean;
}

const GOAL_TITLE = /^(ziel|goal|auftrag|objective)\b/i;

/** Strip markdown markup for a one-line preview. Deliberately
 *  rough: the result is text for skimming, not a rendering. Also for the
 *  goal preview of the loop card. */
export function stripMarkdown(raw: string): string {
  return raw
    .replace(/```[\s\S]*?```/g, " ")
    .replace(/!\[[^\]]*\]\([^)]*\)/g, " ")
    .replace(/\[([^\]]+)\]\([^)]*\)/g, "$1")
    .replace(/^\s{0,3}>\s?/gm, "")
    .replace(/^\s{0,3}#{1,6}\s*/gm, "")
    .replace(/^\s{0,3}[-*+]\s+/gm, "")
    .replace(/(\*\*|__|\*|_|`)/g, "")
    .replace(/\s+/g, " ")
    .trim();
}

/** First contiguous paragraph of a body, cleaned up. */
function firstParagraph(body: string): string {
  const lines = body.split("\n");
  const out: string[] = [];
  let fence = false;
  for (const line of lines) {
    if (/^\s{0,3}```/.test(line)) fence = !fence;
    const empty = !line.trim();
    if (!fence && empty) {
      if (out.length) break;
      continue;
    }
    // Subheadings are not a paragraph — they announce one.
    if (!fence && /^\s{0,3}#{1,6}\s/.test(line)) {
      if (out.length) break;
      continue;
    }
    out.push(line);
  }
  return stripMarkdown(out.join(" "));
}

export function parseDocOutline(markdown: string): DocOutline {
  const text = markdown ?? "";
  if (!text.trim()) {
    return { title: null, note: null, lead: null, sections: [], empty: true };
  }

  const lines = text.split("\n");
  let title: string | null = null;
  const noteLines: string[] = [];
  const raw: { title: string; body: string[] }[] = [];
  let current: { title: string; body: string[] } | null = null;
  let fence = false;
  // The preamble only applies as long as no section has begun yet and no
  // normal text has come yet — a quote in the middle of the document is content.
  let inLeadingNote = false;

  for (const line of lines) {
    if (/^\s{0,3}```/.test(line)) fence = !fence;

    if (!fence) {
      const h1 = /^\s{0,3}#\s+(.*)$/.exec(line);
      if (h1 && title === null && current === null) {
        title = h1[1].trim();
        continue;
      }
      const h2 = /^\s{0,3}##\s+(.*)$/.exec(line);
      if (h2) {
        inLeadingNote = false;
        current = { title: h2[1].trim(), body: [] };
        raw.push(current);
        continue;
      }
      if (current === null) {
        const quote = /^\s{0,3}>\s?(.*)$/.exec(line);
        if (quote && (noteLines.length === 0 || inLeadingNote)) {
          inLeadingNote = true;
          noteLines.push(quote[1]);
          continue;
        }
        if (!line.trim()) continue;
        inLeadingNote = false;
      }
    }

    if (current === null) {
      // Text before the first `##` that is not a preamble: a document entirely
      // without an outline must not disappear.
      current = { title: "", body: [] };
      raw.push(current);
    }
    current.body.push(line);
  }

  const sections: DocSection[] = raw
    .map((s, i) => {
      const body = s.body.join("\n").trim();
      return {
        id: `${i}-${s.title || "text"}`,
        title: s.title,
        body,
        preview: firstParagraph(body),
        isGoal: GOAL_TITLE.test(s.title),
      };
    })
    .filter((s) => s.title !== "" || s.body !== "");

  // Goal to the end: the operator formulated it themselves and does not read it
  // again when looking at the status. Within the two groups
  // the document order is preserved.
  const ordered = [...sections.filter((s) => !s.isGoal), ...sections.filter((s) => s.isGoal)];

  const leadSection = ordered.find((s) => !s.isGoal && s.preview);
  return {
    title,
    note: noteLines.length ? stripMarkdown(noteLines.join(" ")) : null,
    lead: leadSection ? leadSection.preview : null,
    sections: ordered,
    empty: false,
  };
}
