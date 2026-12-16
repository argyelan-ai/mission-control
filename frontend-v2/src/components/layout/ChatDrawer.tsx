"use client";

import { useEffect, useRef } from "react";
import { useTranslations } from "next-intl";
import { AnimatePresence, motion, useReducedMotion } from "framer-motion";
import { AudioLines, PanelLeft, Search, Settings } from "lucide-react";
import { alpha, C } from "@/lib/colors";
import { useAppStore } from "@/lib/store";
import { useWaitingCount } from "@/hooks/useWaitingCount";
import { useVoiceContext } from "@/components/voice/VoiceWidget";
import Link from "next/link";
import { ChatList, NewChatPlus } from "./ChatList";
import { MainNavTiles } from "./MainNavRows";
import { useMobileNav, useMobileNavOptional } from "./MobileNav";
import { useChatDrawerStore } from "@/lib/chatDrawerStore";
import { useSwipeToClose } from "@/hooks/useDrawerSwipe";

/** The sidebar icon that opens the drawer — chat header and app bar alike.
 *  Visible circle 36 px, finger target 44 px (K11).
 *
 *  Since the phone lost its bottom dock (operator decision 04.12.2026) this
 *  is the only way into the menu, so it carries a small accent dot while
 *  something waits on the operator — the number itself sits on the drawer's
 *  Chat row (MainNavRows), the dot only says "look inside". */
export function DrawerButton({ className = "" }: { className?: string }) {
  const nav = useMobileNavOptional();
  if (!nav) return null;
  return <DrawerButtonInner className={className} open={nav.drawerOpen} onOpen={() => nav.setDrawerOpen(true)} />;
}

function DrawerButtonInner({ className, open, onOpen }: { className: string; open: boolean; onOpen: () => void }) {
  const t = useTranslations("cockpit");
  const count = useWaitingCount();
  // While this icon is on screen, the edge swipe opens the same drawer
  // (hooks/useDrawerSwipe.ts) — one way in, whether tapped or swiped.
  useEffect(() => useChatDrawerStore.getState().registerMenuButton(), []);
  return (
    <button
      type="button"
      onClick={onOpen}
      aria-label={count > 0 ? `${t("openChats")}, ${t("chatWaiting", { count })}` : t("openChats")}
      aria-expanded={open}
      aria-controls="chat-drawer"
      data-testid="drawer-button"
      className={`relative flex items-center justify-center w-11 h-11 shrink-0 cursor-pointer ${className}`}
      style={{ color: C.textSecondary }}
    >
      <PanelLeft size={20} strokeWidth={1.75} aria-hidden />
      {count > 0 && (
        <span
          data-testid="drawer-button-dot"
          aria-hidden
          className="absolute top-2 right-2 w-2 h-2 rounded-full"
          style={{ background: C.accent, boxShadow: "0 0 0 2px var(--color-p2-pan)" }}
        />
      )}
    </button>
  );
}

/**
 * ChatDrawer — the phone's chat menu (variant A, operator decision
 * 2026-11-18): slides in from the left over the chat. On top a search field
 * with the round Jarvis and Settings buttons next to it, then the user's main
 * pages + More as tiles (MainNavTiles — the same entries as the desktop
 * column, Chat with the waiting count), then the chats by section with "+"
 * for a new chat on the first section label — the only part that scrolls (menu on top since
 * 29.11.2026, like a desktop chat app; tiles instead of rows since
 * 08.12.2026, variant A, so six pinned pages no longer squeeze the list). Since 04.12.2026 it is the phone's
 * only menu: the bottom dock is gone (operator decision). Closes on a
 * pick, on the scrim, on Esc, on a swipe to the left and on any route change
 * (MobileNavProvider). A swipe from the left edge opens it like the sidebar
 * icon does (hooks/useDrawerSwipe.ts).
 * Desktop never shows it — the same list stands in the left column there.
 */
