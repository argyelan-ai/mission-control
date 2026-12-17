"""ADR-110 S2 — the read tools carry the data the seven sentences need.

The S2 trial (2026-12-15, live sealed place) answered wrongly or guessed
where a tool lacked data:

1. no project list → the model guessed project ids (seven MC 422s);
2. ``mc_tasks`` had no project and no dates → "the last 7 days" was invented;
3. ``mc_get_project`` had no progress;
4. ``mc_agents`` did not say which agents are paused (11 of 16 were).

Each test below fails on the code before the fix.
"""
from __future__ import annotations

import pytest

from tests.test_mc_mcp_agent_mode import AGENT_TOKEN, BOARD, PROJECT, FakeMC
from tests.test_mc_mcp_tool_catalog import _load

OTHER = "dddddddd-0000-4000-8000-000000000000"
A = "/api/v1/agent"

PROJECTS = [
    {"id": PROJECT, "name": "Teaser site", "status": "active", "progress_pct": 83,
     "task_counts": {"total": 9, "done": 5, "by_status": {"done": 5, "inbox": 4}}},
    {"id": OTHER, "name": "Benchmark", "status": "draft", "progress_pct": 0,
     "task_counts": {"total": 2, "done": 2, "by_status": {"done": 2}}},
]
DETAIL = {
    "id": PROJECT, "name": "Teaser site", "status": "active", "project_type": "website",
    "priority": "high", "progress_pct": 83, "description": "DESC-MARKER", "briefing_doc": "BRIEF",
    "task_counts": {"total": 9, "done": 5, "by_status": {"done": 5, "inbox": 4}},
    "phases": [{"title": "P1", "status": "active", "order": 0}],
}
ROWS = [
    {"id": "11111111-0000-0000-0000-000000000000", "title": "Hero image", "status": "done",
     "assigned_agent_name": "Builder", "project_id": PROJECT, "project_name": "Teaser site",
     "created_at": "2026-12-01T09:00:00+00:00", "updated_at": "2026-12-08T17:45:50+00:00",
     "completed_at": "2026-12-08T17:45:50+00:00"},
    {"id": "22222222-0000-0000-0000-000000000000", "title": "Loose card", "status": "inbox",
     "assigned_agent_name": None, "project_id": None, "project_name": None,
     "created_at": "2026-11-17T13:08:21+00:00", "updated_at": "2026-11-17T13:08:21+00:00",
     "completed_at": None},
]


@pytest.fixture
def mod(monkeypatch, tmp_path):
    return _load(monkeypatch, tmp_path, {"MC_AGENT_TOKEN": AGENT_TOKEN}, name="mc_mcp_s2")


def _fake(extra: dict | None = None):
    overrides = {
        ("GET", f"{A}/boards/{BOARD}/projects"): (200, PROJECTS),
        ("GET", f"{A}/projects/{PROJECT}"): (200, DETAIL),
        ("GET", f"{A}/boards/{BOARD}/tasks"): (200, ROWS),
        ("GET", f"{A}/boards/{BOARD}/task-counts"): (200, {"total": 2, "by_status": {"done": 1, "inbox": 1}}),
    }
    overrides.update(extra or {})
    return FakeMC(overrides=overrides)


# ── 1. a project list, and names instead of guessed ids ───────────────


def test_mc_projects_lists_names_ids_and_progress(mod, monkeypatch):
    fake = _fake().install(mod, monkeypatch)
    out = mod.mc_projects()
    fake.assert_agent_only()
    assert out.splitlines()[0].startswith("2 projects (complete list).")
    assert f"- Teaser site | active | 5 of 9 tasks done | 83 % | id={PROJECT}" in out
    assert f"- Benchmark | draft | 2 of 2 tasks done | 0 % | id={OTHER}" in out


@pytest.mark.parametrize("needle", ["Teaser site", "teaser", "TEASER SITE", PROJECT[:8], "site"])
def test_mc_get_project_takes_a_name_or_an_id_prefix(mod, monkeypatch, needle):
    fake = _fake().install(mod, monkeypatch)
    out = mod.mc_get_project(needle)
    assert out.startswith("# Project: Teaser site"), out
    assert f"{A}/projects/{PROJECT}" in fake.paths("GET")


def test_mc_get_project_with_a_full_id_makes_no_lookup(mod, monkeypatch):
    fake = _fake().install(mod, monkeypatch)
    mod.mc_get_project(PROJECT)
    assert fake.paths("GET") == [f"{A}/projects/{PROJECT}"]


