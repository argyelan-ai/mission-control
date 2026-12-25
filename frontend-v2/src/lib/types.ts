// ── Core Entities ──────────────────────────────────────────────────────────────

export type AgentStatus = "online" | "offline" | "busy" | "working" | "idle" | "error" | "provisioning" | "restarting" | "archived";
export type TaskStatus = "inbox" | "in_progress" | "review" | "user_test" | "waiting" | "done" | "blocked" | "failed" | "aborted";
export type Priority = "low" | "medium" | "high" | "critical";
export type Severity = "info" | "warning" | "error" | "critical";
export type ApprovalStatus = "pending" | "approved" | "rejected" | "expired";
export type MemoryType = "knowledge" | "lesson" | "reference" | "journal" | "weekly_review" | "research" | "insight";
export type ReviewDecision = "approved" | "changes_requested" | "hold";

export interface Board {
  id: string;
  name: string;
  slug: string;
  description: string | null;
  icon: string | null;
  color: string | null;
  require_approval_for_done: boolean;
  require_review_before_done: boolean;
  only_lead_can_change_status: boolean;
  auto_dispatch_enabled: boolean;
  objective: string | null;
  target_date: string | null;
  stats_cache: BoardStats | null;
  sort_order: number;
  is_archived: boolean;
  created_at: string;
  updated_at: string;
}

export interface BoardStats {
  tasks_total?: number;
  tasks_active?: number;
  agents_online?: number;
  agents_total?: number;
}

// ── Project Phase ──────────────────────────────────────────────────────────

export type ProjectPhaseStatus =
  | "pending"
  | "active"
  | "completed"
  | "blocked"
  | "awaiting_approval";

export type PhaseFailurePolicy = "retry" | "halt" | "skip";

export interface ProjectPhase {
  id: string;
  project_id: string;
  title: string;
  order: number;
  status: ProjectPhaseStatus;
  depends_on_phases: string[] | null;
  gate_required: boolean;
  failure_policy: PhaseFailurePolicy;
  default_agent_id: string | null;
  git_branch: string | null;
  started_at: string | null;
  completed_at: string | null;
  created_at: string;
}

export interface Project {
  id: string;
  board_id: string;
  name: string;
  description: string | null;
  project_type: ProjectType;
  status: ProjectStatus;
  priority: Priority;
  plan_summary: string | null;
  progress_pct: number;
  github_repo_url: string | null;
  github_repo_name: string | null;
  workspace_path: string | null;
  project_config: ProjectConfig | null;
  created_by: string;
  started_at: string | null;
  completed_at: string | null;
  created_at: string;
  updated_at: string;
  // Project System Extensions
  briefing_doc?: string | null;
  parent_project_id?: string | null;
  last_active_phase_id?: string | null;
  resume_briefing?: string | null;
}

export interface ProjectConfig {
  stack?: "node" | "python" | string;
  framework?: string;
  source_dir?: string;
  source_dirs?: string[];
  dev_command?: string;
  test_command?: string;
  build_command?: string;
  notes?: string;
  has_docker?: boolean;
  review_policy?: "always" | "browser_only" | "never";
  test_policy?: string;
}

export interface ProjectGitInfo {
  has_repo: boolean;
  repo_name: string | null;
  repo_url: string | null;
  branches: string[];
  // ADR-052: Registry-Anbindung fuer die Task-Maske (Rules-Badge + Link)
  repo_id: string | null;
  has_rules: boolean;
}

export interface TaskChecklistItem {
  id: string;
  task_id: string;
  agent_id: string | null;
  title: string;
  status: "pending" | "in_progress" | "done" | "blocked" | "skipped";
  sort_order: number;
  /** "manual" (a person or `mc checklist`) or "agent_todo" (mirrored from the
   *  model's todo list). Absent on older backends. */
  source?: "manual" | "agent_todo";
  completed_at: string | null;
  created_at: string;
}

export interface TaskGitCommit {
  hash: string;
  message: string;
  author: string;
  date: string;
}

export interface TaskGitInfo {
  branch: string | null;
  last_commit: string | null;
  uncommitted: boolean;
  ahead: number;
  workspace_path: string | null;
  commits?: TaskGitCommit[];
  pr_url?: string | null;
  repo_url?: string | null;
  repo_name?: string | null;
}

export interface CommitDiffLine {
  type: "add" | "del" | "ctx";
  content: string;
  old_no: number | null;
  new_no: number | null;
}

export interface CommitDiffHunk {
  header: string;
  lines: CommitDiffLine[];
}

export interface CommitDiffFile {
  filename: string;
  additions: number;
  deletions: number;
  hunks: CommitDiffHunk[];
}

export interface CommitDiff {
  hash: string;
  message: string;
  author: string;
  date: string;
  stats: { files: number; additions: number; deletions: number };
  files: CommitDiffFile[];
  /** Chat diff only (`GET /agents/{id}/chat/diff`): which view this is. */
  scope?: "worktree" | "last-commit";
  /** Chat diff, last-commit only: ISO author time — format it in the UI's
   *  locale (`date` is git's English relative text). */
  committed_at?: string | null;
  /** Chat diff only: WHICH repository is shown and why. */
  source?: ChatDiffSource;
}

/** Why the chat diff shows this repository — a code the UI translates:
 *  the running task's workspace, the chat session's own folder, or (only
 *  when the session recorded no folder) the agent's workspace root. Never a
 *  guessed "last used" repository (removed 12.10.2026). */
export type ChatDiffSourceKind = "task" | "session" | "workspace";

export interface ChatDiffSource {
  kind: ChatDiffSourceKind;
  /** Folder name of the repository. */
  repo: string;
  /** Checked-out branch, or the short commit id when HEAD is detached. */
  branch: string | null;
  /** Location as the agent sees it (`/workspace/…`, `~/…`). */
  path: string;
  /** Commits ahead of / behind the branch's upstream; `null` without one. */
  ahead?: number | null;
  behind?: number | null;
}

export interface Task {
  id: string;
  board_id: string;
  project_id: string | null;
  phase_id: string | null;
  parent_task_id: string | null;
  title: string;
  description: string | null;
  status: TaskStatus;
  priority: Priority;
  task_type: "story" | "bug" | "revision" | "chore";
  assigned_agent_id: string | null;
  /** The agent that last handed this card to review, and when — read from
   *  the status history by the task list / single-task read (not a column).
   *  The hand-off clears `assigned_agent_id` (operator review) or moves it to
   *  the reviewer, so this is the only place the builder is still named.
   *  Absent from other task payloads. See lib/taskDelivery.ts. */
  delivered_by_agent_id?: string | null;
  delivered_at?: string | null;
  started_at: string | null;
  completed_at: string | null;
  due_at: string | null;
  sort_order: number;
  is_auto_created: boolean;
  auto_reason: string | null;
  pipeline_id: string | null;
  pipeline_stage: string | null;
  // Ownership
  owner_agent_id: string | null;
  // Delegation Contract
  delegation_type: "code_change" | "visual_proof" | "credential_bound" | "review" | null;
  branch_name: string | null;
  /** PR recorded on the task (set by the backend or the agent's review PATCH). */
  pr_url?: string | null;
  /** Set by the backend while status == blocked (naive UTC), cleared on leave. */
  blocked_at?: string | null;
  pr_number?: number | null;
  triggered_by_deliverable_id: string | null;
  target_url: string | null;
  acceptance_criteria: string | null;
  requires_auth: boolean;
  source_task_id: string | null;
  // Report-Back
  report_back_required: boolean;
  report_back_status: "none" | "pending" | "sent" | "fallback_sent" | "failed" | null;
  // Review Decision
  review_decision: ReviewDecision | null;
  review_decided_at: string | null;
  // Pre-Dispatch Gating
  dispatch_phase: "planning" | "ready" | null;
  // Operator-Intake (Phase 2)
  intake_mode: "quick" | "structured" | null;
  request_kind: "code_change" | "content_create" | "research" | "browser_task" | "credential_task" | "mixed" | null;
  desired_output: string | null;
  scope_out: string | null;
  risk_notes: string | null;
  reference_urls: string[] | null;
  reference_notes: string | null;
  approval_policy: "never" | "on_plan" | "on_execution" | "on_publish" | "on_sensitive_action" | "always" | null;
  autonomy_level: "advise_only" | "draft_only" | "execute_low_risk" | "execute_with_approval_on_risk" | "manual_dispatch_required" | null;
  publish_allowed: boolean | null;
  needs_browser: boolean | null;
  e2e_test_required?: boolean | null;
  human_review_required?: boolean | null;
  skip_review?: boolean;
  blocker_to_operator?: boolean | null;
  use_separate_repo: boolean;
  repo_id: string | null;
  credential_consent: boolean | null;
  credential_id: string | null;
  // Planner Mode
  planner_mode: "auto" | "with_planner" | "direct";
  // Operational Controls
  run_control: "stopped" | "manual_hold" | null;
  dispatch_intent: "root" | "subtask" | "review_handoff" | "review_rework" | "manual_redispatch";
  dispatch_attempt_id: string | null;
  // Spawn Tracking
  spawn_session_key: string | null;
  spawn_run_id: string | null;
  workspace_port: number | null;
  workspace_path: string | null;
  checklist_total: number;
  checklist_done: number;
  dispatched_at: string | null;
  ack_at: string | null;
  last_activity_at: string | null;
  created_at: string;
  updated_at: string;
  // Creator
  created_by_user_id: string | null;
}

// ── Task Deliverables ──────────────────────────────────────────────────────

export type DeliverableScope = "task" | "phase" | "project";

export interface TaskDeliverable {
  id: string;
  task_id: string;
  agent_id: string;
  agent_name?: string;
  deliverable_type: "screenshot" | "file" | "url" | "artifact" | "document" | "data" | "video";
  title: string;
  path: string | null;
  description: string | null;
  // V2 fields
  content?: string | null;
  scope?: DeliverableScope;
  tags?: string[] | null;
  is_pinned?: boolean;
  is_reusable?: boolean;
  git_commit_hash?: string | null;
  created_at: string;
  // Only set when LIST was called with ?include_subtasks=true.
  // Allows UI grouping by source task without an extra query.
  source_task_id?: string;
  source_task_title?: string;
  source_depth?: number; // 0 = self, 1 = direct child, 2 = grandchild, ...
}

export interface DeliverableReference {
  id: string;
  source_deliverable_id: string;
  target_project_id: string;
  created_at: string;
}

export interface DeliverableDirectoryEntry {
  name: string;
  type: "file" | "directory";
  size: number | null;
}

export interface DeliverableDirectory {
  root_path: string;
  current_path: string;
  entries: DeliverableDirectoryEntry[];
}

// ── Reference Files (ADR-054) ────────────────────────────────────────────────
// Operator-uploaded example/asset files for tasks & projects. Agents read
// them directly — `abs_path` is baked into the dispatch directive.

export interface ReferenceFile {
  id: string;
  board_id: string;
  task_id: string | null;
  project_id: string | null;
  rel_path: string;
  original_name: string;
  mime: string;
  size: number;
  note: string | null;
  created_at: string;
  abs_path: string;
  /** Only set by GET /references?task_id=X — true when inherited from the task's project. */
  inherited?: boolean;
}

// ── Files (global filesystem browser, /api/v1/files/*) ─────────────────────
// Backend contract: deliverables, workspaces, vault, etc. as browsable roots.
// `native_open` (per root) + `native_open_available` (per response/meta) gate
// the macOS "Im Finder" affordance; on mobile/remote it is simply absent.

export interface FsRoot {
  key: string;
  label: string;
  icon: string;
  native_open: boolean;
  indexed_count: number;
  deletable: boolean;
}

export interface FsEntry {
  name: string;
  type: "file" | "directory";
  size: number;
  mime: string | null;
  mtime: number;
  is_directory: boolean;
  /** Task title for Deliverables UUID-named folders. Absent/null on older
   *  servers and on roots that don't map to a task (vault, media, ...). */
  display_name?: string | null;
  agent_slug?: string | null;
  task_id?: string | null;
}

// ── Task Workspace (read-only browser over task.workspace_path) ────────────

export interface TaskWorkspaceListing {
  exists: boolean;
  subpath: string;
  entries: FsEntry[];
}

export interface FsMeta {
  root: string;
  subpath: string;
  name: string;
  type: string;
  size: number;
  mime: string | null;
  mtime: number;
  is_directory: boolean;
  reachable: boolean;
  native_open_available: boolean;
  task_id: string | null;
  deliverable_id: string | null;
  agent_slug: string | null;
}

export interface FsSearchResult {
  root: string;
  rel_path: string;
  name: string;
  size: number;
  mime: string | null;
  mtime: number;
  agent_slug: string | null;
  task_id: string | null;
}

/** A single file sitting in the trash (~/.mc/.trash). `trash_id` is the
 *  `.trash`-relative `<ts>/<root_key>/<rel>` string — the stable selection key
 *  (analogous to FsBrowser keying off subpaths). `deleted_at` is derived from
 *  the timestamp directory and groups entries in the trash view. */
export interface TrashEntry {
  trash_id: string;
  original_root: string;
  original_subpath: string;
  name: string;
  size: number;
  mtime: number;
  deleted_at: string;
}

export type SystemMode = "active" | "draining" | "halted";
export type RunControl = "stopped" | "manual_hold" | null;
export type DispatchIntent = "root" | "subtask" | "review_handoff" | "review_rework" | "manual_redispatch";
export type AgentOperationalMode = "active" | "paused";

