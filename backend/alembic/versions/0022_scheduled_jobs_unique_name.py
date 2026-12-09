"""scheduled_jobs_unique_name

Revision ID: 0022
Revises: 0021
Create Date: 2026-03-01

Clean up duplicates in scheduled_jobs + UNIQUE constraint on name.
"""
from alembic import op

revision = "0022"
down_revision = "0021"
branch_labels = None
depends_on = None


def upgrade() -> None:
    # Delete duplicates — keep the oldest entries (smallest created_at)
    op.execute("""
        DELETE FROM scheduled_jobs
        WHERE id NOT IN (
            SELECT DISTINCT ON (name) id
            FROM scheduled_jobs
            ORDER BY name, created_at ASC
        )
    """)
    # Add the UNIQUE constraint
    op.create_unique_constraint("uq_scheduled_jobs_name", "scheduled_jobs", ["name"])


def downgrade() -> None:
    op.drop_constraint("uq_scheduled_jobs_name", "scheduled_jobs", type_="unique")
