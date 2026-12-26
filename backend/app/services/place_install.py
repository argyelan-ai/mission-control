"""``mc install``: programs in a chat's own place (ADR-121 §8).

The agent never becomes root. It asks MC (``POST …/agent/me/place/install``,
through the guard); MC checks the names and runs the image's install script
as root with ``docker exec -u 0``, under ``timeout`` inside the place, so the
time limit holds even when the backend is gone. The script
(``docker/omp-bridge/place-install.sh``) finishes what an ended install left
(``dpkg --configure -a``), reads the Debian lists and installs through the
place's own way out.

- **Start, then ask.** The route answers at once; the agent asks for the
  result (``GET``) until it is there. An install takes minutes, the guard
  gives an MC request 30 s, and a cut connection loses nothing: the install
  goes on, the next ask finds it.
- **Its own lock.** One install lock per place, held for the whole install;
  the place lock only for the moment that sees the place is on, so a message
  to the chat never waits for an install. Pause, renew, the GitHub switch and
  the quiet clock refuse while it is held; Turn off and delete end the
  install first. Order: install lock, then place lock; nobody holding a
  place lock ever waits for an install lock.
- **What is left of an install** whose backend died (its lock went with its
  connection, its processes did not) is ended by the next one who looks:
  :meth:`Installer.running` ends it when the lock is free.
- **Disk** (``place_disk``): refused while the writable layer is over its
  limit or a disk is low, looked at again every ``WATCH_S`` while it runs,
  and ended at the limit.

The status (one per place, the last one) lives in Redis for a day. Package
names, result and duration are logged; never a token.
"""
from __future__ import annotations

import asyncio
import json
import logging
import re
import time
import uuid
from datetime import datetime
from typing import TYPE_CHECKING, Any, Awaitable, Callable, Sequence

from app.services import docker_gateway, place_disk

if TYPE_CHECKING:  # pragma: no cover
    from app.services.places import PlaceManager

logger = logging.getLogger("mc.places")

SCRIPT = "/usr/local/lib/mc-place/install"
INSTALL_LIMIT_S = 600
KILL_AFTER_S = 15
#: How long after the limit a note may still say "running" (the kill, the
#: result's way to Redis). Past it nobody is left to write the end.
NOTE_GRACE_S = 60
MAX_PACKAGES = 20
TAIL_CHARS = 4000
WATCH_S = 10.0
STATUS_TTL_S = 24 * 60 * 60
#: A Debian package name, optionally ``=version``. Never starts with ``-``,
#: so nothing can be an option; ``--`` stands before the names as well. Never
#: ends with ``-`` either: to apt, ``git-`` means "remove git".
#: The guard holds the same pattern (``body_filters.PACKAGE_RE``).
PACKAGE_RE = re.compile(r"[a-z0-9][a-z0-9+.-]{0,61}[a-z0-9+.](?:=[A-Za-z0-9.+~:-]{1,64})?")

RUNNING, DONE, FAILED, TIME_LIMIT, ENDED = "running", "done", "failed", "time_limit", "ended"


class InstallRefused(Exception):
    """``code``: bad_name · too_many · none · install_running · place_not_on ·
    status_unreachable · a ``place_disk`` code."""

    def __init__(self, code: str) -> None:
        super().__init__(code)
        self.code = code


def check_packages(names: Sequence[Any]) -> list[str]:
    if not names:
        raise InstallRefused("none")
    if len(names) > MAX_PACKAGES:
        raise InstallRefused("too_many")
    if not all(isinstance(n, str) and PACKAGE_RE.fullmatch(n) for n in names):
        raise InstallRefused("bad_name")
    return list(dict.fromkeys(names))


async def gateway_exec(args: list[str]) -> tuple[int, str]:
    """``docker <args>``; the exit code and the end of the output, bounded."""
    proc = await docker_gateway.create_subprocess(
        args, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.STDOUT)
    tail = bytearray()
    while chunk := await proc.stdout.read(65536):
        tail += chunk
        del tail[:-TAIL_CHARS * 4]
    return await proc.wait(), tail.decode("utf-8", errors="replace")[-TAIL_CHARS:]


