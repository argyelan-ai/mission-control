/**
 * One entry of a turn as a step of the chain. Says only what the entry says:
 * no number that was not reported, no green without a reported success.
 */
import { splitToolTitle } from "@/lib/toolTitle";
import { joined, lineDiff, type LineDiff } from "./lineDiff";
import type { FileDiff, Helper, NoteEvent, OtherEvent, RequestEvent, ToolEvent, ToolKind, CompactionEvent, GapEvent, MessageEvent } from "./types";

export type StepKind = "think" | "say" | "read" | "search" | "edit" | "command" | "web" | "agent" | "ask" | "note" | "tool";

/** `unfinished`: the turn is over and no end of the step was reported. */
export type StepStatus = "running" | "done" | "failed" | "stopped" | "unfinished" | "waiting";

/** Something that is neither the operator's, nor the agent's words or tools:
 *  one quiet line, never dropped, also when its kind is new here. */
export type Note = NoteEvent | OtherEvent | CompactionEvent | GapEvent | MessageEvent;

/** `silent`: said to be running by its step, but the state does not say so. */
export type HelperView = Omit<Helper, "status"> & { status: Helper["status"] | "silent" };

export interface Step {
  key: string;
  kind: StepKind;
  status: StepStatus;
  began: string | null;
  ended?: string | null;
  /** Thinking, an answer between two steps, a question. */
  text?: string;
  /** The text is still being written. */
  growing?: boolean;
  /** The sort of a tool step; `other` is called by its own `name`. */
  verb?: ToolKind;
  name?: string;
  object?: string;
  /** The whole path, where `object` is only the file's name. */
  path?: string;
  /** The last content of this step could not be recorded. */
  lost?: boolean;
  exitCode?: number | null;
  found?: ToolEvent["found"];
  diffs?: FileDiff[];
  output?: string | null;
  images?: number;
  helpers?: HelperView[];
  /** It does not run yet: so many characters of what it is to do are written. */
  writing?: number;
  request?: RequestEvent;
  note?: Note;
}

/** The sort of a tool, as a kind of the chain (one list; the chat list reads it too). */
export const STEP_KIND: Record<ToolKind, StepKind> = { read: "read", edit: "edit", delete: "edit", move: "edit", search: "search", execute: "command", think: "tool", fetch: "web", other: "tool" };

/** Characters that turn the direction of the text around them, or cannot be
 *  seen at all. In a name or a command they make it look like another one, so
 *  they are shown, not obeyed. */
const HIDDEN = /[\u00ad\u061c\u200b\u200e\u200f\u202a-\u202e\u2060\u2066-\u2069\ufeff]/g;
/** In running text the light marks of right-to-left languages have their place;
 *  what turns whole stretches around has none. */
const TURNING = /[\u202a-\u202e\u2066-\u2069]/g;
const written = (c: string) => `⟨U+${c.codePointAt(0)!.toString(16).toUpperCase().padStart(4, "0")}⟩`;
export const plain = (s: string): string => s.replace(HIDDEN, written);
/** What takes a text or emoji selector (U+FE0E, U+FE0F): fixed ranges, the same as the
 *  server's and as `selector_bases` in docs/specs/hidden-signs.json. Not
 *  `\p{Extended_Pictographic}`: that follows the browser's Unicode version. */
const SELECTOR_BASES =
  "\\u0023\\u002a\\u0030-\\u0039\\u00a9\\u00ae\\u203c\\u2049\\u2122\\u2139\\u2194-\\u2199\\u21a9-\\u21aa\\u231a-\\u231b\\u2328\\u23cf\\u23e9-\\u23f3\\u23f8-\\u23fa\\u24c2\\u25aa-\\u25ab\\u25b6\\u25c0\\u25fb-\\u25fe\\u2600-\\u27bf\\u2934-\\u2935\\u2b05-\\u2b07\\u2b1b-\\u2b1c\\u2b50\\u2b55\\u3030\\u303d\\u3297\\u3299\\u{1f000}-\\u{1faff}";
/** The same signs as the server writes out (`_HIDDEN` in chat_core/values.py),
 *  control signs too: for what a person decides about. */
const DECEPTIVE = new RegExp(
  "[\\x00-\\x08\\x0b-\\x1f\\x7f-\\x9f\\u061c\\u200b\\u200e\\u200f\\u2028-\\u202e\\u2060-\\u206f\\ufeff\\u00ad]" +
    // More that show nothing: the tag signs (whole sentences can be written in them), the
    // variation selectors and their supplement, the fillers that stand for a letter
    // and are none, the grapheme joiner, Mongolian and Khmer signs without a shape,
    // the braille blank, annotation anchors and musical formatting.
    "|[\\u{e0000}-\\u{e007f}\\u{e0100}-\\u{e01ef}\\u{1d173}-\\u{1d17a}\\u3164\\uffa0\\u115f\\u1160\\u17b4\\u17b5\\u034f\\u180b-\\u180f\\u2800\\ufff9-\\ufffc\\ufe00-\\ufe0d]" +
    // The two that make an emoji (or a text sign) stay, after what takes them.
    "|(?<![" +
      SELECTOR_BASES +
      "])[\\ufe0e\\ufe0f]",
  "gu",
);
export const exact = (s: string): string => s.replace(DECEPTIVE, written);
/** There is something in it a person can see. */
export const isVisible = (s: string | null | undefined): boolean => !!s?.replace(DECEPTIVE, "").trim();
export const plainProse = (s: string): string => s.replace(TURNING, written);

