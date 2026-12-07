"""Slot runtime, core (ADR-078) — "the agent hangs on the box, not on the recipe".

What is secured here — and every check WITH a sabotage probe, i.e. a
counter-case that passes without the new rule:

  * a slot row is never the instance of a recipe (``recipe_matches_runtime``),
  * a slot row never occupies a box (``load_fleet_state.occupied``),
  * a slot row is never a displacement victim (``ensure_exclusive_host``),
  * a slot row is never revived (``_autostart_target`` /
    ``_maybe_auto_recover``),
  * the drift guard ALWAYS follows it, even without an anchor
    (``_served_answer_is_own``),
  * the switcher puts the transition marker on the slot row and writes
    model + window into it immediately,
  * the readiness gate defers a delivery as long as the marker is set,
  * ``ensure_slot_runtimes`` is idempotent, re-hangs cli-bridge agents (also
    from ``enabled = false`` rows) and leaves cloud/Kimi agents alone,
  * migration 0194 (source level): one column, server default, downgrade
    takes it back, no data rows.

Test data are called box-a / box-b / recipe-x / agent-a. No network: health probe
and ``start_runtime`` are replaced.
"""

from __future__ import annotations

import json
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest
from sqlmodel import select
from sqlmodel.ext.asyncio.session import AsyncSession

from app.models.agent import Agent
from app.models.host import Host
from app.models.local_recipe import LocalRecipe
from app.models.runtime import Runtime
from app.models.task import Task
from app.services import recipe_switcher, runtime_manager, slot_runtimes

MIGRATIONS = Path(__file__).resolve().parents[1] / "alembic" / "versions"

TEMPLATE = (
    "docker run -d --name {container_name} --label mc.runtime.slug={slug} "
    "-p {port}:8000 img"
)


# ── Aufbau ───────────────────────────────────────────────────────────────────


async def _host(session: AsyncSession, slug: str = "box-a", **kw) -> Host:
    fields = dict(display_name=slug.upper(), kind="ssh", ssh_host="192.0.2.10")
    fields.update(kw)
    host = Host(slug=slug, **fields)
    session.add(host)
    await session.commit()
    await session.refresh(host)
    return host


async def _recipe(session: AsyncSession, slug: str = "recipe-x", **kw) -> LocalRecipe:
    fields = dict(
        display_name=slug.replace("-", " ").title(),
        engine="vllm_docker",
        model_identifier=f"org/{slug}",
        launch_template=TEMPLATE,
        port=8000,
        context_len=131072,
    )
    fields.update(kw)
    recipe = LocalRecipe(slug=slug, **fields)
    session.add(recipe)
    await session.commit()
    await session.refresh(recipe)
    return recipe


async def _recipe_runtime(
    session: AsyncSession, slug: str, host: Host | None, **kw
) -> Runtime:
    fields = dict(
        display_name=slug,
        runtime_type="vllm_docker",
        endpoint="http://192.0.2.10:8000/v1",
        launch_command="docker run --label mc.runtime.slug=x img",
        model_identifier="org/recipe-x",
        exclusive_memory=True,
        enabled=True,
    )
    fields.update(kw)
    rt = Runtime(slug=slug, host_id=host.id if host else None, **fields)
    session.add(rt)
    await session.commit()
    await session.refresh(rt)
    return rt


async def _slot_runtime(session: AsyncSession, host: Host, **kw) -> Runtime:
    """A slot row per contract (ADR-078) — no anchor, no start command."""
    fields = dict(
        display_name=f"{host.display_name} :8000",
        runtime_type="openai_compatible",
        endpoint="http://192.0.2.10:8000/v1",
        model_identifier="org/recipe-x",
        exclusive_memory=False,
        is_slot=True,
        enabled=True,
    )
    fields.update(kw)
    rt = Runtime(slug=f"{host.slug}-slot", host_id=host.id, **fields)
    session.add(rt)
    await session.commit()
    await session.refresh(rt)
    return rt


async def _agent(session: AsyncSession, rt: Runtime | None, **kw) -> Agent:
    fields = dict(name="agent-a", role="developer", agent_runtime="cli-bridge")
    fields.update(kw)
    agent = Agent(runtime_id=rt.id if rt else None, **fields)
    session.add(agent)
    await session.commit()
    await session.refresh(agent)
    return agent


# ── 1. The slot row never matches a recipe ──────────────────────────────────


@pytest.mark.asyncio
async def test_slot_row_never_matches_a_recipe(session):
    """Same ``model_identifier`` — and still no match.

    Without this latch the switcher would take the slot row for the instance of the
    running recipe and reject the next start with "Start command missing".
    """
    host = await _host(session)
    recipe = await _recipe(session)
    slot = await _slot_runtime(session, host, model_identifier=recipe.model_identifier)

    assert recipe_switcher.recipe_matches_runtime(recipe, slot) is False

    # Sabotage: the same row without the flag WOULD match — so the check
    # really hangs on is_slot and not on a side condition.
    slot.is_slot = False
    assert recipe_switcher.recipe_matches_runtime(recipe, slot) is True


# ── 2. The slot row is never an occupation ───────────────────────────────────


