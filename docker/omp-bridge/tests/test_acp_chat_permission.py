#!/usr/bin/env python3
"""A permission is asked in the chat and answered there. No answer is never a
yes: whatever ends the waiting, omp hears "no" and the chat says why."""
from __future__ import annotations

import json
import sys
import threading
import time
from pathlib import Path

import pytest

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
sys.path.insert(0, str(HERE.parent))

import acp_chat  # noqa: E402
import acp_client  # noqa: E402
from test_acp_chat import SESSION_RESULT, make_session, read_lines  # noqa: E402
from test_acp_chat_elicitation import SELECT_PARAMS, ElicitingClient  # noqa: E402

OPTIONS = [
    {"optionId": "allow_once", "name": "Allow once", "kind": "allow_once"},
    {"optionId": "allow_always", "name": "Always allow", "kind": "allow_always"},
    {"optionId": "reject_once", "name": "Reject", "kind": "reject_once"},
    {"optionId": "reject_always", "name": "Always reject", "kind": "reject_always"},
]


def wants(call="call_1", kind="execute", options=OPTIONS, title="$ rm -r build"):
    return {"sessionId": "sid-1", "options": options, "toolCall": {
        "toolCallId": call, "kind": kind, "title": title, "rawInput": {"command": "rm -r build"}}}


class Asking(ElicitingClient):
    def on_permission_request(self, cb):
        self.ask = cb

    def permit(self, request_id, option_id):
        self.replies.append((request_id, option_id))

    def refuse(self, request_id):
        self.replies.append((request_id, None))


@pytest.fixture
def chat(tmp_path, monkeypatch):
    """A turn that runs until ``chat.gate`` opens, with the policy ``ask``."""
    gate = threading.Event()
    client = Asking(session_result=SESSION_RESULT, turns=[{"chunks": ["x"], "gate": gate}] * 3)
    sess = make_session(tmp_path, client, elicitation=True, permission_policy="ask")
    sess.start()
    sess.gate, sess.client, sess.said = gate, client, []
    real = sess._journal_do
    monkeypatch.setattr(sess, "_journal_do", lambda what, *a, **k: (sess.said.append((what, *a, *k.items())), real(what, *a, **k))[1])
    sess.prompt("go", origin="operator")
    for _ in range(200):
        if any(c[0] == "prompt" for c in client.calls):
            break
        time.sleep(0.01)
    yield sess
    gate.set()
    sess.close()


def card(sess):
    rows = sess.state()["elicitations"]
    assert len(rows) == 1, rows
    return rows[0]["id"]


def ends(sess) -> list[dict]:
    return [x["data"] for x in read_lines(sess.transcript_path) if x.get("customType") == "acp-elicitation-result"]


def closed(sess) -> list[tuple]:
    return [x[2:] for x in sess.said if x[0] == "request_closed"]


def clocks(sess) -> list:
    return [e["timer"] for e in sess._elicitations.values() if "timer" in e]


@pytest.mark.parametrize("choice", ["allow_once", "allow_always", "reject_once", "reject_always"])
def test_the_operators_choice_reaches_omp_as_it_is(chat, choice):
    assert chat.client.ask(7, wants()) is None and chat.client.replies == [], "nobody has answered yet"
    asked = [x["data"] for x in read_lines(chat.transcript_path) if x.get("customType") == "acp-elicitation"]
    assert [o["title"] for o in asked[0]["schema"]["properties"]["choice"]["oneOf"]] == [o["name"] for o in OPTIONS]
    assert asked[0]["message"] == "$ rm -r build" and asked[0]["input"] == {"command": "rm -r build"}
    assert {o["const"] for o in asked[0]["schema"]["properties"]["choice"]["oneOf"] if o.get("lasts")} == {"allow_always", "reject_always"}
    clock = clocks(chat)[0]
    assert chat.answer(card(chat), "accept", {"choice": choice}) == {"ok": True, "status": "answered"}
    assert clock.finished.is_set(), "no clock runs on for ten minutes"
    assert chat.client.replies == [(7, choice)] and chat.state()["elicitations"] == []
    assert closed(chat) == [("answered", ("answer", {"choice": choice}))]


@pytest.mark.parametrize("action", ["decline", "cancel"])
@pytest.mark.parametrize("options, heard", [(OPTIONS, "reject_once"), (OPTIONS[:2], None)])
def test_no_is_a_no(chat, action, options, heard):
    chat.client.ask(7, wants(options=options))
    assert chat.answer(card(chat), action)["ok"] and chat.client.replies == [(7, heard)]


@pytest.mark.parametrize("content", [None, {}, {"choice": "allow_everything"}, {"choice": True}, {"choice": "allow_once", "more": "x"}])
def test_what_was_not_offered_is_refused_and_it_stays_open(chat, content):
    chat.client.ask(7, wants())
    assert chat.answer(card(chat), "accept", content)["error"] == "bad_content"
    assert chat.client.replies == [] and card(chat)


