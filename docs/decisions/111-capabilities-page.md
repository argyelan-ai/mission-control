# ADR-111 — Capabilities page: one registry, one writer, explicit lists

**Status:** Accepted (2026-12-12, operator decisions F1–F3 on the capabilities build plan) · unfreezes the skills page (product map `F-skills`) and renames it "Capabilities" · replaces ADR-016 key decision 5 ("`null` = all") with explicit lists · widens ADR-015 (a human may request; code kinds operator-only) · the approval contract is owned by the right-hand ADR (ADR-110, pending; see §7) · follows ADR-107 (registries before their entries) and ADR-093 (changeable in the UI) · leaves a seam for ADR-109 profiles
**Date:** 2026-12-12
**Scope:** Architecture/Direction · Frontend/Pages · Backend/API · Backend/Services · Security

> **Note (2026-12-15) — [ADR-110](110-right-hand-jarvis.md) has landed.** The approval contract §7
> points to is ADR-110 §8; it states the "fetch and pin before the card,
> never run" exception from its side. The install kinds move into the
> registry in the right-hand build's PR 3. Nothing in this ADR changes.

## Context

An agent can do more when it has *capabilities*: skills (text instructions),
CLI plugins and MCP servers (both are small programs). Today the skills page
manages them in three tabs with three write paths, and the operator found it
confusing. A review of the live code (`origin/main`, 2026-12-10) found more
than confusion:

1. **Anyone logged in could approve and write.** Resolving an approval and
   creating an MCP server with any command needed only a login, also as
   viewer. Since #1134 resolving in MC (`PATCH /approvals/{id}`) needs the
   operator role, creating or deleting an MCP server needs admin, and the
   per-agent MCP list needs the operator role. Still open: the quick-resolve
   link and the chat-channel buttons resolve an approval without any role
   check, and the other direct writes (plugin install/update/remove, skill
   content and install, the per-agent skill and plugin lists) still need
   only a login.
2. **"All" spreads new things silently.** The three per-agent fields
   `cli_skills`, `cli_plugins` and `mcp_servers` use `null` = all
   (ADR-016 key decision 5). Every agent left on `null` — and every newly
   created agent — receives each new capability without anyone deciding it,
   so an approval card that says "for agent X" is not the whole truth.
