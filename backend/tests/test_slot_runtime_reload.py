"""Reload instead of restart (ADR-078, PR 2).

A recipe switch must no longer trigger container restarts. For omp it is enough
to rewrite ``models.yml`` + ``omp.env`` INSIDE the running container
(``docker exec <container> render-omp-config.sh``) — ``launch-omp.sh`` re-reads
``omp.env`` on every window respawn, and the bridge respawns window 0
for every task.

Secured here:
  * omp agent → exec path, NO restart, no health deadline,
  * exec fails → restart as before (fallback),
  * other harness → restart unchanged (no exec),
  * the event says which path was taken (``mode``),
  * the scripts themselves: the entrypoint no longer aborts immediately and calls the
    renderer, the renderer is in PATH.

Test data are called box-a / recipe-x / agent-a. No Docker: ``reload_omp_config``
and ``restart_docker_agent_container`` are replaced.
"""

from __future__ import annotations

from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from app.models.agent import Agent
from app.models.runtime import Runtime
from app.services import runtime_propagation as rp

DOCKER = Path(__file__).resolve().parents[2] / "docker"


async def _runtime(session, **kw) -> Runtime:
    fields = dict(
        slug="box-a-slot",
        display_name="BOX-A :8000",
        runtime_type="openai_compatible",
        endpoint="http://192.0.2.10:8000/v1",
        model_identifier="org/recipe-x",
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


@pytest.mark.asyncio
async def test_omp_agent_is_reloaded_without_a_restart(async_session):
    rt = await _runtime(async_session)
    agent = await _agent(async_session, rt)

    reload_mock = MagicMock(return_value={"status": "reloaded"})
    restart_mock = MagicMock(return_value={"status": "restarted"})
    health_mock = AsyncMock(return_value={"healthy": True})
    p1, p2, p3 = _lock_patches()
    with p1, p2, p3, \
         patch.object(rp, "reload_omp_config", reload_mock), \
         patch.object(rp, "restart_docker_agent_container", restart_mock), \
         patch.object(rp, "wait_for_agent_healthy", health_mock):
        await rp._sync_one(async_session, agent)

    assert reload_mock.call_count == 1
    assert restart_mock.call_count == 0
    # No health deadline: the container was not touched at all.
    assert health_mock.await_count == 0
    await async_session.refresh(agent)
    assert agent.pending_runtime_sync is False
    assert agent.model == "org/recipe-x"


@pytest.mark.asyncio
async def test_reload_failure_falls_back_to_restart(async_session):
    """Sabotage: old image without the script → the old path keeps working."""
    rt = await _runtime(async_session)
    agent = await _agent(async_session, rt)

    reload_mock = MagicMock(return_value={"status": "error: no such file"})
    restart_mock = MagicMock(return_value={"status": "restarted"})
    health_mock = AsyncMock(return_value={"healthy": True})
    p1, p2, p3 = _lock_patches()
    with p1, p2, p3, \
         patch.object(rp, "reload_omp_config", reload_mock), \
         patch.object(rp, "restart_docker_agent_container", restart_mock), \
         patch.object(rp, "wait_for_agent_healthy", health_mock):
        await rp._sync_one(async_session, agent)

    assert reload_mock.call_count == 1
    assert restart_mock.call_count == 1
    assert health_mock.await_count == 1
    await async_session.refresh(agent)
    assert agent.pending_runtime_sync is False


@pytest.mark.asyncio
async def test_other_harnesses_keep_the_restart_path(async_session):
    """openclaude & co. have no render-omp-config.sh — nothing changes."""
    rt = await _runtime(async_session)
    agent = await _agent(async_session, rt, harness="openclaude")

    reload_mock = MagicMock(return_value={"status": "reloaded"})
    restart_mock = MagicMock(return_value={"status": "restarted"})
    p1, p2, p3 = _lock_patches()
    with p1, p2, p3, \
         patch.object(rp, "reload_omp_config", reload_mock), \
         patch.object(rp, "restart_docker_agent_container", restart_mock), \
         patch.object(rp, "wait_for_agent_healthy",
                      AsyncMock(return_value={"healthy": True})):
        await rp._sync_one(async_session, agent)

    assert reload_mock.call_count == 0
    assert restart_mock.call_count == 1


@pytest.mark.asyncio
async def test_event_says_which_way_was_taken(async_session):
    rt = await _runtime(async_session)
    agent = await _agent(async_session, rt)

    events: list[tuple[str, dict]] = []

    async def _emit(_session, event_type, _title, **kw):
        events.append((event_type, kw.get("detail") or {}))

    p1, p2, p3 = _lock_patches()
    with p1, p2, p3, \
         patch.object(rp, "reload_omp_config",
                      MagicMock(return_value={"status": "reloaded"})), \
         patch.object(rp, "restart_docker_agent_container",
                      MagicMock(return_value={"status": "restarted"})), \
         patch.object(rp, "wait_for_agent_healthy",
                      AsyncMock(return_value={"healthy": True})), \
         patch.object(rp, "emit_event", _emit):
        await rp._sync_one(async_session, agent)

    synced = [d for t, d in events if t == "agent.model_synced"]
    assert synced and synced[0]["mode"] == "reload"


def test_reload_never_targets_a_non_agent_container(async_session):
    """Tripwire: the container name comes ONLY from the agent slug.

    A ``docker exec`` into a model container would be the incident that
    ADR-059 abolished.
    """
    import subprocess

    agent = Agent(name="agent-a", role="developer", agent_runtime="cli-bridge")
    captured: list[list[str]] = []

    def _fake_run(cmd, **_kw):
        captured.append(cmd)
        return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")

    env = {"OPENAI_BASE_URL": "http://192.0.2.10:8000/v1", "OPENAI_MODEL": "org/recipe-x"}
    with patch("subprocess.run", _fake_run):
        result = rp.reload_omp_config(agent, env)

    assert result["status"] == "reloaded"
    cmd = captured[0]
    assert cmd[0:2] == ["docker", "exec"]
    # The container name stands directly before the script — in between there are only the
    # `-e` pairs (since the follow-up 2026-09-06, see test_omp_reload_env.py).
    assert cmd[cmd.index("render-omp-config.sh") - 1] == "mc-agent-agent-a"


# ── The scripts themselves ───────────────────────────────────────────────────────


def test_render_script_exists_and_is_wired_into_the_image():
    script = DOCKER / "omp-bridge" / "render-omp-config.sh"
    assert script.is_file()
    source = script.read_text(encoding="utf-8")
    # It renders BOTH files — omp.env alone is not enough (models.yml is
    # the provider, without which omp does not resolve the model at all).
    assert "models.yml" in source and "omp.env" in source
    assert "--no-bootstrap" in source and "--wait" in source

    dockerfile = (DOCKER / "omp-bridge" / "Dockerfile").read_text(encoding="utf-8")
    assert "COPY render-omp-config.sh /opt/omp-bridge/render-omp-config.sh" in dockerfile
    # Symlink in PATH: `docker exec` does not start a login shell.
    assert "/usr/local/bin/render-omp-config.sh" in dockerfile


def test_omp_entrypoint_calls_the_renderer_and_no_longer_exits_at_once():
    source = (DOCKER / "omp-bridge" / "entrypoint.sh").read_text(encoding="utf-8")
    assert "/opt/omp-bridge/render-omp-config.sh --no-bootstrap" in source
    assert "render-omp-config.sh --wait 1800" in source
    # The template may only exist ONCE (in the renderer), otherwise
    # start and reload drift apart.
    assert "providers:" not in source
    assert "mc-openai:" not in source


def test_base_entrypoint_waits_for_a_model_before_giving_up():
    source = (DOCKER / "mc-agent-base" / "entrypoint.sh").read_text(encoding="utf-8")
    assert "_wait_for_bootstrap_model" in source
    # The latch stays: without a model it is not started after all.
    assert "FATAL: OPENAI_MODEL not set" in source
    # And it comes AFTER the waiting, not before.
    assert source.index("_wait_for_bootstrap_model()") < source.index(
        "FATAL: OPENAI_MODEL not set"
    )