export interface SystemModeMeta {
  mode: SystemMode;
  previous_mode: SystemMode | null;
  changed_by: string | null;
  changed_at: string | null;
  reason: string;
}

export interface TaskComment {
  id: string;
  task_id: string;
  author_type: "user" | "agent" | "system";
  author_agent_id: string | null;
  author_agent_name: string | null;
  author_agent_emoji: string | null;
  comment_type?: string;
  content: string;
  created_at: string;
}

export interface TaskDependencyInfo {
  task_id: string;
  title: string;
  status: TaskStatus;
}

export interface TaskEvent {
  id: string;
  task_id: string;
  board_id?: string;
  agent_id: string | null;
  agent_name?: string | null;
  event_type?: string;
  title?: string;
  from_status: TaskStatus | string;
  to_status: TaskStatus | string;
  changed_by: "user" | "agent" | "watchdog" | "system" | string;
  metadata?: Record<string, unknown> | null;
  reason?: string | null;
  created_at: string;
}

// ── Task Thread (comm_v2, user-side read API) ──────────────────────────────
// Shape: mc-ui-redesign/04-thread-read-api-shape.md. delivered_at/read_at and
// delivery are optional — the backend omits what its models don't track.

export type ThreadDirection = "user_to_agent" | "agent_to_user" | "system";
export type ThreadDelivery = "queued" | "delivered" | "read" | "failed";

export interface ThreadAuthor {
  kind: "user" | "agent" | "system" | string;
  /** null for user/system rows — the backend tracks no user identity on senders. */
  id: string | null;
  display: string;
}

export interface ThreadMessage {
  seq: number;
  id: string;
  direction: ThreadDirection;
  author: ThreadAuthor;
  body: string;
  body_format: string;
  created_at: string;
  delivery?: ThreadDelivery;
  delivered_at?: string | null;
  read_at?: string | null;
  error?: string | null;
}

export interface ThreadRecipient {
  kind: "agent" | "user" | "role" | string;
  id: string;
  display: string;
  listening: boolean;
  reason: "assignee" | "reviewer" | "watcher" | string;
}

/** The question the task waits on — newest open blocking one, else newest
 *  open one. "Reply" answers it with a thread reply (`reply_to` = `id`). */
export interface TaskOpenQuestion {
  id: string;
  body: string;
  blocking: boolean;
  options: string[];
  author: ThreadAuthor;
  asker_agent_id: string | null;
  created_at: string;
}

export interface TaskThreadResponse {
  task_id: string;
  recipient: ThreadRecipient | null;
  messages: ThreadMessage[];
  has_more_before: boolean;
  latest_seq: number;
  my_read_seq: number;
  open_question?: TaskOpenQuestion | null;
}

// ── Task Flight Recorder (Timeline) ─────────────────────────────────────────

export interface TaskTimelineEntry {
  ts: string;
  source: "milestone" | "task_event" | "activity_event" | "comment";
  kind: string;
  title: string;
  detail?: string | null;
  actor?: string | null;
  meta?: Record<string, unknown> | null;
}

// ── Task run record ("Laufakte", GET /api/v1/tasks/{id}/run-record) ─────────
// Mirrors backend/app/services/run_record.py build_run_record(). The box and
// field names are the backend's (German) keys; the UI puts English/German
// labels on top via i18n. The CONTENT (titles, comment text, step text) stays
// in the working language and is shown as-is — never translated.

export interface RunRecordChildItem {
  titel: string | null;
  status: TaskStatus;
}

export interface RunRecord {
  auftrag: {
    task_id: string;
    board_id: string;
    titel: string;
    beschreibung: string | null;
    status: TaskStatus;
    kinder: {
      total: number;
      by_status: Partial<Record<TaskStatus, number>>;
      /** Only present at <= 20 children. */
      items?: RunRecordChildItem[];
    };
  };
  zeiten: {
    erstellt: string | null;
    dispatched: string | null;
    bestaetigt: string | null;
    abgeschlossen: string | null;
    dauer_sekunden: number | null;
  };
  plan: { ts: string; typ: string | null; autor: string | null; inhalt: string | null }[];
  schritte: {
    ts: string;
    quelle: "status" | "ereignis";
    actor_label: string | null;
    changed_by: string | null;
    text: string | null;
  }[];
  beweise: {
    anzahl: number;
    nach_typ: Record<string, number>;
    items: { ts: string; typ: string; titel: string | null; pfad: string | null }[];
  };
  kosten: {
    gesamt_usd: number;
    je_anbieter: Record<string, { usd: number; input_tokens: number; output_tokens: number }>;
    kinder_anteil_usd: number;
    /** Present while no Anthropic usage is attributed — Claude cost is not tracked. */
    hinweis?: string;
  };
  entscheidungen: {
    ts: string;
    typ: string;
    /** "offen" = still pending. */
    status: "approved" | "rejected" | "offen";
    description: string | null;
    resolver_note: string | null;
  }[];
  reibung: Record<string, { anzahl: number; erste: string; letzte: string }>;
}

export interface TaskTimelineResponse {
  task: {
    id: string;
    board_id: string;
    title: string;
    status: TaskStatus;
    priority: Priority;
    assigned_agent_id: string | null;
    created_at: string;
    dispatched_at: string | null;
    ack_at: string | null;
    blocked_at: string | null;
    completed_at: string | null;
  };
  entries: TaskTimelineEntry[];
  total: number;
  truncated: boolean;
}

// ── Pipeline ──────────────────────────────────────────────────────────────────

export interface PipelineTask {
  id: string;
  title: string;
  priority: Priority;
  parent_task_id: string | null;
  agent: { name: string; emoji: string } | null;
  has_blocked_deps: boolean;
  tags?: { name: string; color: string | null }[];
  review_decision?: ReviewDecision | null;
  dispatch_phase?: "planning" | "ready" | null;
}

export interface TaskPipelineResponse {
  pipeline: {
    inbox: PipelineTask[];
    in_progress: PipelineTask[];
    review: PipelineTask[];
    user_test: PipelineTask[];
    waiting: PipelineTask[];
    blocked: PipelineTask[];
    failed: PipelineTask[];
    aborted: PipelineTask[];
  };
  done_count: number;
  failed_count: number;
}

export type ProvisionStatus = "local" | "provisioning" | "provisioned" | "error" | "offline";

/**
 * Task transcript entry as returned by GET /tasks/{id}/transcript. Since the
 * Phase 29 Gateway removal, the transcript is reconstructed from TaskComment
 * rows (runtime-agnostic) rather than Anthropic chat-history blocks — plain
 * `content` text, not `parts`.
 */
export interface TranscriptMessage {
  role: string;
  content: string;
  ts: string | null;
  comment_type: string;
}

// Harness/Provider-Decoupling (ADR-056) — the CLI harness driving an agent's
// session, independent of the LLM runtime/protocol behind it.
export type Harness = "claude" | "openclaude" | "omp" | "kimi";

export const HARNESS_LABELS: Record<Harness, string> = {
  claude: "Claude Code",
  openclaude: "OpenClaude",
  omp: "omp",
  kimi: "Kimi Code",
};

// Harness values that exist ONLY in the host world: hermes (ADR-064), grok
// (ADR-066), kimi (2026-07-24, boss-host pattern — kimi is ALSO a cli-bridge
// harness; here it appears as its host form). Kept separate from the
// cli-bridge `Harness` union + HARNESS_LABELS so those stay cli-bridge-scoped.
//
// This is a TYPE for values read off existing agents — it is NOT the list of
// harnesses a host agent may be created with. That list is the backend's
// HostHarnessAdapter registry, delivered as CompatMatrix.host_harnesses, and
// it also contains "claude" (which lives in `Harness`). The agent wizard reads
// the registry; nothing should enumerate host harnesses from here.
export type HostHarness = "hermes" | "grok" | "kimi";

export const HOST_HARNESS_LABELS: Record<HostHarness, string> = {
  hermes: "Hermes",
  grok: "Grok Build",
  kimi: "Kimi Code",
};

// NOTE: the wire protocol of a host harness is NOT mirrored here any more.
// It arrives with the harness itself in CompatMatrix.host_harnesses (see
// below) — the local copy was a second truth that could not follow a newly
// registered adapter.

export interface Agent {
  id: string;
  board_id: string | null;
  name: string;
  role: string | null;
  // Canonical form of `role`, resolved server-side (case/whitespace-insensitive
  // match against the AgentRole enum; null when `role` doesn't match any known
  // role — e.g. freetext). `GET /api/v1/agents` only; use this for strict role
  // comparisons instead of the raw `role` string (see lib/reviewRouting.ts).
  role_canonical: string | null;
  emoji: string | null;
  status: AgentStatus;
  model: string | null;
  secret_id: string | null;  // Per-Agent API-Key override (FK to secrets.id)
  is_board_lead: boolean;
  heartbeat_config: { interval: string; target: string };
  skills: string[];
  skill_filter: string[] | null;
  cli_plugins: string[] | null;
  cli_skills: string[] | null;
  mcp_servers: string[] | null;
  scopes: string[];
  identity_md: string | null;
  soul_md: string | null;
  tools_md: string | null;
  heartbeat_md: string | null;
  rules_md: string | null;
  memory_md: string | null;
  last_seen_at: string | null;
  last_task_activity_at: string | null;
  /** When the agent's chat last saw anything: the newest entry of its chat
   *  session, else the last task activity. Sent by the agent and chat list
   *  endpoints only (not the single-agent GET). */
  last_chat_activity_at?: string | null;
  current_task_id: string | null;
  /** The task the agent's live run works on, from the bridge's run record
   *  (ACP agents only); null without a live run or a record. Unlike
   *  current_task_id it also names a review card. */
  run_task_id?: string | null;
  /** null = unknown (agent has reported no context value for >= 3 heartbeats) */
  context_tokens: number | null;
  context_max: number;
  session_message_count: number;
  total_tasks_completed: number;
  total_compactions: number;
  template_id: string | null;
  // Agent Council fields
  /**
   * Agent home path on host (~/.mc/workspaces/{slug} for cli-bridge;
   * ~/.openclaw/agents/{slug} for legacy host). Phase 14 / ADR-022 repurpose;
   * NOT a Gateway VPS path despite legacy SQLModel docstring. Phase 30 D-12.
   */
  workspace_path: string | null;
  provision_status: ProvisionStatus;
  provisioned_at: string | null;
  archived_at?: string | null;
  discord_channel_id: string | null;
  discord_channel_name: string | null;
  // Runtime observability
  last_trigger_at: string | null;
  last_dispatch_error: string | null;
  run_state: "idle" | "running" | "recovering" | "aborted" | "blocked";
  operational_mode: AgentOperationalMode;
  agent_runtime: "claude-code" | "manual" | "cli-bridge" | "host";
  // Per-agent runtime selection (cli-bridge only — Phase 2). NULL means
  // the agent falls back to docker-compose env defaults.
  runtime_id: string | null;
  pending_runtime_sync: boolean;
  // Harness/Provider-Decoupling (ADR-056) — explicit CLI harness override.
  // NULL means the harness is derived from the runtime's protocol.
  // "hermes" (ADR-064) and "grok" (ADR-066) are host-only harness values
  // (HostHarnessAdapter registry, backend/app/services/host_harness_adapter.py) —
  // intentionally outside the cli-bridge-facing `Harness` union so HARNESS_LABELS
  // stays cli-bridge-only. Labels for host harnesses live in HOST_HARNESS_LABELS.
  harness?: Harness | HostHarness | null;
  // Derived by the backend (no DB column) from the SAME function the switch
  // endpoint guards with — services/host_harness_adapter.py::
  // runtime_switch_availability, surfaced as pydantic computed fields on the
  // Agent model, so list AND detail responses carry them.
  //
  // READ THESE. Do not re-derive switchability in the UI: the old
  // `agent_runtime === "host" && harness === "hermes"` rule silently locked
  // every host harness registered after Hermes (grok, kimi, claude/Boss) out
  // of the runtime picker even though the backend could switch them.
  // `runtime_switch_blocked_reason` is user-facing English, non-null exactly
  // when `runtime_switchable` is false.
  runtime_switchable: boolean;
  runtime_switch_blocked_reason: string | null;
  // Derived by the backend (models/agent.py computed field): this agent is
  // driven over ACP, so its chat IS the session — the native TUI in tmux
  // window 0 runs nothing the operator sends. The Chat/Terminal toggle is not
  // rendered for such an agent; `?view=terminal` stays as a deep link.
  // Absent on older backends = not headless.
  headless_chat?: boolean;
  // ADR-110 §4: a sealed place (the right hand). It takes no tasks, so the
  // assignment pickers leave it out. Absent on older backends = not sealed.
  sealed?: boolean;
  // Derived by the backend (models/agent.py computed field, from the
  // transcript adapter): this agent runs a task in a session of its OWN
  // beside the chat, so the chat shows the task's steps itself (spec A).
  // Gate on this, never on a harness name. Absent on older backends = no.
  tasks_in_own_session?: boolean;
  // Derived by the backend (models/agent.py computed field, the send path's
  // own routing rule): a new further chat of this agent could run. "New
  // chat" gates on this, never on a harness name. Absent on older backends = no.
  can_start_chat?: boolean;
  /** Derived by the backend: a chat of the chat core can begin with this agent.
   *  The "New chat" picker offers only these while the core runs. */
  can_start_core_chat?: boolean;
  /** ADR-106: what "+ New" does for this agent — several chats, start fresh, or one chat. */
  chat_mode?: "many" | "fresh" | "one";
  // Split language fields (Migration 0201) — two audiences, two settings.
  // operator_language: what the agent writes TO the operator (mc report/
  // msg/ask, chat replies). work_language: agent-to-agent traffic (task
  // comments, reflections, handoffs, checklist items, deliverable text).
  // Both default "en"; older backends before this migration won't send
  // either key, hence optional.
  operator_language?: string;
  work_language?: string;
  created_at: string;
  updated_at: string;
}

