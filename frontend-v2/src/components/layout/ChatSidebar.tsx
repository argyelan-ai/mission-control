"use client";

import { CHATS_HREF } from "@/lib/appStart";

import { useEffect, useState } from "react";
import Link from "next/link";
import { useTranslations } from "next-intl";
import { usePathname } from "next/navigation";
import { Plus, Search, Settings } from "lucide-react";
import { useAppStore } from "@/lib/store";
import { NavVoiceButton } from "@/components/voice/live/NavVoiceButton";
import { ChatList } from "./ChatList";
import { NEW_CHAT_HREF } from "@/lib/chatLinks";
import { MainNavRows } from "./MainNavRows";
import { JobsBlock } from "./JobsBlock";
import { BRAND, brandName } from "@/lib/brand";
import { ResizeSeparator } from "@/components/shared/ResizeSeparator";
import {
  SIDEBAR_DEFAULT,
  SIDEBAR_MIN,
  SIDEBAR_STEP,
  clampSidebarWidth,
  loadSidebarWidth,
  saveSidebarWidth,
  sidebarMaxWidth,
} from "@/lib/sidebarWidth";

/** A row of the column's top and foot (template 24.12.2026: 32 px, 13 px type, 16 px icons). */
export const SIDEBAR_ROW =
  "flex h-8 w-full items-center gap-2.5 rounded-md px-2 text-sm text-ui-muted-foreground transition-colors hover:bg-ui-muted hover:text-ui-foreground";

/**
 * ChatSidebar — the desktop's one column (operator decision 2026-11-18,
 * variant C + A on the desktop): the same chat list as the phone's overview
 * (`/chats`), always visible. On top New chat and search, then Chat · Models · Knowledge
 * and More (every other page, MainNavRows — the phone's overview shows the same
 * rows) — above the list since 29.11.2026, like a desktop chat app; only the
 * list scrolls. Settings sits in the last row with
 * the user. Replaces the page tree of Shell v4 in the shell; that sidebar
 * (Sidebar.tsx) stays in the code, unmounted.
 *
 * Its right edge is a drag handle (desktop only, like a desktop chat app):
 * 224–400 px, default 256, remembered per browser (lib/sidebarWidth.ts).
 * The shell renders this column only after the client-side auth check, so
 * the stored width is read in the first render — no jump, no hydration gap.
 */
export function ChatSidebar() {
  const t = useTranslations("cockpit");
  const tShell = useTranslations("shell");
  const setCommandPaletteOpen = useAppStore((s) => s.setCommandPaletteOpen);
  const pathname = usePathname() ?? "/";
  const settingsOn = pathname === "/settings" || pathname.startsWith("/settings/");

  // Width: the operator's choice (null = default), capped by the viewport.
  const [widthChoice, setWidthChoice] = useState<number | null>(() => loadSidebarWidth());
  const [viewport, setViewport] = useState(() => (typeof window === "undefined" ? 0 : window.innerWidth));
  useEffect(() => {
    const onResize = () => setViewport(window.innerWidth);
    window.addEventListener("resize", onResize);
    return () => window.removeEventListener("resize", onResize);
  }, []);
  const width = clampSidebarWidth(widthChoice ?? SIDEBAR_DEFAULT, viewport);

  return (
    <div className="ui-scope relative flex h-full shrink-0">
      <aside
        data-testid="chat-sidebar"
        aria-label={t("chatList")}
        // The darkest surface, edge to edge, one hairline to the page
        // (template 24.12.2026). Style A's scope: General Sans and its type scale.
        className="font-sans flex flex-col h-full overflow-hidden bg-ui-sidebar border-r border-ui-border pt-3 text-ui-foreground"
        style={{ width }}
      >
        <div className="flex items-center px-4 pb-2 shrink-0">
          <Link href={CHATS_HREF} data-testid="sidebar-wordmark" className="flex-1 text-sm font-semibold tracking-tight">
            {brandName(BRAND)}
          </Link>
          <NavVoiceButton size={32} variant="sidebar" enforceTouchTarget={false} />
        </div>

        {/* Top, like a desktop chat app: New chat, search (⌘K reaches every
            page and action), then the menu. Only the chat list scrolls. */}
        <div className="shrink-0 px-2">
          <Link href={NEW_CHAT_HREF} data-testid="chat-list-new" className={SIDEBAR_ROW}>
            <Plus size={16} strokeWidth={1.75} aria-hidden />
            {t("newChat")}
          </Link>
          <button
            type="button"
            data-testid="chat-sidebar-search"
            onClick={() => setCommandPaletteOpen(true)}
            className={`${SIDEBAR_ROW} cursor-pointer`}
          >
            <Search size={16} strokeWidth={1.75} aria-hidden />
            <span className="flex-1 text-left">{tShell("search")}</span>
            <kbd className="font-sans text-xs opacity-70">⌘K</kbd>
          </button>
          <nav aria-label={t("mainNav")} className="flex flex-col">
            {/* The main pages and More (MainNavRows); the chats are the list below. */}
            <MainNavRows withoutChats />
          </nav>
        </div>

        <div data-testid="chat-sidebar-scroll" className="fade-bottom flex-1 min-h-0 overflow-y-auto px-2 [scrollbar-width:none]">
          <ChatList />
        </div>

        <JobsBlock />

        {/* One row (template): who is signed in, health, theme and log out
            live on the settings page. */}
        <div className="shrink-0 border-t border-ui-border px-2 py-2">
          <Link
            href="/settings"
            data-testid="sidebar-settings"
            aria-current={settingsOn ? "page" : undefined}
            className={`${SIDEBAR_ROW} ${settingsOn ? "bg-ui-muted text-ui-foreground" : ""}`}
          >
            <Settings size={16} strokeWidth={1.75} aria-hidden />
            {t("settings")}
          </Link>
        </div>
      </aside>

      {/* The resize edge: an 8 px invisible hit area centred on the column's
          right border (half of it lies in the page's gutter, so the column's
          `overflow-hidden` cannot clip it). The 2 px line appears on hover and
          while dragging or focused; it stays off the rounded corners. */}
      <ResizeSeparator
        width={width}
        min={SIDEBAR_MIN}
        max={sidebarMaxWidth(viewport)}
        step={SIDEBAR_STEP}
        grows="right"
        label={tShell("resizeSidebar")}
        hint={tShell("resizeSidebarHint")}
        onResize={setWidthChoice}
        onCommit={saveSidebarWidth}
        onReset={() => {
          setWidthChoice(null);
          saveSidebarWidth(null);
        }}
        testId="sidebar-resize-handle"
        className="hidden md:block absolute inset-y-0 -right-1 z-10 w-2"
        lineClassName="inset-y-6 right-1 w-0.5 translate-x-1/2 rounded-full bg-transparent group-hover:bg-ui-ring group-focus-visible:bg-ui-primary group-active:bg-ui-primary"
      />
    </div>
  );
}
