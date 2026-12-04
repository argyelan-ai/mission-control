"use client";

import { useEffect, useState } from "react";
import { useRouter } from "next/navigation";
import { useTranslations } from "next-intl";
import { useAppStore } from "@/lib/store";
import { C } from "@/lib/colors";
import { useBoardsBootstrap } from "@/lib/boards";
import { api, getToken, getStoredUser, setStoredUser } from "@/lib/api";
import { SETUP_PATH, shouldRedirectToSetup } from "@/lib/firstRun";
import { AmbientBackground } from "./AmbientBackground";
import MobileNav, { MobileNavProvider } from "./MobileNav";
import { ChatDrawer } from "./ChatDrawer";
import { ChatSidebar } from "./ChatSidebar";
import CommandPalette from "@/components/shared/CommandPalette";
import ToastRenderer from "@/components/shared/ToastRenderer";
import { VoiceProvider, VoiceOverlay } from "@/components/voice/VoiceWidget";
import { FloatingVoiceCall } from "@/components/voice/live/VoiceLiveCall";
import { useKeyboardShortcuts } from "@/hooks/useKeyboardShortcuts";

// Refresh the signed-in user from the server once per page load. The stored
// copy only exists after a form login and goes stale when the role or name
// changes; without it the shell showed "?" / "—" and a guessed role.
let userRefreshed = false;

