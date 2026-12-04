"use client";

import { useTranslations } from "next-intl";
import { LinkList } from "@/components/cockpit/LinkList";
import { morePages } from "@/lib/navLayout";
import { useNavLayout } from "@/hooks/useNavLayout";
import { useLabel } from "@/extensionPoints/useLabel";
import type { NavPageEntry } from "@/extensionPoints/navPages";
import { C } from "@/lib/colors";

/**
 * The body of the More page (/more): the pages the user placed under More
 * (Settings › Navigation; default: every page outside Chat · Models ·
 * Knowledge), in two titled groups — "Used most" and "Others". A page reads
 * with its menu name, the same on every menu surface (D18).
 *
 * Derived from the `nav.page` registry (`morePages`, ADR-107), never a
 * second list: a registered page shows up here, a switched-off vertical
 * (Benchmark) disappears here as well, and a page linked on the landing of a
 * main row (Memory, Skills under Knowledge) is not repeated. Nothing was
 * deleted; this is the way to every one of them without a URL.
 */
export function MorePagesSection() {
  const t = useTranslations("cockpit.more_page");
  const label = useLabel();
  const { layout } = useNavLayout();
  const labelOf = (p: NavPageEntry) => label(p.menu?.label ?? p.label);
  const { usedMost, others } = morePages(layout, labelOf);
  const toItems = (pages: NavPageEntry[]) => pages.map((p) => ({ href: p.href, icon: p.menu?.icon ?? p.icon, title: labelOf(p) }));
  const groups = [
    { id: "used", title: t("usedMost"), items: usedMost },
    { id: "others", title: t("others"), items: others },
  ].filter((g) => g.items.length > 0);

  return (
    <div className="flex flex-col gap-8" data-testid="more-pages">
      {groups.map((g) => (
        <section key={g.id} aria-labelledby={`more-${g.id}`} className="flex flex-col gap-2">
          <h2 id={`more-${g.id}`} className="text-sm font-medium" style={{ color: C.textMuted }}>
            {g.title}
          </h2>
          <LinkList items={toItems(g.items)} testId={`more-${g.id}-links`} />
        </section>
      ))}
    </div>
  );
}