class Installer:
    def __init__(self, manager: "PlaceManager", *,
                 run_exec: Callable[[list[str]], Awaitable[tuple[int, str]]] = gateway_exec,
                 disk: Callable[..., Awaitable[str | None]] = place_disk.problem) -> None:
        self._m = manager
        self._exec = run_exec
        self._disk = disk
        self._tasks: set[asyncio.Task] = set()

    def _key(self, place_id: uuid.UUID) -> str:
        return f"mc:place:install:{place_id}"

    def _end_key(self, place_id: uuid.UUID) -> str:
        return f"mc:place:install-ended:{place_id}"

    async def _store(self, place_id: uuid.UUID, status: dict) -> None:
        await (await self._m._redis()).set(self._key(place_id), json.dumps(status), ex=STATUS_TTL_S)

    async def since(self, place_id: uuid.UUID) -> str | None:
        """When the install that runs now began, else None, for the view:
        MC's own note only, no lock and no write, so looking never stands in
        the way of an install. One a dead backend left is said until MC's
        round ends it (:meth:`running`): until then it does run. Never raises."""
        try:
            raw = await (await self._m._redis()).get(self._key(place_id))
            note = json.loads(raw) if raw else None
            if not note or note["state"] != RUNNING:
                return None
            age = (self._m._clock() - datetime.fromisoformat(note["startedAt"])).total_seconds()
            return note["startedAt"] if age <= INSTALL_LIMIT_S + NOTE_GRACE_S else None
        except Exception:  # noqa: BLE001 — not known: nothing is said
            return None

    async def just_started(self, place_id: uuid.UUID) -> None:
        """The place's container has just started, so no install runs in it: a
        note left by one that went down with the old process is over."""
        async with self._m._locks.install(place_id, wait=False) as free:
            if free:
                await self._end_note(place_id)

    async def _end_note(self, place_id: uuid.UUID) -> None:
        """Nobody holds the install lock: a note that still says "running" is
        over, and the open view hears it. Never raises."""
        try:
            raw = await (await self._m._redis()).get(self._key(place_id))
            note = json.loads(raw) if raw else None
            if note and note["state"] == RUNNING:
                await self._store(place_id, {**note, "state": ENDED, "reason": "backend_restarted"})
                await self._m._tell(await self._m._chats_of(place_id))
        except Exception:  # noqa: BLE001 — the time limit ends what the view says
            logger.warning("place_install place=%s: the note of a left install stays", place_id)

    async def status(self, place_id: uuid.UUID) -> dict | None:
        """The last install of this place. One that says it runs while
        nobody holds its lock was left by a backend that died."""
        raw = await (await self._m._redis()).get(self._key(place_id))
        status = json.loads(raw) if raw else None
        if status and status["state"] == RUNNING:
            async with self._m._locks.install(place_id, wait=False) as free:
                if free:
                    status = {**status, "state": ENDED, "reason": "backend_restarted"}
                    await self._store(place_id, status)
        return status

    # -- start ------------------------------------------------------------

    async def start(self, place_id: uuid.UUID, names: Sequence[Any]) -> dict:
        """Check, take the lock and begin; answers the running status. The
        install goes on in this process after the answer."""
        packages = check_packages(names)
        begun: asyncio.Future = asyncio.get_running_loop().create_future()
        task = asyncio.create_task(self._run(place_id, packages, begun), name=f"place-install-{place_id}")
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)
        outcome = await begun
        if isinstance(outcome, InstallRefused):
            raise outcome
        return outcome

    async def _run(self, place_id: uuid.UUID, packages: list[str], begun: asyncio.Future) -> None:
        def refuse(code: str) -> None:
            logger.info("place_install place=%s packages=%s result=refused reason=%s",
                        place_id, " ".join(packages), code)
            begun.set_result(InstallRefused(code))

        try:
            async with self._m._locks.install(place_id, wait=False) as got:
                if not got:
                    return refuse("install_running")
                await self._end_leftover(place_id)
                async with self._m._locks.place(place_id):
                    chats = await self._m._chats_of(place_id)  # whose view hears it begin and end
                    row = await self._m._row(place_id)
                    doc = await self._m._inspect(place_id) if row is not None and row.state == "on" else None
                    if ((doc or {}).get("State") or {}).get("Status") != "running":
                        return refuse("place_not_on")
                name = self._m.name(place_id)
                problem = await self._disk(self._m._docker, name, self._m._root)
                if problem:
                    return refuse(problem)
                status = {"state": RUNNING, "packages": packages, "startedAt": self._m._clock().isoformat()}
                try:
                    await (await self._m._redis()).delete(self._end_key(place_id))
                    await self._store(place_id, status)
                except Exception:  # noqa: BLE001 — a result nobody can ask for is no install
                    return refuse("status_unreachable")
                begun.set_result(status)
                await self._m._tell(chats)  # its view says it installs
                await self._install(place_id, name, packages, status, chats)
        except BaseException as exc:
            if not begun.done():
                begun.set_exception(exc if isinstance(exc, Exception) else InstallRefused("ended"))
            if not isinstance(exc, Exception):
                raise
            logger.exception("place_install place=%s failed", place_id)

    async def _install(self, place_id: uuid.UUID, name: str, packages: list[str], status: dict,
                       chats: set[uuid.UUID]) -> None:
        began = time.monotonic()
        # Not in the agent's folders: a package's setup script in Python would run
        # the agent's own modules (its home, the folder it stands in) as root.
        args = ["exec", "-u", "0", "-w", "/", "-e", "HOME=/root", "-e", "DEBIAN_FRONTEND=noninteractive", name,
                "timeout", "-k", str(KILL_AFTER_S), str(INSTALL_LIMIT_S), SCRIPT, "--", *packages]
        run = asyncio.create_task(self._exec(args))
        watch = asyncio.create_task(self._watch(place_id, name, run))
        try:
            code, tail = await run
        finally:
            watch.cancel()
            await asyncio.gather(watch, return_exceptions=True)
        ended = await (await self._m._redis()).get(self._end_key(place_id))
        if ended:
            state, reason = ENDED, ended
        elif code == 0:
            state, reason = DONE, None
        elif code in (124, 137):
            state, reason = TIME_LIMIT, None
        else:
            state, reason = FAILED, f"exit_{code}"
        seconds = round(time.monotonic() - began, 1)
        try:
            await self._store(place_id, {**status, "state": state, "reason": reason, "exitCode": code,
                                         "seconds": seconds, "output": tail[-TAIL_CHARS:]})
        finally:
            await self._m._tell(chats)
        logger.info("place_install place=%s packages=%s result=%s reason=%s seconds=%.1f",
                    place_id, " ".join(packages), state, reason, seconds)

    async def _watch(self, place_id: uuid.UUID, name: str, run: asyncio.Task) -> None:
        """The disk while it runs, and the limit in case ``timeout`` itself
        is gone."""
        deadline = time.monotonic() + INSTALL_LIMIT_S + KILL_AFTER_S + 30
        while not run.done():
            await asyncio.sleep(WATCH_S)
            problem = await self._disk(self._m._docker, name, self._m._root)
            if problem in (place_disk.HOST_LOW, place_disk.DOCKER_LOW, place_disk.LAYER_OVER):
                await self.end(place_id, problem)
            elif time.monotonic() > deadline:
                await self.end(place_id, "time_limit")

    # -- end --------------------------------------------------------------

    async def _processes(self, name: str) -> bool:
        ran = await self._m._docker(["exec", "-u", "0", name, "pgrep", "-f", SCRIPT])
        return ran.returncode == 0

    async def end(self, place_id: uuid.UUID, reason: str) -> None:
        """End what runs inside the place, whoever started it: ``timeout``
        passes the signal to apt's whole group; what is still there after a
        moment is killed."""
        name = self._m.name(place_id)
        try:
            await (await self._m._redis()).set(self._end_key(place_id), reason, ex=STATUS_TTL_S)
        except Exception:  # noqa: BLE001 — ending matters more than saying why
            pass
        await self._m._docker(["exec", "-u", "0", name, "pkill", "-TERM", "-f", SCRIPT])
        for _ in range(10):
            if not await self._processes(name):
                break
            await self._m._sleep(0.5)
        else:
            await self._m._docker(["exec", "-u", "0", name, "pkill", "-KILL", "-f", SCRIPT])
        logger.info("place_install_ended place=%s reason=%s", place_id, reason)

    async def _end_leftover(self, place_id: uuid.UUID) -> None:
        if await self._processes(self._m.name(place_id)):
            await self.end(place_id, "left_by_a_dead_backend")

    async def running(self, place_id: uuid.UUID) -> bool:
        """Does an install hold this place? When nobody holds its lock, what
        a dead backend left inside is ended first."""
        async with self._m._locks.install(place_id, wait=False) as free:
            if not free:
                return True
            try:
                doc = await self._m._inspect(place_id)
                if ((doc or {}).get("State") or {}).get("Status") == "running":
                    await self._end_leftover(place_id)
            except Exception:  # noqa: BLE001 — cannot look: count it as running
                return True
            await self._end_note(place_id)
            return False
