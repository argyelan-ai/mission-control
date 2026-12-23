"""The state of a chat (ADR-117 §4): from the journal alone, and unknown is
said as unknown."""
from __future__ import annotations

import asyncio
import json
import os
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest
from sqlmodel import select

from app import database
from app.config import settings
from app.models.chat_record import Chat, ChatSession
from app.services import chat_journals, chat_record
from app.services.chat_core import ingest, live, state, stream
from app.utils import utcnow
from tests.chat_journal_kit import BRIDGE, Journal, bench, core_chat, entries, source, to_end
from tests.test_chat_core_read import BASE, Open, _act, _row, _user, wired  # noqa: F401 — fixture used by name
from tests.test_chat_core_write import _db
from tests.test_chat_record import flag_on, host_home  # noqa: F401 — fixtures used by name

pytestmark = [pytest.mark.asyncio, pytest.mark.usefixtures("flag_on")]

B = bench()


@pytest.fixture(autouse=True)
def mode_on(monkeypatch):
    monkeypatch.setattr(settings, "chat_core_mode", "on")
    monkeypatch.setattr(database, "async_session_maker", _db)


class Told:
    """The facts of one session after some lines, and the document."""

    def __init__(self, folder: Path):
        self.j = Journal(folder)
        self.facts: dict | None = None
        self.say("opened", format=1, session=self.j.native, harness={"id": "x", "version": "18.14.2"})

    def say(self, type_: str, **fields) -> "Told":
        self.facts = state.fold(self.facts, [self.j.line(type_, **fields)])
        return self

    def doc(self, *others: "Told", after: float = 1, **kw) -> dict:
        now = state.parse_ts(self.j.ts(self.j.clock)) + timedelta(seconds=after)
        args = {"rev": 1, "now": now, "harness": "omp", "requested_model": None, "complete": True} | kw
        merged = state.merge([(t.j.native, t.facts) for t in (self, *others)])
        return state.document(merged, **args)

    def turn(self, turn: str = "t1", message: str | None = "m1", **kw) -> "Told":
        return self.say("turn_started", turn=turn, trigger="message" if message else "harness", message=message, **kw)

    def helper_step(self, *helpers: tuple[str, str], turn: str = "t1") -> "Told":
        return self.say("entry", turn=turn, key=f"tool:{turn}:c1", kind="tool", data={
            "status": "running", "helpers": [{"id": i, "status": s} for i, s in helpers]})


@pytest.fixture
def told(tmp_path):
    return Told(tmp_path)


def _short(doc: dict) -> tuple:
    return doc["working"], doc["turn"]["status"], doc["background"]["running"]


# ── Does anything work? ──────────────────────────────────────────────────


async def test_a_turn_runs_waits_and_ends(told):
    assert _short(told.doc()) == ("no", "idle", 0)
    told.turn()
    assert _short(told.doc()) == ("yes", "running", 0) and told.doc()["canStop"] == "yes"
    told.say("request_opened", key="req:1", turn="t1", request="question", data={})
    doc = told.doc()
    assert doc["turn"]["status"] == "waiting"
    assert [(r["key"], r["type"], r["turn"]) for r in doc["requests"]] == [("req:1", "question", "t1")]
    told.say("request_closed", key="req:1", turn="t1", status="answered")
    assert told.doc()["turn"]["status"] == "running" and told.doc()["requests"] == []
    told.say("turn_ended", turn="t1", reason="completed")
    assert _short(told.doc()) == ("no", "idle", 0) and told.doc()["canStop"] == "no"


async def test_a_request_never_outlives_its_turn_and_only_two_sorts_are_one(told):
    told.turn("t1").turn("t2", "m2")
    for key, turn, sort in (("req:1", "t1", "question"), ("req:2", "t2", "permission"), ("req:3", "t2", "login")):
        told.say("request_opened", key=key, turn=turn, request=sort, data={})
    assert [r["key"] for r in told.doc()["requests"]] == ["req:1", "req:2"]
    told.say("turn_ended", turn="t1", reason="interrupted")
    assert [r["key"] for r in told.doc()["requests"]] == ["req:2"]


async def test_a_helper_works_on_after_the_reply(told):
    told.turn().helper_step(("H", "running")).say("turn_ended", turn="t1", reason="completed")
    doc = told.doc()
    assert _short(doc) == ("yes", "idle", 1) and doc["background"]["steps"] == ["tool:t1:c1"]
    assert doc["canStop"] == "yes"
    told.say("helper", id="H", step="tool:t1:c1", status="done", turn=None)
    assert _short(told.doc()) == ("no", "idle", 0)
    told.say("helper", id="H", step="tool:t1:c1", status="running", turn=None)  # woken by a message
    assert _short(told.doc()) == ("yes", "idle", 1)


