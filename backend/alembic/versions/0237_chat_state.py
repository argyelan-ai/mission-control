"""The state of a chat, kept by the server (ADR-117 §4).

- ``chat_sessions.journal_state``: what the lines of one session's journal say
  about what is open (turns, helpers, waiting messages, requests, settings);
- ``chats.state``: the chat's sessions put together, and ``chats.state_rev``,
  the number of the chat's change counter at its last real change.

NULL = no journal of this chat was read by the core: nothing is known. Both
schemas get the columns (the shadow of migration 0236). All of it follows from
the journals, so ``downgrade`` loses nothing that cannot be read again.

Revision ID: 0237_chat_state
Revises: 0236_chat_journal
"""
from __future__ import annotations

from alembic import op

revision = "0237_chat_state"
down_revision = "0236_chat_journal"
branch_labels = None
depends_on = None


def upgrade() -> None:
    for schema in ("public", "chat_shadow"):
        op.execute(f"ALTER TABLE {schema}.chats ADD COLUMN state JSONB, ADD COLUMN state_rev BIGINT")
        op.execute(f"ALTER TABLE {schema}.chat_sessions ADD COLUMN journal_state JSONB")


def downgrade() -> None:
    for schema in ("chat_shadow", "public"):
        op.execute(f"ALTER TABLE {schema}.chat_sessions DROP COLUMN journal_state")
        op.execute(f"ALTER TABLE {schema}.chats DROP COLUMN state_rev, DROP COLUMN state")