// One row of the chat lists (`/host-sessions/agents`, `/docker-sessions/agents`).
// The backend sends only these fields (`SessionAgentRow`,
// backend/app/routers/cli_terminal.py), not the whole agent, so the type must
// not claim more: a read of a dropped field fails `tsc` instead of silently
// being `undefined`. Adding a field means adding it on both sides — the drift
// test (lib/__tests__/sessionAgent.test.ts) compares the two lists.
export const SESSION_AGENT_KEYS = [
  "id",
  "name",
  "slug",
  "emoji",
  "status",
  "run_state",
  "harness",
  "model",
  "agent_runtime",
  "runtime_id",
  "board_id",
  "current_task_id",
  "last_seen_at",
  "last_task_activity_at",
  "last_chat_activity_at",
  "updated_at",
  "headless_chat",
  "tasks_in_own_session",
  "can_start_chat",
  "can_start_core_chat",
  "chat_mode",
  "sealed",
] as const;

export type SessionAgent = Pick<
  Agent,
  Exclude<(typeof SESSION_AGENT_KEYS)[number], "slug">
> & {
  // DB column the shared `Agent` type does not declare.
  slug?: string | null;
};

// Onboarding-wizard readiness gate (2026-07-10). ready = provisioned + live;
// NOT a round-tripped message (synchronous trigger retired in Phase 29).
export interface AgentReadinessCheck {
  label: string;
  ok: boolean;
  detail: string;
}

export interface AgentReadiness {
  provision_status: ProvisionStatus;
  runtime: string;
  ready: boolean;
  checks: AgentReadinessCheck[];
}

export interface AgentTemplate {
  id: string;
  name: string;
  emoji: string;
  role: string | null;
  default_model: string | null;
  soul_md: string | null;
  skills: string[];
  skill_filter: string[] | null;
  cli_plugins: string[] | null;
  scopes: string[];
  is_builtin: boolean;
  created_at: string;
  updated_at: string;
}

export interface AgentMetrics {
  id: string;
  agent_id: string;
  period_start: string;
  period_end: string;
  tasks_started: number;
  tasks_completed: number;
  comments_posted: number;
  context_tokens_avg: number;
  context_tokens_max: number;
  heartbeats_total: number;
  heartbeats_failed: number;
  errors_total: number;
  compactions: number;
  resets: number;
  avg_task_duration_minutes: number | null;
  idle_minutes: number;
}

// Phase 5 MSY-03: attachment metadata stored in BoardMemory.attachments JSON.
// path is relative to ~/.mc/attachments/ (e.g. "{board_id}/{memory_id}/{filename}");
// backend resolves absolute via HOME_HOST env-var (see RESEARCH.md Pattern 2).
export interface BoardMemoryAttachment {
  path: string;
  mime_type: string;
  size_bytes: number;
  original_name: string;
}

export interface BoardMemory {
  id: string;
  board_id: string | null;
  agent_id: string | null;
  title: string | null;
  content: string;
  tags: string[];
  source: string;
  memory_type: MemoryType;
  is_pinned: boolean;
  auto_generated: boolean;
  linked_ids: string[];
  created_at: string;
  updated_at: string;
  // Phase 5 MSY-02 (dedup) — both nullable, set by Plan 05-05 dedup logic:
  content_hash?: string | null;
  merge_candidate_id?: string | null;
  // Phase 5 MSY-03 (attachments) — nullable; populated by Plan 05-06 routes:
  attachments?: BoardMemoryAttachment[] | null;
}

export type AutonomyLevel = "L1" | "L2" | "L3";

export interface Approval {
  id: string;
  board_id: string;
  task_id: string | null;
  agent_id: string;
  action_type: string;
  description: string;
  payload: Record<string, unknown> | null;
  confidence: number | null;
  status: ApprovalStatus;
  autonomy_level: AutonomyLevel | null;
  resolved_at: string | null;
  resolver_note: string | null;
  failure_reason: string | null;
  expires_at: string | null;
  created_at: string;
  /** ADR-100 §6: the session message that most recently reached this
   *  agent before the card was raised — "triggered by a message from X".
   *  Absent on older backends, null when no message came first. */
  triggered_by?: ApprovalTrigger | null;
}

export interface ApprovalTrigger {
  /** Sender address; null when the sender row is gone. */
  from: string | null;
  thread_id: string;
  message_id: string;
  at: string;
}

export interface VisualReviewPayload {
  screenshots: string[];
  preview_url?: string;
}

export interface ActivityEvent {
  id: string;
  event_type: string;
  board_id: string | null;
  task_id: string | null;
  agent_id: string | null;
  project_id: string | null;
  title: string;
  detail: Record<string, unknown> | null;
  severity: Severity;
  created_at: string;
}

// Phase 31 / OCS-15: Gateway, OpenClawHealth, OpenClawModel,
// OpenClawSyncResult, GatewaySession interfaces removed (Phase 29+30
// deleted the backing tables and routes). DiscordChannel went with the
// /api/v1/discord/* router in E5.

export interface Tag {
  id: string;
  name: string;
  slug: string;
  color: string | null;
  created_at: string;
}

export interface MetricsSnapshot {
  ts: string;
  cpu_pct: number;
  memory_pct: number;
  memory_used_gb: number;
  memory_total_gb: number;
  disk_pct: number;
  disk_used_gb: number;
  disk_total_gb: number;
  db_latency_ms: number | null;
  redis_latency_ms: number | null;
}

export interface MetricsHistoryResponse {
  snapshots: MetricsSnapshot[];
  count: number;
}

export interface SystemStatus {
  status: "healthy" | "degraded" | "down";
  components: {
    database: { status: string; latency_ms?: number; error?: string };
    redis: { status: string; latency_ms?: number; error?: string };
    gateway: { status: string; url?: string; error?: string };
    watchdog: {
      status: string;
      /** "local" = API process, "worker" = worker container, null when stopped */
      source?: "local" | "worker" | null;
      last_seen?: string | null;
      last_check?: string | null;
      checks_total?: number;
    };
    task_runner?: { status: string; source?: "local" | "worker" | null; last_seen?: string | null };
  };
  resources: MetricsSnapshot | null;
  agents: { total: number; online: number; offline: number };
  uptime_seconds: number;
  version: string;
}

export interface SystemMetrics {
  tasks: { total: number; active: number };
  /** total = non-archived roster; active/paused split by operational_mode
   *  (same as /agents). online counts heartbeat status, paused included. */
  agents: { total: number; online: number; active?: number; paused?: number };
  approvals: { pending: number };
}

// ── Intelligence ──────────────────────────────────────────────────────────────

export interface IntelligenceTaskDurations {
  avg_minutes: number;
  total: number;
  outliers: { task_id: string; title: string; agent_id: string | null; minutes: number; agent?: string }[];
  per_agent: Record<string, number>;
}

export interface IntelligenceAgentPerformance {
  name: string;
  agent_id: string;
  done: number;
  failed: number;
  success_rate: number;
  avg_minutes: number;
}

export interface IntelligenceFailurePatterns {
  total: number;
  patterns: Record<string, number>;
  details: { title: string; agent: string; reason: string; pattern: string }[];
}

export interface IntelligenceAnomaly {
  type: string;
  description: string;
  severity: "info" | "warning";
  agent_name?: string;
  agent_id?: string;
}

export interface IntelligenceConfig {
  enabled: boolean;
  interval_seconds: number;
  analysis_window_days: number;
  ollama_model: string;
  temperature: number;
  max_tokens: number;
  system_prompt: string;
  outlier_multiplier: number;
  success_rate_threshold: number;
  failure_count_threshold: number;
}

export interface IntelligenceInsights {
  task_durations: IntelligenceTaskDurations;
  agent_performance: IntelligenceAgentPerformance[];
  failure_patterns: IntelligenceFailurePatterns;
  anomalies: IntelligenceAnomaly[];
  analyzed_at: string | null;
}

// ── OpenClaw Skills ───────────────────────────────────────────────────────────

export type SkillStatus = "ready" | "missing_bin" | "missing_env" | "disabled" | "not_installed";

export interface OpenClawSkill {
  name: string;
  key: string;
  description: string;
  emoji?: string;
  homepage?: string;
  os?: string[];
  status: SkillStatus;
  source: "bundled" | "managed" | "workspace";
  requires?: {
    bins?: string[];
    env?: string[];
    config?: string[];
    missingBins?: string[];
    missingEnv?: string[];
  };
  install?: {
    id: string;
    kind: "brew" | "node" | "go" | "uv" | "download";
    label: string;
  }[];
  config?: {
    enabled?: boolean;
    hasApiKey?: boolean;
    env?: Record<string, string>;
  };
}

export interface SkillsResponse {
  skills: OpenClawSkill[];
  gateway_connected: boolean;
  total: number;
  ready: number;
  message?: string;
  error?: string;
}

export interface AgentSkillsResponse {
  skills: OpenClawSkill[];
  agent_skill_filter: string[] | null;
  gateway_connected: boolean;
  cli_plugins: CliPlugin[];
  agent_cli_plugins: string[] | null;
  /** Local custom skills from ~/.mc/skills/ (runtime-agnostic, no gateway). */
  custom_skills?: CustomSkill[];
  /** Agent allowlist for custom skills: null = all, [] = none, [...] = these. */
  agent_cli_skills?: string[] | null;
}

export interface CliPlugin {
  key: string;
  name: string;
  source: string;
  version: string;
  installed: boolean;
}

export interface CustomSkill {
  name: string;
  description: string;
  path: string;
}

export interface GithubSkillRepo {
  name: string;
  source: string;
  version: string;
  skills: string[];
}

// Phase 31 / OCS-15: ClawHubSkill, ClawHubSearchResponse removed (Marketplace
// UI deleted in Plan 31-01; backend /api/v1/clawhub/* routes removed in Phase 29).

// ── Model Catalog ─────────────────────────────────────────────────────────────

export interface ModelInfo {
  id: string;
  name: string;
  provider: string;
  context_window: number | null;
  max_output: number | null;
  input_cost?: number | null;
  output_cost?: number | null;
  capabilities: string[];
  tier: string;
  params: string | null;
  description: string | null;
  available: boolean;
  used_by: { id: string; name: string; emoji: string | null }[];
}

export interface ModelCatalog {
  models: ModelInfo[];
  providers: Record<string, { name: string; color: string }>;
  gateway_connected: boolean;
  total: number;
}

// ── Secrets / API Keys ────────────────────────────────────────────────────────

export interface SecretEntry {
  id: string;
  key: string;
  value_masked: string;
  provider: string | null;
  label: string | null;
  description: string | null;
  created_at: string | null;
  updated_at: string | null;
}

// ── Config checks (Welle 2, ADR-093 §2 "test on save") ──────────────────────
// One row per thing the backend check registry can test (GET /config-checks).
// Never carries key material — only state, a short scrubbed text and an age.

export type ConfigCheckState = "ok" | "fail" | "never_tested";
export type ConfigCheckCost = "free" | "rate_limited" | "quota";

export interface ConfigCheckItem {
  kind: string;
  subject_id: string;
  label: string;
  /** The secret key this thing reads (lets a key field find its check). */
  secret_key: string | null;
  configured: boolean;
  testable: boolean;
  cost: ConfigCheckCost;
  state: ConfigCheckState;
  /** Why it ended this way — machine-readable, worded by the UI through
   *  i18n (lib/checkReason). null while never tested. */
  reason: string | null;
  /** Values for the reason, e.g. `{status: 401}`. Viewers get numbers only. */
  reason_params: Record<string, string | number | boolean>;
  /** English free text from the server — shown only as the detail of an
   *  `unknown` reason. Admin-only; null for viewers. */
  message: string | null;
  duration_ms: number | null;
  checked_at: string | null;
  age_seconds: number | null;
  /** The stored value changed since the last test (state is then never_tested). */
  value_changed: boolean;
  /** Client-side: when this item arrived (ms), so the age can keep counting. */
  received_at_ms?: number;
}

export interface ConfigChecksResponse {
  kinds: { key: string; label: string; cost: ConfigCheckCost }[];
  cost_hints: Record<ConfigCheckCost, string>;
  /** The backend's closed list of reason codes (REASON_CODES). */
  reason_codes?: string[];
  items: ConfigCheckItem[];
}

/** Result of POST …/run: the stored item, or why it could not run (409). */
export interface ConfigCheckRunResult {
  item: ConfigCheckItem;
  notRunnable: "not_configured" | "not_testable" | null;
}

export interface ClaudeLoginState {
  state: "idle" | "starting" | "waiting_for_code" | "verifying" | "connected" | "failed";
  url: string | null;
  /** A code (image_unavailable, setup_token_failed, timeout, code_rejected,
   *  store_failed, saved_not_accepted) — the card words it via i18n. */
  error: string | null;
}

export interface ClaudeStaleAgent {
  id: string;
  name: string;
  busy: boolean;
  started_at: string;
}

