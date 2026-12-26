"""Migration 0248 on Postgres: ``reference_files.place_id``, up and down with
real alembic on a database of its own, made and dropped here (as 0246)."""
from __future__ import annotations

import os
import uuid

from pytest import raises

from tests.test_fresh_install_seed import _admin_url
from tests.test_fs_index_postgres import pytestmark  # noqa: F401  only on the Postgres lane
from tests.test_places_migration_0246 import _alembic, _run_alembic
from tests.test_places_postgres import _url_for


async def test_the_place_of_a_file_up_and_down_without_a_rewrite():
    import asyncpg

    base = os.environ["MC_TEST_DATABASE_URL"]
    name = f"test_refplace_{uuid.uuid4().hex[:8]}"
    url = _url_for(name)
    admin = await asyncpg.connect(_admin_url(base))
    try:
        await admin.execute(f'CREATE DATABASE "{name}"')
        _alembic(url, "upgrade", "0247_chat_sent_handed")
        db = await asyncpg.connect(url.replace("+asyncpg", ""))
        try:
            old = uuid.uuid4()
            await db.execute("INSERT INTO reference_files (id, rel_path, original_name, size, uploaded_by) "
                             "VALUES ($1, 'agent/x/a.txt', 'a.txt', 1, 'user')", old)
            before = await db.fetchval("SELECT relfilenode FROM pg_class WHERE relname = 'reference_files'")

            _alembic(url, "upgrade", "0248_reference_files_place")
            await db.reload_schema_state()
            col = await db.fetchrow("SELECT is_nullable, data_type, column_default FROM information_schema.columns "
                                    "WHERE table_name = 'reference_files' AND column_name = 'place_id'")
            assert (col["is_nullable"], col["data_type"], col["column_default"]) == ("YES", "uuid", None)
            after = await db.fetchval("SELECT relfilenode FROM pg_class WHERE relname = 'reference_files'")
            assert after == before, "adding the column rewrote the table"
            assert await db.fetchval("SELECT place_id FROM reference_files WHERE id = $1", old) is None
            rule = await db.fetchval(
                "SELECT confdeltype::text FROM pg_constraint WHERE conname = 'fk_reference_files_place_id_places'")
            assert rule == "n", "ON DELETE SET NULL: a file never blocks the delete of its place"
            indexes = await db.fetch("SELECT indexdef FROM pg_indexes WHERE tablename = 'reference_files'")
            assert not [i for i in indexes if "place_id" in i["indexdef"]]

            place, filed = uuid.uuid4(), uuid.uuid4()
            await db.execute("INSERT INTO places (id) VALUES ($1)", place)
            await db.execute("INSERT INTO reference_files (id, place_id, rel_path, original_name, size, uploaded_by) "
                             "VALUES ($1, $2, 'place/p/b.txt', 'b.txt', 1, 'chat-draft')", filed, place)
            done = _run_alembic(url, "downgrade", "0247_chat_sent_handed")
            assert done.returncode != 0 and "filed by a place" in done.stderr
            await db.execute("DELETE FROM places WHERE id = $1", place)
            assert await db.fetchval("SELECT place_id FROM reference_files WHERE id = $1", filed) is None
            await db.execute("DELETE FROM reference_files WHERE id = $1", filed)

            _alembic(url, "downgrade", "0247_chat_sent_handed")
            await db.reload_schema_state()
            with raises(asyncpg.UndefinedColumnError):
                await db.fetchval("SELECT place_id FROM reference_files")
            assert await db.fetchval("SELECT count(*) FROM reference_files") == 1
            _alembic(url, "upgrade", "0248_reference_files_place")
        finally:
            await db.close()
    finally:
        await admin.execute(f'DROP DATABASE IF EXISTS "{name}" WITH (FORCE)')
        await admin.close()
