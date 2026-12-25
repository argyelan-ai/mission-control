# ADR-121 — A place per chat

**Status:** Proposed (2026-12-25). The operator decided the behaviour (D1–D4 below). One question is still open: whether a package's setup script may run as root inside the chat's own place (§9). The status becomes Accepted when that is answered. · Decides the gate of ADR-117 §12.3 · builds on ADR-114 (the egress guard), ADR-119 §2 (one function knows the place), ADR-094 decision 7 (every changing Docker call goes through the gateway) · names a boundary with ADR-111 F2 (§9) and with ADR-114's rejected alternatives (§4)
**Date:** 2026-12-25
**Scope:** Architecture/Direction · Security · Infra/Runtime · Docker · Backend/DB · Backend/Services · Frontend/Chat

> **Marks.** **[O]** decided by the operator · **[T]** a technical choice of
> this ADR · **[A]** an assumption, to be proven in the step named ·
> **Measured** = measured by hand on 2026-12-25 in throwaway containers and
> networks with their own label, removed afterwards; nothing of the live stack
> was changed on purpose (one probe briefly cut the stack off, see Context).

## Context

ADR-117 §12 decided that **every chat gets its own isolated place [O]**, and
left one gate open (§12.3): does a place per chat start fast enough, and do
enough of them fit in memory?

Today (checked in the code):

- A chat runs in its agent's container, named from the agent's slug
  (`backend/app/services/acp_chat_transport.py`, `mc-agent-<slug>` or
  `mc-sealed-<slug>`). All chats of one agent share its folder, token and
  network.
- An agent container gets its tokens from `/api/v1/internal/bootstrap`. The
  route checks one shared secret and then answers for **any agent name** it
  is given, with that agent's token and the one GitHub key
  (`backend/app/routers/internal.py`). The secret comes from the shared
  environment file every agent container loads
  (`docker/docker-compose.agents.example.yml`, `env_file`).
- The database and Redis sit on the compose default network
  (`docker-compose.yml`: no `networks:` key on `db` and `redis`), together
  with the backend and every agent container.
- The egress guard of ADR-114 exists (`backend/app/egress_proxy/`). It listens
  only on Unix sockets (`server.py`), refuses `CONNECT`
  (`request_hygiene.py`) and reads its bindings only at start
  (`backend/app/services/sealed_workloads.py`).

Measured for this ADR:

| Probe | Result |
|---|---|
| One place from today's omp image, 1 GiB / 1 CPU limit, local model | ready for a message in 2.8–3.8 s (once 7.4 s); idle 202–236 MiB; working at most 240 MiB; four working together at most 939 MiB |
| Pause | memory stays taken (235 MiB); ready again in 0.2 s; a paused place with an open model stream loses nothing |
| Stop / start | stop 10.2 s (clean exit); start → ready 3.8 s; the conversation goes on from the folders |
| Writable layer | 113 MB per place, 108 MB of it omp unpacking its parts on first start |
| Docker's own address pools | beside 7 existing networks, 23 more could be made. The 9th got `192.168.0.0/20`, which covers the home network: while it existed, **no container** reached the local model or the NAS — the live stack included (about two minutes; removed at once) |
| Fixed small networks from `10.250.0.0/16` | 40 networks of `/28` made in 0.8 s; the local model stayed reachable |
| Internal network + one door with `HTTPS_PROXY` | curl, git over https, pip, npm, Python, Chromium and omp itself work; Node `fetch` only with `NODE_USE_ENV_PROXY=1`; git over ssh does not (not tried); no name resolves inside |
| Door gone in the middle of an answer | curl reported success after 20 of 100 parts. omp 18.14.2 instead marks a stream without `finish_reason` as an error and asks the model to continue where it stopped |
| Non-root agent user with five capabilities on the container | the agent has none (`CapEff 0`) and cannot use `apt`; MC with `docker exec -u 0` installs `jq` in 2 s |
| A long-lived `docker exec -i` channel | 200 rounds of 120 KB: median 0.7 ms (a fresh `exec` per round: 43 ms) |

And one fact from ADR-114 that this design must face: **an internal Docker
network is not closed.** The Docker Desktop VM answers on the gateway address
of every network it creates (two RPC ports were found by a full port scan,
not by a list of targets). The probes above listed targets; they did not
scan.

## Decision

### 1. One place per new chat [O]

1. **D1.** Every **new** chat gets its own place: one container from one
   template, its own network, its own folders, its own token. It starts by
   itself, sleeps after about 10 minutes of quiet, and is off after about two
   hours — **never while something runs or somebody watches.** Files and the
   chat stay. The chat shows "Starting its computer …" while it starts.
