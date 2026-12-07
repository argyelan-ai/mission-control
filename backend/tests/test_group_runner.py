"""GroupRunnerService — the round engine of the group chat (PR B, ADR-075).

Moderation LOGIC = code (this runner: build briefs, distribute in parallel,
collect, count, cap — NEVER calls an LLM), moderation VERDICT = lead agent
(normal participant turn with the mandatory format ZIEL ERREICHT | WEITER |
FRAGE AN OPERATOR).

Round flow (parallel, operator decision 2026-08-20):
brief to all speakers (round 1 blind) → collect (timeout skips
laggards honestly) → lead turn (contributions as delta, document duty,
verdict) → round-close cascade (circuit breaker → gate → goal →
progress brake → max_rounds/duration → budget → next round).
"""
import datetime as dt
import uuid
from pathlib import Path

import pytest
from sqlmodel import select
from sqlmodel.ext.asyncio.session import AsyncSession

from app.models.agent import Agent
from app.models.approval import Approval
from app.models.group import AgentGroup, GroupRound
from app.models.thread import Message
from app.services import group_service
from app.utils import ensure_aware
from app.services.group_runner import (
    GroupRunnerService,
    group_runner,
    _is_pass,
    apply_group_gate_decision,
    pause_group,
    start_group,
    stop_group,
)
from app.services.messaging import post_message


@pytest.fixture(autouse=True)
def _references_in_tmp(tmp_path: Path, monkeypatch):
    monkeypatch.setattr(
        "app.services.reference_ingest.references_root", lambda: str(tmp_path)
    )
    return tmp_path


async def _make_agent(session: AsyncSession, name: str) -> Agent:
    agent = Agent(
        name=name, slug=name.lower(), agent_runtime="cli-bridge", comm_v2=True,
    )
    session.add(agent)
    await session.commit()
    await session.refresh(agent)
    return agent


async def _make_running_group(
    session: AsyncSession, *, lifecycle: str = "one_shot", **cfg
):
    """Gruppe alpha(Lead)+beta+gamma, gestartet (status=running)."""
    alpha = await _make_agent(session, "Alpha")
    beta = await _make_agent(session, "Beta")
    gamma = await _make_agent(session, "Gamma")
    group = await group_service.create_group(
        session,
        name="Spark-Runde",
        goal="DFlash2 vs vLLM entscheiden",
        member_ids=[alpha.id, beta.id, gamma.id],
        lead_agent_id=alpha.id,
        lifecycle=lifecycle,
        **cfg,
    )
    group = await start_group(session, group)
    return group, alpha, beta, gamma


async def _tick(session: AsyncSession) -> None:
    await GroupRunnerService().tick(session)


async def _thread_messages(session: AsyncSession, thread_id) -> list[Message]:
    return list(
        (
            await session.exec(
                select(Message)
                .where(Message.thread_id == thread_id)
                .order_by(Message.seq.asc())  # type: ignore[union-attr]
            )
        ).all()
    )


async def _current_round(session: AsyncSession, group) -> GroupRound:
    return (
        await session.exec(
            select(GroupRound)
            .where(GroupRound.group_id == group.id)
            .order_by(GroupRound.created_at.desc())  # type: ignore[union-attr]
        )
    ).first()


async def _agent_says(session: AsyncSession, group, agent: Agent, body: str):
    return await post_message(
        session,
        thread_id=group.thread_id,
        sender_type="agent",
        sender_id=agent.id,
        message_type="message",
        body=body,
        mirror_to_telegram=False,
    )


async def _age_lead_prompt(session: AsyncSession, group, round_row) -> None:
    """Backdate the lead job so that the lead timeout has expired."""
    lead_prompt = (
        await session.exec(
            select(Message).where(
                Message.thread_id == group.thread_id,
                Message.seq == round_row.lead_prompt_seq,
            )
        )
    ).one()
    lead_prompt.created_at = dt.datetime.now(tz=dt.timezone.utc) - dt.timedelta(
        seconds=group.speaker_timeout_seconds + 60
    )
    session.add(lead_prompt)
    await session.commit()


async def _run_full_round(
    session, group, alpha, beta, gamma, *, lead_verdict: str,
    beta_text: str = "DFlash2 liegt vorn. Quelle: https://example.org/a",
    gamma_text: str = "Einwand: nur 262K Kontext. Quelle: https://example.org/b",
):
    """Eine komplette Runde durchspielen: Brief → Antworten → Lead-Turn."""
    await _tick(session)  # Brief
    await _agent_says(session, group, beta, beta_text)
    await _agent_says(session, group, gamma, gamma_text)
    await _tick(session)  # sammelt + Lead-Prompt
    await _agent_says(session, group, alpha, lead_verdict)
    await _tick(session)  # wertet + Kaskade


# ── Brief / Runde 1 ────────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_first_round_brief_is_blind_and_mentions_all_speakers(
    async_session: AsyncSession,
):
    group, alpha, beta, gamma = await _make_running_group(async_session)
    await _tick(async_session)

    round_row = await _current_round(async_session, group)
    assert round_row is not None
    assert round_row.round_no == 1
    assert round_row.brief_seq is not None
    assert round_row.pending_speakers == ["beta", "gamma"]

    msgs = await _thread_messages(async_session, group.thread_id)
    brief = next(m for m in msgs if m.seq == round_row.brief_seq)
    assert brief.sender_type == "system"
    assert sorted(brief.mentions) == ["beta", "gamma"]
    assert "DFlash2 vs vLLM entscheiden" in brief.body       # Ziel
    assert "mc msg --thread" in brief.body                    # reply instructions
    assert "Quellen-URL" in brief.body                        # source requirement  # lang-de-ok
    # Round 1 is blind: no previous-round delta, no anti-praise clause
    assert "Stand der Vorrunde" not in brief.body
    assert "Zustimmung" not in brief.body


