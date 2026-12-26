"""When MC last began to hand a message to a chat's own place (ADR-121, P6).

``chat_sent_messages.handed_at``: written in the commit just before the hand
over, cleared by ``again`` (its next attempt is not tried yet). A message of a
place that sleeps is withdrawn for certain only when it was never tried: after
a hand over whose note was lost, the place may have run it and gone to sleep.
The state cannot tell that, and neither can ``ids_confirmed`` (a daemon that
keeps no ids writes ``false`` too). Chats without a place leave it NULL, and
nothing reads it there.

Nullable, no default, no index: no rewrite of the table, and it is read only
row by row. The table has no copy in the shadow schema (0236 copies chats,
chat_sessions and chat_events); the Postgres test checks that. Going back
drops the column; nothing else depends on it.

Revision ID: 0247_chat_sent_handed
Revises: 0246_places
"""
from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "0247_chat_sent_handed"
down_revision = "0246_places"
branch_labels = None
depends_on = None


def upgrade() -> None:
    with op.batch_alter_table("chat_sent_messages") as batch:
        batch.add_column(sa.Column("handed_at", sa.DateTime(timezone=True), nullable=True))


def downgrade() -> None:
    with op.batch_alter_table("chat_sent_messages") as batch:
        batch.drop_column("handed_at")
