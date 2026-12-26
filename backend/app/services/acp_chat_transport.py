"""Chat over ACP — the control channel to a headless agent's chat daemon.

An agent with the ACP driver has NO usable TUI any more: the sessions chat is
its only surface (docs/specs/chat-over-acp.md). Instead of keystrokes
into a tmux pane (``agent_chat_input``'s TUI paths) the backend speaks
a small protocol here with the chat daemon that holds the one long ACP
session:

===============  ======================================  ==========================
``prompt``       ``{"text": "...", "mode"?: "queue",``   ``{"ok":true,"turn":n}`` ·
                 ``"origin"?: "operator",``              ``{"ok":true,"queued":true,...}`` ·
                 ``"messageId"?: "…"}``                  ``{"ok":true,"duplicate":true,"delivery":{...}}`` ·
                                                         ``{"ok":false,"error":"busy"}``
``new_session``  ``{"mode"?: "queue",``                 ``{"ok":true,"previousSessionId":...}``
                 ``"requestId"?: "…"}``
``queue_clear``  —                                       ``{"ok":true,"dropped":[...]}``
``withdraw``     ``{"messageId":"…"}``                  ``{"ok":true,"text":…,"delivery":{...}}`` ·
                                                         ``{"ok":false,"error":"already_running",...}``
``delivery``     ``{"messageId":"…"}``                  ``{"ok":true,"delivery":{...}}`` ·
                                                         ``{"ok":false,"error":"message_unknown",``
                                                         ``"certain":bool}``
``cancel``       ``{"takeBack"?:true}``                  ``{"ok":true,"withdrawn"?:[...]}``
``config``       ``{"id":"thinking","value":"high"}``    ``{"ok":true,"configOptions":[...]}``
``state``        —                                       ``{"ok":true, ...state}``
``answer``       ``{"id":"el-…","action":"accept",``     ``{"ok":true,"status":"answered"}`` ·
                 ``"content"?:{...}}`` (P3)              ``{"ok":false,"error":"not_pending"}`` ·
                                                         ``{"ok":false,"error":"bad_content",...}``
``stop_for_``    — (further chat only, S3 item C)       ``{"ok":true,"handedOver":[],"held":n,``
``switch``                                               ``"stopped":bool}``
``switch``       ``{"switchEventId","action",``          ``{"ok":true,"switching":true,``
                 ``"nativeSessionId"?,"tryNativeLoad",`` ``"handedOver":[]}`` (stdin) ·
                 ``"package"?,"model"?}``                ``{"ok":false,"error":"busy"}``
===============  ======================================  ==========================

``config`` carries the id the agent reports itself: the thinking level is called
``thinking`` for omp, ``reasoning_effort`` for Hermes (both category
``thought_level``, ``agent_chat_input._acp_thinking_option``).

Plan mode needs no op of its own: ``config`` with ``{"id":"mode","value":
"plan"|"default"}`` (omp meldet ``mode`` in ``configOptions``).

``mode: "queue"`` is the chat's follow-up message: if a turn is running,
the daemon holds the job back and delivers it as soon as the turn ends.
Without ``mode`` it stays a ``busy`` refusal (the machine callers of the
bridge retry on their next poll themselves).

Two channels, the same schema language:

- ``DockerCtlTransport`` — ``docker exec mc-agent-<slug> python3
  /opt/omp-bridge/acp_chat_ctl.py <op> --json '<payload>'``. The shim talks
  over the daemon's Unix socket in the container and translates its answer
  into exit code + JSON on stdout: 0 = ``ok``, 2 = ``ok:false`` (an ANSWER,
  not a transport error — ``busy`` comes in this way), 3 = socket unreachable.
- ``HttpCtlTransport`` — ``POST <base>/chat/<op>`` against the hermes-bridge on
  the host (port 18794, the same service that ``cli_terminal``'s
  host lifecycle already talks to).

``AcpChatUnreachableError`` is explicitly the fourth kind of answer: the
daemon did NOT answer (container gone, socket dead, bridge off). It is
separate from ``ok:false`` because the frontend has to explain the two
differently — "the agent refuses" vs. "nobody is there right now".
"""
from __future__ import annotations

import asyncio
import json
import logging
import time
from typing import Any, Protocol

import httpx

from app.config import settings
from app.services.harness_compat import omp_driver_for, runs_in_a_place

logger = logging.getLogger(__name__)

#: Path of the CLI shim IN the container (docker/omp-bridge is copied to /opt/omp-bridge
#: — see the omp image).
CTL_PATH = "/opt/omp-bridge/acp_chat_ctl.py"

