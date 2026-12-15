"""The sealed MC tool catalog: which mc-mcp tools a sealed place may call.

One JSON file per profile under ``tool_catalogs/`` (reviewed data, like the
profile itself). Each tool lists the exact upstream routes it calls in agent
mode, written as the profile writes them (``"GET /api/v1/agent/me"``). The
parity test (``tests/test_sealed_tool_catalog_parity.py``) runs every tool of
``scripts/mc-mcp.py`` against a recording stub and holds three things
together: every call a tool makes is allowed by the profile, every call is
declared here, and every MC rule of the profile is used by a tool or by a
listed probe or harness route. A tool that would need a write or a route
that hands out credential material is not in the catalog; ``excluded`` says
why.

``harness_routes`` (ADR-110 PR 5) are the calls the sealed place's own
harness side makes — the heartbeat of its bridge and the own-chat routes of
the omp chat daemon — never a tool. They are the only MC writes a sealed
container makes; each write names the body rule that rebuilds its body
(ADR-110 §5: "a write route a sealed container calls itself also needs a
profile line with a body rule").

The tool gate itself belongs to the right-hand build (ADR-110). It takes its
allow list from ``sealed_tool_names()``, never from a second list. mc-mcp
reads the same file (``load_catalog_tools`` in ``scripts/mc-mcp.py``): a
sealed place is offered exactly these tools (ADR-110 PR 4); the gate stays
as the second wall.

omp's naming rule (measured on omp 18.14.2, S1r 2026-12-15): an MCP tool is
offered as ``mcp__<server>_<tool>``, and a tool name that starts with
``<server>_`` loses that prefix first. Server ``mc``: ``mc_tasks`` becomes
``mcp__mc_tasks`` (not ``mcp__mc_mc_tasks``), ``ext_status`` becomes
``mcp__mc_ext_status``. Two tools can therefore end up with one name
(``mc_tasks`` and ``tasks``); the helper refuses such a catalog.
"""
from __future__ import annotations

import json
import re
from dataclasses import dataclass
from pathlib import Path

from app.egress_proxy.profile import PROFILE_ID_RE
from app.egress_proxy.strict_json import StrictJsonError, loads_strict

TOOL_CATALOGS_DIR = Path(__file__).resolve().parent / "tool_catalogs"

TOOL_NAME_RE = re.compile(r"[a-z][a-z0-9_]{0,63}")
SERVER_NAME_RE = re.compile(r"[a-z][a-z0-9]{0,31}")
ROUTE_RE = re.compile(r"GET /[A-Za-z0-9_{}/-]{0,255}")
HARNESS_ROUTE_RE = re.compile(r"(?:GET|POST|PUT) /[A-Za-z0-9_{}/-]{0,255}")
HARNESS_CALLERS = frozenset({"bridge", "chat_daemon"})


class ToolCatalogError(ValueError):
    """A catalog that cannot be loaded. The message is fixed text."""


@dataclass(frozen=True)
class SealedTool:
    name: str
    routes: tuple[str, ...]  # "GET <profile path>", upstream ``mc``


@dataclass(frozen=True)
class HarnessRoute:
    route: str  # "<METHOD> <profile path>", upstream ``mc``
    body: str | None  # the body rule of a write, None for a GET
    caller: str  # "bridge" | "chat_daemon"


@dataclass(frozen=True)
class ToolCatalog:
    profile: str
    mcp_server: str
    tools: tuple[SealedTool, ...]
    probe_routes: tuple[str, ...]
    excluded: dict[str, str]  # tool name -> reason
    harness_routes: tuple["HarnessRoute", ...] = ()

    def tool_names(self) -> tuple[str, ...]:
        return tuple(t.name for t in self.tools)


def omp_tool_name(server: str, tool: str) -> str:
    """The name omp 18.x offers an MCP tool under (see the module text)."""
    if not SERVER_NAME_RE.fullmatch(server) or not TOOL_NAME_RE.fullmatch(tool):
        raise ToolCatalogError("server or tool name is invalid")
    prefix = f"{server}_"
    short = tool[len(prefix):] if tool.startswith(prefix) and len(tool) > len(prefix) else tool
    return f"mcp__{server}_{short}"


def _routes(value: object) -> tuple[str, ...]:
    if not isinstance(value, list) or not value:
        raise ToolCatalogError("routes must be a non-empty list")
    out = []
    for route in value:
        if not isinstance(route, str) or not ROUTE_RE.fullmatch(route):
            raise ToolCatalogError("a route must be a GET with an absolute path")
        out.append(route)
    if len(set(out)) != len(out):
        raise ToolCatalogError("a route is listed twice")
    return tuple(out)


