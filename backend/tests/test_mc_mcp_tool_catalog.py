"""ADR-110 §6 / PR 4 — mc-mcp registers tools by declaration, a sealed place
gets exactly its catalog, and list tools say how much they did not show.

S1r2 (2026-12-15) measured both problems on a sealed place: all 21 mc-mcp
tools were offered and the model reached for a blocked one first in every
probe of two sentences; and ``mc_tasks`` returned 20 of 199 rows, which the
model reported as the total ("19 done").

- the tool set per mode is enumerated (operator, plain agent, worker, guest,
  sealed by environment, sealed by ``/agent/me``) — an addition anywhere is
  a deliberate edit here;
- every tool goes through ``_tool(audience, scope)``; a function registered
  with the FastMCP decorator directly, or with a declaration that is not
  understood, is refused;
- the sealed set is read from the one catalog file the guard's tool gate
  reads; a missing or foreign catalog leaves no tools (fail closed);
- the declared scope of each catalog tool is the scope its MC routes check;
- ``mc_tasks`` and ``ext_status`` print "N of M" with the board's totals.
"""
from __future__ import annotations

import ast
import asyncio
import importlib.util
import json
import shutil
from pathlib import Path

import pytest

from app.egress_proxy.tool_catalog import TOOL_CATALOGS_DIR, load_tool_catalog
from tests.test_mc_mcp_agent_mode import AGENT_TOKEN, AGENT_TOOLS, BOARD, FakeMC

REPO = Path(__file__).resolve().parents[2]
MCMCP_PATH = REPO / "scripts" / "mc-mcp.py"
CATALOG = load_tool_catalog("sealed.reader")
SEALED_TOOLS = frozenset(CATALOG.tool_names())

OPERATOR_TOOLS = frozenset({
    "ext_request", "ext_status", "mc_agents", "mc_box_status", "mc_bridge_status", "mc_checklist",
    "mc_checklist_add", "mc_checklist_done", "mc_complete_phase", "mc_create_task",
    "mc_get_deliverables", "mc_get_project", "mc_inbox", "mc_logs", "mc_msg", "mc_patch_task",
    "mc_projects",  # ADR-110 S2: a project list for everyone, so ids are looked up
    "mc_register_deliverable", "mc_restart_worker", "mc_send", "mc_system_status", "mc_task_detail",
    "mc_tasks", "mc_vault_read", "mc_vault_search", "mc_who", "web_search",
})
WORKER_TOOLS = AGENT_TOOLS | {"mc_next_task", "mc_progress", "mc_finish", "mc_handbook"}
GUEST_TOOLS = AGENT_TOOLS - {"mc_vault_read", "mc_vault_search", "mc_vault_write", "web_search"}

SEALED_SCOPES = ["tasks:read", "project:read", "chat:session", "heartbeat"]


