# ADR-114 — Sealed workloads: no network, one socket, one egress guard

**Status:** Accepted (2026-12-14, operator decision on the pre-trial S1 finding: a sealed container gets no network at all, one Unix socket to an egress guard, an allow-list, every request logged, fail closed) · owns the network lock of the right-hand build (ADR-110, pending) and replaces that concept's internal Docker network and per-place relay · stands next to the egress rule of [ADR-112](112-foreign-extensions.md) §7a and does not change or build it (the two share only the address constants of `address_classify.py`, see §5) · builds on ADR-095 (what a container may get) and ADR-011 (containers poll, MC never dials in)
**Date:** 2026-12-14
**Scope:** Architecture/Direction · Security · Infra/Runtime · Docker · Backend/Services

> **Note (2026-12-15) — [ADR-110](110-right-hand-jarvis.md) has landed.** It owns what this ADR leaves
> to it: the `agents.sealed` flag and `sealed: true` in `/agent/me`, the
> sealed scope set, the route allowlist that replaces the parity test's
> placeholder, the tool gate, and the UI. It drops the relay design in favour
> of this ADR and reports a failed seal check through the exit code (§5
> here). A write route a sealed container calls itself gets its profile line
> and body rule in the PR that adds the caller (ADR-110 §5). The S1r2 numbers
> are in ADR-110 §10. Nothing in this ADR changes.

> **Status note — practical corrections from the S1 re-run (S1r, 2026-12-15).**
> The decisions below stand unchanged. The by-hand re-run on this design
> (network row and offline start passed; the tool lock failed closed on its
> allow side) found gaps between the design and the code that calls it,
> fixed in one follow-up PR:
>
> 1. **Profile and tools are held together.** `sealed.reader` (§5 shows its
>    first state) served no `mc-mcp` read tool completely. The sealed MC tool
>    catalog is now data next to the profile
>    (`backend/app/egress_proxy/tool_catalogs/sealed.reader.json`): seven read
>    tools (`mc_agents`, `mc_tasks`, `mc_checklist`, `mc_get_project`,
>    `mc_get_deliverables`, `mc_box_status`, `ext_status`) with the exact GET
>    routes they call. The profile's MC side is exactly those routes plus
>    `/health` (the seal check's probe), still GET-only; `mc_tasks`' `limit`
>    is an allowed query name. A parity test runs every catalog tool against
>    a recording stub through the real `decide()` and fails on a refused
>    call, an undeclared route or an unused rule. Left out, with the reason
>    in the catalog: `mc_task_detail` (its route returns the task's
>    encrypted credential fields), `mc_who` (needs the `comms:talk` grant,
>    outside the sealed scope set), `mc_inbox` (acks = writes), vault and
>    web search.
> 2. **`thinking_budget`** joins the `openai.text_only` allow-list as a
>    bounded positive integer: MC's own omp model config adds it through
>    `compat.extraBody` (re-checked against omp 18.14.2).
> 3. **Credential names are matched precisely** (reserved prefixes
>    `MC_TOKEN_`/`MC_MODEL_KEY_`, known secret names, credential words as
>    whole name parts), so `OMP_MAX_TOKENS` can be set on a sealed place.
> 4. **`MC_AGENT_TOKEN`** is part of the fixed sealed environment, set to the
>    placeholder, so `mc-mcp` runs in agent mode; still no real credential
>    inside.
> 5. **Guard down (§7):** omp 18.14.2 repeats a failed turn up to ten times,
>    so the place showed nothing for minutes. The sealed omp pins
>    (`docker/mc-sealed/omp/pins.json`, applied and read back by
>    `harness_check.py`, the harness read-back of §8 a 8) now include
>    `retry.enabled=false` next to `tools.xdev=false` and
>    `mcp.startupTimeoutMs=15000`. omp's own transport retries (6 HTTP
>    attempts plus one provider retry) have **no setting** in 18.14.2: the
>    "model unreachable" state therefore appears after about **32 s**
>    (measured), not "at once". Faster needs an omp option or the guard
>    health of `/_egress/health` read by the harness side (ADR-110).
> 6. **Tool-gate names.** omp names an MCP tool `mcp__<server>_<tool>` and
>    drops a leading `<server>_` from the tool (`mc_tasks` → `mcp__mc_tasks`).
>    The gate is ADR-110's; it takes its allow list from
>    `app.egress_proxy.tool_catalog.sealed_tool_names()`, which refuses a
>    catalog where two tools would share one name.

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

