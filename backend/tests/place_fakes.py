"""Stand-ins for the place manager's tests: one small Docker at the gateway's
place, the chat daemon, the guard, a clock. The Docker reads the manager's
own ``docker run`` arguments back into an inspect document, so what the
template makes is what the outside check sees."""
from __future__ import annotations

import json
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path

from sqlmodel.ext.asyncio.session import AsyncSession

from app.models.chat_place import ChatPlace
from app.models.chat_record import Chat
from app.models.runtime import Runtime
from app.services import docker_gateway, places
from app.services.place_guard_client import PlaceGuardError
from tests.conftest import test_engine

IMAGE = "place-image:test"
IMAGE_ID = "sha256:" + "a" * 64
MODEL_ID = "model-for-places"


def _doc_from_run(args: list[str], image_ids: dict[str, str]) -> dict:
    it = iter(args[2:])
    host = {"CapAdd": [], "SecurityOpt": [], "Mounts": [], "RestartPolicy": {"Name": ""}}
    config = {"Labels": {}, "Env": [], "User": "agent"}
    name = image = None
    for arg in it:
        if arg == "--name":
            name = next(it)
        elif arg == "--label":
            key, _, value = next(it).partition("=")
            config["Labels"][key] = value
        elif arg == "--network":
            host["NetworkMode"] = next(it)
        elif arg == "--cap-drop":
            host["CapDrop"] = [next(it)]
        elif arg == "--cap-add":
            host["CapAdd"].append(next(it))
        elif arg == "--security-opt":
            host["SecurityOpt"].append(next(it))
        elif arg == "--pids-limit":
            host["PidsLimit"] = int(next(it))
        elif arg == "--memory":
            host["Memory"] = int(next(it))
        elif arg == "--cpu-shares":
            host["CpuShares"] = int(next(it))
        elif arg == "--restart":
            host["RestartPolicy"] = {"Name": next(it)}
        elif arg == "--entrypoint":
            config["Entrypoint"] = [next(it)]
        elif arg == "--mount":
            parts = dict(p.partition("=")[::2] for p in next(it).split(","))
            m = {"Type": parts["type"], "Source": parts["src"], "Target": parts["dst"]}
            if "readonly" in parts:
                m["ReadOnly"] = True
            if "volume-subpath" in parts:
                m["VolumeOptions"] = {"Subpath": parts["volume-subpath"]}
            host["Mounts"].append(m)
        elif arg == "-e":
            config["Env"].append(next(it))
        else:
            image = arg
    return {
        "Name": "/" + name, "Image": image_ids[image], "State": {"Status": "running"},
        "HostConfig": host, "Config": config,
        "NetworkSettings": {"Networks": {host["NetworkMode"]: {}}},
        "Mounts": [{"Type": m["Type"], "Destination": m["Target"], "RW": not m.get("ReadOnly")}
                   for m in host["Mounts"]],
    }


class FakeDocker:
    def __init__(self) -> None:
        self.images = {IMAGE: IMAGE_ID}
        self.containers: dict[str, dict] = {}
        self.calls: list[list[str]] = []
        self.drained = False
        self.after_run = None  # a hook that changes a fresh container (an attacker)
        self.installing: set[str] = set()  # containers with install processes inside
        self.on_pkill = None  # what ending an install does to the exec waiting on it
        self.docker_free = 50 * 10**9
        self.layer = 10**8

    def status(self, name: str) -> str | None:
        doc = self.containers.get(name)
        return doc["State"]["Status"] if doc else None

    def _set(self, name: str, status: str):
        if name not in self.containers:
            return places.Ran(1, "", f"Error response from daemon: No such container: {name}")
        self.containers[name]["State"]["Status"] = status
        return places.Ran(0, name)

    async def __call__(self, args: list[str]) -> places.Ran:
        self.calls.append(list(args))
        if self.drained and docker_gateway.deferred_in_drain(args):
            raise docker_gateway.DockerDeferred(args, docker_gateway.DrainState(active=True, run_id="r1"))
        verb = args[0]
        if verb == "exec":
            return self._exec(args)
        if args[:3] == ["container", "inspect", "--size"]:
            return places.Ran(0, f"{self.layer}\n") if args[-1] in self.containers else places.Ran(1, "", "No such")
        if args[:2] == ["container", "inspect"]:
            doc = self.containers.get(args[2])
            if doc is None:
                return places.Ran(1, "[]", f"Error: No such container: {args[2]}")
            return places.Ran(0, json.dumps([doc]))
        if args[:2] == ["image", "inspect"]:
            found = self.images.get(args[-1])
            return places.Ran(0, found + "\n") if found else places.Ran(1, "", "No such image")
        if verb == "run":
            doc = _doc_from_run(args, self.images)
            name = doc["Name"][1:]
            if name in self.containers:
                return places.Ran(125, "", "Conflict. The container name is already in use")
            self.containers[name] = doc
            if self.after_run:
                self.after_run(doc)
            return places.Ran(0, "id\n")
        if verb == "start":
            return self._set(args[-1], "running")
        if verb == "stop":
            return self._set(args[-1], "exited")
        if verb == "pause":
            return self._set(args[-1], "paused")
        if verb == "unpause":
            return self._set(args[-1], "running")
        if verb == "rm":
            if self.containers.pop(args[-1], None) is None:
                return places.Ran(1, "", f"Error: No such container: {args[-1]}")
            return places.Ran(0, args[-1])
        if verb == "ps":
            return places.Ran(0, "".join(f"{n}\t{d['State']['Status']}\n" for n, d in self.containers.items()))
        raise AssertionError(f"unexpected docker call {args}")


    def _exec(self, args: list[str]) -> places.Ran:
        name = next(a for a in args[1:] if a.startswith(("mc-place-", "argt-")))
        if self.status(name) != "running":
            return places.Ran(1, "", f"container {name} is not running")
        cmd = args[args.index(name) + 1:]
        if cmd[0] == "pgrep":
            return places.Ran(0 if name in self.installing else 1, "")
        if cmd[0] == "pkill":
            if name in self.installing:
                self.installing.discard(name)
                if self.on_pkill:
                    self.on_pkill(name)
                return places.Ran(0, "")
            return places.Ran(1, "")
        if cmd[0] == "df":
            return places.Ran(0, f"Avail\n{self.docker_free}\n")
        raise AssertionError(f"unexpected docker exec {cmd}")


