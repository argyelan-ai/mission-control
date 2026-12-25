import uuid
from datetime import datetime
from app.utils import utcnow
from typing import Any, Literal

from pydantic import computed_field, field_validator
from sqlalchemy import JSON, Boolean, DateTime, ForeignKey, Text, event, text, Uuid
from sqlmodel import Column, Field, SQLModel


class Agent(SQLModel, table=True):
    __tablename__ = "agents"

    id: uuid.UUID = Field(default_factory=uuid.uuid4, primary_key=True)
    board_id: uuid.UUID | None = Field(default=None, foreign_key="boards.id", index=True, nullable=True)
    template_id: uuid.UUID | None = Field(default=None, foreign_key="agent_templates.id", nullable=True)

    # Provisioning (Agent Council integration)
    workspace_path: str | None = None          # Agent home path on host (~/.mc/workspaces/{slug} for cli-bridge; ~/.mc/agents/{slug} for legacy host). Kept per Phase 14 ADR-022 repurpose — 10/14 agents have values, 4 active consumers (agent_git.py, agent_scoped.py, dispatch.py, tasks.py).
    provision_status: str = Field(default="local")  # local | provisioning | provisioned | error
    provisioned_at: datetime | None = Field(
        default=None, sa_column=Column(DateTime(timezone=True), nullable=True)
    )

    # Discord integration
    discord_channel_id: str | None = None
    discord_channel_name: str | None = None

    name: str
    role: str | None = None

    @field_validator("role", mode="before")
    @classmethod
    def validate_role(cls, v: str | None) -> str | None:
        if v is None:
            return v
        from app.scopes import AgentRole
        try:
            AgentRole(v)
        except ValueError:
            valid = ", ".join(r.value for r in AgentRole)
            raise ValueError(f"Ungueltige Rolle: '{v}'. Gueltig: {valid}")
        return v

    # Stable filesystem slug — the partition key for ~/.mc/workspaces/<slug>
    # and ~/.mc/deliverables/<slug>. Persisted so it survives an agent rename
    # (the old name-derived slug broke every existing deliverable path on
    # rename). Populated by the before_insert listener below; fs_service.agent_slug()
    # falls back to name.lower().replace(" ","-") when NULL (legacy rows).
    # Migration 0129 backfills + adds the index.
    slug: str | None = Field(default=None, index=True)

    emoji: str | None = None
    status: str = Field(default="offline")
    # Archived lifecycle (2026-07-13). NULL = active; set = archived (reversible).
    # An archived agent's runtime (launchd service / Docker container) is STOPPED
    # but its DB row + files + token remain, so it can be restored. Delete is
    # gated on this being set. Kept as a plain timestamp, not a status enum —
    # `status`/`provision_status` stay orthogonal (runtime/provisioning state).
    # timezone=True is REQUIRED here even though the DB column (0157) was
    # always timestamptz: SQLAlchemy's asyncpg dialect renders the bind cast
    # from the MODEL type, so a naive field emitted `$1::TIMESTAMP WITHOUT
    # TIME ZONE` and asyncpg rejected the tz-aware utcnow() agent_lifecycle
    # writes — every archive call 500'd. Model-level fix only; no migration
    # needed (review finding 2026-08-06: an ALTER ... USING on the already-
    # aware column would silently shift values on non-UTC servers).
    archived_at: datetime | None = Field(
        default=None,
        sa_column=Column(DateTime(timezone=True), nullable=True, index=True),
    )
    model: str | None = None
    is_board_lead: bool = False

    # Auth
    agent_token_hash: str | None = None

    # Per-Agent API Key selection (optional). When set, docker_agent_sync
    # writes the decrypted value as OPENAI_API_KEY into the .env file in
    # the claude-config bind mount. start-claude.sh sources the .env
    # before the openclaude start. NULL = fallback to docker-compose env.
    # ON DELETE SET NULL (see migration 0070) — deleting a secret
    # does not crash any agent.
    secret_id: uuid.UUID | None = Field(
        default=None,
        foreign_key="secrets.id",
        nullable=True,
        index=True,
    )

    # Per-Agent Runtime selection (cli-bridge agents only). NULL → falls back
    # to global default env vars. Set → docker_agent_sync renders the
    # Runtime's endpoint + model into the agent's .env file. ON DELETE SET NULL
    # so removing a runtime doesn't crash its agents (they revert to fallback).
    runtime_id: uuid.UUID | None = Field(
        default=None,
        sa_column=Column(
            Uuid(as_uuid=True),
            ForeignKey("runtimes.id", ondelete="SET NULL"),
            nullable=True,
            index=True,
        ),
    )

    # Harness (CLI) decoupled from provider runtime (ADR-056).
    # "claude" | "openclaude" | "omp" — None = legacy (derived from runtime).
    harness: str | None = Field(default=None)

    # Config (managed via UI)
    heartbeat_config: dict[str, Any] = Field(
        default_factory=lambda: {"interval": "5m", "target": "last"},
        sa_column=Column(JSON),
    )
    dispatch_config: dict[str, Any] = Field(
        default_factory=dict,
        sa_column=Column(JSON),
    )
    skills: list[Any] = Field(default_factory=list, sa_column=Column(JSON))
    skill_filter: list[str] | None = Field(default=None, sa_column=Column(JSON, nullable=True))
    cli_plugins: list[str] | None = Field(default=None, sa_column=Column(JSON, nullable=True))
    cli_skills: list[str] | None = Field(default=None, sa_column=Column(JSON, nullable=True))
    mcp_servers: list[str] | None = Field(default=None, sa_column=Column(JSON, nullable=True))
    scopes: list[str] = Field(default_factory=list, sa_column=Column(JSON))
    identity_md: str | None = None
    soul_md: str | None = None
    tools_md: str | None = None
    # heartbeat_md removed in migration 0125 — was never read by agents.
    # SOUL.md is the only file injected into Claude's --append-system-prompt.
    rules_md: str | None = None
    memory_md: str | None = Field(default=None, sa_column=Column(Text, nullable=True))
    # Workstream D — per-agent persona section injected at the top of
    # SOUL.md.j2. ~80-120 tokens of English character voice. NULL means
    # the template renders a generic fallback (for legacy agents); the
    # 9 personas in docs/superpowers/specs/2026-04-20-agent-personas-draft.md
    # are seeded by Migration 0085.
    soul_persona_md: str | None = Field(default=None, sa_column=Column(Text, nullable=True))

    # Phase 3 — Claude-Process Recycler (MEM-01) per-agent override.
    # NULL → follow global settings.agent_recycler_enabled (default True).
    # True/False → explicit per-agent enable/disable. Mirror of MEM-05 ACK-
    # timeout pattern (dispatch_config["ack_timeout_minutes"]) but as a
    # typed column rather than a JSON field. See ADR-024 + Migration 0090.
    recycler_enabled: bool | None = Field(
        default=None,
        sa_column=Column(Boolean(), nullable=True),
    )

    # Phase 8 — Deployer Resolution Auto-Promote Fix (BUG-01) per-agent override.
    # True (default) → existing single-step worker behaviour: posting a
    #   comment_type="resolution" auto-promotes in_progress→review (Path A in
    #   agent_comments.py:287; Path B in task_runner.py:771).
    # False → suppress BOTH auto-promote paths so the agent's multi-step
    #   lifecycle (deploy → verify → finalize) cannot be cut short by an
    #   intermediate "resolution"-shaped summary. The agent must explicitly
    #   PATCH status:review when truly done.
    # Set False on deployer rows by Migration 0092's data step. See
    # 08-CONTEXT.md decisions section + .planning/debug/deployer-task-early-review.md.
    auto_promote_on_resolution: bool = Field(
        default=True,
        sa_column=Column(
            Boolean(),
            nullable=False,
            server_default=text("true"),
        ),
    )

    # Status tracking
    last_seen_at: datetime | None = Field(
        default=None, sa_column=Column(DateTime(timezone=True), nullable=True)
    )
    last_task_activity_at: datetime | None = Field(
        default=None, sa_column=Column(DateTime(timezone=True), nullable=True)
    )
    # use_alter=True: breaks the FK cycle agents↔tasks for SQLAlchemy INSERT ordering
    current_task_id: uuid.UUID | None = Field(
        default=None,
        sa_column=Column(
            Uuid(as_uuid=True),
            ForeignKey("tasks.id", use_alter=True, name="fk_agents_current_task_id"),
            nullable=True,
        ),
    )

    # Runtime observability
    last_trigger_at: datetime | None = Field(
        default=None, sa_column=Column(DateTime(timezone=True), nullable=True)
    )
    last_dispatch_error: str | None = None
    run_state: str = Field(default="idle")  # idle | running | recovering | aborted | blocked
    operational_mode: str = Field(default="active")  # active | paused
    agent_runtime: str = Field(default="cli-bridge")  # cli-bridge | claude-code | manual | host (Phase 24 ADR-029)

    # Runtime & Model Management v1 (ADR-054): set by the runtime watcher when
    # the bound runtime's model changed while this agent was busy. The watcher's
    # sync pass restarts the agent container once it is idle, then clears this.
    pending_runtime_sync: bool = Field(
        default=False,
        sa_column=Column(Boolean, server_default=text("false"), nullable=False),
    )

    # CLI-Tool-Updates: set by the CLI update check when a newer CLI-tool image
    # was built for this agent's harness. The runtime watcher's recreate pass
    # force-recreates the container once the agent is idle (picking up the fresh
    # image), then clears this. Distinct from pending_runtime_sync, which is a
    # plain restart for a model change; a CLI update needs a full recreate.
    pending_recreate: bool = Field(
        default=False,
        sa_column=Column(Boolean, server_default=text("false"), nullable=False),
    )

    # Context-economy Stage 2 (Migration 0151): per-agent opt-in for the L1
    # Operating Card (backend/templates/CARD.md.j2, <=5.5KB) as a replacement
    # for the full SOUL.md --append-system-prompt. False by default — the
    # pilot (Sparky) is flipped via DB at deploy time, not by app code.
    # docker_agent_sync writes/removes claude-config/CARD.md based on this
    # flag; consumers (start-claude.sh, boss-host, omp-bridge) prefer
    # CARD.md over SOUL.md when it exists on disk.
    use_operating_card: bool = Field(
        default=False,
        sa_column=Column(Boolean, server_default=text("false"), nullable=False),
    )

    # Interaction Model 2.0 — pilot opt-in (Migration 0160). False by default;
    # flipped per-agent at deploy time. Gates: new_messages in the poll payload
    # (routers/agents.py), poll.sh's message-path, the auto-promote-on-resolution
    # shutoff in agent_comments.py/task_runner.py, and the Message-half of the
    # last_task_activity dual-read (app.services.messaging). See §8.1/§3.3.
    comm_v2: bool = Field(
        default=False,
        sa_column=Column(Boolean, server_default=text("false"), nullable=False),
    )

    # ADR-110 §4 (right hand): a sealed place reads through a fixed catalog,
    # leads its own chats and changes nothing by itself. Set ONLY when the
    # row is created (an existing place is never sealed afterwards: its
    # history would hold un-neutralised rows). A sealed row must have a
    # board, no Discord channel and a non-empty scope list within
    # scopes.SEALED_ALLOWED — enforced on every insert and update by the
    # mapper listeners below, so no write path can skip it. Migration 0232.
    sealed: bool = Field(
        default=False,
        sa_column=Column(Boolean, server_default=text("false"), nullable=False),
    )

    requires_git_workflow: bool = Field(default=True)
    # Split from the former single `language` field (Migration 0201): one
    # field can't steer both audiences without ambiguity — agent-to-agent
    # traffic (task comments, reflections, handoffs) was riding piggyback on
    # whatever the operator's language was, even though prompts/templates are
    # English throughout. Two fields, two audiences:
    # Short code, e.g. "en", "de". What the agent writes TO the operator:
    # `mc report`, `mc msg`, `mc ask`, chat replies. Default "en" for new
    # agents; the migration carried each existing agent's old `language`
    # value here so nobody's operator-facing language changed on cutover.
    operator_language: str = Field(default="en", max_length=16)
    # Short code, e.g. "en", "de". Agent-to-agent work: task comments,
    # reflections, handoffs, checklist items, deliverable text. Default "en"
    # fleet-wide (migration set every existing agent to "en" here regardless
    # of its old `language` value — the old German-everywhere behavior for
    # this half was the thing being cut over, not preserved).
    work_language: str = Field(default="en", max_length=16)

    # Analytics snapshots
    # None = unknown: the agent has not reported a context value for >= 3
    # heartbeats (scrape failed). A stale old value lies more convincingly
    # than a missing one (incident 10.09.2026: 100 % for hours).
    context_tokens: int | None = 0
    context_max: int = 150_000
    session_message_count: int = 0
    total_tasks_completed: int = 0
    total_compactions: int = 0

    created_at: datetime = Field(
        default_factory=utcnow,
        sa_column=Column(DateTime(timezone=True), server_default=text("NOW()")),
    )
    updated_at: datetime = Field(
        default_factory=utcnow,
        sa_column=Column(DateTime(timezone=True), server_default=text("NOW()"), onupdate=utcnow),
    )

    # ── Derived (NOT a column, no migration) ──────────────────────────────
    # Whether MC may switch this agent's runtime, answered by the SAME
    # function the switch endpoint guards with
    # (services/host_harness_adapter.runtime_switch_availability). Declared as
    # pydantic computed fields so EVERY serialisation of an Agent carries them
    # — GET /agents (list), GET /agents/{id} (detail), the model_dump()-based
    # POST/PATCH responses and the cli_terminal agent listings alike.
    #
    # This exists because the frontend used to re-derive the rule from a
    # hardcoded `harness === "hermes"`, which left Boss/grok/kimi showing
    # "RUNTIME LOCKED · HOST" long after the backend could switch them. The UI
    # must READ these fields, never re-implement them.
    #
    # The import is function-local on purpose: host_harness_adapter imports
    # this module at import time, so a module-level import would be circular.

    @computed_field  # type: ignore[prop-decorator]
    @property
    def runtime_switchable(self) -> bool:
        from app.services.host_harness_adapter import runtime_switch_availability

        return runtime_switch_availability(self)[0]

    @computed_field  # type: ignore[prop-decorator]
    @property
    def runtime_switch_blocked_reason(self) -> str | None:
        from app.services.host_harness_adapter import runtime_switch_availability

        return runtime_switch_availability(self)[1]

    # Chat over ACP (docs/specs/chat-over-acp.md): this agent has NO usable
    # TUI — the sessions chat is its only surface, and the frontend does not
    # even render the chat/terminal toggle.
    # Same construction and same reason as ``runtime_switchable`` above: the
    # rule lives ONCE in the function that the send path
    # (``agent_chat_input._target_kind``) also uses — the UI reads it, it
    # does not derive it anew.
    @computed_field  # type: ignore[prop-decorator]
    @property
    def headless_chat(self) -> bool:
        from app.services.acp_chat_transport import headless_chat_kind

        return headless_chat_kind(self) is not None

    # Spec A (task steps in the chat): this agent runs a task in a session of
    # its OWN, beside the chat — so the chat shows that task's steps itself.
    # The rule is the transcript adapter's (``find_task_session`` +
    # ``tasks_in_own_session``, asked at call time), the same one the chat's
    # task endpoints answer ``applies`` with; the UI reads this flag instead
    # of comparing harness names (PRINCIPLES §3.4, review MUST-1 on #937).
    @computed_field  # type: ignore[prop-decorator]
    @property
    def tasks_in_own_session(self) -> bool:
        from app.services.transcript_adapters import adapter_for

        adapter = adapter_for(self)
        return adapter.find_task_session is not None and adapter.tasks_in_own_session()

    # Chats slice S2 ("New chat"): can this agent hold a further chat? Same
    # rule the send path routes a chat by (``acp_chat_chats.resolve_chat``),
    # asked once here so the picker never re-derives it from harness names.
    @computed_field  # type: ignore[prop-decorator]
    @property
    def can_start_chat(self) -> bool:
        from app.services.acp_chat_chats import can_start_chat

        return can_start_chat(self)

    # One chat view: can a chat of the chat core begin with this agent? The
    # picker of "New chat" offers only these (acp_chat_chats.can_start_core_chat).
    @computed_field  # type: ignore[prop-decorator]
    @property
    def can_start_core_chat(self) -> bool:
        from app.services.acp_chat_chats import can_start_core_chat

        return can_start_core_chat(self)

    # ADR-106: what "+ New" means for this agent (``many`` / ``fresh`` /
    # ``one``), from the harness registry in ``acp_chat_chats``.
    @computed_field  # type: ignore[prop-decorator]
    @property
    def chat_mode(self) -> Literal["many", "fresh", "one"]:
        from app.services.acp_chat_chats import chat_mode

        return chat_mode(self)


