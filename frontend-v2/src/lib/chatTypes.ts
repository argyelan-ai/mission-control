/**
 * Sessions Chat event types — mirror
 * `backend/app/services/transcript_chat.py` exactly (normalized event dicts
 * emitted by `parse_transcript_line` / `read_history` / `ChatTailerManager`)
 * plus the `state` event from `pane_state.parse_pane_state` (A6). Keep these
 * two files in sync; the backend module docstring is the source of truth.
 */
import type { ChatDiffSource } from "./types";

/** Where a line "from outside" comes from (backend `_mention_source` in
 *  `omp_chat.py` or `_parse_teammate_message` in `transcript_chat.py`).
 *  `task` = job (dispatch file), `nudge` = prompt "read inbox",
 *  `inbox` = message delivered via MC, `teammate` = reply from a
 *  subagent/another session, `system` = message from the harness itself.
 *  `title` is only filled for a job (from the untruncated file). */
/*  `error` = a fault of the chat daemon itself (ACP, see
 *  docs/specs/chat-over-acp.md). It appears as a transcript line in the history,
 *  because an error that only the log knows about has not happened for the
 *  operator — the code is then in `MessageEvent.error`. */
/*  `notice` = something MC decided for the operator without the
 *  turn failing (e.g. `model_fallback`: the remembered model is no longer
 *  offered by the runtime, another one is used). Values in
 *  `MessageEvent.notice`. */
/*  `switch` = a change of the chat to another pair (ADR-105). It is
 *  not in the transcript but in MC's record; useChatStream inserts it
 *  into the history at its time. Values in `MessageEvent.switchInfo`. */
export type MessageSourceKind = "task" | "nudge" | "inbox" | "teammate" | "system" | "error" | "notice" | "switch";

export interface MessageSource {
  kind: MessageSourceKind;
  title: string | null;
  /** Only for `kind === "task"`: a correction run after a review "change"
   *  (`# CORRECTION NEEDED:`), not a new job. */
  redispatch?: boolean;
}

export interface MessageEvent {
  kind: "message";
  uuid: string;
  ts: string;
  /** `teammate` = reply from a subagent/another session. Claude
   *  Code writes it into the transcript as an ordinary USER turn — without this
   *  third role it would appear as a message from the operator that they never
   *  typed (operator finding 2026-08-19). */
  role: "user" | "assistant" | "teammate";
  text: string;
  model: string | null;
  sidechain: boolean;
  /** Only for `role: "teammate"`: who wrote it. `null` if the
   *  message carried no sender — then nothing is claimed. */
  teammate?: string | null;
  /** Only for `role: "teammate"`: the origin, if the parser knows it
   *  for sure. `null`/missing = no claim, the line stays plain. */
  source?: MessageSource | null;
  /** Only for `source.kind === "error"`: what went wrong. `code` is one of the
   *  tags of the chat daemon (`rpc_error`, `provider_error`, `empty_turn`,
   *  `process_exit`, `busy`, `session_reset`) and selects the card text;
   *  an unknown code falls back to the catch-all term instead of swallowing
   *  the message. `detail` is the wording of the source and may be
   *  missing — then `text` carries the explanation. */
  error?: ChatErrorInfo | null;
  /** Only for `source.kind === "notice"`: `code` selects the sentence,
   *  `previous`/`current` are the values in it. */
  notice?: ChatNoticeInfo | null;
  /** Only for `source.kind === "switch"`: the line of the record, the
   *  chat it belongs to, and whether it is the most recent switch (only that one
   *  offers "switch back"). */
  switchInfo?: { row: import("./api").SwitchRow; chatId: string; latest: boolean } | null;
}

export interface ChatNoticeInfo {
  code?: string | null;
  previous?: string | null;
  current?: string | null;
  /** `new_conversation`: is the previous conversation's copy on disk? Only
   *  then does the card say it is saved (incident 21.10.2026). */
  kept?: boolean | null;
}

export interface ChatErrorInfo {
  code: string;
  detail?: string | null;
  /** The operator's own message of the turn that broke, word for word —
   *  what "Send again" sends. The backend leaves it out (never shortens it)
   *  when the daemon sent none or the text is too long, so a missing value
   *  means: no button (spec docs/specs/chat-over-acp.md, "Errors"). */
  retryText?: string | null;
  /** Steps of that turn had run already: sending it again can repeat them. */
  ran?: boolean;
  /** `provider_error`: what kind of refusal, by the provider's own status. */
  refusal?: "access" | "limit" | "request" | null;
}

export interface ToolEvent {
  kind: "tool";
  uuid: string;
  ts: string;
  name: string;
  title: string;
  detail: Record<string, unknown>;
  toolUseId: string | null;
  result: string | null;
  status: "done" | "error";
  stats: { additions: number; deletions: number } | null;
  sidechain: boolean;
  /** One diff per edited file (backend `chat_diff.py`), harness-neutral: an
   *  ACP edit's whole-file old/new text, a Claude Edit/MultiEdit's own
   *  strings, a Claude Write's content. Absent = the tool changed no file
   *  (or the harness did not say). `stats` then counts these same diffs. */
  diffs?: ToolDiff[] | null;
  /** File paths the call touched (ACP `locations`, Claude `file_path`).
   *  Container/host paths — shown as copyable chips, never opened blindly. */
  locations?: string[] | null;
  /** Pictures the tool produced (chat package P2): browser screenshots,
   *  images it read. References only — the bytes come from
   *  `api.agents.chatMediaUrl` with the chat's auth (backend `chat_media.py`). */
  images?: ToolImage[] | null;
  /** Helpers (subagents) this call started, with their state as the
   *  harness reported it at launch (backend `clean_helpers`): Claude Code's
   *  `toolUseResult` or omp's `task` progress. A background launch is
   *  `working` here — its end arrives later as a `notification`. Absent =
   *  not a helper call, or an older backend. */
  helpers?: HelperSpawn[] | null;
}

