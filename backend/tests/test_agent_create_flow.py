"""One-click agent creation (Day-2 basics, 2026-07-03).

"Neuer Agent" used to end at provision_status='local' with no hint what was
missing: the create endpoint deliberately skipped provisioning for
cli-bridge, the schema default was the retired 'openclaw' runtime (a latent
CHECK-constraint 500 for API callers), and nothing surfaced whether the
host-side cli-bridge helper was even running.
"""
import uuid

import pytest
from sqlmodel import select

import app.routers.agents as agents_module
import app.routers.cli_terminal as cli_terminal
from tests.conftest import test_engine


# ── Schema default ───────────────────────────────────────────────────────────

def test_agent_create_schema_defaults_to_cli_bridge():
    # 'openclaw' is retired (ADR-039) and forbidden by a CHECK constraint —
    # an API caller omitting agent_runtime got a 500 instead of an agent.
    assert agents_module.AgentCreate(name="x").agent_runtime == "cli-bridge"


@pytest.mark.asyncio
async def test_create_agent_without_runtime_yields_cli_bridge(auth_client, monkeypatch):
    async def _noop(agent_id, raw_token):
        return None

    monkeypatch.setattr(agents_module, "_auto_provision_cli_bridge", _noop)
    resp = await auth_client.post("/api/v1/agents", json={"scopes": ["tasks:read"], "name": "Fresh Default"})
    assert resp.status_code == 201
    assert resp.json()["agent_runtime"] == "cli-bridge"


# ── LLM runtime binding at create time ───────────────────────────────────────

@pytest.mark.asyncio
async def test_create_agent_with_runtime_slug_binds_runtime(
    auth_client, async_session, monkeypatch
):
    # The create dialog can bind the LLM runtime directly — previously this
    # was only possible post-create on the detail page (hidden from noobs),
    # so fresh agents silently fell back to docker-compose env.
    from app.models.runtime import Runtime

    rt = Runtime(
        slug="create-flow-rt",
        display_name="Create Flow RT",
        runtime_type="lmstudio",
        endpoint="http://example.com/v1",
        model_identifier="test-model",
        enabled=True,
    )
    async_session.add(rt)
    await async_session.commit()
    await async_session.refresh(rt)

    async def _noop(agent_id, raw_token):
        return None

    monkeypatch.setattr(agents_module, "_auto_provision_cli_bridge", _noop)

    resp = await auth_client.post(
        "/api/v1/agents",
        json={"scopes": ["tasks:read"], "name": "Bound At Birth", "runtime_id": "create-flow-rt"},
    )
    assert resp.status_code == 201
    assert resp.json()["runtime_id"] == str(rt.id)


@pytest.mark.asyncio
async def test_create_agent_with_unknown_runtime_404s(auth_client, monkeypatch):
    async def _noop(agent_id, raw_token):
        return None

    monkeypatch.setattr(agents_module, "_auto_provision_cli_bridge", _noop)
    resp = await auth_client.post(
        "/api/v1/agents",
        json={"scopes": ["tasks:read"], "name": "Bad Binding", "runtime_id": "does-not-exist"},
    )
    assert resp.status_code == 404


# ── Auto-provision wiring ────────────────────────────────────────────────────

@pytest.mark.asyncio
async def test_create_cli_bridge_agent_schedules_auto_provision(auth_client, monkeypatch):
    calls: list[tuple[uuid.UUID, str]] = []

    async def _recorder(agent_id, raw_token):
        calls.append((agent_id, raw_token))

    monkeypatch.setattr(agents_module, "_auto_provision_cli_bridge", _recorder)

    resp = await auth_client.post(
        "/api/v1/agents", json={"scopes": ["tasks:read"], "name": "AutoProv", "agent_runtime": "cli-bridge"}
    )
    assert resp.status_code == 201
    body = resp.json()
    assert len(calls) == 1
    assert calls[0][0] == uuid.UUID(body["id"])
    # The token shown once in the UI must stay valid — auto-provision gets
    # the SAME raw token so it does not rotate it away seconds later.
    assert calls[0][1] == body["token"]


@pytest.mark.asyncio
async def test_create_manual_agent_does_not_auto_provision(auth_client, monkeypatch):
    calls = []

    async def _recorder(agent_id, raw_token):
        calls.append(agent_id)

    monkeypatch.setattr(agents_module, "_auto_provision_cli_bridge", _recorder)

    resp = await auth_client.post(
        "/api/v1/agents", json={"scopes": ["tasks:read"], "name": "Manual Guy", "agent_runtime": "manual"}
    )
    assert resp.status_code == 201
    assert calls == []