@pytest.mark.asyncio
async def test_slot_row_is_never_an_occupancy(session):
    """A box must not keep itself occupied through its own slot row."""
    host = await _host(session)
    await _recipe(session)
    slot = await _slot_runtime(session, host)

    with patch.object(recipe_switcher, "probe_running", AsyncMock(return_value=True)):
        state = await recipe_switcher.load_fleet_state(session)
    assert state.occupied.get(host.id) is None
    assert [rt.slug for rt in state.runtimes] == []

    # Sabotage: without the flag exactly the same row shows up as an occupation.
    slot.is_slot = False
    session.add(slot)
    await session.commit()
    with patch.object(recipe_switcher, "probe_running", AsyncMock(return_value=True)):
        state = await recipe_switcher.load_fleet_state(session)
    assert [rt.slug for rt in state.occupied.get(host.id, [])] == [slot.slug]


# ── 3. The slot row is never a displacement victim ───────────────────────────


@pytest.mark.asyncio
async def test_slot_row_is_never_evicted(session):
    """``ensure_exclusive_host`` does not touch a slot row.

    Even if someone accidentally set ``exclusive_memory`` on it: there
    would be nothing to stop, and a failed stop would abort the start.
    """
    host = await _host(session)
    slot = await _slot_runtime(session, host, exclusive_memory=True)
    starter = await _recipe_runtime(session, "recipe-x-box-a", host)

    stop_calls: list[str] = []

    async def _fake_evict(slug, **_kw):
        stop_calls.append(slug)
        return {"ok": True}

    async def _fake_stop(runtime_dict, **_kw):
        # The slot row is ``openai_compatible`` — its stop path would be the
        # general ``stop_runtime``, not the Docker cleanup. Both paths
        # are recorded, otherwise the sabotage probe would be blind.
        stop_calls.append(runtime_dict.get("id") or runtime_dict.get("slug"))
        return {"ok": True}

    def _patches():
        return (
            patch.object(runtime_manager, "evict_spark_runtime_containers", _fake_evict),
            patch.object(runtime_manager, "stop_runtime", _fake_stop),
            patch.object(runtime_manager, "get_runtime_state",
                         AsyncMock(return_value={"state": "ready"})),
            patch.object(runtime_manager, "resolve_host_for_runtime",
                         AsyncMock(return_value=None), create=True),
        )

    p1, p2, p3, p4 = _patches()
    with p1, p2, p3, p4:
        result = await runtime_manager.ensure_exclusive_host(
            starter.model_dump(), session=session, host_id=host.id
        )
    assert result["ok"] is True
    assert slot.slug not in stop_calls

    # Sabotage: without the flag exactly this row would have been stopped.
    slot.is_slot = False
    session.add(slot)
    await session.commit()
    stop_calls.clear()
    p1, p2, p3, p4 = _patches()
    with p1, p2, p3, p4:
        await runtime_manager.ensure_exclusive_host(
            starter.model_dump(), session=session, host_id=host.id
        )
    assert slot.slug in stop_calls


# ── 4. The slot row is never revived ──────────────────────────────────


@pytest.mark.asyncio
async def test_slot_row_is_never_auto_recovered(session, isolate_redis_singleton):
    """Neither an autostart target nor an auto-recovery start."""
    from app.services.runtime_watcher import RuntimeWatcher

    host = await _host(
        session, autostart_enabled=True, autostart_recipe_slug="recipe-x"
    )
    recipe = await _recipe(session)
    slot = await _slot_runtime(session, host, model_identifier=recipe.model_identifier)
    watcher = RuntimeWatcher()

    assert await watcher._autostart_target(session, slot) == (None, None)

    started = AsyncMock(return_value={"ok": True})
    with patch.object(watcher, "_autostart_start", started):
        await watcher._maybe_auto_recover(session, isolate_redis_singleton, slot, fails=3)
    assert started.await_count == 0

    # Sabotage: an ordinary recipe row of the same box IS a target.
    normal = await _recipe_runtime(
        session, "recipe-x-box-a", host, model_identifier=recipe.model_identifier
    )
    host_row, matched = await watcher._autostart_target(session, normal)
    assert host_row is not None and matched is not None


# ── 5. Drift follows without an anchor ────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_slot_row_follows_drift_without_anchor(session):
    """``_served_answer_is_own`` always says yes for a slot row.

    The counter-case is the sharpest: an anchorless ``ssh_process`` row otherwise
    explicitly counts as NOT own (else the guard would attribute the
    neighbour's model on the same port to it).
    """
    from app.services.runtime_watcher import RuntimeWatcher

    host = await _host(session)
    slot = await _slot_runtime(
        session, host, runtime_type="ssh_process", process_name=None, container_name=None
    )
    watcher = RuntimeWatcher()

    assert await watcher._served_answer_is_own(session, slot) is True

    # Sabotage: without the flag the same row is not "own".
    slot.is_slot = False
    assert await watcher._served_answer_is_own(session, slot) is False


# ── 6. The switcher sets the marker and writes immediately ───────────────────


