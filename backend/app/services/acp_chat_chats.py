"""Further chats of a headless omp agent on its chat daemon (chats slice S2).

The record side (tables, pin and resume routes) is ``chat_record`` (S2a).
This module is the chat-input side: which chat a composer message goes to,
and what ``/new`` means once the record is on.

* ``CHAT_RECORD_ENABLED`` off: nothing here changes anything — no chat id is
  accepted, ``/new`` stays the daemon's ``new_session`` (a fresh session in
  the agent's one chat), exactly as before.
* Flag on, an omp agent whose chat runs over ACP in its container
  (``headless_chat_kind == "acp-docker"``): a message may name a further chat
  of that agent (``chatId``); the daemon runs it in that chat's own native
  session (``docker/omp-bridge/acp_chat_pool.py``). ``/new`` / ``/clear``
  creates a further chat in the record instead of replacing the session of
  the chat it was typed in — the old conversation stays its own chat. The
  daemon opens the new chat's session on its first message (``session/new``
  + pin through the agent-token route).
* Flag on, a Claude Code container agent (cli-bridge, not headless): a
  message may name a further Claude chat of that agent; ``resolve_chat``
  hands its id on and ``agent_chat_input.send_text`` puts the text into that
  chat's own claude process (``claude_chat_runner``, chats slice S3 item A).
* Routing is by the CHAT's harness (``chats.harness``): an omp chat goes to
  the omp daemon, a Claude chat to the Claude chat runner — each only on an
  agent that can run it. A chat whose harness this agent cannot run is
  refused (``ChatHarnessUnsupportedError``), never sent to the wrong process.
* Switching a further chat's pair (S3 item C, ADR-105): :class:`OmpChatDriver`
  is ``chat_switch``'s driver for harness ``omp``. It stops a running turn
  through the daemon (``stop_for_switch``: the daemon holds the queue for the
  switch, open question cards end ``expired_by_switch``), changes the model of the
  chat's own session (``config model``), and starts the switch
  (``switch``: ``session/load`` first when MC says to try it, else
  ``session/new`` with the handoff package as the first prompt's
  ``context``). The held queue runs after the handoff turn in the daemon
  (rule F8); whatever an older daemon still hands back is sent again with
  ``mode=queue`` right after.
  The daemon reports the outcome on the switch result route. The agent's
  default chat keeps ``chat_switch.AgentDefaultDriver``.
"""
from __future__ import annotations

import asyncio
import logging
import uuid
from typing import Any

from sqlmodel.ext.asyncio.session import AsyncSession

from app.config import settings
from app.services import chat_record
from app.services.acp_chat_transport import AcpChatUnreachableError, headless_chat_kind, sealed_kw

logger = logging.getLogger(__name__)


class ChatNotFoundError(Exception):
    """The chat id names no visible, unarchived chat of this agent."""


class ChatRecordDisabledError(Exception):
    """A chat id was sent while the record flag is off."""


class ChatHarnessUnsupportedError(Exception):
    """A chat of this agent on a harness this agent cannot run as a further
    chat (e.g. a Claude chat left on an agent that now runs omp)."""

    def __init__(self, harness: str):
        super().__init__(harness)
        self.harness = harness


def further_chats_supported(agent: Any) -> bool:
    """True when this agent's daemon can hold further chats: the record is
    on and the agent chats over ACP in its omp container."""
    return (
        bool(getattr(settings, "chat_record_enabled", False))
        and headless_chat_kind(agent) == "acp-docker"
        and chat_record.harness_name(agent) == "omp"
    )


def claude_chats_supported(agent: Any) -> bool:
    """True when a further Claude chat of this agent can run: the record is
    on and the agent is a Claude Code container agent (cli-bridge, not
    headless). The same rule ``agent_chat_input.send_text`` applies before
    it opens the chat's process (``claude_chat_runner.open_chat``)."""
    return (
        bool(getattr(settings, "chat_record_enabled", False))
        and getattr(agent, "agent_runtime", None) == "cli-bridge"
        and headless_chat_kind(agent) is None
        and (getattr(agent, "harness", None) or "claude") == "claude"
    )


