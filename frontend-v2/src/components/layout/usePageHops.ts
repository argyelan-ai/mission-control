"use client";

import { useEffect } from "react";
import { useRouter } from "next/navigation";
import { isPhoneViewport, leaveForOverview, pageHop } from "@/lib/chatHistory";

function here(): string {
  return `${window.location.pathname}${window.location.search}`;
}

/**
 * On the phone the entry beneath every page is the overview (`/chats`), so
 * the back arrow and the system's edge swipe — browser back, which no script
 * can stop in an installed app — always land there (lib/chatHistory.ts
 * `pageHop`). A link from one page to another page therefore replaces the
 * page it leaves, and a link to the overview pops back to it.
 *
 * One listener for every link of the app, in the capture phase: it runs
 * before the link's own handler, whose `onClick` (closing a menu) still runs;
 * Next's link sees the click handled and does not push. A plain click only —
 * a new tab, a download or a modifier key stays the browser's.
 */
export function usePageHops(): void {
  const router = useRouter();
  useEffect(() => {
    const onClick = (e: MouseEvent) => {
      if (e.defaultPrevented || e.button !== 0 || e.metaKey || e.ctrlKey || e.shiftKey || e.altKey) return;
      if (!isPhoneViewport()) return;
      const link = e.target instanceof Element ? e.target.closest("a[href]") : null;
      if (!(link instanceof HTMLAnchorElement)) return;
      if ((link.target && link.target !== "_self") || link.hasAttribute("download")) return;
      const href = link.getAttribute("href") ?? "";
      if (link.origin !== window.location.origin) return;
      const from = here();
      const hop = pageHop(from, href);
      if (hop === "push") return;
      e.preventDefault();
      if (hop === "overview") leaveForOverview(router, from);
      else router.replace(href);
    };
    document.addEventListener("click", onClick, { capture: true });
    return () => document.removeEventListener("click", onClick, { capture: true });
  }, [router]);
}
