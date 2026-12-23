"""A chat whose entries are the chat core's (ADR-117 §10).

``chats.core_since``: from then on the core writes this chat into the record.
Empty for every chat that exists; nothing sets it yet. In both schemas,
because the shadow holds the same tables.

Revision ID: 0244_chat_core_since
Revises: 0243_chat_answer_checked
"""
from __future__ import annotations

from alembic import op

revision = "0244_chat_core_since"
down_revision = "0243_chat_answer_checked"
branch_labels = None
depends_on = None


def upgrade() -> None:
    for schema in ("public", "chat_shadow"):
        op.execute(f"ALTER TABLE {schema}.chats ADD COLUMN core_since TIMESTAMPTZ")


def downgrade() -> None:
    for schema in ("chat_shadow", "public"):
        op.execute(f"ALTER TABLE {schema}.chats DROP COLUMN core_since")
