"""Existing installations must survive the OSS split.

`docker/docker-compose.agents.yml` was in version control AND is updated at
runtime. On `git pull` to the commit that removes it from the repo,
without migration one of two things happens — both bad:

(a) If the local file matches the checked-in state exactly, git deletes it
    SILENTLY. `start-all.sh` then creates an empty one: all
    `mc-agent-*` services have vanished from the compose, together with
    hand adjustments (own mounts) that the renderer never creates again.
(b) If it differs — the normal case, it updates itself after all — it breaks
    `git pull --ff-only`. `install.sh --update` runs under
    `set -euo pipefail`, so the update fails completely.

`scripts/migrate-agents-yml.sh` solves both: `save` before the pull, `restore`
afterwards. These tests play through real git repos, no mocks.
"""
from __future__ import annotations

import os
import subprocess
from pathlib import Path

import pytest

_REPO_ROOT = Path(__file__).resolve().parents[2]
MIGRATE_SH = _REPO_ROOT / "scripts" / "migrate-agents-yml.sh"

AGENTS_REL = "docker/docker-compose.agents.yml"
BACKUP_REL = "docker/docker-compose.agents.yml.pre-oss-split"

# This is what the file looked like before the split — including a hand adjustment that the
# renderer would never create again.
FLEET_BEFORE = """\
services:
  mc-agent-meiner:
    image: mc-claude-agent:latest
    container_name: mc-agent-meiner
    volumes:
      - ${HOME}/Projekte:/workspace-ref:ro
"""
# And like this after a few weeks of runtime (the renderer has updated it).
FLEET_NOW = FLEET_BEFORE + """
  mc-agent-zweiter:
    image: mc-agent-base:latest
    container_name: mc-agent-zweiter
"""

_GIT_ENV = {
    **os.environ,
    "GIT_AUTHOR_NAME": "Test",
    "GIT_AUTHOR_EMAIL": "test@example.com",
    "GIT_COMMITTER_NAME": "Test",
    "GIT_COMMITTER_EMAIL": "test@example.com",
    "GIT_CONFIG_GLOBAL": "/dev/null",
    "GIT_CONFIG_SYSTEM": "/dev/null",
}


def _git(cwd: Path, *args: str) -> subprocess.CompletedProcess:
    return subprocess.run(
        ["git", *args], cwd=cwd, capture_output=True, text=True,
        env=_GIT_ENV, timeout=60,
    )


def _run_migration(cwd: Path, mode: str) -> subprocess.CompletedProcess:
    return subprocess.run(
        ["bash", str(MIGRATE_SH), mode], cwd=cwd, capture_output=True, text=True,
        env=_GIT_ENV, timeout=60,
    )


@pytest.fixture
def installation(tmp_path: Path) -> tuple[Path, Path]:
    """An 'upstream' repo in the before state plus a cloned installation."""
    upstream = tmp_path / "upstream"
    upstream.mkdir()
    _git(upstream, "init", "-b", "main")
    (upstream / "docker").mkdir()
    (upstream / AGENTS_REL).write_text(FLEET_BEFORE, encoding="utf-8")
    (upstream / ".gitignore").write_text("# nichts\n", encoding="utf-8")
    _git(upstream, "add", "-A")
    _git(upstream, "commit", "-m", "before: fleet in the repo")

    install = tmp_path / "install"
    assert _git(tmp_path, "clone", str(upstream), str(install)).returncode == 0

    # The split happens upstream: file out, template in, .gitignore extended.
    _git(upstream, "rm", "--quiet", AGENTS_REL)
    (upstream / "docker").mkdir(exist_ok=True)  # git cleans up the empty directory
    (upstream / "docker" / "docker-compose.agents.example.yml").write_text(
        "services: {}\n", encoding="utf-8"
    )
    (upstream / ".gitignore").write_text(f"{AGENTS_REL}\n", encoding="utf-8")
    _git(upstream, "add", "-A")
    _git(upstream, "commit", "-m", "oss: own fleet out")

    return upstream, install


def test_pull_without_migration_loses_the_fleet(installation):
    """Guard: without migration it breaks. If this test fails, the
    migration has become superfluous — then it may go."""
    _upstream, install = installation

    # Case (b): the file has been updated.
    (install / AGENTS_REL).write_text(FLEET_NOW, encoding="utf-8")
    pull = _git(install, "pull", "--ff-only")
    assert pull.returncode != 0, "git pull should have aborted"

    # Case (a): unchanged → git deletes it without a word.
    _git(install, "checkout", "--", AGENTS_REL)
    assert _git(install, "pull", "--ff-only").returncode == 0
    assert not (install / AGENTS_REL).exists(), "git kept the file after all?"


