"""Chat record: delete a chat from the chat list (soft delete + purge),
clear an agent's main chat.

Three nullable columns on ``chats``, one index:

- ``chats.deleted_at`` — the chat was deleted in the list. Hidden from the
  list, search and history; ``POST /chat-record/chats/{id}/restore`` brings
  it back. Set together with ``archived_at``.
- ``chats.purged_at`` — the purge (30 days after the delete, or a second
  explicit ``DELETE …?purge=true``) removed its events and title. The row
  stays as a tombstone so the importer keeps its native sessions away from
  the agent's default chat.
- ``chats.cleared_at`` — the history was cleared ("Verlauf leeren", the
  agent's main chat cannot be deleted): list, history and search show only
  events after it; undo sets it back; the purge removes the events before
  it 30 days later.
- ``ix_chats_deleted_at`` — the purge finds expired chats by age.

Additive; everything that writes here is behind ``CHAT_RECORD_ENABLED``.

Way back: ``downgrade`` drops the columns and the index (a cleared chat
then shows its full stored history again). A deleted chat is
also archived (same instant), so it stays hidden from the list and search
after the way back; a purged tombstone keeps no history. Nothing else is
touched.

Revision ID: 0230_chat_record_soft_delete
Revises: 0229_chat_record_many_chats
"""
import sqlalchemy as sa
from alembic import op

revision = "0230_chat_record_soft_delete"
down_revision = "0229_chat_record_many_chats"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("chats", sa.Column("deleted_at", sa.DateTime(timezone=True), nullable=True))
    op.add_column("chats", sa.Column("purged_at", sa.DateTime(timezone=True), nullable=True))
    op.add_column("chats", sa.Column("cleared_at", sa.DateTime(timezone=True), nullable=True))
    op.create_index("ix_chats_deleted_at", "chats", ["deleted_at"])


def downgrade() -> None:
    op.drop_index("ix_chats_deleted_at", table_name="chats")
    op.drop_column("chats", "cleared_at")
    op.drop_column("chats", "purged_at")
    op.drop_column("chats", "deleted_at")
