"""omp agents use the shared agent browser (cdp-browser).

omp's own Chrome start fails on arm64 ("Chrome for Testing does not
provide linux/arm64"). Therefore omp attaches to the shared Chromium through a local socat relay
(docker/omp-bridge/cdp-relay.sh, 127.0.0.1:9222) —
Chromium rejects service names in the host header, an IP (127.0.0.1) it accepts.

What is checked here:
  * render-omp-config.sh sets ``browser.cdpUrl`` to the relay if the
    service name resolves — and resets it if not (foreign installation
    without a browser profile) or if the relay is switched off (``off``).
  * cdp-relay.sh starts nothing when switched off, and never aborts.
  * Entrypoint + Dockerfile really wire up both (socat in the image,
    script copied, call at start and in the watchdog).

``omp`` does not exist on the test machine: a fake ``omp`` on PATH
logs every call into a file.
"""
from __future__ import annotations

import os
import subprocess
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[2]
OMP_DIR = REPO_ROOT / "docker" / "omp-bridge"
RENDER_SCRIPT = OMP_DIR / "render-omp-config.sh"
RELAY_SCRIPT = OMP_DIR / "cdp-relay.sh"


def _fake_bin(tmp_path: Path, name: str, log: Path) -> Path:
    bindir = tmp_path / "bin"
    bindir.mkdir(exist_ok=True)
    exe = bindir / name
    exe.write_text(f'#!/usr/bin/env bash\necho "{name} $*" >> "{log}"\nexit 0\n')
    exe.chmod(0o755)
    return bindir


def _scrubbed_env(tmp_path: Path) -> dict:
    # Never inherit runtime variables (incident 07.09.: in an omp container
    # OMP_ENV_FILE points at the agent's REAL omp.env).
    home = tmp_path / "home"
    home.mkdir(exist_ok=True)
    env = {
        k: v for k, v in os.environ.items()
        if not k.startswith(("OMP_", "OPENAI_", "PI_CODING_AGENT_DIR"))
    }
    env.update(
        HOME=str(home),
        OMP_PROFILE="mc-agent",
        OMP_HOME=str(home / ".omp"),
        OMP_ENV_FILE=str(home / ".omp" / "omp.env"),
        OPENAI_BASE_URL="http://192.0.2.20:8000/v1",
        OPENAI_MODEL="org/test-model",
    )
    return env


def _render(tmp_path: Path, **extra: str) -> tuple[list[str], str]:
    log = tmp_path / "omp-calls.log"
    bindir = _fake_bin(tmp_path, "omp", log)
    env = _scrubbed_env(tmp_path)
    env["PATH"] = f"{bindir}:{env.get('PATH', '/usr/bin:/bin')}"
    env.update(extra)
    result = subprocess.run(
        [str(RENDER_SCRIPT), "--no-bootstrap"],
        env=env, capture_output=True, text=True, timeout=30,
    )
    assert result.returncode == 0, f"stdout={result.stdout}\nstderr={result.stderr}"
    calls = log.read_text().splitlines() if log.exists() else []
    return [c for c in calls if "browser" in c], result.stdout


def test_default_target_is_the_gateway_port_when_unset(tmp_path):
    """render-omp-config.sh defaults `OMP_BROWSER_CDP_TARGET` to
    `cdp-browser:9300` (cdp-gateway, bauplan.md PR B1) when the env var is
    not set at all — every other test here sets it explicitly, so nothing
    guarded this default. `cdp-browser` does not resolve on the test runner
    (no docker network), so the script falls into its own "unresolvable"
    branch — which is exactly what makes the DEFAULT visible: the branch's
    message echoes back the target string it computed internally. Reverting
    the default to the pre-gateway `:9223` keeps this test green (same
    message shape), so the assertion pins the exact default value, not just
    that *some* fallback message appeared."""
    calls, out = _render(tmp_path)
    assert calls == ["omp config reset browser.cdpUrl"]
    assert "kein gemeinsamer Agenten-Browser erreichbar (cdp-browser:9300)" in out


def test_resolvable_target_points_omp_at_the_local_relay(tmp_path):
    # `localhost` resolves everywhere — stands in here for the compose service name.
    calls, out = _render(tmp_path, OMP_BROWSER_CDP_TARGET="localhost:9223")
    assert calls == ["omp config set browser.cdpUrl http://127.0.0.1:9222"]
    assert "gemeinsamer Agenten-Browser" in out


