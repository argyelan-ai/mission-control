"""Usage rows of omp sessions: ``session_id`` becomes the bare session uuid.

omp names a session file ``<ts>_<uuid>.jsonl``. The token harvester stored
that whole stem as ``model_usage_events.session_id``, while the chat side
keys the same session by the bare uuid (``omp_chat.session_id_for``,
``chats.native_session_id`` / ``chat_sessions.native_session_id``), so a
usage row never joined its chat. The harvester now stores the uuid; this
data migration brings the rows harvested before it in line.

Which rows: exactly the ones ``token_harvester._parse_omp_line`` wrote —
their ``message_uuid`` is ``<session_id>:<response id>`` — and only while
``session_id`` still carries the ``<ts>_`` prefix. Claude rows (line uuid),
Grok (``grok:…``) and Hermes (``hermes:…``) never match. A second run finds
nothing to do. ``message_uuid`` (the dedup key) is not touched, so the
harvester's dedup and ``backfill_omp_token_deltas`` keep matching.

Way back: ``downgrade`` restores the stem from the ``message_uuid`` prefix
for rows whose prefix ends in ``_<session_id>``. Nothing else is touched.

Revision ID: 0231_omp_usage_session_uuid
Revises: 0230_chat_record_soft_delete
"""
from alembic import op

revision = "0231_omp_usage_session_uuid"
down_revision = "0230_chat_record_soft_delete"
branch_labels = None
depends_on = None


def _pos() -> str:
    """Name of the "position of substring" function: (string, substring)."""
    return "strpos" if op.get_bind().dialect.name == "postgresql" else "instr"


def upgrade() -> None:
    pos = _pos()
    op.execute(
        "UPDATE model_usage_events "
        f"SET session_id = substr(session_id, {pos}(session_id, '_') + 1) "
        f"WHERE {pos}(session_id, '_') > 0 "
        "AND substr(message_uuid, 1, length(session_id) + 1) = session_id || ':'"
    )


def downgrade() -> None:
    pos = _pos()
    stem = f"substr(message_uuid, 1, {pos}(message_uuid, ':') - 1)"
    op.execute(
        "UPDATE model_usage_events "
        f"SET session_id = {stem} "
        f"WHERE {pos}(message_uuid, ':') > 0 "
        f"AND {pos}(session_id, '_') = 0 "
        f"AND length({stem}) > length(session_id) "
        f"AND substr({stem}, length({stem}) - length(session_id)) = '_' || session_id"
    )
