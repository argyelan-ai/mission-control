"""ADR-121 §2, §5–§7, §11 (P5): the place manager against one small Docker,
a stand-in chat daemon and guard, an injected clock and Redis."""
from __future__ import annotations

import asyncio
import copy
import logging
import os
import stat

import fakeredis.aioredis
import pytest
from sqlmodel import select
from sqlmodel.ext.asyncio.session import AsyncSession

from app.egress_proxy.binding import PLACEHOLDER_TOKEN
from app.models.chat_place import ChatPlace
from app.models.chat_record import Chat
from app.services import place_disk, place_tokens, places
from app.services.place_template import Template, check_place_inspect, place_env
from app.services.secrets_helper import upsert_secret_by_key
from tests.conftest import test_engine
from tests.place_fakes import IMAGE, IMAGE_ID, MODEL_ID, _doc_from_run, build, make_place, make_runtime, row


@pytest.fixture
async def redis():
    r = fakeredis.aioredis.FakeRedis(decode_responses=True)
    yield r
    await r.aclose()


@pytest.fixture
async def rig(tmp_path, redis):
    manager, docker, daemon, guard, clock = build(tmp_path, redis=redis)
    runtime = await make_runtime()
    return manager, docker, daemon, guard, clock, runtime


async def _on(manager, runtime, n=1):
    ids = [await make_place(runtime) for _ in range(n)]
    for pid in ids:
        assert (await manager.ensure_on(pid)).status == "ready"
    return ids


async def test_first_start_makes_the_template_and_the_list_goes_first(rig):
    manager, docker, daemon, guard, clock, runtime = rig
    pid = await make_place(runtime)
    out = await manager.ensure_on(pid)
    assert out.status == "ready"
    r = await row(pid)
    assert r.state == "on" and r.image == IMAGE_ID and r.last_used_at is not None
    run = next(c for c in docker.calls if c[0] == "run")
    assert docker.calls.index(run) > 0 and guard.lists and [e.id for e in guard.lists[0]] == [str(pid)]
    for flag in ("--network", "none", "--cap-drop", "ALL", "--restart", "no", "--pids-limit", "512"):
        assert flag in run
    assert f"MC_AGENT_TOKEN={PLACEHOLDER_TOKEN}" in run and f"OPENAI_API_KEY={PLACEHOLDER_TOKEN}" in run
    assert f"OPENAI_MODEL={MODEL_ID}" in run and "HTTPS_PROXY=http://127.0.0.1:18080" in run
    assert not any(a.startswith("--env-file") for a in run)
    assert f"type=volume,src=mc-place-sockets,dst=/run/mc,volume-subpath={pid},readonly" in run
    for sub in ("work", "omp", "files"):
        assert (manager.folder(pid) / sub).is_dir()
    assert not manager.key_file(pid).parent.exists()


async def test_two_starts_for_the_last_free_slot(rig):
    manager, docker, daemon, guard, clock, runtime = rig
    await _on(manager, runtime, places.PLACE_LIMIT - 1)
    a, b = await make_place(runtime), await make_place(runtime)
    outs = await asyncio.gather(manager.ensure_on(a), manager.ensure_on(b))
    assert sorted(o.status for o in outs) == ["ready", "waiting"]
    assert [o.working for o in outs if o.status == "waiting"] == [places.PLACE_LIMIT]
    assert len(await manager._rows(*places.HOLDS)) == places.PLACE_LIMIT


async def test_full_house_turns_off_the_longest_paused_nobody_watches(rig, redis):
    manager, docker, daemon, guard, clock, runtime = rig
    ids = []
    for _ in range(places.PLACE_LIMIT):
        ids += await _on(manager, runtime)
        clock.forward(60)
    for pid in ids[:2]:
        await manager._set(pid, state="paused")
        docker.containers[manager.name(pid)]["State"]["Status"] = "paused"
    await manager.watch(ids[0])  # the oldest is watched: it never goes
    await manager._set(ids[0], last_used_at=clock() - __import__("datetime").timedelta(hours=1))
    new = await make_place(runtime)
    assert (await manager.ensure_on(new)).status == "ready"
    assert (await row(ids[0])).state == "paused" and (await row(ids[1])).state == "off"
    assert docker.status(manager.name(ids[1])) == "exited"


async def test_full_house_with_nothing_to_turn_off_waits(rig):
    manager, docker, daemon, guard, clock, runtime = rig
    await _on(manager, runtime, places.PLACE_LIMIT)
    new = await make_place(runtime)
    assert (await manager.ensure_on(new)) == places.Outcome("waiting", working=places.PLACE_LIMIT)
    assert (await row(new)).state == "off"


@pytest.fixture(params=[place_disk.HOST_LOW, place_disk.DOCKER_LOW])
def low_disk(request):
    return request.param


@pytest.fixture(params=[place_disk.HOST_LOW, place_disk.DOCKER_LOW, place_disk.UNKNOWN])
def disk_refusal(request):
    return request.param


