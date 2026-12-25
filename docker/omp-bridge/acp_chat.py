#!/usr/bin/env python3
"""
acp_chat.py — long-lived chat daemon for the OMP_DRIVER=acp path.

WHY: tasks already run over ACP (`bridge.run_acp_once`, one process per
attempt), but the Sessions chat still typed into the native TUI in tmux
window 0 — two brains, and every composer control (effort chip, /model, Stop)
was a key press against a console an ACP agent should not need. This daemon
gives the chat its OWN long-lived ACP session: one `omp acp` child, ONE ACP
session that survives restarts via `session/load`, one turn at a time.

Two things ACP itself does not give the chat, so the daemon does them:

- a follow-up QUEUE: `prompt` with `mode: "queue"` holds a message sent while
  a reply runs and delivers it when that turn ends (FIFO, `queue_clear` takes
  the held ones back). omp has no steer over ACP — a second `session/prompt`
  mid-turn CANCELS the running turn (omp `AcpAgent.prompt`, 18.1.10, re-checked
  in the 18.10.1 source) — so the
  daemon never forwards one early. Steering needs omp's RPC mode (`steer`).
- `new_session` for `/new` and `/clear`: omp does not advertise either over
  ACP, so typed as text they only reached the model. A fresh `session/new`
  with its own transcript file is what a real reset looks like.

Spec: docs/specs/chat-over-acp.md. Contract in one picture:

    acp_chat_ctl.py <op>  ──unix socket──►  ChatSocketServer
                                                 │
                                                 ▼
                                            ChatSession
                                              │      │
                          transcript *.jsonl ◄┘      └─► previews/*.jsonl
                          (what the backend chat reader tails — both under
                          `<session folder>/.mc/`, where omp never looks)

Everything the operator must SEE is a transcript line, written through the
SAME mapper the task path uses (`acp_chat_events.ACPEventMapper`): the user
turn, the streamed preview, one assistant text line per text segment (the
turn's last one with stop reason + usage) — and failures
as `chat_error` lines, because an error only the log knows about is an error
the operator debugs blind.

Run: `python3 acp_chat.py --serve [--socket PATH]` (tmux window 3).
"""
from __future__ import annotations

import argparse
import contextlib
import errno
import functools
import json
import logging
import os
import random
import re
import signal
import socket
import socketserver
import sys
import threading
import time
import uuid
from pathlib import Path
from typing import Any, Callable, Collection, Iterator, Mapping, Optional, Union

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import acp_chat_delivery  # noqa: E402
import acp_chat_events  # noqa: E402
import acp_chat_journal  # noqa: E402
import acp_chat_title  # noqa: E402
import acp_client  # noqa: E402
import acp_journal_mapper  # noqa: E402
import acp_model  # noqa: E402
import chat_journal  # noqa: E402
import chat_session_lock  # noqa: E402
import model_alias  # noqa: E402
import model_errors  # noqa: E402
import sink_migration  # noqa: E402

logger = logging.getLogger("acp_chat")

#: Provider/quota failures worth their own code — the operator's fix is a key
#: or a budget, not a retry, so the chat must say so instead of "rpc_error".
_PROVIDER_ERROR_RE = re.compile(
    r"\b(401|403|429)\b|unauthor|forbidden|quota|insufficient|rate.?limit|credit",
    re.IGNORECASE,
)

#: Preview flush pace: ``acp_chat_events.PREVIEW_INTERVAL_S`` /
#: ``preview_flush_due``, shared with bridge.run_acp_once — one line per
#: chunk is pointless I/O for a replace-me slot.

_STATE_VERSION = 1
#: `ChatSession._ids_since` before anybody has looked at the state mirror.
_NOT_LOOKED = "?"

#: Session updates that only change the daemon's STATE (mirrored into
#: acp-chat-state.json), never a chat line of their own. While omp replays a
#: loaded session they are the only updates applied (`_muted_replay`).
_STATE_UPDATES = frozenset({
    "config_option_update", "available_commands_update",
    "current_mode_update", "session_info_update",
})

#: `prompt`/`new_session` modes. `now` refuses while a turn runs — the
#: contract of the machine callers (bridge wake-ups retry on their own poll).
#: `queue` holds the job and runs it when the running turn ends — the chat.
MODE_NOW = "now"
MODE_QUEUE = "queue"
_MODES = (MODE_NOW, MODE_QUEUE)

#: Held jobs at most. A cap the operator never meets by typing, but a stuck
#: turn plus a retrying caller must not grow the queue without bound.
MAX_QUEUE = 20
#: The state mirror shows a held message's text up to this length.
_QUEUE_PREVIEW_CHARS = 2000
#: How much of omp's own session file the end of a turn reads at most
#: (S1-R6): one turn's lines, written moments ago.
_OMP_TURN_READ_BYTES = 2 * 1024 * 1024
#: The longest text a card offers to send again (`data.retryText`, the
#: backend's `_RETRY_TEXT_MAX_CHARS`). A longer one is left out — never cut:
#: "Send again" must send exactly what the operator wrote (S1-R5, F3).
RETRY_TEXT_MAX_CHARS = 8000

#: The card when a daemon restart cut a running reply off (S1-R5). Nothing
#: is ever sent again on its own; the card offers the text instead.
TURN_INTERRUPTED = "turn_interrupted"
_TURN_INTERRUPTED_TEXT = (
    "The chat restarted while a reply was running — nothing was resent "
    "automatically."
)
#: The same card for a turn the operator did not write (or nobody knows who
#: did): no claim about resending — hermes-bridge delivers a task again on
#: its own after a restart.
_TURN_INTERRUPTED_NEUTRAL_TEXT = "The chat restarted while a reply was running."

#: The card when the model's endpoint does not answer (S1-R6): omp gave up
#: and its error line is the turn's only "answer". The chat itself is at
#: rest again — there is no "waiting for the model" chat state; the card
#: says it. Like `turn_interrupted`, the promise about the message only for
#: the operator's own text, which the card then offers to send again.
MODEL_UNREACHABLE = model_errors.MODEL_UNREACHABLE
_MODEL_UNREACHABLE_TEXT = (
    "The model is not answering — check the Runtimes page. "
    "Your message is not lost."
)
_MODEL_UNREACHABLE_NEUTRAL_TEXT = "The model is not answering — check the Runtimes page."

#: omp asks the model again by itself, for minutes.
MODEL_BUSY, MODEL_RETRY = "model_busy", "model_retry"
_MODEL_BUSY_TEXT = "The model was busy and was asked again. That can take minutes."
_MODEL_RETRY_TEXT = "The model did not answer properly and was asked again. That can take minutes."

#: The chat copy could not be written for so long that lines had to be given
#: up. Only there: the journal says it with a gap of its own.
COPY_INCOMPLETE = "copy_incomplete"
_COPY_INCOMPLETE_TEXT = "Part of this conversation could not be saved here."

#: Stop and background work. `session/cancel` ends the turn, but a sub-agent
#: the turn started is a background job of omp and works on without a single
#: event (measured, omp 18.14.2). `/jobs kill all` ends the session's jobs and,
#: through them, the sub-agents THEY started; `/jobs` then counts what still
#: runs over the whole tree ("Running: 0"). Both are commands omp runs itself
#: (about 1 ms, no model call, nothing in its history). omp counts a job as
#: ended when it has told it to stop: a process that ignores the signal lives
#: about one second longer until omp kills it.
_JOBS_RUNNING_RE = re.compile(r"^Running: (\d+)$", re.MULTILINE)
_JOBS_NONE = "No background jobs running."
#: How long one of the two commands may take, and how long the count may stay
#: above zero, before the agent's process is ended instead.
STOP_COMMAND_TIMEOUT_SECONDS = 5.0
STOP_SETTLE_SECONDS = 5.0
#: How long the agent may take to answer Stop itself. Measured, omp 18.14.2:
#: milliseconds in a command that ignores every signal, one that floods, an
#: endless loop, helpers, a compaction, a long chat and with a model that says
#: nothing; 0.4 s with a seventh of a processor. So one that does not answer
#: hangs, and one that is only slow does answer.
STOP_ANSWER_S = 5.0
#: No process can be made now, which says nothing about the program.
_MACHINE_FULL = (errno.EAGAIN, errno.ENOMEM, errno.EMFILE, errno.ENFILE)
#: While messages wait because no session opens, the daemon tries it again by
#: itself after these pauses, eleven minutes in all. Then it says so and stops.
OPEN_AGAIN_S = (15.0, 30.0, 60.0, 120.0, 210.0, 240.0)
#: Somebody can ask for the next try (`open`): it comes at once, but not sooner
#: than this after the last one began. Those tries are not counted.
ASKED_AGAIN_S = 5.0


def open_again_in(tries: int) -> float:
    """The next pause, with some chance: the chats of an agent lose its
    program together, and must not start it at the same moment."""
    return OPEN_AGAIN_S[tries] * random.uniform(0.9, 1.1)


#: A further chat was given up before it ever opened.
CHAT_OPEN_FAILED = "chat_open_failed"
#: The notice for that.
STILL_CLOSED = "still_closed"
_STILL_CLOSED_TEXT = (
    "The agent's program could not be started for eleven minutes. What waits is "
    "sent when you write the next message."
)
_STOP_POLL_SECONDS = 0.05
#: `lastStop.via` in the state: how the background work was ended.
STOP_VIA_JOBS = "jobs"
STOP_VIA_PROCESS = "process"
#: The notice when the agent did not answer to Stop and its process was ended.
AGENT_ENDED_BY_STOP = "agent_ended_by_stop"
#: The notice when the agent's own file of the conversation has lost its end.
MEMORY_CUT = "memory_cut"
_MEMORY_CUT_TEXT = (
    "The agent's own record of this conversation is damaged: its last part is "
    "missing. The chat still shows everything, but the agent may not know all of it."
)
_AGENT_ENDED_TEXT = (
    "The agent did not answer to Stop. Its process was ended, and with it the "
    "programs it had started, also in the background, as far as they can be "
    "found. The conversation goes on with a new one."
)
#: The card when it could not be confirmed. Only a confirmed stop ends the
#: turn as `aborted` in the transcript.
STOP_INCOMPLETE = "stop_incomplete"
_STOP_INCOMPLETE_TEXT = (
    "The reply ended, but it could not be confirmed that all background work "
    "stopped. It may still change files. Restart the agent to be sure."
)

#: Who wrote a prompt (`prompt(..., origin=)`, the control protocol's
#: `origin` field). ORIGIN_OPERATOR: the operator's own message (the
#: composer) — the only text a card ever offers to send again. "task" /
#: "nudge": Mission Control wrote it (the names of the task path,
#: `ACPEventMapper.map_user_prompt`); the chat line is then an MC event, not
#: an operator bubble. Anything else, or nothing (an older caller,
#: hermes-bridge's dispatch): unknown — shown as before, never offered
#: again. Fail-closed: a caller that forgets to say who wrote it costs a
#: button, never a second run of a task.
ORIGIN_OPERATOR = "operator"
#: The first prompt of a chat switch (S3 item C, ADR-105): Mission Control
#: wrote it ("Continue." or what the switch names), the handoff package rides
#: in its `context`. An MC event in the chat, never an operator bubble.
ORIGIN_HANDOFF = "handoff"
_MC_ORIGINS = ("task", "nudge", ORIGIN_HANDOFF)
#: A busy refusal of these writes no card — only for a caller that keeps the
#: prompt pending and retries on its own: the omp bridge's wake-up
#: ("nudge", re-sent on every poll until delivered). "task" is NOT here: no
#: caller sends it to the chat daemon today, and one that did without a
#: retry would lose the prompt without a trace — so it gets the card.
_QUIET_BUSY_ORIGINS = ("nudge",)
#: Run context (round-1 user test t1, MUST-1, 22.10.2026): the backend may
#: send a block saying what this agent's own task RUN is doing — the run is
#: another session; asked "how far are you?" the chat once did the whole task
#: a second time. The model gets the block in front of the operator's text;
#: the chat transcript (the operator's bubble) never does. Capped so a broken
#: caller cannot blow up a turn.
CONTEXT_MAX_CHARS = 8000
#: The handoff package of a chat switch (S3 item C, ADR-105) travels the same
#: way (`context`, model only), but it is MC's whole budget for the new model
#: (up to 32k tokens ~ 128k chars): its own, larger cap. The run context
#: above keeps 8 000. Env OMP_ACP_CONTEXT_MAX_CHARS_HANDOFF overrides it —
#: measurement M2 of the S3 plan (does omp take a context above 8 000
#: characters?) is still open, so the number must be changeable without a
#: new image.
CONTEXT_MAX_CHARS_HANDOFF = 160_000
#: The text of a switch's first prompt when the switch names none. Env
#: OMP_ACP_HANDOFF_TEXT overrides it; set to an empty value it sends the
#: package alone (M2: whether omp accepts an empty text is not measured).
HANDOFF_TEXT = "Continue."
#: A question card closed because its chat switched pair: `status` stays
#: `expired` (what every reader of the card knows), `reason` says why.
EXPIRED_BY_SWITCH = "expired_by_switch"

#: The chat's `omp acp` child is marked as the chat (backend
#: app/services/chat_session_guard.py): the `mc` CLI sends MC_SESSION_ROLE as
#: `X-MC-Session-Role`, and the server refuses every write to the run state
#: of the agent's own task from it. It also gets its OWN task-context file:
#: the bridge writes the run's TASK_ID / attempt id to /tmp/mc-context.env,
#: and the CLI lets that file win over the env — the chat would otherwise
#: act with the run's identity. The run ids of the boot env go too.
CHAT_SESSION_ROLE = "chat"
CHAT_CONTEXT_ENV_PATH = "/tmp/mc-chat-context.env"
_RUN_CONTEXT_KEYS = ("TASK_ID", "BOARD_ID", "X_DISPATCH_ATTEMPT_ID")

#: What omp answers to a prompt while it works by itself (measured, 18.14.2:
#: a helper finished after the reply). Nothing of the prompt was taken.
_ALREADY_WORKING = "Agent is already processing"
_RETRY_BUSY_S = 0.5
#: After a time limit: how long to wait for the agent's last words.
_LAST_WORDS_S = 5.0

#: The card when another process has the session open, and how often this one
#: asks again. Until then it sends nothing and writes nothing they share.
SESSION_HELD = "session_held"

#: How long a new process may take to take the conversation over when the
#: runtime's model changed (with the journal), start included. The old one is
#: stopped meanwhile, so the chat stands still.
MODEL_CHANGE_S = 30.0
MODEL_CHANGE_FAILED = "model_change_failed"
MODEL_CHANGE_TIMEOUT = "model_change_timeout"
_MOVE_STOPPED = "stopped"
_SESSION_HELD_TEXT = (
    "Another process has this conversation open, so nothing is sent from here. "
    "The chat goes on by itself as soon as that one has ended."
)
RETRY_HELD_S = 5.0

#: How long the end of a turn waits for the harness's id of its last message
#: (it is there within milliseconds, or the extension is not).
NATIVE_ID_WAIT_S = 0.3

_STATE_FILENAME = "acp-chat-state.json"
_PERSIST_FILENAME = "acp-chat.json"
_DEFAULT_SOCKET_NAME = "acp-chat.sock"

#: omp (since 18.6.3) refuses `session/load` under ACP when the session's
#: last model is not in models.yml — no fallback without a UI (omp 18.10.1:
#: `throw new Error(`Could not restore model ${provider/id}`)`). Every model
#: switch makes the open conversation unloadable after a restart (ADR-086;
#: P4 decides the fix). The model is the first word after the sentence.
_MODEL_MISSING_RE = re.compile(r"Could not restore model\b[ \t]*(?P<model>[^\s()\"'`,;]*)")

#: Where `start()` found the session to resume (`_read_persisted`).
RESUME_POINTER = "pointer"
RESUME_STATE = "state"
RESUME_NONE = "none"

#: The `chat_notice` when nothing names the open conversation but the tree
#: holds an earlier chat (frontend: chat.notice.chat_started_fresh).
CHAT_STARTED_FRESH = "chat_started_fresh"
_CHAT_STARTED_FRESH_TEXT = (
    "The chat could not tell which conversation was open — a new one "
    "started. Earlier conversations are kept."
)

#: The `chat_notice` on top of a conversation the daemon opened IN PLACE of
#: another one (incident 21.10.2026: a `new_session` job left the operator
#: an empty chat and nothing said why). Frontend: chat.notice.new_conversation
#: ("New conversation started · 17:07 · the previous one is saved").
#: `previous`/`current` are the two session ids — the slot the later "show
#: previous" link (P4) reads —, `via` says how (VIA_*), `reason` why a resume
#: failed, `requestId` which request of MC's backend asked (none: not MC).
#: `kept` says whether the previous conversation's copy is on disk: only then
#: does the card promise that it is saved — but it comes either way, no reset
#: is silent.
NEW_CONVERSATION = "new_conversation"
_NEW_CONVERSATION_TEXT = "New conversation started — the previous one is saved."
_NEW_CONVERSATION_NOT_KEPT_TEXT = "New conversation started."
#: `via` of a reset (card and the state mirror's `resets`): the control op
#: (`/new`, `/clear`), a daemon start that could not resume (daemon restart,
#: container recreate), a respawned omp child that could not resume.
VIA_NEW_SESSION = "new_session"
VIA_START = "start"
VIA_CHILD_RESTART = "child_restart"
_VIAS = (VIA_NEW_SESSION, VIA_START, VIA_CHILD_RESTART)
#: What became of a reset (`resets[].outcome`): a new conversation began;
#: omp refused `session/new` (the current one goes on); a held `/new` was
#: taken back (`queue_clear`); a restart dropped it before it ran.
RESET_DONE = "done"
RESET_FAILED = "failed"
RESET_WITHDRAWN = "withdrawn"
RESET_LOST = "lost"
_RESET_OUTCOMES = (RESET_DONE, RESET_FAILED, RESET_WITHDRAWN, RESET_LOST)
#: How many resets the state mirror keeps (`resets`, newest last). The
#: backend reads them into activity events every few seconds; a burst
#: larger than this between two reads loses the oldest from the mirror.
RESET_HISTORY_MAX = 20
#: Shapes the daemon accepts for what it keeps about a reset. The request id
#: comes from whoever reaches the socket, the history from a file on the
#: agent's own mount: anything else is dropped, never stored.
_REQUEST_ID_RE = re.compile(r"[A-Za-z0-9_-]{1,64}")
_RESET_ID_RE = re.compile(r"[A-Za-z0-9_-]{1,32}")
_SESSION_ID_RE = re.compile(r"[A-Za-z0-9._:-]{1,128}")
_REASON_RE = re.compile(r"[a-z_]{1,40}")
_AT_RE = re.compile(r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z")


def _now_iso() -> str:
    return _iso_in(0)


def _iso_in(seconds: float) -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(time.time() + seconds))


def default_socket_path() -> str:
    """`$OMP_ACP_CHAT_SOCKET` when set (a sealed place keeps it on its /tmp
    tmpfs, so no socket file outlives the container — the seal check refuses
    socket files at start); otherwise `$OMP_HOME/acp-chat.sock`, with the
    image's OMP_HOME as fallback."""
    explicit = os.environ.get("OMP_ACP_CHAT_SOCKET", "").strip()
    if explicit:
        return explicit
    home = os.environ.get("OMP_HOME") or "/home/agent/.omp"
    return os.path.join(home, _DEFAULT_SOCKET_NAME)


def default_cwd() -> str:
    """The ACP working directory — the same one the task path pins, so chat
    and tasks land in ONE sessions folder (see acp_chat_events.session_dir)."""
    return (
        os.environ.get("OMP_ACP_CWD")
        or os.environ.get("OMP_DEFAULT_CWD")
        or "/workspace"
    )


class SessionNotOpened(acp_client.ACPError):
    """Two processes broke off over the session, and none has refused it:
    that says nothing about the conversation, and it is never replaced."""


class SessionLoadRefused(Exception):
    """`session/load` of a session that must not be replaced failed — no
    `session/new` ran (`ChatSession._may_replace_unloadable`)."""

    def __init__(self, session_id: str, detail: str, text: str, data: Optional[dict] = None):
        super().__init__(f"{session_id}: {detail}")
        self.session_id = session_id
        self.detail = detail
        self.text = text
        self.data = dict(data or {})


#: The mode in which the agent is asked to plan: omp blocks its file tools and
#: its helpers get reading tools only. `bash` and `eval` still run (18.14.2).
PLAN_MODE = "plan"
#: So long the agent may take to say its mode when its answer does not.
MODE_WORD_S = 2.0
MODE_NOT_SET = "mode_not_set"
_MODE_NOT_SET_TEXT = ("Plan mode was on in this chat and could not be switched on again, so the message was "
                      "not given to the agent. Send it again, or switch plan mode off.")


class ModeNotSet(acp_client.ACPError):
    """The message does not go in: the agent would act."""