class FakeDaemon:
    """Answers for every running container; ``states`` overrides by name."""

    def __init__(self, docker: FakeDocker) -> None:
        self.docker = docker
        self.states: dict[str, dict | None] = {}
        self.silent: set[str] = set()
        self.calls = 0

    async def __call__(self, name: str) -> dict | None:
        self.calls += 1
        if name in self.silent or self.docker.status(name) != "running":
            return None
        return self.states.get(name, {"ok": True, "busy": False, "queue": []})


class FakeGuard:
    def __init__(self) -> None:
        self.lists: list[list] = []
        self.served: list[str] = []
        self.down = False
        self.on_send = None

    async def send(self, entries):
        if self.down:
            raise PlaceGuardError("guard_unreachable")
        if self.on_send:
            await self.on_send(entries)
        self.lists.append(list(entries))
        self.served = [e.id for e in entries]
        return self.served

    async def health(self):
        if self.down:
            raise PlaceGuardError("guard_unreachable")
        return list(self.served)


class Clock:
    def __init__(self) -> None:
        self.at = datetime(2030, 1, 1, tzinfo=timezone.utc)
        self.mono = 0.0

    def __call__(self) -> datetime:
        return self.at

    def forward(self, seconds: float) -> None:
        self.at += timedelta(seconds=seconds)
        self.mono += seconds

    async def sleep(self, seconds: float) -> None:
        self.forward(seconds)


async def make_runtime(**kw) -> Runtime:
    async with AsyncSession(test_engine, expire_on_commit=False) as s:
        rt = Runtime(slug=f"rt-{uuid.uuid4().hex[:6]}", display_name="Local model",
                     runtime_type="openai_compatible", endpoint="http://192.0.2.10:8000/v1",
                     model_identifier=MODEL_ID, enabled=True, **kw)
        s.add(rt)
        await s.commit()
        return rt


async def make_place(runtime: Runtime, **kw) -> uuid.UUID:
    async with AsyncSession(test_engine, expire_on_commit=False) as s:
        place = ChatPlace(**kw)
        s.add(place)
        await s.commit()
        s.add(Chat(title="a chat", place_id=place.id, runtime_id=runtime.id))
        await s.commit()
        return place.id


async def row(place_id: uuid.UUID) -> ChatPlace | None:
    async with AsyncSession(test_engine, expire_on_commit=False) as s:
        return await s.get(ChatPlace, place_id)


def build(tmp: Path, *, locks=None, redis=None, enabled=lambda: True, disk=None):
    docker = FakeDocker()
    daemon = FakeDaemon(docker)
    guard = FakeGuard()
    clock = Clock()

    async def _redis():
        if redis is None:
            raise ConnectionError("no redis")
        return redis

    manager = places.PlaceManager(
        sessions=lambda: AsyncSession(test_engine, expire_on_commit=False),
        locks=locks or places.MemoryLocks(), root=tmp / "places", keys_root=tmp / "place-keys",
        image=IMAGE, docker=docker, disk=disk or (lambda _path: None), daemon=daemon,
        guard_send=guard.send, guard_served=guard.health,
        redis=_redis, clock=clock, monotonic=lambda: clock.mono, sleep=clock.sleep, enabled=enabled)

    async def disk_problem() -> str | None:
        # In the loop, not in a thread as MC does it: a real thread ends when it
        # likes, and on SQLite all sessions of a test share one connection, so
        # one session's rollback then hits another's open write.
        return manager._disk(manager._root)

    manager.disk_problem = disk_problem
    return manager, docker, daemon, guard, clock