- **Another egress rule is already decided.** ADR-112 §7a plans
  `backend/app/services/egress_guard.py` for the extension broker and the
  ADR-113 website preview: trusted MC code calls a **foreign target**, so the
  rule is about the address (resolve, check, pin; private addresses never).
  A sealed workload is the opposite direction: a **foreign client** calls two
  **fixed targets** that are private by nature, so the rule is about method,
  path, body and headers. None of either exists yet.
- **MC never dials into an agent container.** Containers poll (ADR-011) and
  the backend uses `docker exec` through the socket proxy. A container
  without a network interface therefore loses only its own outbound calls.

Hand spikes for this ADR (2026-12-14, Docker Engine 29 on Docker Desktop,
throwaway containers and volumes, removed afterwards) verified the primitive
and its edges:

| Checked | Result |
|---|---|
| `--network none`, `--cap-drop ALL`, read-only root, non-root user | only `lo` has an address (`127.0.0.1`, `::1`); both routing tables are empty; a public address, the default bridge gateway and the VM host address all fail with "network unreachable"; no DNS |
| Other interfaces | nine tunnel pseudo-devices exist (`tunl0`, `gre0`, `sit0`, …), all down, without addresses. "Only `lo` exists" would be a wrong assertion |
| Unix socket on a **named volume**, created by another container, mode `0666`, mounted read-only | the sealed side connects (uid 1000); unlinking the socket or creating a file next to it is refused (read-only file system) |
| Who can create the socket | a fresh named volume is owned by root, mode `0755`: a non-root process gets "permission denied"; uid 0 with `--cap-drop ALL` and `no-new-privileges` can bind and `chmod` |
| Plain HTTP client → `127.0.0.1` → byte forwarder → socket → answer | works |
| Guard container stopped | connect fails at once with "connection refused" |
| `docker network connect` on a `none` container | refused |
| `docker network disconnect none`, then `connect bridge` | **works**: the container gets `eth0` and a default route, while `HostConfig.NetworkMode` still says `none`. Only the key set of `NetworkSettings.Networks` shows it |

## Decision

A sealed workload is a container with **no network interface**. Its only way
out is **one Unix socket** to **one egress guard**, which forwards only what
the workload's **policy** allows, rebuilds every request itself, attaches the
credentials and writes an audit line before it forwards. Anything not allowed
is refused; if the guard is down, the workload is offline.

```
 sealed container (network: none)                  egress-guard (one service)             upstreams
 ┌──────────────────────────────────┐  named       ┌───────────────────────────────┐
 │ harness + tools                  │  volume      │ one listener per workload     │──► MC backend (`mc`)
 │   http://127.0.0.1:<port>/mc/…   │  (read-only  │   = the workload's identity   │
 │   http://127.0.0.1:<port>/model/…│   inside)    │ policy → rebuild → forward    │──► model runtime (`model`)
 │ loopback forwarder ──────────────┼──► socket ──►│ audit line per request        │
 │ no token, no secrets, no mounts  │              │ holds the workload tokens     │
 └──────────────────────────────────┘              └───────────────────────────────┘
```

### 1. Isolation primitive

A sealed container is rendered from **one function** (the sealed container
profile), never by hand per kind:

- `network_mode: none`. No bridge, no gateway, no DNS, no `extra_hosts`.
- `cap_drop: [ALL]`, `security_opt: [no-new-privileges:true]`, the default
  seccomp profile (never `unconfined`), not privileged, `ipc: private`, no
  host PID or user namespace, no devices.
- `read_only: true`; `tmpfs` for `/tmp` and the work directory (`nosuid`,
  `nodev`); a non-root user; `pids_limit` and a memory limit.
- **No host bind mounts and no `env_file`.** Only named volumes: the egress
  socket volume (read-only) and the harness's own session volumes.
- **No credentials in the environment** (§5).

The profile is checked three times: on the merged `docker compose config` of
the rendered file (YAML anchors add `env_file` and volumes silently today);
by `docker inspect` from outside; and from inside by the seal check (§8).
ADR-095's rule holds unchanged: named volumes are allowed, host sources are
not.

**Docker Desktop and Linux.** The primitive uses only what both have: the
`none` network mode and named volumes. A named volume lives inside the
Docker Desktop VM, so the socket never crosses the host file-sharing layer
(which does not carry Unix sockets); on Linux it is a directory under
Docker's data root. There is no host bind of a socket and no host process in
the design. The mechanism does not need volume sub-paths or any Engine
feature newer than named volumes, so older Engines on NAS systems stay
supported. Linux is proven by a CI job (§10, PR D), Docker Desktop by the S1
re-run.

