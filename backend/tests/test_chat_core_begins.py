"""A chat that begins in the chat core: made there with its first message,
never written by today's writers (``chats.core_since`` from the start)."""
from __future__ import annotations

import asyncio
import hashlib
import io
import json
import os
import random
import uuid
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest
from sqlalchemy import text
from sqlmodel import func, select

from app.config import settings
from app.models.agent import Agent
from app.models.chat_record import Chat, ChatEvent, ChatMove, ChatSession, ChatSetAside
from app.services import chat_compare, chat_compare_nights, chat_journals, chat_record
from app.services.acp_chat_transport import AcpChatUnreachableError
from app.services.chat_core import handover, ingest, shadow, write
from app.services.chat_core.journal import CutUnknown, begun_in
from app.services.chat_record_import import agent_snapshot, import_all
from app.utils import utcnow
from tests.chat_journal_kit import entries, from_before, to_end, words_kept  # noqa: F401 — fixture used by name
from tests.test_chat_core_compare import lay
from tests.test_chat_core_compare import load as recorded
from tests.test_chat_core_handover import picture, place, said  # noqa: F401 — fixture used by name
from tests.test_chat_core_read import _user
from tests.test_chat_core_write import _db
from tests.test_chat_record import flag_on, host_home  # noqa: F401 — fixtures used by name

pytestmark = [pytest.mark.asyncio, pytest.mark.postgres, pytest.mark.usefixtures("flag_on", "from_before")]

CHATS = "/api/v1/chat-record/chats"
JOURNAL = {"ok": True, "busy": False, "messageIds": True, "journal": {"ok": True}}


def _picture() -> bytes:
    from PIL import Image

    out = io.BytesIO()
    Image.new("RGB", (8, 8), "red").save(out, format="WEBP")
    return out.getvalue()


PICTURE = _picture()
SHOT, SHA = "446153bb942a9e716298241812956431420eb0e5a70153df96a8c8252ea96f30", hashlib.sha256(PICTURE).hexdigest()


def load(case: str) -> dict[str, list[dict]]:
    """A recorded session with message ids of its own: the recordings all
    begin with ``m-1``. And with the picture that :func:`lay_picture` has."""
    said_ = json.dumps(recorded(case)).replace('"m-', f'"{case}-m-').replace('"msg:m-', f'"msg:{case}-m-')
    return json.loads(said_.replace(SHOT, SHA))


def lay_picture(root) -> None:
    folder = root / "--workspace--" / ".mc" / "media"
    folder.mkdir(parents=True, exist_ok=True)
    (folder / f"{SHA}.webp").write_bytes(PICTURE)


@pytest.fixture
def program(monkeypatch):
    """What the agent's running program says about itself."""
    says = SimpleNamespace(state=dict(JOURNAL), asked=0)

    async def state():
        says.asked += 1
        if isinstance(says.state, Exception):
            raise says.state
        return says.state

    monkeypatch.setattr(chat_journals, "transport_for", lambda _agent, **_kw: SimpleNamespace(state=state))
    return says


@pytest.fixture
async def api(client):
    _u, auth = await _user(role="admin")

    async def call(method, path, **kw):
        got = await client.request(method, path, headers=auth, **kw)
        return got.status_code, got.json()

    return call


@pytest.fixture
def strangers(monkeypatch):
    """Every row of a transcript that today's writers have put into the record: (chat, key)."""
    wrote, real = [], write.put_entries

    async def watched(session, chat, row_id, rows, *, last_state_counts=False):
        if not last_state_counts and not shadow.is_shadow(session):
            wrote.extend((chat.id, r["source_key"]) for r in rows if not chat_record.is_mc_key(r["source_key"]))
        return await real(session, chat, row_id, rows, last_state_counts=last_state_counts)

    monkeypatch.setattr(write, "put_entries", watched)
    monkeypatch.setattr(chat_record.core_write, "put_entries", watched)
    return wrote


@pytest.fixture
def begin(place, program, api, monkeypatch):  # noqa: F811
    lay_picture(place.root)
    monkeypatch.setattr(chat_journals, "BINDING_COMES_S", 1e9)  # the recordings are old
    chat_journals._awaited.clear()
    chat_journals._told.clear()

    async def make(**more) -> uuid.UUID:
        status, chat = await api("POST", CHATS, json={"agentId": str(place.agent.id), "core": True, **more})
        assert status == 201, chat
        return uuid.UUID(chat["id"])
    return make


async def pin(chat_id, native) -> None:
    async with _db() as s:
        await chat_record.pin_native_session(s, await s.get(Chat, chat_id), native)
        await s.commit()


async def count(what, *where) -> int:
    async with _db() as s:
        return (await s.exec(select(func.count()).select_from(what).where(*where))).one()


# ── Made there, or not at all ────────────────────────────────────────────


async def test_one_more_word_and_the_chat_is_the_cores_from_the_start(place, program, api):  # noqa: F811
    status, chat = await api("POST", CHATS, json={"agentId": str(place.agent.id), "title": "Mine", "core": True})
    assert (status, chat["core"], chat["title"], chat["paused"]) == (201, True, "Mine", False)
    async with _db() as s:
        row = await s.get(Chat, uuid.UUID(chat["id"]))
        assert row.core_since == row.created_at and row.agent_default is False and row.harness == "omp"
    listed = (await api("GET", CHATS))[1]
    assert listed["coreOn"] is True and {c["id"]: c["core"] for c in listed["chats"]}[chat["id"]] is True


async def test_without_the_word_nothing_changes(place, program, api):  # noqa: F811
    for more in ({}, {"core": False}):
        status, chat = await api("POST", CHATS, json={"agentId": str(place.agent.id), **more})
        assert (status, chat["core"]) == (201, False)
    assert program.asked == 0 and await count(Chat, Chat.core_since.is_not(None)) == 0


@pytest.mark.parametrize("why, reason, status", [
    ("shadow", "core_is_not_on", 409), ("off", "core_is_not_on", 409), ("an old image", "no_journal", 409),
    ("no ids", "no_journal", 409), ("another harness", "no_journal", 409), ("down", "agent_unreachable", 503),
    ("it says no", "agent_unreachable", 503)])
async def test_what_cannot_begin_there_is_refused_before_there_is_a_chat(
    place, program, api, make_agent, monkeypatch, why, reason, status,  # noqa: F811
):
    agent = place.agent
    if why in ("shadow", "off"):
        monkeypatch.setattr(settings, "chat_core_mode", why)
    elif why == "an old image":
        del program.state["journal"]
    elif why == "no ids":
        program.state["messageIds"] = False
    elif why == "another harness":
        agent = await make_agent(name="Claude", slug="claude-a", harness="claude")
    else:
        program.state = AcpChatUnreachableError("gone") if why == "down" else {"ok": False, "error": "not_started"}
    before = await count(Chat)
    assert await api("POST", CHATS, json={"agentId": str(agent.id), "core": True}) == (status, {"detail": {"reason": reason}})
    assert await count(Chat) == before
    assert (await api("GET", CHATS))[1]["coreOn"] is (why not in ("shadow", "off"))


async def test_a_journal_that_is_broken_in_another_chat_is_a_journal(place, program, begin):  # noqa: F811
    program.state["journal"] = {"ok": False, "problem": {"code": "disk_full"}}
    assert await begin()


# ── Written by the core alone ────────────────────────────────────────────


async def _recorded(place, native) -> None:  # noqa: F811
    """An event of the session on the way of the live writer."""
    from app.services.transcript_adapters import adapter_for

    adapter = adapter_for(place.agent)
    path = next((place.root / "--workspace--" / ".mc").glob(f"*_{native}.jsonl"))
    live = chat_record.LiveRecorder(place.agent, adapter, path, session_factory=_db)
    await live.backfilled.wait()
    live.record(path, {"kind": "message", "uuid": "live-1", "role": "assistant", "text": "live", "ts": "2026-12-22T21:00:00Z"})
    await live.wait_idle()
    live.close()
    assert live.errors == 0


@pytest.mark.parametrize("case", ["story", "tools", "stop", "compact", "restart-1", "image", "plan", "queue"])
@pytest.mark.parametrize("first", ["the import", "the live writer", "the ingester"])
async def test_todays_writers_never_write_it(place, begin, strangers, case, first):  # noqa: F811
    chat_id = await begin()
    native, _paths = lay(place.root, load(case))
    await pin(chat_id, native)
    if first == "the live writer":
        await _recorded(place, native)
    elif first == "the ingester":
        for source in await chat_journals.sources():
            await to_end(source)
    await place.read_all()
    await _recorded(place, native)
    await place.read_all()
    assert [k for c, k in strangers if c == chat_id] == [] and await count(ChatSetAside) == 0
    shown = await entries(chat_id)
    assert shown and all(e["key"].split(":")[0] in {"msg", "e", "tool", "turn", "req", "card", "plan", "gap", "compaction", "loose", "job"}
                         for e in shown), {e["key"].split(":")[0] for e in shown}
    async with _db() as s:
        (row,) = (await s.exec(select(ChatSession).where(ChatSession.chat_id == chat_id))).all()
    assert row.writer == "core"


async def test_the_live_writer_asks_by_itself(place, begin, strangers, monkeypatch):  # noqa: F811
    """Its import of the file before has failed."""
    from app.services import chat_record_import

    chat_id = await begin()
    native, _paths = lay(place.root, load("tools"))
    await pin(chat_id, native)

    async def fails(*_a, **_k):
        raise OSError("the disk")

    monkeypatch.setattr(chat_record_import, "import_session_file", fails)
    from app.services.transcript_adapters import adapter_for

    path = next((place.root / "--workspace--" / ".mc").glob(f"*_{native}.jsonl"))
    live = chat_record.LiveRecorder(place.agent, adapter_for(place.agent), path, session_factory=_db)
    await live.backfilled.wait()
    live.record(path, {"kind": "message", "uuid": "live-1", "role": "assistant", "text": "live", "ts": "2026-12-22T21:00:00Z"})
    await live.wait_idle()
    live.close()
    assert live.errors and strangers == [] and await count(ChatEvent, ChatEvent.chat_id == chat_id) == 0
    async with _db() as s:
        (row,) = (await s.exec(select(ChatSession).where(ChatSession.chat_id == chat_id))).all()
    assert row.writer == "core"


