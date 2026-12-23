#!/usr/bin/env python3
"""Stop ends the sub-agents too — and says so only when that is certain.

Measured on omp 18.14.2: after `session/cancel` the turn is `cancelled` and a
sub-agent works on without a single event. A chat that says "stopped" while
something still changes files lies (ADR-117 §2.4).

The agent is a real child process (fake_omp_jobs.py) behind the real
`ACPClient`; whether a helper went on is read from the file it would write.
"""
from __future__ import annotations

import functools
import json
import os
import re
import signal
import subprocess
import sys
import threading
import time
from pathlib import Path

import pytest

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(HERE))

import acp_chat  # noqa: E402
import acp_chat_pool  # noqa: E402
import acp_client  # noqa: E402
from test_acp_chat import FakeClient, SESSION_RESULT, make_session, read_lines, user_texts  # noqa: E402
from test_acp_chat_interrupted import cards, wait_for  # noqa: E402

WORK_S = 1.0


class Chat:
    def __init__(self, tmp: Path, mode="ok", turn="open", jobs_command="jobs"):
        self.work = tmp / "work"
        self.work.mkdir()
        env = {"PATH": "/usr/bin:/bin", "FAKE_MODE": mode, "FAKE_TURN": turn,
               "FAKE_WORK_S": str(WORK_S)}
        self.children = []

        def child():
            client = acp_client.ACPClient(
                command=[sys.executable, str(HERE / "fake_omp_jobs.py")],
                cwd=str(self.work), env=env)
            client.close = functools.partial(client.close, timeout=0.3)
            self.children.append(client)
            return client

        self.sess = acp_chat.ChatSession(
            client_factory=child, cwd=str(self.work), state_dir=tmp / "sessions",
            sessions_dir=tmp / "sessions", jobs_command=jobs_command)
        self.sess.start()
        assert wait_for(lambda: self.sess.state()["commands"])

    def delegate(self):
        self.sess.prompt("delegate", origin="operator")
        assert wait_for(lambda: "delegate" in self.asked())
        assert wait_for(lambda: "".join(self.sess._full_text) == "working on it")

    def stop(self):
        started = time.time()
        assert self.sess.cancel() == {"ok": True}
        assert self.sess.wait_idle(15)
        return time.time() - started

    def helpers_finished(self) -> list[str]:
        """The files the helpers wrote, once they had the time to."""
        time.sleep(WORK_S + 0.4)
        return sorted(p.name for p in self.work.glob("*.txt"))

    def asked(self) -> list[str]:
        log = self.work / "prompts.log"
        return log.read_text().splitlines() if log.exists() else []

    def end_of_turn(self):
        msgs = [l["message"] for l in read_lines(self.sess.transcript_path)
                if l["type"] == "message" and l["message"]["role"] == "assistant"]
        return msgs[-1]["stopReason"]


@pytest.fixture
def real_times():
    """Asked for before ``_short_waits`` sets its own: read from the source."""
    said = (ROOT / "acp_chat.py").read_text()
    return [float(re.search(rf"^{name} = ([\d.]+)$", said, re.M)[1]) for name in (
        "STOP_ANSWER_S", "STOP_COMMAND_TIMEOUT_SECONDS", "STOP_SETTLE_SECONDS", "_LAST_WORDS_S")]


@pytest.fixture(autouse=True)
def _short_waits(monkeypatch):
    monkeypatch.setattr(acp_chat, "STOP_COMMAND_TIMEOUT_SECONDS", 0.5, raising=False)
    monkeypatch.setattr(acp_chat, "STOP_SETTLE_SECONDS", 0.4, raising=False)


@pytest.fixture
def chat(tmp_path, request):
    made = Chat(tmp_path, **getattr(request, "param", {}))
    yield made
    made.sess.close()


