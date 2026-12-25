import hashlib
import hmac
import json
import os
import re
import secrets
import uuid
from datetime import datetime, timedelta, timezone
from enum import StrEnum

from fastapi import Depends, HTTPException, Query, Request, Security, status
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
import bcrypt
from jose import JWTError, jwt
from sqlmodel import select
from sqlmodel.ext.asyncio.session import AsyncSession

from app.config import settings
from app.database import get_session, release_session
from app.utils import utcnow

bearer_scheme = HTTPBearer(auto_error=False)


# ── JWT Config ────────────────────────────────────────────────────────────────

JWT_ALGORITHM = "HS256"

# Non-UUID `sub` values that may act as the first admin user via the legacy
# admin-role JWT fallback (see require_user / require_user_or_agent). The only
# legitimate issuer is the host-side MCP server, scripts/mc-mcp.py. Keep this
# list closed: a signed admin-role claim with an arbitrary sub must not
# resolve to a real admin account.
LEGACY_ADMIN_NON_UUID_SUBS = frozenset({"mcp-server"})


# ── Credential kind of the current request ──────────────────────────────────
#
# require_user resolves several credentials to the SAME User row: a login JWT
# and LOCAL_AUTH_TOKEN both end up as the first admin. Most routes do not
# care; step-up re-authentication (services/step_up.py) must, because only a
# human login can be re-confirmed with a password. _authenticate_user records
# which credential it accepted on ``request.state.mc_auth_method``.

AUTH_METHOD_ATTR = "mc_auth_method"
AUTH_BEARER_JWT = "bearer_jwt"          # login JWT in the Authorization header
AUTH_COOKIE_JWT = "cookie_jwt"          # login JWT from the HttpOnly SSE cookie
AUTH_QUERY_JWT = "query_jwt"            # legacy ?token= (ALLOW_QUERY_TOKEN_AUTH)
AUTH_STREAM_TICKET = "stream_ticket"    # single-use ?ticket= (SSE/WS)
AUTH_LOCAL_TOKEN = "local_auth_token"   # LOCAL_AUTH_TOKEN → first admin
AUTH_SERVICE_JWT = "service_jwt"        # non-UUID service sub (mcp-server) → first admin


def _mark_auth_method(request: Request, method: str) -> None:
    try:
        setattr(request.state, AUTH_METHOD_ATTR, method)
    except Exception:  # noqa: BLE001 — a stub request without state
        pass


def auth_method(request: Request) -> str | None:
    """Which credential authenticated this request (see AUTH_* above), or
    ``None`` when require_user did not run."""
    return getattr(getattr(request, "state", None), AUTH_METHOD_ATTR, None)


def _cookie_allowed(request: Request) -> bool:
    """May the HttpOnly session cookie authenticate this request?

    Not for a cross-site subrequest. MC's own UI is always same-origin; a
    cross-site request that carries the cookie comes from a page MC did not
    write. The one that matters: an HTML deliverable shown in the sandboxed
    preview frame (opaque origin, ``https:`` sources). WebKit sends the
    SameSite=Lax cookie on that page's image/script/frame requests, so
    without this check the page could call every GET route as the operator
    once MC runs on https.

    A cross-site top-level navigation (a link from another app) keeps the
    cookie, as SameSite=Lax intends; the preview sandbox cannot start one.
    No Fetch-Metadata header (older browsers, server-side callers): unchanged.
    """
    site = (request.headers.get("sec-fetch-site") or "").lower()
    if site != "cross-site":
        return True
    mode = (request.headers.get("sec-fetch-mode") or "").lower()
    dest = (request.headers.get("sec-fetch-dest") or "").lower()
    return mode == "navigate" and dest == "document"


