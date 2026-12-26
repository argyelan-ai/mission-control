"""ADR-121 §8 (P5c): ``mc install`` — the names, its own lock, what refuses
while it runs, what ends it, the disk limits, the guard's rule, the CLI verb
and the image's wrapper. Races run on real events, never on sleeps."""
from __future__ import annotations

import asyncio
import json
import logging
import os
import subprocess
import sys
from pathlib import Path
from uuid import uuid4

import fakeredis.aioredis
import pytest

from app.egress_proxy import body_filters
from app.egress_proxy.body_filters import BodyRefused
from app.services import place_disk, place_install, places
from tests.place_fakes import build, make_place, make_runtime, row

REPO = Path(__file__).resolve().parents[2]
BRIDGE = REPO / "docker" / "omp-bridge"


class FakeInstall:
    """The ``docker exec … timeout … install`` call: runs until the test
    finishes it or MC's ``pkill`` ends it (then 143, as ``timeout`` answers
    a TERM)."""

    def __init__(self, docker) -> None:
        self.docker = docker
        self.calls: list[list[str]] = []
        self.started = asyncio.Event()
        self._end: asyncio.Future | None = None
        docker.on_pkill = lambda name: self.finish(143, "Terminated")

    async def __call__(self, args: list[str]) -> tuple[int, str]:
        self.calls.append(args)
        name = args[args.index("timeout") - 1]
        if self.docker.status(name) != "running":
            return 1, "container is not running"
        self.docker.installing.add(name)
        self._end = asyncio.get_running_loop().create_future()
        self.started.set()
        code, out = await self._end
        self.docker.installing.discard(name)
        return code, out

    def finish(self, code: int = 0, out: str = "Setting up jq") -> None:
        if self._end is not None and not self._end.done():
            self._end.set_result((code, out))


@pytest.fixture
async def redis():
    r = fakeredis.aioredis.FakeRedis(decode_responses=True)
    yield r
    await r.aclose()


@pytest.fixture
def host_free():
    return {"free": 100 * 10**9}


@pytest.fixture
async def rig(tmp_path, redis, host_free):
    manager, docker, daemon, guard, clock = build(tmp_path, redis=redis)
    fake = FakeInstall(docker)

    async def disk(run, name, path):
        return await place_disk.problem(run, name, path, free=lambda p: host_free["free"])

    manager.installs = place_install.Installer(manager, run_exec=fake, disk=disk)
    runtime = await make_runtime()
    pid = await make_place(runtime)
    assert (await manager.ensure_on(pid)).status == "ready"
    return manager, docker, daemon, clock, fake, pid


async def _settle(manager):
    """Wait until the install tasks of this manager are over."""
    tasks = list(manager.installs._tasks)
    if tasks:
        await asyncio.wait(tasks, timeout=5)


def _t(coro):
    """A call that must not wait for an install: a wait is a failure, not a hang."""
    return asyncio.wait_for(coro, 2)


async def _running(manager, fake, pid, names=("jq",)):
    status = await asyncio.wait_for(manager.installs.start(pid, list(names)), 5)
    assert status["state"] == "running"
    await asyncio.wait_for(fake.started.wait(), 5)
    return status


# ── names ────────────────────────────────────────────────────────────────


def test_names_that_pass_and_names_that_never_pass():
    good = ["jq", "libssl3", "g++", "python3.11-venv", "libfoo1=1.2-3+deb12u1", "tzdata=2024a-0+deb12u1"]
    assert place_install.check_packages(good) == good
    for bad in ("-o", "--allow-unauthenticated", "-oAPT::Get::AllowUnauthenticated=1", "jq;rm", "jq x",
                "JQ", "j", "../jq", "/tmp/x.deb", "jq=", "jq=1 2", "jq\n", "", "a" * 64, "jq=$(id)", "git-", "git-=1"):  # to apt "git-" means: remove git
        with pytest.raises(place_install.InstallRefused) as caught:
            place_install.check_packages([bad])
        assert caught.value.code == "bad_name", bad
    with pytest.raises(place_install.InstallRefused) as caught:
        place_install.check_packages([f"pkg{i}" for i in range(21)])
    assert caught.value.code == "too_many"
    with pytest.raises(place_install.InstallRefused) as caught:
        place_install.check_packages([])
    assert caught.value.code == "none"
    with pytest.raises(place_install.InstallRefused):
        place_install.check_packages([["jq"]])


