"""The search database asks for a key and stands on a network of its own.

Found 24.12.2026: qdrant had no key and stood on the default network, together
with every agent container. Any agent could read, change or delete the whole
knowledge index. Same pattern as the Docker control service (#1312): a network
with no way out and only the two services that need it, plus a key as the
second lock.
"""
import re
from pathlib import Path

import pytest
import yaml

from tests.test_setup_sh_env_permissions import _run_setup_sh

REPO_ROOT = Path(__file__).resolve().parents[2]
COMPOSE = yaml.safe_load((REPO_ROOT / "docker-compose.yml").read_text(encoding="utf-8"))
DB = "qdrant"
NET = "qdrant-net"
USERS = {"backend", "mc-worker"}


def _networks(service: dict) -> set[str]:
    # No `networks:` means the default one, for a list and a mapping alike.
    return set(service.get("networks") or ["default"])


def test_qdrant_stands_on_its_own_network_only():
    assert _networks(COMPOSE["services"][DB]) == {NET}


def test_nobody_but_its_users_is_on_that_network():
    there = {name for name, s in COMPOSE["services"].items() if NET in _networks(s)}
    assert there == USERS | {DB}


@pytest.mark.parametrize("name", sorted(USERS))
def test_its_users_keep_the_default_network(name):
    # Naming one network takes a service off the default one.
    assert "default" in _networks(COMPOSE["services"][name])


def test_the_network_leads_nowhere_and_has_no_fixed_name():
    net = COMPOSE["networks"][NET]
    assert net.get("internal") is True
    assert "name" not in net and "external" not in net


def test_no_port_is_published():
    # A published port cannot work on a network with no way out, and a port on
    # the host is a second door that needs the key too.
    assert not COMPOSE["services"][DB].get("ports")


def test_qdrant_refuses_to_start_without_a_key():
    value = str(dict(COMPOSE["services"][DB]["environment"]).get("QDRANT__SERVICE__API_KEY", ""))
    # `:?` stops `docker compose up` with a message instead of starting an open
    # database (empty key = open) or one nobody can reach.
    assert re.fullmatch(r"\$\{QDRANT_API_KEY:\?[^}]+\}", value), value


@pytest.mark.parametrize("name", sorted(USERS))
def test_its_users_are_given_the_key(name):
    env = dict(COMPOSE["services"][name]["environment"])
    assert "QDRANT_API_KEY" in env
    assert str(env["QDRANT_API_KEY"]).startswith("${QDRANT_API_KEY")


def test_nobody_else_is_given_the_key():
    told = {
        name
        for name, s in COMPOSE["services"].items()
        if "QDRANT_API_KEY" in str(s.get("environment") or "")
    }
    assert told == USERS | {DB}


def test_the_healthcheck_needs_no_key_and_names_none():
    check = " ".join(COMPOSE["services"][DB]["healthcheck"]["test"])
    assert "api" not in check.lower() and "QDRANT" not in check


def test_the_volume_stays_where_it_was():
    assert COMPOSE["services"][DB]["volumes"] == ["mc_qdrant_data:/qdrant/storage"]


def test_nothing_that_writes_the_agents_file_names_that_network():
    writers = [REPO_ROOT / "backend/app/services/compose_renderer.py", REPO_ROOT / "backend/app/services/sealed_workloads.py"]
    writers += sorted((REPO_ROOT / "docker").glob("*agents*.yml*"))
    assert len(writers) > 2, "the example of the agents' file is gone: look where it is now"
    assert [p.name for p in writers if NET in p.read_text(encoding="utf-8")] == []


def _key_lines(env_file: Path) -> list[str]:
    return [l for l in env_file.read_text(encoding="utf-8").splitlines() if l.startswith("QDRANT_API_KEY=")]


def test_a_fresh_install_gets_a_generated_key(tmp_path):
    proc = _run_setup_sh(tmp_path)
    assert proc.returncode == 0, proc.stderr or proc.stdout
    lines = _key_lines(tmp_path / ".env")
    assert len(lines) == 1 and re.fullmatch(r"QDRANT_API_KEY=[0-9a-f]{64}", lines[0])
    # Shown like the other secrets: first 8 characters only.
    key = lines[0].split("=", 1)[1]
    assert key not in proc.stdout and key not in proc.stderr


def test_an_older_env_without_the_key_gets_one_appended_and_nothing_else_changes(tmp_path):
    env_file = tmp_path / ".env"
    before = "DB_PASSWORD=keep_me\nREDIS_PASSWORD=keep_me_too\n"
    env_file.write_text(before)
    inode = env_file.stat().st_ino
    proc = _run_setup_sh(tmp_path)
    assert proc.returncode == 0, proc.stderr or proc.stdout
    text = env_file.read_text()
    assert text.startswith(before)
    assert len(_key_lines(env_file)) == 1 and re.fullmatch(r"QDRANT_API_KEY=[0-9a-f]{64}", _key_lines(env_file)[0])
    assert env_file.stat().st_ino == inode
    assert "QDRANT_API_KEY" in proc.stdout and _key_lines(env_file)[0].split("=", 1)[1] not in proc.stdout


@pytest.mark.parametrize("empty", ["", '""', "''", "\t", "old_key\nQDRANT_API_KEY="])
def test_an_empty_key_line_is_overridden_by_a_later_one(tmp_path, empty):
    env_file = tmp_path / ".env"
    env_file.write_text(f"DB_PASSWORD=x\nQDRANT_API_KEY={empty}\n")
    assert _run_setup_sh(tmp_path).returncode == 0
    lines = _key_lines(env_file)
    assert len(lines) > 1 and re.fullmatch(r"QDRANT_API_KEY=[0-9a-f]{64}", lines[-1])


@pytest.mark.parametrize("line", ["QDRANT_API_KEY=already_there", "export QDRANT_API_KEY=already_there", "  QDRANT_API_KEY='a=b'"])
def test_an_existing_key_is_never_replaced(tmp_path, line):
    env_file = tmp_path / ".env"
    env_file.write_text(line + "\n")
    assert _run_setup_sh(tmp_path).returncode == 0
    assert [l for l in env_file.read_text().splitlines() if "QDRANT_API_KEY" in l] == [line]


def test_env_example_has_the_key_line_empty():
    # Empty on purpose: a placeholder would be a known password on every
    # hand-copied install; empty makes `docker compose up` stop with its message.
    assert re.search(r"^QDRANT_API_KEY=$", (REPO_ROOT / ".env.example").read_text(encoding="utf-8"), re.M)
