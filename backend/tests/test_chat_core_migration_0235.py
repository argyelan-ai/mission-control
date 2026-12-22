"""Migration 0235: ``rev`` on every stored entry, up and down with the real
alembic on a real Postgres (own database, made and dropped here)."""
from __future__ import annotations

import os
import subprocess
import sys
import uuid
from pathlib import Path
from urllib.parse import urlsplit, urlunsplit

import pytest

from tests.test_fresh_install_seed import _admin_url

BACKEND = Path(__file__).resolve().parents[1]


def _alembic(url: str, *args: str) -> None:
    # The CLI next to this interpreter (see test_fresh_install_seed).
    done = subprocess.run(
        [str(Path(sys.executable).with_name("alembic")), *args],
        cwd=BACKEND, env={**os.environ, "DATABASE_URL": url}, capture_output=True, text=True, timeout=600,
    )
    assert done.returncode == 0, done.stderr[-4000:]


@pytest.mark.postgres
async def test_upgrade_numbers_every_row_and_downgrade_loses_none():
    import asyncpg

    base = os.environ["MC_TEST_DATABASE_URL"]
    name = f"test_rev_{uuid.uuid4().hex[:8]}"
    url = urlunsplit(urlsplit(base)._replace(path=f"/{name}"))
    admin = await asyncpg.connect(_admin_url(base))
    try:
        await admin.execute(f'CREATE DATABASE "{name}"')
        _alembic(url, "upgrade", "0234_approval_request_result")
        db = await asyncpg.connect(url.replace("+asyncpg", ""))
        try:
            full, empty = uuid.uuid4(), uuid.uuid4()
            for chat, next_seq in ((full, 6), (empty, 1)):
                await db.execute("INSERT INTO chats (id, title, next_seq) VALUES ($1, 't', $2)", chat, next_seq)
            sess = uuid.uuid4()
            await db.execute(
                "INSERT INTO chat_sessions (id, chat_id, native_session_id) VALUES ($1, $2, 'n')", sess, full)
            insert = (
                "INSERT INTO chat_events (id, chat_id, session_id, seq, source_key, kind, payload, search_text) "
                "VALUES ($1, $2, $3, $4, $5, 'message', $6::jsonb, 'walrus')"
            )
            # Seq 3 is gone (a purge): gaps stay gaps.
            for seq in (1, 2, 4, 5):
                await db.execute(insert, uuid.uuid4(), full, sess, seq, f"k{seq}", f'{{"text": "{seq}"}}')
            old = "SELECT id, chat_id, session_id, seq, source_key, kind, payload, search_text, created_at"
            before = await db.fetch(f"{old} FROM chat_events ORDER BY seq")

            async def upgraded() -> None:
                assert await db.fetch(f"{old} FROM chat_events ORDER BY seq") == before
                assert await db.fetchval("SELECT count(*) FROM chat_events WHERE rev IS DISTINCT FROM seq") == 0
                counters = {
                    r["id"]: (r["next_rev"], r["reset_rev"])
                    for r in await db.fetch("SELECT id, next_rev, reset_rev FROM chats")
                }
                assert counters == {full: (6, 0), empty: (1, 0)}

            _alembic(url, "upgrade", "0235_chat_entry_rev")
            await db.reload_schema_state()
            await upgraded()
            found = await db.fetchval(
                "SELECT count(*) FROM chat_events "
                "WHERE to_tsvector('simple', coalesce(search_text, '')) @@ to_tsquery('simple', 'walrus')")
            assert found == 4

            _alembic(url, "downgrade", "0234_approval_request_result")
            await db.reload_schema_state()
            assert await db.fetch(f"{old} FROM chat_events ORDER BY seq") == before
            # The old code writes again, with no trigger left behind.
            await db.execute(insert, uuid.uuid4(), full, sess, 6, "k6", "{}")
            await db.execute("DELETE FROM chat_events WHERE seq = 6")
            assert await db.fetchval("SELECT count(*) FROM pg_proc WHERE proname = 'chat_events_fill_rev'") == 0

            _alembic(url, "upgrade", "0235_chat_entry_rev")
            await db.reload_schema_state()
            await upgraded()
        finally:
            await db.close()
    finally:
        await admin.execute(f'DROP DATABASE IF EXISTS "{name}" WITH (FORCE)')
        await admin.close()
