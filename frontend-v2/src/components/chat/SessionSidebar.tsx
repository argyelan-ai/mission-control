"use client";

/**
 * SessionSidebar — Task B5. Groups the merged docker + host session list
 * (`sessions/page.tsx:494-506`'s `agents` array — this component never
 * fetches itself, B6 wires the queries) by project, so the chat view reads
 * as "which project is this agent working on" instead of a flat agent list.
 *
 * Grouping: agent → agent.current_task_id → task → task.project_id →
 * project group. An agent with no current task, or whose task isn't
 * project-bound, lands in the trailing "Ad-hoc" group — never dropped.
 *
 * `hasTranscript` is a lookup the caller supplies (B6), not something this
 * component derives — mirrors the backend's `transcript_allowed` fail-closed
 * gating (services/transcript_chat.py), which the UI must not re-implement.
 * Defaults to "everyone has a transcript" so the sidebar renders sensibly
 * standalone.
 */
import { useEffect, useMemo, useState } from "react";
import { useTranslations } from "next-intl";
import { Archive, ChevronDown, ChevronLeft, ChevronRight, Plus } from "lucide-react";
import { C } from "@/lib/colors";
import { StatusDot } from "@/components/shared/StatusDot";
import { isAgentOff, runningFirst, type SessionFacts } from "@/lib/chatList";
import { EntityIcon } from "@/components/shared/EntityIcon";
import { GroupRow } from "@/components/groupchat/GroupRow";
import { ArchivedGroupsSection } from "@/components/groupchat/ArchivedGroupsSection";
import { AvatarStack } from "@/components/groupchat/AvatarStack";
import { sortGroups, type GroupSummary } from "@/lib/groupTypes";
import { HeadChatRow } from "@/components/heads/HeadChatRow";
import { HeadArchiveSheet } from "@/components/heads/HeadArchiveSheet";
import { supersededNeedsYouIds, type HeadRun } from "@/lib/heads";
import type { SessionAgent, AgentStatus, Task, Project } from "@/lib/types";

// Umschalter Agents · Groups (Marks Wunsch 11.09.: Gruppen standardmässig
// zu). Der gewählte Tab überlebt den Reload; eine gewählte Gruppe zieht den
// Tab trotzdem immer auf „Groups", sonst sähe man seine eigene Auswahl nicht.
type SidebarMode = "agents" | "groups";
const SIDEBAR_MODE_KEY = "mc.chat.sidebar-mode";

function loadSidebarMode(): SidebarMode {
  try {
    return localStorage.getItem(SIDEBAR_MODE_KEY) === "groups" ? "groups" : "agents";
  } catch { return "agents"; }
}

function saveSidebarMode(mode: SidebarMode) {
  try { localStorage.setItem(SIDEBAR_MODE_KEY, mode); } catch {}
}

const ADHOC_KEY = "__adhoc__";
const ADHOC_LABEL = "Ad-hoc";
const EMPTY_SUPERSEDED: ReadonlySet<string> = new Set();

type DotStatus = "online" | "warning" | "error" | "busy" | "idle" | "offline";

// StatusDot only speaks the 6-value status vocabulary — collapse the wider
// AgentStatus union onto it instead of teaching StatusDot new states.
function toDotStatus(status: AgentStatus): DotStatus {
  switch (status) {
    case "provisioning":
    case "restarting":
      return "warning";
    case "archived":
      return "offline";
    case "working":
      // The heartbeat's word for a running turn — the dot's "busy".
      return "busy";
    default:
      return status;
  }
}

interface SessionGroup {
  key: string;
  label: string;
  agents: SessionAgent[];
}

function buildGroups(agents: SessionAgent[], tasks: Task[], projects: Project[]): SessionGroup[] {
  const taskById = new Map(tasks.map((t) => [t.id, t]));
  const projectById = new Map(projects.map((p) => [p.id, p]));
  const buckets = new Map<string, SessionGroup>();

  for (const agent of agents) {
    const task = agent.current_task_id ? taskById.get(agent.current_task_id) : undefined;
    const project = task?.project_id ? projectById.get(task.project_id) : undefined;
    const key = project ? project.id : ADHOC_KEY;
    const label = project ? project.name : ADHOC_LABEL;
    const bucket = buckets.get(key);
    if (bucket) {
      bucket.agents.push(agent);
    } else {
      buckets.set(key, { key, label, agents: [agent] });
    }
  }

  const groups = [...buckets.values()];
  groups.sort((a, b) => {
    if (a.key === ADHOC_KEY) return 1;
    if (b.key === ADHOC_KEY) return -1;
    return a.label.localeCompare(b.label, "de");
  });
  return groups;
}