def test_stop_ends_the_sub_agent_and_the_one_it_started(chat):
    chat.delegate()
    chat.stop()
    stop = chat.sess.state()["lastStop"]
    assert (stop["outcome"], stop["via"], stop["turn"]) == ("stopped", "jobs", 1)
    assert chat.end_of_turn() == "aborted"
    assert chat.helpers_finished() == []
    assert len(chat.children) == 1, "the agent's process stays"
    assert json.loads(chat.sess.state_file.read_text())["lastStop"] == stop


def test_the_chat_is_busy_until_the_nested_one_is_gone(chat):
    """The parent's job ends first; "stopped" waits for the whole tree."""
    chat.delegate()
    assert chat.stop() >= 0.1
    assert chat.asked().count("/jobs") >= 2


def test_nothing_of_the_command_shows_in_the_chat(chat):
    chat.delegate()
    chat.stop()
    chat.sess.prompt("next")
    assert chat.sess.wait_idle(5)
    path = chat.sess.transcript_path
    raw = path.read_text() + chat.sess.preview_path.read_text()
    assert "/jobs" not in raw and "background job" not in raw.lower()
    assert "Running agent outer" not in raw
    assert user_texts(read_lines(path)) == ["delegate", "next"]
    assert chat.end_of_turn() == "stop"


@pytest.mark.parametrize("chat", [{"mode": "stubborn"}, {"mode": "no_command"},
                                  {"mode": "odd_answer"}], indirect=True)
def test_unconfirmed_by_command_the_process_ends_and_the_chat_goes_on(chat):
    chat.delegate()
    chat.stop()
    stop = chat.sess.state()["lastStop"]
    assert (stop["outcome"], stop["via"]) == ("stopped", "process")
    assert chat.children[0]._proc is None and len(chat.children) == 2
    assert chat.end_of_turn() == "aborted"
    assert chat.helpers_finished() == []
    assert cards(chat.sess.transcript_path) == []
    assert chat.sess.prompt("next")["ok"] is True
    assert chat.sess.wait_idle(5)
    assert chat.end_of_turn() == "stop"


@pytest.mark.parametrize("chat", [{"mode": "no_command"}], indirect=True)
def test_a_command_the_agent_does_not_offer_never_reaches_the_model(chat):
    chat.delegate()
    chat.stop()
    assert chat.asked() == ["delegate"]


@pytest.mark.parametrize("chat", [{"mode": "hang"}], indirect=True)
def test_what_cannot_be_confirmed_is_said_not_claimed(chat, monkeypatch):
    """Something of the agent outlives every signal."""
    monkeypatch.setattr(acp_client, "_signal", lambda pid, number: None)
    monkeypatch.setattr(acp_client.end_all, "__defaults__", (None, 0.2))
    chat.delegate()
    chat.stop()
    stop = chat.sess.state()["lastStop"]
    assert stop["outcome"] == "incomplete" and "could not be ended" in stop["detail"]
    assert chat.end_of_turn() == "error", "never `aborted`"
    found = cards(chat.sess.transcript_path)
    assert [c["data"]["code"] for c in found] == ["stop_incomplete"]
    assert "could not be confirmed" in found[0]["content"]


@pytest.mark.parametrize("chat", [{"turn": "ends"}], indirect=True)
def test_stop_while_idle_ends_a_helper_the_last_turn_left_behind(chat):
    chat.delegate()
    assert chat.sess.wait_idle(5)
    chat.stop()
    assert chat.sess.state()["lastStop"]["outcome"] == "stopped"
    assert chat.sess.state()["busy"] is False and chat.sess.state()["current"] is None
    assert chat.helpers_finished() == []


def test_a_second_press_does_not_cancel_the_command(chat, monkeypatch):
    chat.delegate()
    cancels = []
    client = chat.children[0]
    real = client.cancel
    monkeypatch.setattr(client, "cancel", lambda sid=None: (cancels.append(sid), real(sid)))
    ask = chat.sess._ask_quietly

    def press_again(*args):
        chat.sess.cancel()
        return ask(*args)

    monkeypatch.setattr(chat.sess, "_ask_quietly", press_again)
    chat.stop()
    assert len(cancels) == 1
    assert chat.sess.state()["lastStop"]["via"] == "jobs"


