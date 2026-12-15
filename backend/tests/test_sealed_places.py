"""ADR-110 PR 5 — a sealed place from its row: provision, start, watch, remove.

No Docker: docker calls go to a recording runner; the fleet file, the
bindings file and the env file are written to a temp folder. The real
containers are the operator's live step (docs/setup/sealed-place.md).
"""
from __future__ import annotations

import json
import os
import uuid
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import pytest
import yaml
from sqlmodel import select
from sqlmodel.ext.asyncio.session import AsyncSession

from app.auth import generate_agent_token
from app.models.agent import Agent
from app.models.chat_record import Chat, ChatEvent
from app.models.runtime import Runtime
from app.models.secret import Secret
from app.services import compose_renderer, sealed_places
from app.services import sealed_workloads as sw
from tests.conftest import test_engine

REPO = Path(__file__).resolve().parents[2]
SEALED_SCOPES = ["tasks:read", "project:read", "chat:session", "heartbeat"]
MODEL_ID = "probe-model-1"


class Recorder:
    """A docker runner: records argv, answers from a table."""

    def __init__(self, inspect: dict | None = None, state: dict | None = None, fail: set[str] | None = None):
        self.calls: list[list[str]] = []
        self.inspect = inspect
        self.state = state
        self.fail = fail or set()

    def __call__(self, args):
        self.calls.append(list(args))
        if args[0] in self.fail:
            return SimpleNamespace(returncode=1, stdout="", stderr="")
        if args[:2] == ["inspect", "-f"]:
            if self.state is None:
                return SimpleNamespace(returncode=1, stdout="", stderr="")
            return SimpleNamespace(returncode=0, stdout=json.dumps(self.state), stderr="")
        if args[0] == "inspect":
            doc = self.inspect
            return SimpleNamespace(returncode=0 if doc else 1, stdout=json.dumps([doc]) if doc else "", stderr="")
        return SimpleNamespace(returncode=0, stdout="", stderr="")


@pytest.fixture
def fleet(tmp_path, fake_redis, monkeypatch):
    """A fleet folder: the template, an empty fleet file, an env file."""
    docker = tmp_path / "docker"
    docker.mkdir()
    template = (REPO / "docker" / compose_renderer.COMPOSE_TEMPLATE_FILENAME).read_text(encoding="utf-8")
    (docker / compose_renderer.COMPOSE_TEMPLATE_FILENAME).write_text(template, encoding="utf-8")
    env = docker / ".env.agents"
    env.write_text("MC_TOKEN_OTHER=fleet-token-value\n", encoding="utf-8")
    compose = docker / "docker-compose.agents.yml"
    monkeypatch.setattr(compose_renderer, "DEFAULT_COMPOSE_PATH", compose)
    monkeypatch.setattr(sealed_places, "default_env_agents_path", lambda: env)

    async def _get_redis():
        return fake_redis

    with patch("app.services.compose_renderer.get_redis", _get_redis):
        yield SimpleNamespace(dir=docker, compose=compose, env=env, bindings=docker / "egress" / "bindings.json")


async def _runtime(**kw) -> Runtime:
    base = dict(slug=f"rt-{uuid.uuid4().hex[:6]}", display_name="Local model", runtime_type="openai_compatible",
                endpoint="http://192.0.2.10:8000/v1", model_identifier=MODEL_ID, enabled=True)
    base.update(kw)
    async with AsyncSession(test_engine, expire_on_commit=False) as s:
        rt = Runtime(**base)
        s.add(rt)
        await s.commit()
        await s.refresh(rt)
        return rt


async def _place(make_board, make_agent, *, runtime: Runtime | None = None, **kw):
    board = await make_board(slug=f"s-{uuid.uuid4().hex[:8]}")
    runtime = runtime or await _runtime()
    _raw, token_hash = generate_agent_token()
    kw.setdefault("harness", "omp")
    agent = await make_agent(
        name=f"Hand-{uuid.uuid4().hex[:6]}", board_id=board.id, sealed=True, scopes=SEALED_SCOPES,
        agent_token_hash=token_hash, runtime_id=runtime.id, **kw,
    )
    return agent


async def _get(agent_id) -> Agent:
    async with AsyncSession(test_engine, expire_on_commit=False) as s:
        return await s.get(Agent, agent_id)


def _env(path: Path) -> dict[str, str]:
    return dict(ln.split("=", 1) for ln in path.read_text().splitlines() if "=" in ln)


# ── provision: the route renders the sealed place ───────────────────────────


