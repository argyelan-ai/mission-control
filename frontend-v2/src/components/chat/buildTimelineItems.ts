/**
 * Timeline-Gruppierung — aus ChatView.tsx ausgezogen (PR #595 Nacharbeit).
 *
 * Warum ein eigenes Modul: ChatView rief `buildTimelineItems` bei jedem
 * Render auf (vor dem useMemo-Fix bei jedem Preview-Tick, alle 0.3 s). Als
 * Funktion innerhalb der Komponenten-Datei gab es keine Naht, an der ein
 * Test ansetzen konnte, um die Aufrufe zu zaehlen — der alte Probe-Test
 * bildete das Muster nur nach, statt den echten Code zu pruefen. Als
 * eigenes Modul kann ein Test die echte Funktion via Modul-Spy zaehlen,
 * waehrend ChatView rendert (siehe buildTimelineItems.seam-Abschnitt in
 * ChatView.test.tsx). Reines Umhaengen: gleiche Ein- und Ausgaben.
 */
import { isHelperSpawn } from "./helpers";
import type { ActivityEvent } from "./ToolGroup";
import type { ThinkingEvent, TimelineChatEvent, ToolEvent } from "@/lib/chatTypes";
import { parseSendCall, type SendCall } from "@/lib/comms";

function isSidechain(ev: TimelineChatEvent): boolean {
  // CommandEvent carries no `sidechain` field (chatTypes.ts) — narrow safely
  // instead of assuming every union member has the property.
  return "sidechain" in ev && ev.sidechain === true;
}

function isActivity(ev: TimelineChatEvent): ev is ActivityEvent {
  return ev.kind === "tool" || ev.kind === "thinking";
}

export type TimelineItem =
  /** A message or command, or a run too short to be worth collapsing. */
  | { kind: "single"; event: TimelineChatEvent }
  /** A run of consecutive tool/thinking events → one ToolGroup chip.
   *  `endTs` = when the agent's own next step (its reply, a delegated job, a
   *  message to another session) began — the end of this work. `null` while
   *  the run is still the newest thing, or when the operator / another
   *  session spoke next (a pause before that would count as work). */
  | { kind: "activity"; events: ActivityEvent[]; endTs: string | null }
  /** A run of consecutive sidechain (subagent) events → one SubagentGroup. */
  | { kind: "sidechain"; events: TimelineChatEvent[] }
  /** Every helper (subagent) started in one working stretch → ONE quiet
   *  line ("4 helpers · 3 working"), standing where the first was started.
   *  A later spawn of the same stretch joins it instead of adding a card. */
  | { kind: "helpers"; events: ToolEvent[] }
  /** A message to another session (`mc send` / `mc_send`, ADR-100 2d) → a send card. */
  | { kind: "send"; event: ToolEvent; call: SendCall };

/** The agent's own next step — the only event whose time ends a work run. */
function closesWork(ev: TimelineChatEvent | null): ev is TimelineChatEvent {
  if (!ev) return false;
  if (ev.kind === "message") return ev.role === "assistant";
  return ev.kind === "tool";
}

/** Runs shorter than this render as plain rows: collapsing a single tool call
 *  behind "1 Befehl ausgeführt" would hide its title (the useful part) and
 *  cost a tap to get it back. Two or more is where the wall starts. */
export const ACTIVITY_GROUP_MIN_SIZE = 2;

function thoughtStartMs(ev: ThinkingEvent): number | null {
  const end = Date.parse(ev.ts);
  if (Number.isNaN(end)) return null;
  return end - (typeof ev.durationMs === "number" ? ev.durationMs : 0);
}

/** Two or more stored rows of ONE thought → one thinking event: the first
 *  row's id and time, the words joined, the duration from the thought's start
 *  to its last row (each row's `ts` is when that piece ended). */
/** Merged thought per first row, reused while the run holds the very same
 *  rows: `mergeTimeline` keeps unchanged items by identity, so a fresh object
 *  per render would re-render every merged thought on each preview tick. */
const joinedByFirst = new WeakMap<ThinkingEvent, { run: ThinkingEvent[]; merged: ThinkingEvent }>();

function joinThought(run: ThinkingEvent[]): ThinkingEvent {
  const hit = joinedByFirst.get(run[0]);
  if (hit && hit.run.length === run.length && hit.run.every((ev, i) => ev === run[i])) {
    return hit.merged;
  }
  const merged = buildJoinedThought(run);
  joinedByFirst.set(run[0], { run: [...run], merged });
  return merged;
}

function buildJoinedThought(run: ThinkingEvent[]): ThinkingEvent {
  const first = run[0];
  const last = run[run.length - 1];
  const merged: ThinkingEvent = { ...first, text: run.map((ev) => ev.text).join("") };
  const start = thoughtStartMs(first);
  const end = Date.parse(last.ts);
  if (run.some((ev) => typeof ev.durationMs === "number") && start !== null && !Number.isNaN(end)) {
    merged.durationMs = Math.max(0, end - start);
  } else {
    delete merged.durationMs;
  }
  return merged;
}