export function ChatDrawer() {
  const t = useTranslations("cockpit");
  const tShell = useTranslations("shell");
  const setCommandPaletteOpen = useAppStore((s) => s.setCommandPaletteOpen);
  const voice = useVoiceContext();
  const { drawerOpen, setDrawerOpen, dismissDrawer } = useMobileNav();
  const reduce = useReducedMotion();
  // A pick (a row, a tile, search, Jarvis) closes; the scrim, Esc and a swipe
  // to the left dismiss — see MobileNavProvider.dismissDrawer.
  const close = () => setDrawerOpen(false);
  const panelRef = useRef<HTMLDivElement>(null);
  const layerRef = useRef<HTMLDivElement>(null);
  useSwipeToClose(layerRef, drawerOpen, dismissDrawer);

  // Focus (shell review D1): into the drawer on open, kept inside while it is
  // open (Tab cycles), back to whatever opened it on close — a modal dialog
  // must not let Tab wander into the chat behind the scrim.
  useEffect(() => {
    if (!drawerOpen) return;
    const opener = document.activeElement as HTMLElement | null;
    const focusables = () =>
      [...(panelRef.current?.querySelectorAll<HTMLElement>("a[href], button:not([disabled])") ?? [])];
    // The dialog itself takes focus (not "New chat": a ring around the first
    // button read as a selection in the operator's picture); Tab goes on
    // from there into the list.
    panelRef.current?.focus();
    const onKey = (e: KeyboardEvent) => {
      if (e.key !== "Tab") return;
      const list = focusables();
      if (list.length === 0) return;
      const first = list[0];
      const last = list[list.length - 1];
      if (document.activeElement === panelRef.current) {
        e.preventDefault();
        (e.shiftKey ? last : first).focus();
      } else if (e.shiftKey && document.activeElement === first) {
        e.preventDefault();
        last.focus();
      } else if (!e.shiftKey && document.activeElement === last) {
        e.preventDefault();
        first.focus();
      }
    };
    document.addEventListener("keydown", onKey);
    return () => {
      document.removeEventListener("keydown", onKey);
      opener?.focus?.();
    };
  }, [drawerOpen]);

  return (
    <AnimatePresence>
      {drawerOpen && (
        <div ref={layerRef} className="md:hidden fixed inset-0 z-50" data-testid="chat-drawer-layer">
          <motion.button
            type="button"
            aria-label={t("closeChats")}
            onClick={dismissDrawer}
            className="absolute inset-0 cursor-pointer"
            style={{ background: alpha(C.scrim, 0.75) }}
            initial={{ opacity: 0 }}
            animate={{ opacity: 1 }}
            exit={{ opacity: 0 }}
            transition={{ duration: reduce ? 0 : 0.2 }}
          />
          <motion.div
            ref={panelRef}
            id="chat-drawer"
            tabIndex={-1}
            role="dialog"
            aria-modal="true"
            aria-label={t("chatList")}
            data-testid="chat-drawer"
            className="absolute inset-y-0 left-0 flex flex-col w-[85%] max-w-sm pt-island pb-safe-bottom"
            // The panel holds focus only as a starting point for Tab — no ring around
            // the whole drawer (the global focus-visible rule would draw one).
            style={{ background: "var(--color-p2-pan)", borderRight: "1px solid var(--color-p2-line2)", boxShadow: "var(--shadow-elevated)", outline: "none" }}
            initial={{ x: "-100%" }}
            animate={{ x: 0 }}
            exit={{ x: "-100%" }}
            transition={{ duration: reduce ? 0 : 0.25, ease: [0.16, 1, 0.3, 1] }}
          >
            {/* Top: the search field (opens the search full screen) and
                Jarvis — the LiveKit voice assistant, started like the
                search's "Jarvis" item — and the Settings gear; the drawer
                closes underneath. Then the menu as tiles. None of it
                scrolls; the "+" for a new chat sits on the list's first
                section label. */}
            <div className="shrink-0 px-3 pt-3 flex flex-col">
              <div className="flex items-center gap-2">
                <button
                  type="button"
                  onClick={() => {
                    close();
                    setCommandPaletteOpen(true);
                  }}
                  data-testid="drawer-search"
                  className="flex flex-1 min-w-0 items-center gap-2 h-11 px-3 rounded-full text-sm cursor-pointer transition-colors hover:bg-[var(--color-bg-hover)]"
                  style={{ color: C.textMuted, background: C.bgSurface, border: `1px solid ${C.border}` }}
                >
                  <Search size={18} strokeWidth={1.75} aria-hidden style={{ color: C.textSecondary }} />
                  <span className="truncate">{tShell("search")}</span>
                </button>
                <button
                  type="button"
                  onClick={() => {
                    close();
                    voice.toggleButton();
                  }}
                  aria-label={t("talkToJarvis")}
                  data-testid="drawer-jarvis"
                  className="flex items-center justify-center w-11 h-11 shrink-0 rounded-full cursor-pointer transition-colors hover:bg-[var(--color-bg-hover)]"
                  style={{ color: C.textSecondary, background: C.bgSurface, border: `1px solid ${C.border}` }}
                >
                  <AudioLines size={20} strokeWidth={1.75} aria-hidden />
                </button>
                <Link
                  href="/settings"
                  onClick={close}
                  aria-label={t("settings")}
                  data-testid="drawer-settings"
                  className="flex items-center justify-center w-11 h-11 shrink-0 rounded-full transition-colors hover:bg-[var(--color-bg-hover)]"
                  style={{ color: C.textSecondary, background: C.bgSurface, border: `1px solid ${C.border}` }}
                >
                  <Settings size={20} strokeWidth={1.75} aria-hidden />
                </Link>
              </div>
              <nav
                aria-label={t("mainNav")}
                className="pt-3 pb-3"
                style={{ borderBottom: "1px solid var(--color-p2-line2)" }}
              >
                <MainNavTiles onNavigate={close} />
              </nav>
            </div>
            <div className="flex-1 min-h-0 overflow-y-auto px-3 pt-2 pb-3">
              <ChatList onNavigate={close} headerAction={<NewChatPlus onNavigate={close} />} />
            </div>
          </motion.div>
        </div>
      )}
    </AnimatePresence>
  );
}
