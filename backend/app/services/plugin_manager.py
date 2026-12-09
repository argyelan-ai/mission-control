"""Plugin Manager — read shared cache, render agent settings.

Manages the central plugin store (~/.mc/plugins/) and renders
settings.json + installed_plugins.json per agent, based on cli_plugins in the DB.
"""

import json
import logging
import os
import shutil
from pathlib import Path
from typing import Any

from pydantic import BaseModel

logger = logging.getLogger(__name__)

# Container path for plugin files (Docker mount: claude-config → /home/agent/.claude)
CONTAINER_PLUGINS_PATH = "/home/agent/.claude/plugins"


def _plugins_dir() -> Path:
    """Path to the shared plugin directory."""
    home = os.environ.get("HOME_HOST") or os.path.expanduser("~")
    return Path(home) / ".mc" / "plugins"


def _agents_dir() -> Path:
    """Path to the agents directory."""
    home = os.environ.get("HOME_HOST") or os.path.expanduser("~")
    return Path(home) / ".mc" / "agents"


def _github_skills_dir() -> Path:
    """Path to the GitHub skills directory (for CLI-bridge agents)."""
    home = os.environ.get("HOME_HOST") or os.path.expanduser("~")
    return Path(home) / ".agents" / "skills"


def _templates_dir() -> Path:
    """Path to Jinja2 templates (backend)."""
    return Path(__file__).parent.parent.parent / "templates"


class CliPlugin(BaseModel):
    key: str           # "frontend-design@claude-plugins-official"
    name: str          # "frontend-design"
    source: str        # "claude-plugins-official"
    version: str       # "unknown"
    installed: bool = True


def list_available_plugins() -> list[CliPlugin]:
    """Reads the master installed_plugins.json from the shared cache."""
    master_file = _plugins_dir() / "installed_plugins.json"
    if not master_file.exists():
        logger.warning("Shared installed_plugins.json not found: %s", master_file)
        return []

    try:
        data = json.loads(master_file.read_text())
        plugins_dict = data.get("plugins", {})
    except (json.JSONDecodeError, OSError) as e:
        logger.error("Error reading installed_plugins.json: %s", e)
        return []

    result = []
    for key, entries in plugins_dict.items():
        parts = key.split("@", 1)
        name = parts[0]
        source = parts[1] if len(parts) > 1 else "unknown"
        version = "unknown"
        if isinstance(entries, list) and entries:
            version = entries[0].get("version", "unknown")
        result.append(CliPlugin(key=key, name=name, source=source, version=version))

    return sorted(result, key=lambda p: p.name)


def get_known_marketplaces() -> dict[str, Any]:
    """Reads known_marketplaces.json from the shared plugin directory."""
    km_file = _plugins_dir() / "known_marketplaces.json"
    if not km_file.exists():
        return {}
    try:
        data = json.loads(km_file.read_text())
        return data.get("marketplaces", data)
    except (json.JSONDecodeError, OSError):
        return {}


def _needed_marketplace_sources(cli_plugins: list[str] | None) -> set[str] | None:
    """Extracts needed marketplace sources from plugin keys.

    Returns None if all are needed (cli_plugins is None).
    """
    if cli_plugins is None:
        return None
    sources = set()
    for key in cli_plugins:
        parts = key.split("@", 1)
        if len(parts) > 1:
            sources.add(parts[1])
    return sources


def _rewrite_marketplace_paths(km_data: dict[str, Any]) -> dict[str, Any]:
    """Rewrites installLocation paths to container paths.

    Host: ${HOME_HOST}/.mc/plugins/marketplaces/claude-plugins-official
    Container: /home/agent/.claude/plugins/marketplaces/claude-plugins-official
    """
    rewritten = {}
    for name, info in km_data.items():
        entry = dict(info)
        entry["installLocation"] = f"{CONTAINER_PLUGINS_PATH}/marketplaces/{name}"
        rewritten[name] = entry
    return rewritten


def render_agent_settings(
    agent_slug: str,
    system_prompt: str,
    model: str,
    cli_plugins: list[str] | None,
    *,
    turn_signal_hooks: bool = True,
    status_line: bool = True,
) -> str:
    """Renders settings.json for a CLI-bridge agent.

    cli_plugins: None = all available plugins, [] = none, ["x"] = only these.

    turn_signal_hooks: render the W2.1 UserPromptSubmit/Stop hooks block. Only
    the claude harness (runtime_protocol == "anthropic") understands them, so
    callers pass False for openclaude agents — its tolerance to an unknown
    top-level `hooks` key is unproven, so we eliminate the key rather than
    rely on it. Default True (claude is the fleet majority).

    status_line: render the `statusLine` command entry (see
    docker/shared/statusline-mc.sh) that mirrors Claude Code's own live
    context-window accounting to disk for transcript_chat.read_statusline_state.
    Same claude-only reasoning as turn_signal_hooks — callers pass False for
    openclaude agents. Default True.
    """
    available = {p.key for p in list_available_plugins()}

    # Batcode treats non-listed plugins as enabled.
    # So: list ALL plugins, wanted ones as true, the rest as false.
    if cli_plugins is None:
        enabled_plugins = {k: True for k in sorted(available)}
    else:
        wanted = set(cli_plugins)
        enabled_plugins = {k: (k in wanted) for k in sorted(available)}

    all_marketplaces = get_known_marketplaces()
    needed_marketplaces = {}
    for plugin_key, is_enabled in enabled_plugins.items():
        if not is_enabled:
            continue
        parts = plugin_key.split("@", 1)
        source = parts[1] if len(parts) > 1 else None
        if source and source in all_marketplaces:
            needed_marketplaces[source] = all_marketplaces[source]

    # MEM-03 (Phase 2): reuse template_renderer's cached Environment instead of
    # constructing a new one per call. Pitfall 4 (RESEARCH.md): the previous
    # inline Environment(...) re-parsed cli_agent_settings.json.j2 on every
    # render. Both paths use the same backend/templates/ directory, so the
    # shared singleton (auto_reload=False, cache_size=512) is correct here.
    from app.services.template_renderer import _get_env as _shared_env
    template = _shared_env().get_template("cli_agent_settings.json.j2")
    return template.render(
        system_prompt=system_prompt,
        model=model,
        enabled_plugins=enabled_plugins,
        extra_marketplaces=needed_marketplaces,
        turn_signal_hooks=turn_signal_hooks,
        status_line=status_line,
    )


