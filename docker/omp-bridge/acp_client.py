#!/usr/bin/env python3
"""
acp_client.py — thin synchronous client library for `omp acp` (Agent Client
Protocol over stdio, line-delimited JSON-RPC).

Spawns `omp acp` as a child process and speaks JSON-RPC 2.0 over stdin/stdout
(one JSON object per line). A dedicated reader thread dispatches responses,
server->client requests (`session/request_permission`, `fs/*`, and — only
when a handler is registered — `elicitation/create`) and notifications
(`session/update`, `elicitation/complete`).

Wire contract (verified against omp 18.1.10, 2026-09-08, golden fixtures in
`rpc/acp-*.ndjson`):

    initialize -> session/new -> session/set_config_option -> session/prompt
    session/cancel is a NOTIFICATION (no id) and is safe mid-turn: the pending
    prompt resolves with stopReason="cancelled" and the process/session live on.

    prompt params: {"sessionId", "prompt": [content blocks]} — NOT "content".
    set_config_option params: {"sessionId", "configId", "value"} — NOT "key".
    request_permission reply: {"outcome": {"outcome": "selected", "optionId":
    "allow_once"|"allow_always"|...}} — the client-facing shortcut verbs
    (allow_once etc.) are mapped to the optionId omp echoes back in
    `params.options`.

stderr is logged separately, never parsed.
"""
from __future__ import annotations

import atexit
import errno
import json
import logging
import os
import select
import signal
import stat
import subprocess
import threading
import time
import uuid
from dataclasses import dataclass, field
from typing import Any, Callable, Iterable, Mapping, Optional

logger = logging.getLogger("acp_client")

#: Where MC tells a container agent to put its results: the ADR-022 mount
#: (``~/.mc/deliverables/<slug>:/deliverables``, compose_renderer) and the
#: first path the backend accepts for a deliverable
#: (``/deliverables/<task_id>/``, deliverable_paths.accepted_path_prefixes).
#: The fs jail serves it next to the session cwd, so omp's write tool can put
#: a result where the dispatch prompt asks for it. Only used when the folder
#: exists — the host (Hermes) has no such mount and stays at the cwd.
DEFAULT_DELIVERABLES_DIR = "/deliverables"

#: Override for the deliverables root: one or more absolute folders,
#: separated by ``os.pathsep``. Set but empty = no extra root (cwd only).
DELIVERABLES_DIR_ENV = "MC_DELIVERABLES_DIR"

#: The container's own scratch folder, served next to the session cwd and
#: the deliverables root: its /tmp. omp's bash writes there anyway — the
#: jail only kept its read/write tools out (a task in a worktree cwd, or a
#: chat turn, writing a scratch file to /tmp). Same realpath check as every
#: root: a link out of /tmp (to /etc, to ~/.omp, to the mounts /workspace,
#: /workspace-ref or /vault) resolves outside and stays refused. /tmp lies
#: on the container's own filesystem next to ~/.omp, so a file served only
#: through a scratch root must also be a regular file with one link
#: (:func:`_open_served`) — a hard link passes realpath.
#:
#: /workspace (``~/.mc/workspaces/<slug>:/workspace``, compose_renderer) is
#: NOT a scratch root: a task's cwd is its own worktree there, and the jail
#: is what keeps the file tools out of the main clone and the other tasks'
#: worktrees next to it (wrong-checkout edits were refused 2026-09-14..18).
#: A chat session already has /workspace itself as its cwd (acp_chat).
#:
#: Only served inside a container (:data:`CONTAINER_MARKER`): the host's
#: /tmp is the whole machine's, so the host keeps cwd + deliverables.
DEFAULT_SCRATCH_DIRS = ("/tmp",)

#: Override for the scratch roots: one or more absolute folders, separated
#: by ``os.pathsep`` — used as given, in a container or not. Set but empty
#: = no scratch root.
SCRATCH_DIRS_ENV = "MC_FS_SCRATCH_DIRS"

#: The file Docker puts into every container (backend nodes.py uses the
#: same test). Without it :data:`DEFAULT_SCRATCH_DIRS` is not served.
CONTAINER_MARKER = "/.dockerenv"


def _usable_roots(candidates: Iterable[str], kind: str = "deliverables") -> tuple[str, ...]:
    """realpath of every candidate that is an absolute, existing folder.

    Stored resolved, so the jail compares final paths with final paths. The
    filesystem root is refused: it would open every path on the box.
    """
    roots: list[str] = []
    for raw in candidates:
        cand = raw.strip()
        if not cand:
            continue
        if not os.path.isabs(cand):
            logger.warning("fs jail: ignoring relative %s root %r", kind, cand)
            continue
        real = os.path.realpath(cand)
        if real == os.path.realpath(os.sep):
            logger.warning("fs jail: refusing %r as a %s root", cand, kind)
            continue
        if os.path.isdir(real) and real not in roots:
            roots.append(real)
    return tuple(roots)


def deliverables_roots(environ: Optional[Mapping[str, str]] = None) -> tuple[str, ...]:
    """The deliverables folder(s) the fs jail serves besides the session cwd.

    ``MC_DELIVERABLES_DIR`` when set, else :data:`DEFAULT_DELIVERABLES_DIR`.
    """
    env = os.environ if environ is None else environ
    raw = env.get(DELIVERABLES_DIR_ENV)
    if raw is None:
        return _usable_roots([DEFAULT_DELIVERABLES_DIR])
    return _usable_roots(raw.split(os.pathsep))


def scratch_roots(environ: Optional[Mapping[str, str]] = None) -> tuple[str, ...]:
    """The scratch folders the fs jail serves besides the session cwd.

    ``MC_FS_SCRATCH_DIRS`` when set, else :data:`DEFAULT_SCRATCH_DIRS` —
    those only inside a container, and only the ones that exist.
    """
    env = os.environ if environ is None else environ
    raw = env.get(SCRATCH_DIRS_ENV)
    if raw is not None:
        return _usable_roots(raw.split(os.pathsep), "scratch")
    if not os.path.exists(CONTAINER_MARKER):
        return ()
    return _usable_roots(DEFAULT_SCRATCH_DIRS, "scratch")