class ChatSession:
    """One long-lived ACP chat session: prompts in, transcript lines out.

    `client_factory` is injected so tests drive an in-memory fake; production
    passes a factory building an `acp_client.ACPClient`. Thread-safe: the
    socket server calls prompt/cancel/config from connection threads while a
    turn runs in the worker thread.
    """

    def __init__(
        self,
        client_factory: Callable[[], Any],
        cwd: str,
        state_dir: Path | str,
        sessions_dir: Path | str,
        *,
        driver: str = "omp",
        permission_policy: Optional[str] = None,
        prompt_timeout: float = 3600.0,
        task_id: str = "",
        model: Optional[str] = None,
        model_resolver: Optional[Callable[[], Optional[str]]] = None,
        elicitation: bool = False,
        models_dir: Optional[Path | str] = None,
        jobs_command: Optional[str] = None,
        journal: bool = False,
        chat_id: Optional[str] = None,
        title_omp: Optional[acp_chat_title.OmpTitle] = None,
    ):
        self._client_factory = client_factory
        # How to ask omp for a short title of this chat (acp_chat_title).
        # None (tests, Hermes): the chat is never named by omp.
        self._title_omp = title_omp
        # (session id, first message, beginning of its answer): what the title is made from.
        self._title_pair: Optional[tuple[str, str, str]] = None
        # The tries of the conversation `sid`: when each started and when one
        # last ended by itself (wall-clock seconds); kept in the mirror.
        self._title_tried: Optional[dict] = None
        # The session whose title this daemon made (or restored): it gives way in another session.
        self._title_made_for: Optional[str] = None
        self._title_now: Callable[[], float] = time.time
        acp_chat_title.MAKER.register(self)
        # omp's profile folder (models.yml + model-aliases). Set: a load that
        # fails on a gone MC model is healed (`_heal_gone_model`) and aliases
        # are never offered. None (tests, Hermes): neither — today's way.
        self._models_dir = Path(models_dir) if models_dir is not None else None
        # The agent's own command that lists and ends its background jobs
        # (`_settle_stop`). None (tests, Hermes): it has none we know of, and
        # Stop is `session/cancel` alone.
        self._jobs_command = jobs_command
        self._cwd = str(cwd)
        # The fully-qualified `<provider>/<model>` every session is pinned
        # to right after session/new AND session/load (see _pin_model).
        # None = the agent binary picks (Hermes: `hermes acp` has its own
        # model config, there is nothing to pin).
        self._model = (model or "").strip() or None
        # Re-reads the selector at pin time (acp_model.current_selector in
        # production): a runtime switch re-renders omp.env inside the running
        # container, and this daemon lives for days — the selector of its
        # boot environment goes stale (incident 19.10.2026). None = only the
        # fixed `model` above (tests, Hermes).
        self._model_resolver = model_resolver
        # The selector the resolver named at the last pin (or the last
        # attempt to follow it). A turn compares the resolver against it:
        # a different value = the runtime moved on while this session was
        # open (`_follow_runtime_model`). None until the first pin.
        self._followed: Optional[str] = None
        self._state_dir = Path(state_dir)
        self._sessions_dir = Path(sessions_dir)
        self._driver = driver
        self._permission_policy = permission_policy or os.environ.get(
            "OMP_ACP_PERMISSIONS", "ask"
        )
        self._prompt_timeout = prompt_timeout
        self._task_id = task_id
        # P3: ask the operator (question cards, plan approval). Opt-in per
        # daemon: the omp container chat turns it on (build_session); the
        # host-side chat bridge has no `answer` route yet and stays off.
        self._elicitation_enabled = bool(elicitation)

        self._client: Any = None
        self._session_id: Optional[str] = None
        # Where the last `_connect` found the session it tried to resume:
        # RESUME_POINTER / RESUME_STATE / RESUME_NONE ("restart" after a
        # crash of the omp child). Logged; the live check after a deploy
        # reads it from the log.
        self._resume_source = RESUME_NONE
        self._mapper = acp_chat_events.ACPEventMapper()
        # Entry ids are the tailer's dedup key. A fresh mapper starts at
        # seq=0, so a restarted daemon appending to the SAME transcript file
        # would re-issue acp00001… and the backend's seen-set would swallow
        # the new lines. A random start offset makes a collision across
        # restarts practically impossible.
        self._mapper.seq = random.randrange(1 << 28)
        # ACP names no tool; omp's own file of this session does (P3).
        self._mapper.tool_name_resolver = self._resolve_tool_name
        self._sink: Optional[acp_chat_events.ChatEventSink] = None
        self._preview: Optional[acp_chat_events.PreviewEventSink] = None

        self._lock = threading.RLock()
        self._idle = threading.Event()
        self._idle.set()
        self._busy = False
        # Set by `cancel` while a turn runs: when that job ends, the queue
        # does not move on (see `_work`). Stop ends the run, not only the
        # turn — live 13.12.2026 a queued message started 3 ms after the
        # cancelled turn and ran on for minutes, so Stop looked ignored.
        self._stop_requested = False
        # Something was typed after it that lets the queue go on: `/new`, or a
        # message that came when the stop was over (`_stop_is_over`).
        self._goes_on = self._stop_is_over = False
        #: Messages a Stop has ended that are still on their way here: id ->
        #: when it was pressed, and what becomes of it (`ended_on_its_way`).
        self._ended_ahead: dict[str, tuple[float, str]] = {}
        #: Jobs of the queue that a Stop holds. Only what came after it sets
        #: the queue going, never another Stop.
        self._held_jobs: set[str] = set()
        #: The turn that runs is a word of MC beside what a Stop holds.
        self._beside = False
        #: What waits waits because of a Stop, and not only for an outage's end.
        self._held_by_stop = False
        #: When a session last failed to open, and how often MC's words have
        #: tried it since somebody wrote (`_probe_locked`).
        self._shut_at: Optional[float] = None
        self._probes = 0
        # The agent does not answer to Stop: who ends its process, and what
        # came of it (`_watch_stop`).
        self._hung: Optional[dict] = None
        self._watched: Any = None
        # A session the worker is opening: the process it tries, and whether
        # Stop ended that (`_opens`).
        self._opening: Optional[dict] = None
        self._asked = 0  # a message, or a setting before it, waits for the agent
        self._asked_new = False  # it is a new session
        # True once the running job's Stop has ended the background work too
        # (or has failed to), and while it is at it: a second press must not
        # cancel the command that does it.
        self._stop_settled = False
        # The last Stop as the state shows it: {"turn", "outcome": "stopped" |
        # "incomplete", "via", "detail"?, "at"}.
        self._last_stop: Optional[dict] = None
        # Collects the reply of a command the DAEMON sent (`_ask_quietly`);
        # while it is a list, nothing of the wire reaches the chat.
        self._quiet_reply: Optional[list[str]] = None
        self._turn = 0
        self._config_options: list[dict] = []
        # Counts every option list the agent hands over on its own (session
        # result, config_option_update). config() compares it across its
        # request: a push that arrived meanwhile beats the reply.
        self._config_pushes = 0
        # One config request at a time, request AND apply: replies are not
        # ordered against each other, only against pushes. Never held by the
        # ACP reader thread (it only takes `_lock` for pushes), so waiting
        # for a reply under it cannot block that reply. Taken before `_lock`.
        self._config_lock = threading.Lock()
        # One at a time reopens a dead child: the worker, or the operator's
        # switch while the chat rests.
        self._reopen_lock = threading.RLock()
        # One tap on plan mode at a time, from however many devices; and the
        # mode to go back to when it was refused with a message behind it.
        self._plan_lock = threading.Lock()
        self._plan_refused: Optional[dict] = None
        # A message could not be given to the agent because no session opens,
        # and its card is out. The ones after it wait.
        self._outage = False
        self._again: Optional[threading.Timer] = None
        self._tries = 0  # by itself, in this outage
        #: When the next one rings, when the last one began, and whether
        #: somebody has asked for one since then.
        self._rings_at = 0.0
        self._try_began = float("-inf")
        self._asked_for = False
        # The session a failed reopening still has to open (`_restart_child`).
        self._to_open: Optional[dict] = None
        #: Since when it does not open, and when the next try is: said in the
        #: journal (``not_open``), so that the chat can say why nothing goes on.
        self._shut_since: Optional[str] = None
        self._next_try: Optional[str] = None
        #: The same for further chats that have no journal yet (`note_not_open`).
        self._chats_not_open: dict[str, dict] = {}
        # What the operator chose, kept on disk (`_read_choices`): a session
        # that is opened again has forgotten its mode (omp 18.14.2).
        self._choices: dict[str, Any] = {}
        # Where the mode is confirmed: `(client, session id)`; and the last
        # one the agent named by itself, with where it did.
        self._mode_in: Optional[tuple] = None
        self._mode_said: Optional[tuple] = None
        self._own_resolver = model_resolver
        self._commands: list[dict] = []
        self._last_error: Optional[dict] = None
        # Jobs waiting behind the running turn, oldest first:
        # {"id", "kind": "prompt"|"new_session", "text", "at"}.
        self._queue: list[dict] = []
        # The job running right now, as the state mirror shows it
        # (`_current_entry`), None when idle. A daemon that stops mid-turn
        # leaves it on disk; the next start turns it into a card (S1-R5).
        self._current: Optional[dict] = None
        # The job a PREVIOUS daemon was running when it stopped, from its
        # mirror, until start() has written its card: the mirror keeps it as
        # `interrupted` meanwhile, so a stop in between never loses it.
        # `{}` = busy without `current` (an image before S1-R5).
        self._unreported: Optional[dict] = None
        self._ids_since: Optional[str] = _NOT_LOOKED
        # omp's own session file and its size when the running prompt was
        # claimed — the turn's lines start there (S1-R6, `_omp_turn_line`).
        self._omp_mark: tuple[Optional[Path], int] = (None, 0)
        self._worker: Optional[threading.Thread] = None
        self._closed = False

        # P3: open questions omp asked (`elicitation/create`), by OUR card id:
        # {"id", "rpcId", "message", "schema", "at"}. In memory only — a
        # restarted daemon cannot answer its predecessor's JSON-RPC request,
        # so start() marks whatever the old state mirror still listed as
        # expired (same pattern as the lost queue).
        self._elicitations: dict[str, dict] = {}
        # Last `session_info_update` (title/updatedAt) — mirrored into the
        # state file, never a chat line.
        self._session_info: dict = {}
        # What a new conversation of this agent begins with (`note_new_chat`).
        self._new_chat: list[dict] = []
        # Latest context fill from the agent's `usage_update` ({used, size,
        # pct}) — what the chat ring shows, kept here so the host bridge can
        # report the SAME figure on its heartbeat (Hermes has no TUI pane to
        # scrape under ACP). None = no reading yet in this session.
        self._context: Optional[dict] = None
        # Every reset job and what became of it, and every reset the daemon
        # did on its own (`_record_reset`), newest last, at most
        # RESET_HISTORY_MAX — mirrored as `resets`. Taken over from the
        # previous daemon's mirror at start, so a restart does not hide one
        # from the backend's activity feed (incident 21.10.2026).
        self._resets: list[dict] = []
        # What became of each message that carries an id (ADR-117 §5.2):
        # durable, so a repeated id is neither run twice nor swallowed.
        # Called under `_lock`.
        self._deliveries = acp_chat_delivery.DeliveryLedger(
            self._state_dir / acp_chat_delivery.FILENAME)
        # The journal (ADR-117 §6), next to the transcript above, which stays
        # as it is. None unless its switch is on; then a session also has a
        # lock and is resumed without a replay. `chat_id`: MC's id of a
        # further chat.
        self._journal: Optional[acp_chat_journal.SessionJournal] = None
        self._session_lock: Optional[chat_session_lock.SessionLock] = None
        # An error inside the journal's own code (`_journal_do`); a disk that
        # takes no lines is in the journal's status.
        self._journal_problem: Optional[dict] = None
        self._turn_began = 0.0
        #: Copies whose lines wait for a disk that takes them.
        self._copies_waiting: "list[acp_chat_events.ChatEventSink]" = []
        self._lock_problem: Optional[dict] = None  # the session has no lock (`_claim`)
        # Messages that came before the first session was open (`open_later`);
        # None: it is open, or nobody asked for that way of starting.
        self._early: Optional[list[dict]] = None
        # The same on disk, with those that were taken back. The delivery
        # states are on a file the last process may still write, so they get
        # both only once the session is open.
        self._early_kept = acp_chat_delivery.EarlyMessages(self._state_dir)
        # A model change that is running: the process it tries, and why it was
        # given up (`_give_up_move`).
        self._moving: Optional[dict] = None
        self._held = False  # another process has the session (`_say_held`)
        self._frozen: Optional[int] = None  # the old child while a new one tries
        self._heard_at = 0.0  # the last update of the wire
        if journal:
            self._session_lock = chat_session_lock.SessionLock(self._sessions_dir)
            self._journal = acp_chat_journal.SessionJournal(
                self._sessions_dir, chat=chat_id, harness=driver,
                media=self._write_journal_media, lock=self._session_lock,
                harness_alive=self._client_alive)

        self._full_text: list[str] = []
        self._throttle: dict = {"chars": -10 ** 9, "at": 0.0, "pending": None}
        # True while `session/load` runs (`_muted_replay`). omp answers a
        # load by replaying the WHOLE stored conversation as session/update
        # notifications before it replies (live 20.10.2026: 96 for one chat,
        # 66 of them tool lines). Nothing of it is new: none of it may reach
        # the transcript, the preview or the turn text. Counted per kind.
        self._replaying = False
        self._replayed: dict[str, int] = {}
        # P1: trailing flush of withheld live tool output (see
        # acp_chat_events.ToolOutputPump) — one per daemon, started in
        # start(), stopped in close().
        self._pump: Optional[acp_chat_events.ToolOutputPump] = None

    # ------------------------------------------------------------------
    # lifecycle
    # ------------------------------------------------------------------

    def start(self) -> None:
        """Spawn the child, handshake, and resume or open the ACP session."""
        self._state_dir.mkdir(parents=True, exist_ok=True)
        self._sessions_dir.mkdir(parents=True, exist_ok=True)
        # S1-R3: MC copies an older image left next to omp's files move into
        # `.mc/` BEFORE the pointer is read (`_connect` remaps it). Only a
        # safety net — the real move runs on the host in the deploy window.
        migration_problem = self._migrate_sinks()
        persisted = self._read_persisted()
        self._ids_since = self._since_ids()
        # Read BEFORE anything rewrites the mirror: the queue lives in memory,
        # so whatever a previous daemon still held is gone after a restart.
        lost = [j for j in self._previous_queue() if not self._was_withdrawn(j.get("messageId"))]
        lost_questions = self._previous_elicitations()
        # The same for the job it was running: its reply never came (S1-R5).
        # It stays in the mirror (`interrupted`) until its card is written —
        # _connect rewrites the mirror long before that.
        interrupted = self._previous_current()
        resets = self._previous_resets()
        self._read_choices()
        self._restore_title(_read_json_object(self.state_file), persisted.get("sessionId"))
        begins_with = _read_json_object(self.state_file).get("newChat")
        if isinstance(begins_with, list):
            self._new_chat = [o for o in begins_with if isinstance(o, dict)]
        shut = _read_json_object(self.state_file).get("chatsNotOpen")
        if isinstance(shut, dict):  # nobody tries them any more, until somebody writes
            self._chats_not_open = {k: {**v, "code": CHAT_OPEN_FAILED, "nextTry": None} for k, v in shut.items() if isinstance(v, dict)}
        fill = self._previous_context(persisted.get("sessionId"))
        with self._lock:
            self._unreported = interrupted
            self._resets = resets
        # Before any session opens: what broke off is closed where it
        # happened, also when that session cannot be loaded any more.
        self._journal_do("close_left_open", of_session=False)
        if interrupted is not None and interrupted.get("kind") == "new_session":
            # A `/new` that never ran is one more job the restart dropped —
            # it belongs on the card that lists those, first in line.
            lost = [{"kind": "new_session", "text": "",
                     "requestId": interrupted.get("requestId")}, *lost]
            interrupted = None
        for job in lost:
            if job.get("kind") == "new_session":
                # On record too: whoever asked for it must not read "runs
                # when the reply ends" for ever (the backend's event).
                self._record_reset(VIA_NEW_SESSION, RESET_LOST,
                                   previous=persisted.get("sessionId"),
                                   request_id=job.get("requestId"))
        try:
            self._connect(persisted)
        except SessionNotOpened as exc:
            self._open_later(persisted, exc)
        with self._lock:
            if self._context is None and self._session_id == persisted.get("sessionId"):
                self._context = fill  # a resume without replay does not say it
        self._write_state()
        if migration_problem:
            # Visible, not only a log line (F7): old copies still sit where
            # omp can mistake them for its own sessions.
            self._emit_notice(
                "sink_migration_skipped",
                "Older chat copies could not be moved out of omp's session "
                f"folder ({migration_problem}). The chat works; resuming an "
                "older conversation can fail until the move has run.",
                {"reason": migration_problem},
            )
        if self._pump is None:
            self._pump = acp_chat_events.ToolOutputPump(
                self._mapper, self._emit_preview
            ).start()
        if interrupted is not None:
            # The running turn came before anything held behind it.
            self._report_interrupted_turn(interrupted)
        lost = [*lost, *self._early_of_others()]
        if lost:
            self._report_lost_queue(lost)
        self._early_kept.reported()
        if self._unreported is not None:
            # Its card is on disk now. A stop right here shows it once more
            # on the next start — twice is better than never.
            with self._lock:
                self._unreported = None
            self._write_state()
        for elicitation_id in lost_questions:
            # Their JSON-RPC request died with the old child: the card must
            # say "no longer open" instead of offering buttons that can
            # never reach omp.
            self._emit_transcript(
                self._mapper.map_elicitation_result(elicitation_id, "expired")
            )

    # -- the journal --------------------------------------------------------

    def _journal_do(self, method: str, *args: Any, of_session: bool = True, **kwargs: Any) -> Any:
        """One call to the journal; nothing without one. Never raises: a
        journal that fails costs the journal, never the chat — the state then
        says so (`journal` in the mirror)."""
        journal = self._journal
        if journal is None:
            return None
        before = self._journal_status()["ok"]
        result = None
        try:
            if of_session and method not in ("open", "turn_ended", "wait_for_reports", "wait_for_own_end"):
                result = journal.do(method, *args, **kwargs)
            else:
                result = getattr(journal, method)(*args, **kwargs)
            if method == "open":
                self._journal_problem = None
        except Exception as exc:  # noqa: BLE001
            logger.exception("journal: %s failed", method)
            # It stays said until a session is opened anew: what this call
            # should have written is missing for good.
            self._journal_problem = {
                "code": "journal_error", "since": _now_iso(),
                "detail": f"{method}: {type(exc).__name__}: {exc}"[:300]}
            try:
                journal.do("gap", "error")
            except Exception:  # noqa: BLE001
                logger.exception("journal: the gap could not be noted")
        if self._journal_status()["ok"] != before and method != "state":
            self._write_state()
        return result

    def _write_journal_media(self, name: str, data: bytes) -> bool:
        sink = self._sink
        return sink is not None and sink.write_media(name, data)

    def _open_journal(self, via: str, sink: "acp_chat_events.ChatEventSink",
                      session_id: str, previous: Optional[str] = None) -> None:
        """The journal of `session_id` from here on. Called when the switch
        is done and before the first line about it is written anywhere."""
        client = self._client
        self._journal_do(
            "open", session_id, via=via, copy=sink.path, previous=previous,
            agent=getattr(client, "agent_info", None),
            native_ids=bool(getattr(client, "_report_hook", None)))

    def _claim(self, client: Any, session_id: str) -> None:
        """Before `client` opens the session: every other process that had it
        open is gone. Raises `chat_session_lock.SessionHeld` otherwise. A lock
        that cannot be written is no reason to stop the chat, and none to
        take the session for lost: the state says it."""
        pid = getattr(getattr(client, "_proc", None), "pid", None)
        if self._session_lock is None or pid is None:
            return
        self._lock_problem = None
        try:
            self._session_lock.take(session_id, pid, frozen=self._frozen)
        except (OSError, ValueError) as exc:
            logger.error("session %s has no lock: %s", session_id, exc)
            self._lock_problem = {"code": "lock_not_written", "since": _now_iso(),
                                  "detail": f"{type(exc).__name__}: {exc}"[:300]}
        self._held = False

    def _new_native_session(self, client: Any) -> str:
        session_id = client.new_session(self._cwd)
        self._claim(client, session_id)
        return session_id

    def _previous_context(self, session_id: Any) -> Optional[dict]:
        """The context reading a previous daemon had of this session."""
        state = _read_json_object(self.state_file)
        fill = state.get("context")
        return dict(fill) if self._journal is not None and isinstance(fill, dict) \
            and state.get("sessionId") == session_id else None

    # -- starting with the socket open ------------------------------------------

    def open_later(self) -> None:
        """From here on messages are taken although no session is open yet;
        `open_until_done` runs them. (With the journal: opening may have to
        wait for the last process to be proven gone.)"""
        with self._lock:
            self._early = []

    def open_until_done(self, stop: threading.Event) -> bool:
        """`start`, again and again while another process has the session.
        Any other failure is the caller's. False when `stop` was set first."""
        while not stop.is_set():
            try:
                self.start()
            except chat_session_lock.SessionHeld as exc:
                self._say_held(exc)
                stop.wait(RETRY_HELD_S)
                continue
            self._run_early()
            return True
        return False

    def _known_early(self, message_id: Optional[str], text: str) -> Optional[dict]:
        """The answer to an id that was used before, while the session is not
        open yet; None for a new message. Reads the delivery states afresh and
        never writes them. Caller holds `_lock`."""
        if message_id is None:
            return None
        kept = self._early_kept.get(message_id)
        if kept is not None and kept.get("withdrawn"):
            return _withdrawn(message_id, _early_delivery(kept))
        if kept is not None:
            digest = acp_chat_delivery.digest_of(kept["text"])
            delivery = None if kept.get("stopped") else self._early_state(kept)
        elif (row := self._ledger_on_disk().get(message_id)) is not None:
            if row.get("reason") == acp_chat_delivery.WITHDRAWN:
                return _withdrawn(message_id, acp_chat_delivery.public(row))
            digest = row["digest"]
            delivery = None if acp_chat_delivery.may_deliver_again(row) else acp_chat_delivery.public(row)
        else:
            return None
        if digest != acp_chat_delivery.digest_of(text):
            return {"ok": False, "error": "message_id_conflict"}
        return None if delivery is None else {
            "ok": True, "duplicate": True, "messageId": message_id, "delivery": delivery}

    def _ledger_on_disk(self) -> acp_chat_delivery.DeliveryLedger:
        return acp_chat_delivery.DeliveryLedger(self._state_dir / acp_chat_delivery.FILENAME)

    def keep_early(self, text: str, message_id: Optional[str]) -> Optional[dict]:
        """Put a message on disk that is taken before the session is open.
        None: kept. Else the answer for its sender, and it is not taken."""
        with self._lock:
            known = self._known_early(message_id, text)
            if known is not None:
                return known
            row = (self._early_kept.get(message_id) or self._ledger_on_disk().get(message_id)) if message_id is not None else None
            try:
                self._early_kept.add(message_id, text, row["attempt"] + 1 if row else 1)
            except acp_chat_delivery.NotRecorded as exc:
                logger.error("message %s refused: %s", message_id, exc)
                return {"ok": False, "error": "not_recorded", "detail": f"{exc}"}
            return None

    def _early_of_others(self) -> list[dict]:
        """Messages an earlier daemon took before its session was open and
        never ran. On record as lost, so that the same id is a new attempt."""
        lost = []
        with self._lock:
            for row in self._early_kept.left_by_others():
                if row.get("withdrawn"):
                    self._record_withdrawn(row)
                    continue
                if row["id"] is not None:
                    known = self._deliveries.get(row["id"])
                    if known is not None and known["attempt"] >= row["attempt"]:
                        continue  # it got further: that is reported as it is
                    if row.get("stopped"):
                        self._record_stopped(row)
                        continue
                    self._record_lost(row["id"], row["text"])
                lost.append(_job("prompt", row["text"]))
        return lost

    def _record_lost(self, message_id: str, text: str, reason: str = acp_chat_delivery.RESTARTED) -> bool:
        """Accepted, and it will not run: the same id is a new attempt.
        Caller holds `_lock`."""
        try:
            self._deliveries.accept(message_id, text)
            self._deliveries.finish(message_id, reason)
        except acp_chat_delivery.NotRecorded as exc:
            logger.error("message %s is lost, which could not be recorded: %s", message_id, exc)
            return False
        return True

    def _record_stopped(self, row: dict) -> bool:
        return self._record_lost(row["id"], row["text"], acp_chat_delivery.CANCELLED)

    def _record_withdrawn(self, row: dict) -> bool:
        """What was taken back while the session was not open. Caller holds
        `_lock`."""
        try:
            self._deliveries.withdraw(row["id"], row["digest"], row["attempt"])
        except acp_chat_delivery.NotRecorded as exc:
            logger.error("message %s was taken back, which could not be recorded: %s", row["id"], exc)
            return False
        self._journal_do("message_withdrawn", row["id"])
        return True

    def settle_early(self) -> None:
        """Every message taken before the session was open is on record; now
        those that were taken back are too. Caller holds `_lock`."""
        for row in [r for r in self._early_kept.rows if r.get("withdrawn") or r.get("stopped")]:
            if self._record_stopped(row) if row.get("stopped") else self._record_withdrawn(row):
                self._early_kept.forget(row["id"])

    def early_failed(self) -> None:
        """The session did not open and the chat has said so: its messages are
        lost, not forgotten."""
        with self._lock:
            for row in self._early_kept.waiting():
                if row["id"] is not None:
                    self._record_lost(row["id"], row["text"])
            for row in self._early_kept.rows:
                if row.get("withdrawn"):
                    self._record_withdrawn(row)
                elif row.get("stopped"):
                    self._record_stopped(row)
            self._early_kept.clear()

    # -- one message by its id (ADR-117 §5.2) ------------------------------------

    def message_op(self, op: str, message_id: Any) -> dict:
        """`delivery`: what became of a message. `withdraw`: take it back,
        which works while it waits, when it was lost, and before it arrived,
        and is final: the same id never runs. Everything under one lock with
        the start of a turn, so it is taken back or it runs, never both."""
        if acp_chat_delivery.message_id_of(message_id) is None:
            return {"ok": False, "error": "bad_message_id"}
        with self._lock:
            if self._closed:
                return {"ok": False, "error": "not_started"}
            if self._early is not None:
                if self._early_kept.taken_over():
                    self._early = []
                answer = self.early_message_op(op, message_id)
                if op == "withdraw" and answer["ok"]:
                    self._early = [e for e in self._early if e["message_id"] != message_id]
                return answer
            row = self._deliveries.get(message_id)
            if row is None and op == "delivery":
                return {"ok": False, "error": "message_unknown", "messageId": message_id,
                        "certain": self._deliveries.complete,
                        "since": max(filter(None, (self._since_ids(), self._deliveries.forgotten_until)), default=None)}
            job = next((j for j in self._queue if j.get("messageId") == message_id), None)
            if row is not None:
                delivery = acp_chat_delivery.public(row)
                if row["state"] == acp_chat_delivery.QUEUED and job is None:
                    delivery["state"] = "starting"  # its turn has begun, its text is not out yet
                if op == "delivery":
                    return _delivery_answer(message_id, delivery)
                if job is None and row["state"] != acp_chat_delivery.LOST \
                        and row.get("reason") != acp_chat_delivery.WITHDRAWN:
                    return _not_waiting(message_id, delivery)
            if row is None or row.get("reason") != acp_chat_delivery.WITHDRAWN:
                try:
                    row = self._withdraw_locked(
                        message_id, job, row["digest"] if row else acp_chat_delivery.NO_DIGEST)
                except acp_chat_delivery.NotRecorded as exc:
                    logger.error("message %s was not taken back: %s", message_id, exc)
                    return {"ok": False, "error": "not_recorded", "messageId": message_id,
                            "detail": f"{exc}"}
        if job is not None:
            self._write_state()
        return self._given_back(message_id, acp_chat_delivery.public(row), job["text"] if job else None)

    def _withdraw_locked(self, message_id: str, job: Optional[dict], digest: str) -> dict:
        """On record first, then out of the queue. Raises NotRecorded, and
        then nothing has changed. Caller holds `_lock`."""
        row = self._deliveries.withdraw(message_id, digest)
        if job is not None:
            acp_chat_delivery.taken_back.keep(self._state_dir, message_id, job["text"])
            self._queue.remove(job)
            self._only_what_a_stop_holds_locked()
        self._journal_do("message_withdrawn", message_id)
        return row

    def _given_back(self, message_id: str, delivery: dict, text: Optional[str] = None) -> dict:
        """`text`: when it is at hand; else what this process still keeps."""
        return _delivery_answer(message_id, delivery, text=text if text is not None else
                                acp_chat_delivery.taken_back.text(self._state_dir, message_id))

    def _take_back_locked(self, mine: Optional[Collection[str]] = None, others: Optional[Collection[str]] = None,
                          ) -> tuple[list[dict], list[dict], list[str]]:
        """Every waiting job, oldest first: (taken back, those that could not
        be recorded and still wait, ids of the lost ones). ``mine``: only
        these messages are taken back; the others are lost to the Stop
        (``cancelled``) and can be sent again. ``others``: then only these are
        lost, and one that is in neither list came after the Stop and stays.
        A message without an id is named by the key the views have, the
        journal's. Without ``others`` it comes back in any case: nobody could
        ask for it later. MC's own words without an id are dropped. Caller
        holds `_lock`."""
        if self._early is not None:
            taken, kept, lost = self.take_back_early(
                [_job("prompt", str(e["text"] or ""), e["origin"], message_id=e["message_id"]) for e in self._early], mine, others)
            gone = {j.get("messageId") for j in taken} | set(lost)
            self._early = [e for e in self._early if e["message_id"] not in gone]
            return taken, kept, lost
        taken, kept, lost = [], [], []
        for job in list(self._queue):
            message_id = key = job.get("messageId")
            if key is None and others is not None and job.get("origin") not in _MC_ORIGINS:
                key = job.get("journalId")
            fate = _fate(key, mine, others)
            if fate == "stays":
                continue
            if fate == "lost":
                self._queue.remove(job)
                self._deliveries.finish(key, acp_chat_delivery.CANCELLED)
                self._journal_do("message_dropped", job.get("journalId") or key, "lost", acp_chat_delivery.CANCELLED)
                lost.append(key)
                continue
            if message_id is None:
                self._queue.remove(job)
            else:
                try:
                    self._withdraw_locked(message_id, job, acp_chat_delivery.digest_of(job["text"]))
                except acp_chat_delivery.NotRecorded as exc:
                    logger.error("message %s was not taken back: %s", message_id, exc)
                    kept.append(job)
                    continue
            local = job.pop("journalId", None)
            if local is not None:
                self._journal_do("message_dropped", local, "withdrawn")
            if job.get("kind") == "new_session":
                # It never ran: on record, so whoever asked does not read
                # "runs when the reply ends" for ever.
                self._record_reset(VIA_NEW_SESSION, RESET_WITHDRAWN, previous=self._session_id,
                                   request_id=job.get("requestId"))
            taken.append(job)
        self._only_what_a_stop_holds_locked()
        return taken, kept, lost

    def _only_what_a_stop_holds_locked(self) -> None:
        """Something was taken back. When nothing waits any more that came
        after the Stop, what had set the queue going is gone, and what the
        Stop holds is held again. Caller holds `_lock`."""
        if not self._queue:
            self._nobody_tries_locked()
        elif (self._goes_on or not self._busy) and all(
                j["id"] in self._held_jobs or j["kind"] == "prompt" and j.get("origin") in _MC_ORIGINS for j in self._queue) \
                and any(j["id"] in self._held_jobs for j in self._queue):
            self._goes_on, self._held_by_stop = False, True
            self._nobody_tries_locked()

    def take_back_early(self, jobs: list[dict], mine: Optional[Collection[str]] = None, others: Optional[Collection[str]] = None,
                        ) -> tuple[list[dict], list[dict], list[str]]:
        """The same for messages that wait for the session to open. The caller
        takes the first and the last ones out of its line, and holds `_lock`."""
        taken, kept, lost = [], [], []
        for job in jobs:
            message_id = job.get("messageId")
            fate = _fate(message_id, mine, others)
            if fate == "stays":
                continue
            if fate == "lost":
                try:
                    self._early_kept.stop(message_id)
                    lost.append(message_id)
                except acp_chat_delivery.NotRecorded as exc:
                    logger.error("message %s still waits after a Stop: %s", message_id, exc)
                    kept.append(job)
                continue
            if message_id is None:
                self._early_kept.forget_text(job["text"])
            else:
                try:
                    self._early_kept.withdraw(message_id)
                except acp_chat_delivery.NotRecorded as exc:
                    logger.error("message %s was not taken back: %s", message_id, exc)
                    kept.append(job)
                    continue
                acp_chat_delivery.taken_back.keep(self._state_dir, message_id, job["text"])
            taken.append(job)
        return taken, kept, lost

    def early_message_op(self, op: str, message_id: str) -> dict:
        """The same while the session is not open. What is not among the
        messages of this process nobody can tell for sure: the last process
        may still be at work. Caller holds `_lock`."""
        kept = self._early_kept.get(message_id)
        if kept is None:
            row = self._ledger_on_disk().get(message_id)
            if row is not None and row.get("reason") == acp_chat_delivery.WITHDRAWN:
                return self._given_back(message_id, acp_chat_delivery.public(row))
            if row is not None and not acp_chat_delivery.may_deliver_again(row):
                delivery = acp_chat_delivery.public(row)
                return _delivery_answer(message_id, delivery) if op == "delivery" \
                    else _not_waiting(message_id, delivery)
            if op == "delivery" or row is not None \
                    or self._early_kept.find_left(message_id) is not None:
                return {"ok": False, "error": "chat_opening", "messageId": message_id}
        if op == "delivery":
            return self._given_back(message_id, _early_delivery(kept)) if kept.get("withdrawn") \
                else _delivery_answer(message_id, self._early_state(kept))
        if kept is None or not kept.get("withdrawn"):
            try:
                self._early_kept.withdraw(message_id)
            except acp_chat_delivery.NotRecorded as exc:
                logger.error("message %s was not taken back: %s", message_id, exc)
                return {"ok": False, "error": "not_recorded", "messageId": message_id, "detail": f"{exc}"}
            acp_chat_delivery.taken_back.keep(
                self._state_dir, message_id, kept["text"] if kept else None)
        return self._given_back(message_id, _early_delivery(self._early_kept.get(message_id)),
                                (kept or {}).get("text"))

    def closed_message_op(self, op: str, message_id: str) -> dict:
        """The same for a chat nobody has open, from what is on disk. The
        caller sees to it that nobody opens it meanwhile."""
        left = self._early_kept.find_left(message_id)
        if left is not None and op == "delivery":
            delivery = _early_delivery(left)
            return _delivery_answer(message_id, delivery if left.get("withdrawn") or left.get("stopped") else {
                **delivery, "state": acp_chat_delivery.LOST, "reason": acp_chat_delivery.RESTARTED})
        with self._lock:
            row = self._deliveries.get(message_id)
            if left is not None and not left.get("withdrawn"):
                try:
                    self._early_kept.withdraw_left(message_id, "", 1)
                    self._deliveries.withdraw(
                        message_id, acp_chat_delivery.digest_of(left["text"]), left["attempt"])
                except acp_chat_delivery.NotRecorded as exc:
                    return {"ok": False, "error": "not_recorded", "messageId": message_id, "detail": f"{exc}"}
                acp_chat_delivery.taken_back.keep(self._state_dir, message_id, left["text"])
                return self._given_back(
                    message_id, acp_chat_delivery.public(self._deliveries.get(message_id)), left["text"])
            answer = self.message_op(op, message_id)
            if op == "withdraw" and answer["ok"] and row is not None \
                    and row["state"] == acp_chat_delivery.LOST:
                # Its journal is not open: the next start writes the line.
                try:
                    self._early_kept.withdraw_left(message_id, row["digest"], row["attempt"])
                except acp_chat_delivery.NotRecorded as exc:
                    logger.warning("the journal will not say that %s was taken back: %s", message_id, exc)
            return answer

    def _run_early(self) -> None:
        """What came before the session was open enters the queue, in one
        step: nobody finds some of it here and some of it there."""
        refused: list[dict] = []
        with self._lock:
            if self._early_kept.taken_over():
                logger.warning("%d early message(s) were reported as not sent by another daemon",
                               len(self._early or []))
                self._early = []
            self.settle_early()
            early, self._early = self._early or [], None
            for request in early:
                stopped = request.pop("held", False)
                answer = self.hold({**request, "messageId": request["message_id"]}) if stopped \
                    else self._prompt_now(**{**request, "mode": MODE_QUEUE})
                self._early_kept.done()
                if not answer.get("ok"):
                    refused.append(self.early_refused(request["message_id"], request["text"], answer))
        if refused:
            self._report_lost_queue(refused)

    def hold(self, job: dict) -> dict:
        """A message that comes in after a Stop: it waits, as one that waited
        here when Stop was pressed. Caller holds `_lock`."""
        return self._enqueue_locked("prompt", job.get("text") or "", _origin_of(job.get("origin")),
                                    context=_context_of(job.get("context")), message_id=job.get("messageId"),
                                    before_the_stop=True)

    def early_refused(self, message_id: Optional[str], text: str, answer: dict) -> dict:
        """Its sender was told that it is taken, and now it cannot be: a job
        for the card, and on record as lost. Caller holds `_lock`."""
        logger.warning("a message taken before the start was refused: %s", answer.get("error"))
        if message_id is not None and self._deliveries.get(message_id) is None:
            self._record_lost(message_id, text)
        return _job("prompt", text)

    def _say_held(self, exc: Exception) -> None:
        """One card in the conversation the operator looks at. It is the only
        line this process writes while the session is not its own."""
        logger.error("the session is in use: %s — trying again every %.0f s", exc, RETRY_HELD_S)
        with self._lock:
            if self._held:
                return
            self._held = True
            persisted = self._read_persisted()
            path = _find_transcript(persisted.get("transcript") or "") if persisted else None
            if path is not None:
                self._mapper.set_session_id(persisted["sessionId"])
                self._sink = acp_chat_events.ChatEventSink.appending(path, persisted["sessionId"])
        self._emit_error(SESSION_HELD, f"{exc}", text=_SESSION_HELD_TEXT)
        with self._lock:
            self._sink = None

    def _may_replace_unloadable(self, session_id: str) -> bool:
        """May a session whose `session/load` failed be replaced by a new
        one? The agent's own chat: yes (with its reset card). A further chat
        pinned in MC's record says no (acp_chat_pool.PinnedChatSession)."""
        return True

    def _migrate_sinks(self) -> Optional[str]:
        """Move MC's old copies under the sessions root into `.mc/`
        (`sink_migration.migrate`). Returns why it did not run — `locked`,
        `error` — or None. Never raises: a failed move must not cost the
        chat."""
        root = self._sessions_dir.parent
        try:
            report = sink_migration.migrate(root, runner="daemon")
        except Exception as exc:  # noqa: BLE001 — the chat starts anyway
            logger.warning("sink migration under %s failed: %s: %s",
                           root, type(exc).__name__, exc)
            return "error"
        counts = report.counts()
        if report.status != "ok":
            logger.warning("sink migration under %s did not run: %s (%s)",
                           root, report.status, report.detail)
            return report.status
        unsafe = [e["path"] for e in report.skipped if e.get("reason") == "unsafe_target"]
        if unsafe:
            # A symlink or a file where `.mc/` belongs: nothing moved there,
            # and new copies cannot be written there either.
            logger.warning("sink migration under %s refused unsafe targets: %s",
                           root, ", ".join(unsafe))
        if counts["moved"] or counts["media"] or counts["skipped"]:
            logger.info("sink migration: moved %d copies (%d mixed, %d task), "
                        "%d pictures, skipped %d", counts["moved"], counts["mixed"],
                        counts["task"], counts["media"], counts["skipped"])
        return None

    def _new_client(self) -> Any:
        """A fresh child, handshaken — launched on the model it will run."""
        client = self._client_factory()
        with self._lock:
            if self._opening is not None:
                if self._opening["over"]:
                    raise acp_client.ACPError(_MOVE_STOPPED)
                self._opening["client"] = client
            if self._moving is not None:
                if self._moving["over"]:
                    raise acp_client.ACPError(self._moving["over"])
                self._moving["client"] = client
        client.on_event(self._on_event)
        client.on_permission(self._on_permission)
        if self._elicitation_enabled and hasattr(client, "on_permission_request"):
            # The chat has cards, so it asks there.
            client.on_permission_request(self._on_permission_request)
        if self._journal is not None and hasattr(client, "on_report"):
            client.on_report(self._on_report)
        if self._journal is not None and hasattr(client, "tap"):
            client.tap = acp_chat_journal.wire_tap(self._state_dir, self._sessions_dir)
        # P3: only the chat registers an elicitation handler (and with it
        # advertises `elicitation.form`). Task runs (bridge.run_acp_once)
        # never do — an unattended run must not stop on a question.
        if self._elicitation_enabled and hasattr(client, "on_elicitation"):
            # No `elicitation/complete` handler: omp (18.10.1) sends it for
            # URL mode only, which _on_elicitation declines. A form question
            # omp gives up on (its timeout) ends with the turn instead —
            # _run_turn closes the card then.
            client.on_elicitation(self._on_elicitation)
        self._launch_on_model(client)
        if self._driver == "omp" and self._models_dir is not None:
            # The child's registry is models.yml as it reads it now: an id
            # that is an alias here stays one in THIS child, whatever later
            # renders say (`_is_alias`, `_follow_runtime_model`).
            client._mc_start_aliases = frozenset(model_alias.read_aliases(self._models_dir))
        try:
            client._ensure_process()
            client.initialize()
        except Exception as exc:
            exc.broke_off = self._broke_off(client, exc) or getattr(exc, "errno", None) in _MACHINE_FULL  # type: ignore[attr-defined]
            try:
                client.close()  # a half-started child must not linger
            except Exception:  # noqa: BLE001
                pass
            raise
        return client

    def _launch_on_model(self, client: Any) -> None:
        """omp only: start the child with `--model` = the model this session
        runs (the explicit pin, else the selector as of now), so a fresh
        session opens on it. It does NOT make omp load a session whose last
        model is gone (`Could not restore model` — omp 18.14.2 refuses that
        with or without `--model`); that is the alias's job
        (`_heal_gone_model`, model_alias). The child spawns lazily in
        `_ensure_process`, so the command is set before that. A client without a launch command (in-memory fakes,
        Hermes in-process) is left alone."""
        if self._driver != "omp":
            return
        command = getattr(client, "_command", None)
        if not isinstance(command, list):
            return
        wanted = self._model if self._model_resolver is None else (self._resolve_selector() or self._model)
        client._command = acp_model.launch_command(command, wanted)

    def _connect(self, persisted: dict) -> None:
        with self._lock:
            self._try_began, self._asked_for = time.monotonic(), False
        try:
            client = self._new_client()
        except Exception as exc:
            if self._client is not None or not (persisted.get("sessionId") and persisted.get("transcript")) \
                    or _find_transcript(persisted["transcript"]) is None:
                raise
            # The daemon starts, and no process does. The chat is there.
            self._client = self._client_factory()
            self._client._closed = True
            raise SessionNotOpened(f"{exc}") from exc
        self._client = client

        stored_id = persisted.get("sessionId")
        stored_transcript = persisted.get("transcript")
        self._resume_source = persisted.get("source") or RESUME_NONE
        reset_detail = ""
        reset_text = ("Previous chat session could not be loaded — "
                      "started a new one (history starts over).")
        reset_data: dict = {}
        # The copy of the conversation that could not be resumed — on disk,
        # so the new conversation's card may say it is kept. None when it is
        # gone (`transcript_missing`): the card comes without the promise.
        previous_copy: Optional[Path] = None
        started_fresh = cut = False
        session_id: Optional[str] = None
        sink: Optional[acp_chat_events.ChatEventSink] = None
        if stored_id and stored_transcript:
            # A pointer written before the move names the old place.
            transcript = _find_transcript(stored_transcript)
            if transcript is not None:
                # Before omp opens it: that drops what it cannot read, and
                # says nothing about it (measured, omp 18.14.2).
                cut = self._memory_is_cut(stored_id)
                try:
                    loaded = self._load_session(client, stored_id)
                    if loaded is not client:
                        with self._lock:
                            self._client = client = loaded
                    sink = acp_chat_events.ChatEventSink.appending(transcript, stored_id)
                    session_id = stored_id
                except chat_session_lock.SessionHeld:
                    # Not a session that cannot be loaded: one that is in use.
                    # A new conversation in its place would be wrong.
                    client.close()
                    raise
                except SessionNotOpened:
                    raise  # opened again with the next message
                except Exception as exc:  # noqa: BLE001 — a refused load is a reset
                    previous_copy = transcript
                    model = missing_model(f"{exc}")
                    if model is None:
                        reset_detail = f"{type(exc).__name__}: {exc}"
                    else:
                        reset_detail, reset_text = "model_missing", _model_missing_text(model)
                        # The card in the UI language fills the name into its
                        # own sentence; it never shows the English text.
                        reset_data = {"model": acp_model.display_name(model) or None}
            else:
                # Neither at the named place nor in `.mc/`: the chat cannot
                # show this conversation — say so instead of starting over
                # silently. omp's own file may still hold it; loading it
                # with an empty chat view is P4's job, not a restart's.
                reset_detail = "transcript_missing"
                reset_text = ("The history of the last conversation was not "
                              "found — a new conversation started.")
        elif not persisted:
            # Nothing names the open conversation (start without pointer).
            # Decided BEFORE the new session writes its own copy.
            started_fresh = self._earlier_chat_exists()
        logger.info("chat session to resume: %s (from %s)%s", stored_id or "none",
                    self._resume_source, f" — {reset_detail}" if reset_detail else "")
        if (session_id is None or sink is None) and stored_id and reset_detail \
                and not self._may_replace_unloadable(stored_id):
            # A further chat MC holds pinned to `stored_id` (chats slice S2):
            # a new session here would be one MC never routes to this chat —
            # its context lost for good, its history in the agent's main chat.
            raise SessionLoadRefused(stored_id, reset_detail, reset_text, reset_data)
        if session_id is None or sink is None:
            if getattr(client, "_closed", False) is True or self._broke_off(client, None):
                # It died over the session, and the one after it refused it.
                with self._lock:
                    self._client = client = self._new_client()
            session_id = self._new_native_session(client)
            sink = acp_chat_events.ChatEventSink(self._sessions_dir, session_id)
        # ONE locked step: switch AND pointer. The socket threads write the
        # state mirror under this lock (a `prompt` while the omp child is
        # respawned); none may name the new session before the pointer does,
        # or a crash right then resumes the previous one (critic S1-R4).
        # The pointer comes before the model pin below, which writes the
        # mirror too.
        with self._lock:
            self._session_id = session_id
            self._mapper.set_session_id(session_id)
            self._sink = sink
            # Next to the transcript in use — the backend reads the preview
            # from the transcript's folder. A resumed copy the move skipped
            # still sits at the old place; its preview must sit there too.
            self._preview = acp_chat_events.PreviewEventSink.beside(sink.path, session_id)
            self._write_persisted()
        self._open_journal(self._resume_source if session_id == stored_id else "new_session",
                           sink, session_id, stored_id if session_id != stored_id else None)
        if reset_detail:
            # First line of the new conversation: it began, and whether the
            # old one is kept (incident 21.10.2026). The red card below says
            # why the old one did not resume.
            self._note_new_conversation(
                stored_id, session_id,
                VIA_CHILD_RESTART if self._resume_source == "restart" else VIA_START,
                reason=reset_detail if reset_detail in ("model_missing", "transcript_missing")
                else "load_failed",
                previous_copy=previous_copy,
            )
        elif started_fresh:
            # Its own card below (`chat_started_fresh`) — no id to name.
            self._note_new_conversation(None, session_id, VIA_START, reason="no_pointer")
        self._absorb_session_result(getattr(client, "last_session_result", None))
        self._pin_model()
        if session_id != stored_id:
            self._tell_new_chat()
        self._as_chosen()
        if reset_detail:
            # The operator loses the old history here — that is an EVENT,
            # not a log line (Boss: errors must be visible in the chat).
            self._emit_error("session_reset", reset_detail, text=reset_text, data=reset_data)
        elif started_fresh:
            self._emit_notice(CHAT_STARTED_FRESH, _CHAT_STARTED_FRESH_TEXT)
        elif cut:
            logger.error("omp's file of session %s has lost its end", session_id)
            self._emit_notice(MEMORY_CUT, _MEMORY_CUT_TEXT)
            self._remember_end()  # said once

    def _open_later(self, persisted: dict, exc: Exception) -> None:
        """The daemon starts, and the session cannot be opened now: the chat
        is there with what it has, and the next message or setting opens the
        same session. Only `/new` or an answer that refuses it ends it."""
        sid = persisted["sessionId"]
        transcript = _find_transcript(persisted["transcript"])
        logger.error("session %s could not be opened at the start: %s", sid, exc)
        with self._lock:
            self._to_open = {"sessionId": sid, "transcript": str(transcript), "source": "restart"}
            self._shut_since = self._shut_since or _now_iso()
            self._sink = sink = acp_chat_events.ChatEventSink.appending(transcript, sid)
            self._mapper.set_session_id(sid)
            self._preview = acp_chat_events.PreviewEventSink.beside(sink.path, sid)
        self._open_journal(self._resume_source, sink, sid)
        self._emit_error("process_exit", f"restart failed: {exc}")

    def _remember_end(self) -> None:
        """The last message omp has written down, for `_memory_is_cut`."""
        path, sid = self._omp_session_file(), self._session_id
        last = _last_message_id(path) if path is not None else None
        if last and sid:
            self._write_persisted({"nativeEnd": {"sessionId": sid, "id": last}})

    def _memory_is_cut(self, session_id: str) -> bool:
        """The last message omp once had is not in its file any more. Not the
        size: a file may be written anew and lose nothing. False when nobody
        can tell."""
        known = _read_json_object(self.persist_file).get("nativeEnd")
        if not isinstance(known, dict) or known.get("sessionId") != session_id or not known.get("id"):
            return False
        path = self._omp_session_file(session_id)
        return path is not None and _has_message(path, str(known["id"])) is False

    def _tell_new_chat(self) -> None:
        """This conversation has just begun: its settings are those the next
        new one begins with."""
        with self._lock:
            options = json.loads(json.dumps(self._config_options))
        self.note_new_chat(options)

    def note_new_chat(self, options: list[dict]) -> None:
        """So that MC can say what a chat has that nobody has written to: its
        own program starts with the first message."""
        with self._lock:
            self._new_chat = options
        self._write_state()

    def _earlier_chat_exists(self) -> bool:
        """True when the sessions tree holds an earlier CHAT: MC's copy (header
        `bridge: "acp"`) without a `taskId`, in any session folder under the
        root or its `.mc/`. A task's copy is no earlier chat, omp's own files
        are not MC's chat, and a brand-new agent has neither — no card then.
        Read-only, never follows a symlink, never raises."""
        root = self._sessions_dir.parent
        try:
            folders = sorted(p for p in root.iterdir()
                             if not p.name.startswith(".") and not p.is_symlink() and p.is_dir())
        except OSError:
            return False
        for folder in folders:
            for place in (folder / acp_chat_events.MC_SINK_DIRNAME, folder):
                try:
                    if place.is_symlink() or not place.is_dir():
                        continue
                    names = sorted(place.iterdir())
                except OSError:
                    continue
                for path in names:
                    if path.name.startswith(".") or not path.name.endswith(".jsonl") \
                            or path.is_symlink():
                        continue
                    header = acp_chat_events.session_header(path)
                    if acp_chat_events.is_mc_header(header) and not header.get("taskId"):
                        return True
        return False

    @contextlib.contextmanager
    def _muted_replay(self) -> Iterator[None]:
        """Mute the chat while omp replays a session it loads.

        The ACP client handles stdout strictly in order on its reader thread
        and calls the event callbacks synchronously; omp replies to
        `session/load` only after the last replayed update. So everything
        `_on_event` sees inside this block is replay: only state updates are
        applied (`_STATE_UPDATES`), nothing goes through the mapper.

        Every caller of `_connect` gets this — start() after a daemon
        restart AND `_restart_child` after a crash of the omp child, where
        the transcript is the one the chat already shows (before S1-R2 the
        reload appended every old tool line to it a second time).

        `finally`: the switch also closes when the load fails, or the next
        session's turns would be muted for good. After it, no turn is in
        flight, so the mapper's turn buffers are emptied: the next card
        (queue_lost, session_reset, ...) must never carry a thought that
        was open before the load (#902 flushes a thought before a card)."""
        with self._lock:
            self._replaying = True
            self._replayed = {}
        try:
            yield
        finally:
            with self._lock:
                self._replaying = False
                counts, self._replayed = self._replayed, {}
            self._mapper.begin_turn()
            muted = {k: v for k, v in counts.items() if k not in _STATE_UPDATES}
            kept = {k: v for k, v in counts.items() if k in _STATE_UPDATES}
            logger.info(
                "load replayed %d updates (muted): %s%s",
                sum(counts.values()), _format_counts(muted) or "none",
                f"; applied as state: {_format_counts(kept)}" if kept else "",
            )

    def _since_ids(self) -> Optional[str]:
        """Since when every message with an id is on record here. The state
        mirror says who wrote it last: a daemon from before the ids (an older
        image, also one that ran in between) leaves no `messageIds`, and what
        it took nobody knows any more."""
        if self._ids_since is not _NOT_LOOKED:
            return self._ids_since
        if not os.path.lexists(self.state_file):
            # Nobody ran here before, unless there is a book of ids.
            book = self._state_dir / acp_chat_delivery.FILENAME
            return _now_iso() if os.path.lexists(book) else None
        said = _read_json_object(self.state_file)
        if said.get("messageIds") is not True:
            return _now_iso()
        since = said.get("idsSince")
        if said.get("idsKept") is True and not os.path.lexists(self._state_dir / acp_chat_delivery.FILENAME):
            return _now_iso()  # there was a book, and it is gone
        return since if isinstance(since, str) else None

    def _previous_queue(self) -> list[dict]:
        """The jobs a previous daemon was holding, from its state mirror.
        Never blocks (a FIFO in its place on the mount), never raises."""
        queue = _read_json_object(self.state_file).get("queue")
        return [j for j in queue if isinstance(j, dict)] if isinstance(queue, list) else []

    def _was_withdrawn(self, message_id: Any) -> bool:
        """Taken back while nobody had the chat open: nothing is lost."""
        if acp_chat_delivery.message_id_of(message_id) is None:
            return False
        row = self._ledger_on_disk().get(message_id)
        return row is not None and row.get("reason") == acp_chat_delivery.WITHDRAWN

    def _previous_current(self) -> Optional[dict]:
        """The job a previous daemon was running when it stopped: the state
        mirror's `current` while `busy` was true. `{}` when it was busy but
        names no job (an image before S1-R5 wrote no `current`) — None when
        it was idle, or the mirror is missing or unreadable. An
        `interrupted` job a start before could not report yet comes first
        (no prompt is served before start() returns, so both cannot be
        set). Never blocks, never raises."""
        state = _read_json_object(self.state_file)
        pending = state.get("interrupted")
        if isinstance(pending, dict):
            return dict(pending)
        if state.get("busy") is not True:
            return None
        current = state.get("current")
        return dict(current) if isinstance(current, dict) else {}

    def _report_interrupted_turn(self, current: dict) -> None:
        """One card for the reply a restart cut off. It offers the text
        (`retryText`) only when the operator wrote it and the mirror kept all
        of it; nothing is ever sent again on its own — not here, not
        anywhere in start(). Only for the operator's turn does the card say
        that nothing was resent: a task hermes-bridge dispatched comes again
        on its own, and an older image did not say who wrote the turn."""
        turn = current.get("turn")
        detail = f"turn {turn}" if isinstance(turn, int) and not isinstance(turn, bool) \
            else "turn unknown"
        by_operator = current.get("kind") == "prompt" \
            and current.get("origin") == ORIGIN_OPERATOR
        self._emit_error(
            TURN_INTERRUPTED, detail,
            text=_TURN_INTERRUPTED_TEXT if by_operator else _TURN_INTERRUPTED_NEUTRAL_TEXT,
            data=retry_data(current.get("text"), current.get("ran") is True) if by_operator else None,
        )

    def _previous_resets(self) -> list[dict]:
        """`resets` of a previous daemon's state mirror — only rows in the
        shape this daemon writes (`_clean_reset_row`), at most
        RESET_HISTORY_MAX. Never raises."""
        rows = _read_json_object(self.state_file).get("resets")
        if not isinstance(rows, list):
            return []
        cleaned = (_clean_reset_row(r) for r in rows[-RESET_HISTORY_MAX:])
        return [r for r in cleaned if r is not None]

    def _record_reset(self, via: str, outcome: str, *, previous: Any = None,
                      current: Any = None, reason: Optional[str] = None,
                      request_id: Any = None, kept: Optional[bool] = None) -> None:
        """One row of `resets` (the mirror is written by the caller's next
        `_write_state`). Every field in the shape `_clean_reset_row` keeps;
        a value of another shape is left out, never stored."""
        row = _clean_reset_row({
            "id": uuid.uuid4().hex[:16], "at": _now_iso(), "via": via,
            "outcome": outcome, "previousSessionId": previous, "sessionId": current,
            "reason": reason, "requestId": _request_id_of(request_id), "kept": kept,
        }, partial=True)
        if row is None:
            return
        with self._lock:
            self._resets = [*self._resets, row][-RESET_HISTORY_MAX:]

    def _note_new_conversation(self, previous: Optional[str], current: str, via: str,
                               reason: Optional[str] = None,
                               previous_copy: Optional[Path] = None,
                               request_id: Optional[str] = None) -> None:
        """A new conversation replaced `previous` (incident 21.10.2026).

        Always a row in `resets` and a log line — the backend turns the row
        into an activity event. The card (`new_conversation`, the FIRST line
        of the new transcript) whenever there WAS a previous conversation;
        it promises "the previous one is saved" only while that copy is on
        disk (`kept`) — without it, it still says that a new one began: no
        reset is silent. Called right after the switch, before the model pin
        can write a notice of its own."""
        kept = False
        if previous_copy is not None:
            try:
                kept = previous_copy.is_file()
            except OSError:
                kept = False
        request_id = _request_id_of(request_id)
        self._record_reset(via, RESET_DONE, previous=previous, current=current,
                           reason=reason, request_id=request_id,
                           kept=kept if previous else None)
        logger.info("new conversation %s (was %s) via %s%s%s", current, previous or "none",
                    via, f" — {reason}" if reason else "",
                    f" — request {request_id}" if request_id else " — no request id")
        if not previous or previous == current:
            return
        self._emit_notice(
            NEW_CONVERSATION,
            _NEW_CONVERSATION_TEXT if kept else _NEW_CONVERSATION_NOT_KEPT_TEXT,
            {"previous": previous, "current": current, "via": via, "reason": reason,
             "kept": kept, "requestId": request_id},
        )

    def _previous_elicitations(self) -> list[str]:
        """Card ids a previous daemon still held open, from its state mirror."""
        rows = _read_json_object(self.state_file).get("elicitations")
        if not isinstance(rows, list):
            return []
        return [str(r["id"]) for r in rows
                if isinstance(r, dict) and isinstance(r.get("id"), str) and r["id"]]

    def _report_lost_queue(self, lost: list[dict]) -> None:
        """One card naming what a restart dropped — the operator typed it and
        must see that it never ran (spec: the queue is in memory only). A
        `/new` that was running when the daemon stopped is listed first."""
        texts = ["/new" if j.get("kind") == "new_session" else str(j.get("text") or "")
                 for j in lost]
        listed = "\n".join(f"- {t}" for t in texts if t)
        self._emit_error(
            "queue_lost", f"{len(lost)} queued job(s) dropped by a chat restart",
            text=f"The chat restarted — {len(lost)} queued message(s) were not sent:\n{listed}",
        )

    def _pin_model(self) -> Optional[dict]:
        """Pin the session to the MC model (twin of bridge.py's #483 fix).

        `omp acp` inherits the bridge environment; OPENAI_API_KEY activates
        omp's BUILT-IN openai provider, and without an explicit selector a
        fresh session opens on openai/gpt-5.5 with the shim key — live
        14.09.2026 the first chat turn after a container recreate answered
        "401 Incorrect API key provided: sk-noauth". launch-omp.sh always
        passes --model, bridge.py sets it per task session; the chat daemon
        has to do the same on every session/new and session/load. A refused
        pin is a chat-visible error, not a crash: the daemon still serves
        state/cancel, and the operator sees WHY in the chat.

        Returns the `config` answer (None when there was nothing to pin) —
        a chat switch has to know whether the model it asked for runs."""
        previous = self._model
        fresh = self._resolve_selector()
        if fresh:
            self._followed = fresh
        wanted = fresh or previous
        if not wanted:
            return None
        with self._lock:
            options = json.loads(json.dumps(self._config_options))
        offered = acp_model.offered_models(options)
        value, replaced = acp_model.choose_model(wanted, options)
        if replaced is None and previous and previous != value and offered \
                and previous not in offered:
            # The selector moved on (runtime switch) and the old one is gone:
            # the operator saw the old model in this chat — say so once.
            replaced = previous
        self._model = value
        answer = self.config("model", value)
        if replaced and answer.get("ok"):
            self._emit_notice(
                acp_model.MODEL_FALLBACK_CODE,
                f"Previously chosen model {acp_model.display_name(replaced)} is "
                f"not available anymore — using {acp_model.display_name(value)}.",
                {"previous": acp_model.display_name(replaced),
                 "current": acp_model.display_name(value)},
            )
        return answer

    def pick_model(self, value: Any) -> dict:
        """A model picked from outside (the socket `config` op: MC's
        model-only chat switch, the composer's model chip). Once the session
        runs it, it is an explicit pin: the selector no longer moves this
        chat (`_follow_runtime_model`), and a fresh child is launched on it.
        A refused pick changes nothing — the chat keeps following."""
        answer = self.config("model", value)
        if answer.get("ok") and isinstance(value, str) and value.strip():
            with self._lock:
                self._model, self._model_resolver = value.strip(), None
            self._remember_pick()
        return answer

    # -- what the operator chose ------------------------------------------------

    def _read_choices(self) -> None:
        """From the pointer's file. Without them (an image before this one)
        the mode the last daemon showed: a plan mode that is on while MC is
        updated stays on. A picked model holds as long as the agent's own
        model is the one it was picked over; after a switch of the runtime
        the chat follows, as ever."""
        held = _read_json_object(self.persist_file).get("choices")
        if not isinstance(held, dict):
            options = _read_json_object(self.state_file).get("configOptions")
            mode = next((o.get("currentValue") for o in options or [] if isinstance(o, dict) and o.get("id") == "mode"),
                        None) if isinstance(options, list) else None
            held = {"mode": mode} if isinstance(mode, str) else {}
        self._choices = held
        pick = held.get("model")
        if isinstance(pick, dict) and isinstance(pick.get("value"), str) and self._model_resolver is not None \
                and pick.get("over") == self._resolve_selector():
            self._model, self._model_resolver = pick["value"], None
        elif pick is not None:
            self._choose(model=None)  # for good: the runtime may come back, the pick does not

    def _choose(self, **choices: Any) -> bool:
        """Remembered at once; None forgets one. Never touches the pointer
        beside it: during a chat switch that still names the old session.
        False: the disk did not take it, so it ends with this daemon."""
        with self._lock:
            kept = {k: v for k, v in {**self._choices, **choices}.items() if v is not None}
            if self._closed or kept == self._choices:
                return True
            self._choices = kept
            payload = {**_read_json_object(self.persist_file), "choices": kept}
            tmp = self.persist_file.with_suffix(".json.tmp")
            try:
                self.persist_file.parent.mkdir(parents=True, exist_ok=True)
                with open(tmp, "w", encoding="utf-8") as fh:
                    json.dump(payload, fh, ensure_ascii=False)
                os.replace(tmp, self.persist_file)
            except OSError:
                logger.warning("the operator's choices are not persisted: %s", self.persist_file)
                return False
        return True

    def _remember_pick(self) -> None:
        """The model this session runs, when it is an explicit pin."""
        over = None
        if self._own_resolver is not None:
            try:
                over = (self._own_resolver() or "").strip() or None
            except Exception:  # noqa: BLE001 — unknown: the pick ends with this daemon
                logger.warning("model resolver failed", exc_info=True)
        self._choose(model={"value": self._model, "over": over} if self._model_resolver is None and over else None)

    def _as_chosen(self) -> None:
        """A session was opened: set again what it has forgotten."""
        level, option = self._choices.get("thinking"), self._thinking_option_id()
        # A level this model does not know is no fault to show at every opening.
        known = {v.get("value") for o in self._config_options if o.get("id") == option
                 for v in o.get("options") or [] if isinstance(v, dict)}
        if level in known and self._config_value(option) not in (None, level):
            with self._config_lock:
                if not self._config_locked(option, level, quiet=True).get("ok"):
                    self._choose(thinking=None)
        self._confirm_mode()

    def _confirm_mode(self) -> Optional[str]:
        """The chosen mode, on in THIS session of THIS child by the agent's
        own word. None: it is. Else why not. Only for plan mode that matters:
        an agent that acts where a plan was wanted cannot be undone."""
        with self._config_lock:
            why = self._ask_for_mode()
            if self._choices.get("mode") != PLAN_MODE:
                with self._lock:  # asked once; nothing waits for the answer
                    self._mode_in = (self._client, self._session_id)
        if why is None or self._choices.get("mode") != PLAN_MODE:
            return None
        with self._lock:
            sid, shown = self._session_id, self._config_value("mode")
        if shown is not None and shown != PLAN_MODE:
            # Today's chat follows these lines: its switch goes off.
            self._emit_transcript(self._mapper.map_update(
                {"sessionId": sid, "update": {"sessionUpdate": "current_mode_update", "currentModeId": shown}}))
        return why

    def _ask_for_mode(self) -> Optional[str]:
        """Caller holds `_config_lock`."""
        with self._lock:
            client, sid = self._client, self._session_id
            here, wanted = (client, sid), self._choices.get("mode")
            if client is None or not sid or self._mode_in == here:
                return None
            if wanted is None:
                self._mode_in = here  # nobody has chosen; what it says now counts
                return None
            self._mode_said = None
        if self._config_value("mode") is None:
            return "the agent offers no plan mode now"
        try:
            with self._asks():
                reply = self._full_option_set(client.set_config_option(sid, "mode", wanted), "mode")
        except Exception as exc:  # noqa: BLE001
            return f"{exc}" or type(exc).__name__
        said = next((o.get("currentValue") for o in reply or [] if o.get("id") == "mode"), None)
        deadline = time.monotonic() + (MODE_WORD_S if wanted == PLAN_MODE else 0)
        while said is None and time.monotonic() < deadline:
            with self._lock:
                said = self._mode_said[1] if self._mode_said and self._mode_said[0] == here else None
            time.sleep(0.01)
        with self._lock:
            if said is not None:
                for opt in self._config_options:
                    if opt.get("id") == "mode":
                        opt["currentValue"] = said
            if said == wanted:
                self._mode_in = here
        self._write_state()
        return None if said == wanted else f"the agent says its mode is {said}"

    def _heard_mode(self, mode: Any) -> None:
        """The agent named its mode. Where the chosen one was confirmed that
        is a change: it leaves plan mode when the operator approves a plan.
        Before that it is only what a session begins with."""
        with self._lock:
            here = (self._client, self._session_id)
            self._mode_said = (here, mode)
            confirmed = self._mode_in == here
        if confirmed and isinstance(mode, str):
            self._choose(mode=mode)

    def _resolve_selector(self) -> Optional[str]:
        """The selector omp.env names now; None without a resolver (an
        explicit pin) or when it cannot be read (the last one stays)."""
        if self._model_resolver is None:
            return None
        try:
            return (self._model_resolver() or "").strip() or None
        except Exception:  # noqa: BLE001 — an unreadable env file keeps the last selector
            logger.warning("model resolver failed; keeping %s", self._model, exc_info=True)
            return None

    def _follow_runtime_model(self) -> None:
        """Start of a turn: the runtime's model moved on while this session
        was open (live 16.12.2026: a chat loaded on the 13th asked for the
        old model by name until the 16th — the pin only ran on session/new
        and session/load). An explicit pin (no resolver) never moves.

        The child offers the new model -> re-pin in place. It does not (its
        registry is the snapshot of its start; omp 18.14.2 answers `Unknown
        ACP model`) -> a fresh child launched on the new model loads the same
        session and takes over; the old child goes only after that worked.
        One attempt per new selector: a refused move keeps the old child and
        is not retried every turn."""
        fresh = self._resolve_selector()
        if not fresh or fresh == self._followed:
            return
        with self._lock:
            options = json.loads(json.dumps(self._config_options))
            sid = self._session_id
        offered = acp_model.offered_models(options)
        if fresh in offered and self._child_alias(fresh):
            # Offered now only because a later render made it the model —
            # in THIS child it is still the alias entry (a copy of the old
            # model's). A fresh child has it as the model (review #1179).
            offered = [v for v in offered if v != fresh]
        if not offered or fresh in offered:
            logger.info("runtime model is now %s — re-pinning the open session", fresh)
            self._pin_model()
            return
        before, self._followed = self._followed, fresh
        if sid is None:
            return
        logger.info("runtime model is now %s, the omp child does not offer it — "
                    "moving session %s to a fresh child", fresh, sid)
        moving = self._begin_move()
        try:
            client = self._new_client()
            if moving is not None and moving["over"]:
                client.close()
                raise acp_client.ACPError(moving["over"])
        except Exception as exc:  # noqa: BLE001 — the old child keeps serving
            logger.warning("fresh child for %s failed to start: %s", fresh, exc)
            self._move_failed(moving, before, fresh, exc)
            return
        if not self._freeze_child(sid):
            client.close()
            self._end_move(moving)
            self._followed = before  # not now; the next turn tries again
            return
        try:
            client = self._load_session(client, sid)
            over = self._end_move(moving)
            if over:
                raise acp_client.ACPError(over)
        except Exception as exc:  # noqa: BLE001 — the old child keeps serving
            logger.warning("fresh child could not load %s on %s: %s", sid, fresh, exc)
            try:
                client.close()
            except Exception:  # noqa: BLE001
                pass
            self._wake_child(sid)
            self._move_failed(moving, before, fresh, exc)
            return
        with self._lock:
            old, self._client = self._client, client
        if self._frozen is not None:
            # Killed, not woken: at its own end omp writes one more line into
            # the session (measured), behind the back of the new process.
            os.kill(self._frozen, signal.SIGKILL)
            self._frozen = None
        if old is not None and old is not client:
            try:
                old.close()
            except Exception:  # noqa: BLE001 — the old child goes either way
                pass
        if self._sink is not None:
            self._open_journal("model_change", self._sink, sid)
        self._absorb_session_result(getattr(client, "last_session_result", None))
        self._pin_model()
        self._as_chosen()

    def _begin_move(self) -> Optional[dict]:
        """With the journal a model change has a limit, and Stop ends it."""
        if self._journal is None:
            return None
        moving = {"client": None, "over": None}
        timer = threading.Timer(MODEL_CHANGE_S, self._give_up_move, args=(
            moving, f"no answer within {MODEL_CHANGE_S:g} s"))
        timer.daemon = True
        moving["timer"] = timer
        with self._lock:
            self._moving = moving
        timer.start()
        return moving

    def _give_up_move(self, moving: dict, why: str) -> None:
        """End the process a model change tries, whatever it hangs in; the
        worker sees `over` and goes back to the old one. Any thread."""
        with self._lock:
            if moving is not self._moving or moving["over"]:
                return
            moving["over"] = why
            client = moving["client"]
        if client is None:
            return
        client._closed = True  # it may not start another process
        proc = getattr(client, "_proc", None)
        if proc is not None:
            proc.kill()
        wake = getattr(client, "_wake_all", None)
        if wake is not None:
            wake()

    def _end_move(self, moving: Optional[dict]) -> Optional[str]:
        """The change is decided: nobody can give it up any more. Returns why
        it was given up, or None."""
        if moving is None:
            return None
        moving["timer"].cancel()
        with self._lock:
            if self._moving is moving:
                self._moving = None
            return moving["over"]

    def _move_failed(self, moving: Optional[dict], before: Optional[str], wanted: str,
                     exc: Exception) -> None:
        """Say why the conversation goes on with the old model."""
        over = self._end_move(moving)
        if moving is None:
            return
        if over == _MOVE_STOPPED:
            self._followed = before  # the operator's wish, not a failure
            return
        self._emit_notice(
            MODEL_CHANGE_TIMEOUT if over else MODEL_CHANGE_FAILED,
            f"The model could not be changed to {wanted} ({over or exc}). "
            "The conversation goes on with the model it had.",
            {"previous": self._config_value("model") or before, "current": wanted,
             "reason": over or f"{exc}"[:300]})

    def _freeze_child(self, session_id: str) -> bool:
        """Before a new child may try the session (with the lock: one session,
        one process): the old one is stopped by a signal and can do nothing
        from then on. It is not ended, because if the new one cannot open the
        conversation the old one goes on with it, on the model it has
        (measured: woken, it answers as if nothing had been). False when it
        cannot be stopped; without a lock or a process there is nothing to
        do."""
        pid = getattr(getattr(self._client, "_proc", None), "pid", None)
        if self._session_lock is None or pid is None:
            return True
        # Its helpers end now: they would go on without anybody to report to.
        problem = self._end_background_jobs() if self._jobs_command is not None else None
        if problem is not None:
            logger.warning("the session stays where it is: %s", problem)
            return False
        if self._jobs_command is not None:
            self._journal_do("helpers_gone", "stopped")
        try:
            os.kill(pid, signal.SIGSTOP)
            deadline = time.monotonic() + 1.0
            while not chat_session_lock.is_frozen(pid):
                if time.monotonic() > deadline:
                    raise OSError(f"process {pid} does not stop")
                time.sleep(0.01)
        except OSError as exc:
            logger.warning("the session stays where it is: %s", exc)
            os.kill(pid, signal.SIGCONT)
            return False
        self._frozen = pid
        self._session_lock.give_back(session_id)
        return True

    def _wake_child(self, session_id: str) -> None:
        """The new child is gone; the old one has the session again."""
        pid, self._frozen = self._frozen, None
        if pid is None:
            return
        try:
            self._claim(self._client, session_id)
        except chat_session_lock.SessionHeld:
            # Somebody else took it meanwhile: the old one may not go on
            # with it, and nobody would ever wake it.
            os.kill(pid, signal.SIGKILL)
            raise
        os.kill(pid, signal.SIGCONT)

    def _reopen(self, client: Any, session_id: str) -> None:
        """Open a stored session in `client`: without a replay where the
        journal is on and the agent offers it, else (or when that fails)
        with `session/load`, whose errors the callers know."""
        self._claim(client, session_id)
        try:
            if self._journal is not None and getattr(client, "can_resume", False):
                try:
                    client.resume_session(session_id, self._cwd)
                    return
                except Exception as exc:  # noqa: BLE001 — the load says what is wrong
                    logger.info("session/resume of %s failed (%s) — loading it", session_id, exc)
            client.load_session(session_id, self._cwd)
        except Exception:
            if self._session_lock is not None:
                self._session_lock.give_back(session_id)  # refused: not open here
            raise

    @staticmethod
    def _broke_off(client: Any, exc: Optional[BaseException]) -> bool:
        """The child died or did not answer: that says nothing about the
        session. An answer that refuses it does."""
        proc = getattr(client, "_proc", None)
        return isinstance(exc, acp_client.ACPTimeout) or (proc is not None and proc.poll() is not None)

    def _load_session(self, client: Any, session_id: str) -> Any:
        """`session/load` (replay muted) — once more on a fresh child when the
        first one died over it, and healed once when omp refuses it on
        a gone MC model. Returns the child that holds the session: `client`,
        or the fresh one that replaced it (then `client` is closed). Raises
        the load's error when it cannot be healed."""
        try:
            with self._muted_replay():
                self._reopen(client, session_id)
            return client
        except chat_session_lock.SessionHeld:
            raise
        except Exception as exc:  # noqa: BLE001 — the caller decides what a failed load means
            if self._broke_off(client, exc):
                return self._load_on_another(client, session_id, exc)
            healed = self._heal_gone_model(client, session_id, exc)
            if healed is None:
                raise
            return healed

    def _load_on_another(self, client: Any, session_id: str, error: Exception) -> Any:
        logger.warning("the child broke off while loading %s (%s) — once more on a fresh one", session_id, error)
        try:
            client.close()
        except Exception:  # noqa: BLE001
            pass
        try:
            fresh = self._new_client()
        except Exception as exc:
            raise SessionNotOpened(f"{exc}") from exc
        try:
            with self._muted_replay():
                self._reopen(fresh, session_id)
        except Exception as exc:
            broke_off = self._broke_off(fresh, exc)
            fresh.close()
            if broke_off:
                raise SessionNotOpened(f"{exc}") from exc
            raise
        return fresh

    def _heal_gone_model(self, client: Any, session_id: str, error: Exception) -> Any:
        """omp refused the load: `Could not restore model mc-openai/<id>` —
        the session last ran on a model the runtime no longer serves, and the
        child's registry (models.yml at its start) does not name it. #1174's
        `--model` does not help (omp 18.14.2, real binary). The cure omp
        takes: `<id>` as an alias of the current endpoint in models.yml
        (model_alias), a fresh child that reads it loads the session, and the
        caller pins the runtime's model right after (`_pin_model`).

        None when it is not ours to heal (another provider, no profile
        folder, a models.yml MC did not render) or the fresh child still
        refuses — the caller's card then says why, as before. One fresh
        child per failed load, never a loop."""
        if self._driver != "omp" or self._models_dir is None:
            return None
        selector = missing_model(f"{error}")
        model_id = model_alias.restorable_id(selector)
        if model_id is None:
            return None
        if not model_alias.add_alias(self._models_dir, model_id):
            logger.warning("session %s ran on %s, which could not be added as an alias",
                           session_id, selector)
            return None
        logger.info("session %s ran on %s, which is gone — added as an alias of the "
                    "current endpoint, loading it on a fresh child", session_id, selector)
        try:
            fresh = self._new_client()
        except Exception as exc:  # noqa: BLE001 — the caller's way goes on
            logger.warning("fresh child for the alias of %s failed to start: %s", selector, exc)
            return None
        try:
            with self._muted_replay():
                self._reopen(fresh, session_id)
        except Exception as exc:  # noqa: BLE001 — the caller's card says why
            logger.warning("session %s still not loadable with the alias %s: %s",
                           session_id, selector, exc)
            try:
                fresh.close()
            except Exception:  # noqa: BLE001
                pass
            return None
        if fresh is not client:
            try:
                client.close()
            except Exception:  # noqa: BLE001 — the old child goes either way
                pass
        return fresh

    def _child_alias(self, selector: Any) -> bool:
        """`selector` was an alias in models.yml when the running child read
        it (its start snapshot)."""
        model_id = model_alias.restorable_id(selector if isinstance(selector, str) else None)
        aliases = getattr(self._client, "_mc_start_aliases", None)
        return bool(model_id and aliases and model_id in aliases)

    def _is_alias(self, selector: Any) -> bool:
        """An alias entry, never a model to run: in the running child's
        start snapshot, or in today's list (unless it is the runtime's
        selector)."""
        if self._driver != "omp" or self._models_dir is None or not isinstance(selector, str):
            return False
        if self._child_alias(selector):
            return True
        model_id = model_alias.restorable_id(selector.strip())
        return bool(model_id) and model_id in model_alias.read_aliases(self._models_dir) \
            and selector.strip() != self._resolve_selector()

    def _shown_options(self, options: list) -> list:
        """The option set without the model aliases (model_alias): an alias
        restores an old session, it is never a model to run — the engine
        does not serve its id. The runtime's selector is never hidden."""
        if self._driver != "omp" or self._models_dir is None:
            return options
        aliases = model_alias.read_aliases(self._models_dir)
        if not aliases:
            return options
        return model_alias.hide_aliases(options, aliases, keep=self._resolve_selector())

    def close(self) -> None:
        with self._lock:
            self._closed = True
            self._not_again_locked()
            client, moving = self._client, self._moving
            pump, self._pump = self._pump, None
            for sink in {id(s): s for s in [*self._copies_waiting, self._sink] if s is not None}.values():
                if not sink.retry():
                    logger.error("the chat copy misses its last %d line(s)", len(sink._waiting))
        # A try for this chat ends with it; after `_closed`, so that none begins behind this.
        acp_chat_title.MAKER.cancel(only=self)
        if moving is not None:
            self._give_up_move(moving, _MOVE_STOPPED)
        if pump is not None:
            pump.stop()
        if self._journal is not None:
            try:
                self._journal.close()
            except Exception:  # noqa: BLE001
                logger.exception("journal: close failed")
        if client is not None:
            try:
                client.close()
            except Exception:  # noqa: BLE001 — shutdown is best-effort
                pass
        if self._session_lock is not None:
            self._session_lock.close()

    # ------------------------------------------------------------------
    # control ops (the socket protocol)
    # ------------------------------------------------------------------

    def prompt(self, text: str, mode: str = MODE_NOW, origin: Any = None,
               context: Any = None, message_id: Any = None) -> dict:
        """Start ONE turn — or, with `mode="queue"` while a turn runs, hold
        the message and run it when that turn ends. Returns immediately; turns
        run in the worker.

        `origin`: who wrote it — ORIGIN_OPERATOR, "task"/"nudge", or nothing
        (unknown). Only the operator's text is ever offered to send again
        (`_origin_of`). A busy refusal of a wake-up ("nudge") is quiet — its
        caller retries; everyone else (also "task") gets one `busy` card.

        `context`: MC's run-context block (see CONTEXT_MAX_CHARS) — the model
        reads it in front of `text`, the chat shows `text` alone. Anything
        that is not a non-empty string is no context.

        `message_id`: the sender's id of this message (acp_chat_delivery).
        The same id again is answered with the state of the first delivery
        (`duplicate: true`) and not run — unless that one never reached the
        agent or broke off: then it is the next attempt. Every accepted
        message with an id is answered with its `delivery`. Without an id
        nothing is recorded and every call is a message of its own."""
        acp_chat_title.MAKER.cancel()  # somebody waits at the model now
        with self._lock:
            if self._early is not None and not self._closed:
                text = str(text or "")
                if (mode or MODE_NOW) not in _MODES:
                    return {"ok": False, "error": "bad_mode", "detail": str(mode)}
                if message_id is not None and acp_chat_delivery.message_id_of(message_id) is None:
                    return {"ok": False, "error": "bad_message_id"}
                if self._early_kept.taken_over():
                    self._early = []  # another daemon said they were not sent
                known = self._known_early(message_id, text) or self.ended_on_its_way(message_id, text)
                if known is not None:
                    return known
                if self._held:
                    return {"ok": False, "error": SESSION_HELD}
                if len(self._early) >= MAX_QUEUE:
                    return {"ok": False, "error": "queue_full"}
                refused = self.keep_early(text, message_id)
                if refused is not None:
                    return refused
                self._early.append({"text": text, "origin": origin, "context": context,
                                    "message_id": message_id})
                return self.early_accepted(message_id)
        return self._prompt_now(text, mode, origin, context, message_id)

    def end_ahead(self, mine: Collection[str], others: Collection[str]) -> None:
        """A Stop has named these messages too. Those nobody here has seen are
        on their way: they were there when it was pressed. Caller holds `_lock`."""
        now = time.monotonic()
        self._ended_ahead = {i: e for i, e in self._ended_ahead.items() if now - e[0] < ON_ITS_WAY_S}
        for message_id in {*mine, *others}:
            if self._deliveries.get(message_id) is None and self._early_kept.get(message_id) is None:
                self._ended_ahead[message_id] = now, _fate(message_id, mine, others)

    def ended_on_its_way(self, message_id: Optional[str], text: str) -> Optional[dict]:
        """The answer to such a message: another's is taken and lost to the
        Stop at once, so it can be sent again; one's own is refused as taken
        back. None: it is none. Caller holds `_lock`."""
        at, fate = self._ended_ahead.pop(message_id, (None, "")) if message_id is not None else (None, "")
        if at is None or time.monotonic() - at >= ON_ITS_WAY_S:
            return None
        early = self._session_id is None or self._early is not None
        refused = self.keep_early(text, message_id) if early else self._accept_locked(message_id, text)
        if refused is not None:
            return refused
        try:
            if fate == "back":
                acp_chat_delivery.taken_back.keep(self._state_dir, message_id, text)
                if early:
                    self._early_kept.withdraw(message_id)
                    return _withdrawn(message_id, _early_delivery(self._early_kept.get(message_id)))
                return _withdrawn(message_id, acp_chat_delivery.public(
                    self._deliveries.withdraw(message_id, acp_chat_delivery.digest_of(text))))
            if early:
                self._early_kept.stop(message_id)
                return {"ok": True, "messageId": message_id, "delivery": _early_delivery(self._early_kept.get(message_id))}
        except acp_chat_delivery.NotRecorded as exc:
            logger.error("message %s, named by a Stop, is not on record: %s", message_id, exc)
            return {"ok": False, "error": "not_recorded", "messageId": message_id, "detail": f"{exc}"}
        self._deliveries.finish(message_id, acp_chat_delivery.CANCELLED)
        return {"ok": True, "messageId": message_id, "delivery": acp_chat_delivery.public(self._deliveries.get(message_id))}

    def early_accepted(self, message_id: Optional[str]) -> dict:
        """The answer to a message that runs once the session is open."""
        kept = self._early_kept.get(message_id)
        return {"ok": True, "opening": True, "queued": True, **(
            {"messageId": message_id, "delivery": self._early_state(kept)} if kept else {})}

    def _early_state(self, kept: dict) -> dict:
        """The first one waits for no turn: it begins as soon as the process
        is there. The ones behind it wait."""
        said = _early_delivery(kept)
        first = next(iter(self._early_kept.waiting()), None)
        return {**said, "state": "starting"} if kept is first and not self._early_kept.begun else said

    def _prompt_now(self, text: str, mode: str = MODE_NOW, origin: Any = None,
                    context: Any = None, message_id: Any = None) -> dict:
        text = str(text or "")
        mode = mode or MODE_NOW
        origin = _origin_of(origin)
        context = _context_of(context)
        if mode not in _MODES:
            return {"ok": False, "error": "bad_mode", "detail": str(mode)}
        if message_id is not None and acp_chat_delivery.message_id_of(message_id) is None:
            return {"ok": False, "error": "bad_message_id"}
        with self._lock:
            repeat = self._repeat_locked(message_id, text) or self.ended_on_its_way(message_id, text)
            if repeat is not None:
                return repeat
            answer, job = self._take_prompt_locked(text, mode, origin, context, message_id)
            row = self._deliveries.get(message_id) if message_id is not None else None
            if answer.get("ok") and row is not None:
                answer.update(messageId=message_id, delivery=acp_chat_delivery.public(row))
        if job is not None:
            self._write_state()
            self._spawn(job)
        return answer

    def _repeat_locked(self, message_id: Optional[str], text: str) -> Optional[dict]:
        """The answer to an id this chat already knows and will not deliver
        again; None for a new message or a new attempt. Caller holds `_lock`."""
        if message_id is None or self._closed:
            return None
        row = self._deliveries.get(message_id)
        if row is None:
            return None
        if row.get("reason") == acp_chat_delivery.WITHDRAWN:
            return _withdrawn(message_id, acp_chat_delivery.public(row))
        if row["digest"] != acp_chat_delivery.digest_of(text):
            # Another text under a used id: answering "already delivered"
            # would swallow it, running it would break the promise.
            return {"ok": False, "error": "message_id_conflict"}
        if acp_chat_delivery.may_deliver_again(row):
            return None
        return {"ok": True, "duplicate": True, "messageId": message_id,
                "delivery": acp_chat_delivery.public(row)}

    def _accept_locked(self, message_id: Optional[str], text: str) -> Optional[dict]:
        """Record an accepted message as `queued`. A refusal when that cannot
        be written: a message nobody can account for is not taken. Caller
        holds `_lock`."""
        if message_id is None:
            return None
        kept = self._early_kept.get(message_id)
        if kept is not None and kept["attempt"] > 1 and self._deliveries.get(message_id) is None:
            # A Stop ended it before the session was open, and then it was
            # sent again: this is the second attempt.
            self._record_stopped(kept)
        try:
            self._deliveries.accept(message_id, text)
        except acp_chat_delivery.NotRecorded as exc:
            logger.error("message %s refused: %s", message_id, exc)
            return {"ok": False, "error": "not_recorded", "detail": f"{exc}"}
        return None

    def _journal_accepted(self, job: dict, queued: bool) -> dict:
        """The accepted prompt in the journal. A message without an id gets
        one there, so its turn can name it."""
        if self._journal is None or job["kind"] != "prompt":
            return job
        message = job.get("messageId") or job.get("journalId") or f"local-{uuid.uuid4().hex[:12]}"
        self._journal_do("message_accepted", message, job["text"], queued=queued,
                         origin=job.get("origin"), attempt=self._attempt(job.get("messageId")))
        return {**job, "journalId": message}

    def _attempt(self, message_id: Optional[str]) -> int:
        row = self._deliveries.get(message_id) if message_id is not None else None
        return row["attempt"] if row else 1

    def _take_prompt_locked(self, text: str, mode: str, origin: Optional[str],
                            context: Optional[str], message_id: Optional[str],
                            ) -> tuple[dict, Optional[dict]]:
        """prompt() body: the answer, and the job to start now (or None).
        Caller holds `_lock`."""
        held = self._hold_queue_locked()
        # What waits here is held by a Stop, or by an outage that has its own
        # clock. A person who writes sets it going; MC's words never do. After
        # a Stop they run beside it, else the agent would hear nothing from MC
        # until somebody writes. In an outage each would start the program.
        beside = bool(self._queue) and origin in _MC_ORIGINS
        if origin not in _MC_ORIGINS:
            self._held_by_stop, self._probes, self._tries = False, 0, 0
        if self._busy or held or beside and self._outage:
            if (mode == MODE_QUEUE or held) and not self._closed:
                # A switch MC is about to send holds the chat
                # (`_hold_queue_locked`): nothing starts on the old pair,
                # every message waits for the new one.
                return self._enqueue_locked("prompt", text, origin, context=context,
                                            message_id=message_id), None
            if origin in _QUIET_BUSY_ORIGINS:
                # Mission Control's wake-up: its caller (the omp
                # bridge's poll) keeps it pending and tries again on its
                # next poll — nothing is lost, so no card. A card per retry flooded the chat
                # (one every 5 s while a reply ran, up to 206 a day) and
                # each one flushed the open thought and text segment,
                # cutting the running reply into pieces (22.10.2026).
                return {"ok": False, "error": "busy"}, None if self._busy or held else self._probe_locked()
            # Rejected, and the operator sees why — silently dropping a
            # typed message is the worst possible failure here.
            self._emit_error(
                "busy", "a turn is already running",
                text="A reply is already running — wait or press Stop.",
            )
            return {"ok": False, "error": "busy"}, None
        if self._closed or self._client is None:
            return {"ok": False, "error": "not_started"}, None
        if origin in _QUIET_BUSY_ORIGINS and not (self._session_id and self._client_alive()):
            # The program has ended. Taken now, this word would be lost if it
            # does not start again; its sender comes back, so it is opened first.
            return {"ok": False, "error": "busy"}, self._probe_locked()
        if self._queue and not beside:
            # Idle with messages still held (a Stop ended the run before
            # they ran): they were typed first, so they run first, and
            # this one waits behind them.
            answer = self._enqueue_locked("prompt", text, origin, context=context,
                                          message_id=message_id)
            if not answer.get("ok"):
                return answer, None
            self._tries = 0  # somebody is there: the pauses begin anew
            job = self._claim_locked(self._queue.pop(0))
            answer["position"] = len(self._queue)
            return answer, job
        refused = self._accept_locked(message_id, text)
        if refused is not None:
            return refused, None
        job = self._claim_locked(self._journal_accepted(
            _job("prompt", text, origin, context=context, message_id=message_id), False))
        self._beside = beside
        return {"ok": True, "turn": job["turn"]}, job

    def _probe_locked(self) -> Optional[dict]:
        """MC has a word for the agent and no session is open. While a clock
        runs, that one opens it. Else (a Stop turned it off, or it has given
        up) MC's words do, not more often than in the clock's rhythm."""
        if self._again is not None or self._closed or self._client is None:
            return None
        pause = OPEN_AGAIN_S[min(self._probes, len(OPEN_AGAIN_S) - 1)]
        if self._shut_at is not None and time.monotonic() - self._shut_at < pause:
            return None
        self._probes += 1
        held = self._held_by_stop
        job = self._claim_locked(_job("open", ""))
        self._beside = held
        return job

    def _probe(self) -> dict:
        """The job for that. An outage that is known is not said again."""
        cards: list = []
        with self._opens():
            opened = self._reopen_if_dead(cards=cards)
        if self._note_opening(opened):
            cards = []
        for card in cards:
            card()
        return {"notOpened": not opened}

    def _note_opening(self, opened: bool) -> bool:
        """How the last try went. True: it was an outage before too."""
        with self._lock:
            before, self._outage = self._outage, not opened
            self._shut_at = None if opened else time.monotonic()
            if opened:
                self._tries = self._probes = 0
        return before

    def new_session(self, mode: str = MODE_NOW, request_id: Any = None) -> dict:
        """`/new` and `/clear`: open a fresh ACP session (`session/new`) with
        its own transcript file. The old file stays as it is — the chat view
        follows the new one as a rollover, the history is not deleted.

        Runs in the worker like a turn (session/new can take seconds while
        omp connects MCP servers), so it never overlaps one: while a turn
        runs it is refused (`busy`), or held in the queue with
        `mode="queue"`. A failure keeps the current session and lands as a
        `new_session_failed` card.

        `request_id`: the id MC's backend sends with the op — it names the
        activity event of the request, and the job carries it to the card and
        to `resets`. Nothing (a shell, the agent's own tools) means "not MC";
        a value of another shape counts as nothing (`_request_id_of`)."""
        mode = mode or MODE_NOW
        if mode not in _MODES:
            return {"ok": False, "error": "bad_mode", "detail": str(mode)}
        request_id = _request_id_of(request_id)
        with self._lock:
            if self._closed or self._client is None:
                return {"ok": False, "error": "not_started"}
            if self._busy:
                if mode == MODE_QUEUE:
                    return self._enqueue_locked("new_session", "", request_id=request_id)
                return {"ok": False, "error": "busy"}
            previous = self._session_id
            job = self._claim_locked(_job("new_session", "", request_id=request_id))
        self._write_state()
        self._spawn(job)
        return {"ok": True, "previousSessionId": previous}

    def switch(self, request: dict) -> dict:
        """`switch` (S3 item C, ADR-105): only a further chat of the agent
        moves to another pair (`acp_chat_pool.PinnedChatSession`). The
        agent's own chat IS the agent's process — moving it is the agent
        runtime switch, never this op."""
        return {"ok": False, "error": "switch_unsupported"}

    def stop_for_switch(self) -> dict:
        """`stop_for_switch`: see :meth:`switch` — the agent's own chat has
        no switch to stop for."""
        return {"ok": False, "error": "switch_unsupported"}

    def _run_switch(self, job: dict) -> None:
        raise NotImplementedError("only a further chat switches")

    def _hold_queue_locked(self) -> bool:
        """True while queued jobs must wait (a further chat between
        `stop_for_switch` and `switch`). Caller holds `_lock`."""
        return False

    def _between_jobs(self) -> None:
        """Runs in the worker after each job, before the next queued one."""

    def queue_clear(self) -> dict:
        """Take every held job back, oldest first. The composer's withdraw
        and Stop put the texts back into the input — nothing held is lost
        without the operator seeing it."""
        with self._lock:
            dropped, _, _ = self._take_back_locked()
        if dropped:
            self._write_state()
        return {"ok": True, "dropped": [dict(job) for job in dropped]}

    def cancel(self, take_back: Union[bool, Collection[str]] = False, turn: Optional[str] = None,
               others: Optional[Collection[str]] = None) -> dict:
        """`session/cancel`, then the end of the background work
        (`_settle_stop`). Never an error.

        `turn`: only while this turn runs (its id in the journal), else
        `turn_over` and nothing is touched. Asked under the same lock, so the
        turn after it is never hit. `turn_not_alone`: omp began it by itself,
        and a message runs beside it that a stop would end too.

        `take_back`: in the same moment every waiting message is taken back
        and answered (`withdrawn`, with its whole text; `kept`: ids that could
        not be recorded and still wait). One lock: nothing that waits can
        begin between the two, and of two callers one gets the messages. Ids
        instead of True: only these come back, and `lost` names the others.
        `others`: the ids of the others that waited when Stop was pressed.
        What is in neither list came later, so it runs when the stop is over.
        The lists count also when `turn` is over: nothing is stopped then
        (`stopped`: False, `reason`), and what they name is ended all the same.

        Idle, it ends the background work alone: a turn can end while a
        sub-agent it started works on, and omp then wakes the model by
        itself when that one is done (measured, omp 18.14.2). An agent
        without a jobs command has nothing to stop when idle.

        Stop ends the run: the queue is held when the cancelled job ends
        (`_stop_requested`, read in `_work`). Held messages stay in the
        state mirror and run, oldest first, with the next message sent."""
        with self._lock:
            if turn is not None:
                if self._journal is None:
                    return {"ok": False, "error": "unsupported"}  # turns have no name here
                which = (self._journal_do("open_turns") or {}).get(turn)
                not_it = "turn_over" if which is None else "turn_not_alone" if which == "own" and self._busy \
                    and (self._current or {}).get("kind") == "prompt" else None  # omp has one stop for both
                if not_it is not None:
                    return self._only_the_lists(not_it, take_back, others)
            client, sid, busy = self._client, self._session_id, self._busy
            # Whoever stops now means what waits as well, also what he wrote
            # a moment ago.
            self._goes_on = False
            self._held_by_stop = True
            self._nobody_tries_locked()
            if busy:
                self._stop_requested = True
                self._journal_do("stop_begins")
            answer: dict = {"ok": True}
            if take_back is not False:
                taken, kept, lost = self._take_back_locked(None if take_back is True else frozenset(take_back), others)
                answer.update(taken_back(taken, kept, lost))
            for request in self._early or []:  # not open yet: they come in and wait (`_run_early`)
                if others is None or request["message_id"] in {j.get("messageId") for j in kept}:
                    request["held"] = True
            here = {j["id"] for j in self._queue}
            self._held_jobs &= here
            self._held_jobs |= here if others is None else {j["id"] for j in kept if "id" in j}
            came_later = any(j["kind"] == "prompt" and j.get("origin") not in _MC_ORIGINS and j["id"] not in self._held_jobs
                             for j in self._queue)
            if came_later:
                self._held_by_stop = False
            if others is not None:
                self.end_ahead(take_back, others)
            settling, moving, opening = self._stop_settled, self._moving, self._opening
            if opening is not None and opening["serves"] and opening["client"] is None:
                opening = None  # `/new` on the process that serves: `_watch_stop`
            if busy and opening is not None:
                if not opening["over"]:
                    opening["over"] = True
                    self._hung = {"done": threading.Event(), "problem": None, "opening": True}
                    threading.Thread(target=self._end_opening, args=(opening["client"], self._hung),
                                     name="acp-chat-stop", daemon=True).start()
            job = None
            if not busy and not self._closed and client is not None and sid \
                    and self._jobs_command is not None:
                job = self._claim_locked(_job("stop", ""))
                self._stop_requested = True
                self._journal_do("stop_begins")
            self._goes_on = came_later and self._busy
            # In an outage it keeps its pauses: a Stop does not start the program.
            if came_later and self._outage and not self._busy and not self._closed:
                self._open_again_later_locked()
        if job is not None or answer.get("withdrawn") or answer.get("lost"):
            self._write_state()
        if job is not None:
            self._spawn(job)
            return answer
        if opening is not None:
            return answer
        if moving is not None:
            # Nothing was sent yet: end the wait for the new process.
            self._give_up_move(moving, _MOVE_STOPPED)
        elif client is not None and sid and busy and not settling:
            told = threading.Event()
            threading.Thread(target=self._watch_stop, args=(client, sid, told),
                             name="acp-chat-stop", daemon=True).start()
            told.wait(1.0)
        return answer

    def _only_the_lists(self, why: str, take_back: Union[bool, Collection[str]], others: Optional[Collection[str]]) -> dict:
        """A Stop whose turn is not there to be stopped. What it names was
        there when it was pressed, so that is ended; what runs now is left
        alone. Without a list nothing is touched. Caller holds `_lock`."""
        if isinstance(take_back, bool):
            return {"ok": False, "error": why}
        taken, kept, lost = self._take_back_locked(frozenset(take_back), others)
        if others is not None:
            self.end_ahead(take_back, others)
        if taken or lost:
            self._write_state()
        return {"ok": True, "stopped": False, "reason": why, **taken_back(taken, kept, lost)}

    def sent_again(self, message_id: Any) -> None:
        """Somebody sends it anew: that one is not the one a Stop has ended."""
        with self._lock:
            self._ended_ahead.pop(str(message_id), None)

    @contextlib.contextmanager
    def _opens(self, serves: bool = False):
        """While the worker opens a session: nothing was sent yet, so Stop
        ends the process that is tried, whatever it hangs in. The same
        session is opened again with the next message. ``serves``: it is
        opened on the process that serves, unless a new one is needed."""
        with self._lock:
            self._opening = opening = {"client": None, "over": False, "serves": serves}
        try:
            yield opening
        finally:
            with self._lock:
                self._opening = None

    def _end_opening(self, client: Any, hung: dict) -> None:
        try:
            if getattr(client, "_proc", None) is not None:
                hung["problem"] = client.end_hard()
            elif client is not None:
                client._closed = True  # it may not start a process any more
        except Exception as exc:  # noqa: BLE001 — not confirmed, whatever it was
            logger.exception("ending the process that opens the session failed")
            hung["problem"] = f"{type(exc).__name__}: {exc}"
        finally:
            hung["done"].set()

    @contextlib.contextmanager
    def _asks(self, new: bool = False):
        """While the agent has the word. Everything else a turn waits for
        (opening a session, what MC has to say) has its own limit and is no
        sign of a hanging agent. `new`: it opens another session, which can
        take longer than an answer to Stop; whether it hangs is asked."""
        with self._lock:
            self._asked, self._asked_new = self._asked + 1, new
        try:
            yield
        finally:
            with self._lock:
                self._asked, self._asked_new = self._asked - 1, False

    def _watch_stop(self, client: Any, sid: str, told: threading.Event) -> None:
        """Send the stop, and see that the agent answers it: one that hangs
        never ends its turn, and nobody else would ever notice. Not in the
        caller's thread: a process that does not read can hold up the
        sending too."""
        with self._lock:
            turn, first = self._turn, self._watched != (client, self._turn)
            self._watched = (client, turn)

        def send() -> None:
            try:
                client.cancel(sid)
            except Exception as exc:  # noqa: BLE001 — cancel is best-effort
                logger.warning("cancel failed: %s", exc)
            # ACP wants every open permission closed with it: an agent that
            # waits for one would never end its turn.
            with self._lock:
                asked = [k for k, e in self._elicitations.items() if "options" in e]
            for request_id in asked:
                self._expire_elicitations("stopped", only=request_id)
            told.set()

        # What another agent than omp needs to answer, nobody has measured.
        if not first or self._jobs_command is None or getattr(client, "_proc", None) is None:
            return send()
        threading.Thread(target=send, name="acp-chat-cancel", daemon=True).start()
        # Counted, not read from the clock: a machine that slept, or a
        # container that was held, held the agent too.
        left = max(1, round(STOP_ANSWER_S / _STOP_POLL_SECONDS))
        heard: Optional[threading.Event] = None
        while left:
            time.sleep(_STOP_POLL_SECONDS)
            with self._lock:
                new = self._asked_new
            if new and heard is None:
                heard = client.answers()
            if new and heard.is_set():
                return  # it works on the new session, and that has its own limit
            with self._lock:
                if self._stop_settled or self._closed or self._turn != turn \
                        or not self._stop_requested or self._client is not client:
                    return
                left -= 1 if self._asked else 0
                if not left:
                    self._hung = hung = {"done": threading.Event(), "problem": "the agent's process was not ended"}
        logger.warning("turn %d: no answer to Stop within %g s — ending the agent's process",
                       turn, STOP_ANSWER_S)
        try:
            hung["problem"] = client.end_hard()
        except Exception as exc:  # noqa: BLE001 — not confirmed, whatever it was
            logger.exception("ending the agent's process failed")
            hung["problem"] = f"{type(exc).__name__}: {exc}"
        finally:
            hung["done"].set()

    def _ask_quietly(self, client: Any, sid: str, command: str) -> str:
        """Run one of the agent's own commands between two turns; its reply
        stays out of the chat. Worker thread only, never while a turn runs:
        a second prompt would cancel it."""
        with self._lock:
            self._quiet_reply = []
        try:
            client.prompt(sid, command, timeout=STOP_COMMAND_TIMEOUT_SECONDS)
        finally:
            with self._lock:
                reply, self._quiet_reply = "".join(self._quiet_reply or []), None
        return reply

    def _end_background_jobs(self) -> Optional[str]:
        """End the session's background jobs and see that none is left.
        None = confirmed, else why not. Never raises, but for an agent that
        does not answer at all (`ACPTimeout`)."""
        with self._lock:
            client, sid = self._client, self._session_id
            offered = any(c.get("name") == self._jobs_command for c in self._commands)
        if not offered:
            # As plain text it would go to the model as a question.
            return f"the agent does not offer /{self._jobs_command}"
        deadline = time.monotonic() + STOP_SETTLE_SECONDS
        try:
            while True:
                self._ask_quietly(client, sid, f"/{self._jobs_command} kill all")
                listed = self._ask_quietly(client, sid, f"/{self._jobs_command}")
                count = _JOBS_RUNNING_RE.search(listed)
                if listed.startswith(_JOBS_NONE) or (count and int(count.group(1)) == 0):
                    return None
                if count is None:
                    return f"unexpected answer to /{self._jobs_command}: {listed[:200]!r}"
                if time.monotonic() >= deadline:
                    return f"{count.group(1)} background job(s) still running"
                time.sleep(_STOP_POLL_SECONDS)
        except acp_client.ACPTimeout:
            raise
        except Exception as exc:  # noqa: BLE001 — not confirmed, whatever it was
            return f"{type(exc).__name__}: {exc}"

    def _end_child(self) -> Optional[str]:
        """End the agent's process; its background work goes with it when it
        exits on its own terms. Killed hard, what it had started lives on
        (measured), so that is ended too. None = confirmed."""
        with self._lock:
            client = self._client
        proc = getattr(client, "_proc", None)
        try:
            family = client.family() if proc is not None else {}
            client.close()
            code = proc.wait(timeout=2.0) if proc is not None else None
        except Exception as exc:  # noqa: BLE001
            return f"{type(exc).__name__}: {exc}"
        if code is None:
            return "no process to end"
        return acp_client.end_all(client.family, family) if code == -signal.SIGKILL else None

    def _time_is_up(self) -> None:
        """The turn's time limit has passed, but only for us: the agent works
        on. It is told to stop, and what it still says belongs to the turn."""
        with self._lock:
            client, sid = self._client, self._session_id
        try:
            client.cancel(sid)
        except Exception as exc:  # noqa: BLE001 — `_settle_stop` sees to the rest
            logger.warning("cancel after the time limit failed: %s", exc)
        end = time.monotonic() + _LAST_WORDS_S
        self._heard_at = time.monotonic()
        while time.monotonic() < end and time.monotonic() - self._heard_at < 0.3:
            time.sleep(0.05)

    def _settle_stop(self, time_is_up: bool = False) -> Optional[dict]:
        """After a stopped turn: nothing it started may go on working. First
        by the agent's own command; if that cannot confirm it, by ending the
        agent's process (the caller reconnects the session). Returns the new
        `lastStop`, or None when there is nothing to settle. Worker thread,
        after the prompt returned."""
        with self._lock:
            if not (self._stop_requested or time_is_up) or self._stop_settled or self._closed \
                    or self._jobs_command is None and self._hung is None:
                return None
            self._stop_settled = True
            turn, hung, self._hung = self._turn, self._hung, None
        if hung is None:
            if not self._client_alive():
                return None  # the turn's own end reports a dead process
            try:
                via, problem = STOP_VIA_JOBS, self._end_background_jobs()
            except acp_client.ACPTimeout:
                with self._lock:
                    client = self._client
                hung = {"problem": client.end_hard()}
        else:
            hung["done"].wait()
        if hung is not None:
            via, problem = STOP_VIA_PROCESS, None
        with self._lock:
            if self._closed:
                return None
        if hung is not None:
            problem = hung["problem"]
        elif problem is not None:
            logger.warning("stop of turn %d not confirmed (%s) — ending the agent's process",
                           turn, problem)
            via, still = STOP_VIA_PROCESS, self._end_child()
            problem = f"{problem}; {still}" if still is not None else None
        stop = {"turn": turn, "outcome": "stopped" if problem is None else "incomplete",
                "via": via, "at": _now_iso(), **({"detail": problem} if problem else {})}
        with self._lock:
            self._last_stop, self._stop_is_over = stop, True
        opening = bool(hung and hung.get("opening"))
        return {**stop, "ended": hung is not None, "opening": opening}

    def _finish_stop(self, stop: dict, end_turn: Callable[[], None] = lambda: None) -> bool:
        """What the chat still has to do after `_settle_stop`: say that it is
        not confirmed, and reconnect a process that was ended. False when the
        reconnect failed (its card is out). `end_turn` ends the turn in the
        journal, before a new process opens the session."""
        confirmed = stop["outcome"] == "stopped"
        if not confirmed:
            self._emit_error(STOP_INCOMPLETE, stop["detail"], text=_STOP_INCOMPLETE_TEXT)
        elif stop.get("ended") and not stop.get("opening"):
            self._emit_notice(AGENT_ENDED_BY_STOP, _AGENT_ENDED_TEXT)
        end_turn()
        # The last words of a turn the agent began itself come over another
        # pipe than the word that everything has ended.
        self._journal_do("wait_for_own_end", NATIVE_ID_WAIT_S)
        self._journal_do("stop_settled", confirmed, background=stop["via"])
        if stop.get("opening"):
            return True  # the next message opens it again
        return self._restart_child() if stop["via"] == STOP_VIA_PROCESS else True

    def config(self, option_id: str, value: Any) -> dict:
        """Set one config option (`thinking`, `model`, `mode`, ...).

        `mode` is refused while a question is open or a turn runs (P3 live
        test 13.10.2026): switching plan mode off under an open plan card
        left omp's request unanswered, the turn hung until the prompt
        timeout, and the model then looped on a proposal nobody awaited.

        The reply is ACP's `configOptions`: the full option set after the
        change. A model switch changes more than its own row — the new model
        brings its own thinking levels. The reply's set is taken unless the
        agent pushed a `config_option_update` while the request was out or
        right after it: that push is the agent's own word and stays. Live
        20.10.2026: omp 18.10.1 drops the push when a model switch starts
        inside its 50 ms bootstrap guard — the pin in `_pin_model` right
        after session/new — and the effort chip kept the levels of the
        model the session opened on. A reply without a full set (`{}`, or
        `[]` from an agent with no typed options) keeps today's way: only
        the value just set is written into the known list.

        When the push stays, the value written into it is the one the reply
        names, not the requested one: an agent may run another value than
        asked (omp clamps a level the model lacks — `medium` on a
        low/high/max model comes back as `low`), and only the reported value
        is on the ladder. The requested value is the fallback.

        Calls run one at a time (`_config_lock`): with two requests out at
        once — the operator's chip while `_pin_model` runs — a thinking
        reply built before a model switch could land after the model reply
        and bring back the old model and its ladder."""
        if option_id == "mode" and value == PLAN_MODE:
            return self._plan_mode_on()
        shown = self._config_value("mode")
        if option_id == "mode" and shown in (value, None):
            # Plan mode could not be set again, and the operator lets it go:
            # that always works, whatever the agent answers or offers.
            self._choose(mode=value)
            if shown is None:
                return {"ok": True, "configOptions": self.state()["configOptions"]}
        if not self._reopen_if_dead(only_at_rest=True):
            return {"ok": False, "error": "process_exit"}
        with self._config_lock:
            return self._config_locked(option_id, value)

    def _plan_mode_on(self) -> dict:
        """The operator switches it on. Remembered first, then set: a message
        that comes while the child is being opened finds the choice and waits
        for it (`_confirm_mode`). What the disk does not take would be gone
        with the next start, without a word, so it does not count."""
        with self._plan_lock:
            return self._plan_mode_on_locked()

    def _plan_mode_on_locked(self) -> dict:
        with self._lock:
            if self._elicitations:
                return {"ok": False, "error": "question_open"}
            if self._busy:
                return {"ok": False, "error": "busy"}
            before = self._choices.get("mode")
            if not self._choose(mode=PLAN_MODE):
                self._choices = {k: v for k, v in {**self._choices, "mode": before}.items() if v is not None}
                return {"ok": False, "error": MODE_NOT_SET, "detail": "the disk does not take it"}
            self._mode_in = None
        opened = self._reopen_if_dead(only_at_rest=True)
        why = self._confirm_mode() if opened else "the agent's process could not be opened"
        with self._lock:
            here, chosen = (self._client, self._session_id), self._choices.get("mode")
            if why is None and chosen == PLAN_MODE and self._mode_in == here:
                return {"ok": True, "configOptions": json.loads(json.dumps(self._config_options))}
            why = why or "it was switched off meanwhile"
            if chosen == PLAN_MODE and self._busy:
                # He is told that it is not on. A message on its way was sent
                # after the tap: for that one the choice still holds.
                self._plan_refused = {"mode": before}
            elif chosen == PLAN_MODE:
                self._choose(mode=before)
        return {"ok": False, "error": MODE_NOT_SET, "detail": why}

    def _config_locked(self, option_id: str, value: Any, *, quiet: bool = False) -> dict:
        """config() body. Caller holds `_config_lock`, not `_lock`."""
        if option_id == "model" and self._is_alias(value):
            # An alias restores an old session; the engine does not serve
            # its id (model_alias). Nothing goes to omp.
            return {"ok": False, "error": "model_alias",
                    "detail": f"{value} only restores old conversations"}
        with self._lock:
            client, sid = self._client, self._session_id
            pushes, shown = self._config_pushes, self._config_value("mode")
            if option_id == "mode":
                if self._elicitations:
                    return {"ok": False, "error": "question_open"}
                if self._busy:
                    return {"ok": False, "error": "busy"}
        if client is None or not sid:
            return {"ok": False, "error": "not_started"}
        try:
            answer = client.set_config_option(sid, option_id, value)
        except Exception as exc:  # noqa: BLE001 — any failure is chat-visible
            detail = f"{exc}"
            code = "provider_error" if _PROVIDER_ERROR_RE.search(detail) else "rpc_error"
            if quiet:
                return {"ok": False, "error": code, "detail": detail}
            self._emit_error(code, detail,
                             text=f"Einstellung {option_id}={value!r} abgelehnt: {detail}")
            return {"ok": False, "error": code, "detail": detail}
        reply = self._full_option_set(answer, option_id)
        if reply is not None:
            reply = self._shown_options(reply)
        with self._lock:
            if reply is not None and self._config_pushes == pushes:
                self._config_options = reply
            else:
                current = next(
                    (o.get("currentValue") for o in reply or []
                     if o.get("id") == option_id and o.get("currentValue") is not None),
                    value,
                )
                for opt in self._config_options:
                    if opt.get("id") == option_id:
                        opt["currentValue"] = current
            options = json.loads(json.dumps(self._config_options))
            now = next((o.get("currentValue") for o in options if o.get("id") == option_id), value)
            if option_id == "mode":
                # Only by the agent's own word (`_confirm_mode` asks again).
                said = any(o.get("id") == "mode" and o.get("currentValue") == value for o in reply or [])
                self._mode_in = (client, sid) if said else None
                if not said:
                    for opt in self._config_options:
                        if opt.get("id") == "mode":
                            opt["currentValue"] = shown
        if option_id == "mode":
            self._choose(mode=value)
        elif option_id == self._thinking_option_id():
            self._choose(thinking=now)
        self._write_state()
        return {"ok": True, "configOptions": options}

    def answer(self, elicitation_id: Any, action: Any, content: Any = None) -> dict:
        """P3: the operator's answer to an open question card.

        ``action`` is ``accept`` (with ``content`` matching the question's
        schema), ``decline`` or ``cancel``. The JSON-RPC reply goes to omp,
        the outcome lands as an ``acp-elicitation-result`` line. A card that
        is no longer open (answered elsewhere, turn over, daemon restarted)
        answers ``not_pending`` — a clear refusal, never a crash."""
        if action not in ELICITATION_ACTIONS:
            return {"ok": False, "error": "bad_action", "detail": str(action)}
        elicitation_id = str(elicitation_id or "")
        if action == "accept" and self._plan_has_changed(elicitation_id, content):
            return {"ok": False, "error": "not_pending"}
        with self._lock:
            pending = self._elicitations.get(elicitation_id)
            if pending is None:
                return {"ok": False, "error": "not_pending"}
            if action == "accept":
                problem = validate_content(pending["schema"], content)
                if problem:
                    return {"ok": False, "error": "bad_content", "detail": problem}
            del self._elicitations[elicitation_id]
            client = self._client
        options = pending.get("options")
        if options is not None:
            pending["timer"].cancel()
        if action == "accept":
            reply = {"action": "accept", "content": content}
            status = "answered"
        else:
            reply = {"action": action}
            status = "declined" if action == "decline" else "cancelled"
        try:
            if options is None:
                client.respond(pending["rpcId"], reply)
            elif action == "accept":
                self._tell(client, pending, content["choice"])
            else:  # "no" in omp's own words, else no choice at all
                self._tell(client, pending, next((o["const"] for o in options if o["kind"] == acp_client.REJECT_ONCE), None))
        except Exception as exc:  # noqa: BLE001 — omp gone: the card is dead
            logger.warning("elicitation reply failed: %s", exc)
            self._journal_do("request_closed", elicitation_id, "expired", reason="agent_gone")
            self._emit_transcript(
                self._mapper.map_elicitation_result(elicitation_id, "expired")
            )
            self._write_state()
            return {"ok": False, "error": "not_pending", "detail": f"{exc}"}
        self._emit_transcript(self._mapper.map_elicitation_result(
            elicitation_id, status, content if action == "accept" else None,
        ))
        self._journal_do("request_closed", elicitation_id, status,
                         answer=content if action == "accept" else None)
        self._write_state()
        if action == "cancel" and pending.get("planApproval"):
            # omp's plan approval knows only "approve" and "everything else":
            # a plain cancel means "keep planning", and the model proposes
            # again at once (live 13.10.2026). Cancel on THIS card means stop
            # — same path as the Stop button (`session/cancel`).
            self.cancel()
            return {"ok": True, "status": status, "stopped": True}
        return {"ok": True, "status": status}

    def _expire_elicitations(self, reason: Optional[str] = None, only: Optional[str] = None) -> None:
        """Close every open card: the turn that asked is over (omp timed the
        question out, or Stop/restart ended it — form mode has no
        `elicitation/complete`). omp gets a `cancel` (it drops a late reply
        silently), the chat gets an ``expired`` line — with `reason` when
        the caller knows one (`EXPIRED_BY_SWITCH`). `only`: this one."""
        with self._lock:
            pending = [e for k, e in self._elicitations.items() if only in (None, k)]
            self._elicitations = {} if only is None else {k: e for k, e in self._elicitations.items() if k != only}
        for item in pending:
            if "timer" in item:
                item["timer"].cancel()
            self._refuse_quietly(item)
            entries = self._mapper.map_elicitation_result(item["id"], "expired")
            if reason:
                for entry in entries:
                    if isinstance(entry.get("data"), dict):
                        entry["data"]["reason"] = reason
            self._emit_transcript(entries)
            self._journal_do("request_closed", item["id"], "expired", reason=reason or "turn_ended")
        if pending:
            self._write_state()

    def state(self) -> dict:
        """The `acp-chat-state.json` payload (also the `state` op's body)."""
        with self._lock:
            return {
                "version": _STATE_VERSION,
                # This daemon delivers one message id once and can say what
                # became of it (ADR-117 §5.2). An older one says nothing.
                "messageIds": True,
                # It knows the op `open`.
                "opensNow": True,
                # Since when without a break; None = always. A program before
                # that ran here and kept no ids.
                "idsSince": self._since_ids(),
                # There is a book of them (`_since_ids`).
                **({"idsKept": True} if os.path.lexists(self._state_dir / acp_chat_delivery.FILENAME) else {}),
                "driver": self._driver,
                "sessionId": self._session_id,
                "busy": self._busy,
                "turn": self._turn,
                "transcript": str(self.transcript_path) if self.transcript_path else None,
                "configOptions": json.loads(json.dumps(self._config_options)),
                "newChat": json.loads(json.dumps(self._new_chat)),
                "chatsNotOpen": {k: dict(v) for k, v in self._chats_not_open.items()},
                "commands": json.loads(json.dumps(self._commands)),
                "queue": [
                    {**{k: v for k, v in job.items() if k not in ("context", "journalId")},
                     "text": job["text"][:_QUEUE_PREVIEW_CHARS]}
                    for job in self._queue
                ],
                "current": dict(self._current) if self._current else None,
                "interrupted": dict(self._unreported)
                if self._unreported is not None else None,
                "elicitations": [
                    {"id": e["id"], "at": e["at"], "message": e["message"][:200]}
                    for e in self._elicitations.values()
                ],
                "sessionInfo": dict(self._session_info),
                "context": dict(self._context) if self._context else None,
                "resets": [dict(r) for r in self._resets],
                "lastStop": dict(self._last_stop) if self._last_stop else None,
                "updatedAt": _now_iso(),
                **({"titleTried": dict(self._title_tried)} if self._title_tried else {}),
                "lastError": json.loads(json.dumps(self._last_error))
                if self._last_error else None,
                **({"journal": self._journal_status()} if self._journal is not None else {}),
                **({"copy": {"ok": False, "problem": dict(self._copies_waiting[0].problem or {})}}
                   if self._copies_waiting else {}),
                **({"opening": True, "held": self._held} if self._early is not None else {}),
            }

    def _journal_status(self) -> dict:
        status = self._journal.status()
        problem = self._journal_problem or self._lock_problem
        if problem is not None:
            status.update(ok=False, problem=dict(problem))
        return status

    def wait_idle(self, timeout: float = 30.0) -> bool:
        """Block until no turn is running. True when idle, False on timeout."""
        return self._idle.wait(timeout)

    # ------------------------------------------------------------------
    # paths
    # ------------------------------------------------------------------

    @property
    def transcript_path(self) -> Optional[Path]:
        return self._sink.path if self._sink is not None else None

    @property
    def preview_path(self) -> Optional[Path]:
        return self._preview.path if self._preview is not None else None

    @property
    def state_file(self) -> Path:
        return self._sessions_dir / _STATE_FILENAME

    @property
    def persist_file(self) -> Path:
        return self._state_dir / _PERSIST_FILENAME

    # ------------------------------------------------------------------
    # the worker: one job, then everything queued behind it
    # ------------------------------------------------------------------

    def _enqueue_locked(self, kind: str, text: str, origin: Optional[str] = None,
                        request_id: Optional[str] = None,
                        context: Optional[str] = None,
                        message_id: Optional[str] = None, before_the_stop: bool = False) -> dict:
        """Hold one job behind the running turn. Caller holds `_lock`."""
        if len(self._queue) >= MAX_QUEUE:
            self._emit_error(
                "queue_full", f"{MAX_QUEUE} messages already waiting",
                text=f"Not sent — {MAX_QUEUE} messages are already waiting. "
                     "Wait for the reply or take some back.",
            )
            return {"ok": False, "error": "queue_full"}
        refused = self._accept_locked(message_id, text)
        if refused is not None:
            return refused
        job = {"id": uuid.uuid4().hex[:12],
               **self._journal_accepted(
                   _job(kind, text, origin, request_id, context, message_id), True),
               "at": _now_iso()}
        if kind == "new_session" and self._stop_requested:
            self._queue.insert(0, job)
            self._goes_on = True
        else:
            self._queue.append(job)
            if before_the_stop:
                self._held_jobs.add(job["id"])
            # A Stop concerns what was there when it was pressed. Whoever
            # writes after it, while it is still at work or a new process
            # opens, means the agent to go on, and nobody would start the
            # queue afterwards. First what was held, then this one. The same
            # beside MC's word.
            if self._busy and (self._stop_requested or self._stop_is_over or self._beside) \
                    and origin not in _MC_ORIGINS and not before_the_stop:
                self._goes_on = True
        position = self._queue.index(job) + 1
        self._write_state()
        return {"ok": True, "queued": True, "queueId": job["id"],
                "position": position, "at": job["at"]}

    def _claim_locked(self, job: dict) -> dict:
        """Mark the session busy for `job`; a prompt gets its turn number
        here, when it STARTS — not when it was queued. `job` becomes the
        mirror's `current` (S1-R5). Caller holds `_lock`."""
        self._busy = True
        acp_chat_title.MAKER.cancel()
        self._stop_settled = False
        self._hung = self._watched = None
        # Each job has a Stop of its own: a word for the last one is no word
        # against the next.
        self._stop_is_over = self._goes_on = self._beside = False
        self._idle.clear()
        if job["kind"] == "prompt":
            self._turn += 1
            job = {**job, "turn": self._turn}
            # omp is idle between jobs: its file ends where this turn's
            # lines will start (S1-R6). Taken here, not in the worker, so
            # the turn itself starts no later than before.
            self._omp_mark = self._omp_file_mark()
        # An idle Stop is no reply a restart could cut off.
        self._current = _current_entry(job) if job["kind"] not in ("stop", "open") else None
        self._turn_began = time.monotonic()
        return job

    def _spawn(self, job: dict) -> None:
        worker = threading.Thread(
            target=self._work, args=(job,), name="acp-chat-turn", daemon=True,
        )
        with self._lock:
            self._worker = worker
        worker.start()

    def _work(self, job: Optional[dict]) -> None:
        """Run `job`, then each queued job in order, then go idle. `_busy`
        stays set from the first job to the last, so a prompt arriving in
        between queues behind them instead of racing the next turn."""
        while job is not None:
            outcome: Optional[dict] = None
            try:
                if job["kind"] == "new_session":
                    with self._opens(serves=True):
                        self._renew_session(job)
                elif job["kind"] == "switch":
                    self._run_switch(job)
                elif job["kind"] == "stop":
                    # A model omp woke by itself; its helpers end below.
                    self._client.cancel(self._session_id)
                elif job["kind"] == "open":
                    outcome = self._probe()
                else:
                    outcome = self._run_turn(
                        job["text"], job["turn"], job.get("origin"), job.get("context"),
                        job.get("messageId"), may_wait=job.get("origin") not in _MC_ORIGINS,
                        **({"journal_id": job["journalId"]} if job.get("journalId") else {}))
            except Exception:  # noqa: BLE001 — one broken job must not strand the queue busy
                logger.exception("chat job %s failed", job.get("kind"))
                self._journal_do("turn_ended", "error", code="job_failed", by="adapter")
            try:
                self._between_jobs()
            except Exception:  # noqa: BLE001 — same rule as a job
                logger.exception("chat: between jobs failed")
            if job["kind"] in ("prompt", "stop") or self._hung is not None:
                # Stop while idle, or pressed after the turn had ended but
                # before the queue moves on: it means the helpers too.
                late = self._settle_stop()
                if late is not None:
                    self._finish_stop(late)
                # Nothing when it is settled. Without a jobs command nobody
                # knows about the work beside the turn.
                self._journal_do("stop_settled", None if self._jobs_command is None else True)
            with self._lock:
                closed = self._closed
                waits = bool((outcome or {}).get("waits")) and not closed
                if waits:
                    self._queue.insert(0, self._journal_accepted({
                        "id": uuid.uuid4().hex[:12], "at": _now_iso(), **{k: v for k, v in job.items() if k != "turn"}}, True))
                elif job.get("messageId") and not closed:
                    # A retired session records nothing: the file is the next
                    # daemon's now, and it reads the open row as broken off.
                    self._deliveries.finish(job["messageId"], _ended_reason(outcome))
                probed = job["kind"] == "open"
                # The job is over; the next queued one (if any) is current.
                self._current = None
                stopped = self._stop_requested
                pressed = stopped and not self._goes_on
                self._stop_requested = False
                still_held = self._beside and not self._goes_on
                if self._goes_on:
                    stopped = self._goes_on = False
                stopped = stopped or still_held
                if waits:
                    stopped = True
                elif (outcome or {}).get("notOpened"):
                    # The rest would fail the same way, one by one, or run
                    # while the ones before them did not. `/new` is the way out.
                    stopped = not (self._queue and self._queue[0]["kind"] == "new_session")
                if closed or not self._queue or self._hold_queue_locked() or stopped:
                    self._busy = False
                    job = None
                    if self._outage and self._queue and not pressed and not still_held and not closed \
                            and not (probed and self._tries >= len(OPEN_AGAIN_S) and not self._asked_for):  # that it has given up is said
                        self._open_again_later_locked()
                    refused, self._plan_refused = self._plan_refused, None
                    if refused is not None and self._mode_in != (self._client, self._session_id):
                        self._choose(**refused)
                else:
                    job = self._claim_locked(self._queue.pop(0))
            if closed:
                # A retired session touches nothing shared (see the closed
                # branch in _run_turn) — only the idle flag opens. Its
                # mirror keeps `busy` + `current`: that is how the next
                # daemon learns which reply never came (S1-R5).
                break
            # The mirror must be on disk BEFORE the idle flag opens: a waiter
            # that reads acp-chat-state.json the moment it wakes would
            # otherwise see the stale busy=true snapshot of the turn it just
            # waited out.
            self._write_state()
        self._offer_title()
        self._idle.set()

    # ------------------------------------------------------------------
    # the chat's title, asked of omp once (acp_chat_title)
    # ------------------------------------------------------------------

    def _note_first_answer(self, text: str, answer: str) -> None:
        """The first finished answer of this conversation: what its title is made from."""
        with self._lock:
            if self._session_id and (self._title_pair is None or self._title_pair[0] != self._session_id) \
                    and str(text or "").strip() and str(answer or "").strip():
                self._title_pair = (self._session_id, str(text), str(answer))

    def _restore_title(self, mirror: dict, session_id: Any) -> None:
        """A restart keeps the title it made and the time of its last try: no
        second title, no lost one. Only for the session the mirror names."""
        if not session_id or mirror.get("sessionId") != session_id:
            return
        info = mirror.get("sessionInfo")
        title = info.get("title") if isinstance(info, dict) else None
        if isinstance(title, str) and title.strip():
            self._session_info = {k: v for k, v in info.items() if k in ("title", "updatedAt") and isinstance(v, str)}
            self._title_made_for = session_id
        tried = mirror.get("titleTried")
        if isinstance(tried, dict) and tried.get("sessionId") == session_id:
            number = (int, float)
            starts = [float(x) for x in tried.get("starts") or [] if isinstance(x, number)][-acp_chat_title.MAX_STARTS:]
            ended = tried.get("ended")
            self._title_tried = {"sessionId": session_id, "starts": starts,
                                 "ended": float(ended) if isinstance(ended, number) else None}

    def works_for_a_person(self) -> bool:
        """An answer runs or a message waits: nobody may be kept from the model."""
        with self._lock:
            return not self._closed and (self._busy or bool(self._queue) or bool(self._early))

    def title_claim(self) -> Optional[tuple[str, str, str]]:
        """The session's own rules for a try, and the note that one was made.
        None unless it has no title, an answer to name it by, and no try in
        the last hour."""
        with self._lock:
            sid = self._session_id
            if self._closed or self._held or self._busy or self._queue or not sid or self._title_omp is None:
                return None
            if self._title_made_for not in (None, sid):
                # What this daemon named is the conversation before this one.
                self._session_info = {k: v for k, v in self._session_info.items() if k != "title"}
                self._title_made_for = None
            if str(self._session_info.get("title") or "").strip():
                return None
            pair = self._title_pair
            if pair is None or pair[0] != sid:
                return None
            now = self._title_now()
            tried = self._title_tried if self._title_tried and self._title_tried["sessionId"] == sid \
                else {"sessionId": sid, "starts": [], "ended": None}
            hour = acp_chat_title.RETRY_AFTER_S
            starts = [t for t in tried["starts"] if 0 <= now - t < hour]
            if tried["ended"] is not None and 0 <= now - tried["ended"] < hour:
                return None  # one that ended by itself closes the hour
            if len(starts) >= acp_chat_title.MAX_STARTS:
                return None
            self._title_tried = {**tried, "starts": [*starts, now]}
            self._write_state()
            return pair

    def title_ended(self, session_id: str, by_itself: bool) -> None:
        """A try is over. One that ended by itself (a title, a failure, the time
        limit) closes the hour; one a message cancelled does not."""
        if not by_itself:
            return
        with self._lock:
            if self._closed or self._title_tried is None or self._title_tried["sessionId"] != session_id:
                return
            self._title_tried = {**self._title_tried, "ended": self._title_now()}
            self._write_state()

    def title_found(self, session_id: str, title: str) -> None:
        """Hand the title over as the program's: only while there is none, and
        only to the conversation it was made for."""
        with self._lock:
            if self._closed or session_id != self._session_id or str(self._session_info.get("title") or "").strip():
                return
            self._session_info = {**self._session_info, "title": title, "updatedAt": _now_iso()}
            self._title_made_for = session_id
            self._write_state()

    def _offer_title(self) -> None:
        if self._title_omp is None:
            return
        try:
            acp_chat_title.MAKER.offer(self, self._title_omp, os.environ)
        except Exception:  # noqa: BLE001 — a title is never worth a broken worker
            logger.exception("chat title: offer failed")

    def _not_again_locked(self) -> None:
        # One that has just rung finds that it is over.
        timer, self._again, self._next_try = self._again, None, None
        if timer is not None:
            timer.cancel()

    def _nobody_tries_locked(self) -> None:
        """Stop was pressed, or nothing waits any more: the chat says so."""
        said, self._asked_for = self._next_try, False
        self._not_again_locked()
        if said is not None:
            self._write_state()

    def _open_again_later_locked(self) -> None:
        """Messages wait and no session opens: nobody should have to write
        another one to get them going."""
        self._not_again_locked()
        if self._tries < len(OPEN_AGAIN_S):
            self._ring_locked(open_again_in(self._tries))
        if self._asked_for:
            self._ring_sooner_locked()
        elif self._again is None:
            self._emit_notice(STILL_CLOSED, _STILL_CLOSED_TEXT)

    def _ring_sooner_locked(self) -> None:
        """Somebody has asked for the next try. One that comes by itself
        before it may come stays as it is."""
        # Never at once: whoever has just let go of a job still says so.
        pause = max(self._try_began + ASKED_AGAIN_S - time.monotonic(), 0.05)
        if self._again is None or time.monotonic() + pause < self._rings_at:
            self._not_again_locked()
            self._ring_locked(pause, counts=False)

    def _ring_locked(self, pause: float, counts: bool = True) -> None:
        self._again = threading.Timer(pause, lambda: self._open_again(mine, counts))
        mine = self._again
        self._again.daemon = True
        self._next_try, self._rings_at = _iso_in(pause), time.monotonic() + pause
        self._again.start()

    def _open_again(self, mine: Any, counts: bool = True) -> None:
        with self._lock:
            if self._again is not mine:
                return  # a Stop came while it rang
            self._again = None  # `_next_try` stays until it is known how it went
            if self._closed or self._busy or not self._outage or not self._queue or self._hold_queue_locked():
                self._nobody_tries_locked()
                return
            self._tries += counts
            job = self._claim_locked(self._queue.pop(0))
        self._write_state()
        self._spawn(job)

    def open_now(self) -> dict:
        """`open`: the next try to open the session comes now instead of after
        its pause (`ASKED_AGAIN_S`). Nothing else changes: not what waits, not
        how often it is still tried by itself. Asked while a try is at work,
        one more follows when that one fails."""
        with self._lock:
            if self._closed:
                return {"ok": False, "error": "not_started"}
            if self._again is None and not (self._outage and self._busy and not self._held_by_stop):
                return dict(NOTHING_TO_OPEN)
            self._asked_for = True
            if self._again is not None:
                self._ring_sooner_locked()
        self._write_state()
        return {"ok": True}

    def _renew_session(self, job: Optional[dict] = None) -> None:
        """The `new_session` job: a fresh `session/new` on the same child.

        Model and thinking level carry over — `/clear` forgets the
        conversation, not the operator's settings. The replaced session is
        closed (`session/close`, best-effort) so the child does not keep one
        live session per reset; its transcript stays on disk.

        Order matters: close the old session BEFORE the new transcript file
        is created. The chat view follows the file whose LAST entry is newest
        (omp_chat.find_active_session), and omp may still persist into the old
        session's own file while disposing it — the new header must be later
        than anything that teardown writes.

        `job["requestId"]`: who asked (MC's backend) — on the card and in
        `resets`, whatever the outcome."""
        request_id = (job or {}).get("requestId")
        # A question of the old session can never be answered in the new one.
        self._expire_elicitations()
        with self._lock:
            client, previous = self._client, self._session_id
            previous_copy = self.transcript_path
            thinking_id = self._thinking_option_id()
            thinking = self._config_value(thinking_id) if thinking_id else None
            if previous is None and self._to_open is not None:
                previous = self._to_open["sessionId"]
        try:
            if self._session_id is None or not self._client_alive():
                # The way out of a session that cannot be opened: a child of
                # its own, which has never seen the old one.
                fresh = self._new_client()
                try:
                    client.close()
                except Exception:  # noqa: BLE001 — the dead one
                    pass
                with self._lock:
                    self._client = client = fresh
            with self._asks(new=True):
                new_id = self._new_native_session(client)
        except Exception as exc:  # noqa: BLE001 — the old session keeps serving
            self._record_reset(VIA_NEW_SESSION, RESET_FAILED, previous=previous,
                               request_id=request_id)
            self._emit_error(
                "new_session_failed", f"{exc}",
                text="Could not start a new session — the current one continues.",
            )
            return
        self._to_open = None
        self._opens_again()
        result = getattr(client, "last_session_result", None)
        if previous and previous != new_id and hasattr(client, "close_session"):
            try:
                client.close_session(previous)
            except Exception as exc:  # noqa: BLE001 — a leaked session is not a failed reset
                logger.warning("session/close %s failed: %s", previous, exc)
            else:
                if self._session_lock is not None:
                    self._session_lock.give_back(previous)
        with self._lock:
            self._session_id = new_id
            # A fresh conversation has no fill yet — never report the old one.
            self._context = None
            self._mapper.set_session_id(new_id)
            self._sink = acp_chat_events.ChatEventSink(self._sessions_dir, new_id)
            self._preview = acp_chat_events.PreviewEventSink.beside(self._sink.path, new_id)
            # Inside the same locked step, before the pin and the thinking
            # carry-over below write the mirror — see _connect.
            self._write_persisted()
        self._open_journal("new_session", self._sink, new_id, previous)
        # The first line of the new conversation (incident 21.10.2026: the
        # chat was empty and nothing said why).
        self._note_new_conversation(previous, new_id, VIA_NEW_SESSION,
                                    previous_copy=previous_copy, request_id=request_id)
        self._absorb_session_result(result)
        self._pin_model()
        offered = self._config_value(thinking_id) if thinking_id else None
        if thinking is not None and offered is not None and offered != thinking:
            self.config(thinking_id, thinking)
        self._confirm_mode()

    def _thinking_option_id(self) -> Optional[str]:
        """The id of the thinking-level option, harness-neutral: omp's
        `thinking` first (as before), else the first option with the ACP
        standard category `thought_level` (Hermes: `reasoning_effort`).
        None when the agent offers no thinking level. Twin of the backend's
        `agent_chat_input._acp_thinking_option` — the chip reads and writes
        the same row this carry-over keeps."""
        with self._lock:
            rows = [o for o in self._config_options if isinstance(o, dict)]
        for opt in rows:
            if opt.get("id") == "thinking":
                return "thinking"
        for opt in rows:
            if opt.get("category") == "thought_level" and isinstance(opt.get("id"), str):
                return opt["id"]
        return None

    def _config_value(self, option_id: str) -> Any:
        """`currentValue` of one config option, None when not offered."""
        with self._lock:
            for opt in self._config_options:
                if opt.get("id") == option_id:
                    return opt.get("currentValue")
        return None

    # ------------------------------------------------------------------
    # the turn
    # ------------------------------------------------------------------

    def _run_turn(self, text: str, turn: int, origin: Optional[str] = None,
                  context: Optional[str] = None, message_id: Optional[str] = None,
                  journal_id: Optional[str] = None, may_wait: bool = False) -> dict:
        """One turn. Returns its outcome — `{"code", "detail", "usage",
        "stopReason"}`, `code` None for a turn that answered — for a caller
        that has to report it (the first prompt of a chat switch, the
        delivery state of a message with an id); the cards below are the
        operator's report."""
        result = None
        error_text = ""
        # True once a reload in this turn failed: its `process_exit` card
        # already told the operator — no second card for the same cause.
        restart_failed = not_opened = False
        time_is_up = False
        mode_not_set = False
        self._mapper.begin_turn()
        self._full_text = []
        self._throttle = {"chars": -10 ** 9, "at": time.monotonic(), "pending": None}
        # The preview file holds the running turn only (see begin_turn).
        if self._preview is not None:
            self._preview.begin_turn()
        # Where omp's own file of this session ended when the job was
        # claimed: what omp writes after it is this turn (S1-R6).
        with self._lock:
            omp_mark, self._omp_mark = self._omp_mark, (None, 0)
        try:
            # The child died while idle (SIGTERM, recycler): nothing of this
            # turn is lost yet — reload the session quietly, then prompt.
            # A prompt to a dead child would only fail (incident 13.11.2026).
            # Asked under the lock: the operator's switch may just be opening it.
            with self._opens():
                cards: list = []
                restart_failed = not_opened = not self._reopen_if_dead(
                    offer=text if origin == ORIGIN_OPERATOR else None, cards=cards)
            before = self._note_opening(not not_opened)
            with self._lock:
                if not_opened and before and may_wait and not self._stop_requested:
                    # Still the same outage, and it has been said. Nothing of
                    # this message is in the chat yet: it waits.
                    return {"code": None, "detail": "", "usage": None, "stopReason": "", "waits": True}
            # The runtime may have moved on since the session was opened.
            self._follow_runtime_model()
            # A prompt Mission Control wrote is its event in the chat, not
            # an operator bubble — the same line the task path writes.
            sid = self._session_id
            self._journal_turn(text, origin, message_id, journal_id)
            self._emit_user_line(text, origin, message_id)
            for card in cards:  # below the message it is about
                card()
            # The run context goes to the model only; the line above wrote
            # the operator's own text (t1 MUST-1).
            try:
                result = self._prompt_once(text, context, message_id)
            except Exception as exc:  # noqa: BLE001
                if not self._session_unknown(exc):
                    raise
                # A live child that does not know our session (it was
                # respawned without session/load): reload, retry ONCE. A
                # second miss falls through to the error card below.
                logger.warning("omp child lost the session (%s) — reloading, one retry", exc)
                restart_failed = not self._restart_child()
                if self._session_id not in (None, sid):
                    # Another session: its journal has not seen the message.
                    self._journal_turn(text, origin, message_id, journal_id)
                result = self._prompt_once(text, context, message_id)
        except Exception as exc:  # noqa: BLE001 — a dead turn must still report
            error_text = f"{exc}"
            mode_not_set = isinstance(exc, ModeNotSet)
            if self._journal is not None and isinstance(exc, acp_client.ACPTimeout):
                self._time_is_up()
                time_is_up = True
        finally:
            # The LAST preview state always reaches the sink — the preview
            # slot must never rest on a stale snapshot.
            if self._throttle.get("pending") is not None:
                self._emit_preview([self._throttle["pending"]])
                self._throttle["pending"] = None

        # Stop: before the chat says so, nothing of the turn may still work.
        stop = self._settle_stop(time_is_up)
        no_answer = stop is not None and stop.get("ended") and not time_is_up \
            and not getattr(result, "stopReason", "")
        if no_answer:  # the stop ended it, and that is no failure of the turn
            result, error_text, mode_not_set = acp_client.PromptResult(stopReason="cancelled"), "", False
            restart_failed = restart_failed and not stop.get("opening")

        with self._lock:
            closed = self._closed
        if closed:
            # close() ran while this turn was in flight (a `/restart` that
            # tore down the child mid-turn — the whole point of this branch,
            # see ChatDaemon.restart). client.prompt() only returned because
            # close() force-woke the pending RPC wait, NOT because the turn
            # actually finished — result/error_text describe nothing real.
            #
            # This session is retired: ChatDaemon already swapped in a
            # DIFFERENT ChatSession object (new client, new session id) that
            # may already be writing to shared paths (`sessions_dir` and
            # `state_dir` are workspace-scoped, not session-object-scoped —
            # a loaded session even APPENDS to the same transcript file).
            # Emitting a transcript line, calling `_restart_child()` (which
            # spawns yet another real child process nobody will ever close),
            # or writing acp-chat-state.json / the persist file here would
            # race the active session's own writes and can clobber its
            # sessionId with this dead session's — kill the turn silently and
            # stop touching anything (_work only opens the idle flag).
            return {"code": "closed", "detail": "the chat session was closed", "usage": None}

        ran = bool((self._current or {}).get("ran"))
        # A question still open when its turn ends will never be answered
        # (omp's own timeout fired, or Stop) — close its card first.
        self._expire_elicitations("stopped" if stop is not None and not time_is_up else None)

        final_text = "".join(self._full_text)
        stop_reason = getattr(result, "stopReason", "") if result is not None else ""
        alive = self._client_alive() or bool((stop or {}).get("opening"))  # nothing was given to it
        # Did the model answer at all (S1-R6)? Decided BEFORE the reply line
        # is written: omp's error line is cut off the end of the reply (the
        # card below says it instead); when nothing is left, there is no
        # reply bubble.
        verdict = self._judge_turn(
            stop_reason, final_text, error_text,
            getattr(result, "usage", None) if result is not None else None, omp_mark,
        ) if alive else model_errors.NOTHING
        if result is not None:
            self._mapper.set_prompt_usage(getattr(result, "usage", None))
            # An empty text still goes through the mapper: it writes no
            # bubble but closes a thought that is still open (#902). After
            # text segments (D7) the mapper writes its own unflushed rest;
            # the verdict then only cuts omp's line off that rest's end.
            self._emit_transcript(self._mapper.map_final_assistant_message(
                final_text if verdict.reply is None else verdict.reply,
                stop_reason=_turn_end_reason(stop_reason)
                if stop is None or stop["outcome"] == "stopped" else "error",
                cut_forms=verdict.cut_forms,
            ))
        else:
            # No reply (the prompt failed, the child died): the open thought
            # and text segment land before the card below (N11) — then the
            # line that ends the turn, so the chat stops reading as working.
            self._emit_transcript(self._mapper.flush_on_abort())
            self._emit_transcript(self._mapper.map_final_assistant_message(
                "", stop_reason="error"))
        if result is not None and not no_answer and not self._journal_do("wait_for_reports", NATIVE_ID_WAIT_S):
            self._journal_do("native_ids_missing", "no_report")
        self._journal_do("reply_done", verdict.cut_forms)

        usage = getattr(result, "usage", None) if result is not None else None
        outcome: dict = {"code": None, "detail": "", "usage": usage, "stopReason": stop_reason}

        def end_turn() -> None:
            self._journal_turn_ended(outcome, result, stop)

        if not alive and not restart_failed:
            # The card offers the text of the turn that died — the
            # operator's, and only when its reply never came (`result` is
            # None): a child that exits right after a complete reply leaves
            # nothing to send again. The respawn below only reloads the
            # session — it never sends it again.
            offer = result is None and origin == ORIGIN_OPERATOR
            self._emit_error(
                "process_exit",
                error_text or f"child exited during turn {turn}",
                text="The ACP process died — reconnecting the session.",
                data=retry_data(text, ran) if offer else None,
            )
            outcome.update(code="process_exit", detail=error_text or f"child exited during turn {turn}")
            end_turn()
            self._restart_child()
        else:
            code, detail = _classify_turn(stop_reason, final_text, error_text, verdict) \
                if not mode_not_set else (MODE_NOT_SET, error_text)
            if code:
                outcome.update(code=code, detail=detail)
            if code == MODEL_UNREACHABLE:
                # Same rule as `turn_interrupted`: only the operator's own
                # text is offered again (and only whole).
                operator = origin == ORIGIN_OPERATOR
                self._emit_error(
                    code, detail,
                    text=_MODEL_UNREACHABLE_TEXT if operator else _MODEL_UNREACHABLE_NEUTRAL_TEXT,
                    data=retry_data(text, ran) if operator else None,
                )
            elif code == MODE_NOT_SET:
                self._emit_error(MODE_NOT_SET, detail, text=_MODE_NOT_SET_TEXT,
                                 data=retry_data(text, False) if origin == ORIGIN_OPERATOR else None)
            elif code and not restart_failed:
                data = {}
                if code == model_errors.PROVIDER_ERROR:
                    data = model_errors.refusal_data(verdict.status)
                    if origin == ORIGIN_OPERATOR:
                        data |= retry_data(text, ran)
                self._emit_error(code, detail, data=data or None)
        if stop is not None and not self._finish_stop(stop, end_turn):
            restart_failed = True
        if restart_failed and outcome["code"] is None:
            outcome.update(code="process_exit", detail="the omp child could not be restarted")
        if not_opened:
            outcome["notOpened"] = True
        end_turn()  # nothing when it has ended above
        self._remember_end()
        if result is not None and outcome["code"] is None and origin == ORIGIN_OPERATOR:
            self._note_first_answer(text, final_text if verdict.reply is None else verdict.reply)
        return outcome

    def _journal_turn(self, text: str, origin: Optional[str], message_id: Optional[str],
                      journal_id: Optional[str]) -> None:
        if self._journal is None:
            return
        thinking = self._thinking_option_id()
        self._journal_do(
            "turn_started", text, message_id=message_id or journal_id, origin=origin,
            attempt=self._attempt(message_id), model=self._config_value("model") or self._model,
            effort=self._config_value(thinking) if thinking else None)

    def _journal_turn_ended(self, outcome: dict, result: Any, stop: Optional[dict]) -> None:
        """The turn's end. `cancelled` only for a stop that is confirmed."""
        code, stop_reason = outcome.get("code"), outcome.get("stopReason") or None
        if stop is not None and stop["outcome"] != "stopped":
            reason, code = "error", STOP_INCOMPLETE
        elif stop_reason == "cancelled":
            reason = "cancelled"
        elif result is None and code == "process_exit":
            reason = "interrupted"
        elif code in (None, acp_chat_delivery.EMPTY_TURN) or result is not None \
                and code == "process_exit":
            reason = "completed"
        else:
            reason = "error"
        self._journal_do(
            "turn_ended", reason, stop_reason=stop_reason, code=code,
            detail=outcome.get("detail") or None, usage=outcome.get("usage"),
            by="harness" if result is not None and not (stop or {}).get("ended") else "adapter",
            background=stop["via"] if stop is not None else None, copy=self.transcript_path)

    def _emit_user_line(self, text: str, origin: Optional[str],
                        message_id: Optional[str]) -> None:
        """The message in the chat. It carries its id, and a further attempt
        of a message this conversation already shows adds no second bubble."""
        if message_id is not None:
            with self._lock:
                row, path = self._deliveries.get(message_id), self.transcript_path
            if row is not None and row["attempt"] > 1 and _shows_message(path, message_id):
                return
        entries = self._mapper.map_user_prompt(
            text, origin=origin if origin in _MC_ORIGINS else None)
        if message_id is not None:
            for entry in entries:
                entry["messageId"] = message_id
        self._emit_transcript(entries)

    def _prompt_once(self, text: str, context: Optional[str],
                     message_id: Optional[str] = None):
        with self._lock:
            client, sid = self._client, self._session_id
            if sid is None:
                # `_restart_child()` failed and left no session to prompt.
                raise acp_client.ACPError(
                    "no chat session — the omp child could not be restarted")
        # Here every message passes, whoever sent it and however often the
        # session was opened since the last one.
        if (why := self._confirm_mode()) is not None:
            raise ModeNotSet(why)
        with self._lock:
            if self._stop_requested:
                return acp_client.PromptResult(stopReason="cancelled")  # not even sent
            if message_id is not None and not self._closed:
                # BEFORE the text goes out: omp confirms nothing, so a crash
                # right after this line leaves "not confirmed", never
                # "not sent" (ADR-117 §5.2). Not writable: the turn fails and
                # the message stays undelivered.
                self._deliveries.handed_over(message_id)
        result = self._prompt_when_free(client, sid, _model_text(text, context))
        self._journal_do("prompt_answered")
        return result

    def _prompt_when_free(self, client: Any, sid: str, text: str):
        """`session/prompt`. omp refuses it while it works on something it
        began itself: the message then waits here and goes out as soon as omp
        takes it. Stop ends the waiting (and omp's own work)."""
        deadline = time.monotonic() + self._prompt_timeout
        waited = False
        while True:
            try:
                with self._asks():
                    return client.prompt(sid, text, timeout=max(1.0, deadline - time.monotonic())
                                         if waited else self._prompt_timeout)
            except acp_client.ACPError as exc:
                if self._journal is None or _ALREADY_WORKING not in f"{exc}" \
                        or time.monotonic() >= deadline:
                    raise
            if not waited:
                logger.info("the agent works by itself — the message waits")
            waited = True
            time.sleep(_RETRY_BUSY_S)
            with self._lock:
                if self._stop_requested or self._closed:
                    return acp_client.PromptResult(stopReason="cancelled")

    def _session_unknown(self, exc: BaseException) -> bool:
        """True when omp answered "Resource not found" for OUR session id —
        the child runs but never loaded the session."""
        message = f"{exc}"
        with self._lock:
            sid = self._session_id
        return bool(sid) and "Resource not found" in message and sid in message

    def _client_alive(self) -> bool:
        """False only when a REAL child process died. An injected/in-memory
        client (tests, Hermes in-process) has no `_proc` and counts as alive."""
        proc = getattr(self._client, "_proc", None)
        if proc is None:
            return True
        try:
            return proc.poll() is None
        except Exception:  # noqa: BLE001
            return False

    def _reopen_if_dead(self, *, only_at_rest: bool = False, offer: Optional[str] = None,
                        cards: Optional[list] = None) -> bool:
        """Is the session open, if need be on a new child? `only_at_rest`: a
        turn that runs does that itself. `offer`: the operator's text, not
        sent yet, for the card when it fails. `cards`: takes that card, for a
        caller that shows it later."""
        with self._reopen_lock:
            with self._lock:
                there = self._client is not None and self._session_id is not None
                known, busy = there or self._to_open is not None, self._busy
            if there and self._client_alive():
                return True
            if only_at_rest and (busy or not known):
                return True
            logger.info("omp child gone — reloading the session")
            return self._restart_child(offer, cards)

    def _restart_child(self, offer: Optional[str] = None, cards: Optional[list] = None) -> bool:
        """Respawn the child and re-`session/load` — history keeps its file.
        False when the respawn failed (its `process_exit` card is out): the
        next message, or the next setting, tries the SAME session again. A
        failed start of a process never ends a conversation."""
        self._expire_elicitations()
        try:
            self._client.close()
        except Exception:  # noqa: BLE001
            pass
        self._to_open = self._to_open or {
            "sessionId": self._session_id,
            "transcript": str(self.transcript_path) if self.transcript_path else "",
            "source": "restart",
        }
        self._session_id = None
        try:
            self._connect(dict(self._to_open))
        except Exception as exc:  # noqa: BLE001 — a failed respawn stays visible
            logger.error("child restart failed: %s", exc)
            if self._opening is not None and self._opening["over"]:
                return False  # the operator's wish, not a failure
            card = functools.partial(self._emit_error, "process_exit", f"restart failed: {exc}",
                                     data=retry_data(offer, False) if offer else None)
            self._shut_since = self._shut_since or _now_iso()
            card() if cards is None else cards.append(card)
            return False
        self._to_open = None
        self._opens_again()
        return True

    def _opens_again(self) -> None:
        """Said before anything runs: no reader sees a message at work in a
        chat that does not open."""
        if self._shut_since is not None:
            self._shut_since = None
            self._journal_do("state", **self._not_open())

    def _not_open(self) -> dict:
        """The field ``not_open`` of the journal, for as long as there is
        something to say or to take back."""
        since = self._shut_since
        if since is not None:
            return {"not_open": {"since": since, "code": "process_exit", "next_try": self._next_try}}
        return {"not_open": None} if self._journal_do("known_state", "not_open") else {}

    def note_not_open(self, chat_id: str, facts: Optional[dict]) -> None:
        """A further chat that has never opened has no journal to say it in."""
        with self._lock:
            if facts is None and chat_id not in self._chats_not_open:
                return
            if facts is None:
                del self._chats_not_open[chat_id]
            else:
                self._chats_not_open[chat_id] = facts
        self._write_state()

    # ------------------------------------------------------------------
    # ACP events
    # ------------------------------------------------------------------

    def _on_event(self, params: dict) -> None:
        self._heard_at = time.monotonic()
        try:
            update = params.get("update") or {}
            su = update.get("sessionUpdate")
            with self._lock:
                replaying = self._replaying
                if replaying:
                    kind = su if isinstance(su, str) and su else "unknown"
                    self._replayed[kind] = self._replayed.get(kind, 0) + 1
            # isinstance first: `su` comes from the agent, and a list or a
            # dict there would make the set lookup raise.
            if isinstance(su, str) and su in _STATE_UPDATES:
                self._apply_state_update(update, su)
            if su == "tool_call" and not replaying:
                self._note_a_step()
            if su == "usage_update":
                # State, not a chat line: a load's replay ends on the
                # session's current fill, which is exactly the reading.
                self._apply_context_fill(update)
            if replaying:
                # A load's replay (see _muted_replay): state only — no
                # mapper, no transcript, no preview, no turn text.
                return
            with self._lock:
                if self._quiet_reply is not None:
                    # The answer to a command of the daemon's own, and the
                    # last updates of the jobs it ended: not the chat's.
                    if su == "agent_message_chunk":
                        self._quiet_reply.append((update.get("content") or {}).get("text") or "")
                    return
            if su == "agent_message_chunk":
                content = update.get("content") or {}
                if content.get("type") == "text":
                    self._full_text.append(content.get("text") or "")

            self._journal_do("update", params)
            for entry in self._mapper.map_update(params, stream=True):
                if not acp_chat_events.is_volatile(entry):
                    self._emit_transcript([entry])
                    continue
                if entry.get("customType") == acp_chat_events.TOOL_OUTPUT_CUSTOM_TYPE:
                    # Live tool output (P1): own per-call throttle in the
                    # mapper, never the text-preview throttle below.
                    self._emit_preview([entry])
                    continue
                body = entry.get("content") or ""
                live = model_errors.live_text(body)
                if live is None:
                    # Shown when it goes on, or when the turn has ended and
                    # omp says what it is.
                    self._throttle["pending"] = None
                    continue
                if live != body:
                    entry = {**entry, "content": live}
                if acp_chat_events.preview_flush_due(self._throttle, time.monotonic()):
                    self._throttle["chars"] = len(body)
                    self._throttle["at"] = time.monotonic()
                    self._throttle["pending"] = None
                    self._emit_preview([entry])
                else:
                    self._throttle["pending"] = entry
        except Exception:  # noqa: BLE001 — a broken update must not kill the turn
            logger.exception("event handling failed")

    def _note_a_step(self) -> None:
        """In the mirror at once: a card after a crash has to know it too."""
        with self._lock:
            if self._current is None or self._current.get("ran"):
                return
            self._current["ran"] = True
            self._write_state()

    #: A model that is asked again answers within seconds, usually. Said only
    #: when the operator has waited this long.
    RETRY_SAID_AFTER_S = 10.0

    def _on_report(self, report: dict) -> None:
        if report.get("type") == "retry":
            if report.get("session") == self._session_id:
                self._journal_do("nothing_is_written")
            self._on_retry(report)
        elif report.get("type") == "writing":
            self._journal_do("step_being_written", report)
        else:
            self._journal_do("report", report)

    def _on_retry(self, report: dict) -> None:
        """omp asks the model again by itself (``auto_retry_start``). On ACP
        it says nothing of that, and the chat would only "work" for minutes.
        Once per turn, and only for the conversation itself."""
        with self._lock:
            current = self._current
            if current is None or self._closed or report.get("session") != self._session_id \
                    or current.get("retrySaid") or time.monotonic() - self._turn_began < self.RETRY_SAID_AFTER_S:
                return
            current["retrySaid"] = True
        busy = model_errors.refusal_data(report.get("status")).get("refusal") == "limit"
        self._emit_notice(MODEL_BUSY if busy else MODEL_RETRY, _MODEL_BUSY_TEXT if busy else _MODEL_RETRY_TEXT)

    def _apply_context_fill(self, update: dict) -> None:
        """`usage_update` -> `_context`. Same validation as the task path
        (bridge.py G5) and the chat mapper: ints, size > 0, 0 <= used <= size.
        Anything else is ignored — it never replaces a good reading."""
        size, used = update.get("size"), update.get("used")
        if isinstance(size, bool) or isinstance(used, bool):
            return
        if not (isinstance(size, int) and size > 0
                and isinstance(used, int) and 0 <= used <= size):
            return
        with self._lock:
            self._context = {"used": used, "size": size,
                             "pct": round(used / size * 100.0, 1)}

    def _apply_state_update(self, update: dict, su: str) -> None:
        """One of `_STATE_UPDATES` -> in-memory state + the state mirror.
        No chat line here: outside a replay the mapper writes the quiet
        `acp-mode` line for `current_mode_update` (the live chip)."""
        if su == "config_option_update":
            self._set_config_options(update.get("configOptions"))
            if (mode := self._config_value("mode")) is not None:
                self._heard_mode(mode)
            self._write_state()
        elif su == "available_commands_update":
            self._set_commands(update.get("availableCommands"))
            self._write_state()
        elif su == "current_mode_update":
            # P3: plan mode on/off. The configOptions row is what the
            # backend's mode capabilities read.
            mode_id = update.get("currentModeId")
            if isinstance(mode_id, str) and mode_id:
                with self._lock:
                    for opt in self._config_options:
                        if opt.get("id") == "mode":
                            opt["currentValue"] = mode_id
                self._heard_mode(mode_id)
                self._write_state()
        elif su == "session_info_update":
            info = {k: update.get(k) for k in ("title", "updatedAt")
                    if isinstance(update.get(k), str)}
            if info:
                with self._lock:
                    self._session_info = {**self._session_info, **info}
                self._write_state()

    def _on_permission(self, params: dict) -> str:
        """Delegate to the bridge's policy helper — ONE decision path for
        tasks and chat. An unimportable bridge falls back to the same rule
        the helper applies for `yolo`, and rejects otherwise (fail-closed).

        `yolo` means nobody is actually being asked — the request/decision
        pair still gets written to the transcript (`auto_approved=True`
        marks them `display: False`, see the mapper docstrings) so the
        chat view stops filling with self-answered permission cards
        between every tool call (task 663f70fb)."""
        auto_approved = self._permission_policy == "yolo"
        request = self._journal_do("permission_opened", params, auto=auto_approved)
        try:
            self._emit_transcript(
                self._mapper.map_permission_request(params, auto_approved=auto_approved)
            )
        except Exception:  # noqa: BLE001
            pass
        try:
            import bridge  # lazy: the daemon must boot without the driver

            choice = bridge._acp_permission_decision(
                params, policy=self._permission_policy, task_id=self._task_id
            )
        except Exception as exc:  # noqa: BLE001
            logger.warning("permission helper unavailable (%s); fail-closed", exc)
            choice = (acp_client.ALLOW_ALWAYS
                      if self._permission_policy == "yolo"
                      else acp_client.REJECT_ONCE)
        self._journal_do("request_closed", request, "answered", answer=choice)
        try:
            self._emit_transcript(
                self._mapper.map_permission_outcome(params, choice, auto_approved=auto_approved)
            )
        except Exception:  # noqa: BLE001
            pass
        return choice

    #: So long a permission waits for somebody. Then it is refused.
    PERMISSION_WAITS_S = 600.0

    def _on_permission_request(self, rpc_id: Any, params: dict) -> Optional[str]:
        """omp asks whether it may (reader thread). What the policy answers by
        itself goes the old way. Everything else becomes a card, answered like
        a question (:meth:`answer`); it is refused when the turn ends, at a
        Stop, when nobody answers in time, and when the daemon starts anew."""
        tool = params.get("toolCall") if isinstance(params.get("toolCall"), dict) else {}
        if self._permission_policy == "yolo":
            return self._on_permission(params)  # nobody watches: no card, also for a kind that is refused
        if not any(isinstance(o, dict) and isinstance(o.get("optionId"), str) and o["optionId"] for o in params.get("options") or []):
            logger.warning("a permission without a choice is refused")
            return acp_client.REJECT_ONCE
        call = str(tool.get("toolCallId") or "") or None
        with self._lock:
            # Asked once more about the same call: the first card is closed,
            # before the new one gets its id.
            before = [k for k, e in self._elicitations.items() if call and e.get("call") == call]
        for other in before:
            self._expire_elicitations(only=other)
        # omp asks before it says which tool the call is of, but its own file
        # has it already.
        self._ask_permission(rpc_id, acp_chat_events.permission_asked(params, self._resolve_tool_name(call) if call else None), call)
        return None

    def _ask_permission(self, rpc_id: Any, asked: dict, call: Optional[str], *, by_question: bool = False) -> None:
        """The card, its clock and both records. ``by_question``: omp asked
        with an ordinary question and hears the answer as one."""
        request_id = self._journal_do("permission_asked", asked, call) or f"perm-{uuid.uuid4().hex[:12]}"
        options = [{"const": c["id"], "title": str(c.get("name") or c["id"])[:200], "kind": str(c.get("kind") or ""),
                    **({"lasts": True, "covers": c["covers"]} if "covers" in c else {})}
                   for c in asked["choices"] if isinstance(c["id"], str) and c["id"]]
        schema = {"type": "object", "required": ["choice"], "properties": {"choice": {"type": "string", "oneOf": options}}}
        waits = threading.Timer(self.PERMISSION_WAITS_S, self._expire_elicitations, kwargs={"reason": "timeout", "only": request_id})
        waits.daemon = True
        with self._lock:
            self._elicitations[request_id] = {
                "id": request_id, "rpcId": rpc_id, "message": asked["title"], "schema": schema, "at": _now_iso(),
                "planApproval": False, "options": options, "call": call, "timer": waits, "byQuestion": by_question}
        waits.start()
        self._write_state()  # first, as in `_ask_question`
        self._emit_transcript(self._mapper.map_elicitation(request_id, asked["title"], schema, permission=True, asked=asked))

    @staticmethod
    def _tell(client: Any, item: dict, choice: Optional[str]) -> None:
        """The answer to a permission in the form it was asked in. ``None``:
        nobody has chosen, and that is a "no" in omp's own words where it has one."""
        no = next((o["const"] for o in item["options"] if o["kind"] == acp_client.REJECT_ONCE), None)
        if item["byQuestion"]:
            client.respond(item["rpcId"], {"action": "accept", "content": {"value": choice or no}})
        elif choice is not None:
            client.permit(item["rpcId"], choice)
        else:
            client.refuse(item["rpcId"])

    def _refuse_quietly(self, item: dict) -> None:
        """Close an open request towards omp without a choice of anybody."""
        client = self._client
        if client is None:
            return
        try:
            if "options" in item:
                self._tell(client, item, None)
            else:
                client.respond(item["rpcId"], {"action": "cancel"})
        except Exception:  # noqa: BLE001 — best effort, omp may be gone
            pass

    #: omp persists the assistant message (with the call) at message end,
    #: just before the tool starts — a short wait covers a slow flush.
    _NAME_LOOKUP_TRIES = 3
    _NAME_LOOKUP_WAIT_S = 0.05

    def _omp_session_file(self, sid: Optional[str] = None) -> Optional[Path]:
        """omp's OWN file of the current session: the file named after the
        session in the session folder. Since S1-R3 MC's copy lives in `.mc/`,
        so that folder holds only omp's files. In a tree not moved yet MC's
        old copy can still sit there (same id, often the younger file):
        neither our own sink nor any file with MC's header is taken. Only
        regular files: this runs during a turn, and opening a FIFO named
        like the session would stall it."""
        sid, own = sid or self._session_id, self.transcript_path
        if not sid:
            return None
        suffix = f"_{sid}.jsonl"
        try:
            candidates = [
                p for p in self._sessions_dir.iterdir()
                if p.name.endswith(suffix) and p != own and p.is_file()
                and not acp_chat_events.is_mc_sink(p)
            ]
            return max(candidates, key=lambda p: p.stat().st_mtime) if candidates else None
        except OSError:
            return None

    def _resolve_tool_name(self, tool_call_id: str) -> Optional[str]:
        for attempt in range(self._NAME_LOOKUP_TRIES):
            name = acp_chat_events.omp_tool_name(self._omp_session_file(), tool_call_id)
            if name:
                return name
            if attempt + 1 < self._NAME_LOOKUP_TRIES:
                time.sleep(self._NAME_LOOKUP_WAIT_S)
        return None

    #: How often and how long the end of a turn waits for omp's final line
    #: of that turn (S1-R6). omp writes it when the message ends; whether
    #: that is always on disk before the prompt reply is not proven.
    _OMP_LINE_TRIES = 5
    _OMP_LINE_WAIT_S = 0.1

    def _omp_file_mark(self) -> tuple[Optional[Path], int]:
        """omp's own file of this session and its size now — the next
        turn's lines start there. `(None, 0)` when omp has no file yet (the
        session's first turn: then the whole file is this turn)."""
        path = self._omp_session_file()
        if path is None:
            return None, 0
        try:
            return path, path.stat().st_size
        except OSError:
            return None, 0

    def _omp_turn_line(self, since: tuple[Optional[Path], int], *, wait: bool = True
                       ) -> "Optional[model_errors.OmpTurnEnd]":
        """omp's line that ended this turn (and its retried attempts), from
        omp's OWN session file — None when there is none (no file,
        unreadable, a file that shrank, or no final line within the short
        wait)."""
        tries = self._OMP_LINE_TRIES if wait else 1
        for attempt in range(tries):
            path = self._omp_session_file()
            if path is not None:
                start = since[1] if since[0] == path else 0
                lines = _read_lines_from(path, start)
                if lines is not None:
                    end = model_errors.omp_turn_end(lines)
                    if end is not None:
                        return end
            if attempt + 1 < tries:
                time.sleep(self._OMP_LINE_WAIT_S)
        return None

    def _judge_turn(self, stop_reason: str, final_text: str, error_text: str,
                    usage: Any, since: tuple[Optional[Path], int]
                    ) -> "model_errors.ChatTurnVerdict":
        """`model_errors.classify_chat_turn` with omp's line of this turn.
        Waited for only when the turn may have failed; else what is there."""
        end = None
        if not error_text and stop_reason != "cancelled":
            end = self._omp_turn_line(
                since, wait=model_errors.needs_omp_line(stop_reason, final_text, error_text))
        return model_errors.classify_chat_turn(
            stop_reason=stop_reason, final_text=final_text, error_text=error_text,
            usage=usage, omp_line=end.message if end is not None else None,
            omp_retried=end.retried if end is not None else (),
        )

    #: So long a question waits in the journal for the call that asks it.
    QUESTION_WAITS_S = 0.5

    def _on_elicitation(self, rpc_id: Any, params: dict) -> None:
        """P3: omp asks (`elicitation/create`). Called on the ACP reader
        thread — record, write the card line, return; the operator answers
        through the `answer` op. Only form mode is supported: a URL-mode
        request (or a schema we cannot render) is declined at once, so omp
        falls back to its own default instead of waiting forever."""
        schema = clean_schema(params.get("requestedSchema")) \
            if params.get("mode", "form") == "form" else None
        client = self._client
        if schema is None:
            logger.warning("elicitation declined: mode=%r, unusable schema",
                           params.get("mode"))
            if client is not None:
                client.respond(rpc_id, {"action": "decline"})
            return
        about = acp_chat_events.tool_question(params.get("message"), schema)
        if about is not None:
            # Its text ends in the middle of long code. What is allowed is the
            # step's input, whole; when it is not certain which step, only "no".
            call, given = self._journal_do("asked_step", about, params["message"]) or (None, None)
            self._ask_permission(rpc_id, acp_chat_events.tool_question_asked(about, params["message"], call, given), call, by_question=True)
            return
        message = str(params.get("message") or "")
        if is_plan_approval(message, schema, self._can_be_about_a_plan):
            sentence, title, shown = acp_chat_events.plan_asked(message)
            self._ask_plan(rpc_id, sentence, title, shown, acp_chat_events.find_plan(self._omp_session_file(), title, shown),
                           acp_chat_events.plan_choices(schema))
            return
        self._ask_question(rpc_id, message.strip()[:_MAX_MESSAGE_CHARS], schema)

    def _can_be_about_a_plan(self, message: str) -> Optional[bool]:
        """omp asks for it in plan mode. Else a plan of this session that the
        question shows makes it one. ``None``: not certain, also when another
        omp runs than the one whose words are known."""
        with self._lock:
            mode = PLAN_MODE in (self._config_value("mode"), self._choices.get("mode"))
            version = (getattr(self._client, "agent_info", None) or {}).get("version")
        if mode:
            return True
        shows = acp_chat_events.shows_a_plan(self._omp_session_file(), message)
        return None if shows is False and version != acp_chat_events.PLAN_WORDS_OF else shows

    def _ask_plan(self, rpc_id: Any, sentence: str, title: Optional[str], shown: Optional[str], found: "Optional[acp_chat_events.Plan]",
                  values: list[str]) -> None:
        """The card with the whole plan. When it is not certain that it is
        whole, it says so and offers only what is known not to start it,
        which can be nothing: the card can still be declined. The one place
        that decides it: no layer behind the daemon takes less."""
        if len(sentence) > acp_chat_events.PLAN_SENTENCE_CHARS:
            found = None
        choices = [{"const": v, "title": v, **({"code": code} if (code := acp_chat_events.PLAN_CODES.get(v)) else {})}
                   for v in values if found is not None or not acp_chat_events.starts_a_plan(v)]
        schema = {"type": "object", "properties": {"value": {"type": "string", "oneOf": choices}}, "required": ["value"]}
        text = found.text if found is not None else shown
        message = (sentence if text is None else f"{sentence}\n{text}").strip()
        self._ask_question(
            rpc_id, message if found is not None else message[:_MAX_MESSAGE_CHARS], schema, plan_approval=True,
            plan_title=title[:300] if title else None,
            plan=None if found is None else {"found": found, "asked": (sentence, title, shown), "values": values})

    def _plan_has_changed(self, elicitation_id: str, content: Any) -> bool:
        """Somebody approves a plan that is another one by now, and the agent
        works from the file: then the card is over, and the new plan is a new
        question."""
        with self._lock:
            pending = self._elicitations.get(elicitation_id)
        plan = (pending or {}).get("plan")
        choice = content.get("value") if isinstance(content, dict) else None
        if plan is None or choice not in plan["values"] or not acp_chat_events.starts_a_plan(choice):
            return False
        found = plan["found"]
        if all(acp_chat_events.read_plan(path) == found.text for path in found.files):
            return False
        now = acp_chat_events.plan_again(found, plan["asked"][1])
        with self._lock:  # one step: a turn that ends meanwhile finds the old card or the new one
            if self._elicitations.get(elicitation_id) is not pending:
                return False  # somebody was faster: `not_pending`
            del self._elicitations[elicitation_id]
            self._emit_transcript(self._mapper.map_elicitation_result(elicitation_id, "expired", reason="plan_changed"))
            self._journal_do("request_closed", elicitation_id, "expired", reason="plan_changed")
            self._ask_plan(pending["rpcId"], *plan["asked"], now, plan["values"])
        return True

    def _ask_question(self, rpc_id: Any, message: str, schema: dict, *, plan_approval: bool = False,
                      plan_title: Optional[str] = None, plan: Optional[dict] = None) -> None:
        """The card of a question, its row, and both records."""
        elicitation_id = "el-" + uuid.uuid4().hex[:12]
        cut = plan_approval and plan is None
        with self._lock:  # one step: whatever ends it writes behind these lines
            self._elicitations[elicitation_id] = {
                "id": elicitation_id, "rpcId": rpc_id, "message": message,
                "schema": schema, "at": _now_iso(), "planApproval": plan_approval, "plan": plan,
            }
            self._write_state()  # first: the next daemon ends the cards it finds there
            self._emit_transcript(self._mapper.map_elicitation(
                elicitation_id, message, schema, plan_approval=plan_approval, plan_cut=cut, plan_title=plan_title,
                recorded=self._journal is not None and self._journal_status()["ok"],
                counted=acp_journal_mapper.only_counts(message, schema),
            ))
            self._journal_do("question_opened", elicitation_id, message, schema, plan_approval, cut, plan_title)
        if self._journal is not None:
            due = threading.Timer(self.QUESTION_WAITS_S, self._journal_do, ("question_due", elicitation_id))
            due.daemon = True
            due.start()

    # ------------------------------------------------------------------
    # sinks + state
    # ------------------------------------------------------------------

    def _emit_transcript(self, entries: list[dict]) -> None:
        """Under `_lock`, like `_write_state`: once close() has set
        `_closed`, no thread of this session — the worker, the ACP reader,
        the pump — writes into the transcript the next session shares."""
        if not entries:
            return
        with self._lock:
            if self._closed or self._sink is None:
                return
            try:
                # P2: tool pictures land next to the transcript (media/), the
                # line keeps only their reference.
                self._sink.write(acp_chat_events.ACPEventMapper.dump(
                    entries, media_writer=self._sink.write_media
                ))
            except Exception:  # noqa: BLE001 — the chat view never kills the turn
                logger.exception("transcript write failed")
            self._look_after_copy(self._sink)
            # D7: a text segment is on record — a withheld snapshot of it
            # never follows it into the preview channel, and the next
            # segment's first snapshot goes out at once.
            if any(acp_chat_events.is_text_line(e) for e in entries):
                self._throttle["pending"] = None
                self._throttle["chars"] = -10 ** 9

    #: Seconds until lines of the copy that wait are tried again although no
    #: new one comes.
    COPY_RETRY_S = 5.0

    def _look_after_copy(self, sink: "acp_chat_events.ChatEventSink") -> None:
        """Under `_lock`. The copy did not take its lines: they are tried
        again until it does, also when another session is open by then. What
        had to be given up is said in the chat."""
        if sink.problem is not None:
            if sink not in self._copies_waiting:
                self._copies_waiting.append(sink)
                timer = threading.Timer(self.COPY_RETRY_S, self._retry_copy, [sink])
                timer.daemon = True
                timer.start()
            return
        if sink.lost:
            lost, sink.lost = sink.lost, 0
            sink.write(acp_chat_events.ACPEventMapper.dump(self._mapper.map_chat_error(
                COPY_INCOMPLETE, f"{lost} line(s)", _COPY_INCOMPLETE_TEXT)))

    def _retry_copy(self, sink: "acp_chat_events.ChatEventSink") -> None:
        with self._lock:
            self._copies_waiting.remove(sink)
            sink.retry()
            if not self._closed or sink.problem is None:
                self._look_after_copy(sink)
            if not self._closed:
                self._write_state()

    def _emit_preview(self, entries: list[dict]) -> None:
        if not entries:
            return
        with self._lock:
            if self._closed or self._preview is None:
                return
            try:
                self._preview.write(acp_chat_events.ACPEventMapper.dump(entries))
            except Exception:  # noqa: BLE001
                logger.exception("preview write failed")

    def _emit_error(self, code: str, detail: str = "", text: Optional[str] = None,
                    data: Optional[dict] = None) -> None:
        """`data`: extra fields of the card (e.g. `model` for
        `session_reset`/`model_missing`, `retryText`) — never `code` or
        `detail`, never a None value (`ACPEventMapper.map_chat_error`)."""
        with self._lock:
            self._last_error = {"code": code, "detail": str(detail)[:2000],
                                "at": _now_iso()}
        self._emit_transcript(self._mapper.map_chat_error(code, detail, text, data=data))
        self._journal_do("error", code, text or str(detail) or code, str(detail), data)
        self._write_state()

    def _emit_notice(self, code: str, text: str, data: Optional[dict] = None) -> None:
        self._emit_transcript(self._mapper.map_chat_notice(code, text, data))
        self._journal_do("notice", code, text, data)

    def _absorb_session_result(self, result: Optional[dict]) -> None:
        """`session/new`/`session/load` carry the initial configOptions. Live
        omp sends `availableCommands` only as a notification; reading it here
        too costs nothing and helps a server that does include it."""
        if not isinstance(result, dict):
            return
        self._set_config_options(result.get("configOptions"))
        self._set_commands(result.get("availableCommands"))

    def _set_config_options(self, options: Any) -> None:
        if not isinstance(options, list):
            return
        # A copy: config() edits currentValue in place, and that must never
        # write through into the client's session result.
        copied = self._shown_options(
            json.loads(json.dumps([o for o in options if isinstance(o, dict)])))
        with self._lock:
            self._config_options = copied
            self._config_pushes += 1

    @staticmethod
    def _full_option_set(answer: Any, option_id: str) -> Optional[list]:
        """The option set from a `session/set_config_option` reply, as a
        copy — or `None` when the reply carries no full set.

        A full set names the option that was just set. Anything else is a
        placeholder, not the agent's state: `hermes acp` answers every set
        with `configOptions: []` (no typed options yet), and taking that
        would wipe the model row and the effort chip."""
        options = answer.get("configOptions") if isinstance(answer, dict) else None
        if not isinstance(options, list):
            return None
        rows = [o for o in options if isinstance(o, dict)]
        if not any(o.get("id") == option_id for o in rows):
            return None
        return json.loads(json.dumps(rows))

    def _set_commands(self, commands: Any) -> None:
        if not isinstance(commands, list):
            return
        with self._lock:
            self._commands = [c for c in commands if isinstance(c, dict)]

    def _write_state(self) -> None:
        """Mirror the state next to the transcript, where the backend reads
        it (same mount). Atomic rename: a reader never sees half a file.

        Under `_lock`, with a tmp name of its own: the worker writes outside
        the lock while socket handlers write under it, and two writers
        sharing ONE tmp file truncated each other's half-written file and
        renamed it into place (torn JSON, review #777). The lock also keeps
        snapshot and rename in order, so an older snapshot can never land
        after a newer one.

        A retired session (`_closed`) writes nothing — from any thread. Its
        ACP reader still hands over buffered updates while close() waits
        for the child; one of them rewriting the mirror with `busy: false`
        would hide the reply it cut off from the next start (S1-R5)."""
        target = self.state_file
        with self._lock:
            if self._closed or self._held:
                return
            if self._journal is not None:
                thinking = self._thinking_option_id()
                self._journal_do(
                    "state", model=self._config_value("model"), mode=self._config_value("mode"),
                    effort=self._config_value(thinking) if thinking else None,
                    title=self._session_info.get("title"), options=self._config_options,
                    commands=self._commands, **self._not_open())
            payload = self.state()
            tmp = target.with_name(f"{target.name}.{os.getpid()}.{threading.get_ident()}.tmp")
            try:
                target.parent.mkdir(parents=True, exist_ok=True)
                with open(tmp, "w", encoding="utf-8") as fh:
                    json.dump(payload, fh, ensure_ascii=False)
                os.replace(tmp, target)
            except OSError:
                logger.warning("state mirror unavailable: %s", target)
                try:
                    os.unlink(tmp)
                except OSError:
                    pass

    def _read_persisted(self) -> dict:
        """The session to resume at start: `{"sessionId", "transcript",
        "source"}`, or `{}` when nothing names one (S1-R4).

        A chain — the first source naming BOTH a session id and a
        transcript wins:

        1. the pointer `acp-chat.json` in `state_dir`. The container keeps it
           in the sessions folder, on the mount (`build_session`), so it
           survives a recreate; Hermes keeps it in its workspace.
        2. the state mirror `acp-chat-state.json` next to it — the way over
           the deploy of S1-R4: the old image kept its pointer in the
           unmounted `$OMP_HOME`, but already wrote this file on the mount.

        One exception: a state mirror strictly NEWER than the pointer that
        names ANOTHER session wins over it (the pointer went stale, see
        below). A newer mirror naming the same session is normal operation
        and changes nothing.

        The old place `$OMP_HOME/acp-chat.json` is never read: a new image
        always means a recreate, so it is empty there — and a stale one
        must never win over the mirror. The caller follows a moved
        transcript (`sink_migration.remap`)."""
        pointer, pointer_at = _named_session(self.persist_file)
        mirror, mirror_at = _named_session(self.state_file)
        if pointer and mirror and mirror[0] != pointer[0] and mirror_at > pointer_at:
            # The pointer went stale. Every switch writes it first, so a
            # NEWER mirror naming ANOTHER session means it stopped being
            # written: a rollback to an image that writes only the mirror
            # (and a forward deploy after it), or a pointer write that
            # failed (only a log line). Reopening the pointer's session would
            # silently undo the conversation the operator had open last.
            logger.warning("the pointer names %s, the newer state mirror %s — "
                           "following the state mirror", pointer[0], mirror[0])
            pointer = None
        for source, named in ((RESUME_POINTER, pointer), (RESUME_STATE, mirror)):
            if named is not None:
                return {"sessionId": named[0], "transcript": named[1], "source": source}
        return {}

    def _write_persisted(self, more: Optional[dict] = None) -> None:
        """Point at the current session. Only `sessionId` and `transcript`
        are rewritten: fields this daemon does not know (P4 adds
        `homeSessionId`) stay as they are. Never copies the state mirror."""
        target = self.persist_file
        with self._lock:
            if self._closed:
                # Retired: the pointer belongs to the next session now.
                return
            payload = _read_json_object(target)
            payload["sessionId"] = self._session_id
            payload["transcript"] = str(self.transcript_path) if self.transcript_path else ""
            payload.update(more or {})
            tmp = target.with_suffix(".json.tmp")
            try:
                target.parent.mkdir(parents=True, exist_ok=True)
                with open(tmp, "w", encoding="utf-8") as fh:
                    json.dump(payload, fh, ensure_ascii=False)
                os.replace(tmp, target)
            except OSError:
                logger.warning("session id not persisted: %s", target)