@pytest.mark.parametrize("why", ["the seal is not known", "the cut is not known", "the database says no"])
@pytest.mark.parametrize("who", ["the import", "the live writer", "the pin"])
async def test_a_fault_while_asking_stops_none_of_todays_writers(place, begin, strangers, monkeypatch, caplog, who, why):  # noqa: F811
    """They go on as for a session without a journal, and the log says it."""
    from app.services import chat_record_import
    from app.services.transcript_adapters import adapter_for

    chat_id = await begin()
    native, _paths = lay(place.root, load("tools"))
    if who == "the pin":  # read before anybody knew whose session it is
        async with _db() as s:
            await import_all(s)
    else:
        await pin(chat_id, native)
    strangers.clear()

    def seal(*_a):
        raise RuntimeError("the seal of this place is not known")

    async def cut(*_a):
        raise CutUnknown("its journal cannot be read")

    async def database(db, *_a):
        await db.execute(text("SELECT no_such_column FROM chats"))

    if why == "the seal is not known":
        monkeypatch.setattr(chat_journals, "_journals_of", seal)
    elif why == "the cut is not known":
        monkeypatch.setattr(chat_journals, "_cut", cut)
    else:
        monkeypatch.setattr(handover, "take_over_session", database)
    if who == "the pin":
        await pin(chat_id, native)
    elif who == "the import":
        async with _db() as s:
            assert (await import_all(s)).errors == []
    else:
        async def fails(*_a, **_k):
            raise OSError("the disk")  # else its import comes first

        monkeypatch.setattr(chat_record_import, "import_session_file", fails)
        path = next((place.root / "--workspace--" / ".mc").glob(f"*_{native}.jsonl"))
        live = chat_record.LiveRecorder(place.agent, adapter_for(place.agent), path, session_factory=_db)
        await live.backfilled.wait()
        live.record(path, {"kind": "message", "uuid": "live-1", "role": "assistant", "text": "live", "ts": "2026-12-22T21:00:00Z"})
        await live.wait_idle()
        live.close()
    assert await count(ChatEvent, ChatEvent.chat_id == chat_id) > 0, "nothing is lost"
    async with _db() as s:
        (row,) = (await s.exec(select(ChatSession).where(ChatSession.chat_id == chat_id))).all()
    assert row.writer is None and "stays with today's writers" in caplog.text


@pytest.mark.parametrize("who", ["the import", "the live writer"])
async def test_what_came_before_the_session_was_pinned_does_not_come_along(place, begin, strangers, who):  # noqa: F811
    """Read by today's writers before anybody knew whose session it is: into
    the agent's own chat, and from there it goes, not into this one."""
    chat_id = await begin()
    native, _paths = lay(place.root, load("tools"))
    if who == "the import":
        async with _db() as s:
            await import_all(s)
    else:
        await _recorded(place, native)
    assert strangers, "it was read"
    strangers.clear()
    await pin(chat_id, native)
    await place.read_all()
    assert strangers == [] and await count(ChatEvent, ChatEvent.chat_id != chat_id) == 0
    assert await entries(chat_id)


async def test_a_later_session_without_a_journal_is_there_and_nothing_is_lost(place, begin, api):  # noqa: F811
    """The chat moved on to a program that writes none."""
    chat_id = await begin()
    native, _paths = lay(place.root, load("tools"))
    await pin(chat_id, native)
    await place.read_all()
    sides, before = load("story"), len(await entries(chat_id))
    later, paths = lay(place.root, sides)
    paths["journal"].unlink()
    async with _db() as s:
        (await s.get(Chat, chat_id)).native_session_id = later
        await s.commit()
    await place.read_all()
    status, page = await api("GET", f"{CHATS}/{chat_id}/entries?limit=500")
    assert status == 200 and len(page["entries"]) > before, "the new view gets them"
    texts = json.dumps(page["entries"], ensure_ascii=False)
    words = next(x["message"]["content"][0]["text"] for x in sides["today"]
                 if x.get("type") == "message" and x["message"]["role"] == "user" and isinstance(x["message"]["content"], list))
    assert words[:40] in texts
    async with _db() as s:
        rows = {r.native_session_id: r.writer for r in (await s.exec(select(ChatSession).where(ChatSession.chat_id == chat_id))).all()}
    assert rows == {native: "core", later: None}


async def test_todays_route_can_read_it_too(place, begin, api):  # noqa: F811
    """What an older MC would show of it: as far as it was written."""
    chat_id = await begin()
    native, _paths = lay(place.root, load("tools"))
    await pin(chat_id, native)
    await place.read_all()
    status, page = await api("GET", f"{CHATS}/{chat_id}/history")
    assert status == 200 and {"user", "assistant"} <= {(e.get("event") or e).get("role") for e in page["events"]}


# ── The way back, and there again ────────────────────────────────────────


@pytest.mark.parametrize("case", ["story", "tools", "stop", "compact", "image", "plan", "queue"])
async def test_back_it_is_whole_in_todays_view_and_can_go_there_again(place, begin, case):  # noqa: F811
    chat_id = await begin()
    native, _paths = lay(place.root, load(case))
    await pin(chat_id, native)
    await place.read_all()
    core = said(await entries(chat_id))
    await handover.take_back(chat_id)
    await place.read_all()
    back = [(e["key"], e["event"]) for e in await entries(chat_id)]
    # The same as a chat that was never the core's: all today's import makes of the copy.
    adapter = (await chat_journals.old_copies(place.agent)).adapter
    from app.services.chat_record_import import imported_items

    path = next((place.root / "--workspace--" / ".mc").glob(f"*_{native}.jsonl"))
    items, _ = imported_items(place.agent, adapter, path)
    assert sorted(k for k, _ in back) == sorted({k for k, _ in items})
    stamps = [e.get("ts") for _, e in back if e.get("ts")]
    assert stamps == sorted(stamps)
    await handover.hand_over(chat_id)
    await place.read_all()
    assert said(await entries(chat_id)) == core


async def test_a_long_life_there_and_back_and_there(place, begin, strangers):  # noqa: F811
    """Several sessions, one after the other: messages, steps, pictures, a
    plan, questions, a summary, a stop, a restart, a queue."""
    chat_id, natives = await begin(), []
    for case in ("story", "tools", "image", "plan", "compact", "stop", "restart-1", "queue", "four"):
        native, _paths = lay(place.root, load(case))
        natives.append(native)
        async with _db() as s:
            (await s.get(Chat, chat_id)).native_session_id = native
            await s.commit()
        await place.read_all()
    assert strangers == [] and len(set(natives)) == 9
    core = said(await entries(chat_id))
    kinds = {json.loads(e)["kind"] for _, _, e in core}
    assert {"message", "tool", "turn", "thinking", "compaction"} <= kinds, kinds
    counts = await handover.take_back(chat_id)
    await place.read_all()
    from app.services.chat_record_import import imported_items

    files = await chat_journals.old_copies(place.agent)
    should = {k for n in natives for k, _ in imported_items(place.agent, files.adapter, files[n])[0]}
    back = await entries(chat_id)
    assert any((e["event"].get("images") or e["event"].get("media")) for e in back), "the picture is there"
    assert {e["key"] for e in back} == should and counts["missing"] == counts["anew"] == counts["without_copy"] == 0
    async with _db() as s:
        stamps = [t for t in (await s.exec(select(ChatEvent.ts).where(ChatEvent.chat_id == chat_id).order_by(
            ChatEvent.ts.asc().nulls_first(), ChatEvent.seq))).all() if t]
    assert stamps == sorted(stamps)
    await handover.hand_over(chat_id)
    await place.read_all()
    # The recordings lie on top of each other in time; within a session the order is the journal's.
    assert sorted(said(await entries(chat_id))) == sorted(core)


# ── The nightly comparison ───────────────────────────────────────────────


async def test_there_is_nothing_to_compare_and_the_night_says_how_many(place, begin):  # noqa: F811
    chat_id = await begin()
    native, _ = lay(place.root, load("tools"))
    await pin(chat_id, native)
    await place.read_all()
    since = utcnow() - timedelta(days=3650)
    report = await chat_compare.compare_all(since=since)
    assert report.chats == [] and report.core_alone == 1 and report.unheard == []
    assert "1 lives in the new record alone" in chat_compare.as_text(report)
    assert chat_compare.as_dict(report)["coreAlone"] == 1
    # Beside another one the night is judged by that one.
    await place.add(load("story"))
    await place.read_all()
    night = await chat_compare_nights.run_if_due()
    assert (night["compared"], night["coreAlone"]) == (1, 1)
    assert chat_compare_nights.verdict_of(night) == chat_compare_nights.CLEAN, night
    assert "1 in the new record alone" in await chat_compare_nights.as_text(1)


async def test_a_moved_chat_is_still_compared(place, begin):  # noqa: F811
    chat = await place.add(load("tools"))
    await place.read_all()
    await handover.hand_over(chat.id)
    report = await chat_compare.compare_all(since=utcnow() - timedelta(days=3650))
    assert len(report.chats) == 1 and report.core_alone == 0


async def test_only_those_the_report_is_about_are_counted(place, begin):  # noqa: F811
    chat_id, other = await begin(), await begin()
    for one, case in ((chat_id, "tools"), (other, "story")):
        native, paths = lay(place.root, load(case))
        await pin(one, native)
    await place.read_all()
    third = await place.add(load("queue"))
    await place.read_all()
    long_ago = utcnow() - timedelta(days=3650)
    assert (await chat_compare.compare_all(since=long_ago)).core_alone == 2
    assert (await chat_compare.compare_all(since=long_ago, chat_id=chat_id)).core_alone == 1
    assert (await chat_compare.compare_all(since=long_ago, chat_id=third.id)).core_alone == 0
    for path in paths.values():
        os.utime(path, times=((utcnow() - timedelta(days=3)).timestamp(),) * 2)
    assert (await chat_compare.compare_all(since=utcnow() - timedelta(days=2))).core_alone == 1


# ── The mode goes back ───────────────────────────────────────────────────


