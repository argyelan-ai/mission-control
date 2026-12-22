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
import sys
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
def test_what_cannot_be_confirmed_is_said_not_claimed(chat):
    chat.delegate()
    chat.stop()
    stop = chat.sess.state()["lastStop"]
    assert stop["outcome"] == "incomplete" and "had to be killed" in stop["detail"]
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


if __name__ == "__main__":
    sys.exit(pytest.main([__file__, "-q"]))
