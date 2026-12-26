"""Migration 0247 on Postgres: ``chat_sent_messages.handed_at``, up and down
with real alembic on a database of its own, made and dropped here (as 0246)."""
from __future__ import annotations

import os
import uuid

from pytest import raises

from tests.test_fresh_install_seed import _admin_url
from tests.test_fs_index_postgres import pytestmark  # noqa: F401  only on the Postgres lane
from tests.test_places_migration_0246 import _alembic
from tests.test_places_postgres import _url_for


async def test_the_mark_of_a_hand_over_up_and_down_without_a_rewrite():
    import asyncpg

    base = os.environ["MC_TEST_DATABASE_URL"]
    name = f"test_handed_{uuid.uuid4().hex[:8]}"
    url = _url_for(name)
    admin = await asyncpg.connect(_admin_url(base))
    try:
        await admin.execute(f'CREATE DATABASE "{name}"')
        _alembic(url, "upgrade", "0246_places")
        db = await asyncpg.connect(url.replace("+asyncpg", ""))
        try:
            chat, row = uuid.uuid4(), uuid.uuid4()
            await db.execute("INSERT INTO chats (id, title, next_seq, pinned, agent_default) VALUES ($1, 't', 1, false, false)", chat)
            await db.execute("INSERT INTO chat_sent_messages (id, chat_id, message_id, text, attachments, accepted_at, asked_at) "
                             "VALUES ($1, $2, 'm', 'x', '[]', now(), now())", row, chat)
            before = await db.fetchval("SELECT relfilenode FROM pg_class WHERE relname = 'chat_sent_messages'")

            _alembic(url, "upgrade", "0247_chat_sent_handed")
            await db.reload_schema_state()
            col = await db.fetchrow("SELECT is_nullable, data_type, column_default FROM information_schema.columns "
                                    "WHERE table_schema = 'public' AND table_name = 'chat_sent_messages' "
                                    "AND column_name = 'handed_at'")
            assert (col["is_nullable"], col["data_type"], col["column_default"]) == (
                "YES", "timestamp with time zone", None)
            after = await db.fetchval("SELECT relfilenode FROM pg_class WHERE relname = 'chat_sent_messages'")
            assert after == before, "adding the column rewrote the table"
            assert await db.fetchval("SELECT handed_at FROM chat_sent_messages WHERE id = $1", row) is None
            indexes = await db.fetch("SELECT indexdef FROM pg_indexes WHERE tablename = 'chat_sent_messages'")
            assert not [i for i in indexes if "handed_at" in i["indexdef"]]
            # The shadow copies chats, sessions and events, not this table: nothing to add there.
            shadowed = await db.fetchval("SELECT count(*) FROM information_schema.tables "
                                         "WHERE table_schema = 'chat_shadow' AND table_name = 'chat_sent_messages'")
            assert shadowed == 0

            _alembic(url, "downgrade", "0246_places")
            await db.reload_schema_state()
            with raises(asyncpg.UndefinedColumnError):
                await db.fetchval("SELECT handed_at FROM chat_sent_messages")
            assert await db.fetchval("SELECT count(*) FROM chat_sent_messages") == 1
            _alembic(url, "upgrade", "0247_chat_sent_handed")
        finally:
            await db.close()
    finally:
        await admin.execute(f'DROP DATABASE IF EXISTS "{name}" WITH (FORCE)')
        await admin.close()
