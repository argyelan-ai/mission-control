"""The files of a chat with a place of its own are filed by that place
(ADR-121, P6 step 3b).

``reference_files.place_id``: the place a file was uploaded for, NULL for
every file of before. Such a file belongs to no agent (``agent_id`` NULL), so
deleting the agent the chat was begun on leaves it, and deleting the place
takes it (``PlaceManager.delete``). ON DELETE SET NULL: a file never blocks
the delete of its place; the code removes the row and its file first.

A nullable column without a default: no rewrite of the table. No index: the
only query by place is the one that deletes a place.

Going back is refused while a file is filed by a place: it would be nobody's,
and every query by owner would miss it.

Revision ID: 0248_reference_files_place
Revises: 0247_chat_sent_handed
"""
from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "0248_reference_files_place"
down_revision = "0247_chat_sent_handed"
branch_labels = None
depends_on = None


def upgrade() -> None:
    with op.batch_alter_table("reference_files") as batch:
        batch.add_column(sa.Column("place_id", sa.Uuid(), nullable=True))
        batch.create_foreign_key(
            "fk_reference_files_place_id_places", "places", ["place_id"], ["id"], ondelete="SET NULL"
        )


def downgrade() -> None:
    filed = op.get_bind().execute(sa.text("SELECT count(*) FROM reference_files WHERE place_id IS NOT NULL")).scalar_one()
    if filed:
        raise RuntimeError(
            f"{filed} files are filed by a place: going back would leave them to nobody. Delete those places first."
        )
    with op.batch_alter_table("reference_files") as batch:
        batch.drop_constraint("fk_reference_files_place_id_places", type_="foreignkey")
        batch.drop_column("place_id")
