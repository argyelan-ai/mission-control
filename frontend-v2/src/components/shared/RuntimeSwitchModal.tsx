"use client";

/**
 * RuntimeSwitchModal — Phase 15 T3.1.
 *
 * Replaces the previous `window.confirm()` with a modal that surfaces:
 *   - source / target runtime pair
 *   - image-switch warning when the container image will change (slow path)
 *   - compatibility warnings from the dry-run preview (e.g. tools mismatch)
 *   - in-progress force toggle when the agent is actively working
 *   - submit progress (spinner + long-switch hint after 10s)
 *
 * Re-used by AgentDetailPage's RuntimeSelectionSection and by /runtimes
 * BindAgentModal (T3.3).
 */

import { useEffect, useRef, useState } from "react";
import { useTranslations } from "next-intl";
import { motion, AnimatePresence } from "framer-motion";
import { useBodyScrollLock } from "@/hooks/useBodyScrollLock";
import { AlertTriangle, Check, Loader2, Lock, RefreshCw, RotateCcw, X, Zap, Box } from "lucide-react";
import type { Agent, Harness, RuntimeSwitchPreview, RuntimeSwitchSummary } from "@/lib/types";
import { api } from "@/lib/api";
import { useQuery, useQueryClient } from "@tanstack/react-query";
import { notify } from "@/lib/notify";
import { C, STATUS, STATUS_TEXT, alpha } from "@/lib/colors";
import { humanApiError } from "@/components/shared/HostRecipeSwitcher";

// Labels live in messages (runtimeSwitch.steps.<key>).
const SWITCH_STEPS = ["rendering", "restarting", "waiting_healthy", "done"] as const;

interface Props {
  open: boolean;
  onClose: () => void;
  agent: Agent;
  /** Target runtime slug or id. */
  targetRuntimeId: string | null;
  /** Optional callback fired with the SwitchResult on success. */
  onSwitched?: (result: RuntimeSwitchPreview | null) => void;
  /** Mutation function — caller controls retry/error display via this fn.
   *  Must throw on failure so we can surface the message. */
  onConfirm: (params: { force_when_in_progress: boolean; harness?: Harness }) => Promise<RuntimeSwitchPreview | null>;
}

const RUNTIME_TYPE_COLOR: Record<string, string> = {
  lmstudio: C.info,          // status-info — local API, info-blue
  vllm_docker: C.online,     // status-online — running container, online-green
  unsloth: C.warning,        // status-warning — fine-tune, warm-amber
  openai_compatible: C.accent, // #EBE8DE — achromatic accent
  cloud: C.textDim,          // #6E6E6E — external, neutral
  // Phase 24 (Hermes) — mirror of RuntimePill.RUNTIME_TYPE_COLOR. Single-SoT
  // extraction is deferred to v0.9 per 24-CONTEXT.md L-F.
  hermes: C.accentHover, // hermes — helle Teal-Stufe
};

function MiniRuntimeChip({ runtime }: { runtime: RuntimeSwitchSummary }) {
  const color = RUNTIME_TYPE_COLOR[runtime.runtime_type] ?? C.textDim;
  return (
    <span
      className="inline-flex items-center gap-2 font-mono text-[11px] px-2 py-1 rounded-md"
      style={{
        backgroundColor: alpha(color, 0.08),
        color: "var(--color-text-secondary)",
        border: `1px solid ${alpha(color, 0.2)}`,
      }}
    >
      <span className="w-1.5 h-1.5 rounded-full" style={{ backgroundColor: color }} />
      {runtime.display_name}
      {runtime.model_identifier && (
        <span className="text-[var(--color-text-muted)]">· {runtime.model_identifier}</span>
      )}
    </span>
  );
}

