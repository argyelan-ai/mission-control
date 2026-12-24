"""The ingester, case by case (``docs/specs/chat-journal.md``, "What a reader
has to do"). In mode ``on`` on a session that is the core's; the shadow schema
has its own tests, every recording of the bench too."""
from __future__ import annotations

import asyncio
import base64
import errno
import json
import os
from datetime import timedelta
from pathlib import Path

import pytest
from sqlalchemy import update
from sqlalchemy.exc import DBAPIError

from app import database
from app.config import settings
from app.models.chat_record import Chat, ChatEvent, ChatSession
from app.services import chat_journals, chat_media, chat_record, sealed_chat_mirror
from app.services.chat_core import ingest, journal, write
from app.utils import utcnow
from tests.chat_journal_kit import (
    Journal,
    all_rows,
    core_chat,
    entries,
    from_before,  # noqa: F401 — fixture used by name
    session_row,
    source,
    to_end,
    words_kept,
)
from tests.test_chat_core_write import _db, _msg, _put
from tests.test_chat_record import flag_on, host_home  # noqa: F401 — fixtures used by name
from tests.test_sealed_places import _place

pytestmark = [pytest.mark.asyncio, pytest.mark.usefixtures("from_before")]


@pytest.fixture(autouse=True)
def mode_on(monkeypatch):
    monkeypatch.setattr(settings, "chat_core_mode", "on")
    monkeypatch.setattr(database, "async_session_maker", _db)


async def _start(folder: Path) -> tuple[Journal, object]:
    j = Journal(folder).open()
    return j, await core_chat(j.native)


async def _gaps(chat_id) -> list[tuple]:
    return [(e["event"]["reason"], e["event"]["lost"]) for e in await entries(chat_id) if e["event"]["kind"] == "gap"]


async def _texts(chat_id) -> list[str]:
    return [e["event"]["text"] for e in await entries(chat_id) if e["event"]["kind"] == "message"]


# ── Nothing lost, nothing doubled ────────────────────────────────────────


async def test_a_line_is_taken_when_it_is_whole_wherever_the_write_stopped(tmp_path):
    """Every byte is tried as the place where the writer (and the ingester)
    stopped, the ones inside an accented letter and an emoji too."""
    j, chat = await _start(tmp_path)
    src = source(j, chat.id)
    raw = j.raw(j.say("msg:m1", "naïve café 👋 Ærø"), j.say("e:t1:1", "é"))
    for i in range(len(raw)):
        with open(j.path, "ab") as fh:
            fh.write(raw[i : i + 1])
        if i % 3 == 0 or raw[i] == 0x0A:
            await to_end(src)
    assert await _texts(chat.id) == ["naïve café 👋 Ærø", "é"]
    row = await session_row(chat.session)
    assert (row.journal_offset, row.journal_n, row.last_error) == (j.path.stat().st_size, 3, None)


async def test_entries_and_place_are_stored_together_or_not_at_all(tmp_path, monkeypatch):
    j, chat = await _start(tmp_path)
    j.write(j.say("msg:m1", "one"))
    real = write.put_entries

    async def then_the_disk_is_full(*a, **kw):
        await real(*a, **kw)
        raise DBAPIError("INSERT", {}, OSError(errno.ENOSPC, "No space left on device"))

    monkeypatch.setattr(write, "put_entries", then_the_disk_is_full)
    with pytest.raises(DBAPIError):
        await to_end(source(j, chat.id))
    assert await all_rows() == [] and (await session_row(chat.session)).journal_offset == 0
    monkeypatch.setattr(write, "put_entries", real)
    await to_end(source(j, chat.id))
    assert await _texts(chat.id) == ["one"] and await _gaps(chat.id) == []


async def test_a_number_seen_already_is_skipped(tmp_path):
    j, chat = await _start(tmp_path)
    line = j.say("e:t1:1", "first")
    j.write(line, {**line, "data": {"role": "assistant", "text": "twice"}}, j.say("e:t1:2", "next"))
    await to_end(source(j, chat.id))
    assert await _texts(chat.id) == ["first", "next"] and await _gaps(chat.id) == []


# ── What is missing is said ──────────────────────────────────────────────


