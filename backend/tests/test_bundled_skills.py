"""Bundled text-only skills (skills/<name>/ in the repo) and their seeding.

They must pass the same text-only rules as a shared .mcext skill (no code,
no secrets, no home paths). scripts/seed-bundled-skills.sh copies them into
the skills library and remembers what it copied (.bundled-skills.txt):
an untouched copy follows a newer bundled version, an edited copy is never
overwritten, and a copy the operator deleted is not added again.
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


def _seed(lib: Path, src: Path | None = None) -> str:
    env = {**os.environ, "MC_SKILLS_LIBRARY": str(lib)}
    if src is not None:
        env["MC_BUNDLED_SKILLS_SRC"] = str(src)
    return subprocess.run(["bash", str(SEED)], env=env, check=True,
                          capture_output=True, text=True).stdout


def _bundle(root: Path, text: str) -> Path:
    (root / "demo").mkdir(parents=True, exist_ok=True)
    (root / "demo" / "SKILL.md").write_text(text)
    return root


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


def test_untouched_copy_follows_a_newer_bundled_version(tmp_path):
    lib, src = tmp_path / "skills", _bundle(tmp_path / "src", "v1")
    _seed(lib, src)
    assert (lib / "demo" / "SKILL.md").read_text() == "v1"
    _bundle(src, "v2")  # an MC update ships a newer version
    out = _seed(lib, src)
    assert (lib / "demo" / "SKILL.md").read_text() == "v2"
    assert "demo: updated" in out


def test_edited_copy_is_never_overwritten_by_a_newer_version(tmp_path):
    lib, src = tmp_path / "skills", _bundle(tmp_path / "src", "v1")
    _seed(lib, src)
    (lib / "demo" / "SKILL.md").write_text("operator edit")
    _bundle(src, "v2")
    out = _seed(lib, src)
    assert (lib / "demo" / "SKILL.md").read_text() == "operator edit"
    assert "left as is" in out


def test_deleted_skill_is_not_added_again(tmp_path):
    import shutil
    lib, src = tmp_path / "skills", _bundle(tmp_path / "src", "v1")
    _seed(lib, src)
    shutil.rmtree(lib / "demo")  # the operator removed it on purpose
    out = _seed(lib, src)
    assert not (lib / "demo").exists()
    assert "demo: removed from the library earlier, not added again" in out


def test_seed_is_idempotent(tmp_path):
    lib, src = tmp_path / "skills", _bundle(tmp_path / "src", "v1")
    _seed(lib, src)
    state = (lib / ".bundled-skills.txt").read_text()
    out = _seed(lib, src)
    assert "up to date" in out
    assert (lib / ".bundled-skills.txt").read_text() == state


def test_setup_runs_the_seed():
    assert "bash scripts/seed-bundled-skills.sh" in (REPO_ROOT / "setup.sh").read_text(encoding="utf-8")
