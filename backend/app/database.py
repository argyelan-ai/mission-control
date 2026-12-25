"""Async SQLAlchemy engine + session management.

Pool sizing (incident 2026-09-14, ~20:00 UTC):
  pool_size=10 + max_overflow=20 → 30 connections. Expected concurrent
  checkouts: every agent polls every ~5s with ~0.1–0.2s of DB work
  → 30 pollers contribute ~30 × (0.2 / 5) ≈ 1.2 connections on average;
  UI + frontend traffic peaks around 10. Even at 3× that average the pool
  keeps ≥15 spare connections. A checkout wait of db_pool_timeout=5s
  therefore means NO connection was freed for 5s across all 30 — under
  healthy load one frees every few milliseconds — i.e. the pool is genuinely
  stuck (transactions held across non-DB awaits, CPU starvation). In that
  state the request must FAIL FAST (this timeout) instead of piling up
  behind the leak; 5s also stays under the 8s client timeout observed
  during the incident, so callers retry sooner.

Transaction-over-await rule (same incident):
  A request session must NOT hold an open transaction across an `await`
  that is not itself database work (Redis, embedding/Qdrant HTTP, git).
  Young transactions are congestion; old ones are a leak. Poll/cursor
  paths commit (releasing the connection's transaction) before such
  awaits; `managed_session` logs any session returned with an open
  transaction after db_session_hold_warn_seconds so the next occurrence
  is visible in the log without psql.
"""
import asyncio
import logging
import time
from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager

from fastapi import Request
from sqlalchemy.exc import TimeoutError as SQLAlchemyPoolTimeoutError
from sqlalchemy.ext.asyncio import create_async_engine
from sqlmodel import SQLModel
from sqlmodel.ext.asyncio.session import AsyncSession

from app.config import settings

logger = logging.getLogger("mc.database")

engine = create_async_engine(
    settings.database_url,
    echo=settings.environment == "development",
    pool_pre_ping=True,
    pool_size=10,
    max_overflow=20,
    pool_timeout=settings.db_pool_timeout,
    # An error names its statement, never the values: they are the words of
    # chats, and errors go to the log.
    hide_parameters=True,
)

#: The close that runs for a session now. A second ask joins it: two closes of
#: one session at once could hand the same pool connection back twice.
_closing: dict[int, asyncio.Task] = {}


def _closed(key: int, task: asyncio.Task) -> None:
    if _closing.get(key) is task:
        del _closing[key]
    # Nobody may be waiting any more (a cancelled request): the error is read
    # here, so it is never "never retrieved".
    if not task.cancelled() and task.exception() is not None:
        logger.warning("closing a database session failed: %r", task.exception())


async def _close_undisturbed(session: AsyncSession) -> None:
    """``session.close()`` in a task of its own, shielded: a client that goes
    away cancels its request at EVERY await, the cleanup included, and a
    close cut off in the middle leaves the pool connection to the garbage
    collector ("non-checked-in connection", seen on the chat stream route).
    Same idea as ``app.services.sse.undisturbed``. A close that already runs
    for this session is joined, not repeated."""
    key = id(session)
    task = _closing.get(key)
    if task is None:
        task = asyncio.create_task(session.close())
        _closing[key] = task
        task.add_done_callback(lambda t: _closed(key, t))
    await asyncio.shield(task)


@asynccontextmanager
async def managed_session(
    session: AsyncSession, *, route: str = "?"
) -> AsyncGenerator[AsyncSession, None]:
    """Shared session lifecycle: rollback on error, observability on return.

    Extracted from get_session() so the conftest override (and therefore
    every endpoint test) exercises the same release/logging behavior as
    production instead of a lookalike.

    Logged cases (both with endpoint + held duration):
      - pool checkout TIMEOUT: the request waited db_pool_timeout for a
        connection — the pool is exhausted; the request fails fast so it
        does not bind a connection forever (DoD: hanging request ends in
        an error, not an eternal connection hold).
      - session returned with an OPEN transaction after
        db_session_hold_warn_seconds: the leak signature from the
        2026-09-14 incident (transactions aged 279–1789s).
      - session held longer than the warn threshold without an open
        transaction (slow queries / CPU starvation congestion).
    """
    t0 = time.monotonic()
    try:
        yield session
    except SQLAlchemyPoolTimeoutError:
        held = time.monotonic() - t0
        logger.error(
            "DB pool checkout TIMEOUT after %.1fs — failing fast instead of "
            "binding a connection (endpoint=%s, pool_timeout=%.1fs)",
            held, route, settings.db_pool_timeout,
        )
        await session.rollback()
        raise
    except Exception:
        await session.rollback()
        raise
    finally:
        held = time.monotonic() - t0
        open_txn = session.in_transaction()
        await _close_undisturbed(session)
        if held >= settings.db_session_hold_warn_seconds:
            if open_txn:
                logger.warning(
                    "DB connection returned with OPEN transaction after %.1fs "
                    "(endpoint=%s) — transaction held across a non-DB await?",
                    held, route,
                )
            else:
                logger.info(
                    "DB connection held %.1fs (endpoint=%s)", held, route
                )


async def release_session(session: AsyncSession, *, route: str = "?") -> None:
    """Return the pooled connection EARLY — before a long-lived response.

    FastAPI unwinds ``Depends(get_session)`` only AFTER ``await response(...)``
    (fastapi/routing.py ``request_response``: the request-scoped
    AsyncExitStack wraps the response await). On an SSE stream or WebSocket
    proxy the response lives as long as the client stays connected, so the
    session's implicit (autobegin) transaction and its pool connection are
    pinned for the whole stream — measured 2026-09-16: holds up to 405 s,
    13 pool warnings/hour (pool exhaustion → healthcheck 500 → container
    restart, incident 2026-09-14). ``require_user`` hits the same trap for
    every auth-protected stream via its own ``Depends(get_session)``.

    Call once ALL DB work of a streaming / long-lived endpoint is done,
    BEFORE returning the response (or entering the proxy loop). ``close()``
    ends the transaction, returns the connection to the pool, and detaches
    loaded instances WITHOUT expiring them (loaded column values stay
    readable — verified against PostgreSQL 16: pool checkedout 1 → 0;
    ``rollback()`` was rejected because it expires instances and the next
    attribute access raises MissingGreenlet in async context). Idempotent:
    the later ``managed_session`` teardown closes again, harmlessly. Any
    accidental later use re-checks out a fresh connection (autobegin) —
    which is exactly the hold this helper exists to prevent.
    """
    had_txn = session.in_transaction()
    await _close_undisturbed(session)
    if had_txn:
        logger.info(
            "DB connection released early, open transaction ended (endpoint=%s)",
            route,
        )


async def get_session(request: Request) -> AsyncGenerator[AsyncSession, None]:
    route = request.url.path
    session = AsyncSession(engine, expire_on_commit=False)
    async with managed_session(session, route=route):
        yield session


def async_session_maker() -> AsyncSession:
    """Session factory for code that manages its own session lifecycle
    (e.g. the RefactorLoop in routers/powerbi.py). Mirrors get_session()'s
    construction; the caller is responsible for `async with`."""
    return AsyncSession(engine, expire_on_commit=False)


async def create_db_and_tables() -> None:
    async with engine.begin() as conn:
        await conn.run_sync(SQLModel.metadata.create_all)