#: Which agents can run a further chat, per chat harness.
_FURTHER_CHAT_SUPPORT = {
    "omp": further_chats_supported,
    "claude": claude_chats_supported,
}


def can_start_chat(agent: Any) -> bool:
    """True when a new further chat of this agent could run at all — on the
    agent's own harness, under the same rule ``resolve_chat`` routes by. The
    UI reads this (``Agent.can_start_chat``) instead of comparing harness
    names itself (PRINCIPLES §3.4)."""
    return any(supported(agent) for supported in _FURTHER_CHAT_SUPPORT.values())


def can_start_core_chat(agent: Any) -> bool:
    """True when a chat of the chat core can begin with this agent: a new
    chat of it can run at all, its program writes a journal (its adapter has
    journal files) and its chat runs on the headless service. The creation
    asks the running program once more (``chat_journals.writes_one``); this
    is the part known without asking, so the UI offers only these agents
    instead of comparing harness names (PRINCIPLES §3.4)."""
    from app.services.transcript_adapters import adapter_for

    return can_start_chat(agent) and adapter_for(agent).journal_files is not None and headless_chat_kind(agent) is not None


def host_fresh_supported(agent: Any) -> bool:
    """True when this agent runs ONE coding-CLI session on the host that MC
    can start over: the record is on (so the earlier sessions stay readable
    as rows of its main chat) and MC has a key channel into that session
    (``agent_chat_input._target_kind`` = ``"boss"``, the same channel the
    ``/clear`` rollover of the agent chat uses)."""
    if not bool(getattr(settings, "chat_record_enabled", False)):
        return False
    if getattr(agent, "agent_runtime", None) != "host":
        return False
    if (getattr(agent, "harness", None) or "claude") != "claude":
        return False
    from app.services.agent_chat_input import InputNotSupportedError, _target_kind

    try:
        return _target_kind(agent) == "boss"
    except InputNotSupportedError:
        return False


#: Which agents can start a fresh session in their one running process, per
#: chat harness. Asked only when no further chat can run (``many`` wins), so
#: parallel host chats (ADR-106 §4a) become ``many`` by a rule in
#: ``_FURTHER_CHAT_SUPPORT`` — no API or client change.
_FRESH_CHAT_SUPPORT = {
    "claude": host_fresh_supported,
}

#: What "+ New" means for an agent (ADR-106 §2): ``many`` = a further chat
#: next to the main chat · ``fresh`` = the one running session starts over,
#: earlier sessions stay readable · ``one`` = only the main chat.
CHAT_MODES = ("many", "fresh", "one")


def chat_mode(agent: Any) -> str:
    """The agent's chat mode from the two registries above — the UI reads it
    (``Agent.chat_mode``) instead of deriving it from harness or agent names.
    Never raises: an agent the rules cannot place is ``one``."""
    try:
        if can_start_chat(agent):
            return "many"
        if any(supported(agent) for supported in _FRESH_CHAT_SUPPORT.values()):
            return "fresh"
    except Exception:  # a row read never fails over a capability
        logger.warning("chat mode: could not classify agent %s", getattr(agent, "id", None), exc_info=True)
    return "one"


def further_chat_harnesses() -> list[str]:
    """The chat harnesses whose further chats exist for the product: a
    support rule here AND a resume style in the record (a harness without one
    cannot pin a session). The chat list shows further chats of exactly these
    harnesses instead of a constant of its own."""
    return sorted(h for h in _FURTHER_CHAT_SUPPORT if h in chat_record.RESUME_STYLE)