#: Exit code of the shim for "socket unreachable" (specification).
_CTL_EXIT_UNREACHABLE = 3
#: Exit code for a refusal on content (``ok:false``) — an answer.
_CTL_EXIT_NOT_OK = 2

#: ``prompt`` returns immediately (the turn keeps running asynchronously), ``state``
#: only reads memory — 10s is generous and covers a briefly hanging
#: Docker daemon without holding a request forever (same concern as
#: ``agent_chat_input._run_docker_exec``'s ``timeout=5``).
_CTL_TIMEOUT_SECONDS = 10.0
_HTTP_TIMEOUT_SECONDS = 10.0
#: Ops whose payload always goes over stdin (``--json -``): a switch carries
#: the handoff package, which does not fit in one exec argument.
_STDIN_OPS = frozenset({"switch"})
#: Any other payload above this goes over stdin too — well below Linux's
#: MAX_ARG_STRLEN (131 072 bytes for ONE argument).
_ARGV_PAYLOAD_MAX_BYTES = 100_000

#: The hermes-bridge on the host. From the backend container
#: ``host.docker.internal`` points to the Mac; the port is the same as in
#: ``routers/cli_terminal.py`` (18794).
HERMES_BRIDGE_BASE_URL = "http://host.docker.internal:18794"



def _with_mode(payload: dict[str, Any], mode: str | None) -> dict[str, Any]:
    """``mode`` only when set — without it the request stays byte-identical to
    the one before the queue (an older daemon does not know the field)."""
    return {**payload, "mode": mode} if mode else payload


#: ``prompt``'s ``origin`` for the operator's own message (the composer) —
#: the daemon's ``acp_chat.ORIGIN_OPERATOR``; the only text a card ever
#: offers to send again.
ORIGIN_OPERATOR = "operator"


def _prompt_payload(text: str, mode: str | None, origin: str | None,
                    context: str | None = None,
                    message_id: str | None = None) -> dict[str, Any]:
    """``prompt``: ``origin`` says who wrote the text — ``"operator"`` for the
    composer. The chat daemon offers "Send again" on a card only for the
    operator's own text (fail-closed: no origin = unknown = no button). Only
    when set — without it the request stays byte-identical (an older daemon
    ignores the field anyway).

    ``context`` (``chat_run_context``): a block the daemon puts in front of
    ``text`` on the way to the model only — the chat bubble stays ``text``
    (round-1 user test t1, MUST-1). Only when set; an older daemon ignores
    it, the server-side guard holds either way.

    ``message_id`` (ADR-117 §5.2): the sender's id. The daemon delivers one
    id once and answers a repeat with its ``delivery`` state. Only when set;
    an older daemon ignores it and answers without ``delivery``."""
    payload: dict[str, Any] = {"text": text}
    if message_id:
        payload["messageId"] = message_id
    if origin:
        payload["origin"] = origin
    if context:
        payload["context"] = context
    return _with_mode(payload, mode)


def _new_session_payload(mode: str | None, request_id: str | None) -> dict[str, Any]:
    """``new_session``: ``requestId`` names MC's request in the daemon's card
    and its ``resets`` record (incident 21.10.2026, ``chat_reset_audit``).
    Only when set — an older daemon ignores the field anyway."""
    payload: dict[str, Any] = {"requestId": request_id} if request_id else {}
    return _with_mode(payload, mode)


class AcpChatUnreachableError(Exception):
    """The chat daemon did not answer — container gone, socket dead,
    bridge off. NOT the same as ``{"ok": false}``: there the daemon
    answered and refused."""


class PlaceNotHeldError(AcpChatUnreachableError):
    """A chat's place (ADR-121) was to be reached outside its lock: refused
    before anything was sent (``chat_place.place_transport``)."""


class ChatTransport(Protocol):
    """The operations of the control channel. Each returns the
    daemon's answer as a ``dict`` (incl. ``ok:false``) or raises
    ``AcpChatUnreachableError``."""

    async def prompt(self, text: str, mode: str | None = None,
                     origin: str | None = None, context: str | None = None,
                     message_id: str | None = None, again: bool = False) -> dict: ...

    async def new_session(self, mode: str | None = None,
                          request_id: str | None = None) -> dict: ...

    async def queue_clear(self) -> dict: ...

    async def withdraw(self, message_id: str) -> dict: ...

    async def delivery(self, message_id: str) -> dict: ...

    async def open_now(self) -> dict: ...

    async def cancel(self, take_back: bool | list[str] = False, turn: str | None = None, others: list[str] | None = None) -> dict: ...

    async def config(self, id: str, value: str) -> dict: ...

    async def state(self) -> dict: ...

    async def answer(self, id: str, action: str, content: dict | None = None) -> dict: ...

    async def stop_for_switch(self) -> dict: ...

    async def switch(self, payload: dict[str, Any]) -> dict: ...


