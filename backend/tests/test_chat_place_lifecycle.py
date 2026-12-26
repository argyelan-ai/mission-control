"""ADR-121, P6 step 4: the life of a chat's own place around its chat. The
open live stream holds the place's watch lease and wakes nothing; deleting
the chat turns its place off and keeps its files, and the purge takes the
place with everything of it, finished by MC's round when it broke off. The
real place manager runs against the stand-ins of ``place_fakes``."""
from __future__ import annotations

import asyncio
import uuid
from datetime import timedelta

import fakeredis.aioredis
import pytest
from sqlmodel import select

from app.config import settings
from app.models.chat_place import ChatPlace
from app.models.chat_record import Chat, ChatSession
from app.models.reference_file import ReferenceFile
from app.services import chat_messages, chat_record, place_tokens, places
from app.services.chat_core import stream
from app.utils import utcnow
from tests.place_fakes import row
from tests.test_chat_core_write import _db
from tests.test_chat_place_send import _row, _stored_with, make_rig


@pytest.fixture
async def redis():
    r = fakeredis.aioredis.FakeRedis(decode_responses=True)
    yield r
    await r.aclose()


@pytest.fixture
async def rig(tmp_path, monkeypatch, make_agent, client, redis):
    monkeypatch.setattr(settings, "chat_media_root", str(tmp_path / "media"), raising=False)
    rig = await make_rig(tmp_path, monkeypatch, make_agent, client, redis=redis)
    rig.redis = redis
    return rig


async def _on(rig) -> None:
    r = await rig.send()
    assert r.status_code == 200, r.text
    assert (await row(rig.place)).state == "on"


async def _look(rig) -> None:
    """What the open stream does at its start and at every ping."""
    source = stream._LiveSource(rig.chat.id)
    await source.keep(rig.user)
    await source.close()


def _woken(rig) -> list[list[str]]:
    return [c for c in rig.docker.calls if c[0] in ("run", "start", "unpause")]


# ── the open stream holds the watch lease ────────────────────────────────


async def test_an_open_stream_keeps_its_place_from_the_quiet_clock(rig):
    await _on(rig)
    await _look(rig)
    rig.clock.forward(places.QUIET_PAUSE_S + 1)
    await rig.manager.quiet_tick()
    assert (await row(rig.place)).state == "on", "watched: not paused"
    await rig.redis.flushall()  # the stream ended, its lease ran out
    rig.clock.forward(places.QUIET_PAUSE_S + 1)
    await rig.manager.quiet_tick()
    assert (await row(rig.place)).state == "paused"


async def test_the_stream_of_an_archived_place_chat_holds_no_place(rig):
    await _on(rig)
    async with _db() as s:
        chat = await s.get(Chat, rig.chat.id)
        chat.archived_at = utcnow()
        s.add(chat)
        await s.commit()
    await _look(rig)
    assert not await rig.manager.watched(rig.place), "an archived chat holds no place"


async def test_a_watched_paused_place_is_never_turned_off(rig):
    await _on(rig)
    rig.clock.forward(places.QUIET_PAUSE_S + 1)
    await rig.manager.quiet_tick()
    assert (await row(rig.place)).state == "paused"
    rig.clock.forward(places.QUIET_OFF_S + 1)
    await _look(rig)
    await rig.manager.quiet_tick()
    assert (await row(rig.place)).state == "paused"


async def test_looking_wakes_nothing(rig):
    await _look(rig)  # never started
    assert (await row(rig.place)).state == "off" and rig.docker.calls == []
    await rig.redis.flushall()
    await _on(rig)
    rig.clock.forward(places.QUIET_PAUSE_S + 1)
    await rig.manager.quiet_tick()
    before = len(_woken(rig))
    await _look(rig)
    assert (await row(rig.place)).state == "paused" and len(_woken(rig)) == before
    assert await rig.manager.watched(rig.place)


async def test_the_stream_never_waits_for_the_places_lock(rig):
    """A stream must not stand still behind a start: it renews at the next look."""
    async with rig.manager._locks.place(rig.place, wait=True):
        await asyncio.wait_for(_look(rig), 2)
        assert not await rig.manager.watched(rig.place)
    await _look(rig)
    assert await rig.manager.watched(rig.place)


async def test_a_look_missed_leaves_the_lease_standing():
    """It renews at every ping: one ping missed, and the lease still lasts."""
    assert 2 * settings.sse_ping_interval < places.WATCH_S