# Routes the HttpOnly session cookie may authenticate. A browser element
# (<img>, <a href>, <video>) cannot send the Authorization header, so MC's
# own file routes keep the cookie, and so do live streams (EventSource
# normally uses a single-use ticket; the cookie is the same-origin
# fallback). Every other route needs the bearer header: an <img> in a
# rendered agent answer must not be able to call an operator route
# (Jarvis plan PR V). The match is on the route TEMPLATE the router
# resolved, never on the raw URL, and only for GET/HEAD.
# Guard: tests/test_operator_gates_pr_v.py (every entry is a real GET route).
COOKIE_FILE_ROUTES = frozenset({
    "/api/v1/files/content",
    "/api/v1/knowledge/{entry_id}/attachments/{filename}",
    "/api/v1/boards/{board_id}/tasks/{task_id}/deliverables/{deliverable_id}/image",
    "/api/v1/boards/{board_id}/tasks/{task_id}/deliverables/{deliverable_id}/file",
    "/api/v1/boards/{board_id}/tasks/{task_id}/workspace/content",
    "/api/v1/references/{reference_id}/download",
    "/api/v1/vault/attachment/{deliverable_id}",
    "/api/v1/agents/{agent_id}/chat/media/{media_id}",
})
_COOKIE_METHODS = frozenset({"GET", "HEAD"})


def _cookie_route_allowed(request: Request) -> bool:
    """May the session cookie authenticate THIS route? Only a GET/HEAD on a
    live stream (template ends in ``/stream``) or an MC file route."""
    if (getattr(request, "method", "") or "").upper() not in _COOKIE_METHODS:
        return False
    scope = getattr(request, "scope", None) or {}
    path = getattr(scope.get("route"), "path", None)
    if not isinstance(path, str) or not path:
        return False
    return path in COOKIE_FILE_ROUTES or path.endswith("/stream")


def create_access_token(
    user_id: str,
    role: str,
    token_version: int = 0,
    expires_delta: timedelta | None = None,
) -> str:
    expire = datetime.now(timezone.utc) + (
        expires_delta or timedelta(minutes=settings.jwt_access_token_expire_minutes)
    )
    payload = {
        "sub": user_id,
        "role": role,
        "tv": token_version,
        "exp": expire,
        "iat": datetime.now(timezone.utc),
    }
    return jwt.encode(payload, settings.jwt_secret_key, algorithm=JWT_ALGORITHM)


# ── Narrow-purpose view tokens ──────────────────────────────────────────────
#
# Short-lived JWTs bound to a single resource (e.g. one bench entry) — for
# links that are copyable/shareable by design (an <a href> a bare browser
# tab opens) where a full-lifetime session JWT would be a standing credential
# leak (link gets copied/shared/kept in history -> full admin access until
# the session token itself expires/is revoked). Same secret + algorithm as
# create_access_token, but a distinct "scope" claim that require_user
# explicitly refuses (see below) — a scoped token only ever authorizes the
# one dependency built for it, never the general session routes.

BENCH_VIEW_SCOPE = "bench_view"


def create_bench_view_token(
    user_id: str,
    challenge_id: str,
    entry_id: str,
    expires_minutes: int = 30,
) -> str:
    expire = datetime.now(timezone.utc) + timedelta(minutes=expires_minutes)
    payload = {
        "sub": user_id,
        "scope": BENCH_VIEW_SCOPE,
        "challenge_id": challenge_id,
        "entry_id": entry_id,
        "exp": expire,
        "iat": datetime.now(timezone.utc),
    }
    return jwt.encode(payload, settings.jwt_secret_key, algorithm=JWT_ALGORITHM)


# ── Password Hashing (bcrypt) ────────────────────────────────────────────────

def hash_password(password: str) -> str:
    pw_bytes = password.encode("utf-8")
    salt = bcrypt.gensalt(rounds=12)
    return bcrypt.hashpw(pw_bytes, salt).decode("utf-8")


def verify_password(plain_password: str, hashed_password: str) -> bool:
    try:
        return bcrypt.checkpw(
            plain_password.encode("utf-8"),
            hashed_password.encode("utf-8"),
        )
    except Exception:
        return False


