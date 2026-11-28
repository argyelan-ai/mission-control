"""Command registry + handlers for `mc` CLI.

Each command mirrors an agent-scoped backend endpoint. The registry is also
introspected by `backend/tests/test_mc_cli_endpoints.py` — add a SPEC entry
whenever a new agent-scoped endpoint must be reachable from agents.
"""
from __future__ import annotations

import pathlib

import argparse
import json
import os
import re
import sys
import time
from dataclasses import dataclass, field
from typing import Any, Callable

from .client import Client
from .config import Config
from .errors import CLIError, ServerError, UsageError


@dataclass(frozen=True)
class CommandSpec:
    """Metadata for one `mc <sub>` command.

    `endpoints` is the set of backend routes this command can hit (some
    commands fan out across multiple — e.g. checklist add/done/list).
    """
    name: str
    help: str
    endpoints: tuple[str, ...]
    scope: str  # primary scope required on the backend
    handler: Callable[[argparse.Namespace, Client, Config], int]
    add_args: Callable[[argparse.ArgumentParser], None] = field(
        default=lambda p: None
    )


# ── Helpers ───────────────────────────────────────────────────────────────

def _emit(data) -> None:
    """Print JSON result to stdout (or a one-line summary if small)."""
    if data is None:
        return
    if isinstance(data, dict) and "id" in data:
        print(data.get("id"))
        return
    print(json.dumps(data, indent=2, default=str))


def _require_result(resp, *, verb: str) -> Any:
    """Ein schreibendes Verb darf nicht ohne Beleg mit 0 enden.

    Zweite Schicht zu `client._send` (siehe dessen Docstring): `_send` faellt
    schon bei leerem 2xx-Body hart. Hier steht der Vertrag der Verben selbst
    — `patch`/`review`/`delegate`/`group-doc` existieren WEGEN des Belegs
    (neuer Status, Urteil, angelegte Karte). Kommt hier trotzdem `None` an,
    ist die Wirkung unbelegt und ein Exit 0 waere eine Luege: genau die Form,
    in der eine `mc delegate` ohne Karte nach Erfolg aussah (Live-Vorfall).
    """
    if resp is None:
        raise ServerError(
            f"{verb}: Server bestaetigt den Aufruf, liefert aber kein Ergebnis — "
            f"die Wirkung ist unbelegt. Pruefe den Zustand mit `mc task` bzw. "
            f"`mc detail`, bevor du den Aufruf wiederholst."
        )
    return resp


def resolve_text_arg(value: str | None, *, verb: str) -> str:
    """Text from an argument, or from stdin when it is `-` (or absent).

    One convention for every verb that takes prose. It used to be three
    convention*s*: `mc telegram` read stdin on `-`, `mc pdf --file -` did too,
    and `mc msg`/`mc ask` did not — they took the dash literally. On
    2026-07-30 an agent answered the operator with a heredoc:

        mc msg - << 'EOF'
        <a long, carefully written reply>
        EOF

    …and MC stored a message whose entire body was "-". The API answered 201
    with a message id, so from the agent's side it looked like it had spoken.
    It had not. The operator saw a bare dash.

    The agent was not being careless — it had `mc msg --help` open and still
    trusted the convention it had seen work elsewhere in the same tool. An
    inconsistent CLI earns exactly that mistake, so the fix belongs here and
    not in anybody's instructions.

    A lone `-` with nothing piped in is a usage error, never an empty post:
    silently sending "" would repeat the original bug in a quieter voice.
    """
    if value not in (None, "", "-"):
        return value.strip()
    if sys.stdin.isatty():
        raise UsageError(
            f"Kein Text. Nutze `mc {verb} \"<text>\"` oder pipe/heredoc via `-`."
        )
    text = sys.stdin.read().strip()
    if not text:
        raise UsageError(
            f"Leerer Text von stdin. Nutze `mc {verb} \"<text>\"` oder pipe/heredoc via `-`."
        )
    return text


def _local_git_head() -> tuple[str | None, str | None]:
    """(sha, branch) of the git checkout `mc` runs in — or (None, None).

    Evidence for the server's proof gate (Beweis-Tor): on review/done the
    backend compares this SHA with the PR head on GitHub ("did you push what
    you report?"). Only sent with a real branch name: the backend skips the
    comparison when the branch is not the PR's branch, so an unrelated
    checkout cannot raise a false alarm. Detached HEAD / no git → nothing.
    """
    import subprocess

    try:
        sha = subprocess.run(
            ["git", "rev-parse", "HEAD"], capture_output=True, text=True, timeout=5,
        )
        if sha.returncode != 0:
            return None, None
        branch = subprocess.run(
            ["git", "rev-parse", "--abbrev-ref", "HEAD"],
            capture_output=True, text=True, timeout=5,
        )
    except (OSError, subprocess.SubprocessError):
        return None, None
    name = branch.stdout.strip() if branch.returncode == 0 else ""
    if not name or name == "HEAD":
        return None, None
    return sha.stdout.strip() or None, name


def _patch_status(client: Client, cfg: Config, status: str, **extra) -> int:
    board_id, task_id = cfg.require_task_context()
    if status in ("review", "done") and "head_sha" not in extra:
        extra["head_sha"], extra["head_branch"] = _local_git_head()
    body = {"status": status, **{k: v for k, v in extra.items() if v is not None}}
    resp = client.request("PATCH", f"/api/v1/agent/boards/{board_id}/tasks/{task_id}", body=body)
    _emit(_require_result(resp, verb=f"Statuswechsel nach '{status}'"))
    return 0


# ── Status commands (ack / done / review / blocked / failed) ──────────────

def _cmd_ack(args, client, cfg):
    """Task-ACK — idempotent.

    Wenn poll.sh den Task bereits via /me/poll geclaimt hat, ist der Status
    schon `in_progress` und der Agent kriegt "Ungueltiger Status-Uebergang:
    In Progress -> In Progress". Fuer den Agent ist das ein verwirrender
    False-Negative — er HAT ge-ACK'd (poll.sh setzt ack_at automatisch),
    die CLI sagt aber Fehler. Darum: 400 "In Progress -> In Progress" als
    Erfolg behandeln.

    Kontext-Fortschreibung (W5-E, 2026-09-11): nach dem ACK schreibt die CLI
    TASK_ID/BOARD_ID/X_DISPATCH_ATTEMPT_ID der GEACKTEN Karte in die Context-
    Datei (MC_CONTEXT_ENV_PATH, Legacy /tmp/mc-context.env). Ohne das arbeiteten
    alle nachgelagerten Verben
    (`mc patch`, `mc comment`, …) auf der Karte aus dem ALTEN Kontext —
    gefaehrlich, weil die Stale-Pruefung des Backends nicht scheitert,
    sobald die alte Attempt-ID noch gueltig ist, sondern die FALSCHE Karte
    trifft. `mc ack <task-id>` mit expliziter ID ist der typische
    Ausloeser: with_task_id ueberschreibt nur cfg.task_id, BOARD_ID und
    Attempt-ID blieben beim Vorgaenger haengen.

    Der PATCH selbst traegt die Attempt-ID des ZIEL-Tasks (Header-Bindung
    wie in _cmd_park): das Detail-GET liefert dispatch_attempt_id der
    geackten Karte; unterscheidet sie sich von der lokalen cfg, wird der
    Client daran gebunden — sonst 409 "Stale dispatch_attempt_id".

    Fallunterscheidung heilen/ablehnen (W5-E-Nacharbeit, 11.09.2026):
    cfg.context_task_id ist die Karte, zu der der aktuell GEHALTENE
    Attempt-Header gehoert (Config.__post_init__ koppelt sie mit task_id;
    with_task_id lasst sie unangetastet).
      Fall (a) FREMDE Karte  — context_task_id != Ziel: meine Attempt-ID
        war nie eine Aussage ueber das Ziel. Adoptieren ist die Heilung
        (genau der Live-Bug, den PR #511 loest).
      Fall (b) EIGENE Karte neu dispatcht — context_task_id == Ziel, aber
        die Attempt-ID differiert: _maybe_redispatch_orphaned_run
        (routers/agents.py) gibt einer als verwaist geltenden Karte eine
        FRISCHE Attempt-ID — Status bleibt in_progress, selber Agent,
        run_control unangetastet. Die Attempt-ID ist das EINZIGE Merkmal,
        das alten von neuem Run trennt; adoptieren hiesse, der alte Run
        uebernimmt die Identitaet des neuen und schreibt mit gueltigem
        Header seine gesamte Restlaufzeit weiter. Darum hier LAUT
        ablehnen (UsageError), nicht still ueberschreiben.

    Karte zugewiesen, aber nie aktiv dispatcht (dispatch_attempt_id=None,
    z.B. Lead hat via UI zugewiesen ohne Dispatch-Zyklus): der GET liefert
    None, die CLI ackt MIT ihrem alten Header NICHT blind weiter, sondern
    ohne Attempt-Header — das Backend nimmt den PATCH an (missing-header-
    Pfad; Phase B erzwingt nur bei gesetztem task.dispatch_attempt_id) und
    stampft beim in_progress-Set selbst ack_at/current_task_id. Die
    Context-Datei bekommt dann BOARD_ID + TASK_ID und leere Attempt-ID,
    damit kein stale Wert fuer Folge-Calls uebrig bleibt.
    """
    board_id, task_id = cfg.require_task_context()
    detail = client.request(
        "GET", f"/api/v1/agent/boards/{board_id}/tasks/{task_id}/detail"
    )
    target_attempt = (
        detail.get("dispatch_attempt_id") if isinstance(detail, dict) else None
    )
    same_card = (
        cfg.context_task_id is not None and cfg.context_task_id == task_id
    )
    same_card_redispatched = (
        same_card
        and bool(cfg.dispatch_attempt_id)
        and bool(target_attempt)
        and target_attempt != cfg.dispatch_attempt_id
    )
    if not same_card_redispatched and target_attempt != cfg.dispatch_attempt_id and (
        target_attempt or cfg.dispatch_attempt_id
    ):
        # Fall (a) + Sonderfaelle: fremde Karte (mein Header sagt nichts
        # ueber das Ziel) ODER eigene Karte ohne gehaltenen Header
        # (cfg.dispatch_attempt_id leer — kein Besitzanspruch, das
        # Backend-Detail ist die Wahrheit). Rebind in beide Richtungen:
        # Ziel hat ANDERE attempt-id → Header auf die Ziel-ID setzen;
        # Ziel hat KEINE (assigned, nie dispatcht) → Header komplett
        # weglassen (Backend erzwingt die Pruefung nur bei gesetztem
        # task.dispatch_attempt_id, ein stale Header einer fremden Karte
        # waere bestenfalls Larm, im schlimmsten Fall 409).
        #
        # Fall (b) bleibt AUSGENOMMEN: der PATCH geht unten MIT dem
        # eigenen (alten) Header raus — der Server-409 ist die echte
        # Ablehnung und wird darunter in Klartext uebersetzt.
        from dataclasses import replace as _replace
        client = type(client)(_replace(
            cfg,
            dispatch_attempt_id=target_attempt,
            context_task_id=task_id,
        ))
        cfg = client.cfg
    already_in_progress = False
    try:
        _patch_status(client, cfg, "in_progress")
    except Exception as e:
        msg = str(e)
        if same_card_redispatched and (
            "409" in msg or "Stale" in msg or "dispatch_attempt" in msg
        ):
            # Fall (b) ABLEHNEN: DIESE Karte wurde unter mir neu dispatcht
            # (z.B. poll_orphan_run rotiert die Attempt-ID, Status bleibt
            # in_progress, selber Agent, run_control unangetastet — der
            # Serverguard ist das EINZIGE, was alten von neuem Run trennt).
            # Klartext mit beiden IDs statt roher 409.
            raise UsageError(
                f"Task {task_id} wurde neu dispatcht, seit du ihn haeltst: "
                f"deine Attempt-ID ist {cfg.dispatch_attempt_id!r}, aktuell "
                f"ist {target_attempt!r}. Dein Run ist veraltet — arbeite "
                "nicht auf dieser Karte weiter; starte einen frischen Run "
                "oder melde dich beim Operator (`mc blocked`)."
            ) from e
        if "In Progress" in msg and "In Progress" in msg.replace("In Progress", "", 1):
            # Idempotent-Success: Task war schon in_progress.
            already_in_progress = True
        else:
            raise
    if already_in_progress:
        print(task_id)
    # Context-File NACH dem erfolgreichen ACK schreiben — mit dem
    # ZIEL-Kontext (auch im Idempotent-Fall). board_id kommt vom Backend-
    # Detail, nicht aus der alten Env: `mc ack <id>` mit expliziter ID und
    # falscher BOARD_ID-env bleibt so trotzdem korrekt.
    _write_context_file(
        task_id=task_id,
        board_id=(detail.get("board_id") if isinstance(detail, dict) else None) or board_id,
        # Fall (b) schreibt nichts vom Ziel ueber: der ACK mit dem eigenen
        # Header ist (im echten Betrieb) am Server-409 gescheitert — der
        # Kontext behaelt den EIGENEN Stand, es wird nichts adoptiert.
        attempt_id=(
            cfg.dispatch_attempt_id or "" if same_card_redispatched
            else target_attempt or ""
        ),
    )
    return 0


def _write_context_file(*, task_id: str, board_id: str, attempt_id: str) -> str:
    """Schreibt die Context-Datei (MC_CONTEXT_ENV_PATH, Legacy
    /tmp/mc-context.env; poll.sh-Format). Gibt den Pfad zurueck.

    Fehler sind LAUT: schlaegt das Schreiben fehl, arbeitet der naechste
    `mc`-Call sonst still auf dem alten Kontext — genau der W5-E-Bug.
    Darum UsageError (exit != 0) statt stderr-Warnung.

    W5 (2026-09-13): pro-Agent-Pfade (~/.mc/agents/<slug>/mc-context.env)
    werden 0600 angelegt — Attempt-IDs gehoeren nicht vor die Welt. Der
    Legacy-/tmp-Pfad bleibt wie bisher (poll.sh chmod 644).
    """
    from .config import DEFAULT_CONTEXT_ENV_PATH, context_env_path

    path = context_env_path()
    try:
        with open(path, "w", encoding="utf-8") as f:
            f.write(f"TASK_ID={task_id}\n")
            f.write(f"BOARD_ID={board_id}\n")
            f.write(f"X_DISPATCH_ATTEMPT_ID={attempt_id}\n")
        if path != DEFAULT_CONTEXT_ENV_PATH:
            os.chmod(path, 0o600)
    except OSError as e:
        raise UsageError(
            f"{path} nicht schreibbar: {e}. "
            "Nachfolgende mc-Calls arbeiten sonst auf dem ALTEN Task — "
            "erst Schreibrechte fixen, dann weiterarbeiten."
        ) from e
    return path


def _force_close_open_checklist(client: Client, cfg: Config) -> int:
    """Schliesst alle offenen Checklist-Items (status not in done|skipped).

    Wird von `mc done --force` und `mc finish --force` genutzt wenn der Agent
    bewusst beschliesst, Items en bloc als done zu markieren — z.B. weil die
    Inhalte de facto erledigt sind aber er vergessen hat `mc checklist done <id>`
    aufzurufen. Reversibel: Items koennen via Backend wieder geoeffnet werden.

    Returns: count of items closed.
    """
    board_id, task_id = cfg.require_task_context()
    base = f"/api/v1/agent/boards/{board_id}/tasks/{task_id}/checklist"
    items = client.request("GET", base) or []
    if isinstance(items, dict):
        items = items.get("items") or items.get("checklist") or []
    pending = [
        i for i in items
        if (i.get("status") or "").lower() not in ("done", "skipped")
    ]
    for item in pending:
        item_id = item.get("id")
        if not item_id:
            continue
        client.request("PATCH", f"{base}/{item_id}", body={"status": "done"})
    return len(pending)


def _warn_report_gate_if_unmet(task: dict, target_status: str) -> None:
    """Frueher Hinweis auf die Report-Pflicht — Spiegel des Backend-Gates in
    agent_task_status.py (Report-back hard gate): PATCH auf 'done' wird mit
    422 abgelehnt solange der Operator-Report bei einem Root-Task mit
    `report_back_required=true` und Operator-Channel noch nicht gesendet ist.

    Feld-Doppelleben: das Backend nannte das Flag frueher
    `report_sent_to_telegram`, kanal-neutral heisst es jetzt
    `report_sent_to_operator`. Ein neues Backend liefert im Task-GET nur den
    neuen Namen, ein altes nur den alten — wir pruefen BEIDE (neuer Name
    gewinnt), sonst ist die Warnung nach einem Backend-Deploy stumm bzw.
    warnt gegen ein altes Backend nie.

    Channel-Menge spiegelt `is_operator_report_channel` im Backend: NULL,
    "telegram" (historisch), "report"/"operator" (neutral) heisst
    Operator-Delivery; alles andere (z.B. "discord") ist eine explizit
    andere Route und vom Gate befreit.

    Nur ein stderr-Hinweis, KEIN Abbruch: das Backend bleibt die Autoritaet
    (die lokale Task-Kopie kann stale sein, z.B. Report gerade eben gesendet).
    `is False` statt falsy-Check: fehlen beide Felder (Backend ohne Gate),
    schweigen wir statt falsch zu warnen.
    """
    sent = task.get("report_sent_to_operator")
    if sent is None:
        sent = task.get("report_sent_to_telegram")
    if (
        target_status == "done"
        and task.get("report_back_required")
        and not task.get("parent_task_id")
        and (task.get("report_back_channel") or "operator")
        in ("operator", "report", "telegram")
        and sent is False
    ):
        print(
            "# Hinweis: Report-Pflicht — erst `mc report \"…\"` senden, "
            "sonst lehnt das Backend mit 422 ab.",
            file=sys.stderr,
        )


def _cmd_done(args, client, cfg):
    if getattr(args, "force", False):
        closed = _force_close_open_checklist(client, cfg)
        if closed:
            import sys as _sys
            print(f"# --force: {closed} offene Checklist-Item(s) auf done gesetzt", file=_sys.stderr)

    # Human-Review-Gate: gleiches Downgrade wie in `_preflight_finish` — der
    # Task-Flag `human_review_required` ist Mark's Abnahme-Gate, das Backend
    # lehnt PATCH 'done' sonst mit 400 ab (Bench-Studio-Vorfall 2026-07-12).
    _, _, base = _agent_base(cfg)
    task = client.request("GET", f"{base}/detail")
    if task.get("human_review_required"):
        if task.get("status") == "review":
            print(
                "# Task wartet bereits auf Human-Review (Mark) — Status ist schon 'review', nichts zu tun",
                file=sys.stderr,
            )
            return 0
        print(
            "# Task erfordert Human-Review (Mark) — Status wird auf 'review' statt 'done' gesetzt",
            file=sys.stderr,
        )
        return _patch_status(client, cfg, "review")

    _warn_report_gate_if_unmet(task, "done")
    return _patch_status(client, cfg, "done", reviewer=getattr(args, "reviewer", None))


_FORCE_PROOF_GATE_NOTE = (
    " --force wirkt NICHT auf das Beweis-Tor des Servers (PR echt, Stand "
    "gepusht, CI gruen, Commit nach Change, Reviewer hat kommentiert)."
)

_REVIEWER_HELP = (
    "Reviewer, auf dessen Urteil du dich stuetzt (MC-Agent-Name oder "
    "GitHub-Login). Das Beweis-Tor prueft, dass er nicht du selbst ist und "
    "selbst kommentiert hat (der PR-Autor auf GitHub zaehlt nicht). Optional: "
    "den Review-Nachweis ermittelt der Server auch ohne diese Angabe."
)


def _add_done_args(p):
    _add_optional_task_id(p)
    p.add_argument(
        "--force",
        action="store_true",
        help=(
            "Offene Checklist-Items automatisch auf done setzen bevor der Task "
            "geschlossen wird. Ohne --force blockt das Backend mit 422 bis alle "
            "Items per `mc checklist done <id>` geschlossen sind."
            + _FORCE_PROOF_GATE_NOTE
        ),
    )
    p.add_argument("--reviewer", metavar="NAME", help=_REVIEWER_HELP)


def _cmd_patch(args, client, cfg):
    """mc patch --status <status> — Generischer Status-Setter (Alias für die jeweiligen Commands).

    Akzeptiert alle Status-Werte: done, review, in_progress, blocked, failed,
    waiting, inbox. Fuer blocked/failed sind die dedizierten Commands
    (mc blocked, mc failed) bevorzugt; fuer inbox `mc park`.

    `waiting` (08.09.2026): eigenen Task bewusst zurueckstellen — z.B. auf
    Operator-Anweisung "erst X, dann das hier". NICHT `blocked`: blocked ist
    eine echte Frage an den Operator und erzeugt nach 15 min ein Approval.
    """
    valid_statuses = ("done", "review", "in_progress", "blocked", "failed", "waiting", "inbox")
    if args.status not in valid_statuses:
        raise UsageError(f"--status muss einer von: {', '.join(valid_statuses)} sein")
    if (args.pr is not None or args.pr_url is not None) and args.status != "review":
        raise UsageError("--pr/--pr-url nur zusammen mit --status review")
    return _patch_status(client, cfg, args.status, pr_number=args.pr, pr_url=args.pr_url)


def _add_patch_args(p):
    _add_optional_task_id(p)
    p.add_argument("--status", required=True, help="Neuer Status: done | review | in_progress | blocked | failed | waiting | inbox")
    _add_pr_args(p)


def _cmd_task_get(args, client, cfg):
    """mc task-get [<task-id>] — Task-Status und Details abrufen.

    Without BOARD_ID in the env (an agent's chat session: the run's context
    is not its own) the board comes from the caller's `/agent/me`, like
    `mc delegate` does — the run-context block and the chat guard's 409 tell
    the chat to read with `mc task-get <id>` (round-2 review r1 S1)."""
    task_id = getattr(cfg, "task_id", None)
    if task_id and not getattr(cfg, "board_id", None):
        me = client.request("GET", "/api/v1/agent/me")
        board_id = me.get("board_id") if isinstance(me, dict) else None
        if not board_id:
            raise UsageError(
                "BOARD_ID ist nicht gesetzt und /api/v1/agent/me liefert kein "
                "Board — `mc task-get` braucht das Board der Aufgabe. Setze "
                "BOARD_ID in der Env."
            )
    else:
        board_id, task_id = cfg.require_task_context()
    resp = client.request("GET", f"/api/v1/agent/boards/{board_id}/tasks/{task_id}/detail")
    # NOT through _emit(): its dict-with-"id" short form printed only the task
    # UUID, so `mc task-get` never showed the status/description it promises
    # (task_context_builder points agents here for the "rest" of a cut
    # description) and the omp-bridge ownership check / end-of-run safety net
    # (bridge.py McCliLifecycle.task_state) parsed nothing (review 19.10.2026).
    # Same rule as `mc me`. Contract: docker/omp-bridge/tests/test_task_get_cli_contract.py.
    if resp is not None:
        print(json.dumps(resp, indent=2, default=str))
    return 0


def _add_vault_search_args(p):
    p.add_argument("query", help="Suchbegriff (FTS5 — Tokens werden gequotet, Dashes/Digits OK)")
    p.add_argument("--type", default=None, help="Filter: knowledge | decision | lesson | reference | concept | journal | deliverable")
    p.add_argument("--agent", default=None, help="Filter: agent slug (z.B. 'researcher')")
    p.add_argument("--limit", type=int, default=20, help="Max Treffer (default 20, le=50)")


def _cmd_vault_search(args, client, cfg):
    """mc vault-search — FTS5-Suche über Vault Notes + Deliverable-Wrappers."""
    query = {"q": args.query, "limit": args.limit}
    if args.type:
        query["type"] = args.type
    if args.agent:
        query["agent"] = args.agent
    resp = client.request("GET", "/api/v1/agent/vault/search", query=query)
    _emit(resp)
    return 0


def _add_vault_related_args(p):
    p.add_argument("task_id", help="Task-UUID (z.B. aus mc me .current_task.id)")


