"""Approval cards never show a finished backend sentence in one language.

Every place in the backend that creates an approval card stamps the card's
words as code + params (``payload["i18n"]``, see ``app.services.approval_text``)
so the web card renders them from the UI catalogs in the viewer's language.
The English ``description`` next to it stays the fallback for Telegram/Slack,
logs and rows written before the code existed.

``test_server_text_codes.py`` already checks that every code has words in both
catalogs; this file checks that no approval creation site forgets the code, and
that old rows with the structured fields still get one when they are listed.
"""

from __future__ import annotations

import ast
from pathlib import Path

import pytest

from app.services import approval_text

APP = Path(__file__).resolve().parents[1] / "app"

# Approval types whose web card does not render the backend description, or
# whose description is the requesting agent's own words (content, not UI prose).
EXEMPT: dict[str, str] = {
    "install_skill": "own InstallRequestCard, built from structured payload",
    "install_plugin": "own InstallRequestCard",
    "install_mcp": "own InstallRequestCard",
    "uninstall_skill": "own InstallRequestCard",
    "uninstall_plugin": "own InstallRequestCard",
    "uninstall_mcp": "own InstallRequestCard",
    "x_post": "own XPostApprovalCard (tweet preview)",
    "bench_result": "own BenchResultCard",
    "<agent request>": "agent-authored description via POST /agent/boards/{id}/approvals",
}

# Functions that create a card for a caller-supplied type (the caller carries
# the code), or only install/uninstall types (own InstallRequestCard), or a
# registered request kind (``request_kinds.file_request`` stamps the kind's
# ``i18n_code``; tests/test_request_kinds_route4.py checks every kind).
PASS_THROUGH = {"enforce_autonomy", "agent_request_approval", "create_install_request", "file_request"}


def _module_constants(tree: ast.Module) -> dict[str, str]:
    out: dict[str, str] = {}
    for node in tree.body:
        if isinstance(node, ast.Assign) and isinstance(node.value, ast.Constant) and isinstance(node.value.value, str):
            for target in node.targets:
                if isinstance(target, ast.Name):
                    out[target.id] = node.value.value
    return out


def _action_type(call: ast.Call, constants: dict[str, str]) -> str:
    for kw in call.keywords:
        if kw.arg == "action_type":
            if isinstance(kw.value, ast.Constant):
                return str(kw.value.value)
            if isinstance(kw.value, ast.Name):
                return constants.get(kw.value.id, f"<name:{kw.value.id}>")
            return "<expr>"
        if kw.arg is None:  # **payload.model_dump()
            return "<agent request>"
    if call.args and isinstance(call.args[0], (ast.Constant, ast.Name)):
        arg = call.args[0]
        return str(arg.value) if isinstance(arg, ast.Constant) else constants.get(arg.id, f"<name:{arg.id}>")
    return "<expr>"


def _dict_has_i18n(node: ast.AST | None) -> bool:
    """A dict literal with an ``"i18n"`` key whose value is not a literal None."""
    if not isinstance(node, ast.Dict):
        return False
    return any(
        isinstance(k, ast.Constant) and k.value == "i18n"
        and not (isinstance(v, ast.Constant) and v.value is None)
        for k, v in zip(node.keys, node.values)
    )


def _name_gets_i18n(func: ast.AST, name: str) -> bool:
    """``name`` is given an ``"i18n"`` key in ``func``: ``name["i18n"] = …`` or
    ``name = {…, "i18n": …}``."""
    for node in ast.walk(func):
        if not isinstance(node, ast.Assign):
            continue
        for target in node.targets:
            if (
                isinstance(target, ast.Subscript)
                and isinstance(target.value, ast.Name) and target.value.id == name
                and isinstance(target.slice, ast.Constant) and target.slice.value == "i18n"
            ):
                return True
            if isinstance(target, ast.Name) and target.id == name and _dict_has_i18n(node.value):
                return True
    return False


def _stamps_i18n(call: ast.Call, func: ast.AST) -> bool:
    """True when THIS call's ``payload=`` carries the code: a dict literal with
    an ``"i18n"`` key, or a local name that gets one in the same function.
    Checked per call, not per function, so a second card next to a stamped
    one is still caught."""
    payload = next((kw.value for kw in call.keywords if kw.arg == "payload"), None)
    if _dict_has_i18n(payload):
        return True
    return isinstance(payload, ast.Name) and _name_gets_i18n(func, payload.id)


