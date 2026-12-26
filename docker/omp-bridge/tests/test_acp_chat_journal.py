#!/usr/bin/env python3
"""The journal in the chat daemon (ADR-117 §6): next to today's transcript,
off by default, and never at the chat's expense."""
from __future__ import annotations

import json
import os
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
sys.path.insert(0, str(HERE.parent))

import acp_chat  # noqa: E402
import acp_chat_journal  # noqa: E402
import acp_chat_pool  # noqa: E402
import acp_client  # noqa: E402
import model_errors  # noqa: E402
import chat_journal  # noqa: E402
from test_acp_chat import FakeClient, SESSION_RESULT, make_session, read_lines, user_texts  # noqa: E402
from test_acp_chat_interrupted import wait_for  # noqa: E402

CHAT = "aaaaaaaa-0000-4000-8000-000000000001"


def journal_file(tmp: Path, session="sid-1") -> Path:
    return tmp / "sessions" / ".mc" / "journal" / f"{session}.jsonl"


def lines(tmp: Path, type_=None, session="sid-1") -> list[dict]:
    found = list(chat_journal.read_lines(journal_file(tmp, session)))
    assert [x["n"] for x in found] == list(range(1, len(found) + 1))
    return [x for x in found if type_ in (None, x["type"])]


def start(tmp, client=None, **kw):
    client = client or FakeClient(session_result=SESSION_RESULT)
    sess = make_session(tmp, client, **{"journal": True, **kw})
    sess.start()
    return sess


def run(sess, text="hi", **kw):
    answer = sess.prompt(text, **kw)
    assert answer["ok"], answer
    assert sess.wait_idle(5)


def kill(sess):
    """The daemon is gone from one moment to the next: nothing is closed."""
    with sess._lock:
        sess._closed = True
        sess._journal._stop.set()
        sess._journal.map.journal.close()


def in_a_turn(tmp, text="hi", **kw):
    """A daemon killed after the first words of a reply."""
    client = FakeClient(session_result=SESSION_RESULT, turns=[{"chunks": ["half ", "an answer"], "block": True}])
    sess = start(tmp, client, **kw)
    sess.prompt(text, origin="operator", message_id="m-1")
    assert wait_for(lambda: "".join(sess._full_text) == "half an answer")
    sess.prompt("held", mode="queue", message_id="m-2")
    sess._journal.do("write_open")
    kill(sess)
    client._cancelled.set()
    return sess


# ---- the switch ------------------------------------------------------------------


def test_off_by_default_nothing_is_written_and_nothing_else_changes(tmp_path):
    sess = start(tmp_path, journal=False)
    run(sess)
    assert sorted(p.name for p in (tmp_path / "sessions" / ".mc").iterdir()) \
        == sorted([sess.transcript_path.name, "previews"])
    assert "journal" not in sess.state()
    sess.close()


def test_the_container_switches_it_on_by_its_environment_only(tmp_path, monkeypatch):
    monkeypatch.setattr(acp_chat.acp_model, "current_selector", lambda *a, **k: "p/m")
    monkeypatch.setattr(acp_chat.acp_chat_events, "session_dir", lambda **k: tmp_path / "a" / "b" / "c")
    hook = tmp_path / "ext.mjs"
    hook.write_text("")
    monkeypatch.setenv("OMP_CHAT_EXT_FILE", str(hook))
    monkeypatch.delenv("MC_SEAL_PROFILE", raising=False)
    monkeypatch.delenv(chat_journal.SWITCH_ENV, raising=False)
    off = acp_chat.build_session()
    assert off._journal is None and off._session_lock is None
    assert off._client_factory()._report_hook is None
    monkeypatch.setenv(chat_journal.SWITCH_ENV, "1")
    on = acp_chat.build_session()
    assert on._journal is not None and on._client_factory()._report_hook == str(hook)
    further = acp_chat_pool.build_pool(on, mc=object())._factory(CHAT)
    assert further._journal is not None and further._journal._chat == CHAT


def test_a_sealed_place_keeps_its_gate_as_the_only_hook(monkeypatch):
    monkeypatch.setenv("MC_SEAL_PROFILE", "sealed.reader")
    monkeypatch.setenv("OMP_CHAT_EXT_FILE", __file__)
    assert acp_client.chat_report_hook() is None


# ---- a chat -----------------------------------------------------------------------


def test_a_turn_stands_in_both_records_and_the_first_line_names_the_cut(tmp_path):
    client = FakeClient(session_result=SESSION_RESULT, turns=[
        {"chunks": ["Hello ", "you"], "usage": {"inputTokens": 5, "outputTokens": 2}}])
    sess = start(tmp_path, client)
    first = lines(tmp_path)[0]
    copy = sess.transcript_path
    assert (first["type"], first["copy"]["file"], first["via"]) == ("opened", copy.name, "new_session")
    assert first["copy"]["bytes"] == len(copy.read_bytes().splitlines(True)[0]), "behind the header"
    run(sess, "hi", origin="operator", message_id="m-1")
    begin, = lines(tmp_path, "turn_started")
    assert (begin["message"], begin["model"], begin["effort"]) == ("m-1", "model-a", "medium")
    assert [(x["kind"], x["data"].get("role"), x["data"]["text"]) for x in lines(tmp_path, "entry")] == [
        ("message", "user", "hi"), ("message", "assistant", "Hello you")]
    end, = lines(tmp_path, "turn_ended")
    assert (end["reason"], end["usage"]["output"], end["turn"]) == ("completed", 2, begin["turn"])
    assert end["copy_bytes"] <= copy.stat().st_size
    assert user_texts(read_lines(copy)) == ["hi"]
    assert sess.state()["journal"]["ok"] is True
    sess.close()
    assert lines(tmp_path)[-1]["reason"] == "shutdown"


def test_a_restart_goes_on_in_the_same_journal_and_writes_nothing_old_twice(tmp_path):
    sess = start(tmp_path)
    run(sess, "one", message_id="m-1")
    sess.close()
    replay = FakeClient(session_result=SESSION_RESULT, turns=[{"chunks": ["two"]}])
    load = replay.load_session

    def loads(*args, **kw):
        replay.fire({"update": {"sessionUpdate": "agent_message_chunk", "messageId": "new",
                                "content": {"type": "text", "text": "old words"}}})
        return load(*args, **kw)

    replay.load_session = loads
    again = start(tmp_path, replay)
    run(again, "two", message_id="m-2")
    assert [x["via"] for x in lines(tmp_path, "opened")] == ["new_session", "pointer"]
    assert "old words" not in journal_file(tmp_path).read_text()
    assert again.transcript_path.name == lines(tmp_path, "opened")[1]["copy"]["file"]
    again.close()


