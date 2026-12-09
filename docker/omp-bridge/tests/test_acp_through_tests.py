#!/usr/bin/env python3
"""Durchstich-Tests (Review #464/#465 Nacharbeit, Pflicht-Tests).

These are NOT unit attrapps: each one drives a full layered path against the
golden ACP wire fixtures replayed by fake_acp_server (the same fixtures
test_acp_replay.py feeds the live client):

  1. drive_live_run × ACP fixture, finish   -> mc finish called with reflection
  2. drive_live_run × cancel fixture        -> stopReason=cancelled ->
     classify_acp -> Kind.INTERRUPTED -> halted_interrupted (no retry, no
     blocker, no finish)
  3. permission roundtrip with an EMPTY operator answer -> REJECT_ONCE
     (fail-closed), the rejected tool run still completes end_turn
  4. _make_acp_run_factory with 2+ events -> the transcript sink survives a
     SECOND write (the old sink() read a nonexistent session_id property and
     died on event 2), and the file carries the REAL ACP sessionId
  5. reducer: real fixture chunks mapped in stream mode -> every preview line
     is a replace-me acp-preview (one bubble per sentence, never stacking),
     and exactly ONE permanent assistant line lands

Runs two ways:
  * pytest:      pytest test_acp_through_tests.py -v
  * standalone:  python3 test_acp_through_tests.py
"""
from __future__ import annotations

import json
import os
import sys
import tempfile
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent
BACKEND = ROOT.parent.parent / "backend"
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(HERE))
sys.path.insert(0, str(BACKEND))

import bridge  # noqa: E402
import acp_client  # noqa: E402
import fake_acp_server  # noqa: E402  (import guard: syntax check)
import acp_chat_events  # noqa: E402
from app.services.omp_chat import OmpLineParser  # noqa: E402
from test_acp_adapter import InProcessFake  # noqa: E402

RPC = ROOT / "rpc"
FIXTURES = {
    "normal": RPC / "acp-normal-turn.ndjson",
    "permission": RPC / "acp-permission-tool.ndjson",
    "cancel": RPC / "acp-cancel-mid-turn.ndjson",
}
for name, path in FIXTURES.items():
    if not path.exists():
        raise RuntimeError(f"missing fixture: {path}")


class RecordingLifecycle(bridge.MCLifecycle):
    """Lifecycle double that records every call drive_live_run makes."""

    def __init__(self, *, active: bool = True):
        self.calls: list[tuple] = []
        self._active = active

    def ack(self, task_id):
        self.calls.append(("ack", task_id))

    def finish(self, task_id, reflection, *, review):
        self.calls.append(("finish", task_id, reflection, review))

    def set_blocker(self, task_id, *, blocker_type, question):
        self.calls.append(("blocker", task_id, blocker_type, question))

    def comment(self, task_id, text):
        self.calls.append(("comment", task_id, text))

    def task_is_active(self, task_id):
        return self._active if self._active is not None else None




# ── 1. drive_live_run: finish ───────────────────────────────────────────────

def _run_acp_attempt(fixture: Path, *, policy: str = "yolo",
                     ask_answers: list | None = None,
                     cancel_state: "bridge.ACPCancelState | None" = None
                     ) -> tuple[bridge.RunOutcome, list]:
    """One run_acp_once through the in-process fake server. The wire-level
    permission reply (client -> fake) is captured by patching
    ACPClient._send_raw — the fake's own sink records only server->client
    traffic, never our decision reply."""
    sink: list = []
    fake = InProcessFake(fixture, sink)
    answers = list(ask_answers or [])
    sent: list[dict] = []
    orig_send = acp_client.ACPClient._send_raw

    def _sniff(self, obj):
        sent.append(obj)
        return orig_send(self, obj)

    acp_client.ACPClient._send_raw = _sniff
    try:
        outcome = bridge.run_acp_once(
            "hello golden fixture",
            cwd=str(HERE),
            model="m",
            max_time=10,
            permission_policy=policy,
            task_id="T1",
            cancel_state=cancel_state or bridge.ACPCancelState(),
            cancel_poll_interval=0.01,
            client_factory=lambda: fake.client,
            ask_fn=lambda task_id, question: answers.pop(0) if answers else "",
        )
    finally:
        acp_client.ACPClient._send_raw = orig_send
        fake.close()
    return outcome, sent





