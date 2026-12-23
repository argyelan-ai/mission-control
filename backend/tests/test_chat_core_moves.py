"""No move of a chat deletes a row, and what is not known stops it
(``handover.py``). Every case here once lost messages, or could have."""
# ruff: noqa: F811 — the fixtures of the other file, used by name
from __future__ import annotations

import json
import os
import uuid
from collections import Counter
from datetime import timedelta

import pytest
from sqlalchemy import text
from sqlmodel import select

from app.config import settings
from app.models.chat_record import Chat, ChatEvent, ChatMove, ChatSentMessage, ChatSession, ChatSetAside
from app.services import chat_compare, chat_journals, chat_messages, chat_record
from app.services.chat_core import handover, home, ingest, shadow, write
from app.services.chat_core.journal import Cut, CutUnknown
from app.services.chat_record_import import import_all
from app.utils import utcnow
from tests.chat_journal_kit import entries, from_before, words_kept  # noqa: F401 — fixture used by name
from tests.test_chat_core_compare import lay, load
from tests.test_chat_core_handover import halves, moved_case, picture, place, quick, second  # noqa: F401 — fixtures used by name
from tests.test_chat_core_write import _db
from tests.test_chat_record import flag_on, host_home  # noqa: F401 — fixtures used by name

pytestmark = [pytest.mark.asyncio, pytest.mark.postgres, pytest.mark.usefixtures("flag_on", "from_before")]


async def shown(chat_id, factory=_db) -> list[str]:
    """What a person reads, oldest first."""
    return [e["event"]["text"] for e in await entries(chat_id, factory)
            if e["event"].get("kind") in ("message", "notice") and e["event"].get("text")]


async def aside(chat_id=None) -> list[ChatSetAside]:
    async with _db() as s:
        rows = (await s.exec(select(ChatSetAside))).all()
        return [r for r in rows if chat_id in (None, r.chat_id)]


def older(sides, n=3):
    """The session had ``n`` messages before its journal began."""
    head, rest = sides["today"][0], sides["today"][1:]
    old = [{"type": "message", "id": f"old{i}", "parentId": None, "timestamp": f"2026-12-22T19:0{i}:00.000Z",
            "message": {"role": "user" if i % 2 == 0 else "assistant",
                        "content": [{"type": "text", "text": f"before the journal {i}"}]}} for i in range(n)]
    sides["today"] = [head, *old, *rest]
    sides["journal"][0]["copy"]["bytes"] = len(
        "".join(json.dumps(x, ensure_ascii=False) + "\n" for x in [head, *old]).encode())
    return sides


def rest(*chats) -> None:
    for chat in chats:
        for path in chat.paths.values():
            if path.exists():
                os.utime(path, (0, 1_700_000_000))


async def _refused(chat_id, reason: str, move=None, **kw) -> list[str]:
    before = await picture(chat_id)
    with pytest.raises(handover.CannotMove) as no:
        await (move or handover.hand_over)(chat_id, **kw)
    assert no.value.reason == reason, no.value
    assert await picture(chat_id) == before
    async with _db() as s:
        assert (await s.exec(select(ChatMove).where(ChatMove.direction != "session"))).all() == [] or before["core"]
    return no.value.why


# ── There: what is not known ─────────────────────────────────────────────


async def test_a_session_whose_journal_is_gone_stops_it(place):
    gone = await place.add(older(load("tools")))
    await place.add(load("story"), gone.id)
    await place.read_all()
    gone.paths["journal"].unlink()
    rest(gone)
    (why,) = await _refused(gone.id, "session_not_known")
    assert gone.native in why


@pytest.mark.parametrize("damage, says", [
    ("no copy named", "was not there"), ("copy longer than it is", "shorter"), ("no first line", "first line"),
    ("not readable at that moment", "not there")])
async def test_where_the_journal_began_is_not_known(place, monkeypatch, damage, says):
    sides = older(load("tools"))
    if damage == "no copy named":
        sides["journal"][0]["copy"] = None
    if damage == "copy longer than it is":
        sides["journal"][0]["copy"]["bytes"] = 10 ** 7
    chat = await place.add(sides)
    await place.read_all()
    if damage in ("no first line", "not readable at that moment"):
        real, path = chat_journals.cut_of, chat.paths["journal"]
        whole = path.read_bytes()

        async def then(*a):
            if damage == "no first line":
                path.write_bytes(whole.split(b"\n", 1)[1])
            else:
                path.rename(path.with_suffix(".away"))
            try:
                return await real(*a)
            finally:
                path.write_bytes(whole)

        monkeypatch.setattr(chat_journals, "cut_of", then)
    (why,) = await _refused(chat.id, "current_session_not_known")
    assert says in why and (await shown(chat.id))[:3] == [f"before the journal {i}" for i in range(3)]


async def test_rows_that_only_the_database_has_stay_in_sight(place):
    """Neither today's copy nor the core has them: nobody could show them
    again if they went."""
    chat = await place.add(older(load("tools")))
    await place.read_all()
    lines = chat.paths["today"].read_text().splitlines(True)
    chat.paths["today"].write_text("".join([lines[0], *lines[4:], "\n" * 5000]))
    counts = await handover.hand_over(chat.id)
    texts = await shown(chat.id)
    assert counts["only_here"] == 3 and [t for t in texts if t.startswith("before the journal")] == [
        f"before the journal {i}" for i in range(3)] and len(texts) == len(set(texts))
    assert any("they stay in the chat" in line for line in handover._told(counts))
    back = await handover.take_back(chat.id)
    assert back["missing"] == 0 and "before the journal 0" in await shown(chat.id)


async def _newest_back(chat_id) -> uuid.UUID:
    async with _db() as s:
        return (await s.exec(select(ChatMove.id).where(ChatMove.chat_id == chat_id, ChatMove.direction == "back")
                             .order_by(ChatMove.at.desc()))).first()


def _anew(path) -> None:
    """Today's copy written anew: the same entries, other ids. Also the ones
    from before the journal, which had stayed in sight."""
    path.write_text(path.read_text().replace("acp", "bcp").replace('"old', '"new'))


@pytest.mark.parametrize("copy", ["lost", "written anew"])
async def test_a_copy_with_other_ids_is_refused_and_taken_as_it_is_all_the_same(place, copy):
    """Without today's copy the agent's own file is read, and that names each
    message otherwise; a copy written anew does too. Nobody can tell by the
    keys which entry the chat showed, and the words are no proof: refused.
    All the same: the copy as it is, nothing beside it, and today's import
    that reads the file afterwards writes nothing a second time."""
    chat = await place.add(older(load("story")))
    await place.read_all()
    before = Counter(await shown(chat.id))
    await handover.hand_over(chat.id)
    path = chat.paths["today"]
    path.unlink() if copy == "lost" else _anew(path)
    why = await _refused(chat.id, "copy_ids_changed", handover.take_back)
    assert len(why) == 1 and chat.native in why[0] and ("own file" if copy == "lost" else "other ids") in why[0]
    counts = await handover.take_back(chat.id, all_the_same=True)
    assert counts["again"] == 0 and counts["anew"] == 1
    for when in ("back", "after today's import", "restored"):
        now = Counter(await shown(chat.id))
        # More is no double: the agent's own file has what it did by itself.
        assert all(now[t] <= max(before[t], 1) for t in now), f"{when}, twice: {now - before}"
        # The agent's own file has nothing from before the journal: it is set
        # aside with all else, and 'restore' shows it.
        assert not before - now or (copy == "lost" and when != "restored"), f"{when}, gone: {before - now}"
        await place.read_all()
        if when == "after today's import":
            await handover.restore(await _newest_back(chat.id))