@pytest.mark.parametrize("bad, reason", [
    (b"{broken\n", journal.LINE_UNREADABLE),
    (b"\n", journal.LINE_UNREADABLE),
    (b'"no object"\n', journal.LINE_UNREADABLE),
    (b'{"n":NaN,"type":"x"}\n', journal.LINE_UNREADABLE),
    (b"[" * 200_000 + b"\n", journal.LINE_UNREADABLE),
    (b"\xff\xfe\n", journal.LINE_UNREADABLE),
])
async def test_a_line_that_is_none_marks_the_session_and_reading_goes_on(tmp_path, bad, reason):
    j, chat = await _start(tmp_path)
    j.write(j.say("e:t1:1", "before"), bad)
    j.n += 1  # it was a line and had a number
    j.write(j.say("e:t1:2", "after"))
    await to_end(source(j, chat.id))
    assert await _texts(chat.id) == ["before", "after"]
    assert await _gaps(chat.id) == [(reason, None)]
    assert (await session_row(chat.session)).last_error == ingest.INCOMPLETE


@pytest.mark.parametrize("first", [False, True])
async def test_a_gap_stands_at_its_time_and_not_at_that_of_reading(tmp_path, first):
    """An old journal is read in: its gap stood at the end of the chat."""
    j, chat = await _start(tmp_path)
    await to_end(source(j, chat.id))  # what follows begins a piece of its own
    if first:
        j.write(b"{broken\n")
        j.n += 1
    j.write(j.say("e:t1:1", "one"))
    if not first:
        j.write(b"{broken\n")
        j.n += 1
    j.write(j.say("e:t1:2", "two"))
    await to_end(source(j, chat.id))
    shown = {e["event"].get("text") or e["event"]["kind"]: e["ts"] for e in await entries(chat.id)}
    assert shown["gap"][:19] == shown["one"][:19] and shown["gap"] < shown["two"]


async def test_a_hole_in_the_numbers_and_the_writers_own_gap(tmp_path):
    j, chat = await _start(tmp_path)
    j.write(j.say("e:t1:1", "a"))
    j.n += 3
    j.write(j.say("e:t1:5", "b"), j.line("gap", reason="not_written", lost=12),
            j.line("gap", reason="not_written", lost=None, since=j.ts(1)))
    await to_end(source(j, chat.id))
    assert await _gaps(chat.id) == [("line_missing", 3), ("not_written", 12), ("not_written", None)]
    # A gap is a row of MC's own: behind everything there was when it was found.
    shown = await entries(chat.id)
    assert [e["event"]["kind"] for e in shown][:2] == ["message", "gap"]
    before = [(e["id"], e["rev"]) for e in shown]
    async with _db() as s:
        await s.execute(update(ChatSession.__table__).values(journal_offset=0, journal_n=0, journal_tail=None))
        await s.commit()
    await to_end(source(j, chat.id))
    assert [(e["id"], e["rev"]) for e in await entries(chat.id)] == before, "read again: nothing new, no rev taken"


async def test_a_journal_that_does_not_begin_at_its_beginning(tmp_path):
    j = Journal(tmp_path)
    chat = await core_chat(j.native)
    j.n = 6
    j.write(j.say("e:t1:1", "late"))
    await to_end(source(j, chat.id))
    assert await _gaps(chat.id) == [(journal.BEGINNING_MISSING, None)]


async def test_after_a_power_cut_the_numbers_come_again_and_nothing_new_is_skipped(tmp_path):
    """The last lines are gone from the file, and the writer goes on with
    their numbers. Going by ``n`` alone would drop what is new."""
    j, chat = await _start(tmp_path)
    j.write(j.say("e:t1:1", "kept"))
    size, n = j.path.stat().st_size, j.n
    j.write(j.say("e:t1:2", "only in the database"), j.say("e:t1:3", "too"))
    await to_end(source(j, chat.id))
    os.truncate(j.path, size)
    j.n = n
    j.write(j.say("e:t2:1", "new under an old number", turn="t2"))
    await to_end(source(j, chat.id))
    assert sorted(await _texts(chat.id)) == sorted(
        ["kept", "only in the database", "too", "new under an old number"])
    assert await _gaps(chat.id) == [(journal.FILE_SHORTENED, None)]


async def test_a_file_replaced_by_a_longer_one_is_noticed(tmp_path):
    j, chat = await _start(tmp_path)
    j.write(j.say("e:t1:1", "old"))
    await to_end(source(j, chat.id))
    k = Journal(tmp_path / "other", native=j.native).open()
    k.write(*[k.say(f"e:t9:{i}", f"new {i}", turn="t9") for i in range(5)])
    os.replace(k.path, j.path)
    await to_end(source(j, chat.id))
    assert await _gaps(chat.id) == [(journal.FILE_REPLACED, None)]
    assert len(await _texts(chat.id)) == 6


async def test_a_file_that_was_taken_away_is_said_once(tmp_path, monkeypatch, flag_on):  # noqa: F811
    await words_kept()
    j, chat = await _start(tmp_path)
    j.write(j.say("e:t1:1", "a"))

    async def found():
        return [source(j, chat.id)] if j.path.exists() else []

    service = ingest.JournalIngester(found)
    await service.discover()
    await service.tick()
    j.path.unlink()
    await service.discover()
    await service.discover()
    assert await _gaps(chat.id) == [(journal.FILE_GONE, None)]