def test_resumed_without_a_replay_where_the_agent_offers_it(tmp_path):
    sess = start(tmp_path)
    sess._apply_context_fill({"used": 10, "size": 100})
    sess._write_state()
    sess.close()
    calls = []

    class Resumes(FakeClient):
        can_resume = True

        def resume_session(self, sid, cwd):
            calls.append(sid)
            if self._load_raises is not None:
                raise self._load_raises
            self.last_session_result = dict(self._session_result)

    client = Resumes(session_result=SESSION_RESULT)
    again = start(tmp_path, client)
    assert calls == ["sid-1"] and not [c for c in client.calls if c[0] == "load_session"]
    assert again.state()["context"]["used"] == 10, "the replay used to say it"
    again.close()
    off = Resumes(session_result=SESSION_RESULT)
    start(tmp_path, off, journal=False).close()
    assert calls == ["sid-1"] and [c for c in off.calls if c[0] == "load_session"]


# ---- what a kill leaves ---------------------------------------------------------------


@pytest.mark.parametrize("loads", [True, False])
def test_a_turn_cut_off_by_a_kill_is_closed_where_it_happened(tmp_path, loads):
    """Kritik G6: also when the old session can no longer be loaded."""
    in_a_turn(tmp_path)
    client = FakeClient(session_result={**SESSION_RESULT, "sessionId": "sid-2"},
                        load_raises=None if loads else acp_client.ACPError("no such session"))
    again = start(tmp_path, client)
    old = lines(tmp_path)
    end, = [x for x in old if x["type"] == "turn_ended"]
    assert (end["reason"], end["by"]) == ("interrupted", "next_start")
    half = [x for x in old if x["type"] == "entry" and x["data"].get("role") == "assistant"]
    assert [(x["data"]["text"], x["data"]["incomplete"]) for x in half] == [("half an answer", True)]
    assert [(x["id"], x["status"]) for x in old if x["type"] == "message"][-1] == ("m-2", "lost")
    assert not list(journal_file(tmp_path).parent.glob("*.open.json"))
    if loads:
        assert old[-1]["n"] > end["n"] and not journal_file(tmp_path, "sid-2").exists()
    else:
        new = lines(tmp_path, session="sid-2")
        assert (new[0]["type"], new[0]["previous"]) == ("opened", "sid-1")
        assert not [x for x in new if x["type"] == "turn_ended"]
    cards = [x["data"]["code"] for x in lines(tmp_path, "entry", "sid-1" if loads else "sid-2")
             if x["kind"] == "error"]
    assert "turn_interrupted" in cards and "queue_lost" in cards
    again.close()


@pytest.mark.parametrize("known", [True, False])
def test_the_next_session_of_a_chat_goes_on_behind_the_last_one(tmp_path, monkeypatch, known):
    """The chat orders over all its sessions; the clock may have been set back."""
    ahead = chat_journal.now_ms() + 3_600_000
    monkeypatch.setattr(chat_journal, "now_ms", lambda: ahead)
    monkeypatch.setattr(chat_journal.ChatJournal.__init__, "__kwdefaults__", {"clock": lambda: ahead})
    sess = start(tmp_path)
    run(sess)
    sess.close()
    monkeypatch.undo()
    if not known:
        (tmp_path / "state" / "acp-chat.json").unlink()
        (tmp_path / "sessions" / "acp-chat-state.json").unlink()
    client = FakeClient(session_result={**SESSION_RESULT, "sessionId": "sid-2"},
                        load_raises=acp_client.ACPError("no such session"))
    again = start(tmp_path, client)
    run(again, "next")
    old, new = lines(tmp_path), lines(tmp_path, session="sid-2")
    assert min(x["ts"] for x in new if "ts" in x) > max(x["ts"] for x in old if "ts" in x)
    assert all(x["began"] < x["ts"] for x in new if x["type"] == "turn_started")
    again.close()


def test_the_start_closes_a_further_chats_turn_too(tmp_path):
    """It opens only with its next message, which may never come."""
    in_a_turn(tmp_path, chat_id=CHAT)
    (tmp_path / "state" / "acp-chat.json").unlink()
    (tmp_path / "sessions" / "acp-chat-state.json").unlink()
    main = start(tmp_path, FakeClient(session_result={**SESSION_RESULT, "sessionId": "sid-main"}))
    assert [x["reason"] for x in lines(tmp_path, "turn_ended")] == ["interrupted"]
    main.close()


def test_a_further_chat_leaves_the_turns_of_others_alone(tmp_path):
    in_a_turn(tmp_path)
    (tmp_path / "state" / "acp-chat.json").unlink()
    (tmp_path / "sessions" / "acp-chat-state.json").unlink()
    other = start(tmp_path, FakeClient(session_result={**SESSION_RESULT, "sessionId": "sid-x"}), chat_id=CHAT)
    assert lines(tmp_path, "turn_ended") == []
    other.close()


# ---- the other ends of a turn -------------------------------------------------------------


@pytest.mark.parametrize("turn,reason,code", [
    ({"chunks": ["a"], "stopReason": "cancelled"}, "cancelled", None),
    ({"raise": acp_client.ACPError("boom")}, "error", "rpc_error"),
    ({"chunks": []}, "completed", "empty_turn"),
    ({"chunks": ["ECONNREFUSED: Unable to connect. Is the computer able to access the url?"]},
     "error", "model_unreachable"),
])
def test_every_turn_ends_and_says_how(tmp_path, turn, reason, code):
    sess = start(tmp_path, FakeClient(session_result=SESSION_RESULT, turns=[turn]))
    run(sess)
    found = lines(tmp_path)
    end = found[-1] if found[-1]["type"] == "turn_ended" else [x for x in found if x["type"] == "turn_ended"][-1]
    assert (end["reason"], end.get("code")) == (reason, code)
    last = [x for x in found if x["type"] == "entry"][-1]
    if code:
        assert (last["kind"], last["data"]["code"], last["turn"]) == ("error", code, end["turn"])
        assert last["n"] < end["n"]
    assert not [x for x in found if x["type"] == "entry" and "ECONNREFUSED" in x["data"].get("text", "")]
    sess.close()


def test_a_refusal_of_the_provider_ends_the_turn_as_an_error(tmp_path):
    """omp says it in its own file. Neither the path nor the raw request is
    written anywhere."""
    said = "400 The model says no. (type=invalid_request_error)\nraw-http-request=/tmp/box/logs/17.json"
    own = {"role": "assistant", "content": [], "stopReason": "error", "errorMessage": said}
    sess = start(tmp_path, FakeClient(session_result=SESSION_RESULT, turns=[{"chunks": ["Half. ", said]}]))
    sess._omp_turn_line = lambda *_a, **_k: model_errors.OmpTurnEnd(own)
    run(sess)
    found = lines(tmp_path)
    end = [x for x in found if x["type"] == "turn_ended"][-1]
    assert (end["reason"], end["code"], end["detail"]) == ("error", "provider_error", "400 The model says no.")
    texts = [x["data"].get("text") for x in found if x["type"] == "entry" and x["kind"] == "message"]
    assert texts[-1] == "Half."
    assert "raw-http-request" not in json.dumps(found) and "/tmp/box" not in json.dumps(found)
    sess.close()