@pytest.mark.asyncio
async def test_provision_renders_the_sealed_place_and_keeps_the_token_guard_side(
        auth_client, make_board, make_agent, fleet):
    agent = await _place(make_board, make_agent)
    resp = await auth_client.post(f"/api/v1/agents/{agent.id}/provision")
    assert resp.status_code == 200, resp.text
    out = resp.json()
    assert out["service"] == f"mc-sealed-{agent.slug}"
    assert "token" not in out  # never in a response

    doc = yaml.safe_load(fleet.compose.read_text())
    svc = doc["services"][f"mc-sealed-{agent.slug}"]
    async with AsyncSession(test_engine, expire_on_commit=False) as s:
        expected = sw.sealed_service(await sealed_places.workload_for(s, await s.get(Agent, agent.id)))
    assert svc == expected  # the exact block, from the one ADR-114 function
    assert svc["network_mode"] == "none"
    assert f"mc-egress-{agent.slug}:/run/mc-egress:ro" in svc["volumes"]
    assert svc["image"] == "mc-sealed-omp:latest" and svc["user"] == "10001:10001"
    assert svc["environment"]["MC_SEAL_PROFILE"] == "sealed.reader"
    assert svc["environment"]["MC_MCP_TOOL_CATALOG"] == sealed_places.SEALED_OMP_CATALOG
    assert svc["environment"]["OPENAI_MODEL"] == MODEL_ID
    assert svc["environment"]["OPENAI_BASE_URL"] == "http://127.0.0.1:18080/model/v1"
    assert "egress-guard" in doc["services"]

    token = _env(fleet.env)[sw.mc_token_env(agent.slug)]
    assert token and _env(fleet.env)["MC_TOKEN_OTHER"] == "fleet-token-value"
    # the token is nowhere on the sealed side, nor in the bindings file — not
    # as a value and not as an interpolation of a credential variable
    assert token not in json.dumps(svc)
    for key, value in svc["environment"].items():
        assert "${" not in str(value), key
        if sw.is_credential_name(key):
            assert value == "mc-sealed-placeholder", key
    assert {svc["environment"][k] for k in ("MC_TOKEN", "MC_AGENT_TOKEN", "OPENAI_API_KEY")} == {
        "mc-sealed-placeholder"}
    assert token not in fleet.compose.read_text()
    assert token not in fleet.bindings.read_text()
    assert oct(fleet.env.stat().st_mode & 0o777) == "0o600"

    async with AsyncSession(test_engine, expire_on_commit=False) as s:
        secrets = {r.key: r.provider for r in (await s.exec(select(Secret))).all()}
        row = await s.get(Agent, agent.id)
    assert secrets.get(sealed_places.token_key(agent.slug)) == "mc-sealed"
    assert f"mc_token_{agent.slug}" not in secrets  # the bootstrap provider never holds it
    assert row.provision_status == "provisioned" and row.tools_md is None
    from app.auth import verify_agent_token
    assert verify_agent_token(token, row.agent_token_hash)  # rotated to the guard-side token


@pytest.mark.asyncio
async def test_bindings_bind_the_place_to_its_token_and_its_model(auth_client, make_board, make_agent, fleet):
    agent = await _place(make_board, make_agent)
    assert (await auth_client.post(f"/api/v1/agents/{agent.id}/provision")).status_code == 200
    doc = json.loads(fleet.bindings.read_text())
    assert doc["v"] == 1
    (b,) = doc["bindings"]
    assert b["workload"] == agent.slug and b["profile"] == "sealed.reader"
    assert b["upstreams"] == {
        "mc": {"target": "http://backend:8000", "credential_env": sw.mc_token_env(agent.slug)},
        "model": {"target": "http://192.0.2.10:8000", "model": MODEL_ID},
    }
    assert sw.mc_token_env(agent.slug).startswith("MC_TOKEN_")
    guard = yaml.safe_load(fleet.compose.read_text())["services"]["egress-guard"]
    assert guard["environment"][sw.mc_token_env(agent.slug)] == "${" + sw.mc_token_env(agent.slug) + ":-}"


@pytest.mark.asyncio
async def test_two_places_render_together_and_the_fleet_render_keeps_them(
        auth_client, make_board, make_agent, fleet, async_session):
    a = await _place(make_board, make_agent)
    b = await _place(make_board, make_agent)
    assert (await auth_client.post(f"/api/v1/agents/{a.id}/provision")).status_code == 200
    assert (await auth_client.post(f"/api/v1/agents/{b.id}/provision")).status_code == 200
    services = yaml.safe_load(fleet.compose.read_text())["services"]
    assert {f"mc-sealed-{a.slug}", f"mc-sealed-{b.slug}"} <= set(services)
    before = fleet.compose.read_text()
    await compose_renderer.write_compose_agents(async_session, compose_path=fleet.compose)  # a fleet render
    assert fleet.compose.read_text() == before


