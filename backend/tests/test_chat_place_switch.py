"""ADR-121, P6 step 4: the model or runtime switch of a chat with a place of
its own. The chat's row changes, the guard's list follows at once, and the
place is turned off once nothing runs in it, so that its next start asks MC
for the new model and window (``place_settings.py``) and keeps its
programs: never a renewal. A running turn is never cut: 409
``turn_running`` without a choice. The real place manager runs against the
stand-ins of ``place_fakes``."""
from __future__ import annotations

import fakeredis.aioredis
import pytest
from sqlmodel import select

from app.config import settings
from app.models.chat_place import ChatPlace
from app.models.chat_record import Chat, ChatEvent, ChatSession
from app.models.runtime import Runtime
from app.services import chat_record, chat_switch, place_tokens, places
from app.services.chat_core import stream
from tests.place_fakes import MODEL_ID, make_runtime, row
from tests.test_chat_core_write import _db
from tests.test_chat_place_send import make_rig

SWITCH = "/api/v1/chat-record/chats/{}/switch"
SETTINGS = "/api/v1/chat-record/agent/me/place/settings"


@pytest.fixture
async def redis():
    r = fakeredis.aioredis.FakeRedis(decode_responses=True)
    yield r
    await r.aclose()


@pytest.fixture
async def rig(tmp_path, monkeypatch, make_agent, client, redis):
    rig = await make_rig(tmp_path, monkeypatch, make_agent, client, redis=redis)
    rig.redis = redis
    rig.other = await make_runtime(max_context_len=65536)
    return rig


async def _on(rig) -> None:
    r = await rig.send()
    assert r.status_code == 200, r.text
    assert (await row(rig.place)).state == "on"


async def _session(rig, native: str = "s1") -> None:
    async with _db() as s:
        s.add(ChatSession(chat_id=rig.chat.id, native_session_id=native, harness="omp", runtime_id=rig.runtime.id))
        await s.commit()


def _switch(rig, **body):
    return rig.client.post(SWITCH.format(rig.chat.id), headers=rig.auth,
                           json={"harness": "omp", "runtimeId": str(rig.runtime.id), **body})


async def _chat(rig) -> Chat:
    async with _db() as s:
        return await s.get(Chat, rig.chat.id)


async def _rows(rig) -> list[dict]:
    async with _db() as s:
        return [e.payload for e in (await s.exec(
            select(ChatEvent).where(ChatEvent.chat_id == rig.chat.id, ChatEvent.kind == chat_switch.SWITCH_KIND)
            .order_by(ChatEvent.seq))).all()]


def _listed(rig) -> dict[str, str]:
    """The model the guard's last list sets for each place."""
    return {e.id: e.model_id for e in rig.guard.lists[-1]}


def _stopped(rig) -> list[list[str]]:
    return [c for c in rig.docker.calls if c[0] in ("stop", "rm")]


# ── the switch ───────────────────────────────────────────────────────────


async def test_a_model_switch_changes_the_chat_sends_the_list_and_turns_the_idle_place_off(rig):
    await _on(rig)
    await _session(rig)
    lists = len(rig.guard.lists)
    r = await _switch(rig, model="model-b")
    assert r.status_code == 200, r.text
    assert r.json()["path"] == "model_only" and r.json()["status"] == "pending"
    assert (await _chat(rig)).model == "model-b"
    sent = [e for lst in rig.guard.lists[lists:] for e in lst if e.id == str(rig.place)]
    assert sent and sent[0].model_id == "model-b", "the list with the new model went out before the off"
    assert (await row(rig.place)).state == "off"
    assert [c[0] for c in _stopped(rig)] == ["stop"], "stopped, never removed: its programs stay"
    assert rig.manager.name(rig.place) in rig.docker.containers
    assert (await _rows(rig))[-1]["placeOff"] == "done"


async def test_the_next_start_runs_with_the_new_model_and_keeps_its_container(rig):
    await _on(rig)
    await _session(rig)
    assert (await _switch(rig, model="model-b")).status_code == 200
    made = [c for c in rig.docker.calls if c[0] == "run"]
    await _on(rig)
    assert [c for c in rig.docker.calls if c[0] == "run"] == made, "started again, not made again"
    assert _listed(rig)[str(rig.place)] == "model-b"