def test_drive_live_run_acp_finish_calls_mc_finish():
    """Durchstich: serve_loop's exact wiring (run_acp_once as run_once,
    classify_acp injected) — a genuine end_turn+sentinel turn must reach
    `mc finish` with the extracted reflection."""
    lc = RecordingLifecycle()
    attempts = {"n": 0}

    def run_once() -> bridge.RunOutcome:
        attempts["n"] += 1
        outcome, _ = _run_acp_attempt(FIXTURES["normal"])
        # The fixture's streamed text is short — feed the full completion
        # contract the way the live prompt would end (same oracle as native).
        outcome.final_text = (
            "hello golden fixture\n\n"
            "## Was wurde gemacht\nDatei erstellt und getestet.\n"  # lang-de-ok: reflection heading (wire format)
            "## Was hat funktioniert\nZweiter Lauf gruen.\n"
            "## Was war unklar\nNichts Wesentliches.\n"
            "## Lesson fuer Agent-Memory\nImmer erst reproduzieren.\n"  # lang-de-ok: reflection heading (wire format)
            "TASK_COMPLETE"
        )
        return outcome

    action = bridge.drive_live_run(
        lc, run_once, task_id="task-1", board_requires_review=False,
        retries_left=2, continues_left=2, pre_acked=False,
        classify_fn=bridge.classify_acp,
    )
    assert attempts["n"] == 1
    finishes = [c for c in lc.calls if c[0] == "finish"]
    assert len(finishes) == 1, lc.calls
    assert finishes[0][1] == "task-1"
    assert "TASK_COMPLETE" not in finishes[0][2]  # reflection block only
    assert "Was wurde gemacht" in finishes[0][2]
    assert finishes[0][3] is False  # board_requires_review=False
    assert action.action == "finish"
    print("PASS test_drive_live_run_acp_finish_calls_mc_finish")


# ── 2. drive_live_run: cancel -> INTERRUPTED ────────────────────────────────


def test_drive_live_run_acp_cancel_halts_without_escalation():
    """Durchstich: a cancelled turn (stopReason=cancelled from the golden
    fixture) classifies INTERRUPTED and the driver halts — no retry, no
    blocker, no finish, no 'omp abort (hang)' comment."""
    lc = RecordingLifecycle()
    attempts = {"n": 0}

    def run_once() -> bridge.RunOutcome:
        attempts["n"] += 1
        outcome, _ = _run_acp_attempt(
            FIXTURES["cancel"],
            cancel_state=bridge.ACPCancelState(requested=True),
        )
        return outcome

    action = bridge.drive_live_run(
        lc, run_once, task_id="task-1", board_requires_review=False,
        retries_left=2, continues_left=2, pre_acked=False,
        classify_fn=bridge.classify_acp,
    )
    assert attempts["n"] == 1, "a cancelled turn is never retried"
    assert action.action == "halted_interrupted", action
    assert not [c for c in lc.calls if c[0] in ("blocker", "finish")], lc.calls
    assert not [c for c in lc.calls if c[0] == "comment"], lc.calls
    print("PASS test_drive_live_run_acp_cancel_halts_without_escalation")


# ── 3. permission: empty answer -> REJECT_ONCE (fail-closed) ────────────────


def test_permission_empty_answer_rejects_once_and_run_completes():
    """Durchstich (Review #464 Blocker 2): policy=ask with an EMPTY operator
    answer must REJECT the tool (fail-closed), never ALLOW_ONCE. The turn
    itself still settles end_turn — a rejected tool is a decision, not a
    crash."""
    outcome, sent = _run_acp_attempt(
        FIXTURES["permission"], policy="ask", ask_answers=[""],
    )
    assert outcome.final_stop_reason == "end_turn"
    assert outcome.saw_session is True
    # The decision that crossed the wire for the permission request is a
    # bare rejection (fail-closed), not an allow shortcut.
    rejections = [
        m for m in sent
        if (m.get("result") or {}).get("outcome", {}).get("outcome") == "selected"
        and "reject" in str((m.get("result") or {})
                            .get("outcome", {}).get("optionId", ""))
    ]
    allows = [
        m for m in sent
        if (m.get("result") or {}).get("outcome", {}).get("outcome") == "selected"
        and str((m.get("result") or {}).get("outcome", {}).get("optionId", ""))
        .startswith("allow")
    ]
    assert rejections and not allows, sent


