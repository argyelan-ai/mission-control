"""An answer is for the question the operator saw: the view sends back the
fingerprint it had with it (``docs/specs/chat-commands.md``)."""
from __future__ import annotations


import asyncio
from types import SimpleNamespace

import pytest
from sqlalchemy.exc import OperationalError
from sqlmodel import select

from app.models.agent import Agent
from app.models.chat_record import Chat, ChatSentAnswer, ChatSession
from app.services import chat_messages, chat_record
from app.services.chat_core import write
from app.utils import utcnow
from tests.chat_journal_kit import core_chat, entries, source, to_end
from tests.test_chat_core_answers import KEEP, WIPE
from tests.test_chat_core_read import _user
from tests.test_chat_core_words import Now, core_on  # noqa: F401 — fixture used by name
from tests.test_chat_core_write import _db
from tests.test_chat_messages import BASE, _no, daemon  # noqa: F401 — fixture used by name
from tests.test_chat_record import flag_on, host_home  # noqa: F401 — fixtures used by name

pytestmark = [pytest.mark.asyncio, pytest.mark.usefixtures("flag_on", "host_home", "core_on")]

KEY = "req:el-0123456789ab"
CHANGED = _no(409, "question_changed")


@pytest.fixture
async def ask(make_agent, client, daemon, tmp_path):  # noqa: F811
    agent = await make_agent(name="Omp", slug="omp-a", harness="omp", sealed=False)
    _u, auth = await _user(role="admin")
    j = Now(tmp_path)
    j.open()
    chat = await core_chat(j.native, harness="omp", legacy_agent_id=agent.id, agent_default=True)
    taken = []

    async def answer(*a):
        taken.append(a)
        return {"ok": True, "status": "answered"}

    daemon.answer = answer

    class Ask:
        id, session, journal, answers = chat.id, chat.session, j, taken

        async def feed(self, *lines) -> str:
            for line in lines:
                j.write(line)
            await to_end(source(j, self.id))
            return (await self.shown())["fingerprint"]

        async def feed_only(self, *lines) -> None:
            for line in lines:
                j.write(line)
            await to_end(source(j, self.id))

        async def shown(self) -> dict:
            return next(e["event"] for e in await entries(self.id) if e["key"] == KEY)

        def opened(self, data=KEEP, **more):
            return j.line("request_opened", key=KEY, turn="t1", request="question", data=data, **more)

        async def answer(self, seen=None):
            body = {"action": "accept", "content": {"q": "Yes"}} | ({} if seen is None else {"question": seen})
            got = await client.post(f"{BASE}/{self.id}/requests/{KEY}/answer", headers=auth, json=body)
            return got.status_code, got.json()

    return Ask()


async def _answers() -> list[ChatSentAnswer]:
    async with _db() as s:
        return list((await s.exec(select(ChatSentAnswer))).all())


async def test_the_question_that_was_seen_is_answered(ask):
    seen = await ask.feed(ask.opened())
    assert await ask.answer(seen) == (200, {}) and len(ask.answers) == 1
    (row,) = await _answers()
    assert (row.asked, row.checked) == ({"type": "question", **KEEP}, True)
    await ask.feed(ask.journal.line("request_closed", key=KEY, turn="t1", status="answered", answer={"q": "Yes"}))
    said = await ask.shown()
    assert said["record"] == "mc" and "question_unchecked" not in said


@pytest.mark.parametrize("other", [
    WIPE, KEEP | {"schema": {"type": "object", "properties": {"q": {"type": "string", "enum": ["Yes"]}}}}])
async def test_another_question_or_other_choices_are_not_answered(ask, other):
    seen = await ask.feed(ask.opened())
    now = await ask.feed(ask.opened(other))
    assert now != seen and await ask.answer(seen) == CHANGED
    assert ask.answers == [] and await _answers() == [], "the agent was not asked, nothing is stored"
    assert await ask.answer(now) == (200, {}), "seen again, it can be answered"


async def test_a_heading_that_only_counts_is_said_and_is_no_part_of_the_question(ask):
    seen = await ask.feed(ask.opened())
    assert "counted" not in await ask.shown()
    assert await ask.feed(ask.opened(KEEP | {"counted": True})) == seen
    assert (await ask.shown())["counted"] is True and await ask.answer(seen) == (200, {})
    await ask.feed(ask.opened(KEEP | {"counted": "yes"}))
    assert (await ask.shown()).get("counted") is None