@pytest.mark.asyncio
async def test_recipe_start_marks_and_writes_slot_row(session):
    """Marker on the slot row + model/window immediately in the row."""
    from app.services import runtime_grace

    host = await _host(session)
    recipe = await _recipe(session, model_identifier="org/neu", context_len=262144)
    slot = await _slot_runtime(session, host, model_identifier="org/alt", max_context_len=8192)

    marks: list[tuple[str, str, str]] = []

    async def _mark(slug, phase, source):
        marks.append((slug, phase, source))

    with patch.object(recipe_switcher, "probe_running", AsyncMock(return_value=False)), \
         patch.object(runtime_manager, "start_runtime",
                      AsyncMock(return_value={"ok": True, "message": "gestartet"})), \
         patch.object(runtime_grace, "mark_switching", _mark):
        result = await recipe_switcher.start_recipe_on_host(session, host, recipe)

    assert result["ok"] is True
    assert marks and marks[0][0] == slot.slug
    assert marks[0][1] == runtime_grace.PHASE_LOADING
    assert marks[0][2] == runtime_grace.SOURCE_SWITCH

    await session.refresh(slot)
    assert slot.model_identifier == "org/neu"
    assert slot.max_context_len == 262144
    # The name carries the running model — otherwise the UI shows something wrong after the
    # first switch.
    assert "org/neu" in slot.display_name


@pytest.mark.asyncio
async def test_failed_recipe_start_clears_the_slot_marker(session):
    """Sabotage probe: no start = no "switching right now" for 20 minutes."""
    from app.services import runtime_grace

    host = await _host(session)
    recipe = await _recipe(session)
    slot = await _slot_runtime(session, host)

    cleared: list[str] = []

    async def _clear(slug):
        cleared.append(slug)

    with patch.object(recipe_switcher, "probe_running", AsyncMock(return_value=False)), \
         patch.object(runtime_manager, "start_runtime",
                      AsyncMock(return_value={"ok": False, "message": "kaputt"})), \
         patch.object(runtime_grace, "mark_switching", AsyncMock()), \
         patch.object(runtime_grace, "clear_switching", _clear):
        with pytest.raises(recipe_switcher.RecipeStartError):
            await recipe_switcher.start_recipe_on_host(session, host, recipe)

    assert cleared == [slot.slug]


# ── 7. The readiness gate ─────────────────────────────────────────────────


async def _task(session: AsyncSession) -> Task:
    from app.models.board import Board

    board = Board(name="board-a", slug="board-a")
    session.add(board)
    await session.commit()
    await session.refresh(board)
    task = Task(board_id=board.id, title="task-a")
    session.add(task)
    await session.commit()
    await session.refresh(task)
    return task


@pytest.mark.asyncio
async def test_readiness_gate_defers_while_the_marker_stands(session):
    from app.services import runtime_grace
    from app.services.dispatch_delivery import _check_runtime_readiness

    host = await _host(session)
    slot = await _slot_runtime(session, host)
    agent = await _agent(session, slot)
    task = await _task(session)

    await runtime_grace.mark_switching(
        slot.slug, runtime_grace.PHASE_LOADING, runtime_grace.SOURCE_SWITCH
    )
    allowed = await _check_runtime_readiness(
        task, agent, session, task.board_id, str(agent.id)
    )
    assert allowed is False

    # Marker gone, no probe known → free again (no waiting after a restart).
    await runtime_grace.clear_switching(slot.slug)
    allowed = await _check_runtime_readiness(
        task, agent, session, task.board_id, str(agent.id)
    )
    assert allowed is True


@pytest.mark.asyncio
async def test_readiness_gate_defers_when_the_last_probe_saw_nothing(
    session, isolate_redis_singleton
):
    from app.redis_client import RedisKeys
    from app.services.dispatch_delivery import _check_runtime_readiness

    host = await _host(session)
    slot = await _slot_runtime(session, host)
    agent = await _agent(session, slot)
    task = await _task(session)

    await isolate_redis_singleton.set(
        RedisKeys.runtime_live(slot.slug), json.dumps({"reachable": False})
    )
    assert await _check_runtime_readiness(
        task, agent, session, task.board_id, str(agent.id)
    ) is False

    await isolate_redis_singleton.set(
        RedisKeys.runtime_live(slot.slug), json.dumps({"reachable": True})
    )
    assert await _check_runtime_readiness(
        task, agent, session, task.board_id, str(agent.id)
    ) is True


@pytest.mark.asyncio
async def test_readiness_gate_leaves_every_other_binding_alone(session):
    """Sabotage: the same marker, but the agent does NOT hang on a slot row.

    Without this probe the gate could silently halt the whole fleet.
    """
    from app.services import runtime_grace
    from app.services.dispatch_delivery import _check_runtime_readiness

    host = await _host(session)
    normal = await _recipe_runtime(session, "recipe-x-box-a", host)
    agent = await _agent(session, normal)
    task = await _task(session)

    await runtime_grace.mark_switching(
        normal.slug, runtime_grace.PHASE_LOADING, runtime_grace.SOURCE_SWITCH
    )
    assert await _check_runtime_readiness(
        task, agent, session, task.board_id, str(agent.id)
    ) is True

    # And an agent without any runtime as well.
    free = await _agent(session, None, name="agent-b")
    assert await _check_runtime_readiness(
        task, free, session, task.board_id, str(agent.id)
    ) is True