@pytest.mark.parametrize("mode", ["shadow", "off"])
async def test_when_the_core_is_switched_back_it_waits_and_says_so(place, begin, api, strangers, monkeypatch, mode):  # noqa: F811
    chat_id = await begin()
    sides = load("tools")
    whole = [x for x in sides["journal"]]
    cut = next(i for i, x in enumerate(whole) if x["type"] == "turn_ended") + 1
    native, paths = lay(place.root, {**sides, "journal": whole[:cut]})
    await pin(chat_id, native)
    await place.read_all()
    before = await picture(chat_id)

    monkeypatch.setattr(settings, "chat_core_mode", mode)
    paths["journal"].write_text("".join(json.dumps(x, ensure_ascii=False) + "\n" for x in whole))
    if mode == "off":
        async with _db() as s:
            await import_all(s)
    else:
        await place.read_all()
    assert (await picture(chat_id))["rows"] == before["rows"] and strangers == []
    shown = {c["id"]: c for c in (await api("GET", CHATS))[1]["chats"]}[str(chat_id)]
    assert (shown["core"], shown["paused"]) == (True, True)
    status, no = await api("POST", f"{CHATS}/{chat_id}/messages", json={"messageId": str(uuid.uuid4()), "text": "hello"})
    assert (status, no["detail"]["reason"]) == (409, "chat_paused")

    monkeypatch.setattr(settings, "chat_core_mode", "on")
    await place.read_all()
    assert len((await picture(chat_id))["rows"]) >= len(before["rows"]) and strangers == []
    async with _db() as s:
        (row,) = (await s.exec(select(ChatSession).where(ChatSession.chat_id == chat_id))).all()
    assert row.journal_offset == paths["journal"].stat().st_size, "what was written meanwhile is there"
    assert (await api("GET", f"{CHATS}/{chat_id}/entries"))[1]["state"]["paused"] is False


async def test_a_session_that_begins_while_it_waits_is_left_for_the_core(place, begin, strangers, monkeypatch):  # noqa: F811
    chat_id = await begin()
    monkeypatch.setattr(settings, "chat_core_mode", "off")
    native, _ = lay(place.root, load("tools"))
    await pin(chat_id, native)
    async with _db() as s:
        await import_all(s)
    assert strangers == [] and await count(ChatEvent) == 0
    monkeypatch.setattr(settings, "chat_core_mode", "on")
    await place.read_all()
    assert await entries(chat_id) and strangers == []


# ── Whose a session is, before MC has bound it ───────────────────────────


def named(sides: dict[str, list[dict]], chat_id) -> dict[str, list[dict]]:
    """The recordings are all of the agent's own chat; a further chat's
    journal has its id in every ``opened``."""
    return {**sides, "journal": [{**x, "chat": str(chat_id)} if x["type"] == "opened" else x for x in sides["journal"]]}


def first_part(sides: dict[str, list[dict]]) -> dict[str, list[dict]]:
    """Up to the middle of the first turn."""
    journal = sides["journal"]
    end = next(i for i, x in enumerate(journal) if x["type"] == "turn_started") + 1
    return {"journal": journal[:end], **{
        side: [x for x in sides[side] if x.get("timestamp", "") <= journal[end - 1]["at"]] for side in ("today", "own")}}


async def in_shadow(native) -> int:
    async with shadow.shadow_session() as s:
        return (await s.exec(select(func.count()).select_from(ChatSession).where(ChatSession.native_session_id == native))).one()


async def core_reads() -> None:
    for source in await chat_journals.sources():
        try:
            await to_end(source)
        except ingest.NotNow:
            pass


async def night(native):
    report = await chat_compare.compare_all(since=utcnow() - timedelta(days=3650))
    return next((c for c in report.chats if c.session == native), None)


async def own_chat(place) -> uuid.UUID:  # noqa: F811
    async with _db() as s:
        chat = await chat_record.ensure_agent_chat(s, await s.get(Agent, place.agent.id))
        await s.commit()
        return chat.id


@pytest.fixture
async def used(place):  # noqa: F811
    """The agent's own chat, in use, with the file that says its state."""
    chat_id = await own_chat(place)
    native, _ = lay(place.root, load("queue"))
    (place.root / "--workspace--" / "acp-chat-state.json").write_text(
        json.dumps({"sessionId": native, "busy": False, "queue": [], "configOptions": []}))
    await place.read_all()
    assert (await night(native)).verdict in (chat_compare.SAME, chat_compare.EXPLAINED)
    return SimpleNamespace(id=chat_id, native=native)


@pytest.mark.parametrize("own_is_moved", [False, True])
async def test_the_core_waits_until_mc_knows_whose_it_is(place, begin, used, own_is_moved):  # noqa: F811
    if own_is_moved:
        await handover.hand_over(used.id)
    before = await entries(used.id)
    chat_id = await begin()
    whole = named(load("story"), chat_id)
    native, _ = lay(place.root, first_part(whole))
    await core_reads()
    async with _db() as s:
        await import_all(s)
    await core_reads()
    assert await in_shadow(native) == 0
    waiting = await night(native)
    if not own_is_moved:
        assert waiting.verdict == chat_compare.LATER and "has not told MC yet" in waiting.why
    await pin(chat_id, native)
    lay(place.root, whole)
    await place.read_all()
    assert {e["key"] for e in await entries(chat_id)} >= {x["key"] for x in whole["journal"] if x["type"] == "entry"}
    assert await entries(used.id) == before and await in_shadow(native) == 0 and await night(native) is None
    if not own_is_moved:
        assert (await night(used.native)).verdict in (chat_compare.SAME, chat_compare.EXPLAINED)
        await handover.hand_over(used.id)


@pytest.mark.parametrize("before", ["the chat is looked at", "its changes are looked at"])
async def test_a_binding_in_the_middle_of_the_question(place, begin, used, monkeypatch, before):  # noqa: F811
    """Not bound at the first look, and at the next the chat has a session: this one."""
    chat_id = await begin()
    native, paths = lay(place.root, named(load("story"), chat_id))
    real, bound = (chat_journals._first_line, chat_journals._is_changing), []

    def line(path, root=None):
        found = real[0](path, root)
        if before == "the chat is looked at" and path == paths["journal"] and not bound:
            bound.append(asyncio.run_coroutine_threadsafe(pin(chat_id, native), loop).result(10))
        return found

    async def changes(db, chat):
        if before == "its changes are looked at" and not bound:
            bound.append(await pin(chat_id, native))
        return await real[1](db, chat)

    loop = asyncio.get_running_loop()
    monkeypatch.setattr(chat_journals, "_first_line", line)
    monkeypatch.setattr(chat_journals, "_is_changing", changes)
    monkeypatch.setattr(chat_journals, "BINDING_COMES_S", 0.0)
    for _ in range(2):
        await core_reads()
    assert bound and await in_shadow(native) == 0 and await entries(chat_id)


async def test_the_waiting_ends_and_says_why(place, begin, used, monkeypatch, caplog):  # noqa: F811
    """The agent never says it. Today's writers have it in the agent's own chat; so has the core then."""
    chat_id = await begin()
    native, _ = lay(place.root, named(load("story"), chat_id))
    await place_today()
    await core_reads()
    assert await in_shadow(native) == 0
    monkeypatch.setattr(chat_journals, "BINDING_COMES_S", 600.0)
    await core_reads()
    await core_reads()
    found = await night(native)
    assert (found.verdict in (chat_compare.SAME, chat_compare.EXPLAINED), found.chat_id) == (True, str(used.id))
    assert "has never told MC" in found.why and caplog.text.count("is read as the agent's own chat") == 1
    # What is read is not waited for again, whatever the clock says.
    monkeypatch.setattr(chat_journals, "BINDING_COMES_S", 1e9)
    assert (await night(native)).verdict != chat_compare.LATER


@pytest.mark.parametrize("age, changed, waits", [(300, 0, True), (900, 0, False), (-9000, 300, True), (-9000, 900, False), (-9000, -9000, False), (-60, -60, True), (None, 900, False)],
                         ids=["young", "old", "clock ahead", "clock ahead, old", "both ahead", "a little ahead", "no time"])
async def test_how_long_it_waits_is_told_by_the_journal(place, begin, monkeypatch, age, changed, waits):  # noqa: F811
    """Not by the process: another one, or the same started anew, says the same."""
    monkeypatch.setattr(chat_journals, "BINDING_COMES_S", 600.0)
    await own_chat(place)
    sides = named(load("tools"), await begin())
    monkeypatch.setattr(chat_journals, "BINDING_COMES_S", 600.0)
    now = utcnow()
    sides["journal"][0]["at"] = None if age is None else (now - timedelta(seconds=age)).isoformat()
    _native, paths = lay(place.root, sides)
    os.utime(paths["journal"], times=((now - timedelta(seconds=changed)).timestamp(),) * 2)
    for _ in range(2):
        chat_journals._awaited.clear()
        async with _db() as s:
            assert (await chat_journals.whose(s, place.agent.id, paths["journal"])).waits is waits


async def place_today() -> None:
    async with _db() as s:
        assert not (await import_all(s)).errors


@pytest.mark.parametrize("name", ["nobody's", "another agent's", "no id"])
async def test_a_name_nobody_can_bind_is_not_waited_for(place, begin, used, make_agent, name):  # noqa: F811
    other = await make_agent(name="Zed", slug="omp-z", harness="omp", sealed=False)
    async with _db() as s:
        theirs = await chat_record.ensure_agent_chat(s, await s.get(Agent, other.id))
        await s.commit()
        says = {"nobody's": uuid.uuid4(), "another agent's": theirs.id, "no id": "../x"}[name]
    native, _ = lay(place.root, named(load("story"), says))
    await place.read_all()
    found = await night(native)
    assert (found.chat_id, found.verdict in (chat_compare.SAME, chat_compare.EXPLAINED)) == (str(used.id), True)


@pytest.mark.parametrize("how", ["over", "model", "failed"])
async def test_a_change_that_fails_ends_the_waiting(place, begin, used, how):  # noqa: F811
    """The chat has a session; the one of a change of model is there before MC
    hears how it ended."""
    chat_id = await begin()
    old, _ = lay(place.root, load("tools"))
    await pin(chat_id, old)
    await place.read_all()
    async with _db() as s:
        row = (await s.exec(select(ChatSession.id).where(ChatSession.chat_id == chat_id))).one()
        await chat_record.upsert_events(s, chat_id, row, [("switch:1", {
            "kind": "switch", "status": "pending", "path": "restart", "ts": utcnow().isoformat()})])
        await s.commit()
    native, _ = lay(place.root, named(load("story"), chat_id))
    await core_reads()
    assert await in_shadow(native) == 0 and "is changing to it" in (await night(native)).why
    # One that MC would give up by now, one of the model alone, one that failed: none of them is waited for.
    long_ago = (utcnow() - timedelta(minutes=11)).isoformat()
    async with _db() as s:
        event = (await s.exec(select(ChatEvent).where(ChatEvent.kind == "switch"))).one()
        event.payload = {**event.payload, **{"over": {"ts": long_ago}, "model": {"path": "model_only"}, "failed": {"status": "failed"}}[how]}
        s.add(event)
        await s.commit()
    await place.read_all()
    assert "has another session" in (await night(native)).why


