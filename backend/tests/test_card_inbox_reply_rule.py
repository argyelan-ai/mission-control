"""The operating card must carry the reply rule too — not only the SOUL.

Background: PR #181 anchored the rule "after every `mc inbox` always reply
into the thread via `mc msg`" in `SOUL.md.j2` (incident 28.07.2026:
an agent answered the operator only on its own screen, the operator's chat stayed
one-sided).

The gap: there is a SECOND system-prompt path. `CARD.md.j2` (operating
card, <=5.5KB instead of ~29KB SOUL) is rendered for `use_operating_card` agents.
The omp harness is even CARD-ONLY — `/opt/omp-bridge/bridge.py`
deliberately NEVER falls back to SOUL.md. Without the rule in the card exactly
these agents stay one-sided.

The card has a hard byte budget, so the wording is short. These
tests pin the core — duty to reply, the WHY, the follow-up assessment —
not the wording.
"""
import uuid

from app.models.agent import Agent
from app.services.template_renderer import build_agent_context, render_agent_file


def _card(comm_v2: bool = True, operator_name: str = "Mark", harness: str = "omp") -> str:
    """Rendert die Operating Card — Muster aus test_operating_card.py."""
    agent = Agent(
        id=uuid.uuid4(),
        name="Sparky",
        role="developer",
        board_id=uuid.uuid4(),
        harness=harness,
        comm_v2=comm_v2,
    )
    ctx = build_agent_context(agent, agents_on_board=[])
    ctx["comm_v2"] = comm_v2
    ctx["operator_name"] = operator_name
    return render_agent_file("CARD.md.j2", ctx)


def test_card_demands_a_reply_into_the_thread():
    """The core: after every `mc inbox` a reply goes back via `mc msg`."""
    card = _card()
    assert "mc inbox" in card
    assert "mc msg" in card
    assert "thread" in card.lower()


def test_card_rule_covers_every_message_not_only_questions():
    """The actual error of PR #181: the old rule applied only to questions.
    A greeting/a note must be answered just the same."""
    card = _card().lower()
    assert "every message" in card or "not only questions" in card


def test_card_rule_explains_why_screen_output_is_invisible():
    """Without the WHY a model does not stick to it.

    Deliberately checked sentence-exact: "screen" alone is already in the
    verb list (`mc verify` -> screenshots) and "invisible" in the
    deliverables rule — a bare `in card` would be green without the rule.
    """
    sentences = [s.lower() for s in _card().replace("\n", " ").split(".")]
    assert any(
        "screen" in s and ("invisible" in s or "not your screen" in s)
        for s in sentences
    ), "The rationale (screen output does not reach the operator) is missing"


def test_card_rule_asks_what_the_message_changes():
    """Second step: judge whether the running work changes
    (course correction / message about an already finished task)."""
    lowered = _card().lower()
    assert "course correction" in lowered or "changes what" in lowered
    assert "finished" in lowered or "closed" in lowered or "reopen" in lowered


def test_card_rule_carries_the_scannable_style():
    """Operator wish 30.07.2026: longer chat replies scannable — bullets +
    bold lead-ins instead of a wall of text. Short form in the card (byte budget), the
    full form is in the SOUL. Threshold sharpened 31.07.: ONE short sentence
    plain, from two sentences or enumerable content -> bullets."""
    lowered = _card().lower()
    assert "scannable" in lowered
    assert "bullets" in lowered
    assert "wall of text" in lowered
    assert "one short sentence" in lowered
    assert "enumerable" in lowered


def test_card_style_rule_survives_without_comm_v2():
    """Measurement 31.07.2026: the style rule hung on the comm_v2 gate — agents without
    comm_v2 (downloader, writer) really chat via Slack with the operator
    and never got it. It must stand ungated in the card, WITHOUT dead
    references to tools that do not exist without comm_v2 (mc inbox,
    mc msg) — test_card_rule_is_absent_without_comm_v2 checks that."""
    lowered = _card(comm_v2=False).lower()
    assert "scannable" in lowered
    assert "bullets" in lowered
    assert "wall of text" in lowered


def test_card_rule_names_the_operator():
    """The rule itself names the operator — no raw Jinja in the text.

    The name is checked in the rule paragraph, not anywhere in the card: the
    header contains it anyway.
    """
    card = _card(operator_name="Zaphod")
    assert "{{" not in card
    rule_block = card.split("`mc inbox` ends with")[1].split("\n\n")[0]
    assert "Zaphod" in rule_block


def test_card_rule_is_absent_without_comm_v2():
    """An agent without comm_v2 has no inbox — the rule would be a dead
    reference to a tool it does not have (pattern from the SOUL)."""
    card = _card(comm_v2=False)
    assert "mc inbox" not in card
    assert "mc msg" not in card


def test_card_rule_also_reaches_the_claude_harness():
    """Not only omp: start-claude.sh/start-kimi.sh use CARD.md as soon as it
    exists, with SOUL.md only as a fallback."""
    card = _card(harness="claude")
    assert "mc inbox" in card
    assert "mc msg" in card
