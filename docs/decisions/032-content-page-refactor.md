# ADR-032 — Content Page Refactor: From 4 Tabs to 2 Top-Level Pages

**Status:** Superseded (2026-09-29) — `/content` and `/news` were removed together with the
news vertical (migration `0206_drop_news_tables`).
**Date:** 2026-05-10
**Scope:** Frontend/Pages · UX/Navigation

_Translated from German 2026-12; content unchanged._

## Context

The `/content` page had 4 historically grown top-level tabs:

| Tab | Purpose | Status |
|---|---|---|
| Pipeline | Generic board kanban (idea → script → publish) | Inactive |
| News Hub | News crawler + RSS + public site news.argyelan.ai | Active |
| Shorts | Argyelan multi-format content director console | Active (new) |
| LinkedIn Video | Legacy video generation pipeline | Inactive |

The operator no longer used Pipeline and LinkedIn Video. Shorts was the new master interface for Argyelan content. News Hub was a standalone monitoring system that did deliver trend signals for Shorts, but was semantically misplaced as a sub-tab under "Content".

## Decision

1. **News Hub becomes its own top-level page** `/news` with its own sidebar navigation (`Newspaper` icon).
2. **`/content` is reduced to ShortsHub** — no tabs anymore, only Argyelan content.
3. **Pipeline and LinkedIn Video components are removed on the frontend side** (backend routers stay untouched for now).

## Alternatives

- **Variant A (2 tabs: Argyelan + News):** News left under `/content`. → Rejected because News is not a content-editing tool, it is a monitoring system with its own public site. Semantically wrong mix.
- **Variant C (News as a mini section in Shorts):** Trend radar as a collapsible component. → Rejected because NewsHub is 1,208 lines — a mini version would be significant new development without a clear ROI.

## Consequences

### Positive
- Clear semantic separation: Content = production, News = monitoring
- `/content` reduced from 559 lines to 26
- No context switch for the operator between content planning and the news crawler
- LinkedIn Video (746 lines) deleted completely — dead code gone

### Negative
- Sidebar gets 1 item longer (14 → 15 items)
- News trend signals for Shorts now require navigating `/news` → `/content`

## References

- Affected files:
  - `frontend-v2/src/app/content/page.tsx` (26 lines, down from 559)
  - `frontend-v2/src/app/news/page.tsx` (new, 25 lines)
  - `frontend-v2/src/components/layout/Sidebar.tsx` (+1 NAV_ITEM)
  - `frontend-v2/src/components/linkedin-video/LinkedInVideoPanel.tsx` (deleted, 746 lines)
- Commits: `487b3813` — feat(content): add /news route + sidebar nav (merged to main)
- Related ADRs: —