@pytest.mark.asyncio
async def test_brief_carries_length_budget(async_session: AsyncSession):
    """Change of course (ADR-075, 22.08.): the chat carries the opinion forming,
    the document the substance. The brief MUST cap the length — without
    a guideline the agents write essays (live finding: 1600–4900 characters)."""
    group, *_ = await _make_running_group(async_session)
    await _tick(async_session)
    round_row = await _current_round(async_session, group)
    msgs = await _thread_messages(async_session, group.thread_id)
    brief = next(m for m in msgs if m.seq == round_row.brief_seq)

    assert "Kein Absatz länger als 2 Sätze" in brief.body   # length budget  # lang-de-ok
    assert "Details als Dokument" in brief.body        # where the substance belongs  # lang-de-ok
    assert "Quellen-URL" in brief.body                 # source requirement stays  # lang-de-ok
    # The brief itself stays short — it is the biggest cost lever per round.
    # (08.09.: +upload line and doc reference; the long form lives in the doc.)
    assert len(brief.body) < 2100


@pytest.mark.asyncio
async def test_brief_invites_tables_and_shows_multiline_send(async_session: AsyncSession):
    """The operator's wish 02.09.2026: the agents should be able to make tables.
    The room renders GFM (tables, lists) and collapses contributions — a
    compact table no longer disturbs anybody. The brief must SAY so, and
    show how to send multi-line (heredoc via stdin), otherwise shell
    quoting tears the pipes apart."""
    group, *_ = await _make_running_group(async_session)
    await _tick(async_session)
    round_row = await _current_round(async_session, group)
    msgs = await _thread_messages(async_session, group.thread_id)
    brief = next(m for m in msgs if m.seq == round_row.brief_seq)

    assert "Tabelle" in brief.body
    assert f"mc msg --thread {group.thread_id} - <<'EOF'" in brief.body


@pytest.mark.asyncio
async def test_brief_demands_structured_format(async_session: AsyncSession):
    """The operator's wish 02.09.2026 (second part): not in running text, but
    with tables, bullet points and cleanly formatted messages. The room
    collapses contributions and shows only the first line — that MUST be the
    core statement. After that bullet points with a fixed frame, no paragraphs."""
    group, *_ = await _make_running_group(async_session)
    await _tick(async_session)
    round_row = await _current_round(async_session, group)
    msgs = await _thread_messages(async_session, group.thread_id)
    brief = next(m for m in msgs if m.seq == round_row.brief_seq)

    assert "Kernaussage" in brief.body        # line 1 = preview line  # lang-de-ok
    assert "Fliesstext" in brief.body         # explicitly forbidden  # lang-de-ok
    assert "- **Grund:**" in brief.body       # bullet frame with bold label  # lang-de-ok
    assert "- **Quelle:**" in brief.body
    # The example in the brief models the frame: bold key sentence, bullets, table.
    body = brief.body
    pos = body.index("**Position in einem Satz.**")
    assert pos < body.index("- **Grund:**", pos) < body.index("| Option |", pos)


@pytest.mark.asyncio
async def test_brief_points_to_groupchat_doc_and_teaches_attach(async_session: AsyncSession):
    """The operator's wish 08.09.2026: compact, friendly answers in the room — the
    details as an uploaded document. The rules for that do NOT live in the
    SOUL (it would pollute it), but in the reference doc
    `mc docs groupchat`; the brief points to it and shows the upload."""
    group, *_ = await _make_running_group(async_session)
    await _tick(async_session)
    round_row = await _current_round(async_session, group)
    msgs = await _thread_messages(async_session, group.thread_id)
    brief = next(m for m in msgs if m.seq == round_row.brief_seq)

    assert "mc docs groupchat" in brief.body
    assert f"mc msg --thread {group.thread_id} --attach" in brief.body
    # The room now shows contributions OPEN — the brief must no longer talk about
    # collapsing, otherwise the agents optimise for a view that
    # no longer exists.
    assert "zugeklappt" not in brief.body


@pytest.mark.asyncio
async def test_lead_prompt_demands_structured_verdict(async_session: AsyncSession):
    """The lead's verdict too: marker + core statement in line 1, then
    bullet points — the lead contribution stands open in the room and sets the tone."""
    group, alpha, beta, gamma = await _make_running_group(async_session)
    await _tick(async_session)
    await _agent_says(async_session, group, beta, "A. Quelle: https://x.org")
    await _agent_says(async_session, group, gamma, "B. Quelle: https://y.org")
    await _tick(async_session)

    round_row = await _current_round(async_session, group)
    msgs = await _thread_messages(async_session, group.thread_id)
    lead_prompt = next(m for m in msgs if m.seq == round_row.lead_prompt_seq)
    assert "Kernaussage" in lead_prompt.body
    assert "Fliesstext" in lead_prompt.body
    assert "- Konsens:" in lead_prompt.body
    assert "- Dissens:" in lead_prompt.body
    # The lead also reads the room rules from the reference doc.
    assert "mc docs groupchat" in lead_prompt.body


