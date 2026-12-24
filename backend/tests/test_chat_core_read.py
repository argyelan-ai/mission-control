"""The read path of the chat core: ``GET …/entries`` and ``GET …/events``.

The dead-zone test at the end runs a real HTTP server and a real client on a
socket, with real transactions; CI runs it in the Postgres lane.
"""
from __future__ import annotations

import asyncio
import gc
import json
import random
import uuid
from datetime import timedelta

import anyio
import fakeredis.aioredis
import httpx
import pytest
from sqlalchemy.ext.asyncio import create_async_engine
from sqlalchemy.pool import AsyncAdaptedQueuePool
from sqlmodel import select
from sqlmodel.ext.asyncio.session import AsyncSession

from app import database
from app.auth import create_access_token, generate_agent_token
from app.config import settings
from app.models.agent import Agent
from app.models.chat_record import Chat, ChatEvent
from app.models.user import User
from app.redis_client import RedisKeys
from app.services import chat_record, sealed_chat_mirror
from app.services.chat_core import read, signal, stream, write
from app.utils import utcnow
from tests.conftest import _PG_TEST_URL
from tests.test_chat_core_write import _chat, _db, _msg, _put, _rows, _tool
from tests.test_chat_record import flag_on  # noqa: F401 — fixture used by name
from tests.test_sealed_places import _place

pytestmark = [pytest.mark.asyncio, pytest.mark.usefixtures("flag_on")]

BASE = "/api/v1/chat-record/chats"


@pytest.fixture
def wired(client, fake_redis, monkeypatch):
    """The streams use the test database and the fake Redis server."""
    from app.services import sse

    server = fake_redis.connection_pool.connection_kwargs["server"]
    monkeypatch.setattr(
        sse.aioredis, "from_url",
        lambda *_a, **_k: fakeredis.aioredis.FakeRedis(server=server, decode_responses=True),
    )
    monkeypatch.setattr(database, "async_session_maker", _db)


async def _user(role: str = "viewer") -> tuple[User, dict]:
    user = User(id=uuid.uuid4(), email=f"{uuid.uuid4()}@mc.local", name="U", role=role, is_active=True)
    async with _db() as s:
        s.add(user)
        await s.commit()
    return user, {"Authorization": f"Bearer {create_access_token(str(user.id), role)}"}


async def _row(chat_id) -> Chat:
    async with _db() as s:
        return (await s.exec(select(Chat).where(Chat.id == chat_id))).one()


async def _act(chat_id, fn, *args):
    async with _db() as s:
        out = await fn(s, await s.get(Chat, chat_id), *args)
        await s.commit()
        return out


class Open:
    """One open stream, read frame by frame."""

    def __init__(self, user, chat: Chat, rev: int | None):
        self.gen = stream.frames(user, chat, rev)

    async def next(self, timeout: float = 5.0) -> dict | None:
        """The next frame that is no ping; ``None`` when the stream ended."""
        while True:
            try:
                frame = await asyncio.wait_for(anext(self.gen), timeout)
            except StopAsyncIteration:
                return None
            if frame["event"] != "ping":
                return {**frame, "data": json.loads(frame["data"])}

    async def until_caught_up(self) -> list[dict]:
        """The entries. The state is told at the start of every stream; it
        has its own tests."""
        out = []
        while (frame := await self.next())["event"] in ("entry", "state"):
            if frame["event"] == "entry":
                out.append(frame)
        assert frame["event"] == "caught_up", frame
        return out

    async def __aenter__(self):
        return self

    async def __aexit__(self, *_):
        await self.gen.aclose()


# ── Order and pages ──────────────────────────────────────────────────────


async def test_sessions_imported_in_the_wrong_order_are_shown_in_time_order(client):
    """7,695 of 56,746 entries of the live main chats sit before an entry with
    a smaller seq: ``seq`` is no position."""
    chat = await _chat()
    now = utcnow()
    await _put(chat, *[(f"late{i}", _msg(f"late{i}", now + timedelta(minutes=i))) for i in range(3)])
    await _put(chat, *[(f"early{i}", _msg(f"early{i}", now - timedelta(minutes=9 - i))) for i in range(3)])
    _u, auth = await _user()
    want = ["early0", "early1", "early2", "late0", "late1", "late2"]

    got, before = [], None
    while True:
        params = {"limit": 2, **({"before": before} if before else {})}
        body = (await client.get(f"{BASE}/{chat.id}/entries", params=params, headers=auth)).json()
        got = body["entries"] + got
        if not body["hasMore"]:
            break
        before = body["entries"][0]["id"]
    assert [e["event"]["text"] for e in got] == want
    assert sorted(got, key=lambda e: (e["ts"], e["seq"])) == got, "a client can sort by the pair as it is"
    assert (body["rev"], body["resetRev"], body["reload"]) == (6, 0, False)


