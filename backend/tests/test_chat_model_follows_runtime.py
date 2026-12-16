"""A chat follows its runtime's model unless someone picked one for it.

Live 16.12.2026: a further omp chat created on 12.12. carried
``chats.model = 'GLM-5.3-Flash-EXL3'`` (copied from the agent at creation).
The runtime switched to DeepSeek on 15.12.; the agent row followed, the chat
row did not — the chat still said GLM while DeepSeek answered.

Rule: ``chats.model`` NULL = the chat follows its runtime; a value = an
explicit pick (a chat switch). What the chat shows is derived: the pick, else
the runtime's current model, else — only when the chat runs on the agent's
own runtime — the agent's model, else nothing (never a stale name).
"""
from __future__ import annotations

import uuid

import pytest
from sqlmodel.ext.asyncio.session import AsyncSession

from app.models.chat_record import Chat
from app.models.runtime import Runtime
from app.services import chat_record, chat_switch
from app.services.chat_switch import SwitchError
from tests.conftest import test_engine
from tests.test_chat_record import flag_on, host_home  # noqa: F401 — fixtures used by name
from tests.test_chat_switch import _User, driver  # noqa: F401 — fixture used by name

_BASE = "/api/v1/chat-record"
OLD, NEW = "Old-Model-1", "New-Model-2"


async def _runtime(slug: str, model: str | None) -> Runtime:
    async with AsyncSession(test_engine, expire_on_commit=False) as s:
        rt = Runtime(id=uuid.uuid4(), slug=slug, display_name=slug, runtime_type="vllm_docker",
                     endpoint=f"http://{slug}.invalid/v1", model_identifier=model)
        s.add(rt)
        await s.commit()
        return rt


async def _set_runtime_model(rt_id, model):
    async with AsyncSession(test_engine) as s:
        rt = await s.get(Runtime, rt_id)
        rt.model_identifier = model
        s.add(rt)
        await s.commit()


async def _view(chat_id) -> dict:
    async with AsyncSession(test_engine) as s:
        return await chat_record.chat_view(s, await s.get(Chat, chat_id))


async def _omp_chat(make_agent, rt, *, agent_model=OLD):
    agent = await make_agent(name="Omp", slug=f"omp-{uuid.uuid4().hex[:6]}", harness="omp",
                             runtime_id=rt.id, model=agent_model)
    async with AsyncSession(test_engine, expire_on_commit=False) as s:
        chat = await chat_record.create_chat(s, _User(), agent, title="GTA")
        await s.commit()
    return agent, chat


async def test_a_new_chat_follows_its_runtime(make_agent):
    rt = await _runtime("slot-a", OLD)
    _agent, chat = await _omp_chat(make_agent, rt)
    assert chat.model is None, "a new chat must not freeze the agent's model of today"
    assert (await _view(chat.id))["model"] == OLD
    await _set_runtime_model(rt.id, NEW)  # the recipe switch
    view = await _view(chat.id)
    assert view["model"] == NEW and view["modelPinned"] is False


async def test_the_agents_own_chat_follows_too(make_agent):
    rt = await _runtime("slot-b", OLD)
    agent = await make_agent(name="Omp", slug="omp-default", harness="omp", runtime_id=rt.id, model=OLD)
    async with AsyncSession(test_engine, expire_on_commit=False) as s:
        default = await chat_record.ensure_agent_chat(s, agent)
        await s.commit()
    assert default.model is None
    await _set_runtime_model(rt.id, NEW)
    assert (await _view(default.id))["model"] == NEW


async def test_a_picked_model_stays_when_the_runtime_moves(make_agent):
    rt = await _runtime("slot-c", OLD)
    _agent, chat = await _omp_chat(make_agent, rt)
    async with AsyncSession(test_engine) as s:
        row = await s.get(Chat, chat.id)
        row.model = "picked-by-hand"
        s.add(row)
        await s.commit()
    await _set_runtime_model(rt.id, NEW)
    view = await _view(chat.id)
    assert view["model"] == "picked-by-hand" and view["modelPinned"] is True


async def test_unknown_is_shown_as_unknown_not_as_a_stale_name(make_agent):
    """A chat moved to another runtime that names no model: the agent's model
    belongs to the agent's runtime, not to this chat — show nothing."""
    home = await _runtime("slot-d", NEW)
    other = await _runtime("cloud-e", None)
    _agent, chat = await _omp_chat(make_agent, home, agent_model=OLD)
    async with AsyncSession(test_engine) as s:
        row = await s.get(Chat, chat.id)
        row.runtime_id = other.id
        s.add(row)
        await s.commit()
    assert (await _view(chat.id))["model"] is None


async def test_without_a_runtime_model_the_agents_model_on_the_same_runtime_counts(make_agent):
    """Claude-style runtimes name no model; the agent's own model is what the
    harness runs on that runtime."""
    rt = await _runtime("anthropic-f", None)
    _agent, chat = await _omp_chat(make_agent, rt, agent_model="opus")
    assert (await _view(chat.id))["model"] == "opus"


async def test_list_and_history_show_the_runtime_model(flag_on, host_home, make_agent, auth_client):  # noqa: F811
    rt = await _runtime("slot-g", OLD)
    agent, chat = await _omp_chat(make_agent, rt)
    await _set_runtime_model(rt.id, NEW)
    listed = (await auth_client.get(f"{_BASE}/chats", params={"agentId": str(agent.id)})).json()["chats"]
    mine = next(c for c in listed if c["id"] == str(chat.id))
    assert mine["model"] == NEW and mine["modelPinned"] is False
    hist = (await auth_client.get(f"{_BASE}/chats/{chat.id}/history")).json()
    assert hist["chat"]["model"] == NEW and hist["chat"]["modelPinned"] is False


async def test_asking_for_the_model_a_following_chat_already_runs_is_no_change(flag_on, make_agent, driver):  # noqa: F811
    rt = await _runtime("slot-h", NEW)
    _agent, chat = await _omp_chat(make_agent, rt, agent_model=NEW)
    async with AsyncSession(test_engine, expire_on_commit=False) as s:
        row = await s.get(Chat, chat.id)
        with pytest.raises(SwitchError) as err:
            await chat_switch.request_switch(s, _User(), row, harness="omp", runtime_id=rt.id, model=NEW)
    assert err.value.code == "no_change"
    assert driver.calls == []


async def test_switch_back_returns_a_following_chat_to_following(flag_on, make_agent, driver):  # noqa: F811
    """The switch card names the model the chat ran (the runtime's, not the
    session row's start value), and going back does not pin it."""
    from tests.test_chat_switch import _back, _chat, _report, _switch, _world

    _agent, chat, rts = await _world(make_agent)
    await _set_runtime_model(rts["local"].id, NEW)
    out = await _switch(chat.id, harness="omp", runtime_id=rts["cloud"].id, model="gpt-x")
    assert out["from"]["model"] == NEW and out["from"]["followsRuntime"] is True
    await _report(chat.id, out["eventId"], status="done", native_resume=True)
    assert (await _chat(chat.id)).model == "gpt-x"

    back = await _back(chat.id)
    assert back["to"]["model"] is None
    await _report(chat.id, back["eventId"], status="done")
    after = await _chat(chat.id)
    assert (after.runtime_id, after.model) == (rts["local"].id, None)
    assert (await _view(chat.id))["model"] == NEW