@pytest.mark.asyncio
async def test_tick_without_answers_changes_nothing(async_session: AsyncSession):
    """Collecting is patient: as long as answers are missing and no timeout
    applies, the tick posts nothing new (idempotent)."""
    group, *_ = await _make_running_group(async_session)
    await _tick(async_session)
    before = len(await _thread_messages(async_session, group.thread_id))
    await _tick(async_session)
    await _tick(async_session)
    assert len(await _thread_messages(async_session, group.thread_id)) == before


# ── Sammeln → Lead-Turn ────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_all_answers_trigger_lead_prompt_with_contributions(
    async_session: AsyncSession,
):
    group, alpha, beta, gamma = await _make_running_group(async_session)
    await _tick(async_session)
    await _agent_says(async_session, group, beta, "DFlash2 liegt vorn. Quelle: https://x.org")
    await _agent_says(async_session, group, gamma, "Einwand: Kontext. Quelle: https://y.org")
    await _tick(async_session)

    round_row = await _current_round(async_session, group)
    assert round_row.pending_speakers == []
    assert round_row.lead_prompt_seq is not None

    msgs = await _thread_messages(async_session, group.thread_id)
    lead_prompt = next(m for m in msgs if m.seq == round_row.lead_prompt_seq)
    assert lead_prompt.mentions == ["alpha"]
    assert "DFlash2 liegt vorn" in lead_prompt.body     # contributions as delta  # lang-de-ok
    assert "Einwand: Kontext" in lead_prompt.body
    assert "ZIEL ERREICHT" in lead_prompt.body           # mandatory format
    assert "WEITER" in lead_prompt.body
    assert "FRAGE AN OPERATOR" in lead_prompt.body
    assert "result.md" in lead_prompt.body               # Dokument-Pflicht


@pytest.mark.asyncio
async def test_speaker_timeout_skips_with_honest_note(async_session: AsyncSession):
    group, alpha, beta, gamma = await _make_running_group(async_session)
    await _tick(async_session)
    await _agent_says(async_session, group, beta, "Beitrag. Quelle: https://x.org")

    round_row = await _current_round(async_session, group)
    round_row.started_at = dt.datetime.now(tz=dt.timezone.utc) - dt.timedelta(
        seconds=group.speaker_timeout_seconds + 60
    )
    async_session.add(round_row)
    await async_session.commit()

    await _tick(async_session)
    round_row = await _current_round(async_session, group)
    assert round_row.pending_speakers == []
    assert round_row.lead_prompt_seq is not None
    msgs = await _thread_messages(async_session, group.thread_id)
    note = next(m for m in msgs if "skipped" in m.body)
    assert "gamma" in note.body.lower()


@pytest.mark.asyncio
async def test_speaker_timeout_default_is_generous(async_session: AsyncSession):
    """Operator correction 22.08.: the first-token latency of local engines is
    high with long context — the turn timeout belongs HIGHER, not lower.
    A cap that is too short skips agents that are still thinking."""
    group, *_ = await _make_running_group(async_session)
    assert group.speaker_timeout_seconds == 900


@pytest.mark.asyncio
async def test_lead_prompt_shortens_contributions(async_session: AsyncSession):
    """Context as delta instead of full text: 2000 characters per contribution were the
    main reason for 30,000+ tokens per round. Cap 400 → 1200 (02.09.2026),
    so that a compact comparison table reaches the lead completely — an
    essay still does not."""
    group, alpha, beta, gamma = await _make_running_group(async_session)
    await _tick(async_session)
    await _agent_says(
        async_session, group, beta, "A" * 2000 + " Quelle: https://x.org"
    )
    await _agent_says(async_session, group, gamma, "B. Quelle: https://y.org")
    await _tick(async_session)

    round_row = await _current_round(async_session, group)
    msgs = await _thread_messages(async_session, group.thread_id)
    lead_prompt = next(m for m in msgs if m.seq == round_row.lead_prompt_seq)
    assert "A" * 1100 in lead_prompt.body      # the beginning is in there
    assert "A" * 1300 not in lead_prompt.body  # but truncated


@pytest.mark.asyncio
async def test_lead_prompt_demands_short_verdict_and_long_document(
    async_session: AsyncSession,
):
    """The lead posts short and writes long into the document — its
    synthesis contribution was the biggest single wall of text in the room."""
    group, alpha, beta, gamma = await _make_running_group(async_session)
    await _tick(async_session)
    await _agent_says(async_session, group, beta, "A. Quelle: https://x.org")
    await _agent_says(async_session, group, gamma, "B. Quelle: https://y.org")
    await _tick(async_session)

    round_row = await _current_round(async_session, group)
    msgs = await _thread_messages(async_session, group.thread_id)
    lead_prompt = next(m for m in msgs if m.seq == round_row.lead_prompt_seq)
    assert "zwei bis drei Sätze" in lead_prompt.body  # lang-de-ok
    assert "Tabelle" in lead_prompt.body        # a comparison may be tabular
    assert "mc group-doc" in lead_prompt.body   # the substance goes into the document
    # Order stays: verdict first, then document.
    assert "Zuerst das Urteil, dann das Dokument" in lead_prompt.body  # lang-de-ok


# ── PASS: passing is a full answer ────────────────────────────────────────