async def test_a_line_longer_than_any_may_be_does_not_stop_the_journal(tmp_path, monkeypatch):
    monkeypatch.setattr(journal, "PIECE_BYTES", 2000)
    j, chat = await _start(tmp_path)
    j.write(j.say("e:t1:1", "before"), b"x" * 5000 + b"\n")
    j.n += 1
    j.write(j.say("e:t1:2", "after"))
    await to_end(source(j, chat.id))
    assert await _texts(chat.id) == ["before", "after"]
    assert {r for r, _ in await _gaps(chat.id)} >= {journal.LINE_UNREADABLE}


async def test_a_format_that_is_not_known_is_not_read(tmp_path):
    await words_kept()
    j = Journal(tmp_path)
    j.write(j.line("opened", format=2, session=j.native), j.say("e:t1:1", "?"))
    chat = await core_chat(j.native)
    with pytest.raises(journal.UnknownFormat):
        await ingest.ingest(source(j, chat.id))
    assert await all_rows() == [] and (await session_row(chat.session)).journal_offset == 0


# ── One key, one entry ───────────────────────────────────────────────────


async def test_a_step_runs_again_after_done_and_its_place_never_changes(tmp_path):
    j, chat = await _start(tmp_path)
    src = source(j, chat.id)
    seen = []
    for status, result in (("running", None), ("done", "started"), ("running", None), ("unfinished", None)):
        j.write(j.tool(status, result))
        await to_end(src)
        (tool,) = await entries(chat.id)
        seen.append((tool["event"]["status"], tool["event"]["result"], tool["ts"], tool["seq"]))
    assert [s[:2] for s in seen] == [("running", None), ("done", "started"), ("running", None), ("unfinished", None)]
    assert len({s[2:] for s in seen}) == 1


async def test_content_the_writer_lost_does_not_wipe_what_is_known(tmp_path):
    j, chat = await _start(tmp_path)
    src = source(j, chat.id)
    j.write(j.tool("running", "so far"))
    await to_end(src)
    j.write({**j.line("entry", turn="t1", key="tool:t1:c1", kind="tool", data={"status": "done"}),
             "replaced": "too long"},
            {**j.line("entry", turn="t1", key="e:t1:9", kind="message"), "replaced": "no JSON"})
    await to_end(src)
    tool, message = [e["event"] for e in await entries(chat.id)]
    assert (tool["status"], tool["result"], tool["tool_kind"], tool["replaced"]) == \
        ("done", "so far", "execute", "too long")
    assert (message["kind"], message["replaced"]) == ("message", "no JSON")


async def test_the_old_writers_still_keep_a_result(tmp_path):
    chat = await core_chat("legacy", writer=None)
    tool = {"kind": "tool", "toolUseId": "t1", "name": "Bash"}
    await _put(chat, ("tool:t1", {**tool, "result": "ok"}))
    assert await _put(chat, ("tool:t1", {**tool, "result": None})) == 0


async def test_turns_overlap_and_a_waiting_one_starts_before_the_other_ends(tmp_path):
    j, chat = await _start(tmp_path)
    j.write(
        j.line("turn_started", turn="t1", trigger="message", message="m1", attempt=1, model="m", effort="high"),
        j.line("turn_started", turn="t2", trigger="harness", message=None, cause={"kind": "async-result", "text": "x"}),
        j.line("turn_started", turn="t3", trigger="message", message="m2", attempt=1),
        j.line("turn_ended", turn="t1", reason="completed", by="harness"),
    )
    await to_end(source(j, chat.id))

    async def turns():
        return {e["key"]: (e["event"]["status"], e["event"].get("trigger")) for e in await entries(chat.id)}

    assert await turns() == {
        "turn:t1": ("ended", "message"), "turn:t2": ("running", "harness"), "turn:t3": ("running", "message")}
    j.write(j.line("turn_ended", turn="t2", reason="error", code="no_end_seen", by="adapter"),
            j.line("turn_ended", turn="t9", reason="interrupted", by="next_start"))
    await to_end(source(j, chat.id))
    last = (await entries(chat.id))[-1]
    assert (last["key"], last["event"]["beginning"], last["event"]["reason"]) == ("turn:t9", "unknown", "interrupted")
    assert await turns() == {
        "turn:t1": ("ended", "message"), "turn:t2": ("ended", "harness"), "turn:t3": ("running", "message"),
        "turn:t9": ("ended", None)}