/** GET /api/v1/claude-account — the Claude account card. */
export interface ClaudeAccountStatus {
  configured: boolean;
  /** .env / docker/.env.shared still holds a token the agents fall back to
   *  when MC has none (yes/no only, never the value). */
  env_fallback: boolean;
  token_updated_at: string | null;
  check: ConfigCheckItem | null;
  claude_agents: number;
  host_agents: number;
  stale_agents: ClaudeStaleAgent[];
  login: ClaudeLoginState;
}

export interface Credential {
  id: string;
  name: string;
  // ssh_key: Fleet & Rezepte v2, Phase 2 (Auto-Onboarding) — private_key_pem
  // is always "[hidden]" in data_masked, never the real value.
  credential_type: "login" | "token" | "custom" | "ssh_key";
  data_masked: Record<string, string>;
  url: string | null;
  notes: string | null;
  created_at: string;
  updated_at: string;
}

// ── AI providers (Settings -> AI providers) ─────────────────────────────────

/** One embedding backend from the registry. Only the ACTIVE entry reports a
 *  concrete url/model — for the others it would be a guess about a config
 *  that is not in effect. */
export interface EmbeddingProviderEntry {
  key: string;
  label: string;
  active: boolean;
  url: string | null;
  model: string | null;
}

/** GET /api/v1/ai-providers/settings — effective provider routing. */
export interface AiProviderSettingsResponse {
  values: Record<string, string | null>;
  /** Keys the operator pinned via the settings page (rest = env default). */
  overridden: string[];
  /** What the next insights distillation would actually use — includes the
   *  legacy Redis model field. null = resolved from the box at call time. */
  insights_effective_model: string | null;
  choices: {
    ai_embeddings_provider: string[];
    ai_insights_provider: string[];
  };
  embedding_providers: EmbeddingProviderEntry[];
  state: {
    hf_token_set: boolean;
    ollama_api_key_set: boolean;
    embeddings_api_key_set: boolean;
    embeddings_cloud_api_key_set: boolean;
    /** Ollama Cloud drives insights — without a key those calls get a 401. */
    ollama_key_required: boolean;
    /** The cloud embeddings arm is selected — it needs its own key. */
    embeddings_cloud_key_required: boolean;
  };
}

/** POST /api/v1/ai-providers/huggingface/test-connection — never carries token
 *  material. No token stored is an OK state: MC works anonymously. */
export interface HfConnectionResult {
  token_set: boolean;
  connected: boolean;
  username: string | null;
  error: string | null;
  anonymous_ok: boolean;
}

/** POST /api/v1/ai-providers/embeddings/test-connection — one real embed
 *  through the active provider, reporting the vector dimension it got back. */
export interface EmbeddingsConnectionResult {
  provider: string;
  label: string;
  url: string;
  model: string;
  connected: boolean;
  dimension: number | null;
  expected_dimension: number;
  error: string | null;
}

/** GET /api/v1/channels/settings — effective runtime channel config. */
export interface ChannelSettingsResponse {
  values: Record<string, string | boolean | null>;
  /** Keys the operator pinned via the settings page (rest = env default). */
  overridden: string[];
  state: {
    telegram_command_bot_configured: boolean;
    telegram_reports_configured: boolean;
    telegram_approvals_active: boolean;
    slack_reports_configured: boolean;
  };
}

/** One bot's slice of POST /api/v1/channels/telegram/test-connection. */
export interface TelegramBotStatus {
  token_set: boolean;
  chat_id_set: boolean;
  connected: boolean;
  bot_username: string | null;
  error: string | null;
}

/** Result of the Telegram connection test — never carries token material. */
export interface TelegramConnectionResult {
  command_bot: TelegramBotStatus;
  reports_bot: TelegramBotStatus;
}

/** Result of POST /api/v1/slack/test-connection — never carries token material. */
export interface SlackConnectionResult {
  connected: boolean;
  team: string | null;
  bot_user: string | null;
  bot_token_set: boolean;
  app_token_set: boolean;
  socket_mode_ready: boolean;
  error: string | null;
  /** Separate from `error`: a missing app-level token is its own defect. */
  app_token_error: string | null;
}

export interface ProviderTemplate {
  provider: string;
  key: string;
  label: string;
  description: string;
  placeholder: string;
}

// ── Planner ─────────────────────────────────────────────────────────────────────

export type ProjectType = "feature" | "website" | "content" | "research" | "automation" | "design" | "free";
export type ProjectStatus = "draft" | "planning" | "active" | "paused" | "done" | "archived";

export interface ProjectTypeInfo {
  label: string;
  emoji: string;
  description: string;
}

export interface PlannerMessage {
  id: string;
  project_id: string;
  role: "user" | "assistant" | "system";
  content: string;
  created_at: string;
}

export interface PlannerStartResponse {
  project: Project;
  planning_agent: { id: string; name: string; emoji: string | null } | null;
}

export interface PlannerFinalizeResponse {
  project: Project;
  tasks_created: number;
  tasks: Task[];
}

// ── Cron Scheduler ───────────────────────────────────────────────────────────

export interface ScheduledJob {
  id: string;
  name: string;
  description: string | null;
  enabled: boolean;
  schedule_type: "daily" | "weekdays" | "interval" | "cron" | "weekly_custom";
  schedule_time: string | null;
  schedule_interval_hours: number | null;
  action_type: "chat_send" | "api_call" | "create_task";
  agent_id: string | null;
  agent_name: string | null;
  message: string | null;
  api_endpoint: string | null;
  retry_max: number;
  retry_delay_minutes: number;
  depends_on_job_id: string | null;
  notify_on_failure: boolean;
  task_board_id: string | null;
  task_title: string | null;
  task_priority: string | null;
  task_skip_review: boolean;
  last_run_at: string | null;
  last_run_status: "success" | "failed" | null;
  last_run_error: string | null;
  next_run_at: string | null;
  created_at: string;
  discord_channel_id: string | null;
  discord_channel_name: string | null;
  // New scheduling fields
  schedule_cron?: string | null;
  schedule_weekdays?: number[] | null;  // [0-6], 0=Mon
  start_date?: string | null;  // ISO date
  end_date?: string | null;    // ISO date
  // New action fields
  task_payload?: Record<string, unknown>;  // full task creation payload
  tags?: string[];  // default []
  // New monitoring fields
  snoozed_until?: string | null;  // ISO datetime
  consecutive_failures?: number;  // default 0
}

export interface ScheduledJobCreate {
  name: string;
  description?: string;
  enabled?: boolean;
  schedule_type: "daily" | "weekdays" | "interval" | "cron" | "weekly_custom";
  schedule_time?: string;
  schedule_interval_hours?: number;
  action_type: "chat_send" | "api_call" | "create_task";
  agent_id?: string;
  agent_name?: string;
  message?: string;
  api_endpoint?: string;
  retry_max?: number;
  retry_delay_minutes?: number;
  depends_on_job_id?: string;
  notify_on_failure?: boolean;
  task_board_id?: string;
  task_title?: string;
  task_priority?: string;
  task_skip_review?: boolean;
  discord_channel_id?: string;
  discord_channel_name?: string;
  // New scheduling fields
  schedule_cron?: string | null;
  schedule_weekdays?: number[] | null;
  start_date?: string | null;
  end_date?: string | null;
  // New action fields
  task_payload?: Record<string, unknown>;
  tags?: string[];
  // New monitoring fields
  snoozed_until?: string | null;
  consecutive_failures?: number;
}

export interface ScheduledJobRun {
  id: string;
  job_id: string;
  started_at: string;
  finished_at: string | null;
  status: "success" | "failed" | "skipped" | "running";
  error: string | null;
  detail: Record<string, unknown> | null;
  retry_attempt: number;
  task_id?: string | null;
  task_title?: string | null;
  task_status?: string | null;
}

export interface ScheduleJobStats {
  /** 0-1; null when the window holds no run (nothing to rate). */
  success_rate_7d: number | null;
  success_rate_30d: number | null;
  avg_duration_ms: number;
  p95_duration_ms: number;
  total_runs_30d: number;
  runs_by_day: Array<{ date: string; success: number; failed: number }>;
}

export interface ScheduleHeatmapCell {
  weekday: number;  // 0=Mon
  hour: number;     // 0-23
  count: number;
}

export interface ScheduleUpcomingFiring {
  job_id: string;
  job_name: string;
  fire_at: string;  // ISO datetime
  tags: string[];
}

export interface ScheduleFiringPreview {
  firings: string[];  // list of ISO datetimes
  description: string;  // human-readable e.g. "Mo, Mi, Fr um 09:00"
}

// ── Loops (ADR-051) ──────────────────────────────────────────────────────────
// Outcome-driven task loops: a runner spins up one normal parent task per
// round, then decides continue/pause/escalate/done once the round ends.

export type LoopStatus = "draft" | "running" | "waiting_gate" | "paused" | "done" | "failed";
export type LoopBacklogSource = "markdown" | "project" | "tag" | "open_ended";
export type LoopRoundOutcome = "done" | "failed" | null;

export interface Loop {
  id: string;
  board_id: string;
  project_id: string | null;
  name: string;
  goal: string;
  backlog_source: LoopBacklogSource;
  backlog_md: string | null;
  backlog_tag: string | null;
  round_brief: string | null;
  human_every_n_rounds: number;
  pause_on_failed_rounds: number;
  escalate_on: string | null;
  max_rounds: number | null;
  budget_usd?: number | null;
  budget_tokens?: number | null;
  max_duration_minutes: number | null;
  stop_on_backlog_empty: boolean;
  telegram_reports: boolean;
  status: LoopStatus;
  rounds_completed: number;
  consecutive_failed_rounds: number;
  current_round_no: number | null;
  current_task_id: string | null;
  last_error: string | null;
  started_at: string | null;
  finished_at: string | null;
  created_at: string;
  updated_at: string;
}

export interface LoopRound {
  id: string;
  round_no: number;
  task_id: string;
  outcome: LoopRoundOutcome;
  report: string | null;
  started_at: string;
  finished_at: string | null;
}

export interface LoopDetail extends Loop {
  rounds: LoopRound[];
}

export interface LoopCreate {
  board_id: string;
  name: string;
  goal: string;
  project_id?: string;
  backlog_source?: LoopBacklogSource;
  backlog_md?: string;
  backlog_tag?: string;
  round_brief?: string;
  human_every_n_rounds?: number;
  pause_on_failed_rounds?: number;
  max_rounds?: number;
  budget_usd?: number | null;
  budget_tokens?: number | null;
  max_duration_minutes?: number;
  stop_on_backlog_empty?: boolean;
  telegram_reports?: boolean;
}

export type LoopUpdate = Partial<Omit<LoopCreate, "board_id">>;

// ── Skill lab (frozen, see docs/produkt/landkarte.yaml F-skill-lab) ─────────────

export interface SkillCandidate {
  id: string;
  board_id: string | null;
  project_id: string | null;
  playbook_id: string | null;
  automation_id: string | null;
  candidate_type: "new_skill" | "patch" | "playbook_improvement";
  title: string;
  summary: string | null;
  target_skill_key: string | null;
  status: "open" | "approved" | "rejected" | "applied";
  evidence: Record<string, unknown> | null;
  source_run_ids: string[];
  draft_skill_content: string | null;
  proposed_by: string;
  reviewed_by: string | null;
  reviewed_at: string | null;
  created_at: string;
  updated_at: string;
}

// ── Task Transcript ──────────────────────────────────────────────────────────

export interface TaskTranscriptResponse {
  transcript_mode: "direct" | "reconstructed" | "unavailable" | "taskcomment";
  session_role: "work" | "review" | null;
  session_key: string | null;
  messages: TranscriptMessage[];
}

export interface TaskSessionInfo {
  task_id: string;
  title: string;
  status: TaskStatus;
  session_key: string | null;
  has_active_session: boolean;
  dispatched_at: string | null;
  completed_at: string | null;
}

// ── Task Hierarchy (Theme 1: Wave 2) ────────────────────────────────────────

export interface TaskSummary {
  id: string;
  title: string;
  status: TaskStatus;
  priority: Priority;
}

export interface TaskHierarchy {
  parent: TaskSummary | null;
  children: TaskSummary[];
  report_back: {
    required: boolean;
    channel: string | null;
    status: string | null;
    requirements: string | null;
  } | null;
  has_credentials: boolean;
  requester: {
    channel: string;
    id: string | null;
  } | null;
}

// ── Autonomy (Theme 3: Wave 2) ──────────────────────────────────────────────

export interface AutonomyConfig {
  levels: Record<string, AutonomyLevel>;
  defaults: Record<string, AutonomyLevel>;
}

// ── Usage Tracking V1 (Theme 4: Wave 2) ─────────────────────────────────────
// Honest V1: snapshot only, no token counting.

export interface AgentUsageSnapshot {
  agent_id: string;
  name: string;
  emoji: string | null;
  model: string | null;
  status: AgentStatus;
  run_state: string;
  /** null = unknown (agent has reported no context value for >= 3 heartbeats) */
  context_tokens: number | null;
  context_max: number;
  context_pct: number;
  tasks_completed: number;
  total_compactions: number;
  last_seen_at: string | null;
}

export interface UsageAnalytics {
  agents: AgentUsageSnapshot[];
  models: Record<string, number>;  // model_id -> agent_count
  total_agents: number;
  total_tasks_completed: number;
}

// ── Cost Tracking ─────────────────────────────────────────────────────────────