def test_the_guard_holds_the_same_names():
    assert body_filters.PACKAGE_RE.pattern == place_install.PACKAGE_RE.pattern
    assert body_filters.MAX_PACKAGES == place_install.MAX_PACKAGES
    rule = body_filters.BODY_FILTERS["mc.place_install"]
    assert json.loads(rule(b'{"packages":["jq","curl=7.88.1-10"]}').body) == {"packages": ["jq", "curl=7.88.1-10"]}
    for body in (b'{"packages":["-o"]}', b'{"packages":["jq"],"options":"-y"}', b'{"packages":[]}',
                 b'{"packages":"jq"}', b'{}', json.dumps({"packages": [f"p{i}x" for i in range(21)]}).encode(),
                 b'[]', b'{"packages":["jq","jq;id"]}'):
        with pytest.raises(BodyRefused):
            rule(body)


def test_the_route_and_the_guard_rule_are_there():
    from app.egress_proxy.place_policy import PLACE_PROFILE_RAW
    from app.sealed_routes import PLACE_TOKEN_ROUTES

    path = "/api/v1/chat-record/agent/me/place/install"
    assert {("POST", path), ("GET", path)} <= PLACE_TOKEN_ROUTES
    rules = {(r["method"], r["path"]): r.get("body") for r in json.loads(PLACE_PROFILE_RAW)["upstreams"]["mc"]["rules"]}
    assert rules[("POST", path)] == "mc.place_install" and rules[("GET", path)] is None


# ── one install ──────────────────────────────────────────────────────────


async def test_an_install_as_root_through_timeout_and_its_result(rig, caplog):
    manager, docker, daemon, clock, fake, pid = rig
    caplog.set_level(logging.INFO, logger="mc.places")
    await _running(manager, fake, pid, ["jq", "curl=7.88.1-10"])
    assert fake.calls == [["exec", "-u", "0", "-w", "/", "-e", "HOME=/root", "-e", "DEBIAN_FRONTEND=noninteractive", manager.name(pid),
                           "timeout", "-k", str(place_install.KILL_AFTER_S), str(place_install.INSTALL_LIMIT_S),
                           place_install.SCRIPT, "--", "jq", "curl=7.88.1-10"]]
    assert (await manager.installs.status(pid))["state"] == "running"
    fake.finish(0, "x" * 9000 + "Setting up jq (1.6-2.1)")
    await _settle(manager)
    status = await manager.installs.status(pid)
    assert status["state"] == "done" and status["exitCode"] == 0
    assert len(status["output"]) <= place_install.TAIL_CHARS and status["output"].endswith("Setting up jq (1.6-2.1)")
    line = next(r.getMessage() for r in caplog.records if "result=done" in r.getMessage())
    assert "packages=jq curl=7.88.1-10" in line and "seconds=" in line


async def test_end_code_names_the_result(rig):
    manager, docker, daemon, clock, fake, pid = rig
    for code, state, reason in ((124, "time_limit", None), (137, "time_limit", None), (100, "failed", "exit_100")):
        fake.started.clear()
        await _running(manager, fake, pid)
        fake.finish(code, "E: Unable to locate package")
        await _settle(manager)
        status = await manager.installs.status(pid)
        assert (status["state"], status["reason"]) == (state, reason), code


async def test_a_second_install_waits_for_nobody_it_is_refused(rig):
    manager, docker, daemon, clock, fake, pid = rig
    await _running(manager, fake, pid)
    with pytest.raises(place_install.InstallRefused) as caught:
        await manager.installs.start(pid, ["curl"])
    assert caught.value.code == "install_running"
    assert len(fake.calls) == 1
    fake.finish()
    await _settle(manager)


