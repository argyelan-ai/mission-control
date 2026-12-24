"use client";

import { Fragment, type ReactNode, useCallback, useEffect, useId, useRef, useState } from "react";
import { useLocale, useTranslations } from "next-intl";
import { useEffortWord } from "@/lib/effortWord";
import { Brain, Square, ArrowUp, ChevronDown, Paperclip, X, FileText} from "lucide-react";
import { C, STATUS } from "@/lib/colors";
import { api } from "@/lib/api";
import { notify } from "@/lib/notify";
import {
  type ChatAttachment,
  extractErrorMessage,
  isAgentBusyError,
  isEffortSwitchFailedError,
  isEffortSwitchRejectedError,
  isInputNotSupportedError,
  isSessionOnlyEffort,
  isRankedEffort,
  type ChatCapabilities,
  type ChatModelOption,
  type ChatSlashCommand,
  type StateEvent,
  type UsageEvent,
} from "@/lib/chatTypes";
import { CLAUDE_MODELS, SLASH_COMMANDS, formatCompactTokens, type SlashCommand } from "@/lib/claudeCommands";
import { ContextPanel, cacheHitRateOf } from "./ContextPanel";
import { PopoverPortal, anchoredBoxStyle, useAnchoredPosition } from "@/lib/anchoredPopover";
import { harnessLabel } from "@/components/shared/HarnessIcon";
import { formatShare } from "@/lib/usage";
import { isStatusUnknown } from "./StatusLine";
import { chatModelId, shortModelName } from "./chatBox";
import { appendQuote } from "./chatQuote";
import { splitAttachments } from "./attachments";
import { type MentionToken, findMentionToken, insertMention } from "./composer/fileMention";
import { useChatFileSearch } from "./composer/useChatFileSearch";
import { FileMentionPalette } from "./composer/FileMentionPalette";
import type { ChatFile } from "./composer/chatFiles";

const MAX_ROWS = 8;
/** Rows of room the input holds at rest, before anything is typed. */
const MIN_ROWS = 2;
// Matches the textarea's own line-height (14px body × 1.5, rounded) so the
// auto-grow ceiling lands on a whole row instead of clipping one mid-glyph.
const LINE_HEIGHT_PX = 22;

/** Pasted plain text from this size on (UTF-8 bytes) becomes a `.txt`
 *  attachment instead of landing in the textarea. */
export const LONG_PASTE_BYTES = 32 * 1024;

export function isLongPaste(text: string): boolean {
  // Cheap exit first: a UTF-8 character is at most 4 bytes.
  if (text.length * 4 < LONG_PASTE_BYTES) return false;
  return new TextEncoder().encode(text).length >= LONG_PASTE_BYTES;
}

/** The files a paste or a drop carries. Browsers do not agree on where a
 *  file shows up: some fill `files`, some (images from other apps, some
 *  WebKit builds) expose it only as an item of kind "file". `files` wins
 *  when it is filled, so nothing is uploaded twice. */
export function transferFiles(data: Pick<DataTransfer, "files" | "items"> | null | undefined): File[] {
  if (!data) return [];
  const files = Array.from(data.files ?? []);
  if (files.length > 0) return files;
  return Array.from(data.items ?? [])
    .filter((item) => item.kind === "file")
    .map((item) => item.getAsFile())
    .filter((f): f is File => f != null);
}

/** Whether a drag carries files (and not only text or a link). */
function draggingFiles(data: DataTransfer | null | undefined): boolean {
  return Array.from(data?.types ?? []).includes("Files");
}

/** A field that handles its own paste: another input, a textarea, an editor. */
function isEditable(el: EventTarget | null): boolean {
  if (!(el instanceof HTMLElement)) return false;
  return el.isContentEditable || el.tagName === "INPUT" || el.tagName === "TEXTAREA" || el.tagName === "SELECT";
}

/** The composer is on screen — not the one in an off-screen pane the phone
 *  stack keeps mounted with `display: none`. */
function isShown(el: HTMLElement | null): boolean {
  if (!el || !el.isConnected) return false;
  if (typeof el.checkVisibility === "function") return el.checkVisibility();
  for (let node: HTMLElement | null = el; node; node = node.parentElement) {
    if (getComputedStyle(node).display === "none") return false;
  }
  return true;
}

function pastedTextFile(text: string): File {
  const stamp = new Date().toISOString().replace(/[-:]/g, "").replace(/\..*$/, "");
  return new File([text], `pasted-text-${stamp}.txt`, { type: "text/plain;charset=utf-8" });
}

// Desktop-app-style context ring — compact circular indicator instead of a
// bar, per the operator's ask to match the Claude Desktop app's look.
const RING_SIZE = 18;
const RING_STROKE = 2;
const RING_RADIUS = (RING_SIZE - RING_STROKE) / 2;
const RING_CIRCUMFERENCE = 2 * Math.PI * RING_RADIUS;

/**
 * The switchable levels, straight from the server's capability block — no
 * hardcoded list, because it differs per harness and per CLI version and the
 * backend is the same source that validates the switch.
 *
 * Returns `[]` when the agent can't switch at all (every host agent: no pane to
 * drive) or when the backend predates the field. An empty list means the chip
 * shows the level read-only instead of opening an empty picker.
 */
export function resolveEffortLevels(capabilities: ChatCapabilities | null | undefined): string[] {
  if (!capabilities?.canSwitchEffort) return [];
  return (capabilities.effortLevels ?? []).filter(
    (level): level is string => typeof level === "string" && level.trim().length > 0,
  );
}


/**
 * Why the slider is missing, in one sentence — from the backend's `effortReason`.
 *
 * The most common case is new and used to be invisible: with openclaude
 * the effort levels hang off the MODEL, not the harness. An agent on a
 * custom/local model therefore gets no slider, even though its CLI
 * knows `/effort` perfectly well. Without this sentence you only see that
 * something is missing — and look for the fault in yourself.
 */
export function effortReasonText(
  capabilities: ChatCapabilities | null | undefined,
  model: string | null | undefined,
  t: (key: string, values?: Record<string, string>) => string,
): string {
  /* The model the CLI made the statement about beats the one currently
     displayed: the effort measurement is cached, the model label
     is not. Without this precedence, after a model switch the sentence names the
     FRESH model and claims something about it that was only measured for the old
     one. */
  const measured = capabilities?.effortModel ?? model;
  switch (capabilities?.effortReason) {
    case "model_no_effort":
      return measured
        ? t("effortLockedModelNoEffort", { model: measured })
        : t("effortLockedModelNoEffortGeneric");
    case "foreign_harness":
      return t("effortLockedForeignHarness");
    /* A sealed place (ADR-110 7a): its thinking is part of its seal. */
    case "sealed_place":
      return t("effortLockedSealed");
    /* Headless agents (ACP): the state file is still missing — or it is there,
       but the harness offers no thinking level (a host bridge before its
       upstream PR). Neither is a MISSING terminal; before, both codes ended up
       in the terminal sentence below (operator finding 22.10.2026). */
    case "acp_state_missing":
      return t("effortLockedStateMissing");
    case "harness_no_effort":
      return capabilities?.effortHarness
        ? t("effortLockedHarnessNoEffort", { harness: harnessLabel(capabilities.effortHarness) })
        : t("effortLockedHarnessNoEffortGeneric");
    /* `no_pane` is also the fallback: the text names the missing
       terminal control and is thus, for older backends without a reason field,
       the only statement that does not guess. */
    case "no_pane":
    default:
      return t("effortLockedHint");
  }
}

/**
 * The palette's command list: everything the harness reports (built-ins plus
 * the agent's own skills), falling back to the short static list only while the
 * backend doesn't ship the field.
 *
 * Normalizes the leading slash instead of trusting it: the backend assembles
 * this from more than one source (CLI built-ins, skill directories), and a name
 * arriving as either `compact` or `/compact` must not produce `//compact` or a
 * row the "/"-prefix filter can never match. Entries without a usable name are
 * dropped rather than rendered as an unclickable blank.
 */
export function resolveSlashCommands(
  reported: ChatSlashCommand[] | null | undefined,
): SlashCommand[] {
  // null/undefined = older backend without the field -> static Claude list.
  // An EXPLICITLY empty array, however, is a statement: this harness (kimi,
  // omp) does not have these commands — then the palette must not promise
  // anything false (critical test pass 18.08.2026).
  if (reported == null) return SLASH_COMMANDS;
  if (reported.length === 0) return [];
  const normalized = reported
    .filter((cmd): cmd is ChatSlashCommand => typeof cmd?.name === "string" && cmd.name.trim().length > 0)
    .map((cmd) => {
      const bare = cmd.name.trim().replace(/^\/+/, "");
      return { command: `/${bare}`, description: cmd.description?.trim() || "" };
    })
    .filter((cmd) => cmd.command.length > 1);
  return normalized;
}

/** MC's own chat commands, in this order, at the top of the "/" palette —
 *  with MC's translated description instead of the harness's English text.
 *  Only those the list actually holds are lifted: a command the harness does
 *  not offer is never added here (no false promise). */
export const MC_SLASH_ORDER = ["/new", "/clear", "/model", "/compact"] as const;

export interface OrderedSlashCommands {
  mc: SlashCommand[];
  other: SlashCommand[];
}

export function orderSlashCommands(commands: SlashCommand[]): OrderedSlashCommands {
  const byName = new Map(commands.map((c) => [c.command.toLowerCase(), c]));
  const mc = MC_SLASH_ORDER.filter((name) => byName.has(name)).map((name) => ({
    command: name,
    descriptionKey: name.slice(1),
  }));
  const lifted = new Set<string>(mc.map((c) => c.command));
  return { mc, other: commands.filter((c) => !lifted.has(c.command.toLowerCase())) };
}

/** One row of the model switcher, after normalization. */
export interface ModelChoice {
  /** Sent as `/model <name>`. */
  name: string;
  label: string;
  /** `null` = the harness didn't say; the row then shows no size suffix. */
  contextWindow: number | null;
}

/**
 * The model switcher's rows, from the harness when it reports them, otherwise
 * the static list without any window sizes.
 *
 * The frontend deliberately keeps no model→window map of its own: such a map is
 * wrong the day a new model ships, and the composer's context ring already
 * learned that lesson (`contextWindow` on the usage event is backend-stamped for
 * the same reason).
 */
