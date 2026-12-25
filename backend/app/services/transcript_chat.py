"""Transcript chat parser — normalizes Claude Code JSONL lines into chat events.

Pure functions only (no I/O, no DB, no framework deps) — consumed by A3/A4 to
build the per-session chat view and mirrored in the frontend's chatTypes.ts.

Normalized event shapes (plain dicts, JSON-serializable):
  {"kind":"message","uuid":str,"ts":str,"role":"user"|"assistant","text":str,
   "model":str|None,"sidechain":bool}
  {"kind":"tool","uuid":str,"ts":str,"name":str,"title":str,"detail":dict,
   "toolUseId":str|None,"result":str|None,"status":"done"|"error",
   "stats":{"additions":int,"deletions":int}|None,"sidechain":bool,
   "diffs"?:[ToolDiff],"locations"?:[str],     (P1; see chat_diff.py)
   "images"?:[{"id":str,"mime":str,"width":int,"height":int,"bytes":int}],
                                              (P2; see chat_media.py)
   "helpers"?:[{"id":str|None,"name":str|None,"agent":str|None,
                "state":"working"|"done"|"failed","durationMs":int|None}]}
      — only on a call that started helpers (subagents), see clean_helpers
  {"kind":"notification","uuid":str,"ts":str,"taskId":str|None,
   "toolUseId":str|None,"status":str|None,"summary":str|None,
   "durationMs":int|None}  — a background job/helper reported back
  {"kind":"tool_output","uuid":None,"ts":str,"toolUseId":str,"text":str}
      — VOLATILE (P1): a running tool's output so far, from the ACP preview
        channel; replace-me per toolUseId, never in the history.
  {"kind":"thinking","uuid":str,"ts":str,"text":str,"sidechain":bool,
   "durationMs"?:int}  — durationMs only when the harness recorded it
   (omp bridge, 20.10.2026)
  {"kind":"command","uuid":str,"ts":str,"command":str,"result":str|None}
  {"kind":"todo","uuid":str,"ts":str,"source":str,
   "items":[{"content":str,"status":"pending"|"in_progress"|"completed",
             "priority"?:"high"|"medium"|"low"}]}   (see chat_todos.py)
  {"kind":"usage","uuid":str,"ts":str,"inputTokens":int,"outputTokens":int,
   "model":str|None,"effort":str|None,"contextWindow":int|None,
   "components":{"input":int,"cacheRead":int,"cacheCreation":int,"output":int},
   "sessionCost"?:{"amount":float,"currency":str}}   (P1, only when reported)

``inputTokens`` is deliberately the SUM of the three input-side fields
(``input`` + ``cacheRead`` + ``cacheCreation``); ``components`` carries the same
numbers unsummed for the context breakdown view. ``_stamp_usage_source``
replaces ``components`` with the CLI statusline's ``current_usage`` when that is
fresh — the transcript line describes one turn, the statusline describes the
whole live context window, so it is the better answer to "where did the window
go" whenever it exists.

`parse_transcript_line` also emits an internal ``_tool_result`` event for
``tool_result`` content blocks (type=="user" lines) — ``{"kind":"_tool_result",
"tool_use_id":str,"content":Any,"is_error":bool}``. ``read_history`` merges
these onto their matching ``tool`` event by ``tool_use_id`` == ``toolUseId``
(needed to disambiguate parallel tool calls within one assistant turn);
they never reach the frontend on their own.

A slash command the operator runs IN-SESSION (not typed as ordinary chat
text) writes THREE separate, chained user entries instead of one — a
``<local-command-caveat>`` boilerplate line, a
``<command-name>/<command-message>/<command-args>`` line, and a
``<local-command-stdout>``/``<local-command-stderr>`` line (real payload +
full detail: see ``_parse_local_command_wrapper``'s docstring). The caveat
is suppressed entirely (no event). The command line becomes a ``command``
event. The stdout/stderr line becomes an internal ``_command_result`` event
(``{"kind":"_command_result","parent_uuid":str|None,"content":str,
"is_error":bool}``) merged onto its ``command`` event by ``parentUuid`` ==
that event's own ``uuid`` — same pattern as ``_tool_result``, just keyed by
parent chain instead of a tool-call id; never reaches the frontend on its
own.

Claude Code marks its OWN injected turns — text addressed to the MODEL, not
to the operator — with ``"isMeta": true`` (operator finding 19.09.2026). The
caveat wrapper above is one such line, but it is not the only one: scheduled
prompts (``promptSource: "system"``), skill preambles and autonomous-loop
nudges carry the same marker with arbitrary wording. ``_parse_user_entry``
therefore drops any user entry whose ``isMeta`` is exactly ``true`` before
looking at its content at all — the vendor marks its own meta-lines, so no
wording-, language- or version-dependent pattern list is needed. Measured
over 161 real session files (60,689 lines): 156 lines carry the marker, and
over the 154 project transcripts ``read_history`` renders 25 of them as a
chat bubble — all 25 are exactly the events this gate removes, with no other
event kind losing a single entry. None of the 156 carries a ``tool_result``
block, so the gate cannot orphan a tool row. Only the explicit boolean counts
— an absent field (485 real text lines) and an explicit ``false`` keep
flowing.

``message.content`` has TWO shapes in real transcripts: the API's list-of-
blocks form, and a plain string — real interactively-typed user turns write
the latter (fix round 5, live-gate finding: string content silently produced
zero events, symptom "I don't see my own message"). Both ``_parse_user_entry``
and ``_parse_assistant_entry`` normalize a string ``content`` into a single
``{"type":"text","text":...}`` block up front so the rest of the block-loop
logic (slash-command rule included, for user entries) runs unchanged.
"""
from __future__ import annotations

import asyncio
import functools
import contextlib
import io
import json
import logging
import os
import re
import stat
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from app.config import settings
from app.services import fresh_session, sse
from app.services.chat_diff import diffs_from_claude_tool, stats_of
from app.services import chat_media
from app.services.chat_todos import todo_event_from_tool
from app.services.open_below import open_below
from app.services.harness_catalog import get_observed_model_windows, observe_model_window
from app.services.pane_preview import PanePreview
from app.services.acp_chat_transport import (
    headless_chat_kind,
    read_acp_turn_status,
    refine_status_by_model,
)
from app.services.pane_state import capture_pane, process_alive
from app.redis_client import RedisKeys
from app.services.token_harvester import (  # noqa: F401 — encode_cwd re-exported
    _host_home,
    _should_attribute_boss_path,
    encode_cwd,
    lead_checkout_path,
)

logger = logging.getLogger("mc.transcript_chat")

_DETAIL_TRUNCATE_LEN = 2000
_TITLE_MAX_LEN = 80

# Session-scan limits (find_active_session / transcript_allowed)
_LIVE_WINDOW_SECONDS = 60
_BOSS_SCAN_LINES = 20

# resolve_aliveness's transcript-age fallback (host/boss agents, or a docker
# agent whose process_alive check itself came back unknown): a transcript
# this recent is plausibly still an ongoing session, one this stale is not.
_ALIVENESS_IDLE_MAX_AGE_SECONDS = 12 * 3600  # 12 hours

# Host-runtime slugs that resolve to the Boss's own ~/.claude session dir —
# every other host agent (Hermes, Jarvis) has no transcript at all.
_BOSS_SLUGS = ("boss", "boss-host")

# Tools whose title is built from a file_path basename, prefixed "Read".
_FILE_PATH_READ_TOOLS = {"Read", "NotebookEdit"}

# Local-command wrapper tags — the TUI writes these as their OWN dedicated
# user entries (string content) when the operator runs a slash command
# in-session, chained via parentUuid: caveat -> command -> stdout/stderr.
# Real captured payload (Davinci, 2026-08-17, redacted of nothing — none of
# these three lines carry personal data):
#   {"type":"user","message":{"content":"<local-command-caveat>Caveat: The
#    messages below were generated by the user while running local commands.
#    DO NOT respond to these messages or otherwise consider them in your
#    response unless the user explicitly asks you to.</local-command-caveat>"},
#    "isMeta":true, "uuid":"25b3bd6f-..."}
#   {"type":"user","message":{"content":"<command-name>/effort</command-name>\n
#    <command-message>effort</command-message>\n
#    <command-args>low</command-args>"}, "uuid":"3e19b93b-...",
#    "parentUuid":"25b3bd6f-..."}
#   {"type":"user","message":{"content":"<local-command-stdout>Kept effort
#    level as auto</local-command-stdout>"}, "uuid":"6e488fb4-...",
#    "parentUuid":"3e19b93b-..."}
# Before this fix these all fell through to the generic text-block path and
# rendered as raw user chat bubbles (the caveat's own instruction text, the
# literal XML tags, the raw stdout) — an operator-visible bug.
_LOCAL_COMMAND_CAVEAT_RE = re.compile(
    r"^<local-command-caveat>.*</local-command-caveat>$", re.DOTALL
)
_COMMAND_WRAPPER_RE = re.compile(
    r"^<command-name>(?P<name>[^<]*)</command-name>\s*"
    r"<command-message>[^<]*</command-message>\s*"
    r"(?:<command-args>(?P<args>[^<]*)</command-args>\s*)?$",
    re.DOTALL,
)
_LOCAL_COMMAND_STDOUT_RE = re.compile(
    r"^<local-command-stdout>(?P<content>.*)</local-command-stdout>$", re.DOTALL
)
_LOCAL_COMMAND_STDERR_RE = re.compile(
    r"^<local-command-stderr>(?P<content>.*)</local-command-stderr>$", re.DOTALL
)


# Teammate message (operator finding 19.08.2026): when an agent starts
# subagents, Claude Code writes their replies into the transcript as ordinary
# USER turns. The chat therefore showed them as messages from the operator —
# including a long safety notice that is addressed to the MODEL and is
# identical in every such message.
#
# Deliberately NARROW: the text must carry the envelope FROM ITS START (an
# intro line before it is allowed, but not required). A real message that
# happens to talk about teammates must not silently disappear.
#
# Why the anchor hangs on the ENVELOPE and not on the intro line: counted live
# (19.08.2026, 610 real turns), 5 turns start directly with
# ``<teammate-message …>``, without any prose lead-in — they used to land as a
# right-aligned bubble the operator never typed. Besides, the prose is text
# from Claude Code itself and changes without notice.
_TEAMMATE_INTRO_RE = re.compile(r"^Another Claude session sent a message:[ \t]*\n?")
_TEAMMATE_OPEN_RE = re.compile(r"<teammate-message(?P<attrs>[^>]*)>")
_TEAMMATE_CLOSE_TAG = "</teammate-message>"
# Anchored on a word/character boundary: without the lead-in ``search`` found
# ``spoof`` first in ``from_teammate_id="spoof" teammate_id="real"`` and
# attributed the tile to the wrong sender.
_TEAMMATE_ID_RE = re.compile(r'(?:^|\s)teammate_id="(?P<id>[^"]*)"')


def _parse_teammate_message(
    text: str, msg_uuid: str, ts: str, sidechain: bool
) -> list[dict[str, Any]] | None:
    """Detects injected teammate messages and turns them into events
    with their own role — ONE PER ENVELOPE. ``None`` = no such message,
    the caller keeps treating the line normally.

    What is kept is what the operator wants to know: WHO wrote and WHAT.
    The boilerplate paragraph behind it is dropped — it is an instruction to
    the model, not conversation content, and identical in every message.

    Two details paid for dearly:

    * **One event per block.** Claude Code bundles several replies under ONE
      intro line — live 62 of 610 turns, peak 41 blocks. The earlier lazy
      ``(?P<payload>.*?)`` stopped at the first closing tag and replaced the
      whole turn with one event carrying only that first payload: everything
      after it was silently deleted.
    * **``find`` instead of backtracking.** The scan runs synchronously here
      on the asyncio loop (``ChatTailerManager._run``) and thus blocks all
      other tailers. A subagent report easily runs to hundreds of KB;
      measured, the lazy pattern cost 9.4 ms per line there, ``str.find`` plus
      slicing 0.02 ms."""
    pos = 0
    intro = _TEAMMATE_INTRO_RE.match(text)
    if intro is not None:
        pos = intro.end()
    # From here on the envelope MUST follow — only leading whitespace before
    # it. This keeps the detection narrow: whoever writes ABOUT the string
    # instead of using it as an envelope gets no tile.
    while pos < len(text) and text[pos].isspace():
        pos += 1

    events: list[dict[str, Any]] = []
    while True:
        open_m = _TEAMMATE_OPEN_RE.match(text, pos)
        if open_m is None:
            break
        attrs = open_m.group("attrs") or ""
        id_match = _TEAMMATE_ID_RE.search(attrs)
        if attrs.endswith("/"):
            # Self-closing: no content, but certainly not the operator.
            payload = ""
            pos = open_m.end()
        else:
            close = text.find(_TEAMMATE_CLOSE_TAG, open_m.end())
            if close == -1:
                # Truncated line. The envelope is there, so the rest belongs
                # to the teammate — better shown in full as a tile than
                # wrongly as a message from the operator.
                payload = text[open_m.end() :]
                pos = len(text)
            else:
                payload = text[open_m.end() : close]
                pos = close + len(_TEAMMATE_CLOSE_TAG)
        events.append(
            {
                "kind": "message",
                # Own, stable uuid per block: ``seen_uuids`` (dedup) and the
                # React key in the history would otherwise discard siblings
                # with the same uuid again. The first block keeps the line's
                # uuid, so everything that already references it still fits.
                "uuid": msg_uuid if not events else f"{msg_uuid}#tm{len(events)}",
                "ts": ts,
                "role": "teammate",
                "teammate": id_match.group("id") if id_match else None,
                # Origin for the chat motif: reply from a teammate;
                # there is no title here.
                "source": {"kind": "teammate", "title": None},
                "text": payload.strip(),
                "model": None,
                "sidechain": sidechain,
            }
        )
        while pos < len(text) and text[pos].isspace():
            pos += 1

    return events or None


def _parse_local_command_wrapper(
    text: str, msg_uuid: str, ts: str, parent_uuid: str | None
) -> list[dict[str, Any]] | None:
    """Recognizes the three local-command wrapper shapes in a string-content
    user entry. Returns ``None`` (not a wrapper — caller falls through to
    the normal text/slash-command handling) or the list of events this line
    produces:

    - caveat -> ``[]`` (suppressed entirely, no event at all — it's boilerplate
      instruction text for the model, not something an operator should see
      as a chat bubble).
    - command-name/message/args -> one ``command`` event (``command`` =
      ``"<name> <args>"``, or just ``<name>`` when there are no args),
      ``result`` defaulted to ``None`` pending a possible stdout/stderr merge.
    - stdout/stderr -> one internal ``_command_result`` event
      (``{"kind":"_command_result","parent_uuid":str|None,"content":str,
      "is_error":bool}``), matched onto its command event by ``parentUuid``
      == the command event's own ``uuid`` — same merge pattern as
      ``_tool_result`` onto ``tool`` events, just keyed by parent chain
      instead of a tool-call id, and never reaches the frontend on its own."""
    if _LOCAL_COMMAND_CAVEAT_RE.match(text):
        return []

    m = _COMMAND_WRAPPER_RE.match(text)
    if m is not None:
        name = m.group("name").strip()
        args = (m.group("args") or "").strip()
        command = f"{name} {args}" if args else name
        return [
            {
                "kind": "command",
                "uuid": msg_uuid,
                "ts": ts,
                "command": command,
                "result": None,
            }
        ]

    m = _LOCAL_COMMAND_STDOUT_RE.match(text)
    if m is not None:
        return [
            {
                "kind": "_command_result",
                "parent_uuid": parent_uuid,
                "content": m.group("content"),
                "is_error": False,
            }
        ]

    m = _LOCAL_COMMAND_STDERR_RE.match(text)
    if m is not None:
        return [
            {
                "kind": "_command_result",
                "parent_uuid": parent_uuid,
                "content": m.group("content"),
                "is_error": True,
            }
        ]

    return None