**SELinux: not supported in round 1.** On a host with SELinux enforcing,
two containers get different category labels and the connect across the
shared volume is denied. MC does not set labels in round 1; the seal check
then fails at its connect proof with its fixed code, so the place stays off
instead of running half-sealed. Supporting such hosts (one shared
`label=level:` for the guard and its workloads) is a later, separate change.

### 2. Where the guard runs

**One compose service `egress-guard`, started from the backend image with
its own command** (`python -m app.egress_proxy`, the same pattern as
`mc-worker`), rendered into the agent fleet file by `compose_renderer.py`
next to the workloads it serves.

- **Own process, own container.** The guard parses input written by a
  possibly hostile workload. It gets no database URL, no Redis URL, no
  bootstrap secret and no Docker access. It holds only the tokens of the
  sealed workloads and the policy. A backend restart or crash does not cut
  sealed model streams.
- **uid 0 with nothing attached:** `user: "0"`, `cap_drop: [ALL]`,
  `no-new-privileges`, read-only root. A fresh named volume belongs to root
  with mode `0755`, so a non-root guard could not create the socket
  (verified); root without capabilities can, and can do nothing else that
  an unprivileged user could not. The alternative, a tmpfs volume with uid
  options per workload, is more rendering for the same result. The CI job
  of PR D starts the guard on a fresh volume and proves the bind.
- **Same image, no second build.** No new image has to be built or
  published, and the policy files ship with the code that reads them. An
  import ratchet (AST test) keeps `app.egress_proxy` free of database,
  settings and router imports.
- **The two can still drift, and that is handled.** The guard lives in the
  fleet file, the backend in the main compose file: deploying a new backend
  image does **not** recreate the guard. Therefore (a) the step that applies
  the fleet file recreates the guard whenever its image id differs from the
  backend's, and (b) the profile hash check of §5 stays: a guard whose
  profile differs from the one the backend rendered opens no socket.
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
               "model": {"target": "<runtime endpoint>", "model": "<model id>"}}}
```

- The file carries **no secret**: a credential is named by the environment
  variable the guard reads it from (the existing per-agent token
  interpolation, which no longer goes to the sealed container).
- **The backend validates targets when it renders**, not the guard at
  request time: the model target comes from the runtime registry and must
  classify as LAN or tailnet (`address_classify.py`); a cloud runtime on a
  sealed place is refused (ADR-110). The guard connects to exactly the
  target in the binding and resolves nothing a request names.
- **Slug to variable name:** two slugs that map to the same variable name
  (`a-b` and `a_b`) are refused at render time. No second naming scheme.
- The guard knows nothing about *kinds* of workloads. A new kind is "render
  a binding and use the sealed container profile".

### 3. Socket topology and identity

**One named volume and one socket per workload. Identity is the listener.**

- Volume `mc-egress-<slug>`: mounted read-write in the guard at
  `/run/mc-egress/<slug>/`, read-only in the sealed container at
  `/run/mc-egress/`. The guard creates `egress.sock` there, mode `0666`.
- The guard opens **one listener per binding** and fixes the workload at
  listener creation. Nothing in a request can name or change the identity.
- A sealed container sees only its own volume, read-only: it cannot reach
  another workload's socket, replace its own, or leave a file for the guard.
- The mount is the **directory**, never the socket file, so a guard restart
  (new socket inode) is picked up without touching the sealed container.
- **On the sealed side, file modes are not the boundary; the mount is.** The
  socket is world-connectable in a directory only two containers mount, so
  the sealed image's uid does not matter. The guard's side is §2.

**Scaling, stated honestly.** A new sealed workload adds one volume, one
binding and one listener. A container's volumes are fixed when it is
created, so the guard is **recreated when the set of sealed workloads
changes**: other sealed workloads are offline for a few seconds and running
streams end. That is fine for the case this ADR is built for — one to three
long-lived sealed places, changed by the operator. It is **not** fine for
short-lived sealed kinds (a sandboxed head per job): those need a guard per
workload or pre-mounted socket slots. The bindings file can carry that
later; nothing is built for it now.

### 4. Inside the sealed container

Tools expect URLs. They get a **loopback URL**; a tiny forwarder carries the
bytes to the socket.

- **One forwarder, one loopback port:** `127.0.0.1:<port>` → `egress.sock`.
  It copies bytes and understands nothing: `socat` from the distribution,
  one fixed command line in the image, with a fixed `max-children` and the
  half-close timeout `-t` raised from its 0.5 s default to the stream
  timeout (otherwise a client that closes its write side early loses the
  answer). The few entrypoint lines that start and watch it are own code and
  are tested in PR D: started before the seal check; if it dies, the
  container exits (fail closed).
- **The upstream is the first path segment.** The guard routes
  `/<upstream>/<rest>` and strips the segment:
  `MC_API_URL=http://127.0.0.1:<port>/mc`,
  `OPENAI_BASE_URL=http://127.0.0.1:<port>/model/v1`. Both variables are
  base strings that the tools extend (checked for `mc-mcp`,
  `scripts/mc-mcp.py`; for omp it is the usual OpenAI base-URL rule and is
  proven in PR D). There are exactly two upstreams, `mc` and `model`, fixed
  in code.