def _cancel_op(take_back: bool | list[str], turn: str | None, others: list[str] | None = None) -> tuple[str, dict[str, Any] | None]:
    """``take_back``: stop, and in the same step take every waiting message
    back (``withdrawn`` with the whole texts); a list of ids: only these, and
    ``lost`` names the others. ``others``: then only these are lost, and what is
    in neither list came after the press and stays; an older image does not
    know that. An answer WITHOUT ``withdrawn`` comes from an
    image older than that: it has stopped and taken nothing back. ``turn``:
    only while that one runs, else ``turn_over``. That is an op of its own, so
    an image that does not know it stops nothing."""
    payload = {**({"takeBack": take_back} if take_back is not False else {}), **({"others": others} if others is not None else {}),
               **({"turn": turn} if turn is not None else {})}
    return "cancel" if turn is None else "cancel_turn", payload or None


def _answer_payload(id: str, action: str, content: dict | None) -> dict[str, Any]:
    """``answer`` op (P3): ``content`` only with ``accept`` — the daemon checks
    it against the question's schema."""
    payload: dict[str, Any] = {"id": id, "action": action}
    if content is not None:
        payload["content"] = content
    return payload


def headless_chat_kind(agent) -> str | None:
    """``"acp-docker"`` / ``"acp-http"`` / ``None`` — does this agent run
    its chat over ACP?

    Two cases, both from the specification (ADR-084 replaced the slug-list
    check of ADR-081 — the driver is a property of the
    omp harness, ``OMP_DRIVER_DEFAULT`` is the only global switch):

    - ``cli-bridge`` + Harness ``omp`` + ``omp_driver_for("omp") == "acp"``:
      the omp bridge in the container runs ``OMP_DRIVER=acp``, the chat daemon runs
      in the container.
    - ``host`` + harness ``hermes`` + ``HERMES_DRIVER=acp``: the hermes-bridge
      holds the daemon on the host.

    Duck-typed on ``agent.agent_runtime`` / ``agent.harness`` like
    ``agent_chat_input._target_kind``, so tests and the model itself
    (``Agent.headless_chat``) use the same function."""
    runtime = getattr(agent, "agent_runtime", None)
    harness = getattr(agent, "harness", None)

    if getattr(agent, "place_id", None) is not None:
        # A chat's own place (ADR-121) runs the omp image with OMP_DRIVER=acp.
        return "acp-docker" if runs_in_a_place(harness) else None
    if runtime == "cli-bridge" and harness == "omp" and omp_driver_for(harness) == "acp":
        return "acp-docker"
    if runtime == "host" and harness == "hermes" and settings.hermes_driver == "acp":
        return "acp-http"
    return None


def sealed_kw(agent) -> dict[str, bool]:
    """``{"sealed": True}`` for a sealed place, else nothing — so a fleet
    agent's transport is constructed exactly as before."""
    return {"sealed": True} if getattr(agent, "sealed", False) is True else {}


