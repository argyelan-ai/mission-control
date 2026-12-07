"""Tests for `mc finish --needs-decision "<question>"` (incident 2026-09-11).

The incident: a card was done at 05:40 — CI green, proof run passed,
reflection written. At 08:30 it was still `in_progress`, because
the worker had posted a comment "Parked, waiting for the
rollout decision" instead of `mc finish`. Via `blocked_by_task_id` the
parent card hung in `blocked` because of it. The worker did not misbehave —
"done, but someone has to decide" was not a state the CLI
could express.

`--needs-decision` closes the card normally AND puts the question on the
way to the operator (open thread question, #496) and on the card itself
(comment `needs_decision`). NO new status.

The order is part of the contract and is pinned down here:
  preflight → ask → card comment → reflection → status PATCH
The ask endpoint resolves the task via `agent.current_task_id` — after the
PATCH to `done` that is a 409 for an ordinary worker. So the question
MUST go out before the status change, otherwise it fizzles.
"""
import datetime as _dt
import os
import sys
from unittest.mock import MagicMock

import pytest

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(HERE, ".."))

from mc_cli import commands  # noqa: E402
from mc_cli.errors import UsageError  # noqa: E402


GOOD_REFLECTION = (
    "## Was wurde gemacht\nRollout-Skript gebaut, CI 6/6 gruen.\n\n"
    "## Was hat funktioniert\nBeweislauf gegen die echte Stack-Instanz.\n\n"
    "## Was war unklar\nOb der Rollout heute oder nach dem Release faehrt.\n\n"  # lang-de-ok: reflection heading (wire format)
    "## Lesson fuer Agent-Memory\nFertige Arbeit wird geschlossen, nicht geparkt.\n"  # lang-de-ok: reflection heading (wire format)
)
QUESTION = "Roll out tonight or only after the release on Monday?"

BOARD_ID = "11111111-1111-1111-1111-111111111111"
TASK_ID = "22222222-2222-2222-2222-222222222222"
AGENT_ID = "33333333-3333-3333-3333-333333333333"


class _Args:
    def __init__(self, message=GOOD_REFLECTION, review=False, task_id=None,
                 needs_decision=None, force=False):
        self.message = message
        self.review = review
        self.task_id = task_id
        self.needs_decision = needs_decision
        self.force = force


def _mock_cfg():
    cfg = MagicMock()
    cfg.require_task_context.return_value = (BOARD_ID, TASK_ID)
    return cfg


def _mock_client(responses):
    """responses: list of (method, path_substr, value-or-exception), in order."""
    client = MagicMock()
    calls = []

    def request(method, path, body=None, **kw):
        calls.append({"method": method, "path": path, "body": body})
        for i, (m, p, value) in enumerate(responses):
            if m == method and p in path:
                responses.pop(i)
                if isinstance(value, Exception):
                    raise value
                return value
        raise AssertionError(
            f"unmocked request: {method} {path}\nremaining: {responses}"
        )

    client.request.side_effect = request
    client.calls = calls
    return client


def _task(status="in_progress", agent_id=AGENT_ID):
    return {"id": TASK_ID, "status": status, "assigned_agent_id": agent_id}


def _happy_responses(target="done"):
    return [
        ("GET", "/detail", _task()),
        ("GET", "/checklist", []),
        ("GET", "/comments", []),
        ("POST", "/tasks/current/ask", {"message_id": "m1", "thread_id": "t1"}),
        ("POST", "/comments", {"id": "c-question"}),
        ("POST", "/comments", {"id": "c-reflection"}),
        ("PATCH", "/tasks/", {"status": target}),
    ]


def _posts(client):
    return [c for c in client.calls if c["method"] == "POST"]


# ── An empty question is worse than none ───────────────────────────────────


