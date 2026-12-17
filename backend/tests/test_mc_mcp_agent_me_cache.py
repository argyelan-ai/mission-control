"""ADR-110 S2r3 — mc-mcp asks ``GET /agent/me`` once per process.

S2r3 (2026-12-17): every MC tool call of a sealed place first asked
``/agent/me`` (68 of 158 GETs, 0.6–6 s each under load). Who the token is,
its board, id, scopes and seal do not change while the process lives, so the
first good answer is kept. An error (401/403) is reported as is and never
kept — the next call asks again, as the agent, never as the operator.
"""
from __future__ import annotations

import pytest

from tests.test_mc_mcp_agent_mode import AGENT_TOKEN, BOARD, FakeMC
from tests.test_mc_mcp_tool_catalog import _load

ME = "/api/v1/agent/me"
SEALED_ME = {"id": "agent-1", "board_id": BOARD, "sealed": True,
             "effective_scopes": ["tasks:read", "project:read", "chat:session", "heartbeat"]}


def _me_calls(fake: FakeMC) -> int:
    return sum(1 for c in fake.calls if c["method"] == "GET" and c["path"] == ME)


@pytest.fixture
def sealed(monkeypatch, tmp_path):
    return _load(monkeypatch, tmp_path, {"MC_AGENT_TOKEN": AGENT_TOKEN, "MC_SEAL_PROFILE": "sealed.reader"},
                 name="mc_mcp_me_cache_sealed")


@pytest.fixture
def agent(monkeypatch, tmp_path):
    return _load(monkeypatch, tmp_path, {"MC_AGENT_TOKEN": AGENT_TOKEN}, name="mc_mcp_me_cache_agent")


def test_sealed_session_asks_agent_me_once(sealed, monkeypatch):
    fake = FakeMC(overrides={("GET", ME): (200, SEALED_ME)}).install(sealed, monkeypatch)
    assert sealed._settle_tools() == "sealed"
    for _ in range(5):
        out = sealed.mc_tasks()
        assert "Card one" in out
    sealed.mc_tasks(status="review")
    fake.assert_agent_only()
    assert _me_calls(fake) == 1
    assert len([c for c in fake.calls if c["path"].endswith("/tasks")]) == 6


def test_plain_agent_asks_agent_me_once_across_tools(agent, monkeypatch):
    fake = FakeMC().install(agent, monkeypatch)
    assert agent._settle_tools() == "agent"
    for _ in range(4):
        agent.mc_tasks()
    agent.mc_agents()
    fake.assert_agent_only()
    assert _me_calls(fake) == 1


@pytest.mark.parametrize("status", [401, 403])
def test_refusal_is_reported_never_kept_never_operator(agent, monkeypatch, status):
    fake = FakeMC(overrides={("GET", ME): (status, {"detail": "nope"})}).install(agent, monkeypatch)
    for _ in range(3):
        out = agent.mc_tasks()
        assert f"HTTP {status}" in out
    fake.assert_agent_only()  # every call carried the agent token, none the admin path
    assert _me_calls(fake) == 3  # not cached: each call asks again


def test_a_good_answer_after_a_refusal_is_kept(agent, monkeypatch):
    fake = FakeMC(overrides={("GET", ME): (503, {"detail": "busy"})}).install(agent, monkeypatch)
    assert "HTTP 503" in agent.mc_tasks()
    fake.overrides.pop(("GET", ME))
    agent.mc_tasks()
    agent.mc_tasks()
    assert _me_calls(fake) == 2


def test_current_card_is_read_fresh(agent, monkeypatch):
    """The agent's current card changes during a session: never cached."""
    import inspect
    src = inspect.getsource(agent._active_card)
    assert '_agent_call("GET", "/agent/me")' in src and "_agent_me()" not in src