def test_pass_is_recognised_tolerantly():
    """Hermes pattern `/^\\(?\\s*pass\\s*\\)?\\.?$/i` plus the German legacy form
    NICHTS NEUES (running groups must not break)."""
    assert _is_pass("PASS")
    assert _is_pass("pass")
    assert _is_pass("(pass)")
    assert _is_pass(" pass. ")
    assert _is_pass("")            # silence counts as passing
    assert _is_pass("NICHTS NEUES")
    assert _is_pass("nichts neues — sehe ich genauso")  # legacy form, prefix-tolerant  # lang-de-ok
    # No free pass: whoever merely mentions PASS has still said something.
    assert not _is_pass("PASS wäre hier falsch, denn Quelle: https://x.org")  # lang-de-ok
    assert not _is_pass("Ich bin dagegen.")


@pytest.mark.asyncio
async def test_pass_counts_as_delivered_not_as_failed_round(
    async_session: AsyncSession,
):
    """A PASS is delivered: no timeout, no failed round — and the text
    of the passer does not weigh on the lead job."""
    group, alpha, beta, gamma = await _make_running_group(async_session)
    await _tick(async_session)
    await _agent_says(async_session, group, beta, "PASS")
    await _agent_says(async_session, group, gamma, "Einwand X. Quelle: https://y.org")
    await _tick(async_session)

    round_row = await _current_round(async_session, group)
    assert round_row.pending_speakers == []
    assert round_row.lead_prompt_seq is not None   # Lead-Turn kommt trotzdem
    msgs = await _thread_messages(async_session, group.thread_id)
    assert not any("skipped" in m.body for m in msgs)  # kein Timeout
    lead_prompt = next(m for m in msgs if m.seq == round_row.lead_prompt_seq)
    assert "@beta" in lead_prompt.body            # listed as passed
    assert "### @beta" not in lead_prompt.body    # but not as a contribution

    await _agent_says(async_session, group, alpha, "WEITER: noch offen")
    await _tick(async_session)
    await async_session.refresh(group)
    assert group.consecutive_failed_rounds == 0


@pytest.mark.asyncio
async def test_all_speakers_pass_ends_group_regularly(async_session: AsyncSession):
    """Hermes: "the room settles when a full round stays silent."
    If ALL pass, there is nothing left to synthesise — the group ends
    regularly, without the expensive lead turn."""
    group, alpha, beta, gamma = await _make_running_group(
        async_session, max_rounds=10
    )
    await _tick(async_session)
    await _agent_says(async_session, group, beta, "PASS")
    await _agent_says(async_session, group, gamma, "(pass)")
    await _tick(async_session)

    round_row = await _current_round(async_session, group)
    assert round_row.outcome == "all_passed"
    assert round_row.finished_at is not None
    assert round_row.lead_prompt_seq is None      # the lead was not woken
    await async_session.refresh(group)
    assert group.status == "done"                # one_shot: Lauf beendet
    assert group.consecutive_failed_rounds == 0  # passing is not a failed round
    msgs = await _thread_messages(async_session, group.thread_id)
    settle = next(m for m in msgs if "silent" in m.body.lower())
    assert settle.mentions == []                 # Sturm-Schutz: weckt niemanden


@pytest.mark.asyncio
async def test_legacy_nichts_neues_still_settles_the_room(
    async_session: AsyncSession,
):
    """Running groups carry the old instruction in the brief — the German
    legacy form must keep counting as PASS."""
    group, alpha, beta, gamma = await _make_running_group(
        async_session, max_rounds=10
    )
    await _tick(async_session)
    await _agent_says(async_session, group, beta, "NICHTS NEUES")
    await _agent_says(async_session, group, gamma, "NICHTS NEUES")
    await _tick(async_session)

    round_row = await _current_round(async_session, group)
    assert round_row.outcome == "all_passed"
    await async_session.refresh(group)
    assert group.status == "done"


@pytest.mark.asyncio
async def test_timeout_speaker_does_not_settle_the_room(
    async_session: AsyncSession,
):
    """One skipped by timeout is NOT in agreement but
    unknown — the round then goes to the lead normally."""
    group, alpha, beta, gamma = await _make_running_group(async_session)
    await _tick(async_session)
    await _agent_says(async_session, group, beta, "PASS")

    round_row = await _current_round(async_session, group)
    round_row.started_at = dt.datetime.now(tz=dt.timezone.utc) - dt.timedelta(
        seconds=group.speaker_timeout_seconds + 60
    )
    async_session.add(round_row)
    await async_session.commit()

    await _tick(async_session)
    round_row = await _current_round(async_session, group)
    assert round_row.outcome is None              # round continues
    assert round_row.lead_prompt_seq is not None  # lead judges


@pytest.mark.asyncio
async def test_lead_learns_who_was_skipped(async_session: AsyncSession):
    """The lead must learn WHO was missing.

    The list was always empty: the timeout branch clears `pending_speakers`
    itself before `_prompt_lead` reads it — the lead never got to see a name
    and considered every round complete. A synthesis verdict on
    two opinions that believes it heard three is exactly the silent
    error that no status value shows.
    """
    group, alpha, beta, gamma = await _make_running_group(async_session)
    await _tick(async_session)
    await _agent_says(async_session, group, beta, "Position B. Quelle: https://b.org")

    round_row = await _current_round(async_session, group)
    round_row.started_at = dt.datetime.now(tz=dt.timezone.utc) - dt.timedelta(
        seconds=group.speaker_timeout_seconds + 60
    )
    async_session.add(round_row)
    await async_session.commit()

    await _tick(async_session)

    round_row = await _current_round(async_session, group)
    msgs = await _thread_messages(async_session, group.thread_id)
    lead_prompt = next(m for m in msgs if m.seq == round_row.lead_prompt_seq)
    assert "Übersprungen (Timeout): @gamma" in lead_prompt.body  # lang-de-ok
    assert "### @beta" in lead_prompt.body   # the present one counts normally


