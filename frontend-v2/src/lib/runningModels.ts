import type { RuntimeLiveStatus } from "@/lib/types";

type LiveView = { live: Record<string, Pick<RuntimeLiveStatus, "reachable" | "served_model">>; watcher_enabled: boolean };

/**
 * How many models run now ("2 running" at Models, template 24.12.2026): the
 * different models the runtime watcher last saw served — its stored view,
 * no probe of its own. A slot row and its model row serve the same model, so
 * models are counted, not rows. null = not known (watcher off, no answer).
 */
export function runningModels(resp: LiveView | undefined | null): number | null {
  if (!resp || !resp.watcher_enabled) return null;
  const served = new Set<string>();
  for (const entry of Object.values(resp.live ?? {})) {
    if (entry?.reachable && entry.served_model) served.add(entry.served_model);
  }
  return served.size;
}
