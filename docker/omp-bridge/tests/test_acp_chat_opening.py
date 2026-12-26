#!/usr/bin/env python3
"""A process that does not start never ends a conversation. When opening the
session failed once, the next message began a new one: the agent had lost its
context, and the operator saw it only by its answers."""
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
from test_acp_chat_plan_mode import Omp, chat  # noqa: E402, F401 — fixture used by name


def opened(chat):  # noqa: F811
    """How each child came to its session."""
    return [[c[0] for c in child.calls if c[0] in ("load_session", "new_session")] for child in chat.children]


def fails(chat, monkeypatch, times, how):  # noqa: F811
    """The next `times` openings fail: no child, or one that dies over the
    session, or one that does not answer."""
    left = [times]
    real_new, real_load = chat.sess._new_client, Omp.load_session

    def new(*a, **kw):
        if how == "no child" and left[0] > 0:
            left[0] -= 1
            raise acp_client.ACPError("cannot start")
        return real_new(*a, **kw)

    def load(self, *a, **kw):
        if how != "no child" and left[0] > 0:
            left[0] -= 1
            if how == "dies":
                self.dies()
                raise acp_client.ACPError("omp acp stdout closed unexpectedly")
            raise acp_client.ACPTimeout("session/load timed out")
        return real_load(self, *a, **kw)

    monkeypatch.setattr(chat.sess, "_new_client", new)
    monkeypatch.setattr(Omp, "load_session", load)


def opens_not_before(chat, monkeypatch):  # noqa: F811
    gate, reopen = threading.Event(), chat.sess._reopen_if_dead
    monkeypatch.setattr(chat.sess, "_reopen_if_dead", lambda **kw: (gate.wait(5), reopen(**kw))[1])
    return gate


@pytest.mark.parametrize("how, times", [("no child", 1), ("no child", 3), ("dies", 2), ("dies", 6), ("no answer", 2)])
@pytest.mark.parametrize("by", ["message", "setting"])
def test_the_same_conversation_is_opened_until_it_works(chat, monkeypatch, how, times, by):  # noqa: F811
    chat.send("before")
    path = chat.sess.transcript_path
    chat.child().dies()
    fails(chat, monkeypatch, times, how)
    for sent in range(1, times + 2):
        if by == "setting":
            chat.sess.config("thinking", "low")
        if chat.send("go", origin="operator"):
            break
    # The first one failed and has its card, the others waited for the end.
    failed = [c for c in chat.cards() if c.get("retryText")]
    assert len(failed) <= 1 and len([x for c in chat.children for x in c.ran_in if x[0] == "go"]) == sent - len(failed)
    assert chat.sess.state()["sessionId"] == "sid-1" and chat.sess.transcript_path == path
    assert all("new_session" not in calls for calls in opened(chat)[1:])
    cards = [c for c in chat.cards() if c["code"] == "process_exit"]
    assert all("restart failed" in c["detail"] for c in cards) and "session_reset" not in [c["code"] for c in chat.cards()]
    if by == "message":
        assert cards and all(c["retryText"] == "go" for c in cards), "his text is not lost"


def test_a_child_that_dies_once_over_the_session_is_not_even_noticed(chat, monkeypatch):  # noqa: F811
    chat.child().dies()
    fails(chat, monkeypatch, 1, "dies")
    assert chat.send() == [("go", "default")] and chat.cards() == []


def test_also_when_the_daemon_starts(chat, monkeypatch):  # noqa: F811
    path = chat.sess.transcript_path
    chat.sess.close()
    fails(chat, monkeypatch, 1, "dies")
    chat.start()
    assert chat.sess.state()["sessionId"] == "sid-1" and chat.sess.transcript_path == path and chat.cards() == []


@pytest.mark.parametrize("how, times", [("no child", 1), ("dies", 2), ("no answer", 2), ("dies", 4)])
@pytest.mark.parametrize("then", ["a message", "a setting", "/new"])
def test_a_daemon_that_cannot_open_it_waits_like_the_rest(chat, monkeypatch, how, times, then):  # noqa: F811
    chat.send("before")
    path, children = chat.sess.transcript_path, len(chat.children)
    chat.sess.close()
    left, real_new, real_load = [times], acp_chat.ChatSession._new_client, Omp.load_session

    def new(self, *a, **kw):
        if how == "no child" and left[0] > 0:
            left[0] -= 1
            raise acp_client.ACPError("cannot start")
        return real_new(self, *a, **kw)

    def load(self, *a, **kw):
        if how != "no child" and left[0] > 0:
            left[0] -= 1
            if how == "dies":
                self.dies()
                raise acp_client.ACPError("omp acp stdout closed unexpectedly")
            raise acp_client.ACPTimeout("session/load timed out")
        return real_load(self, *a, **kw)

    monkeypatch.setattr(acp_chat.ChatSession, "_new_client", new)
    monkeypatch.setattr(Omp, "load_session", load)
    chat.start()
    state = chat.sess.state()
    assert (state["sessionId"], state["busy"]) == (None, False) and chat.sess.transcript_path == path
    assert [c["code"] for c in chat.cards()] == ["process_exit"], "and no session_reset"
    if then == "/new":
        monkeypatch.setattr(Omp, "new_session", lambda self, *a, **kw: self.calls.append(("new_session",)) or "sid-2")
        assert chat.sess.new_session()["ok"] and chat.sess.wait_idle(5)
        assert chat.sess.state()["sessionId"] == "sid-2"
        return
    for _ in range(times):
        if then == "a setting" and chat.sess.config("thinking", "low").get("ok"):
            break
        if then == "a message" and chat.send("go", origin="operator"):
            break
    assert chat.send("on") and chat.sess.state()["sessionId"] == "sid-1" and chat.sess.transcript_path == path
    assert all("new_session" not in calls for calls in opened(chat)[children:])
    chat.sess.close()
    chat.start()
    assert chat.sess.state()["sessionId"] == "sid-1", "the pointer still names it"