# ── Roles ─────────────────────────────────────────────────────────────────────

class Role(StrEnum):
    ADMIN = "admin"
    OPERATOR = "operator"
    VIEWER = "viewer"


ROLE_HIERARCHY = {Role.ADMIN: 3, Role.OPERATOR: 2, Role.VIEWER: 1}


def has_role(user, minimum_role: Role) -> bool:
    """True when ``user`` holds at least ``minimum_role`` (unknown role → no)."""
    return ROLE_HIERARCHY.get(getattr(user, "role", None), 0) >= ROLE_HIERARCHY[minimum_role]


def require_role(minimum_role: Role):
    """FastAPI dependency factory — checks that the user has at least the given role."""
    async def _check(current_user=Depends(require_user)):
        if not has_role(current_user, minimum_role):
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail=f"Requires {minimum_role} role or higher",
            )
        return current_user
    return _check


# ── User Auth ────────────────────────────────────────────────────────────────

async def _legacy_admin_user(session: AsyncSession):
    """The user a valid LOCAL_AUTH_TOKEN acts as: the first admin, or a
    synthetic admin while no user exists yet (transition period)."""
    from app.models.user import User

    result = await session.exec(select(User).where(User.role == "admin").limit(1))
    admin = result.first()
    if admin:
        return admin
    return User(
        id=uuid.UUID("00000000-0000-0000-0000-000000000001"),
        email="admin@local",
        name="Local Admin",
        role="admin",
        is_active=True,
    )


async def _user_from_stream_ticket(path: str, ticket: str, session: AsyncSession):
    """Resolve a single-use stream ticket (services/stream_tickets.py) to its
    user. The ticket must have been minted for exactly ``path``; the user
    must still be active and must not have logged out since (token_version)."""
    from app.models.user import User
    from app.services.stream_tickets import redeem_ticket

    claims = await redeem_ticket(ticket, path)
    if claims is None:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid or expired stream ticket",
        )
    if claims.legacy_admin:
        return await _legacy_admin_user(session)
    try:
        user = await session.get(User, uuid.UUID(claims.user_id))
    except ValueError:
        user = None
    if not user or not user.is_active or user.token_version != claims.token_version:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid or expired stream ticket",
        )
    return user


def _query_jwt_subject(token: str | None) -> str | None:
    """Legacy WebSocket auth: the login JWT as ``?token=``. Only honoured
    with ALLOW_QUERY_TOKEN_AUTH (default off). Narrow-purpose tokens (a
    ``scope`` claim, e.g. a bench view link) are never accepted — they must
    not open a terminal or shell."""
    if not token or not settings.allow_query_token_auth:
        return None
    try:
        payload = jwt.decode(token, settings.jwt_secret_key, algorithms=[JWT_ALGORITHM])
    except JWTError:
        return None
    if payload.get("scope"):
        return None
    sub = payload.get("sub")
    return str(sub) if sub else None


async def authenticate_websocket(
    websocket,
    *,
    token: str | None = None,
    ticket: str | None = None,
) -> bool:
    """Auth for browser WebSockets (they cannot send headers).

    Preferred: ``?ticket=`` — a single-use stream ticket minted for exactly
    this WebSocket path by ``POST /api/v1/auth/stream-ticket`` (which ran the
    full operator auth moments ago). Fallback, only with
    ALLOW_QUERY_TOKEN_AUTH: the login JWT as ``?token=``.
    """
    return await websocket_user(websocket, token=token, ticket=ticket) is not None


# WebSocket close codes for a refused browser socket (before accept):
# 4001 = no valid credential, 4003 = valid login but the role is too low.
WS_CLOSE_UNAUTHENTICATED = 4001
WS_CLOSE_FORBIDDEN = 4003


