"use client";

/**
 * GroupGateCard — the group stops and asks the operator. Sits directly above the
 * composer so that question and answer field form one block.
 *
 * Design decision (not obvious): the card is not a modal and
 * blocks nothing. The composer below stays usable — the footer
 * says so explicitly — because a real answer is more often a sentence than a
 * yes/no. The two buttons are the shortcut, not the only way.
 */
import { C } from "@/lib/colors";
import { useTranslations } from "next-intl";

interface GroupGateCardProps {
  question: string;
  onApprove: () => void;
  onReject: () => void;
  /** Answer is on its way — both buttons off, so a double click does not
   *  submit two round decisions. */
  busy?: boolean;
}

export function GroupGateCard({ question, onApprove, onReject, busy = false }: GroupGateCardProps) {
  const t = useTranslations("sessions.groups");

  return (
    <div
      className="flex flex-col gap-2 rounded-lg border p-3"
      style={{ borderColor: C.borderAccent, backgroundColor: C.accentSubtle }}
    >
      <span
        className="font-mono text-[10px] uppercase tracking-wider"
        style={{ color: C.accent }}
      >
        {t("gateTitle")}
      </span>

      <p
        className="whitespace-pre-wrap text-sm leading-snug"
        style={{ color: C.textPrimary }}
      >
        {question}
      </p>

      <div className="flex flex-wrap gap-2 pt-0.5">
        <button
          type="button"
          disabled={busy}
          onClick={onApprove}
          className="rounded-md px-3 py-1.5 text-sm font-medium transition-opacity disabled:cursor-not-allowed disabled:opacity-40"
          style={{ backgroundColor: C.accent, color: C.onAccent }}
        >
          {t("gateApprove")}
        </button>
        <button
          type="button"
          disabled={busy}
          onClick={onReject}
          className="rounded-md border px-3 py-1.5 text-sm transition-colors disabled:cursor-not-allowed disabled:opacity-40"
          style={{ borderColor: C.border, color: C.textSecondary }}
        >
          {t("gateReject")}
        </button>
      </div>

      <span className="text-[11px] leading-snug" style={{ color: C.textMuted }}>
        {t("gateFreeText")}
      </span>
    </div>
  );
}