def load_tool_catalog(profile_id: str = "sealed.reader") -> ToolCatalog:
    if not isinstance(profile_id, str) or not PROFILE_ID_RE.fullmatch(profile_id):
        raise ToolCatalogError("profile id is invalid")
    path = TOOL_CATALOGS_DIR / f"{profile_id}.json"
    if not path.is_file():
        raise ToolCatalogError("tool catalog is unknown")
    try:
        doc = loads_strict(path.read_bytes())
    except StrictJsonError:
        raise ToolCatalogError("tool catalog is not strict JSON") from None
    if not isinstance(doc, dict) or set(doc) != {"comment", "profile", "mcp_server", "tools", "probe_routes",
                                             "harness_routes", "excluded"}:
        raise ToolCatalogError("tool catalog has missing or unknown keys")
    if doc["profile"] != profile_id:
        raise ToolCatalogError("tool catalog names another profile")
    server = doc["mcp_server"]
    if not isinstance(server, str) or not SERVER_NAME_RE.fullmatch(server):
        raise ToolCatalogError("mcp server name is invalid")
    tools = []
    for entry in doc["tools"]:
        if not isinstance(entry, dict) or set(entry) != {"name", "routes"}:
            raise ToolCatalogError("tool entry has missing or unknown keys")
        if not isinstance(entry["name"], str) or not TOOL_NAME_RE.fullmatch(entry["name"]):
            raise ToolCatalogError("tool name is invalid")
        tools.append(SealedTool(name=entry["name"], routes=_routes(entry["routes"])))
    probes = []
    for entry in doc["probe_routes"]:
        if not isinstance(entry, dict) or set(entry) != {"route", "reason"} or not isinstance(entry["reason"], str):
            raise ToolCatalogError("probe entry has missing or unknown keys")
        probes.extend(_routes([entry["route"]]))
    harness: list[HarnessRoute] = []
    for entry in doc["harness_routes"]:
        if (not isinstance(entry, dict) or not {"route", "caller", "reason"} <= set(entry)
                or not set(entry) <= {"route", "body", "caller", "reason"}
                or not isinstance(entry["reason"], str) or not entry["reason"].strip()
                or entry["caller"] not in HARNESS_CALLERS):
            raise ToolCatalogError("harness route entry has missing or unknown keys")
        route = entry["route"]
        if not isinstance(route, str) or not HARNESS_ROUTE_RE.fullmatch(route):
            raise ToolCatalogError("a harness route must be a GET, POST or PUT with an absolute path")
        body = entry.get("body")
        if route.startswith("GET ") and body is not None:
            raise ToolCatalogError("a GET harness route has no body rule")
        if not route.startswith("GET ") and (not isinstance(body, str) or not body):
            raise ToolCatalogError("a write harness route needs a body rule")
        harness.append(HarnessRoute(route=route, body=body, caller=entry["caller"]))
    if len({h.route for h in harness}) != len(harness):
        raise ToolCatalogError("a harness route is listed twice")
    excluded: dict[str, str] = {}
    for entry in doc["excluded"]:
        if (not isinstance(entry, dict) or set(entry) != {"name", "reason"}
                or not isinstance(entry["name"], str) or not TOOL_NAME_RE.fullmatch(entry["name"])
                or not isinstance(entry["reason"], str) or not entry["reason"].strip()):
            raise ToolCatalogError("excluded entry needs a tool name and a reason")
        excluded[entry["name"]] = entry["reason"]
    names = [t.name for t in tools]
    if len(set(names)) != len(names) or set(names) & set(excluded):
        raise ToolCatalogError("a tool is listed twice or both allowed and excluded")
    omp_names = [omp_tool_name(server, n) for n in names]
    if len(set(omp_names)) != len(omp_names):
        raise ToolCatalogError("two tools share one omp tool name")
    return ToolCatalog(profile=profile_id, mcp_server=server, tools=tuple(tools),
                       probe_routes=tuple(probes), excluded=excluded, harness_routes=tuple(harness))


def sealed_tool_names(profile_id: str = "sealed.reader") -> frozenset[str]:
    """The omp tool names a sealed place's tool gate allows (ADR-110 uses
    this, never a hand-written list)."""
    catalog = load_tool_catalog(profile_id)
    return frozenset(omp_tool_name(catalog.mcp_server, n) for n in catalog.tool_names())


def gate_names_document(profile_id: str = "sealed.reader") -> dict:
    """The allow list of the sealed omp place's tool gate
    (``docker/mc-sealed/omp/gate-names.json``, ADR-110 PR 5): the exact omp
    names of the catalog's tools, and of its excluded tools for the gate's
    self-test. Regenerate with ``python -m app.egress_proxy.tool_catalog
    gate-names``; a test holds the committed file equal to this."""
    catalog = load_tool_catalog(profile_id)
    return {
        "comment": ("Generated by `python -m app.egress_proxy.tool_catalog gate-names` from the tool "
                    "catalog (sealed_tool_names). Do not edit; a test holds it equal."),
        "profile": profile_id,
        "allow": sorted(sealed_tool_names(profile_id)),
        "excluded": sorted(omp_tool_name(catalog.mcp_server, n) for n in catalog.excluded),
    }


if __name__ == "__main__":  # pragma: no cover - a maintenance command
    import sys

    if sys.argv[1:] != ["gate-names"]:
        sys.exit("usage: python -m app.egress_proxy.tool_catalog gate-names")
    print(json.dumps(gate_names_document(), indent=1))
