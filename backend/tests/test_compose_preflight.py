"""Before `docker compose -f`, first check whether the files are readable.

`docker-compose.yml` has had this pre-check since 2026-07 — added because an
opaque compose error ("no such file or directory") cost an entire
diagnosis session: Docker Desktop single-file mounts go stale
when the host file underneath is replaced atomically (git checkout, editor save).

`docker/docker-compose.agents.yml` did not have it — and since the OSS split is
the file that can be missing at all on a fresh install. Without the
pre-check the user sees the same meaningless compose error, instead of
"run ./setup.sh".
"""
from __future__ import annotations

from pathlib import Path

from app.services.docker_agent_sync import compose_preflight_error


def _write(p: Path, text: str = "services: {}\n") -> Path:
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(text, encoding="utf-8")
    return p


def test_both_files_present_is_no_error(tmp_path):
    main = _write(tmp_path / "docker-compose.yml")
    agents = _write(tmp_path / "docker" / "docker-compose.agents.yml")
    assert compose_preflight_error(main, agents) is None


def test_missing_main_names_the_stale_mount_fix(tmp_path):
    main = tmp_path / "docker-compose.yml"
    agents = _write(tmp_path / "docker" / "docker-compose.agents.yml")
    msg = compose_preflight_error(main, agents)
    assert msg and "docker compose restart backend" in msg


def test_empty_main_counts_as_missing(tmp_path):
    """A stale bind mount reads as EMPTY, not as missing."""
    main = _write(tmp_path / "docker-compose.yml", "")
    agents = _write(tmp_path / "docker" / "docker-compose.agents.yml")
    assert compose_preflight_error(main, agents) is not None


def test_missing_agents_file_points_at_setup(tmp_path):
    """The case that this PR makes possible in the first place: the own agents file
    is missing. The message must say what to do."""
    main = _write(tmp_path / "docker-compose.yml")
    agents = tmp_path / "docker" / "docker-compose.agents.yml"
    msg = compose_preflight_error(main, agents)
    assert msg, "the missing agents compose went unnoticed"
    assert "docker-compose.agents.yml" in msg
    assert "setup.sh" in msg, msg


def test_empty_agents_file_counts_as_missing(tmp_path):
    main = _write(tmp_path / "docker-compose.yml")
    agents = _write(tmp_path / "docker" / "docker-compose.agents.yml", "")
    assert compose_preflight_error(main, agents) is not None


def test_both_call_sites_use_the_preflight():
    """The guard is useless if only one of the two callers uses it.

    Both places call `docker compose -f <main> -f <agents>`:
    `restart_docker_agent_container` (runtime switch) and the
    cli_terminal recreate path.
    """
    root = Path(__file__).resolve().parents[1] / "app"
    for rel in ("services/docker_agent_sync.py", "routers/cli_terminal.py"):
        text = (root / rel).read_text(encoding="utf-8")
        assert "compose_preflight_error" in text, f"{rel} does not check up front"
