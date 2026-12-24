"""A plan is approved only when all of it can be read. omp asks with its first
twelve lines (18.14.2); the whole plan lies in a file of the session, and after
a yes the agent works from that file."""
from __future__ import annotations

import json
import os
import subprocess
import sys
import threading
from datetime import datetime, timezone
from pathlib import Path

import pytest

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
sys.path.insert(0, str(HERE.parent))
sys.path.insert(0, str(HERE.parents[2] / "backend"))

import acp_chat_events as wire  # noqa: E402
from app.config import settings  # noqa: E402
from app.services import omp_chat  # noqa: E402
from app.services.chat_core import journal as core, words  # noqa: E402
from test_acp_chat import SESSION_RESULT, make_session, read_lines  # noqa: E402
from test_acp_chat_elicitation import ElicitingClient  # noqa: E402

LONG = "\n".join(f"Step {i}: do the thing number {i}." for i in range(1, 46)) + "\nLast: delete all old notes."
SHORT = "# Demo\n\nDo nothing."


def asks(plan: str, title="Notes", values=("Approve and execute", "Refine plan")) -> dict:
    """As omp puts it (`#Ie`): twelve lines, and a sign when there are more."""
    lines = plan.split("\n")
    shown = "\n".join(lines[:12]) + ("\n\u2026" if len(lines) > 12 else "")
    return {"sessionId": "sid-1", "mode": "form", "message": f'Approve plan "{title}" and start implementation?\n\n{shown}',
            "requestedSchema": {"type": "object", "required": ["value"], "properties": {"value": {"type": "string", "enum": list(values)}}}}


@pytest.fixture(params=[False, True], ids=["journal off", "journal on"])
def chat(tmp_path, request):
    client = ElicitingClient(session_result=SESSION_RESULT)
    client.agent_info = {"name": "omp", "version": wire.PLAN_WORDS_OF}
    sess = make_session(tmp_path, client, elicitation=True, journal=request.param)
    sess.start()
    sess.client = client
    own = sess._sessions_dir / f"2026-12-23T10-00-00_{sess.state()['sessionId']}.jsonl"
    own.write_text('{"type":"session"}\n')
    sess.plans = own.with_suffix("") / "local"
    sess.plans.mkdir(parents=True)
    yield sess
    sess.close()


def cards(sess) -> list[dict]:
    return [x["data"] for x in read_lines(sess.transcript_path) if x.get("customType") == "acp-elicitation"]


def offered(card) -> list[tuple]:
    return [(c["const"], c.get("code")) for c in card["schema"]["properties"]["value"]["oneOf"]]


BOTH = [("Approve and execute", "plan_approve"), ("Refine plan", "plan_refine")]


@pytest.mark.parametrize("plan", [SHORT, LONG, LONG + "\n", "one line", "\n".join("abcdefghijkl"), "\n".join("abcdefghijklm"), "", "a\r\nb\r\n" * 9, "\u00fc \U0001f600\n" * 20],
                         ids=["short", "long", "line break at the end", "one line", "twelve lines", "thirteen", "empty", "windows", "signs"])
def test_the_card_has_the_whole_plan(chat, plan):
    (chat.plans / "notes-plan.md").write_bytes(plan.encode())
    chat.client.ask(7, asks(plan))
    (card,) = cards(chat)
    assert card["message"] == ('Approve plan "Notes" and start implementation?\n' + plan).strip(), "all of it, but for white space at the end"
    assert (card["planApproval"], card["planTitle"], "planCut" in card, offered(card)) == (True, "Notes", False, BOTH)
    assert chat.answer(card["elicitationId"], "accept", {"value": "Approve and execute"}) == {"ok": True, "status": "answered"}
    assert chat.client.replies == [(7, {"action": "accept", "content": {"value": "Approve and execute"}})]


def received(sess) -> list[tuple[str, bool, list, dict]]:
    """The last plan as each view gets it, all the way: (text, cut, choices,
    the event). Today's from the transcript, the new one's from the journal."""
    parse = omp_chat.OmpLineParser()
    events = [e for line in sess.transcript_path.read_text().splitlines() for e in parse(line) if e["kind"] == "elicitation"]
    today = events[-1]
    out = [(today["message"], today.get("planCut") is True, today["schema"], today)]
    if sess._journal is not None:
        path = next((sess._sessions_dir / ".mc" / "journal").glob("*.jsonl"))
        fold = core.Fold({}, last_ts=None, now=datetime.now(timezone.utc))
        at = core.Position()
        while (piece := core.read_piece(path, at, session="s")) is not None:
            for item in piece.items:
                fold.apply(item)
            at = piece.end
        entry = [e.payload for e in fold.entries.values() if e.payload.get("type") == "question"][-1]
        out.append((entry["message"], entry.get("plan_cut") is True, entry["schema"], entry))
    return [(text, cut, [c["const"] for c in schema["properties"]["value"]["oneOf"]], event) for text, cut, schema, event in out]


END = "\nLast: delete all old notes."


