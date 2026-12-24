"""The nightly comparison: what a night says, and which one is clean."""
from __future__ import annotations

import asyncio
import json
import os
import uuid
from datetime import datetime, timedelta, timezone

import pytest
from sqlalchemy import event
from sqlmodel import select

from app import database
from app.config import settings
from app.models.activity import ActivityEvent
from app.models.chat_record import Chat, ChatSession
from app.services import chat_compare as compare
from app.services import chat_compare_nights as nights
from app.services import chat_record
from app.services.chat_core.compare import Difference
from tests.test_chat_core_compare import fleet, lay, load  # noqa: F401 — fixture used by name
from tests.test_chat_core_write import _db
from tests.test_chat_record import flag_on, host_home  # noqa: F401 — fixtures used by name

pytestmark = pytest.mark.asyncio

NOW = datetime(2026, 12, 24, 4, 10, tzinfo=timezone.utc)
EARLY = NOW - timedelta(hours=1)
DAY = timedelta(days=1)


@pytest.fixture
def night(client, monkeypatch):
    """One night with the given verdicts; ``night.asked``: since when."""
    monkeypatch.setattr(settings, "chat_core_mode", "shadow")
    monkeypatch.setattr(database, "async_session_maker", _db)
    nights._waited.clear()

    async def run(*chats, now=NOW, fails=None):
        async def compare_all(*, since, chat_id=None):
            run.asked.append(since)
            if fails is not None:
                raise fails
            made = [c if isinstance(c, compare.ChatReport) else compare.ChatReport("secret title", c, str(uuid.uuid4()), "s1") for c in chats]
            return compare.Report(now, since, "shadow", chats=made)

        monkeypatch.setattr(compare, "compare_all", compare_all)
        return await nights.run_if_due(now)

    run.asked = []
    return run


async def _kept() -> list[ActivityEvent]:
    async with _db() as s:
        return list((await s.exec(select(ActivityEvent).where(ActivityEvent.event_type == nights.NIGHT))).all())


@pytest.mark.parametrize("chats, word", [
    ([compare.SAME, compare.EXPLAINED], nights.CLEAN), ([], nights.EMPTY), ([compare.SAME, compare.NOT_EXPLAINED], nights.DIFFERS),
    ([compare.SAME, compare.NOT_CHECKED], nights.NOT_CHECKED), ([compare.LATER], nights.NOT_CHECKED),
    ([compare.LATER, compare.NOT_EXPLAINED], nights.DIFFERS),
])
async def test_only_what_was_compared_without_a_difference_is_clean(night, chats, word):
    assert nights.verdict_of(await night(*chats, now=NOW + timedelta(hours=2))) == word
    (event,) = await _kept()
    assert event.title.endswith(word) and event.severity == ("info" if word in (nights.CLEAN, nights.EMPTY) else "warning")


async def test_a_night_waits_for_whoever_is_still_writing(night):
    """One who writes at four in the morning costs no night."""
    for n in range(3):
        assert await night(compare.SAME, compare.LATER, now=EARLY + n * timedelta(minutes=10)) is None
    assert await _kept() == []
    assert nights.verdict_of(await night(compare.SAME, compare.SAME, now=EARLY + timedelta(minutes=30))) == nights.CLEAN


@pytest.mark.parametrize("ends", ["after so many rounds", "at six"])
async def test_but_not_for_ever(night, ends):
    if ends == "at six":
        assert await night(compare.LATER, now=EARLY) is None
        said = await night(compare.LATER, now=EARLY.replace(hour=5, minute=0))
    else:
        for n in range(nights.AGAIN - 1):
            assert await night(compare.LATER, now=EARLY + n * timedelta(minutes=1)) is None
        said = await night(compare.LATER, now=EARLY + timedelta(minutes=9))
    assert nights.verdict_of(said) == nights.NOT_CHECKED and "still going on" in said["why"]
    assert await night(compare.SAME) is None and len(await _kept()) == 1, "it is written, and stays"
    assert "still going on" in await nights.as_text(1, now=NOW)