def creation_sites(root: Path = APP) -> list[tuple[str, str, str, bool]]:
    """(file, function, action_type, stamps_i18n) for every ``Approval(...)``
    and every ``enforce_autonomy(...)`` call under ``root``."""
    sites: list[tuple[str, str, str, bool]] = []
    for path in sorted(root.rglob("*.py")):
        tree = ast.parse(path.read_text(encoding="utf-8"))
        constants = _module_constants(tree)
        for func in ast.walk(tree):
            if not isinstance(func, (ast.FunctionDef, ast.AsyncFunctionDef)):
                continue
            for node in ast.walk(func):
                if not isinstance(node, ast.Call):
                    continue
                name = getattr(node.func, "id", None) or getattr(node.func, "attr", None)
                if name not in {"Approval", "enforce_autonomy"} or func.name in PASS_THROUGH:
                    continue
                if name == "Approval" and not node.keywords:
                    continue
                sites.append((
                    str(path.relative_to(root)), func.name,
                    _action_type(node, constants), _stamps_i18n(node, func),
                ))
    return sites


_SCANNER_PROBE = '''
from app.services.activity import i18n_payload


async def stamped_and_new(session, task, row):
    session.add(Approval(action_type="review_stuck", description="d",
                         payload={"i18n": i18n_payload("approval_review_stuck", {})}))
    session.add(Approval(action_type="brand_new_type", description=f"Neue Karte {task}"))


async def only_reads_i18n(session, row):
    if row.payload.get("i18n"):
        return
    session.add(Approval(action_type="another_new_type", description="Hallo Welt"))


async def none_stamp(session, code):
    session.add(Approval(action_type="none_type", description="d", payload={"i18n": None}))


async def unstamped_name(session, task):
    data = {"task": task}
    session.add(Approval(action_type="name_type", description="d", payload=data))


async def stamped_name(session, task):
    data = {"task": task}
    data["i18n"] = i18n_payload("approval_review_stuck", {})
    session.add(Approval(action_type="name_ok", description="d", payload=data))
    await enforce_autonomy(session, action_type="gate_ok", description="d",
                           payload={"i18n": i18n_payload("approval_adr_gate", {})})
'''


def test_scanner_checks_each_card_not_each_function(tmp_path) -> None:
    """Self-test of the guard: a new card beside a stamped one, a function that
    only reads ``i18n``, a literal None stamp and an unstamped local payload
    are all reported; real stamps are not."""
    (tmp_path / "probe.py").write_text(_SCANNER_PROBE, encoding="utf-8")
    stamps = {t: s for _f, _fn, t, s in creation_sites(tmp_path)}
    assert stamps == {
        "review_stuck": True, "brand_new_type": False, "another_new_type": False,
        "none_type": False, "name_type": False, "name_ok": True, "gate_ok": True,
    }


def test_scan_finds_the_creation_sites() -> None:
    types = {t for _f, _fn, t, _s in creation_sites()}
    assert {"spawn_agent", "clarification_question", "blocker_decision", "adr_gate",
            "loop_gate", "group_gate", "comms_continue"} <= types


def test_every_approval_type_carries_catalog_words() -> None:
    missing = [
        f"{f}::{fn} ({t})"
        for f, fn, t, stamps in creation_sites()
        if t not in EXEMPT and not stamps
    ]
    assert missing == [], (
        "These approval cards would show the backend sentence in one language. "
        "Put i18n_payload(<code>, params) into payload['i18n'] and add the code "
        "under serverText in messages/en.json and de.json: " + ", ".join(missing)
    )


def test_no_unresolved_action_types() -> None:
    odd = [f"{f}::{fn} ({t})" for f, fn, t, _s in creation_sites() if t.startswith("<") and t not in EXEMPT]
    assert odd == []


# ── rows written before their creator stamped a code ──────────────────────


