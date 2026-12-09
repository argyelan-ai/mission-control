"""Interaction Model 2.0 — Thread, Message, AgentThreadCursor, UserThreadCursor.

Thread = a conversation container (per-task, side thread, or DM).
Message = a single entry in a thread's append-only log (seq unique per thread).
AgentThreadCursor = per-agent read/ack position within a thread, used by
the /me/poll-style delivery flow (mirrors AgentTaskCommentCursor's
composite-PK pattern).
UserThreadCursor = per-user read position within a thread, backing
`my_read_seq` in the user-side thread READ API (same composite-PK pattern).

See app.comm_constants for the canonical MESSAGE_TYPES/THREAD_KINDS/etc.
vocab — validated at the service layer (Task 3), not enforced here.
"""

import uuid
from datetime import datetime
from app.utils import utcnow

from sqlalchemy import (
    JSON,
    BigInteger,
    Boolean,
    DateTime,
    ForeignKey,
    Index,
    UniqueConstraint,
    Uuid,
    text,
)
from sqlmodel import Column, Field, SQLModel


class Thread(SQLModel, table=True):
    __tablename__ = "threads"
    __table_args__ = (
        # An agent has at most ONE DM thread with the operator. Partial,
        # so task/side threads (agent_id IS NULL) stay untouched.
        # Must be identical in migration 0165: tests build the tables from
        # this model, production from the migration — only when both carry the same
        # index does the test actually check production behaviour.
        Index(
            "uq_threads_dm_per_agent",
            "agent_id",
            unique=True,
            sqlite_where=text("kind = 'dm'"),
            postgresql_where=text("kind = 'dm'"),
        ),
        # 1:1 Telegram topic <-> thread. Must be identical in migration 0166:
        # tests build the tables from the model, production from the migration —
        # only when both carry the same constraint does the test check
        # production behaviour (the bug from PR #171). NULL is not a value in the
        # UNIQUE sense: any number of threads can stay without a topic.
        UniqueConstraint("telegram_topic_id", name="uq_threads_telegram_topic_id"),
        # 1:1 Slack thread <-> MC thread, same reasoning as above (model
        # and migration 0170 must carry the same constraint). Slack does not
        # make NULL unique itself — so several unmapped threads stay
        # allowed, just like with Telegram.
        UniqueConstraint("slack_thread_ts", name="uq_threads_slack_thread_ts"),
        # A task has at most ONE task thread. Partial (kind='task'),
        # so side threads of the same task stay untouched. Must be identical
        # in migration 0173 (same reasoning as above): a stale
        # task object made the dispatcher create a second thread on 2026-08-04
        # — the operator's message in the first one became invisible.
        Index(
            "uq_threads_task_per_task",
            "task_id",
            unique=True,
            sqlite_where=text("kind = 'task'"),
            postgresql_where=text("kind = 'task'"),
        ),
    )

    id: uuid.UUID = Field(default_factory=uuid.uuid4, primary_key=True)
    kind: str  # "task" | "side" | "dm" | "chat" | "group" | "session" (see comm_constants.THREAD_KINDS)
    # ondelete=SET NULL (mc-task-delete-guard): a thread survives its task's
    # deletion — same rationale as bench_entries.task_id — so a deleted task
    # never RESTRICTs against a thread that outlives it.
    task_id: uuid.UUID | None = Field(
        default=None,
        sa_column=Column(Uuid, ForeignKey("tasks.id", ondelete="SET NULL"), nullable=True, index=True),
    )
    project_id: uuid.UUID | None = Field(default=None, foreign_key="projects.id", nullable=True, index=True)
    # Conversation partner for kind="dm" (operator <-> this agent). For task/side
    # None — there participation follows from the assignment or a mention.
    # ondelete=CASCADE: a DM thread without its agent has no meaning.
    agent_id: uuid.UUID | None = Field(
        default=None,
        sa_column=Column(
            Uuid, ForeignKey("agents.id", ondelete="CASCADE"), nullable=True, index=True
        ),
    )
    # Telegram forum topic (message_thread_id) of this thread. NULL = none yet
    # (created lazily on the first message). The General topic has no
    # ID of its own — it stays NULL, its messages go without message_thread_id.
    telegram_topic_id: int | None = Field(
        default=None, sa_column=Column(BigInteger, nullable=True)
    )
    # Slack thread (`thread_ts`, e.g. "1753699200.001900") of this thread in the
    # default channel. NULL = none yet (created lazily on the first message).
    # The general chat (kind="dm") deliberately gets NO Slack thread of its own
    # — it writes into the channel itself, like the Telegram General topic.
    # Slack delivers the ts as a string; it looks like a number but is
    # not one (leading/trailing zeros carry meaning).
    slack_thread_ts: str | None = Field(default=None, nullable=True)
    title: str | None = None
    summary: str | None = None
    summary_through_seq: int | None = None
    created_at: datetime = Field(
        default_factory=utcnow,
        sa_column=Column(DateTime(timezone=True), server_default=text("NOW()")),
    )
    closed_at: datetime | None = Field(
        default=None, sa_column=Column(DateTime(timezone=True), nullable=True)
    )


