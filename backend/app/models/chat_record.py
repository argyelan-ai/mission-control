"""MC's own chat record (ADR-103, first slice of "chats instead of fixed agents").

Three additive tables:

- ``chats`` — the unit of work: title, pair (harness × runtime × model),
  owner, and — for chats imported from an existing agent — ``legacy_agent_id``.
- ``chat_sessions`` — one row per NATIVE session of one harness (one Claude
  Code / omp transcript file). The record of a chat runs through all of them.
- ``chat_events`` — the record itself: append-only, one row per event in the
  harness-neutral event format of ``services/transcript_chat.py`` (the dict
  goes into ``payload`` unchanged, apart from a size cap on tool results).

Nothing here drives an agent. Everything is behind ``settings.chat_record_enabled``
(default off); the way back is "flag off + truncate these three tables".
"""
from __future__ import annotations

import uuid
from datetime import datetime
from typing import Any

from sqlalchemy import JSON, BigInteger, Boolean, Column, DateTime, Index, Integer, SmallInteger, Text, UniqueConstraint, false, text
from sqlalchemy.dialects.postgresql import JSONB
from sqlmodel import Field, SQLModel

from app.utils import utcnow

#: JSON on SQLite (test lane), JSONB on Postgres — same as the migration.
JSONType = JSON().with_variant(JSONB(), "postgresql")


class Chat(SQLModel, table=True):
    __tablename__ = "chats"
    __table_args__ = (
        # One place belongs to one chat; the link stands only here.
        UniqueConstraint("place_id", name="uq_chats_place"),
        # One DEFAULT chat per agent (migration 0229; before: one chat per
        # agent) — the importer and the live sink route every session that no
        # other chat pinned into it, so it must never fork.
        Index(
            "uq_chats_agent_default",
            "legacy_agent_id",
            unique=True,
            postgresql_where=text("agent_default"),
            sqlite_where=text("agent_default"),
        ),
        # A native session belongs to at most one chat of an agent (S2).
        Index(
            "uq_chats_agent_native",
            "legacy_agent_id",
            "native_session_id",
            unique=True,
            postgresql_where=text("native_session_id IS NOT NULL"),
            sqlite_where=text("native_session_id IS NOT NULL"),
        ),
        Index("ix_chats_legacy_agent_id", "legacy_agent_id"),
        # The purge looks up soft-deleted chats by age (migration 0230).
        Index("ix_chats_deleted_at", "deleted_at"),
    )

    id: uuid.UUID = Field(default_factory=uuid.uuid4, primary_key=True)
    title: str = Field(max_length=200)
    owner_user_id: uuid.UUID | None = Field(default=None, foreign_key="users.id", nullable=True)
    project_id: uuid.UUID | None = Field(default=None, foreign_key="projects.id", nullable=True)
    #: The chat's own computer (ADR-121). None = it runs in its agent's
    #: container, as every chat did before.
    place_id: uuid.UUID | None = Field(
        default=None, foreign_key="places.id", nullable=True, ondelete="SET NULL"
    )
    workspace_path: str | None = None
    harness: str | None = Field(default=None, max_length=40)
    runtime_id: uuid.UUID | None = Field(default=None, foreign_key="runtimes.id", nullable=True)
    model: str | None = Field(default=None, max_length=200)
    permission_level: str | None = Field(default=None, max_length=40)
    pinned: bool = False
    legacy_agent_id: uuid.UUID | None = Field(default=None, foreign_key="agents.id", nullable=True)
    #: The agent's own chat (the importer's "one chat per agent"): it takes
    #: every native session no other chat of the agent pinned. Further chats
    #: on the same agent (S2, "many chats per harness") have ``False``.
    agent_default: bool = Field(
        default=False, sa_column=Column(Boolean, nullable=False, server_default=false())
    )
    #: The native session this chat drives (S2). Claude Code: chosen by MC
    #: at creation (``claude --session-id``). omp: set once ACP
    #: ``session/new`` returned it. ``None`` on default chats and on chats
    #: whose first session has not started yet.
    native_session_id: str | None = Field(default=None, max_length=200)
    #: Next free ``chat_events.seq`` and ``chat_events.rev``. Both move only
    #: in ``services/chat_core/write.py``, under this row's lock.
    next_seq: int = Field(default=1, sa_column=Column(BigInteger, nullable=False, server_default="1"))
    next_rev: int = Field(default=1, sa_column=Column(BigInteger, nullable=False, server_default="1"))
    #: The rev of the last change that no entry carries: entries deleted,
    #: moved away, hidden or shown again by a clear. A reader that holds an
    #: older rev must load the history again (0 = never happened).
    reset_rev: int = Field(default=0, sa_column=Column(BigInteger, nullable=False, server_default="0"))
    #: What works, what waits, what is known (``chat_core/state.py``), from the
    #: chat's journals. ``None`` = no journal was read. ``state_rev``: the
    #: number of the change counter at its last real change.
    state: dict[str, Any] | None = Field(default=None, sa_column=Column(JSONType, nullable=True))
    state_rev: int | None = Field(default=None, sa_column=Column(BigInteger, nullable=True))
    #: Since when the chat core writes this chat into the record
    #: (``chat_core/home.py``). ``None`` = today's writers do.
    core_since: datetime | None = Field(default=None, sa_column=Column(DateTime(timezone=True), nullable=True))
    last_activity_at: datetime | None = Field(
        default=None, sa_column=Column(DateTime(timezone=True), nullable=True)
    )
    archived_at: datetime | None = Field(
        default=None, sa_column=Column(DateTime(timezone=True), nullable=True)
    )
    #: Deleted from the chat list (migration 0230): hidden from the list,
    #: search and history; ``POST …/restore`` brings it back until the purge
    #: (30 days, or a second explicit ``DELETE …?purge=true``). Set together
    #: with ``archived_at`` (same instant) so every "archived chats stay
    #: quiet" guard holds for a deleted chat too.
    deleted_at: datetime | None = Field(
        default=None, sa_column=Column(DateTime(timezone=True), nullable=True)
    )
    #: The purge ran: events gone, title blanked. The row stays as a
    #: tombstone so its native session(s) stay routed here and the importer
    #: never re-imports them into the agent's default chat. No undo.
    purged_at: datetime | None = Field(
        default=None, sa_column=Column(DateTime(timezone=True), nullable=True)
    )
    #: The history was cleared ("Verlauf leeren", migration 0230): list,
    #: history and search show only events after this instant, and an event
    #: from before it is never written again (a re-import after the purge).
    #: Undo sets it back. The agent's files and memory are not touched. The
    #: purge removes the events before it 30 days later.
    cleared_at: datetime | None = Field(
        default=None, sa_column=Column(DateTime(timezone=True), nullable=True)
    )
    created_at: datetime = Field(
        default_factory=utcnow,
        sa_column=Column(DateTime(timezone=True), server_default=text("CURRENT_TIMESTAMP")),
    )