async def test_a_deleted_chat_and_places_switched_off_hold_no_lease(rig, monkeypatch):
    monkeypatch.setattr(settings, "places_per_chat", False)
    await _look(rig)
    assert not await rig.manager.watched(rig.place)
    monkeypatch.setattr(settings, "places_per_chat", True)
    async with _db() as s:
        chat = await s.get(Chat, rig.chat.id)
        chat.deleted_at = utcnow()
        s.add(chat)
        await s.commit()
    await _look(rig)
    assert not await rig.manager.watched(rig.place)


# ── delete: the place goes off, its files stay ───────────────────────────


async def _file_of_the_place(rig) -> ReferenceFile:
    async with _db() as s:
        ref = ReferenceFile(place_id=rig.place, original_name="notes.txt", rel_path=f"{uuid.uuid4().hex}.txt",
                            mime="text/plain", size=5, uploaded_by="place")
        s.add(ref)
        await s.commit()
    return ref


async def test_deleting_the_chat_turns_its_place_off_and_keeps_its_files(rig):
    await _on(rig)
    work = rig.manager.folder(rig.place) / "work" / "kept.txt"
    work.write_text("mine")
    ref = await _file_of_the_place(rig)
    waiting = str(uuid.uuid4())
    await _stored_with(rig, waiting)
    r = await rig.client.delete(rig.url, headers=rig.auth)
    assert r.status_code == 200, r.text
    assert (await row(rig.place)).state == "off"
    assert rig.docker.status(rig.manager.name(rig.place)) == "exited", "stopped, never removed"
    assert work.read_text() == "mine"
    async with _db() as s:
        assert await s.get(ReferenceFile, ref.id) is not None
        assert await place_tokens.token_of(s, rig.place)
    stored = await _row(rig.chat.id, waiting)
    assert (stored.state, stored.reason) == ("lost", "place_off"), "never goes out by itself after a restore"
    # Restored, it goes on where it was: the next message starts its place.
    back = await rig.client.post(f"{rig.url}/restore", headers=rig.auth)
    assert back.status_code == 200, back.text
    mid = str(uuid.uuid4())
    sent = await rig.send("again", mid)
    assert sent.status_code == 200 and sent.json()["delivery"]["state"] == "queued", sent.text
    assert (await row(rig.place)).state == "on" and rig.daemon.prompts(waiting) == []


async def test_deleting_during_a_turn_stops_it_and_the_round_turns_it_off(rig):
    await _on(rig)
    name = rig.manager.name(rig.place)
    rig.states.states[name] = {"ok": True, "busy": True}  # the turn takes a moment to end
    r = await rig.client.delete(rig.url, headers=rig.auth)
    assert r.status_code == 200, r.text
    ops = [op for op, _ in rig.daemon.ops]
    assert "queue_clear" in ops and "cancel" in ops
    assert (await row(rig.place)).state == "on", "a running turn is never stopped by docker"
    await rig.manager.settle_chats()
    assert (await row(rig.place)).state == "on"
    rig.states.states.pop(name)  # it ended
    await rig.manager.settle_chats()
    assert (await row(rig.place)).state == "off"


async def test_a_delete_while_another_holds_the_place_is_finished_by_the_round(rig):
    await _on(rig)
    async with rig.manager._locks.place(rig.place, wait=True):
        r = await asyncio.wait_for(rig.client.delete(rig.url, headers=rig.auth), 5)
        assert r.status_code == 200, r.text
        assert (await row(rig.place)).state == "on"
    await rig.manager.settle_chats()
    assert (await row(rig.place)).state == "off"


async def _deleted_while_held(rig) -> None:
    """Deleted while another holds the place: it stays on for the round."""
    async with rig.manager._locks.place(rig.place, wait=True):
        r = await asyncio.wait_for(rig.client.delete(rig.url, headers=rig.auth), 5)
        assert r.status_code == 200, r.text
    assert (await row(rig.place)).state == "on"


