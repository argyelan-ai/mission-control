"""Every docker agent gets MC_SEARCH_URL (web-search module).

The value follows the backend's SEARCH_URL from .env (default: MC's own
SearXNG on the compose network), so the operator changes the engine in one
place. New service blocks carry it, existing ones get it on re-render.
"""
from app.services import compose_renderer as cr

# `-` not `:-`: an empty SEARCH_URL (search off) stays empty in the agent too.
ENTRY = "      - MC_SEARCH_URL=${SEARCH_URL-http://searxng:8080}"


def test_new_agent_block_carries_mc_search_url():
    block = cr._build_new_agent_block("probe", None, False)
    assert ENTRY in block.splitlines()


def test_existing_service_gets_mc_search_url_once():
    body = [
        "    image: x",
        "    environment:",
        "      - AGENT_NAME=probe",
        "    volumes:",
        "      - a:/b",
    ]
    out = cr._ensure_search_url(body)
    assert out.count(ENTRY) == 1
    env_at = out.index("    environment:")
    assert out.index(ENTRY) == env_at + 2  # inside the environment block
    assert cr._ensure_search_url(out) == out  # idempotent


def test_a_deliberate_override_is_kept():
    body = ["    environment:", "      - MC_SEARCH_URL=http://other:1"]
    assert cr._ensure_search_url(body) == body


def test_service_without_environment_gets_one():
    out = cr._ensure_search_url(["    image: x"])
    assert out[-2:] == ["    environment:", ENTRY]


def test_rewrite_adds_mc_search_url_to_an_existing_agent_service():
    content = (
        "services:\n"
        "  mc-agent-probe:\n"
        "    <<: *claude-agent-base\n"
        "    container_name: mc-agent-probe\n"
        "    environment:\n"
        "      - AGENT_NAME=probe\n"
    )
    out = cr._rewrite_compose(content, {})
    assert out.splitlines().count(ENTRY) == 1
    assert cr._rewrite_compose(out, {}) == out  # idempotent