def test_a_new_conversation_closes_one_journal_and_opens_the_next(tmp_path):
    client = FakeClient(session_result=SESSION_RESULT, new_ids=["sid-1", "sid-2"],
                        turns=[{"chunks": ["a"], "gate": (gate := threading.Event())}])
    sess = start(tmp_path, client)
    sess.prompt("one", message_id="m-1")
    sess.new_session(mode="queue")
    sess.prompt("two", mode="queue", message_id="m-2")
    gate.set()
    assert sess.wait_idle(5)
    old, new = lines(tmp_path), lines(tmp_path, session="sid-2")
    assert (old[-1]["type"], old[-1]["next"]) == ("closed", "sid-2")
    assert [(x["id"], x["status"]) for x in old if x["type"] == "message"] == [
        ("m-1", "accepted"), ("m-2", "accepted"), ("m-2", "moved")]
    assert new[0]["previous"] == "sid-1"
    assert min(x["ts"] for x in new if "ts" in x) > max(x["ts"] for x in old if "ts" in x)
    assert [(x["id"], x["status"]) for x in new if x["type"] == "message"] == [("m-2", "accepted")]
    assert [x["message"] for x in new if x["type"] == "turn_started"] == ["m-2"]
    sess.close()


# ---- when it fails -------------------------------------------------------------------------


def test_a_disk_that_takes_no_line_costs_the_journal_not_the_chat(tmp_path, monkeypatch):
    sess = start(tmp_path)
    real = os.write

    def full(fd, data):
        if data.startswith(b'{"n":'):
            raise OSError(28, "No space left on device")
        return real(fd, data)

    monkeypatch.setattr(chat_journal.os, "write", full)
    run(sess, "one")
    assert user_texts(read_lines(sess.transcript_path)) == ["one"]
    mirror = json.loads(sess.state_file.read_text())["journal"]
    assert mirror["ok"] is False and "No space" in mirror["problem"]["detail"] and mirror["waiting"] > 0
    monkeypatch.setattr(chat_journal.os, "write", real)
    run(sess, "two")
    assert json.loads(sess.state_file.read_text())["journal"]["ok"] is True
    assert [x["data"]["text"] for x in lines(tmp_path, "entry") if x["data"].get("role") == "user"] == ["one", "two"]
    sess.close()


def test_the_last_words_after_a_stop_belong_to_the_turn_it_stopped(tmp_path):
    """The agent's last message comes over another pipe than the word that
    everything has ended; either can be first (measured: 1-2 ms apart)."""
    client = FakeClient(session_result=SESSION_RESULT)
    sess = start(tmp_path, client)

    def report(role, id_, **more):
        sess._journal_do("report", {"type": "message", "session": "sid-1", "run": "r1", "id": id_,
                                    "role": role, "text": "", **more})

    report("custom", "a1", custom="async-result", text="the helper is done")
    assert sess._journal.map.own is not None
    late = threading.Timer(0.1, report, ("assistant", "a2"), {"text": "half a sen", "stop": "aborted"})
    late.start()
    sess._journal_do("stop_begins")
    sess._finish_stop({"turn": 0, "outcome": "stopped", "via": "jobs", "at": "x"})
    late.join()
    assert [x["trigger"] for x in lines(tmp_path, "turn_started")] == ["harness"]
    order = [x["type"] for x in lines(tmp_path) if x["type"] in ("entry", "turn_ended", "stopped")]
    assert order == ["entry", "turn_ended", "stopped"]
    began = time.monotonic()
    sess._finish_stop({"turn": 0, "outcome": "stopped", "via": "jobs", "at": "x"})
    assert time.monotonic() - began < 0.1, "nothing of the agent's own is open: no wait"
    sess.close()


def shows_a_hole(found: list[dict]) -> bool:
    """What a reader may conclude: something is missing here."""
    ended = {x["turn"] for x in found if x["type"] == "turn_ended"}
    begun = {x["turn"] for x in found if x["type"] == "turn_started"}
    return any(x["type"] == "gap" for x in found) and begun == ended


def test_a_disk_that_fills_while_text_grows_is_said_after_a_crash(tmp_path, monkeypatch):
    from test_chat_journal import Disk

    disk = Disk(monkeypatch)
    client = FakeClient(session_result=SESSION_RESULT, turns=[
        {"chunks": ["fine"]}, {"chunks": ["lost"]}])
    sess = start(tmp_path, client)
    run(sess, "one", message_id="m-1")
    disk.full()
    with sess._journal._lock:
        sess._journal.map._open_dirty = True
        sess._journal.map.write_open()
    run(sess, "two", message_id="m-2")
    kill(sess)
    disk.free()
    start(tmp_path).close()
    assert "two" not in user_texts_of(tmp_path), "the turn is gone"
    assert shows_a_hole(lines(tmp_path))


def user_texts_of(tmp):
    return [x["data"]["text"] for x in lines(tmp, "entry") if x["data"].get("role") == "user"]


@pytest.mark.parametrize("ends", ["disk recovers", "crash", "clean end"])
def test_a_new_conversation_on_a_full_disk_leaves_no_open_turn(tmp_path, monkeypatch, ends):
    from test_chat_journal import Disk

    disk = Disk(monkeypatch)
    sess = start(tmp_path)
    old = sess.state()["sessionId"]
    begin = sess._journal.map.journal.write

    def fills_up(event, **kw):
        done = begin(event, **kw)
        if event["type"] == "turn_started":
            disk.full()
        return done

    monkeypatch.setattr(sess._journal.map.journal, "write", fills_up)
    run(sess, "one", message_id="m-1")
    sess._client._session_result = {**SESSION_RESULT, "sessionId": "sid-2"}
    sess._client.session_result = {**SESSION_RESULT, "sessionId": "sid-2"}
    monkeypatch.setattr(type(sess._client), "new_session", lambda self, cwd, **kw: "sid-2")
    assert sess.new_session()["ok"]
    assert sess.wait_idle(5) and sess.state()["sessionId"] == "sid-2" != old
    assert [x["type"] for x in lines(tmp_path)][-1] == "turn_started"
    if ends == "disk recovers":
        disk.free()
        assert wait_for(lambda: lines(tmp_path)[-1]["type"] == "closed", 5)
        found = lines(tmp_path)
        assert not any(x["type"] == "gap" for x in found), "all of it is there, late"
        assert {x["turn"] for x in found if x["type"] == "turn_ended"} \
            == {x["turn"] for x in found if x["type"] == "turn_started"}
        sess.close()
        return
    kill(sess) if ends == "crash" else sess.close()
    disk.free()
    monkeypatch.undo()
    start(tmp_path).close()
    assert shows_a_hole(lines(tmp_path))
    assert not list((tmp_path / "sessions" / ".mc" / "journal").glob("*.missing"))


