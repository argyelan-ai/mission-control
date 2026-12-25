---
name: Mission Control
description: Calm, dark operations console for an AI agent fleet — warm neutral tones (slightly yellowish instead of gray), a single, sparingly used accent in bone for primary actions, brand and focus; selection stays neutral; otherwise color means status. Round surfaces on an angular grid, mono instrument voice.
colors:
  accent: "#EBE8DE"
  accent-hover: "#F9F7EF"
  accent-deep: "#C1BEB2"
  accent-subtle: "color-mix(overlay 8%) — neutral selection veil"
  border-accent: "color-mix(accent 40%)"
  on-accent: "#131311"
  data-clay: "#DF8B70"
  bg-deep: "#131311"
  bg-base: "#191917"
  bg-surface: "#131311"
  bg-elevated: "#2A2A28"
  bg-hover: "#32322F"
  text-primary: "#FAF9F5"
  text-secondary: "#C2C0B6"
  text-muted: "#B0AEA5"
  text-dim: "#A3A199"
  border-subtle: "rgba(222,220,209,0.08)"
  border: "rgba(222,220,209,0.15)"
  border-active: "rgba(222,220,209,0.22)"
  status-online: "#66BD31"
  status-warning: "#CCA463"
  status-warning-text: "#CCA463"
  status-error: "#FE8484"
  status-info: "#77ADE3"
  status-offline: "#4A4944"
  chart-cpu: "{colors.data-clay}"
  chart-ram: "#B0AEA5"
  chart-disk: "#A3A199"
typography:
  display:
    fontFamily: "General Sans, ui-sans-serif, sans-serif"
    letterSpacing: "-0.01em"
    note: "Page titles, wordmark, KPI values — weight 600"
  title:
    fontFamily: "General Sans, ui-sans-serif, sans-serif"
    fontSize: "16px"
    fontWeight: 600
  body:
    fontFamily: "General Sans, ui-sans-serif, sans-serif"
    fontSize: "14px"
    fontWeight: 400
    lineHeight: 1.6
  label:
    fontFamily: "General Sans, ui-sans-serif, sans-serif"
    fontSize: "12px"
    fontWeight: 500
    note: "label-sys — the template's small heading, normal case (24.12.2026)"
  mono:
    fontFamily: "Geist Mono, ui-monospace, monospace"
    fontSize: "12px"
    fontWeight: 400
rounded:
  dense: "4px"
  sm: "6px"
  md: "10px"
  lg: "14px"
  xl: "20px"
  2xl: "28px"
  full: "9999px"
spacing:
  xs: "4px"
  sm: "8px"
  md: "16px"
  lg: "24px"
  xl: "32px"
components:
  button-primary:
    backgroundColor: "{colors.accent}"
    textColor: "{colors.on-accent}"
    rounded: "{rounded.md}"
    padding: "8px 14px"
    fontWeight: 500
  button-ghost:
    backgroundColor: "transparent"
    textColor: "{colors.text-secondary}"
    rounded: "{rounded.md}"
    padding: "8px 14px"
    border: "1px solid {colors.border-active}"
  card:
    backgroundColor: "{colors.bg-surface}"
    rounded: "{rounded.md}"
    padding: "16px"
    border: "1px solid {colors.border}"
  input:
    backgroundColor: "{colors.bg-deep}"
    textColor: "{colors.text-primary}"
    rounded: "{rounded.md}"
    padding: "8px 12px"
  chip-active:
    backgroundColor: "{colors.accent-subtle}"
    textColor: "{colors.accent}"
    rounded: "{rounded.md}"
    padding: "4px 10px"
  switch:
    trackWidth: "36px"
    trackHeight: "20px"
    onColor: "{colors.accent}"
    thumbColor: "{colors.on-accent}"
---

# Design System: Mission Control v5 "Signal · warm"