@event.listens_for(Agent, "before_insert")
def _agent_fill_slug(mapper, connection, target: "Agent") -> None:
    """Populate the stable filesystem slug on insert (never on rename)."""
    if not target.slug and target.name:
        target.slug = target.name.lower().replace(" ", "-")


class SealedPlaceError(ValueError):
    """A write would break a sealed-place rule (ADR-110 §4). The app maps it
    to 422 (main.py); the message names the rule, never row data."""


def sealed_row_problems(agent: "Agent") -> list[str]:
    """What keeps ``agent`` from being a valid sealed row (empty = valid).

    The one place the sealed-row rules live; the create route answers 422
    with these before the listeners below would refuse the flush."""
    from app.scopes import SEALED_ALLOWED

    problems: list[str] = []
    if agent.board_id is None:
        problems.append("a sealed place needs a board")
    if agent.discord_channel_id:
        problems.append("a sealed place has no Discord channel")
    scopes = list(agent.scopes or [])
    if not scopes:
        problems.append("a sealed place needs an explicit, non-empty scope list")
    outside = sorted(s for s in scopes if s not in SEALED_ALLOWED)
    if outside:
        problems.append(f"scopes outside the sealed set: {', '.join(outside)}")
    return problems


def _refuse_invalid_sealed_row(agent: "Agent") -> None:
    if agent.sealed is not True and agent.sealed is not False:
        raise SealedPlaceError("sealed must be true or false")
    if agent.sealed:
        problems = sealed_row_problems(agent)
        if problems:
            raise SealedPlaceError("; ".join(problems))


