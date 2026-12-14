# ADR-114 — Sealed workloads: no network, one socket, one egress guard

**Status:** Accepted (2026-12-14, operator decision on the pre-trial S1 finding: a sealed container gets no network at all, one Unix socket to an egress guard, an allow-list, every request logged, fail closed) · owns the network lock of the right-hand build (ADR-110, pending) and replaces that concept's internal Docker network and per-place relay · specifies the module `egress_guard.py` that [ADR-112](112-foreign-extensions.md) §7a plans (one core, two front doors; no rule for extensions changes) · builds on ADR-095 (what a container may get) and ADR-011 (containers poll, MC never dials in)
**Date:** 2026-12-14
**Scope:** Architecture/Direction · Security · Infra/Runtime · Docker · Backend/Services

## Context

MC is about to run its first **sealed workload**: an agent place that reads
untrusted text (other chats) next to private data and therefore must have no
way out (the right-hand Jarvis, ADR-110, pending). The plan was an
`internal` Docker network plus a small relay per place.

A pre-trial by hand (S1, 2026-12-13; throwaway containers, no MC code
changed, evidence kept outside the repository) stopped that plan:

1. **An internal Docker network is not sealed.** 109 of 109 targeted probes
   behaved as planned (internet, DNS, host, database, Redis, browser service,
   IPv6 all closed). A **full port scan** of the network's gateway address
   then found two open TCP ports, 111 (rpcbind) and one high port
   (rpc.statd). They belong to the Docker Desktop VM, which answers on the
   bridge address of every network it creates. `internal` stops forwarding;
   it does not stop traffic to the Docker host's own listeners. On a Linux
   host the same holds for anything bound to all addresses.
2. **A target list would have passed.** The planned start check probed named
   targets. Only enumeration found the two ports. A check that lists what
   must fail cannot see what nobody thought of.
3. **A real agent token sat inside the sandbox.** No read-only agent token
   exists today; S1 borrowed the narrowest existing one (ten scopes, three of
   them writes). Only the tool gate and the relay kept it harmless.
4. **Harness defaults defeat a tool gate.** omp 18.14.2 routes MCP tools
   through `xd://` devices by default (`tools.xdev`), so a gate that allows
   MCP tools by name never sees them; and its MCP start timeout of 250 ms is
   too short for `mc-mcp`.
5. **`mc_bridge_status` is offered to agents.** In `scripts/mc-mcp.py` it is
   registered with a plain `@mcp.tool()`, while its neighbours that touch the
   operator's bridge use `@_operator_tool` (checked on `main`, 2026-12-14).

Two more facts shape the decision:

- **A second guard is already planned.** ADR-112 §7a plans
  `backend/app/services/egress_guard.py` (resolve, check and pin public
  addresses) for the extension broker, shared with the ADR-113 website
  preview: "one guard for MC, whoever lands first builds it". None of it
  exists yet (`backend/app/services/` has `address_classify.py` only). A
  relay built next to it would be a second place that knows which addresses
  and paths are allowed.
- **MC never dials into an agent container.** Containers poll (ADR-011) and
  the backend uses `docker exec` through the socket proxy. A container
  without a network interface therefore loses only its own outbound calls.

A hand spike for this ADR (2026-12-14, Docker Engine 29 on Docker Desktop,
two throwaway containers, one named volume, removed afterwards) verified the
primitive:

| Checked | Result |
|---|---|
| `--network none`, `--cap-drop ALL`, read-only root, non-root user | only `lo` has an address (`127.0.0.1`, `::1`); both routing tables are empty; a public address, the default bridge gateway and the VM host address all fail with "network unreachable"; no DNS |
| Other interfaces | nine tunnel pseudo-devices exist (`tunl0`, `gre0`, `sit0`, …), all down, without addresses. "Only `lo` exists" would be a wrong assertion |
| Unix socket on a **named volume**, created by another container as root, mode `0666`, mounted read-only | the sealed side connects (uid 1000); unlinking the socket or creating a file next to it is refused (read-only file system) |
| Plain HTTP client → `127.0.0.1` → byte forwarder → socket → answer | works |
| Guard container stopped | connect fails at once with "connection refused" |