def _load(monkeypatch, tmp_path, env: dict[str, str], *, catalog: bool = True, name: str = "mc_mcp_catalog"):
    for var in ("MC_AGENT_TOKEN", "MC_AGENT_ENV_FILE", "MC_MCP_WORKER", "MC_COMMS_SESSION_FILE",
                "MC_SEAL_PROFILE", "MC_MCP_TOOL_CATALOG", "MC_API_URL"):
        monkeypatch.delenv(var, raising=False)
    for key, value in env.items():
        monkeypatch.setenv(key, value)
    scripts = tmp_path / "scripts"
    scripts.mkdir(parents=True)
    shutil.copy(MCMCP_PATH, scripts / "mc-mcp.py")
    if catalog:
        (scripts / "tool_catalogs").mkdir()
        shutil.copy(TOOL_CATALOGS_DIR / "sealed.reader.json", scripts / "tool_catalogs" / "sealed.reader.json")
    spec = importlib.util.spec_from_file_location(name, scripts / "mc-mcp.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _names(mod) -> set[str]:
    return {t.name for t in asyncio.run(mod.mcp.list_tools())}


def _guest_file(tmp_path: Path) -> str:
    f = tmp_path / "session.json"
    f.write_text(json.dumps({"token": "sess-token"}))
    return str(f)


def _me(sealed: bool, scopes=None):
    body = {"id": "agent-1", "board_id": BOARD, "sealed": sealed}
    if scopes is not None:
        body["effective_scopes"] = scopes
    return {("GET", "/api/v1/agent/me"): (200, body)}


# ── the exact tool set per mode ───────────────────────────────────────


def _assert_exact(names: set[str], expected: frozenset[str]) -> None:
    assert names == expected, f"unexpected: {sorted(names - expected)}, missing: {sorted(expected - names)}"


def test_operator_set_is_exact(monkeypatch, tmp_path):
    mod = _load(monkeypatch, tmp_path, {})
    _assert_exact(_names(mod), OPERATOR_TOOLS)
    assert mod._settle_tools() == "operator"
    _assert_exact(_names(mod), OPERATOR_TOOLS)


def test_plain_agent_set_is_exact_and_stays_after_settle(monkeypatch, tmp_path):
    mod = _load(monkeypatch, tmp_path, {"MC_AGENT_TOKEN": AGENT_TOKEN})
    _assert_exact(_names(mod), AGENT_TOOLS)
    FakeMC(overrides=_me(False, ["tasks:read"])).install(mod, monkeypatch)
    # a normal agent keeps its set even with few scopes: the backend refuses per call
    assert mod._settle_tools() == "agent"
    _assert_exact(_names(mod), AGENT_TOOLS)


def test_worker_and_guest_sets_are_exact(monkeypatch, tmp_path):
    worker = _load(monkeypatch, tmp_path / "w", {"MC_AGENT_TOKEN": AGENT_TOKEN, "MC_MCP_WORKER": "1"}, name="w")
    _assert_exact(_names(worker), WORKER_TOOLS)
    assert worker.mcp.instructions

    guest = _load(monkeypatch, tmp_path / "g", {"MC_COMMS_SESSION_FILE": _guest_file(tmp_path)}, name="g")
    _assert_exact(_names(guest), GUEST_TOOLS)
    assert guest._settle_tools() == "guest"


def test_sealed_by_environment_is_exactly_the_catalog(monkeypatch, tmp_path):
    mod = _load(monkeypatch, tmp_path, {"MC_AGENT_TOKEN": AGENT_TOKEN, "MC_SEAL_PROFILE": "sealed.reader",
                                        "MC_MCP_WORKER": "1"})
    _assert_exact(_names(mod), SEALED_TOOLS)
    assert mod.mcp.instructions is None  # no worker loop text for tools it does not have


def test_sealed_by_agent_me_is_exactly_the_catalog(monkeypatch, tmp_path):
    """The row says sealed (PR 1) although the environment does not."""
    mod = _load(monkeypatch, tmp_path, {"MC_AGENT_TOKEN": AGENT_TOKEN})
    _assert_exact(_names(mod), AGENT_TOOLS)
    FakeMC(overrides=_me(True, SEALED_SCOPES)).install(mod, monkeypatch)
    assert mod._settle_tools() == "sealed"
    _assert_exact(_names(mod), SEALED_TOOLS)


def test_sealed_drops_catalog_tools_outside_the_tokens_scopes(monkeypatch, tmp_path):
    mod = _load(monkeypatch, tmp_path, {"MC_AGENT_TOKEN": AGENT_TOKEN, "MC_SEAL_PROFILE": "sealed.reader"})
    FakeMC(overrides=_me(True, ["tasks:read", "heartbeat"])).install(mod, monkeypatch)
    mod._settle_tools()
    _assert_exact(_names(mod), SEALED_TOOLS - {"mc_get_project", "mc_projects"})


def test_sealed_environment_keeps_the_catalog_when_mc_cannot_answer(monkeypatch, tmp_path):
    mod = _load(monkeypatch, tmp_path, {"MC_AGENT_TOKEN": AGENT_TOKEN, "MC_SEAL_PROFILE": "sealed.reader"})
    FakeMC(overrides={("GET", "/api/v1/agent/me"): (503, {"detail": "down"})}).install(mod, monkeypatch)
    assert mod._settle_tools() == "sealed"
    _assert_exact(_names(mod), SEALED_TOOLS)


def test_sealed_without_a_catalog_offers_nothing(monkeypatch, tmp_path):
    mod = _load(monkeypatch, tmp_path, {"MC_AGENT_TOKEN": AGENT_TOKEN, "MC_SEAL_PROFILE": "sealed.reader"},
                catalog=False)
    assert _names(mod) == set()


@pytest.mark.parametrize("doc", [
    "not json",
    json.dumps({"profile": "other.profile", "tools": [{"name": "mc_tasks"}]}),
    json.dumps({"profile": "sealed.reader", "tools": [{"name": "mc tasks"}]}),
    json.dumps({"profile": "sealed.reader", "tools": []}),
])
def test_a_broken_catalog_offers_nothing(monkeypatch, tmp_path, doc):
    bad = tmp_path / "bad.json"
    bad.write_text(doc)
    mod = _load(monkeypatch, tmp_path, {"MC_AGENT_TOKEN": AGENT_TOKEN, "MC_SEAL_PROFILE": "sealed.reader",
                                        "MC_MCP_TOOL_CATALOG": str(bad)})
    assert _names(mod) == set()


@pytest.mark.parametrize("profile", ["../sealed.reader", "Sealed.Reader", "sealed..reader", "a b"])
def test_an_invalid_seal_profile_offers_nothing(monkeypatch, tmp_path, profile):
    mod = _load(monkeypatch, tmp_path, {"MC_AGENT_TOKEN": AGENT_TOKEN, "MC_SEAL_PROFILE": profile + "x"})
    assert _names(mod) == set()


def test_mc_mcp_reads_the_one_catalog(monkeypatch, tmp_path):
    mod = _load(monkeypatch, tmp_path, {})
    assert mod.load_catalog_tools("sealed.reader") == SEALED_TOOLS


# ── declarations ──────────────────────────────────────────────────────


def _decorators() -> dict[str, list[str]]:
    tree = ast.parse(MCMCP_PATH.read_text())
    return {
        node.name: [ast.unparse(d) for d in node.decorator_list]
        for node in ast.walk(tree) if isinstance(node, ast.FunctionDef) and node.decorator_list
    }


def test_no_tool_bypasses_the_declaration():
    """The FastMCP decorator is used only inside ``_tool``; every decorated
    module function declares an audience and a scope."""
    for name, decs in _decorators().items():
        for dec in decs:
            assert "mcp.tool" not in dec, f"{name} registers itself without a declaration: @{dec}"
    tree = ast.parse(MCMCP_PATH.read_text())
    calls = []
    for fn in ast.walk(tree):
        if isinstance(fn, ast.FunctionDef):
            for node in ast.walk(fn):
                if (isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute)
                        and node.func.attr == "tool" and ast.unparse(node.func.value) == "mcp"):
                    calls.append(fn.name)
    # `register` is the inner function of `_tool`; nested walks also see `_tool`
    assert set(calls) == {"_tool", "register"}, calls


