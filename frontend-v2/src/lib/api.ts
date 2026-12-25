import { forgetUnsent } from "./chatCore/outbox";
import type { Directory as CommsDirectory, Conversation as CommsConversation, CommsMessage } from "./comms";
import type {
  ActivityEvent,
  ClaudeAccountStatus,
  ClaudeLoginState,
  Agent,
  AgentMetrics,
  AgentSkillsResponse,
  AgentTemplate,
  Approval,
  Board,
  BoardMemory,
  BrowserLiveTargetsResponse,
  Credential,
  CostOverview,
  IntelligenceConfig,
  IntelligenceInsights,
  Loop,
  LoopCreate,
  LoopDetail,
  LoopUpdate,
  MetricsHistoryResponse,
  ModelCatalog,
  ModelInfo,
  OpenClawSkill,
  PromptTemplate,
  PromptTemplateCreate,
  PromptTemplateUpdate,
  ProviderTemplate,
  Project,
  ProjectPhase,
  ProjectGitInfo,
  SkillCandidate,
  ScheduledJob,
  ScheduledJobCreate,
  ScheduledJobRun,
  ScheduleJobStats,
  ScheduleHeatmapCell,
  ScheduleUpcomingFiring,
  ScheduleFiringPreview,
  SecretEntry,
  SkillsResponse,
  SlackConnectionResult,
  ChannelSettingsResponse,
  ConfigCheckItem,
  ConfigCheckRunResult,
  ConfigChecksResponse,
  TelegramConnectionResult,
  AiProviderSettingsResponse,
  HfConnectionResult,
  EmbeddingsConnectionResult,
  SystemMetrics,
  SystemStatus,
  Tag,
  Task,
  TaskChecklistItem,
  TaskComment,
  TaskDependencyInfo,
  TaskEvent,
  TaskGitInfo,
  CommitDiff,
  TaskPipelineResponse,
  Runtime,
  RuntimesResponse,
  RuntimeActionResult,
  RuntimeSchedule,
  RuntimeScheduleCreate,
  RuntimeScheduleRun,
  LMStudioModel,
  LMStudioModelsResponse,
  LMSCatalogModel,
  HFRepoInfo,
  Repo,
  RepoImportCandidate,
  RepoUpdate,
  GithubStatus,
  GithubConfigStatus,
  GithubConfigUpdate,
  ReferenceFile,
  Host,
  HostCreate,
  HostMetrics,
  HostMetricsHistory,
  HostOnboardLog,
  HostOnboardRequest,
  HostOnboardResponse,
  NodePairingCodeRequest,
  NodePairingCodeResponse,
  Device,
  DesiredState,
  SparkMetrics,
  CliPlugin,
  GithubSkillRepo,
  InstallRequestBody,
  InstallRequestResponse,
  MCPServer,
  VaultNote,
  VaultNotesListResponse,
  VaultSearchResponse,
  VaultNoteDetail,
  VaultTrackViewResponse,
  VaultGraphResponse,
  ModelPrice,
  ModelPriceCreate,
  ModelPriceUpdate,
  UnmatchedModel,
  CostByModel,
  CostTimeseries,
  CostByTask,
  FsRoot,
  FsEntry,
  FsMeta,
  FsSearchResult,
  TrashEntry,
  SessionAgent,
} from "./types";
import type {
  HeadChatHistoryResponse,
  HeadCleanupResponse,
  HeadListResponse,
  HeadPairsResponse,
  HeadRestartBody,
  HeadRun,
  HeadBusy,
  HeadStartBody,
  HeadSummary,
} from "./heads";
import type { ChatChanges } from "./chatTypes";
import type { LiveChat } from "./liveStep";
import type { ProgressRequest } from "@/components/voice/live/progress";
import type { LastNight, NightConfig, NightConfigUpdate, NightEntry, NightTonight } from "./nightShift";

import { AUTH_TOKEN_KEY, BASE_URL, getToken } from "./authToken";
import { withStreamTicket } from "./streamTicket";

export { AUTH_TOKEN_KEY, BASE_URL, getToken };
export const USER_INFO_KEY = "mc_user";

/** The signed folder-view route (backend routers/deliverable_view.py). */
const DELIVERABLE_VIEW_PREFIX = "/api/v1/deliverable-view/";

export function clearToken() {
  if (typeof window !== "undefined") {
    localStorage.removeItem(AUTH_TOKEN_KEY);
    localStorage.removeItem(USER_INFO_KEY);
  }
}

/** The operator signs out on this device: with the session goes every chat
 *  message that was typed here and never sent. A session that ran out
 *  (`clearToken` after a 401) keeps them for the same person. */
export function signOut() {
  clearToken();
  if (typeof window !== "undefined") forgetUnsent(localStorage);
}

/** A password change signs out every other session; the backend hands the
 *  calling session a fresh `access_token` in the same response. Store it at
 *  once, or the next request would 401 with the now-revoked old token. */
function adoptFreshToken<T>(res: T): T {
  const token = (res as { access_token?: unknown } | null)?.access_token;
  if (typeof token === "string" && token && typeof window !== "undefined") {
    localStorage.setItem(AUTH_TOKEN_KEY, token);
  }
  return res;
}

export function getStoredUser(): { id: string; email: string; name: string; role: string } | null {
  if (typeof window === "undefined") return null;
  try {
    const raw = localStorage.getItem(USER_INFO_KEY);
    return raw ? JSON.parse(raw) : null;
  } catch {
    return null;
  }
}

export function setStoredUser(user: { id: string; email: string; name: string; role: string }) {
  if (typeof window !== "undefined") {
    localStorage.setItem(USER_INFO_KEY, JSON.stringify(user));
  }
}

/** Text of the error thrown after a 401 sent the browser to /login. Callers
 *  show `err.message` in toasts and inline errors, so it must be in the UI
 *  language: LocaleSync (i18n/LocaleSync.tsx, mounted once in the root
 *  layout) registers the translated `common.sessionExpired` on load. English
 *  until then. */
let sessionExpiredText = "Session expired";

export function setSessionExpiredText(text: string): void {
  sessionExpiredText = text;
}

/** A 401 ended the session; the browser is already on its way to /login. */
export class SessionExpiredError extends Error {
  constructor() {
    super(sessionExpiredText);
    this.name = "SessionExpiredError";
  }
}

export async function request<T>(path: string, init?: RequestInit): Promise<T> {
  const res = await fetch(`${BASE_URL}${path}`, {
    ...init,
    cache: "no-store",
    headers: {
      "Content-Type": "application/json",
      Authorization: `Bearer ${getToken()}`,
      ...init?.headers,
    },
  });

  // Auto-redirect on 401 (expired JWT or invalid token)
  if (res.status === 401 && typeof window !== "undefined" && !path.includes("/auth/")) {
    clearToken();
    window.location.href = "/login";
    throw new SessionExpiredError();
  }

  if (!res.ok) {
    const text = await res.text().catch(() => res.statusText);
    throw new Error(`API ${res.status}: ${text}`);
  }

  if (res.status === 204) return undefined as T;
  return res.json() as Promise<T>;
}

/**
 * A read with `If-None-Match`: `null` on 304 (nothing changed — the caller
 * keeps its last answer), otherwise the body and the `ETag` to send back
 * next time. Same handling as `api.heads.history`, as a helper because the
 * chat's task reads (spec A) poll three such endpoints.
 */
export async function requestWithEtag<T>(
  path: string,
  etag?: string | null,
): Promise<{ data: T; etag: string | null } | null> {
  const res = await fetch(`${BASE_URL}${path}`, {
    cache: "no-store",
    headers: {
      Authorization: `Bearer ${getToken()}`,
      ...(etag ? { "If-None-Match": etag } : {}),
    },
  });
  if (res.status === 304) return null;
  if (res.status === 401 && typeof window !== "undefined") {
    clearToken();
    window.location.href = "/login";
    throw new SessionExpiredError();
  }
  if (!res.ok) {
    const text = await res.text().catch(() => res.statusText);
    throw new Error(`API ${res.status}: ${text}`);
  }
  return { data: (await res.json()) as T, etag: res.headers.get("ETag") };
}

/** Like request(), but returns the raw response body as text (Markdown etc.). */
export async function requestText(path: string, init?: RequestInit): Promise<string> {
  const res = await fetch(`${BASE_URL}${path}`, {
    ...init,
    cache: "no-store",
    headers: { Authorization: `Bearer ${getToken()}`, ...init?.headers },
  });
  if (res.status === 401 && typeof window !== "undefined") {
    clearToken();
    window.location.href = "/login";
    throw new SessionExpiredError();
  }
  if (!res.ok) {
    const text = await res.text().catch(() => res.statusText);
    throw new Error(`API ${res.status}: ${text}`);
  }
  return res.text();
}

// Unauthenticated request (for login/register)
async function publicRequest<T>(path: string, init?: RequestInit): Promise<T> {
  const res = await fetch(`${BASE_URL}${path}`, {
    ...init,
    headers: { "Content-Type": "application/json", ...init?.headers },
  });
  if (!res.ok) {
    const text = await res.text().catch(() => res.statusText);
    throw new Error(`API ${res.status}: ${text}`);
  }
  return res.json() as Promise<T>;
}

// ── API ─────────────────────────────────────────────────────────────────────

interface AuthUser { id: string; email: string; name: string; role: string }
interface TokenResponse { access_token: string; token_type: string; user: AuthUser }

/** Live voice brakes (voice PR 6, settings `VOICE_LIVE_*`). */
export interface VoiceLiveLimitsResponse {
  idle_hangup_s: number;
  idle_warn_s: number;
  max_call_s: number;
}

export interface VoiceLiveConfigResponse {
  enabled: boolean;
  model: string;
  voice: string;
  limits?: VoiceLiveLimitsResponse;
  budget?: { limit_usd: number; spent_usd: number; reached: boolean; resets_at: string };
}

export interface VoiceUsageBucket {
  calls: number;
  seconds: number;
  cost_usd: number;
}

export interface VoiceUsageSummary {
  enabled: boolean;
  today: VoiceUsageBucket;
  week: VoiceUsageBucket;
  budget_usd: number;
  budget_reached: boolean;
  per_minute_usd: number | null;
}

/** The areas of Jarvis's read switches (ADR-115 §3), in settings order. */
export type JarvisArea =
  | "tasks"
  | "agents_chats"
  | "models_devices"
  | "approvals"
  | "notes_knowledge"
  | "schedules_loops";
export type JarvisReadSwitch = JarvisArea | "chat_text";

/** `GET /api/v1/voice/live/jarvis` (ADR-115 PR 2). */
export interface JarvisView {
  name: string;
  persona_version: string;
  /** `available` = the area has read tools in this version. */
  areas: { id: JarvisArea; read: boolean; available: boolean }[];
  chat_text: boolean;
}

/** A chat of MC's chat record (ADR-103; S2: several per agent). */
export type RecordChat = {
  id: string;
  title: string;
  harness: string | null;
  /** The model the chat runs: the one picked for it, else its runtime's
   *  current model (null = unknown, never a name from before a switch). */
  model: string | null;
  /** true = a model was picked for this chat; false = it follows its runtime. */
  modelPinned?: boolean;
  legacyAgentId: string | null;
  /** The agent's own chat — the one the agent row already stands for. */
  agentDefault: boolean;
  nativeSessionId: string | null;
  pinned: boolean;
  archived: boolean;
  /** The chat stands still: MC would not write down what is said here. */
  paused?: boolean;
  /** Deleted in the chat list, restorable until the purge (never listed). */
  deleted?: boolean;
  /** The history was cleared at this instant (only later events show). */
  clearedAt?: string | null;
  lastActivityAt: string | null;
  /** When the chat was made — the stable order of an agent's chats. */
  createdAt: string | null;
  /** The runtime the chat runs on (its pair: harness × runtime × model). */
  runtimeId?: string | null;
  /** The chat lives in the chat core (ADR-117) and opens in the new chat
   *  view (`lib/chatDoor.ts`). Missing on an older backend = false. */
  core?: boolean;
  /** List rows only: the program's display name ("omp", "Claude Code") and
   *  the box the runtime runs on ("Box A + Box B"); null = none known. */
  harnessLabel?: string | null;
  boxName?: string | null;
  /** The model catalogue's display name for `model`, when it has one (never made up). */
  modelLabel?: string | null;
};

/** The record's chat list. `enabled: false` while the record is off;
 *  `coreOn: false` while the chat core does not run (no new core chat). */
export type RecordChatList = { chats: RecordChat[]; enabled?: boolean; coreOn?: boolean };

/** One hit of the record's message search (`GET /chat-record/search`, #1068):
 *  the best message of one chat. `highlight` = [start, end) of the match in
 *  `snippet`, in UTF-16 units — plain JavaScript string indices. */
export type RecordSearchHit = {
  chatId: string;
  chatTitle: string | null;
  agentId: string | null;
  eventId: string;
  /** The record session the message sits in (an earlier session of the
   *  chat opens there, ADR-106). Absent on an older backend. */
  sessionId?: string | null;
  kind: string;
  role: string;
  ts: string | null;
  snippet: string;
  highlight: [number, number];
  match?: string;
  matches?: number;
};

/** `enabled: false` while CHAT_RECORD_ENABLED is off (200, no hits). */
export type RecordSearchResult = { hits: RecordSearchHit[]; enabled: boolean; truncated?: boolean };

/** One side of a chat switch (ADR-105): what the chat ran on before, or
 *  runs on after. `sessionId` is the native session (never shown). */
export type SwitchPair = {
  harness: string | null;
  runtimeId: string | null;
  model: string | null;
  sessionId?: string | null;
  /** `from` only: the chat had no model of its own (followed its runtime). */
  followsRuntime?: boolean;
};

/** A `kind=switch` row of the record (`chat_switch.switch_out`). The
 *  record writes it BEFORE any process is touched (F14) and the harness
 *  reports how it ended — so `pending` is a real, visible state. */
export type SwitchRow = {
  eventId: string;
  seq?: number;
  ts: string;
  status: "pending" | "done" | "failed";
  /** model_only = same harness and runtime; restart = new session with the
   *  handoff package; switch_back = back to the session before. */
  path: "model_only" | "restart" | "switch_back" | "not_started";
  mode?: string | null;
  from?: SwitchPair | null;
  to?: SwitchPair | null;
  package?: string | null;
  estTokens?: number;
  realTokens?: number | null;
  truncated?: boolean;
  messagesIncluded?: number;
  messagesTotal?: number;
  /** omp found the old session again (`session/load`): no package used. */
  nativeResume?: boolean;
  error?: { code: string; detail?: string | null } | null;
  finishedAt?: string | null;
};

/** One page of a chat's record (oldest first). `event` is the raw payload. */
export type RecordHistory = {
  events: { id: string; seq: number; sessionId: string; event: Record<string, unknown> | null }[];
  hasMore: boolean;
};

export type SwitchRequest = {
  harness: string;
  runtimeId: string | null;
  model?: string | null;
  /** Only after a 409 `turn_running`, and only a value its `options` named. */
  mode?: string;
};

/** A refused switch, read from the `API <status>: <body>` error `request`
 *  throws. `options` = what the server can do while a turn runs (409
 *  `turn_running`); the UI offers exactly these and nothing else. */
export type SwitchRefusal = { status: number; code: string; options: string[]; message: string | null };

export function switchRefusal(err: unknown): SwitchRefusal | null {
  if (!(err instanceof Error)) return null;
  const m = /^API (\d{3}): ([\s\S]*)$/.exec(err.message);
  if (!m) return null;
  let detail: Record<string, unknown> = {};
  try {
    const body = JSON.parse(m[2]) as { detail?: unknown };
    if (body.detail && typeof body.detail === "object") detail = body.detail as Record<string, unknown>;
  } catch {
    /* not JSON — a proxy page; the status alone still says something */
  }
  const code = typeof detail.code === "string" ? detail.code : typeof detail.reason === "string" ? detail.reason : "unknown";
  const options = Array.isArray(detail.options) ? detail.options.filter((o): o is string => typeof o === "string") : [];
  const message = typeof detail.message === "string" ? detail.message : null;
  return { status: Number(m[1]), code, options, message };
}

