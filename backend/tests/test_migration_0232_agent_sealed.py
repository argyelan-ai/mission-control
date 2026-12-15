"""Migration 0232 — ``agents.sealed`` and ``web:search``, run with real
operations on SQLite (up, then down). The Postgres lane runs the whole chain
in CI (``alembic upgrade head``).

Up: the column exists with default false; every explicit scope list (agents
and templates) gains ``web:search``; an empty list stays empty ("all");
no opt-in scope is granted.
Down: sealed rows leave the fleet first (runtime kind ``manual``, paused,
token hash cleared), ``web:search`` goes from the lists without ever leaving
one empty, the column goes.
"""
from __future__ import annotations

import json
import uuid

import sqlalchemy as sa

from tests.test_chat_record_migration_0229 import _load, _run

OPT_IN = {"comms:talk", "chats:read", "requests:create"}


def _columns(conn, table: str) -> set[str]:
    return {c["name"] for c in sa.inspect(conn).get_columns(table)}


def _scopes(conn, table: str) -> dict[str, list]:
    rows = conn.execute(sa.text(f"SELECT id, scopes FROM {table}")).all()
    return {r[0]: (json.loads(r[1]) if r[1] is not None else None) for r in rows}


def _setup(conn):
    conn.execute(sa.text(
        "CREATE TABLE agents (id CHAR(32) PRIMARY KEY, scopes JSON, agent_runtime VARCHAR, "
        "operational_mode VARCHAR, agent_token_hash VARCHAR)"
    ))
    conn.execute(sa.text("CREATE TABLE agent_templates (id CHAR(32) PRIMARY KEY, scopes JSON)"))
    ids = {k: uuid.uuid4().hex for k in ("explicit", "empty", "null", "has", "tmpl", "tmpl_empty")}
    rows = [
        (ids["explicit"], json.dumps(["tasks:read", "chat:write"])),
        (ids["empty"], json.dumps([])),
        (ids["null"], None),
        (ids["has"], json.dumps(["web:search", "tasks:read"])),
    ]
    for row_id, scopes in rows:
        conn.execute(sa.text(
            "INSERT INTO agents (id, scopes, agent_runtime, operational_mode, agent_token_hash) "
            "VALUES (:i, :s, 'cli-bridge', 'active', 'salt:hash')"
        ), {"i": row_id, "s": scopes})
    conn.execute(sa.text("INSERT INTO agent_templates (id, scopes) VALUES (:i, :s)"),
                 {"i": ids["tmpl"], "s": json.dumps(["knowledge:read"])})
    conn.execute(sa.text("INSERT INTO agent_templates (id, scopes) VALUES (:i, :s)"),
                 {"i": ids["tmpl_empty"], "s": json.dumps([])})
    return ids


def test_upgrade_then_downgrade():
    rev = _load("0232_agent_sealed_and_web_search")
    assert rev.down_revision == "0231_omp_usage_session_uuid"
    engine = sa.create_engine("sqlite://")
    with engine.begin() as conn:
        ids = _setup(conn)

        _run(conn, rev, "upgrade")
        assert "sealed" in _columns(conn, "agents")
        assert {r[0] for r in conn.execute(sa.text("SELECT sealed FROM agents")).all()} == {0}
        agents = _scopes(conn, "agents")
        assert agents[ids["explicit"]] == ["tasks:read", "chat:write", "web:search"]
        assert agents[ids["empty"]] == []  # "all" already holds it
        assert agents[ids["null"]] is None
        assert agents[ids["has"]] == ["web:search", "tasks:read"]  # not doubled
        tmpls = _scopes(conn, "agent_templates")
        assert tmpls[ids["tmpl"]] == ["knowledge:read", "web:search"]
        assert tmpls[ids["tmpl_empty"]] == []
        for lists in (agents, tmpls):
            for scopes in lists.values():
                assert not (set(scopes or []) & OPT_IN)

        # A sealed place created after the upgrade, and an agent whose list is
        # only the new scope.
        sealed_id, only_id = uuid.uuid4().hex, uuid.uuid4().hex
        conn.execute(sa.text(
            "INSERT INTO agents (id, scopes, agent_runtime, operational_mode, agent_token_hash, sealed) "
            "VALUES (:i, :s, 'cli-bridge', 'active', 'salt:hash', 1)"
        ), {"i": sealed_id, "s": json.dumps(["tasks:read", "chat:session"])})
        conn.execute(sa.text(
            "INSERT INTO agents (id, scopes, agent_runtime, operational_mode, agent_token_hash, sealed) "
            "VALUES (:i, :s, 'cli-bridge', 'active', 'salt:hash', 0)"
        ), {"i": only_id, "s": json.dumps(["web:search"])})

        _run(conn, rev, "downgrade")
        assert "sealed" not in _columns(conn, "agents")
        row = conn.execute(sa.text(
            "SELECT agent_runtime, operational_mode, agent_token_hash FROM agents WHERE id = :i"
        ), {"i": sealed_id}).one()
        assert tuple(row) == ("manual", "paused", None)
        other = conn.execute(sa.text(
            "SELECT agent_runtime, operational_mode, agent_token_hash FROM agents WHERE id = :i"
        ), {"i": ids["explicit"]}).one()
        assert tuple(other) == ("cli-bridge", "active", "salt:hash")
        agents = _scopes(conn, "agents")
        assert agents[ids["explicit"]] == ["tasks:read", "chat:write"]
        assert agents[ids["has"]] == ["tasks:read"]
        assert agents[ids["empty"]] == []
        # Never emptied: [] would mean "all scopes" to the old code.
        assert agents[only_id] == ["web:search"]
        assert _scopes(conn, "agent_templates")[ids["tmpl"]] == ["knowledge:read"]

        # Up again works (the way back is repeatable).
        _run(conn, rev, "upgrade")
        assert "sealed" in _columns(conn, "agents")

