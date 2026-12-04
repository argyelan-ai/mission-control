/**
 * Which agent call in the history belongs to which subagent run?
 *
 * The call sits in the main stream (`tool` event, tool `Agent`), the
 * subagent's history in a separate file next to it. The two are connected
 * only through what the CLI writes into the RESULT of the call:
 *
 *     agent_id: cc-transcript-research@session-6f861be5
 *               ^^^^^^^^^^^^^^^^^^^^^ ^^^^^^^^^^^^^^^^^
 *               meta.name             meta.teamName
 *
 * Both together are an EXACT key. Measured live over 91
 * sessions and 601 spawns (22.08.2026): where the line is readable, it hits
 * exactly one profile in 97.1 % of cases — and the misses are
 * spawns whose file does not exist at all, not mis-assignments.
 *
 * It is readable, though, in only a good half of the spawns, with a clear
 * upward trend on newer CLI versions (2.1.233/235: 100 %) — but the fleet
 * still partly runs 2.1.207, where it is missing. Hence two fallbacks, both
 * only when UNAMBIGUOUS:
 *
 *   2. `input.description` == `meta.description`. The task text that the
 *      caller assigns lands unchanged in the profile. Measured live
 *      over 602 spawns: raises coverage from 50.2 % to 95.5 %; 16 cases
 *      remain ambiguous (the same task text several times) and are
 *      skipped, 11 have no file at all.
 *   3. `input.name` == `meta.name`, for the few cases with a name but
 *      without a usable task text.
 *
 * The guardrail behind it: **mis-assigning is worse than not
 * assigning.** A card that shows the profile of a foreign run is
 * a lie; a card without a profile is merely sparse. Hence a run is
 * assigned at most ONCE, and an ambiguous fallback not at all.
 *
 * That there are more runs than calls is the NORMAL case, not an error: the
 * folder also contains the runs of subagents that in turn started
 * subagents (`spawnDepth >= 1` in 359 of 754 profiles).
 */

import type { ChatEvent, NotificationEvent, SubagentRun, ToolEvent } from "@/lib/chatTypes";
import { isHelperSpawn } from "./helpers";

/** `agent_id: <name>@<teamName>` from the result of the agent call.
 *  The text around it is NEVER displayed — it carries spawn metadata and
 *  describes itself as not quotable. Here it serves solely as
 *  key. */
const AGENT_ID_RE = /agent_id:\s*([A-Za-z0-9_.-]+)@(session-[A-Za-z0-9]+)/;

/** Same rule as the helpers line (`helpers.ts`) — one place decides what a
 *  helper call is, for Claude Code and omp alike. */
export const isAgentSpawn: (ev: ChatEvent) => ev is ToolEvent = isHelperSpawn;

function readAgentId(ev: ToolEvent): { name: string; team: string } | null {
  const raw = typeof ev.result === "string" ? ev.result : JSON.stringify(ev.result ?? "");
  const m = AGENT_ID_RE.exec(raw);
  return m ? { name: m[1], team: m[2] } : null;
}

function detailText(ev: ToolEvent, key: "name" | "description"): string | null {
  const detail = ev.detail as Record<string, unknown> | null | undefined;
  const value = detail?.[key];
  return typeof value === "string" && value.trim() ? value : null;
}

/**
 * Assigns each agent call its run — keyed on `toolUseId`.
 * Calls without a safe match are missing from the mapping; the card then
 * falls back to what is in the call itself.
 */
export function matchRuns(
  events: readonly ChatEvent[],
  runs: readonly SubagentRun[],
): Map<string, SubagentRun> {
  const out = new Map<string, SubagentRun>();
  if (!runs.length) return out;

  const vergeben = new Set<string>();
  const spawns = events.filter(isAgentSpawn).filter((ev) => ev.toolUseId);

  // Pass 1 — exact key. Runs first so that it never loses a run
  // to the uncertain fallback.
  for (const ev of spawns) {
    const id = readAgentId(ev);
    if (!id) continue;
    const treffer = runs.find(
      (r) => !vergeben.has(r.runId) && r.name === id.name && r.teamName === id.team,
    );
    if (treffer) {
      vergeben.add(treffer.runId);
      out.set(ev.toolUseId!, treffer);
    }
  }

  /* Pass 2 and 3 — fallbacks, each ONLY when unambiguous. If
     two candidates remain, it would be a guess, so no assignment at all. First
     the task text, then the name: the text is more specific and in practice
     far more often present. */
  for (const key of ["description", "name"] as const) {
    for (const ev of spawns) {
      if (out.has(ev.toolUseId!)) continue;
      const wert = detailText(ev, key);
      if (!wert) continue;
      const offen = runs.filter(
        (r) => !vergeben.has(r.runId) && (key === "description" ? r.description : r.name) === wert,
      );
      if (offen.length !== 1) continue;
      vergeben.add(offen[0].runId);
      out.set(ev.toolUseId!, offen[0]);
    }
  }

  return out;
}

/**
 * The background notifications, keyed on the tool call they
 * belong to.
 *
 * This gives an agent card its state from an OBSERVATION instead of
 * a guess: previously "no result" meant "still running", which after
 * an abort stayed permanently wrong. And the notification is shown in exactly
 * one place — in the card — instead of additionally as its own row
 * next to it.
 *
 * Without `toolUseId` (11 of 77 measured notifications) it remains its own
 * row: it then belongs to a background command, not to a card.
 */
export function notificationsByTool(
  events: readonly ChatEvent[],
): Map<string, NotificationEvent> {
  const out = new Map<string, NotificationEvent>();
  for (const ev of events) {
    if (ev.kind !== "notification" || !ev.toolUseId) continue;
    // The last one wins: the same operation may report several times (the CLI says
    // so in its notification itself), and the later state is the true one.
    out.set(ev.toolUseId, ev);
  }
  return out;
}
