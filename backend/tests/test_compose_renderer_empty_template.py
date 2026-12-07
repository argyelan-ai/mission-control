"""The first agent in an EMPTY template (19.08.2026).

Why this template exists: `docker/docker-compose.agents.yml` is extended at
runtime. As long as it was under version control, every
commit also published its author's fleet — agent names, customer and
project references. So what ships is `docker-compose.agents.example.yml`
WITHOUT agents; `setup.sh` creates the own copy from it (`start-all.sh`
steps in if it is missing after all).

The catch: a bare `services:` is invalid Compose ("services must be
a mapping", verified live), so the empty mapping `services: {}` stands there.
That is exactly what the renderer did NOT find before — it appended the first agent to the
end of the file, behind `networks:`/`volumes:`, where it ends up as a top-level key
and destroys the file.
"""
import re
from pathlib import Path

import yaml

from app.services.compose_renderer import (
    _insert_new_agent_blocks,
    prune_compose_agent_block,
)


# The REAL shipped template is checked, not a hand copy. A copy
# in the test drifts (it already did: without the comment block, without the
# kimi/omp/openclaude anchors) and then proves nothing about what
# people actually download.
_REPO_ROOT = Path(__file__).resolve().parents[2]
EXAMPLE_TEMPLATE_PATH = _REPO_ROOT / "docker" / "docker-compose.agents.example.yml"
EMPTY_TEMPLATE = EXAMPLE_TEMPLATE_PATH.read_text(encoding="utf-8")


def _render(template: str, agents):
    return _insert_new_agent_blocks(template, agents, vault_writers=set())


def test_first_agent_lands_inside_services_not_at_file_end():
    out = _render(EMPTY_TEMPLATE, [("alpha", "mc-claude-agent:latest")])

    data = yaml.safe_load(out)
    assert "mc-agent-alpha" in data["services"], out
    # The siblings must not get lost or shifted along the way.
    assert "networks" in data and "volumes" in data


def test_empty_map_marker_is_removed():
    """`services: {}` must not stay above real entries — YAML
    would then take the empty mapping and ignore everything below it."""
    out = _render(EMPTY_TEMPLATE, [("alpha", None)])

    assert "services: {}" not in out
    assert yaml.safe_load(out)["services"]["mc-agent-alpha"] is not None


def test_second_agent_joins_the_first():
    once = _render(EMPTY_TEMPLATE, [("alpha", None)])
    twice = _insert_new_agent_blocks(once, [("beta", None)], vault_writers=set())

    services = yaml.safe_load(twice)["services"]
    assert set(services) == {"mc-agent-alpha", "mc-agent-beta"}


def test_result_stays_valid_yaml():
    out = _render(EMPTY_TEMPLATE, [("alpha", None), ("beta", None)])
    yaml.safe_load(out)  # raises if the structure is broken


def test_plain_services_header_still_works():
    """Bestehende Dateien tragen `services:` mit Eintraegen — unveraendert."""
    filled = EMPTY_TEMPLATE.replace(
        "services: {}",
        "services:\n"
        "  mc-agent-vorhanden:\n"
        "    <<: *claude-agent-base\n"
        "    container_name: mc-agent-vorhanden\n",
    )
    out = _insert_new_agent_blocks(filled, [("neu", None)], vault_writers=set())

    services = yaml.safe_load(out)["services"]
    assert "mc-agent-vorhanden" in services and "mc-agent-neu" in services


def test_example_template_shipped_in_the_repo_is_agent_free():
    """The shipped template must contain NO agents — that is the whole
    purpose of the separation."""
    assert EXAMPLE_TEMPLATE_PATH.exists(), f"Vorlage fehlt: {EXAMPLE_TEMPLATE_PATH}"

    text = EXAMPLE_TEMPLATE_PATH.read_text(encoding="utf-8")
    data = yaml.safe_load(text)
    assert data.get("services") in ({}, None), (
        f"Die ausgelieferte Vorlage enthaelt Agenten: {list((data.get('services') or {}))}"
    )

    # An empty ``services`` alone is not enough: a ``container_name`` in
    # one of the ``x-`` anchors does not show up there, but still names an
    # agent. (A COMMENTED-OUT block escapes both checks — that
    # one is caught by scripts/privacy-scan.py via the name itself.))
    container_names = re.findall(r"^\s*container_name:\s*(\S+)", text, re.M)
    assert not container_names, f"container_name in der Vorlage: {container_names}"




def test_full_cycle_empty_to_agent_and_back_stays_valid_compose():
    """The way back: empty → one agent → deleted → valid Compose again.

    ``_insert_new_agent_blocks`` replaces the empty mapping at the first
    agent with a bare ``services:``. If the last agent is deleted afterwards
    (``prune_compose_agent_block``, called on delete and
    archive), exactly this bare ``services:`` remains — and that
    is invalid Compose ("services must be a mapping"). After that EVERY compose command
    fails: start-all.sh step 3, the container recreate,
    the runtime switch.
    """
    with_agent = _render(EMPTY_TEMPLATE, [("alpha", None)])
    pruned, removed = prune_compose_agent_block(with_agent, "alpha")

    assert removed, "the block was not found at all"
    data = yaml.safe_load(pruned)
    assert isinstance(data.get("services"), dict), (
        "services must stay a mapping, otherwise docker compose rejects the "
        f"Datei ab. Ergebnis:\n{pruned}"
    )
    assert data["services"] == {}, data["services"]
    # The siblings must survive the way back.
    assert "networks" in data and "volumes" in data


def test_the_explainer_comment_does_not_outlive_its_own_truth():
    """The comment explains why an empty mapping stands there.

    If it stood BELOW `services: {}`, after the first agent it would stay forever
    above the real blocks and describe a state that no longer
    exists. So it belongs above the line — outside the
    area the splice touches.
    """
    marker = "After the first agent your own blocks go here"
    services_line = "services: {}"
    assert EMPTY_TEMPLATE.index(marker) < EMPTY_TEMPLATE.index(services_line), (
        "the explainer comment stands below `services: {}`"
    )

    out = _render(EMPTY_TEMPLATE, [("alpha", None)])
    lines = out.splitlines()
    comment_at = next(i for i, l in enumerate(lines) if marker in l)
    services_at = next(i for i, l in enumerate(lines) if l.rstrip() == "services:")
    agent_at = next(i for i, l in enumerate(lines) if l.strip() == "mc-agent-alpha:")

    assert comment_at < services_at < agent_at, (
        "after the first agent the comment stands in the middle of the "
        f"services-Sektion:\n{out}"
    )
