"""Extension points catalog guard — keeps docs/extension-points.md true (ADR-107).

One machine-readable source, docs/extension-points.json, lists every extension
point with its status. The human table docs/extension-points.md is
generated from it by tools/render-extension-points.py.

This guard fails when
  (a) the committed doc differs from the renderer output (drift);
  (b) an id is duplicated or malformed, or a row carries an unknown status or group;
  (c) a cited path does not exist, or its symbol no longer occurs in that file
      (code is cited by path + symbol, never by line number — line numbers rot);
  (d) a registry/hook row names no registry file, or one that does not exist;
  (e) a row with a registry also says "planned in PR …" (it is built already);
  (f) a row says "built in PR …" but has no registry (it is not built);
  (g) the set of rows open to foreign extensions differs from ADR-112 §3
      (absent `open_to_extensions` = closed);
  (h) a declared ADR-112 exception row is built without a `review_by` date, or
      any `review_by` date has passed (ADR-112 "Exception and review");
  (i) docs/extensions-known.json is malformed, names an extension point that
      is not open, or a service that is not in the catalog.
"""
from __future__ import annotations

import importlib.util
import json
import re
from datetime import date
from pathlib import Path

BACKEND_ROOT = Path(__file__).resolve().parents[1]
REPO_ROOT = BACKEND_ROOT.parent
REGEN_CMD = "python3 tools/render-extension-points.py"
ID_RE = re.compile(r"^[a-z][a-z0-9_.]*$")


def _load_renderer():
    path = REPO_ROOT / "tools" / "render-extension-points.py"
    spec = importlib.util.spec_from_file_location("render_extension_points", path)
    mod = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    spec.loader.exec_module(mod)
    return mod


R = _load_renderer()
DATA = R.load()
ROWS = DATA["extension_points"]


def test_doc_matches_renderer():
    current = R.OUTPUT.read_text(encoding="utf-8") if R.OUTPUT.exists() else ""
    assert current == R.render(DATA), (
        f"docs/extension-points.md is stale or hand-edited — run: {REGEN_CMD}"
    )


def test_ids_are_unique_and_well_formed():
    ids = [r["id"] for r in ROWS]
    dupes = sorted({i for i in ids if ids.count(i) > 1})
    assert not dupes, f"duplicate extension point ids: {dupes}"
    bad = [i for i in ids if not ID_RE.match(i)]
    assert not bad, f"malformed ids (want {ID_RE.pattern}): {bad}"
    statuses = set(DATA["statuses"])
    groups = {g["id"] for g in DATA["groups"]}
    for r in ROWS:
        assert r["status"] in statuses, f"{r['id']}: unknown status {r['status']!r}"
        assert r["group"] in groups, f"{r['id']}: unknown group {r['group']!r}"
        assert r["where"], f"{r['id']}: cites no place in the code"


def test_every_cited_path_exists():
    problems = []
    for r in ROWS:
        for w in r["where"]:
            path = REPO_ROOT / w["path"]
            if not path.is_file():
                problems.append(f"{r['id']}: {w['path']} does not exist")
            elif w["symbol"] not in path.read_text(encoding="utf-8"):
                problems.append(f"{r['id']}: symbol {w['symbol']!r} not found in {w['path']}")
    assert not problems, (
        "docs/extension-points.json cites code that moved or went away — fix the row, "
        f"then run {REGEN_CMD}:\n" + "\n".join(problems)
    )


def test_registry_rows_name_an_existing_registry_file():
    problems = []
    for r in ROWS:
        if r["status"] in ("registry", "hook"):
            reg = r.get("registry")
            if not reg:
                problems.append(f"{r['id']}: status {r['status']} but no 'registry' path")
            elif not (REPO_ROOT / reg).is_file():
                problems.append(f"{r['id']}: registry file {reg} does not exist")
        elif r.get("registry"):
            problems.append(f"{r['id']}: names a registry but has status {r['status']}")
    assert not problems, "\n".join(problems)


def test_planned_in_only_on_rows_without_a_registry():
    wrong = [r["id"] for r in ROWS if r.get("planned_in") and r.get("registry")]
    assert not wrong, f"rows with a registry cannot be 'planned in' a later PR: {wrong}"


def test_built_in_only_on_rows_with_a_registry():
    wrong = [r["id"] for r in ROWS if r.get("built_in") and (r["status"] != "registry" or not r.get("registry"))]
    assert not wrong, f"rows 'built in' a PR must have status registry and a registry file: {wrong}"


# ── Stage 2: foreign extensions (ADR-112) ─────────────────────────────