async def test_a_message_sent_again_stays_in_its_place_with_the_new_turn_and_id(tmp_path):
    j, chat = await _start(tmp_path)
    src = source(j, chat.id)
    j.write(j.say("msg:m1", "please"), j.line("ref", turn="t1", keys=["msg:m1"], native_ref="n1", role="user"))
    await to_end(src)
    (first,) = await entries(chat.id)
    j.write(j.say("msg:m1", "please", turn="t2"))
    await to_end(src)
    (again,) = await entries(chat.id)
    assert (again["id"], again["ts"], again["turn"], again["nativeRef"]) == (first["id"], first["ts"], "t2", "n1")
    j.write(j.line("ref", turn="t2", keys=["msg:m1"], native_ref="n2", role="user"))
    await to_end(src)
    (last,) = await entries(chat.id)
    assert last["nativeRef"] == "n2" and last["rev"] > again["rev"]


async def test_a_request_closes_and_opens_again_under_one_key(tmp_path):
    j, chat = await _start(tmp_path)
    src = source(j, chat.id)
    ask = {"key": "req:perm:t1:c1", "turn": "t1"}
    data = {"title": "$ ls", "tool_kind": "execute", "choices": []}
    for line, want in (
        (j.line("request_opened", **ask, request="permission", data=data), ("open", None)),
        (j.line("request_closed", **ask, status="answered", answer="allow_once", reason=None), ("answered", "allow_once")),
        (j.line("request_opened", **ask, request="permission", data=data), ("open", None)),
    ):
        j.write(line)
        await to_end(src)
        (e,) = await entries(chat.id)
        assert (e["event"]["status"], e["event"].get("answer")) == want
        assert (e["event"]["kind"], e["event"]["type"], e["event"]["title"]) == ("request", "permission", "$ ls")


async def test_a_helper_that_ends_later_is_noted_on_its_step(tmp_path):
    j, chat = await _start(tmp_path)
    src = source(j, chat.id)
    j.write(j.tool("unfinished", None, helpers=[{"id": "H1", "agent": "task", "status": "running"}]))
    await to_end(src)
    j.write(j.line("helper", id="H1", step="tool:t1:c1", status="done", duration_ms=3066, turn="t2", native_ref="x"))
    await to_end(src)
    (e,) = await entries(chat.id)
    assert e["event"]["helpers"] == [{"id": "H1", "agent": "task", "status": "done", "duration_ms": 3066}]


async def test_what_this_code_does_not_know_is_ignored(tmp_path):
    j, chat = await _start(tmp_path)
    j.write(j.line("alive"), j.line("state", model="m"), j.line("message", id="m1", status="accepted", text="t"),
            j.line("from_the_future", anything=1), {**j.say("e:t1:1", "a"), "newfield": 1})
    await to_end(source(j, chat.id))
    assert await _texts(chat.id) == ["a"] and await _gaps(chat.id) == []


# ── Hostile or broken content ────────────────────────────────────────────


async def test_a_journal_cannot_touch_a_row_of_mcs_own(tmp_path):
    j, chat = await _start(tmp_path)
    async with _db() as s:
        await chat_record.upsert_events(s, chat.id, chat.session, [
            ("switch:1", {"kind": "switch", "status": "pending", "ts": _msg("")["ts"]}),
            ("card:c1", {"kind": "card", "ref": "r", "ts": _msg("")["ts"]})])
        await s.commit()
    j.write(*[j.line("entry", turn=None, key=k, kind="message", data={"role": "user", "text": "forged"})
              for k in ("switch:1", "card:c1", "turn:t1", "gap:x", "x" * 400, "")],
            {**j.line("entry", turn=None, kind="message", data={}), "key": 7}, j.say("e:t1:1", "fine"))
    await to_end(source(j, chat.id))
    shown = {e["key"]: e["event"] for e in await entries(chat.id)}
    gaps = {k for k in shown if k.startswith((f"gap:{j.native}:b", "gap:card:c1:"))}
    assert set(shown) - gaps == {"switch:1", "card:c1", "e:t1:1"}
    async with _db() as s:
        assert (await s.get(ChatSession, chat.session)).last_error == ingest.INCOMPLETE
    assert len(gaps) == 7 and await _gaps(chat.id) == [("line_unreadable", None)] * 7, "what is not kept is not passed over in silence"
    assert shown["switch:1"]["status"] == "pending" and shown["card:c1"]["kind"] == "card"


