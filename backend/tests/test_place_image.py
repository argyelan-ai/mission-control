"""ADR-121 step P3: the omp image as a place. ``place_check.py`` against tables
taken from a real container without a network, and ``place-entrypoint.sh`` with
stand-in programs (Linux only: it reads /proc)."""
from __future__ import annotations

import json
import os
import shutil
import signal
import socket
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path

import pytest

BRIDGE = Path(__file__).resolve().parents[2] / "docker" / "omp-bridge"
ZERO = "0" * 32
#: As `docker run --network none` shows them: tunnels that are down, and the
#: kernel's own null routes on lo.
CLEAN = {
    "sys/class/net/lo/flags": "0x9",
    "sys/class/net/tunl0/flags": "0x80",
    "sys/class/net/bonding_masters": "",
    "proc/net/fib_trie": "Main:\n        |-- 127.0.0.0\n           /8 host LOCAL\n        |-- 127.0.0.1\n           /32 host LOCAL\n",
    "proc/net/route": "Iface\tDestination\tGateway\n",
    "proc/net/if_inet6": f"{ZERO[:-1]}1 01 80 10 80       lo\n",
    "proc/net/ipv6_route": f"{ZERO} 00 {ZERO} 00 {ZERO} ffffffff 00000001 00000000 00200200       lo\n"
                           f"{ZERO[:-1]}1 80 {ZERO} 00 {ZERO} 00000000 00000002 00000000 80200001       lo\n",
    "proc/self/mountinfo": "1 0 0:1 / / rw - overlay overlay rw\n2 1 0:2 /a /run/mc ro,relatime - ext4 /dev/v rw\n",
}


@pytest.fixture
def root():
    # A Unix socket's path is short: not pytest's own long folder.
    folder = Path(tempfile.mkdtemp(prefix="pl", dir="/tmp"))
    for name, text in CLEAN.items():
        (folder / name).parent.mkdir(parents=True, exist_ok=True)
        (folder / name).write_text(text)
    (folder / "run/mc").mkdir(parents=True)
    yield folder
    shutil.rmtree(folder)


@pytest.fixture
def guard(root):
    """Answers each connection with ``guard.says``."""
    server = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    server.bind(str(root / "run/mc/egress.sock"))
    server.listen()

    class Guard:
        says = b"HTTP/1.1 200 OK\r\nContent-Length: 0\r\n\r\n"

    def serve():
        while True:
            try:
                conn, _ = server.accept()
            except OSError:
                return
            with conn:
                conn.recv(4096)
                conn.sendall(Guard.says)

    threading.Thread(target=serve, daemon=True).start()
    yield Guard
    server.close()


def check(root: Path) -> tuple[int, str]:
    done = subprocess.run([sys.executable, str(BRIDGE / "place_check.py"), "--root", str(root)],
                          capture_output=True, text=True, timeout=20)
    said = json.loads(done.stdout)
    assert said["code"] == done.returncode
    return done.returncode, said["detail"]


def test_a_container_without_a_network_is_a_place(root, guard):
    assert check(root) == (0, "ok")
    for name in ("if_inet6", "ipv6_route"):  # a kernel without IPv6
        (root / "proc/net" / name).unlink()
    assert check(root) == (0, "ok")


CASES = {
    "an interface is up": ("sys/class/net/eth0/flags", "0x1003", 10, "interface_up:eth0"),
    "an address": ("proc/net/fib_trie", "        |-- 10.9.8.7\n           /32 host LOCAL\n", 10, "ipv4_address:10.9.8.7"),
    "a route": ("proc/net/route", "eth0\t00000000\t0108090A\n", 10, "ipv4_route"),
    "an IPv6 address": ("proc/net/if_inet6", f"fe80{ZERO[4:]} 02 40 20 80     eth0\n", 10, "ipv6_address_on:eth0"),
    "an IPv6 address on lo": ("proc/net/if_inet6", f"fd00{ZERO[4:]} 01 80 00 80       lo\n", 10, "ipv6_address_on:lo"),
    "an IPv6 route": ("proc/net/ipv6_route", f"{ZERO} 00 {ZERO} 00 {ZERO} 00000400 00000001 00000000 00000003     eth0\n",
                      10, "ipv6_route_on:eth0"),
    "a writable mount on top": ("proc/self/mountinfo", "3 2 0:3 / /run/mc rw - tmpfs tmpfs rw\n", 13, "run_mc_not_a_read_only_mount"),
    "a file beside the socket": ("run/mc/other.sock", "", 13, "beside_the_socket:other.sock"),
}


