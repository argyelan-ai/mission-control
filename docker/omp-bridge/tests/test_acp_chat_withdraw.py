"""`withdraw` and `delivery`: one message by its id (ADR-117 §5.2).

A message that was taken back never runs, one that runs was never taken back —
whatever moment the operator picks, and wherever the message waits.
"""
from __future__ import annotations

import json
import os
import sys
import threading
import time

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import acp_chat  # noqa: E402
import acp_chat_delivery  # noqa: E402
import acp_chat_pool  # noqa: E402
from test_acp_chat import FakeClient, SESSION_RESULT, make_session, read_lines  # noqa: E402
from test_acp_chat_interrupted import wait_for  # noqa: E402
from test_acp_chat_journal import kill, lines, real, shows_a_hole  # noqa: E402,F401
from test_acp_chat_many_chats import A, DEFAULT_CHAT, FakeMc, Harness, SlowClient, _cards  # noqa: E402

LEDGER = acp_chat_delivery.FILENAME
#: The turn ran to its end (the fake says nothing unless told to).
DONE = ("answered", "empty_turn")


def prompts(client):
    return [c[2] for c in client.calls if c[0] == "prompt"]


def ask(sess, op, message_id):
    return acp_chat.dispatch(sess, {"op": op, "messageId": message_id})


def refused(answer):
    """Sent again after it was taken back."""
    return answer["ok"] is False and answer["error"] == "message_withdrawn" and "duplicate" not in answer


def held(tmp, journal=False, n=2):
    """A chat whose first turn runs, with `n` messages behind it."""
    gate = threading.Event()
    client = FakeClient(session_result=SESSION_RESULT, turns=[{"chunks": ["one"], "gate": gate}])
    sess = make_session(tmp, client, journal=journal)
    sess.start()
    sess.prompt("m0", mode="queue", message_id="m-0")
    assert wait_for(lambda: prompts(client) == ["m0"])
    for i in range(1, n + 1):
        assert sess.prompt(f"m{i}", mode="queue", message_id=f"m-{i}")["queued"]
    return sess, client, gate


# ---- a chat that is open ------------------------------------------------------------------


@pytest.mark.parametrize("journal", [False, True])
def test_one_waiting_message_is_taken_back_and_the_others_run(tmp_path, journal):
    sess, client, gate = held(tmp_path, journal)
    assert ask(sess, "delivery", "m-1") == {
        "ok": True, "messageId": "m-1", "delivery": {"state": "queued", "attempt": 1}}
    back = {"ok": True, "messageId": "m-1", "text": "m1",
            "delivery": {"state": "ended", "attempt": 1, "reason": "withdrawn"}}
    assert ask(sess, "withdraw", "m-1") == back
    assert [q["text"] for q in json.loads(sess.state_file.read_text())["queue"]] == ["m2"]
    assert ask(sess, "withdraw", "m-1") == back, "asked again: the same answer, with the text"
    for text in ("m1", "other words"):
        assert refused(sess.prompt(text, mode="queue", message_id="m-1"))
    gate.set()
    assert sess.wait_idle(5)
    assert prompts(client) == ["m0", "m2"]
    assert ask(sess, "delivery", "m-2")["delivery"]["reason"] in DONE
    if journal:
        said = [(x["id"], x["status"]) for x in lines(tmp_path, "message") if x["id"] == "m-1"]
        assert said == [("m-1", "accepted"), ("m-1", "withdrawn")]
        assert "m-1" not in [x.get("message") for x in lines(tmp_path, "turn_started")]
    sess.close()


def test_what_the_agent_has_is_not_taken_back(tmp_path):
    sess, client, gate = held(tmp_path, n=0)
    assert ask(sess, "withdraw", "m-0") == {
        "ok": False, "error": "already_running", "messageId": "m-0",
        "delivery": {"state": "handed_over", "attempt": 1}}
    gate.set()
    assert sess.wait_idle(5)
    done = ask(sess, "withdraw", "m-0")
    assert done["error"] == "not_waiting" and done["delivery"]["reason"] in DONE
    assert ask(sess, "delivery", "m-9") == {
        "ok": False, "error": "message_unknown", "messageId": "m-9", "certain": True, "since": None}
    for op in ("withdraw", "delivery"):
        assert ask(sess, op, "../x")["error"] == ask(sess, op, None)["error"] == "bad_message_id"
    sess.close()


@pytest.mark.parametrize("journal", [False, True])
def test_an_id_nobody_knows_is_remembered_so_a_late_message_does_not_run(tmp_path, journal):
    client = FakeClient(session_result=SESSION_RESULT)
    sess = make_session(tmp_path, client, journal=journal)
    sess.start()
    gone = {"ok": True, "messageId": "late", "text": None,
            "delivery": {"state": "ended", "attempt": 1, "reason": "withdrawn"}}
    assert ask(sess, "withdraw", "late") == gone == ask(sess, "withdraw", "late")
    assert refused(sess.prompt("came late", message_id="late"))
    sess.close()
    again = make_session(tmp_path, client, journal=journal)
    again.start()
    assert refused(again.prompt("came later", message_id="late")) and prompts(client) == []
    again.close()


def test_a_text_too_much_to_keep_is_never_given_back_in_part(tmp_path, monkeypatch):
    monkeypatch.setattr(acp_chat_delivery, "KEEP_TEXT_CHARS", 10)
    sess, _, gate = held(tmp_path, n=2)
    assert [ask(sess, "withdraw", f"m-{i}")["text"] for i in (1, 2, 1, 2)] == ["m1", "m2", "m1", "m2"]
    sess.prompt("x" * 11, mode="queue", message_id="big")
    assert ask(sess, "withdraw", "big")["text"] == "x" * 11, "the first time it is all there"
    assert ask(sess, "withdraw", "big") == {**ask(sess, "withdraw", "big"), "ok": True, "text": None}
    gate.set()
    sess.close()


# ---- stop and take back, in one call ----------------------------------------------------------


@pytest.mark.parametrize("journal", [False, True])
def test_stop_that_takes_back_leaves_nothing_to_run_and_loses_no_text(tmp_path, journal):
    client = FakeClient(session_result=SESSION_RESULT, turns=[
        {"chunks": ["one"], "block": True, "stopReason": "cancelled"}])
    sess = make_session(tmp_path, client, journal=journal)
    sess.start()
    sess.prompt("m0", mode="queue", message_id="m-0")
    assert wait_for(lambda: prompts(client) == ["m0"])
    long = "a long text " * 200
    sess.prompt(long, mode="queue", message_id="m-1")
    sess.prompt("without an id", mode="queue")
    sess.new_session(mode="queue")
    answers, both = [], threading.Barrier(2)

    def stop():
        both.wait()
        answers.append(acp_chat.dispatch(sess, {"op": "cancel", "takeBack": True}))

    pair = [threading.Thread(target=stop) for _ in range(2)]
    [t.start() for t in pair], [t.join() for t in pair]
    assert sorted((a["withdrawn"] for a in answers), key=len) == [[], [
        {"messageId": "m-1", "text": long}, {"messageId": None, "text": "without an id"},
        {"messageId": None, "text": "/new"}]]
    assert sess.wait_idle(5) and prompts(client) == ["m0"]
    assert sess.state()["queue"] == [] and refused(sess.prompt(long, message_id="m-1"))
    assert ask(sess, "withdraw", "m-1")["text"] == long
    assert sess.prompt("next", message_id="m-2")["ok"] and sess.wait_idle(5)
    assert prompts(client) == ["m0", "next"]
    if journal:
        assert [x["reason"] for x in lines(tmp_path, "turn_ended")][0] == "cancelled"
        assert "withdrawn" in [x["status"] for x in lines(tmp_path, "message") if x["id"] == "m-1"]
    sess.close()


def test_stop_comes_first_no_waiting_message_starts_between(tmp_path):
    """The turn ends in the very moment of the call: 40 times."""
    client = FakeClient(session_result=SESSION_RESULT)
    sess = make_session(tmp_path, client)
    sess.start()
    for i in range(40):
        gate, before = threading.Event(), len(client.calls)
        client.turns = [{"chunks": ["x"], "gate": gate}]
        sess.prompt("first", mode="queue", message_id=f"f-{i}")
        assert wait_for(lambda: len(client.calls) > before)
        for part in "ab":
            sess.prompt(f"{part}{i}", mode="queue", message_id=f"{part}-{i}")
        gate.set()
        time.sleep((i % 10) * 0.0004)
        back = {m["messageId"] for m in sess.cancel(take_back=True)["withdrawn"]}
        assert sess.wait_idle(5)
        ran = {f"{part}-{i}" for part in "ab" if f"{part}{i}" in prompts(client)}
        # Begun, and stopped before the agent had it: it stands in the chat
        # as a stopped one, like one that is stopped while it runs.
        stopped = {m for m in (f"a-{i}", f"b-{i}") if (ask(sess, "delivery", m).get("delivery") or {}).get("reason") == "cancelled"} - ran
        assert back | ran | stopped == {f"a-{i}", f"b-{i}"} and not back & ran and not back & stopped
        assert sess.state()["queue"] == []
    sess.close()


def test_stop_without_the_wish_leaves_waiting_messages_alone(tmp_path):
    sess, _, gate = held(tmp_path, n=1)
    assert acp_chat.dispatch(sess, {"op": "cancel"}) == {"ok": True}
    gate.set()
    assert sess.wait_idle(5) and [q["text"] for q in sess.state()["queue"]] == ["m1"]
    assert acp_chat.dispatch(sess, {"op": "cancel", "takeBack": True})["withdrawn"] == [
        {"messageId": "m-1", "text": "m1"}], "also when nothing runs any more"
    sess.close()


def turn_of(sess):
    (turn,) = sess._journal_do("open_turns")
    return turn