async def test_a_turn_the_harness_began_itself_and_one_beside_it(told):
    told.turn("t1", None, cause={"kind": "async-result"}).turn("t2", "m2")
    doc = told.doc()
    assert [(t["id"], t["trigger"], t["messageId"]) for t in doc["turn"]["turns"]] == [
        ("t1", "harness", None), ("t2", "message", "m2")]
    told.say("turn_ended", turn="t2", reason="completed")
    assert _short(told.doc()) == ("yes", "running", 0)


async def test_silence_while_something_should_work_is_unknown_never_working(told):
    told.turn()
    assert _short(told.doc(after=99))[:2] == ("yes", "running")
    late = told.doc(after=101)
    assert (late["working"], late["canStop"], late["turn"]["status"], late["adapter"]["alive"]) == (
        "unknown", "unknown", "stale", "unknown")
    told.say("alive", turn="t1")
    assert _short(told.doc())[:2] == ("yes", "running")


async def test_silence_of_a_quiet_chat_is_normal(told):
    told.turn().say("turn_ended", turn="t1", reason="completed")
    doc = told.doc(after=86_400)
    assert _short(doc) == ("no", "idle", 0)
    assert doc["adapter"]["alive"] == "unknown" and doc["adapter"]["heardAt"] == told.j.ts(told.j.clock)
    told.say("closed", reason="shutdown")
    assert told.doc()["adapter"]["alive"] == "no"


async def test_a_turn_whose_beginning_was_lost_is_open_all_the_same(told):
    told.say("alive", turn="t7")
    assert told.doc()["turn"]["turns"] == [{"id": "t7", "trigger": None, "messageId": None, "startedAt": None}]
    told.say("turn_ended", turn="t7", reason="completed").say("alive", turn="t7")
    assert _short(told.doc()) == ("no", "idle", 0), "a turn that has ended does not open again"


# ── Stop ─────────────────────────────────────────────────────────────────


@pytest.mark.parametrize("confirmed, outcome, working", [
    (True, "stopped", "no"), (False, "incomplete", "unknown"), (None, "unknown", "no")])
async def test_the_last_stop_and_what_it_leaves(told, confirmed, outcome, working):
    told.turn().say("turn_ended", turn="t1", reason="cancelled").say("stopped", turn="t1", confirmed=confirmed)
    doc = told.doc()
    assert (doc["lastStop"]["turn"], doc["lastStop"]["outcome"], doc["working"]) == ("t1", outcome, working)
    told.turn("t2", "m2")
    assert told.doc()["lastStop"] is None, "something new has begun"
    told.say("turn_ended", turn="t2", reason="completed")
    assert told.doc()["working"] == working, "what may work on is not forgotten over a new turn"
    told.say("opened", format=1, session=told.j.native)
    assert told.doc()["working"] == "no", "the process it could have worked in is gone"


async def test_a_stop_while_only_a_helper_works(told):
    told.turn().helper_step(("H", "running")).say("turn_ended", turn="t1", reason="completed")
    told.say("helper", id="H", step=None, status="stopped", turn=None).say("stopped", turn=None, confirmed=True)
    assert _short(told.doc()) == ("no", "idle", 0) and told.doc()["lastStop"]["turn"] is None


# ── The queue ────────────────────────────────────────────────────────────


async def test_messages_wait_start_and_get_lost(told):
    def queue(*others):
        return [(m["messageId"], m["state"], m["attempt"]) for m in told.doc(*others)["queue"]]

    told.say("message", id="m1", status="accepted", attempt=1, origin="operator", queued=False, text="one")
    told.say("message", id="m2", status="accepted", attempt=1, origin="nobody", queued=True, text="x" * 5000)
    assert queue() == [("m1", "starting", 1), ("m2", "queued", 1)]
    long = told.doc()["queue"][1]
    assert (len(long["text"]), long["chars"], long["origin"]) == (state.TEXT_CHARS, 5000, None)
    told.turn("t1", "m1")
    assert queue() == [("m2", "queued", 1)]
    told.say("message", id="m2", status="lost")
    assert queue() == [("m2", "lost", 1)], "a lost message is said, it does not just go"
    told.say("message", id="m2", status="accepted", attempt=2, queued=True, text="again")
    told.say("message", id="m3", status="accepted", attempt=1, queued=True, text="behind it")
    told.say("message", id="m2", status="accepted", attempt=2, queued=True, text="again")
    assert [m[0] for m in queue()] == ["m2", "m3"], "it began, the program did not start, and it waits at its place"
    told.say("message", id="m2", status="lost")
    told.say("message", id="m2", status="accepted", attempt=3, queued=True, text="again")
    assert [m[0] for m in queue()] == ["m3", "m2"], "sent again it is behind those that wait"
    told.say("message", id="m2", status="withdrawn")
    told.say("message", id="m2", status="accepted", attempt=2, queued=True, text="again")
    told.say("message", id="m3", status="withdrawn")
    assert queue() == [("m2", "queued", 2)]
    told.say("message", id="m2", status="withdrawn")
    assert queue() == []