def test_what_is_no_place_is_refused(root, guard):
    for case, (name, more, code, detail) in CASES.items():
        path = root / name
        before = path.read_text() if path.exists() else None
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text((before or "") + more)
        assert check(root) == (code, detail), case
        path.write_text(before) if before is not None else path.unlink()
        if name.startswith("sys/"):
            path.parent.rmdir()
    assert check(root) == (0, "ok")
    (root / "proc/self/mountinfo").write_text("1 0 0:1 / / rw - overlay overlay rw\n")
    assert check(root) == (13, "run_mc_not_a_read_only_mount")


def test_a_guard_that_does_not_answer_is_refused(root, guard):
    guard.says = b"no http"
    assert check(root) == (18, "no_http_answer")


def test_without_a_guard_or_without_a_table_it_is_refused(root):
    assert check(root) == (18, "socket:FileNotFoundError")
    (root / "proc/net/fib_trie").unlink()
    assert check(root) == (1, "FileNotFoundError")


# ── the start ──────────────────────────────────────────────────────────────


class Start:
    """The entrypoint with stand-ins that write down that they were called."""

    def __init__(self, tmp: Path, *, checked: int = 0, daemon: str = "exit 7", socat: str = "exec sleep 60",
                 settings: str = "exit 0") -> None:
        self.tmp, self.log = tmp, tmp / "log"
        self.bin, self.bridge = tmp / "bin", tmp / "bridge"
        for folder in (self.bin, self.bridge, tmp / "home"):
            folder.mkdir(parents=True)
        self.log.write_text("")
        (tmp / "tcp").write_text("   0: 0100007F:46A0 00000000:0000 0A 0 0\n")
        self._stub(self.bin / "socat", socat)
        self._stub(self.bin / "omp", "")
        self._stub(self.bin / "python3", f'case "$1" in *place_check.py) exit {checked};; *place_settings.py) {settings}; exit $?;; esac\n{daemon}')
        # What render-omp-config.sh reads, as it saw it.
        self._stub(self.bridge / "render-omp-config.sh",
                   'echo "OMP_MODEL_SELECTOR=from-render" > "$OMP_ENV_FILE"\n'
                   'for n in OPENAI_MODEL OMP_CONTEXT_WINDOW OMP_MAX_TOKENS OMP_THINKING_BUDGET; do '
                   'eval "echo $n=\\${$n-unset}"; done > "$HOME/rendered"')
        self.env = {
            "PATH": f"{self.bin}:{os.environ['PATH']}", "HOME": str(tmp / "home"),
            "MC_PLACE_TCP": str(tmp / "tcp"), "MC_PLACE_BRIDGE_DIR": str(self.bridge),
            "MC_PLACE_GITHUB_KEY": str(tmp / "key"), "OMP_DEFAULT_CWD": str(tmp),
            "MC_API_URL": "http://127.0.0.1:18080/mc", "OPENAI_BASE_URL": "http://127.0.0.1:18080/model/v1",
            "OPENAI_MODEL": "some-model", "MC_AGENT_TOKEN": "placeholder",
        }

    def _stub(self, path: Path, body: str) -> None:
        path.write_text(f'#!/bin/sh\necho "$(basename "$0") $*" >> "{self.log}"\n{body}\n')
        path.chmod(0o755)

    def begin(self) -> subprocess.Popen:
        return subprocess.Popen(["sh", str(BRIDGE / "place-entrypoint.sh")], env=self.env, text=True,
                                stdout=subprocess.PIPE, stderr=subprocess.STDOUT)

    def run(self) -> tuple[int, str]:
        process = self.begin()
        out, _ = process.communicate(timeout=30)
        return process.returncode, out

    @property
    def calls(self) -> list[str]:
        return [line.replace(str(self.bridge) + "/", "") for line in self.log.read_text().splitlines()]


