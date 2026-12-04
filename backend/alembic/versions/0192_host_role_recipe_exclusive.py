"""Recipe switcher P2 — device role, cluster address, exclusive flag (contract 02.09.2026).

Decision (operator, 02.09.2026, docs/plans/2026-09-02-rezept-umschalter-p2-p3-vertrag.md):
a two-box recipe needs a head box and a worker box. So that the UI can show a
sensible preset in the duo dialog, an operator may give every box a role. And
so that eviction stays honest, a recipe may say itself whether it needs the
box exclusively.

Three columns, all additive and nullable — every existing row stays valid
without changes:
- `hosts.role` TEXT, values `head` | `worker` | NULL. ONLY a default for the
  two-box case. One-box recipes ignore it, and it locks NOTHING anywhere: a
  worker box may be head at any time. The router checks the two values; the
  column itself stays free text, because a CHECK constraint would cost
  another migration with the next role value (P4: "both").
- `hosts.fabric_ip` TEXT — the address under which the boxes reach EACH
  OTHER (cluster cable, not LAN and not Tailscale). Created in P2 so that P3
  (duo start writes HEAD_IP/WORKER_IP) only reads it. NULL = "use ssh_host".
- `local_recipes.exclusive` BOOL — the recipe itself says whether it takes
  the box exclusively. NULL = the previous heuristic (min_vram_gb set) stays
  the fallback; the field is the truth as soon as it is set.

- `host_pairing_codes.role` / `host_pairing_codes.ssh_host` TEXT — addition
  (lead decision 02.09.): every path that creates a box may pass the role.
  With pairing, the host often does not exist yet when the code is minted —
  so role and SSH address are parked on the CODE and transferred to the host
  that is created when the code is redeemed.

NO data rows: which box has which role is instance business.

Revision ID: 0192_host_role_recipe_exclusive
Revises: 0191_recipe_topology_port
"""
import sqlalchemy as sa
from alembic import op

revision = "0192_host_role_recipe_exclusive"
down_revision = "0191_recipe_topology_port"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("hosts", sa.Column("role", sa.Text(), nullable=True))
    op.add_column("hosts", sa.Column("fabric_ip", sa.Text(), nullable=True))
    op.add_column("local_recipes", sa.Column("exclusive", sa.Boolean(), nullable=True))
    op.add_column("host_pairing_codes", sa.Column("role", sa.Text(), nullable=True))
    op.add_column("host_pairing_codes", sa.Column("ssh_host", sa.Text(), nullable=True))


def downgrade() -> None:
    op.drop_column("host_pairing_codes", "ssh_host")
    op.drop_column("host_pairing_codes", "role")
    op.drop_column("local_recipes", "exclusive")
    op.drop_column("hosts", "fabric_ip")
    op.drop_column("hosts", "role")
