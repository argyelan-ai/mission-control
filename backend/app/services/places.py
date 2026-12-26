"""The place manager (ADR-121 §2, §5–§7, §11; step P5): starts, pauses, turns
off, renews and deletes the container of a chat's place.

- **One lock per place** and **one global lock** for counting and reserving
  (:class:`PgLocks`: session advisory locks, each on a connection of its own,
  held for the whole operation, given back by Postgres when the process
  dies; on SQLite :class:`MemoryLocks`). Under its place's lock every
  operation reads the row again. Nobody waits for a place's lock while
  holding the global one: there a busy place is skipped.
- **The guard's list** is always the whole list of the places that hold a
  slot (``starting``, ``on``, ``paused``), built and sent under the global
  lock, so the last list sent is never older than a row change before it.
  It goes out before every start and after every turn off and delete.
- **Every changing Docker call** goes through ``docker_gateway``; in an update
  drain an operation answers ``deferred`` and the row keeps its state.
- **Busy** comes from the chat daemon's own ``state`` (a turn, a queue, an
  open question); no answer counts as busy. **Watching** is a lease in Redis
  with an expiry, taken under the place lock (:meth:`PlaceManager.watch`);
  Redis not reachable counts as watched.

Nothing runs while ``places_per_chat`` is off, except that :meth:`reconcile`
turns off what is still on. P6 calls :meth:`PlaceManager.holding` around a
send and :meth:`PlaceManager.watch` while a live stream is open.
"""
from __future__ import annotations

import asyncio
import json
import logging
import os
import shutil
import stat
import subprocess
import time
import uuid
from contextlib import asynccontextmanager
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, AsyncIterator, Awaitable, Callable

from sqlmodel import select
from sqlmodel.ext.asyncio.session import AsyncSession

from app.config import settings
from app.models.chat_place import ChatPlace
from app.models.chat_record import Chat
from app.services import docker_gateway, place_disk, place_guard_client, place_tokens
from app.services.place_locks import Gone, MemoryLocks, PgLocks, locks_for  # noqa: F401  (re-exported)
from app.services.place_template import Template, check_place_inspect, place_env

logger = logging.getLogger("mc.places")

QUIET_PAUSE_S = 10 * 60
QUIET_OFF_S = 2 * 60 * 60
PLACE_LIMIT = 6  # on and paused together (ADR-121 §2, D3)
#: The longest a command waits for its place's lock (a start of another
#: included); then it hears ``deferred``/``lock_wait``, and a message stays
#: with MC. There is no queue among those who wait (``place_locks``).
REQUEST_WAIT_S = 30.0
#: How often a start refused for the disk says so in the log (per place).
DISK_LOG_S = 10 * 60
HOLDS = ("starting", "on", "paused")
#: What of a place's row its chat's view shows (``chat_core/read``).
SEEN = frozenset({"state", "github", "renewed_at"})
READY_TRIES = 2
READY_WAIT_S = 30.0
TURN_END_WAIT_S = 300.0
#: A daemon that does not answer (ADR-121 §2, P6): silent once MC asked it
#: in a row while its container ran, over ``SILENT_S`` at least and never with
#: more than ``SILENT_GAP_S`` between two asks: three asks at least, and a Mac
#: that slept for an hour is no hour of silence.
SILENT_S = 600
SILENT_GAP_S = 300
LIVE = ("running", "paused", "restarting")  # Docker's words for a container that is there
STOP_WAIT_S = 10
WATCH_S = 60
PLACE_UID = 999  # the image's agent user (docker/omp-bridge/Dockerfile, measured)
_RUNTIME_ENV_KEYS = ("OMP_CONTEXT_WINDOW", "OMP_MAX_TOKENS", "OMP_THINKING_BUDGET", "OMP_MODEL_INPUT")
#: A place's container is ``PREFIX + <place id>``; the chat path builds it
#: from this and the chat's ``place_id`` only (``chat_place``).
PREFIX = "mc-place-"


def _model_of(chat: Any, runtime: Any) -> str:
    """The chat's own model, else its runtime's (``chat.model`` NULL follows
    the runtime). The guard puts it into every request of the place."""
    return (getattr(chat, "model", None) or "").strip() or runtime.model_identifier.strip()


async def settings_of(s: AsyncSession, place_id: uuid.UUID) -> dict[str, Any] | None:
    """What a place runs with, asked by its entrypoint at every start
    (``place_settings.py``): the chat's model, and its runtime's window,
    output and thinking cap and whether it sees pictures, as its start would put them into its
    environment (:meth:`PlaceManager._environment`). ``None``: it cannot be
    described (no chat, no runtime)."""
    from app.models.chat_record import Chat
    from app.models.runtime import Runtime

    chat = (await s.exec(select(Chat).where(Chat.place_id == place_id))).first()
    runtime = await s.get(Runtime, chat.runtime_id) if chat and chat.runtime_id else None
    if runtime is None or not (runtime.model_identifier or "").strip():
        return None
    found = await _runtime_values(s, runtime)

    def number(key: str) -> int | None:
        value = found.get(key, "")
        return int(value) if value.isascii() and value.isdigit() else None

    return {"model": _model_of(chat, runtime), "contextWindow": number("OMP_CONTEXT_WINDOW"),
            "maxTokens": number("OMP_MAX_TOKENS"), "thinkingBudget": number("OMP_THINKING_BUDGET"),
            "modelInput": found.get("OMP_MODEL_INPUT", "text")}


async def _runtime_values(s: AsyncSession, runtime: Any) -> dict[str, str]:
    """The window, output and thinking cap, and what the model takes
    (text, pictures), as MC gives them to omp for ``runtime``
    (``build_runtime_env``, as for an omp agent: a place runs omp, whatever
    harness the runtime's protocol would suggest). Only the set ones."""
    from types import SimpleNamespace

    from app.routers.internal import build_runtime_env

    found = await build_runtime_env(runtime, s, SimpleNamespace(harness="omp"))
    return {k: str(found[k]) for k in _RUNTIME_ENV_KEYS if found.get(k) not in (None, "")}


def place_cannot_reach(runtime: Any) -> str | None:
    """Why a place could not use ``runtime`` (the checks of
    :meth:`PlaceManager._entry`); ``None``: it can."""
    from app.services.sealed_places import SealedPlaceError, model_origin

    if runtime is None or not (runtime.model_identifier or "").strip():
        return "no_runtime"
    try:
        model_origin(runtime.endpoint)
    except SealedPlaceError:
        return "runtime_not_reachable_for_places"
    return None


def place_root() -> Path:
    """The host folder of every place: ``<root>/<id>/{work,omp,files}`` (ADR-121 §7)."""
    from app.services.fs_roots import mc_home

    return mc_home() / "places"


