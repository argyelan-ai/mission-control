"""omp adapter for the Sessions chat view — transcript resolution, line
parser and pane probe for the ``omp`` harness (an omp agent).

Counterpart to ``transcript_chat.py`` (Claude Code), wired in through
``transcript_adapters.adapter_for``. The ChatEvent contract
(``frontend-v2/src/lib/chatTypes.ts``) stays unchanged — this adapter only
translates the omp format into the same normalised events.

Phase-0 discovery (gathered live on 2026-08-19 against an omp agent, omp in
container ``mc-agent-<slug>``, model ``mc-openai/qwen38-27b-unsloth-nvfp4``):

LOCATION — omp writes JSONL live, one file per session:
    <OMP_HOME>/profiles/<profile>/agent/sessions/<encoded-cwd>/<ts>_<uuid>.jsonl
  In the container this is ``/home/agent/.omp/profiles/mc-agent/agent/sessions``;
  this directory is visible on the host via bind mount as
  ``~/.mc/agents/<slug>/omp-sessions`` (``docker inspect
  mc-agent-<slug>``), and that is exactly where the backend reads from.
  Important difference to Claude Code: the sessions do NOT lie flat in the
  directory but one level deeper in a per-cwd subfolder (e.g.
  ``--workspace--``) — ``find_active_session`` therefore searches one level
  deep.

FORMAT — its own, VERSIONED format (``{"type":"session","version":3}``).
  Line types (survey over all 18 existing transcripts, 1050 lines,
  0 unparseable): ``title``, ``session``, ``model_change``,
  ``thinking_level_change``, ``service_tier_change``, ``title_change``,
  ``message``, ``custom``, ``custom_message``.

  * The STABLE entry ID is the top-level field ``id`` (8 hex characters),
    not ``message.id`` (which does not exist) — it is the dedup key.
    ``parentId`` chains the entries into a list.
  * ``message.role`` has FOUR values: ``user``, ``assistant``,
    ``toolResult`` and ``fileMention``. ``toolResult`` is a role of its own
    (in Claude Code it is a block INSIDE a user entry).
  * ``message.content`` is a list of blocks in ALL 657 observed lines — the
    string form that Claude Code writes for real typed turns does not exist
    in omp. Still handled defensively (formats change without notice).
  * Assistant blocks: ``thinking`` (field ``thinking``), ``text``,
    ``toolCall`` (``id``/``name``/``arguments``). One turn can carry MULTIPLE
    ``toolCall`` blocks (seen live: two parallel calls with ``streamIndex``
    0/1).
  * ``toolResult`` carries ``toolCallId`` (link to ``toolCall.id``),
    ``toolName``, ``isError`` and a block list that may also contain
    ``image`` blocks.
  * Usage is in ``message.usage`` with ``input``/``output``/``cacheRead``/
    ``cacheWrite``/``totalTokens`` and ``cost`` (cost is not part of the
    ChatEvent schema and is deliberately left out).
    IMPORTANT: ``input`` is SESSION-CUMULATIVE, not the fill level — every
    API call without a prompt cache re-processes the whole conversation, and
    omp sums that up (live 2026-09-14: input=11,795,309 with a 500k window).
    Since a later build omp writes the real fill level separately as
    ``usedTokens`` along with ``contextWindow``; older builds do not have
    these two fields.
  * The effort level is NOT on the turn but in separate
    ``thinking_level_change`` lines (``thinkingLevel``). The parser is
    therefore STATEFUL (``OmpLineParser``) and carries the last seen level
    onto the following ``usage`` events — a pure per-line parser could not
    do that.

HELPERS: omp starts subagents with the ``task`` tool — ONE call can start
  several (``arguments.tasks``), the result lists them under
  ``details.progress``, and their end appears later in an
  ``async-result`` line (``details.jobs`` with ``type: "task"``) OR in the
  result of the ``job`` tool (poll/await, ``details.jobs[].status``).
  From this, ``helpers`` on the card and one ``notification`` event per
  helper are built (see ``transcript_chat.clean_helpers``). The
  ``async-result`` system note stays in place: it carries the helpers'
  answer.

WHAT OMP DOES NOT HAVE: sidechains in the main stream (``sidechain`` is
  always ``False``), in-session slash commands in the transcript (no
  ``command`` event) and no status-line file like Claude Code (the
  percentage in the pane is deliberately not scraped) — BUT since omp writes
  ``usedTokens``/``contextWindow`` on the turn, the parser stamps ``usedPct``
  with ``source: "cli"`` from them: the number comes straight from the CLI,
  even without a status line.

PANE — omp window 0 is the REAL, interactive TUI (ADR-049 replaces the
  headless ``omp -p`` operation of ADR-045; confirmed live: ``ps`` shows
  ``omp --hook … --cwd /workspace`` in tmux ``omp-agent:0``). Two shapes
  suffice for classification:
    Work line:     `` ⠴ Working… ⟦esc⟧`` or `` ⠇ Reading hostname file ⟦esc⟧``
                   — the text CHANGES, the abort marker ``⟦esc⟧`` is stable.
    Input field:   ``╭── π  > … ▶───╮`` / ``╰─   …   ─╯`` — the lower frame
                   line is the input field itself (empty = ready, text in it
                   = typed, not yet submitted draft). The same rule is used
                   by ``docker/omp-bridge/bridge.py`` (``_composer_state``),
                   in production since 2026-07-12.
"""
from __future__ import annotations

import json
import logging
import os
import re
import stat
import time
import uuid
from datetime import datetime, timezone
from glob import escape as glob_escape
from pathlib import Path, PurePosixPath
from types import SimpleNamespace
from typing import Any

from app.services.transcript_chat import (
    _LIVE_WINDOW_SECONDS,
    clean_helpers,
    _truncate_detail,
    _truncate_title,
    preview_event,
    resolve_context_window,
)
from app.services.token_harvester import _host_home
from app.services.open_below import linked_below, open_below
from app.services.transcript_adapters import TaskFile
from app.services.chat_core import values, words
from app.services.chat_core.journal import _clean as clean
from app.services.chat_diff import build_diff, diffs_from_acp
from app.services.chat_todos import (
    ACP_PLAN_CUSTOM_TYPE,
    todo_event_from_acp_plan,
    todo_event_from_tool,
)

logger = logging.getLogger("mc.omp_chat")

#: The harness value in ``agents.harness`` this adapter is responsible for.
HARNESS = "omp"

#: Process name of the CLI in the container — for ``pane_state.process_alive``.
PROCESS_NAME = "omp"

#: Subdirectory under ``~/.mc/agents/<slug>/`` onto which the container mounts
#: its ``…/agent/sessions`` (see module docstring).
_SESSIONS_DIRNAME = "omp-sessions"

#: What omp writes to the terminal after ``/new`` (live 2026-09-01: ``✔ New
#: session started``). Compared without the check mark — symbol and colour
#: are TUI cosmetics, the text is the statement.
FRESH_SESSION_MARKER = "New session started"

#: Folder below a per-cwd folder that holds MC's OWN files of a session: the
#: display copy the omp-bridge ACP sink writes (header ``"bridge": "acp"``),
#: and beside it ``previews/`` and ``media/``. Must equal
#: ``docker/omp-bridge/acp_chat_events.MC_SINK_DIRNAME`` (backend and bridge
#: share no code; a contract test compares both files as text).
#:
#: Why a folder of its own: omp 18.10.1 treats every ``<folder>/*.jsonl``
#: whose first lines carry ``type: "session"`` plus an ``id`` as one of its
#: sessions — MC's copy qualifies, so omp listed every chat twice and failed
#: to load the current one. ``list(cwd)`` globs ``<folder>/*.jsonl`` and
#: ``listAll()`` ``*/*.jsonl``; ``<folder>/.mc/`` is one level deeper than
#: either, and a dot folder on top. Until every copy has moved, both places
#: are read (old copies beside omp's file, new ones in ``.mc/``).
_MC_SINK_DIRNAME = ".mc"

#: Where a session file can lie below the sessions root: flat, in a per-cwd
#: folder, or (MC's display copy) in that folder's ``.mc/``. Deeper files
#: are previews, media and blobs, never a session.
_SESSION_GLOBS = ("*.jsonl", "*/*.jsonl", f"*/{_MC_SINK_DIRNAME}/*.jsonl")



def journal_files(root: Path) -> list[Path]:
    """The chat journals under a sessions root, one per native session
    (``docs/specs/chat-journal.md``, "Files")."""
    return sorted(p for p in root.glob(f"*/{_MC_SINK_DIRNAME}/journal/*.jsonl") if not linked_below(root, p))


def journal_file(root: Path, native_session_id: str) -> Path | None:
    """The journal of one native session, found by its name: the same files as
    :func:`journal_files`, without listing all of them. ``None`` if it is not
    there."""
    for path in root.glob(f"*/{_MC_SINK_DIRNAME}/journal/{glob_escape(native_session_id)}.jsonl"):
        if linked_below(root, path):
            continue
        return path
    return None


#: Subdirectory in the sessions root where the omp-bridge ACP driver puts the
#: VOLATILE preview snapshots (follow-up PR to #471):
#: ``<copy folder>/previews/<ts>_<sessionId>.jsonl`` (i.e.
#: ``<encoded-cwd>/previews/`` or ``<encoded-cwd>/.mc/previews/``). It lies
#: DEEPER than ``_SESSION_GLOBS`` searches — so the history/rollover logic can
#: never confuse these files with transcripts — and is read by the tailer
#: exclusively through :func:`preview_channel`.
_PREVIEWS_DIRNAME = "previews"
_PREVIEW_SUFFIX = ".jsonl"


# ── Session resolution (I/O) ────────────────────────────────────────────────


def resolve_transcript_dir(agent) -> Path | None:
    """Root directory of this agent's omp transcripts, or ``None``.

    Fail-closed and explicitly gated on the harness: only a ``cli-bridge``
    agent with ``harness == "omp"`` and a slug gets a directory. "Not Claude"
    is explicitly NOT a sufficient criterion (review finding A2 on the Claude
    adapter) — Kimi also runs as cli-bridge and has a completely different
    format.

    Duck-typed on ``agent.slug`` / ``agent.agent_runtime`` /
    ``agent.harness`` so that tests can pass a simple stub.
    """
    place_id = getattr(agent, "place_id", None)
    if place_id is not None:
        # A chat's own place (ADR-121 §7): its sessions folder on the host.
        if getattr(agent, "harness", None) != HARNESS:
            return None
        from app.services.places import place_root

        return place_root() / str(place_id) / "omp"
    slug = getattr(agent, "slug", None)
    if not slug:
        return None
    runtime = getattr(agent, "agent_runtime", None)
    harness = getattr(agent, "harness", None)

    # Second permitted case since "Chat over ACP" (docs/specs/chat-over-acp.md):
    # the Hermes chat daemon runs on the HOST but writes exactly the same omp
    # transcript format into the same folder shape. So the whole reader /
    # preview / rollover chain keeps working unchanged — a second format would
    # be pure duplicate work. The gate stays narrow: host + harness "hermes",
    # nothing else.
    if runtime == "host" and harness == "hermes":
        return _host_home() / ".mc" / "agents" / slug / _SESSIONS_DIRNAME

    if runtime != "cli-bridge":
        return None
    if harness != HARNESS:
        return None
    if getattr(agent, "sealed", False) is True:
        # A sealed place (ADR-110 7a) has no host folder of its own: MC
        # keeps a checked copy of its session tree (``sealed_chat_mirror``).
        # Never the fleet folder — a fleet agent of the same slug would
        # otherwise be read as the place's chat.
        from app.services.sealed_chat_mirror import mirror_root

        try:
            return mirror_root(slug)
        except ValueError:
            return None
    return _host_home() / ".mc" / "agents" / slug / _SESSIONS_DIRNAME


#: Name of the chat daemon's state file (``docker/omp-bridge/acp_chat.py``
#: ``_STATE_FILENAME``). It writes it next to its transcript; its field
#: ``transcript`` is the POINTER to the chat session (docs/specs/chat-over-
#: acp.md). Applies to every ACP chat daemon that writes this transcript
#: format (omp in the container, Hermes on the host).
CHAT_STATE_FILENAME = "acp-chat-state.json"

