"""Migration 0230 — soft delete columns on ``chats``, run with real alembic
operations on SQLite (0227 → 0229 → 0230, then back). The Postgres lane
runs the whole chain in CI (``alembic upgrade head``)."""
from __future__ import annotations

import uuid

import sqlalchemy as sa

from tests.test_chat_record_migration_0229 import _indexes, _load, _run


def _columns(conn) -> set[str]:
    return {c["name"] for c in sa.inspect(conn).get_columns("chats")}


def test_upgrade_adds_soft_delete_columns_and_downgrade_keeps_rows():
    engine = sa.create_engine("sqlite://")
    rev27 = _load("0227_chat_record")
    rev29 = _load("0229_chat_record_many_chats")
    rev30 = _load("0230_chat_record_soft_delete")
    assert rev30.down_revision == "0229_chat_record_many_chats"
    with engine.begin() as conn:
        conn.connection.driver_connection.create_function("NOW", 0, lambda: "2026-11-28 00:00:00")
        for t in ("users", "projects", "runtimes", "agents"):
            conn.execute(sa.text(f"CREATE TABLE {t} (id CHAR(32) PRIMARY KEY)"))
        _run(conn, rev27, "upgrade")
        _run(conn, rev29, "upgrade")
        conn.execute(sa.text(
            "INSERT INTO chats (id, title, next_seq, pinned, agent_default) VALUES (:a, 'Alpha', 1, 0, 0)"
        ), {"a": uuid.uuid4().hex})

        _run(conn, rev30, "upgrade")
        assert {"deleted_at", "purged_at", "cleared_at"} <= _columns(conn)
        assert "ix_chats_deleted_at" in _indexes(conn)
        # Existing chats are not deleted.
        assert conn.execute(sa.text("SELECT deleted_at, purged_at, cleared_at FROM chats")).all() == [(None, None, None)]

        _run(conn, rev30, "downgrade")
        assert not ({"deleted_at", "purged_at", "cleared_at"} & _columns(conn))
        assert "ix_chats_deleted_at" not in _indexes(conn)
        assert [r[0] for r in conn.execute(sa.text("SELECT title FROM chats")).all()] == ["Alpha"]