def resolve_context_window(
    model: str | None, observed: dict[str, int] | None = None
) -> int | None:
    """Resolves a model name to its context window size (tokens). Shared by
    both consumers of ``parse_transcript_line`` — ``read_history`` and the
    live tailer — since both funnel through this one call site in
    ``_parse_assistant_entry``.

    Matching order (harness-catalog round — the OBSERVED tier is new; the
    CURRENT-SESSION-statusline tier that outranks even this whole function
    is applied separately, AFTER parsing, by ``_stamp_usage_source``):
    1. ``observed`` (an EXACT match only) — a model->window map the caller
       fetched from ``harness_catalog.get_observed_model_windows()`` (every
       FRESH statusline-state read anywhere in the fleet feeds this Redis
       hash; ``None``/``{}`` here just skips this tier, keeping this
       function itself Redis-free and pure/synchronous — see
       ``harness_catalog``'s module docstring for why the dependency runs
       this direction and not the reverse) — but ONLY when it does not
       SHRINK a value we already curated in step 2 (see the floor note
       below). An observation that is merely absent from the static map,
       or genuinely larger than it, always wins outright.
    2. Exact match against a configured key in ``settings.context_windows``
       (the static, config-seeded fallback — demoted from primary to
       tertiary this round, not deleted: still what answers before any
       observation exists).
    3. The LONGEST configured key that is a prefix of ``model`` (handles
       dated/versioned model strings, e.g. a future
       "claude-sonnet-4-6-20261201" against the configured "claude-sonnet-4-6").
    4. ``model`` contains the literal substring ``"[1m]"`` (Anthropic's 1M-
       context beta suffix) -> 1,000,000.
    5. Otherwise ``None`` — an unknown model gets no number rather than a
       guessed one.

    STATIC-SEED-AS-FLOOR (Kontextanzeige-Transkript-Pfad round, 16.09.2026):
    a context window is not a pure function of the model NAME — it also
    depends on the reporting session's own account/beta entitlement (the
    1M-context beta is opt-in per API key, not universal). ``observed`` is
    shared FLEET-WIDE, keyed only by model name — one session on an account
    without the beta honestly reports 200,000 for "claude-opus-5", and
    without this floor that single observation would silently override the
    curated 1,000,000 for every OTHER agent on the same model name,
    including ones that genuinely have the full window. That is precisely
    how a correct static seed turns into a displayed 200,000/141%-clamped-
    to-100% for an agent whose own window is actually 1,000,000/28% full.
    So: a static entry is a FLOOR once curated — observed may raise it
    (larger, equally honest capability) but never lower it. Models with NO
    static entry are unaffected: any observed value is accepted as-is,
    same as before this round.
    """
    if not model:
        return None

    windows = settings.context_windows
    static_value = windows.get(model)
    if static_value is None:
        prefix_matches = [key for key in windows if model.startswith(key)]
        if prefix_matches:
            static_value = windows[max(prefix_matches, key=len)]

    if observed and model in observed:
        observed_value = observed[model]
        if static_value is None or observed_value > static_value:
            return observed_value
        return static_value

    if static_value is not None:
        return static_value

    if "[1m]" in model:
        return 1_000_000

    return None


def parse_transcript_line(
    line: str, observed_windows: dict[str, int] | None = None
) -> list[dict[str, Any]]:
    """One raw JSONL line -> 0..n normalized chat events. Never raises.

    ``observed_windows`` (harness-catalog round) is passed straight through
    to ``resolve_context_window`` for a ``usage`` event's ``contextWindow``
    estimate — see that function's docstring for the full precedence chain.
    Optional and ``None`` by default so this stays call-compatible with
    every existing caller; only ``read_history`` and the tailer, which have
    a fetched observed-map available, pass a real dict."""
    try:
        d = json.loads(line)
    except (json.JSONDecodeError, ValueError):
        logger.debug("transcript_chat: malformed JSON line, skipping")
        return []

    if not isinstance(d, dict):
        logger.debug("transcript_chat: line is not a JSON object, skipping")
        return []

    entry_type = d.get("type")
    try:
        if entry_type == "user":
            return _parse_user_entry(d)
        if entry_type == "assistant":
            return _parse_assistant_entry(d, observed_windows)
        if entry_type == "attachment":
            return _parse_attachment_entry(d)
    except Exception:
        logger.debug("transcript_chat: failed to parse %s entry", entry_type, exc_info=True)
        return []

    return []


def _parse_attachment_entry(d: dict[str, Any]) -> list[dict[str, Any]]:
    """A message sent DURING a running turn (steering) is not written by
    Claude Code as a ``user`` entry but as an ``attachment`` of type
    ``queued_command`` — the text is in ``attachment.prompt``. Seen live
    03.09.2026 (host 2.1.237, container 2.1.259): ``queue-operation enqueue``
    -> ``queue-operation remove`` (``absorbed_mid_turn``) -> this entry.
    Without this branch the message was missing from the chat, its local echo
    was never cleared and stood there after the turn as "Not confirmed",
    although the agent had long since answered it. If the queue is only
    drained AFTER the turn, the message arrives as a normal ``user`` entry —
    the branch here only applies to the mid-turn case."""
    att = d.get("attachment")
    if not isinstance(att, dict) or att.get("type") != "queued_command":
        return []
    prompt = att.get("prompt")
    if not isinstance(prompt, str) or not prompt:
        return []
    # Via the same path as a typed turn, so slash commands, teammate messages
    # and notifications are recognised identically.
    return _parse_user_entry(
        {
            "uuid": d.get("uuid"),
            "timestamp": d.get("timestamp"),
            "isSidechain": d.get("isSidechain", False),
            "message": {"role": "user", "content": prompt},
        }
    )


def _parse_user_entry(d: dict[str, Any]) -> list[dict[str, Any]]:
    # Harness meta line (operator finding 19.09.2026): Claude Code marks its
    # OWN insertions addressed to the model with ``isMeta: true`` — the caveat
    # wrapper, injected schedule jobs, skill preambles. They do not belong in
    # the conversation: the operator never typed them. Measured over 161 real
    # session files (60,689 lines): 156 lines carry the marker, of which 25
    # were previously shown as a bubble; not a single one carries a
    # ``tool_result``, so the gate cannot orphan a tool tile.
    #
    # Deliberately ONLY the explicit ``True``: a missing field must continue
    # (485 real text lines without the key), and a wrongly set ``False`` as
    # well. Narrowing to the marker replaces any wording list — those rot with
    # every Claude Code version and depend on language and phrasing.
    if d.get("isMeta") is True:
        return []

    msg_uuid = d.get("uuid")
    ts = d.get("timestamp")
    message = d.get("message")
    if not msg_uuid or not ts or not message:
        return []

    content = message.get("content")
    if isinstance(content, str):
        wrapper_events = _parse_local_command_wrapper(
            content, msg_uuid, ts, d.get("parentUuid")
        )
        if wrapper_events is not None:
            return wrapper_events
        # Real interactive user turns write ``message.content`` as a plain
        # string, not the list-of-blocks shape tool-driven turns use —
        # verified live (fix round 5): {"type":"user","message":{"content":
        # "..."}}. Normalize to the one-text-block shape so the existing
        # block loop below (slash-command rule included) handles it unchanged.
        content = [{"type": "text", "text": content}]
    if not isinstance(content, list):
        return []

    sidechain = bool(d.get("isSidechain", False))
    events: list[dict[str, Any]] = []

    for block in content:
        if not isinstance(block, dict):
            continue
        block_type = block.get("type")

        if block_type == "text":
            text = block.get("text")
            if text is None:
                continue
            notification_evs = _parse_task_notification(text, msg_uuid, ts)
            teammate_evs = (
                None if notification_evs is not None
                else _parse_teammate_message(text, msg_uuid, ts, sidechain)
            )
            if notification_evs is not None:
                events.extend(notification_evs)
            elif teammate_evs is not None:
                events.extend(teammate_evs)
            elif text.startswith("/") and "\n" not in text:
                events.append(
                    {
                        "kind": "command",
                        "uuid": msg_uuid,
                        "ts": ts,
                        "command": text,
                        "result": None,
                    }
                )
            else:
                events.append(
                    {
                        "kind": "message",
                        "uuid": msg_uuid,
                        "ts": ts,
                        "role": "user",
                        "text": text,
                        "model": None,
                        "sidechain": sidechain,
                    }
                )
        elif block_type == "tool_result":
            tool_result = {
                "kind": "_tool_result",
                "tool_use_id": block.get("tool_use_id"),
                "content": block.get("content"),
                "is_error": bool(block.get("is_error", False)),
            }
            # P2: a screenshot / image read arrives as base64 image blocks
            # INSIDE the result (live: Claude Code 2.1.273). They ride along
            # internally; ``_merge_tool_result`` stores them (chat_media) and
            # puts only a reference on the card — never the base64.
            result_content = block.get("content")
            if isinstance(result_content, list):
                images = [
                    b for b in result_content
                    if isinstance(b, dict) and b.get("type") == "image"
                ]
                if images:
                    tool_result["images"] = images
            events.append(tool_result)

    # ``toolUseResult`` belongs to the LINE, not to a block: only if it carries
    # exactly ONE result is it clear whom it describes.
    results = [ev for ev in events if ev["kind"] == "_tool_result"]
    if len(results) == 1:
        helpers = _claude_spawn_helpers(d.get("toolUseResult"), results[0]["is_error"])
        if helpers is not None:
            results[0]["helpers"] = helpers

    return events


def _parse_assistant_entry(
    d: dict[str, Any], observed_windows: dict[str, int] | None = None
) -> list[dict[str, Any]]:
    msg_uuid = d.get("uuid")
    ts = d.get("timestamp")
    message = d.get("message")
    if not msg_uuid or not ts or not message:
        return []

    content = message.get("content")
    if isinstance(content, str):
        # Assistant entries are API-shaped (block arrays) in every real
        # transcript observed so far — but the user-entry string-content
        # discovery (fix round 5, see above) means the format isn't as
        # rigid as assumed. Tolerate it defensively the same way rather
        # than silently drop a whole assistant turn (including its usage
        # event) if it ever shows up here too.
        content = [{"type": "text", "text": content}]
    if not isinstance(content, list):
        return []

    sidechain = bool(d.get("isSidechain", False))
    model = message.get("model")
    if model == "<synthetic>":
        # Claude Codes Marker fuer intern erzeugte Nachrichten (z.B.
        # Fehler-Hinweise) — kein echtes Modell, kein API-Aufruf. Ungefiltert
        # landete er woertlich als Modell-Label im Composer (live gesehen am
        # Researcher, 18.08.2026: Chip zeigte "<synthetic>"). None laesst die
        # Anzeige ehrlich auf den persistierten Standard zurueckfallen.
        model = None
    events: list[dict[str, Any]] = []

    for block in content:
        if not isinstance(block, dict):
            continue
        block_type = block.get("type")

        if block_type == "text":
            text = block.get("text")
            if text is None:
                continue
            events.append(
                {
                    "kind": "message",
                    "uuid": msg_uuid,
                    "ts": ts,
                    "role": "assistant",
                    "text": text,
                    "model": model,
                    "sidechain": sidechain,
                }
            )
        elif block_type == "thinking":
            text = block.get("thinking")
            # Claude Code does NOT write the thinking trace in plain text: the
            # block carries an empty ``thinking`` and only an encrypted
            # ``signature`` (measured live 01.09.2026, 115 blocks in one
            # session). An event from it produced a thinking bubble that could
            # be expanded and was empty — a drawer promising content the source
            # does not have. Only once the thinking trace comes from the
            # terminal stream is there something to show again.
            if text is None or not text.strip():
                continue
            events.append(
                {
                    "kind": "thinking",
                    "uuid": msg_uuid,
                    "ts": ts,
                    "text": text,
                    "sidechain": sidechain,
                }
            )
        elif block_type == "tool_use":
            name = block.get("name")
            if not name:
                continue
            tool_input = block.get("input") or {}
            tool_ev: dict[str, Any] = {
                "kind": "tool",
                "uuid": msg_uuid,
                "ts": ts,
                "name": name,
                "title": build_tool_title(name, tool_input),
                "detail": _truncate_detail(tool_input),
                "toolUseId": block.get("id"),
                "result": None,
                "status": "done",
                "stats": None,
                "sidechain": sidechain,
            }
            # Chat package P1: the edit as a diff (same shape the ACP path
            # produces — one component renders both), from the UNtruncated
            # input. And the file it touched, as a location chip.
            diffs = diffs_from_claude_tool(name, tool_input)
            if diffs:
                tool_ev["diffs"] = diffs
            file_path = tool_input.get("file_path") if isinstance(tool_input, dict) else None
            if name in _LOCATION_TOOLS and isinstance(file_path, str) and file_path.strip():
                tool_ev["locations"] = [file_path.strip()[:500]]
            events.append(tool_ev)
            # A full todo list (TodoWrite) also becomes the session's todo
            # snapshot — but never a subagent's: its list is its own small
            # job, not what the session is working through.
            if not sidechain:
                todo = todo_event_from_tool(name, tool_input, uuid=msg_uuid, ts=ts)
                if todo is not None:
                    events.append(todo)

    usage = message.get("usage")
    if usage:
        # `inputTokens` stays the SUM of the three input-side fields — every
        # existing consumer (the context ring's fallback estimate) depends on
        # that. `components` keeps them apart as well, so a breakdown view can
        # show where the window actually went without re-deriving anything.
        components = {
            "input": usage.get("input_tokens") or 0,
            "cacheRead": usage.get("cache_read_input_tokens") or 0,
            "cacheCreation": usage.get("cache_creation_input_tokens") or 0,
            "output": usage.get("output_tokens") or 0,
        }
        input_tokens = (
            components["input"] + components["cacheRead"] + components["cacheCreation"]
        )
        events.append(
            {
                "kind": "usage",
                "uuid": msg_uuid,
                "ts": ts,
                "inputTokens": input_tokens,
                "outputTokens": components["output"],
                "model": model,
                "effort": d.get("effort"),
                "contextWindow": resolve_context_window(model, observed_windows),
                "components": components,
            }
        )

    return events


def _truncate_detail(detail: dict[str, Any]) -> dict[str, Any]:
    """Truncates string values longer than 2000 chars, appending an ellipsis."""
    truncated: dict[str, Any] = {}
    for key, value in detail.items():
        if isinstance(value, str) and len(value) > _DETAIL_TRUNCATE_LEN:
            truncated[key] = value[:_DETAIL_TRUNCATE_LEN] + "…"
        else:
            truncated[key] = value
    return truncated


def build_tool_title(name: str, tool_input: dict[str, Any]) -> str:
    """Builds a short, human-readable title for a tool_use event.

    'Read' + {'file_path': '/x/y.py'} -> 'Read y.py' etc.
    """
    if name in _FILE_PATH_READ_TOOLS:
        title = f"Read {_basename(tool_input.get('file_path'))}"
    elif name == "Write":
        title = f"Write {_basename(tool_input.get('file_path'))}"
    elif name == "Edit":
        title = f"Edit {_basename(tool_input.get('file_path'))}"
    elif name == "Bash":
        title = f"$ {tool_input.get('command', '')}"
    elif name in ("Grep", "Glob"):
        title = f'Search "{tool_input.get("pattern", "")}"'
    elif name == "WebSearch":
        title = f'Web "{tool_input.get("query", "")}"'
    elif name == "WebFetch":
        title = f"Fetch {_domain(tool_input.get('url'))}"
    elif name in ("Task", "Agent"):
        title = f"Agent: {tool_input.get('description', '')}"
    else:
        title = name

    return _truncate_title(title)


def _basename(file_path: Any) -> str:
    if not file_path:
        return ""
    return str(file_path).rstrip("/").rsplit("/", 1)[-1]


def _domain(url: Any) -> str:
    if not url:
        return ""
    stripped = str(url).split("://", 1)[-1]
    return stripped.split("/", 1)[0]