# ── 8. ensure_slot_runtimes ──────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_ensure_slot_runtimes_creates_and_rebinds_idempotently(session):
    host = await _host(session)
    active = await _recipe_runtime(
        session, "recipe-x-box-a", host, model_identifier="org/recipe-x"
    )
    # A RETIRED recipe row — exactly the case that took agents with it into
    # retirement.
    retired = await _recipe_runtime(
        session, "recipe-y-box-a", host, enabled=False, model_identifier="org/recipe-y"
    )
    on_active = await _agent(session, active, name="agent-a", harness="omp")
    on_retired = await _agent(session, retired, name="agent-b", harness="omp")

    summary = await slot_runtimes.ensure_slot_runtimes(session)
    assert summary["created"] == ["box-a-slot"]
    assert sorted(summary["rebound"]) == ["agent-a", "agent-b"]

    slot = await slot_runtimes.find_slot_runtime(session, host.id)
    assert slot is not None
    assert slot.is_slot is True
    assert slot.runtime_type == "openai_compatible"
    assert slot.launch_command is None and slot.container_name is None
    assert slot.exclusive_memory is False and slot.autostart_supported is False
    assert slot.host_id == host.id  # stays set: the long omp timers
    assert slot.endpoint == active.endpoint

    for agent in (on_active, on_retired):
        await session.refresh(agent)
        assert agent.runtime_id == slot.id
        assert agent.pending_runtime_sync is True

    # Second run: nothing new, nothing re-hung.
    again = await slot_runtimes.ensure_slot_runtimes(session)
    assert again == {"created": [], "rebound": [], "skipped_no_endpoint": []}
    rows = (await session.exec(select(Runtime).where(Runtime.is_slot == True))).all()  # noqa: E712
    assert len(rows) == 1


@pytest.mark.asyncio
async def test_ensure_slot_runtimes_leaves_cloud_and_kimi_agents_alone(session):
    """Only cli-bridge agents on recipe rows of THIS box are re-hung."""
    host = await _host(session)
    active = await _recipe_runtime(session, "recipe-x-box-a", host)
    cloud_rt = Runtime(
        slug="anthropic-claude-cloud",
        display_name="cloud",
        runtime_type="anthropic_cloud",
        endpoint="https://example.invalid/v1",
        model_identifier="cloud-model",
    )
    kimi_rt = Runtime(
        slug="kimi-cloud",
        display_name="kimi",
        runtime_type="kimi",
        endpoint="https://example.invalid/coding/v1",
    )
    session.add(cloud_rt)
    session.add(kimi_rt)
    await session.commit()
    await session.refresh(cloud_rt)
    await session.refresh(kimi_rt)

    cloud_agent = await _agent(session, cloud_rt, name="agent-cloud", harness="claude")
    kimi_agent = await _agent(session, kimi_rt, name="agent-kimi", harness="kimi")
    host_agent = await _agent(
        session, active, name="agent-host", agent_runtime="host", harness="omp"
    )
    # A claude agent that (wrongly) hangs on the recipe row of the box
    # must still not migrate to an OpenAI row.
    wrong_harness = await _agent(
        session, active, name="agent-claude", harness="claude"
    )

    summary = await slot_runtimes.ensure_slot_runtimes(session)
    assert summary["rebound"] == []

    slot = await slot_runtimes.find_slot_runtime(session, host.id)
    for agent, expected in (
        (cloud_agent, cloud_rt.id),
        (kimi_agent, kimi_rt.id),
        (host_agent, active.id),
        (wrong_harness, active.id),
    ):
        await session.refresh(agent)
        assert agent.runtime_id == expected
        assert agent.runtime_id != slot.id


@pytest.mark.asyncio
async def test_box_without_command_driven_runtime_gets_no_slot(session):
    """Sabotage: a box on which no recipes switch gets nothing."""
    host = await _host(session, slug="box-b")
    summary = await slot_runtimes.ensure_slot_runtimes(session)
    assert summary["created"] == []
    assert await slot_runtimes.find_slot_runtime(session, host.id) is None

    # …but a box with an explicit head role does.
    host.role = "head"
    session.add(host)
    await session.commit()
    summary = await slot_runtimes.ensure_slot_runtimes(session)
    assert summary["created"] == ["box-b-slot"]


# ── 9. The straggler guard does not bypass the gate ──────────────────────────


