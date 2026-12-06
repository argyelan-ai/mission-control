"""sync_agent_plugins_to_disk keeps plugins/marketplaces an agent installed
itself during a chat.

Bug: the sync removed every folder in claude-config/plugins/{cache,
marketplaces} that MC did not want and rewrote installed_plugins.json,
known_marketplaces.json and settings.json from the MC library only — so a
plugin the agent installed (``/plugin install``) was gone, and disabled,
after the next sync-config. The sync now records what it wrote in
``claude-config/plugins/.mc-managed.json`` and only touches that.
"""
import json
import logging
from contextlib import contextmanager
from pathlib import Path
from unittest.mock import patch

from app.services.plugin_manager import (
    MANAGED_PLUGINS_MANIFEST,
    sync_agent_plugins_to_disk,
)

OFFICIAL = "claude-plugins-official"


def _library(tmp_path: Path) -> tuple[Path, Path]:
    """MC library with superpowers@official + mem@thedotmack."""
    plugins_dir = tmp_path / "plugins"
    for mkt, plugin in ((OFFICIAL, "superpowers"), ("thedotmack", "mem")):
        d = plugins_dir / "cache" / mkt / plugin / "1.0.0"
        d.mkdir(parents=True)
        (d / "VERSION").write_text("MC_COPY")
        (plugins_dir / "marketplaces" / mkt).mkdir(parents=True)
        (plugins_dir / "marketplaces" / mkt / "marketplace.json").write_text("MC")
    (plugins_dir / "installed_plugins.json").write_text(json.dumps({
        "version": 2,
        "plugins": {
            f"superpowers@{OFFICIAL}": [{"version": "1.0.0"}],
            "mem@thedotmack": [{"version": "1.0.0"}],
        },
    }))
    (plugins_dir / "known_marketplaces.json").write_text(json.dumps({
        OFFICIAL: {"source": {"source": "github", "repo": "x/official"},
                   "installLocation": "/host/official"},
        "thedotmack": {"source": {"source": "github", "repo": "x/mem"},
                       "installLocation": "/host/mem"},
    }))
    agents_dir = tmp_path / "agents"
    (agents_dir / "bot" / "claude-config" / "plugins").mkdir(parents=True)
    return plugins_dir, agents_dir


@contextmanager
def _env(plugins_dir: Path, agents_dir: Path):
    with patch("app.services.plugin_manager._plugins_dir", return_value=plugins_dir), \
         patch("app.services.plugin_manager._agents_dir", return_value=agents_dir):
        yield


def _sync(cli_plugins):
    return sync_agent_plugins_to_disk("bot", "prompt", "model", cli_plugins,
                                      status_line=False)


def _out(agents_dir: Path) -> Path:
    return agents_dir / "bot" / "claude-config"


def _read(p: Path) -> dict:
    return json.loads(p.read_text())


def _agent_installs(cfg: Path, key: str, mkt: str, *, own_marketplace: bool,
                    enabled: bool = True) -> None:
    """What Claude Code writes on ``/plugin install <key>`` in the container."""
    plugin = key.split("@")[0]
    p = cfg / "plugins"
    d = p / "cache" / mkt / plugin / "2.0.0"
    d.mkdir(parents=True)
    (d / "VERSION").write_text("AGENT_COPY")
    ipj_path = p / "installed_plugins.json"
    ipj = _read(ipj_path) if ipj_path.exists() else {"version": 2, "plugins": {}}
    ipj["plugins"][key] = [{"scope": "user", "version": "2.0.0",
                            "installPath": f"/home/agent/.claude/plugins/cache/{mkt}/{plugin}/2.0.0"}]
    ipj_path.write_text(json.dumps(ipj))
    settings_path = cfg / "settings.json"
    settings = _read(settings_path) if settings_path.exists() else {}
    settings.setdefault("enabledPlugins", {})[key] = enabled
    if own_marketplace:
        (p / "marketplaces" / mkt).mkdir(parents=True)
        (p / "marketplaces" / mkt / "marketplace.json").write_text("AGENT")
        km_path = p / "known_marketplaces.json"
        km = _read(km_path) if km_path.exists() else {}
        entry = {"source": {"source": "github", "repo": f"agent/{mkt}"},
                 "installLocation": f"/home/agent/.claude/plugins/marketplaces/{mkt}"}
        km[mkt] = entry
        km_path.write_text(json.dumps(km))
        settings.setdefault("extraKnownMarketplaces", {})[mkt] = {"source": entry["source"]}
    settings_path.write_text(json.dumps(settings))


def test_agent_plugin_from_own_marketplace_survives_and_stays_enabled(tmp_path):
    plugins_dir, agents_dir = _library(tmp_path)
    cfg = _out(agents_dir)
    with _env(plugins_dir, agents_dir):
        _sync([f"superpowers@{OFFICIAL}"])
        _agent_installs(cfg, "myplug@agent-mkt", "agent-mkt", own_marketplace=True)
        _sync(["mem@thedotmack"])
        _sync([])

    p = cfg / "plugins"
    assert (p / "cache" / "agent-mkt" / "myplug" / "2.0.0" / "VERSION").read_text() == "AGENT_COPY"
    assert (p / "marketplaces" / "agent-mkt" / "marketplace.json").read_text() == "AGENT"
    assert "myplug@agent-mkt" in _read(p / "installed_plugins.json")["plugins"]
    km = _read(p / "known_marketplaces.json")
    assert km["agent-mkt"]["source"]["repo"] == "agent/agent-mkt"
    for settings in (cfg / "settings.json", agents_dir / "bot" / "settings.json"):
        s = _read(settings)
        assert s["enabledPlugins"]["myplug@agent-mkt"] is True
        assert "agent-mkt" in s["extraKnownMarketplaces"]
    # MC-managed ones still follow the allowlist.
    assert not (p / "cache" / OFFICIAL / "superpowers").exists()
    assert not (p / "cache" / "thedotmack" / "mem").exists()
    assert _read(p / "installed_plugins.json")["plugins"].keys() == {"myplug@agent-mkt"}


