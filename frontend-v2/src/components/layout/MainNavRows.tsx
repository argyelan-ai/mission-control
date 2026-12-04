"use client";

import Link from "next/link";
import { usePathname } from "next/navigation";
import { useTranslations } from "next-intl";
import { LayoutGrid } from "lucide-react";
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
 */
export function MainNavRows({ phone = false, onNavigate }: { phone?: boolean; onNavigate?: () => void }) {
  const t = useTranslations("cockpit");
  const label = useLabel();
  const pathname = usePathname() ?? "/";
  const { layout } = useNavLayout();
  const { main } = layout;
  const showMore = !moreIsEmpty(layout);
  const active = activeMainId(pathname, main);
  const moreOn = pathname === MORE_HREF;
  // Inbox "For you" plus a red journey run — the same sum as the inbox tab.
  const count = useWaitingCount();
  const recent = useRecentChats();
  const badge = badgeLabel(count);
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