# ADR-112 §3: round 1 opens exactly these. Opening another one needs an
# amendment of ADR-112, so this set changes only together with that ADR.
OPEN_IN_ROUND_1 = {"nav.page", "palette.command", "extensions.settings"}
# Closed on purpose by a decision, so the row says `false` explicitly instead of
# relying on "absent = closed": ADR-113 §2 (`chat.card`); ADR-107 §3 with
# ADR-113 §2 (`chat.event`, PR E1: an event renderer sees every chat row,
# sealed chats included, and its `card` entry hands rows to the closed
# `chat.card`). Opening one needs its own ADR.
EXPLICITLY_CLOSED = {"chat.card", "chat.event"}
# Declared exceptions to ADR-107 §4 ("two real users"), each with a review date.
KNOWN_EXCEPTIONS = {"ADR-112"}
KNOWN_EXTENSIONS = REPO_ROOT / "docs" / "extensions-known.json"
EXT_ID_RE = re.compile(r"^[a-z][a-z0-9-]*$")


def test_open_to_extensions_is_explicit_and_matches_adr_112():
    not_bool = [r["id"] for r in ROWS
                if "open_to_extensions" in r and not isinstance(r["open_to_extensions"], bool)]
    assert not not_bool, f"open_to_extensions must be true or false (absent = closed): {not_bool}"
    open_ids = {r["id"] for r in ROWS if r.get("open_to_extensions") is True}
    assert open_ids == OPEN_IN_ROUND_1, (
        f"rows open to foreign extensions {sorted(open_ids)} != ADR-112 §3 {sorted(OPEN_IN_ROUND_1)} "
        "— opening or closing one needs an amendment of ADR-112"
    )
    locked_open = [r["id"] for r in ROWS if r.get("open_to_extensions") and r["status"] == "locked"]
    assert not locked_open, f"a locked row cannot be open to extensions: {locked_open}"
    by_id = {r["id"]: r for r in ROWS}
    not_closed = [i for i in sorted(EXPLICITLY_CLOSED)
                  if i not in by_id or by_id[i].get("open_to_extensions") is not False]
    assert not not_closed, (
        f"rows closed by a decision must exist and say open_to_extensions: false: {not_closed}"
    )


def test_review_by_dates_have_not_passed():
    problems = []
    today = date.today()
    for r in ROWS:
        if "review_by" not in r:
            continue
        try:
            due = date.fromisoformat(r["review_by"])
        except (TypeError, ValueError):
            problems.append(f"{r['id']}: review_by {r['review_by']!r} is not an ISO date (YYYY-MM-DD)")
            continue
        if due < today:
            problems.append(
                f"{r['id']}: review_by {due} has passed — renew it with a reason in the note "
                "or remove the extension point (an operator decision, ADR-112)"
            )
    assert not problems, "\n".join(problems)


def test_built_exception_rows_carry_a_review_date():
    problems = []
    for r in ROWS:
        exc = r.get("exception")
        if exc is None:
            continue
        if exc not in KNOWN_EXCEPTIONS:
            problems.append(f"{r['id']}: unknown exception {exc!r} (known: {sorted(KNOWN_EXCEPTIONS)})")
        elif r["status"] in ("registry", "hook") and not r.get("review_by"):
            problems.append(f"{r['id']}: built exception to ADR-107 §4 without a review_by date (ADR-112)")
    assert not problems, "\n".join(problems)


def test_known_extensions_file_is_valid():
    data = json.loads(KNOWN_EXTENSIONS.read_text(encoding="utf-8"))
    entries = data["extensions"]
    catalog = {r["id"] for r in ROWS}
    problems = []
    ids = [e["id"] for e in entries]
    dupes = sorted({i for i in ids if ids.count(i) > 1})
    if dupes:
        problems.append(f"duplicate extension ids: {dupes}")
    for e in entries:
        eid = e["id"]
        if not EXT_ID_RE.match(eid):
            problems.append(f"{eid}: malformed id (want {EXT_ID_RE.pattern})")
        if e["status"] not in ("planned", "shipped"):
            problems.append(f"{eid}: unknown status {e['status']!r}")
        src = e.get("source")
        if e["status"] == "shipped" or src is not None:
            if not (isinstance(src, str) and re.match(r"^https://[^/\s]+/\S+$", src)):
                problems.append(f"{eid}: source must be a public https URL, got {src!r}")
        for point in e["contributes"]:
            if point not in OPEN_IN_ROUND_1:
                problems.append(f"{eid}: contributes to {point!r}, which is not open to extensions")
        for service in e["services"]:
            if service not in catalog:
                problems.append(f"{eid}: uses {service!r}, which is not a row in docs/extension-points.json")
    assert not problems, "\n".join(problems)
