"use client";

import { useState } from "react";
import Link from "next/link";
import { usePathname } from "next/navigation";
import { useTranslations } from "next-intl";
import { ChevronRight, MoreHorizontal } from "lucide-react";
import type { NavPageEntry } from "@/extensionPoints/navPages";
import { moreFold } from "@/lib/navSheet";
import { chatTabHref, MORE_HREF } from "@/lib/mobileNav";
import { activeMainId, moreIsEmpty, withoutEmptyOlder } from "@/lib/navLayout";
import { useNavLayout } from "@/hooks/useNavLayout";
import { useLabel } from "@/extensionPoints/useLabel";
import { useChatList } from "./useChatList";
import { badgeLabel } from "@/lib/inbox";
import { useNavBadges } from "./useNavBadges";
import { behindMoreCount, navBadgeCount } from "@/lib/navBadges";
import { useRecentChats } from "@/hooks/useRecentChats";
import { useRunningModels } from "./JobsBlock";

/** One row of the phone overview's ways (operator picture 25.12.2026,
 *  `eine-uebersicht/2.png`): 44 px (K11), 15 px type, 20 px icons, a label
 *  that never wraps. Also the two fixed rows at the overview's bottom. */
export const PHONE_ROW =
  "flex w-full items-center gap-3.5 h-11 rounded-lg px-3 text-left text-base whitespace-nowrap transition-colors hover:bg-ui-muted/70";

/**
 * MainNavRows — the one main navigation (default: Chat · Models · Knowledge)
 * plus More. The desktop column (ChatSidebar) and the phone's overview
 * (`/chats`, `phone`) render these same rows; the rows are the `nav.page`
 * entries placed in main by the user's layout (Settings › Navigation,
 * `useNavLayout`; default Chat · Models · Knowledge, ADR-107) — no list of
 * its own. The waiting count rides the row whose entry asks for it
 * (`menu.badge`); Models says how many run when that is known.
 *
 * A row with `menu.hrefFrom: "lastChat"` leads into the last chat. With
 * nothing to list, the More row is not drawn (K3: nothing empty). On the
 * desktop More leads to the More page; on the phone it unfolds the remaining
 * pages in place as rows (lib/navSheet.ts `moreFold`) and folds again.
 * `phone`: the overview's 44 px rows (K11) instead of the desktop's 32 px.
 */
