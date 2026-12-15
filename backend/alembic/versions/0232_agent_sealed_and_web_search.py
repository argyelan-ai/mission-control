"""ADR-110 PR 1: ``agents.sealed`` and the ``web:search`` scope.

- ``agents.sealed`` (bool, NOT NULL, default false): a sealed place (the
  right hand). Every existing row stays unsealed; a row is sealed only when
  it is created.
- ``web:search`` is a new scope for the agent web search, which any agent
  token could call before. Every explicit (non-empty) scope list on
  ``agents`` and ``agent_templates`` gets it, so no agent loses the search.
  An empty list already means "all" and needs nothing. No opt-in scope
  (``comms:talk``, ``chats:read``, ``requests:create``) is granted here.

Way back (runbook line: stop sealed places before any downgrade):
``downgrade`` first takes every sealed row out of the fleet — runtime kind
``manual`` (the renderer renders no fleet service for it), paused, token
hash cleared (which also voids every cached token of that row, see
``auth._agent_token_cache_value``) — then removes ``web:search`` from the
lists that hold other scopes too (a list must never become empty, that
would mean "all") and drops the column.

Revision ID: 0232_agent_sealed_and_web_search
Revises: 0231_omp_usage_session_uuid
"""
import json

import sqlalchemy as sa
from alembic import op

revision = "0232_agent_sealed_and_web_search"
down_revision = "0231_omp_usage_session_uuid"
branch_labels = None
depends_on = None

WEB_SEARCH = "web:search"
_TABLES = ("agents", "agent_templates")


def _scopes(raw) -> list | None:
    if raw is None:
        return None
    value = json.loads(raw) if isinstance(raw, str) else raw
    return value if isinstance(value, list) else None


def _rewrite_scopes(table: str, change) -> None:
    conn = op.get_bind()
    rows = conn.execute(sa.text(f"SELECT id, scopes FROM {table}")).all()
    for row_id, raw in rows:
        scopes = _scopes(raw)
        if not scopes:
            continue
        new = change(scopes)
        if new is not None and new != scopes:
            conn.execute(
                sa.text(f"UPDATE {table} SET scopes = :s WHERE id = :id").bindparams(
                    sa.bindparam("s", type_=sa.JSON)
                ),
                {"s": new, "id": row_id},
            )


def upgrade() -> None:
    op.add_column(
        "agents",
        sa.Column("sealed", sa.Boolean(), server_default=sa.text("false"), nullable=False),
    )
    for table in _TABLES:
        _rewrite_scopes(table, lambda s: s if WEB_SEARCH in s else [*s, WEB_SEARCH])


def downgrade() -> None:
    op.execute(
        "UPDATE agents SET agent_runtime = 'manual', operational_mode = 'paused', "
        "agent_token_hash = NULL WHERE sealed = true"
    )

    def _drop(scopes: list) -> list | None:
        rest = [s for s in scopes if s != WEB_SEARCH]
        return rest if rest else None  # never empty: [] would mean "all"

    for table in _TABLES:
        _rewrite_scopes(table, _drop)
    op.drop_column("agents", "sealed")