def _cmd_vault_related(args, client, cfg):
    """mc vault-related — alle Notes + Wrappers + Lessons zu einem Task."""
    resp = client.request("GET", f"/api/v1/agent/vault/related/{args.task_id}")
    _emit(resp)
    return 0


def _add_vault_write_args(p):
    p.add_argument("title", help="Note-Titel (3-80 Zeichen)")
    p.add_argument(
        "--content",
        default=None,
        help="Markdown body. Wenn nicht gesetzt: stdin wird gelesen.",
    )
    p.add_argument(
        "--type",
        default="lesson",
        help="knowledge | decision | lesson | reference | concept | journal (default lesson)",
    )
    p.add_argument(
        "--tags",
        default=None,
        help="Komma-getrennte Tags (z.B. 'auth,security,oauth')",
    )
    p.add_argument(
        "--target",
        default=None,
        help=(
            "Optional Zielpfad (z.B. 'global/decisions/foo.md'). "
            "Default: agents/<slug>/<type>s/<title-slug>.md"
        ),
    )
    p.add_argument(
        "--task-id",
        dest="task_id",
        default=None,
        help=(
            "Phase E Task-Klammer. UUID des aktiven Tasks — verlinkt die "
            "Note mit allen anderen Notes/Files desselben Tasks. "
            "Tipp: $(mc me | jq -r .current_task.id) im Subagent-Modus."
        ),
    )
    p.add_argument(
        "--related",
        default=None,
        help=(
            "Komma-getrennte [[note-slug]] Wikilinks (max 8). Empfohlen: "
            "vorher 'mc vault-search' und 2-4 thematisch nächste Hits verlinken."
        ),
    )
    p.add_argument(
        "--idempotency-key",
        dest="idempotency_key",
        default=None,
        help="Optional — verhindert Duplikat-Writes bei Timeout-Retry.",
    )


def _cmd_vault_write(args, client, cfg):
    """mc vault-write — Note via Inbox-Envelope-API schreiben.

    Für Notes die ausserhalb des eigenen Agent-Ordners landen sollen
    (`global/`, `projects/{slug}/`) — direkte FS-Writes dorthin lehnt der
    Watcher ab. Eigene Lessons unter `$AGENT_VAULT_PATH/lessons/` kann
    der Agent direkt mit `cat > ...` schreiben.
    """
    import sys
    content = args.content
    if content is None:
        if sys.stdin.isatty():
            print(
                "Fehler: kein --content gesetzt und kein stdin. "
                "Beispiel: echo '# Body' | mc vault-write 'Titel' --type lesson",
                file=sys.stderr,
            )
            return 2
        content = sys.stdin.read()

    body: dict = {
        "title": args.title,
        "content": content,
        "type": args.type,
    }
    if args.tags:
        body["tags"] = [t.strip() for t in args.tags.split(",") if t.strip()]
    if args.target:
        body["target"] = args.target
    if args.task_id:
        body["task_id"] = args.task_id
    if args.related:
        body["related_notes"] = [r.strip() for r in args.related.split(",") if r.strip()]
    if args.idempotency_key:
        body["idempotency_key"] = args.idempotency_key

    resp = client.request("POST", "/api/v1/agent/vault/note", body=body)
    _emit(resp)
    return 0


def _add_review_args(p):
    _add_optional_task_id(p)
    _add_pr_args(p)


def _add_pr_args(p):
    # Task 27ab2ef9: Registry-Repo-Karten (task.repo_id) muessen die PR-Nummer
    # beim Uebergang auf review mitschicken — das Backend erstellt dort keinen
    # PR automatisch und blockt sonst den Dispatch mit 400.
    p.add_argument("--pr", dest="pr", type=int, default=None, help="PR-Nummer (nur review) — landet in task.pr_number")
    p.add_argument("--pr-url", dest="pr_url", default=None, help="PR-URL (optional, nur review)")


def _cmd_review(args, client, cfg):
    return _patch_status(client, cfg, "review", pr_number=args.pr, pr_url=args.pr_url)


# ── Reviewer verdicts (approve / reject) ──────────────────────────────────
#
# Thin wrappers over POST /boards/{board_id}/tasks/{task_id}/review
# (backend agent_task_status.agent_review_decision). Give a reviewer agent an
# explicit verb for the two everyday verdicts instead of forcing a raw status
# PATCH: `mc approve` (decision=approve) and `mc reject` (decision=request_changes).
# The backend body requires a non-empty `comment`, so approve supplies a default
# when no --feedback is given; reject hard-requires --feedback locally so the
# author always gets an actionable reason.

_VERB_FEEDBACK_HINT = {
    "reject": ' --feedback "..."',
    "review-note": ' --decision ... --feedback "..."',
}


def _resolve_review_target(args, client, cfg, *, verb: str) -> tuple[str, str]:
    """Return (board_id, task_id) for a review verb — explicitly, never guessed.

    A review verb decides SOMEONE ELSE'S card. The env TASK_ID that poll.sh
    injects is YOUR card, which makes it the wrong default here far more often
    than the right one: a reviewer ran `mc reject` with no argument and hit its
    own round-1 review card — the only card sitting in `review` — which then
    fell `review` -> `inbox` carrying review_decision=changes_requested and
    triggered a pointless correction re-dispatch.

    So: an explicit task-id is taken as given, no questions asked. Without one
    we look at the card the env actually points to and decide whether it can
    possibly be a review target:

      * it carries `source_task_id` -> it IS a review card (delegation_type
        "review"), i.e. the card you are reviewing FROM. Never the target. We
        refuse and name the id it points at, so the next command is a copy-paste
        away — naming a structural reference is not the same as guessing one.
      * it is not in `review` -> a review decision has nothing to act on. Refuse
        and ask for the id.
      * otherwise -> the review-handoff case: handle_review_handoff assigned the
        AUTHOR's card to you and dispatched you on it. The env id is correct and
        this path stays exactly as it was.
    """
    explicit = (getattr(args, "task_id", None) or "").strip()
    board_id, task_id = cfg.require_task_context()
    if explicit:
        return board_id, task_id  # __main__ already folded it into cfg.task_id

    detail = client.request(
        "GET", f"/api/v1/agent/boards/{board_id}/tasks/{task_id}/detail"
    )
    task = detail.get("task") if isinstance(detail, dict) else None
    if not isinstance(task, dict):
        task = detail if isinstance(detail, dict) else {}

    source_task_id = task.get("source_task_id")
    status = task.get("status")

    if source_task_id:
        raise UsageError(
            f"mc {verb} braucht die Task-ID der Karte, die du reviewst.\n"
            f"Deine eigene Karte ({task_id}) ist eine Review-Karte — sie verweist "
            f"per source_task_id auf das Review-Ziel.\n"
            f"Ruf auf:\n"
            f"  mc {verb} {source_task_id}{_VERB_FEEDBACK_HINT.get(verb, '')}"
        )

    if status != "review":
        raise UsageError(
            f"mc {verb} braucht die Task-ID der Karte, die du reviewst.\n"
            f"Deine eigene Karte ({task_id}) steht auf '{status}' — auf ihr gibt es "
            f"nichts zu entscheiden, und geraten wird hier nicht.\n"
            f"Ruf auf:\n"
            f"  mc {verb} <task-id>{_VERB_FEEDBACK_HINT.get(verb, '')}\n"
            f"Ist die Autorenkarte bereits geschlossen, halte dein Urteil mit "
            f"`mc review-note <task-id> --decision ... --feedback \"...\"` fest."
        )

    return board_id, task_id


def _review_decision(args, client, cfg, *, decision: str, comment: str, verb: str):
    board_id, task_id = _resolve_review_target(args, client, cfg, verb=verb)
    resp = client.request(
        "POST",
        f"/api/v1/agent/boards/{board_id}/tasks/{task_id}/review",
        body={"decision": decision, "comment": comment},
    )
    _emit(_require_result(resp, verb=f"mc {verb}"))
    return 0


def _add_review_target_task_id(p):
    """Positional task-id for the review verbs.

    Deliberately NOT _add_optional_task_id: there the env TASK_ID is the right
    default, because those verbs act on your own card. A review verb acts on
    someone else's, so the env id is a fallback only in the one shape where it
    provably is the author's card — see _resolve_review_target.
    """
    p.add_argument(
        "task_id", nargs="?", default=None,
        help=(
            "Task-UUID der Karte, die du reviewst (die des AUTORS). Ohne Angabe "
            "nur gueltig, wenn du per Review-Handoff direkt auf dieser Karte "
            "dispatcht wurdest — sonst bricht der Aufruf mit der noetigen ID ab."
        ),
    )


def _cmd_approve(args, client, cfg):
    """mc approve [--feedback ...] — Review approven (decision=approve)."""
    comment = (getattr(args, "feedback", None) or "").strip() or "Approved."
    return _review_decision(
        args, client, cfg, decision="approve", comment=comment, verb="approve",
    )


def _add_approve_args(p):
    _add_review_target_task_id(p)
    p.add_argument(
        "--feedback",
        default=None,
        help="Optionale Begruendung/Notiz zum Approve (wird als review-comment gespeichert).",
    )


def _cmd_reject(args, client, cfg):
    """mc reject --feedback ... — Changes anfordern (decision=request_changes)."""
    feedback = (getattr(args, "feedback", None) or "").strip()
    if not feedback:
        raise UsageError(
            "mc reject: --feedback ist Pflicht — der Author braucht einen "
            "konkreten Grund, was geaendert werden soll."
        )
    return _review_decision(
        args, client, cfg, decision="request_changes", comment=feedback, verb="reject",
    )


def _add_reject_args(p):
    _add_review_target_task_id(p)
    p.add_argument(
        "--feedback",
        required=True,
        help="Pflicht — was muss der Author aendern? Wird als review-comment gespeichert.",
    )


def _cmd_review_note(args, client, cfg):
    """mc review-note <task-id> --decision ... --feedback ... — Nachzuegler-Review.

    For the case the normal verbs cannot serve: the author's card has already
    left `review` (it is `done`), so POST /review answers 409 and the verdict
    has nowhere formal to go. Seen on PR #500, where a well-argued
    request_changes survived only as a feedback comment because both author
    cards were closed.

    Records the verdict on the author's card — review comment +
    review_decision — and changes NO status. Reopening a closed card stays a
    separate, deliberate act; a late note must not do it by surprise.
    """
    feedback = (getattr(args, "feedback", None) or "").strip()
    if not feedback:
        raise UsageError(
            "mc review-note: --feedback ist Pflicht — ein Nachtrag ohne "
            "Begruendung ist kein Urteil."
        )
    if not (getattr(args, "task_id", None) or "").strip():
        raise UsageError(
            "mc review-note: die Task-ID der reviewten Karte ist Pflicht.\n"
            "  mc review-note <task-id> --decision request_changes --feedback \"...\"\n"
            "Die env-TASK_ID ist deine EIGENE Karte und wird hier nicht geraten."
        )

    board_id, task_id = cfg.require_task_context()
    resp = client.request(
        "POST",
        f"/api/v1/agent/boards/{board_id}/tasks/{task_id}/review-note",
        body={"decision": args.decision, "comment": feedback},
    )
    _emit(_require_result(resp, verb="mc review-note"))
    return 0


def _add_review_note_args(p):
    p.add_argument(
        "task_id", nargs="?", default=None,
        help="Pflicht — Task-UUID der reviewten Karte (NICHT deine eigene).",
    )
    p.add_argument(
        "--decision",
        default="request_changes",
        choices=["approve", "request_changes", "hold"],
        help="Urteil (default: request_changes).",
    )
    p.add_argument(
        "--feedback",
        required=True,
        help="Pflicht — die Begruendung des Nachtrag-Urteils.",
    )


def _cmd_blocked(args, client, cfg):
    if not args.question and not args.description:
        raise UsageError("--question oder --description ist Pflicht bei `mc blocked`.")
    return _patch_status(
        client, cfg, "blocked",
        blocker_type=args.blocker_type,
        blocker_description=args.description,
        blocker_question=args.question,
    )


def _cmd_park(args, client, cfg):
    """mc park <task-id> --note "..." — Task zurueckstellen (Lead-Werkzeug, 08.09.2026).

    Setzt den Task auf `inbox`: das Backend loescht dispatched_at/ack_at/
    attempt-id und gibt den Worker frei; der Task wird spaeter ganz normal
    neu zugestellt (Queue-Drain / Watchdog). Vorher wird die Notiz als
    `handoff`-Kommentar gespeichert, damit der Worker beim naechsten Poll
    sieht, warum er unterbrochen wurde.

    Warum nicht `mc blocked`: blocked = echte Operator-Frage → nach 15 min
    Blocker-Approval beim Operator. Eine Umsortierung ("erst Fix 3b, dann
    ACP") ist keine Frage — sie hat am 08.09.2026 drei Approvals auf einmal
    erzeugt. Fuer den EIGENEN Task des Leads: `mc patch --status waiting`.

    Idempotent (08.09.2026): ist der Task schon `inbox` (Queue-Drain oder
    ein frueherer `mc park`), gibt das Backend auf den PATCH 400 "Inbox →
    Inbox" zurueck — kein echter Fehler, das Ziel ist bereits erreicht.
    Gleiches Muster wie `_cmd_ack`: die Notiz wird trotzdem als Kommentar
    gepostet (das ist der eigentliche Zweck von `mc park`), der PATCH-Fehler
    wird als Erfolg behandelt.
    """
    board_id, task_id = cfg.require_task_context()
    # The status PATCH is guarded by X-Dispatch-Attempt-Id — the header must
    # carry the TARGET task's attempt id, not the lead's own (env). Read it
    # from the task detail and send the requests through a client bound to it.
    detail = client.request("GET", f"/api/v1/agent/boards/{board_id}/tasks/{task_id}/detail")
    target_attempt = (detail or {}).get("dispatch_attempt_id") if isinstance(detail, dict) else None
    if target_attempt and target_attempt != cfg.dispatch_attempt_id:
        from dataclasses import replace as _replace
        client = type(client)(_replace(cfg, dispatch_attempt_id=target_attempt))
        cfg = client.cfg
    already_inbox = isinstance(detail, dict) and detail.get("status") == "inbox"
    client.request(
        "POST",
        f"/api/v1/agent/boards/{board_id}/tasks/{task_id}/comments",
        body={"content": f"Zurueckgestellt: {args.note}", "comment_type": "handoff"},
    )
    if already_inbox:
        _emit({"ok": True, "status": "inbox", "note": "already parked"})
        return 0
    try:
        return _patch_status(client, cfg, "inbox")
    except Exception as e:
        msg = str(e)
        if "Inbox" in msg and "Inbox" in msg.replace("Inbox", "", 1):
            # Idempotent-Success: Task war schon inbox (Race mit Queue-Drain).
            _emit({"ok": True, "status": "inbox", "note": "already parked"})
            return 0
        raise


def _add_park_args(p):
    _add_optional_task_id(p)
    p.add_argument("--note", required=True, help="Pflicht — warum/wie lange zurueckgestellt (wird als handoff-Kommentar gespeichert)")


def _cmd_failed(args, client, cfg):
    board_id, task_id = cfg.require_task_context()
    # Post a comment first so the failure reason is persisted, then flip status.
    client.request(
        "POST",
        f"/api/v1/agent/boards/{board_id}/tasks/{task_id}/comments",
        body={"content": args.reason, "comment_type": "blocker"},
    )
    return _patch_status(client, cfg, "failed")


# ── Finish (Reflection + Status atomic) ───────────────────────────────────
#
# Sparky 2026-05-12 ('Race-Test'): nach 'mc done --reason ...' (argparse error)
# hat er Python-urllib gebaut, 3x 409 (kein X-Dispatch-Attempt-Id-Header) + 2x
# 400 (Pflicht-Reflexion fehlt) — 4:34 Min Kampf. Hauptgrund: er kannte
# `mc comment reflection` nicht und der Dispatch-Prompt erwaehnte die
# Pflicht-Reflexion nicht.
#
# `mc finish` macht beides atomar: Reflexion + Status-Change. Validiert
# lokal die 4 Pflichtfelder und Min-Length BEVOR irgendein HTTP-Call passiert,
# damit Agents nicht erst auf 400-Antworten warten muessen.

# Canonical reflection contract — sourced from the SINGLE in-container source of
# truth (mc_cli/reflection.py), which itself is drift-guarded against
# backend/app/constants.py REFLECTION_REQUIRED_FIELDS. Re-exported here as
# module-level names so existing callers/tests (e.g. monkeypatching
# commands.REFLECTION_MIN_CHARS) keep working.
from . import reflection as _reflection  # noqa: E402
REFLECTION_REQUIRED_FIELDS = _reflection.REFLECTION_REQUIRED_FIELDS
REFLECTION_MIN_CHARS = _reflection.REFLECTION_MIN_CHARS


def _validate_reflection(text: str) -> None:
    """Local validation matching backend/app/services/work_context.enforce_reflection.

    Forgiving (B1): the header check is tolerant via mc_cli.reflection —
    #/##/### level, case-insensitive, optional trailing colon, ü↔ue, and
    English aliases ("What was done", ...) all count. Strict canonical input is
    unaffected. This only additively rescues trivial local-model variance that
    the backend gate (existence + length, no header check) accepts anyway.

    Raises UsageError mit klarem Hinweis bevor der HTTP-Call passiert.
    """
    if not text or not text.strip():
        raise UsageError(
            "Reflexions-Text ist leer. Erwartet: alle 4 Pflichtfelder als `## <Feld>` Headers, "
            f"mind. {REFLECTION_MIN_CHARS} Zeichen total."
        )
    # Detect the literal `\n` shell-escape pitfall FIRST: if the text was passed
    # via `mc finish "## … \n## …"` (no $'…' quoting) bash hands us the two-char
    # sequence `\\n` instead of an actual newline. Backend stores it 1:1 and the
    # comment renders as one unbroken line. Must run BEFORE the field check —
    # with everything on one line the tolerant header matcher can't recognise
    # the headers, so it would otherwise mis-report "fields missing". Heuristic:
    # backslash-n appears AND no real newlines split the required headers.
    has_real_newlines = "\n" in text
    has_literal_escape = "\\n" in text
    if has_literal_escape and not has_real_newlines:
        raise UsageError(
            "Reflexion enthaelt literal `\\n` statt echter Newlines (Shell-Escape-Bug). "
            "Bash interpretiert `\"...\\n...\"` nicht — nutze stattdessen:\n"
            "  $'## Was wurde gemacht\\n...\\n## Was hat funktioniert\\n...'\n"
            "oder ein Heredoc:\n"
            "  mc finish \"$(cat <<'EOF'\n"
            "  ## Was wurde gemacht\n  ...\n  EOF\n  )\""
        )
    missing = _reflection.missing_fields(text)
    if missing:
        raise UsageError(
            f"Reflexion unvollstaendig — fehlende Pflichtfelder: {', '.join(missing)}. "
            f"Erwartet: alle 4 Headers '## <Feld>' im Text."
        )
    if len(text) < REFLECTION_MIN_CHARS:
        raise UsageError(
            f"Reflexion zu kurz ({len(text)} Zeichen, mind. {REFLECTION_MIN_CHARS}). "
            f"Inhalt pro Feld ausfuehrlicher beschreiben."
        )


# Status-Mengen aus backend/app/routers/tasks.py VALID_TRANSITIONS — wenn
# Backend-Werte sich aendern, hier auch aendern. _cmd_finish nutzt das fuer
# die preflight-Validierung damit Agents nicht erst auf 4xx-Antworten warten.
_FINISH_ALLOWED_FROM = frozenset({"in_progress", "review"})

# Wenn die letzte reflection vom selben Agent <= dieses Fenster zurueckliegt,
# behandeln wir den `mc finish` Aufruf als idempotenten Retry (kein zweiter
# Comment) — typisches Symptom des 2026-05-16 DNA-PDF Vorfalls, in dem der
# Researcher 3x reflection postete weil `mc finish` hinter einem PATCH-422
# scheiterte und der Agent es jeweils neu probierte.
_REFLECTION_DEDUP_WINDOW_S = 300


def _agent_base(cfg) -> tuple[str, str, str]:
    """Convenience: (board_id, task_id, agent-scoped task base path)."""
    board_id, task_id = cfg.require_task_context()
    return board_id, task_id, f"/api/v1/agent/boards/{board_id}/tasks/{task_id}"


def _preflight_finish(client: Client, cfg, target_status: str) -> dict:
    """Pruefe alles was der Backend-PATCH danach pruefen wuerde — VOR dem
    POST damit ein erfolgloser Versuch keinen Junk-Comment hinterlaesst.

    Returns:
        dict with `should_post_comment` (bool) und `task` (current task data).
        - should_post_comment=False bedeutet: Task ist schon im Zielstatus
          ODER eine recent reflection vom selben Agent existiert. PATCH wird
          trotzdem versucht, falls Status noch nicht final.

    Raises:
        UsageError mit klarem Hinweis bei Pre-Fail (offene Checklist, falscher
        Status, offene Children). Backend-Antworten werden als Quelle zitiert.
    """
    _, _, base = _agent_base(cfg)

    # 1. Task-Status checken — fail wenn Transition unmöglich ist.
    task = client.request("GET", f"{base}/detail")
    current = task.get("status")

    # Human-Review-Gate: Backend lehnt PATCH auf 'done' mit 400 ab, wenn der
    # Task `human_review_required` traegt (Mark muss selbst abnehmen). Bridge
    # kennt nur den Board-weiten Flag, nicht diesen Per-Task-Flag — darum hier
    # downgraden BEVOR der PATCH versucht wird, statt den Agent gegen die 400
    # laufen zu lassen (Bench-Studio-Vorfall 2026-07-12).
    if target_status == "done" and task.get("human_review_required"):
        target_status = "review"
        print(
            "# Task erfordert Human-Review (Mark) — Status wird auf 'review' statt 'done' gesetzt",
            file=sys.stderr,
        )

    # Idempotenz: wenn Task bereits im Ziel-Status, NICHT erneut posten.
    # Spart Junk-Reflections wenn der Agent `mc finish` zweimal aufruft.
    if current == target_status:
        return {"should_post_comment": False, "task": task, "skip_patch": True, "target_status": target_status}

    if current not in _FINISH_ALLOWED_FROM:
        raise UsageError(
            f"Task-Status ist '{current}' — `mc finish` erwartet 'in_progress' oder 'review'. "
            f"Vermutlich wurde der Task bereits abgeschlossen, gestoppt oder wartet auf Approval."
        )

    # Report-Gate-Vorpruefung: klarer Hinweis VOR dem Statuswechsel statt
    # kryptischer 422 danach. Nicht-blockierend — das Backend entscheidet.
    _warn_report_gate_if_unmet(task, target_status)

    # 2. Checklist-Items: jede Open-Item blockt PATCH mit 422.
    items = client.request("GET", f"{base}/checklist") or []
    if isinstance(items, dict):
        items = items.get("items") or items.get("checklist") or []
    pending = [
        i for i in items
        if (i.get("status") or "").lower() not in ("done", "skipped")
    ]
    if pending:
        preview = ", ".join(
            f"{(i.get('id') or '')[:8]} ({i.get('title') or i.get('label') or '?'})"
            for i in pending[:3]
        )
        more = f" + {len(pending) - 3} weitere" if len(pending) > 3 else ""
        raise UsageError(
            f"{len(pending)} Checklist-Item(s) noch offen: {preview}{more}. "
            f"Erst alle mit `mc checklist done <id>` schliessen, dann `mc finish` erneut."
        )

    # 3. Children-Integritaet: Backend's check_children_complete() wuerde mit
    # 400 ablehnen. Wir koennen kein billiges agent-side endpoint dafuer auf-
    # rufen (kein /tasks/{id}/children agent-scoped) — das laesst sich nicht
    # ohne Backend-Aenderung pruefen. Behandlung passiert dann beim PATCH-
    # Fail-Pfad in _cmd_finish (klare Message statt Generic Exit 1).

    # 4. Idempotenz: kürzliche reflection vom gleichen Agent → skip POST.
    # Verhindert dupe-comments wenn der Agent in einem Retry-Loop landet.
    comments = _fetch_task_comments(client, base)
    own_recent_reflection = _has_recent_self_reflection(
        comments, agent_id=task.get("assigned_agent_id"),
        window_s=_REFLECTION_DEDUP_WINDOW_S,
    )
    return {
        "should_post_comment": not own_recent_reflection,
        "task": task,
        "skip_patch": False,
        "recent_reflection": own_recent_reflection,
        "target_status": target_status,
        "comments": comments,
    }


