"use client";

/**
 * `/chat?id=<chat id>` — one chat in the new chat view (ADR-117, stage 2 as a
 * preview). Only a chat in the chat core opens here; the record's list says
 * which (`core`). Any other chat goes on to where it always opened, so a
 * link to the wrong view still lands in the right one (lib/chatDoor.ts).
 *
 * Never an empty page: while the list is read, when it cannot be read, or
 * when the chat is not there, the page says so in words with a way to the
 * chat list. While the chat core does not run, the chat can still be read
 * and the page says that nothing can be sent.
 */
import dynamic from "next/dynamic";
import { useRouter, useSearchParams } from "next/navigation";
import { Suspense, useEffect } from "react";
import { useQuery } from "@tanstack/react-query";
import { useTranslations } from "next-intl";
import AppShell from "@/components/layout/AppShell";
import { api } from "@/lib/api";
import { ALL_CHATS_HREF } from "@/lib/chatLinks";
import { ChatDoorNotice as Notice } from "@/components/chat/ChatDoorNotice";
import { coreViewHref, todaysChatHref } from "@/lib/chatDoor";
import { rememberChat } from "@/lib/recentChats";
import { setOpenChat } from "@/components/layout/useChatList";
import { RECORD_CHATS_QUERY_KEY } from "@/hooks/useChatSwitch";

// The unsent messages of this device are read at the first render: browser only.
const ConversationView = dynamic(
  () => import("@/components/conversation/ConversationView").then((m) => m.ConversationView),
  { ssr: false },
);

function CoreChat() {
  const t = useTranslations("chatView");
  const id = useSearchParams().get("id");
  const router = useRouter();
  const list = useQuery({
    queryKey: RECORD_CHATS_QUERY_KEY,
    queryFn: () => api.chatRecord.listChats(),
    retry: false,
  });
  const chat = id ? list.data?.chats?.find((c) => c.id === id) : undefined;
  const inCore = chat?.core === true;
  // Not a chat of the core: on to its own view (replace, so back skips this).
  const elsewhere = chat && !inCore ? todaysChatHref(chat) : null;
  useEffect(() => {
    if (elsewhere) router.replace(elsewhere);
  }, [elsewhere, router]);

  // The chat list marks this chat's row, and "last chat" comes back here.
  const agentId = chat?.legacyAgentId ?? null;
  const markOwn = inCore && !chat?.agentDefault ? chat!.id : null;
  useEffect(() => {
    if (!inCore) return;
    setOpenChat(markOwn);
    if (agentId) rememberChat({ kind: "agent", id: agentId });
    return () => setOpenChat(null);
  }, [inCore, markOwn, agentId]);

  if (!id) return <Notice testId="core-chat-not-found" text={t("notFound")} />;
  if (list.isPending) return <Notice testId="core-chat-loading" text={t("loading")} />;
  if (list.isError || list.data?.enabled === false) {
    return <Notice testId="core-chat-list-failed" text={t("listFailed")} onAgain={() => void list.refetch()} />;
  }
  // A chat made a moment ago may not be in the list the cache holds yet:
  // while the list is read again it is "opening", not "not here".
  if (!chat && list.isFetching) return <Notice testId="core-chat-loading" text={t("loading")} />;
  if (!chat) return <Notice testId="core-chat-not-found" text={t("notFound")} />;
  if (!inCore) {
    return elsewhere ? <Notice testId="core-chat-loading" text={t("loading")} /> : <Notice testId="core-chat-no-place" text={t("noPlace")} />;
  }
  // No line of our own while the core is off: the view says it under its
  // header (the entries come with state.paused) and closes sending.
  return (
    <div className="flex flex-1 min-h-0 flex-col">
      <div className="flex-1 min-h-0">
        <ConversationView
          chatId={chat.id}
          onBack={() => router.push(ALL_CHATS_HREF)}
          onOpenChat={(next) => router.push(coreViewHref(next))}
        />
      </div>
    </div>
  );
}

export default function CoreChatPage() {
  return (
    // Edge to edge beside the sidebar: the view brings its own header and
    // composer (AppShell `bleed`).
    <AppShell fullHeight mobileHideAppBar skipToComposer bleed>
      <Suspense>
        <CoreChat />
      </Suspense>
    </AppShell>
  );
}
