"""The own agents file must exist BEFORE anybody creates an agent.

`docker/docker-compose.agents.yml` is no longer under version control.
On a fresh installation it used to be created only in `start-all.sh` —
far too late: the flow in `docs/setup/first-agent.md` binds a runtime in step
5.1, `agent_runtime_switch` calls `write_compose_agents`, and
`render_compose_agents` aborted with `FileNotFoundError`. Provisioning reports
such an error, per its own docstring, only to the BackgroundTask logger — the
user saw a silent non-effect.

Two layers against this, both checked here:
    1. `setup.sh` creates the file from the template (like it already does `.env` from
          `.env.example`) — the visible, documented way.
    2. The renderer falls back to the template itself instead of failing
          hard — the safety net for everyone who does not run `setup.sh`
          (`docker compose up -d` straight from the README quick start).
"""
from __future__ import annotations

import os
import subprocess
from pathlib import Path
from unittest.mock import patch

import pytest
import yaml

from app.services.compose_renderer import (
    COMPOSE_TEMPLATE_FILENAME,
    DEFAULT_COMPOSE_PATH,
    DEFAULT_COMPOSE_TEMPLATE_PATH,
    render_compose_agents,
)

_REPO_ROOT = Path(__file__).resolve().parents[2]
_SHIPPED_TEMPLATE = _REPO_ROOT / "docker" / COMPOSE_TEMPLATE_FILENAME
ENSURE_SH = _REPO_ROOT / "scripts" / "ensure-agents-yml.sh"


@pytest.fixture(autouse=True)
def _patch_compose_redis(fake_redis):
    async def _get_redis():
        return fake_redis

    with patch("app.services.compose_renderer.get_redis", _get_redis):
        yield


# ── Schicht 2: der Renderer ──────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_render_uses_the_template_when_the_own_file_is_missing(
    async_session, tmp_path: Path
):
    """If the own file is missing, the renderer renders from the template next to it —
    instead of aborting with FileNotFoundError and leaving the user in the
    dark."""
    target = tmp_path / "docker-compose.agents.yml"
    (tmp_path / COMPOSE_TEMPLATE_FILENAME).write_text(
        _SHIPPED_TEMPLATE.read_text(encoding="utf-8"), encoding="utf-8"
    )
    assert not target.exists()

    rendered = await render_compose_agents(async_session, compose_path=target)

    data = yaml.safe_load(rendered)
    assert isinstance(data.get("services"), dict), rendered
    # The renderer does not write — write_compose_agents does that.
    assert not target.exists()


@pytest.mark.asyncio
async def test_render_still_fails_loudly_when_template_is_gone_too(
    async_session, tmp_path: Path
):
    """Without a file AND without a template it stays an error — but one that
    names both searched paths."""
    target = tmp_path / "docker-compose.agents.yml"

    with patch(
        "app.services.compose_renderer.DEFAULT_COMPOSE_TEMPLATE_PATH",
        tmp_path / "does-not-exist.yml",
    ):
        with pytest.raises(FileNotFoundError) as exc:
            await render_compose_agents(async_session, compose_path=target)

    message = str(exc.value)
    assert "docker-compose.agents.yml" in message
    assert COMPOSE_TEMPLATE_FILENAME in message


def test_default_template_path_points_at_the_shipped_file():
    """The constant must sit next to the own file — otherwise the
    fallback hits nothing on a real installation."""
    assert DEFAULT_COMPOSE_TEMPLATE_PATH.name == COMPOSE_TEMPLATE_FILENAME
    assert DEFAULT_COMPOSE_TEMPLATE_PATH.parent == DEFAULT_COMPOSE_PATH.parent
    assert _SHIPPED_TEMPLATE.exists(), f"template missing from the repo: {_SHIPPED_TEMPLATE}"


# ── Schicht 1: setup.sh ──────────────────────────────────────────────────────