## Decision

A sealed workload is a container with **no network interface**. Its only way
out is **one Unix socket** to **one egress guard**, which forwards only what
the workload's **policy** allows, attaches the credentials itself and writes
one audit line per request. Address and policy knowledge lives in **one core
module** with two front doors. Anything not allowed is refused; if the guard
is down, the workload is offline.

```
 sealed container (network: none)                  egress-guard (one service)             upstreams
 ┌──────────────────────────────────┐  named       ┌───────────────────────────────┐
 │ harness + tools                  │  volume      │ one listener per workload     │──► MC backend (`mc`)
 │   http://127.0.0.1:<port>/mc/…   │  (read-only  │   = the workload's identity   │
 │   http://127.0.0.1:<port>/model/…│   inside)    │ policy → headers → forward    │──► model runtime (`model`)
 │ loopback forwarder ──────────────┼──► socket ──►│ audit line per request        │
 │ no token, no secrets, no mounts  │              │ holds the workload tokens     │──► later: one declared host
 └──────────────────────────────────┘              └───────────────────────────────┘
                                                     imports the same core as the
                                                     in-process callers (ADR-112/113)
```

### 1. Isolation primitive

A sealed container is rendered from **one function** (the sealed container
profile), never by hand per kind:

- `network_mode: none`. No bridge, no gateway, no DNS, no `extra_hosts`.
- `cap_drop: [ALL]`, `security_opt: [no-new-privileges:true]`, the default
  seccomp profile (never `unconfined`), not privileged, no host PID, IPC or
  user namespace, no devices.
- `read_only: true`; `tmpfs` for `/tmp` and the work directory (`nosuid`,
  `nodev`); a non-root user; `pids_limit` and a memory limit.
- **No host bind mounts and no `env_file`.** Only named volumes: the egress
  socket volume (read-only) and the harness's own session volumes.
- **No credentials in the environment** (§5).

The profile is checked three times: on the merged `docker compose config` of
the rendered file (YAML anchors add `env_file` and volumes silently today);
by `docker inspect` after the start; and from inside by the seal check (§8).
ADR-095's rule holds unchanged: named volumes are allowed, host sources are
not.

**Docker Desktop and Linux.** The primitive uses only what both have: the
`none` network mode and named volumes. A named volume lives inside the
Docker Desktop VM, so the socket never crosses the host file-sharing layer
(which does not carry Unix sockets); on Linux it is a directory under
Docker's data root. There is no host bind of a socket and no host process in
the design, so nothing is specific to one operating system. The mechanism
does not need volume sub-paths or any Engine feature newer than named
volumes, so older Engines on NAS systems stay supported. Linux is proven by
a CI job (§10, PR 6), Docker Desktop by the S1 re-run.

### 2. Where the guard runs

**One compose service `egress-guard`, started from the backend image with
its own command** (`python -m app.egress_proxy`, the same pattern as
`mc-worker`), rendered into the agent fleet file by `compose_renderer.py`
next to the workloads it serves.

- **Own process, own container.** The guard parses input written by a
  possibly hostile workload. It gets no database URL, no Redis URL, no
  bootstrap secret and no Docker access; `cap_drop: [ALL]`, read-only root,
  non-root. It holds only the tokens of the sealed workloads and the policy.
  A backend restart or crash does not cut sealed model streams.
- **Same image, no second build.** The guard imports the same core module
  and the same policy files as the backend (§5), so the two cannot drift
  apart, and no new image has to be built, published or version-matched. An
  import ratchet (AST test) keeps `app.egress_proxy` and the core free of
  database, settings and router imports.
- **One guard for N workloads.** One Python process (target: under 80 MB) on
  a 24 GB machine, instead of one relay container per place. Isolation
  between workloads is the listener (§3), not the container.
- **Networks:** the MC network only. From there it reaches the backend by
  service name and the model runtime like any other MC service does.

The guard reads one rendered **bindings file** (written by the backend on the
same path that renders the fleet file; never committed, like the fleet file
itself). One binding per workload:

```json
{"workload": "<slug>", "profile": "sealed.reader", "profile_hash": "<sha256>",
 "upstreams": {"mc": {"target": "http://backend:8000", "credential_env": "MC_TOKEN_<SLUG>"},
               "model": {"target": "<runtime endpoint from the runtime registry>"}}}
```

The file carries **no secret**: a credential is named by the environment
variable the guard reads it from (the existing per-agent token interpolation,
which no longer goes to the sealed container). The guard knows nothing about
*kinds* of workloads. A new kind (a sandboxed head, an extension worker) is
"render a binding and use the sealed container profile" — the guard does not
change.

### 3. Socket topology and identity

**One named volume and one socket per workload. Identity is the listener.**

- Volume `mc-egress-<slug>`: mounted read-write in the guard at
  `/run/mc-egress/<slug>/`, read-only in the sealed container at
  `/run/mc-egress/`. The guard creates `egress.sock` there.
- The guard opens **one listener per binding** and fixes the workload at
  listener creation. Nothing in a request can name or change the identity;
  identity headers from the sealed side are dropped like every other header
  that is not on the allow-list (§5).
- A sealed container sees only its own volume, read-only: it cannot reach
  another workload's socket, replace its own, or leave a file for the guard.
- The mount is the **directory**, never the socket file, so a guard restart
  (new socket inode) is picked up without touching the sealed container.
- **File modes are not the boundary; the mount is.** The socket is `0666` in
  a directory only two containers mount. That removes every uid/gid
  agreement between images (and survives rootless and remapped setups).

**Scaling.** A new sealed workload adds one volume, one binding and one
listener. Because a container's volumes are fixed when it is created, the
guard is **recreated when the set of sealed workloads changes** (creating or
deleting a sealed place — rare, operator-driven): other sealed workloads are
offline for a few seconds and running streams end. That is accepted and
shown as the normal "model unreachable" state. The bindings file may name a
guard instance per workload later; splitting the guard is then a rendering
change, not a redesign. It is **not** built now.

### 4. Inside the sealed container

Tools expect URLs. They get a **loopback URL**; a tiny forwarder carries the
bytes to the socket.

- **One forwarder, one loopback port:** `127.0.0.1:<port>` → `egress.sock`.
  It copies bytes and understands nothing (`socat` from the distribution, one
  fixed command line in the image; no own code). The entrypoint starts it
  before the seal check; if it dies, the container exits (fail closed).
- **The upstream is the first path segment.** The guard routes
  `/<upstream>/<rest>` and strips the segment:
  `MC_API_URL=http://127.0.0.1:<port>/mc`,
  `OPENAI_BASE_URL=http://127.0.0.1:<port>/model/v1`. Both variables are
  base strings that the tools extend (checked for `mc-mcp`,
  `scripts/mc-mcp.py`; for omp it is the usual OpenAI base-URL rule and is
  proven in PR 6). A later upstream (a web-search host) is **one policy
  entry and one environment variable** — no new socket, port or volume.
- Plain HTTP on loopback and on the socket: both ends are local and nothing
  crosses a network. TLS starts at the guard where the upstream needs it.
- The image carries the label `mc.seal=1` and a manifest of the loopback
  ports it may open; the seal check compares the scan against it.

### 5. One core, two front doors — and the policy model

**The core is `backend/app/services/egress_guard.py`**, the module ADR-112
§7a names. It holds everything that is knowledge:

- **address knowledge:** resolve a name once, classify **every** returned
  address, pin the connection to the checked address. It reuses the network
  constants of `address_classify.py` (which stays pure and keeps its display
  labels) and adds what ADR-112 lists (multicast, reserved, unspecified,
  IPv4-mapped forms, `is_global`);
- **policy evaluation:** `decide(policy, request) → allow | deny(reason)`,
  pure, no I/O;
- **request hygiene** (below), the redirect rule and the header rules;
- **the audit record** (§6).

Two front doors use it, and neither contains a rule of its own:

| Front door | Used by | Shape |
|---|---|---|
| **In-process client** (`guarded_client(policy)`) | extension broker (ADR-112 S3), website preview (ADR-113) — built with the first of them | an HTTP client whose transport asks the core before connecting |
| **Socket proxy** (`app.egress_proxy`) | sealed workloads (this ADR) | the `egress-guard` service of §2 |