2. **[T]** New table `places` (id, chat, state, subnet, created, last used,
   GitHub switch) and `chats.place_id`. Behind the setting `places_per_chat`,
   default off. `chat_place.place_of` stays the one function that turns a chat
   into its place (ADR-117 §12); `chat_attachment_shelf.shelf_of` changes only
   inside (ADR-119 §2).
3. **[T]** Every changing Docker call (create, start, pause, unpause, network
   create and remove) goes through `docker_gateway.py` (ADR-094 decision 7),
   so a self-update drain also holds places back. The test
   `backend/tests/test_docker_gateway_lint.py` already enforces this.

### 2. The life of a place, and one lock [T]

```
 new chat ──first message──► starting ──ready──► on ◄──message── paused
                                │                 │  ~10 min quiet  ▲
                            2 failures            └──────────────────┘
                                ▼                 │ ~2 h quiet
                     "Computer does not start"    ▼
                                                 off  (container and network gone,
                                                       folders and chat stay)
```

- **One lock per place.** Sending, the quiet clock, turning off, installing
  and deleting all take it. Before pausing or turning off, the manager checks
  again under the lock: no turn running, queue empty, no open request, nobody
  watching. Sending takes the lock and wakes the place first (unpause, then
  wait until it answers). So no `docker exec` ever hits a paused place
  (today that gives "unreachable", HTTP 502:
  `acp_chat_transport.py`, `routers/agent_chat.py`). **[A]** A Postgres
  advisory lock on the place id — proven in step P5.
- **D3. When all places are busy [O],** a chat waits and starts by itself
  when one is free. It says so: "Waiting for a free computer — N chats are
  working." The number is computed from memory, never a silent shared place.
  **[A]** First value: 6 working places without a desktop, from about
  5.5 GiB for places (Docker has 9.7 GiB; the live stack used 2.65 GiB;
  1.5 GiB kept free for builds). If memory is full, the place that has
  slept longest goes off.
- **An open turn after a crash has one writer:** the adapter inside the
  place. Its next start closes the open turn as `interrupted` (ADR-117 §2.3;
  the daemon does this at start, `docker/omp-bridge/acp_chat.py`,
  `close_left_open`). Because places have `restart: no`, the manager makes
  that start happen: when a place dies with an open turn, it starts it once,
  waits for `turn_ended`, and turns it off again. After two failed starts the
  chat shows "Computer does not start"; the turn closes at the next good
  start. MC never writes the journal and never closes a turn in the
  database itself.

### 3. What the operator sees [O]

**D2.** The chat menu gets **Files** and **Computer**. Computer shows the
state ("On — sleeps by itself when it is quiet"), the switch **GitHub
access**, and **Turn off now** ("files and chat stay"). Files is the folder
`/workspace/files` of the place; it outlives the place and is where result
cards point.

### 4. Network: one small internal network per place [T]

- Each place gets an `internal` Docker network of its own, a `/28` from
  **`10.250.0.0/16`** (4 096 possible), stored in `places.subnet`. It is made
  at start and removed at off and at delete; a pause keeps it. IPv6 stays
  off.
- **Every network the manager creates names its subnet.** A test fails on a
  `network create` without `--subnet` from this range, and on a range that
  overlaps `192.168.0.0/16`, `172.16.0.0/12` or `100.64.0.0/10`.