@pytest.mark.parametrize("journal", [False, True])
def test_a_stop_takes_back_mine_and_the_others_are_lost(tmp_path, journal):
    """m-1 is this device's, m-2 another one's. "gone" waits no more."""
    sess, client, gate = held(tmp_path, journal, n=3)
    said = acp_chat.dispatch(sess, {"op": "cancel", "takeBack": ["m-1", "m-0", "gone"]})
    assert said == {"ok": True, "withdrawn": [{"messageId": "m-1", "text": "m1"}], "lost": ["m-2", "m-3"]}
    gate.set()
    assert sess.wait_idle(5) and sess.state()["queue"] == [] and prompts(client) == ["m0"]
    assert ask(sess, "delivery", "m-2")["delivery"] == {"state": "lost", "attempt": 1, "reason": "cancelled"}
    if journal:
        lines = [x for x in read_lines(next(tmp_path.rglob("journal/*.jsonl"))) if x["type"] == "message" and x["status"] != "accepted"]
        assert [(x["id"], x["status"], x.get("reason")) for x in lines] == [
            ("m-1", "withdrawn", None), ("m-2", "lost", "cancelled"), ("m-3", "lost", "cancelled")]
    assert sess.prompt("m2", mode="queue", message_id="m-2")["ok"], "sent again under its id"
    assert sess.wait_idle(5) and prompts(client) == ["m0", "m2"] and refused(sess.prompt("m1", message_id="m-1"))
    assert ask(sess, "withdraw", "m-3")["ok"], "or thrown away"
    sess.close()


def test_a_stop_for_one_turn_never_hits_the_next(tmp_path):
    sess, client, gate = held(tmp_path, True, n=1)
    first = turn_of(sess)
    client.turns, gate_2 = [{"chunks": ["x"], "gate": (gate_2 := threading.Event())}], gate_2
    gate.set()
    assert wait_for(lambda: prompts(client) == ["m0", "m1"])
    sess.prompt("m2", mode="queue", message_id="m-2")
    for turn in (first, "", "t-nobody"):
        for all_or_none in ({}, {"takeBack": True}):
            assert acp_chat.dispatch(sess, {"op": "cancel_turn", "turn": turn, **all_or_none}) == {"ok": False, "error": "turn_over"}
    assert not any(c[0] == "cancel" for c in client.calls) and not sess._stop_requested
    assert [q["text"] for q in sess.state()["queue"]] == ["m2"], "nothing was touched"
    said = acp_chat.dispatch(sess, {"op": "cancel_turn", "turn": turn_of(sess), "takeBack": ["m-2"]})
    assert said == {"ok": True, "withdrawn": [{"messageId": "m-2", "text": "m2"}]}
    gate_2.set()
    assert sess.wait_idle(5)
    assert acp_chat.dispatch(sess, {"op": "cancel_turn", "turn": first})["error"] == "turn_over", "nothing runs any more"
    sess.close()


def ends(sess, client, gate):
    gate.set()
    assert sess.wait_idle(5)
    return prompts(client)


@pytest.mark.parametrize("journal", [False, True])
def test_a_stop_concerns_what_was_there_when_it_was_pressed(tmp_path, journal):
    """m-1 is mine, m-2 another's; m-3 was written after the press, and the
    Stop goes out late, behind it."""
    sess, client, gate = held(tmp_path, journal, n=3)
    said = acp_chat.dispatch(sess, {"op": "cancel", "takeBack": ["m-1"], "others": ["m-2"]})
    assert said == {"ok": True, "withdrawn": [{"messageId": "m-1", "text": "m1"}], "lost": ["m-2"]}
    assert ends(sess, client, gate) == ["m0", "m3"], "nobody has to write once more"
    assert sess.state()["queue"] == [] and ask(sess, "delivery", "m-3")["delivery"]["reason"] in DONE
    sess.close()


def without_an_id(sess, text, origin="operator"):
    """The key the views know it by: the journal's."""
    assert sess.prompt(text, mode="queue", origin=origin)["queued"]
    return next(j["journalId"] for j in sess._queue if j["text"] == text)


@pytest.mark.parametrize("op", [{"op": "cancel"}, {"op": "cancel_turn", "turn": "t-over"}], ids=["stop", "turn over"])
@pytest.mark.parametrize("odd", [[], [7, None, {"a": [1]}, ["x"], "", "\ud83d"]], ids=["readable", "with nonsense"])
def test_a_message_without_an_id_is_named_by_the_key_the_views_have(tmp_path, op, odd):
    sess, client, gate = held(tmp_path, True, n=1)
    theirs, later = without_an_id(sess, "theirs"), without_an_id(sess, "later")
    said = acp_chat.dispatch(sess, {**op, "takeBack": ["m-1", *odd], "others": [theirs, *odd]})
    assert (said["ok"], said["withdrawn"], said["lost"]) == (True, [{"messageId": "m-1", "text": "m1"}], [theirs])
    assert [j["text"] for j in sess.state()["queue"]] == ["later"], "in neither list: written after the press"
    assert ("cancel" in [c[0] for c in client.calls]) is (op["op"] == "cancel")
    assert ends(sess, client, gate) == ["m0", "later"]
    status = {x["id"]: (x["status"], x.get("reason")) for x in lines(tmp_path) if x["type"] == "message" and x["status"] in ("lost", "withdrawn")}
    assert status[theirs] == ("lost", "cancelled") and later not in status
    sess.close()


def test_one_without_an_id_is_ended_like_before_when_only_the_own_are_named(tmp_path):
    sess, client, gate = held(tmp_path, True, n=0)
    key = without_an_id(sess, "theirs")
    said = acp_chat.dispatch(sess, {"op": "cancel", "takeBack": []})
    assert said == {"ok": True, "withdrawn": [{"messageId": None, "text": "theirs"}]}, "nobody could ask for it later"
    assert ends(sess, client, gate) == ["m0"] and key
    sess.close()


def test_a_word_of_mcs_own_without_an_id_is_dropped_named_or_not(tmp_path):
    sess, client, gate = held(tmp_path, True, n=0)
    named = without_an_id(sess, "one", "nudge")
    without_an_id(sess, "two", "nudge")
    assert acp_chat.dispatch(sess, {"op": "cancel", "takeBack": [], "others": [named]}) == {"ok": True, "withdrawn": []}
    assert ends(sess, client, gate) == ["m0"] and sess.state()["queue"] == []
    sess.close()


@pytest.mark.parametrize("stop", [{}, {"takeBack": True}, {"takeBack": []}, {"takeBack": [], "others": []}], ids=str)
def test_what_is_written_while_the_stop_is_at_work_runs_after_it(tmp_path, stop):
    sess, client, gate = held(tmp_path, n=0)
    acp_chat.dispatch(sess, {"op": "cancel", **stop})
    assert sess.prompt("after", mode="queue", origin="operator", message_id="m-9")["queued"]
    assert ends(sess, client, gate) == ["m0", "after"] and sess.state()["queue"] == []
    sess.close()


def test_what_waited_for_the_opening_when_stop_was_pressed_does_not_undo_it(tmp_path):
    """It is handed over one by one, so it can come in after the Stop."""
    sess, client, gate = held(tmp_path, n=0)
    sess.cancel()
    with sess._lock:
        assert acp_chat_pool.PinnedChatSession.hold(sess, {"text": "from before", "origin": "operator", "messageId": "m-b"})["queued"]
    acp_chat.dispatch(sess, {"op": "cancel", "takeBack": [], "others": []})
    assert ends(sess, client, gate) == ["m0"] and [q["text"] for q in sess.state()["queue"]] == ["from before"], \
        "nor does a second Stop that does not know it"
    sess.close()


@pytest.mark.parametrize("over", [False, True], ids=["while the stop is at work", "beside what it holds"])
@pytest.mark.parametrize("how", ["one by one", "by the list of a stop"])
def test_what_set_it_going_is_taken_back_and_the_held_ones_stay(tmp_path, over, how):
    """A Stop holds m-1. Somebody writes b and takes it back before the
    stopped turn has ended: nobody wants anything any more."""
    sess, client, gate = held(tmp_path, True, n=1)
    sess.cancel()
    if over:  # that turn is over, and a word of MC's own runs beside m-1; its time is up
        sess._stop_requested, sess._beside, sess._stop_is_over = False, True, True
    for message_id in ("b", "c"):
        assert sess.prompt(message_id, mode="queue", origin="operator", message_id=message_id)["queued"]
        if how == "one by one":
            assert ask(sess, "withdraw", message_id)["ok"]
        else:
            said = acp_chat.dispatch(sess, {"op": "cancel_turn", "turn": "t-0", "takeBack": [message_id], "others": []})
            assert [m["messageId"] for m in said["withdrawn"]] == [message_id]
    assert ends(sess, client, gate) == ["m0"] and [q["text"] for q in sess.state()["queue"]] == ["m1"]
    sess.prompt("and now", mode="queue", origin="operator")
    assert wait_for(lambda: prompts(client) == ["m0", "m1", "and now"]) and sess.wait_idle(5)
    sess.close()


def test_one_of_two_is_taken_back_and_the_other_still_sets_it_going(tmp_path):
    sess, client, gate = held(tmp_path, n=1)
    sess.cancel()
    for message_id in ("b", "c"):
        sess.prompt(message_id, mode="queue", origin="operator", message_id=message_id)
    assert ask(sess, "withdraw", "b")["ok"]
    assert ends(sess, client, gate) == ["m0", "m1", "c"]
    sess.close()


def test_what_was_held_before_runs_first(tmp_path):
    sess, client, gate = held(tmp_path, n=2)
    sess.cancel()
    sess.prompt("after", mode="queue", origin="operator")
    assert ends(sess, client, gate) == ["m0", "m1", "m2", "after"]
    sess.close()