#: Working directories INSIDE THE CONTAINER in which only TASKS run under ACP
#: (task worktrees, task folders). Deliberately anchored to the container
#: layout, not to an arbitrary path segment: a host chat (Hermes) whose own
#: path happens to contain ``worktrees`` is not a task.
_TASK_CWD_PREFIXES = ("/workspace/worktrees/", "/workspace/_tasks/")


def chat_state_file(tdir: Path) -> Path | None:
    """The newest ``acp-chat-state.json`` under ``tdir`` (root or one level
    deep), or ``None``. An agent can have several cwd folders — the most
    recently written file is the running daemon's."""
    newest: Path | None = None
    newest_mtime = -1.0
    for pattern in (CHAT_STATE_FILENAME, f"*/{CHAT_STATE_FILENAME}"):
        try:
            candidates = list(tdir.glob(pattern))
        except OSError:
            continue
        for candidate in candidates:
            try:
                mtime = candidate.stat().st_mtime
            except OSError:
                continue
            if mtime > newest_mtime:
                newest_mtime = mtime
                newest = candidate
    return newest


#: Folder below MC's copy folder that holds one folder per further chat of
#: the agent (chats slice S2). Must equal
#: ``docker/omp-bridge/acp_chat_pool.CHATS_DIRNAME`` (contract test).
_FURTHER_CHATS_DIRNAME = "chats"


def further_chat_state_file(tdir: Path, chat_id: str) -> Path | None:
    """The ``acp-chat-state.json`` the chat daemon writes for ONE further
    chat (``<session folder>/.mc/chats/<chat id>/``, root or one level
    deep like :func:`chat_state_file`), or ``None``. The newest wins.

    ``chat_id`` must be a UUID: it becomes part of a glob, so anything
    else (``*``, ``..``) never reaches the file system."""
    try:
        canonical = str(uuid.UUID(str(chat_id)))
    except (TypeError, ValueError):
        return None
    rel = f"{_MC_SINK_DIRNAME}/{_FURTHER_CHATS_DIRNAME}/{canonical}/{CHAT_STATE_FILENAME}"
    newest: Path | None = None
    newest_mtime = -1.0
    for pattern in (rel, f"*/{rel}"):
        try:
            candidates = list(tdir.glob(pattern))
        except OSError:
            continue
        for candidate in candidates:
            try:
                mtime = candidate.stat().st_mtime
            except OSError:
                continue
            if mtime > newest_mtime:
                newest_mtime = mtime
                newest = candidate
    return newest


def _pointed_chat_transcript(tdir: Path) -> Path | None:
    """The transcript file the chat daemon names as ITS session.

    The daemon writes the path from ITS point of view (in the container
    ``/home/agent/.omp/...``) — on the host only the file name and the cwd
    folder count. Resolution therefore happens exclusively INSIDE ``tdir``,
    in this order:

    1. ``<tdir>/<folder>/<file>``
    2. ``<tdir>/<folder>/.mc/<file>``
    3. ``<folder of the state file>/<file>``
    4. ``<folder of the state file>/.mc/<file>``

    ``<folder>`` is the cwd folder — if the pointer already points into
    ``.mc/``, the name ABOVE it. So an old pointer (without ``.mc/``) finds
    the moved copy, and a new pointer (with ``.mc/``) finds the file even if
    it lies in the old place again (the way back of the move). A pointer that
    points out of the tree or to a (still) missing file does not count — the
    fallback applies then."""
    state_file = chat_state_file(tdir)
    if state_file is None:
        return None
    try:
        state = json.loads(state_file.read_text(encoding="utf-8", errors="replace"))
    except (OSError, ValueError):
        return None
    raw = state.get("transcript") if isinstance(state, dict) else None
    if not isinstance(raw, str) or not raw.strip():
        return None
    pointed = PurePosixPath(raw.replace("\\", "/"))
    name = pointed.name
    if not name.endswith(".jsonl") or name in (".", ".."):
        return None
    parent = pointed.parent
    if parent.name == _MC_SINK_DIRNAME:
        parent = parent.parent
    folder = parent.name
    candidates = []
    if folder and folder not in (".", "..", _MC_SINK_DIRNAME):
        candidates.append(tdir / folder / name)
        candidates.append(tdir / folder / _MC_SINK_DIRNAME / name)
    candidates.append(state_file.parent / name)
    candidates.append(state_file.parent / _MC_SINK_DIRNAME / name)
    # ValueError too: the pointer comes from a file inside the agent's
    # container, and a NUL byte in it makes resolve() raise ValueError —
    # skipped like a missing file, never a 500 or a dead tailer.
    try:
        root = tdir.resolve()
    except (OSError, ValueError):
        return None
    for candidate in candidates:
        try:
            resolved = candidate.resolve()
        except (OSError, ValueError):
            continue
        if root not in resolved.parents:
            continue
        if candidate.is_file():
            return candidate
    return None


#: Sessions that were RECOGNISED as task sessions, per ``(folder, session id)``.
#: Only positive answers are remembered: being a task never changes back, but
#: the header with ``taskId`` (bridge file) can appear a second AFTER omp's own
#: file — a remembered "no" would then be wrong.
_TASK_SESSION_CACHE: set[tuple[str, str]] = set()


def _cwd_is_task_dir(cwd: str | None) -> bool:
    if not cwd:
        return False
    norm = cwd.replace("\\", "/").rstrip("/") + "/"
    return norm.startswith(_TASK_CWD_PREFIXES)


def _session_folder(path: Path) -> Path:
    """The per-cwd folder a session file belongs to: its own folder, or the
    one above when the file is MC's display copy in ``<folder>/.mc/``."""
    folder = path.parent
    return folder.parent if folder.name == _MC_SINK_DIRNAME else folder


def session_files(path: Path) -> list[Path]:
    """Every file of the same session as ``path`` (same embedded session id)
    in its per-cwd folder AND in that folder's ``.mc/`` — whichever of the
    two ``path`` itself lies in. Under ACP one session has two files: omp's
    own (always in the folder) and MC's display copy (in the folder before
    the move to ``.mc/``, in ``.mc/`` after it; during the move, either).

    Order: the folder ``path`` lies in first, then the other one, each
    sorted by name — so a caller that takes the first match gets the same
    answer every time. ``path`` is included when it exists. Never a file of
    another folder, a preview (one level deeper) or another session."""
    session_id = session_id_for(path)
    folder = _session_folder(path)
    places = [folder, folder / _MC_SINK_DIRNAME]
    if path.parent != folder:
        places.reverse()
    found: list[Path] = []
    for place in places:
        try:
            if place.is_symlink():
                continue
            candidates = sorted(place.glob("*.jsonl"))
        except OSError:
            continue
        for candidate in candidates:
            if session_id_for(candidate) != session_id:
                continue
            try:
                if stat.S_ISREG(os.lstat(candidate).st_mode):
                    found.append(candidate)
            except OSError:
                continue
    return found


def is_task_session(path: Path) -> bool:
    """Does ``path`` belong to a task session (not to the chat)?

    Yes, if any file of the SAME session (:func:`session_files` — folder and
    its ``.mc/``) carries a ``taskId`` in its header (only the bridge sink of
    the task path writes that — omp's own file never has it) or if the
    session runs in a task working directory (worktree, task folder)."""
    session_id = session_id_for(path)
    key = (str(_session_folder(path)), session_id)
    if key in _TASK_SESSION_CACHE:
        return True
    siblings = [path] + [s for s in session_files(path) if s != path]
    answer = False
    for sibling in siblings:
        if session_id_for(sibling) != session_id:
            continue
        header = _session_header(sibling)
        if header is None:
            continue
        if header.get("taskId") or _cwd_is_task_dir(header.get("cwd")):
            answer = True
            break
    if answer:
        if len(_TASK_SESSION_CACHE) > 4096:
            _TASK_SESSION_CACHE.clear()
        _TASK_SESSION_CACHE.add(key)
    return answer


def _session_mtime(path: Path) -> float:
    """Newest mtime over all files of the SAME session (folder and its
    ``.mc/``) — under ACP omp and the bridge sink each write a file of their
    own, and ``live`` should mean the session, not the one file."""
    session_id = session_id_for(path)
    best = -1.0
    files = [path] + [f for f in session_files(path) if f != path]
    for f in files:
        if session_id_for(f) != session_id:
            continue
        try:
            best = max(best, f.stat().st_mtime)
        except OSError:
            continue
    return best


#: Runtime under which a harness with omp transcripts CAN run its chat —
#: exactly the two cases for which :func:`resolve_transcript_dir` returns a
#: directory. So :func:`chat_runs_over_acp` asks the same decision function as
#: every other ACP consumer (``acp_chat_transport.headless_chat_kind``)
#: instead of maintaining a second one.
_RUNTIME_FOR_HARNESS = {HARNESS: "cli-bridge", "hermes": "host"}


def chat_runs_over_acp(harness: str | None) -> bool:
    """Does an agent of this harness run its chat through the ACP daemon?

    Only then is there a pointer (``acp-chat-state.json``) that means
    something, and only then do tasks run in sessions OF THEIR OWN beside the
    chat. Under the native driver (way back ``OMP_DRIVER_DEFAULT=native`` or
    ``HERMES_DRIVER`` != acp) the operator types into the TUI in window 0,
    which the bridge restarts for a task with the task cwd — there a
    worktree session is very much the chat, and a leftover state file from an
    earlier ACP time points to a dead session.
    The driver depends only on the harness and on global switches, so the
    harness is enough."""
    from app.services.acp_chat_transport import headless_chat_kind

    runtime = _RUNTIME_FOR_HARNESS.get(harness or "")
    if runtime is None:
        return False
    probe = SimpleNamespace(agent_runtime=runtime, harness=harness)
    return headless_chat_kind(probe) is not None


def find_active_session(
    tdir: Path, *, acp_chat: bool | None = None
) -> tuple[Path, dict[str, Any]] | None:
    """The CHAT session under ``tdir`` — the one the agent chat shows.

    ``acp_chat`` says whether the chat runs through the ACP daemon. ``None``
    (the omp adapter): determined at call time from the omp harness's driver
    (:func:`chat_runs_over_acp`). The Hermes adapter sets it from
    ``HERMES_DRIVER``.

    ``acp_chat=False`` (native driver, also the fleet's way back
    ``OMP_DRIVER_DEFAULT=native``): the most recently written session,
    nothing excluded and no pointer — the behaviour before this change.

    ``acp_chat=True``:

    1. The chat daemon's pointer (``acp-chat-state.json`` → ``transcript``)
       decides. An ACP agent runs chat and tasks IN PARALLEL: both write
       transcripts into the same tree, often every second. "The newest file"
       therefore jumped back and forth between chat and task (operator
       finding 2026-10-19: "as if it were switching between two sessions") —
       history, live stream and status badge along with it. After ``/new``
       the daemon writes the new pointer, and the chat follows.
    2. Without a pointer (TUI driver, daemon has not written yet, pointer to
       a missing file): the most recently written session — but NEVER a task
       session (:func:`is_task_session`).

    omp creates a subfolder per working directory (``--workspace--``,
    ``--workspace-worktrees-…--``) — so the search goes one level deep.

    Returns like the Claude adapter: ``(path, meta)`` with
    ``{"sessionId", "mtime", "live"}``. ``None`` if the directory does not
    exist or no chat session lies in it.
    """
    if not tdir.is_dir():
        return None

    if acp_chat is None:
        acp_chat = chat_runs_over_acp(HARNESS)
    if acp_chat:
        chosen = _pointed_chat_transcript(tdir)
        if chosen is None:
            chosen = _newest_session(tdir, skip_tasks=True)
    else:
        chosen = _newest_session(tdir, skip_tasks=False)
    if chosen is None:
        return None

    # Under OMP_DRIVER=acp one session has TWO files (see session_id_for):
    # omp's own and the bridge sink's. Only the sink carries what MC adds —
    # question cards, chat errors, mode lines — so it must be THE file of
    # the session, every time. Ranking alone flips between the two (omp's
    # file is created first and often written last), and the chat then
    # tailed omp's file: no card until a reload, status "ended" (P3 live
    # test 13.10.2026).
    chosen = bridge_sibling(chosen)
    mtime = _session_mtime(chosen)

    return chosen, {
        "sessionId": chosen.stem,
        "mtime": datetime.fromtimestamp(max(mtime, 0.0), tz=timezone.utc).isoformat(),
        "live": (time.time() - mtime) < _LIVE_WINDOW_SECONDS,
    }


