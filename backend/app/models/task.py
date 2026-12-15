import uuid
from datetime import datetime
from app.utils import utcnow

from sqlalchemy import DateTime, ForeignKey, event, text, JSON, Uuid
from sqlmodel import Column, Field, SQLModel


class Task(SQLModel, table=True):
    __tablename__ = "tasks"

    id: uuid.UUID = Field(default_factory=uuid.uuid4, primary_key=True)
    board_id: uuid.UUID = Field(foreign_key="boards.id", index=True)
    project_id: uuid.UUID | None = Field(
        default=None, foreign_key="projects.id", nullable=True, index=True
    )
    phase_id: uuid.UUID | None = Field(
        default=None, foreign_key="project_phases.id", nullable=True, index=True
    )
    parent_task_id: uuid.UUID | None = Field(
        default=None, foreign_key="tasks.id", nullable=True
    )
    title: str
    description: str | None = None
    status: str = Field(default="inbox")
    priority: str = Field(default="medium")
    task_type: str = Field(default="story")  # story | bug | revision | chore

    # Assignment
    assigned_agent_id: uuid.UUID | None = Field(
        default=None, foreign_key="agents.id", nullable=True
    )

    # Ownership — who is responsible (immutable after creation)
    # Difference from assigned_agent_id: assigned changes (Developer → Reviewer → back),
    # owner stays the agent who created/delegated the task.
    owner_agent_id: uuid.UUID | None = Field(
        default=None, foreign_key="agents.id", nullable=True
    )

    # Completion callback routing — who gets the done notification?
    # Separate from owner_agent_id (creator semantics, immutable).
    # null = fallback to board lead.
    # Automatically set to board lead when created by a non-board-lead.
    callback_agent_id: uuid.UUID | None = Field(
        default=None, foreign_key="agents.id", nullable=True, index=True
    )

    # Timestamps
    started_at: datetime | None = Field(
        default=None, sa_column=Column(DateTime(timezone=True), nullable=True)
    )
    completed_at: datetime | None = Field(
        default=None, sa_column=Column(DateTime(timezone=True), nullable=True)
    )

    # Dispatch ACK Tracking
    dispatched_at: datetime | None = Field(
        default=None, sa_column=Column(DateTime(timezone=True), nullable=True)
    )
    ack_at: datetime | None = Field(
        default=None, sa_column=Column(DateTime(timezone=True), nullable=True)
    )
    due_at: datetime | None = Field(
        default=None, sa_column=Column(DateTime(timezone=True), nullable=True)
    )
    # W2-B review fix (CRITICAL B-1): dedicated blocked-transition timestamp.
    # updated_at is a generic onupdate=NOW column — ANY metadata PATCH (title,
    # priority, labels) resets it, which re-parked the agent for another poll
    # grace window and suppressed the watchdog's blocked-escalation clock.
    # blocked_at is maintained by the Task.status attribute listener below:
    # set ONLY on →blocked, cleared on leaving blocked. Nullable — legacy
    # blocked rows fall back to updated_at (migration 0150 backfills).
    blocked_at: datetime | None = Field(
        default=None, sa_column=Column(DateTime(timezone=True), nullable=True)
    )

    # Spawn session tracking (chat_send_isolated session keys + runId)
    spawn_run_id: str | None = None
    spawn_session_key: str | None = None

    # Workspace isolation (Bundle 4) — isolated working path per task
    workspace_path: str | None = None
    workspace_port: int | None = None

    # Checklist aggregate (T-1 — denormalized for fast queries)
    checklist_total: int = Field(default=0)
    checklist_done: int = Field(default=0)

    # planner_mode field removed in migration 0071 (2026-04-11, Phase D).
    # Boss plans itself via openclaude subagents, no planner intermediate.

    # Interaction Model 2.0 — the thread carrying this task's conversation.
    # use_alter=True: breaks the tasks<->threads FK cycle (Thread.task_id
    # also points back at tasks.id) for SQLAlchemy's DDL creation ordering,
    # same technique as triggered_by_deliverable_id below.
    thread_id: uuid.UUID | None = Field(
        default=None,
        sa_column=Column(
            Uuid(as_uuid=True),
            ForeignKey("threads.id", use_alter=True, name="fk_tasks_thread_id"),
            nullable=True,
        ),
    )

    # The conversation the order CAME from (thread-anchor fix, 2026-08-05) —
    # distinct from thread_id (the task's own work thread). Set at creation,
    # inherited by delegated subtasks; the report endpoint mirrors the final
    # report into it, so the result reaches the operator's chat thread without
    # relying on agent discipline. SET NULL: a vanished conversation must
    # never block or delete a task.
    origin_thread_id: uuid.UUID | None = Field(
        default=None,
        sa_column=Column(
            Uuid(as_uuid=True),
            ForeignKey(
                "threads.id",
                use_alter=True,
                name="fk_tasks_origin_thread_id",
                ondelete="SET NULL",
            ),
            nullable=True,
        ),
    )

    # Content Pipeline Link
    pipeline_id: uuid.UUID | None = Field(
        default=None,
        foreign_key="content_pipelines.id",
        nullable=True,
        sa_column_kwargs={"index": True},
    )
    pipeline_stage: str | None = None  # "research" | "writing" | "review"

    # Operational Controls
    run_control: str | None = None  # null | manual_hold | stopped
    hold_reason: str | None = None  # free text set by mc hold, cleared by mc release
    dispatch_intent: str = Field(default="root")  # root | subtask | review_handoff | review_rework | manual_redispatch
    dispatch_attempt_id: str | None = None  # UUID per dispatch attempt, validates agent updates

    # Pre-Dispatch Gate (Phase 1 Systemic Orchestration)
    # None = legacy (immediate dispatch, no gating)
    # "planning" = dispatch blocked
    # "ready" = dispatch approved, becomes None after dispatch
    dispatch_phase: str | None = None

    # Review decision (explicit review decision instead of implicit status change)
    review_decision: str | None = None  # null | approved | changes_requested | hold
    review_decided_at: datetime | None = Field(
        default=None, sa_column=Column(DateTime(timezone=True), nullable=True)
    )

    # Completion contract — what the operator expects
    report_back_required: bool = False
    report_back_channel: str | None = None      # "telegram" | "discord" | None (None = active reports adapter)
    report_back_chat_id: str | None = None       # Telegram chat_id or Discord channel_id
    report_back_requirements: str | None = None  # "summary,screenshot,before_after" (comma-separated)
    report_back_status: str | None = "none"      # Deprecated (old Henry fallback flow) — no longer actively used
    # Gate flag: set by `mc report` (né `mc telegram`) with current_task_id,
    # checked by the status=done guard. Channel-neutral since the operator
    # reports adapter (2026-07-31): "sent to the operator", wherever he reads.
    report_sent_to_operator: bool = False
    # Routing rule "whoever dispatches, sends": subtasks (parent_task_id NOT NULL)
    # normally must NOT send the final operator report — the orchestrator
    # (Boss) consolidates + sends the final message. Exception for long-running watch
    # tasks (e.g. "watch channel and report events"): Boss sets autonomous_report=True
    # in the subtask brief, then the worker is allowed to send itself.
    autonomous_report: bool = Field(default=False)
    skip_review: bool = Field(default=False)      # Scheduler tasks: skip the review gate

    # Requester / Origin Tracking
    requester_channel: str | None = None   # "telegram" | "discord" | "web" | "agent"
    requester_id: str | None = None        # Chat ID, user ID, or agent UUID

    # Encrypted credentials (Fernet ciphertext, decrypted only for authorized agents)
    # exclude=True: the ciphertext never serialises - not in model_dump(), not
    # in a raw Task a route returns, not in a nested dict. Backend code reads
    # the attribute directly; API payloads say has_credentials instead.
    # Guard: tests/test_agent_task_view_no_credentials.py.
    credentials_encrypted: str | None = Field(default=None, exclude=True)
    credential_id: uuid.UUID | None = Field(
        default=None,
        sa_column=Column(Uuid, ForeignKey("credentials.id", ondelete="SET NULL"), nullable=True),
    )

    # Delegation contract — structured required fields per task type
    delegation_type: str | None = None     # code_change | visual_proof | credential_bound | review
    branch_name: str | None = None         # e.g. "feature/format-duration"
    # Explicit PR reference (Task dd4bf92c, 2026-09-13): set automatically by
    # handle_review_pr_creation() when the backend creates the PR itself
    # (project_id path), or by the agent's own status->review PATCH when it
    # pushed + created the PR manually (repo_id/Registry-Repo path — the
    # backend has no automatic push/PR-create there). Deliberately separate
    # from the `PR erstellt:` TaskComment marker (agent_git.py, Pitfall H) —
    # that heuristic stays untouched; this is the reliable field the review-
    # dispatch workspace prep reads instead of scraping comments.
    pr_number: int | None = None
    pr_url: str | None = None
    # use_alter=True: breaks the tasks↔task_deliverables FK cycle for SQLAlchemy INSERT ordering
    triggered_by_deliverable_id: uuid.UUID | None = Field(
        default=None,
        sa_column=Column(
            Uuid(as_uuid=True),
            ForeignKey("task_deliverables.id", use_alter=True, name="fk_tasks_triggered_by_deliverable_id"),
            nullable=True,
        ),
    )
    # Which deliverable triggered this task (provenance)
    use_separate_repo: bool = Field(default=False)
    # Deprecated since ADR-052 (repo registry selection) — kept for API compat;
    # the task repo created this way is now registered in the registry too.
    repo_id: uuid.UUID | None = Field(
        default=None, foreign_key="repos.id", nullable=True, index=True
    )
    # Ad-hoc tasks (no project): explicitly chosen registry repo (ADR-052).
    # For project tasks the repo still comes from the project.
    target_url: str | None = None          # e.g. "http://localhost/tasks"
    acceptance_criteria: str | None = None  # V1: text, JSON migration possible later
    requires_auth: bool = False            # Does the task need login/auth?
    source_task_id: uuid.UUID | None = Field(
        default=None, foreign_key="tasks.id", nullable=True
    )  # For review: structural reference to the reviewed task
    expected_content: str | None = None  # For visual_proof: what should be visible on the page

    # Help request system — agent-to-agent collaboration
    help_request_from: uuid.UUID | None = Field(
        default=None, foreign_key="agents.id", nullable=True
    )  # Agent ID of the sender. Set = "I am a help-request subtask"
    blocked_by_task_id: uuid.UUID | None = Field(
        default=None, foreign_key="tasks.id", nullable=True
    )  # Reference to the help-request subtask blocking this task

    # Operator intake (Phase 2 — primarily for root/intake tasks)
    intake_mode: str | None = None           # "quick" | "structured" | null (legacy)
    request_kind: str | None = None          # Operator intent (separate from delegation_type)
    desired_output: str | None = None        # What should come out of this?
    scope_out: str | None = None             # What is explicitly NOT in scope
    risk_notes: str | None = None            # What must not break?
    reference_urls: list | None = Field(     # Links as JSON list
        default=None, sa_column=Column(JSON, nullable=True)
    )
    reference_notes: str | None = None       # Free-text references
    approval_policy: str | None = None       # Approval rule (captured, not enforced in Phase 2)
    autonomy_level: str | None = None        # Autonomy level (captured, not enforced in Phase 2)
    publish_allowed: bool | None = None      # Is publishing allowed?
    needs_browser: bool | None = None        # Is browser interaction needed? (separate from requires_auth)
    credential_consent: bool | None = None   # Operator has approved credential usage for this task
    # Operator explicitly requested human-simulating E2E testing: after review
    # approval the task goes through the user_test gate (tester agent drives
    # real flows via Playwright MCP) even without subtasks/needs_browser.
    e2e_test_required: bool | None = None
    # If True, the review handoff skips the agent reviewer — the task waits
    # in `review` for a human (appears in Inbox) and pings Mark via Telegram.
    human_review_required: bool | None = None
    # If True, a blocker on this task skips Board-Lead (Boss) triage and goes
    # straight to the operator (Mark), regardless of blocker_type. Opt-in per
    # task at creation; None/False keeps the default lead-first triage.
    blocker_to_operator: bool | None = None

    sort_order: int = 0
    is_auto_created: bool = False
    auto_reason: str | None = None

    # Creator (user who created the task via the UI)
    created_by_user_id: uuid.UUID | None = Field(
        default=None, foreign_key="users.id", nullable=True
    )

    created_at: datetime = Field(
        default_factory=utcnow,
        sa_column=Column(DateTime(timezone=True), server_default=text("NOW()")),
    )
    updated_at: datetime = Field(
        default_factory=utcnow,
        sa_column=Column(DateTime(timezone=True), server_default=text("NOW()"), onupdate=utcnow),
    )


