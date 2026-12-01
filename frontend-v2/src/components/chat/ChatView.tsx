"use client";

/**
 * ChatView — Task B6 (revised). Composes the chat timeline over an agent's
 * Claude Code transcript: header (state dot + name, "ended" word, Chat/Terminal
 * center-view toggle, the changes/browser panel buttons and a ⋯ menu with the
 * detail level — ADR-099), a scroll-locked event list, the
 * approval card (only while a permission prompt is open), the truthful
 * status line, and the composer.
 *
 * Terminal used to be a side panel; it's now a CENTER-VIEW
 * toggle in the header — selecting it swaps the
 * whole body (timeline+composer) for `TerminalPanel` full-size instead of
 * splitting the screen. No-transcript agents (Hermes/Jarvis, or a runtime
 * 404 despite `hasTranscript` saying otherwise) force terminal mode: there's
 * no chat to show, so the "Chat" segment is disabled rather than presenting
 * a dead-end empty-state screen.
 *
 * Owns no panel state: the page holds which side panel is open and hands it
 * in (`activePanel`, `onTogglePanel`); the header only shows the buttons.
 */
import { Fragment, useCallback, useEffect, useLayoutEffect, useMemo, useRef, useState } from "react";
import { useLocale, useTranslations } from "next-intl";
import { useSearchParams } from "next/navigation";
import { Check, ChevronDown, MessagesSquare, MoreHorizontal, Users } from "lucide-react";
import { C, alpha } from "@/lib/colors";
import { api } from "@/lib/api";
import { notify } from "@/lib/notify";
import { findRecordMessage, JUMP_FLASH_MS, jumpOf } from "./messageJump";
import { useChatStream } from "@/hooks/useChatStream";
import { useHeadTranscript, useHeadTranscriptMeta } from "@/hooks/useHeadTranscript";
import {
  isAgentStartingError,
  isInstallBlockedError,
  isNoTranscriptError,
  resolveSessionAliveness,
} from "@/lib/chatTypes";
import type { ChatTaskStub, StateEvent, TimelineChatEvent } from "@/lib/chatTypes";
import { isHeadDone, type HeadRun } from "@/lib/heads";
import { HeadChatHeader } from "@/components/heads/HeadChatHeader";
import { HeadChatFooter } from "@/components/heads/HeadChatFooter";
import { HeadRunRecordCard } from "@/components/heads/HeadRunRecordCard";
import { HeadNoTranscriptFallback } from "@/components/heads/HeadNoTranscriptFallback";
import { HelperLine } from "./HelperLine";
import { helperReports, isHelperSpawn } from "./helpers";
import { NotificationRow } from "./NotificationRow";
import { WorkingOnRow, type WorkingOn } from "./WorkingOnRow";
import { matchRuns } from "./agentRuns";
import type { TimelineItem } from "./buildTimelineItems";
import { ChatMessage } from "./ChatMessage";
import { StreamingAnswer } from "./StreamingAnswer";
import { TodoPanel } from "./TodoPanel";
import { ToolRow } from "./ToolRow";
import { ThinkingRow } from "./ThinkingRow";
import { LiveThinkingRow } from "./LiveThinkingRow";
import { SubagentGroup } from "./SubagentGroup";
import { ToolGroup } from "./ToolGroup";
import { ToolOutputContext, createToolOutputStore, type ToolOutputStore } from "./toolOutputStore";
import { ChatMediaContext } from "./chatMedia";
import { ChatResendContext, useResendableErrorUuid, type ChatResend } from "./chatResend";
import { ChatQuoteContext } from "./chatQuote";
import { CommandRow } from "./CommandRow";
import { ApprovalCard } from "./ApprovalCard";
import { filterByDetailLevel } from "./detailLevelFilter";
import { ChatChangesInline } from "./ChatChangesInline";
import { ElicitationCard } from "./ElicitationCard";
import { ModeChip } from "./ModeChip";
import { StatusLine } from "./StatusLine";
import { Composer } from "./Composer";
import { useIsAdmin } from "@/hooks/useIsAdmin";
import { AdminOnlyNotice } from "@/components/shared/AdminOnlyNotice";
import { TerminalPanel, type AgentWithState } from "./TerminalPanel";
import { ChatOptionsSheet } from "./ChatOptionsSheet";
import { SendCard } from "./SendCard";
import { DirectorySheet } from "./DirectorySheet";
import { reachableCount } from "@/lib/comms";
import { ChatHeaderSubline, isTurnRunning } from "./ChatHeaderSubline";
import { chatModelId, useChatBox } from "./chatBox";
import { DrawerButton } from "@/components/layout/ChatDrawer";
import { setOpenChat } from "@/components/layout/useChatList";
import { furtherChatLabel, newChatIdOf, sendToChat, useRecordChat } from "./useRecordChat";
import { takeHandedMessages } from "@/lib/chatList";
import { useCommsDirectory } from "@/hooks/useCommsDirectory";
import { VoiceLiveDock } from "@/components/voice/live/VoiceLive";
import { useVoiceLiveActive } from "@/components/voice/live/voiceLiveActivity";
import { CENTER_VIEWS, DETAIL_LEVELS, type CenterView, type DetailLevel } from "./chatOptions";
import { HeaderPanelButtons, type PanelKind } from "./PanelButtons";
import { RunningToolContext, toolKey } from "./runningTool";
import { PopoverPortal, anchoredBoxStyle, useAnchoredPosition } from "@/lib/anchoredPopover";
import { useChatTasks } from "@/hooks/useChatTasks";
import { headerAliveness, observedStub, statusLineState } from "./taskSteps/observedState";
import { useTaskSteps, type TaskStepsSpec } from "@/hooks/useTaskSteps";
import { TaskStepsAgentContext } from "@/hooks/useTaskStepDetail";
import { ScrollAnchorContext, type ScrollAnchor } from "./useScrollAnchor";
import { mergeTimeline, type MergeResult, type MergeTask } from "./taskSteps/mergeTimeline";
import { rowMs } from "./taskSteps/buildTaskUnits";
import { SessionDivider, TaskCard, TaskSegment } from "./taskSteps/TaskSection";
import { TaskStepsRetryContext } from "./taskSteps/TaskUnits";

// Re-exported from their own module so ChatOptionsSheet can use them without
// importing ChatView back (see chatOptions.ts). Importers are unaffected.
export { CENTER_VIEWS, DETAIL_LEVELS };
export type { CenterView, DetailLevel };

// buildTimelineItems lebt jetzt in seinem eigenen Modul (Test-Naht: ein Test
// kann die echte Funktion via Modul-Spy zaehlen, waehrend ChatView rendert —
// PR #595 Nacharbeit). Re-export, damit Importeure unverändert bleiben.
export { buildTimelineItems, ACTIVITY_GROUP_MIN_SIZE } from "./buildTimelineItems";
export type { TimelineItem } from "./buildTimelineItems";

// Distance (px) from the bottom of the scroll container within which the
// view still counts as "at the bottom" — classic chat scroll-lock.
const SCROLL_LOCK_THRESHOLD_PX = 48;

/** The chat list's "open chat" while a draft is open — matches no row. */
const DRAFT_OPEN_CHAT = "draft";

/**
 * Wie lange eine Scroll-Geste nachwirkt (ms).
 *
 * Grosszuegig, weil iOS nach dem Loslassen bis zu rund zwei Sekunden
 * weiterscrollt, ohne dass ein weiteres Geraete-Ereignis kommt; jeder Scroll
 * innerhalb des Fensters verlaengert es. Entscheidend ist nicht die Laenge,
 * sondern DASS die Bewaffnung ueberhaupt verfaellt: vorher galt sie unbegrenzt
 * weiter, und ein spaetes Bild-/Schrift-Reflow erbte sie.
 */
const GESTURE_TTL_MS = 2500;

/**
 * Trefferflaeche der beiden runden Handy-Knoepfe in der Kopfzeile.
 *
 * `min-*-touch` sind die 44px-Utilities aus globals.css (DESIGN.md
 * „Mobile-Disziplin: Touch-Targets >= 44px", WCAG 2.5.5). Der SICHTBARE Kreis
 * bleibt 36px und liegt als Kind mittig darin — die zusaetzlichen 8px sind
 * unsichtbar und trotzdem antippbar.
 *
 * `-m-1` (je 4px) ist der Grund, warum der Kopf davon nicht hoeher wird: das
 * negative Aussenmass zieht den 44px-Knopf auf ein Aussenmass von 36px zurueck,
 * die Trefferflaeche ragt in die Polsterung der Kopfzeile hinein statt sie
 * aufzublaehen. Der Kopf bleibt damit bei
 * safe + 16px + 36px + 6px + 1px Linie = safe + 3.6875rem — genau der Wert von
 * `--mobile-chat-topbar-h`, an dem die Handy-Blaetter (Optionen, Kontext) ihre
 * Oberkante ausrichten. Waechst der Kopf, bleibt unter dem Blatt ein Streifen
 * Gespraech stehen. Horizontal gilt dasselbe: der Kreis sitzt exakt dort, wo
 * er vorher sass, die Flaeche reicht nur bis an den Bildschirmrand.
 */
const TOUCH_TARGET = "min-w-touch min-h-touch -m-1";

/**
 * Breiten der Handy-Kopfzeile in px, alle im Browser nachgemessen
 * (Chromium, 390x844, echte JetBrains Mono) — nicht geschaetzt.
 *
 * `control` ist das AUSSENMASS eines runden Knopfes: 44px Trefferflaeche
 * minus `-m-1` auf beiden Seiten (siehe `TOUCH_TARGET`).
 */
export const MOBILE_HEADER_METRICS = {
  headerPaddingLeft: 4, // pl-1
  headerPaddingRight: 8, // pr-2
  control: 36, // Zurueck, Mikrofon, "…"
  gap: 8, // gap-2
  badgeEnded: 56, // "beendet" (das laengere der beiden Woerter)
} as const;

export type HeaderBadge = "none" | "dot" | "live" | "ended";

/**
 * Wie viel Platz die Kopfzeile links und rechts fuer ihre Knoepfe braucht.
 *
 * Vorher stand dort pauschal `px-14` (56px je Seite). Das war zu wenig: die
 * rechte Gruppe belegt mit dem Abzeichen "beendet" 152px, und der Titel lief
 * ihr entgegen — im Browser nachgemessen ragte die Aufgaben-Zeile 50px hinein.
 * Das Abzeichen hat `relative z-10` samt deckendem Hintergrund und malte damit
 * ueber den Namen.
 *
 * BEWUSSTER TAUSCH: die Reservierung ist ASYMMETRISCH, der Name sitzt also
 * mittig im FREIEN Platz und nicht exakt in der Bildmitte. Symmetrisch
 * (2x152px) blieben auf einem 390px-Telefon 86px fuer den Namen uebrig — dann
 * waere "mc-sessions-explore" auf ein paar Zeichen zusammengeschnitten. Den
 * Namen ganz lesen zu koennen wiegt schwerer als optisch exakte Mitte; wer die
 * exakte Mitte will, muss dem Kopf Ballast nehmen (das Abzeichen ist mit bis
 * zu 56px der breiteste Posten).
 */
export function headerSideReservation(opts: {
  hasBack: boolean;
  badge: HeaderBadge;
}): { left: number; right: number } {
  const M = MOBILE_HEADER_METRICS;
  // ADR-099: "live" und "wartet" sind Punkte VOR dem Namen (sie stehen im
  // Titel-Block, kosten rechts nichts). Rechts bleibt nur das Wort "beendet" —
  // eine Warnung bleibt ein Wort.
  const badgeWidth = opts.badge === "ended" ? M.badgeEnded : 0;
  return {
    left: M.headerPaddingLeft + (opts.hasBack ? M.control : 0),
    // Mikrofon + "…" stehen immer, "beendet" nur manchmal.
    right:
      M.headerPaddingRight +
      M.control +
      M.gap +
      M.control +
      (badgeWidth > 0 ? M.gap + badgeWidth : 0),
  };
}

/** Timeline items mounted in the first commit — roughly a screenful, so the
 *  operator sees the end of the conversation immediately. */
export const INITIAL_RENDER_WINDOW = 30;

/** At most this long an omp chat waits for its task rows before it shows
 *  what it has (spec A S6). */
export const TASK_LOAD_GATE_MS = 1500;
/** How long a freshly opened chat may say "Loading…" before its first state
 *  frame (round-4 t1 NICE-2: 0.23–0.38 s of ocker "check the terminal" on
 *  every open). Past it, no state is a real unknown again. */
export const FIRST_STATE_GRACE_MS = 4000;

const EMPTY_ROWS: never[] = [];

/** The same array object while its elements are the same objects — so a
 *  memo that depends on it reruns only when one of them really changed. */
function useStableArray<T>(next: T[]): T[] {
  const ref = useRef<T[]>(next);
  const prev = ref.current;
  if (prev !== next && (prev.length !== next.length || prev.some((x, i) => x !== next[i]))) {
    ref.current = next;
  }
  return ref.current;
}

/**
 * The uuids of assistant messages whose model differs from the previous
 * assistant message's — the only turns where naming the model tells the
 * reader something. Stamping every turn with the same name is noise; a switch
 * mid-session (this fleet runs several models) is a fact worth seeing.
 */
export function modelBadgeUuids(events: TimelineChatEvent[]): Set<string> {
  const out = new Set<string>();
  let previous: string | null = null;
  for (const ev of events) {
    if (ev.kind !== "message" || ev.role !== "assistant" || !ev.model) continue;
    if (ev.model !== previous) out.add(ev.uuid);
    previous = ev.model;
  }
  return out;
}