async def authorize_websocket(
    websocket,
    minimum_role: Role,
    *,
    token: str | None = None,
    ticket: str | None = None,
) -> int | None:
    """Role gate for browser WebSockets — the WS counterpart of
    :func:`require_role`. Returns ``None`` when the caller may proceed,
    otherwise the close code to refuse the socket with
    (:data:`WS_CLOSE_UNAUTHENTICATED` / :data:`WS_CLOSE_FORBIDDEN`).

    Used by every interactive socket (agent/host terminals, plugin shell):
    those are command execution on the box and are admin-only
    (operator decision 24.09.2026)."""
    user = await websocket_user(websocket, token=token, ticket=ticket)
    if user is None:
        return WS_CLOSE_UNAUTHENTICATED
    if not has_role(user, minimum_role):
        return WS_CLOSE_FORBIDDEN
    return None


def _ws_session() -> AsyncSession:
    """Own short-lived session for WebSocket auth (a WS handler has no
    request-scoped session; tests swap this for the test engine)."""
    from app.database import async_session_maker

    return async_session_maker()


async def websocket_user(
    websocket,
    *,
    token: str | None = None,
    ticket: str | None = None,
):
    """Resolve the operator behind a browser WebSocket, or ``None``.

    Same checks as the SSE/REST path: the user must still exist, be active
    and must not have logged out since the credential was issued
    (token_version). The DB connection is released before the (possibly
    hour-long) socket runs."""
    from app.models.user import User

    if not ticket and not (token and settings.allow_query_token_auth):
        return None
    async with _ws_session() as session:
        if ticket:
            try:
                return await _user_from_stream_ticket(websocket.url.path, ticket, session)
            except HTTPException:
                return None
        # Legacy ?token= fallback (ALLOW_QUERY_TOKEN_AUTH only).
        sub = _query_jwt_subject(token)
        if sub is None:
            return None
        try:
            payload = jwt.decode(token, settings.jwt_secret_key, algorithms=[JWT_ALGORITHM])
            user = await session.get(User, uuid.UUID(sub))
        except (JWTError, ValueError):
            return None
        if not user or not user.is_active or payload.get("tv", 0) != user.token_version:
            return None
        return user