def _fetch_task_comments(client: Client, base: str) -> list:
    """GET {base}/comments, tolerant gegen Lesefehler — ein fehlgeschlagener
    Read darf einen Preflight nicht mit einer Exception abbrechen (siehe
    ursprüngliche Kommentar-Idempotenz oben: lieber ein gelegentliches
    Duplicate als ein blockierter Abschluss)."""
    try:
        comments = client.request("GET", f"{base}/comments") or []
        if isinstance(comments, dict):
            comments = comments.get("comments") or []
    except Exception:
        comments = []
    return comments


def _has_recent_self_reflection(comments, agent_id, window_s) -> bool:
    """Return True wenn der gleiche Agent in den letzten window_s Sekunden
    bereits eine reflection gepostet hat. Wird genutzt um `mc finish`-Retries
    nicht in Junk-Comments zu verwandeln.

    Bewusst tolerant: ein nicht-parseable Timestamp gilt als 'old' (False),
    fehlender agent_id-Match disqualifiziert. Wir wollen lieber gelegentlich
    ein Duplicate als ein false-positive-skip der einen ehrlichen Retry
    schluckt.
    """
    if not agent_id:
        return False
    import datetime as _dt
    now = _dt.datetime.now(_dt.timezone.utc)
    for c in comments:
        if c.get("comment_type") != "reflection":
            continue
        if (c.get("author_type") or "").lower() != "agent":
            continue
        if str(c.get("author_agent_id") or "") != str(agent_id):
            continue
        ts_raw = c.get("created_at")
        if not ts_raw:
            continue
        try:
            ts = _dt.datetime.fromisoformat(ts_raw.replace("Z", "+00:00"))
        except (TypeError, ValueError):
            continue
        if (now - ts).total_seconds() <= window_s:
            return True
    return False


# `mc finish --needs-decision` — fertige Karte, offene Menschen-Entscheidung.
#
# Vorfall 11.09.2026: eine Karte war um 05:40 fertig (CI gruen, Beweislauf
# bestanden, Reflexion geschrieben) und stand um 08:30 immer noch auf
# `in_progress` — der Worker hatte statt `mc finish` einen Kommentar
# "Zurueckgestellt, wartet auf Rollout-Entscheid" gepostet. Ueber
# `blocked_by_task_id` hing die Elternkarte dadurch auf `blocked`, und gemerkt
# hat es ein Mensch: fuer `in_progress` gibt es keinen Waechter, weil das
# System annimmt, es arbeite jemand daran.
#
# Der Worker hat sich nicht falsch verhalten — ihm fehlte der Weg. "Fertig,
# aber jemand muss entscheiden" war kein Zustand, den die CLI ausdruecken
# konnte. Bewusst KEIN neuer Status dafuer: die Karte schliesst regulaer, die
# Elternkarte wird frei, und die Frage geht zwei Wege gleichzeitig —
#
#   1. als offene Thread-Frage an den Operator (POST /tasks/current/ask, der
#      in #496 gehaertete Weg: eine offene Frage ueberlebt dort eine bereits
#      beendete Karte und wird weiter zugestellt),
#   2. als Kommentar `needs_decision` AN der Karte, damit die Frage auffindbar
#      an ihr haengt statt nur als Meldung zu verpuffen.
#
# Der ask-Endpunkt loest den Task ueber `agent.current_task_id` auf. Nach dem
# PATCH auf `done` ist das fuer einen gewoehnlichen Worker ein 409 — die Frage
# muss also VOR dem Statuswechsel raus. Reihenfolge ist Vertrag, siehe
# tests/test_finish_needs_decision.py.
_NEEDS_DECISION_TO = "mark"
_NEEDS_DECISION_PRIORITY = "high"


def _validate_decision_question(raw: str) -> str:
    """Frage normalisieren — leer ist schlimmer als gar nicht gefragt.

    Eine leere `--needs-decision`-Frage wuerde eine geschlossene Karte mit
    einem inhaltslosen Wartezeichen zuruecklassen: der Operator sieht, dass
    etwas entschieden werden soll, aber nicht was. Darum harter Abbruch,
    lokal und vor jedem HTTP-Call.
    """
    question = (raw or "").strip()
    if not question:
        raise UsageError(
            "--needs-decision braucht eine konkrete Frage. Eine leere Frage ist "
            "schlimmer als keine — der Operator saehe ein Wartezeichen ohne "
            "Inhalt. Beispiel:\n"
            '  mc finish --needs-decision "Rollout heute abend oder erst nach '
            'dem Release?" "<Reflexion>"'
        )
    return question


def _needs_decision_already_posted(comments, question: str) -> bool:
    """Der belastbare Marker fuer 'Frage ist schon draussen': ein
    `needs_decision`-Kommentar AN DER KARTE, der genau diese Frage enthaelt.

    Review-Befund PR #528: der Versand hing vorher an `should_post_comment`
    (dem Reflexions-Dedup) bzw. am `skip_patch`-Kurzschluss (Karte schon im
    Zielstatus) — beides sagt nichts darueber aus, ob DIESE Frage je gestellt
    wurde. Eine fremde/separate Reflexion im 300s-Fenster liess die Frage
    lautlos verpuffen; die Sache selbst (der Kommentar) ist der einzige
    Marker, der nicht taeuscht.
    """
    for c in comments:
        if c.get("comment_type") != "needs_decision":
            continue
        if question in (c.get("content") or ""):
            return True
    return False


def _send_decision_question_if_new(client: Client, cfg, comments, question: str) -> bool:
    """Sendet die Frage nur, wenn noch kein passender `needs_decision`-
    Kommentar auf der Karte haengt. Gibt zurueck, ob in DIESEM Aufruf
    tatsaechlich gesendet wurde (fuer die PATCH-Fail-Fehlermeldung unten)."""
    if _needs_decision_already_posted(comments, question):
        return False
    _post_decision_question(client, cfg, question)
    return True


def _post_decision_question(client: Client, cfg, question: str) -> None:
    """Die Frage auf beide Wege legen: Operator-Thread und Karte.

    Reihenfolge mit Absicht: erst der ask-Endpunkt (der Call, der fehlschlagen
    KANN — 409 ohne aktiven Task, 403 ohne chat:write), danach der Kommentar.
    Faellt der erste um, bricht `mc finish` ab, bevor irgendetwas geschrieben
    wurde — die Karte bleibt offen statt still mit einer verschluckten Frage
    zu schliessen.
    """
    board_id, task_id = cfg.require_task_context()
    client.request(
        "POST",
        "/api/v1/agent/tasks/current/ask",
        body={
            "question": question,
            "blocking": False,  # die Karte schliesst — hier wird nichts geparkt
            "to": _NEEDS_DECISION_TO,
            "priority": _NEEDS_DECISION_PRIORITY,
            "options": None,
            "default": None,
            "deadline": None,
        },
    )
    client.request(
        "POST",
        f"/api/v1/agent/boards/{board_id}/tasks/{task_id}/comments",
        body={
            "comment_type": "needs_decision",
            "content": (
                "**Entscheid offen** — die Arbeit an dieser Karte ist fertig, "
                "die Karte wird geschlossen. Offen ist nur noch eine "
                "menschliche Entscheidung.\n\n"
                f"**Frage an den Operator**\n{question}\n\n"
                "Die Frage liegt zusaetzlich als offene Frage im Thread dieser "
                "Karte. Eine Antwort dort schliesst sie; was aus der "
                "Entscheidung folgt, gehoert auf eine neue Karte."
            ),
        },
    )


def _cmd_finish(args, client, cfg):
    """Reflexion posten + Status auf done (oder review mit --review).

    Anders als die alte Implementierung machen wir jetzt EXPLIZIT pre-flight
    checks (Status, Checklist) BEVOR der POST passiert — eine 422 vom Backend
    fuehrte vorher dazu, dass die Reflexion gepostet, der Status nicht ge-
    aendert wurde, der Agent Exit 1 sah, retried und einen DUPLICATE Comment
    produzierte (siehe 2026-05-16 DNA-PDF Vorfall: 3 reflections in 53 s).

    Idempotenz: wenn eine reflection vom gleichen Agent in den letzten 5 min
    existiert, ueberspringen wir POST und versuchen nur PATCH — der Retry-
    Pfad fuegt keine neuen Comments hinzu.

    PATCH-Fail nach erfolgreichem POST: klare Hinweismeldung (statt nackter
    HTTP-Stacktrace), damit der Agent weiss, dass er mit `mc done` /
    `mc review` separat re-tryen kann.
    """
    _validate_reflection(args.message)
    needs_decision = getattr(args, "needs_decision", None)
    decision_question = (
        _validate_decision_question(needs_decision) if needs_decision is not None else None
    )
    # Normalize recognised headers to canonical German (idempotent on canonical
    # input) so the POSTed reflection — and thus the memory pipeline's lesson
    # extraction — always sees the canonical `## <German>` headers even when the
    # model wrote English/###/ü variants (B1).
    reflection_content = _reflection.normalize_reflection(args.message)
    target_status = "review" if args.review else "done"
    # --force: erst alle offenen Checklist-Items schliessen, dann normaler
    # Preflight (Status + Children). _preflight_finish wuerde sonst mit
    # UsageError "Checklist-Item(s) noch offen" abbrechen.
    if getattr(args, "force", False):
        closed = _force_close_open_checklist(client, cfg)
        if closed:
            print(f"# --force: {closed} offene Checklist-Item(s) auf done gesetzt", file=sys.stderr)
    pre = _preflight_finish(client, cfg, target_status)
    # Preflight kann den Zielstatus downgraden (done -> review bei
    # human_review_required) — ab hier IMMER den adjustierten Wert nutzen.
    target_status = pre.get("target_status", target_status)

    # Die Frage haengt an einer EIGENEN Bedingung (existiert bereits ein
    # `needs_decision`-Kommentar mit genau dieser Frage?), nicht am
    # Reflexions-Dedup und nicht am `skip_patch`-Kurzschluss — Review-Befund
    # PR #528: beide vorherigen Gates konnten die Frage lautlos schlucken,
    # waehrend die Karte trotzdem schliesst. Laeuft VOR dem skip_patch-Return
    # und VOR der Reflexion, damit die Reihenfolge (ask → Karten-Kommentar →
    # Reflexion → PATCH) fuer den Fall erhalten bleibt, in dem beides noch
    # aussteht.
    if decision_question:
        if pre.get("skip_patch"):
            # Preflight ist hier frueh zurueckgekehrt (kein PATCH noetig) und
            # hat darum noch keine Comments geholt — extra Read, NUR wenn
            # tatsaechlich eine Frage im Spiel ist (sonst bleibt der reine
            # No-Op-Pfad unveraendert: ein GET, sonst nichts).
            _, _, base = _agent_base(cfg)
            comments_for_question = _fetch_task_comments(client, base)
        else:
            comments_for_question = pre.get("comments", [])
        _send_decision_question_if_new(client, cfg, comments_for_question, decision_question)

    if pre.get("skip_patch"):
        # Task ist schon im Ziel-Status — PATCH und Reflexion bleiben aus,
        # klares Signal. Die Frage (falls noetig) ist oben bereits raus.
        print(f"# Task ist bereits in Status '{target_status}', nichts zu tun")
        return 0

    if pre["should_post_comment"]:
        board_id, task_id = cfg.require_task_context()
        client.request(
            "POST",
            f"/api/v1/agent/boards/{board_id}/tasks/{task_id}/comments",
            body={"comment_type": "reflection", "content": reflection_content},
        )
    else:
        # Eine recent reflection vom gleichen Agent gibt es schon — wir laufen
        # vermutlich im Retry-Pfad. Kein zweiter Comment, nur Status-PATCH.
        print(
            "# recent reflection vom selben Agent gefunden "
            f"(< {_REFLECTION_DEDUP_WINDOW_S}s) — skip POST, nur Status-PATCH"
        )

    try:
        return _patch_status(
            client, cfg, target_status, reviewer=getattr(args, "reviewer", None),
        )
    except Exception as exc:
        # Comment ist ggf. schon im Audit-Trail. Klare Message zum recovery
        # statt nacktem HTTP-Stacktrace, damit der Agent weiss was zu tun ist.
        extra = (
            "\n# Die Frage ist bereits gestellt (Thread + Karten-Kommentar) — "
            "NICHT erneut `--needs-decision` aufrufen."
            if decision_question else ""
        )
        if pre["should_post_comment"]:
            print(
                f"# Reflexion wurde gepostet, aber Status-PATCH fehlgeschlagen: {exc}\n"
                f"# Retry NUR den Status (kein neuer Comment) mit:\n"
                f"#   mc {'review' if target_status == 'review' else 'done'}{extra}",
                file=sys.stderr,
            )
        elif decision_question:
            print(
                f"# Status-PATCH fehlgeschlagen: {exc}\n"
                f"# Retry NUR den Status mit:\n"
                f"#   mc {'review' if target_status == 'review' else 'done'}{extra}",
                file=sys.stderr,
            )
        raise


def _add_finish_args(p):
    _add_optional_task_id(p)
    p.add_argument(
        "message",
        help=(
            "Reflexions-Text mit 4 Pflicht-Headers: '## Was wurde gemacht\\n...\\n"
            "## Was hat funktioniert\\n...\\n## Was war unklar\\n...\\n"
            "## Lesson für Agent-Memory\\n...'"
        ),
    )
    p.add_argument(
        "--review",
        action="store_true",
        help="Status auf 'review' statt 'done' setzen (Code/API/Security-Tasks).",
    )
    p.add_argument(
        "--force",
        action="store_true",
        help=(
            "Offene Checklist-Items automatisch auf done setzen bevor `mc finish` "
            "den Task schliesst. Ohne --force bricht der Pre-Flight mit UsageError ab "
            "wenn Items offen sind."
            + _FORCE_PROOF_GATE_NOTE
        ),
    )
    p.add_argument("--reviewer", metavar="NAME", help=_REVIEWER_HELP)
    p.add_argument(
        "--needs-decision",
        dest="needs_decision",
        metavar="FRAGE",
        help=(
            "Die Arbeit ist fertig, offen ist nur noch eine menschliche "
            "Entscheidung: schliesst die Karte GANZ NORMAL (Reflexionspflicht "
            "unveraendert) und legt die Frage an den Operator — als offene Frage "
            "im Thread der Karte und als Kommentar an der Karte. Kein neuer "
            "Status, kein Liegenlassen. Leere Frage wird abgelehnt."
        ),
    )


def _add_optional_task_id(p):
    """Optional positional task-id für status commands. poll.sh injiziert
    TASK_ID per env, aber `mc ack <task-id>` ist ein verbreitetes
    Bedien-Muster (Boss live-bug 2026-04-25: 'unrecognized arguments').
    Wenn uebergeben: __main__ ueberschreibt cfg.task_id mit diesem Wert.
    """
    p.add_argument(
        "task_id", nargs="?", default=None,
        help="Optional: Task-UUID (default: TASK_ID env-var von poll.sh)",
    )


def _add_blocked_args(p):
    _add_optional_task_id(p)
    p.add_argument("--question", help="Konkrete Frage an den Operator")
    p.add_argument("--description", help="Was ist das Problem?")
    p.add_argument(
        "--blocker-type",
        dest="blocker_type",
        choices=[
            "missing_info", "technical_problem", "decision_needed",
            "permission_needed", "dependency_blocked", "other",
        ],
        default="other",
    )


def _add_failed_args(p):
    _add_optional_task_id(p)
    p.add_argument("--reason", required=True, help="Kurze Fehlerursache")


# ── Comments ──────────────────────────────────────────────────────────────

# Delivered comment_types — gehen ueber /me/poll an den assigned Worker (siehe
# backend/app/comment_types.py DELIVERABLE_SYSTEM_TYPES). Routine-Types
# (message/progress/checkpoint) bleiben Audit-only.
DELIVERED_COMMENT_TYPES = frozenset({
    "blocker", "feedback", "handoff", "resolution",
    "subtask_completed", "install_completed", "install_failed",
})

COMMENT_TYPES = [
    # delivered → assigned Worker wacht via /me/poll auf
    "handoff", "blocker", "feedback", "resolution",
    # silent / audit-only
    "message", "progress", "evidence", "next", "reflection", "report_back",
]


def _cmd_comment(args, client, cfg):
    # Guard against the 2026-05-17 Researcher-Bug: agents sometimes wrap their
    # content in {"content": "..."} JSON because they imagine the CLI needs an
    # envelope. The CLI takes plain text. Detect + refuse early with a useful
    # hint so the agent retries with the real text on the next turn.
    stripped = args.message.strip()
    if stripped.startswith("{") and stripped.endswith("}") and '"content"' in stripped:
        try:
            import json as _json
            payload = _json.loads(stripped)
            if isinstance(payload, dict) and "content" in payload:
                raise UsageError(
                    "mc comment: content sieht aus wie JSON-Envelope "
                    '({"content": "..."}). Schick den Markdown direkt: '
                    '`mc comment ' + args.type + ' "<text>"`. Nicht json.dumps drumrum.'
                )
        except _json.JSONDecodeError:
            pass  # nicht valid JSON → durchlassen, kein false-positive

    # --task-id (W5-C): board-agnostic path, fuer Board Leads/Orchestratoren
    # (Scope tasks:manage) OHNE aktiven Task — poll.sh raeumt TASK_ID/BOARD_ID
    # aus der Env sobald der letzte Task endet, `cfg.require_task_context()`
    # waere hier also blind. Der Task selbst traegt board_id server-seitig;
    # das Backend prueft dort Agent.board_id == Task.board_id (403 statt
    # stillem Schreiben anderswo, wenn die Karte nicht zum eigenen Board
    # gehoert — und 403 "Missing scopes" wenn der Scope fehlt).
    if getattr(args, "task_id", None):
        resp = client.request(
            "POST",
            f"/api/v1/agent/tasks/{args.task_id}/comments",
            body={"comment_type": args.type, "content": args.message},
        )
    else:
        board_id, task_id = cfg.require_task_context()
        resp = client.request(
            "POST",
            f"/api/v1/agent/boards/{board_id}/tasks/{task_id}/comments",
            body={"comment_type": args.type, "content": args.message},
        )
    # Bug 9 (2026-05-13): Backend liefert `delivery_hint` mit wenn ein
    # `message`-Comment auf einem fremden assigned Task gepostet wurde
    # (silent-fail-Warnung). _emit gibt bei id-Responses nur die id auf stdout
    # aus → wir muessen die Hint hier separat auf stderr loggen, sonst
    # uebersieht der Agent sie.
    if isinstance(resp, dict) and resp.get("delivery_hint"):
        import sys as _sys
        print(f"⚠ delivery_hint: {resp['delivery_hint']}", file=_sys.stderr)
    _emit(resp)
    return 0


def _add_comment_args(p):
    type_help = (
        "Comment-Typ. DELIVERED (Worker wacht auf): handoff, blocker, "
        "feedback, resolution. AUDIT-only (silent): message, progress, "
        "evidence, next, reflection, report_back."
    )
    p.add_argument("type", choices=COMMENT_TYPES, help=type_help)
    p.add_argument("message", help="Inhalt")
    p.add_argument(
        "--task-id", dest="task_id", default=None,
        help="Fremde Karte kommentieren, auch ohne eigenen aktiven Task "
             "(Board Lead/Orchestrator, Scope tasks:manage). Aus dem Chat "
             "geht eine Antwort (`message`) mit tasks:write; sie zaehlt nicht "
             "als Aktivitaet des Laufs. Ohne --task-id geht's wie bisher auf "
             "den aktiven Task.",
    )


# ── Checklist ─────────────────────────────────────────────────────────────

def _resolve_checklist_item_id(client: Client, base: str, item_id: str) -> str:
    """Resolve a full or prefix UUID for a checklist item.

    Verifies the item exists in the current task's checklist before returning
    (catches the 2026-05-17 case where the model hallucinates a UUID — instead
    of a generic backend-404 the agent gets a useful list of real open IDs).
    Raises UsageError on zero or ambiguous matches.
    """
    items = client.request("GET", base) or []
    if isinstance(items, dict):
        items = items.get("items") or items.get("checklist") or []
    matches = [i for i in items if str(i.get("id", "")).startswith(item_id)]
    if not matches:
        # Provide a list of OPEN items so the agent can self-recover.
        open_items = [
            f"{str(i.get('id', ''))[:8]}…  {i.get('title') or i.get('label') or '?'}"
            for i in items
            if (i.get("status") or "").lower() not in ("done", "skipped")
        ]
        listing = ("\n  - " + "\n  - ".join(open_items[:8])) if open_items else " (keine offenen Items)"
        raise UsageError(
            f"Kein Checklist-Item mit ID '{item_id}' gefunden. "
            f"Offene Items:{listing}\n"
            f"Tipp: Nutze `mc checklist list` für alle IDs, dann "
            f"`mc checklist done <id-prefix>` mit den ersten 8 Hex-Stellen."
        )
    if len(matches) > 1:
        ids = ", ".join(str(m["id"])[:12] for m in matches)
        raise UsageError(f"Präfix '{item_id}' ist nicht eindeutig — passt auf: {ids}")
    return str(matches[0]["id"])


def _cmd_checklist(args, client, cfg):
    board_id, task_id = cfg.require_task_context()
    base = f"/api/v1/agent/boards/{board_id}/tasks/{task_id}/checklist"

    # Default to "list" wenn kein subcommand angegeben — verhindert das
    # 2026-05-17 Pattern wo der Agent `mc checklist` ohne Args ruft als
    # Recovery-Versuch und argparse Exit 2 wirft (kryptisch).
    action = args.action or "list"

    if action == "add":
        # Several titles in one call (`mc checklist add "A" "B"`) go out as
        # ONE bulk request, in order; one title is unchanged.
        titles = args.title if isinstance(args.title, list) else [args.title]
        body = {"items": [{"title": t, "sort_order": args.order + i} for i, t in enumerate(titles)]}
        resp = client.request("POST", base, body=body)
        _emit(resp)
    elif action == "done":
        item_id = _resolve_checklist_item_id(client, base, args.item_id)
        resp = client.request("PATCH", f"{base}/{item_id}", body={"status": "done"})
        _emit(resp)
    elif action == "skip":
        # 2026-07-08: an agent can hit a checklist item it physically cannot
        # do (a live Vercel deploy needing npm/node = a Deployer's job, not
        # an omp agent's). Before this the only options were `done` (a lie)
        # or leaving `mc finish` blocked forever. Reuses the existing
        # `skipped` status — `_preflight_finish` already treats it as
        # non-blocking, no backend change needed.
        item_id = _resolve_checklist_item_id(client, base, args.item_id)
        resp = client.request("PATCH", f"{base}/{item_id}", body={"status": "skipped"})
        _emit(resp)
        if getattr(args, "reason", None):
            board_id, task_id = cfg.require_task_context()
            client.request(
                "POST",
                f"/api/v1/agent/boards/{board_id}/tasks/{task_id}/comments",
                body={
                    "comment_type": "progress",
                    "content": f"Checklist-Item {item_id} skipped: {args.reason}",
                },
            )
    elif action == "list":
        resp = client.request("GET", base)
        _emit(resp)
    else:
        raise UsageError(f"Unbekannte checklist action: {action}")
    return 0


def _add_checklist_args(p):
    sub = p.add_subparsers(dest="action", required=False)
    p_add = sub.add_parser("add", help="Item(s) hinzufügen — mehrere Titel = mehrere Items")
    p_add.add_argument("title", nargs="+")
    p_add.add_argument("--order", type=int, default=0)
    p_done = sub.add_parser("done", help="Item als erledigt markieren")
    p_done.add_argument("item_id")
    p_skip = sub.add_parser(
        "skip", help="Item ueberspringen (z.B. out-of-role, nicht durch diesen Agent erledigbar)"
    )
    p_skip.add_argument("item_id")
    p_skip.add_argument("--reason", default=None, help="Grund, wird als Comment gepostet")
    sub.add_parser("list", help="Aktuelle Checklist zeigen")