def render_agent_installed_plugins(cli_plugins: list[str] | None) -> str:
    """Renders agent-specific installed_plugins.json (only its plugins)."""
    master_file = _plugins_dir() / "installed_plugins.json"
    if not master_file.exists():
        return json.dumps({"version": 2, "plugins": {}}, indent=2)

    try:
        data = json.loads(master_file.read_text())
        all_plugins = data.get("plugins", {})
    except (json.JSONDecodeError, OSError):
        return json.dumps({"version": 2, "plugins": {}}, indent=2)

    if cli_plugins is None:
        filtered = all_plugins
    else:
        plugin_set = set(cli_plugins)
        filtered = {k: v for k, v in all_plugins.items() if k in plugin_set}

    return json.dumps({"version": 2, "plugins": filtered}, indent=2)


def _statusline_script_source() -> Path:
    """Path to the shared statusline script this repo ships
    (docker/shared/statusline-mc.sh). Mirrors the settings.mc_repo_path
    pattern used elsewhere (cli_versions.py, compose_renderer.py) — docker/
    is live-mounted into the backend container at the same absolute host
    path (see docker-compose.yml), so this resolves correctly both in dev
    and inside the container."""
    from app.config import settings as _settings

    return Path(_settings.mc_repo_path) / "docker" / "shared" / "statusline-mc.sh"


# ── Agent-writable config folders: shared, hardened helpers ───────────────
# An agent can write into its own claude-config/ (skills, plugins). Every
# file or folder MC reads from there is untrusted: no symlink is followed,
# reads are size-capped, and MC never acts outside the agent's folder.

#: Upper bound for any agent-writable JSON file MC parses (manifests,
#: installed_plugins.json, known_marketplaces.json, settings.json).
AGENT_JSON_MAX_BYTES = 64 * 1024

#: Cap for the agent's own Claude Code config files MC merges from
#: (settings.json carries the whole soul prompt — ~77 KB seen live).
AGENT_CONFIG_MAX_BYTES = 1024 * 1024


class AgentConfigSyncRefused(OSError):
    """The target folder is not a real folder inside the agent's own
    directory (symlinked, or resolves elsewhere) — MC refuses to sync."""


def _is_plain_name(name: object) -> bool:
    """True for a single, ordinary folder name — no path separator, not
    ``.``/``..``, not absolute. Entries from agent-writable files must pass
    this before they are ever joined to a path."""
    return (
        isinstance(name, str)
        and name not in ("", ".", "..")
        and "/" not in name
        and "\\" not in name
        and "\0" not in name
    )


def _refuse_unless_real_dir_under(
    root: Path, target: Path,
    error: type[AgentConfigSyncRefused] = AgentConfigSyncRefused,
) -> None:
    """Raise :class:`AgentConfigSyncRefused` unless every existing folder from
    below ``root`` down to ``target`` is a real folder (no symlink) and
    ``target`` resolves inside ``root``. ``root`` itself is not checked (it
    is MC's own path, e.g. ~/.mc/agents/<slug> or the host workspace)."""
    try:
        rel = target.relative_to(root)
    except ValueError:
        raise error(f"{target} is not inside {root}")
    cur = root
    for part in rel.parts:
        cur = cur / part
        if cur.is_symlink():
            raise error(f"{cur} is a symlink, refusing to sync")
        if cur.exists() and not cur.is_dir():
            raise error(f"{cur} is not a folder, refusing to sync")
    if target.exists():
        try:
            target.resolve().relative_to(root.resolve())
        except ValueError:
            raise error(f"{target} resolves outside {root}")


def _read_agent_json(path: Path, max_bytes: int = AGENT_JSON_MAX_BYTES) -> Any:
    """Parse an agent-writable JSON file. ``None`` when it is missing, a
    symlink (``O_NOFOLLOW``), not a regular file (FIFOs open non-blocking),
    larger than ``max_bytes``,
    not valid JSON or nested too deeply to parse."""
    try:
        # O_NONBLOCK: opening a FIFO (agent-planted) must not block — the
        # sync runs inside async request handlers. fstat below then rejects
        # anything that is not a regular file.
        fd = os.open(path, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
                     | getattr(os, "O_NONBLOCK", 0))
    except OSError:
        return None
    try:
        import stat as _stat
        st = os.fstat(fd)
        if not _stat.S_ISREG(st.st_mode) or st.st_size > max_bytes:
            logger.warning("Ignoring %s (not a regular file or > %d bytes)", path, max_bytes)
            return None
        raw = os.read(fd, max_bytes + 1)
    except OSError:
        return None
    finally:
        os.close(fd)
    if len(raw) > max_bytes:
        return None
    try:
        return json.loads(raw.decode("utf-8"))
    except (ValueError, RecursionError) as e:
        logger.warning("Unreadable %s: %s", path, type(e).__name__)
        return None


def _atomic_write_text(path: Path, text: str) -> None:
    """Write via a fresh ``mkstemp`` file in the same folder (``O_EXCL``, so
    a planted symlink is never followed) and ``os.replace`` it into place
    (replaces a symlink at ``path`` itself, never its target).

    Mode: ``mkstemp`` creates 0600, but the agent may run under another uid
    and must still read what MC writes (settings.json, plugin files). Keep
    the mode of an existing regular file at ``path`` (``lstat`` — a symlink's
    target never lends its mode), else 0644 like the old ``write_text``."""
    import stat as _stat
    import tempfile
    try:
        st = os.lstat(path)
        mode = _stat.S_IMODE(st.st_mode) if _stat.S_ISREG(st.st_mode) else 0o644
    except OSError:
        mode = 0o644
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.", suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(text)
            os.fchmod(f.fileno(), mode)
        os.replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def _remove_entry_no_follow(path: Path) -> None:
    """Remove one MC-managed file/folder. A symlink is unlinked, never
    followed (``shutil.rmtree`` also unlinks inner symlinks, see its docs)."""
    if path.is_symlink() or path.is_file():
        path.unlink()
    elif path.is_dir():
        shutil.rmtree(path)


# ── Plugins ────────────────────────────────────────────────────────────────

