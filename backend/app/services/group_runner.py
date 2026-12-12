"""Group runner — the round engine of the multi-agent group chat (ADR-075, PR B).

Moderation LOGIC = code, moderation VERDICT = lead agent. This runner never
calls an LLM: it builds briefs, distributes them in parallel to all speakers
(round 1 blind), collects replies (a timeout honestly skips laggards), gives
the lead the synthesis turn (contributions as delta, document duty, forced
format) and evaluates the verdict:

    ZIEL ERREICHT: … → one_shot: done · standing: idle
    WEITER: …        → next round (delta + PASS clause in the brief)
    FRAGE AN OPERATOR: … → waiting_gate + group_gate approval
    malformed/timeout → failed round (circuit breaker after N in a row)

Brevity is part of the assignment (course change 22.08.2026): the chat carries
the opinion forming (2–4 sentences per contribution), the result document
carries the substance. Whoever has nothing new answers `PASS` — that counts as
delivered, not as a failed round. If ALL speakers of a round pass, the run
ends regularly without even waking the lead (`all_passed` → `room_settled`).

Cap cascade at every round boundary (order as in loop_runner, ADR-051):
circuit breaker → gate question → goal → silent round (all passed) →
progress brake (2× without new substance) → max_rounds (the HARD cap)
→ max_duration → budget (soft brake: time window × members,
harvester lag — can overshoot by ~1 round) → human gate → next round.

Storm protection stays structural (PR A): only this runner, the operator's
@-mentions and explicit agent @-mentions give the floor; the timeout note
deliberately carries NO mentions.
"""

import asyncio
import logging
import os
import re
from datetime import timedelta

from sqlmodel import select
from sqlmodel.ext.asyncio.session import AsyncSession

from app.database import engine
from app.models.agent import Agent
from app.models.approval import Approval
from app.models.group import (
    DOC_SNAPSHOT_MAX_BYTES,
    AgentGroup,
    GroupRound,
)
from app.models.thread import Message
from app.redis_client import RedisKeys, get_redis
from app.services import group_service, reference_ingest
from app.services.activity import emit_event, i18n_payload
from app.services.messaging import post_message
from app.utils import ensure_aware, utcnow

logger = logging.getLogger("mc.group_runner")

LOCK_KEY = "mc:group_runner:cycle_lock"

# Markers of the lead's forced format — the marker that appears FIRST in the
# verdict counts (a lead that explains "WEITER" and later mentions
# "FRAGE AN OPERATOR" means the first one).
_VERDICT_MARKERS = (
    ("ZIEL ERREICHT", "goal_reached"),
    ("FRAGE AN OPERATOR", "ask_operator"),
    ("WEITER", "continue"),
)

# Passing is a full-fledged answer (course change 22.08.2026). Strict as
# in Hermes: only whoever says NOTHING except "PASS" has passed — otherwise
# "PASS would be wrong here, because …" would count as silence.
_PASS_RE = re.compile(r"^\(?\s*pass\s*\)?[.!]?$", re.IGNORECASE)
# Old German form. Stays valid so running groups do not break: their
# old briefs in the thread still literally demand "NICHTS NEUES". Deliberately
# prefix-tolerant — that was exactly the previous behavior.
_STALE_PREFIX = "NICHTS NEUES"

# Length cap for everything the engine passes between agents.
# Previously 2000 characters per contribution — that was 30,000–41,800 tokens
# per round (live measurement 22.08.). The chat carries the opinion forming,
# the substance is in the result document; the core is enough to keep thinking.
# 400 → 1200 (02.09.2026): since contributions may carry tables, a compact
# comparison table (6 rows ≈ 300–600 characters) must reach the lead IN FULL —
# truncated it would be worthless. An essay still does not fit.
_CONTRIB_LIMIT = 1200  # a speaker's contribution in the lead assignment
_HEADER_LIMIT = 300    # previous-round delta and operator interjections in the brief


def _short(text: str | None, limit: int = 500) -> str:
    if not text:
        return ""
    text = text.strip()
    return text if len(text) <= limit else text[: limit - 1] + "…"


def _is_pass(text: str | None) -> bool:
    """Did this contribution deliberately add nothing new?

    Recognizes `PASS` / `(pass)` / `pass.` (Hermes pattern), the empty reply
    (silence counts as passing) and the old German form `NICHTS NEUES`.
    """
    body = (text or "").strip()
    if not body:
        return True
    if _PASS_RE.match(body):
        return True
    return body.upper().startswith(_STALE_PREFIX)


def _parse_verdict(text: str | None) -> tuple[str | None, str]:
    """(outcome, text after the marker) — None = malformed."""
    up = (text or "").upper()
    best: tuple[int, str, str] | None = None
    for marker, outcome in _VERDICT_MARKERS:
        pos = up.find(marker)
        if pos >= 0 and (best is None or pos < best[0]):
            best = (pos, marker, outcome)
    if best is None:
        return None, ""
    pos, marker, outcome = best
    remainder = (text or "")[pos + len(marker):].lstrip(" :—-\n")
    return outcome, remainder.strip()