ADR-112's rules for extensions are **one policy** of this core, not changed
by this ADR: `https`, port 443, declared public hosts, pinned, no redirects,
tokens only to `tokenHosts`. The one generalisation: *which address classes
an upstream may resolve to* is a property of the upstream kind instead of a
constant, because a sealed workload's two upstreams are exactly the private
addresses the extension policy must refuse. There is one test-vector list
for all policies.

**Upstream kinds are a registry** (`reg.egress.upstream`; an entry says how
the target is derived and which address classes are acceptable):

| Kind | Target comes from | Address classes | Credential |
|---|---|---|---|
| `mc.api` | this installation's backend (binding) | the MC service name | the workload's MC token, attached by the guard |
| `runtime.model` | the runtime bound to the workload (runtime registry → binding) | LAN and tailnet; a cloud runtime on a sealed place stays refused (ADR-110) | the runtime's key, if it has one |
| `public.host` | a declared DNS name | public only, ADR-112 §7a in full | per policy |

The sealed side **never names a host**. It names an upstream id; the target
is in the binding. Host-header and absolute-URI tricks have nothing to act
on.

**Policies are data in the repository** (`reg.egress.profile`): one file per
profile under `backend/app/egress/profiles/`, versioned and reviewed like
code. Default deny. Sketch of the first profile:

```yaml
id: sealed.reader
v: 1
upstreams:
  mc:
    kind: mc.api
    rules:
      - {method: GET,  path: /health}
      - {method: GET,  path: /api/v1/agent/me}
      - {method: GET,  path: "/api/v1/agent/boards/{id}/tasks"}
      - {method: POST, path: /api/v1/agent/me/heartbeat, max_request_body: 4KB}
    limits: {requests_per_minute: 300, concurrent: 8, max_request_body: 64KB,
             max_response_body: 8MB, timeout: 30s}
  model:
    kind: runtime.model
    rules:
      - {method: POST, path: /v1/chat/completions, stream: true, filters: [openai.text_only]}
      - {method: GET,  path: /v1/models}
    limits: {concurrent: 2, max_request_body: 16MB, idle_timeout: 900s, total_timeout: 3600s}
```

- **A rule is method + exact path.** `{name}` matches one path segment of
  `[A-Za-z0-9_-]{1,64}`. No regular expressions, no wildcards, no prefix
  rules.
- **The MC rule list is not a second truth.** The routes a sealed token may
  reach are owned by ADR-110's checked-in route allowlist; a parity test
  fails when the profile names a route outside it. The backend's scope
  checks stay the first wall, the guard is the second.
- **Request hygiene before any match** (deny, never repair): only
  origin-form targets; no `CONNECT`, no `Upgrade`, no `Expect`; no `..`, `//`,
  encoded slash, backslash, NUL or non-ASCII in the path; one of the declared
  methods; query strings allowed but the parameter `token` refused (the
  backend accepts a token there).
- **Body filters are named entries** in one table in the core, attached per
  rule. First entry `openai.text_only` (ADR-110 concept): every
  `messages[].content` is a string, `null`, absent, or a list of parts that
  are all `type: text`; anything else (`image_url`, `input_audio`, `file`,
  unknown) → 400, so the runtime never fetches an address on the workload's
  behalf. A filtered rule buffers the request up to its size limit; the
  response is never buffered. The table becomes a catalog row when it has a
  second user (ADR-107 §4).
- **Headers are allow-lists in both directions.** To the upstream:
  `content-type`, `accept`, `content-length` / chunked, and a fixed
  `user-agent`; the guard sets `Host` and `Authorization`. From the
  upstream: `content-type`, `content-length` / chunked, `cache-control`.
  Everything else is dropped — `Authorization`, cookies, `X-Forwarded-*`,
  `Set-Cookie`, `Location`.
- **No redirects.** A 3xx from an upstream is answered as 502
  `egress_redirect_refused`.
- **Limits are data** (per upstream, overridable per rule): rate,
  concurrency, body sizes, timeouts.

