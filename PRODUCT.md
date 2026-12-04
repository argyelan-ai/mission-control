# Product

## Register

product

## Users

The operator — runs Mission Control self-hosted for their own work. An IT professional, not a frontend developer. Uses MC in the evening and at weekends, often remotely from a laptop or phone. The operator leads: direction, approvals, priorities — and does not want to fight fires.

Secondary: agents appear in the UI as the starting point of a chat (with an inbox and a notebook, ADR-106); short-lived work sessions ("heads") stay a preview until ROADMAP stage 2 decides on them. The permanent agent fleet is dormant and stays available for existing installations.

## Product Purpose

The cockpit for your own AI: one chat, your own models and devices, your own knowledge — on your own hardware, as simple as Claude, installable by anyone ([ADR-102](docs/decisions/102-cockpit-direction.md), replaces the north star "autonomous team" from ADR-085).

Work happens in chats instead of with fixed agents: each chat picks its model and harness and can change both at any time; an agent is only the starting point of a chat ([ADR-106](docs/decisions/106-everything-is-a-chat.md)). Local AI and devices belong to the core, the cloud is the fallback. The core stays slim (chat, models and devices, knowledge and projects, insights); everything else is a module. The phone is a full client.

Success means: the operator uses MC every day, lands in the last chat and sees within seconds what is waiting for them, what came out and what it cost. The UI is a working instrument, not a showcase.

Rules: [docs/PRINCIPLES.md](docs/PRINCIPLES.md) · Status and next steps: [docs/ROADMAP.md](docs/ROADMAP.md).

## Brand Personality

Serious. Calm. Precise. — "Serious. Dark. No neon. No purple." (the colors.ts doctrine)

Dark is the default and the character. A light mode exists as a per-browser option (Settings → Appearance, ADR-087) and follows the same rules — it does not replace the dark default.

The feel of an operations room: focused, trustworthy, unexcited. References: Bloomberg Terminal (density + seriousness), Linear.app (precision + reduction), Stripe Dashboard (clarity). Trust comes from restraint — the system looks competent because it does not beg for attention.

## Anti-references

- **Generic AI-tool purple** (#8B5CF6/#7C3AED dashboards with a purple gradient): MC had exactly this look and deliberately dropped it with the MC=Teal decision (June 2026). Purple is forbidden.
- **Neon glow & glassmorphism as decoration**: no glowing shadows, no backdrop-blur without a function.
- **Status fireworks**: no 5 equally loud, saturated colors per screen. Status colors are muted and sparing.
- **SaaS marketing aesthetic**: hero metrics, gradient text, identical card grids — this is a working console, not a landing page.

## Design Principles

1. **One voice.** One accent (Clay, used sparingly — state v5 "Signal · warm", values in DESIGN.md), gray for structure. Color means state or action — never decoration.
2. **Status is information.** The STATUS/LANE vocabulary is identical across the app: the same color means the same thing on every page.
3. **Calm over stimulus.** No glow, no blur, no effect without a function. Attention belongs to the data and the agents.
4. **Single source.** `colors.ts` is the only color vocabulary. Local palettes and inline hex are regressions, not design freedom.
5. **Operable stays usable.** Keyboard, screen reader, zoom — WCAG AA is the lower bound, not the goal.

## Accessibility & Inclusion

- WCAG 2.2 AA as the binding standard, verified by accesslint live scans (as of June 2026: 0 violations on Home + the New Task modal, including all expanded states).
- Body/label text ≥4.5:1 on all backgrounds (#050505–#161616); `textDim` only for decoration/inactive icons.
- Interactive elements with real labels (aria-label / htmlFor+id), visible focus, no keyboard traps.
- Never block pinch zoom (no `maximumScale: 1`), respect `prefers-reduced-motion`.
- UI tests actively walk through all states (modes, accordions, toggles) — a scan of the default state is not a UI test.
