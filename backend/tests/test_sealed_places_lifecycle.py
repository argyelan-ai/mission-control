"""ADR-110 PR 5 review: the sealed place's life cycle holds under failure.

A stateful stand-in for docker (``FakeDocker``) keeps containers, answers
``container inspect`` like the daemon (``No such container``) and an untyped
``inspect`` of a missing name like the socket proxy (403), and can defer what an
update drain defers (``rm``, ``up``, ``volume rm`` → 125) or be unreachable
altogether. Each test names the review finding it covers.
"""
from __future__ import annotations

import hashlib
import json
import uuid
from pathlib import Path
from types import SimpleNamespace

import pytest
import yaml
from sqlmodel import select
from sqlmodel.ext.asyncio.session import AsyncSession

from app.models.agent import Agent
from app.models.secret import Secret
from app.services import compose_renderer, sealed_places
from app.services import sealed_workloads as sw
from tests.conftest import test_engine
from tests.test_sealed_places import SEALED_SCOPES, _env, _get, _place, _runtime, _sealed_inspect, fleet  # noqa: F401

GUARD = sw.GUARD_CONTAINER
#: What the socket proxy answers an untyped ``inspect`` of a missing name.
PROXY_403 = "Error response from daemon: Request forbidden by administrative rules\n"


def _r(code: int = 0, out: str = "", err: str = "") -> SimpleNamespace:
    return SimpleNamespace(returncode=code, stdout=out, stderr=err)


def _compose_sub(args: list[str]) -> tuple[str | None, list[str]]:
    i = 1
    while i < len(args):
        if args[i] in ("-p", "--env-file", "-f"):
            i += 2
            continue
        return args[i], args[i + 1:]
    return None, []


class FakeDocker:
    """Containers by name; ``defer`` = subcommands that answer 125 (drain)."""

    def __init__(self, *, running: tuple[str, ...] = (), exited: dict[str, dict] | None = None,
                 defer: tuple[str, ...] = (), down: bool = False, config: dict | None = None,
                 guard_file: Path | None = None, guard_env: list[str] | None = None):
        self.containers: dict[str, dict] = {n: {"Running": True, "Restarting": False, "ExitCode": 0,
                                                "StartedAt": "t0"} for n in running}
        for n, st in (exited or {}).items():
            self.containers[n] = {"Running": False, "Restarting": False, **st}
        self.defer = set(defer)
        self.down = down
        self.config = config
        self.guard_file = guard_file
        self.guard_env = guard_env
        self.calls: list[list[str]] = []

    def inspect_doc(self, name: str) -> dict | None:
        if name.startswith(sw.SEALED_PREFIX):
            return _sealed_inspect(name[len(sw.SEALED_PREFIX):])
        return None

    def __call__(self, args):
        a = list(args)
        self.calls.append(a)
        if self.down:
            return _r(125, "", "OSError")
        if a[0] == "compose":
            sub, rest = _compose_sub(a)
            if sub == "config":
                return _r(0, json.dumps(self.config or {"services": {}}))
            if sub == "up":
                if "up" in self.defer:
                    return _r(125, "", "DockerDeferred")
                for svc in [x for x in rest if not x.startswith("-")]:
                    name = GUARD if svc == sw.GUARD_SERVICE else svc
                    self.containers[name] = {"Running": True, "Restarting": False, "ExitCode": 0, "StartedAt": "t1"}
                return _r()
            return _r()
        if a[0] == "stop":
            for n in a[3:]:
                if n in self.containers:
                    self.containers[n]["Running"] = False
            return _r()
        if a[0] == "rm":
            if "rm" in self.defer:
                return _r(125, "", "DockerDeferred")
            for n in [x for x in a[1:] if not x.startswith("-")]:
                self.containers.pop(n, None)
            return _r()
        if a[0] == "volume":
            return _r(125, "", "DockerDeferred") if "volume" in self.defer else _r()
        if a[0] == "ps":
            return _r(0, "\n".join(sorted(self.containers)) + "\n")
        if a[0] == "exec":
            if a[1] == GUARD and self.guard_file is not None and GUARD in self.containers:
                try:
                    return _r(0, self.guard_file.read_text())
                except OSError:
                    return _r(1, "", "No such file")
            return _r(1, "", "no")
        if a[0] == "inspect":
            # Untyped, through tecnativa/docker-socket-proxy (SWARM=0): a known
            # container answers, a missing name walks on to the swarm endpoints
            # and the proxy refuses — never "No such object".
            name = a[-1]
            if name not in self.containers:
                return _r(1, "", PROXY_403)
            return _r(0, "sha256:x\n")
        if a[:2] == ["container", "inspect"]:
            a = a[1:]
            if a[1] == "-f":
                name, fmt = a[3], a[2]
                if name not in self.containers:
                    return _r(1, "", f"Error response from daemon: No such container: {name}")
                if ".Config.Env" in fmt:
                    return _r(0, json.dumps(self.guard_env or []))
                if ".State" in fmt:
                    return _r(0, json.dumps(self.containers[name]))
                return _r(0, "sha256:x\n")
            name = a[1]
            if name not in self.containers:
                return _r(1, "", f"Error response from daemon: No such container: {name}")
            doc = self.inspect_doc(name)
            return _r(0, json.dumps([doc])) if doc else _r(1, "", "no")
        return _r()