async def test_a_low_disk_waits_before_reserving_and_evicts_nothing(rig, monkeypatch, low_disk):
    reason = low_disk
    manager, docker, daemon, guard, clock, runtime = rig
    ids = []
    for _ in range(places.PLACE_LIMIT):
        ids += await _on(manager, runtime)
        clock.forward(60)
    oldest = ids[0]
    await manager._set(oldest, state="paused")
    docker.containers[manager.name(oldest)]["State"]["Status"] = "paused"
    manager._disk = lambda _path: reason

    async def no_reserve(place_id):
        raise AssertionError("no slot may be reserved for the disk")

    monkeypatch.setattr(manager, "_reserve", no_reserve)
    new = await make_place(runtime)
    before = len(docker.calls)
    assert (await manager.ensure_on(new)) == places.Outcome("waiting", reason)
    assert (await row(new)).state == "off"
    assert (await row(oldest)).state == "paused" and docker.status(manager.name(oldest)) == "paused"
    calls = [c[0] for c in docker.calls[before:]]
    assert not {"stop", "run", "start"} & set(calls), calls


async def test_a_disk_that_cannot_be_read_defers_the_start(rig):
    manager, docker, daemon, guard, clock, runtime = rig
    manager._disk = lambda _path: place_disk.UNKNOWN
    new = await make_place(runtime)
    assert (await manager.ensure_on(new)) == places.Outcome("deferred", "disk_unknown")
    assert (await row(new)).state == "off"
    assert not {"run", "start"} & {c[0] for c in docker.calls}


async def test_a_place_that_is_on_or_paused_is_not_refused_for_the_disk(rig):
    manager, docker, daemon, guard, clock, runtime = rig
    (pid,) = await _on(manager, runtime)
    asked = []
    manager._disk = lambda path: asked.append(path) or place_disk.HOST_LOW
    assert (await manager.ensure_on(pid)).status == "ready"
    assert (await row(pid)).state == "on" and docker.status(manager.name(pid)) == "running"
    assert asked == [], "an on place only wakes"
    clock.forward(places.QUIET_PAUSE_S + 1)
    assert (await manager.pause(pid)).status == "done"
    assert docker.status(manager.name(pid)) == "paused"
    assert (await manager.ensure_on(pid)).status == "ready"
    assert (await row(pid)).state == "on" and docker.status(manager.name(pid)) == "running"
    assert asked == [], "a paused place only wakes"


async def test_a_renewal_is_refused_for_the_disk_with_its_container_still_there(rig, disk_refusal):
    reason = disk_refusal
    manager, docker, daemon, guard, clock, runtime = rig
    (pid,) = await _on(manager, runtime)
    name = manager.name(pid)
    manager._disk = lambda _path: reason
    before = len(docker.calls)
    assert (await manager.renew(pid)) == places.Outcome("refused", reason)
    assert docker.containers.get(name) is not None and docker.status(name) == "running"
    assert (await row(pid)).state == "on"
    assert "rm" not in [c[0] for c in docker.calls[before:]]


async def test_a_disk_refusal_is_logged_once_per_place_and_ten_minutes(rig, caplog, monkeypatch):
    manager, docker, daemon, guard, clock, runtime = rig
    monkeypatch.setattr(place_disk, "host_free", lambda path: 123456789)
    manager._disk = lambda _path: place_disk.HOST_LOW
    pid = await make_place(runtime)
    with caplog.at_level(logging.WARNING, logger="mc.places"):
        assert (await manager.ensure_on(pid)).status == "waiting"
        assert (await manager.ensure_on(pid)).status == "waiting"
        clock.forward(599)
        assert (await manager.ensure_on(pid)).status == "waiting"
        clock.forward(2)
        assert (await manager.ensure_on(pid)).status == "waiting"
    lines = [r.getMessage() for r in caplog.records
             if f"place={pid}" in r.getMessage() and "reason=host_disk_low" in r.getMessage()]
    assert len(lines) == 2, lines
    assert all("free=123456789" in line for line in lines), lines


async def test_more_paused_places_than_the_limit(rig):
    manager, docker, daemon, guard, clock, runtime = rig
    ids = [await make_place(runtime, state="paused") for _ in range(places.PLACE_LIMIT + 2)]
    async with AsyncSession(test_engine, expire_on_commit=False) as s:
        for pid in ids:
            await place_tokens.issue(s, await s.get(ChatPlace, pid))
            docker.containers[manager.name(pid)] = {"State": {"Status": "paused"}}
    new = await make_place(runtime)
    assert (await manager.ensure_on(new)).status == "ready"
    assert len(await manager._rows(*places.HOLDS)) == places.PLACE_LIMIT


async def test_a_message_racing_the_quiet_clock(rig):
    manager, docker, daemon, guard, clock, runtime = rig
    (pid,) = await _on(manager, runtime)
    clock.forward(places.QUIET_PAUSE_S + 1)
    async with manager.holding(pid) as out:  # the message holds the place
        assert out.status == "ready"
        assert (await manager.pause(pid, wait=False)).reason == "locked"
        await manager.quiet_tick()
    assert (await row(pid)).state == "on"
    await manager.quiet_tick()  # the message just used it
    assert (await row(pid)).state == "on" and docker.status(manager.name(pid)) == "running"
    clock.forward(places.QUIET_PAUSE_S + 1)
    await manager.quiet_tick()
    assert (await row(pid)).state == "paused"
    assert (await manager.ensure_on(pid)).status == "ready"  # a message wakes it
    assert docker.status(manager.name(pid)) == "running" and (await row(pid)).state == "on"


