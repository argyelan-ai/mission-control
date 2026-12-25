"""Migration 0246 on Postgres: real alembic on a database of its own, made and
dropped here, as 0235 does."""
from __future__ import annotations

import os
import uuid
from urllib.parse import urlsplit, urlunsplit

from pytest import raises

from tests.test_fresh_install_seed import _admin_url
from tests.test_fs_index_postgres import pytestmark  # noqa: F401  only on the Postgres lane
from tests.test_places_migration_0246 import _alembic, _run_alembic


def _url_for(name: str) -> str:
    base = os.environ["MC_TEST_DATABASE_URL"]
    return urlunsplit(urlsplit(base)._replace(path=f"/{name}"))


async def test_places_up_down_constraints_and_refusal():
    import asyncpg
    from asyncpg.exceptions import CheckViolationError, UniqueViolationError

    base = os.environ["MC_TEST_DATABASE_URL"]
    name = f"test_places_{uuid.uuid4().hex[:8]}"
    url = _url_for(name)
    admin = await asyncpg.connect(_admin_url(base))
    try:
        await admin.execute(f'CREATE DATABASE "{name}"')
        _alembic(url, "upgrade", "0245_chat_moves")
        db = await asyncpg.connect(url.replace("+asyncpg", ""))
        try:
            one, two = uuid.uuid4(), uuid.uuid4()
            await db.execute("INSERT INTO chats (id, title) VALUES ($1, 'one'), ($2, 'two')", one, two)

            _alembic(url, "upgrade", "0246_places")
            await db.reload_schema_state()
            cols = {
                r["column_name"]
                for r in await db.fetch(
                    "SELECT column_name FROM information_schema.columns WHERE table_name = 'places'")
            }
            assert cols == {"id", "state", "image", "github", "last_used_at", "created_at"}
            assert await db.fetchval(
                "SELECT count(*) FROM information_schema.table_constraints "
                "WHERE table_name = 'places' AND constraint_name = 'ck_places_state'") == 1
            assert await db.fetchval(
                "SELECT count(*) FROM information_schema.table_constraints "
                "WHERE table_name = 'chats' AND constraint_name = 'uq_chats_place'") == 1
            assert await db.fetchval(
                "SELECT count(*) FROM pg_indexes WHERE indexname = 'ix_places_state_last_used'") == 1

            place = uuid.uuid4()
            await db.execute("INSERT INTO places (id) VALUES ($1)", place)
            row = await db.fetchrow(
                "SELECT state, github, image, last_used_at FROM places WHERE id = $1", place)
            assert row["state"] == "off" and row["github"] is False
            assert row["image"] is None and row["last_used_at"] is None

            with raises(CheckViolationError):
                await db.execute("INSERT INTO places (id, state) VALUES ($1, 'dreaming')", uuid.uuid4())

            await db.execute("UPDATE chats SET place_id = $1 WHERE id = $2", place, one)
            with raises(UniqueViolationError):
                await db.execute("UPDATE chats SET place_id = $1 WHERE id = $2", place, two)

            await db.execute("DELETE FROM places WHERE id = $1", place)
            assert await db.fetchval("SELECT place_id FROM chats WHERE id = $1", one) is None

            # Down with only "off" places works and keeps both chats.
            kept = uuid.uuid4()
            await db.execute("INSERT INTO places (id) VALUES ($1)", kept)
            await db.execute("UPDATE chats SET place_id = $1 WHERE id = $2", kept, one)
            _alembic(url, "downgrade", "0245_chat_moves")
            await db.reload_schema_state()
            assert await db.fetchval(
                "SELECT count(*) FROM information_schema.tables WHERE table_name = 'places'") == 0
            assert await db.fetchval(
                "SELECT count(*) FROM information_schema.columns "
                "WHERE table_name = 'chats' AND column_name = 'place_id'") == 0
            rows = await db.fetch("SELECT id, title FROM chats ORDER BY title")
            assert [(r["id"], r["title"]) for r in rows] == [(one, "one"), (two, "two")]

            # Down with a place "on" is refused and leaves everything as it was.
            _alembic(url, "upgrade", "0246_places")
            await db.reload_schema_state()
            running = uuid.uuid4()
            await db.execute("INSERT INTO places (id, state) VALUES ($1, 'on')", running)
            await db.execute("UPDATE chats SET place_id = $1 WHERE id = $2", running, one)
            done = _run_alembic(url, "downgrade", "0245_chat_moves")
            assert done.returncode != 0
            assert "not off" in (done.stdout + done.stderr)
            assert await db.fetchval("SELECT state FROM places WHERE id = $1", running) == "on"
            assert await db.fetchval("SELECT place_id FROM chats WHERE id = $1", one) == running
            assert await db.fetchval("SELECT version_num FROM alembic_version") == "0246_places"
        finally:
            await db.close()
    finally:
        await admin.execute(f'DROP DATABASE IF EXISTS "{name}" WITH (FORCE)')
        await admin.close()
