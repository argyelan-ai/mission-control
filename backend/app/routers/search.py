"""Web search for agents and the operator: a thin proxy to a SearXNG engine.

GET /api/v1/search?q=<words>[&lang=de][&n=8]

Why a proxy (and not every agent calling the engine itself):
- agents need no network route to the engine — only to MC, which they
  already have;
- the operator changes the engine in one place (``SEARCH_URL``): MC's own
  optional ``searxng`` service (compose profile ``search``) or any existing
  SearXNG instance;
- the answer is stripped to title / url / snippet, so an agent gets a short,
  predictable list instead of the engine's full JSON.

Rate: at most ``SEARCH_RATE_PER_MIN`` searches per caller and
``SEARCH_RATE_GLOBAL_PER_MIN`` for all callers together (Redis, per minute),
so a looping agent cannot get the operator's IP blocked by the public
engines. Over the limit -> 429, which the mc CLI does not retry.

Privacy: the query and the engine address are never logged (the httpx
request line of the engine call is dropped, the ``q=`` value is redacted in
uvicorn's access log) and the engine address never appears in an answer or
an error message. Titles, urls and snippets lose all control characters, so
a hostile page cannot send terminal escape sequences to an agent.
"""
from __future__ import annotations

import contextvars
import logging
import re
import time

import httpx
from fastapi import APIRouter, Depends, HTTPException, Query

from app.scopes import Scope, require_scope_if_agent
from app.config import settings
from app.redis_client import get_redis

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/api/v1/search", tags=["search"])

DEFAULT_RESULTS = 8
MAX_RESULTS = 20
SNIPPET_MAX = 400
TITLE_MAX = 200
QUERY_MAX = 400

# Tests swap this for an httpx.MockTransport (stub engine, no network).
_TRANSPORT: httpx.AsyncBaseTransport | None = None

_LANG_RE = r"^[A-Za-z]{2,3}(-[A-Za-z]{2,4})?$|^auto$|^all$"

_NOT_SET_UP = (
    "Web search is not set up (SEARCH_URL is empty = off). Set SEARCH_URL in .env "
    "to a SearXNG address, or remove the line to use MC's own engine "
    "(`docker compose --profile search up -d searxng`), then recreate the backend."
)
_NOT_REACHABLE = (
    "Web search engine not reachable. Is it running? Start MC's own engine with "
    "`docker compose --profile search up -d searxng`, or point SEARCH_URL in .env "
    "at a running SearXNG."
)
_TIMEOUT = "Web search engine did not answer in time. Try again, or with fewer words."
_NO_JSON = (
    "Web search engine refused the JSON format. Enable `json` under "
    "`search.formats` in the engine's settings.yml."
)
_BAD_ANSWER = "Web search engine sent an answer MC cannot read (expected SearXNG JSON)."

# C0 + DEL + C1 control characters (ESC, BEL, CSI 0x9b …): never shown to an
# agent — a hostile page could otherwise drive the agent's terminal.
_CONTROL = re.compile(r"[\x00-\x1f\x7f-\x9f]")
_URL_BAD = re.compile(r"[\x00-\x20\x7f-\x9f]")

# ── Engine calls stay out of the logs ────────────────────────────────────
# httpx logs every request at INFO ("HTTP Request: GET <url>"), and that url
# holds the engine address from the private .env. The flag is set only
# around the engine call (a context variable follows this request's task),
# so every other httpx line in the backend keeps logging.
_IN_ENGINE_CALL: contextvars.ContextVar[bool] = contextvars.ContextVar(
    "web_search_engine_call", default=False,
)


class _HideEngineCall(logging.Filter):
    def filter(self, record: logging.LogRecord) -> bool:  # noqa: A003
        return not _IN_ENGINE_CALL.get()


_HTTPX_FILTER = _HideEngineCall()
for _name in ("httpx", "httpcore"):
    _lg = logging.getLogger(_name)
    if not any(isinstance(f, _HideEngineCall) for f in _lg.filters):
        _lg.addFilter(_HTTPX_FILTER)


def _clean(text: object, limit: int) -> str:
    """One line, single spaces, no control characters, at most ``limit``
    characters (+ an ellipsis)."""
    s = " ".join(_CONTROL.sub(" ", str(text or "")).split())
    return s if len(s) <= limit else s[:limit].rstrip() + "…"


def _engine_base(raw: str | None) -> str:
    """``SEARCH_URL`` without a trailing slash or a pasted ``/search`` path
    (MC adds ``/search`` itself)."""
    base = (raw or "").strip().rstrip("/")
    return re.sub(r"/search$", "", base, flags=re.IGNORECASE).rstrip("/")


# ── Rate limit ───────────────────────────────────────────────────────────

def _actor_key(actor: object) -> str:
    if isinstance(actor, dict):
        if actor.get("type") == "agent" and actor.get("agent") is not None:
            return f"agent:{getattr(actor['agent'], 'id', '?')}"
        user = actor.get("user")
        if user is not None:
            return f"user:{getattr(user, 'id', '?')}"
    return "user:token"