async def test_a_viewer_racing_the_quiet_clock(rig, redis):
    manager, docker, daemon, guard, clock, runtime = rig
    (pid,) = await _on(manager, runtime)
    clock.forward(places.QUIET_PAUSE_S + 1)
    orig = manager._daemon

    async def view_meanwhile(name):  # the viewer comes between check and pause
        await asyncio.gather(manager.watch(pid), asyncio.sleep(0))
        return await orig(name)

    manager._daemon = view_meanwhile
    watcher = asyncio.create_task(manager.watch(pid))
    await manager.quiet_tick()
    await watcher
    manager._daemon = orig
    assert (await row(pid)).state == "on"
    clock.forward(places.QUIET_PAUSE_S + 1)
    await manager.quiet_tick()
    assert (await row(pid)).state == "on"  # still watched
    await redis.flushall()  # the lease ran out
    clock.forward(places.QUIET_PAUSE_S + 1)
    await manager.quiet_tick()
    assert (await row(pid)).state == "paused"
    clock.forward(places.QUIET_OFF_S)
    await manager.watch(pid)
    clock.forward(places.QUIET_OFF_S + 1)
    await manager.quiet_tick()
    assert (await row(pid)).state == "paused"  # watched: never off
    await redis.flushall()
    await manager.quiet_tick()
    assert (await row(pid)).state == "off"


async def test_turn_off_while_watched_and_while_busy(rig):
    manager, docker, daemon, guard, clock, runtime = rig
    (pid,) = await _on(manager, runtime)
    await manager.watch(pid)
    assert (await manager.turn_off(pid)).reason == "watched"
    daemon.states[manager.name(pid)] = {"ok": True, "busy": True}
    assert (await manager.turn_off(pid, operator=True)).reason == "busy"
    daemon.states.pop(manager.name(pid))
    assert (await manager.turn_off(pid, operator=True)).status == "done"
    assert (await row(pid)).state == "off" and docker.status(manager.name(pid)) == "exited"
    assert str(pid) not in [e.id for e in guard.lists[-1]]
    assert (await manager.ensure_on(pid)).status == "ready"  # same container again
    assert sum(1 for c in docker.calls if c[0] == "run") == 1


async def test_state_unknown_counts_as_busy(rig):
    manager, docker, daemon, guard, clock, runtime = rig
    (pid,) = await _on(manager, runtime)
    daemon.silent.add(manager.name(pid))
    for _ in range(3):
        clock.forward(places.QUIET_PAUSE_S + 1)
        await manager.quiet_tick()
    assert (await row(pid)).state == "on"
    assert (await manager.turn_off(pid)).reason == "busy"
    assert (await manager.turn_off(pid, operator=True)).status == "done"  # a hung one can be turned off
    for busy in ({"busy": True}, {"queue": [{"text": "x"}]}, {"elicitations": [{"id": "e"}]}, {"current": {}}):
        assert places.is_busy({"ok": True, **busy})
    assert not places.is_busy({"ok": True, "busy": False, "queue": [], "elicitations": []})


async def test_image_changed_while_off_renews_while_running_stays(rig):
    manager, docker, daemon, guard, clock, runtime = rig
    (pid,) = await _on(manager, runtime)
    docker.images[IMAGE] = "sha256:" + "b" * 64
    assert (await manager.ensure_on(pid)).status == "ready"  # running: left alone
    assert docker.containers[manager.name(pid)]["Image"] == IMAGE_ID
    await manager.turn_off(pid)
    out = await manager.ensure_on(pid)
    assert out == places.Outcome("ready", "renewed")
    assert docker.containers[manager.name(pid)]["Image"] == "sha256:" + "b" * 64
    assert ["rm", "-f", manager.name(pid)] in docker.calls


async def test_github_key_only_while_switched_on(rig):
    manager, docker, daemon, guard, clock, runtime = rig
    async with AsyncSession(test_engine, expire_on_commit=False) as s:
        await upsert_secret_by_key(s, "github_token", "ghp_place_test_value", provider="github")
    pid = await make_place(runtime, github=True)
    assert (await manager.ensure_on(pid)).status == "ready"
    key = manager.key_file(pid)
    assert key.read_text() == "ghp_place_test_value" and stat.S_IMODE(key.stat().st_mode) == 0o600
    assert not str(key).startswith(str(manager.folder(pid)))
    mounts = docker.containers[manager.name(pid)]["HostConfig"]["Mounts"]
    assert {"Type": "bind", "Source": str(key), "Target": "/run/mc-keys/github", "ReadOnly": True} in mounts
    assert (await manager.set_github(pid, False)).status == "ready"
    assert not key.parent.exists()
    mounts = docker.containers[manager.name(pid)]["HostConfig"]["Mounts"]
    assert all(m["Target"] != "/run/mc-keys/github" for m in mounts)
    assert not any("ghp_place_test_value" in a for c in docker.calls for a in c)


