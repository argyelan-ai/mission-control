"use client";

/**
 * Stage — die laufende Bühne (Spec §2): ein Modell, eine Karte. Zonen in
 * fester Reihenfolge: 0 Lauflicht · 1 Lebenszeichen · 2 Instrumente ·
 * 3 Mitglieder · 4 Aktionen.
 *
 * HONESTY RULE (wie SlotStage, siehe dessen Kopfkommentar): nur echte Felder.
 * Seit #443 trägt `RuntimeLiveStatus.serving_since` (vom Wächter gesetzt/
 * gelöscht, nie clientseitig abgeleitet) die Laufzeit der Ecke rechts oben
 * ("up 2 h 41" / "up 34 min", Minuten-Auflösung) — fehlt der Wert (Modell
 * gerade erst geladen, Wächter noch ohne Probe), bleibt die Ecke beim
 * Zustandswort ("serving"). Wechsel-/Störungs-Ecke ("switching"/
 * "unreachable") bleibt Wort-only: weder `RuntimeLiveStatus` noch `Runtime`
 * tragen einen Phasenbeginn- oder Unreachable-Zeitstempel, ein erfundener
 * Wert wäre genau die Lüge, die diese Regel verbietet.
 *
 * Review-Nachtrag: ein eigener 60s-Ticker (useEffect/setInterval, siehe
 * `servingSince`-Effekt unten) hält "up X" unabhängig von anderen Queries
 * aktuell — TanStack Querys structural sharing hält die Puls-Abfrage-
 * Referenz im Leerlauf stabil und löst sonst kein Re-Render aus.
 */

import { useEffect, useMemo, useState } from "react";
import { useQuery, useQueryClient } from "@tanstack/react-query";
import { useLocale, useTranslations } from "next-intl";
import { AnimatePresence, motion, useReducedMotion } from "framer-motion";
import { api } from "@/lib/api";
import { pulsePoll } from "./hostPoll";
import { C, STATUS, STATUS_TEXT } from "@/lib/colors";
import type { Agent, Device, Host, Runtime, RuntimeLiveStatus } from "@/lib/types";
import { useTypeLabel } from "../runtimeTypeLabel";
import { formatUptimeParts, pad2 } from "./uptimeFormat";
import { fmtCtx } from "@/lib/utils";
import { formatDuration } from "@/lib/taskDetail/format";
import { FlowEdge, type FlowKind } from "./FlowEdge";
import { HeatStrip } from "./HeatStrip";
import { KpiRow, type KpiCell } from "./KpiRow";
import { MemberRowContainer } from "./MemberRow";
import { ActionBar } from "./ActionBar";
import { PhaseBar } from "./PhaseBar";
import { shortModelTitle } from "./modelTitle";
import { crashLikelyOutOfMemory, crashReasonKey, formatCrashTime } from "./crashFormat";
import { useAppStore } from "@/lib/store";
import { headOnBoxes, useHeadOccupancy } from "@/components/heads/HeadOccupancy";
import { useHeadPairsForLabels } from "@/components/heads/HeadStateCard";
import { runPairLabel, type HeadBusy } from "@/lib/heads";
import { fleetCount } from "@/app/agents/fleetCount";
import { isAgentWorking } from "@/lib/agentStatus";
import type { BenchRuntimeSummary } from "@/lib/benchLinks";

export interface StageMember {
  host: Host;
  role: "head" | "worker" | null;
  device?: Device;
  /**
   * Die Slot-Runtime dieser Box (ADR-078, `is_slot=true`) — Team-Lead-Fund
   * 06.09.2026: die Agenten hängen an DIESER Zeile, nicht an der laufenden
   * Rezept-Runtime. Die Instrumente-Zelle "Agents" muss darum die Head-Box-
   * Slot-Runtime abfragen, nicht `runtime` (das Rezept).
   */
  slot?: Runtime | null;
}

export type StageStatus = "serving" | "quiet" | "switching" | "failed";

export function deriveStageStatus(rt: Runtime, live?: RuntimeLiveStatus): StageStatus {
  if (live?.status === "switching") return "switching";
  // Engine death / crash-loop stop (ADR-096 §11): the watcher's verdict in
  // its existing status field — it holds across every later tick.
  if (live?.status === "failed") return "failed";
  if ((rt.state ?? "unknown") === "failed") return "failed";
  if (live?.reachable === false && (live?.consecutive_failures ?? 0) >= 3) return "failed";
  return "serving";
}

