# ADR-047: Docker socket access only through a filtering proxy

**Status:** Accepted (2026-07-02)

_Translated from German 2026-12; content unchanged._

## Context

The runtime switch (ADR-027/028) needs Docker API access from the
backend container: `docker compose up --force-recreate` for
cross-image switches, `docker exec tmux respawn-window` for
same-image switches, `docker inspect/restart` for health/env refresh.

Until now, `/var/run/docker.sock` was mounted rw into the backend container
for this (+ `group_add: "0"`). That is the best-known Docker
security trap: the socket is unfiltered root-equivalent on the
host — any RCE in the backend (FastAPI, ~50 routers) becomes a
host takeover (privileged container, host FS mount, arbitrary
images). For an open-source project that strangers run on their machines,
this is the first legitimate point of criticism.

## Decision

New compose service **`docker-socket-proxy`**
(`tecnativa/docker-socket-proxy`, HAProxy-based API filter):

- Only the proxy mounts the socket (read-only at file level).
- Whitelist of exactly the API families MC uses: `CONTAINERS`,
  `IMAGES`, `NETWORKS`, `VOLUMES`, `EXEC`, `INFO`, `POST` (+
  `ALLOW_START/STOP/RESTARTS`). `BUILD`, `SWARM`, `SYSTEM` etc.
  stay blocked — image builds run on the host by design
  (`scripts/build-agent-images.sh`).
- No `ports:` entry — the proxy is reachable only in the internal compose network.
  **Corrected 2026-12-24:** that network is also the agents' network, so every
  agent container could reach the proxy, which asks for no sign-in. It now stands
  on its own network `docker-control` with `backend` and `mc-worker` only.
- Backend: socket mount + `group_add: "0"` removed,
  `DOCKER_HOST=tcp://docker-socket-proxy:2375` set. The docker CLI and
  compose CLI respect `DOCKER_HOST`; all subprocesses inherit
  `os.environ` (the only custom-env call site,
  `docker_agent_sync.py`, copies `os.environ`).

## Consequences

- Backend RCE ≠ host root any more. An attacker can still control MC containers
  (container lifecycle remains powerful — see SECURITY.md),
  but can no longer break out via `/containers/create` with host mounts + privileged
  — or can they? Yes, they can — **limitation stated honestly:** `POST` +
  `CONTAINERS` allows container create with arbitrary binds. The
  proxy reduces the attack surface (no build/swarm/system, no
  raw socket), but is not a complete privilege boundary.
  Complete isolation would need a dedicated broker with
  request body validation — deliberately postponed (effort vs. benefit,
  threat model is "trusted network").
- One additional (tiny, ~10 MB) always-on service.
- Fresh-boot E2E in CI boots the proxy too (depends_on backend).

## Verification

Live proof 2026-07-02: cross-image runtime switch (Sparky omp ↔
qwen-general, `compose up --force-recreate` through the proxy) plus
same-image respawn and sessions terminal (`docker exec`) — all paths
work with `DOCKER_HOST` via the proxy.