async def test_a_message_never_waits_for_an_install(rig):
    manager, docker, daemon, clock, fake, pid = rig
    await _running(manager, fake, pid)
    try:
        async with asyncio.timeout(1):
            async with manager.holding(pid) as out:
                assert out.status == "ready"
    finally:
        fake.finish()
    await _settle(manager)


async def test_not_on_means_no_install(rig):
    manager, docker, daemon, clock, fake, pid = rig
    clock.forward(places.QUIET_OFF_S + 1)
    assert (await _t(manager.turn_off(pid, quiet=places.QUIET_OFF_S))).status == "done"
    with pytest.raises(place_install.InstallRefused) as caught:
        await manager.installs.start(pid, ["jq"])
    assert caught.value.code == "place_not_on" and fake.calls == []


async def test_refused_while_the_layer_is_over_or_a_disk_is_low(rig, host_free):
    manager, docker, daemon, clock, fake, pid = rig
    for change, code in ((lambda: setattr(docker, "layer", place_disk.LAYER_MAX_BYTES + 1), place_disk.LAYER_OVER),
                         (lambda: setattr(docker, "docker_free", place_disk.DOCKER_FREE_MIN_BYTES - 1), place_disk.DOCKER_LOW),
                         (lambda: host_free.update(free=place_disk.HOST_FREE_MIN_BYTES - 1), place_disk.HOST_LOW)):
        docker.layer, docker.docker_free, host_free["free"] = 10**8, 50 * 10**9, 100 * 10**9
        change()
        with pytest.raises(place_install.InstallRefused) as caught:
            await manager.installs.start(pid, ["jq"])
        assert caught.value.code == code
    assert fake.calls == []


async def test_a_disk_that_cannot_be_read_refuses():
    async def broken(args):
        return places.Ran(1, "", "boom")

    assert await place_disk.problem(broken, "c", Path("/"), free=lambda p: 10**12) == place_disk.UNKNOWN


async def test_an_install_that_grows_past_the_layer_limit_is_ended(rig, monkeypatch):
    manager, docker, daemon, clock, fake, pid = rig
    monkeypatch.setattr(place_install, "WATCH_S", 0.01)
    await _running(manager, fake, pid)
    docker.layer = place_disk.LAYER_MAX_BYTES + 1
    await _settle(manager)
    status = await manager.installs.status(pid)
    assert (status["state"], status["reason"]) == ("ended", place_disk.LAYER_OVER)


# ── what refuses, what ends it ───────────────────────────────────────────


async def test_pause_renew_github_and_quiet_off_refuse_while_it_runs(rig):
    manager, docker, daemon, clock, fake, pid = rig
    await _running(manager, fake, pid)
    clock.forward(places.QUIET_OFF_S + 1)
    assert (await _t(manager.pause(pid))).reason == "installing"
    assert (await _t(manager.renew(pid))).reason == "installing"
    assert (await _t(manager.set_github(pid, True))).reason == "installing"
    assert (await _t(manager.turn_off(pid, quiet=places.QUIET_OFF_S))).reason == "installing"
    await _t(manager.quiet_tick())
    assert (await row(pid)).state == "on" and (await row(pid)).github is False
    assert docker.status(manager.name(pid)) == "running" and fake._end is not None and not fake._end.done()
    fake.finish()
    await _settle(manager)
    assert (await _t(manager.pause(pid))).status == "done"


async def test_operator_turn_off_during_a_turn_leaves_the_install(rig):
    manager, docker, daemon, clock, fake, pid = rig
    await _running(manager, fake, pid)
    daemon.states[manager.name(pid)] = {"ok": True, "busy": True, "queue": []}
    assert (await _t(manager.turn_off(pid, operator=True))).reason == "busy"
    assert not fake._end.done() and manager.name(pid) in docker.installing
    fake.finish()
    await _settle(manager)


