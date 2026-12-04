"use client";

import Link from "next/link";
import { usePathname } from "next/navigation";
import { useTranslations } from "next-intl";
import { LayoutGrid } from "lucide-react";
import { C } from "@/lib/colors";
import { activeTabFor, chatTabHref, MORE_HREF, TAB_HREFS, TAB_ICONS, TAB_LABEL_KEYS, TAB_ORDER } from "@/lib/mobileNav";
import { badgeLabel } from "@/lib/inbox";
import { useWaitingCount } from "@/hooks/useWaitingCount";
import { useRecentChats } from "@/hooks/useRecentChats";

/**
 * MainNavRows — Chat · Models · Knowledge · More, the one main navigation.
 * The desktop column (ChatSidebar) and the phone drawer (ChatDrawer) render
 * these same rows from the one list in lib/mobileNav.ts — no second list.
 * Since 04.12.2026 the phone has no bottom dock (operator decision); the
 * drawer is its only menu, so the waiting count rides the Chat row here.
 *
 * Chat leads into the last chat; More lists every other page.
 * `phone`: 44 px finger targets (K11) instead of the desktop's 40 px rows.
 */
export function MainNavRows({ phone = false, onNavigate }: { phone?: boolean; onNavigate?: () => void }) {
  const t = useTranslations("cockpit");
  const pathname = usePathname() ?? "/";
  const active = activeTabFor(pathname);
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
      {TAB_ORDER.map((key) => {
        const Icon = TAB_ICONS[key];
        const on = active === key;
        const rowBadge = key === "chat" ? badge : null;
        return (
          <Link
            key={key}
            href={key === "chat" ? chatTabHref(recent) : TAB_HREFS[key]}
            onClick={onNavigate}
            data-tab={key}
            aria-current={on ? "page" : undefined}
            className={row}
            style={lit(on, C.textSecondary)}
          >
            <Icon size={iconSize} strokeWidth={on ? 2 : 1.75} aria-hidden />
            <span className="flex-1">{t(TAB_LABEL_KEYS[key])}</span>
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
      <Link
        href={MORE_HREF}
        onClick={onNavigate}
        data-tab="more"
        aria-current={moreOn ? "page" : undefined}
        className={row}
        // Lit like a tab row on /more; otherwise the quieter foot link.
        style={lit(moreOn, C.textMuted)}
      >
        <LayoutGrid size={iconSize} strokeWidth={moreOn ? 2 : 1.75} aria-hidden />
        {t("more")}
      </Link>
    </>
  );
}