# ── Verdikte ───────────────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_weiter_verdict_starts_next_round_with_delta_and_antilob(
    async_session: AsyncSession,
):
    group, alpha, beta, gamma = await _make_running_group(async_session)
    # Operator interjection during the round — must appear in the next brief
    await _tick(async_session)
    await group_service.post_user_message(
        async_session, group, "denkt an den 1M-Kontext!"
    )
    await _agent_says(async_session, group, beta, "A. Quelle: https://x.org")
    await _agent_says(async_session, group, gamma, "B. Quelle: https://y.org")
    await _tick(async_session)
    await _agent_says(
        async_session, group, alpha, "WEITER: offen ist der Kontext-Tradeoff"  # lang-de-ok
    )
    await _tick(async_session)

    round1 = (
        await async_session.exec(
            select(GroupRound).where(
                GroupRound.group_id == group.id, GroupRound.round_no == 1
            )
        )
    ).one()
    assert round1.outcome == "continue"
    assert round1.finished_at is not None

    round2 = await _current_round(async_session, group)
    assert round2.round_no == 2
    msgs = await _thread_messages(async_session, group.thread_id)
    brief2 = next(m for m in msgs if m.seq == round2.brief_seq)
    assert "offen ist der Kontext-Tradeoff" in brief2.body  # lead delta  # lang-de-ok
    # From round 2 the PASS clause replaces the old anti-praise formula: passing is
    # a normal option, not a concession (change of course 22.08.).
    assert "PASS" in brief2.body
    assert "denkt an den 1M-Kontext!" in brief2.body         # operator interjection  # lang-de-ok


@pytest.mark.asyncio
async def test_lead_delta_and_operator_notes_are_shortened(
    async_session: AsyncSession,
):
    """The brief header stays short too: previous-round delta and operator interjections
    ~300 characters each — otherwise the brief grows with every round."""
    group, alpha, beta, gamma = await _make_running_group(
        async_session, max_rounds=5
    )
    await _tick(async_session)
    await group_service.post_user_message(async_session, group, "O" * 800)
    await _agent_says(async_session, group, beta, "A. Quelle: https://x.org")
    await _agent_says(async_session, group, gamma, "B. Quelle: https://y.org")
    await _tick(async_session)
    await _agent_says(async_session, group, alpha, "WEITER: " + "D" * 800)
    await _tick(async_session)

    round2 = await _current_round(async_session, group)
    msgs = await _thread_messages(async_session, group.thread_id)
    brief2 = next(m for m in msgs if m.seq == round2.brief_seq)
    assert "D" * 250 in brief2.body
    assert "D" * 400 not in brief2.body
    assert "O" * 250 in brief2.body
    assert "O" * 400 not in brief2.body


@pytest.mark.asyncio
async def test_ziel_erreicht_finishes_one_shot_group(async_session: AsyncSession):
    group, alpha, beta, gamma = await _make_running_group(async_session)
    await _run_full_round(
        async_session, group, alpha, beta, gamma,
        lead_verdict="ZIEL ERREICHT: DFlash2 als Standard. Quellen: https://x.org",
    )
    await async_session.refresh(group)
    assert group.status == "done"
    assert group.finished_at is not None
    round_row = await _current_round(async_session, group)
    assert round_row.outcome == "goal_reached"


@pytest.mark.asyncio
async def test_ziel_erreicht_returns_standing_group_to_idle(
    async_session: AsyncSession,
):
    group, alpha, beta, gamma = await _make_running_group(
        async_session, lifecycle="standing"
    )
    await _run_full_round(
        async_session, group, alpha, beta, gamma,
        lead_verdict="ZIEL ERREICHT: erledigt. Quelle: https://x.org",
    )
    await async_session.refresh(group)
    assert group.status == "idle"
    assert group.finished_at is None  # Dauergruppe lebt weiter


@pytest.mark.asyncio
async def test_frage_an_mark_waits_at_gate(async_session: AsyncSession):
    group, alpha, beta, gamma = await _make_running_group(async_session)
    await _run_full_round(
        async_session, group, alpha, beta, gamma,
        lead_verdict="FRAGE AN OPERATOR: 1M-Kontext wichtiger als Speed?",
    )
    await async_session.refresh(group)
    assert group.status == "waiting_gate"
    gate = (
        await async_session.exec(
            select(Approval).where(
                Approval.action_type == "group_gate", Approval.status == "pending"
            )
        )
    ).one()
    assert gate.payload["group_id"] == str(group.id)
    assert "1M-Kontext" in gate.payload["question"]