async def test_operator_turn_off_with_a_deaf_daemon_ends_the_install_first(rig):
    manager, docker, daemon, clock, fake, pid = rig
    await _running(manager, fake, pid)
    daemon.silent.add(manager.name(pid))
    order = []
    stop = docker.__call__

    async def watch(args):
        if "pkill" in args or args[0] == "stop":
            order.append("pkill" if "pkill" in args else "stop")
        return await stop(args)

    manager._docker = watch
    assert (await _t(manager.turn_off(pid, operator=True))).status == "done"
    assert order[0] == "pkill" and "stop" in order
    await _settle(manager)
    status = await manager.installs.status(pid)
    assert (status["state"], status["reason"]) == ("ended", "turned_off")
    assert (await row(pid)).state == "off"


async def test_delete_ends_the_install_before_it_waits_for_the_place(rig):
    manager, docker, daemon, clock, fake, pid = rig
    await _running(manager, fake, pid)
    async with asyncio.timeout(2), manager._locks.place(pid):  # a message holds the place
        deleting = asyncio.create_task(manager.delete(pid))
        while manager.name(pid) in docker.installing:
            await asyncio.sleep(0)
        assert not deleting.done()
    async with asyncio.timeout(2):
        assert (await deleting).status == "done"
    await _settle(manager)
    assert (await manager.installs.status(pid))["reason"] == "deleted"
    assert await row(pid) is None


async def test_what_a_dead_backend_left_is_ended_before_anyone_acts(rig, redis):
    manager, docker, daemon, clock, fake, pid = rig
    name = manager.name(pid)
    await redis.set(f"mc:place:install:{pid}", json.dumps({"state": "running", "packages": ["jq"]}))
    docker.installing.add(name)  # processes inside, nobody holds the lock
    status = await manager.installs.status(pid)
    assert (status["state"], status["reason"]) == ("ended", "backend_restarted")
    await _t(manager.reconcile())  # a starting backend
    assert name not in docker.installing
    docker.installing.add(name)
    clock.forward(places.QUIET_PAUSE_S + 1)
    assert (await _t(manager.pause(pid))).status == "done"
    assert name not in docker.installing


async def test_a_new_install_first_ends_what_a_dead_backend_left(rig):
    manager, docker, daemon, clock, fake, pid = rig
    docker.installing.add(manager.name(pid))
    await _running(manager, fake, pid)
    assert [c for c in docker.calls if "pkill" in c], "two apt at once would wait for each other's lock"
    fake.finish()
    await _settle(manager)
    assert (await manager.installs.status(pid))["state"] == "done"


async def test_an_install_ends_at_the_limit_also_when_timeout_is_gone(rig, monkeypatch):
    manager, docker, daemon, clock, fake, pid = rig
    monkeypatch.setattr(place_install, "WATCH_S", 0.01)
    monkeypatch.setattr(place_install, "INSTALL_LIMIT_S", -1000)
    await _running(manager, fake, pid)
    await asyncio.wait_for(_settle(manager), 5)
    status = await manager.installs.status(pid)
    assert (status["state"], status["reason"]) == ("ended", "time_limit")


async def test_install_lock_is_not_the_place_lock(rig):
    manager, docker, daemon, clock, fake, pid = rig
    async with manager._locks.install(pid) as a:
        assert a
        async with manager._locks.place(pid, wait=False) as b:
            assert b
        async with manager._locks.install(pid, wait=False) as c:
            assert not c


# ── the verb and the wrapper ─────────────────────────────────────────────


def _cli():
    sys.path.insert(0, str(REPO / "scripts" / "mc-cli"))
    from mc_cli import commands
    from mc_cli.__main__ import build_parser

    return commands, build_parser


def test_mc_install_starts_then_asks_until_the_end(capsys):
    commands, build_parser = _cli()
    answers = iter([{"state": "running"}, {"state": "running"},
                    {"state": "done", "packages": ["jq"], "seconds": 7.5, "output": "Setting up jq"}])
    calls = []

    class Client:
        def request(self, method, path, body=None, **kw):
            calls.append((method, path, body))
            return {"state": "running"} if method == "POST" else next(answers)

    args = build_parser().parse_args(["install", "jq"])
    assert commands._cmd_install(args, Client(), None, sleep=lambda s: None) == 0
    assert calls[0] == ("POST", "/api/v1/chat-record/agent/me/place/install", {"packages": ["jq"]})
    assert [c[0] for c in calls[1:]] == ["GET"] * 3
    out = capsys.readouterr().out
    assert "Setting up jq" in out and "installed: jq after 7.5 s" in out