def test_mcs_words_do_not_undo_a_stop_and_a_second_one_holds_again(tmp_path):
    sess, client, gate = held(tmp_path, n=1)
    sess.cancel()
    sess.prompt("a task is there", mode="queue", origin="task")
    assert ends(sess, client, gate) == ["m0"], "MC itself does not undo it"
    sess.close()
    sess, client, gate = held(tmp_path / "2", n=0)
    sess.cancel()
    sess.prompt("between", mode="queue", origin="operator")
    sess.cancel()
    assert ends(sess, client, gate) == ["m0"] and [q["text"] for q in sess.state()["queue"]] == ["between"]
    sess.close()


def test_a_second_stop_takes_what_came_between_and_leaves_what_came_after_it(tmp_path):
    sess, client, gate = held(tmp_path, n=0)
    acp_chat.dispatch(sess, {"op": "cancel", "takeBack": [], "others": []})
    sess.prompt("between", mode="queue", origin="operator", message_id="b")
    sess.prompt("after", mode="queue", origin="operator", message_id="a")
    said = acp_chat.dispatch(sess, {"op": "cancel", "takeBack": ["b"], "others": []})
    assert [m["messageId"] for m in said["withdrawn"]] == ["b"] and ends(sess, client, gate) == ["m0", "after"]
    sess.close()


def test_mcs_waiting_word_with_an_id_does_not_go_on_alone(tmp_path):
    sess, client, gate = held(tmp_path, n=0)
    sess.prompt("a task is there", mode="queue", origin="task", message_id="t")
    acp_chat.dispatch(sess, {"op": "cancel", "takeBack": [], "others": []})
    assert ends(sess, client, gate) == ["m0"] and [q["text"] for q in sess.state()["queue"]] == ["a task is there"]
    sess.close()


@pytest.mark.parametrize("jobs", [None, "jobs"])
def test_a_stop_never_starts_what_another_one_holds(tmp_path, jobs):
    """A second device that does not know what waits here presses Stop."""
    sess, client, gate = held(tmp_path, n=2)
    sess._jobs_command = jobs
    sess.cancel()
    assert ends(sess, client, gate) == ["m0"]
    acp_chat.dispatch(sess, {"op": "cancel", "takeBack": [], "others": []})
    time.sleep(0.2)
    assert sess.wait_idle(8) and prompts(client) == ["m0"] and len(sess.state()["queue"]) == 2
    sess.prompt("a person", mode="queue", origin="operator")
    assert wait_for(lambda: prompts(client) == ["m0", "m1", "m2", "a person"]) and sess.wait_idle(5)
    sess.close()


def test_what_came_after_the_hold_goes_on_whatever_the_next_stop_does_not_know(tmp_path):
    sess, client, gate = held(tmp_path, n=1)
    sess.cancel()
    sess.prompt("after", mode="queue", origin="operator", message_id="a")
    acp_chat.dispatch(sess, {"op": "cancel", "takeBack": [], "others": []})
    assert ends(sess, client, gate) == ["m0", "m1", "after"]
    sess.close()


@pytest.mark.parametrize("journal", [True])
def test_a_stop_that_arrives_when_the_next_answer_runs_leaves_it_and_its_lists_count(tmp_path, journal):
    """Pressed while m0 ran. It ended by itself, and what was written then runs."""
    sess, client, gate = held(tmp_path, journal, n=1)
    pressed_at = turn_of(sess)
    client.turns, running = [{"chunks": ["x"], "gate": (running := threading.Event())}], running
    gate.set()
    assert wait_for(lambda: prompts(client) == ["m0", "m1"])
    for message_id in ("mine", "theirs", "later"):
        sess.prompt(message_id, mode="queue", origin="operator", message_id=message_id)
    said = acp_chat.dispatch(sess, {"op": "cancel_turn", "turn": pressed_at, "takeBack": ["mine", "way"], "others": ["theirs"]})
    assert said == {"ok": True, "stopped": False, "reason": "turn_over",
                    "withdrawn": [{"messageId": "mine", "text": "mine"}], "lost": ["theirs"]}
    assert not any(c[0] == "cancel" for c in client.calls)
    assert refused(sess.prompt("on its way", mode="queue", origin="operator", message_id="way"))
    running.set()
    assert sess.wait_idle(5) and prompts(client) == ["m0", "m1", "later"]
    assert ask(sess, "delivery", "m-1")["delivery"]["reason"] in DONE, "the answer was not broken off"
    sess.close()


def test_sent_again_it_is_not_the_one_the_stop_has_ended(tmp_path):
    sess, client, gate = held(tmp_path, n=0)
    acp_chat.dispatch(sess, {"op": "cancel", "takeBack": [], "others": ["x"]})
    again = {"op": "prompt", "mode": "queue", "origin": "operator", "text": "x", "messageId": "x", "again": True}
    assert acp_chat.dispatch(sess, again)["delivery"]["state"] == "queued"
    assert ends(sess, client, gate) == ["m0", "x"]
    sess.close()


def test_what_a_stop_named_and_comes_only_now_is_lost_and_can_be_sent_again(tmp_path):
    sess, client, gate = held(tmp_path, n=0)
    acp_chat.dispatch(sess, {"op": "cancel", "takeBack": [], "others": ["late"]})
    said = sess.prompt("of another", mode="queue", origin="operator", message_id="late")
    assert said["ok"] and said["delivery"] == {"state": "lost", "attempt": 1, "reason": "cancelled"}
    assert ends(sess, client, gate) == ["m0"] and sess.state()["queue"] == []
    again = sess.prompt("of another", mode="queue", origin="operator", message_id="late")
    assert again["delivery"]["attempt"] == 2 and sess.wait_idle(5) and prompts(client) == ["m0", "of another"]
    sess.close()


@pytest.mark.parametrize("gap", [0, 0.2])
def test_my_own_message_that_was_still_being_sent_at_the_press_never_runs(tmp_path, gap):
    """Named in the Stop, and it reaches the agent only after it."""
    sess, client, gate = held(tmp_path, n=0)
    said = acp_chat.dispatch(sess, {"op": "cancel", "takeBack": ["mine"], "others": []})
    assert said == {"ok": True, "withdrawn": []}, "nobody here has it yet"
    time.sleep(gap)
    assert refused(sess.prompt("still being sent", mode="queue", origin="operator", message_id="mine"))
    assert sess.prompt("written after", mode="queue", origin="operator", message_id="new")["queued"]
    assert ends(sess, client, gate) == ["m0", "written after"]
    back = ask(sess, "withdraw", "mine")
    assert (back["ok"], back["text"]) == (True, "still being sent"), "whoever asks for it gets the words"
    assert refused(sess.prompt("still being sent", mode="queue", message_id="mine")), "for good"
    sess.close()


def test_my_own_message_on_its_way_to_a_chat_that_opens_never_runs(pool, monkeypatch):
    reached, go_on, begin = threading.Event(), threading.Event(), FakeClient.initialize
    h = pool()
    monkeypatch.setattr(FakeClient, "initialize", lambda self, *a, **k: (reached.set(), go_on.wait(10), begin(self, *a, **k))[2])
    assert send(h, "first", "m-1")["ok"] and reached.wait(5)
    h.send({"op": "cancel", "chatId": A, "takeBack": ["mine"], "others": ["m-1"]})
    assert refused(send(h, "still being sent", "mine"))
    assert send(h, "new", "m-2")["ok"]
    go_on.set()
    assert wait_for(lambda: h.chat(A) is not None and prompts(h.clients[-1]) == ["new"]) and h.chat(A).wait_idle(5)
    assert refused(send(h, "still being sent", "mine")) and one(h, "withdraw", "mine")["ok"]


def test_a_minute_later_it_is_a_message_like_any_other(tmp_path, monkeypatch):
    sess, client, gate = held(tmp_path, n=0)
    acp_chat.dispatch(sess, {"op": "cancel", "takeBack": [], "others": ["late"]})
    monkeypatch.setattr(acp_chat, "ON_ITS_WAY_S", 0.0)
    assert sess.prompt("x", mode="queue", origin="operator", message_id="late")["delivery"]["state"] == "queued"
    assert ends(sess, client, gate) == ["m0", "x"]
    sess.close()


def _omp_begins_by_itself(sess):
    sess._on_report({"type": "message", "session": sess._session_id, "run": "r1", "id": "n1", "parent": None,
                     "role": "custom", "custom": "async-result", "by": "agent", "text": "done"})
    return turn_of(sess)


def test_a_stop_for_omps_own_turn_does_not_break_off_ours(tmp_path):
    """omp has one stop for both."""
    gate = threading.Event()
    client = FakeClient(session_result=SESSION_RESULT, turns=[{"chunks": ["x"], "gate": gate}])
    sess = make_session(tmp_path, client, journal=True)
    sess.start()
    own = _omp_begins_by_itself(sess)
    sess.prompt("mine", mode="queue", message_id="m-1")
    assert wait_for(lambda: prompts(client) == ["mine"])
    sess.prompt("waits", mode="queue", message_id="m-2")
    assert acp_chat.dispatch(sess, {"op": "cancel_turn", "turn": own}) == {"ok": False, "error": "turn_not_alone"}
    assert not any(c[0] == "cancel" for c in client.calls) and not sess._stop_requested
    assert [q["text"] for q in sess.state()["queue"]] == ["waits"]
    ours = next(t for t, whose in sess._journal_do("open_turns").items() if whose == "prompt")
    said = acp_chat.dispatch(sess, {"op": "cancel_turn", "turn": own, "takeBack": ["m-2"], "others": []})
    assert said == {"ok": True, "stopped": False, "reason": "turn_not_alone", "withdrawn": [{"messageId": "m-2", "text": "waits"}]}
    assert not any(c[0] == "cancel" for c in client.calls) and not sess._stop_requested, "its lists count, and ours runs on"
    assert sess.cancel(turn=ours) == {"ok": True}, "ours can be stopped by its own name"
    gate.set()
    assert sess.wait_idle(5)
    sess.close()


