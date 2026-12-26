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
from tests.test_chat_place_new_chat import CHATS, _create, _ref, _send, _upload, new_chat_rig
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


async def _deleted_while(rig, place_id, meanwhile):
    """The place is deleted; right after it has read the place's files, ``meanwhile``
    runs and gets half a second (a lock it waits for is held that long)."""
    from app.services import reference_cleanup

    read, results = reference_cleanup.delete_references_for, []

    async def then_meanwhile(s, **owner):
        gone = await read(s, **owner)
        task = asyncio.create_task(meanwhile())
        with contextlib.suppress(TimeoutError):
            await asyncio.wait_for(asyncio.shield(task), 0.5)
        results.append(task)
        return gone

    reference_cleanup.delete_references_for = then_meanwhile
    try:
        assert (await rig.manager.delete(place_id)).status == "done"
    finally:
        reference_cleanup.delete_references_for = read
    return await results[0]


async def _nobodys() -> list:
    from sqlmodel import select

    from app.models.reference_file import ReferenceFile
    from tests.test_chat_core_write import _db

    async with _db() as s:
        return list((await s.exec(select(ReferenceFile).where(
            ReferenceFile.agent_id.is_(None), ReferenceFile.place_id.is_(None),
            ReferenceFile.task_id.is_(None), ReferenceFile.project_id.is_(None)))).all())


async def test_an_upload_while_its_place_is_deleted_answers_chat_gone_and_leaves_nothing(rig):
    from pathlib import Path

    from app.services.reference_ingest import references_root

    chat = await _create(rig)
    up = await _deleted_while(rig, chat.place_id, lambda: rig.client.post(
        f"{CHATS}/{chat.id}/attachments", files={"file": ("late.txt", b"late", "text/plain")}, headers=rig.auth))
    assert up.status_code == 404 and up.json()["detail"]["reason"] == "chat_gone", up.text
    assert await _nobodys() == []
    assert not list(Path(references_root()).rglob("*late.txt")), "nothing on disk"


async def test_a_take_over_while_its_place_is_deleted_answers_chat_gone_and_the_draft_stays(rig):
    up = await _upload(rig)
    file_id = up.json()["id"]
    chat = await _create(rig)
    sent = await _deleted_while(rig, chat.place_id, lambda: _send(rig, chat, files=[file_id]))
    assert sent.status_code == 404 and sent.json()["detail"]["reason"] == "chat_gone", sent.text
    assert await _nobodys() == []
    assert (await _ref(file_id)).agent_id == rig.agent.id, "still the agent's draft"
