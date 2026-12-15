"""The egress guard's bindings folder: one bind source for every compose caller.

The backend writes ``docker/egress/bindings.json`` under ``MC_REPO_PATH``,
which docker-compose.yml mounts from ``<checkout the stack runs from>/docker``.
When that checkout (a deploy worktree) is not ``MC_REPO_PATH``, a relative
``./docker/egress`` source resolves on the host against each caller's
project directory: the backend's compose calls name ``MC_REPO_PATH``'s
folder (not the one it wrote), the host's ``start-all.sh`` /
``egress-guard-sync.sh`` name the deploy checkout's — the guard reads another
file (``guard_bindings`` stops the place) and compose recreates it back and
forth. ``MC_REPO_HOST_PATH`` renders the source absolute instead.
"""

from __future__ import annotations

import json
import posixpath
import shutil
import subprocess
from pathlib import Path
from unittest.mock import patch

import pytest
import yaml

from app.config import settings
from app.services import sealed_workloads as sw
from app.services.compose_renderer import render_compose_agents

REPO = Path(__file__).resolve().parents[2]
TEMPLATE = (REPO / "docker" / "docker-compose.agents.example.yml").read_text(encoding="utf-8")
SYNC_SCRIPT = REPO / "scripts" / "egress-guard-sync.sh"
START_ALL = REPO / "scripts" / "start-all.sh"


def wl(slug: str = "reader") -> sw.SealedWorkload:
    return sw.SealedWorkload(slug=slug, image="mc-sealed-probe:latest", user="10001:10001",
                             model_target="http://192.0.2.10:8000", model_id="probe-model")


@pytest.fixture(autouse=True)
def _patch_compose_redis(fake_redis):
    async def _get_redis():
        return fake_redis
    with patch("app.services.compose_renderer.get_redis", _get_redis):
        yield


def _guard_bind(text: str) -> str:
    guard = yaml.safe_load(text)["services"][sw.GUARD_SERVICE]
    binds = [v for v in guard["volumes"] if v.endswith(f":{sw.GUARD_BINDINGS_DIR}:ro")]
    assert len(binds) == 1, guard["volumes"]
    return binds[0].rsplit(f":{sw.GUARD_BINDINGS_DIR}:ro", 1)[0]


async def _render(async_session, tmp_path: Path) -> str:
    path = tmp_path / "docker-compose.agents.yml"
    path.write_text(TEMPLATE, encoding="utf-8")
    return await render_compose_agents(async_session, compose_path=path, sealed_workloads=[wl()])


def _resolve(source: str, project_dir: str) -> str:
    """What the docker daemon binds: compose resolves a relative source
    against the project directory, an absolute one stays as written."""
    return source if source.startswith("/") else posixpath.normpath(posixpath.join(project_dir, source))


# ── the render ──────────────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_default_render_is_unchanged(async_session, tmp_path, monkeypatch):
    """Empty setting (one checkout, the setup.sh default): the same relative
    source as before — no guard recreate on upgrade."""
    monkeypatch.setattr(settings, "mc_repo_host_path", "")
    assert sw.bindings_host_dir("") == "./docker/egress"
    assert _guard_bind(await _render(async_session, tmp_path)) == "./docker/egress"


@pytest.mark.asyncio
async def test_split_paths_render_the_absolute_host_folder(async_session, tmp_path, monkeypatch):
    monkeypatch.setattr(settings, "mc_repo_path", "/srv/main-checkout")
    monkeypatch.setattr(settings, "mc_repo_host_path", "/srv/deploy-checkout/")
    text = await _render(async_session, tmp_path)
    assert _guard_bind(text) == "/srv/deploy-checkout/docker/egress"
    # the merged-config check still holds (the one host bind, read-only)
    assert sw.check_guard_service_config(yaml.safe_load(text)["services"][sw.GUARD_SERVICE]) == []


@pytest.mark.parametrize("value", [
    "relative/checkout",
    "./checkout",
    "~/checkout",
    "/srv/a:b",
    "/srv/a,b",
    "/srv/$HOME",
    "/srv/a\nb",
    "/srv/../etc",
    "/srv/a\"b",
])
def test_invalid_host_path_is_refused(value):
    with pytest.raises(sw.SealedRenderError, match="repo_host_path_invalid"):
        sw.bindings_host_dir(value)


@pytest.mark.asyncio
async def test_invalid_setting_refuses_the_render(async_session, tmp_path, monkeypatch):
    monkeypatch.setattr(settings, "mc_repo_host_path", "relative/path")
    with pytest.raises(sw.SealedRenderError):
        await _render(async_session, tmp_path)


