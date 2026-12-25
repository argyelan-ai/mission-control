"""A client that goes away must not leave a request's database session half closed.

Live log: "The garbage collector is trying to clean up non-checked-in
connection" from GET /agents/{id}/chat/stream. A disconnect cancels the
request at every await, the cleanup of its session included (the same
mechanism as app.services.sse.undisturbed); a close cut off in the middle
leaves the connection to the garbage collector. The close now runs to its end.
"""
import asyncio

import pytest

from app import database


class _Session:
    def __init__(self):
        self.closed = False
        self.started = asyncio.Event()

    def in_transaction(self):
        return True

    async def close(self):
        self.started.set()
        await asyncio.sleep(0.05)
        self.closed = True

    async def rollback(self):
        pass


async def _cut_off(run):
    task = asyncio.create_task(run())
    await asyncio.sleep(0)
    return task


async def test_a_cancelled_request_still_closes_its_session():
    s = _Session()

    async def request():
        async with database.managed_session(s, route="/x"):
            await asyncio.sleep(10)

    task = await _cut_off(request)
    await asyncio.sleep(0.01)
    task.cancel()                      # the client goes away
    await s.started.wait()
    task.cancel()                      # ... and the cleanup is cut off as well
    with pytest.raises(asyncio.CancelledError):
        await task
    await asyncio.sleep(0.1)
    assert s.closed


async def test_a_cancelled_early_release_still_closes_its_session():
    s = _Session()
    task = asyncio.create_task(database.release_session(s, route="/x"))
    await s.started.wait()
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    await asyncio.sleep(0.1)
    assert s.closed


async def test_a_release_cut_off_and_then_the_final_close_close_the_session_once():
    """The stream route releases its session early; a client that goes away
    cancels that, and the request's own cleanup then closes it a second time
    while the first close still runs. Both ends join the one close."""
    s = _Session()
    s.calls = 0
    plain_close = s.close

    async def counted():
        s.calls += 1
        await plain_close()

    s.close = counted

    async def request():
        async with database.managed_session(s, route="/x"):
            await database.release_session(s, route="/x")   # the early release
            await asyncio.sleep(10)

    task = await _cut_off(request)
    await s.started.wait()             # the release's close is running
    task.cancel()                      # the client goes away during release_session
    with pytest.raises(asyncio.CancelledError):
        await task
    await asyncio.sleep(0.2)
    assert s.closed
    assert s.calls == 1


async def test_a_failing_close_is_read_and_still_raised_to_the_one_who_waits():
    s = _Session()

    async def broken():
        raise RuntimeError("pool gone")

    s.close = broken
    with pytest.raises(RuntimeError):
        await database._close_undisturbed(s)
    assert not database._closing
