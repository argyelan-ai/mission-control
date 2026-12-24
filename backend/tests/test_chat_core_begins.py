"""A chat that begins in the chat core: made there with its first message,
never written by today's writers (``chats.core_since`` from the start)."""
from __future__ import annotations

import hashlib
import io
import json
import uuid
from datetime import timedelta
from types import SimpleNamespace

import pytest
from sqlmodel import func, select

from app.config import settings
from app.models.chat_record import Chat, ChatEvent, ChatSession, ChatSetAside
from app.services import chat_compare, chat_compare_nights, chat_journals, chat_record
from app.services.acp_chat_transport import AcpChatUnreachableError
from app.services.chat_core import handover, shadow, write
from app.services.chat_record_import import import_all
from app.utils import utcnow
from tests.chat_journal_kit import entries, from_before, to_end  # noqa: F401 — fixture used by name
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
def begin(place, program, api):  # noqa: F811
    lay_picture(place.root)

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
    from sqlalchemy import text

    from app.services import chat_record_import
    from app.services.chat_core.journal import CutUnknown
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


# ── A person's own setting ───────────────────────────────────────────────


async def test_the_preview_is_kept_per_person(api, client):
    path = "/api/v1/settings/chat.view"
    status, nothing = await api("GET", path)
    assert status == 200 and nothing.get("value") is None
    assert (await api("PUT", path, json={"value": {"preview": True}}))[0] == 200
    assert (await api("GET", path))[1]["value"] == {"preview": True}
    _other, auth = await _user(role="admin")
    assert (await client.get(path, headers=auth)).json().get("value") is None, "nobody else's"
