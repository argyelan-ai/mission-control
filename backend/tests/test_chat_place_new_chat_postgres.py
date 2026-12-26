"""ADR-121, P6 step 3b, on real Postgres: the New chat view's walk again with
the locks of production, and two chats that name the same draft at once."""
from __future__ import annotations

import asyncio
import contextlib

import pytest

from app.services import chat_messages
from app.services.place_locks import PgLocks
from tests.conftest import test_engine
from tests.test_chat_place_new_chat import *  # noqa: F403 — the same tests, here with these locks
from tests.test_chat_place_new_chat import _create, _ref, _send, _upload, new_chat_rig
from tests.test_fs_index_postgres import pytestmark  # noqa: F401  only on the Postgres lane


@pytest.fixture
async def rig(tmp_path, monkeypatch, make_agent, client):  # noqa: F811 — the locks of production
    return await new_chat_rig(tmp_path, monkeypatch, make_agent, client, locks=PgLocks(test_engine))


async def test_two_chats_naming_one_draft_at_once_one_gets_it(rig, monkeypatch):
    up = await _upload(rig)
    file_id = up.json()["id"]
    first, second = await _create(rig), await _create(rig)
    # Each waits, once it has read the draft, until the other has read it too
    # (or a second has gone by): a draft that is not held while it is taken
    # over would be read by both, and both would take it.
    arrived, both, draft_of = [], asyncio.Event(), chat_messages._draft_of

    async def meeting(db, agent_id, file_id):
        ref = await draft_of(db, agent_id, file_id)
        arrived.append(ref)
        if len(arrived) >= 2:
            both.set()
        with contextlib.suppress(TimeoutError):
            await asyncio.wait_for(both.wait(), 1.0)
        return ref

    monkeypatch.setattr(chat_messages, "_draft_of", meeting)
    answers = await asyncio.gather(_send(rig, first, files=[file_id]), _send(rig, second, files=[file_id]))
    codes = sorted(a.status_code for a in answers)
    assert codes == [200, 422], [a.text for a in answers]
    lost = next(a for a in answers if a.status_code == 422)
    assert lost.json()["detail"]["reason"] == "attachment_unknown"
    won = first if answers[0].status_code == 200 else second
    ref = await _ref(file_id)
    assert (ref.place_id, ref.agent_id) == (won.place_id, None)
    assert [r is not None for r in arrived] == [True, False], "the second found it taken"
