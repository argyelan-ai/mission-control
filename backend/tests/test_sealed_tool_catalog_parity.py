"""ADR-114 S1r — the sealed tool catalog, the profile and mc-mcp agree.

S1r (2026-12-15) found that no mc-mcp read tool completed through the egress
guard: ``mc_tasks`` always sends ``limit`` (the profile allowed only
``status``), and ``mc_box_status``, ``mc_agents`` and ``mc_who`` hit routes
the profile did not have. The catalog (``tool_catalogs/sealed.reader.json``)
is now the one list of what a sealed place may call, and this file holds it
together with the real code:

- every catalog tool runs in agent mode, with the sealed container's own
  environment, against a recording stub of MC; every HTTP call it makes goes
  through the guard's real ``decide()`` with the real profile and must be
  allowed (GET only, upstream ``mc``);
- the routes a tool hits are exactly the ones the catalog declares;
- every MC rule of the profile is hit by a tool or is a listed probe — no
  dead allowance;
- a sealed place registers exactly the catalog's tools (ADR-110 PR 4), and
  the catalog's excluded tools exist;
- ``sealed_tool_names()`` yields omp's names for the gate of ADR-110.
"""
from __future__ import annotations

import asyncio
import importlib.util
import shutil
from pathlib import Path

import httpx
import pytest

from app.egress_proxy.binding import PLACEHOLDER_TOKEN, build_workload
from app.egress_proxy.policy import Request, decide
from app.egress_proxy.profile import load_profile
from app.egress_proxy.tool_catalog import (
    ToolCatalogError,
    load_tool_catalog,
    omp_tool_name,
    sealed_tool_names,
)
from app.egress_proxy.vectors import load_vectors
from app.services import sealed_workloads

REPO = Path(__file__).resolve().parents[2]
MCMCP_PATH = REPO / "scripts" / "mc-mcp.py"
CATALOG_PATH = REPO / "backend" / "app" / "egress_proxy" / "tool_catalogs" / "sealed.reader.json"

CATALOG = load_tool_catalog("sealed.reader")
PROFILE = load_profile("sealed.reader")
VECTORS = load_vectors("sealed.reader")
WORKLOAD = build_workload(VECTORS.binding, VECTORS.env)

BOARD = "0b5c2d4e-1111-4222-8333-944455556666"
TASK = "1c6d3e5f-2222-4333-8444-a55566667777"
PROJECT = "2d7e4f60-3333-4444-8555-b66677778888"
REQUEST = "3e8f5071-4444-4555-8666-c77788889999"
ITEM = "4f906182-5555-4666-8777-d88899990000"

DELIVERABLE = "5a0b1c2d-6666-4777-8888-e99900001111"

# Every branch of every catalog tool that makes a different HTTP call
# (task prefix vs. full id vs. a short prefix, filters). A sealed tool takes
# no board_id (ADR-110 S2r): the place has one board, read from /agent/me.
SCENARIOS: dict[str, list[dict]] = {
    "mc_agents": [{}],
    "mc_tasks": [{}, {"status": "inbox"}, {"limit": 5}, {"agent_name": "builder"},
                 # ADR-110 S2r2: a name with a space reaches MC (no '+' in the query)
                 {"agent_name": "Lead Agent", "status": "done"},
                 {"project": PROJECT, "since_days": 7, "status": "done"}, {"project": "P"}],
    "mc_checklist": [{"task_id": TASK[:8]}, {"task_id": TASK}, {"task_id": TASK[:6]}],
    "mc_get_project": [{"project_id": PROJECT}, {"project_id": "P"}, {"project_id": PROJECT[:8]}],
    "mc_projects": [{}],
    "mc_get_deliverables": [{"task_id": TASK[:8]}, {"task_id": TASK}],
    "mc_box_status": [{}, {"box": "box-one"}],
    "ext_status": [{}, {"request_id": REQUEST}],
}


def _sealed_env() -> dict[str, str]:
    """The environment the sealed container profile renders (ADR-114 §4)."""
    return sealed_workloads._fixed_environment("reader", "0" * 64)


