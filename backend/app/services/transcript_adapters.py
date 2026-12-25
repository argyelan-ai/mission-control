"""Adapter registry of the sessions chat view — which harness is read,
parsed and observed how.

The chat core (SSE stream, tailer, history page, frontend reducer) is
generic; per CLI it needs four building blocks (session resolution, parser,
input, state probe). Until now the Claude Code adapter in
``transcript_chat.py`` was the only implementation and was therefore
implicitly hard-wired — in three places even in a way that silently gave a
non-Claude agent wrong answers:

  * ``transcript_chat.resolve_transcript_dir`` gave EVERY ``cli-bridge`` agent
    the Claude directory. The omp agent (omp) thus landed on its OLD Claude
    transcripts from before the omp switch — the chat showed a session that
    no longer exists.
  * ``pane_state.process_alive`` looks for ``pgrep -x claude``. With omp that
    finds nothing, and rc=1 means "provably gone" -> the session counted as
    ``ended`` although the TUI was running.
  * ``pane_state.parse_pane_state`` only knows Claude glyphs; the omp TUI fell
    back to ``unknown``, and ``agent_chat_input`` had to switch its readiness
    gate off entirely for foreign harnesses.

This module makes the choice explicit. ``adapter_for(agent)`` always returns
an adapter — the Claude adapter is the default, so every existing call site
keeps running unchanged. A new harness is added by supplying a module with
the same function names and registering it here; the core stays untouched.

The adapter modules are imported DELIBERATELY only inside ``adapter_for`` and
not at module level: ``transcript_chat`` itself imports this module (for the
tailer), so a module-level import would create an import cycle.
"""
from __future__ import annotations

import dataclasses
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, NamedTuple

#: Harness value that leads to the Claude Code adapter. Anything unknown
#: (``None``, legacy records without a harness) falls back here too — that was
#: the behaviour before this registry and stays so.
CLAUDE = "claude"
OPENCLAUDE = "openclaude"
OMP = "omp"
#: Host-Harness, dessen ACP-Chat-Daemon dasselbe omp-Transkriptformat
#: schreibt (docs/specs/chat-over-acp.md) — er teilt sich daher den
#: omp-Adapter, statt ein zweites Format zu lernen.
HERMES = "hermes"


def _no_subagent_runs(_session_path: Path) -> list[dict[str, Any]]:
    """The default for every harness without its own subagent layout."""
    return []


def _no_session_cwd(_session_path: Path) -> str | None:
    """The default for a harness that records no working directory."""
    return None


class TaskFile(NamedTuple):
    """One session file of a task, as discovery found it.

    ``identity`` is the ``(st_dev, st_ino)`` of the ``lstat`` taken AT
    DISCOVERY. A reader opens the file later (another request, another
    thread) and must compare the opened file's ``fstat`` with THIS pair,
    never with a fresh ``lstat``: a fresh one runs after a possible swap of
    a parent folder too and simply agrees with whatever sits there now
    (spec A S3; review finding on PR #751, ``heads/transcript._open_verified``).
    An append-only file keeps its inode while it grows."""

    path: Path
    identity: tuple[int, int]