@pytest.fixture
def docker(monkeypatch):
    """Every docker call of the module goes to a FakeDocker (the routes too)."""
    fake = FakeDocker()
    monkeypatch.setattr(sealed_places, "_docker", lambda args: fake(args))
    return fake


async def _provisioned(auth_client, make_board, make_agent, **kw):
    agent = await _place(make_board, make_agent, **kw)
    resp = await auth_client.post(f"/api/v1/agents/{agent.id}/provision")
    assert resp.status_code == 200, resp.text
    return await _get(agent.id)


async def _secret_keys() -> set[str]:
    async with AsyncSession(test_engine, expire_on_commit=False) as s:
        return {r.key for r in (await s.exec(select(Secret))).all()}


# ── B1: remove never reports ok for a container that is still there ─────────


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", ["deferred", "down"])
async def test_remove_changes_nothing_while_the_container_is_not_gone(
        auth_client, make_board, make_agent, fleet, docker, failure):
    agent = await _provisioned(auth_client, make_board, make_agent)
    name = sw.sealed_service_name(agent.slug)
    docker.containers[name] = {"Running": True, "Restarting": False, "ExitCode": 0, "StartedAt": "t0"}
    if failure == "deferred":
        docker.defer = {"rm", "up", "volume"}
    else:
        docker.down = True
    before_compose = fleet.compose.read_text()
    async with AsyncSession(test_engine, expire_on_commit=False) as s:
        with pytest.raises(sealed_places.SealedPlaceError) as exc:
            await sealed_places.remove(s, await s.get(Agent, agent.id))
    assert "not removed" in "; ".join(exc.value.problems)
    row = await _get(agent.id)
    assert row.provision_status == "provisioned" and row.agent_token_hash == agent.agent_token_hash
    assert sw.mc_token_env(agent.slug) in _env(fleet.env)
    assert sealed_places.token_key(agent.slug) in await _secret_keys()
    assert fleet.compose.read_text() == before_compose
    if failure == "deferred":
        # the place is stopped first (a stop is allowed in a drain)
        assert ["stop", "-t", "20", name] in docker.calls
        assert docker.containers[name]["Running"] is False


@pytest.mark.asyncio
async def test_remove_cli_reports_not_ok_when_the_container_stays(
        auth_client, make_board, make_agent, fleet, docker):
    agent = await _provisioned(auth_client, make_board, make_agent)
    docker.containers[sw.sealed_service_name(agent.slug)] = {"Running": True, "ExitCode": 0}
    docker.defer = {"rm"}
    async with AsyncSession(test_engine, expire_on_commit=False) as s:
        out = await sealed_places.run_op(s, "remove", await s.get(Agent, agent.id))
    assert out["ok"] is False and out["problems"]


@pytest.mark.asyncio
async def test_remove_recreates_the_guard_for_the_others_and_says_so_when_it_cannot(
        auth_client, make_board, make_agent, fleet, docker):
    a = await _provisioned(auth_client, make_board, make_agent)
    b = await _provisioned(auth_client, make_board, make_agent)
    for x in (a, b):
        docker.containers[sw.sealed_service_name(x.slug)] = {"Running": True, "ExitCode": 0}
    docker.containers[GUARD] = {"Running": True, "ExitCode": 0}
    docker.defer = {"up"}
    async with AsyncSession(test_engine, expire_on_commit=False) as s:
        steps = await sealed_places.remove(s, await s.get(Agent, a.id))
    assert steps["container_removed"] is True and steps["guard_recreated"] is False
    assert steps["ok"] is False  # the operator sees the guard still holds the old binding
    # the container is gone, so the row's token dies with it
    assert (await _get(a.id)).agent_token_hash is None


