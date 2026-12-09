"""Slot runtime — ``runtimes.is_slot`` as an explicit marker (ADR-078).

Decision (operator/lead, 05.09.2026, docs/decisions/078-slot-runtime-box-url.md):
on a head box ALL recipes listen on the same URL (e.g. ``:8000``). The recipe
switcher swaps the model behind it — an agent bound to the row of the OLD
recipe then asks for a model name the engine no longer serves. Until now only
an agent runtime switch (container restart) helped.

The solution is ONE anchorless "slot" row per head box, to which the agents
are bound. The drift watcher writes into this row what the box is currently
serving (model + context window) — so the agent always points at the box,
never at a recipe.

So that this does not hang on a convention ("no anchor, no start command"),
the row gets an EXPLICIT marker. A convention would not have been enough:
``recipe_switcher.recipe_matches_runtime`` recognises an instance among other
things by the same ``model_identifier`` — and the slot row carries exactly
that by definition. Without the marker it would have "matched" the currently
running recipe and thereby made it unstartable.

ONE column, additive, with a server default — every existing row stays valid
without changes and is ``is_slot = false``:

- ``runtimes.is_slot`` BOOLEAN NOT NULL DEFAULT false — "this row is the
  placeholder for whatever the box is serving right now". All special rules
  hang off THIS field, not off a runtime type: never a recipe instance, never
  an occupancy, never an eviction victim, never autostart/auto-recovery, drift
  always follows.

NO data rows (rule 7 ADR-077): which boxes an operator has lives in their
database, not in the repo. The slot rows are created by backend startup
(``services/slot_runtimes.ensure_slot_runtimes``), idempotent and generic.

Revision ID: 0194_runtime_is_slot
Revises: 0193_p3_duo_autostart
"""
import sqlalchemy as sa
from alembic import op

revision = "0194_runtime_is_slot"
down_revision = "0193_p3_duo_autostart"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        "runtimes",
        sa.Column(
            "is_slot",
            sa.Boolean(),
            nullable=False,
            server_default=sa.text("false"),
        ),
    )


def downgrade() -> None:
    op.drop_column("runtimes", "is_slot")
