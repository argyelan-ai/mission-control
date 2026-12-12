"""Authentication endpoints: login, register, user management."""

import time
import uuid
from collections import defaultdict

from fastapi import APIRouter, Depends, HTTPException, Request, status
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field
from sqlmodel import func, select
from sqlmodel.ext.asyncio.session import AsyncSession

from app.auth import (
    Role,
    create_access_token,
    has_role,
    hash_password,
    require_role,
    require_user,
    verify_password,
)
from app.config import settings
from app.database import get_session
from app.models.user import User
from app.services import first_run

router = APIRouter(prefix="/api/v1/auth", tags=["auth"])

# ── Rate Limiting ────────────────────────────────────────────────────────────
# Simple in-memory rate limiter for login attempts.
# Tracks failed attempts per IP. After 5 failures within 15 minutes, blocks for 15 min.

_login_attempts: dict[str, list[float]] = defaultdict(list)
_RATE_LIMIT_MAX = 5
_RATE_LIMIT_WINDOW = 900  # 15 minutes


def _check_rate_limit(client_ip: str) -> None:
    now = time.time()
    # Clean old attempts
    _login_attempts[client_ip] = [
        t for t in _login_attempts[client_ip] if now - t < _RATE_LIMIT_WINDOW
    ]
    if len(_login_attempts[client_ip]) >= _RATE_LIMIT_MAX:
        raise HTTPException(
            status_code=status.HTTP_429_TOO_MANY_REQUESTS,
            detail="Zu viele Login-Versuche. Bitte 15 Minuten warten.",
        )


def _record_failed_attempt(client_ip: str) -> None:
    _login_attempts[client_ip].append(time.time())


def _clear_attempts(client_ip: str) -> None:
    _login_attempts.pop(client_ip, None)


# ── Payloads ──────────────────────────────────────────────────────────────────

class LoginRequest(BaseModel):
    email: str
    password: str


class RegisterRequest(BaseModel):
    email: str
    name: str
    password: str = Field(min_length=6)


class CreateUserRequest(BaseModel):
    email: str
    name: str
    password: str = Field(min_length=6)
    role: str = "operator"


class UpdateProfileRequest(BaseModel):
    """Self-update: users can change their own profile fields."""
    name: str | None = None
    preferred_name: str | None = None
    timezone: str | None = None
    current_password: str | None = None
    new_password: str | None = Field(default=None, min_length=6)


class UpdateUserRequest(BaseModel):
    name: str | None = None
    role: str | None = None
    is_active: bool | None = None
    password: str | None = Field(default=None, min_length=6)


class TokenResponse(BaseModel):
    access_token: str
    token_type: str = "bearer"
    user: dict


def _user_dict(user: User) -> dict:
    return {
        "id": str(user.id),
        "email": user.email,
        "name": user.name,
        "preferred_name": user.preferred_name,
        "role": user.role,
        "avatar_url": user.avatar_url,
        "timezone": user.timezone,
    }


def _set_session_cookie(response: JSONResponse, request: Request, token: str) -> None:
    """Set the mc_sse_token session cookie (HttpOnly — no JS access, no token
    in URL logs). require_user accepts it only for GET/HEAD on live streams and
    MC file routes (app.auth.COOKIE_FILE_ROUTES); every other route needs the
    bearer header. It must be renewed whenever a fresh token is issued (login,
    password change)."""
    response.set_cookie(
        key="mc_sse_token",
        value=token,
        httponly=True,
        samesite="lax",
        max_age=settings.jwt_access_token_expire_minutes * 60,
        path="/",
        # Secure only when the request actually arrived over TLS. Behind
        # Caddy (TLS termination) uvicorn runs with --proxy-headers
        # (backend/Dockerfile), so ProxyHeadersMiddleware rewrites
        # scope["scheme"] from X-Forwarded-Proto and this is "https".
        # A plain-HTTP login (localhost / LAN / Tailscale without TLS)
        # must NOT get Secure — the browser would drop the cookie and
        # lock the user out of their own UI. Never set this unconditionally.
        secure=request.url.scheme == "https",
    )


def _set_password(user: User, new_password: str) -> None:
    """Store a new password and sign out every existing session of the user.

    Bumping token_version makes require_user refuse every JWT issued before
    (same mechanism as logout). Callers that act for the user's own session
    hand back a fresh token, so only the *other* sessions are signed out.
    """
    user.password_hash = hash_password(new_password)
    user.token_version = (user.token_version or 0) + 1


# ── Public Endpoints ──────────────────────────────────────────────────────────

