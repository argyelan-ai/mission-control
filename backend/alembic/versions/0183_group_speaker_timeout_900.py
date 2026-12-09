"""Group turn timeout 600 → 900 seconds (group chat course change, ADR-075).

Operator finding 22.08.2026: local engines take a long time to the first
token with long context, and a group turn includes research and tool calls.
A cap that is too tight skips agents that are still thinking — that costs
the round a whole contribution, waiting only costs time.

Existing groups are moved along, BUT only those that sit exactly on the old
default 600. An operator who deliberately set their own value
(e.g. 300 or 1200) keeps it — their configuration is not overwritten.

Revision ID: 0183_group_speaker_timeout_900
Revises: 0182_approval_board_nullable
"""
import sqlalchemy as sa
from alembic import op

revision = "0183_group_speaker_timeout_900"
down_revision = "0182_approval_board_nullable"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.alter_column(
        "agent_groups",
        "speaker_timeout_seconds",
        existing_type=sa.Integer(),
        existing_nullable=False,
        server_default="900",
    )
    op.execute(
        "UPDATE agent_groups SET speaker_timeout_seconds = 900 "
        "WHERE speaker_timeout_seconds = 600"
    )


def downgrade() -> None:
    op.alter_column(
        "agent_groups",
        "speaker_timeout_seconds",
        existing_type=sa.Integer(),
        existing_nullable=False,
        server_default="600",
    )
    op.execute(
        "UPDATE agent_groups SET speaker_timeout_seconds = 600 "
        "WHERE speaker_timeout_seconds = 900"
    )