@event.listens_for(Task.status, "set")
def _track_blocked_at(target: "Task", value, oldvalue, initiator):
    """Maintain Task.blocked_at on every status assignment (W2-B, B-1).

    Status transitions happen in ~10 scattered call sites (routers' generic
    setattr, task_runner, operations, cli_bridge_runner, ...). This attribute
    listener is the single point of truth covering ALL of them:

      →blocked    : stamp blocked_at (naive UTC, matching updated_at's
                    onupdate=utcnow convention)
      blocked→ *  : clear blocked_at

    `oldvalue` may be a NO_VALUE symbol (unloaded attribute) — those never
    equal "blocked", so an unloaded-status edge case simply skips the clear
    (the updated_at fallback in the consumers covers legacy rows anyway).
    No other attribute is READ on `target`, only assigned — avoids
    lazy-load in async contexts. Construction-time status (SQLModel __init__
    bypasses attribute instrumentation) is covered by the before_insert
    listener below.
    """
    if value == oldvalue:
        return
    if value == "blocked":
        target.blocked_at = utcnow()
    elif oldvalue == "blocked":
        target.blocked_at = None


@event.listens_for(Task, "before_insert")
def _stamp_blocked_at_on_insert(mapper, connection, target: "Task"):
    """Safety net for Tasks CONSTRUCTED with status="blocked".

    SQLModel's __init__ populates fields without firing SQLAlchemy attribute
    'set' events, so the listener above only covers post-construction
    assignments. A task born blocked (rare, but tests and future callers do
    it) gets its blocked_at stamped at flush time here.
    """
    if target.status == "blocked" and target.blocked_at is None:
        target.blocked_at = utcnow()