def test_acp_permission_decision_fail_closed_table():
    f = bridge._acp_permission_decision
    params = {"toolCall": {"toolCallId": "t", "title": "$ x", "kind": "execute"}}
    kw = dict(policy="ask", task_id="T1")
    assert f(params, ask_fn=lambda t, q: "", **kw) is acp_client.REJECT_ONCE
    assert f(params, ask_fn=lambda t, q: "garbage", **kw) is acp_client.REJECT_ONCE
    assert f(params, ask_fn=lambda t, q: "yes", **kw) is acp_client.ALLOW_ALWAYS
    assert f(params, ask_fn=lambda t, q: "no", **kw) is acp_client.REJECT_ONCE
    print("PASS test_acp_permission_decision_fail_closed_table")


def test_mc_ask_blocking_unreadable_baseline_fails_closed():
    """N2 (review #471): if the thread baseline is not readable, the
    poll must NOT take an arbitrary older operator message as the answer. Without a
    baseline immediately "" -> the caller maps to REJECT_ONCE."""
    calls: list[list[str]] = []

    def fake_run(cmd, **kw):
        calls.append(list(cmd))
        if "ask" in cmd:
            class P:
                returncode = 0
                stdout = ""
                stderr = ""
            return P()
        # thread --json: the baseline read fails (rc!=0)
        class P2:
            returncode = 1
            stdout = ""
            stderr = "thread unavailable"
        return P2()

    import subprocess as _sub
    orig = _sub.run
    _sub.run = fake_run
    try:
        answer = bridge._mc_ask_blocking("T1", "Freigabe?", poll_interval=0.01, timeout=0.2)
    finally:
        _sub.run = orig
    assert answer == "", answer
    # Fail-closed means: NO poll loop at all — only the one baseline read,
    # never a `--limit 10` poll that could accept an older operator message.
    assert not any("--limit" in c and "10" in c for c in calls), calls
    print("PASS test_mc_ask_blocking_unreadable_baseline_fails_closed")


def test_mc_ask_blocking_older_operator_message_never_becomes_the_answer():
    """N2 counterparts: WITH a readable baseline the poll filters everything
    at or below the question's seq — a stale operator message is skipped, and
    the FIRST NEWER user-side message is the answer."""
    import json as _json
    thread_page = {
        "messages": [
            {"seq": 1, "author": {"kind": "user"}, "direction": "user_to_agent",
             "body": "ALTE Nachricht vor der Frage"},
            {"seq": 2, "author": {"kind": "agent"}, "direction": "agent_to_user",
             "body": "Frage: Freigabe?"},
        ]
    }

    def fake_run(cmd, **kw):
        class P:
            returncode = 0
            stderr = ""
            stdout = _json.dumps(thread_page) if "thread" in cmd else ""
        return P()

    import subprocess as _sub
    orig = _sub.run
    _sub.run = fake_run
    try:
        # Baseline seq=2; the stale seq=1 user message must NOT answer.
        answer = bridge._mc_ask_blocking("T1", "Freigabe?", poll_interval=0.01, timeout=0.05)
    finally:
        _sub.run = orig
    assert answer == "", answer  # timeout with no NEWER message -> ""
    print("PASS test_mc_ask_blocking_older_operator_message_never_becomes_the_answer")


# ── 4. _make_acp_run_factory: sink survives 2+ events, real sessionId ───────