@pytest.mark.asyncio
async def test_malformed_lead_verdict_fails_round_and_circuit_breaker_pauses(
    async_session: AsyncSession,
):
    """Malformed lead verdict = failed round (closed at the lead timeout,
    so that a lead can still correct itself with a marker); 2 in a row
    (default pause_on_failed_rounds=2) → paused + group_gate (circuit breaker)."""
    group, alpha, beta, gamma = await _make_running_group(async_session)
    for round_no in (1, 2):
        await _tick(async_session)  # Brief
        await _agent_says(async_session, group, beta, "A. Quelle: https://x.org")
        await _agent_says(async_session, group, gamma, "B. Quelle: https://y.org")
        await _tick(async_session)  # Lead-Prompt raus
        await _agent_says(async_session, group, alpha, "hm, schwierig zu sagen")
        await _tick(async_session)
        round_row = await _current_round(async_session, group)
        assert round_row.round_no == round_no and round_row.outcome is None
        await _age_lead_prompt(async_session, group, round_row)
        await _tick(async_session)  # Timeout → formwidrig
        await async_session.refresh(round_row)
        assert round_row.outcome == "failed"
        assert "marker" in (round_row.report or "")
    await async_session.refresh(group)
    assert group.status == "paused"
    assert group.consecutive_failed_rounds == 2
    gate = (
        await async_session.exec(
            select(Approval).where(
                Approval.action_type == "group_gate", Approval.status == "pending"
            )
        )
    ).one()
    assert gate.payload["reason"] == "circuit_breaker"


@pytest.mark.asyncio
async def test_lead_scratch_message_without_marker_does_not_end_the_turn(
    async_session: AsyncSession,
):
    """Live 02.09.2026 (omp lead, group 001a5ed5): while exploring the CLI the lead sent a probe
    ("test message") — the engine took it as the
    verdict, "malformed", round lost. The marker counts: marker-less
    lead messages are skipped, the real verdict afterwards is evaluated."""
    group, alpha, beta, gamma = await _make_running_group(async_session)
    await _tick(async_session)
    await _agent_says(async_session, group, beta, "A. Quelle: https://x.org")
    await _agent_says(async_session, group, gamma, "B. Quelle: https://y.org")
    await _tick(async_session)  # Lead-Prompt raus

    await _agent_says(async_session, group, alpha, "Test-Nachricht")
    await _tick(async_session)
    round1 = await _current_round(async_session, group)
    assert round1.round_no == 1 and round1.outcome is None  # turn continues

    await _agent_says(
        async_session, group, alpha, "ZIEL ERREICHT: A und B decken sich."  # lang-de-ok
    )
    await _tick(async_session)
    round1 = (
        await async_session.exec(
            select(GroupRound).where(
                GroupRound.group_id == group.id, GroupRound.round_no == 1
            )
        )
    ).one()
    assert round1.outcome == "goal_reached"


@pytest.mark.asyncio
async def test_lead_timeout_fails_round(async_session: AsyncSession):
    group, alpha, beta, gamma = await _make_running_group(async_session)
    await _tick(async_session)
    await _agent_says(async_session, group, beta, "A. Quelle: https://x.org")
    await _agent_says(async_session, group, gamma, "B. Quelle: https://y.org")
    await _tick(async_session)  # Lead-Prompt raus

    round_row = await _current_round(async_session, group)
    await _age_lead_prompt(async_session, group, round_row)

    await _tick(async_session)
    round1 = (
        await async_session.exec(
            select(GroupRound).where(
                GroupRound.group_id == group.id, GroupRound.round_no == 1
            )
        )
    ).one()
    assert round1.outcome == "failed"
    assert "Lead" in (round1.report or "")
    # Failed round 1 of 2: the circuit breaker does not trip yet — the engine
    # honestly starts the next round.
    await async_session.refresh(group)
    assert group.status == "running"
    assert group.consecutive_failed_rounds == 1


# ── Deckel & Bremsen ───────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_max_rounds_is_hard_cap(async_session: AsyncSession):
    group, alpha, beta, gamma = await _make_running_group(
        async_session, max_rounds=1
    )
    await _run_full_round(
        async_session, group, alpha, beta, gamma,
        lead_verdict="WEITER: es gäbe noch viel zu tun",  # lang-de-ok
    )
    await async_session.refresh(group)
    assert group.status == "done"  # one_shot: Deckel beendet den Auftrag
    rounds = (
        await async_session.exec(
            select(GroupRound).where(GroupRound.group_id == group.id)
        )
    ).all()
    assert len(rounds) == 1  # EXACTLY one round — sabotage probe from the plan


@pytest.mark.asyncio
async def test_progress_brake_stops_after_two_stale_rounds(
    async_session: AsyncSession,
):
    """≥ half of the speakers pass, 2 rounds in a row → auto-stop before the
    cap («decision or abort»).

    The PARTIAL case: if ALL pass, the group ends in the same round
    (test_all_speakers_pass_ends_group_regularly) — the brake covers exactly
    the gap in between, where the round still goes to the lead."""
    group, alpha, beta, gamma = await _make_running_group(
        async_session, max_rounds=10
    )
    for _ in range(2):
        await _run_full_round(
            async_session, group, alpha, beta, gamma,
            lead_verdict="WEITER: weiter suchen",
            beta_text="PASS",
            gamma_text="Immer noch offen. Quelle: https://y.org",  # lang-de-ok
        )
    await async_session.refresh(group)
    assert group.status == "done"
    rounds = (
        await async_session.exec(
            select(GroupRound).where(GroupRound.group_id == group.id)
        )
    ).all()
    assert len(rounds) == 2


