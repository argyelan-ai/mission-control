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


# ── Hardening after independent review ────────────────────────────────────

import os
from types import SimpleNamespace

from app.services.plugin_manager import SkillSyncRefused


def test_target_symlinked_to_library_is_refused(tmp_path, monkeypatch):
    """claude-config/skills replaced by a symlink to the central library:
    migration + refresh must never run on the library itself."""
    monkeypatch.setenv("HOME_HOST", str(tmp_path))
    shared = _setup_shared_skills(tmp_path, ["a", "b", "c"])
    target = _agent_skills_dir(tmp_path, "ag")
    target.parent.mkdir(parents=True)
    os.symlink("../../../skills", target)  # relative → ~/.mc/skills
    assert target.resolve() == shared.resolve()

    with pytest.raises(SkillSyncRefused):
        sync_agent_skills_to_disk("ag", cli_skills=["a"])

    assert sorted(p.name for p in shared.iterdir() if p.is_dir()) == ["a", "b", "c"]
    assert not (shared / MANAGED_SKILLS_MANIFEST).exists()


def test_symlinked_claude_config_is_refused(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME_HOST", str(tmp_path))
    shared = _setup_shared_skills(tmp_path, ["a"])
    elsewhere = tmp_path / "elsewhere"
    (elsewhere / "skills" / "keep").mkdir(parents=True)
    agent = tmp_path / ".mc" / "agents" / "ag"
    agent.mkdir(parents=True)
    os.symlink(elsewhere, agent / "claude-config")

    with pytest.raises(SkillSyncRefused):
        sync_agent_skills_to_disk("ag", cli_skills=[])
    assert (elsewhere / "skills" / "keep").is_dir()
    assert (shared / "a").is_dir()


def test_host_target_symlink_is_refused(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME_HOST", str(tmp_path))
    shared = _setup_shared_skills(tmp_path, ["a", "b"])
    host_target = tmp_path / "ws" / "claude-config" / ".claude" / "skills"
    host_target.parent.mkdir(parents=True)
    os.symlink(shared, host_target)

    with pytest.raises(SkillSyncRefused):
        sync_agent_skills_to_disk("ag", cli_skills=["a"], target_dir=host_target)
    assert sorted(p.name for p in shared.iterdir() if p.is_dir()) == ["a", "b"]


def _fail_on_call(monkeypatch, n: int):
    """Make the n-th (1-based) manifest write raise, the others pass."""
    import app.services.plugin_manager as pm
    real = pm._write_managed_skills
    calls = {"n": 0}

    def flaky(*a, **k):
        calls["n"] += 1
        if calls["n"] == n:
            raise OSError("disk full")
        return real(*a, **k)

    monkeypatch.setattr(pm, "_write_managed_skills", flaky)


def _assert_b_is_managed(tmp_path, monkeypatch, shared, target):
    """b must still be MC's: refreshed on change, removed on deselect."""
    import app.services.plugin_manager as pm
    monkeypatch.setattr(pm, "_write_managed_skills", pm.__dict__["_write_managed_skills"])
    (shared / "b" / "SKILL.md").write_text("# MC b V2\n")
    sync_agent_skills_to_disk("ag", cli_skills=["a", "b"])
    assert "V2" in (target / "b" / "SKILL.md").read_text()
    sync_agent_skills_to_disk("ag", cli_skills=["a"])
    assert not (target / "b").exists()


def test_crash_between_copy_and_final_write_does_not_strand_skill(tmp_path, monkeypatch):
    """The process dies right after copying ``b`` (before the final
    manifest write): ``b`` was recorded before copying, so it stays MC's."""
    import shutil as _shutil
    import app.services.plugin_manager as pm
    monkeypatch.setenv("HOME_HOST", str(tmp_path))
    shared = _setup_shared_skills(tmp_path, ["a", "b"])
    target = _agent_skills_dir(tmp_path, "ag")
    sync_agent_skills_to_disk("ag", cli_skills=["a"])

    real_copytree = _shutil.copytree

    def copy_then_die(src, dst, *a, **k):
        real_copytree(src, dst, *a, **k)
        if Path(dst).name == "b":
            raise SystemExit("killed")

    monkeypatch.setattr(pm.shutil, "copytree", copy_then_die)
    with pytest.raises(SystemExit):
        sync_agent_skills_to_disk("ag", cli_skills=["a", "b"])
    monkeypatch.setattr(pm.shutil, "copytree", real_copytree)
    assert (target / "b" / "SKILL.md").exists()

    _assert_b_is_managed(tmp_path, monkeypatch, shared, target)


def test_final_manifest_write_failure_does_not_strand_skill(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME_HOST", str(tmp_path))
    shared = _setup_shared_skills(tmp_path, ["a", "b"])
    target = _agent_skills_dir(tmp_path, "ag")
    sync_agent_skills_to_disk("ag", cli_skills=["a"])

    _fail_on_call(monkeypatch, 2)  # pre-copy write ok, final write fails
    sync_agent_skills_to_disk("ag", cli_skills=["a", "b"])
    assert (target / "b" / "SKILL.md").exists()
    monkeypatch.undo()
    monkeypatch.setenv("HOME_HOST", str(tmp_path))

    _assert_b_is_managed(tmp_path, monkeypatch, shared, target)


def test_manifest_write_failure_before_copy_aborts(tmp_path, monkeypatch):
    """If MC cannot record what it is about to copy, it copies nothing."""
    monkeypatch.setenv("HOME_HOST", str(tmp_path))
    shared = _setup_shared_skills(tmp_path, ["a", "b"])
    target = _agent_skills_dir(tmp_path, "ag")
    sync_agent_skills_to_disk("ag", cli_skills=["a"])

    _fail_on_call(monkeypatch, 1)
    with pytest.raises(OSError):
        sync_agent_skills_to_disk("ag", cli_skills=["a", "b"])
    assert not (target / "b").exists(), "nothing copied without a record"
    monkeypatch.undo()
    monkeypatch.setenv("HOME_HOST", str(tmp_path))

    _assert_b_is_managed(tmp_path, monkeypatch, shared, target)


def test_library_missing_on_first_sync_freezes_nothing(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME_HOST", str(tmp_path))
    shared = _setup_shared_skills(tmp_path, ["a"])
    target = _agent_skills_dir(tmp_path, "ag")
    _write_agent_skill(target, "a", "OLD")  # old MC copy, no manifest
    hidden = shared.with_name("skills.hidden")
    shared.rename(hidden)

    sync_agent_skills_to_disk("ag", cli_skills=["a"])
    assert not (target / MANAGED_SKILLS_MANIFEST).exists()

    hidden.rename(shared)
    sync_agent_skills_to_disk("ag", cli_skills=["a"])
    assert "OLD" not in (target / "a" / "SKILL.md").read_text()


def test_library_empty_with_manifest_removes_nothing(tmp_path, monkeypatch):
    """A briefly missing/empty library must not wipe MC skills either."""
    monkeypatch.setenv("HOME_HOST", str(tmp_path))
    shared = _setup_shared_skills(tmp_path, ["a"])
    target = _agent_skills_dir(tmp_path, "ag")
    sync_agent_skills_to_disk("ag", cli_skills=["a"])
    shutil_rm = __import__("shutil").rmtree
    shutil_rm(shared / "a")

    sync_agent_skills_to_disk("ag", cli_skills=["a"])
    assert (target / "a" / "SKILL.md").exists()
    assert _manifest(target) == ["a"]


def test_tmp_symlink_is_not_followed(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME_HOST", str(tmp_path))
    _setup_shared_skills(tmp_path, ["a"])
    sync_agent_skills_to_disk("ag", cli_skills=["a"])
    target = _agent_skills_dir(tmp_path, "ag")
    victim = tmp_path / ".mc" / "agents" / "other" / "claude-config" / "settings.json"
    victim.parent.mkdir(parents=True)
    victim.write_text("VICTIM")
    os.symlink("../../../other/claude-config/settings.json",
               target / (MANAGED_SKILLS_MANIFEST + ".tmp"))

    sync_agent_skills_to_disk("ag", cli_skills=["a"])

    assert victim.read_text() == "VICTIM"
    assert not (target / MANAGED_SKILLS_MANIFEST).is_symlink()
    assert _manifest(target) == ["a"]


def test_manifest_symlink_is_not_read_or_followed(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME_HOST", str(tmp_path))
    _setup_shared_skills(tmp_path, ["a"])
    target = _agent_skills_dir(tmp_path, "ag")
    _write_agent_skill(target, "agent-skill")
    fake = tmp_path / "fake.json"
    fake.write_text(json.dumps({"version": 1, "skills": ["agent-skill"]}))
    os.symlink(fake, target / MANAGED_SKILLS_MANIFEST)

    sync_agent_skills_to_disk("ag", cli_skills=["a"])

    assert (target / "agent-skill" / "SKILL.md").exists()
    assert json.loads(fake.read_text())["skills"] == ["agent-skill"]
    assert not (target / MANAGED_SKILLS_MANIFEST).is_symlink()


def test_deeply_nested_manifest_does_not_crash(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME_HOST", str(tmp_path))
    _setup_shared_skills(tmp_path, ["a"])
    target = _agent_skills_dir(tmp_path, "ag")
    target.mkdir(parents=True)
    (target / MANAGED_SKILLS_MANIFEST).write_text("[" * 50000)

    assert sync_agent_skills_to_disk("ag", cli_skills=["a"]) == {"a": True}


def test_oversized_manifest_is_ignored(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME_HOST", str(tmp_path))
    _setup_shared_skills(tmp_path, ["a"])
    target = _agent_skills_dir(tmp_path, "ag")
    _write_agent_skill(target, "agent-skill")
    (target / MANAGED_SKILLS_MANIFEST).write_text(json.dumps(
        {"version": 1, "skills": ["agent-skill"], "pad": "x" * 70_000}
    ))

    sync_agent_skills_to_disk("ag", cli_skills=["a"])
    assert (target / "agent-skill" / "SKILL.md").exists()


def test_manifest_path_is_a_directory_is_refused_cleanly(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME_HOST", str(tmp_path))
    _setup_shared_skills(tmp_path, ["a"])
    target = _agent_skills_dir(tmp_path, "ag")
    (target / MANAGED_SKILLS_MANIFEST / "x").mkdir(parents=True)

    with pytest.raises(SkillSyncRefused, match="reserved"):
        sync_agent_skills_to_disk("ag", cli_skills=["a"])
    assert (target / MANAGED_SKILLS_MANIFEST / "x").is_dir()


def test_symlinked_skill_folder_and_inner_symlink_not_followed(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME_HOST", str(tmp_path))
    _setup_shared_skills(tmp_path, ["a"])
    sync_agent_skills_to_disk("ag", cli_skills=["a"])
    target = _agent_skills_dir(tmp_path, "ag")
    victim = tmp_path / "victimdir"
    victim.mkdir()
    (victim / "keep").write_text("x")
    import shutil
    shutil.rmtree(target / "a")
    os.symlink(victim, target / "a")

    sync_agent_skills_to_disk("ag", cli_skills=["a"])
    assert (victim / "keep").exists() and not (target / "a").is_symlink()

    os.symlink(victim, target / "a" / "inner")
    sync_agent_skills_to_disk("ag", cli_skills=[])
    assert (victim / "keep").exists()


def test_collision_is_reported_in_result(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME_HOST", str(tmp_path))
    _setup_shared_skills(tmp_path, ["brand", "other"])
    target = _agent_skills_dir(tmp_path, "ag")
    sync_agent_skills_to_disk("ag", cli_skills=["other"])
    _write_agent_skill(target, "brand", "AGENT_VERSION")

    result = sync_agent_skills_to_disk("ag", cli_skills=["brand", "other"])
    assert result.collisions == ["brand"]
    assert result == {"other": True}


def test_host_status_reports_kept_agent_copy(tmp_path, monkeypatch):
    from app.services.docker_agent_sync import sync_host_agent_skills
    monkeypatch.setenv("HOME_HOST", str(tmp_path))
    _setup_shared_skills(tmp_path, ["brand"])
    ws = tmp_path / "ws"
    agent = SimpleNamespace(name="Host Lead", harness="claude",
                            workspace_path=str(ws), cli_skills=[])
    assert sync_host_agent_skills(agent).startswith("synced")
    _write_agent_skill(ws / "claude-config" / ".claude" / "skills", "brand", "AGENT")
    agent.cli_skills = ["brand"]

    status = sync_host_agent_skills(agent)
    assert status.startswith("synced")
    assert "agent's own version kept: brand" in status


def test_host_status_reports_refusal(tmp_path, monkeypatch):
    from app.services.docker_agent_sync import sync_host_agent_skills
    monkeypatch.setenv("HOME_HOST", str(tmp_path))
    shared = _setup_shared_skills(tmp_path, ["a"])
    ws = tmp_path / "ws"
    (ws / "claude-config" / ".claude").mkdir(parents=True)
    os.symlink(shared, ws / "claude-config" / ".claude" / "skills")
    agent = SimpleNamespace(name="Host Lead", harness="claude",
                            workspace_path=str(ws), cli_skills=["a"])
    assert sync_host_agent_skills(agent).startswith("error:")
    assert (shared / "a" / "SKILL.md").exists()


# ── Re-review hardening ───────────────────────────────────────────────────

import threading


def _run_with_timeout(fn, seconds: float = 3.0):
    """Run fn in a daemon thread; returns (finished, result_or_exc)."""
    box: list = []

    def target():
        try:
            box.append(fn())
        except BaseException as e:  # noqa: BLE001 — surfaced to the test
            box.append(e)

    th = threading.Thread(target=target, daemon=True)
    th.start()
    th.join(seconds)
    return (not th.is_alive()), (box[0] if box else None)


def test_fifo_manifest_does_not_block(tmp_path, monkeypatch):
    """A FIFO named like the manifest must not block the sync forever (it
    runs inside async request handlers — a hang freezes the event loop)."""
    monkeypatch.setenv("HOME_HOST", str(tmp_path))
    _setup_shared_skills(tmp_path, ["a"])
    target = _agent_skills_dir(tmp_path, "ag")
    target.mkdir(parents=True)
    fifo = target / MANAGED_SKILLS_MANIFEST
    os.mkfifo(fifo)

    finished, _ = _run_with_timeout(lambda: sync_agent_skills_to_disk("ag", cli_skills=["a"]))
    if not finished:  # unblock the stuck reader so the test process can exit
        fd = os.open(fifo, os.O_WRONLY | os.O_NONBLOCK)
        os.close(fd)
    assert finished, "sync blocked on a FIFO manifest"


def test_target_swapped_to_symlink_after_first_check_is_refused(tmp_path, monkeypatch):
    """TOCTOU: the folder is swapped for a symlink to the library after the
    entry check. The re-check before any write/removal must refuse."""
    import app.services.plugin_manager as pm
    monkeypatch.setenv("HOME_HOST", str(tmp_path))
    shared = _setup_shared_skills(tmp_path, ["a", "b", "c"])
    target = _agent_skills_dir(tmp_path, "ag")
    target.mkdir(parents=True)
    real_read = pm._read_managed_skills

    def swap(t, available):
        t.rmdir()
        os.symlink("../../../skills", t)
        return real_read(t, available)

    monkeypatch.setattr(pm, "_read_managed_skills", swap)
    with pytest.raises(SkillSyncRefused):
        sync_agent_skills_to_disk("ag", cli_skills=["a"])
    assert sorted(p.name for p in shared.iterdir()) == ["a", "b", "c"], \
        "nothing (not even a manifest) may be written into the library"


def test_target_swapped_before_copy_is_refused(tmp_path, monkeypatch):
    import app.services.plugin_manager as pm
    monkeypatch.setenv("HOME_HOST", str(tmp_path))
    shared = _setup_shared_skills(tmp_path, ["a", "b"])
    target = _agent_skills_dir(tmp_path, "ag")
    sync_agent_skills_to_disk("ag", cli_skills=["a"])
    real_remove = pm._remove_entry_no_follow
    elsewhere = tmp_path / "elsewhere"

    def remove_then_swap(p):
        real_remove(p)
        # After the removal loop: swap the folder for a symlink.
        import shutil as _sh
        _sh.move(str(target), str(elsewhere))
        os.symlink(shared, target)

    monkeypatch.setattr(pm, "_remove_entry_no_follow", remove_then_swap)
    with pytest.raises(SkillSyncRefused):
        sync_agent_skills_to_disk("ag", cli_skills=["b"])
    assert sorted(p.name for p in shared.iterdir()) == ["a", "b"]
    assert (shared / "b" / "SKILL.md").read_text().startswith("---\nname: b")


def test_failed_removal_stays_recorded_and_is_retried(tmp_path, monkeypatch):
    import app.services.plugin_manager as pm
    monkeypatch.setenv("HOME_HOST", str(tmp_path))
    _setup_shared_skills(tmp_path, ["a", "b"])
    target = _agent_skills_dir(tmp_path, "ag")
    sync_agent_skills_to_disk("ag", cli_skills=["a", "b"])
    real_remove = pm._remove_entry_no_follow

    def flaky(p):
        if p.name == "b":
            raise OSError("busy")
        return real_remove(p)

    monkeypatch.setattr(pm, "_remove_entry_no_follow", flaky)
    sync_agent_skills_to_disk("ag", cli_skills=["a"])
    assert "b" in _manifest(target), "a folder MC failed to remove is still MC's"
    monkeypatch.setattr(pm, "_remove_entry_no_follow", real_remove)

    sync_agent_skills_to_disk("ag", cli_skills=["a"])
    assert not (target / "b").exists()
    assert _manifest(target) == ["a"]


def test_empty_library_result_is_flagged(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME_HOST", str(tmp_path))
    shared = _setup_shared_skills(tmp_path, ["a"])
    target = _agent_skills_dir(tmp_path, "ag")
    sync_agent_skills_to_disk("ag", cli_skills=["a"])
    import shutil as _sh
    _sh.rmtree(shared / "a")

    result = sync_agent_skills_to_disk("ag", cli_skills=[])
    assert result.library_missing is True
    assert (target / "a").exists()



def test_host_status_says_library_missing(tmp_path, monkeypatch):
    from app.services.docker_agent_sync import sync_host_agent_skills
    monkeypatch.setenv("HOME_HOST", str(tmp_path))
    ws = tmp_path / "ws"
    agent = SimpleNamespace(name="Host Lead", harness="claude",
                            workspace_path=str(ws), cli_skills=["a"])
    status = sync_host_agent_skills(agent)
    assert status.startswith("skipped")
    assert "library missing or empty" in status


# ── Round 3: per-item re-check, file modes ────────────────────────────────

import stat


def test_target_swapped_between_two_removals_is_refused(tmp_path, monkeypatch):
    """The folder is swapped for a symlink to the library after the FIRST
    removal; the second removal must not run through it."""
    import app.services.plugin_manager as pm
    monkeypatch.setenv("HOME_HOST", str(tmp_path))
    shared = _setup_shared_skills(tmp_path, ["a", "b", "c"])
    target = _agent_skills_dir(tmp_path, "ag")
    sync_agent_skills_to_disk("ag", cli_skills=["a", "b", "c"])
    real_remove = pm._remove_entry_no_follow
    calls = {"n": 0}

    def remove_then_swap(p):
        real_remove(p)
        calls["n"] += 1
        if calls["n"] == 1:
            import shutil as _sh
            _sh.move(str(target), str(tmp_path / "moved"))
            os.symlink(shared, target)

    monkeypatch.setattr(pm, "_remove_entry_no_follow", remove_then_swap)
    with pytest.raises(SkillSyncRefused):
        sync_agent_skills_to_disk("ag", cli_skills=[])
    assert sorted(p.name for p in shared.iterdir()) == ["a", "b", "c"]


def test_atomic_write_new_file_is_0644_regardless_of_umask(tmp_path):
    from app.services.plugin_manager import _atomic_write_text
    old = os.umask(0o077)
    try:
        _atomic_write_text(tmp_path / "f.json", "{}")
    finally:
        os.umask(old)
    assert stat.S_IMODE((tmp_path / "f.json").stat().st_mode) == 0o644


def test_atomic_write_keeps_existing_file_mode(tmp_path):
    from app.services.plugin_manager import _atomic_write_text
    f = tmp_path / "f.json"
    f.write_text("old")
    f.chmod(0o640)
    _atomic_write_text(f, "new")
    assert f.read_text() == "new"
    assert stat.S_IMODE(f.stat().st_mode) == 0o640


def test_atomic_write_over_symlink_does_not_copy_target_mode(tmp_path):
    from app.services.plugin_manager import _atomic_write_text
    victim = tmp_path / "victim"
    victim.write_text("V")
    victim.chmod(0o600)
    link = tmp_path / "f.json"
    os.symlink(victim, link)
    _atomic_write_text(link, "new")
    assert victim.read_text() == "V" and stat.S_IMODE(victim.stat().st_mode) == 0o600
    assert not link.is_symlink()
    assert stat.S_IMODE(link.stat().st_mode) == 0o644


def test_manifest_is_world_readable(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME_HOST", str(tmp_path))
    _setup_shared_skills(tmp_path, ["a"])
    old = os.umask(0o022)
    try:
        sync_agent_skills_to_disk("ag", cli_skills=["a"])
    finally:
        os.umask(old)
    m = _agent_skills_dir(tmp_path, "ag") / MANAGED_SKILLS_MANIFEST
    assert stat.S_IMODE(m.stat().st_mode) & 0o044 == 0o044


def test_files_written_under_umask_022_are_exactly_0644(tmp_path, monkeypatch):
    """Like the old write_text under the usual umask 022: new files MC
    writes are exactly 0644 (mkstemp alone would leave 0600)."""
    from app.services.plugin_manager import _atomic_write_text
    monkeypatch.setenv("HOME_HOST", str(tmp_path))
    _setup_shared_skills(tmp_path, ["a"])
    old = os.umask(0o022)
    try:
        _atomic_write_text(tmp_path / "new.json", "{}")
        sync_agent_skills_to_disk("ag", cli_skills=["a"])
    finally:
        os.umask(old)
    assert stat.S_IMODE((tmp_path / "new.json").stat().st_mode) == 0o644
    manifest = _agent_skills_dir(tmp_path, "ag") / MANAGED_SKILLS_MANIFEST
    assert stat.S_IMODE(manifest.stat().st_mode) == 0o644