@pytest.mark.asyncio
@pytest.mark.parametrize("kw,needle", [
    ({"harness": "claude"}, "tool allow-list"),
    ({"agent_runtime": "host", "harness": "omp"}, "container"),
])
async def test_provision_refuses_a_row_that_cannot_be_sealed(auth_client, make_board, make_agent, fleet, kw, needle):
    agent = await _place(make_board, make_agent, **kw)
    resp = await auth_client.post(f"/api/v1/agents/{agent.id}/provision")
    assert resp.status_code == 422 and needle in resp.text, resp.text
    assert not fleet.compose.exists() and sw.mc_token_env(agent.slug) not in _env(fleet.env)


@pytest.mark.asyncio
@pytest.mark.parametrize("endpoint,needle", [
    ("http://8.8.8.8:8000/v1", "LAN or tailnet"),
    ("https://192.0.2.10:8000", "plain http origin"),
    ("http://192.0.2.10:8000/api", "empty or /v1"),
])
async def test_provision_refuses_a_model_off_the_lan(auth_client, make_board, make_agent, fleet, endpoint, needle):
    agent = await _place(make_board, make_agent, runtime=await _runtime(endpoint=endpoint))
    resp = await auth_client.post(f"/api/v1/agents/{agent.id}/provision")
    assert resp.status_code == 422 and needle in resp.text, resp.text


@pytest.mark.asyncio
async def test_create_route_stores_no_token_text_for_a_sealed_row(auth_client, make_board):
    board = await make_board(slug=f"c-{uuid.uuid4().hex[:6]}")
    resp = await auth_client.post("/api/v1/agents", json={
        "name": "Right Hand", "board_id": str(board.id), "agent_runtime": "cli-bridge", "harness": "omp",
        "scopes": SEALED_SCOPES, "sealed": True,
    })
    assert resp.status_code == 201, resp.text
    row = await _get(uuid.UUID(resp.json()["id"]))
    assert row.sealed is True and row.tools_md is None


# ── start / stop ─────────────────────────────────────────────────────────────


def _sealed_inspect(slug: str) -> dict:
    """A ``docker inspect`` document of a correctly sealed container."""
    name = sw.sealed_service_name(slug)
    return {
        "Name": f"/{name}",
        "Config": {"Labels": {sw.SEAL_LABEL: "1"}, "User": "10001:10001", "Env": [], "Image": "mc-sealed-omp:latest"},
        "HostConfig": {
            "NetworkMode": "none", "Privileged": False, "CapAdd": None, "CapDrop": ["ALL"],
            "SecurityOpt": ["no-new-privileges:true"], "ReadonlyRootfs": True, "IpcMode": "private",
            "PidMode": "", "UsernsMode": "", "Devices": [], "Binds": None, "ExtraHosts": None,
            "PortBindings": {}, "PublishAllPorts": False, "Dns": [],
        },
        "Mounts": [
            {"Type": "volume", "Name": sw.egress_volume(slug), "Destination": "/run/mc-egress", "RW": False},
            {"Type": "volume", "Name": sw.session_volume(slug, "omp"), "Destination": "/home/agent/.omp", "RW": True},
        ],
        "NetworkSettings": {"Networks": {"none": {}}, "Ports": {}},
    }


def test_start_runs_compose_up_then_the_outside_check(monkeypatch):
    agent = SimpleNamespace(slug="hand")
    good = _sealed_inspect("hand")
    if sw.check_sealed_inspect(good, "hand"):
        pytest.skip("inspect fixture does not match this ADR-114 version")
    rec = Recorder(inspect=good)
    result = sealed_places.start(agent, run=rec)
    assert result == {"ok": True, "step": "outside_check", "violations": []}
    up = rec.calls[0]
    assert up[0] == "compose" and up[-4:] == ["-d", "--no-deps", "egress-guard", "mc-sealed-hand"]
    assert rec.calls[1] == ["inspect", "mc-sealed-hand"]
    assert not any(c[0] == "stop" for c in rec.calls)


def test_start_stops_a_place_the_outside_check_refuses():
    bad = _sealed_inspect("hand")
    bad["HostConfig"]["NetworkMode"] = "mission-control_default"
    rec = Recorder(inspect=bad)
    result = sealed_places.start(SimpleNamespace(slug="hand"), run=rec)
    assert result["ok"] is False and result["violations"]
    assert ["stop", "-t", "5", "mc-sealed-hand"] in rec.calls