def test_the_second_child_refuses_it(chat, monkeypatch):  # noqa: F811
    """The first one died over the session, and the next one says no."""
    chat.child().dies()
    said = []

    def load(self, *a, **kw):
        said.append(1)
        if len(said) == 1:
            self.dies()
            raise acp_client.ACPError("omp acp stdout closed unexpectedly")
        raise acp_client.ACPError("session/load failed: unknown session")

    monkeypatch.setattr(Omp, "load_session", load)
    assert chat.send("go") and "session_reset" in [c["code"] for c in chat.cards()]


def test_an_answer_that_refuses_the_session_begins_a_new_one_and_says_so(chat, monkeypatch):  # noqa: F811
    chat.child().dies()

    def refuses(self, *a, **kw):
        raise acp_client.ACPError("session/load failed: unknown session")

    monkeypatch.setattr(Omp, "load_session", refuses)
    chat.send()
    assert "new_session" in opened(chat)[-1] and "session_reset" in [c["code"] for c in chat.cards()]


def test_two_at_once_try_one_after_the_other(chat, monkeypatch):  # noqa: F811
    chat.child().dies()
    fails(chat, monkeypatch, 1, "no child")
    chat.slow = 0.1
    tap = threading.Thread(target=chat.sess.config, args=("thinking", "low"))
    tap.start()
    time.sleep(0.02)
    chat.send("go")
    tap.join(5)
    chat.send("more")
    assert chat.sess.state()["sessionId"] == "sid-1" and all("new_session" not in calls for calls in opened(chat)[1:])


def test_what_waits_does_not_overtake_what_could_not_run(chat, monkeypatch):  # noqa: F811
    """Each one tried by itself: the first two failed, the third ran."""
    chat.child().dies()
    chat.slow = 0.1
    fails(chat, monkeypatch, 2, "no child")
    all_wait = opens_not_before(chat, monkeypatch)
    for i in range(4):
        chat.sess.prompt(f"w{i}", mode="queue", message_id=f"m-{i}", origin="operator")
    all_wait.set()
    assert chat.sess.wait_idle(8)
    ran = lambda: [x[0] for c in chat.children for x in c.ran_in]  # noqa: E731
    assert ran() == [] and [c["code"] for c in chat.cards()] == ["process_exit"], "one card for all"
    assert [j["text"] for j in chat.sess.state()["queue"]] == ["w1", "w2", "w3"]
    chat.sess.prompt("w4", origin="operator")
    assert chat.sess.wait_idle(8)
    assert ran() == [] and [j["text"] for j in chat.sess.state()["queue"]] == ["w1", "w2", "w3", "w4"]
    assert len(chat.cards()) == 1
    chat.sess.prompt("w5", origin="operator")
    assert chat.sess.wait_idle(8) and ran() == ["w1", "w2", "w3", "w4", "w5"]
    assert chat.sess._deliveries.get("m-1")["reason"] == "answered" and chat.sess._deliveries.get("m-0")["state"] == "lost"


@pytest.mark.parametrize("journal", [False, True])
def test_messages_sent_one_after_the_other_in_an_outage_wait_too(chat, monkeypatch, journal):  # noqa: F811
    """Each found the chat at rest, failed by itself, and had to be tapped."""
    chat.child().dies()
    fails(chat, monkeypatch, 3, "no child")
    said = []
    if journal:
        monkeypatch.setattr(chat.sess, "_journal", object())
        monkeypatch.setattr(chat.sess, "_journal_do", lambda what, *a, **k: said.append((what, *a[:1], k.get("queued"))) if what == "message_accepted" else None)
        monkeypatch.setattr(chat.sess, "_journal_status", lambda: {"ok": True})
    for i in range(3):
        chat.sess.prompt(f"w{i}", message_id=f"m-{i}", origin="operator")
        assert chat.sess.wait_idle(8)
    assert [c["code"] for c in chat.cards()] == ["process_exit"]
    assert [j["messageId"] for j in chat.sess.state()["queue"]] == ["m-1", "m-2"] and not chat.sess.state()["busy"]
    if journal:
        assert ("message_accepted", "m-1", True) in said, "the chat shows it as waiting"
        return
    assert chat.sess.queue_clear()["dropped"][0]["text"] == "w1", "and it can be taken back"


@pytest.fixture
def short(monkeypatch):
    monkeypatch.setattr(acp_chat, "OPEN_AGAIN_S", (0.1, 0.1, 0.1))


def _wait_until(what, seconds=5):
    end = time.monotonic() + seconds
    while not what() and time.monotonic() < end:
        time.sleep(0.01)
    return what()


def _notices(chat):  # noqa: F811
    return chat.sess.transcript_path.read_text().count('"still_closed"')


def works(chat):  # noqa: F811
    """The next turn runs until the gate opens."""
    gate = threading.Event()
    chat.child().turns = [{"chunks": ["ok"], "gate": gate}]
    return gate


def _ran(chat):  # noqa: F811
    return [x[0] for c in chat.children for x in c.ran_in]


@pytest.mark.parametrize("stop, ran", [
    ({}, []), ({"takeBack": ["one"], "others": []}, ["two"]), ({"takeBack": ["one"], "others": ["two"]}, []),
    ({"takeBack": ["one"]}, [])], ids=["all of it", "one of them", "both by name", "as before"])
def test_a_stop_in_an_outage_ends_only_what_it_was_pressed_for(chat, monkeypatch, short, stop, ran):  # noqa: F811
    monkeypatch.setattr(acp_chat, "OPEN_AGAIN_S", (0.3,) * 6)
    chat.child().dies()
    real, broken = chat.sess._new_client, [True]

    def new(*a, **k):
        if broken[0]:
            raise acp_client.ACPError("cannot start")
        return real(*a, **k)

    monkeypatch.setattr(chat.sess, "_new_client", new)
    for text in ("one", "two"):
        chat.sess.prompt(text, mode="queue", origin="operator", message_id=text)
    assert _wait_until(lambda: chat.sess._again is not None and not chat.sess.state()["busy"])
    acp_chat.dispatch(chat.sess, {"op": "cancel", **stop})
    broken[0] = False
    time.sleep(1)
    assert _ran(chat) == ran and chat.sess.wait_idle(5)


