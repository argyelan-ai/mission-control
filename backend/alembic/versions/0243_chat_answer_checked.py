"""Did the view say which question it showed? (ADR-117 §5.1)

``chat_sent_answers.checked``: the answer came with the fingerprint of the
question, and it was the one in the chat. Today's view sends none.

Revision ID: 0243_chat_answer_checked
Revises: 0242_chat_stops
"""
from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "0243_chat_answer_checked"
down_revision = "0242_chat_stops"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("chat_sent_answers", sa.Column("checked", sa.Boolean(), nullable=False, server_default=sa.text("false")))


def downgrade() -> None:
    op.drop_column("chat_sent_answers", "checked")
