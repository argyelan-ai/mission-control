"""Tests for sync_agent_skills_to_disk — skill files land in the worker container.

Bug repro 2026-04-24 (Boss Acme Corp brand profile reflection):
Shakespeare had acme-corp-brand in cli_skills, but the skill folder was missing
in the container. He had to use WebFetch instead of reading the skill files.

The function already existed in plugin_manager.py:479, but was called by NOBODY —
sync_docker_agent_files never triggered it. Fix: integration into
sync_docker_agent_files + symlink resolution for skills that point to
deliverables (e.g. acme-corp-brand → /Users/testuser/.mc/deliverables/sparky/...).
"""
from pathlib import Path

import pytest

from app.services.plugin_manager import sync_agent_skills_to_disk


def _setup_shared_skills(tmp_path: Path, skill_names: list[str]) -> Path:
    """Simulates the shared ~/.mc/skills/ directory with test skills."""
    shared = tmp_path / ".mc" / "skills"
    shared.mkdir(parents=True)
    for name in skill_names:
        skill_dir = shared / name
        skill_dir.mkdir()
        (skill_dir / "SKILL.md").write_text(
            f"---\nname: {name}\n---\n# {name}\nTest content.\n"
        )
    return shared


def _agent_skills_dir(tmp_path: Path, slug: str) -> Path:
    return tmp_path / ".mc" / "agents" / slug / "claude-config" / "skills"


def test_sync_all_skills_when_cli_skills_is_none(tmp_path, monkeypatch):
    """cli_skills=None → all custom skills copied from the shared dir."""
    monkeypatch.setenv("HOME_HOST", str(tmp_path))
    _setup_shared_skills(tmp_path, ["skill-a", "skill-b", "skill-c"])

    result = sync_agent_skills_to_disk("shakespeare", cli_skills=None)

    target = _agent_skills_dir(tmp_path, "shakespeare")
    assert (target / "skill-a" / "SKILL.md").exists()
    assert (target / "skill-b" / "SKILL.md").exists()
    assert (target / "skill-c" / "SKILL.md").exists()
    assert all(result[s] for s in ["skill-a", "skill-b", "skill-c"])


def test_sync_empty_list_removes_all_skills(tmp_path, monkeypatch):
    """cli_skills=[] → target dir gets emptied (no skills allowed)."""
    monkeypatch.setenv("HOME_HOST", str(tmp_path))
    _setup_shared_skills(tmp_path, ["skill-a"])

    # First sync with None (all), then with [] (none)
    sync_agent_skills_to_disk("bot", cli_skills=None)
    target = _agent_skills_dir(tmp_path, "bot")
    assert (target / "skill-a").exists()

    result = sync_agent_skills_to_disk("bot", cli_skills=[])
    assert not (target / "skill-a").exists(), "Leere Allowlist muss skill-a entfernen"
    assert result == {}


def test_sync_allowlist_only_copies_wanted(tmp_path, monkeypatch):
    """cli_skills=['skill-a'] → only skill-a lands in the target, skill-b does NOT."""
    monkeypatch.setenv("HOME_HOST", str(tmp_path))
    _setup_shared_skills(tmp_path, ["skill-a", "skill-b", "skill-c"])

    result = sync_agent_skills_to_disk("agent1", cli_skills=["skill-a"])

    target = _agent_skills_dir(tmp_path, "agent1")
    assert (target / "skill-a" / "SKILL.md").exists()
    assert not (target / "skill-b").exists()
    assert not (target / "skill-c").exists()
    assert result == {"skill-a": True}


def test_sync_resolves_symlinks_to_real_content(tmp_path, monkeypatch):
    """The real-world case: medewo-gruppe-brand sits as a symlink pointing to a
    deliverable. Sync must resolve the symlink and copy the real files,
    because the Docker mount boundary breaks symlinks pointing to paths
    outside the mount (dangling inside the container)."""
    monkeypatch.setenv("HOME_HOST", str(tmp_path))

    # Real skill in the deliverables path (outside the shared skills dir)
    real_dir = tmp_path / "deliverables" / "some-task" / "brand-skill-content"
    real_dir.mkdir(parents=True)
    (real_dir / "SKILL.md").write_text("---\nname: brand\n---\n# Brand-Content\n")
    (real_dir / "colors.md").write_text("# Primary #005850")

    # Shared skills dir with symlink (like ~/.mc/skills/acme-corp-brand
    # → /Users/testuser/.mc/deliverables/sparky/.../brand-guidelines-acme-corp)
    shared = tmp_path / ".mc" / "skills"
    shared.mkdir(parents=True)
    (shared / "brand").symlink_to(real_dir)

    result = sync_agent_skills_to_disk("ag", cli_skills=["brand"])

    target = _agent_skills_dir(tmp_path, "ag") / "brand"
    assert target.exists()
    assert not target.is_symlink(), "Target muss echter Dir sein, nicht Symlink"
    assert (target / "SKILL.md").read_text() == "---\nname: brand\n---\n# Brand-Content\n"
    assert (target / "colors.md").read_text() == "# Primary #005850"
    assert result == {"brand": True}