async def test_which_step_asks_is_no_part_of_the_question(ask):
    """An older daemon wrote no ``call``; the same journal is read by both."""
    seen = await ask.feed(ask.opened())
    now = await ask.feed(ask.opened(KEEP | {"call": "call_1"}))
    assert now == seen and (await ask.shown())["call"] == "call_1"
    assert await ask.answer(seen) == (200, {}) and len(ask.answers) == 1
    await ask.feed(ask.opened(KEEP | {"call": "call_2"}),
                   ask.journal.line("request_closed", key=KEY, turn="t1", status="answered", answer={"q": "Yes"}))
    said = await ask.shown()
    assert "differs" not in said and said["record"] == "mc"


async def test_a_change_elsewhere_in_the_entry_does_not_refuse(ask):
    seen = await ask.feed(ask.opened())
    now = await ask.feed(ask.journal.line("ref", turn="t1", keys=[KEY], native_ref="n1", role="assistant"), ask.opened())
    assert now == seen and await ask.answer(seen) == (200, {})


async def test_there_and_back_is_the_question_that_was_seen(ask):
    seen = await ask.feed(ask.opened())
    await ask.feed(ask.opened(WIPE))
    assert await ask.feed(ask.opened()) == seen and await ask.answer(seen) == (200, {})


async def test_the_place_cannot_write_the_fingerprint(ask):
    true = await ask.feed(ask.opened())
    assert await ask.feed(ask.opened(WIPE | {"fingerprint": true})) != true
    assert await ask.answer(true) == CHANGED


@pytest.mark.parametrize("seen", ["", "x", "0" * 32])
async def test_an_entry_that_is_not_there_or_a_made_up_fingerprint(ask, seen):
    assert await ask.answer(seen) == (409, {"detail": {"reason": "question_gone"}})
    await ask.feed(ask.opened())
    assert await ask.answer(seen) == CHANGED and ask.answers == []


async def test_a_view_that_sends_nothing_is_answered_and_it_says_so(ask):
    """Today's view: it does not say which question it showed."""
    await ask.feed(ask.opened())
    assert await ask.answer() == (200, {})
    assert [r.checked for r in await _answers()] == [False]
    await ask.feed(ask.journal.line("request_closed", key=KEY, turn="t1", status="answered", answer={"q": "Yes"}))
    said = await ask.shown()
    assert (said["record"], said["question_unchecked"]) == ("mc", True) and "question_unproven" not in said


@pytest.mark.parametrize("moved", [True, False])
async def test_the_question_keeps_its_fingerprint_when_the_session_moves(ask, moved):
    """Into another chat of the core. A chat that nobody has moved gets the
    session back for today's writers: the core's question is not there any
    more, so nothing is answered in its name."""
    seen = await ask.feed(ask.opened())
    async with _db() as s:
        old = await s.get(Chat, ask.id)
        agent_id, old.agent_default, old.legacy_agent_id = old.legacy_agent_id, False, None
        s.add(old)
        await s.flush()
        target = Chat(title="b", harness="omp", legacy_agent_id=agent_id, agent_default=True,
                      core_since=utcnow() if moved else None)
        s.add(target)
        await s.flush()
        await chat_record._move_session(s, await s.get(ChatSession, ask.session), target)
        await s.commit()
        ask.id = target.id
    assert await ask.answer(seen) == ((200, {}) if moved else _no(409, "question_gone")), "nobody has exchanged it"
    assert len(ask.answers) == (1 if moved else 0)


async def test_what_cannot_be_checked_is_not_answered(ask, monkeypatch):
    seen = await ask.feed(ask.opened())

    async def gone(*_a):
        raise OperationalError("x", {}, Exception("gone"))

    monkeypatch.setattr(write, "lock_chat", gone)
    assert await ask.answer(seen) == _no(503, "not_stored") and ask.answers == []


