"use client";

import { createContext, useCallback, useContext, useEffect, useMemo, useState } from "react";
import { usePathname, useRouter } from "next/navigation";
import Link from "next/link";
import { NavVoiceButton } from "@/components/voice/live/NavVoiceButton";
import { DrawerButton } from "./ChatDrawer";
import { useTranslations } from "next-intl";
import { C, P2 } from "@/lib/colors";
import { useBodyScrollLock } from "@/hooks/useBodyScrollLock";
import { useEscapeKey } from "@/hooks/useEscapeKey";
import { BRAND, wordmarkParts } from "@/lib/brand";
import { useChatDrawerStore } from "@/lib/chatDrawerStore";
import { useEdgeSwipeToOpen } from "@/hooks/useDrawerSwipe";

// Wordmark — one rule for the desktop column and the phone app bar
// (lib/brand.ts: a domain ending like ".ai" is dropped).
const { main: BRAND_MAIN, accent: BRAND_ACCENT } = wordmarkParts(BRAND);

/* ────────────────────────────────────────────────────────────────
   Shared state of the phone navigation.

   Since 2026-11-18 (operator decision, variant C + menu from A) the
   chat drawer (ChatDrawer.tsx) is the phone menu: chats, below them models ·
   knowledge · settings. The ⊕ sheet (QuickSheet.tsx) no longer hooks into the shell;
   its state stays here until it is removed with evidence.
   ──────────────────────────────────────────────────────────────── */
export type QuickLevel = "root" | "pages";

type MobileNavState = {
  /** The ⊕ menu sheet (components/layout/QuickSheet.tsx). */
  quickOpen: boolean;
  setQuickOpen: (v: boolean) => void;
  /** Which level of the sheet shows. Every open starts at "root". */
  quickLevel: QuickLevel;
  setQuickLevel: (v: QuickLevel) => void;
  /** The chat drawer (components/layout/ChatDrawer.tsx), opened by the
   *  sidebar icon in the chat header and in the app bar. */
  drawerOpen: boolean;
  setDrawerOpen: (v: boolean) => void;
  /** Close the drawer without a pick (scrim, Esc, swipe to the left). Where
   *  the drawer stood in for the chats list behind a chat (the phone's back
   *  swipe), this goes forward to that chat again. */
  dismissDrawer: () => void;
};

const MobileNavContext = createContext<MobileNavState | null>(null);

export function MobileNavProvider({ children }: { children: React.ReactNode }) {
  const [quickOpen, setQuickOpenRaw] = useState(false);
  const [quickLevel, setQuickLevel] = useState<QuickLevel>("root");
  // The drawer's state lives in lib/chatDrawerStore.ts — one source the
  // sessions page can reach too (it renders this shell itself).
  const drawerOpen = useChatDrawerStore((s) => s.open);
  const setDrawerOpen = useChatDrawerStore((s) => s.setOpen);
  const pathname = usePathname();
  const router = useRouter();

  const dismissDrawer = useCallback(() => {
    const returnTo = useChatDrawerStore.getState().dismiss();
    if (returnTo) router.push(returnTo, { scroll: false });
  }, [router]);

  // Every shell starts and leaves with the drawer closed (the store
  // outlives it).
  useEffect(() => {
    useChatDrawerStore.getState().reset();
    return () => useChatDrawerStore.getState().reset();
  }, []);

  // A swipe from the left edge opens the drawer — where the page shows its
  // sidebar icon (lib/drawerGesture.ts).
  useEdgeSwipeToOpen();

  // Opening always lands on level 1; closing forgets level 2.
  const setQuickOpen = useCallback((v: boolean) => {
    setQuickOpenRaw(v);
    if (!v) setQuickLevel("root");
  }, []);

  // Close on route change
  useEffect(() => {
    setQuickOpenRaw(false);
    setQuickLevel("root");
    setDrawerOpen(false);
  }, [pathname, setDrawerOpen]);

  // Prevent body scroll while the sheet is up — iOS-fest via Fixed-Position-Technik (MOBILE-SPEC M4)
  // The drawer exists only below md. Widening the window with it open would
  // leave an invisible drawer holding the scroll lock (shell review A4).
  useEffect(() => {
    if (!drawerOpen || typeof window === "undefined" || !window.matchMedia) return;
    const mq = window.matchMedia("(min-width: 768px)");
    const onChange = () => {
      if (mq.matches) setDrawerOpen(false);
    };
    onChange();
    mq.addEventListener?.("change", onChange);
    return () => mq.removeEventListener?.("change", onChange);
  }, [drawerOpen, setDrawerOpen]);

  useBodyScrollLock(quickOpen || drawerOpen);
  useEscapeKey(dismissDrawer, drawerOpen);

  // Esc = one step back: level 2 → level 1, level 1 → closed (panel register rule 4).
  useEscapeKey(() => {
    if (quickLevel === "pages") setQuickLevel("root");
    else setQuickOpen(false);
  }, quickOpen);

  const value = useMemo(
    () => ({ quickOpen, setQuickOpen, quickLevel, setQuickLevel, drawerOpen, setDrawerOpen, dismissDrawer }),
    [quickOpen, setQuickOpen, quickLevel, drawerOpen, setDrawerOpen, dismissDrawer],
  );

  return <MobileNavContext.Provider value={value}>{children}</MobileNavContext.Provider>;
}