def test_messages_held_behind_a_stop_stay_held(chat):
    chat.delegate()
    chat.sess.prompt("later", mode="queue")
    chat.stop()
    assert [j["text"] for j in chat.sess.state()["queue"]] == ["later"]
    assert "later" not in chat.asked()


def test_an_agent_without_a_jobs_command_stops_as_before(tmp_path):
    client = FakeClient(session_result=SESSION_RESULT, turns=[
        {"chunks": ["w"], "block": True, "stopReason": "cancelled"}])
    sess = make_session(tmp_path, client)
    sess.start()
    sess.prompt("long")
    assert wait_for(lambda: ("prompt", "sid-1", "long") in client.calls)
    sess.cancel()
    assert sess.wait_idle(5)
    sess.cancel()
    assert sess.wait_idle(5)
    sess.close()
    assert [c[0] for c in client.calls].count("prompt") == 1
    assert [c[0] for c in client.calls].count("cancel") == 1
    assert sess.state()["lastStop"] is None


def test_further_chats_and_the_container_daemon_use_the_command(tmp_path, monkeypatch):
    chat = Chat(tmp_path)
    try:
        pool = acp_chat_pool.build_pool(chat.sess, mc=object())
        assert pool._factory("aaaaaaaa-0000-4000-8000-000000000001")._jobs_command == "jobs"
    finally:
        chat.sess.close()
    monkeypatch.setattr(acp_chat.acp_model, "current_selector", lambda *a, **k: "p/m")
    monkeypatch.setattr(acp_chat.acp_chat_events, "session_dir", lambda **k: tmp_path / "a" / "b" / "c")
    assert acp_chat.build_session()._jobs_command == "jobs"


# -- an agent that does not answer to Stop ---------------------------------

#: The slowest answer of a healthy omp that was ever measured, with a
#: twentieth of a processor (18.14.2).
SLOWEST_S = 1.05


def test_the_times_that_count_in_life_leave_a_healthy_agent_room(real_times):
    """Every test here sets short ones of its own, so nobody would notice if
    these became so short that they end agents which only are slow."""
    answer, command, settle, words = real_times
    assert min(answer, command) >= 4 * SLOWEST_S
    # omp itself ends a program that ignores the signal after 1.2 s.
    assert settle >= 3 * 1.2 and words >= 1
    assert 300 <= sum(acp_chat.OPEN_AGAIN_S) <= 900 and list(acp_chat.OPEN_AGAIN_S) == sorted(acp_chat.OPEN_AGAIN_S)
    assert answer <= 10, "and whoever presses Stop does not wait for ever"


def _lives(pid: int) -> bool:
    said = subprocess.run(["ps", "-o", "stat=", "-p", str(pid)], capture_output=True, text=True).stdout.strip()
    return bool(said) and not said.startswith("Z")


def _freeze(chat) -> int:
    pid = chat.children[-1]._proc.pid
    os.kill(pid, signal.SIGSTOP)
    return pid


def _notices(chat) -> list[str]:
    return [line["data"]["code"] for line in read_lines(chat.sess.transcript_path)
            if line.get("customType") == "chat_notice"]


@pytest.fixture
def soon(monkeypatch):
    monkeypatch.setattr(acp_chat, "STOP_ANSWER_S", 0.4)


