"use client";

import { createContext, useContext } from "react";
import { usePathname } from "next/navigation";
import { PhoneHead } from "./PhoneHead";
import { useTranslations } from "next-intl";
import { useNavLayout } from "@/hooks/useNavLayout";
import { useLabel } from "@/extensionPoints/useLabel";
import { pageTitleFor } from "@/lib/navSheet";
import { BRAND, brandName } from "@/lib/brand";

// Wordmark — one rule for the desktop column and the phone app bar
// (lib/brand.ts: a domain ending like ".ai" is dropped).

/* The phone has no menu of its own any more (operator picture 25.12.2026,
   `eine-uebersicht`): the overview (`/chats`) is where every page starts and
   every back arrow leads. What is left here only tells a part whether it
   stands inside the shell. */
const InShellContext = createContext(false);

export function MobileNavProvider({ children }: { children: React.ReactNode }) {
  return <InShellContext.Provider value={true}>{children}</InShellContext.Provider>;
}

/** True inside the shell; false for a component rendered on its own (a test),
 *  for parts that step aside there. */
export function useInShell(): boolean {
  return useContext(InShellContext);
}

/**
 * MobileNav — the phone's head on every page but the chat and the chats
 * list (they draw the same PhoneHead themselves): the back arrow, the
 * page's title (its own, else its name in the menu register), the page's
 * action. Stays `fixed` above the scrolling content.
 */
export default function MobileNav({
  showBar = true,
  title,
  action,
}: {
  /** false = a screen with its own top bar (task detail on the phone) hides
   *  the wordmark bar. */
  showBar?: boolean;
  /** Page title in the bar, styled like the chat header's title. */
  title?: string;
  /** The page's one action in the bar (K4: at most one next to the icon). */
  action?: React.ReactNode;
} = {}) {
  const pathname = usePathname() ?? "/";
  const label = useLabel();
  const tc = useTranslations("cockpit");
  const { layout } = useNavLayout();
  if (!showBar) return null;
  // The page's own title, else its name in the menu register, else the
  // wordmark — one head for every page (template 24.12.2026).
  const pages = [...layout.main, ...layout.more, ...layout.off];
  // Settings and More are chrome rows, not register pages: named here.
  const chrome = pathname === "/settings" || pathname.startsWith("/settings/") ? tc("settings") : pathname === "/more" ? tc("more") : null;
  const shown = title ?? pageTitleFor(pathname, pages, (p) => label(p.label)) ?? chrome ?? brandName(BRAND);
  return (
    // Fixed above the scrolling content; opaque (no iOS blur jank), the
    // page's own surface, no line under it.
    <div
      data-testid="mobile-app-bar"
      className="fixed top-0 left-0 right-0 z-40 md:hidden"
      style={{ backgroundColor: "var(--color-p2-bg)" }}
    >
      <PhoneHead testId="mobile-app-bar-head" title={<span data-testid="mobile-app-bar-title">{shown}</span>} actions={action ?? null} />
    </div>
  );
}