def retry_data(text: Any, ran: bool = False) -> dict:
    """`{"retryText": text}` for a card that offers "Send again" — only for
    a non-empty text of at most RETRY_TEXT_MAX_CHARS; `{}` otherwise. Never
    a shortened text: the button sends exactly what the operator wrote, or
    the card has no button. `ran`: steps of the turn had run already, and
    sending it again can run them a second time; the card says so."""
    if isinstance(text, str) and text.strip() and len(text) <= RETRY_TEXT_MAX_CHARS:
        return {"retryText": text, **({"ran": True} if ran else {})}
    return {}


def _origin_of(value: Any) -> Optional[str]:
    """A prompt's `origin` as the session keeps it: ORIGIN_OPERATOR, one of
    `_MC_ORIGINS`, or None (unknown — anything else, a missing field, a
    value of the wrong type from the socket)."""
    if value == ORIGIN_OPERATOR or value in _MC_ORIGINS:
        return str(value)
    return None


def _ended_reason(outcome: Optional[dict]) -> str:
    """How a turn ended, as its message's delivery state says it. None: the
    job itself failed."""
    if outcome is None:
        return "error"
    if outcome.get("code"):
        return str(outcome["code"])
    return acp_chat_delivery.CANCELLED if outcome.get("stopReason") == "cancelled" \
        else acp_chat_delivery.ANSWERED


