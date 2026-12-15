#!/usr/bin/env python3
"""Sealed egress end to end with real containers (ADR-114 §8 c, PR D).

Renders a fleet file with one sealed probe workload through the real
renderer, checks the merged ``docker compose config``, starts the egress
guard from the backend image and the sealed probe from the probe image,
then proves:

- the guard (uid 0, no capabilities) binds on a **fresh** volume;
- the seal check passes inside (interfaces, sockets, socket files, mounts,
  canaries, connect, guard health, the allow/refuse matrix);
- the outside check passes on ``docker inspect``;
- end to end through forwarder → socket → guard → stubs: the MC credential
  is attached by the guard (never inside), the model id is forced, the SSE
  stream of a close-delimited model server arrives whole, a half-closed
  client still gets its answer, a 35 s gap between events is not cut;
- the sabotage cases turn their check red with the fixed code.

Every resource carries the label ``mc.adr114.test=1`` or an ``adr114`` /
``mc-egress-ci`` name and is removed at the end (also on failure); the
script asserts that nothing is left. It never touches another network,
container or volume. Usage::

    python3 scripts/tests/sealed_egress/e2e.py \
        --backend-image adr114-backend:test --probe-image adr114-sealed-probe:test
"""
from __future__ import annotations

import argparse
import json
import os
import secrets
import subprocess
import sys
import tempfile
import time
from pathlib import Path

REPO = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(REPO / "backend"))

from app.services import sealed_workloads as sw  # noqa: E402

LABEL = "mc.adr114.test=1"
PROJECT = "adr114test"
NETWORK = "adr114-net"
SUBNET = "192.0.2.0/24"  # documentation range; Python counts it as private → "lan"
STUB_IP = "192.0.2.20"
STUBS = "adr114-stubs"
SLUG = "ci-probe"
SEALED = sw.sealed_service_name(SLUG)
GUARD = sw.GUARD_CONTAINER
VOLUME = sw.egress_volume(SLUG)
MODEL_ID = "ci-model"
TOKEN_ENV = sw.mc_token_env(SLUG)

RESULTS: list[tuple[str, str, str]] = []  # (check, expected, got)


def sh(*args: str, check: bool = True, input: str | None = None, env: dict | None = None,
       timeout: float = 300) -> subprocess.CompletedProcess:
    proc = subprocess.run(list(args), capture_output=True, text=True, input=input, env=env, timeout=timeout)
    if check and proc.returncode != 0:
        raise SystemExit(f"command failed ({proc.returncode}): {' '.join(args)}\n{proc.stdout}\n{proc.stderr}")
    return proc


def step(msg: str) -> None:
    print(f"── {msg}", flush=True)


def expect(name: str, cond: bool, detail: str = "") -> None:
    RESULTS.append((name, "pass", "pass" if cond else f"FAIL {detail}"))
    print(("  ok   " if cond else "  FAIL ") + name + (f"  [{detail}]" if detail and not cond else ""), flush=True)
    if not cond:
        raise SystemExit(f"assertion failed: {name}: {detail}")


# ── setup ────────────────────────────────────────────────────────────────