@pytest.mark.parametrize("copy", ["lost", "written anew"])
async def test_a_copy_with_other_ids_is_refused_a_month_later_too(place, copy):
    """What the copy looked like when the chat moved is kept as long as the
    chat is moved: the month after which set-aside rows go is no reason."""
    chat = await place.add(older(load("story")))
    await place.read_all()
    await handover.hand_over(chat.id)
    async with _db() as s:
        await chat_record.forget_set_aside(s, before=utcnow() + timedelta(days=1))
    path = chat.paths["today"]
    path.unlink() if copy == "lost" else _anew(path)
    await _refused(chat.id, "copy_ids_changed", handover.take_back)
    await handover.take_back(chat.id, all_the_same=True)
    async with _db() as s:
        await chat_record.forget_set_aside(s, before=utcnow() + timedelta(days=1))
        assert (await s.exec(select(ChatMove))).all() == [], "once it is back, its moves go after the month"


@pytest.mark.parametrize("copy", ["lost", "written anew"])
async def test_moving_twice_after_other_ids_doubles_nothing(place, copy):
    """There, the ids change, back all the same, there and back once more:
    each message stands there once."""
    chat = await place.add(older(load("story")))
    await place.read_all()
    before = Counter(await shown(chat.id))
    await handover.hand_over(chat.id)
    path = chat.paths["today"]
    path.unlink() if copy == "lost" else _anew(path)
    await handover.take_back(chat.id, all_the_same=True)
    await place.read_all()
    await handover.hand_over(chat.id, all_the_same=True)
    counts = await handover.take_back(chat.id)
    await place.read_all()
    now = Counter(await shown(chat.id))
    assert counts["again"] == 0 and counts["anew"] == 0
    assert all(now[t] <= max(before[t], 1) for t in now), now - before
    assert not before - now or copy == "lost", "only the agent's own file lacks what was before the journal"


async def test_a_cleared_chat_with_rows_from_before_the_journal_goes_back(place, capsys):
    """Cleared rows still stand in the chat, out of sight: their keys are
    taken, and nothing tries to write them a second time."""
    chat = await place.add(older(load("story")))
    await place.read_all()
    await handover.hand_over(chat.id)
    async with _db() as s:
        await chat_record.clear_chat(s, await s.get(Chat, chat.id))
        await s.commit()
    assert await handover._main("back", str(chat.id)) == 0, capsys.readouterr().out
    assert await shown(chat.id) == []
    async with _db() as s:
        await chat_record.unclear_chat(s, await s.get(Chat, chat.id), None)
        await s.commit()
    now = Counter(await shown(chat.id))
    assert now and all(n == 1 for n in now.values()), now


@pytest.mark.parametrize("half", ["first", "second"])
async def test_a_copy_written_anew_in_part_shows_each_message_once(place, half):
    """One id in common is taken as "the copy still has its ids": the half
    written anew must not stand there beside what the core says."""
    chat = await place.add(older(load("story")))
    await place.read_all()
    before = Counter(await shown(chat.id))
    await handover.hand_over(chat.id)
    path = chat.paths["today"]
    head, *lines = path.read_text().splitlines(True)
    cut = len(lines) // 2
    anew = lambda part: [x.replace("acp", "bcp").replace('"old', '"new') for x in part]  # noqa: E731
    lines = [*anew(lines[:cut]), *lines[cut:]] if half == "first" else [*lines[:cut], *anew(lines[cut:])]
    path.write_text("".join([head, *lines]))
    await handover.take_back(chat.id, all_the_same=True)
    now = Counter(await shown(chat.id))
    assert not before - now, "nothing goes"
    assert all(now[t] <= before[t] for t in now), f"nothing twice: {now - before}"


async def test_two_messages_that_say_the_same_are_two(place):
    """One from the time that only the database has, one from later."""
    sides = load("story")
    chat = await place.add(sides)
    await place.read_all()
    text = next(t for t in await shown(chat.id))
    async with _db() as s:
        sid = (await s.exec(select(ChatSession.id).where(ChatSession.chat_id == chat.id))).one()
        await chat_record.upsert_events(s, chat.id, sid, [("alone:text:0", {
            "kind": "message", "role": "user", "uuid": "alone", "text": text, "ts": "2026-12-20T20:04:14Z"})])
        await s.commit()
    await handover.hand_over(chat.id)
    assert Counter(await shown(chat.id))[text] == 2
    await handover.take_back(chat.id)
    assert Counter(await shown(chat.id))[text] == 2


async def test_two_that_say_the_same_at_the_same_time_and_one_is_lost(place):
    """Today's copy has lost the second "yes": the first does not stand for it."""
    sides, texts = load("story"), []
    for side in ("today", "own"):
        said = [b for x in sides[side] if x.get("type") == "message" and x["message"]["role"] == "assistant"
                for b in x["message"]["content"] if b.get("type") == "text" and b.get("text")]
        texts.append([b["text"] for b in said[:2]])
        for b in said[:2]:
            b["text"] = "yes"
    raw = json.dumps(sides["journal"], ensure_ascii=False)
    for t in {t for ts in texts for t in ts}:
        raw = raw.replace(json.dumps(t, ensure_ascii=False)[1:-1], "yes")
    sides["journal"] = json.loads(raw)
    chat = await place.add(sides)
    await place.read_all()
    assert Counter(await shown(chat.id))["yes"] == 2
    await handover.hand_over(chat.id, all_the_same=True)
    path = chat.paths["today"]
    lines = path.read_text().splitlines(True)
    last = max(i for i, x in enumerate(lines) if '"yes"' in x)
    path.write_text("".join(lines[:last] + lines[last + 1:]))
    await handover.take_back(chat.id, all_the_same=True)
    assert Counter(await shown(chat.id))["yes"] == 1, "the copy as it is: the other one is set aside"
    await handover.restore(await _newest_back(chat.id))
    assert Counter(await shown(chat.id))["yes"] == 2


async def test_a_restarted_chat_with_a_hole_in_its_copy_finds_a_way_back(place, capsys):
    """Its note "The chat restarted" is an error for the core and a message
    of the program for today's chat: the way back refused for ever."""
    chat = await moved_case(place, "restart-1")
    before = Counter(await shown(chat.id))
    await handover.hand_over(chat.id)
    path = chat.paths["today"]
    lines = path.read_text().splitlines(True)
    lost = next(i for i, x in enumerate(lines) if "The chat restarted" in x)
    path.write_text("".join(lines[:lost] + lines[lost + 1:]))
    await _refused(chat.id, "old_copy_incomplete", handover.take_back)
    assert await handover._main("back", str(chat.id), all_the_same=True) == 0
    assert before - Counter(await shown(chat.id)) == Counter(["The chat restarted while a reply was running — nothing was resent automatically."])
    async with _db() as s:
        there = (await s.exec(select(ChatMove.id).where(ChatMove.chat_id == chat.id, ChatMove.direction == "there"))).one()
    await handover.restore(there)
    assert Counter(await shown(chat.id)) == before, "MC had kept today's own line of it"


