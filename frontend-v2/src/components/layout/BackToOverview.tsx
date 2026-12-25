"use client";

import { useRouter } from "next/navigation";
import { useTranslations } from "next-intl";
import { ChevronLeft } from "lucide-react";
import { leaveForOverview } from "@/lib/chatHistory";
import { menuDotCount } from "@/lib/navBadges";
import { useNavLayout } from "@/hooks/useNavLayout";
import { useNavBadges } from "./useNavBadges";

/**
 * The phone's back arrow to the overview (`/chats`, operator picture
 * 25.12.2026 `eine-uebersicht`) — at the left of every head but the
 * overview's own: pages, chats, old chats. It pops to the overview beneath
 * (lib/chatHistory.ts `leaveForOverview`), exactly like the system's edge
 * swipe; a chat passes its own back (to the page it came from). An icon
 * button without a box, 44 px target (K11).
 */
export function BackToOverview({ onBack, className = "" }: { onBack?: () => void; className?: string }) {
  const router = useRouter();
  const t = useTranslations("cockpit");
  const counts = useNavBadges();
  const { layout } = useNavLayout();
  const count = menuDotCount(layout, counts);
  return (
    <button
      type="button"
      onClick={() => (onBack ? onBack() : leaveForOverview(router, `${window.location.pathname}${window.location.search}`))}
      aria-label={count > 0 ? `${t("backToOverview")}, ${t("chatWaiting", { count })}` : t("backToOverview")}
      data-testid="back-to-overview"
      className={`ui-scope relative flex items-center justify-center size-11 shrink-0 cursor-pointer text-ui-muted-foreground ${className}`}
    >
      <ChevronLeft size={22} strokeWidth={1.75} aria-hidden />
      {count > 0 && <span data-testid="back-dot" aria-hidden className="absolute top-2 right-2 size-2 rounded-full bg-ui-warn" />}
    </button>
  );
}