async def test_a_github_switch_put_off_by_a_drain_changes_nothing(rig):
    """Else the running container no longer fits its row, and the next look
    stops it in the middle of a turn."""
    manager, docker, daemon, guard, clock, runtime = rig
    async with AsyncSession(test_engine, expire_on_commit=False) as s:
        await upsert_secret_by_key(s, "github_token", "ghp_place_test_value", provider="github")
    pid = await make_place(runtime, github=True)
    assert (await manager.ensure_on(pid)).status == "ready"
    docker.drained = True
    assert (await manager.set_github(pid, False)).status == "deferred"
    assert (await row(pid)).github is True and manager.key_file(pid).exists()
    docker.drained = False
    await manager.reconcile()
    assert (await row(pid)).state == "on" and docker.status(manager.name(pid)) == "running"
    assert (await manager.set_github(pid, False)).status == "ready"
    assert (await row(pid)).github is False and not manager.key_file(pid).exists()


async def test_a_place_docker_cannot_describe_is_left_running(rig):
    manager, docker, daemon, guard, clock, runtime = rig
    (pid,) = await _on(manager, runtime)
    real = manager._docker

    async def silent(args):
        if args[:2] == ["container", "inspect"]:
            return places.Ran(125, "", "timeout")
        return await real(args)

    manager._docker = silent
    docker.calls.clear()
    got = await manager.ensure_on(pid)
    await manager.reconcile()
    assert (got.status, got.reason) == ("deferred", "inspect_failed")
    assert (await row(pid)).state == "on" and docker.status(manager.name(pid)) == "running"
    assert "stop" not in [c[0] for c in docker.calls]


async def test_pause_itself_refuses_a_busy_place(rig):
    manager, docker, daemon, guard, clock, runtime = rig
    (pid,) = await _on(manager, runtime)
    clock.forward(places.QUIET_PAUSE_S + 1)
    daemon.states[manager.name(pid)] = {"ok": True, "busy": True}
    got = await manager.pause(pid)
    assert (got.status, got.reason) == ("refused", "busy") and docker.status(manager.name(pid)) == "running"


async def test_watch_waits_for_the_place(rig):
    """It must not say "somebody looks" to a place that is just going off."""
    manager, docker, daemon, guard, clock, runtime = rig
    (pid,) = await _on(manager, runtime)
    async with manager._locks.place(pid):
        waiting = asyncio.create_task(manager.watch(pid))
        done, _ = await asyncio.wait({waiting}, timeout=0.1)
        assert not done and not await manager.watched(pid)
    assert await asyncio.wait_for(waiting, 2)


async def test_renew_keeps_the_folders_and_delete_does_not_follow_links(rig, tmp_path):
    manager, docker, daemon, guard, clock, runtime = rig
    (pid,) = await _on(manager, runtime)
    (manager.folder(pid) / "omp" / "session.jsonl").write_text("kept")
    assert (await manager.renew(pid)).status == "ready"
    assert (manager.folder(pid) / "omp" / "session.jsonl").read_text() == "kept"
    other = tmp_path / "another-place"
    other.mkdir()
    (other / "precious").write_text("x")
    os.symlink(other, manager.folder(pid) / "omp" / "link")
    os.symlink(other / "precious", manager.folder(pid) / "omp" / "file-link")
    (manager.folder(pid) / "work" / "kept").write_text("w")
    assert (await manager.delete(pid)).status == "done"
    assert (other / "precious").read_text() == "x"
    assert not (manager.folder(pid) / "omp").exists() and (manager.folder(pid) / "work" / "kept").exists()
    assert await row(pid) is None and manager.name(pid) not in docker.containers
    async with AsyncSession(test_engine) as s:
        assert await place_tokens.token_of(s, pid) is None
    assert guard.lists[-1] == []


async def test_omp_folder_that_is_a_link_is_removed_as_a_link(rig, tmp_path):
    manager, docker, daemon, guard, clock, runtime = rig
    (pid,) = await _on(manager, runtime)
    target = tmp_path / "elsewhere"
    target.mkdir()
    (target / "f").write_text("x")
    omp = manager.folder(pid) / "omp"
    for p in omp.iterdir():
        p.unlink()
    omp.rmdir()
    os.symlink(target, omp)
    assert (await manager.ensure_on(pid)).status == "ready"  # running: no folder work
    await manager.turn_off(pid)
    assert (await manager.ensure_on(pid)) == places.Outcome("failed", "folder_not_real")
    await manager.delete(pid)
    assert (target / "f").exists() and not os.path.lexists(omp)


async def test_guard_empty_gets_the_list_again(rig):
    manager, docker, daemon, guard, clock, runtime = rig
    a, b = await _on(manager, runtime, 2)
    guard.served = []  # the guard restarted
    sent = len(guard.lists)
    await manager.reconcile()
    assert len(guard.lists) == sent + 1 and sorted(guard.served) == sorted([str(a), str(b)])
    await manager.reconcile()
    assert [e.id for e in guard.lists[-1]] == [e.id for e in guard.lists[sent]]  # the same list again


