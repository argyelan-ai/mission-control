"""A chat moves into the chat core's record, and back (``handover.py``).

On real recorded sessions (``fixtures/chat_compare``), laid out where the
harness puts them, through today's import and the core's ingester."""
from __future__ import annotations

import asyncio
import contextlib
import json
import os
from types import SimpleNamespace

import pytest
from sqlalchemy import text
from sqlmodel import select

from app import database
from app.config import settings
from app.models.chat_record import Chat, ChatEvent, ChatSentMessage, ChatSession
from app.services import chat_compare, chat_journals, chat_messages, chat_record
from app.services.chat_core import handover, ingest, shadow, write
from app.services.chat_record_import import agent_snapshot, import_all, imported_items
from app.utils import utcnow
from tests.chat_journal_kit import entries, from_before, to_end, words_kept  # noqa: F401 — fixture used by name
from tests.test_chat_core_compare import lay, load
from tests.test_chat_core_write import _db
from tests.test_chat_record import flag_on, host_home  # noqa: F401 — fixtures used by name

pytestmark = [pytest.mark.asyncio, pytest.mark.postgres, pytest.mark.usefixtures("flag_on", "from_before")]


@pytest.fixture
async def place(host_home, flag_on, make_agent, monkeypatch):  # noqa: F811
    """One agent; its files, both records, and what reads them."""
    monkeypatch.setattr(settings, "chat_core_mode", "on")
    monkeypatch.setattr(database, "async_session_maker", _db)
    async with _db() as s:
        await s.execute(text("TRUNCATE chat_shadow.chats CASCADE"))
        await s.commit()
    agent = await make_agent(name="Omp", slug="omp-a", harness="omp", sealed=False)
    root = host_home / ".mc" / "agents" / "omp-a" / "omp-sessions"

    async def read_all() -> None:
        """Today's import, then the core's ingester, each to the end."""
        async with _db() as s:
            stats = await import_all(s)
            assert not stats.errors, stats.errors
        for source in await chat_journals.sources():
            await to_end(source)

    async def add(sides, chat_id=None) -> SimpleNamespace:
        native, paths = lay(root, sides)
        async with _db() as s:
            if chat_id is None:
                chat = Chat(title="t", legacy_agent_id=agent.id, native_session_id=native, harness="omp")
                s.add(chat)
                await s.flush()
                chat_id = chat.id
            s.add(ChatSession(chat_id=chat_id, native_session_id=native, harness="omp"))
            await s.commit()
        return SimpleNamespace(id=chat_id, native=native, paths=paths)

    return SimpleNamespace(agent=agent, root=root, add=add, read_all=read_all)


async def moved_case(place, case="tools"):
    chat = await place.add(load(case))
    await place.read_all()
    return chat


def said(rows: list[dict]) -> list[tuple]:
    """Entries without the numbers each record gives itself."""
    return [(r["key"], r["turn"], json.dumps(r["event"], sort_keys=True)) for r in rows]


async def picture(chat_id) -> dict:
    """All the record holds of a chat, but for the counters."""
    async with _db() as s:
        chat = await s.get(Chat, chat_id)
        rows = (await s.exec(select(ChatEvent).where(ChatEvent.chat_id == chat_id))).all()
        sessions = (await s.exec(select(ChatSession).where(ChatSession.chat_id == chat_id))).all()
        return {
            "core": chat.core_since is not None, "state": chat.state,
            "rows": sorted((r.source_key, r.kind, r.payload_hash, str(r.ts)) for r in rows),
            "sessions": sorted((x.native_session_id, x.writer or "", x.journal_offset, x.last_error or "") for x in sessions),
        }


def halves(sides, last_line: int):
    """A recorded session as it was at the end of a turn, and all of it."""
    until = next(x["at"] for x in sides["journal"] if x["n"] == last_line)
    first = {
        "journal": [x for x in sides["journal"] if x["n"] <= last_line],
        "today": [x for x in sides["today"] if x.get("timestamp", "") <= until],
        "own": [x for x in sides["own"] if x.get("timestamp", "") <= until],
    }
    return first, sides


# ── There ────────────────────────────────────────────────────────────────


