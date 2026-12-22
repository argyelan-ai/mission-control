/**
 * Messages on their way out of this device, and what was typed but not sent.
 *
 * A message gets its id here, before anything leaves the device, and keeps it
 * for every further attempt. Each one is stored under its own key, so a reload
 * or a second tab loses nothing. It leaves the outbox when the server's entry
 * with that id is in the chat — never by comparing text.
 *
 * Everything here belongs to the person signed in: it carries their id, and
 * `forgetUnsent` removes it all when somebody signs out on this device. A
 * session that merely ran out keeps it: the text is still there after signing
 * in again, and nobody else ever sees it.
 */
import type { Position } from "./store";
import type { SentAttachment } from "./types";

export type OutboxPhase =
  | "sending"
  /** The server took it; its entry is not here yet. */
  | "accepted"
  /** Certain: the server does not have it. `reason` is a code. */
  | "failed"
  /** No answer: it may have arrived. */
  | "unconfirmed";

export interface OutboxItem {
  messageId: string;
  text: string;
  attachments: SentAttachment[];
  /** The last entry that was there when it was sent. */
  after: Position | null;
  createdAt: number;
  phase: OutboxPhase;
  reason?: string;
}

export interface Outbox {
  load(): OutboxItem[];
  save(item: OutboxItem): void;
  remove(messageId: string): void;
  draft(): string;
  saveDraft(text: string): void;
  /** The word that something is missing was read here. */
  toldIncomplete(): boolean;
  setToldIncomplete(): void;
}

const OUTBOX = "chat.outbox.";
const DRAFT = "chat.draft.";
const TOLD = "chat.told.";

/** Signing out: no unsent word of anybody stays on this device. */
export function forgetUnsent(storage: Storage): void {
  for (const key of Object.keys(storage)) if ([OUTBOX, DRAFT, TOLD].some((p) => key.startsWith(p))) storage.removeItem(key);
}

/** `storage` may be full or forbidden (private window): then the chat works
 *  without surviving a reload. */
export function createOutbox(chatId: string, storage: Storage | null, userId: string): Outbox {
  const prefix = `${OUTBOX}${userId}.${chatId}.`;
  const draftKey = `${DRAFT}${userId}.${chatId}`;
  const toldKey = `${TOLD}${userId}.${chatId}`;
  const attempt = <T>(fn: (s: Storage) => T, fallback: T): T => {
    try {
      return storage ? fn(storage) : fallback;
    } catch {
      return fallback;
    }
  };
  return {
    load: () =>
      attempt((s) => {
        const items: OutboxItem[] = [];
        for (let i = 0; i < s.length; i++) {
          const key = s.key(i);
          if (key?.startsWith(prefix)) items.push(JSON.parse(s.getItem(key)!) as OutboxItem);
        }
        return items.sort((a, b) => a.createdAt - b.createdAt);
      }, []),
    save: (item) => attempt((s) => s.setItem(prefix + item.messageId, JSON.stringify(item)), undefined),
    remove: (id) => attempt((s) => s.removeItem(prefix + id), undefined),
    toldIncomplete: () => attempt((s) => s.getItem(toldKey) !== null, false),
    setToldIncomplete: () => attempt((s) => s.setItem(toldKey, "1"), undefined),
    draft: () => attempt((s) => s.getItem(draftKey) ?? "", ""),
    saveDraft: (text) => attempt((s) => (text ? s.setItem(draftKey, text) : s.removeItem(draftKey)), undefined),
  };
}
