"use client";

/**
 * RuntimePill — compact runtime indicator (Phase 15 T3.4).
 *
 * Two variants:
 *   - "default": the live model first, then the box name and context window
 *     (used in AgentDetailPage header / overview).
 *   - "compact": just the type-color dot + display_name (used in AgentCard
 *     mini grid on /agents to keep the card under 200px tall). The model and
 *     window are in its title attribute — there is no room for them at 10px.
 *
 * What leads is deliberate. `display_name` names the BOX ("Spark vLLM
 * (switchbar)"); `model_identifier` is what the runtime watcher keeps in step
 * with the engine. Showing the box name first is how "Laguna" stayed on screen
 * after the Spark had been switched to DeepSeek (08.08.).
 *
 * Host (Boss) and openclaw (Henry) agents fall back to a muted scope chip.
 */

import { useTranslations } from "next-intl";
import { Lock } from "lucide-react";
import type { Agent } from "@/lib/types";
import { useRuntimeRows } from "@/lib/runtimeRows";
import { C, alpha } from "@/lib/colors";
import { fmtCtx } from "@/lib/utils";

export const RUNTIME_TYPE_COLOR: Record<string, string> = {
  lmstudio: C.info,          // status-info — local API, info-blue
  vllm_docker: C.online,     // status-online — running container, online-green
  unsloth: C.warning,        // status-warning — fine-tune, warm-amber
  openai_compatible: C.dataClay, // data clay — the one chromatic category in this map
  cloud: C.textDim,          // text-dim — external, neutral
  // Phase 24 (Hermes) — brightest neutral: a second clay step would sit too
  // close to openai_compatible (palette.categories.test keeps all pairs apart).
  hermes: C.textPrimary,
};

/** A slot row's name already carries the model ("BOX-A :8000 · <model>",
 *  written by the backend; rows written before 2026-12 read "BOX-A :8000
 *  (aktuell: <model>)" until the next backend start renames them). Where the
 *  pill leads with the model itself, that suffix said it a second time
 *  (round-3 t3 NICE-5b) — only the box part is shown next to it. The full
 *  name stays in the tooltip. */
const SERVED_SUFFIX = /\s*\((?:aktuell|current):[^()]*\)\s*$/i;
const SLOT_MODEL_SUFFIX = /(:\d+)\s+·\s+[^·]+$/;

export function boxLabel(displayName: string, modelShown: boolean): string {
  if (!modelShown) return displayName;
  return displayName.replace(SERVED_SUFFIX, "").replace(SLOT_MODEL_SUFFIX, "$1").trim() || displayName;
}

interface Props {
  agent: Agent;
  variant?: "default" | "compact";
}