async def test_a_list_never_misses_a_paused_or_running_place(rig):
    manager, docker, daemon, guard, clock, runtime = rig

    async def check(entries):
        listed = {e.id for e in entries}
        live = {str(r.id) for r in await manager._rows("on", "paused")}
        assert live <= listed, "a running or paused place would be cut"

    guard.on_send = check
    a, b, c = await _on(manager, runtime, 3)
    clock.forward(places.QUIET_PAUSE_S + 1)
    await manager.quiet_tick()
    d = await make_place(runtime)
    await asyncio.gather(manager.ensure_on(d), manager.turn_off(a), manager.delete(b),
                         manager.ensure_on(c), manager.renew(c))
    await manager.reconcile()
    assert len(guard.lists) >= 6


async def test_a_place_whose_runtime_is_gone_is_stopped_not_left_without_a_way_out(rig):
    manager, docker, daemon, guard, clock, runtime = rig
    from sqlmodel import select

    from app.models.chat_record import Chat

    lost, other = await _on(manager, runtime, 2)
    async with AsyncSession(test_engine, expire_on_commit=False) as s:
        chat = (await s.exec(select(Chat).where(Chat.place_id == lost))).one()
        chat.runtime_id = None
        s.add(chat)
        await s.commit()
    guard.served = []  # any reason to send the list again
    async with manager.holding(lost):  # somebody uses it: not now
        await manager._send_list()
        assert docker.status(manager.name(lost)) == "running"
    await manager.reconcile()
    assert (await row(lost)).state == "failed" and docker.status(manager.name(lost)) == "exited"
    assert (await row(other)).state == "on" and [e.id for e in guard.lists[-1]] == [str(other)]


async def test_guard_unreachable_fails_a_start_and_leaves_running_places(rig):
    manager, docker, daemon, guard, clock, runtime = rig
    (a,) = await _on(manager, runtime)
    guard.down = True
    b = await make_place(runtime)
    assert (await manager.ensure_on(b)) == places.Outcome("failed", "guard_unreachable")
    assert (await row(b)).state == "failed" and manager.name(b) not in docker.containers
    await manager.reconcile()
    assert (await row(a)).state == "on" and docker.status(manager.name(a)) == "running"


async def test_two_failed_tries_fail_with_a_reason(rig, caplog):
    manager, docker, daemon, guard, clock, runtime = rig
    pid = await make_place(runtime)
    daemon.silent.add(manager.name(pid))
    with caplog.at_level(logging.INFO, logger="mc.places"):
        assert (await manager.ensure_on(pid)) == places.Outcome("failed", "not_ready")
    assert (await row(pid)).state == "failed" and docker.status(manager.name(pid)) == "exited"
    assert [c[0] for c in docker.calls].count("start") == 1  # the second try
    assert sum("place_start_try_failed" in m for m in caplog.messages) == 2
    assert sum("place_start_failed" in m for m in caplog.messages) == 1


async def test_drain_defers_and_keeps_the_state(rig):
    manager, docker, daemon, guard, clock, runtime = rig
    (a,) = await _on(manager, runtime)
    clock.forward(places.QUIET_PAUSE_S + 1)
    await manager.quiet_tick()
    b = await make_place(runtime)
    docker.drained = True
    assert (await manager.ensure_on(b)).status == "deferred" and (await row(b)).state == "off"
    assert (await manager.ensure_on(a)).status == "deferred" and (await row(a)).state == "paused"
    assert (await manager.turn_off(a)).status == "done"  # a stop is free in a drain


async def test_setting_off_turns_everything_off(tmp_path, redis):
    enabled = {"on": True}
    manager, docker, daemon, guard, clock = build(tmp_path, redis=redis, enabled=lambda: enabled["on"])
    runtime = await make_runtime()
    a, b = await _on(manager, runtime, 2)
    clock.forward(places.QUIET_PAUSE_S + 1)
    await manager.pause(a)
    enabled["on"] = False
    assert (await manager.ensure_on(a)).status == "disabled"
    await manager.reconcile()
    assert guard.served == [], "the guard lets go of them too"
    assert {(await row(a)).state, (await row(b)).state} == {"off"}
    assert docker.status(manager.name(a)) == docker.status(manager.name(b)) == "exited"
    calls = len(docker.calls)
    await manager.quiet_tick()
    await manager.reconcile()
    assert len(docker.calls) == calls  # nothing runs while the setting is off


async def test_setting_off_also_stops_a_failed_place_that_still_runs(tmp_path, redis):
    enabled = {"on": True}
    manager, docker, daemon, guard, clock = build(tmp_path, redis=redis, enabled=lambda: enabled["on"])
    (pid,) = await _on(manager, await make_runtime())
    await manager._set(pid, state="failed")  # its stop was refused
    enabled["on"] = False
    await manager.reconcile()
    assert (await row(pid)).state == "off" and docker.status(manager.name(pid)) == "exited"


