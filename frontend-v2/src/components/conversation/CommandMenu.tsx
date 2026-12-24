"use client";

/**
 * The list above the field for `/`: the commands the chat's program reports.
 * The list arrives once per chat; searching happens here on the device.
 */
import { useEffect, useRef, useState } from "react";
import { useTranslations } from "next-intl";
import { IconCommand } from "@tabler/icons-react";
import type { ChatSession } from "@/lib/chatCore/session";
import type { ChatCommand } from "@/lib/chatCore/types";
import { MentionList, MentionNote, MentionRow } from "./MentionList";

const STROKE = 1.75;

/** Waits this long for the program's commands: after that the list gives up
 *  and Enter goes on as usual. */
export const COMMAND_ANSWER_LIMIT_MS = 3000;

export type CommandMenuStatus = "idle" | "loading" | "ready" | "error";

/**
 * The commands of the chat's program, asked once when the first `/` opens the
 * list and kept for the rest of the page. A failed read and an empty list are
 * tried again the next time the list opens.
 */
export function useCommands(session: ChatSession, open: boolean) {
  const [commands, setCommands] = useState<ChatCommand[]>([]);
  const [status, setStatus] = useState<CommandMenuStatus>("idle");
  const busy = useRef(false);
  const loaded = useRef(false);
  const live = useRef(true);
  useEffect(() => {
    live.current = true;
    return () => {
      live.current = false;
    };
  }, []);
  useEffect(() => {
    if (!open || loaded.current || busy.current) return;
    busy.current = true;
    setStatus("loading");
    const abort = new AbortController();
    const end = (next: "ready" | "error", list?: ChatCommand[]) => {
      busy.current = false;
      if (!live.current) return;
      if (list) {
        // A program that has not reported yet says "none": asked again next time.
        loaded.current = list.length > 0;
        setCommands(list);
      }
      setStatus(next);
    };
    const limit = setTimeout(() => {
      abort.abort();
      end("error");
    }, COMMAND_ANSWER_LIMIT_MS);
    session.commands(abort.signal).then(
      (answer) => {
        if (abort.signal.aborted) return;
        clearTimeout(limit);
        end("ready", Array.isArray(answer.commands) ? answer.commands : []);
      },
      () => {
        if (abort.signal.aborted) return;
        clearTimeout(limit);
        end("error");
      },
    );
  }, [session, open]);
  return { commands, status };
}

export interface CommandMenuProps {
  id: string;
  /** The rows to show, best match first. */
  commands: ChatCommand[];
  status: CommandMenuStatus;
  /** The program reported commands at all: else an empty list says so. */
  reported: boolean;
  active: number;
  onHover: (index: number) => void;
  onSelect: (command: ChatCommand) => void;
}

export function CommandMenu({ id, commands, status, reported, active, onHover, onSelect }: CommandMenuProps) {
  const t = useTranslations("conversation.commands");
  const message =
    status === "error"
      ? t("error")
      : status !== "ready"
        ? t("searching")
        : !reported
          ? t("empty")
          : commands.length === 0
            ? t("none")
            : null;

  return (
    <MentionList id={id} label={t("label")} active={active} count={commands.length}>
      {message ? (
        <MentionNote>{message}</MentionNote>
      ) : (
        commands.map((command, i) => (
          <MentionRow
            key={command.name}
            id={`${id}-option-${i}`}
            selected={i === active}
            onHover={() => onHover(i)}
            onSelect={() => onSelect(command)}
          >
            <IconCommand aria-hidden stroke={STROKE} className="size-3.5 shrink-0 text-ui-muted-foreground" />
            <span className="min-w-0 truncate font-mono text-ui-foreground">/{command.name}</span>
            {command.description ? (
              <span className="min-w-0 flex-1 truncate text-ui-muted-foreground">{command.description}</span>
            ) : null}
          </MentionRow>
        ))
      )}
    </MentionList>
  );
}
