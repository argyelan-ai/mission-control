"""Every refusal of a move names a way out, and that way works when somebody
does exactly what it says (``handover.WAY_OUT``). Driven through the command
itself, as a person types it."""
# ruff: noqa: F811 — the fixtures of the other files, used by name
from __future__ import annotations

import json
import re
from collections import Counter
from types import SimpleNamespace

import uuid

import pytest
from sqlmodel import select

from app.config import settings
from app.models.chat_place import ChatPlace
from app.models.chat_record import Chat, ChatMove
from app.services import chat_compare, chat_record
from app.services.chat_core import handover, shadow
from app.utils import utcnow
from tests.chat_journal_kit import from_before  # noqa: F401 — fixture used by name
from tests.test_chat_core_compare import load
from tests.test_chat_core_handover import moved_case, place, quick, second  # noqa: F401 — fixtures used by name
from tests.test_chat_core_moves import _without_answers, older, rest, shown
from tests.test_chat_core_write import _db
from tests.test_chat_record import flag_on, host_home  # noqa: F401 — fixtures used by name

pytestmark = [pytest.mark.asyncio, pytest.mark.postgres, pytest.mark.usefixtures("flag_on", "from_before")]


async def run(capsys, what: str, which, **kw) -> tuple[int, str]:
    capsys.readouterr()
    rc = await handover._main(what, str(which), **kw)
    return rc, capsys.readouterr().out


async def says_no(capsys, what: str, which, reason: str, **kw) -> str:
    """Refused for ``reason``, and the person is told what helps."""
    rc, out = await run(capsys, what, which, **kw)
    assert rc == 1 and f"NOT DONE, nothing was changed: {reason}" in out, out
    assert f"What helps: {handover.WAY_OUT[reason]}" in out, out
    return out


async def works(capsys, what: str, which, **kw) -> str:
    rc, out = await run(capsys, what, which, **kw)
    assert rc == 0 and f"{which}: done" in out, out
    return out


async def foretold(capsys, what: str, which, reason: str) -> None:
    """Refused, and told before the deed how many entries --all-the-same sets
    aside, and that 'restore' shows them: then exactly that is done."""
    moves = await handover.moves(which)
    told = await says_no(capsys, what, which, reason)
    assert await handover.moves(which) == moves, "counted, and nothing of it stays"
    done = await works(capsys, what, which, all_the_same=True)
    before, taken, aside, after = re.search(r"before (\d+) · taken over (\d+) · set aside (\d+) · after (\d+)", done).groups()
    assert (f"With --all-the-same, {aside} of the {before} entries the chat holds now (a clear only hides them) are set "
            f"aside and {taken} come in their place ({after} then); 'restore' shows the set-aside ones again.") in told, told


def grow(chat, *lines: dict) -> None:
    """Lines at the end of the chat's journal, as its program writes them."""
    rows = [json.loads(x) for x in chat.paths["journal"].read_text().splitlines()]
    n = max(x["n"] for x in rows)
    with open(chat.paths["journal"], "a") as f:
        for i, line in enumerate(lines, 1):
            f.write(json.dumps({"n": n + i, "at": "2026-12-22T21:00:00.000Z", **line}) + "\n")


async def _set(chat_id, **values) -> None:
    async with _db() as s:
        row = await s.get(Chat, chat_id)
        for k, v in values.items():
            setattr(row, k, v)
        await s.commit()


async def test_every_reason_has_a_way_out():
    reasons = {"core_is_not_on", "chat_gone", "chat_deleted", "no_agent", "chat_archived", "agent_busy", "went_on",
               "compare_running", "compare_not_clean", "session_not_known", "current_session_not_known", "nothing_to_move",
               "old_copy_incomplete", "numbers_do_not_add_up", "move_unknown", "message_waits", "copy_ids_changed",
               "turn_open", "in_a_place"}
    assert reasons == set(handover.WAY_OUT)


# ── there ────────────────────────────────────────────────────────────────