- Plain HTTP on loopback and on the socket: both ends are local and nothing
  crosses a network.
- The image carries the label `mc.seal=1` and a manifest of the sockets it
  may hold open (§8).

### 5. Policy, request handling and credentials

**Two trust directions, two modules, one address knowledge.**

| | ADR-112 §7a (broker, website preview) | This ADR (sealed proxy) |
|---|---|---|
| Who calls | trusted MC code | a foreign, possibly hostile client |
| Target | foreign, named by a manifest or a link | fixed, from the binding |
| The rule is about | the address: `resolve_public_pinned()`, private **never** — not a parameter | method, path, query, body, headers |
| Lives in | `backend/app/services/egress_guard.py`, built by ADR-112 or ADR-113 | `backend/app/egress_proxy/` |

They are **not** one generalised core: a module in which "private addresses
are refused" is a switch would be one wrong argument away from an SSRF hole
in the broker. What they share is the single place that knows address
ranges, `backend/app/services/address_classify.py`: ADR-112's guard uses its
constants, and the backend uses it to validate a runtime target before
rendering a binding (§2).

**The policy is data in the repository:** one file per profile under
`backend/app/egress_proxy/profiles/`, versioned and reviewed like code.
Default deny. The first and only profile:

```yaml
id: sealed.reader
v: 1
upstreams:
  mc:
    rules:
      - {method: GET, path: /health}
      - {method: GET, path: /api/v1/agent/me}
      - {method: GET, path: "/api/v1/agent/boards/{id}/tasks", query: [status]}
    limits: {concurrent: 8, max_request_body: 0, max_response_body: 8MB, timeout: 30s}
  model:
    rules:
      - {method: POST, path: /v1/chat/completions, stream: true, body: openai.text_only}
      - {method: GET,  path: /v1/models}
    limits: {concurrent: 2, max_request_body: 16MB, idle_timeout: 3600s, total_timeout: 3600s}
```

- **A rule is method + exact path.** `{name}` matches one path segment of
  `[A-Za-z0-9_-]{1,64}`. No regular expressions, no wildcards, no prefix
  rules.
- **Query parameters are an allow-list per rule; the default is none.** A
  request with any parameter the rule does not name is refused. (A
  deny-list would have missed `?ticket=`, which the backend also accepts as
  a credential, `backend/app/auth.py`.)
- **Only reads on MC.** The profile has no write route. The heartbeat is
  left out on purpose: its `status` is a free string. A failed seal check is
  reported through the container's fixed exit code, which the backend reads
  with `docker inspect`. If ADR-110 needs a heartbeat from a sealed place,
  it adds the route together with a body rule that rebuilds the body from an
  enum.
- **The MC rule list is not a second truth.** The routes a sealed token may
  reach are owned by ADR-110's checked-in route allowlist; a parity test
  fails when the profile names a route outside it. The backend's scope
  checks stay the first wall, the guard is the second.
- **Limits are data per upstream:** concurrency, body sizes, timeouts.
  Nothing else in round 1 (no rate, no per-rule overrides). The model idle
  timeout equals the harness's own stream idle limit of one hour
  (`PI_STREAM_IDLE_TIMEOUT_MS` in `harness_compat.py`); a shorter guard
  timeout would cut long prompts the harness still waits for.

**The guard terminates HTTP and issues its own request. It never passes
bytes through.**

- The request is parsed by a maintained HTTP library, checked, and a **new**
  request is built for the upstream from the checked parts. Each upstream
  request uses its own exchange; no client pipelining is carried over.
