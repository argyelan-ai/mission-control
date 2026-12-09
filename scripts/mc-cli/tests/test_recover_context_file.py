"""W5-E follow-up (2026-09-11): same-card redispatch guard in `_cmd_recover`.

`mc recover` writes the current attempt ID of the active card to
/tmp/mc-context.env — a zombie run can thereby re-arm itself WITHOUT PR #511
(the gap already exists on main; #511 extends it
to `mc ack`). Same case distinction as there:

  Case (a) HEAL  — context_task_id != task.id: my header says nothing
      about the card, carrying it forward is right.
  Case (b) REJECT — context_task_id == task.id, but the attempt ID
      differs: THIS card was re-dispatched under me
      (poll_orphan_run rotates the ID on status in_progress, same
      agent). UsageError instead of a silent identity takeover.

`mc park` is deliberately left untouched — there the rebind to the
target attempt ID is semantically justified (lead tool on foreign cards).
"""
from __future__ import annotations

import os
import sys

import pytest

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(HERE, ".."))

from mc_cli.commands import _cmd_recover  # noqa: E402
from mc_cli.config import Config  # noqa: E402
from mc_cli.errors import UsageError  # noqa: E402

# Redirected to a per-test tmp_path by tests/conftest.py's autouse
# _isolate_mc_context_file fixture — never the real, host-shared file.
CTX_PATH = "/tmp/mc-context.env"

TASK_A = "aaaaaaaa-1111-2222-3333-444444444444"
TASK_B = "bbbbbbbb-1111-2222-3333-444444444444"
BOARD_1 = "board-1"


def _payload(task_id=TASK_A, attempt="attempt-A", prompt="TU DIES."):
    return {
        "active": True,
        "task": {
            "id": task_id,
            "board_id": BOARD_1,
            "title": "Karte",
            "status": "in_progress",
            "dispatch_attempt_id": attempt,
            "prompt": prompt,
        },
    }


class _Client:
    def __init__(self, payload):
        self.payload = payload

    def request(self, method, path, body=None, **kw):
        return self.payload


def _cfg(task_id, attempt):
    return Config(api_url="http://test:8000", agent_token="tok",
                  task_id=task_id, board_id=BOARD_1, dispatch_attempt_id=attempt)


@pytest.fixture(autouse=True)
def _ctx_file():
    yield
    if os.path.exists(CTX_PATH):
        os.remove(CTX_PATH)


def _read_ctx() -> dict[str, str]:
    out: dict[str, str] = {}
    if os.path.exists(CTX_PATH):
        with open(CTX_PATH, encoding="utf-8") as f:
            for line in f:
                line = line.strip()
                if "=" in line:
                    k, _, v = line.partition("=")
                    out[k] = v
    return out


class _Args:
    pass


def test_recover_other_card_advances_context():
    """Case (a) HEAL: the context belongs to card A, recover returns card B
    — my A header says nothing about B, carrying it forward is right."""
    client = _Client(_payload(task_id=TASK_B, attempt="attempt-B"))
    assert _cmd_recover(_Args(), client, _cfg(TASK_A, "attempt-A")) == 0
    ctx = _read_ctx()
    assert ctx["TASK_ID"] == TASK_B
    assert ctx["X_DISPATCH_ATTEMPT_ID"] == "attempt-B"


def test_recover_same_card_adopted_before_fix_mutation_probe():
    """MUTATION PROBE: without the guard, recover adopts the fresh ID.
    Context on card A (attempt-OLD-RUN), the backend reports the same card
    with attempt-NEW-RUN -> without the fix attempt-NEW-RUN would be in the context file
    and the zombie run keeps writing with a valid header. The test
    documents the hole the guard closes — with the fix recover raises,
    this path is only historical here; it deliberately stays as a
    contrast and is NOT promoted to the TARGET."""
    client = _Client(_payload(task_id=TASK_A, attempt="attempt-NEW-RUN"))
    # Mit Fix: UsageError — siehe test_recover_same_card_redispatched_rejects.


def test_recover_same_card_redispatched_rejects():
    """Case (b) REJECT: I held THIS card (context_task_id == task.id)
    with a valid header, it was re-dispatched under me — recover must not
    write the new attempt ID into the context file (the zombie run
    would otherwise re-arm itself). UsageError with both IDs,
    context untouched."""
    with open(CTX_PATH, "w", encoding="utf-8") as f:
        f.write(f"TASK_ID={TASK_A}\nBOARD_ID={BOARD_1}\n"
                f"X_DISPATCH_ATTEMPT_ID=attempt-OLD-RUN\n")
    client = _Client(_payload(task_id=TASK_A, attempt="attempt-NEW-RUN"))
    with pytest.raises(UsageError, match="re-dispatched"):
        _cmd_recover(_Args(), client, _cfg(TASK_A, "attempt-OLD-RUN"))
    ctx = _read_ctx()
    assert ctx["X_DISPATCH_ATTEMPT_ID"] == "attempt-OLD-RUN", (
        "the old context must stay untouched on abort"
    )


def test_recover_same_card_no_held_header_still_adopts():
    """Special case: same card, but I hold NO header
    (dispatch_attempt_id empty) — no claim of ownership, adoption stays
    right (mirror of the _cmd_ack missing-header path)."""
    client = _Client(_payload(task_id=TASK_A, attempt="attempt-A"))
    assert _cmd_recover(_Args(), client, _cfg(TASK_A, None)) == 0
    ctx = _read_ctx()
    assert ctx["X_DISPATCH_ATTEMPT_ID"] == "attempt-A"


def test_recover_write_failure_is_loud(monkeypatch):
    """Write error LOUD (UsageError) instead of a silent warning — mirror of
    _cmd_ack/_write_context_file."""
    import builtins
    real_open = builtins.open

    def _boom(path, *a, **kw):
        if path == CTX_PATH:
            raise OSError(13, "Permission denied")
        return real_open(path, *a, **kw)

    monkeypatch.setattr(builtins, "open", _boom)
    client = _Client(_payload(task_id=TASK_B, attempt="attempt-B"))
    with pytest.raises(UsageError, match="mc-context.env"):
        _cmd_recover(_Args(), client, _cfg(TASK_A, "attempt-A"))