class _FsRefused(Exception):
    """A path the jail lets through, but whose file it will not serve."""


def _open_served(path: str, real: str, flags: int, single_link: bool) -> int:
    """Open ``real`` (already checked against the roots) for one fs request.

    Opened without waiting (``O_NONBLOCK``) and kept only when it is a
    regular file: the request is answered on the ACP reader thread, and a
    FIFO would block it with no reply. ``single_link`` (a file served only
    through a scratch root): a file with more than one link is refused —
    /tmp shares the container's filesystem with ~/.omp, and a hard link
    into /tmp passes the realpath check. Nothing is truncated here, so a
    refused write leaves the file as it was.
    """
    try:
        fd = os.open(real, flags | os.O_NONBLOCK | getattr(os, "O_CLOEXEC", 0), 0o666)
    except OSError as exc:
        if exc.errno == errno.ENXIO:  # a FIFO opened for writing, no reader
            raise _FsRefused(f"path {path!r} is not a regular file") from exc
        raise
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            raise _FsRefused(f"path {path!r} is not a regular file")
        if single_link and st.st_nlink > 1:
            raise _FsRefused(
                f"path {path!r} has {st.st_nlink} hard links; a file in a scratch "
                "folder is only served with one")
    except BaseException:
        os.close(fd)
        raise
    return fd


def _inside(real: str, root: str) -> bool:
    return real == root or real.startswith(root + os.sep)

# Permission shortcuts -> optionId omp understands ($ys map in omp's
# permission handler). Option ids come from the request's `options` list, so
# we resolve kind -> optionId per request instead of hardcoding.
ALLOW_ONCE = "allow_once"
ALLOW_ALWAYS = "allow_always"
REJECT_ONCE = "reject_once"
REJECT_ALWAYS = "reject_always"

_KIND_TO_OUTCOME = {
    "allow_once": ALLOW_ONCE,
    "allow_always": ALLOW_ALWAYS,
    "reject_once": REJECT_ONCE,
    "reject_always": REJECT_ALWAYS,
}


class ACPError(RuntimeError):
    """Server returned a JSON-RPC error, or the transport broke."""


class ACPTimeout(ACPError):
    """No reply within the deadline."""


@dataclass
class PromptResult:
    """Terminal result of one `session/prompt` turn."""
    stopReason: str
    usage: Optional[dict] = None


@dataclass
class _Pending:
    event: threading.Event = field(default_factory=threading.Event)
    response: Optional[dict] = None


def default_command() -> list[str]:
    """`omp acp`, plus the lesson guards (guard-hook.mjs) when the image ships them.

    The guards run tools/guards/bash-hook.sh before every bash call and
    post-push-hook.sh after a push — the same checks as the Claude Code hooks.
    Kill switch: OMP_GUARD_HOOK=0. A missing hook file means no guards (old image).
    A sealed place (MC_SEAL_PROFILE set) runs the tool gate instead and fails
    closed: no switch, and a missing gate raises. It is also offered no
    built-in tool and runs its own system prompt (sealed_prompt_args).
    A fleet agent with its Operating Card switched on gets the card appended
    to omp's system prompt (card_prompt_args) — the sealed place never does.
    """
    cmd = ["omp", "acp"]
    if os.environ.get("MC_SEAL_PROFILE"):
        # A sealed place (ADR-110 §1): the tool gate is the ONLY hook, it
        # must exist, and nothing turns it off — no OMP_GUARD_HOOK switch,
        # no "missing file = no hook". Without the gate omp is not started.
        gate = os.environ.get("OMP_SEAL_GATE_HOOK", "/opt/mc-seal/omp/seal-gate.mjs")
        if not os.path.isfile(gate):
            raise RuntimeError("sealed place without its tool gate — omp is not started")
        return cmd + ["--hook", gate, *sealed_prompt_args()]
    hook = os.environ.get("OMP_GUARD_HOOK_FILE", "/opt/omp-bridge/guard-hook.mjs")
    if os.environ.get("OMP_GUARD_HOOK", "1") != "0" and os.path.isfile(hook):
        cmd += ["--hook", hook]
    return cmd + card_prompt_args()


def chat_report_hook() -> Optional[str]:
    """The chat extension of the image (mc-chat-ext.mjs), or None: an image
    without it, or a sealed place, whose tool gate is the only hook there is."""
    if os.environ.get("MC_SEAL_PROFILE"):
        return None
    hook = os.environ.get("OMP_CHAT_EXT_FILE", "/opt/omp-bridge/mc-chat-ext.mjs")
    return hook if os.path.isfile(hook) else None


def operating_card_path() -> str:
    """Where docker_agent_sync writes the agent's Operating Card:
    `$HOME/.claude/CARD.md` (the claude-config bind mount). The file exists
    only while `agent.use_operating_card` is on (ADR-084: an agent-side
    opt-in), so "file present" IS the opt-in."""
    home = os.environ.get("HOME") or os.path.expanduser("~")
    return os.path.join(home, ".claude", "CARD.md")


def card_prompt_args() -> list[str]:
    """The Operating Card as part of omp's system prompt, for every session
    this process opens — tasks, chats and wake-ups alike.

    ``--append-system-prompt=<file>`` keeps omp's own coder prompt and adds
    the card after it. omp reads a value without a newline as a file path
    (omp ``MB()``: ``Bun.file(path).text()``); a file it cannot read makes it
    use the PATH STRING as the appended text. So the flag is only passed when
    the card is readable and non-empty here — otherwise nothing is passed and
    omp starts exactly as before (no card = no change).

    Note: an explicit ``--append-system-prompt`` replaces omp's own
    ``APPEND_SYSTEM.md`` discovery; MC ships no such file for fleet agents.
    """
    path = operating_card_path()
    try:
        with open(path, encoding="utf-8") as fh:
            usable = bool(fh.read().strip())
    except (OSError, UnicodeDecodeError):
        usable = False
    return [f"--append-system-prompt={path}"] if usable else []


#: Where the sealed omp image ships the place's prompt (Dockerfile, 0444).
SEALED_SYSTEM_PROMPT = "/opt/mc-seal/omp/system-prompt.md"


