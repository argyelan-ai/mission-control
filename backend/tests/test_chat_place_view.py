"""ADR-121, P6 step 5: what the view of a chat with a place of its own is
told about that place (``state.place``), from MC's rows and notes only, and
that an open view hears it when it changes, whoever changed it."""
from __future__ import annotations

import asyncio
import json
import uuid

import fakeredis.aioredis
import pytest
from sqlalchemy import event

from app.config import settings
from app.models.chat_place import ChatPlace
from app.services import chat_place, place_disk, place_install, places
from app.services.chat_core import read, signal, stream
from tests.place_fakes import row
from tests.test_chat_core_write import _db
from tests.test_chat_place_send import _waiting, make_rig
from tests.test_place_install import FakeInstall


@pytest.fixture
async def rig(tmp_path, monkeypatch, make_agent, client, fake_redis):
    from app.services import sse

    server = fake_redis.connection_pool.connection_kwargs["server"]
    monkeypatch.setattr(sse.aioredis, "from_url",
                        lambda *_a, **_k: fakeredis.aioredis.FakeRedis(server=server, decode_responses=True))
    monkeypatch.setattr(settings, "chat_media_root", str(tmp_path / "media"), raising=False)
    rig = await make_rig(tmp_path, monkeypatch, make_agent, client, redis=fake_redis)
    rig.redis = fake_redis
    rig.install = FakeInstall(rig.docker)

    async def disk(run, name, path):
        return None

    rig.manager.installs = place_install.Installer(rig.manager, run_exec=rig.install, disk=disk)
    return rig


async def _doc(rig) -> dict:
    async with _db() as s:
        from app.models.chat_record import Chat

        return await read.state_of(s, await s.get(Chat, rig.chat.id), rig.user)


async def _place(rig) -> dict:
    return (await _doc(rig))["place"]


async def _on(rig) -> None:
    r = await rig.send()
    assert r.status_code == 200, r.text
    assert (await row(rig.place)).state == "on"


class Watching:
    """An open view of the chat: the ``place`` of every state frame."""

    def __init__(self, rig) -> None:
        self.seen: list[dict] = []
        self.changed = asyncio.Event()
        self._gen = stream.frames(rig.user, rig.chat, 0)
        self._task = asyncio.create_task(self._read())

    async def _read(self) -> None:
        async for frame in self._gen:
            if frame["event"] == "state":
                self.seen.append(json.loads(frame["data"]).get("place"))
                self.changed.set()

    async def until(self, want, timeout: float = 5.0) -> dict:
        """The first place seen from now on (or the last one) that ``want``s."""
        async def wait() -> dict:
            while True:
                if self.seen and want(self.seen[-1]):
                    return self.seen[-1]
                self.changed.clear()
                await self.changed.wait()

        try:
            return await asyncio.wait_for(wait(), timeout)
        except asyncio.TimeoutError:
            raise AssertionError(f"not seen in {timeout} s; the last: {self.seen[-1:]}") from None

    async def quiet(self, seconds: float = 0.5) -> int:
        """How many frames came in ``seconds``."""
        before = len(self.seen)
        await asyncio.sleep(seconds)
        return len(self.seen) - before

    async def close(self) -> None:
        self._task.cancel()
        await asyncio.gather(self._task, return_exceptions=True)
        await self._gen.aclose()


@pytest.fixture
async def watching(rig):
    views: list[Watching] = []

    def open_view() -> Watching:
        views.append(Watching(rig))
        return views[-1]

    yield open_view
    for view in views:
        await view.close()


# ── the fields ───────────────────────────────────────────────────────────


async def test_a_chat_of_an_agent_has_no_place_field(make_agent):
    from app.models.chat_record import Chat
    from app.utils import utcnow

    agent = await make_agent(name="Omp", slug=f"omp-{uuid.uuid4().hex[:6]}", harness="omp")
    async with _db() as s:
        chat = Chat(title="t", harness="omp", legacy_agent_id=agent.id, core_since=utcnow(), next_seq=1,
                    pinned=False, agent_default=False)
        s.add(chat)
        await s.commit()
        assert "place" not in await read.state_of(s, chat, None)
        assert "place" not in await read.state_of_new(s, agent, None)
        assert (await read.state_of_new(s, agent, None, place=True))["place"] == chat_place.NEW_PLACE


async def test_a_new_place_says_new_then_on_and_a_turned_off_one_off(rig):
    assert await _place(rig) == {"state": "new", "waiting": 0, "full": None, "working": None, "disk": None,
                                 "github": False, "renewedAt": None, "installing": None}
    await _on(rig)
    assert (await _place(rig))["state"] == "on"
    await rig.manager.turn_off(rig.place, operator=True)
    assert (await _place(rig))["state"] == "off", "started once: no longer new"


