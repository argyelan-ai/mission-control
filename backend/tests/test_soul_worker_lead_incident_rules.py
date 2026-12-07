"""Rules from the incidents of 2026-09-07/08 — SOUL/delegation docs.

Five documented incidents, five rules. The tests pin them down so that a
future rework of the templates does not silently lose them again:

1. A worker kept running 40-minute test suites in the background after `mc finish` and
   held its session for over an hour — the deploy window was blocked.
2. A worker asked its question as a terminal dialog of its own CLI and
   stood still for an hour; the watchdog considered it alive because the
   tool heartbeat kept running.
3. `tmux kill-server` in a probe killed the worker's own session.
4. The lead set the worker subtask to `done` itself and immediately dispatched
   the next card — it landed in the running turn (70-minute stall).
5. Delegation cards with 4,885-7,136 characters were truncated; the
   prompt builder cuts at DISPATCH_HARD_CHARS = 4,000.
"""
import re
import uuid

from app.models.agent import Agent
from app.services.reference_docs_builder import generate_reference_docs
from app.services.template_renderer import build_agent_context, render_agent_file


def _soul(role: str = "developer", comm_v2: bool = True, name: str = "TestAgent") -> str:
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


# --- 1. After `mc finish` it is over --------------------------------------

def test_worker_soul_ends_the_session_after_finish():
    soul = _soul()
    assert "### After `mc finish` you are done" in soul
    idx = soul.index("### After `mc finish` you are done")
    window = soul[idx : idx + 900].lower()
    assert "background" in window
    assert "start nothing new" in window
    # The WHY: the session holds the slot and blocks the deploy window.
    assert "blocks the deploy" in window


def test_finish_rule_demands_killing_background_jobs_first():
    soul = _soul().lower()
    idx = soul.index("### after `mc finish` you are done")
    window = soul[idx : idx + 900]
    assert "before you call `mc finish`" in window


def test_finish_rule_is_worker_only():
    """The lead does not close worker cards — the worker-truth section is
    hidden for it, so the rule must not reach it."""
    lead = _soul(role="Orchestrator", name="Lead")
    assert "### After `mc finish` you are done" not in lead


# --- 2. Questions only via `mc ask` -----------------------------------------

HEADING = "### Questions go through MC, never through your CLI's own dialog"


def test_worker_asks_via_mc_ask_not_a_terminal_dialog():
    soul = _soul()
    assert HEADING in soul
    idx = soul.index(HEADING)
    window = soul[idx : idx + 900]
    assert "mc ask" in window
    assert "--blocking" in window
    assert "mc blocked" in window
    lowered = window.lower()
    assert "interactive prompt" in lowered
    # The WHY: nobody sees the dialog, the watchdog still considers the agent
    # alive.
    assert "heartbeat" in lowered


def test_ask_rule_survives_without_comm_v2_but_without_pilot_verbs():
    """Without comm_v2 there is no `mc ask` (contract in
    test_agent_docs_contract) — the rule stays, the channel becomes `mc question`
    / `mc blocked`."""
    soul = _soul(comm_v2=False)
    assert HEADING in soul
    assert "mc ask" not in soul
    idx = soul.index(HEADING)
    window = soul[idx : idx + 900]
    assert "mc question" in window
    assert "mc blocked" in window


# --- 3. Probes never against the own session -------------------------------

def test_worker_soul_forbids_tmux_kill_server():
    soul = _soul()
    assert "### Probes never touch your own session" in soul
    idx = soul.index("### Probes never touch your own session")
    window = soul[idx : idx + 900]
    assert "kill-server" in window
    assert "tmux -L probe" in window
    assert "HOME=/tmp/probe" in window
    assert "without an explicit" in window.lower()


def test_probe_rule_demands_a_fresh_checkout_for_test_suites():
    soul = _soul()
    idx = soul.index("### Probes never touch your own session")
    window = soul[idx : idx + 900].lower()
    assert "origin/main" in window
    assert "fresh checkout" in window


# --- 4. The lead does not close worker subtasks itself ------------------------

def _lead_soul() -> str:
    return _soul(role="Orchestrator", name="Lead")


def test_lead_waits_for_the_workers_own_finish():
    soul = _lead_soul()
    assert "**The worker closes their own subtask — I never do" in soul
    idx = soul.index("The worker closes their own subtask")
    window = soul[idx : idx + 900]
    assert "subtask_completed" in window
    assert "mc finish" in window
    lowered = window.lower()
    assert "running turn" in lowered
    assert "mc park" in window


def test_lead_rule_is_not_shipped_to_workers():
    worker = _soul(role="developer")
    assert "The worker closes their own subtask" not in worker


def test_delegation_doc_teaches_the_same_close_rule():
    docs = generate_reference_docs({"operator_name": "TestOp"})
    content = docs["delegation"]
    assert "The worker closes their own subtask" in content
    assert "subtask_completed" in content
    assert "mc park" in content


# --- 5. Delegations-Karten <= 3 000 Zeichen -------------------------------

def test_lead_soul_caps_the_description_at_3000_chars():
    soul = _lead_soul()
    assert "### Size limit: 3 000 characters per description" in soul
    idx = soul.index("### Size limit: 3 000 characters per description")
    window = soul[idx : idx + 1200]
    assert "DISPATCH_HARD_CHARS" in window
    assert "dispatch_message_builder.py" in window
    assert "under 3 000\ncharacters" in window or "under 3 000 characters" in window


def test_soul_quotes_the_real_cap_value_from_the_code():
    """The cap must not be guessed — the number in the template must match the
    constant in the prompt builder."""
    from app.services.dispatch_message_builder import DISPATCH_HARD_CHARS

    soul = _lead_soul()
    idx = soul.index("### Size limit: 3 000 characters per description")
    window = soul[idx : idx + 1200]
    assert f"{DISPATCH_HARD_CHARS // 1000} 000 characters" in window