/** Loading placeholder shaped like what is about to arrive (a couple of
 *  paragraphs and a tool row), rather than a spinner parked mid-content. The
 *  pulse is reduced-motion aware via globals.css. */
function TimelineSkeleton() {
  const t = useTranslations("sessions");
  const rows = [
    ["88%", "96%", "62%"],
    ["44%"],
    ["92%", "78%"],
  ];
  return (
    <div className="flex flex-col gap-5 px-4 md:px-5 pt-3 animate-pulse" data-testid="timeline-skeleton" aria-hidden="true">
      {rows.map((widths, block) => (
        <div key={block} className="flex flex-col gap-2">
          {widths.map((w, line) => (
            <div
              key={line}
              className="h-3 rounded-sm"
              style={{ width: w, background: C.bgElevated }}
            />
          ))}
        </div>
      ))}
      <span className="sr-only">{t("transcriptLoading")}</span>
    </div>
  );
}

/**
 * Welches Ereignis „von aussen" gerade lebt: das juengste mit bekannter
 * Herkunft, und nur solange der Agent arbeitet. Nur dessen Motiv bewegt sich
 * (EventCard/Motif) — ein Verlauf voller kreisender Ringe waere Laerm, ein
 * einzelnes sagt „daran ist er gerade dran". Sobald der Agent still steht,
 * steht auch das Motiv.
 */
export function liveEventUuid(events: TimelineChatEvent[], status: StateEvent["status"] | null): string | null {
  if (status !== "working") return null;
  for (let i = events.length - 1; i >= 0; i--) {
    const ev = events[i];
    if (ev.kind !== "message") continue; // Werkzeuge/Denken = der Agent arbeitet daran
    // Die erste Nachricht von hinten entscheidet: ist es eine Ereignis-Karte,
    // arbeitet der Agent gerade an ihr. Alles andere (Antwort, Operator-Text)
    // heisst: das Ereignis ist beantwortet — es darf nicht mehr pulsieren.
    // omp schreibt die Aufgaben-Nachricht erst am Zug-Ende ins Transcript;
    // ohne diese Regel pulsierte waehrend des Zugs die VORIGE Aufgabe (04.09.).
    return ev.role === "teammate" && ev.source ? ev.uuid : null;
  }
  return null;
}

function renderTimelineEvent(
  ev: TimelineChatEvent,
  detailLevel: DetailLevel,
  showModel = false,
  live = false,
  flash = false,
) {
  switch (ev.kind) {
    case "notification":
      return <NotificationRow key={ev.uuid} ev={ev} />;
    case "message":
      // `data-msg-uuid`: the search palette's jump finds the row by it
      // (messageJump.ts); `data-jump-flash` marks it for a moment.
      return (
        <div key={ev.uuid} data-msg-uuid={ev.uuid} data-jump-flash={flash ? "true" : undefined} className="chat-jump-target">
          <ChatMessage ev={ev} showModel={showModel} live={live} />
        </div>
      );
    case "tool":
      // toolUseId ?? uuid: parallel tool calls in one assistant turn share
      // the turn's uuid but carry distinct toolUseIds (useChatStream.ts).
      return <ToolRow key={ev.toolUseId ?? ev.uuid} ev={ev} detailLevel={detailLevel} />;
    case "thinking":
      return <ThinkingRow key={ev.uuid} ev={ev} detailLevel={detailLevel} />;
    case "command":
      return <CommandRow key={ev.uuid} ev={ev} detailLevel={detailLevel} />;
    default:
      return null;
  }
}

interface ChatViewProps {
  agent: AgentWithState | null;
  /** Heads in Chats (heads-sichtbar PR 2, bauplan §3.2) — read-only ONLY
   *  branch: `agent` stays `null` whenever this is set. Switches the whole
   *  body over to `useHeadTranscript`, drops the composer/StatusLine/
   *  Terminal toggle/live-ended badge, and swaps the header for
   *  `HeadChatHeader`. Every other prop below is simply ignored while a
   *  head is shown (ChatView's agent-era contract stays exactly as it
   *  was — nothing here narrows or changes it for an agent). */
  head?: HeadRun | null;
  /** Sidebar-derived, mirrors the backend's fail-closed transcript gate
   *  (resolve_transcript_dir). `false` skips the history/SSE fetch outright
   *  and forces terminal mode — there's nothing to chat with. */
  hasTranscript: boolean;
  /** The chat is actually on screen (default). The sessions page keeps the
   *  last chat mounted but hidden behind the list on the phone — then a live
   *  voice call must not dock into it (nobody could see or hang up), it
   *  floats instead (live finding 13.10.2026). */
  voiceOnScreen?: boolean;
  detailLevel: DetailLevel;
  onDetailLevelChange: (level: DetailLevel) => void;
  centerView: CenterView;
  onCenterViewChange: (view: CenterView) => void;
  /** Bumped by the parent page's `useTerminalRemountSignal` (backend-driven
   *  runtime switch) to force-remount just the embedded TerminalPanel. */
  terminalRemountTick?: number;
  /** Fires whenever the chat stream's `state.status` changes (including to
   *  `null` while there's no stream yet). Lets the parent page derive a
   *  plain boolean like DiffPanel's `refreshHot` (status === "working")
   *  without duplicating `useChatStream`'s SSE connection just to read one
   *  field — ChatView already owns the one subscription for this agent. */
  onStatusChange?: (status: StateEvent["status"] | null) => void;
  /** Mobile stack navigation: present = show the back chevron that returns to
   *  the session list. Omitted on desktop, where the list is always visible
   *  beside the chat and a back affordance would be a lie. */
  onBack?: () => void;
  /** The task this agent is bound to right now. Shown as ONE quiet row at
   *  the top of the chat ("Working on <title> → View", `WorkingOnRow`) that
   *  links to the task's own view — the task's session never runs inside
   *  the chat (the chat shows the chat daemon's session only). It replaces
   *  the old task line under the agent name: the same fact twice would
   *  break K3. */
  workingOn?: WorkingOn | null;
  /** Lets the mobile options sheet open the side panels. Omitted = no Panels
   *  section in the sheet. */
  onOpenPanel?: (panel: PanelKind) => void;
  /** The side panel open next to the chat (desktop header buttons, ADR-099). */
  activePanel?: PanelKind | null;
  /** Present = the desktop header shows the changes / browser buttons; the
   *  page passes it only where a panel column exists (agent chats). */
  onTogglePanel?: (panel: PanelKind | null) => void;
  /** The run that superseded `head`'s own `needs_you` question (a later run
   *  on the same task, `lib/heads.ts::newerHeadRunIdFor`) — when set,
   *  `HeadChatFooter` shows a link to it instead of the answer field
   *  (review finding on PR #756 round 4: an answered `needs_you` kept
   *  offering "Answer & continue" forever). `null`/omitted for every run
   *  that is not a superseded `needs_you`. */
  newerHeadRunId?: string | null;
  /** Navigates to another head run — used by the "open the newer run" link
   *  above. Omitted alongside `newerHeadRunId` on any caller that never
   *  supplies either. */
  onSelectHeadRun?: (runId: string) => void;
  /** Opens a further chat of this agent by its record id — called when a
   *  `/new` came back as a new chat (201 `{"newChat": …}`, chats slice S2).
   *  The sessions page passes it; without it the new chat waits in the list. */
  onOpenChat?: (chatId: string) => void;
  /** `?chat=` names a chat the record does not have (archived, deleted, not
   *  visible): the agent's own chat shows, and the page drops `&chat=` so
   *  the URL never names a chat the screen does not show. */
  onChatMissing?: () => void;
  /** The URL's message jump (`&msg=…`, messageJump.ts) is done — jumped,
   *  or said why not: the page drops the one-shot parameters. */
  onJumpDone?: () => void;
  /** "New chat" draft (concept P4): an empty chat that does not exist yet.
   *  `agent` is the chip's agent (null while nobody alive can be offered).
   *  No history, no stream, no task rows; the header says "New chat" and
   *  the chip sits above the composer. The first send goes to `onSend`,
   *  which makes the chat and moves the page on to it; a rejection hands
   *  the text back to the composer. */
  draft?: { chip: React.ReactNode; onSend: (text: string) => Promise<void> } | null;
}

