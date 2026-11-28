"""GET /api/v1/search — MC's proxy to a SearXNG engine (web-search module).

The backend calls the engine at ``settings.search_url`` and returns only
title / url / snippet, so agents need no network route to the engine and
the operator changes the engine in one place. The stub engine below is an
``httpx.MockTransport`` — no network.
"""
import uuid

import httpx
import pytest
from sqlmodel.ext.asyncio.session import AsyncSession

from app.auth import generate_agent_token
from app.config import settings
from app.models.agent import Agent
from app.routers import search as search_router

ENGINE = "http://search-engine.test:8080"

SEARX_ANSWER = {
    "query": "dgx spark",
    "results": [
        {"title": "  DGX Spark  ", "url": "https://example.com/a",
         "content": "First   snippet\nwith newline", "engine": "duckduckgo",
         "score": 3.2, "parsed_url": ["https", "example.com"], "cookie": "x"},
        {"title": "Duplicate", "url": "https://example.com/a", "content": "dup"},
        {"title": "Second", "url": "https://example.org/b", "content": "x" * 900},
        {"title": "Not web", "url": "javascript:alert(1)", "content": "bad"},
        {"title": "Third", "url": "http://example.net/c", "content": ""},
    ],
    "number_of_results": 5,
}


@pytest.fixture
def engine(monkeypatch):
    """A stub SearXNG; records each request it gets."""
    seen: list[httpx.Request] = []
    state = {"handler": lambda req: httpx.Response(200, json=SEARX_ANSWER)}

    def _handle(req: httpx.Request) -> httpx.Response:
        seen.append(req)
        return state["handler"](req)

    monkeypatch.setattr(settings, "search_url", ENGINE)
    monkeypatch.setattr(search_router, "_TRANSPORT", httpx.MockTransport(_handle))
    return seen, state


async def test_results_are_stripped_to_title_url_snippet(auth_client, engine):
    seen, _ = engine
    r = await auth_client.get("/api/v1/search", params={"q": "dgx spark"})
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["query"] == "dgx spark"
    results = body["results"]
    # duplicate url and the non-http url are dropped, order kept
    assert [x["url"] for x in results] == [
        "https://example.com/a", "https://example.org/b", "http://example.net/c",
    ]
    for item in results:
        assert set(item) == {"title", "url", "snippet"}
    assert results[0]["title"] == "DGX Spark"
    assert results[0]["snippet"] == "First snippet with newline"
    assert len(results[1]["snippet"]) <= search_router.SNIPPET_MAX + 1
    assert body["count"] == 3
    # the engine was asked for JSON at its /search path
    assert len(seen) == 1
    assert seen[0].url.path == "/search"
    assert seen[0].url.params["format"] == "json"
    assert seen[0].url.params["q"] == "dgx spark"
    # the engine address never reaches the caller
    assert ENGINE not in r.text and "search-engine.test" not in r.text


async def test_n_caps_results_and_lang_is_passed(auth_client, engine):
    seen, _ = engine
    r = await auth_client.get("/api/v1/search", params={"q": "x", "n": 1, "lang": "de"})
    assert r.status_code == 200
    assert len(r.json()["results"]) == 1
    assert seen[0].url.params["language"] == "de"


async def test_n_above_max_is_refused(auth_client, engine):
    r = await auth_client.get("/api/v1/search", params={"q": "x", "n": search_router.MAX_RESULTS + 1})
    assert r.status_code == 422


async def test_bad_lang_is_refused(auth_client, engine):
    r = await auth_client.get("/api/v1/search", params={"q": "x", "lang": "de;rm"})
    assert r.status_code == 422


async def test_empty_query_is_refused(auth_client, engine):
    r = await auth_client.get("/api/v1/search", params={"q": "   "})
    assert r.status_code == 422


async def test_engine_down_gives_clear_503(auth_client, engine):
    _, state = engine

    def down(req):
        raise httpx.ConnectError("connection refused", request=req)

    state["handler"] = down
    r = await auth_client.get("/api/v1/search", params={"q": "x"})
    assert r.status_code == 503
    detail = r.json()["detail"]
    assert "not reachable" in detail
    assert "SEARCH_URL" in detail and "--profile search" in detail
    assert "search-engine.test" not in detail


async def test_engine_timeout_gives_504(auth_client, engine):
    _, state = engine

    def slow(req):
        raise httpx.ReadTimeout("timed out", request=req)

    state["handler"] = slow
    r = await auth_client.get("/api/v1/search", params={"q": "x"})
    assert r.status_code == 504
    assert "did not answer" in r.json()["detail"]


async def test_engine_refusing_json_says_how_to_fix(auth_client, engine):
    _, state = engine
    state["handler"] = lambda req: httpx.Response(403, text="Forbidden")
    r = await auth_client.get("/api/v1/search", params={"q": "x"})
    assert r.status_code == 502
    assert "json" in r.json()["detail"].lower()


async def test_engine_garbage_gives_502(auth_client, engine):
    _, state = engine
    state["handler"] = lambda req: httpx.Response(200, text="<html>not json</html>")
    r = await auth_client.get("/api/v1/search", params={"q": "x"})
    assert r.status_code == 502


async def test_search_not_configured_gives_503(auth_client, monkeypatch):
    monkeypatch.setattr(settings, "search_url", "")
    r = await auth_client.get("/api/v1/search", params={"q": "x"})
    assert r.status_code == 503
    assert "not set up" in r.json()["detail"]


async def test_agent_token_may_search(client, engine, async_session: AsyncSession):
    raw, token_hash = generate_agent_token()
    agent = Agent(name=f"A-{uuid.uuid4().hex[:6]}", agent_runtime="cli-bridge",
                  agent_token_hash=token_hash)
    async_session.add(agent)
    await async_session.commit()
    r = await client.get("/api/v1/search", params={"q": "x"},
                         headers={"Authorization": f"Bearer {raw}"})
    assert r.status_code == 200, r.text
    assert r.json()["count"] == 3


async def test_no_token_is_refused(client, engine):
    r = await client.get("/api/v1/search", params={"q": "x"})
    assert r.status_code == 401


async def test_query_is_not_logged(auth_client, engine, caplog):
    secret_words = "very-private-query-words"
    with caplog.at_level("DEBUG"):
        await auth_client.get("/api/v1/search", params={"q": secret_words})
    assert secret_words not in caplog.text


@pytest.mark.parametrize("line,kept", [
    ('"GET /api/v1/search?q=private+words&n=3 HTTP/1.1" 200', "&n=3"),
    ("HTTP Request: GET http://engine:8080/search?q=private%20words&format=json", "&format=json"),
    ("GET /api/v1/search?lang=de&q=private-words", "lang=de&"),
])
def test_log_redaction_hides_the_search_words(line, kept):
    from app.log_redaction import redact_secrets
    out = redact_secrets(line)
    assert "private" not in out
    assert "q=<REDACTED>" in out
    assert kept in out


def test_log_redaction_leaves_other_q_params_alone():
    from app.log_redaction import redact_secrets
    line = "GET /api/v1/tasks?q=keep-me"
    assert redact_secrets(line) == line
