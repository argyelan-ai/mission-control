"use client";

import { useEffect } from "react";
import { useTranslations } from "next-intl";
import { Menu } from "lucide-react";
import { C } from "@/lib/colors";
import { useNavBadges } from "./useNavBadges";
import { useNavLayout } from "@/hooks/useNavLayout";
import { menuDotCount } from "@/lib/navBadges";
import { useMobileNavOptional } from "./MobileNav";
import { useChatDrawerStore } from "@/lib/chatDrawerStore";

/** The menu button that opens the menu sheet — list header and app bar alike.
 *  Visible circle 36 px, finger target 44 px (K11).
 *
 *  Since the phone lost its bottom dock (operator decision 04.12.2026) this
 *  is the only way into the menu, so it carries a small accent dot while
 *  something waits on the operator — the number itself sits on the drawer's
 *  Chat row (MainNavRows), the dot only says "look inside". */
export function DrawerButton({ className = "" }: { className?: string }) {
  const nav = useMobileNavOptional();
  if (!nav) return null;
  return <DrawerButtonInner className={className} open={nav.drawerOpen} onOpen={() => nav.setDrawerOpen(true)} />;
}

function DrawerButtonInner({ className, open, onOpen }: { className: string; open: boolean; onOpen: () => void }) {
  const t = useTranslations("cockpit");
  // The dot says "look inside": the numbers the menu draws add up here (a
  // number on a page the menu does not list never lights it).
  const counts = useNavBadges();
  const { layout } = useNavLayout();
  const count = menuDotCount(layout, counts);
  // While this icon is on screen, the edge swipe opens the same drawer
  // (hooks/useDrawerSwipe.ts) — one way in, whether tapped or swiped.
  useEffect(() => useChatDrawerStore.getState().registerMenuButton(), []);
  return (
    <button
      type="button"
      onClick={onOpen}
      aria-label={count > 0 ? `${t("openMenu")}, ${t("chatWaiting", { count })}` : t("openMenu")}
      aria-expanded={open}
      aria-controls="chat-drawer"
      data-testid="drawer-button"
      className={`relative flex items-center justify-center w-11 h-11 shrink-0 cursor-pointer ${className}`}
      style={{ color: C.textSecondary }}
    >
      <Menu size={20} strokeWidth={1.75} aria-hidden />
      {count > 0 && (
        <span
          data-testid="drawer-button-dot"
          aria-hidden
          className="absolute top-2 right-2 w-2 h-2 rounded-full"
          style={{ background: C.warning, boxShadow: "0 0 0 2px var(--color-p2-pan)" }}
        />
      )}
    </button>
  );
}

