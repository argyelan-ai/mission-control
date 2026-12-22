#!/usr/bin/env python3
"""A message with an id is delivered once — and never swallowed (ADR-117 §5.2).

A plain list of "ids already seen" is wrong: the queue lives in memory, so
after a restart a held message is gone while its id is known, and the retry
would be refused for ever. The daemon keeps a delivery STATE per id instead,
durably. What the agent got is read from the fake client's `prompt` calls,
what the chat shows from the transcript.
"""
from __future__ import annotations

import json
import sys
import threading
from pathlib import Path

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(HERE))

import acp_chat  # noqa: E402
import acp_chat_delivery as delivery  # noqa: E402
import acp_client  # noqa: E402
from test_acp_chat import (  # noqa: E402
    SESSION_RESULT, FakeClient, make_session, read_lines, user_texts,
)
from test_acp_chat_interrupted import cards, prompts, wait_for  # noqa: E402
from test_acp_chat_many_chats import A, FakeMc, Harness  # noqa: E402

ID = "0b8f3c1e-0000-4000-8000-000000000001"
ID2 = "0b8f3c1e-0000-4000-8000-000000000002"


def started(tmp_path, turns=None, **kw):
    client = FakeClient(session_result=SESSION_RESULT, turns=turns, **kw)
    sess = make_session(tmp_path, client)
    sess.start()
    return sess, client


def stored(sess) -> dict:
    rows = json.loads((sess._state_dir / delivery.FILENAME).read_text())["messages"]
    return {r["id"]: r for r in rows}


def stop_mid_turn(sess, gate):
    """The daemon goes away while a turn runs."""
    sess.close()
    gate.set()
    assert sess.wait_idle(5)


# ── once ──────────────────────────────────────────────────────────────────


def test_the_same_id_twice_is_one_delivery(tmp_path):
    sess, client = started(tmp_path, [{"chunks": ["hi"]}])
    first = sess.prompt("hello", message_id=ID)
    assert first["ok"] and first["messageId"] == ID and "duplicate" not in first
    assert first["delivery"] == {"state": "queued", "attempt": 1}
    assert sess.wait_idle(5)
    again = sess.prompt("hello", message_id=ID)
    assert again == {"ok": True, "duplicate": True, "messageId": ID,
                     "delivery": {"state": "ended", "attempt": 1, "reason": "answered"}}
    assert sess.wait_idle(5)
    sess.close()
    assert prompts(client) == ["hello"]


def test_a_delivered_id_stays_delivered_after_a_restart(tmp_path):
    sess, _ = started(tmp_path, [{"chunks": ["hi"]}])
    sess.prompt("hello", message_id=ID)
    assert sess.wait_idle(5)
    sess.close()
    sess, client = started(tmp_path)
    assert sess.prompt("hello", message_id=ID)["duplicate"] is True
    assert sess.wait_idle(5)
    sess.close()
    assert prompts(client) == []


def test_a_repeat_while_it_runs_or_waits_is_answered_with_its_state(tmp_path):
    gate = threading.Event()
    sess, client = started(tmp_path, [{"chunks": ["x"], "gate": gate}, {"chunks": ["y"]}])
    sess.prompt("one", message_id=ID)
    assert wait_for(lambda: prompts(client) == ["one"])
    held = sess.prompt("two", mode="queue", message_id=ID2)
    assert held["queued"] is True and held["delivery"]["state"] == "queued"
    assert sess.prompt("one", mode="queue", message_id=ID)["delivery"]["state"] == "handed_over"
    assert sess.prompt("two", mode="queue", message_id=ID2)["delivery"]["state"] == "queued"
    assert len(sess.state()["queue"]) == 1
    gate.set()
    assert sess.wait_idle(5)
    sess.close()
    assert prompts(client) == ["one", "two"]


def test_two_repeats_at_the_same_moment_are_one_delivery(tmp_path):
    sess, client = started(tmp_path)
    go = threading.Barrier(8)
    answers = []

    def send():
        go.wait()
        answers.append(sess.prompt("hello", mode="queue", message_id=ID))

    threads = [threading.Thread(target=send) for _ in range(8)]
    [t.start() for t in threads]
    [t.join() for t in threads]
    assert wait_for(lambda: prompts(client) == ["hello"]) and sess.wait_idle(5)
    sess.close()
    assert prompts(client) == ["hello"]
    assert sum(1 for a in answers if a.get("duplicate")) == 7


# ── never swallowed ───────────────────────────────────────────────────────


