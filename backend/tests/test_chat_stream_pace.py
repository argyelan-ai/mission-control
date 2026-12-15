"""The live answer reaches the chat promptly — without making the tailer dear.

Operator wish 04.12.2026: words should appear as promptly as in the Claude
app. The omp bridge now writes a preview snapshot about every 0.1 s; a
tailer that looks only every 0.3 s bundles two or three of them and the
words come in bursts again. So the tailer ticks every 0.1 s.

The one expensive step of a tick is the session search
(``find_active_session``, measured live at ~11 ms for an omp agent with
~90 session folders). It keeps its own, unchanged pace
(``ROLLOVER_SCAN_INTERVAL_SECONDS``): the faster tick must not triple it.
"""
from __future__ import annotations

import asyncio
import dataclasses
import json
import os
import time

import pytest

import app.services.transcript_chat as tc
from app.services import transcript_adapters
from tests.seal_helpers import unsealed

pytestmark = pytest.mark.asyncio


def _preview(text: str) -> dict:
    return {"type": "custom_message", "customType": "acp-preview", "content": text,
            "timestamp": "2026-12-04T08:00:00.000Z"}


async def test_the_tailer_ticks_at_the_bridges_preview_pace():
    assert tc.ChatTailerManager.POLL_INTERVAL <= 0.1
    assert tc.ChatTailerManager.ROLLOVER_SCAN_INTERVAL_SECONDS >= 0.3


async def test_fast_ticks_stream_every_snapshot_but_scan_for_sessions_at_their_own_pace(
    tmp_path, monkeypatch,
):
    session = tmp_path / "2026-12-04T08-00-00_s1.jsonl"
    session.write_text("")
    preview = tmp_path / "previews" / "2026-12-04T08-00-00_s1_abcdef.jsonl"
    preview.parent.mkdir()
    preview.write_text("")

    scans: list[float] = []

    def _find(tdir):
        scans.append(time.monotonic())
        return None

    base = unsealed(transcript_adapters.adapter_for(None))
    adapter = dataclasses.replace(base, find_active_session=_find,
                                  preview_channel=lambda path: preview)
    monkeypatch.setattr(transcript_adapters, "adapter_for", lambda agent: adapter)
    published: list[dict] = []

    async def _fake(channel, event_type, data):
        published.append(json.loads(json.dumps(data)))

    monkeypatch.setattr(tc.sse, "broadcast", _fake)

    m = tc.ChatTailerManager()
    m.POLL_INTERVAL = 0.01
    m.ROLLOVER_SCAN_INTERVAL_SECONDS = 0.1
    await m.acquire("a", session)
    try:
        await asyncio.sleep(0.05)
        with preview.open("a") as fh:
            fh.write(json.dumps(_preview("Hello")) + "\n")
        await asyncio.sleep(0.03)
        with preview.open("a") as fh:
            fh.write(json.dumps(_preview("Hello world")) + "\n")
        await asyncio.sleep(0.5)
    finally:
        await m.release("a")

    texts = [d["text"] for d in published if d.get("kind") == "preview"]
    assert texts == ["Hello", "Hello world"], texts
    # ~0.55 s at a 0.1 s scan pace: about 6 scans, never one per 0.01 s tick.
    assert 3 <= len(scans) <= 9, len(scans)


# ── the terminal-screen preview keeps its own pace (review M1) ──────────────


async def test_pane_preview_is_read_at_its_own_pace_not_every_tick(tmp_path, monkeypatch):
    """The screen preview renders a terminal emulator (1-7 ms per call) and
    debounces over two readings; the 0.1 s tick must change neither."""
    session = tmp_path / "s.jsonl"
    session.write_text("")
    base = unsealed(transcript_adapters.adapter_for(None))
    adapter = dataclasses.replace(base, find_active_session=lambda tdir: None, preview_channel=None)
    monkeypatch.setattr(transcript_adapters, "adapter_for", lambda agent: adapter)
    pumps: list[float] = []

    m = tc.ChatTailerManager()

    async def _start(agent):
        return {"anchor": ""}

    async def _pump(channel, state):
        pumps.append(time.monotonic())

    monkeypatch.setattr(m, "_start_preview", _start)
    monkeypatch.setattr(m, "_pump_preview", _pump)
    m.POLL_INTERVAL = 0.01
    m.PANE_PREVIEW_INTERVAL_SECONDS = 0.1
    await m.acquire("a", session)
    try:
        await asyncio.sleep(0.55)
    finally:
        await m.release("a")
    assert tc.ChatTailerManager.PANE_PREVIEW_INTERVAL_SECONDS >= 0.3
    # ~0.55 s at a 0.1 s pace: about 6 readings, never one per 0.01 s tick.
    assert 3 <= len(pumps) <= 9, len(pumps)