@pytest.mark.parametrize("jobs", [None, "jobs"])
def test_what_a_stop_leaves_in_an_outage_keeps_the_pause(chat, monkeypatch, jobs):  # noqa: F811
    """It waits as before: a Stop does not start the program."""
    chat.sess._jobs_command = jobs
    monkeypatch.setattr(acp_chat, "OPEN_AGAIN_S", (60.0,) * 6)
    chat.child().dies()
    tried = []

    def new(*_a, **_k):
        tried.append(1)
        raise acp_client.ACPError("cannot start")

    monkeypatch.setattr(chat.sess, "_new_client", new)
    for text in ("one", "two"):
        chat.sess.prompt(text, mode="queue", origin="operator", message_id=text)
    assert _wait_until(lambda: chat.sess._again is not None and not chat.sess.state()["busy"])
    before = len(tried)
    acp_chat.dispatch(chat.sess, {"op": "cancel", "takeBack": ["one"], "others": []})
    time.sleep(0.3)
    assert chat.sess.wait_idle(8)
    assert len(tried) == before and chat.sess._again is not None and chat.sess._next_try
    assert [q["text"] for q in chat.sess.state()["queue"]] == ["two"] and not chat.sess._held_by_stop


def test_a_stop_while_it_is_tried_again_leaves_a_clock_for_who_writes_then(chat, monkeypatch, short):  # noqa: F811
    chat.child().dies()
    real, gate, tried = chat.sess._new_client, threading.Event(), []

    def new(*a, **k):
        tried.append(1)
        if len(tried) < 3:
            raise acp_client.ACPError("cannot start")
        if len(tried) == 3:
            assert gate.wait(5)
            raise acp_client.ACPError("cannot start")
        return real(*a, **k)

    monkeypatch.setattr(chat.sess, "_new_client", new)
    for text in ("one", "two"):
        chat.sess.prompt(text, mode="queue", origin="operator")
    assert _wait_until(lambda: len(tried) == 3)
    chat.sess.cancel()
    chat.sess.prompt("after", mode="queue", origin="operator")
    gate.set()
    assert _wait_until(lambda: _ran(chat)[-1:] == ["after"])


def test_a_stop_while_it_is_tried_again_leaves_the_pause_to_what_it_did_not_mean(chat, monkeypatch):  # noqa: F811
    monkeypatch.setattr(acp_chat, "OPEN_AGAIN_S", (0.05,) * 6)
    chat.child().dies()
    real, gate, tried = chat.sess._new_client, threading.Event(), []

    def new(*a, **k):
        tried.append(1)
        if len(tried) == 3:
            assert gate.wait(5)
        if len(tried) <= 3:
            raise acp_client.ACPError("cannot start")
        return real(*a, **k)

    monkeypatch.setattr(chat.sess, "_new_client", new)
    for text in ("one", "two", "three"):
        chat.sess.prompt(text, mode="queue", origin="operator", message_id=text)
    assert _wait_until(lambda: len(tried) == 3)
    waiting = [q["messageId"] for q in chat.sess.state()["queue"]]
    monkeypatch.setattr(acp_chat, "OPEN_AGAIN_S", (0.8,) * 6)
    acp_chat.dispatch(chat.sess, {"op": "cancel", "takeBack": waiting[:-1], "others": []})
    gate.set()
    assert _wait_until(lambda: not chat.sess.state()["busy"])
    time.sleep(0.25)
    assert len(tried) == 3 and chat.sess._again is not None, "after its pause, not at once, and not never"
    assert _wait_until(lambda: waiting[-1] in _ran(chat))


def test_taken_back_in_an_outage_what_a_stop_holds_is_held_again(chat, monkeypatch, short):  # noqa: F811
    monkeypatch.setattr(acp_chat, "OPEN_AGAIN_S", (0.3,) * 6)
    chat.child().dies()
    real, broken = chat.sess._new_client, [True]

    def new(*a, **k):
        if broken[0]:
            raise acp_client.ACPError("cannot start")
        return real(*a, **k)

    monkeypatch.setattr(chat.sess, "_new_client", new)
    for text in ("one", "two"):
        chat.sess.prompt(text, mode="queue", origin="operator", message_id=text)
    at_rest = lambda: chat.sess._again is not None and not chat.sess.state()["busy"]  # noqa: E731
    assert _wait_until(at_rest)
    chat.sess.cancel()
    waits = [q["text"] for q in chat.sess.state()["queue"]]
    chat.sess.prompt("b", mode="queue", origin="operator", message_id="b")
    assert _wait_until(at_rest)
    assert acp_chat.dispatch(chat.sess, {"op": "withdraw", "messageId": "b"})["ok"]
    broken[0] = False
    time.sleep(0.8)
    assert _ran(chat) == [] and [q["text"] for q in chat.sess.state()["queue"]] == waits and chat.sess._next_try is None


def test_what_is_written_after_a_stop_in_an_outage_has_a_clock(chat, monkeypatch, short):  # noqa: F811
    """Its program dies while the stop is at work, and does not come back at
    once. The first message says so with a card, the one behind it waits."""
    gate = works(chat)
    chat.sess.prompt("first", origin="operator")
    time.sleep(0.1)
    chat.sess.cancel()
    for text in ("says it", "after"):
        chat.sess.prompt(text, mode="queue", origin="operator")
    chat.child().dies()
    fails(chat, monkeypatch, 3, "no child")
    gate.set()
    assert _wait_until(lambda: _ran(chat)[-1:] == ["after"])


def test_what_waits_goes_by_itself_when_the_outage_is_over(chat, monkeypatch, short):  # noqa: F811
    chat.child().dies()
    fails(chat, monkeypatch, 4, "no child")
    for i in range(3):
        chat.sess.prompt(f"w{i}", message_id=f"m-{i}", origin="operator")
        assert chat.sess.wait_idle(8)
    assert _ran(chat) == [] and _wait_until(lambda: _ran(chat) == ["w1", "w2"]), "in order, and nobody wrote another one"
    assert chat.sess.wait_idle(5) and chat.sess.state()["queue"] == [] and _notices(chat) == 0
    assert [c["code"] for c in chat.cards()] == ["process_exit"], "one card, however often it was tried"


