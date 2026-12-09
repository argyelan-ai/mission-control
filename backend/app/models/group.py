"""Groups — multi-agent group chat (V1).

A group = a Thread(kind="group") + this config row + members.
No messaging system of its own: the history lives as ordinary messages
on the thread, delivery runs over the existing AgentThreadCursor
(nudge+pull). The round engine (group_runner, PR B) calls no LLM itself —
moderation logic is code, the verdict comes from the lead agent as a normal
participant turn.

Field names of the loop concepts (budget, gates, circuit breaker) are
deliberately identical to models/loop.py — groups absorb loops in the long run
(plan decision 2026-08-20), same names keep the absorption cheap.
"""

import uuid
from datetime import datetime
from app.utils import utcnow

from sqlalchemy import (
    JSON,
    BigInteger,
    DateTime,
    ForeignKey,
    Text,
    UniqueConstraint,
    Uuid,
    text,
)
from sqlmodel import Column, Field, SQLModel

# State machine:
# draft → idle ⇄ running → waiting_gate → running → … → done | failed
#                    ↘ paused ↗ (operator or circuit breaker)
# idle = no rounds active (live behaviour: mentioned agents answer directly).
# There is deliberately NO mode field — the behaviour follows from the status
# (operator decision 2026-08-20: "no switch").
GROUP_STATUSES = ("draft", "idle", "running", "waiting_gate", "paused", "done", "failed")
TERMINAL_GROUP_STATUSES = ("done", "failed")
ACTIVE_GROUP_STATUSES = ("running", "waiting_gate")

GROUP_LIFECYCLES = ("one_shot", "standing")
GROUP_MEMBER_ROLES = ("lead", "critic", "member")
GROUP_ROUND_KINDS = ("autonomous", "live_impulse")

# Cap for the document snapshot per round (plan §4.4) — protects the DB from
# a lead that writes gigabytes into the result document.
DOC_SNAPSHOT_MAX_BYTES = 64 * 1024


class AgentGroup(SQLModel, table=True):
    __tablename__ = "agent_groups"
    __table_args__ = (
        # One group ↔ exactly one thread. Must be identical in migration 0181:
        # tests build the tables from the model, production from the
        # migration — only when both carry the same constraint does the
        # test check production behaviour (convention from models/thread.py).
        UniqueConstraint("thread_id", name="uq_agent_groups_thread_id"),
    )

    id: uuid.UUID = Field(default_factory=uuid.uuid4, primary_key=True)
    # ondelete=CASCADE: a group without its thread has no meaning —
    # the history IS the thread.
    thread_id: uuid.UUID = Field(
        sa_column=Column(
            Uuid, ForeignKey("threads.id", ondelete="CASCADE"), nullable=False, index=True
        )
    )
    name: str
    goal: str  # required — there is no group without a goal (422 in the router)
    lifecycle: str = "one_shot"  # one_shot | standing
    # The lead judges at the end of a round and maintains the result document.
    # SET NULL instead of CASCADE: if the group loses its lead (agent deleted),
    # it stays — the engine then pauses with the gate "choose a new lead".
    lead_agent_id: uuid.UUID | None = Field(
        default=None,
        sa_column=Column(
            Uuid, ForeignKey("agents.id", ondelete="SET NULL"), nullable=True
        ),
    )

    # ── Caps & gates (field names identical to models/loop.py) ─────────
    max_rounds: int = 3  # hard cap, required (critic decision: default 3)
    max_duration_minutes: int | None = None
    budget_usd: float | None = None  # soft brake at round boundaries (harvester lag!)
    budget_tokens: int | None = Field(
        default=None, sa_column=Column(BigInteger, nullable=True)
    )
    human_every_n_rounds: int = 0  # 0 = never
    pause_on_failed_rounds: int = 2  # circuit breaker
    operator_reports: bool = True

    # ── Group-specific ──────────────────────────────────────────────────
    # Late speakers are honestly skipped. 900 s instead of 600 (operator correction
    # 22.08.2026): local engines need a long time to the first token with long
    # context, and a group turn includes research and tool calls.
    # A cap that is too tight skips agents that are still thinking —
    # that costs the round a whole contribution, while waiting only costs time.
    speaker_timeout_seconds: int = 900
    live_max_turns_per_impulse: int = 2  # cap of the live reply chain (Hermes pattern)
    # Relative to ~/.mc/references/ — e.g. "groups/spark-comparison/result.md".
    result_doc_rel_path: str | None = None

    # ── Runtime state ───────────────────────────────────────────────────
    status: str = Field(default="draft", index=True)
    rounds_completed: int = 0
    consecutive_failed_rounds: int = 0
    current_round_no: int = 0
    last_error: str | None = None
    started_at: datetime | None = Field(
        default=None, sa_column=Column(DateTime(timezone=True), nullable=True)
    )
    finished_at: datetime | None = Field(
        default=None, sa_column=Column(DateTime(timezone=True), nullable=True)
    )
    # Archive ≠ status. `status` says what the engine does (running, waiting,
    # done); `archived_at` says what the operator still wants to see. Mixed into
    # one column, an archived group would have forgotten its outcome.
    archived_at: datetime | None = Field(
        default=None,
        sa_column=Column(DateTime(timezone=True), nullable=True, index=True),
    )
    created_at: datetime = Field(
        default_factory=utcnow,
        sa_column=Column(DateTime(timezone=True), server_default=text("NOW()")),
    )
    updated_at: datetime = Field(
        default_factory=utcnow,
        sa_column=Column(
            DateTime(timezone=True), server_default=text("NOW()"), onupdate=utcnow
        ),
    )