export interface HelperSpawn {
  /** The harness's job id: Claude `agentId` (== a notification's `taskId`),
   *  omp job name. */
  id: string | null;
  name: string | null;
  /** omp: the helper's role (`scout`, `task`, …). */
  agent: string | null;
  state: "working" | "done" | "failed";
  /** Measured run time, only when the harness reported one. */
  durationMs: number | null;
}

/** One stored tool picture. `id` is its sha256; width/height are the
 *  original's, so a thumbnail reserves the right shape before it loads. */
export interface ToolImage {
  id: string;
  mime: "image/png" | "image/jpeg" | "image/webp" | "image/gif";
  width: number;
  height: number;
  bytes: number;
}

export interface ToolDiffLine {
  /** `hunk` = a gap between changed regions (rendered as a separator). */
  t: "hunk" | "ctx" | "add" | "del";
  text: string;
}

export interface ToolDiff {
  path: string | null;
  /** `create` = the harness said the file is new. `write` = new content
   *  whose predecessor is unknown (Claude Write) — never called "new file". */
  kind: "edit" | "create" | "write";
  /** Capped by the backend; `truncated` says when lines were dropped. */
  lines: ToolDiffLine[];
  additions: number;
  deletions: number;
  truncated: boolean;
}

/** One file this chat changed (backend `chat_changes.py`): every edit of it
 *  folded together, from the per-edit diffs in the transcript. */
export interface ChatChangeFile {
  /** Relative to the chat's folder when inside it, else as the agent wrote it. */
  path: string;
  /** Counted from edits with a known before; a Write's lines are not claimed. */
  additions: number;
  deletions: number;
  /** Tool calls that changed this file. */
  edits: number;
  /** The first edit said the file was new. */
  created: boolean;
  /** At least one Write whose predecessor the transcript does not know. */
  written: boolean;
  /** ISO time of the newest edit. */
  lastAt: string | null;
  /** All edits of the file, oldest first — rendered by `ToolDiffView`. */
  diff: ToolDiff;
  /** MC put the file back (Revert) in this session and it still holds
   *  exactly that content. Absent = not reverted. */
  reverted?: boolean;
}

/** Whether Commit / Open PR can run for the chat's repository (Changes panel, part 3). A
 *  `reason` is a code the panel translates (`sessions.diff.reason.*`). */
export interface ChatActionAvailability {
  ok: boolean;
  reason: string | null;
  files?: number;
}

/** `POST /agents/{id}/chat/revert` */
export interface ChatRevertResult {
  status: "reverted" | "already";
  path: string;
  /** "git" = restored the last committed version through git. */
  method: "chat" | "git" | null;
  deleted: boolean;
  edits: number;
}

export interface ChatPendingFile {
  path: string;
  status: "added" | "modified" | "deleted" | "renamed";
  additions: number;
  deletions: number;
}

/** `GET /agents/{id}/chat/commit/draft` */
export interface ChatCommitDraft {
  branch: string;
  files: ChatPendingFile[];
  /** Suggested conventional-commit message — the operator edits it. */
  message: string;
  /** "llm" = the local model wrote `message` from the diff + chat intent;
   *  "fallback" = the deterministic mechanical message (no model answer in
   *  time, or it answered something unusable). Optional for a moment while
   *  older cached responses are still around. */
  source?: "llm" | "fallback";
  /** Present only when `source` is "llm" — the mechanical message, for a
   *  quiet "or use the simple one" affordance. */
  mechanicalMessage?: string;
}

/** `POST /agents/{id}/chat/commit` */
export interface ChatCommitResult {
  status: "committed" | "nothing_to_commit";
  branch: string;
  sha: string | null;
  subject?: string;
}

/** `GET /agents/{id}/chat/pr/draft` */
export interface ChatPrDraft {
  branch: string;
  base: string;
  /** The newest commit's subject — editable. */
  title: string;
  ahead: number | null;
  /** Uncommitted files that the PR will NOT contain. */
  uncommitted: number;
}

/** `POST /agents/{id}/chat/pr` — `exists` = an open PR for the branch was
 *  found and returned instead of a second one. */
export interface ChatPrResult {
  status: "opened" | "exists";
  url: string;
  branch: string;
  base: string;
}

/** `GET /agents/{id}/chat/changes` — the Changes panel's "This chat" tab.
 *  `repo` is the diff endpoint's `source` block, or `null` when the chat's
 *  folder is no git repository (then only this list is shown). */
export interface ChatChanges {
  files: ChatChangeFile[];
  stats: { files: number; additions: number; deletions: number };
  repo: ChatDiffSource | null;
  /** Only with a repository. */
  actions?: { commit: ChatActionAvailability; pr: ChatActionAvailability };
}

/** A running tool's output so far (ACP `tool_call_update` in_progress, via
 *  the bridge's preview channel). VOLATILE like `preview`: no uuid, one slot
 *  per `toolUseId`, the newest replaces the older, and the tool's own result
 *  ends it. Never in the history. */
export interface ToolOutputEvent {
  kind: "tool_output";
  uuid: null;
  ts: string;
  toolUseId: string;
  text: string;
}