class DockerCtlTransport:
    """Control channel into an agent container, via the CLI shim.

    Deliberately ``asyncio.create_subprocess_exec`` (not ``to_thread`` +
    ``subprocess.run`` like the keystroke paths): here there is an answer
    that is waited for — that belongs on the event loop, not in the
    tailer's shared thread pool."""

    def __init__(self, slug: str, chat_id: str | None = None, *, sealed: bool = False,
                 container: str | None = None):
        """``chat_id``: a further chat of this agent (chats slice S2,
        ``acp_chat_chats``) — every op then names it (``chatId``) and the
        daemon runs it in that chat's own session. None = the agent's own
        chat; the request stays byte-identical to before.

        ``sealed``: the agent is a sealed place (ADR-110 PR 5) — its chat
        daemon runs in ``mc-sealed-<slug>``, not ``mc-agent-<slug>``.

        ``container``: the container by name, for a chat's place
        (``services/places.py``, ``mc-place-<id>``)."""
        self._slug = slug
        self._chat_id = chat_id
        self._sealed = sealed
        self._container = container or f"{'mc-sealed-' if sealed else 'mc-agent-'}{slug}"

    @classmethod
    def for_agent(cls, agent, chat_id: str | None = None) -> "DockerCtlTransport":
        """The transport of ``agent``'s container, sealed or not; of a chat's
        own place through its one builder (``chat_place.place_transport``)."""
        if getattr(agent, "place_id", None) is not None:
            from app.services.chat_place import place_transport

            return place_transport(agent, chat_id)
        return cls(agent.slug, chat_id=chat_id, **sealed_kw(agent))

    def _request(self, op: str, payload: dict[str, Any] | None) -> tuple[list[str], bytes | None]:
        """argv of the ctl call, plus the JSON for its stdin — or None when
        the payload rides in argv as before.

        Linux caps ONE exec argument at ``MAX_ARG_STRLEN`` (128 KiB); a
        switch's handoff package (32k tokens ~ 128k chars, escaped as JSON)
        is bigger. ``switch`` and any payload near the cap therefore go over
        stdin (``docker exec -i … --json -``); every other call keeps its
        argv shape byte for byte (an older shim does not know ``-``)."""
        if self._chat_id:
            payload = {**(payload or {}), "chatId": self._chat_id}
        # ``-u agent`` and ``LANG=C.UTF-8`` as in ``agent_chat_input._docker_argv``:
        # without the right locale the container mangles multi-byte characters
        # in the prompt text.
        encoded = json.dumps(payload) if payload else ""
        stdin = op in _STDIN_OPS or len(encoded.encode("utf-8")) > _ARGV_PAYLOAD_MAX_BYTES
        argv = [
            "docker", "exec", *(["-i"] if stdin else []), "-e", "LANG=C.UTF-8", "-u", "agent",
            self._container,
            "python3", CTL_PATH, op,
        ]
        if stdin:
            return argv + ["--json", "-"], (encoded or "{}").encode("utf-8")
        if payload:
            argv += ["--json", encoded]
        return argv, None

    def _argv(self, op: str, payload: dict[str, Any] | None) -> list[str]:
        return self._request(op, payload)[0]

    async def _call(self, op: str, payload: dict[str, Any] | None = None) -> dict:
        argv, stdin = self._request(op, payload)
        if self._sealed:
            # The place's answer lands in its own volume: MC copies its
            # chat often while it is being talked to (ADR-110 7a).
            from app.services import sealed_chat_mirror

            sealed_chat_mirror.touch(self._slug)
        try:
            proc = await asyncio.create_subprocess_exec(
                *argv,
                stdin=asyncio.subprocess.PIPE if stdin is not None else None,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
            )
            stdout, stderr = await asyncio.wait_for(
                proc.communicate(stdin) if stdin is not None else proc.communicate(),
                _CTL_TIMEOUT_SECONDS,
            )
        except asyncio.TimeoutError as e:
            raise AcpChatUnreachableError(f"acp_chat_ctl {op}: timeout") from e
        except OSError as e:
            raise AcpChatUnreachableError(f"acp_chat_ctl {op}: {e}") from e

        if proc.returncode == _CTL_EXIT_UNREACHABLE:
            raise AcpChatUnreachableError(
                f"acp_chat_ctl {op}: socket unreachable in {self._container}"
            )

        if (
            proc.returncode == _CTL_EXIT_NOT_OK
            and not stdout.strip()
            and b"invalid choice" in stderr
        ):
            # Agent image older than the op: the old shim already rejects it
            # in argparse (exit 2, empty stdout, "invalid choice" on stderr).
            # That is an ANSWER ("I don't know that") and not a dead socket —
            # otherwise /new or a withdrawal would turn into a 502 instead of the
            # honest 409 (review #777).
            return {"ok": False, "error": "unknown_op", "detail": op}

        try:
            answer = json.loads(stdout.decode(errors="replace"))
        except ValueError:
            answer = None
        if not isinstance(answer, dict):
            # No parseable JSON means: the shim never got its turn
            # (container gone, file missing, docker error on stderr). That is
            # "no answer", not "answer no".
            raise AcpChatUnreachableError(
                f"acp_chat_ctl {op}: rc={proc.returncode} "
                f"stderr={stderr.decode(errors='replace')[:200]}"
            )
        if proc.returncode not in (0, _CTL_EXIT_NOT_OK):
            logger.warning(
                "acp chat: unerwarteter Exit-Code %s von acp_chat_ctl %s",
                proc.returncode, op,
            )
        return answer

    async def prompt(self, text: str, mode: str | None = None,
                     origin: str | None = None, context: str | None = None,
                     message_id: str | None = None, again: bool = False) -> dict:
        """``again``: a new attempt of a message that was lost."""
        return await self._call(
            "prompt", {**_prompt_payload(text, mode, origin, context, message_id), **({"again": True} if again else {})})

    async def new_session(self, mode: str | None = None,
                          request_id: str | None = None) -> dict:
        return await self._call("new_session", _new_session_payload(mode, request_id))

    async def queue_clear(self) -> dict:
        return await self._call("queue_clear")

    async def withdraw(self, message_id: str) -> dict:
        """Take ONE message back that waits, was lost or never arrived; the
        same id never runs afterwards. An image older than the op answers
        ``unknown_op`` (docs/specs/chat-over-acp.md has every answer)."""
        return await self._call("withdraw", {"messageId": message_id})

    async def delivery(self, message_id: str) -> dict:
        """What became of a message, without sending it again."""
        return await self._call("delivery", {"messageId": message_id})

    async def open_now(self) -> dict:
        """The next try to start the program comes now. ``nothing_to_open``
        when none is waited for."""
        return await self._call("open")

    async def cancel(self, take_back: bool | list[str] = False, turn: str | None = None, others: list[str] | None = None) -> dict:
        """See :func:`_cancel_op`."""
        return await self._call(*_cancel_op(take_back, turn, others))

    async def config(self, id: str, value: str) -> dict:
        return await self._call("config", {"id": id, "value": value})

    async def state(self) -> dict:
        return await self._call("state")

    async def answer(self, id: str, action: str, content: dict | None = None) -> dict:
        return await self._call("answer", _answer_payload(id, action, content))

    async def stop_for_switch(self) -> dict:
        """A chat switch with a running turn (S3 item C, ADR-105): the
        daemon stops it, closes its question cards (``expired_by_switch``)
        and holds the queue for the switch (it runs after the handoff turn;
        ``handedOver`` is only filled by an older daemon)."""
        return await self._call("stop_for_switch")

    async def switch(self, payload: dict[str, Any]) -> dict:
        """Moves a further chat to the session ``payload`` names
        (``acp_chat_chats.OmpChatDriver``); the outcome arrives on MC's
        switch result route."""
        return await self._call("switch", payload)


