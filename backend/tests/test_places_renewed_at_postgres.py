"""Migration 0249 on Postgres: ``places.renewed_at``, up and down with real
alembic on a database of its own; the model says the same type."""
from __future__ import annotations

import os
import uuid

from pytest import raises

from tests.test_fresh_install_seed import _admin_url
from tests.test_fs_index_postgres import pytestmark  # noqa: F401  only on the Postgres lane
from tests.test_places_migration_0246 import _alembic
from tests.test_places_postgres import _url_for


async def test_renewed_at_up_and_down_without_a_rewrite():
    import asyncpg
    from sqlalchemy.dialects import postgresql

    from app.models.chat_place import ChatPlace

    base = os.environ["MC_TEST_DATABASE_URL"]
    name = f"test_renewed_{uuid.uuid4().hex[:8]}"
    url = _url_for(name)
    admin = await asyncpg.connect(_admin_url(base))
    try:
        await admin.execute(f'CREATE DATABASE "{name}"')
        _alembic(url, "upgrade", "0248_reference_files_place")
        db = await asyncpg.connect(url.replace("+asyncpg", ""))
        try:
            place = uuid.uuid4()
            await db.execute("INSERT INTO places (id, state) VALUES ($1, 'on')", place)
            before = await db.fetchval("SELECT relfilenode FROM pg_class WHERE relname = 'places'")
            _alembic(url, "upgrade", "0249_places_renewed_at")
            await db.reload_schema_state()
            col = await db.fetchrow("SELECT is_nullable, data_type, column_default FROM information_schema.columns "
                                    "WHERE table_name = 'places' AND column_name = 'renewed_at'")
            assert (col["is_nullable"], col["data_type"], col["column_default"]) == (
                "YES", "timestamp with time zone", None)
            model = ChatPlace.__table__.columns["renewed_at"].type.compile(dialect=postgresql.dialect())
            assert model == "TIMESTAMP WITH TIME ZONE"
            assert await db.fetchval("SELECT relfilenode FROM pg_class WHERE relname = 'places'") == before
            assert await db.fetchval("SELECT renewed_at FROM places WHERE id = $1", place) is None

            _alembic(url, "downgrade", "0248_reference_files_place")
            await db.reload_schema_state()
            with raises(asyncpg.UndefinedColumnError):
                await db.fetchval("SELECT renewed_at FROM places")
            assert await db.fetchval("SELECT state FROM places WHERE id = $1", place) == "on"
        finally:
            await db.close()
    finally:
        await admin.execute(f'DROP DATABASE IF EXISTS "{name}" WITH (FORCE)')
        await admin.close()