# ── Clarification / Help / Deliverable / Memory ──────────────────────────

def _cmd_question(args, client, cfg):
    if not cfg.board_id or not cfg.task_id:
        # `mc question` blockiert IMMER die aktive Karte (Approval-Flow) —
        # ohne eine gibt es nichts zu blockieren, das bleibt so (W5-C: kein
        # Umbau der Zustellung). Aber statt des generischen "TASK_ID/BOARD_ID
        # fehlen"-Fehlers (der einen Board Lead zwischen zwei Karten nur
        # verwirrt) zeigt der Fehler hier den Weg, der ohne aktiven Task
        # tatsaechlich funktioniert.
        raise UsageError(
            "mc question braucht eine aktive Karte zum Blockieren — ohne "
            "aktiven Task nutze `mc ask \"<Frage>\"` stattdessen (erreicht "
            "den Operator auch ohne aktiven Task, Scope tasks:manage)."
        )
    board_id, _ = cfg.require_task_context()
    options = [o.strip() for o in args.options.split(",")] if args.options else None
    resp = client.request(
        "POST",
        f"/api/v1/agent/boards/{board_id}/clarification",
        body={"question": args.question, "options": options},
    )
    _emit(resp)
    return 0


def _add_question_args(p):
    p.add_argument("question")
    p.add_argument("--options", help="Komma-separierte Antwort-Optionen")


def _cmd_ask(args, client, cfg):
    """mc ask — thread-native question (Task 7, Interaction Model 2.0).

    Non-blocking (default): postet die Frage auf den Task-Thread, Agent
    arbeitet weiter. --blocking: zusaetzlich Status -> waiting (Session
    bleibt am Leben, pausiert bis Antwort) — siehe `mc patch`/Task 6.
    No board_id noetig: haengt am aktuellen Task des Agents.
    """
    options = [o.strip() for o in args.options.split(",")] if args.options else None
    question = resolve_text_arg(args.question, verb="ask")
    resp = client.request(
        "POST",
        "/api/v1/agent/tasks/current/ask",
        body={
            "question": question,
            "blocking": args.blocking,
            "to": args.to,
            "priority": args.priority,
            "options": options,
            "default": args.default,
            "deadline": args.deadline,
        },
    )
    _emit(resp)
    return 0


def _cmd_msg(args, client, cfg):
    """mc msg — plain non-question message on a thread (Task 8).

    Posts status/decision/progress notes. Questions carry awaiting-semantics
    and go through `mc ask` instead — both endpoints reject
    message_type="question".

    Without `--thread` this posts on the current task's thread; with no active
    task the backend falls back to the agent's DM thread (the general chat), so
    a message addressed there can be answered. `--thread <id>` — the id printed
    in every `mc inbox` footer — targets one conversation explicitly, which is
    what to use when a reply must land in a thread other than the current task.
    """
    text = resolve_text_arg(args.text, verb="msg")
    attach = getattr(args, "attach", None)
    if attach:
        # Datei-Anhang direkt in den Thread (Gruppenchat, DM, Task) — der
        # Weg fuer Screenshots/Mockups. Live-Befund 07.09.2026: in Gruppen
        # gab es keinen Datei-Kanal (kein Slack-Spiegel, References read-only).
        # Upload zuerst, dann die Nachricht mit der `[Anhang: <pfad>]`-Zeile,
        # die das Frontend als Bild-/Datei-Kachel zeigt (wie beim Operator).
        if getattr(args, "vault_path", None):
            raise UsageError("--attach und --vault-path schliessen sich aus.")
        if not getattr(args, "thread", None):
            raise UsageError(
                "--attach braucht --thread <id> (die ID steht im `mc inbox`-Footer)."
            )
        if not os.path.isfile(attach):
            raise UsageError(f"Anhang nicht gefunden: {attach}")
        uploaded = client.upload(
            f"/api/v1/agent/threads/{args.thread}/attachment", attach
        )
        text = f"{text}\n[Anhang: {uploaded['path']}]"
    if getattr(args, "thread", None):
        path = f"/api/v1/agent/threads/{args.thread}/messages"
    else:
        path = "/api/v1/agent/tasks/current/messages"
    body = {"body": text, "message_type": args.type}
    if getattr(args, "vault_path", None):
        # Datei-Anhang via Vault-Wrapper (aus `mc vault-search`). Der Anhang
        # reist ueber den Chat-Spiegel (Slack-Upload/Telegram-sendDocument);
        # der Thread-Verlauf bekommt eine sichtbare 📎-Zeile.
        body["vault_path"] = args.vault_path
    resp = client.request("POST", path, body=body)
    _emit(resp)
    return 0


def _cmd_group_doc(args, client, cfg):
    """mc group-doc — das lebende Ergebnis-Dokument einer Gruppe schreiben.

    Nur der Lead der Gruppe darf das (das Backend antwortet allen anderen mit
    403). Der Weg fuehrt bewusst ueber die API und nicht ueber die Datei: der
    References-Mount ist in den Agenten-Containern read-only — der Lead kann
    das Dokument lesen, aber nicht schreiben (live belegt 21.08.2026).

    Der Text kommt aus einer Datei (--file) oder von stdin ('-'), weil ein
    Ergebnis-Dokument regelmaessig laenger ist, als eine Kommandozeile traegt.
    Geschrieben wird immer der VOLLSTAENDIGE neue Stand; die Datei wird ersetzt.
    """
    if getattr(args, "file", None):
        content = pathlib.Path(args.file).read_text(encoding="utf-8")
    else:
        content = resolve_text_arg(args.text, verb="group-doc")
    resp = client.request(
        "PUT",
        f"/api/v1/agent/groups/{args.group_id}/document",
        body={"content": content},
    )
    _emit(_require_result(resp, verb="mc group-doc"))
    return 0


def _add_group_doc_args(p):
    p.add_argument("group_id", help="ID der Gruppe (steht im Synthese-Auftrag)")
    p.add_argument(
        "text", nargs="?", default="-",
        help="Dokument-Text, oder '-' fuer stdin (Heredoc/Pipe). Alternativ --file.",
    )
    p.add_argument(
        "--file", dest="file", default=None,
        help="Datei, deren Inhalt als neues Ergebnis-Dokument geschrieben wird.",
    )


def _add_msg_args(p):
    p.add_argument(
        "text",
        help="Nachrichtentext, oder '-' um ihn von stdin zu lesen "
             "(Heredoc/Pipe — fuer lange oder mehrzeilige Texte).",
    )
    p.add_argument(
        "--type", dest="type", default="message",
        choices=("message", "status", "decision"),
        help="Nachrichtentyp (default: message). Fragen -> `mc ask` statt `mc msg`.",
    )
    p.add_argument(
        "--thread", dest="thread", default=None,
        help="Thread-ID (aus dem `mc inbox`-Footer) — Antwort geht in genau "
             "diesen Thread statt in den des aktuellen Tasks.",
    )
    p.add_argument(
        "--vault-path", dest="vault_path", default=None, metavar="WRAPPER_PFAD",
        help="Optional: Datei anhaengen — Vault-Wrapper-Pfad aus "
             "`mc vault-search` (z.B. 'wrappers/files/x.md'). Die Datei geht "
             "in den Chat-Thread mit (Slack/Telegram).",
    )
    p.add_argument(
        "--attach", dest="attach", default=None, metavar="DATEI",
        help="Optional: Datei (Screenshot, Mockup, PDF …) direkt in den Thread "
             "haengen — z.B. aus /workspace. Braucht --thread; im Chat erscheint "
             "eine Bild-/Datei-Kachel. Nicht zusammen mit --vault-path.",
    )


def _session_mode(cfg) -> bool:
    return isinstance(getattr(cfg, "comms_session_file", None), str)


def _session_inbox(client, *, peek: bool = False) -> int:
    """`mc inbox` for a terminal session (ADR-100): its own inbox, then ack.
    `--peek` shows without acking (the hook counts what waits this way)."""
    resp = client.request("GET", "/api/v1/agent/comms/inbox") or {}
    messages = resp.get("messages") or []
    if not messages:
        print("Keine neuen Nachrichten.")
        return 0
    blocks = []
    for m in messages:
        sender = m.get("from") or "?"
        blocks.append(
            f"{m.get('body') or ''}\n\n[thread {m.get('thread_id')} · seq {m.get('seq')} · von {sender}"
            f" · antworten: mc send {sender} \"…\"]"
        )
    print("\n\n---\n\n".join(blocks))
    if peek:
        return 0
    for tid, max_seq in (resp.get("threads") or {}).items():
        try:
            client.request("POST", "/api/v1/agent/comms/inbox/ack", body={"thread_id": tid, "seq": max_seq})
        except Exception as e:  # noqa: BLE001 — best-effort ack, next pull redelivers
            print(f"mc inbox: ack fuer thread {tid} fehlgeschlagen: {e}", file=sys.stderr)
    return 0


_SESSION_FRAME_RE = re.compile(r"^\[Message from (\S+) \(")


def _session_sender_address(body: str) -> str:
    """The sender's address from the comms frame line, else a placeholder."""
    m = _SESSION_FRAME_RE.match(body.splitlines()[0] if body else "")
    return m.group(1) if m else "<address>"


def _cmd_inbox(args, client, cfg):
    """mc inbox — Nudge+Pull: neue Thread-Nachrichten abholen + acken (W2.1).

    Pull-Zustellung: der API-Abruf IST die Zustellung. poll.sh pastet im
    nudge-Modus nur noch einen Weckruf (📬); der Agent holt den Inhalt hiermit
    selbst. Druckt jede Nachricht im selben Format das poll.sh frueher gepastet
    hat (inkl. `[thread … · seq …]`-Footer) und ackt danach pro Thread das
    hoechste gelieferte seq — erst der POST /me/inbox/ack konsumiert die
    Nachricht server-seitig (kein Bildschirm-Heuristik-Ack mehr).
    """
    if _session_mode(cfg):
        return _session_inbox(client, peek=bool(getattr(args, "peek", False)))
    resp = client.request("GET", "/api/v1/agent/me/inbox") or {}
    messages = resp.get("messages") or []
    threads = resp.get("threads") or {}
    if not messages:
        print("Keine neuen Nachrichten.")
        return 0

    blocks = []
    for m in messages:
        footer = (
            f"[thread {m.get('thread_id')} · seq {m.get('seq')} · "
            f"von {m.get('sender', '?')} · typ {m.get('message_type', '?')}]"
        )
        block = f"# Neue Nachricht (Interaction 2.0)\n\n{m.get('body') or ''}\n\n{footer}"
        if m.get("thread_kind") == "session":
            # Session conversation (ADR-100): written only through the send
            # path (brake, limits). `mc msg --thread` into it is refused with
            # 409 — live finding 2026-11-22, an agent tried exactly that.
            sender_addr = _session_sender_address(m.get("body") or "")
            block += (
                "\n\nSession-Gespräch mit einem anderen Agenten — antworten: "
                f"`mc send {sender_addr} \"…\"` (nicht `mc msg --thread`)."
            )
        elif m.get("thread_kind") == "group":
            # Gruppen-Thread ohne Rundenbrief (Operator-@-Mention): die
            # Raum-Regeln liegen im Referenz-Doc, nicht in der SOUL.
            block += (
                "\n\nGruppenchat — Regeln: `mc docs groupchat` (kurz und "
                "verständlich im Raum, Details als Dokument: "
                f"`mc msg --thread {m.get('thread_id')} --attach <datei> \"…\"`)."
            )
        blocks.append(block)
    print("\n\n---\n\n".join(blocks))

    # Ack pro Thread das hoechste gelieferte seq (Pull = Zustellung). Fehlschlag
    # bei einem Thread darf die uebrigen nicht blockieren — idempotent, der
    # naechste `mc inbox` liefert Nicht-geacktes ohnehin erneut.
    for tid, max_seq in threads.items():
        try:
            client.request(
                "POST", "/api/v1/agent/me/inbox/ack",
                body={"thread_id": tid, "seq": max_seq},
            )
        except Exception as e:  # noqa: BLE001 — best-effort ack, report + continue
            print(f"mc inbox: ack fuer thread {tid} fehlgeschlagen: {e}", file=sys.stderr)
    return 0


def _cmd_box(args, client, cfg):
    """mc box status — box facts, read-only (ADR-100).

    Answers "is box X free?" from MC itself: per GPU box a verdict
    (free / busy / not_serving / unknown) with its reasons, then each engine
    with model, running requests and switch lock. `not_serving` is never
    "free": during a hand test the engine is stopped by hand.

      mc box status            # all boxes
      mc box status <slug>     # one box
      mc box status --json     # the raw answer
    """
    resp = client.request("GET", "/api/v1/agent/boxes/status") or {}
    boxes = resp.get("boxes") or []
    slug = getattr(args, "slug", None)
    if slug:
        boxes = [b for b in boxes if b.get("slug") == slug]
        if not boxes:
            print(f"mc box status: no box '{slug}' (see `mc box status` for all boxes)")
            return 1
    if getattr(args, "json", False):
        print(json.dumps(resp if not slug else {**resp, "boxes": boxes}, indent=2, default=str))
        return 0
    if not boxes:
        print("No GPU box with an engine is registered in MC.")
        return 0

    blocks = []
    for b in boxes:
        reasons = ", ".join(b.get("reasons") or []) or "-"
        recovery = "auto-recovery on" if b.get("auto_recovery") else "auto-recovery off"
        lines = [f"{b.get('slug')} ({b.get('display_name')}): {b.get('verdict')} — {reasons} · {recovery}"]
        head = b.get("head")
        if head:
            lines.append(f"  head working: run {head.get('run_id')} · {head.get('harness')} · task {head.get('task_id')}")
        for rt in b.get("runtimes") or []:
            running = rt.get("running_requests")
            running_txt = "running ?" if running is None else f"running {running}"
            lock = f"switch lock {rt.get('switch_lock')}"
            if rt.get("load_unknown_reason"):
                lock += f" ({rt['load_unknown_reason']})"
            line = (
                f"  - {rt.get('slug')} [{rt.get('role')}] model {rt.get('model') or '-'} · "
                f"engine {rt.get('engine')} · {running_txt} · {lock}"
            )
            served = rt.get("served_model")
            if served and served != rt.get("model"):
                line += f" · serves {served}"
            switching = rt.get("switching")
            if switching:
                line += f" · switching ({switching.get('phase')}, {switching.get('source')})"
            if rt.get("checked_at"):
                line += f" · checked {rt['checked_at']}"
            lines.append(line)
        blocks.append("\n".join(lines))
    print("\n\n".join(blocks))
    return 0


def _add_box_args(p):
    sub = p.add_subparsers(dest="action", required=False)
    p_status = sub.add_parser("status", help="Box facts: engine, model, running requests, switch lock (read-only)")
    p_status.add_argument("slug", nargs="?", default=None, help="Only this box (host slug)")
    p_status.add_argument("--json", action="store_true", help="Print the raw answer")


# ── Web search (SearXNG via MC) ───────────────────────────────────────────

SEARCH_MAX_RESULTS = 20  # same cap as routers/search.py MAX_RESULTS


def _search_n(raw: str) -> int:
    try:
        n = int(raw)
    except ValueError:
        raise argparse.ArgumentTypeError(f"--n must be a number, got {raw!r}")
    if not 1 <= n <= SEARCH_MAX_RESULTS:
        raise argparse.ArgumentTypeError(f"--n must be 1-{SEARCH_MAX_RESULTS}, got {n}")
    return n


def _add_search_args(p):
    p.add_argument("words", nargs="+", help="What to search for (no private data)")
    p.add_argument("--lang", default=None, help="Result language, e.g. de or en (default: engine decides)")
    p.add_argument("--n", type=_search_n, default=8, help=f"Number of results, 1-{SEARCH_MAX_RESULTS} (default 8)")
    p.add_argument("--json", action="store_true", help="Print the raw answer")


def _cmd_search(args, client, cfg):
    """mc search — web search through MC (GET /api/v1/search -> SEARCH_URL).

    The agent needs no route to the engine; MC holds its address.
    """
    words = " ".join(" ".join(args.words).split())
    if not words:
        raise UsageError("the search text is empty")
    query = {"q": words, "n": args.n}
    if args.lang:
        query["lang"] = args.lang
    resp = client.request("GET", "/api/v1/search", query=query)
    if args.json:
        print(json.dumps(resp, indent=2, default=str))
        return 0
    results = (resp or {}).get("results") or []
    if not results:
        print(f"No results for '{words}'. Try other words.")
        return 0
    print(f"{len(results)} results for '{words}':")
    for i, item in enumerate(results, 1):
        print(f"{i}. {item.get('title') or item.get('url')}")
        print(f"   {item.get('url')}")
        if item.get("snippet"):
            print(f"   {item['snippet']}")
    print("Cite the url of every fact you use from these results.")
    return 0


# ── Talking across harnesses (ADR-100) ────────────────────────────────────

_NAME_CLEAN = re.compile(r"[^a-z0-9._-]+")


def _name_part(raw: str) -> str:
    """A safe address part: last path segment, lower case, letters / digits /
    . _ - only, at most 40 characters."""
    base = (raw or "").rstrip("/").split("/")[-1].strip().lower()
    clean = _NAME_CLEAN.sub("-", base).strip("-.")[:40]
    return clean or "unknown"


def _post_with_token(cfg, path: str, body: dict, token: str):
    from dataclasses import replace
    return Client(replace(cfg, agent_token=token)).request("POST", path, body=body)


def _write_session_file(path: str, data: dict) -> None:
    folder = os.path.dirname(os.path.abspath(path))
    os.makedirs(folder, mode=0o700, exist_ok=True)
    tmp = f"{path}.tmp"
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        json.dump(data, f)
    os.chmod(tmp, 0o600)
    os.replace(tmp, path)


def _cmd_hello(args, client, cfg):
    """mc hello — enroll this terminal session with a guest card (ADR-100).

    The operator issues the card in MC. The card only enrolls; MC answers
    with this session's own token (only comms:talk, expires with the card),
    written to --session-file (mode 0600). Address: harness@machine:folder.
    """
    card = args.card or os.environ.get("MC_GUEST_CARD", "")
    card_file = args.card_file
    if not card and not card_file:
        # Same default as the hook and the README: ~/.mc/comms/guest-card.
        default = os.environ.get("MC_GUEST_CARD_FILE") or os.path.join(
            os.path.expanduser("~"), ".mc", "comms", "guest-card")
        if os.path.isfile(default):
            if os.stat(default).st_mode & 0o077:
                raise UsageError(f"guest card {default} is readable by others: chmod 600 it")
            card_file = default
    if card_file:
        try:
            card = pathlib.Path(card_file).read_text(encoding="utf-8").strip()
        except OSError as e:
            raise UsageError(f"guest card file not readable: {e}")
    if not card:
        raise UsageError("no guest card: --card-file <file>, --card <token> or MC_GUEST_CARD")
    session_file = args.session_file or os.environ.get("MC_COMMS_SESSION_FILE")
    if not session_file:
        raise UsageError("no session file: --session-file <path> or MC_COMMS_SESSION_FILE")
    import socket
    body = {
        "harness": _name_part(args.harness),
        "machine": _name_part(args.machine or socket.gethostname().split(".")[0]),
        "folder": _name_part(args.folder or os.getcwd()),
    }
    from .config import read_session_file

    resp = _require_result(_post_with_token(cfg, "/api/v1/agent/comms/hello", body, card), verb="hello")
    _write_session_file(session_file, {
        "token": resp["token"],
        "address": resp["address"],
        "expires_at": resp.get("expires_at"),
        "api_url": cfg.api_url,
        "state": {"listening": True, "busy": False, "task": None, "accept": "accept"},
    })
    print(f"{resp['address']} · expires {resp.get('expires_at')}")
    if args.keepalive_pid:
        loop_pid = _spawn_keepalive(session_file, args.keepalive_pid)
        data = read_session_file(session_file)
        _write_session_file(session_file, {**data, "keepalive_pid": loop_pid})
    return 0


def _spawn_keepalive(session_file: str, pid: int) -> int:
    """Background sign of life every 30 s while the owning process lives."""
    import subprocess
    pkg_parent = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    env = {**os.environ, "MC_COMMS_SESSION_FILE": session_file,
           "PYTHONPATH": pkg_parent + os.pathsep + os.environ.get("PYTHONPATH", "")}
    proc = subprocess.Popen(
        [sys.executable, "-m", "mc_cli", "presence", "--loop", "--pid", str(pid)],
        env=env, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        start_new_session=True,
    )
    return proc.pid


def _add_hello_args(p):
    p.add_argument("--card-file", default=None, help="File with the guest card token")
    p.add_argument("--card", default=None, help="Guest card token (prefer --card-file)")
    p.add_argument("--harness", default="claude")
    p.add_argument("--machine", default=None, help="Default: this host's short name")
    p.add_argument("--folder", default=None, help="Default: the current folder's name")
    p.add_argument("--session-file", default=None, help="Where to store the session token (0600)")
    p.add_argument("--keepalive-pid", type=int, default=None,
                   help="Send a sign of life every 30 s while this process lives")


def _cmd_bye(args, client, cfg):
    """mc bye — a terminal session ends its own token (the hook runs it when
    the session closes)."""
    resp = _require_result(client.request("POST", "/api/v1/agent/comms/bye"), verb="bye")
    print(f"bye · {resp.get('address')}")
    return 0


def _cmd_who(args, client, cfg):
    """mc who — who is reachable: alive and listening, kept apart."""
    resp = client.request("GET", "/api/v1/agent/comms/who") or {}
    if getattr(args, "json", False):
        print(json.dumps(resp, indent=2, default=str))
        return 0
    rows = resp.get("sessions") or []
    if resp.get("warming_up"):
        print("(MC started less than 60 s ago — 'unknown' means not reported yet)")
    if not rows:
        print("Nobody may talk right now.")
        return 0
    def _yn(v):
        return "unknown" if v is None else ("yes" if v else "no")
    for r in rows:
        line = (f"{r.get('address')} · {r.get('kind')} · {r.get('harness') or '-'} · "
                f"alive {r.get('alive')} · listening {_yn(r.get('listening'))}")
        if r.get("busy"):
            line += " · busy"
        if r.get("accept") and r.get("accept") != "accept":
            line += f" · {r['accept']}"
        if r.get("task"):
            line += f" · {r['task']}"
        if r.get("address") == resp.get("me"):
            line += " · (you)"
        print(line)
    return 0


def _add_who_args(p):
    p.add_argument("--json", action="store_true")


def _cmd_send(args, client, cfg):
    """mc send <to> <text|-> — a message to one named session. Information
    only: it never grants a right; risky actions still go through MC's
    approval cards."""
    text = resolve_text_arg(args.text, verb="send")
    resp = _require_result(
        client.request("POST", "/api/v1/agent/comms/send", body={"to": args.to, "body": text}),
        verb="send",
    )
    line = f"sent to {resp.get('to')} · {resp.get('delivery')}"
    if resp.get("paused"):
        line += " · conversation paused — waits for the operator's approval card"
    print(line)
    return 0


def _add_send_args(p):
    p.add_argument("to", help="Address from `mc who` (or a unique short name)")
    p.add_argument("text", help="Message text, or - for stdin")


def _pid_alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


