# HANDOFF — Frontend v3 Redesign ("Control Room · argyelan Edition")

> **IMPORTANT (2026-07-18):** Operator feedback on v3: "inconsistent". If a
> full rebuild is decided, the plan in
> **`frontend-v2/docs/v4-rebuild-plan.md`** applies (incl. an extensible
> feature registry for upcoming UI pages). This document describes
> the interim v3 state.

> **For the next session (after compaction).** As of: 2026-07-18.
> Branch: `feat/frontend-v3-redesign` in the Mission Control repo.
> **Nothing is committed** — the whole state lives in the working tree of the branch.

---

## 1. What is done

**Redesign v3 fully implemented + signed off by the operator (feedback rounds 1+2):**

Round 1: grid background removed (calm stage), surfaces unified (547 fixes/93 files), UI language 100% English.
Round 2 (mobile): home header compact on mobile (single-line greeting, date in meta line, measure-mark segment only sm+), "New agent" button square/solid/dark text (was a gradient pill + German), harness chip hidden on xs (full agent names), **tasks overflow fix: classic flex `min-width:auto` problem — `min-w-0` on the list pane (`app/tasks/page.tsx:1116`) + column root + sticky row (`TaskListColumn`).** Rule to remember: horizontal clipping on mobile is almost always a missing `min-w-0` somewhere in a flex chain.

Round 3 (emoji→SVG): All emoji identities (agents, boards, skills, schedule templates, snooze/key/pin decoration) replaced by Lucide SVGs. Central component: `src/components/shared/EntityIcon.tsx` — map emoji→icon (incl. U+FE0F/skin-tone normalization) + key→icon (`ENTITY_ICON_KEYS` for new, emoji-free storage; the board picker now stores keys instead of emoji, legacy DB data with emoji is still resolved). Fallback: `Bot`. ~30 places in ~25 files migrated. The wizard emoji input field stays (backend field), known emoji render as SVG.

