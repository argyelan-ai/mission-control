import type { Agent, Runtime } from "@/lib/types";

export type RuntimeGroup = { label: string | null; runtimes: Runtime[] };

/**
 * Bundle runtimes into vendor groups for <optgroup>, preserving API order.
 *
 * The server already returns the rows grouped (GET /api/v1/runtimes sorts by
 * provider) and ships the label as `provider_label`. This function only makes
 * that structure visible — it does NOT decide membership. Deriving the vendor
 * client-side would be a second copy of a backend rule, which is exactly how
 * the runtime-switch gate drifted apart before.
 *
 * Rows without a recognised vendor (local vLLM, LM Studio, unsloth) collect in
 * a trailing group with `label: null`, matching where the server sorts them.
 */
export function groupRuntimesByProvider(runtimes: Runtime[]): RuntimeGroup[] {
  const groups: RuntimeGroup[] = [];
  for (const rt of runtimes) {
    const label = rt.provider_label ?? null;
    const last = groups[groups.length - 1];
    // Same label as the previous row → same block. Relies on the server's
    // ordering rather than re-sorting, so one source decides the order.
    if (last && last.label === label) {
      last.runtimes.push(rt);
    } else {
      groups.push({ label, runtimes: [rt] });
    }
  }
  return groups;
}

/**
 * Verbund-UI Phase 0 (30.08.2026) — a host-inplace agent can only ever run
 * something physically on ITS OWN box, so a cloud runtime (Anthropic
 * subscription, Ollama Cloud, xAI, …) is never a real candidate for it. This
 * only decides whether to gray a candidate out, never whether the option
 * disappears — see RuntimeSelectionSection in agents/[id]/page.tsx for the
 * "why" reason string shown next to it.
 *
 * `locality` is server-derived (backend/app/routers/runtimes.py::
 * _runtime_locality) and absent/undefined is treated as "local" — an older
 * cached response without the field must not suddenly grey out every
 * runtime for a host-inplace agent.
 */
/**
 * Slot runtime (ADR-078) — pull the fixed box addresses out of the list.
 *
 * In an agent's runtime picker the slot row is almost always the right
 * choice: it is the address under which the box answers, and it follows the
 * model that is currently running. That is why it stands at the top — in its own group,
 * not mixed into the server's provider groups.
 *
 * The order WITHIN both halves stays the server's. Here things are
 * only separated, never sorted — otherwise there would be a second ordering rule.
 */
export function splitSlotRuntimes(runtimes: Runtime[]): { slots: Runtime[]; rest: Runtime[] } {
  return {
    slots: runtimes.filter((rt) => rt.is_slot === true),
    rest: runtimes.filter((rt) => rt.is_slot !== true),
  };
}

/**
 * May this agent run WITHOUT a runtime binding (fallback to the
 * docker-compose environment)?
 *
 * Not for omp: this harness needs a bound runtime, otherwise it starts
 * without a model. The backend rejects releasing the binding with 422 — not
 * offering the option at all is more honest than a click that ends in an
 * error message.
 */
export function allowsRuntimeFallback(harness: Agent["harness"] | undefined): boolean {
  return harness !== "omp";
}

export function isRuntimeBlockedByLocality(_runtime: Runtime, _isHostInplace: boolean): boolean {
  // Deliberately always false: host-inplace agents (cloud-backed CLIs) run
  // cloud runtimes in production — "host-inplace" says nothing about network reachability.
  // A locality filter here would block live operation (review finding).
  // The recipe selection of the slot stage is already filtered by host binding anyway.
  return false;
}