async def _authenticate_user(
    request: Request,
    session: AsyncSession,
    credentials: HTTPAuthorizationCredentials | None = Security(bearer_scheme),
    token: str | None = Query(None, alias="token"),
    ticket: str | None = None,
):
    from app.models.user import User

    # Credential sources, in order: Authorization header, single-use stream
    # ticket (?ticket=, SSE/WS only), the legacy ?token= query JWT (only with
    # ALLOW_QUERY_TOKEN_AUTH — it leaks into every log that records URLs),
    # and finally the HttpOnly session cookie — only on streams and MC file
    # routes (see _cookie_route_allowed), never for a cross-site subrequest
    # (see _cookie_allowed).
    raw_token: str | None = None
    jwt_method = AUTH_BEARER_JWT
    if credentials:
        raw_token = credentials.credentials
    elif ticket:
        user = await _user_from_stream_ticket(request.url.path, ticket, session)
        _mark_auth_method(request, AUTH_STREAM_TICKET)
        return user
    elif token and settings.allow_query_token_auth:
        raw_token = token
        jwt_method = AUTH_QUERY_JWT
    elif _cookie_route_allowed(request) and _cookie_allowed(request):
        raw_token = request.cookies.get("mc_sse_token")
        jwt_method = AUTH_COOKIE_JWT

    if not raw_token:
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Missing token")

    # 1. Try JWT decode
    try:
        payload = jwt.decode(raw_token, settings.jwt_secret_key, algorithms=[JWT_ALGORITHM])
        if payload.get("scope"):
            # Narrow-purpose tokens (e.g. create_bench_view_token) are only
            # valid on their own dedicated dependency — never as a general
            # session token, even though they're signed with the same
            # secret. Fall through exactly like a decode failure.
            raise JWTError("scoped token not valid for session auth")
        user_id = payload.get("sub")
        if user_id:
            try:
                user = await session.get(User, uuid.UUID(user_id))
            except ValueError:
                # sub is not a UUID. Only allow-listed non-UUID service
                # identities may act as the first admin user here (the
                # host-side MCP server self-signs such a token, see
                # scripts/mc-mcp.py). Any other non-UUID sub is rejected —
                # a signed admin-role claim alone must not be a generic
                # "become the first admin account" template.
                if (
                    user_id in LEGACY_ADMIN_NON_UUID_SUBS
                    and payload.get("role") == "admin"
                ):
                    result = await session.exec(select(User).where(User.role == "admin").limit(1))
                    admin = result.first()
                    if admin:
                        _mark_auth_method(request, AUTH_SERVICE_JWT)
                        return admin
                raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Invalid token")
            if not user or not user.is_active:
                raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="User not found or inactive")
            # token_version check — logout invalidates all old tokens
            token_tv = payload.get("tv", 0)
            if token_tv != user.token_version:
                raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Token revoked")
            _mark_auth_method(request, jwt_method)
            return user
    except JWTError:
        pass

    # 2. Fallback: legacy LOCAL_AUTH_TOKEN (only if configured and non-empty)
    if (
        settings.local_auth_token
        and settings.local_auth_token not in ("", "dev-token", "change-me")
        and secrets.compare_digest(raw_token, settings.local_auth_token)
    ):
        # First admin user, or a synthetic admin while none exists yet.
        _mark_auth_method(request, AUTH_LOCAL_TOKEN)
        return await _legacy_admin_user(session)
    # If the caller passed an Agent Token (64-char hex) to a User-only route,
    # give a precise hint instead of a generic 401. Agents repeatedly stumble
    # on this — Davinci self-reflection 2026-05-10 cf319ff1.
    is_agent_token_shape = (
        len(raw_token) == 64 and all(c in "0123456789abcdef" for c in raw_token.lower())
    )
    if is_agent_token_shape:
        path = request.url.path
        suggestion = path.replace("/api/v1/", "/api/v1/agent/", 1) if path.startswith("/api/v1/") else path
        match = _agent_route_match(request.app, suggestion)
        if match == "exact":
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail=(
                    f"An agent token may not use user routes. "
                    f"Use {suggestion} instead of {path} (agent-scoped endpoint)."
                ),
            )
        if match == "prefix":
            # No route with this exact shape, but agent-scoped endpoints
            # live under this namespace — point at the family, not at a
            # made-up concrete path.
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail=(
                    f"An agent token may not use user routes. "
                    f"Agent-scoped endpoints for {path} live under "
                    f"{suggestion}/... (agent-scoped endpoint)."
                ),
            )
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail=(
                f"An agent token may not use user routes. "
                f"There is no agent-scoped endpoint for {path} — "
                f"that is done by the operator login."
            ),
        )

    raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Invalid token")


async def require_user(
    request: Request,
    credentials: HTTPAuthorizationCredentials | None = Security(bearer_scheme),
    token: str | None = Query(None, alias="token"),
    # use_cache=False: this session is the auth dep's OWN, not the shared
    # one — require_user releases (closes) it, and a shared instance would
    # detach ORM objects the endpoint still re-attaches via session.add().
    session: AsyncSession = Depends(get_session, use_cache=False),
    ticket: str | None = Query(None, alias="ticket"),
):
    """Authenticate the operator and RELEASE the DB connection before the
    endpoint runs. FastAPI unwinds ``Depends(get_session)`` only after the
    response has fully streamed (SSE/WS live for minutes), so without this
    release the auth lookup's implicit transaction pins a pool connection
    for the whole stream — on every auth-protected stream endpoint at once
    (13 pool warnings/hour, holds up to 405 s — finding 2026-09-16)."""
    user = await _authenticate_user(request, session, credentials, token, ticket)
    await release_session(session, route=request.url.path)
    return user