@dataclass(frozen=True)
class TranscriptAdapter:
    """The harness-specific half of the chat view.

    Every field has exactly the signature of the Claude implementation in
    ``transcript_chat``/``pane_state`` — the core calls them without knowing
    which CLI is behind them.
    """

    #: Harness key under which this adapter is registered.
    name: str

    #: Agent -> directory with the transcripts (``None`` = none).
    resolve_transcript_dir: Callable[[Any], Path | None]

    #: Directory -> ``(path, meta)`` of the active session (``None`` = none).
    find_active_session: Callable[[Path], tuple[Path, dict[str, Any]] | None]

    #: Path of ONE session -> the directory over which ``find_active_session``
    #: has to run for the rollover scan. For Claude Code that is simply the
    #: file's folder; for omp the session sits one level deep in a per-cwd
    #: folder, so the scan has to run above it — otherwise a rollover into a
    #: DIFFERENT working directory would never happen. Deliberately derived
    #: from the PATH and not from the agent: this keeps the resolution tied to
    #: the file actually being tailed.
    session_scan_root: Callable[[Path], Path]

    #: Privacy gate, fail-closed: may THIS agent show THIS path?
    transcript_allowed: Callable[[Any, Path], bool]

    #: Factory for a line parser. A factory instead of a function, because an
    #: adapter may need state across the lines of a session (omp logs the
    #: effort level in a SEPARATE line, not on the turn). Every read gets a
    #: fresh instance; a session change gets a new one.
    #:
    #: The optional argument is the path of the session about to be read. A
    #: stateful parser loads its initial state from it — needed for the live
    #: tailer, which joins at the END of the file and would otherwise never
    #: see the state lines from the start of the session.
    new_parser: Callable[..., Callable[[str, dict[str, int] | None], list[dict[str, Any]]]]

    #: Raw line -> stable entry ID for the live path's dedup set.
    peek_entry_id: Callable[[str], str | None]

    #: Refines a ``usage`` event with the CLI's own context accounting, if the
    #: CLI writes such a thing. Otherwise has no effect.
    stamp_usage: Callable[[dict[str, Any], Path], None]

    #: Transcript path -> "the last turn is finished".
    transcript_suggests_turn_ended: Callable[[Path], bool]

    #: Pane text + "transcript is growing right now" -> state dict.
    parse_pane_state: Callable[[str, bool], dict[str, Any]]

    #: Process name in the container for ``pane_state.process_alive``.
    process_name: str

    #: Session path -> the subagent runs of this session (profile cards).
    #:
    #: WITH a default, and the default is the empty list: only Claude Code
    #: and its fork openclaude write subagent files. omp provably has no
    #: sidechains (``omp_chat``: ``sidechain=False`` everywhere), kimi has no
    #: adapter of its own at all. A required field would force both into a
    #: dummy — the empty default says the same thing more honestly. Must be
    #: the last field: Python requires fields with a default after all those
    #: without.
    subagent_runs: Callable[[Path], list[dict[str, Any]]] = _no_subagent_runs

    #: Terminal line that indicates a FRESH session without a file (omp:
    #: ``New session started``). omp creates no file on ``/new``, the old one
    #: stays the newest on disk — only the terminal knows about the switch.
    #: The tailer counts the marker in the pane; an INCREASE sets
    #: ``fresh_session.mark``. ``None`` = the CLI writes the switch into the
    #: transcript itself (Claude Code: ``/clear`` opens a new file).
    fresh_session_pane_marker: str | None = None

    #: Path of the ACTIVE session -> this harness's preview channel file
    #: (``None`` = the harness has no preview channel of its own).
    #:
    #: The omp-bridge ACP driver writes its volatile preview snapshots
    #: (follow-up PR to #471) into a sibling file of the session — NOT into
    #: the transcript JSONL. The tailer reads them through this field and
    #: broadcasts every line as a volatile ``preview`` event. Claude Code does
    #: not write previews to disk (there the channel lives in the pane
    #: stream), hence the ``None`` default — a real ``None``, no dummy lambda:
    #: the tailer gates on ``is not None`` (review #473 N3), a lambda would
    #: always be "not None" and the `to_thread` hop would run empty on every
    #: tick for adapters without a channel of their own.
    preview_channel: Callable[[Path], Path | None] | None = None

    #: Session file -> the working directory the CLI recorded for it (its own
    #: path, a container path for Docker agents), or ``None`` when the
    #: harness records none.
    #:
    #: The chat's diff panel needs it: what "just happened in the chat"
    #: happens where the SESSION works, not in the last task's workspace —
    #: operator finding 04.10.2026, the panel showed a months-old commit from
    #: a finished task while the chat had just committed elsewhere. Default
    #: ``None`` so a harness without this knowledge simply keeps the older
    #: fallbacks (running task, most recently used repo).
    session_cwd: Callable[[Path], str | None] = _no_session_cwd

    #: Session file -> the stable ID of the LOGICAL session it carries — for
    #: the rollover comparison in the tailer (``transcript_chat.
    #: ChatTailerManager``'s ``_is_genuine_rollover``), which would otherwise
    #: treat EVERY path change as a new session.
    #:
    #: Default: the full file stem (matches Claude Code, where the stem itself
    #: is the session UUID — ``_claude_adapter`` therefore never sets this
    #: field explicitly, the default there is exactly the old path-equality
    #: check).
    #:
    #: omp (``_omp_adapter``) overrides it: under ``OMP_DRIVER=acp`` TWO
    #: independent processes write — the native omp CLI and the ACP bridge sink
    #: (``docker/omp-bridge/acp_chat_events.ChatEventSink``, whose own
    #: docstring says "the same shape omp writes" — deliberately the same
    #: schema) — each its own file for the SAME session in the same folder;
    #: both carry the same session UUID in the file name, only with a
    #: timestamp prefix of differing precision. Both keep growing independently
    #: over the whole turn, so "the newest file" can flip back and forth
    #: between them every second WITHOUT the session ever changing — operator
    #: finding 04.10.2026: the context ring in the composer blinked away
    #: several times during a running turn and came back, because every flip
    #: triggered a real (but wrong) ``session_changed`` on the SSE stream (which
    #: deliberately clears the history in the frontend reducer — right for a
    #: REAL rollover like ``/clear``, wrong here). With this field the tailer
    #: compares the embedded UUID instead of the path: the same UUID in a
    #: sibling file is not a new session.
    session_id_for: Callable[[Path], str] = lambda path: path.stem

    #: ``(new, current) -> bool``: within ONE session, should the tailer move
    #: from ``current`` to the sibling file ``new``? omp under ACP: yes when
    #: ``new`` is the bridge sink's file (it alone carries MC's question
    #: cards and error lines) and ``current`` is not — one-way, so it cannot
    #: flip-flop. Default: never (one file per session).
    preferred_sibling: Callable[[Path, Path], bool] = lambda new, current: False

    #: Glob (relative to a head run folder, forward slashes) that finds this
    #: harness's TOP-LEVEL transcript file(s) among `scripts/head/mc-head`'s
    #: run layout (docs/specs/head-launcher.md §6.1) — ``None`` for a harness
    #: without a head reader yet.
    #:
    #: Deliberately ONE level shallower than the token harvester's own glob
    #: (``token_harvester._HEAD_TRANSCRIPT_GLOBS``, which also wants
    #: subagent files for usage accounting): Claude Code's subagent
    #: transcripts live two levels under ``claude-config/projects/<dir>/``
    #: (``<session>/subagents/agent-*.jsonl``), so ``projects/*/*.jsonl``
    #: already excludes them without special-casing the name. The head chat
    #: view shows exactly the one conversation the operator started — never
    #: a subagent's.
    head_transcript_glob: str | None = None

    #: ``(transcript_dir, task_id, since_epoch) -> Path | None``: the session
    #: file a task runs in when that is NOT the chat session — or ``None``
    #: for a harness whose tasks run inside the chat itself (Claude Code: the
    #: chat already shows the task's work). Read by the chat's task block
    #: (``task_activity``, operator finding 20.10.2026: since #898 the chat
    #: showed nothing of a running ACP task).
    find_task_session: Callable[[Path, str, float | None], Path | None] | None = None

    #: ``(transcript_dir, task_id, since_epoch) -> [TaskFile, ...]``: EVERY
    #: session file of a task (one per attempt), oldest first, each with the
    #: identity its discovery saw — or ``None`` for a harness whose tasks
    #: run inside the chat. Read by the chat's task steps
    #: (``chat_task_steps``, spec A): a task's whole work, across all its
    #: attempts, at its time in the chat.
    find_task_sessions: Callable[[Path, str, float | None], list[TaskFile]] | None = None

    #: Does this harness run tasks in sessions of their own RIGHT NOW? Asked
    #: at call time (omp: only when the chat runs over ACP — under the
    #: native driver the task IS the chat). Hermes never does: over ACP its
    #: bridge hands the task to the chat daemon, natively the task is the
    #: chat too.
    tasks_in_own_session: Callable[[], bool] = lambda: False

    #: The chat journals below a transcript folder (ADR-117 §6), for a harness
    #: whose adapter writes them. ``None``: this harness has none, and the
    #: chat core leaves its chats to the writers there are.
    journal_files: Callable[[Path], list[Path]] | None = None
    #: The journal of ONE native session under a transcript folder, found by
    #: its name (no listing of all journals); ``None`` when there is none.
    journal_file: Callable[[Path, str], Path | None] | None = None

    #: For the comparison before the switch (``chat_compare``), and gone with
    #: it: what the harness ITSELF wrote about a session, read by code that no
    #: record uses, and where today's surfaces take a chat's state from.
    own_record: Callable[[Path, str], list[dict[str, Any]] | None] | None = None
    todays_state: Callable[[Path, str | None], dict[str, Any] | None] | None = None

    #: ADR-110 §7 (lock 5): the place's ``agents.sealed``, copied VERBATIM
    #: by ``adapter_for`` (``True`` / ``False``, or ``None`` when the object
    #: it got carries no such field). ``adapter_for`` stays lenient — it
    #: always returns an adapter; the emit points are strict: the parser
    #: wrapper (``with_seal``) and ``PreviewChannelTail.poll`` raise
    #: ``SealStateUnknown`` unless this is a real ``bool``.
    sealed: bool | None = None