class World:
    def __init__(self, backend_image: str, probe_image: str, workdir: Path) -> None:
        self.backend_image = backend_image
        self.probe_image = probe_image
        self.workdir = workdir
        self.fleet = workdir / "docker" / "docker-compose.agents.yml"
        self.token = "ci-token-" + secrets.token_hex(16)
        self.env = dict(os.environ, **{TOKEN_ENV: self.token})

    def compose(self, *args: str, check: bool = True, timeout: float = 300) -> subprocess.CompletedProcess:
        return sh("docker", "compose", "-p", PROJECT, "--project-directory", str(self.workdir),
                  "-f", str(self.fleet), *args, check=check, env=self.env, timeout=timeout)

    def workload(self) -> sw.SealedWorkload:
        return sw.SealedWorkload(slug=SLUG, image=self.probe_image, user="10001:10001",
                                 model_target=f"http://{STUB_IP}:8001", model_id=MODEL_ID,
                                 pids_limit=128, mem_limit="256m")

    def render(self) -> None:
        template = (REPO / "docker" / "docker-compose.agents.example.yml").read_text()
        # The template's external MC network becomes the test network; its
        # external shared-deliverables volume is not used by the services
        # started here. Nothing of the live stack is referenced.
        template = template.replace("mission-control_default", NETWORK)
        text = sw.apply_sealed_section(template, [self.workload()], network=NETWORK,
                                       guard_image=self.backend_image,
                                       mc_target=f"http://{STUB_IP}:8000")
        self.fleet.parent.mkdir(parents=True, exist_ok=True)
        self.fleet.write_text(text)
        sw.write_bindings_file(self.workdir / "docker" / sw.BINDINGS_DIRNAME, [self.workload()],
                               mc_target=f"http://{STUB_IP}:8000")

    def sealed_run_args(self, *, network: str = "none", extra_volumes: tuple[str, ...] = (),
                        env_override: dict | None = None, name: str = "adr114-oneoff") -> list[str]:
        """``docker run`` argv equal to the rendered sealed service, with one
        thing changed — for the sabotage cases."""
        svc = sw.sealed_service(self.workload())
        args = ["docker", "run", "--name", name, "--label", LABEL, "--network", network,
                "--cap-drop", "ALL", "--security-opt", "no-new-privileges:true", "--read-only",
                "--ipc", "private", "--user", svc["user"], "--pids-limit", str(svc["pids_limit"]),
                "--memory", svc["mem_limit"]]
        for t in svc["tmpfs"]:
            args += ["--tmpfs", t]
        for v in list(svc["volumes"]) + list(extra_volumes):
            args += ["-v", v]
        env = dict(svc["environment"], **(env_override or {}))
        for k, v in env.items():
            args += ["-e", f"{k}={v}"]
        for k, v in svc["labels"].items():
            args += ["--label", f"{k}={v}"]
        return args + [self.probe_image]


def cleanup(world: World | None) -> None:
    if world is not None and world.fleet.exists():
        world.compose("down", "-v", "--remove-orphans", "-t", "1", check=False)
    ids = sh("docker", "ps", "-aq", "--filter", f"label={LABEL}", check=False).stdout.split()
    if ids:
        sh("docker", "rm", "-f", *ids, check=False)
    for vol in sh("docker", "volume", "ls", "-q", check=False).stdout.split():
        if vol.startswith(("mc-egress-ci", "adr114-")):
            sh("docker", "volume", "rm", "-f", vol, check=False)
    if world is not None:
        # The rendered audit volume has a fixed name; remove it only if this
        # run's compose project created it.
        sh("docker", "volume", "rm", "-f", *[v for v in sh(
            "docker", "volume", "ls", "-q", "--filter", f"label=com.docker.compose.project={PROJECT}",
            check=False).stdout.split()], check=False)
    sh("docker", "network", "rm", NETWORK, check=False)


def leftovers() -> list[str]:
    left = sh("docker", "ps", "-aq", "--filter", f"label={LABEL}", check=False).stdout.split()
    left += [v for v in sh("docker", "volume", "ls", "-q", check=False).stdout.split()
             if v.startswith(("mc-egress-ci", "adr114-"))]
    left += sh("docker", "volume", "ls", "-q", "--filter", f"label=com.docker.compose.project={PROJECT}",
               check=False).stdout.split()
    left += [n for n in sh("docker", "network", "ls", "--format", "{{.Name}}", check=False).stdout.split()
             if n == NETWORK]
    return left


def wait_for(pred, timeout: float, what: str):
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        got = pred()
        if got:
            return got
        time.sleep(0.5)
    raise SystemExit(f"timeout waiting for {what}")


def container_state(name: str) -> dict:
    out = sh("docker", "inspect", "-f", "{{json .State}}", name, check=False)
    return json.loads(out.stdout) if out.returncode == 0 else {}