@pytest.mark.parametrize("case", ["story", "tools", "stop", "compact", "restart-1"])
async def test_what_was_compared_is_what_the_chat_has_then(place, case):
    chat = await moved_case(place, case)
    compared = await entries(chat.id, shadow.shadow_session)
    async with _db() as s:
        before = await s.get(Chat, chat.id)
        rev = before.next_rev
    await handover.hand_over(chat.id)

    assert compared and said(await entries(chat.id)) == said(compared)
    async with _db() as s:
        now = await s.get(Chat, chat.id)
        (row,) = (await s.exec(select(ChatSession).where(ChatSession.chat_id == chat.id))).all()
        revs = (await s.exec(select(ChatEvent.rev).where(ChatEvent.chat_id == chat.id))).all()
    async with shadow.shadow_session() as s:
        old = await s.get(Chat, chat.id)
        assert now.state == old.state and now.state is not None
    assert now.core_since is not None and now.reset_rev >= rev, "whoever has the chat open loads it again"
    assert max(revs) < now.next_rev and len(set(revs)) == len(revs)
    assert row.writer == "core" and row.journal_offset == chat.paths["journal"].stat().st_size


async def test_nothing_comes_twice_after_it_and_a_second_call_does_nothing(place):
    chat = await moved_case(place)
    await handover.hand_over(chat.id)
    there = await picture(chat.id)
    await place.read_all()
    assert await picture(chat.id) == there, "today's import and the ingester find nothing to do"
    await handover.hand_over(chat.id)
    assert await picture(chat.id) == there


async def test_mcs_own_rows_stay_both_times(place):
    chat = await moved_case(place)
    async with _db() as s:
        row = (await s.exec(select(ChatSession).where(ChatSession.chat_id == chat.id))).one()
        await chat_record.upsert_events(s, chat.id, row.id, [
            ("switch:1", {"kind": "switch", "uuid": "a", "ts": "2026-12-22T20:04:14Z"}),
            ("card:mine", {"kind": "card", "uuid": "b", "ts": "2026-12-22T20:04:15Z"}),
        ])
        await s.commit()

    async def mine() -> set[str]:
        return {k for k, *_ in (await picture(chat.id))["rows"]} & {"switch:1", "card:mine"}

    await handover.hand_over(chat.id)
    assert await mine() == {"switch:1", "card:mine"}
    await handover.take_back(chat.id)
    assert await mine() == {"switch:1", "card:mine"}


async def test_what_was_there_before_the_journal_stays(place):
    """The journal began in the middle of the session."""
    sides = load("tools")
    head, rest = sides["today"][0], sides["today"][1:]
    older = [
        {"type": "message", "id": f"old{n}", "parentId": None, "timestamp": f"2026-12-22T19:0{n}:00.000Z",
         "message": {"role": role, "content": [{"type": "text", "text": f"before the journal {n}"}]}}
        for n, role in enumerate(("user", "assistant"))
    ]
    sides["today"] = [head, *older, *rest]
    size = len("".join(json.dumps(x, ensure_ascii=False) + "\n" for x in [head, *older]).encode())
    sides["journal"][0]["copy"]["bytes"] = size
    chat = await place.add(sides)
    await place.read_all()
    await handover.hand_over(chat.id)
    texts = [e["event"].get("text") for e in await entries(chat.id)]
    assert texts[:2] == ["before the journal 0", "before the journal 1"]
    assert len(texts) == 2 + len(await entries(chat.id, shadow.shadow_session)), "and nothing of the rest twice"


async def test_a_copy_the_journal_says_was_not_there_is_not_guessed_about(place):
    from app.services import chat_journals

    sides = load("tools")
    sides["journal"][0]["copy"] = None
    chat = await place.add(sides)
    with pytest.raises(chat_journals.CutUnknown, match="was not there, and it is"):
        await chat_journals.cut_of(place.agent.id, chat.native)


# ── Not now ──────────────────────────────────────────────────────────────


@pytest.fixture(autouse=True)
def quick(monkeypatch):
    monkeypatch.setattr(handover, "BETWEEN_S", 0.02)


async def refused(chat, reason: str) -> handover.CannotMove:
    before = await picture(chat.id)
    with pytest.raises(handover.CannotMove) as said_no:
        await handover.hand_over(chat.id)
    assert said_no.value.reason == reason
    assert await picture(chat.id) == before and not before["core"]
    return said_no.value