def test_relay_port_is_configurable(tmp_path):
    calls, _ = _render(
        tmp_path, OMP_BROWSER_CDP_TARGET="localhost:9223", OMP_BROWSER_CDP_PORT="9444",
    )
    assert calls == ["omp config set browser.cdpUrl http://127.0.0.1:9444"]


def test_unresolvable_target_resets_instead_of_pointing_at_a_dead_relay(tmp_path):
    """Sabotage probe: without a running cdp-browser (browser profile off) omp
    must NOT point at the relay — otherwise every browser call fails, even on
    machines where omp's own Chrome would work. `.invalid` never
    resolves per RFC 6761."""
    calls, out = _render(tmp_path, OMP_BROWSER_CDP_TARGET="cdp-browser.invalid:9223")
    assert calls == ["omp config reset browser.cdpUrl"]
    assert "kein gemeinsamer Agenten-Browser" in out


@pytest.mark.parametrize("value", ["off", ""])
def test_switched_off_resets(tmp_path, value):
    calls, _ = _render(tmp_path, OMP_BROWSER_CDP_TARGET=value)
    assert calls == ["omp config reset browser.cdpUrl"]


def test_relay_off_starts_nothing(tmp_path):
    log = tmp_path / "socat.log"
    bindir = _fake_bin(tmp_path, "socat", log)
    env = _scrubbed_env(tmp_path)
    env["PATH"] = f"{bindir}:{env.get('PATH', '/usr/bin:/bin')}"
    env["OMP_BROWSER_CDP_TARGET"] = "off"
    r = subprocess.run([str(RELAY_SCRIPT)], env=env, capture_output=True, text=True, timeout=10)
    assert r.returncode == 0
    assert not log.exists()


def test_relay_starts_socat_on_loopback_with_fork(tmp_path):
    log = tmp_path / "socat.log"
    bindir = _fake_bin(tmp_path, "socat", log)
    env = _scrubbed_env(tmp_path)
    env["PATH"] = f"{bindir}:{env.get('PATH', '/usr/bin:/bin')}"
    env["OMP_BROWSER_CDP_TARGET"] = "cdp-browser:9223"
    env["OMP_BROWSER_CDP_PORT"] = "9555"  # nothing on the test machine collides
    r = subprocess.run([str(RELAY_SCRIPT)], env=env, capture_output=True, text=True, timeout=10)
    assert r.returncode == 0, r.stderr
    # the fake runs in the background — wait briefly for its entry
    for _ in range(50):
        if log.exists() and log.read_text().strip():
            break
        subprocess.run(["sleep", "0.1"])
    line = log.read_text().strip()
    # bind=127.0.0.1: the relay is reachable only inside the container, never on the network.
    # fork: every connection resolves the service name afresh.
    assert line == "socat TCP-LISTEN:9555,bind=127.0.0.1,fork,reuseaddr TCP:cdp-browser:9223"


def test_relay_never_fails_without_socat(tmp_path):
    env = _scrubbed_env(tmp_path)
    env["PATH"] = "/usr/bin:/bin"  # no socat (macOS/CI without the package)
    env["OMP_BROWSER_CDP_TARGET"] = "cdp-browser:9223"
    env["OMP_BROWSER_CDP_PORT"] = "9556"
    r = subprocess.run([str(RELAY_SCRIPT)], env=env, capture_output=True, text=True, timeout=10)
    if "socat" in subprocess.run(["bash", "-c", "command -v socat || true"],
                                 env=env, capture_output=True, text=True).stdout:
        pytest.skip("socat is installed system-wide under /usr/bin — case cannot be reproduced")
    assert r.returncode == 0
    assert "socat fehlt" in r.stderr


def test_image_and_entrypoint_wire_the_relay():
    dockerfile = (OMP_DIR / "Dockerfile").read_text()
    entrypoint = (OMP_DIR / "entrypoint.sh").read_text()
    assert "        socat \\" in dockerfile
    assert "COPY cdp-relay.sh         /opt/omp-bridge/cdp-relay.sh" in dockerfile
    assert "/opt/omp-bridge/cdp-relay.sh \\" in dockerfile  # chmod +x
    # once at start (before the windows), once in the watchdog
    assert entrypoint.count("/opt/omp-bridge/cdp-relay.sh") == 2
    assert entrypoint.index("/opt/omp-bridge/cdp-relay.sh || true") < entrypoint.index("\nstart_native\n")
    assert os.access(RELAY_SCRIPT, os.X_OK)