async def test_a_place_that_is_gone_or_switched_off(rig, monkeypatch):
    monkeypatch.setattr(settings, "places_per_chat", False)
    assert (await _place(rig))["state"] == "disabled"
    monkeypatch.setattr(settings, "places_per_chat", True)
    async with _db() as s:
        from sqlalchemy import update

        from app.models.chat_record import Chat

        await s.exec(update(Chat).where(Chat.id == rig.chat.id).values(place_id=None))  # type: ignore[call-overload]
        await s.delete(await s.get(ChatPlace, rig.place))
        await s.commit()
        await s.exec(update(Chat).where(Chat.id == rig.chat.id).values(place_id=rig.place))  # type: ignore[call-overload]
        await s.commit()
    assert (await _place(rig))["state"] == "gone"


async def test_what_waits_for_a_free_computer_is_counted_with_the_computers_at_work(rig):
    others = [ChatPlace(state=s) for s in ("on", "on", "starting", "off", "failed")]
    async with _db() as s:
        s.add_all(others)
        await s.commit()
    await _waiting(rig, str(uuid.uuid4()))
    assert (await _place(rig))["waiting"] == 1
    view = await _place(rig)
    assert (view["full"], view["working"]) == (False, 3), "three hold a slot, the limit is not reached"
    full = places.PLACE_LIMIT
    places.PLACE_LIMIT = 3
    try:
        assert (await _place(rig))["full"] is True
    finally:
        places.PLACE_LIMIT = full


async def test_the_view_says_disk_low_only_while_it_waits_and_the_place_is_new_off_or_failed(rig):
    rig.manager._disk = lambda _path: place_disk.HOST_LOW
    assert (await _place(rig))["disk"] is None, "nothing waits"
    mid = str(uuid.uuid4())
    r = await rig.send(mid=mid)
    assert r.status_code == 200, r.text
    view = await _place(rig)
    assert (view["state"], view["disk"]) == ("new", "low")
    assert (view["full"], view["working"]) == (False, 0), "full is reported as it is"
    full = places.PLACE_LIMIT
    places.PLACE_LIMIT = 0
    try:
        view = await _place(rig)
        assert (view["disk"], view["full"], view["working"]) == ("low", True, 0)
    finally:
        places.PLACE_LIMIT = full
    for state in ("on", "paused", "starting"):
        await rig.manager._set(rig.place, state=state)
        view = await _place(rig)
        assert (view["disk"], view["full"], view["working"]) == (None, None, None), state
    for state in ("off", "failed"):
        await rig.manager._set(rig.place, state=state)
        assert (await _place(rig))["disk"] == "low", state
    rig.manager._disk = lambda _path: place_disk.UNKNOWN
    assert (await _place(rig))["disk"] == "unknown", "it waits for that too"
    rig.manager._disk = lambda _path: None
    assert (await _place(rig))["disk"] is None, "room again"


async def test_no_count_while_nothing_waits_or_the_place_is_on(rig):
    await _on(rig)
    view = await _place(rig)
    assert (view["waiting"], view["full"], view["working"]) == (0, None, None)


async def test_the_view_never_asks_its_daemon_or_docker(rig):
    await _on(rig)
    await rig.manager.turn_off(rig.place, operator=True)
    asked = len(rig.docker.calls)
    rig.daemon.down = {"state", "prompt"}
    await _place(rig)
    assert len(rig.docker.calls) == asked


async def test_a_container_made_new_is_said_with_its_time(rig):
    await _on(rig)
    assert (await _place(rig))["renewedAt"] is None, "its first start made nothing new"
    await rig.manager.turn_off(rig.place, operator=True)
    del rig.docker.containers[rig.manager.name(rig.place)]  # gone, and its programs with it
    rig.clock.forward(60)
    r = await rig.send()
    assert r.status_code == 200, r.text
    at = (await _place(rig))["renewedAt"]
    assert at is not None and at.startswith(rig.clock().isoformat()[:16])
    await rig.manager.turn_off(rig.place, operator=True)
    await rig.send()
    assert (await _place(rig))["renewedAt"] == at, "a start from off keeps its programs: the fact stays"


async def test_programs_that_went_are_said_even_if_the_start_failed_first(rig, monkeypatch):
    """The container was made new, then nothing answered. The next start finds
    it as it should be: only the failed one knew that the programs went."""
    await _on(rig)
    await rig.manager.turn_off(rig.place, operator=True)
    del rig.docker.containers[rig.manager.name(rig.place)]
    with monkeypatch.context() as m:
        async def silent(*_a, **_k):
            return False
        m.setattr(rig.manager, "_ready", silent)
        assert (await rig.manager.ensure_on(rig.place)).reason == "not_ready"
    assert (await rig.manager.ensure_on(rig.place)).status == "ready"
    assert (await _place(rig))["renewedAt"] is not None


