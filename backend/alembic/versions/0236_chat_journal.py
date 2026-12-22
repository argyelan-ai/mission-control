"""What the journal's ingester needs (ADR-117 §6), and its shadow schema.

Columns, all empty for what exists:

- ``chat_events.turn_id`` and ``native_ref``: the turn an entry belongs to and
  the harness's own id of it;
- ``chat_sessions.writer``: who writes this session's entries. NULL = the
  writers there were before, ``core`` = the ingester;
- ``chat_sessions.journal_offset`` / ``journal_n`` / ``journal_tail``: how far
  the ingester has read the session's journal: the byte behind the last line,
  that line's number, and a hash of the bytes before that place (a file that
  was replaced does not match any more). Written in the transaction of the
  entries, so both are there or neither.

**The shadow schema** ``chat_shadow`` holds the same three tables. With
``CHAT_CORE_MODE=shadow`` the ingester writes there, through the same write
function (it sets the search path of its transaction, see
``app/services/chat_core/shadow.py``); nothing reads it but the comparison.
A later migration that changes one of the three tables changes it in both
schemas (guard: ``test_chat_core_ingest.py``) until the shadow is dropped.

Way back: ``downgrade`` drops the schema with everything in it (a copy) and the
columns. No entry of the record is touched.

Revision ID: 0236_chat_journal
Revises: 0235_chat_entry_rev
"""
from __future__ import annotations

from alembic import op

revision = "0236_chat_journal"
down_revision = "0235_chat_entry_rev"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("LOCK TABLE chats, chat_sessions, chat_events IN ACCESS EXCLUSIVE MODE")
    op.execute(
        "ALTER TABLE chat_events ADD COLUMN turn_id VARCHAR(80), ADD COLUMN native_ref VARCHAR(200)"
    )
    op.execute(
        "ALTER TABLE chat_sessions "
        "ADD COLUMN writer VARCHAR(20), "
        "ADD COLUMN journal_offset BIGINT NOT NULL DEFAULT 0, "
        "ADD COLUMN journal_n BIGINT NOT NULL DEFAULT 0, "
        "ADD COLUMN journal_tail VARCHAR(64)"
    )
    op.execute("CREATE SCHEMA chat_shadow")
    for table in ("chats", "chat_sessions", "chat_events"):
        # Columns, defaults, keys and indexes; foreign keys and triggers are
        # not copied. The ones inside the copy are made below.
        op.execute(f"CREATE TABLE chat_shadow.{table} (LIKE public.{table} INCLUDING ALL)")
    op.execute(
        "ALTER TABLE chat_shadow.chat_sessions ADD FOREIGN KEY (chat_id) "
        "REFERENCES chat_shadow.chats (id) ON DELETE CASCADE"
    )
    op.execute(
        "ALTER TABLE chat_shadow.chat_events "
        "ADD FOREIGN KEY (chat_id) REFERENCES chat_shadow.chats (id) ON DELETE CASCADE, "
        "ADD FOREIGN KEY (session_id) REFERENCES chat_shadow.chat_sessions (id) ON DELETE CASCADE"
    )


def downgrade() -> None:
    op.execute("DROP SCHEMA chat_shadow CASCADE")
    for column in ("journal_tail", "journal_n", "journal_offset", "writer"):
        op.drop_column("chat_sessions", column)
    op.drop_column("chat_events", "native_ref")
    op.drop_column("chat_events", "turn_id")
