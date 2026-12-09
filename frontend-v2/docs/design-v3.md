# Design v3 — "Control Room · argyelan Edition" (implementation guide)

> Authoritative for all UI work in the redesign branch `feat/frontend-v3-redesign`.
> Token single source: `src/lib/colors.ts` (`C`, `STATUS`, `LANE`, `STATUS_TEXT`).
> CSS tokens: `src/styles/globals.css` (`@theme` + `:root`).

## Core principles

1. **One accent:** argyelan cyan `#00E5FF` (`C.accent`). No second accent, no purple, no rainbow gradients.
2. **Blue-tinted off-blacks** instead of neutral gray: `#04070C → #070B12 → #0B111C → #101827 → #162134` (deep→hover). Depth through surface tone, not through shadows.
3. **Square:** radii sm=2 / md=4 / lg=6 / xl=10px (Tailwind `rounded-*` maps automatically via `@theme`). No `rounded-full` pills for structural elements (exception: status dots, avatars).
4. **Flat:** no backdrop-blur, no colored shadows/glows. Shadows only on overlays (`--shadow-elevated`).
5. **Mono is the signature voice:** JetBrains Mono for micro-labels, IDs, stats, metadata.

## Typography

- **Display:** Clash Display (`var(--font-display)` or class `.display`) — page titles, hero numbers. Weight 500–600, letter-spacing -0.02em.
- **Body/UI:** General Sans (`--font-sans`, Tailwind `font-sans` default).
- **Mono:** `var(--font-mono)` / Tailwind `font-mono`.
- **Micro-label:** utility class `.label-sys` (mono 10px uppercase, ls .14em, muted). Variants: `.label-sys--accent`, `.label-sys--dim`. For section headers, card labels, meta lines — sparingly, but consistently.

## Signature elements

- `.corner-ticks` — cyan corner marks (TL+BR) for hero-like/active panels. Max 1–2 per view.
- **Calm stage:** the background is deliberately empty (subtle cyan veil + grain). NO grids/patterns in the background (operator decision v3.1) — the focus belongs to the content.
- **Measure mark:** 1px line (`C.border`) with a 2px cyan segment on the left — header divider on pages (see `app/page.tsx`).
- Status dots square instead of round where they act as "instrument lamps".

## Rules

- Colors ONLY from tokens (`C.*`, `var(--color-*)`). No inline hex (regression).
- **UI language: English** (operator decision v3.1). Code comments may stay German; user-visible strings (labels, buttons, placeholders, aria/title attributes, toasts) are English.
- Text contrast ≥4.5:1. On cyan surfaces: text `C.onAccent` (#00252B), never white.
- Status colors stay functional: online/warning/error/info unchanged; for running text use `STATUS_TEXT`.
- Hover: lighten the surface one step or border-accent; focus ring global (`:focus-visible`).
- Motion: 100–300ms, ease `[0.16,1,0.3,1]` or spring; only transform+opacity; respect `prefers-reduced-motion`.
- Mobile (iPhone): touch targets ≥44px, safe-area via `.pt-safe/.pb-safe` etc., horizontal scrollers via `.tab-strip`.
- NO functional changes: data logic, queries, handlers, routing stay untouched. Only look/structure in the markup.

## Forbidden (AI slop)

- Purple/violet in any form · gradient text · neon glow · glassmorphism as decoration · identical 3-card grids without bento variation · sun/moon toggle · generic stock metaphors.