async def test_a_check_that_takes_too_long_sends_and_stores_nothing(ask, monkeypatch):
    seen = await ask.feed(ask.opened())
    gate, real = asyncio.Event(), chat_messages._keep_with_question

    async def hangs(*a):
        await gate.wait()
        await real(*a)

    monkeypatch.setattr(chat_messages, "_keep_with_question", hangs)
    monkeypatch.setattr(chat_messages, "KEEP_S", 0.05)
    assert await ask.answer(seen) == _no(503, "not_stored")
    gate.set()
    while chat_messages.LATER:
        await asyncio.gather(*chat_messages.LATER)
    assert ask.answers == [] and await _answers() == []


@pytest.mark.postgres
async def test_the_question_is_checked_and_stored_in_one_step(ask):
    """A new question that arrives at this moment waits for the chat's lock."""
    seen = await ask.feed(ask.opened())
    async with _db() as s:
        await write.lock_chat(s, ask.id)
        answering = asyncio.create_task(ask.answer(seen))
        await asyncio.sleep(0.3)
        assert not answering.done() and ask.answers == [], "it waits for whoever writes the chat"
        await s.rollback()
    assert await asyncio.wait_for(answering, 5) == (200, {})


async def test_with_the_core_off_the_check_is_done_and_nothing_is_stored(ask, monkeypatch):
    from app.config import settings

    seen = await ask.feed(ask.opened())
    monkeypatch.setattr(settings, "chat_core_mode", "off")
    assert await ask.answer("0" * 32) == CHANGED and await ask.answer(seen) == (200, {})
    assert await _answers() == []



# ── A permission ─────────────────────────────────────────────────────────

PERM = "req:perm:t1:call_1"
ALLOW = {"title": "$ rm -r build", "tool_kind": "execute", "call": "call_1", "input": {"command": "rm -r build"}, "choices": [
    {"id": "allow_once", "name": "Allow once", "kind": "allow_once"}, {"id": "forever", "name": "Just once", "kind": "allow_always"},
    {"id": "reject_once", "name": "Reject", "kind": "reject_once"}]}


@pytest.fixture
def permit(ask, client):
    async def opened(data=ALLOW, **more) -> str:
        ask.journal.write(ask.journal.line("request_opened", key=PERM, turn="t1", request="permission", data=data, **more))
        await to_end(source(ask.journal, ask.id))
        return (await shown())["fingerprint"]

    async def shown() -> dict:
        return next(e["event"] for e in await entries(ask.id) if e["key"] == PERM)

    async def answer(seen, action="accept", choice="allow_once"):
        _u, auth = await _user(role="admin")
        got = await client.post(f"{BASE}/{ask.id}/requests/{PERM}/answer", headers=auth, json={
            "action": action, "content": {"choice": choice}, **({"question": seen} if seen else {})})
        return got.status_code, got.json()

    return SimpleNamespace(opened=opened, shown=shown, answer=answer, asked=ask)


async def test_a_permission_is_answered_with_one_of_its_choices(permit):
    seen = await permit.opened()
    assert await permit.answer(seen) == (200, {})
    assert permit.asked.answers == [("perm:t1:call_1", "accept", {"choice": "allow_once"})]
    ask = permit.asked
    await ask.feed_only(ask.journal.line("request_closed", key=PERM, turn="t1", status="answered", answer={"choice": "allow_once"}))
    said = await permit.shown()
    assert (said["status"], said["answer"], said["record"]) == ("answered", {"choice": "allow_once"}, "mc") and "differs" not in said


async def test_without_what_was_seen_nothing_is_allowed(permit):
    await permit.opened()
    assert await permit.answer(None) == CHANGED and permit.asked.answers == [] and await _answers() == []


@pytest.mark.parametrize("other", [
    {"title": "$ rm -r /"}, {"input": {"command": "rm -r /"}}, {"tool_kind": "edit"}, {"call": "call_2"},
    {"choices": [{"id": "allow_once", "name": "Allow once", "kind": "allow_always"}]}, {"choices": ALLOW["choices"][:2]}])
async def test_another_command_or_other_choices_are_not_allowed(permit, other):
    seen = await permit.opened()
    assert await permit.opened(ALLOW | other) != seen
    assert await permit.answer(seen) == CHANGED and permit.asked.answers == []


async def test_what_counts_for_more_than_once_is_named_whatever_it_is_called(permit):
    await permit.opened()
    assert [(c["id"], c.get("lasts")) for c in (await permit.shown())["choices"]] == [
        ("allow_once", None), ("forever", True), ("reject_once", None)]