@pytest.mark.asyncio
async def test_undispatched_watchdog_respects_the_gate(session):
    """``_check_undispatched_tasks`` is the SECOND way to the agent.

    Without the latch there, the task that dispatch just
    held back would be delivered 30 seconds later after all — into a model
    that is still loading.
    """
    from datetime import timedelta

    from app.services import runtime_grace
    from app.services.watchdog.task_monitor import TaskMonitorMixin
    from app.utils import utcnow

    host = await _host(session)
    slot = await _slot_runtime(session, host)
    agent = await _agent(session, slot)
    task = await _task(session)
    task.assigned_agent_id = agent.id
    task.updated_at = utcnow() - timedelta(minutes=5)
    session.add(task)
    await session.commit()

    await runtime_grace.mark_switching(
        slot.slug, runtime_grace.PHASE_LOADING, runtime_grace.SOURCE_SWITCH
    )

    monitor = TaskMonitorMixin()
    delivered = AsyncMock(return_value=True)
    with patch("app.services.cli_bridge_runner.dispatch_to_cli_bridge", delivered), \
         patch("app.services.dispatch._build_dispatch_message",
               AsyncMock(return_value="brief")):
        await monitor._check_undispatched_tasks(session)
    assert delivered.await_count == 0
    await session.refresh(task)
    assert task.dispatched_at is None

    # Sabotage: Marker weg → derselbe Lauf stellt zu.
    await runtime_grace.clear_switching(slot.slug)
    with patch("app.services.cli_bridge_runner.dispatch_to_cli_bridge", delivered), \
         patch("app.services.dispatch._build_dispatch_message",
               AsyncMock(return_value="brief")):
        await monitor._check_undispatched_tasks(session)
    assert delivered.await_count == 1


# ── 10. The list shows the flag, but no autostart button ─────────────────────


@pytest.mark.asyncio
async def test_runtime_list_exposes_is_slot_without_autostart(async_session, auth_client):
    """The frontend needs ``is_slot`` — and must never offer an autostart."""
    host = await _host(async_session)
    slot = await _slot_runtime(async_session, host, autostart_supported=True)

    async def _stub_state(*_a, **_kw):
        return {"state": "ready", "http_reachable": True, "container_status": None}

    with patch("app.services.runtime_manager.get_runtime_state", side_effect=_stub_state):
        resp = await auth_client.get("/api/v1/runtimes")
    assert resp.status_code == 200, resp.text
    rows = {r["slug"]: r for r in resp.json()["runtimes"]}
    assert rows[slot.slug]["is_slot"] is True
    assert rows[slot.slug]["autostart_supported"] is False


# ── 11. Migration (Quelltext-Ebene, wie 0191/0193) ───────────────────────────


def test_migration_0194_adds_one_column_and_takes_it_back():
    source = (MIGRATIONS / "0194_runtime_is_slot.py").read_text(encoding="utf-8")

    assert 'op.add_column(\n        "runtimes",' in source
    assert '"is_slot"' in source
    assert "sa.Boolean()" in source
    assert "nullable=False" in source
    assert 'server_default=sa.text("false")' in source
    assert 'op.drop_column("runtimes", "is_slot")' in source
    assert 'down_revision = "0193_p3_duo_autostart"' in source
    assert 'revision = "0194_runtime_is_slot"' in source
    # No data rows: which boxes exist is up to the instance.
    for verb in ("INSERT", "UPDATE", "op.execute", "op.bulk_insert"):
        assert verb not in source, verb


@pytest.mark.asyncio
async def test_model_defaults_is_slot_to_false(session):
    """Every existing row stays valid without adjustment."""
    rt = Runtime(
        slug="recipe-x-box-a",
        display_name="X",
        runtime_type="vllm_docker",
        endpoint="http://192.0.2.10:8000/v1",
    )
    session.add(rt)
    await session.commit()
    await session.refresh(rt)
    assert rt.is_slot is False
    assert rt.to_registry_dict()["is_slot"] is False


# ── 12. Fixes from the adversarial review (2026-09-05) ───────────────────────


@pytest.mark.asyncio
async def test_auto_recovery_riegel_haelt_auch_ohne_den_autostart_riegel(
    session, isolate_redis_singleton
):
    """H/N1: the latch in ``_maybe_auto_recover`` was untested.

    The earlier test was green because ``_autostart_target`` already rejected — the
    second latch could have been missing without anyone noticing. Here
    ``_autostart_target`` is deliberately bridged (it returns a valid target),
    so that ONLY the ``is_slot`` check in ``_maybe_auto_recover`` stands between
    the slot row and a real start attempt.

    The row deliberately carries ``vllm_docker`` here: with the contract-conform
    ``openai_compatible`` the engine kind would already reject, and the test
    would prove nothing again. Exactly this case — someone gave the slot row a
    Docker kind — is the situation the latch is there for. (Verified:
    if you replace ``if runtime.is_slot`` with ``if False``, this test turns red.)
    """
    from app.services.runtime_watcher import RuntimeWatcher

    host = await _host(session, autostart_enabled=True, autostart_recipe_slug="recipe-x")
    recipe = await _recipe(session)
    slot = await _slot_runtime(
        session, host, model_identifier=recipe.model_identifier,
        runtime_type="vllm_docker", container_name="mc-box-a",
    )
    watcher = RuntimeWatcher()

    started = AsyncMock(return_value={"ok": True})
    bypass = AsyncMock(return_value=(host, recipe))
    with patch.object(watcher, "_autostart_target", bypass), \
         patch.object(watcher, "_autostart_start", started), \
         patch.object(watcher, "_host_answers", AsyncMock(return_value=True)), \
         patch.object(watcher, "_active_exclusive_sibling", AsyncMock(return_value=None)), \
         patch.object(watcher, "_record_autostart_attempt", AsyncMock()), \
         patch("app.services.runtime_watcher.resolve_host_for_runtime",
               AsyncMock(return_value=SimpleNamespace(ssh_host="192.0.2.10"))), \
         patch("app.services.runtime_watcher.ssh_capable", lambda _h: True):
        await watcher._maybe_auto_recover(session, isolate_redis_singleton, slot, fails=3)
    assert started.await_count == 0

    # Sabotage: ONLY the flag drops out — nothing else changes.
    slot.is_slot = False
    with patch.object(watcher, "_autostart_target", bypass), \
         patch.object(watcher, "_autostart_start", started), \
         patch.object(watcher, "_host_answers", AsyncMock(return_value=True)), \
         patch.object(watcher, "_active_exclusive_sibling", AsyncMock(return_value=None)), \
         patch.object(watcher, "_record_autostart_attempt", AsyncMock()), \
         patch("app.services.runtime_watcher.resolve_host_for_runtime",
               AsyncMock(return_value=SimpleNamespace(ssh_host="192.0.2.10"))), \
         patch("app.services.runtime_watcher.ssh_capable", lambda _h: True):
        await watcher._maybe_auto_recover(session, isolate_redis_singleton, slot, fails=3)
    assert started.await_count == 1