@pytest.mark.parametrize("bad", [compare.NOT_EXPLAINED, compare.NOT_CHECKED])
@pytest.mark.parametrize("before", [0, 2])
async def test_what_is_really_open_is_written_at_once_and_no_later_round_washes_it_off(night, bad, before):
    for n in range(before):
        assert await night(compare.LATER, now=EARLY + n * timedelta(minutes=10)) is None
    said = await night(compare.SAME, compare.LATER, bad, now=EARLY + timedelta(minutes=30))
    assert nights.verdict_of(said) == (nights.DIFFERS if bad == compare.NOT_EXPLAINED else nights.NOT_CHECKED)
    for n in range(4, 8):
        assert await night(compare.SAME, now=EARLY + n * timedelta(minutes=10)) is None
    (kept,) = await _kept()
    assert kept.detail["verdicts"][bad] == 1


async def test_every_night_compares_all_there_is_once(night):
    await night(compare.NOT_EXPLAINED)
    assert await night(compare.SAME, now=NOW + timedelta(hours=5)) is None, "this night has its result"
    assert await night(compare.SAME, now=NOW + timedelta(hours=22)) is None, "until three in the morning it is the same one"
    await night(compare.SAME, now=NOW + 3 * DAY)
    assert len(night.asked) == 2 and all(at.year == 1 for at in night.asked), "never only what is new"


@pytest.mark.parametrize("verdicts, word", [
    ({"a verdict of a later version": 1}, nights.NOT_CHECKED), ({compare.SAME: 3, "a verdict of a later version": 1}, nights.NOT_CHECKED),
    ({compare.NOT_EXPLAINED: 1, "a verdict of a later version": 1}, nights.DIFFERS),
    ({compare.SAME: 1, compare.EXPLAINED: 2, compare.LATER: 0}, nights.CLEAN)])
async def test_only_what_is_known_to_be_good_is_clean(verdicts, word):
    assert nights.verdict_of({"finished": True, "compared": sum(verdicts.values()), "verdicts": verdicts}) == word


@pytest.mark.parametrize("later", [timedelta(0), -timedelta(hours=1)], ids=["the same time", "the clock was set back"])
async def test_the_last_word_about_a_chat_counts_whatever_the_clock_says(fleet, later):  # noqa: F811
    chat, clock = str((await fleet.add("tools")).id), [NOW]

    def stamped(_mapper, _connection, row) -> None:
        row.created_at = clock[0]

    event.listen(ActivityEvent, "before_insert", stamped)
    try:
        for reason in ["a test", None, "again", None, "for good"]:
            await nights.leave_out(uuid.UUID(chat), reason)
            assert await nights.left_out() == ({chat: reason} if reason else {})
            clock[0] += later
    finally:
        event.remove(ActivityEvent, "before_insert", stamped)
    async with _db() as s:
        assert len({r.created_at for r in (await s.exec(select(ActivityEvent))).all()}) == (5 if later else 1), "the clock was really like that"


async def _said(at, **detail):
    async with _db() as s:
        s.add(ActivityEvent(event_type=nights.NIGHT, title="x", created_at=at, detail={
            "night": str(nights.night_of(at)), "seconds": 1, "finished": True, **detail}))
        await s.commit()


async def test_the_worst_of_two_results_counts_and_none_from_the_future(night):
    await _said(NOW, compared=2, verdicts={compare.NOT_EXPLAINED: 1})
    await _said(NOW + timedelta(seconds=30), compared=1, verdicts={compare.SAME: 1})
    assert (await nights.as_text(1, NOW)).startswith("2026-12-24  differs")
    await _said(NOW + 3 * DAY, compared=1, verdicts={compare.SAME: 1})  # the clock was wrong
    assert await night(compare.SAME, now=NOW + DAY) is not None
    assert await night(compare.SAME, now=NOW + DAY + timedelta(minutes=5)) is None and len(await _kept()) == 4
    assert nights.verdict_of(await night(compare.NOT_EXPLAINED, now=NOW + 3 * DAY)) == nights.DIFFERS, "that night has come only now"
    assert (await nights.as_text(1, NOW + 3 * DAY)).startswith("2026-12-27  differs")


@pytest.mark.parametrize("gone", [("journal", "today", "own"), ("journal", "today")])
async def test_a_conversation_whose_files_are_gone_is_named(fleet, gone):  # noqa: F811
    await fleet.add("tools")
    chat = await fleet.add("story")
    for side in gone:
        chat.paths[side].unlink()
    said = await nights.run_if_due(datetime.now(timezone.utc))
    assert nights.verdict_of(said) == (nights.NOT_CHECKED if "own" in gone else nights.DIFFERS)
    assert [c["session"] for c in said["chats"]] == [chat.native] and said["unheard"] == []


