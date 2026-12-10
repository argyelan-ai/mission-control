"""GET /api/v1/capabilities — skills, CLI plugins and MCP servers in one shape.

The harnesses used below are picked from ``HARNESS_CAPABILITIES`` by their
capability flags, never by name, so the test follows the harness layer.
"""
import json
from pathlib import Path

import pytest

from app.services import capabilities
from app.services.harness_compat import HARNESS_CAPABILITIES


def _harness_where(**flags) -> str:
    for name, caps in HARNESS_CAPABILITIES.items():
        if all(getattr(caps, k) == v for k, v in flags.items()):
            return name
    pytest.skip(f"no harness with {flags}")


@pytest.fixture
def library(monkeypatch, tmp_path):
    """A fake host home with one skill, one plugin and one MCP server."""
    home = tmp_path / "home"
    skills = home / ".mc" / "skills"
    (skills / "pdf-tools").mkdir(parents=True)
    (skills / "pdf-tools" / "SKILL.md").write_text(
        "---\nname: pdf-tools\ndescription: Read and fill PDF forms\n---\nbody\n"
    )
    (skills / "no-skill-md").mkdir()  # not a skill: no SKILL.md
    plugins = home / ".mc" / "plugins"
    plugins.mkdir(parents=True)
    (plugins / "installed_plugins.json").write_text(json.dumps({
        "version": 2,
        "plugins": {"design-kit@market-a": [{"version": "1.2.0"}]},
    }))
    mcp = tmp_path / "mcp"
    (mcp / "files").mkdir(parents=True)
    (mcp / "files" / "manifest.json").write_text(json.dumps({
        "name": "files", "transport": "stdio", "command": "node",
        "description": "File access", "source": "npm:files-server",
        "installed_version": "0.4.1",
    }))
    monkeypatch.setenv("HOME_HOST", str(home))
    # The old /skills route also reads the process's own home: point it at
    # the same library so the duplicate case is real.
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("MC_MCP_REGISTRY_DIR", str(mcp))
    return home


async def _agent(session, name, **fields):
    from app.models.agent import Agent
    from app.models.board import Board

    board = Board(name=f"b-{name}", slug=f"b-{name}")
    session.add(board)
    await session.commit()
    await session.refresh(board)
    agent = Agent(name=name, role="R", scopes=[], board_id=board.id, **fields)
    session.add(agent)
    await session.commit()
    await session.refresh(agent)
    return agent


def _cap(body, kind, name):
    hits = [c for c in body["capabilities"] if c["kind"] == kind and c["name"] == name]
    assert len(hits) == 1, f"{kind}/{name} listed {len(hits)}x"
    return hits[0]


def _for(cap, agent):
    rows = [a for a in cap["agents"] if a["agent_id"] == str(agent.id)]
    assert len(rows) == 1
    return rows[0]


@pytest.mark.asyncio
async def test_lists_all_three_kinds_in_one_shape(auth_client, library):
    resp = await auth_client.get("/api/v1/capabilities")
    assert resp.status_code == 200
    body = resp.json()
    assert [k["id"] for k in body["kinds"]][:3] == ["skill", "plugin", "mcp"]

    skill = _cap(body, "skill", "pdf-tools")
    assert skill["description"] == "Read and fill PDF forms"
    # Skill source/version stay "library"/None in this stage on purpose.
    assert skill["source"] == "library"
    assert skill["version"] is None
    assert skill["state"] == "ok"
    assert skill["runs_code"] is False

    plugin = _cap(body, "plugin", "design-kit@market-a")
    assert plugin["display_name"] == "design-kit"
    assert plugin["source"] == "market-a"
    assert plugin["version"] == "1.2.0"
    assert plugin["runs_code"] is True

    mcp = _cap(body, "mcp", "files")
    assert mcp["version"] == "0.4.1"
    assert mcp["source"] == "npm:files-server"
    assert mcp["runs_code"] is True

    assert {k["id"]: k["runs_code"] for k in body["kinds"][:3]} == {
        "skill": False, "plugin": True, "mcp": True}

    keys = {"kind", "name", "display_name", "description", "source",
            "version", "state", "runs_code", "agents"}
    assert all(set(c) == keys for c in body["capabilities"])
    assert body["total"] == len(body["capabilities"]) == 3


