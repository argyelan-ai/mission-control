"""When a place's container was last made new (ADR-121 §8, P6 step 5).

``places.renewed_at``: the time of the last start that made a new container
for a place that had one before (a renewal, or a container that was gone).
Installed programs live in the old container's writable layer, so they went
then; the chat's view says so from this fact, on every device and after a
reload. NULL: never made new since its first start.

A nullable column without a default: no rewrite of the table. Going back
drops it: it is a fact for the view, nothing depends on it.

Revision ID: 0249_places_renewed_at
Revises: 0248_reference_files_place
"""
from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "0249_places_renewed_at"
down_revision = "0248_reference_files_place"
branch_labels = None
depends_on = None


def upgrade() -> None:
    with op.batch_alter_table("places") as batch:
        batch.add_column(sa.Column("renewed_at", sa.DateTime(timezone=True), nullable=True))


def downgrade() -> None:
    with op.batch_alter_table("places") as batch:
        batch.drop_column("renewed_at")
