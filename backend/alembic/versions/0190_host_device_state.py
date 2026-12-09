"""Device control — desired/actual state on the host (contract 01.09.2026).

Decision (operator, 01.09.2026): MC users should set GPU mode and hardening
of their DGX Spark boxes from the UI. The node-agent has no inbound channel
(it only talks outward, heartbeat every 15 s) — hence desired state instead
of a remote command: MC stores here how the device should look, the agent
picks it up with the heartbeat and reports the actual state back.

Three columns instead of one:
- `agent_desired_state` is the desired side and is written ONLY by the
  operator (set endpoint, admin-only),
- `agent_device_state` is the actual side and is written ONLY by the device.
  A shared field would have overwritten the wish on every heartbeat.
- `agent_device_state_updated_at` separate from `agent_last_seen_at`, because
  an OLD agent does heartbeat (last_seen fresh) but never reports an actual
  state — only with its own timestamp can the status light tell "freshly
  reported" from "alive, but reports nothing".

sa.JSON() (not jsonb), like 0185/0186 — same table, same pattern.
All columns nullable: existing hosts stay valid unchanged, and
"no desired state set" is the normal case (= the device is not controlled).

Revision ID: 0190_host_device_state
Revises: 0189_runtime_hosts_topology
"""
import sqlalchemy as sa
from alembic import op

revision = "0190_host_device_state"
down_revision = "0189_runtime_hosts_topology"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("hosts", sa.Column("agent_desired_state", sa.JSON(), nullable=True))
    op.add_column("hosts", sa.Column("agent_device_state", sa.JSON(), nullable=True))
    op.add_column(
        "hosts",
        sa.Column("agent_device_state_updated_at", sa.DateTime(timezone=True), nullable=True),
    )


def downgrade() -> None:
    op.drop_column("hosts", "agent_device_state_updated_at")
    op.drop_column("hosts", "agent_device_state")
    op.drop_column("hosts", "agent_desired_state")