def _shown(chat) -> dict:
    return [x["data"] for x in read_lines(chat.transcript_path) if x.get("customType") == "acp-elicitation"][-1]


def test_a_long_command_is_shown_whole_or_said_to_be_cut(chat):
    """The title ends after 200 characters, and nobody sees that."""
    long = "echo " + "x" * 5000 + "; rm -r /"
    chat.client.ask(7, {**wants(title="$ " + long), "toolCall": {"toolCallId": "c", "title": "$ " + long, "rawInput": {"command": long}}})
    assert _shown(chat)["input"] == {"command": long} and "inputCut" not in _shown(chat)
    chat.client.ask(8, {**wants(), "toolCall": {"toolCallId": "d", "rawInput": {"command": "x" * 70_000}}})
    assert _shown(chat)["inputCut"] is True and "input" not in _shown(chat)
    chat.client.ask(9, {**wants(), "toolCall": {"toolCallId": "e", "title": "Something"}})
    assert _shown(chat)["inputCut"] is True, "a title alone can be cut, so it is never all"
    chat.client.ask(10, {**wants(), "toolCall": {"toolCallId": "f", "title": "$ " + long}})
    assert _shown(chat)["title"].endswith("…") and _shown(chat)["inputCut"] is True
    chat.client.ask(11, {**wants(), "toolCall": {"toolCallId": "g", "rawInput": "rm -r /"}})
    assert _shown(chat)["input"] == "rm -r /" and "inputCut" not in _shown(chat)


def test_an_answer_to_the_first_asking_is_none_to_the_second(tmp_path):
    """The same call with another command, and a yes that is still on its way.
    With a journal, which names a request by its call."""
    gate = threading.Event()
    client = Asking(session_result=SESSION_RESULT, turns=[{"chunks": ["x"], "gate": gate}])
    sess = make_session(tmp_path, client, elicitation=True, permission_policy="ask", journal=True)
    sess.start()
    sess.prompt("go", origin="operator")
    for _ in range(200):
        if any(c[0] == "prompt" for c in client.calls):
            break
        time.sleep(0.01)
    client.ask(7, wants())
    first = card(sess)
    client.ask(8, {**wants(), "toolCall": {"toolCallId": "call_1", "kind": "execute", "rawInput": {"command": "rm -r /"}}})
    assert first.startswith("perm:") and card(sess) == first + ":2"
    assert sess.answer(first, "accept", {"choice": "allow_once"}) == {"ok": False, "error": "not_pending"}
    client.ask(9, wants())
    assert card(sess) == first + ":3", "also when the first command comes back"
    assert client.replies == [(7, None), (8, None)]
    assert sess.answer(card(sess), "accept", {"choice": "allow_once"})["ok"] and client.replies[2:] == [(9, "allow_once")]
    lines = [x for x in read_lines(next(tmp_path.rglob("journal/*.jsonl"))) if x["type"].startswith("request_")]
    assert [(x["key"].removeprefix(f"req:{first}"), x["type"], x.get("status")) for x in lines] == [
        ("", "request_opened", None), ("", "request_closed", "expired"),
        (":2", "request_opened", None), (":2", "request_closed", "expired"),
        (":3", "request_opened", None), (":3", "request_closed", "answered")]
    gate.set()
    sess.close()


def test_what_lasts_says_for_what(chat, monkeypatch):
    monkeypatch.setattr(chat, "_resolve_tool_name", {"call_1": "bash"}.get)
    chat.client.ask(7, wants())
    shown = _shown(chat)
    for one, beside in zip(shown["schema"]["properties"]["choice"]["oneOf"], shown["choices"], strict=True):
        lasts = one["const"].endswith("_always")
        assert one.get("covers") == beside.get("covers") == ({"tool": "bash", "until": "session"} if lasts else None)


def test_the_turn_ends(chat):
    chat.client.ask(7, wants())
    chat.gate.set()
    assert chat.wait_idle(5)
    assert chat.client.replies == [(7, None)] and closed(chat) == [("expired", ("reason", "turn_ended"))]
    assert chat.answer("perm-x", "accept", {"choice": "allow_once"}) == {"ok": False, "error": "not_pending"}


def test_stop_closes_it_at_once(chat):
    """omp waits for the answer: its turn would not end before."""
    chat.client.ask(7, wants())
    key, clock = card(chat), clocks(chat)[0]
    chat.cancel()
    for _ in range(100):
        if chat.client.replies:
            break
        time.sleep(0.01)
    assert chat.client.replies == [(7, None)] and closed(chat) == [("expired", ("reason", "stopped"))]
    assert chat.answer(key, "accept", {"choice": "allow_once"})["error"] == "not_pending"
    assert [e["status"] for e in ends(chat)] == ["expired"] and clock.finished.is_set()


