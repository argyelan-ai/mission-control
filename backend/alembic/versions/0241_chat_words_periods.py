"""MC remembers every time in which it kept the operator's words (ADR-117).

``chat_words_kept`` had one row, and it went when the chat core was switched
off: what an agent had written meanwhile, also without a record, counted as
"from before" afterwards. Now each time is a row that stays: ``ended_at`` and
``ended``, how long each journal was then.

Revision ID: 0241_chat_words_periods
Revises: 0240_chat_answer_taken
"""
from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "0241_chat_words_periods"
down_revision = "0240_chat_answer_taken"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("chat_words_kept", sa.Column("ended_at", sa.DateTime(timezone=True), nullable=True))
    op.add_column("chat_words_kept", sa.Column(
        "ended", sa.JSON().with_variant(sa.dialects.postgresql.JSONB(), "postgresql"), nullable=True))


def downgrade() -> None:
    # The older code knows one time, and it is the one that goes on.
    op.execute("DELETE FROM chat_words_kept WHERE id <> 1")
    op.drop_column("chat_words_kept", "ended")
    op.drop_column("chat_words_kept", "ended_at")