async def test_a_chat_restored_and_written_to_after_the_rounds_list_keeps_its_turn(rig, monkeypatch):
    await _on(rig)
    await _deleted_while_held(rig)
    real, mid = chat_messages.end_place_of_deleted, str(uuid.uuid4())

    async def restored_first(chat):
        back = await rig.client.post(f"{rig.url}/restore", headers=rig.auth)
        assert back.status_code == 200, back.text
        sent = await rig.send("after the restore", mid)
        assert sent.status_code == 200 and sent.json()["delivery"]["state"] == "queued", sent.text
        return await real(chat)

    monkeypatch.setattr(chat_messages, "end_place_of_deleted", restored_first)
    await rig.manager.settle_chats()
    assert [op for op, _ in rig.daemon.ops if op in ("queue_clear", "cancel")] == [], "its turn goes on"
    assert (await _row(rig.chat.id, mid)).state == "queued"
    assert (await row(rig.place)).state == "on"


async def test_a_chat_restored_under_the_places_lock_loses_only_what_came_before_its_delete(rig, monkeypatch):
    """Restored in the very moment its end asks (a restore takes no place
    lock): what MC took after the delete stays, and the place stays on."""
    await _on(rig)
    older = str(uuid.uuid4())
    await _stored_with(rig, older)
    await _deleted_while_held(rig)
    real, newer = chat_messages._deleted_at, str(uuid.uuid4())
    asked = []

    async def restored_meanwhile(chat_id):
        at = await real(chat_id)
        if not asked:
            asked.append(at)
            async with _db() as s:
                await chat_record.restore_chat(s, await s.get(Chat, chat_id))
                await s.commit()
            await _stored_with(rig, newer)
        return at

    monkeypatch.setattr(chat_messages, "_deleted_at", restored_meanwhile)
    await rig.manager.settle_chats()
    assert asked and asked[0] is not None
    gone = await _row(rig.chat.id, older)
    assert (gone.state, gone.reason) == ("lost", "place_off"), "taken before the delete"
    assert (await _row(rig.chat.id, newer)).state is None, "taken after it: it stays"
    assert (await row(rig.place)).state == "on", "restored: the turn off asks again and keeps it"


async def _deleted_in_the_db(rig) -> Chat:
    async with _db() as s:
        chat = await s.get(Chat, rig.chat.id)
        await chat_record.delete_chat(s, chat)
        await s.commit()
        return chat


async def test_with_places_off_a_chat_restored_before_its_end_loses_nothing(rig, monkeypatch):
    waiting = str(uuid.uuid4())
    await _stored_with(rig, waiting)
    chat = await _deleted_in_the_db(rig)
    async with _db() as s:
        await chat_record.restore_chat(s, await s.get(Chat, chat.id))
        await s.commit()
    monkeypatch.setattr(settings, "places_per_chat", False)
    assert await chat_messages.end_place_of_deleted(chat) is True
    assert (await _row(rig.chat.id, waiting)).state is None


async def test_with_places_off_a_chat_restored_in_the_moment_keeps_what_came_after(rig, monkeypatch):
    older, newer = str(uuid.uuid4()), str(uuid.uuid4())
    await _stored_with(rig, older)
    chat = await _deleted_in_the_db(rig)
    real = chat_messages._deleted_at

    async def restored_meanwhile(chat_id):
        at = await real(chat_id)
        async with _db() as s:
            await chat_record.restore_chat(s, await s.get(Chat, chat_id))
            await s.commit()
        await _stored_with(rig, newer)
        return at

    monkeypatch.setattr(chat_messages, "_deleted_at", restored_meanwhile)
    monkeypatch.setattr(settings, "places_per_chat", False)
    await chat_messages.end_place_of_deleted(chat)
    assert ((await _row(rig.chat.id, older)).state, (await _row(rig.chat.id, older)).reason) == ("lost", "place_off")
    assert (await _row(rig.chat.id, newer)).state is None


async def test_a_delete_with_places_switched_off_loses_what_waits(rig, monkeypatch):
    waiting = str(uuid.uuid4())
    await _stored_with(rig, waiting)
    monkeypatch.setattr(settings, "places_per_chat", False)
    r = await rig.client.delete(rig.url, headers=rig.auth)
    assert r.status_code == 200, r.text
    assert ((await _row(rig.chat.id, waiting)).state, (await _row(rig.chat.id, waiting)).reason) == ("lost", "place_off")


