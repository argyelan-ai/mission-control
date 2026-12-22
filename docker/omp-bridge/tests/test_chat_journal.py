#!/usr/bin/env python3
"""The journal file (docs/specs/chat-journal.md): n without a hole, a line
completely or not at all, and a failing disk that costs lines, never the chat."""
from __future__ import annotations

import json
import os
import sys
import threading
from pathlib import Path

import pytest

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent))

import chat_journal  # noqa: E402
from chat_journal import ChatJournal, read_lines  # noqa: E402


@pytest.fixture
def folder(tmp_path):
    return chat_journal.journal_dir(tmp_path)


def fill(journal, count, text="x"):
    for i in range(count):
        journal.write({"type": "notice", "i": i, "text": text})


def ns(path):
    return [line["n"] for line in read_lines(path)]


def test_n_goes_on_without_a_hole_across_restarts(folder):
    for _ in range(3):
        fill(ChatJournal(folder, "s1"), 4, "olé — 你好")
    assert ns(folder / "s1.jsonl") == list(range(1, 13))
    fill(ChatJournal(folder, "s2"), 1)
    assert ns(folder / "s2.jsonl") == [1], "every session counts for itself"


def test_lines_of_many_threads_stay_whole(folder):
    journal = ChatJournal(folder, "s1")
    threads = [threading.Thread(target=fill, args=(journal, 50, "y" * 5000)) for _ in range(4)]
    [t.start() for t in threads]
    [t.join() for t in threads]
    assert ns(journal.path) == list(range(1, 201))


@pytest.mark.parametrize("cut", [1, 7, 30])
def test_a_line_a_crash_cut_off_is_gone_and_its_number_is_used_again(folder, cut):
    fill(ChatJournal(folder, "s1"), 3, "é")
    path = folder / "s1.jsonl"
    path.write_bytes(path.read_bytes()[:-cut])
    assert ns(path) == [1, 2], "a reader does not take the rest for a line"
    fill(ChatJournal(folder, "s1"), 1, "after")
    lines = list(read_lines(path))
    assert [(x["n"], x["text"]) for x in lines] == [(1, "é"), (2, "é"), (3, "after")]


def test_a_short_write_leaves_nothing_behind(folder, monkeypatch):
    journal = ChatJournal(folder, "s1")
    fill(journal, 1)
    before, real = journal.path.read_bytes(), os.write
    monkeypatch.setattr(chat_journal.os, "write", lambda fd, data: real(fd, data[:9]))
    assert journal.write({"type": "notice", "text": "two"}) is False
    assert journal.path.read_bytes() == before
    status = journal.status()
    assert status["ok"] is False and status["waiting"] == 1 and "9 of" in status["problem"]["detail"]
    monkeypatch.setattr(chat_journal.os, "write", real)
    assert journal.retry() is True
    assert journal.status() == {"ok": True, "session": "s1", "n": 2}
    assert [x.get("text") for x in read_lines(journal.path)] == ["x", "two"]


def test_what_had_to_be_dropped_is_named_and_the_order_stays(folder, monkeypatch):
    monkeypatch.setattr(chat_journal, "MAX_WAITING", 3)
    journal, real = ChatJournal(folder, "s1"), os.write
    fill(journal, 1)

    def full(fd, data):
        raise OSError(28, "No space left on device")

    monkeypatch.setattr(chat_journal.os, "write", full)
    fill(journal, 5)
    assert journal.status()["lost"] == 2
    monkeypatch.setattr(chat_journal.os, "write", real)
    journal.write({"type": "notice", "i": 99})
    lines = list(read_lines(journal.path))
    assert [x["n"] for x in lines] == list(range(1, len(lines) + 1))
    gap = next(x for x in lines if x["type"] == "gap")
    assert gap["reason"] == "not_written" and gap["lost"] == 3
    assert [x["i"] for x in lines if "i" in x] == [0, 3, 4, 99], "3 waited at most, the newest"


@pytest.mark.parametrize("harm", ["removed", "shortened", "longer"])
def test_a_file_somebody_else_changed_is_said_and_no_number_comes_twice(folder, harm):
    journal = ChatJournal(folder, "s1")
    fill(journal, 4)
    if harm == "removed":
        journal.path.unlink()
    elif harm == "shortened":
        journal.path.write_bytes(b"".join(journal.path.read_bytes().splitlines(True)[:2]))
    else:
        with open(journal.path, "a") as fh:
            fh.write("not json\n")
    journal.write({"type": "notice", "text": "on"})
    raw = [json.loads(x) for x in journal.path.read_text().splitlines() if x != "not json"]
    assert [x["n"] for x in raw][-2:] == [5, 6]
    assert raw[-2]["type"] == "gap" and raw[-2]["reason"] == "changed_outside"
    assert raw[-1]["text"] == "on"


def test_a_line_removed_in_the_middle_shows_as_a_hole_after_a_restart(folder):
    fill(ChatJournal(folder, "s1"), 5)
    path = folder / "s1.jsonl"
    lines = path.read_bytes().splitlines(True)
    path.write_bytes(b"".join(lines[:2] + lines[3:]))
    fill(ChatJournal(folder, "s1"), 1)
    assert ns(path) == [1, 2, 4, 5, 6]


