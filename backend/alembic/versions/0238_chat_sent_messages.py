"""What was sent to a chat, written by MC when it takes a message
(ADR-117 §5.1): the words, who sent them, and what became of them.

One row per message id and chat. The entry in the chat comes when the
message's turn begins; until then this row is where the message is. Only in
``public``: a message is sent once, whichever record is being filled.

``downgrade`` drops the rows. What the chats show stays: the entries are in
``chat_events``.

Revision ID: 0238_chat_sent_messages
Revises: 0237_chat_state
"""
from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "0238_chat_sent_messages"
down_revision = "0237_chat_state"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "chat_sent_messages",
        sa.Column("id", sa.Uuid(), primary_key=True),
        sa.Column("chat_id", sa.Uuid(), sa.ForeignKey("chats.id", ondelete="CASCADE"), nullable=False),
        sa.Column("message_id", sa.String(64), nullable=False),
        sa.Column("text", sa.Text(), nullable=False),
        sa.Column("attachments", sa.JSON().with_variant(sa.dialects.postgresql.JSONB(), "postgresql"), nullable=False),
        sa.Column("origin", sa.String(20), nullable=True),
        sa.Column("user_id", sa.Uuid(), sa.ForeignKey("users.id", ondelete="SET NULL"), nullable=True),
        sa.Column("state", sa.String(20), nullable=True),
        sa.Column("reason", sa.String(40), nullable=True),
        sa.Column("attempt", sa.Integer(), nullable=False, server_default="1"),
        sa.Column("ids_confirmed", sa.Boolean(), nullable=False, server_default=sa.text("false")),
        sa.Column("new_chat_id", sa.Uuid(), sa.ForeignKey("chats.id", ondelete="SET NULL"), nullable=True),
        sa.Column("accepted_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("asked_at", sa.DateTime(timezone=True), nullable=False),
        sa.UniqueConstraint("chat_id", "message_id", name="uq_chat_sent_messages_id"),
    )


def downgrade() -> None:
    op.drop_table("chat_sent_messages")
