"""TOOLS.md names the web search: `mc search` and MC_SEARCH_URL (web-search module)."""
from app.services.tools_md_builder import generate_tools_md


def _md(**kw):
    return generate_tools_md(name="A", emoji="x", raw_token="t", board_id=None, **kw)


def test_tools_md_has_one_web_search_line_for_every_agent():
    for scopes in (None, ["tasks:read"], ["heartbeat"]):
        md = _md(scopes=scopes)
        lines = [ln for ln in md.splitlines() if ln.startswith("Web search:")]
        assert len(lines) == 1, md
        assert "`mc search <query>`" in lines[0]
        assert "MC_SEARCH_URL" in lines[0]


def test_tools_md_web_search_line_holds_no_address():
    line = next(ln for ln in _md().splitlines() if ln.startswith("Web search:"))
    assert "http" not in line and "searxng:8080" not in line