def _cmd_presence(args, client, cfg):
    """mc presence — sign of life + listening / busy / task / accept mode.
    In a terminal session the state is kept in the session file, so the
    keepalive loop (--loop --pid) reports what the hooks last set."""
    session_file = getattr(cfg, "comms_session_file", None)
    session_file = session_file if isinstance(session_file, str) else None
    from .config import read_session_file

    if args.loop:
        if not args.pid:
            raise UsageError("--loop needs --pid <process to follow>")
        while _pid_alive(args.pid):
            state = (read_session_file(session_file).get("state") if session_file else None) or {}
            body = {"listening": state.get("listening", True), "busy": bool(state.get("busy")),
                    "task": state.get("task"), "accept": state.get("accept", "accept")}
            try:
                client.request("POST", "/api/v1/agent/comms/presence", body=body)
            except Exception as e:  # noqa: BLE001
                if "401" in str(e):
                    return 0  # session revoked or expired: stop quietly
            time.sleep(args.interval)
        return 0

    data = read_session_file(session_file) if session_file else {}
    state = dict(data.get("state") or {"listening": True, "busy": False, "task": None, "accept": "accept"})
    if args.busy:
        state["busy"] = True
    if args.idle:
        state["busy"] = False
    if args.task is not None:
        state["task"] = args.task or None
    if args.not_listening:
        state["listening"] = False
    if args.listening:
        state["listening"] = True
    if args.accept:
        state["accept"] = args.accept
    body = {"listening": state.get("listening", True), "busy": bool(state.get("busy")),
            "task": state.get("task"), "accept": state.get("accept", "accept")}
    client.request("POST", "/api/v1/agent/comms/presence", body=body)
    if session_file and data:
        _write_session_file(session_file, {**data, "state": body})
    return 0


def _add_presence_args(p):
    g = p.add_mutually_exclusive_group()
    g.add_argument("--busy", action="store_true")
    g.add_argument("--idle", action="store_true")
    lg = p.add_mutually_exclusive_group()
    lg.add_argument("--listening", action="store_true")
    lg.add_argument("--not-listening", action="store_true")
    p.add_argument("--task", default=None)
    p.add_argument("--accept", choices=("accept", "hold", "refuse"), default=None)
    p.add_argument("--loop", action="store_true", help="Keep reporting until --pid ends")
    p.add_argument("--pid", type=int, default=None)
    p.add_argument("--interval", type=float, default=30.0)


def _cmd_thread(args, client, cfg):
    """mc thread — den eigenen Task-Thread nachlesen (Kontext-Rekonstruktion).

    Gegenstueck zu `mc inbox`: **verbraucht nichts.** `mc inbox` ackt (das
    Abholen IST die Zustellung), `mc thread` schaut nur nach. Nach einem
    Restart/Crash/`/clear` liest du hier den Gespraechsverlauf nach, ohne dass
    dir dabei ungelesene Nachrichten verloren gehen.

    Nutzung:
      mc thread                       # neueste 50 Nachrichten des aktuellen Tasks
      mc thread --limit 10
      mc thread --before-seq 12       # aeltere Seite (Wert aus dem Hinweis unten)
      mc thread --since-seq 12        # nur was seither dazukam
      mc thread --task-id <uuid>      # ein anderer eigener Task (auch abgeschlossen)
    """
    resp = client.request(
        "GET",
        "/api/v1/agent/me/thread",
        query={
            "task_id": getattr(args, "task_id", None),
            "limit": args.limit,
            "since_seq": getattr(args, "since_seq", None),
            "before_seq": getattr(args, "before_seq", None),
        },
    ) or {}

    if getattr(args, "json", False):
        print(json.dumps(resp, indent=2, default=str))
        return 0

    if not resp.get("task_id"):
        print("Kein aktiver Task — nichts nachzulesen.")
        return 0

    print(f"# Thread — {resp.get('task_title')} ({resp.get('task_status')})")
    print(
        f"# task {resp['task_id']} · latest_seq {resp.get('latest_seq', 0)} "
        f"· dein ack: {resp.get('my_acked_seq', 0)}"
    )
    print()

    messages = resp.get("messages") or []
    if not messages:
        print("Keine Nachrichten in diesem Thread.")
        return 0

    for m in messages:
        author = (m.get("author") or {}).get("display") or "?"
        print(f"[seq {m.get('seq')} · {author} · {m.get('created_at', '?')}]")
        print(m.get("body") or "")
        print()

    if resp.get("budget_truncated"):
        # Never let a partial history look complete — an agent acting
        # confidently on half the story is worse than one that knows it is
        # missing a piece.
        print("# ⚠ gekuerzt: Zeichen-Budget erreicht, aeltere Nachrichten fehlen.")
    if resp.get("has_more_before"):
        print(f"# aeltere Nachrichten: mc thread --before-seq {messages[0].get('seq')}")
    return 0


def _add_thread_args(p):
    p.add_argument("--task-id", dest="task_id",
                   help="Anderer eigener Task (default: aktueller Task)")
    p.add_argument("--limit", type=int, default=50,
                   help="Anzahl Nachrichten pro Seite (1-200, default 50)")
    p.add_argument("--since-seq", dest="since_seq", type=int,
                   help="Nur Nachrichten neuer als dieses seq")
    p.add_argument("--before-seq", dest="before_seq", type=int,
                   help="Aeltere Seite: Nachrichten aelter als dieses seq")
    p.add_argument("--json", action="store_true", help="Rohes JSON statt Transkript")


def _add_ask_args(p):
    p.add_argument(
        "question",
        help="Fragetext, oder '-' um ihn von stdin zu lesen (Heredoc/Pipe).",
    )
    p.add_argument(
        "--blocking", action="store_true",
        help="Task-Status -> waiting (Session pausiert bis Antwort statt weiterzuarbeiten)",
    )
    p.add_argument("--to", choices=["boss", "mark", "agent"], default="boss")
    p.add_argument("--priority", choices=["low", "medium", "high", "critical"], default="medium")
    p.add_argument("--options", help="Komma-separierte Antwort-Optionen")
    p.add_argument("--default", help="Default-Antwort falls keine Reaktion erfolgt")
    p.add_argument("--deadline", help="ISO-Deadline (z.B. 2026-07-20T12:00:00Z)")


def _cmd_help(args, client, cfg):
    board_id, _ = cfg.require_task_context()
    resp = client.request(
        "POST",
        f"/api/v1/agent/boards/{board_id}/help-request",
        body={
            "needed_role": args.role,
            "title": args.title,
            "context": args.context,
            "priority": args.priority,
        },
    )
    _emit(resp)
    return 0


def _add_help_args(p):
    p.add_argument("role", help="Rolle die helfen soll (z.B. reviewer, developer)")
    p.add_argument("--title", required=True)
    p.add_argument("--context", required=True)
    p.add_argument("--priority", choices=["low", "medium", "high", "critical"])


def _cmd_delegate(args, client, cfg):
    """Atomar: Subtask erstellen + Parent-Task blockieren + warten auf Callback.

    Ersetzt `mc task-create + mc blocked getrennt`. Erzeugt KEINE Operator-Approval.
    """
    import uuid as _uuid

    # Board resolution (Task f8c9cdb9, 2026-09-16): `mc delegate` demanded
    # TASK_ID+BOARD_ID up front via require_task_context(), which made
    # `--parent <task-id>` unusable in exactly the situation it exists for — a
    # Board Lead with no active task and therefore no dispatch context in the
    # env. The parent is named explicitly, so the only thing actually needed is
    # the board the delegation lands on: take it from the env when a dispatch
    # context is present, otherwise from the caller's own /me record. The real
    # guards (parent exists, same board, not closed, ownership) stay on the
    # backend — this only removes the CLI's premature refusal.
    board_id = cfg.board_id
    if not board_id:
        me = client.request("GET", "/api/v1/agent/me")
        board_id = me.get("board_id") if isinstance(me, dict) else None
        if not board_id:
            raise UsageError(
                "BOARD_ID ist nicht gesetzt und /api/v1/agent/me liefert kein "
                "Board — `mc delegate` braucht ein Ziel-Board. Setze BOARD_ID "
                "in der Env oder ordne den Agent einem Board zu."
            )

    if not args.description or len(args.description.strip()) < 10:
        raise UsageError(
            "--description ist Pflicht (mind. 10 Zeichen) — beschreibe klar was der "
            "Ziel-Agent liefern soll, Guardrails und Definition of Done."
        )

    # --to: UUID durchlassen, Name via Board-Agent-Lookup aufloesen
    target_id: str | None = None
    try:
        _uuid.UUID(args.to)
        target_id = args.to
    except ValueError:
        agents_resp = client.request("GET", f"/api/v1/agent/boards/{board_id}/agents")
        if not isinstance(agents_resp, list):
            raise UsageError(f"Agent-Lookup fehlgeschlagen: {agents_resp}")
        wanted = args.to.lower()
        matches = [a for a in agents_resp if a.get("name", "").lower() == wanted]
        if len(matches) > 1:
            dup = ", ".join(f"{m.get('name', '?')} ({m['id']})" for m in matches)
            raise UsageError(
                f"Mehrere Agents mit Name '{args.to}': {dup}. "
                f"Nutze die UUID direkt statt des Namens."
            )
        if not matches:
            names = ", ".join(a.get("name", "?") for a in agents_resp)
            raise UsageError(
                f"Kein Agent '{args.to}' auf diesem Board. Verfuegbar: {names}"
            )
        target_id = matches[0]["id"]

    body = {
        "title": args.title,
        "description": args.description,
        "assigned_agent_id": target_id,
        "callback": not args.no_callback,
    }
    if args.priority:
        body["priority"] = args.priority
    if getattr(args, "origin_thread", None):
        body["origin_thread_id"] = args.origin_thread
    if getattr(args, "parent", None):
        body["parent_task_id"] = args.parent
    if getattr(args, "repo", None):
        body["repo_id"] = args.repo
    if getattr(args, "no_repo_reason", None):
        body["no_repo_reason"] = args.no_repo_reason

    resp = client.request(
        "POST",
        f"/api/v1/agent/boards/{board_id}/delegate",
        body=body,
    )
    _require_result(resp, verb="mc delegate")
    _emit(resp)
    return 0


def _add_delegate_args(p):
    p.add_argument("title", help="Kurzer Titel fuer den Subtask")
    p.add_argument(
        "--to",
        required=True,
        help="Ziel-Agent (Name oder UUID) — z.B. --to Researcher",
    )
    p.add_argument(
        "--description",
        required=True,
        help="Was soll der Agent liefern? Ziel, Kontext, Guardrails, DoD.",
    )
    p.add_argument(
        "--priority",
        choices=["low", "medium", "high", "critical"],
        help="Priority fuer den Subtask (default: erbt vom Parent)",
    )
    p.add_argument(
        "--no-callback",
        action="store_true",
        help="Fire-and-Forget — Parent bleibt in_progress, kein Auto-Resume bei Subtask-done",
    )
    p.add_argument(
        "--origin-thread",
        metavar="THREAD_ID",
        help=(
            "Herkunfts-Gespraech (Thread-ID aus dem mc-inbox-Footer). Der finale "
            "Report wird serverseitig in diesen Chat-Thread gespiegelt. Ohne "
            "Angabe erbt der Subtask die Herkunft des Parent-Tasks."
        ),
    )
    p.add_argument(
        "--parent",
        metavar="TASK_ID",
        help=(
            "Explizite Parent-Task-ID statt der impliziten Aufloesung ueber die "
            "eigene aktive Karte. Nutze das, wenn du keine aktive Karte hast (kein "
            "409 'Kein aktiver Task') oder bewusst an einer ANDEREN Karte als deiner "
            "eigenen aktiven anhaengen willst. Ohne --parent UND ohne aktive Karte "
            "lehnt der Server mit 409 ab — es entsteht KEINE Wurzelkarte mehr. Ohne "
            "aktiven Task ist --parent damit der einzige Weg zu delegieren, und "
            "TASK_ID/BOARD_ID muessen dafuer nicht in der Env stehen (das Board "
            "kommt notfalls aus /api/v1/agent/me)."
        ),
    )
    p.add_argument(
        "--repo",
        metavar="SLUG_OR_UUID",
        help=(
            "Registry-Repo fuer die neue Karte binden (ADR-052) — UUID oder "
            "Name-Slug ('owner/name' oder nur 'name'). Aufloesung + Aktiv-Check "
            "passiert server-seitig; ein unbekanntes oder deaktiviertes Repo "
            "lehnt der Server ab. Jede Karte, die unsere eigene Codebasis "
            "anfasst, sollte das setzen — ohne Bindung landet ein Ad-hoc-Task "
            "(kein Projekt) im gemeinsamen Ad-hoc-Repo."
        ),
    )
    p.add_argument(
        "--no-repo-reason",
        metavar="GRUND",
        help=(
            "Bewusst OHNE Repo-Bindung delegieren, mit Begruendung. Der Server "
            "lehnt sonst jede Delegation ab, deren Titel/Beschreibung konkrete "
            "Datei-Fundstellen nennt ('pfad/datei.py:123') und die weder --repo "
            "noch ein Projekt traegt — solche Karten landeten sonst im "
            "gemeinsamen Ad-hoc-Klon statt in der Codebasis. Nutze das fuer "
            "Recherche/Doku oder Arbeit in einem anderen Repo; der Grund wird "
            "als Kommentar an der Karte dokumentiert."
        ),
    )


def _cmd_deliverable(args, client, cfg):
    board_id, task_id = cfg.require_task_context()
    import os as _os
    import shutil as _shutil

    # Backend akzeptiert lokale Pfade unter mehreren Task-scoped Prefixen (siehe
    # backend/app/services/deliverable_paths.py::accepted_path_prefixes):
    #   /deliverables/<task_id>/        Agent-Container (selbst-erzeugte Files)
    #   /shared-deliverables/<task_id>/ mc-playwright Sidecar (PDF, Screenshots)
    #   ~/.mc/deliverables/<task_id>/   Host-Worker (Hermes, Grok — launchd, kein Docker)
    # URLs (http/https) + content-only sind ebenfalls erlaubt.
    #
    # Host vs. Container: Der Host-Root ist read-only, /deliverables/<task_id>/
    # ist dort nicht anlegbar. Existiert /deliverables nicht als Verzeichnis,
    # laeuft mc-cli auf dem Host → Root wird auf ~/.mc/deliverables/<task_id>/
    # umgebogen (vom Backend akzeptiert + via docker-compose ${HOME}/.mc-Mount
    # 1:1 servierbar).
    path = args.path
    is_host_runtime = not _os.path.isdir("/deliverables")
    if is_host_runtime:
        deliverables_root = _os.path.expanduser(f"~/.mc/deliverables/{task_id}")
    else:
        deliverables_root = f"/deliverables/{task_id}"
    agent_prefix = f"{deliverables_root}/"
    sidecar_prefix = f"/shared-deliverables/{task_id}/"
    accepted_local_prefixes = (agent_prefix, sidecar_prefix)

    if is_host_runtime:
        # Host-Root ist read-only, aber ~/.mc ist es nicht — Verzeichnis
        # proaktiv anlegen, damit der Agent direkt reinschreiben kann.
        _os.makedirs(deliverables_root, exist_ok=True)

    if path:
        is_url = path.startswith(("http://", "https://"))
        if is_url:
            pass  # durchlassen
        elif path.startswith("/"):
            if not any(path.startswith(p) for p in accepted_local_prefixes):
                # Absoluter Pfad ausserhalb der erlaubten Zonen:
                # - Wenn Quelldatei existiert + /deliverables/<task_id>/ schreibbar → auto-copy.
                # - /shared-deliverables/ ist read-only fuer Agents → kein auto-copy.
                # - Sonst: klare UsageError mit Fix-Optionen.
                filename = _os.path.basename(path.rstrip("/"))
                dest = _os.path.join(deliverables_root, filename)
                src_exists = _os.path.isfile(path)
                dest_writable = _os.path.isdir(deliverables_root) or _os.access(
                    _os.path.dirname(deliverables_root), _os.W_OK
                )
                if src_exists and dest_writable:
                    try:
                        _os.makedirs(deliverables_root, exist_ok=True)
                        _shutil.copy2(path, dest)
                        print(
                            f"(auto-copied {path} → {dest})",
                            file=sys.stderr,
                        )
                        path = dest
                    except OSError as e:
                        raise UsageError(
                            f"Deliverable-Pfad muss unter {agent_prefix} oder {sidecar_prefix} liegen.\n"
                            f"  Gegeben:   {path}\n"
                            f"  Auto-Copy nach {dest} fehlgeschlagen: {e}\n"
                            f"Manueller Fix: cp '{path}' '{dest}' && retry."
                        )
                else:
                    raise UsageError(
                        f"Deliverable-Pfad muss unter einem dieser Prefixe liegen:\n"
                        f"  {agent_prefix}  (selbst erzeugte Dateien)\n"
                        f"  {sidecar_prefix}  (mc pdf / mc verify Output)\n"
                        f"  Gegeben: {path}\n\n"
                        f"Fix-Optionen:\n"
                        f"  (a) Datei hinkopieren: cp '{path}' '{agent_prefix}{filename}'\n"
                        f"  (b) Nur Text: --type document --content \"<voller Text>\" (ohne --path)\n"
                        f"  (c) URL: --type url --path 'https://...'"
                    )
            # akzeptierter Prefix — durchlassen
        else:
            # Relativer Pfad → auto-rewrite nach /deliverables/<task_id>/<rel>.
            # Strip literal "./" prefix (nur das, nicht lstrip der alles frisst).
            relative = path[2:] if path.startswith("./") else path
            source_relative = relative
            # Legacy-Form ".mc-deliverables/<task_id>/foo" → extrahiere Dateiname
            marker = f".mc-deliverables/{task_id}/"
            if marker in relative:
                relative = relative.split(marker, 1)[1]
            else:
                # Zonen-Prefix-Verdopplung (Task 3a17837f, 2026-07-13): Agent
                # registriert bereits einen zonen-relativen Pfad wie
                # "deliverables/<task_id>/foo" (Container) bzw.
                # ".mc/deliverables/<task_id>/foo" / "~/.mc/deliverables/<task_id>/foo"
                # (Host) — blindes os.path.join verdoppelt den Prefix. Strip
                # analog zum Legacy-Marker, wenn er im Pfad vorkommt.
                zone_markers = (
                    f"deliverables/{task_id}/",
                    f".mc/deliverables/{task_id}/",
                    f"~/.mc/deliverables/{task_id}/",
                )
                for zone_marker in zone_markers:
                    if zone_marker in relative:
                        relative = relative.split(zone_marker, 1)[1]
                        break
            dest = _os.path.join(deliverables_root, relative)
            # "Relativer Pfad im Workspace (bevorzugt)": die Datei liegt im
            # CWD des Agenten — in die Deliverables-Zone KOPIEREN, nicht nur
            # den Pfad umschreiben (sonst Phantom-Row, Vorfall 2026-07-12).
            # Quelle bleibt der ungestrippte Pfad — die Datei liegt dort, wo
            # der Agent sie tatsaechlich angegeben hat.
            if not _os.path.isfile(dest) and _os.path.isfile(source_relative):
                _os.makedirs(_os.path.dirname(dest), exist_ok=True)
                _shutil.copy2(source_relative, dest)
                print(f"(auto-copied {source_relative} → {dest})", file=sys.stderr)
            path = dest

        # Phantom-Guard (Horror-Forest-Vorfall 2026-07-12): ein Pfad in der
        # eigenen Deliverables-Zone wurde bisher ungeprueft registriert — der
        # Agent gab den ZIEL-Pfad an, ohne die Datei dorthin zu kopieren, und
        # die UI lief in 404s. Registrierung nur wenn die Datei existiert.
        # (Sidecar-Prefix /shared-deliverables/ bleibt ungeprueft: auf dem
        # Host nicht gemountet, dort waere ein Existenz-Check falsch-negativ.)
        if path and not is_url and path.startswith(agent_prefix) \
                and not _os.path.isfile(path):
            raise UsageError(
                f"Deliverable-Datei existiert nicht: {path}\n"
                f"Registrierung abgebrochen (sonst zeigt die UI ins Leere).\n"
                f"Fix-Optionen:\n"
                f"  (a) Datei zuerst erzeugen/hinkopieren: cp <quelle> '{path}'\n"
                f"  (b) Workspace-relativen Pfad angeben (wird auto-kopiert)\n"
                f"  (c) Nur Text: --type document --content \"...\" (ohne --path)"
            )

    body = {
        "deliverable_type": args.type,
        "title": args.title,
        "path": path,
        "description": args.description,
        "content": args.content,
        "is_reusable": args.reusable,
        "task_id": str(task_id),  # Override fuer Backend-Resolver
    }
    from .errors import ClientError as _ClientError
    try:
        resp = client.request("POST", "/api/v1/agent/me/deliverable", body=body)
    except _ClientError as e:
        if "HTTP 404" in str(e):
            # Altes Backend ohne /me/* — Fallback auf Board-scoped URL
            body.pop("task_id", None)
            resp = client.request(
                "POST",
                f"/api/v1/agent/boards/{board_id}/tasks/{task_id}/deliverables",
                body=body,
            )
        else:
            raise
    _emit(resp)
    return 0


def _add_deliverable_args(p):
    p.add_argument("--title", required=True)
    p.add_argument("--path", help="Relativer Pfad im Workspace (bevorzugt)")
    p.add_argument(
        "--type",
        dest="type",
        choices=["screenshot", "file", "url", "artifact", "document", "data", "video"],
        default="file",
    )
    p.add_argument("--description")
    p.add_argument("--content", help="Inline-Inhalt statt Datei")
    p.add_argument("--reusable", action="store_true", help="Cross-Project wiederverwendbar")


def _cmd_deliverable_get(args, client, cfg):
    """Einzelnes Deliverable mit vollem content-Feld lesen.

    Per default liefert der LIST-Endpoint (GET /deliverables) kein content —
    Response-Size-Begrenzung. Dieser Command ist die kanonische Verifikations-
    Route: nach dem Registrieren eines Deliverables kann der Agent den
    gespeicherten Inhalt hier gegenchecken (content_length, content-Body) statt
    spekulativ re-zu-registrieren.

    Nutzung:
      mc deliverable-get <deliverable-uuid>
      mc deliverable-get <uuid> --task <task-uuid>   # andere Task als die aktive

    Returns JSON mit content + content_length + meta-fields.
    """
    board_id, task_id = cfg.require_task_context()
    target_task = args.task or str(task_id)
    resp = client.request(
        "GET",
        f"/api/v1/agent/boards/{board_id}/tasks/{target_task}/deliverables/{args.deliverable_id}",
    )
    _emit(resp)
    return 0


def _add_deliverable_get_args(p):
    p.add_argument(
        "deliverable_id",
        help="UUID des Deliverables (aus POST /deliverables Response)",
    )
    p.add_argument(
        "--task",
        default=None,
        help=(
            "Optional: Task-UUID ueberschreiben (default: aktuelle Task aus "
            "/tmp/mc-context.env). Nuetzlich wenn der Deliverable-Owner ein "
            "anderer Task ist als der aktive — z.B. Boss liest ein Researcher-"
            "Deliverable aus dem abgeschlossenen Research-Subtask."
        ),
    )