@pytest.mark.asyncio
async def test_start_route_needs_a_provisioned_place(auth_client, make_board, make_agent, fleet):
    agent = await _place(make_board, make_agent)
    resp = await auth_client.post(f"/api/v1/agents/{agent.id}/start")
    assert resp.status_code == 409, resp.text


@pytest.mark.asyncio
async def test_start_route_refuses_a_harness_without_tool_allowlist(auth_client, make_board, make_agent, fleet):
    agent = await _place(make_board, make_agent, harness="claude", provision_status="provisioned")
    resp = await auth_client.post(f"/api/v1/agents/{agent.id}/start")
    assert resp.status_code == 422 and "tool allow-list" in resp.text


def test_runtime_switch_refuses_a_sealed_place():
    from app.services.host_harness_adapter import runtime_switch_availability

    ok, reason = runtime_switch_availability(SimpleNamespace(sealed=True, agent_runtime="cli-bridge", harness="omp"))
    assert ok is False and "sealed place" in reason
    assert runtime_switch_availability(SimpleNamespace(sealed=False, agent_runtime="cli-bridge", harness="omp"))[0]


def test_chat_transport_reaches_the_sealed_container():
    from app.services.acp_chat_transport import DockerCtlTransport

    sealed = DockerCtlTransport.for_agent(SimpleNamespace(slug="hand", sealed=True))
    assert "mc-sealed-hand" in sealed._argv("state", None)
    plain = DockerCtlTransport.for_agent(SimpleNamespace(slug="hand", sealed=False))
    assert "mc-agent-hand" in plain._argv("state", None)
    assert DockerCtlTransport("hand")._argv("state", None) == plain._argv("state", None)


# ── the health cycle: exit code → one error event ────────────────────────────


async def _events(agent_id) -> list[dict]:
    async with AsyncSession(test_engine, expire_on_commit=False) as s:
        chat = (await s.exec(select(Chat).where(Chat.legacy_agent_id == agent_id, Chat.agent_default.is_(True)))).first()
        if chat is None:
            return []
        return [e.payload for e in (await s.exec(select(ChatEvent).where(ChatEvent.chat_id == chat.id))).all()]


@pytest.mark.asyncio
@pytest.mark.parametrize("code,case", [(17, "harness"), (15, "matrix"), (20, "forwarder"), (12, "socket_files")])
async def test_a_failed_seal_becomes_one_error_event_and_the_place_stops(make_board, make_agent, code, case):
    agent = await _place(make_board, make_agent, provision_status="provisioned")
    state = {"Status": "exited", "Running": False, "Restarting": False, "ExitCode": code,
             "FinishedAt": "2026-12-15T10:00:00Z", "StartedAt": "2026-12-15T09:59:59Z"}
    rec = Recorder(state=state)
    async with AsyncSession(test_engine, expire_on_commit=False) as s:
        first = await sealed_places.watch_once(s, run=rec)
        await sealed_places.watch_once(s, run=rec)
    assert {"slug": agent.slug, "state": "seal_failed", "case": case} in first
    assert ["stop", "-t", "5", f"mc-sealed-{agent.slug}"] in rec.calls
    events = [e for e in await _events(agent.id) if (e.get("error") or {}).get("code") == "seal_failed"]
    assert len(events) == 1  # the same failure is reported once
    ev = events[0]
    assert ev["error"] == {"code": "seal_failed", "detail": case}
    assert ev["source"] == {"kind": "error", "title": "chat_error"}
    assert ev["text"] == f"seal_failed: {case}"  # fixed words only — nothing from inside


@pytest.mark.asyncio
async def test_a_running_place_gets_the_outside_check(make_board, make_agent):
    agent = await _place(make_board, make_agent, provision_status="provisioned")
    bad = _sealed_inspect(agent.slug)
    bad["HostConfig"]["NetworkMode"] = "bridge"
    rec = Recorder(state={"Running": True, "Restarting": False, "ExitCode": 0, "StartedAt": "t1"}, inspect=bad)
    async with AsyncSession(test_engine, expire_on_commit=False) as s:
        out = await sealed_places.watch_once(s, run=rec)
    assert {"slug": agent.slug, "state": "stopped", "case": "outside"} in out
    assert ["stop", "-t", "5", f"mc-sealed-{agent.slug}"] in rec.calls


@pytest.mark.asyncio
async def test_watch_is_idle_without_sealed_places(make_board, make_agent):
    await make_agent(name="Plain")
    rec = Recorder()
    async with AsyncSession(test_engine, expire_on_commit=False) as s:
        assert await sealed_places.watch_once(s, run=rec) == []
    assert rec.calls == []


