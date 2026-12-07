"""Recipe switcher P0+P1 (contract 02.09.2026) — list, start, required field.

What is covered here:
  * ``GET /api/v1/hosts/{id}/recipes``: solo/duo/none, the grey sentences, the
    order (running → startable → grey), occupancy via ``runtime_hosts``,
    port collision on the same box, box without SSH.
  * ``POST …/recipes/{slug}/start``: creates the instance and starts via the
    existing ``start_runtime`` (mocked), 409 for two boxes, 422 without a
    start command, 409 without SSH, admin-only.
  * Start-command requirement in ``POST/PATCH /runtimes/db`` (422 with a sentence).
  * Backward compatibility: catalog without ``topology`` = solo, cloud runtimes
    without a box are not touched.
  * Conversion of old sparkrun catalog rows (start command stays, engine becomes
    an ordinary Docker start).
  * Migration 0191 (source-text level, like 0178): both columns, nullable,
    downgrade removes them, no data rows.

Test data are called box-a / box-b / recipe-x. No network: the health probe
(``recipe_switcher.probe_running``) and ``start_runtime`` are replaced.
"""

from __future__ import annotations

import uuid
from pathlib import Path
from unittest.mock import AsyncMock, patch

import pytest
from sqlmodel import select
from sqlmodel.ext.asyncio.session import AsyncSession

from app.models.host import Host
from app.models.local_recipe import ENGINES, LocalRecipe
from app.models.runtime import Runtime
from app.models.runtime_host import RuntimeHost
from app.services import local_registry, recipe_switcher
from tests.conftest import test_engine

MIGRATIONS = Path(__file__).resolve().parents[1] / "alembic" / "versions"

# A start command with the mandatory label — a recipe needs nothing more.
TEMPLATE = "docker run -d --name {container_name} --label mc.runtime.slug={slug} -p {port}:8000 img"


# ── Aufbau ───────────────────────────────────────────────────────────────────


async def _host(session: AsyncSession, slug: str, *, kind: str = "ssh", ssh_host: str | None = "192.0.2.10", **kw) -> Host:
    host = Host(slug=slug, display_name=slug.upper(), kind=kind, ssh_host=ssh_host, **kw)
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
    )
    fields.update(kw)
    recipe = LocalRecipe(slug=slug, **fields)
    session.add(recipe)
    await session.commit()
    await session.refresh(recipe)
    return recipe


async def _runtime(session: AsyncSession, slug: str, host: Host | None, **kw) -> Runtime:
    fields = dict(
        display_name=slug,
        runtime_type="vllm_docker",
        endpoint="http://192.0.2.10:8000/v1",
        launch_command="docker run --label mc.runtime.slug=x img",
        exclusive_memory=True,
    )
    fields.update(kw)
    rt = Runtime(slug=slug, host_id=host.id if host else None, **fields)
    session.add(rt)
    await session.commit()
    await session.refresh(rt)
    return rt


def _probe(running_slugs: set[str]):
    """Health-probe replacement: only the named runtime slugs count as healthy."""

    async def _fake(runtime: Runtime, **kw) -> bool:
        return runtime.slug in running_slugs

    return patch("app.services.recipe_switcher.probe_running", _fake)


async def _viewer_headers() -> dict[str, str]:
    from app.auth import create_access_token
    from app.models.user import User

    uid = uuid.uuid4()
    async with AsyncSession(test_engine, expire_on_commit=False) as s:
        s.add(User(id=uid, email=f"viewer-{uid.hex[:8]}@mc.local", name="Viewer", role="viewer", is_active=True))
        await s.commit()
    return {"Authorization": f"Bearer {create_access_token(str(uid), 'viewer')}"}


def _by_slug(body: list[dict]) -> dict[str, dict]:
    return {e["slug"]: e for e in body}


# ── Reine Helfer ─────────────────────────────────────────────────────────────


def test_recipe_nodes_treats_missing_or_broken_topology_as_solo():
    assert recipe_switcher.recipe_nodes(None) == 1
    assert recipe_switcher.recipe_nodes({}) == 1
    assert recipe_switcher.recipe_nodes({"nodes": "zwei"}) == 1
    assert recipe_switcher.recipe_nodes({"nodes": 0}) == 1
    assert recipe_switcher.recipe_nodes({"nodes": 2}) == 2


def test_endpoint_port_reads_the_port_or_none():
    assert recipe_switcher.endpoint_port("http://192.0.2.10:8080/v1") == 8080
    assert recipe_switcher.endpoint_port("http://192.0.2.10/v1") is None
    assert recipe_switcher.endpoint_port(None) is None