@pytest.mark.parametrize("reason", ["turn_ended", "stopped", "timeout", "restarted", "agent_gone"])
async def test_no_answer_is_never_a_yes_and_the_entry_says_why(permit, reason):
    seen = await permit.opened()
    ask = permit.asked
    await ask.feed_only(ask.journal.line("request_closed", key=PERM, turn="t1", status="expired", answer=None, reason=reason))
    said = await permit.shown()
    assert (said["status"], said["answer"], said["reason"]) == ("expired", None, reason)
    assert (await permit.answer(seen))[0] in (200, 409)


async def test_the_journal_says_yes_and_nobody_has_said_it(permit):
    """The place writes its journal itself."""
    await permit.opened()
    ask = permit.asked
    await ask.feed_only(ask.journal.line("request_closed", key=PERM, turn="t1", status="answered", answer={"choice": "forever"}))
    assert (await permit.shown())["record"] == "none"


async def _today(permit, client, body) -> tuple[int, dict]:
    async with _db() as s:
        agent = (await s.get(Chat, permit.asked.id)).legacy_agent_id
    _u, auth = await _user(role="admin")
    got = await client.post(f"/api/v1/agents/{agent}/chat/elicitation/{PERM[4:]}", headers=auth, json=body)
    return got.status_code, got.json()


async def test_todays_card_has_the_same_fingerprint_and_needs_it_too(permit, client):
    from app.services.omp_chat import _elicitation_event

    yes = {"action": "accept", "content": {"choice": "allow_once"}}
    seen = await permit.opened()
    card = _elicitation_event({"data": {
        "elicitationId": PERM[4:], "message": "$ rm -r build", "permission": True, **ALLOW,
        "schema": {"type": "object", "properties": {"choice": {"type": "string"}}}}}, "x", None, "")
    assert card["fingerprint"] == seen and card["input"] == ALLOW["input"]
    changed = (409, {"reason": "question_changed"})
    assert await _today(permit, client, yes) == changed and permit.asked.answers == []
    await permit.opened(ALLOW | {"input": {"command": "rm -r /"}})
    assert await _today(permit, client, yes | {"question": seen}) == changed and permit.asked.answers == []
    now = (await permit.shown())["fingerprint"]
    assert (await _today(permit, client, yes | {"question": now}))[0] == 200 and len(permit.asked.answers) == 1


@pytest.fixture
def todays(ask, client):
    """A plan on today's card, and the yes through its route."""
    choices = [{"const": "Approve and execute", "title": "Approve and execute", "code": "plan_approve"},
               {"const": "Refine plan", "title": "Refine plan", "code": "plan_refine"}]

    def plan(text):
        both = {"message": f"Approve?\n{text}", "schema": {"type": "object", "properties": {"value": {"type": "string", "oneOf": choices}}}}
        return ({"elicitationId": KEY[4:], "planApproval": True, "planWhole": True, "planTitle": "Notes", "recorded": True, **both},
                {"plan_approval": True, "plan_whole": True, "plan_title": "Notes", **both})

    async def yes(key=KEY, **more):
        async with _db() as s:
            agent = (await s.get(Chat, ask.id)).legacy_agent_id
        _u, auth = await _user(role="admin")
        got = await client.post(f"/api/v1/agents/{agent}/chat/elicitation/{key[4:]}", headers=auth,
                                json={"action": "accept", "content": {"value": "Approve and execute"}, **more})
        return got.status_code, got.json()

    return plan, yes


async def test_a_yes_to_an_older_plan_is_refused_from_todays_card_too(ask, todays):
    """Card, journal and the way through the route; the plan changes in between."""
    from app.services.omp_chat import _elicitation_event

    plan, yes = todays
    line, data = plan("Keep the notes.")
    seen = await ask.feed(ask.opened(data))
    assert _elicitation_event({"data": line}, "x", None, "")["fingerprint"] == seen
    line, data = plan("Delete the notes.")
    now = await ask.feed(ask.opened(data))
    assert _elicitation_event({"data": line}, "x", None, "")["fingerprint"] == now != seen
    assert await yes(question=seen) == (409, {"reason": "question_changed"}) and ask.answers == [] and await _answers() == []
    assert (await yes(question=now))[0] == 200 and len(ask.answers) == 1


