"use client";

import type { ReactNode } from "react";
import Link from "next/link";
import { usePathname } from "next/navigation";
import { useTranslations } from "next-intl";
import { LayoutGrid, type LucideIcon } from "lucide-react";
import { C } from "@/lib/colors";
import { chatTabHref, MORE_HREF } from "@/lib/mobileNav";
import { activeMainId, moreIsEmpty } from "@/lib/navLayout";
import { useNavLayout } from "@/hooks/useNavLayout";
import { useLabel } from "@/extensionPoints/useLabel";
import { badgeLabel } from "@/lib/inbox";
import { useWaitingCount } from "@/hooks/useWaitingCount";
import { useRecentChats } from "@/hooks/useRecentChats";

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
 * The phone drawer itself draws the same entries as tiles (MainNavTiles).
 */
export function MainNavRows({ phone = false, onNavigate }: { phone?: boolean; onNavigate?: () => void }) {
  const t = useTranslations("cockpit");
  const label = useLabel();
  const pathname = usePathname() ?? "/";
  const { main, showMore, active, moreOn, count, badge, recent } = useMainNav(pathname);
  const row = `flex items-center gap-3 ${phone ? "min-h-11" : "min-h-10"} px-3 rounded-lg text-sm transition-colors hover:bg-[var(--color-bg-hover)]`;
  const iconSize = phone ? 18 : 17;
  const lit = (on: boolean, off: string) => ({
    color: on ? C.textPrimary : off,
    fontWeight: on ? 500 : 400,
    ...(on ? { background: C.accentSubtle } : null),
  });

  return (
    <>
      {main.map((page) => {
        const Icon = page.menu?.icon ?? page.icon;
        const on = active === page.id;
        const rowBadge = page.menu?.badge === "waiting" ? badge : null;
        return (
          <Link
            key={page.id}
            href={page.menu?.hrefFrom === "lastChat" ? chatTabHref(recent, page.href) : page.href}
            onClick={onNavigate}
            data-tab={page.id}
            aria-current={on ? "page" : undefined}
            className={row}
            style={lit(on, C.textSecondary)}
          >
            <Icon size={iconSize} strokeWidth={on ? 2 : 1.75} aria-hidden />
            <span className="flex-1">{label(page.menu?.label ?? page.label)}</span>
            {rowBadge && (
              <span
                data-testid="main-nav-badge"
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
      {showMore && (
        <Link
          href={MORE_HREF}
          onClick={onNavigate}
          data-tab="more"
          aria-current={moreOn ? "page" : undefined}
          className={row}
          // Lit like a main row on /more; otherwise the quieter foot link.
          style={lit(moreOn, C.textMuted)}
        >
          <LayoutGrid size={iconSize} strokeWidth={moreOn ? 2 : 1.75} aria-hidden />
          {t("more")}
        </Link>
      )}
    </>
  );
}

/** The facts both shapes of the main navigation read: the user's main pages
 *  (`useNavLayout`), whether More has anything, what is lit, the waiting count. */
function useMainNav(pathname: string) {
  const { layout } = useNavLayout();
  const { main } = layout;
  // Inbox "For you" plus a red journey run — the same sum as the inbox tab.
  const count = useWaitingCount();
  return {
    main,
    showMore: !moreIsEmpty(layout),
    active: activeMainId(pathname, main),
    moreOn: pathname === MORE_HREF,
    count,
    badge: badgeLabel(count),
    recent: useRecentChats(),
  };
}

/**
 * MainNavTiles — the phone drawer's shape of the same navigation (operator
 * decision 2026-12-08, variant A): the user's main pages, then More, as a
 * grid of four columns — icon above the menu name — so six pinned pages take
 * two lines instead of seven rows and the chat list keeps its room (Settings
 * is the gear in the drawer's top row). Labels must not be cut off (K3): no
 * gap and no side padding, 11 px type — the longest menu name today
 * ("Leistungstest", de) is ~70 px in a ~76 px tile at 390 px. `truncate`
 * stays only as a guard for a page registered later with a longer name. Same entries, order, links and lit state as MainNavRows; the
 * waiting count sits as a small pill at the Chat tile's top right.
 */
export function MainNavTiles({ onNavigate }: { onNavigate?: () => void }) {
  const t = useTranslations("cockpit");
  const label = useLabel();
  const pathname = usePathname() ?? "/";
  const { main, showMore, active, moreOn, count, badge, recent } = useMainNav(pathname);

  return (
    <div className="grid grid-cols-4" data-testid="main-nav-tiles">
      {main.map((page) => (
        <Tile
          key={page.id}
          tab={page.id}
          href={page.menu?.hrefFrom === "lastChat" ? chatTabHref(recent, page.href) : page.href}
          icon={page.menu?.icon ?? page.icon}
          label={label(page.menu?.label ?? page.label)}
          on={active === page.id}
          onNavigate={onNavigate}
          badge={
            page.menu?.badge === "waiting" && badge ? (
              <span
                data-testid="main-nav-badge"
                aria-label={t("chatWaiting", { count })}
                className="absolute top-1 right-1 min-w-5 px-1 rounded-full text-xs leading-5 text-center tabular-nums"
                style={{ background: C.accent, color: C.onAccent }}
              >
                {badge}
              </span>
            ) : null
          }
        />
      ))}
      {showMore && (
        <Tile tab="more" href={MORE_HREF} icon={LayoutGrid} label={t("more")} on={moreOn} onNavigate={onNavigate} />
      )}
    </div>
  );
}

function Tile({
  tab,
  href,
  icon: Icon,
  label,
  on,
  badge = null,
  onNavigate,
}: {
  tab: string;
  href: string;
  icon: LucideIcon;
  label: string;
  on: boolean;
  badge?: ReactNode;
  onNavigate?: () => void;
}) {
  return (
    <Link
      href={href}
      onClick={onNavigate}
      data-tab={tab}
      aria-current={on ? "page" : undefined}
      className="relative flex flex-col items-center justify-center gap-1 min-w-0 min-h-14 px-0 py-2 rounded-lg transition-colors hover:bg-[var(--color-bg-hover)]"
      style={{
        color: on ? C.textPrimary : C.textSecondary,
        ...(on ? { background: C.accentSubtle } : null),
      }}
    >
      <Icon size={20} strokeWidth={on ? 2 : 1.75} aria-hidden />
      <span className="block w-full truncate text-center text-[11px]" style={{ fontWeight: on ? 500 : 400 }}>
        {label}
      </span>
      {badge}
    </Link>
  );
}