async def test_catching_up_gives_new_and_changed_entries_in_rev_order(client):
    chat = await _chat()
    await _put(chat, ("tool:t1", _tool()), ("m1", _msg("a")))
    await _put(chat, ("m2", _msg("b")), ("tool:t1", _tool("ok")))
    _u, auth = await _user()

    async def after(rev, **kw):
        r = await client.get(f"{BASE}/{chat.id}/entries", params={"after_rev": rev, **kw}, headers=auth)
        assert r.status_code == 200, r.text
        return r.json()

    body = await after(2)
    assert [(e["rev"], e["seq"]) for e in body["entries"]] == [(3, 3), (4, 1)]
    assert body["entries"][1]["event"]["result"] == "ok"
    assert (body["rev"], body["hasMore"], body["reload"]) == (4, False, False)
    first = await after(1, limit=1)
    assert (len(first["entries"]), first["rev"], first["hasMore"]) == (1, 2, True)
    assert (await after(4))["entries"] == []


@pytest.mark.parametrize("rev", ["5", "999999999999999999", "9" * 30, "-1", "1.5", "", "7f1c0e9a-uuid"])
async def test_an_unknown_or_too_high_rev_means_reload(client, wired, rev):
    chat = await _chat()
    await _put(chat, *[(f"m{i}", _msg("a")) for i in range(4)])
    user, auth = await _user()
    body = (await client.get(f"{BASE}/{chat.id}/entries", params={"after_rev": rev}, headers=auth)).json()
    assert body["reload"] is True and body["entries"] == [] and body["rev"] == 4
    async with Open(user, await _row(chat.id), read.parse_rev(rev)) as s:
        frame = await s.next()
        assert frame["event"] == "reload" and "id" not in frame
        assert await s.next() is None


async def test_a_reset_between_the_two_reads_is_not_skipped():
    """The counters are read first. An undo of a clear that commits right
    after that must not be hidden by a newer entry the reader also saw."""
    chat = await _chat()
    await _put(chat, ("old", _msg("old", utcnow() - timedelta(minutes=5))))
    await _act(chat.id, chat_record.clear_chat)
    held = read.current_rev(await _row(chat.id))
    await _put(chat, ("next", _msg("next")))
    row = await _row(chat.id)
    await _act(chat.id, chat_record.unclear_chat, None)
    await _put(chat, ("new", _msg("new")))
    async with _db() as s:
        found = await read.changes_after(s, row, held, limit=10)
    assert (found.reload, found.rev, [e.source_key for e in found.entries]) == (False, held + 1, ["next"])
    async with _db() as s:
        assert (await read.changes_after(s, await s.get(Chat, chat.id), found.rev, limit=10)).reload


# ── The stream ───────────────────────────────────────────────────────────


async def test_the_stream_catches_up_then_follows(wired):
    chat = await _chat()
    await _put(chat, ("tool:t1", _tool()), ("m1", _msg("a")))
    await _put(chat, ("m2", _msg("b")))
    user, _ = await _user()
    async with Open(user, await _row(chat.id), 2) as s:
        assert [(f["id"], f["data"]["event"]["text"]) for f in await s.until_caught_up()] == [("3", "b")]
        await _put(chat, ("tool:t1", _tool("ok")))
        frame = await s.next()
        assert (frame["event"], frame["id"], frame["data"]["seq"]) == ("entry", "4", 1)
        await _act(chat.id, chat_record.clear_chat)
        assert (await s.next())["event"] == "reload"
        assert await s.next() is None


async def test_a_long_catch_up_comes_in_batches_without_a_gap(wired, monkeypatch):
    monkeypatch.setattr(stream, "BATCH", 7)
    chat = await _chat()
    await _put(chat, *[(f"m{i}", _msg(str(i))) for i in range(40)])
    user, _ = await _user()
    async with Open(user, await _row(chat.id), 0) as s:
        assert [int(f["id"]) for f in await s.until_caught_up()] == list(range(1, 41))