@pytest.mark.parametrize("method", ["update", "turn_started", "turn_ended", "reply_done", "opened", "restore"])
def test_an_error_inside_the_journal_never_reaches_the_chat(tmp_path, monkeypatch, method):
    def broken(*a, **k):
        raise RuntimeError("bug")

    monkeypatch.setattr(acp_chat_journal.acp_journal_mapper.JournalMapper, method, broken)
    seen = []
    write = acp_chat.ChatSession._write_state

    def watch(self):
        write(self)
        seen.append(self.state()["journal"]["ok"])

    monkeypatch.setattr(acp_chat.ChatSession, "_write_state", watch)
    sess = start(tmp_path, FakeClient(session_result=SESSION_RESULT, turns=[{"chunks": ["fine"]}]))
    run(sess, "one")
    texts = [m for m in read_lines(sess.transcript_path) if m.get("message", {}).get("role") == "assistant"]
    assert texts[-1]["message"]["content"][0]["text"] == "fine"
    assert False in seen, "the state said so"
    sess.close()


def test_a_folder_that_cannot_be_made_costs_the_journal_not_the_chat(tmp_path):
    (tmp_path / "sessions" / ".mc").mkdir(parents=True)
    (tmp_path / "sessions" / ".mc" / "journal").write_text("a file")
    sess = start(tmp_path)
    run(sess, "one")
    assert user_texts(read_lines(sess.transcript_path)) == ["one"]
    assert sess.state()["journal"]["ok"] is False
    sess.close()


def test_without_the_extension_the_chat_goes_on_and_the_journal_says_so(tmp_path, monkeypatch):
    class NoReports(FakeClient):
        _report_hook = "/x/mc-chat-ext.mjs"  # loaded, but silent

    turns = [{"chunks": ["a"]}, {"chunks": ["b"]}]
    sess = start(tmp_path, NoReports(session_result=SESSION_RESULT, turns=turns))
    waited = []
    real_sleep = time.sleep

    def sleeps(seconds):
        # Only the wait for the extension's report counts: how long a turn
        # takes depends on the machine, that it waits does not.
        if sys._getframe(1).f_code.co_name == "wait_for_reports":
            waited.append(seconds)
        real_sleep(seconds)

    monkeypatch.setattr(time, "sleep", sleeps)
    run(sess, "one")
    assert waited, "the first turn waits for the report"
    waited.clear()
    run(sess, "two")
    assert waited == [], "waited for once, not every time"
    said = [x for x in lines(tmp_path, "state") if "native_ids" in x]
    assert [(x["native_ids"], x["native_ids_reason"]) for x in said] == [("missing", "no_report")]
    assert sess.state()["journal"]["nativeIds"] == "missing"
    sess.close()


# ---- real processes ----------------------------------------------------------------------------


def test_a_chat_that_does_not_open_says_why_and_until_when(tmp_path, monkeypatch):
    client = FakeClient(session_result=SESSION_RESULT)
    sess = start(tmp_path, client)
    said = lambda: [(x["type"], x.get("not_open", "-")) for x in lines(tmp_path) if x["type"] in ("opened", "turn_started") or "not_open" in x]  # noqa: E731
    monkeypatch.setattr(acp_chat, "OPEN_AGAIN_S", (0.5, 60))
    real_new, broken = sess._new_client, [True]

    def new(*a, **kw):
        if broken[0]:
            raise acp_client.ACPError("omp acp child exited (code 1)")
        client._proc = None
        return real_new(*a, **kw)

    monkeypatch.setattr(sess, "_new_client", new)
    client._proc = SimpleNamespace(poll=lambda: 1)
    try:
        for text in ("one", "two"):
            sess.prompt(text, origin="operator")
            assert sess.wait_idle(5)
        first, waits = [x[1] for x in said() if x[0] == "state"][-2:]
        assert (first["code"], first["next_try"]) == ("process_exit", None), "one has its card, and nothing waits"
        assert waits["since"] == first["since"] and waits["next_try"] >= waits["since"]
        broken[0] = False
        for _ in range(300):
            if user_texts(read_lines(sess.transcript_path)) == ["one", "two"] and not sess.state()["busy"]:
                break
            time.sleep(0.01)
        assert said()[-3:] == [("state", waits), ("opened", "-"), ("turn_started", "-")], "a session that opens takes it back"
        real_connect = sess._connect
        monkeypatch.setattr(sess, "_connect", lambda p: (real_connect(p), sess._write_state()))
        client._proc = SimpleNamespace(poll=lambda: 1)
        sess._shut_since = "2026-12-23T12:00:00Z"
        sess.prompt("three", origin="operator")
        assert sess.wait_idle(5)
        assert [x for x in said() if x[0] != "opened"][-2:] == [("state", None), ("turn_started", "-")], "said again in between"
    finally:
        sess.close()


@pytest.mark.parametrize("then", ["Stop", "Stop that takes back", "taken back by id", "queue_clear", "the clock finds nothing"])
def test_a_chat_that_nobody_tries_any_more_says_no_time(tmp_path, monkeypatch, then):
    client = FakeClient(session_result=SESSION_RESULT)
    sess = start(tmp_path, client)
    monkeypatch.setattr(acp_chat, "OPEN_AGAIN_S", (60,))

    def new(*_a, **_kw):
        raise acp_client.ACPError("omp acp child exited (code 1)")

    monkeypatch.setattr(sess, "_new_client", new)
    client._proc = SimpleNamespace(poll=lambda: 1)
    last = lambda: [x["not_open"] for x in lines(tmp_path) if "not_open" in x][-1]  # noqa: E731
    try:
        for text in ("one", "two"):
            sess.prompt(text, origin="operator", message_id=f"m-{text}")
            assert sess.wait_idle(5)
        assert last()["next_try"] is not None
        if then == "the clock finds nothing":
            sess._outage = False
            sess._open_again(sess._again)
        else:
            {"Stop": sess.cancel, "Stop that takes back": lambda: sess.cancel(take_back=True), "queue_clear": sess.queue_clear,
             "taken back by id": lambda: sess.message_op("withdraw", "m-two")}[then]()
        assert last()["next_try"] is None and last()["code"] == "process_exit" and sess._again is None
    finally:
        sess.close()