async def resolve_chat(session: AsyncSession, user: Any, agent: Any, chat_id: uuid.UUID | None) -> str | None:
    """The chat id to hand to the daemon, or None for the agent's own chat.

    ``ChatRecordDisabledError`` when a chat id came while the flag is off;
    ``ChatNotFoundError`` when it is not a visible, unarchived chat of
    ``agent`` (another agent's chat is "not found", never routed). The
    agent's default chat is the daemon's default session — None.
    ``ChatHarnessUnsupportedError`` when the chat's harness is not one this
    agent can run as a further chat (routing is by the chat's harness: omp →
    the chat daemon, Claude → ``claude_chat_runner`` via ``send_text``)."""
    if chat_id is None:
        return None
    if not getattr(settings, "chat_record_enabled", False):
        raise ChatRecordDisabledError()
    chat = await chat_record.get_chat(session, user, chat_id)
    if (
        chat is None
        or chat.legacy_agent_id != getattr(agent, "id", None)
        # A chat with a place of its own is no chat of its agent's daemon (ADR-121).
        or chat.place_id is not None
        or chat.archived_at is not None
    ):
        raise ChatNotFoundError()
    if chat.agent_default:
        return None
    harness = chat.harness or chat_record.harness_name(agent)
    supported = _FURTHER_CHAT_SUPPORT.get(harness)
    if supported is None or not supported(agent):
        raise ChatHarnessUnsupportedError(harness)
    # The chat tailer's live sink only follows the agent's DEFAULT session,
    # and a further chat's view never opens that stream: without this its
    # message and answer reached the record only by the 10-minute sweep
    # (live finding 23.11.2026). Keep this chat's own files live instead.
    from app.services.chat_record_follow import FOLLOWER

    FOLLOWER.follow(agent, chat.id)
    return str(chat.id)


async def follow_viewed_chat(session: AsyncSession, chat: Any) -> None:
    """A further chat's view polls its history every few seconds: keep that
    chat live in the record while somebody looks at it. The send starts the
    follow (``resolve_chat``), but the follow lives in memory, so a restart
    or deploy mid-turn, or 15 quiet minutes (a long tool run), ends it; the
    chat then waited up to 10 minutes for the sweep (live finding
    23.11.2026). Only a further, unarchived chat on a harness its agent can
    run is followed; the agent's own chat has the tailer's live sink.
    Never raises."""
    try:
        if (
            chat is None
            or chat.agent_default
            or chat.archived_at is not None
            or getattr(chat, "place_id", None) is not None  # its journal has it (ADR-121)
            or chat.legacy_agent_id is None
            or not getattr(settings, "chat_record_enabled", False)
        ):
            return
        from app.models.agent import Agent

        agent = await session.get(Agent, chat.legacy_agent_id)
        if agent is None:
            return
        supported = _FURTHER_CHAT_SUPPORT.get(chat.harness or chat_record.harness_name(agent))
        if supported is None or not supported(agent):
            return
        from app.services.chat_record_follow import FOLLOWER

        FOLLOWER.follow(agent, chat.id)
    except Exception:  # a read never fails over the live record
        logger.warning("chat record: could not follow viewed chat %s", getattr(chat, "id", None), exc_info=True)


async def new_chat_for_reset(
    session: AsyncSession, user: Any, agent: Any, text: str, *, always: bool = False, commit: bool = True,
) -> tuple[dict, str] | None:
    """``/new`` or ``/clear`` with the record AND ``chat_record_new_as_chat``
    on: a further chat of the agent (committed), as ``chat_record.chat_view``,
    and the command (``"/new"``). None when the text is no reset MC handles
    here — any other text, the agent's OWN command of that name (it goes to
    the harness as text, as before), or an agent / flag state that keeps
    today's reset. The sub-flag stays off until the chat view follows
    ``newChat``: before that the new chat could not be reached and ``/new``
    would do less than today. ``always``: the caller's view follows it (the
    way by chat); ``commit=False``: the caller commits."""
    if not always and not getattr(settings, "chat_record_new_as_chat", False):
        return None
    if not further_chats_supported(agent):
        return None
    from app.services.agent_chat_input import _acp_session_reset_command

    reset = await _acp_session_reset_command(agent, text)
    if reset is None or reset[2]:
        return None
    chat = await chat_record.create_chat(session, user, agent)
    if commit:
        await session.commit()
    return await chat_record.chat_view(session, chat), f"/{reset[0]}"


# ── Switch driver (S3 item C, ADR-105) ──────────────────────────────────