function flowKindFor(status: StageStatus, idleSeconds: number | null | undefined): FlowKind {
  if (status === "failed") return "dead";
  if (status === "switching") return "dim";
  if (idleSeconds != null && idleSeconds >= 300) return "quiet";
  return "live";
}

export function Stage({
  runtime,
  members,
  live,
  onOpenCockpit,
  benchSummary = null,
}: {
  runtime: Runtime;
  members: StageMember[];
  live?: RuntimeLiveStatus;
  /** Cockpit öffnet immer für die Head-Box (Spec §4: "Head-Box bei Duo" —
   *  der Umschalter zu Worker sitzt im Cockpit-Kopf, nicht auf der Karte). */
  onOpenCockpit: (headHostId: string) => void;
  /** Bench W1 P1: this runtime's "Testen" row (GET /bench/runtime-summary). */
  benchSummary?: BenchRuntimeSummary | null;
}) {
  const t = useTranslations("runtimes.stage");
  const typeLabel = useTypeLabel();
  const locale = useLocale();
  const currentUser = useAppStore((s) => s.currentUser);
  const reduceMotion = useReducedMotion();
  const headHost = members.find((m) => m.role === "head" || m.role == null) ?? members[0];
  // Head launcher §8.3: a head working on any member box (a duo holds both).
  const headOccupancy = useHeadOccupancy();
  const workingHead = headOnBoxes(headOccupancy, members.map((m) => m.host.id));
  // "In use" counts every head working on a member box (a duo can hold one
  // head per box — distinct runs, not boxes).
  const headsOnCard = useMemo(() => {
    const byRun = new Map<string, HeadBusy>();
    for (const m of members) {
      const h = headOccupancy[m.host.id];
      if (h) byRun.set(h.run_id, h);
    }
    return [...byRun.values()];
  }, [headOccupancy, members]);
  // Nicer runtime names for the KPI popover's "pair · duration" lines
  // (bare `harness`/`runtime_slug` otherwise) — only fetched once there is
  // a head on the card, same gate `useHeadPairsForLabels` elsewhere uses.
  const headPairsForLabels = useHeadPairsForLabels(headsOnCard.length > 0);

  const queryClient = useQueryClient();
  const { data: pulse } = useQuery({
    queryKey: ["hosts", headHost?.host.id, "pulse"],
    queryFn: () => api.hosts.pulse(headHost!.host.id),
    enabled: !!headHost,
    refetchInterval: pulsePoll(queryClient, headHost?.host.id),
  });

  // Team-Lead-Fund 06.09.2026: Agenten hängen an der Slot-Runtime der
  // Head-Box (ADR-078), nicht am laufenden Rezept — `runtime` bleibt nur
  // Fallback für Boxen ohne eigene Slot-Zeile (ältere Stände).
  const agentsSlug = (headHost?.slot?.slug ?? headHost?.slot?.id ?? runtime.slug ?? runtime.id) as string;
  const { data: agentsData, isPending: agentsPending } = useQuery({
    queryKey: ["runtime-agents", agentsSlug],
    queryFn: () => api.runtimes.db.agents(agentsSlug),
    enabled: !!agentsSlug,
    staleTime: 15_000,
    retry: false,
  });

  // The runtime-agents answer has no operational mode — the roster (same
  // query as /agents and the sidebar) says which bound agents are paused.
  const { data: roster, isPending: rosterPending } = useQuery({
    queryKey: ["agents"],
    queryFn: () => api.agents.list(),
    staleTime: 15_000,
    retry: false,
  });

  const status = useMemo(() => deriveStageStatus(runtime, live), [runtime, live]);
  // Engine death (ADR-096 §11): reason, box and time on the card instead of a
  // bare "unreachable". The watcher writes them into the live snapshot.
  const crash = status === "failed" && live?.status === "failed" && live.reason_code ? live : null;
  const crashTime = crash ? formatCrashTime(crash.at, locale) : null;
  const crashReasonText = crash
    ? t(`crashReason.${crashReasonKey(crash.reason_code, crash.exit_code)}`, { code: crash.exit_code ?? "" })
    : null;
  // Exit 137 (SIGKILL): "…, probably out of memory" — a hint, not a reason.
  const crashReason =
    crash && crashReasonText && crashLikelyOutOfMemory(crash.reason_code, crash.exit_code)
      ? t("crashReasonLikelyOom", { reason: crashReasonText })
      : crashReasonText;
  const crashWhere = crash?.box ? t("crashOnBox", { box: crash.box }) : "";
  const crashFollowUp = crash
    ? [
        t(crash.autostart ? "crashAutostartOn" : "crashAutostartOff"),
        (crash.tasks_commented ?? 0) > 0 ? t("crashTasksCommented", { count: crash.tasks_commented ?? 0 }) : null,
        // A duo head death can leave the worker rank holding box 2's memory.
        members.length > 1 ? t("crashDuoWorker") : null,
      ]
        .filter(Boolean)
        .join(" · ")
    : null;
  const idleSeconds = pulse?.available ? pulse?.idle_seconds ?? null : null;
  const flowKind = flowKindFor(status, idleSeconds);
  const isDuo = members.length > 1;

  // Laufzeit-Ecke (#443/W3-Nachlese): nur solange serving — "switching"/
  // "unreachable" bleiben Wort-only (kein Phasenbeginn-/Unreachable-
  // Zeitstempel im Vertrag, s. Datei-Kopfkommentar). `live.serving_since`
  // ist der gespiegelte Wert extra für die Karte; `runtime.serving_since`
  // deckt den Rand ab, in dem der 30s-Live-Poll noch nicht nachgezogen hat,
  // aber die 15s-Runtime-Liste schon.
  const servingSince = status === "serving" ? (live?.serving_since ?? runtime.serving_since ?? null) : null;

  // Review-Nachtrag (06.09.2026): TanStack Querys `structuralSharing` hält
  // die Objekt-Referenz stabil, solange sich der Inhalt eines Polls nicht
  // ändert — die Puls-Abfrage refetcht zwar alle 5s, liefert im Leerlauf
  // aber denselben Inhalt und löst darum KEIN Re-Render aus. Ohne einen
  // eigenen Ticker bliebe "up X" stehen, bis irgendeine andere Query (z.B.
  // der 30s-Live-Poll) zufällig einen echten Wertwechsel bringt. Ein
  // eigener 60s-Ticker läuft NUR, solange die Karte überhaupt eine
  // Laufzeit zeigt — sobald `servingSince` null wird (Wechsel/Störung/
  // unmount), räumt das Cleanup den Intervall sauber ab.
  const [, forceUptimeTick] = useState(0);
  useEffect(() => {
    if (!servingSince) return;
    const id = setInterval(() => forceUptimeTick((n) => n + 1), 60_000);
    return () => clearInterval(id);
  }, [servingSince]);

  const uptime = servingSince ? formatUptimeParts(servingSince) : null;

  const tps = pulse?.available ? pulse?.now_tps ?? null : null;
  const latencyMs = live?.latency_ms ?? null;
  const modeLabel = isDuo ? t("topologyDuo") : t("topologySolo");
  // Live speed sits in the SPEED tile (label carries the mode); the line
  // under the bar keeps only mode + latency — no duplicate speed. There is
  // no benchmark solo value in the card's data, so nothing else to show.
  const nowLineParts = [
    modeLabel,
    latencyMs != null ? t("latencyValue", { ms: latencyMs }) : null,
  ].filter(Boolean);

  const dotColor =
    status === "failed" ? STATUS_TEXT.error : status === "switching" ? STATUS_TEXT.warning : STATUS.online;

  // "In use" used to count a working head and a merely-connected, idle
  // agent as the same "1" (bauplan `heads-sichtbar` PR 3 §4 — the approved
  // mockup's own annotation: "'2' zählt einen arbeitenden Head und einen
  // ruhenden Agenten gleich."). Split instead into WORKING (heads on this
  // box + bound agents whose turn runs, `isAgentWorking`, paused or not)
  // and CONNECTED (the box's other active, idle bound agents) — an idle
  // paused agent counts as neither (same split as the /agents page and the
  // sidebar counter). An agent the roster does not know counts as
  // active-and-idle: better counted as merely connected than missing from a
  // free-looking box. While the bound list or the roster is still loading,
  // the tile shows "–" instead (PR #960 review, SHOULD 3: the fast first
  // paint showed "+3 connected" for paused agents, later "+1").
  const boundAgents = (agentsData?.agents ?? []).map(
    (ref) => roster?.find((a) => a.id === ref.id) ?? ({ ...ref, operational_mode: "active", status: "idle" } as unknown as Agent),
  );
  const agentSplit = fleetCount(boundAgents);
  const activeAgents = boundAgents.filter((a) => a.operational_mode !== "paused");
  // WORKING = a turn is running, whatever the mode (round-2 user test t4 N8:
  // "73 tok/s · 0 working" while an agent worked). The heartbeat says
  // "working", not "busy"; and "paused" only stops NEW tasks — a paused
  // agent finishing its task is load on this box all the same.
  const busyAgents = boundAgents.filter((a) => isAgentWorking(a.status));
  // Review fix round 5: only a genuinely reachable, idle agent is CONNECTED —
  // `status !== "busy"` used to also count offline/error/provisioning/
  // restarting agents as connected, which overstated the box's own number.
  const connectedAgents = activeAgents.filter((a) => a.status === "online" || a.status === "idle");
  const activeNames = activeAgents.map((a) => a.name).filter(Boolean);
  const pausedNames = boundAgents.filter((a) => a.operational_mode === "paused").map((a) => a.name).filter(Boolean);
  const workingCount = headsOnCard.length + busyAgents.length;
  const connectedCount = connectedAgents.length;
  const agentsUnknown = agentsPending || (rosterPending && (agentsData?.agents.length ?? 0) > 0);
  // The tooltip keeps its own existing "N heads · N active agents" summary
  // (unchanged by the working/connected split above — it still answers
  // "who, in total, is on this box", heads first since they are the ones
  // that block a switch) plus the per-name breakdown.
  const inUseTitle = [
    agentSplit.paused > 0
      ? t("inUseTooltipWithPaused", { heads: headsOnCard.length, agents: agentSplit.active, paused: agentSplit.paused })
      : t("inUseTooltip", { heads: headsOnCard.length, agents: agentSplit.active }),
    ...headsOnCard.map((h) => (h.title ? t("inUseHead", { title: h.title }) : t("inUseHeadNoTitle"))),
    ...(activeNames.length > 0 ? [t("inUseAgents", { names: activeNames.join(", ") })] : []),
    ...(pausedNames.length > 0 ? [t("inUsePaused", { names: pausedNames.join(", ") })] : []),
  ].join("\n");

  // Tap target (review fix round 5, bauplan §4 "Antippen zeigt wer"): the
  // `title` tooltip above never fires on iOS, so the same facts — who is
  // WORKING (heads with their pair + how long, plus a busy agent's name)
  // and who is only CONNECTED — are repeated here as a tappable disclosure.
  const workingEntries: { id: string; text: string }[] = [
    ...headsOnCard.map((h) => {
      const sinceMs = h.since ? Date.parse(h.since) : NaN;
      const seconds = Number.isNaN(sinceMs) ? null : Math.max(0, Math.round((Date.now() - sinceMs) / 1000));
      const duration = seconds != null ? formatDuration(seconds, locale) : null;
      const pair = runPairLabel(h, headPairsForLabels);
      return { id: h.run_id, text: duration ? `${pair} · ${duration}` : pair };
    }),
    ...busyAgents.map((a) => ({ id: a.id, text: a.name })),
  ];
  const connectedEntries = connectedAgents.map((a) => ({ id: a.id, text: a.name }));
  const inUsePopover = (
    <>
      {workingEntries.length > 0 && (
        <div>
          <div className="font-semibold mb-1" style={{ color: C.textPrimary }}>{t("kpiPopoverWorking")}</div>
          <ul className="flex flex-col gap-1">
            {workingEntries.map((e) => <li key={e.id}>{e.text}</li>)}
          </ul>
        </div>
      )}
      {connectedEntries.length > 0 && (
        <div>
          <div className="font-semibold mb-1" style={{ color: C.textPrimary }}>{t("kpiPopoverConnected")}</div>
          <ul className="flex flex-col gap-1">
            {connectedEntries.map((e) => <li key={e.id}>{e.text}</li>)}
          </ul>
        </div>
      )}
      {workingEntries.length === 0 && connectedEntries.length === 0 && (
        <div>{agentsUnknown ? t("checkingLine") : t("kpiPopoverEmpty")}</div>
      )}
    </>
  );

  const endpointPort = runtime.endpoint?.match(/:(\d+)/)?.[1] ?? null;
  // Tokens flow but nobody on the card works: say where the load is NOT
  // from, instead of leaving "73 tok/s · 0 working" to guess (t4 N8).
  const loadWithoutAgent = tps != null && Math.round(tps) > 0 && workingCount === 0;
  const cells: KpiCell[] = [
    { value: fmtCtx(live?.served_context_len ?? runtime.max_context_len), label: t("kpiContext") },
    {
      value: tps != null ? t("tpsValue", { tps: Math.round(tps) }) : "–",
      label: t("kpiSpeedMode", { mode: modeLabel }),
      // A sentence for people, not a machine value: it used to ride in the
      // mono-caps label ("SPEED · DUO · NO AGENT") and wrapped on a phone
      // (round-3 r2 N2) without saying who loads the box (t3 NICE-3).
      note: loadWithoutAgent ? t("kpiSpeedNoAgentNote") : undefined,
      title: loadWithoutAgent ? t("kpiSpeedNoAgentHint") : undefined,
      testId: "kpi-speed",
    },
    {
      value: agentsUnknown ? "–" : String(workingCount),
      // One ICU plural key, not a ternary between two catalog keys (review
      // fix round 6, finding 4): a ternary is only ever exercised by the
      // test suite's hardcoded-English next-intl mock, where "working" is
      // both the singular AND the plural string — a sabotage that collapsed
      // both branches to the same literal left all 107 runtimes tests
      // green. Real pluralisation (German needs "arbeitet"/"arbeiten") now
      // lives in the message catalog, where a locale-aware render can
      // actually exercise both branches.
      unit: agentsUnknown ? undefined : t("kpiWorkingUnit", { count: workingCount }),
      // Unknown is one "–" over the plain label — "– · – connected" read
      // like a broken figure (round-3 t3 NICE-5c).
      label: agentsUnknown
        ? t("kpiAgents")
        : connectedCount > 0
          ? t("kpiConnected", { count: connectedCount })
          : t("kpiConnectedNone"),
      title: inUseTitle,
      testId: "kpi-in-use",
      popoverContent: inUsePopover,
      popoverLabel: t("kpiPopoverLabel"),
    },
    {
      value: endpointPort != null ? `:${endpointPort}` : "–",
      label: t("kpiEndpointSlot"),
      copyValue: endpointPort != null ? runtime.endpoint : undefined,
    },
  ];

  return (
    <div
      // flex-col + order: on a narrow card (phone, < 600 px of card width)
      // the actions — "Switch model" first — come right under the name, so
      // the one primary action is on the first screen; on a wide card they
      // stay at the end. Layout only: the DOM order is unchanged.
      className="relative flex flex-col rounded-xl overflow-hidden"
      style={{ background: C.bgSurface, border: `1px solid ${C.border}`, containerType: "inline-size" }}
      data-testid="stage-card"
      data-status={status}
    >
      <FlowEdge kind={flowKind} />

      <div className="relative order-0 px-4 pt-4" style={{ zIndex: 2, opacity: status === "switching" ? 0.75 : 1 }}>
        <div className="flex items-center gap-2.5">
          <span className="w-2 h-2 rounded-full shrink-0" style={{ background: dotColor }} />
          {/* Wraps to a second line instead of being cut: on a phone the
              cut fell into the version ("DeepSeek V4.1 Flash 1…"), the one
              part that tells two recipes apart (round-3 t3 NICE-4). */}
          <span
            className="display font-semibold text-[22px] sm:text-[28px] flex-1 min-w-0 line-clamp-2 break-words leading-tight"
            style={{ color: C.textPrimary }}
            title={runtime.display_name}
            data-testid="stage-title"
          >
            {shortModelTitle(runtime.display_name)}
          </span>
          {/* Ecke rechts oben (#443/W3-Nachlese): "up 2 h 41" / "up 34 min"
              sobald `serving_since` da ist, sonst das Zustandswort — nie
              erfunden (HONESTY RULE, s.o.). "switching"/"unreachable" bleiben
              Wort-only: ein Phasenbeginn-/Unreachable-Zeitstempel existiert
              im Vertrag (noch) nicht, s. Datei-Kopfkommentar. */}
          <span
            className="text-xs tabular-nums shrink-0"
            style={{ color: C.textMuted }}
          >
            {status === "failed"
              ? crash
                ? t("cornerCrashed")
                : t("cornerUnreachable")
              : status === "switching"
                ? t("cornerSwitching")
                : uptime
                  ? uptime.hours >= 24
                    ? t("cornerUptimeDays", { d: Math.floor(uptime.hours / 24), h: uptime.hours % 24 })
                    : uptime.hours >= 1
                    ? t("cornerUptimeHours", { h: uptime.hours, m: pad2(uptime.minutes) })
                    : t("cornerUptimeMinutes", { m: uptime.minutes })
                  : t("cornerServing")}
          </span>
        </div>
        <HeatStrip pulse={pulse} dead={status === "failed"} />
        {/* A crash line wraps on a phone: the reason is its point and must
            not be cut after "von aussen beendet (Exit…". */}
        <div
          className={`text-xs mt-2 font-mono ${crash ? "break-words" : "truncate pb-4"}`}
          style={{ color: status === "failed" ? STATUS_TEXT.error : C.textMuted }}
          data-testid="stage-now-line"
          title={crash?.log_line ?? undefined}
        >
          {status === "switching"
            ? t("switchingTo", { model: shortModelTitle(runtime.display_name) })
            : crash
              ? crashTime
                ? t("crashedLine", { time: crashTime, where: crashWhere, reason: crashReason ?? "" })
                : t("crashedLineNoTime", { where: crashWhere, reason: crashReason ?? "" })
              : status === "failed"
              ? t("engineUnreachable")
              : nowLineParts.length > 0
                ? nowLineParts.join(" · ")
                : `${typeLabel(runtime.runtime_type)}${runtime.model_identifier ? ` · ${runtime.model_identifier}` : ""}`}
        </div>
        {crash && (
          <div className="text-xs mt-1 pb-4" style={{ color: C.textMuted }} data-testid="stage-crash-followup">
            {crashFollowUp}
          </div>
        )}
      </div>

      <div className="relative order-2" style={{ zIndex: 2 }} data-testid="stage-kpi-slot">
        <KpiRow cells={cells} />
      </div>

      <div
        className={`relative order-3 stage-members grid grid-cols-1 ${isDuo ? "" : ""}`}
        style={{ zIndex: 2, borderTop: `1px solid ${C.borderSubtle}` }}
        data-testid="stage-members"
        data-duo={isDuo ? "true" : "false"}
      >
        {/* Duo→Solo-Übergang (Spec, PR 6 "Schliff"): verliert die Bühne ein
            Mitglied (Verbund endet), blendet dessen Zeile statt abrupt zu
            verschwinden — opacity + translateY, 200ms ease-out. `layout` lässt
            die verbleibende(n) Zeile(n) sanft nachrücken statt zu springen.
            `prefers-reduced-motion` → kein Übergang (initial=false, exit
            entfällt effektiv da AnimatePresence ohne Animation sofort entfernt). */}
        <AnimatePresence initial={false}>
          {members.map((m) => (
            <motion.div
              key={m.host.id}
              layout={!reduceMotion}
              initial={reduceMotion ? false : { opacity: 0, y: -8 }}
              animate={{ opacity: 1, y: 0 }}
              exit={reduceMotion ? undefined : { opacity: 0, y: 8 }}
              transition={{ duration: 0.2, ease: "easeOut" }}
            >
              <MemberRowContainer
                host={m.host}
                role={m.role}
                device={m.device}
                canControlDevice={currentUser?.role === "admin"}
              />
            </motion.div>
          ))}
        </AnimatePresence>
      </div>

      <div className="relative order-4 @max-[600px]:order-1" style={{ zIndex: 2 }} data-testid="stage-actions-slot">
        {status === "switching" ? (
          <PhaseBar phase={live?.phase} targetLabel={t("switchLog")} cancelLabel={t("cancel")} />
        ) : (
          <ActionBar
            hostId={headHost?.host.id ?? ""}
            hostName={headHost?.host.slug ?? null}
            servingName={runtime.display_name}
            runtimeId={runtime.id}
            multiNode={(runtime.member_hosts ?? []).length > 0}
            variant={status === "failed" ? "trouble" : "normal"}
            onOpenCockpit={() => onOpenCockpit(headHost?.host.id ?? "")}
            headOnBox={workingHead}
            bench={benchSummary}
          />
        )}
      </div>
    </div>
  );
}