async def test_a_runtime_that_goes_away_stops_its_place_at_the_next_look(rig):
    """The guard's ids are right, only the entry is not any more."""
    manager, docker, daemon, guard, clock, runtime = rig
    (pid,) = await _on(manager, runtime)
    async with manager._sessions() as s:
        chat = (await s.exec(select(Chat).where(Chat.place_id == pid))).one()
        chat.runtime_id = None
        s.add(chat)
        await s.commit()
    assert guard.served == [str(pid)]
    await manager.reconcile()
    assert guard.served == [] and docker.status(manager.name(pid)) == "exited"


async def test_a_container_of_another_image_under_the_same_name_is_stopped(rig):
    manager, docker, daemon, guard, clock, runtime = rig
    (pid,) = await _on(manager, runtime)
    docker.containers[manager.name(pid)]["Image"] = "sha256:" + "f" * 64
    await manager.reconcile()
    assert (await row(pid)).state == "failed" and docker.status(manager.name(pid)) == "exited"


async def test_worker_killed_in_the_middle_of_a_start(rig):
    manager, docker, daemon, guard, clock, runtime = rig
    pid = await make_place(runtime)
    real_ready = manager._ready

    async def die(place_id):
        raise asyncio.CancelledError  # the process ends here

    manager._ready = die
    with pytest.raises(asyncio.CancelledError):
        await manager.ensure_on(pid)
    manager._ready = real_ready
    assert (await row(pid)).state == "starting" and docker.status(manager.name(pid)) == "running"
    await manager.reconcile()
    assert (await row(pid)).state == "off" and docker.status(manager.name(pid)) == "exited"
    assert (await manager.ensure_on(pid)).status == "ready"


async def test_a_place_that_ended_by_itself_is_started_once_and_turned_off(rig):
    manager, docker, daemon, guard, clock, runtime = rig
    (pid,) = await _on(manager, runtime)
    docker.containers[manager.name(pid)]["State"]["Status"] = "exited"  # killed, a turn open
    name = manager.name(pid)
    answers = iter([{"ok": True}, {"ok": True, "busy": True}, {"ok": True, "busy": False}])
    daemon.states[name] = None

    async def closing(n):
        return next(answers, {"ok": True, "busy": False}) if docker.status(n) == "running" else None

    manager._daemon = closing
    await manager.reconcile()
    assert [c[0] for c in docker.calls].count("start") == 1
    assert (await row(pid)).state == "off" and docker.status(name) == "exited"


async def test_a_left_start_is_off_only_when_its_container_stopped(rig):
    await _a_refused_stop(rig, "starting")


async def test_a_crashed_place_is_off_only_when_its_container_stopped(rig):
    await _a_refused_stop(rig, "on")


async def _a_refused_stop(rig, state):
    """Docker refuses the stop once: the row does not say off over a running
    container, and the next look ends it."""
    manager, docker, daemon, guard, clock, runtime = rig
    (pid,) = await _on(manager, runtime)
    name = manager.name(pid)
    if state == "on":
        docker.containers[name]["State"]["Status"] = "exited"
    await manager._set(pid, state=state)
    real, refusals = manager._docker, [1]

    async def refuses_once(args):
        if args[0] == "stop" and refusals:
            refusals.pop()
            return places.Ran(1, "", "context deadline exceeded")
        return await real(args)

    manager._docker = refuses_once
    await manager.reconcile()
    assert not refusals and docker.status(name) == "running"
    assert (await row(pid)).state != "off"
    await manager.reconcile()
    assert docker.status(name) == "exited"
    assert (await row(pid)).state == ("off" if state == "starting" else "failed")
    assert (await manager.ensure_on(pid)).status == "ready", "the next message starts it again"


async def test_the_row_follows_a_container_whose_change_was_not_written_down(rig):
    """The worker died between ``docker pause`` (or ``unpause``) and the row."""
    manager, docker, daemon, guard, clock, runtime = rig
    a, b = await _on(manager, runtime, 2)
    docker.containers[manager.name(a)]["State"]["Status"] = "paused"
    await manager._set(b, state="paused")
    await manager.reconcile()
    assert ((await row(a)).state, (await row(b)).state) == ("paused", "on")
    clock.forward(places.QUIET_OFF_S + 1)
    await manager.quiet_tick()
    assert (await row(a)).state == "off", "the quiet clock ends it again"


async def test_a_worker_killed_while_a_crashed_place_closes_its_turn(rig):
    manager, docker, daemon, guard, clock, runtime = rig
    (pid,) = await _on(manager, runtime)
    name, real = manager.name(pid), manager._sleep
    docker.containers[name]["State"]["Status"] = "exited"
    daemon.states[name] = {"ok": True, "busy": True}

    async def die(_seconds):
        raise asyncio.CancelledError

    manager._sleep = die
    with pytest.raises(asyncio.CancelledError):
        await manager.reconcile()
    manager._sleep = real
    assert docker.status(name) == "running"
    await manager.reconcile()
    assert (await row(pid)).state == "off" and docker.status(name) == "exited"