@pytest.mark.asyncio
async def test_a_skill_seen_by_both_old_readers_is_listed_once(auth_client, library):
    old = (await auth_client.get("/api/v1/skills")).json()["skills"]
    matrix = (await auth_client.get("/api/v1/plugins/custom-skills")).json()["skills"]
    assert any(s.get("key", s["name"]) == "pdf-tools" for s in old)
    assert any(s["name"] == "pdf-tools" for s in matrix)

    body = (await auth_client.get("/api/v1/capabilities")).json()
    assert [c["name"] for c in body["capabilities"] if c["kind"] == "skill"] == ["pdf-tools"]


@pytest.mark.asyncio
async def test_enabled_follows_each_allowlist(auth_client, async_session, library):
    full = _harness_where(cli_plugins=True, cli_skills=True)
    everything = await _agent(async_session, "all-of-it", harness=full)  # None = all
    picky = await _agent(
        async_session, "picky", harness=full,
        cli_skills=["pdf-tools"], cli_plugins=[], mcp_servers=["other"],
    )

    body = (await auth_client.get("/api/v1/capabilities")).json()
    skill = _cap(body, "skill", "pdf-tools")
    plugin = _cap(body, "plugin", "design-kit@market-a")
    mcp = _cap(body, "mcp", "files")

    for cap in (skill, plugin, mcp):
        row = _for(cap, everything)
        assert row["enabled"] is True and row["via_all"] is True

    assert _for(skill, picky)["enabled"] is True
    assert _for(skill, picky)["via_all"] is False
    assert _for(plugin, picky)["enabled"] is False
    assert _for(mcp, picky)["enabled"] is False


@pytest.mark.asyncio
async def test_takes_effect_comes_from_the_harness_capabilities(auth_client, async_session, library):
    skills_only = _harness_where(cli_plugins=False, cli_skills=True)
    nothing = _harness_where(cli_plugins=False, cli_skills=False, host_native_launcher=False)
    native = _harness_where(host_native_launcher=True)

    a_skills = await _agent(async_session, "skills-only", harness=skills_only)
    a_none = await _agent(async_session, "loads-nothing", harness=nothing)
    a_host = await _agent(async_session, "on-host", harness=native, agent_runtime="host")
    a_other = await _agent(async_session, "manual", harness=native, agent_runtime="manual")

    body = (await auth_client.get("/api/v1/capabilities")).json()
    skill = _cap(body, "skill", "pdf-tools")
    plugin = _cap(body, "plugin", "design-kit@market-a")
    mcp = _cap(body, "mcp", "files")

    assert _for(skill, a_skills)["takes_effect"] is True
    assert _for(skill, a_skills)["reason"] is None
    assert _for(plugin, a_skills)["takes_effect"] is False
    assert _for(plugin, a_skills)["reason"] == "harness_does_not_load"
    assert _for(mcp, a_skills)["reason"] == "harness_does_not_load"

    assert _for(skill, a_none)["reason"] == "harness_does_not_load"

    # Host agents: only skills are written, and only for a native launcher.
    assert _for(skill, a_host)["takes_effect"] is True
    assert _for(plugin, a_host)["reason"] == "host_kind_not_written"
    assert _for(mcp, a_host)["reason"] == "host_kind_not_written"

    assert _for(skill, a_other)["reason"] == "runtime_not_supported"


@pytest.mark.asyncio
async def test_archived_agents_are_left_out(auth_client, async_session, library):
    from datetime import datetime, timezone

    gone = await _agent(async_session, "gone", archived_at=datetime.now(timezone.utc))
    body = (await auth_client.get("/api/v1/capabilities")).json()
    assert str(gone.id) not in {a["id"] for a in body["agents"]}
    assert all(r["agent_id"] != str(gone.id)
               for c in body["capabilities"] for r in c["agents"])


@pytest.mark.asyncio
async def test_needs_a_login(client, library):
    resp = await client.get("/api/v1/capabilities")
    assert resp.status_code == 401