export interface ThinkingEvent {
  kind: "thinking";
  uuid: string;
  ts: string;
  text: string;
  sidechain: boolean;
  /** How long the model thought, when the harness recorded it (omp bridge,
   *  20.10.2026). Absent = unknown — then no duration is shown. */
  durationMs?: number;
}

export interface CommandEvent {
  kind: "command";
  uuid: string;
  ts: string;
  command: string;
  /** Local-command stdout/stderr merged onto this event by parentUuid — the
   *  TUI writes a slash command run in-session as a caveat + this command
   *  entry + a stdout/stderr entry, chained; the caveat is suppressed
   *  entirely and never reaches the frontend, the stdout/stderr text lands
   *  here. `null`/absent until (or unless) that merge happens. */
  result?: string | null;
}

export interface UsageEvent {
  kind: "usage";
  uuid: string;
  ts: string;
  inputTokens: number;
  outputTokens: number;
  model: string | null;
  effort: string | null;
  /** The model's actual context window, stamped by the backend from its own
   *  model registry — the frontend never maintains its own model→window map
   *  (that map went stale the moment a new model shipped). `null`/absent
   *  means the backend doesn't know either; consumers render no context
   *  meter rather than guess. */
  contextWindow?: number | null;
  /** 0–100, the CLI's own `context_window.used_percentage` when the backend
   *  can read it straight from the CLI's structured output — ground truth,
   *  preferred over any token-count-based estimate. `null`/absent means the
   *  CLI didn't report it; consumers fall back to `inputTokens /
   *  contextWindow`, or render nothing if that's unavailable too. */
  usedPct?: number | null;
  /** Provenance of `usedPct`: `"cli"` = read straight from the CLI, an exact
   *  figure. `"estimate"` = the backend computed it itself (no ground truth
   *  available). Only meaningful together with `usedPct`. */
  source?: "cli" | "estimate";
  /** The four token buckets kept apart, for the context breakdown view.
   *  `inputTokens` above stays their input-side SUM — every existing consumer
   *  relies on that. When fresh CLI statusline state exists these describe the
   *  whole live context window; otherwise they describe just this turn.
   *  `null`/absent means the backend had no breakdown, and consumers show only
   *  used-vs-free rather than inventing segments. */
  components?: UsageComponents | null;
  /** Prompt cache hit rate for the latest turn: `cacheRead / (cacheRead +
   *  input)`, 0–1. Computed by the backend from the SAME raw buckets as
   *  `components` — but unlike `components`, never nulled out when fresh CLI
   *  statusline state exists (an ACP agent's usage line always carries both
   *  at once; nulling this too would mean its context panel never shows a
   *  hit rate — see docker/omp-bridge/acp_chat_events.py `_usage_block`).
   *  `null`/absent means the harness reported no cache activity at all this
   *  turn, or no breakdown — never a fake 0%. */
  cacheHitRate?: number | null;
  /** What the session has cost so far, as the harness reported it (ACP
   *  `usage_update.cost`). Absent when nothing was reported — a local model
   *  reports nothing, and the panel then shows no cost row at all. */
  sessionCost?: SessionCost | null;
}

export interface SessionCost {
  amount: number;
  /** ISO 4217 code, e.g. "USD". */
  currency: string;
}

export interface UsageComponents {
  input: number;
  cacheRead: number;
  cacheCreation: number;
  output: number;
}

export interface ChatPromptOption {
  key: string;
  label: string;
}

export interface ChatPrompt {
  question: string;
  options: ChatPromptOption[];
}

export interface StateEvent {
  kind: "state";
  // ACP agents, task channel (follow-up to ADR-097): task_working = a task
  // turn runs (the chat itself is free — no Stop, no queued echo);
  // waiting_model = a task was delivered, its model has not answered yet.
  status:
    | "working"
    | "task_working"
    | "idle"
    | "waiting_input"
    | "waiting_model"
    | "permission_prompt"
    | "unknown";
  prompt: ChatPrompt | null;
  /** The probe's liveness verdict, published with every `state` frame — also on
   *  a hidden tab, since the backend probes regardless of focus. `null`/absent
   *  from older backends; use `resolveSessionAliveness`, never read directly. */
  aliveness?: ChatAliveness | null;
}

/** Emitted by the tailer when the newest `*.jsonl` under the agent's
 *  transcript dir changes (session rollover) — carries no uuid; the
 *  consumer must clear its timeline and refetch history. */
export interface SessionChangedEvent {
  kind: "session_changed";
}

/** Live preview from the terminal (live layer A): the tailer reads the
 *  CLI screen along and sends the text once it has settled, BEFORE the
 *  answer is in the transcript. No uuid — this is not a line of the
 *  conversation but a glance over the shoulder: a new preview
 *  replaces the old one, the real answer replaces it in turn. */
export interface PreviewEvent {
  kind: "preview";
  uuid: null;
  ts: string;
  text: string;
  source: "pane" | "acp";
  /** `"thinking"`: the model is THINKING, this is the end of its running
   *  thought — never an answer (operator finding 20.10.2026: minutes of
   *  reasoning looked like "nothing happens"). Absent = answer text. */
  block?: "thinking";
  /** The running thought's full size in characters (`text` is only its end). */
  chars?: number;
  /** When the running thought began (ISO) — the chat counts up from here. */
  startedAt?: string;
}

/** `GET /agents/{id}/chat/engine` (backend `services/chat_engine_activity.py`):
 *  whether the engine the agent is bound to has a request in flight. A model
 *  can work for minutes without streaming anything (a tool call's arguments
 *  arrive only when complete). Per ENGINE: another agent on the same engine
 *  counts too. `null` = unknown — never busy. */