async def test_a_difference_without_an_explanation_stops_it(place):
    sides = load("tools")
    lost = next(x["key"] for x in sides["journal"] if x["type"] == "entry" and x["kind"] == "tool")
    sides["journal"] = [x for x in sides["journal"] if x.get("key") != lost]
    for n, line in enumerate(sides["journal"], 1):
        line["n"] = n
    chat = await place.add(sides)
    await place.read_all()
    assert (await refused(chat, "compare_not_clean")).why


async def test_nothing_to_compare_is_not_a_clean_comparison(place):
    async with _db() as s:
        chat = Chat(title="t", legacy_agent_id=place.agent.id, native_session_id="nothing-there")
        s.add(chat)
        await s.commit()
        chat = SimpleNamespace(id=chat.id)
    await refused(chat, "nothing_to_move")


async def test_it_waits_for_an_agent_that_works(place, monkeypatch):
    chat = await moved_case(place)

    async def good(**_kw):
        return SimpleNamespace(chats=[SimpleNamespace(session=chat.native, verdict=chat_compare.SAME, why=None)])

    monkeypatch.setattr(chat_compare, "compare_all", good)
    for what in ("turns", "helpers", "queue", "requests"):
        async with shadow.shadow_session() as s:
            row = await s.get(Chat, chat.id)
            kept, row.state = row.state, {**row.state, what: [{"id": "x"}]}
            s.add(row)
            await s.commit()
        await refused(chat, "message_waits" if what == "queue" else "agent_busy")
        async with shadow.shadow_session() as s:
            (await s.get(Chat, chat.id)).state = kept
            await s.commit()


async def test_what_comes_after_the_comparison_is_compared_too(place, monkeypatch):
    """A busy chat: it goes on just when it was compared. The next round has
    it, and looks only at what has changed."""
    first, whole = halves(load("story"), 28)
    chat = await place.add(first)
    await place.add(second(), chat.id)
    old = chat.paths["journal"].parent.parent.parent.rglob("*.jsonl")
    for path in old:
        if chat.native not in path.name:
            os.utime(path, (0, 1_700_000_000))
    await words_kept()
    compare, looked = chat_compare.compare_all, []

    async def and_then_it_goes_on(**kw):
        report = await compare(**kw)
        looked.append([c.session for c in report.chats])
        if len(looked) == 1:
            lay(place.root, whole)
            for path in place.root.rglob("*.jsonl"):
                if chat.native not in path.name:
                    os.utime(path, (0, 1_700_000_000))
            for source in await chat_journals.sources():
                await to_end(source)
        return report

    monkeypatch.setattr(handover, "BETWEEN_S", 0)
    monkeypatch.setattr(chat_compare, "compare_all", and_then_it_goes_on)
    await handover.hand_over(chat.id)
    assert len(looked) == 2 and len(looked[0]) == 2 and looked[1] == [chat.native]
    want = {x["key"] for sides in (whole, second()) for x in sides["journal"] if x["type"] == "entry"}
    assert want <= {r["key"] for r in await entries(chat.id)}


async def test_a_difference_is_not_forgotten_in_the_next_round(place, monkeypatch):
    """One session has a loss and rests; the other goes on in every round.
    Both are looked at again."""
    sides = second()
    lost = next(x["key"] for x in sides["journal"] if x["type"] == "entry" and x["kind"] == "tool")
    sides["journal"] = [x for x in sides["journal"] if x.get("key") != lost]
    for n, line in enumerate(sides["journal"], 1):
        line["n"] = n
    chat = await place.add(load("story"))
    broken = await place.add(sides, chat.id)
    for path in broken.paths.values():
        os.utime(path, (0, 1_700_000_000))
    await words_kept()
    compare, looked = chat_compare.compare_all, []

    async def and_the_other_goes_on(**kw):
        report = await compare(**kw)
        looked.append({c.session for c in report.chats})
        chat.paths["journal"].touch()
        return report

    monkeypatch.setattr(chat_compare, "compare_all", and_the_other_goes_on)
    no = await refused(chat, "compare_not_clean")
    assert looked[0] == looked[1] == {chat.native, broken.native}
    assert any(broken.native in why and "NOT explained" in why for why in no.why)


