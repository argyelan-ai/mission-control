"""Proof of access to the agent browser (ADR-088 addendum) — MC's side.

cdp-gateway tells its callers apart by two request headers: MC's own key and
one token per registered client. A client is named by an opaque id,
`<kind>:<uuid>`. Today every agent is one (`agent:<id>`, with its slug as the
label the per-agent panel filters by). A chat with a place of its own becomes
one the same way: register `chat:<id>`, hand `client_token("chat:<id>")` to
its place when that starts, unregister it when the place ends.

Key and tokens are derived from the server secret (like the session tokens in
browser_sessions.py), never stored: MC can register everything again after a
gateway restart, a database dump opens nothing, and there is no row to leak
through the secrets or credentials API (ADR-033). The gateway is given digests
only. Nothing here logs a key, a token or a request header.

`python -m app.services.browser_access` prints the setting the gateway needs —
a digest, not a secret.
"""
from __future__ import annotations

import base64
import hashlib
import hmac
import logging
import re
import uuid
from typing import Optional

import httpx
from sqlmodel import select
from sqlmodel.ext.asyncio.session import AsyncSession

from app.config import settings
from app.models.agent import Agent

logger = logging.getLogger(__name__)

# The gateway's names (docker/cdp-browser/gateway/access.py).
ADMIN_HEADER = "X-MC-Browser-Admin"
TOKEN_HEADER = "X-MC-Browser-Token"
DIGEST_HEADER = "X-MC-Browser-Token-Digest"

AGENT_KIND = "agent"
# The gateway's slug rule (cdp_gateway.py `_SLUG_RE`); it refuses anything else.
_SLUG_RE = re.compile(r"^[a-z0-9][a-z0-9-]{0,62}$")


def server_key() -> bytes:
    """The encryption key — stable by necessity, since rotating it already
    breaks every stored secret — so no extra setting has to reach the
    containers. The JWT secret is only the last resort for installs without
    one: rotating it to log users out must not strand open sessions."""
    return (settings.secrets_encryption_key or settings.jwt_secret_key).encode()


def derive(purpose: bytes) -> str:
    """43 url-safe characters, stable for the purpose, unguessable without the
    server secret."""
    digest = hmac.new(server_key(), purpose, hashlib.sha256).digest()
    return base64.urlsafe_b64encode(digest).rstrip(b"=").decode()


def client_id(kind: str, owner_id: uuid.UUID) -> str:
    return f"{kind}:{owner_id}"


def client_token(client: str) -> str:
    return derive(b"mc-browser-client:" + client.encode())


def admin_headers() -> dict[str, str]:
    """For every request MC itself sends to the gateway. A gateway that does
    not ask for proof ignores it."""
    return {ADMIN_HEADER: derive(b"mc-browser-admin")}


def _digest(secret: str) -> str:
    return hashlib.sha256(secret.encode()).hexdigest()


def admin_digest() -> str:
    return _digest(derive(b"mc-browser-admin"))


def agent_slug(agent: Agent) -> Optional[str]:
    """The agent's name at the gateway — the same slug its `/a/<slug>/`
    connections carry (routers/browser_live.py `_agent_slug`), so a session's
    tabs still show up in that agent's panel."""
    slug = agent.slug or (agent.name or "").lower().replace(" ", "-")
    return slug if _SLUG_RE.match(slug) else None


# Why the last pass could not register clients, so a lasting state is said
# once and not on every pass.
_last_problem: Optional[str] = None


def _say_once(problem: Optional[str]) -> None:
    global _last_problem
    if problem and problem != _last_problem:
        logger.warning("browser_access: %s", problem)
    _last_problem = problem


def say_if_refused(status: int) -> None:
    if status == 401:
        _say_once(
            "cdp-gateway does not accept this server's key - set CDP_GATEWAY_ADMIN_DIGEST to the "
            "output of `python -m app.services.browser_access` and recreate cdp-browser"
        )


async def sync_clients(session: AsyncSession, gateway: httpx.AsyncClient) -> int:
    """Bring the gateway's register in line with MC's agents; returns the
    number of changes. The register lives in the gateway's memory, so this is
    also what fills it again after a restart. Only `agent:` entries are
    touched. A gateway without the register (404: older image, 503: no key
    set) is left alone."""
    resp = await gateway.get("/mc/clients")
    say_if_refused(resp.status_code)
    if resp.status_code != 200:
        return 0
    _say_once(None)
    known = {row["id"]: row for row in resp.json()}
    agents = (await session.exec(select(Agent).where(Agent.archived_at.is_(None)))).all()
    changes = 0
    wanted = set()
    for agent in agents:
        slug = agent_slug(agent)
        # A sealed place has no browser (ADR-114).
        if slug is None or agent.sealed:
            continue
        cid = client_id(AGENT_KIND, agent.id)
        wanted.add(cid)
        digest = _digest(client_token(cid))
        row = known.get(cid)
        if row and row.get("digest") == digest and row.get("agent") == slug:
            continue
        put = await gateway.put(f"/mc/clients/{cid}", params={"agent": slug}, headers={DIGEST_HEADER: digest})
        if put.status_code in (200, 201):
            changes += 1
        else:
            logger.warning("browser_access: gateway refused client %s: %s", cid, put.status_code)
    for cid in sorted(known.keys() - wanted):
        if cid.startswith(f"{AGENT_KIND}:"):
            await gateway.delete(f"/mc/clients/{cid}")
            changes += 1
    return changes


def main() -> int:
    if not server_key():
        print("SECRETS_ENCRYPTION_KEY is not set - there is no key to derive from")
        return 1
    print(f"CDP_GATEWAY_ADMIN_DIGEST={admin_digest()}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