def _agent_route_match(app: object, path: str) -> str | None:
    """How the app's registered /api/v1/agent routes relate to `path`.

    The 401 hint for agent tokens must only ever point at routes that
    actually exist — a suggestion to a 404 route sent agents hunting for
    alternate ways in (scoping finding 2026-09-15). Returns:
      "exact"  — a registered route matches the path shape
                 (concrete segments vs {param} templates)
      "prefix" — no exact match, but registered agent routes start with
                 this path + "/" (an endpoint family exists here)
      None     — nothing agent-scoped anywhere near this path
    """
    best: str | None = None
    for route in getattr(app, "routes", []):
        candidates = [getattr(route, "path", None)]
        # Routers are included as _IncludedRouter wrappers; their real
        # paths live on the wrapped APIRouter.
        original = getattr(route, "original_router", None)
        if original is not None:
            candidates = [getattr(sub, "path", None) for sub in getattr(original, "routes", [])]
        for route_path in candidates:
            if not route_path or not route_path.startswith("/api/v1/agent"):
                continue
            parts = re.split(r"(\{[^}]+\})", route_path)
            pattern = "".join("[^/]+" if p.startswith("{") else re.escape(p) for p in parts)
            if re.fullmatch(pattern, path):
                return "exact"
            if best is None and route_path.startswith(path + "/"):
                best = "prefix"
    return best


async def require_bench_view(
    challenge_id: uuid.UUID,
    entry_id: uuid.UUID,
    request: Request,
    credentials: HTTPAuthorizationCredentials | None = Security(bearer_scheme),
    token: str | None = Query(None, alias="token"),
    session: AsyncSession = Depends(get_session),
):
    """Auth for the bench entry HTML view route only: accepts EITHER a
    normal operator session (JWT/legacy token, via require_user) OR a
    create_bench_view_token() scoped to this exact challenge_id/entry_id.
    challenge_id/entry_id are bound in the token itself, so a leaked view
    link only ever exposes the one artifact it was minted for."""
    raw_token = credentials.credentials if credentials else token
    if raw_token:
        try:
            payload = jwt.decode(raw_token, settings.jwt_secret_key, algorithms=[JWT_ALGORITHM])
            if (
                payload.get("scope") == BENCH_VIEW_SCOPE
                and payload.get("challenge_id") == str(challenge_id)
                and payload.get("entry_id") == str(entry_id)
            ):
                return payload
        except JWTError:
            pass
    user = await require_user(request, credentials, token, session, None)
    # require_user already released; this covers the bench-token path where
    # this dependency is the only DB user (release is idempotent).
    await release_session(session, route=request.url.path)
    return user


# ── Agent Auth ────────────────────────────────────────────────────────────────

def hash_agent_token(token: str, salt: bytes) -> str:
    dk = hashlib.pbkdf2_hmac(
        "sha256",
        token.encode(),
        salt,
        settings.agent_token_iterations,
        dklen=32,
    )
    return salt.hex() + ":" + dk.hex()


def generate_agent_token() -> tuple[str, str]:
    token = secrets.token_hex(32)
    salt = os.urandom(16)
    token_hash = hash_agent_token(token, salt)
    return token, token_hash


def verify_agent_token(token: str, token_hash: str) -> bool:
    try:
        salt_hex, _ = token_hash.split(":", 1)
        salt = bytes.fromhex(salt_hex)
        expected = hash_agent_token(token, salt)
        return hmac.compare_digest(expected, token_hash)
    except Exception:
        return False


def _agent_token_cache_key(raw_token: str) -> str:
    """SHA256 of the raw token as cache key — never store the token itself."""
    sha = hashlib.sha256(raw_token.encode()).hexdigest()
    return f"mc:agent-auth:{sha}"


