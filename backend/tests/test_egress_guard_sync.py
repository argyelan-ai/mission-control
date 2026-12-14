"""ADR-114 §2 — the guard drift step (``scripts/egress-guard-sync.sh``).

The guard runs from the backend image but lives in the fleet file, so a
backend deploy does not recreate it. The step that applies the fleet file
(``scripts/start-all.sh``) recreates the guard when its image id differs from
the running backend's. A fake ``docker`` on PATH records what is asked.
"""
from __future__ import annotations

import os
import stat
import subprocess
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[2]
SCRIPT = REPO / "scripts" / "egress-guard-sync.sh"

FAKE = """#!/bin/sh
echo "$*" >> "$FAKE_LOG"
case "$*" in
  "inspect -f {{.Image}} mc-egress-guard") [ -n "$GUARD_IMAGE" ] && echo "$GUARD_IMAGE" && exit 0; exit 1 ;;
  "compose -p $EXPECT_PROJECT ps -q backend") [ -n "$BACKEND_ID" ] && echo "$BACKEND_ID"; exit 0 ;;
  "inspect -f {{.Image}} $BACKEND_ID") echo "$BACKEND_IMAGE"; exit 0 ;;
  compose*up*) exit 0 ;;
esac
exit 0
"""


def run(tmp_path: Path, guard: str, backend_id: str, backend_image: str,
        project: str | None = None) -> tuple[str, list[str]]:
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir(exist_ok=True)
    fake = bin_dir / "docker"
    fake.write_text(FAKE)
    fake.chmod(fake.stat().st_mode | stat.S_IEXEC)
    log = tmp_path / "calls.log"
    log.write_text("")
    env = dict(os.environ, PATH=f"{bin_dir}:{os.environ['PATH']}", FAKE_LOG=str(log),
               GUARD_IMAGE=guard, BACKEND_ID=backend_id, BACKEND_IMAGE=backend_image,
               EXPECT_PROJECT=project or "mission-control")
    env.pop("MC_COMPOSE_PROJECT", None)
    if project:
        env["MC_COMPOSE_PROJECT"] = project
    p = subprocess.run(["sh", str(SCRIPT)], cwd=tmp_path, env=env, capture_output=True, text=True)
    assert p.returncode == 0, p.stderr
    return p.stdout, log.read_text().splitlines()


def _recreated(calls: list[str]) -> bool:
    return any("--force-recreate egress-guard" in c for c in calls)


def test_no_guard_is_a_noop(tmp_path):
    out, calls = run(tmp_path, guard="", backend_id="b1", backend_image="sha256:new")
    assert "nothing to do" in out and not _recreated(calls)


def test_same_image_is_left_alone(tmp_path):
    out, calls = run(tmp_path, guard="sha256:same", backend_id="b1", backend_image="sha256:same")
    assert not _recreated(calls)


def test_image_difference_recreates_only_the_guard(tmp_path):
    out, calls = run(tmp_path, guard="sha256:old", backend_id="b1", backend_image="sha256:new")
    up = [c for c in calls if c.startswith("compose") and " up " in f" {c} "]
    assert len(up) == 1
    assert up[0].endswith("up -d --no-deps --force-recreate egress-guard")
    assert "--env-file docker/.env.agents" in up[0]  # the guard's tokens are interpolated from there


def test_every_compose_call_names_the_live_project(tmp_path):
    """The deploy worktree's directory name is not the project name: every
    compose call must carry -p, or it resolves another project."""
    out, calls = run(tmp_path, guard="sha256:old", backend_id="b1", backend_image="sha256:new")
    compose = [c for c in calls if c.startswith("compose")]
    assert len(compose) == 2 and _recreated(calls)
    assert all(c.startswith("compose -p mission-control ") for c in compose), compose


def test_project_name_can_be_overridden(tmp_path):
    out, calls = run(tmp_path, guard="sha256:old", backend_id="b1", backend_image="sha256:new",
                     project="mc-other")
    compose = [c for c in calls if c.startswith("compose")]
    assert len(compose) == 2 and all(c.startswith("compose -p mc-other ") for c in compose)


def test_script_has_no_compose_call_without_project():
    text = SCRIPT.read_text()
    calls = [l for l in text.splitlines() if "docker compose" in l and not l.lstrip().startswith("#")]
    assert calls and all('docker compose -p "$PROJECT"' in l for l in calls), calls


def test_backend_down_makes_no_decision(tmp_path):
    out, calls = run(tmp_path, guard="sha256:old", backend_id="", backend_image="")
    assert "left as it is" in out and not _recreated(calls)


def test_start_all_runs_the_step_after_applying_the_fleet_file():
    text = (REPO / "scripts" / "start-all.sh").read_text()
    apply_fleet = text.index("-f docker/docker-compose.agents.yml")
    assert apply_fleet < text.index("bash scripts/egress-guard-sync.sh")


@pytest.mark.parametrize("path", [SCRIPT])
def test_script_is_posix_sh(path):
    assert subprocess.run(["sh", "-n", str(path)]).returncode == 0