@pytest.fixture
def start(tmp_path):
    if not Path("/proc/self/stat").exists():
        pytest.skip("place-entrypoint.sh reads /proc")
    made = iter(range(99))
    return lambda **kw: Start(tmp_path / str(next(made)), **kw)


def test_the_order_and_the_daemons_code(start):
    place = start(daemon='env | sort >> "$HOME/env"; exit 7')
    code, out = place.run()
    assert code == 7, out
    calls = [c.split()[0] + " " + Path(c.split()[-1]).name for c in place.calls]
    assert "socat egress.sock" in calls
    assert [c for c in calls if not c.startswith("socat")] == [
        "python3 place_check.py", "python3 place-settings.json", "render-omp-config.sh --no-bootstrap",
        "omp false", "omp 1", "omp true", "python3 --serve"]
    env = (place.tmp / "home/env").read_text().splitlines()
    proxy = "http://127.0.0.1:18080"
    for line in (f"HTTPS_PROXY={proxy}", f"http_proxy={proxy}", "NODE_USE_ENV_PROXY=1", "NO_PROXY=127.0.0.1,localhost",
                 "MC_TOKEN=placeholder", "OMP_MODEL_SELECTOR=from-render"):
        assert line in env


def test_a_secret_or_a_gap_in_the_environment_stops_it_first(start):
    for name in ("INTERNAL_BOOTSTRAP_SECRET", "GH_TOKEN", "MC_TOKEN", "MC_TOKEN_SOMEBODY", "ANTHROPIC_API_KEY", "CLAUDE_CODE_OAUTH_TOKEN"):
        place = start()
        place.env[name] = "hidden-value"
        code, out = place.run()
        assert (code, place.calls) == (21, []) and name in out and "hidden-value" not in out
    for name in ("MC_API_URL", "OPENAI_BASE_URL", "OPENAI_MODEL", "MC_AGENT_TOKEN"):
        place = start()
        del place.env[name]
        code, out = place.run()
        assert (code, place.calls) == (22, []) and name in out
    place = start()
    place.env["OMP_DEFAULT_CWD"] = "/not/there"
    assert place.run()[0] == 22


def test_a_failed_check_or_a_dead_forwarder_never_starts_the_daemon(start):
    place = start(checked=18)
    assert place.run()[0] == 18
    # The forwarder runs beside it and may be stopped before it wrote its line.
    assert [c for c in place.calls if not c.startswith("socat")] == ["python3 place_check.py"]
    place = start(socat="exit 1")
    (place.tmp / "tcp").write_text("")
    assert place.run()[0] == 20
    assert not [c for c in place.calls if not c.startswith("socat")]


def test_a_forwarder_that_dies_later_takes_the_place_with_it(start):
    place = start(socat="sleep 2", daemon='trap "sleep 1; echo stopped >> $HOME/said; exit 0" TERM; while :; do sleep 0.1; done')
    # wait(), not run(): run() reads until the daemon has closed the pipe too,
    # while the end of PID 1 would kill a daemon still at work.
    process = place.begin()
    assert process.wait(timeout=30) == 20
    assert (place.tmp / "home/said").read_text() == "stopped\n"
    assert "forwarder_died" in process.stdout.read()


