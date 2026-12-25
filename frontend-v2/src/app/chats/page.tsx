"use client";

/**
 * `/chats` — the chats list as a page of its own (operator template
 * 24.12.2026, `navigation/neu-handy-liste.png`). On the phone it is the home
 * of the app and the page beneath a chat opened from this list or from outside
 * the app (a link, a typed address): the chat's back arrow and the system's
 * edge swipe (browser back, which no script can stop inside an installed web
 * app) land here, never on the old sessions page. A chat opened by a link from
 * inside the app goes back to the page it came from.
 *
 * Head: the menu button (the sheet with every page; the edge swipe opens the
 * same sheet here), the title, search and new chat. Then the list.
 * On the desktop the same list stands in the left column; the room beside it
 * only says to pick one.
 */
import { Plus, Search } from "lucide-react";
import Link from "next/link";
import { useTranslations } from "next-intl";
import AppShell from "@/components/layout/AppShell";
import { ChatList, NEW_CHAT_HREF } from "@/components/layout/ChatList";
import { JobsBlock } from "@/components/layout/JobsBlock";
import { HEAD_ACTION, PhoneHead } from "@/components/layout/PhoneHead";
import { useAppStore } from "@/lib/store";

function ChatsPage() {
  const t = useTranslations("cockpit");
  const tShell = useTranslations("shell");
  const setCommandPaletteOpen = useAppStore((s) => s.setCommandPaletteOpen);
  return (
    <>
      {/* The template's near-black (Style A background) under head, list and
          jobs; the status strip above takes it too (globals.css). */}
      <div className="ui-scope md:hidden flex flex-col flex-1 min-h-0 bg-ui-background" data-chats-page data-testid="chats-page">
        <PhoneHead
          testId="chats-head"
          title={t("chatList")}
          actions={
            <>
              <button
                type="button"
                onClick={() => setCommandPaletteOpen(true)}
                aria-label={tShell("search")}
                data-testid="chats-search"
                className={HEAD_ACTION}
              >
                <Search size={20} strokeWidth={1.75} aria-hidden />
              </button>
              <Link href={NEW_CHAT_HREF} aria-label={t("newChat")} data-testid="chats-new" className={`${HEAD_ACTION} text-ui-foreground`}>
                <Plus size={20} strokeWidth={1.75} aria-hidden />
              </Link>
            </>
          }
        />
        <div className="ui-scope flex-1 min-h-0 overflow-y-auto px-2 [scrollbar-width:none]" data-testid="chats-scroll">
          <ChatList />
        </div>
        <div className="pb-safe-bottom">
          <JobsBlock />
        </div>
      </div>
      <div className="hidden md:flex flex-1 items-center justify-center px-8">
        <p className="text-sm text-ui-muted-foreground" data-testid="chats-pick-one">
          {t("chatsPickOne")}
        </p>
      </div>
    </>
  );
}

export default function Page() {
  return (
    <AppShell fullHeight bleed mobileHideAppBar>
      <ChatsPage />
    </AppShell>
  );
}