def test_omps_own_turn_alone_is_stopped(tmp_path):
    client = FakeClient(session_result=SESSION_RESULT)
    sess = make_session(tmp_path, client, journal=True)
    sess.start()
    assert sess.cancel(turn=_omp_begins_by_itself(sess)) == {"ok": True}
    assert sess.wait_idle(8)
    sess.close()


def test_without_a_journal_nobody_can_say_which_turn_it_is(tmp_path):
    sess, client, gate = held(tmp_path, False)
    assert acp_chat.dispatch(sess, {"op": "cancel_turn", "turn": "t-1", "takeBack": []}) == {"ok": False, "error": "unsupported"}
    assert not sess._stop_requested and len(sess.state()["queue"]) == 2
    gate.set()
    assert sess.wait_idle(5)
    sess.close()


@pytest.mark.parametrize("take_back", [True, ["m-1"]])
def test_mcs_own_words_come_back_to_nobody(tmp_path, take_back):
    sess, _client, gate = held(tmp_path, n=1)
    assert sess.prompt("a task is there", mode="queue", origin="task")["queued"]
    assert sess.prompt("of a person", mode="queue", origin="operator")["queued"]
    assert sess.cancel(take_back=take_back)["withdrawn"] == [
        {"messageId": "m-1", "text": "m1"}, {"messageId": None, "text": "of a person"}]
    assert sess.state()["queue"] == []
    gate.set()
    assert sess.wait_idle(5)
    sess.close()


def test_mcs_own_words_come_back_to_nobody_before_the_start(tmp_path):
    sess = real(tmp_path)
    sess.open_later()
    assert sess.prompt("a task is there", origin="task")["ok"] and sess.prompt("mine", origin="operator")["ok"]
    assert sess.cancel(take_back=True)["withdrawn"] == [{"messageId": None, "text": "mine"}]
    sess.close()


def test_in_the_moment_the_next_turn_starts_the_stop_hits_its_own_or_none(tmp_path):
    client = FakeClient(session_result=SESSION_RESULT)
    sess = make_session(tmp_path, client, journal=True)
    sess.start()
    outcomes = set()
    for i in range(60):
        gate, before = threading.Event(), len(client.calls)
        client.turns = [{"chunks": ["x"], "gate": gate}]
        sess.prompt(f"a{i}", mode="queue", message_id=f"a-{i}")
        assert wait_for(lambda: len(client.calls) > before)
        turn = turn_of(sess)
        sess.prompt(f"b{i}", mode="queue", message_id=f"b-{i}")
        gate.set()
        time.sleep((i % 12) * 0.0004)
        stopped = sess.cancel(turn=turn)["ok"]
        assert sess.wait_idle(5)
        ran = f"b{i}" in prompts(client)
        assert ran is not stopped, "stopped: the next one is held. Over: it runs, untouched"
        assert not ran or ask(sess, "delivery", f"b-{i}")["delivery"]["reason"] in ("answered", "empty_turn")
        outcomes.add(stopped)
        sess.cancel(take_back=True)
        assert sess.wait_idle(5)
    assert outcomes == {True, False}
    sess.close()


def test_what_cannot_be_recorded_stays_and_is_named(tmp_path, monkeypatch):
    sess, client, gate = held(tmp_path, n=1)

    def full(self, rows, *_a):
        raise acp_chat_delivery.NotRecorded("No space left on device")

    monkeypatch.setattr(acp_chat_delivery.DeliveryLedger, "_write", full)
    assert sess.cancel(take_back=True) == {"ok": True, "withdrawn": [], "kept": ["m-1"]}
    gate.set()
    assert sess.wait_idle(5) and [q["text"] for q in sess.state()["queue"]] == ["m1"]
    monkeypatch.undo()
    sess.close()


def test_in_the_moment_a_turn_starts_it_is_one_or_the_other(tmp_path):
    """Withdrawals that hit the start of the message's own turn, 60 times."""
    taken = ran = 0
    client = FakeClient(session_result=SESSION_RESULT)
    sess = make_session(tmp_path, client, journal=True)
    sess.start()
    for i in range(60):
        mid, gate = f"r-{i}", threading.Event()
        client.turns = [{"chunks": ["x"], "gate": gate}]
        before = len(client.calls)
        assert sess.prompt("first", mode="queue", message_id=f"f-{i}")["ok"]
        assert wait_for(lambda: len(client.calls) > before)
        assert sess.prompt(mid, mode="queue", message_id=mid)["queued"]
        gate.set()
        time.sleep((i % 12) * 0.0004)
        answer = ask(sess, "withdraw", mid)
        assert sess.wait_idle(5)
        started = mid in prompts(client)
        assert started is not answer["ok"], (i, answer)
        assert answer["ok"] or answer["error"] in ("already_running", "not_waiting")
        delivery = ask(sess, "delivery", mid)["delivery"]
        assert delivery["reason"] in (DONE if started else ("withdrawn",))
        taken, ran = taken + answer["ok"], ran + started
    assert taken + ran == 60
    began = {x["message"] for x in lines(tmp_path, "turn_started")}
    back = {x["id"] for x in lines(tmp_path, "message") if x["status"] == "withdrawn"}
    assert not began & back and len(back) == taken
    sess.close()


def test_between_the_start_of_a_turn_and_the_hand_over_it_is_too_late(tmp_path, monkeypatch):
    client = FakeClient(session_result=SESSION_RESULT)
    sess = make_session(tmp_path, client)
    sess.start()
    said = []
    once = sess._prompt_once
    monkeypatch.setattr(sess, "_prompt_once", lambda *a: (
        said.extend(ask(sess, op, "m-1") for op in ("withdraw", "delivery")), once(*a))[1])
    assert sess.prompt("m1", message_id="m-1")["ok"] and sess.wait_idle(5)
    assert said[0]["error"] == "already_running" and prompts(client) == ["m1"]
    assert said[0]["delivery"] == said[1]["delivery"] == {"state": "starting", "attempt": 1}
    sess.close()


def test_a_withdrawal_that_cannot_be_recorded_takes_nothing_back(tmp_path, monkeypatch):
    sess, client, gate = held(tmp_path, n=1)

    def full(self, rows, *_a):
        raise acp_chat_delivery.NotRecorded("No space left on device")

    monkeypatch.setattr(acp_chat_delivery.DeliveryLedger, "_write", full)
    assert ask(sess, "withdraw", "m-1")["error"] == "not_recorded"
    monkeypatch.undo()
    gate.set()
    assert sess.wait_idle(5) and prompts(client) == ["m0", "m1"]
    sess.close()


def test_a_message_held_by_stop_can_be_taken_back(tmp_path):
    client = FakeClient(session_result=SESSION_RESULT, turns=[
        {"chunks": ["one"], "block": True, "stopReason": "cancelled"}])
    sess = make_session(tmp_path, client)
    sess.start()
    sess.prompt("m0", mode="queue", message_id="m-0")
    assert wait_for(lambda: prompts(client) == ["m0"])
    sess.prompt("m1", mode="queue", message_id="m-1")
    sess.cancel()
    assert sess.wait_idle(5)
    assert ask(sess, "withdraw", "m-1")["ok"]
    assert sess.prompt("m2", message_id="m-2")["ok"] and sess.wait_idle(5)
    assert prompts(client) == ["m0", "m2"]
    sess.close()


@pytest.mark.parametrize("journal", [False, True])
def test_a_lost_message_can_be_taken_back(tmp_path, journal):
    sess, _, gate = held(tmp_path, journal, n=1)
    if journal:
        kill(sess)
    sess._closed = True
    gate.set()
    client = FakeClient(session_result=SESSION_RESULT)
    again = make_session(tmp_path, client, journal=journal)
    again.start()
    assert ask(again, "delivery", "m-1")["delivery"] == {
        "state": "lost", "attempt": 1, "reason": "restarted"}
    assert ask(again, "withdraw", "m-1") == {
        "ok": True, "messageId": "m-1", "text": None,
        "delivery": {"state": "ended", "attempt": 1, "reason": "withdrawn"}}
    assert refused(again.prompt("m1", message_id="m-1"))
    assert ask(again, "withdraw", "m-0")["error"] == "not_waiting", "nobody knows how far it got"
    if journal:
        assert [x["status"] for x in lines(tmp_path, "message") if x["id"] == "m-1"] \
            == ["accepted", "lost", "withdrawn"]
    again.close()
    assert prompts(client) == []


def test_what_was_forgotten_makes_only_older_messages_uncertain(tmp_path, monkeypatch):
    """A chat with many messages: "not here" was no proof any more, for ever."""
    clock = iter(f"2026-12-22T10:{m:02}:00Z" for m in range(60))
    monkeypatch.setattr(acp_chat_delivery, "_now_iso", lambda: next(clock))
    sess = make_session(tmp_path, FakeClient(session_result=SESSION_RESULT))
    sess.start()
    assert ask(sess, "delivery", "x")["since"] is None
    monkeypatch.setattr(acp_chat_delivery, "KEEP", 2)
    ends = {}
    for i in range(4):
        assert sess.prompt("x", message_id=f"m-{i}")["ok"] and sess.wait_idle(5)
        ends[i] = sess._deliveries.get(f"m-{i}")["at"]
    said = {"ok": False, "error": "message_unknown", "messageId": "m-0", "certain": True, "since": ends[1]}
    assert ask(sess, "delivery", "m-0") == said, "the last change of the newest one that is gone"
    sess.close()

    def again():
        other = make_session(tmp_path, FakeClient(session_result=SESSION_RESULT))
        other.start()
        try:
            return ask(other, "delivery", "m-0")
        finally:
            other.close()

    assert again()["since"] == ends[1], "a new daemon knows it too"
    book = sess._deliveries._path
    kept = json.loads(book.read_text())
    for bad in (None, 7, "x" * 20):
        book.write_text(json.dumps({k: v for k, v in kept.items() if k != "forgottenUntil"} | ({"forgottenUntil": bad} if bad else {})))
        assert again()["since"] == ends[3], "a full book from before this: with the last change at the latest"
    book.write_text("{broken")
    first = again()
    assert first["certain"] is False
    assert again()["since"] >= first["since"] > ends[3], "the one after it does not take the new book for a whole one"


