"""mc-node-agent push telemetry (fleet & recipes v2, phase 1).

Decision (operator, 30.08.2026): SSH pull telemetry only works with
pre-wired keys — a new user without SSH access never sees metrics.
Devices should instead register themselves (pairing code → token) and
push telemetry over HTTPS (routers/nodes.py). This migration lays the
foundation:

- `hosts` gets four columns for the agent channel: the token is stored
  ONLY as a sha256 hash (agent_token_hash), plus the last-seen time, the
  last telemetry snapshot (json — sa.JSON(), not jsonb) and the reported
  agent version.
- `host_pairing_codes` is a separate table instead of columns on `hosts`,
  because a code can exist BEFORE the host is created (host_id nullable —
  see models/host_pairing_code.py) and because codes themselves are
  short-lived (15-minute TTL, single use) — lifecycle semantics that do not
  belong on the long-lived hosts row.

Revision ID: 0185_node_agent_telemetry
Revises: 0184_group_archived_at
"""
import sqlalchemy as sa
from alembic import op

revision = "0185_node_agent_telemetry"
down_revision = "0184_group_archived_at"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("hosts", sa.Column("agent_token_hash", sa.String(length=64), nullable=True))
    op.add_column("hosts", sa.Column("agent_last_seen_at", sa.DateTime(timezone=True), nullable=True))
    op.add_column("hosts", sa.Column("agent_telemetry", sa.JSON(), nullable=True))
    op.add_column("hosts", sa.Column("agent_version", sa.String(length=32), nullable=True))

    op.create_table(
        "host_pairing_codes",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("code", sa.String(length=12), nullable=False),
        sa.Column("host_id", sa.Uuid(), nullable=True),
        sa.Column("display_name_hint", sa.String(length=128), nullable=True),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("used_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column(
            "created_at", sa.DateTime(timezone=True), server_default=sa.text("NOW()"), nullable=False
        ),
        sa.ForeignKeyConstraint(["host_id"], ["hosts.id"]),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index(
        "ix_host_pairing_codes_code", "host_pairing_codes", ["code"], unique=True
    )


def downgrade() -> None:
    op.drop_index("ix_host_pairing_codes_code", table_name="host_pairing_codes")
    op.drop_table("host_pairing_codes")

    op.drop_column("hosts", "agent_version")
    op.drop_column("hosts", "agent_telemetry")
    op.drop_column("hosts", "agent_last_seen_at")
    op.drop_column("hosts", "agent_token_hash")