@pytest.mark.parametrize(
    ("action_type", "payload", "code", "params"),
    [
        (
            "spawn_agent",
            {"name": "Scout", "role": "researcher", "reason": "needs web research"},
            "approval_spawn_agent",
            {"name": "Scout", "role": "researcher", "reason": "needs web research"},
        ),
        (
            "clarification_question",
            {"agent_name": "worker", "question": "Which branch?"},
            "approval_clarification_question",
            {"agent": "worker", "question": "Which branch?"},
        ),
        (
            "blocker_decision",
            {"blocked_agent_name": "worker", "task_title": "Fix login"},
            "approval_blocker_decision",
            {"agent": "worker", "task": "Fix login"},
        ),
        (
            "blocker_decision",
            {"task_title": "Fix login"},
            "approval_blocker_decision_no_agent",
            {"task": "Fix login"},
        ),
    ],
)
def test_old_row_with_structured_fields_gets_a_code(action_type, payload, code, params) -> None:
    row = {"action_type": action_type, "description": "old sentence", "payload": payload}
    out = approval_text.with_legacy_i18n(row)
    assert out["payload"]["i18n"] == {"code": code, "params": params}
    assert out["description"] == "old sentence"


@pytest.mark.parametrize(
    "row",
    [
        {"action_type": "spawn_agent", "description": "d", "payload": {"name": "Scout"}},
        {"action_type": "blocker_decision", "description": "d", "payload": {"source": "lifecycle_watchdog"}},
        {"action_type": "dependency_zombie", "description": "d", "payload": None},
        {"action_type": "spawn_agent", "description": "d", "payload": None},
    ],
)
def test_old_row_without_the_fields_keeps_its_description(row) -> None:
    assert approval_text.with_legacy_i18n(dict(row)) == row


def test_a_stamped_code_is_never_overwritten() -> None:
    stamped = {"code": "approval_spawn_agent", "params": {"name": "A", "role": "r", "reason": "x"}}
    row = {
        "action_type": "spawn_agent", "description": "d",
        "payload": {"name": "B", "role": "r", "reason": "y", "i18n": stamped},
    }
    assert approval_text.with_legacy_i18n(row)["payload"]["i18n"] == stamped


# ── end to end: the spawn request stamps the code; the list fills old rows ──


async def test_spawn_request_stamps_the_card_words_and_an_english_fallback(client):
    import uuid

    from sqlmodel.ext.asyncio.session import AsyncSession

    from app.models.approval import Approval
    from tests.conftest import test_engine
    from tests.test_operator_gates_pr_v import LEAD_SCOPES, _board_lead

    _, token = await _board_lead(LEAD_SCOPES)
    name = f"Spawn {uuid.uuid4().hex[:6]}"
    resp = await client.post("/api/v1/agent/agents/request-spawn", json={
        "name": name, "role": "developer", "reason": "needs a second pair of hands",
        "scopes": ["tasks:read", "chat:write"],
    }, headers={"Authorization": f"Bearer {token}"})
    assert resp.status_code == 200, resp.text
    async with AsyncSession(test_engine, expire_on_commit=False) as s:
        approval = await s.get(Approval, uuid.UUID(resp.json()["approval_id"]))
    assert approval.payload["i18n"] == {
        "code": "approval_spawn_agent",
        "params": {"name": name, "role": "developer", "reason": "needs a second pair of hands"},
    }
    assert approval.payload["name"] == name  # the structured fields stay as they were
    assert approval.description.endswith(f"requests a new agent '{name}' (developer): needs a second pair of hands")


async def test_list_gives_an_old_row_its_code(auth_client):
    from tests.test_operator_gates_pr_v import _pending

    old_id = await _pending("spawn_agent", {"name": "Scout", "role": "researcher", "reason": "web"})
    bare_id = await _pending("dependency_zombie", None)
    resp = await auth_client.get("/api/v1/approvals")
    assert resp.status_code == 200, resp.text
    rows = {r["id"]: r for r in resp.json()}
    assert rows[str(old_id)]["payload"]["i18n"]["code"] == "approval_spawn_agent"
    assert rows[str(old_id)]["description"] == "gate probe"
    assert "i18n" not in (rows[str(bare_id)]["payload"] or {})


# ── creation-site builders always return a code ───────────────────────────


def test_creation_builders_never_return_none() -> None:
    """A creation site stores what the builder returns under ``"i18n"``; a None
    there would let the card fall back to the English sentence in a German UI."""
    assert approval_text.spawn_agent("", "", "")["code"] == "approval_spawn_agent"
    assert approval_text.clarification_question("", "")["code"] == "approval_clarification_question"
    assert approval_text.blocker_decision("", "")["code"] == "approval_blocker_decision_no_agent"
    assert approval_text.blocker_decision("worker", "Fix login") == {
        "code": "approval_blocker_decision", "params": {"agent": "worker", "task": "Fix login"},
    }