@pytest.mark.asyncio
async def test_create_host_agent_does_not_schedule_background_provisioning(
    auth_client, async_session, monkeypatch
):
    # Regression (2026-07-10): create_agent used to schedule
    # _provision_agent_background for host agents too, which hits the no-op
    # host stub and falsely flips provision_status -> "provisioned" (no files
    # staged), racing the wizard's explicit POST /provision call.
    # runtime_id is required for host agents (2026-07-10 E2E finding: without
    # it, /provision 400s and PATCH runtime_id is rejected — dead end).
    from app.models.runtime import Runtime

    rt = Runtime(
        slug="host-hopeful-rt",
        display_name="Host Hopeful RT",
        runtime_type="lmstudio",
        endpoint="http://example.com/v1",
        model_identifier="test-model",
        enabled=True,
    )
    async_session.add(rt)
    await async_session.commit()
    await async_session.refresh(rt)

    calls = []

    async def _recorder(agent_id):
        calls.append(agent_id)

    monkeypatch.setattr(agents_module, "_provision_agent_background", _recorder)

    resp = await auth_client.post(
        "/api/v1/agents",
        json={"scopes": ["tasks:read"], "name": "Host Hopeful", "agent_runtime": "host", "runtime_id": "host-hopeful-rt"},
    )
    assert resp.status_code == 201
    assert calls == []

    from app.models.agent import Agent
    agent_id = uuid.UUID(resp.json()["id"])
    refreshed = await async_session.get(Agent, agent_id)
    assert refreshed.provision_status == "local"


# ── Auto-provision behavior ──────────────────────────────────────────────────

@pytest.mark.asyncio
async def test_auto_provision_bridge_down_stays_local_with_actionable_event(
    make_agent, async_session, monkeypatch, fake_redis
):
    monkeypatch.setattr("app.database.engine", test_engine)
    monkeypatch.setattr(cli_terminal, "_bridge_get", lambda path: None)

    # emit_event → sse.broadcast fetches Redis directly (not via Depends).
    import app.services.sse as sse_mod

    async def _fake_get_redis():
        return fake_redis

    monkeypatch.setattr(sse_mod, "get_redis", _fake_get_redis)

    agent = await make_agent("Bridgeless", provision_status="local")
    await agents_module._auto_provision_cli_bridge(agent.id, "tok-123")

    from app.models.agent import Agent
    refreshed = await async_session.get(Agent, agent.id)
    assert refreshed.provision_status == "local"

    from app.models.activity import ActivityEvent
    events = (await async_session.exec(select(ActivityEvent))).all()
    failed = [e for e in events if e.event_type == "agent.provision_failed"]
    assert failed, "expected an agent.provision_failed activity event"
    # The message must tell a noob WHAT to start and WHERE to read on.
    assert "cli-bridge" in failed[-1].title
    assert "first-agent" in failed[-1].title


@pytest.mark.asyncio
async def test_auto_provision_bridge_up_runs_full_chain(
    make_agent, monkeypatch
):
    monkeypatch.setattr("app.database.engine", test_engine)
    monkeypatch.setattr(cli_terminal, "_bridge_get", lambda path: {"ok": True})

    chain: list[str] = []
    models: list[str] = []

    async def _fake_provision_cli(agent_id, payload, session, current_user):
        chain.append(f"bridge:{payload.mc_token}")
        models.append(payload.model)
        return {"provision_status": "provisioned", "bridge_result": {"ok": True}}

    async def _fake_background(agent_id):
        chain.append("container")

    monkeypatch.setattr(cli_terminal, "provision_cli_agent", _fake_provision_cli)
    monkeypatch.setattr(
        "app.services.provisioning.provision_agent_background", _fake_background
    )

    # The provisioning payload's model is resolved from the runtime binding
    # (model sanitation 2026-07-25) — an unbound agent is refused, see
    # test_auto_provision_without_resolvable_model_aborts below.
    from app.models.runtime import Runtime
    from sqlmodel.ext.asyncio.session import AsyncSession as _AS

    async with _AS(test_engine, expire_on_commit=False) as s:
        rt = Runtime(slug="auto-prov-rt", display_name="Auto Prov RT",
                     runtime_type="lmstudio", endpoint="http://example.com/v1",
                     model_identifier="test-model-1", enabled=True)
        s.add(rt)
        await s.commit()
        await s.refresh(rt)

    agent = await make_agent("Bridged", provision_status="local", runtime_id=rt.id)
    await agents_module._auto_provision_cli_bridge(agent.id, "tok-456")

    # Order matters: first the host helper renders ~/.mc/agents/<slug>/,
    # then the container half (compose + file sync + start).
    assert chain == ["bridge:tok-456", "container"]
    assert models == ["test-model-1"]


