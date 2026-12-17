"""Every approval kind behaves exactly as before the approval registry
(ADR-110 PR 3). The snapshot was recorded on ``main`` before the refactor;
see ``tests/approval_golden_harness.py`` for what each case drives."""
from __future__ import annotations

import os

import pytest

from tests import approval_golden_harness as h

REGEN = os.environ.get("MC_REGEN_APPROVAL_GOLDEN") == "1"


@pytest.mark.asyncio
async def test_every_kind_behaves_as_recorded(client, monkeypatch):
    from app.config import settings

    # Watchdog escalations raise notices instead of cards behind this flag;
    # the snapshot is of the card path.
    monkeypatch.setattr(settings, "notice_only_escalations_enabled", False, raising=False)
    got: dict = {}
    for kind in h.KINDS:
        case: dict = {"gate": h.gate_case(kind)}
        for role in ("viewer", "operator", "admin"):
            for status in ("approved", "rejected"):
                if role == "viewer" and status == "rejected":
                    continue
                case[f"resolve:{role}:{status}"] = await h.resolve_case(client, kind, role, status)
        case["expiry"] = await h.expiry_case(kind)
        case["create"] = await h.create_case(client, kind)
        got[kind] = case
    if REGEN:
        h.write_golden(got)
        pytest.skip("golden rewritten")
    want = h.load_golden()
    assert sorted(got) == sorted(want)
    for kind in h.KINDS:
        for key in sorted(set(got[kind]) | set(want[kind])):
            assert got[kind].get(key) == want[kind].get(key), f"{kind} / {key}"