def test_every_registered_tool_is_declared(monkeypatch, tmp_path):
    for env, sub in (({}, "o"), ({"MC_AGENT_TOKEN": AGENT_TOKEN, "MC_MCP_WORKER": "1"}, "w")):

        mod = _load(monkeypatch, tmp_path / sub, env, name=f"decl_{sub}")
        assert _names(mod) <= set(mod.TOOL_DECLARATIONS)


@pytest.mark.parametrize("audience,scope", [("everyone", ""), ("nobody", "tasks:read"),
                                            ("everyone", None), ("worker", "Tasks Read")])
def test_a_tool_without_a_valid_declaration_is_not_registered(monkeypatch, tmp_path, audience, scope):
    mod = _load(monkeypatch, tmp_path, {})

    def mc_undeclared() -> str:
        return "x"

    mod._tool(audience, scope)(mc_undeclared)
    assert "mc_undeclared" not in _names(mod)
    assert "mc_undeclared" not in mod.TOOL_DECLARATIONS


def test_catalog_tool_scopes_match_the_routes_they_call(monkeypatch, tmp_path):
    """A wrong declaration would hide a catalog tool from a sealed place (or
    offer one the token cannot use). The scope each route checks comes from
    the app itself."""
    from fastapi.routing import APIRoute

    from app.main import app
    from app.sealed_routes import _calls

    route_scopes: dict[str, set[frozenset[str]]] = {}
    for r in app.routes:
        if isinstance(r, APIRoute) and "GET" in r.methods:
            opts = set()
            for c in _calls(r.dependant):
                for option in getattr(c, "scope_options", None) or ():
                    opts.add(frozenset(option))
            route_scopes[r.path] = opts
    mod = _load(monkeypatch, tmp_path, {})
    for tool in CATALOG.tools:
        _aud, scope = mod.TOOL_DECLARATIONS[tool.name]
        for route in tool.routes:
            path = route.split(" ", 1)[1].replace("{request_id}", "{approval_id}")
            if path == "/api/v1/agent/me":
                continue  # the own row, no scope
            options = route_scopes[path]
            if scope == "agent":
                assert options == set(), (tool.name, route, options)
            else:
                # the declared scope alone opens the route (ADR-110 S2: the
                # project list takes project:read or tasks:read)
                assert options and any(opt <= {scope} for opt in options), (tool.name, scope, route, options)


def test_project_tools_declare_project_read_and_mc_tasks_tasks_read(monkeypatch, tmp_path):
    mod = _load(monkeypatch, tmp_path, {})
    assert mod.TOOL_DECLARATIONS["mc_projects"] == ("everyone", "project:read")
    assert mod.TOOL_DECLARATIONS["mc_get_project"] == ("everyone", "project:read")
    assert mod.TOOL_DECLARATIONS["mc_tasks"] == ("everyone", "tasks:read")


# ── totals: "N of M" ──────────────────────────────────────────────────


