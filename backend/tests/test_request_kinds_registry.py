"""The approval registry (ADR-110 §8, PR 3a): entries, the frozen legacy
list, one gate, no overlay hooks, and the ratchets that make a new kind
register.

Behaviour equality of every existing kind is held by
``tests/test_approval_kinds_golden.py``.
"""
from __future__ import annotations

import ast
import re
import sys
import uuid
from datetime import timedelta
from pathlib import Path
from types import SimpleNamespace

import pytest
from pydantic import BaseModel, ConfigDict
from sqlmodel.ext.asyncio.session import AsyncSession

from app.auth import Role
from app.services import request_kinds as rk
from tests.conftest import test_engine

APP = Path(__file__).resolve().parents[1] / "app"

# A pinned copy of the frozen legacy list. It may only lose entries (a kind
# moves into the registry); adding one here is the ratchet failing by hand.
PINNED_LEGACY = frozenset({
    "blocker_decision", "promote_approval", "visual_review", "clarification_question",
    "loop_gate", "group_gate", "spawn_agent", "x_post",
    "dispatch_escalation", "lead_escalation", "review_escalation", "review_stuck",
    "dependency_zombie", "spawn_timeout",
    "bench_result", "comms_continue", "credential_read", "import_persona", "adr_gate",
    "deploy", "external_post", "config_change", "browser_action", "question",
    "code_change", "mark_done", "recovery_failed", "deployment",
})

INSTALL_KINDS = {"install_skill", "uninstall_skill", "install_plugin", "uninstall_plugin",
                 "install_mcp", "uninstall_mcp"}


# ── entries ──────────────────────────────────────────────────────────────


def test_install_kinds_are_registry_entries_with_their_declared_contract():
    reg = rk.registered()
    assert INSTALL_KINDS <= set(reg)
    for name in INSTALL_KINDS:
        k = reg[name]
        assert k.create_route == rk.CREATE_ROUTE_INSTALL_REQUESTS
        assert k.create_scopes == frozenset()  # the install route has its own guards
        assert k.required_role == Role.OPERATOR  # unchanged: operator decides installs
        assert k.ttl == timedelta(days=7)  # what install_requests stores
        assert k.restart == rk.RESTART_NONE  # runs inline in the resolve request
        assert k.on_rejected is not None
        assert rk.SERVER_FIELDS <= k.server_fields


def test_every_entry_declares_the_full_contract():
    for name, k in rk.registered().items():
        assert k.action_type == name
        assert issubclass(k.payload_model, BaseModel), name
        assert callable(k.execute) and callable(k.card), name
        assert k.create_route in rk.CREATE_ROUTES
        assert k.restart in rk.RESTART_RULES
        assert k.required_role in (Role.OPERATOR, Role.ADMIN)
        assert k.ttl > timedelta(0)
        assert isinstance(k.card({}), dict)


def _probe_kind(action_type: str, **over) -> rk.RequestKind:
    class P(BaseModel):
        model_config = ConfigDict(extra="forbid")
        text: str = ""

    async def _run(session, approval, actor):
        return None

    async def _target(session, payload):
        return "probe target"

    fields = dict(
        action_type=action_type, create_route=rk.CREATE_ROUTE_AGENT_APPROVALS,
        create_scopes=frozenset({"requests:create"}), payload_model=P, required_role=Role.ADMIN,
        ttl=timedelta(hours=1), restart=rk.RESTART_INTERRUPT, execute=_run, card=lambda p: {},
        label="Probe", target_name=_target, i18n_code="approval_request_probe",
    )
    fields.update(over)
    return rk.RequestKind(**fields)


@pytest.fixture
def probe_kind():
    """A temporary registered kind, removed afterwards."""
    name = f"probe_kind_{uuid.uuid4().hex[:6]}"
    kind = rk.register(_probe_kind(name))
    yield kind
    rk._REGISTRY.pop(name, None)


def test_register_refuses_duplicates_and_legacy_names():
    with pytest.raises(ValueError, match="twice"):
        rk.register(_probe_kind("install_skill"))
    with pytest.raises(ValueError, match="legacy"):
        rk.register(_probe_kind("spawn_agent"))


