"use client";

/**
 * `/chat?id=<chat id>` — one chat in the chat view of the core (ADR-117).
 * Only a chat in the chat core opens here; the record's list says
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
import { Suspense, useEffect, useRef, useState } from "react";
import { useQuery } from "@tanstack/react-query";
import { useTranslations } from "next-intl";
import AppShell from "@/components/layout/AppShell";
import { api, type RecordChat } from "@/lib/api";
import { ChatDoorNotice as Notice } from "@/components/chat/ChatDoorNotice";
import { coreViewHref, todaysChatHref } from "@/lib/chatDoor";
import { rememberChat } from "@/lib/recentChats";
import { CHATS_HREF, CHAT_ENTRY_PARAM, appPageBehind, cameFromChatList, dropRoute, isPhoneViewport, noteRoute, standOnList, takeDirectLoad } from "@/lib/chatHistory";
import { setOpenChat, useChatList } from "@/components/layout/useChatList";
import { ChatMoreMenu } from "@/components/layout/ChatMoreMenu";
import { usePhone } from "@/components/foundation/Overlay";
import { RECORD_CHATS_QUERY_KEY } from "@/hooks/useChatSwitch";

// The unsent messages of this device are read at the first render: browser only.
const ConversationView = dynamic(
  () => import("@/components/conversation/ConversationView").then((m) => m.ConversationView),
  { ssr: false },
);

/** The header menu is the phone's: the desktop has the chat list's own row menu beside the chat. */
function PhoneOnly({ children }: { children: React.ReactNode }) {
  return usePhone() ? <>{children}</> : null;
}

function CoreChat() {
  const t = useTranslations("chatView");
  const params = useSearchParams();
  const id = params.get("id");
  const msg = params.get("msg");
  const entering = params.get(CHAT_ENTRY_PARAM) === "1";
  const router = useRouter();

  // History, as on the sessions page (lib/chatHistory.ts): the chats list is
  // the entry behind an open chat. Opened from the list it already is; entered
  // from outside (a link with the marker, or a typed/bookmarked address) the
  // phone puts the list in beneath it, and the desktop only drops the marker.
  const listBehind = useRef(false);
  // A page of the app is behind this chat (a link inside the app): back
  // returns there, where the person came from.
  const appBehind = useRef(false);
  const arrived = useRef<string | null>(null);
  useEffect(() => {
    if (!id) return;
    // Once per arrival: the same address seen again (a re-render) is no new one.
    const arrival = `${id}|${entering}|${msg ?? ""}`;
    if (arrived.current === arrival) return;
    arrived.current = arrival;
    const noted = `/chat?${params}`;
    noteRoute(noted);
    const fromList = cameFromChatList();
    if (fromList) listBehind.current = true;
    appBehind.current = appPageBehind(noted);
    const direct = takeDirectLoad();
    if (!entering && !direct) return;
    // The address with the marker is replaced: it is no page behind this one.
    dropRoute(noted);
    const here = msg ? `${coreViewHref(id)}&msg=${encodeURIComponent(msg)}` : coreViewHref(id);
    // The list goes beneath only when nothing of the app is behind (a link
    // from outside, a typed address, a start that brought this page back).
    if (isPhoneViewport() && !fromList && !appBehind.current) {
      // The new chats list (`/chats`), never the old sessions page: the
      // phone's edge swipe is the browser's back, and inside an installed web
      // app no script can stop it — so the page beneath must be the right one.
      // Written beneath without showing it (no frame of the list in between).
      listBehind.current = true;
      standOnList(here);
      return;
    }
    if (entering) router.replace(here);
    // Only the address decides; `params` follows it.
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [id, entering, msg, router]);
  // Back: to the list behind (like the swipe) or the app page the person came
  // from; with nothing behind, the list in its place — never a list pushed on
  // top of the chat (chat/list/chat ping-pong).
  const back = () =>
    listBehind.current || appBehind.current || cameFromChatList() ? router.back() : router.replace(CHATS_HREF);
  const list = useQuery({
    queryKey: RECORD_CHATS_QUERY_KEY,
    queryFn: () => api.chatRecord.listChats(),
    retry: false,
  });
  const found = id ? list.data?.chats?.find((c) => c.id === id) : undefined;
  // The chat list's own words for this chat: the header says the same.
  const tCockpit = useTranslations("cockpit");
  const sections = useChatList();
  const entry = id ? [...sections.waiting, ...sections.today, ...sections.earlier].find((e) => e.chatId === id) : undefined;
  const listedAs = entry ? (entry.ordinal ? tCockpit("furtherChat", { name: entry.title, n: entry.ordinal }) : entry.title) : undefined;
  // Once found in the core, the chat stays open here, whatever the list says
  // later (a failed re-read on return to the window, a moment it is missing):
  // the view itself says when it is gone. Set during render, so the view
  // never unmounts in between.
  const [kept, setKept] = useState<RecordChat | null>(null);
  if (found?.core === true && found !== kept) setKept(found);
  const chat = found?.core === true ? found : kept?.id === id ? kept : found;
  const inCore = chat?.core === true;
  // Not a chat of the core: on to its own view (replace, so back skips this).
  // Only on a fresh answer: a cached `core: false` while the list is read
  // again may be a chat that moved into the core a moment ago.
  const elsewhere = chat && !inCore && !list.isFetching ? todaysChatHref(chat) : null;
  useEffect(() => {
    if (elsewhere) router.replace(elsewhere);
  }, [elsewhere, router]);

  // The chat list marks this chat's row, and "last chat" comes back here.
  const agentId = chat?.legacyAgentId ?? null;
  // Where the list holds the core's chats, an agent's own chat is a row like
  // any other; the old list has it as the agent's row.
  const markOwn = inCore && (list.data?.coreOn === true || !chat?.agentDefault) ? chat!.id : null;
  useEffect(() => {
    if (!inCore) return;
    setOpenChat(markOwn);
    if (agentId) rememberChat({ kind: "agent", id: agentId });
    return () => setOpenChat(null);
  }, [inCore, markOwn, agentId]);

  if (!id) return <Notice testId="core-chat-not-found" text={t("notFound")} />;
  if (!inCore && list.isPending) return <Notice testId="core-chat-loading" text={t("loading")} />;
  // Only without a list: a failed re-read keeps the list it had.
  if (!inCore && ((list.isError && !list.data) || list.data?.enabled === false)) {
    return <Notice testId="core-chat-list-failed" text={t("listFailed")} onAgain={() => void list.refetch()} />;
  }
  // A chat made a moment ago may not be in the list the cache holds yet:
  // while the list is read again it is "opening", not "not here".
  if (!chat && list.isFetching) return <Notice testId="core-chat-loading" text={t("loading")} />;
  if (!chat) return <Notice testId="core-chat-not-found" text={t("notFound")} />;
  if (!inCore) {
    return elsewhere || list.isFetching ? <Notice testId="core-chat-loading" text={t("loading")} /> : <Notice testId="core-chat-no-place" text={t("noPlace")} />;
  }
  // No line of our own while the core is off: the view says it under its
  // header (the entries come with state.paused) and closes sending.
  return (
    <div className="flex flex-1 min-h-0 flex-col">
      <div className="flex-1 min-h-0">
        <ConversationView
          chatId={chat.id}
          listedAs={listedAs}
          onBack={back}
          actions={entry ? <PhoneOnly><ChatMoreMenu entry={entry} /></PhoneOnly> : undefined}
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
