"use client";

/**
 * `/chats` — the phone's one overview (operator picture 25.12.2026,
 * `navigation/eine-uebersicht`). Every page starts here and every back arrow
 * and system edge swipe (browser back, which no script can stop inside an
 * installed web app) lands here: a page and a chat opened from outside stand
 * on it (lib/chatHistory.ts). A chat opened by a link from inside the app goes
 * back to the page it came from, that page back to here.
 *
 * Head: the brand's name, search and new chat. Then one scroll area: the ways
 * (the user's main pages after Chat and More, which unfolds the rest in
 * place — MainNavRows, the desktop column's part), a thin line, the chats
 * (Needs you, Pinned, Today, Yesterday …) and the regular jobs as one quiet
 * block. Fixed at the bottom: Talk to Jarvis and Settings (OverviewFoot).
 * No tab bar, no floating menu.
 * On the desktop the same list stands in the left column; the room beside it
 * only says to pick one.
 */
import { Plus, Search } from "lucide-react";
import Link from "next/link";
import { useTranslations } from "next-intl";
import AppShell from "@/components/layout/AppShell";
import { ChatList, NEW_CHAT_HREF } from "@/components/layout/ChatList";
import { JobsBlock } from "@/components/layout/JobsBlock";
import { MainNavRows } from "@/components/layout/MainNavRows";
import { OverviewFoot } from "@/components/layout/OverviewFoot";
import { HEAD_ACTION, PhoneHead } from "@/components/layout/PhoneHead";
import { BRAND, brandName } from "@/lib/brand";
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
          back={false}
          title={brandName(BRAND)}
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
        {/* One scroll area between the head and the floor: the ways scroll
            away with the chats. */}
        <div className="ui-scope flex-1 min-h-0 overflow-y-auto [scrollbar-width:none]" data-testid="chats-scroll">
          <nav aria-label={t("mainNav")} data-testid="overview-ways" className="px-2">
            <MainNavRows phone withoutChats />
          </nav>
          <div aria-hidden data-testid="overview-line" className="mx-5 mt-2 border-t border-ui-border" />
          <div className="px-2">
            <ChatList />
          </div>
          <JobsBlock />
        </div>
        <OverviewFoot />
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
