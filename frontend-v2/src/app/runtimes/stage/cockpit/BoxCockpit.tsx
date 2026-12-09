"use client";

/**
 * BoxCockpit - the drawer per box (spec §4). Replaces the old
 * `RuntimeDetailPanel` as the gear target on the stage (`ActionBar`/`FreeBox`/
 * `AsleepBox`); `RuntimeDetailPanel` now remains only for cloud/unassigned.
 *
 * Desktop: drawer from the right, 420px (SlideOverPanel, `hideHeader` - the
 * header here is custom: box name (Clash 20px) + mono facts instead of the
 * generic panel title). Mobile: bottom sheet at full width, grip on top -
 * both come ready-made from SlideOverPanel (same mechanics as
 * RuntimeDetailPanel/RepoDetailPanel/LoopDetailPanel), Esc/backdrop
 * included. Focus trap: on opening the focus moves to the
 * close button, Tab/Shift-Tab stay within the content (spec §4).
 *
 * Five groups in a fixed anatomy [label 92px | content] (`.cockpit-grp` in
 * globals.css), hairlines in between, no boxes in boxes - just like the
 * mockup (`.dw2 .grp`). For a duo, additionally a switcher in the header
 * ("DGX Spark | GX10") to switch between the members of the same stage
 * without closing the drawer.
 */

import { useEffect, useMemo, useRef, useState } from "react";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { useTranslations } from "next-intl";
import { RefreshCw, RotateCcw, X } from "lucide-react";
import { api } from "@/lib/api";
import { C } from "@/lib/colors";
import type { Device, Host, Runtime } from "@/lib/types";
import { SlideOverPanel } from "@/components/shared/SlideOverPanel";
import { humanApiError } from "@/components/shared/HostRecipeSwitcher";
import { useAppStore } from "@/lib/store";
import { parseStopConflict } from "../ActionBar";
import { TelemetryChart } from "./TelemetryChart";
import { ModeList } from "./ModeList";
import { AutostartGroup } from "./AutostartGroup";
import { ConnectionGroup } from "./ConnectionGroup";
import { useHeadConflictText } from "@/components/heads/HeadOccupancy";
import { RecipeGroup } from "./RecipeGroup";
import { WakeBoxButton } from "../WakeBoxButton";

export interface BoxCockpitMember {
  host: Host;
  role: "head" | "worker" | null;
  device?: Device;
  /**
   * The slot runtime of this box (ADR-078, `is_slot=true`) - team lead finding
   * 2026-09-06: the connection URL must ALWAYS show this address, not that
   * of the running engine (`runtime` below may hang on the LAN address,
   * while the slot row is the stable address that agents attach to).
   */
  slot?: Runtime | null;
}

function GroupRow({ label, children, first, testId }: { label: string; children: React.ReactNode; first?: boolean; testId: string }) {
  return (
    <div
      className="cockpit-grp px-4 py-4"
      style={{ borderTop: first ? "none" : `1px solid ${C.borderSubtle}` }}
      data-testid={testId}
    >
      <span className="font-mono uppercase pt-0.5" style={{ fontSize: "10px", letterSpacing: "0.14em", color: C.textMuted }}>
        {label}
      </span>
      <div className="min-w-0">{children}</div>
    </div>
  );
}

function focusables(root: HTMLElement | null): HTMLElement[] {
  if (!root) return [];
  return Array.from(
    root.querySelectorAll<HTMLElement>(
      'button:not([disabled]), a[href], input:not([disabled]), [tabindex]:not([tabindex="-1"])'
    )
  ).filter((el) => el.offsetParent !== null);
}