def test_mc_install_says_why_it_is_refused():
    commands, build_parser = _cli()
    from mc_cli.errors import ClientError, UsageError

    class Client:
        def request(self, method, path, body=None, **kw):
            raise ClientError('HTTP 409 POST x: {"detail":{"code":"install_running"}}')

    with pytest.raises(UsageError, match="another install is running"):
        commands._cmd_install(build_parser().parse_args(["install", "jq"]), Client(), None)


@pytest.fixture
def wrapper(tmp_path):
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    for name in ("sudo", "apt", "apt-get"):
        (bin_dir / name).symlink_to(BRIDGE / "place-sudo.sh")
    (bin_dir / "mc").write_text('#!/bin/sh\necho "mc $*"\n')
    (bin_dir / "mc").chmod(0o755)

    def run(*argv, place="1"):
        env = {"PATH": f"{bin_dir}:/usr/bin:/bin", "MC_PLACE": place}
        return subprocess.run([str(bin_dir / argv[0]), *argv[1:]], env=env, capture_output=True,
                              text=True, stdin=subprocess.DEVNULL, timeout=10)

    return run


def test_the_wrapper_sends_installs_to_mc_and_refuses_the_rest(wrapper):
    if os.geteuid() == 0:
        pytest.skip("the wrapper passes root through")
    for argv in (("sudo", "apt", "install", "jq"), ("sudo", "apt-get", "install", "-y", "jq"),
                 ("apt", "install", "jq"), ("sudo", "-E", "apt-get", "-y", "install", "--no-install-recommends", "jq")):
        ran = wrapper(*argv)
        assert (ran.returncode, ran.stdout.strip()) == (0, "mc install jq"), argv
    ran = wrapper("sudo", "rm", "x")
    assert ran.returncode == 1 and ran.stdout == ""
    assert ran.stderr.strip() == ("No root here: only installing works, with mc install NAME… "
                                  "(or sudo apt install NAME…); everything else runs without sudo.")
    for argv in (("sudo", "apt", "install", "-o", "APT::x=1", "jq"), ("sudo", "apt", "remove", "jq"),
                 ("sudo",), ("sudo", "sh", "-c", "id")):
        ran = wrapper(*argv)
        assert ran.returncode == 1 and "mc install" not in ran.stdout, argv
    assert wrapper("sudo", "apt", "update").returncode == 0


def test_the_install_script_checks_the_names_itself(tmp_path):
    for argv in (["--", "-o", "x"], ["--"], ["--", "jq;id"], ["--", "git\n-rf"], ["--", *[f"p{i}x" for i in range(21)]]):
        ran = subprocess.run(["sh", str(BRIDGE / "place-install.sh"), *argv], capture_output=True, text=True,
                             stdin=subprocess.DEVNULL, timeout=10, env={"PATH": "/usr/bin:/bin"})
        assert ran.returncode == 2, argv


def test_the_install_script_takes_exact_names_only(tmp_path):
    """To apt ``lib.+`` is a pattern and ``jq+`` an instruction."""
    log = tmp_path / "log"
    for tool, body in {"dpkg": "", "apt-get": f'echo "$*" >> {log}', "apt-cache": "printf 'jq\\ng++\\nlibfoo\\n'"}.items():
        (tmp_path / tool).write_text(f"#!/bin/sh\n{body}\n")
        (tmp_path / tool).chmod(0o755)

    def run(name):
        log.write_text("")
        ran = subprocess.run(["sh", str(BRIDGE / "place-install.sh"), "--", name], capture_output=True, text=True,
                             stdin=subprocess.DEVNULL, timeout=10,
                             env={"PATH": f"{tmp_path}:/usr/bin:/bin", "http_proxy": "http://p"})
        return ran.returncode, "install" in log.read_text()

    for name in ("jq", "g++", "jq=1.6-2"):
        assert run(name) == (0, True), name
    for name in ("lib.+", "jq+", "nope", "libfo"):
        assert run(name) == (100, False), name