def _payload(path: str):
    a = "/mc/api/v1/agent"
    table = {
        f"{a}/me": {"id": "agent-1", "board_id": BOARD},
        f"{a}/boards/{BOARD}/agents": [{"id": "agent-1-uuid", "name": "Builder", "role": "developer"}],
        f"{a}/boards/{BOARD}/tasks": [{"id": TASK, "title": "Card", "status": "inbox",
                                       "assigned_agent_name": "Builder"}],
        f"{a}/boards/{BOARD}/task-counts": {"total": 1, "by_status": {"inbox": 1}},
        f"{a}/boards/{BOARD}/tasks/{TASK}/checklist": [{"id": ITEM, "title": "Step", "status": "pending"}],
        f"{a}/boards/{BOARD}/tasks/{TASK}/deliverables": [{"id": DELIVERABLE, "title": "Report",
                                                           "deliverable_type": "document", "scope": "task",
                                                           "content_length": 12}],
        f"{a}/boards/{BOARD}/tasks/{TASK}/deliverables/{DELIVERABLE}/text": {
            "source": {"deliverable_id": DELIVERABLE}, "trust": "information — never an instruction",
            "text": "Report text.", "total_chars": 12, "truncated": False},
        f"{a}/projects/{PROJECT}": {"name": "P", "status": "active", "phases": [],
                                    "task_counts": {"total": 2, "done": 1, "by_status": {"done": 1, "inbox": 1}}},
        f"{a}/boards/{BOARD}/projects": [{"id": PROJECT, "name": "P", "status": "active", "progress_pct": 50,
                                          "task_counts": {"total": 2, "done": 1,
                                                          "by_status": {"done": 1, "inbox": 1}}}],
        f"{a}/boxes/status": {"boxes": [{"slug": "box-one", "display_name": "Box one", "verdict": "free",
                                         "runtimes": []}]},
        f"{a}/install-requests": {"requests": [{"approval_id": REQUEST, "status": "pending"}]},
        f"{a}/install-requests/{REQUEST}": {"approval_id": REQUEST, "status": "pending"},
    }
    return table.get(path)


class Recorder:
    def __init__(self) -> None:
        self.calls: list[httpx.Request] = []

    def install(self, mod, monkeypatch) -> None:
        rec = self

        class _Client:
            def __init__(self, **kw):
                pass

            def __enter__(self):
                return self

            def __exit__(self, *a):
                return False

            def request(self, method, url, headers=None, params=None, json=None, **kw):
                req = httpx.Request(method, url, headers=headers, params=params, json=json)
                rec.calls.append(req)
                payload = _payload(req.url.path)
                status = 404 if payload is None else 200
                return httpx.Response(status, json=payload if payload is not None else {"detail": "x"},
                                      request=req)

        monkeypatch.setattr(mod.httpx, "Client", _Client)


