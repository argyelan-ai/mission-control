"""Did the agent take the answer? (ADR-117 §5.1)

``chat_sent_answers.taken``: false until its program has said so. An answer
whose question expired without that never arrived.

Revision ID: 0240_chat_answer_taken
Revises: 0239_chat_words
"""
from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "0240_chat_answer_taken"
down_revision = "0239_chat_words"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("chat_sent_answers", sa.Column("taken", sa.Boolean(), nullable=False, server_default=sa.text("false")))


def downgrade() -> None:
    op.drop_column("chat_sent_answers", "taken")