def test_a_message_lost_with_the_queue_is_delivered_again(tmp_path):
    """The case a plain "already seen" list swallows."""
    gate = threading.Event()
    sess, old = started(tmp_path, [{"chunks": ["x"], "gate": gate}])
    sess.prompt("long one")
    assert wait_for(lambda: prompts(old) == ["long one"])
    assert sess.prompt("held", mode="queue", message_id=ID)["queued"] is True
    stop_mid_turn(sess, gate)

    sess, client = started(tmp_path)
    assert cards(sess.transcript_path, "queue_lost")
    assert prompts(client) == [], "nothing is resent on its own"
    answer = sess.prompt("held", message_id=ID)
    assert answer["ok"] and "duplicate" not in answer
    assert answer["delivery"] == {"state": "queued", "attempt": 2}
    assert sess.wait_idle(5)
    assert sess.prompt("held", message_id=ID)["duplicate"] is True
    sess.close()
    assert prompts(client) == ["held"]
    assert user_texts(read_lines(sess.transcript_path)).count("held") == 1


def test_a_turn_a_restart_broke_off_is_a_second_attempt_in_the_same_bubble(tmp_path):
    gate = threading.Event()
    sess, old = started(tmp_path, [{"chunks": ["half"], "gate": gate}])
    sess.prompt("hello", message_id=ID)
    assert wait_for(lambda: prompts(old) == ["hello"])
    assert stored(sess)[ID]["state"] == "handed_over"
    stop_mid_turn(sess, gate)
    assert stored(sess)[ID]["state"] == "handed_over", "a retired session records nothing"

    sess, client = started(tmp_path, [{"chunks": ["all of it"]}])
    assert prompts(client) == [], "an unconfirmed message is never resent on its own"
    answer = sess.prompt("hello", message_id=ID)
    assert answer["delivery"]["attempt"] == 2
    assert sess.wait_idle(5)
    sess.close()
    assert prompts(client) == ["hello"]
    assert user_texts(read_lines(sess.transcript_path)) == ["hello"], "one bubble"
    assert stored(sess)[ID]["reason"] == "answered"


def test_a_failed_turn_may_go_again_a_stopped_one_not(tmp_path):
    sess, client = started(tmp_path, [
        {"raise": acp_client.ACPError("session/prompt failed: boom")}, {"chunks": ["ok"]},
        {"chunks": ["w"], "block": True, "stopReason": "cancelled"},
    ])
    sess.prompt("a", message_id=ID)
    assert sess.wait_idle(5)
    assert stored(sess)[ID]["reason"] == "rpc_error"
    assert sess.prompt("a", message_id=ID)["delivery"]["attempt"] == 2
    assert sess.wait_idle(5)
    sess.prompt("b", message_id=ID2)
    assert wait_for(lambda: prompts(client)[-1] == "b")
    sess.cancel()
    assert sess.wait_idle(5)
    late = sess.prompt("b", message_id=ID2)
    assert late["duplicate"] is True and late["delivery"]["reason"] == "cancelled"
    sess.close()
    assert prompts(client) == ["a", "a", "b"]


def test_a_turn_with_tools_only_is_not_done_twice(tmp_path):
    """No text at the end, but the work is done: `empty_turn` broke nothing off."""
    sess, client = started(tmp_path)
    sess.prompt("tidy up", message_id=ID)
    assert sess.wait_idle(5)
    late = sess.prompt("tidy up", message_id=ID)
    assert late["duplicate"] is True and late["delivery"]["reason"] == "empty_turn"
    sess.close()
    assert prompts(client) == ["tidy up"]


def test_a_message_that_never_reached_the_agent_is_lost_not_ended(tmp_path):
    sess, client = started(tmp_path)
    client._proc = type("P", (), {"poll": lambda self: 1})()  # dead child
    client.initialize = lambda timeout=30.0: (_ for _ in ()).throw(RuntimeError("no start"))
    sess.prompt("hello", message_id=ID)
    assert sess.wait_idle(5)
    sess.close()
    assert prompts(client) == []
    assert stored(sess)[ID]["state"] == "lost"


def test_a_message_taken_back_is_not_run_by_a_late_repeat(tmp_path):
    gate = threading.Event()
    sess, client = started(tmp_path, [{"chunks": ["x"], "gate": gate}])
    sess.prompt("one")
    assert wait_for(lambda: prompts(client) == ["one"])
    sess.prompt("two", mode="queue", message_id=ID)
    assert [j["messageId"] for j in sess.queue_clear()["dropped"]] == [ID]
    late = sess.prompt("two", mode="queue", message_id=ID)
    assert late["error"] == "message_withdrawn" and late["delivery"]["reason"] == "withdrawn"
    gate.set()
    assert sess.wait_idle(5)
    sess.close()
    assert prompts(client) == ["one"]


# ── the record comes first ────────────────────────────────────────────────


def test_handed_over_is_on_disk_before_the_agent_gets_the_text(tmp_path):
    seen = []

    class Peek(FakeClient):
        def prompt(self, session_id, text, timeout=600.0):
            seen.append(stored(sess)[ID]["state"])
            return super().prompt(session_id, text, timeout)

    client = Peek(session_result=SESSION_RESULT)
    sess = make_session(tmp_path, client)
    sess.start()
    sess.prompt("hello", message_id=ID)
    assert sess.wait_idle(5)
    sess.close()
    assert seen == ["handed_over"]


