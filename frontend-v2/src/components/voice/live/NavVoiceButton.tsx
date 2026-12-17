"use client";

/**
 * The navigation mic (voice PR 5): desktop sidebar beside the search, phone
 * top bar. With the live voice on it calls the agent MC names as the
 * default target (`GET /voice/live/default-target`): the sealed place first
 * (ADR-110, the right hand in front), else the lead agent — the same live
 * voice as in the chat. Its label carries that agent's name from the data
 * ("Voice (<name>)"); the public repo never names it. The lead stays
 * reachable by the mic in its own chat.
 *
 * Fallback, unchanged from before PR 5: feature off, neither a sealed place
 * nor a lead agent, or the answer still out → today's Jarvis button
 * (`VoiceButton`, LiveKit). The classic Jarvis stays reachable from the
 * menus (QuickSheet, command palette).
 *
 * While a call runs (with any agent) the mic shows it; a tap opens that
 * call's chat, where the call docks — it never starts a second call.
 * With today's voice budget used up (voice PR 6) it is greyed (crossed-out
 * icon, aria-disabled); a tap starts no call and asks for no microphone, the
 * call bar only says "Tagesbudget erreicht — wieder ab <Uhrzeit>".
 */

import { useRouter } from "next/navigation";
import { useTranslations } from "next-intl";
import { Mic, MicOff } from "lucide-react";
import { C } from "@/lib/colors";
import { chatEntryHref } from "@/lib/chatHistory";
import { VoiceButton } from "@/components/voice/VoiceWidget";
import { useVoiceLiveCall } from "./VoiceLiveCall";

export function NavVoiceButton({
  size = 36,
  variant = "header",
  enforceTouchTarget = true,
  jarvisLabel,
}: {
  size?: number;
  variant?: "header" | "sidebar";
  enforceTouchTarget?: boolean;
  /** The fallback Jarvis button's label (sidebar: "Voice (Jarvis)"). */
  jarvisLabel?: string;
}) {
  const t = useTranslations("voiceLive");
  const router = useRouter();
  const ctx = useVoiceLiveCall();
  const lead = ctx?.enabled ? ctx.lead : null;

  if (!ctx || !lead) {
    return (
      <VoiceButton size={size} variant={variant} enforceTouchTarget={enforceTouchTarget} label={jarvisLabel} />
    );
  }

  const callTarget = ctx.active ? ctx.target : null;
  const budgetReached = !callTarget && ctx.budgetReached;
  const label = callTarget
    ? t("navMicActive", { name: callTarget.agentName })
    : budgetReached
      ? t("micBudgetReached")
      : t("navMic", { name: lead.agentName });
  const onClick = () => {
    if (callTarget) router.push(chatEntryHref("agent", callTarget.agentId));
    else ctx.startCall(lead);
  };

  return (
    <button
      type="button"
      onClick={onClick}
      aria-label={label}
      aria-disabled={budgetReached || undefined}
      title={label}
      data-testid="nav-voice-button"
      data-target={lead.agentId}
      data-active={callTarget !== null}
      data-budget-reached={budgetReached}
      className={`flex items-center justify-center rounded-full transition-colors ${
        budgetReached ? "cursor-not-allowed" : "cursor-pointer hover:bg-[var(--color-bg-hover)]"
      }`}
      style={{
        width: size,
        height: size,
        minWidth: enforceTouchTarget ? 44 : size,
        minHeight: enforceTouchTarget ? 44 : size,
        backgroundColor: callTarget ? C.accentSubtle : "transparent",
        border: callTarget
          ? `1px solid ${C.accent}`
          : variant === "sidebar"
            ? "1px solid var(--color-p2-line)"
            : "1px solid transparent",
        color: callTarget ? C.textPrimary : budgetReached ? C.textDim : "var(--color-text-secondary)",
      }}
    >
      {budgetReached ? (
        <MicOff size={Math.round(size * 0.5)} data-testid="nav-voice-off-icon" />
      ) : (
        <Mic size={Math.round(size * 0.5)} />
      )}
    </button>
  );
}
