"use client";

/** What stands in the message field: text and quotes (kept over a reload), and
 *  files. A quote stays apart from the text, as a card, and is put in front of
 *  it as Markdown only when the message goes (`message`). */
import { useCallback, useEffect, useRef, useState } from "react";
import type { ChatSession, ChatSnapshot } from "@/lib/chatCore/session";
import { quotedPart, splitQuotes, withQuotes } from "@/components/chat/chatQuote";
import { remember } from "./Picture";
import type { Aim, OtherDraft, OutboxItem } from "@/lib/chatCore/outbox";
import { Refused } from "@/lib/chatCore/transport";
import type { SentAttachment } from "@/lib/chatCore/types";

export interface DraftFile {
  key: string;
  name: string;
  /** The server has it. */
  sent: SentAttachment | null;
  /** Why it could not be attached, as a code. Nothing is sent while such a file
   *  is here. */
  error: string | null;
  /** Of this device; `null` for one that came back with a message. */
  file: File | null;
}

let nextKey = 0;
const asFiles = (sent: SentAttachment[]): DraftFile[] => sent.map((a) => ({ key: `f${nextKey++}`, name: a.name, sent: a, error: null, file: null }));

/** Others of the same stop are still on their way back. */
export const waitsForRest = (i: OutboxItem, all: OutboxItem[]): boolean => !!i.batch && all.some((o) => o.batch === i.batch && o.phase === "returning");