export function BoxCockpit({
  open,
  onClose,
  members,
  activeHostId,
  onSwitchActive,
  runtime,
}: {
  open: boolean;
  onClose: () => void;
  /** All boxes of this stage (1 = solo/free/asleep, 2 = duo). */
  members: BoxCockpitMember[];
  activeHostId: string | null;
  onSwitchActive: (hostId: string) => void;
  /** The runtime of this stage - null for a free box without a slot. */
  runtime: Runtime | null;
}) {
  const t = useTranslations("runtimes.cockpit");
  const tWake = useTranslations("runtimes.wakeBox");
  const headConflictText = useHeadConflictText();
  const tHosts = useTranslations("runtimes.hosts");
  const currentUser = useAppStore((s) => s.currentUser);
  const isAdmin = currentUser?.role === "admin";
  const queryClient = useQueryClient();
  const [error, setError] = useState<string | null>(null);
  const [conflict, setConflict] = useState<ReturnType<typeof parseStopConflict>>(null);
  const contentRef = useRef<HTMLDivElement>(null);
  const closeBtnRef = useRef<HTMLButtonElement>(null);

  const active = useMemo(
    () => members.find((m) => m.host.id === activeHostId) ?? members[0] ?? null,
    [members, activeHostId]
  );
  const siblings = members.filter((m) => m.host.id !== active?.host.id);

  // The box's own check — same query (and cache) as its card. A sleeping box
  // has no telemetry to collect and nothing to restart; the cockpit says it
  // sleeps and offers "Wake" (round-5 re-check L1, t2: "collecting…" with
  // "Restart" next to a box that does not answer).
  const activeId = active?.host.id ?? null;
  const { data: activeMetrics } = useQuery({
    queryKey: ["hosts", activeId, "metrics"],
    queryFn: () => api.hosts.metrics(activeId as string),
    enabled: open && activeId != null,
  });
  const activeAsleep =
    activeMetrics?.reachable === false &&
    (active?.host.power_managed === true || activeMetrics.status === "asleep");

  // Focus trap (spec §4): on opening to the close button, Tab/Shift-Tab
  // stay within the content.
  useEffect(() => {
    if (!open) return;
    closeBtnRef.current?.focus();
  }, [open]);

  useEffect(() => {
    setError(null);
    setConflict(null);
  }, [active?.host.id]);

  const onTrapKeyDown = (e: React.KeyboardEvent) => {
    if (e.key !== "Tab") return;
    const els = focusables(contentRef.current);
    if (els.length === 0) return;
    const first = els[0];
    const last = els[els.length - 1];
    if (e.shiftKey && document.activeElement === first) {
      e.preventDefault();
      last.focus();
    } else if (!e.shiftKey && document.activeElement === last) {
      e.preventDefault();
      first.focus();
    }
  };

  const invalidate = () => {
    queryClient.invalidateQueries({ queryKey: ["runtimes"] });
    queryClient.invalidateQueries({ queryKey: ["runtimes", "live-status"] });
    queryClient.invalidateQueries({ queryKey: ["hosts"] });
  };

  const probeMutation = useMutation({
    mutationFn: () => api.runtimes.probeModel(runtime!.id),
    onSuccess: invalidate,
    onError: (err: Error) => setError(t("reprobeFailed", { message: humanApiError(err) })),
  });
  const restartMutation = useMutation({
    mutationFn: () => api.runtimes.restart(runtime!.id),
    onSuccess: invalidate,
    onError: (err: Error) => setError(headConflictText(err) ?? t("restartFailed", { message: humanApiError(err) })),
  });
  const stopMutation = useMutation({
    mutationFn: (force: boolean) => api.runtimes.stop(runtime!.id, { force }),
    onMutate: () => setError(null),
    onSuccess: (result) => {
      setConflict(null);
      invalidate();
      setError(result.autostart_disabled ? t("stoppedAutostartOff") : null);
    },
    onError: (err: Error) => {
      const parsed = parseStopConflict(err);
      if (parsed) {
        setConflict(parsed);
        return;
      }
      setError(headConflictText(err) ?? t("stopFailed", { message: humanApiError(err) }));
    },
  });

  if (!active) return null;

  // Team lead finding 2026-09-06: the connection URL shows the slot runtime
  // of this box (ADR-078), not `runtime.endpoint` (the running engine may
  // hang on the LAN address instead of the stable address that agents
  // actually attach to). Falls back to `runtime.endpoint` if this box
  // has no slot row of its own (yet).
  const connectionEndpoint = active.slot?.endpoint ?? runtime?.endpoint ?? null;

  const facts = [
    active.role ? (active.role === "head" ? tHosts("roleHead") : tHosts("roleWorker")) : null,
    active.host.ssh_host,
    active.host.fabric_ip && active.host.fabric_ip !== active.host.ssh_host ? t("fabricPrefix", { ip: active.host.fabric_ip }) : null,
  ].filter(Boolean);

  return (
    <SlideOverPanel open={open} onClose={onClose} title={active.host.display_name} desktopWidth="420px" hideHeader>
      <div ref={contentRef} onKeyDown={onTrapKeyDown} style={{ containerType: "inline-size" }} data-testid="box-cockpit">
        <div className="grid px-4 pt-3.5 pb-3.5" style={{ gridTemplateColumns: "1fr auto", gap: "2px 12px", borderBottom: `1px solid ${C.borderSubtle}` }}>
          <span className="display font-semibold" style={{ fontSize: "20px", color: C.textPrimary, gridColumn: 1, gridRow: 1 }}>
            {active.host.display_name}
          </span>
          <button
            ref={closeBtnRef}
            type="button"
            onClick={onClose}
            aria-label={t("closeAria")}
            data-testid="cockpit-close"
            className="flex items-center justify-center rounded-md cursor-pointer shrink-0 min-h-touch min-w-touch"
            style={{ border: `1px solid ${C.borderActive}`, gridColumn: 2, gridRow: "1 / 3" }}
          >
            <X size={14} style={{ color: C.textSecondary }} />
          </button>
          {facts.length > 0 && (
            <span className="font-mono truncate" style={{ fontSize: "11px", color: C.textMuted, gridColumn: 1 }}>
              {facts.join(" · ")}
            </span>
          )}
          {siblings.length > 0 && (
            <div className="flex gap-1 mt-2" style={{ gridColumn: "1 / -1" }} role="tablist" aria-label={t("boxSwitcherAria")}>
              {members.map((m) => (
                <button
                  key={m.host.id}
                  type="button"
                  role="tab"
                  aria-selected={m.host.id === active.host.id}
                  data-testid={`cockpit-box-switch-${m.host.id}`}
                  onClick={() => onSwitchActive(m.host.id)}
                  className="text-[11px] font-mono px-2.5 py-1.5 rounded-sm cursor-pointer min-h-11 sm:min-h-0"
                  style={{
                    background: m.host.id === active.host.id ? C.accentSubtle : "transparent",
                    color: m.host.id === active.host.id ? C.textPrimary : C.textMuted,
                    border: `1px solid ${m.host.id === active.host.id ? C.borderAccent : C.borderActive}`,
                  }}
                >
                  {m.host.display_name}
                </button>
              ))}
            </div>
          )}
        </div>

        <GroupRow label={t("groupTelemetry")} testId="cockpit-group-telemetry" first>
          {activeAsleep ? (
            <span className="text-xs" style={{ color: C.textMuted }} data-testid="cockpit-asleep">
              {tWake("cockpitAsleep")}
            </span>
          ) : (
            <TelemetryChart hostId={active.host.id} />
          )}
        </GroupRow>

        <GroupRow label={t("groupMode")} testId="cockpit-group-mode">
          <ModeList device={active.device} canControl={isAdmin} />
        </GroupRow>

        <GroupRow label={t("groupAutostart")} testId="cockpit-group-autostart">
          <AutostartGroup hostId={active.host.id} isAdmin={isAdmin} />
        </GroupRow>

        {connectionEndpoint ? (
          <>
            <GroupRow label={t("groupConnection")} testId="cockpit-group-connection">
              <ConnectionGroup
                // Team lead finding 2026-09-06: the bound agents attach to
                // the slot runtime of this box (ADR-078), not to the running
                // recipe - slot first, `runtime` only as a fallback for boxes
                // without a slot row of their own.
                runtimeSlug={(active.slot?.slug ?? active.slot?.id ?? runtime?.slug ?? runtime?.id) as string}
                endpoint={connectionEndpoint}
              />
            </GroupRow>
            {runtime && (
              <GroupRow label={t("groupRecipe")} testId="cockpit-group-recipe">
                <RecipeGroup hostId={active.host.id} runtime={runtime} workerHost={siblings[0]?.host ?? null} />
              </GroupRow>
            )}
          </>
        ) : (
          <GroupRow label={t("groupConnection")} testId="cockpit-group-connection">
            <span className="text-[11px]" style={{ color: C.textMuted }}>{t("noModelHint")}</span>
          </GroupRow>
        )}

        {error && (
          <div className="px-4 pt-3 text-[11px]" style={{ color: C.textSecondary }} data-testid="cockpit-message">
            {error}
          </div>
        )}

        {conflict && (
          <div className="flex items-center gap-3 flex-wrap px-4 pt-3 text-xs" style={{ color: C.textSecondary }} data-testid="cockpit-stop-conflict">
            <span>{t("stopConflict", { agents: conflict.agents.map((a) => a.name).join(", ") })}</span>
            <div className="flex items-center gap-2 ml-auto">
              <button
                type="button"
                onClick={() => setConflict(null)}
                className="px-3 py-2 rounded-md cursor-pointer"
                style={{ border: `1px solid ${C.borderActive}`, color: C.textSecondary }}
              >
                {t("cancel")}
              </button>
              <button
                type="button"
                onClick={() => stopMutation.mutate(true)}
                disabled={stopMutation.isPending}
                data-testid="cockpit-stop-anyway"
                className="px-3 py-2 rounded-md cursor-pointer disabled:opacity-50"
                style={{ border: `1px solid ${C.error}`, color: C.error }}
              >
                {t("stopAnyway")}
              </button>
            </div>
          </div>
        )}

        <div className="cockpit-ft px-4 py-3 mt-3" style={{ background: C.bgDeep }}>
          {activeAsleep ? (
            // A sleeping box answers no probe and restarts nothing — it is
            // woken first. Full row on the narrow drawer (two-column grid).
            <div style={{ gridColumn: "1 / -1" }}>
              <WakeBoxButton host={active.host} />
            </div>
          ) : (
            <>
              <button
                type="button"
                onClick={() => probeMutation.mutate()}
                disabled={!runtime || probeMutation.isPending}
                data-testid="cockpit-reprobe"
                className="inline-flex items-center justify-center gap-1.5 text-xs px-3 rounded-md cursor-pointer disabled:opacity-40 min-h-touch sm:min-h-9"
                style={{ border: `1px solid ${C.borderActive}`, color: C.textSecondary }}
              >
                <RefreshCw size={12} />
                {t("reprobe")}
              </button>
              <button
                type="button"
                onClick={() => restartMutation.mutate()}
                disabled={!runtime || restartMutation.isPending}
                data-testid="cockpit-restart"
                title={
                  (runtime?.member_hosts ?? []).length > 0
                    ? t("restartMultiNodeHint")
                    : t("restartHint")
                }
                className="inline-flex items-center justify-center gap-1.5 text-xs px-3 rounded-md cursor-pointer disabled:opacity-40 min-h-touch sm:min-h-9"
                style={{ border: `1px solid ${C.borderActive}`, color: C.textSecondary }}
              >
                <RotateCcw size={12} />
                {t("restart")}
              </button>
            </>
          )}
          {/* Nothing runs on a sleeping box, so there is nothing to stop —
              "Wake" is its only action (round-7 re-check t2 NICE-2). */}
          {!activeAsleep && (
            <>
              <span className="cockpit-ft-spacer" />
              <button
                type="button"
                onClick={() => stopMutation.mutate(false)}
                disabled={!runtime || stopMutation.isPending}
                data-testid="cockpit-stop"
                className="cockpit-ft-stop text-xs px-3 rounded-md cursor-pointer disabled:opacity-40 min-h-touch sm:min-h-9"
                style={{ color: C.error, border: `1px solid ${C.borderSubtle}` }}
              >
                {t("stopAutostartOff")}
              </button>
            </>
          )}
        </div>
      </div>
    </SlideOverPanel>
  );
}
