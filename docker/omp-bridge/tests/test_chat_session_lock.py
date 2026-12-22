#!/usr/bin/env python3
"""One native session, one harness process — with real processes."""
from __future__ import annotations

import json
import os
import signal
import subprocess
import sys
import threading
import time
from pathlib import Path

import pytest

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent))

import chat_session_lock as csl  # noqa: E402
from chat_session_lock import SessionHeld, SessionLock  # noqa: E402


@pytest.fixture
def child():
    made = []

    def start(code="import time; time.sleep(60)"):
        made.append(subprocess.Popen([sys.executable, "-c", code]))
        return made[-1]

    yield start
    for proc in made:
        proc.kill()
        proc.wait()


@pytest.fixture(autouse=True)
def _short(monkeypatch):
    monkeypatch.setattr(csl, "LEAVE_S", 0.4)


def lock_file(tmp, session="s1"):
    return max((tmp / ".mc" / "locks").glob(f"{session}.*.json"), key=lambda p: int(p.name.split(".")[-2]))


def holder(tmp, session="s1"):
    return json.loads(lock_file(tmp, session).read_text())


def orphan(tmp, proc):
    """The lock of a process whose daemon is gone."""
    data = holder(tmp)
    data["daemon"] = {"pid": 999_999, "start": "long ago"}
    lock_file(tmp).write_text(json.dumps(data))
    assert data["pid"] == proc.pid


def test_a_second_process_is_refused_while_the_first_lives(tmp_path, child):
    first, second = child(), child()
    SessionLock(tmp_path).take("s1", first.pid)
    with pytest.raises(SessionHeld, match=str(first.pid)):
        SessionLock(tmp_path).take("s1", second.pid)
    assert holder(tmp_path)["pid"] == first.pid and first.poll() is None
    SessionLock(tmp_path).take("s2", second.pid)  # another session is free


def test_a_dead_holder_makes_way_and_the_same_process_may_ask_again(tmp_path, child):
    first, second, lock = child(), child(), SessionLock(tmp_path)
    lock.take("s1", first.pid)
    lock.take("s1", first.pid)
    first.kill()  # not even collected yet: it does nothing any more
    deadline = time.time() + 5
    while csl.start_of(first.pid) is not None and time.time() < deadline:
        time.sleep(0.01)
    lock.take("s1", second.pid)
    assert holder(tmp_path)["pid"] == second.pid


def test_a_number_given_out_again_is_not_the_old_process(tmp_path, child):
    first, second, lock = child(), child(), SessionLock(tmp_path)
    lock.take("s1", first.pid)
    lock_file(tmp_path).write_text(json.dumps({**holder(tmp_path), "start": "another time"}))
    lock.take("s1", second.pid)
    assert holder(tmp_path)["pid"] == second.pid


def test_an_orphan_is_waited_for_then_ended_before_the_next_one_opens(tmp_path, child):
    stubborn = child("import signal,time; signal.signal(signal.SIGTERM, signal.SIG_IGN); "
                     "print('up', flush=True); time.sleep(60)")
    SessionLock(tmp_path).take("s1", stubborn.pid)
    orphan(tmp_path, stubborn)
    time.sleep(0.3)
    second = child()
    collector = threading.Thread(target=stubborn.wait)
    collector.start()
    SessionLock(tmp_path).take("s1", second.pid)
    assert csl.start_of(stubborn.pid) is None, "proven gone, not assumed"
    collector.join(5)


def test_a_free_session_and_giving_back(tmp_path, child):
    lock, proc = SessionLock(tmp_path), child()
    assert lock.free("s1") is True
    lock.take("s1", proc.pid)
    assert lock.free("s1") is False
    lock.give_back("s1")
    assert lock.free("s1") is True and holder(tmp_path) == {"free": True}
    lock.take("s1", child().pid)


def test_giving_back_never_removes_a_strangers_lock(tmp_path, child):
    mine, other = SessionLock(tmp_path), SessionLock(tmp_path)
    first, second = child(), child()
    mine.take("s1", first.pid)
    first.kill()
    first.wait()
    other.take("s1", second.pid)
    mine.give_back("s1")
    assert holder(tmp_path)["pid"] == second.pid


@pytest.mark.parametrize("_round", range(5))
def test_only_one_of_many_gets_a_session_a_dead_one_left(tmp_path, child, _round):
    dead = child()
    SessionLock(tmp_path).take("s1", dead.pid)
    dead.kill()
    dead.wait()
    procs, got = [child() for _ in range(6)], []

    def take(proc):
        try:
            SessionLock(tmp_path).take("s1", proc.pid)
            got.append(proc.pid)
        except SessionHeld:
            pass

    threads = [threading.Thread(target=take, args=(p,)) for p in procs]
    [t.start() for t in threads]
    [t.join() for t in threads]
    assert len(got) == 1 and holder(tmp_path)["pid"] == got[0]


@pytest.mark.parametrize("ahead", [False, True])
def test_another_container_holds_it_as_long_as_it_touches_the_file(tmp_path, child, monkeypatch, ahead):
    monkeypatch.setattr(csl, "BEAT_S", 0.1)
    monkeypatch.setattr(csl, "STALE_S", 0.6)
    there = SessionLock(tmp_path)
    monkeypatch.setattr(csl, "_here", lambda: "container-a pid:[1]")
    there.take("s1", child().pid)
    monkeypatch.setattr(csl, "_here", lambda: "container-b pid:[2]")
    here, proc = SessionLock(tmp_path), child()
    with pytest.raises(SessionHeld, match="another container"):
        here.take("s1", proc.pid)
    there._closed.set()  # the container is gone, nothing was cleaned up
    if ahead:  # its clock was: the file is from tomorrow
        os.utime(lock_file(tmp_path), (time.time() + 86_400,) * 2)
    here.take("s1", proc.pid)
    assert holder(tmp_path)["host"].startswith("container-b")


def test_a_frozen_child_is_ended_by_the_next_daemon(tmp_path, child):
    """The daemon died while a new process tried the session."""
    old, new, lock = child(), child(), SessionLock(tmp_path)
    deadline = time.time() + 5
    while not csl.is_frozen(old.pid) and time.time() < deadline:
        # Again and again: macOS loses a stop that hits a process while it
        # still starts (measured, 6 of 200 under load).
        os.kill(old.pid, signal.SIGSTOP)
        time.sleep(0.01)
    assert csl.is_frozen(old.pid) and not csl.is_frozen(new.pid)
    lock.take("s1", new.pid, frozen=old.pid)
    new.kill()
    new.wait()
    data = holder(tmp_path)
    data["daemon"] = {"pid": 999_999, "start": "long ago"}
    lock_file(tmp_path).write_text(json.dumps(data))
    SessionLock(tmp_path).take("s1", child().pid)
    assert old.wait(5) == -signal.SIGKILL


def test_no_files_are_left_behind(tmp_path, child):
    lock = SessionLock(tmp_path)
    lock.take("s1", child().pid)
    with pytest.raises(SessionHeld):
        lock.take("s1", child().pid)
    assert sorted(os.listdir(tmp_path / ".mc" / "locks")) == ["s1.1.json"]
