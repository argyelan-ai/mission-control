"""Proof of access to the agent browser, MC's side (ADR-088 addendum): derived
key and tokens, the client register at the gateway, the agent's own token."""
from __future__ import annotations

import hashlib
import logging
import subprocess
import sys
import uuid
from pathlib import Path

import pytest
from sqlmodel.ext.asyncio.session import AsyncSession

from app.config import settings
from app.services import browser_access as acc
from app.services import browser_sessions as svc
from app.utils import utcnow
from tests.test_browser_session_lifecycle import gw  # noqa: F401

ROOT = Path(__file__).resolve().parents[2]


def _digest(value: str) -> str:
    return hashlib.sha256(value.encode()).hexdigest()


def test_key_tokens_and_session_tokens_are_all_different_and_stable():
    one = uuid.uuid4()
    values = [
        acc.admin_headers()[acc.ADMIN_HEADER],
        acc.client_token(acc.client_id("agent", one)),
        acc.client_token(acc.client_id("chat", one)),
        svc.session_token(one),
    ]
    assert len(set(values)) == 4 and all(len(v) == 43 for v in values)
    assert acc.client_token(f"agent:{one}") == values[1]


def test_tokens_depend_on_the_server_secret(monkeypatch):
    before = acc.client_token("agent:x")
    monkeypatch.setattr(settings, "secrets_encryption_key", "another-key")
    assert acc.client_token("agent:x") != before


def test_the_gateway_speaks_the_same_names():
    text = (ROOT / "docker/cdp-browser/gateway/access.py").read_text(encoding="utf-8")
    for name in ("ADMIN_HEADER", "TOKEN_HEADER", "DIGEST_HEADER"):
        assert f'{name} = "{getattr(acc, name)}"' in text
    router = (ROOT / "docker/playwright-mcp/router.mjs").read_text(encoding="utf-8")
    assert f'TOKEN_HEADER = "{acc.TOKEN_HEADER.lower()}"' in router


def test_the_command_prints_the_digest_and_never_the_key():
    out = subprocess.run(
        [sys.executable, "-m", "app.services.browser_access"], capture_output=True, text=True, cwd=ROOT / "backend",
        env={"PATH": "/usr/bin", "SECRETS_ENCRYPTION_KEY": "k" * 43, "JWT_SECRET_KEY": "j" * 40,
             "DATABASE_URL": "sqlite+aiosqlite://", "REDIS_URL": "redis://none", "LOCAL_AUTH_TOKEN": "t" * 60},
        timeout=60,
    )
    [line] = [x for x in out.stdout.splitlines() if x.startswith("CDP_GATEWAY_ADMIN_DIGEST=")]
    assert len(line.split("=")[1]) == 64
    assert "k" * 43 not in out.stdout + out.stderr


# ── the register ──────────────────────────────────────────────────────────


async def test_every_agent_is_registered_once_and_again_after_a_gateway_restart(session: AsyncSession, gw, make_agent):
    alpha = await make_agent(name="Alpha", slug="alpha")
    await svc.lifecycle_tick(session)
    cid = f"agent:{alpha.id}"
    assert gw.clients[cid] == {"id": cid, "agent": "alpha", "digest": _digest(acc.client_token(cid))}
    assert (await svc.lifecycle_tick(session))["clients"] == 0
    gw.clients.clear()
    assert (await svc.lifecycle_tick(session))["clients"] == 1
    assert cid in gw.clients
    # Only the digest ever leaves MC.
    sent = "".join(str(r.url) + str(dict(r.headers)) for r in gw.requests)
    assert acc.client_token(cid) not in sent


async def test_an_archived_agent_goes_and_foreign_kinds_stay(session: AsyncSession, gw, make_agent):
    alpha = await make_agent(name="Alpha", slug="alpha")
    gw.clients["chat:1"] = {"id": "chat:1", "agent": None, "digest": "x"}
    await svc.lifecycle_tick(session)
    alpha.archived_at = utcnow()
    session.add(alpha)
    await session.commit()
    await svc.lifecycle_tick(session)
    assert list(gw.clients) == ["chat:1"]


async def test_a_changed_server_key_replaces_the_tokens(session: AsyncSession, gw, make_agent):
    alpha = await make_agent(name="Alpha", slug="alpha")
    gw.clients[f"agent:{alpha.id}"] = {"id": f"agent:{alpha.id}", "agent": "alpha", "digest": "old"}
    await svc.lifecycle_tick(session)
    assert gw.clients[f"agent:{alpha.id}"]["digest"] == _digest(acc.client_token(f"agent:{alpha.id}"))


@pytest.mark.parametrize("status", [404, 503])
async def test_a_gateway_without_the_register_changes_nothing(session: AsyncSession, gw, make_agent, status, caplog):
    await make_agent(name="Alpha", slug="alpha")
    gw.clients_status = status
    with caplog.at_level(logging.WARNING):
        report = await svc.lifecycle_tick(session)
    assert report["gateway"] == "ok" and report["clients"] == 0
    assert not [r for r in caplog.records if "browser_access" in r.getMessage()]


async def test_a_refused_key_is_said_once(session: AsyncSession, gw, monkeypatch, caplog):
    monkeypatch.setattr(acc, "_last_problem", None)
    gw.admin_status = 401
    with caplog.at_level(logging.WARNING):
        for _ in range(3):
            await svc.lifecycle_tick(session)
    lines = [r.getMessage() for r in caplog.records if "CDP_GATEWAY_ADMIN_DIGEST" in r.getMessage()]
    assert len(lines) == 1 and acc.admin_headers()[acc.ADMIN_HEADER] not in lines[0]


# ── an agent fetches its own token ────────────────────────────────────────


async def test_an_agent_gets_its_own_token_and_only_with_its_mc_token(client, make_agent):
    from app.auth import generate_agent_token

    seen = {}
    for name in ("alpha", "beta"):
        raw, token_hash = generate_agent_token()
        agent = await make_agent(name=name, slug=name, agent_token_hash=token_hash)
        r = await client.get("/api/v1/agent/browser/token", headers={"Authorization": f"Bearer {raw}"})
        assert r.status_code == 200 and r.headers["cache-control"] == "no-store"
        assert r.json() == {"header": acc.TOKEN_HEADER, "token": acc.client_token(f"agent:{agent.id}")}
        seen[agent.slug] = r.json()["token"]
    assert seen["alpha"] != seen["beta"]
    assert (await client.get("/api/v1/agent/browser/token")).status_code in (401, 403)


async def test_the_live_view_sends_mcs_key(monkeypatch):
    from app.routers import browser_live as bl

    sent = []

    class Client:
        def __init__(self, **kw):
            sent.append(kw.get("headers"))

        async def __aenter__(self):
            raise RuntimeError("stop here")

        async def __aexit__(self, *exc):
            return False

    monkeypatch.setattr(bl.httpx, "AsyncClient", Client)
    with pytest.raises(RuntimeError):
        await bl._list_page_targets()
    await bl._gateway_owned_ids("alpha")
    await bl._gateway_assigned_ids()
    assert sent == [acc.admin_headers()] * 3
