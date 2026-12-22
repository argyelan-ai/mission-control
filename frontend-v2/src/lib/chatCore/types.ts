/**
 * What a chat is on the wire (ADR-117): entries, the live stream's frames and
 * the state document. Keyed by chat only — no agent, no harness name.
 *
 * Two parts are fixed by the backend already: the entry envelope and the
 * frames (`backend/app/services/chat_core/read.py`, `stream.py`). Marked
 * PLANNED is what ADR-117 decides but no backend sends yet (turn and request
 * entries, delivery state, the state document). It is optional everywhere: a
 * value that is missing is unknown, and unknown is not shown.
 */
import type {
  ChatEvent,
  ElicitationEvent,
  ElicitationResultEvent,
  MessageEvent,
  PreviewEvent,
  ThinkingEvent,
  TodoEvent,
  ToolEvent,
  ToolOutputEvent,
} from "@/lib/chatTypes";

/** PLANNED (ADR-117 §2.1): one turn of the agent. */
export interface TurnEvent {
  kind: "turn";
  turnId: string;
  status: "running" | "ended";
  startedAt: string;
  endedAt?: string | null;
  reason?: TurnEndReason | null;
  /** The operator message that started it. */
  messageId?: string | null;
  /** The source's own words for a turn that broke. */
  detail?: string | null;
}
export type TurnEndReason = "completed" | "cancelled" | "error" | "interrupted";

/** PLANNED (ADR-117 §5.2), values as the chat daemon records them
 *  (`docker/omp-bridge/acp_chat_delivery.py`). `reason` of an ended one:
 *  `answered`, `cancelled`, `withdrawn`, `empty_turn`, else an error code. */
export interface Delivery {
  state: "queued" | "handed_over" | "ended" | "lost";
  attempt?: number;
  reason?: string | null;
}

export interface SentAttachment {
  id: string;
  name: string;
  size?: number | null;
  mime?: string | null;
}

/** A message entry; the extra fields belong to the operator's own messages. */
export type ChatMessageEvent = MessageEvent & {
  /** PLANNED (§5.1): the id the sending device chose. */
  messageId?: string | null;
  delivery?: Delivery | null;
  attachments?: SentAttachment[] | null;
};

/**
 * A step. `status` "running" is what the new journal reports (§6.1); today's
 * record says "done" from the start and leaves `result` empty until the end.
 * Everything below `status` is shown only when the source reports it.
 */
export type ChatToolEvent = Omit<ToolEvent, "status"> & {
  status: ToolEvent["status"] | "running";
  endedAt?: string | null;
  exitCode?: number | null;
  matches?: { count: number; files?: number | null } | null;
};

/** PLANNED (§3): something waits for the operator. `question` arrives today as
 *  `elicitation`; the other types are answered from the next stage on. */
export interface RequestEvent {
  kind: "request";
  requestId: string;
  type: "permission" | "question" | "help" | "login";
  status: "open" | "answered" | "expired" | "cancelled";
}

export type EntryEvent =
  | Exclude<ChatEvent, { kind: "message" | "tool" }>
  | ChatMessageEvent
  | ChatToolEvent
  | TurnEvent
  | RequestEvent;

/** One entry (`read.entry_out`). */
export interface ChatEntry {
  id: string;
  rev: number;
  seq: number;
  /** Fixed-width UTC text, sortable as it is; `null` sorts last. */
  ts: string | null;
  sessionId?: string | null;
  /** PLANNED (§2.1): the turn the entry was made in. */
  turnId?: string | null;
  event: EntryEvent;
}

/** `GET …/chats/{id}/entries` */
export interface EntriesPage {
  entries: ChatEntry[];
  rev: number;
  resetRev: number;
  hasMore: boolean;
  reload: boolean;
  state?: ChatStateDoc | null;
}

/** Growing text or a running tool's output: never stored, no id. */
export type VolatileEvent = PreviewEvent | ToolOutputEvent;

/** A value the operator asked for and what the harness reported back. Only
 *  `confirmed` may be shown as the state (§4.3). */
export interface Confirmed<T> {
  requested?: T | null;
  confirmed?: T | null;
}

/** PLANNED (§4): the one state document of a chat, written by the server. */
export interface ChatStateDoc {
  rev: number;
  title?: string | null;
  turn?: { status: "idle" | "running" | "waiting" | "stale" } | null;
  /** Work that goes on without a turn: a reply can end while a helper it
   *  started works on, and the harness later starts the model again by itself.
   *  `toolUseIds`: the steps that started it, when known. */
  background?: { running: number; toolUseIds?: string[] } | null;
  /** The last stop; `incomplete` = nobody could confirm that all has ended. */
  lastStop?: { turn: string; outcome: "stopped" | "incomplete" } | null;
  model?: Confirmed<string> | null;
  effort?: Confirmed<string> | null;
  /** The program's id, for its logo only — never a condition. */
  harness?: string | null;
  context?: { usedPct?: number | null } | null;
  mode?: { value: string; options: { value: string; name: string }[] } | null;
  capabilities?: {
    cancel?: "yes" | "turn-boundary" | "no";
    queue?: "native" | "adapter" | "no";
    /** Accepted attachment kinds, e.g. ["image", "file"]. */
    attachments?: string[];
  } | null;
}

export type {
  ElicitationEvent,
  ElicitationResultEvent,
  PreviewEvent,
  ThinkingEvent,
  TodoEvent,
  ToolOutputEvent,
};
