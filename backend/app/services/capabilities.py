"""The capability registry: skills, CLI plugins and MCP servers as one concept.

A *capability* is something an agent can be given. Today there are three
kinds — a skill (``SKILL.md`` folder in the central library), a CLI plugin
(an entry of the shared ``installed_plugins.json``) and an MCP server (a
manifest in the MCP registry). Each kind is one :class:`CapabilityKind`
entry here; a further kind is one more :func:`register` call, never a new
endpoint or a branch in shared code (ADR-093 §4, ADR-107 §2).

Every kind answers the same questions:

* ``list_items()`` — what is installed (name, description, source, version,
  state), read from the place that kind already uses;
* ``agent_field`` — the per-agent allowlist column it lives in
  (``None`` = all, ``[]`` = none, ``[...]`` = only these);
* ``harness_capability`` / ``host_written`` — what the per-runtime apply
  rules in ``install_executor`` check to say whether the agent's harness
  actually loads it (``install_executor.effect_reason``, one of
  :data:`REASON_CODES`);
* ``runs_code`` — whether an item of the kind executes code on the agent's
  machine (a skill is text; a plugin or MCP server runs a program).

The built-in kinds register at the bottom of this file.
"""
from __future__ import annotations

import logging
from collections.abc import Callable
from dataclasses import dataclass
from typing import Literal, get_args

logger = logging.getLogger(__name__)

#: What the registry knows about an item. ``ok`` = its file / manifest was
#: read. ``missing`` = an agent's allowlist names it, but it is not installed
#: (any more). Further states (an update is available, it fails to start) are
#: added once a kind has a real source for them; none has one yet.
State = Literal["ok", "missing"]
STATES: tuple[str, ...] = get_args(State)

#: Why an item does not take effect on an agent — the closed list
#: ``install_executor.effect_reason`` returns from (``None`` = it does). The
#: frontend maps every code to a text; a new code is added here first.
Reason = Literal[
    "harness_does_not_load",
    "host_harness_no_mc_config",
    "host_kind_not_written",
    "runtime_not_supported",
    "unknown_kind",
]
REASON_CODES: tuple[str, ...] = get_args(Reason)

#: Why a whole kind has no items in an answer (its listing raised). Kept apart
#: from :data:`REASON_CODES`: it is about the kind, not about one agent.
KindError = Literal["list_failed"]
KIND_ERRORS: tuple[str, ...] = get_args(KindError)


@dataclass(frozen=True)
class CapabilityItem:
    """One installed capability, the same shape for every kind.

    Skills have no ``version`` and ``source`` is always ``"library"`` in this
    stage — on purpose: the skill folder carries no origin record yet. Both
    are filled once skills record where they came from; nothing should build
    on a skill version before that.
    """

    #: The id stored in the agent's allowlist field (folder name, plugin key,
    #: MCP server name).
    name: str
    display_name: str
    description: str | None = None
    source: str | None = None
    version: str | None = None
    state: State = "ok"


@dataclass(frozen=True)
class CapabilityKind:
    """One kind of capability (ADR-107 registry entry)."""

    id: str
    #: The per-agent allowlist column on ``Agent`` (and ``AgentTemplate``).
    agent_field: str
    #: Field of ``harness_compat.HarnessCapabilities`` that says whether a
    #: container harness loads this kind.
    harness_capability: str
    #: Whether the host config writer writes this kind for host agents.
    host_written: bool
    #: Whether an item of this kind runs code on the agent's machine.
    runs_code: bool
    list_items: Callable[[], list[CapabilityItem]]


_KINDS: dict[str, CapabilityKind] = {}


def register(kind: CapabilityKind) -> CapabilityKind:
    """Add a kind. A duplicate id or an unknown state source is refused."""
    if kind.id in _KINDS:
        raise ValueError(f"capability kind {kind.id!r} is already registered")
    from app.services.harness_compat import HarnessCapabilities

    if kind.harness_capability not in HarnessCapabilities.__dataclass_fields__:
        raise ValueError(
            f"capability kind {kind.id!r}: unknown harness capability "
            f"{kind.harness_capability!r}"
        )
    _KINDS[kind.id] = kind
    return kind


def unregister(kind_id: str) -> None:
    """Remove a kind (tests register a dummy kind and take it out again)."""
    _KINDS.pop(kind_id, None)


def all_kinds() -> list[CapabilityKind]:
    return list(_KINDS.values())


def get(kind_id: str) -> CapabilityKind | None:
    return _KINDS.get(kind_id)


def enabled_for(selection: list[str] | None, name: str) -> bool:
    """Allowlist semantics shared by all three agent fields."""
    return selection is None or name in selection


def with_missing(
    items: list[CapabilityItem], selections: list[list[str] | None],
) -> list[CapabilityItem]:
    """``items`` plus one ``missing`` item per name that an allowlist in
    ``selections`` names but that is not installed — so "what does this agent
    have" is complete. Order: installed first, then missing names sorted."""
    installed = {i.name for i in items}
    names = {n for sel in selections if sel for n in sel if n not in installed}
    return items + [
        CapabilityItem(name=n, display_name=n, state="missing") for n in sorted(names)
    ]


# ── Built-in kinds ────────────────────────────────────────────────────────


def _list_skills() -> list[CapabilityItem]:
    # The one skill library: plugin_manager reads it, sync_agent_skills_to_disk
    # copies from it and the install executor writes into it. The old
    # GET /skills route reads the same folder (plus the container's own home
    # when HOME_HOST differs); a skill is listed here once, by folder name —
    # the id cli_skills stores.
    from app.services.plugin_manager import list_custom_skills

    return [
        CapabilityItem(
            name=s.name,
            display_name=s.name,
            description=s.description or None,
            source="library",
        )
        for s in list_custom_skills()
    ]


def _list_plugins() -> list[CapabilityItem]:
    from app.services.plugin_manager import list_available_plugins

    return [
        CapabilityItem(
            name=p.key,
            display_name=p.name,
            source=p.source,
            version=None if p.version == "unknown" else p.version,
        )
        for p in list_available_plugins()
    ]


def _list_mcp_servers() -> list[CapabilityItem]:
    from app.services.mcp_registry import MCPRegistry

    return [
        CapabilityItem(
            name=m.name,
            display_name=m.name,
            description=m.description,
            source=m.source,
            version=m.installed_version,
        )
        for m in MCPRegistry().list_installed()
    ]


register(CapabilityKind(
    id="skill",
    agent_field="cli_skills",
    harness_capability="cli_skills",
    host_written=True,
    runs_code=False,
    list_items=_list_skills,
))
register(CapabilityKind(
    id="plugin",
    agent_field="cli_plugins",
    harness_capability="cli_plugins",
    host_written=False,
    runs_code=True,
    list_items=_list_plugins,
))
register(CapabilityKind(
    id="mcp",
    agent_field="mcp_servers",
    harness_capability="mcp_servers",
    host_written=False,
    runs_code=True,
    list_items=_list_mcp_servers,
))