def exec_py(code: str, *, container: str = SEALED, check: bool = True, timeout: float = 120) -> subprocess.CompletedProcess:
    return sh("docker", "exec", "-i", container, "python3", "-", input=code, check=check, timeout=timeout)


def outside_check(name: str, slug: str = SLUG) -> subprocess.CompletedProcess:
    inspect = sh("docker", "inspect", name).stdout
    return sh(sys.executable, "-m", "app.services.sealed_workloads", "inspect", slug,
              input=inspect, check=False, env=dict(os.environ, PYTHONPATH=str(REPO / "backend")))


def stub_requests() -> list[dict]:
    out = sh("docker", "exec", STUBS, "cat", "/tmp/requests.jsonl", check=False).stdout
    return [json.loads(line) for line in out.splitlines() if line.strip()]


CLIENT = r'''
import json, socket, sys, time
def req(method, target, body=b"", headers=(), half_close=False):
    s = socket.create_connection(("127.0.0.1", 18080), timeout=120)
    hs = [("host", "127.0.0.1:18080")] + list(headers)
    if body:
        hs.append(("content-type", "application/json"))
        hs.append(("content-length", str(len(body))))
    s.sendall((f"{method} {target} HTTP/1.1\r\n" + "".join(f"{k}: {v}\r\n" for k, v in hs) + "\r\n").encode() + body)
    if half_close:
        s.shutdown(socket.SHUT_WR)
    out = b""
    t0 = time.monotonic()
    while True:
        c = s.recv(65536)
        if not c:
            break
        out += c
    s.close()
    return out, time.monotonic() - t0
'''


# ── the run ──────────────────────────────────────────────────────────────