export interface ChatEngineActivity {
  engine: { busy: boolean; running: number; checkedAt: string } | null;
}

// ── Task steps in the agent chat (spec A, variant A) ────────────────────────
// `GET /agents/{id}/chat/tasks`, `…/tasks/{task_id}/steps`, `…/steps/{row_id}`
// (backend `services/chat_task_steps.py`). Read-only; a task's work stands at
// its time inside the chat. Never fed through `useChatStream` (#898).

/** One task of this chat: every live task assigned to the agent, plus the
 *  newest finished ones (cards). Times are ISO strings. */
export interface ChatTaskStub {
  taskId: string;
  title: string;
  status: string;
  /** Assigned to this agent AND in a live state (in_progress, waiting,
   *  blocked, user_test, or inbox + delivered). Never from "worked by". */
  live: boolean;
  deliveredAt: string | null;
  startedAt: string | null;
  /** Where the task stands in the chat: started_at → first in_progress
   *  event → dispatched_at (survives park/requeue). */
  startKey: string | null;
  /** The current run's start: the newest step into in_progress (a rework
   *  is run 2). Absent on an older backend = the first start. */
  runStartedAt?: string | null;
  /** How many runs the task had (steps into in_progress). */
  runs?: number;
  endedAt: string | null;
  /** A task this agent worked on that now sits with another agent. */
  assignee: string | null;
  /** One plain line: result / question / reason (≤ 200 chars), or null. */
  outcome: string | null;
  deliverables: number;
  /** A review run of this agent works the card (a review handoff gave it
   *  the `review` card): not live, but a real task turn (round-4 r1 S2).
   *  Absent on an older backend = false. */
  reviewRun?: boolean;
  /** The task's `auto_reason` — a bench run carries "bench_studio challenge
   *  <test id>" and its card leads to the benchmark result. Absent on an
   *  older backend = a plain task. */
  autoReason?: string | null;
  /** The RUNNING task's own context fill (the agent's heartbeat figure, as
   *  on the agent page) — only on the task the agent runs now; null/absent =
   *  unknown or another task (never "0 %"). */
  context?: { tokens: number; max: number } | null;
}

export type ChatTasksResponse =
  | { applies: false }
  | { applies: true; tasks: ChatTaskStub[]; queued: number; hasMore: boolean };

interface TaskStepBase {
  /** `<attempt>:<eventIndex>` or `<attempt>:<eventIndex>.<k>` (recovered piece). */
  id: string;
  ts: string | null;
}

export type TaskStepRow =
  | (TaskStepBase & { k: "think"; lead: string; more?: boolean; ms?: number })
  | (TaskStepBase & {
      k: "tool";
      name: string | null;
      title: string;
      st: "running" | "done" | "error";
      stats?: { additions: number; deletions: number } | null;
    })
  | (TaskStepBase & { k: "comment"; type: string; text: string; more?: boolean })
  | (TaskStepBase & { k: "text"; text: string; more?: boolean })
  | (TaskStepBase & { k: "system"; what: string; request?: boolean; decision?: string; src?: string })
  | (TaskStepBase & { k: "delivery"; lead: string; more?: boolean })
  | (TaskStepBase & { k: "attempt"; n: number });

/** The task's running thought or answer (live tasks only). */
export type TaskLiveRow =
  | { block: "thinking"; startedAt: string | null; ts: string; chars: number | null; stale: boolean; text?: string }
  | { block: "text"; ts: string; text: string; stale: boolean };

export type TaskStepsResponse =
  | { applies: false }
  | {
      applies: true;
      taskId: string;
      status: string;
      live: boolean;
      hasSession: boolean;
      attempts: { n: number; startedAt: string | null }[];
      /** Oldest first. */
      rows: TaskStepRow[];
      /** Current form of rows listed in `open` (a running tool finished). */
      updated: TaskStepRow[];
      cursor: string;
      /** More rows behind the cursor — fetch again at once. */
      hasMore: boolean;
      /** The cursor did not fit: `rows` replace everything. */
      reset: boolean;
      /** Rows older than the first returned one (initial page only). */
      omitted: number;
      liveRow: TaskLiveRow | null;
    };

/** One step in full (on tap). */
export interface TaskStepDetail {
  id: string;
  ts: string | null;
  k: "think" | "tool" | "comment" | "text" | "system" | "delivery" | "attempt";
  text?: string;
  truncated?: boolean;
  durationMs?: number;
  name?: string | null;
  title?: string | null;
  st?: "running" | "done" | "error";
  detail?: Record<string, unknown> | null;
  result?: string | null;
  diffs?: ToolDiff[] | null;
  locations?: string[] | null;
  stats?: { additions: number; deletions: number } | null;
  type?: string;
}

export type TaskStepLiveDetail = { liveRow: TaskLiveRow | null };

/** A background notice from the CLI: a subagent or a background command
 *  is done. It appears in the transcript as a message with the role `user` —
 *  uninterpreted, it therefore appeared as a message from the operator in the chat, along with
 *  identifiers and host paths. The path (`output-file`) deliberately never
 *  even comes from the backend.
 *
 *  `toolUseId` links it to the tool call that started the operation —
 *  for a subagent, that is its card. Not guaranteed: measured over
 *  400 transcripts it is present in 66 of 77 notices. */
export interface NotificationEvent {
  kind: "notification";
  uuid: string;
  ts: string;
  taskId: string | null;
  toolUseId: string | null;
  status: string | null;
  summary: string | null;
  /** How long the job ran, as the harness measured it (absent on older backends). */
  durationMs?: number | null;
}