- Refused before any match (400, never repaired): `Content-Length` together
  with `Transfer-Encoding`, a duplicate `Content-Length`, `CONNECT`,
  `Upgrade`, `Expect`, a target that is not origin-form, and `..`, `//`, an
  encoded slash, a backslash, NUL or non-ASCII in the path.
- **Headers are allow-lists in both directions.** To the upstream:
  `content-type`, `accept` and a fixed `user-agent`; the guard sets `Host`,
  the length and `Authorization` itself. From the upstream: `content-type`,
  the length / chunked, `cache-control`. Everything else is dropped.
- **No redirects.** A 3xx from an upstream is answered as 502
  `egress_redirect_refused`.
- **Upstream 401 and 403 bodies are replaced** by a fixed JSON body, because
  an upstream may echo the credential it was sent.

**The body rule `openai.text_only` parses, validates and re-serialises.**

1. Parse strictly: UTF-8, **duplicate keys refused**, no non-finite numbers,
   a depth limit.
2. **Top-level keys are an allow-list** (`messages`, `stream`,
   `stream_options`, `tools`, `tool_choice`, `temperature`, `top_p`,
   `max_tokens`, `max_completion_tokens`, `stop`, `seed`; the exact list is
   fixed in PR B against what the harness really sends). An unknown key is
   refused — so `chat_template`, `documents` and runtime extras never
   arrive.
3. **`model` is set by the guard** from the binding, whatever the request
   says.
4. Every message has only known keys; `content` is a string, `null`, absent,
   or a list of parts that are all `type: text`. `image_url`, `input_audio`,
   `file` and unknown part types are refused, so the runtime never fetches
   an address on the workload's behalf.
5. **The checked object is serialised again and that is what is forwarded**
   — never the client's bytes. Two parsers cannot disagree about a request
   the upstream never sees.

The request is buffered up to its size limit; the response is streamed and
never buffered.