@pytest.mark.asyncio
async def test_a_new_kind_is_one_register_call(auth_client, library):
    """ADR-107: a dummy entry shows up on every surface of the registry."""
    kind = capabilities.CapabilityKind(
        id="test-kind", agent_field="cli_skills", harness_capability="cli_skills",
        host_written=False, runs_code=False,
        list_items=lambda: [capabilities.CapabilityItem(name="x1", display_name="X one")],
    )
    capabilities.register(kind)
    try:
        assert capabilities.get("test-kind") is kind
        body = (await auth_client.get("/api/v1/capabilities")).json()
        assert "test-kind" in [k["id"] for k in body["kinds"]]
        assert _cap(body, "test-kind", "x1")["display_name"] == "X one"
        with pytest.raises(ValueError):
            capabilities.register(kind)
    finally:
        capabilities.unregister("test-kind")


def test_register_refuses_an_unknown_harness_capability():
    with pytest.raises(ValueError):
        capabilities.register(capabilities.CapabilityKind(
            id="bad", agent_field="cli_skills", harness_capability="no_such_flag",
            host_written=False, runs_code=False, list_items=list,
        ))
    assert capabilities.get("bad") is None


def test_a_broken_kind_does_not_break_the_list(monkeypatch):
    from app.routers.capabilities import _items_of

    def boom():
        raise OSError("disk gone")

    items, error = _items_of(capabilities.CapabilityKind(
        id="broken", agent_field="cli_skills", harness_capability="cli_skills",
        host_written=False, runs_code=False, list_items=boom,
    ))
    assert items == [] and error == "list_failed"


@pytest.mark.asyncio
async def test_agent_rows_carry_no_harness_or_runtime(auth_client, async_session, library):
    """The UI reads takes_effect + reason, never the harness (AGENTS.md)."""
    await _agent(async_session, "plain", harness=_harness_where(cli_skills=True))
    body = (await auth_client.get("/api/v1/capabilities")).json()
    assert body["agents"]
    assert all(set(a) == {"id", "name"} for a in body["agents"])


@pytest.mark.asyncio
async def test_agent_filter_returns_only_that_column(auth_client, async_session, library):
    full = _harness_where(cli_plugins=True, cli_skills=True)
    one = await _agent(async_session, "one", harness=full)
    await _agent(async_session, "two", harness=full)

    body = (await auth_client.get(f"/api/v1/capabilities?agent={one.id}")).json()
    assert [a["id"] for a in body["agents"]] == [str(one.id)]
    assert body["capabilities"]
    assert all([r["agent_id"] for r in c["agents"]] == [str(one.id)]
               for c in body["capabilities"])


@pytest.mark.asyncio
async def test_agent_filter_unknown_or_archived_is_404(auth_client, async_session, library):
    import uuid
    from datetime import datetime, timezone

    gone = await _agent(async_session, "gone-f", archived_at=datetime.now(timezone.utc))
    assert (await auth_client.get(f"/api/v1/capabilities?agent={uuid.uuid4()}")).status_code == 404
    assert (await auth_client.get(f"/api/v1/capabilities?agent={gone.id}")).status_code == 404
    assert (await auth_client.get("/api/v1/capabilities?agent=not-a-uuid")).status_code == 422


@pytest.mark.asyncio
async def test_a_listed_name_that_is_not_installed_is_missing(auth_client, async_session, library):
    full = _harness_where(cli_plugins=True, cli_skills=True)
    a = await _agent(async_session, "has-ghost", harness=full,
                     cli_skills=["pdf-tools", "ghost-skill"], mcp_servers=["gone-mcp"])
    b = await _agent(async_session, "also-ghost", harness=full, cli_skills=["ghost-skill"])
    c = await _agent(async_session, "no-ghost", harness=full)  # None = all

    body = (await auth_client.get("/api/v1/capabilities")).json()
    ghost = _cap(body, "skill", "ghost-skill")  # once, although two agents list it
    assert ghost["state"] == "missing"
    assert ghost["display_name"] == "ghost-skill"
    assert ghost["runs_code"] is False
    assert _for(ghost, a)["enabled"] is True
    assert _for(ghost, b)["enabled"] is True
    assert _for(ghost, c)["enabled"] is True and _for(ghost, c)["via_all"] is True
    assert _cap(body, "mcp", "gone-mcp")["state"] == "missing"
    assert _cap(body, "skill", "pdf-tools")["state"] == "ok"
    assert body["total"] == len(body["capabilities"]) == 5
    skill_kind = next(k for k in body["kinds"] if k["id"] == "skill")
    assert skill_kind["count"] == 2

    # The agent filter keeps that agent's missing names.
    only_b = (await auth_client.get(f"/api/v1/capabilities?agent={b.id}")).json()
    assert _cap(only_b, "skill", "ghost-skill")["state"] == "missing"
    assert not [x for x in only_b["capabilities"] if x["name"] == "gone-mcp"]


