"""ADR-115 PR 2 — the Jarvis read catalog holds together.

``egress_proxy/tool_catalogs/voice.jarvis.json`` is the one list of what a
Jarvis call may read. This file pins:

- its tools, the OpenAI schemas, the in-process runners and the browser's
  tool names (``frontend-v2/.../tools.ts``) are the same set;
- every route a tool names is a GET the sealed reader may call (its MC rules
  in ``profiles/sealed.reader.json``) or one of the three chat read routes
  (``routers/agent_chats.py``) — Jarvis reads nothing a sealed place could
  not, plus chat text behind its own switch;
- every area and switch is one the settings know; chat tools sit behind the
  chat-text switch.
"""
from __future__ import annotations

import json
import re
from pathlib import Path

from app.routers import agent_chats
from app.services import jarvis_switches, voice_jarvis_tools

REPO = Path(__file__).resolve().parents[2]
PROFILE = REPO / "backend" / "app" / "egress_proxy" / "profiles" / "sealed.reader.json"
TOOLS_TS = REPO / "frontend-v2" / "src" / "components" / "voice" / "live" / "tools.ts"


def _sealed_get_routes() -> set[str]:
    rules = json.loads(PROFILE.read_text())["upstreams"]["mc"]["rules"]
    return {f"GET {r['path']}" for r in rules if r["method"] == "GET" and r["path"].startswith("/api/")}


def _chat_read_routes() -> set[str]:
    out = set()
    for route in agent_chats.router.routes:
        if "GET" in getattr(route, "methods", set()):
            out.add(f"GET {route.path}")
    return out


def _frontend_names() -> list[str]:
    m = re.search(r"JARVIS_TOOL_NAMES\s*=\s*\[([^\]]*)\]", TOOLS_TS.read_text())
    assert m, "tools.ts must export JARVIS_TOOL_NAMES"
    return re.findall(r'"([a-z_]+)"', m.group(1))


def test_catalog_schemas_runners_and_browser_agree():
    names = set(voice_jarvis_tools.tool_names())
    assert names == set(voice_jarvis_tools.SCHEMAS)
    assert names == voice_jarvis_tools.runner_names()
    assert names == set(_frontend_names())


def test_chat_read_routes_are_the_three():
    assert _chat_read_routes() == {
        "GET /api/v1/agent/chats",
        "GET /api/v1/agent/chats/search",
        "GET /api/v1/agent/chats/{chat_id}/messages",
    }


def test_every_route_is_a_sealed_read_or_a_chat_read():
    allowed = _sealed_get_routes() | _chat_read_routes()
    for tool in voice_jarvis_tools.load_catalog():
        assert tool.routes, tool.name
        for route in tool.routes:
            assert route in allowed, (tool.name, route)


def test_areas_and_switches_are_known_and_chat_text_is_gated():
    for tool in voice_jarvis_tools.load_catalog():
        assert tool.area in jarvis_switches.AREAS
        reads_chat_text = any("/agent/chats" in r for r in tool.routes)
        assert (tool.switch == jarvis_switches.CHAT_TEXT) == reads_chat_text, tool.name


def test_no_tool_touches_settings_or_writes():
    """Jarvis can never widen its own switches (ADR-115 §3): nothing in the
    catalog writes, and nothing names a settings route."""
    for tool in voice_jarvis_tools.load_catalog():
        for route in tool.routes:
            assert route.startswith("GET "), route
            assert "settings" not in route and "jarvis" not in route, route
