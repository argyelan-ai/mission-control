"use client";

import { useEffect, useRef, type ReactNode } from "react";
import { usePathname } from "next/navigation";
import { useTranslations } from "next-intl";
import { AnimatePresence, motion, useReducedMotion } from "framer-motion";
import { Mic, MoreHorizontal, Settings, X, type LucideIcon } from "lucide-react";
import { useNavBadges } from "./useNavBadges";
import { behindMoreCount, navBadgeCount } from "@/lib/navBadges";
import { useVoiceContext } from "@/components/voice/VoiceWidget";
import Link from "next/link";
import { useMobileNav } from "./MobileNav";
import { useSwipeDownToClose } from "@/hooks/useDrawerSwipe";
import { useNavLayout } from "@/hooks/useNavLayout";
import { useLabel } from "@/extensionPoints/useLabel";
import { activeMainId, withoutEmptyOlder } from "@/lib/navLayout";
import { useChatList } from "./useChatList";
import { sheetHref, sheetPages, sheetSplit } from "@/lib/navSheet";
import { MORE_HREF } from "@/lib/mobileNav";
import { useRunningModels } from "./JobsBlock";
import { BRAND, brandName } from "@/lib/brand";
import { badgeLabel } from "@/lib/inbox";

export { DrawerButton } from "./DrawerButton";


/**
 * ChatDrawer — the phone's one menu (operator template 24.12.2026,
 * `navigation/neu-handy-menu.png`): a sheet from the bottom over the page.
 * On top the wordmark and close, then every page of the `nav.page` register
 * through the user's layout — the rarer pages and Settings above, a line,
 * then the main pages and "Talk to Jarvis" at the thumb (lib/navSheet.ts).
 * The chats themselves are no longer in it: they are their own page
 * (`/chats`), the page beneath a chat opened from the list or from outside the app.
 *
 * Closes on a pick, on the scrim, on Esc, on close, on a swipe down from its
 * head and on any route change (MobileNavProvider). A swipe from the left
 * edge opens it where the page shows the menu button (hooks/useDrawerSwipe.ts).
 * Desktop never shows it — the same entries stand in the left column there.
 */