def _shows_message(path: Optional[Path], message_id: str) -> bool:
    """True when the transcript at `path` already holds this message's line."""
    lines = _read_lines_from(path, 0, limit=None) if path is not None else None
    for line in lines or []:
        if message_id not in line:
            continue
        try:
            entry = json.loads(line)
        except ValueError:
            continue
        if isinstance(entry, dict) and entry.get("messageId") == message_id:
            return True
    return False


def _job(kind: str, text: str, origin: Optional[str] = None,
         request_id: Optional[str] = None, context: Optional[str] = None,
         message_id: Optional[str] = None) -> dict:
    """A job for the worker; `origin`, `requestId`, `context` and `messageId`
    only when known, so a job of an unknown author looks exactly as it did
    before."""
    job = {"kind": kind, "text": text}
    if origin is not None:
        job["origin"] = origin
    if request_id is not None:
        job["requestId"] = request_id
    if context:
        job["context"] = context
    if message_id is not None:
        job["messageId"] = message_id
    return job


def _context_of(value: Any) -> Optional[str]:
    """A prompt's run context as the session keeps it: a non-empty string,
    at most CONTEXT_MAX_CHARS, or None (missing, empty, wrong type)."""
    if not isinstance(value, str) or not value.strip():
        return None
    return value.strip()[:CONTEXT_MAX_CHARS]