@router.get("/setup-required")
async def check_setup_required(session: AsyncSession = Depends(get_session)):
    """Check if any users with passwords exist. If not, frontend shows registration."""
    count = (
        await session.exec(
            select(func.count(User.id)).where(User.password_hash.isnot(None))  # type: ignore[arg-type]
        )
    ).one()
    return {"setup_required": count == 0}


@router.post("/register", response_model=TokenResponse)
async def register(payload: RegisterRequest, session: AsyncSession = Depends(get_session)):
    """Create first admin user. Only works when no users with passwords exist."""
    user_count = (
        await session.exec(
            select(func.count(User.id)).where(User.password_hash.isnot(None))  # type: ignore[arg-type]
        )
    ).one()

    if user_count > 0:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Registration geschlossen. Bitte einen Admin kontaktieren.",
        )

    # Check for existing user record without password (e.g. from settings)
    existing = (await session.exec(select(User).where(User.email == payload.email))).first()

    if existing and existing.password_hash:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail="User existiert bereits.")

    if existing:
        # Activate existing user record
        existing.password_hash = hash_password(payload.password)
        existing.name = payload.name
        existing.role = "admin"
        existing.is_active = True
        session.add(existing)
        user = existing
    else:
        user = User(
            email=payload.email,
            name=payload.name,
            password_hash=hash_password(payload.password),
            role="admin",
        )
        session.add(user)

    # The first admin of a NEW install: the setup wizard is due. Same commit
    # as the user, so there is never an admin without this marker.
    await first_run.set_state(session, first_run.PENDING, commit=False)

    await session.commit()
    await session.refresh(user)

    token = create_access_token(str(user.id), user.role, user.token_version)
    return TokenResponse(access_token=token, user=_user_dict(user))


@router.post("/login", response_model=TokenResponse)
async def login(
    payload: LoginRequest,
    request: Request,
    session: AsyncSession = Depends(get_session),
):
    """Authenticate with email and password, returns JWT."""
    # request.client.host is only the REAL client IP because uvicorn runs
    # with --proxy-headers (backend/Dockerfile) and a trust list that contains
    # Caddy but not the host gateway (backend/docker-entrypoint.sh exports
    # FORWARDED_ALLOW_IPS, computed in app/proxy_trust.py) —
    # without that, this is unconditionally Caddy's own container IP for
    # every request, which buckets every user's login attempts together
    # (PR #404 Rex review: 5 failed attempts from anyone locks out
    # everyone for 15 min, and per-attacker limiting doesn't work at all).
    # See test_proxy_headers_trust.py for the underlying mechanism.
    client_ip = request.client.host if request.client else "unknown"
    _check_rate_limit(client_ip)

    result = await session.exec(select(User).where(User.email == payload.email))
    user = result.first()

    if not user or not user.password_hash or not verify_password(payload.password, user.password_hash):
        _record_failed_attempt(client_ip)
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Falsche E-Mail oder Passwort.",
        )

    if not user.is_active:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Account deaktiviert.",
        )

    _clear_attempts(client_ip)
    token = create_access_token(str(user.id), user.role, user.token_version)

    # Set the SSE-auth cookie (HttpOnly — no JS access, no token in URL logs)
    response = JSONResponse(
        content=TokenResponse(access_token=token, user=_user_dict(user)).model_dump(),
    )
    _set_session_cookie(response, request, token)
    return response


# ── Authenticated Endpoints ──────────────────────────────────────────────────


@router.post("/logout")
async def logout(
    current_user: User = Depends(require_user),
    session: AsyncSession = Depends(get_session),
):
    """Logout — invalidates all existing JWTs via a token_version increment."""
    current_user.token_version += 1
    session.add(current_user)
    await session.commit()

    response = JSONResponse(content={"status": "ok"})
    response.delete_cookie("mc_sse_token", path="/")
    return response


@router.get("/me")
async def get_me(current_user: User = Depends(require_user)):
    """Get current authenticated user info."""
    return _user_dict(current_user)


@router.get("/first-run")
async def get_first_run(
    current_user: User = Depends(require_user),
    session: AsyncSession = Depends(get_session),
):
    """Is the first-run setup wizard still due for THIS user?
    (services/first_run.py)

    The frontend sends the caller to /setup while this is true — after the
    registration, but also after any later login or reload, until the wizard
    is finished. Only admins: the wizard writes provider keys and the GitHub
    config, which nobody else may do. Installs older than the marker are
    never pending."""
    pending = has_role(current_user, Role.ADMIN) and await first_run.wizard_pending(session)
    return {"wizard_pending": pending}