class ChatSession(SQLModel, table=True):
    __tablename__ = "chat_sessions"
    __table_args__ = (
        UniqueConstraint("chat_id", "native_session_id", name="uq_chat_sessions_native"),
    )

    id: uuid.UUID = Field(default_factory=uuid.uuid4, primary_key=True)
    chat_id: uuid.UUID = Field(foreign_key="chats.id", index=True, ondelete="CASCADE")
    harness: str | None = Field(default=None, max_length=40)
    runtime_id: uuid.UUID | None = Field(default=None, foreign_key="runtimes.id", nullable=True)
    model: str | None = Field(default=None, max_length=200)
    #: ``container`` / ``host``.
    place: str | None = Field(default=None, max_length=20)
    native_session_id: str = Field(max_length=200)
    transcript_path: str | None = Field(default=None, sa_column=Column(Text, nullable=True))
    cwd: str | None = Field(default=None, sa_column=Column(Text, nullable=True))
    #: Bytes of the native file already read into the record (importer) — a
    #: file that has not grown since is skipped on the next run.
    imported_bytes: int = Field(default=0, sa_column=Column(BigInteger, nullable=False, server_default="0"))
    #: The last import of this file failed: the error class (no message — it
    #: can quote file content), the file size it failed at, and when. A file
    #: that has not changed since is not read again; the read API shows the
    #: mark ("record incomplete") instead of a silent gap.
    last_error: str | None = Field(default=None, max_length=200)
    failed_bytes: int = Field(default=0, sa_column=Column(BigInteger, nullable=False, server_default="0"))
    last_error_at: datetime | None = Field(
        default=None, sa_column=Column(DateTime(timezone=True), nullable=True)
    )
    #: Who writes this session's entries: ``None`` = the import, the live sink
    #: and the follower; ``core`` = the journal's ingester (ADR-117 §6). Read
    #: under the chat's lock at every write.
    writer: str | None = Field(default=None, max_length=20)
    #: How far the ingester has read the journal: the byte behind the last
    #: line, that line's ``n``, and a hash of the bytes before that place.
    journal_offset: int = Field(default=0, sa_column=Column(BigInteger, nullable=False, server_default="0"))
    journal_n: int = Field(default=0, sa_column=Column(BigInteger, nullable=False, server_default="0"))
    journal_tail: str | None = Field(default=None, max_length=64)
    #: What this journal says is open, and its settings (``chat_core/state.py``).
    journal_state: dict[str, Any] | None = Field(default=None, sa_column=Column(JSONType, nullable=True))
    #: How long the journal was when MC first looked at it while it kept the
    #: operator's words, and since when it did (``chat_core/words.py``).
    words_from: int | None = Field(default=None, sa_column=Column(BigInteger, nullable=True))
    words_since: datetime | None = Field(default=None, sa_column=Column(DateTime(timezone=True), nullable=True))
    started_at: datetime | None = Field(
        default=None, sa_column=Column(DateTime(timezone=True), nullable=True)
    )
    ended_at: datetime | None = Field(
        default=None, sa_column=Column(DateTime(timezone=True), nullable=True)
    )
    end_reason: str | None = Field(default=None, max_length=40)
    created_at: datetime = Field(
        default_factory=utcnow,
        sa_column=Column(DateTime(timezone=True), server_default=text("CURRENT_TIMESTAMP")),
    )