class GroupRunnerService:
    """Singleton following the loop_runner pattern: interval tick + per-cycle Redis lock."""

    def __init__(self, interval: int = 15) -> None:
        self.interval = interval
        self._running = False
        self._task: asyncio.Task | None = None

    async def start(self) -> None:
        if self._running:
            return
        self._running = True
        self._task = asyncio.create_task(self._run_loop())
        logger.info("Group runner started (interval %ss)", self.interval)

    async def stop(self) -> None:
        self._running = False
        if self._task:
            self._task.cancel()
            try:
                await self._task
            except asyncio.CancelledError:
                pass
            self._task = None
        logger.info("Group runner stopped")

    async def _run_loop(self) -> None:
        await asyncio.sleep(15)  # Boot-Grace
        while self._running:
            try:
                redis = await get_redis()
                got_lock = await redis.set(LOCK_KEY, "1", nx=True, ex=self.interval * 3)
                if got_lock:
                    async with AsyncSession(engine, expire_on_commit=False) as session:
                        await self.tick(session)
                    await redis.delete(LOCK_KEY)
            except Exception:  # noqa: BLE001 — an error must never kill the runner
                logger.exception("Group runner tick failed")
            await asyncio.sleep(self.interval)

    # ── Core tick (callable separately for tests) ───────────────────────

    async def tick(self, session: AsyncSession) -> None:
        result = await session.exec(
            select(AgentGroup).where(AgentGroup.status == "running")
        )
        for group in list(result.all()):
            try:
                await self._advance(session, group)
            except Exception:  # noqa: BLE001
                logger.exception("Group %s: advance failed", group.id)
                try:
                    await session.rollback()
                except Exception:  # noqa: BLE001
                    pass

    async def _advance(self, session: AsyncSession, group: AgentGroup) -> None:
        round_row = await _latest_round(session, group)
        if round_row is None or round_row.finished_at is not None:
            # MC update drain (ADR-094 decision 7): a round in flight finishes
            # (the update waits for it, update_running_work()), but no new
            # round starts until the drain is gone.
            from app.services import update_drain
            if (await update_drain.current(session)).active:
                logger.info("Group %s: next round waits for the MC update to end", group.id)
                return
            await self._start_round(session, group)
            return
        await self._continue_round(session, group, round_row)

    # ── Start round ─────────────────────────────────────────────────────

    async def _start_round(self, session: AsyncSession, group: AgentGroup) -> None:
        members = await group_service.group_member_agents(session, group)
        speakers = [
            group_service.canonical_handle(a)
            for a in members
            if a.id != group.lead_agent_id and a.archived_at is None
        ]
        if not speakers or group.lead_agent_id is None:
            await self._pause_with_gate(
                session, group,
                reason="no_speakers",
                description=(
                    f"Group '{group.name}' paused: no lead or no "
                    "speakers left — check the members."
                ),
                i18n=i18n_payload("approval_group_no_speakers", {"group": group.name}),
            )
            return

        round_no = group.current_round_no + 1
        round_row = GroupRound(
            group_id=group.id,
            round_no=round_no,
            kind="autonomous",
            pending_speakers=speakers,
        )
        session.add(round_row)
        group.current_round_no = round_no
        group.updated_at = utcnow()
        session.add(group)
        await session.commit()
        await session.refresh(round_row)

        await self._post_brief(session, group, round_row, members)

        await emit_event(
            session, "group.round_started",
            f"Group '{group.name}': round {round_no}/{group.max_rounds} started",
            detail={"group_id": str(group.id), "round_no": round_no},
        )
        await self._broadcast(group, "group.round_started", {
            "group_id": str(group.id),
            "round_no": round_no,
            "max_rounds": group.max_rounds,
            "pending_speakers": speakers,
        })

    async def _post_brief(
        self, session: AsyncSession, group: AgentGroup,
        round_row: GroupRound, members: list[Agent],
    ) -> None:
        """Post the brief + set brief_seq/started_at. Recovery-safe:
        crash between round row and brief → the next tick posts the
        brief again (at-least-once, idempotent enough for the agents)."""
        brief = await self._build_brief(session, group, round_row, members)
        msg = await post_message(
            session,
            thread_id=group.thread_id,
            sender_type="system",
            message_type="system",
            body=brief,
            mentions=list(round_row.pending_speakers),
            mirror_to_telegram=False,
        )
        round_row.brief_seq = msg.seq
        round_row.started_at = utcnow()
        session.add(round_row)
        await session.commit()

    async def _build_brief(
        self, session: AsyncSession, group: AgentGroup,
        round_row: GroupRound, members: list[Agent],
    ) -> str:
        n, mx = round_row.round_no, group.max_rounds
        parts = [
            f"# Gruppe: {group.name} — Runde {n}/{mx}",
            "",
            "## Ziel",
            group.goal.strip(),
        ]

        prev = await _previous_finished_round(session, group, before_no=n)
        if prev is not None:
            _outcome, delta = await _resolve_lead_verdict(session, group, prev)
            if delta:
                parts += ["", "## Stand der Vorrunde (Lead)", _short(delta, _HEADER_LIMIT)]
            operator_notes = await _user_messages_since(
                session, group, since_seq=prev.brief_seq or 0
            )
            if operator_notes:
                parts += ["", "## Operator-Einwürfe seit der letzten Runde"]
                parts += [f"- {_short(m.body, _HEADER_LIMIT)}" for m in operator_notes]

        parts += [
            "",
            f"## Deine Aufgabe (Runde {n}/{mx})",
            "- Recherchiere/denke selbstständig im Sinne des Ziels und antworte "
            f"mit GENAU EINEM Beitrag: `mc msg --thread {group.thread_id} \"…\"`.",
            # The full room rules live in the reference doc `mc docs
            # groupchat` (08.09.2026) — NOT in the SOUL: it would be loaded for
            # every task although only group threads need it. The
            # brief names only the core and points to the doc.
            "- **Zuerst lesen:** `mc docs groupchat` — die Schreibregeln für "
            "diesen Raum (2 Minuten).",
            # The biggest lever against walls of text: without a length budget an
            # agent given such an assignment writes an essay — it does exactly
            # what is written. Second lever (operator request 02.09. + 08.09.2026):
            # no running text, but short and friendly in the room, details as a document.
            "- **Format (Pflicht, kein Fliesstext):** Zeile 1 = deine Kernaussage "
            "in EINEM Satz, **fett** (sie ist die Vorschau-Zeile des Raums). "
            "Danach höchstens ~10 kurze Zeilen: Stichpunkte mit fettem Etikett "
            "(`- **Grund:** …`, `- **Einwand/Risiko:** …`, `- **Quelle:** https://…`), "
            "Zahlen als Tabelle. Einfache Sprache — der Operator ist IT-ler, "
            "kein Entwickler. Kein Absatz länger als 2 Sätze.",
            # The room renders Markdown (GFM) — a compact table is the better
            # format for comparisons than three sentences with numbers.
            # Multi-line ONLY via heredoc over stdin: in a "…" argument
            # the shell tears apart the pipes and line breaks.
            "- Mehrzeilig senden per Heredoc:",
            "```",
            f"mc msg --thread {group.thread_id} - <<'EOF'",
            "**Position in einem Satz.**",
            "- **Grund:** …",
            "- **Einwand/Risiko:** …",
            "- **Quelle:** https://…",
            "",
            "| Option | Wert | Quelle |",
            "|---|---|---|",
            "| A | … | https://… |",
            "EOF",
            "```",
            # Operator request 08.09.2026: do not squeeze details into the room,
            # upload them as a document instead — the room shows .md directly.
            "- **Details als Dokument hochladen:** Alles, was länger ist als "
            "~10 Zeilen (Messungen, Logs, Belege, Vergleiche), schreibst du in "
            "eine Datei und hängst sie an deinen Beitrag: "
            f"`mc msg --thread {group.thread_id} --attach /tmp/bericht.md - <<'EOF' … EOF`. "
            "Der Raum zeigt das Dokument als Kachel, `.md` klappt direkt im Chat auf.",
            "- Quellen-Pflicht bleibt: eine Behauptung ohne Quellen-URL ist kein "
            "Beitrag — der nackte Link genügt, kein Zitat-Block.",
            "- Antworte NICHT auf andere Mitglieder per @-Mention — die Engine "
            "sammelt alle Beiträge und gibt sie weiter.",
        ]
        member_roles = await _member_roles(session, group)
        critic_handles = [
            f"@{slug}" for slug, role in member_roles.items() if role == "critic"
        ]
        if critic_handles:
            parts += [
                f"- Kritiker-Rolle ({', '.join(critic_handles)}): nenne mindestens "
                "einen konkreten Einwand oder eine Lücke — in einem Satz.",
            ]
        if round_row.round_no >= 2:
            # Only from round 2: in round 1 nobody has heard anything yet, a
            # PASS there would not be silence but refusal to work.
            parts += [
                "- Hast du nichts Neues beizutragen, antworte nur mit `PASS`. "
                "Passen ist eine vollwertige Antwort; reine Zustimmung dagegen "
                "ist kein Beitrag. Passen ALLE, endet die Gruppe.",
            ]
        return "\n".join(parts)

    # ── Continue round: collect → lead turn → verdict ───────────────────

    async def _continue_round(
        self, session: AsyncSession, group: AgentGroup, round_row: GroupRound,
    ) -> None:
        members = await group_service.group_member_agents(session, group)

        if round_row.brief_seq is None:
            await self._post_brief(session, group, round_row, members)
            return

        if round_row.lead_prompt_seq is None:
            await self._collect(session, group, round_row, members)
            return

        await self._await_lead(session, group, round_row, members)

    async def _collect(
        self, session: AsyncSession, group: AgentGroup,
        round_row: GroupRound, members: list[Agent],
    ) -> None:
        slug_by_id = {a.id: group_service.canonical_handle(a) for a in members}
        replies = await _agent_messages_since(
            session, group, since_seq=round_row.brief_seq or 0
        )
        answered = {slug_by_id.get(m.sender_id) for m in replies}
        pending = [s for s in round_row.pending_speakers if s not in answered]
        if pending != round_row.pending_speakers:
            round_row.pending_speakers = pending
            session.add(round_row)
            await session.commit()

        skipped_by_timeout: list[str] = []
        if pending:
            started = ensure_aware(round_row.started_at) if round_row.started_at else None
            timed_out = (
                started is not None
                and utcnow() - started
                >= timedelta(seconds=group.speaker_timeout_seconds)
            )
            if not timed_out:
                return
            # Skip honestly — note WITHOUT mentions (wakes nobody).
            await post_message(
                session,
                thread_id=group.thread_id,
                sender_type="system",
                message_type="system",
                body=(
                    "⏳ Timeout — skipped: "
                    + ", ".join(f"@{s}" for s in pending)
                    + f" (no reply after {group.speaker_timeout_seconds}s)."
                ),
                mentions=[],
                mirror_to_telegram=False,
            )
            skipped_by_timeout = list(pending)
            round_row.pending_speakers = []
            session.add(round_row)
            await session.commit()

        # ── A silent round ends the run ─────────────────────────────────
        # Hermes: "the room settles when a full round stays silent." If ALL
        # speakers passed, there is nothing to synthesize — the group ends
        # regularly, and the most expensive turn (lead synthesis) is dropped too.
        #
        # Deliberately ONLY when everyone actively passes: whoever was skipped
        # by timeout does not agree but is unknown — then the round
        # continues normally to the lead.
        #
        # The progress brake (continue_stale) stays IN ADDITION: it covers the
        # partial case where only half pass and the lead still judges
        # WEITER. Replacing it would tear open that gap.
        lead_slug = slug_by_id.get(group.lead_agent_id)
        first_by_slug = _first_reply_per_speaker(replies, slug_by_id, lead_slug)
        if (
            not skipped_by_timeout
            and first_by_slug
            and all(_is_pass(body) for body in first_by_slug.values())
        ):
            await post_message(
                session,
                thread_id=group.thread_id,
                sender_type="system",
                message_type="system",
                body=(
                    "🤫 All speakers passed — the round stays silent. "
                    "There is nothing new to synthesize, the run ends here."
                ),
                mentions=[],  # Storm protection: the closing note wakes nobody.
                mirror_to_telegram=False,
            )
            await self._complete_round(
                session, group, round_row, outcome="all_passed",
                note="All speakers passed — silent round.",
            )
            return

        await self._prompt_lead(
            session, group, round_row, members, skipped=skipped_by_timeout,
        )

    async def _prompt_lead(
        self, session: AsyncSession, group: AgentGroup,
        round_row: GroupRound, members: list[Agent],
        skipped: list[str] | None = None,
    ) -> None:
        lead = next((a for a in members if a.id == group.lead_agent_id), None)
        if lead is None:
            await self._complete_round(
                session, group, round_row, outcome="failed",
                note="Lead is no longer a member — round closed without a verdict.",
            )
            return
        lead_slug = group_service.canonical_handle(lead)
        slug_by_id = {a.id: group_service.canonical_handle(a) for a in members}

        contributions = await _agent_messages_since(
            session, group, since_seq=round_row.brief_seq or 0
        )
        first_by_slug = _first_reply_per_speaker(contributions, slug_by_id, lead_slug)
        contrib_parts: list[str] = []
        passed: list[str] = []
        for slug, body in first_by_slug.items():
            # Whoever passed costs one line instead of a block — their
            # "PASS" carries no information, only tokens.
            if _is_pass(body):
                passed.append(slug)
                continue
            contrib_parts += [f"### @{slug}", _short(body, _CONTRIB_LIMIT)]
        # The collector passes `skipped` through: `round_row.pending_speakers` is
        # ALWAYS already empty at this point (the timeout branch clears it
        # itself), reading the list from the round row here never yielded a
        # name — the lead never learned who was missing.
        skipped = [s for s in (skipped or []) if s not in first_by_slug]

        # The agent may READ the file (mount is there), but not WRITE it —
        # the references mount is read-only in the agent containers (proven
        # live 21.08.2026). That is why the assignment names both ways
        # separately: path for reading, API for writing.
        doc_abs = ""
        if group.result_doc_rel_path:
            doc_abs = os.path.join(
                reference_ingest.references_root(), group.result_doc_rel_path
            )

        body_parts = [
            f"@{lead_slug} — Synthese-Turn Runde {round_row.round_no}/{group.max_rounds}.",
            "",
            "## Beiträge dieser Runde",
            *(contrib_parts or ["(keine Beiträge — alle Sprecher übersprungen)"]),
        ]
        if passed:
            body_parts += [
                "", "Gepasst (nichts Neues): " + ", ".join(f"@{s}" for s in passed),
            ]
        if skipped:
            body_parts += ["", "Übersprungen (Timeout): " + ", ".join(f"@{s}" for s in skipped)]
        body_parts += [
            "",
            "## Deine Pflichten — in DIESER Reihenfolge",
            "**Zuerst das Urteil, dann das Dokument.** Scheitert das Dokument-Update, poste trotzdem dein Urteil — eine Runde ohne Urteil zählt als Fehlrunde und die Gruppe verliert eine von wenigen Runden.",
            (
                "2. Aktualisiere das Ergebnis-Dokument — schreib den vollstaendigen neuen "
                "Stand, die Datei wird ersetzt. Lesen kannst du es unter "
                f"`{doc_abs}`; SCHREIBEN geht nur ueber das CLI (der Mount ist "
                "read-only):\n"
                "```\n"
                "cat > /tmp/result.md <<'EOF'\n"
                "# … dein Dokument …\n"
                "EOF\n"
                f"mc group-doc {group.id} --file /tmp/result.md\n"
                "```\n"
                "   Halte Quellen UND Dissens fest, glaette nichts."
                if doc_abs else
                "2. (Kein Ergebnis-Dokument konfiguriert.)"
            ),
            f"1. Antworte mit `mc msg --thread {group.thread_id}` und beginne dein "
            "Urteil mit GENAU EINEM Marker:",
            "   - `ZIEL ERREICHT: <Kernaussage in einem Satz>`",
            "   - `WEITER: <was noch offen ist, ein Satz>`",
            "   - `FRAGE AN OPERATOR: <deine Frage>`",
            # The synthesis contribution was the biggest single wall of text in the room
            # (up to 4900 characters). The substance is not lost in the document,
            # it is first in the right place there. The lead contribution is the
            # only one shown OPEN in the room — it sets the tone: scaffold instead of running text.
            "Die Raum-Regeln stehen in `mc docs groupchat` — kurz und verständlich "
            "im Raum, Details ins Dokument.",
            "**Format (Pflicht, kein Fliesstext):** Zeile 1 = Marker + Kernaussage, "
            "darunter Stichpunkte `- Konsens: …`, `- Dissens: …`, `- Nächster Schritt: …` "
            "(je ein Satz, insgesamt zwei bis drei Sätze). Ein Vergleich darf als "
            "kompakte Tabelle darunter stehen, wenn sie das Urteil trägt "
            f"(mehrzeilig per `mc msg --thread {group.thread_id} - <<'EOF' … EOF`). Die "
            "ausführliche Synthese mit Quellen und Dissens gehört ins "
            "Ergebnis-Dokument, nicht in den Raum.",
            "Eine Antwort ohne Marker wertet die Runde als gescheitert.",
        ]
        msg = await post_message(
            session,
            thread_id=group.thread_id,
            sender_type="system",
            message_type="system",
            body="\n".join(body_parts),
            mentions=[lead_slug],
            mirror_to_telegram=False,
        )
        round_row.lead_prompt_seq = msg.seq
        session.add(round_row)
        await session.commit()
        await self._broadcast(group, "group.turn_started", {
            "group_id": str(group.id),
            "round_no": round_row.round_no,
            "speaker": lead_slug,
            "phase": "synthesis",
        })

    async def _await_lead(
        self, session: AsyncSession, group: AgentGroup,
        round_row: GroupRound, members: list[Agent],
    ) -> None:
        # The marker counts, not the first message: a lead that sends a probe
        # while exploring the CLI (live 02.09.2026: "test
        # message") has not judged yet. Marker-less messages
        # are skipped; only the timeout closes the round as
        # malformed — with the last marker-less message as evidence.
        lead_messages = list(
            await session.exec(
                select(Message)
                .where(
                    Message.thread_id == group.thread_id,
                    Message.sender_type == "agent",
                    Message.sender_id == group.lead_agent_id,
                    Message.seq > (round_row.lead_prompt_seq or 0),
                )
                .order_by(Message.seq.asc())  # type: ignore[union-attr]
            )
        )
        reply = next(
            (m for m in lead_messages if _parse_verdict(m.body)[0] is not None),
            None,
        )

        if reply is None:
            prompt = (
                await session.exec(
                    select(Message).where(
                        Message.thread_id == group.thread_id,
                        Message.seq == round_row.lead_prompt_seq,
                    )
                )
            ).first()
            prompted_at = ensure_aware(prompt.created_at) if prompt else None
            if (
                prompted_at is not None
                and utcnow() - prompted_at
                >= timedelta(seconds=group.speaker_timeout_seconds)
            ):
                if lead_messages:
                    await self._complete_round(
                        session, group, round_row, outcome="failed",
                        note="Lead verdict without a marker (malformed).",
                        verdict_text=lead_messages[-1].body,
                    )
                else:
                    await self._complete_round(
                        session, group, round_row, outcome="failed",
                        note="Lead timeout — round closed without a verdict.",
                    )
            return

        outcome, remainder = _parse_verdict(reply.body)
        await self._complete_round(
            session, group, round_row, outcome=outcome, verdict_text=remainder,
        )

    # ── Round close + cascade ───────────────────────────────────────────

    async def _complete_round(
        self, session: AsyncSession, group: AgentGroup, round_row: GroupRound,
        *, outcome: str, verdict_text: str = "", note: str = "",
    ) -> None:
        members = await group_service.group_member_agents(session, group)
        slug_by_id = {a.id: group_service.canonical_handle(a) for a in members}
        lead_slug = slug_by_id.get(group.lead_agent_id)
        speakers_total = len([a for a in members if a.id != group.lead_agent_id])

        # Progress substance: first contribution per speaker — passed?
        replies = await _agent_messages_since(
            session, group, since_seq=round_row.brief_seq or 0
        )
        first_by_slug = _first_reply_per_speaker(replies, slug_by_id, lead_slug)
        stale_count = sum(1 for body in first_by_slug.values() if _is_pass(body))
        is_stale = speakers_total > 0 and stale_count * 2 >= speakers_total
        if outcome == "continue" and is_stale:
            outcome = "continue_stale"

        # Document snapshot + unchanged check (honest instead of silent).
        # Both only apply if the lead had a turn at all — in a silent
        # round (all passed) it was never asked, neither "updated"
        # nor "unchanged" would be an honest statement there.
        lead_had_turn = round_row.lead_prompt_seq is not None
        doc_note = ""
        snapshot = await self._snapshot_doc(session, group, round_row)
        if snapshot is not None:
            round_row.doc_snapshot = snapshot
        if snapshot is not None and lead_had_turn:
            prev_snapshot = await _previous_doc_snapshot(session, group, round_row)
            if prev_snapshot is None:
                prev_snapshot = group_service._DOC_SKELETON.format(
                    name=group.name, goal=group.goal
                )
            if snapshot == prev_snapshot:
                doc_note = (
                    "Result document unchanged — the lead did not touch it in this "
                    "round."
                )

        # Budget snapshot: time window × members (filtered on the Python side —
        # correct before clever; volume per round is small).
        tokens, cost = await self._usage_in_window(
            session, members, since=round_row.started_at
        )
        round_row.tokens_used = tokens
        round_row.cost_usd = cost
        # The harvester reads with a lag — events of the PREVIOUS rounds may
        # only now be in the DB (live 02.09.: round 1 stood at 0, the
        # event arrived 16 s after the round closed). So recompute the finished
        # rounds of this run per time window.
        await self._refresh_finished_round_usage(session, group, members, round_row)

        report_lines = [f"**Outcome:** {outcome}"]
        if note:
            report_lines.append(f"**Note:** {note}")
        if verdict_text:
            report_lines.append(f"**Lead:** {_short(verdict_text)}")
        if doc_note:
            report_lines.append(f"**Document:** {doc_note}")
        elif snapshot is not None and lead_had_turn:
            report_lines.append(
                f"**Document:** updated (snapshot round {round_row.round_no})."
            )
        if stale_count:
            report_lines.append(
                f"**Substance:** {stale_count}/{speakers_total} speakers "
                "passed."
            )
        if cost:
            report_lines.append(f"**Cost (window):** ~{cost:.2f} USD")

        round_row.outcome = outcome
        round_row.report = "\n".join(report_lines)
        round_row.finished_at = utcnow()
        session.add(round_row)

        group.rounds_completed += 1
        if outcome == "failed":
            group.consecutive_failed_rounds += 1
        else:
            group.consecutive_failed_rounds = 0
        group.updated_at = utcnow()
        session.add(group)
        await session.commit()

        await emit_event(
            session, "group.round_completed",
            f"Group '{group.name}': round {round_row.round_no} → {outcome}",
            severity="info" if outcome != "failed" else "warning",
            detail={"group_id": str(group.id), "round_no": round_row.round_no,
                    "outcome": outcome},
        )
        await self._broadcast(group, "group.round_completed", {
            "group_id": str(group.id),
            "round_no": round_row.round_no,
            "outcome": outcome,
            "cost_usd": cost,
        })
        if snapshot is not None and lead_had_turn and not doc_note:
            await self._broadcast(group, "group.doc_updated", {
                "group_id": str(group.id),
                "version": round_row.round_no,
            })
        await self._send_operator_report(group, round_row, outcome, verdict_text or note)

        # ── Kaskade ────────────────────────────────────────────────────
        if group.consecutive_failed_rounds >= max(group.pause_on_failed_rounds, 1):
            await self._pause_with_gate(
                session, group,
                reason="circuit_breaker",
                description=(
                    f"Group '{group.name}' paused: "
                    f"{group.consecutive_failed_rounds} failed rounds in a row."
                ),
                i18n=i18n_payload(
                    "approval_group_circuit_breaker",
                    {"group": group.name, "n": group.consecutive_failed_rounds},
                ),
            )
            return

        if outcome == "ask_operator":
            await self._wait_for_gate(session, group, question=verdict_text)
            return

        if outcome == "goal_reached":
            await self._finish_run(session, group, reason="goal_reached")
            return

        # Silent round: everyone passed → the room has settled. No
        # error, no cap — a regular end like ZIEL ERREICHT, only without a
        # verdict (the lead was never woken, see _collect).
        if outcome == "all_passed":
            await self._finish_run(session, group, reason="room_settled")
            return

        if outcome == "continue_stale":
            prev = await _previous_finished_round(
                session, group, before_no=round_row.round_no
            )
            if prev is not None and prev.outcome == "continue_stale":
                await self._finish_run(session, group, reason="progress_stalled")
                return

        if group.current_round_no >= group.max_rounds:
            await self._finish_run(session, group, reason="max_rounds")
            return

        if (
            group.max_duration_minutes
            and group.started_at
            and utcnow() - ensure_aware(group.started_at)
            >= timedelta(minutes=group.max_duration_minutes)
        ):
            await self._finish_run(session, group, reason="max_duration")
            return

        if group.budget_usd is not None or group.budget_tokens is not None:
            run_tokens, run_cost = await self._run_usage(session, group)
            over_usd = group.budget_usd is not None and run_cost >= group.budget_usd
            over_tok = (
                group.budget_tokens is not None and run_tokens >= group.budget_tokens
            )
            if over_usd or over_tok:
                await self._pause_with_gate(
                    session, group,
                    reason="budget_exceeded",
                    description=(
                        f"Group '{group.name}' paused: budget exhausted "
                        f"(~{run_cost:.2f} USD / {run_tokens} tokens in this run). "
                        "Raise the budget or end the run."
                    ),
                    i18n=i18n_payload(
                        "approval_group_budget",
                        {"group": group.name, "usd": f"{run_cost:.2f}", "tokens": run_tokens},
                    ),
                )
                return

        if (
            group.human_every_n_rounds > 0
            and group.current_round_no % group.human_every_n_rounds == 0
        ):
            await self._wait_for_gate(
                session, group,
                question=f"Gate after round {group.current_round_no} — keep going?",
                reason="scheduled_gate",
                i18n=i18n_payload(
                    "approval_group_scheduled_gate",
                    {"group": group.name, "round": group.current_round_no},
                ),
            )
            return

        await self._start_round(session, group)

    # ── Hilfen: Dokument, Budget, Reports ───────────────────────────────

    async def _snapshot_doc(
        self, session: AsyncSession, group: AgentGroup, round_row: GroupRound,
    ) -> str | None:
        if not group.result_doc_rel_path:
            return None
        abs_path = os.path.join(
            reference_ingest.references_root(), group.result_doc_rel_path
        )
        try:
            with open(abs_path, encoding="utf-8", errors="replace") as fh:
                content = fh.read(DOC_SNAPSHOT_MAX_BYTES + 1)
        except OSError:
            return None
        if len(content.encode("utf-8", errors="replace")) > DOC_SNAPSHOT_MAX_BYTES:
            content = content[:DOC_SNAPSHOT_MAX_BYTES] + "\n\n_[truncated — snapshot cap]_"
        return content

    async def refresh_run_usage(
        self, session: AsyncSession, group: AgentGroup,
    ) -> bool:
        """Recompute all finished rounds of the run — including the LAST one.

        Needed for 1-round groups: no further round close follows that would
        trigger ``_refresh_finished_round_usage`` (live 03.09.: harvester came
        88 s after the round closed, round stayed at 0). The rounds endpoint calls
        this on read. Returns True if something changed —
        the caller commits."""
        members = await group_service.group_member_agents(session, group)
        return await self._refresh_finished_round_usage(
            session, group, members, None
        )

    async def _refresh_finished_round_usage(
        self,
        session: AsyncSession,
        group: AgentGroup,
        members: list[Agent],
        current: GroupRound | None,
    ) -> bool:
        """Re-snapshot the finished rounds of this run (before ``current``; all if
        ``current`` is None) per window [started_at, finished_at] —
        late-arriving events thus land with their round instead of
        nowhere."""
        stmt = select(GroupRound).where(
            GroupRound.group_id == group.id,
            GroupRound.finished_at != None,  # noqa: E711
            GroupRound.started_at != None,  # noqa: E711
        )
        if current is not None:
            stmt = stmt.where(GroupRound.round_no < current.round_no)
        rows = (await session.exec(stmt)).all()
        start = ensure_aware(group.started_at) if group.started_at else None
        changed = False
        for r in rows:
            if start is not None and r.created_at is not None:
                if ensure_aware(r.created_at) < start:
                    continue
            tokens, cost = await self._usage_in_window(
                session, members, since=r.started_at, until=r.finished_at
            )
            if tokens != (r.tokens_used or 0) or cost != (r.cost_usd or 0.0):
                r.tokens_used = tokens
                r.cost_usd = cost
                session.add(r)
                changed = True
        return changed

    async def _usage_in_window(
        self, session: AsyncSession, members: list[Agent], *, since, until=None,
    ) -> tuple[int, float]:
        """Sum (input+output tokens, USD) of the members since `since`.

        Known fuzziness (ADR-075): parallel task work of a member
        counts into the window (conservative — stops rather too early), and the
        token harvester reads with a lag. Cache tokens do not count
        (rationale in loop_runner._loop_usage)."""
        from app.models.model_usage import ModelUsageEvent

        if since is None:
            return 0, 0.0
        member_ids = [a.id for a in members]
        rows = (
            await session.exec(
                select(ModelUsageEvent).where(
                    ModelUsageEvent.agent_id.in_(member_ids)  # type: ignore[union-attr]
                )
            )
        ).all()
        since_aware = ensure_aware(since)
        until_aware = ensure_aware(until) if until is not None else None
        tokens = 0
        cost = 0.0
        for e in rows:
            ts = ensure_aware(e.ts)
            if ts < since_aware:
                continue
            if until_aware is not None and ts > until_aware:
                continue
            tokens += (e.input_tokens or 0) + (e.output_tokens or 0)
            cost += e.cost_usd or 0.0
        return tokens, cost

    async def _run_usage(
        self, session: AsyncSession, group: AgentGroup,
    ) -> tuple[int, float]:
        """Sum of the round snapshots of this run (rounds since started_at)."""
        rows = (
            await session.exec(
                select(GroupRound).where(GroupRound.group_id == group.id)
            )
        ).all()
        start = ensure_aware(group.started_at) if group.started_at else None
        tokens = 0
        cost = 0.0
        for r in rows:
            if start is not None and r.created_at is not None:
                if ensure_aware(r.created_at) < start:
                    continue
            tokens += r.tokens_used or 0
            cost += r.cost_usd or 0.0
        return tokens, cost

    async def _send_operator_report(
        self, group: AgentGroup, round_row: GroupRound, outcome: str, excerpt: str,
    ) -> None:
        if not group.operator_reports:
            return
        try:
            from app.services.operator_reports import report_backends, send_report
            if not report_backends():
                return
            lines = [
                f"👥 <b>{group.name}</b> — round {round_row.round_no}/"
                f"{group.max_rounds}: <b>{outcome.upper()}</b>",
            ]
            short = _short(excerpt, 220)
            if short:
                lines.append(short)
            await send_report("\n".join(lines))
        except Exception as e:  # noqa: BLE001
            logger.warning("Group round report failed: %s", e)

    # ── Gates / finish ──────────────────────────────────────────────────

    async def _create_gate_approval(
        self, session: AsyncSession, group: AgentGroup, *,
        reason: str, description: str, i18n: dict, question: str = "",
    ) -> Approval:
        approval = Approval(
            board_id=None,
            task_id=None,
            agent_id=None,
            action_type="group_gate",
            description=description,
            payload={
                "group_id": str(group.id),
                "group_name": group.name,
                "round_no": group.current_round_no,
                "rounds_completed": group.rounds_completed,
                "max_rounds": group.max_rounds,
                "reason": reason,
                "question": question,
                "i18n": i18n,
            },
            expires_at=utcnow() + timedelta(hours=24),
        )
        session.add(approval)
        await session.commit()
        await session.refresh(approval)
        try:
            from app.services import operator_approvals
            await operator_approvals.send_approval(
                approval.id, f"Group '{group.name}'", description,
                "Approve = keep going, reject = stay paused.",
            )
        except Exception as e:  # noqa: BLE001
            logger.warning("Group gate report failed: %s", e)
        return approval

    async def _pause_with_gate(
        self, session: AsyncSession, group: AgentGroup, *,
        reason: str, description: str, i18n: dict,
    ) -> None:
        group.status = "paused"
        group.updated_at = utcnow()
        session.add(group)
        await session.commit()
        await self._create_gate_approval(
            session, group, reason=reason, description=description, i18n=i18n,
        )
        await emit_event(
            session, "group.paused", description, severity="warning",
            detail={"group_id": str(group.id), "reason": reason},
        )
        await self._broadcast(group, "group.status_changed", {
            "group_id": str(group.id), "status": "paused", "reason": reason,
        })

    async def _wait_for_gate(
        self, session: AsyncSession, group: AgentGroup, *,
        question: str, reason: str = "ask_operator", i18n: dict | None = None,
    ) -> None:
        group.status = "waiting_gate"
        group.updated_at = utcnow()
        session.add(group)
        await session.commit()
        await self._create_gate_approval(
            session, group, reason=reason,
            description=f"Group '{group.name}' is waiting for you: {_short(question, 200)}",
            i18n=i18n or i18n_payload(
                "approval_group_waiting", {"group": group.name, "question": _short(question, 200)},
            ),
            question=question,
        )
        await emit_event(
            session, "group.gate_requested",
            f"Group '{group.name}' is waiting for your go",
            detail={"group_id": str(group.id), "question": question},
        )
        await self._broadcast(group, "group.gate_requested", {
            "group_id": str(group.id), "question": question, "reason": reason,
        })

    async def _finish_run(
        self, session: AsyncSession, group: AgentGroup, *, reason: str,
    ) -> None:
        if group.lifecycle == "standing":
            group.status = "idle"  # standing group lives on
        else:
            group.status = "done"
            group.finished_at = utcnow()
        group.updated_at = utcnow()
        session.add(group)
        await session.commit()
        await emit_event(
            session, "group.run_finished",
            f"Group '{group.name}': run finished ({reason}) — "
            f"{group.current_round_no} rounds",
            detail={"group_id": str(group.id), "reason": reason},
        )
        await self._broadcast(group, "group.status_changed", {
            "group_id": str(group.id), "status": group.status, "reason": reason,
        })

    async def _broadcast(self, group: AgentGroup, event_type: str, data: dict) -> None:
        try:
            from app.services import sse as sse_service
            await sse_service.broadcast(
                RedisKeys.group_events(str(group.id)), event_type, data
            )
        except Exception as e:  # noqa: BLE001
            logger.warning("Group SSE failed (%s): %s", event_type, e)