async def test_a_chat_that_never_rests_does_not_move(place, monkeypatch):
    chat = await moved_case(place)
    compare = chat_compare.compare_all

    async def and_then_it_goes_on(**kw):
        report = await compare(**kw)
        lines = chat.paths["journal"].read_text().splitlines()
        last = json.loads(lines[-1])
        with open(chat.paths["journal"], "a") as fh:
            fh.write(json.dumps({"n": last["n"] + 1, "at": last["at"], "type": "state"}) + "\n")
        for source in await chat_journals.sources():
            await to_end(source)
        return report

    monkeypatch.setattr(handover, "BETWEEN_S", 0)
    monkeypatch.setattr(chat_compare, "compare_all", and_then_it_goes_on)
    await refused(chat, "went_on")


async def test_it_does_not_wait_for_the_ingester(place):
    chat = await place.add(load("tools"))
    await words_kept()
    async with _db() as s:
        await import_all(s)
    await handover.hand_over(chat.id)
    want = {x["key"] for x in load("tools")["journal"] if x["type"] == "entry"}
    assert want <= {r["key"] for r in await entries(chat.id)}


@pytest.mark.parametrize("change, reason", [
    ({"archived_at": utcnow()}, "chat_archived"), ({"deleted_at": utcnow()}, "chat_deleted"), (None, "core_is_not_on")])
async def test_a_chat_that_cannot_move(place, monkeypatch, change, reason):
    chat = await moved_case(place)
    if change is None:
        monkeypatch.setattr(settings, "chat_core_mode", "shadow")
    else:
        async with _db() as s:
            row = await s.get(Chat, chat.id)
            for k, v in change.items():
                setattr(row, k, v)
            await s.commit()
    await refused(chat, reason)


@pytest.mark.parametrize("step", ["_begin_move", "_own_session", "_set_old_aside", "set_aside", "copy_entries", "refresh_state", "_add_up"])
async def test_a_failure_at_any_step_leaves_all_as_it_was(place, monkeypatch, step):
    chat = await moved_case(place)
    before, module = await picture(chat.id), handover if hasattr(handover, step) else write
    real = getattr(module, step)

    async def does_it_and_dies(*a, **kw):
        await real(*a, **kw)
        raise RuntimeError("the database is gone")

    with monkeypatch.context() as m:
        m.setattr(module, step, does_it_and_dies)
        with pytest.raises(RuntimeError):
            await handover.hand_over(chat.id)
    assert await picture(chat.id) == before
    await handover.hand_over(chat.id)
    there = await picture(chat.id)

    if step in ("_begin_move", "set_aside", "refresh_state", "_add_up"):
        with monkeypatch.context() as m:
            m.setattr(module, step, does_it_and_dies)
            with pytest.raises(RuntimeError):
                await handover.take_back(chat.id)
        assert await picture(chat.id) == there


async def test_todays_writer_in_the_middle_of_it(place):
    chat = await moved_case(place)
    path = chat.paths["today"]

    async def imports() -> None:
        for _ in range(6):
            async with _db() as s:
                row = (await s.exec(select(ChatSession).where(ChatSession.chat_id == chat.id))).one()
                row.imported_bytes = 0
                await s.commit()
                await import_all(s)
            await asyncio.sleep(0)

    assert path.exists()
    await asyncio.gather(imports(), handover.hand_over(chat.id))
    assert said(await entries(chat.id)) == said(await entries(chat.id, shadow.shadow_session))


@pytest.mark.parametrize("way, held, first", [
    ("there", "record", "_begin_move"), ("there", "shadow", "_begin_move"), ("back", "record", "_to_todays_writers")])
async def test_it_waits_for_whoever_writes_into_the_chat(place, monkeypatch, way, held, first):
    chat = await moved_case(place)
    if way == "back":
        await handover.hand_over(chat.id)
    began, real = [], getattr(handover, first)

    def noted(*a, **kw):
        began.append(1)
        return real(*a, **kw)

    monkeypatch.setattr(handover, first, noted)
    async with (_db if held == "record" else shadow.shadow_session)() as writer:
        await write.lock_chat(writer, chat.id)
        move = asyncio.create_task((handover.hand_over if way == "there" else handover.take_back)(chat.id))
        await asyncio.sleep(1.5)
        assert not began and not move.done(), "nothing is touched before the lock"
        await writer.rollback()
    await move
    assert began