@pytest.mark.parametrize("chat", [{"mode": "children"}], indirect=True)
def test_a_frozen_agent_is_ended_with_all_it_started(chat, soon):
    chat.delegate()
    names = ["command", "nested"] + (["left"] if Path("/proc/self").exists() else [])
    assert wait_for(lambda: all((chat.work / f"{n}.pid").exists() and (chat.work / f"{n}.pid").read_text().strip()
                                for n in names + ["left"]))
    pids = [int((chat.work / f"{n}.pid").read_text()) for n in names]
    left = int((chat.work / "left.pid").read_text())
    try:
        assert all(map(_lives, pids))
        pids.append(_freeze(chat))
        chat.sess.prompt("later", mode="queue")
        assert chat.stop() < 5
        assert [p for p in pids if _lives(p)] == []
    finally:
        if _lives(left):
            os.kill(left, signal.SIGKILL)  # where the system does not tell whose it is
    stop = chat.sess.state()["lastStop"]
    assert (stop["outcome"], stop["via"], stop["turn"]) == ("stopped", "process", 1) and "hung" not in stop
    assert chat.end_of_turn() == "aborted" and cards(chat.sess.transcript_path) == []
    assert _notices(chat) == ["agent_ended_by_stop"]
    assert [j["text"] for j in chat.sess.state()["queue"]] == ["later"], "held, not lost"
    session = chat.sess.state()["sessionId"]
    chat.sess.prompt("next")
    assert chat.sess.wait_idle(5) and chat.end_of_turn() == "stop"
    assert user_texts(read_lines(chat.sess.transcript_path)) == ["delegate", "later", "next"]
    assert len(chat.children) == 2 and chat.sess.state()["sessionId"] == session


@pytest.mark.parametrize("chat", [{"mode": "slow"}], indirect=True)
def test_a_slow_agent_that_answers_is_left_alone(chat, monkeypatch):
    monkeypatch.setattr(acp_chat, "STOP_ANSWER_S", 1.5)
    chat.delegate()
    assert chat.stop() >= 0.6
    time.sleep(1.5)
    assert chat.sess.state()["lastStop"]["via"] == "jobs"
    assert len(chat.children) == 1 and chat.children[0]._proc.poll() is None and _notices(chat) == []


@pytest.mark.parametrize("chat", [{"turn": "ends"}], indirect=True)
def test_a_frozen_agent_at_rest_is_ended_too(chat):
    chat.delegate()
    assert chat.sess.wait_idle(5)
    pid = _freeze(chat)
    chat.stop()
    stop = chat.sess.state()["lastStop"]
    assert (stop["outcome"], stop["via"]) == ("stopped", "process") and not _lives(pid)
    assert _notices(chat) == ["agent_ended_by_stop"]


def test_stop_is_answered_when_nothing_can_be_sent(chat, soon, monkeypatch):
    """The pipe to a process that does not read is full."""
    chat.delegate()
    held = threading.Event()
    monkeypatch.setattr(chat.children[0], "cancel", lambda sid=None: held.wait(20))
    _freeze(chat)
    began = time.monotonic()
    assert chat.sess.cancel()["ok"] and time.monotonic() - began < 2
    assert chat.sess.wait_idle(5)
    held.set()
    assert chat.sess.state()["lastStop"]["outcome"] == "stopped"


def test_what_the_agent_does_not_have_to_answer_is_no_hanging(chat, soon, monkeypatch):
    """The turn waits for something else than the agent's answer."""
    inside = threading.Event()

    def slow():
        inside.set()
        time.sleep(1.2)

    monkeypatch.setattr(chat.sess, "_follow_runtime_model", slow)
    chat.sess.prompt("delegate")
    assert inside.wait(3)
    chat.stop()
    assert len(chat.children) == 1 and chat.asked() == ["/jobs kill all", "/jobs"]
    assert chat.sess.state()["lastStop"]["via"] == "jobs"


@pytest.fixture
def cannot_open(chat):
    """The child is gone, and the one that comes hangs over the session."""
    (chat.work / "hang-load").touch()
    chat.children[-1]._proc.kill()
    assert wait_for(lambda: not chat.sess._client_alive())
    chat.sess.prompt("go", message_id="m-1", origin="operator")
    assert wait_for(lambda: (chat.work / "loading").exists())
    return chat


