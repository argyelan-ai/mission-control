"""tasks.repo_id — registry repo choice for ad-hoc tasks (ADR-052).

The task form now picks repos uniformly from the repo registry (ADR-050)
instead of the binary use_separate_repo toggle. For tasks without a
project, repo_id decides which repo is cloned and whose working rules
flow into the dispatch directive.

Revision ID: 0139
Revises: 0138
"""
import sqlalchemy as sa
from alembic import op

revision = "0139"
down_revision = "0138"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("tasks", sa.Column("repo_id", sa.Uuid(), nullable=True))
    op.create_index("ix_tasks_repo_id", "tasks", ["repo_id"])
    op.create_foreign_key("fk_tasks_repo_id", "tasks", "repos", ["repo_id"], ["id"])


def downgrade() -> None:
    op.drop_constraint("fk_tasks_repo_id", "tasks", type_="foreignkey")
    op.drop_index("ix_tasks_repo_id", table_name="tasks")
    op.drop_column("tasks", "repo_id")
