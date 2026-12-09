"use client";

import { useContext } from "react";
import { QueryClient, QueryClientContext, useQuery } from "@tanstack/react-query";
import { api } from "@/lib/api";
import { RUNTIME_ROWS_QUERY_KEY } from "@/lib/runtimeRows";
import type { HostPulse, Runtime } from "@/lib/types";

/**
 * The box a chat's model runs on and how fast it is. These facts used to
 * stand in their own line under the composer ("Box · model · 75 tok/s").
 * The operator removed that line (29.11.2026): the model is named once, in
 * the composer's chip (the box in its tooltip), the speed stands in the
 * muted line under the chat title (`ChatHeaderSubline`).
 */

/** The box part: the runtime's head box plus its duo members. */
export function boxLabel(runtime: Pick<Runtime, "host" | "member_hosts"> | null | undefined): string | null {
  if (!runtime?.host) return null;
  const names = [runtime.host.display_name, ...(runtime.member_hosts ?? []).map((m) => m.display_name)]
    .filter((n): n is string => !!n);
  return [...new Set(names)].join(" + ") || null;
}

/**
 * Live tok/s only while this chat streams and only when the box measures it
 * (GET /hosts/{id}/pulse, `now_tps` — the same number the runtimes stage
 * shows). It is the speed of the whole box: other chats on the same box
 * count in, which the tooltip says.
 */
export function liveTps(pulse: HostPulse | undefined, streaming: boolean): number | null {
  if (!streaming || !pulse?.available || pulse.now_tps == null) return null;
  const tps = Math.round(pulse.now_tps);
  return tps > 0 ? tps : null;
}

/**
 * The last speed the box measured, for a chat at rest: the newest pulse point
 * above zero (the ring the runtimes stage draws). null = nothing measured.
 */
export function lastTps(pulse: HostPulse | undefined): number | null {
  if (!pulse?.available) return null;
  for (let i = pulse.points.length - 1; i >= 0; i--) {
    const tps = Math.round(pulse.points[i].tps);
    if (tps > 0) return tps;
  }
  return null;
}

/**
 * A model id as a person reads it: no provider path ("mc-openai/…") and no
 * "custom:" prefix — nothing else is cut. The family name and a numeric tail
 * ("-1017", "-2411", "-0528") are what tell two models apart, and the
 * composer chip is the only place the model is named (critic 21.11.2026: a
 * rule that dropped them turned "Qwen-V3" into "V3" and "Mistral-Large-2411"
 * into "Mistral-Large"). A display name from the model catalogue wins when
 * the caller has one. Empty is null, so a caller's `?? id` still catches it.
 */
export function shortModelName(id: string | null | undefined, displayName?: string | null): string | null {
  if (displayName && displayName.trim()) return displayName.trim();
  if (!id || !id.trim()) return null;
  let name = id.trim().replace(/^custom:/i, "");
  // "provider/model" has no spaces; "GPT-5.1 / codex" is a label, not a path.
  if (!/\s/.test(name)) name = name.slice(name.lastIndexOf("/") + 1);
  return name.trim() || null;
}

const clean = (v: string | null | undefined): string | null => (v && v.trim() ? v : null);

/**
 * The model a chat runs, one chain for every place that names it (the
 * composer chip and anything that names it again): what the running session
 * says (transcript usage, then the CLI's own settings), then the chat's pair
 * as MC stores it — a further chat's own record row, else the agent's
 * binding — and last the bound runtime's model id. A further chat's stream
 * has no session facts at all (operator finding 29.11.2026: the chip said
 * "—" while the line below named the model).
 */
export function chatModelId(facts: {
  usageModel?: string | null;
  capabilitiesModel?: string | null;
  chatModel?: string | null;
  agentModel?: string | null;
  runtimeModel?: string | null;
}): string | null {
  return (
    clean(facts.usageModel) ??
    clean(facts.capabilitiesModel) ??
    clean(facts.chatModel) ??
    clean(facts.agentModel) ??
    clean(facts.runtimeModel)
  );
}

export type ChatBox = {
  /** "Box A" / "Box A + Box B"; null = cloud or unknown. */
  box: string | null;
  /** The bound runtime's model id (last link of `chatModelId`). */
  runtimeModel: string | null;
  /** Tokens per second; null = no box or never measured. */
  tps: number | null;
  /** true = measured now while this chat streams; false = last measured. */
  live: boolean;
};

const NO_BOX: ChatBox = { box: null, runtimeModel: null, tps: null, live: false };

// Outside a query client (a chat rendered on its own, e.g. in a unit test)
// nothing is looked up: the queries run disabled against this idle client
// instead of throwing.
const IDLE_CLIENT = new QueryClient();

/** Box, runtime model and speed of the runtime a chat runs on. */
export function useChatBox(runtimeId: string | null, streaming: boolean): ChatBox {
  const client = useContext(QueryClientContext);
  const on = !!client;
  const { data: rows } = useQuery(
    {
      queryKey: RUNTIME_ROWS_QUERY_KEY,
      queryFn: () => api.runtimes.listRows(),
      staleTime: 60_000,
      enabled: on && !!runtimeId,
    },
    client ?? IDLE_CLIENT,
  );
  const runtime = runtimeId ? rows?.runtimes?.find((r) => r.id === runtimeId) ?? null : null;
  const hostId = runtime?.host?.id ?? null;
  const { data: pulse } = useQuery(
    {
      queryKey: ["hosts", hostId, "pulse"],
      queryFn: () => api.hosts.pulse(hostId!),
      enabled: on && !!hostId,
      // Fast while this chat streams, slow at rest (only the last value shows).
      refetchInterval: streaming ? 5_000 : 60_000,
    },
    client ?? IDLE_CLIENT,
  );
  if (!runtime) return NO_BOX;
  const box = boxLabel(runtime);
  const live = box ? liveTps(pulse, streaming) : null;
  return {
    box,
    runtimeModel: clean(runtime.model_identifier ?? null),
    // A cloud model has no box and no measured speed — nothing is shown (K3).
    tps: box ? live ?? lastTps(pulse) : null,
    live: live != null,
  };
}
