"""ADR-121 §4 / P4 — the place guard in docker-compose.yml.

Behind its own profile (an update never starts it), on two networks of its
own, with the sealed guard's rights, and next to nothing that holds data.
"""
from __future__ import annotations

import ipaddress
from pathlib import Path

import yaml

REPO_ROOT = Path(__file__).resolve().parents[2]
COMPOSE = yaml.safe_load((REPO_ROOT / "docker-compose.yml").read_text(encoding="utf-8"))
SERVICES = COMPOSE["services"]
GUARD = SERVICES["place-guard"]
DOOR, OUT = "mc-place-door", "mc-place-out"
DATA = ("db", "redis", "qdrant", "docker-socket-proxy")


def _networks(service: dict) -> set[str]:
    return set(service.get("networks") or ["default"])


def _volume_sources(service: dict) -> set[str]:
    return {str(v).split(":", 1)[0] for v in service.get("volumes") or []}


def test_only_behind_its_profile_and_the_backends_image():
    assert GUARD["profiles"] == ["places"]
    assert GUARD["image"] == SERVICES["backend"]["image"]
    assert GUARD["entrypoint"] == ["python", "-m", "app.egress_proxy.places"]
    assert GUARD["healthcheck"]["test"] == ["CMD", "python", "-m", "app.egress_proxy.places", "health"]


def test_rights_as_the_sealed_guard():
    assert GUARD["cap_drop"] == ["ALL"] and "cap_add" not in GUARD
    assert GUARD["security_opt"] == ["no-new-privileges:true"]
    assert GUARD["read_only"] is True and GUARD["init"] is True and GUARD["user"] == "0"
    assert GUARD["restart"] == "unless-stopped"
    assert GUARD["pids_limit"] <= 128 and GUARD["mem_limit"]
    assert "env_file" not in GUARD and "ports" not in GUARD and "privileged" not in GUARD
    assert not any("docker.sock" in str(v) for v in GUARD["volumes"])
    assert set(GUARD["environment"]) == {"PYTHONDONTWRITEBYTECODE"}


def test_two_networks_of_its_own_and_no_data_beside_it():
    assert _networks(GUARD) == {DOOR, OUT}
    assert COMPOSE["networks"][DOOR]["internal"] is True
    assert not COMPOSE["networks"][OUT].get("internal")
    assert COMPOSE["networks"][OUT]["enable_ipv6"] is False
    on = {net: {n for n, s in SERVICES.items() if net in _networks(s)} for net in (DOOR, OUT)}
    assert on == {DOOR: {"backend", "place-guard"}, OUT: {"place-guard"}}
    for name in DATA:
        assert not _networks(SERVICES[name]) & _networks(GUARD), name


def test_fixed_subnets_are_the_adrs_and_collide_with_nothing_compose_fixes():
    subnets = {name: [ipaddress.ip_network(c["subnet"]) for c in (net.get("ipam") or {}).get("config", [])]
               for name, net in COMPOSE["networks"].items()}
    assert subnets[DOOR] == [ipaddress.ip_network("172.30.98.0/28")]
    assert subnets[OUT] == [ipaddress.ip_network("172.30.97.0/28")]
    flat = [(name, n) for name, nets in subnets.items() for n in nets]
    for i, (a, x) in enumerate(flat):
        for b, y in flat[i + 1:]:
            assert not x.overlaps(y), (a, b)
    fixed = [ipaddress.ip_address(n["ipv4_address"]) for s in SERVICES.values()
             for n in (s.get("networks") if isinstance(s.get("networks"), dict) else {}).values()
             if isinstance(n, dict) and "ipv4_address" in n]
    assert not [ip for ip in fixed for _, net in flat if ip in net and net.prefixlen == 28]


def test_the_control_volume_is_mounted_by_the_backend_the_worker_and_the_guard_only():
    users = {n for n, s in SERVICES.items() if "mc-place-control" in _volume_sources(s)}
    assert users == {"backend", "mc-worker", "place-guard"}
    for name in ("backend", "mc-worker"):
        assert "mc-place-control:/run/mc-place-control:ro" in SERVICES[name]["volumes"]
    socket_users = {n for n, s in SERVICES.items() if "mc-place-sockets" in _volume_sources(s)}
    assert socket_users == {"place-guard"}
    for name in ("mc-place-sockets", "mc-place-control", "mc-place-audit"):
        assert COMPOSE["volumes"][name] == {"name": name}