async def test_the_next_answer_decides_the_switch_row(rig):
    await _on(rig)
    await _session(rig)
    out = (await _switch(rig, model="model-b")).json()
    async with _db() as s:
        session = (await s.exec(select(ChatSession).where(ChatSession.chat_id == rig.chat.id))).one()
        await chat_record.upsert_events(s, rig.chat.id, session.id, [("u1:usage:0", {
            "kind": "usage", "uuid": "u1", "ts": "2099-01-01T00:00:00Z", "model": "model-b", "inputTokens": 1})])
        await s.commit()
        chat = await s.get(Chat, rig.chat.id)
        assert await chat_switch._upkeep(s, chat)
        await s.commit()
    done = next(p for p in await _rows(rig) if p["uuid"] == out["uuid"])
    assert done["status"] == "done" and done["seenModel"] == "model-b"


async def test_a_runtime_switch_follows_the_new_runtime_and_pins_nothing(rig):
    await _on(rig)
    await _session(rig)
    r = await _switch(rig, runtimeId=str(rig.other.id))
    assert r.status_code == 200, r.text
    chat = await _chat(rig)
    assert chat.runtime_id == rig.other.id and chat.model is None
    assert r.json()["to"]["model"] == MODEL_ID, "the next answer is matched against the runtime's model"
    async with _db() as s:
        session = (await s.exec(select(ChatSession).where(ChatSession.chat_id == rig.chat.id))).one()
        await chat_record.upsert_events(s, rig.chat.id, session.id, [("u1:usage:0", {
            "kind": "usage", "uuid": "u1", "ts": "2099-01-01T00:00:00Z", "model": MODEL_ID, "inputTokens": 1})])
        await s.commit()
        assert await chat_switch._upkeep(s, await s.get(Chat, rig.chat.id))
        await s.commit()
    assert (await _chat(rig)).model is None, "still follows its runtime"
    assert (await row(rig.place)).state == "off"


async def test_a_chat_that_never_ran_is_switched_without_a_row(rig):
    r = await _switch(rig, model="model-b")
    assert r.status_code == 200 and r.json()["path"] == "not_started", r.text
    assert (await _chat(rig)).model == "model-b" and await _rows(rig) == []


async def test_an_open_chat_window_does_not_keep_the_old_model_on(rig):
    await _on(rig)
    await _session(rig)
    source = stream._LiveSource(rig.chat.id)
    await source.keep(rig.user)
    await source.close()
    assert await rig.manager.watched(rig.place)
    assert (await _switch(rig, model="model-b")).status_code == 200
    assert (await row(rig.place)).state == "off"


# ── a running turn is never cut ──────────────────────────────────────────


async def test_while_a_turn_runs_it_says_wait_and_changes_nothing(rig):
    await _on(rig)
    await _session(rig)
    rig.states.states[rig.manager.name(rig.place)] = {"ok": True, "busy": True, "queue": []}
    lists = len(rig.guard.lists)
    for mode in (None, "stop_and_switch"):
        r = await _switch(rig, model="model-b", **({"mode": mode} if mode else {}))
        assert r.status_code == 409, r.text
        detail = r.json()["detail"]
        assert detail["code"] == "turn_running" and detail["options"] == [] and detail["state"] == "running"
    assert (await _chat(rig)).model is None and await _rows(rig) == []
    assert len(rig.guard.lists) == lists and (await row(rig.place)).state == "on"
    assert not [op for op, _ in rig.daemon.ops if op in ("cancel", "cancel_turn")], "the turn is not cut"


async def test_a_daemon_that_does_not_answer_counts_as_a_turn(rig):
    await _on(rig)
    await _session(rig)
    rig.states.silent.add(rig.manager.name(rig.place))
    r = await _switch(rig, model="model-b")
    assert r.status_code == 409 and r.json()["detail"]["state"] == "unknown", r.text
    assert (await _chat(rig)).model is None


