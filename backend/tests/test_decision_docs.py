"""Population of the decision documents — the measurement the
ADR gate rests on (incident PR #602, 2026-09-16).

The rule reads "a PR that changes a decision document needs an
approval of the text". So that it does not stick to a file name (case 1 of the
card: an ADR can live elsewhere), the *signature in the text* is what counts:
`# ADR-NNN` in the first non-empty line. The path `docs/decisions/NNN-*.md`
is only a pre-filter.

This test pins down the measured population AND the cases in which
path and signature diverge — in both directions:

  - path fits, signature missing        → NOT a decision document
  - signature fits, path is exotic  → decision document
  - signature contradicts the file name → NOT a decision document
  - deleted file (content=None)    → decision document (deleting is
    decision-relevant, otherwise deleting an ADR would be the bypass)
"""

import subprocess
from pathlib import Path

import pytest

from app.services.decision_docs import (
    DECISION_DOCS_DIR,
    adr_signature_number,
    decision_doc_number,
    is_decision_doc,
    scan_decision_docs,
)

# ── Measured population of this repo ───────────────────────────────

# Measured on 2026-09-23 on docs/adr-086-cross-switch (origin/main 19cffe2c
# + ADR-086): 87 `.md` files under docs/decisions/, of which 85 real
# decision documents; the other two are README.md and _template.md.
# +1 on 2026-10-06: ADR-088 (browser sessions), confirmed on purpose.
# +1 on 2026-10-07: ADR-089 (lead agent with hands), confirmed on purpose.
# +1 on 2026-10-12: ADR-090 (chat as remote control), confirmed on purpose.
# +1 on 2026-10-12: ADR-091 (live voice in the chat) — status Proposed, the
#   operator accepts or rejects it in the voice PR 1 review.
# +1 on 2026-10-17: ADR-092 (release channels stable/edge) — Accepted,
#   accepted by the dev lead on behalf of the operator (17.10.).
# +1 on 2026-10-17: ADR-093 (user-configurable and extensible by design) —
#   operator rule of 2026-10-17, accepted.
# +2 on 2026-10-17: ADR-094 (self-update from Settings) and ADR-095 (docker
#   socket proxy hardening) — Accepted, the operator approved the update
#   plan's recommendations on 2026-10-17.
# +1 on 2026-10-19: ADR-097 (delivered is not working). 096 is reserved for
#   the multi-box ADR, so the count skips it until that one lands.
# +1 on 2026-10-19: ADR-096 (multi-box runtimes) — status Proposed.
# +1 on 2026-10-23: ADR-098 (credentials Vault admin-only, masks without
#   length or password characters; PR #962) — Accepted, confirmed on purpose.
#   098 had been pencilled in for the "chats instead of fixed agents" ADR,
#   which is not on main; that one takes the next free number when it lands.
# +1 on 2026-11-01: ADR-099 (chat workspace: header panel buttons, resizable
#   side panel) — Accepted, operator decision of 2026-11-01.
# +1 on 2026-11-01: ADR-100 (MC is the foundation under every harness;
#   talking across harnesses) — Accepted, operator decision of 2026-11-01.
# +1 on 2026-11-19: ADR-104 (knowledge in one place, slice 1), confirmed on
#   purpose. ADR-103 (chat record) had already landed without a comment line.
# +1 on 2026-11-19: ADR-105 (chat switch with handoff, S3 core) — status
#   Proposed, confirmed on purpose.
# +1 on 2026-12-04: ADR-107 (extension points and building blocks, stage 1) —
#   Accepted, operator decisions of 2026-12-01 and 2026-12-04.
# +1 on 2026-12-07: ADR-109 (tasks, profiles and agents that learn) —
#   Accepted, operator decision of 2026-12-07. 108 is reserved for the
#   projects-for-chats ADR, so the count skips it until that one lands.
# +1 on 2026-12-12: ADR-111 (capabilities page) — Accepted, operator
#   decisions F1–F3 of 2026-12-12. 110 is reserved for the right-hand ADR,
#   so the count skips it until that one lands.
# +1 on 2026-12-13: ADR-113 (chat cards) — Accepted, operator decisions
#   K-E1–K-E12 of 2026-12-12. 112 is reserved for the plugins stage-2 ADR,
#   so the count skips it until that one lands.
# +1 on 2026-12-13: ADR-112 (foreign extensions, ADR-107 stage 2) — Accepted,
#   operator decisions E0–E12 of 2026-12-12 (the number reserved above).
# +1 on 2026-12-14: ADR-114 (sealed workloads: no network, one socket, one
#   egress guard) — Accepted, operator decision of 2026-12-14 on the S1
#   pre-trial finding. 110 stays reserved for the right-hand ADR.
# +1 on 2026-12-15: ADR-110 (the right hand: Jarvis in front, a sealed place,
#   changes only through cards) — Accepted, operator decisions E1–E5 of 2026-12-12
#   (the number reserved above); E1's condition, the pre-trial with numbers,
#   met by S1r2 on 2026-12-15.
# +1 on 2026-12-19: ADR-115 (Jarvis is the live voice: it reads and acts
#   itself through one server-side action registry) — Accepted, operator
#   decision of 2026-12-19; supersedes ADR-110 in part.
# +1 on 2026-12-22: ADR-116 (product and repository named Argyelan) — Accepted,
# operator decision.
# +1 on 2026-12-22: ADR-117 (one chat core: entries with an order and `rev`,
#   turns, requests, server-side state, one adapter contract) — Accepted,
#   operator go-ahead for the target picture of the chat and its build.
# +1 on 2026-12-22: ADR-118 (the look "Style A": Geist, one bone accent,
#   Tabler icons, Base UI, two token sets for a limited time) — Accepted,
#   operator acceptance of the dark theme.
# +1 on 2026-12-24: ADR-119 (a chat's files lie in the agent's working
#   folder, one way for every file type) — Accepted, operator direction.
# +1 on 2026-12-24: ADR-120 (speech in the chat: local by default, one
#   interface, providers as register entries) — Accepted, operator decisions.
# +1 on 2026-12-25: ADR-121 (a place per chat) — status Proposed, operator
#   decisions D1–D4; root for `mc install` inside a place still open.
EXPECTED_DECISION_DOCS = 119