async def test_a_stray_copy_of_a_moved_session_brings_nothing_twice(place):
    """A writer of today put the same session into the agent's own chat."""
    chat = await moved_case(place)
    await handover.hand_over(chat.id)
    there = await picture(chat.id)
    async with _db() as s:
        own = Chat(title="own", legacy_agent_id=place.agent.id, agent_default=True, harness="omp")
        s.add(own)
        await s.flush()
        stray = ChatSession(chat_id=own.id, native_session_id=chat.native, harness="omp")
        s.add(stray)
        await s.flush()
        await chat_record.upsert_events(s, own.id, stray.id, [
            ("a:message:0", {"kind": "message", "uuid": "a", "role": "user", "text": "twice", "ts": "2026-12-22T20:04:14Z"}),
            ("switch:1", {"kind": "switch", "uuid": "b", "ts": "2026-12-22T20:04:15Z"})])
        await s.commit()
        await chat_record.merge_strays(s, await s.get(Chat, chat.id))
        await s.commit()
    now = await picture(chat.id)
    assert {k for k, *_ in now["rows"]} - {k for k, *_ in there["rows"]} == {"switch:1"} and now["core"]


# ── It goes on there ─────────────────────────────────────────────────────


def second() -> dict:
    """Another recorded session, with message ids of its own as in life."""
    return json.loads(json.dumps(load("tools")).replace("m-1", "m-second"))


async def went_on(place) -> SimpleNamespace:
    """Moved in the middle of a session; then more turns and a whole new
    session with its steps and files."""
    first, whole = halves(load("story"), 28)
    chat = await place.add(first)
    await place.read_all()
    await handover.hand_over(chat.id)
    lay(place.root, whole)
    await place.read_all()
    later = await place.add(second(), chat.id)
    await place.read_all()
    return SimpleNamespace(**vars(chat), second=later.native)


async def test_a_moved_chat_goes_on_without_a_gap_and_nothing_twice(place):
    chat = await went_on(place)
    got = said(await entries(chat.id))
    keys = [k for k, *_ in got]
    assert len(set(keys)) == len(keys)
    lines = [x for sides in (load("story"), second()) for x in sides["journal"]]
    assert {x["key"] for x in lines if x["type"] == "entry"} <= set(keys)
    now = await picture(chat.id)
    assert [w for _, w, *_ in now["sessions"]] == ["core", "core"], "also the session that began after the move"
    assert not [k for k, *_ in now["rows"] if k.endswith(":message:0")], "and nothing of today's writers beside it"


@pytest.mark.parametrize("second_begins", ["before the move", "in the middle of it", "after it"])
async def test_both_writers_run_and_each_message_is_there_once(place, second_begins):
    """As in life: today's import and the core's ingester all the time, the
    files grow, and the chat moves meanwhile. Whoever looks never sees a
    message of both writers beside each other."""
    first, whole = halves(load("story"), 28)
    chat = await place.add(first)
    await words_kept()
    running, seen = True, []

    async def todays() -> None:
        while running:
            async with _db() as s:
                await import_all(s)
            await asyncio.sleep(0.02)

    async def cores() -> None:
        while running:
            for source in await chat_journals.sources():
                with contextlib.suppress(ingest.NotNow):
                    await ingest.ingest(source, lines=5)
            await asyncio.sleep(0.02)

    async def reader() -> None:
        while running:
            rows = await entries(chat.id)
            for native, sides in ((chat.native, whole), (new.native, second())):
                core = {x["key"] for x in sides["journal"] if x["type"] == "entry"}
                old = {x["id"] for x in sides["today"] if x["type"] == "message"}
                has = {r["key"] for r in rows}
                both = has & core and {k for k in has if k.split(":")[0] in old}
                if both:
                    seen.append((native, both))
            await asyncio.sleep(0.02)

    new = SimpleNamespace(native=lay(place.root.parent / "not-yet", second())[0])
    if second_begins == "before the move":
        await place.add(second(), chat.id)
    tasks = [asyncio.create_task(f()) for f in (todays, cores, reader)]
    try:
        moving = asyncio.create_task(_until_moved(chat.id))
        if second_begins == "in the middle of it":
            await asyncio.sleep(0.05)
            await place.add(second(), chat.id)
        await moving
        lay(place.root, whole)
        if second_begins == "after it":
            await place.add(second(), chat.id)
        want = {x["key"] for sides in (whole, second()) for x in sides["journal"] if x["type"] == "entry"}
        for _ in range(400):
            if want <= {r["key"] for r in await entries(chat.id)}:
                break
            await asyncio.sleep(0.05)
        await asyncio.sleep(0.3)
    finally:
        running = False
        await asyncio.gather(*tasks)
    now = await picture(chat.id)
    keys = [k for k, *_ in now["rows"]]
    assert want <= set(keys) and not [k for k in keys if k.endswith((":message:0", ":thinking:0"))], "all of it, and once"
    assert seen == [], "at no moment"
    assert [w for _, w, *_ in now["sessions"]] == ["core", "core"]
    texts = [json.loads(e)["text"] for _, _, e in said(await entries(chat.id)) if json.loads(e).get("role") == "user"]
    assert len(texts) == len(set(texts)) == 4


