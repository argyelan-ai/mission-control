#!/usr/bin/env python3
"""The answer's preview reaches the chat promptly — and stays small on disk.

Operator wish 04.12.2026: words should appear as promptly as in the Claude
app. The old rule ("> 200 chars of growth OR 0.25 s") is replaced by one
shared pace (``acp_chat_events.preview_flush_due``, used by the chat daemon
AND the task path):

* the first snapshot of a text segment goes out at once;
* after that one per ``PREVIEW_INTERVAL_S`` (0.1 s) at most — no growth
  trigger, so a fast engine cannot flood the channel with dozens of full
  snapshots a second;
* the chat daemon empties its preview file when a turn starts, so the file
  holds one turn, not a whole session of repeated snapshots (live: 1.3 MB
  of previews beside a 0.6 MB transcript).

Runs under pytest and standalone (``python3 test_acp_preview_pace.py``).
"""
from __future__ import annotations

import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent))
sys.path.insert(0, str(HERE))

import acp_chat  # noqa: E402
import acp_chat_events  # noqa: E402
from test_acp_chat import (  # noqa: E402
    SESSION_RESULT,
    FakeClient,
    entries_of_type,
    make_session,
    read_lines,
)


def test_preview_pace_is_a_tenth_of_a_second():
    assert acp_chat_events.PREVIEW_INTERVAL_S <= 0.1
    assert not hasattr(acp_chat, "_PREVIEW_GROWTH_CHARS"), "one shared pace, no second copy"


def test_first_snapshot_at_once_then_at_most_one_per_interval():
    due = acp_chat_events.preview_flush_due
    interval = acp_chat_events.PREVIEW_INTERVAL_S
    fresh = {"chars": -10 ** 9, "at": 100.0, "pending": None}
    assert due(fresh, 100.0), "a segment's first words must not wait"
    sent = {"chars": 40, "at": 100.0, "pending": None}
    assert not due(sent, 100.0 + interval / 2), "within the interval nothing more goes out"
    assert due(sent, 100.0 + interval + 1e-6), "the next snapshot is due after one interval"
    # No growth trigger: a burst of text inside the interval still waits —
    # a fast engine must not write a full snapshot per chunk.
    burst = {"chars": 0, "at": 100.0, "pending": None}
    assert not due(burst, 100.0 + interval / 10)


def test_a_new_turn_empties_the_preview_file(tmp_path):
    client = FakeClient(session_result=SESSION_RESULT, turns=[
        {"chunks": ["first ", "answer"], "messageId": "m1"},
        {"chunks": ["second ", "answer"], "messageId": "m2"},
    ])
    sess = make_session(tmp_path, client)
    sess.start()
    try:
        sess.prompt("one")
        assert sess.wait_idle(timeout=5)
        after_one = [p["content"] for p in entries_of_type(
            read_lines(sess.preview_path), "custom_message", acp_chat_events.PREVIEW_CUSTOM_TYPE)]
        assert after_one and after_one[-1] == "first answer", after_one
        sess.prompt("two")
        assert sess.wait_idle(timeout=5)
    finally:
        sess.close()
    contents = [p["content"] for p in entries_of_type(
        read_lines(sess.preview_path), "custom_message", acp_chat_events.PREVIEW_CUSTOM_TYPE)]
    assert contents, "the second turn must reach the preview"
    assert contents[-1] == "second answer", contents
    assert not any("first" in c for c in contents), contents


def test_a_turn_without_a_preview_leaves_the_file_alone(tmp_path):
    sink = acp_chat_events.PreviewEventSink(None, "sid")
    sink.begin_turn()  # no path: nothing to do, never raises
    sink.write(["{}"])
    sink = acp_chat_events.PreviewEventSink(tmp_path, "sid")
    sink.write(['{"n": 1}'])
    sink.begin_turn()  # no I/O at the turn's start
    assert sink.path.read_text() == '{"n": 1}\n'
    sink.write(['{"n": 2}'])  # the new turn's first snapshot replaces
    sink.write(['{"n": 3}'])  # …and the rest of the turn appends
    assert sink.path.read_text() == '{"n": 2}\n{"n": 3}\n'



def test_a_task_run_that_continues_its_session_replaces_the_preview_file(tmp_path):
    """Task path (bridge._make_acp_run_factory): every run is a turn. A
    continue that resumes the same session must not append to the preview
    file of the earlier run — it holds the running turn only, like the chat
    daemon's. The replacement is a new file (new inode), so a reader sees
    it whatever its size."""
    import json
    import os

    import bridge

    agent_dir = tmp_path / "agent"
    old_env = {k: os.environ.get(k) for k in ("PI_CODING_AGENT_DIR", "OMP_PROFILE", "OMP_ACP_CWD")}
    os.environ["PI_CODING_AGENT_DIR"] = str(agent_dir)
    os.environ.pop("OMP_PROFILE", None)
    os.environ["OMP_ACP_CWD"] = "/workspace"
    real = bridge.run_acp_once
    texts = iter(["first run answer", "second run answer"])

    def fake_run_acp_once(prompt, **kwargs):
        kwargs["on_session_id"]("sid-task")
        mapper = acp_chat_events.ACPEventMapper()
        line = {"type": "custom_message", "customType": acp_chat_events.PREVIEW_CUSTOM_TYPE,
                "content": next(texts)}
        kwargs["preview_sink"]([json.dumps(line)])
        return "outcome"

    try:
        bridge.run_acp_once = fake_run_acp_once
        run = bridge._make_acp_run_factory(
            model="m", max_time=10, permission_policy="yolo", task_id="T1", cwd="/workspace")
        run("do the task")
        files = list(agent_dir.rglob("previews/*.jsonl"))
        assert len(files) == 1, files
        inode = files[0].stat().st_ino
        run("continue", resume_session_id="sid-task")
        files = list(agent_dir.rglob("previews/*.jsonl"))
        assert len(files) == 1, files
        contents = [json.loads(l)["content"] for l in files[0].read_text().splitlines() if l.strip()]
        assert contents == ["second run answer"], contents
        assert files[0].stat().st_ino != inode, "the replacement must be a new file"
    finally:
        bridge.run_acp_once = real
        for k, v in old_env.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v

if __name__ == "__main__":  # standalone runner
    import inspect
    import tempfile

    failures = 0
    for name, fn in sorted(globals().items()):
        if not (name.startswith("test_") and callable(fn)):
            continue
        with tempfile.TemporaryDirectory() as td:
            try:
                fn(Path(td)) if inspect.signature(fn).parameters else fn()
                print(f"PASS {name}")
            except Exception as e:  # noqa: BLE001
                failures += 1
                print(f"FAIL {name}: {type(e).__name__}: {e}")
    sys.exit(1 if failures else 0)
