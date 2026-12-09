"""W5-E (2026-09-11): `mc ack` must advance /tmp/mc-context.env.

Live bug: Boss closed card 8e677227 via `mc ack 8e677227...` while
/tmp/mc-context.env still pointed at the PREVIOUS card (94fda9f9). The CLI
sent the stale X-Dispatch-Attempt-Id → HTTP 409 "Stale dispatch_attempt_id
— Erwartet: 5fbfe809..., gesendet: 067dc41a...". Worse than a failure: as
long as the old attempt id is still valid, downstream verbs (`mc patch`,
`mc comment`, ...) silently hit the WRONG card.

Fix contract:
1. `mc ack <B>` (context pointing at A) writes TASK_ID=B, BOARD_ID=B's
   board and B's CURRENT dispatch_attempt_id to /tmp/mc-context.env, and a
   directly-following PATCH hits B — with B's attempt id in the header.
2. Write failure is LOUD (UsageError), not a silent stderr warning.
3. Target assigned but never dispatched (dispatch_attempt_id=None): the
   PATCH goes out WITHOUT a stale attempt header and the context file gets
   an empty attempt id — no stale value survives for follow-up calls.
"""
from __future__ import annotations

import os
import sys

import pytest

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(HERE, ".."))

from mc_cli.commands import _cmd_ack  # noqa: E402
from mc_cli.config import Config  # noqa: E402
from mc_cli.errors import UsageError  # noqa: E402

# Redirected to a per-test tmp_path by tests/conftest.py's autouse
# _isolate_mc_context_file fixture — never the real, host-shared file.
CTX_PATH = "/tmp/mc-context.env"

TASK_A = "aaaaaaaa-1111-2222-3333-444444444444"
TASK_B = "bbbbbbbb-1111-2222-3333-444444444444"
BOARD_1 = "board-1"
ATTEMPT_A = "attempt-A"
ATTEMPT_B = "attempt-B"


class _Client:
    """Records calls; detail returns the TARGET task's attempt id.

    `_cmd_ack` rebinds the client (`type(client)(_replace(...))`) when the
    target attempt id differs — the rebound instance must keep recording
    into the SAME list as the original. Tests set `_Client.shared` before
    calling `_cmd_ack`; the constructor falls back to it when no explicit
    list is passed.
    """

    shared: list | None = None

    def __init__(self, cfg, attempt_by_task=None, calls=None):
        self.cfg = cfg
        self.calls = calls if calls is not None else (type(self).shared if type(self).shared is not None else [])
        self.attempt_by_task = attempt_by_task or {}

    def request(self, method, path, body=None, **kw):
        self.calls.append((method, path, body, self.cfg.dispatch_attempt_id))
        if path.endswith("/detail"):
            tid = path.split("/tasks/")[1].split("/")[0]
            return {
                "id": tid,
                "board_id": BOARD_1,
                "dispatch_attempt_id": self.attempt_by_task.get(tid),
            }
        return {"ok": True}


class _Args:
    task_id = None


def _write_ctx(task_id: str, attempt_id: str) -> None:
    with open(CTX_PATH, "w", encoding="utf-8") as f:
        f.write(f"TASK_ID={task_id}\n")
        f.write(f"BOARD_ID={BOARD_1}\n")
        f.write(f"X_DISPATCH_ATTEMPT_ID={attempt_id}\n")


def _read_ctx() -> dict[str, str]:
    out: dict[str, str] = {}
    with open(CTX_PATH, encoding="utf-8") as f:
        for line in f:
            k, _, v = line.strip().partition("=")
            out[k] = v
    return out


@pytest.fixture(autouse=True)
def _ctx_file():
    yield
    if os.path.exists(CTX_PATH):
        os.remove(CTX_PATH)


def _read_ctx_after_ack_with_followup_patch():
    """DoD: after `mc ack B` the context points at B, and a PATCH
    right after it goes to B — not to A."""
    _write_ctx(TASK_A, ATTEMPT_A)
    cfg = Config(
        api_url="http://test:8000",
        agent_token="tok",
        task_id=TASK_A,
        board_id=BOARD_1,
        dispatch_attempt_id=ATTEMPT_A,
    )
    _Client.shared = calls = []
    client = _Client(cfg, attempt_by_task={TASK_A: ATTEMPT_A, TASK_B: ATTEMPT_B})
    # `mc ack <B>` — explizite ID via positional arg (__main__ wendet
    # with_task_id an; hier direkt, gleiche Semantik).
    rc = _cmd_ack(_Args(), client, cfg.with_task_id(TASK_B))
    assert rc == 0

    ctx = _read_ctx()
    assert ctx["TASK_ID"] == TASK_B, "context must follow the acked card"
    assert ctx["BOARD_ID"] == BOARD_1
    assert ctx["X_DISPATCH_ATTEMPT_ID"] == ATTEMPT_B

    # The ACK PATCH itself carries B's attempt id (otherwise 409 stale):
    patch_calls = [c for c in calls if c[0] == "PATCH"]
    assert len(patch_calls) == 1
    method, path, body, attempt = patch_calls[0]
    assert path == f"/api/v1/agent/boards/{BOARD_1}/tasks/{TASK_B}"
    assert body == {"status": "in_progress"}
    assert attempt == ATTEMPT_B
    return ctx