def _claude_adapter(
    name: str = CLAUDE, process_name: str = "claude"
) -> TranscriptAdapter:
    """The Claude Code adapter — and at the same time the one for openclaude.

    openclaude is a fork of Claude Code: transcript format, pane markers and
    readiness detection are provably the same (checked against the real pane,
    read only). The only difference is what the process in the container is
    CALLED — ``pgrep -x`` compares exactly, and a session running as
    ``openclaude`` would be "provably ended" when searched as ``claude``. So:
    one factory with two registrations instead of a copy; if the format ever
    diverges, this is the place for it.
    """
    from app.services import pane_state, transcript_chat

    return TranscriptAdapter(
        name=name,
        resolve_transcript_dir=transcript_chat.resolve_transcript_dir,
        find_active_session=transcript_chat.find_active_session,
        session_scan_root=lambda session_path: session_path.parent,
        transcript_allowed=transcript_chat.transcript_allowed,
        session_cwd=transcript_chat.session_cwd,
        # Claude Code's parser is stateless — the factory simply returns it
        # itself; the path does not matter to it.
        new_parser=lambda session_path=None: transcript_chat.parse_transcript_line,
        peek_entry_id=transcript_chat._peek_uuid,
        stamp_usage=lambda ev, session_path: transcript_chat._stamp_usage_source(
            ev, transcript_chat._claude_config_root(session_path), session_path.stem
        ),
        transcript_suggests_turn_ended=(
            transcript_chat.ChatTailerManager._transcript_suggests_turn_ended
        ),
        parse_pane_state=pane_state.parse_pane_state,
        process_name=process_name,
        subagent_runs=transcript_chat.subagent_runs,
        head_transcript_glob="claude-config/projects/*/*.jsonl",
    )