#: File in an agent's ``claude-config/plugins/`` that records what MC itself
#: wrote there: ``plugins`` (keys MC installed = the assigned ones),
#: ``marketplaces`` (names MC wrote to known_marketplaces.json) and ``paths``
#: (``marketplaces/<m>``, ``cache/<m>/<plugin>``). The sync only removes or
#: replaces those folders, so plugins/marketplaces the agent installed itself
#: survive every sync and stay enabled.
#:
#: The manifest sits in an agent-writable folder: it may only ever make an
#: entry *MC's* (stricter), never the agent's. Library plugins follow MC's
#: DB — see ``_split_agent_plugins``.
MANAGED_PLUGINS_MANIFEST = ".mc-managed.json"


class PluginSyncRefused(AgentConfigSyncRefused):
    """Plugins folder unsafe to sync (see AgentConfigSyncRefused)."""


#: Status text when the plugin library is missing/empty (plugin folders and
#: manifest left unchanged; settings.json is still rendered).
PLUGIN_LIBRARY_MISSING_NOTE = "plugin library missing or empty, plugin folders unchanged"


class PluginSyncResult(dict):
    """``{file/folder: written ok}`` plus ``library_missing`` (library
    missing/empty → plugin folders and manifest were left unchanged) and
    ``refused`` (reason the plugin part was refused, else ``None``)."""

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self.library_missing: bool = False
        #: Why the plugin part (folders, plugin JSON files, manifest) was
        #: refused; settings.json is still rendered. ``None`` = not refused.
        self.refused: str | None = None


def _is_managed_plugin_path(rel: object) -> bool:
    """Only ``marketplaces/<m>`` or ``cache/<m>/<entry>`` with plain names.
    The manifest sits in an agent-writable folder, so anything else is
    ignored and can never make the sync delete outside these folders."""
    if not isinstance(rel, str):
        return False
    parts = rel.split("/")
    if len(parts) == 2 and parts[0] == "marketplaces":
        return _is_plain_name(parts[1])
    if len(parts) == 3 and parts[0] == "cache":
        return _is_plain_name(parts[1]) and _is_plain_name(parts[2])
    return False


def _read_agent_dict(path: Path) -> dict[str, Any]:
    """An agent-writable JSON object (capped, no symlink); ``{}`` otherwise."""
    data = _read_agent_json(path, AGENT_CONFIG_MAX_BYTES)
    return data if isinstance(data, dict) else {}


def _shared_plugin_paths() -> set[str]:
    """Every folder path the MC library could put into an agent's plugins dir."""
    paths: set[str] = set()
    shared = _plugins_dir()
    try:
        mp = shared / "marketplaces"
        if mp.is_dir():
            paths |= {f"marketplaces/{d.name}" for d in mp.iterdir() if d.is_dir()}
        cache = shared / "cache"
        if cache.is_dir():
            for m in cache.iterdir():
                if m.is_dir():
                    paths |= {f"cache/{m.name}/{c.name}" for c in m.iterdir()}
    except OSError:
        pass
    return paths


def _read_plugin_manifest(
    plugin_out: Path, mc_keys: set[str], mc_markets: set[str], shared_paths: set[str],
) -> tuple[set[str], set[str], set[str]]:
    """(plugin keys, marketplace names, folder paths) MC wrote on the last sync.

    No/unusable manifest = written by the old wipe-everything sync: what
    matches the MC library counts as managed, everything else is the agent's.
    Callers only migrate with a non-empty library."""
    manifest = plugin_out / MANAGED_PLUGINS_MANIFEST
    if manifest.exists() or manifest.is_symlink():
        data = _read_agent_json(manifest)
        lists = [data.get(k) for k in ("plugins", "marketplaces", "paths")] \
            if isinstance(data, dict) else [None]
        if all(isinstance(v, list) for v in lists):
            keys = {k for k in lists[0] if isinstance(k, str)}
            markets = {m for m in lists[1] if isinstance(m, str)}
            paths = {r for r in lists[2] if _is_managed_plugin_path(r)}
            return keys, markets, paths
        logger.warning("Unusable %s, migrating", manifest)
    paths = {r for r in shared_paths
             if (plugin_out / r).exists() or (plugin_out / r).is_symlink()}
    return set(mc_keys), set(mc_markets), paths


def _master_plugin_entries() -> dict[str, Any]:
    """``plugins`` of the shared library's installed_plugins.json (MC-owned)."""
    try:
        data = json.loads((_plugins_dir() / "installed_plugins.json").read_text())
        plugins = data.get("plugins", {}) if isinstance(data, dict) else {}
        return plugins if isinstance(plugins, dict) else {}
    except (OSError, ValueError):
        return {}


def _split_agent_plugins(
    old_ipj: object, old_enabled: object, *,
    mc_keys: set[str], assigned: set[str], prev_keys: set[str],
    master: dict[str, Any],
) -> tuple[dict[str, Any], dict[str, Any]]:
    """The agent's own ``installed_plugins.json`` entries and
    ``enabledPlugins`` values to carry over. Source of truth for library
    plugins is MC's DB (``cli_plugins``), never the agent-writable files:

    (a) library plugin assigned to this agent → MC decides (on); nothing
        of the agent's is carried, whatever the manifest says;
    (b) library plugin NOT assigned → the agent's own only with its own
        install record (an installed_plugins.json entry that differs from
        the library entry MC would write, and not one MC installed on the
        last sync); a flipped enabledPlugins switch alone is not enough;
    (c) plugin outside the library → the agent's own, unless MC wrote it
        while it was still in the library (stale MC entry)."""
    ipj = old_ipj if isinstance(old_ipj, dict) else {}
    enabled = old_enabled if isinstance(old_enabled, dict) else {}
    agent_ipj: dict[str, Any] = {}
    agent_enabled: dict[str, Any] = {}
    for key in set(ipj) | set(enabled):
        if not isinstance(key, str):
            continue
        if key in mc_keys:
            if key in assigned or key in prev_keys:
                continue  # (a), or MC's own install from the last sync
            entry = ipj.get(key)
            if entry is None or entry == master.get(key):
                continue  # no install record of its own → MC decides (off)
            agent_ipj[key] = entry
            value = enabled.get(key, True)
            agent_enabled[key] = value if isinstance(value, bool) else True
        elif key not in prev_keys:  # (c)
            if key in ipj:
                agent_ipj[key] = ipj[key]
            if key in enabled:
                agent_enabled[key] = enabled[key]
    return agent_ipj, agent_enabled