def test_make_acp_run_factory_sink_survives_multiple_events():
    """Durchstich (Review #465 Blocker 1): the REAL _make_acp_run_factory's
    transcript sink must survive repeated writes. The old sink() read a
    `session_id` attribute the ChatEventSink class never had and died on the
    second batch; the chat stalled after line 1. We drive the factory's own
    sink function directly with successive mapped batches (the same call
    pattern run_acp_once uses), assert every batch lands in ONE file, and
    that the file name carries the REAL ACP sessionId — set via the
    on-session hook — not the "acp-session" stub."""
    agent_dir = tempfile.mkdtemp(prefix="acp-factory-agent-")
    old_dir = os.environ.get("PI_CODING_AGENT_DIR")
    os.environ["PI_CODING_AGENT_DIR"] = agent_dir
    try:
        factory = bridge._make_acp_run_factory(
            model="m", max_time=10, permission_policy="yolo", task_id="T1",
        )
        run = factory
        # The factory closes over its private sink; reach it the honest way:
        # run a REAL attempt through it with a patched run_acp_once that
        # captures the transcript_sink kwarg it passes.
        captured: dict = {}
        fake = InProcessFake(FIXTURES["permission"], [])
        orig = bridge.run_acp_once

        def capturing_run_acp_once(prompt, **kwargs):
            captured["sink"] = kwargs.get("transcript_sink")
            return orig(
                prompt,
                cwd=str(HERE),
                model="m",
                max_time=10,
                permission_policy="yolo",
                task_id="T1",
                client_factory=lambda: fake.client,
                transcript_sink=kwargs.get("transcript_sink"),
                on_session_id=kwargs.get("on_session_id"),
            )

        bridge.run_acp_once = capturing_run_acp_once
        try:
            outcome = run("mach was")
        finally:
            bridge.run_acp_once = orig
            fake.close()
        assert outcome.final_stop_reason == "end_turn"
        sink = captured.get("sink")
        assert sink is not None, "factory must wire a transcript_sink"

        # Drive the captured sink the way run_acp_once does: multiple
        # successive batches. The OLD code raised AttributeError here.
        mapper = acp_chat_events.ACPEventMapper()
        batch1 = mapper.dump(mapper.map_user_prompt("mach was"))
        batch2 = mapper.dump(mapper.map_update(
            {"update": {"sessionUpdate": "agent_message_chunk",
                        "content": {"type": "text", "text": "arbeit"},
                        "messageId": "m1"}}, stream=True))
        batch3 = mapper.dump(mapper.map_final_assistant_message("fertig."))
        sink(batch1)
        sink(batch2)   # <- the second call is the regression: never stall
        sink(batch3)

        # The written file carries the REAL sessionId from session/new
        # (flowed through on_session_id), not the "acp-session" stub.
        session_root = Path(agent_dir) / "sessions"
        files = list(session_root.rglob("*.jsonl"))
        assert files, "no transcript file written"
        assert len(files) == 1, [f.name for f in files]
        header = json.loads(files[0].read_text().splitlines()[0])
        assert header["type"] == "session"
        assert header["id"] == outcome.session_id, header
        assert header["id"] != "acp-session"
        # The task run names its task in the header: every attempt is a new
        # ACP session without the dispatch prompt, and the backend's todo
        # sync finds the task's plan by this tag (live 12.10.2026).
        assert header.get("taskId") == "T1", header
        events = [json.loads(l) for l in files[0].read_text().splitlines()[1:]]
        assert len(events) >= 3, f"expected all 3 batches, got {len(events)}"
        types = [e.get("type") for e in events]
        assert "message" in types and "custom_message" in types
    finally:
        if old_dir is None:
            os.environ.pop("PI_CODING_AGENT_DIR", None)
        else:
            os.environ["PI_CODING_AGENT_DIR"] = old_dir
    print("PASS test_make_acp_run_factory_sink_survives_multiple_events")


# ── 5. reducer: stream-mode mapping over a real fixture ─────────────────────


