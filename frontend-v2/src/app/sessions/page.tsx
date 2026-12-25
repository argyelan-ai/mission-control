"use client";

import { useCallback, useEffect, useMemo, useRef, useState, Suspense } from "react";
import { usePathname, useRouter, useSearchParams } from "next/navigation";
import { useQuery, useQueryClient } from "@tanstack/react-query";
import { useTranslations } from "next-intl";
import { X } from "lucide-react";
import { api, type RecordChat, type RecordChatList } from "@/lib/api";
import { useAppStore, useNotificationStore } from "@/lib/store";
import { C, STATUS_TEXT, alpha } from "@/lib/colors";
import { SessionSidebar } from "@/components/chat/SessionSidebar";
import { ChatView, type CenterView, type DetailLevel, CENTER_VIEWS, DETAIL_LEVELS } from "@/components/chat/ChatView";
import { furtherChatHref, sendToChat } from "@/components/chat/useRecordChat";
import { carryJumpParams, withoutJumpParams } from "@/components/chat/messageJump";
import { AgentChip } from "@/components/chat/AgentChip";
import { coreDoorFor, coreViewHref } from "@/lib/chatDoor";
import { ChatList } from "@/components/layout/ChatList";
import { OLDER_CHATS_HREF } from "@/lib/chatLinks";
import { ChatDoorNotice } from "@/components/chat/ChatDoorNotice";
import { forgetCoreSend, sendIntoCoreChat } from "@/lib/coreChatStart";
import { ConversationView } from "@/components/conversation/ConversationView";
import { draftTransport } from "@/lib/chatCore/draftTransport";
import { carryDraftText } from "@/lib/chatCore/useChat";
import { Refused, Unreachable } from "@/lib/chatCore/transport";
import type { SentFile } from "@/components/chat/Composer";
import { defaultNewChatAgent, handOverFirstMessage, newChatChoices } from "@/lib/chatList";
import { isAgentStartingError } from "@/lib/chatTypes";
import { useIsAdmin } from "@/hooks/useIsAdmin";
import { RECORD_CHATS_QUERY_KEY } from "@/hooks/useChatSwitch";
import {
  chatPanels,
  GROUP_RESULT_PANEL,
  panelFits,
  type ChatPanelChatKind,
  type ChatPanelContext,
  type ChatPanelEntry,
  type PanelId,
} from "@/extensionPoints/chatPanels";
import { useLabel } from "@/extensionPoints/useLabel";
import { BuildingBlockBoundary } from "@/components/shared/BuildingBlockBoundary";
import { agentIsRunning, type AgentWithState } from "@/components/chat/TerminalPanel";
import { GroupChatView } from "@/components/groupchat/GroupChatView";
import { CreateGroupModal } from "@/components/groupchat/CreateGroupModal";
import type { GroupDetail } from "@/lib/groupTypes";
import type { StateEvent } from "@/lib/chatTypes";
import AppShell from "@/components/layout/AppShell";
import { notify } from "@/lib/notify";
import { useTerminalRemountSignal } from "@/hooks/useTerminalRemountSignal";
import { useElementWidth } from "@/hooks/useElementWidth";
import { PanelResizeHandle } from "@/components/chat/PanelResizeHandle";
import { useComposerInset } from "@/components/chat/useComposerInset";
import { clampPanelWidth, defaultPanelWidth, loadPanelWidth, panelOverlays, savePanelWidth } from "@/lib/panelWidth";
import { loadRecentChats, rememberChat } from "@/lib/recentChats";
import { useChatDrawerStore } from "@/lib/chatDrawerStore";
import { CHATS_HREF, CHAT_ENTRY_PARAM, appPageBehind, chatUrl, dropRoute, isPhoneViewport, noteRoute, standOnList, takeDirectLoad, usePhoneViewport, type ChatKind } from "@/lib/chatHistory";
import { useHeadRuns } from "@/components/heads/useHeadRuns";
import { useBoundTasks } from "./useBoundTasks";
import { HeadChatPlaceholder } from "@/components/heads/HeadChatPlaceholder";
import { newerHeadRunIdFor, sortHeadsForList, type HeadRun } from "@/lib/heads";

// ── Last-selected-agent persistence ─────────────────────────────────────────
// Same try/catch-wrapped localStorage pattern as runtimes/page.tsx's
// CTX_STORAGE_KEY. ?agent=<id> (from the Agents list "open session" button)
// takes precedence over the stored value — see the restore effect below.
const LAST_AGENT_STORAGE_KEY = "mc-sessions-last-agent";

function loadLastAgentId(): string | null {
  try {
    return localStorage.getItem(LAST_AGENT_STORAGE_KEY);
  } catch { return null; }
}

function saveLastAgentId(id: string) {
  try {
    localStorage.setItem(LAST_AGENT_STORAGE_KEY, id);
  } catch {}
}

// ── Panel + detail-level + center-view persistence ──────────────────────────
const PANEL_STORAGE_KEY = "mc.chat.panel";
const DETAIL_STORAGE_KEY = "mc.chat.detail";
const VIEW_STORAGE_KEY = "mc.chat.view";
// Groups remember what was last open, like agents (ADR-075).
const LAST_GROUP_STORAGE_KEY = "mc-sessions-last-group";

function loadLastGroupId(): string | null {
  try {
    return localStorage.getItem(LAST_GROUP_STORAGE_KEY);
  } catch { return null; }
}

function saveLastGroupId(id: string | null) {
  try {
    if (id) localStorage.setItem(LAST_GROUP_STORAGE_KEY, id);
    else localStorage.removeItem(LAST_GROUP_STORAGE_KEY);
  } catch {}
}
const VALID_DETAIL_LEVELS = DETAIL_LEVELS.map((d) => d.key);
const VALID_CENTER_VIEWS = CENTER_VIEWS.map((v) => v.key);

// Any registered `chat.panel` entry (ADR-107). A stale or unknown value (for
// example "terminal" from before the center-view toggle) falls back to null.
function loadActivePanel(): PanelId | null {
  try {
    const v = localStorage.getItem(PANEL_STORAGE_KEY);
    return v && chatPanels.has(v) ? v : null;
  } catch { return null; }
}

function saveActivePanel(panel: PanelId | null) {
  try {
    if (panel) localStorage.setItem(PANEL_STORAGE_KEY, panel);
    else localStorage.removeItem(PANEL_STORAGE_KEY);
  } catch {}
}

function loadDetailLevel(): DetailLevel {
  try {
    const v = localStorage.getItem(DETAIL_STORAGE_KEY);
    return (VALID_DETAIL_LEVELS as string[]).includes(v ?? "") ? (v as DetailLevel) : "normal";
  } catch { return "normal"; }
}

function saveDetailLevel(level: DetailLevel) {
  try {
    localStorage.setItem(DETAIL_STORAGE_KEY, level);
  } catch {}
}

function loadCenterView(): CenterView {
  try {
    const v = localStorage.getItem(VIEW_STORAGE_KEY);
    return (VALID_CENTER_VIEWS as string[]).includes(v ?? "") ? (v as CenterView) : "chat";
  } catch { return "chat"; }
}

function saveCenterView(view: CenterView) {
  try {
    localStorage.setItem(VIEW_STORAGE_KEY, view);
  } catch {}
}

// ── Sidebar collapse persistence ────────────────────────────────────────────
// Desktop rail only (SessionSidebar's `collapsed` prop is a no-op on the
// mobile `sheet` variant, which has its own collapsed-by-default toggle).
const SIDEBAR_STORAGE_KEY = "mc.chat.sidebar";

function loadSidebarCollapsed(): boolean {
  try {
    return localStorage.getItem(SIDEBAR_STORAGE_KEY) === "collapsed";
  } catch { return false; }
}

function saveSidebarCollapsed(collapsed: boolean) {
  try {
    localStorage.setItem(SIDEBAR_STORAGE_KEY, collapsed ? "collapsed" : "open");
  } catch {}
}

// ── Transcript availability ─────────────────────────────────────────────────
// Mirrors the backend's fail-closed gate exactly (resolve_transcript_dir,
// backend/app/services/transcript_chat.py): cli-bridge agents always have a
// transcript; host agents only if their slug is the Boss (whose transcript
// lives in Mark's own ~/.claude, privacy-filtered separately). Every other
// host agent (Hermes, Jarvis) and "manual"/"claude-code" runtime agents have
// none — chat falls back to the empty state + terminal shortcut.
const BOSS_SLUGS = new Set(["boss", "boss-host"]);

function agentHasTranscript(agent: AgentWithState | null | undefined): boolean {
  if (!agent) return false;
  // ACP agents (`headless_chat`) write to the same omp store, also on
  // the host — chat is the only surface there. The attribute comes
  // from the backend, which resolves the same path; do not recompute it here.
  if (agent.headless_chat) return true;
  if (agent.agent_runtime === "cli-bridge") return true;
  return agent.agent_runtime === "host" && !!agent.slug && BOSS_SLUGS.has(agent.slug);
}

// ── New chat = an empty draft (concept "Neuer Chat", P1 + P4) ───────────────
// "New chat" opens `?new=1`: an empty chat that does not exist yet, the agent
// chosen in a chip above the composer. The chat is made on the first send —
// `POST /chat-record/chats`, then the send with its `chatId` — and the URL
// becomes the real chat's. No empty rows: nothing is made before a send.
// `?pick=1` (the old picker's address) opens the draft too.

/** The core's reasons for not beginning a chat, and the words for each. */
const CORE_REFUSALS = [
  ["core_is_not_on", "coreOff"],
  ["no_journal", "noJournal"],
  ["agent_unreachable", "agentUnreachable"],
] as const;

/** How long a chat named in the address waits for the record's chat list
 *  (which says whether it lives in the chat core) before it opens as today. */
const DOOR_WAIT_MS = 2_000;

/** The reason a refusal carries: the core's transport keeps it in `reason`
 *  (Refused) or in what the server said (Unreachable, a 5xx); the record's
 *  API puts it in the message. */
