"use client";

/**
 * Which kind of chat "New chat" begins while the preview of the new chat
 * view is on (Settings › Chat view): the new view (default) or today's.
 * Two quiet options beside the agent chip; shown only while the preview is
 * on and the chat core runs.
 */
import { useTranslations } from "next-intl";
import { C } from "@/lib/colors";

export type DraftView = "core" | "today";

const OPTIONS: { value: DraftView; key: "draftNew" | "draftToday" }[] = [
  { value: "core", key: "draftNew" },
  { value: "today", key: "draftToday" },
];

export function DraftViewChoice({ value, onChange }: { value: DraftView; onChange: (next: DraftView) => void }) {
  const t = useTranslations("chatView");
  return (
    <div
      role="radiogroup"
      aria-label={t("draftChoice")}
      data-testid="draft-view-choice"
      // Its own line on the phone, so the agent chip keeps its full name.
      className="flex w-full items-center gap-1 px-1 pb-1 md:inline-flex md:w-auto"
    >
      {OPTIONS.map((o) => {
        const on = o.value === value;
        return (
          <button
            key={o.value}
            type="button"
            role="radio"
            aria-checked={on}
            onClick={() => onChange(o.value)}
            className="inline-flex items-center min-h-touch px-2 rounded-md text-sm cursor-pointer transition-colors hover:bg-[var(--color-bg-hover)]"
            style={{ color: on ? C.textPrimary : C.textMuted, background: on ? C.accentSubtle : undefined }}
          >
            {t(o.key)}
          </button>
        );
      })}
    </div>
  );
}