def shut(chat, monkeypatch, pauses=(60.0,) * 6, soonest=0.0):  # noqa: F811
    """No program starts. Two messages wait, and the next try is far away."""
    monkeypatch.setattr(acp_chat, "OPEN_AGAIN_S", pauses)
    monkeypatch.setattr(acp_chat, "ASKED_AGAIN_S", soonest)
    chat.child().dies()
    real, tried = chat.sess._new_client, []

    def new(*a, **k):
        tried.append(1)
        if chat.broken:
            raise acp_client.ACPError("cannot start")
        return real(*a, **k)

    chat.broken = True
    monkeypatch.setattr(chat.sess, "_new_client", new)
    for text in ("one", "two"):
        chat.sess.prompt(text, mode="queue", origin="operator", message_id=text)
    assert waits(chat)
    return tried


def waits(chat):  # noqa: F811
    return _wait_until(lambda: chat.sess._again is not None and not chat.sess.state()["busy"])


def opens(chat):  # noqa: F811
    return acp_chat.dispatch(chat.sess, {"op": "open"})


NOTHING = {"ok": False, "error": "nothing_to_open"}


def test_the_next_try_comes_when_somebody_asks_for_it(chat, monkeypatch):  # noqa: F811
    assert opens(chat) == NOTHING, "the program runs"
    tried = shut(chat, monkeypatch)
    before, queue = len(tried), [q["text"] for q in chat.sess.state()["queue"]]
    assert opens(chat) == {"ok": True}
    assert _wait_until(lambda: len(tried) == before + 1) and waits(chat)
    assert [q["text"] for q in chat.sess.state()["queue"]] == queue and chat.sess._tries == 0, "beside those that come by themselves"
    chat.broken = False
    assert opens(chat) == {"ok": True}
    assert _wait_until(lambda: _ran(chat) == queue) and chat.sess.wait_idle(5)
    assert opens(chat) == NOTHING and _ran(chat) == queue


def test_pressed_many_times_it_is_one_try(chat, monkeypatch):  # noqa: F811
    tried, gate = shut(chat, monkeypatch), threading.Event()
    before, new = len(tried), chat.sess._new_client
    monkeypatch.setattr(chat.sess, "_new_client", lambda *a, **k: (gate.wait(5), new(*a, **k))[1])
    said, threads = [], [threading.Thread(target=lambda: said.append(opens(chat))) for _ in range(8)]
    [t.start() for t in threads]
    [t.join(5) for t in threads]
    assert said == [{"ok": True}] * 8 and chat.sess._tries == 0
    chat.broken = False
    gate.set()
    assert _wait_until(lambda: len(_ran(chat)) >= 1) and chat.sess.wait_idle(5)
    assert len(tried) == before + 1


def test_asking_never_uses_up_the_tries_that_come_by_themselves(chat, monkeypatch):  # noqa: F811
    tried = shut(chat, monkeypatch, (60.0,) * 2)
    for n in range(1, 5):
        assert opens(chat) == {"ok": True}
        assert _wait_until(lambda n=n: len(tried) == n + 1) and waits(chat)
    assert chat.sess._tries == 0 and _notices(chat) == 0


def test_asked_too_soon_it_is_tried_as_soon_as_it_may(chat, monkeypatch):  # noqa: F811
    """Not a start for each press, from however many devices; none is lost."""
    class Clock:
        now = 50.0

        @classmethod
        def monotonic(cls):
            return cls.now

        def __getattr__(self, name):
            return getattr(time, name)

    clock = Clock()
    monkeypatch.setattr(acp_chat, "time", clock)
    soonest = 30.0  # far away: the real timer never rings here, however slow the machine
    tried = shut(chat, monkeypatch, soonest=soonest)
    before, waiting = len(tried), [q["text"] for q in chat.sess.state()["queue"]]
    assert [opens(chat) for _ in range(20)] == [{"ok": True}] * 20
    with chat.sess._lock:
        said, timer, rings_at = chat.sess._next_try, chat.sess._again, chat.sess._rings_at
    assert len(tried) == before and said is not None and timer is not None
    assert rings_at - clock.now == pytest.approx(soonest), "not at once"
    timer.cancel()
    clock.now = rings_at
    timer.function(*timer.args, **timer.kwargs)
    assert _wait_until(lambda: len(tried) == before + 1, 3)
    assert waits(chat)
    assert [q["text"] for q in chat.sess.state()["queue"]] == waiting, "none is lost"
    with chat.sess._lock:
        assert chat.sess._rings_at - clock.now > 1  # the next try keeps its own pause
    assert len(tried) == before + 1, "twenty were one"


@pytest.mark.parametrize("last", [False, True], ids=["more come by themselves", "it was the last one"])
def test_asked_while_a_try_is_at_work_and_fails_another_one_follows(chat, monkeypatch, last):  # noqa: F811
    """It was taken. So it is not lost with the try that fails at that moment."""
    tried = shut(chat, monkeypatch)
    gate, begun, new = threading.Event(), threading.Event(), chat.sess._new_client
    monkeypatch.setattr(chat.sess, "_new_client", lambda *a, **k: (begun.set(), gate.wait(5), new(*a, **k))[2])
    before = len(tried)
    opens(chat)
    assert begun.wait(5)
    if last:
        chat.sess._tries = len(acp_chat.OPEN_AGAIN_S)
    assert opens(chat) == {"ok": True}
    gate.set()
    assert _wait_until(lambda: len(tried) == before + 2)
    if last:
        assert _wait_until(lambda: _notices(chat) == 1) and opens(chat) == NOTHING
    else:
        assert waits(chat) and _notices(chat) == 0
    time.sleep(0.3)
    assert len(tried) == before + 2


def test_a_try_that_comes_by_itself_sooner_stays(chat, monkeypatch):  # noqa: F811
    tried = shut(chat, monkeypatch, (0.4,) * 6, soonest=30.0)
    before = len(tried)
    assert opens(chat) == {"ok": True}
    assert _wait_until(lambda: len(tried) > before, 2) and chat.sess._tries >= 1