def test_a_book_that_is_gone_is_missed(tmp_path):
    client = FakeClient(session_result=SESSION_RESULT)
    sess = make_session(tmp_path, client)
    sess.start()
    assert sess.prompt("x", message_id="m-0")["ok"] and sess.wait_idle(5)
    sess._write_state()
    sess.close()
    sess._deliveries._path.unlink()
    again = make_session(tmp_path, FakeClient(session_result=SESSION_RESULT))
    again.start()
    assert ask(again, "delivery", "m-0")["since"] is not None
    again.close()


def test_a_clock_that_is_set_back_makes_nothing_look_older(tmp_path, monkeypatch):
    hours = iter([12] + [11] * 50)
    monkeypatch.setattr(acp_chat_delivery, "_now_iso", lambda: f"2026-12-22T{next(hours)}:00:00Z")
    monkeypatch.setattr(acp_chat_delivery, "KEEP", 2)
    book = acp_chat_delivery.DeliveryLedger(tmp_path / "book.json")
    for i in range(4):
        book.accept(f"m-{i}", "x")
        book.finish(f"m-{i}", "answered")
    assert book.get("m-0") is None and book.forgotten_until == "2026-12-22T12:00:00Z"


# ---- before the session is open -------------------------------------------------------------


def test_a_message_taken_before_the_start_can_be_taken_back(tmp_path):
    sess = real(tmp_path)
    sess.open_later()
    for n in ("one", "two"):
        assert sess.prompt(n, message_id=f"m-{n}")["ok"]
    assert ask(sess, "delivery", "m-one")["delivery"]["state"] == "starting", "it waits for the program, not for a turn"
    assert ask(sess, "delivery", "m-two")["delivery"]["state"] == "queued"
    assert ask(sess, "withdraw", "m-one")["text"] == "one"
    assert ask(sess, "delivery", "m-two")["delivery"]["state"] == "starting", "now it is the first"
    assert ask(sess, "delivery", "m-one")["delivery"]["reason"] == "withdrawn"
    assert ask(sess, "withdraw", "m-one")["text"] == "one"
    assert ask(sess, "delivery", "m-x") == {
        "ok": False, "error": "chat_opening", "messageId": "m-x"}, "nobody can say yet"
    assert ask(sess, "withdraw", "m-x")["ok"] and refused(sess.prompt("late", message_id="m-x"))
    assert sess.open_until_done(threading.Event()) and sess.wait_idle(5)
    sid = sess.state()["sessionId"]
    assert json.loads((tmp_path / "store" / f"{sid}.json").read_text()) == ["two"]
    assert refused(sess.prompt("one", message_id="m-one")) and refused(sess.prompt("late", message_id="m-x"))
    assert not list((tmp_path / "state").glob("acp-chat-early.*"))
    sess.close()


def test_taken_back_before_the_start_stays_so_when_the_daemon_dies(tmp_path):
    dead = real(tmp_path)
    dead.open_later()
    assert dead.prompt("one", message_id="m-1")["ok"] and dead.prompt("two", message_id="m-2")["ok"]
    assert ask(dead, "withdraw", "m-1")["ok"]
    sess = real(tmp_path)
    sess.open_later()
    assert sess.open_until_done(threading.Event())
    card, = _cards(sess.transcript_path, "queue_lost")
    assert "two" in json.dumps(card) and "one" not in json.dumps(card)
    assert refused(sess.prompt("one", message_id="m-1"))
    assert ask(sess, "delivery", "m-2")["delivery"]["state"] == "lost"
    sess.close()


def test_what_the_last_process_may_still_have_is_not_decided_while_the_chat_opens(tmp_path):
    sess, _, gate = held(tmp_path, n=1)
    late = make_session(tmp_path, FakeClient(session_result=SESSION_RESULT))
    late.open_later()
    assert ask(late, "withdraw", "m-1")["error"] == "chat_opening"
    gate.set()
    assert sess.wait_idle(5)
    sess.close()


def test_stop_between_two_messages_that_enter_the_open_chat_misses_none(tmp_path, monkeypatch):
    sess = real(tmp_path)
    sess.open_later()
    for i in range(4):
        assert sess.prompt(f"t{i}", message_id=f"m-{i}")["ok"]

    class Fair:
        """The lock, but whoever waits for it gets it when it is free."""

        def __init__(self, lock):
            self.lock = lock

        def __enter__(self):
            return self.lock.__enter__()

        def __exit__(self, *exc):
            self.lock.__exit__(*exc)
            time.sleep(0.003)

    sess._lock = Fair(sess._lock)
    now, got, threads, calls = sess._prompt_now, [], [], []
    (tmp_path / "store").mkdir()
    (tmp_path / "store" / "works-by-itself").touch()  # the first one stays a running turn

    def slow(*a, **kw):
        answer = now(*a, **kw)
        calls.append(1)
        if len(calls) == 2:  # one runs, one is in the queue, two are still to come
            threads.append(threading.Thread(
                target=lambda: got.extend(sess.cancel(take_back=True)["withdrawn"])))
            threads[0].start()
        time.sleep(0.02)
        return answer

    monkeypatch.setattr(sess, "_prompt_now", slow)
    assert sess.open_until_done(threading.Event())
    threads[0].join()
    assert sess.wait_idle(5)
    assert [m["messageId"] for m in got] == ["m-1", "m-2", "m-3"], "the first one is a turn already"
    assert sess.state()["queue"] == [] and sess.state()["turn"] == 1
    sess.close()


def test_stop_that_takes_back_before_the_start(tmp_path):
    sess = real(tmp_path)
    sess.open_later()
    assert sess.prompt("one", message_id="m-1")["ok"] and sess.prompt("two")["ok"]
    assert sess.cancel(take_back=True)["withdrawn"] == [
        {"messageId": "m-1", "text": "one"}, {"messageId": None, "text": "two"}]
    assert sess.cancel(take_back=True)["withdrawn"] == []
    assert sess.open_until_done(threading.Event())
    assert sess.state()["turn"] == 0 and refused(sess.prompt("one", message_id="m-1"))
    sess.close()


# ---- further chats ----------------------------------------------------------------------------


@pytest.fixture(params=[False, True], ids=["journal off", "journal on"])
def pool(tmp_path, monkeypatch, request):
    init = acp_chat.ChatSession.__init__
    monkeypatch.setattr(acp_chat.ChatSession, "__init__",
                        lambda self, *a, **kw: init(self, *a, **{**kw, "journal": request.param}))
    monkeypatch.setattr(SlowClient, "delay", 0.4)
    made = []

    def make(**kw):
        made.append(Harness(tmp_path, FakeMc(), **{"ids": ["sid-a", "sid-b"], "client_class": SlowClient, **kw}))
        return made[-1]

    yield make
    for h in made:
        h.close()


def send(h, text, message_id, chat=A):
    return h.send({"op": "prompt", "text": text, "messageId": message_id, "chatId": chat, "mode": "queue"})


def one(h, op, message_id, chat=A):
    return h.send({"op": op, "messageId": message_id, "chatId": chat})


def test_a_chat_that_opens_answers_with_the_delivery_and_gives_messages_back(pool):
    h = pool()
    assert send(h, "first", "m-1") == {"ok": True, "chatId": A, "opening": True, "queued": True,
                                       "messageId": "m-1", "delivery": {"state": "starting", "attempt": 1}}
    assert send(h, "second", "m-2")["delivery"] == {"state": "queued", "attempt": 1}
    assert h.send({"op": "prompt", "text": "no id", "chatId": A}) == {
        "ok": True, "chatId": A, "opening": True, "queued": True}
    assert one(h, "delivery", "m-2")["delivery"]["state"] == "queued"
    back = one(h, "withdraw", "m-1")
    assert (back["ok"], back["text"], back["chatId"]) == (True, "first", A)
    assert one(h, "withdraw", "m-1")["text"] == "first"
    assert one(h, "delivery", "m-9")["error"] == "chat_opening"
    assert one(h, "withdraw", "m-9")["ok"] and refused(send(h, "late", "m-9"))
    chat = h.chat(A)
    assert wait_for(lambda: prompts(h.clients[0]) == ["second", "no id"]) and chat.wait_idle(5)
    assert refused(send(h, "first", "m-1")) and refused(send(h, "late", "m-9"))
    assert one(h, "delivery", "m-1")["delivery"]["reason"] == "withdrawn"
    assert one(h, "delivery", "m-2")["delivery"]["reason"] in DONE


def test_a_message_on_its_way_from_the_opening_into_the_chat_is_never_nowhere(pool, monkeypatch):
    """The chat is open, but what came while it opened is still handed over:
    a setting among it takes its time, the messages behind it wait."""
    reached, go_on = threading.Event(), threading.Event()

    def slow(self, option_id, value):
        reached.set()
        assert go_on.wait(10)
        return {"ok": True}

    monkeypatch.setattr(acp_chat.ChatSession, "config", slow)
    h = pool()
    assert send(h, "t0", "m-0")["ok"]
    assert h.send({"op": "config", "id": "thinking", "value": "high", "chatId": A})["ok"]
    for i in (1, 2):
        assert send(h, f"t{i}", f"m-{i}")["ok"]
    assert reached.wait(5) and h.pool.get(A) is not None
    try:
        assert one(h, "delivery", "m-1")["delivery"]["state"] == "queued"
        assert one(h, "delivery", "m-0")["ok"] is True
        assert one(h, "withdraw", "m-1")["text"] == "t1"
        assert one(h, "withdraw", "m-1")["ok"] is True
        assert one(h, "delivery", "m-9")["error"] == "message_unknown"
    finally:
        go_on.set()
    chat = h.chat(A)
    assert wait_for(lambda: prompts(h.clients[0]) == ["t0", "t2"]) and chat.wait_idle(5)
    assert refused(send(h, "t1", "m-1"))
    assert not h.pool._handing_over and not list(chat._state_dir.glob("acp-chat-early.*"))