async def no_place_for(s: AsyncSession, agent: Any) -> str | None:
    """Why a new chat of the chat core begun on ``agent`` gets no place of
    its own; ``None``: it gets one. A sealed agent's chats stay sealed: a
    place has a way out to the internet (ADR-110). The guard must be able to
    reach the runtime's model (the checks of :meth:`PlaceManager._entry`),
    else the place could never answer. The caller asks only while places
    are on. Asked once, when the chat is made: an agent sealed later does not
    change a chat that has its place already."""
    from app.models.runtime import Runtime
    from app.services.chat_record import harness_name
    from app.services.harness_compat import runs_in_a_place

    if getattr(agent, "sealed", False) is True:
        return "agent_is_sealed"
    harness, runtime_id = harness_name(agent), getattr(agent, "runtime_id", None)
    if not runs_in_a_place(harness):
        return "harness_has_no_place"
    return place_cannot_reach(await s.get(Runtime, runtime_id) if runtime_id is not None else None)


#: ``PlaceManager.delete(keep=…)``: does somebody still need the place?
Keep = Callable[[AsyncSession, uuid.UUID], Awaitable[bool]]


@dataclass(frozen=True)
class Outcome:
    #: ready · waiting · failed · refused · deferred · disabled · gone · done
    status: str
    reason: str | None = None
    working: int | None = None


@dataclass
class Ran:
    returncode: int
    stdout: str = ""
    stderr: str = ""


class _Fail(Exception):
    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


def now_utc() -> datetime:
    return datetime.now(timezone.utc)


async def _wake(s: AsyncSession, place_id: uuid.UUID) -> None:
    """The open streams of the place's chat look again once ``s`` commits."""
    from app.services.chat_core.signal import mark_changed

    for chat_id in (await s.exec(select(Chat.id).where(Chat.place_id == place_id))).all():
        mark_changed(s, chat_id)


def _aware(value: datetime | None) -> datetime | None:
    return value.replace(tzinfo=timezone.utc) if value is not None and value.tzinfo is None else value


def is_busy(state: dict | None) -> bool:
    """A turn, a queue, an open question or a session still opening. No
    answer = busy, never quiet."""
    if not isinstance(state, dict):
        return True
    return bool(state.get("busy") or state.get("current") is not None or state.get("queue")
                or state.get("elicitations") or state.get("opening"))


# ── what the manager talks to ────────────────────────────────────────────────


async def gateway_docker(args: list[str]) -> Ran:
    """``docker <args>`` through the gateway; :class:`DockerDeferred` passes."""
    try:
        proc = await asyncio.to_thread(docker_gateway.run, args, capture_output=True, text=True, timeout=60)
    except (OSError, subprocess.TimeoutExpired) as exc:
        return Ran(125, "", type(exc).__name__)
    return Ran(proc.returncode, proc.stdout or "", proc.stderr or "")


async def daemon_state(container: str) -> dict | None:
    from app.services.acp_chat_transport import AcpChatUnreachableError, DockerCtlTransport

    try:
        answer = await DockerCtlTransport("place", container=container).state()
    except AcpChatUnreachableError:
        return None
    return answer if isinstance(answer, dict) and answer.get("ok") is True else None


def _no_such(ran: Ran) -> bool:
    return ran.returncode != 0 and ("No such object" in ran.stderr or "No such container" in ran.stderr)


def _remove_tree(path: Path) -> None:
    """Remove ``path`` without following a link: a link is removed as a link."""
    try:
        st = os.lstat(path)
    except FileNotFoundError:
        return
    if not stat.S_ISDIR(st.st_mode):
        os.unlink(path)
        return
    if not shutil.rmtree.avoids_symlink_attacks:  # pragma: no cover - every supported platform has it
        raise OSError("rmtree would follow links here")
    shutil.rmtree(path)


def _real_dir(path: Path) -> None:
    try:
        os.mkdir(path, 0o755)
        try:
            os.chown(path, PLACE_UID, PLACE_UID)
        except PermissionError:
            pass  # Docker Desktop maps the owner; a Linux host needs MC as root here
    except FileExistsError:
        st = os.lstat(path)
        if stat.S_ISLNK(st.st_mode) or not stat.S_ISDIR(st.st_mode):
            raise _Fail("folder_not_real") from None


# ── the manager ──────────────────────────────────────────────────────────────


def _waits(wait: bool, gone: Gone | None) -> dict:
    return {"within": REQUEST_WAIT_S, "gone": gone} if wait else {}


