# Web search for agents (SearXNG)

Agents search the web with `mc search <words>` or the MCP tool `web_search`.
MC's backend forwards the query to a [SearXNG](https://docs.searxng.org)
engine and returns a short list: title, url, snippet. Agents need no network
route to the engine, no API key and no browser.

```
agent ── mc search / web_search ──> MC backend  GET /api/v1/search
                                        │  (SEARCH_URL)
                                        ▼
                                     SearXNG  ──> public search engines
```

Nothing foreign is loaded into MC at runtime: SearXNG is a separate,
pinned container (or an engine you already run), and the skill that tells
agents how to search is plain text.

## Option A: MC's own engine

```bash
docker compose --profile search up -d searxng
```

That's all. `SEARCH_URL` defaults to `http://searxng:8080`, the engine's
address on MC's compose network.

- **Image:** pinned tag + digest in `docker-compose.yml`. Bump it on purpose.
- **Settings:** `docker/searxng/settings.yml` (JSON format on, limiter off,
  not a public instance). Mounted read-only.
- **Network:** no host port. Only containers on MC's compose network reach
  it. It needs outbound internet to ask the public engines.
- **Secret:** `SEARXNG_SECRET` in `.env`, or a random one per start (MC only
  uses the JSON API, so nothing depends on it staying the same).
- **Wikipedia / Wikidata:** these engines need a contact URL by their usage
  policy. Set `SEARXNG_CONTACT_URL` in `.env` to enable them; without it they
  stay off and the other engines answer.

Stop it with `docker compose stop searxng`; search then answers "not
reachable" until it runs again.

## Option B: a SearXNG you already run

Set its address in `.env` and leave the profile off:

```bash
SEARCH_URL=http://<your-searxng-host>:<port>
```

Then recreate the backend (`docker compose up -d backend`) so it reads the
new value. The engine must have the JSON format enabled (`search.formats`
contains `json` in its `settings.yml`), otherwise MC reports "refused the
JSON format".

Docker agents are recreated with `MC_SEARCH_URL` set to the same address
the next time their compose file is rendered; `mc search` itself does not
need it.

## Check it

```bash
# as the operator (admin JWT) or with an agent token
curl -s -H "Authorization: Bearer $TOKEN" "http://localhost/api/v1/search?q=DGX+Spark&n=3"

# inside an agent container
mc search "DGX Spark" --n 3
```

| Answer | Meaning |
|---|---|
| `200` with `results` | works |
| `503` "not set up" | `SEARCH_URL` is empty |
| `503` "not reachable" | engine not running, or wrong address |
| `504` "did not answer in time" | engine slow; `SEARCH_TIMEOUT_S` (default 10) |
| `502` "refused the JSON format" | enable `json` in the engine's settings |

## The skill

`skills/web-search/SKILL.md` is a bundled text-only skill. `setup.sh` copies
it into the skills library (`~/.mc/skills/`) on install and update, never
over an existing copy. Assign it to an agent in Settings -> Skills. It tells
agents to cite every source and never to put private data in a query.

## Privacy

- The query leaves your machine and goes to public search engines through
  SearXNG. The skill tells agents not to search for private data.
- MC logs neither the query nor the engine address: the `q=` value is
  redacted in the backend logs (`backend/app/log_redaction.py`), and errors
  never name the engine address.

Code: `backend/app/routers/search.py`, `scripts/mc-cli/mc_cli/commands.py`
(`search`), `scripts/mc-mcp.py` (`web_search`). Tests:
`backend/tests/test_search_proxy.py`, `backend/tests/test_compose_searxng_profile.py`,
`scripts/mc-cli/tests/test_search_verb.py`, `backend/tests/test_mc_mcp_web_search.py`.