/** One item of an agent's todo list, normalised across harnesses
 *  (backend `chat_todos.py`): Claude Code `TodoWrite`, an ACP `plan`,
 *  Codex `update_plan` all arrive in this one shape. */
export interface TodoItem {
  content: string;
  status: "pending" | "in_progress" | "completed";
  priority?: "high" | "medium" | "low";
}

/** The agent's whole todo list at one moment — a SNAPSHOT, never a delta.
 *  The newest one per session wins (`chatReducer`), it lives in its own slot
 *  (`todos`), never in the timeline. */
export interface TodoEvent {
  kind: "todo";
  uuid: string;
  ts: string;
  /** Where it came from (tool name or `acp_plan`) — for debugging only. */
  source: string;
  items: TodoItem[];
  /** Set when the list is the snapshot of the task the agent is working on,
   *  read from the task's own session (an ACP task run writes its plan
   *  there, not into the chat session) — history `todos` and live pushes
   *  from the backend's todo sync. Absent for the chat session's own list. */
  taskId?: string;
}

/** One choice of a question (ACP `oneOf`/`anyOf` entry). `const` is what
 *  goes back to the agent, `title` what the button says. */
export interface ElicitationChoice {
  const: string;
  title: string;
  description?: string;
  /** A fixed choice of the agent's program, said in the app's words. */
  code?: string;
  /** Of a permission: what the choice does, and whether it counts for more than this time. */
  kind?: string;
  lasts?: boolean;
  covers?: { tool?: string | null; until?: string | null } | null;
}

/** One field of a question, already cut down by the chat daemon to what the
 *  card renders (`acp_chat.clean_schema`). omp sends four shapes:
 *  select (`string` + `enum`), confirm (`boolean`), input (`string`), and
 *  per ask-tool question `string` + `oneOf` (+ `default` = recommended) or
 *  `array` + `items.anyOf` (multi-select), plus `<key>__other` free text. */
export interface ElicitationProperty {
  type: "string" | "boolean" | "number" | "integer" | "array";
  title?: string;
  description?: string;
  enum?: string[];
  oneOf?: ElicitationChoice[];
  default?: string | boolean;
  items?: { anyOf: ElicitationChoice[] };
}

export interface ElicitationSchema {
  type: "object";
  properties: Record<string, ElicitationProperty>;
  required?: string[];
}

/** A question the agent asked the operator (chat package P3, ACP form
 *  elicitation) — a timeline card with buttons/fields. Its fate arrives as a
 *  separate `elicitation_result` with the same `elicitationId`. */
export interface ElicitationEvent {
  kind: "elicitation";
  uuid: string;
  ts: string;
  elicitationId: string;
  message: string;
  schema: ElicitationSchema;
  /** omp's plan approval (recognised by the bridge, `is_plan_approval`).
   *  There a plain cancel means "keep planning" and the agent asks again —
   *  so the card offers "Cancel (stops agent)" instead of "Skip". */
  planApproval?: boolean;
  /** Its name by itself. `message` is the program's sentence, then the plan. */
  planTitle?: string | null;
  /** Not all of the plan is here. */
  planCut?: boolean;
  /** `message` only counts the questions: the card says it in its own words. */
  counted?: boolean;
  /** The agent asks whether it may do something: `input` is all of it, `message`
   *  a title that can be cut. */
  permission?: boolean;
  input?: Record<string, unknown> | null;
  /** It was too long to be sent. */
  inputCut?: boolean;
  /** Names what is asked for as it stands: goes back with a yes. */
  fingerprint?: string | null;
}

export type ElicitationStatus = "answered" | "declined" | "cancelled" | "expired";

/** What became of a question: answered (with the operator's `content`),
 *  declined/cancelled, or `expired` (its turn ended, the chat restarted). A
 *  side slot keyed by `elicitationId`, never a row of its own. */
export interface ElicitationResultEvent {
  kind: "elicitation_result";
  uuid: string;
  ts: string;
  elicitationId: string;
  status: ElicitationStatus;
  /** A code, e.g. `plan_changed`. */
  reason?: string | null;
  content?: Record<string, unknown> | null;
}

/** The session's mode changed (ACP `current_mode_update`, e.g. plan mode on
 *  or off). Quiet: only the composer's mode chip follows it. */
export interface ModeEvent {
  kind: "mode";
  uuid: string;
  ts: string;
  modeId: string;
}

/** A card in the chat (ADR-113 §1): a `chat_events` row of `kind = "card"`
 *  that stores a reference, never the data shown. Written only by
 *  `write_card()` (PR W); read from the record like a switch row, and like
 *  every MC-written row it carries its own `uuid` and `ts`. The stream draws
 *  it through the `chat.event` entry `card`, which hands it to `chat.card`
 *  keyed by `cardKind` (`kind` is taken by the event kind itself). */
export interface CardEvent {
  kind: "card";
  uuid: string;
  ts: string;
  /** The card kind, an entry id of `chat.card` (e.g. `run`). Missing or
   *  unknown → the `card` fallback of `CHAT_CARD_FALLBACK`. */
  cardKind?: string | null;
  /** An MC identifier (a chat id, a file id …); for `link` the address. */
  ref?: string | null;
  origin?: { by: string; at?: string | null } | null;
  v?: number;
  /** Only where the past value matters: `metric`, `text`, `link`. */
  snapshot?: Record<string, unknown> | null;
}

export type ChatEvent =
  | MessageEvent
  | CardEvent
  | ToolEvent
  | ThinkingEvent
  | CommandEvent
  | UsageEvent
  | StateEvent
  | PreviewEvent
  | ToolOutputEvent
  | NotificationEvent
  | TodoEvent
  | ElicitationEvent
  | ElicitationResultEvent
  | ModeEvent
  | SessionChangedEvent;