@pytest.mark.asyncio
async def test_guard_carries_the_hash_of_its_bindings_file(auth_client, make_board, make_agent, fleet, docker):
    """Any binding change changes the guard's service: compose recreates it."""
    a = await _provisioned(auth_client, make_board, make_agent)
    guard = yaml.safe_load(fleet.compose.read_text())["services"][sw.GUARD_SERVICE]
    first = guard["environment"]["MC_EGRESS_BINDINGS_SHA256"]
    assert first == hashlib.sha256(fleet.bindings.read_bytes()).hexdigest()
    await _provisioned(auth_client, make_board, make_agent)
    second = yaml.safe_load(fleet.compose.read_text())["services"][sw.GUARD_SERVICE]["environment"]
    assert second["MC_EGRESS_BINDINGS_SHA256"] == hashlib.sha256(fleet.bindings.read_bytes()).hexdigest() != first
    assert a.slug


def test_guard_refuses_a_bindings_file_other_than_the_rendered_one(tmp_path):
    import asyncio

    from app.egress_proxy import __main__ as guard_main

    f = tmp_path / "bindings.json"
    f.write_text('{"v": 1, "bindings": []}\n')
    env = {"MC_EGRESS_BINDINGS": str(f), "MC_EGRESS_BINDINGS_SHA256": "0" * 64}
    assert asyncio.run(guard_main.run(env)) == guard_main.EXIT_BINDINGS


@pytest.mark.asyncio
async def test_delete_retries_remove_even_after_a_partial_one(auth_client, make_board, make_agent, fleet, docker):
    agent = await _place(make_board, make_agent, provision_status="local")
    async with AsyncSession(test_engine, expire_on_commit=False) as s:
        row = await s.get(Agent, agent.id)
        from app.utils import utcnow
        row.archived_at = utcnow()
        s.add(row)
        await s.commit()
    name = sw.sealed_service_name(agent.slug)
    docker.containers[name] = {"Running": False, "ExitCode": 0}
    resp = await auth_client.delete(f"/api/v1/agents/{agent.id}")
    assert resp.status_code in (200, 204), resp.text
    assert name not in docker.containers


# ── S1: archive takes the place down; start refuses an archived row ──────────


@pytest.mark.asyncio
async def test_archive_removes_the_sealed_place_and_kills_its_token(
        auth_client, make_board, make_agent, fleet, docker):
    agent = await _provisioned(auth_client, make_board, make_agent)
    name = sw.sealed_service_name(agent.slug)
    docker.containers[name] = {"Running": True, "ExitCode": 0}
    resp = await auth_client.post(f"/api/v1/agents/{agent.id}/archive")
    assert resp.status_code == 200, resp.text
    row = await _get(agent.id)
    assert row.archived_at is not None and row.agent_token_hash is None and row.provision_status == "local"
    assert name not in docker.containers
    assert sw.mc_token_env(agent.slug) not in _env(fleet.env)


@pytest.mark.asyncio
async def test_archive_refuses_while_the_place_cannot_be_removed(
        auth_client, make_board, make_agent, fleet, docker):
    agent = await _provisioned(auth_client, make_board, make_agent)
    docker.containers[sw.sealed_service_name(agent.slug)] = {"Running": True, "ExitCode": 0}
    docker.defer = {"rm"}
    resp = await auth_client.post(f"/api/v1/agents/{agent.id}/archive")
    assert resp.status_code == 409, resp.text
    assert (await _get(agent.id)).archived_at is None


@pytest.mark.asyncio
async def test_start_refuses_an_archived_place(auth_client, make_board, make_agent, fleet, docker):
    from app.utils import utcnow

    agent = await _place(make_board, make_agent, provision_status="provisioned", archived_at=utcnow())
    resp = await auth_client.post(f"/api/v1/agents/{agent.id}/start")
    assert resp.status_code == 422 and "archived" in resp.text
    assert not any(c[0] == "compose" for c in docker.calls)


@pytest.mark.asyncio
async def test_restore_never_starts_a_sealed_place(auth_client, make_board, make_agent, fleet, docker, monkeypatch):
    from app.utils import utcnow
    from app.services import docker_agent_sync

    started = []
    monkeypatch.setattr(docker_agent_sync, "ensure_agent_container_started", lambda a: started.append(a))
    agent = await _place(make_board, make_agent, archived_at=utcnow())
    resp = await auth_client.post(f"/api/v1/agents/{agent.id}/restore")
    assert resp.status_code == 200, resp.text
    assert started == [] and not any(c[0] == "compose" for c in docker.calls)


# ── S2: reset-token never mints a fleet token for a sealed row ───────────────


