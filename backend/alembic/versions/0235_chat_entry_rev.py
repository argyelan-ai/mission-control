"""Chat entries get a change number: ``chat_events.rev`` (chat core, stage 1).

``seq`` says in which order entries were imported; an entry that changes later
(a tool call gets its result) keeps it, so "what changed since I last looked"
had no answer. ``rev`` is that answer: the chat's change counter at the
entry's last write. Three columns, nothing else:

- ``chat_events.rev`` NOT NULL, unique per chat; existing rows get
  ``rev = seq``;
- ``chats.next_rev``: the counter;
- ``chats.reset_rev``: the rev of the last change no entry can carry
  (entries deleted, moved away, hidden or shown again by a clear).

The rules live in ``app/services/chat_core/write.py``.

**Why two triggers.** During a deploy (the worker keeps the old image for
some minutes) and after a rollback of the code, old code writes into this
schema and knows no ``rev``. The triggers give such a row its number from the
same counter. They only fire when the writer brought no new ``rev``; the
current code always brings one. They can go in a later migration of the chat
core, once no image older than this one may write.

**How ``rev`` is filled.** Not with an UPDATE: that writes every row and all
six indexes a second time and leaves the table twice as big. ``ALTER COLUMN …
TYPE … USING seq`` lets Postgres rewrite the table once and build the indexes
fresh. Measured on generated data (90,000 rows, 199 MB, 1 GB container):
3.7 s against 7.4 s. The table is locked for that time, reads included; it
needs free disk space of about the table's size until commit.

Postgres only (like the task transition trigger, 0159): MC runs on nothing
else.

Way back: ``downgrade`` drops triggers and columns; no entry is touched.
Revs are lost with it: a later upgrade counts from ``seq`` again.

Revision ID: 0235_chat_entry_rev
Revises: 0234_approval_request_result
"""
from __future__ import annotations

from alembic import op

revision = "0235_chat_entry_rev"
down_revision = "0234_approval_request_result"
branch_labels = None
depends_on = None

_FUNCTION = """
CREATE FUNCTION public.chat_events_fill_rev() RETURNS trigger LANGUAGE plpgsql AS $function$
BEGIN
    UPDATE chats SET next_rev = next_rev + 1 WHERE id = NEW.chat_id
        RETURNING next_rev - 1 INTO NEW.rev;
    RETURN NEW;
END;
$function$
"""


def upgrade() -> None:
    # Both locks at once and in the writers' order, before anything else: a
    # writer that is in the middle of a transaction finishes first.
    op.execute("LOCK TABLE chats, chat_events IN ACCESS EXCLUSIVE MODE")
    op.execute(
        "ALTER TABLE chats "
        "ADD COLUMN next_rev BIGINT NOT NULL DEFAULT 1, "
        "ADD COLUMN reset_rev BIGINT NOT NULL DEFAULT 0"
    )
    op.execute("ALTER TABLE chat_events ADD COLUMN rev BIGINT")
    op.execute(
        "ALTER TABLE chat_events ALTER COLUMN rev TYPE BIGINT USING seq, ALTER COLUMN rev SET NOT NULL"
    )
    op.execute("ALTER TABLE chat_events ADD CONSTRAINT uq_chat_events_rev UNIQUE (chat_id, rev)")
    op.execute(
        "UPDATE chats SET next_rev = last.rev + 1 "
        "FROM (SELECT chat_id, max(rev) AS rev FROM chat_events GROUP BY chat_id) AS last "
        "WHERE last.chat_id = chats.id"
    )
    op.execute(_FUNCTION)
    op.execute(
        "CREATE TRIGGER chat_events_rev_on_insert BEFORE INSERT ON chat_events "
        "FOR EACH ROW WHEN (NEW.rev IS NULL) EXECUTE FUNCTION public.chat_events_fill_rev()"
    )
    op.execute(
        "CREATE TRIGGER chat_events_rev_on_update BEFORE UPDATE ON chat_events "
        "FOR EACH ROW WHEN (NEW.rev IS NOT DISTINCT FROM OLD.rev) "
        "EXECUTE FUNCTION public.chat_events_fill_rev()"
    )


def downgrade() -> None:
    op.execute("LOCK TABLE chats, chat_events IN ACCESS EXCLUSIVE MODE")
    op.execute("DROP TRIGGER chat_events_rev_on_update ON chat_events")
    op.execute("DROP TRIGGER chat_events_rev_on_insert ON chat_events")
    op.execute("DROP FUNCTION public.chat_events_fill_rev()")
    op.drop_constraint("uq_chat_events_rev", "chat_events", type_="unique")
    op.drop_column("chat_events", "rev")
    op.drop_column("chats", "reset_rev")
    op.drop_column("chats", "next_rev")