/** The subset of ChatEvent kinds that carry a `uuid` and belong in the
 *  scrollable timeline list, as opposed to `state`/`usage` (side slots) or
 *  `session_changed` (a reset signal, never rendered itself). */
export type TimelineChatEvent =
  | MessageEvent
  | CardEvent
  | ToolEvent
  | ThinkingEvent
  | CommandEvent
  | NotificationEvent
  | ElicitationEvent;

/**
 * How alive the underlying CLI session is.
 *
 * `live` alone could not express this: it was derived from the transcript's
 * mtime being younger than 60s, which is false for every CLI that is running
 * but idle — waiting at its prompt writes nothing. The UI therefore declared
 * "Session beendet" at a session that was sitting right there, ready. Three
 * states separate "nothing is happening" from "nothing can happen".
 */
export type ChatAliveness = "active" | "idle" | "ended";

export interface ChatSession {
  sessionId: string;
  live: boolean;
  startedAt: string | null;
  /** Absent on older backends — use `resolveAliveness`, never read directly. */
  aliveness?: ChatAliveness | null;
}

/**
 * The one place that decides how alive a session is, so no component can
 * disagree with another.
 *
 * Without the server field, `live === true` means active and everything else
 * means IDLE — deliberately not `ended`. A stale mtime is not evidence that a
 * session finished, and treating it as such is exactly the false alarm this
 * replaces. `ended` is only ever claimed when the server says so.
 */
export function resolveAliveness(session: ChatSession | null | undefined): ChatAliveness {
  if (!session) return "idle";
  if (session.aliveness) return session.aliveness;
  return session.live ? "active" : "idle";
}

/**
 * The same verdict, but preferring the LIVE state frame over the history
 * handshake — because the history query deliberately no longer refetches on
 * window focus (`["chat-history", agentId]` in useChatStream), while the pane
 * probe keeps publishing `state` frames on every change even on a hidden tab.
 * Reading only `session` there would freeze the header badge at whatever the
 * last history fetch said; reading the state frame keeps it honest without a
 * single extra request.
 *
 * Precedence: state frame → history session → "idle". Both server fields come
 * from the same `resolve_aliveness`; the state frame simply arrives later.
 */
export function resolveSessionAliveness(stream: {
  state: StateEvent | null | undefined;
  session: ChatSession | null | undefined;
}): ChatAliveness {
  if (stream.state?.aliveness) return stream.state.aliveness;
  return resolveAliveness(stream.session);
}

/**
 * What this agent's harness can actually do, derived server-side from its
 * runtime (`agent_chat_input.effort_capabilities`). The composer builds its
 * effort chip from this instead of hardcoding a level list — the levels differ
 * per harness and per CLI version, and the backend is the single source that
 * also validates the switch request.
 *
 * `canSwitchEffort: false` with an empty list is the normal, expected answer
 * for every host agent (Boss included): no pane probe exists there, so the chip
 * has nothing to offer and says so rather than showing an empty picker.
 */
export interface ChatCapabilities {
  effortLevels: string[];
  canSwitchEffort: boolean;
  /** The effort level stored in the agent's `settings.json`: the default
   *  with which every new session starts. Serves the composer as a start value
   *  as long as the running session has not yet written a `usage` event —
   *  before that, the chip was completely missing in exactly this window. A later
   *  `usage.effort` always wins (only it knows the session-only levels
   *  `max`/`ultracode`). `null`/absent = unknown, the chip then shows `auto`. */
  effort?: string | null;
  /** True for the lead agent: it uses the operator's own ~/.claude/settings.json — a
   *  persisting level (low..xhigh) therefore also changes the default of the
   *  operator's local Claude sessions. The control hint must say so
   *  at the value, not conceal it. */
  effortShared?: boolean;
  /** True if `effort` comes from the RUNNING session (omp: status line
   *  of the pane) and is therefore newer than any `usage.effort` — which still carries
   *  the level of the previous turn after a Shift+Tab switch. Then
   *  `effort` wins over `usage.effort` (live finding 2026-09-03: chip
   *  showed "high" after reload, pane said "low"). Absent/false = the value
   *  is the settings.json default for NEW sessions, usage stays ahead. */
  effortLive?: boolean;
  /** `"session"`: a switch holds for the running chat session only and is
   *  never written into the agent's own settings — every ACP agent (the level
   *  is a session config option). Then every level gets the "this session
   *  only" hint, not just the ones `SESSION_ONLY_EFFORT_LEVELS` names.
   *  Absent = the per-level rule below applies. */
  effortScope?: "session" | null;
  /** WHY effort cannot be switched — so the UI can explain it
   *  instead of silently omitting the control. Only set when
   *  `canSwitchEffort` is false; `null`/absent = no reason needed or
   *  older backend.
   *
   *  - `model_no_effort`: the harness supports `/effort`, the agent's MODEL
   *    does not. openclaude says so itself in the `/model` picker
   *    ("Effort not supported for <model>") — the most common case for
   *    agents on local/own models.
   *  - `foreign_harness`: this CLI does not know `/effort` at all (kimi, omp).
   *  - `no_pane`: the runtime has no controllable channel (voice, host bridges
   *    on the old tmux driver).
   *  - `acp_state_missing`: headless agent (ACP), its chat daemon has not yet
   *    reported any settings.
   *  - `harness_no_effort`: headless agent, settings reported, but
   *    its harness offers no thinking level (name in `effortHarness`).
   *  - `sealed_place`: a sealed place (ADR-110 7a) — its thinking is
   *    rendered with its seal, no chat changes it. */
  effortReason?: string | null;
  /** The harness key (e.g. `kimi`) for `effortReason:
   *  "harness_no_effort"` — the sentence then names it explicitly
   *  (`harnessLabel`). Absent = generic sentence without a name. */
  effortHarness?: string | null;
  /** The MODEL the CLI made the effort statement about — taken directly from
   *  its own picker line ("Effort not supported for <model>"). Only set for
   *  `effortReason: "model_no_effort"`.
   *
   *  The explanatory text must name this model, not the one currently displayed:
   *  the measurement is cached, the display is not. Otherwise it used to say
   *  "Model X has no effort levels" about a model that does
   *  know levels. */
  effortModel?: string | null;
  /** Every slash command this harness actually offers — built-ins AND the
   *  agent's skills. Absent on older backends, where the composer falls back to
   *  its own short static list. `name` may or may not carry the leading slash
   *  depending on the source, so consumers must normalize (see
   *  `resolveSlashCommands`) rather than assume. */
  slashCommands?: ChatSlashCommand[] | null;
  /** The models this harness offers, with their context windows. Absent on older
   *  backends, where the switcher falls back to its static list and shows no
   *  window sizes at all — better than printing a number we made up. */
  modelOptions?: ChatModelOption[] | null;
  /** The model stored in the agent's settings.json — start value for the
   *  composer label as long as the session has no usage event yet (before that
   *  it showed "—"). Comes as a short alias ("sonnet") OR full ID
   *  ("claude-sonnet-5") — both forms exist in the fleet in practice.
   *  usage.model always wins. */
  model?: string | null;
  /** Session modes the agent reports (ACP `configOptions[id=mode]`, chat
   *  package P3) — at least two, else empty: the composer then shows no mode
   *  chip. omp: `default` and, when plan mode is enabled, `plan`. */
  modeOptions?: ChatModeOption[] | null;
  /** The current mode at history time; a later `mode` event wins. */
  mode?: string | null;
}