export interface CostAgentSummary {
  agent_id: string;
  agent_name: string;
  tokens_in: number;
  tokens_out: number;
  cost_usd: number;
  event_count: number;
}

export interface CostSessionSummary {
  agent_id: string;
  agent_name: string;
  session_key: string;
  tokens_in: number;
  tokens_out: number;
  cost_usd: number;
  event_count: number;
  last_event_at: string | null;
}

export interface CostOverview {
  period_days: number;
  total_tokens_in: number;
  total_tokens_out: number;
  total_cost_usd: number;
  agents: CostAgentSummary[];
  sessions?: CostSessionSummary[];
}

// ── Model Prices (Settings → Kosten) ─────────────────────────────────────────

export interface ModelPrice {
  id: string;
  model_pattern: string;
  input_per_mtok: number;
  output_per_mtok: number;
  cache_read_per_mtok: number;
  cache_write_per_mtok: number;
  currency: string;
  valid_from: string; // ISO string
  priority: number;
  note: string | null;
}

export interface ModelPriceCreate {
  model_pattern: string;
  input_per_mtok: number;
  output_per_mtok: number;
  cache_read_per_mtok: number;
  cache_write_per_mtok: number;
  currency?: string;
  valid_from: string;
  priority: number;
  note?: string | null;
}

export interface ModelPriceUpdate {
  model_pattern?: string;
  input_per_mtok?: number;
  output_per_mtok?: number;
  cache_read_per_mtok?: number;
  cache_write_per_mtok?: number;
  currency?: string;
  valid_from?: string;
  priority?: number;
  note?: string | null;
}

export interface UnmatchedModel {
  model: string;
  event_count: number;
  total_input_tokens: number;
  total_output_tokens: number;
}

// ── Cost Aggregation (Insights → Kosten-Tab) ──────────────────────────────────

export interface CostByModel {
  model: string;
  harness_list: string[];
  event_count: number;
  input_tokens: number;
  output_tokens: number;
  cache_read_tokens: number;
  cache_write_tokens: number;
  cost_usd: number;
}

export interface CostTimeseries {
  date: string; // "YYYY-MM-DD"
  tokens_in: number;
  tokens_out: number;
  cost_usd: number;
}

export interface CostByTask {
  task_id: string;
  task_title: string;
  event_count: number;
  input_tokens: number;
  output_tokens: number;
  cost_usd: number;
}

// ── Runtimes ──────────────────────────────────────────────────────────────────

export type RuntimeState =
  | "stopped"
  | "starting"
  | "warming"
  | "ready"
  | "failed"
  | "unknown";

export type RuntimeType =
  | "vllm_docker"
  | "llamacpp_docker"
  /** Host process behind an OpenAI /v1 port, managed over SSH (PR 6). */
  | "ssh_process"
  | "lmstudio"
  | "unsloth"
  | "flask_wol"
  | "openai_compatible"
  | "cloud"
  | "hermes"
  /** Harness-shaped runtime types that exist in the fleet but were never added
   *  to this union — `omp` (headless omp against an OpenAI-compatible endpoint,
   *  in _PROBEABLE_RUNTIME_TYPES since ADR-056), plus the two managed-CLI rows.
   *  Their absence made every runtime row of these types silently `never`-ish
   *  at the type level while rendering fine at runtime. */
  | "omp"
  | "grok"
  | "kimi"
  /** Jarvis Voice's two hosted-API arms (ADR-074, PR #339, unmerged as of
   *  PR 6 "Schliff" — added here only so `CLOUD_TYPES` can route them
   *  correctly once the backend/PR #339 lands; no other code path assumes
   *  a runtime actually carries this value yet). */
  | "voice_openai"
  | "voice_xai";

export interface Runtime {
  // On the GET /runtimes (legacy JSON) response `id` is the slug.
  // On the GET /runtimes/db (DB-backed) response `id` is a UUID.
  id: string;
  slug?: string;
  display_name: string;
  runtime_type: RuntimeType;
  /** Phase 24 (Hermes): runtime cannot be re-bound to other agents
   *  and other agents cannot switch into it. Backend enforces; frontend
   *  uses this purely as a UX hint (disabled state + lock icon). */
  single_instance?: boolean;
  /** "Needs the whole box" — before starting, every other exclusive
   *  runtime on the same host is stopped. NOT the same as single_instance
   *  (which limits agent bindings, not memory). */
  exclusive_memory?: boolean;
  /** Slot runtime (ADR-078): the fixed "box URL" row of a head box that the
   *  agents attach to. It is never started, stopped or switched —
   *  it only shows what is currently answering on the box. `display_name` comes
   *  READY-MADE from the server ("BOX-A :8000 (current: <model>)") and is updated on every
   *  model change; never assemble it client-side.
   *  It keeps its `host` (head box) — the grouping depends on it. */
  is_slot?: boolean;
  /** Runtime display of the stage (W3): since when the watchdog has seen this row
   *  continuously reachable (ISO string), or null while it is
   *  unreachable / no successful probe has come in since the last outage.
   *  Never derive it client-side from other fields — the server
   *  sets/clears it on every probe change and on a confirmed
   *  recipe start. */
  serving_since?: string | null;
  /** ssh_process: process name for pgrep/pkill — the counterpart to container_name. */
  process_name?: string | null;
  stop_command?: string | null;
  provider: string;
  /** Vendor group for the UI ("Anthropic Pro/Max", "Ollama Cloud", …),
   *  derived server-side from the endpoint — same rule as the list order and
   *  the model catalog. null = no recognised vendor (local vLLM, LM Studio,
   *  unsloth). Never re-derive this client-side. */
  provider_label?: string | null;
  /** Server-derived (routers/runtimes.py::_agent_key_fit): does this runtime
   *  use a per-agent API key at all? False = it signs in on its own
   *  (anthropic OAuth, grok/kimi CLI logins). Optional like other enriched
   *  fields — absent means "unknown", never re-derive it client-side. */
  agent_key_used?: boolean;
  /** `secrets.provider` whose keys fit this runtime, null when no provider
   *  key applies (e.g. a local box). */
  agent_key_provider?: string | null;
  endpoint: string;
  healthcheck_path: string;
  container_name: string | null;
  lms_identifier?: string;
  model_identifier?: string | null;
  /** Version numbers in `display_name` that `model_identifier` does not back,
   *  computed server-side (runtime_naming.display_name_drift). Empty = the name
   *  is honest. `display_name` is the box/purpose name; the live model is
   *  `model_identifier`, so a name that claims a version can go stale on the
   *  next engine switch — this is how the UI says so. Never re-derive
   *  client-side. */
  display_name_drift?: string[];
  role_tags: string[];
  supports_tools: boolean;
  supports_reasoning: boolean;
  supports_streaming: boolean;
  /** Vision capability (W3, 06.09.2026): can the served engine read images?
   *  Carried on omp via OMP_MODEL_INPUT (models.yml `input:` +
   *  `modelRoles.vision` / `images.blockImages`). Optional like
   *  `serving_since` — existing test fixtures/fetches without the field
   *  stay valid; consumers read `?? false`. */
  supports_vision?: boolean;
  preferred_context_len: number;
  max_context_len: number;
  gpu_profile: string;
  memory_notes: string;
  startup_notes: string;
  ui_order: number;
  enabled: boolean;
  // Power-managed runtime (flask_wol): box sleeps when idle, woken via WoL.
  control_url?: string | null;      // Flask :5555 control plane (e.g. http://192.0.2.20:5555)
  wol_mac_address?: string | null;  // target MAC for the Wake-on-LAN magic packet
  power_managed?: boolean;          // true → runtime sleeps when idle, gets a "Wecken" action
  // State (enriched by the API) — optional on DB responses.
  state?: RuntimeState;
  http_reachable?: boolean;
  container_status?: string | null;
  // Host Registry (ADR-048): resolved host binding via runtime.host_id.
  // null/absent = no host bound (legacy string fallback or settings fallback).
  host?: HostRef | null;
  // Harness/Provider-Decoupling (ADR-056): API key the runtime authenticates
  // with, stored as a `secrets` row reference (never the raw value).
  api_key_secret_id?: string | null;
  // Engine Control v0 (ADR-057): autostart flag file toggled over SSH on the
  // bound host. autostart_supported opts the runtime into the /runtimes
  // toggle; autostart_flag_path is the file a systemd unit checks on boot.
  autostart_supported?: boolean;
  autostart_flag_path?: string | null;
  /** Verbund-UI Phase 0 (30.08.2026): server-derived, never re-compute
   *  client-side (backend/app/routers/runtimes.py::_runtime_locality — a
   *  real registry host binding always wins, then a small set of always-
   *  remote runtime_types). "local" = physically reachable from SOME host
   *  in the fleet; a host-inplace agent can only ever run a "local" one. */
  locality?: "local" | "cloud";
  /** Verbund-UI Phase 1b (30.08.2026) — additional hosts this runtime spans
   *  (a multi-node verbund's workers), [] for every solo runtime. The
   *  runtime's OWN host binding (the head) stays in `host` above, never
   *  duplicated in here. */
  member_hosts?: RuntimeMemberHost[];
  /** Verbund-UI Phase 1b (30.08.2026) — declarative target topology, e.g.
   *  {nodes: 2, tp_total: 2, roles: ["head","worker"]}. null for every solo
   *  runtime and for every runtime today (nothing writes it yet — field +
   *  pass-through only, no logic reads it in this phase besides T1's
   *  read-only "N nodes" hint in the recipe picker). */
  topology?: RuntimeTopology | null;
}

export interface RuntimeMemberHost {
  host_id: string;
  slug: string;
  display_name: string;
  role: "head" | "worker";
  node_rank: number;
}

export interface RuntimeTopology {
  nodes: number;
  tp_total?: number;
  roles?: string[];
}

// Engine Control v0 (ADR-057) — GET/POST .../db/{slug}/autostart response.
// enabled: null = host unreachable, autostart state unknown.
export interface RuntimeAutostartStatus {
  slug: string;
  flag_path: string | null;
  enabled: boolean | null;
  reachable: boolean;
}

export interface RuntimeAgentRef {
  id: string;
  name: string;
  agent_runtime: string;
  pending_runtime_sync?: boolean;
}

export interface RuntimeAgentsResponse {
  runtime_slug: string;
  count: number;
  agents: RuntimeAgentRef[];
}

// CLI-Tool-Updates (Task 7) — /api/v1/cli-tools cockpit.
export type CliUpdatePhase = "manifest" | "build" | "recreate" | "done" | "failed";

export interface CliToolAgentRef {
  id: string;
  name: string;
  busy: boolean;
}

export interface CliToolStatus {
  tool: string; // "openclaude" | "claude" | "omp" | "kimi" | "grok"
  // null for host tools (grok) — they have no Docker image.
  image: string | null;
  // true = host CLI (brew on the Mac) instead of a Docker image; the update run has
  // no recreate phase.
  host?: boolean;
  installed: string | null;
  target: string | null;
  latest: string | null;
  update_available: boolean;
  checked_at: string | null;
  agents_affected: CliToolAgentRef[];
  // Current update phase for this tool if one is in flight, else null.
  build_state: CliUpdatePhase | null;
}

export interface CliToolsResponse {
  tools: CliToolStatus[];
}

export interface CliUpdateProgress {
  phase: CliUpdatePhase | "idle";
  tool?: string;
  from_version?: string | null;
  to_version?: string | null;
  log_tail?: string | null;
  error?: string | null;
  updated_at?: string;
}

// ── Modell-Katalog (/api/v1/models/catalog) ─────────────────────────────────
// The catalog answers ONLY "which models does the provider offer" — never
// "which model is running". The running truth stays runtime.model_identifier.
// A catalog entry becomes a runtime row via bind(); only then does it show up
// in the existing RuntimeSwitchModal.

/**
 * Probe-Ergebnis pro Anbieter.
 *  - ok                  live query succeeded
 *  - credential_missing  backend cannot reach the credentials
 *                        (e.g. auth.json not mounted into the container)
 *  - unreachable         Endpoint does not answer (typical: local runtime off)
 *  - manifest_fallback   Live query failed → known list from the manifest
 *  - cli_config          Live query failed, but the list comes from the
 *                        CLI's own config on disk (kimi: config.toml) —
 *                        so neither "live confirmed" nor "our hand manifest".
 *  - asleep              The runtime watchdog has seen the box for ≥ 3 probes
 *                        dark (asleep/off) — not queried, not
 *                        cached; "re-query" queries anyway.
 */
export type ModelCatalogStatus =
  | "ok"
  | "credential_missing"
  | "unreachable"
  | "manifest_fallback"
  | "cli_config"
  | "asleep"
  /** The box answers its own check, its model port is dark (round-4). */
  | "no_model";

export interface ModelCatalogModel {
  id: string;
  display_name?: string | null;
  bound: boolean;
  /** Context window in tokens, when the source knows it. */
  context_window?: number | null;
  /**
   * Model exists only in the CLI itself; the provider's HTTP endpoint rejects
   * it. Shown, but not bindable (backend answers 422).
   */
  cli_only?: boolean;
  /** Why the model is classified this way — tooltip text from the manifest. */
  note?: string | null;
}