def _newest_session(tdir: Path, *, skip_tasks: bool) -> Path | None:
    """The most recently written session — with ``skip_tasks`` (ACP fallback
    without a pointer) without task sessions.

    Ranked by the timestamp of the LAST ENTRY, not by mtime — a touched old
    file would otherwise hide the running session (see
    transcript_chat.last_entry_timestamp)."""
    from app.services.transcript_chat import last_entry_timestamp

    ranked: list[tuple[float, float, Path]] = []
    for pattern in _SESSION_GLOBS:
        for candidate in tdir.glob(pattern):
            try:
                mtime = candidate.stat().st_mtime
            except OSError:
                continue
            entry_ts = last_entry_timestamp(candidate)
            rank = mtime if entry_ts is None else entry_ts
            ranked.append((rank, mtime, candidate))
    ranked.sort(key=lambda r: (r[0], r[1]), reverse=True)
    for _rank, _mtime, candidate in ranked:
        if not skip_tasks or not is_task_session(candidate):
            return candidate
    return None


def session_scan_root(session_path: Path) -> Path:
    """From a session file back to the sessions ROOT.

    The rollover scan must run exactly over this root: if the agent changes
    its working directory, omp creates the new session in a DIFFERENT
    subfolder, and a scan only in the old folder would never notice the
    change.

    The root is recognised by the DIRECTORY NAME (``_SESSIONS_DIRNAME``) —
    the same name ``resolve_transcript_dir`` builds — and not by counting
    ``.parent``. Two levels up is only right for the usual layout
    ``<root>/<encoded-cwd>/<file>.jsonl``; for a FLAT file directly under
    the root (``find_active_session`` explicitly supports that,
    ``_SESSION_GLOBS``) one would end up one level TOO HIGH — in
    ``~/.mc/agents/<slug>``. ``claude-config/history.jsonl`` lies there, and
    the rollover scan would have seen this foreign transcript as a "newer
    session": ``resolve_aliveness`` reports ``ended`` for a LIVE session, and
    the tailer attempts a rollover there every tick.

    Without ``omp-sessions`` in the path (today only in tests) it stays at
    the file's own folder — better to miss a cwd change than to run out into
    a foreign tree.
    """
    for parent in session_path.parents:
        if parent.name == _SESSIONS_DIRNAME:
            return parent
    return session_path.parent


def transcript_allowed(agent, path: Path) -> bool:
    """Privacy-Tor, fail-closed.

    omp sessions lie per agent in a bind mount of their own
    (``~/.mc/agents/<slug>/omp-sessions``) — unlike Boss, no agent here
    shares a directory with the operator's private sessions.
    Still, it does NOT simply return ``True``: it checks that the path
    actually lies below THIS agent's directory. A caller that passes a
    foreign path (rollover check, test, future caller) falls through
    cleanly instead of releasing a foreign transcript.
    """
    tdir = resolve_transcript_dir(agent)
    if tdir is None:
        return False
    try:
        resolved = path.resolve()
        root = tdir.resolve()
    except OSError:
        return False
    return resolved != root and root in resolved.parents


def _session_id_from_stem(stem: str) -> str:
    """The session UUID from a transcript file stem ``<ts>_<uuid>``.

    The timestamp part contains no underscore, so the UUID is the rest after
    the first one. Shared by ``preview_channel`` (session binding) and
    ``session_id_for`` (rollover comparison) — both need exactly the same
    extraction, and two slightly different copies would be exactly the trap
    a shared helper prevents."""
    return stem.split("_", 1)[1] if "_" in stem else stem


def session_id_for(path: Path) -> str:
    """The stable session UUID of a transcript file — for the tailer
    rollover comparison (``transcript_chat.ChatTailerManager.
    _is_genuine_rollover``), which otherwise reads EVERY path change as a new
    session.

    Under ``OMP_DRIVER=acp`` TWO independent processes each write a file of
    their own for the SAME session into the same cwd folder: the native omp
    CLI and the ACP bridge sink (``docker/omp-bridge/acp_chat_events.
    ChatEventSink`` — whose own docstring says "the same shape omp
    writes", deliberately the same schema). Both file names carry the same
    session UUID, only with a timestamp prefix of different precision
    (seconds vs. milliseconds+``Z``), and both keep growing independently
    over a long turn with many tool calls — "the newest file" can therefore
    jump back and forth between them every second WITHOUT the session ever
    changing (operator finding 2026-10-04: the context ring in the composer
    therefore blinked away/back several times during a running turn — every
    jump triggered a real but FALSE ``session_changed`` on the SSE stream).

    If the caller compares two paths through this function instead of
    through the path itself, a sibling file with the same UUID is no longer
    a new session."""
    return _session_id_from_stem(path.stem)


#: How many lines from the top of a session file ``session_cwd`` reads to
#: find the ``session`` header. omp writes it as line 1 or 2 (a ``title``
#: line can come first — seen live 04.10.2026); the margin is for safety.
_SESSION_HEADER_SCAN_LINES = 10


def _session_header(path: Path) -> dict[str, Any] | None:
    """The ``{"type": "session", ...}`` header line of a session file, or
    ``None``. Reads at most ``_SESSION_HEADER_SCAN_LINES`` lines."""
    try:
        with open_below(path.parent, path) as fh:
            for i, line in enumerate(fh):
                if i >= _SESSION_HEADER_SCAN_LINES:
                    break
                line = line.strip()
                if not line:
                    continue
                try:
                    entry = json.loads(line)
                except ValueError:
                    continue
                if isinstance(entry, dict) and entry.get("type") == "session":
                    return entry
    except OSError:
        return None
    return None


#: ``is_bridge_file`` answers, by ``(path, inode)``. The tailer asks every
#: tick; the header never changes once written, so one read per file is
#: enough. A file without a header yet (just created) is not cached.
_BRIDGE_FILE_CACHE: dict[tuple[str, int], bool] = {}


def is_bridge_file(path: Path) -> bool:
    """Written by the omp-bridge ACP sink (header ``"bridge": "acp"``,
    ``acp_chat_events.ChatEventSink``) rather than by omp itself."""
    try:
        st = os.lstat(path)
        if not stat.S_ISREG(st.st_mode):
            return False
        key = (str(path), st.st_ino)
    except OSError:
        return False
    cached = _BRIDGE_FILE_CACHE.get(key)
    if cached is not None:
        return cached
    header = _session_header(path)
    if header is None:
        return False
    answer = header.get("bridge") == "acp"
    if len(_BRIDGE_FILE_CACHE) > 4096:
        _BRIDGE_FILE_CACHE.clear()
    _BRIDGE_FILE_CACHE[key] = answer
    return answer


def bridge_sibling(path: Path) -> Path:
    """The bridge sink's file of the same session as ``path`` (same per-cwd
    folder or its ``.mc/``, same embedded session id), or ``path`` itself
    when there is none or ``path`` already is it."""
    if is_bridge_file(path):
        return path
    for sibling in session_files(path):
        if sibling != path and is_bridge_file(sibling):
            return sibling
    return path


#: ``find_task_session`` answers, by ``(path, inode)``: the task id in the
#: file's bridge header (``""`` = a header without one). The header never
#: changes once written; a file without a header yet is not cached.
_TASK_ID_CACHE: dict[tuple[str, int], str] = {}


def find_task_session(tdir: Path, task_id: str, since: float | None = None) -> Path | None:
    """The newest session file of ``task_id`` under ``tdir``, or ``None``.

    Under ACP a task runs in its OWN session beside the chat (#898 keeps the
    chat on the chat daemon's session). The bridge writes ``taskId`` into
    the header of the task run's file; every attempt (continue nudge,
    re-dispatch) is a new session, so the newest match is the live one.
    ``since`` (epoch seconds, e.g. the task's dispatch time minus a slack)
    skips files last written before it without opening them."""
    want = (task_id or "").strip().lower()
    if not want or not tdir.is_dir():
        return None
    best: tuple[float, Path] | None = None
    for pattern in _SESSION_GLOBS:
        try:
            candidates = list(tdir.glob(pattern))
        except OSError:
            continue
        for candidate in candidates:
            try:
                st = candidate.stat()
            except OSError:
                continue
            if since is not None and st.st_mtime < since:
                continue
            if best is not None and st.st_mtime <= best[0]:
                continue
            key = (str(candidate), st.st_ino)
            found = _TASK_ID_CACHE.get(key)
            if found is None:
                header = _session_header(candidate)
                if header is None:
                    continue
                raw = header.get("taskId")
                found = raw.strip().lower() if isinstance(raw, str) else ""
                if len(_TASK_ID_CACHE) > 4096:
                    _TASK_ID_CACHE.clear()
                _TASK_ID_CACHE[key] = found
            if found == want:
                best = (st.st_mtime, candidate)
    return best[1] if best else None


#: ``find_task_sessions`` answers, by ``(path, inode)``: ``(taskId, session
#: id, header timestamp)`` of the file's bridge header. Same reasoning as
#: ``_TASK_ID_CACHE``: a header never changes once written.
_TASK_HEADER_CACHE: dict[tuple[str, int], tuple[str, str, str]] = {}


def find_task_sessions(tdir: Path, task_id: str, since: float | None = None) -> list[TaskFile]:
    """EVERY session file of ``task_id`` under ``tdir`` — one per attempt,
    oldest first. (``find_task_session`` answers only the newest one, the
    live attempt; the chat's task steps show all attempts in order.)

    Safe by construction, because the answer is read out to the chat:

    * a symlink is never a candidate (``lstat``), and neither is anything
      whose resolved path leaves ``tdir`` (a folder symlinked to elsewhere);
    * one attempt = one session id: the bridge's display copy can lie beside
      omp's file (old layout) AND in ``.mc/`` (after the move). The ``.mc/``
      copy wins, the attempt is listed once;
    * ``since`` (epoch seconds) skips files last written before it.

    Each file comes with the ``(st_dev, st_ino)`` of the ``lstat`` taken
    here: the reader pins its open to it (spec A S3, :class:`TaskFile`).

    Order: the header's ``timestamp``, then the file's mtime."""
    want = (task_id or "").strip().lower()
    if not want or not tdir.is_dir():
        return []
    try:
        root = tdir.resolve()
    except OSError:
        return []
    by_session: dict[str, tuple[bool, str, float, Path, tuple[int, int]]] = {}
    for pattern in _SESSION_GLOBS:
        try:
            candidates = list(tdir.glob(pattern))
        except OSError:
            continue
        for candidate in candidates:
            try:
                st = candidate.lstat()
            except OSError:
                continue
            if not stat.S_ISREG(st.st_mode):
                continue  # a symlink (or anything else that is not a plain file)
            if since is not None and st.st_mtime < since:
                continue
            try:
                if not candidate.resolve().is_relative_to(root):
                    continue
            except OSError:
                continue
            key = (str(candidate), st.st_ino)
            info = _TASK_HEADER_CACHE.get(key)
            if info is None:
                header = _session_header(candidate)
                if header is None:
                    continue
                raw = header.get("taskId")
                sid = header.get("id")
                ts = header.get("timestamp")
                info = (
                    raw.strip().lower() if isinstance(raw, str) else "",
                    sid if isinstance(sid, str) and sid else session_id_for(candidate),
                    ts if isinstance(ts, str) else "",
                )
                if len(_TASK_HEADER_CACHE) > 4096:
                    _TASK_HEADER_CACHE.clear()
                _TASK_HEADER_CACHE[key] = info
            found, sid, ts = info
            if found != want:
                continue
            in_mc = candidate.parent.name == _MC_SINK_DIRNAME
            prev = by_session.get(sid)
            if prev is None or (in_mc and not prev[0]):
                by_session[sid] = (in_mc, ts, st.st_mtime, candidate, (st.st_dev, st.st_ino))
    ordered = sorted(by_session.values(), key=lambda v: (v[1], v[2]))
    return [TaskFile(path=v[3], identity=v[4]) for v in ordered]


