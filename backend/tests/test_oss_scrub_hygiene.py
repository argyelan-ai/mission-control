"""Guards for scrubbing before publication.

Two lessons, both paid for dearly:

1. **Blind replacement destroys words.** An `estrich`→`blueprint` over the
      whole tree turned "Bindestrich" into "Bindblueprint" —
      of all places in the line that explains the hyphen splitting of `_smart_query`.
      No test noticed, because nobody searches for broken words,
      only for the removed term.
2. **The leak scanner must know the forms that really leak here.**
      Not passwords — addresses and paths: the Tailscale range, `*.ts.net`
      and absolute macOS home-directory paths. The CI check otherwise only greps for
      file names and lets through exactly what has already slipped through.
"""
from __future__ import annotations

import shutil
import subprocess
from pathlib import Path

import pytest

_REPO_ROOT = Path(__file__).resolve().parents[2]


def _tracked_text_files() -> list[Path]:
    """All versioned files that can be read as text."""
    out = subprocess.run(
        ["git", "ls-files", "-z"],
        cwd=_REPO_ROOT, capture_output=True, text=True, timeout=60,
    )
    files = []
    for rel in out.stdout.split("\0"):
        if not rel:
            continue
        p = _REPO_ROOT / rel
        if p.is_file() and p.stat().st_size < 2_000_000:
            files.append(p)
    return files


# ── 1. Broken words from a blind replacement ──────────────────────────

# What a bulk replacement can make of a harmless word. Grows
# as soon as another replacement runs over the tree.
BROKEN_WORDS = ("Bindblueprint", "bindblueprint")


def test_no_word_was_destroyed_by_a_bulk_replacement():
    # This file carries the broken words itself — it has to, to be able to search
    # for them. Exactly the trap from finding 5, just one level up:
    # a guard test that reports itself gets switched off instead of heeded.
    myself = Path(__file__).resolve()
    hits: list[str] = []
    for path in _tracked_text_files():
        if path.resolve() == myself:
            continue
        try:
            text = path.read_text(encoding="utf-8")
        except (UnicodeDecodeError, OSError):
            continue
        for word in BROKEN_WORDS:
            if word in text:
                hits.append(f"{path.relative_to(_REPO_ROOT)}: {word}")
    assert not hits, (
        "Eine Massen-Ersetzung hat Woerter zerstoert:\n  " + "\n  ".join(hits)
    )


# ── 2. The leak scanner knows the forms that leak here ───────────────────

_GITLEAKS = shutil.which("gitleaks")
_needs_gitleaks = pytest.mark.skipif(
    _GITLEAKS is None,
    reason="gitleaks not installed locally (CI runs it in a pinned container)",
)


def _scan(tmp_path: Path, filename: str, content: str) -> subprocess.CompletedProcess:
    """gitleaks with THE repo configuration over a single file."""
    (tmp_path / filename).write_text(content, encoding="utf-8")
    return subprocess.run(
        [
            _GITLEAKS, "dir", str(tmp_path),
            "--config", str(_REPO_ROOT / ".gitleaks.toml"),
            "--no-banner", "--exit-code", "1",
        ],
        capture_output=True, text=True, timeout=120,
    )


@_needs_gitleaks
@pytest.mark.parametrize(
    "name, leak",
    [
        ("tailscale-ip", 'SPARK_URL = "http://100.83.41.7:8000/v1"'),
        ("magic-dns", 'BASE = "https://laptop-3.taildeadbeef.ts.net"'),
        ("home-path", 'REPO = "/Users/marianne/Workspace/Projects/mission-control"'),
        # Claude Code keys its project folders by the cwd with "/" -> "-":
        # the login name survives in that form, and the slash rule misses it.
        ("dash-home-path", 'MEMORY = "~/.claude/projects/-Users-marianne-Workspace/memory"'),
    ],
)
def test_scanner_catches_the_addresses_that_actually_leak(tmp_path, name, leak):
    """Sabotage probe as a test: exactly the forms that have already slipped
    out of this repo must trigger."""
    result = _scan(tmp_path, f"{name}.py", leak + "\n")
    assert result.returncode != 0, (
        f"gitleaks lets '{leak}' through — the next private address "
        f"slips through the same way.\n{result.stdout}"
    )


@_needs_gitleaks
@pytest.mark.parametrize(
    "name, harmless",
    [
        # Placeholders that are already in the repo and may stay.
        ("doc-ip", 'SPARK_URL = "http://198.51.100.7:8000/v1"'),
        ("doc-host", 'PUBLIC_HOST=your-machine.tailnet-name.ts.net'),
        ("test-home", 'HOME = "/Users/testuser"'),
        ("placeholder-home", 'path = "/Users/YOUR_USER/.mc"'),
        ("dash-test-home", 'boss_dir = "boss_projects/-Users-testuser-Workspace-Projects-mc"'),
        ("dash-placeholder", 'MEMORY = "~/.claude/projects/-Users-<user>-Workspace/memory"'),
        # Deliberately from the 10.x range: the operator's local pattern list
        # rates the most common home-network prefix as personal across the board (a
        # device of theirs once stood there), and such a test value blocks
        # their own push. The point stays the same: a generic
        # address range from a private network is a placeholder and must not
        # trigger the guard.
        ("private-range", 'LM_STUDIO = "http://10.0.0.50:1234"'),
    ],
)
def test_scanner_leaves_the_placeholders_alone(tmp_path, name, harmless):
    """The rules must not shout at the documented placeholders —
    otherwise somebody switches them off again at the first red CI run."""
    result = _scan(tmp_path, f"{name}.py", harmless + "\n")
    assert result.returncode == 0, (
        f"gitleaks flags the placeholder '{harmless}'.\n{result.stdout}"
    )


@_needs_gitleaks
def test_the_repo_itself_is_clean_under_the_new_rules(tmp_path):
    """The sharper rules must not turn the existing tree red —
    otherwise somebody switches them off again at the first red CI run.

    What is checked is the VERSIONED state, not the working directory: CI
    checks out and scans, so it sees neither __pycache__ nor local notes.
    """
    export = tmp_path / "tree"
    export.mkdir()
    listing = subprocess.run(
        ["git", "ls-files", "-z"],
        cwd=_REPO_ROOT, capture_output=True, timeout=60,
    )
    tar = subprocess.run(
        ["tar", "-cf", "-", "--null", "-T", "-"],
        cwd=_REPO_ROOT, input=listing.stdout, capture_output=True, timeout=120,
    )
    subprocess.run(["tar", "-xf", "-", "-C", str(export)],
                   input=tar.stdout, capture_output=True, timeout=120)

    result = subprocess.run(
        [
            _GITLEAKS, "dir", str(export),
            "--config", str(_REPO_ROOT / ".gitleaks.toml"),
            "--no-banner", "--exit-code", "1",
        ],
        capture_output=True, text=True, timeout=300,
    )
    assert result.returncode == 0, result.stdout