def test_term_reaches_the_daemon_and_it_may_finish(start):
    place = start(daemon='trap "sleep 0.5; echo finished >> $HOME/said; exit 0" TERM; echo up >> $HOME/said; while :; do sleep 0.1; done')
    process, said = place.begin(), place.tmp / "home/said"
    for _ in range(100):
        if said.exists():
            break
        time.sleep(0.1)
    process.send_signal(signal.SIGTERM)
    assert process.wait(timeout=10) == 143
    assert said.read_text() == "up\nfinished\n"


def test_the_github_key_is_read_from_its_mount_and_only_for_github(start):
    place = start()
    assert place.run()[0] == 7
    assert not (place.tmp / "home/.gitconfig").exists()
    place = start()
    (place.tmp / "key").write_text("the-key\n")
    assert place.run()[0] == 7
    assert "the-key" not in (place.tmp / "home/.gitconfig").read_text()

    def asked(host: str) -> str:
        return subprocess.run(["git", "credential", "fill"], input=f"protocol=https\nhost={host}\n\n", text=True, capture_output=True,
                              env={**place.env, "GIT_TERMINAL_PROMPT": "0", "GIT_ASKPASS": "", "SSH_ASKPASS": ""}, timeout=10).stdout

    assert "password=the-key\n" in asked("github.com")
    assert "the-key" not in asked("example.com")


def test_the_image_carries_both_and_the_fleet_start_knows_nothing_of_it():
    dockerfile = (BRIDGE / "Dockerfile").read_text()
    for line in ("COPY place_check.py       /opt/omp-bridge/place_check.py", "COPY place-entrypoint.sh  /usr/local/bin/place-entrypoint", "python3-venv"):
        assert line in dockerfile
    assert "place-entrypoint" not in (BRIDGE / "entrypoint.sh").read_text()


# ── what it runs with: asked at every start (P6 step 4) ─────────────────────


def _rendered(place) -> dict[str, str]:
    return dict(line.split("=", 1) for line in (place.tmp / "home/rendered").read_text().splitlines())


def test_the_settings_are_taken_by_name_and_never_run(start):
    """Only the four names, an empty number unsets; whatever else the answer
    holds is no command and no variable."""
    place = start(settings="printf '%s\\n' 'OPENAI_MODEL=new-model' 'OMP_CONTEXT_WINDOW=65536' 'OMP_MAX_TOKENS=' "
                           "'PATH=/nowhere' 'OMP_THINKING_BUDGET=$(touch $HOME/ran)' 'touch $HOME/ran'")
    place.env.update({"OMP_MAX_TOKENS": "999", "OMP_THINKING_BUDGET": "5"})
    assert place.run()[0] == 7
    got = _rendered(place)
    assert got["OPENAI_MODEL"] == "new-model" and got["OMP_CONTEXT_WINDOW"] == "65536"
    assert got["OMP_MAX_TOKENS"] == "unset", "an empty number: not set for this runtime"
    assert got["OMP_THINKING_BUDGET"] == "$(touch $HOME/ran)", "a value, never run (place_settings.py checks it)"
    assert not (place.tmp / "home/ran").exists()
    assert "omp true" in [c.split()[0] + " " + c.split()[-1] for c in place.calls], "PATH stayed"


def test_no_answer_starts_with_the_environment_and_never_stops_it(start):
    for settings in ("exit 0", "exit 3", "echo OPENAI_MODEL="):
        place = start(settings=settings)
        assert place.run()[0] == 7, settings
        assert _rendered(place)["OPENAI_MODEL"] == "some-model"