/** Same state, or null outside the shell (a component rendered on its own,
 *  e.g. in a test) — for parts that simply step aside there. */
export function useMobileNavOptional(): MobileNavState | null {
  return useContext(MobileNavContext);
}

export function useMobileNav(): MobileNavState {
  const ctx = useContext(MobileNavContext);
  if (!ctx) {
    throw new Error("useMobileNav must be used inside <MobileNavProvider>");
  }
  return ctx;
}

/**
 * MobileNav — the phone's top app bar on every page but the chat. Left: the
 * chat drawer's sidebar icon, then either the page title (pages of the three
 * tabs — the bar then reads like the chat header: icon · title · action) or
 * the wordmark (→ the last chat). Right: the page's action, else voice.
 * Stays `fixed` (an overlay-like bar above the scrolling content).
 */
export default function MobileNav({
  showBar = true,
  title,
  action,
}: {
  /** false = a screen with its own top bar (task detail on the phone) hides
   *  the wordmark bar. */
  showBar?: boolean;
  /** Page title in the bar, styled like the chat header's title. */
  title?: string;
  /** The page's one action in the bar (K4: at most one next to the icon). */
  action?: React.ReactNode;
} = {}) {
  const t = useTranslations("cockpit");
  if (!showBar) return null;
  return (
    <>
      {/* pt-island keeps content below the Dynamic Island; opaque instead of
          backdrop-blur (no iOS jank). */}
      <header
        data-testid="mobile-app-bar"
        className="fixed top-0 left-0 right-0 z-40 flex items-end justify-between px-4 md:hidden pt-island"
        style={{
          paddingBottom: "0.5rem",
          minHeight: "calc(env(safe-area-inset-top) + 3.5rem)",
          backgroundColor: "var(--color-p2-pan)",
          borderBottom: "1px solid var(--color-p2-line2)",
        }}
      >
        <div className="flex items-center -ml-3 min-w-0">
          <DrawerButton />
          {title ? (
            <h1
              data-testid="mobile-app-bar-title"
              className="text-base leading-tight font-semibold truncate"
              style={{ color: C.textPrimary }}
            >
              {title}
            </h1>
          ) : (
            <Link
              href="/"
              className="flex items-center h-11 cursor-pointer"
              aria-label={t("openLastChat")}
              style={{
                color: "var(--color-p2-txt)",
                fontFamily: "var(--font-p2-display)",
                fontWeight: 700,
                fontSize: "15px",
                letterSpacing: "0.02em",
              }}
            >
              {BRAND_MAIN}
              {BRAND_ACCENT && <span style={{ color: P2.amb }}>{BRAND_ACCENT}</span>}
            </Link>
          )}
        </div>

        <div className="flex items-center gap-2 shrink-0">
          {/* The page's action, else the lead agent's live voice (voice PR 5;
              Jarvis when that is off). */}
          {action ?? <NavVoiceButton size={40} variant="header" />}
        </div>
      </header>
    </>
  );
}