def test_an_unknown_project_name_lists_the_projects_and_never_guesses(mod, monkeypatch):
    fake = _fake().install(mod, monkeypatch)
    out = mod.mc_get_project("t2.example")
    assert out.startswith("Error: no project matches 't2.example'.")
    assert f"Teaser site (id={PROJECT})" in out and f"Benchmark (id={OTHER})" in out
    assert not any(p.startswith(f"{A}/projects/") for p in fake.paths("GET"))


def test_an_ambiguous_project_name_asks_for_the_id(mod, monkeypatch):
    rows = PROJECTS + [{"id": "eeeeeeee-0000-4000-8000-000000000000", "name": "Teaser two"}]
    fake = _fake({("GET", f"{A}/boards/{BOARD}/projects"): (200, rows)}).install(mod, monkeypatch)
    out = mod.mc_get_project("teaser")
    assert out.startswith("Error: 'teaser' matches 2 projects:") and "Pass the id." in out
    assert not any(p.startswith(f"{A}/projects/") for p in fake.paths("GET"))


# ── 2. tasks carry project and dates; project and since filters ───────


def test_mc_tasks_rows_carry_project_and_dates(mod, monkeypatch):
    _fake().install(mod, monkeypatch)
    out = mod.mc_tasks()
    assert ("[done] Hero image | Builder | Teaser site | created 2026-12-01 · updated 2026-12-08 · "
            "done 2026-12-08 | id=11111111") in out
    assert ("[inbox] Loose card | — | no project | created 2026-11-17 · updated 2026-11-17 | "
            "id=22222222") in out
    assert "Today (UTC): " in out


def test_mc_tasks_since_days_and_project_name_narrow_list_and_counts(mod, monkeypatch):
    fake = _fake().install(mod, monkeypatch)
    out = mod.mc_tasks(project="teaser", since_days=7, status="done")
    since = mod._since_date(7)
    by_path = {c["path"]: c["params"] for c in fake.calls}
    # the query is written into the URL in the egress guard's form (ADR-110 S2r2)
    assert by_path[f"{A}/boards/{BOARD}/tasks"] == {"limit": "20", "status": "done", "project_id": PROJECT,
                                                     "since": since}
    # the totals count the same set the list was cut from
    assert by_path[f"{A}/boards/{BOARD}/task-counts"] == {"project_id": PROJECT, "since": since}
    assert out.splitlines()[0] == f"Tasks in project teaser changed since {since}: 2 — done 1, inbox 1."


def test_mc_tasks_unknown_project_is_an_error_not_a_guess(mod, monkeypatch):
    fake = _fake().install(mod, monkeypatch)
    out = mod.mc_tasks(project="nope")
    assert out.startswith("Error: no project matches 'nope'.")
    assert f"{A}/boards/{BOARD}/tasks" not in fake.paths("GET")


def test_since_date_is_n_days_back_in_utc(mod):
    from datetime import datetime, timedelta, timezone

    assert mod._since_date(7) == (datetime.now(timezone.utc).date() - timedelta(days=7)).isoformat()


# ── 3. project progress ──────────────────────────────────────────────


def test_mc_get_project_shows_progress_and_description(mod, monkeypatch):
    _fake().install(mod, monkeypatch)
    out = mod.mc_get_project(PROJECT)
    assert "Tasks: 5 of 9 done (56 %) — open: inbox 4." in out
    assert "Stored progress value: 83 %" in out
    assert "Description: DESC-MARKER" in out


# ── 4. agents: paused or active ──────────────────────────────────────


def test_mc_agents_shows_mode_and_status(mod, monkeypatch):
    agents = [
        {"id": "a1000000-0000", "name": "Boss", "role": "lead", "operational_mode": "active",
         "status": "idle", "provision_status": "provisioned"},
        {"id": "a2000000-0000", "name": "Rex", "role": "reviewer", "operational_mode": "paused",
         "status": "offline", "provision_status": "provisioned"},
        {"id": "a3000000-0000", "name": "Tester", "role": "developer", "operational_mode": "paused",
         "status": "offline", "provision_status": "provisioned"},
    ]
    FakeMC(overrides={("GET", f"{A}/boards/{BOARD}/agents"): (200, agents)}).install(mod, monkeypatch)
    out = mod.mc_agents()
    assert out.splitlines()[0].startswith("3 agents on this board (complete list): paused 2, active 1.")
    assert "- Rex | reviewer | paused · offline | provisioned | id=a2000000" in out
    assert "- Boss | lead | active · idle | provisioned | id=a1000000" in out