def prefers_sibling(new_path: Path, current_path: Path) -> bool:
    """For the tailer: switch from ``current_path`` to its same-session
    sibling ``new_path``? Only towards the bridge file, never back — a
    one-way move cannot flip-flop (the reason same-session switches were
    banned, see ``session_id_for``)."""
    return is_bridge_file(new_path) and not is_bridge_file(current_path)


def _header_cwd(path: Path) -> str | None:
    """``cwd`` of the ``{"type": "session", ...}`` header line, or ``None``
    when the file has none or records it empty."""
    header = _session_header(path)
    if header is None:
        return None
    cwd = header.get("cwd")
    return cwd if isinstance(cwd, str) and cwd else None


def session_cwd(path: Path) -> str | None:
    """The working directory an omp session runs in, as omp recorded it in
    the session header (a container path for Docker agents, e.g.
    ``/workspace``).

    Under ``OMP_DRIVER=acp`` two files carry the same session (see
    ``session_id_for``): omp's own file has the real ``cwd``, the ACP bridge
    sink writes the header with an EMPTY ``cwd`` — and the sink file is often
    the one ``find_active_session`` returns. So when this file's header is
    empty, the other files of the same session are asked
    (:func:`session_files`: the folder and its ``.mc/`` — the sink file may
    lie in ``.mc/``, omp's file never does). The folder NAME also encodes the
    cwd, but not reversibly (``-`` stands for both ``/`` and a literal dash),
    so it is deliberately not decoded. ``None`` when no file of this session
    records a cwd.
    """
    own = _header_cwd(path)
    if own:
        return own
    for sibling in session_files(path):
        if sibling == path:
            continue
        cwd = _header_cwd(sibling)
        if cwd:
            return cwd
    return None


def preview_channel(session_path: Path) -> Path | None:
    """The preview channel file of an ACP session, or ``None``.

    The omp-bridge ACP driver no longer writes the volatile preview snapshots
    (follow-up PR to #471) into the transcript JSONL but into a sibling file
    under ``previews/``. This function derives the matching preview file from
    the path of the tailed transcript session — the newest ``*.jsonl`` in the
    ``previews/`` folder of the same cwd folder that carries THIS session.

    Session binding (operator finding 2026-09-16): transcript
    (``<ts>_<sessionId>.jsonl``, ``ChatEventSink``) and preview
    (``<ts>_<sessionId>_<uniq>.jsonl``, ``PreviewEventSink``) carry the same
    ACP session ID. Without binding, after a container restart the newest
    FOREIGN file of an ended session won — the history showed the new, empty
    session ("No messages yet") while LIVE PREVIEW replayed the last turn
    BEFORE the restart. Two sources that diverge. The visibility rule that
    results: a preview exists only for a session whose transcript the tailer
    is currently reading; when opening an idle agent there is none.

    Fail-closed: if the folder is missing, empty or no file carries this
    session (native session, old state), there is no preview through this
    channel — the pane stream stays untouched.
    """
    pdir = session_path.parent / _PREVIEWS_DIRNAME
    session_id = _session_id_from_stem(session_path.stem)
    own_file = re.compile(rf"(?:^|_){re.escape(session_id)}(?:_|\.)")
    try:
        newest: Path | None = None
        newest_mtime = -1.0
        for candidate in pdir.glob(f"*{_PREVIEW_SUFFIX}"):
            if own_file.search(candidate.name) is None:
                continue
            try:
                mtime = candidate.stat().st_mtime
            except OSError:
                continue
            if mtime > newest_mtime:
                newest_mtime = mtime
                newest = candidate
    except OSError:
        return None
    return newest


# ── Parser (pure) ───────────────────────────────────────────────────────────

#: Line types that deliberately produce NO chat event. Listed explicitly so
#: that an unknown type can be told apart from a known-but-silent one (debug
#: log only for the truly unknown).
_SILENT_TYPES = frozenset(
    {
        "title",
        "title_change",
        "session",
        "model_change",
        "service_tier_change",
    }
)

#: ``custom`` subtypes that produce no chat event.
#: ``tool_execution_start`` only mirrors the ``toolCall`` block that the
#: assistant entry already carried — building a second tool event from it
#: would duplicate every card.
_SILENT_CUSTOM_TYPES = frozenset({"tool_execution_start", "session_exit", "autoresearch-control"})

#: Tools whose title is built from a path argument.
_PATH_TOOLS = {"read": "Read", "write": "Write", "edit": "Edit"}

#: Result text is truncated to the same length as in the Claude adapter
#: (``transcript_chat._RESULT_TRUNCATE_LEN``) — the truncation there happens
#: only at merge time, here already when joining the blocks, so that a
#: 500 KB bash result does not first land completely in memory.
_RESULT_TRUNCATE_LEN = 4000
#: The chat daemon sends a plan up to 64 Ki characters, and its sentence.
_PLAN_CHARS = 70_000

#: Longest operator message a ``chat_error`` card may offer to send again
#: (``data.retryText``). Longer ones get no button rather than a cut text.
#: Well below the chat input's own limit (``agent_chat._MAX_TEXT_LEN``), so
#: a text that passes here is never refused when it is sent.
_RETRY_TEXT_MAX_CHARS = 8000

#: A ``fileMention`` entry carries the whole file content. In the chat we
#: show header + beginning, not the whole file.
_READ_HEADER = re.compile(r"^\[.*#[0-9A-Za-z]+\]$")
_LINE_NUMBER = re.compile(r"^\d+:")
_MENTION_TRUNCATE_LEN = 2000


def build_tool_title(name: str, args: dict[str, Any]) -> str:
    """Short, readable title for an omp tool call.

    omp tools are lowercase (``read``, ``bash``, ``edit``, …) and carry their
    arguments under other keys than Claude Code (``path`` instead of
    ``file_path``, ``command``, ``pattern``). In addition there is ``i`` —
    the short intent that some drivers (e.g. `hermes acp`, docker/omp-bridge/
    acp_chat_events.py `_tool_seed`) send as the ONLY argument, without
    setting ``command``/``path``/``pattern`` at all. A title that builds only
    on the telling argument then becomes empty (or, for the bash title, the
    bare ``"$"``) — so every branch falls back to ``i`` itself, before the
    caller ends up at the bare tool name altogether.
    """
    intent = args.get("i")
    intent = intent.strip() if isinstance(intent, str) else ""

    if name in _PATH_TOOLS:
        base = _basename(args.get("path"))
        if base:
            title = f"{_PATH_TOOLS[name]} {base}".strip()
        else:
            title = f"{_PATH_TOOLS[name]}: {intent}" if intent else ""
    elif name == "bash":
        command = args.get("command")
        if isinstance(command, str) and command.strip():
            title = f"$ {command}"
        else:
            title = f"$ {intent}" if intent else ""
    elif name == "grep":
        pattern = args.get("pattern")
        if isinstance(pattern, str) and pattern.strip():
            title = f'Search "{pattern}"'
        else:
            title = f"Search: {intent}" if intent else ""
    elif name == "browser":
        title = f"Browser {args.get('action', '')} {args.get('url', '')}".strip()
    elif name == "todo":
        title = f"Todo {args.get('op', '')}".strip()
    else:
        title = f"{name}: {intent}" if intent else ""

    return _truncate_title(title.strip() or name)


_MAX_LOCATIONS = 20


def _clean_locations(raw: Any) -> list[str]:
    """File paths a tool call touched (chat package P1): the bridge writes
    plain strings, ACP itself ``{path, line?}`` — both accepted, deduped,
    capped. Anything else is dropped (fail closed)."""
    out: list[str] = []
    if not isinstance(raw, list):
        return out
    for item in raw:
        path = item.get("path") if isinstance(item, dict) else item
        if not isinstance(path, str) or not path.strip():
            continue
        path = path.strip()[:500]
        if path not in out:
            out.append(path)
        if len(out) >= _MAX_LOCATIONS:
            break
    return out


def _clean_session_cost(raw: Any) -> dict[str, Any] | None:
    """``{amount, currency}`` only for a real, positive, finite amount —
    a local model reports none, and "0.00" would be a figure nobody
    measured."""
    if not isinstance(raw, dict):
        return None
    amount = raw.get("amount")
    if isinstance(amount, bool) or not isinstance(amount, (int, float)):
        return None
    if amount != amount or amount in (float("inf"),) or amount <= 0:
        return None
    currency = raw.get("currency")
    if not isinstance(currency, str) or not currency.strip():
        currency = "USD"
    return {"amount": float(amount), "currency": currency.strip().upper()[:8]}


def _basename(path: Any) -> str:
    if not path:
        return ""
    return str(path).rstrip("/").rsplit("/", 1)[-1]


def _blocks_to_text(content: Any) -> str:
    """Flattens an omp block list to text.

    ``image`` blocks carry only a blob reference (``blob:sha256:…``) and no
    displayable content — they are noted as a marker so that the operator
    sees THAT an image arrived, instead of it vanishing without a trace.
    """
    if isinstance(content, str):
        return content
    if not isinstance(content, list):
        return ""
    parts: list[str] = []
    for block in content:
        if not isinstance(block, dict):
            continue
        btype = block.get("type")
        if btype == "text":
            text = block.get("text")
            if isinstance(text, str):
                parts.append(text)
        elif btype == "image":
            parts.append(f"[Image: {block.get('mimeType') or 'image'}]")
    return "\n".join(parts)


def _strip_read_format(content: str) -> str:
    """omp stores the content of a ``@file`` in its read format:
    ``[path#HASH]`` as header line, then every line prefixed with ``N:``. That
    is omp's line counter, not the job — yet it showed up in the chat
    (``1:# Operating Card — Alpha``, the operator's screenshot 2026-09-04)."""
    lines = content.split("\n")
    if lines and _READ_HEADER.match(lines[0]):
        lines = lines[1:]
    return "\n".join(_LINE_NUMBER.sub("", line) for line in lines)


_TASK_FILE_RE = re.compile(r"^task-.*\.md$")
_INBOX_FILE_RE = re.compile(r"^\d{6,}__.*\.msg$")
# Header of an MC dispatch prompt (dispatch_message_builder): ``New Task`` on
# the first dispatch, ``CORRECTION NEEDED`` on a re-dispatch after a review
# change — both are a task, the second one a correction run.
_NEW_TASK_RE = re.compile(
    r"^# (?P<header>New Task|CORRECTION NEEDED):\s*(?P<title>.+?)\s*$", re.MULTILINE,
)


def _mention_source(name: str | None, content: str) -> dict[str, Any] | None:
    """Origin of a ``@file`` mention, machine-readable for the chat motif.

    Lines "from outside" should be recognisable at a glance when collapsed,
    with a motif of their own per origin. The frontend should not guess at
    file names for that, so the parser decides:

    * ``task-….md`` → ``task``. The title is in the job file only after the
      Operating Card — so far behind the ``_MENTION_TRUNCATE_LEN`` characters
      that are shown in the chat. It is therefore read here from the
      UNTRUNCATED content.
    * ``.msg-nudge.msg`` → ``nudge`` (nudge "look in the inbox").
    * ``0000000N__….msg`` → ``inbox`` (message delivered via MC).

    Without a single sender (several files) no origin is claimed.
    """
    if not name:
        return None
    if _TASK_FILE_RE.match(name):
        m = _NEW_TASK_RE.search(content)
        source: dict[str, Any] = {"kind": "task", "title": m.group("title") if m else None}
        if m and m.group("header") == "CORRECTION NEEDED":
            source["redispatch"] = True
        return source
    if "nudge" in name:
        return {"kind": "nudge", "title": None}
    if _INBOX_FILE_RE.match(name):
        return {"kind": "inbox", "title": None}
    return None


#: omp's tool that starts helpers (subagents).
_HELPER_TOOL = "task"
#: omp's tool with which the agent polls/awaits background jobs.
_JOB_TOOL = "job"
#: Final states of a job in the ``job`` result (as in the frontend, helpers.ts).
_FINAL_JOB_STATES = {
    "completed", "done", "success", "failed", "error", "killed", "aborted",
    "cancelled", "stopped",
}
#: ``details.progress[].status`` -> state. Anything unknown discards the list.
_PROGRESS_STATES = {
    "pending": "working", "queued": "working", "running": "working",
    "in_progress": "working", "completed": "done", "done": "done",
    "success": "done", "failed": "failed", "error": "failed",
    "aborted": "failed", "cancelled": "failed",
}
#: The header line per report in ``async-result`` (live 2026-09-16):
#: ``<task-result id="X" agent="scout" status="failed (exit 1)" duration="4.0s">``.
_TASK_RESULT_RE = re.compile(
    r'<task-result\s+id="(?P<id>[^"]{1,200})"[^>]*?\sstatus="(?P<status>[^"]{0,100})"'
)