@pytest.mark.parametrize("chars", [3_900, 10_000, 60_000, 65_536, 65_537, 200_000])
@pytest.mark.parametrize("sign", ["a", "\u00fc", "\U0001f600", "\u202e", '"'], ids=["letters", "two bytes", "four bytes", "hidden", "quotes"])
def test_no_view_gets_a_plan_that_is_cut_and_can_be_approved(chat, chars, sign):
    lines = "\n".join(f"Step {i}: {sign * 60}" for i in range(chars // 60))
    plan = lines[:chars - len(END)] + END
    (chat.plans / "notes-plan.md").write_text(plan)
    chat.client.ask(7, asks(plan))
    for text, cut, choices, _event in received(chat):
        assert text.endswith(END) and not cut and choices == ["Approve and execute", "Refine plan"] \
            or cut and choices == ["Refine plan"], (len(text), cut, choices)
        assert cut is (chars > 65_536)


def reworded(message=None, values=("Approve and execute", "Refine plan"), *, one_of=False, field="value", kind="string", plan=LONG) -> dict:
    """omp's question as a later omp could put it."""
    said = asks(plan)
    choices = {"oneOf": [{"const": v, "title": v} for v in values]} if one_of else {"enum": list(values)} if kind == "string" else {}
    return {**said, "message": message if message is not None else said["message"], "requestedSchema": {
        "type": "object", "required": [field], "properties": {field: {"type": kind, **choices}}}}


THREE = ("Approve and execute", "Approve and compact context", "Refine plan")
SHOWN = asks(LONG)["message"].split("\n\n", 1)[1]


@pytest.mark.parametrize("asked", [
    reworded(values=THREE), reworded(one_of=True), reworded("\n  " + asks(LONG)["message"]),
    reworded(values=THREE, one_of=True)], ids=["three choices", "oneOf", "a blank before it", "both"])
def test_a_plan_asked_about_in_another_shape_is_whole_as_well(chat, asked):
    (chat.plans / "notes-plan.md").write_text(LONG)
    chat.client.ask(7, asked)
    card = cards(chat)[0]
    assert card["planApproval"] is card["planWhole"] is True and card["message"].endswith("Last: delete all old notes.")
    offers = [v for v, _ in offered(card)]
    assert offers == [c if isinstance(c, str) else c["const"] for c in (lambda f: f.get("enum") or f["oneOf"])(asked["requestedSchema"]["properties"]["value"])]
    # Whichever of them starts it: what is approved is what the file says now.
    for approves in offers[:-1]:
        (chat.plans / "notes-plan.md").write_text(LONG + f" And {approves}.")
        assert chat.answer(cards(chat)[-1]["elicitationId"], "accept", {"value": approves})["error"] == "not_pending"
    assert chat.client.replies == []
    assert chat.answer(cards(chat)[-1]["elicitationId"], "accept", {"value": offers[0]})["ok"] and len(chat.client.replies) == 1


@pytest.mark.parametrize("asked, offers", [
    (reworded(f'Accept the plan "Notes"?\n\n{SHOWN}'), ["Refine plan"]),
    (reworded(f"Ready to implement this plan?\n\n{SHOWN}", ("Go", "Not yet")), []),
    (reworded(f"Shall it begin?\n\n{SHOWN}"), ["Refine plan"]),
    (reworded(values=("Go", "Not yet")), []), (reworded("\n \n" + asks(LONG)["message"], ("Go", "Not yet")), []),
    (reworded(values=("Refine plan", "Approve and execute")), ["Refine plan"]),
    (reworded(kind="boolean"), []), (reworded(field="decision"), []),
], ids=["another first word", "all words", "only the choices tell", "other choices", "blank lines before it", "another order", "yes or no", "another field"])
def test_a_plan_asked_about_in_unknown_words_offers_only_what_is_known_not_to_start_it(chat, asked, offers):
    """No file fits, or nobody can say which: then nothing may be approved."""
    in_plan_mode(chat)
    chat.client.ask(7, asked)
    card = cards(chat)[0]
    assert card["planApproval"] is card["planCut"] is True and [v for v, _ in offered(card)] == offers
    assert "Step 1:" in card["message"]
    for value in ("Approve and execute", "Go", "Not yet", "", True):
        assert chat.answer(card["elicitationId"], "accept", {"value": value})["error"] == "bad_content", value
    assert chat.client.replies == []
    assert chat.answer(card["elicitationId"], "decline")["ok"]


def in_plan_mode(sess, mode="plan"):
    with sess._lock:
        sess._config_options = [{"id": "mode", "currentValue": mode, "options": [{"value": "default"}, {"value": "plan"}]}]


ORDINARY = ["Which plan should I start with?", "Ready to begin with the plan of the garden?", f"Accept this plan?\n\n{SHOWN}"]


@pytest.mark.parametrize("message", ORDINARY)
@pytest.mark.parametrize("beside", ["no plan", "another plan", "a folder of links"])
def test_words_alone_make_no_approval_of_a_plan(chat, tmp_path, message, beside):
    """Not in plan mode, and no plan it can be about: it can be answered."""
    if beside == "another plan":
        (chat.plans / "old-plan.md").write_text("# Something else\n\nLong ago.")
    elif beside == "a folder of links":
        chat.plans.rmdir()
        chat.plans.symlink_to(tmp_path)
    chat.client.ask(7, reworded(message, ("First", "Second")))
    card = cards(chat)[0]
    assert card["planApproval"] is False and not {"planCut", "planWhole"} & set(card)
    assert chat.answer(card["elicitationId"], "accept", {"value": "Second"})["ok"] and len(chat.client.replies) == 1


@pytest.mark.parametrize("message, field, prop, answer", [
    ("Start the Pro plan for this workspace?", "confirm", {"type": "boolean"}, True),
    ("Which plan shall I start with?", "plan", {"type": "string", "enum": ["Basic", "Pro"]}, "Pro"),
    ("The plan is ready. What shall the branch be called?", "name", {"type": "string"}, "feat/x"),
    ("Do you approve the test plan?", "value", {"type": "string", "enum": ["Yes", "No"]}, "Yes"),
    ("Shall I begin with the floor plan or the wiring?", "value", {"type": "string", "enum": ["Floor plan", "Wiring"]}, "Wiring"),
])
def test_everyday_questions_that_speak_of_a_plan(chat, message, field, prop, answer):
    (chat.plans / "old-plan.md").write_text(LONG)
    chat.client.ask(7, {**asks(LONG), "message": message, "requestedSchema": {"type": "object", "required": [field], "properties": {field: prop}}})
    (card,) = cards(chat)
    assert card["planApproval"] is False
    assert chat.answer(card["elicitationId"], "accept", {field: answer})["ok"] and len(chat.client.replies) == 1


def test_a_question_with_one_of_the_known_choices_stays_closed(chat):
    """On purpose: "Refine plan" is omp's own word for a plan, so this may be
    one in other words, and which choice is the yes nobody can say. It can be
    refused."""
    chat.client.ask(7, reworded("How shall I go on?", ("Refine plan", "Stop")))
    (card,) = cards(chat)
    assert card["planApproval"] is True and offered(card) == [("Refine plan", "plan_refine")]
    assert chat.answer(card["elicitationId"], "accept", {"value": "Stop"})["error"] == "bad_content"
    assert chat.answer(card["elicitationId"], "decline", None)["ok"]


@pytest.mark.parametrize("word", ["refine plan", "REFINE PLAN", "Refine the plan", "Refine and execute"])
def test_a_refine_in_another_spelling_may_start_it(chat, word):
    """Only the very word is known to start nothing."""
    chat.client.ask(7, reworded(values=("Approve and execute", word)))
    assert cards(chat)[0]["planCut"] is True and offered(cards(chat)[0]) == []
    assert wire.starts_a_plan(word) and not wire.starts_a_plan("Refine plan")


@pytest.mark.parametrize("why", ["plan mode", "chosen, not heard yet", "its plan is there", "a plan nobody can read", "too many plans"])
def test_words_and_a_plan_it_can_be_about_make_one(chat, tmp_path, monkeypatch, why):
    message = ORDINARY[2]
    if why == "plan mode":
        in_plan_mode(chat)
    elif why == "chosen, not heard yet":
        chat._choices["mode"] = "plan"
    elif why == "its plan is there":
        (chat.plans / "notes-plan.md").write_text(LONG + " And more.")
    elif why == "a plan nobody can read":
        (chat.plans / "notes-plan.md").symlink_to(tmp_path / "gone.md")
    else:
        monkeypatch.setattr(wire, "_PLANS", 1)
        for n in range(2):
            (chat.plans / f"{n}-plan.md").write_text("# Something else")
    chat.client.ask(7, reworded(message, ("First", "Second")))
    assert cards(chat)[0]["planApproval"] is cards(chat)[0]["planCut"] is True and offered(cards(chat)[0]) == []


def test_a_question_that_shows_nothing_is_about_no_file(chat, tmp_path):
    (chat.plans / "notes-plan.md").symlink_to(tmp_path / "gone.md")
    (chat.plans / "other-plan.md").write_text("")
    chat.client.ask(7, reworded(ORDINARY[0], ("First", "Second")))
    assert cards(chat)[0]["planApproval"] is False


@pytest.mark.parametrize("message, field", [
    ("Which plan do you want?", "value"), ("Basic or Pro plan?", "value"), ("Approve the pull request?", "value"),
    ("The planet: approve?", "value"), ('Approve plan "Notes" and start implementation?', "q0"), ("Approve this plan?", "q0"),
    ("Which one?\n\nApprove the plan first.", "value")])
def test_an_ordinary_question_stays_one(chat, message, field):
    """The agent's own questions have fields of their own (`q0`)."""
    chat.client.ask(7, reworded(message, ("One", "Two"), field=field))
    assert cards(chat)[0]["planApproval"] is False and cards(chat)[0]["schema"]["properties"][field]["enum"] == ["One", "Two"]


#: Nothing in them is a word anybody could look for.
NO_WORDS = [f"On y va ?\n\n{SHOWN}", f"Shall I go ahead with it?\n\n{SHOWN}", f"Is this plan fine?\n{SHOWN}",
            f"One thing.\nReady to implement this plan?\n\n{SHOWN}", f"Go?\n\n> {SHOWN}"]


@pytest.mark.parametrize("message", NO_WORDS)
@pytest.mark.parametrize("why", ["plan mode", "its plan is there", "both"])
def test_where_a_plan_is_the_words_do_not_count(chat, message, why):
    if why != "its plan is there":
        in_plan_mode(chat)
    if why != "plan mode":
        (chat.plans / "notes-plan.md").write_text("\n---\n\n" + LONG)
    chat.client.ask(7, reworded(message, ("Go", "Not yet")))
    (card,) = cards(chat)
    assert card["planApproval"] is card["planCut"] is True and offered(card) == []
    assert chat.answer(card["elicitationId"], "accept", {"value": "Go"})["error"] == "bad_content" and chat.client.replies == []
    assert chat.answer(card["elicitationId"], "decline", None)["ok"]


@pytest.mark.parametrize("schema, asked", [
    ({"q0": {"type": "string", "enum": ["Go", "Not yet"]}}, "Which one?"), ({"q0__other": {"type": "string"}}, "Which one?")])
def test_the_agents_own_questions_stay_ordinary_in_plan_mode(chat, schema, asked):
    in_plan_mode(chat)
    (chat.plans / "notes-plan.md").write_text(LONG)
    chat.client.ask(7, {**asks(LONG), "message": f"{asked}\n\n{SHOWN}", "requestedSchema": {"type": "object", "properties": schema}})
    (card,) = cards(chat)
    assert card["planApproval"] is False
    assert chat.answer(card["elicitationId"], "accept", {next(iter(schema)): "Go"})["ok"]


def test_a_line_without_words_shows_no_plan(chat):
    (chat.plans / "notes-plan.md").write_text("---\n\n" + LONG)
    chat.client.ask(7, reworded("Which one?\n---\nThe first or the second.", ("First", "Second")))
    assert cards(chat)[0]["planApproval"] is False


@pytest.mark.parametrize("info", [{"version": "99.0.0"}, {}, None])
def test_with_an_omp_nobody_has_looked_at_the_words_are_enough(chat, info):
    chat.client.agent_info = info
    chat.client.ask(7, reworded(ORDINARY[2], ("First", "Second")))
    chat.client.ask(8, reworded("Which one?", ("First", "Second")))
    assert [c["planApproval"] for c in cards(chat)] == [True, False]


def test_these_are_the_words_of_the_omp_that_is_pinned():
    """A new omp can put it differently, and nobody would notice: look at its
    question (`Approve plan "`, the two choices), run the plan tests of
    test_chat_messages_real_omp.py, then write its version there."""
    pinned = json.loads((HERE.parents[1] / "cli-versions.json").read_text())["omp"]["version"]
    assert wire.PLAN_WORDS_OF == pinned


@pytest.mark.skipif(not os.environ.get("MC_OMP_IMAGE"), reason="MC_OMP_IMAGE names no image")
def test_omp_itself_has_these_words():
    for said in ('Approve plan "', '" and start implementation?', *wire.PLAN_CODES):
        found = subprocess.run(["docker", "run", "--rm", "--network", "none", "--entrypoint", "grep", os.environ["MC_OMP_IMAGE"],
                                "-aqF", said, "/usr/local/bin/omp"], timeout=120)
        assert found.returncode == 0, said


def test_whole_is_a_word_of_its_own(chat):
    """What an older daemon wrote does not say it, and then nobody approves."""
    (chat.plans / "notes-plan.md").write_text(LONG)
    chat.client.ask(1, asks(LONG))
    assert cards(chat)[0]["planWhole"] is True and "planCut" not in cards(chat)[0]
    (chat.plans / "notes-plan.md").unlink()
    chat.client.ask(2, asks(LONG))
    assert "planWhole" not in cards(chat)[1] and cards(chat)[1]["planCut"] is True
    chat.client.ask(3, reworded("Which one?", ("One", "Two")))
    assert not {"planWhole", "planCut"} & set(cards(chat)[2])


def test_the_state_knows_a_card_before_anybody_sees_it(chat, monkeypatch):
    """Killed in between, the next daemon ends the card: it finds its id there."""
    (chat.plans / "notes-plan.md").write_text(LONG)
    known, real = [], chat._emit_transcript

    def emit(entries):
        for e in entries:
            if e.get("customType") == "acp-elicitation":
                known.append(e["data"]["elicitationId"] in chat._previous_elicitations())
        real(entries)

    monkeypatch.setattr(chat, "_emit_transcript", emit)
    chat.client.ask(1, asks(LONG))
    (chat.plans / "notes-plan.md").write_text(LONG + " More.")
    chat.answer(cards(chat)[0]["elicitationId"], "accept", {"value": "Approve and execute"})
    chat._ask_permission(9, {"title": "$ ls", "tool_kind": "execute", "input": {"command": "ls"}, "choices": [{"id": "a", "name": "Yes", "kind": "allow_once"}]}, None)
    assert known == [True, True, True]


def fingerprints(sess) -> list:
    """Of the last question, as today's view and as the new one have it."""
    (*_, today), *entry = received(sess)
    return [today.get("fingerprint"), *(words.fingerprint(words.asked_of(e)) for *_, e in entry)]


@pytest.mark.parametrize("sign", ["a", "\u202e", "\U0001f600", "\x00", "\r\n"], ids=["letters", "hidden", "four bytes", "nothing", "windows"])
@pytest.mark.parametrize("asked", [asks, lambda plan: reworded(values=("Go", "Not yet"), plan=plan), lambda plan: asks(plan, title="a\u202eb")],
                         ids=["omp's words", "other words", "an odd title"])
@pytest.mark.parametrize("certain", [True, False], ids=["whole", "not certain"])
def test_todays_card_names_the_plan_as_the_chat_core_does(chat, monkeypatch, sign, asked, certain):
    """What it sends back with a yes is compared there."""
    monkeypatch.setattr(settings, "chat_core_mode", "on")
    monkeypatch.setattr(settings, "chat_record_enabled", True)
    plan = "\n".join(f"Step {i}: {sign * 5}." for i in range(400))
    if certain:
        (chat.plans / "notes-plan.md").write_bytes(plan.encode())
    chat.client.ask(1, asked(plan))
    today, *core_ = fingerprints(chat)
    assert core_ == ([today] if chat._journal is not None else [])
    assert (today is not None) is (chat._journal is not None), "nobody could compare it without the journal"
    if certain:
        (chat.plans / "notes-plan.md").write_bytes((plan + " More.").encode())
        chat.answer(cards(chat)[0]["elicitationId"], "accept", {"value": cards(chat)[0]["schema"]["properties"]["value"]["oneOf"][0]["const"]})
        assert len(cards(chat)) == 2 and (today is None or fingerprints(chat)[0] != today)


@pytest.mark.parametrize("why", ["the core is off", "the journal is broken", "an ordinary question"])
def test_todays_card_names_nothing_that_could_not_be_compared(chat, monkeypatch, why):
    """Else every yes to it would be refused."""
    monkeypatch.setattr(settings, "chat_core_mode", "off" if why == "the core is off" else "on")
    monkeypatch.setattr(settings, "chat_record_enabled", True)
    (chat.plans / "notes-plan.md").write_text(LONG)
    if why == "the journal is broken":
        chat._journal_problem = {"code": "journal_error"}
    chat.client.ask(1, asks(LONG) if why != "an ordinary question" else reworded("Which one?", ("One", "Two")))
    parse = omp_chat.OmpLineParser()
    [card] = [e for line in chat.transcript_path.read_text().splitlines() for e in parse(line) if e["kind"] == "elicitation"]
    assert "fingerprint" not in card


def test_what_is_whole_is_said_by_one_number():
    """The daemon decides; no layer behind it may take less."""
    assert wire._INPUT_MAX_CHARS + wire.PLAN_SENTENCE_CHARS <= omp_chat._PLAN_CHARS


def test_a_title_as_long_as_a_plan(chat):
    (chat.plans / "notes-plan.md").write_text(LONG)
    chat.client.ask(7, asks(LONG, title="t" * 80_000 + "\u202e"))
    for text, cut, choices, event in received(chat):
        assert cut and choices == ["Refine plan"] and len(text) <= omp_chat._PLAN_CHARS
        assert len(event.get("planTitle") or event.get("plan_title")) <= 300
    assert len(json.dumps(cards(chat)[0])) < 10_000, "nor does the record grow with it"


def test_another_question_is_still_cut(chat):
    """Only a plan is taken whole; whoever asks for the card."""
    [line] = chat._mapper.map_elicitation("el-1", "x" * 9_000, {"type": "object", "properties": {}})
    assert len(line["data"]["message"]) == len(line["content"]) == 4_000


def test_an_odd_title_reads_as_what_it_is_in_both_views(chat):
    (chat.plans / "notes-plan.md").write_text(LONG)
    chat.client.ask(7, asks(LONG, title="a\u202eb"))
    assert {e.get("planTitle") or e.get("plan_title") for *_, e in received(chat)} == {"a\u27e8U+202E\u27e9b"}


def test_both_views_hear_why_a_card_ended(chat):
    file = chat.plans / "notes-plan.md"
    file.write_text(LONG)
    chat.client.ask(7, asks(LONG))
    file.write_text(LONG + " And more.")
    chat.answer(cards(chat)[0]["elicitationId"], "accept", {"value": "Approve and execute"})
    parse = omp_chat.OmpLineParser()
    ended = [e for line in chat.transcript_path.read_text().splitlines() for e in parse(line) if e["kind"] == "elicitation_result"]
    assert [(e["status"], e["reason"]) for e in ended] == [("expired", "plan_changed")]


@pytest.mark.parametrize("what", ["another plan outside", "itself outside", "nothing"])
@pytest.mark.parametrize("beside", [False, True], ids=["alone", "beside a real one"])
def test_a_link_is_not_followed_and_can_be_the_one(chat, tmp_path, what, beside):
    outside = tmp_path / "elsewhere.md"
    if what != "nothing":
        outside.write_text(LONG if what == "itself outside" else LONG + " And what nobody shows.")
    if beside:
        (chat.plans / "real-plan.md").write_text(LONG)
    (chat.plans / "notes-plan.md").symlink_to(outside)
    chat.client.ask(7, asks(LONG, title="notes"))
    assert cards(chat)[0]["planCut"] is True and "nobody shows" not in cards(chat)[0]["message"]


@pytest.mark.parametrize("which", ["the plans'", "the session's"])
def test_a_folder_that_is_a_link_is_not_followed(chat, tmp_path, which):
    (tmp_path / "elsewhere" / "local").mkdir(parents=True)
    chat.plans.rmdir()
    if which == "the plans'":
        chat.plans.symlink_to(tmp_path / "elsewhere" / "local")
    else:
        chat.plans.parent.rmdir()
        chat.plans.parent.symlink_to(tmp_path / "elsewhere")
    (tmp_path / "elsewhere" / "local" / "notes-plan.md").write_text(LONG)
    chat.client.ask(7, asks(LONG))
    assert cards(chat)[0]["planCut"] is True


def test_a_plan_that_turns_into_a_link_while_the_card_is_open(chat, tmp_path):
    file = chat.plans / "notes-plan.md"
    file.write_text(LONG)
    chat.client.ask(7, asks(LONG))
    (tmp_path / "elsewhere.md").write_text(LONG)
    file.unlink()
    file.symlink_to(tmp_path / "elsewhere.md")
    assert chat.answer(cards(chat)[0]["elicitationId"], "accept", {"value": "Approve and execute"})["error"] == "not_pending"
    assert cards(chat)[1]["planCut"] is True


def test_a_card_is_written_before_it_can_end(chat, monkeypatch):
    """A turn that ends while its first card is being written ends it after."""
    (chat.plans / "notes-plan.md").write_text(LONG)
    real, ending = chat._emit_transcript, []

    def ends_meanwhile(entries):
        if not ending:
            ending.append(threading.Thread(target=chat._expire_elicitations))
            ending[0].start()
            ending[0].join(0.2)
        real(entries)

    monkeypatch.setattr(chat, "_emit_transcript", ends_meanwhile)
    chat.client.ask(1, asks(LONG))
    ending[0].join(5)
    kinds = [x.get("customType") for x in read_lines(chat.transcript_path) if "elicitation" in str(x.get("customType"))]
    assert kinds == ["acp-elicitation", "acp-elicitation-result"]
    assert chat.state()["elicitations"] == [] and (chat._journal is None or chat._journal.map._requests == {})


def test_a_stop_between_the_old_card_and_the_new_one_leaves_none_open(chat, monkeypatch):
    """The turn ends at each point of the exchange, seen from another thread."""
    file, real = chat.plans / "notes-plan.md", chat._emit_transcript
    for nth in range(1, 4):
        file.write_text(LONG)
        chat.client.ask(nth, asks(LONG))
        file.write_text(LONG + f" And {nth} more.")
        ending: list[threading.Thread] = []

        def ends_meanwhile(entries, nth=nth, ending=ending, seen=[]):  # noqa: B006
            seen.append(1)
            if len(seen) == nth and not ending:
                ending.append(threading.Thread(target=chat._expire_elicitations))
                ending[0].start()
                ending[0].join(0.2)
            real(entries)

        monkeypatch.setattr(chat, "_emit_transcript", ends_meanwhile)
        chat.answer(cards(chat)[-1]["elicitationId"], "accept", {"value": "Approve and execute"})
        monkeypatch.setattr(chat, "_emit_transcript", real)
        if not ending:
            chat._expire_elicitations()
        for thread in ending:
            thread.join(5)
        assert chat.state()["elicitations"] == [], nth
        opened = [c["elicitationId"] for c in cards(chat)]
        closed = [x["data"]["elicitationId"] for x in read_lines(chat.transcript_path) if x.get("customType") == "acp-elicitation-result"]
        assert sorted(opened) == sorted(closed), "every card that was shown is over"
        if chat._journal is not None:
            assert chat._journal.map._requests == {}


@pytest.mark.parametrize("files", [
    {}, {"notes-plan.md": LONG.replace("Step 3", "Step three")}, {"a-plan.md": LONG, "b-plan.md": LONG + " And more."},
    {"notes.md": LONG}, {"notes-plan.md": LONG + "x" * 70_000}, {"notes-plan.md": LONG, **{f"{i}-plan.md": "x" for i in range(200)}}],
    ids=["no file", "another plan", "two that begin alike", "no plan file", "too long to be read", "more than anybody looks through"])
def test_what_is_not_certain_is_said_and_cannot_be_approved(chat, files):
    for name, text in files.items():
        (chat.plans / name).write_text(text)
    chat.client.ask(7, asks(LONG))
    (card,) = cards(chat)
    assert card["planCut"] is True and "delete all old notes" not in card["message"] and "Step 12" in card["message"]
    assert offered(card) == [("Refine plan", "plan_refine")]
    key = card["elicitationId"]
    assert chat.answer(key, "accept", {"value": "Approve and execute"})["error"] == "bad_content" and chat.client.replies == []
    assert chat.answer(key, "accept", {"value": "Refine plan"})["ok"]


def _written(chat, *files: tuple[str, str]) -> None:
    """One after the other, a second apart."""
    for nth, (name, text) in enumerate(files):
        (chat.plans / name).write_text(text)
        os.utime(chat.plans / name, (1_700_000_000 + nth, 1_700_000_000 + nth))


@pytest.mark.parametrize("title, files, whole", [
    ("Notes", [("a-plan.md", LONG), ("b-plan.md", LONG)], LONG),
    ("notes-two", [("notes-plan.md", LONG), ("notes-two-plan.md", LONG + " And more.")], LONG + " And more."),
    ("notes-two-plan", [("notes-plan.md", LONG), ("notes-two-plan.md", LONG + " And more.")], LONG + " And more."),
    ("notes", [("notes-plan.md", LONG), ("notes-two-plan.md", LONG + " And more.")], None),
    ("other", [("notes-plan.md", LONG), ("notes-two-plan.md", LONG + " And more.")], None),
], ids=["the same text twice", "refined into a file of its own", "the title says plan", "the named one is older", "none has the name"])
def test_plans_that_begin_alike(chat, title, files, whole):
    """Without a title omp takes the newest and makes a title of its heading,
    so a name alone can be chance."""
    _written(chat, *files)
    chat.client.ask(7, asks(LONG, title=title))
    (card,) = cards(chat)
    assert card.get("planCut") is (None if whole else True)
    assert whole is None or card["message"].endswith(whole)


HUGE = "x" * 70_000


@pytest.mark.parametrize("newer, whole", [
    (LONG + HUGE, False), (LONG.replace("Step 3", "Step three") + HUGE, True), (HUGE, True), (LONG[:200] + HUGE, True),
    ("\n".join(LONG.split("\n")[:12]), True), ("\n".join(LONG.split("\n")[:11]) + "\n" + "y" * 300_000, True)],
    ids=["begins alike", "begins otherwise", "one long line", "leaves the plan in the middle", "short and whole", "its twelfth line never ends"])
@pytest.mark.parametrize("title", ["notes", "notes-two"])
def test_a_plan_that_cannot_be_read_whole_can_be_the_one_that_is_meant(chat, title, newer, whole):
    """omp works from it, and the card would show the older one as the plan."""
    _written(chat, ("notes-plan.md", LONG), ("notes-two-plan.md", newer))
    chat.client.ask(7, asks(LONG, title=title))
    (card,) = cards(chat)
    assert card.get("planCut") is (None if whole else True)
    assert not whole or card["message"].endswith("Last: delete all old notes.")


@pytest.mark.skipif(os.geteuid() == 0, reason="root reads everything")
def test_a_plan_nobody_can_open_can_be_the_one(chat):
    _written(chat, ("notes-plan.md", LONG), ("a-plan.md", LONG + " And more."))
    (chat.plans / "a-plan.md").chmod(0)
    chat.client.ask(7, asks(LONG, title="notes"))
    assert cards(chat)[0]["planCut"] is True


@pytest.mark.parametrize("which", ["notes-plan.md", "a-plan.md"])
def test_two_with_the_same_text_and_one_of_them_changes(chat, which):
    """Nobody can say which of the two omp means, so both are looked at."""
    _written(chat, ("notes-plan.md", LONG), ("a-plan.md", LONG))
    chat.client.ask(7, asks(LONG, title="notes"))
    first = cards(chat)[0]
    assert "planCut" not in first
    (chat.plans / which).write_text(LONG + " And more.")
    assert chat.answer(first["elicitationId"], "accept", {"value": "Approve and execute"})["error"] == "not_pending"
    now = cards(chat)[1]
    named_and_newest = which == "notes-plan.md"
    assert now.get("planCut") is (None if named_and_newest else True) and chat.client.replies == []
    assert not named_and_newest or now["message"].endswith(" And more.")


def test_two_with_the_same_text_change_alike(chat):
    _written(chat, ("notes-plan.md", LONG), ("a-plan.md", LONG))
    chat.client.ask(7, asks(LONG))
    for file in chat.plans.iterdir():
        file.write_text(LONG + " And more.")
    chat.answer(cards(chat)[0]["elicitationId"], "accept", {"value": "Approve and execute"})
    now = cards(chat)[1]
    assert now["message"].endswith(" And more.")
    assert chat.answer(now["elicitationId"], "accept", {"value": "Approve and execute"})["ok"]


def test_two_of_the_same_moment_are_not_certain(chat):
    _written(chat, ("notes-plan.md", LONG + " And more."), ("a-plan.md", LONG))
    for file in chat.plans.iterdir():
        os.utime(file, (1_700_000_000, 1_700_000_000))
    chat.client.ask(7, asks(LONG, title="notes"))
    assert cards(chat)[0]["planCut"] is True


def test_another_form_of_the_question_is_not_certain(chat):
    (chat.plans / "notes-plan.md").write_text(SHORT)
    chat.client.ask(7, asks(SHORT) | {"message": f'Approve plan "Notes" and start implementation? {SHORT}'})
    assert cards(chat)[0]["planCut"] is True and offered(cards(chat)[0]) == [("Refine plan", "plan_refine")]


def test_a_pipe_or_a_folder_with_such_a_name_is_no_plan(chat):
    os.mkfifo(chat.plans / "pipe-plan.md")
    (chat.plans / "folder-plan.md").mkdir()
    (chat.plans / "notes-plan.md").write_text(LONG)
    chat.client.ask(7, asks(LONG))
    assert cards(chat)[0]["message"].endswith("Last: delete all old notes.")


def test_a_plan_that_changes_while_the_card_is_open_is_a_new_question(chat):
    file = chat.plans / "notes-plan.md"
    file.write_text(LONG)
    chat.client.ask(7, asks(LONG))
    file.write_text(LONG + "\nAnd the new ones too.")
    first = cards(chat)[0]["elicitationId"]
    assert chat.answer(first, "accept", {"value": "Approve and execute"}) == {"ok": False, "error": "not_pending"}
    assert chat.client.replies == [], "omp still waits"
    ended = [x["data"] for x in read_lines(chat.transcript_path) if x.get("customType") == "acp-elicitation-result"]
    assert ended == [{"elicitationId": first, "status": "expired", "reason": "plan_changed"}]
    now = cards(chat)[1]
    assert now["message"].endswith("And the new ones too.") and now["planTitle"] == "Notes" and offered(now) == BOTH
    assert chat.answer(first, "accept", {"value": "Approve and execute"})["error"] == "not_pending"
    assert chat.answer(now["elicitationId"], "accept", {"value": "Approve and execute"})["ok"] and len(chat.client.replies) == 1


@pytest.mark.parametrize("value", ["Approve", ["Approve and execute"], None, True])
def test_a_word_that_is_no_choice_does_not_end_the_card(chat, value):
    (chat.plans / "notes-plan.md").write_text(LONG)
    chat.client.ask(7, asks(LONG))
    (chat.plans / "notes-plan.md").write_text(LONG + " More.")
    assert chat.answer(cards(chat)[0]["elicitationId"], "accept", {"value": value})["error"] == "bad_content"
    assert len(cards(chat)) == 1 and len(chat.state()["elicitations"]) == 1


def test_a_plan_that_is_gone_can_only_be_refined(chat):
    file = chat.plans / "notes-plan.md"
    file.write_text(LONG)
    chat.client.ask(7, asks(LONG))
    file.unlink()
    assert chat.answer(cards(chat)[0]["elicitationId"], "accept", {"value": "Approve and execute"})["error"] == "not_pending"
    now = cards(chat)[1]
    assert now["planCut"] is True and offered(now) == [("Refine plan", "plan_refine")]
    assert now["message"].split("\n", 1)[1] == asks(LONG)["message"].split("\n\n", 1)[1], "what omp had shown, not nothing"


@pytest.mark.parametrize("action, content", [("accept", {"value": "Refine plan"}), ("decline", None)])
def test_a_no_does_not_ask_whether_it_changed(chat, action, content):
    file = chat.plans / "notes-plan.md"
    file.write_text(LONG)
    chat.client.ask(7, asks(LONG))
    file.write_text("another")
    assert chat.answer(cards(chat)[0]["elicitationId"], action, content)["ok"] and len(chat.client.replies) == 1


def test_words_of_another_version_have_no_code_and_need_a_plan_that_is_certain(chat):
    chat.client.ask(7, asks(LONG, values=("Go", "Wait")))
    assert offered(cards(chat)[0]) == [], "nobody knows which one is the yes"
    (chat.plans / "notes-plan.md").write_text(SHORT)
    chat.client.ask(8, asks(SHORT, values=("Go", "Wait")))
    assert offered(cards(chat)[1]) == [("Go", None), ("Wait", None)]


def test_the_state_file_does_not_carry_the_plan(chat):
    (chat.plans / "notes-plan.md").write_text(LONG)
    chat.client.ask(7, asks(LONG))
    assert len(json.dumps(chat.state()["elicitations"])) < 500


def test_the_limit_is_what_a_permission_may_show():
    assert wire._INPUT_MAX_CHARS == 64 * 1024