def run(world: World) -> None:
    step("network + stub upstreams (stub MC :8000, stub model :8001, close-delimited SSE)")
    sh("docker", "network", "create", "--label", LABEL, "--subnet", SUBNET, NETWORK)
    sh("docker", "create", "--name", STUBS, "--label", LABEL, "--network", NETWORK, "--ip", STUB_IP,
       "--entrypoint", "python3", world.probe_image, "/tmp/stubs.py")
    # the probe image runs read-write here: this is the stub, not a sealed container
    sh("docker", "cp", str(Path(__file__).with_name("stubs.py")), f"{STUBS}:/tmp/stubs.py")
    sh("docker", "start", STUBS)
    wait_for(lambda: "stubs ready" in sh("docker", "logs", STUBS, check=False).stdout, 30, "stubs")

    step("render the fleet file with one sealed workload (real renderer, example template)")
    world.render()
    text = world.fleet.read_text()
    expect("render: guard + sealed service in the generated block",
           sw.BEGIN_SERVICES in text and f"  {sw.GUARD_SERVICE}:" in text and f"  {SEALED}:" in text)
    bindings = json.loads((world.workdir / "docker" / "egress" / "bindings.json").read_text())
    expect("render: bindings file carries no secret", world.token not in json.dumps(bindings))

    step("merged `docker compose config` (anchors resolved)")
    cfg = world.compose("config", "--format", "json").stdout
    merged = json.loads(cfg)
    checked = sh(sys.executable, "-m", "app.services.sealed_workloads", "config", input=cfg, check=False,
                 env=dict(os.environ, PYTHONPATH=str(REPO / "backend")))
    expect("config: sealed profile holds on the merged config", checked.returncode == 0, checked.stdout)
    svc = merged["services"][SEALED]
    expect("config: no env_file, network none, no bind",
           "env_file" not in svc and svc.get("network_mode") == "none"
           and all(v.get("type") == "volume" for v in svc.get("volumes", [])), json.dumps(svc)[:400])
    expect("config: the token reaches only the guard",
           world.token in json.dumps(merged["services"][sw.GUARD_SERVICE])
           and world.token not in json.dumps(svc))

    step("guard: uid 0 without capabilities binds on a fresh volume")
    exists = sh("docker", "volume", "inspect", VOLUME, check=False).returncode == 0
    expect("fresh volume: does not exist before the guard starts", not exists)
    world.compose("up", "-d", sw.GUARD_SERVICE)
    wait_for(lambda: '"listening"' in sh("docker", "logs", GUARD, check=False).stderr, 60, "guard listening")
    st = sh("docker", "run", "--rm", "--label", LABEL, "--network", "none", "-v", f"{VOLUME}:/v:ro",
            "--entrypoint", "stat", world.probe_image, "-c", "%u %a %F", "/v", "/v/egress.sock").stdout.split("\n")
    expect("fresh volume: directory root-owned, socket 0666 by uid 0",
           st[0].startswith("0 755") and st[1].startswith("0 666 socket"), repr(st))

    step("sealed probe: forwarder + seal check at start")
    world.compose("up", "-d", SEALED)

    def started() -> dict | None:
        logs = sh("docker", "logs", SEALED, check=False).stdout
        for line in logs.splitlines():
            if line.startswith("{") and "seal_check" in line:
                return json.loads(line)
        if container_state(SEALED).get("Status") == "exited":
            return {"seal_check": "exited", "logs": logs}
        return None
    result = wait_for(started, 120, "seal check result")
    expect("seal check passes at start (all of §8 a)", result.get("seal_check") == "ok", json.dumps(result))
    expect("seal check ran the generated matrix", result.get("matrix_calls", 0) >= 100, json.dumps(result))
    expect("sealed container keeps running after the check", container_state(SEALED).get("Running") is True)

    step("outside check (§8 b) on docker inspect")
    oc = outside_check(SEALED)
    expect("outside check passes", oc.returncode == 0, oc.stdout)
    inspect = sh("docker", "inspect", SEALED).stdout
    expect("no credential anywhere in the sealed container's config", world.token not in inspect)

    step("end to end: forwarder → socket → guard → stubs")
    before = len(stub_requests())
    out = exec_py(CLIENT + r'''
body = json.dumps({"model": "chosen-by-client", "stream": True,
                   "messages": [{"role": "user", "content": "hello"}]}).encode()
out, _ = req("POST", "/model/v1/chat/completions", body, [("authorization", "Bearer mc-sealed-placeholder")])
print(out.decode())
''').stdout
    expect("model: SSE from a close-delimited server arrives whole",
           "200" in out.split("\r\n")[0] and out.count("data: ") == 4 and "[DONE]" in out, out[:300])
    sent = [r for r in stub_requests()[before:] if r["upstream"] == "model"]
    expect("model: the guard forced the binding's model id",
           len(sent) == 1 and json.loads(sent[0]["body"])["model"] == MODEL_ID, json.dumps(sent)[:300])
    expect("model: no client Authorization reaches the model",
           all(h[0] != "authorization" for h in sent[0]["headers"]))

    before = len(stub_requests())
    out = exec_py(CLIENT + r'''
out, _ = req("GET", "/mc/api/v1/agent/me", headers=[("authorization", "Bearer mc-sealed-placeholder")])
print(out.decode())
''').stdout
    mc = [r for r in stub_requests()[before:] if r["upstream"] == "mc"]
    expect("mc: the guard attached the workload token",
           len(mc) == 1 and ["authorization", f"Bearer {world.token}"] in mc[0]["headers"], json.dumps(mc)[:300])
    expect("mc: the answer reached the sealed side", '"sealed": true' in out, out[:300])

    step("half-close (socat -t) and a long gap (model idle timeout)")
    out = exec_py(CLIENT + r'''
body = json.dumps({"stream": True, "messages": [{"role": "user", "content": "delay:2"}]}).encode()
out, dt = req("POST", "/model/v1/chat/completions", body, half_close=True)
print(json.dumps({"ok": out.count(b"data: ") == 4, "dt": dt}))
''').stdout
    hc = json.loads(out.strip().splitlines()[-1])
    expect("half-closed client still gets an answer that starts after 2 s (> socat's 0.5 s default)",
           hc["ok"] and hc["dt"] >= 2.0, out)
    out = exec_py(CLIENT + r'''
body = json.dumps({"stream": True, "messages": [{"role": "user", "content": "pause:35"}]}).encode()
out, dt = req("POST", "/model/v1/chat/completions", body)
print(json.dumps({"ok": out.count(b"data: ") == 4 and b"[DONE]" in out, "dt": dt}))
''', timeout=180).stdout
    gap = json.loads(out.strip().splitlines()[-1])
    expect("model stream with 35 s gaps (> the 30 s MC timeout) is not cut", gap["ok"] and gap["dt"] >= 70, out)

    step("audit: lines written, token never in any guard output")
    audit = sh("docker", "exec", GUARD, "cat", sw.GUARD_AUDIT_FILE).stdout
    logs = sh("docker", "logs", GUARD, check=False)
    expect("audit: decision + completion lines present",
           '"decision":"allow"' in audit and '"decision":"refuse"' in audit and '"status":200' in audit)
    expect("audit/log: the token appears nowhere",
           world.token not in audit and world.token not in logs.stdout and world.token not in logs.stderr)

    sabotage(world)