#: A queue ``stop_for_switch`` handed back is sent again after the switch.
#: When no switch or model change follows (the request was refused after the
#: stop — ``box_locked``, a lost race), it goes back to the chat after this
#: long instead: never dropped.
HELD_REPLAY_AFTER_S = 30.0


class OmpChatDriver:
    """``chat_switch.SwitchDriver`` for the further chats of an omp agent
    whose chat runs on the container daemon (``further_chats_supported``).

    Limits, said out loud instead of pretended (reported as
    ``process_start_failed`` with the reason): the new session runs on the
    chat's own agent and its runtime — the daemon has one ``models.yml``
    per agent, so another runtime than the agent's (``other_runtime``) and
    a chat whose agent is no omp chat daemon (``no_chat_daemon``, e.g. a
    Claude chat moving to omp) are refused."""

    def __init__(self) -> None:
        #: chat id -> (agent slug, held jobs, sealed place?) from
        #: ``stop_for_switch``. The flag picks the container the jobs are sent
        #: back to: ``mc-sealed-<slug>`` for a sealed place (ADR-110 7a).
        self._held: dict[str, tuple[str, list[dict], bool]] = {}
        self._timers: dict[str, asyncio.TimerHandle] = {}

    @staticmethod
    def _default():
        from app.services import chat_switch

        return chat_switch._DEFAULT_DRIVER

    @staticmethod
    def _transport(agent: Any, chat: Any):
        from app.services import chat_switch
        from app.services.acp_chat_transport import transport_for

        if agent is None or not further_chats_supported(agent):
            raise chat_switch.DriverUnavailable("no_chat_daemon")
        return transport_for(agent, chat_id=str(chat.id))

    async def is_busy(self, agent: Any, chat: Any) -> bool | None:
        if chat.agent_default:
            return await self._default().is_busy(agent, chat)
        _not_in_a_place(agent)  # before the daemon is asked: its door is held elsewhere
        if agent is None or not further_chats_supported(agent):
            return False  # nothing of this chat runs on a daemon
        try:
            state = await self._transport(agent, chat).state()
        except AcpChatUnreachableError:
            return None
        if state.get("opening"):
            return True  # its first message is about to run
        return state.get("busy") is True

    async def stop_turn(self, agent: Any, chat: Any) -> None:
        from app.services import chat_switch

        if chat.agent_default:
            await self._default().stop_turn(agent, chat)
            return
        _not_in_a_place(agent)
        try:
            answer = await self._transport(agent, chat).stop_for_switch()
        except AcpChatUnreachableError as exc:
            raise chat_switch.DriverUnavailable("chat_daemon_unreachable") from exc
        if not answer.get("ok"):
            raise chat_switch.DriverUnavailable(str(answer.get("error") or "stop_refused"))
        self._hold(agent.slug, str(chat.id), answer.get("handedOver"), **sealed_kw(agent))

    async def set_model(self, agent: Any, chat: Any, model: str) -> None:
        from app.services import chat_switch

        if chat.agent_default:
            await self._default().set_model(agent, chat, model)
            return
        _not_in_a_place(agent)
        transport = self._transport(agent, chat)
        try:
            answer = await transport.config("model", model)
        except AcpChatUnreachableError as exc:
            raise chat_switch.DriverUnavailable("chat_daemon_unreachable") from exc
        finally:
            await self._replay(agent.slug, str(chat.id), **sealed_kw(agent))
        if not answer.get("ok"):
            # The session refused the model (not offered): chat_switch
            # records ``model_not_offered``.
            raise ValueError(str(answer.get("detail") or answer.get("error") or "refused"))

    async def start(self, agent: Any, chat: Any, request: dict[str, Any]) -> None:
        from app.services import chat_switch

        if chat.agent_default:
            await self._default().start(agent, chat, request)
            return
        to = request.get("to") or {}
        if to.get("harness") != "omp":
            raise chat_switch.DriverUnavailable("not_an_omp_switch")
        _not_in_a_place(agent)
        transport = self._transport(agent, chat)
        runtime = to.get("runtimeId")
        own = getattr(agent, "runtime_id", None)
        if runtime and str(runtime) != str(own or ""):
            # One models.yml per agent: the daemon cannot reach another
            # runtime's endpoint for one chat (open point of item C).
            await self._replay(agent.slug, str(chat.id), **sealed_kw(agent))
            raise chat_switch.DriverUnavailable("other_runtime")
        payload: dict[str, Any] = {
            "switchEventId": request["switchEventId"],
            "action": request["action"],
            "tryNativeLoad": bool(request.get("tryNativeLoad")),
        }
        if request.get("nativeSessionId"):
            payload["nativeSessionId"] = request["nativeSessionId"]
        if request.get("package"):
            payload["package"] = request["package"]
        if to.get("model"):
            payload["model"] = to["model"]
        try:
            answer = await transport.switch(payload)
        except AcpChatUnreachableError as exc:
            await self._replay(agent.slug, str(chat.id), **sealed_kw(agent))
            raise chat_switch.DriverUnavailable("chat_daemon_unreachable") from exc
        if not answer.get("ok"):
            await self._replay(agent.slug, str(chat.id), **sealed_kw(agent))
            raise chat_switch.DriverUnavailable(str(answer.get("error") or "switch_refused"))
        # F8: what MC holds, then what the daemon still held — after the
        # handoff turn, in order.
        self._hold(agent.slug, str(chat.id), answer.get("handedOver"), **sealed_kw(agent))
        await self._replay(agent.slug, str(chat.id), **sealed_kw(agent))

    # -- the held queue ----------------------------------------------------

    def _hold(self, slug: str, chat_id: str, jobs: Any, *, sealed: bool = False) -> None:
        jobs = [j for j in (jobs or []) if isinstance(j, dict) and isinstance(j.get("text"), str)]
        if not jobs:
            return
        _, held, _sealed = self._held.get(chat_id, (slug, [], sealed))
        self._held[chat_id] = (slug, [*held, *jobs], sealed)
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return
        old = self._timers.pop(chat_id, None)
        if old is not None:
            old.cancel()
        self._timers[chat_id] = loop.call_later(
            HELD_REPLAY_AFTER_S, lambda: asyncio.ensure_future(self._replay(slug, chat_id, sealed=sealed))
        )

    async def _replay(self, slug: str, chat_id: str, *, sealed: bool = False) -> None:
        """Sends the held jobs again, oldest first, ``mode=queue``: they wait
        behind a running (handoff) turn. A refused or unreachable send is
        logged with its text count — never silently gone. They go to the
        container they were held from (``sealed`` as stored with them)."""
        from app.services.acp_chat_transport import DockerCtlTransport

        timer = self._timers.pop(chat_id, None)
        if timer is not None:
            timer.cancel()
        _, jobs, held_sealed = self._held.pop(chat_id, (slug, [], sealed))
        if not jobs:
            return
        transport = DockerCtlTransport(slug, chat_id=chat_id, **({"sealed": True} if held_sealed or sealed else {}))
        for i, job in enumerate(jobs):
            try:
                answer = await transport.prompt(
                    job["text"], mode="queue", origin=job.get("origin"), context=job.get("context"),
                )
            except AcpChatUnreachableError:
                answer = {"ok": False, "error": "unreachable"}
            if not answer.get("ok"):
                logger.error(
                    "chat %s: %d held message(s) not sent again after a switch (%s)",
                    chat_id, len(jobs) - i, answer.get("error"),
                )
                return


def _not_in_a_place(agent: Any) -> None:
    """A chat with a place of its own is not switched here: its model and
    runtime go with its guard's list and its next start (ADR-121, P6 step 4),
    and what this driver holds by agent slug would never reach a place."""
    from app.services import chat_switch

    if getattr(agent, "place_id", None) is not None:
        raise chat_switch.DriverUnavailable("in_a_place")


def register_switch_driver() -> OmpChatDriver:
    """Plugs the omp side into ``chat_switch`` (ADR-105 §6: a harness is a
    registry entry). Runs at import; the app imports this module through
    ``routers/agent_chat``."""
    from app.services import chat_switch

    driver = OmpChatDriver()
    chat_switch.register_driver("omp", driver)
    return driver


SWITCH_DRIVER = register_switch_driver()
