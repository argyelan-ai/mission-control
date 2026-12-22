"""
SSE fan-out via Redis pub/sub.
Each SSE endpoint subscribes to one or more Redis channels.
Publishers call broadcast() to push events to all connected clients.
"""

import asyncio
import json
import uuid
from collections.abc import AsyncGenerator, Callable, Coroutine
from contextlib import asynccontextmanager
from typing import Any, TypeVar

import redis.asyncio as aioredis
from sse_starlette.sse import EventSourceResponse

from app.config import settings
from app.redis_client import get_redis

T = TypeVar("T")


async def broadcast(channel: str, event_type: str, data: dict) -> None:
    redis = await get_redis()
    payload = json.dumps({"id": str(uuid.uuid4()), "event": event_type, "data": data})
    await redis.publish(channel, payload)


_undisturbed_tasks: set[asyncio.Task] = set()


async def undisturbed(coro: Coroutine[Any, Any, T]) -> T:
    """Awaits ``coro`` in a task of its own, so it runs to its end when the
    client goes away. A disconnect cancels the stream at EVERY await, the ones
    in its cleanup included: a database session caught in the middle kept its
    pool connection until the garbage collector came by (measured with a
    client cut off at random moments)."""
    task = asyncio.create_task(coro)
    _undisturbed_tasks.add(task)
    task.add_done_callback(_undisturbed_tasks.discard)
    return await asyncio.shield(task)


@asynccontextmanager
async def subscription(*channels: str) -> AsyncGenerator[Any, None]:
    """An own Redis connection subscribed to ``channels``, closed at the end."""
    pubsub_redis = aioredis.from_url(settings.redis_url, encoding="utf-8", decode_responses=True)
    pubsub = pubsub_redis.pubsub()
    try:
        await pubsub.subscribe(*channels)
        yield pubsub
    finally:
        await undisturbed(_unsubscribe(pubsub_redis, pubsub, channels))


async def _unsubscribe(pubsub_redis: Any, pubsub: Any, channels: tuple[str, ...]) -> None:
    try:
        await pubsub.unsubscribe(*channels)
    finally:
        await pubsub.aclose()
        await pubsub_redis.aclose()


# Per-channel translator: receives (channel name, parsed payload) and returns the
# payload — rewritten or unchanged — or None to drop it.
Transform = Callable[[str, dict], dict | None]


async def _sse_generator(
    channels: list[str],
    ping_interval: int = settings.sse_ping_interval,
    transform: Transform | None = None,
) -> AsyncGenerator[dict, None]:
    try:
        async with subscription(*channels) as pubsub:
            while True:
                # ``timeout`` MUST go to get_message itself: without it (default 0.0)
                # redis-py returns None immediately, ``wait_for`` therefore never ran
                # into its timeout, and every round sent a ping —
                # 57,000 per second and 1.4 MB/s per open tab (live finding
                # 2026-09-02, since the first release).
                message = await pubsub.get_message(
                    ignore_subscribe_messages=True, timeout=ping_interval
                )
                if message is not None:
                    try:
                        payload = json.loads(message["data"])
                        if transform is not None:
                            payload = transform(message.get("channel", ""), payload)
                            if payload is None:
                                continue
                        yield {
                            "id": payload.get("id", str(uuid.uuid4())),
                            "event": payload.get("event", "message"),
                            "data": json.dumps(payload.get("data", {})),
                        }
                    except (json.JSONDecodeError, KeyError):
                        pass
                else:
                    # Send keepalive ping
                    yield {"event": "ping", "data": "{}"}
    except asyncio.CancelledError:
        pass


#: Headers every SSE response carries. sse-starlette already sends
#: ``X-Accel-Buffering: no`` and defaults Cache-Control to ``no-store``;
#: ``no-transform`` is added on top so no proxy may compress (and thereby
#: buffer) the stream. Live finding 19.10.2026: Next's built-in compression
#: behind the /api rewrite on :3000 gzipped the chat stream and held ping +
#: state back — the chat said "Status unklar" while the backend had long
#: answered. The ``compression`` middleware Next uses skips any response with
#: ``no-transform``, so this stays safe even if next.config.ts's
#: ``compress: false`` is ever reverted.
SSE_HEADERS: dict[str, str] = {"Cache-Control": "no-store, no-transform"}


class _ClosingResponse(EventSourceResponse):
    """Closes its generator when the response ends. sse-starlette does not: a
    client that goes away while a frame is being sent left the generator
    waiting at its ``yield``, and its cleanup to the garbage collector."""

    async def __call__(self, scope, receive, send) -> None:
        try:
            await super().__call__(scope, receive, send)
        finally:
            await undisturbed(self._close_content())

    async def _close_content(self) -> None:
        aclose = getattr(self.body_iterator, "aclose", None)
        if aclose is not None:
            await aclose()


def sse_response(content) -> EventSourceResponse:
    """The ONE way to build an SSE response in this app (see SSE_HEADERS)."""
    return _ClosingResponse(content, headers=SSE_HEADERS)


def make_sse_response(
    channels: list[str], transform: Transform | None = None
) -> EventSourceResponse:
    return sse_response(_sse_generator(channels, transform=transform))
