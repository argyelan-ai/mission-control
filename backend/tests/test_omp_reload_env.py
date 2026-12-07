"""The reload must BRING the model ALONG (follow-up to ADR-078, 06.09.2026).

Live finding (slot runtime, PR #430/#432): after a recipe switch the
sync reported for every omp agent

    omp reload for <Agent> not possible (error: [render-omp-config] no model
    known (OPENAI_BASE_URL/OPENAI_MODEL empty)) — falling back to restart

and afterwards ``model sync for <Agent> failed (8/3): health check failed: timeout
after 60s``. Cause: ``docker exec <container> render-omp-config.sh`` WITHOUT
values made the script call the bootstrap — and its ``curl`` did not send the
``Authorization: Bearer <INTERNAL_BOOTSTRAP_SECRET>`` that
``internal.agent_bootstrap`` demands (HTTP 401). So the values stayed empty.

Covered — every check with a sabotage probe (a counter case that would pass
without the new rule):

  * the exec brings the values from ``build_runtime_env`` as ``-e`` and
    calls ``--no-bootstrap`` · counter case: if the model is missing, nothing is
    exec'd at all,
  * the values come from the SAME source as at container start (no
    second truth) · counter case: a different model in the row ⇒ different
    ``-e`` value,
  * the fallback restart waits 90 s for omp like the switcher · counter case:
    another harness keeps 60 s,
  * a given-up agent is not restarted in every round ·
    counter case: without a cooldown the same round restarts,
  * the script itself sends the bootstrap key, names the
    HTTP code and keeps an existing API key.

Test data are called box-a / recipe-x / agent-a. No Docker, no network.
"""

from __future__ import annotations

import subprocess
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from app.models.agent import Agent
from app.models.runtime import Runtime
from app.redis_client import RedisKeys, get_redis
from app.services import runtime_propagation as rp

DOCKER = Path(__file__).resolve().parents[2] / "docker"


async def _runtime(session, **kw) -> Runtime:
    fields = dict(
        slug="box-a-slot",
        display_name="BOX-A :8000",
        runtime_type="openai_compatible",
        endpoint="http://192.0.2.10:8000/v1",
        model_identifier="org/recipe-x",
        max_context_len=131072,
        is_slot=True,
        enabled=True,
    )
    fields.update(kw)
    rt = Runtime(**fields)
    session.add(rt)
    await session.commit()
    await session.refresh(rt)
    return rt


async def _agent(session, rt, *, harness="omp") -> Agent:
    agent = Agent(
        name="agent-a",
        role="developer",
        agent_runtime="cli-bridge",
        runtime_id=rt.id,
        harness=harness,
        model="org/old-recipe",
        pending_runtime_sync=True,
    )
    session.add(agent)
    await session.commit()
    await session.refresh(agent)
    return agent


def _lock_patches():
    return (
        patch.object(rp, "_acquire_lock", AsyncMock(return_value=True)),
        patch.object(rp, "_release_lock", AsyncMock()),
        patch.object(rp, "sync_docker_agent_files", AsyncMock()),
    )


# ── 1. The exec brings the values along ──────────────────────────────────────


def test_exec_carries_the_values_and_skips_the_bootstrap():
    agent = Agent(name="agent-a", role="developer", agent_runtime="cli-bridge")
    captured: list[list[str]] = []

    def _fake_run(cmd, **_kw):
        captured.append(cmd)
        return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")

    env = {
        "OPENAI_BASE_URL": "http://192.0.2.10:8000/v1",
        "OPENAI_MODEL": "org/recipe-x",
        "OMP_CONTEXT_WINDOW": "131072",
    }
    with patch("subprocess.run", _fake_run):
        result = rp.reload_omp_config(agent, env)

    assert result["status"] == "reloaded"
    cmd = captured[0]
    assert cmd[0:2] == ["docker", "exec"]
    # The container name still comes ONLY from the agent slug (ADR-059).
    assert cmd[cmd.index(rp._OMP_RENDER_SCRIPT) - 1] == "mc-agent-agent-a"
    assert cmd[-1] == "--no-bootstrap"
    for key, value in env.items():
        assert "-e" in cmd and f"{key}={value}" in cmd


def test_without_a_model_nothing_is_execed():
    """Sabotage: empty row ⇒ honest error instead of an exec into the blue."""
    agent = Agent(name="agent-a", role="developer", agent_runtime="cli-bridge")
    run_mock = MagicMock()
    with patch("subprocess.run", run_mock):
        result = rp.reload_omp_config(agent, {"OPENAI_BASE_URL": "http://x/v1"})
    assert result["status"].startswith("error")
    assert "OPENAI_MODEL" in result["status"]
    assert run_mock.call_count == 0


