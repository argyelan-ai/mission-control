/** Times and lengths of the conversation view. */
import type { useTranslations } from "next-intl";

type T = ReturnType<typeof useTranslations>;

/** A running clock: 0:14 · 12:05 · 1:02:33. */
export function clock(ms: number): string {
  const s = Math.max(0, Math.floor(ms / 1000));
  const two = (n: number) => String(n).padStart(2, "0");
  const h = Math.floor(s / 3600);
  const m = Math.floor(s / 60) % 60;
  return h ? `${h}:${two(m)}:${two(s % 60)}` : `${m}:${two(s % 60)}`;
}

/** Milliseconds between two server times; `null` unless both are known. */
export function between(from: string | null | undefined, to: string | null | undefined): number | null {
  const ms = from && to ? Date.parse(to) - Date.parse(from) : NaN;
  return Number.isFinite(ms) && ms >= 0 ? ms : null;
}

/** "10 sec" · "2 min" · "1 h 5 min". */
export function duration(t: T, ms: number): string {
  const s = Math.max(1, Math.round(ms / 1000));
  if (s < 60) return t("duration.sec", { n: s });
  const m = Math.round(s / 60);
  if (m < 60) return t("duration.min", { n: m });
  return t("duration.hour", { h: Math.floor(m / 60), m: m % 60 });
}

/** The translated reason for a code; an unknown code never shows itself. */
export const reasonText = (t: T, code: string | null | undefined): string => (code && t.has(`reason.${code}`) ? t(`reason.${code}`) : t("reason.failed"));