function refusalOf(err: unknown): string {
  if (err instanceof Refused) return err.reason;
  if (err instanceof Unreachable && typeof err.said.reason === "string") return err.said.reason;
  return err instanceof Error ? err.message : "";
}

/** How long the first send waits for the record to make the chat before it
 *  gives the text back — a hanging request must never lock the draft. */
const NEW_CHAT_TIMEOUT_MS = 15_000;
/** An agent that is still starting gets the first line once more after this. */
const NEW_CHAT_START_RETRY_MS = 3_000;

const NO_ANSWER = "new chat: no answer in time";

function withTimeout<T>(p: Promise<T>, ms: number): Promise<T> {
  let timer: ReturnType<typeof setTimeout> | undefined;
  return Promise.race([
    p,
    new Promise<never>((_, reject) => {
      timer = setTimeout(() => reject(new Error(NO_ANSWER)), ms);
    }),
  ]).finally(() => clearTimeout(timer));
}

/** Is the chat record on? Its list says `enabled: false` while it is off;
 *  a list that could not be read cannot make a chat either. */
function recordOnOf(list: unknown, failed: boolean): boolean {
  if (failed || list === undefined) return false;
  return (list as { enabled?: boolean }).enabled !== false;
}

/** Send once more if the agent is still booting (409 `agent_starting`). */
async function sendRetryingStart(send: () => Promise<unknown>): Promise<void> {
  try {
    await send();
  } catch (err) {
    if (!isAgentStartingError(err)) throw err;
    await new Promise((r) => setTimeout(r, NEW_CHAT_START_RETRY_MS));
    await send();
  }
}

// ── Main Page ─────────────────────────────────────────────────────────────────