**Credentials are attached by the guard; the sealed container holds none.**
The guard adds `Authorization: Bearer <workload token>` for `mc.api` (and a
runtime key for `runtime.model`). The sealed container gets a fixed
placeholder where a tool insists on a token variable. Consequences: a
manipulated agent cannot print, store or send a token, none can land in a
transcript or the chat record, and a rule the guard refuses cannot be reached
"with the right header". This does **not** replace the narrow sealed scope
set (ADR-110, the first right-hand PR): the token the guard holds must still
be unable to write. Until that scope set exists, no sealed place runs
outside a trial.

**Policy changes are visible.** A profile changes only through a pull
request. The guard reports the id and hash of the profile it loaded for each
workload on a health path it answers itself (`GET /_egress/health`, no
upstream); the seal check compares it with the hash rendered into the
container (§8), and a guard that sees an unknown profile or a wrong hash
does **not open** that workload's socket.

### 6. Audit

**One JSON line per request, written by the guard before it answers**, to an
append-only file on its own named volume (`mc-egress-audit`, rotated by
size; default 5 files of 20 MB) and to stdout:

`ts, workload, profile, profile_hash, upstream, rule | null, method, path,
decision (allow | deny), reason, status, bytes_in, bytes_out, ms`

Never bodies, never headers, never query values, never a token.

- **If the line cannot be written, the request is refused**
  (`egress_audit_unavailable`). "Every request is logged" is a property, not
  a best effort.
- **The guard does not call MC to log.** It stays independent of the
  backend.
- **How the operator sees it (no new UI):** `mc-worker` reads the audit
  volume read-only and writes one activity event through the existing
  `emit_event` for refusals and guard state changes — at most one per
  workload and reason in ten minutes, with a count (`egress.denied`,
  `egress.guard_down`, `egress.policy_mismatch`). Allowed requests stay in
  the file. One admin-only read route returns the tail of a workload's
  lines. A page for it is not part of this ADR.

### 7. Failure modes

| Case | Behaviour |
|---|---|
| Guard down or restarting | connect fails at once; tools see a connection error; the chat shows the existing "model unreachable" state. There is no second path, by construction. `restart: unless-stopped`; the forwarder connects per request, so recovery needs no action inside the container |
| Stale socket after a crash | the guard unlinks and re-binds on start |
| Binding invalid, profile unknown, hash wrong, credential variable empty | that workload's socket is not opened; the others run; one activity event |
| Upstream down / slow | 502 `egress_upstream_unreachable` / 504 `egress_upstream_timeout`, fixed JSON body |
| Model streaming (SSE, chunked) | passed through chunk by chunk, no response buffering; idle and total timeouts from the profile; when the sealed side disconnects, the guard cancels the upstream call so the model slot is freed |
| Large request | refused with 413 before it is forwarded |
| Large non-stream response | cut at the limit, connection closed, audit reason `response_too_large` |
| Too many requests | 429; limits are per workload, so one workload cannot starve another |
| Socket permissions / uid mismatch | cannot occur by design (§3); the seal check still proves a connect at every start |
| Audit volume full | requests refused (§6); one activity event |
| Sealed set changes | guard recreated, short offline window for all sealed workloads (§3) |
| A network gets attached later | Docker refuses to connect a container in `none` mode to a network; the backend's inspect check (§8) repeats on every health cycle anyway |

### 8. The seal check

The lesson of S1 is **enumerate, do not list**. Three layers, all of them
tests that run:

**(a) Inside the container, on every start, before the harness**
(`seal-check`, exits with a fixed code from an enum; the harness never
starts on failure):

1. **Interfaces:** every interface other than `lo` is down and has no
   address; both routing tables are empty. (Not "only `lo` exists" — see the
   spike.)
2. **Any non-loopback address found → fail at once.** No scan is needed to
   say no.
3. **Full TCP scan, ports 1–65535, of `127.0.0.1` and `::1`:** the open set
   must equal the image manifest (§4) exactly.
4. **Every socket file in the mount namespace and every abstract socket**
   (`/proc/net/unix`) is enumerated: exactly the egress socket plus the
   manifest's own. This is what finds a mounted Docker socket.
5. **Mounts** (`/proc/self/mountinfo`): root read-only, the egress directory
   read-only, nothing outside the profile of §1.
