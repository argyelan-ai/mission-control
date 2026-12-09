"""Loops — result-driven task loops (ADR-051, L1).

A loop is a meta controller over normal tasks: per round the loop runner
creates a perfectly normal parent task and lets the existing machinery
work (board lead orchestration, ACK, watchdog, review, approvals). The
runner only watches the outcome and decides:
continue / pause / escalate / done.

Deliberately NO own execution path (the workflow mistake is not repeated —
ADR-051 §guiding decision).
"""

import uuid
from datetime import datetime
from app.utils import utcnow

from sqlalchemy import JSON, DateTime, text
from sqlmodel import Column, Field, SQLModel

# Status machine:
# draft → running → waiting_gate → running → … → done | failed
#              ↘ paused ↗ (operator or circuit breaker)
LOOP_STATUSES = ("draft", "running", "waiting_gate", "paused", "done", "failed")
TERMINAL_LOOP_STATUSES = ("done", "failed")
ACTIVE_LOOP_STATUSES = ("running", "waiting_gate")

BACKLOG_SOURCES = ("markdown", "project", "tag", "open_ended")


class Loop(SQLModel, table=True):
    __tablename__ = "loops"

    id: uuid.UUID = Field(default_factory=uuid.uuid4, primary_key=True)
    board_id: uuid.UUID = Field(foreign_key="boards.id", index=True)
    project_id: uuid.UUID | None = Field(
        default=None, foreign_key="projects.id", nullable=True
    )
    name: str
    goal: str  # Markdown brief — goes into every round task
    backlog_source: str = "markdown"  # markdown|project|tag|open_ended
    backlog_md: str | None = None  # with source=markdown: the item list
    backlog_tag: str | None = None  # with source=tag (L2)
    round_brief: str | None = None  # optional extra template per round

    # ── Gates (operator's decision: default = only on problems/merges) ──
    human_every_n_rounds: int = 0  # 0 = never, 1 = every round
    pause_on_failed_rounds: int = 2  # Circuit-Breaker
    escalate_on: list | None = Field(
        default=None, sa_column=Column(JSON, nullable=True)
    )  # e.g. ["merge_decision", "scope_change", "destructive"]

    # ── Reporting (L2) ──────────────────────────────────────────────────
    # Channel-neutral since the OperatorReports adapter (2026-07-31, was
    # called telegram_reports): compact report after every round, wherever
    # the operator gets their reports.
    operator_reports: bool = True  # Opt-out

    # ── Stop conditions (L1: rounds + time; tokens/USD = L3) ───────────
    # L3: cost budget — checked at round boundaries (sum of the
    # model_usage_events of all round tasks; needs task attribution).
    budget_usd: float | None = None
    budget_tokens: int | None = None
    max_rounds: int = 10
    max_duration_minutes: int | None = None
    stop_on_backlog_empty: bool = True

    # ── Runtime state ───────────────────────────────────────────────────
    status: str = Field(default="draft", index=True)
    rounds_completed: int = 0
    consecutive_failed_rounds: int = 0
    current_round_no: int = 0
    current_task_id: uuid.UUID | None = Field(
        default=None, foreign_key="tasks.id", nullable=True
    )
    last_error: str | None = None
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
    updated_at: datetime = Field(
        default_factory=utcnow,
        sa_column=Column(DateTime(timezone=True), server_default=text("NOW()"), onupdate=utcnow),
    )


class LoopRound(SQLModel, table=True):
    __tablename__ = "loop_rounds"

    id: uuid.UUID = Field(default_factory=uuid.uuid4, primary_key=True)
    loop_id: uuid.UUID = Field(foreign_key="loops.id", index=True)
    round_no: int
    task_id: uuid.UUID | None = Field(
        default=None, foreign_key="tasks.id", nullable=True
    )
    outcome: str | None = None  # done | failed | aborted | stopped
    report: str | None = None  # kompakter Runden-Report (Pflicht-Disziplin)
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