@pytest.mark.parametrize("empty", ["", "   ", "\n", "\t  \n"])
def test_empty_question_rejected_before_any_http(empty):
    cfg = _mock_cfg()
    client = MagicMock()
    with pytest.raises(UsageError) as exc:
        commands._cmd_finish(_Args(needs_decision=empty), client, cfg)
    assert "--needs-decision" in str(exc.value)
    # Not a single HTTP call — neither question nor reflection nor status.
    client.request.assert_not_called()


def test_empty_question_rejected_even_with_broken_reflection():
    """The question check must not replace the reflection duty — but
    an empty question is an abort in every case."""
    cfg = _mock_cfg()
    client = MagicMock()
    with pytest.raises(UsageError):
        commands._cmd_finish(_Args(message="zu kurz", needs_decision=""), client, cfg)
    client.request.assert_not_called()


def test_reflection_still_mandatory_with_needs_decision():
    """`--needs-decision` is no shortcut around the reflection duty."""
    cfg = _mock_cfg()
    client = MagicMock()
    with pytest.raises(UsageError) as exc:
        commands._cmd_finish(
            _Args(message="## Was wurde gemacht\nnur ein Feld\n", needs_decision=QUESTION),
            client, cfg,
        )
    assert "incomplete" in str(exc.value)
    client.request.assert_not_called()


# ── Happy path: Frage geht raus, Karte schliesst ───────────────────────────


def test_question_reaches_operator_and_card_then_status_closes():
    cfg = _mock_cfg()
    client = _mock_client(_happy_responses())
    rc = commands._cmd_finish(_Args(needs_decision=QUESTION), client, cfg)
    assert rc == 0

    posts = _posts(client)
    assert len(posts) == 3

    # 1. Der Weg an den Operator (#496): offene Thread-Frage, non-blocking.
    ask = posts[0]
    assert ask["path"].endswith("/tasks/current/ask")
    assert ask["body"]["question"] == QUESTION
    assert ask["body"]["blocking"] is False, "a closing card must not park"
    assert ask["body"]["to"] == "mark"

    # 2. Findable ON the card, not only as a message.
    card = posts[1]
    assert card["path"].endswith("/comments")
    assert card["body"]["comment_type"] == "needs_decision"
    assert QUESTION in card["body"]["content"]

    # 3. Reflexionspflicht unveraendert.
    refl = posts[2]
    assert refl["body"]["comment_type"] == "reflection"

    # 4. Status change last — otherwise the ask endpoint can no longer
    #    resolve the task via current_task_id.
    assert client.calls[-1]["method"] == "PATCH"
    assert client.calls[-1]["body"]["status"] == "done"


def test_needs_decision_combines_with_review():
    cfg = _mock_cfg()
    client = _mock_client(_happy_responses(target="review"))
    rc = commands._cmd_finish(_Args(needs_decision=QUESTION, review=True), client, cfg)
    assert rc == 0
    assert client.calls[-1]["body"]["status"] == "review"
    assert any(c["path"].endswith("/tasks/current/ask") for c in _posts(client))


def test_question_is_stripped_not_trimmed_away():
    cfg = _mock_cfg()
    client = _mock_client(_happy_responses())
    commands._cmd_finish(_Args(needs_decision=f"  {QUESTION}  "), client, cfg)
    assert _posts(client)[0]["body"]["question"] == QUESTION


# ── Without the flag everything stays as before ────────────────────────────


def test_without_flag_no_ask_call():
    """Regression guard: the normal close must not produce a question."""
    cfg = _mock_cfg()
    client = _mock_client([
        ("GET", "/detail", _task()),
        ("GET", "/checklist", []),
        ("GET", "/comments", []),
        ("POST", "/comments", {"id": "c-reflection"}),
        ("PATCH", "/tasks/", {"status": "done"}),
    ])
    rc = commands._cmd_finish(_Args(), client, cfg)
    assert rc == 0
    assert not any("/ask" in c["path"] for c in client.calls)
    assert all(c["body"]["comment_type"] == "reflection" for c in _posts(client))