export function ChatView({
  agent,
  head = null,
  hasTranscript,
  voiceOnScreen = true,
  detailLevel,
  onDetailLevelChange,
  centerView,
  onCenterViewChange,
  terminalRemountTick = 0,
  onStatusChange,
  onBack,
  workingOn = null,
  onOpenPanel,
  activePanel = null,
  onTogglePanel,
  newerHeadRunId = null,
  onSelectHeadRun,
  onOpenChat,
  onChatMissing,
  onJumpDone,
  draft = null,
}: ChatViewProps) {
  const t = useTranslations("sessions");
  const tCockpit = useTranslations("cockpit");
  const tComms = useTranslations("comms");
  const locale = useLocale();
  /** Typing into a live session (text, keys, approvals, effort) is admin-only
   *  on the backend — non-admins read the transcript without a composer. */
  const isAdmin = useIsAdmin();
  const searchParams = useSearchParams();
  const scrollRef = useRef<HTMLDivElement>(null);
  const timelineRef = useRef<HTMLDivElement>(null);
  const [stickToBottom, setStickToBottom] = useState(true);
  /* Mirrors `stickToBottom`, set synchronously wherever it changes (spec A
     M3): the ResizeObserver below reads THIS, not the value captured when it
     was created — otherwise an observer made while following pinned once
     more after an anchored expand had already ended following. */
  const stickRef = useRef(true);
  const setStick = useCallback((value: boolean) => {
    stickRef.current = value;
    setStickToBottom(value);
  }, []);
  const [optionsOpen, setOptionsOpen] = useState(false);
  // ADR-100 §4: "N reachable" in the header opens the directory sheet.
  const [directoryOpen, setDirectoryOpen] = useState(false);
  const directory = useCommsDirectory(!!agent && !head);
  /** Text eines zurueckgeholten Steers, der noch einmal bearbeitet werden soll. */
  const [composerPrefill, setComposerPrefill] = useState<{ text: string; at: number } | null>(null);
  /** A reply quoted from the transcript (chatQuote.ts) — appended, never sent. */
  const [composerQuote, setComposerQuote] = useState<{ text: string; at: number } | null>(null);
  /** Desktop ⋯ menu (detail level, ADR-099 E1). Rendered through a portal
   *  so the chat column's `overflow-hidden` cannot clip it. */
  const [detailOpen, setDetailOpen] = useState(false);
  const detailBoxRef = useRef<HTMLDivElement | null>(null);
  const detailMenuRef = useRef<HTMLDivElement | null>(null);
  const detailMenuStyle = useAnchoredPosition(detailOpen, detailBoxRef, detailMenuRef, {
    side: "bottom",
    align: "end",
    offset: 4,
  });
  // Chunked first paint: a full Boss transcript is ~200 events of ReactMarkdown,
  // and rendering all of it in one commit blocked the main thread long enough
  // that the page stopped answering (measured: repeated >5s stalls, 741ms LCP
  // render delay). The operator reads the END of the conversation first, so the
  // last screenful is mounted immediately and the rest follows in the next
  // frame. No virtualization library — the list is bounded at MAX_CHAT_EVENTS
  // and this costs one boolean.
  const [renderAll, setRenderAll] = useState(false);

  // A further chat of this agent (chats slice S2): `?chat=<record id>`. It
  // reads the chat record and sends with `chatId`. While the record is off
  // (404) — or without `?chat=` — this is the agent's own chat, unchanged.
  // Only for the agent the URL names: a pick in the list on the desktop
  // changes the agent without touching the URL.
  const chatParam =
    !head && !draft && agent && searchParams?.get("agent") === agent.id ? searchParams.get("chat") || null : null;
  // A search hit to jump to (`&msg=…`), only for the agent the URL names.
  const urlNamesAgent = !head && !draft && !!agent && searchParams?.get("agent") === agent.id;
  const jump = urlNamesAgent ? jumpOf(searchParams) : null;
  const jumpKey = jump ? `${jump.eventId}|${jump.chatId ?? ""}|${jump.sessionId ?? ""}` : null;
  // The hit lies before what the chat shows (an earlier session, or older
  // than the loaded page): that part of the chat is read from the record,
  // read only, until "Back to the latest".
  const [earlier, setEarlier] = useState<{ chatId: string; sessionId: string; around: string } | null>(null);
  const earlierStream = useRecordChat(earlier?.chatId ?? null, false, {
    sessionId: earlier?.sessionId ?? null,
    around: earlier?.around ?? null,
  });
  // The chat's own record read stays the last call of the hook (tests pin it).
  const recordStream = useRecordChat(chatParam);
  const furtherChat = chatParam != null && !recordStream.disabled && !recordStream.missing;
  const chatMissing = chatParam != null && recordStream.missing;
  useEffect(() => {
    if (chatMissing) onChatMissing?.();
  }, [chatMissing, onChatMissing]);
  const streamEnabled = hasTranscript && !!agent && !head && !furtherChat && !draft;
  // The chat list marks this chat's own row while it is open.
  useEffect(() => {
    if (!furtherChat || !chatParam) return;
    setOpenChat(chatParam);
    return () => setOpenChat(null);
  }, [furtherChat, chatParam]);
  // A draft is no row yet: no row of the list is marked while it is open.
  const isDraft = !!draft;
  useEffect(() => {
    if (!isDraft) return;
    setOpenChat(DRAFT_OPEN_CHAT);
    return () => setOpenChat(null);
  }, [isDraft]);
  // Its name in the header: the same words as its row ("Cody · chat 2").
  const furtherTitle = useMemo(
    () =>
      furtherChat && agent && chatParam
        ? furtherChatLabel(recordStream.recordChats, agent, chatParam, (name, n) => tCockpit("furtherChat", { name, n }))
        : null,
    [furtherChat, agent, chatParam, recordStream.recordChats, tCockpit],
  );
  // Klick daneben oder Escape schliesst das ⋯-Menue. Ohne das bliebe es
  // offen stehen, waehrend man laengst woanders arbeitet — dasselbe Muster
  // wie beim Modell-Waehler im Composer.
  useEffect(() => {
    if (!detailOpen) return;
    function onPointerDown(e: PointerEvent) {
      const target = e.target as Node;
      if (!detailBoxRef.current?.contains(target) && !detailMenuRef.current?.contains(target)) setDetailOpen(false);
    }
    function onKeyDown(e: KeyboardEvent) {
      if (e.key === "Escape") setDetailOpen(false);
    }
    document.addEventListener("pointerdown", onPointerDown);
    document.addEventListener("keydown", onKeyDown);
    return () => {
      document.removeEventListener("pointerdown", onPointerDown);
      document.removeEventListener("keydown", onKeyDown);
    };
  }, [detailOpen]);

  // Both hooks run unconditionally (rules of hooks) regardless of which one
  // actually feeds `stream` below — `useChatStream(null, false)` and
  // `useHeadTranscript(null, …)` are each other's safe no-op, so switching
  // between an agent and a head never leaves a disabled hook holding a
  // stale subscription open.
  const agentStream = useChatStream(head ? null : agent?.id ?? null, streamEnabled);
  const headStream = useHeadTranscript(head?.run_id ?? null, head?.state ?? null);
  // A draft has no history yet: the record hook without a chat id is an
  // empty, quiet stream that still carries the echo of the first send.
  const stream = head ? headStream : earlier ? earlierStream : furtherChat || draft ? recordStream : agentStream;
  const voiceCallActive = useVoiceLiveActive(head ? null : agent?.id);
  const headMeta = useHeadTranscriptMeta(head?.run_id ?? null);

  /* Live tool output reaches the rows through a store, not a context value:
     only the row whose tool streams re-renders per snapshot (see
     toolOutputStore.ts). Layout effect, so the snapshot and the scroll pin
     below land in the same frame. */
  const toolOutputStoreRef = useRef<ToolOutputStore | null>(null);
  if (toolOutputStoreRef.current === null) toolOutputStoreRef.current = createToolOutputStore();
  const toolOutputStore = toolOutputStoreRef.current;
  useLayoutEffect(() => {
    toolOutputStore.set(stream.toolOutputs);
  }, [toolOutputStore, stream.toolOutputs]);

  const streamStatus = stream.state?.status ?? null;
  useEffect(() => {
    onStatusChange?.(streamStatus);
  }, [streamStatus, onStatusChange]);

  // Belt and braces: even if the sidebar thought this agent had a
  // transcript, a runtime 404 from the history fetch forces terminal mode
  // the same way a known-no-transcript agent (Hermes/Jarvis) does — no
  // separate dead-end empty-state screen, the toggle just can't reach "chat".
  const canChat = furtherChat || !!draft || (hasTranscript && !isNoTranscriptError(stream.error));
  // Ein ACP-Agent (`headless_chat`) hat keinen zweiten Kopf: die TUI in
  // tmux-Fenster 0 faehrt nichts, was der Operator hier tippt. Der Umschalter
  // entfaellt darum — und mit ihm der gespeicherte `centerView`, der sonst
  // einen Agenten stumm im toten Terminal parken wuerde (ein „terminal" aus
  // einer frueheren Sitzung ueberlebt in localStorage).
  //
  // Der Tiefenlink bleibt: `?view=terminal` ist die bewusste Ausnahme, mit der
  // Betrieb/Health die Konsole weiterhin erreicht (Spec
  // docs/specs/chat-over-acp.md, Nicht-Ziele).
  const headlessChat = !!agent?.headless_chat;
  const terminalDeepLink = searchParams?.get("view") === "terminal";
  // A head never has a terminal (ADR-085 Nachtrag 2026-10-04 §4: files only,
  // no tmux) — forced to "chat" ahead of every other rule below, including
  // `!canChat`, which otherwise exists precisely to FALL BACK to terminal.
  const effectiveView: CenterView = head || draft
    ? "chat"
    : !canChat
      ? "terminal"
      : headlessChat
        ? (terminalDeepLink ? "terminal" : "chat")
        : centerView;

  /* useMemo mit Grund: ein preview-Tick (alle 0.3 s ein replace-me-Event)
     erzeugt ein neues `stream`-Objekt, veraendert aber `events` nicht. Ohne
     Memo liefen filter + buildTimelineItems über den ganzen Verlauf bei JEDEM
     Tick — bei einem grossen Transkript blockte das den Main-Thread so lange,
     dass die Ansicht sprang (Mark: "der chat bewegt sich die ganze zeit").
     `visibleEvents`-Identitaet kommt aus dem Reducer (bei preview unveraendert),
     deshalb ist hier events die Abhaengigkeit, nicht das stream-Objekt. */
  const visibleEvents = useMemo(
    () => filterByDetailLevel(stream.events, detailLevel),
    [stream.events, detailLevel],
  );

  // ── Tasks in the chat (spec A, variant A) ──────────────────────────────
  // An omp agent over ACP runs a task in a session of its own (#898). Its
  // steps stand in THIS chat at their time — as sections, or as a card once
  // finished. Read-only endpoints (`/chat/tasks`, `/chat/tasks/{id}/steps`),
  // never through useChatStream. Client pre-gate (N6): only an agent whose
  // tasks run in sessions of their own asks (`tasks_in_own_session`, the
  // backend's adapter rule — never a harness name here, PRINCIPLES §3.4);
  // every other agent renders at once, exactly as before.
  const agentId = agent?.id ?? null;
  // A further chat holds no tasks — they run beside the agent's own chat.
  const taskGateOn = !head && !!agent && agent.tasks_in_own_session === true && streamEnabled && !earlier;
  const chatOnScreen = effectiveView === "chat" && voiceOnScreen;
  // A chat-state flip asks for the stubs at once (inside the hook): a task
  // delivered to an idle agent must not wait for the 60 s idle poll.
  const chatTasks = useChatTasks(agentId, taskGateOn && chatOnScreen, stream.state?.status ?? null);
  const tasksApply = taskGateOn && chatTasks.data?.applies === true;
  const currentStubs: ChatTaskStub[] = useMemo(
    () => (tasksApply && chatTasks.data?.applies ? chatTasks.data.tasks : []),
    [tasksApply, chatTasks.data],
  );

  // What this mount has seen (M4): a task's shape is decided once — finished
  // when first seen = a card, live = a section — and never changes while the
  // view is open; a stub that vanishes keeps its content and says so.
  type Shape = { kind: "card" | "segments"; frozenAtMs: number | null };
  type TaskMemory = {
    agentId: string | null;
    shapes: ReadonlyMap<string, Shape>;
    stubs: ReadonlyMap<string, ChatTaskStub>;
    wasLive: ReadonlySet<string>;
  };
  const [memory, setMemory] = useState<TaskMemory>(() => ({
    agentId, shapes: new Map(), stubs: new Map(), wasLive: new Set(),
  }));
  const mem: TaskMemory =
    memory.agentId === agentId ? memory : { agentId, shapes: new Map(), stubs: new Map(), wasLive: new Set() };
  const defaultShape = (stub: ChatTaskStub): Shape =>
    stub.live ? { kind: "segments", frozenAtMs: null } : { kind: "card", frozenAtMs: rowMs(stub.endedAt) ?? Date.now() };
  useEffect(() => {
    if (!tasksApply) return;
    setMemory((prev) => {
      const base = prev.agentId === agentId ? prev : { agentId, shapes: new Map(), stubs: new Map(), wasLive: new Set<string>() };
      let shapes = base.shapes;
      let wasLive = base.wasLive;
      const stubs = new Map(base.stubs);
      for (const stub of currentStubs) {
        if (!shapes.has(stub.taskId)) shapes = new Map(shapes).set(stub.taskId, defaultShape(stub));
        if (stub.live && !wasLive.has(stub.taskId)) wasLive = new Set(wasLive).add(stub.taskId);
        stubs.set(stub.taskId, stub);
      }
      return { agentId, shapes, stubs, wasLive };
    });
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [tasksApply, currentStubs, agentId]);

  // The chat's loaded window (D8): finished tasks older than what the chat
  // shows stay out; live ones always count.
  const oldestEventTs = stream.events.length > 0 ? rowMs(stream.events[0].ts) : null;
  const windowStart = stream.hasMore ? oldestEventTs : rowMs(stream.session?.startedAt ?? null);
  const [openCards, setOpenCards] = useState<ReadonlySet<string>>(() => new Set());
  const toggleCard = useCallback((taskId: string) => {
    setOpenCards((prev) => {
      const next = new Set(prev);
      if (next.has(taskId)) next.delete(taskId);
      else next.add(taskId);
      return next;
    });
  }, []);

  const taskEntries = useMemo(() => {
    if (!tasksApply) return [];
    const current = new Map(currentStubs.map((s) => [s.taskId, s]));
    const list: { stub: ChatTaskStub; shape: Shape; detached: boolean; wasLive: boolean }[] = [];
    for (const stub of currentStubs) {
      const shape = mem.shapes.get(stub.taskId) ?? defaultShape(stub);
      if (!stub.live && shape.kind === "card") {
        const start = rowMs(stub.startKey);
        if (windowStart == null || start == null || start < windowStart) continue;
      }
      list.push({ stub, shape, detached: false, wasLive: mem.wasLive.has(stub.taskId) || stub.live });
    }
    // Vanished in this mount after being live here: keep what was shown.
    for (const [id, stub] of mem.stubs) {
      if (current.has(id) || !mem.wasLive.has(id)) continue;
      const shape = mem.shapes.get(id) ?? defaultShape(stub);
      list.push({ stub: { ...stub, live: false }, shape, detached: true, wasLive: true });
    }
    list.sort((a, b) => (rowMs(a.stub.startKey) ?? 0) - (rowMs(b.stub.startKey) ?? 0));
    return list;
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [tasksApply, currentStubs, mem, windowStart]);

  const stepSpecs: TaskStepsSpec[] = useMemo(
    () =>
      taskEntries.map(({ stub, shape, detached }) => ({
        taskId: stub.taskId,
        live: stub.live && !detached,
        status: stub.status,
        load: shape.kind === "segments" || stub.live || openCards.has(stub.taskId),
      })),
    [taskEntries, openCards],
  );
  const steps = useTaskSteps(agentId, stepSpecs, taskGateOn && chatOnScreen);
  const stepsRef = useRef(steps);
  stepsRef.current = steps;
  const retrySteps = useCallback((taskId: string) => stepsRef.current.get(taskId)?.retry(), []);
  // One version per poll result, so the memos below see a change only when
  // some task's state object really changed (structural sharing upstream).
  const stepStates = taskEntries.map((e) => steps.get(e.stub.taskId)?.state ?? null);
  const stepsVersion = useStableArray(stepStates);
  // Failed with nothing loaded: the section says so instead of a bare head.
  const stepFailures = useStableArray(
    taskEntries.map((e) => {
      const st = steps.get(e.stub.taskId);
      return !!st && st.error && !st.state;
    }),
  );

  // The task's state from the freshest source (round-3 t1 NICE-2/3): the
  // steps poll (2 s) carries the status too and is usually ahead of the stub
  // poll (10 s). Same object while nothing changes, so the memos below hold.
  const observedRef = useRef(new Map<string, { base: ChatTaskStub; seen: ChatTaskStub }>());
  const observed = useStableArray(
    taskEntries.map(({ stub, detached }) => {
      if (detached) return stub;
      const st = steps.get(stub.taskId);
      const seen = observedStub(stub, st?.state ?? null, chatTasks.updatedAt, st?.updatedAt ?? 0);
      if (seen === stub) return stub;
      const prev = observedRef.current.get(stub.taskId);
      if (
        prev &&
        prev.base === stub &&
        prev.seen.status === seen.status &&
        prev.seen.live === seen.live &&
        prev.seen.startedAt === seen.startedAt
      ) {
        return prev.seen;
      }
      observedRef.current.set(stub.taskId, { base: stub, seen });
      return seen;
    }),
  );

  const mergeTasks: MergeTask[] = useMemo(
    () =>
      taskEntries.map(({ shape, detached, wasLive }, i) => {
        const stub = observed[i];
        const state = stepsVersion[i];
        // A card that was never live in this mount keeps all its rows; one that
        // went live again shows the new work below it (M4).
        const frozenAtMs = shape.kind === "card" ? (wasLive && !detached ? shape.frozenAtMs : Number.POSITIVE_INFINITY) : null;
        return {
          stub,
          shape: shape.kind,
          frozenAtMs,
          rows: state?.rows ?? EMPTY_ROWS,
          liveRow: stub.live && !detached ? state?.liveRow ?? null : null,
          omitted: state?.omitted ?? 0,
          // Not loaded yet: no "waiting for the first step" flash.
          hasSession: state ? state.hasSession : true,
          detached,
          loadFailed: stepFailures[i],
          endLine: !stub.live && !detached && (shape.kind === "segments" || wasLive),
        };
      }),
    [taskEntries, stepsVersion, stepFailures, observed],
  );

  // The newest chapter of a live task opens by itself — only while the view
  // follows; otherwise the open chapter stays frozen (no height change above
  // the reader, M3).
  const newestChapterIds = useMemo(() => {
    const ids = new Set<string>();
    for (const t of mergeTasks) {
      if (!t.stub.live || t.detached) continue;
      for (let i = t.rows.length - 1; i >= 0; i--) {
        if (t.rows[i].k === "think") {
          ids.add(t.rows[i].id);
          break;
        }
      }
    }
    return ids;
  }, [mergeTasks]);
  const [frozenAutoIds, setFrozenAutoIds] = useState<ReadonlySet<string>>(() => new Set());
  useEffect(() => {
    if (stickToBottom) setFrozenAutoIds(newestChapterIds);
  }, [stickToBottom, newestChapterIds]);
  const autoIds = stickToBottom ? newestChapterIds : frozenAutoIds;

  const queued = tasksApply && chatTasks.data?.applies ? chatTasks.data.queued : 0;
  const waitingModel = stream.state?.status === "waiting_model";
  // Previous result only for object reuse (N5) — the output never depends on it.
  const prevMergeRef = useRef<MergeResult | null>(null);
  const merged = useMemo(
    () =>
      mergeTimeline({
        chatEvents: visibleEvents,
        tasks: mergeTasks,
        detailLevel,
        queued,
        autoIds,
        hidePending: waitingModel,
        prev: prevMergeRef.current,
      }),
    [visibleEvents, mergeTasks, detailLevel, queued, autoIds, waitingModel],
  );
  useLayoutEffect(() => {
    prevMergeRef.current = merged;
  }, [merged]);
  const taskById = useMemo(() => new Map(mergeTasks.map((t) => [t.stub.taskId, t])), [mergeTasks]);
  const liveTask = useMemo(() => [...mergeTasks].reverse().find((t) => t.stub.live && !t.detached) ?? null, [mergeTasks]);
  // A review run of this agent works a card (never live: it stays in review).
  const reviewRun = useMemo(() => currentStubs.some((s) => s.reviewRun === true), [currentStubs]);
  // The task turn ended (no live task left) — the chat probe lags behind it.
  const statusState = useMemo(
    () =>
      statusLineState(stream.state, {
        tasksShown: tasksApply,
        tasksKnown: chatTasks.settled && !chatTasks.error,
        liveTask: liveTask != null,
        reviewRun,
      }),
    [stream.state, tasksApply, chatTasks.settled, chatTasks.error, liveTask, reviewRun],
  );
  // The chat's pair, named once: the model in the composer chip (the box in
  // its tooltip), the speed in the subline under the title. A further chat
  // runs its own pair (its record row); the agent's chat follows the agent.
  const recordRow = furtherChat && chatParam ? recordStream.recordChats.find((c) => c.id === chatParam) ?? null : null;
  const pairRuntimeId = head || draft ? null : (recordRow?.runtimeId ?? agent?.runtime_id ?? null);
  const turnRunning = isTurnRunning(statusState, stream.awaitingResponse);
  const chatBox = useChatBox(pairRuntimeId, turnRunning);
  const pairModel = chatModelId({
    usageModel: stream.usage?.model,
    capabilitiesModel: stream.capabilities?.model,
    chatModel: furtherChat ? recordStream.chatModel ?? recordRow?.model : null,
    agentModel: agent?.model,
    runtimeModel: chatBox.runtimeModel,
  });
  const chatSpeed = chatBox.tps != null ? { tps: chatBox.tps, live: chatBox.live } : null;
  // The first moments of a chat: no state frame yet is "loading", not
  // "unknown" (round-4 t1 NICE-2) — for FIRST_STATE_GRACE_MS per agent.
  const [firstStateGraceOver, setFirstStateGraceOver] = useState(false);
  useEffect(() => {
    setFirstStateGraceOver(false);
    const id = setTimeout(() => setFirstStateGraceOver(true), FIRST_STATE_GRACE_MS);
    return () => clearTimeout(id);
  }, [agentId]);
  const firstStatePending = stream.state == null && !firstStateGraceOver;

  // Load gate (S6): an omp chat shows its timeline once history, task stubs
  // and the first steps page of each live task are in — at most 1.5 s — so
  // the tail-first commit already holds the task rows and no card is
  // inserted above the reader after mount.
  const [gateCapPassed, setGateCapPassed] = useState(false);
  useEffect(() => {
    setGateCapPassed(false);
    if (!taskGateOn) return;
    const id = setTimeout(() => setGateCapPassed(true), TASK_LOAD_GATE_MS);
    return () => clearTimeout(id);
  }, [taskGateOn, agentId]);
  const liveStepsSettled = mergeTasks.every((t) => !t.stub.live || t.detached || !!steps.get(t.stub.taskId)?.settled);
  const gateReady =
    !taskGateOn || gateCapPassed || (!stream.loading && chatTasks.settled && (!tasksApply || liveStepsSettled));

  // `renderAll` is in the deps for a reason: when the deferred remainder mounts,
  // content appears ABOVE the viewport, so a scroll position left untouched
  // would silently show older messages instead of the end. `stream.preview`
  // likewise: the live preview grows without touching `events` (Befund
  // 10.09.2026 — the view stayed put while the preview added 400px below it).
  useEffect(() => {
    if (!stickToBottom) return;
    const el = scrollRef.current;
    if (!el) return;
    el.scrollTop = el.scrollHeight;
    // Basis fuer handleScroll gleich mitfuehren: ohne sie kann das erste
    // Scroll-Ereignis nicht sagen, ob sich Hoehe oder Ansicht geaendert hat.
    lastMetricsRef.current = { top: el.scrollTop, height: el.scrollHeight };
  }, [
    stream.events,
    stream.preview,
    stream.toolOutputs,
    // The echo's own height is pinned too (M1); task rows grow without
    // touching `stream.events`.
    stream.pendingEchoes.length,
    merged,
    gateReady,
    stickToBottom,
    renderAll,
    effectiveView,
  ]);

  // One frame later, not on a timer: the browser gets to paint the tail first,
  // which is the whole point.
  useEffect(() => {
    // Behind the load gate nothing is drawn yet: the frame counts from the
    // moment the timeline really mounts.
    if (renderAll || !gateReady) return;
    if (typeof requestAnimationFrame === "undefined") {
      setRenderAll(true);
      return;
    }
    const handle = requestAnimationFrame(() => setRenderAll(true));
    return () => cancelAnimationFrame(handle);
  }, [renderAll, gateReady]);

  // The effect above fires on new events, which is not enough: the mobile
  // stack keeps the off-screen pane mounted with `display: none`, where the
  // container measures 0 and "scroll to the bottom" is a no-op. Nothing then
  // changes when it becomes visible, so the timeline opened at the very top of
  // a 6000px history. Observing the container's own box catches that, plus
  // every later resize (window, rotation, on-screen keyboard).
  //
  // The CONTENT box is observed as well: late reflows (markdown, images,
  // fonts, a preview growing line by line) change the content height without
  // any new event and without the container moving. Only the content box sees
  // those. The container stays the first observed element — the gesture tests
  // rely on that order.
  useEffect(() => {
    const el = scrollRef.current;
    if (!el || typeof ResizeObserver === "undefined") return;
    const observer = new ResizeObserver(() => {
      if (!stickRef.current) return;
      el.scrollTop = el.scrollHeight;
      lastMetricsRef.current = { top: el.scrollTop, height: el.scrollHeight };
    });
    observer.observe(el);
    if (timelineRef.current) observer.observe(timelineRef.current);
    return () => observer.disconnect();
    // `effectiveView`: the scroll container only exists in chat view. Started
    // in the terminal (or forced there by a transcript 404 that clears later),
    // the first run finds no element — and nothing else re-runs this effect.
  }, [stickToBottom, effectiveView]);

  // Das Mitlaufen wird NUR durch eine echte Geste beendet — nie durch ein
  // Scroll-Ereignis allein (Operator-Befund 20.08.2026: "beginnt ganz am
  // Anfang des Gespraechs").
  //
  // Warum die Unterscheidung noetig ist: Zuerst rendern nur die letzten
  // ``INITIAL_RENDER_WINDOW`` Eintraege, einen Frame spaeter mounten ALLE —
  // und zwar OBERHALB des Sichtfensters. Die Hoehe springt dabei von ein paar
  // hundert auf mehrere tausend Pixel, ``scrollTop`` bleibt stehen, und der
  // Browser feuert fuer diesen Umbruch ein ``scroll``-Ereignis. Das sah
  // vorher exakt aus wie "der Nutzer hat hochgescrollt": der Abstand zum Ende
  // war riesig, das Mitlaufen wurde abgeschaltet, und der Effekt, der ans Ende
  // gesprungen waere, fand es bereits aus vor. Ergebnis: die Ansicht stand am
  // Anfang einer langen Historie. Ein Wettlauf — darum trat er bei kurzen
  // Verlaeufen nie auf und wurde mit jedem gewachsenen Gespraech schlimmer.
  //
  // Ein Scroll-Ereignis kann diese Frage grundsaetzlich nicht beantworten:
  // Layout-Umbrueche und Nutzer-Gesten erzeugen dasselbe Ereignis. Also wird
  // die Absicht dort gelesen, wo sie eindeutig ist — am Eingabegeraet.
  // Zwei Loecher im ersten Anlauf (Review 20.08.2026), beide hier behoben:
  //
  // 1. `onPointerDown` bewaffnete die Geste bei JEDEM Antippen — Nachricht
  //    antippen zum Kopieren, "Mehr anzeigen", Fehlgriff. Abgeraeumt wurde nur
  //    im `atBottom`-Zweig. Einmal bewaffnet, galt der naechste layoutbedingte
  //    Scroll wieder als Geste. Jetzt zaehlt erst eine BEWEGUNG bei gedruecktem
  //    Zeiger, und die Bewaffnung VERFAELLT.
  // 2. Ein Scroll OHNE Geste liess das Mitlaufen an — auch wenn die Ansicht
  //    dabei wirklich woanders hinsprang (Seitensuche im Browser,
  //    `scrollIntoView`, wiederhergestellte Scroll-Position). Beim naechsten
  //    Ereignis wurde der Operator vom Text weggerissen, den er gerade las.
  //
  // Der zweite Punkt ist ohne Eingabegeraet entscheidbar, und zwar sicherer als
  // ueber Gesten: ein Layout-Umbruch aendert die HOEHE (der Inhalt waechst
  // oberhalb, `scrollTop` bleibt stehen), eine verschobene Ansicht aendert den
  // SCROLLTOP bei gleicher Hoehe. Nur waehrend laufender Ausgabe aendert sich
  // beides gleichzeitig — dort entscheidet weiterhin die Geste.
  const userDrivingUntilRef = useRef(0);
  const pointerDraggingRef = useRef(false);
  const lastMetricsRef = useRef<{ top: number; height: number } | null>(null);

  function markUserDriving() {
    userDrivingUntilRef.current = Date.now() + GESTURE_TTL_MS;
  }

  // Nur gedrueckte Bewegung ist eine Scroll-Absicht. Ein Antippen erzeugt
  // `pointerdown` ohne nennenswerte Bewegung und darf nichts bewaffnen; die
  // Rollbalken-Geste mit der Maus erzeugt weder `wheel` noch `touchmove` und
  // muss trotzdem zaehlen.
  function handlePointerDown() {
    pointerDraggingRef.current = true;
  }
  function handlePointerMove(e: React.PointerEvent) {
    if (pointerDraggingRef.current && e.buttons !== 0) markUserDriving();
  }
  function handlePointerUp() {
    pointerDraggingRef.current = false;
  }

  function handleScroll() {
    const el = scrollRef.current;
    if (!el) return;
    const top = el.scrollTop;
    const height = el.scrollHeight;
    const previous = lastMetricsRef.current;
    lastMetricsRef.current = { top, height };

    const distanceFromBottom = height - top - el.clientHeight;
    const atBottom = distanceFromBottom < SCROLL_LOCK_THRESHOLD_PX;

    // Zurueck ans Ende gilt immer — egal wodurch. Wer unten steht, will
    // mitlaufen, und die Geste ist damit beendet.
    if (atBottom) {
      userDrivingUntilRef.current = 0;
      setStick(true);
      return;
    }

    const gesture = Date.now() < userDrivingUntilRef.current;
    if (gesture) {
      // Nachlauf: iOS scrollt nach dem Loslassen bis zu ~2s weiter, ohne dass
      // ein weiteres Geraete-Ereignis kommt. Jeder Scroll waehrend einer noch
      // gueltigen Geste haelt sie am Leben.
      markUserDriving();
      setStick(false);
      return;
    }

    // Ohne Geste: nur eine verschobene ANSICHT zaehlt, kein Hoehensprung.
    const heightChanged = previous != null && previous.height !== height;
    const viewMoved = previous != null && previous.top !== top;
    if (viewMoved && !heightChanged) setStick(false);
  }

  /** The composer under the chat — inside the live-voice dock for the
   *  agent's own chat, on its own for a further chat. */
  function renderComposer(voiceSlot: React.ReactNode) {
    if (!agent) return null;
    return (
      <Composer
        voiceSlot={voiceSlot}
        agentId={agent.id}
        usage={stream.usage}
        state={stream.state}
        onSend={handleSend}
        onStop={handleStop}
        prefill={composerPrefill}
        quote={composerQuote}
        placeholder={liveTask ? t("messagePlaceholderTaskRunning") : undefined}
        sessionLive={aliveness !== "ended"}
        /* Nur die Docker-tmux-Bruecke liefert echten Pane-Text; Host-Agenten
         * (Boss/Hermes/Jarvis) haben diesen Kanal nicht — dort ist "arbeitet"
         * nie widerlegbar, also bleibt Stop erreichbar.
         * Ausnahme ACP (`headless_chat`): dort meldet das Protokoll
         * selbst, ob ein Zug laeuft — "Bereit" ist dann belegt, und
         * ein Stopp-Quadrat neben "Bereit" war falsch (Operator-
         * Bilder 18.11.2026, auch auf main). */
        paneObservable={agent.agent_runtime === "cli-bridge" || headlessChat}
        capabilities={stream.capabilities}
        boundModel={pairModel}
        boxName={chatBox.box}
        // A further chat offers a model choice only when its own stream
        // reports one (capability, never a harness name — PRINCIPLES §3.4);
        // otherwise the chip just names the model.
        modelReadOnly={furtherChat && !stream.capabilities?.modelOptions?.length}
        chipSlot={draft?.chip ?? null}
        // Model and effort belong to the agent's running session, not to a
        // chat that does not exist yet.
        noEffort={!!draft}
        modeSlot={
          headlessChat && !furtherChat && !draft ? (
            <ModeChip
              agentId={agent.id}
              capabilities={stream.capabilities}
              liveMode={stream.mode}
              busy={
                stream.state?.status === "working" ||
                stream.state?.status === "waiting_input"
              }
            />
          ) : null
        }
        // The tab bar sits under the chat on the phone now
        // (variant C) and owns the home-indicator strip.
        barBelow
      />
    );
  }

  function handleSend(text: string) {
    if (!agent) return;
    if (draft) {
      // The chat is made on this first send (P4): the page creates it,
      // sends, and opens it. Until then the line stands here as an echo;
      // a refusal takes it back into the composer.
      jumpToBottom();
      stream.echoSent(text, false);
      draft.onSend(text).catch(() => {
        stream.echoFailed(text);
        setComposerPrefill({ text, at: Date.now() });
      });
      return;
    }
    // Echo BEFORE the request: the bubble and the scroll happen in this frame,
    // not a second later when the tailer has polled the transcript. The request
    // failing removes the echo again — an echo that outlived a failed send would
    // be the one thing worse than the old delay.
    // Sending jumps to the end first (M1): from anywhere up in a long task
    // section the operator otherwise never sees his own message arrive.
    jumpToBottom();
    stream.echoSent(text, stream.state?.status === "working");
    deliver(text);
  }

  /** The actual delivery, separated so the `agent_starting` retry travels the
   *  exact same path — including this error handling — instead of a second,
   *  subtly different one. */
  function deliver(text: string) {
    if (!agent) return;
    const sent: Promise<unknown> = furtherChat && chatParam
      ? sendToChat(agent.id, chatParam, text)
      : api.chat.sendText(agent.id, text);
    sent.then((res) => {
      // `/new` with the record on became a further chat: open it. The
      // conversation it was typed in stays as it is.
      const opened = newChatIdOf(res);
      if (opened) {
        stream.echoFailed(text);
        onOpenChat?.(opened);
      }
    }, (err) => {
      if (isAgentStartingError(err)) {
        // Not a failure: the agent is booting. The echo says so and the send is
        // retried once. No toast — nothing has gone wrong yet.
        stream.echoAgentStarting(text, () => deliver(text));
        return;
      }
      stream.echoFailed(text);
      if (isInstallBlockedError(err)) {
        // A real, named refusal — not a transport failure — so it gets its
        // own honest wording instead of the generic "Send failed".
        notify.error(t("installBlocked"));
        return;
      }
      notify.error(t("sendFailed"));
    });
  }

  async function handleStop() {
    if (!agent) return;
    if (headlessChat) {
      // The chat daemon holds follow-ups behind the running reply and would
      // start the next one the moment this turn is cancelled. Stop means stop:
      // take them back first, into the composer — the way Claude Code and
      // Codex hand queued input back on interrupt. If the daemon cannot (older
      // agent image, no answer), the rows stay — it still holds them and will
      // send them — and the cancel goes out regardless.
      const hadQueued = stream.pendingEchoes.some((e) => e.status === "queued");
      const dropped = await takeBackHeadlessQueue({ quiet: !hadQueued });
      if (dropped && dropped.length > 0) {
        setComposerPrefill({ text: dropped.join("\n\n"), at: Date.now() });
      }
    }
    api.chat.sendKeys(agent.id, ["Escape"]).catch(() => notify.error(t("stopActionFailed")));
  }

  /** The voice stopped the turn (voice PR 4). MC already took the queue
   *  back from the daemon (`takenBack`, `null` when it could not or the
   *  agent is a TUI); drop the local queued rows and refill the composer. */
  function handleVoiceStopped(takenBack: string[] | null) {
    if (takenBack === null) return;
    stream.withdrawQueued();
    if (takenBack.length > 0) setComposerPrefill({ text: takenBack.join("\n\n"), at: Date.now() });
  }

  /** Takes the follow-ups a headless agent's daemon still holds back and
   *  drops their local rows — only once the daemon has answered. `null` when
   *  it could not: the rows stay (the daemon still holds the messages) and,
   *  unless `quiet`, the operator is told (review #777). */
  async function takeBackHeadlessQueue({ quiet = false } = {}): Promise<string[] | null> {
    if (!agent) return null;
    let dropped: string[];
    try {
      dropped = (await api.chat.clearQueue(agent.id)).dropped ?? [];
    } catch {
      if (!quiet) notify.error(t("queueTakeBackFailed"));
      return null;
    }
    stream.withdrawQueued();
    return dropped;
  }

  /** Take a queued message back. On a TUI agent Up pops the CLI's whole queue
   *  into the terminal's input line and C-u clears that line — proven live on
   *  a Docker agent 03.09.2026 (the withdrawn message was never delivered).
   *  On a headless (ACP) agent the chat daemon holds the queue; it answers
   *  with what it still held, which is the truth for the composer (a message
   *  that already started as a turn does not come back twice). Either way
   *  every queued message comes back together; with `edit` their texts land
   *  in the composer for another go. */
  async function handleWithdrawQueued(edit: boolean) {
    if (!agent) return;
    if (headlessChat) {
      const dropped = await takeBackHeadlessQueue();
      if (edit && dropped && dropped.length > 0) {
        setComposerPrefill({ text: dropped.join("\n\n"), at: Date.now() });
      }
      return;
    }
    const taken = stream.withdrawQueued();
    if (taken.length === 0) return;
    api.chat.sendKeys(agent.id, ["Up", "C-u"]).catch(() => notify.error(t("stopActionFailed")));
    if (edit) setComposerPrefill({ text: taken.join("\n\n"), at: Date.now() });
  }

  function handleAnswer(key: string) {
    if (!agent) return;
    // Digit alone, no trailing Enter — numbered pickers accept the bare key.
    api.chat.sendKeys(agent.id, [key]).catch(() => notify.error(t("answerFailed")));
  }

  /* Einmal je Verlauf, nicht je Karte: die Zuordnung laeuft ueber ALLE
     Ereignisse (nicht nur die sichtbaren), damit ein in "Kompakt"
     ausgeblendetes Werkzeug keinen Lauf freigibt, der einem spaeteren
     Aufruf faelschlich zufiele. */
  const runMatches = useMemo(
    () => matchRuns(stream.events, stream.subagentRuns),
    [stream.events, stream.subagentRuns],
  );
  /* Meldungen, die zu einem Werkzeugaufruf gehoeren, werden in dessen Karte
     gezeigt — nicht zusaetzlich als eigene Zeile daneben. */
  /* Every observed end of a helper (reports, idle team members) — the
     helpers line reads its "3 working" from these, over ALL events so a
     detail level that hides reports never freezes a helper at "working". */
  const reports = useMemo(() => helperReports(stream.events), [stream.events]);
  // What a live voice call listens along to (voice PR 3): the same stream the
  // chat renders. A preview tick changes none of these three, so it costs nothing.
  const voiceProgress = useMemo(
    () => ({ state: stream.state, events: stream.events, todos: stream.todos }),
    [stream.state, stream.events, stream.todos],
  );

  // "Nach unten"-Knopf (S7): neu ist, was eine NEUERE Zeit traegt als das
  // Neueste beim Loslassen — Chat-Eintraege, Aufgaben-Schritte und Echos.
  // Keine Laengen-Differenz: eine spaet eintreffende Seite alter Schritte
  // oder ein geteiltes Kapitel aendert die Laenge, ohne dass etwas neu ist.
  const newestAtUnstickRef = useRef<{ server: number | null; echo: number } | null>(null);
  useEffect(() => {
    newestAtUnstickRef.current = stickToBottom ? null : { server: merged.newestTs, echo: Date.now() };
    // Nur beim Umschalten einfrieren, nicht bei jedem neuen Eintrag.
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [stickToBottom]);
  const unstick = newestAtUnstickRef.current;
  const newSinceUnstick =
    stickToBottom || unstick == null
      ? 0
      : (unstick.server == null ? merged.countNewer(Number.NEGATIVE_INFINITY) : merged.countNewer(unstick.server)) +
        stream.pendingEchoes.filter((e) => e.sentAt > unstick.echo).length;

  // Tail first; the remainder joins one frame later (see `renderAll`).
  const visibleEntries = useMemo(
    () => (renderAll ? merged.entries : merged.entries.slice(-INITIAL_RENDER_WINDOW)),
    [merged, renderAll],
  );
  const queuedLabel = useCallback((count: number) => t("taskQueued", { count }), [t]);

  // Is a head of the live task's section on screen? (S5) Then the status
  // line stays silent in `task_working` (the head says it, K3); otherwise it
  // names the task. One observer; the state changes only on a crossing.
  const [taskHeadVisible, setTaskHeadVisible] = useState(false);
  const liveTaskId = liveTask?.stub.taskId ?? null;
  useEffect(() => {
    const root = scrollRef.current;
    if (!root || !liveTaskId || typeof IntersectionObserver === "undefined") {
      setTaskHeadVisible(false);
      return;
    }
    const heads = Array.from(
      root.querySelectorAll(`[data-task-id="${liveTaskId}"] [data-region="chat-task-head"]`),
    );
    const seen = new Map<Element, boolean>();
    const observer = new IntersectionObserver(
      (records) => {
        for (const r of records) seen.set(r.target, r.isIntersecting);
        setTaskHeadVisible([...seen.values()].some(Boolean));
      },
      { root },
    );
    heads.forEach((h) => observer.observe(h));
    if (heads.length === 0) setTaskHeadVisible(false);
    return () => observer.disconnect();
  }, [liveTaskId, merged, gateReady, effectiveView]);

  // Was der Agent GERADE tut, aus dem Transkript statt vom Bildschirm
  // (Befund 10.09.2026): der Tailer sendet ein Werkzeug-Ereignis sofort beim
  // Aufruf (result null) und noch einmal, sobald das Ergebnis da ist. Ist das
  // letzte Ereignis ein Werkzeug ohne Ergebnis, laeuft es jetzt.
  const activity = useMemo(() => {
    const last = stream.events[stream.events.length - 1];
    if (last && last.kind === "tool" && last.result == null && !last.sidechain) {
      return { title: last.title, key: toolKey(last) };
    }
    return null;
  }, [stream.events]);
  // The same open tool, for the rows: it (and its group) shimmers while the
  // agent works on it (chat elements redesign 01.12.2026).
  const runningToolKey = activity && stream.state?.status === "working" ? activity.key : null;

  // Fallback for `HeadChatFooter`'s "needs you" question: `run.question`
  // (question.md) is the real answer, but the rare run that ended before
  // writing one still needs the operator to see SOMETHING here rather than
  // a bare answer field (review finding on PR #756) — the transcript's own
  // last assistant message is the next best thing.
  const lastAssistantMessage = useMemo(() => {
    for (let i = stream.events.length - 1; i >= 0; i--) {
      const ev = stream.events[i];
      if (ev.kind === "message" && ev.role === "assistant" && ev.text?.trim()) return ev.text.trim();
    }
    return null;
  }, [stream.events]);

  /* Anchored toggles (spec A §6.3, M3): the tapped row keeps its place on
     screen — the same scroll owner, no second follow logic. */
  const anchorRef = useRef<{ el: Element; top: number } | null>(null);
  const scrollAnchor = useMemo<ScrollAnchor>(
    () => ({
      capture(el) {
        const box = scrollRef.current;
        if (!box || !el) return;
        setStick(false);
        anchorRef.current = { el, top: el.getBoundingClientRect().top - box.getBoundingClientRect().top };
      },
      restore() {
        const a = anchorRef.current;
        const box = scrollRef.current;
        anchorRef.current = null;
        if (!a || !box || !a.el.isConnected) return;
        const now = a.el.getBoundingClientRect().top - box.getBoundingClientRect().top;
        if (now !== a.top) box.scrollTop += now - a.top;
        lastMetricsRef.current = { top: box.scrollTop, height: box.scrollHeight };
      },
    }),
    [setStick],
  );

  function jumpToBottom() {
    const el = scrollRef.current;
    if (!el) return;
    userDrivingUntilRef.current = 0;
    el.scrollTop = el.scrollHeight;
    lastMetricsRef.current = { top: el.scrollTop, height: el.scrollHeight };
    setStick(true);
  }

  // ── Jump to a search hit (`&msg=…`, messageJump.ts) ──────────────────────
  // 1. Ask the record which row the hit is (its rendered uuid, its session).
  // 2. Once the chat is drawn, look for the row; found → into view, marked.
  // 3. Not on screen → read that part of the chat from the record (read
  //    only) and look again; still not there → say so, quietly.
  // Every outcome ends with `onJumpDone` (the page drops the parameters).
  const [jumpTarget, setJumpTarget] = useState<
    { uuid: string; chatId: string; sessionId: string | null; eventId: string; stage: "shown" | "earlier" } | null
  >(null);
  const [flashUuid, setFlashUuid] = useState<string | null>(null);
  const onJumpDoneRef = useRef(onJumpDone);
  onJumpDoneRef.current = onJumpDone;
  const jumpFailed = useCallback(() => {
    notify.info(t("jumpNotReachable"));
    onJumpDoneRef.current?.();
  }, [t]);
  useEffect(() => {
    if (!jump || !jumpKey) return;
    const chatId = jump.chatId ?? chatParam;
    setJumpTarget(null);
    setEarlier(null);
    if (!chatId) {
      jumpFailed();
      return;
    }
    let gone = false;
    findRecordMessage(chatId, jump.eventId, jump.sessionId)
      .then((found) => {
        if (gone) return;
        if (!found) return jumpFailed();
        setJumpTarget({ uuid: found.uuid, chatId, sessionId: found.sessionId, eventId: jump.eventId, stage: "shown" });
      })
      .catch(() => {
        if (!gone) jumpFailed();
      });
    return () => {
      gone = true;
    };
    // `jumpKey` names the jump; the object itself is new on every render.
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [jumpKey]);

  const jumpReady = !!jumpTarget && !stream.loading && gateReady && renderAll && effectiveView === "chat";
  useEffect(() => {
    if (!jumpTarget || !jumpReady) return;
    const box = scrollRef.current;
    const row = box?.querySelector<HTMLElement>(`[data-msg-uuid="${CSS.escape(jumpTarget.uuid)}"]`) ?? null;
    if (row && box) {
      // Off the bottom first: the follow effects must not pull the view
      // back down under the reader.
      userDrivingUntilRef.current = 0;
      setStick(false);
      row.scrollIntoView({ block: "center", behavior: "auto" });
      lastMetricsRef.current = { top: box.scrollTop, height: box.scrollHeight };
      setFlashUuid(jumpTarget.uuid);
      setJumpTarget(null);
      onJumpDoneRef.current?.();
      return;
    }
    if (jumpTarget.stage === "shown" && jumpTarget.sessionId) {
      setEarlier({ chatId: jumpTarget.chatId, sessionId: jumpTarget.sessionId, around: jumpTarget.eventId });
      setJumpTarget({ ...jumpTarget, stage: "earlier" });
      return;
    }
    setJumpTarget(null);
    setEarlier(null);
    jumpFailed();
  }, [jumpTarget, jumpReady, stream.events, setStick, jumpFailed]);

  useEffect(() => {
    if (!flashUuid) return;
    const id = setTimeout(() => setFlashUuid(null), JUMP_FLASH_MS);
    return () => clearTimeout(id);
  }, [flashUuid]);

  /** Leaves the earlier part for the chat as it is now, at its end. */
  function leaveEarlier() {
    setEarlier(null);
    setJumpTarget(null);
    setStick(true);
  }
  // When the earlier part starts: its first row's time.
  const earlierFrom = useMemo(() => {
    if (!earlier) return null;
    const first = earlierStream.events.find((ev) => typeof (ev as { ts?: unknown }).ts === "string");
    const ms = first ? Date.parse((first as { ts: string }).ts) : NaN;
    if (!Number.isFinite(ms)) return null;
    return new Date(ms).toLocaleDateString(locale, { day: "numeric", month: "short", year: "numeric" });
  }, [earlier, earlierStream.events, locale]);

  const modelBadges = modelBadgeUuids(visibleEvents);
  const liveUuid = liveEventUuid(visibleEvents, stream.state?.status ?? null);
  // The inline "files changed" row stands under the latest answer only (its
  // numbers are the whole chat's), and only where the Changes panel can open
  // (`onOpenPanel`, checked where it renders). A head has no such panel.
  const latestAnswerUuid = head
    ? null
    : [...visibleEvents].reverse().find((ev) => ev.kind === "message" && ev.role === "assistant" && !ev.sidechain)?.uuid ?? null;
  // Single source for how alive this session is — the LIVE state frame wins
  // over the history handshake, because the history query no longer refetches
  // on focus while the pane probe keeps publishing (see resolveSessionAliveness).
  const aliveness = resolveSessionAliveness(stream);
  const helpersSessionEnded = aliveness === "ended" || (!!head && isHeadDone(head));
  const prompt = stream.state?.status === "permission_prompt" ? stream.state.prompt : null;

  /* "Send again" on a chat error card (S1-R7, chatResend.tsx): the card sends
     through handleSend — echo + deliver, the composer's own path, never a
     second one — and only the newest card holding the operator's text is
     offered, while nothing was sent after it. Where the composer cannot send
     (a head's transcript, a non-admin, an ended session) nothing is offered. */
  const handleSendRef = useRef(handleSend);
  handleSendRef.current = handleSend;
  const canSend = !head && !!agent && isAdmin && aliveness !== "ended";
  const resendUuid = useResendableErrorUuid(stream.events, stream.pendingEchoes, canSend);
  const chatResend = useMemo<ChatResend>(
    () => ({
      resend: (text) => handleSendRef.current(text),
      canResend: (uuid) => uuid === resendUuid,
    }),
    [resendUuid],
  );
  /* "Quote in reply" under an assistant message: offered only where the
     composer can send, like "Send again" above. */
  const quoteReply = useMemo(
    () => (canSend ? (text: string) => setComposerQuote({ text, at: Date.now() }) : null),
    [canSend],
  );
  // Welches Abzeichen die Kopfzeile gerade zeigt — dieselbe Bedingung wie
  // unten im JSX, hier einmal als Wert, damit die Platzberechnung nicht raet.
  // "active" comes from the transcript's age (written < 60 s ago); the status
  // line from the live state. Right after a reply the two disagreed — "live"
  // in the header, "Bereit" below — and seconds later the same state showed
  // the dot (round-1 NICE-2). A chat the status line calls ready gets the dot.
  // Round 4 (t1 NICE-1/4): from the state the status line shows, not the raw
  // probe — that one kept "live" 12.9 s over a line that said "Ready".
  const badgeAliveness = headerAliveness(aliveness, statusState);
  const headerBadge: HeaderBadge = !(canChat && stream.session)
    ? "none"
    : badgeAliveness === "idle"
      ? "dot"
      : badgeAliveness === "active"
        ? "live"
        : "ended";
  // Start of the running turn = the operator's last message in the
  // transcript; the header subline counts "working for …" from there.
  const turnStartedAt = useMemo(() => {
    for (let i = stream.events.length - 1; i >= 0; i--) {
      const ev = stream.events[i];
      if (ev.kind === "message" && ev.role === "user") return ev.ts ?? null;
    }
    return null;
  }, [stream.events]);
  // Die Beschriftung der aktuellen Stufe kommt aus dem Katalog, nicht aus der
  // Liste selbst (chatOptions.ts fuehrt nur Schluessel) — sonst stuende hier
  // wieder ein deutsches Wort in der englischen Oberflaeche.
  const currentDetailLabel = t(
    DETAIL_LEVELS.find((d) => d.key === detailLevel)?.labelKey ?? "detailNormal"
  );

  // Phone action bar (mobile nav V2): Back · Reply · More at the bottom,
  // within thumb reach; the header on top stays for orientation. "Reply"
  // focuses the composer synchronously inside the tap — iOS only opens the
  // keyboard for a focus that happens in the gesture itself.
  const rootRef = useRef<HTMLDivElement>(null);

  // A new chat ("New chat" → pick) opens ready to type: once its empty
  // history has loaded, the composer gets the focus — once per chat, so a
  // later re-render never steals it back from wherever the operator went.
  const newChatEmpty =
    furtherChat && gateReady && !stream.loading && merged.entries.length === 0 && stream.pendingEchoes.length === 0;
  const focusedNewChat = useRef<string | null>(null);
  // The draft opens ready to type, once (the keyboard comes up on the phone
  // where the browser allows a focus outside a tap).
  const draftOn = !!draft;
  useEffect(() => {
    if (!draftOn) return;
    rootRef.current?.querySelector<HTMLTextAreaElement>("textarea")?.focus();
  }, [draftOn]);
  // The chat a draft became shows the draft's first line as its own echo
  // until the record (or the transcript) confirms it — no blink between the
  // two screens. Taken once per mount.
  const handoffKey = draft || head || !agent ? null : furtherChat && chatParam ? chatParam : streamEnabled ? `agent:${agent.id}` : null;
  const echoSentRef = useRef(stream.echoSent);
  echoSentRef.current = stream.echoSent;
  useEffect(() => {
    if (!handoffKey) return;
    for (const text of takeHandedMessages(handoffKey)) echoSentRef.current(text, false);
  }, [handoffKey]);
  useEffect(() => {
    if (!newChatEmpty || !chatParam || focusedNewChat.current === chatParam) return;
    focusedNewChat.current = chatParam;
    rootRef.current?.querySelector<HTMLTextAreaElement>("textarea")?.focus();
  }, [newChatEmpty, chatParam]);

  // Moved here, AFTER every hook above (review finding on PR #756): every
  // value computed since `stream` is already null/empty-safe for
  // `agent: null, head: null` (`stream` itself comes from
  // `useChatStream(null, false)`/`useHeadTranscript(null, null)`, each
  // other's documented no-op), so gating only the JSX — not the hook
  // calls — costs nothing. Guarding with an early `return` BEFORE the
  // `useMemo`/`useRef`/`useEffect` calls above (the previous shape) broke
  // the Rules of Hooks: the very first real-world case that re-renders
  // this component from "no head yet" to "a head" on the SAME mount — the
  // Archive sheet's own "tap a row" path (the run is not in the recent
  // list, so `head` arrives one tick late from `sessions/page.tsx`'s
  // fallback fetch) and every `?head=` deep link (the list has not loaded
  // yet on page load) — threw "Rendered more hooks than during the
  // previous render" (reproduced directly: render with `head={null}`, then
  // re-render the SAME `ChatView` instance with a real `head`).
  function renderChatItem(item: TimelineItem) {
                if (item.kind === "helpers") {
                  return (
                    <HelperLine
                      key={`helpers-${item.events[0].toolUseId ?? item.events[0].uuid}`}
                      events={item.events}
                      reports={reports}
                      runs={runMatches}
                      // A head has no subagent-detail endpoint of its own
                      // (ADR-085 Nachtrag §4: the main transcript only) — an
                      // empty id just makes the "open subagent" affordance a
                      // harmless no-reply instead of crashing on `agent.id`.
                      agentId={agent?.id ?? ""}
                      // An ended session (or a finished head) runs no helper
                      // any more: one that never reported says so instead of
                      // "working" with a clock that counts for weeks.
                      sessionEnded={helpersSessionEnded}
                    />
                  );
                }
                if (item.kind === "send") {
                  return <SendCard key={item.event.toolUseId ?? item.event.uuid} ev={item.event} call={item.call} />;
                }
                if (item.kind === "sidechain") {
                  return <SubagentGroup key={`sidechain-${item.events[0].uuid}`} events={item.events} />;
                }
                if (item.kind === "activity") {
                  return (
                    <ToolGroup
                      key={`activity-${item.events[0].uuid}`}
                      events={item.events}
                      detailLevel={detailLevel}
                      endTs={item.endTs}
                    />
                  );
                }
                if (item.event.kind === "elicitation") {
                  return (
                    <ElicitationCard
                      key={item.event.uuid}
                      ev={item.event}
                      result={stream.elicitationResults[item.event.elicitationId] ?? null}
                      // Read-only for a head's transcript and for a non-admin
                      // (the answer endpoint is operator-only, like the composer).
                      agentId={head || !isAdmin ? null : agent?.id ?? null}
                    />
                  );
                }
                const row = renderTimelineEvent(
                  item.event,
                  detailLevel,
                  modelBadges.has(item.event.uuid),
                  item.event.uuid === liveUuid,
                  item.event.uuid === flashUuid,
                );
                if (item.event.uuid !== latestAnswerUuid || !agent || !onOpenPanel) return row;
                return (
                  <Fragment key={item.event.uuid}>
                    {row}
                    <ChatChangesInline
                      agentId={agent.id}
                      working={stream.state?.status === "working"}
                      onOpen={() => onOpenPanel("diff")}
                    />
                  </Fragment>
                );
  }

  if (!agent && !head && draft) {
    // A draft with nobody alive to talk to: the header, an empty middle and
    // the chip (which says so and still offers "New group"). No composer —
    // there is nobody to send to.
    return (
      <div ref={rootRef} className="flex flex-col flex-1 min-h-0 overflow-hidden" data-testid="chat-draft">
        <div
          data-testid="chat-header"
          className="relative flex items-center gap-2 pl-1 pr-2 md:px-4 py-2 md:py-3 pt-safe-top md:pt-3 shrink-0 bg-[var(--color-bg-surface)] md:bg-transparent"
          style={{ borderColor: C.border }}
        >
          <DrawerButton className="md:hidden -m-1" />
          <h1 className="flex-1 min-w-0 truncate text-base leading-tight md:text-sm font-semibold md:font-medium" style={{ color: C.textPrimary }}>
            {tCockpit("newChat")}
          </h1>
        </div>
        <div className="flex-1 min-h-0" />
        <div className="px-3 pt-2 pb-2 md:pb-4 md:px-4">{draft.chip}</div>
      </div>
    );
  }

  if (!agent && !head) {
    return (
      <div className="flex flex-1 items-center justify-center text-[13px]" style={{ color: C.textMuted }}>
        {t("pickSession")}
      </div>
    );
  }

  return (
    <ToolOutputContext.Provider value={toolOutputStore}>
    <RunningToolContext.Provider value={runningToolKey}>
    <ScrollAnchorContext.Provider value={scrollAnchor}>
    <TaskStepsAgentContext.Provider value={agentId}>
    <TaskStepsRetryContext.Provider value={retrySteps}>
    {/* P2: tool pictures load from THIS agent's media route; a head (no
        agent row) shows none rather than guessing an address. */}
    <ChatMediaContext.Provider value={agent?.id ?? null}>
    <ChatResendContext.Provider value={chatResend}>
    <ChatQuoteContext.Provider value={quoteReply}>
    <div ref={rootRef} className="flex flex-col flex-1 min-h-0 overflow-hidden">
      {/* One header for both breakpoints — the parts that only make sense on
          a phone (back chevron, options button) carry
          `md:hidden`, the desktop toolbar carries `hidden md:flex`. Rendering
          two headers would duplicate the agent name in the DOM for no gain.
          A head gets its OWN, much smaller header (`HeadChatHeader`) instead
          of a branch threaded through this one — see that component's own
          docstring for why. */}
      {head ? (
        <HeadChatHeader head={head} onBack={onBack} />
      ) : agent ? (
      <div
        data-testid="chat-header"
        // pt-safe-top: auf dem Handy liegt ueber dieser Zeile nichts mehr
        // (AppShell blendet die App-Leiste auf dem Chat-Schirm aus), also muss
        // sie den Notch selbst freihalten — sonst sitzt der Agentenname unter
        // der Uhrzeit des Telefons.
        //
        // Deckende Flaeche (Operator-Befund 19.09.2026): der Kopf hatte gar
        // keine eigene — sichtbar war bisher nur der Grund der Ahnen
        // (`chat-column`), und der Notch-Streifen, den `pt-safe-top`
        // freihaelt, wurde vom Plattform-Backdrop durch den transparenten
        // Kopf hindurchgemalt. Beim Ueberziehen (iOS-Rubber-Band) liest sich
        // Inhalt darin durch. `padding-top` liegt INNERHALB der
        // Hintergrundbox: dieselbe Utility-Klasse deckt den Streifen mit ab.
        // Token, nicht Farbwert — beide Themes. Kein Inline-Stil: der
        // schluege jede Klasse und damit spaetere md-Varianten.
        className="relative flex items-center gap-2 pl-1 pr-2 md:px-4 py-1.5 md:py-2.5 pt-safe-top md:pt-2.5 shrink-0 bg-[var(--color-bg-surface)] md:bg-transparent"
        style={{ borderColor: C.border }}
      >
        {/* Left: the sidebar icon that opens the chat drawer (variant C +
            A's menu, operator decision 2026-11-18) — it replaces the back
            chevron: every other chat is one tap away there, the list is no
            longer a screen behind the chat. Desktop: the shell's left column
            shows the list, so no button. */}
        <DrawerButton className="md:hidden -m-1" />

        {/* Title + one muted subline (state), left-aligned next to the
            drawer icon on the phone, one baseline row on the desktop. The
            "N reachable" line moved into the ⋯ menu (K4). */}
        <div
          data-testid="chat-header-title"
          className="flex-1 min-w-0 flex flex-col md:flex-row md:items-baseline md:gap-2"
        >
          {/* Zustandspunkt VOR dem Namen (ADR-099): gruen = arbeitet, grau =
              wartet am Prompt. Farbe traegt nie allein: Vorlesetext und
              Tooltip kommen aus i18n. */}
          <span className="flex items-center gap-1.5 max-w-full min-w-0 md:shrink-0">
            {(headerBadge === "live" || headerBadge === "dot") && (
              <span
                data-testid="session-badge"
                data-aliveness={headerBadge === "live" ? "active" : "idle"}
                role="img"
                aria-label={headerBadge === "live" ? t("sessionLive") : t("sessionWaitingAtPrompt")}
                title={headerBadge === "live" ? t("sessionLive") : t("sessionWaitingAtPrompt")}
                className="w-1.5 h-1.5 rounded-full shrink-0"
                style={{ background: headerBadge === "live" ? C.online : C.textDim }}
              />
            )}
            {/* The chat's name is the page's h1 (a11y) — same look as before. */}
            <h1
              className="text-base leading-tight md:text-sm font-semibold md:font-medium truncate min-w-0"
              style={{ color: C.textPrimary }}
            >
              {draft ? tCockpit("newChat") : furtherTitle ?? agent.name}
            </h1>
          </span>
          {/* A draft claims no state: nothing runs until the first send. */}
          {!draft && (
            <ChatHeaderSubline
              state={statusState}
              aliveness={aliveness}
              turnStartedAt={turnStartedAt}
              sending={stream.awaitingResponse}
              speed={chatSpeed}
            />
          )}
        </div>
        {/* Rechte Gruppe: EIN ml-auto buendelt Badge und "…" am rechten Rand.
            Zwei getrennte auto-Margins wuerden den freien Platz unter sich
            aufteilen und das Badge in die Naehe der Mitte schieben — genau
            dorthin, wo der Titel liegt. */}
        <div className="ml-auto flex items-center gap-2 shrink-0">
        {/* Only ONE of the three states is a claim about the session being
            over, and only that one is a word. The old two-way badge read
            `live`, which is mtime-based and therefore false for any CLI that
            is running but idle at its prompt; the header then announced
            "ended" at a session sitting right there. Active and idle are dots
            before the name (above); "ended" stays a word here. */}
        {headerBadge === "ended" && (
          <span
            data-testid="session-badge"
            data-aliveness="ended"
            className="relative z-10 text-[10px] font-medium px-1.5 py-0.5 rounded-sm font-mono shrink-0"
            style={{ background: C.bgHover, color: C.textMuted, border: `1px solid ${C.border}` }}
          >
            {t("sessionEnded")}
          </span>
        )}

        {/* The voice-assistant mic left the chat header (variant C: the
            header carries only the drawer icon, the title and ⋯). Voice in
            a chat is the composer's live-voice mic (ADR-102: "voice is a
            function in every chat"); the assistant's mic stays in the app
            bar of every other page and in the desktop column. */}
        {!draft && (
        <button
          type="button"
          onClick={() => setOptionsOpen(true)}
          aria-label={t("chatOptions")}
          aria-expanded={optionsOpen}
          className={`relative z-10 flex md:hidden items-center justify-center shrink-0 cursor-pointer ${TOUCH_TARGET}`}
        >
          <span
            className="flex items-center justify-center w-9 h-9 rounded-full"
            style={{ color: C.textSecondary, backgroundColor: C.bgHover }}
          >
            <MoreHorizontal size={18} />
          </span>
        </button>
        )}
        </div>

        {/* A draft has no view, panel or detail level to set yet. */}
        {!draft && (
        <div className="hidden md:flex items-center gap-2 shrink-0">
          {!headlessChat && (
          <div
            className="flex items-center rounded-md overflow-hidden"
            style={{ border: `1px solid ${C.border}` }}
          >
            {CENTER_VIEWS.map(({ key, labelKey }) => {
              const disabled = key === "chat" && !canChat;
              return (
                <button
                  key={key}
                  type="button"
                  disabled={disabled}
                  onClick={() => onCenterViewChange(key)}
                  aria-pressed={effectiveView === key}
                  title={disabled ? t("noTranscript") : undefined}
                  className="px-2.5 py-1.5 text-[10px] font-medium transition-colors cursor-pointer disabled:cursor-not-allowed disabled:opacity-40 whitespace-nowrap"
                  style={{
                    background: effectiveView === key ? C.accentSubtle : "transparent",
                    color: effectiveView === key ? C.accent : C.textMuted,
                    borderRight: key !== "terminal" ? `1px solid ${C.border}` : undefined,
                  }}
                >
                  {t(labelKey)}
                </button>
              );
            })}
          </div>
          )}

          {/* Änderungen + Browser (ADR-099): vorher ein eigener 58-px-Streifen
              rechts vom Chat. Nur wo die Seite eine Panel-Spalte hat. */}
          {onTogglePanel && <HeaderPanelButtons active={activePanel} onToggle={onTogglePanel} />}

          {/* ⋯ am Desktop: hier wohnt der Detailgrad (ADR-099 E1, verschoben,
              nicht geloescht). Den stellt man einmal ein; im Kopf stand er als
              "Normal ▾" dauernd im Blick. Ein kleiner Punkt am ⋯ sagt, dass
              NICHT Normal eingestellt ist — sonst wuerde eine kompakte Ansicht
              still Zeilen verschlucken. Nur in der Chat-Ansicht: im Terminal
              waere das Menue leer. */}
          {effectiveView === "chat" && (
            <div className="relative" ref={detailBoxRef}>
              <button
                type="button"
                data-testid="chat-options-desktop"
                aria-haspopup="menu"
                aria-expanded={detailOpen}
                aria-label={t("chatOptions")}
                title={detailLevel === "normal" ? t("chatOptions") : t("detailLevelCurrent", { level: currentDetailLabel })}
                onClick={() => setDetailOpen((v) => !v)}
                className="relative flex items-center justify-center w-8 h-8 rounded-md cursor-pointer transition-colors hover:bg-[var(--color-bg-hover)]"
                style={{
                  color: detailOpen ? C.textPrimary : C.textMuted,
                  ...(detailOpen ? { background: C.bgHover } : null),
                }}
              >
                <MoreHorizontal size={16} />
                {detailLevel !== "normal" && (
                  <span
                    data-testid="detail-level-dot"
                    aria-hidden="true"
                    className="absolute top-1 right-1 w-1.5 h-1.5 rounded-full"
                    style={{ background: C.accent }}
                  />
                )}
              </button>
              {detailOpen && (
                <PopoverPortal>
                  <div
                    ref={detailMenuRef}
                    role="menu"
                    aria-label={t("chatOptions")}
                    className="w-44 rounded-lg overflow-hidden z-50 p-1"
                    style={{
                      ...anchoredBoxStyle(detailMenuStyle),
                      backgroundColor: C.bgElevated,
                      border: `1px solid ${C.border}`,
                      boxShadow: "var(--shadow-elevated)",
                    }}
                  >
                    <div role="group" aria-label={t("detailLevel")}>
                      <div className="label-sys px-2 pt-1 pb-1" style={{ color: C.textMuted }}>
                        {t("detailLevel")}
                      </div>
                      {DETAIL_LEVELS.map(({ key, labelKey }) => (
                        <button
                          key={key}
                          type="button"
                          role="menuitemradio"
                          aria-checked={detailLevel === key}
                          onClick={() => {
                            onDetailLevelChange(key);
                            setDetailOpen(false);
                          }}
                          className="w-full flex items-center gap-2 text-left px-2 py-1.5 text-[12px] rounded-md cursor-pointer transition-colors hover:bg-[var(--color-bg-hover)]"
                          // Nicht gewaehlte Eintraege ohne Inline-Flaeche: ein
                          // Inline-Stil schluege auch `hover:` (siehe
                          // globals.css, Kaskaden-Hinweis).
                          style={{
                            color: detailLevel === key ? C.accent : C.textPrimary,
                            ...(detailLevel === key ? { backgroundColor: C.accentSubtle } : null),
                          }}
                        >
                          <span className="flex-1">{t(labelKey)}</span>
                          {detailLevel === key && <Check size={13} aria-hidden="true" />}
                        </button>
                      ))}
                    </div>
                    {/* "N reachable" moved here from the header (variant C, K4). */}
                    {directory.data && (
                      <button
                        type="button"
                        role="menuitem"
                        data-testid="menu-reachable"
                        onClick={() => {
                          setDetailOpen(false);
                          setDirectoryOpen(true);
                        }}
                        className="w-full flex items-center gap-2 text-left px-2 py-1.5 mt-1 text-xs rounded-md cursor-pointer transition-colors hover:bg-[var(--color-bg-hover)]"
                        style={{ color: C.textPrimary, borderTop: `1px solid ${C.borderSubtle}` }}
                      >
                        <Users size={13} aria-hidden="true" style={{ color: C.textMuted }} />
                        <span className="flex-1 tabular-nums">{tComms("reachable", { count: reachableCount(directory.data) })}</span>
                      </button>
                    )}
                  </div>
                </PopoverPortal>
              )}
            </div>
          )}
        </div>
        )}
      </div>
      ) : null}

      {/* Only where the chat shows no task sections: there the section head
          names the task (K3). */}
      {!head && agent && !furtherChat && !draft && workingOn && !tasksApply && (!taskGateOn || chatTasks.settled) && (
        <WorkingOnRow taskId={workingOn.taskId} title={workingOn.title} />
      )}

      {effectiveView === "terminal" ? (
        // Home-Balken freihalten. Die Tab-Leiste trug den Zuschlag
        // (`env(safe-area-inset-bottom)`); `mobileChromeless` nimmt sie weg,
        // und der Ersatz sitzt im Composer — den es hier gar nicht gibt.
        // Ohne diesen Rahmen liegt die unterste Terminal-Zeile unter dem
        // Balken. Betrifft auch jeden Agenten ohne Transkript, der ueber
        // `canChat` fest im Terminal steht (Hermes, Jarvis).
        //
        // Der Zuschlag sitzt hier und nicht am Chat-Container: der Composer
        // soll den Streifen bewusst MITBENUTZEN (die Pille laeuft in ihn
        // hinein), das Terminal darf es nicht.
        //
        // Gleiche Flaechenfarbe wie das Panel, sonst stuende unter dem
        // Terminal ein andersfarbiger Streifen.
        <div
          data-testid="terminal-safe-area"
          className={`flex flex-col flex-1 min-h-0 overflow-hidden pb-safe-bottom bg-[var(--color-bg-surface)] md:bg-transparent`}
        >
          {/* `agent!`: this branch only renders when `effectiveView ===
              "terminal"`, which is forced to `"chat"` whenever `head` is
              set (above) — so reaching here means `head` is falsy, and the
              function's own early return already guarantees `agent` is set
              whenever `head` is not. TypeScript cannot see that cross-
              variable guarantee on its own. */}
          <TerminalPanel key={`term-${terminalRemountTick}`} agent={agent!} />
        </div>
      ) : (
        <>
          <div className="relative flex-1 min-h-0 flex flex-col">
          <div
            ref={scrollRef}
            onScroll={handleScroll}
            // Die Geste, nicht ihre Folge: Rad, Finger und die Navigations-
            // tasten sagen eindeutig, dass der Mensch scrollt. Ein
            // ``scroll``-Ereignis allein sagt das nicht (siehe handleScroll).
            onWheel={markUserDriving}
            onTouchMove={markUserDriving}
            onKeyDown={markUserDriving}
            onPointerDown={handlePointerDown}
            onPointerMove={handlePointerMove}
            onPointerUp={handlePointerUp}
            onPointerCancel={handlePointerUp}
            className="flex-1 min-h-0 overflow-y-auto scroll-quiet flex flex-col pb-3"
          >
          {/* The top gap lives INSIDE the timeline, not on the scroller: a
              sticky task head sticks at the scroller's padding edge, and an
              8 px scroller padding let the rows passing beneath it peek out
              above the head (phone, 31.10.2026). */}
          <div ref={timelineRef} data-testid="chat-timeline" className="flex flex-col flex-1 pt-2">
            {!gateReady ? (
              <TimelineSkeleton />
            ) : merged.entries.length === 0 && stream.pendingEchoes.length === 0 ? (
              stream.loading ? (
                <TimelineSkeleton />
              ) : head ? (
                <HeadNoTranscriptFallback runId={head.run_id} reason={headMeta.reason} historyFailed={!!stream.error} />
              ) : (
                // Teaches the surface instead of reporting emptiness: a fresh
                // session genuinely has no transcript yet, and the two things
                // the operator can do about it are named.
                // A further chat that is still empty is a NEW chat ("New
                // chat" → pick): it says so, and the terminal hint does not
                // apply — the terminal shows the agent's own session.
                draft ? (
                  // The draft: the chip below already says who answers (K3);
                  // the middle only says what happens.
                  <div
                    data-testid="chat-empty-draft"
                    className="flex flex-1 flex-col items-center justify-center gap-2 px-6 text-center"
                  >
                    <MessagesSquare size={20} style={{ color: C.textDim }} aria-hidden="true" />
                    <span className="text-xs max-w-[42ch]" style={{ color: C.textMuted }}>
                      {t("newChatHint")}
                    </span>
                  </div>
                ) : (
                <div
                  data-testid={furtherChat ? "chat-empty-new" : "chat-empty"}
                  className="flex flex-1 flex-col items-center justify-center gap-1.5 px-6 text-center"
                >
                  <MessagesSquare size={20} style={{ color: C.textDim }} aria-hidden="true" />
                  <span className="text-[13px] font-medium" style={{ color: C.textSecondary }}>
                    {furtherChat ? t("newChatWith", { name: agent?.name ?? "" }) : t("noMessagesYet")}
                  </span>
                  <span className="text-[12px] max-w-[42ch]" style={{ color: C.textMuted }}>
                    {furtherChat ? t("newChatHint") : t("noMessagesHint", { name: agent?.name ?? "" })}
                  </span>
                </div>
                )
              )
            ) : (
              visibleEntries.map((entry, i) => {
                // The merge's own key: a task row can split a chat tool group,
                // and both halves would share renderChatItem's turn-uuid key.
                if (entry.kind === "chat") {
                  // Chat lines right after a task band: the chat's own session
                  // goes on here, not the task's (31.10.2026).
                  const back = i > 0 && visibleEntries[i - 1].kind === "segment";
                  return (
                    <Fragment key={entry.key}>
                      {back && <SessionDivider kind="back" />}
                      {renderChatItem(entry.item)}
                    </Fragment>
                  );
                }
                const task = taskById.get(entry.taskId);
                if (!task) return null;
                if (entry.kind === "card") {
                  const st = steps.get(entry.taskId);
                  return (
                    <TaskCard
                      key={entry.key}
                      stub={task.stub}
                      open={openCards.has(entry.taskId)}
                      onToggle={toggleCard}
                      steps={st?.state ?? null}
                      loading={!st?.state && !st?.error}
                      error={!!st?.error}
                      onRetry={retrySteps}
                      frozenAtMs={task.frozenAtMs}
                      detailLevel={detailLevel}
                    />
                  );
                }
                // A task's first segment says itself that it starts a session
                // of its own (TaskSection `SessionStart`).
                return (
                  <TaskSegment key={entry.key} entry={entry} stub={task.stub} detailLevel={detailLevel} queuedLabel={queuedLabel} />
                );
              })
            )}
            {/* The newest band is followed by the chat's own echo or live
                preview — the same session boundary as above. */}
            {visibleEntries.length > 0 && visibleEntries[visibleEntries.length - 1].kind === "segment" &&
              (stream.pendingEchoes.length > 0 || stream.preview?.source === "acp") && <SessionDivider kind="back" />}

            {/* Locally-echoed sends, always last: they are by definition the
                newest thing in the conversation, and they disappear the moment
                the transcript confirms them (useChatStream.reconcileEcho). */}
            {stream.pendingEchoes.map((echo) => (
              <ChatMessage
                key={echo.id}
                ev={{
                  kind: "message",
                  uuid: echo.id,
                  ts: new Date(echo.sentAt).toISOString(),
                  role: "user",
                  text: echo.text,
                  model: null,
                  sidechain: false,
                }}
                echoStatus={echo.status}
                harness={agent?.harness ?? null}
                headless={headlessChat}
                onWithdraw={() => handleWithdrawQueued(false)}
                onEdit={() => handleWithdrawQueued(true)}
              />
            ))}

            {/* Die laufende Antwort kommt zuletzt: sie ist die Antwort, die
                gerade entsteht — nach allem Bestaetigten und nach dem eigenen
                Echo, auf das sie antwortet. NUR aus ACP-Text-Deltas: der
                tmux-Bildschirmabgriff ("pane") zeigte Bruchstuecke, Werkzeug-
                Rahmen und den Dispatch-Prompt und ist seit 10.09.2026 nicht
                mehr Teil des Chats — die Statuszeile sagt, was laeuft. */}
            {/* Ein laufender GEDANKE ist keine Antwort (20.10.2026: minutenlanges
                Denken sah aus wie „nichts passiert"): eigene, eingeklappte
                Zeile mit Uhr und Token-Schaetzung statt der Antwort-Vorschau. */}
            {/* Die Antwort steht im Look der fertigen Nachricht da (01.12.2026):
                der Reducer setzt `preview: null` im selben Schritt, in dem die
                Antwort-Zeile ankommt — beide tauschen in EINEM Render, am
                selben Platz, in derselben Box (StreamingAnswer). */}
            {stream.preview && stream.preview.source === "acp" && (
              stream.preview.block === "thinking"
                ? <LiveThinkingRow preview={stream.preview} />
                : <StreamingAnswer text={stream.preview.text} />
            )}

            {/* The run-record summary card — only once the head has ended
                AND actually wrote one (`run.run_record`, the same boolean
                `HeadStateCard` already reads). Last in the timeline, same
                place `pendingEchoes`/`preview` claim for an agent: it is the
                newest fact about this conversation. */}
            {/* `isHeadDone`, not "not active": `needs_you` is a FINAL state
                too (it is not in `HEAD_ACTIVE_STATES`) but it is not DONE —
                the operator is still blocked on it, and the record card
                would show whatever a run writes for itself at step 0
                ("pending"/zeroed counters) as if it were the real result
                (review finding on PR #756 round 4). */}
            {head && isHeadDone(head) && head.run_record && <HeadRunRecordCard runId={head.run_id} />}
          </div>
          </div>

          {!stickToBottom && (
            <button
              type="button"
              onClick={jumpToBottom}
              className="absolute bottom-3 right-4 z-10 inline-flex items-center gap-1.5 rounded-full border px-3 py-1.5 text-[12px] font-medium transition-colors hover:bg-[var(--color-bg-hover)] focus-visible:outline-none focus-visible:ring-1"
              style={{
                background: C.bgElevated,
                borderColor: C.borderActive,
                color: C.textPrimary,
              }}
            >
              <ChevronDown size={14} aria-hidden="true" />
              <span>{t("jumpToBottom")}</span>
              {newSinceUnstick > 0 && (
                <span
                  className="rounded-full px-1.5 py-px text-[11px] tabular-nums"
                  style={{ background: C.accent, color: C.onAccent }}
                >
                  {t("newMessagesCount", { count: newSinceUnstick })}
                </span>
              )}
            </button>
          )}
          </div>

          {prompt && isAdmin && (
            <div className="px-4 md:px-5 pt-2">
              <ApprovalCard
                prompt={prompt}
                agentName={agent?.name ?? null}
                onAnswer={handleAnswer}
                onShowTerminal={() => onCenterViewChange("terminal")}
                // The voice asks for a tap; the card shows where (voice PR 4).
                attention={voiceCallActive}
              />
            </div>
          )}

          {/* The agent's todo list, pinned under the conversation (agents and
              heads alike): one line collapsed, the full list on tap. */}
          <TodoPanel todo={stream.todos} />

          {head ? (
            // No StatusLine (that line is "is the AGENT's terminal alive",
            // meaningless for a head) and no Composer at all — the footer
            // below is the one surface a head's chat shows instead.
            <HeadChatFooter
              run={head}
              transcriptFallbackQuestion={lastAssistantMessage}
              newerRunId={newerHeadRunId}
              onOpenNewerRun={onSelectHeadRun}
              onRestarted={onSelectHeadRun}
            />
          ) : earlier ? (
            // An earlier part of the chat, read from the record: nothing to
            // send into and no live state — one quiet line and the way back.
            <div
              data-testid="chat-earlier-bar"
              className="flex items-center gap-3 px-4 py-3 text-xs"
              style={{ borderTop: `1px solid ${C.borderSubtle}`, color: C.textMuted }}
            >
              <span className="flex-1 min-w-0 truncate">
                {earlierFrom ? t("jumpEarlierFrom", { date: earlierFrom }) : t("jumpEarlier")}
              </span>
              <button
                type="button"
                onClick={leaveEarlier}
                className="shrink-0 min-h-11 rounded-md px-3 font-medium transition-colors hover:bg-[var(--color-bg-hover)] focus-visible:outline-none focus-visible:ring-1"
                style={{ color: C.textPrimary }}
              >
                {t("jumpBackToLatest")}
              </button>
            </div>
          ) : (
            <>
              {/* A draft claims no state ("Ready" of what?) until the first send. */}
              {!draft && (
              <StatusLine
                state={statusState}
                connected={stream.connected}
                activity={activity}
                aliveness={aliveness}
                sending={stream.awaitingResponse}
                task={liveTask ? { taskId: liveTask.stub.taskId, title: liveTask.stub.title, deliveredAt: liveTask.stub.deliveredAt } : null}
                taskHeadVisible={taskHeadVisible}
                loading={firstStatePending}
                hasTerminal={!headlessChat}
              />
              )}
              {!isAdmin ? (
                <>
                  {/* The draft's chip stays for a viewer too: it says new
                      chats are off and still opens an agent's own chat. */}
                  {draft && <div className="px-3 pt-2 md:px-4">{draft.chip}</div>}
                  <AdminOnlyNotice compact message={t("inputAdminOnly")} />
                </>
              ) : agent && (furtherChat || draft) ? (
                // A further chat: the composer alone. Live voice and the
                // mode chip act on the agent's own chat, not this one.
                renderComposer(null)
              ) : agent ? (
                <VoiceLiveDock
                  agentId={agent.id}
                  agentName={agent.name}
                  // Delivered by MC already — only the echo, no second send.
                  onForwarded={(text, midTurn) => {
                    jumpToBottom();
                    stream.echoSent(text, midTurn);
                  }}
                  // Stopped by voice: same aftermath as the Stop button —
                  // the follow-ups the daemon held go back into the composer.
                  onStopped={handleVoiceStopped}
                  progress={voiceProgress}
                  onScreen={voiceOnScreen}
                >
                {(voiceSlot) => renderComposer(voiceSlot)}
                </VoiceLiveDock>
              ) : null}
              {/* No line under the input any more (operator 29.11.2026): the
                  model is in the composer chip, the box in its tooltip, the
                  speed in the subline under the title. */}
            </>
          )}
        </>
      )}

      {!head && (
        <DirectorySheet
          open={directoryOpen}
          onClose={() => setDirectoryOpen(false)}
          directory={directory.data}
          error={directory.isError}
        />
      )}

      {!head && (
        <ChatOptionsSheet
          open={optionsOpen}
          onClose={() => setOptionsOpen(false)}
          centerView={effectiveView}
          onCenterViewChange={onCenterViewChange}
          canChat={canChat}
          headlessChat={headlessChat}
          detailLevel={detailLevel}
          onDetailLevelChange={onDetailLevelChange}
          onOpenPanel={onOpenPanel}
          reachable={directory.data ? reachableCount(directory.data) : null}
          onOpenDirectory={() => setDirectoryOpen(true)}
        />
      )}
    </div>
    </ChatQuoteContext.Provider>
    </ChatResendContext.Provider>
    </ChatMediaContext.Provider>
    </TaskStepsRetryContext.Provider>
    </TaskStepsAgentContext.Provider>
    </ScrollAnchorContext.Provider>
    </RunningToolContext.Provider>
    </ToolOutputContext.Provider>
  );
}