async def test_a_paused_place_is_switched_and_turned_off(rig):
    await _on(rig)
    await _session(rig)
    rig.clock.forward(places.QUIET_PAUSE_S + 1)
    await rig.manager.quiet_tick()
    assert (await row(rig.place)).state == "paused"
    assert (await _switch(rig, model="model-b")).status_code == 200
    assert (await row(rig.place)).state == "off"


async def test_a_turn_that_began_after_the_check_keeps_its_place_until_mcs_round(rig, monkeypatch):
    await _on(rig)
    await _session(rig)
    name = rig.manager.name(rig.place)
    real = rig.manager.busy

    async def began_meanwhile(place_id):
        answer = await real(place_id)
        rig.states.states[name] = {"ok": True, "busy": True, "queue": []}
        return answer

    monkeypatch.setattr(rig.manager, "busy", began_meanwhile)
    r = await _switch(rig, model="model-b")
    assert r.status_code == 200, r.text
    assert (await row(rig.place)).state == "on", "the turn that began goes on"
    assert (await _rows(rig))[-1]["placeOff"] == "waiting"
    assert _listed(rig)[str(rig.place)] == "model-b", "its requests have the new model already"
    assert await chat_switch.follow_place_switches() == 0
    assert (await row(rig.place)).state == "on", "never under a turn"
    rig.states.states[name] = {"ok": True, "busy": False, "queue": []}
    assert await chat_switch.follow_place_switches() == 1
    assert (await row(rig.place)).state == "off" and (await _rows(rig))[-1]["placeOff"] == "done"
    assert await chat_switch.follow_place_switches() == 0, "once"


async def test_the_worker_loop_runs_the_round(rig, monkeypatch):
    called = []

    async def follow():
        called.append(True)
        return 0

    monkeypatch.setattr(chat_switch, "follow_place_switches", follow)
    await rig.manager.follow_switches()
    assert called
    monkeypatch.setattr(settings, "places_per_chat", False)
    await rig.manager.follow_switches()
    assert len(called) == 1, "with places off nothing is asked"


async def test_an_install_keeps_the_place_on_until_it_ended(rig):
    await _on(rig)
    await _session(rig)
    async with rig.manager._locks.install(rig.place):  # what an install holds while it runs
        assert (await _switch(rig, model="model-b")).status_code == 200
        assert (await row(rig.place)).state == "on" and (await _rows(rig))[-1]["placeOff"] == "waiting"
        assert await chat_switch.follow_place_switches() == 0
    assert await chat_switch.follow_place_switches() == 1
    assert (await row(rig.place)).state == "off"


async def _a_switch_left_waiting_then_a_newer_one_done(rig, *, answered: bool) -> None:
    await _on(rig)
    await _session(rig)
    async with rig.manager._locks.install(rig.place):
        assert (await _switch(rig, model="model-b")).status_code == 200
    assert (await _rows(rig))[-1]["placeOff"] == "waiting"
    if answered:  # its answer came: its row ended, its turn off still waits
        async with _db() as s:
            first = (await s.exec(select(ChatEvent).where(ChatEvent.chat_id == rig.chat.id,
                                                          ChatEvent.kind == chat_switch.SWITCH_KIND))).one()
            await chat_switch._set_payload(s, first, status="done")
            await s.commit()
    assert (await _switch(rig, model="model-c")).status_code == 200
    assert (await _rows(rig))[-1]["placeOff"] == "done" and (await row(rig.place)).state == "off"
    await _on(rig)  # started again, with model-c


async def test_a_superseded_switch_turns_the_place_off_no_more(rig):
    await _a_switch_left_waiting_then_a_newer_one_done(rig, answered=False)
    assert [p["placeOff"] for p in await _rows(rig)] == ["superseded", "done"]
    assert await chat_switch.follow_place_switches() == 0
    assert (await row(rig.place)).state == "on", "the newer switch is done"


async def test_the_round_takes_only_the_newest_switch_of_a_chat(rig):
    await _a_switch_left_waiting_then_a_newer_one_done(rig, answered=True)
    assert await chat_switch.follow_place_switches() == 0
    assert (await row(rig.place)).state == "on", "the newer switch is done"
    assert [p["placeOff"] for p in await _rows(rig)] == ["superseded", "done"], "and it waits no more"


