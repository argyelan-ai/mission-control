/**
 * Group chat types (ADR-075) — mirror of the backend serializers in
 * `backend/app/routers/groups.py`. Deliberately separate from `chatTypes.ts`:
 * that one describes transcript EVENTS of a single CLI agent, here it is
 * about comm_v2 MESSAGES on a shared thread (seq-ordered).
 */

/** State machine of the group (models/group.py GROUP_STATUSES).
 *  `idle` = no round active → live behaviour (mentioned agents answer directly).
 *  There is deliberately NO mode switch; the behaviour follows from the status. */
export type GroupStatus =
  | "draft"
  | "idle"
  | "running"
  | "waiting_gate"
  | "paused"
  | "done"
  | "failed";

export type GroupLifecycle = "one_shot" | "standing";

export type GroupMemberRole = "lead" | "critic" | "member";

export interface GroupMemberInfo {
  id: string;
  name: string;
  slug: string | null;
  emoji: string | null;
  role: GroupMemberRole;
  archived: boolean;
}

/** Zeile in der Sidebar-Liste (`GET /groups`). */
export interface GroupSummary {
  id: string;
  thread_id: string;
  name: string;
  goal: string;
  status: GroupStatus;
  lifecycle: GroupLifecycle;
  member_count: number;
  rounds_completed: number;
  current_round_no: number;
  max_rounds: number;
  created_at: string | null;
  /** Preview of the last message — optional, so the UI also renders cleanly
   *  against a backend without this field (the row then stays empty). */
  last_message?: { body: string; sender: string; created_at: string | null } | null;
  /** Avatars for the AvatarStack; optional for the same reason. */
  member_avatars?: { id: string; emoji: string | null; name: string }[];
  /** Set = cleared from the list, but fully readable. Deliberately not a
   *  status value: `status` says what the engine is doing, the archive what the
   *  operator still wants to see. With `include_archived=true` active and
   *  archived rows come in ONE response — this field separates them. */
  archived_at?: string | null;
}

/** Detail (`GET /groups/{id}`) — includes the members. */
export interface GroupDetail extends Omit<GroupSummary, "member_count"> {
  lead_agent_id: string | null;
  max_duration_minutes: number | null;
  budget_usd: number | null;
  budget_tokens: number | null;
  result_doc_rel_path: string | null;
  /** Set = cleared from the list, but fully readable. Deliberately not a
   *  status value: `status` says what the engine is doing, the archive what the
   *  operator still wants to see. */
  archived_at?: string | null;
  members: GroupMemberInfo[];
}

export interface GroupMessage {
  id: string;
  thread_id: string;
  seq: number;
  sender_type: "user" | "agent" | "system";
  sender_id: string | null;
  message_type: string;
  body: string;
  mentions: string[];
  created_at: string | null;
  /** Client-side only: a message that was just sent but is not yet confirmed
   *  (optimistic echo) — never from the server. */
  pending?: boolean;
}

export interface GroupRoundInfo {
  id: string;
  round_no: number;
  kind: "autonomous" | "live_impulse";
  /** seq of the round brief — the UI puts the round divider right before it,
   *  instead of parsing the brief text. */
  brief_seq: number | null;
  outcome: string | null;
  report: string | null;
  pending_speakers: string[];
  has_doc_snapshot: boolean;
  tokens_used: number | null;
  cost_usd: number | null;
  started_at: string | null;
  finished_at: string | null;
}

export interface GroupDocument {
  rel_path: string;
  content: string;
  /** null = current file state; otherwise the round of the snapshot. */
  version: number | null;
  mtime?: number;
}

export interface EligibleMember {
  id: string;
  name: string;
  slug: string | null;
  emoji: string | null;
}

export interface GroupCreatePayload {
  goal: string;
  member_ids: string[];
  name?: string;
  lead_agent_id?: string;
  lifecycle?: GroupLifecycle;
  max_rounds?: number;
  budget_usd?: number | null;
}

/** SSE-Nutzlast des Gruppen-Kanals (`mc:events:group:{id}`). */
export interface GroupStreamState {
  /** Is a round running right now, and who is it waiting for? */
  roundNo: number | null;
  maxRounds: number | null;
  pendingSpeakers: string[];
  /** Who is writing right now (lead synthesis or similar) — null = nobody known. */
  activeSpeaker: string | null;
  /** Open question for the operator (gate) — null = none. */
  gateQuestion: string | null;
  /** Kosten der zuletzt abgeschlossenen Runde (USD). */
  lastRoundCostUsd: number | null;
  /** Version des zuletzt aktualisierten Ergebnis-Dokuments. */
  docVersion: number | null;
}

export const EMPTY_GROUP_STREAM_STATE: GroupStreamState = {
  roundNo: null,
  maxRounds: null,
  pendingSpeakers: [],
  activeSpeaker: null,
  gateQuestion: null,
  lastRoundCostUsd: null,
  docVersion: null,
};

/** Which chip a group row carries — exactly one, never several (design DNA:
 *  colour carries meaning, not decoration).
 *
 *  Deliberately a KIND, not finished text: MC runs in German AND English, and
 *  a helper that returns display texts sooner or later gets rendered directly
 *  — then the English interface shows the German word for "waiting". The mapping
 *  kind → i18n key is done by the component. */
export type GroupChipKind = "waiting" | "round" | "paused" | "done" | "failed";

export function groupChipKind(group: GroupSummary): GroupChipKind | null {
  switch (group.status) {
    case "waiting_gate":
      return "waiting";
    case "running":
      return "round";
    case "paused":
      return "paused";
    case "done":
      return "done";
    case "failed":
      return "failed";
    default:
      return null; // idle/draft = live operation, no chip
  }
}

/** Groups that are waiting for the operator belong at the top. */
export function sortGroups(groups: GroupSummary[]): GroupSummary[] {
  const rank = (g: GroupSummary) =>
    g.status === "waiting_gate" ? 0 : g.status === "running" ? 1 : g.status === "done" ? 3 : 2;
  return [...groups].sort((a, b) => {
    const d = rank(a) - rank(b);
    if (d !== 0) return d;
    return (b.created_at ?? "").localeCompare(a.created_at ?? "");
  });
}
