"""What the shipped template promises to a fresh installation.

Two things that never stand out on the machine of their author:

1. **The anchors carried bare image names.** `compose_renderer` sets
   `MC_AGENT_IMAGE_PREFIX` by default to the published registry, but the
   template said `image: mc-claude-agent:latest`. An agent without a
   resolved image inherits its name via `<<: *anchor` — and with it a
   tag that exists in no registry: `pull access denied`.
2. **A variable without default and without an entry in `.env.example`** makes
   compose warn on EVERY call ("variable is not set"). On a fresh
   installation that is the first thing one gets to see.
"""
from __future__ import annotations

import os
import re
import shutil
import subprocess
from pathlib import Path

import pytest
import yaml

from app.services.compose_renderer import (
    CLAUDE_IMAGE,
    KIMI_IMAGE,
    OMP_IMAGE,
    OPENCLAUDE_IMAGE,
)

_REPO_ROOT = Path(__file__).resolve().parents[2]
TEMPLATE = _REPO_ROOT / "docker" / "docker-compose.agents.example.yml"
ENV_EXAMPLE = _REPO_ROOT / ".env.example"

# Anchor → the image that the renderer resolves for the same harness.
ANCHORS = {
    "x-claude-agent-base": CLAUDE_IMAGE,
    "x-openclaude-agent-base": OPENCLAUDE_IMAGE,
    "x-omp-agent-base": OMP_IMAGE,
    "x-kimi-agent-base": KIMI_IMAGE,
}

_HAS_COMPOSE = (
    shutil.which("docker") is not None
    and subprocess.run(
        ["docker", "compose", "version"], capture_output=True
    ).returncode == 0
)
_needs_compose = pytest.mark.skipif(
    not _HAS_COMPOSE, reason="docker compose not available"
)


def _resolved_images(workdir: Path, env: dict[str, str]) -> dict[str, str]:
    """Let `docker compose` resolve the template and pull the finished image
    out per anchor — via a service that inherits the anchor, because
    that is exactly how an agent without its own image inherits its name."""
    probe = TEMPLATE.read_text(encoding="utf-8")
    services = "\n".join(
        f"  probe-{i}:\n    <<: *{anchor.removeprefix('x-')}\n"
        for i, anchor in enumerate(ANCHORS)
    )
    probe = probe.replace("services: {}", "services:\n" + services, 1)

    # The anchors load `docker/.env.shared` relative to the project directory —
    # on a running installation start-all.sh creates it.
    (workdir / "docker").mkdir(parents=True, exist_ok=True)
    (workdir / "docker" / ".env.shared").write_text("", encoding="utf-8")
    out = subprocess.run(
        ["docker", "compose", "-f", "-", "config", "--format", "json"],
        input=probe, capture_output=True, text=True, timeout=120,
        env={**os.environ, **env}, cwd=str(workdir),
    )
    assert out.returncode == 0, out.stderr
    import json

    parsed = json.loads(out.stdout)["services"]
    return {
        anchor: parsed[f"probe-{i}"]["image"]
        for i, anchor in enumerate(ANCHORS)
    }


# ── 1. Image-Prefix ──────────────────────────────────────────────────────────


def test_registry_anchors_are_not_hardcoded_bare_names():
    """Static part, always runs: the two published images
    must not stand as a bare name in the template."""
    data = yaml.safe_load(TEMPLATE.read_text(encoding="utf-8"))
    for anchor in ("x-claude-agent-base", "x-openclaude-agent-base"):
        image = data[anchor]["image"]
        assert "MC_AGENT_IMAGE_PREFIX" in image, (
            f"{anchor} carries a fixed image ({image!r}) — an agent that inherits it "
            "via the anchor then looks for a tag that does not exist"
        )


def test_local_only_anchors_stay_bare():
    """omp/kimi deliberately stay local: their binaries are pinned to arm64,
    the images are never published. A prefix would send compose to
    a pull that can only fail."""
    data = yaml.safe_load(TEMPLATE.read_text(encoding="utf-8"))
    assert data["x-omp-agent-base"]["image"] == OMP_IMAGE
    assert data["x-kimi-agent-base"]["image"] == KIMI_IMAGE


@_needs_compose
def test_default_resolves_to_the_same_image_the_renderer_picks(tmp_path):
    """Without variables set, compose must build exactly the image that
    `compose_renderer` writes for the same harness — otherwise template
    and renderer point to two different images."""
    env = {k: v for k, v in os.environ.items()}
    env.pop("MC_AGENT_IMAGE_PREFIX", None)
    env.pop("MC_AGENT_IMAGE_TAG", None)
    resolved = _resolved_images(tmp_path, env)
    for anchor, expected in ANCHORS.items():
        assert resolved[anchor] == expected, anchor


@_needs_compose
def test_empty_prefix_gives_bare_local_names(tmp_path):
    """Developer mode: `MC_AGENT_IMAGE_PREFIX=""` in the `.env` falls back to
    bare local names — exactly as in the renderer."""
    resolved = _resolved_images(
        tmp_path, {"MC_AGENT_IMAGE_PREFIX": "", "MC_AGENT_IMAGE_TAG": ""}
    )
    assert resolved["x-claude-agent-base"] == "mc-claude-agent:latest"
    assert resolved["x-openclaude-agent-base"] == "mc-agent-base:latest"


# ── 2. No warning on a fresh installation ─────────────────────────


def test_every_variable_has_a_default_or_lives_in_env_example():
    """Otherwise compose warns on every call — and the first experience with
    Mission Control is a wall of 'variable is not set'."""
    text = TEMPLATE.read_text(encoding="utf-8")
    env_example = ENV_EXAMPLE.read_text(encoding="utf-8")

    # ${NAME} without ':-'/'-' default. ${HOME} comes from the shell.
    undefaulted = {
        m.group(1)
        for m in re.finditer(r"\$\{([A-Z_][A-Z0-9_]*)\}", text)
        if m.group(1) != "HOME"
    }
    missing = [
        name for name in sorted(undefaulted)
        if not re.search(rf"^#?\s*{re.escape(name)}=", env_example, re.M)
    ]
    assert not missing, (
        "variables without default and without an entry in .env.example — compose "
        f"warns about them on every call: {missing}"
    )


@_needs_compose
def test_fresh_install_sees_no_compose_warning():
    """Proof of effect instead of paper form: send the template once through `docker compose
    config`, with an empty environment, and look at warnings."""
    env = {
        k: v for k, v in os.environ.items()
        if not k.startswith(("MC_", "OLLAMA_", "OPENAI_", "TAVILY_"))
    }
    out = subprocess.run(
        ["docker", "compose", "-f", "-", "config", "-q"],
        input=TEMPLATE.read_text(encoding="utf-8"),
        capture_output=True, text=True, timeout=120, env=env,
    )
    assert out.returncode == 0, out.stderr
    warnings = [l for l in out.stderr.splitlines() if "variable is not set" in l]
    assert not warnings, "\n".join(warnings)