async def test_a_sealed_place_that_is_away_is_said(fleet, make_agent, make_board, monkeypatch):  # noqa: F811
    await fleet.add("tools")
    await make_agent(name="S", slug="place", harness="omp", sealed=True, scopes=["chat:session"], board_id=(await make_board()).id)

    async def away(_agent, **_kw):
        return None

    monkeypatch.setattr(compare.sealed_chat_mirror, "refresh", away)
    said = await nights.run_if_due(datetime.now(timezone.utc))
    assert said["lastCopy"] == ["place"] and "sealed place place: it could not be reached, compared up to its last copy" in await nights.as_text(1)


async def _worked(agent) -> None:
    """MC has words of it."""
    async with _db() as s:
        chat = Chat(title="t", legacy_agent_id=agent.id)
        s.add(chat)
        await s.flush()
        row = ChatSession(chat_id=chat.id, native_session_id="n")
        s.add(row)
        await s.flush()
        await chat_record.upsert_events(s, chat.id, row.id, [("k", {"kind": "message", "role": "user", "uuid": "k", "text": "x", "ts": NOW.isoformat()})])
        await s.commit()


async def test_an_agent_that_is_not_meant_to_write_journals_is_named_and_does_not_count(fleet, make_agent):  # noqa: F811
    """Its harness cannot, or its chat does not run on the service that does."""
    await fleet.add("tools")
    for slug, harness, runtime in (("other", "claude", "cli-bridge"), ("beside", "omp", "host"), ("idle", "claude", "cli-bridge")):
        agent = await make_agent(name=slug, slug=slug, harness=harness, agent_runtime=runtime, sealed=False)
        if slug != "idle":
            await _worked(agent)
    said = await nights.run_if_due(datetime.now(timezone.utc))
    assert (nights.verdict_of(said), said["notCovered"], said["unheard"]) == (nights.CLEAN, ["beside", "other"], [])
    assert "not covered, they write no journal and their chats do not move: beside, other" in await nights.as_text(1)


@pytest.mark.parametrize("how", ["no journal", "a folder nobody can read", "no folder", "it never worked"])
async def test_an_agent_that_worked_and_was_not_heard_is_never_clean(fleet, make_agent, host_home, how):  # noqa: F811
    await fleet.add("tools")
    agent = await make_agent(name="Two", slug="omp-b", harness="omp", sealed=False)
    root = host_home / ".mc" / "agents" / "omp-b" / "omp-sessions"
    if how in ("no journal", "a folder nobody can read"):
        _, paths = lay(root, load("story"))
        if how == "no journal":
            paths["journal"].unlink()
        else:
            os.chmod(paths["journal"].parent, 0)
    if how == "no folder":
        await _worked(agent)
    try:
        said = await nights.run_if_due(datetime.now(timezone.utc))
        text = await nights.as_text(1)
    finally:
        if how == "a folder nobody can read":
            os.chmod(paths["journal"].parent, 0o755)
    if how == "it never worked":
        assert nights.verdict_of(said) == nights.CLEAN and said["unheard"] == []
    else:
        assert nights.verdict_of(said) == nights.NOT_CHECKED and said["unheard"] == ["omp-b"] and "agent omp-b" in text


async def test_a_folder_beside_the_readable_ones_that_nobody_can_open(fleet, host_home):  # noqa: F811
    await fleet.add("tools")
    shut = host_home / ".mc" / "agents" / "omp-a" / "omp-sessions" / "--another--"
    shut.mkdir()
    os.chmod(shut, 0)
    try:
        said = await nights.run_if_due(datetime.now(timezone.utc))
    finally:
        os.chmod(shut, 0o755)
    assert said["unheard"] == ["omp-a"] and nights.verdict_of(said) == nights.NOT_CHECKED and said["compared"] == 1


async def test_a_place_cannot_write_a_sentence_as_its_version(night):
    said = await night(*(compare.ChatReport("t", compare.SAME, str(n), "s", version=v) for n, v in enumerate(["18.14.2", "a secret sentence", "x" * 21])))
    assert said["programs"] == ["18.14.2", "unknown"]


@pytest.mark.parametrize("fails, why", [(RuntimeError("words of a chat"), "RuntimeError"), (TimeoutError(), "longer than 300 s")])
async def test_a_run_that_does_not_finish_is_never_clean(night, fails, why):
    said = await night(fails=fails)
    assert nights.verdict_of(said) == nights.NOT_FINISHED and said["why"] == why and "words of a chat" not in json.dumps(said)