def test_messages_of_a_chat_that_is_not_open(pool, tmp_path):
    first = pool()
    assert send(first, "ran", "m-0")["ok"]
    chat = first.chat(A)
    assert wait_for(lambda: prompts(first.clients[0]) == ["ran"]) and chat.wait_idle(5)
    state = chat._state_dir
    chat._deliveries.accept("m-1", "waited")  # in the queue when the daemon died
    first.close()
    mirror = json.loads(chat.state_file.read_text())
    mirror["queue"] = [{"id": "q1", "kind": "prompt", "text": "waited", "messageId": "m-1"}]
    chat.state_file.write_text(json.dumps(mirror))
    left = acp_chat_delivery.EarlyMessages(state)
    left.add("m-2", "came while it opened")
    h = pool(ids=["sid-b"])
    assert one(h, "delivery", "m-0")["delivery"]["reason"] in DONE
    assert one(h, "delivery", "m-1")["delivery"]["state"] == "lost"
    assert one(h, "delivery", "m-2")["delivery"]["state"] == "lost"
    assert one(h, "withdraw", "m-0")["error"] == "not_waiting"
    assert one(h, "delivery", "m-9")["error"] == "message_unknown"
    assert not h.clients, "asking opens nothing"
    for mid, text in (("m-1", None), ("m-2", "came while it opened")):
        for _ in range(2):
            assert one(h, "withdraw", mid)["text"] == text
        assert one(h, "delivery", mid)["delivery"]["reason"] == "withdrawn"
    assert not h.clients
    for mid in ("m-1", "m-2"):
        assert refused(send(h, "waited" if mid == "m-1" else "came while it opened", mid))
    chat = h.chat(A)
    assert chat.wait_idle(5) and prompts(h.clients[0]) == []
    assert not _cards(chat.transcript_path, "queue_lost")
    if chat._journal is not None:
        said = {x["id"] for x in read_lines(chat._journal.map.journal.path)
                if x["type"] == "message" and x["status"] == "withdrawn"}
        assert said >= {"m-1", "m-2"}


def test_asking_an_unknown_chat_leaves_nothing_behind(pool, tmp_path):
    h = pool()
    assert one(h, "delivery", "m-1")["error"] == "message_unknown"
    assert not list(tmp_path.rglob(A))


@pytest.mark.parametrize("chat", [A, DEFAULT_CHAT], ids=["further chat", "the agent's own"])
def test_taken_back_in_a_chat_that_is_not_open_before_it_arrived(pool, chat):
    h = pool()
    assert one(h, "withdraw", "late", chat)["ok"] is True and not h.clients
    assert refused(send(h, "came late", "late", chat))
    h.chat(A)
    assert not prompts(h.default_client) and not any(prompts(c) for c in h.clients)


def test_stop_that_takes_back_in_a_chat_that_opens(pool, monkeypatch):
    reached, go_on = threading.Event(), threading.Event()

    def slow(self, option_id, value):
        reached.set()
        assert go_on.wait(10)
        return {"ok": True}

    monkeypatch.setattr(acp_chat.ChatSession, "config", slow)
    h = pool()

    def stop():
        return [(m["messageId"], m["text"]) for m in
                h.send({"op": "cancel", "takeBack": True, "chatId": A})["withdrawn"]]

    assert stop() == [], "nothing waits in a chat that is not open"
    assert send(h, "a", "m-a")["ok"] and h.send({"op": "prompt", "text": "no id", "chatId": A})["ok"]
    assert stop() == [("m-a", "a"), (None, "no id")] and stop() == []
    assert h.send({"op": "config", "id": "thinking", "value": "high", "chatId": A})["ok"]
    assert send(h, "b", "m-b")["ok"]
    assert reached.wait(5) and h.pool.get(A) is not None
    assert stop() == [("m-b", "b")] and stop() == [], "handed over one by one: the same"
    go_on.set()
    assert h.chat(A).wait_idle(5) and prompts(h.clients[0]) == []


def test_a_stop_takes_back_mine_in_a_chat_that_opens(pool, monkeypatch):
    reached, go_on, begin = threading.Event(), threading.Event(), FakeClient.initialize

    def slow(self, *a, **k):
        reached.set()
        assert go_on.wait(10)
        return begin(self, *a, **k)

    h = pool()
    monkeypatch.setattr(FakeClient, "initialize", slow, raising=False)

    def stop(**more):
        return h.send({"op": "cancel", "chatId": A, **more})

    assert stop(takeBack=["m-a"]) == {"ok": True, "withdrawn": []}, "nothing waits in a chat that is not open"
    assert h.send({"op": "cancel_turn", "turn": "t-1", "chatId": A}) == {"ok": False, "error": "turn_over"}, "and nothing runs"
    for m in "abc":
        assert send(h, m, f"m-{m}")["ok"]
    assert reached.wait(5)
    assert h.send({"op": "cancel_turn", "turn": "t-1", "chatId": A})["error"] == "turn_over"
    said = stop(takeBack=["m-b", "gone"])
    assert (said["withdrawn"], said["lost"]) == ([{"messageId": "m-b", "text": "b"}], ["m-a", "m-c"])
    assert one(h, "delivery", "m-a")["delivery"] == {"state": "lost", "attempt": 1, "reason": "cancelled"}
    assert send(h, "other", "m-a")["error"] == "message_id_conflict"
    again = send(h, "a", "m-a")
    assert again["ok"] and again["delivery"]["attempt"] == 2 and "duplicate" not in again
    go_on.set()
    assert wait_for(lambda: h.chat(A) is not None and prompts(h.clients[-1]) == ["a"])
    assert h.chat(A).wait_idle(5)
    assert one(h, "delivery", "m-a")["delivery"]["attempt"] == 2 and one(h, "delivery", "m-a")["delivery"]["reason"] in DONE
    assert one(h, "delivery", "m-c")["delivery"] == {"state": "lost", "attempt": 1, "reason": "cancelled"}, "on record since it is open"
    assert one(h, "withdraw", "m-c")["ok"]


@pytest.mark.parametrize("before", [None, {}], ids=["one stop", "held by one before"])
def test_a_chat_that_opens_goes_on_with_what_came_later(pool, monkeypatch, before):
    reached, go_on, begin = threading.Event(), threading.Event(), FakeClient.initialize
    h = pool()
    monkeypatch.setattr(FakeClient, "initialize", lambda self, *a, **k: (reached.set(), go_on.wait(10), begin(self, *a, **k))[2])
    for m in "abc":
        assert send(h, m, f"m-{m}")["ok"]
    assert reached.wait(5)
    if before is not None:
        h.send({"op": "cancel", "chatId": A})
    said = h.send({"op": "cancel", "chatId": A, "takeBack": ["m-a"], "others": ["m-b", "m-d"]})
    assert (said["withdrawn"], said["lost"]) == ([{"messageId": "m-a", "text": "a"}], ["m-b"])
    h.send({"op": "cancel", "chatId": A, "takeBack": [], "others": ["m-e"]})
    assert h.send({"op": "prompt", "text": "e", "messageId": "m-e", "origin": "operator", "again": True, "chatId": A})["delivery"][
        "state"] != "lost", "sent again, so it is not the one that was named"
    late = send(h, "d", "m-d")
    assert late["ok"] and late["delivery"]["state"] == "lost", "named, and on its way"
    assert send(h, "b", "m-b")["delivery"]["attempt"] == 2, "it was here, so this is somebody sending it again"
    go_on.set()
    assert wait_for(lambda: h.chat(A) is not None and prompts(h.clients[-1]) == ["c", "e", "b"])
    assert h.chat(A).wait_idle(5)


@pytest.mark.parametrize("first, ran", [(None, ["c", "x"]), ({}, []), ({"takeBack": []}, [])], ids=["one stop", "held before", "lost before"])
def test_an_opening_chat_goes_on_only_with_what_no_stop_has_meant(pool, monkeypatch, first, ran):
    reached, go_on, begin = threading.Event(), threading.Event(), FakeClient.initialize
    h = pool()
    monkeypatch.setattr(FakeClient, "initialize", lambda self, *a, **k: (reached.set(), go_on.wait(10), begin(self, *a, **k))[2])
    for m in "acx":
        assert send(h, m, f"m-{m}")["ok"]
    assert reached.wait(5)
    if first is not None:
        h.send({"op": "cancel", "chatId": A, **first})
    over = h.send({"op": "cancel_turn", "turn": "t-1", "chatId": A, "takeBack": ["m-a"], "others": []})
    assert (over["ok"], over["stopped"], over["reason"]) == (True, False, "turn_over")
    h.send({"op": "cancel", "chatId": A, "takeBack": ["m-a"], "others": []})
    go_on.set()
    assert wait_for(lambda: h.chat(A) is not None)
    time.sleep(0.2)
    assert h.chat(A).wait_idle(5) and prompts(h.clients[-1]) == ran


def test_an_opening_chat_stays_held_when_what_came_later_is_taken_back(pool, monkeypatch):
    reached, go_on, begin = threading.Event(), threading.Event(), FakeClient.initialize
    h = pool()
    monkeypatch.setattr(FakeClient, "initialize", lambda self, *a, **k: (reached.set(), go_on.wait(10), begin(self, *a, **k))[2])
    assert send(h, "a", "m-a")["ok"] and reached.wait(5)
    h.send({"op": "cancel", "chatId": A})
    assert send(h, "b", "m-b")["ok"] and one(h, "withdraw", "m-b")["ok"]
    go_on.set()
    assert wait_for(lambda: h.chat(A) is not None)
    time.sleep(0.2)
    assert h.chat(A).wait_idle(5) and prompts(h.clients[-1]) == [] and [q["text"] for q in h.chat(A).state()["queue"]] == ["a"]