def test_a_stop_after_it_was_asked_counts(chat, monkeypatch):  # noqa: F811
    tried = shut(chat, monkeypatch, soonest=0.3)
    before = len(tried)
    opens(chat)
    chat.sess.cancel()
    assert opens(chat) == NOTHING
    time.sleep(0.5)
    assert len(tried) == before
    chat.sess.prompt("three", mode="queue", origin="operator", message_id="three")
    assert waits(chat)
    n = len(tried)
    time.sleep(0.5)
    assert len(tried) == n, "what was asked before the Stop is over with it"


def test_what_was_asked_before_a_stop_does_not_hurry_what_came_after_it(chat, monkeypatch):  # noqa: F811
    tried = shut(chat, monkeypatch, soonest=0.3)
    before = len(tried)
    opens(chat)
    acp_chat.dispatch(chat.sess, {"op": "cancel", "takeBack": [], "others": ["another"]})  # "two" came later
    assert chat.sess._again is not None
    time.sleep(0.6)
    assert len(tried) == before


@pytest.mark.parametrize("stopped", [False, True], ids=["given up", "a Stop holds it"])
def test_asked_while_a_word_of_mcs_own_opens_the_program(chat, monkeypatch, stopped):  # noqa: F811
    tried = shut(chat, monkeypatch, (0.05,) * 2)
    assert _wait_until(lambda: _notices(chat) == 1)
    if stopped:
        chat.sess.cancel()
    time.sleep(0.1)
    gate, begun, new = threading.Event(), threading.Event(), chat.sess._new_client
    monkeypatch.setattr(chat.sess, "_new_client", lambda *a, **k: (begun.set(), gate.wait(5), new(*a, **k))[2])
    before = len(tried)
    chat.sess.prompt("task", origin="nudge")
    assert begun.wait(5)
    assert opens(chat) == (NOTHING if stopped else {"ok": True})
    gate.set()
    assert _wait_until(lambda: len(tried) == before + (1 if stopped else 2))
    time.sleep(0.3)
    assert len(tried) == before + (1 if stopped else 2)


def test_asked_all_the_time_it_is_tried_no_more_often(chat, monkeypatch):  # noqa: F811
    """From several devices, also at the moment the clock rings."""
    tried = shut(chat, monkeypatch, soonest=30.0)
    over, nearest = threading.Event(), []

    def presses():
        while not over.is_set():
            opens(chat)
            with chat.sess._lock:  # how far away is the next try at this moment?
                if chat.sess._again is not None:
                    nearest.append(chat.sess._rings_at - time.monotonic())

    def clock():
        """Rings six times, as the clock would, while the others press."""
        try:
            for _ in range(6):
                if not _wait_until(lambda: chat.sess._again is not None and not chat.sess.state()["busy"]):
                    break
                with chat.sess._lock:
                    timer = chat.sess._again
                chat.sess._open_again(timer)
                chat.sess.wait_idle(8)
        finally:
            over.set()

    threads = [threading.Thread(target=presses) for _ in range(3)] + [threading.Thread(target=clock)]
    [t.start() for t in threads]
    [t.join(30) for t in threads]
    assert over.is_set() and not any(t.is_alive() for t in threads)
    assert nearest and min(nearest) > 20, "asking never brings the next try forward by more than its own pause"
    assert len(tried) <= 1 + 6 + 1
    # On a slow machine a try is under way at this moment, and has it.
    assert _wait_until(lambda: [q["text"] for q in chat.sess.state()["queue"]] == ["two"])
    assert len(tried) <= 1 + 6 + 1


def test_what_is_written_meanwhile_stays_behind(chat, monkeypatch):  # noqa: F811
    shut(chat, monkeypatch)
    opens(chat)
    chat.sess.prompt("three", mode="queue", origin="operator", message_id="three")
    assert waits(chat)
    chat.broken = False
    opens(chat)
    assert _wait_until(lambda: _ran(chat) == ["two", "three"])


@pytest.mark.parametrize("by", ["stop", "given up", "taken back", "closed"])
def test_there_is_nothing_to_open_when_no_try_is_waited_for(chat, monkeypatch, by):  # noqa: F811
    tried = shut(chat, monkeypatch, (0.05,) * 2 if by == "given up" else (60.0,) * 6)
    if by == "stop":
        chat.sess.cancel()
    elif by == "given up":
        assert _wait_until(lambda: _notices(chat) == 1)
    elif by == "taken back":
        chat.sess.queue_clear()
    else:
        chat.sess.close()
    before = len(tried)
    assert opens(chat) == ({"ok": False, "error": "not_started"} if by == "closed" else NOTHING)
    time.sleep(0.2)
    assert len(tried) == before and _ran(chat) == []


def test_it_gives_up_and_says_so_once(chat, monkeypatch, short):  # noqa: F811
    chat.child().dies()
    fails(chat, monkeypatch, 1000, "no child")
    for i in range(2):
        chat.sess.prompt(f"w{i}", origin="operator")
        assert chat.sess.wait_idle(8)
    assert _wait_until(lambda: _notices(chat) == 1)
    time.sleep(0.5)
    assert _notices(chat) == 1 and [j["text"] for j in chat.sess.state()["queue"]] == ["w1"] and chat.sess._again is None
    chat.sess.prompt("w2", origin="operator")
    assert _wait_until(lambda: _notices(chat) == 2), "somebody is there: it tries as often as before"


@pytest.mark.parametrize("by", ["stop", "close", "take back"])
def test_nothing_is_tried_any_more(chat, monkeypatch, short, by):  # noqa: F811
    chat.child().dies()
    fails(chat, monkeypatch, 2, "no child")
    monkeypatch.setattr(acp_chat, "OPEN_AGAIN_S", (0.4,))
    for i in range(2):
        chat.sess.prompt(f"w{i}", origin="operator")
        assert chat.sess.wait_idle(8)
    {"stop": chat.sess.cancel, "close": chat.sess.close, "take back": chat.sess.queue_clear}[by]()
    assert chat.sess._again is None or by == "take back"
    time.sleep(0.8)
    assert _ran(chat) == []