def test_stop_ends_a_hanging_opening_and_the_conversation_stays(cannot_open):
    chat, session = cannot_open, cannot_open.sess.state()["sessionId"]
    pid = chat.children[-1]._proc.pid
    chat.sess.prompt("waits", mode="queue", message_id="m-2", origin="operator")
    assert chat.stop() < 3 and not _lives(pid)
    assert chat.sess.state()["lastStop"]["outcome"] == "stopped" and chat.end_of_turn() == "aborted"
    assert cards(chat.sess.transcript_path) == [] and _notices(chat) == [], "his wish, no failure"
    assert chat.sess._deliveries.get("m-1")["reason"] == "cancelled"
    assert [j["text"] for j in chat.sess.state()["queue"]] == ["waits"] and chat.asked() == []
    (chat.work / "hang-load").unlink()
    chat.sess.prompt("next")
    assert chat.sess.wait_idle(5) and chat.asked() == ["waits", "next"]
    assert chat.sess.state()["sessionId"] == "s1" and session in (None, "s1")
    assert chat.sess.state()["resets"] == []


@pytest.mark.parametrize("when", ["at once", "later"])
def test_new_after_that_stop_runs_at_once(cannot_open, when):
    chat = cannot_open
    chat.sess.cancel()
    if when == "later":
        assert chat.sess.wait_idle(5)
    assert chat.sess.new_session(mode="queue")["ok"]
    assert chat.sess.wait_idle(5) and chat.sess.state()["queue"] == []
    assert chat.sess.state()["resets"][-1]["outcome"] == "done", cards(chat.sess.transcript_path)


def test_new_typed_after_a_stop_goes_before_what_waits(chat):
    chat.delegate()
    chat.sess.prompt("waits", mode="queue")
    chat.sess.cancel()
    assert chat.sess.new_session(mode="queue")["position"] == 1
    assert chat.sess.wait_idle(8)
    assert chat.sess.state()["resets"][-1]["outcome"] == "done"


@pytest.fixture
def new_takes(chat, monkeypatch):
    """`/new` on the process that serves, and Stop falls into it."""
    child, inside = chat.children[0], threading.Event()
    real = child.new_session

    def new_session(*a, **k):
        inside.set()
        time.sleep(1.0)
        return real(*a, **k)

    monkeypatch.setattr(child, "new_session", new_session)
    chat.delegate()
    chat.stop()
    chat.sess.new_session(mode="queue")
    assert inside.wait(3)
    return chat


def test_stop_in_new_leaves_a_healthy_agent_alone(new_takes, soon):
    chat, pid = new_takes, new_takes.children[0]._proc.pid
    chat.stop()
    assert _lives(pid) and len(chat.children) == 1 and _notices(chat) == [] and cards(chat.sess.transcript_path) == []
    assert chat.sess.state()["resets"][-1]["outcome"] == "done"


def test_stop_in_new_ends_one_that_hangs_and_says_so(new_takes, soon):
    chat, pid = new_takes, _freeze(new_takes)
    began = time.monotonic()
    chat.sess.cancel()
    time.sleep(0.2)
    assert _lives(pid), "it has the same time as ever"
    assert chat.sess.wait_idle(8) and time.monotonic() - began < 5 and not _lives(pid)
    assert _notices(chat)[-1] == "agent_ended_by_stop"
    chat.sess.prompt("next")
    assert chat.sess.wait_idle(5) and chat.end_of_turn() == "stop"


def test_the_number_of_a_child_that_is_over_is_somebody_elses():
    class Over:
        stdin = stdout = stderr = None

        def __init__(self, pid):
            self.pid = pid

        def poll(self):
            return 0

        def wait(self, timeout=None):
            return 0

    other = subprocess.Popen(["sleep", "30"])
    client = acp_client.ACPClient(command=["true"])
    client._proc = Over(other.pid)
    try:
        client.end_hard()
        assert other.poll() is None
    finally:
        other.kill()
        other.wait()