def _truncate_title(title: str) -> str:
    if len(title) <= _TITLE_MAX_LEN:
        return title
    return title[: _TITLE_MAX_LEN - 1] + "…"


# ── Session resolution (I/O — reads transcript dirs, not pure) ──────────────
#
# The functions below are the only I/O-touching code in this module (the
# parser above stays pure). They locate an agent's live Claude Code session
# on disk and gate Boss/host transcripts against Mark's private ~/.claude
# sessions before anything from them reaches the frontend.


def resolve_transcript_dir(agent) -> Path | None:
    """Maps an Agent to the on-disk directory holding its Claude Code JSONL
    transcripts, or None if this agent/runtime has no transcript at all
    (Hermes, Jarvis, manual agents — anything not driven by the claude CLI).

    Duck-typed on ``agent.slug`` / ``agent.agent_runtime`` so tests can pass
    a plain stub instead of a DB-backed Agent row.
    """
    slug = getattr(agent, "slug", None)
    runtime = getattr(agent, "agent_runtime", None)
    if not slug:
        return None

    if runtime == "cli-bridge":
        return (
            _host_home()
            / ".mc"
            / "agents"
            / slug
            / "claude-config"
            / "projects"
            / encode_cwd("/home/agent")
        )

    if runtime == "host" and slug in _BOSS_SLUGS:
        # Same dir the token harvester books on the lead (lead_checkout_path).
        return _host_home() / ".claude" / "projects" / encode_cwd(lead_checkout_path(_host_home()))

    return None


# How many lines of a session file are read at most to recognise it as a pure
# command shell. Real conversations show their first content in the first few
# lines (checked live: line 8); whoever has shown nothing by here counts as
# real when in doubt — staying visible is the harmless direction.
_PROBE_SCAN_MAX_LINES = 400
# Memo, so the same file is not re-read on every poll. The key carries
# mtime+size, so a growing file discards the entry by itself.
_probe_scan_memo: dict[tuple[str, float, int], bool] = {}
_PROBE_SCAN_MEMO_MAX = 512


#: Commands only a human triggers — never the catalog detection, which probes
#: exclusively `/model`. A session with one of these commands is a real
#: session, even if nothing else is in it.
_OPERATOR_COMMANDS = frozenset({"clear"})


def _is_operator_command(name: str | None) -> bool:
    return bool(name) and name.strip().lstrip("/").split()[0].lower() in _OPERATOR_COMMANDS


def is_command_only_session(path: Path) -> bool:
    """Does this session file contain a conversation at all — or only
    command shells?

    ``True`` means: the file contains at least one
    ``<command-name>``/``<local-command-stdout>`` line, but NO assistant
    reply and not a single real user line. This is exactly the shape of a
    session that only opened a probe (the ``/model`` catalog detection did
    that 41 times across 8 agents) — and because it was the NEWEST file in the
    folder, the chat showed it instead of the real conversation.

    Why exactly this criterion and no simpler one: a FRESH, still empty
    session otherwise looks identical. But it lacks the command line — it
    consists only of header lines (``mode``, ``attachment``,
    ``file-history-snapshot``, ``last-prompt``). That is why the presence of a
    command shell is part of the condition and not just the absence of
    content: a freshly started session stays visible, a pure probe session
    does not.

    Anything that cannot be recognised with certainty as a shell counts as
    real (read errors, broken lines, very long files) — a wrongly hidden
    session would be worse than a wrongly shown one."""
    try:
        stat = path.stat()
        key = (str(path), stat.st_mtime, stat.st_size)
    except OSError:
        return False
    memo = _probe_scan_memo.get(key)
    if memo is not None:
        return memo

    command_seen = False
    content_seen = False
    truncated = False
    try:
        with open(path, encoding="utf-8", errors="replace") as f:
            for i, line in enumerate(f):
                if i >= _PROBE_SCAN_MAX_LINES:
                    # Not read to the end -> no safe statement. A real probe
                    # session is tiny (around 10 lines); whoever gets here is
                    # not one.
                    truncated = True
                    break
                if content_seen:
                    break
                try:
                    entry = json.loads(line)
                except (json.JSONDecodeError, ValueError):
                    continue
                if not isinstance(entry, dict):
                    continue
                kind = entry.get("type")
                if kind == "assistant":
                    content_seen = True
                    break
                if kind != "user":
                    continue
                message = entry.get("message")
                text = (message or {}).get("content") if isinstance(message, dict) else None
                if not isinstance(text, str):
                    # Listen-Inhalt = Tool-Ergebnis o.ae. — echter Verlauf.
                    content_seen = True
                    break
                if _LOCAL_COMMAND_CAVEAT_RE.match(text):
                    continue  # Boilerplate, sagt weder Huelle noch Inhalt
                wrapper = _COMMAND_WRAPPER_RE.match(text)
                if wrapper and _is_operator_command(wrapper.group("name")):
                    # An operator command is not a probe: `/clear` throws the
                    # session away and creates a file that looks exactly like
                    # a probe — as long as nothing is written afterwards. If it
                    # is skipped, the chat never reports the session change,
                    # and the operator's message stays as "Not confirmed"
                    # (finding 31.08.2026).
                    content_seen = True
                    break
                if (
                    wrapper
                    or _LOCAL_COMMAND_STDOUT_RE.match(text)
                    or _LOCAL_COMMAND_STDERR_RE.match(text)
                ):
                    command_seen = True
                    continue
                content_seen = True
                break
    except OSError:
        return False

    result = command_seen and not content_seen and not truncated
    if len(_probe_scan_memo) >= _PROBE_SCAN_MEMO_MAX:
        _probe_scan_memo.clear()
    _probe_scan_memo[key] = result
    return result


#: Dateien im ``subagents``-Ordner, die KEIN delegierter Auftrag sind:
#: Files in the ``subagents`` folder that are NOT a delegated job:
#: ``journal.jsonl`` is a workflow's log, ``aside_question`` and
#: ``acompact`` are CLI-internal helper agents. The operator never commissioned
#: them and does not want to see them as a card.
_SUBAGENT_INTERNAL_PREFIXES = ("aside_question", "acompact")

#: Header lines in which the start time is looked for. Deliberately small: a
#: measured subagent file was 13.8 MB, the timestamp is in the first line.
_SUBAGENT_HEAD_LINES = 5


def subagent_runs(session_path: Path) -> list[dict[str, Any]]:
    """The subagent runs of THIS session — one profile card per run.

    Since ~2.1.2xx Claude Code creates a folder ``<session>/subagents/`` next
    to the session transcript, containing one ``.jsonl`` per subagent with its
    complete history and a ``.meta.json`` of the same name. The MAIN
    transcript no longer contains any of it: measured live on 22.08.2026 it
    has 0 lines with ``isSidechain: true``, the spawn only appears as a tool
    call ``Agent``. A subagent's history can therefore NOT be reconstructed
    from the main stream — only from here.

    Returned per run: ``runId`` (file stem without ``agent-``), ``name``,
    ``agentType``, ``description``, ``model``, ``color``, ``teamName``,
    ``startedAt``. Sorted by start time.

    None of the fields is guaranteed: over 754 measured profile cards
    ``agentType`` was always there, ``name`` in 50 %, ``model`` in 57 %. If
    the profile card is missing entirely or broken, the run stays in the list
    anyway — it has a history that can be shown, and a missing field is
    ``None`` instead of an invention.

    Never raises: an error while listing must not drag down the whole history
    (same house rule as ``transcript_suggests_turn_ended``).
    """
    session_dir = session_path.parent / session_path.stem
    subdir = session_dir / "subagents"
    try:
        # A SYMLINK to the folder (or to the session directory) would shift
        # the whole tree: ``glob`` follows it, and the runs of a FOREIGN agent
        # would show up in this list. An agent can create that — its config
        # directory is mounted writable. Real fleet paths contain no symlink
        # component (verified 22.08.2026), so nothing legitimate is lost
        # here.
        if session_dir.is_symlink() or subdir.is_symlink():
            logger.warning(
                "transcript_chat: subagents dir is a symlink, refusing to follow it: %s",
                subdir,
            )
            return []
        if not subdir.is_dir():
            return []
        # Flat, not recursive: ``subagents/workflows/`` is a tree of its own
        # (396 of 1245 measured files) with practically empty profile cards
        # and belongs to a different topic.
        files = sorted(subdir.glob("agent-*.jsonl"))
    except OSError:
        logger.debug("transcript_chat: subagents dir unreadable for %s", session_path)
        return []

    runs: list[dict[str, Any]] = []
    for path in files:
        run_id = path.stem[len("agent-") :]
        if not run_id or run_id.startswith(_SUBAGENT_INTERNAL_PREFIXES):
            continue
        meta = _read_subagent_meta(path.with_suffix(".meta.json"))
        runs.append(
            {
                "runId": run_id,
                "name": meta.get("name"),
                "agentType": meta.get("agentType"),
                "description": meta.get("description"),
                "model": meta.get("model"),
                "color": meta.get("color"),
                "teamName": meta.get("teamName"),
                "startedAt": _subagent_started_at(path),
            }
        )

    # Start order, not alphabetical — otherwise the UI showed a sequence that
    # never existed. Runs without a timestamp go to the end.
    runs.sort(key=lambda r: (r["startedAt"] is None, r["startedAt"] or ""))
    return runs


def _read_subagent_meta(path: Path) -> dict[str, Any]:
    """The profile card, or an empty dict. Fail-silent on purpose: a broken
    profile card must not make the run disappear."""
    try:
        with open(path, encoding="utf-8") as f:
            data = json.load(f)
    except Exception:
        return {}
    return data if isinstance(data, dict) else {}


def _subagent_started_at(path: Path) -> str | None:
    """The timestamp of the first line that carries one. Only the first
    lines are read — see ``_SUBAGENT_HEAD_LINES``."""
    try:
        with open(path, encoding="utf-8", errors="replace") as f:
            for _ in range(_SUBAGENT_HEAD_LINES):
                line = f.readline()
                if not line:
                    break
                try:
                    entry = json.loads(line)
                except (json.JSONDecodeError, ValueError):
                    continue
                ts = entry.get("timestamp") if isinstance(entry, dict) else None
                if isinstance(ts, str) and ts:
                    return ts
    except OSError:
        return None
    return None


#: The CLI's background notification. It carries the role ``user`` and thus
#: stood there uninterpreted as a MESSAGE FROM THE OPERATOR in the chat — a wall
#: of identifiers and host paths that nobody typed.
#:
#: Deliberately strictly anchored (``\A`` … ``\Z`` on the trimmed text): a real
#: message that TALKS ABOUT background notifications must not be swallowed.
#: Losing operator text is the more expensive error.
_TASK_NOTIFICATION_RE = re.compile(
    r"\A<task-notification>(?P<body>.*?)</task-notification>\Z", re.S
)
_NOTIFICATION_FIELD_RE = re.compile(r"<(?P<tag>[a-z-]+)>(?P<value>.*?)</(?P=tag)>", re.S)

#: What is passed on from the notification at all. ``output-file`` is
#: deliberately NOT here: it is a path on the operator's machine, it helps
#: nobody in the UI, and this repo is public.
_NOTIFICATION_KEEP = {"task-id": "taskId", "tool-use-id": "toolUseId",
                      "status": "status", "summary": "summary"}

#: Die gemessene Laufzeit steht verschachtelt in ``<usage>`` (live 11.10.2026:
#: ``<usage><subagent_tokens>…<tool_uses>…<duration_ms>88915</duration_ms>``).
#: ``_NOTIFICATION_FIELD_RE`` sieht nur die aeussere Ebene, darum eigens.
_NOTIFICATION_DURATION_RE = re.compile(r"<duration_ms>\s*(?P<ms>\d{1,12})\s*</duration_ms>")


def _parse_task_notification(
    text: str, msg_uuid: str, ts: str
) -> list[dict[str, Any]] | None:
    """``<task-notification>…</task-notification>`` -> a ``notification``
    event, or ``None`` if the text is not a (complete) notification.

    The fields are not guaranteed: measured over 400 transcripts,
    ``tool-use-id`` is carried by 66 of 77 notifications, ``status`` and
    ``summary`` throughout. Missing ones become ``None``, not invented.
    """
    match = _TASK_NOTIFICATION_RE.match(text.strip())
    if match is None:
        return None

    felder = {
        m.group("tag"): m.group("value").strip()
        for m in _NOTIFICATION_FIELD_RE.finditer(match.group("body"))
    }
    if not felder:
        return None

    ereignis: dict[str, Any] = {"kind": "notification", "uuid": msg_uuid, "ts": ts}
    for tag, name in _NOTIFICATION_KEEP.items():
        wert = felder.get(tag)
        ereignis[name] = wert or None
    dauer = _NOTIFICATION_DURATION_RE.search(match.group("body"))
    ereignis["durationMs"] = int(dauer.group("ms")) if dauer else None
    return [ereignis]


# ── Helfer (Subagenten) ─────────────────────────────────────────────────────
#
# The chat line "4 helpers · 3 working" needs the STATE of each helper.
# That did not exist so far: a job (tool ``Agent``) in today's CLI almost
# always starts in the BACKGROUND — its result arrives after a second and only
# says "started". The frontend read "has a result" as "done", so every helper
# showed as finished from the start. Counted live (18.11.2026, 150 sessions):
# 136 ``async_launched`` + 54 ``teammate_spawned``, not a single foreground
# run. The CLI writes the true start state into ``toolUseResult`` of the
# result line; the end comes later as ``<task-notification>`` (above).

HELPER_STATES = frozenset({"working", "done", "failed"})
_HELPER_TEXT_MAX = 200

#: ``toolUseResult.status`` of an Agent call -> state. Unknown values are NOT
#: guessed: then there is simply no ``helpers`` field.
_CLAUDE_SPAWN_STATES = {
    "async_launched": "working",
    "teammate_spawned": "working",
    "completed": "done",
}


def _helper_text(value: Any) -> str | None:
    if not isinstance(value, str) or not value.strip():
        return None
    return value.strip()[:_HELPER_TEXT_MAX]


def clean_helpers(raw: Any) -> list[dict[str, Any]] | None:
    """The harness-neutral helper list of a tool card — or ``None``.

    Fail closed: an unknown state discards the WHOLE list (better no line than
    an invented one), malformed single values become ``None``.
    Shared by Claude Code (here) and omp (``omp_chat``)."""
    if not isinstance(raw, list) or not raw:
        return None
    out: list[dict[str, Any]] = []
    for item in raw[:64]:
        if not isinstance(item, dict) or item.get("state") not in HELPER_STATES:
            return None
        duration = item.get("durationMs")
        ok_duration = (
            isinstance(duration, int) and not isinstance(duration, bool) and duration >= 0
        )
        out.append(
            {
                "id": _helper_text(item.get("id")),
                "name": _helper_text(item.get("name")),
                "agent": _helper_text(item.get("agent")),
                "state": item["state"],
                "durationMs": duration if ok_duration else None,
            }
        )
    return out


def _claude_spawn_helpers(tool_use_result: Any, is_error: bool) -> list[dict[str, Any]] | None:
    """``toolUseResult`` of an Agent call -> one helper, otherwise ``None``.

    A job is recognised by ``agentId`` — other tools do not have the field.
    The name only comes with teammates (``name``)."""
    if not isinstance(tool_use_result, dict):
        return None
    agent_id = tool_use_result.get("agentId")
    if not isinstance(agent_id, str) or not agent_id:
        return None
    state = "failed" if is_error else _CLAUDE_SPAWN_STATES.get(tool_use_result.get("status"))
    if state is None:
        return None
    return clean_helpers(
        [
            {
                "id": agent_id,
                "name": tool_use_result.get("name"),
                "state": state,
                "durationMs": tool_use_result.get("totalDurationMs") if state == "done" else None,
            }
        ]
    )


