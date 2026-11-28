"""Bundled text-only skills (skills/<name>/ in the repo) and their seeding.

They must pass the same text-only rules as a shared .mcext skill (no code,
no secrets, no home paths) and scripts/seed-bundled-skills.sh copies them
into the skills library without ever overwriting an existing one.
"""
import os
import subprocess
from pathlib import Path

import pytest

from app.services import extension_bundle as eb

REPO_ROOT = Path(__file__).resolve().parents[2]
SKILLS = REPO_ROOT / "skills"
SEED = REPO_ROOT / "scripts" / "seed-bundled-skills.sh"
BUNDLED = sorted(p.name for p in SKILLS.iterdir() if (p / "SKILL.md").is_file())


def test_web_search_is_bundled():
    assert "web-search" in BUNDLED


@pytest.mark.parametrize("name", BUNDLED)
def test_bundled_skill_is_text_only_and_shareable(name):
    root = SKILLS / name
    eb.validate_name(name)
    for rel, path in eb._skill_files(root):
        data = path.read_bytes()
        eb.check_text_file(f"{name}/{rel}", data, path.stat().st_mode)
        eb.check_shareable_text(f"{name}/{rel}", data.decode("utf-8"))


def test_web_search_skill_has_en_and_de_description_and_no_address():
    text = (SKILLS / "web-search" / "SKILL.md").read_text(encoding="utf-8")
    desc = next(ln for ln in text.splitlines() if ln.startswith("description:"))
    assert "Search the web" in desc and "DE:" in desc
    assert "mc search" in text and "web_search" in text
    assert "http://" not in text and "https://" not in text


def _seed(lib: Path) -> str:
    env = {**os.environ, "MC_SKILLS_LIBRARY": str(lib)}
    return subprocess.run(["bash", str(SEED)], env=env, check=True,
                          capture_output=True, text=True).stdout


def test_seed_copies_bundled_skills_into_the_library(tmp_path):
    lib = tmp_path / "skills"
    out = _seed(lib)
    assert (lib / "web-search" / "SKILL.md").read_bytes() == (SKILLS / "web-search" / "SKILL.md").read_bytes()
    assert "web-search: added" in out


def test_seed_never_overwrites_an_existing_skill(tmp_path):
    lib = tmp_path / "skills"
    (lib / "web-search").mkdir(parents=True)
    (lib / "web-search" / "SKILL.md").write_text("operator edit")
    out = _seed(lib)
    assert (lib / "web-search" / "SKILL.md").read_text() == "operator edit"
    assert "left as is" in out


def test_setup_runs_the_seed():
    assert "bash scripts/seed-bundled-skills.sh" in (REPO_ROOT / "setup.sh").read_text(encoding="utf-8")