@pytest.mark.parametrize("bad", [
    {"create_route": "somewhere"},
    {"restart": "retry"},
    {"required_role": Role.VIEWER},
    {"ttl": timedelta(0)},
    {"server_fields": frozenset({"agent_id"})},
    # agent-route kinds (ADR-110 §8)
    {"create_scopes": frozenset()},
    {"restart": "none"},
    {"label": ""},
    {"target_name": None},
    {"i18n_code": ""},
])
def test_an_entry_with_a_broken_contract_is_refused(bad):
    with pytest.raises(ValueError):
        _probe_kind("broken_kind", **bad)


# ── the frozen legacy list (ratchet) ─────────────────────────────────────


def test_legacy_list_only_shrinks():
    assert rk.LEGACY_ACTION_TYPES <= PINNED_LEGACY, (
        "LEGACY_ACTION_TYPES grew — a new approval kind is a registry entry "
        f"(services/request_kinds), not a legacy type: {sorted(rk.LEGACY_ACTION_TYPES - PINNED_LEGACY)}"
    )
    assert not rk.LEGACY_ACTION_TYPES & set(rk.registered())


def _module_constants(tree: ast.Module) -> dict[str, str]:
    out = {}
    for node in tree.body:
        if isinstance(node, ast.Assign) and isinstance(node.value, ast.Constant) \
                and isinstance(node.value.value, str):
            for t in node.targets:
                if isinstance(t, ast.Name):
                    out[t.id] = node.value.value
    return out


# Sites that create an approval whose type is not a literal, each reviewed:
# the value is bounded by the code named here.
DYNAMIC_CREATE_SITES = {
    # f"{operation}_{type}" — both are Literals of the request model:
    # exactly the six registered install kinds.
    ("routers/install_requests.py", "create_install_request"),
    # enforce_autonomy(action_type, ...): callers pass literals or
    # ADR_GATE_ACTION_TYPE (found below as calls).
    ("services/autonomy.py", "enforce_autonomy"),
    # route 4, legacy branch: the body's type, refused unless it is in
    # LEGACY_ACTION_TYPES (PR 3b).
    ("routers/agent_scoped.py", "agent_request_approval"),
    # route 4, registered branch: kind.action_type of a registry entry.
    ("services/request_kinds/__init__.py", "file_request"),
}


def _owners(tree: ast.Module) -> dict[int, str]:
    """node id → name of the innermost enclosing function ("<module>")."""
    owner: dict[int, str] = {}
    for fn in ast.walk(tree):  # outer functions come first, inner ones override
        if isinstance(fn, (ast.FunctionDef, ast.AsyncFunctionDef)):
            for node in ast.walk(fn):
                owner[id(node)] = fn.name
    return owner


def _approval_names(tree: ast.Module) -> set[str]:
    """Names the model is bound to in this module (``import … as`` too)."""
    names = {"Approval"}
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom):
            for a in node.names:
                if a.name == "Approval" and a.asname:
                    names.add(a.asname)
    return names


def _is_model(node, names: set[str]) -> bool:
    return (isinstance(node, ast.Name) and node.id in names) or \
        (isinstance(node, ast.Attribute) and node.attr == "Approval")


def _call_name(node: ast.Call) -> str | None:
    return node.func.attr if isinstance(node.func, ast.Attribute) else getattr(node.func, "id", None)


_MODEL_BUILDERS = {"model_validate", "model_validate_json", "model_construct", "parse_obj", "construct",
                   "from_orm"}