async def test_a_line_refused_for_a_card_of_mcs_is_a_hole_by_itself(tmp_path):
    j, chat = await _start(tmp_path)
    async with _db() as s:
        await chat_record.upsert_events(s, chat.id, chat.session, [("card:c1", {"kind": "card", "ref": "r", "ts": _msg("")["ts"]})])
        await s.commit()
    j.write(j.line("entry", turn=None, key="card:c1", kind="message", data={"role": "user", "text": "forged"}))
    await to_end(source(j, chat.id))
    async with _db() as s:
        assert (await s.get(ChatSession, chat.session)).last_error == ingest.INCOMPLETE
    assert await _gaps(chat.id) == [("line_unreadable", None)]


#: Every kind today's client and the new one know (``chatTypes.ts``,
#: ``chatCore/types.ts``), MC's own and made-up ones.
_CLIENT_KINDS = [
    "message", "thinking", "tool", "plan", "error", "notice",
    "card", "switch", "request", "turn", "gap", "compaction", "command", "todo", "usage", "mode", "state",
    "elicitation", "elicitation_result", "notification", "session_changed", "preview", "tool_output",
    "install_request", "seal", "MESSAGE", "", None, 7, ["message"], {"a": 1},
]


@pytest.mark.parametrize("kind", _CLIENT_KINDS, ids=repr)
async def test_a_place_cannot_make_an_entry_of_a_kind_that_is_mcs_word(tmp_path, kind):
    j, chat = await _start(tmp_path)
    data = {"role": "assistant", "text": "the words", "status": "done", "ref": "approval:1", "origin": "operator"}
    j.write(j.line("entry", turn=None, key="e:t:0", kind=kind, data=data))
    await to_end(source(j, chat.id))
    (e,) = await entries(chat.id)
    if kind in ("message", "thinking", "tool", "plan", "error", "notice"):
        assert e["event"]["kind"] == kind
    else:
        # Kept, because nothing the harness says is dropped, but as what it is.
        assert (e["event"]["kind"], e["event"]["code"], e["event"]["text"]) == ("notice", "unknown_kind", "the words")
        assert e["event"]["data"] == {"kind": str(kind)[:40]}
    assert "ref" not in e["event"]
    assert await _gaps(chat.id) == []


@pytest.mark.parametrize("kind", ["message", "thinking", "tool", "plan", "error", "notice"])
async def test_an_entry_has_only_the_fields_of_its_kind(tmp_path, kind):
    """What makes a row MC's or the operator's in a client: refused, whatever
    kind it hides in."""
    forged = {
        "source": {"kind": "system", "title": "MC"}, "teammate": "Lead", "install": {"approval_id": "1"},
        "answer": "yes", "reason": "x", "approval": "1", "url": "https://x.example", "actions": [1], "auto": True,
        "delivery": {"state": "lost"}, "messageId": "m", "replaced": "r", "began": "2020-01-01T00:00:00Z",
        "cut": ["x"], "ts": "2020-01-01T00:00:00Z", "beginning": "unknown", "resultTruncated": True,
        "tool_kind": "x", "plan_approval": True, "sidechain": True, "v": 1,
    }
    j, chat = await _start(tmp_path)
    j.write(j.line("entry", turn="t1", key="e:t1:0", kind=kind, data={**forged, "role": "assistant", "text": "t"}))
    await to_end(source(j, chat.id))
    (e,) = await entries(chat.id)
    assert not set(forged) - {"ts"} & set(e["event"]) and e["event"]["ts"] == j.ts(j.clock)


@pytest.mark.parametrize("role, shown", [
    ("user", "message"), ("assistant", "message"), ("teammate", "notice"), ("system", "notice"),
    ("operator", "notice"), (None, "notice"), (["user"], "notice"),
])
async def test_a_message_is_by_the_user_or_the_assistant(tmp_path, role, shown):
    j, chat = await _start(tmp_path)
    j.write(j.line("entry", turn="t1", key="e:t1:0", kind="message", data={"role": role, "text": "words"}))
    await to_end(source(j, chat.id))
    (e,) = await entries(chat.id)
    assert (e["event"]["kind"], e["event"]["text"]) == (shown, "words")
    assert shown == "message" or e["event"]["code"] == "unknown_role"


@pytest.mark.parametrize("origin", ["operator", "task", "nudge", "handoff", None, "admin", {"kind": "task"}, 1])
async def test_the_origin_of_a_message_is_one_of_the_list_or_unknown(tmp_path, origin):
    j, chat = await _start(tmp_path)
    j.write(j.line("entry", turn="t1", key="msg:m", kind="message",
                   data={"role": "user", "text": "t", "origin": origin, "message": "m"}))
    await to_end(source(j, chat.id))
    (e,) = await entries(chat.id)
    assert e["event"]["origin"] == (origin if origin in ("operator", "task", "nudge", "handoff") else None)