@router.post("/first-run/complete")
async def complete_first_run(
    _user: User = Depends(require_role(Role.ADMIN)),
    session: AsyncSession = Depends(get_session),
):
    """The operator left the wizard via its final button — never again."""
    await first_run.set_state(session, first_run.DONE)
    return {"wizard_pending": False}


# ── Step-up re-authentication (services/step_up.py, ADR-094) ────────────────


class StepUpRequest(BaseModel):
    password: str = Field(min_length=1, max_length=1024)


@router.get("/step-up")
async def step_up_availability(
    request: Request,
    current_user: User = Depends(require_user),
):
    """Can THIS session confirm a dangerous action with its password?

    The UI asks before it shows a button that needs step-up: accounts
    without a password and LOCAL_AUTH_TOKEN callers get no button (v1),
    the reason says why."""
    from app.services import step_up

    reason = step_up.unavailable_reason(request, current_user)
    return {
        "available": reason is None,
        "reason": reason,
        "ttl_seconds": step_up.STEP_UP_TTL_SECONDS,
    }


@router.post("/step-up")
async def step_up_confirm(
    payload: StepUpRequest,
    request: Request,
    current_user: User = Depends(require_user),
):
    """Confirm the password again and get a single-use step-up token
    (valid 5 minutes) for ONE dangerous request (header ``X-MC-Step-Up``).

    Same brake as /login: failures count against the caller's IP — shared
    with failed logins — and against the account itself, 5 per 15 minutes."""
    from app.services import step_up

    reason = step_up.unavailable_reason(request, current_user)
    if reason is not None:
        raise step_up.refusal(status.HTTP_403_FORBIDDEN, reason)

    # Real client IP — see the note in login().
    client_ip = request.client.host if request.client else "unknown"
    account_key = f"user:{current_user.id}"
    _check_rate_limit(client_ip)
    _check_rate_limit(account_key)

    if not verify_password(payload.password, current_user.password_hash or ""):
        _record_failed_attempt(client_ip)
        _record_failed_attempt(account_key)
        raise step_up.refusal(status.HTTP_401_UNAUTHORIZED, step_up.WRONG_PASSWORD)

    # Only the account's own counter is reset: a success here must not wipe
    # failed logins other people made from the same address.
    _clear_attempts(account_key)
    try:
        token = await step_up.issue(
            user_id=str(current_user.id),
            token_version=current_user.token_version or 0,
        )
    except Exception as exc:  # noqa: BLE001 — Redis down
        raise step_up.refusal(status.HTTP_503_SERVICE_UNAVAILABLE, step_up.UNAVAILABLE) from exc
    return {"step_up_token": token, "expires_in": step_up.STEP_UP_TTL_SECONDS}


class StreamTicketRequest(BaseModel):
    # The exact path of the SSE/WebSocket endpoint the ticket is for,
    # e.g. "/api/v1/agents/stream". No query string, no host.
    path: str = Field(min_length=1, max_length=512)


_SYNTHETIC_LEGACY_ADMIN_ID = uuid.UUID("00000000-0000-0000-0000-000000000001")


@router.post("/stream-ticket")
async def issue_stream_ticket(
    payload: StreamTicketRequest,
    request: Request,
    current_user: User = Depends(require_user),
):
    """Mint a short-lived, single-use ticket for opening ONE stream.

    EventSource/WebSocket cannot send an Authorization header; the ticket
    goes into the URL as ``?ticket=`` instead of the login JWT, so a URL that
    ends up in a proxy or access log no longer carries a reusable
    credential. The ticket is bound to the caller and to ``path``, expires
    after ``STREAM_TICKET_TTL_SECONDS`` (default 60) and is consumed by the
    first connection. See services/stream_tickets.py.
    """
    from app.services.stream_tickets import is_stream_path, issue_ticket

    # Header only: the HttpOnly SSE cookie is sent along with any same-site
    # request (a preview page on another localhost port included), and the
    # legacy ?token= is exactly the leak this endpoint replaces. Neither may
    # be turned into a ticket that opens a terminal or shell.
    if not request.headers.get("authorization", "").lower().startswith("bearer "):
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="stream tickets require an Authorization header",
        )

    if not is_stream_path(payload.path):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="path is not a stream endpoint",
        )
    try:
        ticket = await issue_ticket(
            user_id=str(current_user.id),
            token_version=current_user.token_version or 0,
            path=payload.path,
            legacy_admin=current_user.id == _SYNTHETIC_LEGACY_ADMIN_ID,
        )
    except Exception as exc:  # noqa: BLE001 — Redis down
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="stream tickets unavailable",
        ) from exc
    return {"ticket": ticket, "expires_in": settings.stream_ticket_ttl_seconds}


