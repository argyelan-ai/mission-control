"""A chat that belongs to the chat core while the core is not ``on``: it
stands still, and nobody may overlook that (``chat_core/home.py``)."""
from __future__ import annotations

import asyncio
import json
import logging
from types import SimpleNamespace

import pytest
from sqlalchemy import text

from app.config import settings
from app.models.chat_record import Chat
from app.services import agent_chat_input, chat_compare, chat_journals, chat_messages, chat_switch
from app.services.chat_core import handover, home, ingest
from app.services.chat_record_import import import_all
from app.utils import utcnow
from tests.chat_journal_kit import from_before  # noqa: F401 — fixture used by name
from tests.test_chat_core_compare import lay, load
from tests.test_chat_core_handover import halves, moved_case, picture, place  # noqa: F401 — fixture used by name
from tests.test_chat_core_write import _db
from tests.test_chat_messages import ID, _no, _set, chat, daemon, rows  # noqa: F401 — fixtures used by name
from tests.test_chat_record import flag_on, host_home  # noqa: F401 — fixtures used by name

pytestmark = [pytest.mark.asyncio, pytest.mark.usefixtures("flag_on", "host_home")]

PAUSED = _no(409, "chat_paused")


@pytest.fixture(params=["shadow", "off"])
async def paused(chat, monkeypatch, request):  # noqa: F811
    monkeypatch.setattr(chat_messages, "_SEEN_PAUSED", {})
    async with _db() as s:
        (await s.get(Chat, chat.id)).core_since = utcnow()
        await s.commit()
    monkeypatch.setattr(settings, "chat_core_mode", request.param)
    return chat


async def test_nothing_is_taken_that_would_be_left_lying(paused, daemon):  # noqa: F811
    assert await paused.send("precious") == PAUSED
    assert await rows() == [] and daemon.seen == [], "neither stored nor sent"


async def test_not_once_more_either(paused, daemon, monkeypatch):  # noqa: F811
    mode = settings.chat_core_mode
    monkeypatch.setattr(settings, "chat_core_mode", "on")
    daemon.busy = True
    await paused.send("precious")
    daemon.restart()
    await _set(state="lost")
    monkeypatch.setattr(settings, "chat_core_mode", mode)
    assert await paused.again() == PAUSED and len(daemon.seen) == 1
    assert (await paused.send("precious"))[1]["duplicate"] is True, "what MC has it still says"
    assert (await paused.back())[1]["text"] == "precious", "and gives back"


async def test_no_other_way_leads_there(paused, daemon):  # noqa: F811
    for chat_id in (None, str(paused.id)):
        with pytest.raises(agent_chat_input.ChatPausedError):
            await agent_chat_input.send_text(paused.agent, "typed", origin="operator", **({"chat_id": chat_id} if chat_id else {}))
    async with _db() as s:
        row = await s.get(Chat, paused.id)
        for move in (chat_switch.request_switch(s, paused.user, row, harness="omp", runtime_id=None, model="m"),
                     chat_switch.switch_back(s, paused.user, row)):
            with pytest.raises(chat_switch.SwitchError) as no:
                await move
            assert (no.value.status, no.value.code) == (409, "chat_paused")
    assert daemon.seen == [] and await rows() == []


@pytest.mark.parametrize("way", ["request", "back"])
async def test_a_move_between_the_look_and_the_lock_of_a_switch_is_seen(chat, daemon, monkeypatch, way):  # noqa: F811
    """The chat moves just after the switch looked and before it holds the
    chat's row: under the lock it looks again, at the chat as it is now."""
    monkeypatch.setattr(settings, "chat_core_mode", "shadow")
    real = chat_switch._upkeep

    async def and_the_chat_moves(*a, **kw):
        async with _db() as other:  # what the move commits
            (await other.get(Chat, chat.id)).core_since = utcnow()
            await other.commit()
        return await real(*a, **kw)

    monkeypatch.setattr(chat_switch, "_upkeep", and_the_chat_moves)

    async def any_pair(*a, **kw):  # the pair asked for is fine: only the pause is in question
        return None

    monkeypatch.setattr(chat_switch, "_check_pair", any_pair)
    async with _db() as s:
        row = await s.get(Chat, chat.id)
        assert not home.paused(row)
        with pytest.raises(chat_switch.SwitchError) as no:
            if way == "request":
                await chat_switch.request_switch(s, chat.user, row, harness="omp", runtime_id=None, model="m")
            else:
                await chat_switch.switch_back(s, chat.user, row)
    assert (no.value.status, no.value.code) == (409, "chat_paused")


