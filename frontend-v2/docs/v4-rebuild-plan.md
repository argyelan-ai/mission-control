# v4 — Full Frontend Rebuild Plan ("clean sheet")

> **Status: DRAFT / waiting for operator go.** Created 2026-07-18 after the
> operator feedback "v3 looks inconsistent". This plan describes the
> full rebuild of the MC frontend with a real design system —
> instead of v3's token reskin on top of grown structures.

---

## 1. Why v3 looks inconsistent (honest analysis)

| Problem | Cause |
|---|---|
| Every page "breathes" differently | v3 replaced tokens/colors but kept the heterogeneous page layouts (roster tables, cards, panels, custom grids) |
| Micro-patterns applied unevenly | Corner ticks, measure mark, label-sys, cyan edges were applied to different depths page by page |
| No real component system | Every page builds buttons/cards/inputs by hand with inline styles — ~15 variants of the same primitive |
| Density fluctuates | 10px mono here, 16px body there, padding rhythm not consistent |
| Mixed icon systems | EntityIcon, HarnessIcon, Lucide directly, leftover emoji, custom SVGs without a shared size/grid rule |

**Lesson:** A reskin is not enough. v4 = new structure, content/logic stay.

---

## 2. What is carried over from v3 (proven)

- **Design tokens:** Cyan `#00E5FF`, blue-tinted off-blacks, square radii, status vocabulary (`lib/colors.ts` API)
- **Fonts:** Clash Display + General Sans + JetBrains Mono (self-hosted)
- **Shell concept:** Sidebar with groups, mobile bottom tab bar, StatusBar datastream (layout rebuilt, concept stays)
- **EntityIcon / HarnessIcon** (as part of the new icon module)
- **Entire data layer:** `lib/api`, `lib/store`, `lib/sse`, React Query usage, xterm theme, tests as behavior reference

## 3. What goes away

- All inline-style blocks in pages (replaced by cva variants in primitives)
- `GlassCard` (name + concept), `SpotlightCard` hover gimmicks, corner ticks/measure mark (replaced by ONE consistent card system)
- Page-specific ad-hoc layouts without an archetype
- Dead deps (three/@react-three — 0 imports), `page.tsx.bak` file

---

## 4. Architecture of the rebuild

### 4.1 Layers

```
tokens/        → unchanged from v3 (colors.ts, globals.css @theme)
primitives/    → Button, IconButton, Input, Select, Textarea, Card,
                 Chip, Badge, Tabs, Dialog, Sheet, Toast, Tooltip,
                 Menu, Switch, Checkbox, Skeleton, EmptyState, PageHeader
archetypes/    → ListPage, DetailPage, DashboardPage, ConsolePage, FormSheet
features/      → tasks/, agents/, sessions/, … (data logic + archetype filling)
shell/         → AppShell, Sidebar, TabBar, StatusBar, CommandPalette
```

### 4.2 Primitives (build first, ~20 of them)

Every primitive: cva variants (size/tone/state), no inline styles in consumers, Radix where available. **PageHeader** is mandatory for every route: `eyebrow (label-sys) / title (display) / meta / actions` — one pattern, everywhere.

### 4.3 Archetypes (page templates)

| Archetype | Structure | Used for |
|---|---|---|
| **ListPage** | PageHeader + Toolbar (search/filter/tabs) + list body (rows OR cards, never mixed) + pagination/scroll | Tasks, Agents, Inbox, Files, Repos, Loops, Schedule, News, Content |
| **DetailPage** | PageHeader (back, title, meta, actions) + column layout (main + aside) | Agent detail, job detail, task detail (as a page, not a sheet), repo detail |
| **DashboardPage** | PageHeader + KPI row + widget grid (bento, defined slot types) | Home, Insights |
| **ConsolePage** | Full surface, split view (master/terminal), no page padding | Sessions, Office |
| **FormSheet** | ResponsiveModal/SlideOver with FormGrid primitive | all create/edit dialogs |

**Rule:** One page = ONE archetype. No special cases without an ADR-style entry in the registry.

### 4.4 Icon module

One `Icon` wrapper with a size grid (12/14/16/20/24) and tint tokens; EntityIcon + HarnessIcon as sub-modules. Rule: same sizes for same semantics (avatar icon always 16, row meta always 12, …).

### 4.5 Motion standard

Framer presets as a module: `enterPage` (fade-up staggered), `openSheet`, `openDialog`, `layoutSpring`. No per-page custom transitions.

---

## 5. Feature registry (EXTENSIBLE — add new features here)

> Format per row: **feature/route · archetype · data source · required primitives · status · notes.**
> For a new feature: add a row → pick an archetype → check primitives → get going.
> New primitive ONLY if genuinely needed (justify in the registry entry).

