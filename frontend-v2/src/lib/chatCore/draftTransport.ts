/**
 * The transport of a chat that is not made yet ("New chat").
 *
 * The empty view is the chat view itself: the same field, the same settings
 * row. Until the first message nothing exists on the server for it. What the
 * view asks before that (settings, commands, files, an upload) goes to the
 * AGENT (`/chat-record/new-chat/{agent}/…`), which makes no chat row.
 *
 * The first message makes the chat, once: the promise of it is kept, so a
 * double tap, a retry after a failure and a slow network all end in one chat.
 * The message goes out through the real chat's own transport with the id the
 * session gave it (the server stores an id once), and the answer carries
 * `newChat`: the session lets go of its copy and the view opens the real chat.
 * A refused or lost first message stays in the session's outbox with its text
 * and files, and a retry asks the same chat.
 */
import { call, Refused, Unreachable, httpTransport, type Transport } from "./transport";
import type { ChatCommandList, ChatFileList, ChatStateDoc, EntriesPage, SentAttachment } from "./types";

export interface DraftOptions {
  agentId: string;
  /** Makes the chat in the core (`POST /chat-record/chats`) with the id it is
   *  given: the same id for every try of this draft, so a try whose answer was
   *  lost and the next one are one chat on the server too. */
  create: (id: string) => Promise<{ id: string }>;
  /** The transport of the made chat. */
  open?: (chatId: string) => Transport;
}

/** The reasons the record gives for not beginning a chat, as codes of the view. */
const REASONS = ["core_is_not_on", "no_journal", "agent_unreachable", "no_workspace", "chat_record_disabled", "unsupported"];

const refusal = (e: unknown): Error => {
  if (e instanceof Refused || e instanceof Unreachable) return e;
  const said = e instanceof Error ? e.message : "";
  const m = /^API (\d+)/.exec(said);
  const reason = REASONS.find((r) => said.includes(r));
  if (m && reason) return new Refused(Number(m[1]), reason);
  // A 5xx or a lost connection: the chat may exist all the same.
  return m && Number(m[1]) < 500 ? new Refused(Number(m[1]), "failed") : new Unreachable(said);
};

interface Kept {
  /** Set while a first message is on its way: a reload then asks for the same chat. */
  id?: string;
  mode?: string;
  effort?: string;
}
/** What of a draft outlives a reload, per agent. Storage may be refused
 *  (private mode): then the draft lives in memory only. */
const keyOf = (agentId: string) => `mc.newChat.${agentId}`;
function readKept(agentId: string): Kept {
  try {
    const v: unknown = JSON.parse(localStorage.getItem(keyOf(agentId)) ?? "null");
    if (!v || typeof v !== "object") return {};
    const { id, mode, effort } = v as Record<string, unknown>;
    return { ...(typeof id === "string" ? { id } : {}), ...(typeof mode === "string" ? { mode } : {}), ...(typeof effort === "string" ? { effort } : {}) };
  } catch {
    return {};
  }
}
function writeKept(agentId: string, kept: Kept | null) {
  try {
    if (kept) localStorage.setItem(keyOf(agentId), JSON.stringify(kept));
    else localStorage.removeItem(keyOf(agentId));
  } catch {
    /* memory only */
  }
}

export function draftTransport({ agentId, create, open = httpTransport }: DraftOptions): Transport {
  const base = `/api/v1/chat-record/new-chat/${encodeURIComponent(agentId)}`;
  let made: Promise<{ id: string; at: Transport }> | null = null;
  const kept = readKept(agentId);
  /** One id per draft: the server gives the chat that exists for it. It is
   *  kept only from the first try to send until the message was taken, so two
   *  open tabs with a new chat each never share one. */
  let chatId = kept.id ?? crypto.randomUUID();
  let trying = kept.id !== undefined;
  let rev = 1;
  /** What was chosen before the chat exists; it goes to the chat first. */
  const chosen: { mode?: string; effort?: string } = { mode: kept.mode, effort: kept.effort };
  const keep = () => writeKept(agentId, { ...chosen, ...(trying ? { id: chatId } : {}) });
  let doc: ChatStateDoc | null = null;

  const ensure = () => {
    if (!made) {
      trying = true;
      keep();
      const attempt = create(chatId).then(
        (c) => ({ id: c.id, at: open(c.id) }),
        (e) => {
          // Not made: the next try begins anew. A chat that may have been made
          // (no answer) is asked for again in the same way.
          if (made === attempt) made = null;
          // The id belongs to another chat, or to a deleted one: never again.
          if ((e instanceof Error && e.message.includes("id_taken")) || (e instanceof Refused && e.reason === "id_taken")) {
            chatId = crypto.randomUUID();
            trying = false;
            keep();
          }
          throw refusal(e);
        },
      );
      made = attempt;
    }
    return made;
  };

  const page = async (): Promise<EntriesPage> => {
    doc ??= await call<ChatStateDoc>(`${base}/state`);
    const raw = doc as unknown as Record<string, unknown> & { mode?: { value: string | null }; effort?: Record<string, unknown> };
    const state = {
      ...raw,
      rev,
      ...(chosen.mode && raw.mode ? { mode: { ...raw.mode, value: chosen.mode } } : {}),
      ...(chosen.effort && raw.effort ? { effort: { ...raw.effort, confirmed: chosen.effort, requested: chosen.effort } } : {}),
    } as unknown as ChatStateDoc;
    return { entries: [], rev, resetRev: 0, hasMore: false, reload: false, state };
  };

  const nothing = (): EntriesPage => ({ entries: [], rev, resetRev: 0, hasMore: false, reload: false });

  return {
    newest: page,
    older: async () => nothing(),
    changes: (since) => (since === rev ? Promise.resolve(nothing()) : page()),
    works: async () => "unknown",
    // Nothing happens in a chat that is not made.
    stream: () => () => {},
    send: async (message) => {
      const { at, id } = await ensure();
      // What was chosen in the field belongs to the chat before its first line.
      // Not being taken is no reason to lose the words.
      if (chosen.mode) await at.setMode(chosen.mode).catch(() => {});
      if (chosen.effort) await at.setEffort(chosen.effort).catch(() => {});
      const taken = await at.send(message);
      writeKept(agentId, null);
      // `/new` and `/clear` name the chat they opened: that one is shown.
      return { ...taken, newChat: taken.newChat ?? { id } };
    },
    message: async (messageId) => {
      const chat = await made?.catch(() => null);
      const known = (await chat?.at.message(messageId)) ?? null;
      if (!chat || !known || ["withdrawn", "dismissed"].includes(known.delivery?.state ?? "")) return known;
      // Taken, only the answer to `send` was lost: the same end as there.
      writeKept(agentId, null);
      return { ...known, newChat: { id: chat.id } };
    },
    answer: async () => {},
    again: async () => {
      throw new Refused(409, "unsupported");
    },
    retract: async () => undefined,
    dismiss: async () => {},
    cancel: async () => undefined,
    setMode: async (mode) => {
      chosen.mode = mode;
      keep();
      rev += 1;
    },
    setEffort: async (level) => {
      chosen.effort = level;
      keep();
      rev += 1;
    },
    openNow: async () => {},
    commands: (signal): Promise<ChatCommandList> => call(`${base}/commands`, { signal }),
    files: (query, signal): Promise<ChatFileList> => call(`${base}/files?q=${encodeURIComponent(query)}`, { signal }),
    upload: (file, signal): Promise<SentAttachment> => {
      const form = new FormData();
      form.append("file", file);
      return call(`${base}/attachments`, { method: "POST", body: form, signal }, 120_000);
    },
  };
}