async def test_a_place_started_after_the_listing_is_not_taken_for_a_crashed_one(rig):
    manager, docker, daemon, guard, clock, runtime = rig
    (pid,) = await _on(manager, runtime)
    name, real = manager.name(pid), manager._docker

    async def old_listing(args):
        if args[0] == "ps":  # made a moment before the place was there
            return places.Ran(0, "")
        return await real(args)

    manager._docker = old_listing
    docker.calls.clear()
    await manager.reconcile()
    assert (await row(pid)).state == "on" and docker.status(name) == "running"
    assert not {"start", "stop", "run"} & {c[0] for c in docker.calls}


async def test_a_place_that_ended_while_paused_is_off_and_not_started(rig):
    """The machine restarted: nothing was running in it, so nothing to close."""
    manager, docker, daemon, guard, clock, runtime = rig
    (pid,) = await _on(manager, runtime)
    clock.forward(places.QUIET_PAUSE_S + 1)
    assert (await manager.pause(pid)).status == "done"
    docker.containers[manager.name(pid)]["State"]["Status"] = "exited"
    docker.calls.clear()
    await manager.reconcile()
    assert (await row(pid)).state == "off" and "start" not in [c[0] for c in docker.calls]


async def test_a_turn_that_never_closes_is_turned_off_at_the_limit(rig):
    manager, docker, daemon, guard, clock, runtime = rig
    (pid,) = await _on(manager, runtime)
    docker.containers[manager.name(pid)]["State"]["Status"] = "exited"
    daemon.states[manager.name(pid)] = {"ok": True, "busy": True}
    before = clock.mono
    await manager.reconcile()
    assert clock.mono - before >= places.TURN_END_WAIT_S
    assert (await row(pid)).state == "off"


async def test_network_connect_on_a_running_place_stops_it(rig):
    manager, docker, daemon, guard, clock, runtime = rig
    (pid,) = await _on(manager, runtime)
    docker.containers[manager.name(pid)]["NetworkSettings"]["Networks"]["bridge"] = {}
    await manager.reconcile()
    assert (await row(pid)).state == "failed" and docker.status(manager.name(pid)) == "exited"
    b = await make_place(runtime)
    docker.after_run = lambda doc: doc["NetworkSettings"]["Networks"].update(bridge={})
    assert (await manager.ensure_on(b)) == places.Outcome("failed", "outside_check")
    assert docker.status(manager.name(b)) == "exited"


async def test_tokens_never_in_a_log_or_an_argument_list(rig, caplog):
    manager, docker, daemon, guard, clock, runtime = rig
    with caplog.at_level(logging.DEBUG):
        ids = await _on(manager, runtime, 2)
        clock.forward(places.QUIET_PAUSE_S + 1)
        await manager.quiet_tick()
        await manager.reconcile()
        await manager.delete(ids[1])
    async with AsyncSession(test_engine) as s:
        token = await place_tokens.token_of(s, ids[0])
    assert token and token.startswith(place_tokens.PREFIX)
    assert [e.mc_token for e in guard.lists[-1]] == [token]
    assert all(token not in a and "mcplace_" not in a for c in docker.calls for a in c)
    assert "mcplace_" not in caplog.text


# ── the outside check, one deviation at a time ──────────────────────────────


def _good():
    import uuid

    pid = uuid.uuid4()
    t = Template(place_id=pid, name=f"mc-place-{pid}", image=IMAGE, folder=f"/h/.mc/places/{pid}",
                 key_file=None, env=place_env(MODEL_ID))
    return t, _doc_from_run(t.run_args(), {IMAGE: IMAGE_ID})


def _mutate(path, value):
    def apply(doc):
        target = doc
        for key in path[:-1]:
            target = target[key]
        if value is _DEL:
            del target[path[-1]]
        else:
            target[path[-1]] = value(target.get(path[-1])) if callable(value) else value
    return apply


_DEL = object()
_DEVIATIONS = {
    "networks_not_exactly_none": _mutate(("NetworkSettings", "Networks"), lambda n: {**n, "bridge": {}}),
    "network_mode_not_none": _mutate(("HostConfig", "NetworkMode"), "bridge"),
    "cap_drop_not_all": _mutate(("HostConfig", "CapDrop"), []),
    "cap_add_not_the_five": _mutate(("HostConfig", "CapAdd"), lambda c: c + ["NET_ADMIN"]),
    "privileged": _mutate(("HostConfig", "Privileged"), True),
    "no_new_privileges_missing": _mutate(("HostConfig", "SecurityOpt"), []),
    "security_profile_unconfined": _mutate(("HostConfig", "SecurityOpt"),
                                           lambda o: o + ["seccomp=unconfined"]),
    "pids_limit": _mutate(("HostConfig", "PidsLimit"), 0),
    "memory_limit": _mutate(("HostConfig", "Memory"), 0),
    "cpu_shares": _mutate(("HostConfig", "CpuShares"), 0),
    "restart_policy": _mutate(("HostConfig", "RestartPolicy"), {"Name": "always"}),
    "pid_mode_set": _mutate(("HostConfig", "PidMode"), "host"),
    "devices_present": _mutate(("HostConfig", "Devices"), [{"PathOnHost": "/dev/kvm"}]),
    "binds_present": _mutate(("HostConfig", "Binds"), ["/:/host"]),
    "ipc_shared": _mutate(("HostConfig", "IpcMode"), "host"),
    "mounts_not_the_template": _mutate(("HostConfig", "Mounts"),
                                       lambda m: [{**x, "ReadOnly": False} for x in m]),
    "mounts_seen_not_the_template": _mutate(("Mounts",),
                                            lambda m: m + [{"Destination": "/var/run/docker.sock", "RW": True}]),
    "image_not_the_template": _mutate(("Image",), "sha256:" + "c" * 64),
    "label_missing": _mutate(("Config", "Labels"), {}),
    "user_root": _mutate(("Config", "User"), "0"),
    "entrypoint_not_the_template": _mutate(("Config", "Entrypoint"), ["/bin/sh"]),
    "credential_in_environment:MC_AGENT_TOKEN": _mutate(
        ("Config", "Env"), lambda e: [x for x in e if not x.startswith("MC_AGENT_TOKEN=")] + ["MC_AGENT_TOKEN=real"]),
}