# ── Agent attribution (live finding 04.10.2026) ─────────────────────────────
#
# Behind `cdp-browser:9300` sits cdp-gateway; it recognises the agent by the
# path prefix `/a/<slug>`. Puppeteer (omp) drops a path in the cdpUrl
# for /json/version, reverse DNS failed in the real network — therefore
# cdp-relay.sh then starts cdp_relay.py, which prefixes EVERY request, and
# render-omp-config.sh shows the attribution in the cdpUrl.

def test_gateway_target_gives_omp_a_prefixed_cdp_url(tmp_path):
    calls, out = _render(tmp_path, OMP_BROWSER_CDP_TARGET="localhost:9300", AGENT_SLUG="alpha")
    assert calls == ["omp config set browser.cdpUrl http://127.0.0.1:9222/a/alpha"]
    assert "127.0.0.1:9222/a/alpha" in out


def test_plain_chromium_target_keeps_the_bare_cdp_url(tmp_path):
    """`:9223` is the documented way back past the gateway — Chromium
    itself does not know `/a/<slug>/json/version` (404)."""
    calls, _ = _render(tmp_path, OMP_BROWSER_CDP_TARGET="localhost:9223", AGENT_SLUG="alpha")
    assert calls == ["omp config set browser.cdpUrl http://127.0.0.1:9222"]


@pytest.mark.parametrize("extra", [
    {"AGENT_SLUG": "../etc"},
    {"AGENT_SLUG": "alpha", "OMP_BROWSER_CDP_ATTRIBUTION": "off"},
])
def test_no_prefix_without_a_valid_slug_or_with_attribution_off(tmp_path, extra):
    calls, _ = _render(tmp_path, OMP_BROWSER_CDP_TARGET="localhost:9300", **extra)
    assert calls == ["omp config set browser.cdpUrl http://127.0.0.1:9222"]


def test_relay_with_attribution_prefixes_every_request_end_to_end(tmp_path):
    """Really start cdp-relay.sh (real python3, no fakes), send a
    request through and look at the target to see what arrives."""
    import socket
    import threading

    seen: list[bytes] = []
    upstream = socket.socket()
    upstream.bind(("127.0.0.1", 0))
    upstream.listen(1)
    upstream_port = upstream.getsockname()[1]

    def _serve_once():
        conn, _ = upstream.accept()
        with conn:
            data = b""
            while b"\r\n\r\n" not in data:
                chunk = conn.recv(4096)
                if not chunk:
                    break
                data += chunk
            seen.append(data.split(b"\r\n", 1)[0])
            conn.sendall(b"HTTP/1.1 200 OK\r\nContent-Length: 2\r\nConnection: close\r\n\r\n{}")

    t = threading.Thread(target=_serve_once, daemon=True)
    t.start()

    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        relay_port = probe.getsockname()[1]

    env = _scrubbed_env(tmp_path)
    env.update(
        OMP_BROWSER_CDP_TARGET=f"127.0.0.1:{upstream_port}",
        OMP_BROWSER_CDP_ATTRIBUTION="on",
        OMP_BROWSER_CDP_PORT=str(relay_port),
        AGENT_SLUG="alpha",
    )
    r = subprocess.run([str(RELAY_SCRIPT)], env=env, capture_output=True, text=True, timeout=10)
    assert r.returncode == 0, r.stderr
    assert "Agent-Zuordnung /a/alpha" in r.stdout
    try:
        resp = b""
        for _ in range(50):
            try:
                with socket.create_connection(("127.0.0.1", relay_port), timeout=2) as c:
                    c.sendall(b"GET /json/version HTTP/1.1\r\nHost: 127.0.0.1\r\n\r\n")
                    while True:
                        chunk = c.recv(4096)
                        if not chunk:
                            break
                        resp += chunk
                break
            except ConnectionRefusedError:
                subprocess.run(["sleep", "0.1"])
        assert resp.startswith(b"HTTP/1.1 200")
        t.join(timeout=5)
        assert seen == [b"GET /a/alpha/json/version HTTP/1.1"]
    finally:
        subprocess.run(["pkill", "-f", f"cdp_relay.py --listen-port {relay_port} "])
        upstream.close()


def test_image_ships_the_attributing_relay():
    dockerfile = (OMP_DIR / "Dockerfile").read_text()
    assert "COPY cdp_relay.py         /opt/omp-bridge/cdp_relay.py" in dockerfile
    assert "/opt/omp-bridge/cdp_relay.py \\" in dockerfile  # chmod +x
    assert os.access(OMP_DIR / "cdp_relay.py", os.X_OK)