async def test_other_ids_and_another_time_are_taken_as_they_are(place):
    chat = await place.add(older(load("story")))
    await place.read_all()
    before = Counter(await shown(chat.id))
    await handover.hand_over(chat.id)
    path = chat.paths["today"]
    path.write_text(path.read_text().replace("acp", "bcp").replace('"old', '"new').replace("T20:", "T21:"))
    await _refused(chat.id, "copy_ids_changed", handover.take_back)
    await handover.take_back(chat.id, all_the_same=True)
    assert Counter(await shown(chat.id)) == before


async def test_another_time_with_the_same_ids_changes_nothing(place):
    chat = await place.add(older(load("story")))
    await place.read_all()
    before = Counter(await shown(chat.id))
    await handover.hand_over(chat.id)
    path = chat.paths["today"]
    path.write_text(path.read_text().replace("T20:", "T21:"))
    assert (await handover.take_back(chat.id))["anew"] == 0
    assert Counter(await shown(chat.id)) == before


async def test_it_says_that_only_the_agents_own_file_is_there(place, capsys):
    chat = await moved_case(place, "story")
    await handover.hand_over(chat.id)
    chat.paths["today"].unlink()
    capsys.readouterr()
    assert await handover._main("back", str(chat.id)) == 1
    out = capsys.readouterr().out
    assert "the agent's own file" in out and "--all-the-same" in out
    assert await handover._main("back", str(chat.id), all_the_same=True) == 0
    assert "today's copy as it is" in capsys.readouterr().out
    assert not [t for t in await shown(chat.id) if "<system-notice>" in t]


async def test_one_word_of_the_core_stands_for_one_row_only(place):
    """Two rows say the same, today's copy has one of them, the core says it
    once: the other one is in the database alone."""
    chat = await moved_case(place)
    text = next(t for t in await shown(chat.id))
    async with _db() as s:
        sid = (await s.exec(select(ChatSession.id).where(ChatSession.chat_id == chat.id))).one()
        role = next(e["event"]["role"] for e in await entries(chat.id) if e["event"].get("text") == text)
        await chat_record.upsert_events(s, chat.id, sid, [("alone:text:0", {
            "kind": "message", "role": role, "uuid": "alone", "text": text, "ts": "2026-12-22T20:04:14Z"})])
        await s.commit()
    counts = await handover.hand_over(chat.id)
    assert counts["only_here"] == 1 and Counter(await shown(chat.id))[text] == 2


async def test_one_failed_look_in_the_first_round_is_not_held_against_it(place, monkeypatch):
    chat = await moved_case(place, "story")
    rest(chat)
    real, looks = chat_compare._one, []

    async def flaky(*a, **kw):
        looks.append(1)
        if len(looks) == 1:
            raise OSError("busy")
        return await real(*a, **kw)

    monkeypatch.setattr(chat_compare, "_one", flaky)
    assert (await handover.hand_over(chat.id))["after"] > 0 and len(looks) == 2


@pytest.mark.parametrize("first", ["today's import", "the core"])
async def test_a_session_after_the_move_stays_with_todays_writers_while_its_beginning_is_not_known(place, monkeypatch, first):
    """Also when the core is there first: it would have nothing of the part
    before the journal, and today's import would not write it any more."""
    chat = await moved_case(place, "story")
    await handover.hand_over(chat.id)
    real = chat_journals._cut

    async def unknown(*_a):
        raise CutUnknown("nobody knows")

    monkeypatch.setattr(chat_journals, "_cut", unknown)
    new = await place.add(older(second()), chat.id)
    for step in (("import", "core") if first == "today's import" else ("core", "import")):
        if step == "import":
            async with _db() as s:
                await import_all(s)
            continue
        for source in await chat_journals.sources():
            if source.native_session_id == new.native:
                with pytest.raises(ingest.NotNow):
                    await ingest.ingest(source)
    assert "before the journal 0" in await shown(chat.id)
    monkeypatch.setattr(chat_journals, "_cut", real)
    await place.read_all()
    texts = await shown(chat.id)
    assert "before the journal 0" in texts and len(texts) == len(set(texts)), "and later it is the core's, without a loss"


async def test_words_the_copy_does_not_have_yet_are_waited_for(place):
    """A session after the move: today's live writer was quicker than its
    own copy, and the core has read nothing of the session."""
    chat = await moved_case(place, "story")
    await handover.hand_over(chat.id)
    new = await place.add(second(), chat.id)
    async with _db() as s:
        await import_all(s)
        sid = (await s.exec(select(ChatSession.id).where(ChatSession.native_session_id == new.native))).one()
        await chat_record.upsert_events(s, chat.id, sid, [("quick:text:0", {
            "kind": "message", "role": "assistant", "uuid": "quick", "text": "not in the copy yet", "ts": "2026-12-22T21:04:14Z"})])
        await s.commit()
    source = next(x for x in await chat_journals.sources() if x.native_session_id == new.native)
    with pytest.raises(ingest.NotNow):
        await ingest.ingest(source)
    assert "not in the copy yet" in await shown(chat.id)


# ── Back: today's copy has holes ─────────────────────────────────────────


