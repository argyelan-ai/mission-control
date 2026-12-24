/**
 * A permission the agent asks for: what both chat views say of it. Its words
 * are the app's, by what a choice does (`kind`, `lasts`), never by its name,
 * which is the agent's own and always in its language.
 */
import { exact, isVisible } from "@/lib/chatCore/steps";

export interface PermissionChoice {
  id: string;
  name: string;
  kind?: string | null;
  /** It counts for more than this one time, whatever its name says. */
  lasts?: boolean;
  /** Of one that lasts: every use of this tool, until the chat's program ends. */
  covers?: { tool?: string | null; until?: string | null } | null;
}

export type Verb = "allow" | "allowLasting" | "reject" | "rejectLasting";

/** Beyond this one time. In doubt it does. */
export const isLasting = (c: Pick<PermissionChoice, "kind" | "lasts">): boolean => c.lasts === true || !!c.kind?.endsWith("_always");

const KINDS = { allow_once: "allow", allow_always: "allow", reject_once: "reject", reject_always: "reject" } as const;

/** What a choice does. Null: of a kind this version does not know. Such a one
 *  is not offered: its name is the agent's word, and can say the opposite. */
export function verbOf(c: Pick<PermissionChoice, "kind" | "lasts">): Verb | null {
  const base = c.kind && Object.hasOwn(KINDS, c.kind) ? KINDS[c.kind as keyof typeof KINDS] : null;
  return base && (isLasting(c) ? `${base}Lasting` : base);
}

/** For how much a lasting one counts is known: which tool, and until when. */
const isKnownReach = (c: PermissionChoice): boolean => !!c.covers?.tool && c.covers.until === "session";

/** What may be pressed. A yes only to what is known in full; and never a choice
 *  nobody can say the effect of, or that has no name at all. */
export const offeredOf = (all: PermissionChoice[], mayAllow: boolean): PermissionChoice[] =>
  all.filter((c) => {
    const verb = verbOf(c);
    return !!verb && isVisible(c.name) && (mayAllow || verb.startsWith("reject"));
  });

/** The agent's own name of a choice is needed beside the app's words: they do
 *  not say for how much it counts, or two would read the same. */
export const needsName = (c: PermissionChoice, all: PermissionChoice[]): boolean =>
  (isLasting(c) && !isKnownReach(c)) || all.filter((x) => verbOf(x) === verbOf(c)).length > 1;

export interface Asked {
  /** Said by the agent, when it says more than what follows. */
  title: string | null;
  /** Its explanation, beside a title that says something else. */
  message: string | null;
  /** The whole command. */
  command: string | null;
  /** Everything else the step was given. */
  rest: [name: string, value: string][];
}

/** Parts of an input that most tools call the same: the app has a word for them.
 *  Any other keeps the agent's. */
const FIELDS = { path: "path", file_path: "path", content: "content", cwd: "folder", url: "url", pattern: "pattern", query: "query", timeout: "timeout", code: "code" } as const;
export const fieldWord = (name: string) => (Object.hasOwn(FIELDS, name) ? FIELDS[name as keyof typeof FIELDS] : null);

const words = (v: unknown): string => exact(typeof v === "string" ? v : (JSON.stringify(v, null, 2) ?? ""));

/** What is to be allowed, all of it. The title alone can be cut, so it stands
 *  for nothing the agent also gave in full. */
export function askedFor(title: string | null | undefined, input: Record<string, unknown> | null | undefined, message?: string | null): Asked {
  const given = Object.entries(input ?? {}).filter(([, v]) => v !== null && v !== undefined && v !== "");
  const command = given.find(([k, v]) => (k === "command" || k === "cmd") && typeof v === "string") as [string, string] | undefined;
  const said = title?.trim() ?? "";
  const more = message?.trim() ?? "";
  const repeats = (line: string) => !!command && command[1].trim().startsWith(line.replace(/^\$ /, ""));
  return {
    title: said && !repeats(said) ? exact(said) : null,
    message: more && more !== said && !repeats(more) ? exact(more) : null,
    command: command ? exact(command[1]) : null,
    rest: given.filter((x) => x !== command).map(([k, v]) => [exact(k), words(v)]),
  };
}

/** Something a person could read, at any depth. */
const says = (v: unknown): boolean => (typeof v === "string" ? v.trim() !== "" : typeof v === "object" && v !== null ? Object.values(v).some(says) : typeof v === "number" || typeof v === "boolean");

/** What it does stands in one of these, if the tool has one. Then that one has to
 *  say something: a folder beside an empty command is not what is allowed. */
const ACTING = ["command", "cmd", "code", "path"];
const acts = (input: Record<string, unknown> | null | undefined): unknown => {
  const key = ACTING.find((k) => input?.[k] !== undefined && input[k] !== null);
  return key ? input![key] : input;
};

/** Only what is known in full can be allowed. Without `input`, or with one that
 *  says nothing, there is the title alone, and that can be cut without a sign.
 *  `cut` or `replaced` beside it: something of it is missing, and it is not asked what. */
export const isWhole = (asked: { input?: Record<string, unknown> | null; cut?: unknown; replaced?: unknown; inputCut?: unknown }): boolean =>
  says(asked.input) && says(acts(asked.input)) && !asked.cut && !asked.replaced && !asked.inputCut;

/** Tools that run commands. By the tool, not by what its input is called: a
 *  database has a `command` too. */
const RUNS_COMMANDS = new Set(["bash"]);

/** How much a choice that lasts covers: never only what stands in the card. */
export function reachOf(c: PermissionChoice): { words: "lasts" | "allCommands" | "allUses" | "noCommands" | "noUses"; tool: string } {
  const verb = verbOf(c);
  const tool = c.covers?.tool ? exact(c.covers.tool) : "";
  if (!verb || !isKnownReach(c)) return { words: "lasts", tool };
  const commands = RUNS_COMMANDS.has(tool.toLowerCase());
  return { words: verb === "allowLasting" ? (commands ? "allCommands" : "allUses") : commands ? "noCommands" : "noUses", tool };
}

/** Why nobody's yes came. An unknown reason still says that nothing was allowed. */
const WHY = { turn_ended: "ended", timeout: "timeout", stopped: "stopped", restarted: "gone", process_exit: "gone", agent_gone: "gone" } as const;
export const whyNot = (reason: string | null | undefined) => (Object.hasOwn(WHY, reason ?? "") ? WHY[reason as keyof typeof WHY] : "other");