export function RuntimeSwitchModal({
  open,
  onClose,
  agent,
  targetRuntimeId,
  onConfirm,
  onSwitched,
}: Props) {
  const t = useTranslations("runtimeSwitch");
  const [forceWhenInProgress, setForceWhenInProgress] = useState(false);
  const [submitting, setSubmitting] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [longSwitch, setLongSwitch] = useState(false);
  const [completed, setCompleted] = useState<RuntimeSwitchPreview | null>(null);
  // ADR-060/ADR-064 — host agents with a HostHarnessAdapter switch in place:
  // same PATCH /agents/{id} endpoint, but the backend reloads a single host
  // session instead of spinning up a parallel container. Whether an adapter
  // exists is the BACKEND's answer (`agent.runtime_switchable`, derived from
  // host_harness_adapter.runtime_switch_availability) — the old hardcoded
  // `harness === "hermes"` compare went stale the moment grok/kimi/claude
  // adapters were registered. Host harness values stay outside the
  // cli-bridge-facing `Harness` union, so they are never fed into the harness
  // selector / compat matrix below — hence the `!isHostInplace` guards.
  const isHostInplace = agent.agent_runtime === "host" && agent.runtime_switchable;
  const [selectedHarness, setSelectedHarness] = useState<Harness | undefined>(
    isHostInplace ? undefined : (agent.harness as Harness | undefined) ?? undefined,
  );
  const [reloading, setReloading] = useState(false);
  const longSwitchTimer = useRef<ReturnType<typeof setTimeout> | null>(null);
  const qc = useQueryClient();

  // ADR-056 — harness x runtime compatibility matrix, backs the harness
  // selector above the preview.
  const { data: compatMatrix, isLoading: compatMatrixLoading } = useQuery({
    queryKey: ["compat-matrix"],
    queryFn: () => api.runtimes.compatMatrix(),
    staleTime: 60_000,
  });

  // Dry-run preview — runs as soon as the modal opens.
  const { data: preview, isLoading: previewLoading, error: previewError } = useQuery({
    queryKey: ["runtime-switch-preview", agent.id, targetRuntimeId, selectedHarness],
    queryFn: () =>
      api.agents.previewRuntimeSwitch(agent.id, {
        runtime_id: targetRuntimeId!,
        force_when_in_progress: true, // preview always allowed; we gate at submit
        harness: selectedHarness,
      }),
    enabled: open && !!targetRuntimeId,
    staleTime: 0,  // D-07: jeder Modal-Open triggert frischen Probe
    retry: false,
  });

  // Compat-matrix entry for the switch target, keyed by preview's runtime slug.
  const targetCompat = compatMatrix?.runtimes.find((r) => r.slug === preview?.new_runtime?.slug);

  // ADR-056 follow-up — a preselected harness (e.g. inherited from agent.harness)
  // can be incompatible with the switch target even though the <select> keeps
  // it as its value. Block submit in that case and surface the reason.
  const selectedHarnessIncompatible =
    !!selectedHarness && !!targetCompat && !targetCompat.compatible_harnesses.includes(selectedHarness);
  const selectedHarnessIncompatibleReason = selectedHarness ? targetCompat?.reasons[selectedHarness] : undefined;

  // Live switch progress — polled only while a submit is in flight.
  const { data: progress } = useQuery({
    queryKey: ["runtime-switch-progress", agent.id],
    queryFn: () => api.agents.runtimeSwitchProgress(agent.id),
    enabled: open && submitting,
    refetchInterval: 1_500,
  });

  useEffect(() => {
    if (!open) {
      setForceWhenInProgress(false);
      setSubmitting(false);
      setError(null);
      setLongSwitch(false);
      setCompleted(null);
      if (longSwitchTimer.current) {
        clearTimeout(longSwitchTimer.current);
        longSwitchTimer.current = null;
      }
    } else {
      setSelectedHarness(isHostInplace ? undefined : ((agent.harness ?? undefined) as Harness | undefined));
    }
  }, [open, agent.harness, isHostInplace]);

  const isBusy = !!agent.current_task_id;
  const previewErrMsg = previewError ? (previewError as Error).message : null;

  // Phase 24 (Hermes) — single_instance runtimes cannot be the source or
  // target of a switch. Backend (plan 03) is authoritative; this gates UX.
  const targetLocked = preview?.new_runtime?.single_instance === true;
  const sourceLocked = preview?.old_runtime?.single_instance === true;
  const singleInstanceBlocked = targetLocked || sourceLocked;
  // ADR-060 — a host-inplace agent's *current* runtime row is the
  // single-instance Hermes row itself (sourceLocked would otherwise fire on
  // every switch). The backend's `_is_host_inplace()` bypasses that hard
  // block for adapter-backed hosts; mirror it here instead of hard-locking
  // the picker.
  const blockedBySingleInstance = singleInstanceBlocked && !isHostInplace;

  const handleSubmit = async () => {
    setSubmitting(true);
    setError(null);
    longSwitchTimer.current = setTimeout(() => setLongSwitch(true), 10_000);
    try {
      const result = await onConfirm({ force_when_in_progress: forceWhenInProgress, harness: selectedHarness });
      onSwitched?.(result ?? null);
      setCompleted(result ?? preview ?? null);
    } catch (e) {
      // Das Backend schickt Gründe als ganze Sätze im `detail` (z.B. 422
      // „omp braucht eine gebundene Runtime"). Ungefiltert stünde hier
      // `API 422: {"detail":"…"}` — der Operator soll den Satz lesen, nicht
      // das JSON drumherum. Gleiches Muster wie im Rezept-Umschalter.
      setError(humanApiError(e as Error) || t("failed"));
    } finally {
      setSubmitting(false);
      if (longSwitchTimer.current) {
        clearTimeout(longSwitchTimer.current);
        longSwitchTimer.current = null;
      }
      setLongSwitch(false);
    }
  };

  // iOS-safe scroll lock (M4)
  useBodyScrollLock(open);

  // Esc closes (panel register rule 4) — blocked while a switch is in flight,
  // same as the backdrop click below.
  useEffect(() => {
    if (!open) return;
    const handler = (e: KeyboardEvent) => {
      if (e.key === "Escape" && !submitting) onClose();
    };
    window.addEventListener("keydown", handler);
    return () => window.removeEventListener("keydown", handler);
  }, [open, submitting, onClose]);

  return (
    <AnimatePresence>
      {open && (
        <motion.div
          initial={{ opacity: 0 }}
          animate={{ opacity: 1 }}
          exit={{ opacity: 0 }}
          transition={{ duration: 0.15 }}
          className="fixed inset-0 z-50 flex items-end sm:items-center justify-center sm:p-4 bg-[var(--color-scrim)]/60"
          style={{ paddingBottom: "env(safe-area-inset-bottom)" }}
          onClick={() => !submitting && onClose()}
        >
          {/* Drag indicator — mobile only */}
          <div className="sm:hidden absolute bottom-[calc(92dvh-0.5rem)] left-1/2 -translate-x-1/2 z-10 w-8 h-1 rounded-full pointer-events-none" style={{ backgroundColor: "var(--color-bg-hover)" }} />

          <motion.div
            initial={{ opacity: 0, y: 32 }}
            animate={{ opacity: 1, y: 0 }}
            exit={{ opacity: 0, y: 32 }}
            transition={{ duration: 0.22, ease: [0.16, 1, 0.3, 1] }}
            className="relative w-full mx-2 rounded-t-2xl rounded-b-none sm:mx-0 sm:max-w-lg sm:rounded-2xl overflow-hidden max-h-[92dvh] sm:max-h-[88vh] flex flex-col"
            onClick={(e) => e.stopPropagation()}
            style={{
              backgroundColor: "var(--color-bg-elevated)",
              border: "1px solid var(--color-border)",
              boxShadow: `0 4px 24px ${alpha(C.shadow, 0.5)}, 0 1px 2px ${alpha(C.shadow, 0.3)}`,
            }}
          >
              {/* Header */}
              <div className="flex items-center justify-between p-5 border-b shrink-0" style={{ borderColor: "var(--color-border)" }}>
                <div className="flex items-center gap-2">
                  <RotateCcw size={16} style={{ color: C.accent }} />
                  <h2 className="text-sm font-semibold" style={{ color: "var(--color-text-primary)" }}>
                    {t("title", { name: agent.name })}
                  </h2>
                </div>
                <button
                  onClick={() => !submitting && onClose()}
                  disabled={submitting}
                  className="p-1 rounded-md hover:bg-[var(--color-bg-hover)] cursor-pointer disabled:cursor-not-allowed"
                >
                  <X size={14} style={{ color: "var(--color-text-muted)" }} />
                </button>
              </div>

              {completed !== null ? (
                <div className="flex flex-col items-center gap-2 py-10 px-5">
                  <span className="text-sm font-medium" style={{ color: STATUS_TEXT.online }}>
                    {t("complete")}
                  </span>
                  <span className="text-sm text-center" style={{ color: C.textSecondary }}>
                    {t("nowRuns", {
                      agent: agent.name,
                      model: completed.new_runtime.model_identifier ?? completed.new_runtime.display_name,
                      runtime: completed.new_runtime.display_name,
                    })}
                  </span>
                  {/* Task #26 — the switch DB/config change and the agent
                      restart that makes it actually take effect are no
                      longer implicitly the same thing to the operator: say
                      out loud whether the restart ran. */}
                  {completed.restart_failed ? (
                    <div
                      className="flex items-start gap-2 mt-1 p-2.5 rounded-lg text-[12px] text-left max-w-sm"
                      style={{
                        backgroundColor: alpha(C.warning, 0.08),
                        border: `1px solid ${alpha(C.warning, 0.25)}`,
                        color: STATUS_TEXT.warning,
                      }}
                      data-testid="restart-failed-note"
                    >
                      <AlertTriangle size={13} className="mt-0.5 shrink-0" />
                      <div>
                        <div className="font-medium">{t("restartFailedTitle")}</div>
                        <div className="opacity-80">
                          {completed.restart_skip_reason
                            ? t("restartFailedBodyReason", { reason: completed.restart_skip_reason })
                            : t("restartFailedBody")}
                        </div>
                      </div>
                    </div>
                  ) : completed.restart_skipped ? (
                    <div
                      className="flex items-start gap-2 mt-1 p-2.5 rounded-lg text-[12px] text-left max-w-sm"
                      style={{
                        backgroundColor: alpha(C.warning, 0.08),
                        border: `1px solid ${alpha(C.warning, 0.25)}`,
                        color: STATUS_TEXT.warning,
                      }}
                      data-testid="restart-skipped-note"
                    >
                      <AlertTriangle size={13} className="mt-0.5 shrink-0" />
                      <div>
                        <div className="font-medium">{t("restartPendingTitle")}</div>
                        <div className="opacity-80">
                          {completed.restart_skip_reason ?? t("restartSkippedFallback")}
                        </div>
                      </div>
                    </div>
                  ) : (
                    <div
                      className="flex items-center gap-1.5 mt-1 text-[12px]"
                      style={{ color: STATUS_TEXT.online }}
                      data-testid="restart-done-note"
                    >
                      <Check size={12} />
                      {t("restartDone")}
                    </div>
                  )}
                  <button
                    onClick={() => {
                      setCompleted(null);
                      onClose();
                    }}
                    className="mt-3 text-[12px] px-4 py-1.5 rounded-lg cursor-pointer transition-all"
                    style={{ backgroundColor: C.accent, color: C.onAccent }}
                  >
                    {t("close")}
                  </button>
                </div>
              ) : (
                <>
              {/* Body */}
              <div className="p-5 space-y-4 overflow-y-auto flex-1">
                {/* Harness selector (ADR-056) — not applicable to host-inplace
                    agents: Hermes is fixed to the "hermes" harness, which is
                    intentionally outside the cli-bridge compat matrix. */}
                {!isHostInplace && (
                <div className="space-y-1.5">
                  <label
                    htmlFor="harness-select"
                    className="text-[12px] font-medium"
                    style={{ color: "var(--color-text-secondary)" }}
                  >
                    {t("harnessLabel")}
                  </label>
                  <select
                    id="harness-select"
                    value={selectedHarness ?? ""}
                    onChange={(e) => setSelectedHarness((e.target.value || undefined) as Harness | undefined)}
                    disabled={agent.harness == null && compatMatrixLoading}
                    className="w-full text-[12px] px-2.5 py-1.5 rounded-lg cursor-pointer disabled:cursor-not-allowed disabled:opacity-50"
                    style={{
                      backgroundColor: "var(--color-bg-elevated)",
                      border: "1px solid var(--color-border)",
                      color: "var(--color-text-primary)",
                    }}
                  >
                    {agent.harness == null && (
                      <option value="">{t("harnessDefault")}</option>
                    )}
                    {compatMatrix?.harnesses.map((h) => {
                      const incompatible = targetCompat ? !targetCompat.compatible_harnesses.includes(h.key) : false;
                      const reason = targetCompat?.reasons[h.key];
                      return (
                        <option
                          key={h.key}
                          value={h.key}
                          disabled={incompatible}
                          title={incompatible ? reason : undefined}
                        >
                          {incompatible ? t("harnessOptionIncompatible", { label: h.label }) : h.label}
                        </option>
                      );
                    })}
                  </select>
                  {selectedHarnessIncompatible && (
                    <div
                      className="text-[11px]"
                      style={{ color: STATUS_TEXT.error }}
                      data-testid="harness-incompatible-reason"
                    >
                      {selectedHarnessIncompatibleReason ?? t("harnessIncompatibleFallback")}
                    </div>
                  )}
                </div>
                )}

                {/* Side-by-side runtime preview */}
                {previewLoading && (
                  <div className="flex items-center gap-2 text-[12px] text-[var(--color-text-muted)]">
                    <Loader2 size={12} className="animate-spin" />
                    {t("checking")}
                  </div>
                )}
                {previewErrMsg && (
                  <div
                    className="flex items-start gap-2 p-3 rounded-lg text-[12px]"
                    style={{
                      backgroundColor: alpha(C.error, 0.08),
                      border: `1px solid ${alpha(C.error, 0.25)}`,
                      color: STATUS_TEXT.error,
                    }}
                  >
                    <AlertTriangle size={13} className="mt-0.5 shrink-0" />
                    <div>
                      <div className="font-medium">{t("blockedTitle")}</div>
                      <div className="opacity-80">{previewErrMsg}</div>
                    </div>
                  </div>
                )}
                {preview && (
                  <div className="space-y-3">
                    <div className="flex items-center gap-3 flex-wrap">
                      {preview.old_runtime ? (
                        <MiniRuntimeChip runtime={preview.old_runtime} />
                      ) : (
                        <span className="font-mono text-[11px] text-[var(--color-text-muted)]">{t("noRuntime")}</span>
                      )}
                      <span
                        className={singleInstanceBlocked ? "opacity-50 cursor-not-allowed" : ""}
                        style={{ color: "var(--color-text-muted)" }}
                      >
                        →
                      </span>
                      <span
                        className={singleInstanceBlocked ? "opacity-50 cursor-not-allowed" : ""}
                        aria-disabled={singleInstanceBlocked || undefined}
                      >
                        <MiniRuntimeChip runtime={preview.new_runtime} />
                      </span>
                    </div>

                    {/* Single-instance lock banner (Phase 24 / D-10) — hard
                        block for cli-bridge agents only. */}
                    {blockedBySingleInstance && (
                      <div
                        className="flex items-start gap-2 p-3 rounded-lg text-[12px]"
                        style={{
                          backgroundColor: alpha(C.info, 0.08),
                          border: `1px solid ${alpha(C.info, 0.28)}`,
                          color: C.accentHover,
                        }}
                        data-testid="single-instance-lock-banner"
                      >
                        <Lock size={13} className="mt-0.5 shrink-0" />
                        <div>
                          <div className="font-medium">{t("singleInstanceTitle")}</div>
                          <div className="opacity-80">
                            {targetLocked
                              ? t("singleInstanceTarget")
                              : t("singleInstanceSource")}
                          </div>
                        </div>
                      </div>
                    )}

                    {/* In-place switch hint (ADR-060) — replaces the hard
                        lock for adapter-backed host agents (Hermes). The
                        switch reloads the single host session sequentially
                        instead of spinning up a parallel container. */}
                    {isHostInplace && (
                      <div
                        className="flex items-start gap-2 p-3 rounded-lg text-[12px]"
                        style={{
                          backgroundColor: alpha(C.info, 0.08),
                          border: `1px solid ${alpha(C.info, 0.28)}`,
                          color: C.accentHover,
                        }}
                        data-testid="host-inplace-hint"
                      >
                        <RefreshCw size={13} className="mt-0.5 shrink-0" />
                        <div>
                          <div className="font-medium">{t("inplaceTitle")}</div>
                          <div className="opacity-80">{t("inplaceBody")}</div>
                        </div>
                      </div>
                    )}

                    {/* Image-switch banner */}
                    {preview.image_switched && (
                      <div
                        className="flex items-start gap-2 p-3 rounded-lg text-[12px]"
                        style={{
                          backgroundColor: alpha(C.warning, 0.08),
                          border: `1px solid ${alpha(C.warning, 0.25)}`,
                          color: STATUS_TEXT.warning,
                        }}
                      >
                        <Box size={13} className="mt-0.5 shrink-0" />
                        <div>
                          <div className="font-medium">{t("imageTitle")}</div>
                          <div className="opacity-80">{t("imageBody")}</div>
                        </div>
                      </div>
                    )}

                    {/* Compatibility warnings */}
                    {preview.warnings.length > 0 && (
                      <div
                        className="p-3 rounded-lg text-[12px] space-y-1"
                        style={{
                          backgroundColor: alpha(C.warning, 0.08),
                          border: `1px solid ${alpha(C.warning, 0.25)}`,
                          color: STATUS_TEXT.warning,
                        }}
                      >
                        <div className="flex items-center gap-1.5 font-medium">
                          <AlertTriangle size={12} />
                          {t("notes")}
                        </div>
                        <ul className="list-disc pl-5 opacity-90">
                          {preview.warnings.map((w, i) => (
                            <li key={i}>{w}</li>
                          ))}
                        </ul>
                      </div>
                    )}
                  </div>
                )}

                {/* In-progress force toggle */}
                {isBusy && (
                  <div
                    className="p-3 rounded-lg text-[12px] space-y-2"
                    style={{
                      backgroundColor: alpha(C.error, 0.06),
                      border: `1px solid ${alpha(C.error, 0.22)}`,
                      color: STATUS_TEXT.error,
                    }}
                  >
                    <div className="flex items-center gap-1.5 font-medium">
                      <Zap size={12} />
                      {t("busyTitle")}
                    </div>
                    <div className="opacity-80">
                      {t.rich("busyBody", {
                        taskId: agent.current_task_id?.slice(0, 8) ?? "",
                        id: (chunks) => <span className="font-mono">{chunks}</span>,
                      })}
                    </div>
                    <label className="flex items-center gap-2 cursor-pointer pt-1">
                      <input
                        type="checkbox"
                        checked={forceWhenInProgress}
                        onChange={(e) => setForceWhenInProgress(e.target.checked)}
                        className="w-3.5 h-3.5 cursor-pointer"
                      />
                      <span>{t("force")}</span>
                    </label>
                  </div>
                )}

                {/* Live progress stepper */}
                {submitting && progress?.step !== "rolled_back" && (
                  <div className="space-y-1.5" data-testid="switch-progress-stepper">
                    {SWITCH_STEPS.map((step, i) => {
                      const activeIdx = SWITCH_STEPS.findIndex((s) => s === progress?.step);
                      const isDone = activeIdx >= 0 && i < activeIdx;
                      const isActive = i === activeIdx;
                      return (
                        <div
                          key={step}
                          className="flex items-center gap-2 text-[12px]"
                          style={{
                            color: isDone
                              ? STATUS_TEXT.online
                              : isActive
                                ? C.accent
                                : C.textSecondary,
                          }}
                        >
                          {isDone ? (
                            <Check size={12} style={{ color: STATUS.online }} />
                          ) : isActive ? (
                            <Loader2 size={12} className="animate-spin" />
                          ) : (
                            <span className="w-3 h-3 inline-block" />
                          )}
                          {t(`steps.${step}`)}
                        </div>
                      );
                    })}
                  </div>
                )}

                {/* Rolled-back banner */}
                {progress?.step === "rolled_back" && (
                  <div
                    className="flex items-start gap-2 p-3 rounded-lg text-[12px]"
                    style={{
                      backgroundColor: alpha(C.error, 0.08),
                      border: `1px solid ${alpha(C.error, 0.25)}`,
                      color: STATUS_TEXT.error,
                    }}
                    data-testid="rolled-back-banner"
                  >
                    <AlertTriangle size={13} className="mt-0.5 shrink-0" />
                    <div>
                      <div className="font-medium">{t("rolledBack")}</div>
                      {progress.error && <div className="opacity-80">{progress.error}</div>}
                    </div>
                  </div>
                )}

                {/* Long-switch hint */}
                {longSwitch && (
                  <div className="flex items-center gap-2 text-[11px] text-[var(--color-text-muted)]">
                    <Loader2 size={12} className="animate-spin" />
                    {t("longSwitch")}
                  </div>
                )}

                {/* Submit error */}
                {error && (
                  <div
                    className="p-3 rounded-lg text-[12px]"
                    style={{
                      backgroundColor: alpha(C.error, 0.08),
                      border: `1px solid ${alpha(C.error, 0.25)}`,
                      color: STATUS_TEXT.error,
                    }}
                  >
                    {error}
                  </div>
                )}
              </div>

              {/* Footer */}
              <div className="flex items-center justify-between gap-2 p-4 border-t shrink-0" style={{ borderColor: "var(--color-border)", paddingBottom: "calc(env(safe-area-inset-bottom) + 1rem)" }}>
                <div>
                  {/* ADR-060 — reload button for adapter-backed host agents.
                      Same host lifecycle restart used elsewhere for Hermes
                      (POST /agents/{id}/reset -> _host_agent_lifecycle "restart"). */}
                  {isHostInplace && (
                    <button
                      onClick={async () => {
                        setReloading(true);
                        try {
                          await api.agents.reset(agent.id);
                          qc.invalidateQueries({ queryKey: ["runtimes"] });
                          qc.invalidateQueries({ queryKey: ["agents"] });
                          qc.invalidateQueries({ queryKey: ["agent", agent.id] });
                          notify.success(t("reloaded", { name: agent.name }));
                        } catch (e) {
                          notify.error((e as Error).message || t("reloadFailed"));
                        } finally {
                          setReloading(false);
                        }
                      }}
                      disabled={reloading || submitting}
                      className="flex items-center gap-1.5 text-[12px] px-3 py-1.5 rounded-lg cursor-pointer transition-colors hover:bg-[var(--color-bg-hover)] disabled:cursor-not-allowed disabled:opacity-50"
                      style={{ color: "var(--color-text-secondary)", border: "1px solid var(--color-border)" }}
                    >
                      {reloading ? <Loader2 size={12} className="animate-spin" /> : <RefreshCw size={12} />}
                      {t("reload")}
                    </button>
                  )}
                </div>
                <div className="flex items-center gap-2">
                  <button
                    onClick={onClose}
                    disabled={submitting}
                    className="text-[12px] px-3 py-1.5 rounded-lg cursor-pointer transition-colors hover:bg-[var(--color-bg-hover)] disabled:cursor-not-allowed disabled:opacity-50"
                    style={{ color: "var(--color-text-secondary)" }}
                  >
                    {t("cancel")}
                  </button>
                  <button
                    onClick={handleSubmit}
                    disabled={
                      submitting ||
                      !!previewErrMsg ||
                      blockedBySingleInstance ||
                      selectedHarnessIncompatible ||
                      (isBusy && !forceWhenInProgress)
                    }
                    title={
                      blockedBySingleInstance
                        ? t("singleInstanceTitle")
                        : selectedHarnessIncompatible
                          ? (selectedHarnessIncompatibleReason ?? t("harnessIncompatibleTitle"))
                          : undefined
                    }
                    className="flex items-center gap-1.5 text-[12px] px-3 py-1.5 rounded-lg cursor-pointer transition-all disabled:cursor-not-allowed disabled:opacity-40"
                    style={{ backgroundColor: C.accent, color: C.onAccent }}
                  >
                    {submitting ? <Loader2 size={12} className="animate-spin" /> : <RotateCcw size={12} />}
                    {t("submit")}
                  </button>
                </div>
              </div>
                </>
              )}
          </motion.div>
        </motion.div>
      )}
    </AnimatePresence>
  );
}