def _helpers_from_task_args(args: dict[str, Any]) -> list[dict[str, Any]] | None:
    """The helpers that a ``task`` call STARTS — before any result."""
    tasks = args.get("tasks")
    if not isinstance(tasks, list):
        return None
    return clean_helpers(
        [
            {"id": t.get("name") or t.get("id"), "agent": t.get("agent"), "state": "working"}
            for t in tasks
            if isinstance(t, dict)
        ]
    )


def _helpers_from_progress(progress: Any) -> list[dict[str, Any]] | None:
    if not isinstance(progress, list):
        return None
    items = []
    for p in progress:
        if not isinstance(p, dict):
            return None
        state = _PROGRESS_STATES.get(str(p.get("status") or "").lower())
        if state is None:
            return None
        items.append(
            {
                "id": p.get("id"),
                "agent": p.get("agent"),
                "state": state,
                "durationMs": p.get("durationMs") if state != "working" else None,
            }
        )
    return clean_helpers(items)


class OmpLineParser:
    """Stateful line parser: one raw line -> 0..n ChatEvents.

    The state is deliberately minimal — the last seen effort level
    (``thinking_level_change``), because omp records it in a line OF ITS OWN
    instead of on the turn, and a small buffer for ``write`` tool calls
    (see ``_write_args``). Every read pass (history page, tailer run) gets
    an instance of its own; a session change resets it.

    Never raises: a broken or unknown line yields an empty list
    (transcript formats change without notice, a parser must not die of
    that).
    """

    def __init__(self, runtime_window: int | None = None) -> None:
        self._effort: str | None = None
        # The bound runtime's context window (``runtime_window
        # .runtime_context_window``), handed in by the reader that has DB
        # access — this parser stays pure. Agent context, not session state:
        # ``reset()`` keeps it. See ``_effective_window``.
        self.runtime_window: int | None = None
        self.set_runtime_window(runtime_window)
        # toolCallId -> {"path", "content"} for a seeded tool call whose
        # arguments carry a WHOLE new file body (omp's native `write` tool,
        # or the ACP bridge forwarding the same tool generically under
        # kind/name "edit" — see `_parse_tool_result`). The matching
        # toolResult never repeats the body (omp: {"resolvedPath": ...};
        # ACP: no "diff" content item at all), so without this the card had
        # nothing to build a diff from and fell back to raw JSON (task 475,
        # live 12.10.2026 omp 18.10.1 over ACP). Popped on first use.
        self._write_args: dict[str, dict[str, str]] = {}
        # The ACP bridge's sink header names the task a session belongs to
        # (``{"type":"session", ..., "taskId": ...}``). In such a file every
        # user line is a prompt MC wrote — files written before the bridge
        # stamped ``attribution: "mc"`` (19.10.2026) are recognised by this.
        self._task_session = False
        # Helper job id (``task`` tool) -> toolCallId of the call that started
        # it. So the later report carries the call it belongs to (the same
        # link as in Claude Code).
        self._helper_jobs: dict[str, str] = {}

    def set_runtime_window(self, window: int | None) -> None:
        """Bind the agent's runtime window (``None``/invalid = unbound).

        ``transcript_adapters.bind_runtime_window`` calls this on every parser
        it hands out — duck-typed, so a parser without the hook (Claude Code)
        is simply never affected."""
        try:
            value = int(window) if window is not None else 0
        except (TypeError, ValueError):
            value = 0
        self.runtime_window = value if value > 0 else None

    def reset(self) -> None:
        self._effort = None
        self._write_args = {}
        self._task_session = False
        self._helper_jobs = {}

    def seed_from(self, session_path: Path) -> None:
        """Reads the last written effort level from an existing file. See
        ``new_parser`` for the why. Never raises."""
        try:
            with open(session_path, "rb") as f:
                for raw in f:
                    if b'"thinking_level_change"' not in raw:
                        continue
                    self(raw.decode("utf-8", errors="replace"))
        except OSError:
            logger.debug("omp_chat: effort default not readable", exc_info=True)

    # Signature identical to ``transcript_chat.parse_transcript_line``, so that
    # both adapters serve the same call sites.
    def __call__(
        self, line: str, observed_windows: dict[str, int] | None = None
    ) -> list[dict[str, Any]]:
        try:
            d = json.loads(line)
        except (json.JSONDecodeError, ValueError):
            logger.debug("omp_chat: broken JSON line, skipped")
            return []
        if not isinstance(d, dict):
            logger.debug("omp_chat: line is not a JSON object, skipped")
            return []

        entry_type = d.get("type")
        try:
            if entry_type == "session":
                self._task_session = bool(d.get("taskId")) and d.get("bridge") == "acp"
                return []
            if entry_type == "message":
                return self._parse_message(d, observed_windows)
            if entry_type == "thinking_level_change":
                level = d.get("thinkingLevel")
                self._effort = level if isinstance(level, str) else None
                return []
            if entry_type == "custom_message":
                return self._parse_custom_message(d)
            if entry_type == "custom":
                if d.get("customType") == ACP_PLAN_CUSTOM_TYPE:
                    # The omp bridge's forwarded ACP ``plan`` update
                    # (docker/omp-bridge/acp_chat_events.py ``_plan``).
                    data = d.get("data") if isinstance(d.get("data"), dict) else {}
                    todo = todo_event_from_acp_plan(
                        data.get("entries"), uuid=d.get("id"), ts=d.get("timestamp")
                    )
                    return [todo] if todo is not None else []
                if d.get("customType") == ACP_ELICITATION_RESULT_CUSTOM_TYPE:
                    return _elicitation_result_event(d)
                if d.get("customType") == ACP_MODE_CUSTOM_TYPE:
                    return _mode_event(d)
                if d.get("customType") not in _SILENT_CUSTOM_TYPES:
                    logger.debug("omp_chat: unknown custom type %s", d.get("customType"))
                return []
            if entry_type in _SILENT_TYPES:
                return []
        except Exception:
            logger.debug("omp_chat: %s entry not parseable", entry_type, exc_info=True)
            return []

        logger.debug("omp_chat: unknown line type %s, skipped", entry_type)
        return []

    # -- message ------------------------------------------------------------

    def _parse_message(
        self, d: dict[str, Any], observed_windows: dict[str, int] | None
    ) -> list[dict[str, Any]]:
        entry_id = d.get("id")
        ts = d.get("timestamp")
        message = d.get("message")
        if not entry_id or not ts or not isinstance(message, dict):
            return []

        role = message.get("role")
        if role == "user":
            return self._parse_user(entry_id, ts, message, task_session=self._task_session)
        if role == "assistant":
            return self._parse_assistant(entry_id, ts, message, observed_windows)
        if role == "toolResult":
            return self._parse_tool_result(message, entry_id, ts)
        if role == "fileMention":
            return self._parse_file_mention(entry_id, ts, message)
        logger.debug("omp_chat: unknown role %s, skipped", role)
        return []

    @staticmethod
    def _parse_user(
        entry_id: str, ts: str, message: dict[str, Any], *, task_session: bool = False,
    ) -> list[dict[str, Any]]:
        text = _blocks_to_text(message.get("content"))
        if not text:
            return []
        origin = message.get("origin") if isinstance(message.get("origin"), dict) else None
        if message.get("attribution") == "mc" or origin is not None or task_session:
            # A prompt Mission Control wrote into an ACP task session (the
            # dispatch with its Operating Card, or a continue-nudge). Over
            # the native TUI the same arrives as an ``@task-….md`` mention
            # and renders as a task event — over ACP it was a plain user
            # turn and the chat showed 8000 characters of briefing as the
            # operator's own bubble (incident 19.10.2026, bench task).
            kind = (origin or {}).get("kind")
            m = _NEW_TASK_RE.search(text)
            if kind not in ("task", "nudge"):
                kind = "task" if m or task_session else "nudge"
            elif kind == "nudge" and m and m.group("header") == "CORRECTION NEEDED":
                # Bridges before 19.10.2026 guessed the origin from the text
                # and knew only "# New Task:" — a correction re-dispatch
                # landed as an untitled nudge. The header is unambiguous.
                kind = "task"
            title = None
            redispatch = False
            if kind == "task":
                title = (origin or {}).get("title") or (m.group("title") if m else None)
                redispatch = bool((origin or {}).get("redispatch")) or bool(
                    m and m.group("header") == "CORRECTION NEEDED"
                )
            source: dict[str, Any] = {"kind": kind, "title": title}
            if redispatch:
                source["redispatch"] = True
            return [
                {
                    "kind": "message",
                    "uuid": entry_id,
                    "ts": ts,
                    "role": "teammate",
                    "teammate": None,
                    "source": source,
                    "text": text[:_MENTION_TRUNCATE_LEN],
                    "model": None,
                    "sidechain": False,
                }
            ]
        return [
            {
                "kind": "message",
                "uuid": entry_id,
                "ts": ts,
                "role": "user",
                "text": text,
                "model": None,
                "sidechain": False,
            }
        ]

    @staticmethod
    def _parse_file_mention(
        entry_id: str, ts: str, message: dict[str, Any]
    ) -> list[dict[str, Any]]:
        """``@file`` mention -> a message with the role ``teammate``.

        This is how the omp bridge (``bridge.py:inject_file``) injects every
        job, every queued message and every nudge. It is input into the
        conversation — but NOT from the operator: Mission Control itself
        wrote it. On the user side (as it was until here) it looked as if
        the operator had typed 2000 characters of briefing; live in an omp
        agent's transcripts that is 33 lines, including two Operating Cards.

        This is the same class of error that ``0fd8542c`` fixed for Claude
        Code, and it gets the same treatment: the third role ``teammate``,
        which the frontend renders as a calm, visibly foreign line
        (``ChatMessage.tsx``).

        The sender is the file name — it is in the data like that and tells
        the operator WHERE it came from (``task-….md`` = job,
        ``.msg-nudge.msg`` = nudge, ``0000000N__….msg`` = delivered
        message). With several files there is no single sender, so none is
        claimed.

        The file content is shown truncated, so that the chat shows WHAT the
        agent received, instead of just a bare path.
        """
        files = message.get("files")
        if not isinstance(files, list) or not files:
            return []
        parts: list[str] = []
        paths: list[str] = []
        raw: list[str] = []
        for entry in files:
            if not isinstance(entry, dict):
                continue
            path = entry.get("path") or ""
            content = entry.get("content")
            full = _strip_read_format(str(content)) if content else ""
            body = full[:_MENTION_TRUNCATE_LEN]
            parts.append(f"@{path}\n{body}".rstrip())
            paths.append(str(path))
            raw.append(full)
        text = "\n\n".join(p for p in parts if p)
        if not text:
            return []
        sender = PurePosixPath(paths[0]).name if len(paths) == 1 and paths[0] else None
        return [
            {
                "kind": "message",
                "uuid": entry_id,
                "ts": ts,
                "role": "teammate",
                "teammate": sender or None,
                "source": _mention_source(sender, raw[0] if len(raw) == 1 else ""),
                "text": text,
                "model": None,
                "sidechain": False,
            }
        ]

    def _parse_assistant(
        self,
        entry_id: str,
        ts: str,
        message: dict[str, Any],
        observed_windows: dict[str, int] | None,
    ) -> list[dict[str, Any]]:
        content = message.get("content")
        if isinstance(content, str):
            # Never observed with omp so far (657/657 lines are lists) —
            # handled defensively anyway, because exactly this assumption
            # broke live in the Claude adapter and silently swallowed every
            # typed message there.
            content = [{"type": "text", "text": content}]
        if not isinstance(content, list):
            return []

        model = message.get("model")
        events: list[dict[str, Any]] = []

        for block in content:
            if not isinstance(block, dict):
                continue
            btype = block.get("type")

            if btype == "text":
                text = block.get("text")
                if text is None:
                    continue
                events.append(
                    {
                        "kind": "message",
                        "uuid": entry_id,
                        "ts": ts,
                        "role": "assistant",
                        "text": text,
                        "model": model,
                        "sidechain": False,
                    }
                )
            elif btype == "thinking":
                text = block.get("thinking")
                if text is None:
                    continue
                thinking_ev: dict[str, Any] = {
                    "kind": "thinking",
                    "uuid": entry_id,
                    "ts": ts,
                    "text": text,
                    "sidechain": False,
                }
                # The omp bridge records how long a thought took (20.10.2026);
                # omp's own files do not — then the key is simply absent.
                duration = block.get("durationMs")
                if isinstance(duration, int) and not isinstance(duration, bool) and duration >= 0:
                    thinking_ev["durationMs"] = duration
                events.append(thinking_ev)
            elif btype == "toolCall":
                name = block.get("name")
                if not name:
                    continue
                args = block.get("arguments")
                if not isinstance(args, dict):
                    args = {}
                tool_use_id = block.get("id")
                tool_ev: dict[str, Any] = {
                    "kind": "tool",
                    "uuid": entry_id,
                    "ts": ts,
                    "name": name,
                    "title": build_tool_title(name, args),
                    "detail": _truncate_detail(args),
                    "toolUseId": tool_use_id,
                    "result": None,
                    "status": "done",
                    "stats": None,
                    "sidechain": False,
                }
                # Chat package P1: the file paths ACP named for this call
                # (the bridge copies them onto the block) — a running card
                # already shows which file it touches. Absent = no key.
                locations = _clean_locations(block.get("locations"))
                if locations:
                    tool_ev["locations"] = locations
                if name == _HELPER_TOOL:
                    helpers = _helpers_from_task_args(args)
                    if helpers is not None:
                        tool_ev["helpers"] = helpers
                        self._remember_jobs(helpers, tool_use_id)
                events.append(tool_ev)
                # Remember a WHOLE-file write (content + path) by call id —
                # see `_write_args`'s docstring. Not gated on `name == "write"`:
                # the ACP bridge forwards the same call generically as "edit".
                path, content = args.get("path"), args.get("content")
                if (
                    isinstance(tool_use_id, str)
                    and tool_use_id
                    and isinstance(path, str)
                    and path.strip()
                    and isinstance(content, str)
                ):
                    self._write_args[tool_use_id] = {"path": path, "content": content}
                # A tool that sends the FULL list (todo_write/update_plan —
                # what a model drives over ACP/Hermes may call it) becomes
                # the todo snapshot too. omp's native ``todo`` tool sends
                # deltas (``op``) and is deliberately not mapped (chat_todos).
                todo = todo_event_from_tool(name, args, uuid=entry_id, ts=ts)
                if todo is not None:
                    events.append(todo)

        usage = message.get("usage")
        if isinstance(usage, dict):
            components = {
                "input": usage.get("input") or 0,
                "cacheRead": usage.get("cacheRead") or 0,
                # omp calls it cacheWrite, the schema cacheCreation — the same
                # thing, the contract wins.
                "cacheCreation": usage.get("cacheWrite") or 0,
                "output": usage.get("output") or 0,
            }
            # omp's own live context accounting, when the build writes it:
            # `usedTokens` against `contextWindow` is the CURRENT FILL, the
            # same figure the pane's context meter shows. `input` above is
            # session-CUMULATIVE (no prompt cache → every call re-processes
            # the whole conversation; live 14.09.2026: input=11,795,309
            # against a 500k window) — feeding it to the frontend's
            # inputTokens/window fallback clamped the chat ring at 100%
            # forever (task 156f57c7). When the truth fields exist they win
            # outright: usedPct becomes a CLI figure (source "cli"), the
            # window replaces the model-name guess, and inputTokens carries
            # the fill itself so the panel's Used/Free rows and the ring
            # can't disagree. The raw cumulative buckets stay out of
            # `components` — a breakdown of "where the window went" is not
            # derivable from them, and a wrong breakdown reads as a
            # measurement.
            omp_window = usage.get("contextWindow")
            used_tokens = usage.get("usedTokens")
            has_fill_truth = (
                isinstance(omp_window, (int, float)) and omp_window > 0 and
                isinstance(used_tokens, (int, float)) and used_tokens >= 0
            )
            # The window the ring divides by. The harness' FILL (usedTokens)
            # is a measurement and stays; its WINDOW is only what the harness
            # believes it runs on — and Hermes believed GLM (202,752) while
            # the runtime served 1,048,576 (live 22.10.2026, ring 9 % vs 2 %).
            # The bound runtime row is the window MC told the harness
            # (MC_CONTEXT_WINDOW / OMP_CONTEXT_WINDOW), so it wins.
            window = self._effective_window(
                model, int(omp_window) if has_fill_truth else None, observed_windows
            )
            # Cache hit rate (cacheRead / (cacheRead + input)) is a RATIO,
            # not a window breakdown — unlike `components` above it survives
            # `has_fill_truth` on purpose. An ACP agent's `_usage_block`
            # (acp_chat_events.py) always stamps usedTokens/contextWindow
            # from usage_update ALONGSIDE this turn's real input/cacheRead,
            # so has_fill_truth is normally True there; nulling the ratio
            # too (as `components` does) would mean an ACP agent's context
            # panel never shows a hit rate at all (#464 mid — this is the
            # fix). cache_hit_denom==0 -> None, never a fake 0%.
            cache_hit_denom = components["input"] + components["cacheRead"]
            cache_hit_rate = (
                round(components["cacheRead"] / cache_hit_denom, 4)
                if cache_hit_denom > 0
                else None
            )
            usage_ev: dict[str, Any] = {
                    "kind": "usage",
                    "uuid": entry_id,
                    "ts": ts,
                    "inputTokens": (
                        int(used_tokens)
                        if has_fill_truth
                        else (
                            components["input"]
                            + components["cacheRead"]
                            + components["cacheCreation"]
                        )
                    ),
                    "outputTokens": components["output"],
                    "model": model,
                    # From the last seen thinking_level_change line —
                    # omp does not write the level onto the turn (see docstring).
                    "effort": self._effort,
                    "contextWindow": window,
                    # No breakdown derivable from cumulative buckets (see above)
                    # — honestly none at all instead of a wrong one.
                    "components": components if not has_fill_truth else None,
                    "cacheHitRate": cache_hit_rate,
                    **(
                        {
                            "usedPct": round(used_tokens / window * 100, 1),
                            "source": "cli",
                        }
                        if has_fill_truth
                        else {}
                    ),
                }
            # Chat package P1: the SESSION's running cost, stamped by the ACP
            # bridge from ``usage_update.cost`` (only when the harness
            # reported a real one). omp's native per-message ``cost`` is a
            # different number and stays out (see module docstring).
            session_cost = _clean_session_cost(usage.get("sessionCost"))
            if session_cost is not None:
                usage_ev["sessionCost"] = session_cost
            events.append(usage_ev)

        return events

    # rule: R-runtime-window-one-source - a stale harness belief must not set the ring
    def _effective_window(
        self,
        model: Any,
        reported: int | None,
        observed_windows: dict[str, int] | None,
    ) -> int | None:
        """The context window a usage event shows.

        1. The bound runtime's window, when the reader handed one in — it is
           what MC rendered into the harness' config, so a harness reporting
           something else runs on a stale belief (logged once per drift).
        2. Otherwise the harness' own reported window (omp's live
           accounting) — cloud/unbound agents keep exactly their old number.
        3. Otherwise the model-name estimate (``resolve_context_window``).
        """
        runtime_window = self.runtime_window
        if runtime_window:
            if reported is not None and reported != runtime_window:
                _log_window_drift(model, reported, runtime_window)
            return runtime_window
        if reported is not None:
            return reported
        return resolve_context_window(model, observed_windows)

    def _parse_tool_result(
        self, message: dict[str, Any], entry_id: Any = None, ts: Any = None
    ) -> list[dict[str, Any]]:
        """``role: toolResult`` -> internal ``_tool_result`` event.

        Linked via ``toolCallId`` == ``toolCall.id`` — exactly the link that
        resolves a turn with SEVERAL parallel tool calls correctly (observed
        live: two calls whose results arrived in reverse order). Never
        reaches the frontend on its own; the caller merges it onto the
        matching tool card.
        """
        tool_call_id = message.get("toolCallId")
        if not tool_call_id:
            return []
        result: dict[str, Any] = {
            "kind": "_tool_result",
            "tool_use_id": tool_call_id,
            "content": _blocks_to_text(message.get("content"))[:_RESULT_TRUNCATE_LEN],
            "is_error": bool(message.get("isError")),
        }
        is_error = bool(message.get("isError"))
        # A seeded whole-file write is only ever consumed once — pop it now,
        # error or not, so a stray later result with the same id (should
        # never happen) never reuses it (test:
        # write_args_do_not_leak_into_an_unrelated_later_result).
        write_args = self._write_args.pop(tool_call_id, None)
        # Chat package P1: one diff per edited file — from the ACP bridge's
        # ``details.diffs`` or omp's own edit details (native TUI path).
        diffs: list[dict[str, Any]] = []
        details = message.get("details")
        if isinstance(details, dict) and not is_error:
            diffs = diffs_from_acp(details.get("diffs") if "diffs" in details else details)
            locations = _clean_locations(details.get("locations"))
            if locations:
                result["locations"] = locations
        # P2: the bridge stored the tool's pictures next to the transcript
        # (media/<sha256>.<ext>) and left only their references here.
        # Internal: ``_merge_tool_result`` turns them into card ``images``.
        if isinstance(details, dict) and isinstance(details.get("images"), list):
            refs = [
                {"sha256": i.get("sha256"), "mimeType": i.get("mimeType")}
                for i in details["images"]
                if isinstance(i, dict)
            ]
            if refs:
                result["image_refs"] = refs
        if not diffs and not is_error and write_args is not None:
            # omp's `write` tool result repeats only "wrote N bytes" / the
            # resolved path (native: {"resolvedPath": ...}; ACP-forwarded:
            # no diff content item at all) — the toolCall's own content is
            # the only place the new body survives. Rendered as "create"
            # (all additions, +N badge, "New file" label): the card used to
            # show raw JSON for every one of these, create or overwrite —
            # "New file" is the task's explicit choice over that, not a
            # claim that a prior body never existed (unlike an ACP edit's
            # verified ``oldText: null``).
            diff = build_diff(write_args["path"], None, write_args["content"], kind="create")
            if diff is not None:
                diffs = [diff]
        if diffs:
            result["diffs"] = diffs
        if message.get("toolName") == _HELPER_TOOL and isinstance(details, dict):
            helpers = _helpers_from_progress(details.get("progress"))
            if helpers is not None:
                result["helpers"] = helpers
                self._remember_jobs(helpers, tool_call_id)
        if message.get("toolName") == _JOB_TOOL and isinstance(details, dict):
            return [result] + self._job_tool_reports(details, entry_id, ts)
        return [result]

    def _job_tool_reports(
        self, details: dict[str, Any], entry_id: Any, ts: Any
    ) -> list[dict[str, Any]]:
        """``job`` tool (poll/await) -> one ``notification`` per FINISHED helper.

        The second way in which omp writes the end of a helper:
        ``details.jobs[{id, type: "task", status, durationMs}]`` (live 10/2026 —
        10 of 72 real helpers ended ONLY here). ``running`` and unknown values
        stay without a report: an end only from an observation.""" 
        if not entry_id or not ts:
            return []
        jobs = details.get("jobs")
        if not isinstance(jobs, list):
            return []
        events: list[dict[str, Any]] = []
        for index, job in enumerate(jobs):
            if not isinstance(job, dict) or job.get("type") != _HELPER_TOOL:
                continue
            job_id = job.get("id")
            raw = str(job.get("status") or "").strip().lower()
            status = raw.split()[0] if raw.split() else ""
            if not isinstance(job_id, str) or not job_id or status not in _FINAL_JOB_STATES:
                continue
            duration = job.get("durationMs")
            events.append(
                {
                    "kind": "notification",
                    "uuid": f"{entry_id}#job{index}",
                    "ts": ts,
                    "taskId": job_id[:200],
                    "toolUseId": self._helper_jobs.get(job_id),
                    "status": status,
                    "summary": None,
                    "durationMs": duration
                    if isinstance(duration, int) and not isinstance(duration, bool) and duration >= 0
                    else None,
                }
            )
        return events

    def _remember_jobs(self, helpers: list[dict[str, Any]], tool_call_id: Any) -> None:
        if not isinstance(tool_call_id, str) or not tool_call_id:
            return
        for helper in helpers:
            if helper.get("id"):
                if len(self._helper_jobs) > 4096:
                    self._helper_jobs.clear()
                self._helper_jobs[helper["id"]] = tool_call_id

    def _helper_reports(self, d: dict[str, Any], ts: Any, content: str) -> list[dict[str, Any]]:
        """``async-result`` -> one ``notification`` event per helper job.

        The events come IN ADDITION to the system note, never instead of it:
        the note carries the helpers' ``<output>``, and omp has no subagent
        log to expand — without it nobody could read what a helper found or
        what it failed on."""
        details = d.get("details") if isinstance(d.get("details"), dict) else {}
        jobs = details.get("jobs") if isinstance(details.get("jobs"), list) else []
        jobs = [j for j in jobs if isinstance(j, dict)]
        task_jobs = [j for j in jobs if j.get("type") == _HELPER_TOOL]
        if not task_jobs:
            return []
        statuses = {
            m.group("id"): m.group("status") for m in _TASK_RESULT_RE.finditer(content)
        }
        events: list[dict[str, Any]] = []
        for index, job in enumerate(task_jobs):
            job_id = job.get("jobId")
            if not isinstance(job_id, str) or not job_id:
                continue
            raw_status = statuses.get(job_id)
            status = raw_status.split()[0].strip().lower() if raw_status and raw_status.split() else None
            duration = job.get("durationMs")
            events.append(
                {
                    "kind": "notification",
                    "uuid": f"{d.get('id')}#job{index}",
                    "ts": ts,
                    "taskId": job_id[:200],
                    "toolUseId": self._helper_jobs.get(job_id),
                    "status": status,
                    "summary": None,
                    "durationMs": duration
                    if isinstance(duration, int) and not isinstance(duration, bool) and duration >= 0
                    else None,
                }
            )
        return events

    def _parse_custom_message(self, d: dict[str, Any]) -> list[dict[str, Any]]:
        """System note that omp itself feeds into the conversation.

        Actually observed: ``customType: "async-result"`` — the result of a
        bash job started in the background, handed to the model afterwards as
        ``<system-notice>``. It triggered the next turn, so it belongs visibly
        in the history; without it the agent's answer would appear without
        cause.

        Role ``teammate``, not ``user``: it is INPUT — the agent did not say
        it, it received it — but nobody typed it. omp feeds it in itself, and
        shown as an operator message it is simply misattributed (the same
        class of error as in ``_parse_file_mention``). The sender is the
        ``customType``, the only hint of origin the line brings along.

        ``display: false`` means "omp does not show this itself" — then we do
        not show it either. A MISSING ``display`` is explicitly something
        else: the format is versioned and changes without notice; all three
        live examples carry the field, but that is an observation, not a
        promise. A discarded system note would leave exactly the answer
        standing without cause that this docstring rules out — hence only the
        explicit ``False`` comparison.
        """
        if d.get("display") is False:
            return []
        entry_id = d.get("id")
        ts = d.get("timestamp")
        content = d.get("content")
        if not entry_id or not ts or not isinstance(content, str) or not content:
            return []
        custom_type = d.get("customType")
        helper_reports: list[dict[str, Any]] = []
        if custom_type == "async-result":
            helper_reports = self._helper_reports(d, ts, content)
        # Review #471 N3: ACP preview flushes (the bridge's streaming
        # snapshots) are VOLATILE — they ride the replace-me preview slot
        # (same channel the pane tailer broadcasts on), never the permanent
        # timeline. Stacking them as teammate messages doubled the answer
        # in the history and grew the transcript quadratically.
        if custom_type == "acp-preview":
            return [preview_event(content, ts, d.get("data"))]
        if custom_type == "acp-tool-output":
            # Chat package P1: a running tool's output so far (the bridge's
            # volatile snapshot). Never a timeline row: it rides its own
            # replace-me slot keyed by the tool call and dies once the
            # tool's result lands. It belongs on the preview channel; this
            # branch keeps it from ever rendering as a system message should
            # one reach a transcript.
            data = d.get("data") if isinstance(d.get("data"), dict) else {}
            tool_use_id = data.get("toolCallId")
            if not isinstance(tool_use_id, str) or not tool_use_id:
                return []
            return [
                {
                    "kind": "tool_output",
                    "uuid": None,
                    "ts": ts,
                    "toolUseId": tool_use_id,
                    "text": content[:_RESULT_TRUNCATE_LEN],
                }
            ]
        if custom_type == ACP_ELICITATION_CUSTOM_TYPE:
            # Chat package P3: a question from the agent (ACP form
            # elicitation). Its own kind, so the frontend builds a card with
            # buttons/fields. Without a usable schema the line falls through
            # below and appears as a plain system note — the question is
            # never lost.
            event = _elicitation_event(d, entry_id, ts, content)
            if event is not None:
                return [event]
        if custom_type == "chat_notice":
            # Something MC decided for the operator (acp_model.py: the model
            # the session was pinned to is not offered anymore). Not red —
            # the turn goes on — but visible, with the values the frontend
            # fills into its localized sentence.
            data = d.get("data") if isinstance(d.get("data"), dict) else {}
            notice = {
                k: data.get(k) for k in ("code", "previous", "current")
                if isinstance(data.get(k), str) and data.get(k)
            }
            # ``new_conversation``: is the previous conversation's copy on
            # disk? Only then does the card say it is saved (incident
            # 21.10.2026). A flag, passed on only as a real bool.
            if isinstance(data.get("kept"), bool):
                notice["kept"] = data["kept"]
            return [
                {
                    "kind": "message",
                    "uuid": entry_id,
                    "ts": ts,
                    "role": "teammate",
                    "teammate": custom_type,
                    "source": {"kind": "notice", "title": notice.get("code")},
                    "notice": notice or None,
                    "text": content[:_RESULT_TRUNCATE_LEN],
                    "model": None,
                    "sidechain": False,
                }
            ]
        if custom_type == "chat_error":
            # Chat over ACP: the chat daemon has no other way to make an
            # error visible — it writes it as a line of its own into the
            # transcript (requirement: "errors must land as a visible
            # event in the chat"). Own source ``error`` + code, so that the
            # frontend builds a red card from it instead of letting the error
            # disappear among the other system notes.
            data = d.get("data") if isinstance(d.get("data"), dict) else {}
            error: dict[str, Any] = {"code": data.get("code"), "detail": data.get("detail")}
            # "Send again" (chat reliability S1): the daemon hands the
            # operator's own message back as ``retryText``. Passed on only
            # as written — a non-text or too long value is LEFT OUT, never
            # cut: a cut text would send a message the operator never
            # wrote. No field = no button.
            retry = data.get("retryText")
            if isinstance(retry, str) and retry.strip() and len(retry) <= _RETRY_TEXT_MAX_CHARS:
                error["retryText"] = retry
                if data.get("ran") is True:
                    error["ran"] = True
            if data.get("refusal") in ("access", "limit", "request"):
                error["refusal"] = data["refusal"]
            return [
                {
                    "kind": "message",
                    "uuid": entry_id,
                    "ts": ts,
                    "role": "teammate",
                    "teammate": custom_type,
                    "source": {"kind": "error", "title": custom_type},
                    "error": error,
                    "text": content[:_RESULT_TRUNCATE_LEN],
                    "model": None,
                    "sidechain": False,
                }
            ]
        return [
            {
                "kind": "message",
                "uuid": entry_id,
                "ts": ts,
                "role": "teammate",
                "teammate": custom_type if isinstance(custom_type, str) and custom_type else None,
                "source": {
                    "kind": "system",
                    "title": custom_type if isinstance(custom_type, str) and custom_type else None,
                },
                "text": content[:_RESULT_TRUNCATE_LEN],
                "model": None,
                "sidechain": False,
            }
        ] + helper_reports