const fileName = (path: string) => path.split("/").pop() || path;
const text = (v: unknown): string => (typeof v === "string" ? v : "");

/** What the step acts on, for one line: the command, the file, the pattern. */
function objectOf(ev: ToolEvent, sort: ToolKind): string {
  const { object, lead } = splitToolTitle(ev.name ?? "", ev.title ?? "");
  const path = ev.locations?.[0] ?? text(ev.input?.path);
  switch (sort) {
    case "execute":
      return text(ev.input?.command) || object || lead;
    case "read":
      return text(ev.input?.path) || path || object || lead;
    case "edit":
    case "delete":
    case "move":
      return path ? fileName(path) : object || lead;
    case "search":
      return text(ev.input?.pattern) || text(ev.input?.query) || object || lead;
    case "fetch":
      return text(ev.input?.url) || object || lead;
    default:
      return object || (lead === ev.name ? "" : lead);
  }
}

/**
 * `turnRuns`: the turn of the step runs. After its end nothing of it looks
 * alive, whatever the entry says — except what the state names (`works`: this
 * step started a helper that still works).
 */
export function toolStep(key: string, ev: ToolEvent, turnRuns: boolean, works: boolean): Step {
  const sort = ev.tool_kind ?? "other";
  const helpers = ev.helpers?.map((h): HelperView => ({ ...h, id: h.id && plain(h.id), agent: h.agent && plain(h.agent), task: h.task && plain(h.task), status: h.status === "running" && !turnRuns && !works ? "silent" : h.status }));
  const over = ev.status === "running" ? "unfinished" : ev.status;
  return {
    key,
    kind: helpers?.length ? "agent" : STEP_KIND[sort] ?? "tool",
    status: works ? "running" : turnRuns ? ev.status : over,
    began: ev.began ?? ev.ts ?? null,
    ended: ev.ended_at,
    verb: sort,
    name: plain(ev.name ?? ""),
    object: plain(objectOf(ev, sort)),
    path: STEP_KIND[sort] === "edit" ? (ev.locations?.[0] ? plain(ev.locations[0]) : undefined) : undefined,
    lost: !!ev.replaced,
    exitCode: ev.exit_code,
    found: ev.found,
    diffs: ev.diffs?.map((d) => ({ ...d, path: d.path && plain(d.path), oldText: d.oldText && plain(d.oldText), newText: d.newText && plain(d.newText) })),
    output: ev.result && plain(ev.result),
    images: ev.images?.length,
    helpers,
    ...(ev.writing === undefined ? {} : { writing: ev.writing }),
  };
}

export function requestStep(key: string, ev: RequestEvent, turnRuns: boolean): Step {
  return {
    key,
    kind: "ask",
    status: ev.status !== "open" ? "done" : turnRuns ? "waiting" : "unfinished",
    began: ev.began ?? ev.ts ?? null,
    ended: ev.ended_at,
    // What was decided about reads afterwards as it did in the card.
    // Of a plan its name, not all of it.
    text: (ev.type === "permission" || ev.plan_approval ? exact : plain)((ev.plan_approval ? ev.plan_title || ev.message?.split("\n", 1)[0] : ev.message) || ev.title || ""),
    request: ev,
  };
}

/** How long a turn waited for the operator until `now`, in milliseconds. Two
 *  questions at once count once. */
export function waitedFor(steps: Step[], now: number): number {
  const spans = steps.flatMap((s) => {
    const from = s.kind === "ask" ? Date.parse(s.began ?? "") : NaN;
    const to = s.status === "waiting" ? now : Date.parse(s.ended ?? "");
    return to > from ? [[from, to]] : [];
  }).sort((a, b) => a[0] - b[0]);
  let [sum, end] = [0, -Infinity];
  for (const [from, to] of spans) {
    sum += Math.max(0, to - Math.max(from, end));
    end = Math.max(end, to);
  }
  return sum;
}

/** The change of a step as one, for its numbers and its detail. */
export const stepDiffs = (step: Step): LineDiff[] => (step.diffs ?? []).flatMap((d) => lineDiff(d) ?? []);

export interface FileChange {
  path: string;
  edits: FileDiff[];
}
/** The whole change of a file, `null` when the edits do not join up. */
export const wholeChange = (file: FileChange): LineDiff | null => {
  const one = joined(file.edits);
  return one ? lineDiff(one) : null;
};

/** Test totals from the runner's own summary line; `null` unless the line is
 *  unmistakable and every test passed. */
export function testSummary(output: string | null | undefined): { passed: number; total: number } | null {
  if (!output) return null;
  // eslint-disable-next-line no-control-regex
  const plain = output.replace(/\u001b\[[0-9;]*m/g, "");
  const vitest = [...plain.matchAll(/^\s*Tests\s+(\d+) passed \((\d+)\)\s*$/gm)];
  if (vitest.length === 1 && vitest[0][1] === vitest[0][2]) return { passed: +vitest[0][1], total: +vitest[0][2] };
  const pytest = [...plain.matchAll(/^(?:=+ )?(\d+) passed(?:, \d+ warnings?)? in [\d.]+s\b.*$/gm)];
  if (pytest.length === 1) return { passed: +pytest[0][1], total: +pytest[0][1] };
  return null;
}