# ── Query helpers (module-wide, also usable by routers) ─────────────────────


async def _latest_round(session: AsyncSession, group: AgentGroup) -> GroupRound | None:
    return (
        await session.exec(
            select(GroupRound)
            .where(GroupRound.group_id == group.id)
            .order_by(GroupRound.created_at.desc(), GroupRound.round_no.desc())  # type: ignore[union-attr]
            .limit(1)
        )
    ).first()


async def _previous_finished_round(
    session: AsyncSession, group: AgentGroup, *, before_no: int,
) -> GroupRound | None:
    """The most recently finished round before `before_no` in THIS run."""
    start = ensure_aware(group.started_at) if group.started_at else None
    rows = (
        await session.exec(
            select(GroupRound)
            .where(
                GroupRound.group_id == group.id,
                GroupRound.round_no < before_no,
                GroupRound.finished_at != None,  # noqa: E711
            )
            .order_by(GroupRound.created_at.desc())  # type: ignore[union-attr]
        )
    ).all()
    for r in rows:
        if start is not None and r.created_at is not None:
            if ensure_aware(r.created_at) < start:
                continue
        return r
    return None


async def _previous_doc_snapshot(
    session: AsyncSession, group: AgentGroup, current: GroupRound,
) -> str | None:
    rows = (
        await session.exec(
            select(GroupRound)
            .where(
                GroupRound.group_id == group.id,
                GroupRound.id != current.id,
                GroupRound.doc_snapshot != None,  # noqa: E711
            )
            .order_by(GroupRound.created_at.desc())  # type: ignore[union-attr]
            .limit(1)
        )
    ).first()
    return rows.doc_snapshot if rows else None