class TaskEvent(SQLModel, table=True):
    """Event sourcing for task status changes.

    Every status change is logged as an immutable event.
    Enables: silent failure detection, audit trail, duration analytics.
    """
    __tablename__ = "task_events"

    id: uuid.UUID = Field(default_factory=uuid.uuid4, primary_key=True)
    task_id: uuid.UUID = Field(foreign_key="tasks.id", index=True)
    from_status: str
    to_status: str
    changed_by: str  # "user" | "agent" | "watchdog" | "system"
    agent_id: uuid.UUID | None = Field(
        default=None, foreign_key="agents.id", nullable=True
    )
    reason: str | None = None  # Optional context (e.g. "aborted_recovery", "review_handoff")
    actor_user_id: uuid.UUID | None = Field(
        default=None, foreign_key="users.id", nullable=True
    )
    actor_label: str | None = None
    created_at: datetime = Field(
        default_factory=utcnow,
        sa_column=Column(DateTime(timezone=True), server_default=text("NOW()")),
    )


class TaskDependency(SQLModel, table=True):
    __tablename__ = "task_dependencies"

    id: uuid.UUID = Field(default_factory=uuid.uuid4, primary_key=True)
    task_id: uuid.UUID = Field(foreign_key="tasks.id", index=True)
    depends_on_task_id: uuid.UUID = Field(foreign_key="tasks.id")
    created_at: datetime = Field(
        default_factory=utcnow,
        sa_column=Column(DateTime(timezone=True), server_default=text("NOW()")),
    )


class TaskComment(SQLModel, table=True):
    __tablename__ = "task_comments"

    id: uuid.UUID = Field(default_factory=uuid.uuid4, primary_key=True)
    task_id: uuid.UUID = Field(foreign_key="tasks.id", index=True)
    author_type: str  # 'user' | 'agent'
    author_agent_id: uuid.UUID | None = Field(
        default=None, foreign_key="agents.id", nullable=True
    )
    comment_type: str = Field(default="message")
    # message | handoff | blocker | progress | resolution | feedback
    content: str
    created_at: datetime = Field(
        default_factory=utcnow,
        sa_column=Column(DateTime(timezone=True), server_default=text("NOW()")),
    )
