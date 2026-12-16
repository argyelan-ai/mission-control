"""Migration 0233 — stale copied chat models become NULL (= follow the
runtime); a model a finished chat switch put there stays. Real alembic
operations on SQLite (0227 → 0229 → 0230 → 0233); the Postgres lane runs the
whole chain in CI (``alembic upgrade head``)."""
from __future__ import annotations

import json
import uuid

import sqlalchemy as sa

from tests.test_chat_record_migration_0229 import _load, _run


def _event(conn, chat_id, session_id, seq, payload):
    conn.execute(sa.text(
        "INSERT INTO chat_events (id, chat_id, session_id, seq, source_key, kind, payload, payload_bytes) "
        "VALUES (:id, :chat, :sess, :seq, :key, 'switch', :payload, 0)"
    ), {"id": uuid.uuid4().hex, "chat": chat_id, "sess": session_id, "seq": seq,
        "key": f"switch:{seq}", "payload": json.dumps(payload)})


def test_stale_copies_follow_and_picks_stay():
    engine = sa.create_engine("sqlite://")
    rev27, rev29 = _load("0227_chat_record"), _load("0229_chat_record_many_chats")
    rev30, rev33 = _load("0230_chat_record_soft_delete"), _load("0233_chat_model_follows_runtime")
    assert rev33.down_revision == "0232_agent_sealed_and_web_search"
    stale, picked, failed_pick, follows, went_back = (uuid.uuid4().hex for _ in range(5))
    with engine.begin() as conn:
        conn.connection.driver_connection.create_function("NOW", 0, lambda: "2026-12-16 00:00:00")
        for t in ("users", "projects", "runtimes", "agents"):
            conn.execute(sa.text(f"CREATE TABLE {t} (id CHAR(32) PRIMARY KEY)"))
        for rev in (rev27, rev29, rev30):
            _run(conn, rev, "upgrade")
        for cid, title, model in ((stale, "GTA", "Old-Model-1"), (picked, "Picked", "picked-x"),
                                  (failed_pick, "Failed", "Old-Model-1"), (follows, "Follows", None),
                                  (went_back, "WentBack", "Old-Model-1")):
            conn.execute(sa.text(
                "INSERT INTO chats (id, title, model, next_seq, pinned, agent_default) "
                "VALUES (:id, :t, :m, 1, 0, 0)"), {"id": cid, "t": title, "m": model})
            sess = uuid.uuid4().hex
            conn.execute(sa.text(
                "INSERT INTO chat_sessions (id, chat_id, native_session_id, imported_bytes) "
                "VALUES (:id, :chat, :n, 0)"), {"id": sess, "chat": cid, "n": f"s-{title}"})
            if cid == picked:
                _event(conn, cid, sess, 1, {"kind": "switch", "status": "done", "path": "model_only",
                                            "to": {"harness": "omp", "model": "picked-x"}})
            if cid == failed_pick:
                # A switch that never landed is no pick.
                _event(conn, cid, sess, 1, {"kind": "switch", "status": "failed", "path": "model_only",
                                            "to": {"harness": "omp", "model": "Old-Model-1"}})

            if cid == went_back:
                # The old switch back re-wrote the copied model as `to.model`
                # (found by the fresh review): that is no pick either.
                _event(conn, cid, sess, 1, {"kind": "switch", "status": "done", "path": "restart",
                                            "from": {"model": "Old-Model-1"}, "to": {"model": "gpt-x"}})
                _event(conn, cid, sess, 2, {"kind": "switch", "status": "done", "path": "switch_back",
                                            "to": {"model": "Old-Model-1"}})

        _run(conn, rev33, "upgrade")
        rows = dict(conn.execute(sa.text("SELECT title, model FROM chats")).all())
        assert rows == {"GTA": None, "Picked": "picked-x", "Failed": None, "Follows": None, "WentBack": None}

        _run(conn, rev33, "upgrade")  # a second run finds nothing to do
        assert dict(conn.execute(sa.text("SELECT title, model FROM chats")).all()) == rows
        _run(conn, rev33, "downgrade")
        assert dict(conn.execute(sa.text("SELECT title, model FROM chats")).all()) == rows