def real(tmp, store="store", refuse=(), hangs=None, journal=True, **kw):
    """`refuse`: which children (0, 1, …) cannot load a session. `hangs`:
    the method every child after the first never answers."""
    made = []

    def child():
        env = {"PATH": "/usr/bin:/bin", "FAKE_OMP_STORE": str(tmp / store),
               **({"FAKE_OMP_REFUSE": "1"} if len(made) in refuse else {}),
               **({"FAKE_OMP_HANGS_AT": hangs} if hangs and made else {})}
        made.append(acp_client.ACPClient(
            command=[sys.executable, str(HERE / "fake_omp_memory.py")], cwd=str(tmp / "work"), env=env))
        return made[-1]

    (tmp / "work").mkdir(exist_ok=True)
    (tmp / "state").mkdir(exist_ok=True)
    sess = acp_chat.ChatSession(
        client_factory=child,
        cwd=str(tmp / "work"), state_dir=tmp / "state", sessions_dir=tmp / "sessions", journal=journal, **kw)
    sess.children = made
    return sess


def test_two_daemons_one_session_the_second_is_refused_and_changes_nothing(tmp_path):
    first = real(tmp_path)
    first.start()
    run(first, "one", message_id="m-1")
    sid = first.state()["sessionId"]
    pointer = (tmp_path / "state" / "acp-chat.json").read_text()
    second = real(tmp_path)
    with pytest.raises(acp_chat.chat_session_lock.SessionHeld):
        second.start()
    assert (tmp_path / "state" / "acp-chat.json").read_text() == pointer, "no new conversation in its place"
    assert second._client is None or second._client._proc is None, "its process is gone"
    run(first, "two", message_id="m-2")
    assert json.loads((tmp_path / "store" / f"{sid}.json").read_text()) == ["one", "two"]
    first.close()
    third = real(tmp_path)
    third.start()
    run(third, "three", message_id="m-3")
    assert json.loads((tmp_path / "store" / f"{sid}.json").read_text()) == ["one", "two", "three"]
    third.close()


def test_a_lock_that_cannot_be_written_costs_neither_the_chat_nor_the_conversation(tmp_path, monkeypatch):
    first = real(tmp_path)
    first.start()
    run(first, "one", message_id="m-1")
    sid = first.state()["sessionId"]
    first.close()

    def full(*a, **k):
        raise OSError(28, "No space left on device")

    monkeypatch.setattr(acp_chat.chat_session_lock.os, "link", full)
    second = real(tmp_path)
    second.start()
    run(second, "two", message_id="m-2")
    assert second.state()["sessionId"] == sid, "no new conversation in its place"
    said = second.state()["journal"]
    assert said["ok"] is False and said["problem"]["code"] == "lock_not_written"
    second.close()


def test_a_child_that_died_makes_way_for_the_next_one(tmp_path):
    sess = real(tmp_path)
    sess.start()
    run(sess, "one")
    sess._client._proc.kill()
    sess._client._proc.wait()
    run(sess, "two")
    found = lines(tmp_path, session=sess.state()["sessionId"])
    assert [x["via"] for x in found if x["type"] == "opened"] == ["new_session", "restart"]
    assert [x["reason"] for x in found if x["type"] == "turn_ended"] == ["completed", "completed"]
    sess.close()


def moved_on(sess, to="p/new"):
    """The runtime serves another model now, which the open child does not know."""
    sess._config_options = [{"id": "model", "currentValue": "p/old", "options": [{"value": "p/old"}]}]
    sess._followed, sess._model_resolver = "p/old", lambda: to


def test_a_failed_model_change_goes_back_to_the_same_conversation(tmp_path):
    sess = real(tmp_path, refuse=(1,))
    sess.start()
    run(sess, "one", message_id="m-1")
    sid, old = sess.state()["sessionId"], sess.children[0]._proc.pid
    moved_on(sess)
    run(sess, "two", message_id="m-2")
    run(sess, "three", message_id="m-3")
    assert sess.state()["sessionId"] == sid and sess._client is sess.children[0]
    assert sess._client._proc.pid == old, "the same process, on the model it has"
    assert len(sess.children) == 2 and sess.children[1]._proc is None, "one try per model"
    assert json.loads((tmp_path / "store" / f"{sid}.json").read_text()) == ["one", "two", "three"]
    assert not [x for x in lines(tmp_path, "entry", sid) if x["kind"] == "error"]
    assert sess._session_lock.free(sid) is False
    sess.close()


def test_a_frozen_child_is_ended_when_another_process_took_the_session(tmp_path, monkeypatch):
    """Between giving the session back and taking it again somebody else got
    it: the old child may not go on, and may not stay frozen for ever."""
    sess = real(tmp_path, refuse=(1,))
    sess.start()
    run(sess, "one", message_id="m-1")
    child, sid = sess.children[0]._proc, sess.state()["sessionId"]
    moved_on(sess)
    take = sess._session_lock.take

    def taken(sid, pid, frozen=None):
        if pid == child.pid:
            raise acp_chat.chat_session_lock.SessionHeld("open in another container")
        return take(sid, pid, frozen=frozen)

    monkeypatch.setattr(sess._session_lock, "take", taken)
    sess.prompt("two", message_id="m-2")
    assert sess.wait_idle(15)
    assert wait_for(lambda: child.poll() is not None)
    monkeypatch.setattr(sess._session_lock, "take", take)
    run(sess, "three", message_id="m-3")
    assert json.loads((tmp_path / "store" / f"{sid}.json").read_text())[-1] == "three"
    sess.close()


def test_a_message_withdrawn_before_the_start_does_not_run_later(tmp_path):
    sess = real(tmp_path)
    sess.open_later()
    assert sess.prompt("one", message_id="m-1")["ok"] is True
    assert [j["text"] for j in sess.queue_clear()["dropped"]] == ["one"]
    before = sess.prompt("one", message_id="m-1")
    assert not list((tmp_path / "state").glob("*deliver*")), "not ours to write yet"
    assert sess.open_until_done(threading.Event())
    for again in (before, sess.prompt("one", message_id="m-1")):
        assert again["error"] == "message_withdrawn" and again["delivery"]["reason"] == "withdrawn"
    assert sess.wait_idle(5) and sess.state()["turn"] == 0
    sess.close()


def cards(sess):
    return [(x["customType"], x["data"].get("code")) for x in read_lines(sess.transcript_path)
            if x.get("customType") in ("chat_error", "chat_notice")]