def _first_reply_per_speaker(
    replies: list[Message], slug_by_id: dict, lead_slug: str | None,
) -> dict[str, str]:
    """First contribution per speaker (lead excluded), order = seq.

    The FIRST contribution counts: whoever adds more gets no second slot in the
    lead assignment — otherwise the speaker list would have no effect anymore.
    """
    first: dict[str, str] = {}
    for m in replies:
        slug = slug_by_id.get(m.sender_id)
        if slug is None or slug == lead_slug or slug in first:
            continue
        first[slug] = m.body or ""
    return first


async def _agent_messages_since(
    session: AsyncSession, group: AgentGroup, *, since_seq: int,
) -> list[Message]:
    return list(
        (
            await session.exec(
                select(Message)
                .where(
                    Message.thread_id == group.thread_id,
                    Message.sender_type == "agent",
                    Message.seq > since_seq,
                )
                .order_by(Message.seq.asc())  # type: ignore[union-attr]
            )
        ).all()
    )


async def _user_messages_since(
    session: AsyncSession, group: AgentGroup, *, since_seq: int,
) -> list[Message]:
    return list(
        (
            await session.exec(
                select(Message)
                .where(
                    Message.thread_id == group.thread_id,
                    Message.sender_type == "user",
                    Message.seq > since_seq,
                )
                .order_by(Message.seq.asc())  # type: ignore[union-attr]
            )
        ).all()
    )