async def test_the_old_view_and_the_voice_hear_why(paused, daemon, monkeypatch):  # noqa: F811
    from app.routers import agent_chat, voice_live

    async with _db() as s:
        agent = await s.get(type(paused.agent), paused.agent.id)
        said = await agent_chat.post_chat_input(
            agent.id, agent_chat.ChatInputBody(text="typed"), SimpleNamespace(headers={}, client=None), current_user=paused.user, session=s)
    assert (said.status_code, json.loads(said.body)) == (409, {"reason": "chat_paused"})
    assert "chat_paused" in voice_live._NOT_DELIVERED_SAY and daemon.seen == []


async def test_a_database_that_is_away_stops_no_other_chat(chat, daemon, monkeypatch):  # noqa: F811
    monkeypatch.setattr(settings, "chat_core_mode", "off")
    monkeypatch.setattr(chat_messages, "_SEEN_PAUSED", {})

    async def gone(*_a):
        raise OSError("away")

    monkeypatch.setattr(chat_messages, "_chat_of", gone)
    await agent_chat_input.send_text(chat.agent, "typed", origin="operator")
    assert [m["text"] for m in daemon.seen] == ["typed"]


async def test_a_pause_that_was_seen_holds_while_nobody_can_look(paused, daemon, monkeypatch):  # noqa: F811
    with pytest.raises(agent_chat_input.ChatPausedError):
        await agent_chat_input.send_text(paused.agent, "typed", origin="operator")

    async def gone(*_a):
        raise OSError("away")

    monkeypatch.setattr(chat_messages, "_chat_of", gone)
    with pytest.raises(agent_chat_input.ChatPausedError):
        await agent_chat_input.send_text(paused.agent, "typed", origin="operator")
    assert daemon.seen == []


async def test_the_old_view_knows_it_before_anything_is_typed(paused, monkeypatch):  # noqa: F811
    from app.routers import agent_chat

    async def no_file(_agent_id, _session):
        return paused.agent, None, None

    monkeypatch.setattr(agent_chat, "_resolve_transcript_path", no_file)
    monkeypatch.setattr(agent_chat.fresh_session, "marked_at", lambda _a: 1.0)
    monkeypatch.setattr(agent_chat.fresh_session, "is_stale", lambda *_a: True)
    async with _db() as s:
        page = await agent_chat.get_chat_history(paused.agent.id, limit=10, before_uuid=None, current_user=paused.user, session=s)
        assert page["paused"] is True
        (await s.get(Chat, paused.id)).core_since = None
        await s.commit()
        page = await agent_chat.get_chat_history(paused.agent.id, limit=10, before_uuid=None, current_user=paused.user, session=s)
        assert page["paused"] is False


async def test_it_is_said_at_the_chat(paused, client):  # noqa: F811
    state = (await paused.call("GET", "/entries"))[1]["state"]
    assert (state["paused"], state["canSend"]) == (True, True)
    assert (await paused.call("GET", "/history"))[1]["chat"]["paused"] is True
    async with _db() as s:
        from app.services import chat_record

        assert [c["paused"] for c in await chat_record.list_chats(s, paused.user, limit=5)] == [True]


@pytest.mark.parametrize("change", ["the core is on", "never moved", "no record at all"])
async def test_only_that_is_paused(chat, daemon, monkeypatch, change):  # noqa: F811
    monkeypatch.setattr(settings, "chat_core_mode", "on" if change == "the core is on" else "shadow")
    monkeypatch.setattr(settings, "chat_record_enabled", change != "no record at all")
    async with _db() as s:
        row = await s.get(Chat, chat.id)
        row.core_since = None if change == "never moved" else utcnow()
        assert not home.paused(row)
        await s.commit()
        assert await home.paused_chats(s) == []


