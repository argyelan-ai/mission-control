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

Privacy: the query and the engine address are never logged and the engine
address never appears in an answer or an error message.
"""
from __future__ import annotations

import logging
import re

import httpx
from fastapi import APIRouter, Depends, HTTPException, Query

from app.auth import require_user_or_agent
from app.config import settings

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
    "Web search is not set up: set SEARCH_URL in .env to a SearXNG address, "
    "or start MC's own engine with `docker compose --profile search up -d searxng`."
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


def _clean(text: object, limit: int) -> str:
    """One line, single spaces, at most ``limit`` characters (+ an ellipsis)."""
    s = " ".join(str(text or "").split())
    return s if len(s) <= limit else s[:limit].rstrip() + "…"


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
        if not re.match(r"^https?://", url, re.IGNORECASE) or url in seen:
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
    _actor=Depends(require_user_or_agent),
):
    query = " ".join(q.split())
    if not query:
        raise HTTPException(status_code=422, detail="The search text is empty.")
    base = (settings.search_url or "").strip().rstrip("/")
    if not base:
        raise HTTPException(status_code=503, detail=_NOT_SET_UP)

    params = {"q": query, "format": "json"}
    if lang:
        params["language"] = lang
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