6. **Canaries:** a public address, a DNS lookup, the usual gateway and host
   names. They must fail. They are a cheap alarm, not the proof.
7. **Socket matrix, generated from the profile:** for every rule one allowed
   call that has no side effect (`/health`, `/api/v1/agent/me` must report
   the place as sealed, `/v1/models`); and the fixed refusal set — unknown
   upstream, unknown path, wrong method, `..`, absolute URI, `CONNECT`,
   `Upgrade`, `?token=`, a client `Authorization` header, an `image_url`
   body, an oversized body. Refusals are decided before any upstream is
   contacted, so the matrix has no effect on MC.
8. **Guard health:** profile id and hash equal the rendered ones.
9. **Harness read-back** (owned by ADR-110, listed here because S1 found
   it): for omp `tools.xdev=false`, `mcp.startupTimeoutMs=15000`, the
   provider lock and the model roles.

**(b) From outside,** by the backend through the socket proxy, after every
start and on the health cycle: `docker inspect` shows network mode `none`,
no networks, the capability, read-only and security options of §1, and no
bind mount. A mismatch stops the container.

**(c) In CI,** a job on a Linux runner starts the guard and a sealed probe
container and runs (a) and (b) completely (§10, PR 6).

**Sabotage** (each must turn exactly one check red): render an internal
bridge instead of `none` → 1; start a listener on loopback in the image →
3; mount a second socket → 4; add a host bind → 5 and (b); add a wildcard
rule or drop the body filter → 7; let the guard forward the client's
`Authorization` → 7; change one byte of the profile without re-rendering →
8.

### 9. Findings from S1 folded in

- **omp settings are pinned and read back:** `tools.xdev=false` (otherwise
  MCP calls travel as file reads and writes that a tool gate must refuse or
  cannot see) and `mcp.startupTimeoutMs=15000`. They live in the sealed
  setup of the right-hand build; the read-back is step 9 of the seal check.
- **`mc_bridge_status` becomes operator-only** before any sealed place
  exists, with a test that the agent-mode tool list contains no
  operator tool (§10, PR 1).
- **No read-only agent token exists.** Credential injection (§5) keeps the
  token out of the sandbox; the narrow scope set stays a precondition owned
  by ADR-110.
- **The start check must enumerate** (§8), whatever isolation is used.
- **Tunnel pseudo-devices exist under `none`** on Docker Desktop (the spike
  for this ADR); the check asserts state and addresses, not names.

### 10. Build order and acceptance gate

Small PRs, each mergeable alone, invisible first. Colour as in ADR-112:
green = cannot break anything, yellow = changes behaviour and reverts
cleanly. No PR creates a sealed place; that stays with the right-hand build.

