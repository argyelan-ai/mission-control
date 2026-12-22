"use client";

/** What stands in the message field: text (kept over a reload) and files. */
import { useCallback, useEffect, useRef, useState } from "react";
import type { ChatSession } from "@/lib/chatCore/session";
import { Refused } from "@/lib/chatCore/transport";
import type { SentAttachment } from "@/lib/chatCore/types";

export interface DraftFile {
  key: string;
  name: string;
  /** The server has it. */
  sent: SentAttachment | null;
  /** A reason code. */
  error: string | null;
}

let nextKey = 0;

export function useDraft(session: ChatSession) {
  const [text, setTextState] = useState(() => session.draft());
  const [files, setFiles] = useState<DraftFile[]>([]);
  const uploads = useRef(new Map<string, AbortController>());
  useEffect(() => () => uploads.current.forEach((u) => u.abort()), []);

  const setText = useCallback((next: string) => {
    setTextState(next);
    session.saveDraft(next);
  }, [session]);

  const patch = (key: string, p: Partial<DraftFile>) => setFiles((fs) => fs.map((f) => (f.key === key ? { ...f, ...p } : f)));
  const attach = useCallback((list: File[]) => {
    const kinds = session.getSnapshot().store.state?.capabilities?.attachments;
    for (const file of list) {
      const key = `f${nextKey++}`;
      // Said before anything is sent: the model could not do anything with it.
      if (kinds && !kinds.includes("image") && file.type.startsWith("image/")) {
        setFiles((fs) => [...fs, { key, name: file.name, sent: null, error: "no_images" }]);
        continue;
      }
      const abort = new AbortController();
      uploads.current.set(key, abort);
      setFiles((fs) => [...fs, { key, name: file.name, sent: null, error: null }]);
      session.upload(file, abort.signal).then(
        (sent) => patch(key, { sent }),
        (e) => patch(key, { error: e instanceof Refused ? e.reason : "no_connection" }),
      ).finally(() => uploads.current.delete(key));
    }
  }, [session]);
  const remove = useCallback((key: string) => {
    uploads.current.get(key)?.abort();
    setFiles((fs) => fs.filter((f) => f.key !== key));
  }, []);

  /** Puts a message back into the field, before what is already typed. */
  const putBack = useCallback((old: string, attachments: SentAttachment[]) => {
    setTextState((now) => {
      const next = now.trim() ? `${old}\n\n${now}` : old;
      session.saveDraft(next);
      return next;
    });
    setFiles((fs) => [...attachments.map((a) => ({ key: `f${nextKey++}`, name: a.name, sent: a, error: null })), ...fs]);
  }, [session]);

  const ready = files.filter((f) => f.sent).map((f) => f.sent!);
  return {
    text,
    setText,
    files,
    attach,
    remove,
    putBack,
    ready,
    uploading: files.some((f) => !f.sent && !f.error),
    clear: () => {
      setText("");
      setFiles([]);
    },
  };
}
export type Draft = ReturnType<typeof useDraft>;