# ── watchdog notices (the default path for these escalations) ─────────────
# With notice_only_escalations_enabled (default True) dependency_zombie,
# review_stuck and lead_escalation raise an operator.notice instead of a card.
# Its title is the visible text: English fallback plus a catalog code.

_GERMAN = ("wartet", "reagiert", "ESKALATION", "STUFE", "haengt", "noetig", "Pruefung", "Notiz", "erstellt")


def _raise_notice_calls() -> list[tuple[str, int, bool]]:
    out = []
    for path in sorted(APP.rglob("*.py")):
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
            if isinstance(node, ast.Call) and getattr(node.func, "id", None) == "raise_notice":
                has = any(kw.arg == "i18n" and isinstance(kw.value, ast.Tuple) for kw in node.keywords)
                out.append((str(path.relative_to(APP)), node.lineno, has))
    return out


def test_every_notice_carries_catalog_words() -> None:
    calls = _raise_notice_calls()
    assert len(calls) >= 4
    assert [f"{f}:{line}" for f, line, has in calls if not has] == []


def _notice_kwargs(mock) -> dict:
    mock.assert_awaited()
    return mock.await_args.kwargs


def _assert_english_notice(kwargs: dict, code: str) -> None:
    title, body = kwargs["title"], kwargs["body"]
    assert not [w for w in _GERMAN if w in title or w in body], (title, body)
    assert kwargs["i18n"][0] == code
    _assert_catalog_words(code, kwargs["i18n"][1])


def _assert_catalog_words(code: str, params: dict) -> None:
    import json

    messages = APP.parents[1] / "frontend-v2" / "messages"
    for locale in ("en", "de"):
        words = json.loads((messages / f"{locale}.json").read_text(encoding="utf-8"))["serverText"]
        assert code in words, (locale, code)
        words[code].format(**params)  # every placeholder has a param


async def test_review_stuck_notice_is_english_with_a_code(fake_redis, make_board, make_task):
    from unittest.mock import AsyncMock, patch

    from app.config import settings
    from app.services.watchdog.core import WatchdogService
    from tests.test_notice_only_escalations import _age_task, _session

    board = await make_board(name="I18nNotice", slug="i18n-notice-review")
    task = await make_task(board_id=board.id, title="Stuck review", status="review")
    await _age_task(task.id, 200)
    with patch.object(settings, "notice_only_escalations_enabled", True), \
         patch("app.services.watchdog.task_monitor.get_redis", AsyncMock(return_value=fake_redis)), \
         patch("app.services.watchdog.task_monitor.raise_notice", new_callable=AsyncMock) as notice, \
         patch("app.services.watchdog.task_monitor.emit_event", new_callable=AsyncMock) as emit:
        async with _session() as s:
            await WatchdogService()._check_review_tasks(s)
    _assert_english_notice(_notice_kwargs(notice), "notice_review_stuck")
    stuck = [c for c in emit.await_args_list if c.args[1] == "task.review_stuck"]
    assert stuck and not [w for w in _GERMAN if w in stuck[0].args[2]]
    assert stuck[0].kwargs["i18n"][0] == "review_stuck_noticed"
    _assert_catalog_words("review_stuck_noticed", stuck[0].kwargs["i18n"][1])
    _assert_catalog_words("review_stuck_approval", stuck[0].kwargs["i18n"][1])


async def test_dependency_zombie_notice_is_english_with_a_code(fake_redis):
    from unittest.mock import AsyncMock, patch

    from app.config import settings
    from tests.test_watchdog_dedup_and_renewal import _run_zombie_check, _setup_chain

    await _setup_chain(upstream_status="blocked", upstream_age_minutes=200, with_pending_approval=False)
    with patch.object(settings, "notice_only_escalations_enabled", True), \
         patch("app.services.watchdog.task_monitor.raise_notice", new_callable=AsyncMock) as notice:
        await _run_zombie_check(fake_redis)
    _assert_english_notice(_notice_kwargs(notice), "notice_dependency_zombie")