def test_time_never_stands_still_or_goes_back(folder):
    now = [1_000_000]
    journal = ChatJournal(folder, "s1", clock=lambda: now[0])
    first = [journal.tick() for _ in range(3)]
    now[0] -= 5000  # the clock is set back
    assert sorted({*first, journal.tick()}) == [*first, first[-1] + 1]
    journal.write({"type": "entry", "key": "k", "ts": chat_journal.iso(journal.tick())})
    again = ChatJournal(folder, "s1", clock=lambda: now[0])
    again.load()
    assert again.tick() > journal._last_ms


def test_a_line_that_is_too_long_loses_its_largest_text_and_says_so(folder, monkeypatch):
    monkeypatch.setattr(chat_journal, "MAX_LINE_BYTES", 20_000)
    journal = ChatJournal(folder, "s1")
    assert journal.write({"type": "entry", "data": {"small": "keep", "diffs": [{"new": "é" * 40_000}]}})
    line = next(read_lines(journal.path))
    assert line["cut"] == ["data.diffs.0.new"] and line["data"]["small"] == "keep"
    assert len(journal.path.read_bytes()) <= 20_000


def test_one_bad_event_does_not_hold_up_the_others(folder):
    """1.2 MB in 2000 small texts; a value no JSON has; and a dict without end."""
    journal = ChatJournal(folder, "s1")
    assert journal.write({"type": "entry", "key": "a", "data": {"name": "w", "input": {"rows": ["x" * 600] * 2000}}})
    assert journal.write({"type": "entry", "key": "b", "ts": "T", "data": {"name": "w", "input": {1, 2}}})
    assert journal.write({"type": "entry", "key": "c", "data": {"name": "w", "input": {f"k{i}": "x" * 200 for i in range(9000)}}})
    assert journal.write({"type": "entry", "key": "d", "data": {"name": "w"}})
    a, b, c, d = read_lines(journal.path)
    assert a["cut"] == ["data.input.rows"] and a["data"]["input"]["rows"][0] == "x" * 600
    assert (b["key"], b["ts"], b["data"]) == ("b", "T", {"name": "w"}) and "TypeError" in b["replaced"]
    assert (c["key"], c["data"]) == ("c", {"name": "w"}) and c["replaced"]
    assert "replaced" not in d and journal.status()["ok"] is True
    assert all(len(x) <= chat_journal.MAX_LINE_BYTES for x in journal.path.read_bytes().splitlines(True))


@pytest.mark.parametrize("umask", [0o077, 0o022])
def test_another_user_can_read_both_files_and_change_none(folder, umask):
    before = os.umask(umask)
    try:
        journal = ChatJournal(folder, "s1")
        fill(journal, 1)
        journal.write_open({"x": 1})
        assert [oct(p.stat().st_mode & 0o777) for p in (journal.path, journal.open_path)] == ["0o644"] * 2
    finally:
        os.umask(before)


def test_text_no_utf8_can_hold_does_not_stop_the_journal(folder):
    journal = ChatJournal(folder, "s1")
    assert journal.write({"type": "entry", "text": "a\ud800b\n c"})
    assert ns(journal.path) == [1]


def test_nothing_is_written_through_a_link_or_into_a_pipe(folder, tmp_path):
    (tmp_path / "elsewhere").write_text("")
    (folder / "s1.jsonl").symlink_to(tmp_path / "elsewhere")
    os.mkfifo(folder / "s2.jsonl")
    for session in ("s1", "s2"):
        journal = ChatJournal(folder, session)
        assert journal.write({"type": "notice"}) is False
        assert journal.status()["ok"] is False
    assert (tmp_path / "elsewhere").read_text() == ""
    for bad in ("", "../x", ".hidden", "a/b"):
        with pytest.raises(ValueError):
            ChatJournal(folder, bad)


def test_no_line_after_close(folder):
    journal = ChatJournal(folder, "s1")
    fill(journal, 1)
    journal.close()
    assert journal.write({"type": "notice"}) is False
    journal.write_open({"x": 1})
    assert ns(journal.path) == [1] and not journal.open_path.exists()


@pytest.mark.parametrize("value,on", [("1", True), ("on", True), ("", False), ("0", False),
                                      ("off", False), ("shadow", False), (None, False)])
def test_the_switch_is_off_unless_it_says_on(value, on):
    assert chat_journal.enabled({} if value is None else {chat_journal.SWITCH_ENV: value}) is on


def test_lines_that_died_with_the_daemon_leave_a_gap_at_the_next_start(folder, monkeypatch):
    journal, real = ChatJournal(folder, "s1"), os.write
    fill(journal, 2)

    def full(fd, data):
        raise OSError(28, "No space left on device")

    monkeypatch.setattr(chat_journal.os, "write", full)
    fill(journal, 3)
    assert journal.missing_path.exists()
    monkeypatch.setattr(chat_journal.os, "write", real)
    again = ChatJournal(folder, "s1")  # the first one never got to write them
    fill(again, 1)
    fill(again, 1)
    lines = list(read_lines(again.path))
    assert [x["n"] for x in lines] == [1, 2, 3, 4, 5]
    assert (lines[2]["type"], lines[2]["reason"], lines[2]["lost"]) == ("gap", "not_written", None)
    assert lines[2]["since"] and not again.missing_path.exists()