#: The ONLY folder in which a throwaway session of the catalog detection ever
#: landed: the project folder of ``/home/agent`` in the container. Host
#: agents live elsewhere (``~/.claude/projects/<path-of-the-checkout>``), and
#: the detection does not reach them anyway — it runs ``docker exec``.
_DISCOVERY_LEGACY_PROJECT_DIR = "-home-agent"


# A single transcript line can be very large (a tool_result with file content
# or command output is ONE line — measured up to ~1.2 MB). A read window that
# is too small lands in the middle of such a line, finds no complete entry and
# silently falls back to mtime — exactly the error this function is meant to
# fix. So the window is enlarged until an entry is found or the file has been
# read completely.
_LAST_ENTRY_TAIL_STEPS = (65536, 524288, 4194304)
_LAST_ENTRY_CACHE: dict[str, tuple[int, float, float | None]] = {}


def last_entry_timestamp(path: Path) -> float | None:
    """Timestamp of the LAST entry of a transcript file (Unix seconds).

    Why this is needed: the file mtime lies. An old session file can be
    touched (metadata writer, editor, backup, rollover straggler) without a
    single conversation entry being added — it then looks newer than the file
    in which conversation is actually happening. Operator finding 31.08.2026:
    MC showed an 11-day-old chat because its file carried a fresher
    mtime than the running session.

    Only the end of the file is read, backwards to the first line with a usable
    ``timestamp``. The window grows in the process (``_LAST_ENTRY_TAIL_STEPS``),
    because a SINGLE line can be very large — a ``tool_result`` with file
    content is one entry, measured up to ~1.2 MB. The result is cached per path
    (size + mtime as validity stamp) — with an unchanged file the second call
    costs nothing. ``None`` if the file has no readable timestamp
    (empty, broken, foreign format) — the caller then falls back to mtime.
    """
    try:
        st = path.stat()
    except OSError:
        return None

    cached = _LAST_ENTRY_CACHE.get(str(path))
    if cached is not None and cached[0] == st.st_size and cached[1] == st.st_mtime:
        return cached[2]

    ts: float | None = None
    for window in _LAST_ENTRY_TAIL_STEPS:
        try:
            with path.open("rb") as fh:
                if st.st_size > window:
                    fh.seek(-window, 2)
                    fh.readline()  # angeschnittene erste Zeile verwerfen
                chunk = fh.read()
        except OSError:
            break

        for raw in reversed(chunk.splitlines()):
            line = raw.strip()
            if not line:
                continue
            try:
                entry = json.loads(line.decode("utf-8", errors="replace"))
            except ValueError:
                continue
            if not isinstance(entry, dict):
                continue
            value = entry.get("timestamp")
            if not isinstance(value, str) or not value:
                continue
            try:
                parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
            except ValueError:
                continue
            if parsed.tzinfo is None:
                parsed = parsed.replace(tzinfo=timezone.utc)
            ts = parsed.timestamp()
            break

        if ts is not None or st.st_size <= window:
            break  # found, or the whole file was already in the window

    if ts is None:
        logger.debug(
            "last_entry_timestamp: kein Zeitstempel in %s (%d Bytes) — mtime gilt",
            path.name,
            st.st_size,
        )

    # One entry per file: the live transcript path would otherwise create a new
    # key on every append and bloat the cache.
    _LAST_ENTRY_CACHE[str(path)] = (st.st_size, st.st_mtime, ts)
    return ts


def find_active_session(tdir: Path) -> tuple[Path, dict[str, Any]] | None:
    """Finds the newest ``*.jsonl`` transcript directly under ``tdir`` (does
    NOT recurse into subdirectories — those hold sidechains/artifacts, not
    top-level sessions).

    Sessions without any conversation content are SKIPPED
    (``is_command_only_session``) — but ONLY in the project folder of a
    container agent (``-home-agent``). Reason: the ``/model`` catalog
    detection left throwaway sessions there for months; as the newest file in
    each case they hid the real conversation (operator finding 19.08.2026:
    an agent showed 10 lines / 0 replies instead of its 218 lines / 65
    replies). The detection no longer files anything there (since 19.08. it
    writes into the project folder of ``/workspace``); this layer additionally
    heals the ~41 files already on disk — nothing is deleted. If nothing is
    left afterwards, the newest file wins after all: better to show a meagre
    session than none at all.

    Why the restriction to this one folder: a fresh session whose first turn
    is a slash command looks EXACTLY like a probe — it has a command shell and
    no reply yet. With a host agent the model switch in the fresh chat was
    therefore swallowed: the chat jumped back to the previous session, the echo
    stayed as "Not confirmed" and the model chip read the OLD model (operator
    finding 22.08.2026). The detection runs exclusively via
    ``docker exec`` against cli-bridge agents (``harness_catalog._tmux``) — it
    never wrote into a host agent's folder and cannot. There a pure command
    session is therefore always the operator's.

    Returns ``(path, meta)`` where ``meta`` is
    ``{"sessionId": <filename stem>, "mtime": <iso8601>, "live": <bool>}``
    — ``live`` is True when the file was written within the last
    ``_LIVE_WINDOW_SECONDS``. Returns None if the directory doesn't exist or
    has no top-level jsonl files.
    """
    if not tdir.is_dir():
        return None

    candidates: list[tuple[float, Path]] = []
    for candidate in tdir.glob("*.jsonl"):
        try:
            candidates.append((candidate.stat().st_mtime, candidate))
        except OSError:
            continue
    if not candidates:
        return None

    # Sorting is by the timestamp of the LAST ENTRY, not by mtime
    # (see last_entry_timestamp: mtime lies if an old file was merely
    # touched). Without a readable entry a file falls back to its mtime, so
    # foreign/broken formats do not become invisible.
    ranked = []
    for mtime, path in candidates:
        entry_ts = last_entry_timestamp(path)
        # Explicitly: only "not readable" falls back to mtime. A real
        # timestamp 0.0 (1970) would wrongly stay mtime with `or`.
        ranked.append((mtime if entry_ts is None else entry_ts, mtime, path))
    # A tie in the content timestamp (identical fixtures, session rollover,
    # second precision) is decided by mtime — otherwise the alphabetically
    # larger file name wins by chance and a fresh rollover would stay
    # invisible.
    ranked.sort(key=lambda row: (row[0], row[1], str(row[2])), reverse=True)
    _, newest_mtime, newest_path = ranked[0]
    if tdir.name == _DISCOVERY_LEGACY_PROJECT_DIR:
        for _, mtime, candidate in ranked:
            # In order from new to old — the first hit with content wins,
            # and normally that is the first one checked.
            if not is_command_only_session(candidate):
                newest_mtime, newest_path = mtime, candidate
                break

    meta = {
        "sessionId": newest_path.stem,
        "mtime": datetime.fromtimestamp(newest_mtime, tz=timezone.utc).isoformat(),
        "live": (time.time() - newest_mtime) < _LIVE_WINDOW_SECONDS,
    }
    return newest_path, meta


def last_chat_activity(agent) -> datetime | None:
    """When the agent's chat last saw anything — the newest entry of the
    session its chat page shows, or ``None`` when there is none to read.

    The chat list sorted and dated each agent by ``last_task_activity_at``:
    an agent the operator chatted with today but whose last TASK was two
    weeks ago sat under "Earlier" with the old date (user test 21.11.2026:
    dated 8.11. while the chat had 20.11.). This is the chat's own time.

    Same session, same privacy gate as ``GET /agents/{id}/chat/history``
    (``adapter_for`` → ``resolve_transcript_dir`` → ``find_active_session``
    → ``transcript_allowed``): a session the chat would not show gives no
    time either. The entry's own ``timestamp`` wins over the file mtime
    (``last_entry_timestamp``: a touched old file lies). Reads files only —
    callers run it in a thread. Never raises: a list must not break on one
    unreadable directory.
    """
    try:
        from app.services.transcript_adapters import adapter_for

        adapter = adapter_for(agent)
        tdir = adapter.resolve_transcript_dir(agent)
        if tdir is None:
            return None
        active = adapter.find_active_session(tdir)
        if active is None:
            return None
        path, _meta = active
        if not adapter.transcript_allowed(agent, path):
            return None
        ts = last_entry_timestamp(path)
        if ts is None:
            ts = path.stat().st_mtime
        return datetime.fromtimestamp(ts, tz=timezone.utc)
    except Exception:  # noqa: BLE001 — a list field never breaks the list
        logger.debug("last_chat_activity: %s not readable", getattr(agent, "slug", None), exc_info=True)
        return None


async def last_chat_activities(agents) -> dict[Any, datetime | None]:
    """``agent.id → last_chat_activity`` for a whole list, in ONE thread
    hop (the session lists poll every few seconds; the per-file reads are
    cached by ``last_entry_timestamp``)."""
    agents = list(agents)
    return await asyncio.to_thread(lambda: {a.id: last_chat_activity(a) for a in agents})


def chat_activity_at(agent, chat_at: datetime | None) -> datetime | None:
    """``last_chat_activity_at`` for a list row: the chat's own time, else
    the last task activity (an agent without a readable transcript keeps
    the date it had before), always timezone-aware."""
    at = chat_at or getattr(agent, "last_task_activity_at", None)
    if at is not None and at.tzinfo is None:
        at = at.replace(tzinfo=timezone.utc)
    return at


def chat_activity_fields(agent, chat_at: datetime | None) -> dict[str, Any]:
    """``chat_activity_at`` as ISO text, for dict-shaped listings."""
    at = chat_activity_at(agent, chat_at)
    return {"last_chat_activity_at": at.isoformat() if at is not None else None}


async def resolve_aliveness(agent, session_path: Path, adapter: Any | None = None) -> str:
    """Classifies a session's liveness for the history/tailer meta —
    ``"active" | "idle" | "ended"``. Fixes the old live-only semantics
    (mtime<60s == the ONLY signal, so an idle-but-still-running CLI read as
    "beendet"/ended everywhere — an operator-visible bug, since a session
    with nothing new to say for a few minutes is completely normal, not
    dead). ``live`` stays on the history/find_active_session meta unchanged
    for backward compat (== ``aliveness == "active"``); this is the new,
    richer signal alongside it.

    Priority order:
    1. Written within ``_LIVE_WINDOW_SECONDS`` -> ``"active"``.
    2. A NEWER session file now exists in the same directory (this one was
       rolled over / superseded) -> ``"ended"``. Checked via
       ``find_active_session`` again — cheap (one directory glob).
    3. ``pane_state.process_alive`` (docker cli-bridge, cached ~30s): the
       CLI process is confirmed running -> ``"idle"``; confirmed gone ->
       ``"ended"``.
    4. Otherwise (Boss/host — no process channel at all — or the docker
       check itself came back unknown): a transcript-age fallback. Within
       ``_ALIVENESS_IDLE_MAX_AGE_SECONDS`` -> ``"idle"``; older -> ``"ended"``.

    ``adapter`` (omp round): supplies the harness's session search and process
    name. ``None`` = Claude Code. Without it step 3 always looked for a
    ``claude`` process — with omp ``pgrep`` found nothing and the running
    session wrongly counted as ended.
    """
    if adapter is None:
        from app.services.transcript_adapters import adapter_for

        adapter = adapter_for(agent)

    try:
        mtime = session_path.stat().st_mtime
    except OSError:
        mtime = None

    if mtime is not None and (time.time() - mtime) < _LIVE_WINDOW_SECONDS:
        return "active"

    # Rollover check over the harness's transcript ROOT — with omp the session
    # sits one level deeper than the root.
    try:
        active = await asyncio.to_thread(
            adapter.find_active_session, adapter.session_scan_root(session_path)
        )
    except OSError:
        active = None
    # Compared by SESSION, not by path: omp under ACP keeps two files per
    # session, and the sibling being newest does not end anything (P3 live
    # test 13.10.2026: the open chat read "ended" right after /new).
    session_id_for = getattr(adapter, "session_id_for", lambda p: p.stem)
    if active is not None and active[0] != session_path and (
        session_id_for(active[0]) != session_id_for(session_path)
    ):
        return "ended"

    alive = await process_alive(agent, adapter.process_name)
    if alive is True:
        return "idle"
    if alive is False:
        return "ended"

    if mtime is not None and (time.time() - mtime) < _ALIVENESS_IDLE_MAX_AGE_SECONDS:
        return "idle"
    return "ended"


def _extract_cwd_and_branch(path: Path) -> tuple[str, str | None]:
    """Scans the first ``_BOSS_SCAN_LINES`` lines of a transcript for the
    first line carrying a top-level ``cwd`` — Claude Code stamps ``cwd`` /
    ``gitBranch`` on every line, so line 1 normally suffices; the 20-line
    cap is a safety margin against odd/legacy transcripts, not an expected
    scan depth. Returns ("", None) if nothing usable was found."""
    with path.open("r", encoding="utf-8", errors="replace") as f:
        for i, line in enumerate(f):
            if i >= _BOSS_SCAN_LINES:
                break
            line = line.strip()
            if not line:
                continue
            try:
                d = json.loads(line)
            except (json.JSONDecodeError, ValueError):
                continue
            if not isinstance(d, dict) or "cwd" not in d:
                continue
            return d.get("cwd") or "", d.get("gitBranch")
    return "", None


#: How much of a transcript's END ``session_cwd`` reads. Claude Code stamps
#: ``cwd`` on every entry, so the last few lines suffice; a single huge
#: ``tool_result`` line can fill the window, which is why the head scan
#: (``_extract_cwd_and_branch``) stays as the fallback.
_SESSION_CWD_TAIL_BYTES = 262_144


def session_cwd(path: Path) -> str | None:
    """The working directory a Claude Code session is in RIGHT NOW, as the
    CLI itself recorded it — the ``cwd`` of the LAST entry that carries one.

    The last entry and not the first: Claude Code updates ``cwd`` when the
    shell changes directory, so the tail is where the conversation actually
    works. Falls back to the head scan when the tail window holds no ``cwd``
    (one oversized line), and returns ``None`` when the file is unreadable or
    has no ``cwd`` at all. The value is the CLI's own path (a container path
    for Docker agents) — mapping it to a path this backend can read is the
    caller's job (``workspace_diff.host_path_for_agent_cwd``).
    """
    try:
        size = path.stat().st_size
        with path.open("rb") as fh:
            if size > _SESSION_CWD_TAIL_BYTES:
                fh.seek(-_SESSION_CWD_TAIL_BYTES, 2)
                fh.readline()  # drop the cut-off first line
            chunk = fh.read()
    except OSError:
        return None

    for raw in reversed(chunk.splitlines()):
        line = raw.strip()
        if not line:
            continue
        try:
            entry = json.loads(line.decode("utf-8", errors="replace"))
        except ValueError:
            continue
        if isinstance(entry, dict):
            cwd = entry.get("cwd")
            if isinstance(cwd, str) and cwd:
                return cwd

    try:
        cwd, _branch = _extract_cwd_and_branch(path)
    except OSError:
        return None
    return cwd or None


def transcript_allowed(agent, path: Path) -> bool:
    """Privacy gate: cli-bridge agent transcripts are always MC's own
    workspace (Docker containers have nothing else to write) — always
    allowed. Host-runtime Boss transcripts live in Mark's own ~/.claude,
    shared with his private/personal sessions — only lines that look like MC
    work (mission-control cwd or a task/ branch) are allowed through, via
    the same heuristic token_harvester uses for cost attribution. Any read
    failure (missing/unreadable file) fails closed.

    Explicitly gated on ``slug in _BOSS_SLUGS`` (not just "any non-cli-bridge
    agent") — resolve_transcript_dir() already returns None for every other
    host agent (Hermes, Jarvis) so this branch should never be reached for
    them in practice, but a caller passing one directly with an arbitrary
    path must still fail closed rather than accidentally running the Boss
    heuristic against it (review finding, fix-round 1)."""
    runtime = getattr(agent, "agent_runtime", None)
    slug = getattr(agent, "slug", None)

    if runtime == "cli-bridge":
        return True
    if not (runtime == "host" and slug in _BOSS_SLUGS):
        return False

    try:
        cwd, git_branch = _extract_cwd_and_branch(path)
    except OSError:
        return False

    return _should_attribute_boss_path(cwd, git_branch)