/** Is `option` (a reported model command) the model `current` names? ACP
 *  agents report the option provider-qualified ("mc-openai/X") while the
 *  usage event names the bare model ("X"); a match needs the whole part after
 *  a "/", never a mere suffix ("27B" is not "Qwen3.8-27B"). */
export function isSameModel(option: string, current: string | null): boolean {
  if (!current) return false;
  return option === current || option.endsWith(`/${current}`);
}

export function resolveModelOptions(
  reported: ChatModelOption[] | null | undefined,
): ModelChoice[] {
  const fallback = CLAUDE_MODELS.map((m) => ({ name: m.name, label: m.label, contextWindow: null }));
  // Same distinction as for the slash commands: missing field =
  // old backend -> fallback; explicitly empty = this harness does not know our
  // /model aliases -> offer nothing.
  if (reported == null) return fallback;
  if (reported.length === 0) return [];
  const normalized = reported
    .map((option) => {
      const name = (option.command ?? option.name ?? "").trim();
      const window = typeof option.contextWindow === "number" && option.contextWindow > 0
        ? option.contextWindow
        : null;
      return { name, label: option.label?.trim() || name, contextWindow: window };
    })
    .filter((option) => option.name.length > 0);
  return normalized;
}

type RingThreshold = "normal" | "warning" | "error";

function ringThreshold(pct: number): RingThreshold {
  if (pct >= 90) return "error";
  if (pct >= 75) return "warning";
  return "normal";
}

function ringColor(threshold: RingThreshold): string {
  if (threshold === "error") return STATUS.error;
  if (threshold === "warning") return STATUS.warning;
  return C.textDim;
}

/** A picked file, by the path the agent's reference store keeps it under. */
export interface SentFile {
  path: string;
  file: File;
}

interface ComposerProps {
  agentId: string;
  /** The further chat this composer belongs to; undefined = the agent's own chat. */
  chatId?: string;
  /** Transcript truth — never an optimistic guess of what model is active. */
  usage: UsageEvent | null;
  state: StateEvent | null;
  /** `files`: the picked files behind the text's attachment lines, by the
   *  path each was stored at — for a sender that hands them on itself (the
   *  draft of a chat in the core uploads them into that chat). */
  onSend: (text: string, files?: SentFile[]) => void;
  onStop: () => void;
  /** Whether the underlying CLI session is currently live (derived from
   *  `session.aliveness`) — distinct from `state.status`. Gates the primary
   *  button entirely: an ended session can neither be sent to nor interrupted,
   *  so it gets no button at all rather than one that fails. Defaults to
   *  `true` so a caller that hasn't wired the real value yet keeps a usable
   *  composer instead of silently losing its only control. */
  sessionLive?: boolean;
  /** Can MC read the agent's screen? Only for `cli-bridge` (Docker+tmux)
   *  does `capture_pane` deliver real text. For host-bridge agents
   *  there is no such channel: `_compute_pane_state` derives `working`/`idle` there
   *  from the turn in the transcript (not finished = `working`, up to the
   *  stale limit), so a lead agent in the middle of a long tool call
   *  reports `working`. Since 21.11.2026 this value no longer changes the button:
   *  Stop follows the state that the status line and header also show (check test,
   *  "Ready" next to Stop). Stays in the contract because ChatView still passes it along. */
  paneObservable?: boolean;
  /** Server-derived harness capabilities. Drives the effort chip: no
   *  capabilities (or `canSwitchEffort: false`) means the level is shown
   *  read-only rather than as a picker that cannot work. */
  capabilities?: ChatCapabilities | null;
  /** Text the parent wants in the box (a withdrawn steer coming back for
   *  editing). `at` makes the same text re-applicable: a new stamp = apply. */
  prefill?: { text: string; at: number; keepTyped?: boolean } | null;
  /** A reply the operator quoted (`chatQuote`): appended to the draft as a
   *  Markdown blockquote, never sent. `at` makes the same text re-applicable. */
  quote?: { text: string; at: number } | null;
  /** Live-voice mic (voice PR 1), rendered left of send/stop. `null` when
   *  the feature is off — then nothing is shown (K3). */
  voiceSlot?: ReactNode;
  /** Plan/Standard switch of a headless (ACP) agent (P3, `ModeChip`), left
   *  of the effort chip. `null`/absent = the agent reports no plan mode. */
  modeSlot?: ReactNode;
  /** A line above the input — the "New chat" draft's agent chip (P4,
   *  `AgentChip`). Absent = nothing above the pill. */
  chipSlot?: ReactNode;
  /** No model chip and no effort chip — the "New chat" draft: there is no
   *  session yet whose model or effort they could show or set (K3). */
  noEffort?: boolean;
  /** The model of the chat's pair as MC stores it (a further chat's record
   *  row, else the agent's binding) — named when the running session itself
   *  has not said which model it uses (`chatModelId`). */
  boundModel?: string | null;
  /** The box the model runs on ("Box A"), for the chip's tooltip. */
  boxName?: string | null;
  /** The chip only names the model, it offers no switch: a further chat's
   *  stream carries no model list of its own, and the Claude fallback list
   *  would type `/model …` into a session that does not know it. */
  modelReadOnly?: boolean;
  /** Overrides the default placeholder — while a task runs in this agent's
   *  chat it says where a message goes ("to the chat, not the task", D12). */
  placeholder?: string;
  /** Nothing can be sent now (a paused chat): the field keeps what is typed. */
  sendBlocked?: boolean;
}

/**
 * The input row of the Sessions Chat view: auto-growing textarea, model
 * switcher + context meter, and a "/" command palette matching the
 * Codex/Claude-Desktop pattern: anchored directly above the input, live
 * prefix-filtered as you type, ArrowUp/Down + Enter/Tab/Escape to navigate.
 * Enter sends, Shift+Enter inserts a newline. Text reaches `onSend` raw —
 * CRLF normalization already happens in `api.chat.sendText` (B1), so this
 * never touches it twice.
 *
 * The palette is a plain filtered list, not cmdk — cmdk's own filtering
 * needs a `Command.Input` living inside the `Command` tree to drive its
 * internal search state, but the real input here is the message textarea
 * itself (typing continues in place after "/", exactly like Codex/Claude
 * Desktop), which structurally can't be that descendant. Without it, cmdk's
 * `search` state simply stayed empty forever and every item was shown
 * unfiltered — the bug this component was rewritten to fix.
 */
/** Duration of the settle pulse of the effort column — must match `effort-settle` in
 *  globals.css. */
export const EFFORT_SETTLE_MS = 320;

/**
 * A 44 × 44 finger target for every input-bar button without changing how it
 * looks (DESIGN.md K11, user test 21.11.2026: 28–36 px buttons). An
 * invisible ::before of at least 44 × 44, centred on the button, takes the
 * tap; the icon and the visible chip keep their size. Written out in full
 * (not built from parts) so Tailwind sees every class.
 */
const HIT_44 =
  "relative before:absolute before:left-1/2 before:top-1/2 before:-translate-x-1/2 before:-translate-y-1/2 before:w-full before:h-full before:min-w-11 before:min-h-11 before:content-['']";
/** An upload without an answer this long is given up (a phone in a lift). */
export const UPLOAD_LIMIT_MS = 120_000;

/** The same hit area for a button handed in from outside (plan-mode chip,
 *  mic) — applied from a wrapper onto its button child. */
const SLOT_HIT_44 =
  "contents [&>button]:relative [&>button]:before:absolute [&>button]:before:left-1/2 [&>button]:before:top-1/2 [&>button]:before:-translate-x-1/2 [&>button]:before:-translate-y-1/2 [&>button]:before:w-full [&>button]:before:h-full [&>button]:before:min-w-11 [&>button]:before:min-h-11 [&>button]:before:content-['']";