# ── Fehlschlaege hinterlassen keinen Muell ─────────────────────────────────


def test_failing_ask_aborts_before_reflection():
    """If the way to the operator does not work, the card is NOT
    closed — a silent question is exactly the failure mode the flag is
    meant to prevent. And no half audit trail is left behind."""
    cfg = _mock_cfg()
    client = _mock_client([
        ("GET", "/detail", _task()),
        ("GET", "/checklist", []),
        ("GET", "/comments", []),
        ("POST", "/tasks/current/ask", RuntimeError("HTTP 409: Kein aktiver Task")),
    ])
    with pytest.raises(RuntimeError):
        commands._cmd_finish(_Args(needs_decision=QUESTION), client, cfg)
    assert not any(c["path"].endswith("/comments") and c["method"] == "POST"
                   for c in client.calls)
    assert not any(c["method"] == "PATCH" for c in client.calls)


def test_retry_after_reflection_does_not_duplicate_the_question():
    """Honest retry path: a previous `--needs-decision` round got as far as
    the reflection (so a matching
    `needs_decision` comment already hangs ON the card — the reliable marker, not
    just the fresh reflection) and then failed at the PATCH. The second
    `mc finish --needs-decision` may only set the status."""
    recent = (_dt.datetime.now(_dt.timezone.utc) - _dt.timedelta(seconds=30)).isoformat()
    cfg = _mock_cfg()
    client = _mock_client([
        ("GET", "/detail", _task()),
        ("GET", "/checklist", []),
        ("GET", "/comments", [
            {
                "comment_type": "needs_decision",
                "author_type": "agent",
                "author_agent_id": AGENT_ID,
                "created_at": recent,
                "content": f"**Frage an den Operator**\n{QUESTION}\n",
            },
            {
                "comment_type": "reflection",
                "author_type": "agent",
                "author_agent_id": AGENT_ID,
                "created_at": recent,
            },
        ]),
        ("PATCH", "/tasks/", {"status": "done"}),
    ])
    rc = commands._cmd_finish(_Args(needs_decision=QUESTION), client, cfg)
    assert rc == 0
    assert not _posts(client), "kein zweiter ask, kein zweiter Kommentar"


def test_recent_reflection_from_other_source_still_sends_the_question():
    """Counter-case to the honest retry (review finding PR #528, first branch):
    the last reflection in the dedup window did NOT come from a previous
    `--needs-decision` run (e.g. a separate `mc comment reflection` or an
    `mc finish` attempt without the flag) — NO
    `needs_decision` comment with this question hangs on the card yet. The question must
    go out anyway; only the second reflection is still skipped."""
    recent = (_dt.datetime.now(_dt.timezone.utc) - _dt.timedelta(seconds=30)).isoformat()
    cfg = _mock_cfg()
    client = _mock_client([
        ("GET", "/detail", _task()),
        ("GET", "/checklist", []),
        ("GET", "/comments", [{
            "comment_type": "reflection",
            "author_type": "agent",
            "author_agent_id": AGENT_ID,
            "created_at": recent,
        }]),
        ("POST", "/tasks/current/ask", {"message_id": "m1", "thread_id": "t1"}),
        ("POST", "/comments", {"id": "c-question"}),
        ("PATCH", "/tasks/", {"status": "done"}),
    ])
    rc = commands._cmd_finish(_Args(needs_decision=QUESTION), client, cfg)
    assert rc == 0

    posts = _posts(client)
    assert len(posts) == 2, "question goes out, but no second reflection (dedup still holds)"
    assert posts[0]["path"].endswith("/tasks/current/ask")
    assert posts[1]["path"].endswith("/comments")
    assert posts[1]["body"]["comment_type"] == "needs_decision"
    assert client.calls[-1]["method"] == "PATCH"


# ── Zweiter Zweig: Karte steht bereits im Zielstatus (skip_patch) ──────────