def _created_types() -> tuple[set[str], set[tuple[str, str]]]:
    """Every action_type the code creates — ``Approval(action_type=...)``
    (a missing or non-literal type, ``**kw`` or ``Approval.model_validate``
    is a dynamic site), an assignment to ``.action_type`` (or ``setattr``),
    ``enforce_autonomy(<type>)`` positional or keyword — plus every type it
    compares against (``Approval.action_type == "x"``). Module level counts
    as ``<module>``."""
    found: set[str] = set()
    dynamic: set[tuple[str, str]] = set()
    for f in APP.rglob("*.py"):
        src = f.read_text()
        if not any(w in src for w in ("action_type", "Approval", "enforce_autonomy")):
            continue
        tree = ast.parse(src)
        consts = _module_constants(tree)
        owner = _owners(tree)
        names = _approval_names(tree)
        rel = str(f.relative_to(APP))

        def value_of(node):
            if isinstance(node, ast.Constant) and isinstance(node.value, str):
                return node.value
            if isinstance(node, ast.Name) and node.id in consts:
                return consts[node.id]
            return None

        def note(node, value_node):
            v = value_of(value_node) if value_node is not None else None
            if v is None:
                dynamic.add((rel, owner.get(id(node), "<module>")))
            else:
                found.add(v)

        for node in ast.walk(tree):
            if isinstance(node, ast.Call):
                name = _call_name(node)
                if _is_model(node.func, names):
                    kw = {k.arg: k.value for k in node.keywords}
                    note(node, kw.get("action_type"))
                elif name in _MODEL_BUILDERS and isinstance(node.func, ast.Attribute) \
                        and _is_model(node.func.value, names):
                    dynamic.add((rel, owner.get(id(node), "<module>")))
                elif name == "enforce_autonomy":
                    kw = {k.arg: k.value for k in node.keywords}
                    note(node, node.args[0] if node.args else kw.get("action_type"))
                elif name == "setattr" and len(node.args) >= 2 and isinstance(node.args[1], ast.Constant) \
                        and node.args[1].value == "action_type":
                    note(node, node.args[2] if len(node.args) > 2 else None)
            elif isinstance(node, (ast.Assign, ast.AnnAssign)):
                targets = node.targets if isinstance(node, ast.Assign) else [node.target]
                for t in _flat(targets):
                    if isinstance(t, ast.Attribute) and t.attr == "action_type":
                        note(node, node.value)
            elif isinstance(node, ast.Compare) and isinstance(node.left, ast.Attribute) \
                    and node.left.attr == "action_type" and _is_model(node.left.value, names):
                for comp in node.comparators:
                    v = value_of(comp)
                    if v is not None:
                        found.add(v)
    return found, dynamic


def _flat(targets):
    for t in targets:
        if isinstance(t, (ast.Tuple, ast.List)):
            yield from _flat(t.elts)
        else:
            yield t


def test_every_type_the_code_creates_is_registered_or_legacy():
    found, dynamic = _created_types()
    known = set(rk.registered()) | rk.LEGACY_ACTION_TYPES
    assert found, "the scan found nothing — it is broken"
    assert found - known == set(), (
        "new approval kinds must register (services/request_kinds, ADR-110 §8): "
        f"{sorted(found - known)}"
    )
    assert dynamic == DYNAMIC_CREATE_SITES, f"unreviewed dynamic approval creation: {sorted(dynamic)}"


@pytest.mark.parametrize("code, literal", [
    ("async def f(s):\n    s.add(Approval(action_type='brand_new_kind', description='x'))\n", "brand_new_kind"),
    ("from app.models.approval import Approval as Ap\nasync def f(s):\n    s.add(Ap(action_type='brand_new_kind'))\n",
     "brand_new_kind"),
    ("ROW = Approval(action_type='brand_new_kind')\n", "brand_new_kind"),
    ("async def f(s):\n    a = Approval(description='x')\n    a.action_type = 'brand_new_kind'\n", "brand_new_kind"),
    ("async def f(s):\n    await enforce_autonomy(action_type='brand_new_kind', session=s)\n", "brand_new_kind"),
    ("async def f(s, t):\n    await enforce_autonomy(t, s)\n", None),
    ("async def f(s, d):\n    s.add(Approval.model_validate(d))\n", None),
    ("async def f(s, d):\n    s.add(Approval(**d))\n", None),
    ("async def f(s, a, t):\n    setattr(a, 'action_type', t)\n", None),
])
def test_ratchet_sabotage_every_creation_form_is_caught(tmp_path, monkeypatch, code, literal):
    fake_app = tmp_path / "app"
    (fake_app / "services").mkdir(parents=True)
    (fake_app / "services" / "new.py").write_text(code)
    monkeypatch.setattr(sys.modules[__name__], "APP", fake_app)
    found, dynamic = _created_types()
    if literal:
        assert literal in found
        assert literal not in set(rk.registered()) | rk.LEGACY_ACTION_TYPES
    else:
        assert dynamic, "a non-literal creation must be a reviewed dynamic site"