# ── 2. One source: build_runtime_env ────────────────────────────────────────


@pytest.mark.asyncio
async def test_sync_passes_the_bootstrap_values_to_the_reload(async_session):
    rt = await _runtime(async_session)
    agent = await _agent(async_session, rt)

    reload_mock = MagicMock(return_value={"status": "reloaded"})
    restart_mock = MagicMock(return_value={"status": "restarted"})
    p1, p2, p3 = _lock_patches()
    with p1, p2, p3, \
         patch.object(rp, "reload_omp_config", reload_mock), \
         patch.object(rp, "restart_docker_agent_container", restart_mock):
        await rp._sync_one(async_session, agent)

    assert restart_mock.call_count == 0
    passed_env = reload_mock.call_args[0][1]
    from app.routers.internal import build_runtime_env

    assert passed_env == await build_runtime_env(rt, async_session, agent=agent)
    assert passed_env["OPENAI_BASE_URL"] == "http://192.0.2.10:8000/v1"
    assert passed_env["OPENAI_MODEL"] == "org/recipe-x"
    assert passed_env["OMP_CONTEXT_WINDOW"] == "131072"


@pytest.mark.asyncio
async def test_a_different_row_yields_different_values(async_session):
    """Counter case: the model comes from the row, not from a copy."""
    rt = await _runtime(
        async_session,
        model_identifier="org/recipe-y",
        endpoint="http://192.0.2.11:9000/v1",
    )
    agent = await _agent(async_session, rt)

    reload_mock = MagicMock(return_value={"status": "reloaded"})
    p1, p2, p3 = _lock_patches()
    with p1, p2, p3, patch.object(rp, "reload_omp_config", reload_mock):
        await rp._sync_one(async_session, agent)

    passed_env = reload_mock.call_args[0][1]
    assert passed_env["OPENAI_MODEL"] == "org/recipe-y"
    assert passed_env["OPENAI_BASE_URL"] == "http://192.0.2.11:9000/v1"


# ── 3. Fallback restart: cooldown as with the switcher ───────────────────────


@pytest.mark.asyncio
async def test_fallback_restart_waits_as_long_as_the_switch(async_session):
    from app.services.agent_runtime_switch import HEALTH_TIMEOUT_RESTART_OMP

    rt = await _runtime(async_session)
    agent = await _agent(async_session, rt)

    health_mock = AsyncMock(return_value={"healthy": True})
    p1, p2, p3 = _lock_patches()
    with p1, p2, p3, \
         patch.object(rp, "reload_omp_config",
                      MagicMock(return_value={"status": "error: kaputt"})), \
         patch.object(rp, "restart_docker_agent_container",
                      MagicMock(return_value={"status": "restarted"})), \
         patch.object(rp, "wait_for_agent_healthy", health_mock):
        await rp._sync_one(async_session, agent)

    assert health_mock.await_args.kwargs["timeout"] == HEALTH_TIMEOUT_RESTART_OMP
    assert HEALTH_TIMEOUT_RESTART_OMP == 180


@pytest.mark.asyncio
async def test_other_harnesses_keep_the_short_deadline(async_session):
    """Counter case: only omp needs the longer wait (TUI glyphs)."""
    rt = await _runtime(async_session)
    agent = await _agent(async_session, rt, harness="openclaude")

    health_mock = AsyncMock(return_value={"healthy": True})
    p1, p2, p3 = _lock_patches()
    with p1, p2, p3, \
         patch.object(rp, "restart_docker_agent_container",
                      MagicMock(return_value={"status": "restarted"})), \
         patch.object(rp, "wait_for_agent_healthy", health_mock):
        await rp._sync_one(async_session, agent)

    assert health_mock.await_args.kwargs["timeout"] == 60


# ── 4. No restart carousel after giving up ───────────────────────────────────


@pytest.mark.asyncio
async def test_giving_up_starts_a_cooldown(async_session):
    rt = await _runtime(async_session)
    agent = await _agent(async_session, rt)
    redis = await get_redis()
    await redis.set(
        RedisKeys.agent_model_sync_fails(str(agent.id)), rp.MAX_SYNC_ATTEMPTS - 1
    )

    p1, p2, p3 = _lock_patches()
    with p1, p2, p3, \
         patch.object(rp, "reload_omp_config",
                      MagicMock(return_value={"status": "error: kaputt"})), \
         patch.object(rp, "restart_docker_agent_container",
                      MagicMock(return_value={"status": "restarted"})), \
         patch.object(rp, "wait_for_agent_healthy",
                      AsyncMock(return_value={"healthy": False, "reason": "timeout"})):
        await rp._sync_one(async_session, agent)

    assert await redis.exists(RedisKeys.agent_model_sync_giveup(str(agent.id)))