> **New chat screen? Use [Style A](#style-a--the-target-for-new-chat-screens), not the tokens described here.** Everything outside that section describes the older set, which goes away once the last screen has moved.

## Overview

**Creative North Star: "The Control Room — Signal"**

Mission Control is the calm, dark instrument room from which the operator monitors and steers their AI agent fleet. **v5 (operator decision 2026-11-28): warm neutral palette.** Surfaces and text are slightly yellowish-warm instead of pure gray — calmer for the eyes, text easy to read. There is **one** accent: bone (#EBE8DE dark / ink #1B1916 light, the template's `--ui-primary`, operator decision 2026-12-24 — Clay is retired), used sparingly: primary actions, brand, focus and measurement marks; selection stays neutral. Everything else that is colorful means status. Base tones are never bluish, the shape language is round for everything you touch and angular only for dense data, and one quiet family (General Sans, Geist Mono for data) marks every view. References: Bloomberg Terminal (density + seriousness), Linear.app (precision + reduction), Stripe Dashboard (clarity). The old "Achromatic" doctrine in the header of `colors.ts` is replaced by v5: one accent (bone), otherwise color = status.

**Dark = default, light = option (ADR-087).** Dark stays the default and the character. A light mode exists as a per-browser option (Settings → Appearance, switch in the user menu, dark · light · system) and follows the same rules: warm paper background (#FAF9F5) with white cards instead of dark surfaces, ink (#1B1916) as the one accent — bone and ink swap places, status tones darkened to AA. Terminal and syntax-colored code stay dark in both modes. The color values of both modes live only in `styles/globals.css` (`:root` = dark, `:root[data-theme="light"]` = light); `colors.ts` holds the `var()` names.

This system explicitly rejects: the generic AI-tool purple, color gradients, neon glow, glassmorphism/`backdrop-blur` as decoration, colored shadows and SaaS marketing aesthetics.

**v3 is withdrawn.** Until July 2026 the accent was an electric argyelan cyan (#00E5FF) on blue-tinted off-blacks (the "argyelan Edition" system). That look is fully replaced: **every remaining cyan, teal or purple value in the code is a regression** (exceptions are documented explicitly — see "Do's and Don'ts"). The only color source is `frontend-v2/src/lib/colors.ts`; `styles/globals.css` mirrors the same values as CSS custom properties.

**Key Characteristics:**
- Warm layering: page #131311 (the template's near-black, 24.12.2026), sidebar/inlet #191917, raised #2A2A28; states (selected, hover) sink toward #141413/#000 — depth through surface tone, never through shadows
- One accent, bone (#EBE8DE): ≤10% of any surface; text on it ink (#131311); in light paper (#F7F6F1) on ink
- Otherwise color = status: four status tones (green/ochre/red/blue); error beats warning through chroma, not lightness
- A normal flow is not a warning case: "Waiting for the model" shows neutral (gray) at the start and turns ochre only when it takes longer than the grace period (`WAITING_MODEL_GRACE_MS`, 20 s from delivery).
- Round radii (6–28px) for things you touch, 4px in the grid; 1px lines, corner ticks as position marks
- One family (24.12.2026): General Sans for all text, titles and the wordmark; Geist Mono for IDs, code, terminals and number columns
- Calm motion: short fades/slides with ease-out, no bounce, no glow

## Style A — the target for new chat screens

**There are two token sets in the code right now, on purpose and for a limited time.** Before you style anything, pick the right one:

| | Style A (**target**) | v5 "Signal · warm" (old) |
|---|---|---|
| Use it for | every screen of the new chat, and every screen that is moved over | fixing screens that exist today and have not been moved |
| Never | outside a `.ui-scope` container | in a new chat screen |
| Values | `frontend-v2/src/styles/ui-foundation.css` (`--ui-*`) | `globals.css` (`:root`), `lib/colors.ts` |
| Components | `frontend-v2/src/components/foundation/` | `components/ui/`, `components/shared/` |
| Icons | `@tabler/icons-react`, stroke 1.75 | `lucide-react` |
| Look at it | `npm run dev`, then `/ui-kit` (development only) | the running app |

**What "scoped" means.** All values are declared on the class `.ui-scope`, not on `:root`. The new chat view puts that class on its outermost element. Inside, `bg-ui-card`, `text-ui-muted-foreground` and so on have a colour, and the shared scale classes (`text-sm`, `rounded-md`, `font-sans`, `font-mono`) take Style A sizes. Outside, `--ui-*` does not exist and those classes keep their old values, so existing pages do not change. Dialogs, sheets and popovers render into `document.body` (Portal rule), outside the view: they carry `.ui-scope` themselves. `components/foundation/Overlay.tsx` does that already.

**When the old set goes.** Screens move over as a whole, never half: one file uses one set (ratchet rule `style-a-mixed`, allowed: 0). When the last screen has moved, the old set (the colour tokens in `globals.css`, `lib/colors.ts`, the old shared components, the Radix, Lucide and font files nobody uses any more) is deleted, `.ui-scope` moves to `<body>`, and this section replaces the ones it overrides. Until then: do not add tokens to the old set for new work.

**What applies.** For Style A screens this section replaces *Colors*, *Typography*, *Shapes*, *Components* and the frontmatter values. **Composition (K1–K14)**, the Portal rule, the Flat rule and the Alpha idea (no text dimmed through `opacity`) stay in force. The old pages take the same bone through the same tokens.

### Colors
- **Ground:** warm near-black, one step per layer: `sidebar` → `background` (page) → `card` → `popover` → `secondary` → `muted` (hover, selected, tracks). Light: warm paper, cards lighter than the page.
- **Text:** `foreground`, `muted-foreground`, `dim`. All three, and `ok`, `warn`, `destructive`, `info`, are ≥ 4.5:1 on every ground in both themes.
- **One accent: bone** (`primary`, #EBE8DE). It marks the one primary button of a screen and what is running right now, nothing else. In light, bone and ink swap places: the primary button is ink on paper. **Selection is neutral** (`muted` + a stronger line), never the accent.
- **Colour means status** (`ok`, `warn`, `destructive`), always with a word or an icon. No clay, no cyan. **`info`** is a calm blue (never cyan or turquoise) for one state only: the chat is being summarised ("Compacting"); it colours the small moving sign beside that word, never the word or a surface.
- **The one exception to the Zero-Purple rule:** the effort slider runs from grey over lavender to violet and may glow (operator decision 2026-12-22). `--ui-effort-*` is used in `EffortSlider.tsx` and nowhere else.
- **Light is derived** from the same roles and is not accepted by the operator yet; no screen ships it before the operator has seen it.

### Type, shape, spacing
- **General Sans** for everything, **Geist Mono** only for machine values (path, command, branch). Sizes: `text-xs` 11.25 · `text-sm` 13.125 (controls, lists) · `text-base` 15 (reading) · `text-lg` · `text-xl` · `text-2xl`. Weights 400, 500, 600. Sentence case, no capitals as decoration.
- **Corners:** control `rounded-md` 9.6 · row and card `rounded-lg` 12 · dialog and popover `rounded-xl` 16.8 · sheet `rounded-2xl` 21.6 px.
- **Lines:** `hairline`, `hairline-t`, `hairline-b` (half a pixel on sharp screens). Surfaces are separated by a line and a tone, no shadow.
- **Spacing:** 2 · 4 · 6 · 8 · 10 · 12 · 14 · 16 · 20 · 24 · 32 · 48 · 64 px. The half steps belong to this scale; other values are red in the ratchet (`style-a-offscale`).

### Components
| Component | For |
|---|---|
| `Button` | `primary` (one per screen), `secondary`, `outline`, `ghost`; sizes `md`, `sm`, `icon`, `icon-sm` |
| `Input` | one line of text, optional icon in front |
| `Tabs`, `TabPanel` | `segment` (filled strip) or `line` (head of the side panel) |
| `Dialog`, `Popover` | on the phone both are a sheet from the bottom, on the desktop a centred dialog or a panel at its trigger |
| `ChoiceGroup`, `Switch` | one of a few (`rows`, `tiles`); on or off |
| `EffortSlider` | the levels a model reports, nothing guessed |
| `Caption`, `IconTile`, `Meter`, `Ring`, `LiveDot`, `Spinner`, `Divider`, `Skeleton` | show something, cannot be pressed |

A missing building block is added there and shown on `/ui-kit`, not built inside a screen. Harness marks come from `components/shared/HarnessIcon.tsx`; third-party logos are not copied in again.

**Built in, do not rebuild:** keyboard operation and focus return (Base UI), one focus ring for the whole scope, 44 px finger targets through the `touch:` variant (phone width or coarse pointer), and one rule that stops all motion inside the scope under `prefers-reduced-motion`.

## Colors

A calm, warm-dark architecture: four text levels on three surface tones, one bone accent, four status tones. Values live only in `styles/globals.css`; the ratios below are recomputed by `theme.contrast.test` and `palette.warm.test`.

### Primary (bone)
- **Bone accent** (dark #EBE8DE, light ink #1B1916; = `--ui-primary` of Style A, guarded by `palette.warm.test`): the only accent, **used sparingly**: primary/send action, brand (wordmark), focus ring. Hover #F9F7EF (dark) / #3A3631 (light); depth #C1BEB2 / #000000. `border-accent` (40% bone) for emphasized borders. Amber (`status-warning`) is the only colour for "needs you", red only for errors.
- **Data clay** (`data-clay`, dark #DF8B70 / light #A44E31): the former accent survives only as the one chromatic category colour in charts and type maps (CPU series, runtime type `openai_compatible`, vault `deliverable`). Never an action, brand mark or focus.
- **Selection is neutral:** despite its name, `accent-subtle` is **not** an accent tint but a neutral veil made of `overlay` (dark 8%, light 6%) — selected row, active tab, active chip. This keeps the accent rare and the surface calm; selection is carried by veil + text/bar.
- **Reading text stays neutral:** code in chat messages (inline code and code blocks, `MarkdownContent`) is set in `text-primary`, inline code on the neutral `accent-subtle` veil. Code is content, not a signal; in a code-heavy answer the accent would dominate the surface. In reading text only links and the h1 level carry the accent.
- **On-Accent** (dark #131311 on bone, light #F7F6F1 on ink): text/icons on the accent.

### Neutral
- **Warm layering, dark (24.12.2026: the ground of the whole app is the template's near-black, `--ui-background`):** bg-deep = bg-surface #131311 (page, cards) · bg-base #191917 (sidebar = `p2-pan`, inlet, code) · bubble #20201E · bg-elevated #2A2A28 (input island, dialogs) · bg-hover #32322F (hover/pressed/chip surface). Every step lifts, none sinks: many controls use bg-hover as their **resting surface**, and a near-black surface under the page read as a hole. Never bluish.
- **Warm layering, light:** #FAF9F5 (page) · #F5F4ED (sidebar/inlet) · #FFFFFF (cards, elevated) · #E8E6DC (hover).
- **Text ladder** (dark #FAF9F5 / #C2C0B6 / #B0AEA5 / #A3A199; light #141413 / #3D3D3A / #55544F / #686762): primary for content, secondary for descriptions, muted for meta/placeholders (its own middle step between secondary and dim — the reference has three tones, MC needs the fourth step for `p2-dim`, the inbox lane and labels), dim for decoration and inactive icons. Contrast on the page: dark 14.39 / 8.31 / 6.82 / 5.86, light 17.50 / 10.34 / 7.20 / 5.38. Compared with the reference (#9C9A92 / #73726C), dim is shifted in the same hue so that it stays AA on hover too — **all ≥4.5:1 on all five surfaces including bg-hover** (`theme.contrast.test`). text-dim is still not a body-text tone (K6); it is only AA because in practice it carries small meta texts. **Never dim text through `opacity`** — that is what muted/dim are for (half opacity fell below AA in both modes).
- **Warm borders** (dark base #DEDCD1, light #1F1E1D, each with alpha 0.08 / 0.15 / 0.22): subtle → default → active; 0.15 is the normal line. Borders structure, they do not decorate.

### Status & Lanes
- **Online green** (#66BD31 / light #2A6911), **warning ochre** (#CCA463 / light #6F5119), **error red** (#FE8484 / light #A82F2F), **info blue** (#77ADE3 / light #185DA1), **offline gray** (#4A4944 / light #D1CFC5): no glow. Shifted minimally in lightness from the warm reference palette (success/danger/info) so that every tone reaches ≥4.5:1 as text on all five surfaces and on its own 12% tint over surface/elevated (chips). Status tints behind status text at most ~10–12%. "busy"/"in progress" is an info state (blue), not an accent. The waiting-for-operator state (`user_test`) carries the lightest neutral tone (text-primary), **not** a hue. Data clay and error red are close (15° vs. 0°, dE ≈ 18): in category cards (lanes, runtime types, vault nodes, context segments) data clay appears at most once and never on a state that has to stand out from "blocked/failed" (`palette.categories.test`). Never show an error through color alone, always with icon/text. Lane assignment only through the `LANE` map in `colors.ts`.
- **Error before warning through chroma:** red (chroma .215) beats ochre (.095) through saturation, not lightness — both stay equally light.
- **Status text step:** for body text on cards the `STATUS_TEXT` map applies. In dark all four tones are AA themselves (`status-warning-text` = `status-warning`); in light the text steps are a touch deeper.
- **On-Status** (#161616 dark, #FFFFFF light): text on a full status surface (danger button) — ≥4.5:1 on every status tone.
- **Chart tones**: CPU = data clay, RAM = text-muted, Disk = text-dim.

### Named Rules
**The One-Voice rule.** There is exactly one accent: bone. It covers ≤10% of any surface. Introducing a second accent is forbidden.
**The Color-Means-Status rule.** Apart from the bone accent, everything colorful must mean something (the four status tones) — no decorative color, no "just for the look".
**The Vocabulary rule.** Colors come exclusively from `colors.ts` (`C`, `STATUS`, `LANE`, `STATUS_TEXT`, `P2`). Local palettes and inline hex in components are regressions and get removed.
**The Zero-Purple rule.** No purple/violet in any form — not even "just for this one card".
**The Alpha rule (ADR-087).** Translucent color only through `alpha(C.x, 0.13)` — never `${C.x}22` or `C.x + "22"`: with CSS variables that silently yields invalid CSS. The test `no-hex-alpha-concat` guards this, `no-raw-colors` guards against raw hex/rgba/Tailwind palette classes.

## Typography

**One family (operator 24.12.2026, the accepted template):** General Sans for every text and title where the installation brings its files (its licence forbids them in this repository, see `frontend-v2/public/fonts/LICENSE-NOTES.md`), else Geist (`--font-sans`, `--font-display`, `--font-wordmark` all point at it), Geist Mono for code, IDs, terminals and number columns (`--font-mono`). Self-hosted files in `public/fonts/` (General Sans 400/500/600, Geist Mono variable); Symbols Nerd Font Mono only after Geist Mono for terminal icons. No other face (`oneFontFamily.test`).

**Character:** An engineer's voice: a distinctive display face for moments, neutral sans for work, mono for everything an instrument would announce. Hierarchy comes from size + weight (400/500/600), not from color changes.

### Hierarchy
- **Display** (General Sans, 600, -0.01em): page titles (one per page), large KPI values (30px, `.display`), wordmark.
- **Title** (General Sans, 600, 16px): section and modal/card titles (`h2`).
- **Body** (General Sans, 400, 14px, lh 1.6): content, descriptions, comments. UI detail text is often 11–13px (new text never below 11 px, see K5).
- **Label-sys** (General Sans, 500, 12px, normal case, text-muted — the template's small heading; the wide-spaced capital mono labels are gone, 24.12.2026): section marks, form labels, meta lines. Utility `.label-sys` (+ variants `--accent`, `--dim`). *Never in the header area (K7), at most one per region (K13); demoting it outside the header is still open.*
- **Mono** (Geist Mono, 400, 12px): task IDs, branch names, terminal content, unit suffixes on number fields, metrics.

### Named Rules
**The Density rule.** Control-room density is intended: 11–14px UI text is standard, but every step below 13px needs high contrast and weight 500 or better. *Density means a lot of content per screen, not many styles: it applies to tables and lists, not to header areas (K4–K7).*
**The Forbidden-Fonts rule.** No Inter/Roboto/Arial/system-ui as UI font; the three self-hosted families are set. `system-ui` appears only as a fallback in the font stack.

## Layout

- **App shell:** fixed column (desktop) or, on the phone, a head with the back arrow to the overview (`/chats`, which carries every way to the pages). The shell uses only the `P2` token set from `colors.ts` (pulled to the same System-A values as `C`), the pages use `C` — both have been one system since v4.
- **Density instead of width:** compact paddings (cards 16px, compact 12px), tight line spacing, 1px dividers. Sections in a form are opened by a mono micro-label line + 1px hairline (`border-subtle`), not by large headings.
- **Progressive disclosure:** rarely used options live behind an "Advanced" fold (chevron + `Settings2` icon, mono uppercase label), animated through height+opacity (0.15–0.2s).
- **Spacing rhythm:** 4 / 8 / 12 / 16 / 24 / 32 / 64px (`--space-*`). Form field spacing 16–20px, rail spacing 20px.
- **Breakpoints:** md 768px (mobile→desktop switch: bottom nav→sidebar, modal slide-up→centered), lg 1024px (two-column layouts such as the task form hero+rail).
- **Mobile discipline:** touch targets ≥44px, safe areas (`pt-safe`/`pb-safe`, Dynamic Island), pinch zoom never blocked, iOS input font ≥16px against auto-zoom.

## Composition (binding)

Color and shape are governed by the rest of this file. This section governs **how much** stands on a surface, **what comes first** and **what it aligns to** — that is where unrest arises. It applies to every visible change in `frontend-v2/`. Where it contradicts older lines of this file, this section wins; the older lines are marked.

"Region" = a coherent block (header area, card, tab content); in code in future `data-region="…"`. "Header area" = everything from the page context to the tab bar. The measurement (`npm run design:budget`) counts K3–K9 for a region; K1, K2 and K10–K14 are checked by eye.

| ID | Rule |
|---|---|
| **K1** | **One loud thing per region.** The title is the largest type of the view and is truncated on the phone after 3 lines at the earliest. No control is louder than the title. Test: in the 10-px blur image exactly one focal point remains per region. |
| **K2** | **Remove before adding.** Whoever adds something to a header area removes something or shows that K4 still holds. Whoever makes something louder says what became quieter for it. |
| **K3** | **Every piece of information exactly once, nothing empty, nothing cut off.** Values without content ("PR —", "not recorded") are left out, not shown. `…` only on the title. |
| **K4** | **Information budget.** Header area ≤ 5 items. First phone screen (390 × 844) ≤ 7 items and exactly 1 highlighted action. In the title row on the phone at most 1 action next to ⋯; everything else (also switches with explanatory text) belongs in the ⋯ menu. |
| **K5** | **Few type sizes and weights.** Header area ≤ 3 sizes, view ≤ 4; ≤ 2 weights per region. Only values from the type scale (`@theme`), no new `text-[Npx]`, inline `fontSize` or `tracking-[…]` (the ratchet `design:ratchet` counts them). No new type below 11 px. Letter spacing only for uppercase marks, never for numbers or durations. Body text on desktop at most ~72 characters wide. |
| **K6** | **Color sparingly.** Per region ≤ 3 text tones (primary/secondary/muted) plus ≤ 1 status color. Never the same signal twice (red surface **and** red button **and** red word). `textDim` never for readable text. |
| **K7** | **Uppercase and mono rarely.** The header area has no uppercase mark, also no kicker line above the title (`TASK · ID · PROJECT`). Mono only for machine values (ID, branch, path, command, numbers in columns), never for field names, durations or body text. |
| **K8** | **Space instead of boxes.** At most 2 levels of nested surfaces; in the header area at most 1 surface, and only when the operator has to act ("needs you", "failed"). On the phone a detail page does not sit inside a side card: the content runs with a 16 px margin to the screen edge. Between groups at least twice as much space as within them. |
| **K9** | **One left edge.** At most 2 edges per region: the main edge and one indent. No edges that are only 3–6 px apart. |
| **K10** | **One term per thing.** A state has exactly one word in a language, and it comes from i18n (no "Blocked" next to "Blockiert"). One language per view. Times in fixed forms: "42 min ago", "for 5 days". Per header area exactly one time value — the one that belongs to the state; the age of the object goes into the properties. No internal jargon in the state sentence. |
| **K11** | **Button ranking.** Three levels: *Primary* = accent surface, at most 1× per screen · *Secondary* = text without a border · *Link*. Back and ⋯ are icon buttons without a box. Finger targets ≥ 44 px. A status dot only indicates; changing goes through ⋯ or the properties. |
| **K12** | **Fixed order on detail pages.** Context → title → state sentence → next step → content → properties → activity. On detail pages the context bar (‹ list · ⋯) replaces the wordmark of the app bar; a bar that follows while scrolling *replaces* it, it never comes as a third bar (without jumping, `prefers-reduced-motion` respected). The state sentence is 1 line with at most 1 separator `·`. Properties: on the phone a calm list (field name left in `meta`, value right), from 1024 px a right column. Tabs are a tab bar in sentence case, not a select in capitals. |
| **K13** | **The signature stays.** Calm does not mean arbitrary: bone is the only accent; mono appears only for machine values, but there carefully (tabular figures, copy icon), in Geist Mono; titles in General Sans 600; below the header one section mark (`label-sys`) per region is allowed. A draft that looks like any random SaaS page has failed. |
| **K14** | **Numbers are a floor, not a goal — structure needs the operator's eye.** Green measurements only mean "not failed". Whoever sets everything to one size to satisfy K5 has violated the rule. Changes to **structure** (new block, new page, rebuilding a header area) are merged only after the operator has seen the phone picture (390 px, before/after). No agent changes this section silently; new rules are proposed with an ID. |

**Proposed (Spec A "Task steps in the chat"; they apply only once the operator has seen the pictures — until then a proposal, K14):**

| ID | Rule |
|---|---|
| **K15** | **Work steps may truncate.** In work-step lines (chapter sentence, tool title, summary) `…` is allowed when the full text is one tap away. Exception to K3 "`…` only on the title". |
| **K16** | **Chapters instead of a carpet of icons.** A thinking phase is a chapter line: first meaningful sentence, without icon, not italic, on the text edge; below it the first 1–2 tools + "+N". Icons only on tool and system lines. Agent content stays in its language (K10 applies to the interface), `dir="auto"`. |
| **K17** | **Completed durations in duration form.** Durations only from 1 min, always with `formatDuration` ("15 min", "1 h 4 min"); spans "since/ago" with `formatSpan`. Never `m:ss` for a completed duration. The running thinking clock stays a stopwatch. |
| **K18** | **Long work has marks.** Within a task a quiet time of day appears after ≥ 15 min without a time value; every further attempt begins with "Attempt n · hh:mm". |
| **K19** | **One timeline, nothing grows above the newest.** Task steps stand at their time in the chat; what arises after an operator message stands below it (band and chapter are shared only there — tool, thinking and answer lines of the chat session stand under the open band, they do not share it). A follow-up band says "continues" only while the task is working; otherwise only the title. Sending jumps to the end. Expanding leaves the tapped line in place. The form of a task (card or section) never changes while the view is open. A task that ended before the operator's next message ends in its last band — a new question never fetches it down as a further band. The sticky header is one line. The input field says where a message goes. |
| **K20** | **A failed step is not an error** *(operator picture needed)*. A failed intermediate step shows only a warning dot (ochre), the title stays secondary, no red border; red stays reserved for the failure of the task / of the turn. A task section has two regions (`chat-task-head`, `chat-task-steps`) with ≤ 1 status color each: in the steps region "running" is neutral and diff numbers are muted. Switch: `STEP_FAILED_TONE` in `colors.ts` (one line). |

Procedure, rubric and anti-slop list: [`docs/design/ui-craft.md`](docs/design/ui-craft.md).

**Still open (operator decides, until then the old state applies):** type-weight fix #326 · demote `label-sys` outside the header area · type scale and whether 2/6/20 px belong to the spacing scale · the variant for the header of the task detail page.

## Elevation & Depth

Flat by doctrine. Depth arises through tonal layering (bg-deep → bg-hover), not through shadows. Shadows exist only on overlays that physically lie above the page (modals, dropdowns, drawers) — dark and diffuse, never colored, never glowing. `backdrop-blur` is not a design tool. No glow: a white halo would be the loudest element of the page on black; selection is therefore carried by surface + border, not by glow.

### Shadow Vocabulary
- **card** (`0 1px 2px rgba(0,0,0,0.3), 0 4px 16px rgba(0,0,0,0.2)`): defined token for slightly lifted surfaces — sparingly; surfaces in the page flow stay shadowless.
- **elevated** (`0 4px 24px rgba(0,0,0,0.5), 0 1px 2px rgba(0,0,0,0.3)`): modals/dropdowns/drawers. The ResponsiveModal panel uses exactly this shadow.

### Named Rules
**The Flat rule.** Cards and sections in the page flow carry no shadow — border + surface tone are enough. Whoever wants to set a shadow is really building an overlay.
**The No-Halo rule (v4).** Active/selected elements stand out through an `accent-subtle` surface + accent border; a glow/`box-shadow` in the accent color is forbidden.
**The Portal rule.** Whatever lies above the page (dialog, menu, sheet, popover) is rendered into `document.body` (`createPortal`, model `components/shared/ConfirmDialog.tsx`, or a Radix `Portal`) — never in the caller's tree. A parent with `overflow`, `transform` or `mask-image` otherwise clips it invisibly (incident: confirmation dialog in the chat list). A jsdom test does not see this; the proof is the click at 1440 and 390 px.

## Shapes

Round shape language for everything you touch, angular only in the grid — plus the
recognizable instrument marks.

**The rule (ADR-076, operator decision 2026-08-23):** What you touch or what floats
gets round. What lies dense in the grid stays angular — there a radius fights
the edge, costs space the data needs, and softens where you read precision.

The **role** is chosen, not the number. The values hang on the tokens in
`globals.css`; recalibration happens there and nowhere else.

| Role | Class | Value | For |
|---|---|---|---|
| Dense / grid | `rounded-dense` | 4px | table cell, terminal, code block, log line |
| Marker | `rounded-sm` | 6px | dot, mini chip, badge |
| Control | `rounded-md` | 10px | button, input field |
| Card | `rounded-lg` | 14px | list row, tile |
| Surface | `rounded-xl` | 20px | island, panel |
| Floating | `rounded-2xl` | 28px | dialog, sheet |
| Pill | `rounded-full` | ∞ | chip, avatar, switch track |

**Never a free number** (`rounded-[13px]`) and **never the bare `rounded`** —
both bypass the scale. That was exactly the reason for the break: 166 bare
`rounded` and an undefined `rounded-2xl` bypassed the tokens,
while the docs prescribed "angular" and practice had long been rounding.
- **1px lines:** borders, hairline dividers (`border-subtle`), section bottom edges. Structure shows in lines, not in surface decoration.
- **Corner ticks** (`.corner-ticks`): 10px corner marks (top-left + bottom-right) in `border-accent` on hero-like/active panels. They follow the radius of their carrier (`border-radius: inherit` per corner) — otherwise the sharp angle would float next to the round edge. Signature detail — sparingly, max 1–2 per view.
- **Accent edge:** 2px `accent` stripe at the top of modals/sheets — the "housing mark" of overlays.
- **Status dot:** small dot (round; in the dense grid `dense`) in STATUS color, always with a text label — color never carries alone.
- **Mono data stream:** StatusBar as a quiet line in Geist Mono.

## Components

Tools, not jewelry: restrained at rest, unambiguous when active.

### Buttons
- **Shape:** `rounded-md` (10px); true pills `rounded-full`
- **Primary:** bone surface (`accent`) with `on-accent` text (dark #131311 on bone, light paper on ink); hover = `accent-hover`. No gradient.
- **Ghost / secondary:** transparent, 1px border (`border-active`), text secondary; hover → bg-hover + text primary.
- **Focus:** global 2px accent ring with 2px offset (`:focus-visible`).
- **Destructive:** error red (status-error) only for final actions, otherwise ghost with red text.

### Chips / Pills
- **Active pattern:** `alpha(color, 0.13)` background + `alpha(color, 0.33)` border + colored text (loopMeta/task form); the `Pill` component uses `alpha(color, 0.12)` / `alpha(color, 0.15)`. `rounded-sm` (6px) for badges, `rounded-full` for true pills; no text-shadow.
- **State:** the active state always through surface AND border, never through text alone. Selection chips without status meaning use the accent as color.

### Cards / Panels
- **Corner:** `rounded-lg` (14px); whole islands/panels `rounded-xl` (20px)
- **Background:** bg-surface (#30302E dark, #FFFFFF light), one step above the page ground
- **Border:** 1px `border` (alpha 0.15); hover → bg-elevated + `border-active`
- **Shadow:** none (Flat rule)
- **Padding:** 16px (compact 12px)

### Inputs / Fields
- **Style:** bg-deep (page tone) surface, 1px `border`, md/xl radius, text primary, placeholder text-muted
- **Focus:** border → `${accent}66` + soft ring `box-shadow: 0 0 0 3px` in `accent-subtle` (neutral veil, no glow). Simple fields set the border to `border-accent`.
- **Label:** `.label-sys` (mono uppercase) or text-muted, above the field, always with `htmlFor`/`id` or `aria-label`. Number fields carry mono unit suffixes.
- **Select field:** `NativeSelect` (`components/shared/NativeSelect.tsx`) instead of a bare `<select>`: `appearance: none`, own arrow (lucide `ChevronDown`, text-muted), same height as the text fields next to it (≥ 44 px). WebKit (every iPhone) otherwise ignores `min-height` and draws 27 px. The native picker (wheel on iPhone) stays. The border around select and arrow is exactly as tall as the select (`h-fit`): if a field with a message stands next to it in the grid, the arrow stays centered.
- **Limits and errors:** If the backend has a length limit, the field carries `maxLength`; from 90% a counter `181/200` is shown (text-muted, right below the field). If the server rejects a field (422), the reason stands in the UI language **below that field** (`STATUS_TEXT.error`, border in the same color, `aria-invalid` + `aria-describedby`), and focus jumps there. A toast only for what has no field. Typing into the field removes the message. Own rejections of the server come in the same form (`[{loc, type, msg, ctx}]`) with a fixed `type`; the interface words the text from the `type`, the English `msg` is never shown.

### Switch / Toggle
- Track 36×20px, `full` radius. On = `accent` surface + `accent` border, thumb 14×14 in `on-accent`. Off = bg-elevated + `border`, thumb in text-muted. `role="switch"` + `aria-checked` + `aria-label`.

### Status displays (signature)
- **StatusDot:** dot in STATUS color + text label; color alone never carries the information.
- **Lane header & priority marker:** colors only from `LANE`; priority critical=red, high=ochre, medium=neutral/accent, low=text-muted.

### Navigation
- **Sidebar (desktop):** P2-bg, entries ~13px, group marks via `.label-sys`; active = accent-subtle surface + light accent text/bar; inactive text-secondary, hover bg-hover. Wordmark in General Sans 600.
- **Mobile:** one overview (operator picture 2026-12-25, `eine-uebersicht/2.png`; replaces the menu sheet). `/chats` is where the app starts and where every back arrow and the system's edge swipe lead. Top to bottom: the head (the brand's name, search, new chat); one scroll area with the ways — the user's main pages after Chat as rows (default Models with "N running" when known, Knowledge), then More, which unfolds every remaining page in place as rows with their numbers and folds again (`MainNavRows phone`, the desktop column's part; order in `lib/navSheet.ts` `moreFold`) — a thin line, the chats (Needs you, Pinned, Today, Yesterday …) and the regular jobs as one quiet block; fixed above the home indicator "Talk to Jarvis" and Settings as two rows (`OverviewFoot`). No tab bar, no floating menu. Every page comes from the `nav.page` register through the user's layout (Settings › Navigation, ADR-107); a page has one name on every menu surface. Folded, More carries the sum of what waits behind it. Every other page's head (and every chat header) carries a back arrow to the overview at the left (`BackToOverview`) — no menu button, no drawer, no swipe gesture of our own: the edge swipe is the browser's back, so the entry beneath every page is the overview (a link from page to page replaces, `usePageHops`). The page itself keeps the home bar clear (`main-content-pb-safe`, in the chat the composer, on the overview its two fixed rows). On detail pages the head becomes the context bar (K12).

## Do's and Don'ts

### Do:
- **Do** take every color from `colors.ts` (`C`, `STATUS`, `LANE`, `STATUS_TEXT`, `P2`) — new meaning ⇒ new token, only then use it.
- **Do** use color other than the bone accent exclusively for status; structure is carried by surface.
- **Do** solve depth through surface tone (card = one step lighter than the page; hover/selection sink).
- **Do** check contrast: body/labels ≥4.5:1; on accent surfaces always `on-accent` text, on full status surfaces `on-status`; text-dim only for decoration/meta.
- **Do** make every interactive state visible through surface+border: hover, focus ring, active chips — never through a glow.
- **Do** respect `prefers-reduced-motion`; motion = short fade/slide with ease-out (`cubic-bezier(0.16,1,0.3,1)`, 100–300ms), only transform+opacity.
- **Do** keep touch targets ≥44px and safe areas on iPhone.

### Don't:
- **Don't** introduce a second accent — the one accent is bone; clay lives on only as `data-clay` in charts. Cyan/teal (#00E5FF, #0FA3A3) are v3 regressions.
- **Don't** use purple/violet in any form — the central anti-reference.
- **Don't** use neon glow, colored shadows, accent `box-shadow` halos, `backdrop-blur` as decoration.
- **Don't** use gradient text (`background-clip: text`) or color gradients as an accent.
- **Don't** create local color palettes or inline hex in components — not even "just temporarily".
- **Don't** use status colors for decoration or reinterpret them per page.
- **Don't** build identical card grids without variance, hero-metric templates, stock/marketing metaphors — a working console with a signature, not a landing page.

> **Documented exceptions to the Color-Means-Status rule** (not a regression violation): external brand identities (`BRAND` — LinkedIn, language badges etc.), the terminal ANSI palette (`XTERM_THEME`, incl. cyan/magenta — terminal content fidelity) and the freely selectable board identity colors (`WORKSPACE_COLORS`, with deliberate extras pink/orange/blue — not structural, no purple). These are named and centralized in `colors.ts`.
