"""A plan is approved only when all of it can be read. omp asks with its first
twelve lines (18.14.2); the whole plan lies in a file of the session, and after
a yes the agent works from that file."""
from __future__ import annotations

import json
import os
import sys
from pathlib import Path

import pytest

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
sys.path.insert(0, str(HERE.parent))

import acp_chat_events as wire  # noqa: E402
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


def test_a_plan_that_is_gone_can_only_be_refined(chat):
    file = chat.plans / "notes-plan.md"
    file.write_text(LONG)
    chat.client.ask(7, asks(LONG))
    file.unlink()
    assert chat.answer(cards(chat)[0]["elicitationId"], "accept", {"value": "Approve and execute"})["error"] == "not_pending"
    assert cards(chat)[1]["planCut"] is True and offered(cards(chat)[1]) == [("Refine plan", "plan_refine")]


@pytest.mark.parametrize("action, content", [("accept", {"value": "Refine plan"}), ("decline", None)])
def test_a_no_does_not_ask_whether_it_changed(chat, action, content):
    file = chat.plans / "notes-plan.md"
    file.write_text(LONG)
    chat.client.ask(7, asks(LONG))
    file.write_text("another")
    assert chat.answer(cards(chat)[0]["elicitationId"], action, content)["ok"] and len(chat.client.replies) == 1


def test_words_of_another_version_have_no_code_and_the_first_is_the_yes(chat):
    chat.client.ask(7, asks(LONG, values=("Go", "Wait")))
    assert offered(cards(chat)[0]) == [("Wait", None)]
    (chat.plans / "notes-plan.md").write_text(SHORT)
    chat.client.ask(8, asks(SHORT, values=("Go", "Wait")))
    assert offered(cards(chat)[1]) == [("Go", None), ("Wait", None)]


def test_the_state_file_does_not_carry_the_plan(chat):
    (chat.plans / "notes-plan.md").write_text(LONG)
    chat.client.ask(7, asks(LONG))
    assert len(json.dumps(chat.state()["elicitations"])) < 500


def test_the_limit_is_what_a_permission_may_show():
    assert wire._INPUT_MAX_CHARS == 64 * 1024