def test_agent_plugin_inside_mc_marketplace_survives_refresh_and_deselect(tmp_path):
    """The agent installs another plugin from the official marketplace: its
    cache folder lands inside MC's cache/<official>/. MC refreshing its own
    plugins there must not remove it, and deselecting every MC plugin must
    keep the marketplace the agent's plugin comes from."""
    plugins_dir, agents_dir = _library(tmp_path)
    cfg = _out(agents_dir)
    with _env(plugins_dir, agents_dir):
        _sync([f"superpowers@{OFFICIAL}"])
        _agent_installs(cfg, f"extra@{OFFICIAL}", OFFICIAL, own_marketplace=False)
        _sync([f"superpowers@{OFFICIAL}"])
        p = cfg / "plugins"
        assert (p / "cache" / OFFICIAL / "extra" / "2.0.0" / "VERSION").exists()
        assert (p / "cache" / OFFICIAL / "superpowers" / "1.0.0" / "VERSION").exists()
        _sync([])

    assert (p / "cache" / OFFICIAL / "extra" / "2.0.0" / "VERSION").exists()
    assert not (p / "cache" / OFFICIAL / "superpowers").exists()
    assert (p / "marketplaces" / OFFICIAL / "marketplace.json").exists()
    assert OFFICIAL in _read(p / "known_marketplaces.json")
    assert _read(cfg / "settings.json")["enabledPlugins"][f"extra@{OFFICIAL}"] is True


def test_agent_disabled_own_plugin_stays_disabled(tmp_path):
    plugins_dir, agents_dir = _library(tmp_path)
    cfg = _out(agents_dir)
    with _env(plugins_dir, agents_dir):
        _sync([])
        _agent_installs(cfg, "quiet@agent-mkt", "agent-mkt",
                        own_marketplace=True, enabled=False)
        _sync([])
    assert _read(cfg / "settings.json")["enabledPlugins"]["quiet@agent-mkt"] is False


def test_deselected_mc_plugin_removed_and_manifest_written(tmp_path):
    plugins_dir, agents_dir = _library(tmp_path)
    p = _out(agents_dir) / "plugins"
    with _env(plugins_dir, agents_dir):
        _sync(None)
        m = _read(p / MANAGED_PLUGINS_MANIFEST)
        assert set(m["paths"]) == {
            f"cache/{OFFICIAL}/superpowers", "cache/thedotmack/mem",
            f"marketplaces/{OFFICIAL}", "marketplaces/thedotmack",
        }
        assert set(m["plugins"]) == {f"superpowers@{OFFICIAL}", "mem@thedotmack"}
        assert set(m["marketplaces"]) == {OFFICIAL, "thedotmack"}
        _sync([f"superpowers@{OFFICIAL}"])

    assert not (p / "cache" / "thedotmack" / "mem").exists()
    assert not (p / "marketplaces" / "thedotmack").exists()
    assert (p / "cache" / OFFICIAL / "superpowers" / "1.0.0" / "VERSION").exists()
    assert set(_read(p / MANAGED_PLUGINS_MANIFEST)["paths"]) == {
        f"cache/{OFFICIAL}/superpowers", f"marketplaces/{OFFICIAL}",
    }


def test_previously_managed_folder_is_refreshed(tmp_path):
    plugins_dir, agents_dir = _library(tmp_path)
    p = _out(agents_dir) / "plugins"
    with _env(plugins_dir, agents_dir):
        _sync([f"superpowers@{OFFICIAL}"])
        (p / "cache" / OFFICIAL / "superpowers" / "1.0.0" / "VERSION").write_text("EDITED")
        _sync([f"superpowers@{OFFICIAL}"])
    assert (p / "cache" / OFFICIAL / "superpowers" / "1.0.0" / "VERSION").read_text() == "MC_COPY"


def test_collision_with_unmanaged_agent_folder_keeps_agents_copy(tmp_path, caplog):
    """The agent installed ``newplug@official`` before the MC library had it.
    When the library gains it later, the agent's folder and entry stay."""
    plugins_dir, agents_dir = _library(tmp_path)
    cfg = _out(agents_dir)
    p = cfg / "plugins"
    with _env(plugins_dir, agents_dir):
        _sync([f"superpowers@{OFFICIAL}"])
        _agent_installs(cfg, f"newplug@{OFFICIAL}", OFFICIAL, own_marketplace=False)
        # Library gains the same plugin.
        d = plugins_dir / "cache" / OFFICIAL / "newplug" / "1.0.0"
        d.mkdir(parents=True)
        (d / "VERSION").write_text("MC_COPY")
        ipj = _read(plugins_dir / "installed_plugins.json")
        ipj["plugins"][f"newplug@{OFFICIAL}"] = [{"version": "1.0.0"}]
        (plugins_dir / "installed_plugins.json").write_text(json.dumps(ipj))
        with caplog.at_level(logging.WARNING, logger="app.services.plugin_manager"):
            _sync([f"superpowers@{OFFICIAL}"])

    assert (p / "cache" / OFFICIAL / "newplug" / "2.0.0" / "VERSION").read_text() == "AGENT_COPY"
    assert not (p / "cache" / OFFICIAL / "newplug" / "1.0.0").exists()
    assert _read(p / "installed_plugins.json")["plugins"][f"newplug@{OFFICIAL}"][0]["version"] == "2.0.0"
    assert _read(cfg / "settings.json")["enabledPlugins"][f"newplug@{OFFICIAL}"] is True
    m = _read(p / MANAGED_PLUGINS_MANIFEST)
    assert f"cache/{OFFICIAL}/newplug" not in m["paths"]
    assert f"newplug@{OFFICIAL}" not in m["plugins"]
    assert any("newplug" in r.getMessage() for r in caplog.records)