def _omp_adapter(harness: str = OMP) -> TranscriptAdapter:
    """Read omp transcripts — for omp itself and for Hermes.

    ``harness`` only selects WHICH driver switch applies: the chat follows
    the ACP daemon's pointer only if this harness's chat really runs over
    ACP (``omp_chat.chat_runs_over_acp``, read at call time —
    ``omp_chat.find_active_session`` asks the omp driver itself). The adapter
    name stays ``omp`` — reader and format are the same."""
    from app.services import omp_chat, omp_own_record

    find_active_session = omp_chat.find_active_session
    if harness != OMP:

        def find_active_session(tdir: Path):
            return omp_chat.find_active_session(
                tdir, acp_chat=omp_chat.chat_runs_over_acp(harness)
            )

    return TranscriptAdapter(
        name=OMP,
        resolve_transcript_dir=omp_chat.resolve_transcript_dir,
        find_active_session=find_active_session,
        fresh_session_pane_marker=omp_chat.FRESH_SESSION_MARKER,
        preview_channel=omp_chat.preview_channel,
        session_scan_root=omp_chat.session_scan_root,
        transcript_allowed=omp_chat.transcript_allowed,
        session_cwd=omp_chat.session_cwd,
        new_parser=omp_chat.new_parser,
        peek_entry_id=omp_chat.peek_entry_id,
        stamp_usage=omp_chat.stamp_usage,
        transcript_suggests_turn_ended=omp_chat.transcript_suggests_turn_ended,
        parse_pane_state=omp_chat.parse_pane_state,
        process_name=omp_chat.PROCESS_NAME,
        session_id_for=omp_chat.session_id_for,
        preferred_sibling=omp_chat.prefers_sibling,
        head_transcript_glob="omp-sessions/*.jsonl",
        # Only the omp bridge runs a task in a session of its OWN (its own
        # ACP client beside the chat daemon). The hermes-bridge hands an ACP
        # task to the chat daemon itself (``deliver_prompt`` ->
        # ``daemon.prompt``): the chat shows the work, a task block would be
        # an empty box (review R1, 20.10.2026).
        find_task_session=omp_chat.find_task_session if harness == OMP else None,
        find_task_sessions=omp_chat.find_task_sessions if harness == OMP else None,
        tasks_in_own_session=(
            (lambda: omp_chat.chat_runs_over_acp(harness)) if harness == OMP else (lambda: False)
        ),
        journal_files=omp_chat.journal_files,
        journal_file=omp_chat.journal_file,
        own_record=omp_own_record.own_record,
        todays_state=omp_own_record.todays_state,
    )


