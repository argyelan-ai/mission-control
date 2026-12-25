<!-- GENERATED FILE — DO NOT EDIT BY HAND. -->
<!-- Source: docs/extension-points.json · regenerate: python3 tools/render-extension-points.py -->
<!-- Guard: backend/tests/test_extension_points_catalog.py fails when this file and the source drift. -->

# Extension points and building blocks

MC is a slim core that grows through **registries**. This page lists every
place where something can dock, and how far each place is today. The rules
are decided in [ADR-107](decisions/107-extension-points-and-building-blocks.md).

## Words

| Word | Meaning |
|---|---|
| **Extension point** | A fixed, named place in MC where entries register. Id in dotted English, e.g. `chat.panel`. |
| **Building block** | A named set of entries in one or more extension points, e.g. "Changes" = the `diff` entry in `chat.panel`. Built-in features are building blocks too. |

| **Extension** | A building block that does not come from this repository: an installable `.mcext` package (ADR-112). Text-only bundles are extensions too. |

Not used for this, because the words are taken: *plugin* (coding-CLI plugins
per agent), *module* (a backend vertical, ADR-044). A module in the sense of
ADR-102 principle 4 is a package of one or more building blocks.

## Rules (stage 1: built-in building blocks only)

1. **One registry per extension point.** Consumers read only through the
   registry (`all()` / `get()`); no consumer keeps its own list of ids, no
   `switch` / `if` over ids.
2. **Built-ins are entries.** They register at module load through the same
   `register()` a later source would use.
3. **Duplicate ids throw; an unknown building-block id throws; an entry of a
   disabled building block is skipped silently** (a stripped vertical leaves
   no dead button).
4. **Labels** are i18n keys present in `en.json` **and** `de.json`.
   **Icons** are lucide components; no colour per building block.
5. **Gates are data:** the building block's build flag (`enabled`),
   `adminOnly` where the extension point defines it, `chatKinds` for panels.
   Nothing else in stage 1 — no `when` callback, no permissions.
6. **Stored ids are checked on read** against the registry; unknown ids are
   dropped, missing ids get their default.
7. **Crash isolation:** content drawn from a registry entry sits inside an
   error boundary; one broken entry shows a quiet card, the page keeps working.
8. **Where registries live:** `frontend-v2/src/extensionPoints/<name>.ts(x)`,
   each listed in `extensionPoints/index.ts`. Declared exception:
   `settings.section` stays the data list in
   `components/settings/sections.ts` until its legacy body chain is gone.
9. **Two real users.** A new extension point needs two real users in the repo
   (built-in entries count) and a row in `docs/extension-points.json` in the
   same PR.
10. **Foreign code is not part of stage 1.** Stage 2 is decided in ADR-112
    (see the last section): no server code, a sandboxed frame, only open
    extension points and the core services.

## A building block in five steps

1. **Entry:** one `register()` call in the registry file of the extension
   point (`frontend-v2/src/extensionPoints/…`), or one `append` in
   `register(app)` of a backend vertical.
2. **Labels:** the label key in `frontend-v2/messages/en.json` and `de.json`.
3. **Phone:** open the surface at 390 px and check the entry is reachable.
4. **Test:** a dummy-entry test — the entry appears on every surface of the
   extension point and nowhere else.
5. **Picture:** 390 px and 1440 px pictures in the run record (never in the
   public PR); update `docs/extension-points.json` and run
   `python3 tools/render-extension-points.py`.

## Contract (frontend, stage 1)

```ts
// frontend-v2/src/extensionPoints/types.ts
export type Label = { key: string; fallback: string };   // full next-intl path + English fallback
export type BuildingBlockSource = "builtin";              // stage 2 may add another source — not now

export interface BuildingBlockMeta {
  id: string;            // "core", "changes", "browser", "group-result", "bench-studio"
  name: Label;
  source: BuildingBlockSource;
  enabled: boolean;      // build-time switch; entries of a disabled building block are not registered
}

export interface EntryBase {
  id: string;            // unique inside its extension point, /^[a-z0-9][a-z0-9.-]*$/
  buildingBlock: string; // BuildingBlockMeta.id
  label: Label;
  icon: LucideIcon;
  order?: number;        // default position; ties keep registration order
}

// frontend-v2/src/extensionPoints/registry.ts
export interface Registry<T extends EntryBase> {
  readonly id: string;                 // the extension point id, e.g. "chat.panel"
  all(): readonly T[];                 // sorted by (order ?? 1000, registration index)
  get(id: string): T | undefined;
  has(id: string): boolean;
  register(entry: T): () => void;      // returns "unregister"
}
export function createRegistry<T extends EntryBase>(extensionPointId: string): Registry<T>;
```

Each extension point extends `EntryBase` with its own fields (for example
`chatKinds` and `render(ctx)` for `chat.panel`, `href` and
`defaultPlacement` for `nav.page`).

## Contract (backend)

The backend extension points exist already: module-level lists in
`backend/app/verticals/hooks.py`, each with one runner that logs and swallows
errors. A vertical appends in `register(app)`; core never imports a vertical
(ADR-044).

```python
some_hooks: list[Callable[..., Awaitable[T]]] = []      # the registry
async def run_some_hooks(session, ...): ...              # the only caller; errors are logged, never raised
# a vertical, in register(app):
#   if fn not in hooks.some_hooks: hooks.some_hooks.append(fn)
```

## Built in stage 1