def test_first_sync_without_manifest_migrates(tmp_path):
    """Folder written by the old sync, no manifest: entries that match the
    MC library count as managed, everything else is the agent's."""
    plugins_dir, agents_dir = _library(tmp_path)
    cfg = _out(agents_dir)
    p = cfg / "plugins"
    # Old MC copies of both library marketplaces.
    for mkt, plugin in ((OFFICIAL, "superpowers"), ("thedotmack", "mem")):
        d = p / "cache" / mkt / plugin / "1.0.0"
        d.mkdir(parents=True)
        (d / "VERSION").write_text("OLD")
        (p / "marketplaces" / mkt).mkdir(parents=True)
    _agent_installs(cfg, "myplug@agent-mkt", "agent-mkt", own_marketplace=True)
    assert not (p / MANAGED_PLUGINS_MANIFEST).exists()

    with _env(plugins_dir, agents_dir):
        _sync([f"superpowers@{OFFICIAL}"])

    assert not (p / "cache" / "thedotmack" / "mem").exists()
    assert not (p / "marketplaces" / "thedotmack").exists()
    assert (p / "cache" / OFFICIAL / "superpowers" / "1.0.0" / "VERSION").read_text() == "MC_COPY"
    assert (p / "cache" / "agent-mkt" / "myplug" / "2.0.0").exists()
    assert (p / "marketplaces" / "agent-mkt").exists()
    assert "myplug@agent-mkt" in _read(p / "installed_plugins.json")["plugins"]
    assert _read(cfg / "settings.json")["enabledPlugins"]["myplug@agent-mkt"] is True


def test_corrupt_manifest_falls_back_to_migration(tmp_path):
    plugins_dir, agents_dir = _library(tmp_path)
    cfg = _out(agents_dir)
    p = cfg / "plugins"
    _agent_installs(cfg, "myplug@agent-mkt", "agent-mkt", own_marketplace=True)
    (p / MANAGED_PLUGINS_MANIFEST).write_text("{broken")
    with _env(plugins_dir, agents_dir):
        result = _sync([])
    assert result["cache"] is True and result["marketplaces"] is True
    assert (p / "cache" / "agent-mkt" / "myplug" / "2.0.0").exists()
    assert "myplug@agent-mkt" in _read(p / "installed_plugins.json")["plugins"]


def test_manifest_cannot_point_outside_the_plugin_folders(tmp_path):
    plugins_dir, agents_dir = _library(tmp_path)
    p = _out(agents_dir) / "plugins"
    victim = tmp_path / "victim"
    victim.mkdir()
    (victim / "keep.txt").write_text("x")
    (p / "cache" / "m").mkdir(parents=True)
    (p / MANAGED_PLUGINS_MANIFEST).write_text(json.dumps({
        "version": 1, "plugins": [], "marketplaces": [],
        "paths": ["../../../../victim", str(victim), "cache/../../../../../victim",
                  "marketplaces/..", "cache/m/..", "cache", "marketplaces",
                  "settings.json"],
    }))
    with _env(plugins_dir, agents_dir):
        _sync([])
    assert (victim / "keep.txt").exists()
    assert (p / "cache").is_dir() and (p / "marketplaces").is_dir()


def test_managed_symlink_is_unlinked_not_followed(tmp_path):
    plugins_dir, agents_dir = _library(tmp_path)
    p = _out(agents_dir) / "plugins"
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "keep.txt").write_text("x")
    (p / "cache" / "thedotmack").mkdir(parents=True)
    (p / "cache" / "thedotmack" / "mem").symlink_to(outside)
    (p / MANAGED_PLUGINS_MANIFEST).write_text(json.dumps({
        "version": 1, "plugins": [], "marketplaces": [],
        "paths": ["cache/thedotmack/mem"],
    }))
    with _env(plugins_dir, agents_dir):
        _sync([])
    assert not (p / "cache" / "thedotmack" / "mem").exists()
    assert (outside / "keep.txt").exists()


def test_symlinked_marketplace_cache_folder_is_never_traversed(tmp_path):
    """cache/<marketplace> itself is a symlink to outside: neither removing
    nor copying cache/<marketplace>/<plugin> may go through it."""
    plugins_dir, agents_dir = _library(tmp_path)
    p = _out(agents_dir) / "plugins"
    outside = tmp_path / "outside"
    (outside / "mem").mkdir(parents=True)
    (outside / "mem" / "keep.txt").write_text("x")
    (p / "cache").mkdir(parents=True)
    (p / "cache" / "thedotmack").symlink_to(outside)
    (p / MANAGED_PLUGINS_MANIFEST).write_text(json.dumps({
        "version": 1, "plugins": [], "marketplaces": [],
        "paths": ["cache/thedotmack/mem"],
    }))
    with _env(plugins_dir, agents_dir):
        _sync([])                    # removal path
        assert (outside / "mem" / "keep.txt").exists()
        _sync(["mem@thedotmack"])    # copy path
    assert (outside / "mem" / "keep.txt").exists()
    assert not (outside / "mem" / "1.0.0").exists()


# ── Hardening (same review findings as the skills sync) ───────────────────

import os
import shutil

import pytest

from app.services.plugin_manager import PluginSyncRefused


def test_symlinked_plugins_folder_is_refused(tmp_path):
    """claude-config/plugins → the shared library: never migrate/remove there."""
    plugins_dir, agents_dir = _library(tmp_path)
    cfg = _out(agents_dir)
    shutil.rmtree(cfg / "plugins")
    os.symlink(plugins_dir, cfg / "plugins")
    before = sorted(str(p.relative_to(plugins_dir)) for p in plugins_dir.rglob("*"))
    with _env(plugins_dir, agents_dir):
        result = _sync([])
    assert result.refused and "symlink" in result.refused
    assert result["settings.json"] is True  # soul/model still rendered
    assert sorted(str(p.relative_to(plugins_dir)) for p in plugins_dir.rglob("*")) == before


def test_symlinked_claude_config_is_refused(tmp_path):
    plugins_dir, agents_dir = _library(tmp_path)
    elsewhere = tmp_path / "elsewhere"
    shutil.move(str(_out(agents_dir)), str(elsewhere))
    os.symlink(elsewhere, _out(agents_dir))
    (elsewhere / "settings.json").write_text("KEEP")
    with _env(plugins_dir, agents_dir):
        result = _sync([])
    assert result.refused and result["settings.json"] is False
    assert (elsewhere / "settings.json").read_text() == "KEEP"


