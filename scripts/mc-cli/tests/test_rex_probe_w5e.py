"""Review probes for PR #511 (W5-E), 2026-09-11.

Core question of the assignment: does the header adoption in `_cmd_ack` defeat the
server-side stale check?

The fix fetches the CURRENT dispatch_attempt_id of the target via a detail GET and
sends exactly that as the header. The server guard reads:

    if task.dispatch_attempt_id and _req_attempt_id != task.dispatch_attempt_id:
        -> 409

Whoever reads the expected value immediately beforehand can by construction never
be off any more. What matters is therefore not WHETHER we adopt,
but WHEN: the client has the information to tell the two cases apart.

  Case (a) HEAL  — ctx.task_id != target.task_id
      My context belongs to ANOTHER card. My attempt ID was never
      a statement about the target. Adopting is right (the live bug).

  Case (b) REJECT — ctx.task_id == target.task_id, but the attempt differs
      I held THIS card and it has been re-dispatched since. Exactly the
      state the guard reports: "The task was re-dispatched — your
      update comes from an old run." Adopting means: the old run
      takes over the identity of the new one.

The fix does not distinguish — it only compares the attempt IDs, never the
task IDs.
"""
from __future__ import annotations

import os
import sys

import pytest

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(HERE, ".."))

from mc_cli.commands import _cmd_ack  # noqa: E402
from mc_cli.config import Config  # noqa: E402

# Redirected to a per-test tmp_path by tests/conftest.py's autouse
# _isolate_mc_context_file fixture — never the real, host-shared file.
CTX_PATH = "/tmp/mc-context.env"
TASK_A = "aaaaaaaa-1111-2222-3333-444444444444"
TASK_B = "bbbbbbbb-1111-2222-3333-444444444444"
BOARD_1 = "board-1"


class _Client:
    shared: list | None = None

    def __init__(self, cfg, attempt_by_task=None, calls=None):
        self.cfg = cfg
        self.calls = calls if calls is not None else (
            type(self).shared if type(self).shared is not None else []
        )
        self.attempt_by_task = attempt_by_task or {}

    def request(self, method, path, body=None, **kw):
        self.calls.append((method, path, body, self.cfg.dispatch_attempt_id))
        if path.endswith("/detail"):
            tid = path.split("/tasks/")[1].split("/")[0]
            return {"id": tid, "board_id": BOARD_1,
                    "dispatch_attempt_id": self.attempt_by_task.get(tid)}
        return {"ok": True}


class _Args:
    task_id = None


@pytest.fixture(autouse=True)
def _ctx_file():
    yield
    if os.path.exists(CTX_PATH):
        os.remove(CTX_PATH)


def _ctx(task_id, attempt):
    with open(CTX_PATH, "w", encoding="utf-8") as f:
        f.write(f"TASK_ID={task_id}\nBOARD_ID={BOARD_1}\n"
                f"X_DISPATCH_ATTEMPT_ID={attempt}\n")


def _cfg(task_id, attempt):
    return Config(api_url="http://test:8000", agent_token="tok",
                  task_id=task_id, board_id=BOARD_1, dispatch_attempt_id=attempt)


# ── Case (a): heal — this is the live bug, adoption is right here ──

def test_probe_case_a_context_points_at_other_card_adoption_is_correct():
    """ctx points at A, B is acked. The attempt ID of A says nothing about
    B -> adopting the B ID is the right healing. This probe must be
    GREEN; it documents what the fix gets right."""
    _ctx(TASK_A, "attempt-A")
    _Client.shared = calls = []
    client = _Client(_cfg(TASK_A, "attempt-A"),
                     attempt_by_task={TASK_A: "attempt-A", TASK_B: "attempt-B"})
    assert _cmd_ack(_Args(), client, _cfg(TASK_A, "attempt-A").with_task_id(TASK_B)) == 0
    patch = [c for c in calls if c[0] == "PATCH"][0]
    assert patch[3] == "attempt-B"


# ── Fall (b): ablehnen — DIESE Karte wurde unter mir neu dispatcht ──

def test_probe_case_b_same_card_redispatched_under_me_must_not_adopt():
    """FINDING. Scenario poll_orphan_run (agents.py:_maybe_redispatch_orphaned_run):
    the card was considered orphaned, got a FRESH dispatch_attempt_id, stayed
    in_progress and with the SAME agent. The old run is still alive and calls
    `mc ack` on its own card.

    ctx.task_id == target.task_id, but the attempt ID has changed ->
    the guard would report 409. The fix adopts the new ID instead.
    """
    _ctx(TASK_A, "attempt-OLD-RUN")
    _Client.shared = calls = []
    cfg = _cfg(TASK_A, "attempt-OLD-RUN")
    client = _Client(cfg, attempt_by_task={TASK_A: "attempt-NEW-RUN"})
    _cmd_ack(_Args(), client, cfg)

    patch = [c for c in calls if c[0] == "PATCH"][0]
    assert patch[3] == "attempt-OLD-RUN", (
        "Der alte Run hat die Attempt-ID des NEUEN Runs adoptiert "
        f"(sent: {patch[3]!r}). On the own card, re-dispatched under "
        "it — here the CLI must reject instead of adopting, "
        "otherwise the server-side check runs empty for this path."
    )


def test_probe_case_b_poisons_context_for_all_following_calls():
    """FINDING, consequential damage. After the adopting ACK the NEW
    attempt ID sits in /tmp/mc-context.env — the old run is thereby allowed to write again
    not just for one call but for its entire remaining lifetime
    (`mc comment`, `mc patch`, `mc done`)."""
    _ctx(TASK_A, "attempt-OLD-RUN")
    cfg = _cfg(TASK_A, "attempt-OLD-RUN")
    _Client.shared = []
    client = _Client(cfg, attempt_by_task={TASK_A: "attempt-NEW-RUN"})
    _cmd_ack(_Args(), client, cfg)

    with open(CTX_PATH, encoding="utf-8") as f:
        ctx = dict(l.strip().partition("=")[::2] for l in f if "=" in l)
    assert ctx["X_DISPATCH_ATTEMPT_ID"] == "attempt-OLD-RUN", (
        f"Context file now carries {ctx['X_DISPATCH_ATTEMPT_ID']!r} — the "
        "old run keeps writing from here on with a valid header."
    )


def test_probe_write_failure_is_loud_against_real_filesystem():
    """Control probe on loudness WITHOUT monkeypatching builtins.open:
    a real OSError from the file system (path is a directory)."""
    from mc_cli.errors import UsageError
    if os.path.exists(CTX_PATH):
        os.remove(CTX_PATH)
    os.mkdir(CTX_PATH)
    try:
        cfg = _cfg(TASK_A, "attempt-A")
        client = _Client(cfg, attempt_by_task={TASK_B: "attempt-B"})
        with pytest.raises(UsageError, match="mc-context.env"):
            _cmd_ack(_Args(), client, cfg.with_task_id(TASK_B))
    finally:
        os.rmdir(CTX_PATH)
