"""A stop with an id is carried out once (ADR-117 §8).

``chat_stops``: written before the chat's program is asked, with its answer
afterwards. The same id again gets that answer and stops nothing. Kept for a
day.

Revision ID: 0242_chat_stops
Revises: 0241_chat_words_periods
"""
from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "0242_chat_stops"
down_revision = "0241_chat_words_periods"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "chat_stops",
        sa.Column("chat_id", sa.Uuid(), sa.ForeignKey("chats.id", ondelete="CASCADE"), primary_key=True),
        sa.Column("stop_id", sa.Uuid(), primary_key=True),
        sa.Column("at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("answer", sa.JSON().with_variant(sa.dialects.postgresql.JSONB(), "postgresql"), nullable=True),
    )
    op.create_index("ix_chat_stops_at", "chat_stops", ["at"])


def downgrade() -> None:
    op.drop_table("chat_stops")