@pytest.mark.parametrize("hangs", ["initialize", "session/load"])
def test_a_new_process_that_hangs_gives_way_after_a_short_limit_and_says_why(tmp_path, monkeypatch, hangs):
    monkeypatch.setattr(acp_chat, "MODEL_CHANGE_S", 1.0)
    sess = real(tmp_path, hangs=hangs)
    sess.start()
    run(sess, "one", message_id="m-1")
    sid, old = sess.state()["sessionId"], sess.children[0]._proc.pid
    moved_on(sess)
    began = time.monotonic()
    sess.prompt("two", message_id="m-2")
    assert sess.wait_idle(8) and time.monotonic() - began < 5
    run(sess, "three", message_id="m-3")
    assert sess._client._proc.pid == old and sess.state()["sessionId"] == sid
    assert json.loads((tmp_path / "store" / f"{sid}.json").read_text()) == ["one", "two", "three"]
    assert cards(sess) == [("chat_notice", "model_change_timeout")]
    notice, = [x for x in lines(tmp_path, "entry", sid) if x["kind"] == "notice"]
    assert "1 s" in notice["data"]["data"]["reason"] and notice["data"]["data"]["current"] == "p/new"
    assert wait_for(lambda: all(c._proc is None for c in sess.children[1:]))
    sess.close()


@pytest.mark.parametrize("hangs", ["initialize", "session/load"])
def test_stop_works_while_a_new_process_hangs(tmp_path, hangs):
    sess = real(tmp_path, hangs=hangs)
    sess.start()
    run(sess, "one", message_id="m-1")
    sid = sess.state()["sessionId"]
    moved_on(sess)
    sess.prompt("two", message_id="m-2")
    assert wait_for(lambda: len(sess.children) == 2 and sess.children[1]._proc is not None)
    time.sleep(0.5)
    began = time.monotonic()
    sess.cancel()
    assert sess.wait_idle(5) and time.monotonic() - began < 3
    assert json.loads((tmp_path / "store" / f"{sid}.json").read_text()) == ["one"], "stopped before it was sent"
    assert [x["reason"] for x in lines(tmp_path, "turn_ended", sid)] == ["completed", "cancelled"]
    assert cards(sess) == [], "the operator wanted it: nothing to explain"
    sess._model_resolver = lambda: "p/old"
    run(sess, "three", message_id="m-3")
    assert json.loads((tmp_path / "store" / f"{sid}.json").read_text()) == ["one", "three"]
    sess.close()


def early_files(tmp):
    return sorted((tmp / "state").glob("acp-chat-early.*"))


def test_messages_taken_before_the_start_are_reported_when_the_daemon_dies(tmp_path):
    first = real(tmp_path)
    first.start()
    run(first, "zero", message_id="m-0")
    first.close()
    dead = real(tmp_path)
    dead.open_later()
    assert dead.prompt("one", origin="operator", message_id="m-1")["ok"]
    assert dead.prompt("two")["ok"]
    kept, = early_files(tmp_path)
    assert kept.stat().st_mode & 0o077 == 0, "it holds what the operator wrote"
    sess = real(tmp_path)  # `dead` is gone without a word
    sess.open_later()
    assert sess.open_until_done(threading.Event())
    card, = [x for x in read_lines(sess.transcript_path) if x.get("customType") == "chat_error"]
    assert card["data"]["code"] == "queue_lost" and "- one\n- two" in json.dumps(card, ensure_ascii=False).replace("\\n", "\n")
    assert not early_files(tmp_path)
    row = sess._deliveries.get("m-1")
    assert row["state"] == "lost", "whoever asks again gets a new attempt"
    answer = sess.prompt("one", message_id="m-1")
    assert answer["ok"] and "duplicate" not in answer and answer["delivery"]["attempt"] == 2
    assert sess.wait_idle(5)
    sess.close()
    again = start(tmp_path)
    assert len([1 for c in cards(again) if c[1] == "queue_lost"]) == 1, "said once"
    again.close()


def test_early_messages_that_ran_are_not_reported(tmp_path):
    sess = real(tmp_path)
    sess.open_later()
    assert sess.prompt("one", message_id="m-1")["ok"] and early_files(tmp_path)
    assert sess.open_until_done(threading.Event()) and sess.wait_idle(5)
    assert not early_files(tmp_path)
    sess.close()


def test_what_the_next_daemon_reported_as_lost_does_not_run_as_well(tmp_path):
    """Two were waiting; the one that got the session said the other's
    messages were not sent. When the other gets its turn, that stays true."""
    waiting = real(tmp_path)
    waiting.open_later()
    assert waiting.prompt("one", message_id="m-1")["ok"]
    first = real(tmp_path)
    first.open_later()
    assert first.open_until_done(threading.Event())
    first.close()
    assert waiting.open_until_done(threading.Event()) and waiting.wait_idle(5)
    assert waiting.state()["turn"] == 0
    waiting.close()


def test_early_ids_are_checked_at_once(tmp_path):
    first = real(tmp_path)
    first.start()
    run(first, "done", message_id="m-0")
    first.close()
    before = (tmp_path / "state" / "acp-chat-deliveries.json").read_bytes()
    sess = real(tmp_path)
    sess.open_later()
    assert sess.prompt("one", message_id="m-1")["ok"]
    assert sess.prompt("other", message_id="m-1") == {"ok": False, "error": "message_id_conflict"}
    assert sess.prompt("other", message_id="m-0") == {"ok": False, "error": "message_id_conflict"}
    again = sess.prompt("one", message_id="m-1")
    assert again["duplicate"] is True and again["delivery"]["state"] == "starting"
    known = sess.prompt("done", message_id="m-0")
    assert known["duplicate"] is True and known["delivery"]["reason"] == "answered"
    assert (tmp_path / "state" / "acp-chat-deliveries.json").read_bytes() == before, "not ours to write yet"
    assert sess.open_until_done(threading.Event()) and sess.wait_idle(5)
    assert sess.state()["turn"] == 1
    sess.close()


def test_a_further_chat_keeps_what_comes_while_it_opens(tmp_path, monkeypatch):
    from test_acp_chat_many_chats import A, FakeMc, Harness, SlowClient, _cards

    init = acp_chat.ChatSession.__init__
    monkeypatch.setattr(acp_chat.ChatSession, "__init__",
                        lambda self, *a, **kw: init(self, *a, **{**kw, "journal": True}))
    monkeypatch.setattr(SlowClient, "delay", 0.5)
    h = Harness(tmp_path, FakeMc(), ids=["sid-a"], client_class=SlowClient)

    def send(text, message_id):
        return h.send({"op": "prompt", "text": text, "messageId": message_id, "chatId": A})

    try:
        assert send("first", "m-1")["opening"] is True
        state = h.pool._opening[A].chat._state_dir
        left = acp_chat.acp_chat_delivery.EarlyMessages(state)  # of a daemon that is gone
        left.add("m-0", "never ran")
        assert send("second", "m-2")["opening"] is True
        assert send("other", "m-2") == {"ok": False, "error": "message_id_conflict", "chatId": A}
        assert send("first", "m-1")["duplicate"] is True
        assert len(list(state.glob("acp-chat-early.*"))) == 2
        chat = h.chat(A)
        assert chat.wait_idle(5)
        assert [c[2] for c in h.clients[0].calls if c[0] == "prompt"] == ["first", "second"]
        assert not list(state.glob("acp-chat-early.*"))
        card, = _cards(chat.transcript_path, "queue_lost")
        assert "never ran" in json.dumps(card) and "first" not in json.dumps(card)
    finally:
        h.close()