async def test_dependency_zombie_event_is_english_with_a_code(fake_redis):
    """The activity-feed event of a dependency zombie had a German title and
    no code (PR #1140 review); it now carries ``dependency_zombie_event``."""
    from unittest.mock import AsyncMock, patch

    from sqlmodel.ext.asyncio.session import AsyncSession

    from app.services.watchdog.core import WatchdogService
    from tests.conftest import test_engine
    from tests.test_watchdog_dedup_and_renewal import _naive_utcnow, _setup_chain

    await _setup_chain(upstream_status="failed", upstream_age_minutes=200, with_pending_approval=False)
    async with AsyncSession(test_engine, expire_on_commit=False) as s:
        with patch("app.services.watchdog.task_monitor.get_redis", AsyncMock(return_value=fake_redis)), \
             patch("app.services.watchdog.task_monitor.utcnow", _naive_utcnow), \
             patch("app.services.watchdog.task_monitor.raise_notice", new_callable=AsyncMock), \
             patch("app.services.watchdog.task_monitor.emit_event", new_callable=AsyncMock) as emit:
            await WatchdogService()._check_dependency_zombies(s)
    events = [c for c in emit.await_args_list if c.args[1] == "task.dependency_zombie"]
    assert events, "the zombie check emitted no task.dependency_zombie event"
    title = events[0].args[2]
    assert not [w for w in _GERMAN if w in title], title
    code, params = events[0].kwargs["i18n"]
    assert code == "dependency_zombie_event"
    assert params["status"] == "failed"
    _assert_catalog_words(code, params)


async def test_lead_escalation_notice_is_english_with_a_code(make_board, make_agent, make_task):
    from datetime import timedelta
    from unittest.mock import AsyncMock, patch

    from app.config import settings
    from app.utils import utcnow
    from tests.test_lead_escalation_second_stage import _add_stage1, _comments, _run_check, _session

    now = utcnow()
    board = await make_board(name="I18nLead", slug="i18n-notice-lead")
    await make_agent(name="Lead", board_id=board.id, is_board_lead=True, role="lead")
    worker = await make_agent(name="Worker", board_id=board.id, role="developer", last_seen_at=now)
    task = await make_task(
        board_id=board.id, title="Silent card", status="in_progress", assigned_agent_id=worker.id,
        ack_at=now - timedelta(minutes=75), started_at=now - timedelta(minutes=75),
        updated_at=now - timedelta(minutes=75),
    )
    await _add_stage1(task.id, "watchdog_notify", age_minutes=45)
    with patch.object(settings, "notice_only_escalations_enabled", True), \
         patch("app.services.watchdog.task_monitor.raise_notice", new_callable=AsyncMock) as notice:
        async with _session() as s:
            await _run_check(s)
    _assert_english_notice(_notice_kwargs(notice), "notice_lead_escalation")
    comment = (await _comments(task.id, "lead_escalated_notify"))[0].content
    assert not [w for w in _GERMAN if w in comment], comment


# ── promote approval: a reason code, not an English sentence as a param ────


def _promote_task(**fields):
    from types import SimpleNamespace

    base = {"autonomy_level": None, "approval_policy": None, "requires_auth": False,
            "needs_browser": False, "delegation_type": None, "tags": None,
            "credentials_encrypted": None, "credential_consent": None, "request_kind": None}
    return SimpleNamespace(**{**base, **fields})


@pytest.mark.parametrize(
    ("task", "parent", "code", "params"),
    [
        (_promote_task(approval_policy="always"), None, "approval_promote_policy", {"policy": "always"}),
        (_promote_task(tags=["deploy", "prod"]), None, "approval_promote_risky_tags", {"tags": "deploy, prod"}),
        (_promote_task(), _promote_task(request_kind="mixed"), "approval_promote_mixed_parent", {}),
        (_promote_task(requires_auth=True), None, "approval_promote_missing_credentials", {}),
    ],
)
def test_promote_card_words_come_from_a_reason_code(task, parent, code, params) -> None:
    import json

    from app.services.dispatch_gating import NEEDS_APPROVAL, HIGH_RISK_TAGS, promote_decision

    if code == "approval_promote_risky_tags":
        tags = sorted(HIGH_RISK_TAGS)[:2]
        task = _promote_task(tags=tags)
        params = {"tags": ", ".join(tags)}
    decision, reason = promote_decision(task, parent_task=parent)
    assert decision == NEEDS_APPROVAL
    assert (reason.code, reason.params) == (code, params)
    messages = APP.parents[1] / "frontend-v2" / "messages"
    for locale in ("en", "de"):
        words = json.loads((messages / f"{locale}.json").read_text(encoding="utf-8"))["serverText"]
        words[code].format(task="T", **params)


