"""TOOLS.md names the web search: `mc search` for every agent; the
MC_SEARCH_URL hint only for docker agents (web-search module).

Host agents run on the operator's machine: their environment has no
MC_SEARCH_URL (only rendered docker services get it), so the hint would
point them at an empty variable.
"""
from app.services.tools_md_builder import generate_tools_md


def _md(**kw):
    return generate_tools_md(name="A", emoji="x", raw_token="t", board_id=None, **kw)


def _line(md: str) -> str:
    lines = [ln for ln in md.splitlines() if ln.startswith("Web search:")]
    assert len(lines) == 1, md
    return lines[0]


def test_tools_md_has_one_web_search_line_for_every_agent():
    for runtime in ("docker", "host"):
        for scopes in (None, ["tasks:read"], ["heartbeat"]):
            assert "`mc search <query>`" in _line(_md(scopes=scopes, runtime=runtime))


def test_mc_search_url_hint_only_for_docker_agents():
    assert "MC_SEARCH_URL" in _line(_md(runtime="docker"))
    assert "MC_SEARCH_URL" not in _md(runtime="host")


def test_tools_md_web_search_line_holds_no_address():
    for runtime in ("docker", "host"):
        line = _line(_md(runtime=runtime))
        assert "http" not in line and "searxng:8080" not in line
