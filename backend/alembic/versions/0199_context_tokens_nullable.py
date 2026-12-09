"""agents.context_tokens nullable — NULL = context value unknown (10.09.2026).

Incident: the context scraper did not recognise the new status lines, the
heartbeat left out ``context_pct`` and the backend handler kept the last
value — the home page showed "100 % context reached" for hours.
From now on the heartbeat sets the value to NULL ("unknown") after three
reports without context; the frontend then shows "—" instead of a stale number.

Revision ID: 0199_context_tokens_nullable
Revises: 0198_heartbeat_signalled_cursor
"""
from alembic import op
import sqlalchemy as sa

revision = "0199_context_tokens_nullable"
down_revision = "0198_heartbeat_signalled_cursor"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.alter_column("agents", "context_tokens", existing_type=sa.Integer(), nullable=True)


def downgrade() -> None:
    op.execute("UPDATE agents SET context_tokens = 0 WHERE context_tokens IS NULL")
    op.alter_column("agents", "context_tokens", existing_type=sa.Integer(), nullable=False)
