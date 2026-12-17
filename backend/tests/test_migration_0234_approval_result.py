"""Migration 0234 — ``approvals.result`` (ADR-110 §8, PR 3b), run with real
operations on SQLite (up, down, up). The Postgres lane runs the whole chain
in CI (``alembic upgrade head``).

Down: an open request of a registered agent-route kind is expired first (the
old code cannot carry it out), every other row is untouched, the column goes.
"""
from __future__ import annotations

import json
import uuid

import sqlalchemy as sa

from tests.test_chat_record_migration_0229 import _load, _run


def _columns(conn) -> set[str]:
    return {c["name"] for c in sa.inspect(conn).get_columns("approvals")}


def _status(conn, row_id: str) -> str:
    return conn.execute(sa.text("SELECT status FROM approvals WHERE id = :i"), {"i": row_id}).scalar_one()


def test_upgrade_downgrade_upgrade():
    rev = _load("0234_approval_request_result")
    assert rev.down_revision == "0233_chat_model_follows_runtime"
    engine = sa.create_engine("sqlite://")
    with engine.begin() as conn:
        conn.execute(sa.text(
            "CREATE TABLE approvals (id CHAR(32) PRIMARY KEY, action_type VARCHAR, status VARCHAR, "
            "resolved_at TIMESTAMP)"
        ))
        _run(conn, rev, "upgrade")
        assert "result" in _columns(conn)
        ids = {k: uuid.uuid4().hex for k in ("send_open", "wake_open", "send_done", "legacy_open")}
        rows = [
            (ids["send_open"], "chat_send", "pending", None),
            (ids["wake_open"], "host_wake", "pending", None),
            (ids["send_done"], "chat_new", "approved", json.dumps({"state": "done", "proof": {}})),
            (ids["legacy_open"], "deploy", "pending", None),
        ]
        for i, kind, status, result in rows:
            conn.execute(sa.text(
                "INSERT INTO approvals (id, action_type, status, result) VALUES (:i, :k, :s, :r)"
            ), {"i": i, "k": kind, "s": status, "r": result})

        _run(conn, rev, "downgrade")
        assert "result" not in _columns(conn)
        assert _status(conn, ids["send_open"]) == "expired"
        assert _status(conn, ids["wake_open"]) == "expired"
        assert _status(conn, ids["send_done"]) == "approved"
        assert _status(conn, ids["legacy_open"]) == "pending"

        _run(conn, rev, "upgrade")
        assert "result" in _columns(conn)