export const api = {
  // ── Chat record (ADR-103) ─────────────────────────────────────────────────
  // 404 `chat_record_disabled` while CHAT_RECORD_ENABLED is off — callers
  // treat any failure as "no record chats".
  chatRecord: {
    listChats: () => request<RecordChatList>("/api/v1/chat-record/chats"),
    /** What each chat that works or waits does right now (the list's live
     *  line). Read only; an empty list while the chat core is off. */
    liveChats: () => request<{ chats: LiveChat[] }>("/api/v1/chat-record/chats/live"),
    /** A new, empty chat on an agent's harness (S2) — "New chat" → pick an
     *  agent. Admins only (403 otherwise); no title, so its row reads
     *  "<agent> · chat <n>" in the viewer's own language. */
    createChat: (agentId: string, options: { core?: boolean; id?: string } = {}) =>
      request<RecordChat>("/api/v1/chat-record/chats", {
        method: "POST",
        // `core: true` begins the chat in the chat core (409
        // `core_is_not_on` while the core does not run).
        // `id`: made by the caller; asking again with it gives the chat
        // that exists (an answer that was lost never makes a second chat).
        body: JSON.stringify({ agentId, ...(options.core ? { core: true } : {}), ...(options.id ? { id: options.id } : {}) }),
      }),
    /** Messages of every chat the viewer can see — one best hit per chat
     *  (concept "Suche", P3/P5). Flag off: `{hits: [], enabled: false}`. */
    search: (q: string, limit = 8) =>
      request<RecordSearchResult>(
        `/api/v1/chat-record/search?q=${encodeURIComponent(q)}&limit=${limit}`,
      ),
    history: (chatId: string, limit = 200) =>
      request<RecordHistory>(`/api/v1/chat-record/chats/${encodeURIComponent(chatId)}/history?limit=${limit}`),
    /** Rename, pin / unpin, archive / unarchive (the chat list's row menu).
     *  Admins only; the agent's default chat refuses `archived` (409). */
    updateChat: (chatId: string, body: { title?: string; pinned?: boolean; archived?: boolean }) =>
      request<RecordChat>(`/api/v1/chat-record/chats/${encodeURIComponent(chatId)}`, {
        method: "PATCH",
        body: JSON.stringify(body),
      }),
    /** Delete from the chat list: a soft delete — `restoreChat` undoes it
     *  until the purge (30 days). The default chat refuses (409). */
    deleteChat: (chatId: string) =>
      request<RecordChat>(`/api/v1/chat-record/chats/${encodeURIComponent(chatId)}`, { method: "DELETE" }),
    restoreChat: (chatId: string) =>
      request<RecordChat>(`/api/v1/chat-record/chats/${encodeURIComponent(chatId)}/restore`, { method: "POST" }),
    /** Clear a chat's history (an agent's main chat, which cannot be
     *  deleted): it stays in the list, empty. `unclearChat` with the returned
     *  `previousClearedAt` undoes it. Refuses a working chat (409 `busy`). */
    clearChat: (chatId: string) =>
      request<RecordChat & { previousClearedAt: string | null }>(
        `/api/v1/chat-record/chats/${encodeURIComponent(chatId)}/clear`,
        { method: "POST" },
      ),
    unclearChat: (chatId: string, previousClearedAt: string | null, clearedAt: string | null) =>
      request<RecordChat>(`/api/v1/chat-record/chats/${encodeURIComponent(chatId)}/unclear`, {
        method: "POST",
        // `clearedAt` = the clear this undo belongs to; a later clear from
        // another device makes it 409 `superseded` (nothing changes).
        body: JSON.stringify({ previousClearedAt, clearedAt }),
      }),
    /** Move a chat to another pair (ADR-105). Refusals come as errors —
     *  read them with `switchRefusal`. */
    switchChat: (chatId: string, body: SwitchRequest) =>
      request<SwitchRow | { eventId: null; status: "done"; path: "not_started" }>(
        `/api/v1/chat-record/chats/${encodeURIComponent(chatId)}/switch`,
        { method: "POST", body: JSON.stringify(body) },
      ),
    /** Back to the pair before the last switch (F6/F7). */
    switchBack: (chatId: string, mode?: string) =>
      request<SwitchRow>(`/api/v1/chat-record/chats/${encodeURIComponent(chatId)}/switch-back`, {
        method: "POST",
        body: JSON.stringify(mode ? { mode } : {}),
      }),
  },
  // ── Auth ──────────────────────────────────────────────────────────────────
  auth: {
    setupRequired: () => publicRequest<{ setup_required: boolean }>("/api/v1/auth/setup-required"),
    login: (email: string, password: string) =>
      publicRequest<TokenResponse>("/api/v1/auth/login", { method: "POST", body: JSON.stringify({ email, password }) }),
    register: (email: string, name: string, password: string) =>
      publicRequest<TokenResponse>("/api/v1/auth/register", { method: "POST", body: JSON.stringify({ email, name, password }) }),
    me: () => request<AuthUser & { preferred_name?: string; avatar_url?: string; timezone?: string }>("/api/v1/auth/me"),
    /** Is the first-run setup wizard still due for the caller? (admins only;
     *  installs older than the marker are never pending — see lib/firstRun.ts) */
    firstRun: () => request<{ wizard_pending: boolean }>("/api/v1/auth/first-run"),
    /** Can this session confirm a dangerous action with its password? */
    stepUpAvailability: () => request<import("./mcUpdate").StepUpAvailability>("/api/v1/auth/step-up"),
    /** Confirm the password again → a single-use token (5 min) for ONE
     *  dangerous request. Wrong password = 401 under /auth/ (no sign-out). */
    stepUp: (password: string) =>
      request<{ step_up_token: string; expires_in: number }>("/api/v1/auth/step-up", {
        method: "POST",
        body: JSON.stringify({ password }),
      }),
    completeFirstRun: () =>
      request<{ wizard_pending: boolean }>("/api/v1/auth/first-run/complete", { method: "POST" }),
    updateProfile: (data: { name?: string; preferred_name?: string; timezone?: string; current_password?: string; new_password?: string }) =>
      request<AuthUser & { preferred_name?: string; avatar_url?: string; timezone?: string; access_token?: string }>("/api/v1/auth/me", { method: "PATCH", body: JSON.stringify(data) }).then(adoptFreshToken),
    users: {
      list: () => request<(AuthUser & { is_active: boolean; has_password: boolean; created_at: string })[]>("/api/v1/auth/users"),
      create: (data: { email: string; name: string; password: string; role?: string }) =>
        request<AuthUser>("/api/v1/auth/users", { method: "POST", body: JSON.stringify(data) }),
      update: (id: string, data: { name?: string; role?: string; is_active?: boolean; password?: string }) =>
        request<AuthUser & { access_token?: string }>(`/api/v1/auth/users/${id}`, { method: "PATCH", body: JSON.stringify(data) }).then(adoptFreshToken),
    },
  },

  // ── System ──────────────────────────────────────────────────────────────────
  system: {
    version: () =>
      request<{ current: string; latest: string | null; release_url: string | null; update_available: boolean }>(
        "/api/v1/system/version",
      ),
    status: () => request<SystemStatus>("/api/v1/system/status"),
    alerts: () => request<import("./homeAlerts").HomeAlertsResponse>("/api/v1/system/alerts"),
    dailyMetrics: () => request<import("./usage").DailyMetrics>("/api/v1/system/daily-metrics"),
    journeys: () => request<import("./journeys").JourneysResponse>("/api/v1/system/journeys"),
    metrics: () => request<SystemMetrics>("/api/v1/system/metrics"),
    metricsHistory: () => request<MetricsHistoryResponse>("/api/v1/system/metrics/history"),
    mode: () => request<import("./types").SystemModeMeta>("/api/v1/system/mode"),
    setMode: (mode: import("./types").SystemMode, reason: string = "") =>
      request<import("./types").SystemModeMeta>("/api/v1/system/mode", {
        method: "PUT",
        body: JSON.stringify({ mode, reason }),
      }),
    /** Self-update from Settings (ADR-094, routers/system_update.py). Admin
     *  only; 404 while the feature switch is off, 409 on a managed install.
     *  `start` and `rollback` need a fresh step-up token (auth.stepUp). */
    update: {
      preflight: (expectedTarget?: string | null) =>
        request<import("./mcUpdate").UpdatePreflight>("/api/v1/system/update/preflight", {
          method: "POST",
          body: JSON.stringify(expectedTarget ? { expected_target: expectedTarget } : {}),
        }),
      status: () => request<import("./mcUpdate").UpdateStatus>("/api/v1/system/update/status"),
      history: (limit = 20) =>
        request<{ runs: import("./mcUpdate").UpdateHistoryRun[] }>(`/api/v1/system/update/history?limit=${limit}`),
      start: (expectedTarget: string, stepUpToken: string) =>
        request<{ run_id?: string; state?: string; target?: string; started?: boolean; up_to_date?: boolean; current?: string }>(
          "/api/v1/system/update/start",
          {
            method: "POST",
            headers: { "X-MC-Step-Up": stepUpToken },
            body: JSON.stringify({ expected_target: expectedTarget }),
          },
        ),
      rollback: (runId: string | null, stepUpToken: string) =>
        request<{ run_id?: string; state?: string; phase?: string; cancel_requested?: boolean; ok?: boolean }>(
          "/api/v1/system/update/rollback",
          {
            method: "POST",
            headers: { "X-MC-Step-Up": stepUpToken },
            body: JSON.stringify(runId ? { run_id: runId } : {}),
          },
        ),
      resume: (runId: string | null) =>
        request<{ resumed?: boolean; run_id?: string; state?: string }>("/api/v1/system/update/resume", {
          method: "POST",
          body: JSON.stringify(runId ? { run_id: runId } : {}),
        }),
    },
  },

  // ── Intelligence ──────────────────────────────────────────────────────────────
  intelligence: {
    insights: () => request<IntelligenceInsights>("/api/v1/intelligence/insights"),
    costs: (days = 30, includeSessions = false) =>
      request<CostOverview>(`/api/v1/intelligence/costs?days=${days}&include_sessions=${includeSessions}`),
    reports: (limit?: number) => request<BoardMemory[]>(`/api/v1/intelligence/reports${limit ? `?limit=${limit}` : ""}`),
    config: () => request<IntelligenceConfig>("/api/v1/intelligence/config"),
    updateConfig: (data: IntelligenceConfig) =>
      request<IntelligenceConfig>("/api/v1/intelligence/config", { method: "PUT", body: JSON.stringify(data) }),
    trigger: () => request<{ analyzed_at: string }>("/api/v1/intelligence/trigger", { method: "POST" }),
    byModel: (days = 30) =>
      request<CostByModel[]>(`/api/v1/intelligence/costs/by-model?days=${days}`),
    timeseries: (days = 30) =>
      request<CostTimeseries[]>(`/api/v1/intelligence/costs/timeseries?days=${days}`),
    byTask: (days = 30, limit = 10) =>
      request<CostByTask[]>(`/api/v1/intelligence/costs/by-task?days=${days}&limit=${limit}`),
    // tz: the browser's IANA zone, so days and weeks end at the operator's midnight.
    byWeek: (weeks = 6, tz?: string) =>
      request<import("./usage").UsageByWeek>(
        `/api/v1/intelligence/costs/by-week?weeks=${weeks}${tz ? `&tz=${encodeURIComponent(tz)}` : ""}`,
      ),
    byDay: (days = 182, tz?: string) =>
      request<import("./insights").UsageByDay>(
        `/api/v1/intelligence/costs/by-day?days=${days}${tz ? `&tz=${encodeURIComponent(tz)}` : ""}`,
      ),
  },

  // ── Page usage (E0 beacon; the POST lives in lib/pageBeacon.ts) ─────────────
  usage: {
    pages: (weeks = 1) => request<import("./usage").PageViews>(`/api/v1/usage/pages?weeks=${weeks}`),
  },

  // ── Files (global filesystem browser, /api/v1/files/*) ──────────────────────
  // Browses deliverables / workspaces / vault / … as named roots. Binaries
  // (`/content`) are fetched via `fetchBlob` because <img>/<iframe> can't carry
  // a Bearer header — same gotcha as knowledge.getAttachmentUrl.
  files: {
    roots: () =>
      request<{ roots: FsRoot[]; native_open_available: boolean }>("/api/v1/files/roots"),

    list: (root: string, subpath?: string) => {
      const qs = new URLSearchParams({ root });
      if (subpath) qs.set("subpath", subpath);
      return request<{ root: string; subpath: string; entries: FsEntry[] }>(
        `/api/v1/files/list?${qs.toString()}`,
      );
    },

    search: (params: {
      q: string; type?: string; agent?: string; root?: string; limit?: number; offset?: number;
    }) => {
      const qs = new URLSearchParams(
        Object.fromEntries(
          Object.entries(params).filter(([, v]) => v != null).map(([k, v]) => [k, String(v)]),
        ),
      ).toString();
      return request<{ results: FsSearchResult[]; has_more: boolean }>(`/api/v1/files/search?${qs}`);
    },

    meta: (root: string, subpath: string) => {
      const qs = new URLSearchParams({ root, subpath }).toString();
      return request<FsMeta>(`/api/v1/files/meta?${qs}`);
    },

    /** BASE-prefixed URL to the raw bytes. The `<img>`/`<iframe>` element can't
     *  carry a Bearer header, so binary consumers use `fetchBlob` instead;
     *  `download` links can use this directly (see fetchBlob fallback). */
    contentUrl: (root: string, subpath: string, download = false): string => {
      const qs = new URLSearchParams({ root, subpath });
      if (download) qs.set("download", "true");
      return `${BASE_URL}/api/v1/files/content?${qs.toString()}`;
    },

    /** Fetch file bytes with the Bearer header and wrap in an object URL.
     *  Caller MUST revokeObjectURL when done (see useAuthBlob pattern). */
    fetchBlob: async (root: string, subpath: string): Promise<string> => {
      const res = await fetch(api.files.contentUrl(root, subpath), {
        headers: { Authorization: `Bearer ${getToken()}` },
      });
      if (!res.ok) {
        const text = await res.text().catch(() => res.statusText);
        throw new Error(`API ${res.status}: ${text}`);
      }
      return URL.createObjectURL(await res.blob());
    },

    /** Reveal in Finder / open with default app. Non-200 means "not available
     *  here" (409 container-only, 501 native open unavailable) — callers treat
     *  any throw as "hide the Finder button", never surface the raw error. */
    open: (root: string, subpath: string, reveal: boolean) =>
      request<{ ok: boolean; available: boolean }>("/api/v1/files/open", {
        method: "POST",
        body: JSON.stringify({ root, subpath, reveal }),
      }),

    reindex: () =>
      request<{ ok: boolean }>("/api/v1/files/reindex", { method: "POST" }),

    /** Move files to the trash (~/.mc/.trash) — recoverable, never a hard delete.
     *  POST (not DELETE-with-body) to match the backend contract and keep
     *  client/server in sync. Returns what was trashed vs. skipped (with reason)
     *  plus how many linked deliverables cascaded. */
    delete: (root: string, subpaths: string[]) =>
      request<{
        trashed: { root: string; subpath: string; trash_path: string }[];
        skipped: { root?: string; subpath: string; reason: string }[];
        cascaded_deliverables: number;
      }>("/api/v1/files/delete", {
        method: "POST",
        body: JSON.stringify({ root, subpaths }),
      }),

    /** Operator-gated trash (~/.mc/.trash) management: list the soft-deleted
     *  files, restore them to their original root (re-indexed), or purge them
     *  for good. All three require Role.OPERATOR — identical to `delete`. */
    trash: {
      list: () =>
        request<{ entries: TrashEntry[] }>("/api/v1/files/trash"),

      /** Restore files back to their original root. Each id is validated
       *  before any move; failures land in `skipped` with a reason rather
       *  than aborting the batch. */
      restore: (trash_ids: string[]) =>
        request<{
          restored: { trash_id: string; root: string; subpath: string }[];
          skipped: { trash_id: string; reason: string }[];
        }>("/api/v1/files/trash/restore", {
          method: "POST",
          body: JSON.stringify({ trash_ids }),
        }),

      /** Hard-delete files from the trash — the one irreversible path. */
      purge: (trash_ids: string[]) =>
        request<{
          purged: string[];
          skipped: { trash_id: string; reason: string }[];
        }>("/api/v1/files/trash/purge", {
          method: "POST",
          body: JSON.stringify({ trash_ids }),
        }),
    },
  },

  // ── Model Prices ──────────────────────────────────────────────────────────────
  modelPrices: {
    list: () => request<ModelPrice[]>("/api/v1/model-prices"),
    create: (data: ModelPriceCreate) =>
      request<ModelPrice>("/api/v1/model-prices", {
        method: "POST",
        body: JSON.stringify(data),
      }),
    update: (id: string, data: ModelPriceUpdate) =>
      request<ModelPrice>(`/api/v1/model-prices/${id}`, {
        method: "PATCH",
        body: JSON.stringify(data),
      }),
    delete: (id: string) =>
      request<void>(`/api/v1/model-prices/${id}`, { method: "DELETE" }),
    unmatched: () => request<UnmatchedModel[]>("/api/v1/model-prices/unmatched"),
    recompute: (from_ts?: string) =>
      request<{ updated: number }>("/api/v1/model-prices/recompute", {
        method: "POST",
        body: JSON.stringify({ from_ts: from_ts ?? null }),
      }),
  },

  // ── Vault ─────────────────────────────────────────────────────────────────────
  vault: {
    list: (params?: { agent?: string; type?: string; limit?: number; offset?: number }) => {
      const qs = new URLSearchParams(
        Object.fromEntries(
          Object.entries(params ?? {}).filter(([, v]) => v != null).map(([k, v]) => [k, String(v)])
        )
      ).toString();
      return request<VaultNotesListResponse>(`/api/v1/vault/notes${qs ? `?${qs}` : ""}`);
    },

    search: (params: { q: string; agent?: string; type?: string; limit?: number }) => {
      const qs = new URLSearchParams(
        Object.fromEntries(
          Object.entries(params).filter(([, v]) => v != null).map(([k, v]) => [k, String(v)])
        )
      ).toString();
      return request<VaultSearchResponse>(`/api/v1/vault/search?${qs}`);
    },

    get: (path: string) =>
      request<VaultNoteDetail>(`/api/v1/vault/note/${encodeURIComponent(path)}`),

    create: (body: {
      title: string;
      content: string;
      type?: string;
      tags?: string[];
      agent?: string;
    }) =>
      request<{
        ok: boolean;
        path: string;
        frontmatter: Record<string, unknown>;
        content: string;
      }>(`/api/v1/vault/note`, {
        method: "POST",
        body: JSON.stringify(body),
      }),

    update: (
      path: string,
      body: { title?: string; content?: string; tags?: string[] },
    ) =>
      request<{
        ok: boolean;
        path: string;
        frontmatter: Record<string, unknown>;
        content: string;
      }>(`/api/v1/vault/note/${encodeURIComponent(path)}`, {
        method: "PATCH",
        body: JSON.stringify(body),
      }),

    trackView: (path: string) =>
      request<VaultTrackViewResponse>("/api/v1/vault/track-view", {
        method: "POST",
        body: JSON.stringify({ path }),
      }),

    // Phase E task bracket — fetch every vault note that shares a `task`
    // frontmatter field. Used by the Reading Panel's "Verwandt" section to
    // surface the rest of the task's output once the operator opens any single hit.
    related: (taskId: string) =>
      request<{
        task_id: string;
        count: number;
        notes: VaultNote[];
      }>(`/api/v1/vault/related/${encodeURIComponent(taskId)}`),

    // Phase 4-followup: URL to the raw binary attachment for a deliverable
    // wrapper. Same auth gotcha as knowledge.getAttachmentUrl — `<img>` and
    // `<iframe>` can't carry a Bearer header, so consumers fetch as blob and
    // wrap in URL.createObjectURL. Returns a BASE-prefixed absolute URL so
    // `fetch(url, {headers: {Authorization}})` works from any component.
    getAttachmentUrl: (deliverableId: string): string =>
      `${BASE_URL}/api/v1/vault/attachment/${encodeURIComponent(deliverableId)}`,

    graph: (params?: { cluster?: boolean; heatmap?: string; similarity_edges?: boolean }) => {
      const qs = new URLSearchParams();
      if (params?.cluster !== undefined) qs.set("cluster", String(params.cluster));
      if (params?.heatmap) qs.set("heatmap", params.heatmap);
      // similarity_edges defaults to true on the backend; the Qdrant
      // round-trip per node makes cold builds 1-4 s. Callers should
      // typically pass false for fast UX (see useVaultGraph).
      if (params?.similarity_edges !== undefined) qs.set("similarity_edges", String(params.similarity_edges));
      const s = qs.toString();
      return request<VaultGraphResponse>(`/api/v1/vault/graph${s ? `?${s}` : ""}`);
    },

    backrefs: (path: string) =>
      request<{ path: string; backrefs: Array<{ path: string; title: string; agent: string }> }>(
        `/api/v1/vault/note/${encodeURIComponent(path)}/backrefs`,
      ),

    delete: (path: string) =>
      request<{ ok: boolean; path: string; trashed_to: string; backrefs: number }>(
        `/api/v1/vault/note/${encodeURIComponent(path)}`,
        { method: "DELETE" },
      ),

    trash: {
      list: () =>
        request<{
          count: number;
          items: Array<{
            trash_filename: string;
            original_path: string | null;
            trashed_at: string | null;
            title: string;
            agent: string;
            type: string;
            tags: string[];
            date: string;
            size_bytes: number;
          }>;
        }>("/api/v1/vault/_trash"),

      restore: (trashFilename: string) =>
        request<{ ok: boolean; path: string }>(
          `/api/v1/vault/_trash/${encodeURIComponent(trashFilename)}/restore`,
          { method: "POST" },
        ),

      purge: (trashFilename: string) =>
        request<{ ok: boolean; filename: string }>(
          `/api/v1/vault/_trash/${encodeURIComponent(trashFilename)}`,
          { method: "DELETE" },
        ),
    },

    topics: (k?: number) => {
      const qs = k != null ? `?k=${k}` : "";
      return request<{ topics: { cluster_id: number; label: string; note_count: number; top_notes: string[]; agents: string[] }[]; total_notes: number }>(
        `/api/v1/vault/topics${qs}`,
      );
    },
  },

  // ── Boards ──────────────────────────────────────────────────────────────────
  boards: {
    list: () => request<Board[]>("/api/v1/boards"),
    create: (data: Partial<Board>) =>
      request<Board>("/api/v1/boards", { method: "POST", body: JSON.stringify(data) }),
    get: (id: string) => request<Board>(`/api/v1/boards/${id}`),
    update: (id: string, data: Partial<Board>) =>
      request<Board>(`/api/v1/boards/${id}`, { method: "PATCH", body: JSON.stringify(data) }),
    delete: (id: string) =>
      request<void>(`/api/v1/boards/${id}`, { method: "DELETE" }),
    snapshot: (id: string) => request<{ board: Board; agents: Agent[]; tasks: Task[]; memory: BoardMemory[] }>(`/api/v1/boards/${id}/snapshot`),
  },

  // ── Projects ────────────────────────────────────────────────────────────────
  projects: {
    list: (boardId: string) => request<Project[]>(`/api/v1/boards/${boardId}/projects`),
    create: (boardId: string, data: Partial<Project>) =>
      request<Project>(`/api/v1/boards/${boardId}/projects`, { method: "POST", body: JSON.stringify(data) }),
    get: (boardId: string, id: string) => request<Project>(`/api/v1/boards/${boardId}/projects/${id}`),
    update: (boardId: string, id: string, data: Partial<Project>) =>
      request<Project>(`/api/v1/boards/${boardId}/projects/${id}`, { method: "PATCH", body: JSON.stringify(data) }),
    delete: (boardId: string, id: string) =>
      request<void>(`/api/v1/boards/${boardId}/projects/${id}`, { method: "DELETE" }),
    phases: (projectId: string) =>
      request<ProjectPhase[]>(`/api/v1/projects/${projectId}/phases`),
    gitInfo: (boardId: string, projectId: string) =>
      request<ProjectGitInfo>(`/api/v1/boards/${boardId}/projects/${projectId}/git-info`),
    initRepo: (boardId: string, projectId: string) =>
      request<{ github_repo_url: string; github_repo_name: string }>(
        `/api/v1/boards/${boardId}/projects/${projectId}/init-repo`,
        { method: "POST" }
      ),
    deliverables: (boardId: string, projectId: string) =>
      request<import("./types").TaskDeliverable[]>(`/api/v1/boards/${boardId}/projects/${projectId}/deliverables`),
  },

  // Planner disabled 2026-04-11 (Boss autonomy overhaul). Backend router returns 404.
  // The research router that reused PlannerMessage was removed in E5.

  skillLab: {
    candidates: (boardId?: string) =>
      request<SkillCandidate[]>(`/api/v1/skill-lab/candidates${boardId ? `?board_id=${boardId}` : ""}`),
    updateCandidate: (id: string, data: Partial<SkillCandidate>) =>
      request<SkillCandidate>(`/api/v1/skill-lab/candidates/${id}`, { method: "PATCH", body: JSON.stringify(data) }),
  },

  // ── Tasks ───────────────────────────────────────────────────────────────────
  tasks: {
    pipeline: (boardId: string) =>
      request<TaskPipelineResponse>(`/api/v1/boards/${boardId}/tasks/pipeline`),
    hierarchy: (boardId: string, taskId: string) =>
      request<import("./types").TaskHierarchy>(`/api/v1/boards/${boardId}/tasks/${taskId}/hierarchy`),
    list: (boardId: string, params?: { status?: string; agent_id?: string; project_id?: string; parent_task_id?: string }) => {
      const qs = new URLSearchParams(
        Object.fromEntries(Object.entries(params ?? {}).filter(([, v]) => v != null)) as Record<string, string>
      ).toString();
      return request<Task[]>(`/api/v1/boards/${boardId}/tasks${qs ? `?${qs}` : ""}`);
    },
    subtasks: (boardId: string, parentTaskId: string) =>
      request<Task[]>(`/api/v1/boards/${boardId}/tasks?parent_task_id=${parentTaskId}`),
    /** `defer_dispatch: true` skips the server's normal auto-dispatch-on-create
     *  (ADR-054 follow-up, C2 review fix) — used when reference files are
     *  staged so the agent brief isn't built before they've been uploaded.
     *  Follow up with `dispatchDeferred` once the uploads are done. */
    create: (boardId: string, data: Partial<Task> & { defer_dispatch?: boolean }) =>
      request<Task>(`/api/v1/boards/${boardId}/tasks`, { method: "POST", body: JSON.stringify(data) }),
    get: (boardId: string, id: string) => request<Task>(`/api/v1/boards/${boardId}/tasks/${id}`),
    update: (boardId: string, id: string, data: Partial<Task>) =>
      request<Task>(`/api/v1/boards/${boardId}/tasks/${id}`, { method: "PATCH", body: JSON.stringify(data) }),
    delete: (boardId: string, id: string) =>
      request<void>(`/api/v1/boards/${boardId}/tasks/${id}`, { method: "DELETE" }),
    reorder: (boardId: string, items: { id: string; sort_order: number; status?: string }[]) =>
      request<{ updated: number }>(`/api/v1/boards/${boardId}/tasks/reorder`, { method: "PATCH", body: JSON.stringify(items) }),
    /** Fetch up a task created with `defer_dispatch: true` once its reference
     *  uploads are done. 409 means the task moved on some other way (no
     *  longer inbox/undispatched) — callers should tolerate that, not treat
     *  it as a hard failure. */
    dispatchDeferred: (boardId: string, taskId: string) =>
      request<{ status: string }>(`/api/v1/boards/${boardId}/tasks/${taskId}/dispatch`, { method: "POST" }),
    dependencies: (boardId: string, taskId: string) =>
      request<TaskDependencyInfo[]>(`/api/v1/boards/${boardId}/tasks/${taskId}/dependencies`),
    events: (boardId: string, taskId: string) =>
      request<TaskEvent[]>(`/api/v1/boards/${boardId}/tasks/${taskId}/events`),
    timeline: (boardId: string, taskId: string) =>
      request<import("./types").TaskTimelineResponse>(`/api/v1/boards/${boardId}/tasks/${taskId}/timeline`),
    comments: {
      list: (boardId: string, taskId: string) =>
        request<TaskComment[]>(`/api/v1/boards/${boardId}/tasks/${taskId}/comments`),
      create: (boardId: string, taskId: string, content: string, comment_type?: string) =>
        request<TaskComment>(`/api/v1/boards/${boardId}/tasks/${taskId}/comments`, {
          method: "POST",
          body: JSON.stringify({ content, ...(comment_type ? { comment_type } : {}) }),
        }),
    },
    /** comm_v2 user-side thread API — NOT board-scoped (`/api/v1/tasks/...`).
     *  Shape: mc-ui-redesign/04-thread-read-api-shape.md. Works on every task
     *  status incl. `done` (post-`done` delivery is the fixed bug). */
    thread: {
      list: (taskId: string, opts?: { sinceSeq?: number; beforeSeq?: number; limit?: number }) => {
        const qs = new URLSearchParams();
        if (opts?.sinceSeq != null) qs.set("since_seq", String(opts.sinceSeq));
        if (opts?.beforeSeq != null) qs.set("before_seq", String(opts.beforeSeq));
        if (opts?.limit != null) qs.set("limit", String(opts.limit));
        const suffix = qs.toString() ? `?${qs}` : "";
        return request<import("./types").TaskThreadResponse>(`/api/v1/tasks/${taskId}/thread${suffix}`);
      },
      /** POST returns only ids (no seq/full message) — callers refetch a
       *  `sinceSeq` delta to append the new message. `replyTo` = an open
       *  question's id: answers it and resumes a task waiting on it. */
      post: (taskId: string, body: string, opts?: { replyTo?: string }) =>
        request<{ message_id: string; thread_id: string; task_status: string }>(
          `/api/v1/tasks/${taskId}/thread/messages`,
          { method: "POST", body: JSON.stringify({ body, ...(opts?.replyTo ? { reply_to: opts.replyTo } : {}) }) },
        ),
      markRead: (taskId: string, lastReadSeq: number) =>
        request<void>(`/api/v1/tasks/${taskId}/thread/read`, {
          method: "POST",
          body: JSON.stringify({ last_read_seq: lastReadSeq }),
        }),
    },
    deliverables: {
      list: (
        boardId: string,
        taskId: string,
        opts?: { includeSubtasks?: boolean; depth?: number },
      ) => {
        const qs = new URLSearchParams();
        if (opts?.includeSubtasks) qs.set("include_subtasks", "true");
        if (opts?.depth != null) qs.set("depth", String(opts.depth));
        const suffix = qs.toString() ? `?${qs.toString()}` : "";
        return request<import("./types").TaskDeliverable[]>(
          `/api/v1/boards/${boardId}/tasks/${taskId}/deliverables${suffix}`,
        );
      },
      open: (
        boardId: string,
        taskId: string,
        deliverableId: string,
        body: { reveal: boolean; subpath?: string },
      ) =>
        request<{ ok: boolean }>(
          `/api/v1/boards/${boardId}/tasks/${taskId}/deliverables/${deliverableId}/open`,
          { method: "POST", body: JSON.stringify(body) },
        ),
      directory: (boardId: string, taskId: string, deliverableId: string, subpath?: string) =>
        request<import("./types").DeliverableDirectory>(
          `/api/v1/boards/${boardId}/tasks/${taskId}/deliverables/${deliverableId}/directory${subpath ? `?subpath=${encodeURIComponent(subpath)}` : ""}`,
        ),
      /** Signed, short-lived URL of an HTML page's FOLDER, for the sandboxed
       *  preview frame of a multi-file page (its CSS, images, scripts load
       *  from the same folder). `subpath` = the page inside a folder
       *  deliverable; left out for a single-file deliverable. The frame
       *  only ever gets a URL of the view route — anything else throws. */
      viewUrl: async (
        boardId: string,
        taskId: string,
        deliverableId: string,
        subpath?: string,
      ): Promise<string> => {
        const { url } = await request<{ url: string; expires_in: number }>(
          `/api/v1/boards/${boardId}/tasks/${taskId}/deliverables/${deliverableId}/view-url`,
          { method: "POST", body: JSON.stringify({ subpath: subpath ?? null }) },
        );
        if (typeof url !== "string" || !url.startsWith(DELIVERABLE_VIEW_PREFIX)) {
          throw new Error("unexpected view URL");
        }
        return `${BASE_URL}${url}`;
      },
    },
    workspace: {
      list: (boardId: string, taskId: string, subpath?: string) =>
        request<import("./types").TaskWorkspaceListing>(
          `/api/v1/boards/${boardId}/tasks/${taskId}/workspace/list${subpath ? `?subpath=${encodeURIComponent(subpath)}` : ""}`,
        ),
      contentUrl: (boardId: string, taskId: string, subpath: string, download = false): string => {
        const qs = new URLSearchParams({ subpath });
        if (download) qs.set("download", "true");
        return `${BASE_URL}/api/v1/boards/${boardId}/tasks/${taskId}/workspace/content?${qs.toString()}`;
      },
    },
    /** Run record ("Laufakte") — task-scoped, NOT board-scoped. JSON for the
     *  Summary tab, Markdown for "Copy as Markdown", and the Vault export
     *  (operator role; overwrites only its own runs/<id>-laufakte.md). */
    runRecord: (taskId: string) =>
      request<import("./types").RunRecord>(`/api/v1/tasks/${taskId}/run-record`),
    runRecordMarkdown: (taskId: string) => requestText(`/api/v1/tasks/${taskId}/run-record.md`),
    runRecordToVault: (taskId: string) =>
      request<{ path: string }>(`/api/v1/tasks/${taskId}/run-record/to-vault`, { method: "POST" }),
    checklist: {
      list: (boardId: string, taskId: string) =>
        request<TaskChecklistItem[]>(`/api/v1/boards/${boardId}/tasks/${taskId}/checklist`),
    },
    /** Is this assigned inbox task waiting for its agent's model? */
    modelWait: (boardId: string, taskId: string) =>
      request<import("./types").TaskModelWait>(`/api/v1/boards/${boardId}/tasks/${taskId}/model-wait`),
    gitInfo: (boardId: string, taskId: string) =>
      request<TaskGitInfo>(`/api/v1/boards/${boardId}/tasks/${taskId}/git-info`),
    gitDiff: (boardId: string, taskId: string, commit: string) =>
      request<CommitDiff>(`/api/v1/boards/${boardId}/tasks/${taskId}/git-diff?commit=${encodeURIComponent(commit)}`),
    review: (boardId: string, taskId: string, body: { decision: "approve" | "request_changes" | "hold"; comment: string }) =>
      request<{ status: string; decision: string }>(`/api/v1/boards/${boardId}/tasks/${taskId}/review`, {
        method: "POST",
        body: JSON.stringify(body),
      }),
    promote: (boardId: string, taskId: string) =>
      request<Task>(`/api/v1/boards/${boardId}/tasks/${taskId}/promote`, { method: "POST" }),
    stop: (boardId: string, taskId: string, reason: string = "") =>
      request<Task>(`/api/v1/boards/${boardId}/tasks/${taskId}/stop`, {
        method: "POST",
        body: JSON.stringify({ reason }),
      }),
    resume: (boardId: string, taskId: string) =>
      request<Task>(`/api/v1/boards/${boardId}/tasks/${taskId}/resume`, {
        method: "POST",
      }),
    transcript: (taskId: string, limit?: number) =>
      request<import("./types").TaskTranscriptResponse>(
        `/api/v1/tasks/${taskId}/transcript${limit ? `?limit=${limit}` : ""}`
      ),
  },

  // ── Sessions Chat (routers/agent_chat.py) ────────────────────────────────────
  // Live chat view over an agent's Claude Code transcript. 404 body on
  // history/stream is `{"reason":"no_transcript"}` (NoTranscriptError,
  // chatTypes.ts) — callers check `err instanceof Error` + message parsing,
  // same as every other `request()` 404 in this file (no typed error class).
  chat: {
    /** The history of a subagent run of this session.
     *  `runId` is encoded even though the endpoint only accepts known values
     *  anyway — a value that ends up as a path segment in a URL is
     *  encoded without having to think about it first. */
    subagentHistory: (
      agentId: string,
      runId: string,
      params?: { limit?: number; beforeUuid?: string },
    ) => {
      const qs = new URLSearchParams();
      if (params?.limit != null) qs.set("limit", String(params.limit));
      if (params?.beforeUuid) qs.set("before_uuid", params.beforeUuid);
      const suffix = qs.toString() ? `?${qs.toString()}` : "";
      return request<import("./chatTypes").SubagentHistoryResponse>(
        `/api/v1/agents/${agentId}/chat/subagent/${encodeURIComponent(runId)}${suffix}`,
      );
    },
    /** A tool picture (chat package P2). Bearer-authenticated like the
     *  rest of the chat — fetch it (useAuthBlob), never put it in `<img src>`.
     *  `thumb` = small WebP for the card, `full` = metadata-free original. */
    mediaUrl: (agentId: string, mediaId: string, variant: "thumb" | "full" = "thumb"): string =>
      `${BASE_URL}/api/v1/agents/${encodeURIComponent(agentId)}/chat/media/${encodeURIComponent(mediaId)}?variant=${variant}`,
    /** Is the engine the agent is bound to answering a request right now?
     *  Asked only while a live row is quiet; per ENGINE, not per agent.
     *  `engine: null` = unknown (never read as busy). */
    engine: (agentId: string) =>
      request<import("./chatTypes").ChatEngineActivity>(
        `/api/v1/agents/${encodeURIComponent(agentId)}/chat/engine`,
      ),
    /** The tasks of this chat (spec A): live ones + the newest finished
     *  ones as cards. `null` = 304, keep the last answer. */
    tasks: (agentId: string, params: { limit?: number; etag?: string | null } = {}) =>
      requestWithEtag<import("./chatTypes").ChatTasksResponse>(
        `/api/v1/agents/${encodeURIComponent(agentId)}/chat/tasks${params.limit != null ? `?limit=${params.limit}` : ""}`,
        params.etag,
      ),
    /** One task's steps, slim, across all attempts. `after` = the last
     *  cursor; `open` = ids of rows whose current form is wanted back. */
    taskSteps: (
      agentId: string,
      taskId: string,
      params: { limit?: number; after?: string | null; open?: string[]; etag?: string | null } = {},
    ) => {
      const q = new URLSearchParams();
      if (params.limit != null) q.set("limit", String(params.limit));
      if (params.after) q.set("after", params.after);
      if (params.open && params.open.length > 0) q.set("open", params.open.slice(0, 50).join(","));
      const qs = q.toString();
      return requestWithEtag<import("./chatTypes").TaskStepsResponse>(
        `/api/v1/agents/${encodeURIComponent(agentId)}/chat/tasks/${encodeURIComponent(taskId)}/steps${qs ? `?${qs}` : ""}`,
        params.etag,
      );
    },
    /** One step in full (`rowId` like `1:13`, or `live`). */
    taskStepDetail: (agentId: string, taskId: string, rowId: string, params: { etag?: string | null } = {}) =>
      requestWithEtag<import("./chatTypes").TaskStepDetail | import("./chatTypes").TaskStepLiveDetail>(
        `/api/v1/agents/${encodeURIComponent(agentId)}/chat/tasks/${encodeURIComponent(taskId)}/steps/${encodeURIComponent(rowId)}`,
        params.etag,
      ),
    history: (agentId: string, params?: { limit?: number; beforeUuid?: string }) => {
      const qs = new URLSearchParams();
      if (params?.limit != null) qs.set("limit", String(params.limit));
      if (params?.beforeUuid) qs.set("before_uuid", params.beforeUuid);
      const suffix = qs.toString() ? `?${qs.toString()}` : "";
      return request<import("./chatTypes").ChatHistoryResponse>(
        `/api/v1/agents/${agentId}/chat/history${suffix}`,
      );
    },
    // ── Changes panel actions (part 3) — operator-only, each needs `confirm`
    // (the server refuses without it). Errors keep the backend's
    // `{"reason": …}` body in the message (see `actionReason`).
    revertFile: (agentId: string, path: string) =>
      request<import("./chatTypes").ChatRevertResult>(`/api/v1/agents/${agentId}/chat/revert`, {
        method: "POST",
        body: JSON.stringify({ path, confirm: true }),
      }),
    commitDraft: (agentId: string) =>
      request<import("./chatTypes").ChatCommitDraft>(`/api/v1/agents/${agentId}/chat/commit/draft`),
    commit: (agentId: string, message: string) =>
      request<import("./chatTypes").ChatCommitResult>(`/api/v1/agents/${agentId}/chat/commit`, {
        method: "POST",
        body: JSON.stringify({ message, confirm: true }),
      }),
    prDraft: (agentId: string) =>
      request<import("./chatTypes").ChatPrDraft>(`/api/v1/agents/${agentId}/chat/pr/draft`),
    openPr: (agentId: string, title: string) =>
      request<import("./chatTypes").ChatPrResult>(`/api/v1/agents/${agentId}/chat/pr`, {
        method: "POST",
        body: JSON.stringify({ title, confirm: true }),
      }),
    // Normalizes CRLF/CR to LF before sending — the backend's C0 control-char
    // filter 422s on a bare \r (agent_chat.py's _DISALLOWED_CONTROL_CHARS),
    // which a pasted Windows-origin clipboard or a textarea's native line
    // endings can easily carry.
    sendText: (agentId: string, text: string) =>
      request<void>(`/api/v1/agents/${agentId}/chat/input`, {
        method: "POST",
        body: JSON.stringify({ text: text.replace(/\r\n/g, "\n").replace(/\r/g, "\n") }),
      }),
    // `chatId` on every chat control: a further chat of the agent (chat
    // record S2) — its own session, queue, cards and settings. Left out = the
    // agent's own chat, the request exactly as before.
    sendKeys: (agentId: string, keys: string[], chatId?: string) =>
      request<void>(`/api/v1/agents/${agentId}/chat/keys`, {
        method: "POST",
        body: JSON.stringify(chatId ? { keys, chatId } : { keys }),
      }),
    /** Headless (ACP) agents only: takes back the follow-ups the chat daemon
     *  is holding behind the running reply. `dropped` comes from the daemon,
     *  oldest first — a message that already started as a turn is not in it.
     *  409 `input_not_supported` for TUI agents (their CLI keeps the queue). */
    clearQueue: (agentId: string, chatId?: string) =>
      request<{ dropped: string[] }>(`/api/v1/agents/${agentId}/chat/queue/clear`, {
        method: "POST",
        ...(chatId ? { body: JSON.stringify({ chatId }) } : {}),
      }),
    // 204 on success. Two distinct 409s the caller must tell apart:
    // `input_not_supported` (host agents — no pane to drive, the control is
    // simply unavailable) and `effort_switch_failed` (the switch was sent but
    // couldn't be verified as applied — a real error worth surfacing).
    // `level` is a plain string on purpose: the set of levels comes from the
    // backend (`GET /chat/history` -> `capabilities.effortLevels`), and a union
    // pinned here would have to be edited every time a harness gains one. The
    // backend is the allowlist — it 422s on anything it doesn't accept.
    setEffort: (agentId: string, level: string, chatId?: string) =>
      request<void>(`/api/v1/agents/${agentId}/chat/effort`, {
        method: "POST",
        body: JSON.stringify(chatId ? { level, chatId } : { level }),
      }),
    /** Answer to a follow-up question card (P3). `content` only on `accept`.
     *  409 `elicitation_not_pending` = the card is no longer open. */
    answerElicitation: (
      agentId: string,
      elicitationId: string,
      action: "accept" | "decline" | "cancel",
      content?: Record<string, unknown>,
      chatId?: string,
      /** Of a permission: its fingerprint, so that nobody allows what he did not see. */
      question?: string | null,
    ) =>
      request<{ status: string; stopped?: boolean }>(
        `/api/v1/agents/${agentId}/chat/elicitation/${encodeURIComponent(elicitationId)}`,
        {
          method: "POST",
          body: JSON.stringify({
            ...(action === "accept" ? { action, content } : { action }),
            ...(chatId ? { chatId } : {}),
            ...(question ? { question } : {}),
          }),
        },
      ),
    /** Plan mode on/off (P3) — only values from `capabilities.modeOptions`. */
    setMode: (agentId: string, mode: string, chatId?: string) =>
      request<void>(`/api/v1/agents/${agentId}/chat/mode`, {
        method: "POST",
        body: JSON.stringify(chatId ? { mode, chatId } : { mode }),
      }),
    /** Uploads a file and returns the path under which the agent can
     *  read it. FormData sets its own multipart boundary, so it bypasses
     *  `request` (same pattern as references.upload).
     *
     *  The error text is passed through instead of swallowed: "too large" is
     *  the one rejection the user could not see when picking the file,
     *  and silent swallowing was explicitly not wanted. */
    uploadAttachment: async (
      agentId: string,
      file: File,
      signal?: AbortSignal,
    ): Promise<import("./chatTypes").ChatAttachment> => {
      const fd = new FormData();
      fd.append("file", file);
      const res = await fetch(`${BASE_URL}/api/v1/agents/${agentId}/chat/attachment`, {
        method: "POST",
        body: fd,
        signal,
        headers: { Authorization: `Bearer ${getToken()}` },
      });
      if (!res.ok) {
        let detail = res.statusText;
        try {
          const body = await res.json();
          detail = body?.detail ?? body?.reason ?? detail;
        } catch {
          /* not JSON — the status text remains the best information */
        }
        throw new Error(String(detail));
      }
      return res.json();
    },
    diff: (agentId: string, scope: "worktree" | "last-commit" = "worktree") =>
      request<CommitDiff>(`/api/v1/agents/${agentId}/chat/diff?scope=${scope}`),
    changes: (agentId: string) =>
      request<ChatChanges>(`/api/v1/agents/${agentId}/chat/changes`),
    streamUrl: (agentId: string) => sseUrls.chat(agentId),
  },

  // ── Reference Files (ADR-054) ────────────────────────────────────────────────
  // Operator-uploaded example/asset files for tasks & projects. Agents read
  // them directly — their paths flow into the dispatch directive automatically.
  references: {
    /** Upload bypasses the json-encoding default of `request` — FormData must
     *  set its own multipart boundary in the Content-Type header (same
     *  pattern as knowledge.uploadAttachment). */
    upload: async (
      target: { taskId: string } | { projectId: string },
      file: File,
      note?: string,
    ): Promise<ReferenceFile> => {
      const fd = new FormData();
      fd.append("file", file);
      if ("taskId" in target) fd.append("task_id", target.taskId);
      else fd.append("project_id", target.projectId);
      if (note) fd.append("note", note);
      const res = await fetch(`${BASE_URL}/api/v1/references/upload`, {
        method: "POST",
        body: fd,
        headers: { Authorization: `Bearer ${getToken()}` },
      });
      if (!res.ok) {
        const text = await res.text().catch(() => res.statusText);
        throw new Error(`API ${res.status}: ${text}`);
      }
      return res.json();
    },
    list: (target: { taskId: string } | { projectId: string }) => {
      const qs = new URLSearchParams(
        "taskId" in target ? { task_id: target.taskId } : { project_id: target.projectId },
      ).toString();
      return request<ReferenceFile[]>(`/api/v1/references?${qs}`);
    },
    downloadUrl: (id: string): string => `${BASE_URL}/api/v1/references/${id}/download`,
    /** The download route requires a Bearer header, which `<a href>` can't
     *  carry — fetch as blob and wrap in an object URL (same gotcha as
     *  knowledge.getAttachmentUrl / files.fetchBlob). */
    fetchBlob: async (id: string): Promise<string> => {
      const res = await fetch(api.references.downloadUrl(id), {
        headers: { Authorization: `Bearer ${getToken()}` },
      });
      if (!res.ok) {
        const text = await res.text().catch(() => res.statusText);
        throw new Error(`API ${res.status}: ${text}`);
      }
      return URL.createObjectURL(await res.blob());
    },
    remove: (id: string) => request<void>(`/api/v1/references/${id}`, { method: "DELETE" }),
  },

  // ── Prompt Library (Benchmark Studio core, PR 2) ────────────────────────────
  promptTemplates: {
    list: (params?: { q?: string; tag?: string }) => {
      const qs = new URLSearchParams();
      if (params?.q) qs.set("q", params.q);
      if (params?.tag) qs.set("tag", params.tag);
      const suffix = qs.toString() ? `?${qs.toString()}` : "";
      return request<PromptTemplate[]>(`/api/v1/prompt-templates${suffix}`);
    },
    get: (id: string) => request<PromptTemplate>(`/api/v1/prompt-templates/${id}`),
    create: (data: PromptTemplateCreate) =>
      request<PromptTemplate>("/api/v1/prompt-templates", {
        method: "POST",
        body: JSON.stringify(data),
      }),
    update: (id: string, data: PromptTemplateUpdate) =>
      request<PromptTemplate>(`/api/v1/prompt-templates/${id}`, {
        method: "PATCH",
        body: JSON.stringify(data),
      }),
    remove: (id: string) =>
      request<void>(`/api/v1/prompt-templates/${id}`, { method: "DELETE" }),
  },

  // ── Agents ──────────────────────────────────────────────────────────────────
  agents: {
    list: (boardId?: string, includeUnassigned?: boolean, includeArchived?: boolean) => {
      const params = new URLSearchParams();
      if (boardId) params.set("board_id", boardId);
      if (includeUnassigned) params.set("include_unassigned", "true");
      if (includeArchived) params.set("include_archived", "true");
      const qs = params.toString();
      return request<Agent[]>(`/api/v1/agents${qs ? `?${qs}` : ""}`);
    },
    create: (data: {
      name: string;
      emoji?: string;
      role?: string;
      model?: string;
      board_id?: string;
      is_board_lead?: boolean;
      context_max?: number;
      agent_runtime?: string;
      runtime_id?: string;
      harness?: string;
      scopes?: string[];
      soul_md?: string;
      skill_filter?: string[] | null;
      cli_plugins?: string[] | null;
    }) =>
      request<Agent>("/api/v1/agents", { method: "POST", body: JSON.stringify(data) }),
    get: (id: string) => request<Agent>(`/api/v1/agents/${id}`),
    update: (id: string, data: Partial<Agent>, opts?: { restart?: boolean }) =>
      request<Agent>(
        `/api/v1/agents/${id}${opts?.restart ? "?restart=true" : ""}`,
        { method: "PATCH", body: JSON.stringify(data) }
      ),
    /**
     * Phase 15 T3.1/T3.2 — dry-run runtime switch preview.
     * Returns the same shape as a real switch (image_switched + warnings +
     * old/new runtime summaries) without mutating anything. Used by the
     * confirm modal in AgentDetailPage to surface compatibility warnings
     * and image-rebuild duration upfront.
     */
    previewRuntimeSwitch: (
      id: string,
      data: { runtime_id: string; force_when_in_progress?: boolean; harness?: import("@/lib/types").Harness },
    ) =>
      request<import("@/lib/types").RuntimeSwitchPreview>(
        `/api/v1/agents/${id}/preview-runtime-switch`,
        { method: "POST", body: JSON.stringify(data) },
      ),
    /**
     * Phase 15 T2.2 — atomic runtime switch with force flag. Thin wrapper
     * over PATCH /agents/{id} that always passes force_when_in_progress so
     * the UI doesn't have to flatten it into the generic Partial<Agent>.
     */
    switchRuntime: (
      id: string,
      runtime_id: string | null,
      opts?: {
        force_when_in_progress?: boolean;
        harness?: import("@/lib/types").Harness;
        /** Task #26 — default True (backend default). Pass False to opt
         *  out of the automatic post-switch restart. */
        restart_after_switch?: boolean;
      },
    ) =>
      request<Agent & { _switch?: import("@/lib/types").RuntimeSwitchPreview }>(
        `/api/v1/agents/${id}`,
        {
          method: "PATCH",
          body: JSON.stringify({
            runtime_id,
            force_when_in_progress: opts?.force_when_in_progress ?? false,
            ...(opts?.harness ? { harness: opts.harness } : {}),
            ...(opts?.restart_after_switch === undefined
              ? {}
              : { restart_after_switch: opts.restart_after_switch }),
          }),
        },
      ),
    runtimeSwitchProgress: (id: string) =>
      request<import("@/lib/types").RuntimeSwitchProgress>(
        `/api/v1/agents/${id}/runtime-switch-progress`
      ),
    delete: (id: string) => request<void>(`/api/v1/agents/${id}`, { method: "DELETE" }),
    archive: (id: string) =>
      request<{ id: string; archived_at: string | null }>(`/api/v1/agents/${id}/archive`, { method: "POST" }),
    restore: (id: string) =>
      request<{ id: string; archived_at: string | null }>(`/api/v1/agents/${id}/restore`, { method: "POST" }),
    /** The seal of a sealed place, for its chat (ADR-110 7a). */
    seal: (id: string) => request<import("@/lib/types").AgentSeal>(`/api/v1/agents/${id}/seal`),
    /** Admin only, confirmed: the sealed place is removed, the row stays as an ordinary place. */
    unseal: (id: string) =>
      request<{ id: string; sealed: false; ok: boolean }>(`/api/v1/agents/${id}/unseal`, {
        method: "POST",
        body: JSON.stringify({ confirm: true }),
      }),
    config: {
      all: (id: string) => request<Record<string, string | null>>(`/api/v1/agents/${id}/config`),
      get: (id: string, fileType: string) =>
        request<{ file_type: string; content: string | null }>(`/api/v1/agents/${id}/config/${fileType}`),
      update: (id: string, fileType: string, content: string) =>
        request<{ saved: boolean; gateway_sync: boolean; warnings: string[] }>(
          `/api/v1/agents/${id}/config/${fileType}`,
          { method: "PUT", body: JSON.stringify({ content }) }
        ),
    },
    reset: (id: string) =>
      request<unknown>(`/api/v1/agents/${id}/reset`, { method: "POST" }),
    previewSoul: (data: {
      name: string;
      emoji?: string;
      role?: string;
      soul_md?: string;
      board_id?: string;
      is_board_lead?: boolean;
      scopes?: string[];
    }): Promise<{ soul_md: string }> =>
      request("/api/v1/agents/preview-soul", { method: "POST", body: JSON.stringify(data) }),
    healthCheck: (id: string): Promise<import("@/lib/types").AgentReadiness> =>
      request(`/api/v1/agents/${id}/health-check`, { method: "POST" }),
    provision: (id: string): Promise<{ status: string; token?: string | null; launchctl_command?: string; plist_loaded?: boolean; workspace_path?: string }> =>
      request(`/api/v1/agents/${id}/provision`, { method: "POST", body: JSON.stringify({}) }),
    heartbeat: (id: string) =>
      request<unknown>(`/api/v1/agents/${id}/heartbeat`, { method: "POST" }),
    metrics: {
      list: (id: string, period?: string) =>
        request<AgentMetrics[]>(`/api/v1/agents/${id}/metrics${period ? `?period=${period}` : ""}`),
      summary: (id: string) =>
        request<Record<string, unknown>>(`/api/v1/agents/${id}/metrics/summary`),
      comparison: () => request<Record<string, unknown>[]>("/api/v1/agents/metrics/comparison"),
    },
    // Phase 31 / OCS-15: legacy `provision` (OpenClaw) removed.
    // CLI Bridge Provisioning
    // NOTE: rename to `provision` deferred to Phase 32+ housekeeping per PATTERNS.md gotcha.
    provisionCli: (id: string, opts?: { model?: string; system_prompt?: string; extra_plugins?: string[] }) =>
      request<{ provision_status: string; token: string | null; bridge_result: unknown }>(`/api/v1/agents/${id}/provision`, {
        method: "POST",
        body: JSON.stringify(opts ?? {}),
      }),
    restartWorker: (id: string) =>
      request<{ ok: boolean; agent: string; session: string }>(`/api/v1/agents/${id}/restart-worker`, {
        method: "POST",
      }),
    restartContainer: (id: string) =>
      request<{ ok: boolean; container: string; state: string }>(`/api/v1/agents/${id}/restart`, {
        method: "POST",
      }),
    startContainer: (id: string) =>
      request<{ ok: boolean; container: string; state: string }>(`/api/v1/agents/${id}/start`, {
        method: "POST",
      }),
    stopContainer: (id: string) =>
      request<{ ok: boolean; container: string; state: string }>(`/api/v1/agents/${id}/stop`, {
        method: "POST",
      }),
    forceRecreateContainer: (id: string, force = false) =>
      request<{ ok: boolean; container: string; state: string; duration_seconds: number }>(
        `/api/v1/agents/${id}/force-recreate${force ? "?force=true" : ""}`,
        { method: "POST" },
      ),
    localMemory: {
      list: (id: string) =>
        request<{
          directory: string;
          files: { name: string; size: number; content: string; truncated: boolean }[];
          container_state?: string;
        }>(`/api/v1/agents/${id}/local-memory`),
      delete: (id: string, filename: string) =>
        request<{ ok: boolean; deleted: string }>(
          `/api/v1/agents/${id}/local-memory/${encodeURIComponent(filename)}`,
          { method: "DELETE" },
        ),
    },
    restartHost: (id: string) =>
      request<{ ok: boolean; action: string; agent: string }>(`/api/v1/host-agents/${id}/restart`, {
        method: "POST",
      }),
    // Task #19 (2026-08-08): full process-level restart (orphan sweep +
    // launchctl kickstart/unload-load fallback + pgrep-verified success) —
    // stronger than restartHost above, which only kickstarts the plist and
    // trusts launchctl's own exit code.
    restartHostProcess: (id: string) =>
      request<{
        ok: boolean;
        agent: string;
        label: string;
        orphans_killed: string[];
        kickstart_output: string;
        fallback_used: boolean;
        process_running: boolean;
        running_pids: string[];
      }>(`/api/v1/host-agents/${id}/restart-process`, { method: "POST" }),
    startHost: (id: string) =>
      request<{ ok: boolean; action: string; agent: string }>(`/api/v1/host-agents/${id}/start`, {
        method: "POST",
      }),
    stopHost: (id: string) =>
      request<{ ok: boolean; action: string; agent: string }>(`/api/v1/host-agents/${id}/stop`, {
        method: "POST",
      }),
    listDockerSessions: () =>
      request<(SessionAgent & { container_state: string })[]>(`/api/v1/docker-sessions/agents`),
    listHostSessions: () =>
      request<(SessionAgent & { session_name: string; session_running: boolean })[]>(
        `/api/v1/host-sessions/agents`,
      ),
    syncConfig: (id: string, opts?: { fileTypes?: string[]; restart?: boolean }) => {
      const query = opts?.restart ? "?restart=true" : "";
      return request<{
        synced: Record<string, string>;
        runtime?: string;
        restart?: { status: string; container: string };
      }>(`/api/v1/agents/${id}/sync-config${query}`, {
        method: "POST",
        body: JSON.stringify(opts?.fileTypes ? { file_types: opts.fileTypes } : {}),
      });
    },
    // Specialized Agents Setup
    setupSpecialized: (boardId: string, provision?: boolean) =>
      request<{
        created: { id: string; name: string; emoji: string; model: string | null; token: string }[];
        count: number;
        note: string;
      }>("/api/v1/agents/setup-specialized", {
        method: "POST",
        body: JSON.stringify({ board_id: boardId, provision: provision ?? false }),
      }),
    // Setup coordination (regenerate templates + USER.md + MEMORY.md)
    setupCoordination: (boardSlug = "mc-dev") =>
      request<{ board: string; agents: unknown[] }>("/api/v1/agents/setup-coordination", {
        method: "POST",
        body: JSON.stringify({ board_slug: boardSlug, sync_to_gateway: true }),
      }),
    // Change board assignment
    assignBoard: (id: string, boardId: string | null) =>
      request<Agent>(`/api/v1/agents/${id}/assign-board`, {
        method: "PATCH",
        body: JSON.stringify({ board_id: boardId }),
      }),
    taskSessions: (id: string, limit?: number) =>
      request<import("./types").TaskSessionInfo[]>(
        `/api/v1/agents/${id}/task-sessions${limit ? `?limit=${limit}` : ""}`
      ),
    cli: {
      sessions: (agentId: string) =>
        request<{ task_id: string; session: string; elapsed_seconds: number }[]>(
          `/api/v1/agents/${agentId}/cli-sessions`
        ),
      input: (agentId: string, taskId: string, text: string) =>
        request<{ ok: boolean }>(`/api/v1/agents/${agentId}/terminal/${taskId}/input`, {
          method: "POST",
          body: JSON.stringify({ text }),
        }),
      kill: (agentId: string, taskId: string) =>
        request<{ ok: boolean }>(`/api/v1/agents/${agentId}/terminal/${taskId}`, {
          method: "DELETE",
        }),
      /** Async: fetches a single-use stream ticket (never the login token). */
      wsUrl: (agentId: string, taskId: string): Promise<string> =>
        withStreamTicket(`${wsBase()}/api/v1/agents/${agentId}/terminal/${taskId}/ws`),
    },
  },

  // ── Agent Templates ─────────────────────────────────────────────────────────
  agentTemplates: {
    list: () => request<AgentTemplate[]>("/api/v1/agent-templates"),
    create: (data: { name: string; emoji?: string; role?: string; default_model?: string; soul_md?: string; skills?: string[] }) =>
      request<AgentTemplate>("/api/v1/agent-templates", { method: "POST", body: JSON.stringify(data) }),
    update: (id: string, data: Partial<AgentTemplate>) =>
      request<AgentTemplate>(`/api/v1/agent-templates/${id}`, { method: "PATCH", body: JSON.stringify(data) }),
    delete: (id: string) =>
      request<void>(`/api/v1/agent-templates/${id}`, { method: "DELETE" }),
    instantiate: (id: string, data: { board_id: string; model?: string; name?: string; runtime_id?: string; harness?: string }) =>
      request<{ agent: Agent; token: string }>(`/api/v1/agent-templates/${id}/instantiate`, {
        method: "POST",
        body: JSON.stringify(data),
      }),
  },

  // ── Approvals ───────────────────────────────────────────────────────────────
  approvals: {
    list: () => request<Approval[]>("/api/v1/approvals"),
    resolve: (id: string, status: "approved" | "rejected", note?: string) =>
      request<Approval>(`/api/v1/approvals/${id}`, {
        method: "PATCH",
        body: JSON.stringify({ status, resolver_note: note }),
      }),
  },

  // ── Talking across harnesses (ADR-100 §4) — operator, read-only ─────────────
  comms: {
    directory: () => request<CommsDirectory>("/api/v1/comms/directory"),
    conversations: () =>
      request<{ conversations: CommsConversation[] }>("/api/v1/comms/conversations"),
    messages: (threadId: string) =>
      request<{ conversation: CommsConversation; messages: CommsMessage[] }>(
        `/api/v1/comms/conversations/${encodeURIComponent(threadId)}/messages`,
      ),
  },

  // ── Install Requests ────────────────────────────────────────────────────────
  installRequests: {
    create: (body: InstallRequestBody) =>
      request<InstallRequestResponse>("/api/v1/agent/install-requests", {
        method: "POST",
        body: JSON.stringify(body),
      }),
  },

  // ── MCP Servers ──────────────────────────────────────────────────────────────
  mcpServers: {
    list: (): Promise<MCPServer[]> =>
      request<MCPServer[]>("/api/v1/mcp-servers"),
    get: (name: string): Promise<MCPServer> =>
      request<MCPServer>(`/api/v1/mcp-servers/${encodeURIComponent(name)}`),
    setForAgent: (agentId: string, servers: string[] | null): Promise<unknown> =>
      request<unknown>(`/api/v1/agents/${agentId}/mcp-servers`, {
        method: "PATCH",
        body: JSON.stringify({ mcp_servers: servers }),
      }),
    create: (data: {
      name: string;
      transport: "stdio" | "http" | "sse";
      command?: string;
      args?: string[];
      url?: string;
      description?: string;
    }): Promise<MCPServer> =>
      request<MCPServer>("/api/v1/mcp-servers", {
        method: "POST",
        body: JSON.stringify(data),
      }),
    delete: (name: string): Promise<{ ok: boolean; cleaned_agents: string[] }> =>
      request<{ ok: boolean; cleaned_agents: string[] }>(
        `/api/v1/mcp-servers/${encodeURIComponent(name)}`,
        { method: "DELETE" }
      ),
  },

  // ── Memory (board-scoped, backwards compatible) ─────────────────────────────
  memory: {
    list: (boardId: string, params?: { memory_type?: string; source?: string; pinned_only?: boolean }) => {
      const qs = new URLSearchParams(params as Record<string, string>).toString();
      return request<BoardMemory[]>(`/api/v1/boards/${boardId}/memory${qs ? `?${qs}` : ""}`);
    },
    create: (boardId: string, data: Partial<BoardMemory>) =>
      request<BoardMemory>(`/api/v1/boards/${boardId}/memory`, { method: "POST", body: JSON.stringify(data) }),
    update: (boardId: string, id: string, data: Partial<BoardMemory>) =>
      request<BoardMemory>(`/api/v1/boards/${boardId}/memory/${id}`, { method: "PATCH", body: JSON.stringify(data) }),
    delete: (boardId: string, id: string) =>
      request<void>(`/api/v1/boards/${boardId}/memory/${id}`, { method: "DELETE" }),
  },

  // ── Knowledge Base (global / agent / cross-board) ──────────────────────────
  knowledge: {
    list: (params?: {
      memory_type?: string; source?: string; agent_id?: string;
      board_id?: string; auto_generated?: string; pinned_only?: string;
      search?: string; limit?: number; offset?: number;
      scope?: "global" | "board" | "agent" | "all";
    }) => {
      const qs = new URLSearchParams(
        Object.fromEntries(Object.entries(params ?? {}).filter(([, v]) => v != null).map(([k, v]) => [k, String(v)]))
      ).toString();
      return request<BoardMemory[]>(`/api/v1/knowledge${qs ? `?${qs}` : ""}`);
    },
    timeline: (params?: { days?: number; agent_id?: string }) => {
      const qs = new URLSearchParams(
        Object.fromEntries(Object.entries(params ?? {}).filter(([, v]) => v != null).map(([k, v]) => [k, String(v)]))
      ).toString();
      return request<BoardMemory[]>(`/api/v1/knowledge/timeline${qs ? `?${qs}` : ""}`);
    },
    get: (id: string) =>
      request<{ entry: BoardMemory; linked: BoardMemory[] }>(`/api/v1/knowledge/${id}`),
    create: (data: {
      content: string; title?: string; tags?: string[]; memory_type?: string;
      source?: string; board_id?: string; agent_id?: string;
      linked_ids?: string[]; auto_generated?: boolean;
    }) =>
      request<BoardMemory>("/api/v1/knowledge", { method: "POST", body: JSON.stringify(data) }),
    update: (id: string, data: Partial<BoardMemory>) =>
      request<BoardMemory>(`/api/v1/knowledge/${id}`, { method: "PATCH", body: JSON.stringify(data) }),
    delete: (id: string) =>
      request<void>(`/api/v1/knowledge/${id}`, { method: "DELETE" }),
    // ── Phase 5 MSY-03: attachments ──────────────────────────────────────
    /** Upload an attachment to a knowledge entry.
     *  Bypasses the json-encoding default of `request` because FormData
     *  must set its own multipart boundary in the Content-Type header. */
    uploadAttachment: async (id: string, file: File): Promise<{
      path: string; mime_type: string; size_bytes: number; original_name: string;
    }> => {
      const fd = new FormData();
      fd.append("file", file);
      const res = await fetch(`${BASE_URL}/api/v1/knowledge/${id}/attachments`, {
        method: "POST",
        body: fd,
        // No Content-Type — let the browser set the multipart boundary.
        headers: { Authorization: `Bearer ${getToken()}` },
      });
      if (!res.ok) {
        const text = await res.text().catch(() => res.statusText);
        throw new Error(`API ${res.status}: ${text}`);
      }
      return res.json();
    },
    /** Returns the URL for a stored attachment (BASE-prefixed, encoded filename).
     *  The `<img>` element CANNOT carry a Bearer header, so AttachmentThumb
     *  fetches via `request`-equivalent and uses URL.createObjectURL. */
    getAttachmentUrl: (id: string, filename: string): string =>
      `${BASE_URL}/api/v1/knowledge/${id}/attachments/${encodeURIComponent(filename)}`,
    /** Remove a single attachment file + drop it from the entry's array. */
    deleteAttachment: (id: string, filename: string) =>
      request<void>(
        `/api/v1/knowledge/${id}/attachments/${encodeURIComponent(filename)}`,
        { method: "DELETE" },
      ),
    // ── Phase 5 MSY-02: MERGE-Badge user-confirm endpoints ───────────────
    /** Merge SOURCE into TARGET — appends source content + tags + linked_ids
     *  to target, deletes source row + its Qdrant vector. Idempotent. */
    mergeInto: (id: string, targetId: string) =>
      request<{ merged_into: string; deleted: string }>(
        `/api/v1/knowledge/${id}/merge_into/${targetId}`,
        { method: "POST" },
      ),
    /** Clear merge_candidate_id, keep both entries side-by-side. */
    keepBoth: (id: string) =>
      request<{ kept_both: string }>(
        `/api/v1/knowledge/${id}/keep_both`,
        { method: "POST" },
      ),
    /** Clear merge_candidate_id + tag entry as user-reviewed-unrelated for
     *  future-similarity suppression. */
    markUnrelated: (id: string) =>
      request<{ marked_unrelated: string }>(
        `/api/v1/knowledge/${id}/unrelated`,
        { method: "POST" },
      ),
    stats: (params?: { agent_id?: string; board_id?: string }) => {
      const qs = new URLSearchParams(
        Object.fromEntries(Object.entries(params ?? {}).filter(([, v]) => v != null).map(([k, v]) => [k, String(v)]))
      ).toString();
      return request<{ stats: Record<string, number>; total: number }>(`/api/v1/knowledge/stats${qs ? `?${qs}` : ""}`);
    },
    /** List memories filtered by layer (semantic/agent/episodic).
     *  Maps each layer to its memory_types from memory_indexing.py. */
    listByLayer: (layer: "semantic" | "agent" | "episodic", params?: {
      search?: string; agent_id?: string; board_id?: string;
      limit?: number; offset?: number;
      scope?: "global" | "board" | "agent" | "all";
    }) => {
      const typeMap: Record<string, string[]> = {
        semantic: ["knowledge", "reference", "research"],
        episodic: ["journal", "weekly_review", "insight"],
        agent: ["lesson"],
      };
      const types = typeMap[layer] ?? [];
      // Fetch all matching types in parallel and flatten
      return Promise.all(
        types.map((t) => api.knowledge.list({ ...params, memory_type: t }))
      ).then((results) =>
        results.flat().sort((a, b) =>
          new Date(b.created_at).getTime() - new Date(a.created_at).getTime()
        )
      );
    },
    /** List agent-scoped lessons, optionally filtered to a single agent. */
    listAgentLessons: (agentId?: string) =>
      api.knowledge.list({
        memory_type: "lesson",
        ...(agentId ? { agent_id: agentId } : {}),
      }),
    // Semantic Memory Query via Qdrant (Phase 3, 2026-04-11)
    // Note: backend endpoint is agent-scoped (/api/v1/agent/memory/query),
    // not user-scoped. Frontend call requires an Argyelan user who
    // also has agent-bridge token OR we add a parallel user-auth endpoint.
    // For now: no-op on user-auth, query is routed via user-scoped endpoint.
    query: (data: {
      query: string;
      layers?: ("semantic" | "agent" | "episodic")[];
      top_k?: number;
      agent_id?: string | null;
      board_id?: string | null;
    }) =>
      request<{
        query: string;
        agent_id?: string | null;
        board_id?: string | null;
        fallback?: boolean;
        results: Record<string, Array<{
          memory_id: string;
          score: number;
          title: string;
          content_preview: string;
          memory_type?: string;
          tags?: string[];
          source: string;
        }>>;
      }>("/api/v1/memory/query", { method: "POST", body: JSON.stringify(data) }),
  },

  // ── Activity ────────────────────────────────────────────────────────────────
  activity: {
    list: (params?: {
      board_id?: string; agent_id?: string; event_type?: string; severity?: string; limit?: number;
      /** Left out on the server, before the limit (repeatable param). */
      exclude_event_type?: readonly string[];
    }) => {
      const qs = new URLSearchParams();
      for (const [k, v] of Object.entries(params ?? {})) {
        if (v == null) continue;
        if (Array.isArray(v)) v.forEach((item) => qs.append(k, String(item)));
        else qs.append(k, String(v));
      }
      const q = qs.toString();
      return request<ActivityEvent[]>(`/api/v1/activity${q ? `?${q}` : ""}`);
    },
    pluginAudit: (params?: { limit?: number; offset?: number }) => {
      const qs = new URLSearchParams(
        Object.fromEntries(Object.entries(params ?? {}).filter(([, v]) => v != null).map(([k, v]) => [k, String(v)]))
      ).toString();
      return request<{ events: ActivityEvent[]; total: number }>(`/api/v1/plugins/audit${qs ? `?${qs}` : ""}`);
    },
  },

  // Phase 31 / OCS-15: api.gateways group removed entirely. Backend routes
  // /api/v1/gateways/* were deleted in Phase 29; the gateways table was
  // dropped in Phase 30. The Discord channel API that replaced it was
  // removed in E5.


  // Loops (ADR-051) — outcome-driven task loops.
  loops: {
    list: (boardId?: string) =>
      request<Loop[]>(`/api/v1/loops${boardId ? `?board_id=${boardId}` : ""}`),
    create: (data: LoopCreate) =>
      request<Loop>("/api/v1/loops", { method: "POST", body: JSON.stringify(data) }),
    get: (id: string) => request<LoopDetail>(`/api/v1/loops/${id}`),
    update: (id: string, data: LoopUpdate) =>
      request<Loop>(`/api/v1/loops/${id}`, { method: "PATCH", body: JSON.stringify(data) }),
    start: (id: string) => request<Loop>(`/api/v1/loops/${id}/start`, { method: "POST" }),
    pause: (id: string) => request<Loop>(`/api/v1/loops/${id}/pause`, { method: "POST" }),
    stop: (id: string) => request<Loop>(`/api/v1/loops/${id}/stop`, { method: "POST" }),
    remove: (id: string) => request<void>(`/api/v1/loops/${id}`, { method: "DELETE" }),
  },

  // ── Groups (multi-agent group chat, ADR-075) ────────────────────────────
  // A group is a comm_v2 thread with several agents and a goal.
  // `eligibleMembers` is decided by the backend (comm_v2 capability) — the UI
  // deliberately does not re-implement this rule.
  groups: {
    // include_archived: archived items come back with `archived_at` set in
    // the SAME list — one request for the active AND archive section,
    // instead of diffing two lists against each other.
    list: (opts?: { includeArchived?: boolean }) =>
      request<import("./groupTypes").GroupSummary[]>(
        `/api/v1/groups${opts?.includeArchived ? "?include_archived=true" : ""}`,
      ),
    get: (id: string) => request<import("./groupTypes").GroupDetail>(`/api/v1/groups/${id}`),
    create: (data: import("./groupTypes").GroupCreatePayload) =>
      request<import("./groupTypes").GroupDetail>("/api/v1/groups", {
        method: "POST",
        body: JSON.stringify(data),
      }),
    update: (id: string, data: Record<string, unknown>) =>
      request<import("./groupTypes").GroupDetail>(`/api/v1/groups/${id}`, {
        method: "PATCH",
        body: JSON.stringify(data),
      }),
    addMember: (id: string, agentId: string, role = "member") =>
      request<import("./groupTypes").GroupMemberInfo>(`/api/v1/groups/${id}/members`, {
        method: "POST",
        body: JSON.stringify({ agent_id: agentId, role }),
      }),
    removeMember: (id: string, agentId: string) =>
      request<void>(`/api/v1/groups/${id}/members/${agentId}`, { method: "DELETE" }),
    archive: (id: string) =>
      request<import("./groupTypes").GroupDetail>(`/api/v1/groups/${id}/archive`, {
        method: "POST",
      }),
    unarchive: (id: string) =>
      request<import("./groupTypes").GroupDetail>(`/api/v1/groups/${id}/unarchive`, {
        method: "POST",
      }),
    memorize: (id: string, data: { title?: string; memory_type?: string; tags?: string[] }) =>
      request<{ memory_id: string; title: string }>(`/api/v1/groups/${id}/memorize`, {
        method: "POST",
        body: JSON.stringify(data),
      }),
    // `scope=chat` leaves the result document in place and returns the group;
    // `scope=all` deletes it and answers 204 (no body).
    remove: (id: string, scope: "all" | "chat") =>
      request<import("./groupTypes").GroupDetail>(
        `/api/v1/groups/${id}?scope=${scope}`,
        { method: "DELETE" },
      ),
    messages: (id: string, params?: { sinceSeq?: number; limit?: number }) => {
      const qs = new URLSearchParams();
      if (params?.sinceSeq != null) qs.set("since_seq", String(params.sinceSeq));
      if (params?.limit != null) qs.set("limit", String(params.limit));
      const suffix = qs.toString();
      return request<{ messages: import("./groupTypes").GroupMessage[] }>(
        `/api/v1/groups/${id}/messages${suffix ? `?${suffix}` : ""}`,
      );
    },
    postMessage: (id: string, text: string) =>
      request<import("./groupTypes").GroupMessage>(`/api/v1/groups/${id}/messages`, {
        method: "POST",
        body: JSON.stringify({ text }),
      }),
    rounds: (id: string) =>
      request<{ rounds: import("./groupTypes").GroupRoundInfo[] }>(`/api/v1/groups/${id}/rounds`),
    document: (id: string, version?: number) =>
      request<import("./groupTypes").GroupDocument>(
        `/api/v1/groups/${id}/document${version != null ? `?version=${version}` : ""}`,
      ),
    start: (id: string) =>
      request<import("./groupTypes").GroupDetail>(`/api/v1/groups/${id}/start`, { method: "POST" }),
    pause: (id: string) =>
      request<import("./groupTypes").GroupDetail>(`/api/v1/groups/${id}/pause`, { method: "POST" }),
    stop: (id: string) =>
      request<import("./groupTypes").GroupDetail>(`/api/v1/groups/${id}/stop`, { method: "POST" }),
    eligibleMembers: () =>
      request<import("./groupTypes").EligibleMember[]>("/api/v1/groups/eligible-members"),
  },

  // ── Skills (filesystem-local) ─────────────────────────────────────────────
  // Phase 31 / OCS-15: backend now reads skills from ~/.mc/skills/ (Phase 29).
  skills: {
    list: () => request<SkillsResponse>("/api/v1/skills"),
    get: (name: string) => request<OpenClawSkill>(`/api/v1/skills/${encodeURIComponent(name)}`),
    install: (name: string, installId: string) =>
      request<{ success: boolean; result: unknown }>(`/api/v1/skills/${encodeURIComponent(name)}/install`, {
        method: "POST",
        body: JSON.stringify({ install_id: installId }),
      }),
    update: (name: string, data: { enabled?: boolean; api_key?: string; env?: Record<string, string> }) =>
      request<{ success: boolean; result: unknown }>(`/api/v1/skills/${encodeURIComponent(name)}`, {
        method: "PATCH",
        body: JSON.stringify(data),
      }),
    content: (name: string) =>
      request<{ skill_name: string; path: string; content: string; found: boolean }>(
        `/api/v1/skills/${encodeURIComponent(name)}/content`
      ),
    saveContent: (name: string, content: string) =>
      request<{ skill_name: string; path: string; saved: boolean }>(
        `/api/v1/skills/${encodeURIComponent(name)}/content`,
        { method: "PUT", body: JSON.stringify({ content }) }
      ),
    agentSkills: (agentId: string) =>
      request<AgentSkillsResponse>(`/api/v1/agents/${agentId}/skills`),
    setAgentSkills: (agentId: string, data: {
      skills?: string[] | null; cli_plugins?: string[] | null; update_cli_plugins?: boolean;
      cli_skills?: string[] | null; update_cli_skills?: boolean;
    }) =>
      request<{ agent_id: string; skill_filter: string[] | null; cli_plugins: string[] | null; cli_skills: string[] | null; changed: boolean; cli_synced: boolean; skills_synced: boolean }>(
        `/api/v1/agents/${agentId}/skills`,
        { method: "PATCH", body: JSON.stringify(data) }
      ),
  },

  // ── CLI Plugins ──────────────────────────────────────────────────────────────
  plugins: {
    list: () =>
      request<{ plugins: CliPlugin[]; total: number }>("/api/v1/plugins"),
    listGithubSkills: () =>
      request<{ repos: GithubSkillRepo[]; total: number }>("/api/v1/plugins/github-skills"),
    listCustomSkills: () =>
      request<{ skills: { name: string; description: string; path: string }[]; total: number }>("/api/v1/plugins/custom-skills"),
    install: (pluginKey: string) =>
      request<{ success: boolean; plugin_key: string }>("/api/v1/plugins/install", {
        method: "POST",
        body: JSON.stringify({ plugin_key: pluginKey }),
      }),
    update: (pluginKey: string) =>
      request<{ success: boolean; plugin_key: string }>(
        `/api/v1/plugins/${encodeURIComponent(pluginKey)}/update`,
        { method: "POST" }
      ),
    remove: (pluginKey: string) =>
      request<{ success: boolean; plugin_key: string; agents_updated: string[] }>(
        `/api/v1/plugins/${encodeURIComponent(pluginKey)}`,
        { method: "DELETE" }
      ),
  },

  // Phase 31 / OCS-15: api.clawhub group removed (Marketplace UI deleted in
  // Plan 31-01; backend /api/v1/clawhub/* routes removed in Phase 29).

  // ── Models Catalog ──────────────────────────────────────────────────────────
  models: {
    list: () => request<ModelCatalog>("/api/v1/models"),
    get: (id: string) => request<ModelInfo>(`/api/v1/models/${encodeURIComponent(id)}`),
  },

  // Phase 31 / OCS-15: api.openclaw group removed (Phase 29 deleted the
  // /api/v1/gateways/openclaw/* routes; Phase 30 dropped the backing tables).

  // ── Tags ────────────────────────────────────────────────────────────────────
  tags: {
    list: () => request<Tag[]>("/api/v1/tags"),
    create: (data: Partial<Tag>) =>
      request<Tag>("/api/v1/tags", { method: "POST", body: JSON.stringify(data) }),
    update: (id: string, data: Partial<Tag>) =>
      request<Tag>(`/api/v1/tags/${id}`, { method: "PATCH", body: JSON.stringify(data) }),
    delete: (id: string) => request<void>(`/api/v1/tags/${id}`, { method: "DELETE" }),
    forProject: (projectId: string) =>
      request<Tag[]>(`/api/v1/projects/${projectId}/tags`),
    assignToProject: (projectId: string, data: { tag_id?: string; name?: string; color?: string }) =>
      request<Tag>(`/api/v1/projects/${projectId}/tags`, { method: "POST", body: JSON.stringify(data) }),
    removeFromProject: (projectId: string, tagId: string) =>
      request<void>(`/api/v1/projects/${projectId}/tags/${tagId}`, { method: "DELETE" }),
  },

  // ── Secrets (API Keys) ──────────────────────────────────────────────────────
  secrets: {
    providers: () => request<ProviderTemplate[]>("/api/v1/secrets/providers"),
    list: () => request<SecretEntry[]>("/api/v1/secrets"),
    create: (data: { key: string; value: string; provider?: string; label?: string; description?: string }) =>
      request<SecretEntry>("/api/v1/secrets", { method: "POST", body: JSON.stringify(data) }),
    update: (key: string, data: { value?: string; label?: string; description?: string }) =>
      request<SecretEntry>(`/api/v1/secrets/${encodeURIComponent(key)}`, { method: "PATCH", body: JSON.stringify(data) }),
    delete: (key: string) =>
      request<void>(`/api/v1/secrets/${encodeURIComponent(key)}`, { method: "DELETE" }),
    // Phase 31 / OCS-15: secrets.syncToGateway removed — Phase 29 deleted
    // the gateway sync route; LLM-Provider-Keys now live per-runtime via
    // `runtime_manager.build_runtime_env()`.
  },

  // ── Config checks (one registry for every "test this setting", ADR-093) ────
  configChecks: {
    list: (kind?: string) =>
      request<ConfigChecksResponse>(
        `/api/v1/config-checks${kind ? `?kind=${encodeURIComponent(kind)}` : ""}`,
      ),
    get: (kind: string, subjectId: string) =>
      request<ConfigCheckItem>(
        `/api/v1/config-checks/${encodeURIComponent(kind)}/${encodeURIComponent(subjectId)}`,
      ),
    /** Runs the registry procedure now and stores the result. A thing that
     *  cannot run (no value / no procedure) answers 409 with its item — that is
     *  a state to show, not an error. */
    run: async (kind: string, subjectId: string): Promise<ConfigCheckRunResult> => {
      try {
        const item = await request<ConfigCheckItem>(
          `/api/v1/config-checks/${encodeURIComponent(kind)}/${encodeURIComponent(subjectId)}/run`,
          { method: "POST" },
        );
        return { item, notRunnable: null };
      } catch (err) {
        const msg = err instanceof Error ? err.message : "";
        if (msg.startsWith("API 409: ")) {
          try {
            const detail = JSON.parse(msg.slice("API 409: ".length))?.detail;
            if (detail?.item && (detail.code === "not_configured" || detail.code === "not_testable")) {
              return { item: detail.item as ConfigCheckItem, notRunnable: detail.code };
            }
          } catch {
            /* not the registry's 409 shape — rethrow below */
          }
        }
        throw err;
      }
    },
  },

  // ── Claude account card (status, reconnect via claude setup-token) ─────────
  claudeAccount: {
    status: () => request<ClaudeAccountStatus>("/api/v1/claude-account"),
    startLogin: () => request<ClaudeLoginState>("/api/v1/claude-account/login", { method: "POST" }),
    loginStatus: () => request<ClaudeLoginState>("/api/v1/claude-account/login"),
    submitCode: (code: string) =>
      request<ClaudeLoginState>("/api/v1/claude-account/login/code", {
        method: "POST",
        body: JSON.stringify({ code }),
      }),
    cancelLogin: () => request<ClaudeLoginState>("/api/v1/claude-account/login", { method: "DELETE" }),
  },

  // ── Slack (team chat channel; Socket Mode) ─────────────────────────────────
  slack: {
    testConnection: () =>
      request<SlackConnectionResult>("/api/v1/slack/test-connection", { method: "POST" }),
  },

  // ── Channels (settings page: per-function toggles + Telegram test) ─────────
  channels: {
    getSettings: () =>
      request<ChannelSettingsResponse>("/api/v1/channels/settings"),
    updateSettings: (settings: Record<string, string | boolean>) =>
      request<{ ok: boolean; applied: string[] }>("/api/v1/channels/settings", {
        method: "PUT",
        body: JSON.stringify({ settings }),
      }),
    telegramTestConnection: () =>
      request<TelegramConnectionResult>("/api/v1/channels/telegram/test-connection", {
        method: "POST",
      }),
  },

  // ── AI providers — routing for MC's own AI functions ────────────────────────
  aiProviders: {
    getSettings: () =>
      request<AiProviderSettingsResponse>("/api/v1/ai-providers/settings"),
    updateSettings: (settings: Record<string, string>) =>
      request<{ ok: boolean; applied: string[] }>("/api/v1/ai-providers/settings", {
        method: "PUT",
        body: JSON.stringify({ settings }),
      }),
    huggingfaceTestConnection: () =>
      request<HfConnectionResult>("/api/v1/ai-providers/huggingface/test-connection", {
        method: "POST",
      }),
    embeddingsTestConnection: () =>
      request<EmbeddingsConnectionResult>(
        "/api/v1/ai-providers/embeddings/test-connection",
        { method: "POST" },
      ),
  },

  // ── Credentials ──────────────────────────────────────────────────────────────
  credentials: {
    list: () => request<Credential[]>("/api/v1/credentials"),
    get: (id: string) => request<Credential>(`/api/v1/credentials/${id}`),
    create: (data: { name: string; credential_type: string; data: Record<string, string>; url?: string; notes?: string }) =>
      request<Credential>("/api/v1/credentials", { method: "POST", body: JSON.stringify(data) }),
    update: (id: string, data: { name?: string; credential_type?: string; data?: Record<string, string>; url?: string; notes?: string }) =>
      request<Credential>(`/api/v1/credentials/${id}`, { method: "PATCH", body: JSON.stringify(data) }),
    delete: (id: string) =>
      request<void>(`/api/v1/credentials/${id}`, { method: "DELETE" }),
  },

  // ── Settings ─────────────────────────────────────────────────────────────────
  settings: {
    list: () => request<Record<string, unknown>>("/api/v1/settings"),
    get: (key: string) => request<{ key: string; value: unknown }>(`/api/v1/settings/${key}`),
    set: (key: string, value: unknown) =>
      request<{ key: string; value: unknown }>(`/api/v1/settings/${key}`, {
        method: "PUT",
        body: JSON.stringify({ value }),
      }),
    // Fleet default languages for NEW agents (Settings → Language). Existing
    // agents keep their own operator_language / work_language.
    agentLanguage: () =>
      request<import("./types").AgentLanguageDefaultsResponse>("/api/v1/settings/agent-language"),
    setAgentLanguage: (data: Partial<import("./types").AgentLanguageDefaults>) =>
      request<import("./types").AgentLanguageDefaultsResponse>("/api/v1/settings/agent-language", {
        method: "PUT",
        body: JSON.stringify(data),
      }),
    autonomy: () =>
      request<import("./types").AutonomyConfig>("/api/v1/settings/autonomy"),
    updateAutonomy: (levels: Record<string, string>) =>
      request<{ levels: Record<string, string> }>("/api/v1/settings/autonomy", {
        method: "PATCH",
        body: JSON.stringify({ levels }),
      }),
  },

  // ── Analytics (Usage V1) ─────────────────────────────────────────────────
  analytics: {
    usage: (agentId?: string) => {
      const params = new URLSearchParams();
      if (agentId) params.set("agent_id", agentId);
      const qs = params.toString();
      return request<import("./types").UsageAnalytics>(`/api/v1/analytics/usage${qs ? `?${qs}` : ""}`);
    },
  },

  // ── Schedule ─────────────────────────────────────────────────────────────────
  schedule: {
    listJobs: () =>
      request<ScheduledJob[]>("/api/v1/schedule/jobs"),
    createJob: (data: ScheduledJobCreate) =>
      request<ScheduledJob>("/api/v1/schedule/jobs", { method: "POST", body: JSON.stringify(data) }),
    updateJob: (id: string, data: Partial<ScheduledJobCreate> & { enabled?: boolean }) =>
      request<ScheduledJob>(`/api/v1/schedule/jobs/${id}`, { method: "PATCH", body: JSON.stringify(data) }),
    deleteJob: (id: string) =>
      request<void>(`/api/v1/schedule/jobs/${id}`, { method: "DELETE" }),
    triggerJob: (id: string) =>
      request<{ status: string }>(`/api/v1/schedule/jobs/${id}/trigger`, { method: "POST" }),
    getRuns: (id: string, limit = 50) =>
      request<ScheduledJobRun[]>(`/api/v1/schedule/jobs/${id}/runs?limit=${limit}`),
    getStats: (id: string) =>
      request<ScheduleJobStats>(`/api/v1/schedule/jobs/${id}/stats`),
    getHeatmap: (id: string, days = 30) =>
      request<ScheduleHeatmapCell[]>(`/api/v1/schedule/jobs/${id}/heatmap?days=${days}`),
    getCreatedTasks: (id: string, limit = 20) =>
      request<Task[]>(`/api/v1/schedule/jobs/${id}/tasks?limit=${limit}`),
    getUpcoming: (hours = 24) =>
      request<ScheduleUpcomingFiring[]>(`/api/v1/schedule/upcoming?hours=${hours}`),
    previewFirings: (params: { cron?: string; schedule_type: string; schedule_time?: string; schedule_weekdays?: number[]; schedule_interval_hours?: number; count?: number }) =>
      request<ScheduleFiringPreview>(`/api/v1/schedule/preview-firings`, { method: "POST", body: JSON.stringify(params) }),
    snoozeJob: (id: string, hours: number) =>
      request<ScheduledJob>(`/api/v1/schedule/jobs/${id}/snooze`, { method: "PATCH", body: JSON.stringify({ hours }) }),
    duplicateJob: (id: string) =>
      request<ScheduledJob>(`/api/v1/schedule/jobs/${id}/duplicate`, { method: "POST" }),
  },

  // cli-bridge host helper (scripts/cli-bridge.py) — powers the health pill
  // in the create modal + agent detail page.
  cliBridge: {
    health: (): Promise<{ reachable: boolean; bridge_url: string }> =>
      request("/api/v1/cli-bridge/health"),
  },

  runtimes: {
    list: (): Promise<RuntimesResponse> =>
      request("/api/v1/runtimes"),
    // The same rows straight from the DB, without the live probes (round-2
    // user test: the probed list waits for the slowest box — 5.1 s for one
    // sleeping box). Every row comes back state "unknown" with
    // container_status "not_probed". For readers that only need the row
    // (model, box, window) and for the runtimes page's first paint — never
    // for anything that decides on a state.
    listRows: (): Promise<RuntimesResponse> =>
      request("/api/v1/runtimes?probe=false"),
    // ADR-056 — harness x runtime compatibility matrix for the harness
    // selector in RuntimeSwitchModal.
    compatMatrix: (): Promise<import("@/lib/types").CompatMatrix> =>
      request("/api/v1/runtimes/compat-matrix"),
    addLmstudio: (data: { lms_identifier: string; display_name: string; endpoint?: string }): Promise<Runtime> =>
      request("/api/v1/runtimes", { method: "POST", body: JSON.stringify(data) }),
    // Generic runtime creation (same endpoint as addLmstudio, full body) — the
    // box wizard's last step. host_id binds the row to the registry host.
    create: (data: {
      slug: string;
      display_name: string;
      runtime_type: string;
      endpoint: string;
      healthcheck_path?: string | null;
      model_identifier?: string | null;
      container_name?: string | null;
      launch_command?: string | null;
      host_id?: string | null;
      // ssh_process (PR 6): process handle + own stop script, and the
      // statement "this runtime needs the box to itself".
      stop_command?: string | null;
      process_name?: string | null;
      exclusive_memory?: boolean;
    }): Promise<Runtime> =>
      // /runtimes/db, NOT /runtimes: the bare POST is the legacy LM-Studio
      // endpoint whose body REQUIRES lms_identifier — this typed body matches
      // RuntimeCreate, which only /runtimes/db accepts. (Live 422, 08.08.)
      request("/api/v1/runtimes/db", { method: "POST", body: JSON.stringify(data) }),
    vllm: {
      discover: (): Promise<import("@/lib/types").VllmDiscoverResponse> =>
        request("/api/v1/runtimes/vllm/discover"),
      add: (data: {
        container_name: string;
        display_name: string;
        endpoint: string;
        role_tags?: string[];
      }): Promise<Runtime> =>
        request("/api/v1/runtimes/vllm", { method: "POST", body: JSON.stringify(data) }),
    },
    get: (id: string): Promise<Runtime> =>
      request(`/api/v1/runtimes/${id}`),
    health: (id: string): Promise<Runtime> =>
      request(`/api/v1/runtimes/${id}/health`),
    start: (id: string, contextLength?: number): Promise<RuntimeActionResult> =>
      request(`/api/v1/runtimes/${id}/start`, {
        method: "POST",
        body: JSON.stringify({ context_length: contextLength ?? null }),
      }),
    // Runtimes stage v2 (spec §5, stop<->autostart PR): a busy,
    // bound agent (current_task_id set) makes the stop fail with 409 without
    // force=true — the stage then shows an inline
    // confirmation instead of window.confirm (ActionBar.tsx).
    stop: (id: string, opts?: { force?: boolean }): Promise<RuntimeActionResult> =>
      request(
        `/api/v1/runtimes/${id}/stop${opts?.force ? "?force=true" : ""}`,
        { method: "POST" },
      ),
    restart: (id: string): Promise<RuntimeActionResult> =>
      request(`/api/v1/runtimes/${id}/restart`, { method: "POST" }),
    // Wake a power_managed runtime's host via Wake-on-LAN.
    wake: (id: string): Promise<{ ok: boolean; message: string }> =>
      request(`/api/v1/runtimes/${id}/wake`, { method: "POST" }),
    probeModel: (runtimeId: string): Promise<{
      slug: string;
      old_model_identifier: string | null;
      new_model_identifier: string | null;
      changed: boolean;
    }> =>
      request(`/api/v1/runtimes/${runtimeId}/probe-model`, { method: "POST" }),
    liveStatus: () =>
      request<import("@/lib/types").RuntimesLiveResponse>("/api/v1/runtimes/live-status"),
    probeEndpoint: (url: string) =>
      request<import("@/lib/types").ProbeEndpointResult>("/api/v1/runtimes/probe-endpoint", {
        method: "POST",
        body: JSON.stringify({ url }),
      }),
    // DB-backed CRUD (Phase 3) — will become the source of truth once the
    // runtime_manager is fully refactored off the JSON seed.
    db: {
      create: (data: import("@/lib/types").RuntimeCreate): Promise<Runtime> =>
        request("/api/v1/runtimes/db", { method: "POST", body: JSON.stringify(data) }),
      update: (slug: string, data: Partial<import("@/lib/types").RuntimeCreate>): Promise<Runtime> =>
        request(`/api/v1/runtimes/db/${slug}`, { method: "PATCH", body: JSON.stringify(data) }),
      delete: (slug: string): Promise<void> =>
        request(`/api/v1/runtimes/db/${slug}`, { method: "DELETE" }),
      agents: (slug: string): Promise<import("@/lib/types").RuntimeAgentsResponse> =>
        request(`/api/v1/runtimes/db/${slug}/agents`),
      syncAgents: (slug: string) =>
        request<{ synced: boolean }>(`/api/v1/runtimes/db/${slug}/sync-agents`, {
          method: "POST",
        }),
      // Engine Control v0 (ADR-057): autostart flag file on the bound host.
      autostartStatus: (slug: string): Promise<import("@/lib/types").RuntimeAutostartStatus> =>
        request(`/api/v1/runtimes/db/${slug}/autostart`),
      setAutostart: (
        slug: string,
        enabled: boolean
      ): Promise<import("@/lib/types").RuntimeAutostartStatus> =>
        request(`/api/v1/runtimes/db/${slug}/autostart`, {
          method: "POST",
          body: JSON.stringify({ enabled }),
        }),
    },
    schedules: {
      list: (runtimeId: string): Promise<RuntimeSchedule[]> =>
        request(`/api/v1/runtimes/${runtimeId}/schedules`),
      create: (runtimeId: string, data: RuntimeScheduleCreate): Promise<RuntimeSchedule> =>
        request(`/api/v1/runtimes/${runtimeId}/schedules`, {
          method: "POST",
          body: JSON.stringify(data),
        }),
      update: (
        runtimeId: string,
        scheduleId: string,
        data: Partial<RuntimeScheduleCreate>
      ): Promise<RuntimeSchedule> =>
        request(`/api/v1/runtimes/${runtimeId}/schedules/${scheduleId}`, {
          method: "PATCH",
          body: JSON.stringify(data),
        }),
      delete: (runtimeId: string, scheduleId: string): Promise<void> =>
        request(`/api/v1/runtimes/${runtimeId}/schedules/${scheduleId}`, {
          method: "DELETE",
        }),
      runs: (runtimeId: string, scheduleId: string): Promise<RuntimeScheduleRun[]> =>
        request(`/api/v1/runtimes/${runtimeId}/schedules/${scheduleId}/runs`),
    },
  },
  // CLI-Tool-Updates (Task 7) — /api/v1/cli-tools cockpit.
  cliTools: {
    list: (): Promise<import("@/lib/types").CliToolsResponse> =>
      request("/api/v1/cli-tools"),
    check: (): Promise<import("@/lib/types").CliToolsResponse> =>
      request("/api/v1/cli-tools/check", { method: "POST" }),
    updateStatus: (): Promise<import("@/lib/types").CliUpdateProgress> =>
      request("/api/v1/cli-tools/update-status"),
    update: (tool: string): Promise<{ status: string }> =>
      request(`/api/v1/cli-tools/${tool}/update`, { method: "POST" }),
  },
  // Model catalog — /api/v1/models/catalog. Only says which models the
  // provider HAS. bind() creates a runtime row from it; the agent switch
  // stays unchanged (the new row appears in the existing switch modal).
  modelCatalog: {
    list: (): Promise<import("@/lib/types").ModelCatalogResponse> =>
      request("/api/v1/models/catalog"),
    refresh: (): Promise<import("@/lib/types").ModelCatalogResponse> =>
      request("/api/v1/models/catalog/refresh", { method: "POST" }),
    bind: (
      providerKey: string,
      modelId: string,
    ): Promise<import("@/lib/types").ModelCatalogBindResult> =>
      request("/api/v1/models/catalog/bind", {
        method: "POST",
        body: JSON.stringify({ provider_key: providerKey, model_id: modelId }),
      }),
  },
  // Local model registry — /api/v1/local-registry. Curated recipes for
  // own hardware. The deploy does NOT go through this router, but through
  // the recipe start per box (api.hosts.startRecipe) — there is deliberately
  // no second start path here.
  localRegistry: {
    list: (params?: {
      engine?: string;
      arch?: string;
      enabled?: boolean;
      q?: string;
    }): Promise<import("@/lib/types").LocalRegistryResponse> => {
      const qs = new URLSearchParams(
        Object.entries(params ?? {})
          .filter(([, v]) => v != null && v !== "")
          .map(([k, v]) => [k, String(v)]),
      ).toString();
      return request(`/api/v1/local-registry${qs ? `?${qs}` : ""}`);
    },
    refresh: (): Promise<import("@/lib/types").LocalRegistryRefreshResult> =>
      request("/api/v1/local-registry/refresh", { method: "POST" }),
    setEnabled: (
      slug: string,
      enabled: boolean,
    ): Promise<import("@/lib/types").LocalRecipe> =>
      request(`/api/v1/local-registry/${slug}`, {
        method: "PATCH",
        body: JSON.stringify({ enabled }),
      }),
    // One-click installation of the engine on a box. Answers immediately;
    // 409 while an installation for the same (box, recipe) is still running.
    install: (
      slug: string,
      data: {
        host_id: string;
        port?: number;
        ctx?: number;
        src_dir?: string | null;
        gguf_dir?: string | null;
        /** Two-box recipes: the second box. If missing, the backend chooses. */
        worker_host_id?: string;
      },
    ): Promise<{
      status: string;
      host_id: string;
      slug: string;
      /** Two-box recipes: the box the backend chose as second. */
      worker_host_id?: string | null;
      worker_slug?: string | null;
      env_written?: string[];
    }> =>
      request(`/api/v1/local-registry/${slug}/install`, {
        method: "POST",
        body: JSON.stringify(data),
      }),
    installLog: (
      slug: string,
      hostId: string,
      cursor = 0,
    ): Promise<import("@/lib/types").RecipeInstallLog> =>
      request(
        `/api/v1/local-registry/${slug}/install/log?host_id=${encodeURIComponent(hostId)}&cursor=${cursor}`,
      ),
  },
  lmstudio: {
    list: (): Promise<LMStudioModelsResponse> =>
      request("/api/v1/runtimes/lmstudio/models"),
    load: (modelId: string, contextLength?: number): Promise<RuntimeActionResult> =>
      request("/api/v1/runtimes/lmstudio/load", {
        method: "POST",
        body: JSON.stringify({ model_id: modelId, context_length: contextLength ?? null }),
      }),
    unload: (modelId: string): Promise<RuntimeActionResult> =>
      request("/api/v1/runtimes/lmstudio/unload", {
        method: "POST",
        body: JSON.stringify({ model_id: modelId }),
      }),
    download: (modelId: string, quantization?: string): Promise<RuntimeActionResult> =>
      request("/api/v1/runtimes/lmstudio/download", {
        method: "POST",
        body: JSON.stringify({ model_id: modelId, quantization: quantization ?? null }),
      }),
    delete: (modelId: string): Promise<RuntimeActionResult> =>
      request("/api/v1/runtimes/lmstudio/delete", {
        method: "POST",
        body: JSON.stringify({ model_id: modelId }),
      }),
    kvReset: (): Promise<{ ok: boolean; message: string; reloaded: string[] }> =>
      request("/api/v1/runtimes/lmstudio/kv-reset", { method: "POST" }),
    downloads: (): Promise<{ downloads: import("@/lib/types").LMSActiveDownload[] }> =>
      request("/api/v1/runtimes/lmstudio/downloads"),
    cancelDownload: (modelName: string): Promise<{ ok: boolean; message: string }> =>
      request("/api/v1/runtimes/lmstudio/downloads/cancel", {
        method: "POST",
        body: JSON.stringify({ model_name: modelName }),
      }),
    catalogSearch: (query: string): Promise<{ models: LMSCatalogModel[] }> =>
      request(`/api/v1/runtimes/lmstudio/catalog/search?q=${encodeURIComponent(query)}`),
    hfFiles: (repo: string): Promise<HFRepoInfo> =>
      request(`/api/v1/runtimes/lmstudio/hf/files?repo=${encodeURIComponent(repo)}`),
    downloadHf: (repo: string, filename: string): Promise<RuntimeActionResult> =>
      request("/api/v1/runtimes/lmstudio/download-hf", {
        method: "POST",
        body: JSON.stringify({ repo, filename }),
      }),
  },
  // ── Heads (head launcher, docs/specs/head-launcher.md §7) ─────────────────
  // One short-lived head per job. Every endpoint answers 404 `heads_disabled`
  // while the feature flag is off — callers treat that as "no launcher".
  heads: {
    pairs: (repoId?: string | null): Promise<HeadPairsResponse> =>
      request(`/api/v1/heads/pairs${repoId ? `?repo_id=${encodeURIComponent(repoId)}` : ""}`),
    start: (body: HeadStartBody): Promise<{ run_id: string; state: string; branch?: string }> =>
      request("/api/v1/heads", { method: "POST", body: JSON.stringify(body) }),
    restart: (runId: string, body: HeadRestartBody): Promise<{ run_id: string; state: string; restarted_from: string }> =>
      request(`/api/v1/heads/${encodeURIComponent(runId)}/restart`, { method: "POST", body: JSON.stringify(body) }),
    list: (
      params: { taskId?: string; active?: boolean; box?: string; recentDays?: number; archived?: boolean } = {},
    ): Promise<HeadListResponse> => {
      const q = new URLSearchParams();
      if (params.taskId) q.set("task_id", params.taskId);
      if (params.active != null) q.set("active", String(params.active));
      if (params.box) q.set("box", params.box);
      if (params.recentDays != null) q.set("recent_days", String(params.recentDays));
      if (params.archived != null) q.set("archived", String(params.archived));
      const qs = q.toString();
      return request(`/api/v1/heads${qs ? `?${qs}` : ""}`);
    },
    get: (runId: string): Promise<HeadRun> => request(`/api/v1/heads/${encodeURIComponent(runId)}`),
    log: (runId: string, tail = 200): Promise<string> =>
      requestText(`/api/v1/heads/${encodeURIComponent(runId)}/log?tail=${tail}`),
    runRecord: (runId: string): Promise<string> =>
      requestText(`/api/v1/heads/${encodeURIComponent(runId)}/run-record`),
    summary: (runId: string): Promise<HeadSummary> => request(`/api/v1/heads/${encodeURIComponent(runId)}/summary`),
    /**
     * `GET /heads/{run_id}/chat/history`, read-only (ADR-085 Nachtrag
     * 2026-10-04 §4). Does NOT go through `request()`: a 304 is a normal,
     * expected outcome here (unlike every other endpoint, where a non-2xx
     * status is always an error) and `request()` has no way to tell the two
     * apart — it would throw on a 304 the same as on a 500. Returns `null`
     * on 304 (nothing changed — caller keeps its own last page), otherwise
     * the page plus the `ETag` header the caller must send back as
     * `etag` on the next call.
     */
    history: async (
      runId: string,
      params: { limit?: number; beforeUuid?: string; etag?: string | null } = {},
    ): Promise<{ data: HeadChatHistoryResponse; etag: string | null } | null> => {
      const q = new URLSearchParams();
      if (params.limit != null) q.set("limit", String(params.limit));
      if (params.beforeUuid) q.set("before_uuid", params.beforeUuid);
      const qs = q.toString();
      const res = await fetch(`${BASE_URL}/api/v1/heads/${encodeURIComponent(runId)}/chat/history${qs ? `?${qs}` : ""}`, {
        cache: "no-store",
        headers: {
          Authorization: `Bearer ${getToken()}`,
          ...(params.etag ? { "If-None-Match": params.etag } : {}),
        },
      });
      if (res.status === 304) return null;
      if (res.status === 401 && typeof window !== "undefined") {
        clearToken();
        window.location.href = "/login";
        throw new SessionExpiredError();
      }
      if (!res.ok) {
        const text = await res.text().catch(() => res.statusText);
        throw new Error(`API ${res.status}: ${text}`);
      }
      const data = (await res.json()) as HeadChatHistoryResponse;
      return { data, etag: res.headers.get("ETag") };
    },
    stop: (runId: string): Promise<{ run_id: string; state: string }> =>
      request(`/api/v1/heads/${encodeURIComponent(runId)}/stop`, { method: "POST" }),
    occupancy: (): Promise<{ boxes: Record<string, HeadBusy> }> => request("/api/v1/heads/occupancy"),
    // The host's own `mc-head gc` report, read-only (bauplan PR 4 §5) —
    // "Arbeitskopie: nicht gesichert" on the run record card, the low-disk
    // warning on Runtimes. Never triggers a run itself.
    cleanup: (): Promise<HeadCleanupResponse> => request("/api/v1/heads/cleanup"),
  },
  // ── Night shift (ROADMAP E2) — marked tasks start as heads tonight ────────
  // Behind the same switch as heads (404 `heads_disabled` while off).
  nightShift: {
    config: (): Promise<NightConfig> => request("/api/v1/night-shift/config"),
    saveConfig: (body: NightConfigUpdate): Promise<NightConfig> =>
      request("/api/v1/night-shift/config", { method: "PUT", body: JSON.stringify(body) }),
    tonight: (): Promise<NightTonight> => request("/api/v1/night-shift/tonight"),
    // Home's "Last night" card: the report of the last ended night + blocked night heads.
    lastNight: (): Promise<LastNight> => request("/api/v1/night-shift/last-night"),
    dismissLastNight: (night: string): Promise<{ night: string; dismissed: boolean }> =>
      request(`/api/v1/night-shift/last-night/${encodeURIComponent(night)}/dismiss`, { method: "POST" }),
    getMark: (taskId: string): Promise<{ mark: NightEntry | null }> =>
      request(`/api/v1/night-shift/tasks/${encodeURIComponent(taskId)}`),
    mark: (
      taskId: string,
      body: { harness: string; runtime_slug: string; hold_on_failure?: boolean },
    ): Promise<{ mark: NightEntry }> =>
      request(`/api/v1/night-shift/tasks/${encodeURIComponent(taskId)}`, { method: "PUT", body: JSON.stringify(body) }),
    unmark: (taskId: string): Promise<{ mark: null }> =>
      request(`/api/v1/night-shift/tasks/${encodeURIComponent(taskId)}`, { method: "DELETE" }),
  },

  // ── Live voice in the chat (voice PR 1, ADR-091 draft) ─────────────────
  voiceLive: {
    /** 404 = feature off or no OpenAI key. Since voice PR 6 also the
     *  brakes (`limits`) and today's budget. */
    config: (): Promise<VoiceLiveConfigResponse> => request("/api/v1/voice/live/config"),
    /** Short-lived client secret for one WebRTC call with this agent. */
    session: (
      agentId: string,
      lang: "de" | "en",
      /** A further chat of the agent the call belongs to (ADR-113 PR C);
       *  omitted = the agent's own chat. */
      chatId?: string,
    ): Promise<{
      client_secret: string;
      expires_at: number;
      model: string;
      voice: string;
      calls_url: string;
      agent_name: string;
      call_ref: string;
      limits?: VoiceLiveLimitsResponse;
      chat_id?: string | null;
    }> =>
      request("/api/v1/voice/live/session", {
        method: "POST",
        body: JSON.stringify(chatId ? { agent_id: agentId, lang, chat_id: chatId } : { agent_id: agentId, lang }),
      }),
    /** A Jarvis call (ADR-115 PR 2): no agent; the voice reads MC on
     *  `boardId`, the active board, fixed for the call. 404 = switch off. */
    jarvisSession: (
      boardId: string,
      lang: "de" | "en",
    ): Promise<{
      client_secret: string;
      expires_at: number;
      model: string;
      voice: string;
      calls_url: string;
      agent_name: string;
      call_ref: string;
      limits?: VoiceLiveLimitsResponse;
      chat_id?: string | null;
      mode: "jarvis";
    }> =>
      request("/api/v1/voice/live/session", {
        method: "POST",
        body: JSON.stringify({ mode: "jarvis", board_id: boardId, lang }),
      }),
    /** Jarvis on? Its name and the user's read switches. 404 = switch off. */
    jarvis: (): Promise<JarvisView> => request("/api/v1/voice/live/jarvis"),
    /** Changes read switches (Settings → Jarvis). Only this route writes them. */
    jarvisSwitches: (read: Partial<Record<JarvisReadSwitch, boolean>>): Promise<JarvisView> =>
      request("/api/v1/voice/live/jarvis/switches", { method: "PUT", body: JSON.stringify({ read }) }),
    /** One read of a Jarvis call; MC runs it in-process, the browser relays. */
    jarvisTool: (body: {
      call_ref: string;
      name: string;
      arguments: Record<string, unknown>;
    }): Promise<{ output: Record<string, unknown> }> =>
      request("/api/v1/voice/live/jarvis/tool", { method: "POST", body: JSON.stringify(body) }),
    /** How many cards the call's chat shows (ADR-113 PR C): a number, never
     *  a card. 404 = record or voice off, or not this operator's chat. */
    chatCards: (chatId: string): Promise<{ chat_id: string; count: number }> =>
      request(`/api/v1/voice/live/chats/${encodeURIComponent(chatId)}/cards`),
    /** One tool call of a live voice call (voice PR 2). MC runs it for the
     *  agent the call was opened for; the browser only relays. */
    tool: (body: {
      call_ref: string;
      agent_id: string;
      name: "send_to_agent" | "get_agent_status" | "stop_agent";
      arguments: Record<string, unknown>;
      transcript: string;
    }): Promise<{
      output: Record<string, unknown>;
      sent_text: string | null;
      mid_turn: boolean;
      /** `stop_agent` (voice PR 4): the stop went out. */
      stopped?: boolean;
      /** `stop_agent` on a headless agent: follow-ups taken back, oldest first. */
      taken_back?: string[] | null;
    }> =>
      request("/api/v1/voice/live/tool", { method: "POST", body: JSON.stringify(body) }),
    /** One redacted progress line for the voice (voice PR 3). The browser
     *  says WHEN (milestone), MC says WHAT (redacted, shortened). */
    progress: (
      body: { call_ref: string; agent_id: string } & ProgressRequest,
    ): Promise<{ text: string; agent_final: boolean }> =>
      request("/api/v1/voice/live/progress", { method: "POST", body: JSON.stringify(body) }),
    /** The call's running token totals (voice PR 6). MC computes the cost
     *  with its own prices; `hang_up` = end the call now (budget, max length). */
    usage: (body: {
      call_ref: string;
      /** Omitted for a Jarvis call (it has no agent). */
      agent_id?: string;
      usage: {
        input_text_tokens: number;
        input_audio_tokens: number;
        cached_text_tokens: number;
        cached_audio_tokens: number;
        output_text_tokens: number;
        output_audio_tokens: number;
      };
      ended?: boolean;
      end_reason?: string;
      openai_call_id?: string | null;
    }): Promise<{
      call_cost_usd: number;
      today_usd: number;
      budget_usd: number;
      hang_up: "budget_reached" | "max_length" | null;
    }> => request("/api/v1/voice/live/usage", { method: "POST", body: JSON.stringify(body) }),
    /** Today's and the last 7 days' live voice minutes and cost (Insights). */
    usageSummary: (): Promise<VoiceUsageSummary> => request("/api/v1/voice/live/usage/summary"),
    /** The agent the navigation mic talks to: the lead agent of the active
     *  board (voice PR 5). 404 `no_lead` / feature off → the mic stays Jarvis. */
    defaultTarget: (boardId?: string | null): Promise<{ agent_id: string; agent_name: string }> =>
      request(
        `/api/v1/voice/live/default-target${boardId ? `?board_id=${encodeURIComponent(boardId)}` : ""}`,
      ),
  },

  spark: {
    // Back-compat alias — delegates to the host with slug `dgx-spark` (ADR-048).
    metrics: (): Promise<SparkMetrics> =>
      request("/api/v1/runtimes/spark/metrics"),
  },

  // ── Repos (Repo Registry, ADR-050) ─────────────────────────────────────────
  repos: {
    list: (includeInactive = false): Promise<Repo[]> =>
      request(`/api/v1/repos${includeInactive ? "?include_inactive=true" : ""}`),
    get: (id: string): Promise<Repo> => request(`/api/v1/repos/${id}`),
    importCandidates: (): Promise<RepoImportCandidate[]> =>
      request("/api/v1/repos/import-candidates"),
    register: (fullName: string): Promise<Repo> =>
      request("/api/v1/repos", { method: "POST", body: JSON.stringify({ full_name: fullName }) }),
    createNew: (name: string, description?: string): Promise<Repo> =>
      request("/api/v1/repos/new", {
        method: "POST",
        body: JSON.stringify({ name, ...(description ? { description } : {}) }),
      }),
    update: (id: string, data: RepoUpdate): Promise<Repo> =>
      request(`/api/v1/repos/${id}`, { method: "PATCH", body: JSON.stringify(data) }),
    remove: (id: string): Promise<void> =>
      request(`/api/v1/repos/${id}`, { method: "DELETE" }),
    sync: (id: string): Promise<Repo> =>
      request(`/api/v1/repos/${id}/sync`, { method: "POST" }),
    linkProject: (id: string, projectId: string): Promise<Repo> =>
      request(`/api/v1/repos/${id}/link-project`, { method: "POST", body: JSON.stringify({ project_id: projectId }) }),
    unlinkProject: (id: string, projectId: string): Promise<Repo> =>
      request(`/api/v1/repos/${id}/link-project/${projectId}`, { method: "DELETE" }),
    // GitHub connection (ADR-055) — probe=true runs a live gh api check (~15s).
    githubStatus: (probe = false): Promise<GithubStatus> =>
      request(`/api/v1/repos/github-status${probe ? "?probe=true" : ""}`),
    setGithubConfig: (data: GithubConfigUpdate): Promise<GithubConfigStatus> =>
      request("/api/v1/repos/github-config", { method: "PUT", body: JSON.stringify(data) }),
  },

  // ── Hosts (Host Registry, ADR-048) ─────────────────────────────────────────
  hosts: {
    list: (): Promise<Host[]> =>
      request("/api/v1/hosts"),
    create: (data: HostCreate): Promise<Host> =>
      request("/api/v1/hosts", { method: "POST", body: JSON.stringify(data) }),
    update: (id: string, data: Partial<HostCreate>): Promise<Host> =>
      request(`/api/v1/hosts/${id}`, { method: "PATCH", body: JSON.stringify(data) }),
    // 409 when runtimes are still bound to the host (rebind first).
    delete: (id: string): Promise<void> =>
      request(`/api/v1/hosts/${id}`, { method: "DELETE" }),
    metrics: (id: string): Promise<HostMetrics> =>
      request(`/api/v1/hosts/${id}/metrics`),
    // Wake a power-managed box via Wake-on-LAN from its host row (round-5
    // re-check L1) — no runtime row needs the flag. Operator/admin only;
    // 400 with a sentence when the box is not power-managed or has no MAC.
    wake: (id: string): Promise<{ ok: boolean; message: string }> =>
      request(`/api/v1/hosts/${id}/wake`, { method: "POST" }),
    // Telemetry history 1h (stage v2 §6/§7 PR 3) — ring filled by the above
    // metrics() poll, no separate collector. Empty host (no poll yet) →
    // {points: []}, never an error.
    metricsHistory: (id: string, window?: number): Promise<HostMetricsHistory> =>
      request(`/api/v1/hosts/${id}/metrics/history${window ? `?window=${window}` : ""}`),
    // Runtimes stage v2 (PR 1 pulse, spec §6): tok/s ring of the head box. The
    // endpoint may still be missing (backend PR not deployed) — 404/any error
    // becomes an empty "not available" answer here instead of a reject,
    // so the stage never shows an error banner for a missing metric.
    pulse: async (id: string): Promise<import("@/lib/types").HostPulse> => {
      try {
        return await request(`/api/v1/hosts/${id}/pulse`);
      } catch {
        return { points: [], now_tps: null, idle_seconds: null, available: false };
      }
    },
    // Box-Wizard: read-only inventory over SSH. An unreachable box is a 200
    // with reachable:false — only a malformed request rejects.
    probe: (
      data: { host_id?: string; ssh_host?: string; ssh_user?: string | null; ssh_key_path?: string | null },
    ): Promise<import("@/lib/types").HostProbeResult> =>
      request("/api/v1/hosts/probe", { method: "POST", body: JSON.stringify(data) }),
    // 409 while a bootstrap for this host is still running.
    bootstrap: (id: string): Promise<{ status: string; host_id: string }> =>
      request(`/api/v1/hosts/${id}/bootstrap`, { method: "POST" }),
    bootstrapLog: (id: string, cursor = 0): Promise<import("@/lib/types").HostBootstrapLog> =>
      request(`/api/v1/hosts/${id}/bootstrap/log?cursor=${cursor}`),
    // Pure render — turns a local-registry entry into the launch_command the
    // wizard then posts to POST /runtimes. Nothing is created or started here;
    // the renderer lives in the backend so there is only one of it.
    launchCommand: (data: {
      engine: string;
      model_identifier: string;
      slug: string;
      port: number;
      launch_template?: string | null;
      container_name?: string | null;
      image?: string | null;
      // ssh_process: no image, but checkout, weights folder, context —
      // and its own stop script, which the same renderer fills in.
      stop_template?: string | null;
      src_dir?: string | null;
      gguf_dir?: string | null;
      ctx?: number | null;
      // Recipe tuning: only the compose templates read it (via {env_yaml}),
      // for any other template it has no effect.
      env?: Record<string, string> | null;
    }): Promise<{ launch_command: string; stop_command: string | null }> =>
      request("/api/v1/hosts/launch-command", { method: "POST", body: JSON.stringify(data) }),
    // Auto-onboarding (fleet & recipes v2, phase 2): enter IP + user + password,
    // MC does the rest (key, vault, optional bootstrap + node-agent) as a
    // background job — see onboardLog for the live log stream (pattern
    // bootstrapLog/RecipeInstallLog).
    onboard: (data: HostOnboardRequest): Promise<HostOnboardResponse> =>
      request("/api/v1/hosts/onboard", { method: "POST", body: JSON.stringify(data) }),
    onboardLog: (jobId: string, cursor = 0): Promise<HostOnboardLog> =>
      request(`/api/v1/hosts/onboard/${jobId}/log?cursor=${cursor}`),
    // Recipe switcher (contract 02.09.2026): the ONE source for both
    // switchers (device tile + detail panel). All recipes of the box, fully
    // evaluated — running first, then startable, then grey with a reason.
    // The former special handling for sparkrun (own list via SSH, own
    // switch-recipe endpoint) is gone: a sparkrun recipe is now just an
    // ordinary start command.
    recipes: (hostId: string): Promise<import("@/lib/types").HostRecipe[]> =>
      request(`/api/v1/hosts/${hostId}/recipes`),
    // Solo: create the instance if needed, then the normal start_runtime path.
    // P3: two-box recipes get the chosen worker box as a body
    // ({"worker_host_id"}); without a body the backend picks the first
    // candidate. Errors (409/422) come as a sentence — the caller shows it
    // instead of swallowing it.
    startRecipe: (
      hostId: string,
      slug: string,
      // resume_paused: the explicit "turn the pause off" for an instance of
      // this recipe on this box that is disabled (409 runtime_paused otherwise).
      body?: { worker_host_id?: string; resume_paused?: boolean },
    ): Promise<import("@/lib/types").HostRecipeStartResult> =>
      request(`/api/v1/hosts/${hostId}/recipes/${encodeURIComponent(slug)}/start`, {
        method: "POST",
        ...(body ? { body: JSON.stringify(body) } : {}),
      }),
    // Autostart per box (P3): the operator's on/off switch. GET reads the state,
    // PUT sets it (admin only) and answers with the same object — so
    // no optimistic update is needed in the frontend.
    autostart: (hostId: string): Promise<import("@/lib/types").HostAutostartStatus> =>
      request(`/api/v1/hosts/${hostId}/autostart`),
    setAutostart: (
      hostId: string,
      data: { enabled: boolean; recipe_slug?: string | null },
    ): Promise<import("@/lib/types").HostAutostartStatus> =>
      request(`/api/v1/hosts/${hostId}/autostart`, { method: "PUT", body: JSON.stringify(data) }),
  },

  // ── mc-node-agent pairing (Fleet & Rezepte v2, Phase 1) ──────────────────────
  nodes: {
    // "Device reports itself" — alternative to SSH onboarding for boxes
    // that MC cannot reach via SSH. Returns the ready-made install one-liner.
    createPairingCode: (data: NodePairingCodeRequest): Promise<NodePairingCodeResponse> =>
      request("/api/v1/nodes/pairing-codes", { method: "POST", body: JSON.stringify(data) }),

    // ── Device control ───────────────────────────────────────────────────
    // Actual + target + ready-made traffic light per device. No remote command: setDesiredState
    // only stores the target, the device fetches it on the next heartbeat.
    devices: (): Promise<Device[]> => request("/api/v1/nodes/devices"),
    // PUT, not PATCH: the body REPLACES the target state completely.
    // Whoever changes only the GPU mode must send the other fields along —
    // otherwise it deletes them (`{}` = "MC no longer controls this device").
    setDesiredState: (hostId: string, desired: DesiredState): Promise<Device> =>
      request(`/api/v1/nodes/${hostId}/device-state`, {
        method: "PUT",
        body: JSON.stringify(desired),
      }),
  },

  // ── CLI Sessions (global) ────────────────────────────────────────────────
  cliSessions: {
    startShell: (agentId: string) =>
      request<{ ok: boolean; session: string }>(`/api/v1/agents/${agentId}/shell`, { method: "POST" }),
    stopShell: (agentId: string) =>
      request<{ ok: boolean }>(`/api/v1/agents/${agentId}/shell`, { method: "DELETE" }),
    /** Async: fetches a single-use stream ticket (never the login token). */
    ptyWsUrl: (agentId: string): Promise<string> =>
      withStreamTicket(`${wsBase()}/api/v1/agents/${agentId}/terminal`),
    hostPtyWsUrl: (agentId: string): Promise<string> =>
      withStreamTicket(`${wsBase()}/api/v1/host-agents/${agentId}/terminal`),
  },

  // ── Browser Live View (view-only CDP screencast) ─────────────────────────
  browserLive: {
    // 502 when the shared cdp-browser container isn't running (browser profile).
    // `agentId` (bauplan.md PR B1): scope to that agent's own tabs via
    // cdp-gateway — omitted, unresolvable or gateway-down all fall back to
    // every tab in the shared browser (unchanged pre-B1 behaviour).
    targets: (agentId?: string): Promise<BrowserLiveTargetsResponse> =>
      request(`/api/v1/browser-live/targets${agentId ? `?agent_id=${encodeURIComponent(agentId)}` : ""}`),
  },
};

