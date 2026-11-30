"use client";

import { useEffect, useState } from "react";
import Link from "next/link";
import { usePathname } from "next/navigation";
import { useTranslations } from "next-intl";
import { LayoutGrid, Search } from "lucide-react";
import { useAppStore } from "@/lib/store";
import { C, P2 } from "@/lib/colors";
import { activeTabFor, chatTabHref, MORE_HREF, TAB_HREFS, TAB_ICONS, TAB_LABEL_KEYS, TAB_ORDER } from "@/lib/mobileNav";
import { badgeLabel } from "@/lib/inbox";
import { useWaitingCount } from "@/hooks/useWaitingCount";
import { NavVoiceButton } from "@/components/voice/live/NavVoiceButton";
import { ChatList, NewChatLink } from "./ChatList";
import { useRecentChats } from "./MobileTabBar";
import SidebarFooter from "./SidebarFooter";
import { BRAND, wordmarkParts } from "@/lib/brand";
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

// Wordmark — one rule for the desktop column and the phone app bar
// (lib/brand.ts: a domain ending like ".ai" is dropped).
const { main: BRAND_MAIN, accent: BRAND_ACCENT } = wordmarkParts(BRAND);

export { MORE_HREF };

/**
 * ChatSidebar — the desktop's one column (operator decision 2026-11-18,
 * variant C + A on the desktop): the same chat list as the phone drawer,
 * always visible. On top New chat and search, then Chat · Models · Knowledge
 * and More (every other page) — above the list since 29.11.2026, like a
 * desktop chat app; only the list scrolls. Settings sits in the last row with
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
  const active = activeTabFor(pathname);
  const moreOn = pathname === MORE_HREF;
  // Inbox "For you" plus a red journey run — the same sum as the inbox tab.
  const count = useWaitingCount();
  const recent = useRecentChats();
  const badge = badgeLabel(count);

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
    <div className="relative flex h-full shrink-0">
      <aside
        data-testid="chat-sidebar"
        aria-label={t("chatList")}
        className="flex flex-col h-full rounded-xl overflow-hidden"
        style={{ width, background: "var(--color-p2-pan)", border: "1px solid var(--color-p2-line2)" }}
      >
        <div className="flex items-center justify-between gap-2 px-4 pt-4 pb-3 shrink-0">
          <Link
            href="/"
            className="flex items-center h-9 text-base font-bold"
            style={{ color: "var(--color-p2-txt)", fontFamily: "var(--font-p2-display)" }}
          >
            {BRAND_MAIN}
            {BRAND_ACCENT && <span style={{ color: P2.amb }}>{BRAND_ACCENT}</span>}
          </Link>
          <NavVoiceButton size={30} variant="sidebar" enforceTouchTarget={false} />
        </div>

        {/* Top, like a desktop chat app (operator request 29.11.2026):
            New chat, search (⌘K reaches every page and action), then the
            menu. Only the chat list below scrolls. */}
        <div className="shrink-0 px-2 pb-2 flex flex-col gap-1">
          <NewChatLink />
          <button
            type="button"
            data-testid="chat-sidebar-search"
            onClick={() => setCommandPaletteOpen(true)}
            className="w-full flex items-center gap-3 min-h-10 px-3 rounded-lg text-sm cursor-pointer transition-colors hover:bg-[var(--color-bg-hover)]"
            style={{ color: C.textMuted }}
          >
            <Search size={17} strokeWidth={1.75} aria-hidden />
            <span className="flex-1 text-left">{tShell("search")}</span>
            <kbd className="text-xs font-mono" style={{ color: C.textMuted }}>
              ⌘K
            </kbd>
          </button>
        </div>

        <nav aria-label={t("mainNav")} className="shrink-0 px-2 pb-2 flex flex-col" style={{ borderBottom: "1px solid var(--color-p2-line2)" }}>
          {TAB_ORDER.map((key) => {
            const Icon = TAB_ICONS[key];
            const on = active === key;
            const rowBadge = key === "chat" ? badge : null;
            return (
              <Link
                key={key}
                href={key === "chat" ? chatTabHref(recent) : TAB_HREFS[key]}
                data-tab={key}
                aria-current={on ? "page" : undefined}
                className="flex items-center gap-3 min-h-10 px-3 rounded-lg text-sm transition-colors hover:bg-[var(--color-bg-hover)]"
                style={{
                  color: on ? C.textPrimary : C.textSecondary,
                  fontWeight: on ? 500 : 400,
                  ...(on ? { background: C.accentSubtle } : null),
                }}
              >
                <Icon size={17} strokeWidth={on ? 2 : 1.75} aria-hidden />
                <span className="flex-1">{t(TAB_LABEL_KEYS[key])}</span>
                {rowBadge && (
                  <span
                    data-testid="chat-sidebar-badge"
                    aria-label={t("chatWaiting", { count })}
                    className="text-xs tabular-nums"
                    style={{ color: C.textMuted }}
                  >
                    {rowBadge}
                  </span>
                )}
              </Link>
            );
          })}
          <Link
            href={MORE_HREF}
            aria-current={moreOn ? "page" : undefined}
            className="flex items-center gap-3 min-h-10 px-3 rounded-lg text-sm transition-colors hover:bg-[var(--color-bg-hover)]"
            style={{
              // Lit like a tab row on /more; otherwise the quieter foot link.
              color: moreOn ? C.textPrimary : C.textMuted,
              fontWeight: moreOn ? 500 : 400,
              ...(moreOn ? { background: C.accentSubtle } : null),
            }}
          >
            <LayoutGrid size={17} strokeWidth={moreOn ? 2 : 1.75} aria-hidden />
            {t("more")}
          </Link>
        </nav>

        <div data-testid="chat-sidebar-scroll" className="fade-bottom flex-1 min-h-0 overflow-y-auto px-2 pt-2">
          <ChatList />
        </div>

        <div className="shrink-0 px-3 pb-3">
          <SidebarFooter collapsible={false} />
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
        lineClassName="inset-y-6 right-1 w-0.5 translate-x-1/2 rounded-full bg-transparent group-hover:bg-[var(--color-border-accent)] group-focus-visible:bg-[var(--color-accent)] group-active:bg-[var(--color-accent)]"
      />
    </div>
  );
}