export interface ModelCatalogProvider {
  key: string; // "anthropic" | "grok" | "kimi" | "openai:qwen-general" | …
  protocol: string; // "anthropic" | "grok" | "kimi" | "openai"
  display_name: string;
  /** The provider name the backend sends (`label`) — "Anthropic", or the
   *  runtime's own display name for a local endpoint. */
  label?: string;
  endpoint: string | null;
  status: ModelCatalogStatus;
  /** Warum die Live-Probe scheiterte — orthogonal zu `status`. */
  reason: string | null;
  cached_at: string | null; // ISO
  models: ModelCatalogModel[];
  /** Anzahl Modelle mit bound=false. */
  new_count: number;
}

export interface ModelCatalogResponse {
  providers: ModelCatalogProvider[];
}

export interface ModelCatalogBindResult {
  created: boolean;
  slug?: string | null;
  runtime_id?: string | null;
  message?: string | null;
}

// ── Local model registry (/api/v1/local-registry) ──────────────────────────
// Sibling of the provider catalog, but for own hardware: curated recipes
// that run on Spark/GB10 & co. Same contract as there — the entry only says
// that the recipe EXISTS. `running` is a server-side derived
// hint from the runtime rows, never a stored state.
export interface LocalRecipe {
  slug: string;
  display_name: string;
  description: string | null;
  /** e.g. "vllm_docker" | "llamacpp_docker" | "ssh_process" — the engine
   *  is just a label; the stored start command is always what gets started. */
  engine: string;
  model_identifier: string;
  quant: string | null;
  est_weights_gb: number | null;
  /** Mindest-VRAM laut Rezept. null = die Quelle sagt nichts dazu. */
  min_vram_gb: number | null;
  context_len: number | null;
  /** "arm64" | "x86_64" | "any" */
  arch: string;
  gb10_validated: boolean;
  /** Recipe name in the source registry (historical). No separate start path
   *  any more — starting goes through the start command, see HostRecipe. */
  recipe_ref: string | null;
  launch_template: string | null;
  /** ssh_process only: command that brings the engine onto the box (one-click). */
  install_template: string | null;
  stop_template: string | null;
  process_name: string | null;
  /** Urheber des Modells/der Engine — die Karte zeigt „von {author}". */
  author: string | null;
  author_url: string | null;
  source_registry: string;
  source_url: string | null;
  /**
   * Engine tuning as data. The compose recipes render these values into the
   * `environment:` block of their compose.override.yaml — so the
   * tuning survives a re-deploy instead of being a hand-written file on
   * the box. null = no tuning.
   */
  env: Record<string, string> | null;
  /** Number of boxes (recipe switcher). `nodes >= 2` = two-box recipe: it
   *  installs and starts via the head and fetches the second box itself. */
  topology?: { nodes: number };
  /** Default port of the recipe (null = the recipe says nothing). */
  port?: number | null;
  /** Two-box recipes: can MC write the addresses into the recipe's .env? */
  env_ready?: boolean;
  /** false = MC does not drop the page cache when starting this recipe. */
  drop_page_cache?: boolean;
  tags: string[];
  notes: string | null;
  /** Short text per UI language ({ en, de }), one to two sentences — only for
   *  bundled recipes, straight from the catalog. Missing on older MCs. */
  summary?: Record<string, string> | null;
  enabled: boolean;
  first_seen_at: string | null; // ISO
  updated_at: string | null; // ISO
  running: boolean;
}

export interface LocalRegistryResponse {
  recipes: LocalRecipe[];
  total: number;
  /** Configured source URLs (empty = only the bundled seed). */
  sources: string[];
}

export interface LocalRegistryRefreshResult {
  /** Quellen, die eine brauchbare Antwort lieferten. */
  fetched: number;
  added: number;
  updated: number;
  /** Sources that were not usable at all — `reasons` says which and why. */
  failed: number;
  reasons: string[];
  notified: string[];
}

// Phase 15 T2.1 — return shape of switch_agent_runtime() service. Used by
// both POST /agents/{id}/preview-runtime-switch (dry_run=true) and the
// `_switch` summary attached to PATCH /agents/{id} when runtime_id changes.
export interface RuntimeSwitchSummary {
  id: string;
  slug: string;
  display_name: string;
  runtime_type: string;
  model_identifier: string | null;
  /** Phase 24 (Hermes): mirror of Runtime.single_instance for switch preview. */
  single_instance?: boolean;
}

export interface RuntimeSwitchPreview {
  old_runtime: RuntimeSwitchSummary | null;
  new_runtime: RuntimeSwitchSummary;
  image_switched: boolean;
  duration_ms: number;
  warnings: string[];
  dry_run: boolean;
  health: { healthy?: boolean; reason?: string } | null;
  /** Task #26 — the switch auto-triggers the matching agent restart. True
   *  when that restart was deliberately NOT run (busy agent, or the caller
   *  passed `restart_after_switch: false`) even though the switch itself
   *  succeeded — the DB/config binding changed, the running process/
   *  container has not (yet). */
  restart_skipped?: boolean;
  restart_skip_reason?: string | null;
  /** Distinct from restart_skipped: the restart was attempted and errored.
   *  The switch is still committed — only the restart needs a retry. */
  restart_failed?: boolean;
}

export interface RuntimeLiveStatus {
  reachable: boolean;
  served_model: string | null;
  /** The served model's own context window (`max_model_len` from the same
   *  /v1/models entry), or null when the endpoint does not report one — never
   *  "no window". Lets the cockpit show what the engine serves before the
   *  two-probe confirmation has written it to the runtime row. */
  served_context_len?: number | null;
  latency_ms: number | null;
  last_probe_at: string;
  consecutive_failures: number;
  drift: boolean;
  /** The served context window differs from `runtime.max_context_len` — the
   *  stale-window half of the same problem `drift` describes for the model id.
   *  It matters because that column is rendered into the agents' env. */
  context_drift?: boolean;
  /** "switching" = planned downtime (recipe switch / start / cold load), not an outage. */
  status?: string;
  phase?: "evicting" | "launching" | "loading" | string | null;
  switch_source?: string | null;
  /** Runtime display of the stage (W3): see Runtime.serving_since — mirrored here from
   *  the DB row into every live-status entry so the card has it
   *  without a second request. */
  serving_since?: string | null;
  /** ADR-096 §11 engine death — in the watcher's EXISTING fields: `status`
   *  is "failed" and `reason` carries the German sentence (as the crash-loop
   *  stop writes it), plus the fields below. Present while the row is down
   *  after a death; the first answering probe, a start or a stop clears it. */
  reason?: string | null;
  reason_en?: string | null;
  reason_code?: RuntimeDeathReason | string | null;
  /** Box the engine died on (display name). */
  box?: string | null;
  /** When it died: Docker's own finish time when known, else detection time. */
  at?: string | null;
  exit_code?: number | null;
  /** Last error/marker line of the current boot (tooltip on the card). */
  log_line?: string | null;
  /** Whether the box autostart may try a restart (hosts.autostart_enabled). */
  autostart?: boolean | null;
  /** Tasks in progress that got a system comment with the reason (work stays). */
  tasks_commented?: number | null;
  /** The model the port answered with last (carried through an outage). */
  last_served_model?: string | null;
}

/** ADR-096 §11.3 reason codes. */
export type RuntimeDeathReason =
  | "guard"
  | "oom"
  | "kernel_oom"
  | "exit"
  | "member_down"
  | "crash_loop"
  | "unknown";

export interface RuntimesLiveResponse {
  live: Record<string, RuntimeLiveStatus>;
  watcher_enabled: boolean;
  interval: number;
}

export interface ProbeEndpointResult {
  reachable: boolean;
  models: string[];
  detected_type: "lmstudio" | "vllm_docker" | "openai_compatible" | null;
  suggested_model: string | null;
  error: string | null;
}

export interface RuntimeSwitchProgress {
  // Task #26 — "restart_skipped" (deliberately withheld, busy agent or
  // restart_after_switch=false) and "restart_failed" (attempted, errored;
  // switch itself stays committed) are new terminal states alongside "done".
  step:
    | "rendering"
    | "restarting"
    | "waiting_healthy"
    | "done"
    | "rolled_back"
    | "restart_skipped"
    | "restart_failed"
    | null;
  error?: string | null;
  ts?: number;
}

export interface RuntimeCreate {
  slug: string;
  display_name: string;
  runtime_type: RuntimeType;
  endpoint: string;
  healthcheck_path?: string;
  model_identifier?: string;
  container_name?: string;
  lms_identifier?: string;
  lms_cli_path?: string;
  /** DEPRECATED legacy host string — bind via host_id (Host Registry, ADR-048). */
  host?: string;
  /** Host Registry binding: host UUID; explicit null = unbind (PATCH /runtimes/db/{slug}). */
  host_id?: string | null;
  role_tags?: string[];
  supports_tools?: boolean;
  supports_reasoning?: boolean;
  supports_streaming?: boolean;
  supports_vision?: boolean;
  preferred_context_len?: number;
  max_context_len?: number;
  gpu_profile?: string;
  memory_notes?: string;
  startup_notes?: string;
  ui_order?: number;
  enabled?: boolean;
  /** Harness/Provider-Decoupling (ADR-056): bind an existing `secrets` row as this runtime's API key. */
  api_key_secret_id?: string | null;
  /** Engine Control v0 (ADR-057): opt this runtime into the autostart toggle. */
  autostart_supported?: boolean;
  /** ADR-057: absolute path on the bound host checked by its autostart systemd unit. */
  autostart_flag_path?: string | null;
}

export interface RuntimesResponse {
  runtimes: Runtime[];
}

export interface RuntimeActionResult {
  ok: boolean;
  message: string;
  // Stop ↔ Autostart coupling (Buehne v2 §5/§7 PR 2) — only present on the
  // stop response. true when a host's autostart_enabled was switched off as
  // a side effect of this stop (it was on before).
  autostart_disabled?: boolean;
  host_slug?: string | null;
}

/** 409 response body of the dispatch gate on stop (spec §5): an agent bound to this
 *  runtime is currently working. Shape verified against the PR-2
 *  review run-up (06.09.2026): `detail: {code:"agent_busy", agents:[...]}`. */
export interface RuntimeStopConflictAgent {
  name: string;
  slug: string;
  task_id: string;
}

export interface RuntimeStopConflict {
  code: "agent_busy" | string;
  agents: RuntimeStopConflictAgent[];
}

// ── Rezept-Umschalter (GET /hosts/{host_id}/recipes) ────────────────────────
// Contract of 02.09.2026 (docs/plans/2026-09-02-rezept-umschalter-vertrag.md).
// The backend delivers EVERY statement ready-made — running, startable, fit, reason.
// The frontend recomputes nothing: it only displays and calls start.
// Why: a recipe is engine · start command · port · number of boxes. Whether it can
// run on this box right now (port free? second box free? command present?)
// only the server knows — any client-side derivation would be a guess.
export interface HostRecipeCandidateWorker {
  host_id: string;
  slug: string;
  role: "worker" | "head" | null;
}

export interface HostRecipe {
  slug: string;
  display_name: string;
  engine: string;
  /** nodes=1: this box only · nodes=2: cluster of two boxes. */
  topology: { nodes: 1 | 2 };
  port: number | null;
  /** Is there already an instance of this recipe with this box as head? */
  instance_runtime_id: string | null;
  /** Instanz gesund (Health am Kopf) — nie geraten. */
  running: boolean;
  /** Start command present AND fit != "none". */
  startable: boolean;
  fit: "solo" | "duo" | "none";
  /** Full sentence in plain language when not startable — otherwise null. */
  reason: string | null;
  /** Boxes (slugs) currently occupied by this recipe. */
  busy_hosts: string[];
  /** Free boxes for a two-box start — phase 3 uses them. */
  candidate_workers: HostRecipeCandidateWorker[];
  /**
   * P3: Does the recipe have an environment mapping (env_file + env_map) so MC
   * can write the .env on the head? Only filled for two-box recipes;
   * false = not startable, the backend gives the reason in `reason`.
   * Optional as long as older backends do not send the field.
   */
  env_ready?: boolean;
  /**
   * P4 "preflight": does the recipe fit the target boxes? The backend reads the
   * numbers from the node-agent telemetry and computes the result — the UI
   * only displays it. Hard violations (box smaller than the recipe) go like everything
   * else through `startable:false` + `reason`; `warnings` are sentences that
   * block nothing. Optional as long as older backends do not send the field.
   */
  capacity?: HostRecipeCapacity;
}

export interface HostRecipeCapacity {
  /** false = harter Verstoss; der Satz dazu steht in `reason`. */
  ok: boolean;
  /** Full sentences in plain language — a hint, not a lock. */
  warnings: string[];
  /** The numbers read per target box (head first); null = not reported. */
  boxes: {
    slug: string;
    mem_total_gb: number | null;
    mem_available_gb: number | null;
    disk_free_gb: number | null;
  }[];
}

/** Response of POST /hosts/{host_id}/recipes/{slug}/start. The contract only
 *  fixes the success case + 409/422; `message` is optional because the
 *  switcher after the click takes only the recipe list as truth anyway. */
export interface HostRecipeStartResult {
  ok?: boolean;
  message?: string | null;
  runtime_id?: string | null;
  runtime_slug?: string | null;
  created?: boolean;
  /** P3, two-box start only: the box that was started along as worker. */
  worker_host_id?: string | null;
  worker_slug?: string | null;
  /** Keys that MC wrote into the recipe .env on the head. */
  env_written?: string[] | null;
  /** The recipe was already running — nothing was touched (no displacement,
   *  no memory prep, no .env). */
  already_running?: boolean;
  /** The instance was paused (`enabled = false`) and this start, asked with
   *  `resume_paused`, switched it back on — instead of creating a second row. */
  resumed?: boolean;
}