def _cmd_verify(args, client, cfg):
    """Visual Verification — Screenshots + Performance-Metriken via mc-playwright Service.

    Nutzt den zentralen Playwright-Container im MC-Backend. Agents brauchen KEIN
    eigenes Browser-Setup mehr (Bug 3 vom 2026-04-22 — Tester verbrachte 12+ Min
    mit Chrome-Path-Suche).

    Einfache Nutzung:
      mc verify --url https://t2.argyelan.ch
      mc verify --url ... --viewports desktop,mobile,tablet --no-scroll
      mc verify --url ... --caption "Final check"

    Eingeloggter Zustand + Interaktion (seit 2026-04-23):
      # JWT direkt in localStorage setzen:
      mc verify --url http://caddy/ --auth-token "$JWT"

      # Login via Vault-Credential (credential_type=login, url gesetzt):
      mc verify --url http://caddy/ --login-as <credential-uuid>

      # Modal oeffnen + auf Render warten + nur Viewport schiessen:
      mc verify --url http://caddy/ --auth-token "$JWT" \\
        --click 'button:has-text("Neuer Auftrag")' \\
        --wait-for '[data-testid="create-task-modal"]' \\
        --no-full-page

      # Mehrere Clicks + Fills kombinieren (jedes Flag wiederholbar):
      mc verify --url http://caddy/ \\
        --fill 'input[name=email]=mark@example.com' \\
        --fill 'input[name=password]=secret' \\
        --click 'button[type=submit]'
    """
    board_id, task_id = cfg.require_task_context()
    viewports = [v.strip() for v in args.viewports.split(",") if v.strip()]

    # Interaktionen aufbauen — Reihenfolge wie auf der Command-Line (argparse
    # behaelt die Reihenfolge innerhalb einer Action-Liste, aber mischt sie
    # nicht zwischen --click und --fill. Fuer komplexe Skripte sollte man den
    # Endpoint direkt benutzen. Fuer 90% der Faelle reicht: zuerst fills, dann
    # clicks, am Ende wait).
    interactions: list[dict] = []
    for sel in (args.fill or []):
        if "=" not in sel:
            raise UsageError(f"--fill braucht Form 'selector=value' (bekam: {sel!r})")
        selector, value = sel.split("=", 1)
        interactions.append({"action": "fill", "selector": selector, "value": value})
    for sel in (args.click or []):
        interactions.append({"action": "click", "selector": sel})

    body: dict = {
        "url": args.url,
        "viewports": viewports,
        "scroll": not args.no_scroll,
        "metrics": not args.no_metrics,
        "send_to_telegram": not args.no_telegram,
        "full_page": not args.no_full_page,
    }
    if args.caption:
        body["caption"] = args.caption
    if args.auth_token:
        body["auth_token"] = args.auth_token
    if args.login_as:
        body["credential_id"] = args.login_as
    if interactions:
        body["interactions"] = interactions
    if args.wait_for:
        body["wait_for_selector"] = args.wait_for
    if args.force_telegram_resend:
        body["force_telegram_resend"] = True

    resp = client.request(
        "POST",
        f"/api/v1/agent/tasks/{task_id}/visual-verify",
        body=body,
    )
    _emit(resp)
    return 0


def _cmd_pdf(args, client, cfg):
    """Markdown/HTML → PDF via mc-playwright Sidecar. Zero local setup.

    Warum nicht selbst chromium/puppeteer installieren: der Agent-Container
    ist x86-Linux-Image unter Rosetta auf Mac M4 (ARM). Jedes lokal
    runtergeladene Chrome-Binary scheitert an `rosetta error: failed to open
    elf`. Der mc-playwright Sidecar laeuft ARM-nativ — `mc pdf` ist die
    sichere Alternative.

    Input: Markdown aus Datei (`--file`) oder stdin (`-`).
    Output: PDF als TaskDeliverable automatisch registriert, Deliverable-ID
    wird im Response zurueckgegeben (fuer `mc telegram --file <id>`).

    Beispiele:
      mc pdf --title "Q1 Report" --file report.md
      cat report.md | mc pdf --title "Q1 Report" -
      mc pdf --title "Report" --file report.md --filename-prefix q1-report
    """
    # Source: markdown content
    import sys as _sys
    if args.file == "-" or (args.file is None and not _sys.stdin.isatty()):
        markdown = _sys.stdin.read()
    elif args.file:
        try:
            with open(args.file, "r", encoding="utf-8") as f:
                markdown = f.read()
        except OSError as e:
            raise UsageError(f"Markdown-Datei nicht lesbar: {args.file} ({e})")
    else:
        raise UsageError(
            "Kein Markdown-Input. Nutze --file <pfad.md> oder pipe via stdin (--file -)."
        )

    if not markdown.strip():
        raise UsageError("Markdown-Input ist leer.")

    # Task-Context: optional — Backend resolviert via spawn_session_key wenn nicht gesetzt
    try:
        board_id, task_id = cfg.require_task_context()
    except Exception:
        board_id, task_id = None, None

    body: dict = {
        "title": args.title,
        "markdown": markdown,
        "filename_prefix": args.filename_prefix or "report",
    }
    if task_id:
        body["task_id"] = str(task_id)  # Override fuer Backend-Resolver
    if args.description:
        body["description"] = args.description
    if args.custom_css:
        try:
            with open(args.custom_css, "r", encoding="utf-8") as f:
                body["custom_css"] = f.read()
        except OSError as e:
            raise UsageError(f"CSS-Datei nicht lesbar: {args.custom_css} ({e})")

    from .errors import ClientError as _ClientError
    try:
        resp = client.request("POST", "/api/v1/agent/me/pdf", body=body)
    except _ClientError as e:
        if "HTTP 404" in str(e) and board_id and task_id:
            # Altes Backend ohne /me/* — Fallback auf Board-scoped URL
            body.pop("task_id", None)
            resp = client.request(
                "POST",
                f"/api/v1/agent/boards/{board_id}/tasks/{task_id}/pdf",
                body=body,
            )
        else:
            raise
    _emit(resp)
    return 0


def _add_pdf_args(p):
    p.add_argument("--title", required=True, help="PDF-Titel (erscheint im Dokument-Header)")
    p.add_argument(
        "--file",
        default=None,
        help="Pfad zur Markdown-Datei, oder '-' fuer stdin",
    )
    p.add_argument(
        "--filename-prefix",
        dest="filename_prefix",
        default="report",
        help="Dateiname-Prefix (default: 'report' → report.pdf)",
    )
    p.add_argument("--description", help="Beschreibung fuer das Deliverable-Listing")
    p.add_argument(
        "--custom-css",
        dest="custom_css",
        help="Optional: Pfad zu custom CSS-Datei (wird zum Default-Stylesheet dazu geladen)",
    )


def _add_verify_args(p):
    p.add_argument("--url", required=True, help="Target-URL (https://...)")
    p.add_argument(
        "--viewports",
        default="desktop,mobile",
        help="Komma-separiert: desktop|mobile|tablet (default: desktop,mobile)",
    )
    p.add_argument("--no-scroll", action="store_true", help="keine Scroll-Positionen")
    p.add_argument("--no-metrics", action="store_true", help="keine Performance-Metriken")
    p.add_argument(
        "--no-telegram", action="store_true",
        help="Screenshots NICHT an Reports-Telegram senden (nur als Deliverable speichern)",
    )
    p.add_argument("--caption", help="HTML-Caption fuer erstes Telegram-Bild")
    # --- Interaktions-Mode ----------------------------------------------------
    p.add_argument(
        "--auth-token",
        help="JWT wird als localStorage['mc_auth_token'] gesetzt vor navigate (fuer MC UI eingeloggt).",
    )
    p.add_argument(
        "--login-as",
        help="Credential-UUID aus Vault (type=login, url gesetzt). Backend resolved und macht Form-Login.",
    )
    p.add_argument(
        "--click",
        action="append",
        help="CSS-Selector — wird vor Screenshot geklickt. Wiederholbar fuer mehrere Clicks.",
    )
    p.add_argument(
        "--fill",
        action="append",
        help="Form-Fill als 'selector=value'. Wiederholbar. Wird VOR --click ausgefuehrt.",
    )
    p.add_argument(
        "--wait-for",
        help="CSS-Selector — wartet bis sichtbar nach Navigate+Interactions, vor Screenshot.",
    )
    p.add_argument(
        "--no-full-page",
        action="store_true",
        help="Nur Viewport schiessen (nicht full-page). Sinnvoll fuer Modal-only Shots.",
    )
    p.add_argument(
        "--force-telegram-resend",
        action="store_true",
        help="Sendet Screenshots an Telegram auch wenn diese Task schon einen "
             "visual-verify Telegram-Send hatte. Default: per-task Dedup "
             "(24h TTL) verhindert Duplikate bei mehreren Selbst-Verify-Runs.",
    )


# Endpoint-Kette fuer den Operator-Report, neuestes zuerst. Es gibt KEINEN
# automatischen Fallback-Mechanismus im Client — die `endpoints`-Tupel der
# CommandSpecs sind reine Introspektion (backend/tests/test_mc_cli_endpoints.py);
# das 404-Hopping lebt bewusst hand-codiert im Handler (gleiches Muster wie
# `mc pdf` / `mc deliverable`). HTTP 404 = Backend kennt die Route noch nicht
# -> naechster Eintrag; jeder andere Fehler propagiert sofort.
_REPORT_ENDPOINT_CHAIN = (
    "/api/v1/agent/me/report",      # kanonisch, kanal-neutral (neues Backend)
    "/api/v1/agent/me/telegram",    # Alias-Route (aelteres Backend ohne /me/report)
    "/api/v1/agent/telegram/send",  # aeltestes Backend ohne /me/*
)


def _cmd_report(args, client, cfg):
    """Sende einen strukturierten Report an den Operator — wohin (Telegram,
    Slack, …), entscheidet die Server-Konfiguration, nicht der Agent.

    Ein Handler fuer zwei Verben: `mc report` (kanonisch) und `mc telegram`
    (historischer Alias — laufende Agent-Sessions kennen nur den alten Namen).

    Text kommt als Positional-Arg ODER via stdin (bei `-` oder leerem arg). Unterstuetzt
    HTML-Tags: <b>fett</b>, <i>kursiv</i>, <code>code</code>, <a href="...">link</a>.

    Nutzung fuer Info-Delivery am Task-Ende — NICHT fuer Status-Spam.

    Task-Context: Im Subagent-Dispatch-Modus haben Worker keinen `current_task_id`
    im Agent-Record. Die CLI liest die Task-ID aus /tmp/mc-context.env (wird von
    poll.sh beim Dispatch gesetzt) und schickt sie als `task_id` mit — damit das
    Backend das Report-Sent-Flag auf dem korrekten Task setzen kann.
    """
    # argparse setzt dest="command" auf den aufgerufenen Verb-Namen — so nennen
    # Fehlermeldungen das Verb, das der Agent tatsaechlich getippt hat.
    verb = getattr(args, "command", None) or "report"
    # Same convention as every other prose verb (resolve_text_arg) — this one
    # had it first, hand-rolled; sharing it is what stops the two drifting.
    text = resolve_text_arg(args.text, verb=verb)

    body: dict = {"text": text}
    photo_id = getattr(args, "photo", None)
    file_id = getattr(args, "file", None)
    vault_path = getattr(args, "vault_path", None)
    if sum(1 for v in (photo_id, file_id, vault_path) if v) > 1:
        raise UsageError(
            "--photo, --file und --vault-path schliessen sich aus. "
            "Nutze EINEN von ihnen."
        )
    if photo_id:
        # Photo-Anhang via Screenshot-Deliverable. Backend macht sendPhoto
        # statt sendMessage und nimmt text als Caption (1024 Zeichen Telegram-Limit).
        body["deliverable_id"] = photo_id
    elif file_id:
        # File-Anhang (PDF/Office/ZIP/...) via beliebiges Deliverable mit Pfad.
        # Backend macht sendDocument (keine Kompression, max 50 MB).
        body["document_deliverable_id"] = file_id
    elif vault_path:
        # Ad-hoc-Anhang via Vault-Wrapper-Pfad (aus `mc vault-search`) — fuer
        # Dateien OHNE Task/Deliverable. Das API-Feld existiert seit dem
        # Voice-Concierge; das Backend loest den Wrapper zur Binary auf.
        body["vault_path"] = vault_path
    try:
        _, task_id = cfg.require_task_context()
        body["task_id"] = str(task_id)
    except Exception:
        # Kein Task-Context verfuegbar (z.B. Board-Lead-Session ohne poll) — Backend
        # faellt zurueck auf agent.current_task_id.
        pass

    from .errors import ClientError as _ClientError
    resp = None
    for i, path in enumerate(_REPORT_ENDPOINT_CHAIN):
        try:
            resp = client.request("POST", path, body=body)
            break
        except _ClientError as e:
            if "HTTP 404" in str(e) and i + 1 < len(_REPORT_ENDPOINT_CHAIN):
                continue
            raise
    _emit(resp)
    return 0


# Historischer Name — Tests und aeltere Imports referenzieren ihn direkt.
_cmd_telegram = _cmd_report


def _add_report_args(p, *, verb="report"):
    """Argumente fuer `mc report` und den Alias `mc telegram` — EIN Builder,
    damit die beiden Verben nie auseinanderdriften. `verb` steuert nur die
    Beispiele in den Help-Texten."""
    p.add_argument(
        "text",
        nargs="?",
        default=None,
        help=(
            "Report-Text (HTML erlaubt: <b>, <i>, <code>, <a>). "
            "Leer lassen oder '-' um via stdin zu lesen."
        ),
    )
    p.add_argument(
        "--photo",
        default=None,
        metavar="DELIVERABLE_ID",
        help=(
            "Optional: Screenshot-Deliverable als Bild anhaengen "
            "(text wird zur Caption; bei Telegram 1024 Zeichen Caption-Limit). "
            "Deliverable muss type=screenshot sein und ein resolvable File haben. "
            f"Beispiel: mc {verb} \"Caption\" --photo <deliverable-uuid>"
        ),
    )
    p.add_argument(
        "--file",
        default=None,
        metavar="DELIVERABLE_ID",
        help=(
            "Optional: Datei (PDF/Excel/PowerPoint/Word/ZIP/...) als Dokument "
            "anhaengen — keine Kompression, max 50 MB. text wird zur Caption "
            "(bei Telegram 1024 Zeichen Caption-Limit). Deliverable muss einen "
            "File-Pfad haben (type != url, type != data). Mutex zu --photo. "
            f"Beispiel: mc {verb} \"Q1 Report anbei\" --file <deliverable-uuid>"
        ),
    )
    p.add_argument(
        "--vault-path",
        dest="vault_path",
        default=None,
        metavar="WRAPPER_PFAD",
        help=(
            "Optional: Datei via Vault-Wrapper-Pfad anhaengen (relativer Pfad "
            "aus `mc vault-search`, z.B. 'wrappers/files/report.md') — fuer "
            "Ad-hoc-Dateien OHNE Deliverable/Task. Mutex zu --photo/--file. "
            f"Beispiel: mc {verb} \"Datei anbei\" --vault-path wrappers/files/x.md"
        ),
    )


def _add_telegram_args(p):
    _add_report_args(p, verb="telegram")


def _cmd_memory(args, client, cfg):
    # Prefer new /me/memory/search endpoint; fall back to /memory/query if 404.
    try:
        resp = client.request(
            "GET", "/api/v1/agent/me/memory/search",
            query={"q": args.query, "limit": args.limit},
        )
    except Exception:
        resp = client.request(
            "POST", "/api/v1/agent/memory/query",
            body={"query": args.query, "limit": args.limit},
        )
    _emit(resp)
    return 0


def _add_memory_args(p):
    sub = p.add_subparsers(dest="action", required=True)
    p_search = sub.add_parser("search", help="Qdrant + Board-Memory Suche")
    p_search.add_argument("query")
    p_search.add_argument("--limit", type=int, default=10)


# ── Recovery (ADR-024) ────────────────────────────────────────────────────

def _cmd_recover(args, client, cfg):
    """Agent-initiated recovery — holt den aktuellen Task-Prompt + Recovery-
    Context vom Backend und gibt den Prompt auf stdout aus. Generiert eine
    frische dispatch_attempt_id, aber mutiert KEINEN Task-Status.

    Schreibt auch /tmp/mc-context.env mit TASK_ID/BOARD_ID/X_DISPATCH_ATTEMPT_ID
    damit nachfolgende `mc ack`/`mc done`-Calls den korrekten Header senden.

    Fallunterscheidung heilen/ablehnen (W5-E-Nacharbeit, 11.09.2026,
    Spiegel zu _cmd_ack): recover schreibt die aktuelle Attempt-ID der
    aktiven Karte ins Context-File — ein ZOMBIE-Run kann sich damit OHNE
    jeden anderen Call neu scharf machen. Halte ich DIESE Karte bereits
    mit einem eigenen Header (cfg.context_task_id == task['id']) und sie
    wurde unter mir neu dispatcht (Attempt-ID differiert, z.B.
    poll_orphan_run), wird die neue ID NICHT uebernommen — UsageError
    mit beiden IDs. Anderer Task (context_task_id != task['id']): mein
    Header sagt nichts ueber die Karte, Fortschreibung ist die Heilung.

    `mc park` ist hier bewusst NICHT angepasst: dort ist der Rebind auf
    die Ziel-Attempt-ID semantisch berechtigt (Lead-Werkzeug, das fremde
    Karten zurueckstellt — der Lead WILL auf der Ziel-Karte handeln).

    Nutzen:
    - Nach Container/Session-Restart: `mc recover` zeigt dir wo du warst
    - Wenn du unsicher bist welcher Task gerade laeuft
    """
    resp = client.request("GET", "/api/v1/agent/me/active-task-recovery")
    active = resp.get("active") if isinstance(resp, dict) else None
    if not active:
        print("Kein aktiver Task — du bist frei.", file=sys.stderr)
        return 0
    task = resp["task"]
    if (
        cfg.context_task_id
        and cfg.context_task_id == task.get("id")
        and cfg.dispatch_attempt_id
        and task.get("dispatch_attempt_id")
        and task.get("dispatch_attempt_id") != cfg.dispatch_attempt_id
    ):
        raise UsageError(
            f"Task {task.get('id')} wurde neu dispatcht, seit du ihn "
            f"haeltst: deine Attempt-ID ist {cfg.dispatch_attempt_id!r}, "
            f"aktuell ist {task.get('dispatch_attempt_id')!r}. Dein Run ist "
            "veraltet — arbeite nicht auf dieser Karte weiter; starte einen "
            "frischen Run oder melde dich beim Operator (`mc blocked`)."
        )
    # Context-File so schreiben dass nachfolgende mc-Calls den Header setzen
    # koennen. poll.sh schreibt diese Datei normalerweise bei new_task —
    # beim manuellen `mc recover` ausserhalb von poll.sh muss der CLI das
    # selbst tun. W5: ueber _write_context_file (MC_CONTEXT_ENV_PATH, 0600
    # auf Pro-Agent-Pfaden) statt hartcodiertem /tmp-Literal.
    ctx_path = _write_context_file(
        task_id=task["id"],
        board_id=task.get("board_id") or "",
        attempt_id=task.get("dispatch_attempt_id") or "",
    )
    # Prompt auf stdout (agent liest das) — kein JSON-Wrapping
    print(f"# Recovery-Prompt fuer Task {task['id']}")
    print(f"# Title: {task['title']}  |  Status: {task.get('status', '?')}")
    print(f"# dispatch_attempt_id: {task['dispatch_attempt_id']}")
    print(f"# Context-File: {ctx_path} aktualisiert")
    # Der Prompt sagt dir WAS zu tun ist, nicht was schon besprochen wurde.
    # Genau hier — direkt nach einem Restart — braucht der Agent den Zeiger
    # auf den Gespraechsverlauf, sonst kennt er das Verb nie.
    print("# Gespraechsverlauf nachlesen: `mc thread` (read-only, ackt nichts)")
    print()
    print(task["prompt"])
    return 0


def _add_recover_args(p):
    pass  # keine args — nur GET


# ── Self-Lookup ──────────────────────────────────────────────────────────

def _cmd_me(args, client, cfg):
    """Eigene Agent-Info abrufen (id, role, scopes, current_task, cli_skills/plugins).

    Kanonischer Weg um sich zu orientieren statt GET /agent/agents/<id> (existiert
    nicht) oder /agent/me mit tippen Variationen durchzuprobieren. Jede Agent-Auth
    reicht, keine spezielle Scope-Anforderung.

    Nutzung:
      mc me

    Returns: JSON mit id, name, role, is_board_lead, board_id, agent_runtime,
    scopes, cli_skills, cli_plugins, skill_filter, current_task, provision_status.
    """
    resp = client.request("GET", "/api/v1/agent/me")
    # NICHT ueber _emit() — dessen dict-mit-"id"-Kurzform wuerde hier nur die
    # eigene Agent-UUID drucken (das Response-Dict hat "id" wie jede Resource).
    # `mc me` verspricht seit je her vollen JSON-Output (Tipp oben: `mc me |
    # jq -r .current_task.id`), und der omp-Bridge task_is_active()-Check
    # (docker/omp-bridge/bridge.py) parst current_task aus genau diesem Output.
    if resp is not None:
        print(json.dumps(resp, indent=2, default=str))
    return 0


def _add_me_args(p):
    pass


# ── Discovery: projects / agents (one verb per question) ─────────────────
#
# Live finding 2026-11-22: asked "which projects exist?", a host agent listed
# folders on disk because the CLI had no verb for the board's projects; a
# container agent looking for colleagues probed three API paths by hand
# before it found comms/who. These verbs answer both questions in one call.

def _discovery_board_id(client: Client, cfg: Config, verb: str) -> str:
    """The caller's board: env/context first, else its own /me record."""
    if getattr(cfg, "board_id", None):
        return cfg.board_id
    me = client.request("GET", "/api/v1/agent/me")
    board_id = me.get("board_id") if isinstance(me, dict) else None
    if not board_id:
        raise UsageError(
            f"`mc {verb}` braucht ein Board — BOARD_ID ist nicht gesetzt und "
            "/api/v1/agent/me liefert keins."
        )
    return board_id


def _print_table(headers: list[str], rows: list[list[str]]) -> None:
    widths = [len(h) for h in headers]
    for row in rows:
        for i, cell in enumerate(row):
            widths[i] = max(widths[i], len(cell))
    for row in [headers] + rows:
        print("  ".join(cell.ljust(widths[i]) for i, cell in enumerate(row)).rstrip())


def _project_where(p: dict) -> str:
    return p.get("github_repo_url") or p.get("workspace_path") or "-"


def _cmd_projects(args, client, cfg):
    """mc projects — the projects of the agent's board (not folders on disk)."""
    board_id = _discovery_board_id(client, cfg, "projects")
    resp = client.request("GET", f"/api/v1/agent/boards/{board_id}/projects") or []
    projects = resp if isinstance(resp, list) else resp.get("projects", [])
    if getattr(args, "json", False):
        print(json.dumps(projects, indent=2, default=str))
        return 0
    if not projects:
        print("No projects on this board.")
        return 0
    _print_table(
        ["ID", "NAME", "STATUS", "REPO/PATH"],
        [[str(p.get("id", ""))[:8], p.get("name") or "?", p.get("status") or "-", _project_where(p)]
         for p in projects],
    )
    print(f"\n{len(projects)} projects · details: mc project <id-or-name>")
    return 0


def _add_projects_args(p):
    p.add_argument("--json", action="store_true", help="Raw JSON list")


