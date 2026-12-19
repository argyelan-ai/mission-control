# ADR-113 — Chat cards: a reference in the chat, resolved when shown, one registry

**Status:** Accepted (2026-12-12, operator decisions K-E1–K-E12 on the chat-cards concept) · amends ADR-107 §3 (the hardwired place `chat.teammate` becomes the registry `chat.card`) · builds on ADR-106 (a card is a chat event) and ADR-103 (the chat record stores it) · the sealed-chat rules, the agent write-route allowlist and the shared neutraliser are owned by the right-hand ADR (ADR-110, pending; see §6) · the voice tool `show` is not decided here but in an amendment to ADR-091 (§8) · `chat.card` stays closed to foreign building blocks (ADR-112, plugins stage 2, not yet written)
**Date:** 2026-12-13
**Scope:** Architecture/Direction · Frontend/Chat · Backend/Services · Backend/API · Voice · Security · Docs

> **Note (2026-12-15) — [ADR-110](110-right-hand-jarvis.md) has landed.** It records, from its side,
> what §6 and §7 state as requirements: the agent cards route as the fifth
> named write route of the sealed route allowlist (added by PR K1s, ADR-110
> §5), `write_card()` and `/cards/resolve` as emit points 4 and 5 (ADR-110
> §7), the one neutraliser module, and `chat:session`. The voice tool `show`
> stays undecided (ADR-091 addendum). Nothing in this ADR changes.
>
> **Note (2026-12-19) — [ADR-115](115-jarvis-is-the-live-voice.md): Jarvis is the live voice.**
> A Jarvis call is not a chat, so its results are **lines in the call view**
> (server-written text, a tap target, undo where possible), **not chat
> cards**. §6: K1s (cards from the sealed place) is shelved together with
> ADR-110 build step 7b; K1 for non-sealed agents is unaffected. §8: a voice
> tool `show` is not needed for Jarvis; the decision stays where it was for
> the per-agent chat voice. §9: the old popup is deleted with the PR that
> retires the old Jarvis (ADR-115 PR 9). §10 still holds for agent tools;
> for a Jarvis action, its result line and tap target are its card.

## Context

When the operator talks to Jarvis (or any agent) on the phone, the answer is
words only. "What are the agents working on?" comes back as a spoken list;
the operator then taps through pages to see the runs themselves. The concept
work asked: how does MC *show* the thing an answer is about — a run, later a
PR, a file, a memory entry, a cost figure, an approval, an image — under the
answer, in the chat transcript, on the phone?

What exists on `origin/main` today:

1. **Teammate rows are drawn by a hardwired chain.** `ChatMessage.tsx` picks
   `ChatErrorCard` for `source.kind === "error"`, `ChatNoticeCard` for
   `notice`, `SwitchCard` for `switch`, and `EventCard` for everything else.
   The catalog lists this place as `chat.teammate`, status **hardwired**
   (`docs/extension-points.json`). `chat.event` (how a chat event kind is
   drawn) is hardwired too and becomes a registry in **PR E1** (ADR-107 §3);
   today the stream reducer in `useChatStream.ts` drops kinds it does not
   know.
2. **MC already writes its own rows into a chat.** The runtime switch row
   (ADR-105, `chat_switch.py`, read back from the record, not pushed) and the
   install-request line (`routers/install_requests.py`, built but held behind
   `CHAT_LINE_ENABLED = False`). Both are `chat_events` rows; `kind` is a free
   string (`models/chat_record.py`).
3. **MC-written rows survive a bridge move since #1138.** `chat_record.py`
   keeps one list of `source_key` prefixes for rows MC writes itself —
   `switch:`, `install-request:` and, already reserved, `card:` —
   (`MC_KEY_PREFIXES`, `is_mc_key()`, `transcript_rows()`); the omp bridge
   move and `merge_strays` delete only transcript rows, and a ratchet in
   `test_chat_record_mc_rows.py` keeps every MC writer on a registered prefix.
4. **The chat record is off by default** (`chat_record_enabled = False` in
   `config.py`).
5. **The old voice popup is a second channel.** `POST /voice/display`
   publishes `memory`, `url`, `file` and `task` cards on the Redis channel
   `voice:display` (`_VOICE_DISPLAY_KINDS` in `routers/voice.py`) to a popup,
   not into the chat (`voice.card`, hardwired). Since #1139 its URL card
   loads no foreign favicon and opens `https:` only; since #1137 the page CSP
   (Caddy) allows images only from `'self'`, `data:` and `blob:`.
