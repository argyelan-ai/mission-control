"""The SOUL must tell agents: chat order → chat answer.

Live finding 2026-08-01 (movie-search task): the order arrived in the team chat,
the agent completed it cleanly and sent the report — which by design landed
only in the reports channel. In the chat thread where the operator had asked, no
answer ever arrived. Technically correct behaviour (report gate → reports channel),
but the operator had to switch channels to learn how their own
order went.

The rule: if the order came from a chat thread, after `mc report` and
before `mc finish` a short result summary goes via `mc msg`
into exactly this conversation. If the order came from the board/UI without chat, it stays
quiet — a summary nobody asked for is noise.

These tests pin the rule down so that a future SOUL rework does not
silently lose it again (pattern: test_soul_inbox_reply_rule).
"""
import uuid

from app.models.agent import Agent
from app.services.reference_docs_builder import generate_reference_docs
from app.services.template_renderer import build_agent_context, render_agent_file


def _soul(role: str = "developer", comm_v2: bool = True, name: str = "FreeCode") -> str:
    """Renders the SOUL via the production template path."""
    agent = Agent(
        id=uuid.uuid4(),
        name=name,
        role=role,
        board_id=uuid.uuid4(),
        comm_v2=comm_v2,
    )
    ctx = build_agent_context(agent, agents_on_board=[])
    ctx["comm_v2"] = comm_v2
    return render_agent_file("SOUL.md.j2", ctx)


def _rule_section(soul: str) -> str:
    """The section between the rule heading and the next headline."""
    start = soul.index("Chat order → chat answer")
    rest = soul[start:]
    end = rest.find("\n**FALLBACK DISCIPLINE")
    return rest if end == -1 else rest[:end]


def test_rule_exists_in_reports_section():
    """The core: the reports section teaches the chat answer after the report."""
    soul = _soul()
    section = _rule_section(soul)
    assert "mc report" in section
    assert "mc msg" in section
    assert "mc finish" in section


def test_rule_applies_without_comm_v2():
    """The trigger of the live finding was an agent WITHOUT comm_v2 — the rule
    must not sit behind the comm_v2 gate, `mc msg` is server-side
    ungated."""
    soul = _soul(comm_v2=False)
    assert "Chat order → chat answer" in soul


def test_rule_teaches_thread_targeting():
    """If the conversation does not live in the current task thread, the agent must
    know how to reach it anyway: --thread <id> from the footer."""
    section = _rule_section(_soul())
    assert "--thread" in section
    assert "footer" in section.lower()


def test_rule_says_when_to_stay_silent():
    """Board/UI orders without a chat conversation get NO summary —
    otherwise every task completion creates a new Slack thread (noise)."""
    section = _rule_section(_soul()).lower()
    assert "skip" in section
    assert "noise" in section


def test_rule_forbids_report_duplication():
    """The chat answer is short and does not replace the report — no
    scaffolding, no second report in the thread."""
    section = _rule_section(_soul()).lower()
    assert "one or two sentences" in section
    assert "scaffolding" in section


def test_orchestrator_owns_the_origin_thread_after_delegation():
    """Boss delegates and consolidates ("whoever dispatches, sends") — the same
    duty applies to the chat answer: the originating thread of the order
    gets the summary from Boss, not from the subtask worker."""
    soul = _soul(role="Orchestrator", name="Boss")
    assert "Chat origin → chat answer (consolidation duty)" in soul
    idx = soul.index("consolidation duty")
    window = soul[idx : idx + 700]
    assert "--thread" in window
    assert "origin" in window.lower()


def test_report_doc_teaches_the_same_rule():
    """docs/report.md.j2 is the reference version of the reports section —
    SOUL and docs must teach the same rule, otherwise one of them drifts."""
    docs = generate_reference_docs({"operator_name": "TestOp"})
    content = docs["report"]
    assert "Chat order → chat answer" in content
    assert "--thread" in content
    assert "skip" in content.lower()


def test_worker_soul_has_no_orchestrator_duty():
    """The consolidation duty is orchestrator-exclusive — a worker that
    reads it would wrongly post into foreign threads."""
    soul = _soul(role="developer")
    assert "consolidation duty" not in soul
