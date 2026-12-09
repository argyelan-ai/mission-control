"""approvals.board_id nullable — group_gate approvals are board-free (ADR-075).

Groups (multi-agent group chat) deliberately hang off no board; their
gates (`action_type="group_gate"`) therefore need an approval without a
board_id. The global pending list (GET /approvals) still shows them;
board-scoped lists (GET /boards/{id}/approvals) simply do not include
them — exactly the intended semantics.

Revision ID: 0182
Revises: 0181_agent_groups
"""
import sqlalchemy as sa
from alembic import op

revision = "0182_approval_board_nullable"
down_revision = "0181_agent_groups"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.alter_column(
        "approvals", "board_id", existing_type=sa.Uuid(), nullable=True
    )


def downgrade() -> None:
    # The way back only works when no board-free approvals exist — those
    # would have to be deleted or assigned to a board first.
    op.alter_column(
        "approvals", "board_id", existing_type=sa.Uuid(), nullable=False
    )