def _write_plugin_manifest(
    plugin_out: Path, keys: set[str], markets: set[str], paths: set[str],
) -> None:
    """Atomically record what MC manages in this plugins folder."""
    _atomic_write_text(plugin_out / MANAGED_PLUGINS_MANIFEST, json.dumps({
        "version": 1,
        "plugins": sorted(keys),
        "marketplaces": sorted(markets),
        "paths": sorted(paths),
    }, indent=2) + "\n")


def _inside_real_dirs(plugin_out: Path, rel: str) -> bool:
    """True when no folder between ``plugin_out`` and ``plugin_out/rel`` is a
    symlink — so removing or copying that entry can never act outside."""
    cur = plugin_out
    for part in rel.split("/")[:-1]:
        cur = cur / part
        if cur.is_symlink():
            return False
    return True


def _refusal_reason(e: OSError) -> str:
    """Status text for a refused plugin part."""
    return str(e) if isinstance(e, PluginSyncRefused) else f"{type(e).__name__}: {e}"


def _own_non_library_settings(agent_dir: Path, cfg: Path) -> tuple[dict[str, Any], dict[str, Any]]:
    """The agent's own ``enabledPlugins`` / ``extraKnownMarketplaces`` entries
    for names outside the MC library, read from the existing settings.json.
    Used when the plugin part is refused (no manifest/plan available):
    library names are always MC's, so only non-library ones are carried."""
    try:
        _refuse_unless_real_dir_under(agent_dir, cfg, PluginSyncRefused)
        old = _read_agent_dict(cfg / "settings.json")
        mc_keys = {p.key for p in list_available_plugins()}
        mc_markets = set(get_known_marketplaces())
    except OSError:
        return {}, {}

    def _outside(d: object, library: set[str]) -> dict[str, Any]:
        if not isinstance(d, dict):
            return {}
        return {k: v for k, v in d.items() if isinstance(k, str) and k not in library}

    return (_outside(old.get("enabledPlugins"), mc_keys),
            _outside(old.get("extraKnownMarketplaces"), mc_markets))


def _plan_plugin_part(
    agent_slug: str, agent_dir: Path, plugin_out: Path,
    cli_plugins: list[str] | None, written: "PluginSyncResult", recheck: Any,
) -> dict[str, Any]:
    """Decide everything for the plugin part before any write. Raises
    :class:`PluginSyncRefused` when the plugins folder is unsafe."""
    # claude-config/ and plugins/ must be real folders inside the agent dir —
    # a symlink could point at the shared library or another agent.
    _refuse_unless_real_dir_under(agent_dir, plugin_out, PluginSyncRefused)
    manifest_path = plugin_out / MANAGED_PLUGINS_MANIFEST
    if manifest_path.is_dir() and not manifest_path.is_symlink():
        raise PluginSyncRefused(
            f"{manifest_path} is a folder; the name is reserved for MC's "
            "manifest — rename or remove it"
        )
    plugin_out.mkdir(parents=True, exist_ok=True)
    for dirname in ("cache", "marketplaces"):
        out_dir = plugin_out / dirname
        if out_dir.is_symlink():
            # Legacy layout symlinked these to the shared store: drop the
            # link itself (never followed) and use a real folder.
            out_dir.unlink()
        out_dir.mkdir(exist_ok=True)
    recheck()

    # The MC library. Missing/empty (unmounted, mid-reseed) → hands off:
    # carry every existing entry over, change no folder, write no manifest —
    # otherwise old MC copies freeze as "agent-made" or all MC plugins go.
    mc_keys = {p.key for p in list_available_plugins()}
    shared_km = get_known_marketplaces()
    mc_markets = set(shared_km)
    shared_paths = _shared_plugin_paths()
    hands_off = not (mc_keys or mc_markets or shared_paths)
    if hands_off:
        written.library_missing = True
        logger.warning("Plugin library %s missing or empty — %s's plugin "
                       "folders left as is", _plugins_dir(), agent_slug)
        prev_keys, prev_markets, prev_paths = set(), set(), set()
    else:
        prev_keys, prev_markets, prev_paths = _read_plugin_manifest(
            plugin_out, mc_keys, mc_markets, shared_paths)
    assigned = set(mc_keys) if cli_plugins is None else (set(cli_plugins) & mc_keys)

    # What the agent added itself (``/plugin install``, ``/plugin marketplace
    # add``) — read BEFORE anything is rewritten.
    cfg = plugin_out.parent
    old_settings = _read_agent_dict(cfg / "settings.json")
    old_ipj = _read_agent_dict(plugin_out / "installed_plugins.json").get("plugins")
    old_km = _read_agent_dict(plugin_out / "known_marketplaces.json")
    old_km = old_km.get("marketplaces", old_km)
    if hands_off:
        # Nothing to compare against: keep every existing entry as it is.
        agent_ipj = dict(old_ipj) if isinstance(old_ipj, dict) else {}
        old_enabled = old_settings.get("enabledPlugins")
        agent_enabled = dict(old_enabled) if isinstance(old_enabled, dict) else {}
    else:
        agent_ipj, agent_enabled = _split_agent_plugins(
            old_ipj, old_settings.get("enabledPlugins"),
            mc_keys=mc_keys, assigned=assigned, prev_keys=prev_keys,
            master=_master_plugin_entries(),
        )

    def _their_markets(d: object) -> dict[str, Any]:
        # Library marketplace names are always MC's; others are the agent's
        # unless MC wrote them while they were in the library.
        if not isinstance(d, dict):
            return {}
        return {k: v for k, v in d.items() if isinstance(k, str)
                and k not in mc_markets and k not in prev_markets}

    agent_km = _their_markets(old_km)
    agent_extra = _their_markets(old_settings.get("extraKnownMarketplaces"))
    agent_keys = set(agent_ipj) | set(agent_enabled)

    # cache/ and marketplaces/ — only copy needed marketplace dirs. Managed
    # per marketplace folder and per cache/<marketplace>/<plugin> entry: an
    # agent's plugin from an MC marketplace lands in that same cache folder.
    needed_cache = _needed_marketplace_sources(cli_plugins)
    # Keep the marketplace folders the agent's own plugins come from (their
    # cache entries are the agent's, MC does not add library cache for them).
    needed_markets = needed_cache if needed_cache is None else (
        needed_cache | {k.split("@", 1)[1] for k in agent_keys if "@" in k}
    )
    wanted: dict[str, Path] = {}
    if not hands_off:
        for dirname in ("cache", "marketplaces"):
            shared_dir = _plugins_dir() / dirname
            needed = needed_markets if dirname == "marketplaces" else needed_cache
            try:
                if not shared_dir.is_dir():
                    continue
                for d in shared_dir.iterdir():
                    if not d.is_dir() or (needed is not None and d.name not in needed):
                        continue
                    if dirname == "marketplaces":
                        wanted[f"marketplaces/{d.name}"] = d
                    else:
                        for c in d.iterdir():
                            wanted[f"cache/{d.name}/{c.name}"] = c
            except OSError as e:
                logger.error("Error reading shared %s: %s", dirname, e)
                written[dirname] = False

    # Decide every folder before writing anything.
    to_copy: dict[str, Path] = {}
    for rel, src in sorted(wanted.items()):
        dst = plugin_out / rel
        if not _inside_real_dirs(plugin_out, rel):
            raise PluginSyncRefused(f"{dst} goes through a symlink, refusing")
        if rel not in prev_paths and (dst.exists() or dst.is_symlink()):
            logger.warning(
                "Plugin folder %s for %s: agent's own copy kept, MC library "
                "copy not installed", rel, agent_slug,
            )
            continue
        to_copy[rel] = src

    return {
        "hands_off": hands_off,
        "shared_km": shared_km,
        "agent_ipj": agent_ipj,
        "agent_enabled": agent_enabled,
        "agent_km": agent_km,
        "agent_extra": agent_extra,
        "prev_keys": prev_keys,
        "prev_markets": prev_markets,
        "prev_paths": prev_paths,
        "wanted": wanted,
        "to_copy": to_copy,
        "final_keys": assigned - set(agent_ipj),
        "final_markets": mc_markets - set(agent_km),
    }