async def test_a_journal_without_a_whole_first_line_is_nobodys_yet(place, begin):  # noqa: F811
    chat_id = await begin()
    native, paths = lay(place.root, named(load("tools"), chat_id))
    raw = paths["journal"].read_bytes()
    for some in (b"", raw[:40]):
        paths["journal"].write_bytes(some)
        await core_reads()
        assert await in_shadow(native) == 0
    # Seen, then gone before MC knew whose it was: still not the agent's own.
    paths["journal"].write_bytes(raw)
    (source,) = await chat_journals.sources()
    await core_reads()
    paths["journal"].unlink()
    await ingest.report_gone(source)
    assert await in_shadow(native) == 0


async def test_a_writer_that_looked_before_the_binding_doubles_nothing(place, begin):  # noqa: F811
    """It knows the session as the agent's own chat's, then MC binds it, then it writes."""
    from app.services.chat_record_import import imported_items
    from app.services.transcript_adapters import adapter_for

    own, chat_id = await own_chat(place), await begin()
    sides = named(load("tools"), chat_id)
    native, paths = lay(place.root, sides)
    await place_today()
    async with _db() as s:
        row = (await s.exec(select(ChatSession.id).where(ChatSession.native_session_id == native))).one()
        agent = agent_snapshot(await s.get(Agent, place.agent.id))
    journal = paths["journal"].read_bytes()
    paths["journal"].unlink()  # a moment late, so today's row itself comes along
    await pin(chat_id, native)
    items = imported_items(agent, adapter_for(agent), paths["today"])[0]
    mcs = ("seal:x", {"kind": "message", "role": "assistant", "text": "MC's own"})
    async with _db() as s:
        await chat_record.upsert_events(s, own, row, [*items, mcs])
        await s.commit()
    paths["journal"].write_bytes(journal)
    await core_reads()
    for _ in range(2):
        await place.read_all()
    keys = [e["key"] for e in await entries(chat_id)]
    assert not {k for k, _ in items} & set(keys) and "seal:x" in keys
    assert {x["key"] for x in sides["journal"] if x["type"] == "entry"} <= set(keys)
    assert await count(ChatEvent, ChatEvent.chat_id == own) == 0
    async with _db() as s:
        aside = set((await s.exec(select(ChatSetAside.source_key).where(ChatSetAside.chat_id == chat_id))).all())
    assert {k for k, _ in items} <= aside, "set aside, not deleted"


@pytest.mark.parametrize("where", ["another row", "the same row"])
async def test_what_is_older_than_the_journal_comes_along(place, begin, where):  # noqa: F811
    own, chat_id = await own_chat(place), await begin()
    sides, old = _older_than_its_journal(chat_id)
    native, paths = lay(place.root, sides)
    items = await _todays_items(place, paths)
    if where == "another row":
        await place_today()  # into the agent's own chat
        await pin(chat_id, native)
    else:
        await _late(own, chat_id, native, paths, items)
    await place.read_all()
    keys = [e["key"] for e in await entries(chat_id)]
    assert old in keys and {k for k, _ in items} & set(keys) == {old}
    assert await count(ChatEvent, ChatEvent.chat_id == own) == 0


@pytest.mark.parametrize("hole", [False, True])
@pytest.mark.parametrize("why", ["the journal is gone", "its first line is damaged", "today's copy is shorter", "today's copy is gone",
                                 "only the agent's own file is left"])
async def test_late_rows_nobody_can_judge_are_set_aside_and_the_night_says_so(place, begin, used, why, hole):  # noqa: F811
    """``hole``: the session says something else already, and has room for one word."""
    own, chat_id, before = used.id, await begin(), await entries(used.id)
    sides, old = _older_than_its_journal(chat_id)
    native, paths = lay(place.root, sides)
    items = await _todays_items(place, paths)
    await _late(own, chat_id, native, paths, items)
    async with _db() as s:  # not in the core's chat: only the late rows have it
        await s.execute(text("DELETE FROM chat_events WHERE source_key = :k AND chat_id = :c"), {"k": old, "c": chat_id})
        await s.execute(text("UPDATE chat_sessions SET last_error = :e WHERE chat_id = :c"),
                        {"e": ingest.INCOMPLETE if hole else None, "c": chat_id})
        await s.commit()
    sign = ingest.INCOMPLETE if hole else handover.LATE_ROWS_ASIDE
    files = {p: p.read_bytes() for p in paths.values()}
    if why == "the journal is gone":
        paths["journal"].unlink()
    elif why == "its first line is damaged":
        paths["journal"].write_bytes(b"{x" + files[paths["journal"]][2:])
    elif why == "only the agent's own file is left":
        paths["today"].unlink()  # it stands for the copy, with other ids
    elif why == "today's copy is gone":
        paths["today"].unlink()
        paths["own"].unlink()
        async with _db() as s:  # no import comes by any more, a binding still can
            chat = await s.get(Chat, chat_id)
            await chat_record.merge_strays(s, chat)
            await s.commit()
            row = (await s.exec(select(ChatSession.id).where(ChatSession.chat_id == chat_id))).one()
            assert await handover.settle_late_rows(s, chat, row, native) is False, "nothing is judged by a copy that is not there"
            await s.commit()
    else:
        paths["today"].write_bytes(files[paths["today"]][:80])
    shown = await entries(chat_id)
    for _ in range(2):
        await place_today()
    assert await entries(own) == before and await entries(chat_id) == shown and (await noted(native))[0] == sign
    async with _db() as s:
        aside = set((await s.exec(select(ChatSetAside.source_key).where(ChatSetAside.chat_id == chat_id))).all())
    assert {k for k, _ in items} <= aside
    found = await night(native)
    assert found.verdict == chat_compare.NOT_EXPLAINED and ("nobody can say" in found.differences[0].what) is not hole
    assert chat_compare_nights.verdict_of(await chat_compare_nights.run_if_due()) != chat_compare_nights.CLEAN
    for path, raw in files.items():
        path.write_bytes(raw)
    await place_today()
    assert (await noted(native))[0] == (ingest.INCOMPLETE if hole else None) and {e["key"] for e in await entries(chat_id)} == {e["key"] for e in shown} | {old}
    if not hole:
        assert await night(native) is None


def _older_than_its_journal(chat_id) -> tuple[dict, str]:
    """The session had a life before its journal: only today's copy has that."""
    sides = named(load("tools"), chat_id)
    earlier = {"type": "message", "id": "before-1", "timestamp": "2026-12-22T19:00:00.000Z",
               "message": {"role": "user", "content": [{"type": "text", "text": "From before the journal."}]}}
    sides["today"] = [sides["today"][0], earlier, *sides["today"][1:]]
    head = "".join(json.dumps(x, ensure_ascii=False) + "\n" for x in sides["today"][:2])
    sides["journal"][0]["copy"] = {**sides["journal"][0]["copy"], "bytes": len(head.encode())}
    return sides, "before-1:message:0"


async def _late(own, chat_id, native, paths, items) -> None:
    """MC binds the session, a writer that had looked before writes into the
    agent's own chat, and then the core takes the session."""
    async with _db() as s:
        row = (await chat_record.ensure_session(s, await s.get(Chat, own), native_session_id=native, harness="omp",
                                                runtime_id=None, model=None, place=None, transcript_path=None)).id
        await s.commit()
    journal = paths["journal"].read_bytes()
    paths["journal"].unlink()
    await pin(chat_id, native)
    async with _db() as s:
        await chat_record.upsert_events(s, own, row, items)
        await s.commit()
    paths["journal"].write_bytes(journal)
    await core_reads()
    assert await count(ChatEvent, ChatEvent.chat_id == own, ChatEvent.session_id == row) == len(items)


async def _todays_items(place, paths) -> list:  # noqa: F811
    from app.services.chat_record_import import imported_items
    from app.services.transcript_adapters import adapter_for

    async with _db() as s:
        agent = agent_snapshot(await s.get(Agent, place.agent.id))
    return imported_items(agent, adapter_for(agent), paths["today"])[0]


@pytest.mark.parametrize("own_is_moved", [False, True])
async def test_a_binding_that_comes_much_too_late_leaves_nothing_behind(place, begin, used, monkeypatch, own_is_moved):  # noqa: F811
    """The waiting was over, or a restored file looks old: the core has read it as the agent's own chat."""
    if own_is_moved:
        await handover.hand_over(used.id)
    before, chat_id = await entries(used.id), await begin()
    monkeypatch.setattr(chat_journals, "BINDING_COMES_S", 0.0)
    whole = named(load("story"), chat_id)
    native, _ = lay(place.root, first_part(whole))
    await place_today()
    await core_reads()
    assert (await in_shadow(native) == 1) is not own_is_moved
    lay(place.root, whole)
    await pin(chat_id, native)
    await place.read_all()
    keys = [e["key"] for e in await entries(chat_id)]
    assert set(keys) >= {x["key"] for x in whole["journal"] if x["type"] == "entry"} and not [k for k in keys if k.startswith("gap:")]
    assert await entries(used.id) == before
    async with shadow.shadow_session() as s:
        left = (await s.exec(select(ChatSession.native_session_id).where(ChatSession.chat_id == used.id))).all()
        assert native not in left and not (await s.exec(select(ChatEvent.id).where(
            ChatEvent.chat_id == used.id, ChatEvent.kind == "gap"))).all()
    found = await night(used.native)
    assert found.verdict in (chat_compare.SAME, chat_compare.EXPLAINED)
    if not own_is_moved:
        await handover.hand_over(used.id)
    # And back, and there again: the shadow has the first part of it.
    await handover.take_back(chat_id)
    await place.read_all()
    await handover.hand_over(chat_id)
    assert sorted(e["key"] for e in await entries(chat_id)) == sorted(keys)


