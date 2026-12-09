"""MCP tool `web_search` in scripts/mc-mcp.py (web-search module).

Same proxy as `mc search`: one GET /api/v1/search — as the agent with its own
token in agent mode, as the operator in operator mode. A guest session
(ADR-100, comms:talk only) does not get the tool.
"""
from __future__ import annotations

import json

from tests.test_mc_mcp_agent_mode import (  # noqa: F401 — fixtures
    AGENT_TOKEN,
    FakeMC,
    _load,
    _tool_names,
    _unwrap,
    agent_mod,
    operator_mod,
)

ANSWER = {
    "query": "DGX Spark",
    "count": 2,
    "results": [
        {"title": "DGX Spark", "url": "https://example.com/a", "snippet": "A small box."},
        {"title": "Review", "url": "https://example.org/b", "snippet": ""},
    ],
}


def test_agent_mode_offers_web_search(agent_mod):
    assert "web_search" in _tool_names(agent_mod)


def test_operator_mode_offers_web_search(operator_mod):
    assert "web_search" in _tool_names(operator_mod)


def test_guest_session_does_not_get_web_search(monkeypatch, tmp_path):
    session = tmp_path / "session.json"
    session.write_text(json.dumps({"token": "mcs_x"}))
    monkeypatch.delenv("MC_AGENT_TOKEN", raising=False)
    monkeypatch.delenv("MC_AGENT_ENV_FILE", raising=False)
    monkeypatch.setenv("MC_COMMS_SESSION_FILE", str(session))
    assert "web_search" not in _tool_names(_load(tmp_path))


def test_agent_web_search_calls_the_proxy_as_the_agent(agent_mod, monkeypatch):
    fake = FakeMC(overrides={("GET", "/api/v1/search"): (200, ANSWER)}).install(agent_mod, monkeypatch)
    out = _unwrap(agent_mod.web_search)(query="DGX Spark", lang="de", n=3)
    assert fake.paths() == ["/api/v1/search"]
    call = fake.calls[0]
    assert call["headers"]["Authorization"] == f"Bearer {AGENT_TOKEN}"
    assert call["params"] == {"q": "DGX Spark", "n": 3, "lang": "de"}
    assert "1. DGX Spark" in out and "https://example.com/a" in out and "A small box." in out
    assert "2. Review" in out
    assert "cite" in out.lower()


def test_web_search_caps_n_and_refuses_empty(agent_mod, monkeypatch):
    fake = FakeMC(overrides={("GET", "/api/v1/search"): (200, ANSWER)}).install(agent_mod, monkeypatch)
    assert "empty" in _unwrap(agent_mod.web_search)(query="  ").lower()
    assert fake.calls == []
    _unwrap(agent_mod.web_search)(query="x", n=99)
    assert fake.calls[0]["params"]["n"] == 20


def test_web_search_engine_down_is_reported(agent_mod, monkeypatch):
    FakeMC(overrides={("GET", "/api/v1/search"): (
        503, {"detail": "Web search engine not reachable."})}).install(agent_mod, monkeypatch)
    out = _unwrap(agent_mod.web_search)(query="x")
    assert "503" in out and "not reachable" in out


def test_web_search_no_hits(agent_mod, monkeypatch):
    FakeMC(overrides={("GET", "/api/v1/search"): (
        200, {"query": "zzz", "count": 0, "results": []})}).install(agent_mod, monkeypatch)
    assert "No results" in _unwrap(agent_mod.web_search)(query="zzz")


def test_operator_web_search_uses_the_operator_path(operator_mod, monkeypatch):
    fake = FakeMC(overrides={("GET", "/api/v1/search"): (200, ANSWER)}).install(operator_mod, monkeypatch)
    out = _unwrap(operator_mod.web_search)(query="DGX Spark")
    assert fake.paths() == ["/api/v1/search"]
    assert fake.calls[0]["headers"]["Authorization"].startswith("Bearer ")
    assert fake.calls[0]["headers"]["Authorization"] != f"Bearer {AGENT_TOKEN}"
    assert "DGX Spark" in out