class ChatEvent(SQLModel, table=True):
    __tablename__ = "chat_events"
    __table_args__ = (
        UniqueConstraint("chat_id", "seq", name="uq_chat_events_seq"),
        UniqueConstraint("chat_id", "rev", name="uq_chat_events_rev"),
        # The dedupe key: the importer and the live tailer derive the same
        # key for the same event, so a re-run or an overlap never doubles it.
        UniqueConstraint("chat_id", "source_key", name="uq_chat_events_source"),
        Index("ix_chat_events_chat_order", "chat_id", "ts", "seq"),
    )

    id: uuid.UUID = Field(default_factory=uuid.uuid4, primary_key=True)
    chat_id: uuid.UUID = Field(foreign_key="chats.id", ondelete="CASCADE")
    session_id: uuid.UUID = Field(foreign_key="chat_sessions.id", index=True, ondelete="CASCADE")
    #: Import order, given once. The place in the chat is ``(ts, seq)``.
    seq: int = Field(sa_column=Column(BigInteger, nullable=False))
    #: The chat's change counter at this row's last write (insert or update):
    #: "what changed since rev N", never a position. Given only by
    #: ``services/chat_core/write.py``.
    rev: int = Field(sa_column=Column(BigInteger, nullable=False))
    source_key: str = Field(max_length=300)
    ts: datetime | None = Field(default=None, sa_column=Column(DateTime(timezone=True), nullable=True))
    kind: str = Field(max_length=40)
    role: str | None = Field(default=None, max_length=20)
    payload: dict[str, Any] = Field(default_factory=dict, sa_column=Column(JSONType, nullable=False))
    #: The turn this entry belongs to, and the harness's own id of it (both
    #: only from the journal; no id = no fork and no rewind at this entry).
    turn_id: str | None = Field(default=None, max_length=80)
    native_ref: str | None = Field(default=None, max_length=200)
    #: Plain text for search (message / thinking text, tool title, command).
    search_text: str | None = Field(default=None, sa_column=Column(Text, nullable=True))
    payload_bytes: int = Field(default=0, sa_column=Column(Integer, nullable=False, server_default="0"))
    #: sha256 of the stored JSON — a re-read event with the same hash is not
    #: written again (no rewrite, no new seq).
    payload_hash: str | None = Field(default=None, max_length=64)
    created_at: datetime = Field(
        default_factory=utcnow,
        sa_column=Column(DateTime(timezone=True), server_default=text("CURRENT_TIMESTAMP")),
    )


