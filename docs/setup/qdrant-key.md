# The search database key — operator runbook

`qdrant` holds the knowledge index (vault notes and the three memory layers).
It used to have no key and stood on the network every agent container is on, so
any agent could read, change or delete the whole index. Now:

- it asks for a key (`QDRANT_API_KEY` in `.env`, passed to it as
  `QDRANT__SERVICE__API_KEY`), and
- it stands on its own network `qdrant-net` with `backend` and `mc-worker` only.
  The network has no way out, so it publishes no port. An agent container cannot
  even open a connection (no name, no address). The key is the second lock.

Who uses the database: `backend` and `mc-worker` (`backend/app/services/qdrant_service.py`,
`vault_embeddings.py`, `vault_cascade.py`, `vault_wikilink_backfill.py`,
`vault_similarity_edges.py`). They build their client in one place,
`make_qdrant_client`, which sends the key. Two manual tools do the same:
`scripts/vault-cleanup-orchestrate.py` and `tools/qdrant-latency-probe.py`. The
voice worker, the agents, Caddy and the frontend never talk to it.

## What happens when the key is missing

`docker compose up` stops before it changes anything:
`QDRANT_API_KEY is missing in .env - run ./setup.sh`. Not silently open, not
silently locked. `./setup.sh` (and the update engine, which runs it) appends a
new key to an `.env` that has none or an empty one; an existing key is never
replaced. The data volume `mc_qdrant_data` is not touched by any of this.

## The switch (existing installation)

Run from the checkout the stack runs from, project `mission-control`.

1. Optional safety copy of the index (it can also be rebuilt from the vault):
   `docker run --rm -v mission-control_mc_qdrant_data:/d:ro -v "$HOME/mc-backups":/b alpine tar czf /b/qdrant-before-key.tgz -C /d .`
2. Get the new code and the key: `git pull` (or the normal update), then `./setup.sh`.
   It prints `backfilled QDRANT_API_KEY`. Check: `grep -c '^QDRANT_API_KEY=.' .env` prints `1` or more.
3. Recreate in this order, with no agents mid-task. `-p mission-control` always:
   `docker compose -p mission-control up -d --no-deps backend mc-worker`, wait until
   `docker compose -p mission-control ps backend` says `healthy`, then
   `docker compose -p mission-control up -d --no-deps qdrant`.
   The users go first: they stand on both networks, and the old open database does
   not mind a key. The other way round they could not find it for a while, and a
   memory written in that time would be missing from the search.
4. Prove it (below).

## Proof

- The backend finds things. This lists the collections with the key it was given:
  ```
  docker compose -p mission-control exec -T -u mcuser backend python -c "
  import asyncio
  from app.config import Settings
  from app.services.qdrant_service import make_qdrant_client
  async def m():
      print([c.name for c in (await make_qdrant_client(Settings()).get_collections()).collections])
  asyncio.run(m())"
  ```
  It prints `memory_semantic`, `memory_agent`, `memory_episodic` (and `memory_vault`).
  Then run a search on the Memory page: it returns hits.
- Without the key it is refused: from the backend container,
  `docker compose -p mission-control exec -T -u mcuser backend python -c "import urllib.request as u; print(u.urlopen('http://qdrant:6333/collections').status)"`
  fails with `HTTP Error 401`.
- An agent gets no connection at all: from any agent container,
  `docker exec <agent-container> getent hosts qdrant` prints nothing, and
  `docker exec <agent-container> curl -sS --max-time 5 http://qdrant:6333/collections`
  ends with `Could not resolve host`.
- Nobody else is on the network: `docker network inspect mission-control_qdrant-net --format '{{range .Containers}}{{.Name}} {{end}}'`
  lists `qdrant`, `backend` and `mc-worker` only.
- A wrong key says so, without showing a key: the log line is
  `Qdrant refused the key (HTTP 401): QDRANT_API_KEY in .env does not match ...`.

## Looking into the index by hand

Nothing is published, so go through the backend container, which has the key:
`docker compose -p mission-control exec -T -u mcuser backend python - < tools/qdrant-latency-probe.py`.

## The way back

1. Put the previous `docker-compose.yml` back (`git checkout <old-commit> -- docker-compose.yml`).
2. `docker compose -p mission-control up -d --no-deps qdrant backend mc-worker`.
   The old file has no key and no `qdrant-net`; qdrant starts open on the default network again.
3. Leave the `QDRANT_API_KEY=` line in `.env`; the old file ignores it.

The volume is never removed, so no step loses data. Rotating the key: replace the
value in `.env`, then repeat step 3 of the switch; searches find nothing until both
sides have the new value, so do it while nobody writes memories.