export function MainNavRows({
  phone = false,
  onNavigate,
  withoutChats = false,
}: {
  phone?: boolean;
  onNavigate?: () => void;
  /** The desktop column and the overview: the chats list stands right
   *  below, so the Chat entry is not drawn a second time (template 24.12.2026). */
  withoutChats?: boolean;
}) {
  const t = useTranslations("cockpit");
  const label = useLabel();
  const pathname = usePathname() ?? "/";
  const { layout, main, showMore, active, moreOn, counts, moreCount, coreOn, recent } = useMainNav(pathname);
  const [open, setOpen] = useState(false);
  // The template's rows (24.12.2026): 32 px, 13 px type, 16 px icons, the
  // lit row on the muted surface. The phone's overview: 44 px rows.
  const row = phone
    ? PHONE_ROW
    : "flex w-full items-center gap-2.5 h-8 rounded-md px-2 text-sm transition-colors hover:bg-ui-muted hover:text-ui-foreground";
  const iconSize = phone ? 20 : 16;
  const running = useRunningModels();
  const lit = (on: boolean) => (on ? "bg-ui-muted text-ui-foreground" : phone ? "text-ui-foreground" : "text-ui-muted-foreground");
  const nameOf = (page: NavPageEntry) => label(page.menu?.label ?? page.label);
  const fold = phone ? moreFold(layout, (p) => label(p.label)) : [];
  const count = (n: number) =>
    badgeLabel(n) ? (
      <span data-testid="main-nav-badge" aria-label={t("chatWaiting", { count: n })} className="text-xs tabular-nums text-ui-muted-foreground">
        {badgeLabel(n)}
      </span>
    ) : null;

  return (
    <>
      {main.filter((page) => !(withoutChats && page.menu?.hrefFrom === "lastChat")).map((page) => {
        const Icon = page.menu?.icon ?? page.icon;
        const on = active === page.id;
        return (
          <Link
            key={page.id}
            href={page.menu?.hrefFrom === "lastChat" && !coreOn ? chatTabHref(recent, page.href) : page.href}
            onClick={onNavigate}
            data-tab={page.id}
            aria-current={on ? "page" : undefined}
            className={`${row} ${lit(on)}`}
          >
            <Icon size={iconSize} strokeWidth={1.75} aria-hidden className="shrink-0" />
            <span className="flex-1 min-w-0 truncate">{nameOf(page)}</span>
            {page.id === "models" && running ? (
              <span data-testid="models-running" className="text-xs text-ui-muted-foreground">
                {t("modelsRunning", { n: running })}
              </span>
            ) : null}
            {count(navBadgeCount(page.menu?.badge, counts))}
          </Link>
        );
      })}
      {showMore && !phone && (
        <Link
          href={MORE_HREF}
          onClick={onNavigate}
          data-tab="more"
          aria-current={moreOn ? "page" : undefined}
          className={`${row} ${lit(moreOn)}`}
        >
          <MoreHorizontal size={iconSize} strokeWidth={1.75} aria-hidden />
          <span className="flex-1">{t("more")}</span>
          {count(moreCount)}
        </Link>
      )}
      {phone && fold.length > 0 && (
        <>
          <button
            type="button"
            data-tab="more"
            data-testid="overview-more"
            aria-expanded={open}
            aria-controls="overview-more-list"
            onClick={() => setOpen((o) => !o)}
            className={`${row} cursor-pointer text-ui-foreground`}
          >
            <MoreHorizontal size={iconSize} strokeWidth={1.75} aria-hidden className="shrink-0" />
            <span className="flex-1 min-w-0 truncate">{t("more")}</span>
            {/* Folded, More carries what waits behind it; unfolded, each row its own. */}
            {!open && count(behindMoreCount(fold, counts))}
            <ChevronRight
              size={18}
              strokeWidth={1.75}
              aria-hidden
              className={`shrink-0 text-ui-muted-foreground transition-transform motion-reduce:transition-none ${open ? "rotate-90" : ""}`}
            />
          </button>
          {open && (
            <div id="overview-more-list" data-testid="overview-more-list" role="group" aria-label={t("more")}>
              {fold.map((page) => {
                const Icon = page.menu?.icon ?? page.icon;
                return (
                  <Link
                    key={page.id}
                    href={page.href}
                    onClick={onNavigate}
                    data-tab={page.id}
                    className={`${row} text-ui-foreground/85`}
                  >
                    <Icon size={iconSize} strokeWidth={1.75} aria-hidden className="shrink-0 text-ui-muted-foreground" />
                    <span className="flex-1 min-w-0 truncate">{nameOf(page)}</span>
                    {count(navBadgeCount(page.menu?.badge, counts))}
                  </Link>
                );
              })}
            </div>
          )}
        </>
      )}
    </>
  );
}

/** The facts both shapes of the main navigation read: the user's main pages
 *  (`useNavLayout`), whether More has anything, what is lit, the waiting count. */
function useMainNav(pathname: string) {
  const { layout: stored } = useNavLayout();
  const chats = useChatList();
  const layout = withoutEmptyOlder(stored, chats.olderCount > 0);
  const { main } = layout;
  // Each row its own number (lib/navBadges.ts): Chats only what its list
  // says needs you; the inbox's number stands on Inbox, or on More behind which it is.
  const counts = useNavBadges();
  return {
    layout,
    main,
    showMore: !moreIsEmpty(layout),
    active: activeMainId(pathname, main),
    moreOn: pathname === MORE_HREF,
    counts,
    moreCount: behindMoreCount(layout.more, counts),
    coreOn: chats.coreOn,
    recent: useRecentChats(),
  };
}
