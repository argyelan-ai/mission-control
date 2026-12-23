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

/** Why a file could not be attached, with the limit the chat declares. */
export const fileReason = (t: T, reason: string, limits: { bytes: number | null; count: number | null } | null | undefined): string =>
  reason === "too_large" && limits?.bytes ? t("reason.too_large_max", { max: Math.floor(limits.bytes / 1024 / 1024) }) : reason === "too_many_files" ? t("reason.too_many_files", { max: limits?.count ?? 0 }) : reasonText(t, reason);

/** The words for a code that came over the wire; `null` = there are none. Only
 *  a plain code is looked up: `a.b` would be a path. */
export const wordOf = (t: T, group: string, code: string | null | undefined): string | null =>
  code && /^[a-z][a-z_]*$/.test(code) && t.has(`${group}.${code}`) ? t(`${group}.${code}`) : null;

/** The reason for a refusal. A code without words is named as it is: it is the
 *  only thing the operator could pass on. */
export const reasonText = (t: T, code: string | null | undefined): string => wordOf(t, "reason", code) ?? (code ? t("reason.refused_code", { code: code.slice(0, 40) }) : t("reason.failed"));

/** How many of `keys`, in the order of the chat, came behind the last one that
 *  was known. What stands before it was loaded later, but is older. */
export const newBehind = (keys: string[], known: ReadonlySet<string>): number => keys.length - 1 - keys.findLastIndex((k) => known.has(k));