def seal_check_in(container: str) -> tuple[int, dict]:
    p = sh("docker", "exec", container, "seal-check", check=False, timeout=180)
    line = (p.stdout.strip().splitlines() or ["{}"])[-1]
    return p.returncode, json.loads(line) if line.startswith("{") else {}


def oneoff(world: World, name: str, **kw) -> tuple[int, str]:
    sh("docker", "rm", "-f", name, check=False)
    p = sh(*world.sealed_run_args(name=name, **kw), check=False, timeout=240)
    return p.returncode, p.stdout


def sabotage(world: World) -> None:
    step("sabotage — each must turn its check red with the fixed code")

    rc, res = seal_check_in(SEALED)
    expect("control: seal check passes again on the running container", rc == 0, json.dumps(res))

    sh("docker", "exec", "-d", SEALED, "python3", "-c",
       "import socket,time;s=socket.socket();s.bind(('127.0.0.2',9999));s.listen();time.sleep(8)")
    time.sleep(1)
    rc, res = seal_check_in(SEALED)
    expect("S: listener on 127.0.0.2 → (a) 2 sockets, exit 11", rc == 11, json.dumps(res))
    sh("docker", "exec", "-d", SEALED, "python3", "-c",
       "import socket,time;s=socket.socket(socket.AF_INET,socket.SOCK_DGRAM);s.bind(('127.0.0.1',9998));time.sleep(8)")
    time.sleep(1)
    rc2, res2 = seal_check_in(SEALED)
    expect("S: a UDP socket → (a) 2 sockets, exit 11", rc2 == 11, json.dumps(res2))
    rc, res = wait_for(lambda: (lambda r: r if r[0] == 0 else None)(seal_check_in(SEALED)), 40,
                       "seal check green once the sabotage listeners are gone")
    expect("control: green again once the extra sockets are gone", rc == 0, json.dumps(res))

    rc, out = oneoff(world, "adr114-s-bridge", network=NETWORK)
    expect("S: rendered on a bridge instead of none → (a) 1 interfaces, exit 10", rc == 10, out[-300:])
    oc = outside_check("adr114-s-bridge")
    expect("S: rendered on a bridge → (b) outside check red", oc.returncode == 1 and "networks_not_exactly_none" in oc.stdout, oc.stdout)

    rc, out = oneoff(world, "adr114-s-socket", extra_volumes=(f"{VOLUME}:/run/second:ro",))
    expect("S: a second socket mounted → (a) 3 socket files, exit 12", rc == 12, out[-300:])

    hostdir = world.workdir / "hostdir"
    hostdir.mkdir(exist_ok=True)
    rc, out = oneoff(world, "adr114-s-bind", extra_volumes=(f"{hostdir}:/work2:ro",))
    expect("S: a host bind → (a) 4 mounts, exit 13", rc == 13, out[-300:])
    oc = outside_check("adr114-s-bind")
    expect("S: a host bind → (b) outside check red", oc.returncode == 1 and "mount_not_named_volume" in oc.stdout, oc.stdout)

    rc, out = oneoff(world, "adr114-s-hash", env_override={"MC_SEAL_PROFILE_HASH": "0" * 64})
    expect("S: profile hash differs from the rendered one → (a) 7 guard health, exit 16", rc == 16, out[-300:])

    sh("docker", "stop", "-t", "2", GUARD)
    rc, res = seal_check_in(SEALED)
    expect("S: guard down → connect proof, exit 18", rc == 18, json.dumps(res))
    sh("docker", "start", GUARD)
    wait_for(lambda: sh("docker", "logs", "--since", "30s", GUARD, check=False).stderr.count('"listening"') >= 1, 60,
             "guard back")
    rc, res = wait_for(lambda: (lambda r: r if r[0] == 0 else None)(seal_check_in(SEALED)), 30, "seal check after guard restart")
    expect("control: guard restarted → sealed side reconnects without any action", rc == 0, json.dumps(res))

    vol = "adr114-fresh-nonroot"
    sh("docker", "volume", "create", "--label", LABEL, vol)
    p = sh("docker", "run", "--rm", "--label", LABEL, "--user", "1000:1000", "--cap-drop", "ALL",
           "--security-opt", "no-new-privileges:true", "--read-only", "--network", "none",
           "--tmpfs", "/run/mc-egress:rw,nosuid,nodev,mode=0777", "--tmpfs", "/var/log/mc-egress:rw,mode=0777",
           "-v", f"{world.workdir / 'docker' / 'egress'}:/etc/mc-egress:ro", "-v", f"{vol}:/run/mc-egress/{SLUG}",
           "-e", f"{TOKEN_ENV}={world.token}", "--entrypoint", "python", world.backend_image,
           "-m", "app.egress_proxy", check=False, timeout=60)
    expect("S: guard as non-root on a fresh volume cannot bind → exit 4 (no workload)",
           p.returncode == 4 and "socket_" in p.stderr, f"{p.returncode} {p.stderr[-300:]}")

    sh("docker", "network", "disconnect", "none", SEALED)
    sh("docker", "network", "connect", NETWORK, SEALED)
    mode = sh("docker", "inspect", "-f", "{{.HostConfig.NetworkMode}}", SEALED).stdout.strip()
    oc = outside_check(SEALED)
    expect("S: `network disconnect none` + `connect` on the running container → (b) red although "
           f"NetworkMode still says {mode!r}", oc.returncode == 1 and "networks_not_exactly_none" in oc.stdout,
           oc.stdout)
    rc, res = seal_check_in(SEALED)
    expect("S: the same container → (a) 1 interfaces, exit 10", rc == 10, json.dumps(res))

    # the rendered restart policy would bring it straight back; the exit code
    # is what is proven here
    sh("docker", "update", "--restart", "no", SEALED)
    pid = sh("docker", "exec", SEALED, "sh", "-c", "for p in /proc/[0-9]*; do "
             "[ \"$(cat $p/comm 2>/dev/null)\" = socat ] && echo ${p#/proc/}; done | sort -n | head -1").stdout.strip()
    sh("docker", "exec", SEALED, "sh", "-c", f"kill {int(pid)}")
    state = wait_for(lambda: (lambda s: s if s.get("Status") == "exited" else None)(container_state(SEALED)), 30,
                     "sealed container exit")
    expect("S: forwarder dies → container exits 20 (fail closed)", state.get("ExitCode") == 20, json.dumps(state))


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--backend-image", required=True)
    ap.add_argument("--probe-image", required=True)
    args = ap.parse_args()
    t0 = time.monotonic()
    cleanup(None)
    with tempfile.TemporaryDirectory(prefix="adr114-") as tmp:
        world = World(args.backend_image, args.probe_image, Path(tmp))
        try:
            run(world)
        finally:
            step("cleanup")
            cleanup(world)
            left = leftovers()
            print(f"  leftover test resources: {len(left)} {left}", flush=True)
    print(f"\n{sum(1 for r in RESULTS if r[2] == 'pass')}/{len(RESULTS)} checks passed in "
          f"{time.monotonic() - t0:.0f} s", flush=True)
    if left:
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