class _MC:
    """MC's answer to ``GET …/place/settings``, on a free port."""

    def __init__(self) -> None:
        import http.server

        self.answer: tuple[int, bytes] = (200, b"{}")
        self.asked: list[str | None] = []
        self.hang = False
        #: ``raw``: these bytes and nothing else (no status line of HTTP);
        #: ``chunks``: a chunk without a size; ``trickle``: a byte at a time.
        self.broken: str | None = None
        rig = self

        class Handler(http.server.BaseHTTPRequestHandler):
            def do_GET(self):  # noqa: N802
                rig.asked.append(self.headers.get("Authorization"))
                if rig.hang:
                    time.sleep(3)
                status, body = rig.answer
                if rig.broken == "raw":
                    self.wfile.write(b"garbage\r\n\r\n")
                    return
                if rig.broken == "chunks":
                    self.send_response(status)
                    self.send_header("Transfer-Encoding", "chunked")
                    self.end_headers()
                    self.wfile.write(b"zz\r\n" + body + b"\r\n0\r\n\r\n")  # no size: IncompleteRead
                    self.close_connection = True
                    return
                if rig.broken == "trickle":
                    self.send_response(status)
                    self.send_header("Content-Length", str(len(body)))
                    self.end_headers()
                    for byte in body:
                        self.wfile.write(bytes([byte]))
                        self.wfile.flush()
                        time.sleep(0.2)
                    return
                self.send_response(status)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, *args):
                pass

        self.server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.url = f"http://127.0.0.1:{self.server.server_address[1]}/mc"
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def close(self) -> None:
        self.server.shutdown()
        self.server.server_close()


@pytest.fixture
def mc():
    server = _MC()
    yield server
    server.close()


def _settings(mc, tmp_path, *, timeout: float = 2.0) -> tuple[dict[str, str], str]:
    done = subprocess.run([sys.executable, str(BRIDGE / "place_settings.py"), "--last", str(tmp_path / "last.json"),
                           "--timeout", str(timeout)], capture_output=True, text=True, timeout=30,
                          env={"PATH": os.environ["PATH"], "MC_API_URL": mc.url, "MC_AGENT_TOKEN": "place-token",
                               "HTTP_PROXY": "http://192.0.2.1:9", "http_proxy": "http://192.0.2.1:9"})
    assert done.returncode == 0, done.stderr
    return dict(line.split("=", 1) for line in done.stdout.splitlines()), done.stderr


def test_mc_answers_with_the_place_token_and_only_checked_values_pass(mc, tmp_path):
    mc.answer = (200, json.dumps({"model": "claude-opus-4-1[1m]"}).encode())
    assert _settings(mc, tmp_path / "w")[0] == {"OPENAI_MODEL": "claude-opus-4-1[1m]"}, "a name a switch takes"
    mc.asked.clear()
    mc.answer = (200, json.dumps({"model": "provider/model-b", "contextWindow": 131072, "maxTokens": None,
                                  "thinkingBudget": 8192, "PATH": "/nowhere"}).encode())
    got, said = _settings(mc, tmp_path)
    assert mc.asked == ["Bearer place-token"], "through the forwarder, never through a proxy"
    assert got == {"OPENAI_MODEL": "provider/model-b", "OMP_CONTEXT_WINDOW": "131072", "OMP_MAX_TOKENS": "",
                   "OMP_THINKING_BUDGET": "8192"}
    assert '"source": "mc"' in said
    for bad in ({"model": "a b"}, {"model": "$(x)"}, {"model": "-flag"}, {"model": 7}, {"contextWindow": "4096"},
                {"contextWindow": True}, {"contextWindow": 10}, {"maxTokens": -1}, {"thinkingBudget": 1.5}, []):
        mc.answer = (200, json.dumps(bad).encode())
        got, _ = _settings(mc, tmp_path / "x")
        assert got == {}, bad


def test_without_an_answer_the_last_start_counts_and_it_says_so(mc, tmp_path):
    mc.answer = (200, json.dumps({"model": "model-b", "contextWindow": 65536, "maxTokens": None,
                                  "thinkingBudget": 0}).encode())
    first, _ = _settings(mc, tmp_path)
    too_long = json.dumps({"model": "model-c", "pad": "x" * 5000}).encode()
    for answer in ((503, b"{}"), (200, b"not json"), (200, too_long), (404, b'{"model": "model-c"}')):
        mc.answer = answer
        again, said = _settings(mc, tmp_path)
        assert again == first, answer
        assert '"source": "last"' in said and "mc_did_not_answer" in said
    (tmp_path / "last.json").write_text('{"OPENAI_MODEL": "$(x)", "OMP_CONTEXT_WINDOW": "1e9"}')
    again, said = _settings(mc, tmp_path)
    assert again == {} and '"source": "environment"' in said, "the stored values are checked again"


