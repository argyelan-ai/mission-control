# AGENTS.md — rules for coding agents in this repository

Read this first; it points to the rest. Human contributors: see
[CONTRIBUTING.md](CONTRIBUTING.md) — the same rules apply to you.

## The goal — judge every change against it

**MC is the cockpit for your AI: one chat, your models and devices, your
knowledge. On your own hardware, as simple as Claude, installable by anyone**
([ADR-102](docs/decisions/102-cockpit-direction.md); the ten principles are
[PRINCIPLES §1](docs/PRINCIPLES.md)).

- **Everything is a chat.** No fixed, long-running agents; an agent is only the
  starting point of a chat ([ADR-106](docs/decisions/106-everything-is-a-chat.md)).
- **Harness × runtime, freely and cross-wise**, per chat, local first, cloud as
  fallback ([ADR-086](docs/decisions/086-harness-runtime-cross-switch.md)).
- **The phone is a full client.** Anything visible is judged on the phone first.
- **A slim core, extended through registries and extension points** — never
  through a special case or a second path beside an existing one
  ([ADR-093](docs/decisions/093-user-configurable-and-extensible.md),
  [ADR-107](docs/decisions/107-extension-points-and-building-blocks.md), PRINCIPLES §3.10–11).
- **Simplify before extending.** What nobody uses goes away, with evidence.

A change that serves none of these, or solves its case alone next to an
existing mechanism, needs the operator before it is built.

## Where the truth lives (look here, not in memory)