async def _asked(rig) -> None:
    """What the place's entrypoint does at its start."""
    r = await rig.client.get(SETTINGS, headers={"Authorization": f"Bearer {await _token(rig)}"})
    assert r.status_code == 200, r.text


async def test_a_switch_without_a_session_whose_turn_off_was_refused_is_tried_again(rig):
    """No session: no row to remember it. The round compares what the place
    was told at its start with what it should run with."""
    await _on(rig)
    await _asked(rig)
    async with rig.manager._locks.install(rig.place):
        r = await _switch(rig, model="model-b")
        assert r.json()["path"] == "not_started" and (await row(rig.place)).state == "on"
    await rig.manager.follow_switches()
    assert (await row(rig.place)).state == "off", "it was told the old model"
    await _on(rig)
    await rig.manager.follow_switches()
    assert (await row(rig.place)).state == "on", "not asked since its turn off: nothing to compare, once"
    await _asked(rig)
    await rig.manager.follow_switches()
    assert (await row(rig.place)).state == "on", "told what it should run with"


async def test_a_place_never_asked_or_told_the_same_is_never_turned_off_by_the_round(rig):
    await _on(rig)
    await rig.manager.follow_switches()
    assert (await row(rig.place)).state == "on", "never asked: nothing to compare"
    await _asked(rig)
    await rig.manager.follow_switches()
    assert (await row(rig.place)).state == "on"


async def test_a_list_that_did_not_go_out_is_put_right_by_the_next_reconcile(rig):
    await _on(rig)
    await _session(rig)
    rig.guard.down = True
    assert (await _switch(rig, model="model-b")).status_code == 200
    assert (await _chat(rig)).model == "model-b"
    rig.guard.down = False
    await _on(rig)
    await rig.manager.reconcile()
    assert _listed(rig)[str(rig.place)] == "model-b"


# ── what stays refused ───────────────────────────────────────────────────


async def test_another_harness_stays_refused(rig):
    """A place runs omp: moving the chat to another harness stays ``in_a_place``."""
    await _on(rig)
    async with _db() as s:
        claude = Runtime(slug="rt-claude", display_name="Cloud", runtime_type="anthropic",
                         endpoint="https://api.anthropic.com", model_identifier="claude-x", enabled=True)
        s.add(claude)
        await s.commit()
    r = await rig.client.post(SWITCH.format(rig.chat.id), headers=rig.auth,
                              json={"harness": "claude", "runtimeId": str(claude.id)})
    assert r.status_code == 409 and r.json()["detail"]["code"] == "in_a_place", r.text
    assert (await _chat(rig)).harness == "omp"


async def test_a_runtime_the_guard_cannot_reach_is_refused_before_anything(rig):
    await _on(rig)
    async with _db() as s:
        bad = await s.get(type(rig.other), rig.other.id)
        bad.endpoint = "http://127.0.0.1:8000/v1"
        s.add(bad)
        await s.commit()
    lists = len(rig.guard.lists)
    r = await _switch(rig, runtimeId=str(rig.other.id))
    assert r.status_code == 409 and r.json()["detail"]["code"] == "runtime_not_reachable_for_places", r.text
    assert (await _chat(rig)).runtime_id == rig.runtime.id and len(rig.guard.lists) == lists


async def test_the_place_driver_is_still_never_asked(rig, monkeypatch):
    """The switch of a place chat goes through the place, never the agent's
    daemon: ``in_a_place`` stays for the driver and for moving a chat."""
    from app.services.acp_chat_chats import OmpChatDriver

    async def never(*a, **k):
        raise AssertionError("asked")

    for name in ("is_busy", "set_model", "start", "stop_turn"):
        monkeypatch.setattr(OmpChatDriver, name, never)
    await _on(rig)
    await _session(rig)
    assert (await _switch(rig, model="model-b")).status_code == 200


# ── what the place asks at its start ─────────────────────────────────────


async def _token(rig) -> str:
    async with _db() as s:
        return await place_tokens.issue(s, await s.get(ChatPlace, rig.place))