def _run_setup_sh(workdir: Path) -> subprocess.CompletedProcess:
    """Run setup.sh in a throwaway copy of the project.

    Only what the script touches is copied: `.env.example` and `docker/`.
    `scripts/init-mc-deliverables-dirs.sh` is deliberately missing — the script
    then skips that step (`[ -x ... ]`), so it creates nothing under
    the real HOME.
    """
    (workdir / "docker").mkdir(parents=True, exist_ok=True)
    (workdir / ".env.example").write_text(
        (_REPO_ROOT / ".env.example").read_text(encoding="utf-8"), encoding="utf-8"
    )
    (workdir / "docker" / COMPOSE_TEMPLATE_FILENAME).write_text(
        _SHIPPED_TEMPLATE.read_text(encoding="utf-8"), encoding="utf-8"
    )
    # setup.sh delegiert an dieselbe Vorrichtung wie start-all.sh.
    (workdir / "scripts").mkdir(exist_ok=True)
    (workdir / "scripts" / "ensure-agents-yml.sh").write_text(
        ENSURE_SH.read_text(encoding="utf-8"), encoding="utf-8"
    )
    return subprocess.run(
        ["bash", str(_REPO_ROOT / "setup.sh")],
        cwd=workdir,
        capture_output=True,
        text=True,
        timeout=120,
        env={**os.environ, "HOME": str(workdir)},
    )


def test_setup_sh_creates_the_own_agents_file_from_the_template(tmp_path: Path):
    """Fresh installation: after `./setup.sh` the own file is there —
    valid Compose, without a single agent."""
    proc = _run_setup_sh(tmp_path)
    assert proc.returncode == 0, proc.stderr or proc.stdout

    own = tmp_path / "docker" / "docker-compose.agents.yml"
    assert own.exists(), (
        "setup.sh did not create the own agents file — the first "
        f"runtime switch then fails silently.\n{proc.stdout}"
    )
    data = yaml.safe_load(own.read_text(encoding="utf-8"))
    assert isinstance(data.get("services"), dict)
    assert data["services"] == {}, "the fresh copy must carry no agents"


def test_setup_sh_never_overwrites_an_existing_fleet(tmp_path: Path):
    """Second run (update): the own fleet stays untouched — otherwise
    the operator's agents would be gone."""
    (tmp_path / "docker").mkdir(parents=True, exist_ok=True)
    own = tmp_path / "docker" / "docker-compose.agents.yml"
    meins = "services:\n  mc-agent-meiner:\n    image: mc-claude-agent:latest\n"
    own.write_text(meins, encoding="utf-8")

    proc = _run_setup_sh(tmp_path)
    assert proc.returncode == 0, proc.stderr or proc.stdout
    assert own.read_text(encoding="utf-8") == meins


# ── The shared helper behind setup.sh and start-all.sh ─────────────


def _run_ensure(workdir: Path) -> subprocess.CompletedProcess:
    return subprocess.run(
        ["bash", str(ENSURE_SH)],
        cwd=workdir, capture_output=True, text=True, timeout=60,
    )


def test_ensure_script_creates_the_file_from_the_template(tmp_path: Path):
    (tmp_path / "docker").mkdir()
    (tmp_path / "docker" / COMPOSE_TEMPLATE_FILENAME).write_text(
        _SHIPPED_TEMPLATE.read_text(encoding="utf-8"), encoding="utf-8"
    )
    proc = _run_ensure(tmp_path)
    assert proc.returncode == 0, proc.stderr
    assert (tmp_path / "docker" / "docker-compose.agents.yml").exists()


def test_ensure_script_keeps_an_existing_file(tmp_path: Path):
    (tmp_path / "docker").mkdir()
    own = tmp_path / "docker" / "docker-compose.agents.yml"
    own.write_text("services:\n  mc-agent-meiner: {}\n", encoding="utf-8")
    (tmp_path / "docker" / COMPOSE_TEMPLATE_FILENAME).write_text(
        "services: {}\n", encoding="utf-8"
    )
    assert _run_ensure(tmp_path).returncode == 0
    assert "mc-agent-meiner" in own.read_text(encoding="utf-8")


def test_ensure_script_fails_loudly_when_the_template_is_gone(tmp_path: Path):
    """Do not warn and carry on: start-all.sh would otherwise run on until step 3
    and die there on a raw compose error that overwrites the helpful
    message from before."""
    (tmp_path / "docker").mkdir()
    proc = _run_ensure(tmp_path)
    assert proc.returncode != 0, "the script only warned and carried on"
    assert COMPOSE_TEMPLATE_FILENAME in (proc.stderr + proc.stdout)


def test_start_all_stops_instead_of_warning_and_continuing():
    """The caller must not swallow the error."""
    text = (_REPO_ROOT / "scripts" / "start-all.sh").read_text(encoding="utf-8")
    assert "ensure-agents-yml.sh" in text, "start-all.sh does not use the helper"
    assert "WARNUNG: weder" not in text, "start-all.sh still warns and carries on"  # lang-de-ok


