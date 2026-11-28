"""Lint for the optional web-search engine (compose profile `search`).

The engine is MC's own SearXNG: off unless the profile is started, pinned,
internal-only, JSON enabled, healthchecked — and the backend knows where
to find it (SEARCH_URL).
"""
import json
import os
import shutil
import subprocess
from pathlib import Path

import pytest
import yaml

REPO_ROOT = Path(__file__).resolve().parents[2]
COMPOSE = yaml.safe_load((REPO_ROOT / "docker-compose.yml").read_text(encoding="utf-8"))
SETTINGS_FILE = REPO_ROOT / "docker" / "searxng" / "settings.yml"


def _svc():
    return COMPOSE["services"]["searxng"]


def test_searxng_only_runs_with_the_search_profile():
    assert _svc()["profiles"] == ["search"]


def test_searxng_image_is_pinned_by_tag_and_digest():
    image = _svc()["image"]
    name, _, digest = image.partition("@")
    assert digest.startswith("sha256:") and len(digest) == len("sha256:") + 64
    assert ":" in name and not name.endswith(":latest")


def test_searxng_has_no_host_port_and_stays_on_the_compose_network():
    svc = _svc()
    assert "ports" not in svc
    assert svc["networks"] == ["default"]


def test_searxng_has_a_healthcheck_on_healthz():
    hc = _svc()["healthcheck"]
    assert any("/healthz" in part for part in hc["test"])


def test_searxng_secret_comes_from_env_or_is_generated():
    svc = _svc()
    assert svc["environment"]["SEARXNG_SECRET"] == "${SEARXNG_SECRET:-}"
    script = svc["entrypoint"][-1]
    assert "/dev/urandom" in script and "SEARXNG_SECRET" in script
    assert script.rstrip().endswith("exec /usr/local/searxng/entrypoint.sh")


def test_searxng_settings_are_mounted_read_only():
    assert "./docker/searxng/settings.yml:/etc/searxng/settings.yml:ro" in _svc()["volumes"]


def test_settings_enable_json_and_keep_the_engine_private():
    cfg = yaml.safe_load(SETTINGS_FILE.read_text(encoding="utf-8"))
    assert cfg["use_default_settings"] is True
    assert "json" in cfg["search"]["formats"]
    # SearXNG's own limiter stays off (it would only ever see MC's backend);
    # MC limits the rate itself (routers/search.py, SEARCH_RATE_*).
    assert cfg["server"]["limiter"] is False
    assert cfg["server"]["public_instance"] is False
    # the real key never lives in the repo
    assert cfg["server"]["secret_key"] == "ultrasecretkey"


def test_backend_gets_search_url_defaulting_to_the_own_engine():
    env = COMPOSE["services"]["backend"]["environment"]
    # `-` and not `:-`: unset -> MC's own engine, set but EMPTY -> stays
    # empty = web search off (the documented off switch). `:-` would swap
    # the empty value for the default and the off switch could never work.
    assert env["SEARCH_URL"] == "${SEARCH_URL-http://searxng:8080}"
    # the rate limit reaches the backend and can be tuned in .env
    assert env["SEARCH_RATE_PER_MIN"] == "${SEARCH_RATE_PER_MIN:-20}"
    assert env["SEARCH_RATE_GLOBAL_PER_MIN"] == "${SEARCH_RATE_GLOBAL_PER_MIN:-60}"


def _compose_backend_search_url(tmp_path, env_line: str) -> str | None:
    env_file = tmp_path / "probe.env"
    env_file.write_text(env_line, encoding="utf-8")
    env = {k: v for k, v in os.environ.items() if k != "SEARCH_URL"}
    out = subprocess.run(
        ["docker", "compose", "-f", str(REPO_ROOT / "docker-compose.yml"),
         "--env-file", str(env_file), "config", "--format", "json"],
        env=env, capture_output=True, text=True, timeout=60,
    )
    if out.returncode != 0:
        pytest.skip(f"docker compose config failed: {out.stderr[:200]}")
    return json.loads(out.stdout)["services"]["backend"]["environment"].get("SEARCH_URL")


@pytest.mark.skipif(shutil.which("docker") is None, reason="needs the docker compose CLI")
@pytest.mark.parametrize("env_line,expected", [
    ("SEARCH_URL=\n", ""),                                  # empty = search off
    ("OTHER=1\n", "http://searxng:8080"),                  # unset = own engine
    ("SEARCH_URL=http://engine.test:1\n", "http://engine.test:1"),
])
def test_compose_renders_search_url_as_documented(tmp_path, env_line, expected):
    assert _compose_backend_search_url(tmp_path, env_line) == expected


def test_env_example_documents_search_url_and_the_profile():
    text = (REPO_ROOT / ".env.example").read_text(encoding="utf-8")
    assert "SEARCH_URL=http://searxng:8080" in text
    assert "--profile search" in text
    assert "SEARCH_RATE_PER_MIN=20" in text and "SEARCH_RATE_GLOBAL_PER_MIN=60" in text