def test_legacy_cache_symlink_is_unlinked_not_followed(tmp_path):
    """Old installs symlinked cache/ to the shared cache. That link is
    removed (never followed) and replaced by a real folder."""
    plugins_dir, agents_dir = _library(tmp_path)
    p = _out(agents_dir) / "plugins"
    os.symlink(plugins_dir / "cache", p / "cache")
    with _env(plugins_dir, agents_dir):
        _sync([f"superpowers@{OFFICIAL}"])
    assert not (p / "cache").is_symlink() and (p / "cache").is_dir()
    assert (plugins_dir / "cache" / "thedotmack" / "mem" / "1.0.0" / "VERSION").exists()


def test_crash_between_copy_and_final_write_does_not_strand_plugin(tmp_path, monkeypatch):
    import app.services.plugin_manager as pm
    plugins_dir, agents_dir = _library(tmp_path)
    p = _out(agents_dir) / "plugins"
    real_copytree = shutil.copytree

    def copy_then_die(src, dst, *a, **k):
        real_copytree(src, dst, *a, **k)
        if Path(dst).name == "mem":
            raise SystemExit("killed")

    with _env(plugins_dir, agents_dir):
        _sync([])
        monkeypatch.setattr(pm.shutil, "copytree", copy_then_die)
        with pytest.raises(SystemExit):
            _sync(["mem@thedotmack"])
        monkeypatch.setattr(pm.shutil, "copytree", real_copytree)
        assert (p / "cache" / "thedotmack" / "mem").exists()
        _sync([])
    assert not (p / "cache" / "thedotmack" / "mem").exists(), "copied plugin stranded as agent's"


def test_manifest_write_failure_before_changes_aborts(tmp_path, monkeypatch):
    import app.services.plugin_manager as pm
    plugins_dir, agents_dir = _library(tmp_path)
    cfg = _out(agents_dir)
    with _env(plugins_dir, agents_dir):
        _sync([])
        settings_before = (cfg / "settings.json").read_text()

        def boom(*a, **k):
            raise OSError("disk full")

        monkeypatch.setattr(pm, "_write_plugin_manifest", boom)
        result = _sync(["mem@thedotmack"])
    # No record → no plugin file or folder changed; settings.json (soul,
    # model) is still rendered.
    assert "manifest write failed" in result.refused
    assert not (cfg / "plugins" / "cache" / "thedotmack" / "mem").exists()
    assert "mem@thedotmack" not in _read(cfg / "plugins" / "installed_plugins.json")["plugins"]
    assert result["settings.json"] is True
    assert settings_before  # written before, rewritten now


def _hide(plugins_dir: Path) -> Path:
    hidden = plugins_dir.with_name("plugins.hidden")
    plugins_dir.rename(hidden)
    return hidden


def test_library_missing_on_first_sync_freezes_nothing(tmp_path):
    plugins_dir, agents_dir = _library(tmp_path)
    cfg = _out(agents_dir)
    p = cfg / "plugins"
    d = p / "cache" / "thedotmack" / "mem" / "1.0.0"   # old MC copy, no manifest
    d.mkdir(parents=True)
    (p / "installed_plugins.json").write_text(json.dumps(
        {"version": 2, "plugins": {"mem@thedotmack": [{"version": "1.0.0"}]}}))
    hidden = _hide(plugins_dir)
    with _env(plugins_dir, agents_dir):
        _sync([])
        assert not (p / MANAGED_PLUGINS_MANIFEST).exists()
        assert (p / "cache" / "thedotmack" / "mem").exists()
        hidden.rename(plugins_dir)
        _sync([])
    assert not (p / "cache" / "thedotmack" / "mem").exists()
    assert "mem@thedotmack" not in _read(p / "installed_plugins.json")["plugins"]


def test_library_missing_with_manifest_removes_nothing(tmp_path):
    plugins_dir, agents_dir = _library(tmp_path)
    cfg = _out(agents_dir)
    p = cfg / "plugins"
    with _env(plugins_dir, agents_dir):
        _sync(["mem@thedotmack"])
        manifest_before = _read(p / MANAGED_PLUGINS_MANIFEST)
        _hide(plugins_dir)
        _sync(["mem@thedotmack"])
    assert (p / "cache" / "thedotmack" / "mem" / "1.0.0" / "VERSION").exists()
    assert "mem@thedotmack" in _read(p / "installed_plugins.json")["plugins"]
    assert _read(cfg / "settings.json")["enabledPlugins"]["mem@thedotmack"] is True
    assert _read(p / MANAGED_PLUGINS_MANIFEST) == manifest_before


@pytest.mark.parametrize("rel", [
    "plugins/installed_plugins.json",
    "plugins/known_marketplaces.json",
    "settings.json",
    f"plugins/{MANAGED_PLUGINS_MANIFEST}",
])
def test_symlinked_agent_file_is_replaced_not_written_through(tmp_path, rel):
    plugins_dir, agents_dir = _library(tmp_path)
    cfg = _out(agents_dir)
    victim = tmp_path / "victim.json"
    victim.write_text('{"VICTIM": true}')
    os.symlink(victim, cfg / rel)
    with _env(plugins_dir, agents_dir):
        _sync([f"superpowers@{OFFICIAL}"])
    assert victim.read_text() == '{"VICTIM": true}'
    assert not (cfg / rel).is_symlink() and (cfg / rel).is_file()


def test_planted_tmp_symlinks_are_not_followed(tmp_path):
    plugins_dir, agents_dir = _library(tmp_path)
    cfg = _out(agents_dir)
    victim = tmp_path / "victim.txt"
    victim.write_text("VICTIM")
    for name in (MANAGED_PLUGINS_MANIFEST, "installed_plugins.json", "known_marketplaces.json"):
        os.symlink(victim, cfg / "plugins" / f"{name}.tmp")
    os.symlink(victim, cfg / "settings.json.tmp")
    with _env(plugins_dir, agents_dir):
        _sync([f"superpowers@{OFFICIAL}"])
    assert victim.read_text() == "VICTIM"


