"use client";

import { useMemo, useRef, useState } from "react";
import { useQuery } from "@tanstack/react-query";
import { useTranslations } from "next-intl";
import { IconDots } from "@tabler/icons-react";
import { Button } from "@/components/foundation/Button";
import { usePhone } from "@/components/foundation/Overlay";
import { ComputerPage } from "@/components/conversation/ComputerPage";
import { ChatFilesPage } from "@/components/conversation/ChatFilesPage";
import { usePlaceFiles } from "@/components/conversation/usePlaceFiles";
import { api } from "@/lib/api";
import type { ChatListEntry } from "@/lib/chatList";
import type { ChatPlace } from "@/lib/chatCore/types";
import { useIsAdmin } from "@/hooks/useIsAdmin";
import { applyRecordFacts, useRowActions } from "./ChatList";
import { ChatRowMenu, ChatUndoToast, prefersSheet, useIsToastHost, type RowExtra, type RowPage } from "./ChatRowMenu";

/**
 * The "…" of the open chat's header. It is the chat list's row menu, not a
 * second one: the same actions (`rowMenuItems`), the same sheet, the same
 * dialogs and undo toast (`useRowActions`). Nothing is shown for a chat the
 * list offers no menu for (a viewer who is no admin, a head) — unless the chat
 * has a computer of its own (ADR-121): then its Files and Computer entries
 * stand between Pin and Archive, the desktop header gets the "…" too, and a
 * viewer who is no admin sees Files only. Without a computer the phone keeps
 * today's menu and the desktop shows none.
 */
export function ChatMoreMenu({
  entry,
  chatId,
  place,
  turnEnd,
}: {
  entry: ChatListEntry;
  chatId: string;
  place: ChatPlace | null;
  /** Counts ended turns: the Files page reads its list again while open. */
  turnEnd: number;
}) {
  const t = useTranslations("cockpit");
  const tc = useTranslations("conversation.computer");
  const tf = useTranslations("conversation.computerFiles");
  const phone = usePhone();
  const isAdmin = useIsAdmin();
  const { data: record } = useQuery({
    queryKey: ["chat-record", "chats"],
    queryFn: () => api.chatRecord.listChats(),
    retry: false,
    refetchInterval: false,
  });
  const spec = useMemo(
    () =>
      applyRecordFacts({ waiting: [], today: [entry], earlier: [] }, Array.isArray(record?.chats) ? record.chats : [], {
        canWriteRecord: isAdmin,
      }).menus.get(entry.key),
    [entry, record, isAdmin],
  );
  const { run, dialogs } = useRowActions(entry.key);
  const toastHost = useIsToastHost();
  const [open, setOpen] = useState<null | "menu" | "sheet">(null);
  const [page, setPage] = useState<null | "files" | "computer">(null);
  const files = usePlaceFiles(chatId, place !== null && open !== null, turnEnd);
  const more = useRef<HTMLButtonElement>(null);

  // The undo toast of a deleted chat is drawn by its first host, menu or not.
  if ((!spec && !place) || (!place && !phone)) return toastHost ? <ChatUndoToast /> : null;

  const label = entry.ordinal ? t("furtherChat", { name: entry.title, n: entry.ordinal }) : entry.title;
  const detail = files.status === "ready" && files.list ? String(files.list.files.length) : null;
  const extras: RowExtra[] = [];
  if (place) {
    extras.push({ id: "files", text: t("chatRowFiles"), detail });
    if (isAdmin) extras.push({ id: "computer", text: t("chatRowComputer"), detail: tc(`states.${place.state}`) });
  }
  const pageView: RowPage | null =
    page && place
      ? page === "files"
        ? {
            title: tf("title"),
            content: <ChatFilesPage chatId={chatId} files={files} reload={files.reload} />,
          }
        : {
            title: tc("title"),
            content: <ComputerPage chatId={chatId} place={place} isAdmin={isAdmin} />,
          }
      : null;
  const closeMenu = () => {
    setOpen(null);
    setPage(null);
  };

  return (
    <>
      <Button
        ref={more}
        variant="ghost"
        size="icon"
        aria-haspopup="menu"
        aria-expanded={open !== null}
        aria-label={t("chatRowMenu", { name: label })}
        data-testid="chat-header-more"
        onClick={() => (open ? closeMenu() : setOpen(prefersSheet() ? "sheet" : "menu"))}
        className="size-11 rounded-full text-ui-muted-foreground"
      >
        <IconDots aria-hidden className="size-5" />
      </Button>
      <ChatRowMenu
        open={open !== null}
        sheet={open === "sheet"}
        anchor={more.current}
        title={label}
        kind={spec?.kind ?? "further"}
        pinned={spec?.pinned ?? false}
        actions={spec ? undefined : []}
        extras={extras}
        page={pageView}
        onAction={(action) => {
          if (spec) void run(entry, spec, action);
        }}
        onExtra={(id) => setPage(id)}
        onBack={() => setPage(null)}
        onClose={closeMenu}
      />
      {dialogs}
      {toastHost ? <ChatUndoToast /> : null}
    </>
  );
}