async def test_core_is_not_on(place, capsys, monkeypatch):
    chat = await moved_case(place)
    monkeypatch.setattr(settings, "chat_core_mode", "shadow")
    await says_no(capsys, "there", chat.id, "core_is_not_on")
    monkeypatch.setattr(settings, "chat_core_mode", "on")  # "Set CHAT_CORE_MODE=on"
    await works(capsys, "there", chat.id)


async def test_chat_archived(place, capsys):
    chat = await moved_case(place)
    await _set(chat.id, archived_at=utcnow())
    await says_no(capsys, "there", chat.id, "chat_archived")
    async with _db() as s:  # what the chat's menu does: PATCH archived=false
        await chat_record.update_chat(s, await s.get(Chat, chat.id), title=None, archived=False, pinned=None)
        await s.commit()
    await works(capsys, "there", chat.id)


async def test_chat_deleted(place, capsys):
    chat = await moved_case(place)
    async with _db() as s:
        await chat_record.delete_chat(s, await s.get(Chat, chat.id))
        await s.commit()
    await says_no(capsys, "there", chat.id, "chat_deleted")
    async with _db() as s:  # "restore it first"
        await chat_record.restore_chat(s, await s.get(Chat, chat.id))
        await s.commit()
    await works(capsys, "there", chat.id)


async def test_chat_gone_and_no_agent_say_what_is(place, capsys):
    """No command helps there, and none is promised: the text says what is."""
    await says_no(capsys, "there", uuid.uuid4(), "chat_gone")
    async with _db() as s:
        lone = Chat(title="t", native_session_id="nobody")
        s.add(lone)
        await s.commit()
    out = await says_no(capsys, "there", lone.id, "no_agent")
    assert "works as before" in out


async def test_a_chat_with_a_computer_of_its_own_moves_neither_way(place, capsys):
    """It has no copy of today's writers (ADR-121): nothing to come from, nothing to go back to."""
    chat = await moved_case(place)
    async with _db() as s:
        own = ChatPlace()
        s.add(own)
        await s.commit()
    await _set(chat.id, place_id=own.id)
    await says_no(capsys, "there", chat.id, "in_a_place")
    await _set(chat.id, core_since=utcnow())
    assert "stays as it is" in await says_no(capsys, "back", chat.id, "in_a_place")


async def test_agent_busy(place, capsys):
    chat = await moved_case(place)
    async with shadow.shadow_session() as s:
        row = await s.get(Chat, chat.id)
        kept, row.state = row.state, {**row.state, "requests": [{"id": "q"}]}
        s.add(row)
        await s.commit()
    await says_no(capsys, "there", chat.id, "agent_busy")
    async with shadow.shadow_session() as s:  # "answer its question"
        (await s.get(Chat, chat.id)).state = kept
        await s.commit()
    await works(capsys, "there", chat.id)


async def test_went_on(place, capsys, monkeypatch):
    chat = await moved_case(place)
    real, busy = handover._seen, {"on": True}

    async def seen(db, chat_id, *, lock=False):
        rev, journals = await real(db, chat_id, lock=lock)
        return (rev + 1 if lock and busy["on"] else rev), journals  # every try, something came in

    monkeypatch.setattr(handover, "_seen", seen)
    await says_no(capsys, "there", chat.id, "went_on")
    busy["on"] = False  # "when the chat rests"
    await works(capsys, "there", chat.id)


async def test_compare_running(place, capsys, monkeypatch):
    chat = await moved_case(place)
    real, other = chat_compare.compare_all, {"running": True}

    async def compare_all(**kw):
        if other["running"]:
            raise chat_compare.Busy()
        return await real(**kw)

    monkeypatch.setattr(chat_compare, "compare_all", compare_all)
    await says_no(capsys, "there", chat.id, "compare_running")
    other["running"] = False  # "in a few minutes"
    await works(capsys, "there", chat.id)