@pytest.mark.asyncio
async def test_watcher_erneuert_den_slot_marker_solange_die_instanz_laedt(
    session, isolate_redis_singleton
):
    """M1: a 30-minute cold start must not trigger a false alarm.

    The grace marker lives 20 minutes. As long as the RECIPE row is in grace,
    the slot row gets its marker renewed — both die at the same time,
    instead of the slot row firing ``runtime.unreachable`` from minute 21.
    """
    from app.services import runtime_grace
    from app.services.runtime_watcher import RuntimeWatcher

    host = await _host(session)
    slot = await _slot_runtime(session, host)
    instance = await _recipe_runtime(session, "recipe-x-box-a", host)
    watcher = RuntimeWatcher()

    marker = {"phase": runtime_grace.PHASE_LOADING, "source": runtime_grace.SOURCE_SWITCH}
    await watcher._refresh_slot_grace(session, instance, marker)
    assert await runtime_grace.get_switching(slot.slug) is not None

    # Sabotage 1: a row without a box has no slot row it could drag along
    # — and still must not stumble.
    await runtime_grace.clear_switching(slot.slug)
    boxless = await _recipe_runtime(session, "recipe-y", None)
    await watcher._refresh_slot_grace(session, boxless, marker)
    assert await runtime_grace.get_switching(slot.slug) is None

    # Sabotage 2: the slot row does not mark itself endlessly.
    await watcher._refresh_slot_grace(session, slot, marker)
    assert await runtime_grace.get_switching(slot.slug) is None


@pytest.mark.asyncio
async def test_probe_runde_zieht_den_slot_marker_wirklich_mit(
    session, isolate_redis_singleton
):
    """M1, wiring: the method alone is useless if nobody calls it.

    A real probe round runs here: the recipe row does not answer and
    is in grace (= loading). Afterwards the slot row must have the same marker.
    """
    from app.services import runtime_grace
    from app.services.runtime_watcher import RuntimeWatcher

    host = await _host(session)
    slot = await _slot_runtime(session, host)
    instance = await _recipe_runtime(session, "recipe-x-box-a", host)
    watcher = RuntimeWatcher()

    await runtime_grace.mark_switching(
        instance.slug, runtime_grace.PHASE_LOADING, runtime_grace.SOURCE_SWITCH
    )
    assert await runtime_grace.get_switching(slot.slug) is None

    silent = SimpleNamespace(model_id=None, context_len=None)
    with patch("app.services.runtime_watcher.probe_runtime_model_info",
               AsyncMock(return_value=silent)), \
         patch.object(watcher, "_check_crash_loop", AsyncMock(return_value=False)):
        await watcher._probe_one(session, instance)

    assert await runtime_grace.get_switching(slot.slug) is not None


@pytest.mark.asyncio
async def test_warnung_feuert_nach_45_minuten_auch_ohne_marker(
    session, isolate_redis_singleton
):
    """H1: the warning hung on the grace marker — it dies after 20 minutes.

    The age now comes from a separate counter that is set at the FIRST deferral
    and lives long enough. Here it is backdated to "50 minutes ago"
    while no marker is left at all (just a dead box) —
    exactly the situation in which the warning never came before.
    """
    from app.redis_client import RedisKeys
    from app.services import dispatch_delivery as dd

    host = await _host(session)
    slot = await _slot_runtime(session, host)
    agent = await _agent(session, slot)
    task = await _task(session)

    await isolate_redis_singleton.set(
        RedisKeys.runtime_live(slot.slug), json.dumps({"reachable": False})
    )
    old = datetime.now(timezone.utc) - timedelta(minutes=50)
    await isolate_redis_singleton.set(
        dd._DEFER_KEY.format(task_id=str(task.id)),
        json.dumps({"first": old.isoformat(), "last_event": None}),
    )

    events: list[tuple[str, str]] = []

    async def _emit(_s, event_type, _title, **kw):
        events.append((event_type, kw.get("severity", "info")))

    with patch.object(dd, "emit_event", _emit):
        allowed = await dd._check_runtime_readiness(
            task, agent, session, task.board_id, str(agent.id)
        )
    assert allowed is False
    assert events == [("dispatch.deferred_runtime_loading", "warning")]

    # Sabotage: freshly deferred → only "info", no warning.
    await isolate_redis_singleton.delete(dd._DEFER_KEY.format(task_id=str(task.id)))
    events.clear()
    with patch.object(dd, "emit_event", _emit):
        await dd._check_runtime_readiness(
            task, agent, session, task.board_id, str(agent.id)
        )
    assert events == [("dispatch.deferred_runtime_loading", "info")]