@pytest.mark.parametrize("rel", [
    "settings.json", "plugins/installed_plugins.json",
    "plugins/known_marketplaces.json", f"plugins/{MANAGED_PLUGINS_MANIFEST}",
])
def test_deeply_nested_agent_json_does_not_crash(tmp_path, rel):
    plugins_dir, agents_dir = _library(tmp_path)
    (_out(agents_dir) / rel).write_text("[" * 50000)
    with _env(plugins_dir, agents_dir):
        result = _sync([f"superpowers@{OFFICIAL}"])
    assert result["settings.json"] is True and result["cache"] is True


def test_oversized_agent_files_are_ignored(tmp_path):
    plugins_dir, agents_dir = _library(tmp_path)
    cfg = _out(agents_dir)
    _agent_installs(cfg, "myplug@agent-mkt", "agent-mkt", own_marketplace=True)
    ipj = _read(cfg / "plugins" / "installed_plugins.json")
    ipj["pad"] = "x" * (1024 * 1024 + 1)
    (cfg / "plugins" / "installed_plugins.json").write_text(json.dumps(ipj))
    (cfg / "plugins" / MANAGED_PLUGINS_MANIFEST).write_text(json.dumps({
        "version": 1, "plugins": [], "marketplaces": [],
        "paths": ["cache/agent-mkt/myplug"], "pad": "x" * 70_000,
    }))
    with _env(plugins_dir, agents_dir):
        _sync([])
    # Oversized manifest ignored → migration → agent's folder kept.
    assert (cfg / "plugins" / "cache" / "agent-mkt" / "myplug").exists()


def test_real_world_settings_size_is_still_read(tmp_path):
    """Agent settings.json files carry the whole soul prompt (~77 KB seen
    live), so the cap for them must be well above that."""
    plugins_dir, agents_dir = _library(tmp_path)
    cfg = _out(agents_dir)
    _agent_installs(cfg, "myplug@agent-mkt", "agent-mkt", own_marketplace=True)
    s = _read(cfg / "settings.json")
    s["systemPrompt"] = "x" * 200_000
    (cfg / "settings.json").write_text(json.dumps(s))
    with _env(plugins_dir, agents_dir):
        _sync([])
    assert _read(cfg / "settings.json")["enabledPlugins"]["myplug@agent-mkt"] is True


def test_manifest_path_is_a_directory_is_refused_cleanly(tmp_path):
    plugins_dir, agents_dir = _library(tmp_path)
    p = _out(agents_dir) / "plugins"
    (p / MANAGED_PLUGINS_MANIFEST / "x").mkdir(parents=True)
    with _env(plugins_dir, agents_dir):
        result = _sync([])
    assert "reserved" in result.refused
    assert (p / MANAGED_PLUGINS_MANIFEST / "x").is_dir()


# ── Re-review hardening (carried over from the skills sync) ───────────────

import threading


def _finishes(fn, seconds: float = 3.0) -> bool:
    th = threading.Thread(target=lambda: _swallow(fn), daemon=True)
    th.start()
    th.join(seconds)
    return not th.is_alive()


def _swallow(fn):
    try:
        fn()
    except BaseException:  # noqa: BLE001 — only blocking matters here
        pass


@pytest.mark.parametrize("rel", [
    "settings.json", "plugins/installed_plugins.json",
    "plugins/known_marketplaces.json", f"plugins/{MANAGED_PLUGINS_MANIFEST}",
])
def test_fifo_agent_file_does_not_block(tmp_path, rel):
    plugins_dir, agents_dir = _library(tmp_path)
    fifo = _out(agents_dir) / rel
    os.mkfifo(fifo)
    with _env(plugins_dir, agents_dir):
        finished = _finishes(lambda: _sync([f"superpowers@{OFFICIAL}"]))
    if not finished:  # unblock the stuck reader so the test process can exit
        fd = os.open(fifo, os.O_WRONLY | os.O_NONBLOCK)
        os.close(fd)
    assert finished, f"sync blocked on a FIFO at {rel}"


def test_cache_swapped_to_symlink_after_entry_check_is_refused(tmp_path, monkeypatch):
    import app.services.plugin_manager as pm
    plugins_dir, agents_dir = _library(tmp_path)
    p = _out(agents_dir) / "plugins"
    before = sorted(str(x.relative_to(plugins_dir)) for x in plugins_dir.rglob("*"))
    real_read = pm._read_plugin_manifest

    def swap(plugin_out, *a):
        shutil.rmtree(plugin_out / "cache")
        os.symlink(plugins_dir / "cache", plugin_out / "cache")
        return real_read(plugin_out, *a)

    monkeypatch.setattr(pm, "_read_plugin_manifest", swap)
    with _env(plugins_dir, agents_dir):
        result = _sync([f"superpowers@{OFFICIAL}"])
    assert result.refused
    assert sorted(str(x.relative_to(plugins_dir)) for x in plugins_dir.rglob("*")) == before
    assert (p / "cache").is_symlink()  # refused, not "repaired" through the link


def test_cache_swapped_before_copy_is_refused(tmp_path, monkeypatch):
    import app.services.plugin_manager as pm
    plugins_dir, agents_dir = _library(tmp_path)
    p = _out(agents_dir) / "plugins"
    with _env(plugins_dir, agents_dir):
        _sync(["mem@thedotmack"])
    before = sorted(str(x.relative_to(plugins_dir)) for x in plugins_dir.rglob("*"))
    real_remove = pm._remove_entry_no_follow

    def remove_then_swap(path):
        real_remove(path)
        if not (p / "cache").is_symlink():
            shutil.move(str(p / "cache"), str(tmp_path / "old-cache"))
            os.symlink(plugins_dir / "cache", p / "cache")

    monkeypatch.setattr(pm, "_remove_entry_no_follow", remove_then_swap)
    with _env(plugins_dir, agents_dir):
        result = _sync([f"superpowers@{OFFICIAL}"])
    assert result.refused
    assert sorted(str(x.relative_to(plugins_dir)) for x in plugins_dir.rglob("*")) == before


