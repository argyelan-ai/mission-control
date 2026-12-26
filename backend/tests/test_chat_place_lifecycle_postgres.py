"""ADR-121, P6 step 4, on real Postgres: every test of the place's life
around its chat again, with the place locks as they run in production
(session advisory locks on a connection of their own) and the round's
queries on the real database."""
from __future__ import annotations

import pytest

from app.config import settings
from app.services.place_locks import PgLocks
from tests.conftest import test_engine
from tests.test_chat_place_lifecycle import *  # noqa: F403 — the same tests, here with these locks
from tests.test_chat_place_send import make_rig
from tests.test_fs_index_postgres import pytestmark  # noqa: F401  only on the Postgres lane


@pytest.fixture
async def rig(tmp_path, monkeypatch, make_agent, client, redis):  # noqa: F811 — the locks of production
    monkeypatch.setattr(settings, "chat_media_root", str(tmp_path / "media"), raising=False)
    rig = await make_rig(tmp_path, monkeypatch, make_agent, client, locks=PgLocks(test_engine), redis=redis)
    rig.redis = redis
    return rig