export default function AppShell({
  children,
  fullHeight = false,
  mobileChromeless = false,
  mobileHideAppBar = false,
  wide = false,
  mobileTitle,
  mobileAction,
  skipToComposer = false,
}: {
  children: React.ReactNode;
  /** Chat pages: a skip link "to the message input" as the first tab stop
   *  on the desktop — past the sidebar's chat list straight to the composer. */
  skipToComposer?: boolean;
  /** Phone: the page title in the app bar, read like the chat header (the
   *  three tab pages). The page then hides its own h1 below md. */
  mobileTitle?: string;
  /** Phone: the page's one action in the app bar, in place of voice. */
  mobileAction?: React.ReactNode;
  fullHeight?: boolean;
  /** Let the page use the whole width beside the sidebar instead of the
   *  centred 1600 px column. Only for pages that lay out their own panes and
   *  cap their own reading widths (Benchmark: list · result · rail). Every
   *  other page keeps the column, so their left edges stay where they are. */
  wide?: boolean;
  /** Auf dem Handy die App-Leiste zurücktreten lassen, weil der Bildschirm
   *  seine eigene Kopfzeile mitbringt (Aufgaben-Detail). (Eine untere
   *  Tab-Leiste gibt es seit 04.12.2026 nicht mehr, Operator-Entscheid.)
   *
   *  Vorher stapelten sich dort drei Leisten übereinander plus eine
   *  88-px-Polsterung, die nur die App-Leiste freihalten sollte — zusammen
   *  rund 140 px, auf einem Handy über ein Sechstel des Bildes. Die
   *  Claude-App macht es mit EINER Leiste, und der Chat-Kopf kann genau das
   *  sein: er trägt Zurück-Pfeil, Namen und Optionen bereits.
   *
   *  Der Preis ist bewusst in Kauf genommen (Operator-Entscheid 19.08.2026):
   *  Aus dem Chat kommt man nur über den Zurück-Pfeil in einen anderen
   *  Bereich — genauso wie in jeder Handy-App mit einer geschobenen Ansicht.
   *  Auf dem Desktop ändert sich nichts: dort trägt keine der beiden Leisten
   *  überhaupt etwas bei (`md:hidden`). */
  mobileChromeless?: boolean;
  /** Phone: only the top app bar steps aside — the screen brings its own
   *  head that carries the drawer's sidebar icon or a back link (chat
   *  header, benchmark result; DESIGN.md K12, a sticky bar never comes as a
   *  third bar). Only with `fullHeight`. Such a screen also owns its floor:
   *  the shell reserves no home-indicator strip below it (the chat's
   *  composer keeps `env(safe-area-inset-bottom)` itself). */
  mobileHideAppBar?: boolean;
}) {
  const router = useRouter();
  const tShell = useTranslations("shell");
  const { setCurrentUser } = useAppStore();
  const [authorized, setAuthorized] = useState(false);

  useKeyboardShortcuts();
  useBoardsBootstrap(authorized);

  // Auth guard
  useEffect(() => {
    const token = getToken();
    if (!token) {
      router.replace("/login");
      return;
    }

    const user = getStoredUser();
    if (user) {
      setCurrentUser(user);
    }

    setAuthorized(true);

    // A fresh install whose wizard is not finished yet: send the admin there
    // (once per page load — see lib/firstRun.ts). Without this a reload or a
    // second device after the registration landed on an empty Home.
    shouldRedirectToSetup().then((due) => {
      if (due) router.replace(SETUP_PATH);
    });

    if (!userRefreshed) {
      userRefreshed = true;
      Promise.resolve()
        .then(() => api.auth.me())
        .then((fresh) => {
          const next = { id: fresh.id, email: fresh.email, name: fresh.name, role: fresh.role };
          setStoredUser(next);
          setCurrentUser(next);
        })
        .catch(() => {
          // Offline / expired token: keep the stored copy; the next request's
          // 401 handling takes care of a dead session.
          userRefreshed = false;
        });
    }
  }, [router, setCurrentUser]);

  if (!authorized) {
    return (
      <div
        className="min-h-dvh flex items-center justify-center"
        style={{ backgroundColor: "var(--color-p2-bg)" }}
      >
        <div
          className="w-5 h-5 rounded-full border-2 border-t-transparent animate-spin"
          style={{ borderColor: "var(--color-p2-amb)", borderTopColor: "transparent" }}
        />
      </div>
    );
  }

  return (
    <VoiceProvider>
    <MobileNavProvider>
    <div
      className="flex overflow-hidden relative app-shell-height"
      style={{ backgroundColor: "var(--color-p2-bg)" }}
    >
      {/* Skip link (a11y): the first tab stop on a chat page. Invisible until
          focused, desktop only (the phone has no tab key to skip with). */}
      {skipToComposer && (
        <a
          href="#composer"
          onClick={(e) => {
            e.preventDefault();
            document
              .querySelector<HTMLTextAreaElement>('[data-testid="composer-dropzone"] textarea')
              ?.focus();
          }}
          className="sr-only max-md:hidden focus:not-sr-only focus:fixed focus:top-4 focus:left-4 focus:z-50 focus:px-4 focus:py-3 focus:rounded-md text-sm font-medium"
          style={{ background: C.accent, color: C.onAccent }}
        >
          {tShell("skipToComposer")}
        </a>
      )}

      <AmbientBackground />

      {/* Phone: top app bar (wordmark + voice) */}
      {!mobileChromeless && <MobileNav showBar={!mobileHideAppBar} title={mobileTitle} action={mobileAction} />}

      {/* Phone: the chat drawer — the one phone menu (operator decision
          2026-11-18, variant A's menu), opened by the sidebar icon in the
          chat header and in the app bar. md:hidden inside. */}
      <ChatDrawer />

      {/* Desktop: one column — the chats, then Chat · Models · Knowledge,
          More and the user (components/layout/ChatSidebar.tsx). The Shell v4
          page tree (Sidebar.tsx) left the shell; its pages sit in
          Settings › More. */}
      <div className="hidden md:flex h-full relative z-10 p-2 pr-0">
        <ChatSidebar />
      </div>

      {/* Main content area — deliberately NO z-index: a z-index here would
          open a stacking context and trap every page overlay (z-40/z-50)
          beneath the fixed mobile app bar (z-40). `relative` alone already
          paints it above the z-0 ambient background (later in tree order). */}
      <div className="flex flex-col flex-1 min-w-0 overflow-hidden relative">
        {fullHeight ? (
          // Full-height mode: no page scroll, but KEEP main-content-pt,
          // horizontal padding, AND the max-w-[1600px] mx-auto wrap so
          // child pages line up at the same left edge as the default
          // (scrolling) layout. The wrap also gives flex-col + flex-1 so
          // the graph canvas can partition the remaining vertical space.
          <main
            className={`flex-1 overflow-hidden flex flex-col main-content-pb ${
              // Phone: keep the home-indicator strip free (the bottom dock
              // did that until 04.12.2026) — unless the screen owns its floor
              // (chat: the composer pads the strip itself; a second
              // reservation would leave a gap under it).
              mobileChromeless || mobileHideAppBar ? "" : "main-content-pb-safe"
            } px-4 md:px-6 lg:px-8 ${
              // Die Polsterung MUSS mitverschwinden: sie hält nur die fixe
              // App-Leiste frei. Bliebe sie stehen, wäre statt der Leiste ein
              // gleich grosses Loch da — die Seite wäre kürzer statt höher.
              // `md:pt-6` hält den Desktop-Abstand, den main-content-pt dort
              // beisteuert (1.5rem), unverändert. Ein "pt-0" davor braucht es
              // nicht — Tailwinds Preflight setzt padding ohnehin auf 0.
              mobileChromeless || mobileHideAppBar ? "md:pt-6" : "main-content-pt"
            }`}
          >
            <div className={`mx-auto w-full ${wide ? "" : "max-w-[1600px]"} flex flex-col flex-1 min-h-0`}>
              {children}
            </div>
          </main>
        ) : (
          // Phone: the page keeps the home-indicator strip free itself
          // (`main-content-pb-safe`) — the bottom dock that did it is gone
          // (operator decision 04.12.2026).
          <main
            className="flex-1 overflow-y-auto overflow-x-hidden main-content-pt main-content-pb main-content-pb-safe px-4 md:px-6 lg:px-8"
          >
            <div className={`mx-auto w-full ${wide ? "" : "max-w-[1600px]"}`}>
              {children}
            </div>
          </main>
        )}
        {/* A live voice call whose chat is not on screen: compact bar —
            phone: in the flow at the bottom edge (covers nothing);
            desktop: a small card bottom-right over the page. No bottom dock
            below it any more: the phone's one menu is the drawer behind the
            sidebar icon (operator decision 04.12.2026). */}
        <FloatingVoiceCall />
      </div>

      {/* Global Command Palette */}
      <CommandPalette />

      {/* Voice Assistant Overlay (Drawer + Error-Toast). Button selbst ist
          in MobileNav (mobile) und Sidebar (desktop) integriert. */}
      <VoiceOverlay />

      {/* Toast notifications (app-wide, driven by lib/notify.ts) */}
      <ToastRenderer />
    </div>
    </MobileNavProvider>
    </VoiceProvider>
  );
}