@pytest.mark.parametrize("code, key", [
    ("async def f(s, approval):\n    approval.status = 'approved'\n", "approval"),
    ("async def f(s, item):\n    item.approval.status = 'approved'\n", "item.approval"),
    ("async def f(s, x):\n    y = Approval\n    x.status, x.note = 'approved', 'n'\n", "x"),
    ("async def f(s, x):\n    y = Approval\n    setattr(x, 'status', 'approved')\n", "setattr"),
    ("import sqlalchemy as sa\nasync def f(s):\n    await s.execute(sa.update(Approval).values(status='x'))\n",
     "update(Approval)"),
    ("async def f(s):\n    await s.execute(text('UPDATE approvals SET status = 1'))\n", "sql"),
    ("async def f(s, a):\n    def inner():\n        a.status = 'approved'\n    inner()\n", "a"),
])
def test_ratchet_sabotage_every_status_write_form_is_caught(tmp_path, code, key):
    fake_app = tmp_path / "app"
    (fake_app / "services").mkdir(parents=True)
    (fake_app / "services" / "new.py").write_text("from app.models.approval import Approval\n" + code)
    assert any(k[2] == key for k in _status_writes(fake_app)), _status_writes(fake_app)


def test_ratchet_sabotage_a_new_literal_kind_is_caught(tmp_path, monkeypatch):
    fake_app = tmp_path / "app"
    (fake_app / "services").mkdir(parents=True)
    (fake_app / "services" / "new.py").write_text(
        "async def f(s):\n    s.add(Approval(action_type='brand_new_kind', description='x'))\n"
    )
    monkeypatch.setattr(sys.modules[__name__], "APP", fake_app)
    found, _ = _created_types()
    assert "brand_new_kind" in found
    assert "brand_new_kind" not in set(rk.registered()) | rk.LEGACY_ACTION_TYPES


# ── the status-write ratchet (ADR-110 §8: "an AST ratchet lists every
#    write of an approval's status") ─────────────────────────────────────

# (module, function, variable) → why it may write an approval's status.
STATUS_WRITES = {
    ("routers/approvals.py", "resolve_approval", "approval"):
        "the MC route: role gate (required_role of a registered kind) before the write",
    ("routers/approvals.py", "quick_resolve_confirm", "approval"):
        "quick link: resolve_refusal refuses every registered kind before the write",
    ("services/telegram_bot.py", "_resolve_approval", "approval"):
        "Telegram button: resolve_refusal refuses every registered kind before the write",
    ("services/watchdog/health_checks.py", "_check_expired_approvals", "approval"):
        "expiry: expired = not carried out",
    ("services/approval_cleanup.py", "cleanup_obsolete_approvals", "approval"):
        "task-bound legacy types only (APPROVAL_VALID_STATES / lead_escalation)",
    ("services/approval_cleanup.py", "reconcile_stale_approvals", "approval"):
        "task-bound legacy types only (approvals with a task_id)",
    ("services/loop_runner.py", "supersede_pending_gates", "a"): "loop_gate only",
    ("services/group_runner.py", "supersede_pending_gates", "a"): "group_gate only",
    ("routers/agent_task_status.py", "agent_update_task", "pending_approval"): "blocker_decision only",
    ("services/watchdog/task_monitor.py", "_check_silent_card_retractions", "pending_escalation"):
        "lead_escalation only",
    ("verticals/bench_studio/w1_tests.py", "mark_seen", "a"): "bench_result only",
    ("services/request_kinds/__init__.py", "decide", "update(Approval)"):
        "registered agent-route kinds: atomic pending → decided, after the MC route's role gate",
    ("services/request_kinds/__init__.py", "supersede_orphaned", "update(Approval)"):
        "registered agent-route kinds whose place is archived or gone; only while pending",
    ("services/watchdog/health_checks.py", "_check_expired_approvals", "update(Approval)"):
        "expiry of registered agent-route kinds; only while pending (a tap wins)",
    # Not approvals — the same function also touches an Approval.
    ("routers/agent_task_status.py", "_handle_callback_resume", "parent"): "a task",
    ("routers/approvals.py", "_handle_x_post_resolution", "pipeline"): "a content pipeline row",
    ("routers/approvals.py", "resolve_approval", "original_task"): "a task",
    ("services/group_runner.py", "apply_group_gate_decision", "group"): "a group run",
    ("services/loop_runner.py", "apply_loop_gate_decision", "loop"): "a loop run",
}


# Variable names that hold an approval wherever they appear in a module
# that works with approvals. A write through any other name is collected
# when its function names ``Approval``. (Heuristic: a write through another
# name in a function that never names the model slips — the reviewer's eye
# is the rest.)
_APPROVAL_NAMES = {"approval", "appr", "a", "row", "card", "req", "request", "pending"}


_SQL_STATUS_WRITE = re.compile(r"update\s+approvals\b", re.IGNORECASE)


