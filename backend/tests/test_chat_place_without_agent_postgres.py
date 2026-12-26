"""ADR-121, P6: a chat with a place outlives the agent it was begun on, on
real Postgres: the ON DELETE SET NULL of ``chats.legacy_agent_id`` is the
database's own, and the place locks are the ones of production."""
from __future__ import annotations

import pytest

from app.services.place_locks import PgLocks
from tests.conftest import test_engine
from tests.test_chat_place_send import make_rig
from tests.test_chat_place_without_agent import *  # noqa: F403 — the same tests, here on Postgres
from tests.test_fs_index_postgres import pytestmark  # noqa: F401  only on the Postgres lane


@pytest.fixture
async def rig(tmp_path, monkeypatch, make_agent, client):  # noqa: F811 — the locks of production
    return await make_rig(tmp_path, monkeypatch, make_agent, client, locks=PgLocks(test_engine))
