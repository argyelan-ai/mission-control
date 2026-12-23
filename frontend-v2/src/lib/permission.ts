/**
 * A permission the agent asks for: what both chat views say of it. Its words
 * are the app's, by what a choice does (`kind`, `lasts`), never by its name,
 * which is the agent's own and always in its language.
 */
import { exact } from "@/lib/chatCore/steps";

export interface PermissionChoice {
  id: string;
  name: string;
  kind?: string | null;
  /** It counts for more than this one time, whatever its name says. */
  lasts?: boolean;
  /** Of one that lasts: every use of this tool, until the chat's program ends. */
  covers?: { tool?: string | null } | null;
}

export type Verb = "allow" | "allowLasting" | "reject" | "rejectLasting";

/** Beyond this one time. In doubt it does. */
export const isLasting = (c: Pick<PermissionChoice, "kind" | "lasts">): boolean => c.lasts === true || !!c.kind?.endsWith("_always");

/** What a choice does. Null: of a kind this version does not know. */
export function verbOf(c: Pick<PermissionChoice, "kind" | "lasts">): Verb | null {
  const base = c.kind?.startsWith("allow_") ? "allow" : c.kind?.startsWith("reject_") ? "reject" : null;
  return base && (isLasting(c) ? `${base}Lasting` : base);
}

/** The agent's own name of a choice is needed beside the app's words: they say
 *  not enough (unknown kind, or for how much it counts), or two would read the same. */
export const needsName = (c: PermissionChoice, all: PermissionChoice[]): boolean =>
  verbOf(c) === null || (isLasting(c) && !c.covers?.tool) || all.filter((x) => verbOf(x) === verbOf(c)).length > 1;

export interface Asked {
  /** Said by the agent, when it says more than what follows. */
  title: string | null;
  /** The whole command. */
  command: string | null;
  /** Everything else the step was given. */
  rest: [name: string, value: string][];
}

const words = (v: unknown): string => exact(typeof v === "string" ? v : (JSON.stringify(v, null, 2) ?? ""));

/** What is to be allowed, all of it. The title alone can be cut, so it stands
 *  for nothing the agent also gave in full. */
export function askedFor(title: string | null | undefined, input: Record<string, unknown> | null | undefined): Asked {
  const given = Object.entries(input ?? {}).filter(([, v]) => v !== null && v !== undefined && v !== "");
  const command = given.find(([k, v]) => (k === "command" || k === "cmd") && typeof v === "string") as [string, string] | undefined;
  const said = title?.trim() ?? "";
  const repeats = !!command && command[1].trim().startsWith(said.replace(/^\$ /, ""));
  return {
    title: said && !repeats ? exact(said) : null,
    command: command ? exact(command[1]) : null,
    rest: given.filter((x) => x !== command).map(([k, v]) => [exact(k), words(v)]),
  };
}

/** Something a person could read, at any depth. */
const says = (v: unknown): boolean => (typeof v === "string" ? v.trim() !== "" : typeof v === "object" && v !== null ? Object.values(v).some(says) : typeof v === "number" || typeof v === "boolean");

/** Only what is known in full can be allowed. Without `input`, or with one that
 *  says nothing, there is the title alone, and that can be cut without a sign.
 *  `cut` or `replaced` beside it: something of it is missing, and it is not asked what. */
export const isWhole = (asked: { input?: Record<string, unknown> | null; cut?: unknown; replaced?: unknown; inputCut?: unknown }): boolean =>
  says(asked.input) && !asked.cut && !asked.replaced && !asked.inputCut;

/** How much a choice that lasts covers: never only what stands in the card. */
export function reachOf(c: PermissionChoice, input: Record<string, unknown> | null | undefined): { words: "lasts" | "allCommands" | "allUses" | "noCommands" | "noUses"; tool: string } {
  const verb = verbOf(c);
  const tool = c.covers?.tool ? exact(c.covers.tool) : "";
  if (!tool || !verb) return { words: "lasts", tool };
  const commands = typeof input?.command === "string" || typeof input?.cmd === "string";
  return { words: verb === "allowLasting" ? (commands ? "allCommands" : "allUses") : commands ? "noCommands" : "noUses", tool };
}

/** Why nobody's yes came. An unknown reason still says that nothing was allowed. */
const WHY = { turn_ended: "ended", timeout: "timeout", stopped: "stopped", restarted: "gone", process_exit: "gone", agent_gone: "gone" } as const;
export const whyNot = (reason: string | null | undefined) => (Object.hasOwn(WHY, reason ?? "") ? WHY[reason as keyof typeof WHY] : "other");