def handoff_context_cap(env: Optional[Mapping[str, str]] = None) -> int:
    """The cap of a switch's handoff package: OMP_ACP_CONTEXT_MAX_CHARS_HANDOFF
    when it is a positive whole number, else CONTEXT_MAX_CHARS_HANDOFF. Read
    per switch, so a changed value needs no daemon restart."""
    raw = (os.environ if env is None else env).get("OMP_ACP_CONTEXT_MAX_CHARS_HANDOFF")
    try:
        value = int(str(raw).strip()) if raw is not None else 0
    except ValueError:
        value = 0
    return value if value > 0 else CONTEXT_MAX_CHARS_HANDOFF


def handoff_context_of(value: Any, env: Optional[Mapping[str, str]] = None) -> Optional[str]:
    """A switch's handoff package as the first prompt carries it: a
    non-empty string, at most :func:`handoff_context_cap` characters — the
    run context's 8 000 never applies here — or None."""
    if not isinstance(value, str) or not value.strip():
        return None
    return value.strip()[:handoff_context_cap(env)]


def handoff_text_of(value: Any, env: Optional[Mapping[str, str]] = None) -> str:
    """The text of a switch's first prompt: the switch's own `handoffText`
    when it sends a string (empty allowed), else OMP_ACP_HANDOFF_TEXT when
    that is set (empty allowed), else HANDOFF_TEXT."""
    if isinstance(value, str):
        return value.strip()[:RETRY_TEXT_MAX_CHARS]
    configured = (os.environ if env is None else env).get("OMP_ACP_HANDOFF_TEXT")
    if configured is not None:
        return configured.strip()[:RETRY_TEXT_MAX_CHARS]
    return HANDOFF_TEXT