class _CountingScreen:
    """Stands in for PanePreview: shows everything fed, counts renders."""

    def __init__(self) -> None:
        self.data = b""
        self.renders = 0

    def feed(self, chunk: bytes) -> None:
        self.data += chunk

    def text(self) -> str:
        self.renders += 1
        return self.data.decode()

    def text_after(self, anchor: str) -> str:
        return self.text()


async def test_pane_preview_renders_only_when_something_changed(tmp_path, monkeypatch):
    stream = tmp_path / "pane.log"
    stream.write_bytes(b"hello world ")
    screen = _CountingScreen()
    state = {"path": stream, "offset": 0, "screen": screen, "last_sent": "",
             "pending": None, "anchor": "", "sealed": False}
    sent: list[str] = []

    async def _fake(channel, event_type, data):
        sent.append(data["text"])

    monkeypatch.setattr(tc.sse, "broadcast", _fake)
    m = tc.ChatTailerManager()
    await m._pump_preview("c", state)  # new bytes: render, first reading
    await m._pump_preview("c", state)  # no bytes: second reading agrees -> sent
    assert sent == ["hello world"]
    renders = screen.renders
    for _ in range(5):
        await m._pump_preview("c", state)  # nothing new: no render at all
    assert screen.renders == renders
    with stream.open("ab") as fh:
        fh.write(b"again")
    await m._pump_preview("c", state)
    assert screen.renders == renders + 1


# ── a preview file replaced per turn is read from its start (review m1) ─────


async def test_a_replaced_preview_file_is_read_from_its_start(tmp_path):
    """The bridge replaces the preview file when a turn starts. When the new
    turn's first write is already as long as the old file, size alone does
    not show the change — the first snapshot of the new turn was lost."""
    session = tmp_path / "2026-12-04T08-00-00_s1.jsonl"
    session.write_text("")
    preview = tmp_path / "previews" / "2026-12-04T08-00-00_s1_abcdef.jsonl"
    preview.parent.mkdir()
    preview.write_text(json.dumps(_preview("old turn")) + "\n")
    adapter = dataclasses.replace(unsealed(transcript_adapters.adapter_for(None)),
                                  preview_channel=lambda path: preview)
    tail = tc.PreviewChannelTail(adapter)
    assert await tail.poll(session) == []  # starts at the end: nothing old

    # New turn: the file is replaced (new inode) by a longer first snapshot.
    fresh = preview.with_suffix(".tmp")
    fresh.write_text(json.dumps(_preview("the new turn starts with a long first snapshot")) + "\n")
    os.replace(fresh, preview)
    events = await tail.poll(session)
    assert [e["text"] for e in events] == ["the new turn starts with a long first snapshot"]


async def test_a_rewritten_preview_file_is_noticed_by_its_first_line(tmp_path):
    """Same, when the file is truncated and rewritten in place (same inode)."""
    session = tmp_path / "2026-12-04T08-00-00_s1.jsonl"
    session.write_text("")
    preview = tmp_path / "previews" / "2026-12-04T08-00-00_s1_abcdef.jsonl"
    preview.parent.mkdir()
    preview.write_text(json.dumps({**_preview("old turn"), "id": "aaaa1111"}) + "\n")
    adapter = dataclasses.replace(unsealed(transcript_adapters.adapter_for(None)),
                                  preview_channel=lambda path: preview)
    tail = tc.PreviewChannelTail(adapter)
    assert await tail.poll(session) == []
    with preview.open("w") as fh:  # truncate + rewrite, longer than before
        fh.write(json.dumps({**_preview("a much longer first snapshot of the new turn"), "id": "bbbb2222"}) + "\n")
    events = await tail.poll(session)
    assert [e["text"] for e in events] == ["a much longer first snapshot of the new turn"]