def test_a_message_that_cannot_be_kept_is_not_taken(tmp_path, monkeypatch):
    sess = real(tmp_path)
    sess.open_later()

    def full(fd, data):
        raise OSError(28, "No space left on device")

    monkeypatch.setattr(acp_chat.acp_chat_delivery, "_write_all", full)
    assert sess.prompt("one", message_id="m-1")["error"] == "not_recorded"
    monkeypatch.undo()
    assert sess.open_until_done(threading.Event())
    assert sess.state()["turn"] == 0
    sess.close()


def test_a_model_change_that_works_leaves_one_process(tmp_path):
    sess = real(tmp_path)
    sess.start()
    run(sess, "one", message_id="m-1")
    sid, old = sess.state()["sessionId"], sess.children[0]._proc.pid
    moved_on(sess)
    seen = []
    load = acp_client.ACPClient.load_session

    def watch(self, *args, **kw):
        seen.append(acp_chat.chat_session_lock.is_frozen(old))
        return load(self, *args, **kw)

    sess.children[0].__class__.load_session = watch
    try:
        run(sess, "two", message_id="m-2")
    finally:
        acp_client.ACPClient.load_session = load
    assert seen == [True], "the old one could do nothing while the new one opened the session"
    assert acp_chat.chat_session_lock.start_of(old) is None and sess._client is sess.children[1]
    assert json.loads((tmp_path / "store" / f"{sid}.json").read_text()) == ["one", "two"]
    assert [x["via"] for x in lines(tmp_path, "opened", sid)] == ["new_session", "model_change"]
    sess.close()


def test_a_message_waits_while_the_agent_works_by_itself(tmp_path, monkeypatch):
    monkeypatch.setattr(acp_chat, "_RETRY_BUSY_S", 0.05)
    sess = real(tmp_path)
    sess.start()
    busy = tmp_path / "store" / "works-by-itself"
    busy.touch()
    sess.prompt("one", message_id="m-1")
    assert not sess.wait_idle(0.5) and sess.state()["busy"] is True
    busy.unlink()
    assert sess.wait_idle(5)
    sid = sess.state()["sessionId"]
    assert [x["reason"] for x in lines(tmp_path, "turn_ended", sid)] == ["completed"]
    assert not [x for x in lines(tmp_path, "entry", sid) if x["kind"] == "error"]
    assert json.loads((tmp_path / "store" / f"{sid}.json").read_text()) == ["one"]
    busy.touch()
    sess.prompt("two", message_id="m-2")
    assert not sess.wait_idle(0.3)
    sess.cancel()
    assert sess.wait_idle(5)
    assert [x["reason"] for x in lines(tmp_path, "turn_ended", sid)] == ["completed", "cancelled"]
    sess.close()


def daemon(tmp, monkeypatch, sess):
    """`main` with this session, in a thread."""
    import socket as sockets  # noqa: F401
    import tempfile

    path = os.path.join(tempfile.mkdtemp(dir="/tmp"), "s")
    monkeypatch.setattr(acp_chat, "build_session", lambda: sess)
    ended = []

    def go():
        try:
            ended.append(acp_chat.main(["--serve", "--socket", path]))
        except BaseException as exc:  # noqa: BLE001
            ended.append(exc)

    threading.Thread(target=go, daemon=True).start()
    assert wait_for(lambda: os.path.exists(path) or ended)
    return path, ended


def test_the_daemon_stays_up_and_says_it_when_the_session_is_in_use(tmp_path, monkeypatch):
    monkeypatch.setattr(acp_chat, "RETRY_HELD_S", 0.2)
    first = real(tmp_path)
    first.start()
    run(first, "one", message_id="m-1")
    sid, copy = first.state()["sessionId"], first.transcript_path
    second = real(tmp_path)
    path, ended = daemon(tmp_path, monkeypatch, second)

    def codes():
        return [x["data"]["code"] for x in read_lines(copy) if x.get("customType") == "chat_error"]

    assert wait_for(lambda: codes() == ["session_held"])
    mirror = first.state_file.read_text()
    time.sleep(0.7)
    assert codes() == ["session_held"], "one card, not one per try"
    second._write_state()
    assert first.state_file.read_text() == mirror, "nothing they share is written"
    said = acp_chat.request(path, {"op": "state"})
    assert said["opening"] is True and said["held"] is True and not ended
    assert acp_chat.request(path, {"op": "prompt", "text": "x"}) == {"ok": False, "error": "session_held"}
    run(first, "two", message_id="m-2")
    first.close()
    assert wait_for(lambda: "opening" not in acp_chat.request(path, {"op": "state"}))
    assert acp_chat.request(path, {"op": "prompt", "text": "three"})["ok"] is True
    assert second.wait_idle(5)
    assert json.loads((tmp_path / "store" / f"{sid}.json").read_text()) == ["one", "two", "three"]
    second.close()


def _server(path, monkeypatch=None, listens=None):
    """A daemon's socket, with a session that only answers `state`."""
    if monkeypatch is not None:
        monkeypatch.setattr(acp_chat._UnixServer, "server_activate", listens)
    return acp_chat.ChatSocketServer(SimpleNamespace(state=lambda: {"who": path}), path)


@pytest.mark.parametrize("before", ["nothing", "the file of a killed daemon"])
def test_whoever_sees_the_socket_is_heard(monkeypatch, before):
    """`bind` makes the file, and only `listen` takes connections."""
    path = os.path.join(tempfile.mkdtemp(dir="/tmp"), "s")
    if before != "nothing":
        dead = socket.socket(socket.AF_UNIX)
        dead.bind(path)
        dead.close()
    seen, listen = [], acp_chat._UnixServer.server_activate

    def slowly(self):
        try:
            acp_chat.request(path, {"op": "state"}, timeout=0.2)
        except OSError as exc:
            seen.append(type(exc).__name__)
        listen(self)

    server = _server(path, monkeypatch, slowly)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    assert seen == ["FileNotFoundError" if before == "nothing" else "ConnectionRefusedError"], "nobody is told it is there"
    assert acp_chat.request(path, {"op": "state"})["who"] == path
    assert os.stat(path).st_mode & 0o777 == 0o600 and os.listdir(os.path.dirname(path)) == ["s"]
    server.shutdown()
    assert os.listdir(os.path.dirname(path)) == []