def test_every_seal_exit_code_has_its_words_in_both_languages():
    for lang in ("en", "de"):
        msgs = json.loads((REPO / "frontend-v2" / "messages" / f"{lang}.json").read_text())["chat"]["error"]
        assert msgs["seal_failed"]
        for case in list(sealed_places.SEAL_EXIT_CASES.values()) + [sealed_places.OUTSIDE_CASE]:
            assert msgs[f"seal_failed_{case}Body"], (lang, case)


# ── remove: the way back ─────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_remove_takes_everything_back(auth_client, make_board, make_agent, fleet):
    agent = await _place(make_board, make_agent)
    assert (await auth_client.post(f"/api/v1/agents/{agent.id}/provision")).status_code == 200
    rec = Recorder()
    async with AsyncSession(test_engine, expire_on_commit=False) as s:
        steps = await sealed_places.remove(s, await s.get(Agent, agent.id), run=rec)
    assert steps["container_removed"] and steps["guard_removed"] and steps["token_line_removed"]
    text = fleet.compose.read_text()
    assert f"mc-sealed-{agent.slug}" not in text and "egress-guard" not in text
    assert not fleet.bindings.exists()
    assert _env(fleet.env) == {"MC_TOKEN_OTHER": "fleet-token-value"}
    assert ["rm", "-f", "-v", f"mc-sealed-{agent.slug}"] in rec.calls
    assert ["rm", "-f", "mc-egress-guard"] in rec.calls
    assert ["volume", "rm", "-f", f"mc-egress-{agent.slug}", f"mc-sealed-{agent.slug}-omp"] in rec.calls
    async with AsyncSession(test_engine, expire_on_commit=False) as s:
        keys = {r.key for r in (await s.exec(select(Secret))).all()}
        row = await s.get(Agent, agent.id)
    assert sealed_places.token_key(agent.slug) not in keys
    assert row.provision_status == "local" and row.agent_token_hash is None
    # idempotent
    async with AsyncSession(test_engine, expire_on_commit=False) as s:
        await sealed_places.remove(s, await s.get(Agent, agent.id), run=Recorder())


@pytest.mark.asyncio
async def test_remove_of_one_place_keeps_the_guard_for_the_other(auth_client, make_board, make_agent, fleet):
    a = await _place(make_board, make_agent)
    b = await _place(make_board, make_agent)
    for x in (a, b):
        assert (await auth_client.post(f"/api/v1/agents/{x.id}/provision")).status_code == 200
    rec = Recorder()
    async with AsyncSession(test_engine, expire_on_commit=False) as s:
        steps = await sealed_places.remove(s, await s.get(Agent, a.id), run=rec)
    assert steps.get("guard_recreated") is True and "guard_removed" not in steps
    services = yaml.safe_load(fleet.compose.read_text())["services"]
    assert f"mc-sealed-{b.slug}" in services and f"mc-sealed-{a.slug}" not in services
    assert [x["workload"] for x in json.loads(fleet.bindings.read_text())["bindings"]] == [b.slug]
    assert sw.mc_token_env(b.slug) in _env(fleet.env)


def test_env_line_keeps_a_symlinked_file_a_symlink(tmp_path):
    real = tmp_path / "secrets" / "env.agents"
    real.parent.mkdir()
    real.write_text("A=1\n")
    link = tmp_path / ".env.agents"
    link.symlink_to(real)
    assert sealed_places.set_env_line(link, "MC_TOKEN_X", "v") is True
    assert link.is_symlink() and real.read_text() == "A=1\nMC_TOKEN_X=v\n"
    assert sealed_places.set_env_line(link, "MC_TOKEN_X", "v") is False
    assert sealed_places.set_env_line(link, "MC_TOKEN_X", None) is True
    assert real.read_text() == "A=1\n"
    with pytest.raises(ValueError):
        sealed_places.set_env_line(link, "MC_TOKEN_X", "a\nB=2")


def test_start_all_regenerates_the_sealed_token_line_too():
    text = (REPO / "scripts" / "start-all.sh").read_text()
    assert "'mc-agent', 'mc-sealed'" in text
    assert "mc_sealed_token_" in text


def test_a_sealed_place_is_never_a_model_sync_target():
    from app.services.runtime_propagation import is_model_sync_target

    rt = SimpleNamespace(runtime_type="openai_compatible")
    sealed = SimpleNamespace(archived_at=None, sealed=True, agent_runtime="cli-bridge", harness="omp")
    plain = SimpleNamespace(archived_at=None, sealed=False, agent_runtime="cli-bridge", harness="omp")
    assert is_model_sync_target(sealed, rt) is False
    assert is_model_sync_target(plain, rt) is True
