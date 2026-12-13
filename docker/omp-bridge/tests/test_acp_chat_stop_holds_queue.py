#!/usr/bin/env python3
"""Stop ends the run, not only the turn (live 13.12.2026, omp 18.14.2).

A further chat was busy in a long turn. `cancel` reached the right session
and omp honoured it: the turn ended `aborted` ("Interrupted by user") within
milliseconds. But a message the operator had queued behind that turn started
3 ms later as the next turn and ran for five minutes with many tool calls.
To the operator, Stop did nothing: `busy` stayed true, new tool and thinking
events kept arriving.

The rule pinned here: a `cancel` that stops a running turn also stops the
queue from moving on. The queued messages stay held, visible in the state
mirror (never dropped), and run in order with the next message the operator
sends.
"""
from __future__ import annotations

import json
import sys
import threading
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(HERE))

import acp_chat  # noqa: E402,F401
from test_acp_chat import (  # noqa: E402
    SESSION_RESULT, FakeClient, make_session, read_lines, user_texts,
)
from test_acp_chat_many_chats import A, FakeMc, Harness  # noqa: E402


def _prompts(client) -> list[str]:
    return [c[2] for c in client.calls if c[0] == "prompt"]


def _wait_busy(sess, timeout=3.0):
    deadline = time.time() + timeout
    while not sess.state()["busy"] and time.time() < deadline:
        time.sleep(0.01)
    assert sess.state()["busy"], "the first turn never started"


def test_stop_ends_the_turn_and_the_queued_message_does_not_start(tmp_path):
    client = FakeClient(session_result=SESSION_RESULT, turns=[
        {"chunks": ["working"], "block": True, "stopReason": "cancelled"},
        {"chunks": ["second reply"]},
        {"chunks": ["third reply"]},
    ])
    sess = make_session(tmp_path, client)
    sess.start()
    sess.prompt("long task")
    _wait_busy(sess)
    queued = sess.prompt("wait, the copy stopped", mode="queue")
    assert queued["queued"] is True

    assert sess.cancel() == {"ok": True}
    assert sess.wait_idle(timeout=5)
    # Give a wrongly started next turn the chance to show itself.
    time.sleep(0.2)

    assert _prompts(client) == ["long task"], "the queued message ran after Stop"
    state = sess.state()
    assert state["busy"] is False
    # Held, not lost: the mirror still lists it for the composer.
    mirrored = json.loads(sess.state_file.read_text())
    assert [q["text"] for q in mirrored["queue"]] == ["wait, the copy stopped"]
    assert mirrored["busy"] is False

    # The next message the operator sends resumes the queue in order.
    answer = sess.prompt("go on")
    assert answer["ok"] is True
    assert sess.wait_idle(timeout=5)
    sess.close()
    assert _prompts(client) == ["long task", "wait, the copy stopped", "go on"]
    assert user_texts(read_lines(sess.transcript_path)) == [
        "long task", "wait, the copy stopped", "go on"]
    assert json.loads(sess.state_file.read_text())["queue"] == []


def test_without_stop_the_queue_still_runs_on_its_own(tmp_path):
    gate = threading.Event()
    client = FakeClient(session_result=SESSION_RESULT, turns=[
        {"chunks": ["one"], "gate": gate}, {"chunks": ["two"]},
    ])
    sess = make_session(tmp_path, client)
    sess.start()
    sess.prompt("first")
    _wait_busy(sess)
    sess.prompt("second", mode="queue")
    gate.set()
    assert sess.wait_idle(timeout=5)
    sess.close()
    assert _prompts(client) == ["first", "second"]


def test_a_cancel_while_idle_holds_nothing(tmp_path):
    client = FakeClient(session_result=SESSION_RESULT, turns=[{"chunks": ["a"]}, {"chunks": ["b"]}])
    sess = make_session(tmp_path, client)
    sess.start()
    assert sess.cancel() == {"ok": True}
    sess.prompt("after an idle stop")
    assert sess.wait_idle(timeout=5)
    sess.close()
    assert _prompts(client) == ["after an idle stop"]
    assert ("cancel", "sid-1") not in client.calls


class _BlockingClient(FakeClient):
    """A further chat's child whose first turn runs until Stop."""

    def __init__(self, **kw):
        kw.setdefault("turns", [{"chunks": ["tool after tool"], "block": True,
                                 "stopReason": "cancelled"}])
        super().__init__(**kw)


def test_stop_of_a_further_chat_ends_its_run(tmp_path):
    """The live path: `cancel` with a chatId, routed by the pool."""
    h = Harness(tmp_path, FakeMc(), ids=["sid-a"], client_class=_BlockingClient)
    try:
        assert h.send({"op": "prompt", "text": "long task", "chatId": A})["ok"]
        chat = h.chat(A)
        _wait_busy(chat)
        held = h.send({"op": "prompt", "text": "queued behind", "mode": "queue", "chatId": A})
        assert held["ok"] is True and held.get("queued") is True

        assert h.send({"op": "cancel", "chatId": A})["ok"] is True
        assert chat.wait_idle(5)
        time.sleep(0.2)

        client = h.clients[0]
        assert ("cancel", "sid-a") in client.calls
        assert _prompts(client) == ["long task"], "the queued message ran after Stop"
        listed = {c["chatId"]: c for c in h.send({"op": "chats"})["chats"]}
        assert listed[A].get("busy") is False
        assert [q["text"] for q in chat.state()["queue"]] == ["queued behind"]
    finally:
        h.close()