@pytest.mark.parametrize("why", ["not read yet", "no chat", "the database is gone", "it takes too long", "something else stands there"])
async def test_a_fault_of_the_core_takes_no_plan_away_from_todays_chat(ask, todays, monkeypatch, why):
    """Nobody there knows the question. Then the agent's program decides: it
    compares the plan's file itself."""
    _plan, yes = todays
    gate, real = asyncio.Event(), write.lock_chat

    async def fails(*a):
        if why == "it takes too long":
            await gate.wait()
            return await real(*a)
        raise OperationalError("x", {}, Exception("gone"))

    if why in ("the database is gone", "it takes too long"):
        monkeypatch.setattr(write, "lock_chat", fails)
        monkeypatch.setattr(chat_messages, "KEEP_S", 0.05)
    elif why == "no chat":
        async def none(*_a):
            return None
        monkeypatch.setattr(chat_messages, "_chat_of", none)
    elif why == "something else stands there":
        await ask.feed_only(ask.journal.line("request_opened", key=KEY, turn="t1", request="a new kind", data={}))
    assert (await yes(question="0" * 32))[0] == 200 and len(ask.answers) == 1
    gate.set()
    while chat_messages.LATER:
        await asyncio.gather(*chat_messages.LATER)
    assert not any(a.checked for a in await _answers()), "nobody has compared it"


async def test_that_is_for_todays_card_of_a_plan_alone(ask, todays, permit):
    """A permission needs the comparison, and so does the new view."""
    _plan, yes = todays
    assert await yes(PERM, question="0" * 32) == (409, {"reason": "question_gone"})
    assert await ask.answer("0" * 32) == _no(409, "question_gone") and ask.answers == []


async def test_todays_card_has_no_fingerprint_for_a_plan_nobody_recorded(ask, todays):
    """The server could not compare it, and would refuse every yes."""
    from app.services.omp_chat import _elicitation_event

    line, _data = todays[0]("Keep the notes.")
    for recorded in (None, False, "yes", 1):
        assert "fingerprint" not in _elicitation_event({"data": line | {"recorded": recorded}}, "x", None, "")
    line.pop("recorded")
    assert "fingerprint" not in _elicitation_event({"data": line}, "x", None, "")


async def test_the_comparison_is_strict_unless_somebody_says_otherwise(ask):
    """Nobody knows the question, and the caller has said nothing about that."""
    async with _db() as s:
        agent = await s.get(Agent, (await s.get(Chat, ask.id)).legacy_agent_id)

    def row():
        return ChatSentAnswer(request_key="req:el-unknown", action="accept", content={}, at=utcnow())

    with pytest.raises(chat_messages.Refused):
        await chat_messages._keep_with_question(agent, str(ask.id), row(), "0" * 32)
    await chat_messages._keep_with_question(agent, str(ask.id), row(), "0" * 32, must=False)


@pytest.mark.parametrize("cut, long", [(True, False), (None, False), (None, True)], ids=["said to be cut", "nothing said", "cut here"])
async def test_a_cut_plan_has_the_same_fingerprint_or_none(ask, cut, long):
    from app.services.omp_chat import _PLAN_CHARS, _elicitation_event

    both = {"message": "Approve?\n" + "x" * (_PLAN_CHARS if long else 100), "schema": {"type": "object", "properties": {
        "value": {"type": "string", "oneOf": [{"const": "Later", "title": "Later"}, {"const": "Refine plan", "title": "Refine plan"}]}}}}
    more = {} if cut is None else {"planCut": True}
    card = _elicitation_event({"data": {"elicitationId": KEY[4:], "planApproval": True, "recorded": True, **more, **both}}, "x", None, "")
    seen = await ask.feed(ask.opened({"plan_approval": True, **({"plan_cut": True} if cut else {}), **both}))
    assert card["planCut"] is True and card.get("fingerprint") == (None if long else seen)


async def test_a_no_needs_nothing_seen(permit, client):
    await permit.opened()
    assert await permit.answer(None, action="decline") == (200, {})
    assert (await _today(permit, client, {"action": "cancel"}))[0] == 200
    assert [a[1] for a in permit.asked.answers] == ["decline", "cancel"]