def test_a_message_that_cannot_be_recorded_is_refused_not_sent(tmp_path, monkeypatch):
    sess, client = started(tmp_path)
    monkeypatch.setattr(delivery.os, "fsync", lambda fd: (_ for _ in ()).throw(OSError("disk full")))
    answer = sess.prompt("hello", message_id=ID)
    assert answer["ok"] is False and answer["error"] == "not_recorded"
    assert sess.state()["busy"] is False
    monkeypatch.undo()
    assert sess.prompt("hello", message_id=ID)["delivery"]["attempt"] == 1
    assert sess.wait_idle(5)
    sess.close()
    assert prompts(client) == ["hello"]


def test_a_refused_message_is_not_known(tmp_path):
    gate = threading.Event()
    sess, client = started(tmp_path, [{"chunks": ["x"], "gate": gate}])
    sess.prompt("one")
    assert sess.prompt("two", message_id=ID)["error"] == "busy"
    gate.set()
    assert sess.wait_idle(5)
    assert "duplicate" not in sess.prompt("two", message_id=ID)
    assert sess.wait_idle(5)
    sess.close()
    assert prompts(client) == ["one", "two"]


def test_another_text_under_a_used_id_is_refused(tmp_path):
    sess, client = started(tmp_path)
    sess.prompt("hello", message_id=ID)
    assert sess.wait_idle(5)
    assert sess.prompt("other", message_id=ID) == {"ok": False, "error": "message_id_conflict"}
    assert sess.prompt("x", message_id="../etc") == {"ok": False, "error": "bad_message_id"}
    sess.close()
    assert prompts(client) == ["hello"]


# ── without an id: as before ──────────────────────────────────────────────


def test_without_an_id_nothing_changes(tmp_path):
    sess, client = started(tmp_path)
    assert sess.prompt("hello") == {"ok": True, "turn": 1}
    assert sess.wait_idle(5)
    assert sess.prompt("hello") == {"ok": True, "turn": 2}
    assert sess.wait_idle(5)
    sess.close()
    assert prompts(client) == ["hello", "hello"]
    assert not (sess._state_dir / delivery.FILENAME).exists()
    assert all("messageId" not in line for line in read_lines(sess.transcript_path))


def test_a_damaged_file_never_stops_the_chat(tmp_path):
    (tmp_path / "state").mkdir()
    good = {"id": ID, "state": "ended", "reason": "answered", "attempt": 1,
            "digest": delivery.digest_of("hello")}
    (tmp_path / "state" / delivery.FILENAME).write_text(json.dumps({"messages": [
        3, {"id": ID2}, {**good, "id": ID2, "attempt": True}, good]}))
    sess, client = started(tmp_path)
    assert sess.prompt("hello", message_id=ID)["duplicate"] is True
    assert sess.prompt("hello", message_id=ID2)["delivery"]["attempt"] == 1
    assert sess.wait_idle(5)
    sess.close()
    assert prompts(client) == ["hello"]


def test_only_finished_messages_are_forgotten(tmp_path, monkeypatch):
    monkeypatch.setattr(delivery, "KEEP", 3)
    ledger = delivery.DeliveryLedger(tmp_path / delivery.FILENAME)
    ledger.accept("open", "t")
    for i in range(6):
        ledger.accept(f"m{i}", "t")
        ledger.handed_over(f"m{i}")
        ledger.finish(f"m{i}", "answered")
    rows = json.loads((tmp_path / delivery.FILENAME).read_text())["messages"]
    assert [r["id"] for r in rows] == ["open", "m4", "m5"]


# ── the wire ──────────────────────────────────────────────────────────────


def test_the_control_op_passes_the_id_for_both_kinds_of_chat(tmp_path):
    h = Harness(tmp_path, FakeMc(), ids=["sid-a"])
    try:
        op = {"op": "prompt", "text": "hello", "messageId": ID}
        assert h.send(op)["messageId"] == ID
        assert h.default.wait_idle(5)
        assert h.send(op)["duplicate"] is True
        # A further chat has its own states; its first message opens it, a
        # repeat that arrives while it opens is still one delivery.
        h.send({**op, "chatId": A})
        h.send({**op, "chatId": A})
        chat = h.chat(A)
        assert wait_for(lambda: prompts(h.clients[0]) == ["hello"]) and chat.wait_idle(5)
        assert h.send({**op, "chatId": A})["duplicate"] is True
        assert prompts(h.clients[0]) == ["hello"]
        assert prompts(h.default_client) == ["hello"]
    finally:
        h.close()


if __name__ == "__main__":
    import pytest

    sys.exit(pytest.main([__file__, "-q"]))