async def test_a_bus_message_is_only_a_wake_up(wired, client):
    """What the message says is never shown; without any message the stream
    looks by itself."""
    from app.services import sse

    chat = await _chat()
    await _put(chat, ("m1", _msg("a")))
    user, _ = await _user()
    async with Open(user, await _row(chat.id), 1) as s:
        assert await s.until_caught_up() == []
        await sse.broadcast(
            RedisKeys.chat_changed_channel(str(chat.id)), "entry", {"id": "x", "event": {"text": "forged"}}
        )
        with pytest.raises(asyncio.TimeoutError):
            await s.next(timeout=0.3)


async def test_a_lost_wake_up_costs_one_interval(wired, monkeypatch):
    monkeypatch.setattr(settings, "sse_ping_interval", 0.2)

    async def lost(_ids):
        return None

    monkeypatch.setattr(signal, "_publish", lost)
    chat = await _chat()
    await _put(chat, ("m1", _msg("a")))
    user, _ = await _user()
    async with Open(user, await _row(chat.id), 1) as s:
        await s.until_caught_up()
        await _put(chat, ("m2", _msg("b")))
        assert (await s.next(timeout=2))["id"] == "2"


async def test_growing_text_passes_without_an_id_and_nothing_else_does(wired):
    from app.services import sse

    chat = await _chat()
    user, _ = await _user()
    async with Open(user, await _row(chat.id), 0) as s:
        await s.until_caught_up()
        channel = RedisKeys.chat_live_channel(str(chat.id))
        await sse.broadcast(channel, "chat_event", {"kind": "message", "text": "is an entry already"})
        await sse.broadcast(channel, "chat_card", {"type": "card_added"})
        await sse.broadcast(channel, "chat_event", {"kind": "preview", "text": "Hel"})
        frame = await s.next()
    assert frame == {"event": "chat_event", "data": {"kind": "preview", "text": "Hel"}}


async def test_the_wake_up_waits_for_the_commit(monkeypatch):
    sent: list[set] = []

    async def record(ids):
        sent.append(ids)

    monkeypatch.setattr(signal, "_publish", record)
    chat = await _chat()
    async with _db() as s:
        await chat_record.upsert_events(s, chat.id, chat.session, [("m1", _msg("a"))])
        async with s.begin_nested():
            await chat_record.upsert_events(s, chat.id, chat.session, [("m2", _msg("b"))])
        await asyncio.sleep(0)
        assert sent == []
        await s.commit()
        await asyncio.sleep(0)
        assert sent == [{chat.id}]
        await chat_record.upsert_events(s, chat.id, chat.session, [("m3", _msg("c"))])
        await s.rollback()
        await s.commit()
        await asyncio.sleep(0)
    assert len(sent) == 1


# ── Access: the same as the history route ────────────────────────────────


async def _status(client, chat_id, auth) -> dict[str, int]:
    return {
        name: (await client.get(f"{BASE}/{chat_id}/{name}", headers=auth)).status_code
        for name in ("history", "entries", "events")
    }


async def test_another_users_chat_is_not_there(client, wired):
    owner, own_auth = await _user("operator")
    _other, auth = await _user("operator")
    chat = await _chat(owner_user_id=owner.id)
    assert await _status(client, chat.id, auth) == {"history": 404, "entries": 404, "events": 404}
    # The owner's stream ends by itself with ``reload`` (no rev given).
    assert await _status(client, chat.id, own_auth) == {"history": 200, "entries": 200, "events": 200}


async def test_a_deleted_chat_is_not_there_and_an_open_stream_ends(client, wired):
    chat = await _chat()
    user, auth = await _user()
    async with Open(user, await _row(chat.id), 0) as s:
        await s.until_caught_up()
        await _act(chat.id, chat_record.delete_chat)
        assert (await s.next())["event"] == "gone"
        assert await s.next() is None
    assert await _status(client, chat.id, auth) == {"history": 404, "entries": 404, "events": 404}


