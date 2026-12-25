#!/usr/bin/env python3
"""place-check — the inside check of a chat's place (ADR-121 §4).

Runs at every start, before the harness, as the container's own user. The
harness never starts on failure; the exit code is fixed per check:

===  ==============================================================
0    a place
1    the check itself broke
10   network: an interface but ``lo`` is up, or an address or a route
     is not loopback's
13   mounts: /run/mc is not its own read-only mount, or holds more
     than egress.sock
18   socket: the guard gives no HTTP answer
===  ==============================================================

A place is not sealed (ADR-114): it may listen on loopback and write to its
own folders, so this is not ``seal_check.py`` with other numbers. The network
part reads the same tables. Standard library only. One JSON line on stdout;
``--root`` is for the tests.
"""
from __future__ import annotations

import argparse
import ipaddress
import json
import re
import socket
import sys
from pathlib import Path

E_BROKE, E_NETWORK, E_MOUNTS, E_SOCKET = 1, 10, 13, 18
RUN_DIR, SOCKET_NAME = "/run/mc", "egress.sock"
SOCKET_TIMEOUT_S = 5.0


class NotAPlace(Exception):
    def __init__(self, code: int, detail: str) -> None:
        super().__init__(detail)
        self.code, self.detail = code, detail


def check_network(root: Path) -> None:
    for entry in sorted((root / "sys/class/net").iterdir()):
        if entry.name == "lo" or not entry.is_dir():
            continue  # bonding_masters is a file
        if int((entry / "flags").read_text().strip(), 16) & 0x1:  # IFF_UP
            raise NotAPlace(E_NETWORK, f"interface_up:{entry.name}")
    net = root / "proc/net"
    for found in re.findall(r"\|-- ([0-9.]+)\n[^\n]*/32 host LOCAL", (net / "fib_trie").read_text()):
        if not ipaddress.ip_address(found).is_loopback:
            raise NotAPlace(E_NETWORK, f"ipv4_address:{found}")
    if any(line.strip() for line in (net / "route").read_text().splitlines()[1:]):
        raise NotAPlace(E_NETWORK, "ipv4_route")
    # A kernel without IPv6 has neither file.
    for name, what in (("if_inet6", "ipv6_address_on"), ("ipv6_route", "ipv6_route_on")):
        for line in (net / name).read_text().splitlines() if (net / name).exists() else ():
            # The kernel keeps null routes of its own on lo.
            parts = line.split()
            if parts and (parts[-1] != "lo" or name == "if_inet6" and int(parts[0], 16) != 1):
                raise NotAPlace(E_NETWORK, f"{what}:{parts[-1]}")


def check_mounts(root: Path) -> None:
    options = [line.split()[5].split(",") for line in (root / "proc/self/mountinfo").read_text().splitlines()
               if line.split()[4] == RUN_DIR]
    if not options or any("ro" not in o for o in options):
        raise NotAPlace(E_MOUNTS, "run_mc_not_a_read_only_mount")
    beside = sorted({p.name for p in (root / RUN_DIR[1:]).iterdir()} - {SOCKET_NAME})
    if beside:
        raise NotAPlace(E_MOUNTS, f"beside_the_socket:{beside[0]}")


def check_socket(root: Path) -> None:
    try:
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as s:
            s.settimeout(SOCKET_TIMEOUT_S)
            s.connect(str(root / RUN_DIR[1:] / SOCKET_NAME))
            s.sendall(b"GET /health/live HTTP/1.1\r\nHost: localhost\r\nConnection: close\r\n\r\n")
            said = s.makefile("rb").readline(64)
    except OSError as exc:
        raise NotAPlace(E_SOCKET, f"socket:{type(exc).__name__}") from exc
    if not said.startswith(b"HTTP/1."):
        raise NotAPlace(E_SOCKET, "no_http_answer")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--root", type=Path, default=Path("/"))
    root = parser.parse_args(argv).root
    code, detail = 0, "ok"
    try:
        check_network(root)
        check_mounts(root)
        check_socket(root)
    except NotAPlace as no:
        code, detail = no.code, no.detail
    except Exception as exc:  # noqa: BLE001 - what cannot be read is no pass
        code, detail = E_BROKE, type(exc).__name__
    print(json.dumps({"place_check": "fail" if code else "ok", "code": code, "detail": detail}), flush=True)
    return code


if __name__ == "__main__":
    sys.exit(main())