def test_ack_b_moves_context_from_a_to_b_and_patch_hits_b():
    _read_ctx_after_ack_with_followup_patch()


def test_ack_env_style_same_context_adopts_fresh_attempt():
    """Case (a) HEAL — env-style ack without a positional ID: the context
    points at THIS card, but I hold NO attempt header
    (dispatch_attempt_id empty — e.g. poll.sh never wrote
    X_DISPATCH_ATTEMPT_ID). No claim of ownership: the backend detail is
    the truth, the fresh attempt ID is adopted."""
    _write_ctx(TASK_A, "")
    cfg = Config(
        api_url="http://test:8000",
        agent_token="tok",
        task_id=TASK_A,
        board_id=BOARD_1,
        dispatch_attempt_id=None,
    )
    _Client.shared = []
    client = _Client(cfg, attempt_by_task={TASK_A: ATTEMPT_A})
    assert _cmd_ack(_Args(), client, cfg) == 0
    ctx = _read_ctx()
    assert ctx["TASK_ID"] == TASK_A
    assert ctx["X_DISPATCH_ATTEMPT_ID"] == ATTEMPT_A
    patch_calls = [c for c in client.calls if c[0] == "PATCH"]
    assert patch_calls[0][3] == ATTEMPT_A


def test_ack_same_card_redispatched_with_valid_old_attempt_rejects():
    """Case (b) REJECT — env-style ack without a positional ID: I held
    THIS card (context_task_id == task_id) with a valid old
    header, and it was re-dispatched under me (e.g.
    poll_orphan_run). The PATCH goes out WITH the own header, the
    server 409 is translated into plain text (both IDs) — instead of adopting the new
    attempt ID and letting the guard run empty for this path
    ."""
    _write_ctx(TASK_A, "attempt-OLD-RUN")
    cfg = Config(
        api_url="http://test:8000",
        agent_token="tok",
        task_id=TASK_A,
        board_id=BOARD_1,
        dispatch_attempt_id="attempt-OLD-RUN",
    )

    class _Stale409(_Client):
        """Emuliert den Serverguard: PATCH mit stale Header -> 409."""
        def request(self, method, path, body=None, **kw):
            self.calls.append((method, path, body, self.cfg.dispatch_attempt_id))
            if path.endswith("/detail"):
                tid = path.split("/tasks/")[1].split("/")[0]
                return {"id": tid, "board_id": BOARD_1,
                        "dispatch_attempt_id": self.attempt_by_task.get(tid)}
            from mc_cli.errors import ClientError
            raise ClientError(
                f"HTTP 409 PATCH {path}: Stale dispatch_attempt_id — "
                f"Erwartet: attempt-NEW-RUN, gesendet: "
                f"{self.cfg.dispatch_attempt_id}"
            )

    _Client.shared = []
    client = _Stale409(cfg, attempt_by_task={TASK_A: "attempt-NEW-RUN"})
    with pytest.raises(UsageError, match="re-dispatched"):
        _cmd_ack(_Args(), client, cfg)
    # The PATCH carried the OWN (old) header — not the new ID:
    patch_calls = [c for c in client.calls if c[0] == "PATCH"]
    assert len(patch_calls) == 1
    assert patch_calls[0][3] == "attempt-OLD-RUN"
    # On abort the old context stays untouched:
    ctx = _read_ctx()
    assert ctx["X_DISPATCH_ATTEMPT_ID"] == "attempt-OLD-RUN", (
        "the old context must stay untouched on abort"
    )


def test_ack_foreign_card_with_stale_env_adopts_target_attempt():
    """Case (a) with an explicit ID and a worthless own header: the context
    points at card A, card B is acked — my attempt ID (from A)
    says nothing about B. Adopting B's attempt ID stays correct."""
    _write_ctx(TASK_A, "attempt-A")
    cfg = Config(
        api_url="http://test:8000",
        agent_token="tok",
        task_id=TASK_A,
        board_id=BOARD_1,
        dispatch_attempt_id="attempt-A",
    )
    _Client.shared = calls = []
    client = _Client(cfg, attempt_by_task={TASK_B: ATTEMPT_B})
    assert _cmd_ack(_Args(), client, cfg.with_task_id(TASK_B)) == 0
    patch_calls = [c for c in calls if c[0] == "PATCH"]
    assert patch_calls[0][3] == ATTEMPT_B
    ctx = _read_ctx()
    assert ctx["TASK_ID"] == TASK_B
    assert ctx["X_DISPATCH_ATTEMPT_ID"] == ATTEMPT_B


