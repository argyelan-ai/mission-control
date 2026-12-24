"use client";

import { useEffect, useRef, useState } from "react";
import { useTranslations } from "next-intl";
import { IconFile } from "@tabler/icons-react";
import type { ChatSession } from "@/lib/chatCore/session";
import { Refused } from "@/lib/chatCore/transport";
import type { ChatFile } from "@/lib/chatCore/types";
import { cn } from "@/lib/utils";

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
        (err: unknown) => failed(err instanceof Refused && err.reason === "no_workspace" ? "no_folder" : "error"),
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
  const list = useRef<HTMLDivElement>(null);
  // Arrow keys may lead below the edge: the chosen row stays in sight.
  useEffect(() => {
    list.current?.querySelector("[aria-selected=true]")?.scrollIntoView?.({ block: "nearest" });
  }, [active, files]);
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
    <div
      ref={list}
      id={id}
      role="listbox"
      aria-label={t("label")}
      className="flex max-h-[40dvh] w-full flex-col overflow-y-auto hairline-b bg-ui-card p-1"
    >
      {truncated && status === "ready" ? (
        <p role="status" className="px-2 py-1.5 text-xs text-ui-muted-foreground">
          {t("more")}
        </p>
      ) : null}
      {message ? (
        <p role="status" className="px-2 py-1.5 text-xs text-ui-muted-foreground">
          {message}
        </p>
      ) : (
        files.map((file, i) => {
          const dir = file.path.slice(0, Math.max(0, file.path.length - file.name.length - 1));
          const selected = i === active;
          return (
            <button
              key={file.path}
              id={`${id}-option-${i}`}
              type="button"
              role="option"
              aria-selected={selected}
              // The field keeps the focus, with it the caret and the phone's keyboard.
              onMouseDown={(e) => e.preventDefault()}
              onMouseEnter={() => onHover(i)}
              onClick={() => onSelect(file)}
              className={cn(
                "flex min-h-9 w-full min-w-0 touch:min-h-11 shrink-0 cursor-pointer items-center gap-2 rounded-md px-2 py-1.5 text-left text-xs",
                selected ? "bg-ui-muted" : "hover:bg-ui-secondary",
              )}
            >
              <IconFile aria-hidden stroke={1.75} className="size-3.5 shrink-0 text-ui-muted-foreground" />
              <span className="min-w-0 truncate font-mono text-ui-foreground">{file.name}</span>
              {dir ? <span className="min-w-0 flex-1 truncate font-mono text-ui-muted-foreground">{dir}</span> : null}
            </button>
          );
        })
      )}
    </div>
  );
}
