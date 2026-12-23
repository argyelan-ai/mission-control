"""The two switches of the chat core (ADR-117) reach the containers.

docker-compose.yml lists every variable by hand, there is no ``env_file``: a
value set only in ``.env`` never arrives. The agents' containers have a
compose file of their own, and a sealed place takes no ``${…}`` in it.
"""
from __future__ import annotations

from pathlib import Path

import pytest
import yaml

from app.config import settings
from app.services import sealed_places
from app.services.compose_renderer import OMP_IMAGE, _build_new_agent_block, _rewrite_compose

REPO_ROOT = Path(__file__).resolve().parents[2]
JOURNAL = "OMP_ACP_CHAT_JOURNAL"
LINE = f"{JOURNAL}=${{{JOURNAL}:-0}}"
MAIN = {
    "CHAT_RECORD_ENABLED": "${CHAT_RECORD_ENABLED:-false}",
    "CHAT_CORE_MODE": "${CHAT_CORE_MODE:-off}",
    JOURNAL: f"${{{JOURNAL}:-0}}",
    "OMP_ACP_CHAT_MAX_OPEN": "${OMP_ACP_CHAT_MAX_OPEN:-}",
}

_FLEET = """\
services:
  mc-agent-alpha:
    image: mc-omp-agent:latest
    environment:
      - AGENT_NAME=alpha
  mc-agent-gamma:
    image: mc-claude-agent:latest
    environment:
      - AGENT_NAME=gamma
"""


def _env(content: str, slug: str) -> list[str]:
    return yaml.safe_load(content)["services"][f"mc-agent-{slug}"]["environment"]


@pytest.mark.parametrize("service", ["backend", "mc-worker"])
@pytest.mark.parametrize("name", MAIN)
def test_mcs_own_containers_get_the_switches(service, name):
    compose = yaml.safe_load((REPO_ROOT / "docker-compose.yml").read_text(encoding="utf-8"))
    assert compose["services"][service]["environment"].get(name) == MAIN[name]


def test_everything_is_off_and_env_example_says_so():
    fields = type(settings).model_fields
    assert (fields["chat_core_mode"].default, fields["omp_acp_chat_journal"].default) == ("off", False)
    lines = (REPO_ROOT / ".env.example").read_text(encoding="utf-8").splitlines()
    assert {"CHAT_RECORD_ENABLED=false", "CHAT_CORE_MODE=off", f"{JOURNAL}=0"} <= set(lines)


def test_an_omp_agent_gets_the_journal_switch_and_nobody_else(monkeypatch):
    monkeypatch.setattr(settings, "omp_driver_default", "acp")
    once = _rewrite_compose(_FLEET, {})
    assert LINE in _env(once, "alpha")
    assert "OMP_ACP_CHAT_MAX_OPEN=${OMP_ACP_CHAT_MAX_OPEN:-}" in _env(once, "alpha"), "the way to lower it"
    assert not [e for e in _env(once, "gamma") if JOURNAL in e]
    assert _rewrite_compose(once, {}) == once
    assert LINE in _build_new_agent_block("delta", OMP_IMAGE, False)


def test_the_value_stays_in_env_so_that_off_is_off_again(monkeypatch):
    """Written out, the renderer would keep yesterday's value as a manual
    one, and the switch could be turned on but never off."""
    monkeypatch.setattr(settings, "omp_driver_default", "acp")
    monkeypatch.setattr(settings, "omp_acp_chat_journal", True)
    assert LINE in _env(_rewrite_compose(_FLEET, {}), "alpha")


def test_one_agent_can_be_set_by_hand(monkeypatch):
    monkeypatch.setattr(settings, "omp_driver_default", "acp")
    by_hand = _FLEET.replace("AGENT_NAME=alpha", f"AGENT_NAME=alpha\n      - {JOURNAL}=1")
    env = _env(_rewrite_compose(by_hand, {}), "alpha")
    assert [e for e in env if JOURNAL in e] == [f"{JOURNAL}=1"]


def test_without_the_chat_daemon_there_is_no_journal(monkeypatch):
    monkeypatch.setattr(settings, "omp_driver_default", "native")
    assert not [e for e in _env(_rewrite_compose(_FLEET, {}), "alpha") if JOURNAL in e]


@pytest.mark.parametrize("on, expected", [(True, {JOURNAL: "1"}), (False, {})])
def test_a_sealed_place_gets_the_value_itself(monkeypatch, on, expected):
    monkeypatch.setattr(settings, "omp_acp_chat_journal", on)
    assert sealed_places.journal_environment() == expected


@pytest.mark.parametrize("count, expected", [("", {}), (" 2 ", {"OMP_ACP_CHAT_MAX_OPEN": "2"}), ("0", {}), ("many", {})])
def test_a_sealed_place_gets_the_number_of_open_chats(monkeypatch, count, expected):
    monkeypatch.setattr(settings, "omp_acp_chat_journal", False)
    monkeypatch.setattr(settings, "omp_acp_chat_max_open", count)
    assert sealed_places.journal_environment() == expected
