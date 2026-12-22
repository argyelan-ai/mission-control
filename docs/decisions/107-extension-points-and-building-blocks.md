# ADR-107 — Extension points and building blocks: one registry per place, built-in parts are entries (stage 1)

**Status:** Accepted (2026-12-04, operator decisions 2026-12-01 and 2026-12-04) · carries ADR-093 §4 into the UI · stage 1 of ADR-102 principle 4 · amends ADR-102 principle 1 (the default menu stays chat, models, knowledge; the user may compose their own) · does not change ADR-093's rejection of third-party code · §3 amended by ADR-113 (the hardwired place `chat.teammate` becomes the registry `chat.card`) · §1, §2 items 4 and 5, §3 and the open questions for the stage-2 ADR amended by [ADR-112](112-foreign-extensions.md) (2026-12-12, the second operator yes of §7: *extension* means an installable `.mcext` package that does not come from this repository, text-only bundles included; an entry with `source: "extension"` carries literal `en`/`de` labels from its manifest, an icon from a fixed lucide allow-list and a `permissions` field and runs with exactly those rights, full rights hold only for `source: "builtin"`; `BuildingBlockMeta.source` becomes `"builtin" | "extension"`; moving the login token into an HttpOnly cookie is not a stage-2 precondition, the CSP and the permission model stay preconditions) · §4 has a declared, dated exception in ADR-112
**Date:** 2026-12-04
**Scope:** Architecture/Direction · Frontend/Shell · Frontend/Chat · Frontend/Settings · Docs

> **Note (2026-12-15) — [ADR-110](110-right-hand-jarvis.md).** The right-hand build follows
> "registries before their entries" for three places: `approval.type` is
> promoted from a hook to a registry (ADR-110 §8 owns the entry contract),
> and the request card is one entry each in `chat.card` and `inbox.card`.
> The sealed-place view is an entry of `chat.panel`. Nothing in this ADR
> changes.

## Context

ADR-093 §4 says: providers, harnesses and recipes are entries in a registry,
never a new branch in shared code. ADR-102 principle 4 says: a slim core,
everything else is a module with a fixed interface. Neither says what that
interface is for the user interface, and the UI does not follow the rule:

- The list of chat side panels exists four times (header buttons, the phone
  ⋯ sheet, the sessions page's title chain and its render branches). The
  phone copy has already drifted: it does not know the group result panel.
- Menu pages, Cmd-K commands, settings section bodies, chat event renderers
  and inbox cards are fixed lists or `if` chains. One more of a kind means
  editing two to four places.
- The backend already has the right shape in several places
  (`config_checks.register`, `HOST_ADAPTERS`, the hook lists in
  `backend/app/verticals/hooks.py`), but four of the ten hook lists have no
  user in the repository.

A full read of the code found 101 places where something can dock; 34 work as
a registry or hook today, 55 are hardwired, 7 are missing and 5 are closed on
purpose. The catalog is `docs/extension-points.md`.

The operator decided on 2026-12-01 that MC grows through extension points,
that built-in features hang off the same registries as later foreign parts,
and that the user composes the main navigation in Settings. On 2026-12-04
the operator removed the phone's bottom dock (#1092), so the phone drawer and
the desktop column show the same rows from one list. This ADR records these
decisions before the files change (ROADMAP update rule 2) and is the
motivating ADR for the PRINCIPLES edits in the same PR.

## Decision

### 1. Words

- **Extension point:** a fixed, named place in MC where entries register.
  Its id is dotted English, e.g. `chat.panel`, `nav.page`.
- **Building block:** a named set of entries in one or more extension
  points. Built-in features are building blocks with `source: "builtin"`.
- Code, docs and file names use these two terms
  (`frontend-v2/src/extensionPoints/`, `docs/extension-points.md`). The
  German UI labels are "Andockstelle" and "Baustein"; they appear only in the
  German UI catalog. Not used for this, because the words are taken:
  *plugin* (coding-CLI plugins per agent), *extension* (the `.mcext`
  bundle), *module* (a backend vertical, ADR-044).
- **A module in the sense of ADR-102 principle 4 is a package of one or more
  building blocks.**

### 2. One registry per extension point; built-in parts are entries

1. Consumers read only through the registry (`all()` / `get()`). No consumer
   keeps its own list of ids; no `switch` / `if` over ids. Each registry has a
   test that registers a dummy entry and finds it on every surface of that
   extension point.
2. Built-ins register at module load, in the registry's own file, through the
   same `register()` any later source would use.
3. A duplicate id throws. An unknown building-block id throws. An entry of a
   disabled building block (build flag off) is skipped silently, so a
   stripped vertical leaves no entry and no dead button.
4. Labels are i18n keys that exist in `en.json` and `de.json`; a test walks
   every registry. Icons are lucide components; no colour per building block.
   *(Amended 2026-12-22 by [ADR-118](118-style-a.md) §4: on a screen that
   has moved to the look "Style A" the icon is a Tabler component; still no
   colour per building block.)*
5. Gates are data: the building block's `enabled` (build flag), `adminOnly`
   where the extension point defines it, `chatKinds` for panels. Nothing else
   in stage 1: no `when` callback, no permissions field. Built-in code is
   reviewed in the repository and runs with full rights.
6. Stored ids (an open panel, a navigation layout) are checked against the
   registry on read; unknown ids are dropped, missing ids get their default.
7. Content drawn from a registry entry sits inside an error boundary: a
   broken entry shows one quiet card with "Reload"; the page keeps working.
8. Each registry lives in `frontend-v2/src/extensionPoints/<name>.ts(x)` and
   is listed in `extensionPoints/index.ts`; a test fails when a registry is
   not listed. Declared exception: `settings.section` stays the data list in
   `components/settings/sections.ts`; new sections get their body from a map,
   and the legacy body chain may only shrink (ratchet). It moves onto the
   registry when that chain is gone.
9. One registry module per extension point, not one manifest object that
   imports everything.

### 3. The contract and the stage-1 extension points

The shared core is `frontend-v2/src/extensionPoints/types.ts` and
`registry.ts`: a `Label` (`key` + English `fallback`), a `BuildingBlockMeta`
(`id`, `name`, `source: "builtin"`, `enabled`), an `EntryBase` (`id`,
`buildingBlock`, `label`, `icon`, `order?`) and
`createRegistry<T>(extensionPointId)` with `all`, `get`, `has` and `register`
(returns "unregister"). The full types are in `docs/extension-points.md`.

Built in stage 1, one PR each:

| Extension point | What docks there | Files |
|---|---|---|
| `chat.panel` | a side panel next to the chat, with its header button and its row in the phone ⋯ sheet | `extensionPoints/chatPanels.tsx` |
| `nav.page` | a page with a menu entry; feeds the main navigation, More and Cmd-K | `extensionPoints/navPages.ts` |
| `nav.main` | the user's layout of the main navigation (one order for desktop column and phone drawer) | `lib/navLayout.ts`, user setting `nav.layout` |
| `palette.command` | a command in Cmd-K | `extensionPoints/paletteCommands.ts` |
| `settings.section` | a section in Settings (declared exception, §2.8) | `components/settings/sections.ts` |
| `chat.event` | how a chat event kind is drawn; unknown kinds show one quiet row at the verbose detail level | `extensionPoints/chatEvents.tsx` |
| `inbox.card` | a card per approval type; unknown types keep the generic card | `extensionPoints/inboxCards.tsx` |

The backend extension points are the existing hook lists in
`backend/app/verticals/hooks.py` (a vertical appends in `register(app)`, the
one runner logs and swallows errors, core never imports a vertical). Stage 1
adds only a read-only description of them for an admin overview.

### 4. A new extension point needs two real users

A new extension point is added only when two real users exist in the
repository (built-in entries count), and every PR that adds or changes one
updates `docs/extension-points.json` in the same PR (guard:
`backend/tests/test_extension_points_catalog.py`).

### 5. "Off" and the navigation

- Built-in building blocks have **no on/off switch**. A switch on a built-in
  part would be half off (backend hooks and loops keep running); the real off
  switch is the build flag. Settings › Building blocks only shows what docks
  where.
- **Settings › Navigation** lets each user place each page: *in the
  navigation*, *under More* or *off*. "Off" removes only the menu entry; the
  route, Cmd-K and the backend keep working.
- Chat is required: it may be moved, never hidden. The inbox may be moved but
  not switched off (approvals arrive there). Settings is not listed (nobody
  can lock themselves out of the page that undoes it). Frozen pages are not
  offered.
- At most six entries in the main navigation (chat plus five), not counting
  More and Settings. The default stays chat · models · knowledge, and
  "Reset" restores it.
- Cmd-K finds every registered page, whatever its placement.

### 6. Storage

Per-user choices (the navigation layout) live in the existing `user_settings`
table under one key, through the existing settings routes. No migration.
Two devices writing different layouts: the last write wins. Installing
something for the whole installation would be an operator-level matter
(`app_settings`) and belongs to stage 2.

### 7. Stage 2 is not decided here

Foreign building blocks — code that does not come from this repository — are
a named goal (ADR-102 principle 4), not a decision to build. Allowing them
needs **its own ADR and a second operator yes**. Until then ADR-093's
"rejected for now" holds unchanged. Nothing else about stage 2 is binding in
this ADR.

### Open questions for the stage-2 ADR (not binding)

- Technique: the stage-1 plan recommends a sandboxed frame with a message
  channel (the pattern MC already uses for agent-written HTML) over foreign
  script in the MC origin or an own script sandbox.
- Likely preconditions: the login token out of `localStorage`
  (`frontend-v2/src/lib/authToken.ts`) into an HttpOnly cookie; a content
  security policy for MC pages; a permission model.
- Updates (pinned versions, a new approval for more rights) and where an
  installation is stored.

## Alternatives

- **Do nothing** (keep adding panels and pages by hand) → rejected: the panel
  list already exists four times and the phone copy drifted.
- **One manifest object with a `contributes` map that imports everything** →
  rejected for stage 1: menu code would import chat panel components (bundle
  size, import cycles). A later manifest maps onto the per-place registries:
  its `contributes["<extension-point-id>"]` array is handed to that registry.
- **Foreign script loaded into the MC origin** → not for stage 1; any script
  in the MC origin can read the login token today and MC pages have no
  content security policy. Decided by the stage-2 ADR.
- **An own script sandbox** → not for stage 1; decided by the stage-2 ADR.
- **On/off switches for built-in building blocks** → rejected: "off" would be
  half off; the build flag is the real switch.
- **A separate phone navigation layout** → rejected: since #1092 the drawer
  and the desktop column render the same rows; one order serves both.

## Changing it later (ADR-093)

The user places pages in **Settings › Navigation** (in the navigation, under
More, off; reorder; reset) and sees what docks where in **Settings ›
Building blocks** (read-only). A new built-in entry is one `register()` call
plus two i18n keys plus a row in `docs/extension-points.json` — never a new
branch in shared code.

## Consequences

### Positive

- One more panel, page, command or card is one entry; the phone can no
  longer miss it.
- The navigation fits each user without code; the default stays the three
  core entries.
- The catalog says honestly where MC can grow and where it cannot yet, and a
  guard keeps it current.

### Negative

- Shared files (sessions page, chat view, settings page) are refactored in
  several PRs; open PRs on those files must rebase.
- One legacy grouping (`NAV_TREE`, used only by an unmounted sidebar) and the
  legacy settings body chain remain until they are removed.
- Foreign building blocks stay impossible until a stage-2 ADR; the
  marketplace of ADR-102 is not closer than the security work it needs.

### Way back

Each stage-1 PR reverts on its own. A stored navigation layout is ignored
after a revert; no data is deleted.

## References

- ADR-093 §4 (registries, not special cases; third-party code rejected for
  now), ADR-102 principles 1 and 4 (principle 1 amended here), ADR-044
  (verticals, core never imports a vertical), ADR-099 (chat workspace:
  panels, group result button, phone ⋯ sheet), ADR-106 (amends ADR-102
  principle 2)
- Catalog: [`docs/extension-points.md`](../extension-points.md) (generated
  from `docs/extension-points.json` by `tools/render-extension-points.py`;
  guard `backend/tests/test_extension_points_catalog.py`)
- `frontend-v2/src/components/chat/PanelButtons.tsx`,
  `frontend-v2/src/components/chat/ChatOptionsSheet.tsx`,
  `frontend-v2/src/app/sessions/page.tsx`, `frontend-v2/src/lib/nav.ts`,
  `frontend-v2/src/lib/mobileNav.ts`,
  `frontend-v2/src/components/layout/MainNavRows.tsx`,
  `frontend-v2/src/components/settings/sections.ts`,
  `backend/app/verticals/hooks.py`, `backend/app/services/config_checks/registry.py`
- [PRINCIPLES.md](../PRINCIPLES.md) §1 principles 1 and 4, §3 rule 11, §8
  rule 1; [ROADMAP.md](../ROADMAP.md) stage 4