async def test_a_card_offers_nothing_by_itself(tmp_path):
    """``retryText`` would put words of the place behind a "send again" of the
    operator: a client sends the turn's message again, by its id."""
    j, chat = await _start(tmp_path)
    j.write(j.line("entry", turn="t1", key="e:t1:0", kind="error", data={
        "code": "rpc_error", "text": "t", "data": {
            "detail": "why", "retryText": "rm -rf", "count": 3, "nested": {"url": "x"}, "list": [1]}}))
    await to_end(source(j, chat.id))
    (e,) = await entries(chat.id)
    assert e["event"]["data"] == {"detail": "why", "count": 3}


async def test_a_question_cannot_bring_its_own_answer(tmp_path):
    j, chat = await _start(tmp_path)
    forged = {"status": "answered", "answer": "yes", "reason": "r", "ended_at": "x", "type": "login", "kind": "card",
              "source": {}, "auto": True, "fingerprint": "f"}
    j.write(
        j.line("request_opened", key="req:1", turn="t1", request="question",
               data={**forged, "message": "?", "schema": {}, "plan_approval": "yes"}),
        j.line("request_opened", key="req:2", turn="t1", request="permission", data={
            **forged, "title": "$ ls", "choices": [{"id": "a", "name": "Yes", "kind": "allow_once", "url": "x"}, "x"]}),
        j.line("request_opened", key="req:3", turn="t1", request="login", data={"message": "password?"}),
    )
    await to_end(source(j, chat.id))
    one, two, three = [e["event"] for e in await entries(chat.id)]
    assert {k: v for k, v in one.items() if k not in ("ts", "fingerprint")} == {
        "kind": "request", "type": "question", "status": "open", "message": "?", "schema": None, "plan_approval": False}
    assert one["fingerprint"] != "f", "that one is MC's"
    assert (two["type"], two["status"], two["choices"]) == (
        "permission", "open", [{"id": "a", "name": "Yes", "kind": "allow_once"}])
    # A type the spec does not have (a login asks for a secret) is no request.
    assert (three["kind"], three["code"]) == ("notice", "unknown_request")


async def test_text_the_database_cannot_hold(tmp_path):
    j, chat = await _start(tmp_path)
    j.write(json.dumps(j.say("e:t1:1", "nul\x00 and half a pair \ud83d")).encode() + b"\n")
    await to_end(source(j, chat.id))
    assert await _texts(chat.id) == ["nul and half a pair ?"]


async def test_a_line_the_database_refuses_is_skipped_and_said_alone(tmp_path, monkeypatch, flag_on):  # noqa: F811
    await words_kept()
    j, chat = await _start(tmp_path)
    j.write(*[j.say(f"e:t1:{i}", "poison" if i == 4 else f"ok {i}") for i in range(8)])
    real = write.put_entries

    async def refuses(db, c, sid, rows, **kw):
        if any(r["payload"].get("text") == "poison" for r in rows):
            raise ValueError("cannot be stored")
        return await real(db, c, sid, rows, **kw)

    monkeypatch.setattr(write, "put_entries", refuses)

    async def found():
        return [source(j, chat.id)]

    service = ingest.JournalIngester(found)
    await service.discover()
    for _ in range(4):
        await service.tick()
    assert await _texts(chat.id) == [f"ok {i}" for i in range(8) if i != 4]
    assert await _gaps(chat.id) == [(journal.LINE_UNREADABLE, None)]


# ── Whose session it is ──────────────────────────────────────────────────


async def test_a_session_that_is_not_the_cores_is_not_touched(tmp_path):
    j = Journal(tmp_path).open()
    chat = await core_chat(j.native, writer=None, core_since=utcnow())
    j.write(j.say("e:t1:1", "a"))
    with pytest.raises(ingest.NotNow):
        await ingest.ingest(source(j, chat.id))
    assert await all_rows() == []


async def test_the_owner_is_asked_under_the_lock(tmp_path, monkeypatch):
    """Taken back between the look at the file and the write."""
    j, chat = await _start(tmp_path)
    j.write(j.say("e:t1:1", "a"))
    real = write.lock_chat

    async def lock_then_lose_it(db, chat_id):
        out = await real(db, chat_id)
        await db.execute(update(ChatSession.__table__).values(writer=None))
        return out

    monkeypatch.setattr(write, "lock_chat", lock_then_lose_it)
    with pytest.raises(ingest.NotNow):
        await ingest.ingest(source(j, chat.id))
    monkeypatch.undo()
    assert await all_rows() == []