class HttpCtlTransport:
    """Control channel to the hermes-bridge on the host (``POST /chat/<op>``).

    ``transport`` is the test hook (``httpx.MockTransport``) — live it stays
    ``None`` and httpx uses its own."""

    def __init__(self, base_url: str | None = None, *, transport=None):
        self._base = (base_url or HERMES_BRIDGE_BASE_URL).rstrip("/")
        self._transport = transport

    async def _call(self, op: str, payload: dict[str, Any] | None = None) -> dict:
        url = f"{self._base}/chat/{op}"
        try:
            async with httpx.AsyncClient(
                timeout=_HTTP_TIMEOUT_SECONDS, transport=self._transport
            ) as client:
                response = await client.post(url, json=payload or {})
        except httpx.HTTPError as e:
            raise AcpChatUnreachableError(f"hermes bridge {op}: {e}") from e

        if response.status_code >= 500:
            # The bridge answers 502 when IT cannot reach the daemon —
            # the same state as exit 3 on the Docker path.
            raise AcpChatUnreachableError(
                f"hermes bridge {op}: HTTP {response.status_code}"
            )
        try:
            answer = response.json()
        except ValueError as e:
            raise AcpChatUnreachableError(f"hermes bridge {op}: no JSON") from e
        if not isinstance(answer, dict):
            raise AcpChatUnreachableError(f"hermes bridge {op}: no JSON object")
        return answer

    async def prompt(self, text: str, mode: str | None = None,
                     origin: str | None = None, context: str | None = None,
                     message_id: str | None = None, again: bool = False) -> dict:
        """``again``: a new attempt of a message that was lost."""
        return await self._call(
            "prompt", {**_prompt_payload(text, mode, origin, context, message_id), **({"again": True} if again else {})})

    async def new_session(self, mode: str | None = None,
                          request_id: str | None = None) -> dict:
        return await self._call("new_session", _new_session_payload(mode, request_id))

    async def queue_clear(self) -> dict:
        return await self._call("queue_clear")

    async def withdraw(self, message_id: str) -> dict:
        """Take ONE message back that waits, was lost or never arrived; the
        same id never runs afterwards. An image older than the op answers
        ``unknown_op`` (docs/specs/chat-over-acp.md has every answer)."""
        return await self._call("withdraw", {"messageId": message_id})

    async def delivery(self, message_id: str) -> dict:
        """What became of a message, without sending it again."""
        return await self._call("delivery", {"messageId": message_id})

    async def open_now(self) -> dict:
        """The next try to start the program comes now. ``nothing_to_open``
        when none is waited for."""
        return await self._call("open")

    async def cancel(self, take_back: bool | list[str] = False, turn: str | None = None, others: list[str] | None = None) -> dict:
        """See :func:`_cancel_op`."""
        return await self._call(*_cancel_op(take_back, turn, others))

    async def config(self, id: str, value: str) -> dict:
        return await self._call("config", {"id": id, "value": value})

    async def state(self) -> dict:
        return await self._call("state")

    async def answer(self, id: str, action: str, content: dict | None = None) -> dict:
        # The host bridge does not route ``answer`` (yet) — its chat daemon
        # never asks either (elicitation is off there).
        return await self._call("answer", _answer_payload(id, action, content))

    async def stop_for_switch(self) -> dict:
        # The host bridge holds no further chats — nothing to switch.
        return {"ok": False, "error": "switch_unsupported"}

    async def switch(self, payload: dict[str, Any]) -> dict:
        return {"ok": False, "error": "switch_unsupported"}


