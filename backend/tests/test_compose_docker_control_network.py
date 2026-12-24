"""The Docker control service is reachable by the two services that need it, and
by nothing else.

Found 24.12.2026: the proxy stood on the default network, together with every
agent container. It has no sign-in and allows exec in any container, so whoever
could open a connection to it could act as the backend. "Only reachable on the
internal compose network" (ADR-047) was true and not enough: the agents, which
run commands by design, are on that network too.
"""
from pathlib import Path

import pytest
import yaml

REPO_ROOT = Path(__file__).resolve().parents[2]
COMPOSE = yaml.safe_load((REPO_ROOT / "docker-compose.yml").read_text(encoding="utf-8"))
PROXY = "docker-socket-proxy"
CONTROL = "docker-control"
USERS = {"backend", "mc-worker"}


def _networks(service: dict) -> set[str]:
    # No `networks:` means the default one, for a list and a mapping alike.
    return set(service.get("networks") or ["default"])


def test_the_proxy_stands_on_its_own_network_only():
    assert _networks(COMPOSE["services"][PROXY]) == {CONTROL}


def test_nobody_but_its_users_is_on_that_network():
    there = {name for name, s in COMPOSE["services"].items() if CONTROL in _networks(s)}
    assert there == USERS | {PROXY}


def test_whoever_is_told_the_address_can_reach_it():
    told = {
        name
        for name, s in COMPOSE["services"].items()
        if PROXY in str(dict(s.get("environment") or {}).get("DOCKER_HOST", ""))
    }
    assert told == USERS


@pytest.mark.parametrize("name", sorted(USERS))
def test_its_users_keep_the_default_network(name):
    # Naming one network takes a service off the default one: without this line
    # the backend would lose the database and every agent would lose the backend.
    assert "default" in _networks(COMPOSE["services"][name])


def test_the_network_leads_nowhere_and_has_no_fixed_name():
    net = COMPOSE["networks"][CONTROL]
    assert net.get("internal") is True
    # A fixed or external name would let another compose file join it by name.
    assert "name" not in net and "external" not in net
    assert not COMPOSE["services"][PROXY].get("ports")