| Question | Where |
|---|---|
| Build, evidence, decision, language and UI rules | [docs/PRINCIPLES.md](docs/PRINCIPLES.md) |
| Current stage, what is next, what is stopped | [docs/ROADMAP.md](docs/ROADMAP.md) |
| Decisions and their reasons (index + template) | [docs/decisions/README.md](docs/decisions/README.md) |
| Architecture, "where do I change what" | [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md) |
| Product and design | [PRODUCT.md](PRODUCT.md) · [DESIGN.md](DESIGN.md) + [docs/design/ui-craft.md](docs/design/ui-craft.md) |
| Product map, rule register, known gaps (`kz check`) | [docs/produkt/README.md](docs/produkt/README.md) |
| What each harness can do in MC | [docs/harness-matrix.md](docs/harness-matrix.md) (generated from `docs/harness-matrix.json`) |
| Integrating a harness, or a new mode of one (what to prove) | [docs/harness-dev-ring.md](docs/harness-dev-ring.md#integration-checklist--new-harness-or-new-mode) |
| Extension points (where a new panel, page, command, section or card docks) | [docs/extension-points.md](docs/extension-points.md) (generated from `docs/extension-points.json`) |
| What really blocks (CI jobs, hooks, guards) | [tools/guards/GATES.md](tools/guards/GATES.md) |

- **Decisions** that change direction or replace an older one are a new ADR
  (the old one gets marked, never rewritten); rules and stages go into
  PRINCIPLES / ROADMAP in the same PR. Chat, memory and run records are not
  decisions until they land here; new product or rule knowledge goes into the
  repo by PR. Operator memory outside this repo is the past, not a source of
  truth — check current `origin/main` first.
- **Private overlay:** if `CLAUDE.local.md` exists next to this file, read it
  too (the operator's private operating details, never in git).

## Before you build: context brief (max. 60 lines)

Before the first code change, in your plan or run record (not in the PR).

1. **Base:** `git fetch origin` — sha of `origin/main`, how far your branch is behind.
2. **Does it already exist?** `git grep` for the endpoint, command, table,
   setting or component you are about to add. Name what you found (path).
   A further provider, harness, recipe, panel or menu entry is an entry in
   the existing registry or list — not a new branch in shared code, not a
   sibling next to it.
3. **Which decision applies?** Matching ADRs (`grep -il <keyword> docs/decisions/*.md`),
   PRINCIPLES / ROADMAP lines, and ideas that were rejected or retired.
   Building against a decision needs the operator, not a workaround.
4. **User flow:** which thing the operator wants to get done gets better, and
   what comes right before and after your change.
5. **Scope:** the paths you will touch. Deleting outside the job is not allowed.

## While you build

- A branch (`feat/…`, `fix/…`, `docs/…`), never `main`. Conventional commits.
- A failing test first, then the change: red before, green after, and break the
  code once on purpose to see the test fail (PRINCIPLES §4).
- **Keep the machine quiet:** run the tests of what you touched
  (`cd backend && pytest -q tests/test_x.py` ·
  `cd frontend-v2 && npx vitest run <file> --maxWorkers=2`). Full suites
  (`pytest -q` · `npx tsc --noEmit && npm run test:run -- --maxWorkers=2`) once
  before pushing; CI runs them again.
- **No harness, runtime or agent names in conditions** outside the harness
  layer (`harness_compat.py`, `harness_catalog.py`) — backend and frontend.
  The frontend renders what the backend reports as capabilities (for example
  the `capabilities` block of the chat history, the chat mode of ADR-106).
  Guard: `backend/tests/test_harness_comparison_ratchet.py` — the count per
  file may only fall.
- **UI text only through i18n:** every key in `en.json` **and** `de.json`,
  one language per screen, no hardcoded string ([docs/i18n.md](docs/i18n.md)).
- **Repository language is English** — so anyone can contribute. Code,
  comments, docstrings, log and exception messages, prompts, commit messages,
  PR titles and bodies, docs, ADRs, YAML/JSON keys and descriptions, test
  names: all English. German exists only as an optional **UI translation**
  (`frontend-v2/messages/de.json`, docs/i18n.md) and in tests that check that
  German UI text. Older German text is being translated batch by batch
  ([docs/english-sweep.md](docs/english-sweep.md)); **new German is not
  allowed**, also not "to match the file". Guard:
  `backend/tests/test_english_only_ratchet.py` (`python3
  scripts/german_text_scan.py`) — the German line count per file may only fall.
- **Public repository:** no secrets, tokens, personal names, host names, private
  addresses or home-directory paths in code, fixtures, docs, commits or PR
  bodies. Before pushing: `python3 scripts/privacy-scan.py` must exit 0.

### Anything visible in `frontend-v2/`

[DESIGN.md](DESIGN.md) is the only design rule source (read its **Composition (binding)**
table, K1–K14, first); [docs/design/ui-craft.md](docs/design/ui-craft.md) is
the procedure: fix vs. structure, steps, ratchet and `design:budget`, rubric.

- **Dialogs, menus and sheets render into `document.body`** (portal), so a
  clipped or masked parent cannot hide them (DESIGN.md, Portal rule).
- **Click every new or changed action live** at desktop 1440 px **and** phone
  390 px and keep a picture of each. A green jsdom test does not prove that
  something is visible or reachable.
- Pictures go into the run record, **never** into the public PR. A **structure**
  change (new block, new page, rebuilt header) is not merged before the
  operator has seen the phone picture (K14).

## Before you ask for review

Every review (self-review, fresh reviewer, PR review) answers **the three
reviewer questions**, with evidence:

1. **Does it already exist?** Is something built twice, or is existing behaviour lost?
2. **Which decision applies?** Does the change contradict an ADR, a PRINCIPLES
   rule or a rejected/retired idea?
3. **What comes before and after in the user's flow?** Does every affected flow
   still reach its end — is a button missing, or is something useless (nobody
   calls or sees it)?

Plus, for every new feature or component (ADR-093): **how does the user change
it later?** — view, test, replace, remove in the MC UI.
And for every tool the voice or an agent can read (ADR-113 §10): **which card
does this tool show, or why none?** — one entry in the `chat.card` registry
(`frontend-v2/src/extensionPoints/chatCards.tsx`), or `noCard` with a
one-line reason.

Then: the effect is proven, not only the test (PRINCIPLES §4.1) · **CI is green
on the PR's head commit** before you ask the operator for a merge or a visual
OK · the report says what the operator can see or click, not what the code does.

## Merging — no bypass, ever

- `main` is protected by a ruleset with a merge queue and required checks.
  Agents never use `gh pr merge --admin`, never disable or edit rules or
  checks, never push around the queue — not even for an urgent fix.
- Heads and unattended agents never merge at all; merges follow the
  operator's merge rule. The lead agent merges only via MC's merge gate
  (`mc pr merge`, ADR-089) — not built yet, so until then it does not merge
  on its own either.
- **Every bypass is counted and reported:** `bypass: <n> — <why>` in the run
  record and to the operator. An unreported bypass is a failed job.

## Rules that bite (from past incidents)

- **Migrations:** one Alembic head only (`cd backend && alembic heads`, guarded by
  `backend/tests/test_alembic_chain_integrity.py`); check for a colliding revision first.
- **Templates are the source** for agent files (ADR-006): edit `backend/templates/`,
  never patch rendered output or DB copies.
- **Harness facts** live in `docs/harness-matrix.json`. Change anything
  harness-related (a registry in `harness_compat` / `host_harness_adapter` /
  `compose_renderer`, a bridge, an image, chat or comms support) → update that
  file and run `python3 tools/render-harness-matrix.py`
  (guard: `backend/tests/test_harness_matrix.py`).
- **Runtime switches** go through `backend/app/services/agent_runtime_switch.py`; never set
  `agent.runtime_id` directly. Hosts resolve via `backend/app/services/host_resolver.py`.
- **Secrets vs credentials** (ADR-033): system tokens in `secrets`, task logins in
  `credentials` — referenced by id, never inline.
- **FastAPI routes:** static segments (`/tasks/reorder`) before parameterised ones (`/tasks/{id}`).
- **Deploys and live writes** are not agent work: no `docker compose up`, no DB
  writes, no restarts of live services from a coding session. Only exception:
  the lead agent via MC's deploy gate (`mc deploy`, ADR-089) — not built yet,
  so until then this rule applies to it too.