def _agent_token_cache_value(agent) -> str:
    """Cache value: the agent id plus a fingerprint of what the token was
    verified against — the stored token hash, the ``sealed`` flag and the
    stored scope list.

    The fingerprint binds the entry to that state. When the hash is replaced
    (token reset, re-provision, a migration downgrade that clears it) or the
    seal or the scopes change (ADR-110 §4), the entry no longer matches: it
    is purged on the next lookup and the token is verified afresh, instead
    of the old entry living on until it expires. It is a SHA256 prefix —
    neither the token nor the stored hash itself goes to Redis.
    """
    state = json.dumps(
        [agent.agent_token_hash, getattr(agent, "sealed", False) is True, sorted(agent.scopes or [])],
        separators=(",", ":"),
    )
    fingerprint = hashlib.sha256(state.encode()).hexdigest()[:32]
    return f"{agent.id}:{fingerprint}"


async def _resolve_agent_from_token(token: str, session: AsyncSession) -> "Agent | None":
    """
    Resolve agent via token — Redis cache first, then PBKDF2 fallback.

    Cache: SHA256(token) → agent_id + fingerprint of the stored hash (TTL 5min)
    This means: only one PBKDF2 call needed instead of N (for N agents) per request.
    A hit counts only while the agent still has the hash the token was
    verified against (ADR-010, amended 2026-11-13).
    """
    from app.models.agent import Agent
    from app.redis_client import get_redis
    from app.services.place_tokens import is_place_token

    # A place token is never an agent token (ADR-121 §5). Every agent
    # dependency resolves through here, so this one line refuses it on every
    # agent route, present and future; it has no agents row either way. Only
    # require_agent_or_place (scopes.py) accepts it.
    if is_place_token(token):
        return None

    cache_key = _agent_token_cache_key(token)

    # 1. Check Redis cache (fast, no PBKDF2)
    try:
        redis = await get_redis()
        cached = await redis.get(cache_key)
        if cached:
            cached = cached.decode() if isinstance(cached, bytes) else cached
            agent_id_raw, _, _ = cached.partition(":")
            agent = await session.get(Agent, uuid.UUID(agent_id_raw))
            if (
                agent
                and agent.agent_token_hash
                and hmac.compare_digest(
                    cached, _agent_token_cache_value(agent)
                )
            ):
                return agent
            # Entry no longer valid: agent deleted, token replaced, seal or
            # scopes changed, or an entry in an old format. Drop it (the
            # purge, ADR-110 §4) and verify again.
            await redis.delete(cache_key)
    except Exception:
        pass  # Redis unavailable — fall back to PBKDF2

    # 2. PBKDF2 verification (expensive, but only once per token)
    result = await session.exec(
        select(Agent).where(Agent.agent_token_hash.isnot(None))  # type: ignore[arg-type]
    )
    agents = result.all()

    for agent in agents:
        if agent.agent_token_hash and verify_agent_token(token, agent.agent_token_hash):
            # Cache the result (5min TTL)
            try:
                redis = await get_redis()
                await redis.set(
                    cache_key,
                    _agent_token_cache_value(agent),
                    ex=300,
                )
            except Exception:
                pass
            return agent

    return None


async def _authenticate_agent(
    session: AsyncSession,
    credentials: HTTPAuthorizationCredentials | None = Security(bearer_scheme),
):
    from app.models.agent import Agent  # noqa: F401 (for type hints)

    if credentials is None:
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Missing token")

    agent = await _resolve_agent_from_token(credentials.credentials, session)
    if agent is None:
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Invalid agent token")

    now = datetime.now(tz=timezone.utc)
    last_seen = agent.last_seen_at
    if last_seen is not None and last_seen.tzinfo is None:
        last_seen = last_seen.replace(tzinfo=timezone.utc)
    if last_seen is None or (now - last_seen).total_seconds() > 30:
        agent.last_seen_at = now
        session.add(agent)
        await session.commit()

    return agent


async def require_agent(
    credentials: HTTPAuthorizationCredentials | None = Security(bearer_scheme),
    session: AsyncSession = Depends(get_session),
):
    """Agent-token auth. NOTE: deliberately NO release_session here —
    no agent-authenticated stream endpoint exists (nothing to heal), and
    agent endpoints legitimately re-attach the returned Agent row via
    session.add(agent); closing the shared session would detach it and
    break them (InvalidRequestError)."""
    return await _authenticate_agent(session, credentials)