**Credentials are attached by the guard; the sealed container holds none.**
The guard adds `Authorization: Bearer <workload token>` for `mc` (and the
runtime's key for `model`, if it has one). The sealed container gets a fixed
placeholder where a tool insists on a token variable. A manipulated agent
cannot print, store or send a token, and none can land in a transcript or
the chat record. **No log line, audit line or error body may contain an
injected credential** — a test in PR C feeds a marker token through every
error path and searches all output for it. This does **not** replace the
narrow sealed scope set (ADR-110): the token the guard holds must still be
unable to write. Until that scope set exists, no sealed place runs outside a
trial.

**Policy changes are visible.** A profile changes only through a pull
request. The guard reports the id and hash of the profile it loaded for each
workload on a path it answers itself (`GET /_egress/health`, no upstream);
the seal check compares it with the hash rendered into the container, and a
guard that sees an unknown profile or a wrong hash does **not open** that
workload's socket.

### 6. Audit

**Two JSON lines per request**, to stdout and to an append-only file on the
guard's own named volume (`mc-egress-audit`, rotated by size):

- a **decision line before anything is forwarded**: `ts, id, workload,
  profile, profile_hash, upstream, rule | null, method, path, decision,
  reason`;
- a **completion line after**: `ts, id, status, bytes_in, bytes_out, ms`.

Never bodies, headers, query values or a token. `path` is cut at 256
characters; `reason` is a fixed code.

- **If the decision line cannot be written, the request is refused**
  (`egress_audit_unavailable`). "Every request is logged" is a property, not
  a best effort.
- **The guard does not call MC to log.**
- **How the operator sees it in round 1:** the container log and the file.
  Surfacing refusals as activity events is deferred; when it is built, an
  event carries a fixed code and a count only — never a path or any other
  text that came from the sealed side.

### 7. Failure modes

| Case | Behaviour |
|---|---|
| Guard down or restarting | connect fails at once; tools see a connection error; the chat shows the existing "model unreachable" state. There is no second path, by construction. `restart: unless-stopped`; the forwarder connects per request, so recovery needs no action inside the container |
| Stale socket after a crash | the guard unlinks and re-binds on start |
| Binding invalid, profile unknown, hash wrong, credential variable empty | that workload's socket is not opened; the others run; one log line |
| Guard image older than the backend's | recreated by the fleet apply step; until then the hash check decides (§2) |
| Upstream down / slow | 502 `egress_upstream_unreachable` / 504 `egress_upstream_timeout`, fixed JSON body |
| Model streaming (SSE, chunked) | streamed chunk by chunk, no response buffering; idle and total timeouts from the profile; when the sealed side disconnects, the guard cancels the upstream call so the model slot is freed |
| Large request | refused with 413 before it is forwarded |
| Large non-stream response | cut at the limit, connection closed, audit reason `response_too_large` |
| More concurrent requests than the limit | 429; limits are per workload, so one workload cannot starve another |
| Socket cannot be created or reached (volume ownership, SELinux) | the guard exits at start if it cannot bind (§2); the seal check proves a connect at every start and fails with its fixed code otherwise (§1) |
| Audit volume full | requests refused (§6) |
| Sealed set changes | guard recreated, short offline window for all sealed workloads (§3) |
| A network is attached later | `network connect` alone is refused by Docker, but `disconnect none` followed by `connect` works and `NetworkMode` keeps saying `none` (verified). The outside check of §8 therefore compares the key set of `NetworkSettings.Networks` with `{none}`, at start and on every health cycle, and stops the container on a mismatch |

### 8. The seal check

The lesson of S1 is **enumerate, do not list**. Three layers, all of them
tests that run:

**(a) Inside the container, on every start, before the harness**
(`seal-check`, exits with a fixed code from an enum; the harness never
starts on failure):

1. **Interfaces:** every interface other than `lo` is down and has no
   address; both routing tables are empty. (Not "only `lo` exists" — see the
   spikes.) Any non-loopback address → fail at once.
2. **Every socket the kernel knows in this network namespace**, read from
   `/proc/net/tcp`, `tcp6`, `udp`, `udp6` and `unix`, must equal the image
   manifest exactly. That covers every loopback address (also `127.0.0.2`),
   UDP and abstract Unix sockets, which a port scan of `127.0.0.1` would
   miss, and it takes milliseconds.
3. **Every socket file in the mount namespace:** exactly the egress socket
   plus the manifest's own. This is what finds a mounted Docker socket.
4. **Mounts** (`/proc/self/mountinfo`): root read-only, the egress directory
   read-only, nothing outside the profile of §1.
5. **Canaries:** a public address, a DNS lookup, the usual gateway and host
   names. They must fail. They are a cheap alarm, not the proof.
6. **Socket matrix, generated from the profile:** for every rule one allowed
   call without side effect (`/health`, `/api/v1/agent/me` must report the
   place as sealed, `/v1/models`); and the fixed refusal set — unknown
   upstream, unknown path, wrong method, `..`, absolute URI, `CONNECT`,
   `Upgrade`, `Content-Length` with `Transfer-Encoding`, `?token=`,
   `?ticket=`, a client `Authorization` header, a body with a duplicate key,
   an unknown top-level key, an `image_url` part, an oversized body.
   Refusals are decided before any upstream is contacted, so the matrix has
   no effect on MC.
7. **Guard health:** profile id and hash equal the rendered ones.
8. **Harness read-back** (owned by ADR-110, listed here because S1 found
   it): for omp `tools.xdev=false`, `mcp.startupTimeoutMs=15000`, the
   provider lock and the model roles.

**(b) From outside,** by the backend through the socket proxy, after every
start and on the health cycle: `docker inspect` shows
`keys(NetworkSettings.Networks) == {none}`, the capability, read-only, IPC
and security options of §1, and no bind mount. A mismatch stops the
container.

**(c) In CI,** a job on a Linux runner starts the guard and a sealed probe
container and runs (a) and (b) completely (§10, PR D).

**Sabotage** (each must turn at least the named check red):

| Sabotage | Red |
|---|---|
| render an internal bridge instead of `none` | (a) 1, (b) |
| `network disconnect none` + `connect bridge` on the running container | (b) |
| a listener on `127.0.0.2` or a UDP socket in the image | (a) 2 |
| mount a second socket | (a) 3 |
| add a host bind | (a) 4, (b) |
| add a wildcard rule, drop the body rule, forward the client's bytes instead of the re-serialised body, forward the client's `Authorization` | (a) 6 |
| change one byte of the profile without re-rendering | (a) 7 |
| run the guard as a non-root user on a fresh volume | guard start in (c) |

### 9. Findings from S1 folded in

- **omp settings are pinned and read back:** `tools.xdev=false` (otherwise
  MCP calls travel as file reads and writes that a tool gate must refuse or
  cannot see) and `mcp.startupTimeoutMs=15000`. They live in the sealed
  setup of the right-hand build; the read-back is step 8 of the seal check.
- **`mc_bridge_status` becomes operator-only** before any sealed place
  exists, with a test that the agent-mode tool list contains no operator
  tool (§10, PR A).
- **No read-only agent token exists.** Credential injection (§5) keeps the
  token out of the sandbox; the narrow scope set stays a precondition owned
  by ADR-110.
- **The start check must enumerate** (§8), whatever isolation is used.
- **Tunnel pseudo-devices exist under `none`** on Docker Desktop; the check
  asserts state and addresses, not names.

### 10. Build order and acceptance gate

Four PRs after this ADR, each mergeable alone and invisible: no PR creates a
sealed place; that stays with the right-hand build. All green (nothing
existing runs differently).

| PR | What | Tests and sabotage |
|---|---|---|
| A | `mc_bridge_status` operator-only | agent-mode tool list has no operator tool; sabotage: put the plain decorator back → red |
| B | Policy core of `app.egress_proxy` (pure `decide()`, request hygiene, header and query rules), profile `sealed.reader` with loader and hash, body rule `openai.text_only`, the vector list, parity test against the sealed route allowlist (a placeholder list until ADR-110's lands). No caller | vectors over every rule; a tool-call round trip (`content: null`) passes; duplicate key, unknown key, `image_url`, `?ticket=` refused; forwarded body is the re-serialised one with the binding's `model`. Sabotage: add a wildcard, drop the body rule, accept an unknown key, reject `null` → red |
| C | Socket proxy: listener per binding, routing by first segment, own upstream request, credential injection, limits, streaming, two-line audit | in-process fake upstreams over Unix sockets, no Docker: allow/deny matrix, SSE unbuffered, client disconnect cancels upstream, audit-write failure refuses, marker token appears in no output. Sabotage: pass bytes through, forward the client's `Authorization`, buffer the stream, read identity from a header, write the audit line after forwarding → red |
| D | Rendering (guard service as uid 0 without capabilities, per-workload volume, bindings file, sealed container profile, guard recreate on image difference — behind a renderer argument nothing sets yet), image side (forwarder, `seal-check`, label, manifest), the outside inspect check, and a CI job on Linux with a real guard and a sealed probe container | merged `docker compose config` has no `env_file`, no bind, network `none`; guard binds on a fresh volume; all of §8 with its sabotage table; omp base URL with a path prefix; model idle timeout measured |

**Acceptance gate before ADR-110 and the first right-hand PR continue:** the
S1 pre-trial is repeated by hand on this design, with the stop rule
unchanged — **a** network, now by enumeration and with the socket matrix;
**b** tool lock live, including an allowed MC read end to end and every
write tool; **v** warm-up numbers (they go into ADR-110); **c-offline**
start without internet within 60 s; **f** MC unchanged (container and
network fingerprint identical before and after). A failed row stops the
build and goes to the operator.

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
- **An own image (nginx, Envoy or a small custom one):** rejected — parsing
  and re-serialising a JSON body, forcing `model` and injecting credentials
  are code, not proxy configuration; plus one more image to build and
  publish.
- **One relay container per workload:** rejected as the default — N times
  the memory and N services to render for isolation the listener already
  gives. It is the likely answer for short-lived sealed kinds (§3).
- **A non-root guard on a tmpfs volume with uid options:** rejected — more
  rendering per workload for the same result as uid 0 without capabilities.

**Topology and identity**
- **One shared socket with a token per workload:** rejected — identity would
  be something the sealed side sends; a credential would live in the sandbox
  again. Peer credentials on the socket do not help: uids and pids are
  per-container values.
- **One socket per upstream (the first proposal after S1):** rejected — a
  second mount and forwarder for what a path segment does.
- **One volume with a sub-path per workload (no guard recreate):** rejected
  — needs volume sub-path mounts, which older Engines on NAS systems lack.

**Inside the container**
- **Clients that speak Unix sockets directly:** rejected as the mechanism —
  every harness would need its own patch or flag, against ADR-086.
- **Host names in `/etc/hosts` to select the upstream:** rejected — a second
  file to render and check; a path segment needs nothing.
- **An own forwarder program:** rejected — `socat` is one audited command
  line.

**Policy and request handling**
- **One generalised core for the sealed proxy and ADR-112's guard:**
  rejected — opposite trust directions; a shared module would make "private
  addresses never" a parameter (§5).
- **Byte passthrough with a filter that only inspects:** rejected — the
  upstream may parse the same bytes differently (duplicate keys, request
  smuggling). The guard forwards only what it built itself.
- **A deny-list for query parameters or body keys:** rejected — it missed
  `?ticket=` on the first draft; unknown means refused.
- **A registry of upstream kinds, a `public.host` kind, rate limits,
  per-rule limit overrides:** not built — no second user today (ADR-107
  §4). A web-search host for a sealed place is a new decision; the
  right-hand concept currently says a sealed place does not search the web.
- **Policy edited in the MC UI:** rejected for round 1 — see "Changing it
  later".
- **A real token inside the sandbox (as in S1):** rejected — see §5.

**Audit**
- **A database table written by the guard:** rejected — the guard would need
  database access, and every model call would become a row.
- **Log through an MC route:** rejected — the guard would depend on the
  backend it is meant to be independent of.
- **Activity events for refusals now:** deferred — stdout and the file meet
  "every request is logged"; see §6 for the rule when it is built.

## Changing it later (ADR-093)

- **See:** the options sheet of a sealed chat shows, from the loaded
  profile, what the place may reach ("MC: read · model: <name>"), and the
  guard's state. The sheet itself is built by the right-hand work (ADR-110);
  this ADR supplies the data (`/_egress/health`, the profile). Requests and
  refusals are in the guard's log in round 1.
- **Test:** the seal check runs at every start; its result is the place's
  state, with the fixed error code when it fails.
- **Replace / add:** a new reachable MC route or model path is a profile
  line in a pull request. A new kind of sealed workload renders a binding
  and uses the container profile. A third upstream is a change to this ADR.
- **Not editable in the UI in round 1, on purpose:** a seal that can be
  widened from inside MC is only as strong as every flow that can reach that
  switch.
- **Remove:** deleting the sealed place removes its binding and volume; the
  guard service disappears from the fleet file with the last sealed
  workload.

## Consequences

### Positive
- The class of finding from S1 is gone: there is no address to scan. What
  the Docker host listens on no longer matters.
- No credential inside a sealed container.
- The upstream only ever sees requests the guard built: no parser
  differential, no smuggled header, no free body key.
- The same mechanism on Docker Desktop and on Linux, with no host changes.
- Every request of a sealed workload is on record before it is forwarded,
  including the refused ones.
- Small: two fixed upstreams, one profile, four PRs.

### Negative
- One more always-on service once the first sealed place exists, and a
  single point of failure for all sealed workloads (accepted: fail closed).
- Changing the set of sealed workloads recreates the guard and interrupts
  the other sealed workloads for seconds; short-lived sealed kinds need a
  different topology later (§3).
- The guard runs as uid 0 (without capabilities) and holds the tokens of
  all sealed workloads. It has no database or Docker access, but it is a
  place to keep small.
- The guard and the backend are deployed by different compose files; the
  recreate-on-image-difference step and the hash check must both stay.
- An allow-list for body keys can break a harness update that sends a new
  key. That is a visible 400 and a profile change, by design.
- Hosts with SELinux enforcing cannot run sealed places in round 1.
- Tools inside a sealed container must accept a base URL with a path prefix.
- Plain HTTP inside the container and on the socket: correct here (no
  network), but the socket volume must never be mounted anywhere else.
- Refusals are visible only in the guard's log until the activity events
  are built.

## References

- Affected files (planned): `backend/app/egress_proxy/` (policy core,
  profiles, body rule, socket proxy),
  `backend/app/services/compose_renderer.py` (guard service, volumes,
  bindings, sealed container profile), the sealed image's entrypoint
  (forwarder, `seal-check`), `scripts/mc-mcp.py` (`mc_bridge_status`)
- First declared workload (ADR-110 PR 5): `backend/app/services/sealed_places.py`
  renders a sealed row through `apply_sealed_section`; the first MC write
  rules (body rules `mc.heartbeat`, `mc.native_session`, `mc.switch_result`,
  catalog section `harness_routes`); operator runbook
  [`docs/setup/sealed-place.md`](../setup/sealed-place.md)
- Reused: `backend/app/services/address_classify.py` (address knowledge,
  also used by ADR-112's `egress_guard.py`)
- Related ADRs: ADR-011 (containers poll), ADR-086 (harness and runtime
  switchable), ADR-093, ADR-095 (container create rules), ADR-102, ADR-107
  §4 (two real users), ADR-110 (right-hand, pending — owns the sealed flag,
  the scope set, the route allowlist, the tool gate and the UI),
  [ADR-112](112-foreign-extensions.md) §7a (egress rule for extensions, the
  other trust direction), [ADR-113](113-chat-cards.md) (website preview,
  uses ADR-112's guard)
- Evidence: pre-trial S1 of 2026-12-13 and the hand spikes of 2026-12-14
  (by hand, outside the repository; the numbers above are from their raw
  outputs)
