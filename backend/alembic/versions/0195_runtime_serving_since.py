"""Uptime display on the stage — ``runtimes.serving_since`` (W3, 06.09.2026).

Today the runtimes card only shows the state (reachable/not reachable), no
"since when". This column carries the time since which the watcher has seen
the row reachable without interruption — set/cleared in
``runtime_watcher._probe_one`` (transitions not reachable/unknown ↔
reachable) and explicitly reset on a confirmed recipe start of the slot row
(``services.slot_runtimes.write_slot_state``).

ONE column, additive, nullable, no server default needed — every existing
row stays valid without changes (``serving_since IS NULL`` = "the watcher has
not seen a successful probe since this migration", the same harmless start
state as a freshly created row).

Revision ID: 0195_runtime_serving_since
Revises: 0194_runtime_is_slot
"""
import sqlalchemy as sa
from alembic import op

revision = "0195_runtime_serving_since"
down_revision = "0194_runtime_is_slot"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        "runtimes",
        sa.Column("serving_since", sa.DateTime(timezone=True), nullable=True),
    )


def downgrade() -> None:
    op.drop_column("runtimes", "serving_since")