_BUILDERS: dict[str, Callable[[], TranscriptAdapter]] = {
    CLAUDE: _claude_adapter,
    OPENCLAUDE: lambda: _claude_adapter(OPENCLAUDE, process_name=OPENCLAUDE),
    OMP: _omp_adapter,
    # Hermes reads with the omp adapter: its chat daemon writes the same
    # transcripts in the same folder layout (``omp_chat.resolve_transcript_dir``
    # explicitly allows host+hermes). Without this entry that branch would be
    # dead code — the history endpoint always asks via ``adapter_for``, and
    # an unknown harness gets the Claude adapter.
    HERMES: lambda: _omp_adapter(HERMES),
}

#: Harnesses with their own pane probe — and thus those for which a readiness
#: gate before sending can say anything at all.
#:
#: Derived from the registry, not maintained by hand: whoever adds an adapter
#: thereby has a probe, and the gate applies immediately. A second,
#: hand-kept list was exactly the error this consolidation cleaned up — it
#: would have silently drifted apart at the next harness, and an agent would
#: have received messages unchecked into a possibly still-booting TUI without
#: any test turning red.
PANE_PROBED_HARNESSES = frozenset(_BUILDERS)


def adapter_for(agent: Any | None) -> TranscriptAdapter:
    """The adapter for this agent — never ``None``.

    An unknown or missing harness gets the Claude adapter. This is
    deliberately NOT a privacy hole: the Claude adapter then decides itself
    (``resolve_transcript_dir`` / ``transcript_allowed``) whether this agent
    has a transcript at all. A foreign harness without an adapter of its own
    thus ends up in the same "nothing to show" state as before — Kimi is
    exactly this case today.
    """
    harness = getattr(agent, "harness", None)
    builder = _BUILDERS.get(harness or CLAUDE, _claude_adapter)
    # Emit point 1 of ADR-110 §7: every adapter's parser is wrapped, so the
    # history, the tailer's live frames, the record import and the follow
    # all carry neutralised text for a sealed place.
    return with_seal(builder(), getattr(agent, "sealed", None))