def _status_writes(app: Path | None = None) -> set[tuple[str, str, str]]:
    """Every write of an approval's status: ``x.status = …`` (also nested
    ``a.b.status`` and tuple targets) through an approval-ish name or in a
    function that names the model, ``setattr(x, "status", …)``,
    ``update(Approval)`` / ``sa.update(Approval)``, and raw SQL
    ``UPDATE approvals``."""
    out = set()
    root = app or APP
    for f in root.rglob("*.py"):
        src = f.read_text()
        rel = str(f.relative_to(root))
        tree = ast.parse(src)
        owner = _owners(tree)
        for node in ast.walk(tree):
            if isinstance(node, ast.Constant) and isinstance(node.value, str) \
                    and _SQL_STATUS_WRITE.search(node.value):
                out.add((rel, owner.get(id(node), "<module>"), "sql"))
        if "Approval" not in src:
            continue
        names = _approval_names(tree)
        for fn in ast.walk(tree):
            if not isinstance(fn, (ast.FunctionDef, ast.AsyncFunctionDef)):
                continue
            seg = ast.get_source_segment(src, fn) or ""
            names_model = any(n in seg for n in names)
            for node in ast.walk(fn):
                if owner.get(id(node)) != fn.name:
                    continue  # belongs to a nested function, which has its own entry
                if isinstance(node, (ast.Assign, ast.AnnAssign, ast.AugAssign)):
                    targets = node.targets if isinstance(node, ast.Assign) else [node.target]
                    for t in _flat(targets):
                        if not (isinstance(t, ast.Attribute) and t.attr == "status"):
                            continue
                        base = ast.unparse(t.value)
                        last = base.rsplit(".", 1)[-1]
                        if names_model or "approv" in base.lower() or last in _APPROVAL_NAMES:
                            out.add((rel, fn.name, base))
                elif isinstance(node, ast.Call):
                    name = _call_name(node)
                    if name == "update" and node.args and _is_model(node.args[0], names):
                        out.add((rel, fn.name, "update(Approval)"))
                    elif name == "setattr" and len(node.args) >= 2 and isinstance(node.args[1], ast.Constant) \
                            and node.args[1].value == "status" and names_model:
                        out.add((rel, fn.name, "setattr"))
    return out


def test_every_approval_status_write_is_reviewed():
    got = _status_writes()
    assert got == set(STATUS_WRITES), (
        f"unreviewed status writes: {sorted(got - set(STATUS_WRITES))}; "
        f"gone: {sorted(set(STATUS_WRITES) - got)}"
    )


# ── one gate ─────────────────────────────────────────────────────────────


def test_gate_refuses_every_registered_kind_on_link_and_button(probe_kind):
    from app.routers.approvals import CHANNEL_REFUSED_DETAIL, resolve_refusal

    for name in [*rk.registered()]:
        row = SimpleNamespace(action_type=name)
        assert resolve_refusal(row, channel="link") == CHANNEL_REFUSED_DETAIL
        assert resolve_refusal(row, channel="telegram") == CHANNEL_REFUSED_DETAIL


def test_gate_refuses_a_registered_kind_on_a_channel_even_if_listed(probe_kind, monkeypatch):
    from app.routers import approvals

    monkeypatch.setattr(approvals, "CHANNEL_RESOLVABLE_ACTION_TYPES",
                        approvals.CHANNEL_RESOLVABLE_ACTION_TYPES | {probe_kind.action_type})
    row = SimpleNamespace(action_type=probe_kind.action_type)
    assert approvals.resolve_refusal(row, channel="link") == approvals.CHANNEL_REFUSED_DETAIL


def test_mc_route_checks_the_kinds_required_role(probe_kind):
    from app.routers.approvals import resolve_refusal

    row = SimpleNamespace(action_type=probe_kind.action_type)  # required_role = admin
    assert resolve_refusal(row, channel="mc", user=SimpleNamespace(role="operator")) == "Requires admin role or higher"
    assert resolve_refusal(row, channel="mc", user=SimpleNamespace(role="admin")) is None
    install = SimpleNamespace(action_type="install_skill")  # operator
    assert resolve_refusal(install, channel="mc", user=SimpleNamespace(role="operator")) is None
    assert resolve_refusal(install, channel="mc", user=SimpleNamespace(role="viewer")) is not None


# ── no overlay hooks, at all three hand-off sites ────────────────────────