### 5.1 Existing (rebuild candidates)

| # | Feature / Route | Archetype | Data | Primitives needed | Status |
|---|---|---|---|---|---|
| 1 | Login `/login` | Dashboard (own) | auth | Input, Button, Card | v3 ✓ (carry over) |
| 2 | Home `/` | Dashboard | system, activity, pipeline | KPI, Card, Sparkline, Feed | rebuild |
| 3 | Tasks `/tasks` | List + Detail | tasks | Toolbar, Row, Chip, Tabs, Sheet | rebuild |
| 4 | Agents `/agents` | List | agents | Row, Chip, Menu, Sheet | rebuild |
| 5 | Agent detail `/agents/[id]` | Detail | agent, logs | Tabs, Card, FormGrid | rebuild |
| 6 | Sessions `/sessions` | Console | tmux/ws | Split, Tabs, StatusChip | rebuild (functionality 1:1!) |
| 7 | Office `/office` | Console | org | Canvas-Wrapper, Zoom | rebuild |
| 8 | Inbox `/inbox` | List | approvals | Row, Card, ActionBar | rebuild |
| 9 | Insights `/insights` | Dashboard | metrics | KPI, Chart (recharts-Wrapper), Tabs | rebuild |
| 10 | Memory `/memory` | List + Graph | vault | Row, Panel, GraphCanvas | rebuild |
| 11 | Files `/files` | List | files | Tree, Preview, ActionBar | rebuild |
| 12 | Repos `/repos` | List | repos | Row, Sheet, Badge | rebuild |
| 13 | Skills `/skills` | List (Tabs) | skills | Matrix, Editor | rebuild |
| 14 | Runtimes `/runtimes` | List | runtimes | Row, Editor, StatusChip | rebuild |
| 15 | Loops `/loops` | List | loops | Row, Dialog | rebuild |
| 16 | Schedule `/schedule` | List | jobs | Row, KPI, Heatmap, Dialog | rebuild |
| 17 | Settings `/settings` | Detail (sections) | user/system | FormGrid, Nav | rebuild |
| 18 | News `/news` (private) | List | news | Row, Toolbar, Chip | later (vertical) |
| 19 | Content `/content` (private) | List | content | Row, Card | later (vertical) |
| 20 | Bench `/bench` (private) | List | bench | Row, Dialog | later (vertical) |
| 21 | Agent wizard `/agents/wizard` | FormSheet (Steps) | wizard | Stepper, FormGrid, Review | rebuild |
| 22 | Setup `/setup` | FormSheet (Steps) | setup | Stepper | rebuild |

### 5.2 Planned/new (placeholders — operator fills in)

| # | Feature / Route | Archetype | Data | Primitives needed | Status |
|---|---|---|---|---|---|
| N1 | _(new)_ Agent Meetings | List + Console | agent_meetings (DB exists) | Row, Chat-Stream | ☐ idea |
| N2 | _(new)_ Notifications center | List | notifications (DB exists) | Row, Badge, Popover | ☐ idea |
| N3 | _(new)_ Deploy history | List (timeline) | deploy_history (DB exists) | Timeline, StatusChip | ☐ idea |
| N4 | _(new)_ … | … | … | … | ☐ |

---

## 6. Order & process

1. **Foundation (1–2 days):** Primitives + PageHeader + icon module + motion presets. Storybook-like `/dev/primitives` page (internal, not prod) for sign-off.
2. **Shell (0.5 d):** AppShell/Sidebar/TabBar/StatusBar rebuilt on primitives.
3. **Pilot (0.5 d):** Home + Tasks as reference for ListPage/DashboardPage — **operator review gate here, before the rest is built.**
4. **Rollout:** Agents (+detail), Sessions (console, functionality 1:1), Insights, Inbox, then the rest in registry order.
5. **Verticals last:** News/Content/Bench only once the core is done.
6. **Cleanup:** remove three deps, delete `.bak`, fix RuntimeCard export, check LegacyMemoryPage (replaced?).

**Quality gates per page:** desktop+mobile screenshot linked in registry, tests green, no inline style except dynamic values (widths, positions).

## 7. Effort (rough)

Foundation 1.5–2 d · Shell 0.5 · Pilot 0.5 · Core pages (6×) 2–2.5 · Rest 1.5–2 · Verticals 1 — **≈ 6–8 days** at full urgency, parallelizable across core vs. remaining pages.

## 8. What happens to branch `feat/frontend-v3-redesign`

Option A (recommended): commit as an interim state + tag (`v3-reskin`), but do NOT merge; v4 starts on a new branch `feat/frontend-v4` from main + cherry-picks from v3 (tokens, fonts, icons, vertical flags).
Option B: merge v3 (it is better than the main state), v4 builds on it. Operator decides.
