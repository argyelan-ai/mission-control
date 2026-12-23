"""Whose words an entry has (ADR-117 §5.1).

- ``chat_sent_answers``: what the operator answered, and to which question,
  written by MC before it goes out, like ``chat_sent_messages``;
- ``chat_words_kept``: one row, since when MC has been keeping both, and how
  long each journal was at that moment. It goes when the chat core is
  switched off;
- ``chat_sessions.words_from`` / ``words_since``: that length for the
  session's journal, 0 once it was written anew. What stands before it is
  from before; what stands behind it is not, whatever its time says.

Revision ID: 0239_chat_words
Revises: 0238_chat_sent_messages
"""
from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "0239_chat_words"
down_revision = "0238_chat_sent_messages"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "chat_sent_answers",
        sa.Column("id", sa.Uuid(), primary_key=True),
        sa.Column("chat_id", sa.Uuid(), sa.ForeignKey("chats.id", ondelete="CASCADE"), nullable=False),
        sa.Column("request_key", sa.String(300), nullable=False),
        sa.Column("action", sa.String(20), nullable=False),
        sa.Column("content", sa.JSON().with_variant(sa.dialects.postgresql.JSONB(), "postgresql"), nullable=True),
        sa.Column("asked", sa.JSON().with_variant(sa.dialects.postgresql.JSONB(), "postgresql"), nullable=True),
        sa.Column("at", sa.DateTime(timezone=True), nullable=False),
    )
    op.create_index("ix_chat_sent_answers_request", "chat_sent_answers", ["chat_id", "request_key"])
    op.create_table(
        "chat_words_kept",
        sa.Column("id", sa.SmallInteger(), primary_key=True, autoincrement=False),
        sa.Column("since", sa.DateTime(timezone=True), nullable=False),
        sa.Column("journals", sa.JSON().with_variant(sa.dialects.postgresql.JSONB(), "postgresql"), nullable=False),
    )
    for schema in ("public", "chat_shadow"):
        op.execute(f"ALTER TABLE {schema}.chat_sessions ADD COLUMN words_from BIGINT, ADD COLUMN words_since TIMESTAMPTZ")


def downgrade() -> None:
    for schema in ("chat_shadow", "public"):
        op.execute(f"ALTER TABLE {schema}.chat_sessions DROP COLUMN words_since, DROP COLUMN words_from")
    op.drop_table("chat_words_kept")
    op.drop_table("chat_sent_answers")