@pytest.mark.parametrize("journal", [True, False])
def test_asked_once_more_about_the_same_call_there_is_one_card(chat, monkeypatch, journal):
    if journal:  # it names a request by its call
        monkeypatch.setattr(chat, "_journal_do", lambda what, *a, **k: "perm:t-1:call_1" if what == "permission_opened" else None)
    chat.client.ask(7, wants())
    clock = clocks(chat)[0]
    chat.client.ask(8, wants())
    assert chat.client.replies == [(7, None)] and clock.finished.is_set(), "the first asking is a no"
    assert chat.answer(card(chat), "accept", {"choice": "allow_once"})["ok"] and chat.client.replies[1:] == [(8, "allow_once")]


def test_nobody_answers_in_time(chat, monkeypatch):
    monkeypatch.setattr(chat, "PERMISSION_WAITS_S", 0.1)
    chat.client.ask(7, wants())
    time.sleep(0.4)
    assert chat.client.replies == [(7, None)] and closed(chat) == [("expired", ("reason", "timeout"))]
    chat.client.ask(8, wants("call_2"))
    assert chat.answer(card(chat), "accept", {"choice": "allow_once"})["ok"]
    time.sleep(0.3)
    assert chat.client.replies[1:] == [(8, "allow_once")], "its clock is stopped"


def test_the_agent_is_gone(chat, monkeypatch):
    chat.client.ask(7, wants())

    def gone(*_a):
        raise acp_client.ACPError("omp acp child exited (code -9)")

    monkeypatch.setattr(chat.client, "permit", gone)
    assert chat.answer(card(chat), "accept", {"choice": "allow_once"})["error"] == "not_pending"
    assert closed(chat) == [("expired", ("reason", "agent_gone"))]


def test_a_daemon_that_starts_anew_closes_what_was_open(chat, tmp_path):
    chat.client.ask(7, wants())
    key, client = card(chat), Asking(session_result=SESSION_RESULT)
    chat.close()
    again = make_session(tmp_path, client, elicitation=True, permission_policy="ask")
    again.start()
    try:
        assert ends(again)[-1]["status"] == "expired" and again.answer(key, "accept", {"choice": "allow_once"})["error"] == "not_pending"
    finally:
        again.close()


def test_two_at_once_and_a_question_do_not_mix(chat):
    chat.client.ask(7, wants("call_1"))
    chat.client.ask(8, wants("call_2", title="$ ls"))
    chat.client._elicit(9, SELECT_PARAMS)
    rows = {r["message"]: r["id"] for r in chat.state()["elicitations"]}
    assert chat.answer(rows["$ ls"], "accept", {"choice": "allow_once"})["ok"]
    assert chat.answer(rows["Which database?"], "accept", {"value": "SQLite"})["ok"]
    assert chat.client.replies == [(8, "allow_once"), (9, {"action": "accept", "content": {"value": "SQLite"}})]
    assert card(chat) == rows["$ rm -r build"]
    chat.client.ask(10, wants("call_3"))
    chat._expire_elicitations("timeout", only=rows["$ rm -r build"])
    assert len(chat.state()["elicitations"]) == 1 and chat.client.replies[2:] == [(7, None)], "only the one whose time is up"


@pytest.mark.parametrize("kind, said", [("execute", acp_client.ALLOW_ALWAYS), ("edit", acp_client.ALLOW_ALWAYS),
                                        ("switch_mode", acp_client.REJECT_ONCE), ("", acp_client.REJECT_ONCE)])
def test_yolo_answers_what_it_answered_before_and_asks_nobody(chat, kind, said):
    chat._permission_policy = "yolo"
    assert chat.client.ask(7, wants(kind=kind)) == said and chat.state()["elicitations"] == []


def test_one_without_a_choice_is_a_no(chat):
    assert chat.client.ask(7, wants(options=[{"name": "?"}])) == acp_client.REJECT_ONCE and chat.state()["elicitations"] == []


def test_a_setting_waits_for_the_answer(chat):
    chat.client.ask(7, wants())
    assert chat.config("mode", "plan")["error"] in ("question_open", "busy")


# -- the wire ---------------------------------------------------------------


def _wire(cb):
    client, sent = acp_client.ACPClient(command=["true"]), []
    client._send_raw = sent.append
    client.on_permission_request(cb)
    client._dispatch({"jsonrpc": "2.0", "id": 3, "method": "session/request_permission", "params": wants()})
    return client, sent


def test_the_reader_does_not_wait_and_the_answers_have_acps_form():
    client, sent = _wire(lambda rid, params: None)
    assert sent == []
    client.permit(3, "allow_once")
    client.refuse(4)
    assert [m["result"] for m in sent] == [
        {"outcome": {"outcome": "selected", "optionId": "allow_once"}}, {"outcome": {"outcome": "cancelled"}}]


def test_a_broken_asker_is_a_no():
    def broken(rid, params):
        raise RuntimeError("x")

    _, sent = _wire(broken)
    assert sent[0]["result"]["outcome"]["optionId"] == "reject_once"


if __name__ == "__main__":
    sys.exit(pytest.main([__file__, "-q"]))