async def _member_roles(session: AsyncSession, group: AgentGroup) -> dict[str, str]:
    from app.models.group import GroupMember

    rows = (
        await session.exec(
            select(GroupMember, Agent)
            .join(Agent, Agent.id == GroupMember.agent_id)  # type: ignore[arg-type]
            .where(GroupMember.group_id == group.id)
        )
    ).all()
    return {group_service.canonical_handle(a): m.role for m, a in rows}


async def _resolve_lead_verdict(
    session: AsyncSession, group: AgentGroup, round_row: GroupRound,
) -> tuple[str | None, str]:
    if round_row.lead_prompt_seq is None:
        return None, ""
    reply = (
        await session.exec(
            select(Message)
            .where(
                Message.thread_id == group.thread_id,
                Message.sender_type == "agent",
                Message.sender_id == group.lead_agent_id,
                Message.seq > round_row.lead_prompt_seq,
            )
            .order_by(Message.seq.asc())  # type: ignore[union-attr]
            .limit(1)
        )
    ).first()
    if reply is None:
        return None, ""
    return _parse_verdict(reply.body)


# ── Control (router + UI) ───────────────────────────────────────────────────


async def supersede_pending_gates(session: AsyncSession, group_id) -> None:
    pending = (
        await session.exec(
            select(Approval).where(
                Approval.action_type == "group_gate",
                Approval.status == "pending",
            )
        )
    ).all()
    for a in pending:
        if (a.payload or {}).get("group_id") == str(group_id):
            a.status = "superseded"
            a.resolved_at = utcnow()
            session.add(a)


