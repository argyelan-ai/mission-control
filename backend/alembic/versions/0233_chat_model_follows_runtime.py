"""Chats follow their runtime's model unless a model was picked for them.

Until now a chat copied the agent's model when it was created
(``chats.model``) and never let go: after a recipe switch the runtime row and
the agent row named the new model, the chat still named the old one (live
16.12.2026: ten chats on GLM while the runtime served DeepSeek). From now on
``chats.model`` NULL means "follows the runtime" and what a chat shows is
derived (``chat_record.follow_models``); a value means someone picked that
model in a chat switch.

Which rows: every chat whose ``model`` is NOT backed by a chat switch, i.e.
no ``switch`` event of the chat with status ``done`` (other than a switch
back) whose ``to.model`` equals it. A switch back is left out: it re-wrote
the ``from`` model of the switch before it, which under the old rule was
the copied agent model, not a pick. Those values were copies of the agent's model at creation —
they become NULL. A model a finished switch put there stays (an explicit
pick). Limit: a pick on a chat that had never started leaves no switch row
(``path: not_started``), and a switch back to an earlier pick is not
counted; such chats follow their runtime after this migration. A second run finds nothing to do.

Way back: ``downgrade`` changes nothing — NULL was always a valid value
(chats created by a switch without a model have it), and the values removed
here were stale copies, not data anyone chose.

Revision ID: 0233_chat_model_follows_runtime
Revises: 0232_agent_sealed_and_web_search
"""
from __future__ import annotations

import json

import sqlalchemy as sa
from alembic import op

revision = "0233_chat_model_follows_runtime"
down_revision = "0232_agent_sealed_and_web_search"
branch_labels = None
depends_on = None


def _payload(value) -> dict:
    if isinstance(value, dict):
        return value
    if isinstance(value, (str, bytes)):
        try:
            parsed = json.loads(value)
        except ValueError:
            return {}
        return parsed if isinstance(parsed, dict) else {}
    return {}


def upgrade() -> None:
    conn = op.get_bind()
    chats = conn.execute(sa.text(
        "SELECT id, model FROM chats WHERE model IS NOT NULL AND model <> ''"
    )).all()
    if not chats:
        return
    picked: dict[str, set[str]] = {}
    for chat_id, payload in conn.execute(sa.text(
        "SELECT chat_id, payload FROM chat_events WHERE kind = 'switch'"
    )).all():
        data = _payload(payload)
        model = ((data.get("to") or {}).get("model") or "").strip()
        # A switch back re-wrote the `from` model of the switch before it —
        # under the old rule that was the copied agent model, no pick.
        if data.get("status") == "done" and data.get("path") != "switch_back" and model:
            picked.setdefault(str(chat_id), set()).add(model)
    for chat_id, model in chats:
        if model.strip() in picked.get(str(chat_id), set()):
            continue
        conn.execute(sa.text("UPDATE chats SET model = NULL WHERE id = :id"), {"id": chat_id})


def downgrade() -> None:
    pass