#: Chat package P3 (docker/omp-bridge/acp_chat_events.py): question card,
#: its outcome, and the session mode (plan mode).
ACP_ELICITATION_CUSTOM_TYPE = "acp-elicitation"
ACP_ELICITATION_RESULT_CUSTOM_TYPE = "acp-elicitation-result"
ACP_MODE_CUSTOM_TYPE = "acp-mode"
_ELICITATION_STATUSES = frozenset({"answered", "declined", "cancelled", "expired"})


def _elicitation_event(
    d: dict[str, Any], entry_id: Any, ts: Any, content: str
) -> dict[str, Any] | None:
    """``acp-elicitation`` -> ``{"kind": "elicitation", ...}`` or ``None`` if
    the id or schema is missing (then the caller shows the question as a
    plain system note). The chat daemon has already trimmed the schema to the
    rendered fields (``acp_chat.clean_schema``)."""
    data = d.get("data") if isinstance(d.get("data"), dict) else {}
    elicitation_id = data.get("elicitationId")
    schema = data.get("schema")
    if (
        not isinstance(elicitation_id, str)
        or not elicitation_id
        or not isinstance(schema, dict)
        or not isinstance(schema.get("properties"), dict)
        or not schema["properties"]
    ):
        return None
    message = data.get("message") if isinstance(data.get("message"), str) else content
    permission: dict[str, Any] = {}
    if data.get("permission") is True:
        message = values.shown(message)  # signs nobody sees are written out
        permission = {"permission": True, **_permission_asked(data)}
    plan = data.get("planApproval") is True
    said = data.get("planCut") is True
    # Whole is what the daemon says is whole: an older one cut it without a word.
    cut = plan and (said or data.get("planWhole") is not True or len(message) > _PLAN_CHARS)
    if plan and data.get("recorded") is True and len(message) <= _PLAN_CHARS and words.keeping():
        # Only where the server can compare it: else it would refuse every yes.
        permission = {"fingerprint": _plan_fingerprint(data, message)}
    if cut:
        schema = values.without_approval(schema, said=said, refines=("Refine plan",))
    return {
        "kind": "elicitation",
        "uuid": entry_id,
        "ts": ts,
        "elicitationId": elicitation_id,
        # A plan is approved, so it is here whole, or ``planCut`` says it is not.
        "message": message[:_PLAN_CHARS if plan else _RESULT_TRUNCATE_LEN],
        "schema": schema,
        # omp's plan approval (bridge: acp_chat.is_plan_approval) — the card
        # offers "Cancel (stops agent)" instead of "Skip".
        "planApproval": plan,
        **({"planCut": True} if cut else {}),
        **({"planTitle": values.name(title)} if isinstance(title := data.get("planTitle"), str) and title else {}),
        **({"counted": True} if data.get("counted") is True else {}),
        **permission,
    }