async def _seed_row(action_type: str, *, expired: bool = False):
    from app.models.approval import Approval
    from app.models.board import Board
    from app.utils import utcnow

    async with AsyncSession(test_engine, expire_on_commit=False) as s:
        board = Board(name="hooks", slug=f"hooks-{uuid.uuid4().hex[:8]}")
        s.add(board)
        await s.commit()
        row = Approval(board_id=board.id, action_type=action_type, description="probe",
                       payload={"text": "x"}, status="pending",
                       expires_at=utcnow() + (timedelta(minutes=-1) if expired else timedelta(hours=1)))
        s.add(row)
        await s.commit()
        return row


@pytest.fixture
def hook_calls(monkeypatch):
    from app.verticals import hooks

    calls = []

    async def _hook(session, approval, status):
        calls.append((approval.action_type, status))

    monkeypatch.setattr(hooks, "approval_resolved_hooks", [_hook])
    return calls


@pytest.mark.asyncio
async def test_no_overlay_hook_on_approve_for_a_registered_kind(client, probe_kind, hook_calls):
    from tests.approval_golden_harness import login

    row = await _seed_row(probe_kind.action_type)
    await login(client, "admin")
    resp = await client.patch(f"/api/v1/approvals/{row.id}", json={"status": "rejected"})
    assert resp.status_code == 200
    assert hook_calls == []
    # sabotage reference: a legacy type without an inline handler does reach the hook
    legacy = await _seed_row("deploy")
    resp = await client.patch(f"/api/v1/approvals/{legacy.id}", json={"status": "rejected"})
    assert hook_calls == [("deploy", "rejected")]


@pytest.mark.asyncio
async def test_no_overlay_hook_on_expiry_for_a_registered_kind(probe_kind, hook_calls):
    from app.services.watchdog.health_checks import HealthChecksMixin

    await _seed_row(probe_kind.action_type, expired=True)
    await _seed_row("deploy", expired=True)
    async with AsyncSession(test_engine, expire_on_commit=False) as s:
        await HealthChecksMixin()._check_expired_approvals(s)
    assert hook_calls == [("deploy", "expired")]


@pytest.mark.asyncio
async def test_link_resolve_refuses_a_registered_kind_without_writing(client, probe_kind, hook_calls, monkeypatch):
    from app.models.approval import Approval

    row = await _seed_row(probe_kind.action_type)

    async def _token(token):
        return {"approval_id": str(row.id), "action": "approve"}

    monkeypatch.setattr("app.routers.approvals.consume_action_token", _token)
    resp = await client.post(f"/api/v1/approvals/{row.id}/quick-resolve/confirm", data={"token": "t"})
    assert resp.status_code == 403
    async with AsyncSession(test_engine, expire_on_commit=False) as s:
        assert (await s.get(Approval, row.id)).status == "pending"
    assert hook_calls == []


@pytest.mark.asyncio
async def test_operator_cannot_decide_an_admin_kind_and_nothing_is_written(client, probe_kind):
    from app.models.approval import Approval
    from tests.approval_golden_harness import login

    row = await _seed_row(probe_kind.action_type)
    await login(client, "operator")
    for status in ("approved", "rejected"):
        resp = await client.patch(f"/api/v1/approvals/{row.id}", json={"status": status})
        assert resp.status_code == 403, resp.text
    async with AsyncSession(test_engine, expire_on_commit=False) as s:
        assert (await s.get(Approval, row.id)).status == "pending"


@pytest.mark.asyncio
async def test_task_cleanup_never_touches_a_registered_kind(probe_kind):
    """Task-state cleanup is for task-bound legacy types: a registered kind
    with a task id (gone, or in a closing state) stays pending."""
    from app.models.approval import Approval
    from app.services.approval_cleanup import cleanup_obsolete_approvals, reconcile_stale_approvals

    gone_task = uuid.uuid4()
    async with AsyncSession(test_engine, expire_on_commit=False) as s:
        row = Approval(action_type=probe_kind.action_type, description="x", status="pending", task_id=gone_task)
        legacy = Approval(action_type="question", description="x", status="pending", task_id=gone_task)
        s.add(row)
        s.add(legacy)
        await s.commit()
        await reconcile_stale_approvals(s)
        await cleanup_obsolete_approvals(s, gone_task, "done")
        await s.refresh(row)
        await s.refresh(legacy)
        assert row.status == "pending"
        assert legacy.status == "superseded"  # the legacy rule still applies