# ── GET /hosts/{id}/recipes ──────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_solo_recipe_without_instance_is_startable(auth_client, session):
    box_a = await _host(session, "box-a")
    await _recipe(session, "recipe-x")  # topology bleibt NULL → solo, wie heute

    with _probe(set()):
        resp = await auth_client.get(f"/api/v1/hosts/{box_a.id}/recipes")

    assert resp.status_code == 200
    entry = _by_slug(resp.json())["recipe-x"]
    assert entry["topology"] == {"nodes": 1}
    assert entry["fit"] == "solo"
    assert entry["startable"] is True
    assert entry["reason"] is None
    assert entry["running"] is False
    assert entry["instance_runtime_id"] is None
    assert entry["busy_hosts"] == []
    assert entry["port"] == 8000
    assert entry["engine"] == "vllm_docker"


@pytest.mark.asyncio
async def test_host_lookup_accepts_slug_and_unknown_is_404(auth_client, session):
    await _host(session, "box-a")
    with _probe(set()):
        assert (await auth_client.get("/api/v1/hosts/box-a/recipes")).status_code == 200
        assert (await auth_client.get("/api/v1/hosts/box-zz/recipes")).status_code == 404


@pytest.mark.asyncio
async def test_duo_needs_a_free_second_box(auth_client, session):
    box_a = await _host(session, "box-a")
    box_b = await _host(session, "box-b", ssh_host="192.0.2.11")
    # P3: a duo recipe is only startable if the catalog says where the
    # addresses belong — otherwise the entry is grey (env_ready=False).
    await _recipe(session, "recipe-duo", topology={"nodes": 2},
                  env_file="~/rezept/.env", env_map={"WORKER_IP": "{worker_ip}"})

    with _probe(set()):
        entry = _by_slug((await auth_client.get(f"/api/v1/hosts/{box_a.id}/recipes")).json())["recipe-duo"]
    assert entry["fit"] == "duo"
    assert entry["startable"] is True
    assert entry["candidate_workers"] == [{"host_id": str(box_b.id), "slug": "box-b", "role": None}]

    # A running solo on box-b is displaced by the duo start (solo<->duo,
    # critique 19.10.) — box-b stays a candidate.
    await _runtime(session, "other-on-b", box_b, endpoint="http://192.0.2.11:8000/v1")
    with _probe({"other-on-b"}):
        entry = _by_slug((await auth_client.get(f"/api/v1/hosts/{box_a.id}/recipes")).json())["recipe-duo"]
    assert entry["fit"] == "duo"
    assert [c["slug"] for c in entry["candidate_workers"]] == ["box-b"]

    # box-b works as a worker of a running cluster with a DIFFERENT head
    # → no free second box.
    from app.services import runtime_membership

    box_c = await _host(session, "box-c", ssh_host="192.0.2.12")
    other = await _runtime(
        session, "duo-on-c", box_c, endpoint="http://192.0.2.12:8000/v1", topology={"nodes": 2}
    )
    await runtime_membership.set_members(
        session, other, runtime_membership.duo(box_c.id, box_b.id)
    )
    with _probe({"duo-on-c"}):
        entry = _by_slug((await auth_client.get(f"/api/v1/hosts/{box_a.id}/recipes")).json())["recipe-duo"]
    assert entry["fit"] == "none"
    assert entry["startable"] is False
    assert entry["reason"] == "needs 2 boxes — no free second box"
    assert entry["candidate_workers"] == []


@pytest.mark.asyncio
async def test_missing_command_is_reported_as_a_sentence(auth_client, session):
    box_a = await _host(session, "box-a")
    # ssh_process has no engine default → no start command without a template.
    await _recipe(session, "recipe-nocmd", engine="ssh_process", launch_template=None)
    # An existing instance without a command stays readable but is not startable.
    with_instance = await _recipe(session, "recipe-inst")
    await _runtime(session, "inst-a", box_a, launch_command=None,
                   topology={"nodes": 1, "recipe_slug": with_instance.slug})

    with _probe(set()):
        body = _by_slug((await auth_client.get(f"/api/v1/hosts/{box_a.id}/recipes")).json())

    assert body["recipe-nocmd"]["startable"] is False
    assert body["recipe-nocmd"]["reason"] == "Start command missing"
    assert body["recipe-inst"]["startable"] is False
    assert body["recipe-inst"]["reason"] == "Start command missing"
    assert body["recipe-inst"]["instance_runtime_id"] is not None


@pytest.mark.asyncio
async def test_running_instance_is_first_then_startable_then_grey(auth_client, session):
    box_a = await _host(session, "box-a")
    await _recipe(session, "recipe-a-grey", engine="ssh_process", launch_template=None)
    # min_vram_gb: an exclusive recipe displaces the running exclusive
    # instance on the same port — the normal switch, no collision.
    await _recipe(session, "recipe-b-start", min_vram_gb=90.0)
    running = await _recipe(session, "recipe-z-run")
    inst = await _runtime(session, "run-a", box_a, topology={"nodes": 1, "recipe_slug": running.slug})

    with _probe({"run-a"}):
        body = (await auth_client.get(f"/api/v1/hosts/{box_a.id}/recipes")).json()

    assert [e["slug"] for e in body] == ["recipe-z-run", "recipe-b-start", "recipe-a-grey"]
    top = body[0]
    assert top["running"] is True
    assert top["instance_runtime_id"] == str(inst.id)
    assert top["busy_hosts"] == ["box-a"]