@pytest.mark.asyncio
async def test_wartende_aufgabe_erzeugt_hoechstens_alle_5_minuten_ein_ereignis(
    session, isolate_redis_singleton
):
    """M2: the straggler guard asks every 30 s — that must not mean 60 events
    per switch."""
    from app.redis_client import RedisKeys
    from app.services import dispatch_delivery as dd

    host = await _host(session)
    slot = await _slot_runtime(session, host)
    agent = await _agent(session, slot)
    task = await _task(session)
    await isolate_redis_singleton.set(
        RedisKeys.runtime_live(slot.slug), json.dumps({"reachable": False})
    )

    events: list[str] = []

    async def _emit(_s, event_type, _title, **_kw):
        events.append(event_type)

    with patch.object(dd, "emit_event", _emit):
        for _ in range(10):  # 10 Runden à 30 s = 5 Minuten
            await dd._check_runtime_readiness(
                task, agent, session, task.board_id, str(agent.id)
            )
    assert len(events) == 1, events

    # After the window expires exactly ONE further event comes.
    raw = await isolate_redis_singleton.get(dd._DEFER_KEY.format(task_id=str(task.id)))
    doc = json.loads(raw)
    doc["last_event"] = (
        datetime.now(timezone.utc) - timedelta(seconds=dd.DEFER_EVENT_INTERVAL_SECONDS + 5)
    ).isoformat()
    await isolate_redis_singleton.set(
        dd._DEFER_KEY.format(task_id=str(task.id)), json.dumps(doc)
    )
    with patch.object(dd, "emit_event", _emit):
        await dd._check_runtime_readiness(
            task, agent, session, task.board_id, str(agent.id)
        )
    assert len(events) == 2


@pytest.mark.asyncio
async def test_wartezaehler_wird_geloescht_sobald_die_box_wieder_antwortet(
    session, isolate_redis_singleton
):
    """Otherwise the NEXT switch would count from the old starting point and warn immediately."""
    from app.redis_client import RedisKeys
    from app.services import dispatch_delivery as dd

    host = await _host(session)
    slot = await _slot_runtime(session, host)
    agent = await _agent(session, slot)
    task = await _task(session)
    key = dd._DEFER_KEY.format(task_id=str(task.id))

    await isolate_redis_singleton.set(
        RedisKeys.runtime_live(slot.slug), json.dumps({"reachable": False})
    )
    with patch.object(dd, "emit_event", AsyncMock()):
        await dd._check_runtime_readiness(
            task, agent, session, task.board_id, str(agent.id)
        )
    assert await isolate_redis_singleton.get(key) is not None

    await isolate_redis_singleton.set(
        RedisKeys.runtime_live(slot.slug), json.dumps({"reachable": True})
    )
    assert await dd._check_runtime_readiness(
        task, agent, session, task.board_id, str(agent.id)
    ) is True
    assert await isolate_redis_singleton.get(key) is None


@pytest.mark.asyncio
async def test_schalter_haelt_den_rueckbau_ueber_den_neustart(session):
    """H2: without a switch the next backend start would create everything again."""
    from app.config import settings

    host = await _host(session)
    await _recipe_runtime(session, "recipe-x-box-a", host)

    original = settings.slot_runtimes_enabled
    try:
        settings.slot_runtimes_enabled = False
        summary = await slot_runtimes.ensure_slot_runtimes(session)
        assert summary["created"] == [] and summary.get("disabled") is True
        assert await slot_runtimes.find_slot_runtime(session, host.id) is None

        # Sabotage: Schalter an → dieselbe Lage legt sehr wohl eine Zeile an.
        settings.slot_runtimes_enabled = True
        summary = await slot_runtimes.ensure_slot_runtimes(session)
        assert summary["created"] == ["box-a-slot"]
    finally:
        settings.slot_runtimes_enabled = original


@pytest.mark.asyncio
async def test_endpunkt_der_slot_zeile_ist_deterministisch(session):
    """M4: without a fixed order the DB decided which endpoint a box gets."""
    host = await _host(session)
    # Deliberately created in "wrong" order.
    await _recipe_runtime(
        session, "recipe-z-box-a", host, endpoint="http://192.0.2.10:9000/v1", ui_order=5
    )
    await _recipe_runtime(
        session, "recipe-a-box-a", host, endpoint="http://192.0.2.10:8000/v1", ui_order=1
    )

    summary = await slot_runtimes.ensure_slot_runtimes(session)
    assert summary["created"] == ["box-a-slot"]
    slot = await slot_runtimes.find_slot_runtime(session, host.id)
    assert slot.endpoint == "http://192.0.2.10:8000/v1"  # ui_order 1 wins, never chance