export function ChatDrawer() {
  const t = useTranslations("cockpit");
  const label = useLabel();
  const voice = useVoiceContext();
  const { drawerOpen, setDrawerOpen, dismissDrawer } = useMobileNav();
  const reduce = useReducedMotion();
  const pathname = usePathname() ?? "/";
  const { layout: stored } = useNavLayout();
  // Like the desktop rows and the More page: no "Older chats" while there are none.
  const layout = withoutEmptyOlder(stored, useChatList().olderCount > 0);
  const { rare, main } = sheetPages(layout, (p) => label(p.label));
  const { top, behindMore } = sheetSplit(rare, layout.more);
  const running = useRunningModels();
  const active = activeMainId(pathname, main);
  // Each row its own number: Chats what its list says needs you, Inbox its
  // own, More what waits behind it (lib/navBadges.ts).
  const counts = useNavBadges();
  const countMeta = (n: number) =>
    badgeLabel(n) ? (
      <span data-testid="main-nav-badge" aria-label={t("chatWaiting", { count: n })} className="text-xs font-normal tabular-nums text-ui-muted-foreground">
        {badgeLabel(n)}
      </span>
    ) : null;
  // A pick (a row, Jarvis) closes; the scrim, Esc, close and a swipe down
  // dismiss — see MobileNavProvider.dismissDrawer.
  const close = () => setDrawerOpen(false);
  const panelRef = useRef<HTMLDivElement>(null);
  const headRef = useRef<HTMLDivElement>(null);
  useSwipeDownToClose(headRef, drawerOpen, dismissDrawer);

  // Focus (shell review D1): into the sheet on open, kept inside while it is
  // open (Tab cycles), back to whatever opened it on close.
  useEffect(() => {
    if (!drawerOpen) return;
    const opener = document.activeElement as HTMLElement | null;
    const focusables = () =>
      [...(panelRef.current?.querySelectorAll<HTMLElement>("a[href], button:not([disabled])") ?? [])];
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

  const settingsOn = pathname === "/settings" || pathname.startsWith("/settings/");

  return (
    <AnimatePresence>
      {drawerOpen && (
        <div className="ui-scope md:hidden fixed inset-0 z-50" data-testid="chat-drawer-layer">
          {/* The scrim closes on a tap; for keys and screen readers the close
              button and Esc do it (one named control, not two). */}
          <motion.button
            type="button"
            aria-hidden
            tabIndex={-1}
            data-testid="nav-sheet-scrim"
            onClick={dismissDrawer}
            className="absolute inset-0 cursor-pointer bg-ui-scrim"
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
            aria-label={t("menu")}
            data-testid="chat-drawer"
            // Style A's scope (template 24.12.2026): General Sans, the popover surface.
            className="ui-scope font-sans absolute inset-x-0 bottom-0 flex flex-col max-h-[calc(100dvh-3.25rem)] rounded-t-2xl border-t border-ui-border bg-ui-popover text-ui-foreground pb-safe-bottom"
            // The panel holds focus only as a starting point for Tab — no ring.
            style={{ boxShadow: "var(--shadow-elevated)", outline: "none" }}
            initial={{ y: reduce ? 0 : "100%", opacity: reduce ? 0 : 1 }}
            animate={{ y: 0, opacity: 1 }}
            exit={{ y: reduce ? 0 : "100%", opacity: reduce ? 0 : 1 }}
            transition={{ duration: reduce ? 0 : 0.28, ease: [0.16, 1, 0.3, 1] }}
          >
            {/* Head: the grab handle (swipe down closes), the wordmark, close. */}
            <div ref={headRef} className="shrink-0" data-testid="nav-sheet-head">
              <div aria-hidden className="mx-auto mt-2 mb-1 h-1 w-9 rounded-full bg-ui-muted-foreground/35" />
              <div className="flex items-center h-12 pl-5 pr-1">
                <span className="flex-1 text-base font-semibold tracking-tight" data-testid="nav-sheet-wordmark">
                  {brandName(BRAND)}
                </span>
                <button
                  type="button"
                  onClick={dismissDrawer}
                  aria-label={t("closeMenu")}
                  data-testid="nav-sheet-close"
                  className="flex items-center justify-center size-11 rounded-md cursor-pointer text-ui-muted-foreground transition-colors hover:bg-ui-muted"
                >
                  <X size={16} strokeWidth={1.75} aria-hidden />
                </button>
              </div>
            </div>
            <nav aria-label={t("mainNav")} className="flex flex-col min-h-0">
              {/* The rarer pages and Settings: the only part that scrolls. */}
              <ul className="flex-1 min-h-0 overflow-y-auto px-2 pb-1" data-testid="nav-sheet-rare">
                {top.map((page) => (
                  <SheetRow
                    key={page.id}
                    tab={page.id}
                    href={sheetHref(page)}
                    icon={page.menu?.icon ?? page.icon}
                    label={label(page.menu?.label ?? page.label)}
                    on={!active && (pathname === page.href || pathname.startsWith(`${page.href}/`))}
                    onNavigate={close}
                    meta={countMeta(navBadgeCount(page.menu?.badge, counts))}
                  />
                ))}
                <SheetRow tab="settings" href="/settings" icon={Settings} label={t("settings")} on={settingsOn} onNavigate={close} />
                {/* Every other page (Inbox, Benchmark, Repos, …) is on /more. */}
                {behindMore.length > 0 && (
                  <SheetRow
                    tab="more"
                    href={MORE_HREF}
                    icon={MoreHorizontal}
                    label={t("more")}
                    on={pathname === MORE_HREF}
                    onNavigate={close}
                    meta={countMeta(behindMoreCount(behindMore, counts))}
                  />
                )}
              </ul>
              <div aria-hidden className="mx-2 my-1.5 border-t border-ui-border" />
              <ul className="shrink-0 px-2 pb-1" data-testid="nav-sheet-main">
                {main.map((page) => (
                  <SheetRow
                    key={page.id}
                    tab={page.id}
                    href={sheetHref(page)}
                    icon={page.menu?.icon ?? page.icon}
                    // The chat entry leads to the chats list here: it is named so.
                    label={page.menu?.hrefFrom === "lastChat" ? t("chatList") : label(page.menu?.label ?? page.label)}
                    on={active === page.id}
                    strong
                    onNavigate={close}
                    meta={
                      navBadgeCount(page.menu?.badge, counts) > 0 ? (
                        countMeta(navBadgeCount(page.menu?.badge, counts))
                      ) : page.id === "models" && running ? (
                        <span data-testid="models-running" className="text-xs font-normal text-ui-muted-foreground">
                          {t("modelsRunning", { n: running })}
                        </span>
                      ) : null
                    }
                  />
                ))}
                <li>
                  <button
                    type="button"
                    onClick={() => {
                      close();
                      voice.toggleButton();
                    }}
                    data-testid="drawer-jarvis"
                    className={`${SHEET_ROW} w-full cursor-pointer font-medium text-ui-foreground`}
                  >
                    <Mic size={20} strokeWidth={1.75} aria-hidden />
                    <span className="flex-1 text-left">{t("talkToJarvis")}</span>
                  </button>
                </li>
              </ul>
            </nav>
          </motion.div>
        </div>
      )}
    </AnimatePresence>
  );
}

/** The template's sheet row: 48 px (K11), 15 px type, 20 px icons. */
const SHEET_ROW = "flex items-center gap-3.5 h-12 w-full px-3 rounded-lg text-left text-base transition-colors hover:bg-ui-muted/70";

/** One row of the sheet: icon and name, 48 px high (K11), lit where you are. */
function SheetRow({
  tab,
  href,
  icon: Icon,
  label,
  on,
  strong = false,
  meta = null,
  onNavigate,
}: {
  /** What stands at the row's right end (the waiting count on Chats). */
  meta?: ReactNode;
  tab: string;
  href: string;
  icon: LucideIcon;
  label: string;
  on: boolean;
  /** The main pages at the thumb read a step brighter than the rarer ones. */
  strong?: boolean;
  onNavigate: () => void;
}) {
  return (
    <li>
      <Link
        href={href}
        onClick={onNavigate}
        data-tab={tab}
        aria-current={on ? "page" : undefined}
        className={`${SHEET_ROW} ${strong ? "font-medium text-ui-foreground" : "text-ui-foreground/85"} ${on ? "bg-ui-muted" : ""}`}
      >
        <Icon size={20} strokeWidth={1.75} aria-hidden className={strong ? "" : "text-ui-muted-foreground"} />
        <span className="flex-1 truncate">{label}</span>
        {meta}
      </Link>
    </li>
  );
}