export interface ChatModeOption {
  value: string;
  name: string;
}

export interface ChatSlashCommand {
  name: string;
  description?: string | null;
}

/**
 * One entry of the model switcher, reported by the harness so the picker can
 * show what each model's context window actually is instead of the frontend
 * carrying a model→size map that goes stale the moment a model ships.
 *
 * `command` is what gets sent as `/model <command>`. `name` is accepted as a
 * synonym because the backend assembles this alongside `slashCommands`, whose
 * key IS `name` — tolerating both here costs one line and removes a whole class
 * of silent mismatch. `contextWindow` may legitimately be unknown; then the row
 * simply carries no suffix rather than a guess.
 */
export interface ChatModelOption {
  command?: string | null;
  name?: string | null;
  label?: string | null;
  contextWindow?: number | null;
}

/**
 * Levels Claude Code applies to the CURRENT SESSION ONLY, by its own design
 * ("this session only" in the CLI's own confirmation). Every other level
 * rewrites the agent's persisted default — see
 * `backend/app/services/agent_chat_input.py`, which documents the split from
 * empirical testing, and ADR-073. The distinction matters to the operator: one
 * choice outlives the session, the other does not.
 *
 * `off` is omp's case: its thinking level is cycled with Shift+Tab and the
 * CLI writes every level but `off` to `defaultThinkingLevel` (its settings
 * enum has no `off`) — so `off` lasts until the next task relaunch.
 */
export const SESSION_ONLY_EFFORT_LEVELS = new Set(["max", "ultracode", "off"]);

export function isSessionOnlyEffort(level: string): boolean {
  return SESSION_ONLY_EFFORT_LEVELS.has(level);
}

/**
 * Ladder entries that are not a level but a hand-back to the agent's own
 * configured level (Hermes over ACP reports `default` first in its list).
 * They have no rank: no stop on the slider, no fill in the gauge — the chip
 * offers them as a separate "Default" button instead.
 */
export const UNRANKED_EFFORT_LEVELS = new Set(["default", "auto"]);

export function isRankedEffort(level: string): boolean {
  return !UNRANKED_EFFORT_LEVELS.has(level);
}

/** An uploaded file, as the attachment endpoint returns it.
 *  `path` is absolute and equally valid on the host and in the container —
 *  exactly this string is appended to the message so the CLI reads the file
 *  itself.
 *
 *  `root`/`subpath` are the same place in the language of the files endpoint, from
 *  which the UI fetches the bytes. They come straight from storage so the
 *  frontend does not have to recompute them from the absolute path. */
export interface ChatAttachment {
  path: string;
  name: string;
  bytes: number;
  isImage: boolean;
  root: string;
  subpath: string;
}

/** A delegated job of this session — a subagent run.
 *
 *  Claude Code creates a separate transcript file per subagent; nothing of it
 *  appears in the main stream (measured live: 0 lines with
 *  `isSidechain: true`). What is here comes from the profile next to
 *  this file.
 *
 *  Everything except `runId` can be `null`, and that is not a cosmetic flaw:
 *  across 754 measured profiles `agentType` was always present, `name`
 *  in 50 %, `model` in 57 %. The card must therefore cope without any
 *  single field. */
export interface SubagentRun {
  runId: string;
  name: string | null;
  agentType: string | null;
  description: string | null;
  model: string | null;
  color: string | null;
  teamName: string | null;
  startedAt: string | null;
}

