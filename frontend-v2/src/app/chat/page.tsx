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
import Link from "next/link";
import { useRouter, useSearchParams } from "next/navigation";
import { Suspense, useEffect } from "react";
import { useQuery } from "@tanstack/react-query";
import { useTranslations } from "next-intl";
import AppShell from "@/components/layout/AppShell";
import { api } from "@/lib/api";
import { C } from "@/lib/colors";
import { ALL_CHATS_HREF } from "@/lib/chatLinks";
import { coreViewHref, todaysChatHref } from "@/lib/chatDoor";
import { rememberChat } from "@/lib/recentChats";
import { setOpenChat } from "@/components/layout/useChatList";
import { RECORD_CHATS_QUERY_KEY } from "@/hooks/useChatSwitch";

// The unsent messages of this device are read at the first render: browser only.
const ConversationView = dynamic(
  () => import("@/components/conversation/ConversationView").then((m) => m.ConversationView),
  { ssr: false },
);

/** A sentence instead of a chat, with the way to the list. */
function Notice({ text, onAgain, testId }: { text: string; onAgain?: () => void; testId: string }) {
  const t = useTranslations("chatView");
  return (
    <div data-testid={testId} role="status" className="flex flex-1 flex-col items-center justify-center gap-4 p-6 text-center">
      <p className="max-w-sm text-sm" style={{ color: C.textSecondary }}>
        {text}
      </p>
      <div className="flex items-center gap-2">
        {onAgain && (
          <button
            type="button"
            onClick={onAgain}
            className="min-h-touch rounded-md px-3 text-sm cursor-pointer transition-colors hover:bg-[var(--color-bg-hover)]"
            style={{ color: C.textPrimary, border: `1px solid ${C.border}` }}
          >
            {t("tryAgain")}
          </button>
        )}
        <Link
          href={ALL_CHATS_HREF}
          className="inline-flex items-center min-h-touch rounded-md px-3 text-sm transition-colors hover:bg-[var(--color-bg-hover)]"
          style={{ color: C.textSecondary }}
        >
          {t("toList")}
        </Link>
      </div>
    </div>
  );
}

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
  if (!chat) return <Notice testId="core-chat-not-found" text={t("notFound")} />;
  if (!inCore) {
    return elsewhere ? <Notice testId="core-chat-loading" text={t("loading")} /> : <Notice testId="core-chat-no-place" text={t("noPlace")} />;
  }
  const paused = list.data?.coreOn === false || chat.paused === true;
  return (
    <div className="flex flex-1 min-h-0 flex-col">
      {paused && (
        <p
          data-testid="core-chat-paused"
          role="status"
          className="shrink-0 px-4 py-2 text-sm"
          style={{ color: C.textSecondary, background: C.bgSurface, borderBottom: `1px solid ${C.border}` }}
        >
          {t("paused")}
        </p>
      )}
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
    <AppShell fullHeight mobileHideAppBar skipToComposer>
      {/* Full-bleed on the phone, like the sessions page's chat: the shell's
          padding is taken back below md. */}
      <div className="flex flex-col flex-1 min-h-0 overflow-hidden -mx-4 -mb-4 md:mx-0 md:mb-0">
        <Suspense>
          <CoreChat />
        </Suspense>
      </div>
    </AppShell>
  );
}
