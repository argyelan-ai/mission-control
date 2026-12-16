"""ADR-110 S2r2 — ``mc_tasks(agent_name=…)`` filters on the server, over the whole board.

S2r2 (2026-12-17): the agent filter applied "to the 15 rows shown only", so
the model re-fetched with 15 → 20 → 200 rows (p06: 6 rounds, 19.3 s) and
hedged ("older cards lie outside this slice"). In agent mode the tool now
passes the name as ``assignee`` to the task list AND the task counts, so the
total and the list count the same cards, and says which agent it resolved.
"""
from __future__ import annotations

import pytest

from tests.test_mc_mcp_agent_mode import AGENT_TOKEN, BOARD, FakeMC
from tests.test_mc_mcp_tool_catalog import _load

A = "/api/v1/agent"
LEAD_ID = "6b1c2d3e-7777-4888-8999-aaaabbbbcccc"

LEAD_ROWS = [{"id": f"{i:08d}-0000-4000-8000-000000000000", "title": f"Lead card {i}", "status": "done",
              "assigned_agent_name": "Lead Agent"} for i in range(20)]
LEAD_COUNTS = {"total": 31, "by_status": {"done": 30, "inbox": 1},
               "assignee": {"id": LEAD_ID, "name": "Lead Agent"}}


@pytest.fixture
def mod(monkeypatch, tmp_path):
    return _load(monkeypatch, tmp_path, {"MC_AGENT_TOKEN": AGENT_TOKEN}, name="mc_mcp_s2r2")


def _fake(rows=LEAD_ROWS, counts=(200, LEAD_COUNTS), tasks_status=200):
    return FakeMC(overrides={
        ("GET", f"{A}/boards/{BOARD}/tasks"): (tasks_status, rows),
        ("GET", f"{A}/boards/{BOARD}/task-counts"): counts,
    })


def _params(fake, path):
    return [c["params"] for c in fake.calls if c["path"] == path]


def test_agent_name_goes_to_the_server_on_list_and_counts(mod, monkeypatch):
    fake = _fake().install(mod, monkeypatch)
    mod.mc_tasks(agent_name="Lead Agent")
    fake.assert_agent_only()
    lists = _params(fake, f"{A}/boards/{BOARD}/tasks")
    counts = _params(fake, f"{A}/boards/{BOARD}/task-counts")
    assert lists and lists[0]["assignee"] == "Lead Agent"
    assert counts and counts[0]["assignee"] == "Lead Agent"


def test_totals_and_list_name_the_agent_and_agree(mod, monkeypatch):
    _fake().install(mod, monkeypatch)
    out = mod.mc_tasks(agent_name="lead agent")
    lines = out.splitlines()
    assert lines[0] == "Tasks assigned to Lead Agent: 31 — done 30, inbox 1."
    assert lines[1].startswith("Showing 20 of 31, newest first.")
    assert sum(1 for line in lines if line.startswith("[done]")) == 20


def test_no_rows_shown_only_caveat_any_more(mod, monkeypatch):
    _fake().install(mod, monkeypatch)
    out = mod.mc_tasks(agent_name="Lead Agent", status="done")
    assert "rows shown only" not in out
    assert "Agent filter" not in out
    assert "Showing 20 of 30 with status done" in out


def test_no_client_side_refilter_of_server_rows(mod, monkeypatch):
    """The server already filtered: asked by agent id, its rows (which show
    the name) are not dropped by a second, local name filter."""
    _fake().install(mod, monkeypatch)
    out = mod.mc_tasks(agent_name=LEAD_ID)
    assert sum(1 for line in out.splitlines() if line.startswith("[done]")) == 20


def test_unknown_agent_is_the_servers_answer(mod, monkeypatch):
    _fake(rows={"detail": "No agent 'Nobody' on this board"}, tasks_status=404,
          counts=(404, {"detail": "No agent 'Nobody' on this board"})).install(mod, monkeypatch)
    out = mod.mc_tasks(agent_name="Nobody")
    assert out.startswith("Error: HTTP 404")
    assert "No agent 'Nobody' on this board" in out


def test_a_name_with_a_space_is_sent_as_percent_20(mod, monkeypatch):
    """The egress guard refuses a '+' in a query (request_hygiene); httpx
    writes a space as '+'. The query goes out in the guard's own form."""
    sent: list[str] = []

    class _Client:
        def __init__(self, **kw):
            pass

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

        def request(self, method, url, headers=None, params=None, **kw):
            import httpx

            req = httpx.Request(method, url, headers=headers, params=params)
            sent.append(req.url.raw_path.decode("ascii"))
            body = LEAD_COUNTS if "task-counts" in url else LEAD_ROWS
            if url.endswith("/agent/me"):
                body = {"id": "agent-1", "board_id": BOARD}
            return httpx.Response(200, json=body, request=req)

    monkeypatch.setattr(mod.httpx, "Client", _Client)
    mod.mc_tasks(agent_name="Lead Agent")
    queried = [p for p in sent if "assignee=" in p]
    assert len(queried) == 2, sent
    for p in queried:
        assert "assignee=Lead%20Agent" in p and "+" not in p, p


def test_operator_mode_filters_all_tasks_and_counts_them(monkeypatch, tmp_path):
    mod = _load(monkeypatch, tmp_path, {}, name="mc_mcp_s2r2_op")
    rows = [{"id": f"{i:08d}", "title": f"c{i}", "status": "done",
             "assigned_agent_name": "Lead Agent" if i < 3 else "Builder"} for i in range(5)]
    monkeypatch.setattr(mod, "_get_tasks_from_boards", lambda **kw: rows)
    out = mod.mc_tasks(agent_name="lead agent")
    assert out.splitlines()[0] == "Total: 3 tasks assigned to lead agent — done 3; all listed."
    assert "rows shown only" not in out