def test_a_stop_at_the_moment_the_clock_rings(chat, monkeypatch):  # noqa: F811
    """The clock waits for the lock that the Stop holds."""
    monkeypatch.setattr(acp_chat, "OPEN_AGAIN_S", (0.1, 60))
    chat.child().dies()
    fails(chat, monkeypatch, 2, "no child")
    for i in range(2):
        chat.sess.prompt(f"w{i}", origin="operator")
        assert chat.sess.wait_idle(8)
    with chat.sess._lock:
        time.sleep(0.4)
        chat.sess.cancel()
    time.sleep(0.4)
    assert _ran(chat) == [] and [j["text"] for j in chat.sess.state()["queue"]] == ["w1"]


@pytest.mark.parametrize("held_by", ["a Stop", "an outage"])
def test_mcs_own_words_never_set_going_what_waits(chat, monkeypatch, held_by):  # noqa: F811
    monkeypatch.setattr(acp_chat, "OPEN_AGAIN_S", (0.1, 60, 60))
    chat.child().dies()
    fails(chat, monkeypatch, 1000, "no child")
    for i in range(2):
        chat.sess.prompt(f"w{i}", origin="operator")
        assert chat.sess.wait_idle(8)
    if held_by == "a Stop":
        chat.sess.cancel()
    else:
        assert _wait_until(lambda: chat.sess._tries == 1 and not chat.sess.state()["busy"])
    if held_by == "an outage":
        time.sleep(0.15)  # longer than the first pause
        real, tried = chat.sess._new_client, []
        monkeypatch.setattr(chat.sess, "_new_client", lambda *a, **k: (tried.append(1), real(*a, **k))[1])
    clock, tries, cards = chat.sess._again, chat.sess._tries, len(chat.cards())
    for _ in range(3):  # its sender tries again by itself
        assert chat.sess.prompt("Wake up.", origin="nudge") == {"ok": False, "error": "busy"}
    assert (chat.sess._again, chat.sess._tries, len(chat.cards())) == (clock, tries, cards)
    assert held_by != "an outage" or tried == [], "the clock does that"
    assert [j["text"] for j in chat.sess.state()["queue"]] == ["w1"]


def _held(chat, *texts):  # noqa: F811
    gate = works(chat)
    chat.sess.prompt("stopped", origin="operator")
    for text in texts:
        chat.sess.prompt(text, mode="queue", origin="operator")
    chat.sess.cancel()
    gate.set()
    assert chat.sess.wait_idle(8) and [j["text"] for j in chat.sess.state()["queue"]] == list(texts)


def test_mcs_word_after_a_stop_runs_beside_what_is_held(chat):  # noqa: F811
    _held(chat, "a", "b")
    for n in range(2):
        assert chat.sess.prompt(f"mail {n}", origin="nudge")["ok"] and chat.sess.wait_idle(8)
    assert _ran(chat)[-2:] == ["mail 0", "mail 1"] and [j["text"] for j in chat.sess.state()["queue"]] == ["a", "b"]
    chat.sess.prompt("I am back", origin="operator")
    assert _wait_until(lambda: _ran(chat)[-3:] == ["a", "b", "I am back"])


@pytest.mark.parametrize("then", ["", "Stop", "another wake-up"])
def test_who_writes_while_mcs_word_runs_lifts_the_stop(chat, then):  # noqa: F811
    _held(chat, "a")
    gate = works(chat)
    assert chat.sess.prompt("mail", origin="nudge")["ok"]
    if then == "another wake-up":
        assert chat.sess.prompt("mail", mode="queue", origin="nudge")["ok"]
    else:
        assert chat.sess.prompt("I am back", mode="queue", origin="operator")["ok"]
    if then == "Stop":
        chat.sess.cancel()
    gate.set()
    if then:
        assert chat.sess.wait_idle(8)
        time.sleep(0.2)
        assert [j["text"] for j in chat.sess.state()["queue"]] == ["a", "I am back" if then == "Stop" else "mail"]
    else:
        assert _wait_until(lambda: _ran(chat)[-3:] == ["mail", "a", "I am back"]), "first what was held"


BUSY = {"ok": False, "error": "busy"}


def _wake(chat):  # noqa: F811
    said = chat.sess.prompt("mail", origin="nudge")
    assert chat.sess.wait_idle(8)
    return said


@pytest.mark.parametrize("held", [True, False])
def test_a_wake_up_opens_a_program_that_has_ended_before_it_is_taken(chat, monkeypatch, held):  # noqa: F811
    """Taken and then not run, it would count as delivered: its sender comes back."""
    monkeypatch.setattr(acp_chat, "OPEN_AGAIN_S", (0.2, 0.2))
    if held:
        _held(chat, "a")
    chat.child().dies()
    fails(chat, monkeypatch, 2, "no child")
    said = [_wake(chat) for _ in range(4)]
    assert said == [BUSY] * 4 and "mail" not in _ran(chat) and len(chat.cards()) == 1, "one card for one outage"
    time.sleep(0.25)
    assert _wake(chat) == BUSY and chat.sess._outage, "the second try, and not one for each word"
    time.sleep(0.25)
    assert _wake(chat) == BUSY and not chat.sess._outage and _wake(chat)["ok"], "open, and now it is taken"
    assert _ran(chat)[-1] == "mail" and "a" not in _ran(chat) and len(chat.cards()) == 1
    assert [j["text"] for j in chat.sess.state()["queue"]] == (["a"] if held else [])


def test_a_stop_in_an_outage_that_is_over_leaves_no_deaf_agent(chat, monkeypatch):  # noqa: F811
    monkeypatch.setattr(acp_chat, "OPEN_AGAIN_S", (0.2, 60))
    chat.child().dies()
    fails(chat, monkeypatch, 2, "no child")
    for i in range(2):
        chat.sess.prompt(f"w{i}", origin="operator")
        assert chat.sess.wait_idle(8)
    chat.sess.cancel()
    time.sleep(0.25)
    assert _wake(chat) == BUSY and _wake(chat)["ok"]
    assert _ran(chat) == ["mail"] and [j["text"] for j in chat.sess.state()["queue"]] == ["w1"], "and the Stop holds"