# ── The docs must know the separation ───────────────────────────────────────


@pytest.mark.parametrize(
    "doc",
    ["README.md", "docs/setup/first-agent.md", "docs/setup/updating.md"],
)
def test_user_facing_docs_explain_the_template(doc: str):
    """No user-facing document mentioned the template — they only named
    the file that does not exist at all on a fresh installation."""
    text = (_REPO_ROOT / doc).read_text(encoding="utf-8")
    if "docker-compose.agents.yml" not in text:
        pytest.skip(f"{doc} does not talk about the agents compose")
    assert COMPOSE_TEMPLATE_FILENAME in text, (
        f"{doc} names the own file but not the shipped template"
    )


@pytest.mark.asyncio
async def test_render_refuses_to_fall_back_when_the_whole_dir_is_gone(
    async_session, tmp_path: Path
):
    """The only way the fallback could do harm: the `docker/`
    directory is gone in the backend container (mount lost), the own
    file therefore looks "absent", and a render from the template
    would replace the real fleet with a freshly generated one — hand mounts gone.
    So if the directory is missing, we do NOT render.
    """
    target = tmp_path / "does-not-exist" / "docker-compose.agents.yml"

    # The template is explicitly PRESENT — only this way the test checks the
    # directory guard and not, by chance, a missing template.
    with patch(
        "app.services.compose_renderer.DEFAULT_COMPOSE_TEMPLATE_PATH",
        _SHIPPED_TEMPLATE,
    ):
        with pytest.raises(FileNotFoundError) as exc:
            await render_compose_agents(async_session, compose_path=target)

    assert "does-not-exist" in str(exc.value)


# ── The file describes the own fleet — it concerns nobody else ────────────


def test_ensure_script_creates_the_file_unreadable_for_others(tmp_path: Path):
    """`cp` takes over the umask, so the file usually stayed 644 —
    world-readable. Three lines further the same script sets `chmod 600` for
    `docker/.env.shared`; here agent names, customer and project references
    and mount paths are in it, so the same standard."""
    (tmp_path / "docker").mkdir()
    (tmp_path / "docker" / COMPOSE_TEMPLATE_FILENAME).write_text(
        _SHIPPED_TEMPLATE.read_text(encoding="utf-8"), encoding="utf-8"
    )
    assert _run_ensure(tmp_path).returncode == 0

    mode = (tmp_path / "docker" / "docker-compose.agents.yml").stat().st_mode & 0o777
    assert mode == 0o600, f"mode {oct(mode)} instead of 0o600"


def test_ensure_script_tightens_a_file_that_is_already_there(tmp_path: Path):
    """Existing installations: the file has been sitting there with 644 for months.
    start-all.sh runs through here on every start, so it is
    tightened along the way — without touching its content."""
    (tmp_path / "docker").mkdir()
    own = tmp_path / "docker" / "docker-compose.agents.yml"
    meins = "services:\n  mc-agent-meiner: {}\n"
    own.write_text(meins, encoding="utf-8")
    own.chmod(0o644)
    (tmp_path / "docker" / COMPOSE_TEMPLATE_FILENAME).write_text(
        "services: {}\n", encoding="utf-8"
    )

    assert _run_ensure(tmp_path).returncode == 0
    assert own.stat().st_mode & 0o777 == 0o600
    assert own.read_text(encoding="utf-8") == meins


@pytest.mark.asyncio
async def test_renderer_writes_the_file_unreadable_for_others(
    async_session, tmp_path: Path
):
    """The renderer rewrites the file on every agent and every
    runtime switch — without `chmod` the hardening would be gone after the first
    write. The backup copy carries the same content and
    therefore the same mode."""
    from app.services.compose_renderer import write_compose_agents

    target = tmp_path / "docker-compose.agents.yml"
    target.write_text(
        "services:\n  mc-agent-alt:\n    image: mc-claude-agent:latest\n",
        encoding="utf-8",
    )
    target.chmod(0o644)

    result = await write_compose_agents(async_session, compose_path=target)
    assert result["changed"] == "true", result

    assert target.stat().st_mode & 0o777 == 0o600
    backup = Path(result["backup"])
    assert backup.exists()
    assert backup.stat().st_mode & 0o777 == 0o600, "die .bak traegt dieselbe Flotte"