_UUID_FULL_RE = re.compile(r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$", re.I)


def _resolve_project_id(needle: str, client: Client, cfg: Config) -> str:
    """UUID passes through; otherwise exact name, then unique name/id prefix."""
    if _UUID_FULL_RE.match(needle):
        return needle
    board_id = _discovery_board_id(client, cfg, "project")
    resp = client.request("GET", f"/api/v1/agent/boards/{board_id}/projects") or []
    projects = resp if isinstance(resp, list) else resp.get("projects", [])
    low = needle.strip().lower()
    if not low:
        raise UsageError("Projekt fehlt: `mc project <id-oder-name>` — Liste: `mc projects`.")
    exact = [p for p in projects if (p.get("name") or "").lower() == low]
    matches = exact or [
        p for p in projects
        if (p.get("name") or "").lower().startswith(low) or str(p.get("id", "")).lower().startswith(low)
    ]
    if len(matches) == 1:
        return str(matches[0]["id"])
    names = ", ".join(sorted(p.get("name") or "?" for p in (matches or projects)))
    if not matches:
        raise UsageError(f"Kein Projekt '{needle}' auf diesem Board. Vorhanden: {names or '(keine)'}")
    raise UsageError(f"'{needle}' ist mehrdeutig: {names} — nimm die ID aus `mc projects`.")


def _cmd_project(args, client, cfg):
    """mc project <id-or-name> — one project with its phases and briefing."""
    project_id = _resolve_project_id(args.project, client, cfg)
    p = client.request("GET", f"/api/v1/agent/projects/{project_id}") or {}
    if getattr(args, "json", False):
        print(json.dumps(p, indent=2, default=str))
        return 0
    print(f"{p.get('name')}  ({p.get('status') or '-'})  id {p.get('id')}")
    for label, key in (("type", "project_type"), ("priority", "priority"),
                       ("progress", "progress_pct"), ("repo", "github_repo_url"),
                       ("path", "workspace_path")):
        val = p.get(key)
        if val not in (None, ""):
            print(f"  {label}: {val}{'%' if key == 'progress_pct' else ''}")
    if p.get("description"):
        print(f"\n{p['description']}")
    phases = p.get("phases") or []
    if phases:
        print("\nPhases:")
        for ph in phases:
            print(f"  {ph.get('order', '-')}. {ph.get('title')} · {ph.get('status')}")
    if p.get("briefing_doc"):
        print(f"\n--- briefing ---\n{p['briefing_doc']}")
    return 0


def _add_project_args(p):
    p.add_argument("project", help="Project id (full or first chars) or name — see `mc projects`")
    p.add_argument("--json", action="store_true", help="Raw JSON")


# comms/who sends `alive` as "yes" / "no" / "unknown" (comms_directory.Alive);
# a non-empty string is truthy, so it must be mapped, never tested as a bool.
_ALIVE_LABEL = {"yes": "alive", True: "alive", "no": "offline", False: "offline",
                "unknown": "unknown (warming up)", None: "unknown (warming up)"}


def _cmd_agents(args, client, cfg):
    """mc agents — the board's agents (name, role, lead) plus who is reachable.

    Presence comes from comms/who when the caller may read it (comms:talk);
    without it the roster still prints."""
    board_id = _discovery_board_id(client, cfg, "agents")
    resp = client.request("GET", f"/api/v1/agent/boards/{board_id}/agents") or []
    roster = resp if isinstance(resp, list) else resp.get("agents", [])
    who = None
    try:
        who = client.request("GET", "/api/v1/agent/comms/who")
    except CLIError:
        who = None
    if not isinstance(who, dict):
        who = None
    sessions = (who or {}).get("sessions") or []
    me = who.get("me") if who else None

    used: set[str] = set()
    merged = []
    for a in roster:
        name = a.get("name") or ""
        # Only agent principals: a guest terminal session's label is its
        # folder name and must never take over an agent row.
        row = next(
            (s for s in sessions
             if s.get("kind") == "agent"
             and s.get("address") not in used
             and (s.get("label") == name or s.get("address") == name.strip().lower())),
            None,
        )
        if row:
            used.add(row.get("address"))
        merged.append({
            **a,
            "address": row.get("address") if row else None,
            "harness": row.get("harness") if row else None,
            "alive": row.get("alive") if row else None,
            "listening": row.get("listening") if row else None,
        })
    others = [s for s in sessions if s.get("address") not in used]

    if getattr(args, "json", False):
        print(json.dumps({"agents": merged, "other_sessions": others,
                          "presence": who is not None}, indent=2, default=str))
        return 0

    def _state(r):
        if who is None:
            return "-"
        if r.get("alive") is None and r.get("address") is None:
            return "not reachable"
        state = _ALIVE_LABEL.get(r.get("alive"), "unknown (warming up)")
        if r.get("listening"):
            state += ", listening"
        return state

    rows = []
    for r in merged:
        addr = r.get("address") or "-"
        if me and r.get("address") == me:
            addr += " (you)"
        rows.append([r.get("name") or "?", r.get("role") or "-",
                     "yes" if r.get("is_board_lead") else "no", addr, _state(r)])
    _print_table(["NAME", "ROLE", "LEAD", "ADDRESS", "STATE"], rows)
    if who is None:
        print("\n(presence unavailable — this token may not read `mc who`)")
    elif others:
        print("\nOther reachable sessions (not on this board):")
        for s in others:
            line = f"  {s.get('address')} · {s.get('kind')} · {s.get('harness') or '-'}"
            if s.get("address") == me:
                line += " · (you)"
            print(line)
    if who is not None:
        print('\nTalk to one: mc send <address> "…"')
    return 0


def _add_agents_args(p):
    p.add_argument("--json", action="store_true", help="Raw JSON (roster merged with presence)")


# ── Extensions: ask for a capability (extensions concept, PR 1) ──────────
#
# `mc ext request` files an install request that waits for the operator in
# the inbox — it never installs anything itself. Skills only (plain text):
# MC reads the files of both sources and refuses anything executable; a
# GitHub skill is pinned to a commit. Feedback: a comment on the task when
# one is in context, and always via `mc ext status`. The chat id (--chat, or
# the further Claude chat the CLI runs in) is stored on the request for a
# later chat card; no line is written into the chat yet.

_EXT_BASE = "/api/v1/agent/install-requests"
_UUID_TEXT = re.compile(
    r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$", re.I
)


def _ext_chat_id(explicit: str | None) -> str | None:
    """The requester's chat: --chat, else the chat of a further Claude Code
    chat (CLAUDE_CONFIG_DIR=<config>/chats/<id>/). Stored on the request."""
    if explicit:
        return explicit
    cfg_dir = (os.environ.get("CLAUDE_CONFIG_DIR") or "").rstrip("/")
    parent, _, last = cfg_dir.rpartition("/")
    if parent.endswith("/chats") and _UUID_TEXT.match(last):
        return last
    return None


def _ext_target_id(name_or_id: str | None, client: Client) -> str:
    """Own id without --for; a UUID as given; else a name on the own board."""
    if name_or_id and _UUID_TEXT.match(name_or_id):
        return name_or_id
    me = client.request("GET", "/api/v1/agent/me") or {}
    if not name_or_id:
        if not me.get("id"):
            raise UsageError("could not read your own agent id (GET /agent/me)")
        return me["id"]
    board_id = me.get("board_id")
    if not board_id:
        raise UsageError("--for needs a board; use the agent's UUID instead")
    resp = client.request("GET", f"/api/v1/agent/boards/{board_id}/agents")
    agents = resp if isinstance(resp, list) else (resp or {}).get("agents", [])
    matches = [a for a in agents if (a.get("name") or "").lower() == name_or_id.lower()]
    if len(matches) != 1:
        names = ", ".join(sorted(a.get("name", "") for a in agents)) or "(none)"
        raise UsageError(
            f"agent '{name_or_id}' not found exactly once on your board. Agents: {names}"
        )
    return matches[0]["id"]


def _ext_line(r: dict) -> str:
    line = f"{r.get('approval_id')} · {r.get('status')} · {r.get('action_type')} '{r.get('name')}'"
    if r.get("commit"):
        line += f" @ {str(r['commit'])[:12]}"
    if r.get("target_agent_name"):
        line += f" · for {r['target_agent_name']}"
    if r.get("failure_reason"):
        line += f" · failed: {r['failure_reason']}"
    return line


def _cmd_ext(args, client, cfg):
    """mc ext — ask the operator for a capability (skills only).

      mc ext search <words>                         # local skills library
      mc ext request <name> --source <src> --reason "..." [--ref <sha|tag>] [--for <agent>] [--chat <id>]
      mc ext status [<request-id>] [--json]

    Sources: `~/.mc/skills/<name>` (library) or `github:<owner>/<repo>`
    from an allowed owner (`mc ext search` lists them).
    """
    action = getattr(args, "action", None)
    if action == "search":
        query = " ".join(args.query).strip()
        resp = client.request("GET", f"{_EXT_BASE}/search", query={"q": query}) or {}
        if getattr(args, "json", False):
            print(json.dumps(resp, indent=2, default=str))
            return 0
        found = resp.get("library") or []
        if found:
            print("In the skills library:")
            for s in found:
                desc = f" — {s['description']}" if s.get("description") else ""
                if s.get("text_only") is False:
                    print(f"  {s.get('name')}{desc}\n    cannot be requested: {s.get('refused_reason')}")
                else:
                    print(f"  {s.get('name')}{desc}\n    request with: --source {s.get('source')}")
        else:
            print(f"Nothing in the skills library matches '{query}'.")
        allowed = resp.get("allowed_sources") or []
        if allowed:
            print("Allowed sources (regex): " + "  ".join(allowed))
        return 0

    if action == "request":
        target = _ext_target_id(args.target, client)
        body = {
            "type": "skill",
            "operation": "install",
            "name": args.name,
            "source": args.source,
            "target_agent_id": target,
            "reason": args.reason,
        }
        if args.ref:
            body["ref"] = args.ref
        chat_id = _ext_chat_id(args.chat)
        if chat_id:
            body["chat_id"] = chat_id
        task_id = args.task or getattr(cfg, "task_id", None)
        if task_id:
            body["task_id"] = task_id
        resp = _require_result(client.request("POST", _EXT_BASE, body=body), verb="ext request")
        rid = resp.get("approval_id")
        if resp.get("existing"):
            print(f"Request {rid} is already waiting for the operator ({resp.get('status')}).")
        else:
            print(f"Request {rid} filed — it waits for the operator's approval.")
        print(f"Check it with: mc ext status {rid}")
        if not task_id:
            print("(no task given: the result shows up in `mc ext status`)")
        return 0

    # status (default)
    rid = getattr(args, "request_id", None)
    path = f"{_EXT_BASE}/{rid}" if rid else _EXT_BASE
    resp = client.request("GET", path) or {}
    if getattr(args, "json", False):
        print(json.dumps(resp, indent=2, default=str))
        return 0
    rows = [resp] if rid else (resp.get("requests") or [])
    if not rows:
        print("No install requests.")
        return 0
    for r in rows:
        print(_ext_line(r))
    return 0


def _add_ext_args(p):
    sub = p.add_subparsers(dest="action", required=False)
    p_req = sub.add_parser("request", help="Ask the operator for a skill (waits for approval)")
    p_req.add_argument("name", help="Skill name (folder name in the skills library)")
    p_req.add_argument("--source", required=True,
                       help="~/.mc/skills/<name> or github:<owner>/<repo>")
    p_req.add_argument("--reason", required=True,
                       help="Why you need it — the operator reads this")
    p_req.add_argument("--ref", default=None, help="Version: commit SHA or tag (pinned to a commit)")
    p_req.add_argument("--for", dest="target", default=None,
                       help="Target agent (name on your board or UUID); default: yourself")
    p_req.add_argument("--chat", default=None,
                       help="Your chat id, stored on the request (default: the further chat you run in)")
    p_req.add_argument("--task", default=None,
                       help="Task that gets the feedback comment (default: your current task)")
    p_search = sub.add_parser("search", help="Search the skills library by name/description")
    p_search.add_argument("query", nargs="+", help="Words that must all match")
    p_search.add_argument("--json", action="store_true", help="Print the raw answer")
    p_status = sub.add_parser("status", help="Your install requests, or one of them")
    p_status.add_argument("request_id", nargs="?", default=None, help="Request id")
    p_status.add_argument("--json", action="store_true", help="Print the raw answer")


# ── Plugin Management (Board Lead) ───────────────────────────────────────

def _resolve_target_agent_id(name_or_id: str, client: Client, cfg: Config) -> str:
    """Akzeptiert UUID oder Agent-Name (case-insensitive), returniert UUID als str.

    Suche im aktuellen Board (aus cfg). Raise UsageError wenn nichts oder
    mehreres matched.
    """
    import re
    _UUID_RE = re.compile(r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$", re.I)
    if _UUID_RE.match(name_or_id):
        return name_or_id

    board_id, _ = cfg.require_task_context()
    resp = client.request("GET", f"/api/v1/agent/boards/{board_id}/agents")
    agents = resp if isinstance(resp, list) else resp.get("agents", [])
    needle = name_or_id.lower()
    matches = [a for a in agents if (a.get("name") or "").lower() == needle]
    if not matches:
        available = sorted(a.get("name", "") for a in agents)
        raise UsageError(
            f"Agent '{name_or_id}' nicht im Board gefunden. "
            f"Verfuegbar: {', '.join(available) or '(keine)'}"
        )
    if len(matches) > 1:
        raise UsageError(
            f"Mehrere Agents mit Name '{name_or_id}' — nutze die UUID stattdessen."
        )
    return matches[0]["id"]


def _cmd_plugin_list(args, client, cfg):
    """Alle im shared cache installierten Plugins auflisten (was du zuweisen kannst).

    Nutzung:
      mc plugin-list

    Nur fuer Board Leads (agents:manage + is_board_lead=true).
    """
    resp = client.request("GET", "/api/v1/agent/plugins")
    _emit(resp)
    return 0


def _add_plugin_list_args(p):
    pass


def _cmd_plugin_show(args, client, cfg):
    """Aktuelle Plugin-Allowlist eines Worker-Agents anzeigen.

    Nutzung:
      mc plugin-show <agent-name-or-uuid>

    Return: agent_id, agent_name, cli_plugins (null/[]/list).
    """
    target_id = _resolve_target_agent_id(args.agent, client, cfg)
    resp = client.request("GET", f"/api/v1/agent/agents/{target_id}/plugins")
    _emit(resp)
    return 0


def _add_plugin_show_args(p):
    p.add_argument("agent", help="Agent-Name (z.B. Davinci) oder UUID")


def _cmd_plugin_assign(args, client, cfg):
    """Plugin-Allowlist eines Workers setzen (replace, nicht merge).

    Nutzung:
      mc plugin-assign <agent> [<plugin-key> ...]
      mc plugin-assign <agent> --all              # null = alle installierten
      mc plugin-assign <agent> --none             # [] = keine
      mc plugin-assign <agent> plugin1 plugin2 --restart

    Das ersetzt die ganze Allowlist. Wenn du EIN Plugin ergaenzen willst:
    erst `mc plugin-show <agent>` → cli_plugins kopieren → neuen Key anhaengen
    → `mc plugin-assign ...`.

    --restart (optional): Worker-Session neu starten damit Plugins sofort
    aktiv sind. ACHTUNG: laufender Task-Kontext geht verloren.
    """
    target_id = _resolve_target_agent_id(args.agent, client, cfg)

    if args.all_plugins and args.no_plugins:
        raise UsageError("--all und --none schliessen sich aus")
    if args.all_plugins:
        plugins: list[str] | None = None
    elif args.no_plugins:
        plugins = []
    elif args.plugins:
        plugins = list(args.plugins)
    else:
        raise UsageError(
            "Gib Plugin-Keys an, oder --all (alle installierten) / --none (keine)."
        )

    body = {"cli_plugins": plugins, "restart_worker": args.restart}
    resp = client.request("PATCH", f"/api/v1/agent/agents/{target_id}/plugins", body=body)
    _emit(resp)
    return 0


def _add_plugin_assign_args(p):
    p.add_argument("agent", help="Agent-Name (z.B. Davinci) oder UUID")
    p.add_argument(
        "plugins",
        nargs="*",
        help="Plugin-Keys (z.B. superpowers@claude-plugins-official) — explizite Allowlist",
    )
    p.add_argument(
        "--all",
        dest="all_plugins",
        action="store_true",
        help="cli_plugins=null → Worker bekommt alle installierten Plugins",
    )
    p.add_argument(
        "--none",
        dest="no_plugins",
        action="store_true",
        help="cli_plugins=[] → Worker bekommt keine Plugins",
    )
    p.add_argument(
        "--restart",
        action="store_true",
        help="Nach Zuweisung Worker-Session neu starten (Plugins sofort aktiv — Task-Kontext weg)",
    )


def _cmd_plugin_unassign(args, client, cfg):
    """Ein Plugin aus der Allowlist eines Workers entfernen (erhaltend).

    Nutzung:
      mc plugin-unassign <agent> <plugin-key> [--restart]

    Macht intern: GET current cli_plugins → filter → PATCH. Wenn cli_plugins
    aktuell `null` ist (= alle) wird das gewuenschte Plugin entfernt indem
    eine explizite Liste ALLER anderen Plugins gesetzt wird.
    """
    target_id = _resolve_target_agent_id(args.agent, client, cfg)

    current = client.request("GET", f"/api/v1/agent/agents/{target_id}/plugins")
    cli_plugins = current.get("cli_plugins")

    if cli_plugins is None:
        # Worker hat "alle installierten" — expand to explicit list minus target
        all_installed = client.request("GET", "/api/v1/agent/plugins")
        keys = [p["key"] for p in all_installed.get("plugins", [])]
        new_list = [k for k in keys if k != args.plugin]
    elif cli_plugins == []:
        # Hatte sowieso keine, nichts zu tun
        print(f"Agent {current.get('agent_name')} hat bereits keine Plugins — no-op")
        return 0
    else:
        if args.plugin not in cli_plugins:
            print(f"Plugin '{args.plugin}' nicht in aktueller Liste — no-op")
            return 0
        new_list = [p for p in cli_plugins if p != args.plugin]

    body = {"cli_plugins": new_list, "restart_worker": args.restart}
    resp = client.request("PATCH", f"/api/v1/agent/agents/{target_id}/plugins", body=body)
    _emit(resp)
    return 0


def _add_plugin_unassign_args(p):
    p.add_argument("agent", help="Agent-Name oder UUID")
    p.add_argument("plugin", help="Plugin-Key der entfernt werden soll")
    p.add_argument(
        "--restart",
        action="store_true",
        help="Nach Entfernen Worker-Session neu starten",
    )


def _cmd_worker_restart(args, client, cfg):
    """Worker-Session eines Workers manuell neu starten (claude in tmux Window 0).

    Nutzung:
      mc worker-restart <agent-name-or-uuid>

    Sinnvoll wenn: Plugins wurden ohne --restart zugewiesen, Worker steckt
    in altem State, Settings-Datei geaendert. Container bleibt up, poll.sh
    laeuft weiter, nur die claude-Session wird gekillt + neu gestartet.

    ACHTUNG: laufender Task-Kontext geht verloren. Pruefe vorher dass der
    Agent idle ist.
    """
    target_id = _resolve_target_agent_id(args.agent, client, cfg)
    resp = client.request("POST", f"/api/v1/agent/agents/{target_id}/worker/restart")
    _emit(resp)
    return 0


def _add_worker_restart_args(p):
    p.add_argument("agent", help="Agent-Name (z.B. Davinci) oder UUID")


# ── mc remember ──────────────────────────────────────────────────────────

def _cmd_remember(args, client, cfg):
    """mc remember — Quick vault note shortcut.

    Thin wrapper around vault-write with sensible defaults:
    - Title auto-generated from text (first 60 chars)
    - Type defaults to 'lesson'
    - Idempotency key auto-generated from content hash
    - Task ID auto-read from $TASK_ID env var
    """
    import hashlib
    import os

    text = args.text.strip() if args.text else ""
    if not text and not args.content:
        print("Fehler: Text darf nicht leer sein.", file=sys.stderr)
        return 2

    if args.content:
        title = text
        content = args.content
    else:
        title = text[:60] + "..." if len(text) > 60 else text
        content = text

    idem_key = "remember-" + hashlib.sha256(content.encode()).hexdigest()[:16]

    task_id = args.task_id or os.environ.get("TASK_ID")

    body: dict = {
        "title": title,
        "content": content,
        "type": args.type,
        "idempotency_key": idem_key,
    }
    if args.tags:
        body["tags"] = [t.strip() for t in args.tags.split(",") if t.strip()]
    if task_id:
        body["task_id"] = task_id
    if args.related:
        body["related_notes"] = [r.strip() for r in args.related.split(",") if r.strip()]

    resp = client.request("POST", "/api/v1/agent/vault/note", body=body)
    target = resp.get("expected_target", "")
    if resp.get("ok"):
        print(f"Gespeichert: {target}")
        return 0
    else:
        _emit(resp)
        return 1


def _add_remember_args(p):
    p.add_argument("text", help="Was du dir merken willst (wird Title + Content wenn kein --content)")
    p.add_argument("--content", default=None, help="Separater Body (text wird dann zum Titel)")
    p.add_argument("--type", default="lesson", help="lesson | knowledge | reference (default: lesson)")
    p.add_argument("--tags", default=None, help="Komma-getrennte Tags (z.B. 'docker,scopes')")
    p.add_argument("--related", default=None, help="Komma-getrennte [[wikilinks]]")
    p.add_argument("--task-id", dest="task_id", default=None, help="Task-UUID (default: $TASK_ID)")


# ── mc file-answer ──────────────────────────────────────────────────────

def _cmd_file_answer(args, client, cfg):
    """mc file-answer — Save a query-answer pair as a vault knowledge note."""
    import sys

    query = (args.query or "").strip()
    answer = (args.answer or "").strip()
    if not query:
        print("Fehler: Frage darf nicht leer sein.", file=sys.stderr)
        return 2
    if not answer:
        print("Fehler: Antwort darf nicht leer sein.", file=sys.stderr)
        return 2

    body: dict = {
        "query": query,
        "answer": answer,
        "type": args.type,
    }
    if args.sources:
        body["source_note_ids"] = [s.strip() for s in args.sources.split(",") if s.strip()]
    if args.tags:
        body["tags"] = [t.strip() for t in args.tags.split(",") if t.strip()]

    resp = client.request("POST", "/api/v1/agent/vault/file-answer", body=body)
    target = resp.get("expected_target", "")
    if resp.get("ok"):
        print(f"Gespeichert: {target}")
    else:
        _emit(resp)
    return 0


def _add_file_answer_args(p):
    p.add_argument("query", help="Die Frage die recherchiert wurde")
    p.add_argument("--answer", required=True, help="Die Antwort / Recherche-Ergebnis")
    p.add_argument("--sources", default=None, help="Komma-getrennte UUIDs der Quell-Notes")
    p.add_argument("--type", default="knowledge", help="knowledge | lesson | note (default: knowledge)")
    p.add_argument("--tags", default=None, help="Komma-getrennte Tags")


# ── mc docs (local — no network, no client call) ──────────────────────────

def _docs_dir():
    """Directory L2 reference docs are read from.

    Resolution order:
      1. MC_DOCS_DIR — explicit override (tests, or a manual `mc docs` call
         pointed at a specific tree).
      2. $CLAUDE_CONFIG_DIR/docs — host agents (Boss/Hermes/Jarvis, ADR host-
         runtime) run with CLAUDE_CONFIG_DIR=<agent_dir>/claude-config and
         HOME=the operator's real home, NOT the agent's — docker_agent_sync.
         write_reference_docs() writes into exactly this directory
         (config_dir/docs), so this is where a host agent's own docs live.
      3. ~/.claude/docs — docker cli-bridge agents don't set CLAUDE_CONFIG_DIR
         and HOME is their real container home, where write_reference_docs()
         wrote the same docs/ tree.
    Falls through to the next candidate if a directory doesn't exist (e.g.
    CLAUDE_CONFIG_DIR is set but the agent hasn't been synced yet) instead of
    a permanent dead end.
    """
    import os
    from pathlib import Path

    override = os.environ.get("MC_DOCS_DIR")
    if override:
        return Path(override)

    claude_config_dir = os.environ.get("CLAUDE_CONFIG_DIR")
    if claude_config_dir:
        candidate = Path(claude_config_dir) / "docs"
        if candidate.is_dir():
            return candidate

    return Path.home() / ".claude" / "docs"


_VALID_TOPIC_RE = re.compile(r"^[a-z][a-z0-9-]*$")


def _cmd_docs(args, client, cfg):
    """mc docs [topic] — read a local L2 reference doc. No network call.

    Without an argument: prints docs/INDEX.md (or, if that's missing, a list
    of the .md files found in the docs dir). With a topic: prints
    docs/<topic>.md to stdout. Purely local file reads — `client`/`cfg` are
    unused, matching the "local verb" contract (no mc-context.env / token
    needed to read reference docs).
    """
    import sys

    docs_dir = _docs_dir()
    topic = getattr(args, "topic", None)

    if topic and not _VALID_TOPIC_RE.match(topic):
        # Reject before touching the filesystem — a topic like "../../etc/passwd"
        # or an absolute path must never be joined into docs_dir (path
        # traversal). Only lowercase-alnum-hyphen slugs are legitimate topics.
        available = sorted(p.stem for p in docs_dir.glob("*.md")) if docs_dir.is_dir() else []
        print(f"mc docs: ungueltiges Topic '{topic}' — nur [a-z][a-z0-9-]* erlaubt.", file=sys.stderr)
        if available:
            print(f"Verfuegbare Topics: {', '.join(available)}", file=sys.stderr)
        return 1

    if not topic:
        index_path = docs_dir / "INDEX.md"
        if index_path.is_file():
            print(index_path.read_text(encoding="utf-8"))
            return 0
        topics = sorted(p.stem for p in docs_dir.glob("*.md")) if docs_dir.is_dir() else []
        if not topics:
            print(f"Keine Reference Docs gefunden unter {docs_dir}.", file=sys.stderr)
            return 1
        print("Verfuegbare Topics:")
        for t in topics:
            print(f"  mc docs {t}")
        return 0

    doc_path = docs_dir / f"{topic}.md"
    if not doc_path.is_file():
        available = sorted(p.stem for p in docs_dir.glob("*.md")) if docs_dir.is_dir() else []
        print(f"mc docs: Topic '{topic}' nicht gefunden unter {docs_dir}.", file=sys.stderr)
        if available:
            print(f"Verfuegbare Topics: {', '.join(available)}", file=sys.stderr)
        else:
            print("Keine Reference Docs gefunden — noch nicht synced?", file=sys.stderr)
        return 1

    print(doc_path.read_text(encoding="utf-8"))
    return 0


def _add_docs_args(p):
    p.add_argument("topic", nargs="?", default=None, help="Topic-Slug (z.B. 'telegram'). Ohne Arg: INDEX/Topic-Liste.")


# ── C2: Board Lead queue control (hold / release / reassign) ──────────────
#
# Unlike ack/done/blocked/etc., these always target ANOTHER card in the
# lead's own queue — never "the task I'm currently dispatched on". So the
# task-id positional is REQUIRED here (see _add_required_task_id), not the
# `nargs="?"` pattern used for status commands. board_id still comes from
# the lead's own env context (BOARD_ID / /tmp/mc-context.env) — a lead only
# controls its own board's queue.


def _add_required_task_id(p, help_suffix: str = ""):
    p.add_argument(
        "task_id",
        help=f"Task-UUID der Karte in der eigenen Queue{help_suffix}",
    )


def _cmd_hold(args, client, cfg):
    board_id, task_id = cfg.require_task_context()
    resp = client.request(
        "POST",
        f"/api/v1/agent/boards/{board_id}/tasks/{task_id}/hold",
        body={"reason": args.reason},
    )
    _emit(resp)
    return 0


def _add_hold_args(p):
    _add_required_task_id(p, " (noch nicht dispatcht, status=inbox)")
    p.add_argument("--reason", required=True, help="Warum wird die Karte angehalten?")


def _cmd_release(args, client, cfg):
    board_id, task_id = cfg.require_task_context()
    resp = client.request(
        "POST",
        f"/api/v1/agent/boards/{board_id}/tasks/{task_id}/release",
    )
    _emit(resp)
    return 0


def _add_release_args(p):
    _add_required_task_id(p, " (zuvor mit mc hold angehalten)")


def _cmd_reassign(args, client, cfg):
    board_id, task_id = cfg.require_task_context()
    resp = client.request(
        "POST",
        f"/api/v1/agent/boards/{board_id}/tasks/{task_id}/reassign",
        body={"to": args.to},
    )
    _emit(resp)
    return 0


def _add_reassign_args(p):
    _add_required_task_id(p)
    p.add_argument(
        "--to",
        required=True,
        help="Ziel-Agent (Name oder UUID) — z.B. --to Rex",
    )


# ── Registry ──────────────────────────────────────────────────────────────

_STATUS_ENDPOINT = ("PATCH /boards/{board_id}/tasks/{task_id}",)

REGISTRY: dict[str, CommandSpec] = {
    "ack": CommandSpec(
        name="ack",
        help="Dispatch bestätigen (status → in_progress)",
        endpoints=_STATUS_ENDPOINT + ("GET /boards/{board_id}/tasks/{task_id}/detail",),
        scope="tasks:write",
        handler=_cmd_ack,
        add_args=_add_optional_task_id,
    ),
    "done": CommandSpec(
        name="done",
        help="Task abschliessen (status → done). --force schliesst offene Checklist-Items automatisch.",
        endpoints=_STATUS_ENDPOINT,
        scope="tasks:write",
        handler=_cmd_done,
        add_args=_add_done_args,
    ),
    "patch": CommandSpec(
        name="patch",
        help="Status setzen — mc patch --status done|review|in_progress|blocked|failed",
        endpoints=_STATUS_ENDPOINT,
        scope="tasks:write",
        handler=_cmd_patch,
        add_args=_add_patch_args,
    ),
    "task-get": CommandSpec(
        name="task-get",
        help="Aktuellen Task-Status und Details abrufen",
        endpoints=("GET /boards/{board_id}/tasks/{task_id}/detail",),
        scope="tasks:read",
        handler=_cmd_task_get,
        add_args=_add_optional_task_id,
    ),
    "vault-search": CommandSpec(
        name="vault-search",
        help="FTS5-Suche über Vault (Notes + Deliverable-Wrappers + PDF-Text)",
        endpoints=("GET /agent/vault/search",),
        scope="vault:read",
        handler=_cmd_vault_search,
        add_args=_add_vault_search_args,
    ),
    "vault-related": CommandSpec(
        name="vault-related",
        help="Alle Notes + Wrappers + Lessons mit derselben task_id (Phase E Task-Klammer)",
        endpoints=("GET /agent/vault/related/{task_id}",),
        scope="vault:read",
        handler=_cmd_vault_related,
        add_args=_add_vault_related_args,
    ),
    "vault-write": CommandSpec(
        name="vault-write",
        help="Vault-Note via Inbox-API schreiben (für cross-agent shared paths)",
        endpoints=("POST /agent/vault/note",),
        scope="vault:write",
        handler=_cmd_vault_write,
        add_args=_add_vault_write_args,
    ),
    "review": CommandSpec(
        name="review",
        help="Task zu Review übergeben (status → review). Registry-Repo-Karte: --pr N mitschicken",
        endpoints=_STATUS_ENDPOINT,
        scope="tasks:write",
        handler=_cmd_review,
        add_args=_add_review_args,
    ),
    "approve": CommandSpec(
        name="approve",
        help="Review approven (decision=approve). Optional --feedback als Notiz.",
        endpoints=("POST /boards/{board_id}/tasks/{task_id}/review",),
        scope="tasks:write",
        handler=_cmd_approve,
        add_args=_add_approve_args,
    ),
    "reject": CommandSpec(
        name="reject",
        help="Changes anfordern (decision=request_changes). --feedback ist Pflicht.",
        endpoints=("POST /boards/{board_id}/tasks/{task_id}/review",),
        scope="tasks:write",
        handler=_cmd_reject,
        add_args=_add_reject_args,
    ),
    "review-note": CommandSpec(
        name="review-note",
        help=(
            "Nachzuegler-Review auf einer bereits geschlossenen Karte festhalten "
            "(Kommentar + review_decision, KEIN Statuswechsel)."
        ),
        endpoints=("POST /boards/{board_id}/tasks/{task_id}/review-note",),
        scope="tasks:write",
        handler=_cmd_review_note,
        add_args=_add_review_note_args,
    ),
    "finish": CommandSpec(
        name="finish",
        help="Reflexion posten + Status setzen (atomic) — vermeidet 'Pflicht-Reflexion fehlt' 400",
        endpoints=(
            "POST /boards/{board_id}/tasks/{task_id}/comments",
            "PATCH /boards/{board_id}/tasks/{task_id}",
        ),
        scope="tasks:write",
        handler=_cmd_finish,
        add_args=_add_finish_args,
    ),
    "hold": CommandSpec(
        name="hold",
        help="C2: eigene Queue — noch nicht dispatchte Karte anhalten (Board Lead)",
        endpoints=("POST /boards/{board_id}/tasks/{task_id}/hold",),
        scope="tasks:manage",
        handler=_cmd_hold,
        add_args=_add_hold_args,
    ),
    "release": CommandSpec(
        name="release",
        help="C2: eigene Queue — zuvor gehaltene Karte wieder freigeben (Board Lead)",
        endpoints=("POST /boards/{board_id}/tasks/{task_id}/release",),
        scope="tasks:manage",
        handler=_cmd_release,
        add_args=_add_release_args,
    ),
    "reassign": CommandSpec(
        name="reassign",
        help="C2: eigene Queue — Karte an anderen Agenten umhaengen (Board Lead)",
        endpoints=("POST /boards/{board_id}/tasks/{task_id}/reassign",),
        scope="tasks:manage",
        handler=_cmd_reassign,
        add_args=_add_reassign_args,
    ),
    "blocked": CommandSpec(
        name="blocked",
        help="Task blockieren mit Frage/Beschreibung",
        endpoints=_STATUS_ENDPOINT,
        scope="tasks:write",
        handler=_cmd_blocked,
        add_args=_add_blocked_args,
    ),
    "park": CommandSpec(
        name="park",
        help="Task zurueckstellen (inbox) statt blockieren — Lead-Werkzeug fuer Umsortierungen",
        endpoints=(
            "GET /boards/{board_id}/tasks/{task_id}/detail",
            "PATCH /boards/{board_id}/tasks/{task_id}",
            "POST /boards/{board_id}/tasks/{task_id}/comments",
        ),
        scope="tasks:write",
        handler=_cmd_park,
        add_args=_add_park_args,
    ),
    "failed": CommandSpec(
        name="failed",
        help="Task als failed markieren",
        endpoints=(
            "PATCH /boards/{board_id}/tasks/{task_id}",
            "POST /boards/{board_id}/tasks/{task_id}/comments",
        ),
        scope="tasks:write",
        handler=_cmd_failed,
        add_args=_add_failed_args,
    ),
    "comment": CommandSpec(
        name="comment",
        help="Kommentar posten (progress/blocker/feedback/resolution[terminal]/...). "
             "--task-id fuer fremde Karten ohne aktiven Task (Board Lead, Scope tasks:manage). "
             "Aus dem Chat: `message` mit --task-id genuegt tasks:write; gespeichert als "
             "Chat-Antwort, keine Aktivitaet des Laufs.",
        endpoints=(
            "POST /boards/{board_id}/tasks/{task_id}/comments",
            "POST /tasks/{task_id}/comments",
        ),
        scope="tasks:write",  # --task-id braucht zusaetzlich tasks:manage (backend-geprueft); Ausnahme: message aus einer Chat-Session (X-MC-Session-Role=chat) reicht tasks:write
        handler=_cmd_comment,
        add_args=_add_comment_args,
    ),
    "checklist": CommandSpec(
        name="checklist",
        help="Checklist verwalten (add/done/list)",
        endpoints=(
            "POST /boards/{board_id}/tasks/{task_id}/checklist",
            "PATCH /boards/{board_id}/tasks/{task_id}/checklist/{item_id}",
            "GET /boards/{board_id}/tasks/{task_id}/checklist",
        ),
        scope="tasks:write",
        handler=_cmd_checklist,
        add_args=_add_checklist_args,
    ),
    "question": CommandSpec(
        name="question",
        help="Klärungsfrage an den Operator stellen",
        endpoints=("POST /boards/{board_id}/clarification",),
        scope="tasks:help",  # backend require_scope(Scope.TASKS_HELP) — Aligned with agent_scoped.py:2179
        handler=_cmd_question,
        add_args=_add_question_args,
    ),
    "ask": CommandSpec(
        name="ask",
        help="Frage stellen — non-blocking (weiterarbeiten) oder --blocking (Status -> waiting)",
        endpoints=("POST /tasks/current/ask",),
        scope="chat:write",  # backend require_scope(Scope.CHAT_WRITE)
        handler=_cmd_ask,
        add_args=_add_ask_args,
    ),
    "group-doc": CommandSpec(
        name="group-doc",
        help="Ergebnis-Dokument der eigenen Gruppe schreiben (nur als Lead)",
        endpoints=("PUT /groups/{group_id}/document",),
        scope="chat:write",  # backend require_scope(Scope.CHAT_WRITE) + Lead-Pruefung
        handler=_cmd_group_doc,
        add_args=_add_group_doc_args,
    ),
    "msg": CommandSpec(
        name="msg",
        help="Nachricht (message/status/decision) in einen Thread posten — keine Fragen (siehe `mc ask`)",
        endpoints=(
            "POST /tasks/current/messages",
            "POST /threads/{thread_id}/messages",
        ),
        scope="chat:write",  # backend require_scope(Scope.CHAT_WRITE)
        handler=_cmd_msg,
        add_args=_add_msg_args,
    ),
    "inbox": CommandSpec(
        name="inbox",
        help="Neue Thread-Nachrichten abholen + pro Thread acken (Nudge+Pull, auf 📬-Weckruf)",
        endpoints=("GET /me/inbox", "POST /me/inbox/ack", "GET /comms/inbox", "POST /comms/inbox/ack"),
        # Verified 2026-07-28 (Card-verb-scope contract, PR card-verbs-by-scope):
        # routers/agents.py "/agent/me/inbox" and "/agent/me/inbox/ack" both
        # hang only on Depends(require_agent) — no require_scope. Was
        # mislabeled "chat:write" (an approximation of what inbox is *for*,
        # not what the endpoint checks); corrected so CARD.md's scope filter
        # (agent_doc_constants.CANONICAL_VERB_SCOPES) can trust this field.
        scope="",
        handler=_cmd_inbox,
        add_args=lambda p: p.add_argument(
            "--peek", action="store_true",
            help="Terminal session only: show without acking",
        ),
    ),
    "thread": CommandSpec(
        name="thread",
        help="Eigenen Task-Thread nachlesen (read-only, ackt NICHT — dafuer ist `mc inbox` da)",
        endpoints=("GET /me/thread",),
        scope="tasks:read",  # backend require_scope(Scope.TASKS_READ)
        handler=_cmd_thread,
        add_args=_add_thread_args,
    ),
    "ext": CommandSpec(
        name="ext",
        help="Ask the operator for a skill: `mc ext search|request|status` (never installs itself)",
        endpoints=(
            "POST /install-requests",
            "GET /install-requests",
            "GET /install-requests/search",
            "GET /install-requests/{approval_id}",
        ),
        scope="",  # require_agent only (routers/install_requests.py)
        handler=_cmd_ext,
        add_args=_add_ext_args,
    ),
    "box": CommandSpec(
        name="box",
        help="Box facts (read-only): `mc box status [slug]` — engine, model, running requests, switch lock",
        endpoints=("GET /boxes/status",),
        scope="tasks:read",  # backend require_scope(Scope.TASKS_READ) — ADR-100
        handler=_cmd_box,
        add_args=_add_box_args,
    ),
    "search": CommandSpec(
        name="search",
        help="Web search through MC: `mc search <words> [--lang de] [--n 8]` — title, url, snippet",
        endpoints=("GET /search",),
        scope="",  # routers/search.py: require_user_or_agent, no scope
        handler=_cmd_search,
        add_args=_add_search_args,
    ),
    "hello": CommandSpec(
        name="hello",
        help="Terminal session: enroll with a guest card (ADR-100) — writes its own session token",
        endpoints=("POST /comms/hello",),
        scope="",  # guest-card token, not an agent scope
        handler=_cmd_hello,
        add_args=_add_hello_args,
    ),
    "bye": CommandSpec(
        name="bye",
        help="Terminal session: end the own session token (ADR-100)",
        endpoints=("POST /comms/bye",),
        scope="comms:talk",
        handler=_cmd_bye,
    ),
    "who": CommandSpec(
        name="who",
        help="Who is reachable across harnesses — alive and listening, kept apart (ADR-100)",
        endpoints=("GET /comms/who",),
        scope="comms:talk",
        handler=_cmd_who,
        add_args=_add_who_args,
    ),
    "send": CommandSpec(
        name="send",
        help="Message to one named session (information only, never a permission; ADR-100)",
        endpoints=("POST /comms/send",),
        scope="comms:talk",
        handler=_cmd_send,
        add_args=_add_send_args,
    ),
    "presence": CommandSpec(
        name="presence",
        help="Sign of life + listening/busy/task (terminal-session hooks; ADR-100)",
        endpoints=("POST /comms/presence",),
        scope="comms:talk",
        handler=_cmd_presence,
        add_args=_add_presence_args,
    ),
    "help": CommandSpec(
        name="help",
        help="Hilfe von anderem Agent anfordern",
        endpoints=("POST /boards/{board_id}/help-request",),
        scope="tasks:help",  # backend require_scope(Scope.TASKS_HELP) — Aligned with agent_scoped.py:2074
        handler=_cmd_help,
        add_args=_add_help_args,
    ),
    "delegate": CommandSpec(
        name="delegate",
        help="Subtask an anderen Agent delegieren + Parent blockieren (atomic, keine Approval)",
        endpoints=("POST /boards/{board_id}/delegate",),
        scope="tasks:create",
        handler=_cmd_delegate,
        add_args=_add_delegate_args,
    ),
    "deliverable": CommandSpec(
        name="deliverable",
        help="Deliverable registrieren",
        endpoints=(
            "POST /me/deliverable",                                      # primary (auto-resolves task)
            "POST /boards/{board_id}/tasks/{task_id}/deliverables",      # fallback (old backend)
        ),
        scope="tasks:write",
        handler=_cmd_deliverable,
        add_args=_add_deliverable_args,
    ),
    "deliverable-get": CommandSpec(
        name="deliverable-get",
        help="Deliverable-Inhalt (mit content-Feld) lesen — Verifikations-Route",
        endpoints=("GET /boards/{board_id}/tasks/{task_id}/deliverables/{deliverable_id}",),
        scope="tasks:read",
        handler=_cmd_deliverable_get,
        add_args=_add_deliverable_get_args,
    ),
    "report": CommandSpec(
        name="report",
        help=(
            "Report an den Operator senden — wohin (Telegram, Slack, …), "
            "entscheidet die Server-Konfiguration (Info-Delivery am Task-Ende)"
        ),
        endpoints=(
            "POST /me/report",      # primary (kanal-neutral, auto-resolves task)
            "POST /me/telegram",    # fallback (aelteres Backend ohne /me/report)
            "POST /telegram/send",  # fallback (aeltestes Backend ohne /me/*)
        ),
        scope="chat:write",
        handler=_cmd_report,
        add_args=_add_report_args,
    ),
    "telegram": CommandSpec(
        name="telegram",
        help=(
            "Report an den Operator senden (Alias von `mc report` — "
            "historischer Name, Info-Delivery am Task-Ende)"
        ),
        endpoints=(
            "POST /me/report",      # primary (same handler as `mc report`)
            "POST /me/telegram",    # fallback (aelteres Backend ohne /me/report)
            "POST /telegram/send",  # fallback (aeltestes Backend ohne /me/*)
        ),
        scope="chat:write",
        handler=_cmd_telegram,
        add_args=_add_telegram_args,
    ),
    "verify": CommandSpec(
        name="verify",
        help="Visual Verification: Screenshots + Metrics + Telegram-Anhang via mc-playwright",
        endpoints=("POST /tasks/{task_id}/visual-verify",),
        scope="chat:write",
        handler=_cmd_verify,
        add_args=_add_verify_args,
    ),
    "pdf": CommandSpec(
        name="pdf",
        help="Markdown → PDF via mc-playwright Sidecar (keine lokale Chrome-Installation noetig)",
        endpoints=(
            "POST /me/pdf",                                    # primary (auto-resolves task)
            "POST /boards/{board_id}/tasks/{task_id}/pdf",     # fallback (old backend)
        ),
        scope="tasks:write",
        handler=_cmd_pdf,
        add_args=_add_pdf_args,
    ),
    "memory": CommandSpec(
        name="memory",
        help="Memory-Suche (Qdrant + Board-Memory)",
        endpoints=(
            "GET /me/memory/search",           # added by A3
            "POST /memory/query",              # fallback
        ),
        scope="memory:read",
        handler=_cmd_memory,
        add_args=_add_memory_args,
    ),
    "recover": CommandSpec(
        name="recover",
        help="Aktuellen Task-Prompt nach Restart/Crash neu holen",
        endpoints=("GET /me/active-task-recovery",),
        # Verified 2026-07-28: routers/agents.py "/agent/me/active-task-recovery"
        # hangs only on Depends(require_agent) — no require_scope. Was
        # mislabeled "tasks:read" (a plausible-looking but unverified guess);
        # corrected for the CARD.md scope filter contract (see "inbox" above).
        scope="",
        handler=_cmd_recover,
        add_args=_add_recover_args,
    ),
    "me": CommandSpec(
        name="me",
        help="Eigene Agent-Info (id, role, scopes, current_task, cli_skills/plugins)",
        endpoints=("GET /me",),
        # Verified 2026-07-28: routers/agent_scoped.py "/me" hangs only on
        # Depends(require_agent) — docstring says explicitly "No scope
        # requirement — any authenticated agent may look up itself." Was
        # mislabeled "heartbeat" (a stand-in for "any auth suffices", not
        # what the endpoint checks); corrected for the CARD.md scope filter
        # contract (see "inbox" above).
        scope="",
        handler=_cmd_me,
        add_args=_add_me_args,
    ),
    "projects": CommandSpec(
        name="projects",
        help="The board's projects (name, status, repo/path) — not folders on disk",
        endpoints=("GET /boards/{board_id}/projects",),
        scope="tasks:read",
        handler=_cmd_projects,
        add_args=_add_projects_args,
    ),
    "project": CommandSpec(
        name="project",
        help="One project with phases and briefing — mc project <id-or-name>",
        endpoints=("GET /boards/{board_id}/projects", "GET /projects/{project_id}"),
        scope="project:read",
        handler=_cmd_project,
        add_args=_add_project_args,
    ),
    "agents": CommandSpec(
        name="agents",
        help="The board's agents (name, role, lead) with reachability from comms/who",
        endpoints=("GET /boards/{board_id}/agents", "GET /comms/who"),
        scope="tasks:read",
        handler=_cmd_agents,
        add_args=_add_agents_args,
    ),
    "plugin-list": CommandSpec(
        name="plugin-list",
        help="Shared-Cache Plugins auflisten (Board-Lead-only)",
        endpoints=("GET /plugins",),
        scope="agents:manage",
        handler=_cmd_plugin_list,
        add_args=_add_plugin_list_args,
    ),
    "plugin-show": CommandSpec(
        name="plugin-show",
        help="Aktuelle Plugin-Allowlist eines Workers zeigen",
        endpoints=("GET /agents/{target_agent_id}/plugins",),
        scope="agents:manage",
        handler=_cmd_plugin_show,
        add_args=_add_plugin_show_args,
    ),
    "plugin-assign": CommandSpec(
        name="plugin-assign",
        help="Plugin-Allowlist eines Workers setzen (replace)",
        endpoints=("PATCH /agents/{target_agent_id}/plugins",),
        scope="agents:manage",
        handler=_cmd_plugin_assign,
        add_args=_add_plugin_assign_args,
    ),
    "plugin-unassign": CommandSpec(
        name="plugin-unassign",
        help="Ein Plugin aus der Allowlist eines Workers entfernen",
        endpoints=("PATCH /agents/{target_agent_id}/plugins",),
        scope="agents:manage",
        handler=_cmd_plugin_unassign,
        add_args=_add_plugin_unassign_args,
    ),
    "worker-restart": CommandSpec(
        name="worker-restart",
        help="Worker-Session eines CLI-Bridge Agents neu starten (claude in tmux reload)",
        endpoints=("POST /agents/{target_agent_id}/worker/restart",),
        scope="agents:manage",
        handler=_cmd_worker_restart,
        add_args=_add_worker_restart_args,
    ),
    "remember": CommandSpec(
        name="remember",
        help="Schnell etwas im Vault merken (Shortcut fuer vault-write)",
        endpoints=("POST /agent/vault/note",),
        scope="vault:write",
        handler=_cmd_remember,
        add_args=_add_remember_args,
    ),
    "file-answer": CommandSpec(
        name="file-answer",
        help="Recherche-Ergebnis als Vault-Note speichern",
        endpoints=("POST /agent/vault/file-answer",),
        scope="vault:write",
        handler=_cmd_file_answer,
        add_args=_add_file_answer_args,
    ),
    "docs": CommandSpec(
        name="docs",
        help="L2 Reference Doc lesen (lokal, kein Netzwerk) — mc docs [topic]",
        endpoints=(),
        scope="",
        handler=_cmd_docs,
        add_args=_add_docs_args,
    ),
}
