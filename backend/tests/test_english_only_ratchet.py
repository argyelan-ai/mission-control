"""Ratchet: the repository language is English (AGENTS.md, CONTRIBUTING.md).

German belongs only in the German UI catalog (``frontend-v2/messages/de.json``)
and in tests of German UI text. The tree still holds older German text that
is being translated batch by batch, so this test does not demand zero: it
holds today's German line count per file (``scripts/german_text_baseline.json``)
as a ceiling. A new file with German, or a file that gains German lines,
fails. Lowering a count is always allowed — shrink the baseline with
``python3 scripts/german_text_scan.py --update`` in the PR that translates.
"""
from __future__ import annotations

import importlib.util
import json
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]
SCANNER_PATH = REPO_ROOT / "scripts" / "german_text_scan.py"


def _scanner():
    spec = importlib.util.spec_from_file_location("german_text_scan", SCANNER_PATH)
    mod = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    spec.loader.exec_module(mod)
    return mod


scan = _scanner()


def test_baseline_file_is_valid_json_map_of_positive_ints():
    baseline = scan.load_baseline()
    assert isinstance(baseline, dict) and baseline
    for path, count in baseline.items():
        assert isinstance(path, str) and not path.startswith("/")
        assert isinstance(count, int) and count > 0, path
    # The file on disk is sorted, so diffs stay readable.
    raw = json.loads(scan.BASELINE_PATH.read_text(encoding="utf-8"))
    assert list(raw) == sorted(raw)


def test_no_new_german_text_outside_the_ui_catalog():
    bad = scan.regressions(scan.scan_repo(REPO_ROOT), scan.load_baseline())
    if bad:
        raise AssertionError(
            "New German text — the repository language is English (AGENTS.md):\n"
            + "\n".join(bad)
            + "\n\nHow to fix: write the new code, comment, docstring, log or "
            "error message, doc or test name in English. German UI text goes "
            "only into frontend-v2/messages/de.json (docs/i18n.md). A test that "
            "must check German UI text may end that line with a `lang-de-ok` "
            "comment. See the lines: python3 scripts/german_text_scan.py --list "
            "<file>. Never raise a number in scripts/german_text_baseline.json."
        )


def test_detector_flags_german_and_leaves_english_alone():
    german = [
        "# Der Wert ist nicht gesetzt, dann bricht der Start ab.",
        '    raise ValueError("harness muss gesetzt sein oder leer bleiben")',
        "Die Lösung",  # one German letter is enough
        "# Kopie fuer den Worker, damit er sie findet",  # ASCII umlaut spelling
    ]
    english = [
        "# The value is not set, so the start aborts.",
        "if process.die and was_running: will_retry = True  # also in tests",
        "der_bytes = cert.public_bytes(Encoding.DER)",
        "MIT license; der is one German word only",  # MIT is not mit, one word is not enough
        '      "de": "Zwei Boxen und mehr",',  # German value of a locale map
        'expect(label).toBe("Einstellungen öffnen"); // lang-de-ok',
    ]
    for line in german:
        assert scan.is_german_line(line), line
    for line in english:
        assert not scan.is_german_line(line), line


def test_ui_catalog_is_exempt_and_code_is_scanned():
    assert not scan.is_scanned("frontend-v2/messages/de.json")
    assert not scan.is_scanned("frontend-v2/node_modules/x/readme.md")
    for rel in ("AGENTS.md", "backend/app/main.py", "frontend-v2/src/a.tsx",
                "docker/shared/poll.sh", "docker-compose.yml", "backend/Dockerfile"):
        assert scan.is_scanned(rel), rel


def test_sabotage_new_german_line_turns_the_ratchet_red():
    """Sabotage probe, run inline so CI always re-proves the ratchet fires:
    one German comment added to a baselined file, and a brand-new file with
    German, must both be reported as regressions."""
    baseline = scan.load_baseline()
    current = dict(scan.scan_repo(REPO_ROOT))
    some_file = next(iter(sorted(baseline)))
    text = (REPO_ROOT / some_file).read_text(encoding="utf-8", errors="ignore")
    text += "\n# Das ist ein neuer Kommentar und nicht auf Englisch.\n"
    current[some_file] = len(scan.german_lines(text))
    current["backend/app/brand_new.py"] = len(
        scan.german_lines('"""Neue Datei, die nur Deutsch kann."""\n')
    )
    bad = "\n".join(scan.regressions(current, baseline))
    assert some_file in bad
    assert "backend/app/brand_new.py" in bad