@pytest.mark.asyncio
async def test_budget_pauses_with_gate(async_session: AsyncSession):
    """Budget = soft brake at the round boundary (time window × members).
    Exhausted → paused + gate (the operator can raise it), NOT silently continue."""
    from app.models.model_usage import ModelUsageEvent

    group, alpha, beta, gamma = await _make_running_group(
        async_session, budget_usd=0.01
    )
    await _tick(async_session)  # Brief → Runde offen, started_at gesetzt
    async_session.add(ModelUsageEvent(
        agent_id=beta.id,
        harness="cli-bridge",
        model="test-model",
        session_id="s1",
        message_uuid=str(uuid.uuid4()),
        input_tokens=1000,
        output_tokens=1000,
        cost_usd=5.0,
        ts=dt.datetime.now(tz=dt.timezone.utc),
        source_file="test.jsonl",
    ))
    await async_session.commit()
    await _agent_says(async_session, group, beta, "A. Quelle: https://x.org")
    await _agent_says(async_session, group, gamma, "B. Quelle: https://y.org")
    await _tick(async_session)
    await _agent_says(async_session, group, alpha, "WEITER: mehr Recherche nötig")  # lang-de-ok
    await _tick(async_session)

    await async_session.refresh(group)
    assert group.status == "paused"
    round_row = await _current_round(async_session, group)
    assert (round_row.cost_usd or 0) >= 5.0
    gate = (
        await async_session.exec(
            select(Approval).where(Approval.action_type == "group_gate")
        )
    ).one()
    assert gate.payload["reason"] == "budget_exceeded"


@pytest.mark.asyncio
async def test_late_harvested_usage_lands_in_its_round(async_session: AsyncSession):
    """The token harvester reads afterwards: a usage event from round 1 may only
    be in the DB AFTER the round close (live 02.09.: event of the local-model agent
    ts 18:59:53, harvested 19:02:18, round closed at 19:02:02 → tokens_used=0).
    At the next round close the old round is recalculated via the time window
    [started_at, finished_at]."""
    from app.models.model_usage import ModelUsageEvent

    group, alpha, beta, gamma = await _make_running_group(async_session)
    await _tick(async_session)  # Runde 1 offen
    await _agent_says(async_session, group, beta, "A. Quelle: https://x.org")
    await _agent_says(async_session, group, gamma, "B. Quelle: https://y.org")
    await _tick(async_session)
    await _agent_says(async_session, group, alpha, "WEITER: mehr Recherche nötig")  # lang-de-ok
    await _tick(async_session)  # round 1 closed — still without event
    round1 = (
        await async_session.exec(
            select(GroupRound).where(
                GroupRound.group_id == group.id, GroupRound.round_no == 1
            )
        )
    ).one()
    assert round1.finished_at is not None
    assert (round1.tokens_used or 0) == 0

    # Latecomer: ts lies INSIDE round 1, but only arrives now.
    inside = ensure_aware(round1.started_at) + (
        ensure_aware(round1.finished_at) - ensure_aware(round1.started_at)
    ) / 2
    async_session.add(ModelUsageEvent(
        agent_id=beta.id,
        harness="cli-bridge",
        model="test-model",
        session_id="s1",
        message_uuid=str(uuid.uuid4()),
        input_tokens=700,
        output_tokens=300,
        cost_usd=0.0,
        ts=inside,
        source_file="test.jsonl",
    ))
    await async_session.commit()

    # Runde 2 komplett
    await _tick(async_session)
    await _agent_says(async_session, group, beta, "C. Quelle: https://x.org")
    await _agent_says(async_session, group, gamma, "D. Quelle: https://y.org")
    await _tick(async_session)
    await _agent_says(async_session, group, alpha, "WEITER: noch eine Runde")  # lang-de-ok
    await _tick(async_session)

    await async_session.refresh(round1)
    round2 = (
        await async_session.exec(
            select(GroupRound).where(
                GroupRound.group_id == group.id, GroupRound.round_no == 2
            )
        )
    ).one()
    assert round1.tokens_used == 1000
    assert (round2.tokens_used or 0) == 0  # nicht doppelt gezaehlt


# ── Dokument ───────────────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_doc_snapshot_stored_and_unchanged_doc_noted(
    async_session: AsyncSession, _references_in_tmp: Path
):
    group, alpha, beta, gamma = await _make_running_group(async_session)

    # Round 1: the lead updates the document (simulated via file write)
    doc_path = _references_in_tmp / group.result_doc_rel_path
    await _tick(async_session)
    await _agent_says(async_session, group, beta, "A. Quelle: https://x.org")
    await _agent_says(async_session, group, gamma, "B. Quelle: https://y.org")
    await _tick(async_session)
    doc_path.write_text(doc_path.read_text() + "\n## Runde 1\nDFlash2 vorn.\n")
    await _agent_says(async_session, group, alpha, "WEITER: Kontext-Frage offen")
    await _tick(async_session)

    round1 = (
        await async_session.exec(
            select(GroupRound).where(
                GroupRound.group_id == group.id, GroupRound.round_no == 1
            )
        )
    ).one()
    assert "Runde 1" in (round1.doc_snapshot or "")
    assert "unchanged" not in (round1.report or "")

    # Round 2: the lead does NOT touch the document → honest note
    await _agent_says(async_session, group, beta, "C. Quelle: https://x.org")
    await _agent_says(async_session, group, gamma, "D. Quelle: https://y.org")
    await _tick(async_session)
    await _agent_says(async_session, group, alpha, "WEITER: immer noch offen")  # lang-de-ok
    await _tick(async_session)

    round2 = (
        await async_session.exec(
            select(GroupRound).where(
                GroupRound.group_id == group.id, GroupRound.round_no == 2
            )
        )
    ).one()
    assert "unchanged" in (round2.report or "")