def test_every_needs_approval_branch_has_a_card_code() -> None:
    """A new NEEDS_APPROVAL branch in promote_decision must name its catalog code."""
    from app.services import dispatch_gating

    tree = ast.parse(Path(dispatch_gating.__file__).read_text(encoding="utf-8"))
    func = next(n for n in ast.walk(tree) if isinstance(n, ast.FunctionDef) and n.name == "promote_decision")
    returns = [
        r for r in ast.walk(func)
        if isinstance(r, ast.Return) and isinstance(r.value, ast.Tuple)
        and getattr(r.value.elts[0], "id", None) == "NEEDS_APPROVAL"
    ]
    assert len(returns) >= 4
    for r in returns:
        reason = r.value.elts[1]
        assert isinstance(reason, ast.Call) and len(reason.args) >= 2, ast.unparse(r)
        assert isinstance(reason.args[1], ast.Constant) and reason.args[1].value, ast.unparse(r)


def test_evaluate_promote_decision_keeps_its_shape() -> None:
    from app.services.dispatch_gating import NEEDS_APPROVAL, evaluate_promote_decision

    assert evaluate_promote_decision(_promote_task(requires_auth=True)) == (
        NEEDS_APPROVAL, "credentials/auth required but no credentials provided",
    )


# ── persona import card: the same skill list the English sentence shows ───


def test_persona_card_lists_skills_with_their_hash_prefix() -> None:
    from types import SimpleNamespace

    from app.services.extension_bundle import _persona_i18n

    skills = [SimpleNamespace(name="writer", sha256="a" * 64), SimpleNamespace(name="tester", sha256="b" * 64)]
    out = _persona_i18n("admin", "Helper", skills)
    assert out["params"]["skills"] == f"writer@{'a' * 12}, tester@{'b' * 12}"


# ── task timeline rows of coded notices (PR #1140 review BLOCKING) ─────────
# In notice-only mode the operator.notice row is the only visible form of a
# dependency_zombie / lead_escalation. Its detail used to be the whole detail
# dict as text — English title and body plus the raw ``i18n`` dict, also in
# the German view. Now the notice carries its body as a code too
# (``body_i18n``, the same words as the card of that type, with every fact:
# dependency status, minutes); the row sends the English body only as the
# fallback and never prints the dict.

from app.services.activity import i18n_payload  # noqa: E402


def _notice_body_calls() -> list[str]:
    missing = []
    for path in sorted(APP.rglob("*.py")):
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
            if isinstance(node, ast.Call) and getattr(node.func, "id", None) == "raise_notice":
                if not any(kw.arg == "body_i18n" and isinstance(kw.value, ast.Tuple) for kw in node.keywords):
                    missing.append(f"{path.relative_to(APP)}:{node.lineno}")
    return missing


def test_every_notice_carries_its_body_as_a_code() -> None:
    assert len(_raise_notice_calls()) >= 4
    assert _notice_body_calls() == []


def test_notice_timeline_detail_is_the_body_not_the_dict() -> None:
    from app.routers.tasks import _activity_detail_text

    detail = {
        "action_type": "dependency_zombie",
        "title": "Dependency stuck: 'A' waits on 'B'",
        "body": "Task 'A' waits on 'B', which is in status 'failed'.",
        "i18n": i18n_payload("notice_dependency_zombie", {"task": "A", "dep": "B"}),
        "body_i18n": i18n_payload("approval_dependency_zombie", {"task": "A", "dep": "B", "status": "failed"}),
    }
    text = _activity_detail_text("operator.notice", detail)
    assert text == detail["body"]


def test_timeline_detail_never_prints_the_i18n_key() -> None:
    from app.routers.tasks import _activity_detail_text

    coded = {"reason": "no ack", "i18n": i18n_payload("dispatch_escalation", {"task": "A"})}
    assert _activity_detail_text("task.dispatch_escalation", coded) == "reason: no ack"
    only_code = {"i18n": i18n_payload("promote_manual_wait", {"task": "A"})}
    assert _activity_detail_text("task.promote_manual_wait", only_code) is None