def test_the_template_passes_its_own_check():
    t, doc = _good()
    assert check_place_inspect(doc, t, IMAGE_ID) == []


def test_each_deviation_is_caught():
    t, good = _good()
    for code, change in sorted(_DEVIATIONS.items()):
        doc = copy.deepcopy(good)
        change(doc)
        assert code in check_place_inspect(doc, t, IMAGE_ID), code


def test_a_key_mount_without_the_switch_is_caught():
    t, doc = _good()
    with_key = Template(**{**t.__dict__, "key_file": "/h/.mc/place-keys/x/github"})
    assert "mounts_not_the_template" in check_place_inspect(_doc_from_run(with_key.run_args(), {IMAGE: IMAGE_ID}),
                                                            t, IMAGE_ID)
    assert check_place_inspect(doc, with_key, IMAGE_ID)


async def test_redis_not_reachable_counts_as_watched(tmp_path):
    manager, docker, daemon, guard, clock = build(tmp_path, redis=None)
    runtime = await make_runtime()
    (pid,) = await _on(manager, runtime)
    clock.forward(places.QUIET_OFF_S + 1)
    await manager.quiet_tick()
    assert (await row(pid)).state == "on"
    assert (await manager.turn_off(pid)).reason == "watched"
    assert (await manager.turn_off(pid, operator=True)).status == "done"


async def test_pause_checks_watching_again_under_the_lock(rig):
    manager, docker, daemon, guard, clock, runtime = rig
    (pid,) = await _on(manager, runtime)
    await manager.watch(pid)
    clock.forward(places.QUIET_PAUSE_S + 1)  # quiet by the clock, the lease still open
    assert (await manager.pause(pid)).reason == "watched"
    assert (await row(pid)).state == "on"


async def test_every_start_takes_the_key_away_when_the_switch_is_off(rig):
    manager, docker, daemon, guard, clock, runtime = rig
    async with AsyncSession(test_engine, expire_on_commit=False) as s:
        await upsert_secret_by_key(s, "github_token", "ghp_place_test_value", provider="github")
    pid = await make_place(runtime, github=True)
    await manager.ensure_on(pid)
    await manager.turn_off(pid, operator=True)
    await manager._set(pid, github=False)  # changed without the manager's switch
    assert (await manager.ensure_on(pid)) == places.Outcome("ready", "renewed")
    assert not manager.key_file(pid).parent.exists()
    mounts = docker.containers[manager.name(pid)]["HostConfig"]["Mounts"]
    assert all(m["Target"] != "/run/mc-keys/github" for m in mounts)


async def test_a_daemon_that_answers_after_all_keeps_its_place_on(rig):
    """Counted as silent, and before the turn off it answers: idle, so it is
    not busy, but it is not silent either."""
    manager, docker, daemon, guard, clock, runtime = rig
    (pid,) = await _on(manager, runtime)
    assert (await manager.turn_off(pid, silent=True)) == places.Outcome("refused", "answers")
    assert (await row(pid)).state == "on" and docker.status(manager.name(pid)) == "running"
    daemon.silent.add(manager.name(pid))
    assert (await manager.turn_off(pid, silent=True)).status == "done"


async def test_a_place_whose_container_ended_waits_for_the_disk_too(rig):
    """Its row still says on until MC's round looks: starting it again is a
    start like any other."""
    manager, docker, daemon, guard, clock, runtime = rig
    (pid,) = await _on(manager, runtime)
    name = manager.name(pid)
    manager._disk = lambda _path: place_disk.HOST_LOW
    docker.containers[name]["State"]["Status"] = "exited"
    before = len(docker.calls)
    assert (await manager.ensure_on(pid)) == places.Outcome("waiting", place_disk.HOST_LOW)
    del docker.containers[name]
    assert (await manager.ensure_on(pid)) == places.Outcome("waiting", place_disk.HOST_LOW)
    assert not {"run", "start"} & {c[0] for c in docker.calls[before:]}
    manager._disk = lambda _path: None
    assert (await manager.ensure_on(pid)).status == "ready"