@pytest.mark.parametrize("first, stop, more, ran", [
    ("operator", True, "c", ["a", "c"]), ("task", False, None, ["a"])], ids=["another one came later too", "only a word of MC, and no stop"])
def test_an_opening_chat_goes_on_when_something_else_does(pool, monkeypatch, first, stop, more, ran):
    reached, go_on, begin = threading.Event(), threading.Event(), FakeClient.initialize
    h = pool()
    monkeypatch.setattr(FakeClient, "initialize", lambda self, *a, **k: (reached.set(), go_on.wait(10), begin(self, *a, **k))[2])
    assert h.send({"op": "prompt", "text": "a", "messageId": "m-a", "origin": first, "chatId": A})["ok"] and reached.wait(5)
    if stop:
        h.send({"op": "cancel", "chatId": A})
    for m in filter(None, ("b", more)):
        assert send(h, m, f"m-{m}")["ok"]
    assert one(h, "withdraw", "m-b")["ok"]
    go_on.set()
    assert wait_for(lambda: h.chat(A) is not None and prompts(h.clients[-1]) == ran) and h.chat(A).wait_idle(5)


def test_a_late_stop_in_a_chat_nobody_has_open(pool):
    said = pool().send({"op": "cancel_turn", "turn": "t-1", "chatId": A, "takeBack": ["m-a"], "others": []})
    assert (said["ok"], said["stopped"], said["reason"], said["withdrawn"]) == (True, False, "turn_over", [])


def test_the_two_lists_count_while_messages_are_handed_over(tmp_path):
    """The chat is open, and what waited for that still comes in one by one."""
    sess, client, gate = held(tmp_path, True, n=0)
    waiting = [{"op": "prompt", "text": m, "messageId": m} for m in ("mine", "theirs", "later")]
    for job in waiting:
        assert sess.keep_early(job["text"], job["messageId"]) is None
    sess.early_hold = True  # a Stop before this one
    over = acp_chat_pool.ChatPool._waiting_message(sess, waiting, {"op": "cancel_turn", "turn": "t-0", "takeBack": [], "others": []})
    assert over["stopped"] is False and sess.early_hold is True, "it stops nothing, and it sets nothing going"
    said = acp_chat_pool.ChatPool._waiting_message(sess, waiting, {"op": "cancel", "takeBack": ["mine"], "others": ["theirs"]})
    assert ([m["messageId"] for m in said["withdrawn"]], said["lost"]) == (["mine"], ["theirs"])
    assert [j["messageId"] for j in waiting] == ["later"] and sess.early_hold is False
    assert not sess._ended_ahead, "all of them were here: sent again it is a new try"
    gate.set()
    assert sess.wait_idle(5)
    sess.close()


def test_a_stop_before_the_agents_own_chat_is_open(tmp_path):
    sess = real(tmp_path)
    sess.open_later()
    for m in "ab":
        assert sess.prompt(m, message_id=f"m-{m}")["ok"]
    assert sess.cancel(turn="t-1")["error"] == "turn_over"
    said = sess.cancel(take_back=["m-a"])
    assert (said["withdrawn"], said["lost"]) == ([{"messageId": "m-a", "text": "a"}], ["m-b"])
    assert sess.open_until_done(threading.Event())
    assert sess.state()["turn"] == 0 and ask(sess, "delivery", "m-b")["delivery"]["reason"] == "cancelled"
    sess.close()


def own_chat_that_opens(tmp_path, journal, *messages):
    client = FakeClient(session_result=SESSION_RESULT)
    sess = make_session(tmp_path, client, journal=journal)
    sess.open_later()
    for m in messages:
        assert sess.prompt(m, mode="queue", origin="operator", message_id=m)["ok"]
    return sess, client


def opens(sess):
    assert sess.open_until_done(threading.Event())
    time.sleep(0.05)
    assert sess.wait_idle(5)


@pytest.mark.parametrize("journal", [False, True])
@pytest.mark.parametrize("later,ran", [
    (None, []), ("operator", ["a", "b", "c"]), (sorted(acp_chat._MC_ORIGINS)[0], ["c"]),
], ids=["nobody", "a person", "MC"])
def test_a_plain_stop_before_the_agents_own_chat_is_open_holds_what_waits(tmp_path, journal, later, ran):
    """Without lists, as the voice and today's view send it: it has said "ok"."""
    sess, client = own_chat_that_opens(tmp_path, journal, "a", "b")
    assert sess.cancel() == {"ok": True}
    if later is not None:
        assert sess.prompt("c", mode="queue", origin=later, message_id="c")["ok"]
    opens(sess)
    assert prompts(client) == ran
    waits = [m for m in ("a", "b") if m not in ran]
    assert [j["text"] for j in sess.state()["queue"]] == waits
    assert {ask(sess, "delivery", m)["delivery"]["state"] for m in waits} <= {"queued"}
    if waits:  # the next message sets them going, in the order they were written
        client.calls.clear()
        assert sess.prompt("d", mode="queue", origin="operator", message_id="d")["ok"]
        assert wait_for(lambda: prompts(client) == ["a", "b", "d"])
    sess.close()


def test_what_came_after_that_stop_is_taken_back_and_nothing_runs(tmp_path):
    sess, client = own_chat_that_opens(tmp_path, True, "a", "b")
    sess.cancel()
    sess.prompt("c", mode="queue", origin="operator", message_id="c")
    assert ask(sess, "withdraw", "c")["ok"]
    opens(sess)
    assert prompts(client) == [] and [j["text"] for j in sess.state()["queue"]] == ["a", "b"]
    sess.close()


def test_with_lists_what_came_later_runs_before_the_agents_own_chat_is_open_too(tmp_path):
    sess, client = own_chat_that_opens(tmp_path, True, "a", "b", "later")
    assert sess.cancel(take_back=["a"], others=["b"])["lost"] == ["b"]
    opens(sess)
    assert prompts(client) == ["later"]
    sess.close()


def test_what_could_not_be_taken_back_there_is_held(tmp_path, monkeypatch):
    sess, client = own_chat_that_opens(tmp_path, True, "a", "later")

    def full(*_):
        raise acp_chat_delivery.NotRecorded("disk full")

    monkeypatch.setattr(sess._early_kept, "withdraw", full)
    said = sess.cancel(take_back=["a"], others=[])
    assert said["kept"] == ["a"]
    assert ask(sess, "delivery", "a")["delivery"]["state"] != "ended"
    monkeypatch.undo()
    assert [bool(e.get("held")) for e in sess._early] == [True, False]
    opens(sess)
    assert prompts(client) == ["a", "later"], "first what was held, then the one that sets it going"
    sess.close()


@pytest.mark.parametrize("stop,then,ran,waits", [
    (False, None, ["A", "B", "C"], []), (True, None, ["A", "B", "C"], []),
    (True, "taken back", ["A"], ["B"]), (False, "taken back", ["A", "B"], []),
], ids=["no stop", "a stop before it", "taken back again", "taken back, no stop"])
def test_who_writes_while_messages_are_handed_over_joins_behind_them(pool, monkeypatch, stop, then, ran, waits):
    """The order written is the order run. Between two messages of the hand-over
    a person presses Stop and writes."""
    gate, said = threading.Event(), []

    class Slow(FakeClient):
        def initialize(self, *a, **k):
            opened.wait(5)
            return super().initialize(*a, **k)

        def prompt(self, sid, text, timeout=600.0):
            if text == "A":
                begun.set()
                gate.wait(5)
            return super().prompt(sid, text, timeout)

    opened, begun, h = threading.Event(), threading.Event(), pool(client_class=Slow)

    def person():
        assert begun.wait(5)
        if stop:
            said.append(h.send({"op": "cancel", "chatId": A}))
        said.append(send(h, "C", "C"))
        if then:
            said.append(one(h, "withdraw", "C"))

    class Line(list):
        """The hand-over looks at it before each message; before the second
        one the person has the chat's lock first."""
        looks = 0

        def __bool__(self):
            self.looks += 1
            if self.looks == 2:
                chat = h.pool._chats[A]
                chat._lock.release()
                who = threading.Thread(target=person)
                who.start()
                who.join(5)
                assert not who.is_alive()
                chat._lock.acquire()
            return len(self) > 0

    real_over = acp_chat_pool.ChatPool._hand_over

    def over(chat, waiting):
        h.pool._handing_over[A] = line = Line(waiting)
        real_over(chat, line)

    monkeypatch.setattr(acp_chat_pool.ChatPool, "_hand_over", staticmethod(over))
    assert send(h, "A", "A")["ok"] and send(h, "B", "B")["ok"]
    opened.set()
    assert wait_for(lambda: len(said) == 1 + stop + bool(then))
    assert all(a["ok"] for a in said), said
    wrote = said[int(stop)]
    assert (wrote["messageId"], wrote["delivery"]["state"], "opening" in wrote) == ("C", "queued", False)
    gate.set()
    assert wait_for(lambda: prompts(h.clients[0]) == ran) and h.chat(A).wait_idle(5)
    assert prompts(h.clients[0]) == ran and [j["text"] for j in h.chat(A).state()["queue"]] == waits


def joins(sess, *waiting, held=False, **job):
    """What a message is told, and the line, when these are not handed over yet."""
    line = [{"op": "prompt", "text": m, "messageId": m, "origin": "operator", **({"_held": True} if held else {})} for m in waiting]
    for m in waiting:
        assert sess.keep_early(m, m) is None
    sess.early_hold = held
    said = acp_chat_pool.ChatPool._join(sess, line, {"op": "prompt", "text": "new", "messageId": "new", "origin": "operator", **job})
    return said, [j["messageId"] for j in line]