async def test_what_mc_knows_as_closed_never_reaches_the_agent(permit, client):
    seen = await permit.opened()
    ask = permit.asked
    await ask.feed_only(ask.journal.line("request_closed", key=PERM, turn="t1", status="expired", answer=None, reason="stopped"))
    assert await permit.answer(seen) == _no(409, "conflict")
    body = {"action": "accept", "content": {"choice": "allow_once"}, "question": seen}
    assert await _today(permit, client, body) == (409, {"reason": "elicitation_not_pending"})
    assert ask.answers == [] and await _answers() == []


@pytest.mark.parametrize("nothing", [{}, {"command": "", "cwd": None}, {"args": [], "env": {}}, "  "])
async def test_an_input_that_says_nothing_is_not_the_whole(permit, nothing):
    await permit.opened(ALLOW | {"input": nothing})
    assert "data.input" in (await permit.shown())["cut"]


async def test_a_long_title_says_that_it_goes_on(permit):
    await permit.opened(ALLOW | {"title": "x" * 4000})
    assert (await permit.shown())["title"] == "x" * 4000
    await permit.opened(ALLOW | {"title": "x" * 4001})
    assert (await permit.shown())["title"] == "x" * 3999 + "…"


async def test_a_choice_that_lasts_says_for_what(permit):
    covers = {"tool": "bash", "until": "session"}
    lasting = {"id": "a", "name": "Always", "kind": "allow_always", "covers": covers | {"more": 1}}
    seen = await permit.opened(ALLOW | {"choices": [lasting]})
    assert (await permit.shown())["choices"] == [{"id": "a", "name": "Always", "kind": "allow_always", "lasts": True, "covers": covers}]
    assert await permit.opened(ALLOW | {"choices": [lasting | {"covers": covers | {"tool": "write"}}]}) != seen


async def test_a_plan_is_there_whole_or_says_that_it_is_not(ask):
    choices = [{"const": "Approve and execute", "title": "Approve and execute", "code": "plan_approve"},
               {"const": "Later", "title": "Later", "code": "Not A Code"}]
    plan = {"message": "Approve?\n" + "line\n" * 12_000 + "delete all", "plan_approval": True, "plan_whole": True, "plan_title": "Notes",
            "schema": {"type": "object", "properties": {"value": {"type": "string", "oneOf": choices}}}}
    seen = await ask.feed(ask.opened(plan))
    said = await ask.shown()
    assert said["message"] == plan["message"] and (said["plan_title"], "plan_cut" in said) == ("Notes", False)
    assert [c.get("code") for c in said["schema"]["properties"]["value"]["oneOf"]] == ["plan_approve", None]
    assert await ask.feed(ask.opened(plan | {"message": plan["message"] + " and more"})) != seen, "another plan is another question"
    await ask.feed(ask.opened(plan | {"plan_cut": True}))
    said = await ask.shown()
    assert said["plan_cut"] is True and [c["const"] for c in said["schema"]["properties"]["value"]["oneOf"]] == ["Later"]


@pytest.mark.parametrize("whole", [None, 1, "yes", False])
async def test_a_plan_nobody_calls_whole_cannot_be_approved(ask, whole):
    """An older agent image cut it without a word."""
    choices = [{"const": "Approve and execute", "code": "plan_approve"}, {"const": "Refine plan", "code": "plan_refine"}, {"const": "Go", "title": "Go"}]
    plan = {"message": "Approve?\n" + "x" * 3990, "plan_approval": True, "plan_whole": whole, "schema": {"type": "object", "properties": {
        "value": {"type": "string", "oneOf": choices}, "old": {"type": "string", "enum": ["Approve and execute", "Refine plan"]}}}}
    await ask.feed(ask.opened(plan))
    said = await ask.shown()
    assert said["plan_cut"] is True and "plan_whole" not in said
    fields = said["schema"]["properties"]
    assert [c["const"] for c in fields["value"]["oneOf"]] == ["Refine plan"] and fields["old"]["enum"] == []
    await ask.feed(ask.opened({**plan, "plan_approval": False}))
    assert "plan_cut" not in await ask.shown() and (await ask.shown())["schema"]["properties"]["old"]["enum"], "an ordinary question"
    await ask.feed(ask.opened({**plan, "schema": None}))
    assert (await ask.shown())["schema"] is None