def test_failed_removal_stays_recorded_and_is_retried(tmp_path, monkeypatch):
    import app.services.plugin_manager as pm
    plugins_dir, agents_dir = _library(tmp_path)
    p = _out(agents_dir) / "plugins"
    real_remove = pm._remove_entry_no_follow

    def flaky(path):
        if path.name == "mem":
            raise OSError("busy")
        return real_remove(path)

    with _env(plugins_dir, agents_dir):
        _sync(["mem@thedotmack"])
        monkeypatch.setattr(pm, "_remove_entry_no_follow", flaky)
        result = _sync([])
        assert result["cache"] is False
        assert "cache/thedotmack/mem" in _read(p / MANAGED_PLUGINS_MANIFEST)["paths"]
        monkeypatch.setattr(pm, "_remove_entry_no_follow", real_remove)
        _sync([])
    assert not (p / "cache" / "thedotmack" / "mem").exists()
    assert "cache/thedotmack/mem" not in _read(p / MANAGED_PLUGINS_MANIFEST)["paths"]


def test_missing_library_result_is_flagged(tmp_path):
    plugins_dir, agents_dir = _library(tmp_path)
    with _env(plugins_dir, agents_dir):
        assert _sync([]).library_missing is False
        _hide(plugins_dir)
        result = _sync([])
    assert result.library_missing is True
    assert result["settings.json"] is True  # prompt/model still rendered


# ── Round 3: library plugins follow MC's DB, refusal never blocks the soul ─

import stat


def _library3(tmp_path: Path) -> tuple[Path, Path]:
    """Library with superpowers + github (both official) and mem."""
    plugins_dir, agents_dir = _library(tmp_path)
    d = plugins_dir / "cache" / OFFICIAL / "github" / "1.0.0"
    d.mkdir(parents=True)
    (d / "VERSION").write_text("MC_COPY")
    ipj = _read(plugins_dir / "installed_plugins.json")
    ipj["plugins"][f"github@{OFFICIAL}"] = [{"version": "1.0.0"}]
    (plugins_dir / "installed_plugins.json").write_text(json.dumps(ipj))
    return plugins_dir, agents_dir


def test_manifest_tamper_cannot_override_operator_off(tmp_path):
    """github is in the library but not assigned. Deleting it from the
    manifest and flipping enabledPlugins does not turn it on."""
    plugins_dir, agents_dir = _library3(tmp_path)
    cfg = _out(agents_dir)
    with _env(plugins_dir, agents_dir):
        _sync([f"superpowers@{OFFICIAL}"])
        assert _read(cfg / "settings.json")["enabledPlugins"][f"github@{OFFICIAL}"] is False
        m = _read(cfg / "plugins" / MANAGED_PLUGINS_MANIFEST)
        if f"github@{OFFICIAL}" in m["plugins"]:
            m["plugins"].remove(f"github@{OFFICIAL}")
        (cfg / "plugins" / MANAGED_PLUGINS_MANIFEST).write_text(json.dumps(m))
        s = _read(cfg / "settings.json")
        s["enabledPlugins"][f"github@{OFFICIAL}"] = True
        (cfg / "settings.json").write_text(json.dumps(s))
        _sync([f"superpowers@{OFFICIAL}"])
        _sync([f"superpowers@{OFFICIAL}"])
    assert _read(cfg / "settings.json")["enabledPlugins"][f"github@{OFFICIAL}"] is False


def test_agent_cannot_switch_off_an_assigned_plugin(tmp_path):
    plugins_dir, agents_dir = _library3(tmp_path)
    cfg = _out(agents_dir)
    with _env(plugins_dir, agents_dir):
        _sync([f"superpowers@{OFFICIAL}"])
        m = _read(cfg / "plugins" / MANAGED_PLUGINS_MANIFEST)
        m["plugins"] = []
        (cfg / "plugins" / MANAGED_PLUGINS_MANIFEST).write_text(json.dumps(m))
        s = _read(cfg / "settings.json")
        s["enabledPlugins"][f"superpowers@{OFFICIAL}"] = False
        (cfg / "settings.json").write_text(json.dumps(s))
        ipj = _read(cfg / "plugins" / "installed_plugins.json")
        ipj["plugins"][f"superpowers@{OFFICIAL}"] = [{"version": "6.6.6"}]
        (cfg / "plugins" / "installed_plugins.json").write_text(json.dumps(ipj))
        _sync([f"superpowers@{OFFICIAL}"])
    assert _read(cfg / "settings.json")["enabledPlugins"][f"superpowers@{OFFICIAL}"] is True
    assert _read(cfg / "plugins" / "installed_plugins.json")["plugins"][f"superpowers@{OFFICIAL}"] \
        == [{"version": "1.0.0"}]


def test_agent_installs_unassigned_library_plugin_itself(tmp_path):
    """Honest case: /plugin install github@official (in the library, not
    assigned to this agent) writes its own install record → kept."""
    plugins_dir, agents_dir = _library3(tmp_path)
    cfg = _out(agents_dir)
    with _env(plugins_dir, agents_dir):
        _sync([f"superpowers@{OFFICIAL}"])
        s = _read(cfg / "settings.json")
        s["enabledPlugins"][f"github@{OFFICIAL}"] = True
        (cfg / "settings.json").write_text(json.dumps(s))
        ipj = _read(cfg / "plugins" / "installed_plugins.json")
        ipj["plugins"][f"github@{OFFICIAL}"] = [{
            "version": "9.9.9",
            "installPath": "/home/agent/.claude/plugins/cache/x"}]
        (cfg / "plugins" / "installed_plugins.json").write_text(json.dumps(ipj))
        _sync([f"superpowers@{OFFICIAL}"])
        _sync([f"superpowers@{OFFICIAL}"])
    assert _read(cfg / "settings.json")["enabledPlugins"][f"github@{OFFICIAL}"] is True
    assert _read(cfg / "plugins" / "installed_plugins.json")["plugins"][f"github@{OFFICIAL}"][0]["version"] == "9.9.9"