async def test_a_renewal_by_the_round_or_the_switch_is_said_too(rig):
    await _on(rig)
    assert (await rig.manager.set_github(rig.place, True)).status in ("done", "ready")
    view = await _place(rig)
    assert view["renewedAt"] is not None and view["github"] is True


async def test_an_install_is_said_while_it_runs(rig):
    await _on(rig)
    status = await rig.manager.installs.start(rig.place, ["jq"])
    await asyncio.wait_for(rig.install.started.wait(), 5)
    assert (await _place(rig))["installing"] == {"since": status["startedAt"]}
    rig.install.finish()
    await asyncio.wait([*rig.manager.installs._tasks], timeout=5)
    assert (await _place(rig))["installing"] is None


async def test_an_install_a_dead_backend_left_is_said_until_it_is_ended(rig, monkeypatch):
    """Its process still changes the place until MC's round ends it. The view
    only reads the note: it takes no lock (a lock would refuse a real install
    for a moment) and writes nothing."""
    await _on(rig)
    note = {"state": place_install.RUNNING, "packages": ["jq"], "startedAt": rig.clock().isoformat()}
    await rig.manager.installs._store(rig.place, note)
    with monkeypatch.context() as m:
        m.setattr(rig.manager._locks, "install", None)
        assert (await _place(rig))["installing"] == {"since": note["startedAt"]}
    told = []

    async def tell(chats):
        told.append(chats)

    monkeypatch.setattr(rig.manager, "_tell", tell)
    assert await rig.manager.installs.running(rig.place) is False
    assert (await _place(rig))["installing"] is None and told and told[0]


async def test_an_install_that_went_down_with_its_container_is_not_said_after_the_next_start(rig):
    """The backend and the container died in the middle of it. A container
    that has just started runs no install, whatever the note says."""
    await _on(rig)
    await rig.manager.installs._store(rig.place, {"state": place_install.RUNNING, "packages": ["jq"],
                                                  "startedAt": rig.clock().isoformat()})
    await rig.manager._stop(rig.place)
    await rig.manager._set(rig.place, state="off")
    assert (await rig.manager.ensure_on(rig.place)).status == "ready"
    view = await _place(rig)
    assert view["state"] == "on" and view["installing"] is None


async def test_a_note_past_the_time_limit_says_nothing(rig):
    await _on(rig)
    await rig.manager.installs._store(rig.place, {"state": place_install.RUNNING, "packages": ["jq"],
                                                  "startedAt": rig.clock().isoformat()})
    rig.clock.forward(place_install.INSTALL_LIMIT_S)
    assert (await _place(rig))["installing"] is not None, "it may still run"
    rig.clock.forward(place_install.NOTE_GRACE_S + 1)
    assert (await _place(rig))["installing"] is None


# ── an open view hears it ────────────────────────────────────────────────
# The three ``hears_*`` run with a view open while the place is written to:
# on Postgres only (``test_chat_place_view_postgres.py``). In the SQLite run
# every session shares one connection (``StaticPool``), so a stream's read can
# end the transaction of a write it overlaps, which never happens in MC. What
# wakes the view is proven here too, at the wake-up itself.


def _only_by_wake_ups(monkeypatch) -> None:
    """The stream looks by itself only after a minute: what it shows sooner
    came by a wake-up."""
    monkeypatch.setattr(settings, "sse_ping_interval", 60)
    monkeypatch.setattr(stream, "UNHEARD_S", 60)


async def hears_starting_on_paused_and_off(rig, watching, monkeypatch):
    _only_by_wake_ups(monkeypatch)
    release = asyncio.Event()
    ready = rig.manager._ready

    async def held(place_id):
        await release.wait()
        return await ready(place_id)

    rig.manager._ready = held
    view = watching()
    await view.until(lambda p: p["state"] == "new")
    sending = asyncio.create_task(rig.send())
    await view.until(lambda p: p["state"] == "starting")
    release.set()
    assert (await sending).status_code == 200
    await view.until(lambda p: p["state"] == "on")
    await rig.redis.delete(rig.manager._watch_key(rig.place))  # nobody else looks
    rig.clock.forward(places.QUIET_PAUSE_S + 1)
    await rig.manager.quiet_tick()
    assert (await row(rig.place)).state == "paused"
    await view.until(lambda p: p["state"] == "paused")
    await rig.manager.turn_off(rig.place, operator=True)
    await view.until(lambda p: p["state"] == "off")


async def hears_a_failed_start_and_an_install(rig, watching, monkeypatch):
    _only_by_wake_ups(monkeypatch)
    await _on(rig)
    view = watching()
    await view.until(lambda p: p["state"] == "on")
    await rig.manager.installs.start(rig.place, ["jq"])
    await view.until(lambda p: p["installing"] is not None)
    await asyncio.wait_for(rig.install.started.wait(), 5)  # its exec runs: it can be finished
    await view.quiet(0.5)  # every look its start woke has been made
    rig.install.finish()
    await view.until(lambda p: p["installing"] is None)
    await rig.manager._failed(rig.place, "not_ready")
    await view.until(lambda p: p["state"] == "failed")