// ── Autostart je Box (Rezept-Umschalter P3) ──────────────────────────────────

/** This box is the worker of an instance — the head decides the autostart. */
export interface HostAutostartViaHead {
  host_id: string;
  slug: string;
}

/**
 * GET/PUT /api/v1/hosts/{host_id}/autostart — the operator's on/off switch per box.
 * `enabled` is the switch, `recipe_slug` the recipe last started via the switcher
 * (which MC brings back up after an outage/restart).
 */
export interface HostAutostartStatus {
  host_id: string;
  enabled: boolean;
  recipe_slug: string | null;
  recipe_display_name: string | null;
  role: HostRole | null;
  via_head: HostAutostartViaHead | null;
  last_attempt_at: string | null; // ISO
  /** One sentence, e.g. "Started 04.09. 18:02" (German UI text) — never a code. */
  last_result: string | null;
}

// Harness/Provider-Decoupling (ADR-056) — compat matrix for the harness
// selector in RuntimeSwitchModal.
export interface CompatMatrixHarness {
  key: Harness;
  label: string;
}

export interface CompatMatrixRuntime {
  slug: string;
  display_name: string;
  // Wire protocol from backend harness_compat.runtime_protocol(). Widened from
  // the old "openai" | "anthropic" literal union: protocol-fixed host harnesses
  // add their own values ("grok", "kimi", …), and a new one must not require a
  // frontend type edit to be comparable.
  protocol: string | null;
  compatible_harnesses: Harness[];
  reasons: Record<string, string>;
  /** Verbund-UI Phase 0 (30.08.2026) — see Runtime.locality. */
  locality?: "local" | "cloud";
}

// One entry of the HostHarnessAdapter registry
// (backend/app/services/host_harness_adapter.py::host_harness_catalog).
// The wizard renders its host-harness picker from THIS, never from a local
// list — the local list omitted "claude" and assumed every host harness is a
// singleton bridge, which would have blocked a second claude host agent.
export interface CompatMatrixHostHarness {
  key: Harness | HostHarness;
  label: string;
  protocol: string;
  // True → at most one agent may hold this harness, and its slug must equal
  // `singleton_slug` (hermes/grok/kimi hardcode config dir + plist to one
  // slug). False → arbitrarily many agents may use it (claude).
  singleton: boolean;
  singleton_slug: string | null;
  supports_bootstrap: boolean;
}

export interface CompatMatrix {
  harnesses: CompatMatrixHarness[];
  host_harnesses: CompatMatrixHostHarness[];
  runtimes: CompatMatrixRuntime[];
}

// ── Runtime Schedules ─────────────────────────────────────────────────────────────

export interface RuntimeScheduleRun {
  executed_at: string;
  success: boolean;
  message: string | null;
}

export interface RuntimeSchedule {
  id: string;
  runtime_id: string;
  name: string;
  action: "start" | "stop" | "kv_reset";
  time_of_day: string;
  days: "daily" | "weekdays" | "weekends";
  unload_first: boolean;
  enabled: boolean;
  created_at: string;
  last_run: RuntimeScheduleRun | null;
}

export interface RuntimeScheduleCreate {
  name: string;
  action: "start" | "stop" | "kv_reset";
  time_of_day: string;
  days: "daily" | "weekdays" | "weekends";
  unload_first?: boolean;
  enabled?: boolean;
}

export interface LMStudioModel {
  id: string;
  display_name: string;
  size_gb: number;
  is_loaded: boolean;
  is_embedding: boolean;
}

export interface LMStudioModelsResponse {
  models: LMStudioModel[];
  reachable: boolean;
}

export interface VllmContainer {
  container_name: string;
  image: string;
  endpoint: string;
  state: string;
  is_registered: boolean;
  registered_id: string | null;
}

export interface VllmDiscoverResponse {
  containers: VllmContainer[];
}

export interface LMSCatalogModel {
  model_id: string;
  name: string;
  params?: string;
  size_gb: number;
  quantization: string;
  architecture: string;
  hf_repo: string;
}

export interface HFRepoInfo {
  name: string;
  error?: string;
  files: { filename: string; size_gb: number; size_mb: number }[];
}

export interface LMSActiveDownload {
  id: string;
  name: string;
  type: "lmstudio" | "huggingface";
  repo?: string;
  progress_pct: number | null;
  progress_text: string;
}

export interface SparkMetrics {
  reachable: boolean;
  gpu_util_pct: number | null;
  vram_used_mb: number | null;
  vram_total_mb: number | null;
  gpu_temp_c: number | null;
  ram_used_mb: number | null;
  ram_total_mb: number | null;
}

// ── Repos (Repo Registry, ADR-050) ───────────────────────────────────────────

export type RepoVisibility = "private" | "public";
export type RepoSource = "mc" | "imported";

export interface RepoLinkedProject {
  id: string;
  name: string;
  status: ProjectStatus;
  board_id: string;
}

export interface Repo {
  id: string;
  full_name: string;
  url: string;
  default_branch: string;
  description: string | null;
  rules_md: string | null;
  visibility: RepoVisibility;
  is_active: boolean;
  source: RepoSource;
  last_synced_at: string | null;
  created_at: string;
  updated_at: string;
  linked_projects: RepoLinkedProject[];
}

/** GitHub repos of the configured owner that are not yet registered in MC. */
export interface RepoImportCandidate {
  full_name: string;
  url: string;
  description: string | null;
  visibility: RepoVisibility;
  default_branch: string;
  is_archived: boolean;
  pushed_at: string | null;
}

export interface RepoUpdate {
  description?: string | null;
  rules_md?: string | null;
  default_branch?: string | null;
  is_active?: boolean;
}

// ── GitHub connection (ADR-055) ──────────────────────────────────────────────

export type GithubConfigSource = "vault" | "env" | null;

/** GET /api/v1/repos/github-status. Without ?probe=true, connected/login/…
 * are always null (fast config-only view); with probe, a live `gh api` check
 * runs (up to ~15s) and fills them in (or sets connected=false + error). */
export interface GithubStatus {
  owner: string | null;
  owner_source: GithubConfigSource;
  token_set: boolean;
  token_source: GithubConfigSource;
  configured: boolean;
  connected: boolean | null;
  login: string | null;
  owner_type: string | null;
  rate_limit_remaining: number | null;
  rate_limit_total: number | null;
  error: string | null;
}

/** Config-only slice returned by PUT /api/v1/repos/github-config. */
export type GithubConfigStatus = Pick<
  GithubStatus,
  "owner" | "owner_source" | "token_set" | "token_source" | "configured"
>;

/** null/omitted = leave unchanged; "" = clear (falls back to .env). */
export interface GithubConfigUpdate {
  owner?: string | null;
  token?: string | null;
}

// ── Hosts (Host Registry, ADR-048) ───────────────────────────────────────────

export type HostKind = "ssh" | "flask_wol" | "local" | "agent";

/**
 * Device role (recipe switcher P2): only a default for the
 * two-box case (which box is head by default in the duo). One-box recipes
 * ignore it; null = not set.
 */
export type HostRole = "head" | "worker";

export interface Host {
  id: string;
  slug: string;
  display_name: string;
  kind: HostKind;
  /** P2 — siehe HostRole. Vertrag: Out/Create/Update, nullable. */
  role: HostRole | null;
  /** P2 — Address under which the boxes reach EACH OTHER (with a
   *  direct connection the cable network, not the LAN). Backend default = ssh_host. */
  fabric_ip: string | null;
  ssh_host: string | null;
  ssh_user: string | null;
  ssh_key_path: string | null;
  // Vault-backed SSH key (Fleet & Rezepte v2, Phase 2 — Auto-Onboarding).
  // Only a Credential id reference; the key material itself never reaches
  // the frontend (see services/encryption.NEVER_EXPOSE_CREDENTIAL_FIELDS).
  ssh_credential_id: string | null;
  control_url: string | null;      // flask_wol control plane (control server :5555)
  wol_mac_address: string | null;  // target MAC for the Wake-on-LAN magic packet
  power_managed: boolean;
  notes: string | null;
  enabled: boolean;
  ui_order: number;
  /**
   * P3 — Autostart per box. The watchdog only revives if the switch is on
   * AND the runtime matches `autostart_recipe_slug`. Optional as long as
   * older backends do not send the fields; details come from
   * GET /hosts/{id}/autostart (HostAutostartStatus).
   */
  autostart_enabled?: boolean;
  autostart_recipe_slug?: string | null;
  created_at: string;
  updated_at: string;
}

export interface HostCreate {
  slug: string;
  display_name: string;
  kind: HostKind;
  role?: HostRole | null;
  fabric_ip?: string | null;
  ssh_host?: string | null;
  ssh_user?: string | null;
  ssh_key_path?: string | null;
  control_url?: string | null;
  wol_mac_address?: string | null;
  power_managed?: boolean;
  notes?: string | null;
  enabled?: boolean;
  ui_order?: number;
}

/** Compact host reference embedded in GET /runtimes responses. */
export interface HostRef {
  id: string;
  slug: string;
  display_name: string;
}

/**
 * Live metrics per host (GET /hosts/{id}/metrics).
 * ssh hosts: nvidia-smi + free -m (same shape as SparkMetrics);
 * flask_wol hosts: awake/health only; local hosts: empty (reachable only).
 */
export interface HostMetrics {
  reachable: boolean;
  gpu_util_pct?: number | null;
  vram_used_mb?: number | null;
  vram_total_mb?: number | null;
  gpu_temp_c?: number | null;
  ram_used_mb?: number | null;
  ram_total_mb?: number | null;
  // flask_wol health status ("asleep" | "booted_no_model" | "serving" | …)
  awake?: boolean | null;
  status?: string | null;
}

// ── Telemetry history 1h (stage v2 §6/§7 PR 3) ──────────────────────────────
// Filled by the existing 5s poll of GET /hosts/{id}/metrics, no separate
// collector. `fan` is currently always null — no metric source delivers it.

export interface HostMetricsHistoryPoint {
  t: number; // unix seconds
  gpu: number | null;
  ram_used: number | null;
  ram_total: number | null;
  temp: number | null;
  fan: number | null;
}

export interface HostMetricsHistory {
  points: HostMetricsHistoryPoint[];
  window: number; // seconds
  sample_seconds: number; // min. interval between recorded points
}

// ── Pulse (GET /hosts/{id}/pulse, runtimes stage v2 §6) ──────────────────────
// Poller ring of tok/s points of the head box. Without a metric, the
// backend answers with empty points + available:false instead of 5xx — the client shows
// empty cells then, never an error message (spec §2 zone 0/1).

export interface HostPulsePoint {
  t: number;
  tps: number;
}

export interface HostPulse {
  points: HostPulsePoint[];
  now_tps: number | null;
  idle_seconds: number | null;
  /** false = no metric source (engine without /metrics, box unreachable,
   *  or endpoint not yet deployed/404) — never an error state for the UI. */
  available: boolean;
}

// ── Box-Wizard (POST /hosts/probe, /hosts/{id}/bootstrap) ───────────────────

export interface HostProbeGpu {
  name: string;
  /** null = the GPU was found but nvidia-smi didn't report a usable size. */
  vram_gb: number | null;
}

export interface HostProbeDocker {
  installed: boolean;
  version: string | null;
  /** docker itself reports an `nvidia` runtime → `--gpus all` works today. */
  nvidia_runtime: boolean;
  runtimes: string | null;
  /** nvidia-ctk exists — toolkit installed, daemon may still not know it. */
  toolkit_installed: boolean;
}

/**
 * Inventory of a box. `reachable: false` is a normal answer (box off, wrong
 * key, firewalled) and carries `reason` — every other field keeps its shape so
 * the UI never branches on which keys exist.
 */
export interface HostProbeResult {
  reachable: boolean;
  reason: string | null;
  arch: string | null;
  os: string | null;
  kernel: string | null;
  user: string | null;
  gpus: HostProbeGpu[];
  nvidia_smi: boolean;
  docker: HostProbeDocker;
  disk_free_gb: number | null;
  ram_gb: number | null;
  in_docker_group: boolean;
  sudo_nopasswd: boolean;
  pkg_manager: string | null;
  raw: string;
}

export interface HostBootstrapLogLine {
  ts: number | null;
  level: "info" | "warn" | "error";
  text: string;
}

/** "idle" until a run was started; needs_sudo = stopped, waiting on a human. */
export type HostBootstrapStatus =
  | "idle"
  | "running"
  | "done"
  | "failed"
  | "needs_sudo";

export interface HostBootstrapLog {
  host_id: string;
  status: HostBootstrapStatus;
  phase: string | null;
  message: string | null;
  /** What the run actually changed, e.g. ["docker_installed"]. */
  actions: string[];
  running: boolean;
  lines: HostBootstrapLogLine[];
  /** Send this back as `cursor` on the next poll to get only new lines. */
  cursor: number;
}

/** Live log of a recipe installation — same shape as HostBootstrapLog. */
export interface RecipeInstallLog {
  host_id: string;
  slug: string;
  /** "idle" | "running" | "done" | "failed" */
  status: string;
  phase: string | null;
  message: string | null;
  running: boolean;
  lines: HostBootstrapLogLine[];
  /** Send this back as `cursor` on the next poll to get only new lines. */
  cursor: number;
}

// ── Auto-Onboarding (Fleet & Rezepte v2, Phase 2 — POST /hosts/onboard) ─────