async def _check_rate(actor: object) -> None:
    """Fixed one-minute windows in Redis: per caller first, then for all
    callers together (a refused caller does not use up the shared budget).

    Redis down -> no limit (logged): MC as a whole is unhealthy then, and a
    broken counter must not switch search off.
    """
    per_actor = settings.search_rate_per_min
    overall = settings.search_rate_global_per_min
    if per_actor <= 0 and overall <= 0:
        return
    now = time.time()
    window = int(now // 60)
    retry_after = str(max(1, 60 - int(now % 60)))
    try:
        redis = await get_redis()
        if per_actor > 0:
            key = f"mc:ratelimit:search:{_actor_key(actor)}:{window}"
            count = await redis.incr(key)
            if count == 1:
                await redis.expire(key, 120)
            if count > per_actor:
                raise HTTPException(
                    status_code=429,
                    detail=(
                        f"Too many web searches: at most {per_actor} per minute for one "
                        f"caller. Wait {retry_after} s — and use fewer, better queries."
                    ),
                    headers={"Retry-After": retry_after},
                )
        if overall > 0:
            key = f"mc:ratelimit:search:all:{window}"
            count = await redis.incr(key)
            if count == 1:
                await redis.expire(key, 120)
            if count > overall:
                raise HTTPException(
                    status_code=429,
                    detail=(
                        f"MC's web search is busy: at most {overall} searches per minute "
                        f"for all callers together. Wait {retry_after} s."
                    ),
                    headers={"Retry-After": retry_after},
                )
    except HTTPException:
        raise
    except Exception as exc:  # noqa: BLE001
        logger.warning("web search: rate limit store unavailable (%s); not limiting",
                       type(exc).__name__)


def strip_results(raw: object, n: int) -> list[dict[str, str]]:
    """SearXNG ``results`` -> at most ``n`` items of title / url / snippet.

    Drops entries without an http(s) URL and repeated URLs; keeps the
    engine's order (it is already ranked).
    """
    out: list[dict[str, str]] = []
    seen: set[str] = set()
    items = raw.get("results") if isinstance(raw, dict) else None
    for item in items if isinstance(items, list) else []:
        if not isinstance(item, dict):
            continue
        url = str(item.get("url") or "").strip()
        if (not re.match(r"^https?://", url, re.IGNORECASE) or url in seen
                or _URL_BAD.search(url)):
            continue
        seen.add(url)
        out.append({
            "title": _clean(item.get("title"), TITLE_MAX) or url,
            "url": url,
            "snippet": _clean(item.get("content"), SNIPPET_MAX),
        })
        if len(out) >= n:
            break
    return out


@router.get("")
async def web_search(
    q: str = Query(..., max_length=QUERY_MAX, description="Search words"),
    lang: str | None = Query(None, pattern=_LANG_RE, description="Language, e.g. de or en"),
    n: int = Query(DEFAULT_RESULTS, ge=1, le=MAX_RESULTS, description="Number of results"),
    # ADR-110 §4: an agent token needs web:search (every explicit scope list
    # got it by migration 0232; a sealed place never holds it, E4).
    actor=Depends(require_scope_if_agent(Scope.WEB_SEARCH)),
):
    query = " ".join(q.split())
    if not query:
        raise HTTPException(status_code=422, detail="The search text is empty.")
    base = _engine_base(settings.search_url)
    if not base:
        raise HTTPException(status_code=503, detail=_NOT_SET_UP)
    await _check_rate(actor)

    params = {"q": query, "format": "json"}
    if lang:
        params["language"] = lang
    flag = _IN_ENGINE_CALL.set(True)
    try:
        async with httpx.AsyncClient(
            timeout=settings.search_timeout_s, transport=_TRANSPORT, follow_redirects=False,
        ) as client:
            resp = await client.get(
                f"{base}/search", params=params, headers={"Accept": "application/json"},
            )
    except httpx.TimeoutException:
        logger.warning("web search: engine timeout")
        raise HTTPException(status_code=504, detail=_TIMEOUT)
    except httpx.HTTPError as exc:
        logger.warning("web search: engine not reachable (%s)", type(exc).__name__)
        raise HTTPException(status_code=503, detail=_NOT_REACHABLE)
    finally:
        _IN_ENGINE_CALL.reset(flag)

    if resp.status_code == 403:
        raise HTTPException(status_code=502, detail=_NO_JSON)
    if resp.status_code != 200:
        logger.warning("web search: engine answered HTTP %s", resp.status_code)
        raise HTTPException(
            status_code=502, detail=f"Web search engine answered HTTP {resp.status_code}.",
        )
    try:
        raw = resp.json()
    except ValueError:
        raise HTTPException(status_code=502, detail=_BAD_ANSWER)
    if not isinstance(raw, dict):
        raise HTTPException(status_code=502, detail=_BAD_ANSWER)

    results = strip_results(raw, n)
    return {"query": query, "count": len(results), "results": results}