def _apply_plugin_part(
    agent_slug: str, plugin_out: Path, cli_plugins: list[str] | None,
    plan: dict[str, Any], written: "PluginSyncResult", recheck: Any,
) -> None:
    """Write installed_plugins.json, known_marketplaces.json, the folders and
    the manifest from ``plan``. Raises :class:`PluginSyncRefused` when a
    folder turns out to be (or became) a symlink."""
    hands_off = plan["hands_off"]
    prev_keys, prev_markets, prev_paths = plan["prev_keys"], plan["prev_markets"], plan["prev_paths"]
    final_keys, final_markets = plan["final_keys"], plan["final_markets"]
    to_copy, wanted = plan["to_copy"], plan["wanted"]
    final_paths = set(to_copy)

    # Record BEFORE changing anything (previous ∪ new): a crash or a failed
    # final write can then never strand an MC folder as "agent-made". If
    # even this write fails, change nothing (raises).
    recheck()
    if not hands_off:
        try:
            _write_plugin_manifest(plugin_out, prev_keys | final_keys,
                                   prev_markets | final_markets, prev_paths | final_paths)
        except OSError as e:
            # No record → change no plugin file or folder at all.
            raise PluginSyncRefused(f"manifest write failed, plugin part skipped: {e}") from e

    # Agent-specific installed_plugins.json
    try:
        content = render_agent_installed_plugins(cli_plugins)
        if plan["agent_ipj"]:
            data = json.loads(content)
            data["plugins"].update(plan["agent_ipj"])
            content = json.dumps(data, indent=2)
        _atomic_write_text(plugin_out / "installed_plugins.json", content)
        written["installed_plugins.json"] = True
    except Exception as e:
        logger.error("Error writing installed_plugins.json for %s: %s", agent_slug, e)
        written["installed_plugins.json"] = False

    # known_marketplaces.json — copy with container paths
    try:
        rewritten = _rewrite_marketplace_paths(plan["shared_km"])
        rewritten.update(plan["agent_km"])  # only names outside the library
        _atomic_write_text(plugin_out / "known_marketplaces.json",
                           json.dumps(rewritten, indent=2))
        written["known_marketplaces.json"] = True
    except Exception as e:
        logger.error("Error writing known_marketplaces.json for %s: %s", agent_slug, e)
        written["known_marketplaces.json"] = False

    written.setdefault("cache", True)
    written.setdefault("marketplaces", True)
    if hands_off:
        return

    # Remove only what MC wrote before and no longer wants. An entry whose
    # removal fails stays recorded, so the next sync retries it.
    failed_removals: set[str] = set()
    for rel in sorted(prev_paths - set(wanted)):
        recheck(rel)
        dst = plugin_out / rel
        try:
            _remove_entry_no_follow(dst)
            parent = dst.parent
            if rel.startswith("cache/") and parent.is_dir() and not any(parent.iterdir()):
                parent.rmdir()
        except OSError as e:
            logger.error("Plugin removal failed %s → %s: %s", rel, agent_slug, e)
            written[rel.split("/", 1)[0]] = False
            failed_removals.add(rel)

    for rel, src in to_copy.items():
        recheck(rel)
        dst = plugin_out / rel
        try:
            if dst.exists() or dst.is_symlink():
                _remove_entry_no_follow(dst)  # previously managed → refresh
            dst.parent.mkdir(parents=True, exist_ok=True)
            if src.is_dir():
                shutil.copytree(src, dst)
            else:
                shutil.copy2(src, dst)
        except Exception as e:  # a partial copy stays recorded → MC cleans it
            logger.error("Plugin copy failed %s → %s: %s", rel, agent_slug, e)
            written[rel.split("/", 1)[0]] = False

    # Final record. If this write fails, the pre-change record (a superset)
    # stays — still safe.
    try:
        _write_plugin_manifest(plugin_out, final_keys, final_markets,
                               final_paths | failed_removals)
    except OSError as e:
        logger.error("Writing %s for %s failed: %s",
                     MANAGED_PLUGINS_MANIFEST, agent_slug, e)