3. **Too many writers.** The three fields are assigned in more than ten
   places (user routes, the install executor, agent creation paths, a
   lead-agent route that sets other agents' plugins without approval). The
   old toggles restart container agents, which breaks a running chat.
4. **Code installs run on the server.** The MCP install path can clone a
   GitHub repository and run `npm install` / `pip install` with install
   scripts inside the backend, reads the command only after the download,
   and smoke-tests the new program inside the backend with the backend's
   whole environment (all MC keys).

A read registry for all three kinds landed with #1133
(`GET /api/v1/capabilities`, `services/capabilities.py`). The concept work
compared three page variants with pictures at 390 px and 1280 px: **A** one
list of everything with a detail page, **B** agents first ("what does this
agent have?"), **C** an assistant sentence box on top with a full
capability × agent table as an expert view. An independent design review
ranked B > A > C (C failed: the input box was louder than the title and
duplicated the operator's existing assistant).

## Decision

### 1. One page "Capabilities" — B as the entry, A as the content, C's table for experts

- One page, English label **Capabilities**; the German label comes from the
  German UI catalog (`frontend-v2/messages/de.json`), never hard-coded. The
  screen is never half English, half German.
- Tab **By agent** is the start (variant B): what waits for the operator on
  top, then the agents with a short count ("3 skills · 2 MCP servers"); a tap
  shows that agent's capabilities with switches and an honest "does not take
  effect here" with the reason.
- Tab **All capabilities** (variant A): everything installed, filtered by
  kind; a tap opens the detail page (who has it, source, version, history,
  view/edit the skill text).
- **Expert table** (variant C): capability × agent, in the ⋯ menu, from
  1024 px only. Not the default.
- **Not taken over:** C's own assistant box. The assistant for "find me a
  skill and install it" is the operator's right hand in the chat (ADR-110),
  otherwise MC would have two assistants.
- The nav entry keeps its id `skills` (ADR-107 §2.6); only the label
  changes. `/capabilities` is added next to `/skills`; `/skills` redirects
  only once the detail page can view and edit skill text (build plan P4b).
- When ADR-109 profiles land, "By agent" becomes "By profile": same screens,
  another word.

### 2. One registry

Every kind of capability is **one entry** in the registry in
`backend/app/services/capabilities.py` (`CapabilityKind`: id, agent field,
harness capability flag, whether the harness layer writes it for host
agents, `runs_code`, list function; catalog row `reg.capability.kind` in
`docs/extension-points.json`). The page and every consumer read the
registry; **no UI logic branches on a kind name or a harness name**.
Whether a capability takes effect for an agent comes from the harness
capability table (`harness_compat.py`) as `takes_effect` plus a fixed
reason code; the UI maps each code to a translated text.

### 3. One writer

`capabilities.set_selection(session, agent, kind, names, actor)` and
`set_enabled(…, name, enabled, actor)` (a thin wrapper) are the **only**
writers of `cli_skills`, `cli_plugins` and `mcp_servers` on existing agents.

- The write runs under a row lock on the agent, applies through the runtime
  appliers **without restarting the agent** (effect from the next chat
  start; the restart stays a button on the agent page), and writes one
  `install_log` row with the old list, the new list and the actor
  (`user:<id>` or `agent:<id>`). `install_log` has no actor column:
  the actor, and for a batch ("same as agent X") a shared `batch_id`, are
  stored inside `previous_state`; `requester_agent_id` stays the agent FK
  for agent actors.
- The install executor calls the writer instead of assigning fields; the
  old user PATCH routes become thin wrappers until their callers are gone.
- The lead-agent route that sets other agents' plugins without an approval
  is closed (403 with a pointer to the install request).
- A single switch is undone by flipping it back. List changes (pin, "same as
  agent X", remove, update) get a **Back** that restores the old list if the
  field still holds the new one, else 409.
- An AST ratchet keeps assignments to the three fields inside
  `capabilities.py` (a shrinking allowlist during the build).
- ADR-109 seam: when profiles land, only the writer's storage target
  changes.

### 4. Operator decisions F1–F3

**F1 — The operator's own switch needs no card.** When the operator, logged
in with role operator, turns a capability on or off for an agent, the tap
*is* the approval: applied at once, logged, undone by flipping it back.
Cards are for **everything new** (add, update) and for **everything an agent
or the right hand wants**. (Once ADR-109 §6 is built, an agent may take a
checked text skill from the local library into its own profile without a
card, with an inbox line and Back; until then that needs the card.)

**F2 — Adding programs is the operator's alone.**
- Only the operator adds a program (CLI plugin or MCP server), always
  through the one approval card with a red notice and the exact command or
  address. Agents and the right hand still cannot request program installs;
  they may request text skills.
- **Round 1 adds MCP servers only**, in exactly two forms (§6): an `https`
  URL of a remote server, or an npm package at an exact version.
- **No plugin add or remove in round 1.** Switching an already installed
  plugin on or off for an agent stays possible (F1).
- No separate "allow code capabilities" switch in Settings: the card plus
  the operator role are the lock.

**F3 — "All" is abolished.**
- Every agent that stands on `null` ("all") is **pinned** to the explicit
  list it effectively has today (rendered files byte-identical before and
  after; one log row per agent and field; Back per row).
- **New agents start with their template's lists.** The built-in templates
  carry no lists today, so new agents start practically empty; the page
  offers **"Same as agent X"** (copy all three lists of another agent in one
  tap, one batch, with Back).
- New capabilities reach only the agents the operator sends them to.
- If an agent stands on "all" again (after a Back or a restored backup), the
  page shows the pin notice again and every add card names that agent.

### 5. ADR-016 key decision 5 is replaced: explicit lists

ADR-016 key decision 5 ("identical allowlist semantics … `null` = backward
compat, all available") no longer holds:

- The three fields hold **explicit lists**. `[]` = none, `[...]` = exactly
  these.
- `null` is read as "all" only as a **legacy state until pinned**; it is not
  a value anyone writes. The writer refuses `null` except when undoing a pin.
- Every persisted agent-creation path writes explicit lists (payload list,
  the template's lists, or `[]`). A template field that is `null` (the
  default of `agent_templates.cli_skills`, `cli_plugins` and `mcp_servers`)
  is written as `[]` on creation, never carried forward as "all"; an AST test makes every `Agent(...)`
  constructor in `backend/app` pass the three fields (named non-persisted
  exceptions only).
- The read API reports how many agents are still on "all"
  (`agents_on_all`); adding an MCP server is refused while any agent is on
  "all".

The rest of ADR-016 (registry folder, render of `.mcp.json` per agent,
shared mount) stays; its key decision 4 (smoke test) is narrowed by §6.

### 6. Code installs (MCP servers, round 1)

Code kinds are operator-only and come in two forms:

- **`url`** — a remote MCP server, `https` only (`http://` refused). Any
  host is allowed; the card shows the full host and "data leaves this
  machine — answers reach the agent", and warns on a local-network host.
  Header *names* only on the card; nothing is started locally.
- **`npm:<package>@<x.y.z>`** — an exact version is required (no ranges, no
  `latest`). The package is **staged before the card** with
  `npm install --ignore-scripts` into a staging folder named by its tree
  hash; the hash is stored in the approval payload and checked again at
  execution (mismatch → refused). Execution moves the staged tree; it does
  not touch the network. The card says that sub-packages are not pinned and
  that packages needing an install script will not start.

For both forms:

- **No program start inside the backend.** The smoke test that ran a new
  server with the backend's environment is dropped for code kinds. MC cannot
  see today whether the agent starts the server, so card and detail page
  say "not checked — see the agent's first chat"; Back always works.
- **Refused:** GitHub sources for programs, anything that needs `pip` or a
  build step on the server, plugin installs (F2).
- Secret values are MC secrets (ADR-033); the manifest holds `secret:<NAME>`
  references resolved at render, never a value in the approval payload.
- Staging of rejected or expired cards is deleted; the previous server
  folder is kept for one generation so Back can restore it.

### 7. Approvals: the contract belongs to the right-hand ADR

This ADR does **not** define a second approval mechanism. The approval
contract — one registry on the existing extension point `approval.type`,
each entry `action_type, create_scope, payload_model, card(payload),
required_role, ttl, execute(session, approval, actor)`, one resolve gate for
all resolvers, no quick link or chat-channel button for registered kinds,
expiry = not executed, an interrupted execution is never repeated — is owned
by **the right-hand ADR (ADR-110, pending)**. When ADR-110 lands, it links
here and this section links there.

- The install kinds become entries of that registry; their card shape and
  the remaining install-specific pieces follow the right-hand build.
- Install requests already fetch and pin a source before the card (a text
  skill is pinned to a commit; §6 stages npm packages). That is the named
  exception to "no external call before the tap": fetch and pin, never run.
  ADR-110 states the exception from its side.
- Until the right-hand card exists, the existing install request card is the
  one card; it is shown on the capabilities page as well. At any time there
  is exactly one card for an install.

### 8. ADR-015 is widened

ADR-015 let only an agent (the lead) request installs, with the operator
approving in the inbox. Now:

- **A human may request.** The operator starts an add or update from the
  capabilities page; it creates the same kind of approval (requester = the
  user, no agent id), for one or more target agents as **one** approval with
  one log row per agent. Adding always names at least one agent, never
  "nobody".
- **Code kinds are operator-only** (§6, F2). On the agent route, installs
  stay limited to text skills; uninstall requests of any kind (skill, plugin,
  MCP server) stay allowed, because they remove code and still go through
  the card.
- **Update = a request that names what it replaces** (commit, version or
  URL), operator route only; it must equal what is installed, else 409. The
  plain-install guard "never overwrite" stays for everything else.
- **Remove from MC** = operator with confirmation; the folder moves aside so
  Back can restore folder and lists.
- ADR-015's "always through the inbox, no auto-approve" stays for everything
  new; F1 is not a request (the operator's own tap on an existing
  capability).

### 9. Build order

Small PRs, each with its own tests and sabotage probe: P0 this ADR → P1 read
registry (#1133, done) → F operator role on the direct write routes (partly
done in #1134) → P3a one writer → P3b pin "all" and explicit lists on
creation → P4a page "By agent" → P4b "All capabilities" + detail, `/skills`
redirects → P6a add text skills → P6b add MCP servers (P6a and P6b also
wait for the operator minimum on **all** resolvers — MC, quick-resolve link,
chat-channel buttons — which the right-hand build ships as its small first
PR; until then a non-operator can still resolve a card outside MC, so no
add flow ships) → P7a–c update,
remove + history, import/export → P8 expert table → P9 clean-up of old
routes and matrices. The card in the requesting agent's chat (P5) waits for
the right-hand build. No schema migration is planned: the actor and batch
id live in `install_log.previous_state` (§3); pinning (P3b) is a logged,
undoable data change.

## Alternatives

- **Variant A alone (one list as the start):** good detail page, but the
  operator thinks in agents ("the writer should be able to …"); B was the
  only variant where the first phone screen showed only what waits for the
  operator.
  → A kept as the second tab.
- **Variant C (assistant box + table as default):** failed the design review
  and would be a second assistant next to the right hand. → only the table,
  as an expert view.
- **Keep `null` = all:** cheapest, but every card would keep lying about its
  reach and every new agent would inherit everything. → rejected (F3).
- **A card for the operator's own switches:** more taps for no gain; the
  logged-in operator is the approver. → rejected (F1).
- **Allow plugin installs and GitHub MCP servers in round 1:** they download
  and build code on the server; the safe forms come first. → rejected for
  round 1 (F2).
- **A second approval path for capabilities:** two cards, two gates, two
  sets of tests. → rejected (§7).

## Changing it later (ADR-093)

- **View:** the capabilities page shows every capability, who has it,
  source, version, history and whether it takes effect per agent.
- **Test:** a switch takes effect from the next chat start; the agent's
  chat shows it. Code installs state "not checked" until then.
- **Replace / remove:** update (card "replaces version X") and remove, both
  with Back; switches flip back.
- **New kind:** one entry in the capabilities registry (and its catalog
  row), no page change.

## Consequences

### Positive
- One place, one registry, one writer, one card: what the card says is what
  happens.
- No silent spread of new capabilities; new agents start known.
- Toggles no longer break running chats.
- No unknown program runs inside the backend; code installs are pinned,
  staged and shown in full before the tap.

### Negative
- New agents start empty until "Same as agent X" or the operator's
  switches fill them.
- Switches take effect only from the next chat start.
- Pinning is a data change on every agent still on "all" (logged, with
  Back).
- Round 1 cannot add plugins or GitHub-hosted MCP servers.
- The approval contract depends on ADR-110, which waits for its pre-trial
  measurements; until then the existing install card stays the one card.

## References

- Affected files: `backend/app/services/capabilities.py`,
  `backend/app/routers/capabilities.py`, `backend/app/services/install_executor.py`,
  `backend/app/services/install_allowlist.py`, `backend/app/services/mcp_registry.py`,
  `backend/app/services/mcp_sync.py`, `backend/app/routers/skills.py`,
  `backend/app/routers/mcp_servers.py`, `backend/app/routers/cli_plugins.py`,
  `frontend-v2/src/components/shared/InstallRequestCard.tsx`, `docs/produkt/landkarte.yaml` (`F-skills`)
- PRs: #1133 (read registry `GET /api/v1/capabilities`), #1134 (operator-only
  approval resolve and MCP server writes)
- Related ADRs: ADR-015 (install approval flow, widened), ADR-016 (MCP
  registry, key decision 5 replaced), ADR-033 (secrets), ADR-093, ADR-107,
  ADR-109, ADR-110 (right-hand ADR, pending; owns the approval contract)