async def test_notice_timeline_row_over_the_api(auth_client, make_board, make_task, fake_redis) -> None:
    from unittest.mock import AsyncMock, patch

    from sqlmodel.ext.asyncio.session import AsyncSession

    from app.models.task import Task
    from app.services.operator_notices import raise_notice
    from tests.conftest import test_engine

    board = await make_board(name="I18nTimeline", slug="i18n-notice-timeline")
    task = await make_task(board.id, title="A")
    body = "Lead lead has not reacted to the lead notice on \"A\" for 45min"
    with patch("app.services.operator_notices.get_redis", AsyncMock(return_value=fake_redis)), \
         patch("app.services.operator_notices.send_report", new_callable=AsyncMock):
        async with AsyncSession(test_engine, expire_on_commit=False) as s:
            await raise_notice(
                s, action_type="lead_escalation", task=await s.get(Task, task.id),
                title="Escalation stage 2: 'A' - lead lead is not responding", body=body,
                i18n=("notice_lead_escalation", {"task": "A", "lead": "lead"}),
                body_i18n=("approval_lead_escalation", {"lead": "lead", "task": "A", "minutes": 45}),
            )
    resp = await auth_client.get(f"/api/v1/boards/{board.id}/tasks/{task.id}/timeline")
    assert resp.status_code == 200
    row = next(e for e in resp.json()["entries"] if (e["meta"] or {}).get("event_type") == "operator.notice")
    assert row["detail"] == body
    assert row["meta"]["detail"]["i18n"]["code"] == "notice_lead_escalation"
    assert row["meta"]["detail"]["body_i18n"] == {
        "code": "approval_lead_escalation", "params": {"lead": "lead", "task": "A", "minutes": 45},
    }


def _catalog_text(code: str, params: dict) -> dict[str, str]:
    import json

    messages = APP.parents[1] / "frontend-v2" / "messages"
    return {
        locale: json.loads((messages / f"{locale}.json").read_text(encoding="utf-8"))["serverText"][code]
        .format(**params)
        for locale in ("en", "de")
    }


async def test_dependency_zombie_notice_body_code_carries_the_status(fake_redis) -> None:
    from unittest.mock import AsyncMock, patch

    from app.config import settings
    from tests.test_watchdog_dedup_and_renewal import _run_zombie_check, _setup_chain

    await _setup_chain(upstream_status="blocked", upstream_age_minutes=200, with_pending_approval=False)
    with patch.object(settings, "notice_only_escalations_enabled", True), \
         patch("app.services.watchdog.task_monitor.raise_notice", new_callable=AsyncMock) as notice:
        await _run_zombie_check(fake_redis)
    code, params = _notice_kwargs(notice)["body_i18n"]
    assert params["status"] == "blocked"
    for text in _catalog_text(code, params).values():
        assert "blocked" in text


async def test_lead_escalation_notice_body_code_carries_the_minutes(make_board, make_agent, make_task) -> None:
    from datetime import timedelta
    from unittest.mock import AsyncMock, patch

    from app.config import settings
    from app.utils import utcnow
    from tests.test_lead_escalation_second_stage import _add_stage1, _run_check, _session

    now = utcnow()
    board = await make_board(name="I18nLeadMin", slug="i18n-notice-lead-min")
    await make_agent(name="Lead", board_id=board.id, is_board_lead=True, role="lead")
    worker = await make_agent(name="Worker", board_id=board.id, role="developer", last_seen_at=now)
    task = await make_task(
        board_id=board.id, title="Silent card", status="in_progress", assigned_agent_id=worker.id,
        ack_at=now - timedelta(minutes=75), started_at=now - timedelta(minutes=75),
        updated_at=now - timedelta(minutes=75),
    )
    await _add_stage1(task.id, "watchdog_notify", age_minutes=45)
    with patch.object(settings, "notice_only_escalations_enabled", True), \
         patch("app.services.watchdog.task_monitor.raise_notice", new_callable=AsyncMock) as notice:
        async with _session() as s:
            await _run_check(s)
    code, params = _notice_kwargs(notice)["body_i18n"]
    assert isinstance(params.get("minutes"), int) and params["minutes"] >= 45
    for text in _catalog_text(code, params).values():
        assert str(params["minutes"]) in text