class PlaceManager:
    def __init__(self, *, sessions: Callable[[], AsyncSession], locks, root: Path, keys_root: Path,
                 image: str, docker: Callable[[list[str]], Awaitable[Ran]] = gateway_docker,
                 disk: Callable[[Path], str | None] = place_disk.start_problem,
                 daemon: Callable[[str], Awaitable[dict | None]] = daemon_state,
                 guard_send=place_guard_client.send_places, guard_served=place_guard_client.guard_places,
                 redis: Callable[[], Awaitable[Any]] | None = None, clock: Callable[[], datetime] = now_utc,
                 monotonic: Callable[[], float] = time.monotonic, sleep=asyncio.sleep,
                 enabled: Callable[[], bool] = lambda: settings.places_per_chat,
                 prefix: str = PREFIX, label: str = "mc.place", extra_labels: tuple[str, ...] = (),
                 sockets_volume: str = "mc-place-sockets", installer: dict[str, Any] | None = None) -> None:
        if redis is None:
            from app.redis_client import get_redis as redis
        self._sessions, self._locks, self._root, self._keys = sessions, locks, root, keys_root
        self._image, self._docker, self._daemon = image, docker, daemon
        self._disk, self._disk_said = disk, {}
        self._send, self._served, self._redis = guard_send, guard_served, redis
        self._clock, self._mono, self._sleep, self._enabled = clock, monotonic, sleep, enabled
        self._prefix, self._label, self._extra, self._volume = prefix, label, extra_labels, sockets_volume
        from app.services.place_install import Installer

        #: ``mc install`` (``place_install``); ``installer`` = its test seams
        self.installs = Installer(self, **(installer or {}))

    def name(self, place_id: uuid.UUID) -> str:
        return f"{self._prefix}{place_id}"

    def folder(self, place_id: uuid.UUID) -> Path:
        return self._root / str(place_id)

    def key_file(self, place_id: uuid.UUID) -> Path:
        return self._keys / str(place_id) / "github"

    # -- rows -------------------------------------------------------------

    async def _row(self, place_id: uuid.UUID) -> ChatPlace | None:
        async with self._sessions() as s:
            return await s.get(ChatPlace, place_id)

    async def _set(self, place_id: uuid.UUID, **values: Any) -> None:
        """Write the row. A change of what the chat's view shows
        (:data:`SEEN`) wakes its open streams with the commit, whoever made
        it; ``last_used_at`` alone wakes nobody."""
        async with self._sessions() as s:
            row = await s.get(ChatPlace, place_id)
            if row is not None:
                if any(getattr(row, key) != value for key, value in values.items() if key in SEEN):
                    await _wake(s, place_id)  # before the change: nothing is flushed early
                for key, value in values.items():
                    setattr(row, key, value)
                s.add(row)
                await s.commit()

    async def _chats_of(self, place_id: uuid.UUID) -> set[uuid.UUID]:
        async with self._sessions() as s:
            return set((await s.exec(select(Chat.id).where(Chat.place_id == place_id))).all())

    async def _tell(self, chat_ids: set[uuid.UUID]) -> None:
        """Wake these chats' open streams now, outside any write (an install
        began or ended: nothing of the row changed). Never raises: they look
        by themselves at every ping."""
        from app.services.chat_core.signal import wake_now

        await wake_now(chat_ids)

    async def _rows(self, *states: str) -> list[ChatPlace]:
        async with self._sessions() as s:
            query = select(ChatPlace)
            if states:
                query = query.where(ChatPlace.state.in_(states))
            return list((await s.exec(query.order_by(ChatPlace.last_used_at))).all())

    def _quiet_for(self, row: ChatPlace) -> float:
        used = _aware(row.last_used_at) or _aware(row.created_at) or self._clock()
        return (self._clock() - used).total_seconds()

    # -- the guard --------------------------------------------------------

    async def _entry(self, s: AsyncSession, row: ChatPlace) -> place_guard_client.PlaceEntry:
        from app.models.chat_record import Chat
        from app.models.runtime import Runtime
        from app.services.harness_compat import resolve_provider_credentials
        from app.services.sealed_places import SealedPlaceError, model_origin

        chat = (await s.exec(select(Chat).where(Chat.place_id == row.id))).first()
        runtime = await s.get(Runtime, chat.runtime_id) if chat and chat.runtime_id else None
        if runtime is None or not (runtime.model_identifier or "").strip():
            raise _Fail("no_runtime")
        try:
            origin = model_origin(runtime.endpoint)
        except SealedPlaceError:
            raise _Fail("runtime_not_reachable_for_places") from None
        token = await place_tokens.token_of(s, row.id)
        if not token:
            raise _Fail("no_token")
        key = (await resolve_provider_credentials(s, None, runtime)).get("OPENAI_API_KEY")
        return place_guard_client.PlaceEntry(id=str(row.id), mc_token=token, model_origin=origin,
                                             model_id=_model_of(chat, runtime), model_key=key)

    async def _send_list(self) -> None:
        """The whole list, under the global lock. Raises ``_Fail``. A place
        that cannot be described any more (its chat's runtime is gone) falls
        out of the list; the guard then removes its socket folder, so the
        container is stopped here instead of running on without a way out."""
        async with self._locks.all():
            async with self._sessions() as s:
                entries = []
                for row in (await s.exec(select(ChatPlace).where(ChatPlace.state.in_(HOLDS)))).all():
                    try:
                        entries.append(await self._entry(s, row))
                    except _Fail as exc:  # a start that has no token yet sends its own list
                        if row.state != "starting":
                            await self._cut_off(row.id, exc.reason)
            try:
                await self._send(entries)
            except place_guard_client.PlaceGuardError as exc:
                logger.warning("place_list_not_sent reason=%s", exc.code)
                raise _Fail(exc.code) from None

    async def _cut_off(self, place_id: uuid.UUID, reason: str) -> None:
        async with self._locks.place(place_id, wait=False) as got:
            if got and await self._stop(place_id):
                await self._set(place_id, state="failed")
                logger.warning("place_entry_missing place=%s reason=%s now=failed", place_id, reason)

    # -- watching ---------------------------------------------------------

    def _watch_key(self, place_id: uuid.UUID) -> str:
        return f"mc:place:watched:{place_id}"

    async def watched(self, place_id: uuid.UUID) -> bool:
        try:
            return bool(await (await self._redis()).exists(self._watch_key(place_id)))
        except Exception:  # noqa: BLE001 — no answer = watched
            return True

    async def watch(self, place_id: uuid.UUID, seconds: int = WATCH_S, *, wait: bool = True) -> bool:
        """An open live stream of the place's chat: renew while it is open.
        Under its lock, so it never slips in between the check and the stop of
        a pause or a turn off. Never starts or unpauses it: looking wakes
        nothing. ``wait=False``: ``False`` at once while another holds the
        lock (the stream renews it again a moment later)."""
        async with self._locks.place(place_id, wait=wait) as got:
            if not got:
                return False
            try:
                await (await self._redis()).set(self._watch_key(place_id), "1", ex=seconds)
            except Exception:  # noqa: BLE001
                return False
            await self._set(place_id, last_used_at=self._clock())
            return True

    # -- a daemon that does not answer --------------------------------------

    def _silent_key(self, place_id: uuid.UUID) -> str:
        return f"mc:place:silent:{place_id}"

    async def _ask(self, place_id: uuid.UUID) -> dict | None:
        """Its daemon's state; any answer clears its silence."""
        state = await self._daemon(self.name(place_id))
        if state is not None:
            await self._heard(place_id)
        return state

    async def _heard(self, place_id: uuid.UUID) -> None:
        try:
            await (await self._redis()).delete(self._silent_key(place_id))
        except Exception:  # noqa: BLE001 — an old count only makes a silence later
            pass

    async def _still_silent(self, place_id: uuid.UUID) -> bool:
        """One more ask without an answer, while its container runs. True
        once it has been silent long enough (``SILENT_S``); the start of a
        start (``_ready``) asks too, and its answer clears it. Docker that
        does not answer, or Redis, counts nothing."""
        try:
            doc = await self._inspect(place_id)
        except _Fail:
            return False
        state = (doc or {}).get("State") or {}
        if state.get("Status") != "running" or state.get("Paused"):
            return False
        now = self._clock().timestamp()
        try:
            redis = await self._redis()
            seen = await redis.hgetall(self._silent_key(place_id))
            first, last = float(seen.get("first", 0)), float(seen.get("last", 0))
            if not seen or now - last > SILENT_GAP_S or now < last:
                first = now  # a new row of asks
            await redis.hset(self._silent_key(place_id), mapping={"first": first, "last": now})
            await redis.expire(self._silent_key(place_id), SILENT_S * 6)
        except Exception:  # noqa: BLE001
            return False
        return now - first >= SILENT_S

    def _silenced_key(self, place_id: uuid.UUID) -> str:
        return f"mc:place:silenced:{place_id}"

    def _started_key(self, place_id: uuid.UUID) -> str:
        """Set by a real start (:meth:`_start_locked`), cleared by a silence
        that turned the place off: whether it was started since then."""
        return f"mc:place:started:{place_id}"

    async def _silenced(self, place_id: uuid.UUID) -> None:
        """Off: its daemon has not answered for ``SILENT_S``. What waits with
        MC stays the first time, and MC's round starts the place again and
        hands it over (the ids make a second hand over safe). What waited at
        the last silence and still waits now, never taken by the daemon in
        between, is lost (``place_silent``): no endless start again.

        Nothing is decided before the place is off: a turn off that is
        refused (an install, Docker, the lock) leaves it on, and it may
        answer again; the next tick tries again. Once it is off, under the
        place's lock, what still waits then is weighed. What a silence
        remembered is lost only once the place was really started again
        since, and a message is remembered by its row and its attempt: one
        sent again is a new try."""
        from app.services import chat_messages

        outcome = await self.turn_off(place_id, wait=False, silent=True)
        if outcome.status != "done":
            logger.warning("place_silent place=%s off=%s", place_id, outcome.status)
            return
        async with self.settling(place_id) as got:
            if not got:
                # A start of the round right after: it hands over what waits,
                # and the next silence weighs it.
                logger.warning("place_silent place=%s off=done weighed=later", place_id)
                return
            waiting = await chat_messages.waiting_with_mc(place_id)
            try:
                redis = await self._redis()
                before = set(await redis.smembers(self._silenced_key(place_id)))
                started = bool(await redis.exists(self._started_key(place_id)))
            except Exception:  # noqa: BLE001 — not known: it heals once more
                redis, before, started = None, set(), False
            lost = {tried: message_id for tried, message_id in waiting.items() if started and tried in before}
            await chat_messages.lose_to_silence(place_id, list(lost.values()))
            if redis is not None:
                try:
                    await redis.delete(self._silenced_key(place_id), self._started_key(place_id))
                    if rest := set(waiting) - set(lost):
                        await redis.sadd(self._silenced_key(place_id), *rest)
                        await redis.expire(self._silenced_key(place_id), 86400)
                except Exception:  # noqa: BLE001
                    pass
        logger.warning("place_silent place=%s off=done kept=%d lost=%d", place_id, len(waiting) - len(lost), len(lost))

    async def _was_started(self, place_id: uuid.UUID) -> None:
        try:
            await (await self._redis()).set(self._started_key(place_id), "1", ex=86400)
        except Exception:  # noqa: BLE001 — not known: the next silence heals once more
            pass

    # -- docker -----------------------------------------------------------

    async def _inspect(self, place_id: uuid.UUID) -> dict | None:
        import json

        ran = await self._docker(["container", "inspect", self.name(place_id)])
        if _no_such(ran):
            return None
        try:
            items = json.loads(ran.stdout) if ran.returncode == 0 else None
        except ValueError:
            items = None
        if not isinstance(items, list) or len(items) != 1 or not isinstance(items[0], dict):
            raise _Fail("inspect_failed")
        return items[0]

    async def _image_id(self) -> str:
        ran = await self._docker(["image", "inspect", "-f", "{{.Id}}", self._image])
        if ran.returncode != 0 or not ran.stdout.strip():
            raise _Fail("image_missing")
        return ran.stdout.strip()

    async def _stop(self, place_id: uuid.UUID) -> bool:
        ran = await self._docker(["stop", "-t", str(STOP_WAIT_S), self.name(place_id)])
        return ran.returncode == 0 or _no_such(ran)

    async def _remove(self, place_id: uuid.UUID) -> None:
        ran = await self._docker(["rm", "-f", self.name(place_id)])
        if ran.returncode != 0 and not _no_such(ran):
            raise _Fail("remove_failed")

    def _template(self, place_id: uuid.UUID, github: bool, env: dict[str, str]) -> Template:
        key = self.key_file(place_id)
        return Template(place_id=place_id, name=self.name(place_id), image=self._image,
                        folder=str(self.folder(place_id)), key_file=str(key) if github and key.exists() else None,
                        env=env, label=self._label, extra_labels=self._extra, sockets_volume=self._volume)

    async def _check(self, place_id: uuid.UUID, t: Template, image_id: str | None) -> list[str]:
        """The outside check; a place that fails it is stopped."""
        doc = await self._inspect(place_id)
        violations = ["container_gone"] if doc is None else check_place_inspect(doc, t, image_id)
        if violations:
            await self._stop(place_id)
            logger.error("place_outside_check_failed place=%s violations=%s", place_id, ",".join(violations))
        return violations

    async def _ready(self, place_id: uuid.UUID) -> bool:
        deadline = self._mono() + READY_WAIT_S
        while True:
            if await self._ask(place_id) is not None:
                return True
            if self._mono() >= deadline:
                return False
            await self._sleep(0.5)

    # -- folders and key ---------------------------------------------------

    async def _prepare(self, s: AsyncSession, row: ChatPlace) -> None:
        self._root.mkdir(parents=True, exist_ok=True)
        _real_dir(self.folder(row.id))
        for sub in ("work", "omp", "files"):
            _real_dir(self.folder(row.id) / sub)
        key = self.key_file(row.id)
        if not row.github:
            _remove_tree(key.parent)
            return
        from app.services.secrets_helper import get_secret_plaintext_by_key

        value = await get_secret_plaintext_by_key(s, "github_token")
        _remove_tree(key.parent)  # what was there, link or not, goes
        if not value:
            logger.warning("place_github_key_missing place=%s", row.id)
            return
        self._keys.mkdir(parents=True, exist_ok=True)
        os.mkdir(key.parent, 0o700)
        fd = os.open(key, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
        with os.fdopen(fd, "w") as fh:
            fh.write(value)
        for path in (key.parent, key):
            try:
                os.chown(path, PLACE_UID, PLACE_UID)
            except PermissionError:
                pass

    async def _environment(self, s: AsyncSession, row: ChatPlace, model_id: str) -> dict[str, str]:
        from app.models.chat_record import Chat
        from app.models.runtime import Runtime
        from app.services.sealed_places import journal_environment

        chat = (await s.exec(select(Chat).where(Chat.place_id == row.id))).first()
        runtime = await s.get(Runtime, chat.runtime_id)
        return place_env(model_id, {**await _runtime_values(s, runtime), **journal_environment()})

    # -- operations -------------------------------------------------------

    async def ensure_on(self, place_id: uuid.UUID) -> Outcome:
        """From none, off, failed or paused to ready."""
        async with self.holding(place_id) as outcome:
            return outcome

    @asynccontextmanager
    async def holding(self, place_id: uuid.UUID, *, wait: bool = True, gone: Gone | None = None) -> AsyncIterator[Outcome]:
        """The place ready and its lock held while the caller sends (P6).
        ``wait=False``: ``refused``/``locked`` at once when another holds it.
        Else it waits :data:`REQUEST_WAIT_S` at most, and only while somebody
        waits for the answer (``gone``): then ``deferred``/``lock_wait``."""
        if not self._enabled():
            yield Outcome("disabled")
            return
        async with self._locks.place(place_id, wait=wait, **_waits(wait, gone)) as got:
            if not got:
                yield Outcome("deferred", "lock_wait") if wait else Outcome("refused", "locked")
                return
            yield await self._ensure_on_locked(place_id)

    @asynccontextmanager
    async def looking(self, place_id: uuid.UUID, *, wait: bool = True, gone: Gone | None = None) -> AsyncIterator[Outcome]:
        """Its lock, and ``ready`` only when it is on; never starts or
        unpauses it (``asleep``). Under the lock nobody pauses or stops it,
        so the row says what is true. For what only asks or stops (P6).
        Waits as :meth:`holding` does."""
        if not self._enabled():
            yield Outcome("disabled")
            return
        async with self._locks.place(place_id, wait=wait, **_waits(wait, gone)) as got:
            if not got:
                yield Outcome("deferred", "lock_wait") if wait else Outcome("refused", "locked")
                return
            row = await self._row(place_id)
            yield Outcome("gone") if row is None else Outcome("ready") if row.state == "on" else Outcome("asleep")

    async def disk_problem(self) -> str | None:
        """The disk check for a start (``place_disk.start_problem``), through
        a thread because it blocks; None: there is room."""
        try:
            return await asyncio.to_thread(self._disk, self._root)
        except OSError:
            return place_disk.UNKNOWN

    def _disk_free(self, reason: str) -> int | None:
        """The free bytes that refused a start, for its one log line."""
        if reason == place_disk.UNKNOWN:
            return None
        path = Path("/") if reason == place_disk.DOCKER_LOW else self._root
        try:
            return place_disk.host_free(path)
        except OSError:
            return None

    async def _say_disk(self, place_id: uuid.UUID, reason: str) -> None:
        """One log line per place and ``DISK_LOG_S`` when its start is
        refused for the disk. Redis keeps the time across processes; without
        Redis this process keeps its own."""
        now = self._clock().timestamp()
        key = f"mc:place:disk-said:{place_id}"
        last = self._disk_said.get(place_id)
        try:
            redis = await self._redis()
            raw = await redis.get(key)
            if raw is not None:
                last = max(last or float("-inf"), float(raw.decode() if isinstance(raw, bytes) else raw))
            if last is not None and now - last < DISK_LOG_S:
                self._disk_said[place_id] = last
                return
            await redis.set(key, str(now), ex=DISK_LOG_S)
        except Exception:  # noqa: BLE001 — no Redis: this process keeps its own count
            if last is not None and now - last < DISK_LOG_S:
                return
        self._disk_said[place_id] = now
        free = await asyncio.to_thread(self._disk_free, reason)
        logger.warning("place_disk_low place=%s reason=%s free=%s", place_id, reason, free)

    async def _start_disk_problem(self, place_id: uuid.UUID) -> str | None:
        problem = await self.disk_problem()
        if problem is not None:
            await self._say_disk(place_id, problem)
        return problem

    async def _ensure_on_locked(self, place_id: uuid.UUID) -> Outcome:
        row = await self._row(place_id)
        if row is None:
            return Outcome("gone")
        previous = row.state
        try:
            if row.state in ("on", "paused"):
                try:
                    doc = await self._inspect(place_id)
                except _Fail as exc:
                    # Docker did not answer: a turn may be running in there.
                    # Not knowing is no reason to stop it; try again later.
                    logger.warning("place_look_failed place=%s reason=%s", place_id, exc.reason)
                    return Outcome("deferred", exc.reason)
                status = ((doc or {}).get("State") or {}).get("Status")
                unpaused = False
                if status == "paused":
                    ran = await self._docker(["unpause", self.name(place_id)])
                    unpaused = ran.returncode == 0
                    status = "running" if unpaused else status
                if status == "running":
                    await self._set(place_id, state="on", last_used_at=self._clock())
                    if unpaused:
                        await self._heard(place_id)  # frozen was no silence
                    return Outcome("ready")
            if row.state != "starting":  # also one that ended by itself: a start like any other
                problem = await self._start_disk_problem(place_id)
                if problem is not None:
                    return (Outcome("deferred", "disk_unknown") if problem == place_disk.UNKNOWN
                            else Outcome("waiting", problem))
            if row.state not in ("on", "paused", "starting"):  # those hold their slot
                waiting = await self._reserve(place_id)
                if waiting is not None:
                    return waiting
            return await self._start_locked(place_id, previous)
        except docker_gateway.DockerDeferred:
            await self._set(place_id, state=previous)
            return Outcome("deferred")
        except _Fail as exc:
            return await self._failed(place_id, exc.reason)

    async def _reserve(self, place_id: uuid.UUID) -> Outcome | None:
        """Count and reserve in one step; None = reserved (state starting)."""
        async with self._locks.all():
            holding = await self._rows(*HOLDS)
            excess = len(holding) + 1 - PLACE_LIMIT
            if excess > 0:
                freed = await self._evict(holding, place_id, excess)
                if freed < excess:
                    return Outcome("waiting", working=len(holding) - freed)
            await self._set(place_id, state="starting")
        return None

    async def _evict(self, holding: list[ChatPlace], keep: uuid.UUID, wanted: int) -> int:
        """The longest-paused places nobody watches go off, as many as
        ``wanted``; a busy lock is skipped, never waited for (the global lock
        is held)."""
        freed = 0
        for row in sorted((r for r in holding if r.state == "paused" and r.id != keep),
                          key=lambda r: _aware(r.last_used_at) or _aware(r.created_at)):
            if freed >= wanted:
                break
            async with self._locks.place(row.id, wait=False) as got:
                if not got:
                    continue
                fresh = await self._row(row.id)
                if fresh is None or fresh.state != "paused" or await self.watched(row.id):
                    continue
                if await self._stop(row.id):
                    await self._set(row.id, state="off")
                    logger.info("place_off place=%s why=full_house", row.id)
                    freed += 1
        return freed

    async def _start_locked(self, place_id: uuid.UUID, previous: str, then: str = "on") -> Outcome:
        began = self._mono()
        async with self._sessions() as s:
            row = await s.get(ChatPlace, place_id)
            if row.state != "starting":
                await _wake(s, place_id)
                row.state = "starting"
                s.add(row)
                await s.commit()
            # Its programs live in the container: one made for a place that
            # had one before (a renewal, or one that is gone) starts without.
            had_one = row.image is not None
            if not await place_tokens.token_of(s, place_id):
                await place_tokens.issue(s, row)
            model_id = (await self._entry(s, row)).model_id
            await self._prepare(s, row)
            env = await self._environment(s, row, model_id)
            github = row.github
        await self._send_list()
        image_id = await self._image_id()
        t = self._template(place_id, github, env)
        doc = await self._inspect(place_id)
        if doc is not None and check_place_inspect(doc, t, image_id):
            await self._remove(place_id)  # new image, another switch, or touched: renew
            doc = None
        renewed = doc is None and had_one
        if renewed:  # said now: if this start fails, the next one finds a container and cannot know
            await self._set(place_id, renewed_at=self._clock())
        for attempt in range(1, READY_TRIES + 1):
            ran = await self._docker(t.run_args() if doc is None else ["start", self.name(place_id)])
            if ran.returncode != 0:
                logger.warning("place_start_try_failed place=%s try=%d reason=docker", place_id, attempt)
                doc = await self._inspect(place_id)
                continue
            if await self._check(place_id, t, image_id):
                raise _Fail("outside_check")
            if await self._ready(place_id):
                break
            logger.warning("place_start_try_failed place=%s try=%d reason=not_ready", place_id, attempt)
            await self._stop(place_id)
            doc = await self._inspect(place_id)
        else:
            raise _Fail("not_ready")
        await self.installs.just_started(place_id)  # before the view hears "on"
        await self._set(place_id, state=then, image=image_id, last_used_at=self._clock())
        await self._was_started(place_id)
        logger.info("place_started place=%s seconds=%.1f renewed=%s from=%s",
                    place_id, self._mono() - began, renewed, previous)
        return Outcome("ready", "renewed" if renewed else None)

    async def _failed(self, place_id: uuid.UUID, reason: str) -> Outcome:
        logger.warning("place_start_failed place=%s reason=%s", place_id, reason)
        await self._stop(place_id)
        await self._set(place_id, state="failed")
        try:
            await self._send_list()
        except _Fail:
            pass
        return Outcome("failed", reason)

    async def pause(self, place_id: uuid.UUID, *, wait: bool = True) -> Outcome:
        """Quiet long enough, nobody watching, nothing running: freeze it."""
        async with self._locks.place(place_id, wait=wait) as got:
            if not got:
                return Outcome("refused", "locked")
            row = await self._row(place_id)
            if row is None or row.state != "on":
                return Outcome("refused", "not_on")
            if self._quiet_for(row) < QUIET_PAUSE_S:
                return Outcome("refused", "used")
            if await self.watched(place_id):
                return Outcome("refused", "watched")
            if is_busy(await self._ask(place_id)):
                return Outcome("refused", "busy")
            if await self.installs.running(place_id):
                return Outcome("refused", "installing")
            try:
                ran = await self._docker(["pause", self.name(place_id)])
            except docker_gateway.DockerDeferred:
                return Outcome("deferred")
            if ran.returncode != 0:
                return Outcome("refused", "docker")
            await self._set(place_id, state="paused")
            return Outcome("done")

    async def busy(self, place_id: uuid.UUID) -> bool | None:
        """Does a turn run in it? ``False``: off, failed or paused (a place is
        paused only when quiet), or its daemon says nothing runs; ``None``:
        it comes up, or its daemon does not answer."""
        row = await self._row(place_id)
        if row is None or row.state in ("off", "failed", "paused"):
            return False
        if row.state != "on":
            return None
        state = await self._ask(place_id)
        return None if state is None else is_busy(state)

    async def follow_switch(self, place_id: uuid.UUID) -> Outcome:
        """The chat's model or runtime changed (ADR-121, P6 step 4): the
        guard's list at once (each request gets the new model), then off
        once nothing runs, so that its next start asks for the new window
        and name (``place_settings.py``). ``refused``: try again later (a
        turn, an install, the lock, Docker)."""
        try:
            await self._send_list()
        except _Fail as exc:
            logger.warning("place_switch_list_not_sent place=%s reason=%s", place_id, exc.reason)
        return await self.turn_off(place_id, wait=False, switched=True)

    async def turn_off(self, place_id: uuid.UUID, *, operator: bool = False, wait: bool = True,
                       quiet: float | None = None, switched: bool = False, silent: bool = False,
                       unless: Callable[[], Awaitable[bool]] | None = None) -> Outcome:
        """Stop the container; programs, folders and chat stay. ``operator``:
        the operator's "Turn off now" skips the watching check, never a running
        turn — but a daemon that does not answer cannot keep its place on.
        ``switched``: its chat's model changed; an open chat window does not
        keep the old one on, a running turn or install does. ``silent``: its
        daemon has not answered for ``SILENT_S``; neither a watcher nor that
        silence keeps it on, an answer now or an install does. ``unless``:
        asked under the lock; yes keeps it as it is (``kept``)."""
        async with self._locks.place(place_id, wait=wait) as got:
            if not got:
                return Outcome("refused", "locked")
            row = await self._row(place_id)
            if row is None:
                return Outcome("gone")
            if row.state == "off":
                return Outcome("done")
            if unless is not None and await unless():
                return Outcome("refused", "kept")
            if quiet is not None and self._quiet_for(row) < quiet:
                return Outcome("refused", "used")
            if row.state == "on":
                state = await self._ask(place_id)
                if is_busy(state) and not ((operator or silent) and state is None):
                    return Outcome("refused", "busy")  # an install of that turn is not touched
                if silent and state is not None:
                    return Outcome("refused", "answers")
            if not (operator or switched or silent) and await self.watched(place_id):
                return Outcome("refused", "watched")
            if await self.installs.running(place_id):
                if not operator:
                    return Outcome("refused", "installing")
                await self.installs.end(place_id, "turned_off")
            if not await self._stop(place_id):
                return Outcome("refused", "docker")
            await self._set(place_id, state="off")
        why = "operator" if operator else "switched" if switched else "silent" if silent else "quiet"
        logger.info("place_off place=%s why=%s", place_id, why)
        try:
            await self._send_list()
        except _Fail:
            pass
        return Outcome("done")

    async def renew(self, place_id: uuid.UUID) -> Outcome:
        """Remove the container (never the folders) and make it again if it
        held a slot. Programs installed in it go."""
        if not self._enabled():
            return Outcome("disabled")
        async with self._locks.place(place_id):
            return await self._renew_locked(place_id)

    async def _renew_locked(self, place_id: uuid.UUID, github: bool | None = None) -> Outcome:
        """``github``: the new switch, written only once the old container is
        gone. Before that the row, the key and the container still agree, so
        a renewal put off by a drain changes nothing."""
        row = await self._row(place_id)
        if row is None:
            return Outcome("gone")
        if row.state == "on" and is_busy(await self._ask(place_id)):
            return Outcome("refused", "busy")
        if await self.installs.running(place_id):
            return Outcome("refused", "installing")
        if row.state in ("on", "paused", "starting"):
            if problem := await self._start_disk_problem(place_id):
                return Outcome("refused", problem)
        try:
            await self._remove(place_id)
            if github is not None:
                await self._switch_github(place_id, github)
            if row.state in ("on", "paused", "starting"):
                return await self._start_locked(place_id, row.state)
        except docker_gateway.DockerDeferred:
            await self._set(place_id, state=row.state)
            return Outcome("deferred")
        except _Fail as exc:
            return await self._failed(place_id, exc.reason)
        await self._set(place_id, state="off")
        return Outcome("done")

    async def set_github(self, place_id: uuid.UUID, on: bool, *, wait: bool = True) -> Outcome:
        """The switch (§5, D4): changing it renews the place at once. The same
        value changes nothing: no renewal, no container removed (programs in
        it would go for nothing)."""
        async with self._locks.place(place_id, wait=wait) as got:
            if not got:
                return Outcome("refused", "locked")
            row = await self._row(place_id)
            if row is None:
                return Outcome("gone")
            if row.github == on:
                return Outcome("disabled" if not self._enabled() else "done")
            if not self._enabled():
                # nothing runs; the next start compares the mounts
                await self._switch_github(place_id, on)
                return Outcome("disabled")
            return await self._renew_locked(place_id, github=on)

    async def _switch_github(self, place_id: uuid.UUID, on: bool) -> None:
        await self._set(place_id, github=on)
        if not on:
            _remove_tree(self.key_file(place_id).parent)

    async def delete(self, place_id: uuid.UUID, *, keep: Keep | None = None) -> Outcome:
        """The chat is purged: container, omp folder, key, pictures, the files
        filed by the place (Files), token and row go; the row last, so one
        that broke off half way is still there for the next round
        (``chat_messages.settle_places_of_deleted``), and every step can be
        done again. The work folder stays for the cleanup, which asks first
        (P7). An install is ended before the lock is waited for.
        ``keep``: asked under the place's lock with its row held, before
        anything goes and again right before the row goes; ``True`` leaves
        the place (``refused``/``named``): somebody still needs it."""
        from app.services import chat_media

        try:
            await self.installs.end(place_id, "deleted")
        except docker_gateway.DockerDeferred:
            pass
        async with self._locks.place(place_id):
            if keep is not None:
                async with self._sessions() as s:
                    # Waits for a chat being written that names it (its foreign key).
                    await s.exec(select(ChatPlace.id).where(ChatPlace.id == place_id).with_for_update())
                    if await keep(s, place_id):
                        return Outcome("refused", "named")
            try:
                await self._remove(place_id)
            except docker_gateway.DockerDeferred:
                return Outcome("deferred")
            except _Fail as exc:
                return Outcome("refused", exc.reason)
            _remove_tree(self.folder(place_id) / "omp")
            _remove_tree(self.key_file(place_id).parent)
            pictures = chat_media._agent_dir(str(place_id))  # the place's own key (chat_media.context_for)
            if pictures is not None:
                _remove_tree(pictures)
            async with self._locks.all(), self._sessions() as s:  # never half gone in a list
                # Held before its files are read: an upload or a take over that
                # files one by it waits (``reference_ingest.hold_place``), and
                # then finds it gone, so no file is left with neither owner.
                row = (await s.exec(select(ChatPlace).where(ChatPlace.id == place_id).with_for_update())).first()
                if row is not None and keep is not None and await keep(s, place_id):
                    logger.warning("place_delete_stopped place=%s why=named", place_id)
                    return Outcome("refused", "named")
                if row is not None:
                    from app.services import reference_cleanup

                    # Its files go with it, in the same commit (0248); on disk after it.
                    await reference_cleanup.delete_references_for(s, place_id=place_id)
                    await place_tokens.remove(s, row)
                    await reference_cleanup.remove_files(s)
        try:
            await self._send_list()
        except _Fail:
            pass
        return Outcome("done")

    # -- the loops ----------------------------------------------------------

    async def quiet_tick(self) -> None:
        """Pause what was quiet for 10 minutes, turn off what was for 2 hours."""
        if not self._enabled():
            return
        for row in await self._rows("on", "paused"):
            if row.state == "on":
                state = await self._ask(row.id)
                if state is None and await self._still_silent(row.id):
                    await self._silenced(row.id)  # neither a watcher nor the round keeps it on
                elif await self.watched(row.id) or is_busy(state):
                    await self._set(row.id, last_used_at=self._clock())
                elif self._quiet_for(row) >= QUIET_PAUSE_S:
                    await self.pause(row.id, wait=False)
            elif self._quiet_for(row) >= QUIET_OFF_S:
                await self.turn_off(row.id, wait=False, quiet=QUIET_OFF_S)

    async def reconcile(self) -> None:
        """Rows and containers made to agree (worker start, every minute)."""
        if not self._enabled():
            # "failed" too: its stop may have been refused, then it still runs
            rows = await self._rows(*HOLDS, "failed")
            for row in rows:
                async with self._locks.place(row.id, wait=False) as got:
                    if got and await self._stop(row.id):
                        await self._set(row.id, state="off")
                        logger.info("place_off place=%s why=setting_off", row.id)
            if rows:
                try:
                    await self._send_list()  # the guard lets go of them too
                except _Fail:
                    pass
            return
        listing = await self._docker(["ps", "-a", "--filter", f"label={self._label}",
                                      "--format", "{{.Names}}\t{{.State}}"])
        if listing.returncode != 0:
            return
        containers = dict(line.split("\t", 1) for line in listing.stdout.splitlines() if "\t" in line)
        rows = await self._rows()
        for row in rows:
            async with self._locks.place(row.id, wait=False) as got:
                if got:
                    await self._reconcile_one(row.id, containers.get(self.name(row.id)))
        known = {self.name(r.id) for r in rows}
        for name in containers:
            if name.startswith(self._prefix) and name not in known:
                await self._docker(["rm", "-f", name])
                logger.info("place_container_without_row removed=%s", name)
        try:
            served = set(await self._served())
        except place_guard_client.PlaceGuardError as exc:
            logger.warning("place_guard_unreachable reason=%s", exc.code)
            return
        # The whole list each time, not only when the ids differ: a changed
        # runtime changes an entry, a removed one stops its place. The guard
        # takes the same list again without touching running requests.
        if served or await self._rows(*HOLDS):
            try:
                await self._send_list()
            except _Fail:
                pass

    async def _reconcile_one(self, place_id: uuid.UUID, status: str | None) -> None:
        row = await self._row(place_id)
        if row is None:
            return
        try:
            if row.state in ("on", "paused"):
                # The listing is older than the lock: a place that started in
                # between is on and healthy, not crashed. Look again.
                doc = await self._inspect(place_id)
                status = ((doc or {}).get("State") or {}).get("Status")
            live = status in LIVE
            if row.state == "starting":  # its start died with its process
                if await self._stop(place_id):  # else: the next look tries again
                    await self._set(place_id, state="off")
                    logger.warning("place_start_left place=%s now=off", place_id)
            elif row.state in ("on", "paused") and live:
                if why := await self._check(place_id, self._template(place_id, row.github, {}), row.image):
                    await self._set(place_id, state="failed")
                    logger.warning("place_failed place=%s reason=outside_check:%s", place_id, ",".join(why))
                else:
                    if (status == "paused") != (row.state == "paused"):
                        # The process died between Docker and the row: the row
                        # follows, or the quiet clock would never end this place.
                        await self._set(place_id, state="paused" if status == "paused" else "on")
                    await self.installs.running(place_id)  # ends what a dead backend left
            elif row.state == "on":
                await self._after_crash(place_id)
            elif row.state == "paused":  # only a quiet place is paused: no turn to close
                await self._set(place_id, state="off")
                logger.info("place_off place=%s why=ended_while_paused", place_id)
            elif live:
                await self._stop(place_id)
        except docker_gateway.DockerDeferred:
            pass
        except _Fail as exc:
            logger.warning("place_reconcile_failed place=%s reason=%s", place_id, exc.reason)

    async def _after_crash(self, place_id: uuid.UUID) -> None:
        """The container ended under a place that was on (§2, last bullet):
        start it once so its adapter closes the open turn, wait for the end
        with a limit, and turn it off either way."""
        try:
            # Never "on": if this process dies while it waits, the next look
            # finds a left start and turns the place off.
            await self._start_locked(place_id, "crashed", then="starting")
            deadline = self._mono() + TURN_END_WAIT_S
            while is_busy(await self._ask(place_id)) and self._mono() < deadline:
                await self._sleep(2)
        except _Fail as exc:
            logger.warning("place_start_failed place=%s reason=%s", place_id, exc.reason)
        # A refused stop leaves it failed: the next look stops what still runs.
        now = "off" if await self._stop(place_id) else "failed"
        await self._set(place_id, state=now)
        logger.warning("place_ended_by_itself place=%s now=%s%s", place_id, now,
                       " reason=stop_refused" if now == "failed" else "")

    async def hand_over_waiting(self) -> None:
        """What MC took for a place that was not ready goes out (P6); with
        places switched off it is lost, never left waiting for ever."""
        from app.services import chat_messages

        await chat_messages.hand_over_waiting(on=self._enabled())

    async def settle_chats(self) -> None:
        """What a delete or a purge of a chat left undone (P6), also with
        places switched off: a deleted chat's place goes off, a purged one's
        goes."""
        from app.services import chat_messages

        await chat_messages.settle_places_of_deleted()

    @asynccontextmanager
    async def settling(self, place_id: uuid.UUID) -> AsyncIterator[bool]:
        """Its lock alone, never waited for, also with places switched off:
        for what MC settles about a place without reaching it (P6)."""
        async with self._locks.place(place_id, wait=False) as got:
            yield got

    async def follow_switches(self) -> None:
        """The places whose chat switched while a turn ran in them: off now,
        if nothing runs (``chat_switch.follow_place_switches``)."""
        if not self._enabled():
            return
        from app.services import chat_switch

        await chat_switch.follow_place_switches()
        await self._follow_told()

    # -- what a place was told at its start --------------------------------
    #
    # A switch of a chat that has no session yet writes no row (nothing to
    # show), so a turn off refused then (an install, Docker, the lock) has
    # nothing to remember it by. The place's entrypoint asks for its
    # settings at every start (``place_settings.py``); what it was told is
    # kept, and MC's round turns the place off once nothing runs if that is
    # no longer what it should run with. Once per start: the turn off
    # forgets it, and only the next start's question compares again, so a
    # place that cannot ask is never turned off after every turn.

    def _told_key(self, place_id: uuid.UUID) -> str:
        return f"mc:place:told:{place_id}"

    async def told(self, place_id: uuid.UUID, settings_now: dict[str, Any]) -> None:
        """The place's start was told ``settings_now``. Never raises."""
        try:
            await (await self._redis()).set(self._told_key(place_id), json.dumps(settings_now, sort_keys=True),
                                            ex=30 * 86400)
        except Exception:  # noqa: BLE001 — not known: nothing to compare, as before
            pass

    async def _follow_told(self) -> None:
        redis = await self._redis()
        for row in await self._rows("on", "paused"):
            told = await redis.get(self._told_key(row.id))
            if told is None:
                continue
            async with self._sessions() as s:
                now = await settings_of(s, row.id)
            if now is None or json.dumps(now, sort_keys=True) == told:
                continue
            outcome = await self.turn_off(row.id, wait=False, switched=True)
            logger.info("place_settings_changed place=%s off=%s", row.id, outcome.status)
            if outcome.status in ("done", "gone") and await redis.get(self._told_key(row.id)) == told:
                await redis.delete(self._told_key(row.id))

    async def run_forever(self, interval: float) -> None:  # pragma: no cover - worker loop
        while True:
            for step in (self.reconcile, self.quiet_tick, self.hand_over_waiting, self.settle_chats,
                         self.follow_switches):
                try:
                    await step()
                except Exception:  # noqa: BLE001 — one bad round never ends the loop
                    logger.exception("places loop: %s failed", step.__name__)
            await asyncio.sleep(interval)


_manager: PlaceManager | None = None


def manager() -> PlaceManager:
    """The process's manager, on MC's own database, Redis and Docker."""
    global _manager
    if _manager is None:
        from app.database import engine
        from app.services.compose_renderer import OMP_IMAGE
        from app.services.fs_roots import mc_home

        _manager = PlaceManager(sessions=lambda: AsyncSession(engine, expire_on_commit=False),
                                locks=locks_for(engine), root=place_root(),
                                keys_root=mc_home() / "place-keys", image=OMP_IMAGE)
    return _manager


class PlacesLoop:
    """The worker's loop: reconcile, then the quiet clock, every minute."""

    def __init__(self) -> None:
        self._task: asyncio.Task | None = None

    async def start(self) -> None:
        interval = settings.places_interval
        if self._task is None and 0 < interval < 99999:
            self._task = asyncio.create_task(manager().run_forever(interval), name="places")

    async def stop(self) -> None:
        if self._task is not None:
            self._task.cancel()
            try:
                await self._task
            except asyncio.CancelledError:
                pass
            self._task = None


places_loop = PlacesLoop()