export function RuntimePill({ agent, variant = "default" }: Props) {
  const t = useTranslations("agents");
  // The unprobed rows (DB only): the pill needs model, box and window, never
  // the live state. Round-2 user test (t4 S-neu-1): reading the probed list
  // made the agent page wait 5.1 s for one sleeping box.
  const { data, isLoading, isError } = useRuntimeRows(!!agent.runtime_id);

  const rt = data?.runtimes.find(
    (r) => r.id === agent.runtime_id || r.slug === agent.runtime_id,
  );

  const isCompact = variant === "compact";

  // Still loading: a quiet placeholder of the pill's own size, never a claim
  // ("no runtime" was false and English for the whole wait).
  if (agent.runtime_id && isLoading) {
    return (
      <span
        role="status"
        aria-label={t("runtimeLoading")}
        data-testid="runtime-pill-loading"
        className={`inline-block rounded-md animate-pulse ${isCompact ? "h-4 w-20" : "h-5 w-40"}`}
        style={{ backgroundColor: "var(--color-bg-elevated)" }}
      />
    );
  }

  if (rt) {
    const color = RUNTIME_TYPE_COLOR[rt.runtime_type] ?? C.textDim;
    const isLocked = rt.single_instance === true;
    const lockTitle = isLocked ? ` · ${t("singleInstanceLocked")}` : "";
    // The window the agent is actually sized against — the same column the
    // backend renders into its env. Shown next to the model because the two
    // change together on an engine switch, and a stale window is as wrong as
    // a stale model name.
    const ctxLabel = rt.max_context_len > 0 ? fmtCtx(rt.max_context_len) : null;
    if (isCompact) {
      return (
        <span
          className="inline-flex items-center gap-1.5 font-mono text-[10px] px-1.5 py-0.5 rounded-md"
          style={{
            backgroundColor: alpha(color, 0.08),
            color: "var(--color-text-secondary)",
            border: `1px solid ${alpha(color, 0.2)}`,
          }}
          title={`${rt.display_name} · ${rt.endpoint}${rt.model_identifier ? ` · ${rt.model_identifier}` : ""}${ctxLabel ? ` · ${ctxLabel} ctx` : ""}${lockTitle}`}
        >
          <span className="w-1.5 h-1.5 rounded-full" style={{ backgroundColor: color }} />
          <span className="truncate max-w-[120px]">{rt.display_name}</span>
          {isLocked && (
            <Lock
              size={10}
              data-testid="runtime-lock-icon"
              aria-label={t("singleInstance")}
              style={{ color }}
            />
          )}
        </span>
      );
    }
    return (
      <span
        className="inline-flex items-center gap-1.5 font-mono text-[12px] px-2 py-0.5 rounded-md max-sm:flex-wrap max-sm:text-[11px]"
        style={{
          backgroundColor: alpha(color, 0.08),
          color: "var(--color-text-secondary)",
          border: `1px solid ${alpha(color, 0.2)}`,
        }}
        title={`${t("runtimePillTitle", { name: rt.display_name, endpoint: rt.endpoint })}${lockTitle}`}
      >
        <span className="w-1.5 h-1.5 rounded-full shrink-0" style={{ backgroundColor: color }} />
        {/* The MODEL leads, the box name follows. display_name is the
            box/purpose label ("Spark vLLM (switchbar)") and says nothing about
            what is running right now; model_identifier is what the watcher
            keeps in step with the engine. Reading the box name first is how
            "Laguna" stayed on screen for a runtime serving DeepSeek. */}
        {rt.model_identifier ? (
          <span className="max-sm:break-words" style={{ overflowWrap: "anywhere" }}>
            {rt.model_identifier}
          </span>
        ) : null}
        <span
          className={rt.model_identifier ? "text-[var(--color-text-muted)]" : "max-sm:break-words"}
        >
          {rt.model_identifier ? "· " : ""}{boxLabel(rt.display_name, !!rt.model_identifier)}
        </span>
        {ctxLabel ? (
          <span className="text-[var(--color-text-muted)] tabular-nums">· {ctxLabel}</span>
        ) : null}
        {isLocked && (
          <Lock
            size={12}
            data-testid="runtime-lock-icon"
            aria-label={t("singleInstance")}
            style={{ color }}
          />
        )}
      </span>
    );
  }

  // Host agent with NO runtime bound — nothing for MC to display, so fall back
  // to a muted scope chip. Note this is not a statement about switchability:
  // an adapter-backed host agent WITH a runtime takes the coloured pill above
  // and can be switched (Agent.runtime_switchable).
  if (agent.agent_runtime === "host") {
    const scope = "host";
    return (
      <span
        className={`inline-flex items-center gap-1.5 font-mono px-${isCompact ? "1.5" : "2"} py-0.5 rounded-md ${isCompact ? "text-[10px]" : "text-[12px]"}`}
        style={{
          backgroundColor: alpha(C.textDim, 0.12),
          color: "var(--color-text-muted)",
          border: `1px solid ${alpha(C.textDim, 0.28)}`,
        }}
        title={`No runtime bound — managed outside Argyelan (${scope})`}
      >
        {agent.model?.split("/").pop() ?? "—"}
        <span className="text-[9px] uppercase tracking-wide">{scope}</span>
      </span>
    );
  }

  // The rows could not be read: say nothing rather than a false "none".
  if (agent.runtime_id && isError) return null;

  // cli-bridge without a matching runtime row — shouldn't happen after
  // migration 0079. Only said once the rows are loaded, and translated.
  return (
    <span className={`text-[var(--color-text-muted)] ${isCompact ? "text-[10px]" : "text-[12px]"}`}>
      {t("noRuntime")}
    </span>
  );
}
