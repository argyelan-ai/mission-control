"""A place per chat: the table and the link (ADR-121).

``places``: the chat's own computer — state, image digest, GitHub switch,
last use. ``chats.place_id``: the one link to a place, unique and NULL when
the chat runs in its agent's container as every chat did before. On delete of
the place the link is set to NULL.

Nothing reads either yet; with ``PLACES_PER_CHAT`` off (default) nothing
changes.

Going back from here is refused while a place exists that is not ``off``: its
container would run on with nobody knowing it.

Revision ID: 0246_places
Revises: 0245_chat_moves
"""
from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "0246_places"
down_revision = "0245_chat_moves"
branch_labels = None
depends_on = None

_TIME = sa.DateTime(timezone=True)
# Written out: what this migration did must not change with the model.
_STATE_CHECK = "state IN ('off', 'starting', 'on', 'paused', 'failed')"


def upgrade() -> None:
    op.create_table(
        "places",
        sa.Column("id", sa.Uuid(), primary_key=True),
        sa.Column("state", sa.String(20), nullable=False, server_default="off"),
        sa.Column("image", sa.String(300), nullable=True),
        sa.Column("github", sa.Boolean(), nullable=False, server_default=sa.false()),
        sa.Column("last_used_at", _TIME, nullable=True),
        sa.Column("created_at", _TIME, server_default=sa.text("CURRENT_TIMESTAMP")),
        sa.CheckConstraint(_STATE_CHECK, name="ck_places_state"),
    )
    op.create_index("ix_places_state_last_used", "places", ["state", "last_used_at"])
    with op.batch_alter_table("chats") as batch:
        batch.add_column(sa.Column("place_id", sa.Uuid(), nullable=True))
        batch.create_foreign_key(
            "fk_chats_place_id_places", "places", ["place_id"], ["id"], ondelete="SET NULL"
        )
        batch.create_unique_constraint("uq_chats_place", ["place_id"])
    if op.get_bind().dialect.name == "postgresql":
        # The shadow holds the same tables (0236) and is written by the same code.
        op.execute("ALTER TABLE chat_shadow.chats ADD COLUMN place_id UUID UNIQUE")


def downgrade() -> None:
    busy = op.get_bind().execute(sa.text("SELECT count(*) FROM places WHERE state != 'off'")).scalar_one()
    if busy:
        raise RuntimeError(
            f"{busy} places are not off: their containers would run on with nobody knowing it. "
            "Stop them first."
        )
    if op.get_bind().dialect.name == "postgresql":
        op.execute("ALTER TABLE chat_shadow.chats DROP COLUMN place_id")
    with op.batch_alter_table("chats") as batch:
        batch.drop_column("place_id")
    op.drop_table("places")
