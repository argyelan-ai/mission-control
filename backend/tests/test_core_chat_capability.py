"""One chat view: the server says per agent whether a chat of the chat core
can begin with it (``can_start_core_chat``), so the client never compares
harness names. The rule is the one the creation applies before there is a
chat: the agent's program writes a journal (its adapter has journal files)
and its chat runs on the headless service, and the record is on."""
from __future__ import annotations

import pytest

from app.config import settings
from app.services import acp_chat_chats


@pytest.mark.parametrize(
    ("harness", "runtime", "record_on", "expected"),
    [
        ("omp", "cli-bridge", True, True),
        ("omp", "cli-bridge", False, False),
        ("claude", "cli-bridge", True, False),
        ("hermes", "host", True, False),
    ],
)
async def test_agent_row_says_whether_a_core_chat_can_begin(
    auth_client, make_agent, monkeypatch, harness, runtime, record_on, expected
):
    monkeypatch.setattr(settings, "chat_record_enabled", record_on, raising=False)
    monkeypatch.setattr(settings, "hermes_driver", "acp")
    agent = await make_agent(name=f"Core cap {harness} {record_on}", harness=harness, agent_runtime=runtime)

    detail = (await auth_client.get(f"/api/v1/agents/{agent.id}")).json()
    assert detail["can_start_core_chat"] is expected
    assert acp_chat_chats.can_start_core_chat(agent) is expected
    listed = (await auth_client.get("/api/v1/agents")).json()
    rows = listed if isinstance(listed, list) else listed.get("items", listed.get("agents", []))
    row = next(a for a in rows if a["id"] == str(agent.id))
    assert row["can_start_core_chat"] is expected