def test_size_rule_teaches_anchors_instead_of_prose():
    soul = _lead_soul()
    idx = soul.index("### Size limit: 3 000 characters per description")
    window = soul[idx : idx + 1200]
    assert ":142" in window  # file:line anchor as a pattern
    assert "mc docs" in window
    assert "Definition of Done" in window


def test_delegation_doc_teaches_the_same_size_rule():
    docs = generate_reference_docs({"operator_name": "TestOp"})
    content = docs["delegation"]
    assert "DISPATCH_HARD_CHARS" in content
    assert "under 3 000" in content


# --- 6. A card never arrives in the running turn --------------------------

IN_TURN = "### A task never arrives inside your turn"


def test_worker_soul_says_a_card_never_arrives_in_turn():
    soul = _soul()
    assert IN_TURN in soul
    idx = soul.index(IN_TURN)
    window = soul[idx : idx + 900]
    assert "new_task" in window
    assert "mc inbox" in window
    assert "mc patch --status waiting" in window
    lowered = window.lower()
    assert "turn boundary" in lowered
    assert "deadlock" in lowered
    # The WHY: the card stays undelivered until the dispatch escalates.
    assert "escalates the dispatch" in lowered


def test_in_turn_rule_forbids_the_sleep_inbox_loop():
    soul = _soul()
    idx = soul.index(IN_TURN)
    window = soul[idx : idx + 900]
    assert "`sleep` + `mc inbox`" in window


def test_in_turn_rule_survives_without_comm_v2():
    """Without comm_v2 there is no `mc inbox` (docs contract) — the rule
    stays, the channel is named neutrally."""
    soul = _soul(comm_v2=False)
    assert IN_TURN in soul
    assert "mc inbox" not in soul
    idx = soul.index(IN_TURN)
    window = soul[idx : idx + 900]
    assert "`sleep` + a message check" in window


def test_in_turn_rule_is_worker_only():
    lead = _soul(role="Orchestrator", name="Lead")
    assert IN_TURN not in lead


LEAD_SENTENCE = "needs a second task for the SAME worker"


def test_lead_never_orders_an_in_turn_wait():
    soul = _lead_soul()
    assert LEAD_SENTENCE in soul
    idx = soul.index(LEAD_SENTENCE)
    window = soul[idx : idx + 300]
    assert "mc finish" in window
    assert "wait in-turn for a card" in window


def test_in_turn_lead_sentence_is_not_shipped_to_workers():
    worker = _soul(role="developer")
    assert LEAD_SENTENCE not in worker


def test_delegation_doc_teaches_the_in_turn_rule():
    docs = generate_reference_docs({"operator_name": "TestOp"})
    content = docs["delegation"]
    assert LEAD_SENTENCE in content
    assert "wait in-turn for a card" in content


# --- 7. Empty/foreign workspace is a blocker, not a self-clone --------
#
# PR #584 review (B1): the hunk that introduces this rule replaced the
# H2 heading "## Startup Check" with the new H3 and left the
# startup-check rule text behind as an appendage without its own heading.
# `docs/context-reconstruction-design.md:270` refers to the
# H2 by name — a mere text-occurrence test would not have caught the level loss
# (the text was preserved after all). The assertion below therefore checks
# the heading LEVEL, not only the occurrence.

SELF_CLONE_HEADING = (
    "### An empty or unfamiliar workspace is a blocker, not an invitation "
    "to self-clone (HARD RULE, 2026-09-14)"
)
STARTUP_CHECK_H2_PATTERN = re.compile(
    r"(?m)^## Startup Check — `mc recover` first \(ADR-024\)$"
)


def test_soul_teaches_the_self_clone_hard_rule():
    soul = _soul()
    assert SELF_CLONE_HEADING in soul
    idx = soul.index(SELF_CLONE_HEADING)
    window = soul[idx : idx + 1200]
    assert "mc blocked" in window
    assert "gh repo clone" in window
    assert "no shared git history with `main`" in window
    assert "https://github.com/<org>/<repo>.git" in window


def test_startup_check_survives_as_its_own_top_level_heading():
    """Must stand as a standalone H2 line — not as prose under
    the self-clone rule. A demotion to `### ` (as in the original
    PR hunk) must not leave this test green, which is why the
    heading LEVEL is pinned (`^## ` with line end), not only the
    occurrence of the text."""
    soul = _soul()
    assert STARTUP_CHECK_H2_PATTERN.search(soul), (
        "`## Startup Check — `mc recover` first (ADR-024)` is missing as a "
        "standalone top-level heading (H2)"
    )


def test_startup_check_heading_pin_actually_catches_the_demotion():
    """Counter-check to the previous assertion: if the test hangs on the text instead of
    the level, it would also have to stay green on an H3. Simulates here
    exactly the PR hunk (H2 -> H3) at text level, without touching
    the renderer/cache."""
    soul = _soul()
    demoted = soul.replace(
        "## Startup Check — `mc recover` first (ADR-024)",
        "### Startup Check — `mc recover` first (ADR-024)",
    )
    assert not STARTUP_CHECK_H2_PATTERN.search(demoted), (
        "Pin does not hold the demotion to H3 — test is worthless"
    )
    # Sanity: the original version (fix) passes the same probe.
    assert STARTUP_CHECK_H2_PATTERN.search(soul)


def test_self_clone_rule_precedes_the_startup_check_heading():
    """Order as in the fix: the new rule stands before the restored
    H2, not the other way round and not mixed in between."""
    soul = _soul()
    assert soul.index(SELF_CLONE_HEADING) < soul.index(
        "## Startup Check — `mc recover` first (ADR-024)"
    )
