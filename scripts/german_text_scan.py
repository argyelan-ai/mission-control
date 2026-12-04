#!/usr/bin/env python3
"""german_text_scan — the repository language is English (AGENTS.md, CONTRIBUTING.md).

German belongs only in the German UI catalog (``frontend-v2/messages/de.json``)
and in tests that check German UI text. Everything else — code, comments,
docstrings, log and exception messages, docs, ADRs, YAML, scripts — is
English. A lot of older German text is still in the tree and is being
translated batch by batch; this scanner makes sure no NEW German comes in.

Detector (per line, deliberately conservative):

* a German letter ``ä ö ü Ä Ö Ü ß``, or
* at least two DIFFERENT German function words (``und``, ``nicht``, ``wird``,
  ``eine`` …) as whole words. Words that are also English (``die``, ``was``,
  ``will``, ``also``, ``in``, ``an``) are left out on purpose.

A line that is the German value of a per-locale map (``"de": "…"`` next to
``"en": "…"``, e.g. a recipe summary or a localized notification) is
translation data and is not counted either.

A line ending in the marker ``lang-de-ok`` (inside a comment) is not counted —
use it only for a test fixture or a data line that must stay German (German UI
text under test, a German example input). Never use it for prose.

Ratchet: ``scripts/german_text_baseline.json`` holds today's German line
count per file. A file may only go DOWN; a new file with German or a higher
count fails ``backend/tests/test_english_only_ratchet.py``. After translating,
shrink the baseline with ``--update`` (it never raises a number).

Usage::

    python3 scripts/german_text_scan.py            # exit 1 on new German
    python3 scripts/german_text_scan.py --list F   # print German lines of file F
    python3 scripts/german_text_scan.py --report   # all files, count, sorted
    python3 scripts/german_text_scan.py --update   # shrink the baseline
"""
from __future__ import annotations

import json
import re
import subprocess
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
BASELINE_PATH = REPO_ROOT / "scripts" / "german_text_baseline.json"

# Where German is the content itself (the German UI catalog).
EXEMPT_FILES = {
    "frontend-v2/messages/de.json",
    # This scanner and its test hold German words as detector data.
    "scripts/german_text_scan.py",
    "backend/tests/test_english_only_ratchet.py",
}
EXEMPT_PREFIXES: tuple[str, ...] = ()

# Text file types that are scanned. Binary assets, lock files and the like
# are not read.
SUFFIXES = {
    ".md", ".mdx", ".txt", ".py", ".pyi", ".ts", ".tsx", ".js", ".mjs", ".cjs",
    ".jsx", ".sh", ".bash", ".zsh", ".ps1", ".yml", ".yaml", ".toml", ".ini",
    ".cfg", ".conf", ".j2", ".json", ".html", ".css", ".sql", ".env",
    ".example", ".service", ".plist", ".Dockerfile", ".mako", ".template",
    ".ndjson", ".jsonl", ".raw",
}
NAMES = {"Dockerfile", "Makefile", "Caddyfile", ".gitignore", ".dockerignore"}
SKIP_PARTS = ("node_modules/", ".venv/", "/.next/", "__pycache__/")
# Lock files hold no prose; skip them for speed.
SKIP_NAMES = {"package-lock.json", "requirements.lock", "uv.lock"}

MARKER = "lang-de-ok"

# The German entry of a per-locale map: {"en": "...", "de": "..."}.
LOCALE_VALUE = re.compile(r"""["']de["']\s*:\s*[("'f]""")

UMLAUT = re.compile(r"[äöüÄÖÜß]")

_WORDS = (
    "und", "oder", "nicht", "ist", "wird", "werden", "wurde", "sind", "auch",
    "wenn", "dann", "eine", "einen", "einem", "einer", "eines", "sich", "noch",
    "nur", "kein", "keine", "keinen", "aber", "schon", "damit", "weil", "dass",
    "sondern", "jetzt", "hier", "immer", "wieder", "ohne", "gibt", "soll",
    "sollte", "muss", "kann", "haben", "mit", "der", "das", "dem", "auf",
    "bei", "nach", "zum", "zur", "vom", "beim", "wir", "ich", "als", "wie",
    "aus", "alle", "neue", "neuen", "diese", "dieser", "diesen", "dieses",
    "eigene", "eigenen", "bitte", "läuft", "nichts", "etwas", "geht", "zwei",
    "erst", "sonst", "mehr", "viel", "fertig",
    # ASCII spellings of umlaut words (fuer = für) — common in older comments.
    "fuer", "ueber", "koennen", "muessen", "wuerde", "waere", "laeuft",
)
# Lowercase or Capitalised, as a whole word (a snake_case identifier such as
# ``der_bytes`` does not match because ``_`` is a word character).
FUNCTION_WORD = re.compile(
    r"(?<![\w-])(" + "|".join(w + "|" + w.capitalize() for w in _WORDS) + r")(?![\w-])"
)