def _repo_root() -> Path:
    root = Path(__file__).resolve().parents[2]
    assert (root / DECISION_DOCS_DIR).is_dir(), f"no {DECISION_DOCS_DIR} in {root}"
    return root


@pytest.mark.asyncio
async def test_repo_has_exactly_the_measured_decision_docs():
    """The population that blast radius and approval duty
    refer to. If the number changes, someone must rethink the rule."""
    docs = scan_decision_docs(_repo_root())
    assert len(docs) == EXPECTED_DECISION_DOCS, (
        f"{len(docs)} instead of {EXPECTED_DECISION_DOCS} decision documents — "
        "please confirm new ADRs deliberately"
    )
    assert all(p.startswith(f"{DECISION_DOCS_DIR}/") for p in docs)
    # The numbers are the reference point of every approval → unique and three-digit.
    numbers = list(docs.values())
    assert len(numbers) == len(set(numbers)), "duplicate ADR numbers"
    assert all(len(n) == 3 and n.isdigit() for n in numbers)


@pytest.mark.asyncio
async def test_readme_and_template_are_not_decision_docs():
    """The two non-documents in the folder. Without this assertion
    every README change would require an ADR approval."""
    root = _repo_root()
    for name in ("README.md", "_template.md"):
        candidate = root / DECISION_DOCS_DIR / name
        if not candidate.is_file():
            pytest.skip(f"{name} no longer exists")
        content = candidate.read_text(encoding="utf-8")
        assert not is_decision_doc(content, f"{DECISION_DOCS_DIR}/{name}"), name
    # Control sample: the folder rule alone would wrongly include both —
    # that is exactly why the signature decides.
    assert decision_doc_number(f"{DECISION_DOCS_DIR}/README.md") is None