@pytest.mark.parametrize("given_up", [False, True])
def test_who_writes_while_a_wake_up_opens_the_program_has_a_clock(chat, monkeypatch, short, given_up):  # noqa: F811
    """Also when the clock had given up before."""
    chat.child().dies()
    fails(chat, monkeypatch, 6 if given_up else 1, "no child")
    if given_up:
        for text in ("fails", "waits"):
            chat.sess.prompt(text, origin="operator")
            assert chat.sess.wait_idle(8)
        assert _wait_until(lambda: _notices(chat) == 1)
        time.sleep(0.15)
    gate = opens_not_before(chat, monkeypatch)
    assert chat.sess.prompt("mail", origin="nudge") == BUSY and chat.sess.state()["busy"]
    assert chat.sess.prompt("I am back", mode="queue", origin="operator")["ok"]
    gate.set()
    assert _wait_until(lambda: _ran(chat)[-1:] == ["I am back"]), "by itself: the wake-up could not open it, the clock does"


@pytest.mark.parametrize("stopped_before", [False, True])
def test_a_wake_up_sets_going_what_only_the_outage_held(chat, monkeypatch, short, stopped_before):  # noqa: F811
    """The clock has given up. Nobody has stopped anything, or somebody has
    written since."""
    if stopped_before:
        chat.sess.cancel()
    chat.child().dies()
    fails(chat, monkeypatch, 6, "no child")
    for i in range(2):
        chat.sess.prompt(f"w{i}", origin="operator")
        assert chat.sess.wait_idle(8)
    assert _wait_until(lambda: _notices(chat) == 1)
    time.sleep(0.15)
    assert _wake(chat) == BUSY and chat.sess._outage and _notices(chat) == 1, "that it has given up is said once"
    time.sleep(0.15)
    assert _wake(chat) == BUSY
    assert _ran(chat) == ["w1"] and chat.sess.state()["queue"] == [] and _notices(chat) == 1


def test_the_chats_of_an_agent_do_not_all_try_at_the_same_moment():
    pauses = {acp_chat.open_again_in(0) for _ in range(20)}
    assert len(pauses) > 10 and all(0.9 <= p / acp_chat.OPEN_AGAIN_S[0] <= 1.1 for p in pauses)


def rings(chat):  # noqa: F811
    """The clock rings now, as it would after its pause: it never rings by
    itself here, so what happens does not depend on how busy the machine is."""
    assert waits(chat)
    with chat.sess._lock:
        timer = chat.sess._again
    chat.sess._open_again(timer)
    assert chat.sess.wait_idle(8)


def test_every_outage_has_all_its_tries(chat, monkeypatch):  # noqa: F811
    monkeypatch.setattr(acp_chat, "OPEN_AGAIN_S", (60.0, 60.0))
    real = chat.sess._new_client
    for _ in range(2):
        chat.child().dies()
        fails(chat, monkeypatch, 3, "no child")
        for text in ("x", "waits"):
            chat.sess.prompt(text, origin="operator")
            assert chat.sess.wait_idle(8)
        for _try in range(2):  # the two of the clock; the third opening of the outage works
            rings(chat)
        assert _wait_until(lambda: chat.sess.state()["queue"] == [] and not chat.sess.state()["busy"]) and _notices(chat) == 0
        monkeypatch.setattr(chat.sess, "_new_client", real)


def test_somebody_who_writes_begins_the_pauses_anew(chat, monkeypatch, short):  # noqa: F811
    chat.child().dies()
    fails(chat, monkeypatch, 1000, "no child")
    for i in range(2):
        chat.sess.prompt(f"w{i}", origin="operator")
        assert chat.sess.wait_idle(8)
    assert _wait_until(lambda: _notices(chat) == 1)
    monkeypatch.setattr(acp_chat, "OPEN_AGAIN_S", (60, 60, 60))
    chat.sess.prompt("w2", origin="operator")
    assert chat.sess.wait_idle(8) and chat.sess._again is not None and _notices(chat) == 1


def test_the_clock_starts_nothing_beside_a_turn_that_runs(chat):  # noqa: F811
    """Somebody was quicker by a hair: the outage is over, one runs, one waits."""
    gate = works(chat)
    chat.sess.prompt("one", origin="operator")
    chat.sess.prompt("two", mode="queue", origin="operator")
    chat.sess._outage = True
    chat.sess._again = ring = object()
    chat.sess._open_again(ring)
    assert [j["text"] for j in chat.sess.state()["queue"]] == ["two"]
    gate.set()
    assert chat.sess.wait_idle(8) and _ran(chat) == ["one", "two"]


def test_a_stop_while_it_tries_holds_the_rest(chat, monkeypatch, short):  # noqa: F811
    chat.child().dies()
    fails(chat, monkeypatch, 1000, "no child")
    monkeypatch.setattr(acp_chat, "OPEN_AGAIN_S", (0.05, 60))
    for i in range(3):
        chat.sess.prompt(f"w{i}", origin="operator")
        assert chat.sess.wait_idle(8)
    gate = opens_not_before(chat, monkeypatch)
    assert _wait_until(lambda: chat.sess.state()["busy"])
    chat.sess.cancel()
    gate.set()
    assert chat.sess.wait_idle(8)
    time.sleep(0.3)
    assert chat.sess._again is None and [j["text"] for j in chat.sess.state()["queue"]] == ["w2"], "the one it tried was stopped"


def test_no_outage_no_trying(chat, monkeypatch, short):  # noqa: F811
    """What a Stop holds is held."""
    gate = works(chat)
    chat.sess.prompt("one", origin="operator")
    chat.sess.prompt("two", mode="queue", origin="operator")
    chat.sess.cancel()
    gate.set()
    assert chat.sess.wait_idle(5)
    time.sleep(0.4)
    assert [j["text"] for j in chat.sess.state()["queue"]] == ["two"]


def test_what_mc_itself_sends_does_not_pile_up_in_an_outage(chat, monkeypatch):  # noqa: F811
    chat.child().dies()
    fails(chat, monkeypatch, 3, "no child")
    for _ in range(3):
        chat.sess.prompt("wake up", origin="nudge")
        assert chat.sess.wait_idle(8)
    assert chat.sess.state()["queue"] == []


