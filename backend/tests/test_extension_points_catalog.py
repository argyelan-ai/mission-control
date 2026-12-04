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
  (f) a row says "built in PR …" but has no registry (it is not built).
"""
from __future__ import annotations

import importlib.util
import re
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
