import { useEffect, useState } from "react";

import type { ChatSnapshot } from "@/lib/chatCore/session";
import { serverNow } from "@/lib/chatCore/transport";

/**
 * So long without a sign of life is said, while an answer runs. A living program
 * gives one every 30 seconds (`ALIVE_S` of the chat daemon), and the stream
 * brings the newer time 15 seconds later at most (`sse_ping_interval`): up to 45
 * are normal, the rest is room for a slow machine. After 100 seconds the server
 * itself says that nobody knows (`STALE_AFTER`), and that counts more.
 */
const QUIET_AFTER_MS = 60_000;

const quietFor = (heardAt: string | null | undefined): number | null => {
  const ms = serverNow() - Date.parse(heardAt ?? "");
  return ms >= QUIET_AFTER_MS ? Math.floor(ms / 10_000) * 10 : null;
};

/** How long nothing was heard of a turn that should be at work, in tens of
 *  seconds; null = lately enough, or there is nothing to say. Counted by the
 *  server's clock: a phone's can be minutes off. The one rule for the header, its
 *  steps and the line above the field: asked once
 *  for the whole view, so that they never contradict each other. */
export function useQuiet({ store, timeline }: ChatSnapshot): number | null {
  const heardAt = store.state?.heardAt;
  const [, tell] = useState<number | null>(null);
  useEffect(() => {
    const timer = setInterval(() => tell(quietFor(heardAt)), 5_000);
    return () => clearInterval(timer);
  }, [heardAt]);
  return timeline.working !== "yes" || !timeline.since || timeline.waiting ? null : quietFor(heardAt);
}
