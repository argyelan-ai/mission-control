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
import time

import pytest

import app.services.transcript_chat as tc
from app.services import transcript_adapters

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

    base = transcript_adapters.adapter_for(None)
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
