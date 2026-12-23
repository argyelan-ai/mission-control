/**
 * A tool row's title split into a verb and its object (chat elements
 * redesign 01.12.2026): "Read foo.py" → verb "read" + object "foo.py", so
 * the row can say the verb in the UI language (bold) and the object muted.
 *
 * The backend builds the titles (transcript_chat.build_tool_title for
 * Claude Code, omp_chat.build_tool_title for omp/ACP): "Read y.py",
 * "Write y.py", "Edit y.py", "$ cmd", `Search "x"`, `Web "q"`, "Fetch host",
 * "Agent: desc", "read: intent", or the bare tool name. Matching is on the
 * TITLE's shape, never on a harness name; anything unknown keeps its own
 * text as the verb (nothing is swallowed).
 */
export type ToolVerb = "read" | "write" | "edit" | "command" | "search" | "web" | "fetch" | "agent";

const PATTERNS: [RegExp, ToolVerb][] = [
  [/^Read(?::\s*|\s+)([\s\S]*)$/i, "read"],
  [/^Write(?::\s*|\s+)([\s\S]*)$/i, "write"],
  [/^Edit(?::\s*|\s+)([\s\S]*)$/i, "edit"],
  [/^\$\s?([\s\S]*)$/, "command"],
  [/^Search(?::\s*|\s+)([\s\S]*)$/i, "search"],
  [/^Web\s+([\s\S]*)$/, "web"],
  [/^Fetch\s+([\s\S]*)$/, "fetch"],
  [/^Agent:\s*([\s\S]*)$/, "agent"],
];

export interface ToolTitleParts {
  /** A known verb (translated by the caller), or null. */
  verb: ToolVerb | null;
  /** The raw lead word when no verb is known (the tool's own name). */
  lead: string;
  /** What the verb acts on; "" when there is nothing. */
  object: string;
}

export function splitToolTitle(name: string, title: string): ToolTitleParts {
  const text = (title ?? "").trim();
  for (const [re, verb] of PATTERNS) {
    const m = re.exec(text);
    if (m) return { verb, lead: "", object: m[1].trim() };
  }
  // "name: intent" / "name rest" — the tool's own name leads.
  if (name && text.startsWith(name)) {
    const rest = text.slice(name.length).replace(/^:?\s*/, "");
    return { verb: null, lead: name, object: rest };
  }
  return { verb: null, lead: text || name, object: "" };
}