/** WebSocket base: the configured API origin with ws(s) scheme, or "" for
 *  same-origin relative URLs. */
function wsBase(): string {
  return BASE_URL.replace(/^http/, "ws");
}

// Separate helper (not on `api`, mirrors cliSessions.*WsUrl). Async: fetches a
// single-use stream ticket — the login token never goes into the URL.
// Target selection after connecting goes over the socket itself
// ({"select": "<id>"}) so the client doesn't reconnect just to switch tabs;
// `targetId`/`follow` only seed the very first attach.
export function browserLiveWsUrl(
  targetId?: string,
  opts?: { follow?: boolean; agentId?: string },
): Promise<string> {
  const params = new URLSearchParams();
  if (targetId) params.set("target", targetId);
  if (opts?.follow === false) params.set("follow", "0");
  // bauplan.md PR B1: scopes the whole stream (picker, follow, "no open
  // page") to this agent's own tabs — see api.browserLive.targets' comment
  // for the fallback rule.
  if (opts?.agentId) params.set("agent_id", opts.agentId);
  const query = params.toString();
  return withStreamTicket(`${wsBase()}/api/v1/browser-live/ws${query ? `?${query}` : ""}`);
}

// ── SSE URLs ──────────────────────────────────────────────────────────────────
export const sseUrls = {
  agents: () => `${BASE_URL}/api/v1/agents/stream`,
  approvals: () => `${BASE_URL}/api/v1/approvals/stream`,
  activity: () => `${BASE_URL}/api/v1/activity/stream`,
  schedule: () => `${BASE_URL}/api/v1/schedule/stream`,
  chat: (agentId: string) => `${BASE_URL}/api/v1/agents/${agentId}/chat/stream`,
  /** A further chat's live answer (preview / tool output), ADR-106. */
  recordChat: (chatId: string) => `${BASE_URL}/api/v1/chat-record/chats/${encodeURIComponent(chatId)}/stream`,
  /** A chat's content-free card signal (`chat_card`, ADR-113 PR C). */
  chatCards: (chatId: string) => `${BASE_URL}/api/v1/voice/live/chats/${encodeURIComponent(chatId)}/cards/stream`,
};
