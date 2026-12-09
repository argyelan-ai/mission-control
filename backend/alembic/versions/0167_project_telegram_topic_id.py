"""projects.telegram_topic_id — ONE Telegram topic per project

The operator's rule: a project gets ONE topic in which all its tasks talk.
threads.telegram_topic_id is unique, so several task threads could not share
an ID there — that is why the shared ID hangs off the project.

Revision ID: 0167_project_telegram_topic_id
Revises: 0166_thread_telegram_topic_id
"""
import sqlalchemy as sa
from alembic import op

revision = "0167_project_telegram_topic_id"
down_revision = "0166_thread_telegram_topic_id"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("projects", sa.Column("telegram_topic_id", sa.BigInteger(), nullable=True))
    # 1:1 — a Telegram topic hangs off exactly one project. NULL stays free
    # (Postgres and SQLite both treat NULL under UNIQUE as distinct), so
    # projects without a topic are left untouched.
    op.create_unique_constraint(
        "uq_projects_telegram_topic_id", "projects", ["telegram_topic_id"]
    )


def downgrade() -> None:
    op.drop_constraint("uq_projects_telegram_topic_id", "projects", type_="unique")
    op.drop_column("projects", "telegram_topic_id")