async def test_a_delete_never_waits_to_turn_the_place_off(rig, monkeypatch):
    """A delete must not stand still behind a start: MC's round goes on."""
    await _on(rig)
    asked = []
    real = rig.manager.turn_off

    async def turn_off(place_id, **kw):
        asked.append(kw)
        return await real(place_id, **kw)

    monkeypatch.setattr(rig.manager, "turn_off", turn_off)
    r = await rig.client.delete(rig.url, headers=rig.auth)
    assert r.status_code == 200, r.text
    assert [(kw["operator"], kw["wait"]) for kw in asked] == [(True, False)]
    assert asked[0]["unless"] is not None, "it asks again under the place's lock"


async def test_the_round_asks_only_for_places_that_still_hold_memory(rig, monkeypatch):
    await _on(rig)
    await _deleted(rig)
    assert (await row(rig.place)).state == "off"
    ended = []
    async def end(chat):
        ended.append(chat.id)

    monkeypatch.setattr(chat_messages, "end_place_of_deleted", end)
    await rig.manager.settle_chats()
    assert ended == []


async def test_the_round_leaves_the_places_of_live_chats_alone(rig):
    await _on(rig)
    await rig.manager.settle_chats()
    assert (await row(rig.place)).state == "on"


# ── purge: the place goes with everything of it ──────────────────────────


async def _deleted(rig) -> None:
    r = await rig.client.delete(rig.url, headers=rig.auth)
    assert r.status_code == 200, r.text


def _pictures(rig):
    folder = rig.tmp / "media" / str(rig.place)
    folder.mkdir(parents=True)
    (folder / "a.png").write_bytes(b"x")
    return folder


async def _made_long_ago(rig) -> None:
    """Older than any create: the round may take it once no chat names it."""
    async with _db() as s:
        place = await s.get(ChatPlace, rig.place)
        place.created_at = utcnow() - chat_messages.ORPHAN_AFTER - timedelta(minutes=1)
        s.add(place)
        await s.commit()


async def _gone(rig) -> None:
    async with _db() as s:
        assert await s.get(ChatPlace, rig.place) is None
        assert await place_tokens.token_of(s, rig.place) is None
        assert (await s.exec(select(ReferenceFile).where(ReferenceFile.place_id == rig.place))).first() is None
    assert rig.manager.name(rig.place) not in rig.docker.containers
    assert not (rig.manager.folder(rig.place) / "omp").exists()


@pytest.fixture
def tmp(rig, tmp_path):
    rig.tmp = tmp_path
    return tmp_path


async def test_a_purge_takes_the_place_with_everything_of_it(rig, tmp):
    await _on(rig)
    work = rig.manager.folder(rig.place) / "work" / "kept.txt"
    work.write_text("mine")
    await _file_of_the_place(rig)
    pictures = _pictures(rig)
    await _deleted(rig)
    r = await rig.client.delete(f"{rig.url}?purge=true", headers=rig.auth)
    assert r.status_code == 200 and r.json()["purged"] is True, r.text
    await _gone(rig)
    assert not pictures.exists()
    assert work.read_text() == "mine", "the work folder is the cleanup's, which asks first (P7)"


async def test_a_purge_that_broke_off_is_finished_by_the_round(rig, tmp):
    await _on(rig)
    await _made_long_ago(rig)
    pictures = _pictures(rig)
    await _deleted(rig)
    rig.docker.drained = True  # an update of MC: Docker waits
    r = await rig.client.delete(f"{rig.url}?purge=true", headers=rig.auth)
    assert r.status_code == 200 and r.json()["purged"] is True, r.text
    assert (await row(rig.place)) is not None and pictures.exists(), "nothing went half"
    await rig.manager.settle_chats()
    assert (await row(rig.place)) is not None
    rig.docker.drained = False
    await rig.manager.settle_chats()
    await _gone(rig)
    assert not pictures.exists()


async def test_a_purged_chat_kept_as_a_tombstone_lets_its_place_go_in_the_round(rig, tmp):
    await _on(rig)
    async with _db() as s:
        chat = await s.get(Chat, rig.chat.id)
        chat.native_session_id = str(uuid.uuid4())  # it stays, without title and events
        s.add(chat)
        await s.commit()
    await _deleted(rig)
    rig.docker.drained = True
    r = await rig.client.delete(f"{rig.url}?purge=true", headers=rig.auth)
    assert r.status_code == 200, r.text
    async with _db() as s:
        assert (await s.get(Chat, rig.chat.id)).purged_at is not None
    rig.docker.drained = False
    await rig.manager.settle_chats()
    await _gone(rig)