def test_a_message_right_after_the_end_runs_although_the_new_process_still_opens(chat, soon, monkeypatch):
    """The chat says "stopped", the person writes, and nothing runs: it lay
    there until the message after it."""
    chat.delegate()
    real, opening = chat.sess._restart_child, threading.Event()
    monkeypatch.setattr(chat.sess, "_restart_child", lambda *a: (opening.set(), time.sleep(0.5), real(*a))[2])
    chat.sess.prompt("waits", mode="queue")
    _freeze(chat)
    chat.sess.cancel()
    assert opening.wait(5) and chat.end_of_turn() == "aborted"
    chat.sess.prompt("wake up", mode="queue", origin="nudge")
    assert not chat.sess._goes_on, "MC itself does not undo a Stop"
    assert chat.sess.prompt("next", mode="queue", origin="operator")["queued"]
    assert chat.sess.wait_idle(8)
    assert chat.sess.state()["queue"] == [] and [x for x in chat.asked() if not x.startswith("/jobs")] == [
        "delegate", "waits", "wake up", "next"], "oldest first, as after every Stop"


@pytest.mark.parametrize("chat", [{}, {"mode": "hang"}], indirect=True)
def test_the_second_stop_holds_again(chat):
    """A message written at rest let the queue go on, and the word stayed:
    the next Stop ended one turn, and the others started all the same."""
    chat.delegate()
    for text in ("delegate a", "delegate b"):
        chat.sess.prompt(text, mode="queue", origin="operator")
    chat.stop()
    assert [j["text"] for j in chat.sess.state()["queue"]] == ["delegate a", "delegate b"]
    real, gate = chat.sess._run_turn, threading.Event()
    chat.sess._run_turn = lambda *a, **k: (gate.wait(5), real(*a, **k))[1]
    chat.sess.prompt("delegate c", mode="queue", origin="operator")  # "a" begins
    chat.sess.cancel()
    gate.set()
    assert chat.sess.wait_idle(15)
    assert [j["text"] for j in chat.sess.state()["queue"]] == ["delegate b", "delegate c"]


def test_stop_once_more_while_the_new_process_still_opens(chat, soon, monkeypatch):
    chat.delegate()
    real, opening = chat.sess._restart_child, threading.Event()
    monkeypatch.setattr(chat.sess, "_restart_child", lambda *a: (opening.set(), time.sleep(0.6), real(*a))[2])
    _freeze(chat)
    chat.sess.cancel()
    assert opening.wait(5)
    chat.sess.prompt("next", mode="queue", origin="operator")
    chat.sess.cancel()
    assert chat.sess.wait_idle(8) and [j["text"] for j in chat.sess.state()["queue"]] == ["next"]


def test_a_message_before_the_stop_is_over_runs_after_it(chat):
    chat.delegate()
    real, sent = chat.sess._settle_stop, []

    def settle(*a):
        if not sent:
            sent.append(chat.sess.prompt("on its way", mode="queue", origin="operator"))
        return real(*a)

    chat.sess._settle_stop = settle
    chat.sess.cancel()
    assert chat.sess.wait_idle(8)
    assert chat.sess.state()["queue"] == [] and "on its way" in chat.asked()


def test_two_presses_end_it_once(chat, soon, monkeypatch):
    chat.delegate()
    ended, real = [], chat.children[0].end_hard
    monkeypatch.setattr(chat.children[0], "end_hard", lambda: (ended.append(1), real())[1])
    _freeze(chat)
    chat.sess.cancel()
    chat.stop()
    assert ended == [1] and _notices(chat) == ["agent_ended_by_stop"]


def test_the_next_message_after_a_stop_is_not_ended_by_the_old_watch(chat, monkeypatch):
    monkeypatch.setattr(acp_chat, "STOP_ANSWER_S", 0.8)
    chat.delegate()
    chat.stop()
    chat.sess.prompt("delegate")
    time.sleep(1.2)
    assert chat.sess.state()["busy"] and len(chat.children) == 1
    chat.stop()


if __name__ == "__main__":
    sys.exit(pytest.main([__file__, "-q"]))