def test_reducer_stream_mode_one_preview_slot_one_final_line():
    """Durchstich (Review #465 Option b, #471 N3, Folge-PR): map the REAL
    normal fixture's updates in stream mode. Contract:
    - every streamed text chunk becomes an acp-preview line destined for
      the SIBLING preview file (never the transcript JSONL),
    - the backend tailer's channel reader turns those lines into uuid-less
      VOLATILE `preview` events (source "acp", the reducer's replace-me
      slot — never a permanent timeline bubble),
    - exactly ONE permanent assistant message lands (the final line),
    - preview lines never carry usage, the final line does."""
    mapper = acp_chat_events.ACPEventMapper()
    preview_lines: list[str] = []
    other_lines: list[str] = []
    for line in FIXTURES["normal"].read_text().splitlines():
        if not line.strip():
            continue
        msg = json.loads(line)
        if msg.get("method") != "session/update":
            continue
        for entry in mapper.map_update(msg["params"], stream=True):
            encoded = json.dumps(entry, ensure_ascii=False)
            if entry.get("customType") == acp_chat_events.PREVIEW_CUSTOM_TYPE:
                preview_lines.append(encoded)
            else:
                other_lines.append(encoded)

    fixture_text = ""
    for line in FIXTURES["normal"].read_text().splitlines():
        if "agent_message_chunk" in line:
            fixture_text = json.loads(line)["params"]["update"]["content"]["text"]
            break
    assert preview_lines, "stream mode must emit preview lines for chunks"
    # Growing snapshot: the LAST preview carries the FULL accumulated text.
    snapshots = [json.loads(l)["content"] for l in preview_lines]
    assert snapshots[-1] == fixture_text, snapshots
    assert len({s for s in snapshots}) >= 1
    # Every preview flush is the bridge's acp-preview custom message.
    for l in preview_lines:
        e = json.loads(l)
        assert e["type"] == "custom_message"
        assert e["customType"] == acp_chat_events.PREVIEW_CUSTOM_TYPE

    # Backend-side: the tailer's channel reader makes each line a volatile
    # preview event (same contract the SSE stream carries).
    from app.services.transcript_chat import _read_preview_channel

    import tempfile

    with tempfile.TemporaryDirectory() as td:
        pfile = Path(td) / "p1.jsonl"
        pfile.write_text("\n".join(preview_lines) + "\n", encoding="utf-8")
        state = {"path": pfile, "offset": 0, "buffer": b""}
        preview_events = _read_preview_channel(state)
    assert preview_events, "preview channel lines must become preview events"
    assert all(ev.get("kind") == "preview" and ev.get("uuid") is None
               and ev.get("source") == "acp" for ev in preview_events), \
        preview_events
    assert not [ev for ev in preview_events if ev["kind"] == "usage"], \
        "preview lines must never carry usage (0/0 garbage)"

    # The ONE final assistant line — through the REAL OmpLineParser, as the
    # transcript path (history + tailer) consumes it.
    mapper2 = acp_chat_events.ACPEventMapper()
    mapper2.set_prompt_usage({"inputTokens": 10, "outputTokens": 2})
    final_lines = mapper2.dump(mapper2.map_final_assistant_message(
        "sentence one. sentence two.", stop_reason="stop"))
    parser = OmpLineParser()
    final_events = []
    for l in final_lines:
        final_events += parser(l)
    messages = [ev for ev in final_events if ev["kind"] == "message"
                and ev["role"] == "assistant"]
    assert len(messages) == 1, final_events
    usage = [ev for ev in final_events if ev["kind"] == "usage"]
    assert usage and usage[0]["inputTokens"] == 10
    print("PASS test_reducer_stream_mode_one_preview_slot_one_final_line")




# ── 6. PRODUCTION Durchstich: serve_loop → transcript + preview files ──────

_SERVE_ENV_KEYS = (
    "PI_CODING_AGENT_DIR", "OMP_DRIVER", "OMP_ACP_CWD", "OMP_ACP_PERMISSIONS",
    "OMP_TASK_DEADLINE", "MSG_DELIVERY_MODE", "OMP_HOME", "OMP_PROFILE",
    "OMP_TURN_SIGNAL_FILE",
    "OMP_TASK_LOCK_FILE", "OMP_MSG_QUEUE_DIR", "OMP_MSG_ACK_DIR",
    "OMP_MSG_NUDGE_STATE_FILE", "OMP_MSG_NUDGE_MSG_FILE",
    "OMP_MAX_RETRIES", "OMP_MAX_CONTINUES",
)

_SERVE_REFLECTION = (
    "\n\n## Was wurde gemacht\nDer Durchstich-Test fuhr den echten Produktionspfad "
    "und schrieb Transkript und Vorschau.\n"
    "## Was hat funktioniert\nVerdrahtung und Sinks arbeiten in serve_loop.\n"
    "## Was war unklar\nNichts Wesentliches, die Aufgabe war eindeutig.\n"
    "## Lesson fuer Agent-Memory\nDen Produktionspfad testen, nicht die Factory.\n"  # lang-de-ok: reflection heading (wire format)
    "TASK_COMPLETE"
)

_SERVE_TASK = {"id": "task-1", "board_id": "board-1", "dispatch_attempt_id": "att-1",
               "prompt": "Do the thing."}
# Rex review B1 (PR #555 follow-up): `workspace_path` used to be the literal
# "/workspace" — that only exists on this machine because it's the agent
# container's mount point. On ubuntu-latest (the omp-bridge CI lane added by
# this same PR series) it doesn't exist, so the G8 guard
# (_require_prepared_acp_workspace) aborts the turn before run_acp_once is
# ever reached, and the two tests below fail for an environment reason that
# has nothing to do with the code under test. `_drive_serve_loop_acp` now
# points `workspace_path` at a real subdirectory of the TemporaryDirectory the
# calling test already owns, so both tests run identically on a laptop, this
# container, and a bare CI runner.