def test_ack_patch_header_follows_target_attempt_id():
    """Header binding like _cmd_park: the PATCH must carry the attempt ID of the TARGET
    — the origin of the 409 in the live bug."""
    _write_ctx(TASK_A, ATTEMPT_A)
    cfg = Config(
        api_url="http://test:8000",
        agent_token="tok",
        task_id=TASK_A,
        board_id=BOARD_1,
        dispatch_attempt_id=ATTEMPT_A,
    )
    _Client.shared = calls = []
    client = _Client(cfg, attempt_by_task={TASK_B: ATTEMPT_B})
    _cmd_ack(_Args(), client, cfg.with_task_id(TASK_B))
    patch_calls = [c for c in calls if c[0] == "PATCH"]
    assert patch_calls[0][3] == ATTEMPT_B

def test_ack_assigned_but_never_dispatched_clears_attempt_and_header():
    """Card is assigned to me but not actively dispatched
    (dispatch_attempt_id=None): PATCH without attempt header (the backend
    accepts a missing header if the task has none), context file
    with an EMPTY attempt ID — no stale value for follow-up calls."""
    _write_ctx(TASK_A, ATTEMPT_A)
    cfg = Config(
        api_url="http://test:8000",
        agent_token="tok",
        task_id=TASK_A,
        board_id=BOARD_1,
        dispatch_attempt_id=ATTEMPT_A,
    )
    _Client.shared = calls = []
    client = _Client(cfg, attempt_by_task={TASK_B: None})
    assert _cmd_ack(_Args(), client, cfg.with_task_id(TASK_B)) == 0
    patch_calls = [c for c in calls if c[0] == "PATCH"]
    assert patch_calls[0][3] is None
    ctx = _read_ctx()
    assert ctx["TASK_ID"] == TASK_B
    assert ctx["X_DISPATCH_ATTEMPT_ID"] == ""


def test_ack_idempotent_in_progress_still_advances_context():
    """400 'In Progress -> In Progress' stays idempotent success — and
    STILL carries the context forward (otherwise exactly the W5-E state
    persists when poll.sh has already claimed)."""
    _write_ctx(TASK_A, ATTEMPT_A)

    class _AlreadyInProgress(_Client):
        def request(self, method, path, body=None, **kw):
            self.calls.append((method, path, body, self.cfg.dispatch_attempt_id))
            if path.endswith("/detail"):
                tid = path.split("/tasks/")[1].split("/")[0]
                return {
                    "id": tid,
                    "board_id": BOARD_1,
                    "dispatch_attempt_id": self.attempt_by_task.get(tid),
                }
            if method == "PATCH":
                raise RuntimeError(
                    "400: Ungültiger Status-Übergang: In Progress → In Progress"  # lang-de-ok: German backend detail text
                )
            return {"ok": True}

    cfg = Config(
        api_url="http://test:8000",
        agent_token="tok",
        task_id=TASK_A,
        board_id=BOARD_1,
        dispatch_attempt_id=ATTEMPT_A,
    )
    client = _AlreadyInProgress(cfg, attempt_by_task={TASK_B: ATTEMPT_B})
    assert _cmd_ack(_Args(), client, cfg.with_task_id(TASK_B)) == 0
    ctx = _read_ctx()
    assert ctx["TASK_ID"] == TASK_B
    assert ctx["X_DISPATCH_ATTEMPT_ID"] == ATTEMPT_B


def test_context_write_failure_is_loud(monkeypatch):
    """A write error must not slip through silently — otherwise
    the next mc call works on the old context (core of the W5-E bug)."""
    _write_ctx(TASK_A, ATTEMPT_A)
    cfg = Config(
        api_url="http://test:8000",
        agent_token="tok",
        task_id=TASK_A,
        board_id=BOARD_1,
        dispatch_attempt_id=ATTEMPT_A,
    )
    client = _Client(cfg, attempt_by_task={TASK_B: ATTEMPT_B})

    import builtins

    real_open = builtins.open

    def _boom(path, *a, **kw):
        if path == CTX_PATH:
            raise OSError(13, "Permission denied")
        return real_open(path, *a, **kw)

    monkeypatch.setattr(builtins, "open", _boom)
    with pytest.raises(UsageError, match="mc-context.env"):
        _cmd_ack(_Args(), client, cfg.with_task_id(TASK_B))
