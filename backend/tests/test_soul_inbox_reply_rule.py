"""The SOUL must tell agents to reply BACK into the thread.

Live finding 2026-07-28: the operator wrote to FreeCode from Telegram ("Hey @freecode").
The agent received the message, read it with `mc inbox`, understood it correctly and
answered — but only on its own screen:

    ● No active task. The message was only a short "Hey @freecode"
      operator, I am ready for the next task. What should I build?

This answer never reached the operator. Until then the SOUL only said "Answer a
QUESTION it contains with mc msg" — a greeting is technically not a question,
so the agent did not feel addressed to send anything back. Result:
The chat was one-sided — the operator reaches the agents, they do not reach the operator.

These tests pin the rule down so that a future rework of the SOUL does not
silently lose it again.
"""
import uuid

import pytest

from app.models.agent import Agent
from app.services.template_renderer import build_agent_context, render_agent_file


def _soul(comm_v2: bool = True, operator_name: str = "Mark") -> str:
    """Renders the SOUL for an agent — pattern from test_agent_docs_contract."""
    agent = Agent(
        id=uuid.uuid4(),
        name="FreeCode",
        role="developer",
        board_id=uuid.uuid4(),
        comm_v2=comm_v2,
    )
    ctx = build_agent_context(agent, agents_on_board=[])
    ctx["comm_v2"] = comm_v2
    ctx["operator_name"] = operator_name
    return render_agent_file("SOUL.md.j2", ctx)


def test_inbox_rule_demands_a_reply_into_the_thread():
    """The core: after every mc inbox a reply goes back."""
    soul = _soul()
    assert "mc inbox" in soul
    lowered = soul.lower()
    assert "reply into the thread" in lowered or "reply" in lowered
    assert "mc msg" in soul


def test_rule_covers_more_than_questions():
    """The actual bug: the old rule only applied to questions. A
    greeting, a hint, a correction must be answered just the same."""
    soul = _soul().lower()
    assert "not only questions" in soul or "every message" in soul


def test_rule_explains_why_screen_output_is_invisible():
    """Without the WHY a model does not stick to it — it has to understand
    that screen text does not reach the operator."""
    soul = _soul().lower()
    assert "screen" in soul
    assert "invisible" in soul or "not your screen" in soul


def test_rule_handles_course_correction():
    soul = _soul().lower()
    assert "course correction" in soul
    assert "discarded" in soul or "do not finish" in soul


def test_rule_handles_messages_on_finished_tasks():
    """Messages about finished tasks must not be brushed off with 'is closed'
    — that is exactly what the cursor bug in PR #150 was fixed for."""
    soul = _soul().lower()
    assert "already finished" in soul or "closed" in soul


def test_reply_style_is_scannable_not_prose():
    """Operator's wish 2026-07-30: chat replies scannable — bullets, bold
    lead-ins, short lines — instead of a wall of prose. The style is part of the
    reply rule: a reply the operator cannot skim is half
    lost."""
    soul = _soul().lower()
    assert "scannable" in soul
    assert "bullets" in soul
    assert "wall of text" in soul


def test_reply_style_threshold_is_sharp():
    """Measurement 2026-07-31: the old threshold "one or two sentences -> plain
    text" was a loophole — 2-4-sentence answers legitimately read as
    prose. New threshold: ONE short sentence may be plain, from two
    sentences or as soon as something enumerable is in it -> bullets."""
    soul = _soul().lower()
    assert "one short sentence" in soul
    assert "enumerable" in soul
    # The old loophole ("One or two sentences -> plain text") must not
    # slip back in. "One or two sentences are plenty" (reply length
    # for acks) is another, legitimate sentence — hence the full wording:
    assert "one or two sentences → plain text" not in soul


def test_reply_style_survives_without_comm_v2():
    """Measurement 2026-07-31: the style rule stood ONLY in the comm_v2 block — agents
    without comm_v2 (downloader, Shakespeare) really chat via Slack with the
    operator and did NOT have the rule AT ALL in the delivered SOUL. It must
    stand there ungated — but without dead comm_v2 tool references."""
    soul = _soul(comm_v2=False).lower()
    assert "scannable" in soul
    assert "bullets" in soul
    assert "wall of text" in soul
    assert "one short sentence" in soul
    assert "enumerable" in soul
    assert "update/evidence/next" in soul


def test_reply_style_separates_chat_from_report():
    """Chat != report: the Update/Evidence/Next scaffold belongs in
    task comments, not in thread replies."""
    soul = _soul().lower()
    assert "not a report" in soul
    assert "update/evidence/next" in soul


def test_operator_name_is_resolved_not_a_placeholder():
    """The rule names the operator by name — no raw {{ }} in the text."""
    soul = _soul(operator_name="Mark")
    assert "Mark" in soul
    assert "{{" not in soul


def test_rule_is_absent_without_comm_v2():
    """An agent without comm_v2 has no inbox — the rule would be a dead
    reference to a tool it does not have."""
    soul = _soul(comm_v2=False)
    assert "mc inbox" not in soul


def test_reply_targets_the_source_thread():
    """Live incident 2026-08-03: the agent read the operator message AFTER mc finish
    (the nudge only arrives at the turn boundary), answered with a bare `mc msg` —
    and the answer fell back to the DM thread (no active task any more),
    while the operator was waiting in the task thread. The rule must teach the explicit
    thread targeting with the footer ID."""
    soul = _soul()
    assert "mc msg --thread <id>" in soul
    lowered = soul.lower()
    assert "came from" in lowered
    assert "footer" in lowered
    # The WHY: a bare mc msg falls back to the task/DM thread.
    assert "dm thread" in lowered
    # The concrete failure mode: message about the task that was just closed.
    assert "mc finish" in soul


def test_reply_rule_kills_the_redelivery_excuse():
    """The agent dismissed the operator message as a 'redelivery of the briefing' and
    let it die unanswered in the wrong thread. A message
    with a thread footer was written by a human into a thread —
    the SOUL must say that explicitly. (Do not check for the bare word 'redelivery'
    — it is already in the at-least-once paragraph of the delivery docs.)"""
    soul = _soul().lower()
    assert "just a redelivery" in soul
    assert "a human wrote it into a thread" in soul


def test_tools_md_teaches_thread_targeting():
    """TOOLS.md is the reference doc of the two verbs — it must teach the same
    targeting as the SOUL, otherwise rule and reference drift."""
    from app.services.tools_md_builder import generate_tools_md

    tools_md = generate_tools_md(
        name="TestAgent", emoji="🤖", raw_token="tok", board_id="board-uuid-123",
        is_board_lead=False, comm_v2=True,
    )
    assert "mc msg --thread <id>" in tools_md
    assert "footer" in tools_md.lower()