def test_a_daemon_that_goes_leaves_the_socket_of_the_next_one_alone():
    path = os.path.join(tempfile.mkdtemp(dir="/tmp"), "s")
    old = _server(path)
    new = _server(path)
    for one in (old, new):
        threading.Thread(target=one.serve_forever, daemon=True).start()
    old.shutdown()
    assert acp_chat.request(path, {"op": "state"})["ok"], "the last one may take a while to go"
    new.shutdown()
    assert not os.path.exists(path)


def test_the_socket_is_there_before_the_session_and_keeps_what_comes(tmp_path, monkeypatch):
    sess = real(tmp_path)
    gate, begin = threading.Event(), sess.start

    def slow():
        assert gate.wait(10)
        begin()

    sess.start = slow
    path, ended = daemon(tmp_path, monkeypatch, sess)
    for n, word in (("one", "starting"), ("two", "queued")):
        answer = acp_chat.request(path, {"op": "prompt", "text": n, "messageId": f"m-{n}"})
        assert answer == {"ok": True, "opening": True, "queued": True, "messageId": f"m-{n}",
                          "delivery": {"state": word, "attempt": 1}}
    assert acp_chat.request(path, {"op": "state"})["opening"] is True
    gate.set()
    assert wait_for(lambda: acp_chat.request(path, {"op": "state"})["turn"] == 2)
    assert sess.wait_idle(5)
    sid = sess.state()["sessionId"]
    assert json.loads((tmp_path / "store" / f"{sid}.json").read_text()) == ["one", "two"]
    assert [x["message"] for x in lines(tmp_path, "turn_started", sid)] == ["m-one", "m-two"]
    sess.close()


def test_a_start_that_fails_for_good_still_ends_the_daemon(tmp_path, monkeypatch):
    sess = real(tmp_path)

    def broken():
        raise RuntimeError("no harness")

    sess.start = broken
    _, ended = daemon(tmp_path, monkeypatch, sess)
    assert wait_for(lambda: ended)
    assert isinstance(ended[0], RuntimeError)


def test_after_the_time_limit_the_agent_is_stopped(tmp_path):
    class Slow(FakeClient):
        def prompt(self, session_id, text, timeout=600.0):
            self.calls.append(("prompt", session_id, text))
            self.fire(said("before "))
            raise acp_client.ACPTimeout("no response for session/prompt within 1s")

        def cancel(self, session_id=None):
            super().cancel(session_id)
            threading.Timer(0.1, lambda: self.fire(said("after"))).start()

    def said(text):
        return {"update": {"sessionUpdate": "agent_message_chunk", "messageId": "w1",
                           "content": {"type": "text", "text": text}}}

    client = Slow(session_result=SESSION_RESULT)
    sess = start(tmp_path, client)
    run(sess)
    assert [c[0] for c in client.calls].count("cancel") == 1
    texts = [x["data"]["text"] for x in lines(tmp_path, "entry") if x["data"].get("role") == "assistant"]
    assert texts == ["before after"], "its last words belong to the turn"
    assert [x["reason"] for x in lines(tmp_path, "turn_ended")] == ["error"]
    sess.close()


def test_the_raw_recording_is_off_and_one_file_switches_it_on(tmp_path):
    from replay_bench import recording

    sess = real(tmp_path)
    sess.start()
    run(sess, "one")
    sess.close()
    wire = tmp_path / "sessions" / ".mc" / "wire"
    assert not wire.exists()
    (tmp_path / "state" / acp_chat_journal.RECORD_FLAG).touch()
    sess = real(tmp_path, journal=False)  # it belongs to the journal's switch
    sess.start()
    run(sess, "one")
    sess.close()
    assert not wire.exists()
    sess = real(tmp_path)
    sess.start()
    run(sess, "two")
    sess.close()
    made, = wire.iterdir()
    assert made.stat().st_mode & 0o077 == 0, "readable by its owner only"
    assert [(o.kind, o.payload.get("text")) for o in recording.load_recording(made).ops if o.kind == "user"] \
        == [("user", "two")]


def test_the_raw_recordings_together_have_a_limit(tmp_path, monkeypatch):
    monkeypatch.setattr(acp_chat_journal, "MAX_RECORD_BYTES", 100)
    monkeypatch.setattr(acp_chat_journal, "MAX_RECORDS_BYTES", 300)
    (tmp_path / "state").mkdir()
    (tmp_path / "state" / acp_chat_journal.RECORD_FLAG).touch()
    wire = tmp_path / "sessions" / ".mc" / "wire"
    wire.mkdir(parents=True)
    for n in range(5):
        (wire / f"2026010{n}T000000-x.ndjson").write_bytes(b"x" * 90)
    tap = acp_chat_journal.wire_tap(tmp_path / "state", tmp_path / "sessions")
    for _ in range(20):
        tap("in", {"text": "\u00e9" * 30})
    names = sorted(p.name[:8] for p in wire.iterdir())
    assert names[:2] == ["20260103", "20260104"] and len(names) == 3, "the oldest went"
    assert all(p.stat().st_size <= 100 for p in wire.iterdir()), "bytes, not characters"


@pytest.mark.skipif(shutil.which("node") is None, reason="node not installed")
def test_the_extension():
    r = subprocess.run(["node", str(HERE / "test_mc_chat_ext.mjs")], capture_output=True, text=True, timeout=60)
    assert r.returncode == 0 and "ALL PASS" in r.stdout, r.stdout + r.stderr


def test_reports_reach_the_client_and_a_leftover_child_does_not_hold_it(tmp_path):
    """The pipe's other end is inherited by whatever the agent starts."""
    code = ("import os,sys,subprocess,json\n"
            "fd=int(os.environ['MC_CHAT_REPORT_FD'])\n"
            "subprocess.Popen(['sleep','20'],pass_fds=(fd,))\n"
            "os.write(fd,b'{\"type\":\"message\",\"id\":\"a1\"}\\nnot json\\n{\"id\":\"a2\"}\\n')\n"
            "sys.stdin.read()\n")
    got, client = [], acp_client.ACPClient(command=[sys.executable, "-c", code], cwd=str(tmp_path),
                                           report_hook="ignored.mjs")
    client.on_report(got.append)
    client._ensure_process()
    assert wait_for(lambda: len(got) == 2)
    assert [r["id"] for r in got] == ["a1", "a2"]
    client.close()
    assert wait_for(lambda: not [t for t in threading.enumerate() if t.name == "acp-reports"])


if __name__ == "__main__":
    sys.exit(pytest.main([__file__, "-q"]))