@pytest.mark.parametrize("bad", ["a line nobody can read", "a key that is none", "a turn without a name", "only a part is read"])
async def test_the_night_names_what_is_wrong_with_a_chat_of_the_core_alone(place, begin, bad, monkeypatch):  # noqa: F811
    chat_id = await begin()
    sides = named(load("tools"), chat_id)
    native, paths = lay(place.root, sides)
    await pin(chat_id, native)
    more = {"a line nobody can read": b"{ no line", "a key that is none": b'{"n":9998,"at":"2026-12-22T22:00:00Z","type":"entry","key":5,"kind":"message"}',
            "a turn without a name": b'{"n":9998,"at":"2026-12-22T22:00:00Z","type":"turn_started","turn":7}'}.get(bad)
    if more:
        last = max(x["n"] for x in sides["journal"])
        with open(paths["journal"], "ab") as fh:
            fh.write(more.replace(b"9998", str(last + 1).encode()) + b"\n")
    await place.read_all()
    if not more:
        with open(paths["journal"], "ab") as fh:
            fh.write(json.dumps({"n": 9999, "at": "2026-12-22T22:00:00Z", "type": "closed"}).encode() + b"\n")
        assert await night(native) is None, "it was written just now"
        os.utime(paths["journal"], times=((utcnow() - timedelta(minutes=5)).timestamp(),) * 2)
        os.utime(paths["today"], times=((utcnow() - timedelta(minutes=5)).timestamp(),) * 2)
        os.utime(paths["own"], times=((utcnow() - timedelta(minutes=5)).timestamp(),) * 2)
    found = await night(native)
    assert found.verdict == chat_compare.NOT_EXPLAINED and found.chat_id == str(chat_id)
    assert (found.differences[0].example == ingest.INCOMPLETE) if more else ("only a part" in found.why)
    if more:
        assert [e for e in await entries(chat_id) if e["key"].startswith("gap:")]
    assert chat_compare_nights.verdict_of(await chat_compare_nights.run_if_due()) != chat_compare_nights.CLEAN
    if not more:
        monkeypatch.setattr(settings, "chat_core_mode", "shadow")  # it waits, and the report says that by itself
        assert await night(native) is None


@pytest.mark.parametrize("both", [True, False])
async def test_a_journal_that_is_gone_is_named(place, begin, used, both):  # noqa: F811
    chat_id = await begin()
    native, paths = lay(place.root, named(load("tools"), chat_id))
    await pin(chat_id, native)
    await place.read_all()
    for path in paths.values() if both else [paths["journal"]]:
        path.unlink()
    found = await night(native)
    assert (found.verdict, found.why, found.chat_id) == (chat_compare.NOT_CHECKED, chat_compare.JOURNAL_GONE, str(chat_id))


@pytest.mark.parametrize("under", ["the same row", "a row of its own"])
async def test_a_late_row_that_says_something_else_is_kept_too(place, begin, under):  # noqa: F811
    """The chat has the key already, so this one cannot stand there."""
    own, chat_id = await own_chat(place), await begin()
    sides, old = _older_than_its_journal(chat_id)
    native, paths = lay(place.root, sides)
    items = [(k, {**ev, "text": "In other words."} if k == old else ev) for k, ev in await _todays_items(place, paths)]
    await place_today()  # the chat gets them with the session's row
    if under == "the same row":
        await _late(own, chat_id, native, paths, items)
    else:
        await pin(chat_id, native)
        await place.read_all()
        async with _db() as s:
            row = await chat_record.ensure_session(s, await s.get(Chat, own), native_session_id=native, harness="omp",
                                                   runtime_id=None, model=None, place=None, transcript_path=None)
            await chat_record.upsert_events(s, own, row.id, items)
            await s.commit()
    await place_today()
    async with _db() as s:
        kept = (await s.exec(select(ChatSetAside).where(ChatSetAside.source_key == old))).all()
        shown = (await s.exec(select(ChatEvent).where(ChatEvent.source_key == old))).all()
        (row,) = (await s.exec(select(ChatSession.id).where(ChatSession.native_session_id == native))).all()
    assert [(k.chat_id, k.session_id, k.payload["text"]) for k in kept] == [(chat_id, row, "In other words.")]
    assert [(e.chat_id, e.payload["text"]) for e in shown] == [(chat_id, "From before the journal.")]


async def test_a_way_back_in_the_middle_leaves_the_late_rows_in_sight(place, begin, monkeypatch):  # noqa: F811
    own, chat_id = await own_chat(place), await begin()
    native, paths = lay(place.root, named(load("tools"), chat_id))
    await _late(own, chat_id, native, paths, await _todays_items(place, paths))
    extra = ("only-here", {"kind": "message", "role": "assistant", "text": "Only the live writer had it."})
    async with _db() as s:
        row = (await s.exec(select(ChatSession.id).where(ChatSession.chat_id == chat_id))).one()
        await s.execute(text("UPDATE chat_sessions SET writer = NULL"))
        await chat_record.upsert_events(s, own, row, [extra])
        await s.execute(text("UPDATE chat_sessions SET writer = 'core'"))
        await s.commit()
    real = chat_journals.cut_of

    async def meanwhile(*a):
        monkeypatch.setattr(chat_journals, "cut_of", real)
        await handover.take_back(chat_id, all_the_same=True)
        return await real(*a)

    monkeypatch.setattr(chat_journals, "cut_of", meanwhile)
    async with _db() as s:
        await chat_record.merge_strays(s, await s.get(Chat, chat_id))
        await s.commit()
    assert "only-here" in {e["key"] for e in await entries(chat_id)} and await count(ChatEvent, ChatEvent.chat_id == own) == 0


async def test_a_name_that_is_taken_back_is_not_waited_for(place, begin):  # noqa: F811
    own, chat_id = await own_chat(place), await begin()
    sides = load("tools")
    _native, paths = lay(place.root, named(sides, chat_id))

    async def says() -> bool:
        async with _db() as s:
            found = await chat_journals.whose(s, place.agent.id, paths["journal"])
        assert found.chat == own
        return found.waits

    assert await says()
    lay(place.root, sides)
    assert not await says()
    paths["journal"].unlink()
    assert not await says()


async def test_the_binding_moves_the_row_while_todays_reader_reads(place, begin, monkeypatch):  # noqa: F811
    from app.services import chat_record_import as imp

    chat_id = await begin()
    native, paths = lay(place.root, named(load("tools"), chat_id))
    paths["journal"].unlink()  # so the row itself goes along
    async with _db() as s:
        await chat_record.ensure_session(s, await s.get(Chat, await own_chat(place)), native_session_id=native, harness="omp",
                                         runtime_id=None, model=None, place=None, transcript_path=None)
        await s.commit()
    real, loop = imp.imported_items, asyncio.get_running_loop()

    def reads(*a):
        monkeypatch.setattr(imp, "imported_items", real)
        asyncio.run_coroutine_threadsafe(pin(chat_id, native), loop).result(10)
        return real(*a)

    monkeypatch.setattr(imp, "imported_items", reads)
    await place_today()
    assert await count(ChatEvent) == 0, "not into the agent's own chat"
    await place_today()
    assert await count(ChatEvent, ChatEvent.chat_id == chat_id) > 0 and await count(ChatEvent, ChatEvent.chat_id != chat_id) == 0


async def test_a_journal_shorter_than_what_was_read_is_named(place, begin):  # noqa: F811
    """A restored backup, and the reader has not looked yet."""
    chat_id = await begin()
    native, paths = lay(place.root, named(load("tools"), chat_id))
    await pin(chat_id, native)
    await place.read_all()
    lines = paths["journal"].read_bytes().splitlines(keepends=True)
    paths["journal"].write_bytes(b"".join(lines[:-3]))
    for path in paths.values():
        os.utime(path, times=((utcnow() - timedelta(minutes=5)).timestamp(),) * 2)
    found = await night(native)
    assert found.verdict == chat_compare.NOT_EXPLAINED and "shorter than" in found.why


async def test_the_chat_is_free_while_todays_rows_are_made_ready(place, monkeypatch):  # noqa: F811
    chat = await place.add(load("tools"))
    real, loop, free = chat_record.prepared_rows, asyncio.get_running_loop(), []

    async def takes_it() -> None:
        async with _db() as s:
            await s.execute(text("SET LOCAL lock_timeout = '300ms'"))
            await write.lock_chat(s, chat.id)
            free.append(True)

    def ready(items):
        asyncio.run_coroutine_threadsafe(takes_it(), loop).result(10)
        return real(items)

    monkeypatch.setattr(chat_record, "prepared_rows", ready)
    await place_today()
    assert free and await count(ChatEvent, ChatEvent.chat_id == chat.id) > 0


# ── What the core notes of a session is the core's ──────────────────────


async def noted(native) -> tuple:
    async with _db() as s:
        row = (await s.exec(select(ChatSession).where(ChatSession.native_session_id == native))).one()
        return row.last_error, row.failed_bytes, row.started_at


@pytest.mark.parametrize("who", ["the import", "the live writer", "the follower"])
async def test_todays_readers_do_not_wipe_out_a_hole_in_the_journal(place, strangers, who):  # noqa: F811
    chat = await place.add(load("tools"))
    await place.read_all()
    await handover.hand_over(chat.id)
    with open(chat.paths["journal"], "ab") as fh:
        fh.write(b"{ no line\n")
    await core_reads()
    assert (await noted(chat.native))[0] == ingest.INCOMPLETE
    with open(chat.paths["today"], "a") as fh:  # it has grown, so it is read
        fh.write(json.dumps({"type": "message", "id": "more", "timestamp": "2026-12-22T21:30:00.000Z",
                             "message": {"role": "user", "content": [{"type": "text", "text": "x"}]}}) + "\n")
    strangers.clear()
    if who == "the import":
        await place_today()
    elif who == "the live writer":
        await _recorded(place, chat.native)
    else:
        from app.services.chat_record_import import import_session_file
        from app.services.transcript_adapters import adapter_for

        async with _db() as s:
            await import_session_file(s, place.agent, adapter_for(place.agent), chat.paths["today"], force=True)
            await s.commit()
    assert (await noted(chat.native))[0] == ingest.INCOMPLETE and strangers == []
    found = await night(chat.native)
    assert found.verdict == chat_compare.NOT_EXPLAINED and any(d.kind == "journal" for d in found.differences)


