/**
 * Live voice — the voice's tools, browser side (voice PR 2; `stop_agent`
 * since voice PR 4). Pure parts
 * only: reading a function call out of the Realtime events, collecting the
 * operator's verbatim words, and turning MC's answer (or a failure) into the
 * `function_call_output` the model reads. The tools RUN in MC
 * (`POST /api/v1/voice/live/tool`); the browser only relays.
 */

export const VOICE_TOOL_NAMES = ["send_to_agent", "get_agent_status", "stop_agent"] as const;
export type VoiceToolName = (typeof VOICE_TOOL_NAMES)[number];

/** A Jarvis call's read tools (ADR-115 PR 2). Held equal to MC's catalog
 *  (`voice.jarvis.json`) by `backend/tests/test_voice_jarvis_catalog.py`.
 *  They run in MC (`POST /api/v1/voice/live/jarvis/tool`); all are reads. */
export const JARVIS_TOOL_NAMES = [
  "find_tasks",
  "task_checklist",
  "task_results",
  "list_projects",
  "get_project",
  "list_agents",
  "list_chats",
  "search_chats",
  "chat_messages",
  "box_status",
] as const;
export type JarvisToolName = (typeof JARVIS_TOOL_NAMES)[number];

export interface FunctionCall<N extends string = VoiceToolName> {
  callId: string;
  name: N;
  args: Record<string, unknown>;
}

interface FunctionCallEvent {
  type: string;
  call_id?: string;
  name?: string;
  arguments?: string;
  item?: { type?: string; call_id?: string; name?: string; arguments?: string } | null;
}

function parseArgs(raw: string | undefined): Record<string, unknown> {
  try {
    const v = JSON.parse(raw || "{}");
    return v && typeof v === "object" && !Array.isArray(v) ? (v as Record<string, unknown>) : {};
  } catch {
    return {};
  }
}

/** A finished function call, from either event OpenAI sends for it
 *  (`response.output_item.done` carries the whole item; the arguments event
 *  carries the name too). The caller dedupes on `callId`. Names outside
 *  `names` are `null`: an agent call has only these three — none presses
 *  keys or answers an approval; a Jarvis call only its reads. */
export function functionCallFromEvent(ev: FunctionCallEvent): FunctionCall | null;
export function functionCallFromEvent<N extends string>(
  ev: FunctionCallEvent,
  names: readonly N[],
): FunctionCall<N> | null;
export function functionCallFromEvent(
  ev: FunctionCallEvent,
  names: readonly string[] = VOICE_TOOL_NAMES,
): FunctionCall<string> | null {
  const known = (name: string | undefined): name is string => names.includes(name ?? "");
  if (ev.type === "response.output_item.done" && ev.item?.type === "function_call") {
    const { call_id, name, arguments: args } = ev.item;
    if (!call_id || !known(name)) return null;
    return { callId: call_id, name, args: parseArgs(args) };
  }
  if (ev.type === "response.function_call_arguments.done" && ev.call_id && known(ev.name)) {
    return { callId: ev.call_id, name: ev.name, args: parseArgs(ev.arguments) };
  }
  return null;
}

/** The client events that hand a tool's answer back to the model. */
export function functionOutputEvent(callId: string, output: unknown): object {
  return {
    type: "conversation.item.create",
    item: { type: "function_call_output", call_id: callId, output: JSON.stringify(output) },
  };
}

/**
 * The operator's utterances, in order, as the speech-to-text delivers them.
 * `send_to_agent` attaches every finished utterance since the last delivered
 * send — the operator's own words, not the voice's paraphrase (incident
 * 12.09.2026). An utterance is "pending" from the moment the audio buffer is
 * committed until its transcription completes (or fails); a send waits for
 * pending ones, because transcription often lands after the function call.
 */
export class UtteranceLog {
  private order: string[] = [];
  private texts = new Map<string, string>();
  private done = new Set<string>();
  private consumed = new Set<string>();

  private note(id: string) {
    if (!this.texts.has(id)) {
      this.order.push(id);
      this.texts.set(id, "");
    }
  }

  committed(id: string) {
    this.note(id);
  }

  delta(id: string, text: string) {
    this.note(id);
    if (!this.done.has(id)) this.texts.set(id, (this.texts.get(id) ?? "") + text);
  }