async def test_it_does_not_take_longer_than_its_limit(night, monkeypatch):
    monkeypatch.setattr(nights, "LIMIT_S", 0.05)
    await night(compare.SAME, now=NOW - DAY)

    async def for_ever(**_kw):
        await asyncio.sleep(30)

    monkeypatch.setattr(compare, "compare_all", for_ever)
    said = await nights.run_if_due(NOW)
    assert nights.verdict_of(said) == nights.NOT_FINISHED and said["seconds"] < 5


async def test_nothing_while_somebody_compares_or_the_core_is_off(night, monkeypatch):
    assert await night(fails=compare.Busy()) is None and await _kept() == []
    monkeypatch.setattr(settings, "chat_core_mode", "off")
    assert await night(compare.SAME) is None and await _kept() == []


async def test_a_night_keeps_ids_and_kinds_and_no_words(night):
    chat = compare.ChatReport("My secret plan", compare.NOT_EXPLAINED, "c-1", "s-1", why="x", version="18.14.2", differences=[
        Difference("agent", "has other words", None, "a secret"), Difference("agent", "has other words", None, "b"),
        Difference("step", "fine", "because")])
    said = await night(chat, compare.SAME)
    assert said["chats"] == [{"chatId": "c-1", "session": "s-1", "verdict": compare.NOT_EXPLAINED,
                              "differences": [{"count": 2, "kind": "agent", "what": "has other words"}]}]
    (event,) = await _kept()
    assert "secret" not in json.dumps(event.detail) + event.title and event.detail["programs"] == ["18.14.2"] and event.detail["code"]


async def test_a_test_chat_is_named_apart(night, capsys):
    async with _db() as s:
        chat = Chat(title="t")
        s.add(chat)
        await s.commit()
    bad = compare.ChatReport("t", compare.NOT_EXPLAINED, str(chat.id), "s-1")
    parse = compare._parser().parse_args
    assert await compare._main(parse(["--leave-out", str(chat.id)])) == 2, "not without a reason"
    assert await compare._main(parse(["--leave-out", str(uuid.uuid4()), "--reason", "x"])) == 2, "no such chat"
    assert await compare._main(parse(["--leave-out", str(chat.id), "--reason", "differs on purpose"])) == 0
    said = await night(bad, compare.SAME)
    assert nights.verdict_of(said) == nights.CLEAN and said["compared"] == 1
    assert said["leftOut"] == [{"chatId": str(chat.id), "verdict": compare.NOT_EXPLAINED, "reason": "differs on purpose"}]
    assert nights.verdict_of(await night(bad, now=NOW + DAY)) == nights.EMPTY, "it alone proves nothing"
    assert await compare._main(parse(["--count-again", str(chat.id)])) == 0
    assert nights.verdict_of(await night(bad, now=NOW + 2 * DAY)) == nights.DIFFERS


async def test_the_list_shows_every_night_also_a_missing_one(night):
    await night(compare.SAME, now=NOW - 3 * DAY)
    await night(fails=TimeoutError(), now=NOW - DAY)
    await night(compare.ChatReport("t", compare.NOT_EXPLAINED, "c-1", "s-1", differences=[Difference("agent", "has other words")]))
    lines = (await nights.as_text(4, NOW)).splitlines()
    assert [x.split("  ")[0:2] for x in lines if not x.startswith(" ")] == [
        ["2026-12-24", "differs"], ["2026-12-23", "not finished"], ["2026-12-22", "no result"], ["2026-12-21", "clean"]]
    assert "    c-1 (session s-1): different, NOT explained" in lines and "        1 x agent: has other words" in lines


async def test_the_real_comparison_once_through(fleet):  # noqa: F811
    await fleet.add("story")
    said = await nights.run_if_due(datetime.now(timezone.utc))
    assert (nights.verdict_of(said), said["compared"], said["programs"]) == (nights.CLEAN, 1, ["18.14.2"])


async def test_the_sweep_starts_it_and_does_not_fall_over_it(night, monkeypatch, flag_on):  # noqa: F811
    from app.services.chat_record_import import ChatRecordSync

    called = []

    async def due():
        called.append(1)
        raise RuntimeError

    monkeypatch.setattr(nights, "run_if_due", due)
    assert await ChatRecordSync().sweep_once() is not None and called == [1]