def transport_for(agent, chat_id: str | None = None) -> ChatTransport:
    """This agent's control channel. ``InputNotSupportedError`` for anyone
    who does not chat headless at all — the same exception and the same classifier
    (``_target_kind``) the keystroke paths use to choose their channels.

    ``chat_id``: a further chat of the agent (chats slice S2) — only the
    omp container daemon holds those; any other channel refuses it
    (``InputNotSupportedError``) instead of sending it to the agent's own
    chat.

    Import is function-local: ``agent_chat_input`` imports this module at
    module level, the other way round would be a cycle."""
    from app.services.agent_chat_input import InputNotSupportedError, _target_kind

    if getattr(agent, "place_id", None) is not None:
        from app.services.chat_place import place_transport

        return place_transport(agent, chat_id)
    kind = _target_kind(agent)
    if kind == "acp-docker":
        kw = sealed_kw(agent)
        return DockerCtlTransport(agent.slug, chat_id=chat_id, **kw) if chat_id else DockerCtlTransport(agent.slug, **kw)
    if chat_id:
        raise InputNotSupportedError()
    if kind == "acp-http":
        return HttpCtlTransport()
    raise InputNotSupportedError()


#: A place's state file is read up to this size (the daemon's is a few KB).
_PLACE_STATE_MAX_BYTES = 4 * 1024 * 1024


def read_acp_chat_state(agent) -> dict | None:
    """The chat daemon's state file, or ``None``.

    The daemon writes it next to the transcripts, into the folder of the
    working directory (``<sessions-root>/<encoded-cwd>/``). An agent
    can have several such folders (different cwds) — the newest file
    wins (``omp_chat.chat_state_file``).

    Blocking I/O; callers from the request path wrap it in
    ``asyncio.to_thread``. Never raises: a missing file is the NORMAL
    state as long as the daemon has not written yet — the capabilities
    answer that with empty lists and a reason, not with an
    error."""
    from app.services.omp_chat import chat_state_file, resolve_transcript_dir

    root = resolve_transcript_dir(agent)
    if root is None:
        return None

    # The same file that ``omp_chat.find_active_session`` reads as the pointer to the
    # chat session — one lookup rule, not two.
    newest = chat_state_file(root)
    if newest is None:
        return None
    try:
        if getattr(agent, "place_id", None) is not None:
            # What a place wrote is hostile to the host (ADR-121 §7): no link.
            from app.services.open_below import open_below

            with open_below(root, newest) as fh:
                raw = fh.read(_PLACE_STATE_MAX_BYTES + 1)
            if len(raw) > _PLACE_STATE_MAX_BYTES:
                return None
            parsed = json.loads(raw.decode("utf-8", errors="replace"))
        else:
            parsed = json.loads(newest.read_text(encoding="utf-8", errors="replace"))
    except (OSError, ValueError):
        logger.warning("acp chat: Zustandsdatei unlesbar: %s", newest, exc_info=True)
        return None
    return parsed if isinstance(parsed, dict) else None