export function Composer({ agentId, chatId, usage, state, onSend, onStop, sessionLive = true, capabilities = null, prefill = null, quote = null, voiceSlot = null, modeSlot = null, chipSlot = null, noEffort = false, placeholder, boundModel = null, boxName = null, modelReadOnly = false, sendBlocked = false }: ComposerProps) {
  const t = useTranslations("sessions");
  // One word per effort level, the same as the bench (round-2 Q2):
  // "High" / "Hoch" instead of the raw "high" the harness reports.
  const effortWord = useEffortWord();
  const locale = useLocale();
  const [text, setText] = useState("");
  // What the last sends carried, by path: a refused send comes back with its
  // pictures as chips again, never as raw `[Anhang: …]` lines in the field. lang-de-ok
  const sentChips = useRef(new Map<string, ChatAttachment>());
  // The picked files themselves, by the path each was stored at.
  const pickedFiles = useRef(new Map<string, File>());
  useEffect(() => {
    if (!prefill) return;
    const parsed = splitAttachments(prefill.text);
    const back = parsed.attachments.map((a) => sentChips.current.get(a.path));
    const chips = back.filter((a): a is ChatAttachment => !!a);
    // A line whose chip is not known here stays a line: nothing is lost.
    const unknown = parsed.attachments.filter((_, i) => !back[i]).map((a) => `[Anhang: ${a.path}]`); // lang-de-ok
    const words = [parsed.text.trim(), ...unknown].filter(Boolean).join("\n");
    if (chips.length) setAttachments((now) => [...chips, ...now.filter((a) => !chips.some((c) => c.path === a.path))]);
    // A refused send comes back (`keepTyped`): in front of what was typed since.
    setText((typed) => (prefill.keepTyped && typed.trim() ? (words ? `${words}\n\n${typed}` : typed) : words));
  }, [prefill]);
  const [focused, setFocused] = useState(false);
  const [modelOpen, setModelOpen] = useState(false);
  const modelBoxRef = useRef<HTMLDivElement | null>(null);
  const effortBoxRef = useRef<HTMLDivElement | null>(null);
  /* The popovers render through a portal (lib/anchoredPopover) so the chat
   * column's `overflow-hidden` can no longer cut them off. They are therefore
   * no DOM children of their chips any more: the outside-click check below
   * asks these refs as well. */
  const modelListRef = useRef<HTMLDivElement | null>(null);
  const effortPopRef = useRef<HTMLDivElement | null>(null);
  const pillRef = useRef<HTMLDivElement | null>(null);
  const paletteRef = useRef<HTMLDivElement | null>(null);
  const contextTriggerRef = useRef<HTMLButtonElement | null>(null);
  const [contextOpen, setContextOpen] = useState(false);
  const [effortOpen, setEffortOpen] = useState(false);
  /** Ties the locked chip to its reason popover (aria-controls). */
  const effortReasonId = useId();
  /** Preview position of the slider while dragging; `null` = show the
   *  real current value. Only releasing sends the switch. */
  const [draftIndex, setDraftIndex] = useState<number | null>(null);
  /** The level asked for, while the request is in flight. Never used as the
   *  chip's label — the label stays transcript truth. */
  const [pendingEffort, setPendingEffort] = useState<string | null>(null);
  // One-time settle pulse of the column after a confirmed switch (CSS
  // `effort-settle`, 320 ms). Reset by a timer instead of `onAnimationEnd`:
  // under prefers-reduced-motion no animation runs, so the
  // event would never come — and the marker would stick.
  const [effortSettled, setEffortSettled] = useState(false);
  useEffect(() => {
    if (!effortSettled) return;
    const id = setTimeout(() => setEffortSettled(false), EFFORT_SETTLE_MS);
    return () => clearTimeout(id);
  }, [effortSettled]);
  /** The level the backend last CONFIRMED — together with the
   *  usage event that applied at that moment.
   *
   *  Why it is needed (review 20.08.2026): `capabilities` comes from
   *  historyQuery.data and is only refetched on `session_changed`. A
   *  fresh session has no usage event yet, so the chip showed the
   *  persisted default — and stayed there, even after the operator
   *  had switched and the backend had verified the switch at the CLI.
   *  An idle agent may NEVER send a usage; the column then stayed
   *  wrong for the whole session, and the way back to the old value
   *  was silently swallowed by `level === currentEffort`.
   *
   *  No optimistic renaming: it is only set AFTER the 204, which the
   *  backend only gives once the CLI has written its own confirmation line.
   *  And it only wins as long as there is no NEWER usage event —
   *  that one knows the running turn and thus also the session-only levels. */
  const [confirmedEffort, setConfirmedEffort] =
    useState<{ level: string; usageAt: UsageEvent | null } | null>(null);
  /** Flips to false the first time the backend answers `input_not_supported`
   *  (host agents have no pane to drive). Only the backend knows, so the chip
   *  starts interactive and demotes itself to a labelled read-only value —
   *  better than hiding a control that works for most of the fleet. */
  const [effortSupported, setEffortSupported] = useState(true);
  const [paletteOpen, setPaletteOpen] = useState(false);
  const [paletteIndex, setPaletteIndex] = useState(0);
  /** The `@word` at the caret while the file mention list is open. */
  const [mention, setMention] = useState<MentionToken | null>(null);
  const [mentionIndex, setMentionIndex] = useState(0);
  /** The operator moved through the list with the arrow keys: Enter then
   *  takes a file even for a bare "@". */
  const [mentionPicked, setMentionPicked] = useState(false);
  /** Start of the `@word` the operator closed with Escape: it stays closed
   *  until the caret leaves that word. */
  const mentionDismissedRef = useRef<number | null>(null);
  /** Where the caret goes once a chosen file has landed in the draft. */
  const caretAtRef = useRef<number | null>(null);
  const mentionPaletteRef = useRef<HTMLDivElement | null>(null);
  const textareaRef = useRef<HTMLTextAreaElement>(null);
  /** Where the caret goes once a quote has landed in the draft. */
  const caretToEndRef = useRef(false);
  useEffect(() => {
    if (!quote || !quote.text.trim()) return;
    caretToEndRef.current = true;
    setText((draft) => appendQuote(draft, quote.text));
  }, [quote]);
  useEffect(() => {
    const at = caretAtRef.current;
    if (at == null) return;
    caretAtRef.current = null;
    const el = textareaRef.current;
    if (!el) return;
    el.focus();
    el.setSelectionRange(at, at);
  }, [text]);
  useEffect(() => {
    if (!caretToEndRef.current) return;
    caretToEndRef.current = false;
    const el = textareaRef.current;
    if (!el) return;
    el.focus();
    el.setSelectionRange(text.length, text.length);
  }, [text]);

  const isWorking = state?.status === "working";
  const hasText = text.trim().length > 0;
  /** The probe ran and could not classify the pane at all (`parse_pane_state`
   *  rule 4). "Working" is not disprovable there, so an interrupt is the
   *  truthful primary action rather than a Send that claims we know better.
   *  Deliberately NOT `!state`: a missing state event means the first probe
   *  tick hasn't landed yet, which is a loading moment, not an unreadable
   *  pane — treating it as unknown would flash a Stop on every mount. */
  const statusUnknown = isStatusUnknown(state);
  /** Empty input leaves nothing to send, so the button carries the interrupt. */
  /* Stop only while the state says "working" or is unknown — the same state
   * the status line and the header show (user test 21.11.2026: Boss read
   * "Bereit" next to a Stop). An agent whose pane cannot be read used to get
   * a Stop at rest too (operator decision 18.08.2026: a missing Stop is worse
   * than a waiting one). That need is now met by an honest state instead:
   * the backend reads a host agent's unfinished turn as "working" (silent
   * tool call, long think) until the stale limit, so Stop is there exactly
   * while the turn runs and gone when the status line says "Bereit". */
  const showStop = !hasText && (isWorking || statusUnknown);
  /* The harness ladder, shared: the ranked levels carry slider and
   * column; an entry without rank (a host bridge `default` = back to the
   * configured level) is not a point on the scale but a separate
   * button. Before, `default` was the lowest level left of `none` and
   * filled the column to 1/8. */
  const switchableLevels = resolveEffortLevels(capabilities);
  const effortLevels = switchableLevels.filter(isRankedEffort);
  const effortResetLevel = switchableLevels.find((l) => !isRankedEffort(l)) ?? null;
  /* Which level the chip shows. The usage event of the running session
   * wins (only it knows the session-only levels max/ultracode); as long as it
   * is missing — a freshly started session has none yet — the chip falls back to
   * the persisted default from settings.json, which the backend delivers in
   * capabilities.effort. If nobody knows a value, it says "auto":
   * exactly what the CLI does without an override. Before, the WHOLE chip hung on
   * usage?.effort — without usage the effort simply could not be switched
   * (operator finding 18.08.2026). */
  /* Close popovers like everywhere else in the system: click outside or
   * Escape. Before, the model dropdown and effort slider stayed open until you
   * hit the chip again (critical test pass 18.08.2026). Escape
   * also discards the slider's drag preview, so that the subsequent
   * blur commit sends nothing unintended (null draftIndex first). */
  useEffect(() => {
    if (!modelOpen && !effortOpen) return;
    const onPointerDown = (e: PointerEvent) => {
      const t = e.target as Node;
      if (
        modelBoxRef.current?.contains(t) ||
        effortBoxRef.current?.contains(t) ||
        modelListRef.current?.contains(t) ||
        effortPopRef.current?.contains(t)
      )
        return;
      setDraftIndex(null);
      setModelOpen(false);
      setEffortOpen(false);
    };
    const onKeyDown = (e: KeyboardEvent) => {
      if (e.key !== "Escape") return;
      setDraftIndex(null);
      setModelOpen(false);
      setEffortOpen(false);
    };
    document.addEventListener("pointerdown", onPointerDown);
    document.addEventListener("keydown", onKeyDown);
    return () => {
      document.removeEventListener("pointerdown", onPointerDown);
      document.removeEventListener("keydown", onKeyDown);
    };
  }, [modelOpen, effortOpen]);

  /* Order of truth: a usage event that came AFTER our last
   * confirmation > our own confirmed level > the persisted
   * default from settings.json. `usageAt` records which usage applied at the
   * confirmation; if another one arrives, it is the newer knowledge. */
  const confirmedIsNewest = confirmedEffort != null && confirmedEffort.usageAt === usage;
  /* Exception `effortLive` (omp): capabilities.effort comes from the status line
   * of the RUNNING session and is newer than the last usage, which after a
   * Shift+Tab switch still describes the previous turn. */
  const currentEffort =
    (confirmedIsNewest ? confirmedEffort!.level : null) ??
    (capabilities?.effortLive ? capabilities.effort : null) ??
    usage?.effort ??
    capabilities?.effort ??
    null;

  /* The agent in the composer can change without the component being
   * remounted — a confirmation for the previous agent must then
   * not stick around. */
  useEffect(() => {
    setConfirmedEffort(null);
  }, [agentId]);

  /* Slider position: while dragging the preview, otherwise the current
   * value. If the agent does not know a level yet (fresh session, no usage), the
   * slider sits on the first one — what actually applies is still displayed. */
  const currentEffortIndex = currentEffort ? effortLevels.indexOf(currentEffort) : -1;
  const sliderIndex = draftIndex ?? (currentEffortIndex >= 0 ? currentEffortIndex : 0);
  /* What is shown under the slider. If the agent reports an entry without rank
   * (a host bridge `default` = configured level), the thumb rests on the
   * first level, but the label must not claim "none". While
   * dragging it shows the preview level again. */
  const sliderLabel =
    draftIndex == null && currentEffort != null && !isRankedEffort(currentEffort)
      ? currentEffort
      : effortLevels[sliderIndex];

  /* Fill level of the column in the brain button: share of the current level in the
   * harness's level ladder. +1, so that even "low" is visibly filled —
   * an empty column is reserved for "unknown/auto". */
  /* Ladder for display ONLY — independent of switching permission. resolveEffortLevels
   * deliberately gates on canSwitchEffort (the slider may only offer what can be switched);
   * the column of the read-only chip needs the ladder anyway. */
  const displayLevels = (capabilities?.effortLevels ?? [])
    .map((l) => l.trim())
    .filter((l) => l.length > 0 && isRankedEffort(l));
  const staticFillPct = (() => {
    const idx = currentEffort ? displayLevels.indexOf(currentEffort) : -1;
    return idx >= 0 && displayLevels.length > 0 ? ((idx + 1) / displayLevels.length) * 100 : 0;
  })();

  const effortFillPct =
    currentEffortIndex >= 0 && effortLevels.length > 0
      ? ((currentEffortIndex + 1) / effortLevels.length) * 100
      : 0;

  const commitSlider = () => {
    if (draftIndex == null) return;
    const level = effortLevels[draftIndex];
    setDraftIndex(null);
    if (level) selectEffort(level);
  };
  const orderedSlash = orderSlashCommands(resolveSlashCommands(capabilities?.slashCommands));
  // One flat list in display order, so keyboard index and rows always agree.
  const slashCommands = [...orderedSlash.mc, ...orderedSlash.other];
  const modelOptions = modelReadOnly ? [] : resolveModelOptions(capabilities?.modelOptions);

  // Palette is only ever "/<query>" with no space yet — once a space lands,
  // the user has moved on to arguments and the palette has no business
  // staying up. The query itself (everything after "/") drives the filter.
  const isSlashToken = text.startsWith("/") && !text.includes(" ");
  const paletteQuery = isSlashToken ? text.slice(1).toLowerCase() : "";
  const filteredCommands = isSlashToken
    ? slashCommands.filter((cmd) => cmd.command.slice(1).toLowerCase().startsWith(paletteQuery))
    : [];
  const paletteVisible = paletteOpen && filteredCommands.length > 0;
  // First row of the "more" group (harness commands) inside the filtered list:
  // it gets a small group heading when MC's own commands sit above it.
  const mcNames = new Set(orderedSlash.mc.map((c) => c.command));
  const firstOtherIndex = filteredCommands.findIndex((c) => !mcNames.has(c.command));
  const otherHasRawText = filteredCommands.some((c) => !mcNames.has(c.command) && !c.descriptionKey && c.description);
  const highlightedIndex = Math.min(paletteIndex, Math.max(filteredCommands.length - 1, 0));

  // "@" file mention: the files of the chat's working folder, searched with
  // the word after the "@". Only the path lands in the draft — the harness
  // works in that folder and reads the file itself; nothing is attached.
  const {
    files: mentionFiles,
    status: mentionStatus,
    truncated: mentionTruncated,
    answeredQuery: mentionAnswered,
  } = useChatFileSearch(
    agentId,
    mention ? mention.query : null,
  );
  const mentionVisible = mention !== null && !paletteVisible;
  const mentionHighlight = Math.min(mentionIndex, Math.max(mentionFiles.length - 1, 0));

  function syncMention(el: HTMLTextAreaElement) {
    const caret = el.selectionStart ?? el.value.length;
    const token = el.selectionEnd === caret ? findMentionToken(el.value, caret) : null;
    if (!token || token.start !== mentionDismissedRef.current) mentionDismissedRef.current = null;
    const next = token && mentionDismissedRef.current === null ? token : null;
    // A new word or a new search starts again at the top of the list.
    if (next?.query !== mention?.query || next?.start !== mention?.start) {
      setMentionIndex(0);
      setMentionPicked(false);
    }
    setMention(next);
  }

  function selectMention(file: ChatFile) {
    if (!mention) return;
    const out = insertMention(text, mention, file.path);
    setMention(null);
    caretAtRef.current = out.caret;
    setText(out.text);
  }

  useEffect(() => {
    const el = textareaRef.current;
    if (!el) return;
    const previous = el.style.height;
    el.style.height = "auto";
    // A hidden element measures 0 (the mobile stack keeps the non-visible
    // screen mounted with `display: none`). Writing that back would pin the
    // input to its padding height forever, since this effect only re-runs on
    // `text`. Leaving it at the natural rows=1 height is correct until it is
    // measurable again.
    if (el.scrollHeight === 0) {
      el.style.height = previous;
      return;
    }
    const maxHeight = MAX_ROWS * LINE_HEIGHT_PX;
    el.style.height = `${Math.min(el.scrollHeight, maxHeight)}px`;
  }, [text]);

  // ── Attachments ─────────────────────────────────────────────────────────
  //
  // The path is deliberately simple: upload the file, get an absolute path back, append the path to
  // the message — the CLI reads the file itself. No new
  // protocol, no image encoding in the prompt.
  //
  // Uploading happens IMMEDIATELY on attach, not only on send: otherwise
  // after typing you face a wait whose reason you
  // cannot see, and a failure would come exactly when you can
  // least use it.
  const [attachments, setAttachments] = useState<ChatAttachment[]>([]);
  const [uploading, setUploading] = useState(0);
  const uploadingWords = uploading === 1 ? t("attachmentUploadingOne") : t("attachmentUploadingMany", { count: uploading });
  const uploadingId = useId();
  const [dragging, setDragging] = useState(false);
  const fileInputRef = useRef<HTMLInputElement>(null);

  // The uploads on their way, each batch with its own way out: the "x" at
  // the uploading line gives them up, and one without an answer for
  // UPLOAD_LIMIT_MS is given up by itself — a hanging upload never locks the
  // send for good. What was typed and the tiles already in stay.
  const uploadBatches = useRef(new Set<AbortController>());
  const addFiles = useCallback(
    async (files: File[]) => {
      if (files.length === 0) return;
      const batch = new AbortController();
      uploadBatches.current.add(batch);
      setUploading((n) => n + files.length);
      for (const file of files) {
        if (batch.signal.aborted) {
          setUploading((n) => Math.max(0, n - 1));
          continue;
        }
        const one = new AbortController();
        let timedOut = false;
        const timer = setTimeout(() => {
          timedOut = true;
          one.abort();
        }, UPLOAD_LIMIT_MS);
        const giveUp = () => one.abort();
        batch.signal.addEventListener("abort", giveUp);
        // Ends at the abort even if the request itself never notices it.
        const gone = new Promise<never>((_, reject) =>
          one.signal.addEventListener("abort", () => reject(new Error("upload given up")), { once: true }),
        );
        try {
          const stored = await Promise.race([api.chat.uploadAttachment(agentId, file, one.signal), gone]);
          pickedFiles.current.set(stored.path, file);
          setAttachments((prev) => [...prev, stored]);
        } catch (err) {
          // Given up by the person: nothing to say. Given up by the limit:
          // the words for a failed upload. Else visible, not silent: "too
          // large" is the one rejection that nobody could see when selecting.
          if (timedOut) notify.error(t("attachmentFailed"));
          else if (!batch.signal.aborted) notify.error(err instanceof Error ? err.message : t("attachmentFailed"));
        } finally {
          clearTimeout(timer);
          batch.signal.removeEventListener("abort", giveUp);
          setUploading((n) => Math.max(0, n - 1));
        }
      }
      uploadBatches.current.delete(batch);
    },
    [agentId, t],
  );
  const stopUploads = () => {
    for (const batch of uploadBatches.current) batch.abort();
  };
  // Leaving the chat gives up what is still on its way.
  useEffect(() => {
    const batches = uploadBatches.current;
    return () => batches.forEach((b) => b.abort());
  }, []);

  function handlePaste(e: React.ClipboardEvent<HTMLTextAreaElement>) {
    // The operator's real flow: Cmd+Shift+4, then Cmd+V into the field. Only when files
    // are actually in the clipboard — otherwise normal text
    // pasting would be left by the wayside.
    const files = transferFiles(e.clipboardData);
    if (files.length > 0) {
      e.preventDefault();
      void addFiles(files);
      return;
    }
    // A very long text (log, whole file) does not belong in the input field:
    // it blows up the rows and otherwise travels along invisibly. It becomes an
    // attachment — the same path as a chosen file.
    const pasted = e.clipboardData?.getData("text/plain") ?? "";
    if (!isLongPaste(pasted)) return;
    e.preventDefault();
    void addFiles([pastedTextFile(pasted)]);
    notify.info(t("pastedAsFile"));
  }

  function handleDrop(e: React.DragEvent) {
    const files = transferFiles(e.dataTransfer);
    setDragging(false);
    if (files.length === 0) return;
    e.preventDefault();
    void addFiles(files);
  }

  function handleDragOver(e: React.DragEvent) {
    if (!draggingFiles(e.dataTransfer)) return;
    e.preventDefault();
    setDragging(true);
  }

  // The whole chat is the target, not only the pill. A file pasted while the
  // focus sits elsewhere (Cmd+V after clicking or selecting in the chat) did
  // nothing, and a file dropped beside the small pill made the browser open
  // it — the PWA left the app. Both now land in the same `addFiles` as the
  // paperclip. Whatever another field or drop target already handled
  // (`defaultPrevented`) or a plain-text paste stays untouched.
  useEffect(() => {
    const onPaste = (e: ClipboardEvent) => {
      if (e.defaultPrevented || isEditable(e.target) || !isShown(pillRef.current)) return;
      const files = transferFiles(e.clipboardData);
      if (files.length === 0) return;
      e.preventDefault();
      void addFiles(files);
    };
    const onDragOver = (e: DragEvent) => {
      if (e.defaultPrevented || !draggingFiles(e.dataTransfer) || !isShown(pillRef.current)) return;
      e.preventDefault();
      setDragging(true);
    };
    const onDragLeave = (e: DragEvent) => {
      // Left the window (no element to enter): the frame goes back to rest.
      if (e.relatedTarget == null) setDragging(false);
    };
    const onDrop = (e: DragEvent) => {
      setDragging(false);
      if (e.defaultPrevented || !isShown(pillRef.current)) return;
      const files = transferFiles(e.dataTransfer);
      if (files.length === 0) return;
      e.preventDefault();
      void addFiles(files);
    };
    document.addEventListener("paste", onPaste);
    document.addEventListener("dragover", onDragOver);
    document.addEventListener("dragleave", onDragLeave);
    document.addEventListener("drop", onDrop);
    return () => {
      document.removeEventListener("paste", onPaste);
      document.removeEventListener("dragover", onDragOver);
      document.removeEventListener("dragleave", onDragLeave);
      document.removeEventListener("drop", onDrop);
    };
  }, [addFiles]);

  function removeAttachment(path: string) {
    // Only remove from the composer — the file on disk stays put.
    // A delete call here would remove a file that an already
    // sent message may still reference. It belongs to the agent and
    // disappears with it (`delete_references_for(agent_id=…)`).
    setAttachments((prev) => prev.filter((a) => a.path !== path));
  }

  function send() {
    if (sendBlocked) return;
    // A file still on its way would be left behind (its tile lands after the
    // message went, into nothing): the send waits until every upload is in.
    if (uploading > 0) return;
    // An attachment alone is a full message ("look at this") —
    // text is then not needed.
    if (text.trim().length === 0 && attachments.length === 0) return;
    const lines = attachments.map((a) => `[Anhang: ${a.path}]`);
    const typed = text.trim();
    // Docker agents get one-line text as typed keys. A message that ends in
    // "@path" would leave the harness's own @ suggestions open, and the Enter
    // after it could pick one instead of sending — a space closes them first.
    const tail = lines.length === 0 && /(^|\s)@\S+$/.test(typed) ? " " : "";
    const body = [typed + tail, ...lines].filter(Boolean).join("\n");
    attachments.forEach((a) => sentChips.current.set(a.path, a));
    const files = attachments.flatMap((a) => {
      const file = pickedFiles.current.get(a.path);
      return file ? [{ path: a.path, file }] : [];
    });
    // Without files the call stays as it always was: the text alone.
    if (files.length) onSend(body, files);
    else onSend(body);
    setMention(null);
    setText("");
    setAttachments([]);
  }

  function handleKeyDown(e: React.KeyboardEvent<HTMLTextAreaElement>) {
    if (mentionVisible) {
      const n = mentionFiles.length;
      if (e.key === "ArrowDown" && n > 0) {
        e.preventDefault();
        setMentionPicked(true);
        setMentionIndex((i) => Math.min(i + 1, n - 1));
        return;
      }
      if (e.key === "ArrowUp" && n > 0) {
        e.preventDefault();
        setMentionPicked(true);
        setMentionIndex((i) => Math.max(i - 1, 0));
        return;
      }
      if ((e.key === "Enter" || e.key === "Tab") && !e.shiftKey) {
        if (mentionAnswered !== mention.query) {
          // The list on screen answers an older search (the new one is still
          // on its way): taking a file from it would insert the wrong one,
          // and sending would cut the mention off. Wait for the answer.
          e.preventDefault();
          return;
        }
        if (n > 0 && (mention.query !== "" || mentionPicked)) {
          // The highlighted file wins over sending — like the slash palette.
          // A bare "@" ("meet @") only when the operator picked with the arrows.
          e.preventDefault();
          selectMention(mentionFiles[mentionHighlight]);
          return;
        }
      }
      if (e.key === "Escape") {
        // Closes the list only; the typed "@…" stays.
        e.preventDefault();
        mentionDismissedRef.current = mention.start;
        setMention(null);
        return;
      }
    }
    if (paletteVisible) {
      if (e.key === "ArrowDown") {
        e.preventDefault();
        setPaletteIndex((i) => Math.min(i + 1, filteredCommands.length - 1));
        return;
      }
      if (e.key === "ArrowUp") {
        e.preventDefault();
        setPaletteIndex((i) => Math.max(i - 1, 0));
        return;
      }
      if (e.key === "Enter" || e.key === "Tab") {
        // Must NOT send/insert a tab while the palette is driving the
        // textarea — the highlighted command wins over both defaults.
        e.preventDefault();
        selectCommand(filteredCommands[highlightedIndex].command);
        return;
      }
      if (e.key === "Escape") {
        // Closes the palette only — the "/…" text the user typed stays put.
        e.preventDefault();
        setPaletteOpen(false);
        return;
      }
    }

    if (e.key === "Enter" && !e.shiftKey) {
      e.preventDefault();
      send();
    }
  }

  function handleChange(e: React.ChangeEvent<HTMLTextAreaElement>) {
    const value = e.target.value;
    setText(value);
    syncMention(e.target);
    if (value.startsWith("/") && !value.includes(" ")) {
      const query = value.slice(1).toLowerCase();
      const hasMatch = slashCommands.some((cmd) => cmd.command.slice(1).toLowerCase().startsWith(query));
      // Highlight resets to the first match on every keystroke — an empty
      // result closes the palette entirely rather than showing "no matches".
      setPaletteOpen(hasMatch);
      setPaletteIndex(0);
    } else if (paletteOpen) {
      setPaletteOpen(false);
    }
  }

  function selectModel(name: string) {
    onSend(`/model ${name}`);
    setModelOpen(false);
  }

  async function selectEffort(level: string) {
    setEffortOpen(false);
    if (level === currentEffort) return;
    setPendingEffort(level);
    try {
      // The chat id only for a further chat: the agent's own chat keeps its call.
      const chatArg: [] | [string] = chatId ? [chatId] : [];
      await api.chat.setEffort(agentId, level, ...chatArg);
      // No optimistic renaming — but a CONFIRMED one is not a
      // claim: the backend only answers 204 after it has read the CLI's own
      // confirmation line. Until a newer
      // usage event says otherwise, this is the most honest number
      // we have (see confirmedEffort).
      setConfirmedEffort({ level, usageAt: usage });
      setEffortSettled(true);
    } catch (err) {
      if (isInputNotSupportedError(err)) {
        setEffortSupported(false);
      } else if (isAgentBusyError(err)) {
        // The backend refuses mid-turn rather than interrupting the agent
        // (its own preflight). Nothing failed — the moment was wrong — so this
        // is an info, not the red persistent toast a real failure gets.
        notify.info(t("effortAgentBusy"));
      } else if (isEffortSwitchRejectedError(err)) {
        // The CLI said no AND said why. Passing its own words through beats any
        // wording of ours: it names the actual constraint (a level the current
        // model doesn't support, for instance), which a generic failure hides.
        const reason = extractErrorMessage(err);
        notify.error(reason ? t("effortRejectedReason", { reason }) : t("effortRejected"));
      } else if (isEffortSwitchFailedError(err)) {
        notify.error(t("effortUnconfirmed"));
      } else {
        notify.error(t("effortFailed"));
      }
    } finally {
      setPendingEffort(null);
    }
  }

  function selectCommand(command: string) {
    setPaletteOpen(false);
    setText(`${command} `);
    textareaRef.current?.focus();
  }

  /* Model label: running session > persisted default from settings.json
   * (capabilities.model) > "—". Same chain as for effort — before, every
   * fresh session showed "—", although the model had long been settled (operator
   * finding 18.08.2026). If a short alias ("sonnet") is there, we show the
   * label of the matching dropdown entry ("Sonnet"); a full ID stays
   * verbatim. Behind it the pair as MC knows it (`boundModel`): a
   * further chat has no session facts, the chip said "—" there
   * (operator finding 29.11.2026). */
  const currentModel = chatModelId({ usageModel: usage?.model, capabilitiesModel: capabilities?.model, chatModel: boundModel });
  // Short and whole (user test 21.11.2026): no provider path, no build date.
  const modelLabel = currentModel
    ? shortModelName(modelOptions.find((m) => isSameModel(m.name, currentModel))?.label ?? currentModel) ?? currentModel
    : "—";
  // Full id, and the box it runs on (the line that named the box is gone).
  const modelTitle = [currentModel ?? modelLabel, boxName].filter(Boolean).join(" · ");
  // Backend-stamped, never a frontend model→window guess (see claudeCommands.ts).
  const win = usage?.contextWindow;
  const hasWin = typeof win === "number" && win > 0;

  // CLI ground truth wins when the backend has it; otherwise fall back to
  // our own tokens/window estimate; otherwise there's nothing honest to show.
  const hasCliPct = typeof usage?.usedPct === "number";
  const fallbackPct =
    usage && hasWin ? Math.min((usage.inputTokens / win) * 100, 100) : null;
  const pct = hasCliPct ? (usage!.usedPct as number) : fallbackPct;
  const pctSource: "cli" | "estimate" | null = hasCliPct
    ? usage?.source === "estimate"
      ? "estimate"
      : "cli"
    : fallbackPct != null
      ? "estimate"
      : null;

  const ringThresholdValue = pct != null ? ringThreshold(pct) : "normal";
  const ringStrokeColor = ringColor(ringThresholdValue);
  const ringOffset =
    pct != null ? RING_CIRCUMFERENCE * (1 - Math.min(Math.max(pct, 0), 100) / 100) : RING_CIRCUMFERENCE;

  const tokenDetail =
    usage && hasWin
      ? t("contextTokensUsed", {
          used: formatCompactTokens(usage.inputTokens),
          win: formatCompactTokens(win),
        })
      : "";
  // "CLI" is the same word in both languages and therefore stays a literal —
  // only the alternative to it is translated.
  const sourceLabel = pctSource === "estimate" ? t("contextSourceEstimate") : "CLI";
  // Prompt cache hit rate for the latest turn — the figure that matters most
  // for the local GLM (omp), where ~90% of prompt tokens come from cache.
  // Left out entirely when the harness has no breakdown (ADR-nothing-fake).
  const cacheRate = usage?.cacheHitRate ?? cacheHitRateOf(usage?.components);
  const cacheHint = cacheRate != null ? t("contextRingCacheHint", { rate: formatShare(cacheRate, locale) ?? "" }) : "";
  const ringTitle =
    pct != null
      ? t("contextRingTooltip", { detail: tokenDetail, source: sourceLabel }) + cacheHint
      : undefined;

  // Fixed coordinates for the portaled popovers. The palette spans the pill
  // (the input) with the old 320 px floor; the model list starts at its chip;
  // effort menu and reason end at the effort chip's right edge.
  const paletteStyle = useAnchoredPosition(paletteVisible, pillRef, paletteRef, { matchWidth: true, minWidth: 320 });
  const mentionStyle = useAnchoredPosition(mentionVisible, pillRef, mentionPaletteRef, { matchWidth: true });
  const modelListStyle = useAnchoredPosition(modelOpen && modelOptions.length > 0, modelBoxRef, modelListRef, {
    offset: 6,
  });
  const effortPopStyle = useAnchoredPosition(effortOpen, effortBoxRef, effortPopRef, { align: "end", offset: 6 });

  return (
    <div
      data-testid={`composer-${agentId}`}
      // The composer is the app's own floor, not a strip bolted to the
      // timeline: no top border, the pill inside carries the edge.
      //
      // (This used to say "No safe-area padding here — the app's bottom tab
      // bar already owns env(safe-area-inset-bottom)". That no longer applies:
      // the bottom tab bar has not existed since 04.12.2026, so
      // there is nothing left that owns the strip.)
      //
      // pb-safe-bottom (phone only): iOS reserves ~34 px at the bottom for the
      // home indicator. Before, the composer ended ABOVE it and the strip
      // was dead space. Now the container carries the extra padding, the
      // pill runs with its rounding right up to the edge instead of floating above it
      // (operator request 19.08.2026, iPhone 15). The padding
      // deliberately sits on the container and not on the pill — otherwise the
      // pill itself would get taller instead of moving closer to the edge.
      className="relative px-3 pt-2 pb-safe-bottom md:pb-4 md:px-4"
    >
      {paletteVisible && (
        <PopoverPortal>
        <div
          ref={paletteRef}
          data-testid="slash-palette"
          // Anchored directly above the input (the pill), same width as the
          // pill with a 320 px floor, through a portal with fixed
          // coordinates (lib/anchoredPopover) — inside the chat column it was
          // cut off by the column's `overflow-hidden`.
          //
          // `position: "fixed"` is set INLINE (anchoredBoxStyle), not via a
          // Tailwind class: `.corner-ticks` in globals.css sets
          // `position: relative` unlayered (plain CSS, not `@layer
          // utilities`), which beats Tailwind v4's own position utilities
          // under CSS cascade-layer rules regardless of source order —
          // that once made the palette render detached mid-screen. Inline
          // style always wins, so this can't regress again.
          className="rounded-md overflow-hidden corner-ticks z-50"
          style={{
            ...anchoredBoxStyle(paletteStyle),
            backgroundColor: C.bgElevated,
            border: `1px solid ${C.border}`,
            boxShadow: "var(--shadow-elevated)",
          }}
        >
          <div className="max-h-72 overflow-y-auto p-1.5">
            {filteredCommands.map((cmd, i) => (
              <Fragment key={cmd.command}>
                {i === firstOtherIndex && i > 0 && (
                  <div
                    data-testid="slash-group-more"
                    className="px-2 pt-2 pb-1 text-xs font-medium"
                    style={{ color: C.textMuted }}
                  >
                    {otherHasRawText ? t("slashGroupMoreRaw") : t("slashGroupMore")}
                  </div>
                )}
                {/* Rows are a full finger target (44 px); the command stays
                    mono (a machine value), the description is normal type. */}
                <button
                  type="button"
                  data-testid={`slash-item-${cmd.command}`}
                  data-highlighted={i === highlightedIndex}
                  onMouseEnter={() => setPaletteIndex(i)}
                  onClick={() => selectCommand(cmd.command)}
                  className="w-full flex items-center gap-2 px-2 min-h-touch rounded-sm text-sm cursor-pointer text-left"
                  style={{
                    backgroundColor: i === highlightedIndex ? C.accentSubtle : "transparent",
                  }}
                >
                  <span className="font-mono shrink-0" style={{ color: C.accent }}>{cmd.command}</span>
                  <span className="text-xs min-w-0 truncate" style={{ color: C.textMuted }}>
                    {cmd.descriptionKey ? t(`slashCommands.${cmd.descriptionKey}`) : cmd.description}
                  </span>
                </button>
              </Fragment>
            ))}
          </div>
        </div>
        </PopoverPortal>
      )}

      {mentionVisible && (
        <FileMentionPalette
          paletteRef={mentionPaletteRef}
          style={anchoredBoxStyle(mentionStyle)}
          files={mentionFiles}
          status={mentionStatus}
          truncated={mentionTruncated}
          highlightedIndex={mentionHighlight}
          onHover={setMentionIndex}
          onSelect={selectMention}
        />
      )}

      {/* The pill: one container holding the input and its controls, so the
          whole thing reads as a single field instead of a toolbar sitting
          under a textarea. Radius is the system cap (10px, --radius-xl).
          The white frame the operator saw was NOT this component's own ring —
          measured live: globals.css draws `outline: 2px solid #EBEBDE` with a
          2px offset on every `:focus-visible` element, and a textarea matches
          that pseudo-class even on a plain mouse click. So a near-white,
          offset, 2px halo appeared just inside the pill on every keystroke
          session. Removing only the local accent border would have left it.
          Now: that outline is suppressed here, and focus is carried by the
          pill's own frame stepping to a neutral grey (text-muted, 4.6:1
          against the pill — perceivable per WCAG 2.4.11 without being a halo,
          and unmistakably grey rather than white). */}
      {chipSlot}

      <div
        ref={pillRef}
        data-testid="composer-dropzone"
        data-dragging={dragging}
        onDragOver={handleDragOver}
        onDragLeave={() => setDragging(false)}
        onDrop={handleDrop}
        className="flex flex-col transition-colors relative"
        // One step above the island tone: the panel is bg-surface, so the
        // control lifts to bg-elevated rather than sinking into it.
        style={{
          backgroundColor: C.bgElevated,
          borderRadius: "var(--radius-xl)",
          // While dragging, the same frame takes on the accent colour — no
          // additional overlay that would cover the pill and
          // flicker on release. The pill ITSELF is the target, and it says so.
          border: `1px solid ${dragging ? C.accent : focused ? C.textMuted : C.border}`,
        }}
      >
        {(attachments.length > 0 || uploading > 0) && (
          /* Tiles above the text field, inside the pill: the attachment
             visibly belongs to the message being written — not
             in a separate bar next to it. */
          <div className="flex flex-wrap gap-1.5 px-3 pt-3">
            {attachments.map((a) => (
              <div
                key={a.path}
                data-testid="attachment-tile"
                className="group flex items-center gap-1.5 pl-1.5 pr-1 py-1 rounded-lg max-w-[200px]"
                style={{ backgroundColor: C.bgHover, border: `1px solid ${C.border}` }}
              >
                {a.isImage ? (
                  <span
                    aria-hidden
                    className="w-6 h-6 rounded-sm shrink-0 flex items-center justify-center text-[10px]"
                    style={{ backgroundColor: C.accentSubtle, color: C.accent }}
                  >
                    IMG
                  </span>
                ) : (
                  <FileText size={14} className="shrink-0" style={{ color: C.textMuted }} />
                )}
                <span className="text-[11px] truncate min-w-0" style={{ color: C.textPrimary }}>
                  {a.name}
                </span>
                <button
                  type="button"
                  onClick={() => removeAttachment(a.path)}
                  aria-label={t("removeAttachment", { name: a.name })}
                  className="shrink-0 w-5 h-5 flex items-center justify-center rounded-sm cursor-pointer"
                  style={{ color: C.textMuted }}
                >
                  <X size={12} />
                </button>
              </div>
            ))}
            {uploading > 0 && (
              <div
                data-testid="attachment-uploading"
                className="flex items-center gap-1 pl-2 pr-1 py-1 rounded-lg text-[11px]"
                style={{ backgroundColor: C.bgHover, color: C.textMuted }}
              >
                <span id={uploadingId}>{uploadingWords}</span>
                <button
                  type="button"
                  onClick={stopUploads}
                  aria-label={t("attachmentUploadCancel")}
                  title={t("attachmentUploadCancel")}
                  data-testid="attachment-upload-cancel"
                  className={`${HIT_44} shrink-0 w-5 h-5 flex items-center justify-center rounded-sm cursor-pointer`}
                  style={{ color: C.textMuted }}
                >
                  <X size={12} />
                </button>
              </div>
            )}
          </div>
        )}
        <textarea
          ref={textareaRef}
          value={text}
          onChange={handleChange}
          onKeyDown={handleKeyDown}
          onPaste={handlePaste}
          onSelect={(e) => syncMention(e.currentTarget)}
          onFocus={() => setFocused(true)}
          onBlur={() => {
            setFocused(false);
            // Choosing a file keeps the focus (the list swallows pointer-down),
            // so a blur means the operator went elsewhere.
            setMention(null);
          }}
          rows={1}
          placeholder={placeholder ?? t("messagePlaceholder")}
          // 16px on mobile is not a taste call: anything smaller makes iOS
          // Safari zoom the viewport on focus. The placeholder and caret are
          // themed explicitly — the browser's own placeholder (50% alpha of
          // the text colour) lands under 4.5:1 on this background.
          className="w-full resize-none bg-transparent outline-none focus-visible:outline-none px-3.5 pt-3.5 text-[16px] md:text-[14px] leading-[1.5] placeholder:text-[var(--color-text-muted)]"
          style={{
            color: C.textPrimary,
            caretColor: C.accent,
            // INLINE, not a utility class: globals.css's `:where(…):focus-visible`
            // rule is unlayered plain CSS, and unlayered CSS beats Tailwind's
            // `@layer utilities` no matter the specificity — the same cascade-
            // layer trap the slash palette hit with `position: absolute` (see
            // its comment above). `focus-visible:outline-none` was silently
            // ignored; only an inline value wins. Measured, not assumed.
            outline: "none",
            // Two lines of room at rest, not one: a one-line slot made a
            // multi-sentence instruction feel like the wrong place to write it.
            // Auto-grow is unaffected — it only ever sets a height ABOVE this
            // floor, and `min-height` wins whenever the content is shorter.
            minHeight: MIN_ROWS * LINE_HEIGHT_PX,
            maxHeight: MAX_ROWS * LINE_HEIGHT_PX,
          }}
        />

        <div className="flex items-center gap-1.5 px-2.5 pb-2.5 pt-1.5">
          {/* Attach — far left, icon only. The spot where WhatsApp,
              Slack and the Claude app have it (operator decision
              19.08.2026, reference screenshot): you don't search for it there, you
              just reach for it.

              NO `accept` filter and NO `capture`: both cut off paths on
              the phone. Without them iOS itself shows the choice
              "Photo library · Take photo · Choose file" — one button, all
              three cases. And every file type is allowed anyway; whether the
              agent reads it is its business, not the UI's promise. */}
          <input
            ref={fileInputRef}
            data-testid="attachment-input"
            type="file"
            multiple
            className="hidden"
            onChange={(e) => {
              void addFiles(Array.from(e.target.files ?? []));
              // Reset, otherwise the same file does not trigger a
              // change event the second time.
              e.target.value = "";
            }}
          />
          <button
            type="button"
            onClick={() => fileInputRef.current?.click()}
            aria-label={t("attachFile")}
            title={t("attachFile")}
            className={`${HIT_44} shrink-0 flex items-center justify-center w-7 h-7 rounded-lg cursor-pointer transition-colors hover:bg-[var(--color-bg-hover)]`}
            style={{ color: C.textSecondary }}
          >
            <Paperclip size={15} />
          </button>
          {/* min-w-0: the model chip is the one element of this row that may
              shrink. The name is short first (`shortModelName`, user test
              21.11.2026: "DeepS…"), so it is whole whenever the row has room;
              with mode chip, effort, mic and a long local model name on a
              390 px phone it cuts instead of pushing Send off the screen. */}
          {!noEffort && (
          <div className="relative min-w-0 max-w-40" ref={modelBoxRef}>
            {modelOptions.length === 0 ? (
              /* Foreign CLI (kimi, omp): the backend explicitly reports no
                 /model aliases — then the chip is an honest label instead of
                 a dropdown that would type gibberish into the TUI. */
              <span
                data-testid="model-chip-static"
                title={modelTitle}
                className="inline-flex max-w-full items-center whitespace-nowrap font-mono text-xs font-medium px-2 py-1 rounded-lg"
                style={{ color: C.textMuted, border: `1px solid ${C.border}` }}
              >
                <span className="truncate">{modelLabel}</span>
              </span>
            ) : (
            <button
              type="button"
              onClick={() => setModelOpen((v) => !v)}
              aria-haspopup="dialog"
              aria-expanded={modelOpen}
              // Quiet by default: this is a switcher, not an active state, so
              // it doesn't get the accent tint (which in this system means
              // "selected"). It lights up on hover and while open.
              data-testid="model-chip"
              title={modelTitle}
              className={`${HIT_44} inline-flex max-w-full items-center gap-1 whitespace-nowrap font-mono text-xs font-medium px-2 py-1 rounded-lg cursor-pointer transition-colors`}
              style={{
                backgroundColor: modelOpen ? C.bgHover : "transparent",
                color: modelOpen ? C.textPrimary : C.textSecondary,
                border: `1px solid ${C.border}`,
              }}
            >
              <span className="truncate">{modelLabel}</span>
              <ChevronDown
                size={11}
                className="shrink-0 transition-transform duration-150"
                style={{ transform: modelOpen ? "rotate(180deg)" : undefined }}
              />
            </button>
            )}
            {modelOptions.length > 0 && modelOpen && (
              <PopoverPortal>
              <div
                ref={modelListRef}
                role="listbox"
                // Sized to the names: real model ids ("GLM-5.3-Flash-EXL3")
                // are longer than the old aliases; max-w-72 still fits a
                // 390 px phone from the chip's left edge.
                className="min-w-36 w-max max-w-72 rounded-lg overflow-y-auto z-50 p-1"
                style={{
                  ...anchoredBoxStyle(modelListStyle),
                  backgroundColor: C.bgElevated,
                  border: `1px solid ${C.border}`,
                  boxShadow: "var(--shadow-elevated)",
                }}
              >
                {modelOptions.map((m) => (
                  <button
                    key={m.name}
                    type="button"
                    role="option"
                    aria-selected={isSameModel(m.name, currentModel)}
                    data-model={m.name}
                    title={m.label}
                    onClick={() => selectModel(m.name)}
                    className="w-full flex items-center gap-3 text-left px-2 py-1.5 text-[12px] font-mono rounded-md cursor-pointer transition-colors hover:bg-[var(--color-bg-hover)]"
                    style={{
                      color: isSameModel(m.name, currentModel) ? C.accent : C.textPrimary,
                      backgroundColor: isSameModel(m.name, currentModel) ? C.accentSubtle : "transparent",
                    }}
                  >
                    <span className="min-w-0 truncate">{m.label}</span>
                    {/* The window belongs next to the model it describes —
                        "which one has room for this task" is the actual question
                        behind switching. Right-aligned and muted so the list
                        still reads as a list of models, with a fact attached.
                        Unknown window = no suffix; never an invented number. */}
                    {m.contextWindow != null && (
                      <span
                        className="ml-auto shrink-0 tabular-nums"
                        style={{ color: C.textMuted }}
                      >
                        {formatCompactTokens(m.contextWindow)}
                      </span>
                    )}
                  </button>
                ))}
              </div>
              </PopoverPortal>
            )}
          </div>
          )}

          {usage && pct != null && (
            // The ring stays the compact indicator and the tooltip stays the
            // quick glance; the click opens the breakdown — "how full" and
            // "with what" are two questions, and only the first fits in 18px.
            // The box hangs on this button through a portal (ContextPanel).
            <div className="shrink-0">
              <button
                ref={contextTriggerRef}
                type="button"
                data-context-trigger
                aria-haspopup="dialog"
                aria-expanded={contextOpen}
                // The ring's own `role="progressbar"` is unreachable inside a
                // button (the button's name wins), so the figure has to live in
                // that name — otherwise a screen-reader user learns only that
                // there is a breakdown, never how full the window is.
                aria-label={t("contextUsed", { pct: Math.round(pct) })}
                onClick={() => setContextOpen((v) => !v)}
                className={`${HIT_44} flex items-center gap-1 pl-0.5 cursor-pointer rounded-md`}
              >
                <div
                  data-testid="context-ring"
                  role="progressbar"
                  aria-valuenow={Math.round(pct)}
                  aria-valuemin={0}
                  aria-valuemax={100}
                  data-threshold={ringThresholdValue}
                  data-source={pctSource ?? undefined}
                  title={ringTitle}
                  className="flex items-center gap-1 shrink-0"
                >
                  <svg width={RING_SIZE} height={RING_SIZE} viewBox={`0 0 ${RING_SIZE} ${RING_SIZE}`}>
                    <circle
                      cx={RING_SIZE / 2}
                      cy={RING_SIZE / 2}
                      r={RING_RADIUS}
                      fill="none"
                      stroke={C.bgHover}
                      strokeWidth={RING_STROKE}
                    />
                    <circle
                      data-testid="context-ring-arc"
                      cx={RING_SIZE / 2}
                      cy={RING_SIZE / 2}
                      r={RING_RADIUS}
                      fill="none"
                      stroke={ringStrokeColor}
                      strokeWidth={RING_STROKE}
                      strokeLinecap="round"
                      strokeDasharray={RING_CIRCUMFERENCE}
                      strokeDashoffset={ringOffset}
                      transform={`rotate(-90 ${RING_SIZE / 2} ${RING_SIZE / 2})`}
                    />
                  </svg>
                  <span
                    data-testid="context-ring-pct"
                    className="font-mono text-[10px] font-medium tabular-nums"
                    style={{ color: C.textMuted }}
                  >
                    {Math.round(pct)}%
                  </span>
                </div>
              </button>
              {contextOpen && (
                <ContextPanel
                  usage={usage}
                  pct={pct}
                  pctSource={pctSource}
                  onClose={() => setContextOpen(false)}
                  anchorRef={contextTriggerRef}
                />
              )}
            </div>
          )}

          {/* ONE morphing primary button, the Claude Code / Desktop pattern.
              Two buttons side by side asked the operator to aim; a single
              control at a fixed spot means the thing under the cursor is always
              "the thing to do next".

              Empty input while the agent works => Stop, because there is
              nothing to send and interrupting is the only useful action. Same
              for an UNCLASSIFIABLE pane (`status: "unknown"`): working can't be
              disproved there, and a disabled Send would assert idleness we
              haven't established.
              The moment there IS text, it becomes Send even mid-turn: steering
              a working agent with a normal message is legitimate and is exactly
              what the terminal allows. Idle with empty input => a ghost Send,
              since the accent means "this is the action" and there is none yet.

              Nothing at all once the session has ended — neither sending nor
              interrupting can reach a session that is over.

              Host agents (Boss, Hermes, Jarvis) have no pane: their state
              comes from the turn in the transcript (backend
              `_compute_pane_state`, pane-less branch) — an unfinished turn
              reads "working" until the stale limit, so a silent Boss still
              gets Stop, and a Boss at rest gets Send like everyone else. */}
          {/* shrink-0: the controls on the right never give way — Send/Stop
              must stay on the screen; the model chip gives way instead. */}
          <div data-testid="composer-actions" className="ml-auto flex shrink-0 items-center gap-1.5">
          {modeSlot && <span className={SLOT_HIT_44}>{modeSlot}</span>}
          {!noEffort && (currentEffort ||
            (effortSupported && effortLevels.length > 0) ||
            /* The chip appears EVEN without a known level, as soon as the backend
               supplies a reason. Exactly this case — openclaude on a
               model without effort levels — used to have neither value nor slider
               and thus vanished without a trace; the tooltip is the only place
               where the explanation arrives at all.

               WITHOUT coupling to `displayLevels`: for
               `foreign_harness` (kimi, omp) and `no_pane` (host bridges, voice) the backend hard-returns
               an EMPTY level list — so the condition excluded precisely
               two of the three reasons, and they never reached the
               surface. A reason without levels is no contradiction,
               but the normal case: the column then stays empty (claim
               nothing), the sentence is still there. */
            capabilities?.effortReason) &&
            // A picker needs levels to offer. No capabilities, `canSwitchEffort:
            // false`, or an empty list all mean the same thing here: show the
            // level, don't pretend it can be changed. Conversely: if the
            // agent can switch, the chip belongs there — even before the session
            // has written its first usage event.
            (effortSupported && effortLevels.length > 0 ? (
              <div className="relative" ref={effortBoxRef}>
                <button
                  type="button"
                  onClick={() => setEffortOpen((v) => !v)}
                  aria-haspopup="listbox"
                  aria-expanded={effortOpen}
                  aria-label={t("effortLevelCurrent", { level: effortWord(currentEffort ?? "auto") })}
                  title={t("effortLevelHint")}
                  data-testid="effort-chip"
                  data-level={currentEffort ?? "auto"}
                  data-pending={pendingEffort != null}
                  disabled={pendingEffort != null}
                  className={`${HIT_44} inline-flex items-center justify-center gap-1 w-12 h-9 md:h-8 rounded-full cursor-pointer transition-colors disabled:cursor-wait`}
                  style={{
                    backgroundColor: effortOpen ? C.bgHover : "transparent",
                    color: pendingEffort != null ? C.textMuted : effortOpen ? C.textPrimary : C.textSecondary,
                    border: `1px solid ${C.border}`,
                    opacity: pendingEffort != null ? 0.6 : 1,
                  }}
                >
                  <Brain size={15} strokeWidth={1.75} aria-hidden="true" />
                  {/* Fill-level column (modelled on the Claude desktop app): the height
                      of the green segment IS the level — filled from the bottom,
                      low = small remainder, ultracode = full. Without a known level
                      ("auto") the column stays empty: claim nothing. The
                      exact value is shown on the slider when opened and for
                      screen readers in the aria-label. */}
                  <span
                    aria-hidden="true"
                    className="relative inline-block w-[4px] h-[15px] rounded-full overflow-hidden shrink-0"
                    style={{ backgroundColor: C.bgHover, border: `1px solid ${C.borderSubtle}` }}
                  >
                    <span
                      data-testid="effort-gauge-fill"
                      data-pending={pendingEffort != null}
                      data-settled={effortSettled}
                      className="effort-fill absolute bottom-0 left-0 right-0 rounded-full transition-[height] duration-200"
                      style={{
                        height: `${effortFillPct}%`,
                        backgroundColor: STATUS.online,
                      }}
                    />
                  </span>
                </button>
                {effortOpen && (
                  /* Slider instead of list (operator request 18.08.2026, modelled on
                     the Claude desktop app). The levels are a
                     REAL order — from frugal to thorough — and a
                     slider shows this order where a list merely asserts it.
                     The levels still come exclusively from the
                     harness capabilities, none of it is hard-coded here. */
                  <PopoverPortal>
                  <div
                    ref={effortPopRef}
                    data-testid="effort-menu"
                    className="w-64 rounded-lg z-50 p-3"
                    style={{
                      ...anchoredBoxStyle(effortPopStyle),
                      backgroundColor: C.bgElevated,
                      border: `1px solid ${C.border}`,
                      boxShadow: "var(--shadow-elevated)",
                    }}
                  >
                    <input
                      type="range"
                      min={0}
                      max={effortLevels.length - 1}
                      step={1}
                      value={sliderIndex}
                      list="effort-ticks"
                      data-testid="effort-slider"
                      aria-label={t("effortLevel")}
                      title={t("effortLevelHint")}
                      aria-valuetext={effortWord(sliderLabel)}
                      disabled={pendingEffort != null}
                      autoFocus
                      /* Dragging only changes the preview. Sending happens only on
                         release — otherwise a single drag across the
                         slider sends five switch commands into the TUI. */
                      onChange={(e) => setDraftIndex(Number(e.target.value))}
                      onPointerUp={commitSlider}
                      /* Keyboard: arrow keys are PREVIEW — otherwise
                         every single arrow key sends a switch command into the
                         TUI. Confirmation is with Enter (or implicitly on
                         leaving the slider); Escape discards (see
                         document listener above, which nulls draftIndex first). */
                      onKeyUp={(e) => { if (e.key === "Enter") commitSlider(); }}
                      onBlur={commitSlider}
                      className="w-full cursor-pointer accent-[var(--color-accent)] disabled:cursor-wait"
                    />
                    <div className="flex justify-between mt-1 text-[10px]" style={{ color: C.textMuted }}>
                      <span>{effortWord(effortLevels[0])}</span>
                      <span>{effortWord(effortLevels[effortLevels.length - 1])}</span>
                    </div>
                    <div className="mt-2 flex items-baseline gap-2">
                      <span
                        data-testid="effort-slider-value"
                        className="text-xs font-medium"
                        style={{ color: C.accent }}
                      >
                        {effortWord(sliderLabel)}
                      </span>
                      {/* Per level, not blanket: low/medium/high/xhigh
                          rewrite the agent's persisted default,
                          max/ultracode apply only to the running session
                          (CLI design, empirically confirmed in agent_chat_input.py).
                          Exactly this question — "does it survive my session?" —
                          must be shown on the chosen value, not in the fine print. */}
                      <span className="text-[10px]" style={{ color: C.textMuted }}>
                        {capabilities?.effortScope === "session" ||
                        isSessionOnlyEffort(effortLevels[sliderIndex])
                          ? t("effortSessionOnly")
                          : capabilities?.effortShared
                            ? t("effortBecomesDefaultShared")
                            : t("effortBecomesDefault")}
                      </span>
                      {pendingEffort != null && (
                        /* "…" while the switch is in flight. A checkmark
                           never appears in advance — only what the
                           transcript reports is confirmed. */
                        <span className="ml-auto text-[10px]" style={{ color: C.textMuted }}>
                          {t("effortApplying")}
                        </span>
                      )}
                    </div>
                    {effortResetLevel && (
                      /* Side button (K11): text without a frame, finger target
                         44 px on phone. Accent while the session is on the
                         configured level. */
                      <button
                        type="button"
                        data-testid="effort-default"
                        aria-pressed={currentEffort === effortResetLevel}
                        disabled={pendingEffort != null}
                        onClick={() => selectEffort(effortResetLevel)}
                        className="mt-1 -mx-1 px-1 min-h-[44px] md:min-h-0 md:py-1 text-xs cursor-pointer disabled:cursor-wait"
                        style={{
                          color: currentEffort === effortResetLevel ? C.accent : C.textSecondary,
                        }}
                      >
                        {t("effortDefault")}
                      </button>
                    )}
                  </div>
                  </PopoverPortal>
                )}
              </div>
            ) : displayLevels.length > 0 || capabilities?.effortReason ? (
              /* Read-only variant of the brain chip (operator request 18.08.2026:
                 a lead agent showed the bare fallback label). Same look as the
                 switchable button — brain + column — but as a span without action:
                 the ladder comes from the backend (canSwitchEffort=false means
                 "the harness knows it", not "you may press it"), the level from
                 the usage event. The tooltip honestly says why there is nothing
                 to click here.

                 Also WITHOUT a level ladder (foreign CLI, runtime without terminal):
                 then the column stays empty — `staticFillPct` is 0 as soon as
                 no level can be assigned — and the chip carries only the
                 reason. That is the whole purpose of the reason. */
              /* Since 22.10.2026 a button: the reason was only in the title — and a phone
                 never shows that. Tapping opens the same sentence as a small
                 popover (same look and closing rules as the slider:
                 click outside / Escape, `effortBoxRef`). Locked stays
                 locked: only the explanation opens, never a slider.
                 Finger target on phone 44 px (K11) — the area grows, the
                 visible pill does not (-my-1 keeps the row height). */
              <div className="relative" ref={effortBoxRef}>
                <button
                  type="button"
                  onClick={() => setEffortOpen((v) => !v)}
                  aria-expanded={effortOpen}
                  aria-controls={effortOpen ? effortReasonId : undefined}
                  data-testid="effort-chip-static"
                  data-level={currentEffort ?? "auto"}
                  aria-label={`${t("effortLevelLocked", { level: effortWord(currentEffort ?? "auto") })} — ${effortReasonText(capabilities, currentModel, t)}`}
                  title={effortReasonText(capabilities, currentModel, t)}
                  data-reason={capabilities?.effortReason ?? "unspecified"}
                  className="inline-flex items-center justify-center w-12 h-11 -my-1 md:h-8 md:my-0 cursor-pointer"
                  style={{ color: C.textMuted }}
                >
                  <span
                    aria-hidden="true"
                    className="inline-flex items-center justify-center gap-1 w-12 h-9 md:h-8 rounded-full"
                    style={{
                      border: `1px solid ${C.border}`,
                      backgroundColor: effortOpen ? C.bgHover : "transparent",
                    }}
                  >
                    <Brain size={15} strokeWidth={1.75} aria-hidden="true" />
                    <span
                      aria-hidden="true"
                      className="relative inline-block w-[4px] h-[15px] rounded-full overflow-hidden shrink-0"
                      style={{ backgroundColor: C.bgHover, border: `1px solid ${C.borderSubtle}` }}
                    >
                      <span
                        data-testid="effort-gauge-fill-static"
                        className="absolute bottom-0 left-0 right-0 rounded-full"
                        style={{ height: `${staticFillPct}%`, backgroundColor: STATUS.online }}
                      />
                    </span>
                  </span>
                </button>
                {effortOpen && (
                  <PopoverPortal>
                  <div
                    ref={effortPopRef}
                    id={effortReasonId}
                    role="status"
                    data-testid="effort-reason"
                    className="w-64 rounded-lg z-50 p-3 text-xs"
                    style={{
                      ...anchoredBoxStyle(effortPopStyle),
                      backgroundColor: C.bgElevated,
                      border: `1px solid ${C.border}`,
                      boxShadow: "var(--shadow-elevated)",
                      color: C.textSecondary,
                    }}
                  >
                    {effortReasonText(capabilities, currentModel, t)}
                  </div>
                  </PopoverPortal>
                )}
              </div>
            ) : (
              /* Older backends without a level ladder in the capabilities: without
                 a ladder every column fill would be guessed — better the
                 honest text. */
              <span
                data-testid="effort-chip-static"
                title={effortReasonText(capabilities, currentModel, t)}
                data-reason={capabilities?.effortReason ?? "unspecified"}
                className="text-xs font-medium px-2 py-1 rounded-lg"
                style={{ color: C.textMuted, border: `1px solid ${C.border}` }}
              >
                {effortWord(currentEffort)}
              </span>
            ))}
            {voiceSlot && <span className={SLOT_HIT_44}>{voiceSlot}</span>}
            {sessionLive && (
              !showStop ? (
                <button
                  type="button"
                  onClick={send}
                  aria-label={t("send")}
                  disabled={!hasText || sendBlocked || uploading > 0}
                  // Why it is shut while a file is on its way: the uploading words.
                  title={uploading > 0 ? uploadingWords : undefined}
                  aria-describedby={uploading > 0 ? uploadingId : undefined}
                  data-empty={!hasText}
                  data-testid="send-button"
                  className={`${HIT_44} inline-flex items-center justify-center w-9 h-9 md:w-8 md:h-8 rounded-full cursor-pointer disabled:cursor-not-allowed transition-colors`}
                  style={
                    hasText && !sendBlocked && uploading === 0
                      ? { backgroundColor: C.accent, color: C.onAccent }
                      : {
                          backgroundColor: "transparent",
                          color: C.textDim,
                          border: `1px solid ${C.border}`,
                        }
                  }
                >
                  <ArrowUp size={16} strokeWidth={2.25} />
                </button>
              ) : (
                <button
                  type="button"
                  onClick={onStop}
                  aria-label={t("stop")}
                  title={t("interruptEsc")}
                  data-testid="stop-button-prominent"
                  data-reason={isWorking ? "working" : "unknown"}
                  /* The pulse is a claim of live activity, so it only runs when
                     the probe actually confirmed "working". On an unreadable
                     pane the control is offered without animating something we
                     don't know. */
                  className={`${HIT_44} ${isWorking ? "animate-pulse " : ""}inline-flex items-center justify-center w-9 h-9 md:w-8 md:h-8 rounded-full cursor-pointer`}
                  style={{
                    backgroundColor: C.accentSubtle,
                    color: C.textPrimary,
                    border: `1px solid ${C.borderAccent}`,
                  }}
                >
                  <Square size={12} fill={C.textPrimary} />
                </button>
              )
            )}
          </div>
        </div>
      </div>
    </div>
  );
}