/**
 * Consecutive thinking events of one thread are ONE thought. The omp bridge
 * once ended a thought at every progress note of a running background tool
 * and stored one row per word (operator finding 28.11.2026; fixed in the
 * bridge) — rows already stored that way read as one thought here. Anything
 * between two thinking rows (a reply, a tool call, a message) keeps them
 * apart; a subagent's thought never joins the main thread's. Returns the
 * same array when nothing merges.
 */
export function mergeAdjacentThinking(events: TimelineChatEvent[]): TimelineChatEvent[] {
  let out: TimelineChatEvent[] | null = null;
  let run: ThinkingEvent[] = [];
  const flush = (upTo: number) => {
    if (run.length > 1) {
      out ??= events.slice(0, upTo - run.length);
      out.push(joinThought(run));
    } else if (out && run.length === 1) {
      out.push(run[0]);
    }
    run = [];
  };
  events.forEach((ev, i) => {
    if (ev.kind === "thinking") {
      if (run.length > 0 && isSidechain(run[0]) !== isSidechain(ev)) flush(i);
      run.push(ev);
      return;
    }
    flush(i);
    out?.push(ev);
  });
  flush(events.length);
  return out ?? events;
}

/**
 * Turns the flat event list into the timeline's render items.
 *
 * Two independent runs are accumulated: sidechain events (subagent turns,
 * unchanged behavior) and top-level tool/thinking events (the new activity
 * groups). Any other event — an assistant text message, a user message, a
 * slash command — closes both runs, which is exactly the group boundary the
 * reference contract asks for: a group covers one working stretch between two
 * things a human said or read.
 */
export function buildTimelineItems(input: TimelineChatEvent[]): TimelineItem[] {
  const events = mergeAdjacentThinking(input);
  const out: TimelineItem[] = [];
  let sidechainRun: TimelineChatEvent[] = [];
  let activityRun: ActivityEvent[] = [];

  function flushSidechain() {
    if (sidechainRun.length > 0) {
      out.push({ kind: "sidechain", events: sidechainRun });
      sidechainRun = [];
    }
  }

  function flushActivity(closer: TimelineChatEvent | null = null) {
    if (activityRun.length === 0) return;
    if (activityRun.length >= ACTIVITY_GROUP_MIN_SIZE) {
      out.push({ kind: "activity", events: activityRun, endTs: closesWork(closer) ? closer.ts : null });
    } else {
      for (const ev of activityRun) out.push({ kind: "single", event: ev });
    }
    activityRun = [];
  }

  /* The helpers line of the stretch that is still open. A message of the
     operator or a reply of the agent ends the stretch; a helper's own report
     (teammate message) or a tool call between two spawns does not. */
  let openHelpers: ToolEvent[] | null = null;

  const spawns = events.filter(isHelperSpawn);
  const absorbiert = new Set(spawns.map((ev) => ev.toolUseId).filter(Boolean) as string[]);
  /* A report can also name only the helper itself (omp jobs; Claude reports
     without a tool id) — it belongs to the line all the same. */
  const helperIds = new Set(
    spawns.flatMap((ev) => (ev.helpers ?? []).map((h) => h.id)).filter(Boolean) as string[],
  );

  for (const ev of events) {
    if (
      ev.kind === "notification" &&
      ((ev.toolUseId && absorbiert.has(ev.toolUseId)) || (ev.taskId && helperIds.has(ev.taskId)))
    ) {
      /* Gehoert zu einer Karte — dort wird sie gezeigt. Zweimal dasselbe
         nebeneinander war genau das Rauschen, das hier weg soll. */
      continue;
    }
    if (isSidechain(ev)) {
      flushActivity();
      sidechainRun.push(ev);
      continue;
    }
    flushSidechain();
    // Before isHelperSpawn: its type guard narrows every tool out of `ev`.
    const send = ev.kind === "tool" ? parseSendCall(ev) : null;
    if (send && ev.kind === "tool") {
      /* Like a delegated job: talking to another session is something the
         operator wants to see, not "+1 tool" inside a collapsed group. */
      flushActivity(ev);
      openHelpers = null;
      out.push({ kind: "send", event: ev, call: send });
      continue;
    }
    if (isHelperSpawn(ev)) {
      /* Muss VOR der Aktivitaets-Sammlung stehen: sonst verschwindet der
         Auftrag als anonymes "+1 Tool" in einer Werkzeug-Gruppe, weil er in
         der Praxis fast immer neben Bash/Read steht. */
      flushActivity(ev);
      if (openHelpers) {
        openHelpers.push(ev);
      } else {
        openHelpers = [ev];
        out.push({ kind: "helpers", events: openHelpers });
      }
      continue;
    }
    if (isActivity(ev)) {
      activityRun.push(ev);
      continue;
    }
    flushActivity(ev);
    if (ev.kind === "command" || (ev.kind === "message" && ev.role !== "teammate")) openHelpers = null;
    out.push({ kind: "single", event: ev });
  }

  flushActivity();
  flushSidechain();
  return out;
}