@event.listens_for(Agent, "before_insert")
def _agent_sealed_on_insert(mapper, connection, target: "Agent") -> None:
    _refuse_invalid_sealed_row(target)


@event.listens_for(Agent, "before_update")
def _agent_sealed_on_update(mapper, connection, target: "Agent") -> None:
    from sqlalchemy import inspect as sa_inspect

    history = sa_inspect(target).attrs.sealed.history
    if history.has_changes() and target.sealed is True:
        # ADR-110 §4: sealing happens only at creation, never afterwards.
        raise SealedPlaceError("a place is sealed only when it is created")
    _refuse_invalid_sealed_row(target)


class AgentMetrics(SQLModel, table=True):
    __tablename__ = "agent_metrics"

    id: uuid.UUID = Field(default_factory=uuid.uuid4, primary_key=True)
    agent_id: uuid.UUID = Field(foreign_key="agents.id", index=True)

    # Time window
    period_start: datetime = Field(sa_column=Column(DateTime(timezone=True)))
    period_end: datetime = Field(sa_column=Column(DateTime(timezone=True)))

    # Productivity
    tasks_started: int = 0
    tasks_completed: int = 0
    comments_posted: int = 0

    # Stability
    context_tokens_avg: int = 0
    context_tokens_max: int = 0
    heartbeats_total: int = 0
    heartbeats_failed: int = 0
    errors_total: int = 0
    compactions: int = 0
    resets: int = 0

    # Timing
    avg_task_duration_minutes: int | None = None
    idle_minutes: int = 0

    # Model Usage Tracking (Theme 4: Wave 2)
    model_usage: dict | None = Field(
        default=None, sa_column=Column(JSON, nullable=True)
    )

    created_at: datetime = Field(
        default_factory=utcnow,
        sa_column=Column(DateTime(timezone=True), server_default=text("NOW()")),
    )