@pytest.mark.asyncio
async def test_instance_is_recognised_by_recipe_ref_in_launch_command(auth_client, session):
    """Existing runtimes with ``uvx sparkrun run <ref>`` stay unchanged
    and are still recognised as an instance (contract, rule 6)."""
    box_a = await _host(session, "box-a")
    await _recipe(session, "recipe-x", recipe_ref="@reg/recipe-x", launch_template=None)
    legacy = await _runtime(
        session, "legacy-a", box_a,
        launch_command="uvx sparkrun run @reg/recipe-x --solo --label mc.runtime.slug=legacy-a",
    )
    with _probe({"legacy-a"}):
        entry = _by_slug((await auth_client.get(f"/api/v1/hosts/{box_a.id}/recipes")).json())["recipe-x"]
    assert entry["instance_runtime_id"] == str(legacy.id)
    assert entry["running"] is True
    assert entry["startable"] is False  # running → not startable twice
    assert entry["reason"] == "already running on this box"


@pytest.mark.asyncio
async def test_busy_hosts_include_members_from_runtime_hosts(auth_client, session):
    box_a = await _host(session, "box-a")
    box_b = await _host(session, "box-b", ssh_host="192.0.2.11")
    box_c = await _host(session, "box-c", ssh_host="192.0.2.12")
    duo = await _recipe(session, "recipe-duo", topology={"nodes": 2})
    head = await _runtime(session, "duo-head", box_a, topology={"nodes": 2, "recipe_slug": duo.slug})
    session.add(RuntimeHost(runtime_id=head.id, host_id=box_b.id, role="worker", node_rank=1))
    await session.commit()

    with _probe({"duo-head"}):
        body = (await auth_client.get(f"/api/v1/hosts/{box_a.id}/recipes")).json()
    entry = _by_slug(body)["recipe-duo"]

    assert entry["busy_hosts"] == ["box-a", "box-b"]
    # box-b is a member of a running exclusive cluster → no longer a candidate.
    # box-b is only occupied by its OWN cluster (head box-a) — a start from
    # box-a displaces it anyway, so box-b stays selectable (04.09.2026).
    assert [w["slug"] for w in entry["candidate_workers"]] == ["box-b", "box-c"]


@pytest.mark.asyncio
async def test_port_collision_on_the_same_box(auth_client, session):
    box_a = await _host(session, "box-a")
    # A small service (not exclusive) occupies 8080 — a start does not clear it away.
    await _runtime(session, "embed-a", box_a, display_name="Embeddings",
                   endpoint="http://192.0.2.10:8080/v1", exclusive_memory=False)
    await _recipe(session, "recipe-port", port=8080)
    # Exclusive against exclusive on the same port is the normal switch, not a collision.
    await _runtime(session, "big-a", box_a, display_name="Big", endpoint="http://192.0.2.10:8000/v1")
    await _recipe(session, "recipe-x", port=8000, min_vram_gb=90.0)

    with _probe({"embed-a", "big-a"}):
        body = _by_slug((await auth_client.get(f"/api/v1/hosts/{box_a.id}/recipes")).json())

    assert body["recipe-port"]["startable"] is False
    assert body["recipe-port"]["reason"] == "Port 8080 on this box is taken by Embeddings"
    assert body["recipe-x"]["startable"] is True
    assert body["recipe-x"]["reason"] is None


@pytest.mark.asyncio
async def test_host_without_ssh_reports_it_honestly(auth_client, session):
    agent_box = await _host(session, "box-a", kind="agent", ssh_host=None)
    await _recipe(session, "recipe-x")
    with _probe(set()):
        entry = _by_slug((await auth_client.get(f"/api/v1/hosts/{agent_box.id}/recipes")).json())["recipe-x"]
    assert entry["startable"] is False
    assert entry["reason"] == "Box has no SSH access — MC cannot start anything here"


@pytest.mark.asyncio
async def test_cloud_runtimes_without_host_are_left_alone(auth_client, session):
    """A runtime without a box (cloud) is never an instance and is not probed."""
    box_a = await _host(session, "box-a")
    recipe = await _recipe(session, "recipe-x")
    await _runtime(session, "cloud", None, runtime_type="cloud", model_identifier=recipe.model_identifier,
                   endpoint="https://api.example/v1")

    probe = AsyncMock(return_value=True)
    with patch("app.services.recipe_switcher.probe_running", probe):
        entry = _by_slug((await auth_client.get(f"/api/v1/hosts/{box_a.id}/recipes")).json())["recipe-x"]

    assert entry["instance_runtime_id"] is None
    assert entry["running"] is False
    probe.assert_not_awaited()