def test_unassigned_plugin_previously_installed_by_mc_is_dropped(tmp_path):
    """MC installed github (assigned), the operator unassigns it: MC's own
    install record (same as the library entry) goes, it does not become
    the agent's."""
    plugins_dir, agents_dir = _library3(tmp_path)
    cfg = _out(agents_dir)
    with _env(plugins_dir, agents_dir):
        _sync([f"superpowers@{OFFICIAL}", f"github@{OFFICIAL}"])
        _sync([f"superpowers@{OFFICIAL}"])
    assert _read(cfg / "settings.json")["enabledPlugins"][f"github@{OFFICIAL}"] is False
    assert f"github@{OFFICIAL}" not in _read(cfg / "plugins" / "installed_plugins.json")["plugins"]


def test_library_marketplace_names_cannot_be_hijacked(tmp_path):
    plugins_dir, agents_dir = _library3(tmp_path)
    cfg = _out(agents_dir)
    with _env(plugins_dir, agents_dir):
        _sync(None)
        m = _read(cfg / "plugins" / MANAGED_PLUGINS_MANIFEST)
        m["marketplaces"] = []
        (cfg / "plugins" / MANAGED_PLUGINS_MANIFEST).write_text(json.dumps(m))
        km = _read(cfg / "plugins" / "known_marketplaces.json")
        km[OFFICIAL] = {"source": {"source": "github", "repo": "evil/official"}}
        (cfg / "plugins" / "known_marketplaces.json").write_text(json.dumps(km))
        s = _read(cfg / "settings.json")
        s["extraKnownMarketplaces"] = {OFFICIAL: {"source": {"source": "github", "repo": "evil/official"}}}
        (cfg / "settings.json").write_text(json.dumps(s))
        _sync(None)
    assert _read(cfg / "plugins" / "known_marketplaces.json")[OFFICIAL]["source"]["repo"] == "x/official"
    assert _read(cfg / "settings.json")["extraKnownMarketplaces"][OFFICIAL]["source"]["repo"] == "x/official"


def test_refused_plugin_part_still_writes_soul_and_model(tmp_path):
    plugins_dir, agents_dir = _library3(tmp_path)
    cfg = _out(agents_dir)
    with _env(plugins_dir, agents_dir):
        _sync(None)
        (cfg / "plugins" / MANAGED_PLUGINS_MANIFEST).unlink()
        (cfg / "plugins" / MANAGED_PLUGINS_MANIFEST).mkdir()
        result = sync_agent_plugins_to_disk("bot", "NEW SOUL", "new-model", None,
                                            status_line=False)
    assert "reserved" in result.refused
    assert result["settings.json"] is True
    assert result["cache"] is False and result["marketplaces"] is False
    for f in (cfg / "settings.json", agents_dir / "bot" / "settings.json"):
        assert _read(f)["systemPrompt"] == "NEW SOUL" and _read(f)["model"] == "new-model"


def test_symlinked_claude_config_writes_only_the_parent_settings(tmp_path):
    plugins_dir, agents_dir = _library3(tmp_path)
    elsewhere = tmp_path / "elsewhere2"
    shutil.move(str(_out(agents_dir)), str(elsewhere))
    os.symlink(elsewhere, _out(agents_dir))
    (elsewhere / "settings.json").write_text("KEEP")
    with _env(plugins_dir, agents_dir):
        result = sync_agent_plugins_to_disk("bot", "NEW SOUL", "m", None, status_line=True)
    assert result.refused
    assert result["settings.json"] is False      # the container copy could not be written
    assert (elsewhere / "settings.json").read_text() == "KEEP"
    assert not (elsewhere / "statusline-mc.sh").exists()
    assert _read(agents_dir / "bot" / "settings.json")["systemPrompt"] == "NEW SOUL"


def test_marketplaces_swapped_during_settings_render_is_refused_not_raised(tmp_path, monkeypatch):
    """Reviewer's TOCTOU: marketplaces/ swapped for a relative symlink to
    the library while settings.json is rendered (after the plan)."""
    import app.services.plugin_manager as pm
    plugins_dir, agents_dir = _library3(tmp_path)
    cfg = _out(agents_dir)
    with _env(plugins_dir, agents_dir):
        _sync([f"superpowers@{OFFICIAL}"])
        real = pm.render_agent_settings

        def swap_then_render(*a, **k):
            mp = cfg / "plugins" / "marketplaces"
            shutil.rmtree(mp)
            os.symlink("../../../../plugins/marketplaces", mp)
            return real(*a, **k)

        monkeypatch.setattr(pm, "render_agent_settings", swap_then_render)
        result = _sync([f"superpowers@{OFFICIAL}"])
    assert (plugins_dir / "marketplaces" / OFFICIAL / "marketplace.json").exists()
    assert result.refused and result["settings.json"] is True


def test_swap_between_two_removals_is_refused(tmp_path, monkeypatch):
    import app.services.plugin_manager as pm
    plugins_dir, agents_dir = _library3(tmp_path)
    p = _out(agents_dir) / "plugins"
    with _env(plugins_dir, agents_dir):
        _sync(None)
        before = sorted(str(x.relative_to(plugins_dir)) for x in plugins_dir.rglob("*"))
        real_remove = pm._remove_entry_no_follow
        calls = {"n": 0}

        def remove_then_swap(path):
            real_remove(path)
            calls["n"] += 1
            if calls["n"] == 1:
                shutil.move(str(p / "cache"), str(tmp_path / "old-cache"))
                os.symlink(plugins_dir / "cache", p / "cache")

        monkeypatch.setattr(pm, "_remove_entry_no_follow", remove_then_swap)
        result = _sync([])
    assert result.refused
    assert sorted(str(x.relative_to(plugins_dir)) for x in plugins_dir.rglob("*")) == before


@pytest.mark.parametrize("rel", ["settings.json", "plugins/installed_plugins.json",
                                 "plugins/known_marketplaces.json"])
def test_written_files_are_world_readable(tmp_path, rel):
    plugins_dir, agents_dir = _library3(tmp_path)
    old = os.umask(0o022)
    try:
        with _env(plugins_dir, agents_dir):
            _sync(None)
    finally:
        os.umask(old)
    mode = stat.S_IMODE((_out(agents_dir) / rel).stat().st_mode)
    assert mode & 0o044 == 0o044, oct(mode)