def test_stop_ends_a_message_that_would_wait(chat, monkeypatch):  # noqa: F811
    chat.child().dies()
    fails(chat, monkeypatch, 2, "no child")
    chat.sess.prompt("one", message_id="m-1", origin="operator")
    assert chat.sess.wait_idle(8)
    gate = opens_not_before(chat, monkeypatch)
    chat.sess.prompt("two", message_id="m-2", origin="operator")
    chat.sess.cancel()
    gate.set()
    assert chat.sess.wait_idle(8) and chat.sess.state()["queue"] == []
    assert chat.sess._deliveries.get("m-2")["reason"] == "cancelled"


def test_a_new_conversation_that_waits_is_not_held(chat, monkeypatch):  # noqa: F811
    chat.child().dies()
    chat.slow = 0.1
    fails(chat, monkeypatch, 1, "no child")
    monkeypatch.setattr(Omp, "new_session", lambda self, *a, **kw: self.calls.append(("new_session",)) or "sid-2")
    waits = opens_not_before(chat, monkeypatch)
    chat.sess.prompt("go", origin="operator")
    assert chat.sess.new_session(mode="queue")["queued"]
    waits.set()
    assert chat.sess.wait_idle(8) and chat.sess.state()["sessionId"] == "sid-2"


def test_the_card_stands_below_its_message(chat, monkeypatch):  # noqa: F811
    chat.child().dies()
    fails(chat, monkeypatch, 1, "no child")
    chat.send("go", origin="operator")
    lines = chat.sess.transcript_path.read_text().splitlines()
    assert [i for i, x in enumerate(lines) if '"go"' in x and '"user"' in x][0] \
        < [i for i, x in enumerate(lines) if "process_exit" in x][0]


# -- omp's own file of the conversation ------------------------------------


@pytest.fixture
def native(chat):  # noqa: F811
    """omp's file, with three messages, after a turn."""
    path = chat.sess._sessions_dir / "2026_sid-1.jsonl"
    path.write_text('{"type":"session","id":"sid-1"}\n' + "".join(
        f'{{"type":"message","id":"n{i}","message":{{"role":"user","content":"x"}}}}\n' for i in range(3))
        + '{"type":"title","id":"t1"}\n')
    chat.send("before")
    return path


def _said(chat) -> int:  # noqa: F811
    return chat.sess.transcript_path.read_text().count('"memory_cut"')


@pytest.mark.parametrize("by", ["child", "daemon", "daemon, and nobody writes"])
def test_a_file_that_lost_its_end_is_said_once(chat, native, by):  # noqa: F811
    text = native.read_text()
    native.write_text(text[:text.index('"n2"') + 20])
    for _ in range(2):
        if by != "child":
            chat.sess.close()
            chat.start()
        else:
            chat.child().dies()
        if "nobody" not in by:
            chat.send("go")
    assert _said(chat) == 1 and chat.sess.state()["sessionId"] == "sid-1"


@pytest.mark.parametrize("how", ["grown", "written anew and shorter", "gone", "not known"])
def test_a_file_that_lost_nothing_is_no_loss(chat, native, how):  # noqa: F811
    if how == "grown":
        native.write_text(native.read_text() + '{"type":"message","id":"n9"}\n')
    if how == "written anew and shorter":
        native.write_text('{"type":"session","id":"sid-1"}\n{"type":"message","id":"n2"}\n')
    if how == "gone":
        native.unlink()  # omp refuses that itself
    if how == "not known":
        native.write_text("")
        chat.sess.persist_file.write_text(json.dumps(
            {k: v for k, v in json.loads(chat.sess.persist_file.read_text()).items() if k != "nativeEnd"}))
    chat.child().dies()
    chat.send("go")
    assert _said(chat) == 0


def test_new_is_the_way_out_of_a_session_that_kills_every_process(chat, monkeypatch):  # noqa: F811
    """Only the operator ends the conversation, and then he can."""
    chat.child().dies()
    fails(chat, monkeypatch, 1000, "dies")
    for _ in range(2):
        assert chat.send("go", origin="operator") == []
    path = chat.sess.transcript_path
    monkeypatch.setattr(Omp, "new_session", lambda self, *a, **kw: self.calls.append(("new_session",)) or "sid-2")
    assert chat.sess.new_session()["ok"] and chat.sess.wait_idle(5)
    assert chat.send("fresh") == [("fresh", "default")]
    assert "new_session" in opened(chat)[-1] and chat.sess.transcript_path != path, "a file of its own"
    assert chat.sess.state()["resets"][-1]["previousSessionId"] == "sid-1"
    monkeypatch.undo()
    chat.child().dies()
    chat.send("on")
    assert [c[1] for c in chat.child().calls if c[0] == "load_session"] == ["sid-2"], "the old one is over"


def test_a_setting_opens_it_again_too(chat, monkeypatch):  # noqa: F811
    chat.child().dies()
    fails(chat, monkeypatch, 1, "no child")
    assert chat.sess.config("thinking", "low") == {"ok": False, "error": "process_exit"}
    assert chat.sess.config("thinking", "low")["ok"] and chat.sess.state()["sessionId"] == "sid-1"


def test_what_was_to_be_opened_is_done_with(chat, monkeypatch):  # noqa: F811
    """A session the chat has left since is never opened in its place."""
    chat.child().dies()
    fails(chat, monkeypatch, 1, "no child")
    chat.send()
    assert chat.send("go")
    chat.sess._session_id = "sid-9"  # as after a chat switch
    chat.child().dies()
    chat.send()
    assert [c[1] for c in chat.child().calls if c[0] == "load_session"] == ["sid-9"]


def test_stop_ends_the_wait_and_the_conversation_stays(chat, monkeypatch):  # noqa: F811
    chat.child().dies()
    fails(chat, monkeypatch, 1, "no child")
    chat.sess.prompt("go")
    chat.sess.cancel()
    assert chat.sess.wait_idle(5)
    assert chat.send("next") and chat.sess.state()["sessionId"] == "sid-1"
