/**
 * uptimeFormat — minute-accurate uptime for the stage corner (spec §2
 * "uptime in mono", PR #443/W3 follow-up).
 *
 * HONESTY RULE (like Stage.tsx's header comment): only from a real
 * timestamp (`RuntimeLiveStatus.serving_since` / `Runtime.serving_since`,
 * both set/cleared by the server — never derived client-side). If the
 * value is missing, not parseable, or lies in the future (client/server
 * clock drift), this function returns `null` — the caller then falls back to the
 * state word ("serving"/"running"), never to an invented number.
 */
export interface UptimeParts {
  hours: number;
  minutes: number;
}

export function formatUptimeParts(
  sinceIso: string | null | undefined,
  now: number = Date.now()
): UptimeParts | null {
  if (!sinceIso) return null;
  const since = Date.parse(sinceIso);
  if (Number.isNaN(since)) return null;
  const deltaMs = now - since;
  if (deltaMs < 0) return null;
  const totalMinutes = Math.floor(deltaMs / 60_000);
  return { hours: Math.floor(totalMinutes / 60), minutes: totalMinutes % 60 };
}

/** Two digits, as in the spec example "down 0 h 03" — pure cosmetics for the
 *  monospace column, no rounding. */
export function pad2(n: number): string {
  return String(n).padStart(2, "0");
}