class ChatSentMessage(SQLModel, table=True):
    """What MC sent to a chat (ADR-117 §5.1, ``services/chat_messages.py``)."""

    __tablename__ = "chat_sent_messages"
    __table_args__ = (UniqueConstraint("chat_id", "message_id", name="uq_chat_sent_messages_id"),)

    id: uuid.UUID = Field(default_factory=uuid.uuid4, primary_key=True)
    chat_id: uuid.UUID = Field(foreign_key="chats.id", ondelete="CASCADE")
    #: The sender's id: one id is one message.
    message_id: str = Field(max_length=64)
    #: The words as they were typed, without the lines MC adds for files.
    text: str = Field(sa_column=Column(Text, nullable=False))
    #: ``[{id, name, size, mime}]``
    attachments: list[dict[str, Any]] = Field(default_factory=list, sa_column=Column(JSONType, nullable=False))
    origin: str | None = Field(default=None, max_length=20)
    user_id: uuid.UUID | None = Field(default=None, foreign_key="users.id", nullable=True, ondelete="SET NULL")
    #: What became of it; ``None`` = stored, nobody has said anything yet. The
    #: last word of the chat's program, so ``starting`` stays when its turn has
    #: begun: that is told by the entry ``msg:<id>`` (``chat_messages.has_entry``).
    state: str | None = Field(default=None, max_length=20)
    reason: str | None = Field(default=None, max_length=40)
    attempt: int = Field(default=1, sa_column=Column(Integer, nullable=False, server_default="1"))
    #: The program it was last given to confirms a message by its id. Without
    #: that nobody can say later that it never arrived.
    ids_confirmed: bool = Field(default=False, sa_column=Column(Boolean, nullable=False, server_default=false()))
    #: A chat with a place of its own (ADR-121): when MC last began to hand
    #: this attempt over (``chat_messages._ready_to_go``), ``None`` = never
    #: tried. Only such a message is certainly not in a place that sleeps.
    #: Chats without a place leave it NULL, and nothing reads it there.
    handed_at: datetime | None = Field(default=None, sa_column=Column(DateTime(timezone=True), nullable=True))
    #: ``/new``: the chat it opened.
    new_chat_id: uuid.UUID | None = Field(default=None, foreign_key="chats.id", nullable=True, ondelete="SET NULL")
    accepted_at: datetime = Field(sa_column=Column(DateTime(timezone=True), nullable=False))
    #: When it was last given to the agent. A hair later than ``accepted_at``
    #: in the first attempt = the same id was sent once more.
    asked_at: datetime = Field(sa_column=Column(DateTime(timezone=True), nullable=False))


class ChatSentAnswer(SQLModel, table=True):
    """What the operator answered to a request (``chat_core/words.py``)."""

    __tablename__ = "chat_sent_answers"
    __table_args__ = (Index("ix_chat_sent_answers_request", "chat_id", "request_key"),)

    id: uuid.UUID = Field(default_factory=uuid.uuid4, primary_key=True)
    chat_id: uuid.UUID = Field(foreign_key="chats.id", ondelete="CASCADE")
    request_key: str = Field(max_length=300)
    #: ``accept`` · ``decline`` · ``cancel``
    action: str = Field(max_length=20)
    content: dict[str, Any] | None = Field(default=None, sa_column=Column(JSONType, nullable=True))
    #: The question with its choices, as it stood in the chat at that moment.
    asked: dict[str, Any] | None = Field(default=None, sa_column=Column(JSONType, nullable=True))
    #: The view said which question it showed, and it was this one.
    checked: bool = Field(default=False, sa_column=Column(Boolean, nullable=False, server_default=false()))
    #: The agent's program said that it took it.
    taken: bool = Field(default=False, sa_column=Column(Boolean, nullable=False, server_default=false()))
    at: datetime = Field(sa_column=Column(DateTime(timezone=True), nullable=False))


