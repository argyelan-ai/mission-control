"""ADR-121, P6 step 3, on real Postgres: every test of the send seam again,
with the place locks as they run in production (session advisory locks on
a connection of their own). A request that holds a place and writes rows
must never wait for itself."""
from __future__ import annotations

import pytest

from app.services.place_locks import PgLocks
from tests.conftest import test_engine
from tests.test_chat_place_send import *  # noqa: F403 — the same tests, here with these locks
from tests.test_chat_place_send import make_rig
from tests.test_fs_index_postgres import pytestmark  # noqa: F401  only on the Postgres lane


@pytest.fixture
async def rig(tmp_path, monkeypatch, make_agent, client):  # noqa: F811 — the locks of production
    return await make_rig(tmp_path, monkeypatch, make_agent, client, locks=PgLocks(test_engine))