def read_further_chat_state(agent, chat_id: str) -> dict | None:
    """The state file of ONE further chat of this agent (chats slice S2),
    or ``None``. The daemon mirrors each pinned chat's session into its own
    ``acp-chat-state.json`` (``docker/omp-bridge/acp_chat_pool.py``), next
    to that chat's files — never into the agent's own state file, which
    :func:`read_acp_chat_state` reads. A chat whose session never opened
    has none yet. Blocking I/O; never raises. A chat's own place has no
    further chats."""
    from app.services.omp_chat import further_chat_state_file, resolve_transcript_dir

    if getattr(agent, "place_id", None) is not None:
        return None
    root = resolve_transcript_dir(agent)
    if root is None:
        return None
    path = further_chat_state_file(root, chat_id)
    if path is None:
        return None
    try:
        parsed = json.loads(path.read_text(encoding="utf-8", errors="replace"))
    except (OSError, ValueError):
        logger.warning("acp chat: chat state file unreadable: %s", path, exc_info=True)
        return None
    return parsed if isinstance(parsed, dict) else None


#: The omp bridge's task phase file (docker/omp-bridge/bridge.py::
#: TaskStateFile), at the ROOT of the sessions tree (task runs use many cwds).
_TASK_STATE_FILENAME = "acp-task-state.json"
#: The bridge's heartbeater re-stamps the file every ~30 s while a run lasts;
#: older than this = the bridge died mid-run, the phase no longer holds.
_TASK_STATE_MAX_AGE_S = 120.0
#: Clock skew between the agent container and the backend we still accept.
_TASK_STATE_MAX_SKEW_S = 60.0