def _model_text(text: str, context: Optional[str]) -> str:
    """What the model reads for one turn: the run context first, then the
    operator's text — or the text unchanged when there is no context. A
    switch's first prompt may carry a package and no text (OMP_ACP_HANDOFF_TEXT
    empty): the model then reads the package alone."""
    if context and text:
        return f"{context}\n\n{text}"
    return context or text


def chat_child_env(base: "Mapping[str, str]") -> dict:
    """The environment of the chat's `omp acp` child: ``base`` marked as the
    chat (MC_SESSION_ROLE), with its own task-context file and without the
    run ids of the boot env (see CHAT_SESSION_ROLE). ``base`` is not
    changed."""
    env = {k: v for k, v in base.items() if k not in _RUN_CONTEXT_KEYS}
    env["MC_SESSION_ROLE"] = CHAT_SESSION_ROLE
    env["MC_CONTEXT_ENV_PATH"] = CHAT_CONTEXT_ENV_PATH
    return env


def _request_id_of(value: Any) -> Optional[str]:
    """A `new_session` request id as the daemon keeps it: a short token
    (`_REQUEST_ID_RE`) or None. Anyone who reaches the socket picks it, and
    it lands in the mirror and on the card."""
    if isinstance(value, str) and _REQUEST_ID_RE.fullmatch(value):
        return value
    return None


