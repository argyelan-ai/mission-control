"""Recipe switcher P3 — two-box start and autostart per box (draft 04.09.2026).

Decision (operator, 04.09.2026): a two-box recipe should start with one click,
with a selectable worker box. MC keeps talking ONLY to the head (ADR-077) —
the recipe brings in its worker itself, controlled by its own `.env`.
So that MC can write this `.env`, the catalog must say WHERE it lives and
WHICH keys get which address. And so that a failure is no longer revived
blindly, every box gets its own autostart switch.

Six columns, all additive; every existing row stays valid without changes:

- `local_recipes.env_file` TEXT — path of the recipe `.env` on the head
  (e.g. `~/code/my-recipe/.env`). NULL = the recipe has none; then MC cannot
  write a two-box start for this recipe and says so.
- `local_recipes.env_map` JSON — flat mapping `{"ENV_KEY": "{placeholder}"}`.
  Known placeholders: `{head_ip}` `{worker_ip}` (ssh_host),
  `{head_fabric_ip}` `{worker_fabric_ip}` (hosts.fabric_ip, fallback ssh_host),
  `{head_ssh}` `{worker_ssh}` (user@ssh_host). No device name in the catalog —
  which box is meant is only decided at start.
- `hosts.autostart_enabled` BOOL NOT NULL DEFAULT false — the switch per box.
  OFF means: MC starts NOTHING AT ALL on this box on its own (replaces the
  `runtimes.enabled=false` trick that hand tests used to need for protection
  against the 15-minute revival).
- `hosts.autostart_recipe_slug` TEXT — the recipe last started through the
  switcher (head view). Only THIS recipe is revived.
- `hosts.autostart_last_attempt_at` TIMESTAMPTZ / `hosts.autostart_last_result`
  TEXT — what happened on the last attempt, as one sentence for the tile.

NO data rows (rule 7 ADR-077): which recipes and boxes an operator has lives
in their database, not in the repo.

Revision ID: 0193_p3_duo_autostart
Revises: 0192_host_role_recipe_exclusive
"""
import sqlalchemy as sa
from alembic import op

revision = "0193_p3_duo_autostart"
down_revision = "0192_host_role_recipe_exclusive"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("local_recipes", sa.Column("env_file", sa.Text(), nullable=True))
    op.add_column("local_recipes", sa.Column("env_map", sa.JSON(), nullable=True))
    op.add_column(
        "hosts",
        sa.Column(
            "autostart_enabled",
            sa.Boolean(),
            nullable=False,
            server_default=sa.text("false"),
        ),
    )
    op.add_column("hosts", sa.Column("autostart_recipe_slug", sa.Text(), nullable=True))
    op.add_column(
        "hosts",
        sa.Column("autostart_last_attempt_at", sa.DateTime(timezone=True), nullable=True),
    )
    op.add_column("hosts", sa.Column("autostart_last_result", sa.Text(), nullable=True))


def downgrade() -> None:
    op.drop_column("hosts", "autostart_last_result")
    op.drop_column("hosts", "autostart_last_attempt_at")
    op.drop_column("hosts", "autostart_recipe_slug")
    op.drop_column("hosts", "autostart_enabled")
    op.drop_column("local_recipes", "env_map")
    op.drop_column("local_recipes", "env_file")