@pytest.mark.asyncio
async def test_hidden_recipes_are_not_listed(auth_client, session):
    box_a = await _host(session, "box-a")
    await _recipe(session, "recipe-hidden", enabled=False)
    with _probe(set()):
        assert _by_slug((await auth_client.get(f"/api/v1/hosts/{box_a.id}/recipes")).json()) == {}


# ── Handle requirement for host engines (incident 03.09.2026) ──────────────────
#
# MC starts a host engine over SSH and afterwards only finds it by a name.
# If that is missing, the start is a one-way street — and the displacement that
# would precede it would have killed the running model for nothing. Hence grey in the
# list and 422 on start, before anything is touched.

HOST_ENGINE_TEMPLATE = "cd ~/engines/{slug} && PORT={port} ./start.sh"


@pytest.mark.asyncio
async def test_host_engine_recipe_without_a_handle_is_grey(auth_client, session):
    box_a = await _host(session, "box-a")
    await _recipe(session, "recipe-host", engine="ssh_process",
                  launch_template=HOST_ENGINE_TEMPLATE, process_name=None)
    with _probe(set()):
        entry = _by_slug((await auth_client.get(f"/api/v1/hosts/{box_a.id}/recipes")).json())["recipe-host"]
    assert entry["startable"] is False
    assert entry["reason"] == recipe_switcher.REASON_NO_HANDLE


@pytest.mark.asyncio
async def test_host_engine_recipe_with_a_handle_is_startable(auth_client, session):
    box_a = await _host(session, "box-a")
    await _recipe(session, "recipe-host", engine="ssh_process",
                  launch_template=HOST_ENGINE_TEMPLATE, process_name="engine-server")
    with _probe(set()):
        entry = _by_slug((await auth_client.get(f"/api/v1/hosts/{box_a.id}/recipes")).json())["recipe-host"]
    assert entry["startable"] is True
    assert entry["reason"] is None


@pytest.mark.asyncio
async def test_docker_recipes_stay_startable_without_a_handle(auth_client, session):
    """Docker engines assign their container name in the template or are
    found via the label — for them the requirement would be a lie."""
    box_a = await _host(session, "box-a")
    await _recipe(session, "recipe-x", process_name=None)
    with _probe(set()):
        entry = _by_slug((await auth_client.get(f"/api/v1/hosts/{box_a.id}/recipes")).json())["recipe-x"]
    assert entry["startable"] is True
    assert entry["reason"] is None


@pytest.mark.asyncio
async def test_start_of_a_handleless_host_engine_is_422_and_creates_nothing(auth_client, session):
    box_a = await _host(session, "box-a")
    await _recipe(session, "recipe-host", engine="ssh_process",
                  launch_template=HOST_ENGINE_TEMPLATE, process_name=None)
    start = AsyncMock()
    with patch("app.services.runtime_manager.start_runtime", start):
        resp = await auth_client.post(f"/api/v1/hosts/{box_a.id}/recipes/recipe-host/start")
    assert resp.status_code == 422
    assert resp.json()["detail"] == recipe_switcher.REASON_NO_HANDLE
    start.assert_not_awaited()
    # No half-finished instance left behind.
    assert (await session.exec(select(Runtime))).all() == []


# ── "running" needs the handle, not just the port (live finding 03.09.2026) ──


async def _host_engine_pair(session, *, process_name: str | None):
    """Ein ssh_process-Rezept plus seine Instanz auf box-a."""
    box_a = await _host(session, "box-a")
    recipe = await _recipe(session, "recipe-host", engine="ssh_process",
                           launch_template=HOST_ENGINE_TEMPLATE, process_name=process_name)
    await _runtime(session, "recipe-host-box-a", box_a, runtime_type="ssh_process",
                   model_identifier=recipe.model_identifier, process_name=process_name,
                   launch_command="cd ~/engines/x && PORT=8000 ./start.sh")
    return box_a


@pytest.mark.asyncio
async def test_instance_without_a_handle_is_not_running_even_if_the_port_answers(auth_client, session):
    """THE LIVE FINDING: a never-started instance counted as "already running"
    because a FOREIGN engine answered on the same port."""
    box_a = await _host_engine_pair(session, process_name=None)
    port_answers = AsyncMock(return_value=True)
    with patch("app.services.runtime_manager._probe_http", port_answers):
        entry = _by_slug((await auth_client.get(f"/api/v1/hosts/{box_a.id}/recipes")).json())["recipe-host"]
    assert entry["running"] is False
    assert entry["reason"] == recipe_switcher.REASON_NO_HANDLE
    # The port is not even asked for a runtime without a handle.
    port_answers.assert_not_awaited()


@pytest.mark.asyncio
async def test_instance_with_a_handle_that_is_not_alive_is_not_running(auth_client, session):
    """Port answers, handle is not running → somebody else is answering."""
    box_a = await _host_engine_pair(session, process_name="engine-server")
    with patch("app.services.runtime_manager._probe_http", AsyncMock(return_value=True)), \
            patch("app.services.runtime_manager.anchor_running", AsyncMock(return_value=False)):
        entry = _by_slug((await auth_client.get(f"/api/v1/hosts/{box_a.id}/recipes")).json())["recipe-host"]
    assert entry["running"] is False
    assert entry["startable"] is True