async def test_a_hole_found_while_todays_reader_reads_the_copy_stays(place, begin, monkeypatch):  # noqa: F811
    from app.services import chat_record_import as imp
    from app.services.transcript_adapters import adapter_for

    chat_id = await begin()
    native, paths = lay(place.root, named(load("tools"), chat_id))
    journal = paths["journal"].read_bytes()
    paths["journal"].unlink()
    await pin(chat_id, native)
    async with _db() as s:
        row = await chat_record.ensure_session(s, await s.get(Chat, chat_id), native_session_id=native, harness="omp",
                                               runtime_id=None, model=None, place=None, transcript_path=None)
        row.last_error, row.failed_bytes = "ValueError", 9  # an older failure of its own, which it would take back now
        await s.commit()
    real, loop = imp.imported_items, asyncio.get_running_loop()

    def reads(agent, adapter, path):
        monkeypatch.setattr(imp, "imported_items", real)
        paths["journal"].write_bytes(journal + b"{ no line\n")
        asyncio.run_coroutine_threadsafe(core_reads(), loop).result(20)
        return real(agent, adapter, path)

    monkeypatch.setattr(imp, "imported_items", reads)
    async with _db() as s:
        await imp.import_session_file(s, agent_snapshot(await s.get(Agent, place.agent.id)), adapter_for(place.agent), paths["today"])
        await s.commit()
    assert (await noted(native))[0] == ingest.INCOMPLETE


async def test_a_row_that_is_gone_meanwhile_is_no_failure(place, begin, monkeypatch):  # noqa: F811
    """The binding gave the session a row in its own chat while today's reader had the other one."""
    from app.services import chat_record_import as imp

    chat_id = await begin()
    native, _paths = lay(place.root, named(load("tools"), chat_id))
    real = imp._session_row_for

    async def then_bound(db, *a, **k):
        got = await real(db, *a, **k)
        if got[0].agent_default:
            await db.commit()
            await pin(chat_id, native)
        return got

    monkeypatch.setattr(imp, "_session_row_for", then_bound)
    await place_today()
    assert await count(ChatEvent) == 0


@pytest.mark.parametrize("when", ["the core's already", "taken over while it is read"])
async def test_a_copy_nobody_can_read_makes_no_healthy_session_broken(place, begin, monkeypatch, when):  # noqa: F811
    from app.services import chat_record_import as imp

    chat_id = await begin()
    native, paths = lay(place.root, named(load("tools"), chat_id))
    journal = paths["journal"].read_bytes()
    if when != "the core's already":
        paths["journal"].unlink()
    await pin(chat_id, native)
    if when == "the core's already":
        await place.read_all()
    else:
        async with _db() as s:
            await chat_record.ensure_session(s, await s.get(Chat, chat_id), native_session_id=native, harness="omp",
                                             runtime_id=None, model=None, place=None, transcript_path=None)
            await s.commit()
    async with _db() as s:
        agent = agent_snapshot(await s.get(Agent, place.agent.id))
    from app.services.transcript_adapters import adapter_for

    real = imp._session_row_for

    async def and_then(*a, **k):
        got = await real(*a, **k)
        await a[0].commit()
        paths["journal"].write_bytes(journal)
        await core_reads()
        return got

    if when != "the core's already":
        monkeypatch.setattr(imp, "_session_row_for", and_then)
    async with _db() as s:
        await imp.mark_failed(s, agent, adapter_for(agent), paths["today"], ValueError("x"))
    assert (await noted(native))[:2] == (None, 0) and (await noted(native))[2] is not None


@pytest.mark.parametrize("own_is", [None, write.CORE])
async def test_the_sign_of_a_hole_goes_with_the_session(place, begin, own_is):  # noqa: F811
    """The core has read it in the agent's own chat; the chat it belongs to has a row for it already."""
    own, chat_id = await own_chat(place), await begin()
    async with _db() as s:
        for of, writer, error in ((own, write.CORE, ingest.INCOMPLETE), (chat_id, own_is, None)):
            row = await chat_record.ensure_session(s, await s.get(Chat, of), native_session_id="n-1", harness="omp", runtime_id=None,
                                                   model=None, place=None, transcript_path=None)
            row.writer, row.last_error = writer, error
        await s.commit()
    await pin(chat_id, "n-1")
    assert (await noted("n-1"))[0] == ingest.INCOMPLETE


async def test_what_todays_reader_could_not_read_is_forgotten_when_the_core_takes_it(place, begin):  # noqa: F811
    chat_id = await begin()
    native, _paths = lay(place.root, named(load("tools"), chat_id))
    async with _db() as s:
        chat = await s.get(Chat, chat_id)
        row = await chat_record.ensure_session(s, chat, native_session_id=native, harness="omp", runtime_id=None, model=None,
                                               place=None, transcript_path=None)
        row.last_error, row.failed_bytes = "ValueError", 9
        chat.native_session_id = native
        await s.commit()
    await core_reads()
    assert (await noted(native))[:2] == (None, 0) and await entries(chat_id)


# ── Two take the same session over at the same moment ───────────────────


def _all_of(sides) -> set[str]:
    """What the journal says about the chat: its entries and its turns."""
    lines = sides["journal"]
    return {x["key"] for x in lines if x["type"] in ("entry", "request_opened", "compaction")} | {
        f"turn:{x['turn']}" for x in lines if x["type"] == "turn_started"}


async def _whole(chat_id, sides) -> None:
    shown = await entries(chat_id)
    assert {e["key"] for e in shown} >= _all_of(sides), sorted(_all_of(sides) - {e["key"] for e in shown})
    assert not [e for e in shown if e["event"].get("beginning") == "unknown"]


@pytest.mark.parametrize("second", ["the import", "the live writer", "the ingester"])
async def test_who_comes_second_takes_nothing_away(place, begin, monkeypatch, second):  # noqa: F811
    """It has seen that nobody has the session, and waits for the lock.
    Meanwhile the first one takes it over and reads its beginning. Then the
    second one set the beginning aside, and nobody read it again."""
    chat_id = await begin()
    sides = named(load("tools"), chat_id)
    native, paths = lay(place.root, sides)
    await pin(chat_id, native)
    (source,) = await chat_journals.sources()
    await words_kept()
    real, waits = write.lock_chat, asyncio.Event()

    async def first() -> None:
        monkeypatch.setattr(write, "lock_chat", real)
        for _ in range(2):
            await ingest.ingest(source, lines=6)
        waits.set()

    async def held(db, of):
        if not waits.is_set():
            await first()
        return await real(db, of)

    monkeypatch.setattr(write, "lock_chat", held)
    if second == "the import":
        await place_today()
    elif second == "the live writer":
        await _recorded(place, native)
    else:
        await ingest.ingest(source, lines=6)
    assert waits.is_set() and await count(ChatSetAside) == 0
    assert await count(ChatMove, ChatMove.chat_id == chat_id) == 1, "one took it over"
    await place.read_all()
    await _whole(chat_id, sides)


@pytest.mark.parametrize("case", ["the own chat is moved", "it is not", "the journal comes late"])
async def test_a_binding_and_an_import_at_the_same_moment(place, begin, used, monkeypatch, case):  # noqa: F811
    """Both see the session in the agent's own chat. The second one took the
    row that the first had brought here for a stray, tried to delete it with
    all that stood under it, and was thrown out."""
    if case == "the own chat is moved":
        await handover.hand_over(used.id)
    chat_id = await begin()
    sides = named(load("story"), chat_id)
    monkeypatch.setattr(chat_journals, "BINDING_COMES_S", 0.0)  # so the core has read it there
    native, paths = lay(place.root, sides)
    journal = paths["journal"].read_bytes()
    if case == "the journal comes late":
        paths["journal"].unlink()
    await place_today()
    await core_reads()
    async with _db() as s:
        row = (await s.exec(select(ChatSession).where(ChatSession.native_session_id == native))).one()
        await chat_record.upsert_events(s, row.chat_id, row.id, [
            ("seal:x", {"kind": "message", "role": "assistant", "text": "MC's own", "ts": "2026-12-22T21:00:00Z"})])
        (await s.get(Chat, chat_id)).native_session_id = native
        await s.commit()
    real, others = chat_record._leave_to_core, []

    async def merge() -> None:
        async with _db() as s:
            await chat_record.merge_strays(s, await s.get(Chat, chat_id))
            await s.commit()

    async def meanwhile(*a):
        monkeypatch.setattr(chat_record, "_leave_to_core", real)
        others.append(await merge())
        await core_reads()
        return await real(*a)

    monkeypatch.setattr(chat_record, "_leave_to_core", meanwhile)
    await merge()
    assert others and "seal:x" in {e["key"] for e in await entries(chat_id)}
    paths["journal"].write_bytes(journal)
    await core_reads()
    await place.read_all()
    async with _db() as s:
        (row,) = (await s.exec(select(ChatSession).where(ChatSession.native_session_id == native))).all()
        assert (row.chat_id, row.writer) == (chat_id, "core")
    await _whole(chat_id, sides)
    assert "seal:x" in {e["key"] for e in await entries(chat_id)}


async def test_late_rows_are_not_settled_in_a_chat_that_has_gone_back(place, begin, monkeypatch):  # noqa: F811
    own, chat_id = await own_chat(place), await begin()
    sides, old = _older_than_its_journal(chat_id)
    native, paths = lay(place.root, sides)
    await _late(own, chat_id, native, paths, await _todays_items(place, paths))
    real = chat_journals.cut_of

    async def unknown(*_a):
        raise CutUnknown("its journal cannot be read")

    monkeypatch.setattr(chat_journals, "cut_of", unknown)
    await place_today()

    async def meanwhile(*a):
        monkeypatch.setattr(chat_journals, "cut_of", real)
        await handover.take_back(chat_id, all_the_same=True)
        return await real(*a)

    monkeypatch.setattr(chat_journals, "cut_of", meanwhile)
    async with _db() as s:
        row = (await s.exec(select(ChatSession.id).where(ChatSession.chat_id == chat_id))).one()
        assert await handover.settle_late_rows(s, await s.get(Chat, chat_id), row, native) is False
        await s.commit()
    keys = [e["key"] for e in await entries(chat_id)]
    assert old in keys and len(keys) == len(set(keys))


