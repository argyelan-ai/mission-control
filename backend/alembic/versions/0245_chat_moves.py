"""A move of a chat never deletes a row (ADR-117 §10).

``chat_moves``: each move of a chat into the chat core's record or back, with
its numbers. ``chat_set_aside``: the rows it took out of sight, as they were.
Both go with the chat, and after a while.

Going back from here is refused while a chat is moved (nobody else would write
it) or while rows are set aside (they may stand nowhere else).

Revision ID: 0245_chat_moves
Revises: 0244_chat_core_since
"""
from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "0245_chat_moves"
down_revision = "0244_chat_core_since"
branch_labels = None
depends_on = None

_JSON = sa.JSON().with_variant(sa.dialects.postgresql.JSONB(), "postgresql")
_TIME = sa.DateTime(timezone=True)


def upgrade() -> None:
    op.create_table(
        "chat_moves",
        sa.Column("id", sa.Uuid(), primary_key=True),
        sa.Column("chat_id", sa.Uuid(), sa.ForeignKey("chats.id", ondelete="CASCADE"), nullable=False),
        sa.Column("direction", sa.String(20), nullable=False),
        sa.Column("at", _TIME, nullable=False),
        sa.Column("counts", _JSON, nullable=False),
        sa.Column("copies", _JSON, nullable=False, server_default="{}"),
    )
    op.create_index("ix_chat_moves_chat_at", "chat_moves", ["chat_id", "at"])
    op.create_table(
        "chat_set_aside",
        sa.Column("move_id", sa.Uuid(), sa.ForeignKey("chat_moves.id", ondelete="CASCADE"), primary_key=True),
        sa.Column("id", sa.Uuid(), primary_key=True),
        sa.Column("chat_id", sa.Uuid(), sa.ForeignKey("chats.id", ondelete="CASCADE"), nullable=False),
        sa.Column("session_id", sa.Uuid(), nullable=False),
        sa.Column("seq", sa.BigInteger(), nullable=False),
        sa.Column("rev", sa.BigInteger(), nullable=False),
        sa.Column("source_key", sa.String(300), nullable=False),
        sa.Column("ts", _TIME, nullable=True),
        sa.Column("kind", sa.String(40), nullable=False),
        sa.Column("role", sa.String(20), nullable=True),
        sa.Column("payload", _JSON, nullable=False),
        sa.Column("turn_id", sa.String(80), nullable=True),
        sa.Column("native_ref", sa.String(200), nullable=True),
        sa.Column("search_text", sa.Text(), nullable=True),
        sa.Column("payload_bytes", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("payload_hash", sa.String(64), nullable=True),
        sa.Column("created_at", _TIME, nullable=False),
    )
    op.create_index("ix_chat_set_aside_chat_key", "chat_set_aside", ["chat_id", "source_key"])


def why_not(db, *, drop_set_aside: bool = False) -> str | None:
    """What speaks against going back from here."""
    moved = db.execute(sa.text(
        "SELECT count(DISTINCT c.id) FROM chats c LEFT JOIN chat_sessions s ON s.chat_id = c.id "
        # A deleted chat needs no writer.
        "WHERE (c.core_since IS NOT NULL OR s.writer = 'core') AND c.deleted_at IS NULL")).scalar_one()
    if moved:
        return (f"{moved} chats belong to the chat core. Move them back first, or nobody writes them any more: "
                "python -m app.services.chat_core.handover back all")
    aside = db.execute(sa.text("SELECT count(*) FROM chat_set_aside")).scalar_one()
    if aside and not drop_set_aside:
        return (f"{aside} entries of moved chats are set aside, and some may stand nowhere else. Look with "
                "python -m app.services.chat_core.handover aside all. To drop them: alembic -x drop_set_aside=yes downgrade …")
    return None


def downgrade() -> None:
    from alembic import context

    asked = context.get_x_argument(as_dictionary=True)
    if why := why_not(op.get_bind(), drop_set_aside=asked.get("drop_set_aside") == "yes"):
        raise RuntimeError(why)
    # Only deleted chats can have one left. If one of them is restored, today's
    # writers have to know that it is theirs.
    op.execute("UPDATE chat_sessions SET writer = NULL, imported_bytes = 0 WHERE writer = 'core'")
    op.drop_table("chat_set_aside")
    op.drop_table("chat_moves")