@pytest.mark.asyncio
async def test_reset_token_refuses_a_sealed_row(auth_client, make_board, make_agent, fleet, docker):
    agent = await _provisioned(auth_client, make_board, make_agent)
    resp = await auth_client.post(f"/api/v1/agents/{agent.id}/reset-token")
    assert resp.status_code == 409 and "provision" in resp.text
    row = await _get(agent.id)
    assert row.tools_md is None and row.agent_token_hash == agent.agent_token_hash
    assert f"mc_token_{agent.slug}" not in await _secret_keys()


# ── S3: the health cycle watches every sealed row and every sealed container ─


@pytest.mark.asyncio
@pytest.mark.parametrize("status", ["error", "provisioning", "local"])
async def test_watch_checks_a_running_place_whatever_its_row_says(make_board, make_agent, docker, status):
    agent = await _place(make_board, make_agent, provision_status=status)
    name = sw.sealed_service_name(agent.slug)
    docker.containers[name] = {"Running": True, "Restarting": False, "ExitCode": 0, "StartedAt": "t0"}
    async with AsyncSession(test_engine, expire_on_commit=False) as s:
        out = await sealed_places.watch_once(s)
    # a container whose row is not provisioned has no business running
    assert any(r["slug"] == agent.slug and r["state"] == "stopped" for r in out), out
    assert docker.containers[name]["Running"] is False


@pytest.mark.asyncio
async def test_watch_reports_a_failed_seal_of_a_row_in_error(make_board, make_agent, docker):
    agent = await _place(make_board, make_agent, provision_status="error")
    docker.containers[sw.sealed_service_name(agent.slug)] = {
        "Running": False, "Restarting": True, "ExitCode": 15, "FinishedAt": "f1"}
    async with AsyncSession(test_engine, expire_on_commit=False) as s:
        out = await sealed_places.watch_once(s)
    assert {"slug": agent.slug, "state": "seal_failed", "case": "matrix"} in out
    # the row is known although it is not provisioned: its chat gets the card
    from tests.test_sealed_places import _events

    cards = [e for e in await _events(agent.id) if (e.get("error") or {}).get("code") == "seal_failed"]
    assert [c["error"]["detail"] for c in cards] == ["matrix"]


@pytest.mark.asyncio
async def test_watch_stops_a_sealed_container_without_a_row(docker):
    docker.containers["mc-sealed-ghost"] = {"Running": True, "Restarting": False, "ExitCode": 0}
    async with AsyncSession(test_engine, expire_on_commit=False) as s:
        out = await sealed_places.watch_once(s)
    assert {"slug": "ghost", "state": "stopped", "case": "orphan"} in out
    assert docker.containers["mc-sealed-ghost"]["Running"] is False


@pytest.mark.asyncio
async def test_watch_recreates_a_guard_that_holds_old_bindings(
        auth_client, make_board, make_agent, fleet, docker):
    await _provisioned(auth_client, make_board, make_agent)
    docker.containers[GUARD] = {"Running": True, "ExitCode": 0}
    docker.guard_env = ["MC_EGRESS_BINDINGS_SHA256=" + "0" * 64]
    async with AsyncSession(test_engine, expire_on_commit=False) as s:
        await sealed_places.watch_once(s)
    ups = [c for c in docker.calls if c[0] == "compose" and _compose_sub(c)[0] == "up"]
    assert ups and sw.GUARD_SERVICE in ups[-1] and "--force-recreate" in ups[-1]


# ── S4: provision renders before it rotates, never under a running place ─────


@pytest.mark.asyncio
async def test_provision_refuses_while_the_place_runs(auth_client, make_board, make_agent, fleet, docker):
    agent = await _provisioned(auth_client, make_board, make_agent)
    docker.containers[sw.sealed_service_name(agent.slug)] = {"Running": True, "ExitCode": 0}
    env_before = fleet.env.read_text()
    resp = await auth_client.post(f"/api/v1/agents/{agent.id}/provision")
    assert resp.status_code == 422 and "stop" in resp.text
    assert fleet.env.read_text() == env_before
    assert (await _get(agent.id)).agent_token_hash == agent.agent_token_hash


@pytest.mark.asyncio
async def test_provision_refuses_when_docker_cannot_say_whether_the_place_runs(
        auth_client, make_board, make_agent, fleet, docker):
    agent = await _place(make_board, make_agent)
    docker.down = True
    resp = await auth_client.post(f"/api/v1/agents/{agent.id}/provision")
    assert resp.status_code == 422, resp.text
    assert sw.mc_token_env(agent.slug) not in _env(fleet.env)


