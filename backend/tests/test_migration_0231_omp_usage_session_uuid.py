"""Migration 0231 — omp usage rows get the bare session uuid as session_id
(the key the chat side uses), run with real alembic operations on SQLite.
The Postgres lane runs the whole chain in CI (``alembic upgrade head``)."""
from __future__ import annotations

import sqlalchemy as sa

from tests.test_chat_record_migration_0229 import _load, _run

UUID = "019f669c-aa50-7000-8000-0123456789ab"
STEM = f"2026-07-15T16-29-31-091Z_{UUID}"
CLAUDE_SID = "6f1e2d3c-0000-4000-8000-000000000001"

ROWS = {
    # id: (session_id, message_uuid)
    "omp-resp": (STEM, f"{STEM}:chatcmpl-915e3d69480ffb2c"),
    "omp-short": (STEM, f"{STEM}:74f7a91e"),
    "omp-no-ts": ("plainstem", "plainstem:abc"),
    # A stem with a second underscore: the uuid part keeps it (same split as
    # omp_chat.session_id_for), and the downgrade must still restore it.
    "omp-two-us": (f"{STEM}_x1", f"{STEM}_x1:chatcmpl-two"),
    "claude": (CLAUDE_SID, "a1b2c3d4-0000-4000-8000-00000000beef"),
    "grok": ("g_sid", "grok:g_sid:2026-07-15T10:00:00:0"),
    "hermes": ("h_1", "hermes:h_1"),
}


def _sessions(conn) -> dict[str, str]:
    return dict(conn.execute(sa.text("SELECT id, session_id FROM model_usage_events")).all())


def test_upgrade_normalises_only_omp_rows_and_downgrade_restores():
    rev = _load("0231_omp_usage_session_uuid")
    assert rev.down_revision == "0230_chat_record_soft_delete"
    engine = sa.create_engine("sqlite://")
    with engine.begin() as conn:
        conn.execute(sa.text(
            "CREATE TABLE model_usage_events (id TEXT PRIMARY KEY, session_id TEXT, message_uuid TEXT UNIQUE)"
        ))
        for rid, (sid, mu) in ROWS.items():
            conn.execute(sa.text("INSERT INTO model_usage_events VALUES (:i, :s, :m)"),
                         {"i": rid, "s": sid, "m": mu})

        _run(conn, rev, "upgrade")
        after = _sessions(conn)
        assert after["omp-resp"] == UUID
        assert after["omp-short"] == UUID
        assert after["omp-two-us"] == f"{UUID}_x1"
        for rid in ("omp-no-ts", "claude", "grok", "hermes"):
            assert after[rid] == ROWS[rid][0], rid
        # The dedup key is never rewritten.
        assert {r[0] for r in conn.execute(sa.text("SELECT message_uuid FROM model_usage_events"))} == {
            mu for _, mu in ROWS.values()
        }

        _run(conn, rev, "upgrade")  # idempotent
        assert _sessions(conn) == after

        _run(conn, rev, "downgrade")
        assert _sessions(conn) == {rid: sid for rid, (sid, _) in ROWS.items()}
