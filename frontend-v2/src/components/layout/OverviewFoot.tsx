"use client";

import Link from "next/link";
import { useTranslations } from "next-intl";
import { Mic, Settings } from "lucide-react";
import { useVoiceContext } from "@/components/voice/VoiceWidget";
import { PHONE_ROW } from "./MainNavRows";

/**
 * The overview's floor (operator picture 25.12.2026, `eine-uebersicht/2.png`):
 * "Talk to Jarvis" and Settings as two rows, fixed above the home indicator
 * while the ways and the chats scroll above them. Phone only, only on the
 * overview (`/chats`); the desktop column has its own Settings in its foot.
 */
export function OverviewFoot() {
  const t = useTranslations("cockpit");
  const voice = useVoiceContext();
  return (
    <div data-testid="overview-foot" className="ui-scope font-sans shrink-0 border-t border-ui-border bg-ui-background px-2 pt-1 pb-safe-bottom text-ui-foreground">
      <button type="button" data-testid="overview-jarvis" onClick={() => voice.toggleButton()} className={`${PHONE_ROW} cursor-pointer`}>
        <Mic size={20} strokeWidth={1.75} aria-hidden className="shrink-0" />
        <span className="flex-1 min-w-0 truncate">{t("talkToJarvis")}</span>
      </button>
      <Link href="/settings" data-tab="settings" data-testid="overview-settings" className={PHONE_ROW}>
        <Settings size={20} strokeWidth={1.75} aria-hidden className="shrink-0" />
        <span className="flex-1 min-w-0 truncate">{t("settings")}</span>
      </Link>
    </div>
  );
}