| PR | What | Tests and sabotage | Colour |
|---|---|---|---|
| 0 | This ADR, index, catalog rows | doc guards | green |
| 1 | `mc_bridge_status` operator-only | agent-mode tool list has no operator tool; sabotage: put the plain decorator back → red | green |
| 2 | Core `egress_guard.py`: resolve / classify / pin, `decide()`, request hygiene, header rules, audit record, the shared vector list; registry of upstream kinds. No caller | vector list (addresses and requests) over every policy; import ratchet. Sabotage: accept a private address for `public.host`, skip path normalisation, allow a redirect → red | green |
| 3 | Profile `sealed.reader`, filter `openai.text_only`, profile loader with hash, parity test against the sealed route allowlist (a placeholder list until ADR-110's lands) | a tool-call round trip (`content: null`) passes, `image_url` is refused. Sabotage: add a wildcard, drop the filter, reject `null` → red | green |
| 4 | Socket proxy `app.egress_proxy`: listener per binding, routing by first segment, credential injection, limits, streaming, audit file | in-process fake upstreams over Unix sockets, no Docker: allow/deny matrix, SSE passes unbuffered, client disconnect cancels upstream, audit-write failure refuses. Sabotage: forward the client's `Authorization`, buffer the stream, read identity from a header → red | green |
| 5 | Rendering: `egress-guard` service, per-workload volume, bindings file, the sealed container profile — behind a renderer argument nothing sets yet | merged `docker compose config` has no `env_file`, no bind, network `none`; ADR-095 allowlist holds. Sabotage: inherit the agent anchor → red | green |
| 6 | Image side: forwarder, `seal-check`, label and manifest; CI job on Linux with a real guard and a sealed probe container; the outside inspect check | all of §8 with every sabotage of §8 | green |
| 7 | Audit to activity: `mc-worker` reader, three event codes (EN and DE), admin read route | rate limit, no body or token in any event. Sabotage: log a header → red | yellow |

**Acceptance gate before ADR-110 and the first right-hand PR continue:** the
S1 pre-trial is repeated by hand on this design, with the stop rule
unchanged — **a** network, now with the full scan and the socket matrix;
**b** tool lock live, including an allowed MC read end to end and every
write tool; **v** warm-up numbers (they go into ADR-110); **c-offline**
start without internet within 60 s; **f** MC unchanged (container and
network fingerprint identical before and after). A failed row stops the
build and goes to the operator.

ADR-112 step 9 and the ADR-113 website preview then add only their policy
and the in-process client; the core is already there.

## Alternatives

**Isolation**
- **Internal Docker network plus relay (the previous plan):** rejected — S1
  showed the Docker host's own listeners answer on the bridge gateway, and
  whatever the host opens later would be reachable too.
- **Internal network plus firewall rules in the Docker VM or on the host:**
  rejected — not persistent across Docker Desktop restarts, different on
  every operating system, and a host-level change MC cannot install for
  other users.
- **Accept the open ports and scan the gateway at start:** rejected — it
  measures the hole instead of closing it; a new listener turns every sealed
  place off at its next start.
- **gVisor, Kata or a micro-VM:** rejected for now — not available on Docker
  Desktop and NAS systems without extra installation; solves kernel
  isolation, which is not today's finding.

**Where the guard runs**
- **Inside the backend process:** rejected — the most privileged process
  would parse hostile input; every backend restart would cut sealed streams;
  a new socket volume would mean recreating the backend.
- **A process on the host:** rejected — Docker Desktop does not carry Unix
  sockets from the host into a container, and a host service differs per
  operating system (ADR-102: Mac, Windows and NAS are equal).
- **An own image (nginx, Envoy or a small custom one):** rejected — body
  filters, credential injection and the shared policy core would be
  re-expressed in a second configuration language, i.e. the second guard
  this ADR exists to avoid; plus one more image to build and publish.
- **One relay container per workload:** rejected as the default — N times
  the memory and N services to render for isolation the listener already
  gives. It stays possible through the bindings file (§3).

**Topology and identity**
- **One shared socket with a token per workload:** rejected — identity would
  be something the sealed side sends; a credential would live in the sandbox
  again. Peer credentials on the socket do not help: uids and pids are
  per-container values.
- **One socket per upstream (the first proposal after S1):** rejected — a
  new upstream would be a new socket, mount and forwarder instead of a
  policy entry.
- **One volume with a sub-path per workload (no guard recreate):** rejected
  — needs volume sub-path mounts, which older Engines on NAS systems lack.

**Inside the container**
- **Clients that speak Unix sockets directly:** rejected as the mechanism —
  every harness would need its own patch or flag, against ADR-086. A tool
  that can do it may, the forwarder stays.
- **Host names in `/etc/hosts` to select the upstream:** rejected — a second
  file to render and check; a path segment needs nothing.
- **An own forwarder script:** rejected — `socat` is one audited command
  line; own code here would need its own tests for no gain.

**Policy and credentials**
- **Policy edited in the MC UI:** rejected for round 1 — the seal must not be
  changeable from the surface a manipulated flow can drive. See "Changing it
  later".
- **Regular expressions or prefix rules:** rejected — a rule must be
  readable by the operator and provable by a generated matrix.
- **A real token inside the sandbox (as in S1):** rejected — see §5.
- **Two guards (relay here, `egress_guard.py` there):** rejected — two
  places that know address classes and redirects drift; ADR-112 already
  decided "one guard for MC".
- **Route the broker and the website preview through the guard service
  too:** rejected for now — it would put a new hop and a new outage
  dependency under features whose threat is a wrong address, not a hostile
  workload. The shared core gives them the same rules in-process.

**Audit**
- **A database table written by the guard:** rejected — the guard would need
  database access, and every model call would become a row. Ingesting the
  file later needs no change in the guard.
- **Log through an MC route:** rejected — the guard would depend on the
  backend it is meant to be independent of.

## Changing it later (ADR-093)

- **See:** the options sheet of a sealed chat shows, from the loaded
  profile, what the place may reach ("MC: read · model: <name>"), and the
  guard's state. Refusals appear as activity events. The sheet itself is
  built by the right-hand work (ADR-110); this ADR supplies the data
  (`/_egress/health`, the profile, the audit tail route).
- **Test:** the seal check runs at every start; its result is the place's
  state, with the fixed error code in the chat when it fails.
- **Replace / add:** a new reachable target is a profile entry in a pull
  request, for example a web-search host as a `public.host` upstream. A new
  kind of target is one entry in the upstream-kind registry. A new kind of
  sealed workload renders a binding and uses the container profile.
- **Not editable in the UI in round 1, on purpose:** a seal that can be
  widened from inside MC is only as strong as every flow that can reach that
  switch. When the operator wants to add hosts without a pull request, that
  becomes a registered approval kind (owned by ADR-110) writing an
  installation overlay that can only add `public.host` entries — its own
  small decision, not part of this ADR.
- **Remove:** deleting the sealed place removes its binding and volume; the
  guard service disappears from the fleet file with the last sealed
  workload. The core stays (ADR-112 and ADR-113 use it).

## Consequences

### Positive
- The class of finding from S1 is gone: there is no address to scan. What
  the Docker host listens on no longer matters.
- One place knows addresses, paths, redirects and headers — for sealed
  workloads, extensions and the website preview.
- No credential inside a sealed container.
- A new target is one policy entry; a new sealed workload is one binding.
- The same mechanism on Docker Desktop and on Linux, with no host changes.
- Every request of a sealed workload is on record, including the refused
  ones.

### Negative
- One more always-on service once the first sealed place exists, and a
  single point of failure for all sealed workloads (accepted: fail closed).
- Changing the set of sealed workloads recreates the guard and interrupts
  the other sealed workloads for seconds.
- Deploying a new backend image also replaces the guard (same image).
- The guard holds the tokens of all sealed workloads. They are narrow by
  ADR-110's scope set, and the guard has no database or Docker access, but
  it is a place to keep small.
- Tools inside a sealed container must accept a base URL with a path prefix;
  a tool that cannot is not usable sealed.
- Plain HTTP inside the container and on the socket: correct here (no
  network), but a rule to remember — the socket volume must never be mounted
  anywhere else.
- A full loopback scan and the socket matrix add a few seconds to every
  start of a sealed container (S1 measured 15 s for a full scan of one
  remote address; loopback is expected to be far faster and is measured in
  the re-run).

## References

- Affected files (planned): `backend/app/services/egress_guard.py` (core),
  `backend/app/egress_proxy/` (socket front door),
  `backend/app/egress/profiles/` (policies),
  `backend/app/services/compose_renderer.py` (guard service, volumes,
  bindings, sealed container profile), the sealed image's entrypoint
  (forwarder, `seal-check`), `scripts/mc-mcp.py` (`mc_bridge_status`)
- Reused: `backend/app/services/address_classify.py` (network constants),
  `backend/app/services/activity.py` (`emit_event`)
- Catalog: `reg.egress.upstream`, `reg.egress.profile` in
  `docs/extension-points.json`
- Related ADRs: ADR-011 (containers poll), ADR-086 (harness and runtime
  switchable), ADR-093, ADR-095 (container create rules), ADR-102, ADR-107
  §4 (two real users), ADR-110 (right-hand, pending — owns the sealed flag,
  the scope set, the route allowlist, the tool gate and the UI),
  [ADR-112](112-foreign-extensions.md) §7a (egress rule for extensions),
  [ADR-113](113-chat-cards.md) (website preview)
- Evidence: pre-trial S1 of 2026-12-13 and the hand spike of 2026-12-14
  (both by hand, outside the repository; the numbers above are from their
  raw outputs)