async def test_compare_not_clean(place, capsys):
    chat = await place.add(_without_answers(load("story")))
    await place.read_all()
    await foretold(capsys, "there", chat.id, "compare_not_clean")
    back = await handover.moves(chat.id)
    assert back[0]["direction"] == "there" and back[0]["set_aside"] > 0, "and 'restore' has something to show again"


async def test_session_not_known(place, capsys):
    chat = await place.add(older(load("tools")))
    await place.add(load("story"), chat.id)
    await place.read_all()
    chat.paths["journal"].unlink()
    rest(chat)
    await foretold(capsys, "there", chat.id, "session_not_known")


async def test_current_session_not_known_then_new(place, capsys):
    """The conversation the chat goes on with has no known beginning. /new
    and a message begin another one in the same chat (today's view)."""
    sides = older(second())
    sides["journal"][0]["copy"] = None
    chat = await place.add(sides)
    await place.read_all()
    await says_no(capsys, "there", chat.id, "current_session_not_known")
    await says_no(capsys, "there", chat.id, "current_session_not_known", all_the_same=True)
    before = Counter(await shown(chat.id))
    await place.add(load("story"), chat.id)  # "/new in it, then a message"
    await place.read_all()
    await works(capsys, "there", chat.id, all_the_same=True)
    assert not Counter(before) - Counter(await shown(chat.id)), "the old conversation stays as it was"


async def test_a_dead_turn_is_closed_by_the_agents_next_start(place, capsys):
    """What a crashed agent leaves: an answer that began and has no end. Its
    program's next start closes it (``close_left_open``: ``interrupted``,
    ``by: next_start``), and then the chat moves."""
    chat = await place.add(load("story"))
    grow(chat, {"type": "turn_started", "turn": "t-dead", "trigger": "message", "message": "m-dead",
                "ts": "2026-12-22T21:00:00.000Z"})
    await place.read_all()
    await says_no(capsys, "there", chat.id, "turn_open")
    await says_no(capsys, "there", chat.id, "turn_open", all_the_same=True)
    # "send it a message, or start it again": what its next start writes
    grow(chat, {"type": "turn_ended", "turn": "t-dead", "reason": "interrupted", "by": "next_start",
                "ts": "2026-12-22T21:00:01.000Z"})
    await place.read_all()
    await works(capsys, "there", chat.id)


async def test_nothing_to_move(place, capsys):
    async with _db() as s:
        chat = Chat(title="t", legacy_agent_id=place.agent.id, native_session_id="nothing-there")
        s.add(chat)
        await s.commit()
        chat = SimpleNamespace(id=chat.id)
    await says_no(capsys, "there", chat.id, "nothing_to_move")
    await place.add(load("story"), chat.id)  # "Send a message in it"
    await place.read_all()
    await works(capsys, "there", chat.id)


# ── back and restore ─────────────────────────────────────────────────────


def _say(chat, *lines) -> None:
    """The daemon writes into the journal."""
    path = chat.paths["journal"]
    n = max(json.loads(x)["n"] for x in path.read_text().splitlines())
    with open(path, "a") as f:
        for i, line in enumerate(lines, 1):
            f.write(json.dumps({"n": n + i, "at": "2026-12-22T21:00:00.000Z", **line}) + "\n")


_WAITS = {"type": "message", "id": "w-1", "status": "accepted", "queued": True, "attempt": 1, "origin": "operator", "text": "I wait"}


@pytest.mark.parametrize("stopped", [False, True])
async def test_message_waits(place, capsys, stopped):
    """A message waits, also one a Stop held: taking it back helps."""
    chat = await moved_case(place)
    _say(chat, _WAITS, *([{"type": "turn_started", "turn": "t-9", "trigger": "message", "message": "m-9", "ts": "2026-12-22T21:00:00.000Z"},
                          {"type": "turn_ended", "turn": "t-9", "reason": "cancelled", "ts": "2026-12-22T21:00:01.000Z"},
                          {"type": "stopped", "turn": "t-9", "confirmed": True, "background": None}] if stopped else []))
    await place.read_all()
    await says_no(capsys, "there", chat.id, "message_waits")
    _say(chat, {"type": "message", "id": "w-1", "status": "withdrawn"})  # "Take it back"
    await place.read_all()
    await works(capsys, "there", chat.id)


