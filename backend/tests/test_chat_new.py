"""What a chat that is not made yet can ask (``/chat-record/new-chat/{agent}``).

The empty chat view needs the chat's settings, commands, files and an upload
before the first message. Nothing is made for that: no chat row, no session.
"""
from __future__ import annotations

import pytest
from sqlmodel import select

from app import database
from app.config import settings
from app.models.chat_record import Chat
from app.models.reference_file import ReferenceFile
from app.routers import chat_new
from app.services import acp_chat_chats, agent_chat_input
from app.services.chat_core import read
from tests.test_chat_core_read import _user
from tests.test_chat_core_write import _db
from tests.test_chat_record import flag_on, host_home  # noqa: F401 — fixtures used by name

pytestmark = [pytest.mark.asyncio, pytest.mark.usefixtures("flag_on", "host_home")]

BASE = "/api/v1/chat-record/new-chat"


@pytest.fixture
async def agent(make_agent, monkeypatch):
    monkeypatch.setattr(database, "async_session_maker", _db)
    monkeypatch.setattr(settings, "chat_core_mode", "on")
    a = await make_agent(name="Omp", slug="omp-a", harness="omp", sealed=False)
    return a


async def _chats() -> int:
    async with _db() as s:
        return len((await s.exec(select(Chat))).all())


async def test_the_state_is_what_a_new_chat_begins_with_and_makes_nothing(client, agent, monkeypatch):
    options = [
        {"id": "model", "category": "model", "currentValue": "m-1", "options": [{"value": "m-1", "name": "M 1"}]},
        {"id": "thinking", "category": "thought_level", "currentValue": "high",
         "options": [{"value": "low", "name": "Low"}, {"value": "high", "name": "High"}]},
    ]
    monkeypatch.setattr("app.services.acp_chat_transport.read_acp_chat_state", lambda _a: {"newChat": options})
    _u, auth = await _user(role="admin")
    got = await client.get(f"{BASE}/{agent.id}/state", headers=auth)
    assert got.status_code == 200, got.text
    doc = got.json()
    assert doc["settingsFrom"] == "agent"
    # Nothing is confirmed before a program runs; what there is to choose from is said.
    row = next(o for o in doc["options"] if o["category"] == "thought_level")
    assert [c["value"] for c in row["choices"]] == ["low", "high"]
    # Nobody waits for it: idle, not unknown; and this person may write.
    assert (doc["working"], doc["turn"]["status"], doc["canSend"], doc["paused"]) == ("no", "idle", True, False)
    assert await _chats() == 0


async def test_the_same_agent_gives_the_same_chat_to_be():
    class A:
        id = __import__("uuid").uuid4()
        harness = "omp"
        workspace_path = None
        agent_runtime = "cli-bridge"

    assert read.chat_to_be(A).id == read.chat_to_be(A).id


async def test_commands_are_those_of_the_agents_program(client, agent, monkeypatch):
    async def reported(_agent):
        return {"slashCommands": [{"name": "build", "description": "Build it"}, {"name": "new", "description": "own"}]}

    monkeypatch.setattr(agent_chat_input, "slash_command_capabilities", reported)
    _u, auth = await _user(role="admin")
    got = await client.get(f"{BASE}/{agent.id}/commands", headers=auth)
    assert (got.status_code, got.json()) == (200, {"commands": [{"name": "build", "description": "Build it"}]})
    assert await _chats() == 0


async def test_a_file_is_taken_for_the_agent_and_makes_no_chat(client, agent, tmp_path, monkeypatch):
    monkeypatch.setattr(settings, "home_host", str(tmp_path))
    _u, auth = await _user(role="admin")
    got = await client.post(f"{BASE}/{agent.id}/attachments", headers=auth, files={"file": ("a.png", b"png", "image/png")})
    assert got.status_code == 201, got.text
    async with _db() as s:
        ref = (await s.exec(select(ReferenceFile))).one()
    assert (str(ref.id), ref.agent_id) == (got.json()["id"], agent.id)
    assert await _chats() == 0


async def test_files_without_a_folder_say_so(client, agent):
    _u, auth = await _user(role="admin")
    got = await client.get(f"{BASE}/{agent.id}/files", headers=auth)
    assert got.status_code in (200, 404)
    if got.status_code == 404:
        assert got.json() == {"detail": {"reason": "no_workspace"}}


async def test_only_admins_and_only_agents_the_core_can_hold(client, agent, monkeypatch):
    _u, viewer = await _user(role="viewer")
    assert (await client.get(f"{BASE}/{agent.id}/state", headers=viewer)).status_code == 403
    _u, auth = await _user(role="admin")
    assert (await client.get(f"{BASE}/{__import__('uuid').uuid4()}/state", headers=auth)).json() == {"detail": {"reason": "chat_gone"}}
    monkeypatch.setattr(acp_chat_chats, "can_start_core_chat", lambda _a: False)
    assert (await client.get(f"{BASE}/{agent.id}/state", headers=auth)).json() == {"detail": {"reason": "unsupported"}}


async def test_not_while_the_core_is_off(client, agent, monkeypatch):
    _u, auth = await _user(role="admin")
    monkeypatch.setattr(settings, "chat_core_mode", "off")
    assert (await client.get(f"{BASE}/{agent.id}/state", headers=auth)).json() == {"detail": {"reason": "unsupported"}}


async def test_the_routes_need_a_login(client, agent):
    for path in ("state", "commands", "files"):
        assert (await client.get(f"{BASE}/{agent.id}/{path}")).status_code in (401, 403)


async def test_the_model_it_will_run_with_is_the_one_of_the_agents_runtime(client, make_agent, monkeypatch):
    """What the first message runs with is what a chat made now would follow:
    the runtime's model. (The row stayed empty when the chat to be had no
    runtime of its own.)"""
    from sqlmodel.ext.asyncio.session import AsyncSession

    from app.models.runtime import Runtime
    from tests.conftest import test_engine

    monkeypatch.setattr(database, "async_session_maker", _db)
    monkeypatch.setattr(settings, "chat_core_mode", "on")
    async with AsyncSession(test_engine, expire_on_commit=False) as s:
        rt = Runtime(slug="rt-new", display_name="rt-new", runtime_type="vllm_docker", endpoint="http://x", model_identifier="deepseek-v4", enabled=True)
        s.add(rt)
        await s.commit()
        await s.refresh(rt)
    agent = await make_agent(name="Omp", slug="omp-r", harness="omp", sealed=False, runtime_id=rt.id)
    options = [
        {"id": "model", "category": "model", "currentValue": "mc-openai/deepseek-v4", "options": [{"value": "mc-openai/deepseek-v4", "name": "DS"}]},
        {"id": "thinking", "category": "thought_level", "currentValue": "high", "options": [{"value": "low", "name": "Low"}, {"value": "high", "name": "High"}]},
    ]
    monkeypatch.setattr("app.services.acp_chat_transport.read_acp_chat_state", lambda _a: {"newChat": options})
    _u, auth = await _user(role="admin")
    doc = (await client.get(f"{BASE}/{agent.id}/state", headers=auth)).json()
    assert doc["settingsFrom"] == "agent"
    assert doc["model"]["requested"] == "deepseek-v4"
    # What the last new chat of this agent ran with, as it will begin.
    assert doc["effort"]["confirmed"] == "high"