def test_modified_fleet_survives_the_update(installation):
    """The normal case (b): own, updated file — the pull goes through,
    content is preserved line for line."""
    _upstream, install = installation
    (install / AGENTS_REL).write_text(FLEET_NOW, encoding="utf-8")

    save = _run_migration(install, "save")
    assert save.returncode == 0, save.stderr

    pull = _git(install, "pull", "--ff-only")
    assert pull.returncode == 0, (
        f"Pull scheitert trotz Migration:\n{pull.stdout}\n{pull.stderr}"
    )

    restore = _run_migration(install, "restore")
    assert restore.returncode == 0, restore.stderr

    assert (install / AGENTS_REL).read_text(encoding="utf-8") == FLEET_NOW
    # The hand adjustment that the renderer never creates again is still there.
    assert "/workspace-ref:ro" in (install / AGENTS_REL).read_text(encoding="utf-8")
    # And the file is no longer tracked now.
    tracked = _git(install, "ls-files", "--error-unmatch", AGENTS_REL)
    assert tracked.returncode != 0, "the file is still in version control"


def test_untouched_fleet_is_not_silently_deleted(installation):
    """Case (a): the local file matches the checked-in state. Without
    migration git deletes it silently — with migration it stays."""
    _upstream, install = installation

    assert _run_migration(install, "save").returncode == 0
    assert _git(install, "pull", "--ff-only").returncode == 0
    assert _run_migration(install, "restore").returncode == 0

    assert (install / AGENTS_REL).exists(), "the fleet was silently deleted"
    assert (install / AGENTS_REL).read_text(encoding="utf-8") == FLEET_BEFORE


def test_second_update_is_a_no_op(installation):
    """Idempotence: after the migration the file is untracked. A further
    update must not touch it."""
    _upstream, install = installation
    (install / AGENTS_REL).write_text(FLEET_NOW, encoding="utf-8")
    _run_migration(install, "save")
    _git(install, "pull", "--ff-only")
    _run_migration(install, "restore")

    # Second run, nothing left to migrate.
    assert _run_migration(install, "save").returncode == 0
    assert _git(install, "pull", "--ff-only").returncode == 0
    assert _run_migration(install, "restore").returncode == 0
    assert (install / AGENTS_REL).read_text(encoding="utf-8") == FLEET_NOW


def test_save_leaves_the_fleet_intact_when_the_pull_never_happens(installation):
    """Abort midway: `save` ran, the pull failed. `restore` must restore the
    before state instead of letting the operator's work disappear in the
    backup."""
    _upstream, install = installation
    (install / AGENTS_REL).write_text(FLEET_NOW, encoding="utf-8")

    assert _run_migration(install, "save").returncode == 0
    # NO pull.
    assert _run_migration(install, "restore").returncode == 0

    assert (install / AGENTS_REL).read_text(encoding="utf-8") == FLEET_NOW


def test_backup_pattern_is_gitignored():
    """The backup must not lie around as an untracked file in the repo and be committed
    with the next `git add -A`."""
    check = subprocess.run(
        ["git", "check-ignore", "-q", BACKUP_REL],
        cwd=_REPO_ROOT, capture_output=True, text=True, timeout=30,
    )
    assert check.returncode == 0, f"{BACKUP_REL} is not in the .gitignore"


def test_updating_doc_names_the_migration():
    """`docs/setup/updating.md` still documents a plain `git pull` —
    the step must be there, otherwise every manual operation runs into the knife."""
    doc = (_REPO_ROOT / "docs" / "setup" / "updating.md").read_text(encoding="utf-8")
    assert "migrate-agents-yml.sh" in doc


def test_the_documented_four_commands_carry_the_fleet_across(installation, tmp_path):
    """The way most people will go: the four commands from
    `docs/setup/updating.md` — without the script, because that only arrives WITH this
    pull and cannot rescue the pull that brings it."""
    _upstream, install = installation
    (install / AGENTS_REL).write_text(FLEET_NOW, encoding="utf-8")
    aussen = tmp_path / "my-agent-fleet.yml"

    # 1. Kopie beiseite
    aussen.write_text((install / AGENTS_REL).read_text(encoding="utf-8"), encoding="utf-8")
    # 2. restore the checked-in state so the pull finds nothing
    assert _git(install, "checkout", "--", AGENTS_REL).returncode == 0
    # 3. Pull
    pull = _git(install, "pull", "--ff-only")
    assert pull.returncode == 0, f"{pull.stdout}\n{pull.stderr}"
    # 4. put the own version back
    (install / AGENTS_REL).write_text(aussen.read_text(encoding="utf-8"), encoding="utf-8")

    assert (install / AGENTS_REL).read_text(encoding="utf-8") == FLEET_NOW
    assert "/workspace-ref:ro" in (install / AGENTS_REL).read_text(encoding="utf-8")
    assert _git(install, "ls-files", "--error-unmatch", AGENTS_REL).returncode != 0


def test_updating_doc_spells_out_the_manual_commands():
    """If the manual path is not there, the user faces an aborted
    pull and a script that they do not have yet."""
    doc = (_REPO_ROOT / "docs" / "setup" / "updating.md").read_text(encoding="utf-8")
    assert f"git checkout -- {AGENTS_REL}" in doc
    assert "git pull --ff-only" in doc
