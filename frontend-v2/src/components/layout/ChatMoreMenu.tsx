"use client";

import { useMemo, useRef, useState } from "react";
import { useQuery } from "@tanstack/react-query";
import { useTranslations } from "next-intl";
import { IconDots } from "@tabler/icons-react";
import { Button } from "@/components/foundation/Button";
import { api } from "@/lib/api";
import type { ChatListEntry } from "@/lib/chatList";
import { useIsAdmin } from "@/hooks/useIsAdmin";
import { applyRecordFacts, useRowActions } from "./ChatList";
import { ChatRowMenu, ChatUndoToast, prefersSheet, useIsToastHost } from "./ChatRowMenu";

/**
 * The "…" of the open chat's header (phone). It is the chat list's row menu,
 * not a second one: the same actions (`rowMenuItems`), the same sheet, the
 * same dialogs and undo toast (`useRowActions`). Nothing is shown for a chat
 * the list offers no menu for (a viewer who is no admin, a head).
 */
export function ChatMoreMenu({ entry }: { entry: ChatListEntry }) {
  const t = useTranslations("cockpit");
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
  const more = useRef<HTMLButtonElement>(null);
  if (!spec) return null;
  const label = entry.ordinal ? t("furtherChat", { name: entry.title, n: entry.ordinal }) : entry.title;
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
        onClick={() => setOpen((o) => (o ? null : prefersSheet() ? "sheet" : "menu"))}
        className="size-11 rounded-full text-ui-muted-foreground"
      >
        <IconDots aria-hidden className="size-5" />
      </Button>
      <ChatRowMenu
        open={open !== null}
        sheet={open === "sheet"}
        anchor={more.current}
        title={label}
        kind={spec.kind}
        pinned={spec.pinned}
        onClose={() => setOpen(null)}
        onAction={(action) => void run(entry, spec, action)}
      />
      {dialogs}
      {toastHost ? <ChatUndoToast /> : null}
    </>
  );
}
