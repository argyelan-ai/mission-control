"""mc-node-agent weights inventory (addendum to fleet & recipes v2, phase 1).

Decision (operator, 30.08.2026, addendum to the node-agent plan): besides
telemetry, the agent should also report which model weights are already on
the device (~/models-local + HF cache) — the basis for phase 2's
"recipe model is already there, no new download" check.

Separate columns instead of reusing agent_telemetry, because the two are
updated independently: telemetry comes with EVERY heartbeat, the inventory
only every ~10 minutes AND only when its hash changed (see
scripts/node-agent/mc-node-agent.py). A shared field would have had to
overwrite the last inventory on every telemetry-only heartbeat (or the
other way round) — two columns with their own *_updated_at keep the two
update frequencies cleanly apart.

Revision ID: 0186_node_agent_inventory
Revises: 0185_node_agent_telemetry
"""
import sqlalchemy as sa
from alembic import op

revision = "0186_node_agent_inventory"
down_revision = "0185_node_agent_telemetry"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("hosts", sa.Column("agent_inventory", sa.JSON(), nullable=True))
    op.add_column(
        "hosts", sa.Column("agent_inventory_updated_at", sa.DateTime(timezone=True), nullable=True)
    )


def downgrade() -> None:
    op.drop_column("hosts", "agent_inventory_updated_at")
    op.drop_column("hosts", "agent_inventory")
