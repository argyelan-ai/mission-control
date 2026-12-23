"""Every recording of the replay bench, through its journal and the ingester,
read back through the chat's read path: the same picture the bench draws from
the journal itself."""
from __future__ import annotations

import asyncio
import random

import pytest

from app import database
from app.config import settings
from app.services.chat_core import shadow
from tests.chat_journal_kit import (
    BRIDGE,
    all_rows,
    as_journal_lines,
    bench,
    core_chat,
    cuts,
    entries,
    from_before,  # noqa: F401 — fixture used by name
    session_row,
    source,
    to_end,
)
from tests.test_chat_core_shadow import clean_shadow, shadow_chat  # noqa: F401 — fixture used by name
from tests.test_chat_core_write import _db

pytestmark = [pytest.mark.asyncio, pytest.mark.usefixtures("from_before")]

B = bench()
RECORDINGS = [p.stem for p in B.recording.discover(BRIDGE / "rpc")]


def _scenario(name: str):
    path = next(p for p in B.recording.discover(BRIDGE / "rpc") if p.stem == name)
    return B.recording.load_recording(path)


def _journal_of(name: str, seed: int, folder):
    """The bench's side after a run. ``seed`` 0: undisturbed; else with the
    writer's own restarts, repeated lines and late news."""
    scenario = _scenario(name)
    side = B.side.JournalSide(folder, scenario)
    plan = B.chaos.random_plan(scenario.ops, random.Random(seed)) if seed else scenario.ops
    for item in plan:
        side.restart() if isinstance(item, B.Restart) else side.apply(item)
    return side


def _picture_from(side, shown):
    lines = as_journal_lines(shown)
    journal_lines, side.lines = side.lines, lambda: lines
    try:
        return side.view()
    finally:
        side.lines = journal_lines


def _check_by_the_text(lines: list[dict], shown: list[dict]) -> None:
    """The reading rules again, without the ingester's code: the last line of
    a key has the content, the first the place, ids are never taken away."""
    want: dict[str, dict] = {}
    for line in lines:
        if line["type"] == "entry":
            old = want.get(line["key"], {})
            want[line["key"]] = {
                "data": line["data"], "ts": old.get("ts", line["ts"]), "turn": line["turn"],
                "ref": line.get("native_ref") or old.get("ref"), "kind": line["kind"],
            }
        elif line["type"] == "ref" and line.get("role") != "toolResult":
            for key in line["keys"]:
                want[key]["ref"] = line["native_ref"]
    got = {e["key"]: e for e in shown}
    for key, w in want.items():
        e = got[key]
        assert (e["event"]["kind"], e["event"]["ts"], e["turn"], e["nativeRef"]) == \
            (w["kind"], w["ts"], w["turn"], w["ref"]), key
        for name, value in w["data"].items():
            if name != "helpers":  # a helper's end is a line of its own
                assert e["event"]["tool_kind" if (w["kind"], name) == ("tool", "kind") else name] == value, key
    kinds = {k.split(":", 1)[0] for k in got}
    assert kinds <= {"msg", "e", "tool", "card", "turn", "req", "compaction"}


@pytest.mark.parametrize("name", RECORDINGS)
async def test_the_chat_shows_what_the_bench_expects(name, tmp_path, monkeypatch):
    monkeypatch.setattr(settings, "chat_core_mode", "on")
    monkeypatch.setattr(database, "async_session_maker", _db)
    for seed in (0, 1, 2):
        side = _journal_of(name, seed, tmp_path / str(seed))
        raw = side._map.journal.path.read_bytes()
        path = tmp_path / f"{name}-{seed}.jsonl"
        chat = await core_chat(path.stem)
        rnd, at = random.Random(seed), 0
        for cut in cuts(len(raw), rnd, 6):
            with open(path, "ab") as fh:
                fh.write(raw[at:cut])
            at = cut
            # Nothing is carried over from one round to the next: each is a
            # freshly started ingester.
            await to_end(source(path, chat.id))
        shown = await entries(chat.id)
        assert B.compare.diff_views(side.view(), _picture_from(side, shown)) == [], (name, seed)
        _check_by_the_text(side.lines(), shown)
        row = await session_row(chat.session)
        assert (row.journal_offset, row.journal_n, row.last_error) == (len(raw), len(side.lines()), None)
        side.close()


@pytest.mark.postgres
@pytest.mark.parametrize("seed", range(2))
async def test_two_ingesters_on_every_recording_in_the_shadow(seed, tmp_path, monkeypatch, clean_shadow):  # noqa: F811
    """Two ingesters started by mistake, both on every journal while all of
    them grow, cut at random bytes. The shadow holds each chat once, right,
    and the record holds nothing."""
    monkeypatch.setattr(settings, "chat_core_mode", "shadow")
    monkeypatch.setattr(database, "async_session_maker", _db)
    rnd = random.Random(seed)

    async def one(name: str) -> None:
        side = _journal_of(name, seed, tmp_path / f"side-{name}")
        raw = side._map.journal.path.read_bytes()
        path = tmp_path / f"{name}.jsonl"
        chat_id = await shadow_chat()
        at = 0
        for cut in cuts(len(raw), rnd, 5):
            with open(path, "ab") as fh:
                fh.write(raw[at:cut])
            at = cut
            await asyncio.gather(to_end(source(path, chat_id)), to_end(source(path, chat_id)))
        shown = await entries(chat_id, shadow.shadow_session)
        assert B.compare.diff_views(side.view(), _picture_from(side, shown)) == [], (name, seed)
        _check_by_the_text(side.lines(), shown)
        side.close()

    gate = asyncio.Semaphore(6)

    async def gated(name):
        async with gate:
            await one(name)

    await asyncio.gather(*(gated(n) for n in RECORDINGS))
    assert await all_rows() == []