@pytest.mark.asyncio
async def test_instance_counts_as_running_only_with_handle_and_port(auth_client, session):
    box_a = await _host_engine_pair(session, process_name="engine-server")
    with patch("app.services.runtime_manager._probe_http", AsyncMock(return_value=True)), \
            patch("app.services.runtime_manager.anchor_running", AsyncMock(return_value=True)):
        entry = _by_slug((await auth_client.get(f"/api/v1/hosts/{box_a.id}/recipes")).json())["recipe-host"]
    assert entry["running"] is True
    assert entry["reason"] == recipe_switcher.REASON_RUNNING


@pytest.mark.asyncio
async def test_an_unreachable_box_is_no_proof_of_running(auth_client, session):
    """SSH broken means "we do not know" — and an unproven "running"
    is exactly the claim that blocked the switcher."""
    box_a = await _host_engine_pair(session, process_name="engine-server")
    with patch("app.services.runtime_manager._probe_http", AsyncMock(return_value=True)), \
            patch("app.services.runtime_manager.anchor_running",
                  AsyncMock(side_effect=OSError("connection refused"))):
        entry = _by_slug((await auth_client.get(f"/api/v1/hosts/{box_a.id}/recipes")).json())["recipe-host"]
    assert entry["running"] is False


@pytest.mark.asyncio
async def test_instances_without_an_anchor_keep_the_plain_port_probe(auth_client, session):
    """Without a container name there is nothing better to ask — cloud and
    local Docker runtimes keep the plain HTTP probe."""
    box_a = await _host(session, "box-a")
    recipe = await _recipe(session, "recipe-x")
    await _runtime(session, "recipe-x-box-a", box_a, model_identifier=recipe.model_identifier)
    anchor = AsyncMock(return_value=False)
    with patch("app.services.runtime_manager._probe_http", AsyncMock(return_value=True)), \
            patch("app.services.runtime_manager.anchor_running", anchor):
        entry = _by_slug((await auth_client.get(f"/api/v1/hosts/{box_a.id}/recipes")).json())["recipe-x"]
    assert entry["running"] is True
    anchor.assert_not_awaited()


@pytest.mark.asyncio
async def test_docker_instance_with_a_dead_container_is_not_running(auth_client, session):
    """THE SECOND LIVE FINDING: after the displacement the container of this
    recipe had ended, but the successor answered on the same port — the
    list kept showing the displaced recipe as "already running"."""
    box_a = await _host(session, "box-a")
    recipe = await _recipe(session, "recipe-x")
    await _runtime(session, "recipe-x-box-a", box_a, model_identifier=recipe.model_identifier,
                   container_name="recipe-x-head")
    with patch("app.services.runtime_manager._probe_http", AsyncMock(return_value=True)), \
            patch("app.services.runtime_manager.anchor_running", AsyncMock(return_value=False)):
        entry = _by_slug((await auth_client.get(f"/api/v1/hosts/{box_a.id}/recipes")).json())["recipe-x"]
    assert entry["running"] is False
    assert entry["startable"] is True


@pytest.mark.asyncio
async def test_docker_instance_counts_as_running_with_container_and_port(auth_client, session):
    box_a = await _host(session, "box-a")
    recipe = await _recipe(session, "recipe-x")
    await _runtime(session, "recipe-x-box-a", box_a, model_identifier=recipe.model_identifier,
                   container_name="recipe-x-head")
    with patch("app.services.runtime_manager._probe_http", AsyncMock(return_value=True)), \
            patch("app.services.runtime_manager.anchor_running", AsyncMock(return_value=True)):
        entry = _by_slug((await auth_client.get(f"/api/v1/hosts/{box_a.id}/recipes")).json())["recipe-x"]
    assert entry["running"] is True
    assert entry["reason"] == recipe_switcher.REASON_RUNNING


@pytest.mark.asyncio
async def test_an_unreachable_box_is_no_proof_for_a_docker_instance_either(auth_client, session):
    box_a = await _host(session, "box-a")
    recipe = await _recipe(session, "recipe-x")
    await _runtime(session, "recipe-x-box-a", box_a, model_identifier=recipe.model_identifier,
                   container_name="recipe-x-head")
    with patch("app.services.runtime_manager._probe_http", AsyncMock(return_value=True)), \
            patch("app.services.runtime_manager.anchor_running",
                  AsyncMock(side_effect=OSError("connection refused"))):
        entry = _by_slug((await auth_client.get(f"/api/v1/hosts/{box_a.id}/recipes")).json())["recipe-x"]
    assert entry["running"] is False


# ── POST /hosts/{id}/recipes/{slug}/start ────────────────────────────────────


