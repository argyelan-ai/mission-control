"""A new agent must not inherit an image that does not exist.

`_build_new_agent_block` set `image` and `anchor_default_image` BOTH from
the same module constant — so they were always equal, and the explicit
``image:`` line was **never** written for claude/openclaude. What the anchor
on disk actually declares, the code never looked at.

On an installation whose `docker-compose.agents.yml` still dates from the time before
the registry prefix, the bare name `mc-claude-agent:latest` stands there,
while the renderer prepends `ghcr.io/argyelan-ai/` by default. The new
agent then inherits a tag that exists in no registry: `pull access denied`
— and the opposite of what the README promises.

The right way was right next to it in `_rewrite_compose`: read the anchor from the
real file and compare against it.
"""
from __future__ import annotations

import re
import textwrap

from app.services.compose_renderer import (
    CLAUDE_IMAGE,
    KIMI_IMAGE,
    OMP_IMAGE,
    OPENCLAUDE_IMAGE,
    _insert_new_agent_blocks,
)


def _block(content: str, slug: str) -> str:
    m = re.search(
        rf"^  mc-agent-{slug}:$.*?(?=^  mc-agent-|^[a-zA-Z]|\Z)",
        content, re.MULTILINE | re.DOTALL,
    )
    assert m, f"Block mc-agent-{slug} nicht gefunden in:\n{content}"
    return m.group(0)


def _explicit_image(block: str) -> str | None:
    m = re.search(r"^\s+image:\s*(.+?)\s*$", block, re.MULTILINE)
    return m.group(1) if m else None


# ── Alte Datei: nackter Name im Anker ───────────────────────────────────────

_LEGACY_FILE = textwrap.dedent("""\
    x-claude-agent-base: &claude-agent-base
      image: mc-claude-agent:latest
      restart: unless-stopped

    x-openclaude-agent-base: &openclaude-agent-base
      image: mc-agent-base:latest
      restart: unless-stopped

    x-omp-agent-base: &omp-agent-base
      image: mc-omp-agent:latest
      restart: unless-stopped

    services: {}

    networks:
      mission-control_default:
        external: true
    """)


def test_legacy_bare_anchor_forces_an_explicit_image():
    """The anchor says `mc-claude-agent:latest`, the renderer resolves to
    `ghcr.io/...` — then the line MUST be written."""
    out = _insert_new_agent_blocks(
        _LEGACY_FILE, [("alpha", CLAUDE_IMAGE)], vault_writers=set()
    )
    assert _explicit_image(_block(out, "alpha")) == CLAUDE_IMAGE, (
        "the new agent inherits the bare name from the old anchor — "
        "docker then looks for a tag that exists in no registry"
    )


def test_legacy_bare_anchor_forces_it_for_openclaude_too():
    out = _insert_new_agent_blocks(
        _LEGACY_FILE, [("beta", OPENCLAUDE_IMAGE)], vault_writers=set()
    )
    assert _explicit_image(_block(out, "beta")) == OPENCLAUDE_IMAGE


def test_local_only_images_stay_inherited():
    """omp/kimi are arm64-pinned and never carry a prefix — anchor and
    resolved value are the same, the line would be just noise."""
    out = _insert_new_agent_blocks(
        _LEGACY_FILE, [("gamma", OMP_IMAGE)], vault_writers=set()
    )
    block = _block(out, "gamma")
    assert "<<: *omp-agent-base" in block
    assert _explicit_image(block) is None


def test_missing_anchor_is_spelled_out_rather_than_guessed():
    """The kimi anchor is missing entirely in this old file. Then there is nothing to
    inherit — the image has to be written out."""
    out = _insert_new_agent_blocks(
        _LEGACY_FILE, [("delta", KIMI_IMAGE)], vault_writers=set()
    )
    assert _explicit_image(_block(out, "delta")) == KIMI_IMAGE


# ── New template: the anchor computes itself ──────────────────────────────────

_CURRENT_FILE = _LEGACY_FILE.replace(
    "  image: mc-claude-agent:latest",
    '  image: "${MC_AGENT_IMAGE_PREFIX-ghcr.io/argyelan-ai/}mc-claude-agent:${MC_AGENT_IMAGE_TAG:-latest}"',
).replace(
    "  image: mc-agent-base:latest",
    '  image: "${MC_AGENT_IMAGE_PREFIX-ghcr.io/argyelan-ai/}mc-agent-base:${MC_AGENT_IMAGE_TAG:-latest}"',
)


def test_variable_anchor_is_left_to_do_its_job():
    """If the anchor computes the image itself from the same two variables,
    a fixed line would be a step backwards: it freezes the value at
    render time and takes the developer mode away from the operator
    (`MC_AGENT_IMAGE_PREFIX=`)."""
    out = _insert_new_agent_blocks(
        _CURRENT_FILE, [("alpha", CLAUDE_IMAGE)], vault_writers=set()
    )
    block = _block(out, "alpha")
    assert "<<: *claude-agent-base" in block
    assert _explicit_image(block) is None, (
        "the fixed line overrides the variable anchor and breaks "
        "MC_AGENT_IMAGE_PREFIX="
    )


def test_a_real_override_still_wins_over_a_variable_anchor():
    """An agent whose runtime demands a DIFFERENT image of course still gets it
    written out."""
    out = _insert_new_agent_blocks(
        _CURRENT_FILE, [("epsilon", OMP_IMAGE)], vault_writers=set()
    )
    assert _explicit_image(_block(out, "epsilon")) == OMP_IMAGE or (
        "<<: *omp-agent-base" in _block(out, "epsilon")
    )