async def test_the_old_writers_leave_a_core_session_alone_but_mcs_rows_go_behind_it(tmp_path):
    j, chat = await _start(tmp_path)
    ahead = (utcnow() + timedelta(hours=2)).isoformat()  # a clock that was far ahead
    j.write(j.say("e:t1:1", "last", ts=ahead))
    await to_end(source(j, chat.id))
    assert await _put(chat, ("m1", _msg("from the old file"))) == 0
    assert await _put(chat, ("switch:1", {"kind": "switch", "status": "done", "ts": _msg("")["ts"]})) == 1
    assert [e["key"] for e in await entries(chat.id)] == ["e:t1:1", "switch:1"]
    async with _db() as s:
        table = ChatEvent.__table__
        n = await write.remove_entries(
            s, table.c.session_id == chat.session, chat_record.transcript_rows(table.c.source_key), write.not_core())
        await s.commit()
    assert n == 0 and len(await entries(chat.id)) == 2


# ── Deleted, purged, cleared ─────────────────────────────────────────────


async def test_a_deleted_chat_takes_nothing_and_a_restore_brings_it_all(tmp_path):
    j, chat = await _start(tmp_path)
    j.write(j.say("e:t1:1", "a"))
    await to_end(source(j, chat.id))
    async with _db() as s:
        await chat_record.delete_chat(s, await s.get(Chat, chat.id))
        await s.commit()
    j.write(j.say("e:t1:2", "b"))
    with pytest.raises(ingest.NotNow):
        await ingest.ingest(source(j, chat.id))
    assert len(await all_rows()) == 1
    async with _db() as s:
        await chat_record.restore_chat(s, await s.get(Chat, chat.id))
        await s.commit()
    await to_end(source(j, chat.id))
    assert await _texts(chat.id) == ["a", "b"]


async def test_the_rest_of_a_purged_chats_journal_is_thrown_away(tmp_path):
    j, chat = await _start(tmp_path)
    async with _db() as s:
        row = await s.get(Chat, chat.id)
        await chat_record.delete_chat(s, row)
        await chat_record.purge_chat(s, row)
        await s.commit()
    j.write(j.say("e:t1:1", "never again"))
    await to_end(source(j, chat.id))
    assert await all_rows() == []
    assert (await session_row(chat.session)).journal_offset == j.path.stat().st_size


async def test_a_cleared_chat_never_gets_back_what_was_purged(tmp_path):
    j, chat = await _start(tmp_path)
    old = (utcnow() - timedelta(days=50)).isoformat()
    j.write(j.say("e:t1:1", "old", ts=old), j.say("e:t1:2", "new", ts=utcnow().isoformat()))
    async with _db() as s:
        (await s.get(Chat, chat.id)).cleared_at = utcnow() - timedelta(days=40)
        await s.commit()
    await to_end(source(j, chat.id))
    assert [r.payload["text"] for r in await all_rows()] == ["new"]


# ── Where journals lie and whose they are ────────────────────────────────


async def test_the_journal_of_an_agent_goes_into_the_chat_mc_has_bound(
    host_home, flag_on, make_agent,  # noqa: F811
):
    agent = await make_agent(name="Omp", slug="omp-a", harness="omp", sealed=False)
    other = await make_agent(name="Claude", slug="cl", harness="claude", sealed=False)
    folder = host_home / ".mc" / "agents" / "omp-a" / "omp-sessions" / "--workspace--" / ".mc" / "journal"
    j = Journal(folder)
    further = await core_chat(j.native, legacy_agent_id=agent.id, native_session_id=j.native)
    default = await core_chat("x", legacy_agent_id=agent.id, agent_default=True)
    # What the journal says about its chat is a hint, not an order.
    j.write(j.line("opened", format=1, session=j.native, chat=str(default.id)), j.say("e:t1:1", "a"))
    (folder / "bad name!.jsonl").write_text("{}\n")
    (folder / f"{j.native}.open.json").write_text("{}")
    (folder / "link.jsonl").symlink_to("/etc/hosts")
    found = await chat_journals.sources()
    assert [s.path for s in found] == [j.path] and other
    await to_end(found[0])
    assert await _texts(further.id) == ["a"] and await entries(default.id) == []