  final(id: string, text: string) {
    this.note(id);
    this.texts.set(id, text.trim());
    this.done.add(id);
  }

  /** Transcription failed: nothing to wait for, nothing to attach. */
  failed(id: string) {
    this.final(id, "");
  }

  pending(): boolean {
    return this.order.some((id) => !this.consumed.has(id) && !this.done.has(id));
  }

  /** The newest finished, non-empty, unsent utterance on its own — what
   *  `stop_agent` carries: MC stops only when THIS, as a whole, is a stop
   *  command (voice PR 4). */
  last(): { id: string; text: string } | null {
    for (let i = this.order.length - 1; i >= 0; i--) {
      const id = this.order[i];
      if (this.consumed.has(id) || !this.done.has(id)) continue;
      const text = this.texts.get(id) ?? "";
      if (text) return { id, text };
    }
    return null;
  }

  /** The words to attach: finished, not yet delivered, non-empty. */
  take(): { ids: string[]; text: string } {
    const ids = this.order.filter((id) => !this.consumed.has(id) && this.done.has(id) && this.texts.get(id));
    return { ids, text: ids.map((id) => this.texts.get(id)).join(" ").trim() };
  }

  consume(ids: string[]) {
    ids.forEach((id) => this.consumed.add(id));
  }
}

/** How long a send waits for a transcription that is still running. */
export const TRANSCRIPT_WAIT_MS = 4_000;

/** What the model hears when MC could not run the tool at all (HTTP error
 *  or no network). `request()` throws `Error("API <status>: <body>")`. */
export function toolFailureOutput(name: VoiceToolName, err: unknown): Record<string, unknown> {
  const msg = err instanceof Error ? err.message : String(err ?? "");
  const m = /^API (\d+): ([\s\S]*)$/.exec(msg);
  let reason = m ? "error" : "network";
  if (m) {
    try {
      reason = JSON.parse(m[2])?.detail?.reason ?? (m[1] === "404" ? "voice_off" : "error");
    } catch {
      /* non-JSON body */
    }
  }
  if (name === "get_agent_status") {
    return { state: "unknown", reason, note: "Could not read the status. Say so; do not guess." };
  }
  if (name === "stop_agent") {
    return {
      stopped: false,
      reason,
      say: "NOT stopped: Mission Control did not answer. Tell the operator to tap the Stop button in the chat.",
    };
  }
  const say: Record<string, string> = {
    call_unknown: "NOT delivered: this call lost its link to Mission Control. Ask the operator to hang up and call again.",
    wrong_agent: "NOT delivered: this call belongs to another chat.",
    rate_limited: "NOT delivered: too many messages in a short time. Wait a moment, then try once more.",
    text_too_long: "NOT delivered: too long for voice. Ask the operator to type it in the chat.",
    agent_archived: "NOT delivered: this agent is archived.",
  };
  return {
    delivered: false,
    reason,
    say: say[reason] ?? "NOT delivered: Mission Control did not answer. Tell the operator to type it in the chat.",
  };
}

/** What the model hears when a Jarvis read failed in MC (HTTP error or no
 *  network): the reason and what to say — never a guessed answer. */
export function jarvisToolFailureOutput(err: unknown): Record<string, unknown> {
  const msg = err instanceof Error ? err.message : String(err ?? "");
  const m = /^API (\d+): ([\s\S]*)$/.exec(msg);
  let reason = m ? "error" : "network";
  if (m) {
    try {
      reason = JSON.parse(m[2])?.detail?.reason ?? (m[1] === "404" ? "voice_off" : "error");
    } catch {
      /* non-JSON body */
    }
  }
  const say: Record<string, string> = {
    area_off: "NOT read: the operator switched this area off for you in the settings. Say so in one sentence; do not guess.",
    rate_limited: "NOT read: too many reads in a short time. Wait a moment, then try once more.",
    call_unknown: "NOT read: this call lost its link to Mission Control. Ask the operator to hang up and call again.",
    call_expired: "NOT read: this call ran out. Ask the operator to call again.",
  };
  return {
    error: reason,
    say: say[reason] ?? "NOT read: Mission Control did not answer. Say so; do not guess the answer.",
  };
}