async def test_a_chat_that_gets_another_owner_ends_the_stream(wired):
    chat = await _chat()
    user, _ = await _user()
    owner, _ = await _user()
    async with Open(user, await _row(chat.id), 0) as s:
        await s.until_caught_up()
        async with _db() as db:
            (await db.get(Chat, chat.id)).owner_user_id = owner.id
            await db.commit()
        await _put(chat, ("m1", _msg("private now")))
        assert (await s.next())["event"] == "gone"


async def test_cleared_entries_are_not_shown(client, wired):
    chat = await _chat()
    old = utcnow() - timedelta(minutes=5)
    await _put(chat, ("m1", _msg("hidden", old)))
    await _act(chat.id, chat_record.clear_chat)
    held = read.current_rev(await _row(chat.id))
    # Written before the clear, imported after it.
    await _put(chat, ("m2", _msg("hidden too", old)), ("m3", _msg("shown")))
    user, auth = await _user()
    for params in ({}, {"after_rev": held}):
        body = (await client.get(f"{BASE}/{chat.id}/entries", params=params, headers=auth)).json()
        assert [e["event"]["text"] for e in body["entries"]] == ["shown"], params
    async with Open(user, await _row(chat.id), held) as s:
        assert [f["data"]["event"]["text"] for f in await s.until_caught_up()] == ["shown"]


@pytest.mark.parametrize("default", [True, False])
async def test_a_sealed_place_is_copied_while_watched_and_its_token_reads_nothing(
    client, wired, make_board, make_agent, monkeypatch, default
):
    copied: list[str] = []

    async def refresh(agent, **_):
        copied.append(agent.slug)

    monkeypatch.setattr(sealed_chat_mirror, "refresh", refresh)
    agent = await _place(make_board, make_agent, slug="hand")
    raw, token_hash = generate_agent_token()
    async with _db() as s:
        (await s.get(Agent, agent.id)).agent_token_hash = token_hash
        await s.commit()
    chat = await _chat(legacy_agent_id=agent.id, agent_default=default, harness="omp")
    await _put(chat, ("m1", _msg("a")))
    user, auth = await _user()
    async with Open(user, await _row(chat.id), 0) as s:
        assert len(await s.until_caught_up()) == 1
        await _put(chat, ("m2", _msg("b")))
        assert (await s.next())["id"] == "2"
    assert copied and set(copied) == {"hand"}
    assert set((await _status(client, chat.id, {"Authorization": f"Bearer {raw}"})).values()) == {401}
    assert set((await _status(client, chat.id, {})).values()) == {401}
    assert set((await _status(client, chat.id, auth)).values()) == {200}


async def test_the_live_source_stops_with_the_stream(wired, make_agent, monkeypatch):
    from app.services.chat_live import LIVE

    agent = await make_agent(name="Omp", slug="omp-a", harness="omp")
    chat = await _chat(legacy_agent_id=agent.id, harness="omp")
    user, _ = await _user()
    async with Open(user, await _row(chat.id), 0) as s:
        await s.until_caught_up()
        with pytest.raises(asyncio.TimeoutError):
            await s.next(timeout=0.2)  # past ``caught_up`` the source starts
    assert LIVE._refcounts.get(str(chat.id), 0) == 0


async def test_the_flag_off_hides_both_routes(client, monkeypatch):
    chat = await _chat()
    _u, auth = await _user()
    monkeypatch.setattr(settings, "chat_record_enabled", False)
    assert await _status(client, chat.id, auth) == {"history": 404, "entries": 404, "events": 404}


async def test_the_stream_path_may_get_a_ticket_other_events_routes_not():
    from app.services.stream_tickets import is_stream_path

    assert is_stream_path(f"{BASE}/{uuid.uuid4()}/events")
    assert not is_stream_path(f"{BASE}/{uuid.uuid4()}/entries")
    assert not is_stream_path(f"/api/v1/boards/{uuid.uuid4()}/tasks/{uuid.uuid4()}/events")


# ── The dead zone: a real server, a real client, real transactions ───────