def test_the_image_has_the_script_and_the_wrapper():
    text = (BRIDGE / "Dockerfile").read_text()
    assert "COPY place-install.sh     /usr/local/lib/mc-place/install" in text
    assert "COPY place-sudo.sh        /usr/local/lib/mc-place/sudo" in text
    assert 'for c in sudo apt apt-get; do ln -sf /usr/local/lib/mc-place/sudo "/usr/local/bin/$c"; done' in text
    assert place_install.SCRIPT == "/usr/local/lib/mc-place/install"


# ── the route ────────────────────────────────────────────────────────────

ROUTE = "/api/v1/chat-record/agent/me/place/install"


class _Installs:
    def __init__(self) -> None:
        self.started: list = []

    async def start(self, place_id, names):
        self.started.append((place_id, names))
        if names == ["-o"]:
            raise place_install.InstallRefused("bad_name")
        if names == ["busy"]:
            raise place_install.InstallRefused("install_running")
        return {"state": "running", "packages": names}

    async def status(self, place_id):
        return {"state": "done", "place": str(place_id)} if self.started else None


async def test_the_route_installs_in_the_callers_own_place_only(client, make_agent, monkeypatch):
    from types import SimpleNamespace

    from app.auth import generate_agent_token
    from app.config import settings
    from app.scopes import Scope
    from tests.test_place_token_routes import _bearer, _place_with_chat

    monkeypatch.setattr(settings, "chat_record_enabled", True)
    monkeypatch.setattr(settings, "places_per_chat", True)
    installs = _Installs()
    monkeypatch.setattr(places, "manager", lambda: SimpleNamespace(installs=installs))
    one = await _place_with_chat()
    headers = _bearer(one.raw)
    assert (await client.get(ROUTE, headers=headers)).status_code == 404
    answer = await client.post(ROUTE, json={"packages": ["jq"]}, headers=headers)
    assert answer.status_code == 202 and answer.json() == {"state": "running", "packages": ["jq"]}
    assert installs.started == [(one.place.id, ["jq"])]
    assert (await client.get(ROUTE, headers=headers)).json()["place"] == str(one.place.id)
    assert (await client.post(ROUTE, json={"packages": ["-o"]}, headers=headers)).status_code == 422
    assert (await client.post(ROUTE, json={"packages": ["busy"]}, headers=headers)).status_code == 409
    for body in ({"packages": ["jq"], "placeId": str(uuid4())}, {"packages": []},
                 {"packages": [f"p{i}x" for i in range(21)]}):
        assert (await client.post(ROUTE, json=body, headers=headers)).status_code == 422, body
    raw, token_hash = generate_agent_token()
    await make_agent(name=f"Harness-{uuid4().hex[:6]}", agent_runtime="manual",
                     agent_token_hash=token_hash, scopes=[Scope.CHAT_SESSION.value])
    assert (await client.post(ROUTE, json={"packages": ["jq"]}, headers=_bearer(raw))).status_code == 403
    assert (await client.post(ROUTE, json={"packages": ["jq"]})).status_code in (401, 403)
    assert len(installs.started) == 3
    monkeypatch.setattr(settings, "places_per_chat", False)
    assert (await client.post(ROUTE, json={"packages": ["jq"]}, headers=headers)).status_code == 409


def test_the_wrapper_leaves_apt_without_root_alone(wrapper):
    # ``apt help`` costs nothing; ``apt list --installed`` took over 10 s on a CI runner.
    ran = wrapper("apt", "help")
    assert "Only plain installs" not in ran.stderr and "No root here" not in ran.stderr
    ran = wrapper("sudo", "apt", "help")
    assert ran.returncode == 1 and "No root here" in ran.stderr