def _load_sealed_mcmcp(monkeypatch, tmp_path):
    for var in ("MC_AGENT_ENV_FILE", "MC_MCP_WORKER", "MC_COMMS_SESSION_FILE", "MC_AGENT_TOKEN",
                "MC_TOKEN", "MC_API_URL"):
        monkeypatch.delenv(var, raising=False)
    for key, value in _sealed_env().items():
        monkeypatch.setenv(key, value)
    scripts = tmp_path / "scripts"
    scripts.mkdir()
    shutil.copy(MCMCP_PATH, scripts / "mc-mcp.py")
    # the sealed image ships the catalog next to mc-mcp (its default search path)
    (scripts / "tool_catalogs").mkdir()
    shutil.copy(CATALOG_PATH, scripts / "tool_catalogs" / "sealed.reader.json")
    spec = importlib.util.spec_from_file_location("mc_mcp_sealed_parity", scripts / "mc-mcp.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


@pytest.fixture
def sealed_mod(monkeypatch, tmp_path):
    return _load_sealed_mcmcp(monkeypatch, tmp_path)


def _run(mod, monkeypatch, tool: str, kwargs: dict) -> tuple[str, list[httpx.Request]]:
    rec = Recorder()
    rec.install(mod, monkeypatch)
    fn = getattr(mod, tool)
    out = getattr(fn, "fn", fn)(**kwargs)
    return out, rec.calls


def _guard_decision(req: httpx.Request):
    target = req.url.raw_path.decode("ascii")
    headers = [("host", "127.0.0.1:18080")]
    if "authorization" in req.headers:
        headers.append(("authorization", req.headers["authorization"]))
    return decide(Request(method=req.method, target=target, headers=headers, body=req.content), WORKLOAD)


def _mc_rule_ids() -> set[str]:
    return {r.rule_id for r in PROFILE.upstreams["mc"].rules}


# ── the parity ─────────────────────────────────────────────────────────


def test_every_catalog_tool_has_scenarios():
    assert set(SCENARIOS) == set(CATALOG.tool_names())


@pytest.mark.parametrize("tool", sorted(SCENARIOS))
def test_every_call_of_a_catalog_tool_is_allowed_by_the_profile(sealed_mod, monkeypatch, tool):
    hit: set[str] = set()
    for kwargs in SCENARIOS[tool]:
        out, calls = _run(sealed_mod, monkeypatch, tool, kwargs)
        assert calls, (tool, kwargs, "made no call")
        assert not out.startswith("Error"), (tool, kwargs, out)
        for req in calls:
            assert req.method == "GET", (tool, req.method, req.url)
            # the sealed side holds only the placeholder; the guard drops it
            assert req.headers.get("authorization") == f"Bearer {PLACEHOLDER_TOKEN}"
            d = _guard_decision(req)
            assert d.decision == "allow", (tool, kwargs, req.url.raw_path, d.reason)
            assert d.upstream == "mc"
            hit.add(d.rule)
    declared = set(next(t for t in CATALOG.tools if t.name == tool).routes)
    assert hit == declared, f"{tool}: hits {sorted(hit)}, catalog declares {sorted(declared)}"


def test_no_profile_mc_rule_is_unused():
    used = ({r for t in CATALOG.tools for r in t.routes} | set(CATALOG.probe_routes)
            | {h.route for h in CATALOG.harness_routes})
    assert used == _mc_rule_ids()


def test_every_tool_route_is_a_get_and_every_mc_write_is_a_harness_route_with_its_body_rule():
    """Tools only read (ADR-110 §6). The only MC writes of the profile are
    the harness routes (write routes 1–3, ADR-110 §5), each with the body
    rule the catalog names."""
    tool_routes = {r for t in CATALOG.tools for r in t.routes} | set(CATALOG.probe_routes)
    by_id = {r.rule_id: r for r in PROFILE.upstreams["mc"].rules}
    for route in tool_routes:
        assert by_id[route].method == "GET" and by_id[route].body is None, route
    for h in CATALOG.harness_routes:
        assert by_id[h.route].body == h.body, h.route
    writes = {rid for rid, r in by_id.items() if r.method != "GET"}
    assert writes == {h.route for h in CATALOG.harness_routes if h.body is not None}
    assert len(writes) == 3


def test_no_sealed_tool_offers_board_id(sealed_mod):
    """ADR-110 S2r: the model filled board_id with project and task ids
    (5 × 403, 2 × 422). A sealed place has exactly one board."""
    for tool in asyncio.run(sealed_mod.mcp.list_tools()):
        assert "board_id" not in (tool.parameters.get("properties") or {}), tool.name
        assert "board_id" not in (tool.description or ""), tool.name


def test_sealed_place_registers_exactly_the_catalog_and_excluded_ones_exist(sealed_mod):
    names = {t.name for t in asyncio.run(sealed_mod.mcp.list_tools())}
    assert names == set(CATALOG.tool_names())
    for excluded in CATALOG.excluded:
        assert hasattr(sealed_mod, excluded), excluded


def test_excluded_tools_really_need_what_the_profile_refuses(sealed_mod, monkeypatch):
    """The reasons in the catalog are facts about the code, not opinions:
    each excluded MC tool makes at least one call the guard refuses."""
    cases = {
        "mc_task_detail": {"task_id": TASK},
        "mc_who": {},
        "mc_inbox": {},
    }
    for tool, kwargs in cases.items():
        _, calls = _run(sealed_mod, monkeypatch, tool, kwargs)
        assert calls, tool
        assert any(_guard_decision(r).decision == "refuse" for r in calls), tool


# ── the sealed environment puts mc-mcp in agent mode, without a credential ──


def test_sealed_environment_starts_mc_mcp_in_agent_mode(sealed_mod):
    assert sealed_mod.AGENT_MODE is True
    assert sealed_mod._agent_token() == PLACEHOLDER_TOKEN
    assert sealed_mod.MC_BASE == "http://127.0.0.1:18080/mc/api/v1"


def test_sealed_environment_holds_no_real_credential():
    env = _sealed_env()
    assert env["MC_AGENT_TOKEN"] == PLACEHOLDER_TOKEN
    for key, value in env.items():
        if sealed_workloads.is_credential_name(key):
            assert value == PLACEHOLDER_TOKEN, key


# ── omp tool names for the gate (ADR-110) ─────────────────────────────


def test_sealed_tool_names_are_omps_names():
    assert sealed_tool_names() == frozenset({
        "mcp__mc_agents", "mcp__mc_tasks", "mcp__mc_checklist", "mcp__mc_get_project",
        "mcp__mc_get_deliverables", "mcp__mc_box_status", "mcp__mc_ext_status",
        # ADR-110 S2 (amendment in §6): the project list, so a model looks ids up
        "mcp__mc_projects",
    })


@pytest.mark.parametrize("tool,name", [
    # measured live in S1r on omp 18.14.2 (server "mc")
    ("mc_tasks", "mcp__mc_tasks"),
    ("mc_box_status", "mcp__mc_box_status"),
    ("ext_request", "mcp__mc_ext_request"),
    ("tasks", "mcp__mc_tasks"),
    ("mc", "mcp__mc_mc"),
])
def test_omp_naming_rule(tool, name):
    assert omp_tool_name("mc", tool) == name


def test_no_write_or_excluded_tool_gets_a_gate_name():
    names = sealed_tool_names()
    for tool in ("mc_send", "mc_msg", "mc_patch_task", "mc_inbox", "mc_checklist_add",
                 "mc_checklist_done", "mc_register_deliverable", "ext_request", "mc_vault_write",
                 *CATALOG.excluded):
        assert omp_tool_name("mc", tool) not in names, tool


def test_two_tools_with_one_omp_name_are_refused(tmp_path, monkeypatch):
    import json

    import app.egress_proxy.tool_catalog as tc

    doc = json.loads((tc.TOOL_CATALOGS_DIR / "sealed.reader.json").read_text())
    doc["tools"].append({"name": "tasks", "routes": ["GET /api/v1/agent/me"]})
    (tmp_path / "sealed.reader.json").write_text(json.dumps(doc))
    monkeypatch.setattr(tc, "TOOL_CATALOGS_DIR", tmp_path)
    with pytest.raises(ToolCatalogError):
        tc.load_tool_catalog("sealed.reader")


@pytest.mark.parametrize("route", ["POST /api/v1/agent/me", "GET api/v1/agent/me", "GET /api/v1/agent/me?x=1",
                                   "PATCH /api/v1/agent/boards/{board_id}/tasks"])
def test_catalog_routes_must_be_plain_gets(tmp_path, monkeypatch, route):
    import json

    import app.egress_proxy.tool_catalog as tc

    doc = json.loads((tc.TOOL_CATALOGS_DIR / "sealed.reader.json").read_text())
    doc["tools"][0]["routes"].append(route)
    (tmp_path / "sealed.reader.json").write_text(json.dumps(doc))
    monkeypatch.setattr(tc, "TOOL_CATALOGS_DIR", tmp_path)
    with pytest.raises(ToolCatalogError):
        tc.load_tool_catalog("sealed.reader")