# ── Statusline state (I/O — reads the CLI's own context-window truth) ───────
#
# Claude Code invokes settings.json's `statusLine` command on every prompt,
# piping it a JSON blob with the CLI's own live token accounting
# (context_window.used_percentage, context_window.current_usage.*).
# docker/shared/statusline-mc.sh (wired in via plugin_manager.render_agent_settings,
# claude-harness agents only) mirrors that blob to
# <claude-config>/statusline-state/<session_id>.json. Reading it back here
# gives the chat context meter ground truth instead of a guess from the
# static settings.context_windows model->size map (resolve_context_window
# above) — the estimate stays as the fallback for models/agents where no
# fresh statusline write exists yet (Boss, whose ~/.claude isn't managed by
# this codebase; agents that haven't sent a prompt since the feature shipped).

_STATUSLINE_FRESH_SECONDS = 120


def _claude_config_root(session_path: Path) -> Path:
    """Given a session's transcript file path, returns the claude-config (or
    Boss's ~/.claude) root two levels above its parent directory — the
    inverse of resolve_transcript_dir's own shape:
    ``<root>/projects/<encoded-cwd>/<session>.jsonl``, so
    ``session_path.parent`` is ``projects/<encoded-cwd>`` and
    ``session_path.parent.parent`` is ``<root>``... two levels up from the
    session's *parent* dir, i.e. three from the file itself."""
    return session_path.parent.parent.parent


def read_statusline_state(claude_config_root: Path, session_id: str) -> dict[str, Any] | None:
    """Reads ``<claude_config_root>/statusline-state/<session_id>.json`` —
    the file docker/shared/statusline-mc.sh writes on every Claude Code
    prompt for this session. Returns ``{"usedPct": float, "usedTokens": int,
    "contextWindowSize": int}`` (``usedTokens`` = the sum of the four
    ``current_usage`` fields Claude Code reports; ``contextWindowSize`` =
    ``context_window.context_window_size``, the CLI's own live context-window
    size — present even before the session's first turn, so it's ground
    truth rather than the ``settings.context_windows`` model->size guess)
    when the file exists, was written less than ``_STATUSLINE_FRESH_SECONDS``
    ago (older means no CLI turn has run recently enough to trust it — the
    agent may have switched sessions or the script may be broken), and
    parses as the expected shape. ``None`` on any failure — missing file
    (most agents, always for Boss), stale mtime, or malformed JSON. Never
    raises; the caller falls back to the static ``resolve_context_window``
    estimate."""
    state_file = claude_config_root / "statusline-state" / f"{session_id}.json"
    try:
        mtime = state_file.stat().st_mtime
    except OSError:
        return None
    if (time.time() - mtime) >= _STATUSLINE_FRESH_SECONDS:
        return None
    try:
        data = json.loads(state_file.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError, ValueError):
        return None
    if not isinstance(data, dict):
        return None
    try:
        ctx = data["context_window"]
        usage = ctx["current_usage"]
        used_pct = float(ctx["used_percentage"])
        context_window_size = int(ctx["context_window_size"])
        components = {
            "input": int(usage.get("input_tokens") or 0),
            "cacheRead": int(usage.get("cache_read_input_tokens") or 0),
            "cacheCreation": int(usage.get("cache_creation_input_tokens") or 0),
            "output": int(usage.get("output_tokens") or 0),
        }
        used_tokens = sum(components.values())
    except (KeyError, TypeError, ValueError):
        return None
    return {
        "usedPct": used_pct,
        "usedTokens": used_tokens,
        "contextWindowSize": context_window_size,
        "components": components,
    }


def _stamp_usage_source(ev: dict[str, Any], claude_config_root: Path, session_id: str) -> None:
    """Mutates a ``usage`` event in place with ``usedPct``/``source``,
    preferring fresh statusline state (source ``"cli"``) over the static
    ``contextWindow`` estimate parse_transcript_line already stamped
    (source ``"estimate"``, ``usedPct`` left ``None`` for the frontend to
    compute from ``contextWindow`` itself). When statusline state is fresh,
    its own ``context_window_size`` also OVERRIDES the ``contextWindow``
    estimate — the CLI reports its actual context window directly, no need
    to guess from the model name."""
    state = read_statusline_state(claude_config_root, session_id)
    if state is not None:
        ev["usedPct"] = state["usedPct"]
        ev["source"] = "cli"
        ev["contextWindow"] = state["contextWindowSize"]
        # The CLI's own per-field usage describes the WHOLE live context, while
        # the transcript line only describes that one turn — so when it is
        # available it wins, the same way usedPct/contextWindow do. Otherwise
        # the turn-level breakdown parse_transcript_line stamped stays.
        ev["components"] = state["components"]
    else:
        ev["usedPct"] = None
        ev["source"] = "estimate"


# ── History reading (I/O — reads a transcript file, not pure) ───────────────

_RESULT_TRUNCATE_LEN = 4000
_STATS_TOOLS = ("Edit", "Write")
# Tools whose ``file_path`` names the file they touched (P1 location chip).
_LOCATION_TOOLS = ("Read", "Edit", "MultiEdit", "Write", "NotebookEdit")


def _last_message_anchor(path: Path, adapter: Any) -> str:
    """Last paragraph of the last message in the transcript — the anchor seed
    for the preview when the tailer starts. Fail-silent: without a message
    (or on a read error) the anchor stays empty."""
    try:
        events = read_history(path, adapter, limit=20).get("events") or []
    except Exception:  # noqa: BLE001
        return ""
    for ev in reversed(events):
        if ev.get("kind") == "message":
            return PanePreview.anchor_from(ev.get("text") or "")
    return ""


def read_history(
    path: Path,
    adapter: Any,
    limit: int = 200,
    before_uuid: str | None = None,
    observed_windows: dict[str, int] | None = None,
    fileobj: Any = None,
    media: Any = None,
    root: Path | None = None,
) -> dict[str, Any]:
    """Reads a transcript file top-to-bottom and returns one page of chat
    events plus session metadata.

    ``media`` (chat package P2): a ``chat_media.MediaContext`` — tool
    pictures become ``images`` references on their cards. ``None`` (heads,
    subagent runs) shows no pictures.

    ``fileobj`` (heads round): an already-OPENED, text-mode file object to
    read instead of this function doing its own ``path.open()`` — used by
    ``services/heads/transcript.read()``, which opens the file itself with
    ``O_NOFOLLOW`` and re-verifies its identity right before calling this
    function. Without it, a head could swap its own transcript file for a
    symlink in the window between ``transcript.locate()`` (which checks the
    path once) and this function's own, unguarded ``path.open()`` — the
    ETag computation and an ``asyncio.to_thread`` hop both sit in that
    window. ``path`` is still used for ``.stem``/``.stat()`` below; only the
    actual line-reading goes through ``fileobj`` when given.

    ``adapter`` (omp round) is the harness-specific half —
    ``transcript_adapters.adapter_for(agent)`` — and it is REQUIRED. It used
    to default to ``None`` -> ``adapter_for(None)``, i.e. the Claude Code
    parser for whatever wrote ``path``. On a real omp transcript that
    returned ZERO events with ``startedAt`` set: a session that looks
    healthy and empty. That silent wrong answer is exactly what the adapter
    round removes, so it must not survive as a default — the more so since
    ``resolve_aliveness`` falls back the other way (``adapter_for(agent)``),
    and two contradicting fallbacks are worse than none.

    ``observed_windows`` (harness-catalog round): a pre-fetched
    model->context-window map (``harness_catalog.get_observed_model_windows()``)
    threaded into ``parse_transcript_line`` for each ``usage`` event's
    estimate. Fetched by the CALLER (the router, which has async Redis
    access), not by this function — ``read_history`` itself stays a plain
    synchronous function with no Redis dependency of its own; ``None``
    (the default) just skips that resolution tier.

    Streams the file line-by-line (transcripts can grow large over a long
    session). Dedups on the top-level entry ``uuid`` — Claude Code can repeat
    a line verbatim across a resumed session, and re-parsing it would
    duplicate every event derived from it. Internal ``_tool_result`` events
    are merged onto the ``tool`` event with the matching ``toolUseId`` (never
    appended to ``events`` on their own) — matching by id rather than
    position is what lets a multi-tool assistant turn resolve correctly, see
    the module docstring. ``sidechain`` events are left inline; the frontend
    groups them.

    Without ``before_uuid``, returns the newest ``limit`` events (initial
    load). With ``before_uuid``, returns the ``limit`` events immediately
    preceding the first occurrence of that uuid (backward paging) — all
    events sharing one entry's uuid are contiguous, so "first occurrence" is
    that entry's start and excludes the whole entry from the page, never
    just part of it. An unknown ``before_uuid`` yields an empty page.
    """
    # Without a path: this function reads the file from line 1 anyway, so a
    # stateful parser collects its state along the way. (The live tailer joins
    # at the end of the file and therefore needs the default — see there.)
    parse_line = adapter.new_parser()

    session_id = path.stem
    try:
        if fileobj is not None:
            mtime = os.fstat(fileobj.fileno()).st_mtime
        else:
            st = os.lstat(path)
            if not stat.S_ISREG(st.st_mode):
                mtime = 0.0
            else:
                mtime = st.st_mtime
        live = (time.time() - mtime) < _LIVE_WINDOW_SECONDS
    except OSError:
        live = False

    started_at: str | None = None
    events: list[dict[str, Any]] = []
    seen_uuids: set[str] = set()
    tool_events_by_id: dict[str, dict[str, Any]] = {}
    command_events_by_uuid: dict[str, dict[str, Any]] = {}
    latest_todo: dict[str, Any] | None = None

    if fileobj is not None:
        lines_file = fileobj
    else:
        try:
            lines_file = io.TextIOWrapper(open_below(root or path.parent, path), encoding="utf-8", errors="replace")
        except OSError:
            lines_file = None

    if lines_file is not None:
        with lines_file:
            for raw_line in lines_file:
                raw_line = raw_line.strip()
                if not raw_line:
                    continue
                try:
                    d = json.loads(raw_line)
                except (json.JSONDecodeError, ValueError):
                    continue
                if not isinstance(d, dict):
                    continue

                entry_uuid = adapter.peek_entry_id(raw_line)
                if entry_uuid is not None:
                    if entry_uuid in seen_uuids:
                        continue
                    seen_uuids.add(entry_uuid)

                if started_at is None and d.get("timestamp"):
                    started_at = d["timestamp"]

                for ev in parse_line(raw_line, observed_windows):
                    if ev["kind"] == "_tool_result":
                        tool_ev = tool_events_by_id.get(ev.get("tool_use_id"))
                        if tool_ev is not None:
                            _merge_tool_result(tool_ev, ev, media)
                        continue

                    if ev["kind"] == "_command_result":
                        cmd_ev = command_events_by_uuid.get(ev.get("parent_uuid"))
                        if cmd_ev is not None:
                            _merge_command_result(cmd_ev, ev)
                        continue

                    if ev["kind"] == "tool":
                        stats = stats_of(ev.get("diffs") or []) or _compute_edit_stats(
                            ev["name"], ev["detail"]
                        )
                        if stats is not None:
                            ev["stats"] = stats
                        tool_use_id = ev.get("toolUseId")
                        if tool_use_id is not None:
                            tool_events_by_id[tool_use_id] = ev
                    elif ev["kind"] == "command":
                        command_events_by_uuid[ev["uuid"]] = ev
                    elif ev["kind"] == "usage":
                        adapter.stamp_usage(ev, path)

                    if ev["kind"] == "todo":
                        # A snapshot SLOT, not a timeline row: the newest one
                        # wins and travels as the top-level ``todos`` key —
                        # independent of the page, so a list written 300
                        # events ago still shows on the first load.
                        latest_todo = ev
                        continue

                    if ev["kind"] == "tool_output":
                        # P1: live tool output is volatile by contract — the
                        # tool's own result is the history's truth.
                        continue

                    if ev["kind"] == "preview":
                        # Review #471 N3 + Folge-PR: previews are VOLATILE —
                        # live write their own previews/ file; this guard
                        # keeps LEGACY acp-preview transcript lines (files
                        # written before the switch) out of the history too.
                        continue

                    events.append(ev)

    total = len(events)
    if before_uuid is not None:
        cut = next((i for i, e in enumerate(events) if e.get("uuid") == before_uuid), None)
        if cut is None:
            page: list[dict[str, Any]] = []
            has_more = False
        else:
            start = max(0, cut - limit)
            page = events[start:cut]
            has_more = start > 0
    else:
        start = max(0, total - limit)
        page = events[start:]
        has_more = start > 0

    return {
        "events": page,
        "session": {"sessionId": session_id, "live": live, "startedAt": started_at},
        "hasMore": has_more,
        # Own top-level key, NOT into ``session``: ``session`` is occupied in
        # the frontend by sessionId/live/startedAt/aliveness. And deliberately
        # only here, not in the live tailer: that one joins at the end of the
        # file and must never scan a folder. The run list is a handshake value
        # — a subagent that starts AFTER loading only appears on the next
        # fetch.
        "subagentRuns": adapter.subagent_runs(path),
        # The session's newest todo snapshot (chat_todos.py) or ``None`` —
        # the whole file's, never just this page's. Live updates arrive as
        # ``kind: "todo"`` chat events from the tailer.
        "todos": latest_todo,
    }


def _result_text(content: Any) -> str:
    """A tool result as card text. A block list that carries pictures is
    flattened to its text blocks — ``str()`` of it would put kilobytes of
    base64 on the card (P2). Every other shape keeps its old rendering."""
    if isinstance(content, list) and any(
        isinstance(b, dict) and b.get("type") == "image" for b in content
    ):
        return "\n".join(
            b["text"] for b in content
            if isinstance(b, dict) and b.get("type") == "text" and isinstance(b.get("text"), str)
        )
    return str(content)


def _merge_tool_result(
    tool_event: dict[str, Any],
    tool_result: dict[str, Any],
    media: Any = None,
) -> None:
    """Merges an internal ``_tool_result`` event onto its matching ``tool``
    event (already looked up by ``toolUseId`` before this is called).

    ``media`` (P2, a ``chat_media.MediaContext``): stores the result's
    pictures and sets ``images`` = their references on the card. ``None``
    -> no pictures (fail closed); the bytes never reach the event either
    way. Disk + PIL work — the live tailer calls this in a thread."""
    content = tool_result.get("content")
    tool_event["result"] = _result_text(content)[:_RESULT_TRUNCATE_LEN]
    if media is not None and (tool_result.get("images") or tool_result.get("image_refs")):
        refs = media.collect(tool_result)
        if refs:
            tool_event["images"] = refs
    if tool_result.get("is_error"):
        tool_event["status"] = "error"
    # Helpers (subagents) this call started, with their state at launch —
    # Claude Code ``toolUseResult`` or omp ``details.progress``.
    helpers = clean_helpers(tool_result.get("helpers"))
    if helpers is not None:
        tool_event["helpers"] = helpers
    # Chat package P1 (ACP): the settled update carries the diff per edited
    # file and the final file locations. The +/− badge then counts the SAME
    # diff the card shows.
    diffs = tool_result.get("diffs")
    if diffs:
        tool_event["diffs"] = diffs
        tool_event["stats"] = stats_of(diffs)
    locations = tool_result.get("locations")
    if locations:
        merged = list(tool_event.get("locations") or [])
        for path in locations:
            if path not in merged:
                merged.append(path)
        tool_event["locations"] = merged


def _merge_command_result(command_event: dict[str, Any], command_result: dict[str, Any]) -> None:
    """Merges an internal ``_command_result`` event (from a
    ``<local-command-stdout>``/``<local-command-stderr>`` wrapper) onto its
    matching ``command`` event (already looked up by ``parentUuid`` before
    this is called)."""
    command_event["result"] = command_result.get("content")