@pytest.mark.asyncio
async def test_a_kind_that_failed_to_list_reports_no_missing(auth_client, async_session, library, monkeypatch):
    """When the listing failed, "not installed" is unknown — claim nothing."""
    await _agent(async_session, "picky-b", harness=_harness_where(cli_skills=True),
                 cli_skills=["pdf-tools"])
    kind = capabilities.get("skill")

    def boom():
        raise OSError("disk gone")

    broken = capabilities.CapabilityKind(
        id=kind.id, agent_field=kind.agent_field,
        harness_capability=kind.harness_capability, host_written=kind.host_written,
        runs_code=kind.runs_code, list_items=boom,
    )
    monkeypatch.setitem(capabilities._KINDS, "skill", broken)

    body = (await auth_client.get("/api/v1/capabilities")).json()
    skill_kind = next(k for k in body["kinds"] if k["id"] == "skill")
    assert skill_kind["error"] == "list_failed" and skill_kind["count"] == 0
    assert not [c for c in body["capabilities"] if c["kind"] == "skill"]


def test_reason_codes_are_a_closed_list():
    """Every reason effect_reason can return is in REASON_CODES (the frontend
    maps each one to a text)."""
    from app.models.agent import Agent
    from app.services.install_executor import effect_reason

    assert capabilities.REASON_CODES == (
        "harness_does_not_load", "host_harness_no_mc_config",
        "host_kind_not_written", "runtime_not_supported", "unknown_kind",
    )
    assert capabilities.KIND_ERRORS == ("list_failed",)
    assert not set(capabilities.KIND_ERRORS) & set(capabilities.REASON_CODES)

    seen = set()
    kinds = [k.id for k in capabilities.all_kinds()] + ["no-such-kind"]
    for harness in [*HARNESS_CAPABILITIES, None, "unknown-harness"]:
        for runtime in ("cli-bridge", "host", "manual", None):
            for kind in kinds:
                agent = Agent(name="x", role="R", scopes=[], harness=harness,
                              agent_runtime=runtime)
                seen.add(effect_reason(agent, kind))
    assert seen - {None} <= set(capabilities.REASON_CODES)
    assert seen - {None} == set(capabilities.REASON_CODES), "every code is reachable"


def test_states_are_ok_or_missing():
    assert capabilities.STATES == ("ok", "missing")


def test_mcp_has_its_own_harness_column():
    from app.services.harness_compat import HarnessCapabilities, capabilities_for

    assert capabilities.get("mcp").harness_capability == "mcp_servers"
    assert "mcp_servers" in HarnessCapabilities.__dataclass_fields__
    # Same values as cli_plugins today; the column exists so MCP can diverge.
    for name in [*HARNESS_CAPABILITIES, None, "unknown-harness"]:
        caps = capabilities_for(name)
        assert caps.mcp_servers == caps.cli_plugins, name


def test_runs_code_per_kind():
    assert {k.id: k.runs_code for k in capabilities.all_kinds()} == {
        "skill": False, "plugin": True, "mcp": True}


def test_openapi_carries_the_typed_answer():
    from app.main import app

    schema = app.openapi()
    op = schema["paths"]["/api/v1/capabilities"]["get"]
    ref = op["responses"]["200"]["content"]["application/json"]["schema"]["$ref"]
    assert ref.endswith("/CapabilitiesResponse")
    comps = schema["components"]["schemas"]
    row = comps["CapabilityAgentRow"]["properties"]["reason"]
    enums = [x.get("enum") for x in row.get("anyOf", [row]) if x.get("enum")]
    assert enums and set(enums[0]) == set(capabilities.REASON_CODES)
    state = comps["CapabilityEntry"]["properties"]["state"]
    assert set(state["enum"]) == {"ok", "missing"}
    assert set(comps["CapabilitiesAgent"]["properties"]) == {"id", "name"}