Round 4 (harness marks): CLI names ("CLAUDE CODE", "GROK", "HERMES") in the agents list replaced by SVG marks. New component `src/components/shared/HarnessIcon.tsx`: custom-drawn geometric marks for Claude (8-ray star mark) and Grok (broken X) — no copied logos — plus Lucide for omp (Terminal), openclaude (Boxes), hermes (AudioWaveform). Chip = 24px square mark with tooltip/aria-label (text via `harnessLabel()`). The wizard harness selection shows icon + label.
- **Tokens:** accent argyelan cyan `#00E5FF` (old teal #0FA3A3 fully replaced, 0 leftovers), blue-tinted off-blacks (`#04070C/#070B12/#0B111C/#101827/#162134`), square radii (2/4/6/10px via `@theme` in `src/styles/globals.css`), single source `frontend-v2/src/lib/colors.ts` (API unchanged: `C`, `STATUS`, `LANE`, `STATUS_TEXT`, `XTERM_THEME`, `BRAND`, `WORKSPACE_COLORS`).
- **Fonts (self-hosted in `frontend-v2/public/fonts/`):** Clash Display (display/wordmark, `--font-display`/`.display`), General Sans (UI, `--font-sans`), JetBrains Mono (signature mono, `--font-mono`). Geist + Space Grotesk removed.
- **Signature:** `.label-sys` (mono micro-labels), `.corner-ticks` (cyan corner marks), measure mark (1px line + 64px cyan segment) under page titles, mono datastream StatusBar, 2px cyan edge on modals/sheets.
- **Shell:** Sidebar (groups OVERVIEW/OPERATIONS/ANALYSIS/SYSTEM, square active bar), WorkspaceSwitcher, StatusBar (SYS OK · AGT x/y · BRD · time of day), MobileNav (**Bottom-Tab-Bar** Home/Tasks/Agents/Sessions/Menu + right drawer, safe-area), AppShell (`.main-content-pb` for the tab bar), AmbientBackground (**calm stage**: cyan veil + grain, NO grid — operator decision v3.1).
- **Pages:** Login (asymmetric brand stage), Home, Tasks + TaskDetailPanel chrome, Insights (KPIs/charts), Office org chart, Command Palette (right panel), modal/SlideOver chrome, headers of all 17 routes unified, News/Content back in nav (`VERTICALS.newsStudio: true` in `src/lib/verticals.ts` — private deployment flag, public release sets it to false).
- **Surface sweep:** 547 fixes/93 files — all `rgba(255,255,255,0.0x)` panels moved to token surfaces (fix for "panels have different colors").
- **Language:** UI 100% English (operator decision — "MC language is English"). Legacy German strings migrated too (wizard, runtimes, vault, AgentActions…). **Exception:** the verticals `news-studio` + `bench_studio` stay German (their tests assert German — do not touch).
- **Docs:** root `DESIGN.md` rewritten for v3, `frontend-v2/docs/design-v3.md` (implementation guide, includes the language rule), `frontend-v2/docs/redesign-screenshot-checklist.md` (inventory of all overlays).

**Verification:** 356/356 vitest green (`--maxWorkers=4` required, otherwise load flakes!), `tsc --noEmit` clean (exceptions see below), production build error-free (27 routes), screenshots desktop+mobile.

## 2. Screenshots & access

- Before/after series: `~/Workspace/.mc-verify-shots/` (`vorher/`, `nachher/`, `final-v31/`, `mobile/`).
- Login for previews: a read-only viewer account (password NOT in files — ask the operator or take it from the session context). Login via Playwright: `input#email` + `input[type=password]` + `button[type=submit]` on `/login`, the token ends up in localStorage.
- Screenshot script pattern: see the deleted temp scripts — basis: Playwright, `127.0.0.1` instead of `localhost` (see pitfalls), `waitUntil: 'domcontentloaded'` + 3.5s wait (networkidle hangs because of SSE).

## 3. Running it

```bash
cd frontend-v2
npm run dev -- -p 3100        # dev (Turbopack)
# or:
npm run build && npm run start -- -p 3100   # prod check
```

- API proxy: the dev server proxies `/api/*` → `localhost:8000` (Docker backend).
- **IMPORTANT:** dev and build share the same `.next` → never in parallel. Before `build`: `pkill -f "next dev"; rm -rf .next`.
- Tests: `npx vitest run --maxWorkers=4`.

## 4. Pitfalls (learned the hard way)

- **`localhost` vs `127.0.0.1`:** a foreign `next-server` v16 listens on IPv6 `*:3000` and swallows localhost requests → always use 127.0.0.1. (The operator may want to kill that process — PID was 17048, `lsof -nP -iTCP:3000 -sTCP:LISTEN`.)
- **tsc legacy issues** (not ours): `.next/types` error `news/zzztest` (stale, gone after `rm -rf .next`) and the `RuntimeCard` export in `app/runtimes/page.tsx` (Next forbids extra exports; `ignoreBuildErrors:true` caps it; the test imports the component from there).
- **vitest flakes:** the full suite without a worker limit produces random timeouts — with `--maxWorkers=4` stable 356/356.
- **The Sessions page is TABOO for structural changes** (operator: "must work exactly the same") — only token colors follow along; texts were switched to English (was part of the language unification).

## 5. OPEN PLAN — improvement backlog (priority)

**Immediately (requested by the operator, "useful insights"):**
1. **Remove dead 3D deps:** `three`, `@react-three/fiber`, `-drei`, `-postprocessing`, `@types/three` from `frontend-v2/package.json` (0 imports in src, remnant of the dismantled 3D office). Then `npm install` + build + tests.
2. **Delete `src/app/page.tsx.bak.1778097707`** (forgotten backup in the app router).
3. **Move `RuntimeCard` from `src/app/runtimes/page.tsx` to `src/components/`** (export rule); adjust the import in the test `src/app/runtimes/__tests__/autostart-toggle.test.tsx`; then rebuild `.next` → tsc error gone.
4. **Font preload:** in `src/app/layout.tsx` `<head>`: `<link rel="preload" href="/fonts/GeneralSans-400.woff2" as="font" type="font/woff2" crossOrigin="anonymous">` + the same for `ClashDisplay-600.woff2`.

**After that (medium):**
5. Kill the foreign next-server v16 on :3000 (get the operator's approval).
6. Visual regression as an npm script (`scripts/`) based on `docs/redesign-screenshot-checklist.md`.
7. Bundle diet for the homepage (728 kB first load): `react-syntax-highlighter` → lean alternative or lazy; lazy-load voice widget/LiveKit (currently loads initially on every page).

**Larger:**
8. A11y polish: focus trap for custom modals/drawers, `aria-live` for toasts.
9. Visible reconnect state (SSE/queries) ("reconnecting…") — relevant on mobile.
10. Commit hygiene on main: `docker/cli-versions.json` + untracked files.
    (`docker-compose.agents.yml` used to be listed here too — since the
    OSS split it is explicitly NOT committed anymore: it describes one's own
    fleet and is gitignored. See `docs/setup/updating.md`.)

## 6. Next steps after that

- **Commit + merge:** operator decides. The branch is ready; do not commit/push without an explicit go.
- **Go-live:** rebuild the Docker image `ghcr.io/argyelan-ai/mc-frontend` (build arg `NEXT_PUBLIC_BRAND=argyelan.ai`), then recreate the container → live on `:3000`/Caddy.
- Then: after-screenshots against live + tick off the checklist.

## 7. Context notes

- Operator account for the live UI: the operator's own account (ask the operator for the email); for previews a read-only viewer account is enough (do not click anything that mutates).
- Never put secrets in files/commits/logs (operator rule).
- Subagent note: background agents can die at provider quota limits (403) — then continue the work yourself in the main loop (handled that way in the surface sweep).