async def test_a_delete_that_breaks_off_on_the_disk_keeps_its_row_for_the_round(rig, tmp, monkeypatch):
    """The row goes last: what is left is found again."""
    await _on(rig)
    await _made_long_ago(rig)
    pictures = _pictures(rig)
    remove = places._remove_tree
    broke = []

    def once(path):
        if not broke:
            broke.append(path)
            raise OSError("the disk said no")
        remove(path)

    await _deleted(rig)
    monkeypatch.setattr(places, "_remove_tree", once)
    r = await rig.client.delete(f"{rig.url}?purge=true", headers=rig.auth)
    assert r.status_code == 200, r.text
    assert broke and (await row(rig.place)) is not None
    await rig.manager.settle_chats()
    await _gone(rig)
    assert not pictures.exists()


async def test_the_workers_loop_runs_the_round(rig, monkeypatch):
    ran = []
    for step in ("reconcile", "quiet_tick", "hand_over_waiting", "settle_chats", "follow_switches"):
        async def record(step=step):
            ran.append(step)
        monkeypatch.setattr(rig.manager, step, record)

    async def stop(_seconds):
        raise asyncio.CancelledError

    monkeypatch.setattr(places.asyncio, "sleep", stop)
    with pytest.raises(asyncio.CancelledError):
        await rig.manager.run_forever(60)
    assert "settle_chats" in ran and "follow_switches" in ran


async def test_a_place_no_chat_names_any_more_goes_in_the_round(rig, tmp):
    """The purge dropped the chat entirely and MC stopped before the place went."""
    await _on(rig)
    await _made_long_ago(rig)
    async with _db() as s:
        await s.delete(await s.get(Chat, rig.chat.id))
        await s.commit()
    await rig.manager.settle_chats()
    await _gone(rig)


async def test_the_purge_after_thirty_days_takes_the_place_too(rig, tmp):
    await _on(rig)
    async with _db() as s:
        chat = await s.get(Chat, rig.chat.id)
        chat.deleted_at = utcnow() - timedelta(days=chat_record.PURGE_AFTER_DAYS + 1)
        s.add(chat)
        await s.commit()
    async with _db() as s:
        assert await chat_record.purge_expired(s) == 1
    await _gone(rig)


async def test_deleting_a_place_twice_is_the_same(rig, tmp):
    await _on(rig)
    await _deleted(rig)
    async with _db() as s:
        await chat_record.purge_chat(s, await s.get(Chat, rig.chat.id))
        await s.commit()
    assert await chat_messages.delete_place(rig.place)
    assert await chat_messages.delete_place(rig.place)
    await _gone(rig)


async def test_a_place_whose_chat_is_not_purged_never_goes(rig, tmp):
    """Asked again under the place's lock: an older read, or a restore, says
    nothing about now."""
    await _on(rig)
    assert not await chat_messages.delete_place(rig.place)
    await _deleted(rig)
    assert not await chat_messages.delete_place(rig.place, orphan_after=chat_messages.ORPHAN_AFTER)
    assert (await row(rig.place)) is not None and rig.manager.name(rig.place) in rig.docker.containers


async def test_a_chat_that_names_the_place_meanwhile_keeps_its_row(rig, tmp, monkeypatch):
    """Asked again right before the row goes: a chat written while the
    container went keeps it (a later start makes the container again)."""
    await _on(rig)
    async with _db() as s:
        await s.delete(await s.get(Chat, rig.chat.id))
        await s.commit()
    await _made_long_ago(rig)
    removed = rig.manager._remove

    async def named_meanwhile(place_id):
        await removed(place_id)
        async with _db() as s:
            s.add(Chat(title="again", harness="omp", runtime_id=rig.runtime.id, place_id=place_id,
                       core_since=utcnow(), next_seq=1, pinned=False, agent_default=False))
            await s.commit()

    monkeypatch.setattr(rig.manager, "_remove", named_meanwhile)
    await rig.manager.settle_chats()
    assert (await row(rig.place)) is not None


async def test_a_young_place_no_chat_names_stays_for_the_round(rig, tmp):
    """What no chat names yet may be a create under way."""
    await _on(rig)
    async with _db() as s:
        await s.delete(await s.get(Chat, rig.chat.id))
        await s.commit()
    await rig.manager.settle_chats()
    assert (await row(rig.place)) is not None and rig.manager.name(rig.place) in rig.docker.containers
    await _made_long_ago(rig)
    await rig.manager.settle_chats()
    await _gone(rig)