export function useDraft(session: ChatSession, chat: ChatSnapshot) {
  const [kept] = useState(session.draft);
  const [text, setText] = useState(kept.text);
  /** The question the text was begun for; kept over a reload like the text. */
  const [aim, setAim] = useState<Aim | null>(kept.aim ?? null);
  const [files, setFiles] = useState<DraftFile[]>(() => asFiles(kept.files));
  /** Whole, in the order chosen; the card shows them short. */
  const [quotes, setQuotes] = useState<string[]>(kept.quotes ?? []);
  const [returned, setReturned] = useState(0);
  /** How many files are here, for the limit. */
  const held = useRef(0);
  useEffect(() => void (held.current = files.length), [files]);
  const uploads = useRef(new Map<string, AbortController>());
  useEffect(() => () => uploads.current.forEach((u) => u.abort()), []);

  // Stored as it changes, with the ids of what is uploaded already.
  const store = useCallback((words: string) => session.saveDraft({ text: words, aim, files: files.flatMap((f) => (f.sent ? [f.sent] : [])), quotes }), [session, aim, files, quotes]);
  useEffect(() => store(text), [store, text]);

  const upload = useCallback((key: string, file: File) => {
    const patch = (p: Partial<DraftFile>) => setFiles((fs) => fs.map((f) => (f.key === key ? { ...f, ...p } : f)));
    const abort = new AbortController();
    uploads.current.set(key, abort);
    patch({ error: null });
    session.upload(file, abort.signal).then(
      (sent) => {
        remember(sent.id, file);
        patch({ sent: { ...sent, mime: sent.mime ?? file.type } });
      },
      (e) => patch({ error: e instanceof Refused ? e.reason : "no_connection" }),
    ).finally(() => uploads.current.delete(key));
  }, [session]);

  const attach = useCallback((list: File[]) => {
    const can = session.getSnapshot().store.state?.capabilities;
    const { bytes, count } = can?.attachmentLimits ?? {};
    list.forEach((file, n) => {
      const key = `f${nextKey++}`;
      // Said before anything is sent, with what the chat declares.
      const error = can?.attachments && !can.attachments.includes("image") && file.type.startsWith("image/") ? "no_images" : bytes && file.size > bytes ? "too_large" : count && held.current + n >= count ? "too_many_files" : null;
      setFiles((fs) => [...fs, { key, name: file.name, sent: null, error, file }]);
      if (!error) upload(key, file);
    });
  }, [session, upload]);
  /** Once more, after the connection was missing. */
  const retry = useCallback((f: DraftFile) => f.file && upload(f.key, f.file), [upload]);
  const remove = useCallback((key: string) => {
    uploads.current.get(key)?.abort();
    setFiles((fs) => fs.filter((f) => f.key !== key));
  }, []);

  /** Puts a message back into the field, before what is already typed, its
   *  quotes before the quotes there. Older words are not the answer to anything
   *  that is open now. */
  const putBack = useCallback((old: string, oldQuotes: string[], attachments: SentAttachment[], was: Aim | null = null) => {
    setAim((now) => { const a = now ?? was; return a && { ...a, sure: false }; });
    setText((now) => (!old ? now : now.trim() ? `${old}\n\n${now}` : old));
    setQuotes((now) => [...oldQuotes, ...now.filter((q) => !oldQuotes.includes(q))]);
    setReturned((n) => n + 1);
    setFiles((fs) => [...asFiles(attachments), ...fs]);
  }, []);
  /** Adds a quote below the ones there, without touching the text or the files.
   *  The same words twice stand once: a second tap loses nothing. */
  const quote = useCallback((text: string) => {
    const part = quotedPart(text);
    if (!part.trim()) return;
    setQuotes((now) => (now.includes(part) ? now : [...now, part]));
    setReturned((n) => n + 1);
  }, []);
  const removeQuote = useCallback((at: number) => {
    setQuotes((now) => now.filter((_, i) => i !== at));
    setReturned((n) => n + 1);
  }, []);

  // Taken back from the server, or a failed one to be changed: into the field,
  // the first one on top. Read from the session: it is current, `chat` may not be.
  const { outbox } = chat;
  useEffect(() => {
    if (!outbox.some((i) => i.phase === "returned")) return;
    // What came back with one stop waits for the rest of it: one order.
    const now = session.getSnapshot().outbox;
    for (const i of now.filter((o) => o.phase === "returned" && !waitsForRest(o, now)).reverse()) {
      const { quotes: q, text: words } = splitQuotes(i.text);
      putBack(words, q, i.attachments);
      session.taken(i.messageId);
    }
  }, [outbox, session, putBack]);

  // Another tab's draft: of one that is gone it comes back by itself, of one
  // that is open it is offered.
  const [other, setOther] = useState<OtherDraft | null>(null);
  const take = useCallback((d: OtherDraft) => {
    session.dropDraft(d.tab);
    putBack(d.text, d.quotes ?? [], d.files, d.aim ?? null);
    setOther(null);
  }, [session, putBack]);
  const isEmpty = useRef(true);
  useEffect(() => void (isEmpty.current = !text.trim() && !files.length && !quotes.length), [text, files, quotes]);
  useEffect(() => {
    let on = true;
    const look = () => void session.otherDraft().then((d) => on && (d?.left && isEmpty.current ? take(d) : setOther(d)));
    look();
    const seen = () => document.visibilityState === "visible" && look();
    // Taken over there: it must not stand in two fields.
    const taken = (e: StorageEvent) => {
      if (!session.isDraftTaken(e)) return;
      setText("");
      setAim(null);
      setFiles([]);
      setQuotes([]);
    };
    document.addEventListener("visibilitychange", seen);
    window.addEventListener("storage", taken);
    return () => {
      on = false;
      document.removeEventListener("visibilitychange", seen);
      window.removeEventListener("storage", taken);
    };
  }, [session, take]);

  const ready = files.filter((f) => f.sent).map((f) => f.sent!);
  return {
    /** Straight to the storage: this field is going away. */
    store,
    text,
    setText,
    aim,
    setAim,
    files,
    attach,
    retry,
    remove,
    /** What another open tab has not sent. */
    other,
    takeOther: () => other && take(other),
    dismissOther: () => setOther(null),
    /** Counts up whenever a text came back. */
    returned,
    quotes,
    quote,
    removeQuote,
    /** What goes out: the quotes as Markdown, an empty line, then the text. */
    message: () => withQuotes(quotes, text.trim()),
    ready,
    /** A file could not be attached: the message would go without it. */
    broken: files.some((f) => f.error !== null),
    uploading: files.some((f) => !f.sent && !f.error),
    clear: () => {
      setText("");
      setAim(null);
      setFiles([]);
      setQuotes([]);
    },
  };
}
export type Draft = ReturnType<typeof useDraft>;