async def _until_moved(chat_id) -> None:
    why = None
    for _ in range(200):
        try:
            return await handover.hand_over(chat_id)
        except handover.CannotMove as no:
            why = (no.reason, no.why)
            assert no.reason in ("went_on", "compare_not_clean", "agent_busy"), why
            await asyncio.sleep(0.05)
    raise AssertionError(why)


# ── And back ─────────────────────────────────────────────────────────────


async def test_the_way_back_has_all_that_was_said_meanwhile(place):
    """Exactly what the chat would have been without the core."""
    chat = await went_on(place)
    await handover.take_back(chat.id)
    back = await picture(chat.id)
    assert not back["core"] and back["state"] is None
    assert [(w, o) for _, w, o, _ in back["sessions"]] == [("", 0), ("", 0)]
    async with _db() as s:
        await s.execute(text("DELETE FROM chat_events"))
        await s.execute(text("UPDATE chat_sessions SET imported_bytes = 0"))
        await s.commit()
        await import_all(s)
    never = await picture(chat.id)
    assert back["rows"] and back["rows"] == never["rows"]
    await place.read_all()
    assert (await picture(chat.id))["rows"] == back["rows"]


async def test_the_way_back_takes_what_only_the_journal_said_away(place):
    """Its cards have a key like MC's own rows."""
    chat = await moved_case(place)
    await handover.hand_over(chat.id)
    last = load("tools")["journal"][-1]
    with open(chat.paths["journal"], "a") as fh:
        for n, (kind, data) in enumerate((("error", {"code": "x", "text": "t"}), ("notice", {"code": "y"})), 1):
            fh.write(json.dumps({"n": last["n"] + n, "at": last["at"], "ts": last["at"], "type": "entry", "turn": None,
                                 "key": f"card:j{n}", "kind": kind, "native_ref": None, "data": data}) + "\n")
    await place.read_all()

    async def cards() -> set[str]:
        return {k for k, *_ in (await picture(chat.id))["rows"] if k.startswith("card:j")}

    assert await cards() == {"card:j1", "card:j2"}
    await handover.take_back(chat.id, all_the_same=True)
    assert await cards() == set()


async def test_messages_answered_in_the_shadow_time_do_not_wait_after_the_move(place):
    chat = await moved_case(place)
    async with _db() as s:
        s.add(ChatSentMessage(chat_id=chat.id, message_id="m-1", text="x", origin="operator", state="queued",
                              accepted_at=utcnow(), asked_at=utcnow()))
        await s.commit()

    async def waiting() -> list:
        async with _db() as s:
            return await chat_messages._waiting_rows(s, chat.id, "queued")

    await handover.hand_over(chat.id)
    async with shadow.shadow_session() as s:
        await s.execute(text("TRUNCATE chat_shadow.chats CASCADE"))
        await s.commit()
    assert await waiting() == [], "the entry came along, so nobody needs the shadow for it"