6. **A live call knows only its agent.** The voice call registry stores
   `agent_id` per call (`services/voice_live_tools.py`), not the chat. The
   cloud voice model has three tools (`send_to_agent`, `stop_agent`,
   `get_agent_status`; `services/voice_live.py`), and `build_status` already
   computes a neutralised run state.
7. **No sealed-chat machinery exists yet.** There is no `agents.sealed`, no
   scope `chat:session`, no `require_unsealed`, no `neutralise()` /
   `seal_text()`. They come from the right-hand build (ADR-110, pending). The
   agent's own-chat routes in `routers/chat_record.py` use `_own_chat` and
   require `chat:write`.
8. **No `goals` table yet** (ADR-109 V4 not built).

An audit before the concept found 0 cards shown in 72 hours of voice use:
the popup is not where the operator looks. The chat is.

## Decision

### 1. A card is a chat event that stores a reference (K-E1)

A card is one `chat_events` row with `kind = "card"`, written into the chat
it belongs to, with `source_key` = `card:<id>` — a prefix already registered
in `MC_KEY_PREFIXES`, so the bridge move and `merge_strays` keep it (#1138).

Stored payload, nothing more:

```
{ kind, ref, origin: { by: "agent:<id>" | "voice" | "mc", at }, v: 1, snapshot? }
search_text = NULL
```

- `ref` is an **MC identifier** (a chat id, a file id …), never free text.
  The only exception is `link`, whose `ref` is the address, checked as in §5.
- **No stored title.** A title fetched at write time would be read with the
  producer's rights — a second truth, and a leak in the "gone" state.
- **Snapshot only where the past value matters:** `metric` (value + time,
  shown only if the viewer may read that figure today), `text` (the text
  itself, neutralised), `link` (the host only — MC never fetches foreign
  pages to display them). Every other kind stores no data.
- `search_text` stays empty: cards are not found by chat search.
- A **choice card** (only from a future `show(kind, query)`, §8) stores
  `{kind: "choice", refs: [{kind, ref}, … max 3]}` — references, no titles.
  Each row resolves like its own card.
- The chat record is **required** (K-E4). With the record off the agent route
  answers `409 record_off` and the agent writes words only. A card attaches
  to the chat's current session the way the switch row does
  (`_current_session`); no session → `409 no_session`. Cards never create
  sessions.

### 2. One registry: `chat.teammate` becomes `chat.card` (K-E2)

- The hardwired place `chat.teammate` becomes the registry **`chat.card`**
  (`frontend-v2/src/extensionPoints/chatCards.tsx`, ADR-107 §2 rules). The
  catalog row is renamed and moves to status "registry" in PR R. No third
  card registry.
- **Two kinds of entries**, a field `data`:
  - `"inline"` — draws from the event itself: `switch`, `notice`, `error`,
    `event`, `text`, later the install-request line.
  - `"resolved"` — draws what the resolver returns (§3): `run` first, later
    `pr`, `memory`, `file`, `metric`, `link`, `image`, `video`.
- **Two inputs, one list, fallback as data.** Teammate rows (`role =
  teammate`, keyed by `source.kind`) and `kind = card` rows ask the same
  registry. The fallback is registry data, not an `if`:
  `fallback: {teammate: "event", card: "text"}`.
- **`chat.event` (PR E1) gets exactly one entry `card`** that hands the row
  to `chat.card`. Cards are not `chat.event` entries themselves: they need a
  resolver and a data shape.
- **A backend twin** `backend/app/cards/registry.py`: kind → data schema,
  resolver, read right, `snapshot`, `sealed_ok`. A parity test frontend ↔
  backend runs over `resolved` entries only (inline entries have no backend
  twin); a dummy `resolved` entry shows in the text chat **and** in the docked
  call.
- **States:** *loading* = a quiet skeleton · *gone* = only the kind plus "No
  longer available — deleted or no access" and Retry, **no title, no id**, so
  it never tells whether the target exists · *unknown kind* = the kind name
  plus "This app does not know this card kind yet" · *broken renderer* = the
  ADR-107 §2.7 error boundary with "Reload". Nothing disappears silently.
- **Approvals are no new card.** `components/chat/ApprovalCard.tsx` is the
  CLI's open permission prompt and stays outside the registry. The kind
  `approval` is exactly one entry: the right-hand request card (in
  `chat.card` and `inbox.card`), resolved through the right-hand resolve gate.
  `inbox.card` and `approval.type` stay with ADR-110.
- **Whoever comes first builds the registry.** Three builds want it: this
  ADR's PR R, the right-hand request card, and the capabilities page's card
  in the requesting agent's chat (ADR-111 P5). The first builds it; the
  others add entries.
- **Closed to foreign building blocks:** `chat.card` carries
  `open_to_extensions = false`. A foreign renderer in a sealed chat would sit
  outside the plain-text rule (§5). Opening it needs its own ADR.

### 3. One writer, one reader

- **One writer:** `write_card()` in `backend/app/services/chat_cards.py` is
  the only code that writes `kind = card` rows (ratchet). It runs every
  stored string (MC's `text`, a host, a `metric` label) through
  `seal_text(sealed, …)`.
- **One reader:** `POST /api/v1/cards/resolve {chat_id, items: [{event_id}]}`
  (max 20) is the only endpoint that returns card data.
  - **Logged-in users only.** An agent token gets 403, so no producer ever
    reads card content, and the route is outside the sealed-reachable set (it
    is part of the right-hand dynamic route probe).
  - The caller sends row ids only; MC reads `kind` / `ref` from the rows of
    that chat itself. Nobody can resolve an arbitrary `ref`.
  - Data is fetched with the **viewer's** rights. No right or target gone →
    the same "gone" state.
  - Every string in the answer goes through `seal_text` for that chat; each
    resolver returns through one shared `seal_fields()` wrapper (ratchet).
  - A short cache per viewer and row (30 s).

### 4. Push is a signal; the record is the truth

- `write_card()` publishes a **content-free** signal `{type: "card_added",
  chat_id, event_id}`: for an agent's main chat on the agent channel
  (`agent_chat_channel`), for a further chat on that chat's channel
  (`chat_live_channel`). The phone then loads from the record and
  `/cards/resolve`.
- The record is the only source on reload and on signal. A missed signal is
  found by the next read. A test writes a card into a further chat and
  checks the signal arrives only there (and the reverse); a test checks the
  signal carries no text.
- **The call knows its chat.** A live call gets a `chat_id` next to its
  `agent_id` (PR C), so cards land in the chat the call belongs to and the
  compact call bar can show "N cards".

### 5. Security lock

| Case | Rule |
|---|---|
| **Sealed chat** (Jarvis) | No card with a foreign address. `link` becomes host-only text: no open, no copy. Allowed: chat links, MC file routes. `pr` without open. Every resolver string neutralised (§3). |
| Not sealed, address from an agent | The card shows the origin. Open **only through the link sheet** with the full address and a warning (K-E9). |
| Addresses in general | `https:` only, checked in the backend; `noopener noreferrer`. |
| Foreign images | Never loaded by the client: no favicons, no previews, no remote thumbnails. The page CSP from #1137 (`img-src 'self' data: blob:`) backs this up. |
| MC's own media | Only through the existing MC media route. Video plays on tap only. |
| Foreign videos | Link card only, never embedded. |
| Renderers | Every string as **plain text**: no Markdown renderer, no `dangerouslySetInnerHTML`, no autolink. A test per `resolved` entry feeds the attack vectors (inline / reference / auto links, `<img>` / `<a>`, `data:`, protocol-relative URLs, image Markdown pointing at a probe URL, links into `/api/v1/…`) and checks no `<a>` and no `<img>` in the DOM. |
| A producer probes a foreign id | "does not exist" and "may not see it" give **the same** answer and status (§7). |
| A viewer without the right | "gone", without title. |
| Injected cards | A card never acts on its own. The only card that changes state is the approval request card, and it needs a tap with the full wording shown. |
| Website preview with image | **Not in this ADR** (K-E8): its own operator yes later, with six merge gates (fetch only after a tap "Load preview"; fetch and decode in an isolated worker without DB, Redis or secrets; IP pinned and re-checked after every redirect; max 3 redirects, 2 MB, 5 s, no cookies; pixel limit before decode, no SVG, no animation, re-encoded without metadata; served only by MC image id) and an SSRF test (private, loopback, link-local v4+v6, redirect to internal, DNS rebinding, `file:` / `gopher:`) as a merge gate. |

**One neutraliser.** `neutralise()` / `seal_text()` exist **once**, shared
with the right-hand work. Whoever lands first — the right-hand build or this
ADR's PR W — builds the module; the other imports it. No `card_text()`.

### 6. Sealed agents come last (K-E11)

`sealed` is one lookup: `agents.sealed` of the place the chat belongs to
(`chats.legacy_agent_id` → `agents`). A producer may write only into its own
chats, so the producer is always that place; the voice is not a place. A
missing value raises `SealStateUnknown` (loud). `write_card()` and
`/cards/resolve` are **emit points 4 and 5** of the right-hand strict-output
rules; ADR-110 records them, the agent write route and its allowlist line
from its side when it lands. This ADR states them as requirements and does
not amend ADR-110.

- **K1 proves cards with a non-sealed agent** that already has mc-mcp. The
  agent route carries `require_unsealed`: a sealed token gets 403, the static
  route probe stays green.
- **K1s (sealed, Jarvis)** removes `require_unsealed` from the card route
  **and** adds the allowlist line, in one PR, only after the right-hand
  pieces it needs (mc-mcp for omp with the seal gate letting `mc_card`
  through, read routes so Jarvis finds chats, Jarvis's place itself). A "no"
  after the measurement therefore never changes the sealed list.

### 7. Producers: the local agent first (K-E3, K-E12)

- **`mc_card(kind, ref)`** in mc-mcp, backed by
  `POST /api/v1/agent/me/chats/{chat_id}/cards`, **own chat only** (the same
  `_own_chat` check as the agent's own-chat routes).
- **Scope: `chat:write` or `chat:session`**, like its neighbour routes — no
  new scope, no migration (K-E12, `chat:session` = "lead your own chats"
  from the right-hand build). Until `chat:session` exists the route needs
  `chat:write`.
- **The producer may name only what it can read.** MC checks at write time
  whether the producer could see the target with its own read routes: `run`
  (`ref` = a **chat id**; MC derives the agent from `chats.legacy_agent_id`
  and the run state from `build_status`) → a chat whose place is on the
  producer's own board, or for sealed places a chat visible to it through
  its chat read scope. Other kinds: the read scope of their route.
- **No existence oracle, no content back.** Every answer is `{ok, count,
  kinds, ambiguous}` with the same status code: "does not exist" and "may
  not see" both give `{ok: false, count: 0, kinds: [], ambiguous: false}`;
  `ok: true` means only "reference stored". `mc_card` takes an exact `ref`,
  so `ambiguous` is always false.
- **Only MC writes `text` cards** (its own notices, e.g. "card could not be
  resolved"). No producer can pass text.

### 8. The voice tool `show` is not decided here (K-E7)

A cloud voice tool `show(kind, query)` is faster than the local path but
puts a tool into the cloud model's hands. It comes, if at all, **after the
measurement** (§11) and only through an amendment to ADR-091 (Proposed;
"no hands", "never tool output"). Even then it returns only `{ok, count,
kinds, ambiguous}` — never card content — and is offered only when the
browser reports the capability `cards: 1` and a chat is bound to the call.
The voice reads out the agent's **answer**; it never sees **card data**.

### 9. The old popup ends (K-E10)

#1139 removed the foreign favicon and limited the URL card to `https:`
(PR 0). Nothing else is rebuilt there. `POST /voice/display`, the
`voice:display` channel, `_VOICE_DISPLAY_KINDS` and the catalog row
`voice.card` are deleted in the same PR as the right-hand voice step that
replaces them (PRINCIPLES §3 rule 6: a crutch carries its expiry).

### 10. The principle: every feature Jarvis can work with ships its card

> **Show, don't only tell.** Every tool that the voice or an agent can read
> ships a card — one entry in `chat.card` (kind, data shape `inline` or
> `resolved`, a server-side resolver that uses the viewer's rights, a
> plain-text renderer, EN+DE labels, loading and gone states, a tap target)
> — or declares `noCard` with a one-line reason.

This is **part of done** for such a feature, not a follow-up:

- Every mc-mcp tool catalog entry (the right-hand tool catalog) and every
  voice tool (`TOOLS`) declares `card: <kind>` (present in `chat.card`) or
  `noCard: <reason>`; a guard test on the catalog enforces it from PR K1.
  Today: `send_to_agent` = `noCard: "forwards words, the agent answers"`,
  `stop_agent` = `noCard: "control action"`, `get_agent_status` =
  `card: run`.
- The review question "**Which card does this tool show, or why none?**"
  joins the ADR-093 question in AGENTS.md "Before you ask for review" with
  PR R, when there is a registry to point at; PRINCIPLES §7 carries the rule
  from this ADR on.
- New kinds after `run` wait for the measurement (§11). `task` waits for the
  `goals` table (ADR-109 V4).

### 11. Build order

Each PR small, with its own tests and sabotage probe:

| # | PR | Risk | State |
|---|---|---|---|
| **F** | Bridge move keeps MC-written rows; one prefix list with `card:` reserved; writer ratchet | red (data loss fix) | **done, #1138** |
| **0** | Voice URL card: no foreign favicon, `https:` only | green | **done, #1139** |
| **ADR** | This ADR | green | this PR |
| **R** | `chat.teammate` → registry `chat.card`; switch / notice / error / event / text as `inline` entries; fallback as data; empty backend twin; parity test over `resolved`; catalog row renamed; AGENTS.md review question | yellow, visible → 390 px pictures (must look the same) | |
| **E1** | `chat.event` registry (already planned, ADR-107) + one entry `card` → `chat.card` | yellow | |
| **C** | The call knows its `chat_id`; card signal per chat with the further-chat test; "N cards" in the compact call bar | yellow | |
| **W** | `write_card()` + `/cards/resolve` + plain-text renderer test + ratchets + vectors + sabotage + gone state + `useChatCards`; builds or imports the neutraliser (§5) | red (writes chat data) | needs `agents.sealed` and `chat:session` from the right-hand build |
| **K1** | `run` resolver + renderer + i18n; agent route (`chat:write` or `chat:session`, **plus `require_unsealed`**) + mc-mcp `mc_card`; tool-catalog guard; measurement points. Proven with a non-sealed agent that has mc-mcp | yellow, visible → pictures | needs the right-hand tool catalog with scopes |
| — | **4 weeks of measurement** (§12) | | |
| **K1s** | Sealed case (Jarvis): drop `require_unsealed` **and** add the allowlist line, one PR; acceptance in the sealed place | yellow | needs the right-hand sealed pieces (§6) |
| later | `show` (ADR-091 amendment, K-E7) · `pr`, `memory`, `file`, `metric`, `link`, `image` / `video`, one PR each · `approval` with the right-hand request card · `task` after ADR-109 V4 · preview after K-E8 | | |

**Order: F → 0 → ADR → R → E1 → C → W → K1 → 4 weeks measuring → K1s.**
F, 0, ADR, R and C need nothing from other builds. If E1 stalls, W and K1
wait; if the right-hand pieces stall, W and K1 wait — on purpose: without
`sealed` and the tool catalog the locks in §5–§7 are not testable.

### 12. Measurement (K-E5, K-E6)

The first kind is `run` (who works on what, since when, which step; action
"Open chat"): MC data only, no GitHub access, and a chat link is allowed even
in a sealed chat. After K1, four weeks of measuring:

| # | Signal | Source | Bar |
|---|---|---|---|
| 1 | Cards shown per call | `kind = card` rows with `origin.at` inside the call window | context |
| 2 | Cards tapped ("Open chat") | a small counter added in K1 | context |
| 3 | Time question → card | message timestamp vs. card row | **median ≤ 6 s, 90 % ≤ 10 s** |
| 4 | The operator's verdict | one question after 2 and after 4 weeks: "Did the cards help? Yes/No" | Yes |

- **More kinds** when signal 4 = Yes **and** (signal 2 ≥ 10 **or** signal 1
  ≥ 20). A card that helps without a tap does not fail.
- **Signal 3 missed** is no stop; it is the reason to consider `show` (§8).
- **On "No":** R, F, C and E1 stay (they serve other purposes). Removed in one
  PR: the `run` entry, `mc_card` and its route (and the allowlist line, if
  K1s landed), `/cards/resolve`, `write_card()`. The operator decides.

## Alternatives

- **A separate channel (extend `voice:display`):** exists today, but a second
  truth and popup-only; the operator does not look there. → rejected; the
  popup ends (§9).
- **The agent writes the finished data into the card:** simple, but text
  from a model reaches a sealed chat unchecked. → rejected.
- **Store data or a title at write time:** the history would read without
  resolving, but it is a second truth, read with the producer's rights, and
  leaks existence in the gone state. → only `metric`, `text` and the `link`
  host.
- **Cards as `chat.event` entries:** one registry fewer, but cards need a
  resolver and a schema. → rejected; one `card` entry in `chat.event`
  delegates.
- **A new card registry beside `chat.teammate`:** two places for "special
  rows in a chat". → rejected (K-E2).
- **The cloud voice sets cards first (`show`):** fast, but a cloud tool
  before the ADR-091 amendment and before any measurement. → later (K-E7).
- **A new scope `cards:show`:** fine-grained, but a migration and a change
  to the right-hand scope list for no gain. → rejected (K-E12).
- **A live-only mode without the chat record:** cards would vanish on
  reload and could not be resolved. → rejected (K-E4).
- **Prove it in Jarvis's sealed chat first:** needs three more right-hand
  pieces before the first card. → a non-sealed agent first (K-E11).
- **Measure first, no principle:** without the rule a fixed list grows again.
  → principle yes, with `noCard`; one kind, then measure.

## Changing it later (ADR-093)

- **View:** cards sit in the chat history with their origin; the catalog
  shows `chat.card` and its entries.
- **Test:** each `resolved` entry has the dummy test (text chat and docked
  call) and the plain-text vector test.
- **New kind:** one entry in `chat.card`, one backend twin entry with
  resolver and read right, EN+DE labels — never a branch in
  `ChatMessage.tsx`.
- **Remove:** a kind is one entry; removing it leaves old rows as
  "unknown kind" cards, never a blank.

## Consequences

### Positive
- One truth per card: the MC data, read with the viewer's rights, current
  every time the chat is opened.
- Special chat rows (switch, notice, error, install line, cards, approvals)
  have one registry instead of an `if` chain.
- Producers never receive card content and cannot probe for existence.
- No foreign image is ever loaded; sealed chats carry no foreign links.
- The first slice costs nothing extra at runtime (local agent, no cloud call).

### Negative
- Cards need the chat record on; with it off there are no cards.
- The local path is slower than a voice tool would be (signal 3 measures it).
- W and K1 wait for E1 and for right-hand pieces; K1s waits longer.
- Each future kind needs a resolver, a read-right check and a vector test —
  more than "draw what the model sent".

## References

- Code on `origin/main` (2026-12-13): `frontend-v2/src/components/chat/ChatMessage.tsx`
  (teammate chain), `frontend-v2/src/hooks/useChatStream.ts` (reducer drops
  unknown kinds), `backend/app/services/chat_record.py` (`MC_KEY_PREFIXES`,
  `is_mc_key`, `transcript_rows`), `backend/app/services/chat_record_import.py`
  (bridge move), `backend/app/models/chat_record.py` (`chat_events`),
  `backend/app/services/chat_switch.py` (`_current_session`, switch row),
  `backend/app/routers/install_requests.py` (`CHAT_LINE_ENABLED`),
  `backend/app/routers/chat_record.py` (`_own_chat`),
  `backend/app/redis_client.py` (`agent_chat_channel`, `chat_live_channel`),
  `backend/app/services/voice_live.py` (`TOOLS`, `build_session_config`),
  `backend/app/services/voice_live_tools.py` (call registry, `build_status`),
  `backend/app/routers/voice.py` (`/voice/display`, `_VOICE_DISPLAY_KINDS`),
  `frontend-v2/src/components/voice/cards/UrlCard.tsx`, `Caddyfile` (CSP),
  `scripts/mc-mcp.py`
- Catalog rows: `chat.teammate` (→ `chat.card` in PR R), `chat.event`
  (PR E1), `voice.card` (removed with the right-hand voice step),
  `inbox.card`, `approval.type` (`docs/extension-points.json`)
- PRs: #1137 (page CSP `img-src`), #1138 (MC-written rows survive the bridge
  move, `card:` prefix reserved), #1139 (voice URL card without favicon,
  `https:` only)
- Related ADRs: ADR-091 (live voice, Proposed; `show` only by amendment),
  ADR-093, ADR-103, ADR-105, ADR-106, ADR-107 (§3 amended), ADR-109 (`task`
  waits for `goals`), ADR-110 (right-hand ADR, pending; owns sealed chats,
  the agent write-route allowlist, emit points 4/5 and the shared
  neutraliser), ADR-111 (capabilities card in the requesting agent's chat is
  a `chat.card` entry), ADR-112 (plugins stage 2, not yet written;
  `chat.card` stays closed to it)
