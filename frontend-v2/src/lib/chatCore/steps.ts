/**
 * One entry of a turn as a step of the chain. Says only what the entry says:
 * no number that was not reported, no green without a reported success.
 */
import type { ElicitationResultEvent, MessageEvent, ToolDiff, ToolImage, HelperSpawn } from "@/lib/chatTypes";
import { splitToolTitle, type ToolVerb } from "@/components/chat/toolTitle";
import type { ChatEntry, ChatToolEvent, ElicitationEvent } from "./types";

export type StepKind = "think" | "say" | "read" | "search" | "edit" | "command" | "web" | "agent" | "ask" | "note" | "tool";

/** `open`: no end was reported although the turn is over. */
export type StepStatus = "running" | "done" | "error" | "waiting" | "open";

/** Something that is neither the operator's, nor the agent's words or tools:
 *  shown as one quiet line, never dropped, also when its kind is new here. */
export type Note = MessageEvent | { kind: "command"; command: string; result?: string | null } | { kind: "unknown"; name: string };

export interface Step {
  key: string;
  ts: string | null;
  kind: StepKind;
  status: StepStatus;
  /** Thinking or an answer between two steps. */
  text?: string;
  /** The text is still growing. */
  growing?: boolean;
  /** Verb known by the title's shape; else `lead` is the tool's own name. */
  verb?: ToolVerb;
  lead?: string;
  object?: string;
  endedAt?: string | null;
  exitCode?: number | null;
  matches?: { count: number; files?: number | null } | null;
  stats?: { additions: number; deletions: number } | null;
  tests?: { passed: number; total: number } | null;
  diffs?: ToolDiff[];
  output?: string | null;
  locations?: string[];
  images?: ToolImage[];
  helpers?: HelperSpawn[];
  answer?: ElicitationResultEvent | null;
  note?: Note;
}

const KIND_BY_VERB: Record<ToolVerb, StepKind> = {
  read: "read",
  write: "edit",
  edit: "edit",
  command: "command",
  search: "search",
  web: "web",
  fetch: "web",
  agent: "agent",
};

function toolStatus(ev: ChatToolEvent, works: boolean): StepStatus {
  if (ev.status === "error") return "error";
  // The journal says "running"; today's record leaves the result empty. The
  // last state counts, final is at the latest the end of the turn (§6.1).
  if (ev.status === "running" || ev.result === null) return works ? "running" : "open";
  return "done";
}

/** Test totals from the runner's own summary line; `null` unless the line is
 *  unmistakable and every test passed. */
export function testSummary(output: string | null | undefined): { passed: number; total: number } | null {
  if (!output) return null;
  // eslint-disable-next-line no-control-regex
  const text = output.replace(/\u001b\[[0-9;]*m/g, "");
  const vitest = [...text.matchAll(/^\s*Tests\s+(\d+) passed \((\d+)\)\s*$/gm)];
  if (vitest.length === 1 && vitest[0][1] === vitest[0][2]) return { passed: +vitest[0][1], total: +vitest[0][2] };
  const pytest = [...text.matchAll(/^(?:=+ )?(\d+) passed(?:, \d+ warnings?)? in [\d.]+s\b.*$/gm)];
  if (pytest.length === 1) return { passed: +pytest[0][1], total: +pytest[0][1] };
  return null;
}

/** `works`: its turn runs, or the server says this very step works on. */
export function toolStep(entry: ChatEntry, ev: ChatToolEvent, works: boolean, live?: string): Step {
  const { verb, lead, object } = splitToolTitle(ev.name, ev.title);
  const status = toolStatus(ev, works);
  const helpers = ev.helpers ?? undefined;
  const kind = verb ? KIND_BY_VERB[verb] : helpers?.length ? "agent" : "tool";
  return {
    key: entry.id,
    ts: entry.ts,
    kind,
    status,
    verb: verb ?? undefined,
    lead,
    object,
    endedAt: ev.endedAt ?? null,
    exitCode: ev.exitCode ?? null,
    matches: ev.matches ?? null,
    stats: ev.stats,
    tests: kind === "command" && status === "done" ? testSummary(ev.result) : null,
    diffs: ev.diffs ?? undefined,
    output: status === "running" ? (live ?? ev.result) : ev.result,
    locations: ev.locations ?? undefined,
    images: ev.images ?? undefined,
    helpers,
  };
}

export function questionStep(entry: ChatEntry, ev: ElicitationEvent, answer: ElicitationResultEvent | null, turnRuns: boolean): Step {
  return {
    key: entry.id,
    ts: entry.ts,
    kind: "ask",
    status: answer ? "done" : turnRuns ? "waiting" : "open",
    text: ev.message,
    answer,
  };
}