def _read_acp_task_state(agent) -> dict | None:
    """The bridge's task-state record (``acp-task-state.json``) when it is
    live: phase ``working``/``delivered`` and a fresh ``updatedAt``. None
    for idle and for a missing, garbled, stale or future-dated file. Never
    raises."""
    from datetime import datetime, timezone

    from app.services.omp_chat import resolve_transcript_dir

    root = resolve_transcript_dir(agent)
    if root is None:
        return None
    try:
        data = json.loads((root / _TASK_STATE_FILENAME).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if not isinstance(data, dict):
        return None
    if data.get("phase") not in ("working", "delivered"):
        return None
    try:
        stamp = datetime.fromisoformat(str(data.get("updatedAt")).replace("Z", "+00:00"))
    except (TypeError, ValueError):
        return None
    if stamp.tzinfo is None:
        stamp = stamp.replace(tzinfo=timezone.utc)
    age = (datetime.now(timezone.utc) - stamp).total_seconds()
    if age > _TASK_STATE_MAX_AGE_S or age < -_TASK_STATE_MAX_SKEW_S:
        return None
    return data


def read_acp_task_phase(agent) -> str | None:
    """``"working"`` / ``"delivered"`` / ``None`` — what the agent's TASK
    channel does right now (follow-up to ADR-097: while a task ran, the chat
    said "Ready", because only the chat daemon's ``busy`` was read; a task
    runs through the bridge's own ACP client). None for idle and for a
    missing, garbled, stale or future-dated file. Never raises."""
    data = _read_acp_task_state(agent)
    return data["phase"] if data is not None else None


def read_acp_task_run_id(agent) -> str | None:
    """The id of the task the agent's live run works on, from the same
    record — or None (no live run, no record, not an ACP agent).

    A worker's ``current_task_id`` is never set for a review card, so it
    cannot tell WHICH delivered review a busy reviewer works. "Stop run" on
    review card B used to stop run A (round-4 K5, r1 N2); the task card asks
    this instead. Never raises."""
    data = _read_acp_task_state(agent)
    if data is None:
        return None
    task_id = data.get("taskId")
    return str(task_id) if isinstance(task_id, str) and task_id else None


def read_acp_turn_status(
    agent, *, with_questions: bool = False, with_task: bool = False,
) -> str | None:
    """``"working"`` / ``"idle"`` / ``None`` — the turn state of a
    headless ACP agent, straight from ``busy`` in ``read_acp_chat_state``.

    ``None`` means "no fresh state known" (file missing/broken,
    ``busy`` missing or not a bool) — the caller (``transcript_chat.
    ChatTailerManager._compute_pane_state``) then falls back to the
    mtime heuristic, just like the paneless Boss/host branch.

    This is the ONLY turn-state source an ACP agent has: no
    TUI pane to probe. Under ``OMP_DRIVER=acp`` window 0 no longer runs
    an interactive TUI, only a static banner line
    (``docker/omp-bridge/entrypoint.sh``) — against it EVERY
    TUI pane parser (``pane_state.parse_pane_state``, ``omp_chat.
    parse_pane_state``) classified the session as permanently ``unknown``. That was the
    operator finding 02.10.2026: an omp/ACP agent answered normally in the chat, the
    status line still showed "Status unknown — check the
    terminal" above the composer the whole time."""
    state = read_acp_chat_state(agent)
    # with_task (opt-in, the chat's status line): a task runs through the
    # bridge's own ACP client, not the chat daemon. Its phase file says
    # "working" (the model answered -> "task_working", NOT "working": the
    # chat itself is free, so no Stop button and no "queued" echo) or
    # "delivered" (picked up, the model has not answered ->
    # "waiting_model"). A busy CHAT turn still wins.
    if with_task:
        chat_busy = isinstance(state, dict) and state.get("busy") is True
        task_phase = None if chat_busy else read_acp_task_phase(agent)
        if task_phase is not None:
            return "task_working" if task_phase == "working" else "waiting_model"
    if state is None:
        return None
    busy = state.get("busy")
    if not isinstance(busy, bool):
        return None
    if busy and with_questions and state.get("elicitations"):
        # P3: the turn waits on the OPERATOR (an open question card), not
        # on the model — the chat's status line must say so, not "Thinking"
        # (live 13.10.2026). Opt-in: other callers (voice stop) keep the
        # plain working/idle answer.
        return "waiting_input"
    return "working" if busy else "idle"


#: How long the chat's model facts (a card waiting in the inbox, does the
#: model answer) are kept per agent. The tailer probes every ~2 s per open
#: chat; the readiness itself is cached in Redis for 15 s anyway.
_MODEL_WAIT_CACHE_S = 10.0
_model_wait_cache: dict[str, tuple[float, bool, bool]] = {}


async def _model_wait_facts(agent) -> tuple[bool, bool]:
    """(an assigned card waits in the agent's inbox, the agent's model
    answers). The card is one the poll would deliver by itself
    (``run_control`` empty, same filter as the poll claim); the readiness
    is the poll's own gate (``runtime_ready_for_agent``, local runtimes
    included, cached, fail-open) as a read: no timeline note."""
    from sqlmodel import select

    import app.database
    from app.models.task import Task
    from app.services.runtime_readiness import runtime_ready_for_agent

    async with app.database.async_session_maker() as session:
        card = (
            await session.exec(
                select(Task.id).where(
                    Task.assigned_agent_id == agent.id,
                    Task.status == "inbox",
                    Task.run_control.is_(None),
                ).limit(1)
            )
        ).first()
        # Pool hygiene: the gate awaits Redis and maybe an HTTP probe —
        # release the read transaction first (nothing uncommitted).
        await session.commit()
        ready, _reason = await runtime_ready_for_agent(
            agent, session, include_local=True, notify=False,
        )
    return card is not None, bool(ready)


async def refine_status_by_model(agent, status: str | None) -> str | None:
    """The chat's status, corrected by what MC knows about the agent's MODEL
    (review Z2/Z5 of the ADR-097 follow-up, 20.10.2026). The bridge's phase
    file is not the whole truth:

    * ``idle`` while an assigned card waits in the inbox and the model does
      not answer -> ``waiting_model``. omp gave up on the dead endpoint,
      MC's ACK ladder returned the card for the model and the poll gate
      holds it — the chat said "Ready", the task card "waiting for the
      model" (the 19.10. case: box off).
    * ``task_working`` while the model does not answer -> ``waiting_model``.
      The engine died after the claim (task 43788774): omp retries for
      minutes and the phase stays "working".

    Every other status passes through (a busy chat turn, a question, an
    unknown state). An agent without a runtime has nothing to wait for and
    costs no read. Cached per agent (``_MODEL_WAIT_CACHE_S``); any error
    keeps ``status`` — a broken read never invents a state."""
    if status not in ("idle", "task_working"):
        return status
    if not getattr(agent, "runtime_id", None):
        return status
    key = str(getattr(agent, "id", ""))
    now = time.monotonic()
    hit = _model_wait_cache.get(key)
    if hit is not None and now - hit[0] < _MODEL_WAIT_CACHE_S:
        waiting_card, ready = hit[1], hit[2]
    else:
        try:
            waiting_card, ready = await _model_wait_facts(agent)
        except Exception as e:  # noqa: BLE001 — never break the status line
            logger.debug("chat model facts skipped for %s: %s", key, e)
            return status
        if len(_model_wait_cache) > 512:
            _model_wait_cache.clear()
        _model_wait_cache[key] = (now, waiting_card, ready)
    if ready:
        return status
    if status == "task_working" or waiting_card:
        return "waiting_model"
    return status