@pytest.mark.asyncio
async def test_start_creates_the_instance_and_starts_it(auth_client, session):
    box_a = await _host(session, "box-a")
    await _recipe(session, "recipe-x", context_len=4096, min_vram_gb=90.0)
    start = AsyncMock(return_value={"ok": True, "message": "starting"})

    with patch("app.services.runtime_manager.start_runtime", start):
        resp = await auth_client.post(f"/api/v1/hosts/{box_a.id}/recipes/recipe-x/start")

    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["ok"] is True and body["created"] is True
    rt = (await session.exec(select(Runtime).where(Runtime.slug == body["runtime_slug"]))).first()
    assert rt is not None
    assert rt.host_id == box_a.id
    assert rt.runtime_type == "vllm_docker"
    assert rt.topology == {"nodes": 1, "recipe_slug": "recipe-x"}
    assert f"mc.runtime.slug={rt.slug}" in rt.launch_command
    assert rt.container_name == f"mc-{rt.slug}"
    assert rt.endpoint == "http://192.0.2.10:8000/v1"
    assert rt.exclusive_memory is True
    assert rt.max_context_len == 4096
    # The existing start path was called with the instance and its box.
    start.assert_awaited_once()
    assert start.call_args.args[0]["slug"] == rt.slug
    assert start.call_args.kwargs["host"].slug == "box-a"

    # Zweiter Klick: keine zweite Instanz.
    with patch("app.services.runtime_manager.start_runtime", start):
        again = (await auth_client.post(f"/api/v1/hosts/{box_a.id}/recipes/recipe-x/start")).json()
    assert again["created"] is False
    assert again["runtime_id"] == body["runtime_id"]
    assert len((await session.exec(select(Runtime))).all()) == 1


@pytest.mark.asyncio
async def test_start_of_a_two_box_recipe_without_env_map_is_422(auth_client, session):
    """Until P3 every duo start answered with "comes in phase 3". Since P3 it
    runs — but only if the catalog says where the address of the second box
    belongs. Without that the failure is certain from the start, so 422 and no
    half-finished instance (the rest of the duo start: test_recipe_switcher_p3.py)."""
    box_a = await _host(session, "box-a")
    await _host(session, "box-b", ssh_host="192.0.2.11")
    await _recipe(session, "recipe-duo", topology={"nodes": 2})
    start = AsyncMock()
    with patch("app.services.runtime_manager.start_runtime", start):
        resp = await auth_client.post(f"/api/v1/hosts/{box_a.id}/recipes/recipe-duo/start")
    assert resp.status_code == 422
    assert resp.json()["detail"] == recipe_switcher.REASON_NO_ENV_MAP
    start.assert_not_awaited()
    assert (await session.exec(select(Runtime))).all() == []


@pytest.mark.asyncio
async def test_start_without_command_is_422(auth_client, session):
    box_a = await _host(session, "box-a")
    await _recipe(session, "recipe-nocmd", engine="ssh_process", launch_template=None)
    start = AsyncMock()
    with patch("app.services.runtime_manager.start_runtime", start):
        resp = await auth_client.post(f"/api/v1/hosts/{box_a.id}/recipes/recipe-nocmd/start")
    assert resp.status_code == 422
    assert resp.json()["detail"].startswith("Start command missing")
    start.assert_not_awaited()


@pytest.mark.asyncio
async def test_start_on_a_box_without_ssh_is_409(auth_client, session):
    agent_box = await _host(session, "box-a", kind="agent", ssh_host=None)
    await _recipe(session, "recipe-x")
    resp = await auth_client.post(f"/api/v1/hosts/{agent_box.id}/recipes/recipe-x/start")
    assert resp.status_code == 409
    assert "SSH" in resp.json()["detail"]


@pytest.mark.asyncio
async def test_start_is_admin_only(client, auth_client, session):
    box_a = await _host(session, "box-a")
    await _recipe(session, "recipe-x")
    headers = await _viewer_headers()
    resp = await client.post(f"/api/v1/hosts/{box_a.id}/recipes/recipe-x/start", headers=headers)
    assert resp.status_code == 403
    # Lesen bleibt offen.
    with _probe(set()):
        assert (await client.get(f"/api/v1/hosts/{box_a.id}/recipes", headers=headers)).status_code == 200


@pytest.mark.asyncio
async def test_start_failure_surfaces_the_message(auth_client, session):
    box_a = await _host(session, "box-a")
    await _recipe(session, "recipe-x")
    start = AsyncMock(return_value={"ok": False, "message": "Box-Speicher nicht frei"})
    with patch("app.services.runtime_manager.start_runtime", start):
        resp = await auth_client.post(f"/api/v1/hosts/{box_a.id}/recipes/recipe-x/start")
    assert resp.status_code == 400
    assert resp.json()["detail"] == "Box-Speicher nicht frei"


@pytest.mark.asyncio
async def test_unknown_recipe_is_404(auth_client, session):
    box_a = await _host(session, "box-a")
    resp = await auth_client.post(f"/api/v1/hosts/{box_a.id}/recipes/recipe-zz/start")
    assert resp.status_code == 404