def test_who_joins_the_line_of_the_hand_over_and_what_it_does_to_a_stop(tmp_path):
    sess, _client, gate = held(tmp_path, True, n=0)
    assert joins(sess) == (None, []), "nobody waits there: it goes into the chat"
    said, line = joins(sess, "a", held=True, origin=sorted(acp_chat._MC_ORIGINS)[0])
    assert said["ok"] and line == ["a", "new"] and sess.early_hold is True, "MC's word sets nothing going"
    gate.set()
    assert sess.wait_idle(5)
    sess.close()


@pytest.mark.parametrize("text,said", [("m0", None), ("other words", "message_id_conflict")])
def test_a_repeat_of_one_that_is_at_work_already_does_not_join(tmp_path, text, said):
    """Its request came twice. It is no new attempt while others wait there."""
    sess, client, gate = held(tmp_path, True, n=0)
    line = [{"op": "prompt", "text": "b", "messageId": "b", "origin": "operator"}]
    assert sess.keep_early("b", "b") is None
    repeat = {"op": "prompt", "text": text, "messageId": "m-0", "origin": "operator", "mode": "queue"}
    assert acp_chat_pool.ChatPool._join(sess, line, repeat) is None and [j["messageId"] for j in line] == ["b"]
    answer = acp_chat.dispatch(sess, repeat)
    assert answer.get("error") == said and (said or answer["duplicate"] is True and answer["delivery"]["attempt"] == 1)
    assert ask(sess, "withdraw", "m-0")["error"] == "already_running"
    gate.set()
    assert sess.wait_idle(5) and prompts(client) == ["m0"]
    sess.close()


MC = sorted(acp_chat._MC_ORIGINS)[0]


def hands_over(sess, line, *held):
    for job in line:
        assert sess.keep_early(job["text"], job["messageId"]) is None
        if job["messageId"] in held:
            job["_held"] = True
    acp_chat_pool.ChatPool._hand_over(sess, line)


def word(text, origin="operator"):
    return {"op": "prompt", "text": text, "messageId": text, "origin": origin, "mode": "queue"}


@pytest.mark.parametrize("busy", [False, True], ids=["idle", "a stopped turn ends"])
@pytest.mark.parametrize("way", ["open chat", "hand-over"])
def test_a_word_of_mcs_own_after_a_stop_does_the_same_on_both_ways(tmp_path, way, busy):
    """Beside what the Stop holds, or, while the stopped turn still ends, behind it."""
    if busy:
        sess, client, gate = held(tmp_path, True, n=0)
    else:
        client = FakeClient(session_result=SESSION_RESULT)
        sess = make_session(tmp_path, client, journal=True)
        sess.start()
    sess.hold = acp_chat.ChatSession.hold.__get__(sess)
    sess.cancel()
    sess.early_hold = way == "hand-over"
    if way == "hand-over":
        hands_over(sess, [word("a"), word("c", MC)], "a")
    else:
        with sess._lock:
            assert sess.hold(word("a"))["ok"]
        assert acp_chat.dispatch(sess, word("c", MC))["ok"]
    if busy:
        gate.set()
    assert sess.wait_idle(5)
    assert prompts(client) == (["m0"] if busy else ["c"])
    assert [q["text"] for q in sess.state()["queue"]] == (["a", "c"] if busy else ["a"])
    sess.close()


@pytest.mark.parametrize("later, ran", [(None, ["m0"]), ("later", ["m0", "x", "later"])], ids=["nobody later", "somebody later"])
def test_what_a_stop_named_and_could_not_take_back_in_the_hand_over_is_held(tmp_path, monkeypatch, later, ran):
    sess, client, gate = held(tmp_path, True, n=0)
    sess.early_hold, line = False, [word("x"), *([word(later)] if later else [])]
    for job in line:
        assert sess.keep_early(job["text"], job["messageId"]) is None

    def full(*_):
        raise acp_chat_delivery.NotRecorded("disk full")

    monkeypatch.setattr(sess._early_kept, "withdraw", full)
    said = acp_chat_pool.ChatPool._waiting_message(sess, line, {"op": "cancel", "takeBack": ["x"], "others": []})
    monkeypatch.undo()
    assert said["kept"] == ["x"] and sess.early_hold is (later is None)
    acp_chat_pool.ChatPool._hand_over(sess, line)
    gate.set()
    assert sess.wait_idle(5)
    assert prompts(client) == ran and [q["text"] for q in sess.state()["queue"]] == ([] if later else ["x"])
    sess.close()


def test_one_that_was_lost_may_join_as_a_new_attempt(tmp_path):
    sess, _client, gate = held(tmp_path, True, n=1)
    assert acp_chat.dispatch(sess, {"op": "cancel", "takeBack": [], "others": ["m-1"]})["lost"] == ["m-1"]
    said, line = joins(sess, "a", text="m1", messageId="m-1", again=True)
    assert said["delivery"]["attempt"] == 2 and line == ["a", "m-1"]
    gate.set()
    assert sess.wait_idle(5)
    sess.close()


def test_one_taken_back_there_stops_nothing_that_goes_on(tmp_path):
    """No Stop has meant what is left."""
    sess, _client, gate = held(tmp_path, True, n=0)
    line = [{"op": "prompt", "text": m, "messageId": m, "origin": "operator"} for m in ("a", "b")]
    for m in ("a", "b"):
        assert sess.keep_early(m, m) is None
    sess.early_hold = False  # as in every further chat
    assert acp_chat_pool.ChatPool._waiting_message(sess, line, {"op": "withdraw", "messageId": "b"})["ok"]
    assert [j["messageId"] for j in line] == ["a"] and sess.early_hold is False
    gate.set()
    assert sess.wait_idle(5)
    sess.close()


def test_what_a_stop_ended_is_that_for_the_next_daemon_too(tmp_path):
    """The one that knew it dies before the chat was open."""
    sess = real(tmp_path)
    sess.open_later()
    sess.prompt("a", message_id="m-a")
    sess.prompt("b", message_id="m-b")
    sess.cancel(take_back=[])
    again = real(tmp_path)
    again.start()
    assert [ask(again, "delivery", m)["delivery"]["reason"] for m in ("m-a", "m-b")] == ["cancelled"] * 2
    assert "queue_lost" not in again.transcript_path.read_text(), "no restart dropped them"
    again.close()


def test_the_agents_own_chat_under_its_chat_id(pool):
    h = pool()
    assert h.send({"op": "prompt", "text": "x", "messageId": "m-1", "chatId": DEFAULT_CHAT})["ok"]
    assert h.default.wait_idle(5)
    assert one(h, "delivery", "m-1", DEFAULT_CHAT)["delivery"]["reason"] in DONE


def test_a_chat_that_did_not_open_has_lost_its_messages_not_forgotten_them(pool, monkeypatch):
    class Broken(FakeClient):
        def initialize(self, timeout=30.0):
            time.sleep(0.2)
            raise RuntimeError("omp did not answer initialize")

    h = pool(client_class=Broken)
    assert send(h, "first", "m-1")["ok"] and send(h, "second", "m-2")["ok"]
    assert one(h, "withdraw", "m-2")["ok"]
    assert h.chat(A) is None
    assert one(h, "delivery", "m-1")["delivery"] == {"state": "lost", "attempt": 1, "reason": "restarted"}
    assert one(h, "delivery", "m-2")["delivery"]["reason"] == "withdrawn"
    assert send(h, "first", "m-1")["delivery"] == {"state": "starting", "attempt": 2}


def test_the_shim_knows_both_ops():
    import acp_chat_ctl

    assert {"withdraw", "delivery", "cancel_turn"} <= set(acp_chat_ctl.OPS)


# ---- since when ids are kept ---------------------------------------------------------------


def run_once(tmp_path):
    sess = make_session(tmp_path, FakeClient(session_result=SESSION_RESULT))
    sess.start()
    said = ask(sess, "delivery", "m-9")["since"]
    assert sess.state()["idsSince"] == said and sess.state()["messageIds"] is True
    sess.close()
    return said, sess.state_file


def test_a_daemon_says_since_when_it_keeps_ids(tmp_path):
    """MC takes "I do not know this id" for "it never came" only from then on."""
    first, mirror = run_once(tmp_path)
    assert first is None, "nothing ran here before"
    assert run_once(tmp_path)[0] is None, "a restart changes nothing"

    # An image from before the ids runs in between and writes its own mirror.
    old = {k: v for k, v in json.loads(mirror.read_text()).items() if k not in ("messageIds", "idsSince")}
    mirror.write_text(json.dumps(old))
    since, _ = run_once(tmp_path)
    assert since is not None and since[:4].isdigit()
    assert run_once(tmp_path)[0] == since, "it stays the moment it was"


def test_an_unreadable_mirror_proves_nothing(tmp_path):
    _, mirror = run_once(tmp_path)
    mirror.write_text("{broken")
    assert run_once(tmp_path)[0] is not None


def test_a_missing_mirror_beside_a_book_of_ids_proves_nothing(tmp_path):
    """Somebody ran here; who, nobody can say any more."""
    sess = make_session(tmp_path, FakeClient(session_result=SESSION_RESULT))
    sess.start()
    assert sess.prompt("x", message_id="m-1")["ok"] and sess.wait_idle(5)
    sess.close()
    sess.state_file.unlink()
    since, _ = run_once(tmp_path)
    assert since is not None and run_once(tmp_path)[0] == since


def test_a_chat_nobody_has_opened_says_it_too(tmp_path):
    _, mirror = run_once(tmp_path)
    closed = make_session(tmp_path, FakeClient(session_result=SESSION_RESULT))
    assert closed.closed_message_op("delivery", "m-9")["since"] is None
    mirror.write_text(json.dumps({"busy": False}))
    assert closed.closed_message_op("delivery", "m-9")["since"] is not None
