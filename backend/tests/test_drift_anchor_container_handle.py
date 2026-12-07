"""Live finding 05.09.2026 — the drift watcher did not recognise the anchor of an
``ssh_process`` runtime when a Docker container stands behind it.

Since #396 ``process_name`` may also be a CONTAINER NAME: many
recipe start scripts really start a container and go
to sleep. The watcher, however, only asked ``pgrep -x`` — blind for a
container. Consequence: the answer of its own engine counted as "foreign", ``model_identifier``
stayed on the HuggingFace path instead of the serving name, and an agent
got a 404 on it.

``runtime_manager.anchor_running`` already knows both cases (pgrep OR
docker inspect). The watcher now uses the same rule.
"""
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest

from app.models.runtime import Runtime
from app.services import sse as sse_mod
from app.services.agent_runtime_switch import ProbedModel
from app.services.runtime_watcher import RuntimeWatcher


def _fake_get_redis(fake_redis):
    async def _get():
        return fake_redis
    return _get


def _ssh_host():
    return SimpleNamespace(kind="ssh", ssh_host="192.0.2.10", tailscale_host=None)


def _shell_like_ssh(calls: list[str]):
    """A fake that behaves like the box: NO process of this name,
    but a RUNNING container of this name."""
    async def _run(cmd, *a, **kw):
        calls.append(cmd)
        if "docker inspect" in cmd:
            # pgrep falls through, the docker part of the command hits.
            return ("", "", 0)
        return ("", "", 1)
    return AsyncMock(side_effect=_run)


async def _mk_rt(session, **kw):
    defaults = dict(
        slug="recipe-x", display_name="recipe-x", runtime_type="ssh_process",
        endpoint="http://box-a:8000/v1", model_identifier="/models/hf/path",
        enabled=True,
    )
    defaults.update(kw)
    rt = Runtime(**defaults)
    session.add(rt)
    await session.commit()
    await session.refresh(rt)
    return rt


async def _tick_twice(watcher, session, fake_redis, served, ssh):
    with patch(
        "app.services.runtime_watcher.probe_runtime_model_info",
        new=AsyncMock(return_value=ProbedModel(served, None)),
    ), patch(
        "app.services.runtime_watcher.get_redis", _fake_get_redis(fake_redis),
    ), patch.object(
        sse_mod, "get_redis", _fake_get_redis(fake_redis),
    ), patch(
        "app.services.runtime_watcher.resolve_host_for_runtime",
        new=AsyncMock(return_value=_ssh_host()),
    ), patch(
        "app.services.runtime_manager._ssh_run", new=ssh,
    ), patch(
        "app.services.runtime_watcher.mark_agents_for_sync",
        new=AsyncMock(return_value=0),
    ):
        await watcher.tick(session=session)
        await watcher.tick(session=session)


@pytest.mark.asyncio
async def test_ssh_process_anchor_accepts_container_handle(async_session, fake_redis):
    """``process_name`` is a container name → the anchor is running, drift applies."""
    rt = await _mk_rt(async_session, slug="recipe-x-container", process_name="box-engine")
    calls: list[str] = []

    await _tick_twice(
        RuntimeWatcher(interval=90), async_session, fake_redis,
        "served-name", _shell_like_ssh(calls),
    )

    await async_session.refresh(rt)
    assert rt.model_identifier == "served-name"
    assert any("docker inspect" in c for c in calls), (
        "The anchor check must also check the container kind, not only pgrep"
    )


@pytest.mark.asyncio
async def test_ssh_process_anchor_blocked_when_neither_process_nor_container(
    async_session, fake_redis,
):
    """Counter-check: neither process nor container → foreign answer, no write."""
    rt = await _mk_rt(async_session, slug="recipe-x-down", process_name="box-engine")
    ssh = AsyncMock(return_value=("", "", 1))

    await _tick_twice(
        RuntimeWatcher(interval=90), async_session, fake_redis, "foreign-model", ssh,
    )

    await async_session.refresh(rt)
    assert rt.model_identifier == "/models/hf/path"


@pytest.mark.asyncio
async def test_ssh_process_without_handle_stays_not_own(async_session, fake_redis):
    """Unchanged (#415): without a handle there is no proof — no write."""
    rt = await _mk_rt(async_session, slug="recipe-x-nohandle")
    ssh = AsyncMock(return_value=("", "", 0))

    await _tick_twice(
        RuntimeWatcher(interval=90), async_session, fake_redis, "foreign-model", ssh,
    )

    await async_session.refresh(rt)
    assert rt.model_identifier == "/models/hf/path"


@pytest.mark.asyncio
async def test_docker_engine_anchor_behaviour_unchanged(async_session, fake_redis):
    """Docker engines keep checking their container name — if it is not running,
    the identity stays as it is."""
    rt = await _mk_rt(
        async_session, slug="docker-down", runtime_type="vllm_docker",
        container_name="box-engine", process_name=None,
    )
    ssh = AsyncMock(return_value=("exited", "", 1))

    await _tick_twice(
        RuntimeWatcher(interval=90), async_session, fake_redis, "foreign-model", ssh,
    )

    await async_session.refresh(rt)
    assert rt.model_identifier == "/models/hf/path"