class _ServeRecordingLifecycle(bridge.MCLifecycle):
    def __init__(self):
        self.calls = []

    def ack(self, task_id):
        self.calls.append(("ack", task_id))

    def finish(self, task_id, reflection, *, review):
        self.calls.append(("finish", task_id, reflection, review))

    def set_blocker(self, task_id, *, blocker_type, question):
        self.calls.append(("blocker", task_id, blocker_type))

    def comment(self, task_id, text):
        self.calls.append(("comment", task_id))

    def task_is_active(self, task_id):
        return None


def _enrich_final_chunk(self, params):
    """Client-level event enrichment: give the fixture's single chunk a real
    completion contract so the run classifies FINISH and the FULL lifecycle
    (drive_live_run -> mc finish) is exercised, not just the I/O."""
    upd = (params or {}).get("update") or {}
    if upd.get("sessionUpdate") == "agent_message_chunk":
        c = upd.get("content") or {}
        if c.get("type") == "text" and c.get("text") == "hello golden fixture":
            c["text"] = c["text"] + _SERVE_REFLECTION
    return _orig_fire_event_cbs(self, params)


_orig_fire_event_cbs = acp_client.ACPClient._fire_event_cbs


def _drive_serve_loop_acp(agent_dir: Path) -> tuple[list, dict, list]:
    """One REAL serve_loop dispatch on the ACP branch (OMP_DRIVER=acp, no
    _run_factory injection) against the in-process fake server. Returns
    (lifecycle calls, captured run_acp_once kwargs, written jsonl paths)."""
    tmp = agent_dir.parent
    workspace_dir = tmp / "workspace"
    workspace_dir.mkdir(exist_ok=True)
    os.environ.update({
        "PI_CODING_AGENT_DIR": str(agent_dir),
        "OMP_DRIVER": "acp",
        "OMP_ACP_CWD": str(HERE),
        "OMP_ACP_PERMISSIONS": "yolo",
        "MSG_DELIVERY_MODE": "nudge",
        "OMP_HOME": str(tmp / "home"),
        "OMP_TURN_SIGNAL_FILE": str(tmp / "turn-signal.ndjson"),
        "OMP_TASK_LOCK_FILE": str(tmp / "task.lock"),
        "OMP_MSG_QUEUE_DIR": str(tmp / "msg-q"),
        "OMP_MSG_ACK_DIR": str(tmp / "msg-ack"),
        "OMP_MSG_NUDGE_STATE_FILE": str(tmp / "nudge-state"),
        "OMP_MSG_NUDGE_MSG_FILE": str(tmp / "nudge-msg"),
        "OMP_MAX_RETRIES": "0",
        "OMP_MAX_CONTINUES": "0",
    })
    os.environ.pop("OMP_TASK_DEADLINE", None)
    # The container image pins OMP_PROFILE; with it set, session_dir() prefers
    # the profile tree over PI_CODING_AGENT_DIR and the transcript would land
    # somewhere this test never looks. Restored via _SERVE_ENV_KEYS.
    os.environ.pop("OMP_PROFILE", None)

    fakes: list = []
    captured: dict = {}
    # Rex review W2: record EVERY ACPCancelState created during the dispatch.
    # serve_loop's ACP branch must create exactly ONE — the shared control-
    # channel state — and run_acp_once must receive THAT object (identity,
    # not just not-None). A second instance would be a private factory state
    # no control channel can flip (M2 mutation class: stop knob dead).
    cancel_instances: list = []
    orig_cancel_cls = bridge.ACPCancelState

    class _RecordingCancelState(orig_cancel_cls):
        def __init__(self, *a, **kw):
            super().__init__(*a, **kw)
            cancel_instances.append(self)

    bridge.ACPCancelState = _RecordingCancelState
    orig_run = bridge.run_acp_once

    def spy_run(prompt, **kw):
        captured.update(kw)
        fake = InProcessFake(FIXTURES["normal"], [])
        fakes.append(fake)
        kw["client_factory"] = lambda: fake.client
        # NO kwarg filtering here (Rex review B2): the spy must pass through
        # EXACTLY what production passes. A filter that drops unknown kwargs
        # would hide a wiring TypeError the production path would die on —
        # the test must crash with production, not silently heal.
        return orig_run(prompt, **kw)

    bridge.run_acp_once = spy_run
    lc = _ServeRecordingLifecycle()
    # setdefault, not an unconditional override: test_acp_workspace_parity.py
    # monkeypatches `tat._SERVE_TASK` with its own explicit workspace_path
    # (a real dir to prove cwd-threading, a missing one to prove the G8
    # blocker) — those must win. Only the two tests in THIS file, which use
    # `_SERVE_TASK` unmodified, get the safe real-tempdir default.
    task = dict(_SERVE_TASK)
    task.setdefault("workspace_path", str(workspace_dir))
    poll_states = iter([{"state": "new_task", "task": task}])

    def poll():
        try:
            return next(poll_states)
        except StopIteration:
            return {"state": "idle"}

    try:
        bridge.serve_loop(
            poll_interval=0, max_iterations=1, _poll_fn=poll,
            _lifecycle_factory=lambda task: lc, _run_factory=None,
            _sleep=lambda _s: None,
            _context_env_path=str(tmp / "mc-context.env"),
        )
    finally:
        bridge.ACPCancelState = orig_cancel_cls
        bridge.run_acp_once = orig_run
        for fake in fakes:
            try:
                fake.close()
            except Exception:
                pass
    written = sorted(agent_dir.rglob("*.jsonl"))
    return lc.calls, captured, written, cancel_instances