@pytest.mark.asyncio
async def test_provision_renders_first_and_rotates_nothing_when_the_render_fails(
        auth_client, make_board, make_agent, fleet, docker, monkeypatch):
    agent = await _place(make_board, make_agent)

    async def broken(*_a, **_k):
        raise sw.SealedRenderError("guard_image_unknown")

    monkeypatch.setattr(compose_renderer, "render_compose_agents", broken)
    with pytest.raises(sw.SealedRenderError):
        async with AsyncSession(test_engine, expire_on_commit=False) as s:
            await sealed_places.provision(s, await s.get(Agent, agent.id))
    row = await _get(agent.id)
    assert row.agent_token_hash == agent.agent_token_hash and row.provision_status == agent.provision_status
    assert sw.mc_token_env(agent.slug) not in _env(fleet.env)
    assert sealed_places.token_key(agent.slug) not in await _secret_keys()


@pytest.mark.asyncio
async def test_provision_rolls_back_env_line_secret_and_token_when_the_write_fails(
        auth_client, make_board, make_agent, fleet, docker, monkeypatch):
    agent = await _provisioned(auth_client, make_board, make_agent)
    old_line = _env(fleet.env)[sw.mc_token_env(agent.slug)]

    async def broken(*_a, **_k):
        raise compose_renderer.ComposeValidationError("refused")

    monkeypatch.setattr(sealed_places, "write_compose_agents", broken)
    with pytest.raises(compose_renderer.ComposeValidationError):
        async with AsyncSession(test_engine, expire_on_commit=False) as s:
            await sealed_places.provision(s, await s.get(Agent, agent.id))
    row = await _get(agent.id)
    assert _env(fleet.env)[sw.mc_token_env(agent.slug)] == old_line
    assert row.agent_token_hash == agent.agent_token_hash
    from app.auth import verify_agent_token
    from app.services.secrets_helper import get_secret_plaintext_by_key

    async with AsyncSession(test_engine, expire_on_commit=False) as s:
        assert await get_secret_plaintext_by_key(s, sealed_places.token_key(agent.slug)) == old_line
    assert verify_agent_token(old_line, row.agent_token_hash)


# ── S5: start checks the merged compose config before it starts anything ─────


def _config_for(slug: str, *, network_mode: str = "none") -> dict:
    w = sw.SealedWorkload(slug=slug, image="mc-sealed-omp:latest", user="10001:10001",
                          model_target="http://192.0.2.10:8000", model_id="m", volumes=(("omp", "/home/agent/.omp"),))
    svc = sw.sealed_service(w)
    svc["network_mode"] = network_mode
    return {"services": {sw.sealed_service_name(slug): svc,
                         sw.GUARD_SERVICE: sw.guard_service([w], image="mc-backend:latest")}}


def test_start_refuses_a_compose_config_that_is_not_sealed(tmp_path):
    fake = FakeDocker(config=_config_for("hand", network_mode="bridge"))
    out = sealed_places.start(SimpleNamespace(slug="hand"), run=fake, bindings_path=tmp_path / "b.json")
    assert out["ok"] is False and out["step"] == "compose_config"
    assert any("network_mode_not_none" in v for v in out["violations"])
    assert not any(c[0] == "compose" and _compose_sub(c)[0] == "up" for c in fake.calls)


def test_start_refuses_a_config_without_the_place(tmp_path):
    fake = FakeDocker(config={"services": {}})
    out = sealed_places.start(SimpleNamespace(slug="hand"), run=fake, bindings_path=tmp_path / "b.json")
    assert out["ok"] is False and out["step"] == "compose_config"


# ── S8: start checks that the guard sees the bindings file MC wrote ──────────


def test_start_stops_the_place_when_the_guard_sees_another_bindings_file(tmp_path):
    mine = tmp_path / "bindings.json"
    mine.write_text('{"v": 1, "bindings": ["mine"]}\n')
    theirs = tmp_path / "other.json"
    theirs.write_text('{"v": 1, "bindings": ["other checkout"]}\n')
    fake = FakeDocker(config=_config_for("hand"), guard_file=theirs)
    out = sealed_places.start(SimpleNamespace(slug="hand"), run=fake, bindings_path=mine, sleep=lambda _s: None)
    assert out == {"ok": False, "step": "guard_bindings", "violations": ["guard_bindings_differ"]}
    assert fake.containers["mc-sealed-hand"]["Running"] is False


def test_start_holds_when_the_guard_sees_the_same_file(tmp_path):
    mine = tmp_path / "bindings.json"
    mine.write_text('{"v": 1, "bindings": ["mine"]}\n')
    fake = FakeDocker(config=_config_for("hand"), guard_file=mine)
    out = sealed_places.start(SimpleNamespace(slug="hand"), run=fake, bindings_path=mine, sleep=lambda _s: None)
    assert out == {"ok": True, "step": "outside_check", "violations": []}