class Disk:
    """A full disk, only as an error of the one function that writes."""

    def __init__(self, monkeypatch):
        self.takes, real = ("{",), os.write
        monkeypatch.setattr(chat_journal.os, "write", lambda fd, data: real(fd, data)
                            if bytes(data).startswith(tuple(t.encode() for t in self.takes)) or data[:1] != b"{"
                            else (_ for _ in ()).throw(OSError(28, "No space left on device")))

    def full(self, *, but=()):
        self.takes = tuple(but)

    def free(self):
        self.takes = ("{",)


def test_lines_lost_behind_another_problem_leave_their_mark_too(folder, monkeypatch):
    """The open file is written more often, so it fails first."""
    disk, journal = Disk(monkeypatch), ChatJournal(folder, "s1")
    fill(journal, 2)
    disk.full()
    journal.write_open({"x": 1})
    assert journal.status()["problem"]["code"] == "open_state_not_written"
    assert not journal.missing_path.exists(), "no line is missing yet"
    fill(journal, 3)
    assert journal.status()["problem"]["code"] == "not_written"
    assert journal.missing_path.exists()
    disk.free()
    again = ChatJournal(folder, "s1")
    fill(again, 1)
    assert [x["type"] for x in read_lines(again.path)][2] == "gap"


def test_a_start_on_a_disk_still_full_does_not_move_the_beginning_of_the_gap(folder, monkeypatch):
    disk, journal = Disk(monkeypatch), ChatJournal(folder, "s1")
    fill(journal, 2)
    disk.full()
    fill(journal, 1)
    long_ago = 1_700_000_000
    os.utime(journal.missing_path, (long_ago, long_ago))
    fill(journal, 1)  # goes on failing
    for first in ("line", "open state"):
        second = ChatJournal(folder, "s1")
        second.write_open({"x": 1}) if first == "open state" else None
        fill(second, 1)
        assert second.missing_path.stat().st_mtime == long_ago
    third = ChatJournal(folder, "s1")
    third.write_open({"x": 1})  # another problem comes before the first line
    disk.free()
    fill(third, 1)
    gap, = [x for x in read_lines(third.path) if x["type"] == "gap"]
    assert gap["since"] == chat_journal.iso(long_ago * 1000)


def test_the_gap_is_written_also_when_nothing_else_is(folder, monkeypatch):
    disk, journal = Disk(monkeypatch), ChatJournal(folder, "s1")
    fill(journal, 1)
    disk.full()
    fill(journal, 1)
    disk.free()
    assert chat_journal.left_open_sessions(folder) == ["s1"]
    again = ChatJournal(folder, "s1")
    again.load()
    assert again.retry() is True
    assert [x["type"] for x in read_lines(again.path)][-1] == "gap" and not again.missing_path.exists()


def test_a_disk_that_recovered_in_time_leaves_no_gap(folder, monkeypatch):
    journal, real = ChatJournal(folder, "s1"), os.write
    monkeypatch.setattr(chat_journal.os, "write", lambda fd, data: (_ for _ in ()).throw(OSError(28, "full")))
    fill(journal, 2)
    monkeypatch.setattr(chat_journal.os, "write", real)
    fill(journal, 1)
    assert not journal.missing_path.exists()
    fill(ChatJournal(folder, "s1"), 1)
    assert "gap" not in [x["type"] for x in read_lines(journal.path)]


def test_after_a_wrong_clock_the_order_stays_and_the_real_time_is_said(folder):
    now = [2_000_000_000_000]  # years ahead
    journal = ChatJournal(folder, "s1", clock=lambda: now[0])
    ahead = journal.tick()
    journal.write({"type": "entry", "key": "a", "ts": chat_journal.iso(ahead)})
    now[0] = 1_800_000_000_000
    for key in "bc":
        journal.write({"type": "entry", "key": key, "ts": chat_journal.iso(journal.tick())})
    first, *rest = read_lines(journal.path)
    assert "began" not in first
    assert [x["ts"] for x in rest] == [chat_journal.iso(ahead + 1), chat_journal.iso(ahead + 2)]
    assert {x["began"] for x in rest} == {chat_journal.iso(now[0])}


def test_something_heard_of_late_stands_where_it_began(folder):
    now = [1_800_000_000_000]
    journal = ChatJournal(folder, "s1", clock=lambda: now[0])
    first = journal.tick()
    now[0] += 9000
    assert journal.place(first + 4000, first) == first + 4000
    assert journal.place(first + 4000, first) == first + 4001, "no place twice"
    assert journal.place(first - 50, first) == first + 1, "not before what it belongs behind"
    assert journal.tick() == now[0]