def _with_serve_env(fn):
    """Save/restore the serve-relevant env around `fn` (both tests mutate the
    process env; without restore they would poison sibling tests)."""
    def wrapper():
        saved = {k: os.environ.get(k) for k in _SERVE_ENV_KEYS}
        try:
            fn()
        finally:
            for k, v in saved.items():
                if v is None:
                    os.environ.pop(k, None)
                else:
                    os.environ[k] = v
    wrapper.__name__ = fn.__name__
    return wrapper


@_with_serve_env
def test_serve_loop_acp_writes_transcript_and_preview():
    """Walkthrough from the PRODUCTION PATH (task 8095e88a): a full serve_loop
    dispatch on the ACP branch (OMP_DRIVER=acp, no _run_factory injection —
    exactly the code path production takes) must leave BOTH the transcript
    file and the sibling preview file on disk, with content and the REAL ACP
    sessionId in the transcript header. The pre-fix code (bare run_acp_once,
    sinks only inside the never-called factory) wrote NOTHING — proven red by
    the sabotage test below."""
    acp_client.ACPClient._fire_event_cbs = _enrich_final_chunk
    try:
        with tempfile.TemporaryDirectory(prefix="acp-serve-") as td:
            agent_dir = Path(td) / "agent"
            agent_dir.mkdir()
            calls, captured, written, cancel_instances = _drive_serve_loop_acp(agent_dir)

            # Rex review W2: IDENTITY, not just not-None. Exactly ONE
            # ACPCancelState may be created for the dispatch (serve_loop's
            # shared control-channel state), and run_acp_once must receive
            # THAT object — a private factory state (M2) satisfies not-None
            # but dead-ends the stop knob.
            assert captured.get("cancel_state") is not None, \
                "serve_loop ACP path must pass its shared cancel_state"
            assert len(cancel_instances) == 1, \
                f"expected exactly 1 ACPCancelState (the shared one), got {len(cancel_instances)}"
            assert captured["cancel_state"] is cancel_instances[0], \
                "run_acp_once must receive the SAME cancel state serve_loop registered in _acp_control_sink"
            assert captured.get("heartbeat_fn") is not None, \
                "serve_loop ACP path must pass the tool heartbeat"
            assert captured.get("transcript_sink") is not None, \
                "serve_loop ACP path must pass a transcript_sink"
            assert captured.get("preview_sink") is not None, \
                "serve_loop ACP path must pass a preview_sink"

            # The turn genuinely finished through drive_live_run/classify_acp.
            finishes = [c for c in calls if c[0] == "finish"]
            assert finishes, calls

            # Both channels on disk, in the backend-readable sessions tree.
            transcripts = [f for f in written if "previews" not in f.parts]
            previews = [f for f in written if "previews" in f.parts]
            assert transcripts and previews, [str(f) for f in written]
            header = json.loads(transcripts[0].read_text().splitlines()[0])
            assert header["type"] == "session" and header["bridge"] == "acp"
            assert header["id"] and header["id"] != "acp-session", header
            events = [json.loads(l)
                      for l in transcripts[0].read_text().splitlines()[1:]]
            assert any(e.get("type") == "message" for e in events), events
            preview_lines = [json.loads(l)
                             for l in previews[0].read_text().splitlines() if l.strip()]
            assert preview_lines, "preview file must have content"
            assert all(e.get("customType") ==
                       acp_chat_events.PREVIEW_CUSTOM_TYPE for e in preview_lines), \
                preview_lines
    finally:
        acp_client.ACPClient._fire_event_cbs = _orig_fire_event_cbs
    print("PASS test_serve_loop_acp_writes_transcript_and_preview")


