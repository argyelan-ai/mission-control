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
    """The agent has the message. Stopped before that, it never gets it."""
    deadline = time.time() + timeout
    while not _prompts(sess._client) and time.time() < deadline:
        time.sleep(0.01)
    assert _prompts(sess._client) and sess.state()["busy"], "the first turn never started"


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


# ── every turn that ends abnormally ends in the transcript too ─────────────
#
# Live 13.12.2026: the further chat's omp child got SIGTERM while the model
# had not written anything yet. omp answered the prompt `cancelled` on its
# way out, the daemon went idle (`busy: false`), but the chat's transcript
# ended on the operator's message. The backend reads the turn state from
# that file (`chat_turn_state._omp_turn_ended`, the same rule as
# `omp_chat.transcript_suggests_turn_ended`): a last user line is "working",
# so the UI showed the working line for minutes. A cancelled turn WITH
# output ended on `stopReason: null` — also read as working.

BACKEND = ROOT.parent.parent / "backend"
sys.path.insert(0, str(BACKEND))

from app.services.omp_chat import OmpLineParser, transcript_suggests_turn_ended  # noqa: E402
import acp_client  # noqa: E402


def _last_message(path):
    msgs = [l for l in read_lines(path) if l.get("type") == "message"]
    return msgs[-1]["message"] if msgs else None


def _run_one(tmp_path, turn, *, cancel=False):
    client = FakeClient(session_result=SESSION_RESULT, turns=[turn])
    sess = make_session(tmp_path, client)
    sess.start()
    sess.prompt("long task")
    if cancel:
        _wait_busy(sess)
        sess.cancel()
    assert sess.wait_idle(timeout=5)
    sess.close()
    return sess


def test_a_stop_before_any_output_ends_the_turn_in_the_transcript(tmp_path):
    sess = _run_one(tmp_path, {"chunks": [], "block": True, "stopReason": "cancelled"},
                    cancel=True)
    last = _last_message(sess.transcript_path)
    assert last["role"] == "assistant" and last["stopReason"] == "aborted"
    assert last["content"] == [], "no empty bubble — only the turn end"
    end_line = [l for l in read_lines(sess.transcript_path) if l.get("type") == "message"][-1]
    assert OmpLineParser()(json.dumps(end_line)) == [], "the chat renders nothing for it"
    assert transcript_suggests_turn_ended(Path(sess.transcript_path))


def test_a_stop_after_output_ends_the_turn_in_the_transcript(tmp_path):
    sess = _run_one(tmp_path, {"chunks": ["half an ans"], "block": True,
                               "stopReason": "cancelled"}, cancel=True)
    last = _last_message(sess.transcript_path)
    assert last["stopReason"] == "aborted"
    assert transcript_suggests_turn_ended(Path(sess.transcript_path))


def test_a_failed_prompt_ends_the_turn_in_the_transcript(tmp_path):
    sess = _run_one(tmp_path, {"raise": acp_client.ACPError("session/prompt failed: boom")})
    last = _last_message(sess.transcript_path)
    assert last["role"] == "assistant" and last["stopReason"] == "error"
    assert transcript_suggests_turn_ended(Path(sess.transcript_path))


def test_a_normal_reply_still_ends_with_stop(tmp_path):
    sess = _run_one(tmp_path, {"chunks": ["done"]})
    last = _last_message(sess.transcript_path)
    assert last["stopReason"] == "stop"
    assert [c.get("text") for c in last["content"]] == ["done"]


class _Proc:
    def __init__(self):
        self.dead = False

    def poll(self):
        return 1 if self.dead else None


class _SigtermedClient(FakeClient):
    """omp on SIGTERM: answers the running prompt `cancelled`, then exits —
    the daemon may still see it alive when the turn ends."""

    def __init__(self, **kw):
        super().__init__(**kw)
        self._proc = _Proc()

    def prompt(self, session_id, text, timeout=600.0):
        self.calls.append(("prompt", session_id, text))
        return acp_client.PromptResult(stopReason="cancelled", usage=None)


def test_a_child_killed_by_sigterm_ends_the_turn_and_the_next_prompt_reloads(tmp_path):
    killed = _SigtermedClient(session_result=SESSION_RESULT)
    fresh = FakeClient(session_result=SESSION_RESULT, turns=[{"chunks": ["back"]}])
    made = [killed, fresh]
    sess = acp_chat.ChatSession(
        client_factory=lambda: made.pop(0), cwd=str(tmp_path / "work"),
        state_dir=tmp_path / "state", sessions_dir=tmp_path / "sessions",
    )
    sess.start()
    sess.prompt("long task")
    assert sess.wait_idle(timeout=5)
    assert transcript_suggests_turn_ended(Path(sess.transcript_path)), \
        "the UI would show the working line after the kill"
    killed._proc.dead = True  # the process is gone now

    assert sess.prompt("are you there?")["ok"] is True
    assert sess.wait_idle(timeout=5)
    sess.close()
    assert ("load_session", "sid-1", str(tmp_path / "work")) in fresh.calls
    assert ("prompt", "sid-1", "are you there?") in fresh.calls
    assert _last_message(sess.transcript_path)["stopReason"] == "stop"


def test_a_further_chat_stopped_before_output_reads_as_ended(tmp_path):
    class _Blocking(FakeClient):
        def __init__(self, **kw):
            kw.setdefault("turns", [{"chunks": [], "block": True, "stopReason": "cancelled"}])
            super().__init__(**kw)

    h = Harness(tmp_path, FakeMc(), ids=["sid-a"], client_class=_Blocking)
    try:
        h.send({"op": "prompt", "text": "long task", "chatId": A})
        chat = h.chat(A)
        _wait_busy(chat)
        h.send({"op": "cancel", "chatId": A})
        assert chat.wait_idle(5)
        assert transcript_suggests_turn_ended(Path(chat.transcript_path))
    finally:
        h.close()
