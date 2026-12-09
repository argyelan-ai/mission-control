"""threads.telegram_topic_id — 1:1 Telegram forum topic <-> MC thread

Revision ID: 0166_thread_telegram_topic_id
Revises: 0165_thread_agent_id
"""
import sqlalchemy as sa
from alembic import op

revision = "0166_thread_telegram_topic_id"
down_revision = "0165_thread_agent_id"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("threads", sa.Column("telegram_topic_id", sa.BigInteger(), nullable=True))
    # 1:1 — a Telegram topic hangs off exactly one thread. NULL stays free
    # (Postgres and SQLite both treat NULL under UNIQUE as distinct), so
    # threads without a topic (ran silently / General) are left untouched.
    op.create_unique_constraint(
        "uq_threads_telegram_topic_id", "threads", ["telegram_topic_id"]
    )


def downgrade() -> None:
    op.drop_constraint("uq_threads_telegram_topic_id", "threads", type_="unique")
    op.drop_column("threads", "telegram_topic_id")