@_with_serve_env
def test_serve_loop_acp_sabotage_bare_callsite_writes_nothing():
    """Sabotage-Probe (red BEFORE the fix — verified manually on the pre-fix
    tree, 2026-09-10): with serve_loop's callsite reverted to the bare
    run_acp_once wiring (cancel + heartbeat, NO sinks — the exact pre-fix
    shape), the same full serve_loop dispatch writes NEITHER transcript NOR
    preview. Proves the assertions above can actually fail.

    Rex review W1 (PR #547 follow-up): the three assertions below are ALSO
    all true if `bridge.run_acp_once` is never reached at all — e.g. the G8
    guard (`_require_prepared_acp_workspace`) aborts the turn up front
    because `workspace_path` points at a directory that does not exist (the
    original probe hardcoded "/workspace", which only happens to exist on
    the agent container that wrote this test — `_drive_serve_loop_acp` now
    points it at a real tempdir subdirectory for exactly that reason, PR
    #555 follow-up B1). That collapses the turn to a
    "technical_problem" blocker BEFORE `bare_factory`'s `run()` ever
    executes, and this probe reported PASSED without exercising the
    sabotage at all (verified manually: `bridge.container_workspace_path`
    monkeypatched to resolve to a directory that does not exist -> the OLD
    assertions alone stayed green, `calls` held only ack+blocker). The two
    anchors below close that: they fail loudly instead."""
    def bare_factory(*, model, max_time, permission_policy, task_id,
                     cwd=None, cancel_state=None, heartbeat_fn=None,
                     interrupt_state=None, context_pct=None,
                     on_first_activity=None):
        def run(prompt, origin_kind=None):
            _cwd = cwd or os.environ.get("OMP_ACP_CWD") or bridge._acp_cwd_default()
            # Rex review B2: the stub must forward EXACTLY what it received
            # (the real factory forwards interrupt_state too). Swallowing it
            # here would hide the same class of silent-drop the sabotage
            # probe is supposed to expose.
            extra = (
                {"interrupt_state": interrupt_state}
                if bridge._RUN_ACP_ACCEPTS_INTERRUPT_STATE else {}
            )
            return bridge.run_acp_once(
                prompt, cwd=_cwd, model=model, max_time=max_time,
                permission_policy=permission_policy, task_id=task_id,
                cancel_state=cancel_state, heartbeat_fn=heartbeat_fn,
                context_pct=context_pct, origin_kind=origin_kind,
                **extra,
            )
        return run

    orig_factory = bridge._make_acp_run_factory
    bridge._make_acp_run_factory = bare_factory
    acp_client.ACPClient._fire_event_cbs = _enrich_final_chunk
    try:
        with tempfile.TemporaryDirectory(prefix="acp-serve-sab-") as td:
            agent_dir = Path(td) / "agent"
            agent_dir.mkdir()
            calls, captured, written, _cancel_instances = _drive_serve_loop_acp(agent_dir)

            # Positive anchors (Rex review W1) — prove the turn actually ran
            # the bare (sink-less) factory instead of aborting before it.
            finishes = [c for c in calls if c[0] == "finish"]
            assert finishes, (
                "sabotage probe never reached a finished turn -> calls="
                f"{calls!r}. Most likely the G8 workspace guard aborted the "
                "turn first (e.g. /workspace missing on this machine) -- "
                "the assertions below would then pass for the wrong reason."
            )
            assert captured, (
                "run_acp_once was never called (captured is empty) -> the "
                "sabotage was never exercised"
            )
            assert captured.get("transcript_sink") is None, list(captured)
            assert captured.get("preview_sink") is None, list(captured)
            assert not written, [str(f) for f in written]
    finally:
        bridge._make_acp_run_factory = orig_factory
        acp_client.ACPClient._fire_event_cbs = _orig_fire_event_cbs
    print("PASS test_serve_loop_acp_sabotage_bare_callsite_writes_nothing")


if __name__ == "__main__":
    import contextlib
    fns = [v for k, v in sorted(globals().items()) if k.startswith("test_")]
    for fn in fns:
        import inspect
        kwargs = {}
        if "tmp_path" in inspect.signature(fn).parameters:
            kwargs["tmp_path"] = None
        fn(**kwargs)
    print(f"{len(fns)} through-tests passed")