def sync_agent_plugins_to_disk(
    agent_slug: str,
    system_prompt: str,
    model: str,
    cli_plugins: list[str] | None,
    *,
    turn_signal_hooks: bool = True,
    status_line: bool = True,
) -> PluginSyncResult:
    """Writes settings.json + installed_plugins.json for an agent to disk.

    turn_signal_hooks: forwarded to render_agent_settings — False for
    openclaude agents so no `hooks` key is emitted (see render_agent_settings).

    status_line: forwarded to render_agent_settings (no `statusLine` key for
    openclaude agents) and additionally gates whether statusline-mc.sh itself
    gets copied into claude-config/ below — no point shipping the script to
    a container whose settings.json never references it.
    """
    agent_dir = _agents_dir() / agent_slug
    cfg = agent_dir / "claude-config"
    plugin_out = cfg / "plugins"
    written = PluginSyncResult()

    def _recheck(rel: str | None = None) -> None:
        # Re-checked right before every write/removal phase and immediately
        # before EACH removal and copy: narrows the window in which an agent
        # could swap a folder for a symlink after the plan. A residual race
        # remains between a check and the following syscall; closing it
        # fully needs dir_fd-relative operations (openat/unlinkat) — tracked
        # as follow-up.
        for sub in ("cache", "marketplaces"):
            _refuse_unless_real_dir_under(agent_dir, plugin_out / sub, PluginSyncRefused)
        if rel is not None and not _inside_real_dirs(plugin_out, rel):
            raise PluginSyncRefused(f"{plugin_out / rel} goes through a symlink, refusing")

    # ── 1. Plan the plugin part. A refusal here never blocks settings.json
    #       (soul prompt, model): it is written below without carry-over.
    #       Any OSError counts as a refusal here (cache/ planted as a file or
    #       FIFO, chmod 000, ...): the agent's folder is not usable.
    plan: dict[str, Any] | None = None
    try:
        plan = _plan_plugin_part(agent_slug, agent_dir, plugin_out, cli_plugins,
                                 written, _recheck)
    except OSError as e:  # PluginSyncRefused is an OSError too
        written.refused = _refusal_reason(e)
        logger.error("Plugin part for %s refused: %s", agent_slug, written.refused)

    if plan:
        agent_enabled, agent_extra = plan["agent_enabled"], plan["agent_extra"]
    else:
        # Refused: still keep the agent's own non-library entries, so a
        # temporary refusal does not cost the agent its own plugins.
        agent_enabled, agent_extra = _own_non_library_settings(agent_dir, cfg)

    # ── 2. settings.json — canonical (parent) + claude-config mirror.
    # Docker mounts claude-config/ as /home/agent/.claude/, and openclaude reads
    # settings.json from CLAUDE_CONFIG_DIR. The parent copy is the source of
    # truth the host sees; the mirror is what the container sees. A symlink
    # would be cleaner but breaks across the Docker mount boundary (parent
    # lies outside the mount), so we write both — identical content each time.
    # Atomic writes replace a symlink at the path, never write through it.
    settings_file = agent_dir / "settings.json"
    mirror_file = cfg / "settings.json"
    try:
        cfg_ok = True
        try:
            _refuse_unless_real_dir_under(agent_dir, cfg, PluginSyncRefused)
        except PluginSyncRefused as e:
            cfg_ok = False
            written.refused = written.refused or str(e)
        content = render_agent_settings(
            agent_slug, system_prompt, model, cli_plugins,
            turn_signal_hooks=turn_signal_hooks,
            status_line=status_line,
        )
        if agent_enabled or agent_extra:
            merged = json.loads(content)
            merged.setdefault("enabledPlugins", {}).update(agent_enabled)
            if agent_extra:
                merged.setdefault("extraKnownMarketplaces", {}).update(agent_extra)
            content = json.dumps(merged, indent=2) + "\n"
        settings_file.parent.mkdir(parents=True, exist_ok=True)
        _atomic_write_text(settings_file, content)
        if cfg_ok:
            cfg.mkdir(parents=True, exist_ok=True)
            _atomic_write_text(mirror_file, content)
        written["settings.json"] = cfg_ok
    except Exception as e:
        logger.error("Error writing settings.json for %s: %s", agent_slug, e)
        written["settings.json"] = False
        cfg_ok = False

    # statusline-mc.sh — the script settings.json's `statusLine.command`
    # invokes above. Lives directly in claude-config/ (mounted 1:1 to
    # /home/agent/.claude/), matching the literal path in that command:
    # "bash /home/agent/.claude/statusline-mc.sh".
    if status_line:
        script_dst = cfg / "statusline-mc.sh"
        try:
            if not cfg_ok:
                raise PluginSyncRefused(f"{cfg} is not a real folder of the agent")
            script_src = _statusline_script_source()
            _atomic_write_text(script_dst, script_src.read_text(encoding="utf-8"))
            script_dst.chmod(0o755)
            written["statusline-mc.sh"] = True
        except Exception as e:
            logger.error(
                "Error copying statusline-mc.sh for %s: %s", agent_slug, e
            )
            written["statusline-mc.sh"] = False

    # ── 3. Plugin part: files, folders, manifest.
    if plan is None:
        written["cache"] = False
        written["marketplaces"] = False
        return written
    try:
        _apply_plugin_part(agent_slug, plugin_out, cli_plugins, plan, written, _recheck)
    except OSError as e:  # late refusal or I/O error: settings.json is written
        written.refused = _refusal_reason(e)
        written["cache"] = False
        written["marketplaces"] = False
        logger.error("Plugin part for %s refused: %s", agent_slug, written.refused)
    return written


class GithubSkillEntry(BaseModel):
    name: str          # "stitch-design"
    repo_name: str     # "stitch-skills"
    source: str        # "google-labs-code/stitch-skills"
    version: str       # git hash short


class GithubSkillRepo(BaseModel):
    name: str          # "stitch-skills"
    source: str        # "google-labs-code/stitch-skills"
    version: str       # git hash short
    skills: list[str]  # ["stitch-design", "shadcn-ui", ...]