export interface ChatHistoryResponse {
  events: ChatEvent[];
  session: ChatSession;
  hasMore: boolean;
  /** Absent on older backends — consumers must treat that as "cannot switch". */
  capabilities?: ChatCapabilities | null;
  /** The agent's own chat belongs to the new chat record, and that is
   *  switched off: nothing can be sent there. Absent on older backends. */
  paused?: boolean;
  /** Missing on older backends and then simply empty. Only comes with the
   *  handshake, not over the live stream: a subagent that starts AFTER loading
   *  appears only on the next fetch. */
  subagentRuns?: SubagentRun[];
  /** The session's newest todo snapshot (whole file, not just this page) or
   *  `null`. Absent on older backends. Live updates arrive as `todo` events. */
  todos?: TodoEvent | null;
}

/** The history of ONE subagent. Like a history page, but without
 *  `capabilities` (there is nothing to control) and with the profile included. */
export interface SubagentHistoryResponse extends ChatHistoryResponse {
  subagent: SubagentRun;
}

/** 404 body shared by /chat/history and /chat/stream when the agent/runtime
 *  has no transcript, no session file yet, or fails the Boss privacy gate. */
export interface NoTranscriptError {
  reason: "no_transcript";
}

/** `request()` (lib/api.ts) has no typed 404 path — it throws a plain
 *  `Error` whose message embeds the raw response body (`API 404: {"reason":
 *  "no_transcript"}`). This checks for that shape so callers (ChatView) can
 *  fall back to the no-transcript empty state even if the sidebar's
 *  `hasTranscript` derivation was wrong or stale (belt and braces — the
 *  backend's `transcript_allowed` gate is the actual source of truth). */
export function isNoTranscriptError(err: unknown): boolean {
  return err instanceof Error && err.message.includes("no_transcript");
}

/** 409 from any chat-input endpoint on an agent whose runtime has no pane to
 *  drive (host agents — Boss, Hermes, Jarvis). Not an error to shout about:
 *  the control is simply unavailable there, and the UI should say so quietly
 *  rather than offer a button that can never work. */
export function isInputNotSupportedError(err: unknown): boolean {
  return err instanceof Error && err.message.includes("input_not_supported");
}

/** 409 from `/chat/effort` when the switch was sent but could not be verified
 *  as applied. This one IS a real failure — the operator asked for something
 *  and it didn't happen, so it needs surfacing. */
export function isEffortSwitchFailedError(err: unknown): boolean {
  return err instanceof Error && err.message.includes("effort_switch_failed");
}

/** 409 from `/chat/effort` when the agent is mid-turn or sitting on an open
 *  prompt — the backend refuses rather than interrupting it. Nothing is broken
 *  and nothing needs fixing; the operator just picked the wrong moment, so this
 *  wants a "not now", not a failure. */
export function isAgentBusyError(err: unknown): boolean {
  return err instanceof Error && err.message.includes("agent_busy");
}

/** 409 from `/chat/input` when the agent's CLI is still booting. A wait, not a
 *  failure — the message hasn't been rejected, it just can't be delivered yet,
 *  so the echo says so and the send is retried once. */
export function isAgentStartingError(err: unknown): boolean {
  return err instanceof Error && err.message.includes("agent_starting");
}

/** 409 from `/chat/input`: the chat belongs to the new chat record, and that
 *  is switched off. Nothing was sent. */
export function isChatPausedError(err: unknown): boolean {
  return err instanceof Error && err.message.includes("chat_paused");
}

/** 409 from `/chat/input` when the message's first slash command would
 *  install/modify a plugin, marketplace, MCP server or skill. Operator rule
 *  (decided 12.10.2026): that needs an approval card from the phone/chat,
 *  and the card flow does not exist yet — so chat refuses it outright
 *  rather than letting the agent's own CLI act on it unsupervised. Not a
 *  bug, but a real refusal: the echo is withdrawn and the operator is told
 *  why, same as any other rejected send. */
export function isInstallBlockedError(err: unknown): boolean {
  return err instanceof Error && err.message.includes("install_blocked");
}

/** 409 from `/chat/elicitation/{id}` when the question card is no longer
 *  open — answered elsewhere, its turn ended, or the chat restarted. Not a
 *  failure: the card just says so. */
export function isQuestionOpenError(err: unknown): boolean {
  return err instanceof Error && err.message.includes("question_open");
}

export function isElicitationNotPendingError(err: unknown): boolean {
  return err instanceof Error && err.message.includes("elicitation_not_pending");
}

/** 409 from `/chat/effort` when the CLI itself said no and explained why.
 *  Distinct from `effort_switch_failed` (which means "we could not verify it"):
 *  here the outcome is known and there is a real reason to pass on. */
export function isEffortSwitchRejectedError(err: unknown): boolean {
  return err instanceof Error && err.message.includes("effort_switch_rejected");
}

/**
 * Pulls the CLI's own words out of an error body, so a rejection can be shown
 * as the reason it actually was instead of a generic failure.
 *
 * `request()` throws a plain Error whose message embeds the raw response body
 * (`API 409: {"reason":…,"message":…}`), so the JSON has to be recovered from
 * the string. Never throws: an unparseable body simply yields `null` and the
 * caller falls back to its own wording.
 */
export function extractErrorMessage(err: unknown): string | null {
  if (!(err instanceof Error)) return null;
  const start = err.message.indexOf("{");
  const end = err.message.lastIndexOf("}");
  if (start < 0 || end <= start) return null;
  try {
    const body = JSON.parse(err.message.slice(start, end + 1)) as { message?: unknown };
    return typeof body.message === "string" && body.message.trim().length > 0
      ? body.message.trim()
      : null;
  } catch {
    return null;
  }
}