async def start_group(session: AsyncSession, group: AgentGroup) -> AgentGroup:
    """idle/draft/paused/waiting_gate → running.

    Resume (open round exists) keeps run counter and started_at —
    the round continues where it stood. A fresh run resets
    current_round_no=0 and started_at (max_rounds counts PER run)."""
    if group.status not in ("draft", "idle", "paused", "waiting_gate"):
        raise ValueError(
            f"Group cannot be started from status '{group.status}'"
        )
    open_round = await _latest_round(session, group)
    resuming = open_round is not None and open_round.finished_at is None

    group.status = "running"
    group.consecutive_failed_rounds = 0
    if not resuming:
        group.started_at = utcnow()
        group.current_round_no = 0
    group.updated_at = utcnow()
    await supersede_pending_gates(session, group.id)
    session.add(group)
    await session.commit()
    await session.refresh(group)
    await emit_event(
        session, "group.started",
        f"Group '{group.name}' is running ({'resume' if resuming else 'new run'})",
        detail={"group_id": str(group.id)},
    )
    return group


async def pause_group(session: AsyncSession, group: AgentGroup) -> AgentGroup:
    if group.status not in ("running", "waiting_gate"):
        raise ValueError(f"Group is not active (status '{group.status}')")
    group.status = "paused"
    group.updated_at = utcnow()
    session.add(group)
    await session.commit()
    await session.refresh(group)
    await emit_event(
        session, "group.paused", f"Group '{group.name}' paused (operator)",
        detail={"group_id": str(group.id), "reason": "operator"},
    )
    return group