async def test_a_binding_while_the_shadow_of_the_own_chat_begins(place, begin, used, monkeypatch):  # noqa: F811
    """Nobody waited for it any more. The core's chat has begun the session
    before its row stood in the other shadow, and never looks again."""
    monkeypatch.setattr(chat_journals, "BINDING_COMES_S", 0.0)
    chat_id = await begin()
    sides = named(load("story"), chat_id)
    native, _ = lay(place.root, sides)
    source = next(x for x in await chat_journals.sources() if x.native_session_id == native)
    real = shadow.open_session

    async def meanwhile(*a):
        monkeypatch.setattr(shadow, "open_session", real)
        await pin(chat_id, native)
        await ingest.ingest(source, lines=6)
        return await real(*a)

    await words_kept()
    monkeypatch.setattr(shadow, "open_session", meanwhile)
    with pytest.raises(ingest.NotNow):
        await ingest.ingest(source, lines=6)
    await place.read_all()
    await _whole(chat_id, sides)
    async with shadow.shadow_session() as s:
        assert native not in (await s.exec(select(ChatSession.native_session_id).where(ChatSession.chat_id == used.id))).all()
    assert (await night(used.native)).verdict in (chat_compare.SAME, chat_compare.EXPLAINED)


@pytest.mark.parametrize("read_there_too", [False, True])
@pytest.mark.parametrize("core", [True, False], ids=["a chat of the core", "an ordinary one"])
async def test_a_binding_between_the_last_look_and_the_writing(place, program, api, used, monkeypatch, core, read_there_too):  # noqa: F811
    monkeypatch.setattr(chat_journals, "BINDING_COMES_S", 0.0)
    lay_picture(place.root)
    chat_id = uuid.UUID((await api("POST", CHATS, json={"agentId": str(place.agent.id), "core": core}))[1]["id"])
    sides = named(load("story"), chat_id)
    native, _ = lay(place.root, sides)
    source = next(x for x in await chat_journals.sources() if x.native_session_id == native)
    real, loop = ingest._read, asyncio.get_running_loop()

    async def binds() -> None:
        await pin(chat_id, native)
        if read_there_too:
            await ingest.ingest(source, lines=6)

    def reads(*a):
        monkeypatch.setattr(ingest, "_read", real)
        asyncio.run_coroutine_threadsafe(binds(), loop).result(20)
        return real(*a)

    await words_kept()
    monkeypatch.setattr(ingest, "_read", reads)
    try:
        await ingest.ingest(source, lines=6)
    except ingest.NotNow:
        pass
    await place.read_all()
    async with shadow.shadow_session() as s:
        assert native not in (await s.exec(select(ChatSession.native_session_id).where(ChatSession.chat_id == used.id))).all()
        there = set((await s.exec(select(ChatEvent.source_key).where(ChatEvent.chat_id == chat_id))).all())
    if core:
        await _whole(chat_id, sides)
    else:
        assert there >= _all_of(sides)
    assert (await night(used.native)).verdict in (chat_compare.SAME, chat_compare.EXPLAINED)


async def test_late_rows_are_not_settled_in_a_chat_the_session_has_left(place, begin, monkeypatch):  # noqa: F811
    own, chat_id, other = await own_chat(place), await begin(), await begin()
    sides, _old = _older_than_its_journal(chat_id)
    native, paths = lay(place.root, sides)
    await _late(own, chat_id, native, paths, await _todays_items(place, paths))
    real = chat_journals.cut_of

    async def unknown(*_a):
        raise CutUnknown("its journal cannot be read")

    monkeypatch.setattr(chat_journals, "cut_of", unknown)
    await place_today()
    aside, shown = await count(ChatSetAside), await count(ChatEvent, ChatEvent.chat_id == chat_id)
    assert aside

    async def meanwhile(*a):
        monkeypatch.setattr(chat_journals, "cut_of", real)
        async with _db() as s:
            await s.execute(text("UPDATE chat_sessions SET chat_id = :c WHERE native_session_id = :n"), {"c": other, "n": native})
            await s.commit()
        return await real(*a)

    async with _db() as s:
        row = (await s.exec(select(ChatSession.id).where(ChatSession.chat_id == chat_id))).one()
    monkeypatch.setattr(chat_journals, "cut_of", meanwhile)
    async with _db() as s:
        assert await handover.settle_late_rows(s, await s.get(Chat, chat_id), row, native) is False
        await s.commit()
    assert (await count(ChatSetAside), await count(ChatEvent, ChatEvent.chat_id == chat_id)) == (aside, shown)


@pytest.mark.parametrize("kind", ["begun in the core", "moved there"])
@pytest.mark.parametrize("when", ["before the core is asked", "after it was asked"])
@pytest.mark.parametrize("damaged", [False, True], ids=["healthy", "damaged"])
async def test_a_chat_somebody_writes_in_while_the_night_looks(place, begin, monkeypatch, kind, when, damaged):  # noqa: F811
    """It had rested for long when the files were listed. Healthy, it is no
    finding; a sign of damage counts whoever writes."""
    if kind == "moved there":
        chat = await place.add(load("tools"))
        await place.read_all()
        await handover.hand_over(chat.id)
        chat_id, native, paths = chat.id, chat.native, chat.paths
    else:
        chat_id = await begin()
        native, paths = lay(place.root, named(load("tools"), chat_id))
        await pin(chat_id, native)
        await place.read_all()
    for path in paths.values():
        os.utime(path, times=((utcnow() - timedelta(hours=5)).timestamp(),) * 2)
    if damaged:
        async with _db() as s:
            await s.execute(text("UPDATE chat_sessions SET last_error = :e"), {"e": ingest.INCOMPLETE})
            await s.commit()
    real, last = chat_compare._core_side, json.loads(paths["journal"].read_text().splitlines()[-1])["n"]

    async def goes_on() -> None:
        with open(paths["journal"], "a") as fh:
            fh.write(json.dumps({"n": last + 1, "at": utcnow().isoformat(), "type": "turn_started", "turn": "t-new",
                                 "ts": utcnow().isoformat()}) + "\n")

    async def asked(*a):
        if when == "before the core is asked":
            await goes_on()
            await core_reads()
            return await real(*a)
        said_ = await real(*a)
        await goes_on()
        return said_

    monkeypatch.setattr(chat_compare, "_core_side", asked)
    found = await night(native)
    if damaged:
        assert found.verdict == chat_compare.NOT_EXPLAINED and any(d.kind == "journal" for d in found.differences)
    else:
        assert found is None if kind == "begun in the core" else found.verdict != chat_compare.NOT_EXPLAINED, found


@pytest.mark.parametrize("when", ["after the files were listed", "just before"])
@pytest.mark.parametrize("hole", [False, True], ids=["whole", "a hole"])
async def test_a_hole_in_a_chat_of_the_core_alone_counts_whoever_writes(place, begin, monkeypatch, when, hole):  # noqa: F811
    """What the core has read it must have, also of a chat that is never at
    rest: else a real hole is only counted, night after night."""
    chat_id = await begin()
    native, paths = lay(place.root, named(load("tools"), chat_id))
    await pin(chat_id, native)
    await place.read_all()
    if hole:
        async with _db() as s:
            lost = (await s.exec(select(ChatEvent).where(ChatEvent.chat_id == chat_id, ChatEvent.kind == "message"))).first()
            key = lost.source_key
            await s.delete(lost)
            await s.commit()
    for path in paths.values():
        os.utime(path, times=((utcnow() - timedelta(hours=5)).timestamp(),) * 2)
    real, last = chat_compare._core_side, json.loads(paths["journal"].read_text().splitlines()[-1])["n"]
    wrote = []

    async def goes_on() -> None:
        wrote.append(1)
        with open(paths["journal"], "a") as fh:
            fh.write(json.dumps({"n": last + 1, "at": utcnow().isoformat(), "type": "turn_started", "turn": "t-new",
                                 "ts": utcnow().isoformat()}) + "\n")

    async def asked(*a):
        said_ = await real(*a)
        if not wrote:
            await goes_on()
        return said_

    if when == "just before":
        await goes_on()
    monkeypatch.setattr(chat_compare, "_core_side", asked)
    found = await night(native)
    assert wrote == [1]
    if hole:
        assert found is not None and found.verdict == chat_compare.NOT_EXPLAINED
        assert [d.kind for d in found.differences] == ["journal"] and key[:80] in found.differences[0].example
        assert chat_compare_nights.verdict_of(await chat_compare_nights.run_if_due()) == chat_compare_nights.DIFFERS
    else:
        assert found is None


async def test_a_line_that_has_only_its_own_time_is_cleared_too():
    """The core takes that time for its place as well."""
    begun = begun_in([{"n": 2, "at": "2026-12-22T20:00:00Z", "type": "entry", "key": "e:t:1", "kind": "message"}])
    assert begun["e:t:1"] == datetime(2026, 12, 22, 20, tzinfo=timezone.utc)


async def test_two_readers_begin_an_old_session_anew_only_once(place, begin, monkeypatch):  # noqa: F811
    """One from before there was a state. The second waited, and sent the first back to the beginning."""
    chat_id = await begin()
    native, paths = lay(place.root, named(load("tools"), chat_id))
    await pin(chat_id, native)
    await place.read_all()
    async with _db() as s:
        await s.execute(text("UPDATE chat_sessions SET journal_state = NULL"))
        await s.commit()
    (source,) = await chat_journals.sources()
    real, done = write.lock_chat, []

    async def held(db, of):
        if not done:
            done.append(1)
            await to_end(source)
        return await real(db, of)

    monkeypatch.setattr(write, "lock_chat", held)
    assert await ingest.ingest(source, lines=2) is False, "there is nothing more to read"
    async with _db() as s:
        assert (await s.exec(select(ChatSession.journal_offset))).one() == paths["journal"].stat().st_size


async def test_what_was_read_for_another_chat_is_not_stored_there(place, begin, used, monkeypatch):  # noqa: F811
    """The binding comes while the lines are read from the disk."""
    await handover.hand_over(used.id)
    before, chat_id = await entries(used.id), await begin()
    sides = named(load("story"), chat_id)
    native, _paths = lay(place.root, sides)
    monkeypatch.setattr(chat_journals, "BINDING_COMES_S", 0.0)
    source = next(x for x in await chat_journals.sources() if x.native_session_id == native)
    real, loop = ingest._read, asyncio.get_running_loop()

    async def moved() -> None:
        async with _db() as s:
            await s.execute(text("UPDATE chat_sessions SET chat_id = :c WHERE native_session_id = :n"), {"c": chat_id, "n": native})
            await s.execute(text("UPDATE chats SET native_session_id = :n WHERE id = :c"), {"c": chat_id, "n": native})
            await s.commit()

    def reads(*a):
        monkeypatch.setattr(ingest, "_read", real)
        asyncio.run_coroutine_threadsafe(moved(), loop).result(10)
        return real(*a)

    monkeypatch.setattr(ingest, "_read", reads)
    await words_kept()
    with pytest.raises(ingest.NotNow):
        await ingest.ingest(source)
    assert await entries(used.id) == before
    await place.read_all()
    await _whole(chat_id, sides)