def sealed_prompt_args() -> list[str]:
    """What a sealed place's model is offered and told (ADR-110 7a).

    - ``--no-tools``: none of omp's built-in tools (read, bash, glob, ...) is
      offered — only the session's MCP tools, i.e. the catalog's MC tools.
      Before 7a they were offered and only the gate blocked them: in trial
      S2r the model tried them in 9 of 20 probes, one wasted round each.
    - ``--no-context-files --no-skills --no-rules --append-system-prompt=``:
      nothing omp would discover on disk (AGENTS.md, skills, rules,
      APPEND_SYSTEM.md) is added to the prompt.
    - ``--system-prompt=<file>``: the place's own prompt (pinned by sha256 in
      pins.json, checked by the place check) instead of omp's coder prompt.
      omp reads the file; a missing file would make omp use the PATH as the
      prompt, so a missing or empty file starts no omp (fail closed).

    The place check's ACP probe proves the effect on the real omp: exactly the
    MC tools offered, the prompt in the system message.
    """
    prompt = os.environ.get("OMP_SEAL_SYSTEM_PROMPT") or SEALED_SYSTEM_PROMPT
    try:
        with open(prompt, encoding="utf-8") as fh:
            usable = bool(fh.read().strip())
    except (OSError, UnicodeDecodeError):
        usable = False
    if not usable:
        raise RuntimeError("sealed place without its system prompt — omp is not started")
    return ["--no-tools", "--no-context-files", "--no-skills", "--no-rules",
            "--append-system-prompt=", f"--system-prompt={prompt}"]


#: The one MCP server a sealed place has (ADR-110 §6): mc-mcp with the tool
#: catalog. Its name makes omp's tool names (`mcp__mc_tasks`, ...), the names
#: the tool gate allows.
SEALED_MCP_SERVER = "mc"


class SealedMcpConfigError(RuntimeError):
    """A sealed place's MCP config is missing or not exactly its one server:
    no session is opened (fail closed)."""


def sealed_mcp_config_path(environ: Optional[Mapping[str, str]] = None) -> str:
    """The profile's `mcp.json` the place check writes (place_check.py,
    `write_mcp_config`): `$OMP_HOME/profiles/$OMP_PROFILE/agent/mcp.json`."""
    env = os.environ if environ is None else environ
    home = env.get("OMP_HOME") or os.path.join(os.path.expanduser("~"), ".omp")
    profile = env.get("OMP_PROFILE") or "mc-agent"
    return os.path.join(home, "profiles", profile, "agent", "mcp.json")


def sealed_mcp_servers(environ: Optional[Mapping[str, str]] = None) -> list:
    """A sealed place's MCP servers in ACP form, read from the profile's
    `mcp.json` — the one source of truth, written by the place check.

    Why: omp 18.14.2 reads the profile's `mcp.json` in print mode (`omp -p`)
    but NOT in ACP mode — there a session gets exactly the servers the client
    names in `session/new` / `session/load` (an empty list disconnects them).
    Before this, the chat daemon sent `mcpServers: []` and the sealed chat had
    no MC tool at all (ADR-110 S2, 2026-12-15).

    Exactly one server, named `mc`, stdio, string args and env; anything else
    raises SealedMcpConfigError.
    """
    path = sealed_mcp_config_path(environ)
    try:
        with open(path, encoding="utf-8") as fh:
            doc = json.load(fh)
    except (OSError, ValueError):
        raise SealedMcpConfigError("sealed place without its MCP config — no session") from None
    servers = doc.get("mcpServers") if isinstance(doc, dict) else None
    if not isinstance(servers, dict) or set(servers) != {SEALED_MCP_SERVER}:
        raise SealedMcpConfigError("a sealed place has exactly one MCP server, 'mc'")
    server = servers[SEALED_MCP_SERVER]
    command = server.get("command") if isinstance(server, dict) else None
    args = server.get("args", []) if isinstance(server, dict) else None
    env = server.get("env", {}) if isinstance(server, dict) else None
    if (not isinstance(command, str) or not command
            or not isinstance(args, list) or not all(isinstance(a, str) for a in args)
            or not isinstance(env, dict)
            or not all(isinstance(k, str) and isinstance(v, str) for k, v in env.items())):
        raise SealedMcpConfigError("the sealed MCP server is not a stdio command")
    return [{
        "name": SEALED_MCP_SERVER,
        "command": command,
        "args": list(args),
        "env": [{"name": k, "value": env[k]} for k in sorted(env)],
    }]


#: In the environment of the child and of all it starts: whose they are.
CHILD_TAG = "MC_ACP_CHILD"


def _processes() -> dict[int, tuple[int, str]]:
    """Every process that is not over: pid -> (parent, when it began). A pid
    that is given out again began at another time."""
    found: dict[int, tuple[int, str]] = {}
    if os.path.isdir("/proc/self"):
        for name in os.listdir("/proc"):
            if name.isdigit():
                try:
                    with open(f"/proc/{name}/stat", encoding="utf-8", errors="replace") as fh:
                        said = fh.read().rpartition(")")[2].split()
                except OSError:
                    continue  # it ended meanwhile
                if said[0] not in "ZX":
                    found[int(name)] = (int(said[1]), said[19])
        return found
    listed = subprocess.run(["ps", "-axo", "pid=,ppid=,stat=,lstart="],
                            capture_output=True, text=True, timeout=5.0, check=True).stdout
    for line in listed.splitlines():
        pid, parent, stat, began = line.split(None, 3)
        if not stat.startswith("Z"):
            found[int(pid)] = (int(parent), began)
    return found


def _tagged(pid: int, tag: str) -> bool:
    """Also what left the family tree: its parent ended, it did not. Only
    where the system tells (Linux)."""
    try:
        with open(f"/proc/{pid}/environ", "rb") as fh:
            return f"{CHILD_TAG}={tag}".encode() in fh.read().split(b"\0")
    except OSError:
        return False


def _signal(pid: int, number: int) -> None:
    try:
        os.kill(pid, number)
    except OSError:
        pass  # gone, or not ours: whoever asks looks again