class Message(SQLModel, table=True):
    __tablename__ = "messages"
    __table_args__ = (
        UniqueConstraint("thread_id", "seq", name="uq_messages_thread_seq"),
    )

    id: uuid.UUID = Field(default_factory=uuid.uuid4, primary_key=True)
    thread_id: uuid.UUID = Field(foreign_key="threads.id", index=True)
    seq: int
    sender_type: str  # "user" | "agent" | "system" (see comm_constants)
    sender_id: uuid.UUID | None = Field(default=None, foreign_key="agents.id", nullable=True)
    message_type: str  # "message" | "question" | "status" | "decision" | "system"
    body: str
    reply_to: uuid.UUID | None = Field(default=None, foreign_key="messages.id", nullable=True)
    mentions: list[str] = Field(
        default_factory=list,
        sa_column=Column(JSON, nullable=False, server_default=text("'[]'")),
    )
    # {"awaiting": bool, "to": str, "priority": str, "options": list[str]|None,
    #  "default": str|None, "deadline": iso|None}
    question_meta: dict | None = Field(default=None, sa_column=Column(JSON, nullable=True))
    # Written by an agent's chat session (session-role header), set by the
    # server only. The run's clocks leave it out: the chat answering the
    # operator is no sign of life of the run (round-3 re-review M1, migration 0223_message_from_chat).
    from_chat: bool = Field(
        default=False,
        sa_column=Column(Boolean, server_default=text("false"), nullable=False),
    )
    # Sender when sender_type == "session": a terminal session principal
    # (ADR-100 §6 rule 1) — never a row in `agents`, so not sender_id. Set by
    # the server from the token only (migration 0225_session_conversations).
    sender_session_id: uuid.UUID | None = Field(
        default=None, sa_column=Column(Uuid, nullable=True)
    )
    created_at: datetime = Field(
        default_factory=utcnow,
        sa_column=Column(DateTime(timezone=True), server_default=text("NOW()")),
    )


class AgentThreadCursor(SQLModel, table=True):
    __tablename__ = "agent_thread_cursor"

    agent_id: uuid.UUID = Field(foreign_key="agents.id", primary_key=True)
    thread_id: uuid.UUID = Field(foreign_key="threads.id", primary_key=True)
    last_delivered_seq: int = Field(default=0)
    last_acked_seq: int = Field(default=0)
    updated_at: datetime = Field(
        default_factory=utcnow,
        sa_column=Column(
            DateTime(timezone=True),
            server_default=text("CURRENT_TIMESTAMP"),
            onupdate=utcnow,
        ),
    )


class UserThreadCursor(SQLModel, table=True):
    __tablename__ = "user_thread_cursor"

    user_id: uuid.UUID = Field(foreign_key="users.id", primary_key=True)
    thread_id: uuid.UUID = Field(foreign_key="threads.id", primary_key=True)
    last_read_seq: int = Field(default=0)
    updated_at: datetime = Field(
        default_factory=utcnow,
        sa_column=Column(
            DateTime(timezone=True),
            server_default=text("CURRENT_TIMESTAMP"),
            onupdate=utcnow,
        ),
    )