@pytest.mark.asyncio
async def test_cooldown_blocks_the_next_round(async_session):
    """The live finding "8/3": every round flagged anew, every round a restart."""
    rt = await _runtime(async_session)
    agent = await _agent(async_session, rt)
    redis = await get_redis()
    await redis.set(RedisKeys.agent_model_sync_giveup(str(agent.id)), "1")

    reload_mock = MagicMock(return_value={"status": "error: kaputt"})
    restart_mock = MagicMock(return_value={"status": "restarted"})
    p1, p2, p3 = _lock_patches()
    with p1, p2, p3, \
         patch.object(rp, "reload_omp_config", reload_mock), \
         patch.object(rp, "restart_docker_agent_container", restart_mock), \
         patch.object(rp, "wait_for_agent_healthy",
                      AsyncMock(return_value={"healthy": True})):
        await rp._sync_one(async_session, agent)

    assert restart_mock.call_count == 0
    assert reload_mock.call_count == 0
    await async_session.refresh(agent)
    assert agent.pending_runtime_sync is False


@pytest.mark.asyncio
async def test_without_the_cooldown_the_round_runs(async_session):
    """Sabotage counter probe: without a cooldown it very much restarts."""
    rt = await _runtime(async_session)
    agent = await _agent(async_session, rt)

    restart_mock = MagicMock(return_value={"status": "restarted"})
    p1, p2, p3 = _lock_patches()
    with p1, p2, p3, \
         patch.object(rp, "reload_omp_config",
                      MagicMock(return_value={"status": "error: kaputt"})), \
         patch.object(rp, "restart_docker_agent_container", restart_mock), \
         patch.object(rp, "wait_for_agent_healthy",
                      AsyncMock(return_value={"healthy": True})):
        await rp._sync_one(async_session, agent)

    assert restart_mock.call_count == 1


@pytest.mark.asyncio
async def test_a_forced_sync_lifts_the_cooldown(async_session):
    """The operator's "force sync" button must always get through."""
    rt = await _runtime(async_session)
    agent = await _agent(async_session, rt)
    redis = await get_redis()
    await redis.set(RedisKeys.agent_model_sync_giveup(str(agent.id)), "1")

    reload_mock = MagicMock(return_value={"status": "reloaded"})
    p1, p2, p3 = _lock_patches()
    with p1, p2, p3, patch.object(rp, "reload_omp_config", reload_mock):
        await rp.sync_pending_agents(async_session, force=True, runtime_id=rt.id)

    assert reload_mock.call_count == 1
    assert not await redis.exists(RedisKeys.agent_model_sync_giveup(str(agent.id)))


# ── 5. Das Skript selbst ─────────────────────────────────────────────────────


def test_render_script_sends_the_bootstrap_secret_and_names_the_http_code():
    source = (DOCKER / "omp-bridge" / "render-omp-config.sh").read_text(
        encoding="utf-8"
    )
    assert "Authorization: Bearer ${INTERNAL_BOOTSTRAP_SECRET:-}" in source
    # Without the HTTP code in the error text a 401 only said "no model known".
    assert "http_code" in source
    assert "bootstrap HTTP" in source


def test_the_test_suite_cannot_touch_real_containers():
    """The incident itself as a check (06.09.2026).

    A test that did NOT replace ``reload_omp_config`` ran on the dev machine
    into a real agent container of the same name and rewrote its
    ``omp.env`` with test values. Since then ``conftest.block_real_docker``
    blocks every acting Docker call.
    """
    with pytest.raises(AssertionError, match="Docker"):
        subprocess.run(["docker", "exec", "mc-agent-x", "true"], capture_output=True)
    # Counter probe: plain resolving of YAML (no daemon) stays allowed, and
    # non-Docker calls anyway.
    assert subprocess.run(["true"]).returncode == 0


def test_render_script_keeps_an_existing_api_key():
    """``docker exec`` does not see the key set at runtime —
    a reload must still not throw away the running login."""
    source = (DOCKER / "omp-bridge" / "render-omp-config.sh").read_text(
        encoding="utf-8"
    )
    assert "OPENAI_API_KEY=" in source
    assert "sed -n" in source and "$OMP_ENV_FILE" in source