# ── Steuerung: Start/Stop/Pause/Gate ───────────────────────────────────────


@pytest.mark.asyncio
async def test_stop_closes_open_round_and_sends_no_more_briefs(
    async_session: AsyncSession,
):
    group, alpha, beta, gamma = await _make_running_group(async_session)
    await _tick(async_session)
    before = len(await _thread_messages(async_session, group.thread_id))

    await stop_group(async_session, group)
    await async_session.refresh(group)
    assert group.status == "done"  # one_shot
    round_row = await _current_round(async_session, group)
    assert round_row.outcome == "stopped"

    await _tick(async_session)  # Sabotage-Probe: danach kommt NICHTS mehr
    assert len(await _thread_messages(async_session, group.thread_id)) == before


@pytest.mark.asyncio
async def test_standing_group_restart_resets_run_counters(
    async_session: AsyncSession,
):
    """Permanent group: restart after goal reached — rounds count per RUN
    (current_round_no reset), not per lifetime."""
    group, alpha, beta, gamma = await _make_running_group(
        async_session, lifecycle="standing", max_rounds=3
    )
    await _run_full_round(
        async_session, group, alpha, beta, gamma,
        lead_verdict="ZIEL ERREICHT: fertig. Quelle: https://x.org",
    )
    await async_session.refresh(group)
    assert group.status == "idle"
    assert group.rounds_completed == 1  # Lebenszeit-Statistik bleibt

    group = await start_group(async_session, group)
    assert group.current_round_no == 0  # new run counts from the start
    await _tick(async_session)
    round_row = await _current_round(async_session, group)
    assert round_row.round_no == 1


@pytest.mark.asyncio
async def test_pause_freezes_engine_resume_continues(async_session: AsyncSession):
    group, alpha, beta, gamma = await _make_running_group(async_session)
    await _tick(async_session)
    await pause_group(async_session, group)
    before = len(await _thread_messages(async_session, group.thread_id))
    await _agent_says(async_session, group, beta, "A. Quelle: https://x.org")
    await _agent_says(async_session, group, gamma, "B. Quelle: https://y.org")
    await _tick(async_session)  # paused → engine does not move
    msgs = await _thread_messages(async_session, group.thread_id)
    assert len(msgs) == before + 2  # only the 2 agent posts, no lead prompt

    group = await start_group(async_session, group)
    await _tick(async_session)  # Resume: Sammeln geht weiter → Lead-Prompt
    round_row = await _current_round(async_session, group)
    assert round_row.lead_prompt_seq is not None


@pytest.mark.asyncio
async def test_gate_decision_approved_resumes_running(async_session: AsyncSession):
    group, alpha, beta, gamma = await _make_running_group(async_session)
    await _run_full_round(
        async_session, group, alpha, beta, gamma,
        lead_verdict="FRAGE AN OPERATOR: weitermachen?",
    )
    gate = (
        await async_session.exec(
            select(Approval).where(Approval.action_type == "group_gate")
        )
    ).one()
    await apply_group_gate_decision(async_session, gate, "approved")
    await async_session.refresh(group)
    assert group.status == "running"
    assert group.consecutive_failed_rounds == 0


@pytest.mark.asyncio
async def test_late_usage_after_last_round_lands_on_read(async_session: AsyncSession):
    """1-round group (live 03.09.: harvester came 88 s after round close):
    NO further round close follows that would recalculate. Therefore
    ``refresh_run_usage`` (called by the round endpoint) recalculates all finished
    rounds of the run — the last one too."""
    from app.models.model_usage import ModelUsageEvent

    group, alpha, beta, gamma = await _make_running_group(async_session)
    await _tick(async_session)
    await _agent_says(async_session, group, beta, "A. Quelle: https://x.org")
    await _agent_says(async_session, group, gamma, "B. Quelle: https://y.org")
    await _tick(async_session)
    await _agent_says(async_session, group, alpha, "WEITER: mehr Recherche nötig")  # lang-de-ok
    await _tick(async_session)  # round 1 closed — still without event
    round1 = (
        await async_session.exec(
            select(GroupRound).where(
                GroupRound.group_id == group.id, GroupRound.round_no == 1
            )
        )
    ).one()
    assert (round1.tokens_used or 0) == 0

    inside = ensure_aware(round1.started_at) + (
        ensure_aware(round1.finished_at) - ensure_aware(round1.started_at)
    ) / 2
    async_session.add(ModelUsageEvent(
        agent_id=beta.id,
        harness="cli-bridge",
        model="test-model",
        session_id="s1",
        message_uuid=str(uuid.uuid4()),
        input_tokens=700,
        output_tokens=300,
        cost_usd=0.0,
        ts=inside,
        source_file="test.jsonl",
    ))
    await async_session.commit()

    await async_session.refresh(group)
    changed = await group_runner.refresh_run_usage(async_session, group)
    await async_session.commit()
    await async_session.refresh(round1)
    assert changed is True
    assert round1.tokens_used == 1000
    # second call: nothing left to do
    assert await group_runner.refresh_run_usage(async_session, group) is False