@pytest.mark.parametrize("reason", [None, "cancelled"])
async def test_a_message_the_agent_did_not_get_holds_nothing(place, capsys, reason):
    """Lost in a restart, or to a Stop: it stands there to be sent again or
    discarded, and nobody works on it."""
    chat = await moved_case(place)
    _say(chat, _WAITS, {"type": "message", "id": "w-1", "status": "lost", **({"reason": reason} if reason else {})})
    await place.read_all()
    await works(capsys, "there", chat.id)


async def test_copy_ids_changed(place, capsys):
    chat = await moved_case(place, "story")
    await handover.hand_over(chat.id)
    path = chat.paths["today"]
    path.write_text(path.read_text().replace("acp", "bcp"))
    assert "other ids" in await says_no(capsys, "back", chat.id, "copy_ids_changed")
    await foretold(capsys, "back", chat.id, "copy_ids_changed")  # "with --all-the-same"
    async with _db() as s:
        assert (await s.get(Chat, chat.id)).core_since is None


async def test_a_count_that_fails_leaves_the_refusal_as_it_is(place, capsys, monkeypatch):
    """The dry run meets a database error (a deadlock): the refusal says its
    reason and what helps, only without the numbers."""
    from sqlalchemy.exc import OperationalError

    from app.services.chat_core import write

    chat = await moved_case(place, "story")
    await handover.hand_over(chat.id)
    path = chat.paths["today"]
    path.write_text(path.read_text().replace("acp", "bcp"))

    async def dead(*a, **kw):
        raise OperationalError("UPDATE", {}, Exception("deadlock detected"))

    with monkeypatch.context() as m:
        m.setattr(write, "refresh_state", dead)
        out = await says_no(capsys, "back", chat.id, "copy_ids_changed")
    assert "With --all-the-same," not in out and "OperationalError" not in out, out
    await foretold(capsys, "back", chat.id, "copy_ids_changed")


async def test_old_copy_incomplete(place, capsys):
    chat = await moved_case(place, "story")
    await handover.hand_over(chat.id)
    path = chat.paths["today"]
    lines = path.read_text().splitlines(True)
    path.write_text("".join(lines[: len(lines) // 2]))
    await foretold(capsys, "back", chat.id, "old_copy_incomplete")
    async with _db() as s:
        assert (await s.get(Chat, chat.id)).core_since is None


async def test_went_on_on_the_way_back(place, capsys, monkeypatch):
    chat = await moved_case(place, "story")
    await handover.hand_over(chat.id)
    real, cleared = handover._planned, {"once": True}

    async def planned(db, chat_id, copy, at, since):
        if cleared["once"]:  # the chat is cleared just while today's copy is laid ready
            cleared["once"] = False
            async with _db() as s:
                await chat_record.clear_chat(s, await s.get(Chat, chat.id))
                await s.commit()
        return await real(db, chat_id, copy, at, since)

    monkeypatch.setattr(handover, "_planned", planned)
    await says_no(capsys, "back", chat.id, "went_on")
    await works(capsys, "back", chat.id)  # "Run the command again"


async def test_move_unknown(place, capsys):
    chat = await moved_case(place, "wake")
    await handover.hand_over(chat.id)
    await handover.take_back(chat.id)
    await says_no(capsys, "restore", uuid.uuid4(), "move_unknown")
    _, listed = await run(capsys, "aside", chat.id)  # "'aside <chat id>' lists the moves with their ids"
    async with _db() as s:
        back = (await s.exec(select(ChatMove).where(ChatMove.chat_id == chat.id, ChatMove.direction == "back"))).one()
    assert f"move {back.id}" in listed
    await works(capsys, "restore", back.id)