def test_sync_cli_skills_filters_unknown_names(tmp_path, monkeypatch):
    """If cli_skills has a name that doesn't exist in the shared dir,
    it's simply ignored (no error) — only existing ones are copied."""
    monkeypatch.setenv("HOME_HOST", str(tmp_path))
    _setup_shared_skills(tmp_path, ["good"])

    result = sync_agent_skills_to_disk("ag", cli_skills=["good", "missing-skill"])

    target = _agent_skills_dir(tmp_path, "ag")
    assert (target / "good" / "SKILL.md").exists()
    assert not (target / "missing-skill").exists()
    # missing-skill gets filtered out of available (because it's not in the available list)
    assert "missing-skill" not in result
    assert result == {"good": True}


def test_sync_replaces_stale_skill(tmp_path, monkeypatch):
    """If the skill exists in the target with old content, it gets fully
    replaced on re-sync (complete rmtree + copytree)."""
    monkeypatch.setenv("HOME_HOST", str(tmp_path))
    shared = _setup_shared_skills(tmp_path, ["brand"])
    (shared / "brand" / "SKILL.md").write_text("---\nname: brand\n---\n# VERSION_A\n")

    sync_agent_skills_to_disk("ag", cli_skills=["brand"])
    target = _agent_skills_dir(tmp_path, "ag") / "brand" / "SKILL.md"
    assert "VERSION_A" in target.read_text()

    # Update shared + re-sync
    (shared / "brand" / "SKILL.md").write_text("---\nname: brand\n---\n# VERSION_B\n")
    sync_agent_skills_to_disk("ag", cli_skills=["brand"])
    assert "VERSION_B" in target.read_text()
    assert "VERSION_A" not in target.read_text()


def test_sync_graceful_when_shared_dir_missing(tmp_path, monkeypatch):
    """If ~/.mc/skills/ doesn't exist → no crash, empty result."""
    monkeypatch.setenv("HOME_HOST", str(tmp_path))
    # shared skills dir NOT created
    result = sync_agent_skills_to_disk("ag", cli_skills=None)
    assert result == {}
    # Target dir should still exist (clean state)
    target = _agent_skills_dir(tmp_path, "ag")
    assert target.exists()


# ── Agent-made skills survive the sync (manifest-scoped cleanup) ──────────
#
# Bug: the sync used to ``rmtree`` the whole target folder, so a skill the
# agent installed or wrote itself during a chat vanished on the next
# sync-config / Skills-matrix save. The sync now only touches the skill
# folders it lists in its own manifest (``.mc-managed.json``).

import json
import logging

from app.services.plugin_manager import MANAGED_SKILLS_MANIFEST


def _write_agent_skill(target: Path, name: str, body: str = "agent-made") -> Path:
    d = target / name
    d.mkdir(parents=True, exist_ok=True)
    (d / "SKILL.md").write_text(f"---\nname: {name}\n---\n# {body}\n")
    return d


def _manifest(target: Path) -> list[str]:
    data = json.loads((target / MANAGED_SKILLS_MANIFEST).read_text())
    return data["skills"]