| Extension point | Registry | PR |
|---|---|---|
| `nav.page` — A page with a menu entry | [`frontend-v2/src/extensionPoints/navPages.ts`](../frontend-v2/src/extensionPoints/navPages.ts) | PR C1 (built) |
| `nav.main` — Rows of the main navigation (desktop column and the phone's overview) | [`frontend-v2/src/lib/navLayout.ts`](../frontend-v2/src/lib/navLayout.ts) | PR C2 (built) |
| `palette.command` — A command in Cmd-K | [`frontend-v2/src/extensionPoints/paletteCommands.ts`](../frontend-v2/src/extensionPoints/paletteCommands.ts) | PR C1 (built) |
| `settings.section` — A section in Settings | [`frontend-v2/src/components/settings/sections.ts`](../frontend-v2/src/components/settings/sections.ts) | PR C2 (built) |
| `chat.panel` — A side panel next to the chat, with its header button and phone sheet row | [`frontend-v2/src/extensionPoints/chatPanels.tsx`](../frontend-v2/src/extensionPoints/chatPanels.tsx) | PR B (built) |
| `chat.event` — How a chat event is drawn | [`frontend-v2/src/extensionPoints/chatEvents.tsx`](../frontend-v2/src/extensionPoints/chatEvents.tsx) | PR E1 (built) |
| `chat.card` — A special row in the chat: a card from a teammate, from MC, or a chat card | [`frontend-v2/src/extensionPoints/chatCards.tsx`](../frontend-v2/src/extensionPoints/chatCards.tsx) | PR R (built) |
| `inbox.card` — A card per approval type | hardwired today | PR E2 |
| `approval.type` — A new approval type with its execution | [`backend/app/services/request_kinds/__init__.py`](../backend/app/services/request_kinds/__init__.py) | ADR-110 PR 3a / 3b (built) |

## Catalog

110 extension points: 33 registry · 10 hook · 48 hardwired · 14 missing · 5 locked.

**Status words**

- `registry` — a registry, list or table that works today — adding one more is an entry
- `hook` — a backend hook list in backend/app/verticals/hooks.py — a vertical appends in register(app)
- `hardwired` — the place exists, but fixed in code — extending it touches two or more places
- `missing` — the place does not exist (checked by grep)
- `locked` — closed on purpose; the note says why

Prio: `P1` first build slice · `P2` after it · `P3` later or an idea · `-` nothing to build. Code is cited by path and symbol, never by line number.

### Shell, navigation, home, settings, cross-cutting UI

| Extension point | What | Status | Prio | Phone | Where (path · symbol) | Example | Note |
|---|---|---|---|---|---|---|---|
| `nav.page` | A page with a menu entry | **registry** · open to extensions | P1 | yes, via More or the main navigation | [`frontend-v2/src/extensionPoints/navPages.ts`](../frontend-v2/src/extensionPoints/navPages.ts) `navPages`<br>[`frontend-v2/src/lib/navLayout.ts`](../frontend-v2/src/lib/navLayout.ts) `resolveLayout`<br>[`frontend-v2/src/components/layout/MainNavRows.tsx`](../frontend-v2/src/components/layout/MainNavRows.tsx) `activeMainId` | A device status page with temperature and fans | Built in PR C1: one registry feeds the main rows (desktop column and the phone's overview, its More unfolding the rest, `moreFold`, through `resolveLayout`), the More page (`morePages`) and the pages group in Cmd-K. Settings stays a chrome item (`CHROME_ITEMS`), the frozen pages stay `FROZEN_ITEMS`. Since PR C2 the legacy sidebar, its `NAV_TREE` grouping and the pinned-routes store are gone: a new page is one `register()` call. Open to extensions (ADR-112 §3): one page per extension, served at `/ext/<id>` in a sandboxed frame. |
| `nav.more` | An entry on the More page | **registry** | P1 | yes | [`frontend-v2/src/lib/navLayout.ts`](../frontend-v2/src/lib/navLayout.ts) `morePages`<br>[`frontend-v2/src/app/more/page.tsx`](../frontend-v2/src/app/more/page.tsx) `MorePagesSection` | Pages outside the main navigation land here | Derived from `nav.page` (`morePages`): the pages the user placed under More (default: every page outside Chat · Models · Knowledge, except Benchmark, which is in no menu by default and reached through Cmd-K, its address and a runtime's bench card), minus those linked on the landing of a main row. Empty → no More row, no Settings entry, and `/more` shows one line with a link to Settings › Navigation. |
| `nav.main` | Rows of the main navigation (desktop column and the phone's overview) | **registry** | P1 | yes, as rows on the overview (`/chats`) above the chats | [`frontend-v2/src/lib/navLayout.ts`](../frontend-v2/src/lib/navLayout.ts) `resolveLayout`<br>[`frontend-v2/src/hooks/useNavLayout.ts`](../frontend-v2/src/hooks/useNavLayout.ts) `NAV_LAYOUT_SETTING_KEY`<br>[`frontend-v2/src/components/settings/NavigationSection.tsx`](../frontend-v2/src/components/settings/NavigationSection.tsx) `NavigationSection`<br>[`frontend-v2/src/components/layout/MainNavRows.tsx`](../frontend-v2/src/components/layout/MainNavRows.tsx) `useNavLayout`<br>[`frontend-v2/src/lib/navSheet.ts`](../frontend-v2/src/lib/navSheet.ts) `moreFold` | Default Chat · Models · Knowledge; the user composes their own | Built in PR C2: each user places every `nav.page` entry in Settings › Navigation — in the navigation (at most six rows, ordered), under More, or hidden. Stored per user in `user_settings` under `nav.layout` (`{v:1, main, more, off}`) through `GET/PUT /api/v1/settings/{key}`; repaired by `resolveLayout` on read. One order for the desktop column and the phone overview (`/chats`): every main page after Chat as a row, then More, which unfolds the pages of More in place (`moreFold`, lib/navSheet.ts). Chat is required, Inbox cannot be hidden, Cmd-K finds every page. |
| `palette.command` | A command in Cmd-K | **registry** · open to extensions | P1 | yes, via search | [`frontend-v2/src/extensionPoints/paletteCommands.ts`](../frontend-v2/src/extensionPoints/paletteCommands.ts) `paletteCommands`<br>[`frontend-v2/src/components/shared/CommandPalette.tsx`](../frontend-v2/src/components/shared/CommandPalette.tsx) `paletteCommands` | A status check over all devices | Built in PR C1: New chat and All chats are entries; an entry gets `navigate` and `close` in `run(ctx)`. PR C2 added Customise navigation (→ Settings › Navigation). The voice assistant item stays hand-wired until the separate voice assistant goes (ROADMAP stage 2). Open to extensions (ADR-112 §3): an extension command can only navigate to its own page; it has no `run(ctx)`. |
| `palette.page` | Pages in Cmd-K | **registry** | P1 | yes | [`frontend-v2/src/components/shared/CommandPalette.tsx`](../frontend-v2/src/components/shared/CommandPalette.tsx) `navPages` | Comes from `nav.page` by itself | Read from `nav.page` since PR C1: every registered page, whatever the user's layout (also hidden ones). Since PR C2 it shows the menu name (`menu.label`, e.g. Models, Chat) and is ranked by the menu name, the page name, its English names and its `keywords`. |
| `palette.group` | A result group in Cmd-K | **hardwired** | P3 | yes | [`frontend-v2/src/components/shared/CommandPalette.tsx`](../frontend-v2/src/components/shared/CommandPalette.tsx) `rankByName` | A group of notes with its own search source |  |
| `home.tile` | A tile or section on Home | **hardwired** | P3 | yes | [`frontend-v2/src/app/home/page.tsx`](../frontend-v2/src/app/home/page.tsx) `LastNightCard` | Today: runs and cost |  |
| `insights.card` | A card on Insights | **hardwired** | P3 | yes, via More | [`frontend-v2/src/app/insights/page.tsx`](../frontend-v2/src/app/insights/page.tsx) `export default` | Power cost per device |  |
| `knowledge.link` | An entry on the Knowledge page | **hardwired** | P3 | yes | [`frontend-v2/src/app/knowledge/page.tsx`](../frontend-v2/src/app/knowledge/page.tsx) `LinkList` | A document archive as a third knowledge source |  |
| `settings.section` | A section in Settings | **registry** | P2 | yes | [`frontend-v2/src/components/settings/sections.ts`](../frontend-v2/src/components/settings/sections.ts) `SECTIONS`<br>[`frontend-v2/src/components/settings/sectionBodies.tsx`](../frontend-v2/src/components/settings/sectionBodies.tsx) `SECTION_BODIES`<br>[`frontend-v2/src/app/settings/page.tsx`](../frontend-v2/src/app/settings/page.tsx) `SECTION_BODIES[activeSection]` | Settings of a building block | Declared exception (ADR-107 §2.8): the plain data list in `sections.ts`. Since PR C2 a new section is one `SECTIONS` entry plus one `SECTION_BODIES` entry (first user: Navigation); the legacy `activeSection === "…"` chain in the page may only shrink (ratchet: `app/settings/__tests__/SettingsSectionRatchet.test.ts`). |
| `shortcut` | A keyboard shortcut | **hardwired** | P3 | no | [`frontend-v2/src/app/settings/page.tsx`](../frontend-v2/src/app/settings/page.tsx) `SHORTCUTS` | `g s` opens a page | Only the display list was found; the key handler itself was not located. |
| `pwa.manifest` | App name, icons, start URL | **hardwired** | P3 | yes (install) | [`frontend-v2/src/app/manifest.ts`](../frontend-v2/src/app/manifest.ts) `display` | An own app name per installation |  |
| `share.target` | The phone's share menu hands files or text to MC | **missing** | P2 | yes | [`frontend-v2/src/app/manifest.ts`](../frontend-v2/src/app/manifest.ts) `display` | Share a photo or link from the browser into a chat attachment | No `share_target` in the manifest and no service worker. Needs a manifest entry plus a POST route. |
| `theme.mode` | Dark / light / system | **hardwired** | P3 | yes | [`frontend-v2/src/lib/theme.ts`](../frontend-v2/src/lib/theme.ts) `THEME_CHOICES` | A high-contrast theme |  |
| `theme.tokens` | Colours and accent | **locked** | - | - | [`frontend-v2/src/lib/colors.ts`](../frontend-v2/src/lib/colors.ts) `var(` | An own accent colour per building block — no, on purpose | DESIGN.md: one accent. |
| `i18n.locale` | UI language | **hardwired** | P3 | yes | [`frontend-v2/src/i18n/locales.ts`](../frontend-v2/src/i18n/locales.ts) `LOCALES` | A third UI language |  |
| `i18n.pack` | A language pack at runtime | **missing** | P3 | yes | [`backend/app/services/extension_bundle.py`](../backend/app/services/extension_bundle.py) `PERSONA_ACTION` | A language pack without a rebuild | `.mcext` knows only skill and persona; catalogs are bundled at build time. |
| `notify.toast` | A toast in the UI | **hardwired** | P3 | yes | [`frontend-v2/src/lib/notify.ts`](../frontend-v2/src/lib/notify.ts) `notify` | A building block reports "measurement done" |  |
| `notify.chat_channel` | A notification / chat channel | **registry** | P3 | - | [`backend/app/services/chat_adapter.py`](../backend/app/services/chat_adapter.py) `all_chat_adapters` | Push to the phone as a third channel | Conformance test `backend/tests/test_chat_adapter_tck.py`. |
| `activity.filter` | Which events Home shows | **hardwired** | P3 | yes | [`frontend-v2/src/lib/operatorEvents.ts`](../frontend-v2/src/lib/operatorEvents.ts) `TECHNICAL_EVENT_TYPES` | Hide a nightly heartbeat |  |

### Chat workspace, composer, voice

| Extension point | What | Status | Prio | Phone | Where (path · symbol) | Example | Note |
|---|---|---|---|---|---|---|---|
| `chat.panel` | A side panel next to the chat, with its header button and phone sheet row | **registry** | P1 | yes, full screen from the ⋯ sheet | [`frontend-v2/src/extensionPoints/chatPanels.tsx`](../frontend-v2/src/extensionPoints/chatPanels.tsx) `chatPanels`<br>[`frontend-v2/src/components/chat/PanelButtons.tsx`](../frontend-v2/src/components/chat/PanelButtons.tsx) `panelsFor`<br>[`frontend-v2/src/components/chat/ChatOptionsSheet.tsx`](../frontend-v2/src/components/chat/ChatOptionsSheet.tsx) `panelsFor`<br>[`frontend-v2/src/app/sessions/page.tsx`](../frontend-v2/src/app/sessions/page.tsx) `panelFits` | Changes, Browser, Group result, Seal (built in); an agent's notebook later | Built in PR B: one registry feeds the desktop header buttons, the phone ⋯ sheet, the panel title and body (inside an error boundary) and the group header's result button (trigger `host`). The phone ⋯ sheet is a surface of this extension point, not an own one (was `chat.sheet`). The PR that adds a fourth `header` panel for one chat kind adds the header overflow. An entry may set `appliesTo(agent)` (offered only to agents with a capability, e.g. `sealed` for the Seal panel, ADR-110 7a) and `sheetDetail(agent)` (a line under its ⋯ sheet row). |
| `chat.header` | The chat header | **locked** | - | - | [`frontend-v2/src/components/chat/ChatView.tsx`](../frontend-v2/src/components/chat/ChatView.tsx) `HeaderPanelButtons` | Name, panel buttons and ⋯ only | Operator choice 2026-12-01: no state in the head. Replaces the old `chat.header.indicator` row. |
| `chat.statusline` | The status line above the composer | **hardwired** | P3 | yes | [`frontend-v2/src/components/chat/StatusLine.tsx`](../frontend-v2/src/components/chat/StatusLine.tsx) `StatusLine`<br>[`frontend-v2/src/components/chat/ChatView.tsx`](../frontend-v2/src/components/chat/ChatView.tsx) `ChatHeaderSubline` | A device temperature as a dot | State, speed and "ended" moved here from the header. |
| `chat.msg.action` | An action under a message | **hardwired** | P3 | yes | [`frontend-v2/src/components/chat/QuoteReplyButton.tsx`](../frontend-v2/src/components/chat/QuoteReplyButton.tsx) `QuoteReplyButton` | "Remember as a note", "Create a task" |  |
| `chat.msg.copy` | Copy a message | **missing** | P3 | yes | [`frontend-v2/src/components/chat/ChatMessage.tsx`](../frontend-v2/src/components/chat/ChatMessage.tsx) `QuoteReplyButton` | Copy an answer | No copy button on chat messages today. |
| `chat.event` | How a chat event is drawn | **registry** · closed to extensions (decided) | P2 | yes | [`frontend-v2/src/extensionPoints/chatEvents.tsx`](../frontend-v2/src/extensionPoints/chatEvents.tsx) `chatEvents`<br>[`frontend-v2/src/hooks/useChatStream.ts`](../frontend-v2/src/hooks/useChatStream.ts) `isTimelineKind`<br>[`frontend-v2/src/components/chat/ChatView.tsx`](../frontend-v2/src/components/chat/ChatView.tsx) `renderChatEvent`<br>[`frontend-v2/src/components/chat/detailLevelFilter.ts`](../frontend-v2/src/components/chat/detailLevelFilter.ts) `shownAtEveryLevel` | Message, tool, thinking, command, notification and question rows (built in); `card` hands a `kind = card` row to `chat.card` (ADR-113) | Built in PR E1 (ADR-107 §3, ADR-113 §2). One entry per kind that is a timeline row: the stream reducer keeps a kind with an entry and drops any other (unchanged; the quiet row for unknown kinds from ADR-107 §3 is not built), `renderChatEvent` draws it inside an error boundary, `everyLevel` keeps it at every detail level. Side slots (state, usage, preview, tool output, todos, mode, question results, session change) stay reducer state. The one new entry `card` hands the row to `chat.card`, keyed by `cardKind`, fallback `text`. Closed to foreign building blocks (`open_to_extensions = false`) until its own ADR. |
| `chat.timeline.group` | Grouping in the chat history | **hardwired** | P3 | yes | [`frontend-v2/src/components/chat/buildTimelineItems.ts`](../frontend-v2/src/components/chat/buildTimelineItems.ts) `sidechain` | An own group for measurement steps |  |
| `chat.tool` | How a tool call is drawn | **hardwired** | P2 | yes | [`frontend-v2/src/components/chat/ToolRow.tsx`](../frontend-v2/src/components/chat/ToolRow.tsx) `ToolDiffView` | A container list as a table |  |
| `chat.card` | A special row in the chat: a card from a teammate, from MC, or a chat card | **registry** · closed to extensions (decided) | P3 | yes | [`frontend-v2/src/extensionPoints/chatCards.tsx`](../frontend-v2/src/extensionPoints/chatCards.tsx) `chatCards`<br>[`frontend-v2/src/components/chat/ChatMessage.tsx`](../frontend-v2/src/components/chat/ChatMessage.tsx) `chatCardFor`<br>[`backend/app/cards/registry.py`](../backend/app/cards/registry.py) `REGISTRY` | Error, notice, runtime switch, event and text rows (built in); a run card later (ADR-113) | Was `chat.teammate` (hardwired). Built in PR R (ADR-113): one registry draws teammate rows (by `source.kind`) and later `kind = card` rows. Entries are `inline` (drawn from the event) or `resolved` (drawn from a backend resolver; twin in `backend/app/cards/registry.py`, parity test over `resolved` entries). The fallback is data: `{teammate: "event", card: "text"}`. Closed to foreign building blocks (`open_to_extensions = false`) until its own ADR. |
| `chat.mcpapp` | A UI from an MCP tool (MCP Apps) | **missing** | P2 | yes | [`frontend-v2/src/components/task/HtmlPreview.tsx`](../frontend-v2/src/components/task/HtmlPreview.tsx) `sandbox` | An MCP server returns a clickable form | Stage 2 only (its own ADR). The sandbox pattern exists in `HtmlPreview.tsx`. |
| `chat.empty` | Starter suggestions in an empty chat | **missing** | P3 | yes | [`frontend-v2/src/components/chat/ChatView.tsx`](../frontend-v2/src/components/chat/ChatView.tsx) `chat-empty` | "Ask about last night's run" |  |
| `chat.model` | Model choice in the composer | **registry** | P3 | yes | [`frontend-v2/src/components/chat/Composer.tsx`](../frontend-v2/src/components/chat/Composer.tsx) `modelOptions`<br>[`backend/app/services/agent_chat_input.py`](../backend/app/services/agent_chat_input.py) `model_options_capabilities` | A new model appears without a frontend change |  |
| `chat.effort` | Thinking-effort choice | **registry** | P3 | yes | [`frontend-v2/src/components/chat/Composer.tsx`](../frontend-v2/src/components/chat/Composer.tsx) `setEffort`<br>[`backend/app/routers/agent_chat.py`](../backend/app/routers/agent_chat.py) `effort_capabilities` | As above |  |
| `chat.slot` | Slots in the composer (mode, chip, voice) | **hardwired** | P3 | limited (DESIGN K4) | [`frontend-v2/src/components/chat/Composer.tsx`](../frontend-v2/src/components/chat/Composer.tsx) `voiceSlot` | An own button next to Send — limited on the phone on purpose |  |
| `composer.slash` | A slash command | **registry** | P2 | yes | [`backend/app/routers/agent_chat.py`](../backend/app/routers/agent_chat.py) `slash_command_capabilities`<br>[`frontend-v2/src/lib/claudeCommands.ts`](../frontend-v2/src/lib/claudeCommands.ts) `export` | `/bench` starts the standard measurement |  |
| `composer.mention` | An @ source | **hardwired** | P3 | yes | [`frontend-v2/src/components/chat/composer/FileMentionPalette.tsx`](../frontend-v2/src/components/chat/composer/FileMentionPalette.tsx) `export` | `@ticket` fetches a document from an archive | Files only; the source list is fixed. |
| `composer.attach` | An attachment source | **hardwired** | P3 | yes | [`frontend-v2/src/components/chat/Composer.tsx`](../frontend-v2/src/components/chat/Composer.tsx) `addFiles`<br>[`backend/app/routers/agent_chat.py`](../backend/app/routers/agent_chat.py) `/chat/attachment` | A photo from a device screen | Generic upload for every file type; sources fixed: dialog, paste, drop. |
| `composer.action` | A button next to Send | **locked** | - | - | [`frontend-v2/src/components/chat/Composer.tsx`](../frontend-v2/src/components/chat/Composer.tsx) `voiceSlot` | Locked on the phone on purpose | DESIGN K4: one action (microphone). |
| `voice.tool` | A tool of the voice control | **hardwired** | P3 | - | [`backend/app/services/voice_live_tools.py`](../backend/app/services/voice_live_tools.py) `TOOL_NAMES`<br>[`frontend-v2/src/components/voice/live/tools.ts`](../frontend-v2/src/components/voice/live/tools.ts) `VOICE_TOOL_NAMES` | "How warm is the box?" | Kept three times (backend tools, rate limits, frontend copy). |
| `voice.card` | A card in the voice display | **hardwired** | P3 | yes | [`frontend-v2/src/components/voice/cards/types.ts`](../frontend-v2/src/components/voice/cards/types.ts) `export`<br>[`backend/app/routers/voice.py`](../backend/app/routers/voice.py) `_VOICE_DISPLAY_KINDS` | A measurement card | Kept twice (frontend and backend). |

### Inbox, approvals, installing

| Extension point | What | Status | Prio | Phone | Where (path · symbol) | Example | Note |
|---|---|---|---|---|---|---|---|
| `inbox.card` | A card per approval type | **hardwired** → registry in PR E2 | P2 | yes | [`frontend-v2/src/components/inbox/ApprovalCard.tsx`](../frontend-v2/src/components/inbox/ApprovalCard.tsx) `INSTALL_ACTION_TYPES`<br>[`frontend-v2/src/components/inbox/ApprovalCard.tsx`](../frontend-v2/src/components/inbox/ApprovalCard.tsx) `APPROVAL_TYPE_CONFIG` | "New request: approve?" | Unknown types already fall back to a generic card with the raw type as label; that fallback stays. Interim: the `spawn_agent` entry in `APPROVAL_TYPE_CONFIG` and its scope-list body (`isSpawn`, approve disabled without a list) are hand-wired; they become this kind's registry entry (card body + approve precondition) when the registry lands. Not open to extensions (ADR-112 §3): extension approvals are one core entry drawn by MC; ADR-110 owns the approval contract. |
| `inbox.tab` | A tab of the inbox | **hardwired** | P3 | yes | [`frontend-v2/src/app/inbox/page.tsx`](../frontend-v2/src/app/inbox/page.tsx) `InboxTab` | A tab for building blocks |  |
| `approval.type` | A new approval type with its execution | **registry** | P2 | - | [`backend/app/services/request_kinds/__init__.py`](../backend/app/services/request_kinds/__init__.py) `RequestKind`<br>[`backend/app/services/request_kinds/install.py`](../backend/app/services/request_kinds/install.py) `INSTALL_ACTION_TYPES`<br>[`backend/app/routers/approvals.py`](../backend/app/routers/approvals.py) `resolve_refusal` | "Install a building block" (stage 2) | Built in ADR-110 PR 3a: one entry per kind (`RequestKind`: action_type, create route and scopes, payload model, required role, ttl, server-set fields, restart rule, execute, card). The six install kinds are its first entries, unchanged in behaviour. A registered kind is never decided from a quick link or a chat-channel button, the MC route checks its `required_role`, and no overlay hook sees it (approve, link, expiry). Types that are not registered are a frozen legacy list (`LEGACY_ACTION_TYPES`) that may only shrink; ratchet tests find every type the code creates and every write of an approval's status. ADR-110 PR 3b adds the agent-route kinds `chat_send`, `chat_new`, `host_wake` (write route 4, requests:create or approvals:create; the server sets every field but the closed payload; one background run, result in `approvals.result`; restart rule "interrupted"). Interim: which legacy kinds a quick-resolve link or Telegram button may decide is still the hand-kept set `CHANNEL_RESOLVABLE_ACTION_TYPES` in backend/app/routers/approvals.py. |
| `install.action` | Execution per install type | **hardwired** | P3 | - | [`backend/app/services/install_executor.py`](../backend/app/services/install_executor.py) `_HANDLERS` | An install type for building blocks |  |
| `install.source` | Allowed install sources | **locked** | - | - | [`backend/app/services/install_allowlist.py`](../backend/app/services/install_allowlist.py) `_PATTERNS` | Only a code change extends the list | ADR-015. |

### Inside pages

| Extension point | What | Status | Prio | Phone | Where (path · symbol) | Example | Note |
|---|---|---|---|---|---|---|---|
| `agents.template` | Agent page and agent templates | **registry** | P3 | yes | [`frontend-v2/src/app/agents/page.tsx`](../frontend-v2/src/app/agents/page.tsx) `TemplatesTab`<br>[`backend/app/services/template_seeder.py`](../backend/app/services/template_seeder.py) `BUILTIN_TEMPLATES` | An own agent template for night checks | Templates are database rows the operator can create. |
| `runtimes.tab` | A tab of the runtimes page | **hardwired** | P3 | yes | [`frontend-v2/src/app/runtimes/page.tsx`](../frontend-v2/src/app/runtimes/page.tsx) `infra` | A tab for power and heat |  |
| `models.tab` | A tab in the models area | **hardwired** | P3 | yes | [`frontend-v2/src/app/runtimes/modelsTab.ts`](../frontend-v2/src/app/runtimes/modelsTab.ts) `ModelsTab` | A model search tab |  |
| `schedule.tab` | A tab of the schedule page | **hardwired** | P3 | yes, via More | [`frontend-v2/src/app/schedule/page.tsx`](../frontend-v2/src/app/schedule/page.tsx) `health` | A night-shift tab |  |
| `schedule.action` | What a scheduled job can do | **hardwired** | P2 | yes | [`backend/app/routers/schedule.py`](../backend/app/routers/schedule.py) `start_loop`<br>[`backend/app/services/scheduler.py`](../backend/app/services/scheduler.py) `start_loop` | "Start a benchmark every Sunday" as `create_task` | The schema allows five actions; the scheduler runs only `create_task` and `start_loop`. |
| `schedule.template` | Job templates | **hardwired** | P3 | yes | [`frontend-v2/src/components/schedule/jobTemplates.ts`](../frontend-v2/src/components/schedule/jobTemplates.ts) `JOB_TEMPLATES` | An hourly device check |  |
| `loops.page` | The loops page | **hardwired** | P3 | yes, via More | [`frontend-v2/src/app/loops/page.tsx`](../frontend-v2/src/app/loops/page.tsx) `LoopCard`<br>[`backend/app/routers/loops.py`](../backend/app/routers/loops.py) `LoopCreate` | A loop template for a measurement series | Frozen page. |
| `tasks.tab` | A tab in the task detail | **hardwired** | P3 | yes | [`frontend-v2/src/lib/taskDetail/tabs.ts`](../frontend-v2/src/lib/taskDetail/tabs.ts) `TASK_TAB_KEYS` | A measurements tab |  |
| `memory.layer` | Layers of the memory page | **hardwired** | P3 | yes | [`frontend-v2/src/components/memory/MemoryLayerTabs.tsx`](../frontend-v2/src/components/memory/MemoryLayerTabs.tsx) `episodic` | A documents layer |  |
| `office.view` | The office / org chart page | **hardwired** | P3 | no | [`frontend-v2/src/components/pages/OfficeView/index.tsx`](../frontend-v2/src/components/pages/OfficeView/index.tsx) `OrgChart` | - | Frozen page. |
| `repos.page` | The repos page | **hardwired** | P3 | yes, via More | [`frontend-v2/src/app/repos/page.tsx`](../frontend-v2/src/app/repos/page.tsx) `RepoDetailPanel`<br>[`backend/app/routers/repos.py`](../backend/app/routers/repos.py) `github` | Another git host as source | Source is fixed to GitHub. |
| `skills.tab` | A tab of the skills page | **hardwired** | P2 | yes | [`frontend-v2/src/app/skills/page.tsx`](../frontend-v2/src/app/skills/page.tsx) `activeTab` | A building-blocks tab |  |
| `files.root` | Roots in the file browser | **hardwired** | P3 | yes, via More | [`backend/app/services/fs_roots.py`](../backend/app/services/fs_roots.py) `_ROOTS`<br>[`frontend-v2/src/app/files/page.tsx`](../frontend-v2/src/app/files/page.tsx) `roots` | An own photo folder as a root | The `sensitive` flag is a security boundary (ADR-040). |
| `files.preview` | Preview per file type | **hardwired** | P3 | yes | [`frontend-v2/src/components/task/FilePreview.tsx`](../frontend-v2/src/components/task/FilePreview.tsx) `PreviewKind` | A table preview for .csv | HTML only inside the sandbox frame. |
| `files.icon` | Icon and colour per file type | **hardwired** | P3 | yes | [`frontend-v2/src/components/files/fileUtils.ts`](../frontend-v2/src/components/files/fileUtils.ts) `EXT_GROUPS` | - | A second extension list next to `FilePreview.tsx`. |
| `bench.page` | The benchmark page (vertical) | **hardwired** | P3 | yes | [`frontend-v2/src/extensionPoints/navPages.ts`](../frontend-v2/src/extensionPoints/navPages.ts) `bench-studio`<br>[`frontend-v2/src/extensionPoints/buildingBlocks.ts`](../frontend-v2/src/extensionPoints/buildingBlocks.ts) `VERTICALS.benchStudio` | - | Since PR C1 its menu entry is a `nav.page` entry of the building block `bench-studio` (skipped when the vertical is stripped). The route itself is still a file under `frontend-v2/src/app/bench/`. |

### Backend hooks (`backend/app/verticals/hooks.py`)

| Extension point | What | Status | Prio | Phone | Where (path · symbol) | Example | Note |
|---|---|---|---|---|---|---|---|
| `hook.task_done` | A task becomes `done` | **hook** | P2 | - | [`backend/app/verticals/hooks.py`](../backend/app/verticals/hooks.py) `task_done_hooks` | Store a result picture when a task is done | 1 user in the repo (bench_studio). |
| `hook.tools_md_sections` | Extra sections in TOOLS.md | **hook** | P2 | - | [`backend/app/verticals/hooks.py`](../backend/app/verticals/hooks.py) `tools_md_sections` | A building block explains its agent command | 0 users in the repo: use it or remove it. |
| `hook.completion_callback_skip` | Wake the lead after completion? | **hook** | P3 | - | [`backend/app/verticals/hooks.py`](../backend/app/verticals/hooks.py) `completion_callback_skip_hooks` | Own follow-up instead of the standard callback | 1 user in the repo (bench_studio). |
| `hook.task_workspace` | An own work folder per task | **hook** | P3 | - | [`backend/app/verticals/hooks.py`](../backend/app/verticals/hooks.py) `task_workspace_providers` | An own folder per benchmark run | 1 user in the repo (bench_studio). |
| `hook.task_review` | A task lands in `review` | **hook** | P2 | - | [`backend/app/verticals/hooks.py`](../backend/app/verticals/hooks.py) `task_review_hooks` | An own review rule | 1 user in the repo (bench_studio). |
| `hook.x_post_resolved` | An X-post approval is decided | **hook** | P3 | - | [`backend/app/verticals/hooks.py`](../backend/app/verticals/hooks.py) `x_post_resolved_hooks` | Record the decision | 0 users in the repo (tests only). |
| `hook.challenge_actions` | Buttons in the benchmark challenge view | **hook** | P2 | - | [`backend/app/verticals/hooks.py`](../backend/app/verticals/hooks.py) `challenge_actions_providers` | "Measure again" | 0 users in the repo. The only "data → UI button" pattern (id, label, style, method, endpoint, confirm). |
| `hook.approval_resolved` | An approval is decided or expires | **hook** | P2 | - | [`backend/app/verticals/hooks.py`](../backend/app/verticals/hooks.py) `approval_resolved_hooks` | A new approval type | 1 user, outside a vertical (`services/extension_bundle.py`). A registered kind of `approval.type` never reaches it (ADR-110 §8). |
| `hook.home_alert` | A warning strip on Home | **hook** | P2 | - | [`backend/app/verticals/hooks.py`](../backend/app/verticals/hooks.py) `home_alert_providers` | "Storage disk over 90 % full" | 0 users in the repo (tests only). |
| `hook.background_loop` | A background loop in the API process | **hook** | P2 | - | [`backend/app/verticals/hooks.py`](../backend/app/verticals/hooks.py) `background_loops` | Fetch a device value every 5 minutes | 1 user in the repo (bench_studio). |
| `event.bus` | A general event bus | **missing** | P3 | - | [`backend/app/verticals/hooks.py`](../backend/app/verticals/hooks.py) `background_loops` | "An agent went quiet" → a notice | `hooks.py` holds ten single lists, no bus. |

### Backend registries (ADR-093 §4)

| Extension point | What | Status | Prio | Phone | Where (path · symbol) | Example | Note |
|---|---|---|---|---|---|---|---|
| `reg.recipe` | The recipe catalog | **registry** | P2 | yes | [`backend/app/services/local_registry.py`](../backend/app/services/local_registry.py) `RecipeSpec` | An own recipe for a new model |  |
| `reg.recipe.feed` | A foreign recipe source (feed) | **registry** | P2 | - | [`backend/app/services/local_registry.py`](../backend/app/services/local_registry.py) `registry_sources` | An own feed with checked recipes | Empty setting = never an HTTP call. |
| `reg.recipe.engine` | Start template per engine | **hardwired** | P3 | - | [`backend/app/services/launch_template.py`](../backend/app/services/launch_template.py) `DEFAULT_TEMPLATES` | A new engine with its own start command |  |
| `reg.model.manifest` | Model catalog per protocol | **registry** | P3 | yes | [`backend/app/services/model_catalog.py`](../backend/app/services/model_catalog.py) `read_manifest` | A new cloud model is selectable at once |  |
| `reg.provider.protocol` | Provider protocol adapter | **hardwired** | P3 | yes | [`backend/app/services/model_catalog.py`](../backend/app/services/model_catalog.py) `ADAPTERS`<br>[`backend/app/services/harness_compat.py`](../backend/app/services/harness_compat.py) `HARNESS_PROTOCOLS` | A new OpenAI-compatible provider | Four places; a new provider touches all of them. |
| `reg.provider.secret` | Key templates per provider | **hardwired** | P3 | yes | [`backend/app/routers/secrets.py`](../backend/app/routers/secrets.py) `PROVIDER_TEMPLATES` | A key field for a new provider | Mirrored by hand in three frontend files. |
| `reg.provider.embedding` | Embedding / insights provider | **registry** | P3 | yes | [`backend/app/services/embedding_provider.py`](../backend/app/services/embedding_provider.py) `_registry`<br>[`backend/app/services/ai_provider_config.py`](../backend/app/services/ai_provider_config.py) `EMBEDDING_PROVIDERS` | Embeddings from a third device |  |
| `reg.speech.dictation` | A speech-to-text provider for the chat microphone | **registry** | P2 | yes | [`backend/app/services/dictation/__init__.py`](../backend/app/services/dictation/__init__.py) `register` | A cloud speech service the operator switches on | ADR-120: an unregistered name is refused, never replaced; no fall-back chain. |
| `reg.runtime.kind` | Runtime kind (lifecycle) | **hardwired** | P3 | yes | [`backend/app/services/runtime_manager.py`](../backend/app/services/runtime_manager.py) `DOCKER_ENGINE_TYPES`<br>[`frontend-v2/src/lib/types.ts`](../frontend-v2/src/lib/types.ts) `RuntimeType` | A new engine kind | Escape hatch without code: `ssh_process`. |
| `reg.runtime.row` | Runtime rows (database) | **registry** | - | yes | [`backend/app/routers/runtimes.py`](../backend/app/routers/runtimes.py) `/runtimes/db` | Connect a new runtime by address | ADR-017, ADR-028. |
| `reg.host.row` | Hosts / devices (database) | **registry** | - | yes | [`backend/app/routers/hosts.py`](../backend/app/routers/hosts.py) `_ALLOWED_KINDS` | A new device (SSH or wake-on-LAN) | ADR-048. |
| `reg.host.kind` | Host kind | **hardwired** | P3 | yes | [`backend/app/routers/hosts.py`](../backend/app/routers/hosts.py) `_ALLOWED_KINDS` | A home automation hub as host kind |  |
| `reg.repo` | Repo register (database) | **registry** | - | yes, via More | [`backend/app/services/repo_registry.py`](../backend/app/services/repo_registry.py) `upsert_repo` | Add a new repo | ADR-050. |
| `reg.check.kind` | Config checks | **registry** | P2 | yes (Settings) | [`backend/app/services/config_checks/registry.py`](../backend/app/services/config_checks/registry.py) `def register` | "Storage reachable", "archive token valid" | The best model for a registry: duplicate keys and unknown cost hints are refused. |
| `reg.check.secret_tester` | A test per key provider | **registry** | P3 | - | [`backend/app/services/config_checks/kinds.py`](../backend/app/services/config_checks/kinds.py) `SECRET_TESTERS` | A test for a new provider key |  |
| `reg.harness.compat` | Harness list, labels, capabilities | **hardwired** | P3 | - | [`backend/app/services/harness_compat.py`](../backend/app/services/harness_compat.py) `HARNESS_CAPABILITIES` | A new coding CLI | Stays repo code; the source of truth per PRINCIPLES §3.4 and `docs/harness-matrix.json`. |
| `reg.harness.host_adapter` | Host harness adapter | **registry** | P3 | yes (agent wizard) | [`backend/app/services/host_harness_adapter.py`](../backend/app/services/host_harness_adapter.py) `HOST_ADAPTERS` | A new host harness with its label in the wizard |  |
| `reg.harness.image` | Container image and CLI version per harness | **hardwired** | P3 | - | [`backend/app/services/compose_renderer.py`](../backend/app/services/compose_renderer.py) `HARNESS_IMAGES`<br>[`backend/app/services/cli_versions.py`](../backend/app/services/cli_versions.py) `TOOLS` | A new CLI as a container |  |
| `reg.harness.catalog` | Model and slash discovery per harness | **hardwired** | P3 | - | [`backend/app/services/harness_catalog.py`](../backend/app/services/harness_catalog.py) `discover_harness_capabilities` | - |  |
| `reg.harness.icon` | Logo per harness | **hardwired** | P3 | yes | [`frontend-v2/src/components/shared/HarnessIcon.tsx`](../frontend-v2/src/components/shared/HarnessIcon.tsx) `HarnessIcon` | The logo of a new CLI |  |
| `reg.omp.mechanism` | omp bridge mechanisms | **registry** | P3 | - | [`docker/omp-bridge/registry/mechanisms.py`](../docker/omp-bridge/registry/mechanisms.py) `def` | - | File content not reviewed for this catalog. |
| `reg.mcp` | MCP server register | **registry** | - | yes (skills page) | [`backend/app/services/mcp_registry.py`](../backend/app/services/mcp_registry.py) `manifest.json` | An MCP server for a home automation hub | ADR-016. |
| `reg.skill` | Skills | **registry** | - | yes | [`backend/app/routers/skills.py`](../backend/app/routers/skills.py) `router` | A maintenance skill |  |
| `reg.cliplugin` | Coding-CLI plugin per agent | **registry** | - | yes | [`backend/app/routers/cli_plugins.py`](../backend/app/routers/cli_plugins.py) `router`<br>[`backend/app/services/plugin_manager.py`](../backend/app/services/plugin_manager.py) `def` | - | These are the "plugins" of the UI — not building blocks. |
| `reg.capability.kind` | A kind of capability (skill, CLI plugin, MCP server) | **registry** | P2 | - (read API only; the capabilities page follows) | [`backend/app/services/capabilities.py`](../backend/app/services/capabilities.py) `def register`<br>[`backend/app/routers/capabilities.py`](../backend/app/routers/capabilities.py) `list_capabilities`<br>[`backend/app/services/install_executor.py`](../backend/app/services/install_executor.py) `effect_reason` | Persona building blocks as a fourth kind | One entry per kind: how to list its installed items, the agent allowlist field it lives in, the harness capability that says whether it takes effect, and runs_code (whether an item runs code on the agent's machine: a skill no, a plugin or MCP server yes). GET /api/v1/capabilities reads every kind through it; a duplicate id or an unknown harness capability is refused. |
| `reg.bundle` | `.mcext` package (text only) | **registry** | P2 | - | [`backend/app/services/extension_bundle.py`](../backend/app/services/extension_bundle.py) `PERSONA_ACTION`<br>[`backend/app/routers/extensions.py`](../backend/app/routers/extensions.py) `import` | Hand on a skill or persona package | Import creates pending approvals only. No UI yet. |
| `reg.bundle.code` | Code inside a package | **locked** | - | - | [`backend/app/services/extension_bundle.py`](../backend/app/services/extension_bundle.py) `contains_code` | Locked until a stage-2 ADR | `contains_code` refuses scripts, hooks, allowed-tools and inline shell. ADR-112 keeps it locked: an extension carries no server code. |
| `reg.vertical.backend` | Load a backend vertical | **registry** | P3 | - | [`backend/app/verticals/__init__.py`](../backend/app/verticals/__init__.py) `register_all` | An own feature as a folder with `register(app)` | ADR-044. An import error skips only that vertical. |
| `reg.vertical.frontend` | A vertical in the frontend | **hardwired** | P3 | - | [`frontend-v2/src/lib/verticals.ts`](../frontend-v2/src/lib/verticals.ts) `benchStudio` | - | A new vertical needs edits in `nav.ts` and a new route. |

### Cross-cutting

| Extension point | What | Status | Prio | Phone | Where (path · symbol) | Example | Note |
|---|---|---|---|---|---|---|---|
| `x.route_beacon` | Page view counter | **hardwired** | P2 | - | [`frontend-v2/src/lib/pageBeacon.ts`](../frontend-v2/src/lib/pageBeacon.ts) `export` | "Keep or remove" with numbers | Whether pages of building blocks are counted was not checked. |
| `x.kv_store` | Key/value storage per building block | **missing** | P3 | - | [`backend/app/models/user.py`](../backend/app/models/user.py) `UserSettings` | Settings of a building block | Per-user values live in `user_settings` today. ADR-112 S1 decides the store for extensions: 5 MB and 1,000 keys per extension (table `extension_kv`, plan step 5). |

### Foreign extensions: core services (ADR-112)

| Extension point | What | Status | Prio | Phone | Where (path · symbol) | Example | Note |
|---|---|---|---|---|---|---|---|
| `extensions.settings` | An extension's settings slot inside Settings › Extensions | **missing** · open to extensions · exception (ADR-112) | P2 | yes | [`frontend-v2/src/components/settings/sections.ts`](../frontend-v2/src/components/settings/sections.ts) `SECTIONS` | Connect the X account and set the monthly cap | ADR-112 §3, plan step 8: MC draws the connection part, the extension's own settings frame sits below it. `settings.section` itself stays closed. |
| `ext.files` | S2 file area per extension | **missing** · exception (ADR-112) | P2 | - | [`backend/app/services/x_publisher.py`](../backend/app/services/x_publisher.py) `validate_media` | Images and a video for a scheduled post | ADR-112 S2, plan step 11: PNG, JPEG, GIF, MP4 decided by magic bytes (today `validate_media` checks only the suffix); image 5 MB, GIF 15 MB, video 512 MB, 1 GB per extension. |
| `ext.connection` | S3 connection broker with the egress guard | **missing** | P2 | - | [`backend/app/services/address_classify.py`](../backend/app/services/address_classify.py) `classify_address` | OAuth login and declared calls to one service | ADR-112 S3 and §7a, plan step 9: https/443, declared public pinned addresses, no redirects, tokens only to `tokenHosts`. The guard `egress_guard.py` is shared with the ADR-113 website preview; whoever lands first builds it. |
| `ext.send_queue` | S4 send queue at a set time | **missing** · exception (ADR-112) | P2 | - | [`backend/app/services/scheduler.py`](../backend/app/services/scheduler.py) `LOCK_TTL_SECONDS` | A post at 08:00 tomorrow | ADR-112 S4 and §9, plan step 10: runs in the mc-worker singleton; lease, reconcile, at most 24 sends a day, a gap of at least 5 minutes. |
| `ext.media` | S5 media block (upload, wait, metadata) | **missing** · exception (ADR-112) | P2 | - | [`backend/app/services/x_publisher.py`](../backend/app/services/x_publisher.py) `post_media` | Chunked video upload with a processing wait | ADR-112 S5 and §7, plan step 11: core-owned, once per file; at most 4 images, or 1 GIF, or 1 video per action. |
| `ext.read` | S6 periodic read | **missing** · exception (ADR-112) | P2 | - | [`backend/app/services/scheduler.py`](../backend/app/services/scheduler.py) `LOCK_TTL_SECONDS` | Fetch the metrics of own posts once a day | ADR-112 S6, plan step 12: at least 1 hour apart, at most 24 runs a day, at most 5 calls a run; only `ownId` or fixed parameters. |
| `ext.proposal` | S7 agent proposal to an extension | **missing** · exception (ADR-112) | P2 | - | [`backend/app/routers/x_posts.py`](../backend/app/routers/x_posts.py) `media_paths` | An agent drafts a post with four images | ADR-112 S7, plan step 12: `POST /api/v1/agent/extensions/{id}/proposals`, closed schema, 64 KB, 20 open, never sends; file references checked like `validate_media` and copied into S2. Replaces the core agent route at parity (ADR-112 §14). |

## Locked on purpose

These places stay closed. Opening one needs a decision (ADR), not a
registry entry.

- `theme.tokens` — Colours and accent: DESIGN.md: one accent.
- `chat.header` — The chat header: Operator choice 2026-12-01: no state in the head. Replaces the old `chat.header.indicator` row.
- `composer.action` — A button next to Send: DESIGN K4: one action (microphone).
- `install.source` — Allowed install sources: ADR-015.
- `reg.bundle.code` — Code inside a package: `contains_code` refuses scripts, hooks, allowed-tools and inline shell. ADR-112 keeps it locked: an extension carries no server code.

## Stage 2: foreign extensions (ADR-112)

An extension carries no server code: a manifest, static UI in a sandboxed
frame, text skills and connection descriptions. It may contribute only to a
row with `open_to_extensions: true`; **a row without the field is closed**.
Server work is one of the core services in the group "Foreign extensions".
Rows marked as an ADR-112 exception (one real user so far, ADR-107 §4) carry
a `review_by` date once built; the guard fails after it. Known extensions,
which count as second users, are listed in
[`extensions-known.json`](extensions-known.json).

Open to extensions: `nav.page`, `palette.command`, `extensions.settings`.