async def test_a_chat_restored_while_the_thirty_day_purge_runs_keeps_its_place(rig, tmp, monkeypatch):
    await _on(rig)
    async with _db() as s:
        chat = await s.get(Chat, rig.chat.id)
        chat.deleted_at = utcnow() - timedelta(days=chat_record.PURGE_AFTER_DAYS + 1)
        s.add(chat)
        await s.commit()
    held, restored = chat_record._held, []

    async def restored_meanwhile(session, chat):
        if not restored:
            restored.append(True)
            async with _db() as other:
                await chat_record.restore_chat(other, await other.get(Chat, chat.id))
                await other.commit()
        return await held(session, chat)

    monkeypatch.setattr(chat_record, "_held", restored_meanwhile)
    async with _db() as s:
        assert await chat_record.purge_expired(s) == 0
    async with _db() as s:
        kept = await s.get(Chat, rig.chat.id)
        assert kept.deleted_at is None and kept.purged_at is None
    assert (await row(rig.place)) is not None


# ── a daemon that does not answer ────────────────────────────────────────


def _silent(rig, on: bool = True) -> None:
    """Its daemon stops answering MC, the container still runs."""
    name = rig.manager.name(rig.place)
    (rig.states.silent.add if on else rig.states.silent.discard)(name)
    rig.daemon.down = {"state", "prompt"} if on else set()


async def _ticks(rig, minutes: list[float]) -> None:
    for step in minutes:
        rig.clock.forward(step * 60)
        await rig.manager.quiet_tick()


async def test_a_silent_daemon_goes_off_after_ten_observed_minutes_even_watched(rig):
    await _on(rig)
    _silent(rig)
    await _look(rig)  # an open chat window
    await _ticks(rig, [0, 4, 4])
    assert (await row(rig.place)).state == "on", "three asks over 8 minutes: not yet"
    await _look(rig)
    await _ticks(rig, [3])
    assert (await row(rig.place)).state == "off", "neither the watcher nor the silence keeps it on"
    assert rig.manager.name(rig.place) in rig.docker.containers, "stopped, its programs stay"


async def test_a_mac_that_slept_for_an_hour_is_no_hour_of_silence(rig):
    await _on(rig)
    _silent(rig)
    await _ticks(rig, [0, 60, 1, 1])
    assert (await row(rig.place)).state == "on"
    await _ticks(rig, [4, 4])
    assert (await row(rig.place)).state == "off", "ten observed minutes after the sleep"


async def _on_again(rig) -> None:
    _silent(rig, False)
    await rig.manager.ensure_on(rig.place)
    assert (await row(rig.place)).state == "on"
    _silent(rig)


async def test_docker_that_does_not_answer_is_no_silent_daemon(rig, monkeypatch):
    await _on(rig)
    _silent(rig)

    async def no_docker(place_id):
        raise places._Fail("docker")

    monkeypatch.setattr(rig.manager, "_inspect", no_docker)
    await _ticks(rig, [0, 4, 4, 4, 4])
    assert (await row(rig.place)).state == "on"
    assert not await rig.redis.exists(rig.manager._silent_key(rig.place)), "nothing counted"


async def test_a_redis_that_does_not_answer_counts_nothing(rig, monkeypatch):
    await _on(rig)
    _silent(rig)

    async def no_redis():
        raise ConnectionError("no redis")

    monkeypatch.setattr(rig.manager, "_redis", no_redis)
    await _ticks(rig, [0, 4, 4, 4, 4])
    assert (await row(rig.place)).state == "on"


async def test_any_answer_clears_the_silence(rig):
    await _on(rig)
    _silent(rig)
    await _ticks(rig, [0, 4, 4])
    _silent(rig, False)
    await _ticks(rig, [1])  # it answered
    _silent(rig)
    await _ticks(rig, [1, 4])
    assert (await row(rig.place)).state == "on", "counted again from its answer"


