"""Recipe switcher — topology and port on the recipe catalog (contract 02.09.2026).

Decision (operator, 02.09.2026): the recipe switcher shows ALL released
recipes and makes them startable — two-box clusters included — as a generic
core function of Mission Control. A recipe is thus engine · start command ·
port · topology (number of boxes). The sparkrun special path
(`uvx sparkrun list`, `switch-recipe`) goes away; a sparkrun recipe is just
an ordinary start command.

Two columns, both additive and nullable, so every existing row stays valid
without changes:
- `topology` JSON `{"nodes": 1|2}` — NULL = 1 (solo), exactly like today. The
  recipe only fixes the NUMBER of boxes, never the devices: which box is head
  and which is worker is decided by the instance (`runtimes` / `runtime_hosts`).
- `port` INT — the recipe's default port. The UI needs it to say honestly
  "port 8000 on this box is taken by …" without parsing the start command.

sa.JSON() (not jsonb) like 0178 (`local_recipes.env`) — same table, same
pattern. NO data rows: which recipes an operator has is instance business.
Converting old `engine=sparkrun` rows is done by startup
(services/local_registry.repair_legacy_sparkrun_rows), not this migration —
it needs recipe data that has no place in the repo.

Revision ID: 0191_recipe_topology_port
Revises: 0190_host_device_state
"""
import sqlalchemy as sa
from alembic import op

revision = "0191_recipe_topology_port"
down_revision = "0190_host_device_state"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("local_recipes", sa.Column("topology", sa.JSON(), nullable=True))
    op.add_column("local_recipes", sa.Column("port", sa.Integer(), nullable=True))


def downgrade() -> None:
    op.drop_column("local_recipes", "port")
    op.drop_column("local_recipes", "topology")
