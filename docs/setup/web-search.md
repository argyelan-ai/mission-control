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
- **Settings:** `docker/searxng/settings.yml` (JSON format on, not a public
  instance). Mounted read-only. SearXNG's own limiter is off: it would only
  see MC's backend. MC limits the rate itself (see "Rate limit" below).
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

Give the engine's base address. A pasted `.../search` at the end is fine too;
MC removes it and adds `/search` itself.

Then recreate the backend (`docker compose up -d backend`) so it reads the
new value. The engine must have the JSON format enabled (`search.formats`
contains `json` in its `settings.yml`), otherwise MC reports "refused the
JSON format".

Docker agents get `MC_SEARCH_URL` (same address) the next time their compose
file is rendered; `mc search` itself does not need it.

## Turn it off

Set `SEARCH_URL=` (empty) in `.env` and recreate the backend. Search then
answers "not set up". Removing the line instead brings back the default (MC's
own engine).

## Rate limit

A looping agent must not get your IP blocked by the public engines. MC
allows `SEARCH_RATE_PER_MIN` searches per minute per caller (one agent or
one user, default 20) and `SEARCH_RATE_GLOBAL_PER_MIN` for all callers
together (default 60). Above that MC answers `429` with a `Retry-After`
header; the `mc` CLI does not retry a 429. `0` turns a limit off. Change
the values in `.env` and recreate the backend.

## Rollout: agent containers are recreated

The first compose render after this change adds one env line
(`MC_SEARCH_URL`) to every agent service. Any later un-targeted
`docker compose ... up -d` then sees a changed config and recreates every
agent container. Plan that step: render, then recreate the agents one by one
and check each one comes back (login token present, no trust dialog
waiting) — do not let an unrelated `up -d` do it silently.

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
| `503` "not set up" | `SEARCH_URL` is set to empty (search off) |
| `429` "Too many web searches" / "busy" | rate limit reached; wait `Retry-After` seconds |
| `503` "not reachable" | engine not running, or wrong address |
| `504` "did not answer in time" | engine slow; `SEARCH_TIMEOUT_S` (default 10) |
| `502` "refused the JSON format" | enable `json` in the engine's settings |

## The skill

`skills/web-search/SKILL.md` is a bundled text-only skill. `setup.sh` copies
it into the skills library (`~/.mc/skills/`) on install and update. Assign it
to an agent in Settings -> Skills. It tells agents to cite every source and
never to put private data in a query.

The library remembers what was copied (`~/.mc/skills/.bundled-skills.txt`):

- a copy you never changed follows newer bundled versions on update;
- a copy you edited is never overwritten;
- a copy you deleted is not added again. To get it back, delete its line
  in `.bundled-skills.txt` and run `bash scripts/seed-bundled-skills.sh`.

## Privacy

- The query leaves your machine and goes to public search engines through
  SearXNG. The skill tells agents not to search for private data.
- MC logs neither the query nor the engine address: the backend drops the
  httpx request line of the engine call, redacts the `q=` value in the
  access log (`backend/app/log_redaction.py`), and errors never name the
  engine address.
- Titles, urls and snippets lose all control characters, so a hostile page
  cannot send terminal escape sequences to an agent.

Code: `backend/app/routers/search.py`, `scripts/mc-cli/mc_cli/commands.py`
(`search`), `scripts/mc-mcp.py` (`web_search`). Tests:
`backend/tests/test_search_proxy.py`, `backend/tests/test_compose_searxng_profile.py`,
`scripts/mc-cli/tests/test_search_verb.py`, `backend/tests/test_mc_mcp_web_search.py`.