async def test_an_unpause_or_a_start_clears_the_silence(rig):
    await _on(rig)
    _silent(rig)
    await _ticks(rig, [0, 4, 4])
    key = rig.manager._silent_key(rig.place)
    assert await rig.redis.exists(key)
    await rig.manager._set(rig.place, state="paused")
    rig.docker.containers[rig.manager.name(rig.place)]["State"]["Status"] = "paused"
    await rig.manager.ensure_on(rig.place)
    assert not await rig.redis.exists(key), "unpaused"
    await _ticks(rig, [4, 4])
    assert await rig.redis.exists(key)
    _silent(rig, False)
    await rig.manager.turn_off(rig.place, operator=True)
    await rig.manager.ensure_on(rig.place)
    assert not await rig.redis.exists(key), "started"


async def test_what_waits_heals_once_then_is_lost_and_nothing_starts_again(rig):
    """First silence: what waits with MC stays, MC's round starts the place
    and hands it over. Silent again while the same message still waits: it
    is lost (``place_silent``), and nothing starts the place again."""
    await _on(rig)
    _silent(rig)
    mid = str(uuid.uuid4())
    r = await rig.send(mid=mid)
    assert r.status_code == 200 and (await _row(rig.chat.id, mid)).state is None, r.text
    await _ticks(rig, [0, 4, 4, 4])
    assert (await row(rig.place)).state == "off"
    assert (await _row(rig.chat.id, mid)).state is None, "the first time it stays with MC"

    rig.states.silent.discard(rig.manager.name(rig.place))  # it comes up again, then hangs on the message
    starts = len(_woken(rig))
    await rig.manager.hand_over_waiting()
    assert len(_woken(rig)) == starts + 1 and (await row(rig.place)).state == "on", "healing: started again"
    assert (await _row(rig.chat.id, mid)).state is None, "its daemon did not take it"

    _silent(rig)
    await _ticks(rig, [0, 4, 4, 4])
    gone = await _row(rig.chat.id, mid)
    assert (gone.state, gone.reason) == ("lost", "place_silent")
    assert (await row(rig.place)).state == "off"
    for _ in range(3):
        await rig.manager.hand_over_waiting()
        await _ticks(rig, [4])
    assert len(_woken(rig)) == starts + 1, "no endless start again"


async def _silenced_once_and_started_again(rig) -> str:
    """A message waits through one silence that turned the place off; the
    round starts the place again and its daemon does not take it."""
    await _on(rig)
    _silent(rig)
    mid = str(uuid.uuid4())
    assert (await rig.send(mid=mid)).status_code == 200
    await _ticks(rig, [0, 4, 4, 4])
    assert (await row(rig.place)).state == "off"
    rig.states.silent.discard(rig.manager.name(rig.place))
    await rig.manager.hand_over_waiting()
    assert (await row(rig.place)).state == "on" and (await _row(rig.chat.id, mid)).state is None
    _silent(rig)
    return mid


async def test_a_second_silence_whose_turn_off_is_refused_loses_nothing_while_it_stays_on(rig, monkeypatch):
    """Lost only once the place is off: while it stays on it may answer again."""
    mid = await _silenced_once_and_started_again(rig)
    stop, refused = rig.manager._stop, []

    async def docker_says_no(place_id):
        if not refused:
            refused.append(place_id)
            return False
        return await stop(place_id)

    monkeypatch.setattr(rig.manager, "_stop", docker_says_no)
    await _ticks(rig, [0, 4, 4, 4])
    assert refused and (await row(rig.place)).state == "on"
    assert (await _row(rig.chat.id, mid)).state is None, "the place is still on"
    await _ticks(rig, [1])
    assert (await row(rig.place)).state == "off"
    gone = await _row(rig.chat.id, mid)
    assert (gone.state, gone.reason) == ("lost", "place_silent")


async def test_what_its_daemon_took_while_it_was_turned_off_is_never_lost(rig, monkeypatch):
    """Weighed once the place is off: only what still waits then."""
    mid = await _silenced_once_and_started_again(rig)
    stop = rig.manager._stop

    async def took_it_first(place_id):
        async with _db() as s:  # its turn began: the entry is in the chat
            session = ChatSession(chat_id=rig.chat.id, native_session_id="s1", harness="omp", runtime_id=rig.runtime.id)
            s.add(session)
            await s.flush()
            await chat_record.upsert_events(s, rig.chat.id, session.id, [(f"msg:{mid}", {
                "kind": "user", "uuid": mid, "ts": "2099-01-01T00:00:00Z", "text": "hi"})])
            await s.commit()
        return await stop(place_id)

    monkeypatch.setattr(rig.manager, "_stop", took_it_first)
    await _ticks(rig, [0, 4, 4, 4])
    assert (await row(rig.place)).state == "off"
    assert (await _row(rig.chat.id, mid)).state is None, "taken: not lost"