function taskTitleFor(agent: SessionAgent, tasks: Task[]): string | null {
  if (!agent.current_task_id) return null;
  return tasks.find((t) => t.id === agent.current_task_id)?.title ?? null;
}

interface SessionSidebarProps {
  agents: SessionAgent[];
  tasks: Task[];
  projects: Project[];
  selectedId: string | null;
  onSelect: (agentId: string) => void;
  /** Multi-Agent-Gruppen (ADR-075) — eigene Sektion ÜBER den 1:1-Sessions:
   *  eine wartende Gruppe ist das Dringendste auf dieser Seite. Alle vier
   *  Gruppen-Props sind optional, damit bestehende Aufrufer (und die
   *  bestehenden Tests) unverändert weiterlaufen. */
  groups?: GroupSummary[];
  selectedGroupId?: string | null;
  onSelectGroup?: (groupId: string) => void;
  onCreateGroup?: () => void;
  /** Archivierte Gruppen (ADR-075, Nachtrag) — eigene, zugeklappte Sektion
   *  UNTER den Agenten. Leer/weggelassen = die Sektion existiert gar nicht. */
  archivedGroups?: GroupSummary[];
  onUnarchiveGroup?: (groupId: string) => void;
  /** Rail = fixed desktop column. List = the mobile stack's first screen (a
   *  full-height list you tap into). Sheet = the older collapsed dropdown,
   *  kept for callers that still embed the picker above content. */
  variant?: "rail" | "list" | "sheet";
  /** Per-agent lookup; caller-supplied (B6). Omitted = assume every agent has one. */
  hasTranscript?: (agentId: string) => boolean;
  /** Rail-only — collapses the column to a slim icon-avatar strip. The sheet
   *  variant ignores this (it has its own collapsed-by-default toggle). */
  collapsed?: boolean;
  /** Presence of this prop is also what shows the collapse/expand chevron —
   *  omit it to render the rail without one (backward compatible). */
  onToggleCollapse?: () => void;
  /** Heads in Chats (heads-sichtbar PR 2, bauplan §3.2) — a "Heads" section
   *  ABOVE the agents: active ones (needs-you/running/starting) first, a
   *  "Done · 7 days" divider, then ended ones inside the window. Already
   *  sorted by the caller (`sortHeadsForList`) — this component only
   *  decides WHERE the divider goes. All four head props are optional and
   *  go together: omitting `onSelectHead` hides the whole section
   *  (backward compatible, and the one way to turn it off without a
   *  separate boolean — `heads_enabled=false` upstream already means the
   *  caller never passes any of this). */
  heads?: HeadRun[];
  archivedCount?: number;
  onSelectHead?: (runId: string) => void;
  selectedHeadId?: string | null;
}