class GroupMember(SQLModel, table=True):
    __tablename__ = "group_members"

    # Composite PK (group_id, agent_id) — pattern AgentThreadCursor. Both
    # CASCADE: a membership without a group or without an agent is meaningless.
    group_id: uuid.UUID = Field(
        sa_column=Column(
            Uuid,
            ForeignKey("agent_groups.id", ondelete="CASCADE"),
            primary_key=True,
        )
    )
    agent_id: uuid.UUID = Field(
        sa_column=Column(
            Uuid, ForeignKey("agents.id", ondelete="CASCADE"), primary_key=True
        )
    )
    role: str = "member"  # lead | critic | member — only a prompt building block, not a permission model
    added_at: datetime = Field(
        default_factory=utcnow,
        sa_column=Column(DateTime(timezone=True), server_default=text("NOW()")),
    )


class GroupRound(SQLModel, table=True):
    __tablename__ = "group_rounds"

    id: uuid.UUID = Field(default_factory=uuid.uuid4, primary_key=True)
    group_id: uuid.UUID = Field(
        sa_column=Column(
            Uuid,
            ForeignKey("agent_groups.id", ondelete="CASCADE"),
            nullable=False,
            index=True,
        )
    )
    round_no: int
    kind: str = "autonomous"  # autonomous | live_impulse
    # seq of the brief system message. NULL until the brief is posted —
    # recovery anchor: commit round state → post_message → commit brief_seq
    # (crash in between: the tick adopts or re-posts, at-least-once).
    brief_seq: int | None = None
    # Speaker slugs frozen at round start (all members except the lead).
    # The tick removes whoever has answered (seq > brief_seq).
    pending_speakers: list[str] = Field(
        default_factory=list,
        sa_column=Column(JSON, nullable=False, server_default=text("'[]'")),
    )
    lead_prompt_seq: int | None = None
    # The operator's message that triggered a live impulse. SET NULL: the round
    # survives a deleted message (pattern Thread.task_id).
    trigger_message_id: uuid.UUID | None = Field(
        default=None,
        sa_column=Column(
            Uuid, ForeignKey("messages.id", ondelete="SET NULL"), nullable=True
        ),
    )
    # goal_reached | continue | continue_stale | all_passed | ask_operator |
    # failed | stopped. all_passed = silent round (all speakers passed,
    # the lead was not woken) — regular end, not a failed round.
    outcome: str | None = None
    report: str | None = None  # compact round report (brief history, pattern Loop)
    # Snapshot of the result document after the lead turn (cap 64 KB) —
    # version history for the UI without git machinery.
    doc_snapshot: str | None = Field(default=None, sa_column=Column(Text, nullable=True))
    tokens_used: int | None = Field(
        default=None, sa_column=Column(BigInteger, nullable=True)
    )
    cost_usd: float | None = None
    started_at: datetime | None = Field(
        default=None, sa_column=Column(DateTime(timezone=True), nullable=True)
    )
    finished_at: datetime | None = Field(
        default=None, sa_column=Column(DateTime(timezone=True), nullable=True)
    )
    created_at: datetime = Field(
        default_factory=utcnow,
        sa_column=Column(DateTime(timezone=True), server_default=text("NOW()")),
    )