def _clean_reset_row(raw: Any, partial: bool = False) -> Optional[dict]:
    """One `resets` row in the shape the daemon writes, or None.

    Required: `id`, `via` (VIA_*), `outcome` (RESET_*). Optional: `at`,
    `previousSessionId`, `sessionId`, `reason`, `requestId`, `kept` (bool).
    Unknown keys are dropped. A known key of another shape drops the whole
    row (a row the previous daemon left on the mount) — or, with `partial`
    (a row this daemon is writing), only that value."""
    if not isinstance(raw, dict):
        return None
    shapes = (
        ("id", _RESET_ID_RE), ("at", _AT_RE), ("previousSessionId", _SESSION_ID_RE),
        ("sessionId", _SESSION_ID_RE), ("reason", _REASON_RE), ("requestId", _REQUEST_ID_RE),
    )
    row: dict = {}
    for key, shape in shapes:
        value = raw.get(key)
        if value is None:
            continue
        if isinstance(value, str) and shape.fullmatch(value):
            row[key] = value
        elif not partial:
            return None
    if raw.get("via") not in _VIAS or raw.get("outcome") not in _RESET_OUTCOMES \
            or "id" not in row:
        return None
    row["via"], row["outcome"] = raw["via"], raw["outcome"]
    kept = raw.get("kept")
    if isinstance(kept, bool):
        row["kept"] = kept
    elif kept is not None and not partial:
        return None
    return row