class Phone:
    """A client on a socket that knows only the two routes. Its connection is
    cut after a random number of bytes, also in the middle of a frame."""

    def __init__(self, http: httpx.AsyncClient, chat_id, rnd: random.Random):
        self.http, self.path, self.rnd = http, f"{BASE}/{chat_id}", rnd
        self.rev: int | None = None
        self.entries: dict[str, tuple[int, dict]] = {}
        self.cuts = self.reloads = self.frames = 0

    async def load(self) -> None:
        """The whole history. A cut in between leaves nothing behind: the
        phone holds the rev only once it holds every page."""
        entries, rev, before = {}, None, None
        while True:
            params = {"limit": 25, **({"before": before} if before else {})}
            body = (await self.http.get(f"{self.path}/entries", params=params)).json()
            if rev is None:
                rev = body["rev"]
            elif body["resetRev"] > rev:
                entries, rev, before = {}, None, None
                continue
            for e in body["entries"]:
                self.take(entries, e)
            if not body["hasMore"]:
                self.entries, self.rev = entries, rev
                return
            before = body["entries"][0]["id"]

    @staticmethod
    def take(entries: dict, entry: dict) -> None:
        if entries.get(entry["id"], (0,))[0] < entry["rev"]:
            entries[entry["id"]] = (entry["rev"], entry["event"])

    async def listen(self, until_caught_up: bool = False) -> None:
        """One connection: until the cut, or until everything is there."""
        if self.rev is None:
            await self.load()
        budget = self.rnd.randint(0, 6000)
        headers = {"Last-Event-ID": str(self.rev)}
        async with self.http.stream("GET", f"{self.path}/events", headers=headers) as r:
            assert r.status_code == 200
            text = ""
            async for chunk in r.aiter_raw():
                # The payloads are plain ASCII: any byte is a place to cut.
                cut = not until_caught_up and len(chunk) > budget
                text = (text + (chunk[:budget] if cut else chunk).decode()).replace("\r\n", "\n")
                budget -= len(chunk)
                while "\n\n" in text:
                    block, text = text.split("\n\n", 1)
                    if self.frame(dict(ln.split(": ", 1) for ln in block.splitlines() if ": " in ln)):
                        if until_caught_up:
                            return
                if cut:
                    self.cuts += 1
                    return

    def frame(self, f: dict) -> bool:
        kind = f.get("event")
        if kind == "reload":
            self.rev, self.reloads = None, self.reloads + 1
        elif kind == "entry":
            self.frames += 1
            rev = int(f["id"])
            assert rev > self.rev, f"rev {rev} delivered again, held {self.rev}"
            self.rev = rev
            self.take(self.entries, json.loads(f["data"]))
        elif kind == "caught_up":
            assert int(f["id"]) >= self.rev
            self.rev = int(f["id"])
            return True
        return False


async def _random_writer(chat, rnd: random.Random, steps: int) -> None:
    previous, cleared, n = None, False, 0
    for step in range(steps):
        op = rnd.choices(["new", "change", "remove", "clear"], [6, 5, 1, 1])[0]
        key = f"m{rnd.randint(0, max(n - 1, 0))}"
        if op == "new":
            await _put(chat, *[(f"m{n + i}", _msg(f"new {step}-{i}")) for i in range(3)])
            n += 3
        elif op == "change" and n:
            await _put(chat, (key, _msg(f"changed {step} " + "x" * rnd.randint(0, 400))))
        elif op == "remove":
            async with _db() as s:
                table = ChatEvent.__table__
                await write.remove_entries(s, table.c.chat_id == chat.id, table.c.source_key == key)
                await s.commit()
        elif op == "clear":
            if cleared:
                await _act(chat.id, chat_record.unclear_chat, previous)
            else:
                previous = await _act(chat.id, chat_record.clear_chat)
            cleared = not cleared
        await asyncio.sleep(rnd.random() / 100)