class _SealingParser:
    """A parser whose every event passes ``seal_event`` (strict). Other
    attributes (``set_runtime_window`` & co.) are the wrapped parser's."""

    def __init__(self, parser: Any, sealed: Any) -> None:
        self._parser = parser
        self._sealed = sealed

    def __call__(self, *args: Any, **kwargs: Any) -> list[dict[str, Any]]:
        from app.services.neutralise import seal_event

        # Strict on every call, also one that yields nothing: a missing
        # seal state is loud on every path, never a silent "not sealed".
        seal_event(self._sealed, None)
        events = self._parser(*args, **kwargs)
        if self._sealed is False or not events:
            return events
        return [seal_event(True, e) for e in events]

    def __getattr__(self, name: str) -> Any:
        return getattr(self._parser, name)


def with_seal(adapter: TranscriptAdapter, sealed: Any) -> TranscriptAdapter:
    """``adapter`` with ``sealed`` set and its parser wrapped (ADR-110 §7).

    Re-wraps from the RAW parser when ``adapter`` is already wrapped, so a
    second call replaces the seal state instead of stacking a second check
    (tests build an unsealed adapter from ``adapter_for(None)`` this way)."""
    base = getattr(adapter.new_parser, "_unsealed", adapter.new_parser)

    def new_parser(*args: Any, **kwargs: Any):
        return _SealingParser(base(*args, **kwargs), sealed)

    new_parser._unsealed = base  # type: ignore[attr-defined]
    return dataclasses.replace(adapter, new_parser=new_parser, sealed=sealed)


def bind_runtime_window(adapter: TranscriptAdapter, window: int | None) -> TranscriptAdapter:
    """``adapter`` whose parsers know the agent's runtime context window.

    The readers with DB access (agent_chat router, transcript tailer) resolve
    the window (``runtime_window.agent_runtime_window``) and bind it here, so
    the parsers stay pure — the same way ``observed_windows`` flows in from
    the caller. Duck-typed on the parser's ``set_runtime_window`` hook: the
    omp-format parser (omp + Hermes) has it, Claude Code's plain parse
    function does not and is returned untouched — its statusline knows the
    real window and a catalog value must never overrule that.

    ``window`` falsy -> the adapter itself (cloud / unbound agents unchanged).
    """
    if not window:
        return adapter
    base = adapter.new_parser

    def new_parser(*args: Any, **kwargs: Any):
        parser = base(*args, **kwargs)
        setter = getattr(parser, "set_runtime_window", None)
        if callable(setter):
            setter(window)
        return parser

    return dataclasses.replace(adapter, new_parser=new_parser)


def adapter_for_harness(name: str | None) -> TranscriptAdapter | None:
    """The adapter for a head's ``spec["harness"]`` — or ``None``.

    ``adapter_for`` is duck-typed on an object's ``.harness`` attribute and
    falls back to the Claude adapter for anything unknown: right for an
    agent (an unknown/missing harness still has a Claude Code process
    behind it), wrong for a head. A head's harness is an exact string from
    ``spec.json`` (docs/specs/head-launcher.md §6.1) — passing that string
    itself to ``adapter_for`` would read its OWN ``.harness`` *attribute*
    (strings have none), silently resolve to the Claude builder, and read a
    head that never ran Claude Code through the Claude parser. That is
    exactly the trap `anhang.md` section B calls out (0 events, no error).

    So this function takes the plain string directly and is strict in the
    other direction instead: a harness with no registered adapter, or whose
    adapter has no ``head_transcript_glob`` (no head reader built for it
    yet, e.g. a future harness that is chat-adapter-only), gets ``None`` —
    never a silent Claude fallback. Callers (``services/heads/transcript.py``)
    turn that into ``reason="no_reader"``.
    """
    if not isinstance(name, str) or not name:
        return None
    builder = _BUILDERS.get(name)
    if builder is None:
        return None
    adapter = builder()
    return adapter if adapter.head_transcript_glob else None
