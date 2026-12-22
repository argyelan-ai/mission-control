# Mission Control — Roadmap

Where the project is on the direction set in
[ADR-102 — MC is the cockpit for your AI](decisions/102-cockpit-direction.md)
(principle 2 amended by [ADR-106](decisions/106-everything-is-a-chat.md)).
The rules behind it: [PRINCIPLES.md](PRINCIPLES.md).
The long-term target (one system on many devices, one app): [VISION.md](VISION.md).

No dates are promised. The order is: first MC becomes something the operator
uses daily, then it becomes installable for others. Every stage ends with
something the operator can see and use. The operator decides at each stop
point whether to continue, reorder or stop.

**Status words:** `done` (merged and live, with PR) · `in progress` (started,
not all acceptance checks passed) · `next` (ready to start) · `later`
(waits for an earlier stage or a stop point).

**Before this roadmap:** the previous roadmap (stages E0–E6 under ADR-085 to
ADR-101) delivered, among others: the measuring layer (usage baseline per
week and source, the route beacon for page views, #692), the switch lock
across engine families, the head launcher and night shift as opt-in
previews, chat features (live diffs, todo panel, cache rate, question cards
and plan mode, tool screenshots), and the removal of several dead verticals.
Its full text is in the git history of this file (`git log -p -- docs/ROADMAP.md`).

---

## Stages

| Stage | After it, the operator can … | Content | Clarify first | Operator's call | Status |
|---|---|---|---|---|---|
| **0** — write down the direction | … rely on every helper reading the new direction in the repo instead of the old one | ADR-102, PRINCIPLES and this roadmap · three checks that decide later stages, without rebuilding anything (see Open checks) · sort the open PRs: finish, close or park — some belong to the old direction (for example #515 task detail, #871 lead agent at first run) | — | Which open PRs to close | in progress |
| **1** — the chat is home | … open MC, land in the last chat, see all chats with their state on the left, and pick model and harness per chat | New navigation (the variant the operator chose) · box speed in the chat's state line (the line under the input was removed 29.11.2026) · chat list with state and search (N4) · chats instead of fixed agents — changes how MC stores conversations, the largest piece · polish of history and input (N1, N2) · approvals with three fixed buttons and a permission level per chat (N3) | What becomes of today's agents and their histories? Where does a chat's working folder live? How does the list look on the phone? | Pictures (phone first) before anything visible goes live | in progress (#1037 shell, #1059 new chat, #1081 chat list, #1085 ADR-106 cut 1) |
| **2** — clean up: fewer pages, projects instead of tasks | … use a short menu (chat, models, knowledge), projects as folders, and honest numbers in Insights | The task page goes; a project is a folder with its chats and knowledge · knowledge in one place: notes, skills, project knowledge · every page gets a verdict: core, module or removed, each removal with evidence (page views) and a way back · Insights: one switch all / cloud / local for the whole page, with cost; local usage priced at API prices · the separate voice assistant goes, voice becomes a function in every chat | What happens to old tasks and their data (way back)? Scheduled runs and loops: core or module? | The list "stays · module · removed" per page | later |
| **3** — models and devices in the core | … switch the model mid-chat without losing the thread, and set up a new device from MC | Model switch with hand-over of the conversation (N5) · many providers through one seam (ACP), depending on the stage 0 check · devices page in the core: GPU boxes, Windows PCs, later others · first start finds installed agents and projects instead of creating sample agents (N7) · Tailscale set up from MC | How much of the conversation moves on a switch? Which providers first? | Little: mostly invisible, goes live after tests and a counter-check; anything visible as in stage 1 | later |
| **4** — a real product | … have someone else install MC in one step on Mac, Windows or NAS, and everything works | One-step install; Windows means the MC server runs on Windows · update by button with backup and way back (decided in ADR-094) · several users · an automatic test of every feature on a fresh install before every release (a start: open PR #873) · modules with a fixed interface, installed from a file or a pinned URL — no marketplace in round 1 (ADR-112); first candidate: X posts as an extension (X leaves the core only at parity), then news | The interface for built-in parts is decided (ADR-107), and so is what a foreign extension may do (ADR-112: no server code, a sandboxed frame, seven core services, declared calls behind an egress guard). Open: how much of ADR-094 is built? | Whether and when MC is promoted publicly (outside effect) | later |
| **5** — the phone app | … get a notice on the iPhone, approve with one tap, and dictate a message | Own iOS app for all of MC: notices only for what matters, one-tap approvals, widgets · dictation: text lands in the input, sent only on tap (N6) · messages wait while there is no network (N8) | How the app is built. How notices arrive without content sitting at a third-party service (iPhone notices always pass Apple's push service — what they contain is the question) | Money: a paid Apple developer account; other costs not clear yet | later |

## Packages N1–N8

Chat and phone patterns rebuilt independently (ADR-102 principle 9). The
status column says what has started.

| Package | What | Stage | Needs first | Status |
|---|---|---|---|---|
| N1 chat history | Duration in the tool line, an "answer only" detail level, a "changed files" card under the answer, a helper line ("4 helpers, 3 working") | 1 | — | next |
| N2 input | `@` files, quote an answer, long pasted text becomes a file | 1 | — | in progress (`@` files: #1032) |
| N3 approvals | Three fixed buttons, typing an answer = no with a reason; four permission levels per chat | 1 | What each harness supports in levels | later |
| N4 chat list | Chats instead of agents, state per row, search, pin; "+ New" always fresh, chat names, the agent's main chat pinned, the lead's earlier sessions read-only, notebook (ADR-106) | 1 | Picture round with the navigation | in progress (#1068 and #1074 search, #1081 rename/pin/archive, #1085 chat mode per agent) |
| N5 model switch with thread | The conversation moves along when model or harness changes | 3 | Spec and ADR; the stage 0 check of what survives today | later |
| N6 dictation | Speech to text in the input, sent only on tap | 5 | Where recognition runs (local) | later |
| N7 first start | Finds installed agents and projects | 3 | ADR-102 (this change) | later |
| N8 notices to the phone | Approval notice, queue without network | 5 | The own iOS app | later |

## Counter-positions considered

- **Phone app earlier.** With Slack, Telegram and Discord off, no notice
  reaches the phone until stage 5. If that hurts in daily use, a simple
  notice moves forward; which way works for it is not checked.
- **Product earlier (stage 4 before 1).** Makes sense if others should
  install MC soon. Catch: the install gets polished for a surface that
  changes right after.
- **Clean-up first (stage 2 before 1).** Less code makes every rebuild
  easier. Catch: nothing new to see for a long time, and MC stays hardly
  used.

## Parked, not in the order

- A phone agent and "share to MC" (an inbox for raw material).
- Check a DeepSeek harness.
- External harnesses working cards over MCP (ADR-101, built, deferred).

## Open checks

Each is answered by the stage in brackets; none of them rebuilds anything.

| Open check | Decides |
|---|---|
| Does the open agent protocol ACP carry Claude Code and Codex, not only omp? (0) | Stage 3: many providers through one seam |
| What survives a model or harness switch mid-chat today? (0) | N5 |
| Does the Windows installer (`setup.ps1`, sets up WSL2 and Docker) run cleanly today? (0) | Stage 4: Windows as an equal platform |
| Which pages are opened at all? | **Answered:** the route beacon (`POST /api/v1/usage/page`, #692) records views per route since 2026-09-28. The numbers feed stage 2's verdicts and stay out of this repo |
| How long each stage takes | Unknown on purpose; no dates until a stage is planned in detail |

## Watch list

Checked 15 minutes a month (PRINCIPLES §3 rule 8). A hit can make a planned
build unnecessary — check here before building.

| Watch | Why it matters here |
|---|---|
| Coding-CLI and harness changelogs: ACP support, local-model subagents, remote start with long-lived tokens | Stage 3 providers; fewer own adapters |
| Engine-side protection against model eviction (swap proxies) | Could replace the switch lock and part of the device management |
| Subscription plan and usage-limit rules | Sets what cloud fallback costs and the usage share for automatic heads |

The coherence thread (product map and `kz check`, [docs/produkt/README.md](produkt/README.md))
runs alongside every stage and gates nothing. The extension-point registries
(ADR-107 stage 1, built-in entries only) are built alongside stages 1–2 and
gate nothing; their status is the catalog in [docs/extension-points.md](extension-points.md).

**Withdrawn (operator decision 2026-12-22, [ADR-117](decisions/117-chat-core.md) §14):**
the exception to the task-core freeze of
[ADR-109](decisions/109-tasks-profiles-learning-agents.md) (2026-12-07). The
new task overview and its table are not built; the old task core stays
frozen and is removed in the late retirement stage, together with the fixed
agents, after a list, a backup and a separate yes of the operator.
Profiles, `mc reload` and self-saved skills follow in the build order of
ADR-109, next to stages 1–2 and after the projects slice (ADR-108).

**Capabilities page ([ADR-111](decisions/111-capabilities-page.md), operator decision 2026-12-12):**
the frozen skills page is unfrozen and rebuilt as "Capabilities" (one registry, one writer, no "all"),
in small PRs next to stages 1–2 (read registry #1133 and operator-only writes #1134 done); adding
skills and programs waits for the operator minimum on all approval resolvers (MC, quick-resolve link,
chat-channel buttons), the first small PR of the right-hand build.

**Chat cards ([ADR-113](decisions/113-chat-cards.md), operator decision 2026-12-12):**
cards under chat answers (first kind: a run), stored as a reference in the chat and resolved when
shown; order F → 0 → ADR → R → E1 → C → W → K1 → four weeks of measurement → K1s (Jarvis),
next to stages 1–2 (F #1138 and 0 #1139 done); new kinds only after the measurement.

**Sealed workloads ([ADR-114](decisions/114-sealed-egress.md), operator decision 2026-12-14):**
a sealed container gets no network at all; one Unix socket leads to one egress guard that rebuilds
every request against an allow-list, attaches the credentials and logs before it forwards (fail
closed). Four small PRs, invisible (done, #1153–#1157); the by-hand pre-trial was repeated as the
gate and passed every row (2026-12-15).

**The right hand ([ADR-110](decisions/110-right-hand-jarvis.md), operator decisions E1–E5 of 2026-12-12):**
Jarvis in front as a normal, sealed chat place: it reads through a fixed tool catalog and changes
things only through request cards the operator taps in MC. Order 0 (the ADR) → 1 (flag, scopes,
route allowlist and probe) → 5 (the sealed place on ADR-114) → 2 (chat read routes, neutraliser) →
4 (tool catalog in `mc-mcp`) → by-hand acceptance trial S2 → 7a (stage 1: read only) → 3 → 6 → 7b
(stage 2: cards), next to stages 1–2; the old voice worker is retired two weeks after the new
place starts.

**One chat core ([ADR-117](decisions/117-chat-core.md), operator go-ahead 2026-12-22):**
the accepted target picture of the chat is built on one core instead of five input paths and four
writers: entries with `rev`, turns and requests as entries, server-side state, one journal per
adapter, one ingester, one read path with catch-up. Order: the core for the ACP harness first,
invisible and in shadow next to the old path, switched over by cases (replayed recordings, random
interruptions, a scripted run, two days of real use) → the new chat view on the core → requests →
a chat without an agent (own place, profile, model window) → message actions → Claude Code as a
second adapter (only while the subscription alone pays) → the computer panel → retiring the fixed
agents as a stage of its own (the list, a backup and a separate yes before any deletion) → the
deletion list. Every stage is accepted on the phone against the prototype.

---

## How to update this file

1. **Change a status only with evidence:** the PR number for `done`, the
   passed acceptance check for moving a stage. Never promise a date.
2. **Stop points are the operator's call.** Record the decision (and, for a
   reversal, the new ADR) before changing anything after a stop point.
3. **New work enters as a measured gap** (PRINCIPLES §2 rule 3), not as a
   wish; add it to the stage where it was measured.
4. **Keep it one page.** Details belong in ADRs and PR descriptions; link
   them instead of copying.
5. **Public repository:** no personal names, agent names, host names or
   paths — "the operator", "GPU boxes".