- **Before each create** the manager reads the subnets of all Docker networks
  and a small file the start script writes on the host (the host's own
  addresses, the VPN range, Docker Desktop's internal range). If the file is
  missing, older than 24 h, or anything overlaps `10.250.0.0/16`, **no place
  starts** and the operator gets one message.
- **What an internal network does not close.** Per ADR-114, the Docker host's
  own listeners answer on each network's gateway. A place is not a sealed
  workload — it has internet through the door — so this ADR accepts that
  exposure for places, and only for places. In return, the check at the first
  start of each network **enumerates**: a full TCP scan of the gateway from
  inside the place. A port that is not on the recorded list stops all new
  places until someone looks. This is the alternative ADR-114 rejected for
  sealed places ("measures the hole instead of closing it"); it does not
  change anything for them.

### 5. The door: the egress guard with a second profile [T]

- One container, **`mc-place-door`**, runs `app.egress_proxy` with a new
  profile `place`. It sits on a network `mc-door` (internal: only backend and
  door), on one network to the outside, and on every place network (attached
  in 0.04 s per network, measured). It does not reach the database, Redis or
  Qdrant.
- New in this profile: a TCP listener on each place network; the place is
  known by its `/28`; `CONNECT` is allowed after the address check; the list
  of places is reloaded without a restart.
- **Rules.** Resolve a name once, check **every** address, connect to exactly
  the checked address. Private, VPN, link-local and `host.docker.internal`
  addresses are refused. Fixed exceptions: the backend (`/api/v1/…`, never
  `/api/v1/internal/*` — Caddy blocks that only from outside, `Caddyfile`),
  the model addresses from the runtime registry, and search. The home
  network only behind a later switch per place.
- **A torn model stream** is closed hard toward the place (no clean end) and
  logged as `model_stream_torn`; MC shows it on the chat.
- **Into the place** there is no network way: MC uses only `docker exec`
  through the socket proxy, as the chat commands do today — later also for
  the screen and for taking over, as one long-lived channel while somebody
  watches. No port in a place is open.

### 6. Token and keys [T]

- Each place has a token that may act **only on the chats of its place**
  (the `agent/me/chats` routes, `backend/app/routers/chat_record.py`, get a
  place check). The manager keeps it in the vault under its own provider (as
  `mc-sealed` does, `sealed_places.py`) and writes it to a file (mode 0600)
  mounted read-only at `/run/mc/token` — not in the environment, so not in
  `docker inspect`. Pause and off keep it; delete revokes it.
- No bootstrap secret, no shared environment file, no subscription token in
  a place. `/internal/bootstrap` stays for the old agents only and goes with
  them (ADR-117 §12).
- **D4. GitHub access is a switch per chat, off by default [O].** Only a
  place whose switch is on gets the GitHub key. Today every agent gets it.

### 7. Rights inside a place [T]

`cap_drop ALL`, then `DAC_OVERRIDE SETUID SETGID CHOWN FOWNER` on the
container; `no-new-privileges`; `pids_limit 512`; a memory limit;
`restart: no`; no Docker socket; no `env_file`. The agent runs as the image's
non-root user `agent` (`docker/omp-bridge/Dockerfile`). Measured: the agent
process has no capabilities at all; only a process MC starts with
`docker exec -u 0` holds the five. After each start an outside `inspect`
check compares networks, mounts, capabilities and limits with the template
and stops the place on a difference (as `check_sealed_inspect` does).

### 8. Folders and disk [T]

| Host folder | In the place | Lives |
|---|---|---|
| `~/.mc/places/<id>/work` | `/workspace` | until cleanup |
| `~/.mc/places/<id>/omp` | sessions and journal | until cleanup |
| the chat's files folder | `/workspace/files` | as long as the chat |

- No new place starts with less than 30 GB free on the host or 10 GB in
  Docker; a card per place above 5 GB **[A]** (values to be tuned).
- After 30 days unused a place's folders go — not a git folder with unsaved
  work, never Files without the operator's yes. This rule is **live before
  the first sleeping place is 30 days old.**

### 9. Installing inside a place — open, not decided

The agent is never root. The proposal is a command `mc install <package>`:
MC checks the name, logs it, and runs `apt-get install` as root inside that
chat's own place (Debian sources only, through the door). The list is kept in
Files and replayed after the place was off.

- **If the operator says yes:** the package's setup script runs as root in
  the place. A bad package can then change every file in that place,
  including programs the agent starts later. **[A]** It gets no further than
  the agent: no network but the door, no other place, no read-only mount, no
  Docker. Root in a container offers more kernel surface than a non-root
  user. This is not an ADR-111 F2 program install: it adds nothing to MC or
  to any other chat, and it is gone with the place.
- **If the operator says no:** the five capabilities are dropped, and the
  agent installs only without root (`pip --user`, `npm` in the folder,
  ready-made programs in `~/.local/bin`). There is no `apt`.

### 10. Moving over [O]

New chats move first, behind the setting. The long-running existing chat of
the local-model agent moves **last**, after three clean nights; the old way
stays until then.

### 11. Building steps and what proves each

| Step | Content | Proof |
|---|---|---|
| P0 | this ADR | review, decision-docs test |
| P1 | `places`, `chats.place_id`, setting `places_per_chat` (off); the only migration | migration up and down; nothing changes with the setting off |
| P2 | place token: own chats only, file hand-over | a token of place A refused on a chat of place B (sabotage: drop the check → red) |
| P3 | place mode in the image's entrypoint: token from file, no shared env file, `HTTPS_PROXY`, `NODE_USE_ENV_PROXY=1` | `docker inspect` shows no secret; the tool table of Context passes through the door |
| P4 | door: profile `place`, network `mc-door`, torn-stream rule | allow/deny matrix incl. every address form and IPv6; real omp against a probe model that hangs up |
| P5 | manager: subnets with the check, template, start/pause/off/delete, the lock, Files, `mc install` (only if §9 is yes), reconcile after a restart, gateway scan | four throwaway places: pause, off, a message racing the quiet clock, a killed place with an open turn closed as `interrupted` |
| P6 | the chat finds its place; "Starting its computer …", the waiting line; way back "read only" | the operator's click path on a phone, DE and EN |
| P7 | disk guard and the 30-day rule | live before day 30 after the first place |

After P7: two weeks with counters (starts, failed starts, waits, torn
streams), then the long-running chat moves (§10).

### 12. Failures and the way back

| Case | What happens |
|---|---|
| Place does not start | two tries; then "Computer does not start" from the place row; the message stays queued |
| Door restarted | back in about 0.5 s (measured). Door replaced: the manager attaches it to every place network again (one function); door updates only while no chat works |
| Docker or host restart | the manager reconciles rows with containers and networks; places come back off |
| Subnet check fails | no new place starts, one message; running places go on |
| Disk low | no new place starts, one message |

**Way back:** setting off — new chats work as today. Chats that had a place
stay readable (what a chat shows is in the database, ADR-117 §1) and offer
"Continue in a new chat"; tried once in P6. The table `places` goes only when
no chat points to it.

## Alternatives

- **Docker's default address pools** → rejected: measured, the 9th network
  covered the home network and cut every container off; 23 at most.
- **One shared internal network with container-to-container traffic off** →
  rejected: measured, it also blocks the way to the door.
- **No network and one socket per place (ADR-114's primitive)** → the
  strongest alternative. It closes the gateway hole instead of scanning for
  it, needs no address pool, and the guard could add the token itself, so no
  token would sit in the place. Not chosen here because the operator-approved
  plan and its tool measurements use a network door; the tools were not
  measured through a loopback forwarder and a socket. To be confirmed before
  P4 (see Open).
- **A door program of its own or Squid** → rejected: a second way out beside
  the egress guard (AGENTS.md: never a second path), another config language,
  no MC audit line.
- **The door forwards into the place** (for screen and takeover) → rejected:
  one more direction to secure; `docker exec` is fast enough (0.7 ms).
- **A one-time start secret** → rejected: a lost answer or two starts at once
  lock the place out, and it protects nothing once the place holds its token.
- **Only "off after quiet", no pause** → rejected by the operator (sleep after
  about 10 minutes stays); the lock of §2 makes it safe.
- **The agent as root, or `sudo`** → rejected: §9 gives root only to MC's own
  short command.

## Changing it later (ADR-093)

The operator sees and changes a place in the chat menu (Computer: state,
GitHub access, turn off now; Files). The setting `places_per_chat` turns the
whole design on or off. Limits, quiet times and disk values are constants
that change by a measured PR, not by a knob. The template is one function, so
a new harness image is one entry, not a special case.

## Consequences

### Positive
- A chat no longer sees another chat's files, keys or token; the shared
  bootstrap secret and the GitHub key leave the containers.
- A place is reachable only through `docker exec` and reaches out only
  through one door with one audit trail.
- The ADR-117 §12.3 gate is answered with numbers: start under 4 s, about
  0.2–0.24 GiB per place.

### Negative
- **Memory:** about 0.2–0.24 GiB per place, also while paused; with a
  desktop and a browser about 0.7 GiB working. The limit is real, and chats
  will wait.
- **Disk:** a writable layer of about 113 MB per running place until omp's
  parts move into the image; folders grow until the 30-day rule removes them.
- **The first message** of a new or long-sleeping chat takes about 3–4 s
  longer.
- **One door for all places:** a fault there stops every place's way out; an
  update must wait until no chat works.
- **The gateway listeners** of the Docker host stay reachable from a place
  (§4); the scan finds new ones, it does not close them.
- **Root during `mc install`**, if chosen, can change everything inside that
  place (§9).
- **git over ssh** does not work through the door.

## Open with the operator

1. §9: may a package's setup script run as root inside the chat's own place?
2. §4 against the strongest alternative: an internal network per place with a
   gateway scan, or no network and one socket per place as in ADR-114.

Still assumptions, each proven in its step: the socket proxy delivers Docker
events (`EVENTS` is not set in `docker-compose.yml`; P5); the `exec` channel
through the socket proxy is as fast as on the host command line (P6); a place
cannot change its address without `NET_ADMIN` (P4); the token file is
readable by the agent user through the host mount (P3); the door is attached
to all networks again after a Docker Desktop restart (P5); 1.5 GiB of
headroom is enough (P5); other packages need `CHOWN`/`FOWNER` (P5).

## References

- `backend/app/services/chat_place.py`, `chat_attachment_shelf.py`,
  `acp_chat_transport.py`, `docker_gateway.py`, `sealed_places.py`,
  `sealed_workloads.py`
- `backend/app/egress_proxy/` (`server.py`, `request_hygiene.py`)
- `backend/app/routers/internal.py`, `chat_record.py`, `agent_chat.py`
- `docker/omp-bridge/` (`acp_chat.py`, `acp_chat_pool.py`, `entrypoint.sh`,
  `Dockerfile`), `docker-compose.yml`, `Caddyfile`
- ADR-094, ADR-111, ADR-114, ADR-117, ADR-119
