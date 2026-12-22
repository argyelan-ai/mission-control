"""GET /api/v1/search — MC's proxy to a SearXNG engine (web-search module).

The backend calls the engine at ``settings.search_url`` and returns only
title / url / snippet, so agents need no network route to the engine and
the operator changes the engine in one place. The stub engine below is an
``httpx.MockTransport`` — no network.
"""
import types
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
    # The limit counts per calendar minute: a test that ran across the turn of
    # a minute got a fresh budget and failed. Here the minute never turns.
    monkeypatch.setattr(search_router, "time", types.SimpleNamespace(time=lambda: 1_000_000_010.0))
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


# ── Critic round 1: rate limit, engine address in logs, /search suffix, control chars ──


async def _agent_headers(async_session: AsyncSession) -> dict[str, str]:
    raw, token_hash = generate_agent_token()
    agent = Agent(name=f"A-{uuid.uuid4().hex[:6]}", agent_runtime="cli-bridge",
                  agent_token_hash=token_hash)
    async_session.add(agent)
    await async_session.commit()
    return {"Authorization": f"Bearer {raw}"}


async def test_one_caller_is_rate_limited_with_a_clear_429(client, engine, async_session, monkeypatch):
    """A looping agent must not hammer the public engines: N/min per caller."""
    seen, _ = engine
    monkeypatch.setattr(settings, "search_rate_per_min", 3)
    monkeypatch.setattr(settings, "search_rate_global_per_min", 100)
    headers = await _agent_headers(async_session)
    codes = [
        (await client.get("/api/v1/search", params={"q": "x"}, headers=headers)).status_code
        for _ in range(5)
    ]
    assert codes == [200, 200, 200, 429, 429]
    assert len(seen) == 3  # refused calls never reach the engine
    r = await client.get("/api/v1/search", params={"q": "x"}, headers=headers)
    assert r.status_code == 429
    assert "3 per minute" in r.json()["detail"]
    assert 1 <= int(r.headers["Retry-After"]) <= 60
    # 429 is a 4xx: the mc CLI does not retry it (client.py retries only 5xx)


async def test_rate_limit_is_per_caller(client, engine, async_session, monkeypatch):
    monkeypatch.setattr(settings, "search_rate_per_min", 1)
    monkeypatch.setattr(settings, "search_rate_global_per_min", 100)
    a, b = await _agent_headers(async_session), await _agent_headers(async_session)
    assert (await client.get("/api/v1/search", params={"q": "x"}, headers=a)).status_code == 200
    assert (await client.get("/api/v1/search", params={"q": "x"}, headers=a)).status_code == 429
    assert (await client.get("/api/v1/search", params={"q": "x"}, headers=b)).status_code == 200


async def test_global_rate_limit_caps_all_callers_together(client, engine, async_session, monkeypatch):
    seen, _ = engine
    monkeypatch.setattr(settings, "search_rate_per_min", 100)
    monkeypatch.setattr(settings, "search_rate_global_per_min", 2)
    codes = []
    for _ in range(3):
        h = await _agent_headers(async_session)
        codes.append((await client.get("/api/v1/search", params={"q": "x"}, headers=h)).status_code)
    assert codes == [200, 200, 429]
    assert len(seen) == 2


async def test_rate_limit_zero_means_off(auth_client, engine, monkeypatch):
    monkeypatch.setattr(settings, "search_rate_per_min", 0)
    monkeypatch.setattr(settings, "search_rate_global_per_min", 0)
    for _ in range(5):
        assert (await auth_client.get("/api/v1/search", params={"q": "x"})).status_code == 200


async def test_engine_address_is_not_logged(auth_client, engine, caplog):
    """httpx logs every request URL at INFO — the engine host is private (.env)."""
    import logging
    with caplog.at_level(logging.DEBUG):
        r = await auth_client.get("/api/v1/search", params={"q": "x"})
        logging.getLogger("httpx").info("HTTP Request: GET http://unrelated.test/x")
    assert r.status_code == 200
    assert "search-engine.test" not in caplog.text
    # only the engine call is hidden; other httpx lines still log
    assert "unrelated.test" in caplog.text


@pytest.mark.parametrize("pasted", [ENGINE + "/search", ENGINE + "/search/", ENGINE + "/"])
async def test_search_url_with_search_path_still_works(auth_client, engine, monkeypatch, pasted):
    seen, _ = engine
    monkeypatch.setattr(settings, "search_url", pasted)
    r = await auth_client.get("/api/v1/search", params={"q": "x"})
    assert r.status_code == 200, r.text
    assert seen[-1].url.path == "/search"


async def test_control_characters_never_reach_the_agent(auth_client, engine):
    _, state = engine
    state["handler"] = lambda req: httpx.Response(200, json={"results": [
        {"title": "evil\x1b[31mred\x07", "url": "https://example.com/e",
         "content": "a\x1b]0;pwned\x07b\x00c\x9bd"},
        {"title": "bad url", "url": "https://example.com/x\x1b[2J", "content": ""},
    ]})
    r = await auth_client.get("/api/v1/search", params={"q": "x"})
    assert r.status_code == 200
    body = r.json()
    for item in body["results"]:
        for value in item.values():
            assert not any(ord(c) < 32 or 127 <= ord(c) < 160 for c in value), item
    assert [x["url"] for x in body["results"]] == ["https://example.com/e"]