def _compute_edit_stats(name: str, detail: dict[str, Any]) -> dict[str, int] | None:
    """Edit tool_use inputs carry ``old_string``/``new_string`` — a naive
    line count of each, not a real diff, but enough for a chat summary
    badge. None when neither field is present (e.g. Write's ``content``, or
    any non-Edit/Write tool)."""
    if name not in _STATS_TOOLS:
        return None
    old_string = detail.get("old_string")
    new_string = detail.get("new_string")
    if old_string is None and new_string is None:
        return None
    return {
        "additions": _count_lines(new_string),
        "deletions": _count_lines(old_string),
    }


def _count_lines(value: Any) -> int:
    if not value:
        return 0
    return str(value).count("\n") + 1


# ── Live tailing (I/O — background polling task, not pure) ──────────────────


_PANE_UNSET: object = object()


def _stable_prefix(a: str, b: str) -> str:
    """Common start of two readings up to the last whole word boundary —
    the part of the screen that has not moved between two polls. Word by word
    instead of line by line, so the preview grows like the text in the
    terminal and does not jump only every 168 characters."""
    n = 0
    for x, y in zip(a, b):
        if x != y:
            break
        n += 1
    prefix = a[:n]
    if n == len(a) == len(b):
        return prefix.rstrip()
    longer = a if len(a) > len(b) else b
    if n < min(len(a), len(b)) or not longer[n].isspace():
        # Diverged or in the middle of a word: back to the last word boundary.
        boundary = max(prefix.rfind(" "), prefix.rfind("\n"))
        prefix = prefix[: boundary + 1] if boundary >= 0 else ""
    return prefix.rstrip()


def preview_event(content: str, ts: str, data: Any) -> dict[str, Any]:
    """One preview snapshot -> the volatile ``preview`` chat event.

    The END of the snapshot is kept (``content[-limit:]``): the chat shows a
    running preview from its last lines, and keeping the head froze the
    preview once an answer passed the limit.

    ``data.block == "thinking"`` (the omp bridge marks a thought's preview,
    20.10.2026) adds ``block``, ``chars`` (the thought's full size — the
    snapshot itself carries only its end) and ``startedAt``, so the chat
    shows "Thinking · ≈N tokens · 1:45" instead of a fake answer. Any
    harness with a preview channel can set it; the event type stays one.
    """
    event: dict[str, Any] = {
        "kind": "preview",
        "uuid": None,
        "ts": ts,
        "text": content[-_RESULT_TRUNCATE_LEN:],
        "source": "acp",
    }
    if isinstance(data, dict) and data.get("block") == "thinking":
        event["block"] = "thinking"
        chars = data.get("chars")
        if isinstance(chars, int) and not isinstance(chars, bool) and chars >= 0:
            event["chars"] = chars
        started = data.get("startedAt")
        if isinstance(started, str) and started:
            event["startedAt"] = started[:40]
    return event


#: How much of a preview file's start identifies it (its first line begins
#: with a fresh entry id and timestamp).
_PREVIEW_HEAD_BYTES = 128


def _preview_identity(path: Path) -> dict[str, Any]:
    """Size, inode and first bytes of a preview file — the state a reader
    starting at the file's END needs to notice a later replacement."""
    try:
        st = path.stat()
        with open(path, "rb") as handle:
            head = handle.read(_PREVIEW_HEAD_BYTES)
    except OSError:
        return {"offset": 0, "head": b""}
    return {"offset": st.st_size, "ino": st.st_ino, "head": head}


def _read_preview_channel(state: dict[str, Any]) -> list[dict[str, Any]]:
    """One tick of the preview channel: read new lines of the ACP preview file
    and normalise them to ``kind: "preview", source: "acp"`` events.

    The omp-bridge ACP driver writes its volatile snapshots (follow-up PR to
    #471) into a sibling file of the session, NOT into the transcript JSONL —
    the tailer reads exactly this file here. Errors are never fatal: if the
    file is missing (native session, old state), the tick comes out empty.
    """
    path = state.get("path")
    if path is None:
        return []
    events: list[dict[str, Any]] = []

    def _restart(ino: int) -> None:
        state["offset"] = 0
        state["buffer"] = b""
        state["head"] = b""
        state["ino"] = ino

    def _read() -> None:
        try:
            st = path.stat()
        except OSError:
            return
        size = st.st_size
        # A new file (the bridge replaces the file per turn) is read from its
        # start: a smaller size, another inode, or another first line. Size
        # alone missed a new turn whose first write was already as long as
        # the old file — its first snapshot was skipped.
        if size < state["offset"] or state.get("ino", st.st_ino) != st.st_ino:
            _restart(st.st_ino)
        if size == state["offset"]:
            return
        try:
            with open(path, "rb") as handle:
                head = handle.read(_PREVIEW_HEAD_BYTES)
                known = state.get("head") or b""
                if known and head[: len(known)] != known[: len(head)]:
                    _restart(st.st_ino)
                state["head"] = head
                state["ino"] = st.st_ino
                handle.seek(state["offset"])
                chunk = handle.read()
        except OSError:
            return
        state["offset"] += len(chunk)
        state["buffer"] += chunk
        *lines, state["buffer"] = state["buffer"].split(b"\n")
        for raw in lines:
            line = raw.decode("utf-8", errors="replace").strip()
            if not line:
                continue
            try:
                d = json.loads(line)
            except (json.JSONDecodeError, ValueError):
                continue
            if not isinstance(d, dict) or d.get("type") != "custom_message":
                continue
            content = d.get("content")
            ts = d.get("timestamp")
            if not isinstance(content, str) or not content:
                continue
            if d.get("customType") == "acp-tool-output":
                # P1: a running tool's output so far — its own volatile
                # event, keyed by the tool call, never the text preview slot.
                data = d.get("data") if isinstance(d.get("data"), dict) else {}
                tool_use_id = data.get("toolCallId")
                if isinstance(tool_use_id, str) and tool_use_id:
                    events.append({
                        "kind": "tool_output",
                        "uuid": None,
                        "ts": ts if isinstance(ts, str) else datetime.now(timezone.utc).isoformat(),
                        "toolUseId": tool_use_id,
                        "text": content[:_RESULT_TRUNCATE_LEN],
                    })
                continue
            events.append(preview_event(
                content,
                ts if isinstance(ts, str) else datetime.now(timezone.utc).isoformat(),
                d.get("data"),
            ))

    # Blocking file I/O off the event loop — same rule as every other disk
    # read in the tailer loop.
    # (asyncio.to_thread happens at the call site; this inner function is
    # deliberately synchronous for testability.)
    _read()
    return events


class PreviewChannelTail:
    """Follows the preview channel (``adapter.preview_channel``) of ONE
    session file: the volatile ``preview`` / ``tool_output`` events of the
    answer being written.

    One reader for every live view of a chat — the agent's own chat
    (``ChatTailerManager``) and a further chat (``chat_live``) — so both
    stream the answer the same way. ``poll`` is one tick: the channel is
    resolved again every tick, because the bridge may start a new preview
    file (a new turn, a resumed session), and a newly found file is read
    from its END — a fresh viewer must not replay the snapshots of an
    answer that already ended (operator finding 16.09.2026); the next
    snapshot of a running turn is a full picture anyway. A harness without
    a channel (``preview_channel is None``) yields nothing. Never raises
    for a missing or unreadable file."""

    def __init__(self, adapter: Any, allowed: Any = None) -> None:
        self._resolve = getattr(adapter, "preview_channel", None)
        #: ADR-110 §7 emit point 2: the place's seal state, verbatim — a
        #: preview file is read without the adapter's parser, so the poll
        #: seals its events itself (strict).
        self._sealed = getattr(adapter, "sealed", None)
        #: Optional gate for a resolved preview file (``chat_live``: inside
        #: the agent's folder and allowed by the harness).
        self._allowed = allowed
        self._path: Path | None = None
        self._state: dict[str, Any] | None = None

    def reset(self) -> None:
        """Forget the file (the session changed); the next tick resolves anew."""
        self._path = None
        self._state = None

    async def poll(self, session_path: Path) -> list[dict[str, Any]]:
        from app.services.neutralise import seal_event

        seal_event(self._sealed, None)  # strict on every tick
        if self._resolve is None:
            return []
        resolved = await asyncio.to_thread(self._resolve, session_path)
        if resolved is not None and self._allowed is not None:
            if not await asyncio.to_thread(self._allowed, resolved):
                resolved = None
        if resolved != self._path:
            self._path = resolved
            if resolved is None:
                self._state = None
            else:
                ident = await asyncio.to_thread(_preview_identity, resolved)
                self._state = {"path": resolved, "buffer": b"", **ident}
        if self._state is None:
            return []
        events = await asyncio.to_thread(_read_preview_channel, self._state)
        return [seal_event(self._sealed, e) for e in events]