async def test_only_what_the_view_shows_wakes_it(rig, monkeypatch):
    woken: list[uuid.UUID] = []

    async def publish(chat_ids):
        woken.extend(chat_ids)

    monkeypatch.setattr(signal, "_publish", publish)
    await rig.manager._set(rig.place, last_used_at=rig.clock())
    await rig.manager._set(rig.place, state="off")  # it is off already
    await asyncio.sleep(0)
    assert woken == [], "the quiet clock's tick and a write of the same state wake nobody"
    for values in ({"state": "starting"}, {"github": True}, {"renewed_at": rig.clock()}):
        await rig.manager._set(rig.place, **values)
        await asyncio.sleep(0)
        assert woken == [rig.chat.id], values
        woken.clear()


async def test_the_reserve_and_the_crash_path_wake_it(rig, monkeypatch):
    """Each write of the state wakes the chat, with the state it wrote."""
    woken: list[tuple[uuid.UUID, str]] = []
    wake = places._wake

    async def noted(s, place_id):
        await wake(s, place_id)
        chats = set(s.info.get("chat_core_changed", ()))

        @event.listens_for(s.sync_session, "after_commit", once=True)
        def committed(session):  # the state this commit wrote
            place = next(o for o in session.identity_map.values() if isinstance(o, ChatPlace) and o.id == place_id)
            woken.extend((chat_id, place.state) for chat_id in chats)

    monkeypatch.setattr(places, "_wake", noted)
    await _on(rig)
    assert [s for _, s in woken] == ["starting", "on"], "the reserve, then the start"
    woken.clear()
    rig.docker.containers[rig.manager.name(rig.place)]["State"]["Status"] = "exited"  # it ended by itself
    await rig.manager.reconcile()
    assert [s for _, s in woken] == ["starting", "off"], woken
    assert {c for c, _ in woken} == {rig.chat.id}


async def hears_the_count_at_the_next_look_and_its_own_start(rig, watching, monkeypatch):
    monkeypatch.setattr(settings, "sse_ping_interval", 0.2)
    await _waiting(rig, str(uuid.uuid4()))
    view = watching()
    first = await view.until(lambda p: p["waiting"] == 1)
    async with _db() as s:
        s.add(ChatPlace(state="on"))  # another chat's computer starts
        await s.commit()
    await view.until(lambda p: p["working"] == first["working"] + 1, timeout=2)
    await rig.manager.hand_over_waiting()
    await view.until(lambda p: p["state"] == "on" and p["waiting"] == 0 and p["full"] is None)


async def test_every_failed_says_why_in_one_line_with_its_place(rig, caplog):
    """The row keeps no reason: the log line with the place id does."""
    import logging

    await _on(rig)
    rig.docker.containers[rig.manager.name(rig.place)]["NetworkSettings"]["Networks"]["bridge"] = {}
    with caplog.at_level(logging.WARNING, logger=places.logger.name):
        await rig.manager.reconcile()
    assert (await row(rig.place)).state == "failed"
    said = [r.getMessage() for r in caplog.records if r.getMessage().startswith("place_failed ")]
    assert said and f"place={rig.place}" in said[0] and "reason=outside_check:" in said[0], said


async def test_an_install_wakes_the_view_when_it_begins_and_ends(rig, monkeypatch):
    """Not left to the stream's own looks (a message that waits makes it look
    every few seconds anyway)."""
    woken: list[uuid.UUID] = []

    async def publish(chat_ids):
        woken.extend(chat_ids)

    await _on(rig)
    monkeypatch.setattr(signal, "_publish", publish)
    await rig.manager.installs.start(rig.place, ["jq"])
    await asyncio.wait_for(rig.install.started.wait(), 5)
    await asyncio.sleep(0)
    assert woken == [rig.chat.id], "it began"
    rig.install.finish()
    await asyncio.wait([*rig.manager.installs._tasks], timeout=5)
    await asyncio.sleep(0)
    assert woken == [rig.chat.id, rig.chat.id], "it ended"


async def test_an_install_is_said_only_while_the_place_is_on(rig):
    await _on(rig)
    async with rig.manager._locks.install(rig.place):
        await rig.manager.installs._store(rig.place, {"state": place_install.RUNNING, "packages": ["jq"],
                                                      "startedAt": rig.clock().isoformat()})
        assert (await _place(rig))["installing"] is not None
        await rig.manager._set(rig.place, state="paused")
        assert (await _place(rig))["installing"] is None