# ── backend and host name the same source ───────────────────────────────────


def test_sync_script_and_start_all_use_the_rendered_fleet_file():
    """The host side takes the guard's volumes from the fleet file MC renders
    and adds no source of its own — so it resolves the very string the
    backend rendered."""
    for script in (SYNC_SCRIPT, START_ALL):
        text = script.read_text(encoding="utf-8")
        assert "-f docker/docker-compose.agents.yml" in text, script.name
        assert "/etc/mc-egress" not in text and "docker/egress" not in text, script.name


@pytest.mark.asyncio
async def test_backend_and_host_resolve_the_same_source(async_session, tmp_path, monkeypatch):
    """Backend: compose project dir MC_REPO_PATH. Host scripts: the deploy
    checkout. Both must bind the folder the backend writes to."""
    main, deploy = "/srv/main-checkout", "/srv/deploy-checkout"
    written_to = f"{deploy}/docker/egress"  # MC_REPO_PATH/docker is <deploy>/docker
    monkeypatch.setattr(settings, "mc_repo_path", main)
    monkeypatch.setattr(settings, "mc_repo_host_path", deploy)
    source = _guard_bind(await _render(async_session, tmp_path))
    assert _resolve(source, main) == _resolve(source, deploy) == written_to


def test_default_source_differs_between_callers_when_paths_split():
    """Why the setting exists: the relative default names two folders."""
    assert _resolve(sw.BINDINGS_HOST_DIR, "/srv/main-checkout") != _resolve(
        sw.BINDINGS_HOST_DIR, "/srv/deploy-checkout")


@pytest.mark.skipif(shutil.which("docker") is None, reason="docker CLI not installed")
def test_compose_resolves_one_source_from_both_project_dirs(tmp_path):
    """The real ``docker compose config`` (no daemon needed) from both
    project directories gives the same bind source."""
    main, deploy = tmp_path / "main", tmp_path / "deploy"
    rendered = sw.apply_sealed_section(TEMPLATE, [wl()], guard_image="mc-backend:latest",
                                       bindings_dir=sw.bindings_host_dir(str(deploy)))
    for d in (main, deploy):  # the backend sees the deploy checkout's files at MC_REPO_PATH
        (d / "docker").mkdir(parents=True)
        (d / "docker-compose.yml").write_text("services: {}\n", encoding="utf-8")
        (d / "docker" / "docker-compose.agents.yml").write_text(rendered, encoding="utf-8")

    def source(project: Path) -> str:
        p = subprocess.run(
            ["docker", "compose", "-p", "mc-bind-source-test", "-f", "docker-compose.yml",
             "-f", "docker/docker-compose.agents.yml", "config", "--format", "json"],
            cwd=project, capture_output=True, text=True, timeout=60,
        )
        if p.returncode != 0 and "unknown" in (p.stderr or "").lower():
            pytest.skip(f"docker compose unavailable: {p.stderr.strip()[:200]}")
        assert p.returncode == 0, p.stderr
        vols = json.loads(p.stdout)["services"][sw.GUARD_SERVICE]["volumes"]
        return next(v["source"] for v in vols if v["target"] == sw.GUARD_BINDINGS_DIR)

    assert source(main) == source(deploy) == str(deploy / "docker" / "egress")


# ── wiring and hygiene ──────────────────────────────────────────────────────


def test_compose_passes_the_setting_to_backend_and_worker():
    services = yaml.safe_load((REPO / "docker-compose.yml").read_text(encoding="utf-8"))["services"]
    for name in ("backend", "mc-worker"):
        assert services[name]["environment"]["MC_REPO_HOST_PATH"] == "${MC_REPO_HOST_PATH:-}", name
    assert "MC_REPO_HOST_PATH=" in (REPO / ".env.example").read_text(encoding="utf-8")


@pytest.mark.parametrize("rel", ["docker/egress/bindings.json", "docker/egress/bindings.json.tmp"])
def test_rendered_bindings_file_is_gitignored(rel):
    """A generated file in the deploy checkout makes it unclean — the deploy
    preflight refuses that."""
    check = subprocess.run(["git", "check-ignore", "-q", rel], cwd=REPO,
                           capture_output=True, text=True, timeout=30)
    assert check.returncode == 0, f"{rel} is not in the .gitignore"


def test_runbook_names_the_setting():
    doc = (REPO / "docs" / "setup" / "sealed-place.md").read_text(encoding="utf-8")
    assert "MC_REPO_HOST_PATH" in doc