# ── Startbefehl-Pflicht in POST/PATCH /runtimes/db ───────────────────────────


def _runtime_body(host: Host, **overrides) -> dict:
    body = {
        "slug": "rt-x",
        "display_name": "RT X",
        "runtime_type": "vllm_docker",
        "endpoint": "http://192.0.2.10:8000/v1",
        "host_id": str(host.id),
        "enabled": True,
    }
    body.update(overrides)
    return body


@pytest.mark.asyncio
async def test_create_runtime_requires_a_command_when_bound_and_enabled(auth_client, session):
    box_a = await _host(session, "box-a")

    resp = await auth_client.post("/api/v1/runtimes/db", json=_runtime_body(box_a))
    assert resp.status_code == 422
    assert resp.json()["detail"].startswith("Launch command missing")

    ok = await auth_client.post("/api/v1/runtimes/db", json=_runtime_body(box_a, launch_command="docker run img"))
    assert ok.status_code == 200, ok.text


@pytest.mark.asyncio
async def test_command_rule_leaves_cloud_lmstudio_and_disabled_rows_alone(auth_client, session):
    box_a = await _host(session, "box-a")
    cases = [
        _runtime_body(box_a, slug="cloud", runtime_type="cloud", host_id=None),
        _runtime_body(box_a, slug="lms", runtime_type="lmstudio", lms_identifier="m"),
        _runtime_body(box_a, slug="off", enabled=False),
    ]
    for body in cases:
        resp = await auth_client.post("/api/v1/runtimes/db", json=body)
        assert resp.status_code == 200, (body["slug"], resp.text)


@pytest.mark.asyncio
async def test_patch_keeps_old_rows_readable_but_blocks_re_enabling_without_command(auth_client, session):
    box_a = await _host(session, "box-a")
    await _runtime(session, "old-a", box_a, launch_command=None, enabled=False)

    # A field that has nothing to do with the start stays changeable.
    assert (await auth_client.patch("/api/v1/runtimes/db/old-a", json={"ui_order": 3})).status_code == 200
    # Activate without a command: no, with a sentence.
    resp = await auth_client.patch("/api/v1/runtimes/db/old-a", json={"enabled": True})
    assert resp.status_code == 422
    assert resp.json()["detail"].startswith("Launch command missing")
    # Befehl nachtragen + aktivieren in einem Schritt: ja.
    resp = await auth_client.patch("/api/v1/runtimes/db/old-a", json={"enabled": True, "launch_command": "docker run img"})
    assert resp.status_code == 200, resp.text


@pytest.mark.asyncio
async def test_patch_binding_a_commandless_enabled_row_to_a_host_is_422(auth_client, session):
    box_a = await _host(session, "box-a")
    await _runtime(session, "free-a", None, launch_command=None)
    resp = await auth_client.patch("/api/v1/runtimes/db/free-a", json={"host_id": str(box_a.id)})
    assert resp.status_code == 422


# ── Umwandlung alter sparkrun-Zeilen ─────────────────────────────────────────


@pytest.mark.asyncio
async def test_legacy_sparkrun_catalog_rows_keep_their_command_and_become_plain_docker(session):
    session.add(LocalRecipe(slug="recipe-x", display_name="X", engine="sparkrun",
                            model_identifier="served-x", recipe_ref="@reg/recipe-x"))
    session.add(LocalRecipe(slug="recipe-own", display_name="Own", engine="sparkrun",
                            model_identifier="served-own", recipe_ref="@reg/recipe-own",
                            launch_template="uvx sparkrun run @reg/recipe-own --label mc.runtime.slug={slug}",
                            topology={"nodes": 2}))
    session.add(LocalRecipe(slug="recipe-plain", display_name="Plain", engine="llamacpp_docker",
                            model_identifier="org/plain"))
    await session.commit()
    box = await _host(session, "box-a")
    legacy_rt = await _runtime(session, "legacy-a", box,
                               launch_command="uvx sparkrun run @reg/recipe-x --solo --label mc.runtime.slug=legacy-a")

    changed = await local_registry.repair_legacy_sparkrun_rows(session)
    assert changed == 2

    rows = {r.slug: r for r in (await session.exec(select(LocalRecipe))).all()}
    assert rows["recipe-x"].engine == "vllm_docker"
    assert rows["recipe-x"].launch_template == (
        "uvx sparkrun run @reg/recipe-x --solo --no-rm --ensure --no-follow --label mc.runtime.slug={slug}"
    )
    assert rows["recipe-x"].topology == {"nodes": 1}
    # Ein eigener Befehl bleibt, ebenso eine gesetzte Topologie.
    assert rows["recipe-own"].engine == "vllm_docker"
    assert rows["recipe-own"].launch_template.startswith("uvx sparkrun run @reg/recipe-own")
    assert rows["recipe-own"].topology == {"nodes": 2}
    # Other engines and the runtime rows are not touched.
    assert rows["recipe-plain"].engine == "llamacpp_docker"
    await session.refresh(legacy_rt)
    assert legacy_rt.launch_command.startswith("uvx sparkrun run @reg/recipe-x")
    assert legacy_rt.runtime_type == "vllm_docker"

    # Second run: nothing left to do.
    assert await local_registry.repair_legacy_sparkrun_rows(session) == 0


