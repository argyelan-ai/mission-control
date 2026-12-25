"use client";

import Link from "next/link";
import { useTranslations } from "next-intl";
import AppShell from "@/components/layout/AppShell";
import { PAGE_READ } from "@/components/layout/AppShellWidth";
import { MorePagesSection } from "@/components/settings/MorePagesSection";
import { sectionHref } from "@/components/settings/sections";
import { moreIsEmpty, withoutEmptyOlder } from "@/lib/navLayout";
import { useChatList } from "@/components/layout/useChatList";
import { useNavLayout } from "@/hooks/useNavLayout";
import { C } from "@/lib/colors";

/**
 * More — its own page with its own title. As a Settings section it carried
 * the Settings head and a back link to Settings, which read as "this is a
 * setting". `/settings?section=more` (old links) forwards here.
 *
 * When the user's layout leaves nothing for More (every other page is in the
 * navigation or hidden), the menus drop the More row; reached by URL, the
 * page says so in one line with a link to Settings › Navigation instead of
 * standing blank (K3).
 */
export default function MorePage() {
  const t = useTranslations("cockpit.more_page");
  const { layout: stored } = useNavLayout();
  const layout = withoutEmptyOlder(stored, useChatList().olderCount > 0);
  const empty = moreIsEmpty(layout);
  return (
    <AppShell mobileTitle={t("title")}>
      <div className={`${PAGE_READ} flex flex-col gap-8`} data-region="more" data-testid="more-page">
        <header>
          {/* Phone: the title stands in the app bar (like Knowledge). */}
          <h1 className="hidden md:block display tracking-tight text-title font-semibold" style={{ color: C.textPrimary }}>
            {t("title")}
          </h1>
          <p className="text-sm md:mt-1" style={{ color: C.textSecondary }}>
            {empty ? t("empty") : t("lead")}
          </p>
          {empty && (
            <Link
              href={sectionHref("navigation")}
              data-testid="more-empty-link"
              className="inline-flex items-center min-h-11 text-sm underline underline-offset-4"
              style={{ color: C.textPrimary }}
            >
              {t("emptyLink")}
            </Link>
          )}
        </header>
        {!empty && <MorePagesSection layout={layout} />}
      </div>
    </AppShell>
  );
}
