"""``approvals.result`` — the outcome of a registered request's one run (ADR-110 §8, PR 3b).

A registered agent-route request (``chat_send``, ``chat_new``, ``host_wake``)
runs once in the background after the operator's tap. Its outcome goes into
the row: ``{"state": "done", "proof": {...}}``, ``{"state": "failed",
"code": ...}`` or ``{"state": "interrupted"}`` (a backend start found it
approved without a result; it is never repeated). NULL = open, or approved
and still running.

Way back: ``downgrade`` first expires every still-open request of those
kinds — the old code has no handler for them, so an approve there would
set a card to "approved" and do nothing (expired = not carried out, the same
rule as a missed deadline) — then drops the column. Outcomes already
written are lost with it; the activity events keep them.

Revision ID: 0234_approval_request_result
Revises: 0233_chat_model_follows_runtime
"""
from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "0234_approval_request_result"
down_revision = "0233_chat_model_follows_runtime"
branch_labels = None
depends_on = None

# The agent-route kinds of this revision (services/request_kinds/right_hand.py),
# spelled out: a migration never imports the app.
REQUEST_KINDS = ("chat_send", "chat_new", "host_wake")


def upgrade() -> None:
    op.add_column("approvals", sa.Column("result", sa.JSON(), nullable=True))


def downgrade() -> None:
    kinds = ", ".join(f"'{k}'" for k in REQUEST_KINDS)
    op.execute(
        "UPDATE approvals SET status = 'expired', resolved_at = CURRENT_TIMESTAMP "
        f"WHERE status = 'pending' AND action_type IN ({kinds})"
    )
    op.drop_column("approvals", "result")