/** Exactly one of the three — the backend rejects any other combination. */
export interface HostOnboardAuthPayload {
  password?: string;
  private_key?: string;
  use_existing_credential_id?: string;
}

export interface HostOnboardRequest {
  address: string;
  username: string;
  auth: HostOnboardAuthPayload;
  display_name?: string | null;
  bootstrap: boolean;
  install_agent: boolean;
  /** P2 — Device role (suggestion from the inventory, changeable). */
  role?: HostRole | null;
}

export interface HostOnboardResponse {
  job_id: string;
}

/** done = success. auth_failed/unreachable/needs_sudo each carry their own
 * actionable `message` (spec: "klare Anleitung je Fehlerzustand") — shown
 * verbatim, not re-worded, since the backend already writes it for a human. */
export type HostOnboardStatus =
  | "idle"
  | "running"
  | "done"
  | "failed"
  | "auth_failed"
  | "unreachable"
  | "needs_sudo";

/** Live log of an onboarding run — same shape as HostBootstrapLog. */
export interface HostOnboardLog {
  job_id: string;
  status: HostOnboardStatus;
  phase: string | null;
  message: string | null;
  running: boolean;
  lines: HostBootstrapLogLine[];
  cursor: number;
  host_id?: string;
  host_slug?: string;
}

// ── mc-node-agent pairing (Fleet & Rezepte v2, Phase 1 — POST /nodes/pairing-codes) ─

export interface NodePairingCodeRequest {
  host_id?: string | null;
  display_name_hint?: string | null;
  /** P2 — optional: address under which MC reaches the box via SSH. Without
   *  it the box only reports — MC cannot start it then. */
  ssh_host?: string | null;
  /** P2 — Device role (suggestion from the inventory, changeable). */
  role?: HostRole | null;
}

/** P2 — ein Install-Einzeiler je erreichbarer Adresse des MC-Hosts. */
export interface NodeInstallCommand {
  /** Set by the backend (e.g. "Tailscale" / "LAN"); the UI translates
   *  known values and shows unknown ones unchanged. */
  label: string;
  url: string;
  cmd: string;
}

export interface NodePairingCodeResponse {
  code: string;
  expires_at: string;
  host_id: string | null;
  /** Bleibt = erste Zeile aus install_commands (altes Backend: einzige). */
  install_command: string;
  /** P2 — missing on an old backend → UI falls back to install_command. */
  install_commands?: NodeInstallCommand[];
}

// ── SSE Event ──────────────────────────────────────────────────────────────────
export interface SSEEvent {
  id: string;
  event: string;
  data: Record<string, unknown>;
}

// ── Install Requests ──────────────────────────────────────────────────────────

export type InstallType = "skill" | "plugin" | "mcp";
export type InstallOperation = "install" | "uninstall";
export type InstallActionType =
  | "install_skill" | "uninstall_skill"
  | "install_plugin" | "uninstall_plugin"
  | "install_mcp" | "uninstall_mcp";

export interface InstallRequestBody {
  type: InstallType;
  operation: InstallOperation;
  source?: string;
  name: string;
  target_agent_id: string;
  reason: string;
  autonomy_level?: "L1" | "L2" | "L3";
  proposed_config?: Record<string, unknown>;
}

export interface InstallRequestResponse {
  approval_id: string;
  status: "pending" | "approved" | "rejected" | "expired";
  existing: boolean;
}

export interface InstallApprovalPayload {
  name: string;
  source?: string | null;
  target_agent_id: string;
  target_agent_slug?: string;
  requester_agent_id: string;
  requester_agent_slug?: string;
  reason: string;
  proposed_config?: Record<string, unknown> | null;
}

export interface InstallLogEntry {
  id: string;
  approval_id: string | null;
  requester_agent_id: string | null;
  target_agent_id: string;
  action_type: InstallActionType;
  resource_name: string;
  source: string | null;
  result: "success" | "failed" | "rolled_back";
  error: string | null;
  installed_version: string | null;
  previous_state: Record<string, unknown> | null;
  created_at: string;
}

// ── MCP Servers ──────────────────────────────────────────────────────────────

export type MCPTransport = "stdio" | "http" | "sse";

export interface MCPServer {
  name: string;
  transport: MCPTransport;
  description?: string | null;
  source?: string | null;
  installed_version?: string | null;
  command?: string | null;
  args?: string[] | null;
  url?: string | null;
  installed_at?: string | null;
}

// ── Vault (M.3) ───────────────────────────────────────────────────────────────

export type VaultNoteType =
  | "lesson" | "knowledge" | "reference"
  | "journal" | "weekly_review" | "note"
  | "deliverable";

/**
 * A single vault note as returned by GET /api/v1/vault/notes and
 * GET /api/v1/vault/search.
 *
 * `content` is the markdown BODY only — the backend strips the YAML
 * frontmatter at index time, so `title` and `date` are surfaced as their
 * own fields (sourced from frontmatter at write time). `tags` is a
 * space-joined string (FTS5 storage) — split(" ") for an array.
 */
export interface VaultNote {
  path: string;          // vault-relative path, e.g. "agents/alpha/lessons/x.md"
  id: string;            // UUID / slug from frontmatter
  agent: string;         // owner slug
  type: VaultNoteType;
  tags: string;          // space-joined string (FTS5 storage) — split(" ") for array
  project: string;       // empty string if unset (FTS5 never returns null for indexed cols)
  title: string;         // frontmatter.title — empty string when the writer omitted it
  date: string;          // frontmatter.date / created_at as raw string — empty when undated
  content: string;       // markdown body (list = full, search = snippet)
}

export interface VaultSearchResponse {
  q: string;
  hits: VaultNote[];
}

export interface VaultNotesListResponse {
  count: number;
  notes: VaultNote[];
  /** Every agent with notes in the whole filtered set (the agent filter
   *  itself left out), sorted by slug — not just the agents of this page. */
  agents?: { agent: string; count: number }[];
}

/** Response from GET /api/v1/vault/note/{path} */
export interface VaultNoteDetail {
  frontmatter: Record<string, unknown>;
  content: string;
}

/** Response from POST /api/v1/vault/track-view */
export interface VaultTrackViewResponse {
  ok: boolean;
  error?: string;
}

// ── Vault Graph (M.4) ─────────────────────────────────────────────────────────
// Field names mirror vault_graph.py build_graph() output exactly.

/** One node in the 3D constellation — id = vault-relative path */
export interface GraphNode {
  id: string;           // vault-relative path (e.g. "agents/alpha/lessons/x.md")
  label: string;        // file stem (filename without .md)
  type: VaultNoteType;
  agent: string;        // owner slug
  tags: string[];       // already split (vault_graph.py calls _parse_tags)
  viewCount: number;    // from VaultActivity.top_n_views (0 when no data)
  cluster_id: number | null;
}

export interface GraphEdge {
  source: string;   // vault path
  target: string;   // vault path
  weight: number;   // wikilink occurrence count
}

export interface GraphCluster {
  cluster_id: number;
  member_paths: string[];
  centroid: number[];   // mean embedding vector (may be [] when no embeddings)
}

export interface VaultGraphResponse {
  nodes: GraphNode[];
  edges: GraphEdge[];
  clusters: GraphCluster[];
  built_at: string;   // ISO-8601 UTC, e.g. "2026-05-15T10:00:00Z"
  stats: {
    nodes: number;
    edges: number;
    clusters: number;
    build_ms: number;
  };
}

/** Filter applied by voice (T9) or UI controls to highlight a node subset */
export interface GraphFilter {
  agent?: string | string[];
  type?: VaultNoteType | VaultNoteType[];
  tag?: string;
}

// ── Live Browser View (view-only CDP screencast) ──────────────────────────────

/** One open page target from GET /api/v1/browser-live/targets */
export interface BrowserLiveTarget {
  id: string;
  title: string;
  url: string;
  /** Only in the unassigned fallback (see BrowserLiveTargetsResponse):
   *  true = no agent is assigned to this tab (e.g. playwright-mcp's tabs,
   *  shared by every claude agent, or one no agent has claimed yet). */
  unassigned?: boolean;
}

/** Response shape of GET /api/v1/browser-live/targets (bauplan.md PR B1) */
export interface BrowserLiveTargetsResponse {
  targets: BrowserLiveTarget[];
  /** True only when `agent_id` was passed AND attribution couldn't be
   *  resolved right now (gateway down, or the agent id doesn't resolve) —
   *  `targets` is then the UNFILTERED list, not "this agent has none". */
  scopeUnavailable: boolean;
  /** True when `agent_id` was passed, the agent owns no open tab, but tabs
   *  assigned to NO agent exist — `targets` is then EVERY tab (unassigned
   *  ones flagged), never "this agent has none" (live finding 04.10.2026).
   *  Optional: an older backend doesn't send it. */
  unassignedFallback?: boolean;
  unassignedCount?: number;
}

// ── Prompt Library (Benchmark Studio core, PR 2) ─────────────────────────────

export interface PromptTemplate {
  id: string;
  title: string;
  body: string;
  tags: string[];
  created_at: string;
  updated_at: string;
}

export interface PromptTemplateCreate {
  title: string;
  body: string;
  tags?: string[];
}

export type PromptTemplateUpdate = Partial<PromptTemplateCreate>;

// x_post approval payload (routers/x_posts.py; media_paths lands with the
// Benchmark Studio draft flow — absent on v1 text-only drafts).
export interface XPostApprovalPayload {
  text: string;
  media_paths?: string[];
  requester_agent_id?: string;
  requester_agent_name?: string;
  requester_task_id?: string | null;
  content_pipeline_id?: string | null;
}

// ── Device control (docs/plans/2026-09-01-geraete-steuerung-vertrag.md) ────
// Desired state instead of remote command: MC stores the target, the node-agent fetches it
// on its heartbeat (every 15 s) and reports the actual state on the next beat.
// So every device carries BOTH states — the difference is the reason for
// the "being applied" display and for the yellow traffic light.

export const GPU_MODES = ["eco+", "eco", "normal", "boost"] as const;
/** Order = the scale of the UI: economical/cool → fast/hot. */
export type GpuMode = (typeof GPU_MODES)[number];

/** Actual state as the agent reports it in the heartbeat. */
export interface DeviceState {
  gpu_mode: GpuMode | "unknown";
  gpu_clock_mhz: number | null;
  gpu_power_w: number | null;
  gpu_temp_c: number | null;
  min_free_kbytes: number | null;
  oom_guard: "active" | "inactive" | "missing" | null;
  latency_tune: boolean | null;
  mtu: { iface: string; value: number } | null;
  applied_at: string | null;
  /** Text if setting it on the device failed. */
  last_error: string | null;
}

/** Desired state. Missing field = MC has no opinion on it (contract). */
export interface DesiredState {
  gpu_mode?: GpuMode;
  min_free_kbytes?: number;
  oom_guard?: boolean;
  latency_tune?: boolean;
  mtu?: number;
}

/** Traffic light — comes fully computed from the backend, the UI does NOT recompute.
 *  Werte 1:1 aus backend/app/services/device_state.py. */
export type DeviceStatus = "green" | "yellow" | "red" | "grey";

/** Why the traffic light stands that way — one separate sentence per value in the UI. */
export type DeviceStatusReason =
  | "no_agent"
  | "last_error"
  | "no_device_state"
  | "pending"
  | "stale"
  | "in_sync";

/** A row from GET /api/v1/nodes/devices (DeviceStateResponse). */
export interface Device {
  host_id: string;
  slug: string;
  /** Provided by the backend — do not link against the host list yourself,
   *  two sources for the same heading drift apart. */
  display_name: string;
  /** false = never paired. The target may still be set. */
  has_agent: boolean;
  desired_state: DesiredState | null;
  device_state: DeviceState | null;
  device_state_updated_at: string | null;
  agent_last_seen_at: string | null;
  status: DeviceStatus;
  reason: DeviceStatusReason;
  /** Fields in which target and actual state diverge (e.g. ["gpu_mode"]). */
  diff: string[];
  last_error: string | null;
  /** Alter der letzten Meldung in Sekunden. */
  age_s: number | null;
}

/** GET /boards/{b}/tasks/{t}/model-wait (follow-up to ADR-097): is this
 *  not-yet-started task waiting for its agent's MODEL? */
export interface TaskModelWait {
  /** False for every task that is not an assigned inbox task. */
  applies: boolean;
  /** Delivered to the agent (dispatched_at set), not claimed yet. */
  delivered: boolean;
  /** The model answers (or is not checked: cloud, gate off, error). */
  ready: boolean;
  runtime: string | null;
  reason: string | null;
}

// Settings → Language: the languages a NEW agent gets (app_settings rows,
// services/agent_language_defaults.py). Codes, not names — names come from i18n.
export interface AgentLanguageDefaults {
  operator_language: string;
  work_language: string;
}

export interface AgentLanguageDefaultsResponse {
  defaults: AgentLanguageDefaults;
  supported: string[];
}

/** What a sealed place may do, as keys the UI turns into words
 *  (`GET /agents/{id}/seal`, ADR-110 7a). */
export type SealCapability = "tasks" | "projects" | "deliverables" | "agents" | "boxes" | "extensions";
export type AgentSeal =
  | { sealed: false }
  | {
      sealed: true;
      read: SealCapability[];
      may: "own_chats"[];
      model: string | null;
      thinking: "off" | "runtime" | number;
      state: "running" | "stopped" | "absent";
      case: string | null;
      provisioned: boolean;
    };