def test_registry_spec_with_engine_sparkrun_is_normalised_on_import():
    """A foreign registry may still deliver ``engine: sparkrun`` — the
    entry becomes an ordinary start command on import, it is not rejected."""
    spec = local_registry.RecipeSpec(
        slug="recipe-x", display_name="X", engine="sparkrun",
        model_identifier="served-x", recipe_ref="@reg/recipe-x",
    )
    assert spec.validate_vocabulary() is None
    row = local_registry._row_from_spec(spec)  # noqa: SLF001
    assert row.engine == "vllm_docker"
    assert row.launch_template.startswith("uvx sparkrun run @reg/recipe-x")
    assert row.topology == {"nodes": 1}

    # Without recipe_ref there is nothing a command could be built from:
    # the entry stays readable but without a start path (→ "Start command missing").
    bare = local_registry.RecipeSpec(slug="recipe-y", display_name="Y", engine="sparkrun", model_identifier="m")
    assert bare.validate_vocabulary() is None
    bare_row = local_registry._row_from_spec(bare)  # noqa: SLF001
    assert bare_row.engine == "ssh_process"
    assert bare_row.launch_template is None
    assert recipe_switcher.has_launch_command(bare_row) is False


def test_seed_file_carries_no_sparkrun_engine_anymore():
    entries = local_registry._load_seed()  # noqa: SLF001
    assert entries
    for spec in entries:
        assert spec.engine != "sparkrun", spec.slug
        assert spec.engine in ENGINES, spec.slug


# ── Migration 0191 (Quelltext-Ebene, wie test_migration_0178_…) ──────────────


def test_migration_0191_adds_both_columns_nullable_and_takes_them_back():
    source = (MIGRATIONS / "0191_recipe_topology_port.py").read_text(encoding="utf-8")

    assert 'op.add_column("local_recipes", sa.Column("topology", sa.JSON(), nullable=True))' in source
    assert 'op.add_column("local_recipes", sa.Column("port", sa.Integer(), nullable=True))' in source
    assert 'op.drop_column("local_recipes", "port")' in source
    assert 'op.drop_column("local_recipes", "topology")' in source
    assert "server_default" not in source  # NULL = Solo, wie heute
    assert 'down_revision = "0190_host_device_state"' in source
    # No data rows: device data is instance business, not repo business.
    for verb in ("INSERT", "UPDATE", "op.execute", "op.bulk_insert"):
        assert verb not in source, verb


@pytest.mark.asyncio
async def test_model_round_trips_topology_and_port(session):
    """Model level: the new columns write and read; NULL stays NULL."""
    session.add(LocalRecipe(slug="recipe-x", display_name="X", engine="vllm_docker",
                            model_identifier="m", topology={"nodes": 2}, port=8888))
    session.add(LocalRecipe(slug="recipe-y", display_name="Y", engine="vllm_docker", model_identifier="m2"))
    await session.commit()
    rows = {r.slug: r for r in (await session.exec(select(LocalRecipe))).all()}
    assert rows["recipe-x"].topology == {"nodes": 2} and rows["recipe-x"].port == 8888
    assert rows["recipe-y"].topology is None and rows["recipe-y"].port is None


@pytest.mark.asyncio
async def test_running_duo_is_fitted_not_reported_as_no_free_box(auth_client, session):
    """Live finding 02.09.: a running two-box recipe occupies its own
    second box — that must not count as "no free second box"."""
    box_a = await _host(session, "box-a")
    box_b = await _host(session, "box-b", ssh_host="192.0.2.11")
    recipe = await _recipe(session, "recipe-duo", topology={"nodes": 2})
    rt = await _runtime(session, "duo-a", box_a, exclusive_memory=True,
                        topology={"nodes": 2, "recipe_slug": recipe.slug})
    from app.models.runtime_host import RuntimeHost
    session.add(RuntimeHost(runtime_id=rt.id, host_id=box_b.id, role="worker", node_rank=1))
    await session.commit()

    with _probe({"duo-a"}):
        entry = _by_slug((await auth_client.get(f"/api/v1/hosts/{box_a.id}/recipes")).json())["recipe-duo"]
    assert entry["running"] is True
    assert entry["fit"] == "duo"
    assert entry["startable"] is False
    assert entry["reason"] == "already running on this box"
    assert entry["busy_hosts"] == ["box-a", "box-b"]
    # For a NEW start box-b is not free — the candidate list stays empty.
    # The own worker stays selectable — a restart displaces the predecessor (04.09.2026).
    assert [w["slug"] for w in entry["candidate_workers"]] == ["box-b"]