# ── S6: one token variable per agent ─────────────────────────────────────────


@pytest.mark.asyncio
async def test_provision_refuses_a_slug_whose_token_variable_another_agent_has(
        auth_client, make_board, make_agent, fleet, docker):
    board = await make_board(slug=f"c-{uuid.uuid4().hex[:6]}")
    await make_agent(name="Hand X fleet", slug="hand_x", board_id=board.id)
    agent = await _place(make_board, make_agent, slug="hand-x")
    resp = await auth_client.post(f"/api/v1/agents/{agent.id}/provision")
    assert resp.status_code == 422 and "MC_TOKEN_HAND_X" in resp.text
    assert "MC_TOKEN_HAND_X" not in _env(fleet.env)


# ── nits ─────────────────────────────────────────────────────────────────────


@pytest.mark.parametrize("endpoint", [
    "http://user:pw@192.0.2.10:8000/v1",
    "http://user@192.0.2.10:8000",
])
def test_model_origin_refuses_userinfo(endpoint):
    with pytest.raises(sealed_places.SealedPlaceError):
        sealed_places.model_origin(endpoint)


@pytest.mark.parametrize("target", [
    "http://127.0.0.1:8000", "http://169.254.1.1:8000", "http://0.0.0.0:8000",
    "http://172.17.0.1:8000", "http://172.18.0.1:8000", "http://172.31.255.1:8000",
])
def test_model_target_refuses_loopback_link_local_and_docker_networks(target):
    with pytest.raises(sw.SealedRenderError):
        sw.validate_model_target(target)


def test_model_target_deny_list_is_configurable(monkeypatch):
    monkeypatch.setenv("MC_SEALED_MODEL_DENY_CIDRS", "192.0.2.0/24")
    with pytest.raises(sw.SealedRenderError):
        sw.validate_model_target("http://192.0.2.10:8000")
    assert sw.validate_model_target("http://172.18.0.5:8000")


#: The one set of variables a sealed omp place is rendered with. A variable
#: that would point the seal at another file (``OMP_SEAL_GATE_HOOK``,
#: ``MC_SEAL_CHECK``, ``MC_OMP_*``, ``MC_GATE_PROBE_*``, ``MC_NODE_BINARY``)
#: never appears.
SEALED_ENV_KEYS = {
    "AGENT_NAME", "MC_MCP_TOOL_CATALOG", "OMP_CONTEXT_WINDOW", "OMP_MAX_TOKENS", "OMP_MODEL_INPUT",
    "OMP_PROFILE", "OMP_THINKING_BUDGET", "OMP_THINKING_OFF", "OPENAI_MODEL", "MC_API_URL", "OPENAI_BASE_URL", "MC_TOKEN",
    "MC_AGENT_TOKEN", "OPENAI_API_KEY", "MC_SEAL_WORKLOAD", "MC_SEAL_PROFILE", "MC_SEAL_PROFILE_HASH",
}


@pytest.mark.asyncio
async def test_rendered_environment_is_a_fixed_set(auth_client, make_board, make_agent, fleet, docker):
    agent = await _provisioned(auth_client, make_board, make_agent)
    env = yaml.safe_load(fleet.compose.read_text())["services"][sw.sealed_service_name(agent.slug)]["environment"]
    assert set(env) <= SEALED_ENV_KEYS and {"OPENAI_MODEL", "MC_SEAL_PROFILE", "MC_MCP_TOOL_CATALOG"} <= set(env)
    for key in env:
        assert not key.startswith(("MC_OMP_", "MC_GATE_PROBE_", "OMP_SEAL_", "MC_SEAL_CHECK", "MC_NODE_"))


def test_switch_result_error_is_an_enum_code_without_free_text():
    from app.egress_proxy.body_filters import BODY_FILTERS, SWITCH_ERROR_CODES, BodyRefused
    from app.services.chat_switch import REPORTABLE_CODES

    assert SWITCH_ERROR_CODES == REPORTABLE_CODES
    f = BODY_FILTERS["mc.switch_result"]
    out = f(json.dumps({"status": "failed", "error": {"code": "provider_error", "detail": "free text"}}).encode())
    assert json.loads(out.body) == {"status": "failed", "error": {"code": "provider_error"}}
    with pytest.raises(BodyRefused):
        f(json.dumps({"status": "failed", "error": {"code": "something_else"}}).encode())