async def _authenticate_user_or_agent(
    request: Request,
    session: AsyncSession,
    credentials: HTTPAuthorizationCredentials | None = Security(bearer_scheme),
    token: str | None = Query(None, alias="token"),
    ticket: str | None = None,
):
    from app.models.user import User

    raw_token: str | None = None
    if credentials:
        raw_token = credentials.credentials
    elif ticket:
        user = await _user_from_stream_ticket(request.url.path, ticket, session)
        return {"type": "user", "user": user}
    elif token and settings.allow_query_token_auth:
        raw_token = token

    if not raw_token:
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Missing token")

    # 1. Try JWT
    try:
        payload = jwt.decode(raw_token, settings.jwt_secret_key, algorithms=[JWT_ALGORITHM])
        user_id = payload.get("sub")
        if user_id:
            try:
                user = await session.get(User, uuid.UUID(user_id))
            except ValueError:
                # sub is not a UUID. Same allowlist as require_user: only
                # known non-UUID service identities may resolve to the first
                # admin user (scripts/mc-mcp.py), nothing else.
                if (
                    user_id in LEGACY_ADMIN_NON_UUID_SUBS
                    and payload.get("role") == "admin"
                ):
                    result = await session.exec(select(User).where(User.role == "admin").limit(1))
                    admin = result.first()
                    if admin:
                        return {"type": "user", "user": admin}
                user = None
            if user and user.is_active:
                token_tv = payload.get("tv", 0)
                if token_tv == user.token_version:
                    return {"type": "user", "user": user}
    except JWTError:
        pass

    # 2. Legacy token (only if configured and non-empty)
    if (
        settings.local_auth_token
        and settings.local_auth_token not in ("", "dev-token", "change-me")
        and secrets.compare_digest(raw_token, settings.local_auth_token)
    ):
        return {"type": "user"}

    # 3. Agent token (with Redis cache)
    agent = await _resolve_agent_from_token(raw_token, session)
    if agent is not None:
        now = utcnow()
        last_seen = agent.last_seen_at
        if last_seen is not None and last_seen.tzinfo is None:
            last_seen = last_seen.replace(tzinfo=timezone.utc)
        if last_seen is None or (now - last_seen).total_seconds() > 30:
            agent.last_seen_at = now
            session.add(agent)
            await session.commit()
        return {"type": "agent", "agent": agent}

    raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Invalid token")


async def require_user_or_agent(
    request: Request,
    credentials: HTTPAuthorizationCredentials | None = Security(bearer_scheme),
    token: str | None = Query(None, alias="token"),
    # use_cache=False — see require_user.
    session: AsyncSession = Depends(get_session, use_cache=False),
    ticket: str | None = Query(None, alias="ticket"),
):
    """Dual auth with early connection release (see require_user)."""
    result = await _authenticate_user_or_agent(request, session, credentials, token, ticket)
    await release_session(session, route=request.url.path)
    return result


# ── Aliases for semantic clarity ─────────────────────────────────────────
# "Control Plane" = internal control (Board Lead agent or user).
# Semantically identical to require_user_or_agent, but a more explicit name.
require_user_or_control_plane = require_user_or_agent
require_control_plane = require_agent  # Agents only (internal control)


# ── Markers for the sealed route probe (ADR-110 §5, app/sealed_routes.py) ──
# The probe walks every route's dependency tree and decides from these which
# routes a sealed agent token can reach. A dependency that authenticates a
# credential without one of these markers leaves the route "unreviewed" and
# turns the probe red until it is classified.
require_user.refuses_agent_tokens = True  # type: ignore[attr-defined]
require_bench_view.refuses_agent_tokens = True  # type: ignore[attr-defined]
require_agent.accepts_agent_tokens = True  # type: ignore[attr-defined]
require_user_or_agent.accepts_agent_tokens = True  # type: ignore[attr-defined]
