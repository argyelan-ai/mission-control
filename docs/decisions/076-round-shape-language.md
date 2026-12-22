# ADR-076 — Round shape language for touchable things, angular only in the grid

**Status:** Accepted
**Date:** 2026-08-23
**Scope:** Frontend/Design-System

> **Note (2026-12-22) — [ADR-118](118-style-a.md).** The rule stays: round for what
> you touch or what floats, angular in the grid. On screens that have moved
> to the look "Style A" the pixel values below are replaced by its scale
> (control 9.6, row and card 12, dialog and popover 16.8, sheet 21.6 px).
> Screens that have not moved keep the values of this document.

_Translated from German 2026-12; content unchanged._

## Context

Mission Control started with a deliberately **angular** shape language. This is
stated in `DESIGN.md` ("Angular radii: sm 2px, md 4px, lg 6px, xl 10px", "the
shape language stays angular") and in the tokens of `globals.css`.

In practice the app drifted away from it. Operator finding, 23.08.2026: "we are
building round elements — it is not yet consistent across the whole UI, but
from now on we have to watch for it and anchor it in the UI."

Measured instead of estimated (`frontend-v2/src`, `.tsx`):

| Class | Occurrences | Value | Remark |
|---|---|---|---|
| `rounded-lg` | 436 | 6px | |
| `rounded-md` | 276 | 4px | |
| `rounded-xl` | 174 | 10px | |
| `rounded` (bare) | **173** | 4px | **not in the scale** — Tailwind default |
| `rounded-full` | 139 | ∞ | |
| `rounded-sm` | 115 | 2px | |
| `rounded-2xl` | **30** | 16px | **not defined** — Tailwind default |

Two insights from this:

1. **The app was never half round.** It was soft-angular almost everywhere
   (2–10px); only pills and avatars were truly round. The impression of "partly
   round already" came from exactly this break — two shape languages side by side.
2. **The scale was already running out.** 203 places (173 bare `rounded` + 30
   undefined `rounded-2xl`) silently bypassed the tokens and landed on Tailwind
   default values. That is the real consistency killer — not the numbers, but
   the leaks.

## Decision

**What you touch or what floats gets round. What sits tightly in the grid stays
angular.**

| Role | Class | before | now | Used for |
|---|---|---|---|---|
| Dense / grid | `rounded-dense` | — | 4px | table cell, terminal, code, log |
| Marker | `rounded-sm` | 2px | 6px | dot, mini chip, badge |
| Control | `rounded-md` | 4px | 10px | button, input field |
| Card | `rounded-lg` | 6px | 14px | list row, tile |
| Surface | `rounded-xl` | 10px | 20px | island, panel |
| Floating | `rounded-2xl` | *(16px, undef.)* | 28px | dialog, sheet |
| Pill | `rounded-full` | ∞ | ∞ | chip, avatar, switch track |

Plus role aliases (`--radius-control`, `--radius-card`, `--radius-surface`,
`--radius-floating`, `--radius-pill`), so that the question in new work is
"what is this?" and not "which number?".

**Why the exception for the grid and not a blanket "everything round":** a
radius fights against the edge in a grid. In tables, in the terminal and in code
blocks it costs space that dense data needs, and makes soft what one reads
precision from. Everywhere else it says the opposite: touchable, movable,
self-contained. With that, "partly round" is no longer an inconsistency but a
rule.

**Implemented via the tokens, not via the call sites.** Six lines in
`globals.css` change around 1140 places along with them. Only the exceptions and
the leaks are touched.

## Alternatives

- **Stay angular and roll back the round places.** Rejected: the judgement on
  shape lies with the operator, and his direction is clear. Besides, it would be
  the more expensive route — the round places are spread over 75 files, the
  tokens are one file.
- **Blanket everything round, without a grid exception.** Rejected: in tables
  and in the terminal a large radius eats space and precision. Without the
  exception we would have the same break, just with the opposite sign.
- **Build only new components round, leave the existing ones.** Rejected: this
  is exactly how the current state came about. A design system that only
  applies to new builds is not a system.
- **Change the values by search-and-replace at the call sites.** Rejected: 1140
  places, no way back, and the next recalibration would again be a big project
  instead of one line.

## Consequences

### Positive

- A recalibration in the future costs one line, not a refactoring.
- The leak places are closed; the scale is the truth again.
- `DESIGN.md` and practice say the same thing. Before, the docs said "angular",
  and whoever followed them built against the existing code.

### Negative / risk

- **The visual diff is large and hits everything at once** — also pages that
  nobody looked at during the rebuild. Countermeasure: after the build, an image
  walkthrough over Sessions, Tasks, Runtimes and Home; the numbers are adjusted
  to screenshots, not to a table.
- The way back is one line — the risk is cheap to bear.
- The formerly bare `rounded` now sit uniformly on `sm` (6px). Where a control
  is in fact hiding behind one, it belongs on `md` — this shows up in the image
  walkthrough and is raised specifically, not across the board.

### Pitfall during implementation (documented because it will come back)

The first sweep also replaced the English word "rounded" **in comments**
("14px × 1.5, rounded" → "rounded-sm") and damaged eight prose places. A class
sweep must check two conditions: the line is not a comment, and the hit sits
inside a pair of quotation marks.

## References

- Affected files: `frontend-v2/src/styles/globals.css` (`@theme` block),
  `DESIGN.md` (frontmatter, doctrine, shapes, buttons, chips, cards),
  69 `.tsx` with formerly bare `rounded`
- Related: ADR-075 (group chat — its dialogs were the occasion on which the
  break became visible)