def _rows(n: int, status: str) -> list[dict]:
    return [{"id": f"{i:08d}-0000-0000-0000-000000000000", "title": f"Card {i}", "status": status,
             "assigned_agent_name": "Builder" if i % 2 else None} for i in range(n)]


COUNTS = {"total": 200, "by_status": {"done": 199, "inbox": 1}}


@pytest.fixture
def agent_mod(monkeypatch, tmp_path):
    return _load(monkeypatch, tmp_path, {"MC_AGENT_TOKEN": AGENT_TOKEN})


def _tasks_fake(rows, counts=(200, COUNTS)):
    return FakeMC(overrides={
        ("GET", f"/api/v1/agent/boards/{BOARD}/tasks"): (200, rows),
        ("GET", f"/api/v1/agent/boards/{BOARD}/task-counts"): counts,
    })


def test_mc_tasks_states_n_of_m_with_status_counts(agent_mod, monkeypatch):
    fake = _tasks_fake(_rows(20, "done")).install(agent_mod, monkeypatch)
    out = agent_mod.mc_tasks(status="done")
    fake.assert_agent_only()
    lines = out.splitlines()
    assert lines[0] == "Board total: 200 tasks — done 199, inbox 1."
    assert lines[1].startswith("Showing 20 of 199 with status done, newest first.")
    assert "raise limit" in lines[1]
    assert sum(1 for line in lines if line.startswith("[done]")) == 20


def test_mc_tasks_without_filter_counts_the_whole_board(agent_mod, monkeypatch):
    _tasks_fake(_rows(20, "done")).install(agent_mod, monkeypatch)
    out = agent_mod.mc_tasks()
    assert "Showing 20 of 200, newest first." in out


def test_mc_tasks_all_shown_has_no_more_hint(agent_mod, monkeypatch):
    _tasks_fake(_rows(1, "inbox")).install(agent_mod, monkeypatch)
    out = agent_mod.mc_tasks(status="inbox")
    assert "Showing 1 of 1 with status inbox, newest first." in out
    assert "raise limit" not in out


def test_mc_tasks_agent_filter_runs_on_the_server(agent_mod, monkeypatch):
    """ADR-110 S2r2: no "applies to the rows shown only" slice filter; the
    name goes to MC as ``assignee`` (tests/test_mc_mcp_s2r2_assignee.py)."""
    fake = _tasks_fake(_rows(20, "done")).install(agent_mod, monkeypatch)
    out = agent_mod.mc_tasks(status="done", agent_name="builder")
    assert "rows shown only" not in out
    assert all(c["params"].get("assignee") == "builder" for c in fake.calls
               if c["path"].endswith(("/tasks", "/task-counts")))


def test_mc_tasks_without_counts_says_the_total_is_unknown(agent_mod, monkeypatch):
    _tasks_fake(_rows(20, "done"), counts=(404, {"detail": "Not Found"})).install(agent_mod, monkeypatch)
    out = agent_mod.mc_tasks(status="done")
    assert out.startswith("Total unknown (task counts unavailable: HTTP 404")
    assert "limit=20" in out


def test_mc_tasks_empty_board_still_shows_totals(agent_mod, monkeypatch):
    _tasks_fake([], counts=(200, {"total": 0, "by_status": {}})).install(agent_mod, monkeypatch)
    out = agent_mod.mc_tasks()
    lines = out.splitlines()
    assert lines[:2] == ["Board total: 0 tasks.", "Showing 0 of 0, newest first."]
    assert lines[2].startswith("Today (UTC): ")  # ADR-110 S2: "this week" needs today's date
    assert lines[3:] == ["No tasks found"]


def test_mc_tasks_operator_counts_what_it_lists(monkeypatch, tmp_path):
    mod = _load(monkeypatch, tmp_path, {})
    monkeypatch.setattr(mod, "_get_tasks_from_boards",
                        lambda **kw: _rows(3, "done") + _rows(1, "inbox"))
    out = mod.mc_tasks()
    assert out.splitlines()[0] == "Total: 4 tasks — done 3, inbox 1; all listed."


def test_ext_status_states_n_of_m(agent_mod, monkeypatch):
    rows = [{"approval_id": f"r{i}", "status": "pending", "action_type": "install_skill", "name": f"s{i}"}
            for i in range(2)]
    FakeMC(overrides={("GET", "/api/v1/agent/install-requests"): (200, {"requests": rows, "total": 5})}
           ).install(agent_mod, monkeypatch)
    assert agent_mod.ext_status().splitlines()[0] == "Showing 2 of 5 install requests, newest first."


def test_mc_agents_says_the_list_is_complete(agent_mod, monkeypatch):
    FakeMC().install(agent_mod, monkeypatch)
    assert agent_mod.mc_agents().splitlines()[0].startswith("1 agent on this board (complete list)")