class ChatWordsKept(SQLModel, table=True):
    """A time in which MC writes down what the operator sends: one row from
    each switching on of the chat core to its switching off. They stay.

    ``journals``: how each journal was at its beginning, ``{Source.name:
    {bytes, sums}}`` (``chat_core/journal.py``, ``OldPart``); ``ended``: how
    long at its end. ``null`` instead = it was there and could not be read,
    so nobody knows what in it is old."""

    __tablename__ = "chat_words_kept"

    id: int = Field(default=1, sa_column=Column(SmallInteger, primary_key=True, autoincrement=False))
    since: datetime = Field(sa_column=Column(DateTime(timezone=True), nullable=False))
    journals: dict[str, Any] = Field(default_factory=dict, sa_column=Column(JSONType, nullable=False))
    ended_at: datetime | None = Field(default=None, sa_column=Column(DateTime(timezone=True), nullable=True))
    ended: dict[str, Any] | None = Field(default=None, sa_column=Column(JSONType, nullable=True))


class ChatMove(SQLModel, table=True):
    """One move of a chat between today's record and the chat core's, with its
    numbers (``services/chat_core/handover.py``)."""

    __tablename__ = "chat_moves"
    __table_args__ = (Index("ix_chat_moves_chat_at", "chat_id", "at"),)

    id: uuid.UUID = Field(default_factory=uuid.uuid4, primary_key=True)
    chat_id: uuid.UUID = Field(foreign_key="chats.id", ondelete="CASCADE")
    #: ``there``, ``back``, or ``session``: one that began after the move.
    direction: str = Field(max_length=20)
    at: datetime = Field(sa_column=Column(DateTime(timezone=True), nullable=False))
    counts: dict[str, Any] = Field(default_factory=dict, sa_column=Column(JSONType, nullable=False))
    #: Of each session that moved there: how long today's copy was then, and
    #: its keys (``Cut.fingerprint``). The way back sees by it whether the
    #: copy still has the ids the chat showed.
    copies: dict[str, Any] = Field(default_factory=dict, sa_column=Column(JSONType, nullable=False))


class ChatSetAside(SQLModel, table=True):
    """A row of ``chat_events`` that a move took out of sight, as it was. What
    a person deletes goes here too."""

    __tablename__ = "chat_set_aside"
    __table_args__ = (Index("ix_chat_set_aside_chat_key", "chat_id", "source_key"),)

    move_id: uuid.UUID = Field(foreign_key="chat_moves.id", ondelete="CASCADE", primary_key=True)
    id: uuid.UUID = Field(primary_key=True)
    chat_id: uuid.UUID = Field(foreign_key="chats.id", ondelete="CASCADE")
    session_id: uuid.UUID
    seq: int = Field(sa_column=Column(BigInteger, nullable=False))
    rev: int = Field(sa_column=Column(BigInteger, nullable=False))
    source_key: str = Field(max_length=300)
    ts: datetime | None = Field(default=None, sa_column=Column(DateTime(timezone=True), nullable=True))
    kind: str = Field(max_length=40)
    role: str | None = Field(default=None, max_length=20)
    payload: dict[str, Any] = Field(default_factory=dict, sa_column=Column(JSONType, nullable=False))
    turn_id: str | None = Field(default=None, max_length=80)
    native_ref: str | None = Field(default=None, max_length=200)
    search_text: str | None = Field(default=None, sa_column=Column(Text, nullable=True))
    payload_bytes: int = Field(default=0, sa_column=Column(Integer, nullable=False, server_default="0"))
    payload_hash: str | None = Field(default=None, max_length=64)
    created_at: datetime = Field(sa_column=Column(DateTime(timezone=True), nullable=False))


class ChatStop(SQLModel, table=True):
    """A stop that a client gave an id (``services/chat_stops.py``)."""

    __tablename__ = "chat_stops"
    __table_args__ = (Index("ix_chat_stops_at", "at"),)

    chat_id: uuid.UUID = Field(foreign_key="chats.id", ondelete="CASCADE", primary_key=True)
    stop_id: uuid.UUID = Field(primary_key=True)
    at: datetime = Field(sa_column=Column(DateTime(timezone=True), nullable=False))
    #: What the first request was told; ``None`` = not known (yet).
    answer: dict[str, Any] | None = Field(default=None, sa_column=Column(JSONType, nullable=True))