async def test_the_place_asks_for_its_model_and_window_with_its_own_token(rig):
    token = await _token(rig)
    async with _db() as s:
        rt = await s.get(type(rig.runtime), rig.runtime.id)
        rt.max_context_len = 131072
        s.add(rt)
        await s.commit()
    r = await rig.client.get(SETTINGS, headers={"Authorization": f"Bearer {token}"})
    assert r.status_code == 200, r.text
    got = r.json()
    assert got["model"] == MODEL_ID and got["contextWindow"] == 131072
    assert isinstance(got["maxTokens"], int) and set(got) == {"model", "contextWindow", "maxTokens", "thinkingBudget", "modelInput"}
    async with _db() as s:
        chat = await s.get(Chat, rig.chat.id)
        chat.model = "model-b"
        s.add(chat)
        await s.commit()
    assert (await rig.client.get(SETTINGS, headers={"Authorization": f"Bearer {token}"})).json()["model"] == "model-b"


async def test_the_place_is_told_whether_its_model_sees_pictures(rig):
    """Without this omp in the place counts the model as text only, and an
    attached picture reaches nobody."""
    token = await _token(rig)

    async def asked() -> str:
        return (await rig.client.get(SETTINGS, headers={"Authorization": f"Bearer {token}"})).json()["modelInput"]

    assert await asked() == "text"
    async with _db() as s:
        rt = await s.get(type(rig.runtime), rig.runtime.id)
        rt.supports_vision = True
        s.add(rt)
        await s.commit()
        env = await rig.manager._environment(s, await s.get(ChatPlace, rig.place), MODEL_ID)
    assert await asked() == "text,image"
    assert env["OMP_MODEL_INPUT"] == "text,image", "the fallback of its start says the same"


async def test_a_runtime_without_a_window_says_null_not_an_old_value(rig):
    token = await _token(rig)
    got = (await rig.client.get(SETTINGS, headers={"Authorization": f"Bearer {token}"})).json()
    assert got["contextWindow"] is None and got["maxTokens"] is None


async def test_only_a_place_token_gets_an_answer(rig):
    assert (await rig.client.get(SETTINGS, headers=rig.auth)).status_code in (401, 403)
    assert (await rig.client.get(SETTINGS, headers={"Authorization": "Bearer mcp_" + "x" * 40})).status_code in (401, 403)
    assert (await rig.client.get(SETTINGS)).status_code in (401, 403)


async def test_a_place_whose_chat_has_no_runtime_says_so(rig):
    token = await _token(rig)
    async with _db() as s:
        chat = await s.get(Chat, rig.chat.id)
        chat.runtime_id = None
        s.add(chat)
        await s.commit()
    r = await rig.client.get(SETTINGS, headers={"Authorization": f"Bearer {token}"})
    assert r.status_code == 404 and r.json()["detail"]["code"] == "no_runtime"


async def test_the_guard_entry_takes_the_chats_model(rig):
    await _on(rig)
    assert _listed(rig)[str(rig.place)] == MODEL_ID
    async with _db() as s:
        chat = await s.get(Chat, rig.chat.id)
        chat.model = "model-b"
        s.add(chat)
        await s.commit()
        entry = await rig.manager._entry(s, await s.get(ChatPlace, rig.place))
    assert entry.model_id == "model-b"



async def test_a_new_place_has_its_runtimes_window_in_its_environment(rig):
    """The fallback of its start: the values as an omp agent gets them,
    whatever harness the runtime's protocol suggests."""
    async with _db() as s:
        rt = await s.get(type(rig.runtime), rig.runtime.id)
        rt.max_context_len = 131072
        s.add(rt)
        await s.commit()
    await _on(rig)
    run = next(c for c in rig.docker.calls if c[0] == "run")
    assert "OMP_CONTEXT_WINDOW=131072" in run and any(a.startswith("OMP_MAX_TOKENS=") for a in run), run


async def test_with_places_switched_off_it_is_refused_as_a_send(rig, monkeypatch):
    await _on(rig)
    monkeypatch.setattr(settings, "places_per_chat", False)
    calls = len(rig.docker.calls)
    r = await _switch(rig, model="model-b")
    assert r.status_code == 409 and r.json()["detail"]["code"] == "place_off", r.text
    assert (await _chat(rig)).model is None and len(rig.docker.calls) == calls