@router.patch("/me")
async def update_me(
    payload: UpdateProfileRequest,
    request: Request,
    current_user: User = Depends(require_user),
    session: AsyncSession = Depends(get_session),
):
    """Update own profile (name, preferred_name, timezone, password)."""
    if payload.name is not None:
        current_user.name = payload.name.strip()
    if payload.preferred_name is not None:
        current_user.preferred_name = payload.preferred_name.strip() or None
    if payload.timezone is not None:
        current_user.timezone = payload.timezone

    # Password change requires current password verification
    password_changed = False
    if payload.new_password is not None:
        if not payload.current_password:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="Aktuelles Passwort ist erforderlich.",
            )
        if not current_user.password_hash or not verify_password(
            payload.current_password, current_user.password_hash
        ):
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="Aktuelles Passwort ist falsch.",
            )
        _set_password(current_user, payload.new_password)
        password_changed = True

    session.add(current_user)
    await session.commit()
    await session.refresh(current_user)
    if not password_changed:
        return _user_dict(current_user)
    # Every other session is signed out now; this one carries on with a
    # fresh token (the frontend stores access_token right away).
    token = create_access_token(str(current_user.id), current_user.role, current_user.token_version)
    response = JSONResponse(content={**_user_dict(current_user), "access_token": token})
    _set_session_cookie(response, request, token)
    return response


# ── Admin: User Management ───────────────────────────────────────────────────

@router.get("/users")
async def list_users(
    session: AsyncSession = Depends(get_session),
    _: User = Depends(require_role(Role.ADMIN)),
):
    """List all users (admin only)."""
    result = await session.exec(select(User).order_by(User.created_at))
    users = result.all()
    return [
        {
            **_user_dict(u),
            "is_active": u.is_active,
            "has_password": u.password_hash is not None,
            "created_at": u.created_at.isoformat() if u.created_at else None,
        }
        for u in users
    ]


@router.post("/users", status_code=status.HTTP_201_CREATED)
async def create_user(
    payload: CreateUserRequest,
    session: AsyncSession = Depends(get_session),
    _: User = Depends(require_role(Role.ADMIN)),
):
    """Create a new user (admin only)."""
    existing = (await session.exec(select(User).where(User.email == payload.email))).first()
    if existing:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail="E-Mail bereits vergeben.")

    if payload.role not in ("admin", "operator", "viewer"):
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Ungültige Rolle.")

    user = User(
        email=payload.email,
        name=payload.name,
        password_hash=hash_password(payload.password),
        role=payload.role,
    )
    session.add(user)
    await session.commit()
    await session.refresh(user)
    return {**_user_dict(user), "is_active": user.is_active}


@router.patch("/users/{user_id}")
async def update_user(
    user_id: uuid.UUID,
    payload: UpdateUserRequest,
    request: Request,
    session: AsyncSession = Depends(get_session),
    admin: User = Depends(require_role(Role.ADMIN)),
):
    """Update a user's role, active status, or password (admin only)."""
    user = await session.get(User, user_id)
    if not user:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="User nicht gefunden.")

    if payload.name is not None:
        user.name = payload.name
    if payload.role is not None:
        if payload.role not in ("admin", "operator", "viewer"):
            raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Ungültige Rolle.")
        # Prevent removing the last admin
        if user.role == "admin" and payload.role != "admin":
            admin_count = (
                await session.exec(
                    select(func.count(User.id)).where(User.role == "admin", User.is_active == True)  # noqa: E712
                )
            ).one()
            if admin_count <= 1:
                raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Letzten Admin kann man nicht degradieren.")
        user.role = payload.role
    if payload.is_active is not None:
        # Prevent deactivating the last admin
        if user.role == "admin" and not payload.is_active:
            admin_count = (
                await session.exec(
                    select(func.count(User.id)).where(User.role == "admin", User.is_active == True)  # noqa: E712
                )
            ).one()
            if admin_count <= 1:
                raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Letzten Admin kann man nicht deaktivieren.")
        user.is_active = payload.is_active
    if payload.password is not None:
        # Signs the user out on every device (a reset is what an admin does
        # when an account may be compromised).
        _set_password(user, payload.password)

    session.add(user)
    await session.commit()
    await session.refresh(user)
    result = {**_user_dict(user), "is_active": user.is_active}
    if payload.password is not None and user.id == admin.id:
        # An admin resetting their own password through the user list keeps
        # this session, like PATCH /me does.
        token = create_access_token(str(user.id), user.role, user.token_version)
        response = JSONResponse(content={**result, "access_token": token})
        _set_session_cookie(response, request, token)
        return response
    return result