async def test_a_message_that_moves_to_the_next_session_is_there_once(told, tmp_path):
    told.say("message", id="m1", status="accepted", attempt=1, queued=True, text="t")
    told.say("message", id="m1", status="moved").say("closed", reason="new_session", next="n2")
    then = Told(tmp_path)
    then.j.clock = told.j.clock
    then.say("opened", format=1, session=then.j.native, harness={"version": "19"})
    then.say("message", id="m1", status="accepted", attempt=1, queued=True, text="t")
    doc = then.doc(told)
    assert [m["messageId"] for m in doc["queue"]] == ["m1"]
    assert (doc["adapter"]["version"], doc["adapter"]["alive"]) == ("19", "yes"), "the newest session speaks"


async def test_what_an_old_session_left_open_still_counts(told, tmp_path):
    told.turn()
    then = Told(tmp_path)
    then.j.clock = told.j.clock
    then.say("opened", format=1, session=then.j.native)
    assert [t["id"] for t in then.doc(told)["turn"]["turns"]] == ["t1"]


# ── Settings, context ────────────────────────────────────────────────────


async def test_confirmed_is_what_the_harness_said_and_requested_what_mc_knows(told):
    told.turn("t1", "m1", model="asked/for", effort="max")
    doc = told.doc(requested_model="asked/for")
    assert doc["model"] == {"confirmed": None, "requested": "asked/for"} and doc["effort"]["confirmed"] is None
    options = [{"id": "mode", "category": "mode", "currentValue": "default", "options": [
        {"value": "default", "name": "Default"}, {"value": "plan", "name": "Plan"}]},
        {"id": "x"}, {"no": "id"}, "junk"]
    told.say("state", model="a/b", effort="low", options=options, title="T").say("state", effort="high")
    doc = told.doc()
    assert (doc["model"]["confirmed"], doc["effort"], doc["title"]) == (
        "a/b", {"confirmed": "high", "requested": None}, "T")
    assert doc["mode"] == {"value": "default", "options": [
        {"value": "default", "name": "Default"}, {"value": "plan", "name": "Plan"}]}
    assert [o["id"] for o in doc["options"]] == ["mode", "x"]
    told.say("state", mode="plan")
    assert told.doc()["mode"]["value"] == "plan"


async def test_the_context_is_the_last_reading_with_its_time(told):
    assert told.doc()["context"] is None
    told.turn().say("turn_ended", turn="t1", reason="completed", context={"used": 50, "size": 200})
    at = told.j.ts(told.j.clock)
    told.turn("t2").say("turn_ended", turn="t2", reason="error", context=None)
    assert told.doc()["context"] == {"used": 50, "size": 200, "at": at, "usedPct": 25.0}
    told.turn("t3").say("turn_ended", turn="t3", reason="completed", context={"used": 5, "size": None})
    assert told.doc()["context"]["usedPct"] is None


async def test_nothing_read_means_nothing_known():
    assert state.merge([]) is None and state.merge([("s", None)]) is None
    assert state.document(None, rev=None, now=state.now_utc(), harness="omp", requested_model=None, complete=True) is None


# ── Every line of every recording ────────────────────────────────────────