class ChatTailerManager:
    """Refcounted, per-agent background poller that follows a live Claude
    Code transcript and republishes each new line as a ``chat_event`` SSE
    frame on ``RedisKeys.agent_chat_channel(agent_id)``.

    One asyncio task per agent, shared across every connected SSE client for
    that agent (``acquire``/``release`` refcount it) — N browser tabs on the
    same agent's chat never spawn N pollers. The task is cancelled the moment
    the last client disconnects, so an agent nobody is watching costs nothing.

    Applies the same merge/skip semantics as ``read_history``: an internal
    ``_tool_result`` event is never published on its own — instead, when it
    arrives, the already-published ``tool`` event (matched by ``toolUseId``)
    is mutated in place and *republished* under the same ``uuid``/
    ``toolUseId``, so the frontend reducer replaces its existing tool card
    instead of appending a second one.
    """

    # The tick only stat()s the transcript and reads when it grew, so it
    # costs almost nothing (measured 01.09.2026: the CLI writes a finished
    # assistant block in one go; after that, this tick alone decided how long
    # the screen still showed nothing).
    #
    # 0.1 s (04.12.2026, was 0.3 s): the ACP preview now arrives about every
    # 0.1 s (omp-bridge ``PREVIEW_INTERVAL_S``); a 0.3 s tick would bundle two
    # or three snapshots and show the words in bursts again. The tick stays
    # cheap: one ``stat`` of the transcript and a glob over the small
    # ``previews/`` folder (measured live: 0.13 ms). Only the session search
    # (``find_active_session``, measured live: 11 ms for an omp agent) is
    # expensive, so it keeps its OWN pace (``ROLLOVER_SCAN_INTERVAL_SECONDS``),
    # every 0.3 s as before.
    POLL_INTERVAL = 0.1

    # How often the tailer looks for a newer session (rollover). Its own
    # pace, so the faster tick does not triple the expensive search.
    ROLLOVER_SCAN_INTERVAL_SECONDS = 0.3

    # How often the terminal-screen preview (``_pump_preview``, the pane
    # stream of a harness without a preview channel) is read and rendered.
    # Its own pace, unchanged at 0.3 s: rendering the emulator costs 1-7 ms
    # per call on a 168x45 screen, and its "two readings agree" debounce is
    # tuned to readings 0.3 s apart — the faster tick must change neither.
    PANE_PREVIEW_INTERVAL_SECONDS = 0.3

    # Pane probe: roughly every 2 seconds, measured in SECONDS instead of poll
    # passes. Counted in ticks, the first state report moved with every changed
    # poll tick — whoever opened the chat only saw the status after N × tick.
    # The probe is a docker-exec round trip (measured 50 ms): the first one runs
    # immediately, after that the time tick suffices.
    STATE_PROBE_INTERVAL_SECONDS = 2.0

    # How often the tailer re-reads the bound runtime's context window (a small
    # DB query, only on the probe tick). A runtime switch takes ten seconds and
    # more anyway; the ring does not need faster.
    RUNTIME_WINDOW_REFRESH_SECONDS = 15.0

    # A transcript that hasn't grown in this long reads as idle for the
    # Boss/host fallback (no pane to capture) and as the transcript_active
    # signal parse_pane_state uses to disambiguate an input-prompt marker
    # (still typing vs. waiting).
    STATE_ACTIVE_WINDOW_SECONDS = 20

    def __init__(self) -> None:
        self._refcounts: dict[str, int] = {}
        self._tasks: dict[str, asyncio.Task] = {}
        #: Agent row per running tailer — ``release`` needs it to switch the
        #: terminal stream off again.
        self._agents: dict[str, Any] = {}
        # Last published state per agent. ``state`` only goes over the channel on
        # CHANGE — a client joining later (the phone while the desktop is open)
        # saw "status unclear" until the next change, for a long tool phase
        # minutes long (04.09.2026). The router gives it this state immediately.
        self._last_states: dict[str, dict[str, Any]] = {}

    async def acquire(self, agent_id: str, path: Path, agent: Any | None = None) -> None:
        """Registers one more client for ``agent_id``. Starts the poll task
        if this is the first client; otherwise just bumps the refcount — the
        already-running task keeps tailing from wherever it is.

        ``agent`` (optional) is threaded through to the pane-state probe —
        it's the only place in the tailer that needs the Agent row itself
        (for ``capture_pane``'s runtime/slug lookup) rather than just a path.
        None disables the probe entirely (no state events published), which
        is also how the raw ``ChatTailerManager`` unit tests exercise the
        tailer without a DB-backed Agent.

        The starting offset is stat()'d HERE, synchronously, rather than as
        the first line of ``_run`` — a freshly created task doesn't actually
        start executing until the event loop regains control (the caller's
        next ``await``), so if the size were read inside the task body, a
        caller that writes to the file right after ``acquire()`` returns
        (with no intervening await) would race it: the task would only get
        scheduled after that write and seed from the wrong (post-write)
        size. Reading it here, before the task is even created, closes that
        window."""
        count = self._refcounts.get(agent_id, 0)
        self._refcounts[agent_id] = count + 1
        if count == 0:
            try:
                initial_offset = path.stat().st_size
            except OSError:
                initial_offset = 0
            # For switching the terminal stream off at the last client:
            # ``release`` only gets the agent_id, not the agent row.
            if agent is not None:
                self._agents[agent_id] = agent
            self._tasks[agent_id] = asyncio.create_task(
                self._run(agent_id, path, initial_offset, agent)
            )

    def last_state(self, agent_id: str) -> dict[str, Any] | None:
        """The most recently published ``state`` of this agent — None if
        no tailer is running or no probe has run yet."""
        return self._last_states.get(agent_id)

    async def release(self, agent_id: str) -> None:
        """Drops one client for ``agent_id``. Cancels and awaits the poll
        task once the last client releases."""
        count = self._refcounts.get(agent_id, 0)
        if count <= 1:
            self._refcounts.pop(agent_id, None)
            task = self._tasks.pop(agent_id, None)
            if task is not None:
                task.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await task
            # The terminal stream only runs while someone is watching. Without
            # switching it off tmux would keep writing into a file nobody reads.
            self._last_states.pop(agent_id, None)
            agent = self._agents.pop(agent_id, None)
            if agent is not None:
                from app.services import pane_stream

                with contextlib.suppress(Exception):
                    await pane_stream.stop(agent)
        else:
            self._refcounts[agent_id] = count - 1

    async def _run(
        self,
        agent_id: str,
        initial_path: Path,
        initial_offset: int,
        agent: Any | None = None,
    ) -> None:
        from app.services.transcript_adapters import adapter_for

        # The agent's harness decides HOW to read (parser, dedup field, session
        # search, pane rules). ``agent`` is only None in tests — then the Claude
        # adapter applies as before.
        #
        # The bound runtime's context window rides along into the parser
        # (as on the history page, agent_chat._resolve_transcript_path) —
        # otherwise the live stream would again show the window the harness only
        # BELIEVES (Hermes 22.10.2026: 202,752 instead of 1,048,576), and
        # exactly this wrong number also ended up in the shared observed map
        # below. Read at start and re-read afterwards on the probe tick
        # (``RUNTIME_WINDOW_REFRESH_SECONDS``): Hermes keeps its ACP session
        # across the bridge restart of a runtime switch (``restart()`` reloads
        # it) — so this tailer keeps running, and without re-reading the ring
        # would show the OLD runtime's window until the last viewer
        # disconnects (review #939).
        from app.services.runtime_window import (
            agent_runtime_window,
            current_agent_runtime_window,
        )
        from app.services.transcript_adapters import bind_runtime_window

        base_adapter = adapter_for(agent)
        runtime_window = await agent_runtime_window(agent)
        adapter = bind_runtime_window(base_adapter, runtime_window)
        last_window_check = time.monotonic()
        # ``new_parser`` may READ the session file to load its initial state
        # (omp: ``seed_from`` reads the whole file, so the tailer joining at the
        # end of the file knows the effort level from the session START). That
        # is a disk read like any other in this loop and therefore belongs in a
        # thread — otherwise the entire FastAPI loop stands still while a long
        # transcript is being read (once per agent on the first SSE connect).
        parse_line = await asyncio.to_thread(adapter.new_parser, initial_path)
        channel = RedisKeys.agent_chat_channel(agent_id)
        # omp stores its sessions one level deep in per-cwd folders, so the
        # rollover scan has to run over the ROOT, not over the folder of the
        # current file.
        tdir = adapter.session_scan_root(initial_path)
        current_path = initial_path
        tick = 0
        last_pane_state: dict[str, Any] | None = None
        # Seeded from the file's size AT ACQUIRE TIME — NOT 0 — so a first
        # connect (or a refcount 0->1 cycle) tails only new lines instead of
        # re-reading and re-broadcasting the entire existing transcript as
        # live events (which would duplicate everything /chat/history
        # already returned). See acquire()'s docstring for why this is
        # computed there and passed in rather than stat'd here.
        offset = initial_offset
        buffer = b""
        tool_events_by_id: dict[str, dict[str, Any]] = {}
        command_events_by_uuid: dict[str, dict[str, Any]] = {}
        # Fetched once per task lifetime (not per tick — the observed map
        # changes rarely; a long-lived tailer task tolerating some staleness
        # here matches every other TTL-cache in this adapter). A fresh
        # observation THIS session writes below is visible to THIS task
        # immediately regardless (kept in sync locally, see the usage-event
        # branch), so staleness only affects observations from OTHER
        # sessions/agents that happened after this task started.
        # get_observed_model_windows() is itself fail-silent (-> {}).
        observed_windows = await get_observed_model_windows()
        # Cleared on session rollover (below) — bounded by one session's
        # lifetime, not by an explicit cap.
        seen_uuids: set[str] = set()
        # Dedup guard for the rejected-rollover warning below — without it a
        # disallowed newest-mtime file that keeps existing (e.g. Mark's own
        # personal session sitting in Boss's transcript dir) would log once
        # per poll tick forever.
        rejected_rollover_path: Path | None = None

        last_probe_at = 0.0  # 0.0 = never -> the first probe runs at once
        last_scan_at = 0.0  # same: the first session search runs at once
        last_pane_at = 0.0  # same: the first screen reading runs at once

        # ── Fresh session without a file (omp ``/new``) ──────────────────
        # omp creates no file on ``/new``; only the terminal shows the switch
        # (``✔ New session started``). The marker in the pane is counted — it
        # stays there for a long time after an earlier ``/new``, so only an
        # INCREASE counts. ``None`` = no probe has run yet; the first reading is
        # the zero line, otherwise the chat would be emptied on every open.
        # ``stale_path`` holds on to the old file, so lines that still land
        # there do not drip into the new session.
        marker_count: int | None = None
        stale_path: Path | None = None

        # ── Preview channel (ACP, follow-up to #471) ─────────────────────
        # The omp-bridge ACP driver writes its volatile preview snapshots to
        # a sibling file of the session (``previews/``), not into the
        # transcript JSONL. ``PreviewChannelTail`` resolves that file from
        # the active session's path; a harness without a channel of its own
        # (``preview_channel is None``) keeps the pane stream only.
        preview_tail = PreviewChannelTail(adapter)

        # ── Live preview from the terminal stream ────────────────────────
        # The transcript only gets an assistant block when it is finished
        # (measured: seven seconds of silence in the file while the text runs in
        # the terminal). The pane stream has it immediately. It is the optional
        # extra: if something fails here, only the preview drops out.
        preview_state = await self._start_preview(agent)
        if preview_state is not None:
            # The tailer joins at the end of the file and therefore knows no
            # anchor — on opening, the preview showed the WHOLE screen, i.e. the
            # finished old answer once more, at status idle (SSE capture of the
            # omp agent 04.09.2026). The anchor therefore comes from the last
            # message the transcript already has.
            preview_state["anchor"] = await asyncio.to_thread(
                _last_message_anchor, current_path, adapter
            )
        # Created right before the loop so the ``finally`` below always
        # ends its writer.
        # MC's own chat record (ADR-103): every published event is also
        # written to the DB, in the background — ``None`` while the flag is
        # off, and then this tailer behaves exactly as before.
        from app.services import chat_record

        recorder = chat_record.live_recorder_for(agent, adapter, initial_path)
        try:
            while True:
                await asyncio.sleep(self.POLL_INTERVAL)
                tick += 1

                # Preview channel (ACP): every new line of the preview file
                # is a volatile event of its own — no dedup (uuid None), the
                # file itself is the order. The file is resolved again EVERY
                # tick (a directory glob), not only on rollover/start, because
                # the bridge may start a new preview file.
                for p_ev in await preview_tail.poll(current_path):
                    await sse.broadcast(channel, "chat_event", p_ev)

                try:
                    now = time.monotonic()
                    if (
                        preview_state is not None
                        and now - last_pane_at >= self.PANE_PREVIEW_INTERVAL_SECONDS
                    ):
                        last_pane_at = now
                        await self._pump_preview(channel, preview_state)
                    probe_due = (now - last_probe_at) >= self.STATE_PROBE_INTERVAL_SECONDS
                    if agent is not None and probe_due:
                        last_probe_at = now
                        if now - last_window_check >= self.RUNTIME_WINDOW_REFRESH_SECONDS:
                            last_window_check = now
                            fresh_window = await current_agent_runtime_window(agent)
                            if fresh_window != runtime_window:
                                logger.info(
                                    "chat tailer: runtime window of %s changed %s -> %s",
                                    agent_id, runtime_window, fresh_window,
                                )
                                runtime_window = fresh_window
                                # Rollover parsers come with the new window from
                                # now on; the running one gets it directly
                                # (only the omp parser has the hook).
                                adapter = bind_runtime_window(base_adapter, runtime_window)
                                setter = getattr(parse_line, "set_runtime_window", None)
                                if callable(setter):
                                    setter(runtime_window)
                        # The probe runs every few seconds anyway — the stream
                        # is checked along with it here (container restart).
                        if preview_state is not None:
                            await self._rearm_preview(preview_state)
                        pane_text = await capture_pane(agent)
                        new_state = await self._compute_pane_state(
                            agent, current_path, adapter, pane_text=pane_text
                        )
                        if new_state != last_pane_state:
                            last_pane_state = new_state
                            self._last_states[agent_id] = new_state
                            await sse.broadcast(
                                channel, "chat_event", {"kind": "state", **new_state}
                            )

                        marker = getattr(adapter, "fresh_session_pane_marker", None)
                        if marker and pane_text is not None:
                            count = pane_text.count(marker)
                            if marker_count is not None and count > marker_count:
                                fresh_session.mark(agent_id)
                                stale_path = current_path
                                seen_uuids = set()
                                tool_events_by_id = {}
                                command_events_by_uuid = {}
                                await sse.broadcast(
                                    channel, "chat_event",
                                    {"kind": "session_changed", "aliveness": "active"},
                                )
                            marker_count = count

                    active = None
                    if now - last_scan_at >= self.ROLLOVER_SCAN_INTERVAL_SECONDS:
                        last_scan_at = now
                        try:
                            active = await asyncio.to_thread(adapter.find_active_session, tdir)
                        except OSError:
                            active = None
                    if active is not None and self._is_genuine_rollover(
                        adapter, active[0], current_path
                    ):
                        # Re-run the same Boss privacy gate the SSE handshake
                        # enforces at connect time (agent_chat.py:80) — a
                        # rollover mid-stream is a second, later "which file
                        # may this agent publish" decision and must not
                        # bypass it (review finding I-1). ``agent`` is only
                        # ``None`` in tests that don't exercise the gate; the
                        # real caller (acquire(), agent_chat.py:121) always
                        # passes it. ``transcript_allowed`` does blocking file
                        # I/O (opens the file, scans up to 20 lines) and this
                        # branch re-runs it every tick for as long as the
                        # rejected file stays newest — to_thread it, same
                        # rule as every other disk read in this loop.
                        allowed = True
                        if agent is not None:
                            allowed = await asyncio.to_thread(
                                adapter.transcript_allowed, agent, active[0]
                            )
                        if not allowed:
                            if active[0] != rejected_rollover_path:
                                rejected_rollover_path = active[0]
                                logger.warning(
                                    "chat tailer: rollover to %s rejected by "
                                    "transcript_allowed (agent_id=%s) — keeping "
                                    "current session %s",
                                    active[0], agent_id, current_path,
                                )
                            # Do NOT switch — keep tailing current_path below.
                        else:
                            rejected_rollover_path = None
                            current_path = active[0]
                            stale_path = None
                            # Resolve the preview channel again (new session
                            # -> new preview file); the next tick starts at
                            # its end.
                            preview_tail.reset()
                            offset = 0
                            buffer = b""
                            tool_events_by_id = {}
                            command_events_by_uuid = {}
                            seen_uuids = set()
                            last_pane_state = None
                            # Fresh parser: its state (with omp the effort
                            # level) belongs to the OLD session. The NEW file
                            # is read from offset 0, so it needs no default
                            # from it either.
                            parse_line = adapter.new_parser()
                            # aliveness is hardcoded "active" here rather than
                            # a fresh resolve_aliveness() call: a rollover
                            # only fires for a file find_active_session JUST
                            # confirmed is the newest, freshly written — by
                            # construction its mtime is within the live
                            # window, so an extra async round trip would only
                            # re-derive what's already known for free.
                            await sse.broadcast(
                                channel, "chat_event",
                                {"kind": "session_changed", "aliveness": "active"},
                            )
                            continue

                    if stale_path is not None and current_path == stale_path:
                        # The session is already new in the terminal, the file
                        # for it is still missing — whatever still lands in the
                        # old one does not belong in the chat.
                        continue

                    try:
                        new_offset, chunk = await asyncio.to_thread(
                            _read_new_chunk, current_path, offset
                        )
                    except OSError:
                        # File disappeared (rotated/deleted mid-session) —
                        # state is unknown, but the directory keeps getting
                        # polled so a replacement (or the same path
                        # reappearing) is picked up.
                        continue

                    if chunk is None:
                        continue

                    offset = new_offset
                    buffer += chunk
                    lines = buffer.split(b"\n")
                    buffer = lines.pop()  # last element: partial line (or b"") — held for next tick

                    for raw_bytes in lines:
                        raw_line = raw_bytes.decode("utf-8", errors="replace").strip()
                        if not raw_line:
                            continue

                        entry_uuid = adapter.peek_entry_id(raw_line)
                        if entry_uuid is not None:
                            if entry_uuid in seen_uuids:
                                continue
                            seen_uuids.add(entry_uuid)

                        for ev in parse_line(raw_line, observed_windows):
                            if ev["kind"] == "_tool_result":
                                tool_ev = tool_events_by_id.pop(ev.get("tool_use_id"), None)
                                if tool_ev is not None:
                                    # P2: storing pictures is disk + PIL work
                                    # -> thread, like every disk read here.
                                    media = chat_media.context_for(agent, current_path)
                                    await asyncio.to_thread(_merge_tool_result, tool_ev, ev, media)
                                    await sse.broadcast(channel, "chat_event", tool_ev)
                                    if recorder is not None:
                                        recorder.record(current_path, tool_ev, republish=True)
                                continue

                            if ev["kind"] == "_command_result":
                                cmd_ev = command_events_by_uuid.pop(ev.get("parent_uuid"), None)
                                if cmd_ev is not None:
                                    _merge_command_result(cmd_ev, ev)
                                    await sse.broadcast(channel, "chat_event", cmd_ev)
                                    if recorder is not None:
                                        recorder.record(current_path, cmd_ev, republish=True)
                                continue

                            if ev["kind"] == "tool":
                                stats = stats_of(ev.get("diffs") or []) or _compute_edit_stats(
                                    ev["name"], ev["detail"]
                                )
                                if stats is not None:
                                    ev["stats"] = stats
                                tool_use_id = ev.get("toolUseId")
                                if tool_use_id is not None:
                                    tool_events_by_id[tool_use_id] = ev
                            elif ev["kind"] == "command":
                                command_events_by_uuid[ev["uuid"]] = ev
                            elif ev["kind"] == "usage":
                                # Sync file I/O (stat + read of the statusline
                                # state file) -> to_thread, same rule as
                                # _read_new_chunk above: the event loop never
                                # blocks on disk. current_path is re-derived
                                # per event (not hoisted) since a rollover mid-
                                # tick swaps it.
                                await asyncio.to_thread(
                                    adapter.stamp_usage, ev, current_path
                                )
                                # A fresh statusline read (source=="cli") is
                                # ground truth for THIS model's window right
                                # now — feed it into the shared observed map
                                # (harness_catalog round) so every other
                                # agent's estimate benefits too, and update
                                # this task's own local copy immediately
                                # rather than waiting for the next re-fetch
                                # (there isn't one — see the fetch-once
                                # comment above).
                                if (
                                    ev.get("source") == "cli"
                                    and ev.get("model")
                                    and ev.get("contextWindow")
                                ):
                                    observed_windows[ev["model"]] = ev["contextWindow"]
                                    await observe_model_window(ev["model"], ev["contextWindow"])

                            if ev["kind"] in ("message", "preview") and preview_state is not None:
                                # The last paragraph of the message is the
                                # mark: what is on the screen AFTER it, the
                                # transcript does not have yet (live gate
                                # 01.09.2026: without a mark the preview carried
                                # the whole screen including old turns and,
                                # after the finished answer, the same answer
                                # again).
                                anchor = PanePreview.anchor_from(ev.get("text") or "")
                                if anchor:
                                    preview_state["anchor"] = anchor
                                    preview_state["last_sent"] = ""
                                    preview_state["pending"] = None

                            await sse.broadcast(channel, "chat_event", ev)
                            if recorder is not None:
                                recorder.record(current_path, ev)
                except asyncio.CancelledError:
                    raise
                except Exception:
                    # A single bad iteration (e.g. a transient Redis error in
                    # sse.broadcast) must not silently kill the task while
                    # clients stay connected — log and keep tailing.
                    logger.error(
                        "chat tailer: poll iteration failed for agent %s", agent_id, exc_info=True
                    )
        finally:
            # A silently dead tailer looks identical to "no new events yet"
            # from the outside — make every exit visible.
            logger.warning("chat tailer loop exited (agent_id=%s)", agent_id)
            if recorder is not None:
                # The writer drains what is queued, then ends on its own.
                recorder.close()

    @staticmethod
    def _is_genuine_rollover(adapter: Any, new_path: Path, current_path: Path) -> bool:
        """True when ``new_path`` (``find_active_session``'s latest pick) is
        a DIFFERENT logical session than ``current_path`` — not merely a
        sibling file carrying the SAME conversation under a different name.

        Plain path equality used to be the whole check, which worked for
        Claude Code (one file per session, filename == session uuid) but
        broke for an ACP/headless omp agent (Operator-Befund 04.10.2026):
        under ``OMP_DRIVER=acp`` the native omp CLI and the ACP bridge's own
        sink (``docker/omp-bridge/acp_chat_events.ChatEventSink`` — "the
        same shape omp writes", by its own docstring) each write their OWN
        ``.jsonl`` file for the SAME session into the SAME per-cwd folder,
        both carrying the same session uuid in their name but a differently
        precise timestamp prefix. Both keep growing independently through a
        long multi-tool-call turn, so "the newest file" can legitimately
        flip between the two every few seconds without the session ever
        changing — and every flip used to broadcast a real-but-wrong
        ``session_changed``, which the frontend reducer treats as a genuine
        rollover and wipes `usage`/the message list for (correct for a REAL
        rollover like ``/clear``, wrong here): the context-ring next to the
        model chip blinked out and back in sync with it, live-reproduced in
        a browser against a running omp/ACP agent's turn.

        ``adapter.session_id_for`` resolves the embedded, harness-aware
        session id (default: the full stem, i.e. unchanged behaviour for
        Claude Code, where the stem already IS the session uuid); omp's own
        adapter overrides it to strip the timestamp prefix first. Fast path
        first (identical path is trivially not a rollover, and skips the
        session_id_for calls entirely) before the harness-aware compare."""
        if new_path == current_path:
            return False
        if adapter.session_id_for(new_path) != adapter.session_id_for(current_path):
            return True
        # Same session, other file: only the one-way move onto the file the
        # harness prefers (omp/ACP: the bridge sink's file, which alone
        # carries question cards and chat errors — P3 live test 13.10.2026).
        preferred = getattr(adapter, "preferred_sibling", None)
        return bool(preferred and preferred(new_path, current_path))

    @staticmethod
    def _transcript_suggests_turn_ended(path: Path) -> bool:
        """True if the last content line of the transcript is the agent's
        FINAL answer — then the turn is over, however fresh the file is.

        Operator finding (18.08.2026 at night): after the turn ended the status
        line kept spinning the working verbs for up to ~20s, because the
        working/idle disambiguation hung solely on the file age
        (STATE_ACTIVE_WINDOW_SECONDS) — but the fresh mtime came precisely
        from the FINAL answer.

        The first version read "assistant line WITHOUT tool_use = turn ended".
        That was measured against an invented file shape. Real Claude Code
        transcripts write EVERY content block as a SEPARATE line — re-measured
        on two real files (20.08.2026): the block-type sets were exclusively
        ('tool_use',)=119, ('thinking',)=101, ('text',)=89, NEVER mixed. So
        every thinking line and every intermediate-text line counted as a turn
        end: 245 verdicts over both files, of which 182 wrong (the next line
        continued the same turn). Visible live as the status line jumping
        between "Ready" and "Working", as a "Not confirmed" warning in the
        chat — and, most expensively, as a defeated busy pre-check of
        ``_set_effort_boss``, which then typed /effort into a WORKING boss.

        The real turn end is in ``message.stop_reason``: "tool_use" as long as
        it goes on, "end_turn" on the last API response. All lines of ONE
        response carry the same stop_reason, so end_turn alone is not enough —
        a TEXT block is additionally required, because the answer ends with its
        text, not with the thinking before it. Re-measured against the same two
        files: 17 verdicts, 0 wrong.

        Everything else (user/tool_result, assistant WITH tool_use, subagent
        lines, missing stop_reason, metadata, unreadable giant line)
        deliberately lets the old mtime behaviour apply — only the wrong
        trailing run is removed, the redraw-gap safeguard stays.

        Synchronous and cheap (a tail read of max 256KB per probe tick);
        the caller wraps it in asyncio.to_thread. Fail-silent -> False."""
        try:
            size = path.stat().st_size
            with open(path, "rb") as f:
                f.seek(max(0, size - 262_144))
                tail = f.read()
            lines = [ln for ln in tail.split(b"\n") if ln.strip()]
            if not lines:
                return False
            # Backwards to the last CONTENT line: after the answer Claude Code
            # still writes system lines (stop-hook log, turn-duration metadata
            # with durationMs/messageCount — seen live on the first measuring
            # run of this fix, which failed precisely on that). Only
            # user/assistant carry the turn semantics; everything else is
            # skipped. The scan is bounded — somewhere in the last 50 lines the
            # semantics are always found, otherwise the mtime behaviour applies
            # conservatively. lines[0] can be a truncated line remainder (chunk
            # boundary): unparseable -> simply an older line, stop.
            for raw in list(reversed(lines))[:50]:
                try:
                    entry = json.loads(raw.decode("utf-8", errors="replace"))
                except Exception:
                    return False
                etype = entry.get("type")
                if etype not in ("user", "assistant"):
                    continue
                if etype != "assistant":
                    return False
                if entry.get("isSidechain"):
                    # A subagent only ends ITS turn — nothing is proven about
                    # the main turn.
                    return False
                message = entry.get("message") or {}
                content = message.get("content")
                if not isinstance(content, list):
                    return False
                types = {b.get("type") for b in content if isinstance(b, dict)}
                if "tool_use" in types:
                    return False
                if message.get("stop_reason") != "end_turn":
                    return False
                return "text" in types
            return False
        except Exception:
            return False

    async def _start_preview(self, agent: Any | None) -> dict[str, Any] | None:
        """Switches the terminal stream on and creates the emulator.

        The return value is the state ``_pump_preview`` keeps updating — or
        None if this agent has no stream (host agents) or switching it on
        failed. Errors are never fatal here.
        """
        if agent is None:
            return None
        try:
            from app.services import pane_stream

            path = await pane_stream.start(agent)
            if path is None:
                return None
            cols, rows = await pane_stream.pane_size(agent)
            return {
                "path": path, "offset": 0, "screen": PanePreview(cols, rows),
                "last_sent": "", "pending": None,
                # Last line the transcript already has (see tailer):
                # the preview only shows what is on the screen after it.
                "anchor": "",
                # For the send anchor (agent_chat_input.pop_last_sent).
                "agent_id": str(getattr(agent, "id", "") or ""),
                # For re-arming the stream (_rearm_preview).
                "agent": agent,
                # The place's seal state, read once (ADR-110 §7, strict).
                "sealed": getattr(agent, "sealed", None),
            }
        except Exception:  # noqa: BLE001
            logger.warning("preview: start failed", exc_info=True)
            return None

    async def _rearm_preview(self, state: dict[str, Any]) -> None:
        """Switches the stream back on if a container restart cut it —
        and throws away the frozen image.

        A runtime switch restarts the container; the new tmux server no longer
        knows the ``pipe-pane``. The emulator stayed on the last image before
        the restart, the operator's new question was never in it, ``text_after``
        found no anchor and showed the WHOLE old history until the transcript
        took over (06.09.2026, omp agent). The anchor stays: it comes from the
        transcript or the send event, not from the image. Errors are never
        fatal — then the old behaviour remains.
        """
        agent = state.get("agent")
        if agent is None:
            return
        try:
            from app.services import pane_stream

            path = await pane_stream.ensure(agent)
        except Exception:  # noqa: BLE001
            logger.warning("preview: Strom-Pruefung fehlgeschlagen", exc_info=True)
            return
        if path is None:
            return
        logger.info("preview: Strom neu eingeschaltet (agent=%s)", state.get("agent_id"))
        state["path"] = path
        state["offset"] = 0
        state["screen"] = state["screen"].fresh()
        state["pending"] = None
        state["last_sent"] = ""
        state["settled"] = None

    async def _pump_preview(self, channel: str, state: dict[str, Any]) -> None:
        """Reads what the stream grew by and sends the preview.

        Called every ``PANE_PREVIEW_INTERVAL_SECONDS`` (0.3 s), not every
        tailer tick. Rules, all from measurements:

        * Only what TWO readings have in common is sent. Freezing the stream
          mid-redraw — which every poll does — shows a half-overwritten line
          for a moment. One reading of delay (0.3 s) spares the reader the
          flicker.
        * No render without news: once two readings agreed and no new bytes
          came (and the anchor did not move), the screen is not rendered
          again — a render costs 1-7 ms on the event loop.
        * Never a dedup id: the preview does not compete with the
          transcript, it is replaced by it.
        """
        path: Path = state["path"]

        def _read() -> bytes:
            try:
                size = path.stat().st_size
            except OSError:
                return b""
            if size < state["offset"]:      # Datei wurde geleert -> von vorn
                state["offset"] = 0
                state["screen"] = state["screen"].fresh()
            if size == state["offset"]:
                return b""
            with open(path, "rb") as handle:
                handle.seek(state["offset"])
                chunk = handle.read()
            state["offset"] += len(chunk)
            return chunk

        # If the operator has just typed something, THAT is the anchor — with
        # omp the transcript only knows the message at the end of the turn, and
        # until then the preview showed the whole old history (03.09.2026).
        # And a send event is the moment to check the stream: if the container
        # restarted in between, it is dead (06.09.2026).
        if state.get("agent_id"):
            from app.services.agent_chat_input import pop_last_sent

            sent = pop_last_sent(state["agent_id"])
            if sent:
                anchor = PanePreview.anchor_from(sent)
                if anchor:
                    state["anchor"] = anchor
                await self._rearm_preview(state)

        chunk = await asyncio.to_thread(_read)
        anchor = state.get("anchor") or ""
        if chunk:
            state["screen"].feed(chunk)
        elif state.get("settled") == (state["offset"], anchor):
            return  # nothing new since two readings agreed: no render
        text = (state["screen"].text_after(anchor) if anchor else state["screen"].text()).strip()
        if not text:
            if not chunk:
                state["settled"] = (state["offset"], anchor)
            return
        previous, state["pending"] = state["pending"], text
        # What is sent is what two readings have IN COMMON, up to the last whole
        # word boundary. With a quiet screen that is the whole text; with a
        # running stream everything except the word that is just forming.
        # Waiting until two readings are EQUAL did not work live: a model at
        # 50 t/s changes the screen on every poll, the preview stayed silent for
        # 20 s (02.09.2026).
        if previous is None:
            return
        if previous == text and not chunk:
            state["settled"] = (state["offset"], anchor)
        stable = text if previous == text else _stable_prefix(previous, text)
        if not stable or stable == state["last_sent"]:
            return

        state["last_sent"] = stable
        text = stable
        from app.services.neutralise import seal_event

        # The terminal-screen preview is read without the adapter's parser:
        # it seals itself, like the preview channel (ADR-110 §7, strict).
        await sse.broadcast(
            channel,
            "chat_event",
            seal_event(state.get("sealed"), {
                "kind": "preview",
                "uuid": None,
                "ts": datetime.now(timezone.utc).isoformat(),
                "text": text,
                "source": "pane",
            }),
        )

    async def _compute_pane_state(
        self,
        agent: Any,
        current_path: Path,
        adapter: Any | None = None,
        *,
        pane_text: str | None | object = _PANE_UNSET,
    ) -> dict[str, Any]:
        """One probe tick's worth of state classification (A6). Computes
        ``transcript_active`` from the current session file's mtime (used
        both as ``parse_pane_state``'s disambiguation signal and as the
        entire signal for agents ``capture_pane`` can't reach), then either
        parses a captured pane snapshot or falls back to the mtime-only
        heuristic for Boss/host agents — which, per the design brief, must
        never report ``permission_prompt`` since there's no pane text to
        have found one in. Also stamps ``aliveness`` (``resolve_aliveness``)
        into the result — cheap to add here since it rides the same already-
        throttled probe tick (``STATE_PROBE_EVERY_N_TICKS``) rather than
        polling on its own cadence, and its own docker-side check
        (``pane_state.process_alive``) is itself cached ~30s.

        ``adapter`` (omp-Runde) liefert die harness-eigenen Pane-Regeln, die
        Zug-Ende-Probe und den Prozessnamen. ``None`` = Claude Code.

        ``pane_text``: the tailer reads the pane ONCE per probe (it also needs
        it for the session marker) and passes it in; without it the pane is
        read here itself."""
        if adapter is None:
            from app.services.transcript_adapters import adapter_for

            adapter = adapter_for(agent)
        try:
            mtime = await asyncio.to_thread(lambda: current_path.stat().st_mtime)
            transcript_active = (time.time() - mtime) < self.STATE_ACTIVE_WINDOW_SECONDS
        except OSError:
            transcript_active = False

        # A fresh mtime alone does not mean "working": right after the turn it
        # comes from the final answer itself. If the transcript ends with a
        # pure text answer, the turn is over (details in the helper) — this
        # takes the false working resolution away from the pane parser as well
        # as the 20s trailing run from the pane-less boss branch.
        if transcript_active and await asyncio.to_thread(
            adapter.transcript_suggests_turn_ended, current_path
        ):
            transcript_active = False

        aliveness = await resolve_aliveness(agent, current_path, adapter)

        # Headless ACP agents (OMP_DRIVER=acp) no longer have a TUI pane to
        # probe -- window 0 only shows a static banner line
        # (docker/omp-bridge/entrypoint.sh), against which EVERY TUI parser
        # permanently returns "unknown" (operator finding 02.10.2026: the agent
        # answered normally, the status line stayed on "Status unknown"
        # anyway). For them the chat daemon itself is the turn-state source
        # (acp-chat-state.json, "busy") instead of pane text -- see
        # acp_chat_transport.read_acp_turn_status. If it is missing (daemon
        # never ran, filesystem hiccup), this falls back to the mtime heuristic
        # just like the pane-less boss/host branch below.
        if headless_chat_kind(agent) is not None:
            status = await asyncio.to_thread(
                functools.partial(
                    read_acp_turn_status, agent, with_questions=True, with_task=True,
                )
            )
            if status is None:
                return {
                    "status": "working" if transcript_active else "idle",
                    "prompt": None,
                    "aliveness": aliveness,
                }
            # The model's side (review Z2/Z5): a card held for a model that
            # does not answer, or a task turn whose engine went away.
            status = await refine_status_by_model(agent, status)
            return {"status": status, "prompt": None, "aliveness": aliveness}

        if pane_text is _PANE_UNSET:
            pane_text = await capture_pane(agent)
        if pane_text is None:
            # No pane (host agents: Boss, Hermes, Jarvis). A fresh mtime is
            # not the only sign of work: a long tool call or a long think
            # writes nothing for minutes. The turn itself decides — not
            # ended (last line = request, tool use, tool result) is
            # "working" until the stale limit, so the header, the status
            # line and the composer's Stop agree (critic 21.11.2026: the
            # 20 s window read "Bereit" and hid Stop mid-turn).
            working = transcript_active
            if not working:
                from app.services.chat_turn_state import TURN_BUSY, file_turn_state

                turn = await asyncio.to_thread(
                    file_turn_state, current_path, getattr(agent, "harness", None)
                )
                working = turn.get("state") == TURN_BUSY
            return {
                "status": "working" if working else "idle",
                "prompt": None,
                "aliveness": aliveness,
            }

        return {
            **adapter.parse_pane_state(pane_text, transcript_active),
            "aliveness": aliveness,
        }


def _read_new_chunk(path: Path, offset: int) -> tuple[int, bytes | None]:
    """Blocking: stat + binary-read the bytes appended since ``offset``.
    Runs via ``asyncio.to_thread`` — never call directly from the event
    loop. Binary mode + byte offsets (not text mode) so a multi-byte UTF-8
    character split across two polls can't be double-counted or truncated;
    the caller decodes only after buffering complete lines.

    Returns ``(new_offset, chunk)``, or ``(offset, None)`` if there's
    nothing new to read (also on a read failure after the stat succeeded).
    """
    size = path.stat().st_size
    if size <= offset:
        return offset, None
    with path.open("rb") as f:
        f.seek(offset)
        chunk = f.read(size - offset)
    return size, chunk


def _peek_uuid(line: str) -> str | None:
    """Best-effort extraction of the top-level ``uuid`` field for live-path
    dedup, mirroring ``read_history``'s ``seen_uuids`` — Claude Code can
    repeat a line verbatim across a resumed session. Never raises."""
    try:
        d = json.loads(line)
    except (json.JSONDecodeError, ValueError):
        return None
    if not isinstance(d, dict):
        return None
    return d.get("uuid")


tailer_manager = ChatTailerManager()