def _plan_fingerprint(raw: dict[str, Any], message: str) -> str:
    """Which plan this is, made of the same as in the chat core, so it is the
    same. A yes sends it back, and another plan is refused."""
    asked = values.question(clean({
        "message": message, "schema": raw.get("schema"), "plan_approval": True,
        **{there: raw[here] for here, there in (("planTitle", "plan_title"), ("planCut", "plan_cut"), ("planWhole", "plan_whole")) if here in raw}}))
    return words.fingerprint(words.asked_of({"type": "question", **asked}))


def _permission_asked(raw: dict[str, Any]) -> dict[str, Any]:
    """What is asked for, whole, or the sign that it is not (``message`` is
    shortened), and the ``fingerprint`` an "allow" sends back: made of the
    same as in the chat core, so it is the same."""
    if "choices" not in raw:
        return {"inputCut": True}  # too long to be shown whole
    asked = values.shaped(values.ASKED["permission"], raw, ("choices",))
    return {
        "fingerprint": words.fingerprint({"type": "permission", **asked}),
        **({"input": asked["input"]} if values.tells_all(raw.get("input"), asked.get("input")) else {"inputCut": True}),
    }


def _elicitation_result_event(d: dict[str, Any]) -> list[dict[str, Any]]:
    """``acp-elicitation-result`` -> ``{"kind": "elicitation_result", ...}``.
    No timeline entry: the frontend places it next to the card with the
    same ``elicitationId`` (answered / expired)."""
    data = d.get("data") if isinstance(d.get("data"), dict) else {}
    elicitation_id = data.get("elicitationId")
    status = data.get("status")
    if not isinstance(elicitation_id, str) or status not in _ELICITATION_STATUSES:
        return []
    if not d.get("id") or not d.get("timestamp"):
        return []
    answer = data.get("content") if isinstance(data.get("content"), dict) else None
    reason = data.get("reason")
    return [
        {
            "kind": "elicitation_result",
            "uuid": d["id"],
            "ts": d["timestamp"],
            "elicitationId": elicitation_id,
            "status": status,
            "content": answer,
            **({"reason": values.name(reason)} if isinstance(reason, str) and reason else {}),
        }
    ]