def _family(child: Optional[subprocess.Popen], tag: str) -> dict[int, str]:
    """``child`` and all it started, the ones it started through them too:
    pid -> when it began."""
    running = _processes()
    # Asked after the look: a child that is over gives its number back, and
    # then it is somebody else's.
    root = child.pid if child is not None and child.poll() is None else None
    mine = {pid for pid in running if pid == root or _tagged(pid, tag)} - {os.getpid()}
    while more := {pid for pid, (parent, _) in running.items() if parent in mine and pid not in mine}:
        mine |= more
    return {pid: running[pid][1] for pid in mine}


def end_all(family: Callable[[], dict[int, str]], known: Optional[dict[int, str]] = None,
            timeout: float = 3.0) -> Optional[str]:
    """End all of ``family`` (and ``known``, who belonged to it before) and
    see that they are gone. None = they are, else what is left."""
    end, found = time.monotonic() + timeout, dict(known or {})
    try:
        # Held first, so that nobody starts another one meanwhile.
        while new := {pid: began for pid, began in family().items() if found.get(pid) != began}:
            found.update(new)
            for pid in new:
                _signal(pid, signal.SIGSTOP)
        while True:
            running = _processes()
            found = {pid: began for pid, began in found.items() if running.get(pid, (0, ""))[1] == began}
            if not found:
                return None
            if time.monotonic() >= end:
                return f"{len(found)} process(es) of the agent could not be ended"
            for pid in found:
                _signal(pid, signal.SIGKILL)
            time.sleep(0.02)
    except (OSError, ValueError, subprocess.SubprocessError) as exc:
        return f"nobody can say what of the agent still runs: {type(exc).__name__}: {exc}"