function SessionsPageContent() {
  const t = useTranslations("sessions");
  const labelOf = useLabel();
  const tCockpit = useTranslations("cockpit");
  const tChatView = useTranslations("chatView");
  const qc = useQueryClient();
  const searchParams = useSearchParams();
  const router = useRouter();
  const pathname = usePathname() ?? "/sessions";
  const { activeBoardId } = useAppStore();
  // "New chat" (drawer and desktop column) opens an empty draft (P4).
  const drafting = searchParams.get("new") === "1" || searchParams.get("pick") === "1";
  // "All chats" (the quiet link under the shell's chat list): the full list
  // — agents by project, head runs with their archive, groups and the group
  // archive — in place of the chat, on the desktop too.
  // "Older chats" (/older-chats, the same page): the list of what was before —
  // agents by project, groups, head runs — in place of the chat.
  const olderList = pathname === OLDER_CHATS_HREF;
  const allChats = (searchParams.get("all") === "1" || olderList) && !drafting;
  // The record's list says which chats live in the chat core (`core`): the
  // door in the URL effect below sends those to the new view. The same
  // query as the chat list's and the draft's — one request serves all.
  const {
    data: doorList,
    isPending: doorListAsked,
    error: doorListError,
    refetch: refetchDoorList,
  } = useQuery({
    queryKey: RECORD_CHATS_QUERY_KEY,
    queryFn: () => api.chatRecord.listChats(),
    retry: false,
  });
  // An address that names a chat waits for the list (with a sign that it
  // opens), and then a moment at most: after DOOR_WAIT_MS it opens as today.
  // Either way the door still moves it on if the list names it as a chat of
  // the core later.
  const [doorWaited, setDoorWaited] = useState(false);
  useEffect(() => {
    if (!doorListAsked) return;
    const timer = setTimeout(() => setDoorWaited(true), DOOR_WAIT_MS);
    return () => clearTimeout(timer);
  }, [doorListAsked]);
  const doorListPending = doorListAsked && !doorWaited;
  // The list could not be read (not: the record is off, 404). A further chat
  // (`&chat=`) may then live in the core, which today's view cannot read: it
  // would drop the chat and show another one. So it waits, says so, and
  // offers to try again.
  // Only without a list: a failed RE-read (a return to the window, a 503)
  // keeps the list it had, so an open chat stays open.
  const doorListFailed = !doorList && !!doorListError && !doorListError.message.startsWith("API 404");
  const doorAgent = !drafting ? searchParams.get("agent") : null;
  const doorHold = !doorAgent ? null : doorListPending ? "wait" : doorListFailed && searchParams.get("chat") ? "failed" : null;
  const isAdmin = useIsAdmin();
  const startPageLeft = useRef(false);
  const doorTaken = useRef<string | null>(null);
  const [selected, setSelected] = useState<AgentWithState | null>(null);
  // The group selection deliberately sits NEXT TO the agent selection instead of in a
  // union: whoever jumps from a group back to their agent lands
  // in the same session again instead of an empty page.
  const [selectedGroupId, setSelectedGroupId] = useState<string | null>(null);
  // Heads in Chats (heads-sichtbar PR 2) — a third, mutually-exclusive
  // selection NEXT TO `selected`/`selectedGroupId`, same pattern groups
  // already use: picking a head does NOT null the other two (an agent
  // auto-select effect below would otherwise immediately re-fire and steal
  // the selection back the instant `selected` became null).
  const [selectedHeadId, setSelectedHeadId] = useState<string | null>(null);
  const [createGroupOpen, setCreateGroupOpen] = useState(false);
  // The draft's agent as chosen in the chip; null = the default.
  const [draftAgentId, setDraftAgentId] = useState<string | null>(null);
  /** Why the core would not begin the draft's chat: a line above the field,
   *  in sight with the text that came back (a toast would cover the field). */
  const [draftRefusal, setDraftRefusal] = useState<string | null>(null);
  // The chat a draft's first send makes — kept as the PROMISE, set before
  // anything is awaited: a second send while the first is still on its way
  // (a quick second Enter on a slow phone network) goes into the same chat,
  // and a retry after a failed send reuses it too. A fresh draft forgets it.
  const draftChat = useRef<{ agentId: string; core: boolean; chatId: Promise<string> } | null>(null);
  // The draft's sends, one after the other: the lines reach the chat in the
  // order they were typed.
  const draftQueue = useRef<Promise<unknown>>(Promise.resolve());
  // Is the operator still in the draft? A new chat that arrives after they
  // left the page or the draft (back swipe, a tab tap, a slow phone network)
  // must not pull them into it.
  const mounted = useRef(true);
  useEffect(() => {
    mounted.current = true;
    return () => {
      mounted.current = false;
    };
  }, []);
  const draftingNow = useRef(drafting);
  // Which draft this is: a send that answers late finishes only in the draft
  // it began in, never in a new one opened meanwhile.
  const draftGen = useRef(0);
  useEffect(() => {
    draftingNow.current = drafting;
    if (!drafting) return;
    draftGen.current += 1;
    draftChat.current = null;
    setDraftRefusal(null);
  }, [drafting]);
  // Mobile (<md) stack navigation: which pane is visible. Desktop (≥md) ignores
  // this and always shows the split. Kept separate from `selected` so a
  // return-to-list action doesn't null `selected` (which would immediately
  // re-trigger the auto-select effect below and snap back).
  const [mobileView, setMobileView] = useState<"list" | "chat">("list");
  const [activePanel, setActivePanelState] = useState<PanelId | null>(null);
  // Chat stream status, mirrored up from ChatView's own useChatStream
  // subscription (ChatView.onStatusChange) — drives DiffPanel's refreshHot
  // without opening a second SSE connection just to read one field.
  const [chatStatus, setChatStatus] = useState<StateEvent["status"] | null>(null);
  const [detailLevel, setDetailLevelState] = useState<DetailLevel>("normal");
  const [centerView, setCenterViewState] = useState<CenterView>("chat");
  const [sidebarCollapsed, setSidebarCollapsedState] = useState(false);
  const [restartTick, setRestartTick] = useState<Record<string, number>>({});
  // Side panel width (ADR-099): `null` = the default (45 % of the island).
  // The raw value is what the operator chose; what is drawn is always clamped
  // to the island measured right now (lib/panelWidth.ts).
  const [panelWidthChoice, setPanelWidthChoice] = useState<number | null>(null);
  const [islandRef, islandWidth] = useElementWidth<HTMLDivElement>();
  const panelWidth = clampPanelWidth(panelWidthChoice ?? defaultPanelWidth(islandWidth), islandWidth);
  const panelOverlay = panelOverlays(islandWidth);

  // Persisted state is read from localStorage after mount (SSR has no
  // window) — same pattern as loadLastAgentId's restore effect below.
  useEffect(() => {
    setActivePanelState(loadActivePanel());
    setDetailLevelState(loadDetailLevel());
    setCenterViewState(loadCenterView());
    setSidebarCollapsedState(loadSidebarCollapsed());
    setPanelWidthChoice(loadPanelWidth());
  }, []);

  // Never three content columns at the same time (operator finding 22.08.2026).
  // Measured at 1440px with the panel open: list 258 · chat 265 · panel 497.
  // 265px is about 30 characters per line — reading is comfortable from 45. A
  // single URL broke across four lines there. No fine-tuning saves that, the
  // column is too narrow; so the list yields as soon as a panel opens.
  //
  // The previous state is remembered and handed back on closing: whoever
  // deliberately had the list open gets it back — the rule steps in,
  // it does not take over.
  const sidebarBeforePanel = useRef<boolean | null>(null);

  function setActivePanel(next: PanelId | null) {
    if (next && !panel) {
      sidebarBeforePanel.current = sidebarCollapsed;
      if (!sidebarCollapsed) setSidebarCollapsed(true);
    } else if (!next && panel) {
      if (sidebarBeforePanel.current === false) setSidebarCollapsed(false);
      sidebarBeforePanel.current = null;
    }
    setActivePanelState(next);
    saveActivePanel(next);
  }

  /** One rule for every chat switch: a panel that does not belong to the
   *  next chat's kind closes (a group's result next to an agent, changes
   *  next to a group, any panel next to a head). */
  function closePanelUnlessFits(nextKind: ChatPanelChatKind) {
    // Measured against what is on screen: a stored panel that is hidden in
    // this chat (`panel` null) is dropped too, so it cannot pop up again in
    // the next chat the operator did not open it for.
    if (activePanel && (panel === null || !panelFits(activePanel, nextKind))) setActivePanel(null);
  }

  function setDetailLevel(level: DetailLevel) {
    setDetailLevelState(level);
    saveDetailLevel(level);
  }

  function setCenterView(view: CenterView) {
    setCenterViewState(view);
    saveCenterView(view);
  }

  function setSidebarCollapsed(collapsed: boolean) {
    setSidebarCollapsedState(collapsed);
    saveSidebarCollapsed(collapsed);
  }

  // Status changes arrive live over SSE; these polls only catch a missed
  // event, so they ask calmly (test team 21.11.2026: the chat moved
  // 1.8 MB per idle minute, most of it these two lists).
  const { data: dockerAgents = [], isLoading, isError } = useQuery({
    queryKey: ["agents", "docker-sessions"],
    queryFn: () => api.agents.listDockerSessions(),
    refetchInterval: 30_000,
  });

  const { data: hostAgents = [], isLoading: hostLoading } = useQuery({
    queryKey: ["agents", "host-sessions"],
    queryFn: () => api.agents.listHostSessions(),
    refetchInterval: 15_000,
  });

  // Groups (ADR-075). Own query next to the agents — a group hangs
  // on no board and no agent, it is a room of its own.
  // include_archived, so that ONE query feeds the active list AND the
  // archive section — and an open archived group is not deselected by the
  // "group vanished" cleanup below.
  const { data: groups = [] } = useQuery({
    queryKey: ["groups"],
    queryFn: () => api.groups.list({ includeArchived: true }),
    refetchInterval: 10_000,
  });
  const activeGroups = groups.filter((g) => !g.archived_at);
  const archivedGroups = groups.filter((g) => g.archived_at);

  const { data: selectedGroup = null } = useQuery({
    queryKey: ["group", selectedGroupId],
    queryFn: () => api.groups.get(selectedGroupId!),
    enabled: !!selectedGroupId,
    // The history arrives live via SSE; this query only keeps header data
    // (status, members, budget) fresh in case an event is lost.
    refetchInterval: 15_000,
  });

  // Which kind of chat the column actually renders — the same order and the
  // same conditions as the chat column below (draft, head, a LOADED group,
  // else the agent chat). While a group still loads, the agent chat is on
  // screen, so the kind is "agent".
  const chatKind: ChatPanelChatKind = drafting
    ? "agent"
    : selectedHeadId
      ? "head"
      : selectedGroupId && selectedGroup
        ? "group"
        : "agent";
  // The panel actually shown: the stored choice only while it belongs to this
  // kind of chat. Every reader below uses this one value (render, composer
  // inset, header state, sidebar memory) — a stored group panel next to an
  // agent chat draws nothing and reserves nothing.
  // A panel offered only to some agents (the seal of a sealed place) follows
  // the selected agent's capability; `selected` carries it from the list.
  const panel: PanelId | null = panelFits(activePanel, chatKind, chatKind === "agent" ? selected : null)
    ? activePanel
    : null;
  // Overlay mode: panel and veil stop above the composer (send stays free).
  const composerInset = useComposerInset(panelOverlay && panel !== null, selected?.id);

  // Only the tasks the listed agents are bound to — not the board's whole
  // list (about 1 MB on a busy board) to look up one task per agent.
  const { tasks, refetch: refetchTasks, isSuccess: tasksLoaded } = useBoundTasks(
    activeBoardId,
    [...dockerAgents, ...hostAgents],
  );

  const { data: projects = [] } = useQuery({
    queryKey: ["projects", activeBoardId],
    queryFn: () => api.projects.list(activeBoardId!),
    enabled: !!activeBoardId,
  });

  // Heads in Chats (heads-sichtbar PR 2) — the one shared "/heads?
  // recent_days=" fetch (bauplan §3.2: "nie je Zeile abfragen"); `null`
  // while the launcher is off or the probe hasn't resolved yet, same as
  // every other heads consumer.
  const { runs: headRuns, archivedCount: headArchivedCount, isLoading: headRunsLoading } = useHeadRuns();
  const sortedHeadRuns = useMemo(() => sortHeadsForList(headRuns), [headRuns]);
  // The SELECTED head's own full record: usually already in `headRuns`
  // (most runs are inside the 7-day window), but a run opened from the
  // Archive sheet is not — this one-off fetch covers exactly that case
  // without a second poll for the common one.
  const headFromRecent = selectedHeadId ? headRuns.find((r) => r.run_id === selectedHeadId) ?? null : null;
  const {
    data: headFetched = null,
    isLoading: headFetchedLoading,
  } = useQuery({
    queryKey: ["heads", selectedHeadId],
    queryFn: () => api.heads.get(selectedHeadId as string),
    enabled: !!selectedHeadId && !headFromRecent,
    staleTime: 30_000,
    // A 404 (deleted/cleaned-up run, or a stale `?head=` link) is a real
    // answer, not a transient failure — retrying would only delay the
    // "not found" state below, never fix it.
    retry: false,
  });
  const selectedHeadRun: HeadRun | null = headFromRecent ?? headFetched;
  // `selectedHeadId` is set (by `handleSelectHead`/the `?head=` deep-link
  // effect below) BEFORE `selectedHeadRun` resolves, in two real cases: the
  // Archive sheet's own row tap (an archived run is never in `headRuns`)
  // and every `?head=` link (the recent list has not loaded on page load
  // yet). Rendering `ChatView` with `head={null}` during that gap used to
  // fall straight into its generic "pick a session" copy — chromeless, no
  // header, no back chevron, on the phone — and, before `ChatView`'s own
  // hooks-order fix, crash outright the moment the real run arrived a tick
  // later on the SAME mounted instance (review finding on PR #756). These
  // two flags swap in `HeadChatPlaceholder` for that gap instead.
  const headStillResolving =
    !!selectedHeadId && !selectedHeadRun && (headRunsLoading || (!headFromRecent && headFetchedLoading));
  const headNotFound = !!selectedHeadId && !selectedHeadRun && !headStillResolving;

  // The "open the newer run" link in a superseded `needs_you` footer
  // (review finding on PR #756 round 4) needs the FULL run history for
  // this one task, not just the 7-day `headRuns` window: a `needs_you` run
  // opened from the Archive sheet can be old enough that both it and its
  // successor have long since aged out of `headRuns` entirely. A plain
  // `GET /heads?task_id=` (no `recent_days`) is the one call that returns
  // every run for a task regardless of age — enabled only while it could
  // matter (the selected run is actually `needs_you`), and cheap: one task's
  // worth of runs, not the whole fleet.
  const needsYouTaskId = selectedHeadRun?.state === "needs_you" ? selectedHeadRun.task_id : null;
  const { data: taskRunHistory } = useQuery({
    queryKey: ["heads", "runs", "by-task", needsYouTaskId],
    queryFn: () => api.heads.list({ taskId: needsYouTaskId as string }),
    enabled: !!needsYouTaskId,
    staleTime: 30_000,
  });
  const newerHeadRunId = useMemo(() => {
    if (!selectedHeadRun || selectedHeadRun.state !== "needs_you") return null;
    const candidates = taskRunHistory?.runs ?? headRuns;
    return newerHeadRunIdFor(selectedHeadRun, candidates);
  }, [selectedHeadRun, taskRunHistory, headRuns]);

  const agents: AgentWithState[] = [...dockerAgents, ...hostAgents];

  // `selected` is a SNAPSHOT taken when the row was clicked — it never updates,
  // while the two agent queries refetch every 5–10s. Anything derived from it
  // (status, current task, container state) would be frozen at selection time:
  // the chat's working-on row would keep naming a task the agent finished ten
  // minutes ago, or stay empty for one it has picked up since. Re-resolving the
  // id against the live list fixes that for every consumer at once. The
  // snapshot stays the fallback for the frame before a refetch lands — and for
  // an agent that has since been deleted, where it is all that is left.
  const selectedLive: AgentWithState | null =
    (selected ? agents.find((a) => a.id === selected.id) : undefined) ?? selected;

  // The chat's working-on row finds the bound task in the board's task list,
  // and that list has no refetch of its own. An agent that picks up a task
  // after the list loaded would show no row until something else refetched
  // it. So when the live agent names a task the list does not have, fetch the
  // list once more — once per task id, so a task on another board never loops.
  const workingOnId = selectedLive?.current_task_id ?? null;
  const workingOnMissing = !!workingOnId && !tasks.some((task) => task.id === workingOnId);
  // Only after the first load: a fetch still in flight is not "missing".
  useEffect(() => {
    if (workingOnMissing && tasksLoaded) void refetchTasks();
  }, [workingOnId, workingOnMissing, tasksLoaded, refetchTasks]);

  const invalidate = () => {
    qc.invalidateQueries({ queryKey: ["agents", "docker-sessions"] });
    qc.invalidateQueries({ queryKey: ["agents", "host-sessions"] });
  };

  // Before the start page below, which may take this route back again.
  const routeHere = `${pathname}${searchParams.size ? `?${searchParams}` : ""}`;
  useEffect(() => noteRoute(routeHere), [routeHere]);

  // The chat core runs and the address names no chat: the chat list, like
  // every start (ADR-102, amended 24.12.2026) — never an agent's page (a link
  // that names an old chat still opens it, below). Bare `/sessions` already
  // goes there on the server (src/middleware.ts); this is for an address
  // with only other parameters. Needs no agent.
  useEffect(() => {
    if (doorListPending || doorList?.coreOn !== true) return;
    if (searchParams.get("agent") || searchParams.get("group") || searchParams.get("head") || drafting || allChats) {
      // The address moved on (the draft is this same page): the next time it
      // names no chat, the start page decides anew.
      startPageLeft.current = false;
      return;
    }
    // Once per visit: the page is on its way out after the replace.
    if (startPageLeft.current) return;
    startPageLeft.current = true;
    dropRoute(routeHere);
    router.replace(CHATS_HREF, { scroll: false });
  }, [doorList, doorListPending, searchParams, drafting, allChats, router, routeHere]);

  // Restore the last-viewed agent on load: ?agent=<id> (Agents list "open
  // session" button) wins over the localStorage memory, which wins over the
  // previous fallback (first running agent, else the first in the list).
  useEffect(() => {
    if (agents.length === 0 || selected) return;
    // The door first (lib/chatDoor.ts): a chat in the chat core is never
    // shown in this view, not even for a moment — today's view would take
    // its `&chat=` for a missing chat and drop it.
    if (doorListPending) return;
    const doorChats = doorList?.chats ?? [];
    const paramId = searchParams.get("agent");
    if (paramId && coreDoorFor(doorChats, paramId, searchParams.get("chat"))) return; // the URL effect sends it on
    // The last chat restored below: an agent whose own chat lives in the
    // core opens there (not over the draft or the full list).
    const ownChatInCore = (agentId: string) => (drafting || allChats ? null : coreDoorFor(doorChats, agentId, null));
    // The chat core runs and the address names no chat: the start page effect
    // above decides (or a list screen / the draft stands) — no chat is picked
    // here, least of all an old one.
    if (doorList?.coreOn === true && !paramId && !searchParams.get("group") && !searchParams.get("head")) return;
    const paramAgent = paramId ? agents.find((a) => a.id === paramId) : undefined;
    // While the chat core does not run, this page is still where an old
    // chat opens: a deep link and a remembered selection alike go straight to
    // the chat screen on the phone (the app's start is the chat list, ADR-102
    // amended 24.12.2026; the draft is a chat screen too).
    const open = true;
    if (paramAgent) { setSelected(paramAgent); setMobileView("chat"); return; }

    // ONE source for "the last chat": lib/recentChats (written on every
    // pick, drawer link and deep link). The old per-kind keys only fill in
    // for a device that has no recent list yet. Two competing keys opened
    // the wrong chat (shell review A1, operator pictures 18.11.2026).
    const last = loadRecentChats()[0];
    const storedId = last ? (last.kind === "agent" ? last.id : loadLastAgentId()) : loadLastAgentId();
    const storedAgent = storedId ? agents.find((a) => a.id === storedId) : undefined;
    const storedDoor = storedAgent ? ownChatInCore(storedAgent.id) : null;
    if (storedDoor) { router.replace(storedDoor, { scroll: false }); return; }
    if (storedAgent) { setSelected(storedAgent); if (open) setMobileView("chat"); return; }

    const running = agents.find((a) => agentIsRunning(a));
    const fallback = running ?? agents[0];
    const fallbackDoor = ownChatInCore(fallback.id);
    if (fallbackDoor) { router.replace(fallbackDoor, { scroll: false }); return; }
    setSelected(fallback);
    if (open) setMobileView("chat");
    // The chat on screen is the last chat from now on — the drawer marks it.
    if (!last || last.kind === "agent") rememberChat({ kind: "agent", id: fallback.id });
  }, [agents, selected, searchParams, doorList, doorListPending, drafting, allChats, router]);

  // The draft is a chat screen: opening it shows the chat column on the phone.
  useEffect(() => {
    if (drafting) setMobileView("chat");
  }, [drafting]);
  // "All chats" is the list screen (on the phone the list it already has).
  useEffect(() => {
    if (allChats) setMobileView("list");
  }, [allChats]);

  // Remember the selection for the next visit.
  useEffect(() => {
    if (selected) saveLastAgentId(selected.id);
  }, [selected]);

  // A deep link that arrives while the page is already open (phone nav V2:
  // a "continue a chat" chip in the ⊕ sheet, or the Chats tab) opens that
  // chat. The restore effects above only run before the first selection, so
  // without this the URL would change and the screen would not. Each value
  // is handled once.
  //
  // Phone history (lib/chatHistory.ts): back from an open chat — the edge
  // swipe is the browser's back — must land on the chats list, so the list
  // is the entry directly behind every chat. A link from elsewhere carries
  // `enter=1`; when it opens this page, its one entry becomes two: the list
  // written beneath, the chat on top (`standOnList`). Entries the browser returns to
  // later carry no marker and are left alone (no doubled list on reload or
  // back/forward).
  const handledParam = useRef<string | null>(null);
  // Decided on the first run of this mount: did a link (or a direct load)
  // open the page on a chat whose list still has to go underneath it?
  const arrival = useRef<"pending" | "insert" | "none">("pending");
  // The chat the URL named last — when it leaves the URL, back went to the list.
  const lastChatKey = useRef<string | null>(null);
  // Its URL — where dismissing the drawer that back opened returns to.
  const lastChatUrl = useRef<string | null>(null);
  // Did the browser step through history (back/forward, Safari's edge
  // swipe, the header chevron's router.back) to the URL now on screen? Only
  // such a step is "back went to the list". A push that drops the chat from
  // the URL — "+ new chat" (`?new=1`), "all chats" (`?all=1`) — is a pick,
  // not back: it must not open the drawer again (operator report
  // 17.12.2026: the drawer sprang back over a new chat and dismissing it
  // returned to the old chat, so no new chat could be made).
  const historyStep = useRef(false);
  const seenSearch = useRef<string | null>(null);
  // The popstate the effect below already took as a step (see there) — the
  // listener must not count it a second time.
  const takenPop = useRef<Event | null>(null);
  useEffect(() => {
    const onPop = (e: PopStateEvent) => {
      if (e !== takenPop.current) historyStep.current = true;
    };
    window.addEventListener("popstate", onPop);
    return () => window.removeEventListener("popstate", onPop);
  }, []);
  useEffect(() => {
    // Consumed by the first run that sees the new URL; later runs for the
    // same URL (agents/groups loading) are not a step any more.
    const search = searchParams.toString();
    let viaHistory = false;
    if (search !== seenSearch.current) {
      // Two orders, both live: React renders a popstate's update
      // synchronously inside Next's own popstate listener (registered before
      // ours), so this runs while that event is still being dispatched —
      // `window.event`. When the render comes later, our listener has
      // already set `historyStep`.
      const current = typeof window === "undefined" ? undefined : window.event;
      const inPopstate = current?.type === "popstate";
      if (inPopstate) takenPop.current = current;
      viaHistory = historyStep.current || inPopstate;
      historyStep.current = false;
      seenSearch.current = search;
    }
    const agentParam = searchParams.get("agent");
    const groupParam = searchParams.get("group");
    const headParam = searchParams.get("head");
    // A further chat of the agent (chats slice S2): part of the key and of
    // every URL below — ChatView reads it from there.
    const chatParam = agentParam ? searchParams.get("chat") : null;
    // The door (lib/chatDoor.ts): every link that names a chat lands here —
    // list rows, search hits, notifications, "last chat", one typed by hand.
    // A chat in the chat core is read only by the new view: on to `/chat`
    // (replace, so back skips this address). Until the record's list has
    // answered nothing opens; a list that cannot be read opens as before.
    if (agentParam && !drafting) {
      if (doorListPending || (doorListFailed && chatParam)) return;
      const door = coreDoorFor(doorList?.chats ?? [], agentParam, chatParam);
      if (door) {
        // A search hit keeps its message; a link from outside keeps its
        // marker, so the phone puts the chat list beneath the chat there.
        const carried = new URLSearchParams();
        for (const name of ["msg", CHAT_ENTRY_PARAM]) {
          const value = searchParams.get(name);
          if (value) carried.set(name, value);
        }
        // Typed or bookmarked: `/chat` can no longer tell (its address is not
        // the one loaded), so the marker goes along and the phone still puts
        // the list beneath the chat.
        if (arrival.current === "pending") {
          if (takeDirectLoad()) carried.set(CHAT_ENTRY_PARAM, "1");
          arrival.current = "none";
        }
        const target = carried.size ? `${door}&${carried}` : door;
        // Once per address: the page is on its way out after the replace.
        if (doorTaken.current === searchParams.toString()) return;
        doorTaken.current = searchParams.toString();
        dropRoute(routeHere);
        router.replace(target, { scroll: false });
        return;
      }
    }
    const key = agentParam ? `agent:${agentParam}${chatParam ? `#${chatParam}` : ""}` : groupParam ? `group:${groupParam}` : headParam ? `head:${headParam}` : null;
    const viaLink = searchParams.get(CHAT_ENTRY_PARAM) === "1";
    if (arrival.current === "pending") {
      const direct = takeDirectLoad();
      // The list goes beneath only when nothing of the app is behind: a link
      // from inside the app keeps the page the person came from behind it.
      arrival.current = key && (direct || (viaLink && !appPageBehind(routeHere))) ? "insert" : "none";
      // The older chats or a new chat opened straight: the list beneath, as
      // AppShell does it for the pages that take no part here.
      if (!key && direct && (olderList || drafting) && isPhoneViewport()) standOnList(routeHere);
    }
    if (!key) {
      // The URL no longer names a chat, so the next link to the SAME chat
      // must open it again.
      handledParam.current = null;
      // Back (swipe, browser or the header chevron) left the chat's entry
      // for the list's. On the phone that list is the new chats list
      // (`/chats`), never the old full-screen one (operator reports 15.12.
      // and 24.12.2026): the edge swipe is the browser's own back and cannot
      // be stopped in an installed web app, so the entry beneath is replaced
      // by the right page. Older chats (`/older-chats`) keep their own list.
      // Desktop shows both. Only for a history step: a push without a chat
      // (new chat, all chats) shows what it pushed (see `historyStep`).
      if (lastChatKey.current) {
        if (viaHistory && isPhoneViewport() && pathname === "/sessions") {
          router.replace(CHATS_HREF, { scroll: false });
        } else {
          setMobileView("list");
        }
      }
      lastChatKey.current = null;
      lastChatUrl.current = null;
      return;
    }
    if (key === handledParam.current) return;
    let url: string;
    // The chat's own URL, without a search hit's jump (`&msg=…`).
    let plainUrl: string | null = null;
    if (agentParam) {
      const agent = agents.find((a) => a.id === agentParam);
      if (!agent) return; // list not loaded yet — try again on the next render
      handledParam.current = key;
      setSelected(agent);
      setSelectedGroupId(null);
      saveLastGroupId(null);
      setSelectedHeadId(null);
      setMobileView("chat");
      rememberChat({ kind: "agent", id: agent.id });
      // A search hit's message (`&msg=…`) rides along: ChatView jumps to it.
      plainUrl = chatParam ? furtherChatHref(agent.id, chatParam) : chatUrl("agent", agent.id);
      url = carryJumpParams(plainUrl, searchParams);
    } else if (groupParam) {
      if (!groups.some((g) => g.id === groupParam)) return;
      handledParam.current = key;
      setSelectedGroupId(groupParam);
      saveLastGroupId(groupParam);
      setSelectedHeadId(null);
      setMobileView("chat");
      rememberChat({ kind: "group", id: groupParam });
      url = chatUrl("group", groupParam);
    } else {
      // Unlike the agent/group branches above, a head deep link does not
      // wait for its own list to load first (`?head=` can point at a run
      // the 7-day window has never carried, e.g. a link from the Archive
      // sheet or an older inbox/task-detail row) — `handleSelectHead` below
      // asks for that one run directly, same as `selectedHeadRun`'s own
      // fallback query above.
      handledParam.current = key;
      setSelectedHeadId(headParam as string);
      setMobileView("chat");
      url = chatUrl("head", headParam as string);
    }
    lastChatKey.current = key;
    lastChatUrl.current = plainUrl ?? url;
    // The URL names a chat again (a pick, forward, the drawer dismissed):
    // the drawer no longer stands in for the list.
    if (useChatDrawerStore.getState().returnTo) useChatDrawerStore.getState().setOpen(false);
    const insert = arrival.current === "insert";
    arrival.current = "none";
    if (insert && isPhoneViewport()) {
      // The chats list beneath the chat, written without showing it
      // (lib/chatHistory.ts standOnList): no frame of a list in between.
      standOnList(url);
    } else if (viaLink) {
      // Already on the chats page (the list is behind), or on desktop:
      // only the marker goes.
      router.replace(url, { scroll: false });
    }
  }, [searchParams, agents, groups, router, pathname, doorList, doorListPending, doorListFailed, drafting, olderList, routeHere]);

  // The chat header's back chevron. On the phone the list is the history
  // entry behind an open chat (see above), so the chevron goes back exactly
  // like the swipe — no second list entry, and back from the list then
  // leaves the page.
  // Otherwise (desktop, or a chat the URL does not name): back to the list
  // and drop ?agent= / ?group= / ?head= from the URL — with the chat still
  // named there, a link to the same chat changed nothing (live 02.10.2026).
  // router.replace, not window.history: Next keeps its own copy of the
  // search params — a native replaceState changed the address bar but not
  // what useSearchParams/<Link> see (live re-test 02.10.2026).
  const backToList = useCallback(() => {
    const chatInUrl = !!(searchParams.get("agent") || searchParams.get("group") || searchParams.get("head"));
    if (chatInUrl && isPhoneViewport()) {
      router.back();
      return;
    }
    setMobileView("list");
    if (chatInUrl) router.replace(pathname, { scroll: false });
  }, [router, pathname, searchParams]);

  // An empty new chat is a page of its own: back goes to the page of the app
  // behind it, else to the chat list in its place.
  const leaveDraft = useCallback(() => {
    if (appPageBehind(routeHere)) router.back();
    else router.replace(CHATS_HREF, { scroll: false });
  }, [router, routeHere]);

  // Opening a chat from the list puts it on top of the list in history, so
  // back returns to the list. Phone only: desktop shows both side by side
  // and keeps one entry for the page. `replace` for a jump from one chat to
  // another (a head's newer run) — back still goes to the list.
  function putChatInHistory(kind: ChatKind, id: string, replace = false) {
    // A pick from the list settles how the page was entered — even if the
    // linked chat never loaded (deleted), its list must not go in later.
    arrival.current = "none";
    // Leaving the draft for a chat replaces it: the draft is a step, not a
    // place back goes to — and the URL must lose ?new=1, or the draft
    // would stay over the chat.
    // Older chats on the phone is a list people go back to: the chat goes on
    // top of it, it is not replaced.
    if (drafting || (allChats && !(olderList && isPhoneViewport()))) {
      router.replace(chatUrl(kind, id), { scroll: false });
      return;
    }
    if (!isPhoneViewport()) return;
    if (replace) router.replace(chatUrl(kind, id), { scroll: false });
    else router.push(chatUrl(kind, id), { scroll: false });
  }

  // `/new` became a further chat (201 `newChat`): open it on top of the
  // chat it was typed in, so back returns there.
  const openChatParam = searchParams.get("agent") === selectedLive?.id ? searchParams.get("chat") : null;
  const openFurtherChat = useCallback(
    (chatId: string) => {
      if (!selectedLive) return;
      // The list asks the record again now, not on its next poll — the new
      // chat's row has to stand there (and be marked) the moment it opens.
      void qc.invalidateQueries({ queryKey: ["chat-record", "chats"] });
      router.push(furtherChatHref(selectedLive.id, chatId), { scroll: false });
    },
    [router, selectedLive, qc],
  );
  // `?chat=` named a chat the record does not have: ChatView already shows
  // the agent's own chat — the URL follows (replace, so back skips it).
  const dropMissingChat = useCallback(() => {
    if (!selectedLive) return;
    router.replace(chatUrl("agent", selectedLive.id), { scroll: false });
  }, [router, selectedLive]);

  // ChatView jumped to `&msg=…` (or said why it could not): the one-shot
  // parameters leave the URL (replace), so a reload does not jump again and
  // the next tap on the same hit is a new URL — a new jump.
  const dropJumpParams = useCallback(() => {
    const rest = withoutJumpParams(searchParams.toString());
    router.replace(rest ? `${pathname}?${rest}` : pathname, { scroll: false });
  }, [router, pathname, searchParams]);

  // Phase 15 T3.7: re-mount the terminal when the backend switches the
  // selected agent's runtime (incl. cross-image recreate). Without this
  // the WebSocket still points at the killed container's tmux PTY and
  // shows a frozen buffer.
  useTerminalRemountSignal(selectedLive?.id ?? null, (payload) => {
    if (!selectedLive) return;
    setRestartTick((prev) => ({ ...prev, [selectedLive.id]: (prev[selectedLive.id] ?? 0) + 1 }));
    invalidate();
    notify.success(
      payload.image_changed
        ? t("runtimeSwitchedRebuilt")
        : t("runtimeSwitchedRestarted"),
    );
  });

  function handleSelect(agentId: string) {
    const agent = agents.find((a) => a.id === agentId);
    if (!agent) return;
    openAgentChat(agent);
  }

  /** The agent's own chat — a pick in the list, and the draft's dimmed rows. */
  function openAgentChat(agent: AgentWithState) {
    setSelected(agent);
    setSelectedGroupId(null);
    setSelectedHeadId(null);
    saveLastGroupId(null);
    setMobileView("chat");
    rememberChat({ kind: "agent", id: agent.id });
    putChatInHistory("agent", agent.id);
    // A group's result panel would otherwise stand empty next to the agent.
    closePanelUnlessFits("agent");
  }

  // ── The draft's agent chip (P4) ──
  // New chats need the record on (its list says `enabled: false` otherwise)
  // and an admin (only admins may create chats). Shared query with the chat
  // list — one request serves both.
  const recordQuery = {
    queryKey: RECORD_CHATS_QUERY_KEY,
    queryFn: () => api.chatRecord.listChats(),
    retry: false,
  } as const;
  const { data: recordList, isError: recordError } = useQuery({ ...recordQuery, enabled: drafting });
  // Not answered yet = unknown: the chip claims nothing and a send waits
  // for the answer (never "With X" first and "off" a moment later). An
  // unreachable record cannot make a chat: off.
  const recordKnown = recordList !== undefined || recordError;
  // While unknown the chip's menu is drawn as if on (so the default agent
  // does not jump once the answer comes); the send checks the real answer.
  const newChatsOn = isAdmin && (recordKnown ? recordOnOf(recordList, recordError) : true);
  // Only chat partners: an agent without a chat transcript (Hermes, Jarvis)
  // opens a terminal, not a chat — the chip leaves it out.
  const chatAgents = useMemo(() => agents.filter((a) => agentHasTranscript(a)), [agents]);
  // While the chat core runs ("coreOn", never a guess: an unread list offers
  // nothing) "New chat" begins a chat of the core, and the chip offers only
  // agents whose chats the core can hold — the server says it per agent. With
  // no such agent (or the core off) it is today's way.
  const coreOn = recordList?.coreOn === true;
  const coreChoices = useMemo(() => newChatChoices(chatAgents, { newChatsOn, core: true }), [chatAgents, newChatsOn]);
  const coreOffered = newChatsOn && coreOn && coreChoices.canStart.length > 0;
  const choices = useMemo(
    () => (coreOffered ? coreChoices : newChatChoices(chatAgents, { newChatsOn })),
    [coreOffered, coreChoices, chatAgents, newChatsOn],
  );
  const draftAgent: AgentWithState | null = useMemo(() => {
    const offered = [...choices.canStart, ...choices.onlyOne];
    const picked = draftAgentId ? offered.find((a) => a.id === draftAgentId) : undefined;
    if (picked) return picked;
    const recent = loadRecentChats().filter((c) => c.kind === "agent").map((c) => c.id);
    const last = loadLastAgentId();
    return defaultNewChatAgent(choices, last ? [...recent, last] : recent);
  }, [choices, draftAgentId]);

  /** The draft's first send: make the chat, send into it, then open it in
   *  place of the draft. An agent without a further chat (or new chats
   *  off) gets the line in its own chat, which then opens. Rejects — with a
   *  toast — to hand the text back to the composer. */
  function sendDraft(text: string, files: SentFile[] = []): Promise<void> {
    const agent = draftAgent;
    if (!agent) return Promise.reject(new Error("new chat: no agent"));
    const run = draftQueue.current.then(() => sendDraftNow(agent, text, files));
    draftQueue.current = run.catch(() => {});
    return run;
  }

  /** A new chat of the core for this agent, put into the list at once:
   *  `/chat` shows it from the creation's own answer, not after the list.
   *  Never an empty one found in the list: it may be another tab's or
   *  device's, still uploading its first message. This draft's own chat is
   *  kept in `draftChat` and reused from there (a first line that failed). */
  async function beginInCore(agentId: string, id?: string): Promise<RecordChat> {
    const made = await api.chatRecord.createChat(agentId, { core: true, id });
    const row: RecordChat = { ...made, legacyAgentId: made.legacyAgentId ?? agentId, core: true };
    qc.setQueryData<RecordChatList>(RECORD_CHATS_QUERY_KEY, (old) => ({
      enabled: true,
      coreOn: true,
      ...old,
      chats: [row, ...(old?.chats ?? []).filter((c) => c.id !== row.id)],
    }));
    return row;
  }

  /** A repeat went through: an earlier "Couldn't start a new chat" is no
   *  longer true and must not stay over the new chat's field. */
  function dropStaleFailure() {
    const failed = tCockpit("newChatFailed");
    const store = useNotificationStore.getState();
    for (const n of store.notifications) if (!n.dismissed && n.message === failed) store.dismissNotification(n.id);
  }

  async function sendDraftNow(agent: AgentWithState, text: string, files: SentFile[] = []): Promise<void> {
    const gen = draftGen.current;
    const stillDrafting = () => mounted.current && draftingNow.current && draftGen.current === gen;
    // The record's answer decides where the line goes — wait for it if the
    // chip is still waiting too.
    let canMake = newChatsOn;
    if (!recordKnown && isAdmin) {
      try {
        canMake = recordOnOf(await withTimeout(qc.fetchQuery(recordQuery), NEW_CHAT_TIMEOUT_MS), false);
      } catch (err) {
        // No answer at all in time: the text comes back, nothing is sent
        // (it would hang the next send too). A read that failed sends as before.
        if (err instanceof Error && err.message === NO_ANSWER) {
          if (stillDrafting()) notify.error(tCockpit("newChatFailed"));
          throw err;
        }
        canMake = false;
      }
    }
    const intoNewChat = canMake && choices.canStart.some((a) => a.id === agent.id);
    // Into the core when the record says it runs NOW: a line sent before the
    // list answered waits for it (bounded).
    let intoCore = false;
    if (stillDrafting()) setDraftRefusal(null);
    if (intoNewChat && (coreOffered || !recordList)) {
      const listNow = recordList ?? (await withTimeout(qc.fetchQuery(recordQuery), DOOR_WAIT_MS).catch(() => undefined));
      // What the person sees offered is what happens: only an answer that
      // says "off" changes it, never silence.
      if (listNow === undefined) {
        if (stillDrafting()) setDraftRefusal(tChatView("coreUnchecked"));
        throw new Error("draft_core_unchecked");
      }
      // The server says per agent whether the core can hold its chats.
      intoCore = listNow.coreOn === true && agent.can_start_core_chat === true;
    }
    // A chat this draft has begun keeps its kind for the retries: a core
    // switched off meanwhile never begins a second chat with the same words.
    const begun = draftChat.current;
    if (intoNewChat && begun?.agentId === agent.id && begun.core !== intoCore) {
      intoCore = begun.core;
    }
    if (!intoNewChat) {
      try {
        await sendRetryingStart(() => api.chat.sendText(agent.id, text));
      } catch (err) {
        notify.error(t("sendFailed"));
        throw err;
      }
      handOverFirstMessage(`agent:${agent.id}`, text);
      if (stillDrafting()) router.replace(chatUrl("agent", agent.id), { scroll: false });
      return;
    }
    try {
      if (draftChat.current?.agentId !== agent.id || draftChat.current.core !== intoCore) {
        const making = intoCore ? beginInCore(agent.id) : api.chatRecord.createChat(agent.id);
        const made = making.then((c) => c.id);
        const entry = { agentId: agent.id, core: intoCore, chatId: made };
        draftChat.current = entry;
        // A chat that could not be made is not kept: the next try asks again.
        // One that only took longer than the limit stays: the next try waits
        // for it instead of beginning a second one.
        made.catch(() => {
          if (draftChat.current === entry) draftChat.current = null;
        });
      }
      const id = await withTimeout(draftChat.current!.chatId, NEW_CHAT_TIMEOUT_MS);
      if (intoCore) {
        // A chat in the core: its first line goes through the core, and it
        // opens in the new view (which reads it from the record — no
        // hand-over needed).
        // The same limit as the creation's (and one more for each picture,
        // uploaded into the chat first): a line that hangs gives the text
        // back and does not hold the next send.
        // At the limit the send is aborted; its message id is kept, so a
        // repeat that the server already stored late is known as the same.
        const stop = new AbortController();
        try {
          await withTimeout(sendIntoCoreChat(id, text, files, stop.signal), NEW_CHAT_TIMEOUT_MS * (1 + files.length));
        } catch (err) {
          stop.abort();
          throw err;
        }
        forgetCoreSend(id, text);
        void qc.invalidateQueries({ queryKey: RECORD_CHATS_QUERY_KEY });
        if (!stillDrafting()) return;
        dropStaleFailure();
        rememberChat({ kind: "agent", id: agent.id });
        router.replace(coreViewHref(id), { scroll: false });
        return;
      }
      await sendRetryingStart(() => sendToChat(agent.id, id, text));
      handOverFirstMessage(id, text);
      // The list asks the record again now: the new row stands there (and
      // is marked) the moment the chat opens.
      void qc.invalidateQueries({ queryKey: RECORD_CHATS_QUERY_KEY });
      if (!stillDrafting()) return;
      dropStaleFailure();
      rememberChat({ kind: "agent", id: agent.id });
      router.replace(furtherChatHref(agent.id, id), { scroll: false });
    } catch (err) {
      // Whatever it was (record switched off meanwhile, 403, no answer in
      // time): the list is read again, so the chip says the truth next.
      void qc.invalidateQueries({ queryKey: RECORD_CHATS_QUERY_KEY });
      // The core refused to begin it, with its reason: it stopped between the
      // look and the send (409 `core_is_not_on`), the agent keeps no journal
      // (409 `no_journal`), or nobody could ask it (503 `agent_unreachable`).
      const said = intoCore ? CORE_REFUSALS.find(([reason]) => refusalOf(err).includes(reason)) : undefined;
      if (stillDrafting()) {
        if (said) setDraftRefusal(tChatView(said[1]));
        else notify.error(tCockpit("newChatFailed"));
      }
      throw err;
    }
  }

  function handleSelectGroup(groupId: string) {
    setSelectedGroupId(groupId);
    setSelectedHeadId(null);
    saveLastGroupId(groupId);
    setMobileView("chat");
    rememberChat({ kind: "group", id: groupId });
    putChatInHistory("group", groupId);
    closePanelUnlessFits("group");
  }

  // Heads in Chats (heads-sichtbar PR 2) — `selected`/`selectedGroupId`
  // stay whatever they were (same reasoning as `handleSelectGroup`'s own
  // choice not to touch `selected`): nulling them here would hand control
  // straight back to the auto-select effect above. No `rememberChat` — a
  // head run is not "the last chat" the way an agent/group is, it comes
  // and goes within the 7-day window on its own.
  function handleSelectHead(runId: string, replace = false) {
    setSelectedHeadId(runId);
    setMobileView("chat");
    putChatInHistory("head", runId, replace);
    closePanelUnlessFits("head");
  }

  // Group deep link (?group=<id>) and last opened group. The
  // deep link wins — same precedence as for ?agent=.
  useEffect(() => {
    if (groups.length === 0 || selectedGroupId) return;
    const paramId = searchParams.get("group");
    if (paramId && groups.some((g) => g.id === paramId)) {
      setSelectedGroupId(paramId);
      setMobileView("chat");
      return;
    }
    // Only when the last chat WAS this group (one source, see above).
    const last = loadRecentChats()[0];
    const storedId = last ? (last.kind === "group" ? last.id : null) : loadLastGroupId();
    if (storedId && groups.some((g) => g.id === storedId)) {
      setSelectedGroupId(storedId);
      setMobileView("chat");
    }
  }, [groups, selectedGroupId, searchParams]);

  // A deleted or vanished group must not leave the page empty.
  useEffect(() => {
    if (selectedGroupId && groups.length > 0 && !groups.some((g) => g.id === selectedGroupId)) {
      setSelectedGroupId(null);
      saveLastGroupId(null);
    }
  }, [groups, selectedGroupId]);

  function handleGroupChanged(updated: GroupDetail) {
    qc.setQueryData(["group", updated.id], updated);
    qc.invalidateQueries({ queryKey: ["groups"] });
  }

  // Restoring deliberately does NOT select: whoever tidies up wants to stay in their list
  // — the group simply reappears among the active ones.
  async function handleUnarchiveGroup(groupId: string) {
    try {
      const updated = await api.groups.unarchive(groupId);
      qc.setQueryData(["group", groupId], updated);
      qc.invalidateQueries({ queryKey: ["groups"] });
      notify.success(t("groups.unarchived"));
    } catch {
      notify.error(t("groups.actionFailed"));
    }
  }

  const panelEntry = panel ? chatPanels.get(panel) ?? null : null;
  const panelTitle = panelEntry ? labelOf(panelEntry.label) : "";

  // Mobile stack navigation. Desktop (≥md) ignores all three: it always shows
  // list + chat side by side, so every branch below resolves via `md:` classes.
  // A group is also a "chat screen" in the phone stack — otherwise
  // you tap a group and land back in the list.
  const onChatScreen = !allChats && (drafting || !!doorHold || (mobileView === "chat" && (!!selectedLive || !!selectedGroupId || !!selectedHeadId)));
  // On the phone the list screen keeps the last chat mounted but hidden; a
  // live voice call must float there, not dock into the invisible chat.
  const phone = usePhoneViewport();
  const chatOnScreen = !phone || onChatScreen;
  const selectedTask = selectedLive?.current_task_id
    ? tasks.find((task) => task.id === selectedLive.current_task_id) ?? null
    : null;
  const selectedWorkingOn = selectedTask
    ? { taskId: selectedTask.id, title: selectedTask.title }
    : null;

  // The chat core runs: "New chat" is the chat view itself, in the very frame
  // of /chat (same shell, edge to edge), so nothing moves when the address
  // becomes /chat?id=… after the first message. Until the record has said
  // whether the core runs, the same empty frame stands (no jump either).
  if (drafting && (isLoading || hostLoading || !recordKnown || (coreOffered && draftAgent))) {
    return (
      <AppShell fullHeight mobileHideAppBar skipToComposer bleed>
        <div className="flex flex-1 min-h-0 flex-col">
          <div className="flex-1 min-h-0" data-testid="new-chat-frame">
            {!isLoading && !hostLoading && recordKnown && coreOffered && draftAgent ? (
        <ConversationView
          key={`draft-${draftAgent.id}`}
          chatId={`new-${draftAgent.id}`}
          onBack={leaveDraft}
          onOpenChat={(id) => {
            void qc.invalidateQueries({ queryKey: RECORD_CHATS_QUERY_KEY });
            rememberChat({ kind: "agent", id: draftAgent.id });
            dropRoute(routeHere);
            router.replace(coreViewHref(id), { scroll: false });
          }}
          draft={{
            transport: () => draftTransport({ agentId: draftAgent.id, create: (id) => beginInCore(draftAgent.id, id) }),
            // Who answers is asked only when there is a choice.
            lead: choices.canStart.length > 1 ? (
              <AgentChip
                agent={draftAgent}
                choices={choices}
                newChatsOn={newChatsOn}
                known
                onPick={(id) => { carryDraftText(`new-${draftAgent.id}`, `new-${id}`); setDraftRefusal(null); setDraftAgentId(id); }}
                onOpenOwnChat={(id) => router.replace(chatUrl("agent", id), { scroll: false })}
                onNewGroup={() => setCreateGroupOpen(true)}
              />
            ) : undefined,
          }}
        />
            ) : null}
          </div>
        </div>
      </AppShell>
    );
  }

  return (
    // On the chat screen the chat header replaces the app bar; there is no
    // bottom dock (operator decision 04.12.2026) — the composer is the floor.
    <AppShell fullHeight mobileHideAppBar={onChatScreen} skipToComposer>
      {/* Full-bleed on mobile: AppShell's <main> pads the content column so
          ordinary pages breathe (px-4, 1rem bottom, and a top inset of
          safe-area + 5.5rem against a fixed header that is only safe-area +
          4rem tall). A chat must not — phone width and height are the scarce
          resources, and the composer belongs on the floor at the bottom edge. These negative margins reclaim that padding
          below md (leaving 0.5rem above the header) and nothing above it. */}
      {/* No page ground of its own any more (operator finding 18.08.2026): an
          opaque bgDeep here painted over the app background — including the
          old ambient gradient (removed 24.12.2026: the ground is flat near-black).
          That showed up as a hard, completely black surface around the
          islands that did not match the rest of the app. Without the overpainting the
          islands (bg-surface) lie on exactly the same ground as everywhere else;
          the tone step island-to-ground stays unchanged. */}
      <div
        className={`flex flex-col flex-1 overflow-hidden -mx-4 -mb-4 md:mx-0 md:mb-0 md:mt-0 ${
          // On the chat screen the padding at the top is already gone (AppShell,
          // `mobileChromeless`) — an additional -mt-4 would pull the chat header
          // under the phone's status bar.
          // No "mt-0" in the other branch: Tailwind's preflight sets margin
          // to 0 anyway, the class would be pure decoration. (`md:mt-0` above is
          // needed, though — it cancels `-mt-4` again from md up.)
          onChatScreen ? "" : "-mt-4"
        }`}
      >
        {isError && (
          <div className="text-[var(--color-status-error)] text-xs p-4">{t("backendConnectionFailed")}</div>
        )}
        {/* No page-title row. The app bar already says SESSIONS and the bottom
            tab bar already says SESS, so an icon + "Agent Terminals" + count
            repeated the answer twice and spent a whole row of vertical space
            doing it. The islands claim that space instead. */}

        {/* Split Layout: [sidebar | chat | panel rail | panel] — desktop:
            Codex-style floating islands (padded gap, rounded-xl, 1px border,
            overflow-hidden) via `md:` utilities only; mobile stays exactly
            as before (full-bleed, no gap/border/radius — "don't waste phone
            width"), same components/state, zero mobile-visible change. */}
        <div className="flex flex-col md:flex-row flex-1 min-h-0 overflow-hidden md:p-2 md:gap-2">
          {/* Mobile stack, screen 1: the session list as a real screen you tap
              into — not the dropdown sheet it used to be, which had no content
              area of its own and left the page blank whenever a restored
              selection kept `mobileView` on "list". */}
          {/* Desktop: the shell's left column lists the chats, so this list
              shows there only as "All chats" (?all=1), in place of the chat —
              the one place for head runs, their archive and the group
              archive. ("New chat" is a draft now, not a picker over this
              list — concept P4.) */}
          <div
            className={`${onChatScreen ? "hidden" : "flex"} ${allChats ? "md:flex md:rounded-xl md:border md:border-[var(--color-border)]" : "md:hidden"} flex-col flex-1 min-h-0 overflow-hidden`}
            data-testid="session-list-mobile"
            style={allChats ? { background: C.bgSurface } : undefined}
          >
            {allChats && (
              <h1
                data-testid="all-chats-title"
                className="shrink-0 px-4 pt-4 pb-2 text-base font-semibold"
                style={{ color: C.textPrimary }}
              >
                {olderList ? tCockpit("olderChats") : tCockpit("allChats")}
              </h1>
            )}
            {doorListPending ? (
              // The record has not said yet which kind of list this is: none
              // is shown, never the old one for a moment and then the new one.
              <div className="flex-1 min-h-0" data-testid="chat-list-pending" aria-busy="true" />
            ) : coreOn && !olderList ? (
              // The chat core runs: the list is the chats of the core (the
              // same list as the shell's column and the drawer). What was
              // before lives under "Older chats".
              <div className="flex-1 min-h-0 overflow-y-auto px-2 py-2" data-testid="core-chat-list">
                <ChatList />
              </div>
            ) : (
            <SessionSidebar
              agents={agents}
              tasks={tasks}
              projects={projects}
              selectedId={selectedGroupId || selectedHeadId ? null : selectedLive?.id ?? null}
              onSelect={handleSelect}
              groups={activeGroups}
              selectedGroupId={selectedGroupId}
              onSelectGroup={handleSelectGroup}
              onCreateGroup={() => setCreateGroupOpen(true)}
              archivedGroups={archivedGroups}
              onUnarchiveGroup={handleUnarchiveGroup}
              variant="list"
              hasTranscript={(id) => agentHasTranscript(agents.find((a) => a.id === id))}
              heads={sortedHeadRuns}
              archivedCount={headArchivedCount}
              onSelectHead={(runId) => handleSelectHead(runId)}
              selectedHeadId={selectedHeadId}
            />
            )}
          </div>
          {/* The desktop rail of this page (SessionSidebar "rail") left with
              the new shell: its chats stand in the shell's left column
              (ChatSidebar). */}
          {/* Mobile stack, screen 2 (and the desktop island): the chat itself.
              ChatView paints no background of its own, so this wrapper supplies
              the island tone — on mobile it IS the whole screen, edge to edge,
              and it carries the same tone as the list screen so switching
              between them is not a colour jump. */}
          {/* Chat, rail and panel are one area with no frame (operator
              01.12.2026, Claude desktop reference): the transcript sits
              straight on the dark ground, only the composer keeps a box.
              Inner lines still separate rail and panel. */}
          <div
            ref={islandRef}
            className={`${onChatScreen || panel ? "flex" : "hidden"} ${allChats ? "md:hidden" : "md:flex"} flex-1 min-w-0 min-h-0 overflow-hidden flex-col md:flex-row md:relative`}
            data-testid="chat-island"
          >
          <div
            // Phone: the island tone (same as the list screen). Desktop: no
            // ground of its own — the text sits on the page (01.12.2026).
            className={`${onChatScreen ? "flex" : "hidden"} md:flex flex-1 min-w-0 min-h-0 overflow-hidden flex-col bg-[var(--color-bg-surface)] md:bg-transparent`}
            data-testid="chat-column"
          >
            {drafting ? (
              // "New chat": an empty draft; the chat is made on the first send.
              isLoading || hostLoading || !recordKnown ? null : (
                <ChatView
                  key="draft"
                  agent={draftAgent}
                  hasTranscript
                  voiceOnScreen={chatOnScreen}
                  detailLevel={detailLevel}
                  onDetailLevelChange={setDetailLevel}
                  centerView="chat"
                  onCenterViewChange={() => {}}
                  onBack={backToList}
                  draft={{
                    onSend: sendDraft,
                    chip: (
                      <div className="flex flex-wrap items-center gap-x-1">
                      <AgentChip
                        agent={draftAgent}
                        choices={choices}
                        newChatsOn={newChatsOn}
                        known={recordKnown || !isAdmin}
                        onPick={(id) => { setDraftRefusal(null); setDraftAgentId(id); }}
                        onOpenOwnChat={(id) => router.replace(chatUrl("agent", id), { scroll: false })}
                        onNewGroup={() => setCreateGroupOpen(true)}
                      />
                      {draftRefusal && (
                        <p role="alert" data-testid="draft-refusal" className="basis-full text-sm pt-1" style={{ color: STATUS_TEXT.error }}>
                          {draftRefusal}
                        </p>
                      )}
                      </div>
                    ),
                  }}
                />
              )
            ) : selectedHeadId ? (
              headStillResolving ? (
                <HeadChatPlaceholder key={selectedHeadId} variant="loading" onBack={backToList} />
              ) : headNotFound ? (
                <HeadChatPlaceholder key={selectedHeadId} variant="not_found" onBack={backToList} />
              ) : (
                // Head chat — read-only (ADR-085 Nachtrag 2026-10-04 §4).
                // `key` on the run id, same reasoning as the agent branch
                // below: a different run is a different transcript, never a
                // seamless continuation of the one on screen.
                <ChatView
                  key={selectedHeadId}
                  agent={null}
                  head={selectedHeadRun}
                  hasTranscript
                  detailLevel={detailLevel}
                  onDetailLevelChange={setDetailLevel}
                  centerView="chat"
                  onCenterViewChange={() => {}}
                  onBack={backToList}
                  onOpenPanel={setActivePanel}
                  activePanel={panel}
                  onTogglePanel={setActivePanel}
                  newerHeadRunId={newerHeadRunId}
                  onSelectHeadRun={(runId) => handleSelectHead(runId, true)}
                />
              )
            ) : selectedGroupId && selectedGroup ? (
              // Group room instead of 1:1 chat — same island, different view.
              // `key` on the group id so that a switch rebuilds the stream
              // cleanly (same reasoning as for the agent below).
              <GroupChatView
                key={selectedGroup.id}
                group={selectedGroup}
                onBack={backToList}
                onGroupChanged={handleGroupChanged}
                onOpenResult={() => setActivePanel(panel === GROUP_RESULT_PANEL ? null : GROUP_RESULT_PANEL)}
                activePanel={panel}
                onTogglePanel={setActivePanel}
                onGroupGone={() => {
                  // Clear the selection first, then reload: otherwise the
                  // page renders the room of a deleted group for one frame.
                  setSelectedGroupId(null);
                  setActivePanel(null);
                  qc.invalidateQueries({ queryKey: ["groups"] });
                }}
              />
            ) : doorHold === "wait" ? (
              <ChatDoorNotice testId="door-wait" text={tChatView("loading")} />
            ) : doorHold === "failed" ? (
              <ChatDoorNotice testId="door-failed" text={tChatView("listFailed")} onAgain={() => void refetchDoorList()} />
            ) : isLoading && !selectedLive ? null : (
              // `key` stays on the id, not the object: re-keying on every
              // refetch would remount the chat (and drop its SSE subscription
              // and scroll position) ten times a minute.
              <ChatView
                // A further chat is its own mount: its own events, echoes
                // and scroll — never the agent chat's state carried over.
                key={`${selectedLive?.id ?? "none"}${openChatParam ? `#${openChatParam}` : ""}`}
                agent={selectedLive}
                hasTranscript={agentHasTranscript(selectedLive)}
                voiceOnScreen={chatOnScreen}
                detailLevel={detailLevel}
                onDetailLevelChange={setDetailLevel}
                centerView={centerView}
                onCenterViewChange={setCenterView}
                terminalRemountTick={selectedLive ? restartTick[selectedLive.id] ?? 0 : 0}
                onStatusChange={setChatStatus}
                onBack={backToList}
                workingOn={selectedWorkingOn}
                onOpenPanel={setActivePanel}
                activePanel={panel}
                onTogglePanel={setActivePanel}
                onOpenChat={openFurtherChat}
                onChatMissing={dropMissingChat}
                onJumpDone={dropJumpParams}
              />
            )}
          </div>

          {/* The panel rail to the right of the chat is gone (ADR-099, operator
              01.11.2026): changes and browser are buttons in the chat header
              (`onTogglePanel` above). Groups open their result document via
              their own header button (`onOpenResult`), heads have no panel
              (ADR-085 addendum §4) — neither gets panel buttons. */}

          {/* Panel content — desktop: its own island column; mobile: full-
              screen overlay with its own close button (single markup block,
              no duplicate render — Tailwind `md:` variants do the switch).
              `overflow-hidden` added so DiffPanel/BrowserLiveView content
              clips to the desktop radius instead of squaring off the
              corners; background stays unconditional (the mobile overlay
              needs an opaque backing too), only the border/radius are
              desktop-only (mobile is edge-to-edge, no island chrome). */}
          {/* Overlay mode (desktop, chat + panel do not fit): a veil dims the
              chat — a click on it closes the panel — and ends above the
              composer like the panel itself. */}
          {panel && panelOverlay && (
            <div
              data-testid="side-panel-backdrop"
              aria-hidden="true"
              onClick={() => setActivePanel(null)}
              className="hidden md:block md:absolute md:inset-x-0 md:top-0 md:bottom-(--panel-bottom) md:z-20 cursor-pointer"
              style={{ background: alpha(C.scrim, 0.4), ["--panel-bottom" as string]: `${composerInset}px` }}
            />
          )}
          {panelEntry && (
            <div
              // Mobile: a sheet filling everything below whichever bar is
              // actually up there. On the chat screen that is the
              // chat header (the app bar steps back there, AppShell
              // `mobileChromeless`), otherwise the app bar. With a fixed
              // reference to the app bar a strip would stay free in chat
              // that no longer belongs to any bar.
              //
              // Desktop: inside the shared island a LINE separates
              // instead of a second frame — the outer frame encloses chat
              // and panel together (otherwise four framed boxes would stand
              // side by side, operator finding 22.08.2026).
              //
              // Width (ADR-099): draggable via the handle on the left edge,
              // as a CSS variable that only the md class reads — the phone sheet
              // stays edge-to-edge. If chat (400) and panel (320) do not fit
              // side by side, the panel lays over the chat instead of
              // squeezing it (today below ~1100 px window width).
              data-testid="side-panel"
              data-overlay={panelOverlay || undefined}
              className={`fixed inset-x-0 bottom-0 z-40 flex flex-col overflow-hidden md:inset-auto md:w-(--panel-w) md:shrink-0 ${
                panelOverlay
                  ? "md:absolute md:top-0 md:bottom-(--panel-bottom) md:right-0 md:z-30 md:border-l md:rounded-br-xl md:shadow-[var(--shadow-elevated)]"
                  : "md:relative md:z-auto"
              } ${onChatScreen ? "top-[var(--mobile-chat-topbar-h)]" : "top-[var(--mobile-appbar-h)]"}`}
              style={{
                background: C.bgSurface,
                borderColor: C.border,
                ["--panel-w" as string]: `${panelWidth}px`,
                ["--panel-bottom" as string]: `${composerInset}px`,
              }}
            >
              {/* Overlay: no drag handle — the chat behind cannot get its
                  400 px back by dragging, the handle only promised that. */}
              {!panelOverlay && (
                <PanelResizeHandle
                  width={panelWidth}
                  islandWidth={islandWidth}
                  onResize={setPanelWidthChoice}
                  onCommit={savePanelWidth}
                  onReset={() => {
                    setPanelWidthChoice(null);
                    savePanelWidth(null);
                  }}
                />
              )}
              {/* Title bar with ✕: on the phone always; on the desktop only
                  while the panel lies over the chat — then it covers the
                  chat header, whose button would otherwise be the only way
                  to close it (real-browser finding at 1024 px). */}
              <div
                data-testid="side-panel-bar"
                className={`flex ${panelOverlay ? "" : "md:hidden"} items-center justify-between px-4 py-3 border-b shrink-0`}
                style={{ borderColor: C.border }}
              >
                <span className="text-[14px] font-semibold" style={{ color: C.textPrimary }}>
                  {panelTitle}
                </span>
                <button
                  type="button"
                  onClick={() => setActivePanel(null)}
                  aria-label={t("panels.close")}
                  className="flex items-center justify-center w-10 h-10 rounded-lg cursor-pointer"
                  style={{ color: C.textMuted }}
                >
                  <X size={17} />
                </button>
              </div>
              <div className="flex-1 min-h-0 flex flex-col overflow-hidden">
                {/* The entry draws itself (ADR-107); a crash stays inside
                    this column. Keyed by panel and chat, so a fast chat
                    switch rebuilds the panel instead of reusing the last one. */}
                <BuildingBlockBoundary
                  key={`${panelEntry.id}:${selectedHeadId ?? selectedGroupId ?? selectedLive?.id ?? "none"}`}
                  entryId={panelEntry.id}
                  message={t("panels.crashed")}
                  retryLabel={t("panels.reload")}
                >
                  <PanelBody
                    entry={panelEntry}
                    ctx={{
                      chatKind,
                      agent: selectedLive ? { id: selectedLive.id, name: selectedLive.name, sealed: selectedLive.sealed } : null,
                      group: selectedGroup
                        ? { id: selectedGroup.id, roundsCompleted: selectedGroup.rounds_completed, status: selectedGroup.status }
                        : null,
                      working: chatStatus === "working",
                      compact: panelOverlay,
                    }}
                  />
                </BuildingBlockBoundary>
              </div>
            </div>
          )}
          </div>
        </div>
      </div>

      {/* Create a group. Nothing starts automatically — the fresh group
          is only selected; the operator triggers the first round themselves. */}
      <CreateGroupModal
        open={createGroupOpen}
        onClose={() => setCreateGroupOpen(false)}
        onCreated={(group) => {
          qc.invalidateQueries({ queryKey: ["groups"] });
          qc.setQueryData(["group", group.id], group);
          handleSelectGroup(group.id);
        }}
      />
    </AppShell>
  );
}

/** Calls the entry's `render` inside its own component, so an error thrown
 *  by `render` itself (not only by the element it returns) happens below
 *  the BuildingBlockBoundary and is caught there. */
function PanelBody({ entry, ctx }: { entry: ChatPanelEntry; ctx: ChatPanelContext }) {
  return <>{entry.render(ctx)}</>;
}

// useSearchParams requires a Suspense boundary in the app router (same
// wrapping as /tasks's ?taskId= deep link).
export default function SessionsPage() {
  return (
    <Suspense fallback={null}>
      <SessionsPageContent />
    </Suspense>
  );
}