@pytest.mark.parametrize("what", ["the beginning", "one in the middle"])
async def test_an_entry_that_was_read_and_is_not_there_is_noticed(place, begin, what):  # noqa: F811
    chat_id = await begin()
    sides = named(load("tools"), chat_id)
    native, paths = lay(place.root, sides)
    await pin(chat_id, native)
    whole = paths["journal"].read_bytes().splitlines(keepends=True)
    turn = next(i for i, x in enumerate(sides["journal"]) if x["type"] == "turn_started")
    paths["journal"].write_bytes(b"".join(whole[:turn + 3]))
    await place.read_all()
    gone = [e["key"] for e in await entries(chat_id)]
    assert gone
    paths["journal"].write_bytes(b"".join(whole))
    if what == "the beginning":
        async with _db() as s:
            await s.execute(text("DELETE FROM chat_events WHERE chat_id = :c"), {"c": chat_id})
            await s.commit()
        await place.read_all()
        assert (await noted(native))[0] == ingest.INCOMPLETE, "at once, when its turn ends"
    await place.read_all()
    if what != "the beginning":
        key = next(x["key"] for x in sides["journal"] if x["type"] == "entry" and x["kind"] == "tool")
        async with _db() as s:
            await s.execute(text("DELETE FROM chat_events WHERE chat_id = :c AND source_key = :k"), {"c": chat_id, "k": key})
            await s.commit()
    for path in paths.values():
        os.utime(path, times=((utcnow() - timedelta(minutes=5)).timestamp(),) * 2)
    found = await night(native)
    assert found.verdict == chat_compare.NOT_EXPLAINED and found.differences[0].kind == "journal"
    if what != "the beginning":
        assert "not in the chat" in found.differences[0].what and "tool:" in found.differences[0].example


async def test_all_who_can_take_a_session_over_at_once(place, begin, monkeypatch):  # noqa: F811
    """Many rounds, every one a new chat, with no order given."""
    from app.services.chat_record_import import import_session_file
    from app.services.transcript_adapters import adapter_for

    await words_kept()
    rnd, real = random.Random(5), chat_journals._cut

    async def cut(*a):  # reading a long copy takes its time
        known = await real(*a)
        await asyncio.sleep(rnd.choice([0, 0.02, 0.15]))
        return known

    monkeypatch.setattr(chat_journals, "_cut", cut)
    async with _db() as s:
        agent = agent_snapshot(await s.get(Agent, place.agent.id))
    lost = []
    for n in range(25):
        chat_id = await begin()
        sides = json.loads(json.dumps(named(load(rnd.choice(["tools", "story", "queue"])), chat_id)).replace("01a29f5", f"{n:02d}a29f5").replace("m-", f"{n}m-"))
        native, paths = lay(place.root, sides)
        await pin(chat_id, native)
        source = next(x for x in await chat_journals.sources() if x.native_session_id == native)

        async def imports():
            await asyncio.sleep(rnd.random() * 0.03)
            async with _db() as s:
                await import_session_file(s, agent, adapter_for(agent), paths["today"])
                await s.commit()

        async def reads():
            await asyncio.sleep(rnd.random() * 0.01)
            while await ingest.ingest(source, lines=3):
                await asyncio.sleep(0)

        await asyncio.gather(imports(), reads(), imports(), reads())
        await reads()
        if not {e["key"] for e in await entries(chat_id)} >= _all_of(sides) or await count(ChatSetAside, ChatSetAside.chat_id == chat_id):
            lost.append(n)
        for path in paths.values():
            path.unlink()
    assert lost == []


@pytest.mark.parametrize("core", [True, False])
async def test_writers_in_the_middle_do_not_stop_the_binding(place, program, api, monkeypatch, core):  # noqa: F811
    """They write into the agent's own chat, under the session that MC binds
    at this moment. Each waiting for the other, one was thrown out; for a
    chat of the core that can be its first answer."""
    own = await own_chat(place)
    chat_id = uuid.UUID((await api("POST", CHATS, json={"agentId": str(place.agent.id), "core": core}))[1]["id"])
    native, paths = lay(place.root, named(load("tools"), chat_id))
    paths["journal"].unlink()  # today's row itself comes along
    async with _db() as s:
        row = (await chat_record.ensure_session(s, await s.get(Chat, own), native_session_id=native, harness="omp",
                                                runtime_id=None, model=None, place=None, transcript_path=None)).id
        await s.commit()

    async def writers():
        for n, wait in ((1, 0), (2, 0.6)):
            async with _db() as s:
                await write.lock_chat(s, own)
                await asyncio.sleep(wait)
                await chat_record.upsert_events(s, own, row, [(f"more-{n}", {"kind": "message", "role": "assistant", "text": "x"})])
                await s.commit()

    real, tasks = write.move_entries, []

    async def slowly(*a, **k):
        got = await real(*a, **k)
        if not tasks:
            tasks.append(asyncio.create_task(writers()))
            await asyncio.sleep(0.3)
        return got

    monkeypatch.setattr(chat_record.core_write, "move_entries", slowly)
    await pin(chat_id, native)
    await tasks[0]
    await place_today()
    assert await count(ChatEvent, ChatEvent.chat_id == own) == 0
    assert await count(ChatEvent, ChatEvent.source_key.in_(["more-1", "more-2"])) == 2, "nobody was thrown out"


@pytest.mark.parametrize("where", ["in the file", "in the database", "on the way to the core"])
async def test_one_broken_file_takes_no_other_along(place, begin, make_agent, monkeypatch, where):  # noqa: F811
    from app.services import chat_record_import as imp

    other = await make_agent(name="Zed", slug="omp-z", harness="omp", sealed=False)
    chat_id = await begin()
    broken, _ = lay(place.root, load("story"))
    await pin(chat_id, broken)
    lay(place.root, load("queue"))
    lay(place.root.parents[1] / "omp-z" / "omp-sessions", load("tools"))
    real, raises = imp.imported_items, imp.chat_record._leave_to_core

    def file(agent, adapter, path):
        if broken in path.name:
            raise ValueError("a broken file")
        return real(agent, adapter, path)

    async def database(db, chat, native):
        if native == broken:
            await db.execute(text("SELECT no_such_column FROM chats"))
        await raises(db, chat, native)

    async def way(db, chat, native):
        if native == broken:
            raise PermissionError("no")
        await raises(db, chat, native)

    if where == "in the file":
        monkeypatch.setattr(chat_journals, "leave_to_core", _nothing)
        monkeypatch.setattr(imp, "imported_items", file)
    else:
        monkeypatch.setattr(chat_record, "_leave_to_core", database if where == "in the database" else way)
    async with _db() as s:
        stats = await import_all(s)
    assert len(stats.errors) == 1 and broken in stats.errors[0]
    async with _db() as s:
        for agent_id in (place.agent.id, other.id):
            (own,) = (await s.exec(select(Chat.id).where(Chat.legacy_agent_id == agent_id, Chat.agent_default.is_(True)))).all()
            assert await count(ChatEvent, ChatEvent.chat_id == own) > 0
    if where == "in the file":
        async with _db() as s:
            assert (await s.exec(select(ChatSession.last_error).where(ChatSession.native_session_id == broken))).one() == "ValueError"


async def test_nor_does_it_for_one_agent_alone(place, monkeypatch):  # noqa: F811
    """Called with the agent's row itself, which a rollback empties."""
    from app.services import chat_record_import as imp

    broken, _ = lay(place.root, load("story"))
    lay(place.root, load("queue"))
    real = imp.imported_items

    def file(agent, adapter, path):
        if broken in path.name:
            raise ValueError("a broken file")
        return real(agent, adapter, path)

    monkeypatch.setattr(imp, "imported_items", file)
    monkeypatch.setattr(imp, "session_files", lambda *a, _all=imp.session_files: sorted(_all(*a), key=lambda p: broken not in p.name))
    stats = imp.ImportStats()
    async with _db() as s:
        await imp.import_agent(s, await s.get(Agent, place.agent.id), stats)
    assert (len(stats.errors), stats.files_imported) == (1, 1)


async def _nothing(*_a) -> None:
    pass


async def test_two_devices_begin_at_the_same_moment(place, program, api):  # noqa: F811
    """Two chats, one own chat of the agent; and the same chat told twice at once whose session it has."""
    made = await asyncio.gather(*(api("POST", CHATS, json={"agentId": str(place.agent.id), "core": True}) for _ in range(2)))
    assert [m[0] for m in made] == [201, 201] and len({m[1]["id"] for m in made}) == 2
    assert await count(Chat, Chat.agent_default.is_(True)) == 1 and await count(Chat) == 3
    lay_picture(place.root)
    chat_id = uuid.UUID(made[0][1]["id"])
    sides = named(load("tools"), chat_id)
    native, _ = lay(place.root, sides)
    await place_today()
    said_ = await asyncio.gather(*(
        api("PUT", f"{CHATS}/{chat_id}/native-session", json={"nativeSessionId": native}) for _ in range(2)))
    assert [s for s, _ in said_] == [200, 200]
    await place.read_all()
    keys = [e["key"] for e in await entries(chat_id)]
    assert {x["key"] for x in sides["journal"] if x["type"] == "entry"} <= set(keys) and not [k for k in keys if ":message:" in k]


# ── A person's own setting ───────────────────────────────────────────────


async def test_the_preview_is_kept_per_person(api, client):
    path = "/api/v1/settings/chat.view"
    status, nothing = await api("GET", path)
    assert status == 200 and nothing.get("value") is None
    assert (await api("PUT", path, json={"value": {"preview": True}}))[0] == 200
    assert (await api("GET", path))[1]["value"] == {"preview": True}
    _other, auth = await _user(role="admin")
    assert (await client.get(path, headers=auth)).json().get("value") is None, "nobody else's"