async def stop_group(session: AsyncSession, group: AgentGroup) -> AgentGroup:
    """one_shot → done (completed); standing → idle. The open round is
    closed as `stopped` — afterwards the engine posts NOTHING more."""
    open_round = await _latest_round(session, group)
    if open_round is not None and open_round.finished_at is None:
        open_round.outcome = "stopped"
        open_round.finished_at = utcnow()
        session.add(open_round)

    if group.lifecycle == "standing":
        group.status = "idle"
    else:
        group.status = "done"
        group.finished_at = utcnow()
    group.updated_at = utcnow()
    await supersede_pending_gates(session, group.id)
    session.add(group)
    await session.commit()
    await session.refresh(group)
    await emit_event(
        session, "group.stopped",
        f"Group '{group.name}' stopped (operator) → {group.status}",
        detail={"group_id": str(group.id)},
    )
    return group


async def apply_group_gate_decision(
    session: AsyncSession, approval: Approval, decision: str,
) -> None:
    """group_gate decision — shared path for resolve_approval (UI)
    AND Telegram quick-resolve (twin of apply_loop_gate_decision)."""
    import uuid as _uuid

    _group_id = (approval.payload or {}).get("group_id")
    if not _group_id:
        return
    try:
        group = await session.get(AgentGroup, _uuid.UUID(str(_group_id)))
    except (ValueError, TypeError):
        logger.warning("group_gate with broken group_id in payload: %r", _group_id)
        return
    if group is None or group.status not in ("paused", "waiting_gate"):
        return

    if decision == "approved":
        group.status = "running"
        group.consecutive_failed_rounds = 0
    else:
        group.status = "paused"
    group.updated_at = utcnow()
    session.add(group)
    await session.commit()
    await emit_event(
        session, "group.gate_resolved",
        f"Group '{group.name}': gate {decision}",
        detail={"group_id": str(group.id), "decision": decision},
    )


group_runner = GroupRunnerService()