export function SessionSidebar({
  agents,
  tasks,
  projects,
  selectedId,
  onSelect,
  groups: chatGroups,
  selectedGroupId = null,
  onSelectGroup,
  onCreateGroup,
  archivedGroups,
  onUnarchiveGroup,
  variant = "rail",
  hasTranscript = () => true,
  collapsed = false,
  onToggleCollapse,
  heads,
  archivedCount = 0,
  onSelectHead,
  selectedHeadId = null,
}: SessionSidebarProps) {
  const t = useTranslations("sessions.groups");
  const th = useTranslations("heads");
  const tc = useTranslations("cockpit");
  const ts = useTranslations("sessions");
  const tn = useTranslations("nav");
  const [sheetOpen, setSheetOpen] = useState(false);
  const [headArchiveOpen, setHeadArchiveOpen] = useState(false);
  const showHeads = !!onSelectHead && ((heads?.length ?? 0) > 0 || archivedCount > 0);
  // A needs_you run the caller's `sortHeadsForList` already sorted into the
  // ended group (a later run on the same task superseded it — review
  // finding on PR #756 round 4) keeps its own `state` field "needs_you"
  // regardless; this is the same check `sortHeadsForList` used to decide
  // that placement, read again here so the row itself renders as answered/
  // ended (not the pulsing "needs you") and the divider below still lands
  // in the right spot for it.
  const supersededHeadIds = useMemo(() => (heads ? supersededNeedsYouIds(heads) : EMPTY_SUPERSEDED), [heads]);
  // Where the "Done · 7 days" divider goes — right before the first ended
  // run. `heads` is already sorted by the caller (needs_you → running/
  // starting → ended, newest-end-first within that last group), so this is
  // just "which index first fails the active test", never a re-sort here.
  const firstDoneIndex = heads
    ? heads.findIndex((r) => r.state === "passed" || r.state === "failed" || r.state === "stopped" || supersededHeadIds.has(r.run_id))
    : -1;
  const groups = buildGroups(agents, tasks, projects);
  const selectedAgent = agents.find((a) => a.id === selectedId) ?? null;
  const showGroupSection = !!onSelectGroup;
  const sortedChatGroups = chatGroups ? sortGroups(chatGroups) : [];
  const waitingGroups = sortedChatGroups.filter((g) => g.status === "waiting_gate").length;

  // Tab-Zustand: Start immer „agents" (SSR-sicher), gespeicherter Wert erst
  // nach dem Mount. Reihenfolge der Effekte ist Absicht — die Gruppen-Auswahl
  // kommt zuletzt und gewinnt damit gegen Speicher UND Agenten-Auswahl.
  const [mode, setMode] = useState<SidebarMode>("agents");
  useEffect(() => { setMode(loadSidebarMode()); }, []);
  useEffect(() => { if (selectedId) setMode("agents"); }, [selectedId]);
  useEffect(() => { if (selectedGroupId) setMode("groups"); }, [selectedGroupId]);
  const showGroups = showGroupSection && mode === "groups";

  function chooseMode(next: SidebarMode) {
    setMode(next);
    saveSidebarMode(next);
  }

  function handleSelect(agentId: string) {
    onSelect(agentId);
    setSheetOpen(false);
  }

  // `stack` = the mobile list screen: taller rows (touch), a chevron saying
  // "this opens a screen", and a hairline between rows so a long list still
  // has structure. The desktop rail keeps its dense rhythm.
  const stack = variant === "list";

  // Gruppen-Liste (nur auf dem Groups-Tab): „Neue Gruppe" als erste Zeile,
  // darunter die Räume. Wartende Gruppen sortiert `sortGroups` nach oben.
  // Umschalter: zwei Tabs, Agents links (Standard), Groups rechts. Wartende
  // Gruppen zählen auf dem Tab mit — so bleibt „eine Gruppe braucht dich"
  // sichtbar, obwohl die Zeilen selbst zugeklappt sind.
  const groupsTabLabel = waitingGroups > 0 ? t("tabGroupsWaiting", { count: waitingGroups }) : t("tabGroups");
  const modeSwitch = showGroupSection ? (
    <div
      role="tablist"
      aria-label={t("tabListLabel")}
      className={`flex items-center gap-1 pb-1 ${stack ? "px-4" : "px-3"}`}
    >
      {([
        { key: "agents" as const, label: t("tabAgents"), aria: t("tabAgents"), badge: 0 },
        { key: "groups" as const, label: t("tabGroups"), aria: groupsTabLabel, badge: waitingGroups },
      ]).map((tab) => {
        const active = mode === tab.key;
        return (
          <button
            key={tab.key}
            type="button"
            role="tab"
            aria-selected={active}
            aria-label={tab.aria}
            onClick={() => chooseMode(tab.key)}
            className={`flex items-center gap-1.5 rounded-sm px-2 text-[12px] cursor-pointer transition-colors ${stack ? "min-h-[36px]" : "h-6"}`}
            style={{
              color: active ? C.textPrimary : C.textMuted,
              background: active ? C.bgHover : "transparent",
              border: `1px solid ${active ? C.border : "transparent"}`,
            }}
          >
            <span>{tab.label}</span>
            {tab.badge > 0 && (
              <span
                aria-hidden="true"
                className="min-w-[16px] h-4 px-1 rounded-full text-[10px] font-medium flex items-center justify-center"
                style={{ background: C.accent, color: C.bgBase }}
              >
                {tab.badge}
              </span>
            )}
          </button>
        );
      })}
    </div>
  ) : null;

  const groupSection = showGroups ? (
    <div>
      {onCreateGroup && (
        <button
          type="button"
          onClick={onCreateGroup}
          aria-label={t("newGroup")}
          className={`flex items-center gap-2 w-full text-left text-[12px] cursor-pointer transition-colors ${stack ? "px-4 min-h-[44px]" : "px-3 py-1.5"}`}
          style={{ color: C.textMuted }}
        >
          <Plus size={14} className="shrink-0" aria-hidden="true" />
          <span className="truncate">{t("newGroup")}</span>
        </button>
      )}
      {sortedChatGroups.length === 0 ? (
        <div
          className={`pb-1 text-[12px] ${stack ? "px-4" : "px-3"}`}
          style={{ color: C.textDim }}
        >
          {t("emptyList")}
        </div>
      ) : (
        <div className="flex flex-col">
          {sortedChatGroups.map((group) => (
            <GroupRow
              key={group.id}
              group={group}
              selected={group.id === selectedGroupId}
              onSelect={onSelectGroup!}
              variant={stack ? "list" : "rail"}
            />
          ))}
        </div>
      )}
    </div>
  ) : null;

  const list = (
    <div role="listbox" aria-label={tn("sessions")} className="flex flex-col gap-3">
      {modeSwitch}
      {groupSection}
      {!showGroups && showHeads && (
        <div data-testid="heads-section">
          <div className={`label-sys pb-1 truncate ${stack ? "px-4" : "px-3"}`} style={{ color: C.textMuted }}>
            {th("list.sectionTitle")}
          </div>
          <div className="flex flex-col">
            {(heads ?? []).map((run, i) => (
              <div key={run.run_id}>
                {i === firstDoneIndex && i > 0 && (
                  // `textDim` is decoration/inactive-icon only, never body
                  // text (its own comment in colors.ts) — this divider's
                  // label IS readable text (review finding on PR #756
                  // round 3), so it takes `textMuted` like the section
                  // title right above it.
                  <div
                    className={`label-sys pt-2 pb-1 truncate ${stack ? "px-4" : "px-3"}`}
                    style={{ color: C.textMuted }}
                    data-testid="heads-done-divider"
                  >
                    {th("list.doneDivider")}
                  </div>
                )}
                <HeadChatRow
                  run={run}
                  variant={stack ? "list" : "rail"}
                  selected={run.run_id === selectedHeadId}
                  onSelect={onSelectHead!}
                  superseded={supersededHeadIds.has(run.run_id)}
                />
              </div>
            ))}
          </div>
          {archivedCount > 0 && (
            <button
              type="button"
              onClick={() => setHeadArchiveOpen(true)}
              data-testid="heads-archive-button"
              className={`flex items-center gap-2 w-full text-left cursor-pointer transition-colors ${
                stack ? "px-4 min-h-[44px]" : "px-3 py-2 rounded-md"
              }`}
              style={{ color: C.textMuted }}
            >
              <Archive size={13} className="shrink-0" aria-hidden="true" />
              <span className="text-xs truncate">{th("list.archiveTitle")}</span>
              {/* Same `textDim`-is-decoration-only fix as the divider above:
                  this count is the readable part of the row's own label. */}
              <span className="text-xs tabular-nums" style={{ color: C.textMuted }} aria-hidden="true">
                {archivedCount}
              </span>
            </button>
          )}
          <HeadArchiveSheet
            open={headArchiveOpen}
            onClose={() => setHeadArchiveOpen(false)}
            onSelectHead={onSelectHead!}
            selectedHeadId={selectedHeadId}
          />
        </div>
      )}
      {!showGroups && groups.length === 0 && (
        <div className="px-4 py-8 text-[13px]" style={{ color: C.textMuted }}>
          {t("noAgentSessions")}
        </div>
      )}
      {!showGroups && groups.map((group) => (
        <div key={group.key}>
          <div
            className={`label-sys pb-1.5 truncate ${stack ? "px-4" : "px-3"}`}
            style={{ color: C.textMuted }}
          >
            {group.label}
          </div>
          <div className="flex flex-col">
            {/* Running agents first, those whose session is not running
                below — in the picker only (user test 21.11.2026). */}
            {runningFirst(group.agents as (typeof group.agents[number] & SessionFacts)[]).map((agent) => {
              const off = isAgentOff(agent);
              const taskTitle = off ? tc("stateOff") : taskTitleFor(agent, tasks);
              const selected = agent.id === selectedId;
              const showTerminalChip = !hasTranscript(agent.id);
              return (
                <button
                  key={agent.id}
                  type="button"
                  role="option"
                  aria-selected={selected}
                  onClick={() => handleSelect(agent.id)}
                  className={`flex items-center gap-2.5 text-left w-full transition-colors cursor-pointer ${
                    // 52px, not 60: with no task subtitle a 60px row wasted a
                    // third of its height on air and only ~8 sessions fit a
                    // phone screen. Still comfortably past the 44px touch floor.
                    stack ? "px-4 min-h-[52px] py-2" : "px-3 py-2 rounded-sm"
                  }`}
                  style={{
                    background: selected ? C.accentSubtle : "transparent",
                    borderTop: stack ? `1px solid ${C.borderSubtle}` : undefined,
                  }}
                >
                  {off ? (
                    <span
                      data-testid="session-off-dot"
                      aria-hidden="true"
                      className="w-1.5 h-1.5 rounded-full shrink-0"
                      style={{ border: `1px solid ${C.textDim}` }}
                    />
                  ) : (
                    <StatusDot status={toDotStatus(agent.status)} size="sm" pulse={agent.status === "busy"} />
                  )}
                  <span className="flex-1 min-w-0">
                    <span
                      className={`block font-medium truncate ${stack ? "text-[14px]" : "text-[13px]"}`}
                      style={{ color: selected ? C.textPrimary : C.textSecondary }}
                    >
                      {agent.name}
                    </span>
                    {taskTitle && (
                      <span
                        className={`block truncate ${stack ? "text-[13px] mt-0.5" : "text-[12px]"}`}
                        style={{ color: C.textMuted }}
                      >
                        {taskTitle}
                      </span>
                    )}
                  </span>
                  {showTerminalChip && (
                    <span
                      className="shrink-0 text-[10px] font-mono px-1.5 py-0.5 rounded-sm"
                      style={{ background: C.bgHover, color: C.textMuted, border: `1px solid ${C.border}` }}
                    >
                      Terminal
                    </span>
                  )}
                  {stack && (
                    <ChevronRight size={15} className="shrink-0" style={{ color: C.textMuted }} aria-hidden="true" />
                  )}
                </button>
              );
            })}
          </div>
        </div>
      ))}
      {/* Archiv zuunterst und zugeklappt, nur auf dem Groups-Tab: Weggeräumtes
          darf auffindbar sein, aber nie mit dem aktiven Tagesgeschäft um
          Aufmerksamkeit ringen. Ohne archivierte Gruppen rendert die Sektion
          selbst gar nichts. */}
      {showGroups && onUnarchiveGroup && (
        <ArchivedGroupsSection
          groups={archivedGroups ?? []}
          selectedGroupId={selectedGroupId}
          onSelectGroup={onSelectGroup!}
          onUnarchive={onUnarchiveGroup}
          variant={stack ? "list" : "rail"}
        />
      )}
    </div>
  );

  // Mobile stack screen 1 — owns the full remaining height and scrolls.
  if (variant === "list") {
    return (
      <div className="flex flex-col w-full h-full min-h-0 overflow-y-auto py-2" style={{ background: C.bgSurface }}>
        {list}
      </div>
    );
  }

  if (variant === "sheet") {
    return (
      <div className="w-full" style={{ background: C.bgSurface, borderBottom: `1px solid ${C.border}` }}>
        <button
          type="button"
          onClick={() => setSheetOpen((v) => !v)}
          aria-expanded={sheetOpen}
          className="w-full flex items-center gap-2 px-3 py-2.5"
        >
          {selectedAgent ? (
            <>
              <StatusDot status={toDotStatus(selectedAgent.status)} size="sm" />
              <span className="text-[13px] font-medium truncate" style={{ color: C.textPrimary }}>
                {selectedAgent.name}
              </span>
            </>
          ) : (
            <span className="text-[13px]" style={{ color: C.textMuted }}>
              {ts("sidebarPick")}
            </span>
          )}
          <ChevronDown
            size={14}
            className="ml-auto shrink-0"
            style={{ color: C.textMuted, transform: sheetOpen ? "rotate(180deg)" : undefined }}
          />
        </button>
        {sheetOpen && (
          <div className="px-1 pb-2 max-h-[60vh] overflow-y-auto" style={{ borderTop: `1px solid ${C.border}` }}>
            {list}
          </div>
        )}
      </div>
    );
  }

  // Rail, collapsed: slim icon-avatar strip. Group headers make no sense at
  // this width — every agent renders flat, one icon button each, still fully
  // functional (title = name, click = onSelect).
  // No self-drawn right border — the only caller (sessions/page.tsx) wraps
  // both rail states in an island `div` that owns all four edges now (Codex-
  // island layout); drawing one here too would double up against it.
  if (collapsed) {
    return (
      <div
        className="w-14 shrink-0 h-full flex flex-col items-center py-3 gap-1 overflow-y-auto"
        style={{ background: C.bgSurface }}
      >
        {onToggleCollapse && (
          <button
            type="button"
            onClick={onToggleCollapse}
            aria-label={ts("sidebarExpand")}
            title={ts("sidebarExpand")}
            className="flex items-center justify-center w-9 h-9 rounded-md shrink-0 mb-1"
            style={{ color: C.textMuted }}
          >
            <ChevronRight size={14} />
          </button>
        )}
        {/* Gruppen zuerst, auch schmal: ein wartender Raum darf nicht
            unsichtbar werden, nur weil die Leiste eingeklappt ist. Der
            needs-you-Punkt sitzt an derselben Ecke wie der Status-Punkt der
            Agenten — gleiche Stelle, gleiche Bedeutung. */}
        {showGroupSection && sortedChatGroups.length > 0 && (
          <div className="flex flex-col items-center gap-1 w-full pb-1 mb-1" style={{ borderBottom: `1px solid ${C.borderSubtle}` }}>
            {sortedChatGroups.map((group) => {
              const selected = group.id === selectedGroupId;
              return (
                <button
                  key={group.id}
                  type="button"
                  title={group.name}
                  aria-label={group.name}
                  onClick={() => onSelectGroup?.(group.id)}
                  className="relative flex items-center justify-center w-10 h-10 rounded-md shrink-0 cursor-pointer"
                  style={{
                    background: selected ? C.accentSubtle : "transparent",
                    border: `1px solid ${selected ? C.borderAccent : "transparent"}`,
                  }}
                >
                  <AvatarStack members={group.member_avatars ?? []} max={2} size={16} />
                  {group.status === "waiting_gate" && (
                    <span
                      className="absolute bottom-0.5 right-0.5 w-1.5 h-1.5 rounded-full animate-pulse"
                      style={{ background: C.accent }}
                    />
                  )}
                </button>
              );
            })}
          </div>
        )}
        <div role="listbox" aria-label={tn("sessions")} className="flex flex-col items-center gap-1 w-full">
          {agents.map((agent) => {
            const selected = agent.id === selectedId;
            // Icon-only strip has no room for the open rail's "Terminal"
            // chip — the same information (no transcript, terminal-only
            // agent) folds into the title instead, never a visible chip.
            const title = hasTranscript(agent.id) ? agent.name : ts("terminalOnlyTitle", { name: agent.name });
            return (
              <button
                key={agent.id}
                type="button"
                role="option"
                aria-selected={selected}
                title={title}
                onClick={() => onSelect(agent.id)}
                className="relative flex items-center justify-center w-10 h-10 rounded-md shrink-0"
                style={{
                  background: selected ? C.accentSubtle : "transparent",
                  border: `1px solid ${selected ? C.borderAccent : "transparent"}`,
                }}
              >
                <EntityIcon value={agent.emoji} size={16} />
                <StatusDot
                  status={toDotStatus(agent.status)}
                  size="sm"
                  pulse={agent.status === "busy"}
                  className="absolute bottom-0.5 right-0.5"
                />
              </button>
            );
          })}
        </div>
      </div>
    );
  }

  // Same reasoning as the collapsed branch above — no self-drawn right
  // border, the page's island wrapper owns it.
  return (
    <div
      className="w-64 shrink-0 h-full flex flex-col"
      style={{ background: C.bgSurface }}
    >
      {onToggleCollapse && (
        // The bar used to hold nothing but the chevron, which read as an
        // unfinished toolbar. Labelling the region (the same name the listbox
        // already carries for screen readers) gives it a reason to exist.
        <div
          className="flex items-center justify-between pl-3 pr-2 py-1.5 shrink-0"
          style={{ borderBottom: `1px solid ${C.border}` }}
        >
          <span className="label-sys truncate" style={{ color: C.textMuted }}>
            {tn("sessions")}
          </span>
          <button
            type="button"
            onClick={onToggleCollapse}
            aria-label={ts("sidebarCollapse")}
            title={ts("sidebarCollapse")}
            className="flex items-center justify-center w-7 h-7 rounded-md shrink-0 cursor-pointer"
            style={{ color: C.textMuted }}
          >
            <ChevronLeft size={14} />
          </button>
        </div>
      )}
      <div className="flex-1 overflow-y-auto py-3">{list}</div>
    </div>
  );
}