def is_german_line(line: str) -> bool:
    if MARKER in line or LOCALE_VALUE.search(line):
        return False
    if UMLAUT.search(line):
        return True
    found = {m.group(1).lower() for m in FUNCTION_WORD.finditer(line)}
    return len(found) >= 2


def german_lines(text: str) -> list[tuple[int, str]]:
    return [(i, ln) for i, ln in enumerate(text.splitlines(), 1) if is_german_line(ln)]


def is_scanned(rel: str) -> bool:
    if rel in EXEMPT_FILES or rel.startswith(EXEMPT_PREFIXES):
        return False
    if any(p in rel or rel.startswith(p) for p in SKIP_PARTS):
        return False
    name = rel.rsplit("/", 1)[-1]
    if name in SKIP_NAMES:
        return False
    if name in NAMES:
        return True
    suffix = "." + name.rsplit(".", 1)[-1] if "." in name else ""
    return suffix in SUFFIXES


def _is_script_without_suffix(path: Path) -> bool:
    """An extensionless executable script (``#!`` on line 1) is code too."""
    if "." in path.name:
        return False
    try:
        with path.open("rb") as f:
            return f.read(2) == b"#!"
    except OSError:
        return False


def tracked_files(repo_root: Path) -> list[str]:
    """Files git tracks (so local untracked scratch never counts); falls back
    to a directory walk when there is no git checkout."""
    try:
        out = subprocess.run(
            ["git", "-C", str(repo_root), "ls-files", "-z"],
            check=True, capture_output=True,
        ).stdout.decode("utf-8", "surrogateescape")
        files = [f for f in out.split("\0") if f]
        if files:
            return files
    except (OSError, subprocess.CalledProcessError):
        pass
    return [
        p.relative_to(repo_root).as_posix()
        for p in repo_root.rglob("*")
        if p.is_file() and ".git/" not in p.as_posix()
    ]


def scan_repo(repo_root: Path = REPO_ROOT) -> dict[str, int]:
    """German line count per scanned file: {relative_path: count > 0}."""
    counts: dict[str, int] = {}
    for rel in sorted(tracked_files(repo_root)):
        path = repo_root / rel
        if not is_scanned(rel):
            if rel in EXEMPT_FILES or not _is_script_without_suffix(path):
                continue
        if not path.is_file():  # deleted in the working tree
            continue
        n = len(german_lines(path.read_text(encoding="utf-8", errors="ignore")))
        if n:
            counts[rel] = n
    return counts


def load_baseline() -> dict[str, int]:
    with BASELINE_PATH.open(encoding="utf-8") as f:
        return json.load(f)


def regressions(current: dict[str, int], baseline: dict[str, int]) -> list[str]:
    return [
        f"  {path}: {n} German line(s) (allowed {baseline.get(path, 0)})"
        for path, n in sorted(current.items())
        if n > baseline.get(path, 0)
    ]


def _write(data: dict[str, int]) -> None:
    BASELINE_PATH.write_text(json.dumps(dict(sorted(data.items())), indent=2) + "\n", encoding="utf-8")


def main(argv: list[str]) -> int:
    if argv[:1] == ["--list"]:
        for rel in argv[1:]:
            for i, ln in german_lines((REPO_ROOT / rel).read_text(encoding="utf-8", errors="ignore")):
                print(f"{rel}:{i}: {ln.strip()[:160]}")
        return 0
    current = scan_repo()
    if argv[:1] == ["--report"]:
        for rel, n in sorted(current.items(), key=lambda kv: (-kv[1], kv[0])):
            print(f"{n:6d}  {rel}")
        print(f"{sum(current.values())} German lines in {len(current)} files")
        return 0
    if argv[:1] == ["--init"]:  # only for creating the baseline the first time
        _write(current)
        print(f"baseline written: {len(current)} files, {sum(current.values())} lines")
        return 0
    baseline = load_baseline()
    if argv[:1] == ["--update"]:
        shrunk = {p: min(n, current.get(p, 0)) for p, n in baseline.items() if current.get(p, 0)}
        _write(shrunk)
        print(f"baseline shrunk: {len(baseline)} -> {len(shrunk)} files, "
              f"{sum(baseline.values())} -> {sum(shrunk.values())} lines")
        return 0
    bad = regressions(current, baseline)
    if bad:
        print("New German text (the repository language is English):\n" + "\n".join(bad))
        print("See the German lines: python3 scripts/german_text_scan.py --list <file>")
        return 1
    print(f"german_text_scan: OK — {sum(current.values())} legacy German lines, none new")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
