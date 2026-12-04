"""Make groups archivable (ADR-075).

Operator finding 22.08.2026: "I have no way to delete the groups." There was
only an endpoint for removing MEMBERS — the group itself stayed in the list
forever.

Archiving is the reversible step: the group disappears from the list but
stays fully readable. Deliberately a separate timestamp field instead of
another value in `status`: the status describes what the ENGINE does
(running, waiting, done), the archive describes what the OPERATOR wants to
see. Two different questions — mixed into one column, an archived group
would have forgotten its outcome.

Revision ID: 0184_group_archived_at
Revises: 0183_group_speaker_timeout_900
"""
import sqlalchemy as sa
from alembic import op

revision = "0184_group_archived_at"
down_revision = "0183_group_speaker_timeout_900"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        "agent_groups",
        sa.Column("archived_at", sa.DateTime(timezone=True), nullable=True),
    )
    op.create_index(
        "ix_agent_groups_archived_at", "agent_groups", ["archived_at"], unique=False
    )


def downgrade() -> None:
    op.drop_index("ix_agent_groups_archived_at", table_name="agent_groups")
    op.drop_column("agent_groups", "archived_at")