async def test_the_start_and_the_report_say_it_loudly(paused, caplog):  # noqa: F811
    await home.say_paused()
    (said,) = [r for r in caplog.records if r.levelno == logging.ERROR]
    assert "CHATS ARE PAUSED: 1 " in said.getMessage() and str(paused.id) in said.getMessage() and "back all" in said.getMessage()
    async with _db() as s:
        found = await home.paused_chats(s)
    report = chat_compare.Report(utcnow(), utcnow(), settings.chat_core_mode, paused=found)
    assert f"! 1 CHATS ARE PAUSED: they belong to the new record, and it is not switched on (CHAT_CORE_MODE={settings.chat_core_mode})" \
        in chat_compare.as_text(report)
    assert chat_compare.as_dict(report)["paused"] == [{"chatId": str(paused.id), "title": "own"}]


async def test_a_good_start_says_nothing(chat, caplog, monkeypatch):  # noqa: F811
    for mode in ("off", "on"):
        monkeypatch.setattr(settings, "chat_core_mode", mode)
        await home.say_paused()
    assert not caplog.records


# ── The way back from exactly there ──────────────────────────────────────


@pytest.mark.postgres
@pytest.mark.usefixtures("from_before")
@pytest.mark.parametrize("mode", ["shadow", "off"])
async def test_all_at_once_come_back_with_nothing_running(place, monkeypatch, capsys, mode):  # noqa: F811
    """The mode is back already, no worker runs, and one of them cannot."""
    chats = [await moved_case(place), await moved_case(place, "story"), await place.add(second_story())]
    await place.read_all()
    for one in chats:
        await handover.hand_over(one.id)
    monkeypatch.setattr(settings, "chat_core_mode", mode)
    async with _db() as s:
        assert len(await home.paused_chats(s)) == 3
        assert (await chat_compare.compare_all(since=utcnow())).paused, "the report looks for itself"
    chats[1].paths["today"].rename(chats[1].paths["today"].with_suffix(".away"))
    own = chats[1].paths["own"]
    own.rename(own.with_suffix(".away"))

    assert await handover._main("back", "all") == 1
    said = capsys.readouterr().out
    assert "2 of 3 done." in said and f"{chats[1].id}: NOT DONE, nothing was changed: old_copy_incomplete" in said
    assert [(await picture(c.id))["core"] for c in chats] == [False, True, False]

    chats[1].paths["today"].with_suffix(".away").rename(chats[1].paths["today"])
    own.with_suffix(".away").rename(own)
    assert await handover._main("back", str(chats[1].id)) == 0
    async with _db() as s:
        assert await home.paused_chats(s) == []
    for one in chats:
        assert (await picture(one.id))["rows"], "and what was said is there"
    assert await handover._main("back", "all") == 0 and "0 of 0 done." in capsys.readouterr().out


@pytest.mark.postgres
@pytest.mark.usefixtures("from_before")
async def test_an_old_worker_that_still_reads_puts_nothing_into_it(place):  # noqa: F811
    """The backend is new already. The worker of before still has ``on`` (so
    does this process) and reads what the agent writes meanwhile."""
    first, whole = halves(load("story"), 28)
    chat = await place.add(first)  # noqa: F811
    await place.read_all()
    await handover.hand_over(chat.id)
    lay(place.root, whole)

    async def old_worker() -> None:
        for _ in range(60):
            for source in await chat_journals.sources():
                try:
                    await ingest.ingest(source, lines=1)
                except ingest.NotNow:
                    pass
            await asyncio.sleep(0)

    worker = asyncio.create_task(old_worker())
    await asyncio.sleep(0.05)
    assert await handover._main("back", "all") == 0
    await worker
    back = await picture(chat.id)
    assert not back["core"] and not [k for k, *_ in back["rows"] if k.startswith(("msg:", "turn:", "text:"))]
    async with _db() as s:
        await s.execute(text("DELETE FROM chat_events"))
        await s.execute(text("UPDATE chat_sessions SET imported_bytes = 0"))
        await s.commit()
        await import_all(s)
    assert back["rows"] == (await picture(chat.id))["rows"], "exactly what it would have without the core"


def second_story() -> dict:
    native = next(x["session"] for x in load("queue")["journal"] if x["type"] == "opened")
    return json.loads(json.dumps(load("queue")).replace(native, native[:-4] + "beef"))