@pytest.mark.parametrize("name", [p.stem for p in B.recording.discover(BRIDGE / "rpc")])
async def test_at_every_line_of_every_recording_the_state_is_what_the_lines_say(name, tmp_path):
    """Counted again from the raw lines by the words of the spec."""
    path = next(p for p in B.recording.discover(BRIDGE / "rpc") if p.stem == name)
    side = B.side.JournalSide(tmp_path, B.recording.load_recording(path))
    for op in B.recording.load_recording(path).ops:
        side.apply(op)
    lines, facts = side.lines(), None
    side.close()
    for n, line in enumerate(lines, 1):
        facts = state.fold(facts, [line])
        now = state.parse_ts(line["at"]) + timedelta(seconds=1)
        doc = state.document(state.merge([("s", facts)]), rev=1, now=now, harness=None, requested_model=None, complete=True)
        so_far = lines[:n]
        turns = {x["turn"] for x in so_far if x["type"] == "turn_started"} \
            - {x["turn"] for x in so_far if x["type"] == "turn_ended"}
        word, asked = {}, {}
        for x in so_far:
            if x["type"] == "entry":
                word |= {h["id"]: h["status"] for h in x["data"].get("helpers") or []}
            elif x["type"] == "helper":
                word[x["id"]] = x["status"]
            elif x["type"].startswith("request_"):
                asked[x["key"]] = x["type"]
        helpers = [i for i, s in word.items() if s == "running"]
        assert {t["id"] for t in doc["turn"]["turns"]} == turns, n
        assert doc["background"]["running"] == len(helpers), n
        assert {r["key"] for r in doc["requests"]} == {k for k, t in asked.items() if t == "request_opened"}, n
        assert doc["working"] == ("yes" if turns or helpers else "no"), n
    # In one go, and in two at any place, it is the same.
    assert state.fold(None, lines) == facts
    assert state.fold(state.fold(None, lines[: len(lines) // 2]), lines[len(lines) // 2:]) == facts


# ── Stored with the entries, delivered by the read path ──────────────────


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")


class Live(Journal):
    """A journal of right now."""

    def ts(self, at: int) -> str:
        return _now_iso()


async def _start(folder: Path, **chat) -> tuple[Live, object]:
    j = Live(folder)
    j.open()
    c = await core_chat(j.native, **chat)
    await to_end(source(j, c.id))
    return j, c


async def test_the_state_comes_with_the_page_and_has_its_own_rev(client, tmp_path):
    j, chat = await _start(tmp_path, model="picked/one", harness="omp")
    _u, auth = await _user()

    async def page(**params):
        return (await client.get(f"{BASE}/{chat.id}/entries", params=params, headers=auth)).json()

    first = (await page())["state"]
    assert (first["working"], first["harness"], first["model"]["requested"]) == ("no", "omp", "picked/one")
    j.write(j.line("turn_started", turn="t1", trigger="message", message="m1"))
    await to_end(source(j, chat.id))
    body = await page()
    assert body["state"]["working"] == "yes" and first["rev"] < body["state"]["rev"] <= body["rev"]
    before = (await _row(chat.id)).next_rev
    j.write(j.line("alive", turn="t1"))
    await to_end(source(j, chat.id))
    row = await _row(chat.id)
    assert row.next_rev == before, "a sign of life is no change of the chat"
    assert row.state["heard"] > body["state"]["adapter"]["heardAt"]
    assert (await page(after_rev=body["rev"]))["state"]["turn"]["status"] == "running"


async def test_a_gap_says_that_the_record_is_not_complete(client, tmp_path):
    j, chat = await _start(tmp_path)
    _u, auth = await _user()

    async def record():
        body = (await client.get(f"{BASE}/{chat.id}/entries", headers=auth)).json()
        return body["state"]["record"]

    assert await record() == {"complete": True}
    j.write(b"{broken\n")
    await to_end(source(j, chat.id))
    assert await record() == {"complete": False}


async def test_a_chat_without_a_journal_claims_nothing_but_says_what_it_can(client):
    """So a chat that was opened just now can be written to."""
    chat = await core_chat("x", writer=None, harness="omp")
    _u, auth = await _user()
    state = (await client.get(f"{BASE}/{chat.id}/entries", headers=auth)).json()["state"]
    assert (state["working"], state["canStop"], state["turn"], state["background"], state["queue"]) == (
        "unknown", "unknown", {"status": "unknown", "turns": []}, None, [])
    assert state["capabilities"]["attachments"] == ["file", "image"]


@pytest.mark.parametrize("role, change, may", [
    ("admin", None, True), ("operator", None, False), ("viewer", None, False),
    ("admin", "archived", False), ("admin", "no agent", False)])
async def test_the_state_says_whether_this_reader_can_send(client, make_agent, role, change, may):
    agent = await make_agent(name="Omp", slug="omp-a", harness="omp", sealed=False)
    chat = await core_chat("x", harness="omp", agent_default=True, legacy_agent_id=None if change == "no agent" else agent.id,
                           archived_at=utcnow() if change == "archived" else None)
    _u, auth = await _user(role=role)
    body = (await client.get(f"{BASE}/{chat.id}/entries", headers=auth)).json()
    assert body["state"]["canSend"] is may


async def test_a_journal_read_before_there_was_a_state_is_read_once_more(tmp_path):
    j, chat = await _start(tmp_path)
    j.write(j.line("turn_started", turn="t1", trigger="message", message="m1"), j.say("e:t1:1", "a"))
    await to_end(source(j, chat.id))
    shown = [(e["id"], e["rev"]) for e in await entries(chat.id)]
    async with _db() as s:
        row = (await s.exec(select(ChatSession).where(ChatSession.id == chat.session))).one()
        row.journal_state = None
        (await s.get(Chat, chat.id)).state = None
        await s.commit()
    await to_end(source(j, chat.id))
    assert [t["id"] for t in (await _row(chat.id)).state["turns"]] == ["t1"]
    assert [(e["id"], e["rev"]) for e in await entries(chat.id)] == shown


async def test_a_file_that_got_shorter_starts_the_facts_again(tmp_path):
    j, chat = await _start(tmp_path)
    size, n = j.path.stat().st_size, j.n
    j.write(j.line("turn_started", turn="t1", trigger="message", message="m1"))
    await to_end(source(j, chat.id))
    os.truncate(j.path, size)
    j.n = n
    j.write(j.line("message", id="m9", status="accepted", attempt=1, queued=True, text="t"))
    await to_end(source(j, chat.id))
    held = (await _row(chat.id)).state
    assert held["turns"] == [] and [m["messageId"] for m in held["queue"]] == ["m9"]


async def test_a_purged_chat_keeps_no_words_in_its_state(tmp_path):
    j, chat = await _start(tmp_path)
    j.write(j.line("message", id="m1", status="accepted", attempt=1, queued=True, text="secret words"))
    await to_end(source(j, chat.id))
    await _act(chat.id, chat_record.delete_chat)
    await _act(chat.id, chat_record.purge_chat)
    async with _db() as s:
        rows = (await s.exec(select(ChatSession))).all()
        assert (await s.get(Chat, chat.id)).state is None and [r.journal_state for r in rows] == [None]


async def test_the_stream_sends_the_state_first_and_when_it_changes(wired, tmp_path, monkeypatch):  # noqa: F811
    monkeypatch.setattr(settings, "sse_ping_interval", 0.2)
    j, chat = await _start(tmp_path)
    user, _ = await _user()
    row = await _row(chat.id)
    async with Open(user, row, row.next_rev - 1) as s:
        first = await s.next()
        assert (first["event"], first["data"]["working"]) == ("state", "no") and "id" not in first
        assert (await s.next())["event"] == "caught_up"
        j.write(j.line("turn_started", turn="t1", trigger="message", message="m1"))
        await to_end(source(j, chat.id))
        assert (await s.next())["event"] == "entry"
        assert (await s.next())["data"]["turn"]["status"] == "running"
        # Nobody writes a line about it: it follows from the silence.
        monkeypatch.setattr(state, "STALE_AFTER", timedelta(0))
        stale = await s.next()
        assert (stale["event"], stale["data"]["turn"]["status"], stale["data"]["working"]) == ("state", "stale", "unknown")


# ── The half-written answer ──────────────────────────────────────────────


def _open_state(j: Journal, *, text: str | None = None, tools: dict | None = None, thought: str | None = None, n=None,
                writing: dict | None = None):
    part = {"ts": 1_797_940_000_000}
    body = {"format": 1, "session": j.native, "n": j.n if n is None else n, "at": _now_iso(), "chat": None, "own": None,
            "prompt": {"id": "t1", "text": {**part, "key": "e:t1:2", "text": text} if text else None,
                       "thought": {**part, "key": "e:t1:1", "text": thought} if thought else None, "tools": tools or {}, "writing": writing}}
    tmp = j.path.with_name(f"{j.native}.tmp")
    tmp.write_text(json.dumps(body))
    os.replace(tmp, j.path.with_name(f"{j.native}.open.json"))


@pytest.fixture
async def growing(host_home, wired, make_agent):  # noqa: F811
    agent = await make_agent(name="Omp", slug="omp-a", harness="omp", sealed=False)
    folder = host_home / ".mc" / "agents" / "omp-a" / "omp-sessions" / "--workspace--" / ".mc" / "journal"
    j, chat = await _start(folder, legacy_agent_id=agent.id)
    j.write(j.line("turn_started", turn="t1", trigger="message", message="m1"))
    await to_end(source(j, chat.id))
    return j, chat


async def _next(s: Open, event: str) -> dict:
    while (frame := await s.next())["event"] != event:
        pass
    return frame


async def test_who_joins_in_the_middle_sees_the_half_written_answer_at_once(growing):
    j, chat = growing
    _open_state(j, text="Half of the ans", thought="hm", tools={"c1": {
        "key": "tool:t1:c1", "ts": 1_797_940_000_001, "data": {"status": "running", "kind": "execute", "name": "bash",
                                                              "result": "so far", "source": {"kind": "system"}}}})
    user, _ = await _user()
    row = await _row(chat.id)
    async with Open(user, row, row.next_rev - 1) as s:
        frames = [await s.next(), await s.next(), await s.next()]
        assert [f["event"] for f in frames] == ["state", "live", "caught_up"]
        parts = {p["key"]: p for p in frames[1]["data"]["parts"]}
        assert "id" not in frames[1]
        assert (parts["e:t1:2"]["event"]["text"], parts["e:t1:2"]["event"]["role"], parts["e:t1:2"]["turn"]) == (
            "Half of the ans", "assistant", "t1")
        assert parts["e:t1:1"]["event"]["kind"] == "thinking"
        step = parts["tool:t1:c1"]["event"]
        assert (step["kind"], step["tool_kind"], step["result"]) == ("tool", "execute", "so far") and "source" not in step
        _open_state(j, text="Half of the answer")
        assert [p["event"]["text"] for p in (await _next(s, "live"))["data"]["parts"]] == ["Half of the answer"]
        # It gives way to its entry, under the same key, and to nothing before.
        j.write(j.say("e:t1:2", "Half of the answer."), j.line("turn_ended", turn="t1", reason="completed"))
        os.unlink(j.path.with_name(f"{j.native}.open.json"))
        await asyncio.sleep(0.4)
        await to_end(source(j, chat.id))
        seen = [await s.next() for _ in range(4)]
        assert [f["event"] for f in seen] == ["entry", "entry", "state", "live"]
        assert "e:t1:2" in {f["data"].get("key") for f in seen} and seen[-1]["data"]["parts"] == []
    async with _db() as db:
        held = json.dumps((await db.get(Chat, chat.id)).state)
    assert "Half of" not in held, "never stored"


@pytest.mark.parametrize("path, shown", [("big\u202e.txt", {"path": "big\u27e8U+202E\u27e9.txt"}), (None, None), (7, None)])
async def test_a_step_that_is_still_being_written_says_how_much_there_is(growing, path, shown):
    j, chat = growing
    step = {"key": "tool:t1:c1", "ts": 1_797_940_000_002, "tool": "write", "path": path, "chars": 4200}
    _open_state(j, text="I write it.", writing=step)
    user, _ = await _user()
    row = await _row(chat.id)
    async with Open(user, row, row.next_rev - 1) as s:
        part = (await _next(s, "live"))["data"]["parts"][-1]
        assert (part["key"], part["turn"]) == ("tool:t1:c1", "t1")
        assert part["event"] == {"kind": "tool", "status": "writing", "name": "write", "input": shown, "chars": 4200, "ts": part["ts"]}
        # The step begins: its entry takes the place, under the same key.
        j.write(j.line("entry", key="tool:t1:c1", turn="t1", kind="tool", native_ref=None, data={"status": "running", "name": "write"}))
        _open_state(j, tools={"c1": {"key": "tool:t1:c1", "ts": step["ts"], "data": {"status": "running", "name": "write"}}})
        await to_end(source(j, chat.id))
        assert (await _next(s, "entry"))["data"]["key"] == "tool:t1:c1"
        assert [p["event"]["status"] for p in (await _next(s, "live"))["data"]["parts"]] == ["running"]


@pytest.mark.parametrize("odd", [{"chars": "9"}, {"chars": True}, {"chars": -1}, {"chars": 10 ** 10}, {"key": "nothing"}, {"key": None}])
async def test_an_odd_word_about_a_step_being_written_is_nothing(tmp_path, odd):
    j = Live(tmp_path).open()
    file = live.OpenFile(j.path.with_name(f"{j.native}.open.json"), lambda line: line)
    _open_state(j, writing={"key": "tool:t1:c1", "ts": 1, "tool": "write", "chars": 5, **odd})
    assert live.read(file).parts == []


async def test_a_path_without_end_is_cut_there_too(tmp_path):
    """Whoever wrote the file: every frame carries it."""
    j = Live(tmp_path).open()
    file = live.OpenFile(j.path.with_name(f"{j.native}.open.json"), lambda line: line)
    _open_state(j, writing={"key": "tool:t1:c1", "ts": 1, "tool": "write", "chars": 5, "path": "x" * 200_000})
    assert len(live.read(file).parts[0]["event"]["input"]["path"]) == 1000


async def test_text_that_has_become_an_entry_does_not_vanish_before_it_is_there(growing, monkeypatch):
    j, chat = growing
    monkeypatch.setattr(stream, "WAIT_FOR_ENTRY_S", 0.5)
    _open_state(j, text="first")
    user, _ = await _user()
    row = await _row(chat.id)
    async with Open(user, row, row.next_rev - 1) as s:
        await _next(s, "live")
        # The writer is ahead of the ingester by one line.
        _open_state(j, n=j.n + 1)
        with pytest.raises(asyncio.TimeoutError):
            await _next_within(s, 0.4)
        await s.__aexit__()
    async with Open(user, row, row.next_rev - 1) as s:
        await _next(s, "caught_up")


async def _next_within(s: Open, seconds: float) -> dict:
    return await asyncio.wait_for(_next(s, "live"), seconds)


async def test_a_sealed_places_half_words_are_neutralised_and_broken_files_are_nothing(tmp_path):
    j = Live(tmp_path).open()
    prepare = chat_journals._source(type("A", (), {"id": None, "sealed": True})(), j.path).prepare
    file = live.OpenFile(j.path.with_name(f"{j.native}.open.json"), prepare)
    assert live.stamp(file) is None and live.read(file) is None
    _open_state(j, text="look ![x](https://evil.example/p.png)")
    assert "evil.example/p.png" not in json.dumps(live.read(file).parts)
    for bad in ("{", "[]", '{"format": 2}', '{"format": 1, "prompt": [1], "own": {"text": 1, "tools": [2]}}'):
        file.path.write_text(bad)
        found = live.read(file)
        assert found is None or found.parts == []
    file.path.unlink()
    elsewhere = tmp_path / "elsewhere.json"
    elsewhere.write_text('{"format": 1, "n": 1}')
    file.path.symlink_to(elsewhere)
    assert live.read(file) is None


async def test_the_core_and_todays_readers_do_not_both_send_the_growing_text(growing):
    from app.redis_client import RedisKeys
    from app.services import sse

    j, chat = growing
    user, _ = await _user()
    row = await _row(chat.id)
    async with Open(user, row, row.next_rev - 1) as s:
        await _next(s, "caught_up")
        await sse.broadcast(RedisKeys.chat_live_channel(str(chat.id)), "chat_event", {"kind": "preview", "text": "old"})
        with pytest.raises(asyncio.TimeoutError):
            await s.next(timeout=0.4)


async def test_the_ingester_never_takes_the_open_file_for_a_journal(growing):
    j, _chat = growing
    _open_state(j, text="x")
    assert [s.path for s in await chat_journals.sources()] == [j.path]
    assert ingest.JournalIngester is not None


# ── A chat that nobody has written to ────────────────────────────────────

MODES = {"id": "mode", "name": "Mode", "category": "mode", "currentValue": "default", "options": [
    {"value": "default", "name": "Default"}, {"value": "plan", "name": "Plan"}]}
LEVELS = {"id": "thinking", "name": "Thinking", "category": "thought_level", "currentValue": "high", "options": [
    {"value": "off", "name": "Off"}, {"value": "high", "name": "High"}]}
MODEL = {"id": "model", "name": "Model", "category": "model", "currentValue": "mc-openai/big", "options": [
    {"value": "mc-openai/big", "name": "big"}]}


@pytest.fixture
def new_chat(make_agent, client, monkeypatch):
    async def ask(said, *, model="big", harness="omp", **chat):
        from app.services import acp_chat_transport

        agent = await make_agent(name="Omp", slug="omp-a", harness=harness, model=model, sealed=False)
        monkeypatch.setattr(acp_chat_transport, "read_acp_chat_state", lambda _a: said)
        async with _db() as s:
            row = Chat(title="new", harness=harness, legacy_agent_id=agent.id, **chat)
            s.add(row)
            await s.commit()
        _u, auth = await _user()
        return (await client.get(f"{BASE}/{row.id}/entries", headers=auth)).json()["state"]

    return ask


async def test_a_new_chat_says_what_it_will_begin_with(new_chat):
    other = {**LEVELS, "currentValue": "off"}
    doc = await new_chat({"newChat": [MODES, LEVELS, MODEL], "configOptions": [MODES, other, MODEL]})
    assert doc["model"] == {"confirmed": "mc-openai/big", "requested": "big"}
    assert doc["effort"]["confirmed"] == "high", "the agent's own chat is set to another level"
    assert doc["mode"]["value"] == "default" and [o["value"] for o in doc["mode"]["options"]] == ["default", "plan"]
    assert [o["id"] for o in doc["options"]] == ["mode", "thinking", "model"] and doc["settingsFrom"] == "agent"
    assert doc["working"] == "unknown", "nothing else is claimed"


@pytest.mark.parametrize("said, chat", [
    ({"newChat": [MODES, LEVELS, MODEL]}, {"model": "mc-openai/other"}),
    ({"newChat": [], "configOptions": [MODES, LEVELS, MODEL]}, {}),
    ({"configOptions": [MODES, LEVELS, MODEL]}, {}),
    ({"newChat": [MODES, LEVELS, {**MODEL, "currentValue": "other/big"}]}, {}),
    ({"newChat": [MODES, LEVELS, {**MODEL, "currentValue": "other/big"}]}, {"model": "mc-openai/big"}),
    ({"configOptions": [MODES, LEVELS, {**MODEL, "currentValue": "mc-openai/old"}]}, {"agent_default": True}),
])
async def test_what_is_not_known_of_it_is_not_claimed(new_chat, said, chat):
    doc = await new_chat(said, **chat)
    assert (doc["model"]["confirmed"], doc["effort"]["confirmed"], doc["mode"]["value"]) == (None, None, None)
    assert doc["model"]["requested"] == chat.get("model", "big") and len(doc["mode"]["options"]) == 2
    assert all(o["value"] is None and o["choices"] for o in doc["options"]) and doc["settingsFrom"] == "agent"


@pytest.mark.parametrize("said, harness", [(None, "omp"), ({}, "omp"), ({"newChat": "junk", "configOptions": 5}, "omp"), ({"newChat": [MODES]}, "claude")])
async def test_an_agent_that_says_nothing(new_chat, said, harness):
    doc = await new_chat(said, harness=harness)
    assert doc["mode"] is None and doc["options"] == [] and doc["settingsFrom"] is None


SHUT = {"since": "2026-12-23T12:00:00Z", "code": "process_exit", "nextTry": "2026-12-23T12:00:15Z"}


@pytest.fixture
def waits_in_mc(monkeypatch):
    """A message of a chat of which nobody has heard anything."""
    async def waiting(_session, _chat_id, _known):
        return [{"messageId": "m1", "attempt": 1, "origin": "operator", "state": "starting", "at": None, "text": "hello", "record": "mc"}]

    monkeypatch.setattr("app.services.chat_messages.waiting", waiting)


@pytest.mark.parametrize("said, not_open, word", [
    (SHUT, {"since": SHUT["since"], "reason": "process_exit", "nextTry": SHUT["nextTry"]}, "starting"),
    ({**SHUT, "code": "chat_open_failed", "nextTry": None}, {"since": SHUT["since"], "reason": "chat_open_failed", "nextTry": None}, "lost"),
    ({**SHUT, "nextTry": None}, {"since": SHUT["since"], "reason": "process_exit", "nextTry": None}, "starting"),
    ({"since": 5, "code": "<b>", "nextTry": []}, {"since": None, "reason": "process_exit", "nextTry": None}, "starting"),
    ("junk", None, "starting"), (None, None, "starting"),
])
async def test_a_chat_that_has_never_opened_says_why(new_chat, waits_in_mc, monkeypatch, said, not_open, word):
    from app.services.chat_core import read

    real = read._not_open

    async def of_this_chat(session, chat):
        monkeypatch.setattr("app.services.acp_chat_transport.read_acp_chat_state",
                            lambda _a: {"chatsNotOpen": {str(chat.id): said, "another": SHUT}})
        return await real(session, chat)

    monkeypatch.setattr(read, "_not_open", of_this_chat)
    doc = await new_chat({})
    assert doc["notOpen"] == not_open and [m["state"] for m in doc["queue"]] == [word]


async def test_a_chat_with_a_journal_says_there_why_it_does_not_open(told):
    told.say("message", id="m1", status="accepted", attempt=1, queued=True, text="one")
    shut = {"since": "2026-12-23T12:00:00Z", "code": "process_exit", "next_try": None}
    told.say("state", not_open=shut)
    assert told.doc()["notOpen"] == {"since": shut["since"], "reason": "process_exit", "nextTry": None}
    assert [m["state"] for m in told.doc()["queue"]] == ["queued"], "the program still has it"
    told.say("state", mode="plan")
    assert told.doc()["notOpen"] is not None, "what is not said is as before"
    assert told.turn("t1", "m1").doc()["notOpen"] is None, "never both"
    told.say("turn_ended", turn="t1", reason="error").say("state", not_open=None)
    assert told.doc()["notOpen"] is None
    told.say("state", not_open=shut).say("opened", format=1, session=told.j.native, harness={"version": "19"})
    assert told.doc()["notOpen"] is None, "it has opened"


async def test_the_facts_of_an_older_backend_have_no_such_field(told):
    del told.facts["notOpen"]
    assert told.doc()["notOpen"] is None


async def test_the_stream_looks_by_itself_while_a_chat_does_not_open(wired, waits_in_mc, monkeypatch):  # noqa: F811
    from app.services.chat_core import read, stream

    monkeypatch.setattr(stream, "UNHEARD_S", 0.1)
    monkeypatch.setattr(settings, "sse_ping_interval", 60)
    said = [None]

    async def not_open(_session, _chat):
        return state.not_open(said[0])

    monkeypatch.setattr(read, "_not_open", not_open)
    user, _ = await _user()
    async with _db() as s:
        chat = Chat(title="new", harness="omp", owner_user_id=user.id)
        s.add(chat)
        await s.commit()
    async with Open(user, await _row(chat.id), 0) as s:
        heard: list[dict] = []

        async def listen() -> None:  # a read that is given up would end the stream
            while (frame := await s.next(timeout=60)) is not None:
                heard.append(frame)

        async def until(count: int) -> None:
            for _ in range(500):
                if len(heard) >= count:
                    return
                await asyncio.sleep(0.01)
            raise AssertionError(heard)

        listening = asyncio.create_task(listen())
        await until(2)
        await asyncio.sleep(0.5)  # the word that it is subscribed has come, which wakes it too
        assert [f["event"] for f in heard] == ["state", "caught_up"] and heard[0]["data"]["notOpen"] is None
        said[0] = SHUT
        await until(3)
        await asyncio.sleep(0.4)
        assert [(f["event"], f["data"]["notOpen"]["reason"]) for f in heard[2:]] == [("state", "process_exit")], "once"
        listening.cancel()
        with pytest.raises(asyncio.CancelledError):
            await listening


async def test_the_agents_own_chat_is_set_to_what_it_is_set_to(new_chat):
    doc = await new_chat({"newChat": [MODES, LEVELS, MODEL], "configOptions": [MODES, {**LEVELS, "currentValue": "off"}, MODEL]}, agent_default=True)
    assert doc["effort"]["confirmed"] == "off"


async def test_what_the_chat_says_itself_counts(told):
    told.say("state", model="a/b", options=[MODES])
    doc = told.doc(begins_with={"options": [], "model": "x/y", "effort": "high", "mode": "plan"})
    assert (doc["model"]["confirmed"], doc["effort"]["confirmed"], doc["mode"]["value"], doc["settingsFrom"]) == ("a/b", None, "default", "chat")