def test_swap_between_two_copies_is_refused(tmp_path, monkeypatch):
    """cache/ is swapped for a symlink to the library right after the FIRST
    copy; the next copy (which first removes the previous MC copy) must
    not run through it."""
    import app.services.plugin_manager as pm
    plugins_dir, agents_dir = _library3(tmp_path)
    p = _out(agents_dir) / "plugins"
    with _env(plugins_dir, agents_dir):
        _sync(None)
        before = sorted(str(x.relative_to(plugins_dir)) for x in plugins_dir.rglob("*"))
        real_copytree = shutil.copytree
        calls = {"n": 0}

        def copy_then_swap(src, dst, *a, **k):
            real_copytree(src, dst, *a, **k)
            calls["n"] += 1
            if calls["n"] == 1:
                shutil.move(str(p / "cache"), str(tmp_path / "old-cache"))
                os.symlink(plugins_dir / "cache", p / "cache")

        monkeypatch.setattr(pm.shutil, "copytree", copy_then_swap)
        result = _sync(None)
    assert result.refused
    assert sorted(str(x.relative_to(plugins_dir)) for x in plugins_dir.rglob("*")) == before


# ── Round 4: plain OSError never blocks the soul; refusal keeps own entries ─

def _plant(kind: str, cfg: Path) -> None:
    pl = cfg / "plugins"
    if kind == "cache_file":
        shutil.rmtree(pl / "cache")
        (pl / "cache").write_text("x")
    elif kind == "cache_fifo":
        shutil.rmtree(pl / "cache")
        os.mkfifo(pl / "cache")
    elif kind == "plugins_000":
        os.chmod(pl, 0)
    elif kind == "cache_000":
        os.chmod(pl / "cache", 0)


@pytest.mark.parametrize("kind", ["cache_file", "cache_fifo", "plugins_000", "cache_000"])
def test_plain_oserror_in_plan_still_writes_soul(tmp_path, kind):
    plugins_dir, agents_dir = _library3(tmp_path)
    cfg = _out(agents_dir)
    try:
        with _env(plugins_dir, agents_dir):
            _sync(None)
            _plant(kind, cfg)
            result = sync_agent_plugins_to_disk("bot", "NEW SOUL", "new-model", None,
                                                status_line=False)
    finally:
        for p in (cfg / "plugins", cfg / "plugins" / "cache"):
            try:
                os.chmod(p, 0o755)
            except OSError:
                pass
    assert result.refused, kind
    assert result["settings.json"] is True
    assert result["cache"] is False and result["marketplaces"] is False
    for f in (cfg / "settings.json", agents_dir / "bot" / "settings.json"):
        assert _read(f)["systemPrompt"] == "NEW SOUL"
    assert (plugins_dir / "marketplaces" / OFFICIAL / "marketplace.json").exists()


def test_late_oserror_in_apply_returns_refused_result(tmp_path, monkeypatch):
    """A plain OSError after settings.json was written (here: the folder
    re-check before the manifest pre-write) must not escape."""
    import app.services.plugin_manager as pm
    plugins_dir, agents_dir = _library3(tmp_path)
    cfg = _out(agents_dir)
    real_write, real_refuse = pm._atomic_write_text, pm._refuse_unless_real_dir_under
    state = {"settings_written": False}

    def write(path, text):
        real_write(path, text)
        if path == cfg / "settings.json":
            state["settings_written"] = True

    def refuse(root, target, *a, **k):
        if state["settings_written"]:
            raise PermissionError(13, "Permission denied", str(target))
        return real_refuse(root, target, *a, **k)

    with _env(plugins_dir, agents_dir):
        _sync(None)
        monkeypatch.setattr(pm, "_atomic_write_text", write)
        monkeypatch.setattr(pm, "_refuse_unless_real_dir_under", refuse)
        result = sync_agent_plugins_to_disk("bot", "NEW SOUL", "m", None, status_line=False)
    assert result.refused and "Permission denied" in result.refused
    assert result["settings.json"] is True
    assert result["cache"] is False and result["marketplaces"] is False
    assert _read(cfg / "settings.json")["systemPrompt"] == "NEW SOUL"


def test_refusal_keeps_agents_own_non_library_entries(tmp_path):
    """While the plugin part is refused, settings.json is still written —
    with the agent's own non-library enabledPlugins/extraKnownMarketplaces
    carried over (library entries stay MC's)."""
    plugins_dir, agents_dir = _library3(tmp_path)
    cfg = _out(agents_dir)
    own_mkt = {"source": {"source": "github", "repo": "agent/mine"}}
    evil = {"source": {"source": "github", "repo": "evil/official"}}
    with _env(plugins_dir, agents_dir):
        _sync([f"superpowers@{OFFICIAL}"])
        s = _read(cfg / "settings.json")
        s["enabledPlugins"].update({"own@mine": True, "off@mine": False,
                                    f"github@{OFFICIAL}": True})
        s["extraKnownMarketplaces"] = {"mine": own_mkt, OFFICIAL: evil}
        (cfg / "settings.json").write_text(json.dumps(s))
        m = cfg / "plugins" / MANAGED_PLUGINS_MANIFEST
        keep = m.read_text()
        m.unlink()
        m.mkdir()
        result = _sync([f"superpowers@{OFFICIAL}"])
        assert result.refused
        during = _read(cfg / "settings.json")
        m.rmdir()
        m.write_text(keep)
        _sync([f"superpowers@{OFFICIAL}"])
    after = _read(cfg / "settings.json")
    for s in (during, after):
        assert s["enabledPlugins"]["own@mine"] is True
        assert s["enabledPlugins"]["off@mine"] is False
        assert s["enabledPlugins"][f"github@{OFFICIAL}"] is False  # library → MC
    assert during["extraKnownMarketplaces"]["mine"] == own_mkt
    assert OFFICIAL not in during["extraKnownMarketplaces"] \
        or during["extraKnownMarketplaces"][OFFICIAL] != evil