def test_watch_off_is_logged_loudly():
    text = (Path(__file__).resolve().parents[1] / "app" / "main.py").read_text()
    i = text.index('os.environ.get("MC_SEALED_WATCH"')
    block = text[i:text.index("yield", i)]
    assert "else:" in block and "logger.warning" in block.split("else:", 1)[1]


def test_set_env_line_takes_a_lock(tmp_path, monkeypatch):
    import fcntl

    seen = []
    real = fcntl.flock
    monkeypatch.setattr(fcntl, "flock", lambda fd, op: (seen.append(op), real(fd, op)))
    sealed_places.set_env_line(tmp_path / ".env.agents", "MC_TOKEN_X", "v")
    assert fcntl.LOCK_EX in seen


@pytest.mark.asyncio
async def test_a_place_left_out_of_the_render_is_flagged(auth_client, make_board, make_agent, fleet, docker):
    agent = await _provisioned(auth_client, make_board, make_agent)
    async with AsyncSession(test_engine, expire_on_commit=False) as s:
        row = await s.get(Agent, agent.id)
        rt = await s.get(__import__("app.models.runtime", fromlist=["Runtime"]).Runtime, row.runtime_id)
        rt.endpoint = "http://8.8.8.8:8000"
        s.add(rt)
        await s.commit()
        out = await sealed_places.watch_once(s)
    assert any(r["slug"] == agent.slug and r["state"] == "left_out" and r["problems"] for r in out), out
    assert sealed_places.LEFT_OUT.get(agent.slug)


def test_mcp_deps_are_pinned_to_the_backend_lock():
    repo = Path(__file__).resolve().parents[2]
    text = (repo / "docker" / "mc-sealed" / "omp" / "Dockerfile").read_text()
    lock = (repo / "backend" / "requirements.lock").read_text().splitlines()
    pins = {ln.split("==")[0]: ln for ln in lock if ln.startswith(("fastmcp==", "httpx=="))}
    assert f'"{pins["fastmcp"]}"' in text and f'"{pins["httpx"]}"' in text


def test_runbook_never_puts_the_token_on_a_command_line():
    repo = Path(__file__).resolve().parents[2]
    text = (repo / "docs" / "setup" / "sealed-place.md").read_text()
    assert 'TOKEN=$(' not in text and '"$TOKEN"' not in text
    assert "grep -cFf <(" in text
    assert "MC_REPO_PATH" in text and "sha256sum /etc/mc-egress/bindings.json" in text


# ── the way through (moved from test_sealed_places.py, stateful docker) ──────


def test_start_checks_config_then_up_then_guard_then_outside(tmp_path):
    mine = tmp_path / "bindings.json"
    mine.write_text("{}\n")
    fake = FakeDocker(config=_config_for("hand"), guard_file=mine)
    out = sealed_places.start(SimpleNamespace(slug="hand"), run=fake, bindings_path=mine, sleep=lambda _s: None)
    assert out == {"ok": True, "step": "outside_check", "violations": []}
    kinds = [(c[0], _compose_sub(c)[0] if c[0] == "compose" else None) for c in fake.calls]
    assert kinds == [("compose", "config"), ("compose", "up"), ("exec", None), ("container", None)]
    assert fake.calls[-1] == ["container", "inspect", "mc-sealed-hand"]
    up = fake.calls[1]
    assert up[-4:] == ["-d", "--no-deps", "egress-guard", "mc-sealed-hand"]
    assert not any(c[0] == "stop" for c in fake.calls)


def test_start_stops_a_place_the_outside_check_refuses(tmp_path):
    mine = tmp_path / "bindings.json"
    mine.write_text("{}\n")
    fake = FakeDocker(config=_config_for("hand"), guard_file=mine)
    bad = _sealed_inspect("hand")
    bad["HostConfig"]["NetworkMode"] = "mission-control_default"
    fake.inspect_doc = lambda name: bad
    out = sealed_places.start(SimpleNamespace(slug="hand"), run=fake, bindings_path=mine, sleep=lambda _s: None)
    assert out["ok"] is False and out["step"] == "outside_check" and out["violations"]
    assert ["stop", "-t", "5", "mc-sealed-hand"] in fake.calls