def list_github_skill_repos() -> list[GithubSkillRepo]:
    """Reads skills-lock.json and lists installed GitHub skill repos."""
    skills_dir = _github_skills_dir()
    lock_file = skills_dir / "skills-lock.json"

    if not lock_file.exists():
        return []

    try:
        data = json.loads(lock_file.read_text())
        skills_map = data.get("skills", {})
    except (json.JSONDecodeError, OSError) as e:
        logger.error("Error reading skills-lock.json: %s", e)
        return []

    result = []
    for repo_name, info in skills_map.items():
        source = info.get("source", repo_name)
        version = info.get("computedHash", "unknown")[:8]
        repo_dir = skills_dir / repo_name

        # Find SKILL.md files in the repo
        skill_names: list[str] = []
        if repo_dir.exists():
            for skill_md in sorted(repo_dir.rglob("SKILL.md")):
                rel = skill_md.parent.relative_to(repo_dir)
                skill_names.append(str(rel) if str(rel) != "." else repo_name)

        result.append(GithubSkillRepo(
            name=repo_name,
            source=source,
            version=version,
            skills=skill_names,
        ))

    return sorted(result, key=lambda r: r.name)


# ── Custom Skills (standalone SKILL.md in ~/.mc/skills/) ──────────────


def _custom_skills_dir() -> Path:
    """Path to the central custom-skills library."""
    home = os.environ.get("HOME_HOST") or os.path.expanduser("~")
    return Path(home) / ".mc" / "skills"


class CustomSkill(BaseModel):
    name: str           # "mc-debug"
    description: str    # from SKILL.md frontmatter (first line after name:)
    path: str           # absolute path


def list_skills_in_dir(skills_dir: Path) -> list[CustomSkill]:
    """Scans ``skills_dir`` for ``<skill-name>/SKILL.md`` entries and parses
    each one's ``description:`` frontmatter line. Shared by
    ``list_custom_skills`` (the central ``~/.mc/skills/`` library) and any
    other caller that needs the same directory shape read the same way — a
    per-agent synced skills dir (``claude-config/skills/``, see
    ``sync_agent_skills_to_disk``) has this exact layout, since that
    function copies both plain custom skills AND resolved plugin-provided
    skill symlinks into it uniformly. Returns ``[]`` if ``skills_dir``
    doesn't exist; a malformed/unreadable ``SKILL.md`` yields an empty
    description rather than being skipped (matches the original
    ``list_custom_skills`` behavior — name/path still come from the
    directory entry itself, not the file content)."""
    if not skills_dir.exists():
        return []

    result = []
    for entry in sorted(skills_dir.iterdir()):
        if not entry.is_dir():
            continue
        skill_md = entry / "SKILL.md"
        if not skill_md.exists():
            continue

        # Extract description from SKILL.md (description: line in frontmatter)
        description = ""
        try:
            content = skill_md.read_text(encoding="utf-8")
            for line in content.splitlines():
                if line.strip().lower().startswith("description:"):
                    description = line.split(":", 1)[1].strip()
                    break
        except OSError:
            pass

        result.append(CustomSkill(
            name=entry.name,
            description=description,
            path=str(entry),
        ))

    return result


def list_custom_skills() -> list[CustomSkill]:
    """Lists all custom skills from ~/.mc/skills/."""
    return list_skills_in_dir(_custom_skills_dir())


# ── Skills ─────────────────────────────────────────────────────────────────

#: File inside an agent's skills folder that lists the skill folders MC
#: itself put there. The sync only ever removes/replaces folders named in
#: it, so skills the agent installs or writes itself survive every sync.
MANAGED_SKILLS_MANIFEST = ".mc-managed.json"


class SkillSyncRefused(AgentConfigSyncRefused):
    """Skills folder unsafe to sync (see AgentConfigSyncRefused)."""


class SkillSyncResult(dict):
    """``{skill name: copied ok}`` plus ``collisions`` (allowed library skills
    not installed because the agent has its own folder of that name) and
    ``library_missing`` (library missing/empty → nothing was changed)."""

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self.collisions: list[str] = []
        #: True when the skills library was missing/empty and nothing changed.
        self.library_missing: bool = False


def _read_managed_skills(target: Path, available: list[str]) -> set[str]:
    """Skill folder names MC managed in ``target`` on the previous sync.

    No (or an unreadable) manifest = a folder written by the old
    wipe-everything sync: every existing folder whose name is in the MC
    library counts as managed, everything else is left alone. Callers
    only get here with a non-empty library."""
    manifest = target / MANAGED_SKILLS_MANIFEST
    if manifest.exists() or manifest.is_symlink():
        data = _read_agent_json(manifest)
        names = data.get("skills") if isinstance(data, dict) else None
        if isinstance(names, list):
            return {n for n in names if _is_plain_name(n)}
        logger.warning("Unusable %s, migrating", manifest)
    library = set(available)
    try:
        return {
            d.name for d in target.iterdir()
            if d.name in library and (d.is_dir() or d.is_symlink())
        }
    except OSError:
        return set()


def _write_managed_skills(target: Path, names: set[str]) -> None:
    """Atomically record the folders MC manages."""
    _atomic_write_text(
        target / MANAGED_SKILLS_MANIFEST,
        json.dumps({"version": 1, "skills": sorted(names)}, indent=2) + "\n",
    )


