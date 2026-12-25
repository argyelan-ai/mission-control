"use client";

import { useEffect, useRef, useState } from "react";
import { useTranslations } from "next-intl";
import { IconFile } from "@tabler/icons-react";
import type { ChatSession } from "@/lib/chatCore/session";
import { Refused } from "@/lib/chatCore/transport";
import type { ChatFile } from "@/lib/chatCore/types";
import { MentionList, MentionNote, MentionRow } from "./MentionList";

/** Waits this long after the last keystroke before asking the server. */
export const FILE_SEARCH_DEBOUNCE_MS = 120;
/** After this long without an answer the search is given up: Enter waits for it. */
export const FILE_SEARCH_LIMIT_MS = 3000;

export type FileMentionStatus = "idle" | "loading" | "ready" | "no_folder" | "error";

/**
 * Files matching `query` while a mention is open (`query !== null`). Keeps the
 * last answer on screen while the next one loads, and drops answers that arrive
 * after a newer question. `answeredQuery` names the search the shown answer
 * belongs to.
 */
export function useMentionFiles(session: ChatSession, query: string | null) {
  const [files, setFiles] = useState<ChatFile[]>([]);
  const [status, setStatus] = useState<FileMentionStatus>("idle");
  const [truncated, setTruncated] = useState(false);
  const [answeredQuery, setAnsweredQuery] = useState<string | null>(null);
  const seq = useRef(0);

  useEffect(() => {
    if (query === null) {
      seq.current += 1;
      setStatus("idle");
      setFiles([]);
      setTruncated(false);
      setAnsweredQuery(null);
      return;
    }
    const mine = ++seq.current;
    setStatus((s) => (s === "ready" ? s : "loading"));
    const abort = new AbortController();
    const failed = (why: FileMentionStatus) => {
      if (seq.current !== mine) return;
      setFiles([]);
      setTruncated(false);
      setAnsweredQuery(query);
      setStatus(why);
    };
    const limit = setTimeout(() => {
      failed("error");
      seq.current += 1;
      abort.abort();
    }, FILE_SEARCH_LIMIT_MS);
    const id = setTimeout(() => {
      session.files(query, abort.signal).then(
        (list) => {
          if (seq.current !== mine) return;
          clearTimeout(limit);
          setFiles(list.files);
          setTruncated(list.truncated === true);
          setAnsweredQuery(query);
          setStatus("ready");
        },
        (err: unknown) => {
          // The reason given stays: the time limit must not write over it.
          if (seq.current === mine) clearTimeout(limit);
          failed(err instanceof Refused && err.reason === "no_workspace" ? "no_folder" : "error");
        },
      );
    }, FILE_SEARCH_DEBOUNCE_MS);
    return () => {
      clearTimeout(id);
      clearTimeout(limit);
      abort.abort();
      if (seq.current === mine) seq.current += 1;
    };
  }, [session, query]);

  return { files, status, truncated, answeredQuery };
}

export interface FileMentionProps {
  id: string;
  files: ChatFile[];
  status: FileMentionStatus;
  truncated: boolean;
  active: number;
  onHover: (index: number) => void;
  onSelect: (file: ChatFile) => void;
}

/** The list above the field: files of this chat's folder, best match first. */
export function FileMention({ id, files, status, truncated, active, onHover, onSelect }: FileMentionProps) {
  const t = useTranslations("conversation.files");
  const message =
    files.length > 0
      ? null
      : status === "no_folder"
        ? t("noFolder")
        : status === "error"
          ? t("error")
          : status === "ready"
            ? t("none")
            : t("searching");

  return (
    <MentionList id={id} label={t("label")} active={active} count={files.length}>
      {truncated && status === "ready" ? <MentionNote>{t("more")}</MentionNote> : null}
      {message ? (
        <MentionNote>{message}</MentionNote>
      ) : (
        files.map((file, i) => {
          const dir = file.path.slice(0, Math.max(0, file.path.length - file.name.length - 1));
          return (
            <MentionRow
              key={file.path}
              id={`${id}-option-${i}`}
              selected={i === active}
              onHover={() => onHover(i)}
              onSelect={() => onSelect(file)}
            >
              <IconFile aria-hidden stroke={1.75} className="size-3.5 shrink-0 text-ui-muted-foreground" />
              <span className="min-w-0 truncate font-mono text-ui-foreground">{file.name}</span>
              {dir ? <span className="min-w-0 flex-1 truncate font-mono text-ui-muted-foreground">{dir}</span> : null}
            </MentionRow>
          );
        })
      )}
    </MentionList>
  );
}