def test_agent_made_skill_survives_resync(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME_HOST", str(tmp_path))
    _setup_shared_skills(tmp_path, ["skill-a", "skill-b"])
    sync_agent_skills_to_disk("ag", cli_skills=["skill-a"])
    target = _agent_skills_dir(tmp_path, "ag")

    # The agent installs a skill during a chat.
    _write_agent_skill(target, "my-own-skill", "AGENT_CONTENT")

    # Next syncs: allowlist change, then empty allowlist.
    sync_agent_skills_to_disk("ag", cli_skills=["skill-b"])
    sync_agent_skills_to_disk("ag", cli_skills=[])

    own = target / "my-own-skill" / "SKILL.md"
    assert own.exists(), "agent-made skill must survive the sync"
    assert "AGENT_CONTENT" in own.read_text()
    assert not (target / "skill-a").exists()
    assert not (target / "skill-b").exists()


def test_deselected_managed_skill_removed_and_manifest_written(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME_HOST", str(tmp_path))
    _setup_shared_skills(tmp_path, ["skill-a", "skill-b", "skill-c"])
    target = _agent_skills_dir(tmp_path, "ag")

    sync_agent_skills_to_disk("ag", cli_skills=["skill-a", "skill-b"])
    assert _manifest(target) == ["skill-a", "skill-b"]

    sync_agent_skills_to_disk("ag", cli_skills=["skill-b", "skill-c"])
    assert not (target / "skill-a").exists(), "deselected MC skill must go"
    assert (target / "skill-b" / "SKILL.md").exists()
    assert (target / "skill-c" / "SKILL.md").exists()
    assert _manifest(target) == ["skill-b", "skill-c"]


def test_collision_with_unmanaged_agent_skill_keeps_agents_copy(tmp_path, monkeypatch, caplog):
    """The agent made ``brand`` itself; later the operator assigns the MC
    library skill of the same name. MC never managed that folder, so the
    agent's copy stays (and a warning is logged)."""
    monkeypatch.setenv("HOME_HOST", str(tmp_path))
    shared = _setup_shared_skills(tmp_path, ["brand", "other"])
    (shared / "brand" / "SKILL.md").write_text("---\nname: brand\n---\n# MC_VERSION\n")
    target = _agent_skills_dir(tmp_path, "ag")

    sync_agent_skills_to_disk("ag", cli_skills=["other"])  # manifest exists now
    _write_agent_skill(target, "brand", "AGENT_VERSION")

    with caplog.at_level(logging.WARNING, logger="app.services.plugin_manager"):
        result = sync_agent_skills_to_disk("ag", cli_skills=["brand", "other"])

    assert "AGENT_VERSION" in (target / "brand" / "SKILL.md").read_text()
    assert "brand" not in _manifest(target), "MC must not adopt the agent's folder"
    assert "brand" not in result
    assert any("brand" in r.getMessage() for r in caplog.records)

    # Deselecting it later must not delete the agent's folder either.
    sync_agent_skills_to_disk("ag", cli_skills=[])
    assert "AGENT_VERSION" in (target / "brand" / "SKILL.md").read_text()


def test_collision_with_previously_managed_skill_mc_wins(tmp_path, monkeypatch):
    """A folder MC managed before is MC's — re-sync refreshes it even if the
    agent edited it in place."""
    monkeypatch.setenv("HOME_HOST", str(tmp_path))
    shared = _setup_shared_skills(tmp_path, ["brand"])
    (shared / "brand" / "SKILL.md").write_text("---\nname: brand\n---\n# MC_VERSION\n")
    target = _agent_skills_dir(tmp_path, "ag")

    sync_agent_skills_to_disk("ag", cli_skills=["brand"])
    (target / "brand" / "SKILL.md").write_text("# EDITED_BY_AGENT\n")

    sync_agent_skills_to_disk("ag", cli_skills=["brand"])
    assert "MC_VERSION" in (target / "brand" / "SKILL.md").read_text()


def test_first_sync_without_manifest_migrates(tmp_path, monkeypatch):
    """Existing folder from the old wipe-everything sync, no manifest yet:
    dirs that match the MC library count as managed, the rest is kept."""
    monkeypatch.setenv("HOME_HOST", str(tmp_path))
    _setup_shared_skills(tmp_path, ["skill-a", "skill-b"])
    target = _agent_skills_dir(tmp_path, "ag")
    _write_agent_skill(target, "skill-a", "OLD_COPY")      # old MC copy
    _write_agent_skill(target, "skill-b", "OLD_COPY")      # old MC copy
    _write_agent_skill(target, "agent-skill", "AGENT")     # agent-made
    assert not (target / MANAGED_SKILLS_MANIFEST).exists()

    sync_agent_skills_to_disk("ag", cli_skills=["skill-b"])

    assert not (target / "skill-a").exists(), "old MC copy, deselected → removed"
    assert "OLD_COPY" not in (target / "skill-b" / "SKILL.md").read_text()
    assert "AGENT" in (target / "agent-skill" / "SKILL.md").read_text()
    assert _manifest(target) == ["skill-b"]


def test_corrupt_manifest_falls_back_to_migration(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME_HOST", str(tmp_path))
    _setup_shared_skills(tmp_path, ["skill-a"])
    target = _agent_skills_dir(tmp_path, "ag")
    _write_agent_skill(target, "agent-skill")
    (target / MANAGED_SKILLS_MANIFEST).write_text("{not json")

    result = sync_agent_skills_to_disk("ag", cli_skills=["skill-a"])

    assert result == {"skill-a": True}
    assert (target / "agent-skill" / "SKILL.md").exists()
    assert _manifest(target) == ["skill-a"]


def test_manifest_cannot_point_outside_the_skills_folder(tmp_path, monkeypatch):
    """The manifest sits in an agent-writable folder. Entries that are not a
    plain folder name (``..``, ``a/b``, absolute paths) are ignored, so a
    tampered manifest can never make the backend delete outside it."""
    monkeypatch.setenv("HOME_HOST", str(tmp_path))
    _setup_shared_skills(tmp_path, ["skill-a"])
    target = _agent_skills_dir(tmp_path, "ag")
    target.mkdir(parents=True)
    victim = target.parent / "victim"
    victim.mkdir()
    (victim / "keep.txt").write_text("x")
    (target / MANAGED_SKILLS_MANIFEST).write_text(json.dumps(
        {"version": 1, "skills": ["../victim", str(victim), "..", "."]}
    ))

    sync_agent_skills_to_disk("ag", cli_skills=[])

    assert (victim / "keep.txt").exists()
    assert target.exists()