@pytest.mark.parametrize("damage", ["half", "only its header", "empty", "one bad line"])
async def test_a_copy_with_holes_stops_the_way_back_and_names_them(place, damage):
    chat = await moved_case(place, "story")
    await handover.hand_over(chat.id)
    there = await shown(chat.id)
    lines = chat.paths["today"].read_text().splitlines(True)
    chat.paths["today"].write_text({
        "half": "".join(lines[: len(lines) // 2]), "only its header": lines[0], "empty": "",
        "one bad line": "".join(lines[:3]) + "{broken\n" + "".join(lines[4:])}[damage])
    why = await _refused(chat.id, "old_copy_incomplete", handover.take_back)
    assert why and all(chat.native in w for w in why) and await shown(chat.id) == there

    counts = await handover.take_back(chat.id, all_the_same=True)
    assert counts["missing"] == len(why) and len(await shown(chat.id)) < len(there)
    async with _db() as s:
        (move,) = (await s.exec(select(ChatMove).where(ChatMove.direction == "back"))).all()
    assert await handover.restore(move.id) > 0
    assert Counter(await shown(chat.id)) == Counter(there), "all of it is shown again, and nothing twice"


async def test_what_the_agent_still_writes_is_not_missing(place):
    first, whole = halves(load("story"), 28)
    chat = await place.add(first)
    await place.read_all()
    await handover.hand_over(chat.id)
    begun = next(i for i, x in enumerate(whole["journal"]) if x["n"] > 28 and x["type"] == "turn_started")
    whole["journal"] = whole["journal"][: begun + 3]
    whole["today"] = first["today"]
    lay(place.root, whole)
    await place.read_all()
    assert (await handover.take_back(chat.id))["missing"] == 0


async def test_a_chat_that_is_deleted_while_its_copy_is_read_does_not_come_back(place, monkeypatch):
    chat = await moved_case(place)
    await handover.hand_over(chat.id)
    real = chat_journals.old_copies

    async def and_then_it_is_deleted(agent):
        found = await real(agent)
        async with _db() as s:
            await chat_record.delete_chat(s, await s.get(Chat, chat.id))
            await s.commit()
        return found

    monkeypatch.setattr(chat_journals, "old_copies", and_then_it_is_deleted)
    await handover.take_back(chat.id)
    async with _db() as s:
        row = await s.get(Chat, chat.id)
        assert row.deleted_at is not None and row.core_since is None, "back, and still deleted"


async def test_answers_the_agent_began_by_itself_are_counted(place):
    chat = await moved_case(place, "wake")
    await handover.hand_over(chat.id)
    there = await shown(chat.id)
    counts = await handover.take_back(chat.id)
    left = set(there) - set(await shown(chat.id))
    assert len(left) == 1 and counts["by_itself"] >= 1 and counts["missing"] == 0
    assert any("went on by itself" in line for line in handover._told(counts))
    assert left <= {r.payload.get("text") for r in await aside(chat.id)}


# ── Nothing is deleted ───────────────────────────────────────────────────


async def test_every_row_that_goes_out_of_sight_is_kept_and_the_numbers_add_up(place):
    chat = await place.add(older(load("tools")))
    await place.read_all()

    async def rows() -> dict:
        async with _db() as s:
            return {r.id: (r.source_key, r.payload) for r in (await s.exec(select(ChatEvent).where(ChatEvent.chat_id == chat.id))).all()}

    old = await rows()
    there = await handover.hand_over(chat.id)
    new = await rows()
    kept = {r.id: (r.source_key, r.payload) for r in await aside(chat.id)}
    assert old.keys() - new.keys() == kept.keys() and all(old[k] == v for k, v in kept.items())
    assert (there["before"], there["after"], there["set_aside"]) == (len(old), len(new), len(kept))
    assert there["after"] == there["before"] - there["set_aside"] + there["taken_over"]
    back = await handover.take_back(chat.id)
    assert back["after"] == len(old) and back["set_aside"] == there["taken_over"], "what stood before the journal just stays"
    assert len(await aside(chat.id)) == there["set_aside"] + back["set_aside"]
    told = await handover.moves(chat.id)
    assert [(m["direction"], m["still_set_aside"]) for m in told] == [("back", back["set_aside"]), ("there", there["set_aside"])]


@pytest.mark.parametrize("way", ["there", "back"])
async def test_numbers_that_do_not_add_up_undo_it(place, monkeypatch, way):
    chat = await moved_case(place)
    if way == "back":
        await handover.hand_over(chat.id)
    real = handover._add_up

    async def one_too_few(db, move, *, taken_over, **kw):
        return await real(db, move, taken_over=taken_over + 1, **kw)

    monkeypatch.setattr(handover, "_add_up", one_too_few)
    await _refused(chat.id, "numbers_do_not_add_up", handover.take_back if way == "back" else None)


async def test_what_mc_wrote_into_a_session_stays_shown_on_the_way_back(place):
    """Today's copy never has MC's own row, so nothing would bring it back."""
    chat = await moved_case(place)
    await handover.hand_over(chat.id)
    key = f"{chat_record.MC_KEY_SWITCH}one"
    async with _db() as s:
        session = (await s.exec(select(ChatSession).where(ChatSession.chat_id == chat.id))).first()
        s.add(ChatEvent(chat_id=chat.id, session_id=session.id, seq=10 ** 6, rev=10 ** 6, source_key=key,
                        kind="switch", payload={"kind": "switch"}, ts=utcnow()))
        await s.commit()
    await handover.take_back(chat.id)
    async with _db() as s:
        assert (await s.exec(select(ChatEvent).where(ChatEvent.source_key == key))).one()
    assert key not in {r.source_key for r in await aside(chat.id)}


async def test_restore_shows_only_what_is_missing_unless_asked_for_all(place):
    chat = await moved_case(place)
    await handover.hand_over(chat.id)
    before = await picture(chat.id)
    async with _db() as s:
        (move,) = (await s.exec(select(ChatMove))).all()
    kept = len(await aside(chat.id))
    assert await handover.restore(move.id) == 0 and await picture(chat.id) == before
    assert await handover.restore(move.id, everything=True) == kept and await aside(chat.id) == []
    with pytest.raises(handover.CannotMove, match="move_unknown"):
        await handover.restore(chat.id)


async def test_what_a_person_deletes_is_gone_there_too(place):
    chat, other = await moved_case(place), await moved_case(place, "story")
    for one in (chat, other):
        await handover.hand_over(one.id)
    async with _db() as s:
        row = await s.get(Chat, chat.id)
        await chat_record.delete_chat(s, row)
        await s.flush()
        await chat_record.purge_chat(s, row)
        await s.commit()
    assert await aside(chat.id) == [] and await aside(other.id) != []
    async with _db() as s:
        assert [m.chat_id for m in (await s.exec(select(ChatMove))).all()] == [other.id]


async def test_a_cleared_history_is_gone_there_too(place):
    chat = await moved_case(place, "story")
    await handover.hand_over(chat.id)
    times = sorted(r.ts for r in await aside(chat.id) if r.ts)
    point = times[len(times) // 2]
    async with _db() as s:
        (await s.get(Chat, chat.id)).cleared_at = point
        await s.commit()
        await chat_record.purge_cleared(s, now=point + timedelta(days=chat_record.PURGE_AFTER_DAYS + 1))
    left = await aside(chat.id)
    assert left and all(r.ts > point for r in left)


async def test_it_goes_after_a_month_and_not_before(place):
    chat = await moved_case(place)
    await handover.hand_over(chat.id)
    async with _db() as s:
        assert await chat_record.forget_set_aside(s, before=utcnow() - chat_record.SET_ASIDE_KEPT) == 0
        (await s.exec(select(ChatMove))).one().at = utcnow() - timedelta(days=30, minutes=1)
        await s.commit()
        assert await chat_record.forget_set_aside(s, before=utcnow() - chat_record.SET_ASIDE_KEPT) == 0
        assert (await s.exec(select(ChatMove))).one(), "the move stays while the chat is moved: it says what the copy was"
    assert await aside() == [] and (await picture(chat.id))["core"], "the chat itself is not touched"


async def _without_hashes(chat_id) -> int:
    """Rows set aside that have no hash, as an older row can have none."""
    async with _db() as s:
        rows = (await s.exec(select(ChatSetAside).where(ChatSetAside.chat_id == chat_id))).all()
        for row in rows:
            row.payload_hash = None
        await s.commit()
        return len(rows)


async def test_a_row_without_a_hash_comes_back_with_restore(place):
    chat = await moved_case(place)
    await handover.hand_over(chat.id)
    n = await _without_hashes(chat.id)
    assert n and await handover.restore((await last(chat.id, "there")).id, everything=True) == n


async def test_a_row_without_a_hash_loses_its_words_after_the_month_too(place):
    chat = await moved_case(place)
    await handover.hand_over(chat.id)
    await handover.take_back(chat.id, all_the_same=True)
    assert await _without_hashes(chat.id)
    async with _db() as s:
        # MC still has the words of each message: its bare key stays.
        for row in (await s.exec(select(ChatSetAside).where(ChatSetAside.chat_id == chat.id))).all():
            if row.source_key.startswith("msg:"):
                s.add(ChatSentMessage(chat_id=chat.id, message_id=row.source_key[4:], text="x", origin="operator",
                                      state="ended", accepted_at=utcnow(), asked_at=utcnow()))
        await s.commit()
    assert [r for r in await aside(chat.id) if r.source_key.startswith("msg:")]
    async with _db() as s:
        for move in (await s.exec(select(ChatMove))).all():
            move.at = utcnow() - timedelta(days=31)
        await s.commit()
        await chat_record.forget_set_aside(s, before=utcnow() - chat_record.SET_ASIDE_KEPT)
    assert [r.payload for r in await aside(chat.id) if r.payload] == []


# ── Who writes ───────────────────────────────────────────────────────────


async def test_back_looks_at_who_writes_and_not_only_at_the_chats_note(place):
    chat = await moved_case(place)
    await handover.hand_over(chat.id)
    async with _db() as s:
        (await s.get(Chat, chat.id)).core_since = None
        await s.commit()
    assert await handover._main("back", "all") == 0
    assert [w for _, w, *_ in (await picture(chat.id))["sessions"]] == [""]


async def test_a_new_chat_of_an_agent_whose_main_chat_has_moved_stays_with_today(place):
    """The worker read its journal before MC had pinned it, so it looked like
    one of the main chat."""
    async with _db() as s:
        own = Chat(title="own", legacy_agent_id=place.agent.id, agent_default=True, harness="omp", core_since=utcnow())
        new = Chat(title="new", legacy_agent_id=place.agent.id, harness="omp")
        s.add_all([own, new])
        await s.commit()
        own_id, new_id = own.id, new.id
    native, _ = lay(place.root, load("tools"))
    await words_kept()
    await place.read_all()
    assert await shown(own_id)
    async with _db() as s:
        await chat_record.pin_native_session(s, await s.get(Chat, new_id), native)
        await s.commit()
    async with _db() as s:
        assert (await s.get(Chat, new_id)).core_since is None and (await s.get(Chat, own_id)).core_since is not None
        (row,) = (await s.exec(select(ChatSession).where(ChatSession.native_session_id == native))).all()
        assert (row.chat_id, row.writer) == (new_id, None)
    texts = await shown(new_id)
    assert texts and await shown(own_id) == [], "today's writers have it at once"
    await place.read_all()
    assert await shown(new_id) == texts and await shown(new_id, shadow.shadow_session)


async def test_an_answered_message_does_not_run_again_after_the_way_back(place, monkeypatch):
    """With the core off nobody fills the shadow: what was answered while the
    chat was moved is known from what the way back set aside."""
    first, whole = halves(load("story"), 28)
    chat = await place.add(first)
    await place.read_all()
    await handover.hand_over(chat.id)
    lay(place.root, whole)
    await place.read_all()
    later = [x["id"] for x in whole["journal"] if x["n"] > 28 and x["type"] == "message" and x["status"] == "accepted"]
    async with _db() as s:
        for mid in later:
            s.add(ChatSentMessage(chat_id=chat.id, message_id=mid, text="x", origin="operator", state="queued",
                                  accepted_at=utcnow() - timedelta(minutes=9), asked_at=utcnow() - timedelta(minutes=9)))
        await s.commit()
    monkeypatch.setattr(settings, "chat_core_mode", "off")
    await handover.take_back(chat.id)
    async with _db() as s:
        assert later and await chat_messages._waiting_rows(s, chat.id, "queued") == []
        row = await chat_messages.find(s, chat.id, later[0])
        assert await chat_messages._has_begun(s, row)
        assert await home.paused_chats(s) == []


async def test_the_command_shows_and_brings_back(place, capsys):
    chat = await moved_case(place, "wake")
    assert await handover._main("there", str(chat.id)) == 0
    said = capsys.readouterr().out
    assert "before " in said and "set aside " in said
    assert await handover._main("back", str(chat.id)) == 0
    assert "today's chat never shows that" in capsys.readouterr().out
    assert await handover._main("aside", "all") == 0
    lines = capsys.readouterr().out.splitlines()
    assert len(lines) == 2 and "direction back" in lines[0]
    move = lines[0].split(" · ")[0].removeprefix("move ")
    assert await handover._main("restore", move) == 0 and "1 of 1 done." in capsys.readouterr().out
    assert await handover._main("restore", str(chat.id)) == 1


async def test_no_older_version_while_a_chat_is_moved(place):
    """``alembic downgrade`` would leave a chat that nobody writes."""
    from tests.test_chat_record_migration_0229 import _load

    migration = _load("0245_chat_moves")
    chat = await moved_case(place)

    async def refused() -> str | None:
        async with _db() as s:
            con = await s.connection()
            return await con.run_sync(lambda c: migration.why_not(c))

    assert await refused() is None
    await handover.hand_over(chat.id)
    assert "1 chats belong to the chat core" in await refused()
    async with _db() as s:  # also when only a session says so
        await s.execute(text("UPDATE chats SET core_since = NULL"))
        await s.commit()
    assert "1 chats belong to the chat core" in await refused()
    await handover.take_back(chat.id)
    assert "set aside" in await refused()
    async with _db() as s:
        await s.execute(text("DELETE FROM chat_set_aside"))
        await s.commit()
    assert await refused() is None


# ── A healthy chat always gets through ───────────────────────────────────


async def last(chat_id, direction) -> ChatMove:
    async with _db() as s:
        return (await s.exec(select(ChatMove).where(ChatMove.chat_id == chat_id, ChatMove.direction == direction).order_by(ChatMove.at.desc()))).first()


def begun_later(case="story", before="tools"):
    """``case``, and all of ``before`` stood in the session when its journal
    began: words, a thought, steps, a task list."""
    sides, old = load(case), load(before)["today"][1:]
    old = [json.loads(json.dumps(x).replace("2026-12-22T20", "2026-12-22T19").replace("m-1", "m-old").replace("acp", "axp")) for x in old]
    head = sides["today"][0]
    sides["today"] = [head, *old, *sides["today"][1:]]
    sides["journal"][0]["copy"]["bytes"] = len("".join(json.dumps(x, ensure_ascii=False) + "\n" for x in [head, *old]).encode())
    return sides


@pytest.mark.parametrize("before", ["tools", "stop", "compact"])
async def test_steps_from_before_the_journal_do_not_hold_it(place, before):
    """Today's rows call their step otherwise. Nearly every real chat has some."""
    chat = await place.add(begun_later(before=before))
    await place.read_all()
    old = await picture(chat.id)
    await handover.hand_over(chat.id)
    counts = await handover.take_back(chat.id)
    assert counts["missing"] == 0 and (await picture(chat.id))["rows"] == old["rows"]


async def test_a_task_list_that_only_the_database_has_is_counted_named_and_comes_back(place, capsys):
    """Today's live writer stores each, the import only the newest."""
    chat = await moved_case(place)
    async with _db() as s:
        sid = (await s.exec(select(ChatSession.id).where(ChatSession.chat_id == chat.id))).one()
        await chat_record.upsert_events(s, chat.id, sid, [("earlier:todo:0", {
            "kind": "todo", "uuid": "earlier", "items": [{"content": "wash", "status": "pending"}, {"content": "dry"}],
            "ts": "2026-12-22T20:04:14Z"}), ("reply:elicitation_result:0", {
            "kind": "elicitation_result", "uuid": "reply", "elicitationId": "q", "status": "accepted", "content": {"a": "blue"},
            "ts": "2026-12-22T20:04:15Z"})])
        await s.commit()
        assert await handover._older_lists(s, sid, Cut(all=frozenset({"earlier:todo:0", "reply:elicitation_result:0"}))) == [], "one that the copy has is no loss"
    before = await picture(chat.id)
    for _ in range(2):
        assert await handover._main("there", str(chat.id)) == 0
        out = capsys.readouterr().out
        assert "earlier task list: wash, dry" in out and "answer to a question: {\"a\": \"blue\"}" in out and "2 earlier task lists and answers" in out
        assert "earlier:todo:0" in {r.source_key for r in await aside(chat.id)}
        assert (await handover.take_back(chat.id))["again"] == 2
        assert (await picture(chat.id))["rows"] == before["rows"]


async def test_what_only_the_database_had_comes_back_on_the_way_back_without_a_hash_too(place):
    """``_planned``: rows a move set aside that today's copy does not have
    come back by their key, also when they have no hash."""
    chat = await moved_case(place)
    async with _db() as s:
        sid = (await s.exec(select(ChatSession.id).where(ChatSession.chat_id == chat.id))).one()
        await chat_record.upsert_events(s, chat.id, sid, [("earlier:todo:0", {
            "kind": "todo", "uuid": "earlier", "items": [{"content": "wash"}], "ts": "2026-12-22T20:04:14Z"}),
            ("reply:elicitation_result:0", {"kind": "elicitation_result", "uuid": "reply", "elicitationId": "q",
                                            "status": "accepted", "content": {"a": "blue"}, "ts": "2026-12-22T20:04:15Z"})])
        await s.commit()
    await handover.hand_over(chat.id)
    assert await _without_hashes(chat.id)
    assert (await handover.take_back(chat.id))["again"] == 2
    assert {"earlier:todo:0", "reply:elicitation_result:0"} <= {r["key"] for r in await entries(chat.id)}


def _without_answers(sides):
    """The core has missed the first answers."""
    lost = [x["key"] for x in sides["journal"] if x["type"] == "entry" and x["kind"] == "message" and x["data"].get("role") == "assistant"][:2]
    sides["journal"] = [x for x in sides["journal"] if x.get("key") not in lost]
    for n, line in enumerate(sides["journal"], 1):
        line["n"] = n
    return sides


async def test_equal_ones_are_counted():
    from app.services.chat_core.compare import ONLY_TODAY, Difference, told_before

    lost = [Difference("agent", ONLY_TODAY, None, "yes")] * 2 + [Difference("agent", ONLY_TODAY, None, "no")]
    assert told_before(lost) == ["goes out of sight: an answer: yes (2 times)", "goes out of sight: an answer: no"]


async def test_it_says_before_what_goes_out_of_sight(place, capsys, monkeypatch):
    chat = await place.add(_without_answers(load("story")))
    await place.read_all()
    before = await shown(chat.id)
    why = await _refused(chat.id, "compare_not_clean")
    named = [w.split("goes out of sight: an answer: ")[1].rstrip("…") for w in why if "goes out of sight" in w]
    assert len(named) == 2
    real, seen = handover._move, []

    async def move(*a, **kw):
        seen.append(capsys.readouterr().out)
        return await real(*a, **kw)

    monkeypatch.setattr(handover, "_move", move)
    await handover._main("there", str(chat.id), all_the_same=True)
    assert all(n in seen[0] for n in named), "also to whoever gives the order at once, and before it is done"
    gone = Counter(before) - Counter(await shown(chat.id))
    assert len(gone) == 2 and all(any(" ".join(text.split()).startswith(n) for n in named) for text in gone)


@pytest.mark.parametrize("which", ["the older one", "the current one"])
async def test_one_refusal_names_all_that_the_order_would_wave_through(place, capsys, which):
    """An unknown session was named, and the differences of another one
    went along unsaid."""
    before, now = older(second()), load("story")  # the story went on later
    if which == "the older one":
        chat = unknown = await place.add(before)
        await place.add(_without_answers(now), chat.id)
    else:
        chat = await place.add(_without_answers(before))
        unknown = await place.add(now, chat.id)
    await place.read_all()
    unknown.paths["journal"].unlink()
    rest(unknown)
    assert await handover._main("there", str(chat.id)) == 1
    out = capsys.readouterr().out
    assert unknown.native in out and out.count("goes out of sight: an answer") >= 1
    assert ("session_not_known" if which == "the older one" else "current_session_not_known") in out
    assert "The two records differ" in out


@pytest.mark.parametrize("everything", [False, True])
async def test_after_a_restore_it_can_move_again(place, everything):
    chat = await moved_case(place, "wake")
    await handover.hand_over(chat.id)
    there = await picture(chat.id)
    await handover.take_back(chat.id)
    assert await handover.restore((await last(chat.id, "back")).id, everything=everything) > 0
    await place.read_all()
    await handover.hand_over(chat.id)
    assert await picture(chat.id) == there, "what was restored is set aside again, and nothing stands there twice"
    await handover.restore((await last(chat.id, "there")).id, everything=everything)
    back = await handover.take_back(chat.id)
    texts = await shown(chat.id)
    assert back["missing"] == 0 and len(texts) == len(set(texts))


async def _older_session_without_a_journal(place):
    chat = await place.add(older(load("tools")))
    await place.add(load("story"), chat.id)
    await place.read_all()
    chat.paths["journal"].unlink()
    rest(chat)
    return chat


async def test_an_older_session_that_nobody_knows_can_stay_behind(place):
    chat = await _older_session_without_a_journal(place)
    before = await shown(chat.id)
    await _refused(chat.id, "session_not_known")
    counts = await handover.hand_over(chat.id, all_the_same=True)
    assert counts["left_alone"] == 1 and set(before) <= set(await shown(chat.id))
    async with _db() as s:
        writers = {x.native_session_id: x.writer for x in (await s.exec(select(ChatSession).where(ChatSession.chat_id == chat.id))).all()}
    assert writers.pop(chat.native) is None and set(writers.values()) == {"core"}
    await handover.take_back(chat.id)
    assert Counter(await shown(chat.id)) == Counter(before)


async def test_the_session_the_chat_goes_on_with_is_never_left_behind(place):
    chat = await moved_case(place)
    chat.paths["journal"].unlink()
    rest(chat)
    before = await picture(chat.id)
    with pytest.raises(handover.CannotMove, match="current_session_not_known"):
        await handover.hand_over(chat.id, all_the_same=True)
    assert await picture(chat.id) == before


async def test_a_session_is_named_once(place):
    """Without a journal it is unknown, and that is not a difference too."""
    chat = await place.add(older(second()))
    await place.add(load("story"), chat.id)
    await place.read_all()
    chat.paths["journal"].unlink()  # and just now, so it is looked at
    (why,) = await _refused(chat.id, "session_not_known")
    assert chat.native in why


async def test_nor_when_the_ones_before_are_known(place):
    chat = await place.add(older(second()))
    now = await place.add(load("story"), chat.id)
    await place.read_all()
    now.paths["journal"].unlink()
    rest(now)
    (why,) = await _refused(chat.id, "current_session_not_known", all_the_same=True)
    assert now.native in why


async def test_a_moment_of_work_in_between_is_waited_for(place, monkeypatch):
    chat = await moved_case(place)
    real, asked = handover._move, []

    async def busy_once(*a, **kw):
        asked.append(1)
        if len(asked) == 1:
            raise handover.CannotMove("agent_busy")
        return await real(*a, **kw)

    monkeypatch.setattr(handover, "_move", busy_once)
    assert (await handover.hand_over(chat.id))["taken_over"] > 0 and len(asked) == 2


async def test_what_is_cleared_while_the_copy_is_read_stays_cleared(place, monkeypatch):
    chat = await moved_case(place)
    await handover.hand_over(chat.id)
    real = handover._read_copy

    async def and_then_it_is_cleared(*a, **kw):
        found = await real(*a, **kw)
        async with _db() as s:
            await chat_record.clear_chat(s, await s.get(Chat, chat.id))
            await s.commit()
        return found

    monkeypatch.setattr(handover, "_read_copy", and_then_it_is_cleared)
    with pytest.raises(handover.CannotMove, match="went_on"):
        await handover.take_back(chat.id)
    assert await shown(chat.id) == []


@pytest.mark.parametrize("copy", ["as it is", "lost", "half lost"])
async def test_what_was_cleared_after_the_move_does_not_come_back(place, copy):
    """What the move set aside is older than the clear: nobody misses it."""
    chat = await moved_case(place, "story")
    await handover.hand_over(chat.id)
    async with _db() as s:
        await chat_record.clear_chat(s, await s.get(Chat, chat.id))
        await s.commit()
    path = chat.paths["today"]
    if copy == "lost":
        path.unlink()
    if copy == "half lost":
        lines = path.read_text().splitlines(True)
        path.write_text("".join(lines[: len(lines) // 2]))
    back = await handover.take_back(chat.id, all_the_same=True)
    assert await shown(chat.id) == []
    assert back["again"] == 0, "nothing comes back that nobody can see"


async def test_the_same_words_from_before_the_journal_do_not_hide_a_hole(place):
    """"ok" stood in the session before, and the later "ok" is missing in
    today's copy."""
    sides = load("story")
    said = next(x for x in sides["today"] if x.get("type") == "message" and x["message"]["role"] == "assistant"
                and any(p.get("type") == "text" and p["text"] for p in x["message"]["content"]))
    old = json.loads(json.dumps(said)) | {"id": "old", "parentId": None, "timestamp": "2026-12-22T19:00:00.000Z"}
    head = sides["today"][0]
    sides["today"] = [head, old, *sides["today"][1:]]
    sides["journal"][0]["copy"]["bytes"] = len("".join(json.dumps(x, ensure_ascii=False) + "\n" for x in [head, old]).encode())
    chat = await place.add(sides)
    await place.read_all()
    await handover.hand_over(chat.id)
    lay(place.root, sides | {"today": [x for x in sides["today"] if x is not said]})
    why = await _refused(chat.id, "old_copy_incomplete", handover.take_back)
    assert len(why) == 1


async def test_a_chat_whose_records_differ_can_move_all_the_same(place):
    sides = load("tools")
    lost = next(x["key"] for x in sides["journal"] if x["type"] == "entry" and x["kind"] == "tool")
    sides["journal"] = [x for x in sides["journal"] if x.get("key") != lost]
    for n, line in enumerate(sides["journal"], 1):
        line["n"] = n
    chat = await place.add(sides)
    await place.read_all()
    await _refused(chat.id, "compare_not_clean")
    counts = await handover.hand_over(chat.id, all_the_same=True)
    assert counts["differ"] == 1 and counts["set_aside"] > 0
    assert await handover.restore((await last(chat.id, "there")).id) >= 1, "the step the core has not is shown again"


@pytest.mark.parametrize("gone", ["the copy", "the agent"])
async def test_a_chat_without_any_copy_keeps_what_it_shows(place, gone):
    chat = await moved_case(place, "story")
    await handover.hand_over(chat.id)
    there = await shown(chat.id)
    if gone == "the copy":
        chat.paths["today"].unlink()
        chat.paths["own"].unlink()
        with pytest.raises(handover.CannotMove, match="old_copy_incomplete"):
            await handover.take_back(chat.id)
    else:
        async with _db() as s:
            (await s.get(Chat, chat.id)).legacy_agent_id = None
            await s.commit()
    counts = await handover.take_back(chat.id, all_the_same=gone == "the copy")
    assert (counts["without_copy"], counts["set_aside"]) == (1, 0) and await shown(chat.id) == there
    assert not (await picture(chat.id))["core"]


async def test_a_deleted_chat_holds_no_older_version_back_and_can_go_back_too(place):
    from tests.test_chat_record_migration_0229 import _load

    migration = _load("0245_chat_moves")
    chats = [await moved_case(place, "story"), await moved_case(place)]
    for chat in chats:
        await handover.hand_over(chat.id)

    async def why() -> str | None:
        async with _db() as s:
            return await (await s.connection()).run_sync(lambda c: migration.why_not(c, drop_set_aside=True))

    async with _db() as s:
        for chat in chats:
            await chat_record.delete_chat(s, await s.get(Chat, chat.id))
        await s.commit()
    assert await why() is None and set(await handover._moved()) == {c.id for c in chats}
    await handover.take_back(chats[0].id)
    async with _db() as s:
        await chat_record.purge_chat(s, await s.get(Chat, chats[1].id))
        await s.commit()
    assert await handover._moved() == [] and await why() is None
    await place.read_all()
    async with _db() as s:
        await import_all(s)
        assert (await s.exec(select(ChatEvent).where(ChatEvent.chat_id == chats[1].id))).all() == [], "and nothing comes back"


# ── The numbers, and what is said ────────────────────────────────────────


@pytest.mark.parametrize("way, step", [("back", "put_back"), ("back", "lay_ready"), ("there", "copy_entries")])
async def test_half_of_the_rows_is_noticed(place, monkeypatch, way, step):
    chat = await moved_case(place, "story")
    if way == "back":
        await handover.hand_over(chat.id)
    before, real = await picture(chat.id), getattr(write, step)

    async def half(db, *a, **kw):
        if step == "lay_ready":
            return await real(db, *a[:-1], a[-1][: len(a[-1]) // 2], **kw)
        done = await real(db, *a, **kw)
        ids = (await db.execute(select(ChatEvent.id).where(ChatEvent.chat_id == chat.id).order_by(ChatEvent.seq.desc()).limit(3))).scalars().all()
        await db.execute(text("DELETE FROM chat_events WHERE id = ANY(:ids)"), {"ids": ids})
        return done

    with monkeypatch.context() as m:
        m.setattr(write, step, half)
        with pytest.raises(handover.CannotMove, match="numbers_do_not_add_up") as no:
            await (handover.take_back if way == "back" else handover.hand_over)(chat.id)
    assert "should have come" in no.value.why[0] and await picture(chat.id) == before


async def test_what_an_unfinished_turn_said_is_named(place, capsys):
    """The core was off, so nobody heard that the turn had ended; today's copy
    has lost it."""
    first, whole = halves(load("story"), 28)
    chat = await place.add(first)
    await place.read_all()
    await handover.hand_over(chat.id)
    end = next(i for i, x in enumerate(whole["journal"]) if x["n"] > 28 and x["type"] == "turn_ended")
    lay(place.root, {**whole, "journal": whole["journal"][:end], "today": first["today"]})
    await place.read_all()
    before = await shown(chat.id)
    capsys.readouterr()
    assert await handover._main("back", str(chat.id)) == 0
    out = " ".join(capsys.readouterr().out.split())
    (move,) = [m for m in await handover.moves(chat.id) if m["direction"] == "back"]
    left = set(before) - set(await shown(chat.id))
    assert left and move["unfinished"] >= len(left) and move["missing"] == 0
    assert "a turn that is not over" in out
    assert all(" ".join(text.split())[:60] in out for text in left), "each one by its words, not only a number"


async def test_a_chat_that_moves_often_keeps_one_copy(place):
    chat = await place.add(older(load("story")))
    await place.read_all()
    kept = []
    for _ in range(3):
        await handover.hand_over(chat.id)
        await handover.take_back(chat.id)
        kept.append(Counter(r.source_key for r in await aside(chat.id)))
    assert kept[0] == kept[1] == kept[2] and set(kept[2].values()) == {1}


async def test_an_answered_message_does_not_wait_again_a_month_later(place, monkeypatch):
    chat = await moved_case(place)
    await handover.hand_over(chat.id)
    async with _db() as s:
        s.add(ChatSentMessage(chat_id=chat.id, message_id="m-1", text="x", origin="operator", state="queued", accepted_at=utcnow(), asked_at=utcnow()))
        await s.commit()
    monkeypatch.setattr(settings, "chat_core_mode", "off")
    await handover.take_back(chat.id)
    async with _db() as s:
        await s.execute(text("TRUNCATE chat_shadow.chats CASCADE"))
        await s.commit()
    async with _db() as s:
        await chat_record.forget_set_aside(s, before=utcnow() + timedelta(days=1))
        assert await chat_messages._waiting_rows(s, chat.id, "queued") == []
    (row,) = await aside(chat.id)
    assert row.source_key == "msg:m-1" and row.payload == {} and row.search_text is None, "the key, and no word"
    assert await handover.restore(row.move_id, everything=True) == 0
    async with _db() as s:
        await chat_record.forget_set_aside(s, before=utcnow() + timedelta(days=1))
    assert len(await aside(chat.id)) == 1


async def test_every_refusal_names_a_way_out():
    import inspect
    import re

    said = set(re.findall(r'CannotMove\(\s*"(\w+)"', inspect.getsource(handover)))
    assert said == set(handover.WAY_OUT) and len(said) > 8
    assert all(len(way) > 20 for way in handover.WAY_OUT.values())


async def test_the_command_says_that_it_works_and_what_helps(place, capsys, monkeypatch):
    chat = await _older_session_without_a_journal(place)
    monkeypatch.setattr(handover, "SIGN_S", 0.05)
    assert await handover._main("there", str(chat.id)) == 1
    out = capsys.readouterr().out
    assert "compares the two records" in out and "still at it" in out
    assert "What helps: Run the command again with --all-the-same." in out
    assert await handover._main("there", str(chat.id), True) == 0
    assert "older sessions stay as they are" in capsys.readouterr().out


async def test_a_moved_chat_is_compared_at_night_and_goes_back(place):
    """The nightly comparison reads a moved chat like any other: clean, and
    the way back is not held by it."""
    from app.services import chat_compare_nights as nights

    chat = await moved_case(place, "story")
    await handover.hand_over(chat.id)
    said = await nights.run_if_due()
    assert said["finished"] and not said.get("verdicts", {}).get(chat_compare.NOT_EXPLAINED), said
    assert (await handover.take_back(chat.id))["missing"] == 0
    async with _db() as s:
        assert (await s.get(Chat, chat.id)).core_since is None


@pytest.mark.parametrize("copy_then", ["with it", "without it yet"])
async def test_what_comes_between_the_reading_and_the_lock_is_shown_after_the_way_back(place, monkeypatch, copy_then):
    """The core ingests a new turn after today's copy was read and before the
    chat is locked. Its rows are set aside with the core's; today's copy has
    it, or will have it, from where the reading ended."""
    first, whole = halves(load("story"), 28)
    chat = await place.add(first)
    await place.read_all()
    await handover.hand_over(chat.id)
    real = handover._read_copy

    async def and_then_a_turn(*a, **kw):
        found = await real(*a, **kw)
        if not wanted:  # once
            lay(place.root, {**whole, "today": whole["today"] if copy_then == "with it" else first["today"]})
            await place.read_all()
            wanted.update(await shown(chat.id))
        return found

    wanted: Counter = Counter()
    monkeypatch.setattr(handover, "_read_copy", and_then_a_turn)
    await handover.take_back(chat.id)
    monkeypatch.setattr(handover, "_read_copy", real)
    lay(place.root, whole)
    await place.read_all()
    now = Counter(await shown(chat.id))
    # The agent's helpers report only in its own file and the journal: not
    # today's, whatever the way back.
    today = json.dumps(whole["today"])
    wanted = Counter({t: n for t, n in wanted.items() if json.dumps(t.strip())[1:-1] in today})
    assert now - wanted == Counter() and wanted - now == Counter(), f"twice: {now - wanted}, gone: {wanted - now}"


async def test_a_restore_while_the_way_back_lays_ready_is_went_on(place, monkeypatch):
    """Somebody restores what the move there set aside, after the way back
    has planned and before it locks: refused as ``went_on``, and nothing
    changed, never a raw error of the database."""
    chat = await moved_case(place)
    await handover.hand_over(chat.id)
    there = await last(chat.id, "there")
    before = Counter(await shown(chat.id))
    real, done = write.lay_ready, []

    async def and_a_restore(*a, **kw):
        await real(*a, **kw)
        if not done:
            done.append(await handover.restore(there.id, everything=True))

    monkeypatch.setattr(write, "lay_ready", and_a_restore)
    monkeypatch.setattr(handover, "BETWEEN_S", 0)
    with pytest.raises(handover.CannotMove, match="went_on"):
        await handover.take_back(chat.id)
    assert done[0] > 0 and Counter(await shown(chat.id)) - before != Counter(), "the restore did happen"


async def test_the_numbers_of_a_session_given_back_describe_what_stands(place):
    """A core session MC binds to a chat nobody moved: today's copy is
    read at once, and the move's numbers count that too."""
    chat = await moved_case(place)
    await handover.hand_over(chat.id)
    async with _db() as s:
        target = await s.get(Chat, chat.id)
        target.core_since = None
        await s.flush()
        row = (await s.exec(select(ChatSession).where(ChatSession.chat_id == chat.id))).one()
        await handover.give_back_session(s, row, target)
        await s.commit()
    move = await last(chat.id, "session")
    async with _db() as s:
        now = await handover._count(s, chat.id)
    assert move.counts["taken_over"] > 0 and move.counts["after"] == now
    assert move.counts["after"] == move.counts["before"] - move.counts["set_aside"] + move.counts["taken_over"]


def _copied(sides, new: str):
    """The same session once more under another id, as a harness copies or
    branches one: its entries keep their ids."""
    old = next(x["session"] for x in sides["journal"] if x["type"] == "opened")
    return json.loads(json.dumps(sides).replace(old, new))


async def test_the_same_id_in_two_sessions_is_shown_once_after_there_and_after_back(place, capsys):
    """The database holds an id once in a chat. The way back takes what
    another session has already, and shows it once, as today's chat does."""
    chat = await place.add(load("story"))
    await place.add(_copied(load("story"), "01a29f5a-0000-7000-8000-000000000042"), chat.id)
    await place.read_all()
    before = Counter(await shown(chat.id))
    assert await handover._main("there", str(chat.id), all_the_same=True) == 0
    there = Counter(await shown(chat.id))
    out = capsys.readouterr().out
    assert await handover._main("back", str(chat.id)) == 0
    assert "(a copied session): the chat shows each once" in capsys.readouterr().out
    await place.read_all()
    assert Counter(await shown(chat.id)) == before, "after back as before"
    assert max(there.values()) == 1 and max(before.values()) == 1, (out, there)
