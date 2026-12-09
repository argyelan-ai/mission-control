"use client";

/**
 * RoundDivider — divider row between two rounds in the group room (ADR-075).
 *
 * Deliberately NOT in accent color: the bright accent (C.accent) carries in the
 * group room via brightness and stays reserved for the unread marker.
 * A round boundary is structure, not a signal — it carries via position
 * (centered, with hairlines) and small mono lettering.
 */
import { useTranslations } from "next-intl";
import { C } from "@/lib/colors";

interface RoundDividerProps {
  round: number;
  /** ISO timestamp, usually the start of the round. */
  time?: string | null;
}

/** HH:MM, 24h, de-CH. A broken timestamp must not kill the divider
 *  row — then the clock time is omitted instead of showing "Invalid Date".
 *  (Deliberately local and not shared: the two group chat registers are
 *  the only users, a new lib module would be more coupling than benefit.) */
function formatClock(raw: string | null | undefined): string | null {
  if (!raw) return null;
  const d = new Date(raw);
  if (Number.isNaN(d.getTime())) return null;
  return d.toLocaleTimeString("de-CH", { hour: "2-digit", minute: "2-digit", hour12: false });
}

export function RoundDivider({ round, time }: RoundDividerProps) {
  const t = useTranslations("sessions.groups");
  const label = t("roundDivider", { round });
  const clock = formatClock(time);

  return (
    // The screen reader does not hear the hairlines — that is why the role
    // "separator" carries the round name as a label, not just the visuals.
    <div
      role="separator"
      aria-label={label}
      className="flex items-center gap-3 px-4 md:px-5 py-3 select-none"
    >
      <span className="h-px flex-1" style={{ backgroundColor: C.borderSubtle }} aria-hidden />
      <span className="flex items-center gap-1.5 font-mono text-[10px] uppercase tracking-[0.14em] whitespace-nowrap">
        <span style={{ color: C.textMuted }}>{label}</span>
        {clock && (
          <>
            <span aria-hidden style={{ color: C.textDim }}>
              ·
            </span>
            <span style={{ color: C.textDim }}>{clock}</span>
          </>
        )}
      </span>
      <span className="h-px flex-1" style={{ backgroundColor: C.borderSubtle }} aria-hidden />
    </div>
  );
}