@pytest.mark.asyncio
async def test_ohne_instanz_gewinnt_die_tailscale_adresse(session):
    """M4: a LAN address can lead nowhere from inside the container.

    A Tailscale route on the host hijacks exactly this LAN address — the
    guard itself warns about it later and suggests the Tailscale address.
    """
    host = await _host(
        session, slug="box-b", role="head", ssh_host="192.0.2.20",
        tailscale_host="box-b.vpn.invalid",
    )
    summary = await slot_runtimes.ensure_slot_runtimes(session)
    assert summary["created"] == ["box-b-slot"]
    slot = await slot_runtimes.find_slot_runtime(session, host.id)
    assert slot.endpoint == "http://box-b.vpn.invalid:8000/v1"


# ── 13. The way back (script slot_rollback.py) ───────────────────────────────


@pytest.mark.asyncio
async def test_rollback_haengt_zurueck_und_loescht_die_zeile(session):
    from scripts import slot_rollback

    host = await _host(session)
    target = await _recipe_runtime(session, "recipe-x-box-a", host)
    slot = await _slot_runtime(session, host)
    agent = await _agent(session, slot)

    with patch.object(slot_rollback, "AsyncSession", _session_factory(session)):
        moved = await slot_rollback.rollback(dry_run=False, keep_rows=False)
    assert moved == 1
    await session.refresh(agent)
    assert agent.runtime_id == target.id
    assert agent.pending_runtime_sync is True
    assert (await session.exec(select(Runtime).where(Runtime.is_slot == True))).all() == []  # noqa: E712


@pytest.mark.asyncio
async def test_rollback_bricht_ab_und_schreibt_nichts_wenn_ein_ziel_fehlt(session):
    """H3: previously agent after agent was committed and the row deleted anyway
    — a foreign-key violation in a half-finished rollback."""
    from scripts import slot_rollback

    host = await _host(session)
    target = await _recipe_runtime(session, "recipe-x-box-a", host)
    slot_a = await _slot_runtime(session, host)
    ok_agent = await _agent(session, slot_a, name="agent-a")

    # Second box WITHOUT a recipe row: there is no target for its agent.
    host_b = await _host(session, slug="box-b", role="head")
    slot_b = await _slot_runtime(session, host_b)
    slot_b.slug = "box-b-slot"
    session.add(slot_b)
    await session.commit()
    lost_agent = await _agent(session, slot_b, name="agent-b")

    with patch.object(slot_rollback, "AsyncSession", _session_factory(session)):
        result = await slot_rollback.rollback(dry_run=False, keep_rows=False)
    assert result < 0

    # NOTHING was written — not even for the agent that had a target.
    await session.refresh(ok_agent)
    await session.refresh(lost_agent)
    assert ok_agent.runtime_id == slot_a.id
    assert ok_agent.runtime_id != target.id
    assert lost_agent.runtime_id == slot_b.id
    rows = (await session.exec(select(Runtime).where(Runtime.is_slot == True))).all()  # noqa: E712
    assert len(rows) == 2


@pytest.mark.asyncio
async def test_rollback_probelauf_schreibt_nichts(session):
    from scripts import slot_rollback

    host = await _host(session)
    await _recipe_runtime(session, "recipe-x-box-a", host)
    slot = await _slot_runtime(session, host)
    agent = await _agent(session, slot)

    with patch.object(slot_rollback, "AsyncSession", _session_factory(session)):
        moved = await slot_rollback.rollback(dry_run=True, keep_rows=False)
    assert moved == 1
    await session.refresh(agent)
    assert agent.runtime_id == slot.id  # unchanged
    rows = (await session.exec(select(Runtime).where(Runtime.is_slot == True))).all()  # noqa: E712
    assert len(rows) == 1


def _session_factory(existing):
    """The script opens its own session — in the test it is the same one.

    ``AsyncSession(engine, ...)`` is re-created as a context manager so that the
    script can run unchanged and the test afterwards sees the same state.
    """
    class _Factory:
        def __init__(self, *_a, **_kw):
            pass

        async def __aenter__(self):
            return existing

        async def __aexit__(self, *_exc):
            return False

    return _Factory


def test_slot_display_name_carries_no_words():
    """The stored name is shown on German and English screens alike (language
    audit 2026-12-04, finding 43: "(aktuell: kein Modell)" on the English UI)."""
    from app.services.slot_runtimes import slot_display_name

    host = Host(slug="box-a", display_name="BOX-A", kind="ssh")
    assert slot_display_name(host, "http://192.0.2.10:8000/v1", "org/m") == "BOX-A :8000 · org/m"
    assert slot_display_name(host, "http://192.0.2.10:8000/v1", None) == "BOX-A :8000 · —"