@pytest.mark.postgres
@pytest.mark.parametrize("seed", range(2))
async def test_a_phone_cut_off_at_random_moments_misses_nothing_and_gets_nothing_twice(
    client, wired, seed, monkeypatch
):
    import uvicorn
    from sse_starlette.sse import AppStatus

    from app.main import app

    # sse-starlette remembers a server's exit for the whole process: the next
    # test's streams would end before they start.
    monkeypatch.setattr(AppStatus, "enable_automatic_graceful_drain", False)

    _u, auth = await _user()
    chat = await _chat()
    rnd = random.Random(seed)
    server = uvicorn.Server(uvicorn.Config(app, port=0, lifespan="off", log_level="error"))
    serving = asyncio.create_task(server.serve())
    while not server.started:
        await asyncio.sleep(0.01)
    port = server.servers[0].sockets[0].getsockname()[1]
    try:
        async with httpx.AsyncClient(base_url=f"http://127.0.0.1:{port}", headers=auth, timeout=20) as http:
            phone = Phone(http, chat.id, rnd)
            writing = asyncio.create_task(_random_writer(chat, random.Random(seed + 100), 250))
            while not writing.done():
                try:
                    await asyncio.wait_for(phone.listen(), 0.4)
                except asyncio.TimeoutError:
                    phone.cuts += 1  # quiet stretch: cut while waiting
                await asyncio.sleep(rnd.random() / 20)  # no network at all
            await writing
            while True:
                await asyncio.wait_for(phone.listen(until_caught_up=True), 10)
                if phone.rev is not None:
                    break
    finally:
        server.should_exit = True
        await serving
        server.should_exit = False
    async with _db() as s:
        shown, _more = await read.page(s, chat.id, (await s.get(Chat, chat.id)).cleared_at, limit=10_000)
    assert phone.entries == {str(e.id): (e.rev, e.payload) for e in shown}
    assert phone.cuts >= 10 and phone.reloads >= 1 and phone.frames >= 50, vars(phone)


async def _pool_settles_at_zero(engine, *, quiet: float = 1.0, limit: float = 30.0) -> None:
    """Waits until no connection of ``engine`` has been out for ``quiet``
    seconds on end. A stream that has just begun to wait reads once more for
    the confirmation of its subscription, and on a slow machine ten of these
    reads on a pool of two take a second or more; a fixed pause turned the
    test red there. A connection that is kept never comes back, so this
    still fails for it, after ``limit``."""
    loop = asyncio.get_running_loop()
    since, end = loop.time(), loop.time() + limit
    while loop.time() - since < quiet:
        if loop.time() > end:
            raise AssertionError(f"{engine.pool.checkedout()} connection(s) still out after {limit} s")
        await asyncio.sleep(0.01)
        if engine.pool.checkedout() != 0:
            since = loop.time()


@pytest.mark.postgres
async def test_an_open_stream_holds_no_database_connection(client, wired, monkeypatch):
    engine = create_async_engine(_PG_TEST_URL, poolclass=AsyncAdaptedQueuePool, pool_size=2, max_overflow=0)
    monkeypatch.setattr(database, "async_session_maker", lambda: AsyncSession(engine, expire_on_commit=False))
    chat = await _chat()
    await _put(chat, *[(f"m{i}", _msg("a")) for i in range(5)])
    user, _ = await _user()
    try:
        # Ten streams on a pool of two, each stopped in the middle of the
        # catch-up (a slow client) and again while waiting.
        streams = [Open(user, await _row(chat.id), 0) for _ in range(10)]
        for s in streams:
            assert (await s.next())["event"] == "entry"
            assert engine.pool.checkedout() == 0
        for s in streams:
            assert len(await s.until_caught_up()) == 4
        waiting = [asyncio.create_task(s.next()) for s in streams]
        await _pool_settles_at_zero(engine)
        await _put(chat, ("m9", _msg("b")))
        assert {f["id"] for f in await asyncio.gather(*waiting)} == {"6"}
        assert engine.pool.checkedout() == 0
        for s in streams:
            await s.gen.aclose()
    finally:
        await engine.dispose()
    rows = await _rows(chat.id)
    assert len(rows) == 6


@pytest.mark.postgres
async def test_a_client_cut_off_in_the_middle_of_a_look_leaves_no_connection_behind(wired, monkeypatch):
    """Cancelled the way the server does it: at every await, the ones in the
    cleanup too. Without the garbage collector, which used to hide the leak."""
    engine = create_async_engine(_PG_TEST_URL, poolclass=AsyncAdaptedQueuePool, pool_size=5, max_overflow=0)
    monkeypatch.setattr(database, "async_session_maker", lambda: AsyncSession(engine, expire_on_commit=False))
    chat = await _chat()
    await _put(chat, *[(f"m{i}", _msg("a")) for i in range(300)])
    user, _ = await _user()
    row = await _row(chat.id)

    async def listen() -> None:
        async for _frame in stream.frames(user, row, 0):
            pass

    gc.disable()
    try:
        for i in range(60):
            with anyio.move_on_after(i / 2000):
                await listen()
        await _pool_settles_at_zero(engine)
    finally:
        gc.enable()
        await engine.dispose()