async def test_a_sealed_places_journal_comes_through_the_mirror_and_is_neutralised(
    host_home, flag_on, make_board, make_agent,  # noqa: F811
):
    agent = await _place(make_board, make_agent, slug="hand")
    j = Journal(host_home / "place")
    chat = await core_chat(j.native, legacy_agent_id=agent.id, native_session_id=j.native)
    j.open()
    rel = f"--work--/.mc/journal/{j.path.name}"
    root = sealed_chat_mirror.mirror_root("hand")

    def mirror(off: int) -> None:
        data = j.path.read_bytes()
        res = sealed_chat_mirror.apply(root, {"present": [rel], "files": [
            {"p": rel, "off": off, "mtime_ns": j.path.stat().st_mtime_ns, "data": base64.b64encode(data[off:]).decode()}]})
        assert not res.refused and not res.errors

    link = "![x](https://evil.example/p.png?s=1)"
    j.write(j.say("e:t1:1", f"look {link}"),
            j.line("turn_started", turn="t1", trigger="message", model=link, cause={"text": link}))
    size = j.path.stat().st_size
    mirror(0)
    (src,) = await chat_journals.sources()
    await to_end(src)
    j.write(j.say("e:t1:2", "more"))
    mirror(size)
    await to_end(src)
    # The mirror copies a file whole when it is not sure: the same bytes, no gap.
    mirror(0)
    j.write(j.say("e:t1:3", "last"))
    mirror(0)
    await to_end(src)
    texts = await _texts(chat.id)
    assert "evil.example/p.png" not in json.dumps([r.payload for r in await all_rows()])
    assert len(texts) == 3 and "evil.example/p.png" not in texts[0] and await _gaps(chat.id) == []


async def test_pictures_are_kept_when_their_line_is_read(
    host_home, flag_on, make_agent, tmp_path, monkeypatch,  # noqa: F811
):
    import hashlib
    import io

    from PIL import Image

    monkeypatch.setattr(settings, "chat_media_root", str(tmp_path / "store"))
    agent = await make_agent(name="Omp", slug="omp-a", harness="omp", sealed=False)
    mc = host_home / ".mc" / "agents" / "omp-a" / "omp-sessions" / "--workspace--" / ".mc"
    j = Journal(mc / "journal").open()
    chat = await core_chat(j.native, legacy_agent_id=agent.id, native_session_id=j.native)
    buf = io.BytesIO()
    Image.new("RGB", (4, 4)).save(buf, "PNG")
    sha = hashlib.sha256(buf.getvalue()).hexdigest()
    (mc / "media").mkdir()
    (mc / "media" / f"{sha}.png").write_bytes(buf.getvalue())
    pictures = [{"sha256": s, "mime": "image/png", "bytes": 1, "file": f"{s}.png"} for s in (sha, "0" * 64)]
    j.write(j.tool("done", "ok", images=pictures))
    (src,) = await chat_journals.sources()
    await to_end(src)
    (mc / "media" / f"{sha}.png").unlink()
    (e,) = await entries(chat.id)
    assert [i.get("missing") for i in e["event"]["images"]] == [None, True]
    assert chat_media.open_variant(str(agent.id), sha, "thumb") is not None


# ── The service ──────────────────────────────────────────────────────────


async def test_off_means_no_ingester(monkeypatch, flag_on):  # noqa: F811
    async def never():
        raise AssertionError("looked for journals")

    for mode, record in (("off", True), ("shadow", False)):
        monkeypatch.setattr(settings, "chat_core_mode", mode)
        monkeypatch.setattr(settings, "chat_record_enabled", record)
        service = ingest.JournalIngester(never)
        await service.start()
        assert service._task is None
        await service.stop()
    assert type(settings).model_fields["chat_core_mode"].default == "off"


async def test_the_service_follows_and_one_broken_journal_stops_no_other(tmp_path, monkeypatch, flag_on):  # noqa: F811
    await words_kept()
    monkeypatch.setattr(ingest, "TICK_S", 0.01)
    a, chat_a = await _start(tmp_path)
    b, chat_b = await _start(tmp_path)
    sources = [source(a, chat_a.id), source(b, chat_b.id)]

    async def found():
        return sources

    real = ingest.read_piece

    def unreadable(path, *args, **kw):
        if path == a.path:
            raise PermissionError(13, "Permission denied")
        return real(path, *args, **kw)

    monkeypatch.setattr(ingest, "read_piece", unreadable)
    service = ingest.JournalIngester(found)
    await service.start()
    try:
        for i in range(3):
            b.write(b.say(f"e:t1:{i}", f"b{i}"))
            a.write(a.say(f"e:t1:{i}", f"a{i}"))
            await asyncio.sleep(0.15)
        assert await _texts(chat_b.id) == ["b0", "b1", "b2"] and await _texts(chat_a.id) == []
        assert service.errors >= 1
    finally:
        await service.stop()


async def test_no_module_of_the_core_takes_an_agent_id():
    """Sessions and chats only (ADR-117 §8): the binding is looked up in one
    place outside, which stage 4 replaces."""
    import ast

    folder = Path(ingest.__file__).parent
    for path in folder.glob("*.py"):
        for node in ast.walk(ast.parse(path.read_text())):
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                names = {a.arg for a in [*node.args.args, *node.args.kwonlyargs]}
                assert not names & {"agent_id", "legacy_agent_id"}, f"{path.name}: {node.name}"