class ACPClient:
    """Synchronous ACP client around one `omp acp` child process.

    Usage:
        c = ACPClient(cwd="/work")
        c.initialize()
        sid = c.new_session(cwd="/work")
        c.set_config_option(sid, "model", "mc-openai/GLM-5.3-Flash-EXL3")
        c.on_event(lambda ev: print(ev))
        c.on_permission(lambda req: "allow_once")
        res = c.prompt(sid, "hello")   # blocks until turn end
        c.close()
    """

    def __init__(
        self,
        command: Optional[list[str]] = None,
        cwd: Optional[str] = None,
        env: Optional[dict] = None,
        report_hook: Optional[str] = None,
    ):
        """``report_hook``: an extension file that reports every stored
        message on a pipe of its own (:meth:`on_report`)."""
        self._command = command or default_command()
        self._report_hook = report_hook
        self._report_cb: Optional[Callable[[dict], None]] = None
        # Sees every message in both directions (`acp_chat_journal.wire_tap`).
        self.tap: Optional[Callable[[str, Any], None]] = None
        # What `initialize` answered: who runs, and what it can do.
        self.agent_info: dict = {}
        self.can_resume = False
        self._cwd = cwd
        self._fs_jail: Optional[str] = None  # realpath(cwd) — fs/* restricted here (Review #464 Major)
        # Served too once a session exists: the deliverables root(s) and,
        # in a container, the scratch root /tmp — read here once (the
        # mounts are there from container start). Kept apart: a file served
        # only through a scratch root gets the one-link check.
        self._fs_deliverables_roots: tuple[str, ...] = deliverables_roots()
        self._fs_scratch_roots: tuple[str, ...] = tuple(
            root for root in scratch_roots() if root not in self._fs_deliverables_roots)
        self._env = env
        self._proc: Optional[subprocess.Popen] = None
        self._reader: Optional[threading.Thread] = None
        self._writer_lock = threading.Lock()
        self._next_id = 0
        self._id_lock = threading.Lock()

        self._pending: dict[Any, _Pending] = {}
        # server->client requests awaiting OUR reply (request_permission, fs/*)
        self._server_requests: dict[Any, _Pending] = {}

        self._event_cbs: list[Callable[[dict], None]] = []
        self._permission_cb: Optional[Callable[[dict], str]] = None
        self._permission_later: Optional[Callable[[Any, dict], Optional[str]]] = None
        # Form elicitation (`elicitation/create`, chat package P3). None =
        # the capability is NOT advertised and omp never asks: select/input
        # resolve undefined, confirm false, a plan proposal is auto-approved.
        # Only the chat daemon registers one — an unattended task run must
        # never block on a question nobody is there to answer.
        self._elicitation_cb: Optional[Callable[[Any, dict], None]] = None
        self._elicitation_complete_cb: Optional[Callable[[dict], None]] = None
        self._session_id: Optional[str] = None
        # Full result of the last session/new or session/load — carries
        # `configOptions` and `availableCommands`, which the chat daemon
        # mirrors into acp-chat-state.json. new_session() returns only the id.
        self.last_session_result: dict = {}
        self._closed = False
        self._start_error: Optional[BaseException] = None
        self._tag = uuid.uuid4().hex

    # ------------------------------------------------------------------
    # Transport
    # ------------------------------------------------------------------

    def _ensure_process(self) -> subprocess.Popen:
        if self._proc is not None and self._proc.poll() is None:
            return self._proc
        if self._closed:
            raise ACPError("client is closed")
        command, options, report_pipe = self._command, {}, None
        env = {**(os.environ if self._env is None else self._env), CHILD_TAG: self._tag}
        if self._report_hook and self._report_cb is not None:
            report_pipe = os.pipe()
            command = [*command, "--hook", self._report_hook]
            options = {"pass_fds": (report_pipe[1],)}
            env["MC_CHAT_REPORT_FD"] = str(report_pipe[1])
        try:
            self._proc = subprocess.Popen(
                command,
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                bufsize=1,
                cwd=self._cwd,
                env=env,
                **options,
            )
        except BaseException:
            if report_pipe is not None:
                os.close(report_pipe[0])
            raise
        finally:
            if report_pipe is not None:
                os.close(report_pipe[1])
        if report_pipe is not None:
            threading.Thread(target=self._read_reports, args=(report_pipe[0], self._proc),
                             name="acp-reports", daemon=True).start()
        self._start_error = None
        self._reader = threading.Thread(
            target=self._read_loop, name="acp-reader", daemon=True
        )
        self._reader.start()
        self._stderr_drain = threading.Thread(
            target=self._drain_stderr, name="acp-stderr", daemon=True
        )
        self._stderr_drain.start()
        atexit.register(self.close)
        return self._proc

    def _read_reports(self, fd: int, proc: subprocess.Popen) -> None:
        """The extension's lines, until the child is gone. Not until the pipe
        ends: a server the agent started holds the other end open."""
        rest = b""
        try:
            while True:
                if not select.select([fd], [], [], 1.0)[0]:
                    if proc.poll() is not None:
                        return
                    continue
                data = os.read(fd, 65536)
                if not data:
                    return
                *lines, rest = (rest + data).split(b"\n")
                for raw in lines:
                    try:
                        report = json.loads(raw)
                        if isinstance(report, dict):
                            self._tapped("ext", report)
                            self._report_cb(report)
                    except Exception:  # noqa: BLE001 — a bad report costs an id, not the chat
                        logger.exception("chat extension report failed")
        finally:
            os.close(fd)

    def _tapped(self, direction: str, message: Any) -> None:
        if self.tap is not None:
            try:
                self.tap(direction, message)
            except Exception:  # noqa: BLE001 — a recording never costs the chat
                logger.exception("wire tap failed")

    def _drain_stderr(self) -> None:
        proc = self._proc
        assert proc and proc.stderr
        for line in proc.stderr:
            logger.debug("[omp acp stderr] %s", line.rstrip())

    def _read_loop(self) -> None:
        proc = self._proc
        assert proc and proc.stdout
        try:
            for line in proc.stdout:
                line = line.strip()
                if not line:
                    continue
                try:
                    msg = json.loads(line)
                except json.JSONDecodeError:
                    logger.warning("non-JSON stdout line: %.200s", line)
                    continue
                self._tapped("<-", msg)
                try:
                    self._dispatch(msg)
                except Exception:  # noqa: BLE001 — callback isolation
                    logger.exception("dispatch failure for %s", msg.get("method") or msg.get("id"))
        except Exception:  # noqa: BLE001 — stdout closed / crash
            if not self._closed:
                self._start_error = ACPError("omp acp stdout closed unexpectedly")
        finally:
            self._wake_all()

    def _dispatch(self, msg: dict) -> None:
        # 1. Response to one of our requests (has id, method absent)
        if "id" in msg and "method" not in msg:
            pend = self._pending.pop(msg["id"], None)
            if pend is not None:
                pend.response = msg
                pend.event.set()
            return
        method = msg.get("method", "")
        # 2. Server->client request (id + method) — answer it
        if "id" in msg:
            if method == "session/request_permission":
                self._handle_permission_request(msg)
            elif method == "elicitation/create" and self._elicitation_cb is not None:
                self._handle_elicitation_request(msg)
            elif method.startswith("fs/"):
                # Headless fs requests: satisfy from disk so tools work
                # without a callback. read: return file content or error.
                self._handle_fs_request(msg)
            else:
                logger.debug("ignoring server request %s", method)
                self._send_raw({"jsonrpc": "2.0", "id": msg["id"],
                                "error": {"code": -32601, "message": "method not handled"}})
            return
        # 3. Notification
        if method == "session/update":
            self._fire_event_cbs(msg.get("params") or {})
        elif method == "elicitation/complete" and self._elicitation_complete_cb is not None:
            try:
                self._elicitation_complete_cb(msg.get("params") or {})
            except Exception:  # noqa: BLE001 — callback isolation
                logger.exception("on_elicitation complete callback failed")
        else:
            logger.debug("ignoring notification %s", method)

    def _handle_permission_request(self, msg: dict) -> None:
        rid = msg["id"]
        params = msg.get("params") or {}
        if self._permission_later is not None:
            try:
                choice = self._permission_later(rid, params)
            except Exception:  # noqa: BLE001 — a broken callback is no yes
                logger.exception("on_permission_request callback failed; rejecting")
                choice = REJECT_ONCE
            if choice is not None:
                self._send_raw(self._permission_reply(rid, self._resolve_option_id(params, choice)))
            return
        if self._permission_cb is None:
            # Safe default: reject once
            option_id = self._resolve_option_id(params, REJECT_ONCE)
            self._send_raw(self._permission_reply(rid, option_id))
            return
        try:
            choice = self._permission_cb(params)
        except Exception:  # noqa: BLE001 — a broken callback must not hang omp
            logger.exception("on_permission callback failed; rejecting")
            choice = REJECT_ONCE
        option_id = self._resolve_option_id(params, choice)
        self._send_raw(self._permission_reply(rid, option_id))

    def _handle_elicitation_request(self, msg: dict) -> None:
        """Hand an `elicitation/create` to the registered callback WITHOUT
        answering it: the operator answers later (seconds or minutes), so
        the callback only records the request and returns — the reader
        thread must keep serving `session/update` meanwhile. The answer goes
        out through :meth:`respond`. A callback that raises declines the
        request on the spot, so omp is never left waiting on a broken
        client."""
        rid = msg["id"]
        params = msg.get("params") or {}
        try:
            self._elicitation_cb(rid, params)  # type: ignore[misc]
        except Exception:  # noqa: BLE001 — a broken callback must not hang omp
            logger.exception("on_elicitation callback failed; declining")
            self.respond(rid, {"action": "decline"})

    def respond(self, request_id: Any, result: dict) -> None:
        """Answer a server->client request that was left open (elicitation).
        Raises ACPError when the child is gone."""
        self._send_raw({"jsonrpc": "2.0", "id": request_id, "result": result})

    @staticmethod
    def _permission_reply(rid: Any, option_id: str) -> dict:
        return {
            "jsonrpc": "2.0",
            "id": rid,
            "result": {"outcome": {"outcome": "selected", "optionId": option_id}},
        }

    @staticmethod
    def _resolve_option_id(params: dict, choice: str) -> str:
        """Map a shortcut verb to the optionId omp offered on this request."""
        options = params.get("options") or []
        if choice in (ALLOW_ONCE, ALLOW_ALWAYS, REJECT_ONCE, REJECT_ALWAYS):
            for opt in options:
                if opt.get("kind") == choice:
                    return opt.get("optionId", choice)
            # omp's fixed option list uses optionId == kind
            return choice
        # caller passed a raw optionId
        for opt in options:
            if opt.get("optionId") == choice:
                return choice
        return choice

    def _handle_fs_request(self, msg: dict) -> None:
        """Answer one fs/* request with exactly one reply.

        omp waits for this answer; the reader loop only logs an exception
        and sends nothing, so an unanswered request would hang the tool call.
        Whatever breaks (a file that is not UTF-8, a NUL byte in the path,
        params of the wrong shape) becomes an error reply instead — omp then
        falls back to its own disk access.
        """
        rid = msg["id"]
        method = msg.get("method", "")
        try:
            reply = self._fs_reply(method, msg.get("params") or {})
        except Exception as exc:  # noqa: BLE001 — one reply per request, whatever broke
            logger.warning("fs request %s failed: %s: %s", method, type(exc).__name__, exc)
            reply = {"error": {"code": -32000, "message": str(exc) or type(exc).__name__}}
        self._send_raw({"jsonrpc": "2.0", "id": rid, **reply})

    def _fs_reply(self, method: str, params: Any) -> dict:
        """The reply body (``result`` or ``error``) for one fs/* request."""
        if method not in ("fs/read_text_file", "fs/write_text_file"):
            return {"error": {"code": -32601, "message": f"unhandled {method}"}}
        # Review #464 Major: fs/read_text_file + fs/write_text_file are
        # restricted to the session's realpath(cwd) plus the extra roots
        # (/deliverables, and in a container the scratch root /tmp). A
        # symlink or `..` escape resolves through realpath, so the check is
        # on the FINAL path, not the textual one — out of the cwd and out of
        # every extra root alike. No jail (no session yet) -> reject,
        # whatever the extra roots are.
        jail = self._fs_jail
        path = params.get("path")
        if not jail or not isinstance(path, str) or not path:
            return {"error": {"code": -32002,
                              "message": "fs request before session/new (no cwd jail)"}}
        real = os.path.realpath(path)
        if _inside(real, jail) or any(_inside(real, root)
                                      for root in self._fs_deliverables_roots):
            scratch_only = False
        elif any(_inside(real, root) for root in self._fs_scratch_roots):
            scratch_only = True
        else:
            return {"error": {"code": -32002,
                              "message": self._fs_outside_message(path, jail)}}
        if method == "fs/read_text_file":
            try:
                fd = _open_served(path, real, os.O_RDONLY, scratch_only)
            except _FsRefused as exc:
                return {"error": {"code": -32002, "message": str(exc)}}
            with os.fdopen(fd, "r", encoding="utf-8") as f:
                return {"result": {"content": f.read()}}
        content = params.get("content", "")
        if not isinstance(content, str):
            return {"error": {"code": -32602,
                              "message": "fs/write_text_file: content must be a string"}}
        # Encode first: text that is no valid UTF-8 (a lone surrogate passes
        # json.loads) fails here, before any folder or file is made.
        data = content.encode("utf-8")
        # The first file of a task goes to /deliverables/<task_id>/, a folder
        # nobody made yet (and a new subfolder of the cwd, the same). `real`
        # passed the check above and realpath leaves no `..` and no symlink
        # in its missing tail, so every folder made here lies inside an
        # allowed root.
        os.makedirs(os.path.dirname(real), exist_ok=True)
        try:
            fd = _open_served(path, real, os.O_WRONLY | os.O_CREAT, scratch_only)
        except _FsRefused as exc:
            return {"error": {"code": -32002, "message": str(exc)}}
        with os.fdopen(fd, "wb") as f:
            f.truncate(0)  # only now: a refused file keeps its content
            f.write(data)
        return {"result": {}}

    def _fs_outside_message(self, path: str, jail: str) -> str:
        """The refusal for a path outside every root. It names the folders
        the model may use instead, each for what it is for: results go to
        the deliverables root (MC collects them there), /tmp is scratch.
        The first words stay "path ... outside session cwd ..." — transcript
        scans of the refusals match on them."""
        message = f"path {path!r} outside session cwd {jail!r}"
        if self._fs_deliverables_roots:
            message += "; results go to " + " or ".join(
                repr(os.path.join(root, "<task_id>") + os.sep)
                for root in self._fs_deliverables_roots)
        if self._fs_scratch_roots:
            message += ("; scratch only (MC never collects it, and /tmp is "
                        "wiped on every container recreate): " + ", ".join(
                            repr(root) for root in self._fs_scratch_roots))
        return message

    def _send_raw(self, obj: dict) -> None:
        # The first write may start the child. A child that already ran and
        # exited is NOT replaced here: a fresh `omp acp` has no initialize
        # and no loaded session, so the next session/prompt would only get
        # "Resource not found". The caller sees the exit and reconnects
        # (ChatSession._restart_child -> session/load).
        proc = self._proc
        if proc is None:
            proc = self._ensure_process()
        elif proc.poll() is not None:
            raise ACPError(f"omp acp child exited (code {proc.returncode})")
        assert proc.stdin
        data = json.dumps(obj)
        with self._writer_lock:
            self._tapped("->", obj)
            try:
                proc.stdin.write(data + "\n")
                proc.stdin.flush()
            except (BrokenPipeError, ValueError) as exc:
                raise ACPError(f"failed to write to omp acp: {exc}") from exc

    def _next_request_id(self) -> int:
        with self._id_lock:
            self._next_id += 1
            return self._next_id

    def _request(self, method: str, params: dict, timeout: float = 300.0) -> dict:
        rid = self._next_request_id()
        pend = _Pending()
        self._pending[rid] = pend
        try:
            self._send_raw({"jsonrpc": "2.0", "id": rid, "method": method,
                            "params": params})
        except ACPError:
            self._pending.pop(rid, None)
            raise
        if not pend.event.wait(timeout):
            self._pending.pop(rid, None)
            raise ACPTimeout(f"no response for {method} within {timeout}s")
        if pend.response is None:
            raise ACPError(f"no answer to {method}: the process ended")
        resp = pend.response
        if "error" in resp:
            err = resp["error"]
            raise ACPError(f"{method} failed: {err.get('message')} "
                           f"({err.get('data', {}).get('details', '') if isinstance(err.get('data'), dict) else err.get('data', '')})")
        return resp.get("result") or {}

    def _fire_event_cbs(self, params: dict) -> None:
        for cb in list(self._event_cbs):
            try:
                cb(params)
            except Exception:  # noqa: BLE001
                logger.exception("on_event callback failed")

    def _wake_all(self) -> None:
        for pend in list(self._pending.values()):
            pend.event.set()
        for pend in list(self._server_requests.values()):
            pend.event.set()

    # ------------------------------------------------------------------
    # Public API
    # ------------------------------------------------------------------

    def initialize(self, timeout: float = 30.0) -> dict:
        """Handshake. Returns server capabilities
        (agentInfo, authMethods, protocolCapabilities, ...)."""
        capabilities: dict = {"fs": {"readTextFile": True,
                                     "writeTextFile": True}}
        if self._elicitation_cb is not None:
            # omp checks `elicitation.form != null` — an empty object is
            # enough. Only advertised when someone will actually answer.
            capabilities["elicitation"] = {"form": {}}
        result = self._request("initialize", {
            "protocolVersion": 1,
            "clientCapabilities": capabilities,
        }, timeout=timeout)
        info = result.get("agentInfo")
        self.agent_info = dict(info) if isinstance(info, dict) else {}
        offered = (result.get("agentCapabilities") or {}).get("sessionCapabilities")
        self.can_resume = isinstance(offered, dict) and "resume" in offered
        return result

    @staticmethod
    def _session_mcp_servers(explicit: Optional[list]) -> list:
        """The `mcpServers` of a `session/new` / `session/load`.

        Fleet: what the caller names (none = `[]`, as before). A sealed place
        (MC_SEAL_PROFILE set): always its one server from the profile's
        `mcp.json` (sealed_mcp_servers) — on every new AND every loaded
        session, since omp replaces a session's servers with the list each
        call carries. A caller that names another list is refused, so no
        code path can open a sealed session with fewer or more servers.
        """
        if not os.environ.get("MC_SEAL_PROFILE"):
            return list(explicit or [])
        sealed = sealed_mcp_servers()
        if explicit is not None and explicit != sealed:
            raise SealedMcpConfigError("a sealed place opens sessions with its one MCP server only")
        return sealed

    def new_session(self, cwd: str, mcp_servers: Optional[list] = None,
                    timeout: float = 60.0) -> str:
        """Create a session; returns sessionId."""
        result = self._request("session/new", {
            "cwd": cwd,
            "mcpServers": self._session_mcp_servers(mcp_servers),
        }, timeout=timeout)
        sid = result.get("sessionId")
        if not sid:
            raise ACPError(f"session/new returned no sessionId: {result!r}")
        self._session_id = sid
        self.last_session_result = result
        # Review #464 Major: fs/read_text_file + fs/write_text_file are
        # jailed to the session's realpath(cwd) — the child must never read
        # or write outside the working directory it was granted, except in
        # the deliverables root MC itself sends it to and the container's
        # own scratch folder (_fs_deliverables_roots, _fs_scratch_roots).
        try:
            self._fs_jail = os.path.realpath(cwd)
        except OSError:
            self._fs_jail = None
        return sid

    def load_session(self, session_id: str, cwd: str,
                     mcp_servers: Optional[list] = None,
                     timeout: float = 60.0) -> dict:
        """Resume a previously created session; returns the full result.

        The chat daemon (acp_chat.py) calls this on restart with the id it
        persisted, so a container/bridge restart keeps ONE chat history
        instead of opening a fresh session per process. Raises ACPError when
        the server does not know the id — the caller falls back to
        session/new and reports `session_reset`.
        """
        return self._reopen("session/load", session_id, cwd, mcp_servers, timeout)

    def resume_session(self, session_id: str, cwd: str,
                       mcp_servers: Optional[list] = None,
                       timeout: float = 60.0) -> dict:
        """`session/resume`: like `load_session`, but the agent does not
        replay the conversation. Only when it offers that (`can_resume`)."""
        return self._reopen("session/resume", session_id, cwd, mcp_servers, timeout)

    def _reopen(self, method: str, session_id: str, cwd: str,
                mcp_servers: Optional[list], timeout: float) -> dict:
        result = self._request(method, {
            "sessionId": session_id,
            "cwd": cwd,
            "mcpServers": self._session_mcp_servers(mcp_servers),
        }, timeout=timeout)
        self._session_id = session_id
        self.last_session_result = result
        try:
            self._fs_jail = os.path.realpath(cwd)
        except OSError:
            self._fs_jail = None
        return result

    def close_session(self, session_id: str, timeout: float = 30.0) -> dict:
        """`session/close` — the agent drops the session from memory.

        The chat daemon's `new_session` op calls this for the session it just
        replaced, so a long-lived `omp acp` child does not keep one live
        session per `/new`. omp 18.1.10 and 18.10.1 advertise it
        (`sessionCapabilities.close`); it only disposes the in-memory record,
        the session file on disk stays. An unknown id answers `{}`.
        """
        return self._request("session/close", {"sessionId": session_id},
                             timeout=timeout)

    def set_config_option(self, session_id: str, key: str, value: Any,
                          timeout: float = 30.0) -> dict:
        """Set one config option (`model`, `mode`, `thinking`, ...).

        Wire name is `configId` (verified against omp 18.1.10; re-checked live
        against 18.10.1, 12.10.2026).
        """
        return self._request("session/set_config_option", {
            "sessionId": session_id,
            "configId": key,
            "value": value,
        }, timeout=timeout)

    def set_model(self, session_id: str, name: str) -> dict:
        """Convenience wrapper: `set_config_option(sid, "model", name)`."""
        return self.set_config_option(session_id, "model", name)

    def prompt(self, session_id: str, text: str,
               timeout: float = 600.0) -> PromptResult:
        """Send one user turn; block until the turn settles.

        Returns PromptResult(stopReason, usage). `session/update` events flow
        to the on_event callbacks while this call blocks.
        """
        result = self._request("session/prompt", {
            "sessionId": session_id,
            "prompt": [{"type": "text", "text": text}],
        }, timeout=timeout)
        return PromptResult(stopReason=result.get("stopReason", ""),
                            usage=result.get("usage"))

    def cancel(self, session_id: Optional[str] = None) -> None:
        """Send `session/cancel` NOTIFICATION (no id, no reply).

        Safe mid-turn: the pending prompt() resolves with stopReason
        "cancelled"; process and session stay alive.
        """
        sid = session_id or self._session_id
        if not sid:
            raise ACPError("cancel() called before any session exists")
        self._send_raw({"jsonrpc": "2.0", "method": "session/cancel",
                        "params": {"sessionId": sid}})

    def on_event(self, cb: Callable[[dict], None]) -> None:
        """Register a callback receiving the `session/update` params dict.

        The interesting `update.sessionUpdate` values seen from omp:
        agent_message_chunk, agent_thought_chunk, tool_call,
        tool_call_update, usage_update, available_commands_update,
        config_option_update, session_info_update.
        """
        self._event_cbs.append(cb)

    def on_report(self, cb: Callable[[dict], None]) -> None:
        """Register the callback of the message reports (``report_hook``).
        Before the child starts; without it the extension is not loaded."""
        self._report_cb = cb

    def on_permission(self, cb: Callable[[dict], str]) -> None:
        """Register the permission decision callback.

        Receives the `session/request_permission` params (sessionId, toolCall,
        options). Returns one of "allow_once" | "allow_always" |
        "reject_once" | "reject_always" — or a raw optionId from the request.
        Without a callback, every request is rejected once.
        """
        self._permission_cb = cb

    def on_permission_request(self, cb: Callable[[Any, dict], Optional[str]]) -> None:
        """As :meth:`on_permission`, for a client that asks a person:
        ``cb(request_id, params)`` returns a choice, or ``None`` and answers
        later (:meth:`permit`, :meth:`refuse`). It must return at once: the
        reader thread serves everything else meanwhile."""
        self._permission_later = cb

    def permit(self, request_id: Any, option_id: str) -> None:
        """The answer to a permission request that was left open: one of the
        options omp offered. Raises ACPError when the child is gone."""
        self._send_raw(self._permission_reply(request_id, option_id))

    def refuse(self, request_id: Any) -> None:
        """Nobody has chosen, and that is never a yes."""
        self.respond(request_id, {"outcome": {"outcome": "cancelled"}})

    def on_elicitation(
        self,
        cb: Callable[[Any, dict], None],
        on_complete: Optional[Callable[[dict], None]] = None,
    ) -> None:
        """Register the form-elicitation handler (chat package P3).

        Must be called BEFORE :meth:`initialize`: registering it is what
        advertises `clientCapabilities.elicitation.form`. ``cb(request_id,
        params)`` receives the `elicitation/create` params (mode, sessionId,
        message, requestedSchema) and must return at once; the answer is sent
        later with ``respond(request_id, {"action": "accept", "content":
        {...}})`` or ``{"action": "decline" | "cancel"}``. ``on_complete``
        gets `elicitation/complete` notifications (omp sends them for URL
        mode only)."""
        self._elicitation_cb = cb
        self._elicitation_complete_cb = on_complete

    def close(self, timeout: float = 5.0) -> None:
        """Terminate the child process cleanly."""
        self._closed = True
        proc = self._proc
        if proc is None:
            return
        self._wake_all()
        if proc.poll() is None:
            try:
                if proc.stdin and not proc.stdin.closed:
                    proc.stdin.close()
            except OSError:
                pass
            try:
                proc.wait(timeout=timeout)
            except subprocess.TimeoutExpired:
                proc.terminate()
                try:
                    proc.wait(timeout=2.0)
                except subprocess.TimeoutExpired:
                    proc.kill()
        self._proc = None

    def family(self) -> dict[int, str]:
        """The child and everything it started, for :func:`end_all`."""
        return _family(self._proc, self._tag)

    def answers(self) -> threading.Event:
        """Set as soon as the child answers a question that costs it nothing
        (omp: "method not found", at once also while it opens a session)."""
        heard = threading.Event()

        def ask() -> None:
            try:
                self._request("mc/ping", {}, timeout=60.0)
            except ACPTimeout:
                return
            except ACPError as exc:
                if "no answer to" in f"{exc}" or "failed:" not in f"{exc}":
                    return  # the process ended, or it could not be asked
            heard.set()

        threading.Thread(target=ask, name="acp-ping", daemon=True).start()
        return heard

    def end_hard(self) -> Optional[str]:
        """End the child without asking it, and everything it started. None =
        they are gone, else what is left."""
        self._closed = True  # it starts no other child
        proc = self._proc
        if proc is None:
            return "no process to end"
        try:
            return end_all(self.family)
        finally:
            if proc.poll() is None:
                proc.kill()
            self._wake_all()
            self.close(timeout=0.5)

    # ------------------------------------------------------------------
    # Convenience: one-liner session bootstrap
    # ------------------------------------------------------------------

    def start_session(self, cwd: str, model: Optional[str] = None,
                      mode: Optional[str] = None,
                      thinking: Optional[str] = None) -> str:
        """initialize + new_session + optional config options. Returns sid."""
        self._ensure_process()
        self.initialize()
        sid = self.new_session(cwd)
        if model:
            self.set_config_option(sid, "model", model)
        if mode:
            self.set_config_option(sid, "mode", mode)
        if thinking:
            self.set_config_option(sid, "thinking", thinking)
        return sid


__all__ = [
    "ACPClient", "ACPError", "ACPTimeout", "PromptResult",
    "SealedMcpConfigError", "sealed_mcp_servers",
    "ALLOW_ONCE", "ALLOW_ALWAYS", "REJECT_ONCE", "REJECT_ALWAYS",
]