async def test_a_message_sent_again_is_a_new_try_for_the_silence(rig):
    """Taken by its daemon, its turn broke off, sent again: the same row, a
    new attempt. Its first silence after that heals once, as for any message."""
    mid = await _silenced_once_and_started_again(rig)
    async with _db() as s:  # what ``again`` makes of it: the same row, the next attempt
        sent = await chat_messages.find(s, rig.chat.id, mid)
        sent.attempt += 1
        s.add(sent)
        await s.commit()
    await _ticks(rig, [0, 4, 4, 4])
    assert (await row(rig.place)).state == "off"
    assert (await _row(rig.chat.id, mid)).state is None, "attempt 2 was never silenced"


async def test_a_silence_whose_turn_off_is_refused_promised_no_start_and_loses_nothing(rig, monkeypatch):
    """Silent, the turn off refused twice (Docker says no), then done:
    nothing is lost, the place is started once, and only then is it lost."""
    await _on(rig)
    _silent(rig)
    mid = str(uuid.uuid4())
    assert (await rig.send(mid=mid)).status_code == 200
    stop, refusals = rig.manager._stop, []

    async def docker_says_no(place_id):
        if len(refusals) < 2:
            refusals.append(place_id)
            return False
        return await stop(place_id)

    monkeypatch.setattr(rig.manager, "_stop", docker_says_no)
    await _ticks(rig, [0, 4, 4, 4])
    assert len(refusals) == 1 and (await row(rig.place)).state == "on"
    await _ticks(rig, [1])
    assert len(refusals) == 2 and (await row(rig.place)).state == "on"
    assert (await _row(rig.chat.id, mid)).state is None, "the place was never started again"
    assert not await rig.redis.exists(rig.manager._silenced_key(rig.place)), "a refused turn off counts no silence"
    await _ticks(rig, [1])
    assert (await row(rig.place)).state == "off"
    assert (await _row(rig.chat.id, mid)).state is None, "the first silence that turned it off: it stays"

    rig.states.silent.discard(rig.manager.name(rig.place))
    starts = len(_woken(rig))
    await rig.manager.hand_over_waiting()
    assert len(_woken(rig)) == starts + 1, "one start again"
    _silent(rig)
    await _ticks(rig, [0, 4, 4, 4])
    gone = await _row(rig.chat.id, mid)
    assert (gone.state, gone.reason) == ("lost", "place_silent")


async def test_what_waited_is_lost_only_once_the_place_was_started_again(rig, monkeypatch):
    """A start that MC could not note (Redis) is no start known: the next
    silence heals once more instead of losing."""
    await _on(rig)
    _silent(rig)
    mid = str(uuid.uuid4())
    assert (await rig.send(mid=mid)).status_code == 200
    await _ticks(rig, [0, 4, 4, 4])
    assert (await row(rig.place)).state == "off"

    async def not_noted(place_id):
        return None

    monkeypatch.setattr(rig.manager, "_was_started", not_noted)
    rig.states.silent.discard(rig.manager.name(rig.place))
    await rig.manager.hand_over_waiting()
    assert (await row(rig.place)).state == "on"
    _silent(rig)
    await _ticks(rig, [0, 4, 4, 4])
    assert (await row(rig.place)).state == "off"
    assert (await _row(rig.chat.id, mid)).state is None, "not known to have started: it heals once more"


async def test_a_message_its_daemon_took_in_between_is_not_lost_to_the_next_silence(rig):
    await _on(rig)
    _silent(rig)
    first = str(uuid.uuid4())
    assert (await rig.send(mid=first)).status_code == 200
    await _ticks(rig, [0, 4, 4, 4])
    assert (await row(rig.place)).state == "off"
    _silent(rig, False)
    await rig.manager.hand_over_waiting()
    assert (await _row(rig.chat.id, first)).state == "queued", "healed: its daemon took it"
    second = str(uuid.uuid4())
    _silent(rig)
    assert (await rig.send(mid=second)).status_code == 200
    await _ticks(rig, [0, 4, 4, 4])
    assert (await _row(rig.chat.id, first)).state == "queued"
    assert (await _row(rig.chat.id, second)).state is None, "new at this silence: it heals once too"
