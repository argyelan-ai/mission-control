"use client";

import { useTranslations } from "next-intl";
import { useNavLayout } from "@/hooks/useNavLayout";
import { menuDotCount } from "@/lib/navBadges";
import { useNavBadges } from "./useNavBadges";

/** What waits behind the phone's back arrow, and the arrow's name with it. */
export function useWaitingBack(): { waits: boolean; label: string } {
  const t = useTranslations("cockpit");
  const counts = useNavBadges();
  const { layout } = useNavLayout();
  const count = menuDotCount(layout, counts);
  return { waits: count > 0, label: count > 0 ? `${t("backToOverview")}, ${t("chatWaiting", { count })}` : t("backToOverview") };
}