@pytest.mark.asyncio
async def test_no_signature_bearing_doc_lives_outside_the_standard_dir():
    """Case 1, measured instead of assumed: is there an `# ADR-NNN` outside
    of docs/decisions/? If so, the gate must still catch it — otherwise
    the rule could be bypassed by moving the file.

    The test pins down both halves: today no such file exists,
    AND `is_decision_doc` would recognise it.
    """
    root = _repo_root()
    outside = []
    for path in root.rglob("*.md"):
        rel = path.relative_to(root).as_posix()
        if rel.startswith(f"{DECISION_DOCS_DIR}/") or "/.git/" in f"/{rel}":
            continue
        try:
            head = path.read_text(encoding="utf-8", errors="replace")[:4096]
        except OSError:
            continue
        if adr_signature_number(head) is not None:
            outside.append(rel)

    assert outside == [], (
        f"Decision document(s) outside {DECISION_DOCS_DIR}/: {outside} — "
        "the gate catches them (signature), but the folder should be the truth"
    )
    # And the detection really applies there:
    assert is_decision_doc("# ADR-084 — anything\n", "docs/foo/bar.md") is True


@pytest.mark.asyncio
async def test_every_named_decision_doc_carries_a_matching_signature():
    """Symmetry path ↔ signature across all 83: otherwise there would be documents
    that the path pre-filter sees but the verdict rejects."""
    root = _repo_root()
    mismatches = []
    for rel, number in scan_decision_docs(root).items():
        content = (root / rel).read_text(encoding="utf-8", errors="replace")
        signature = adr_signature_number(content)
        if signature != number:
            mismatches.append((rel, signature))
    assert mismatches == [], f"Path and signature diverge: {mismatches}"


# ── Mutation guards: injected cases must be recognised ────────────


@pytest.mark.asyncio
async def test_mutation_guard_injected_deviant_cases(tmp_path):
    """A newly injected bad case must fail.

    Four injections in an otherwise empty tree — if one of the rules drops out,
    the scanner becomes toothless and the test catches it:
      1. correct file                       → recognised
      2. file name fits, signature missing   → rejected
      3. signature fits, path is exotic      → recognised
      4. signature contradicts the name      → rejected
    """
    docs = tmp_path / DECISION_DOCS_DIR
    docs.mkdir(parents=True)
    (docs / "001-good.md").write_text("# ADR-001 — good\n\nText.\n", encoding="utf-8")
    (docs / "002-without-signature.md").write_text(
        "# Some draft\n\nNo signature.\n", encoding="utf-8"
    )
    (docs / "003-wrong-number.md").write_text(
        "# ADR-099 — renamed\n\nSignature does not match the name.\n", encoding="utf-8"
    )
    exotic = tmp_path / "notes" / "decision.md"
    exotic.parent.mkdir()
    exotic.write_text("# ADR-004 — exotic\n\nText.\n", encoding="utf-8")

    found = scan_decision_docs(tmp_path)

    assert set(found) == {
        f"{DECISION_DOCS_DIR}/001-good.md",
        "notes/decision.md",
    }, found
    assert found[f"{DECISION_DOCS_DIR}/001-good.md"] == "001"
    assert found["notes/decision.md"] == "004"


@pytest.mark.asyncio
async def test_mutation_guard_deletion_still_counts():
    """The bypass the signature rule does not cover: deleting an ADR.
    Unreadable content (None) must count as a decision document."""
    assert is_decision_doc(None, f"{DECISION_DOCS_DIR}/084-foo.md") is True
    # Non-decision documents stay out even when deleted:
    assert is_decision_doc(None, f"{DECISION_DOCS_DIR}/README.md") is False
    assert is_decision_doc(None, "backend/app/main.py") is False