def sync_agent_skills_to_disk(
    agent_slug: str,
    cli_skills: list[str] | None,
    target_dir: Path | None = None,
) -> dict[str, bool]:
    """Synchronizes custom skills into the agent's claude-config/skills/.

    Only touches the skill folders MC manages (listed in
    ``MANAGED_SKILLS_MANIFEST`` inside the target): previously managed
    folders that are no longer allowed are removed, allowed ones are
    replaced with a fresh copy as real directories. Every other folder —
    a skill the agent installed or wrote itself during a chat — is kept.
    Name collision: if an allowed library skill has the same name as a
    folder MC did not manage before, the agent's folder wins (kept as is,
    not adopted into the manifest, warning logged).
    Symlinks are resolved (via .resolve() + symlinks=False in copytree) —
    a skill in the shared dir can point to a deliverable outside the mount;
    in the target we need real files because the Docker mount boundary
    breaks symlinks. Example: client-brand-skill → Sparky deliverable ZIP.

    Call site: `sync_docker_agent_files` calls this on every sync-config so
    the container sees the current cli_skills allowlist as real files in the
    claude-config/skills/ dir. Before the fix on 2026-04-24, this function
    was built but never called anywhere — see the Boss reflection on a
    content task where Shakespeare had to reconstruct the skill via WebFetch.

    Args:
        agent_slug: Agent directory name (e.g. "shakespeare")
        cli_skills: Allowlist (None=all, []=none, ["mc-debug"]=only these)
        target_dir: Skills folder to mirror into. Default: the docker agent's
            ``~/.mc/agents/<slug>/claude-config/skills``. Host agents pass
            their own folder (``sync_host_agent_files``) because their config
            dir follows ``agent.workspace_path``, not the derived slug.

    Returns:
        Dict with skill name → True/False (copied/failed)
    """
    central = _custom_skills_dir()
    if target_dir is None:
        root = _agents_dir() / agent_slug
        target = root / "claude-config" / "skills"
    else:
        target = target_dir
        # Host agents: <workspace>/claude-config/.claude/skills → root is
        # the workspace (claude-config and below must be real folders).
        anchor = next((p for p in target.parents if p.name == "claude-config"), None)
        root = anchor.parent if anchor is not None else target.parent

    # A symlinked skills folder (or claude-config) could point at the
    # central library or anywhere else — never migrate/remove there.
    _refuse_unless_real_dir_under(root, target, SkillSyncRefused)
    target.mkdir(parents=True, exist_ok=True)
    _refuse_unless_real_dir_under(root, target, SkillSyncRefused)
    manifest_path = target / MANAGED_SKILLS_MANIFEST
    if manifest_path.is_dir() and not manifest_path.is_symlink():
        raise SkillSyncRefused(
            f"{manifest_path} is a folder; the name is reserved for MC's "
            "manifest — rename or remove it"
        )

    # List central skills. Accept both real directories and symlinks,
    # as long as the resolved target has a SKILL.md —
    # medewo-gruppe-brand, for example, is a symlink to a Sparky deliverable.
    available: list[str] = []
    if central.exists():
        for d in central.iterdir():
            try:
                resolved = d.resolve()
                if resolved.is_dir() and (resolved / "SKILL.md").exists():
                    available.append(d.name)
            except OSError:
                continue

    # Library missing or empty (unmounted, mid-reseed): change nothing.
    # Migrating or writing a manifest now would freeze old MC copies as
    # "agent-made" or remove every MC skill from the agent.
    if not available:
        logger.warning("Skills library %s missing or empty — %s left as is",
                       central, agent_slug)
        empty = SkillSyncResult()
        empty.library_missing = True
        return empty

    # Filter
    if cli_skills is None:
        allowed = available  # null = all
    elif len(cli_skills) == 0:
        allowed = []  # empty list = none
    else:
        allowed = [s for s in cli_skills if s in available]

    previously_managed = _read_managed_skills(target, available)
    # Collision: an allowed name whose folder MC did not manage → the
    # agent's own skill, keep it untouched.
    collisions = sorted(
        n for n in allowed
        if n not in previously_managed
        and ((target / n).exists() or (target / n).is_symlink())
    )
    for name in collisions:
        logger.warning(
            "Skill %s for %s: agent's own folder of that name kept, "
            "MC library copy not installed", name, agent_slug,
        )
    allowed = [n for n in allowed if n not in collisions]

    # Re-check the folder right before every write/removal phase and before
    # EACH removal and copy below: narrows the window in which an agent could swap the
    # folder for a symlink after the entry check. A residual race remains
    # between a check and the following syscall; closing it fully needs
    # dir_fd-relative operations (openat/unlinkat) — tracked as follow-up.
    _refuse_unless_real_dir_under(root, target, SkillSyncRefused)

    # Record BEFORE touching anything (previous ∪ allowed): a crash or a
    # failed final write can then never strand a copied MC skill as
    # "agent-made". If even this write fails, copy nothing (raises).
    _write_managed_skills(target, previously_managed | set(allowed))

    # Remove only what MC put here before and is no longer allowed. A folder
    # whose removal fails stays recorded, so the next sync retries it.
    _refuse_unless_real_dir_under(root, target, SkillSyncRefused)
    failed_removals: set[str] = set()
    for name in sorted(previously_managed - set(allowed)):
        _refuse_unless_real_dir_under(root, target, SkillSyncRefused)
        try:
            _remove_entry_no_follow(target / name)
        except OSError as e:
            logger.error("Skill removal failed %s → %s: %s", name, agent_slug, e)
            failed_removals.add(name)

    # Copy (132 KB total — cheap). symlinks=False + src.resolve() resolves
    # symlink chains so the container ends up with real files.
    result = SkillSyncResult()
    result.collisions = collisions
    # NEVER duplicate build artifacts and VCS state per agent — that
    # blows the sync up to hundreds of MB per skill and includes platform-
    # specific native binaries (e.g. macOS-arm64 node_modules, useless
    # in Linux containers). Working-copy pattern: agent copies the skill into
    # its /workspace and runs npm install there. See skill
    # viral-shorts/sub-skills/compose-segments.md.
    skill_ignore = shutil.ignore_patterns(
        "node_modules", "out", "dist", ".turbo", ".next",
        ".git", ".cache", "__pycache__", ".venv", "venv",
        "*.pyc", ".DS_Store",
    )
    for skill_name in sorted(allowed):
        _refuse_unless_real_dir_under(root, target, SkillSyncRefused)
        try:
            src = (central / skill_name).resolve()
            dst = target / skill_name
            if dst.exists() or dst.is_symlink():
                _remove_entry_no_follow(dst)  # previously managed → refresh
            shutil.copytree(src, dst, symlinks=False, ignore=skill_ignore)
            result[skill_name] = True
        except (OSError, shutil.Error) as e:
            logger.error("Skill copy failed %s → %s: %s", skill_name, agent_slug, e)
            result[skill_name] = False

    # Final record: every attempted name is MC's (a failed copy may leave a
    # partial folder the next sync must be allowed to clean up). If this
    # write fails, the pre-copy record (a superset) stays — still safe.
    try:
        _write_managed_skills(target, set(allowed) | failed_removals)
    except OSError as e:
        logger.error("Writing %s for %s failed: %s",
                     MANAGED_SKILLS_MANIFEST, agent_slug, e)

    logger.info("Skills synced for %s: %d/%d (%s)",
                agent_slug, sum(result.values()), len(allowed),
                ", ".join(sorted(result.keys())) or "none")
    return result