def _mode_event(d: dict[str, Any]) -> list[dict[str, Any]]:
    """``acp-mode`` -> ``{"kind": "mode", "modeId"}`` — the mode chip in the
    composer follows the newest one (quietly, no card)."""
    data = d.get("data") if isinstance(d.get("data"), dict) else {}
    mode_id = data.get("modeId")
    if not isinstance(mode_id, str) or not mode_id or not d.get("id") or not d.get("timestamp"):
        return []
    return [{"kind": "mode", "uuid": d["id"], "ts": d["timestamp"], "modeId": mode_id[:64]}]


#: (model, reported, runtime) triples already logged — the drift warning
#: fires once per distinct disagreement and backend process, not once per
#: usage line (a history page re-parses the whole session on every load).
_WINDOW_DRIFT_LOGGED: set[tuple[str, int, int]] = set()
_WINDOW_DRIFT_LOG_CAP = 256


def _log_window_drift(model: Any, reported: int, runtime_window: int) -> None:
    key = (str(model), int(reported), int(runtime_window))
    if key in _WINDOW_DRIFT_LOGGED:
        return
    if len(_WINDOW_DRIFT_LOGGED) >= _WINDOW_DRIFT_LOG_CAP:
        _WINDOW_DRIFT_LOGGED.clear()
    _WINDOW_DRIFT_LOGGED.add(key)
    logger.warning(
        "omp_chat: context window drift for model %r — harness reports %s, "
        "bound runtime says %s; showing the runtime value (the harness config "
        "is stale: check MC_CONTEXT_WINDOW / its model config)",
        model,
        reported,
        runtime_window,
    )


def new_parser(
    session_path: Path | None = None, *, runtime_window: int | None = None
) -> OmpLineParser:
    """Fresh parser, optionally preloaded with the state of the lines
    already written.

    The live tailer sets its read offset to the END OF THE FILE (otherwise
    the whole history would run through once more as "live" on connect). So
    it never sees the ``thinking_level_change`` line that sits at the START
    of the session — and every live ``usage`` event would carry
    ``effort: null``, while the history page returns ``"high"`` for the same
    session. In the composer the effort chip would then flip from "high" to
    "auto" in the middle of the conversation (seen live 2026-08-19). So the
    last recorded level is read back from the file once here.

    Fail-silent: a missing or unreadable file simply lets the parser start
    without a preset.

    ``runtime_window``: the context window of the bound runtime (see
    ``OmpLineParser._effective_window``). Handed in by the reader with DB
    access (``transcript_adapters.bind_runtime_window``) — the parser itself
    never asks the DB.
    """
    parser = OmpLineParser(runtime_window=runtime_window)
    if session_path is not None:
        parser.seed_from(session_path)
    return parser


def peek_entry_id(line: str) -> str | None:
    """Best attempt to read the stable entry ID (``id``) — the dedup key of
    the live path. Never raises."""
    try:
        d = json.loads(line)
    except (json.JSONDecodeError, ValueError):
        return None
    if not isinstance(d, dict):
        return None
    entry_id = d.get("id")
    return entry_id if isinstance(entry_id, str) else None


def stamp_usage(ev: dict[str, Any], session_path: Path) -> None:
    """No status-line channel in omp — deliberately a no-op.

    Claude Code mirrors its own context-window bookkeeping into a file
    (``statusline-state/<session>.json``); omp does not. Instead of
    inventing a number, ``usedPct``/``source`` simply stay empty and the UI
    falls back to its own estimate.
    """
    return None


# ── Turn end from the transcript ────────────────────────────────────────────

#: Only these ``stopReason`` values end a turn. ``toolUse`` and ``length``
#: mean "the agent carries on" (tool run or auto-compaction) — the same
#: mapping that ``bridge.py`` has used since ADR-049, verified against omp
#: v16.2.13.
_TERMINAL_STOP_REASONS = frozenset({"stop", "error", "aborted"})

_TURN_END_TAIL_BYTES = 262_144
_TURN_END_SCAN_LINES = 50


def transcript_suggests_turn_ended(path: Path) -> bool:
    """``True`` if the last substantive line shows a finished turn.

    Counterpart to ``ChatTailerManager._transcript_suggests_turn_ended`` for
    Claude Code, but more precise: omp writes ``message.stopReason`` on every
    assistant turn, so nothing has to be guessed from the block list.

    Purpose: a fresh mtime alone does not mean "working" — right after the
    turn it comes from the final answer itself. Without this probe the status
    line keeps spinning for seconds after the turn ended.

    Synchronous and cheap (one tail read); the caller wraps it in
    ``asyncio.to_thread``. Fail-silent -> ``False`` (then the pure mtime
    behaviour applies, conservatively).
    """
    try:
        st = os.lstat(path)
        if not stat.S_ISREG(st.st_mode):
            return False
        size = st.st_size
        with open_below(path.parent, path) as f:
            f.seek(max(0, size - _TURN_END_TAIL_BYTES))
            tail = f.read()
        lines = [ln for ln in tail.split(b"\n") if ln.strip()]
        if not lines:
            return False
        for raw in list(reversed(lines))[:_TURN_END_SCAN_LINES]:
            try:
                entry = json.loads(raw.decode("utf-8", errors="replace"))
            except Exception:
                # The first line can be a truncated remainder of the chunk
                # boundary — then stop conservatively instead of guessing.
                return False
            if not isinstance(entry, dict) or entry.get("type") != "message":
                continue
            message = entry.get("message")
            if not isinstance(message, dict):
                return False
            role = message.get("role")
            if role != "assistant":
                # user / toolResult / fileMention: the turn is still running.
                return False
            return message.get("stopReason") in _TERMINAL_STOP_REASONS
        return False
    except Exception:
        return False


# ── Pane probe (pure) ───────────────────────────────────────────────────────

#: The abort marker of omp's work line. The text before it CHANGES
#: ("Working…", "Reading hostname file" — both recorded live on 2026-08-19),
#: this marker does not. It is thus omp's counterpart to Claude Code's
#: ``esc to interrupt``.
_WORKING_MARKER = "⟦esc⟧"

#: Lower frame line of the input field. Identical to
#: ``bridge.py:_COMPOSER_BOTTOM_PREFIX`` — the rule there has run in
#: production since 2026-07-12 and decides there on send success.
_COMPOSER_BOTTOM_PREFIX = "╰─"
#: Right end of the same line — real up to omp 18.1.x: ``╰─ <draft> … ─╯``
#: (18.10.1 no longer draws a right border, the line ends after the text).
_COMPOSER_BOTTOM_SUFFIX = "─╯"
#: Placeholder hint in the EMPTY input field (omp 18.x, verified live on
#: 18.10.1, not yet present in 18.1.10): right-aligned
#: ``<key> to change thinking effort`` (fresh session) or
#: ``<key> to see N running agents`` — source omp
#: ``packages/tui/src/prompt/composer-hints.ts``. ``capture-pane -p`` loses
#: the dimmed rendering; without this rule it reads like a draft and a
#: freshly started TUI would stand on ``working`` forever.
#: Right-aligned = at least two spaces before the key; the key label may
#: itself contain a space ("Left Left"). The same rule is in
#: ``docker/omp-bridge/bridge.py`` (``_COMPOSER_HINT_RE``).
_COMPOSER_HINT_RE = re.compile(
    r"^\s{2,}\S+(?: \S+)? to (?:change thinking effort|see \d+ running agents?)\s*$"
)


def _composer_draft(composer_line: str) -> str:
    """Peels the draft text out of the lower frame line.

    Only the PREFIX and SUFFIX are removed, not a character set: a
    ``strip("╰╯─│╭╮ ")`` also eats the same glyphs from the middle of the
    draft. A draft consisting only of such characters would thereby shrink to
    ``""`` — the agent would have a queued, not submitted message and be
    reported as ``idle``.
    """
    line = composer_line.strip()
    line = line.removeprefix(_COMPOSER_BOTTOM_PREFIX)
    if _COMPOSER_HINT_RE.match(line):
        return ""  # only the placeholder of the empty field, not a draft
    line = line.removesuffix(_COMPOSER_BOTTOM_SUFFIX)
    return line.strip()


_PANE_TAIL_LINES = 40


# ── Thinking level from the status line ────────────────────────────────────
#
# omp has no ``/thinking`` command in the TUI (verified live on an agent's
# omp pane, omp v16.4.6, 2026-09-02: the text went to the model as a normal
# message). The level is rotated in a ring with Shift+Tab and is shown in the
# status line above the input field:
#   ``╭── π  > ⬢ MC model · ◒ high > 📁 /workspace > ◫ 5.9%/500K ⟲ ▶…``
# Observed displays: ``⟳ auto``, ``○ min``, ``◔ low``, ``◑ med``,
# ``◒ high``, ``◕ xhigh``; ``off`` has NO suffix (``⬢ MC model >``).
# The glyph before the word is deliberately not evaluated — only the word.
_STATUS_LINE_MODEL_MARKER = "⬢"
_STATUS_LINE_THINKING_RE = re.compile(r"⬢\s*[^>·\n]*?(?:\s·\s\S+\s+(\w+))?\s*>")
_STATUS_LINE_LEVEL_ALIASES = {"min": "minimal", "med": "medium"}


def status_line_thinking_level(pane_text: str | None) -> str | None:
    """The current thinking level (omp's effort counterpart) from the status
    line — ``"off"`` without a suffix, ``None`` if there is no status line in
    the pane at all (TUI still booting). Reads the LAST status line: the pane
    can still show old ones from the scrollback above the current one."""
    if not pane_text:
        return None
    level: str | None = None
    for line in pane_text.splitlines():
        if _STATUS_LINE_MODEL_MARKER not in line or not line.lstrip().startswith("╭"):
            continue
        m = _STATUS_LINE_THINKING_RE.search(line)
        if m is None:
            continue
        word = m.group(1)
        level = "off" if word is None else _STATUS_LINE_LEVEL_ALIASES.get(word, word)
    return level


def parse_pane_state(pane_text: str, transcript_active: bool) -> dict[str, Any]:
    """Classifies a captured omp pane.

    Order (first rule wins), on the last ``_PANE_TAIL_LINES`` lines:

    1. Work line (``⟦esc⟧``) anywhere in the excerpt -> ``working``.
    2. Lower frame line of the input field found -> the TUI is there and
       accepts input. With draft text in it OR while the transcript is
       growing -> ``working`` (the turn is still running or a queued message
       is waiting), otherwise ``idle``.
    3. Otherwise -> ``unknown``.

    ``permission_prompt`` is NEVER returned by this adapter, and that is
    intentional: the fleet runs omp with ``--approval-mode yolo`` (checked
    live in ``ps``), so there are no approval dialogs, and for any other
    selection interface there is not a single recorded observation. An
    invented prompt card would be worse than none — ``prompt`` stays
    ``None``.

    ``unknown`` is a full state: a booting TUI, a respawned tmux window or a
    crashed CLI all look like this, and "status unclear" is more honest than
    a guessed display.
    """
    lines = pane_text.splitlines()[-_PANE_TAIL_LINES:]

    for line in lines:
        if _WORKING_MARKER in line:
            return {"status": "working", "prompt": None}

    composer_line: str | None = None
    for line in lines:
        if line.strip().startswith(_COMPOSER_BOTTOM_PREFIX):
            composer_line = line

    if composer_line is None:
        return {"status": "unknown", "prompt": None}

    draft = _composer_draft(composer_line)
    if draft or transcript_active:
        return {"status": "working", "prompt": None}
    return {"status": "idle", "prompt": None}
