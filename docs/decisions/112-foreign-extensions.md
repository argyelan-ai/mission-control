# ADR-112 — Foreign extensions (ADR-107 stage 2): no server code, a sandboxed frame, seven core services

**Status:** Accepted (2026-12-12, operator decisions E0–E12 on the stage-2 plan; E0 = way A is the operator's second yes required by ADR-107 §7) · amends ADR-102 principle 4 (no marketplace in round 1) · amends ADR-107 §1, §2 items 4 and 5, §3 and its open questions · declared exception to ADR-107 §4, with a dated review · supersedes the ADR-093 rejected alternative "a plugin system with third-party code loaded into MC" · will supersede ADR-065 (X publisher in the core) in full, but only in plan step 14, at parity (§14) · the approval contract is owned by the right-hand ADR (ADR-110, pending; see §8) · builds on #1137 (narrow session cookie, merged) and restates its rule (§16) · [ADR-114](114-sealed-egress.md) adds a separate proxy for sealed workloads (the other trust direction: a foreign client, fixed targets); it does not build or change the `egress_guard.py` of §7a and shares only the address constants of `address_classify.py` with it
**Date:** 2026-12-12
**Scope:** Architecture/Direction · Security · Backend/Services · Backend/API · Frontend/Shell · Frontend/Settings · Docs

> **Note (2026-12-15) — [ADR-110](110-right-hand-jarvis.md) has landed.** The approval contract of §8
> is ADR-110 §8 (the extension action becomes a kind of that registry); the
> rule for agent write routes that S7 follows is ADR-110 §5; the `inbox.card`
> contract is ADR-110 §8. Nothing in this ADR changes.

## Context

ADR-107 gave MC one registry per extension point and made built-in parts its
entries. Building blocks that do not come from this repository ("stage 2")
were left to their own ADR and a second operator yes.

The operator wants each installation to carry only what it needs, and wants
X (Twitter) installable instead of in the core. Today X lives in the core as
one agent-only flow:

- an agent calls `POST /api/v1/agent/x-posts` (scope `content:submit`) with
  text and up to four images (PNG/JPEG, 5 MB each) or one MP4 (512 MB) from
  the shared deliverables volume;
- the operator approves the inbox card (`x_post`, expires after 7 days);
- the core publisher posts with tweepy, four OAuth 1.0a secrets, chunked
  upload and a processing wait.

There is no operator composer. That flow must not be lost.

Open stores for agent skills and MCP servers have shipped malicious packages
at scale, including one that turned malicious after several clean versions.
So foreign packages get no server code. Every capability that needs server
code is one of a small, fixed set of core services. The core HTTP client that
runs declared calls is itself a target, so it has a hard egress rule (§7a).

## Decision

### 1. Term

A foreign building block is an **extension**; the German UI label is
*Erweiterung*. "Plugin" stays reserved for coding-CLI plugins. "Building
block" stays the umbrella term.

### 2. Package

A `.mcext` archive with:

- `manifest.json`;
- static UI files;
- optional skills (text);
- optional connection descriptions (data).

It contains **no server code, no container, no database schema and, in
round 1, no MCP server.**

### 3. Contributions

`contributes` accepts only extension points whose row in
`docs/extension-points.json` carries `open_to_extensions: true`. Round 1
opens exactly three:

- `nav.page`: one page, served at `/ext/<id>`.
- `palette.command`: an extension command can **only navigate to its own
  page**. Built-in entries have `run(ctx)`; extension entries have no code.
- `extensions.settings`: a **new** slot inside the core settings section
  "Extensions". MC draws the connection part, and the extension's own
  settings frame sits below it. `settings.section` stays the declared
  exception of ADR-107 §2 item 8 and is not opened.

`inbox.card` is **not** opened. Inbox cards for extensions are one core entry
("extension action"), drawn by MC (§8). Any other id is rejected at install.

**Absent = closed.** A catalog row without `open_to_extensions` is closed, so
other ADRs can leave the field out or set it to `false` with no schema
conflict ([ADR-113](113-chat-cards.md) keeps `chat.card` closed this way). The field is optional; this ADR adds it to the
catalog and to the guard in `backend/tests/test_extension_points_catalog.py`,
which pins the open set to the three ids above and `chat.card` as
explicitly closed. Opening a fourth needs an amendment of this ADR.

**Manifest strings** (names, labels, command titles, card titles):

- **Plain text only.** No markup or links are rendered.
- **Length:** a name is 1–32 characters, a label 1–40, a description at
  most 200.
- **Characters:** no control or bidi characters.
- **Reserved names are refused** (case-insensitive, in EN and DE): "MC",
  "Mission Control", "Settings", "System", "Admin", "Inbox",
  "Capabilities", the German UI labels of these names, and the names of
  built-in pages.
- **Prefix outside the extension's own page:** wherever such a string
  appears in navigation, Cmd-K, the inbox or the settings, MC prefixes it
  with "Extension ·" (DE "Erweiterung ·").

### 4. Isolation: the deliverable-view pattern, made stricter

- **Frame:** `<iframe sandbox="allow-scripts">`, without
  `allow-same-origin`, `allow-popups`, `allow-forms` or
  `allow-top-navigation`.
- **URL:** a signed, per-extension folder URL `/ext-view/<token>/…` with a
  TTL of 10 minutes. MC mints a new URL on every open and again when the page
  becomes visible after the TTL. State lives in S1, so a reload loses
  nothing. The view route never redirects.
- **CSP on every successful answer** (response header):
  ```
  sandbox allow-scripts; default-src 'none';
  script-src <ui-urls>; style-src <ui-urls>;
  img-src <folder-urls> data: blob:; font-src <folder-urls>; media-src <folder-urls> blob:;
  connect-src 'none'; frame-src 'none'; form-action 'none';
  base-uri <folder-urls>; frame-ancestors 'self'
  ```
  `<folder-urls>` lists `http(s)://<host>/ext-view/<token>/` for each
  accepted host; `<ui-urls>` names the UI sub-path `/ext-view/<token>/ui/`
  of the same hosts. Neither is ever `'self'`: `'self'` would be all of MC,
  and WebKit does not match it inside a sandbox. Unlike deliverables,
  `https:` is not allowed.
- **Every error answer** carries `sandbox; default-src 'none'`, `nosniff`,
  `no-referrer`, `no-store`.
- **Every successful answer** carries `nosniff` and a fixed `Content-Type`.
  The type comes from the package file list (UI files) or from the type MC
  recorded at ingest (S2 files); it is never sniffed and never taken from the
  request.
- **S2 files** are served under `/ext-view/<token>/_files/…`. That path is
  reachable only through `img-src` and `media-src`, never through
  `script-src` or `style-src`.
- **The frame navigating itself:** `location = …` or a meta refresh is
  blocked by the hosting page's `frame-src`. The MC-wide CSP (precondition 1)
  allows `frame-src` only for the `/ext-view/` and `/deliverable-view/`
  paths. This is the main anti-exfiltration control for the frame and is
  verified by the phone probe (plan step 0). Even if a navigation went
  through, a cross-site navigation into a frame does not carry the session
  cookie: only top-level document navigations do (`_cookie_allowed` in
  `backend/app/auth.py`).
- **Known residual channel:** WebRTC. WebKit has no CSP directive for it. The
  sandbox has no camera or microphone permission, but a data channel to a
  STUN/TURN host cannot be ruled out by CSP. It is accepted for round 1 and
  named in the install preview ("can send data out through WebRTC; MC cannot
  block this in the browser").
- **Header strip** drawn by MC: "Extension · name · version · source".

### 5. Message channel

A versioned JSON-RPC over `postMessage`. MC accepts messages only from that
frame's window and checks every call against the permissions and the
extension's state. Round 1 methods:

- `storage.get` / `set` / `list` / `delete`
- `files.put` (small files only, see S2), `files.list`, `files.url` (a URL
  inside this frame's folder, so the CSP allows it), `files.delete`,
  `files.pick` (opens MC's own picker and upload control)
- `inbox.propose`
- `action.request`, `action.schedule`
- `connection.status`, `connection.connect`
- `read.now`
- `ui.navigate`, `ui.toast`
- `ui.openExternal(url)`: only declared https prefixes, after a confirmation
  that MC draws

### 6. Core services: a closed list

| # | Service | Hard limits |
|---|---|---|
| S1 | Storage (key-value) | 5 MB, 1,000 keys per extension |
| S2 | File area | **Types:** PNG, JPEG, GIF, MP4 (core allow-list; the manifest may narrow it). The type is decided by magic bytes at ingest, not by the file suffix (today's `validate_media` checks only the suffix). **Sizes:** image 5 MB, GIF 15 MB, video 512 MB; 1 GB per extension. **Ways in:** `files.put` only up to 5 MB; anything larger only through MC's own upload control (`files.pick`), which streams to the backend; agent file references (S7). |
| S3 | Connection broker | §7 and §7a. **Caps:** a call count per action per day and per month (core default 50 per day and 500 per month per connection; the manifest may only lower them) next to the USD cap (E9). |
| S4 | Send queue | Daily maximum and minimum gap from the manifest. Core caps: 24 sends per day, a gap of at least 5 minutes. A thread counts as one send: the gap applies to its first item, later items follow their declared delay. Grace window: 20 minutes. |
| S5 | Media block | Per file: upload, then wait, then optional metadata (§7). At most 4 images, or 1 GIF, or 1 video per action. |
| S6 | Periodic read | Interval of at least 1 hour, at most 24 runs per day. A run is at most 5 calls; the core fills an `ownId[]` parameter in batches of the declared `maxIdsPerCall` (at most 100). Counts against both caps. |
| S7 | Agent proposal | `POST /api/v1/agent/extensions/{id}/proposals`, scope `extensions:propose`, body checked against a closed schema from the manifest. 64 KB body, 20 open proposals per extension, never sends. **File references:** up to the S5 limits, paths under the deliverable roots, checked like `validate_media` today (root containment, type, size, count). The core copies them into S2 at proposal time and hashes them into the card. **S7 is an agent write route:** it follows ADR-110's rule for agent write routes (scope, handling of sealed chats, the list of emit points) and is added to that list in the same PR. Every string from a manifest or a proposal is rendered as plain text wherever MC draws it. |

S4, S5 and S6 run in the `mc-worker` process, the Redis-locked singleton that
runs the background services. They do not run in `hooks.background_loops`,
which is API-only and dies with every API restart.

Each service has a row in `docs/extension-points.json` (S1 is the existing
`x.kv_store` row; S2–S7 are `ext.files`, `ext.connection`, `ext.send_queue`,
`ext.media`, `ext.read`, `ext.proposal`).

### 7. Declared calls: the hard limit

The manifest declares, for each connection, **actions** and **reads**, each a
fixed sequence of steps.

**Step kinds (closed list):**

- `request`: one HTTP call with an exact method and URL template, and a
  **closed** JSON Schema for the body (`additionalProperties: false` at every
  level, no free-form objects, explicit string lengths).
- `media`: a **core-owned block that runs once per attached file**, up to the
  S5 limit, with three parts:
  1. **upload**, `simple` (one multipart call) or `chunked` (init, append,
     finalize; segments of at most 8 MB);
  2. **wait**: polls one declared GET until a declared field holds a
     declared value, with at most 30 tries and 10 minutes.
     `absentMeansDone: true` covers media without a processing state
     (images);
  3. **metadata** (optional): one `request` whose body may use `$file.alt`.
     Its `when: "$file.alt"` is the one data-driven skip MC allows (no alt
     text, no call); it is not a general condition.

**Rules:**

- **No loops, no conditions, no expressions.** The per-file loop inside
  `media`, the item list of a thread (at most 25 frozen items, in order) and
  the S6 id batching are the only repetitions. All of them are core-owned and
  bounded.
- **Data flow** only by reference: `$input`, `$steps.<name>`, `$prev`,
  `$file`, `$own`.
- **ID provenance:** a field declared `ownId` accepts only ids MC recorded
  from this extension's own results. MC cannot know what a field *means*. So
  "never touches foreign posts" holds for fields declared `ownId`, and the
  install preview says which fields those are. The rule is proven for
  declared fields and stated by the publisher for the rest.
- **Every action is red** (approval required). Reads are yellow.
- **Undeclared calls** are blocked and logged. After three, the extension is
  disabled and a card appears. There is no generic `send:<host>`.
- **When this is not enough,** the function is not offered. At most a "post
  by hand" exit is shown. A new step kind or service needs an amendment of
  this ADR and two real users. Anything bigger is a first-party vertical
  (ADR-044).

### 7a. Egress rule (the broker is not an open HTTP client)

1. **Scheme and port:** `https` on port 443 only.
2. **Declared hosts only, for every URL.** Every URL in actions, reads, media
   blocks, OAuth and `ui.openExternal` must sit on a host declared for that
   connection (or in `external`). Further:
   - an IP literal is never a valid host;
   - MC's own host names (every name the installation answers to, and the
     callback host) are refused;
   - the client ignores proxy environment variables (`HTTP(S)_PROXY`,
     `NO_PROXY`).

   **Public addresses only, pinned:**
   - The broker resolves the host itself and checks **every** returned
     address.
   - It refuses loopback, the RFC 1918 ranges, link-local (including the
     cloud metadata address), the shared CGNAT range of RFC 6598 (which
     Tailscale uses), unique-local IPv6 (also used by Tailscale), multicast,
     reserved and unspecified addresses, IPv4-mapped forms of all of these,
     and any host that is not a DNS name with a public suffix (so no Docker
     service names and no `localhost`).
   - It connects to the checked address (TLS SNI and `Host` = the declared
     name), with no second lookup.
   - **A new module `backend/app/services/egress_guard.py`** does resolve,
     check and pin. It reuses the network constants of
     `backend/app/services/address_classify.py`. That module stays pure (no
     DNS, no exceptions) and keeps its display labels, because its callers
     use its "public" label for the devices and runtimes views. The guard
     adds the checks the classifier leaves out: multicast, reserved,
     unspecified, IPv4-mapped and `is_global`. Address knowledge still lives
     in one place.
   - **One guard for MC.** The website preview of
     [ADR-113](113-chat-cards.md) (chat cards; the preview itself waits for
     its own operator yes, K-E8) uses the same `egress_guard` and the same
     test-vector list. **Whoever lands first builds it**; the other only adds
     its policy. The policies may differ: here no redirects; there at most 3
     redirects, re-checked after each one. There is one implementation.
3. **No redirects.** A 3xx answer is a failed call; it is not re-checked or
   followed.
4. **Token binding:**
   - The bearer token is attached only to hosts in the connection's explicit
     `tokenHosts` list.
   - `oauth2.authorize`, `token` and `revoke` must sit on declared hosts. The
     authorization code, PKCE verifier and `client_secret` go only to the
     declared `token` URL.
   - A connection whose hosts span more than one registrable domain is shown
     red.
5. **Reads take no free-form input:**
   - Parameters are only `ownId` values or fixed values from the manifest.
   - The response must be JSON and at most 256 KB. Only JSON is stored in S1.
   - Actions take input only through their closed body schema, and only the
     operator's tap sends them.
6. **Every host is shown verbatim** at install and at every update ("talks
   to: api.x.com, x.com"; "opens: x.com/intent/post" for the `external`
   prefixes). A new host or prefix is a new permission.
7. **Merge gate for plan step 9: SSRF test vectors, each with a sabotage
   probe.** The literal addresses live in the guard's test file; the classes
   are: `http://`; a port other than 443; `localhost` and loopback (IPv4 and
   IPv6) and the unspecified address; one address in each RFC 1918 range;
   the link-local metadata address; an address in the RFC 6598 range; a
   unique-local IPv6 address; a multicast address; an IPv4-mapped loopback;
   a Docker service name (`db`, `redis`, `backend`); a public name resolving
   to a private address; DNS rebinding (first lookup public, second private:
   must not happen, because there is only one lookup); a 302 to a private
   address; a token sent to a host outside `tokenHosts`; a `token` endpoint
   on an undeclared host; a free-form parameter on a read; a non-JSON or
   300 KB read response.

### 8. Approvals: drawn by the core, binding the whole context

- An extension never draws an approval. MC renders the card through one core
  `inbox.card` entry. It shows the **whole frozen payload**: target account
  handle, every text, reply target, poll, alt texts, file previews and time.
  A "raw" view shows the exact request bodies.
- **The approval hash** covers the payload (texts, file hashes, time, chain),
  the extension id, the version's tree hash, the action id, the hash of that
  action's step definition, and the connection's account id. Any change
  voids the approval.
- **Update with queued items:** queued items of the old version are voided
  and come back as cards to approve again. They are never re-frozen silently.
- **Every approval is a row in `approvals`,** also when the operator taps in
  the extension's own page. There is one resolve gate and one history, as
  ADR-065 and ADR-111 §7 require. `extension_actions` is the execution queue
  and references that row. When ADR-110 lands, the kind becomes an entry of
  its registry. Until then the existing operator-only gate applies (no link,
  no chat-channel button).
- **Tap guard for page-written payloads:** the confirm sheet is drawn by MC;
  its button is live only after 1 second; only one sheet is open at a time;
  each extension may open at most 6 sheets per minute; no sheet opens while
  the frame has had focus for less than 1 second.

### 9. Protection against double sending

- S4 claims due rows with `FOR UPDATE SKIP LOCKED` in the singleton worker.
- **States:** `scheduled → sending → sent`, plus `late`, `missed`,
  `unknown`, `failed`, `blocked`, `cancelled` and `partially_sent`.
- **Approval hash** checked at claim time and again before the first call.
- **Remote ids:** each item's remote id is committed in its own transaction.
- **Lease, not age:** a running job renews `lease_until` every 30 seconds,
  including during a 512 MB upload or a 10-minute wait. A row becomes
  `unknown` only when its lease has expired, which means the worker died.
- **Reconcile:** if a `reconcile` read is declared, S4 runs it once. A remote
  post counts as "the same" when four things match: same account; same
  normalised text of the first item; created between claim time minus
  1 minute and now; same media count. Exactly one match gives `sent`. No
  match gives `failed`, and the card warns that the remote service may list a
  post late, so "send now" can create a duplicate; it offers "check again in
  5 minutes" first. More than one match is ambiguous and gives a card.
  `failed` after reconcile is never retried automatically; the card offers
  "send now" under the same approval.
- **Missed times:** within the grace window the item is sent and flagged
  `late`. After the grace window it is never sent automatically; a card
  offers "send now / discard". This includes re-enabling an extension after
  days.

### 10. Permissions

- **green:** `storage`, `files`, `inbox.propose`, `agent.propose`
- **yellow:** `connection:<id>`, `read:<connection>.<name>`
- **red:** `action:<connection>.<name>`, `schedule`, and any connection
  spanning more than one registrable domain

Never granted: session token, secrets, OAuth tokens, agent control, other
users' or other extensions' data. The install preview separates two lists.
"MC enforces" covers no other hosts, no undeclared calls, no keys, no agent
control. "Publisher states" covers meanings such as "no replies to foreign
posts", unless every field involved is declared `ownId`.

### 11. Lifecycle

- **Install, update, remove:** operator-only, through approvals with
  rollback. They are recorded in `extensions`, not in `install_log` (which
  needs a target agent).
- **Scope:** the whole installation. Each user decides placement through
  `nav.layout` (ADR-107 §5).
- **Arrives disabled** (E2).
- **Never auto-updated.** Each update shows a diff (version, hash,
  contributions, permissions, hosts, actions, reads). With more rights, the
  old version keeps running until the operator agrees (E3); with the same
  rights an update still needs a tap, and scheduled items need a new
  approval (E4).
- **Kill switch:** enforced on the server; it stops the channel and S4 to
  S7. One switch turns all extensions off.
- **Remove:** data is kept 30 days by default. Tokens are revoked (where a
  declared revoke URL exists) and deleted at once (E6).

### 12. Storage and backup

- **Unpacked packages:** under `mc_home()/extensions/<id>/<version>/` with a
  tree hash; the previous version is kept for rollback.
- **Extension data (S2):** under `mc_home()/extensions-data/<id>/`.
- **Rows:** `extensions`, `extension_kv`, `extension_files`,
  `extension_connections`, `extension_actions` and `extension_costs`.
- **Backup:** `backup.sh` already covers the database and the data home.
  Each extension can add up to 1 GB of files (S2) to every backup; the size
  shows in the extension's detail view.

### 13. Keys, client id and connections

- **Client id:** an admin enters `client_id` (and an optional
  `client_secret`) in the part of the settings that MC draws. It is stored in
  `secrets` (ADR-033). MC shows the exact callback URL.
- **Tokens:** stored in `extension_connections`, encrypted with the vault's
  Fernet key. No route returns them, and they appear in no log, agent or
  frame.
- **Refresh:** 10 minutes before a due action and on 401, single-flight under
  a Redis lock. A rotated refresh token is stored in the same transaction. On
  failure the connection becomes `needs_reconnect`, due items become
  `blocked`, and a card appears.
- **Key rotation:** the master key cannot be rotated today. That is the same
  limit as the vault, and a future rotation must include this table.
- **OAuth return:** bound to a single-use `state` (Redis, 10 minutes, user
  id), not to the cookie. A "back to the app" page follows.
- **Round 1:** one account per connection per installation, connected by an
  operator (E5). The row stores `connected_by_user_id`.

### 14. Parity gate for X leaving the core (E11)

The core X code is removed (plan step 14) only when the X extension,
installed from outside the repository, has done all of this on a test
account:

1. an **agent draft with 4 images** through S7, approved and posted;
2. an **agent draft with 1 video** through S7, approved and posted;
3. a text post from the extension's page;
4. a scheduled post through S4;
5. a crash during a video upload, survived by the lease (no second post);
6. a reconcile after a killed worker.

Otherwise the operator gives an explicit waiver, recorded in the step-14 PR.
The commit before step 14 is tagged `pre-x-core-removal`. Until then the core
path stays, and the two never post for the same approval. ADR-065's status
flips to "Superseded by ADR-112" in that PR, together with its row in
`docs/decisions/README.md`.

### 15. One door

Extensions are a tab "Extensions" on the capabilities page (ADR-111). They
are installation-wide, so they are **not** a `CapabilityKind`. Bundled skills
go through ADR-111's single writer, with `source: extension:<id>`.

### 16. The session cookie is not a precondition (E12, relation to #1137)

**Decision:** stage 2 keeps the narrow cookie of #1137 and states the rule
itself, so it does not depend on the PR text. The HttpOnly session cookie
authenticates **only** GET/HEAD requests on stream routes (route template
ending in `/stream`) and on an explicit allowlist of file routes
(`COOKIE_FILE_ROUTES` in `backend/app/auth.py`), and never a cross-site
subrequest. Every other route needs the bearer header, and the token stays in
`localStorage` for now. The earlier plan to move the whole session into the
cookie is not part of this ADR.

**Why:**

- **A foreign frame cannot use either credential.** It runs in an opaque
  origin, so it cannot read MC's `localStorage` and cannot add a header. Its
  subrequests are cross-site, and the cookie is refused for them
  (`_cookie_allowed`). With `connect-src 'none'` it cannot send fetch or XHR
  at all.
- **A wider cookie would add ambient authority.** #1137 narrows the cookie on
  purpose: an `<img src="/api/v1/…">` in an agent answer rendered inside MC's
  own page is a same-origin GET and would otherwise run as the operator.
  Moving the session into a cookie for all routes would bring that threat
  back, and `Sec-Fetch-Site: same-origin` does not stop it.
- **The `localStorage` token protects against a different risk:** script
  running in MC's own origin (XSS in MC pages). That is a general hardening
  goal with its own trade-offs, not a stage-2 precondition.

**What would make the cookie move necessary** (each needs its own ADR):

- any foreign or agent-written script running in the MC origin (rejected
  here);
- a measured XSS path in MC pages that the MC-wide CSP (precondition 1)
  cannot close;
- a browser or phone shell in which the bearer header cannot be sent.

If it ever comes, it must keep #1137's rule: the cookie never authenticates
element destinations (`Sec-Fetch-Dest` `image`, `script`, `style`, `font`,
`iframe`) outside the file allowlist, and #1137's tests are amended in the
same PR.

### 17. Operator decisions E0–E12 (2026-12-12)

| # | Question | Decision |
|---|---|---|
| E0 | Build stage 2 now (second yes, ADR-107 §7)? | **Yes, way A** (this ADR). Way B (X as a built-in vertical) stays the fallback; the dated review (below) keeps the choice honest. |
| E1 | Word | **Extension** (DE *Erweiterung*) |
| E2 | Arrive disabled? | **Yes** |
| E3 | Update with more rights | **The old version keeps running** until the operator agrees |
| E4 | Update with the same rights | **A tap is needed**; scheduled items need a new approval |
| E5 | For whom? | **The whole installation, one account per connection** |
| E6 | Data after removal | **Kept 30 days**; tokens deleted at once |
| E7 | Sources | **A file or an https URL with a pinned hash**; no store |
| E8 | MCP servers in extensions | **Not in round 1** |
| E9 | Cost cap | **10.00 USD per month plus a fixed call cap** (the USD figure is an estimate) |
| E10 | X extension public? | **Yes**, without account names |
| E11 | Removing X from the core | **Only at parity** (§14), including agent drafts with images and with video |
| E12 | Move the login into the cookie? | **No**; #1137 stays as it is (§16) |

### Manifest sketch

```json
{
  "id": "x-posts",
  "name": { "en": "X posts", "de": "X-Posts" },
  "version": "1.0.0",
  "publisher": "example",
  "mcApi": "1",
  "contributes": {
    "nav.page": [{ "id": "x-posts", "entry": "ui/index.html", "icon": "send", "placement": "more" }],
    "palette.command": [{ "id": "x-posts.open", "label": { "en": "Open X posts", "de": "X-Posts öffnen" } }],
    "extensions.settings": { "entry": "ui/settings.html" }
  },
  "permissions": ["storage", "files", "inbox.propose", "agent.propose", "connection:x",
                  "read:x.recent", "read:x.metrics", "action:x.post", "action:x.delete", "schedule"],
  "files": { "types": ["image/png", "image/jpeg", "image/gif", "video/mp4"] },
  "schedule": { "maxPerDay": 4, "minGapMinutes": 60 },
  "limits": { "callsPerDay": 20, "callsPerMonth": 300 },
  "proposals": { "schema": "schemas/draft.json", "files": true },
  "external": ["https://x.com/intent/post"],
  "connections": {
    "x": {
      "hosts": ["api.x.com", "x.com"],
      "tokenHosts": ["api.x.com"],
      "oauth2": { "authorize": "https://x.com/i/oauth2/authorize", "token": "https://api.x.com/2/oauth2/token",
                  "revoke": "https://api.x.com/2/oauth2/revoke",
                  "scopes": ["tweet.read", "tweet.write", "users.read", "media", "offline.access"], "pkce": true },
      "actions": {
        "post": { "costHintUsd": 0.015, "steps": [
          { "name": "media", "kind": "media", "files": "$input.files",
            "upload": { "mode": "chunked", "init": "https://api.x.com/2/media/upload/initialize",
                        "append": "https://api.x.com/2/media/upload/{id}/append",
                        "finalize": "https://api.x.com/2/media/upload/{id}/finalize" },
            "wait": { "url": "https://api.x.com/2/media/upload?media_id={id}", "field": "data.processing_info.state",
                      "until": ["succeeded"], "fail": ["failed"], "absentMeansDone": true },
            "metadata": { "method": "POST", "url": "https://api.x.com/2/media/metadata",
                          "body": { "$ref": "schemas/alt.json" }, "when": "$file.alt" } },
          { "name": "tweet", "kind": "request", "method": "POST", "url": "https://api.x.com/2/tweets",
            "body": { "$ref": "schemas/post.json" }, "ownId": ["reply.in_reply_to_tweet_id"] }
        ]},
        "delete": { "steps": [
          { "kind": "request", "method": "DELETE", "url": "https://api.x.com/2/tweets/{id}", "params": { "id": "ownId" } }
        ]}
      },
      "reads": {
        "recent":  { "url": "https://api.x.com/2/…/tweets", "role": "reconcile" },
        "metrics": { "url": "https://api.x.com/2/tweets?ids={ids}&tweet.fields=public_metrics",
                     "params": { "ids": "ownId[]" }, "maxIdsPerCall": 100, "minIntervalHours": 24 }
      }
    }
  }
}
```

X paths (the own-timeline path of `recent` is elided), scopes and prices
are illustrative and are verified in the X extension's acceptance test
(plan step 13).

## Exception and review (ADR-107 §4)

S2 and S4–S7, the `open_to_extensions` field and `extensions.settings` are
new extension points with one real user (X). This is a declared exception to
ADR-107 §4, because a second user cannot exist before the mechanism exists.

- **Marker:** each of these catalog rows carries `"exception": "ADR-112"`.
  The `open_to_extensions` field is reviewed together with
  `extensions.settings`: if every open point but the two stage-1 registries
  goes, the field goes too.
- **Trigger:** a row with that marker that is built (status `registry` or
  `hook`) must carry `"review_by": "<date>"`, and a guard in
  `backend/tests/test_extension_points_catalog.py` fails once that date has
  passed, unless the row is renewed with a reason or the service is removed.
  This follows PRINCIPLES §3 rule 6 (crutches carry an expiry). The target is
  six months after the first extension ships. Because the rows are built
  before that, the PR that builds a row sets its own merge date plus six
  months, and the step-13 PR (X acceptance) moves every `review_by` to its
  own merge date plus six months.
- **A "second user"** is a second extension listed in
  `docs/extensions-known.json`, or a built-in part. That file lists, per
  extension, its id, status (`planned` or `shipped`), public https source URL
  (required once `shipped`), the open extension points it contributes to and
  the services it uses; the same guard checks it (valid JSON, unique ids, an
  https source for shipped entries, every contribution an open point, every
  service a catalog row). It starts with X as `planned`. Extensions that live
  only on someone's installation are invisible to the repository and do not
  count.
- **Who decides:** the red test forces a decision, not a removal. Removing a
  service X depends on is an **operator decision** (direction and data).
- **Cost of the fallback, stated honestly:** after step 14 the core X code,
  tweepy and the OAuth 1.0a keys are gone, and X data lives in extension
  tables. "X returns as a built-in vertical" is then a **rebuild plus a data
  migration**, not a revert. The tag `pre-x-core-removal` is the starting
  point.

## Preconditions

These must be merged before any foreign frame ships:

1. **A CSP on all MC pages,** with `frame-src` only for the view paths. Today
   Caddy sets only an `img-src` policy (#1137). It must keep the single-file
   HTML previews (`srcdoc`, which inherit the page CSP) working, or move them
   to the folder view first. Next.js inline scripts get nonces or hashes. The
   live `Caddyfile.local` (not in git) is changed by hand, and rolled back by
   hand too.
2. **`inbox.card` as a registry** (the stage-1 item of ADR-107 §3, still
   `hardwired` in the catalog). The hardwired `x_post` branch in
   `ApprovalCard.tsx` becomes its first entry. The **contract owner is
   ADR-110**. Whoever comes first builds the registry (plan step 4 here, or
   the right-hand build's request card); the other only adds entries. The
   entry shape stays minimal, so ADR-110 can adopt it as `card(payload)`.
3. **The phone probe** (plan step 0) passes §4 on a real home-screen app: a
   frame self-navigation is blocked by `frame-src`; pages opened as their own
   tab run with an opaque origin; folder-URL images, fonts and scripts load
   without `'self'`; the channel works; a 512 MB file can be picked; the
   OAuth return works against a local OAuth stub (no X developer app needed;
   the real X return is part of step 13).
4. **The frontend registries accept runtime entries:** a runtime
   building-block source and `subscribe()` (`registry.ts` has `register()`
   but no `subscribe()` today).

## Build order

Plan steps (not GitHub numbers). Colour: green = cannot break anything, yellow = changes behaviour and reverts cleanly, red = touches data, deploy or outbound sending.

| Step | What | Colour |
|---|---|---|
| 0 | Phone probe (throw-away branch, no merge) | green |
| 1 | This ADR, its amendments, the catalog fields and guards, `docs/extensions-known.json` | green |
| 3 | CSP on all MC pages (precondition 1) | yellow/red |
| 4 | `inbox.card` as a registry (precondition 2) | yellow |
| 5 | Migration: the six core tables | red |
| 6 | Lifecycle and the `/ext-view/` route | red |
| 7 | Frame, channel and runtime registries (precondition 4) | yellow |
| 8 | Tab "Extensions" and the `extensions.settings` slot | yellow |
| 9 | Connection broker (S3) and egress guard (§7a); merge only with the SSRF vectors green and sabotaged | red |
| 10 | Send queue (S4) with lease and reconcile | red |
| 11 | File area and media block (S2, S5) and MC's upload control | red |
| 12 | Periodic read (S6) and agent proposals with files (S7) | red |
| 13 | X extension in its own public repository; acceptance on a test account (under 1 USD) | green for MC |
| 14 | X out of the core, only at parity or with a waiver (§14) | red |

Steps 3 and 4 may run in parallel. From step 5 on: one migration at a time.
Step 2 (the former cookie move) is dropped (E12). If the phone probe fails,
steps 5–14 are re-planned before any is built.

## Alternatives

- **X as a built-in vertical; stage 2 parked (way B).** No new core services
  and full function at once, but not installable later. Rejected by E0; it is
  the fallback if the review finds no second user.
- **JSON calls plus key-value storage only.** Small, but loses media,
  scheduling, metrics and agent drafts. Rejected.
- **Session fully in a cookie as a precondition.** Adds ambient authority
  against #1137's threat model and gives foreign frames nothing (§16).
  Rejected (E12).
- **MCP-only extensions** (no phone page, no card); **container extensions**
  (a foreign program on the server); **a generic `send:<host>`** (the key
  reaches everything); **loops or conditions in manifests**; **an open store
  and auto-updates.** Rejected.

## Changing it later (ADR-093)

- **View:** Capabilities › Extensions lists every extension with state,
  version, source, hash, permission colours, hosts and running work; the
  install and update previews show every host, action and read verbatim.
- **Test:** an extension arrives disabled; the operator enables it and
  connects its account in Settings › Extensions; a connection shows its
  state.
- **Replace / remove:** update (diff, a tap, more rights need a yes), roll
  back to the kept version, disable, the kill switch for all, remove (data
  kept 30 days, tokens deleted at once).
- **Placement:** each user places an extension's page through Settings ›
  Navigation like any page.

## Consequences

### Positive

- An installation carries only what it needs; X becomes installable.
- No foreign code runs on the server; every outbound call is declared, shown
  before install and checked against the egress rule.
- Later integrations reuse the same services instead of new core code.
- The core gains one SSRF guard that other features (the ADR-113 website
  preview) share.

### Negative

- The core gains seven services, a view route, a channel, a settings slot and
  an egress-checked HTTP client. Four of the services exist only because of
  X today; the review date keeps them honest.
- Only what seven services, two step kinds and the egress rule allow is
  possible. WebRTC is a named residual channel.
- X must be reconnected once (OAuth 2.0). For one release the old agent route
  answers with a pointer to S7.
- After step 14, going back is a rebuild plus a data migration.

### Removal list for step 14 (checked against the code)

- **backend:** `services/x_publisher.py`; `routers/x_posts.py` and its
  `main.py` include; `_handle_x_post_resolution` and the `x_post` entries in
  `routers/approvals.py`; `x_post_resolved_hooks` in `verticals/hooks.py`;
  the four `provider: "x"` secret templates in `routers/secrets.py`;
- **frontend:** `XPostApprovalCard.tsx`, its branch in `ApprovalCard.tsx`,
  the check in `task/detail/TaskApprovalCard.tsx`, `XPostApprovalPayload` in
  `lib/types.ts`; the `en.json`/`de.json` texts;
- **dependencies and generated files:** `tweepy` in `pyproject.toml` and
  `requirements.lock`; `openapi.json`;
- **docs and tests:** the `hook.x_post_resolved` catalog row; the tests and
  docstrings.

The agent read token `x_api_bearer_token` (`routers/internal.py`) stays.
ADR-044 verticals stay the way to add first-party server code; ADR-107 §5 is
unaffected.

## References

- Amended: ADR-102 principle 4, ADR-107 §1, §2 items 4 and 5, §3 and its open
  questions; superseded in part: ADR-093 (one rejected alternative); to be
  superseded at step 14: ADR-065.
- Related ADRs: ADR-022 (data home), ADR-033 (secrets), ADR-044 (verticals),
  ADR-090 (phone), ADR-107, ADR-110 (right-hand ADR, pending; owns the
  approval contract), ADR-111 (capabilities page),
  [ADR-113](113-chat-cards.md) (chat cards; `chat.card` stays closed to
  extensions; its website preview shares `egress_guard`).
- PRs: #1137 (narrow session cookie, `img-src` CSP).
- Catalog: `docs/extension-points.json` (fields `open_to_extensions`,
  `exception`, `review_by`), `docs/extensions-known.json`; guard
  `backend/tests/test_extension_points_catalog.py`.
- Code today: `backend/app/routers/x_posts.py`,
  `backend/app/services/x_publisher.py` (`validate_media`, `post_media`),
  `backend/app/routers/approvals.py`, `backend/app/routers/deliverable_view.py`
  (the CSP pattern), `backend/app/services/address_classify.py`,
  `backend/app/auth.py` (`_cookie_allowed`, `COOKIE_FILE_ROUTES`),
  `backend/app/verticals/hooks.py` (`background_loops`),
  `backend/app/services/scheduler.py` (worker lock),
  `frontend-v2/src/extensionPoints/registry.ts`,
  `frontend-v2/src/components/inbox/ApprovalCard.tsx`, `Caddyfile`.
- [PRINCIPLES.md](../PRINCIPLES.md) §1 principle 4, §3 rules 5 and 6;
  [ROADMAP.md](../ROADMAP.md) stage 4.
