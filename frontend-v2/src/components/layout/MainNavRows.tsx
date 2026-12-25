"use client";

import Link from "next/link";
import { usePathname } from "next/navigation";
import { useTranslations } from "next-intl";
import { MoreHorizontal } from "lucide-react";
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

/**
 * MainNavRows — the one main navigation (default: Chat · Models · Knowledge)
 * plus More. The desktop column (ChatSidebar) and the phone drawer
 * (ChatDrawer) render these same rows; the rows are the `nav.page` entries
 * placed in main by the user's layout (Settings › Navigation, `useNavLayout`;
 * default Chat · Models · Knowledge, ADR-107) — no list of its own.
 * Since 04.12.2026 the phone has no bottom dock (operator decision); the
 * drawer is its only menu, so the waiting count rides the row whose entry
 * asks for it (`menu.badge: "waiting"`, the Chat row).
 *
 * A row with `menu.hrefFrom: "lastChat"` leads into the last chat; More
 * lists the pages placed under More. With nothing to list, the More row is
 * not drawn (K3: nothing empty).
 * `phone`: 44 px finger targets (K11) instead of the desktop's 40 px rows.
 * The phone menu sheet (ChatDrawer) draws the same entries through lib/navSheet.ts.
 */
export function MainNavRows({
  phone = false,
  onNavigate,
  withoutChats = false,
}: {
  phone?: boolean;
  onNavigate?: () => void;
  /** The desktop column: the chats list stands right below, so the Chat
   *  entry is not drawn a second time (template 24.12.2026). */
  withoutChats?: boolean;
}) {
  const t = useTranslations("cockpit");
  const label = useLabel();
  const pathname = usePathname() ?? "/";
  const { main, showMore, active, moreOn, counts, moreCount, coreOn, recent } = useMainNav(pathname);
  // The template's rows (24.12.2026): 32 px, 13 px type, 16 px icons, the
  // lit row on the muted surface. `phone` keeps 44 px finger targets (K11).
  const row = `flex w-full items-center gap-2.5 ${phone ? "min-h-11" : "h-8"} rounded-md px-2 text-sm transition-colors hover:bg-ui-muted hover:text-ui-foreground`;
  const iconSize = 16;
  const running = useRunningModels();
  const lit = (on: boolean) => ({ className: on ? "bg-ui-muted text-ui-foreground" : "text-ui-muted-foreground" });

  return (
    <>
      {main.filter((page) => !(withoutChats && page.menu?.hrefFrom === "lastChat")).map((page) => {
        const Icon = page.menu?.icon ?? page.icon;
        const on = active === page.id;
        const rowCount = navBadgeCount(page.menu?.badge, counts);
        const rowBadge = badgeLabel(rowCount);
        return (
          <Link
            key={page.id}
            href={page.menu?.hrefFrom === "lastChat" && !coreOn ? chatTabHref(recent, page.href) : page.href}
            onClick={onNavigate}
            data-tab={page.id}
            aria-current={on ? "page" : undefined}
            className={`${row} ${lit(on).className}`}
          >
            <Icon size={iconSize} strokeWidth={1.75} aria-hidden />
            <span className="flex-1">{label(page.menu?.label ?? page.label)}</span>
            {page.id === "models" && running ? (
              <span data-testid="models-running" className="text-xs text-ui-muted-foreground">
                {t("modelsRunning", { n: running })}
              </span>
            ) : null}
            {rowBadge && (
              <span
                data-testid="main-nav-badge"
                aria-label={t("chatWaiting", { count: rowCount })}
                className="text-xs tabular-nums text-ui-muted-foreground"
              >
                {rowBadge}
              </span>
            )}
          </Link>
        );
      })}
      {showMore && (
        <Link
          href={MORE_HREF}
          onClick={onNavigate}
          data-tab="more"
          aria-current={moreOn ? "page" : undefined}
          className={`${row} ${lit(moreOn).className}`}
        >
          <MoreHorizontal size={iconSize} strokeWidth={1.75} aria-hidden />
          <span className="flex-1">{t("more")}</span>
          {badgeLabel(moreCount) && (
            <span data-testid="main-nav-badge" aria-label={t("chatWaiting", { count: moreCount })} className="text-xs tabular-nums text-ui-muted-foreground">
              {badgeLabel(moreCount)}
            </span>
          )}
        </Link>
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