async def test_the_command_says_what_it_did(place, capsys):
    chat = await moved_case(place)
    assert await handover._main("there", str(chat.id)) == 0 and (await picture(chat.id))["core"]
    assert await handover._main("back", str(chat.id)) == 0 and not (await picture(chat.id))["core"]
    async with _db() as s:
        (await s.get(Chat, chat.id)).archived_at = utcnow()
        await s.commit()
    assert await handover._main("there", str(chat.id)) == 1
    assert "NOT DONE, nothing was changed: chat_archived" in capsys.readouterr().out


async def test_there_and_back_and_there_again(place):
    chat = await moved_case(place)
    await handover.hand_over(chat.id)
    there = await picture(chat.id)
    await handover.take_back(chat.id)
    await place.read_all()
    await handover.hand_over(chat.id)
    assert await picture(chat.id) == there


async def test_a_chat_that_went_on_can_move_again(place):
    chat = await went_on(place)
    there = await picture(chat.id)
    await handover.take_back(chat.id)
    await place.read_all()
    await handover.hand_over(chat.id)
    assert (await picture(chat.id))["rows"] == there["rows"]


async def test_no_way_back_without_todays_copy(place):
    chat = await moved_case(place)
    await handover.hand_over(chat.id)
    there = await picture(chat.id)
    chat.paths["today"].unlink()
    chat.paths["own"].unlink()
    with pytest.raises(handover.CannotMove) as said_no:
        await handover.take_back(chat.id)
    assert (said_no.value.reason, said_no.value.why) == (
        "old_copy_incomplete", [f"{chat.native}: today's copy of this session is not there"])
    assert await picture(chat.id) == there


@pytest.mark.parametrize("mode", ["shadow", "off"])
async def test_the_way_back_works_when_the_core_is_switched_off(place, monkeypatch, mode):
    chat = await moved_case(place)
    await handover.hand_over(chat.id)
    monkeypatch.setattr(settings, "chat_core_mode", mode)
    await handover.take_back(chat.id)
    assert not (await picture(chat.id))["core"]


@pytest.mark.parametrize("who", ["import", "live writer"])
async def test_what_todays_writer_brings_between_the_cut_and_the_lock_comes_once(place, monkeypatch, who):
    """The agent goes on just after the cut was read: today's import, or its
    live writer row by row (``LiveRecorder``, which notes no size), has its
    turn, the core's ingester not yet. After the move and the ingester, the
    chat has every entry once, as the core has them."""
    first, whole = halves(load("story"), 28)
    chat = await place.add(first)
    await place.read_all()
    real, done = chat_journals.cut_of, []

    async def and_then_today_imports(*a, **kw):
        cut = await real(*a, **kw)
        if not done:
            done.append(lay(place.root, whole))
            if who == "import":
                async with _db() as s:
                    assert not (await import_all(s)).errors
            else:
                files = await chat_journals.old_copies(place.agent)
                for key, ev in imported_items(agent_snapshot(place.agent), files.adapter, files[chat.native])[0]:
                    async with _db() as s:
                        row = (await s.exec(select(ChatSession).where(ChatSession.native_session_id == chat.native))).one()
                        await chat_record.upsert_events(s, row.chat_id, row.id, [(key, ev)])
                        await s.commit()
        return cut

    monkeypatch.setattr(handover, "BETWEEN_S", 0)
    monkeypatch.setattr(chat_journals, "cut_of", and_then_today_imports)
    assert (await handover.hand_over(chat.id))["after"] > 0 and done
    await place.read_all()
    assert said(await entries(chat.id)) == said(await entries(chat.id, shadow.shadow_session))


async def test_a_copy_that_became_shorter_does_not_hold_the_move_for_ever(place):
    """Today's copy is written anew, shorter (the same lines, fewer spaces),
    and today's import has not read it since: it says the longer size. The
    move goes all the same, because nothing came in."""
    chat = await moved_case(place, "story")
    path = chat.paths["today"]
    lines = [json.loads(x) for x in path.read_text().splitlines() if x.strip()]
    path.write_text("".join(json.dumps(x, separators=(",", ":")) + "\n" for x in lines))
    async with _db() as s:
        row = (await s.exec(select(ChatSession).where(ChatSession.chat_id == chat.id))).one()
        assert row.imported_bytes > path.stat().st_size
    assert (await handover.hand_over(chat.id))["after"] > 0
