"""The guard against new intrusions — and against itself.

The manual sweep was 93 % incomplete, and that is also the reason
why manual work is the wrong mechanism here: names come back
as soon as nobody is looking. `scripts/privacy-scan.py` looks on every push.

The baseline (docs/privacy-sweep-backlog.md) turns the existing stock green without
amnestying it: if a name disappears from a listed file, the
check turns red as well and demands that the line be struck. That way the
backlog can only get shorter.

It is checked against real throwaway repos, not against dummies.
"""
from __future__ import annotations

import os
import subprocess
from pathlib import Path

import pytest

_REPO_ROOT = Path(__file__).resolve().parents[2]
SCAN = _REPO_ROOT / "scripts" / "privacy-scan.py"
BACKLOG_REL = "docs/privacy-sweep-backlog.md"

_GIT_ENV = {
    **os.environ,
    "GIT_AUTHOR_NAME": "Test",
    "GIT_AUTHOR_EMAIL": "test@example.com",
    "GIT_COMMITTER_NAME": "Test",
    "GIT_COMMITTER_EMAIL": "test@example.com",
    "GIT_CONFIG_GLOBAL": "/dev/null",
    "GIT_CONFIG_SYSTEM": "/dev/null",
}

DOC_TEMPLATE = """# Privacy sweep

<!-- privacy-baseline:begin -->
```
{baseline}
```
<!-- privacy-baseline:end -->
"""


def _run(root: Path, *args: str) -> subprocess.CompletedProcess:
    return subprocess.run(
        ["python3", str(SCAN), "--root", str(root), *args],
        cwd=root, capture_output=True, text=True, env=_GIT_ENV, timeout=120,
    )


@pytest.fixture
def repo(tmp_path: Path):
    """A throwaway repo with one known legacy item and an otherwise clean slate."""
    root = tmp_path / "repo"
    (root / "docs").mkdir(parents=True)
    (root / "src").mkdir()
    # Legacy: a file that already carries the name.
    (root / "src" / "legacy.py").write_text("# sparky runs the omp bridge\n", encoding="utf-8")
    (root / "src" / "clean.py").write_text("# nothing to see here\n", encoding="utf-8")
    (root / BACKLOG_REL).write_text(
        DOC_TEMPLATE.format(baseline="src/legacy.py: sparky"), encoding="utf-8"
    )
    subprocess.run(["git", "init", "-b", "main"], cwd=root, capture_output=True, env=_GIT_ENV)
    subprocess.run(["git", "add", "-A"], cwd=root, capture_output=True, env=_GIT_ENV)
    subprocess.run(["git", "commit", "-m", "init"], cwd=root, capture_output=True, env=_GIT_ENV)
    return root


def test_known_backlog_is_green(repo: Path):
    """The existing stock blocks nobody — otherwise someone switches the check off
    on the first red run."""
    proc = _run(repo)
    assert proc.returncode == 0, proc.stderr


def test_a_new_occurrence_turns_it_red(repo: Path):
    """The actual purpose: the same name, but in a file that the
    baseline does not know."""
    (repo / "src" / "clean.py").write_text("AGENT = 'davinci'\n", encoding="utf-8")
    subprocess.run(["git", "add", "-A"], cwd=repo, capture_output=True, env=_GIT_ENV)

    proc = _run(repo)
    assert proc.returncode != 0, "the new occurrence went unnoticed"
    assert "src/clean.py" in proc.stderr
    assert "davinci" in proc.stderr


def test_a_second_name_in_a_known_file_turns_it_red(repo: Path):
    """A listed file is no free pass for further names."""
    (repo / "src" / "legacy.py").write_text(
        "# sparky and shakespeare\n", encoding="utf-8"
    )
    subprocess.run(["git", "add", "-A"], cwd=repo, capture_output=True, env=_GIT_ENV)

    proc = _run(repo)
    assert proc.returncode != 0
    assert "shakespeare" in proc.stderr


def test_untracked_files_are_out_of_scope(repo: Path):
    """Only what is versioned can be published — local notes
    must not turn anybody's CI red."""
    (repo / "src" / "scratch.py").write_text("# sparky\n", encoding="utf-8")
    assert _run(repo).returncode == 0


def test_cleaning_a_file_up_asks_for_the_backlog_entry(repo: Path):
    """The other direction: the backlog must shrink, not merely
    describe what used to be there."""
    (repo / "src" / "legacy.py").write_text("# the omp bridge\n", encoding="utf-8")
    subprocess.run(["git", "add", "-A"], cwd=repo, capture_output=True, env=_GIT_ENV)

    proc = _run(repo)
    assert proc.returncode != 0
    assert "no longer contain" in proc.stderr
    assert "--update-baseline" in proc.stderr


def test_update_baseline_writes_back_what_it_found(repo: Path):
    (repo / "src" / "legacy.py").write_text("# the omp bridge\n", encoding="utf-8")
    (repo / "src" / "clean.py").write_text("# freecode\n", encoding="utf-8")
    subprocess.run(["git", "add", "-A"], cwd=repo, capture_output=True, env=_GIT_ENV)

    assert _run(repo, "--update-baseline").returncode == 0
    doc = (repo / BACKLOG_REL).read_text(encoding="utf-8")
    assert "src/clean.py: freecode" in doc
    assert "src/legacy.py" not in doc
    # And afterwards it is green again.
    assert _run(repo).returncode == 0


def test_the_scanner_and_its_backlog_do_not_report_themselves(repo: Path):
    """Both must carry the names to do their job — the watch test
    from finding 5, writ large."""
    proc = _run(repo)
    assert "privacy-scan.py" not in proc.stderr
    assert BACKLOG_REL not in proc.stderr


# ── And against the real repo ───────────────────────────────────────────────


def test_this_repository_is_green_right_now():
    """If it were red, the leak-gate job would be red — and someone would switch it off."""
    proc = subprocess.run(
        ["python3", str(SCAN)], cwd=_REPO_ROOT,
        capture_output=True, text=True, timeout=300,
    )
    assert proc.returncode == 0, proc.stderr


def test_the_office_page_is_off_the_backlog():
    """The most product-visible spot — a complete org chart of the
    fleet, live under /office — must be cleaned up, not just listed.

    The baseline block is checked, not the running text: the prose names the
    file on purpose as an example of finished work.
    """
    doc = (_REPO_ROOT / BACKLOG_REL).read_text(encoding="utf-8")
    baseline = doc.split("<!-- privacy-baseline:begin -->", 1)[1].split(
        "<!-- privacy-baseline:end -->", 1
    )[0]
    assert "org-chart-data.ts" not in baseline


def test_every_exemption_is_earned_and_the_list_stays_small():
    """`SELF` is the exemption list — and thereby the only blind spot.

    Two assurances: every entry exists and really carries one of the
    names (otherwise the exemption is decoration and nobody notices it is
    outdated), and the list stays short. If it grows, that is no
    maintenance detail but the end of the check by instalments.
    """
    import importlib.util

    spec = importlib.util.spec_from_file_location("privacy_scan", SCAN)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)

    assert len(mod.SELF) <= 6, f"the exemption list is growing: {mod.SELF}"
    for rel in mod.SELF:
        path = _REPO_ROOT / rel
        assert path.exists(), f"{rel} is listed in SELF but does not exist"
        text = path.read_text(encoding="utf-8")
        assert any(n in text.lower() for n in mod.FLEET_NAMES), (
            f"{rel} does not need the exemption at all (any more) — remove it"
        )