@pytest.mark.asyncio
async def test_auto_provision_without_resolvable_model_aborts(make_agent, monkeypatch):
    """No runtime binding → no model → do NOT guess one, abort and report.

    Before model sanitation this path shipped a hardcoded
    "nvidia/nemotron-3-super" into the bridge payload, silently pinning a
    brand-new agent to a model nobody chose.
    """
    monkeypatch.setattr("app.database.engine", test_engine)
    monkeypatch.setattr(cli_terminal, "_bridge_get", lambda path: {"ok": True})

    called: list[str] = []

    async def _fake_provision_cli(agent_id, payload, session, current_user):
        called.append("bridge")
        return {}

    monkeypatch.setattr(cli_terminal, "provision_cli_agent", _fake_provision_cli)

    agent = await make_agent("Unbound", provision_status="local")
    await agents_module._auto_provision_cli_bridge(agent.id, "tok-000")

    assert called == []


@pytest.mark.asyncio
async def test_auto_provision_never_raises(monkeypatch):
    # Best-effort background task: infra errors (DB down, bridge probe
    # exploding) must be logged, never crash the create request/worker.
    def _boom(path):
        raise RuntimeError("bridge probe exploded")

    monkeypatch.setattr(cli_terminal, "_bridge_get", _boom)
    # No engine patch on purpose — even an unreachable DB must not raise.
    await agents_module._auto_provision_cli_bridge(uuid.uuid4(), "tok-789")


# ── Token reuse in provision_cli_agent ───────────────────────────────────────

@pytest.mark.asyncio
async def test_provision_cli_agent_reuses_supplied_token(
    make_agent, async_session, monkeypatch
):
    captured: dict = {}

    def _fake_post(path, body, timeout=5):
        captured["path"] = path
        captured["body"] = body
        return {"ok": True}

    async def _fake_sync(session, agent):
        return {}

    monkeypatch.setattr(cli_terminal, "_bridge_post", _fake_post)
    monkeypatch.setattr(
        "app.services.docker_agent_sync.sync_docker_agent_files", _fake_sync
    )

    agent = await make_agent("Token Keeper", agent_token_hash="orig-hash")
    # Explicit model in the payload still wins over the runtime binding.
    payload = cli_terminal.CliProvisionPayload(
        mc_token="keep-me-token", model="test-model-1"
    )
    result = await cli_terminal.provision_cli_agent(
        agent.id, payload, async_session, None
    )

    # Supplied token is used verbatim — no rotation.
    assert captured["body"]["mc_agent_token"] == "keep-me-token"
    assert result["token"] == "keep-me-token"

    from app.models.agent import Agent
    refreshed = await async_session.get(Agent, agent.id)
    assert refreshed.agent_token_hash == "orig-hash"


@pytest.mark.asyncio
async def test_provision_cli_agent_400s_without_resolvable_model(
    make_agent, async_session, monkeypatch
):
    """Unbound agent + no payload model → 400, and NO side effects.

    The check runs before token rotation / provision_status writes, so a
    refused provision cannot leave the row stuck on "provisioning".
    """
    from fastapi import HTTPException

    posted: list = []
    monkeypatch.setattr(
        cli_terminal, "_bridge_post", lambda *a, **k: posted.append(a) or {"ok": True}
    )

    agent = await make_agent("No Runtime", agent_token_hash="orig-hash",
                             provision_status="local")
    with pytest.raises(HTTPException) as exc:
        await cli_terminal.provision_cli_agent(agent.id, None, async_session, None)

    assert exc.value.status_code == 400
    assert posted == []
    from app.models.agent import Agent
    refreshed = await async_session.get(Agent, agent.id)
    assert refreshed.provision_status == "local"
    assert refreshed.agent_token_hash == "orig-hash"


# ── Bridge health endpoint ───────────────────────────────────────────────────

@pytest.mark.asyncio
async def test_bridge_health_endpoint_up(auth_client, monkeypatch):
    monkeypatch.setattr(cli_terminal, "_bridge_get", lambda path: {"ok": True})
    resp = await auth_client.get("/api/v1/cli-bridge/health")
    assert resp.status_code == 200
    assert resp.json()["reachable"] is True


@pytest.mark.asyncio
async def test_bridge_health_endpoint_down(auth_client, monkeypatch):
    monkeypatch.setattr(cli_terminal, "_bridge_get", lambda path: None)
    resp = await auth_client.get("/api/v1/cli-bridge/health")
    assert resp.status_code == 200
    body = resp.json()
    assert body["reachable"] is False
    # The UI needs the URL to tell the operator what exactly to start.
    assert "18792" in body["bridge_url"]