@pytest.mark.asyncio
async def test_remove_takes_everything_back(auth_client, make_board, make_agent, fleet, docker):
    agent = await _provisioned(auth_client, make_board, make_agent)
    name = sw.sealed_service_name(agent.slug)
    docker.containers[name] = {"Running": True, "ExitCode": 0}
    docker.containers[GUARD] = {"Running": True, "ExitCode": 0}
    async with AsyncSession(test_engine, expire_on_commit=False) as s:
        steps = await sealed_places.remove(s, await s.get(Agent, agent.id))
    assert steps["ok"] and steps["container_removed"] and steps["guard_removed"] and steps["token_line_removed"]
    assert name not in docker.containers and GUARD not in docker.containers
    calls = docker.calls
    assert calls.index(["stop", "-t", "20", name]) < calls.index(["rm", "-f", "-v", name])
    text = fleet.compose.read_text()
    assert name not in text and "egress-guard" not in text
    assert not fleet.bindings.exists()
    assert _env(fleet.env) == {"MC_TOKEN_OTHER": "fleet-token-value"}
    assert ["volume", "rm", "-f", f"mc-egress-{agent.slug}", f"mc-sealed-{agent.slug}-omp"] in calls
    assert sealed_places.token_key(agent.slug) not in await _secret_keys()
    row = await _get(agent.id)
    assert row.provision_status == "local" and row.agent_token_hash is None
    # idempotent
    async with AsyncSession(test_engine, expire_on_commit=False) as s:
        again = await sealed_places.remove(s, await s.get(Agent, agent.id))
    assert again["ok"]


@pytest.mark.asyncio
async def test_remove_of_one_place_keeps_the_guard_for_the_other(auth_client, make_board, make_agent, fleet, docker):
    a = await _provisioned(auth_client, make_board, make_agent)
    b = await _provisioned(auth_client, make_board, make_agent)
    docker.containers[GUARD] = {"Running": True, "ExitCode": 0}
    async with AsyncSession(test_engine, expire_on_commit=False) as s:
        steps = await sealed_places.remove(s, await s.get(Agent, a.id))
    assert steps["ok"] and steps.get("guard_recreated") is True and "guard_removed" not in steps
    services = yaml.safe_load(fleet.compose.read_text())["services"]
    assert f"mc-sealed-{b.slug}" in services and f"mc-sealed-{a.slug}" not in services
    assert [x["workload"] for x in json.loads(fleet.bindings.read_text())["bindings"]] == [b.slug]
    assert sw.mc_token_env(b.slug) in _env(fleet.env)
    assert services[sw.GUARD_SERVICE]["environment"]["MC_EGRESS_BINDINGS_SHA256"] == hashlib.sha256(
        fleet.bindings.read_bytes()).hexdigest()


# ── through the socket proxy: only typed inspects get a "No such" answer ─────
# Live finding: the backend reaches docker through tecnativa/docker-socket-proxy
# (SWARM=0). An untyped ``docker inspect`` of a missing name walks every object
# type, ends on the swarm endpoints and gets 403 "Request forbidden by
# administrative rules" — so a place that did not exist read as "docker could
# not say" and could never be provisioned.


def test_a_missing_place_reads_gone_and_not_running_through_the_proxy():
    fake = FakeDocker()
    assert sealed_places.is_gone("mc-sealed-nobody", run=fake) is True
    assert sealed_places.running_state("nobody", run=fake) is False
    assert sealed_places.container_state("nobody", run=fake) is None
    assert all(c[:2] == ["container", "inspect"] for c in fake.calls), fake.calls


@pytest.mark.asyncio
async def test_provision_proceeds_through_the_proxy_when_no_place_exists(
        auth_client, make_board, make_agent, fleet, docker):
    agent = await _place(make_board, make_agent)
    resp = await auth_client.post(f"/api/v1/agents/{agent.id}/provision")
    assert resp.status_code == 200, resp.text
    assert (await _get(agent.id)).provision_status == "provisioned"
    asked = [c for c in docker.calls if "inspect" in c[:2]]
    assert asked and all(c[:2] == ["container", "inspect"] for c in asked), asked


def _refused(args):
    return _r(1, "", PROXY_403)


def test_a_refused_inspect_still_counts_as_unknown():
    # Fail closed: a 403 (or any answer that is not "No such") proves nothing.
    assert sealed_places.is_gone("mc-sealed-hand", run=_refused) is False
    assert sealed_places.running_state("hand", run=_refused) is None
    assert sealed_places.container_state("hand", run=_refused) is None


@pytest.mark.asyncio
async def test_provision_refuses_when_the_proxy_refuses_the_typed_inspect_too(
        auth_client, make_board, make_agent, fleet, monkeypatch):
    monkeypatch.setattr(sealed_places, "_docker", _refused)
    agent = await _place(make_board, make_agent)
    resp = await auth_client.post(f"/api/v1/agents/{agent.id}/provision")
    assert resp.status_code != 200
    assert sealed_places.UNKNOWN_PROBLEM in resp.text
    assert (await _get(agent.id)).provision_status != "provisioned"
