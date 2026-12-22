# ADR-118 — The look "Style A": Geist, one bone accent, Tabler icons, Base UI

**Status:** Accepted (2026-12-22, operator acceptance of the look for the dark theme; the light theme is **not** accepted yet, see §6) · amends ADR-076 (radius values on moved screens), ADR-087 (where colour values live, on moved screens) and ADR-107 §4 ("icons are lucide components") · replaces, screen by screen, the look "v5 Signal · warm" described in `DESIGN.md`
**Date:** 2026-12-22
**Scope:** Frontend/Design-System · Docs

## Context

The new chat (ADR-117) gets a new look. The operator chose it on 2026-12-22
from a prototype: calmer, one typeface, one pale accent. The foundation for
it is built (tokens, base components, a component page for development) and
touches no existing screen. Until now the look lived only in `DESIGN.md`;
no decision document named the typefaces, the accent, the icon set or the
component base. This one does, so that the next screens are not styled by
taste, and so that it is written down when the old look may be deleted.

## Decision

### 1. One typeface family

**Geist** for all text, **Geist Mono** only for machine values (a path, a
command, a branch). It replaces General Sans (interface text), Clash Display
(titles, wordmark) and JetBrains Mono (labels, values). Weights 400, 500,
600. Sentence case; no capitals as decoration. Both fonts are under the SIL
Open Font License 1.1 and are served from the product itself.

### 2. One accent: bone

The one accent is **bone** (`primary`, #EBE8DE in dark). It marks the one
primary button of a screen and what is running right now, nothing else. It
replaces clay. Selection is neutral (a ground tone and a stronger line),
never the accent. Every other colour means status (`ok`, `warn`,
`destructive`) and always comes with a word or an icon. The ground is a
warm near-black, one step per layer; surfaces are separated by a line and a
tone, not by a shadow.

### 3. The one exception to the no-purple rule

The rule "no purple or violet in any form" stays. **One exception, by
operator decision of 2026-12-22: the effort slider.** It runs from grey over
lavender to violet and may glow. The values `--ui-effort-*` are used in the
effort slider component and nowhere else; a guard counts any other use as
an error. The exception names one control, not a colour that is now free.

### 4. Icons and components

- Icons: **Tabler** (`@tabler/icons-react`, MIT), stroke 1.75. It replaces
  Lucide on moved screens. This amends ADR-107 §4: a building block's icon
  is a Lucide component on a screen of the old look and a Tabler component
  on a moved one; no building block gets a colour either way.
- Components: **Base UI** (`@base-ui/react`, MIT) carries keyboard
  operation, focus handling and sheets. It replaces Radix on moved screens.
  The base components live in one folder (`components/foundation/`); a
  missing one is added there and shown on the component page, never built
  inside a screen.
- Marks of harnesses come from the existing `HarnessIcon`. Third-party
  logos are not copied in again.

### 5. Two token sets, for a limited time

1. The new values are declared on a class (`.ui-scope`), not on the root.
   A moved screen puts that class on its outermost element; dialogs, sheets
   and popovers, which render outside the view, carry it themselves.
   Outside that class the new values do not exist and existing pages do not
   change.
2. **A screen moves as a whole, never half.** One file uses one set; the
   design ratchet counts a mixed file, allowed is 0.
3. No new tokens are added to the old set for new work. Fixes to screens
   that have not moved use the old set.
4. **The old set is deleted when the last screen has moved**, and only
   then: the colour tokens in the global stylesheet, the colour module, the
   old shared components, and the Radix, Lucide and font files nobody uses
   any more. The class then moves to the page body, and the Style A section
   of `DESIGN.md` replaces the sections it overrides. The operator's rule
   behind this is that the code stays one unit; the deletion, its moment
   and its check are technical rules of this document: the ratchet's count of
   files on the old set is 0, and a pixel comparison of the moved screens
   before and after the deletion shows no difference.
5. What stays in force on moved screens: the composition rules of
   `DESIGN.md`, the portal rule, the flat rule, the rule that text is never
   dimmed through opacity, 44 px finger targets, and no motion under
   `prefers-reduced-motion`. ADR-076's idea stays (round for what you touch,
   angular in the grid); its pixel values are replaced on moved screens by
   the Style A scale (control 9.6, row and card 12, dialog and popover 16.8,
   sheet 21.6 px). ADR-087's switch (dark, light, system; dark is the
   default) stays; on moved screens the values live in the foundation
   stylesheet instead of the global one.

### 6. The light theme is not accepted

A light theme is derived from the same roles (bone and ink swap places) and
passes the contrast check. **The operator has not seen and not accepted it.**
No moved screen ships light before they have. Until then a moved screen shows
dark, whatever the switch says, or the switch is not offered on it; which of
the two is decided with the first moved screen.

## Alternatives

- **Restyle the old tokens in place** (one set, new values). Rejected: every
  existing page would change at once, without the operator having seen it,
  and a half-moved page could not be told from a finished one.
- **Keep clay, change only the typeface.** Rejected by the operator's choice
  of the prototype.
- **Keep Lucide and Radix under the new look.** Possible, and cheaper today.
  Rejected: the accepted prototype is drawn with Tabler's stroke and built
  on Base UI; two icon sets in one screen is exactly the mix §5.2 forbids.
- **Free the colour violet in general.** Rejected: the rule against the
  generic purple of AI tools is why the product does not look like one.

## Consequences

- For a limited time there are two looks in the product. The chat looks new
  while settings, models and knowledge look old. This is visible and
  accepted; the order in which screens move is the stage plan's.
- Two component bases and two icon sets are installed until §5.4. The cost
  is measured in the foundation's pull request (shared stylesheet +14.5 KB;
  the new components load only on routes that use them).
- A screen that cannot move as a whole has to wait or be split first.
- Way back: before any screen has moved, revert the foundation. After that,
  each moved screen is its own revert; the old set is still there until
  §5.4, which is why the deletion comes last and has a check.

## Open with the operator

1. The light theme (§6).
2. The order in which the screens outside the chat move.
3. Provider marks in the model window (OpenAI, Anthropic, DeepSeek, Qwen):
   which may be shown at all. Until decided, a provider is named in words.

## References

- `DESIGN.md`, section "Style A — the target for new chat screens"
- ADR-076 (round shape language), ADR-087 (theme switch), ADR-107 §4
  (building blocks and their icons), ADR-117 (one chat core)
- `CREDITS.md` (Geist, Base UI, Tabler, adapted components)