def _current_entry(job: dict) -> dict:
    """The mirror's `current` for a claimed job: `{kind, turn, text,
    truncated, startedAt, origin}`. `text` is the whole prompt, or None with
    `truncated: true` when it is longer than RETRY_TEXT_MAX_CHARS. Same
    protection class as the held texts in `queue`. `origin` decides at the
    next start whether the card may offer the text again."""
    kind = job.get("kind")
    text = str(job.get("text") or "") if kind == "prompt" else ""
    whole = len(text) <= RETRY_TEXT_MAX_CHARS
    return {
        "kind": kind,
        "turn": job.get("turn"),
        "text": text if whole else None,
        "truncated": not whole,
        "startedAt": _now_iso(),
        "origin": job.get("origin"),
        **({"requestId": job["requestId"]} if job.get("requestId") else {}),
        **({"messageId": job["messageId"]} if job.get("messageId") else {}),
    }


def _read_lines_from(path: Path, start: int,
                     limit: Optional[int] = _OMP_TURN_READ_BYTES) -> Optional[list[str]]:
    """The lines of `path` from byte `start` on (at most the last `limit`
    bytes, None = all of them, without a cut first line), or None when the file
    is unreadable, no regular file, or shorter than `start` (rewritten: its
    end no longer marks this turn). Never blocks (`open_regular`)."""
    fh = acp_chat_events.open_regular(path)
    if fh is None:
        return None
    try:
        with fh:
            raw = fh.buffer
            size = os.fstat(raw.fileno()).st_size
            if size < start:
                return None
            begin = start if limit is None else max(start, size - limit)
            raw.seek(begin)
            data = raw.read(size - begin)
    except (OSError, ValueError):
        return None
    lines = data.decode("utf-8", errors="replace").split("\n")
    return lines[1:] if begin > start else lines


def _last_message_id(path: Path) -> Optional[str]:
    """The id of the last whole message in omp's own file."""
    for limit in (_OMP_TURN_READ_BYTES, None):
        for line in reversed(_read_lines_from(path, 0, limit) or []):
            entry = _json_object(line) if '"message"' in line else None
            if entry and entry.get("type") == "message" and isinstance(entry.get("id"), str):
                return entry["id"]
    return None


def _has_message(path: Path, entry_id: str) -> Optional[bool]:
    """Does omp's file name this id? None when it cannot be read."""
    lines = _read_lines_from(path, 0, None)
    if lines is None:
        return None
    return any(entry_id in line and (_json_object(line) or {}).get("id") == entry_id for line in lines)


def _json_object(line: str) -> Optional[dict]:
    try:
        said = json.loads(line)
    except ValueError:
        return None
    return said if isinstance(said, dict) else None


def _format_counts(counts: Mapping[str, int]) -> str:
    """`{"tool_call": 33, ...}` -> `"tool_call=33, ..."`, sorted by kind."""
    return ", ".join(f"{kind}={count}" for kind, count in sorted(counts.items()))


def _read_json_object(path: Path) -> dict:
    """A JSON object from `path`, `{}` when the file is missing, unreadable,
    no regular file or holds anything else. Never blocks: the pointer and
    the state mirror sit in the sessions folder, the agent's own mount,
    where a FIFO in their place would otherwise stall the chat's start
    (`open_regular`)."""
    return _read_json_stamped(path)[0]


def _read_json_stamped(path: Path) -> tuple[dict, int]:
    """`_read_json_object` plus the file's mtime in ns (0 when unread),
    taken from the same open file."""
    fh = acp_chat_events.open_regular(path)
    if fh is None:
        return {}, 0
    try:
        with fh:
            stamp = os.fstat(fh.fileno()).st_mtime_ns
            data = json.load(fh)
    except (OSError, ValueError):
        return {}, 0
    return (data, stamp) if isinstance(data, dict) else ({}, 0)


def _named_session(path: Path) -> tuple[Optional[tuple[str, str]], int]:
    """`(sessionId, transcript)` a pointer or state mirror names — None
    unless both are non-empty strings — and the file's mtime in ns."""
    data, stamp = _read_json_stamped(path)
    sid, transcript = data.get("sessionId"), data.get("transcript")
    if isinstance(sid, str) and sid and isinstance(transcript, str) and transcript:
        return (sid, transcript), stamp
    return None, stamp


def _find_transcript(stored: str) -> Optional[Path]:
    """The stored transcript, followed to `.mc/` (`sink_migration.remap`),
    or None when it is in neither place — or the file system refuses the
    path (too long, a folder the daemon may not enter): a missing
    transcript then, never a crash at boot."""
    try:
        transcript = sink_migration.remap(stored)
        return transcript if transcript.exists() else None
    except (OSError, ValueError) as exc:
        logger.warning("stored transcript unusable (%s): %.200s", type(exc).__name__, stored)
        return None


def missing_model(error: str) -> Optional[str]:
    """omp's "Could not restore model X" in a load failure: the selector X
    (`""` when the sentence names none), None for any other failure."""
    match = _MODEL_MISSING_RE.search(error or "")
    if match is None:
        return None
    return match.group("model").rstrip(".:")


def _model_missing_text(selector: str) -> str:
    """The card sentence for `model_missing`, naming the model when known."""
    name = acp_model.display_name(selector)
    model = f"the model {name}" if name else "a model"
    return (f"The last conversation ran on {model}, which is not set up for "
            "this agent right now — a new conversation started. The old one "
            "is kept.")


def _turn_end_reason(stop_reason: str) -> str:
    """The transcript's `stopReason` for a turn the daemon has finished.

    The worker goes idle after every turn, so every turn ends in the file
    too: ACP `end_turn` is omp's `stop`, `cancelled` (Stop, or a child that
    answered on its way out after SIGTERM) is omp's `aborted`, anything
    else is `error`. The backend reads it to leave the working state."""
    if stop_reason == "end_turn":
        return "stop"
    if stop_reason == "cancelled":
        return "aborted"
    return "error"


def _classify_turn(stop_reason: str, final_text: str, error_text: str,
                   verdict: Optional["model_errors.ChatTurnVerdict"] = None) -> tuple[
        Optional[str], str]:
    """Turn outcome -> (chat_error code, detail). `None` = nothing to report.

    `cancelled` is deliberately NOT an error: the operator pressed Stop —
    and neither is a turn omp's own line calls aborted. The model not
    answering (`verdict`, S1-R6) comes first: before `provider_error`,
    `rpc_error` and `empty_turn`.
    """
    if verdict is not None and verdict.kind == MODEL_UNREACHABLE:
        return MODEL_UNREACHABLE, verdict.detail
    if verdict is not None and verdict.kind == model_errors.PROVIDER_ERROR:
        return model_errors.PROVIDER_ERROR, verdict.detail
    if verdict is not None and verdict.kind == model_errors.ABORTED:
        return None, ""
    if error_text:
        code = "provider_error" if _PROVIDER_ERROR_RE.search(error_text) else "rpc_error"
        return code, model_errors.for_people(error_text) or code
    if stop_reason == "cancelled":
        return None, ""
    if stop_reason == "error":
        code = "provider_error" if _PROVIDER_ERROR_RE.search(final_text) else "rpc_error"
        return code, final_text[:1000] or "stopReason=error"
    if not final_text.strip():
        # A turn that produced nothing is a failure the operator must see —
        # a silent empty bubble reads as "the agent ignored me".
        if _PROVIDER_ERROR_RE.search(final_text):
            return "provider_error", final_text[:1000]
        return "empty_turn", f"stopReason={stop_reason!r}, no agent text"
    return None, ""


# ---------------------------------------------------------------------------
# P3: question cards (form elicitation)
# ---------------------------------------------------------------------------

#: The three answers omp understands (ACP `CreateElicitationResponse`).
ELICITATION_ACTIONS = ("accept", "decline", "cancel")
_MAX_MESSAGE_CHARS = 4000
_MAX_PROPERTIES = 24
_MAX_CHOICES = 50
_MAX_LABEL_CHARS = 500
_MAX_ANSWER_CHARS = 20_000
_PROPERTY_TYPES = ("string", "boolean", "number", "integer", "array")


def _label(value: Any) -> Optional[str]:
    return value.strip()[:_MAX_LABEL_CHARS] if isinstance(value, str) and value.strip() else None


def _choices(raw: Any) -> list[dict]:
    """`oneOf`/`anyOf` entries -> [{const, title, description?}] (strings only)."""
    out: list[dict] = []
    for entry in raw if isinstance(raw, list) else []:
        if not isinstance(entry, dict) or not isinstance(entry.get("const"), str):
            continue
        clean = {"const": entry["const"][:_MAX_LABEL_CHARS],
                 "title": _label(entry.get("title")) or entry["const"][:_MAX_LABEL_CHARS]}
        if _label(entry.get("description")):
            clean["description"] = _label(entry.get("description"))
        out.append(clean)
        if len(out) >= _MAX_CHOICES:
            break
    return out


def clean_schema(raw: Any) -> Optional[dict]:
    """omp's `requestedSchema` -> the fail-closed subset the card renders, or
    None when nothing usable is left. Only the fields omp 18.10.1 actually
    sends survive (type, title, description, enum, oneOf, default, items);
    anything else stays out of the transcript."""
    if not isinstance(raw, dict) or not isinstance(raw.get("properties"), dict):
        return None
    properties: dict[str, dict] = {}
    for key, prop in raw["properties"].items():
        if not isinstance(key, str) or not isinstance(prop, dict):
            continue
        ptype = prop.get("type")
        if ptype not in _PROPERTY_TYPES:
            continue
        clean: dict[str, Any] = {"type": ptype}
        for field in ("title", "description"):
            if _label(prop.get(field)):
                clean[field] = _label(prop.get(field))
        if isinstance(prop.get("enum"), list):
            clean["enum"] = [v[:_MAX_LABEL_CHARS] for v in prop["enum"]
                             if isinstance(v, str)][:_MAX_CHOICES]
        if prop.get("oneOf") is not None:
            clean["oneOf"] = _choices(prop.get("oneOf"))
        if isinstance(prop.get("default"), (str, bool)):
            clean["default"] = prop["default"]
        if ptype == "array":
            items = prop.get("items") if isinstance(prop.get("items"), dict) else {}
            offered = items.get("anyOf") if items.get("anyOf") is not None else items.get("oneOf")
            if offered is None and isinstance(items.get("enum"), list):
                offered = [{"const": v} for v in items["enum"]]
            clean["items"] = {"anyOf": _choices(offered)} if offered is not None else {}
        properties[key[:64]] = clean
        if len(properties) >= _MAX_PROPERTIES:
            break
    if not properties:
        return None
    schema: dict[str, Any] = {"type": "object", "properties": properties}
    required = [r for r in raw.get("required") or [] if isinstance(r, str) and r in properties]
    if required:
        schema["required"] = required
    return schema


def is_plan_approval(message: str, schema: dict, can_be: Callable[[str], Optional[bool]] = lambda _message: False) -> bool:
    """omp asks whether a plan may be carried out. The agent's own questions
    have fields of their own, and are none, whatever they say. ``can_be``: is
    there a plan now that a question in other words can be about?"""
    return not acp_journal_mapper._is_ask_form(schema or {}) and acp_chat_events.asks_for_a_plan(message, schema, can_be)


def _allowed_values(prop: dict) -> Optional[set]:
    """What is offered; both lists together where there are both. A list with
    nothing in it offers nothing. None: there is no list, any text is one."""
    lists = [set(prop["enum"])] if "enum" in prop else []
    if "oneOf" in prop:
        lists.append({c["const"] for c in prop["oneOf"]})
    return set.intersection(*lists) if lists else None


def validate_content(schema: dict, content: Any) -> Optional[str]:
    """None when ``content`` is a valid answer to ``schema``, else why not.
    The daemon checks before it replies — a malformed answer must stay a
    refusal on OUR side, not a confused agent."""
    if not isinstance(content, dict):
        return "content must be an object"
    properties = schema.get("properties") or {}
    for key, value in content.items():
        prop = properties.get(key)
        if prop is None:
            return f"unknown field {key!r}"
        ptype = prop["type"]
        if ptype == "string":
            if not isinstance(value, str) or len(value) > _MAX_ANSWER_CHARS:
                return f"{key!r} must be a string"
            allowed = _allowed_values(prop)
            if allowed is not None and value not in allowed:
                return f"{key!r} is not one of the offered choices"
        elif ptype == "boolean":
            if not isinstance(value, bool):
                return f"{key!r} must be true or false"
        elif ptype in ("number", "integer"):
            if isinstance(value, bool) or not isinstance(value, (int, float)):
                return f"{key!r} must be a number"
        elif ptype == "array":
            items = prop.get("items") or {}
            # Several of a list: without one there is nothing to choose, and no
            # view has a place to write a list of words into.
            choices = {c["const"] for c in items.get("anyOf") or []}
            if not isinstance(value, list) or not all(isinstance(v, str) and v in choices for v in value):
                return f"{key!r} must be a list of the offered choices"
    for key in schema.get("required") or []:
        if key not in content:
            return f"{key!r} is required"
    return None


# ---------------------------------------------------------------------------
# control protocol
# ---------------------------------------------------------------------------


#: Ops about one message, named by its id.
MESSAGE_OPS = ("withdraw", "delivery")
#: The answer of `open` when no next try is waited for.
NOTHING_TO_OPEN = {"ok": False, "error": "nothing_to_open"}


def _early_delivery(kept: dict) -> dict:
    if kept.get("withdrawn"):
        return {"state": acp_chat_delivery.ENDED, "attempt": kept["attempt"],
                "reason": acp_chat_delivery.WITHDRAWN}
    if kept.get("stopped"):
        return {"state": acp_chat_delivery.LOST, "attempt": kept["attempt"],
                "reason": acp_chat_delivery.CANCELLED}
    return {"state": acp_chat_delivery.QUEUED, "attempt": kept["attempt"]}


def _delivery_answer(message_id: str, delivery: dict, **more: Any) -> dict:
    return {"ok": True, "messageId": message_id, **more, "delivery": delivery}


def _not_waiting(message_id: str, delivery: dict) -> dict:
    """Too late to take it back: its turn runs (or begins), or is over."""
    return {"ok": False, "messageId": message_id, "delivery": delivery,
            "error": "not_waiting" if delivery["state"] == acp_chat_delivery.ENDED else "already_running"}


def _withdrawn(message_id: str, delivery: dict) -> dict:
    """Sent again after it was taken back, or for the first time after that."""
    return {"ok": False, "error": "message_withdrawn", "messageId": message_id, "delivery": delivery}


#: So long a message can be on its way here when a Stop has ended it.
ON_ITS_WAY_S = 60.0


def _fate(message_id: Optional[str], mine: Optional[Collection[str]], others: Optional[Collection[str]]) -> str:
    """What a Stop does with a message that waits: ``back`` · ``lost`` ·
    ``stays`` (`ChatSession.cancel`)."""
    if mine is None or message_id is None or message_id in mine:
        return "back"
    return "lost" if others is None or message_id in others else "stays"


def others_of(request: dict) -> Optional[frozenset[str]]:
    """`others` of a `cancel`; it counts only beside a list in `takeBack`."""
    said = request.get("others")
    return frozenset(str(i) for i in said) if isinstance(said, list) and isinstance(request.get("takeBack"), list) else None


def take_back_of(request: dict) -> Union[bool, list[str]]:
    """`takeBack` of a `cancel`: everything (True), the messages with these
    ids, or, for anything else, nothing."""
    said = request.get("takeBack")
    return [str(i) for i in said] if isinstance(said, list) else said is True


def taken_back(taken: list[dict], kept: list[dict], lost: Collection[str] = ()) -> dict:
    """What `cancel` with `takeBack` answers beside `ok`. MC's own words are
    taken back too, and not named: they go into nobody's field."""
    for job in taken:
        if job.get("origin") in _MC_ORIGINS:
            logger.info("a word of MC's own that waited is dropped by a Stop (%s, %d characters)", job["origin"], len(job["text"]))
    return {"withdrawn": [{"messageId": j.get("messageId"),
                           "text": "/new" if j.get("kind") == "new_session" else j["text"]} for j in taken if j.get("origin") not in _MC_ORIGINS],
            **({"kept": [j["messageId"] for j in kept]} if kept else {}), **({"lost": list(lost)} if lost else {})}


#: Every op of `dispatch`. The other lists (`acp_chat_ctl.OPS`, the host
#: bridge's) are held against it in the tests.
OPS = ("prompt", "new_session", "queue_clear", *MESSAGE_OPS, "cancel", "cancel_turn", "config", "answer", "state",
       "switch", "stop_for_switch", "open")


def dispatch(session: ChatSession, request: dict) -> dict:
    """One control request -> one response (spec's op table)."""
    op = request.get("op")
    if op == "prompt":
        # `origin` (optional): who wrote the text — see ORIGIN_OPERATOR.
        # `context` (optional): MC's run-context block — model only. Passed
        # only when sent, so the call stays as before without it.
        # `messageId` (optional): the sender's id of the message.
        extra = {"context": request["context"]} if request.get("context") is not None else {}
        if request.get("messageId") is not None:
            extra["message_id"] = request["messageId"]
        # `again` (optional): a new attempt of a message that was lost.
        if request.get("again") is True:
            session.sent_again(request.get("messageId"))
        return session.prompt(request.get("text") or "", request.get("mode") or MODE_NOW,
                              origin=request.get("origin"), **extra)
    if op == "new_session":
        # `requestId` (optional): which request of MC's backend asked.
        return session.new_session(request.get("mode") or MODE_NOW,
                                   request_id=request.get("requestId"))
    if op == "queue_clear":
        return session.queue_clear()
    if op == "open":
        return session.open_now()
    if op in MESSAGE_OPS:
        return session.message_op(op, request.get("messageId"))
    if op == "cancel":
        return session.cancel(take_back=take_back_of(request), others=others_of(request))
    if op == "cancel_turn":
        # An op of its own: an image that does not know it must not stop
        # whatever runs.
        return session.cancel(take_back=take_back_of(request), turn=str(request.get("turn") or ""), others=others_of(request))
    if op == "config":
        if request.get("id") == "model":
            return session.pick_model(request.get("value"))
        return session.config(request.get("id"), request.get("value"))
    if op == "answer":
        return session.answer(request.get("id"), request.get("action"),
                              request.get("content"))
    if op == "state":
        return {"ok": True, **session.state()}
    if op == "switch":
        # S3 item C (ADR-105): a further chat moves to another pair.
        return session.switch(request)
    if op == "stop_for_switch":
        return session.stop_for_switch()
    return {"ok": False, "error": "unknown_op", "detail": str(op)}


class _Handler(socketserver.StreamRequestHandler):
    """One connection = one request line = one response line."""

    def handle(self) -> None:
        raw = self.rfile.readline()
        if not raw:
            return
        try:
            request = json.loads(raw.decode("utf-8"))
            if not isinstance(request, dict):
                raise ValueError("request must be a JSON object")
        except (ValueError, UnicodeDecodeError) as exc:
            response = {"ok": False, "error": "bad_request", "detail": str(exc)}
        else:
            try:
                # `chatId` routes to a further chat of the agent (S2); without
                # it the op table above, exactly as before.
                import acp_chat_pool  # noqa: PLC0415 — it imports this module

                response = acp_chat_pool.dispatch(
                    getattr(self.server, "chat_pool", None), self.server.chat_session, request)
            except Exception as exc:  # noqa: BLE001 — never drop a connection
                logger.exception("dispatch failed")
                response = {"ok": False, "error": "internal",
                            "detail": f"{type(exc).__name__}: {exc}"}
        try:
            self.wfile.write((json.dumps(response, ensure_ascii=False) + "\n").encode())
            self.wfile.flush()
        except OSError:
            pass


class _UnixServer(socketserver.ThreadingUnixStreamServer):
    daemon_threads = True
    allow_reuse_address = True


class ChatSocketServer:
    """Newline-delimited JSON over a Unix socket in front of a ChatSession."""

    def __init__(self, session: ChatSession, socket_path: str, pool: Any = None):
        """`pool`: the further chats of the agent (`acp_chat_pool.ChatPool`);
        None = a request with `chatId` is refused (`chats_unsupported`)."""
        self._path = str(socket_path)
        Path(self._path).parent.mkdir(parents=True, exist_ok=True)
        # Made under a name of its own and then put in its place: whoever sees
        # the file is heard, and only its owner can open it. `bind` alone
        # already makes the file, and until `listen` a connection is refused.
        # That also takes the place of the file a killed daemon left.
        making = f"{self._path}.{os.getpid()}"
        with contextlib.suppress(FileNotFoundError):
            os.unlink(making)
        self._server = _UnixServer(making, _Handler)
        try:
            self._server.chat_session = session
            self._server.chat_pool = pool
            with contextlib.suppress(OSError):  # a mount that has no rights
                os.chmod(making, 0o600)
            self._file = self._which(making)
            os.replace(making, self._path)
        except BaseException:
            self._server.server_close()
            with contextlib.suppress(OSError):
                os.unlink(making)
            raise

    @staticmethod
    def _which(path: str) -> tuple[int, int]:
        found = os.lstat(path)
        return found.st_dev, found.st_ino

    @property
    def path(self) -> str:
        return self._path

    def serve_forever(self) -> None:
        self._server.serve_forever(poll_interval=0.1)

    def stop(self) -> None:
        """End `serve_forever`, from another thread."""
        self._server.shutdown()

    def shutdown(self) -> None:
        try:
            self._server.shutdown()
        finally:
            self._server.server_close()
            with contextlib.suppress(OSError):
                if self._which(self._path) == self._file:  # else it is the next daemon's
                    os.unlink(self._path)


def request(socket_path: str, payload: dict, timeout: float = 30.0) -> dict:
    """Client side of the protocol — used by acp_chat_ctl.py and Hermes."""
    sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    sock.settimeout(timeout)
    try:
        sock.connect(socket_path)
        sock.sendall((json.dumps(payload, ensure_ascii=False) + "\n").encode("utf-8"))
        chunks: list[bytes] = []
        while b"\n" not in b"".join(chunks):
            data = sock.recv(65536)
            if not data:
                break
            chunks.append(data)
    finally:
        sock.close()
    raw = b"".join(chunks).split(b"\n", 1)[0]
    if not raw:
        raise ConnectionError("daemon closed the connection without a response")
    return json.loads(raw.decode("utf-8"))


# ---------------------------------------------------------------------------
# entrypoint (tmux window 3)
# ---------------------------------------------------------------------------


def model_selector(env: "Mapping[str, str]") -> Optional[str]:
    """Alias of :func:`acp_model.selector_from` — the ONE selector rule the
    task bridge and launch-omp.sh follow too, so chat and task sessions of
    one agent can never drift onto different models. None when nothing is
    set (the caller decides whether that is a boot error)."""
    return acp_model.selector_from(env)


def build_session() -> ChatSession:
    """The production wiring: an `omp acp` child on the pinned ACP cwd, with
    the transcript written where the backend's chat reader tails it."""
    cwd = default_cwd()
    # The CURRENT omp.env, not only the boot env (acp_model docstring).
    model = acp_model.current_selector(os.environ)
    if model is None:
        # No baked-in default: a missing model is a boot error, not a silent
        # fallback to omp's built-in provider catalog (ADR-054, same rule as
        # acp_model.current_selector(required=True) on the task path).
        raise RuntimeError(
            "OMP_MODEL_SELECTOR / OPENAI_MODEL not set — entrypoint must "
            "render models.yml first; refusing to open a chat session on "
            "omp's built-in default model"
        )
    sessions_dir = acp_chat_events.session_dir(cwd=cwd)
    if sessions_dir is None:
        raise RuntimeError(
            "no sessions directory for the chat transcript — neither "
            "OMP_HOME+OMP_PROFILE nor PI_CODING_AGENT_DIR is set (the "
            "entrypoint exports them)"
        )
    # The pointer (acp-chat.json) sits next to the state mirror in the
    # sessions folder — on the mount, so it survives a recreate. $OMP_HOME
    # is not mounted: every new image used to start the chat over (S1-R4).
    state_dir = sessions_dir
    journal = chat_journal.enabled()
    return ChatSession(
        # Marked as the chat, with its own task-context file (t1 MUST-1).
        client_factory=lambda: acp_client.ACPClient(
            cwd=cwd, env=chat_child_env(os.environ),
            **({"report_hook": acp_client.chat_report_hook()} if journal else {})),
        cwd=cwd,
        state_dir=state_dir,
        sessions_dir=sessions_dir,
        driver="omp",
        model=model,
        model_resolver=acp_model.current_selector,
        elicitation=True,
        # omp's profile folder: sessions_dir is <agent dir>/sessions/<cwd>.
        models_dir=sessions_dir.parent.parent,
        jobs_command="jobs",
        journal=journal,
        # A short title, asked of omp once in a process of its own (omp gives
        # none over ACP): the chat's environment and the model it runs on.
        title_omp=acp_chat_title.OmpTitle(
            env=lambda: chat_child_env(os.environ), cwd=cwd, model=lambda: acp_model.current_selector(os.environ)),
    )


def main(argv: Optional[list[str]] = None) -> int:
    parser = argparse.ArgumentParser(description="ACP chat daemon")
    parser.add_argument("--serve", action="store_true",
                        help="run the socket server (the only mode)")
    parser.add_argument("--socket", default=None,
                        help=f"socket path (default: $OMP_HOME/{_DEFAULT_SOCKET_NAME})")
    args = parser.parse_args(argv)
    logging.basicConfig(
        level=os.environ.get("OMP_ACP_CHAT_LOGLEVEL", "INFO"),
        format="[acp-chat] %(levelname)s %(message)s",
        stream=sys.stderr,
    )
    if not args.serve:
        parser.error("--serve is required")

    session = build_session()
    if threading.current_thread() is threading.main_thread() and signal.getsignal(signal.SIGTERM) == signal.SIG_DFL:
        def _term(signum: int, _frame: Any) -> None:
            # `docker stop`: a title process has a group of its own and would outlive the daemon.
            acp_chat_title.MAKER.cancel()
            signal.signal(signum, signal.SIG_DFL)
            os.kill(os.getpid(), signum)

        signal.signal(signal.SIGTERM, _term)
    waiting = session._journal is not None
    if waiting:
        session.open_later()
    else:
        session.start()
    import acp_chat_pool  # noqa: PLC0415 — it imports this module

    # Further chats of this agent (S2): opened on their first message, each
    # with its own omp child and native session.
    pool = acp_chat_pool.build_pool(session)
    server = ChatSocketServer(session, args.socket or default_socket_path(), pool=pool)
    stop = threading.Event()
    failed: list[BaseException] = []

    def ready() -> None:
        sys.stderr.write(
            f"[acp-chat] ready: session={session.state()['sessionId']} "
            f"model={session._model} socket={server.path} "
            f"transcript={session.transcript_path}\n"
        )

    def open_session() -> None:
        try:
            if session.open_until_done(stop):
                ready()
        except BaseException as exc:  # noqa: BLE001 — ends the daemon, as a failed start does
            failed.append(exc)
            server.stop()

    if waiting:
        # The socket is there first: the last process may take a while to go.
        threading.Thread(target=open_session, name="acp-chat-start", daemon=True).start()
    else:
        ready()
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        stop.set()
        acp_chat_title.MAKER.cancel()
        server.shutdown()
        pool.close()
        session.close()
    if failed:
        raise failed[0]
    return 0


if __name__ == "__main__":
    sys.exit(main())
