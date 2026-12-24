"""Helpers for the journal tests: a journal on disk, the ingester on it, and
the replay bench's own reader fed from the database.

**A test for a lock is forced first.** Hold the second one between its look
and its lock (patch ``write.lock_chat``), let the first one finish there, and
see what is left. Many at once with random pauses found nothing in 240 rounds
where a stand lost the beginning of every fifteenth new chat; they come
second, to find what nobody thought of
(``test_chat_core_begins.py``, "Two take the same session over")."""
from __future__ import annotations

import json
import random
import sys
import uuid
from pathlib import Path
from types import SimpleNamespace

import pytest
from sqlmodel import select

from app.models.chat_record import Chat, ChatEvent, ChatSession
from app.services.chat_core import ingest, read, words, write
from app.services.chat_core.journal import OldPart
from app.utils import utcnow
from tests.test_chat_core_write import _db

BRIDGE = Path(__file__).resolve().parents[2] / "docker" / "omp-bridge"


@pytest.fixture
def from_before(monkeypatch):
    """Every line is from before MC kept the operator's words, so a journal
    alone makes a message. Whose words count has its own tests
    (``test_chat_core_words.py``)."""
    async def all_of_it(*_a):
        return [OldPart(2**62, None)]

    monkeypatch.setattr(ingest, "_old_parts", all_of_it)


def bench():
    """The replay bench of the bridge (docker/omp-bridge/tests/replay_bench)."""
    folder = str(BRIDGE / "tests")
    if folder not in sys.path:
        sys.path.insert(0, folder)
    from replay_bench import chaos, compare, journal_side, recording
    from replay_bench.model import Restart

    return SimpleNamespace(
        chaos=chaos, compare=compare, side=journal_side, recording=recording, Restart=Restart)


class Journal:
    """A journal written line by line, numbered like the writer does it."""

    def __init__(self, folder: Path, native: str | None = None):
        self.native = native or f"s-{uuid.uuid4()}"
        self.path = folder / f"{self.native}.jsonl"
        folder.mkdir(parents=True, exist_ok=True)
        self.n = 0
        self.clock = 0

    def ts(self, at: int) -> str:
        return f"2026-12-22T12:{at // 60:02d}:{at % 60:02d}.000Z"

    def line(self, type_: str, **fields) -> dict:
        self.n, self.clock = self.n + 1, self.clock + 1
        out = {"n": self.n, "at": self.ts(self.clock), "type": type_, **fields}
        if type_ in ("entry", "turn_started", "turn_ended", "request_opened", "request_closed", "compaction"):
            out.setdefault("ts", self.ts(self.clock))
        return out

    def raw(self, *lines: dict | bytes) -> bytes:
        return b"".join(
            x if isinstance(x, bytes) else json.dumps(x, ensure_ascii=False).encode() + b"\n" for x in lines
        )

    def write(self, *lines: dict | bytes) -> None:
        with open(self.path, "ab") as fh:
            fh.write(self.raw(*lines))

    def open(self) -> "Journal":
        self.write(self.line("opened", format=1, session=self.native))
        return self

    def say(self, key: str, text: str, turn: str | None = "t1", **more) -> dict:
        role = "user" if key.startswith("msg:") else "assistant"
        return self.line("entry", turn=turn, key=key, kind="message", native_ref=None,
                         data={"role": role, "text": text}, **more)

    def tool(self, status: str, result: str | None, key: str = "tool:t1:c1", **data) -> dict:
        return self.line("entry", turn="t1", key=key, kind="tool", native_ref=None, data={
            "status": status, "kind": "execute", "name": "bash", "title": "$ ls", "call": "c1",
            "input": {}, "result": result, **data})


async def core_chat(native: str, *, writer: str | None = write.CORE, **chat) -> SimpleNamespace:
    async with _db() as s:
        row = Chat(title="t", **({"core_since": utcnow()} if writer == write.CORE else {}) | chat)
        s.add(row)
        await s.flush()
        sess = ChatSession(chat_id=row.id, native_session_id=native, writer=writer)
        s.add(sess)
        await s.commit()
        return SimpleNamespace(id=row.id, session=sess.id)


def source(journal: Journal | Path, chat_id, **kw) -> ingest.Source:
    path = journal.path if isinstance(journal, Journal) else journal

    async def bind(_db):
        return chat_id

    return ingest.Source(path=path, native_session_id=path.stem, bind=bind, **kw)


async def words_kept() -> None:
    """The backend has started and keeps the operator's words."""
    async with _db() as s:
        await words._begin(s)
        await s.commit()


async def to_end(src: ingest.Source) -> None:
    await words_kept()
    for _ in range(1000):
        if not await ingest.ingest(src):
            return
    raise AssertionError("the ingester does not come to the end of the journal")


async def entries(chat_id, factory=_db) -> list[dict]:
    """The chat as a client gets it, oldest first."""
    async with factory() as s:
        chat = (await s.exec(select(Chat).where(Chat.id == chat_id))).one()
        rows, _ = await read.page(s, chat_id, chat.cleared_at, limit=100_000)
        return [read.entry_out(r) for r in rows]


async def session_row(row_id, factory=_db) -> ChatSession:
    async with factory() as s:
        return (await s.exec(select(ChatSession).where(ChatSession.id == row_id))).one()


async def all_rows(factory=_db) -> list[ChatEvent]:
    async with factory() as s:
        return list((await s.exec(select(ChatEvent))).all())


def as_journal_lines(shown: list[dict]) -> list[dict]:
    """What a client holds, told in the words of the journal, so that the
    bench's own reader can draw its picture from it."""
    lines: list[dict] = []
    for e in shown:
        data = {k: v for k, v in e["event"].items() if k not in ("kind", "ts", "began", "cut")}
        kind, common = e["event"]["kind"], {"turn": e["turn"], "key": e["key"], "ts": e["event"]["ts"]}
        if kind == "turn":
            turn = e["key"].removeprefix("turn:")
            lines.append({"type": "turn_started", "turn": turn, "ts": common["ts"]})
            if data["status"] == "ended":
                lines.append({"type": "turn_ended", "turn": turn, "ts": data["ended_at"],
                              "reason": data["reason"], "usage": data.get("usage"),
                              "context": data.get("context"), "cost": data.get("cost")})
        elif kind == "request":
            lines.append({"type": "request_opened", **common, "request": data["type"], "data": data})
            if data["status"] != "open":
                lines.append({"type": "request_closed", **common, "ts": data["ended_at"],
                              "status": data["status"], "answer": data["answer"]})
        elif kind == "compaction":
            continue  # the bench's picture has none
        else:
            if kind == "tool":
                data["kind"] = data.pop("tool_kind")
            lines.append({"type": "entry", **common, "kind": kind, "data": data})
    lines.sort(key=lambda x: x["ts"])
    return [{"n": n, **x} for n, x in enumerate(lines, 1)]


def cuts(size: int, rnd: random.Random, count: int) -> list[int]:
    """Random places to stop writing, in the middle of a line or a character."""
    return sorted({rnd.randint(0, size) for _ in range(count)} | {size})