def test_whether_the_model_sees_pictures_passes_and_is_kept_for_the_next_start(mc, tmp_path):
    for said in ("text", "text,image"):
        mc.answer = (200, json.dumps({"model": "model-b", "modelInput": said}).encode())
        first, _ = _settings(mc, tmp_path)
        assert first == {"OPENAI_MODEL": "model-b", "OMP_MODEL_INPUT": said}
        mc.answer = (503, b"{}")
        assert _settings(mc, tmp_path)[0] == first
    for bad in ("image", "text,image,$(x)", "", None, True, ["text", "image"]):
        mc.answer = (200, json.dumps({"model": "model-b", "modelInput": bad}).encode())
        assert _settings(mc, tmp_path / "x")[0] == {"OPENAI_MODEL": "model-b"}, bad


def test_the_entrypoint_takes_every_name_the_settings_can_say():
    """A name the script prints and the entrypoint does not know is lost
    without a word."""
    import importlib.util
    import re

    spec = importlib.util.spec_from_file_location("place_settings", BRIDGE / "place_settings.py")
    place_settings = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(place_settings)
    said = place_settings.checked({"model": "m", "contextWindow": 4096, "maxTokens": 4096, "thinkingBudget": 1,
                                   "modelInput": "text"})
    assert set(said) == set(re.findall(r"\) take (\w+) ", (BRIDGE / "place-entrypoint.sh").read_text()))


def test_any_broken_answer_falls_back_to_the_last_start(mc, tmp_path):
    mc.answer = (200, json.dumps({"model": "model-b", "contextWindow": 65536}).encode())
    first, _ = _settings(mc, tmp_path)
    for broken in ("raw", "chunks"):  # BadStatusLine, IncompleteRead: http.client's own errors
        mc.broken = broken
        again, said = _settings(mc, tmp_path)
        assert again == first and '"source": "last"' in said, (broken, said)


def test_an_answer_that_trickles_costs_one_deadline_never_the_start(mc, tmp_path):
    """The timeout of a socket counts per read; the question has one deadline."""
    mc.answer = (200, json.dumps({"model": "model-b", "pad": "x" * 30}).encode())  # some 50 bytes, 0.2 s each
    mc.broken = "trickle"
    began = time.monotonic()
    got, said = _settings(mc, tmp_path, timeout=1.0)
    assert time.monotonic() - began < 3.0, "one deadline for the whole question"
    assert got == {} and '"source": "environment"' in said


def test_the_place_takes_every_model_name_a_switch_takes():
    """One grammar: what ``chat_switch`` lets through, the place takes, and
    nothing more."""
    import importlib.util

    from app.services import chat_switch

    spec = importlib.util.spec_from_file_location("place_settings", BRIDGE / "place_settings.py")
    place_settings = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(place_settings)
    assert place_settings.MODEL_PATTERN == chat_switch.MODEL_PATTERN
    import re

    for name in ("sonnet", "claude-opus-4-1[1m]", "provider/model", "model:tag", "a@b+c", "x" * 200,
                 "x" * 201, "-flag", "a b", "a\n", "$(x)", "a;b", "[1m]", ""):
        switch = re.fullmatch(chat_switch.MODEL_PATTERN, name) is not None
        assert ("OPENAI_MODEL" in place_settings.checked({"model": name})) is switch, name


def test_an_mc_that_hangs_costs_a_few_seconds_never_the_start(mc, tmp_path):
    mc.hang = True
    began = time.monotonic()
    got, said = _settings(mc, tmp_path, timeout=0.5)
    assert time.monotonic() - began < 2.5 and got == {} and '"source": "environment"' in said