def test_already_closed_card_with_question_already_posted_is_noop():
    """Genuine idempotency case: the card is already done AND the question hangs
    on it already (needs_decision comment exists) — a pure no-op."""
    cfg = _mock_cfg()
    client = _mock_client([
        ("GET", "/detail", _task(status="done")),
        ("GET", "/comments", [{
            "comment_type": "needs_decision",
            "content": f"**Frage an den Operator**\n{QUESTION}\n",
        }]),
    ])
    rc = commands._cmd_finish(_Args(needs_decision=QUESTION), client, cfg)
    assert rc == 0
    assert not any(c["method"] in ("POST", "PATCH") for c in client.calls)


def test_already_closed_card_without_question_surfaces_delivery_failure():
    """Second branch from the review finding: the card is already in the
    target status, but the question was NEVER asked (no needs_decision
    comment present). That must not stay silent — the card cannot
    be closed again, but the send attempt AND a
    failure (typically 409, because `agent.current_task_id` is already cleared after the
    close) must be visible instead of faking rc=0."""
    cfg = _mock_cfg()
    client = _mock_client([
        ("GET", "/detail", _task(status="done")),
        ("GET", "/comments", []),
        ("POST", "/tasks/current/ask", RuntimeError("HTTP 409: Kein aktiver Task")),
    ])
    with pytest.raises(RuntimeError):
        commands._cmd_finish(_Args(needs_decision=QUESTION), client, cfg)
    assert not any(c["method"] == "PATCH" for c in client.calls)


def test_already_closed_card_without_question_delivers_when_ask_still_resolves():
    """Same starting point as above, but the ask call succeeds anyway
    (e.g. `agent.current_task_id` still points at the card) — the question goes
    out cleanly, no PATCH needed anymore."""
    cfg = _mock_cfg()
    client = _mock_client([
        ("GET", "/detail", _task(status="done")),
        ("GET", "/comments", []),
        ("POST", "/tasks/current/ask", {"message_id": "m1", "thread_id": "t1"}),
        ("POST", "/comments", {"id": "c-question"}),
    ])
    rc = commands._cmd_finish(_Args(needs_decision=QUESTION), client, cfg)
    assert rc == 0
    posts = _posts(client)
    assert len(posts) == 2
    assert posts[1]["body"]["comment_type"] == "needs_decision"
    assert not any(c["method"] == "PATCH" for c in client.calls)


def test_already_closed_card_without_flag_still_pure_noop():
    """Regression guard: WITHOUT --needs-decision the skip_patch path stays
    exactly as before — a single GET, nothing else. The additional
    comments read happens ONLY if a question is actually in play."""
    cfg = _mock_cfg()
    client = _mock_client([("GET", "/detail", _task(status="done"))])
    rc = commands._cmd_finish(_Args(), client, cfg)
    assert rc == 0
    assert len(client.calls) == 1


def test_open_checklist_blocks_before_the_question_goes_out():
    cfg = _mock_cfg()
    client = _mock_client([
        ("GET", "/detail", _task()),
        ("GET", "/checklist", [{"id": "i-1", "title": "Beweislauf", "status": "pending"}]),
    ])
    with pytest.raises(UsageError):
        commands._cmd_finish(_Args(needs_decision=QUESTION), client, cfg)
    assert not any(c["method"] == "POST" for c in client.calls)


# ── argparse-Verdrahtung ───────────────────────────────────────────────────


def test_flag_is_wired_and_requires_a_value():
    import argparse

    p = argparse.ArgumentParser(prog="finish")
    commands._add_finish_args(p)
    parsed = p.parse_args([GOOD_REFLECTION, "--needs-decision", QUESTION])
    assert parsed.needs_decision == QUESTION
    # Without the flag: None — the normal close.
    assert p.parse_args([GOOD_REFLECTION]).needs_decision is None
    # A flag without a value is an argparse error, not a silent "some question".
    with pytest.raises(SystemExit):
        p.parse_args([GOOD_REFLECTION, "--needs-decision"])
