#!/usr/bin/env python3
"""Render docs/andockstellen.md from docs/andockstellen.json.

The JSON file is the ONE machine-readable catalog of MC's Andockstellen
(extension points): every place where one more panel, page, command, section,
card, hook or registry entry can dock, with its status today. This script only
renders it; it never decides anything. The rules behind it are ADR-107.

    python3 tools/render-andockstellen.py           # rewrite the doc
    python3 tools/render-andockstellen.py --check   # exit 1 when the doc is stale

The guard is backend/tests/test_andockstellen_catalog.py (generated doc vs.
this renderer, ids, cited paths and symbols, registry files). Standard library
only; runs on Python 3.9+.
"""
from __future__ import annotations

# rule: R-andockstellen-catalog-current - the doc is rendered, never hand-edited; the guard compares

import argparse
import json
import sys
from pathlib import Path
from typing import List, Optional

REPO_ROOT = Path(__file__).resolve().parents[1]
SOURCE = REPO_ROOT / "docs" / "andockstellen.json"
OUTPUT = REPO_ROOT / "docs" / "andockstellen.md"
REGEN_CMD = "python3 tools/render-andockstellen.py"

STATUS_ORDER = ("registry", "hook", "hardwired", "missing", "locked")

INTRO = """\
MC is a slim core that grows through **registries**. This page lists every
place where something can dock, and how far each place is today. The rules
are decided in [ADR-107](decisions/107-extension-points-and-building-blocks.md).

## Words

| Word | Meaning | UI (EN / DE) |
|---|---|---|
| **Andockstelle** | A fixed, named place in MC where entries register. Id in dotted English, e.g. `chat.panel`. | Extension point / Andockstelle |
| **Baustein** | A named set of entries in one or more Andockstellen, e.g. "Changes" = the `diff` entry in `chat.panel`. Built-in features are Bausteine too. | Building block / Baustein |

Not used for this, because the words are taken: *plugin* (coding-CLI plugins
per agent, "Erweiterungen" in the German UI), *extension* (the `.mcext`
bundle), *module* (a backend vertical, ADR-044). A module in the sense of
ADR-102 principle 4 is a package of one or more Bausteine.

## Rules (stage 1: built-in Bausteine only)

1. **One registry per Andockstelle.** Consumers read only through the
   registry (`all()` / `get()`); no consumer keeps its own list of ids, no
   `switch` / `if` over ids.
2. **Built-ins are entries.** They register at module load through the same
   `register()` a later source would use.
3. **Duplicate ids throw; an unknown Baustein id throws; an entry of a
   disabled Baustein is skipped silently** (a stripped vertical leaves no dead
   button).
4. **Labels** are i18n keys present in `en.json` **and** `de.json`.
   **Icons** are lucide components; no colour per Baustein.
5. **Gates are data:** the Baustein's build flag (`enabled`), `adminOnly`
   where the Andockstelle defines it, `chatKinds` for panels. Nothing else in
   stage 1 — no `when` callback, no permissions.
6. **Stored ids are checked on read** against the registry; unknown ids are
   dropped, missing ids get their default.
7. **Crash isolation:** content drawn from a registry entry sits inside an
   error boundary; one broken entry shows a quiet card, the page keeps working.
8. **Where registries live:** `frontend-v2/src/andockstellen/<name>.ts(x)`,
   each listed in `andockstellen/index.ts`. Declared exception:
   `settings.section` stays the data list in
   `components/settings/sections.ts` until its legacy body chain is gone.
9. **Two real users.** A new Andockstelle needs two real users in the repo
   (built-in entries count) and a row in `docs/andockstellen.json` in the
   same PR.
10. **Foreign code is not part of stage 1.** Stage 2 needs its own ADR and a
    second operator yes; until then ADR-093's "rejected for now" holds.

## A Baustein in five steps

1. **Entry:** one `register()` call in the registry file of the Andockstelle
   (`frontend-v2/src/andockstellen/…`), or one `append` in `register(app)` of
   a backend vertical.
2. **Labels:** the label key in `frontend-v2/messages/en.json` and `de.json`.
3. **Phone:** open the surface at 390 px and check the entry is reachable.
4. **Test:** a dummy-entry test — the entry appears on every surface of the
   Andockstelle and nowhere else.
5. **Picture:** 390 px and 1440 px pictures in the run record (never in the
   public PR); update `docs/andockstellen.json` and run
   `python3 tools/render-andockstellen.py`.

## Contract (frontend, stage 1)

```ts
// frontend-v2/src/andockstellen/types.ts
export type Label = { key: string; fallback: string };   // full next-intl path + English fallback
export type BausteinSource = "builtin";                   // stage 2 may add another source — not now

export interface BausteinMeta {
  id: string;            // "core", "changes", "browser", "group-result", "bench-studio"
  name: Label;
  source: BausteinSource;
  enabled: boolean;      // build-time switch; entries of a disabled Baustein are not registered
}

export interface EntryBase {
  id: string;            // unique inside its Andockstelle, /^[a-z0-9][a-z0-9.-]*$/
  baustein: string;      // BausteinMeta.id
  label: Label;
  icon: LucideIcon;
  order?: number;        // default position; ties keep registration order
}

// frontend-v2/src/andockstellen/registry.ts
export interface Registry<T extends EntryBase> {
  readonly id: string;                 // the Andockstelle id, e.g. "chat.panel"
  all(): readonly T[];                 // sorted by (order ?? 1000, registration index)
  get(id: string): T | undefined;
  has(id: string): boolean;
  register(entry: T): () => void;      // returns "unregister"
}
export function createRegistry<T extends EntryBase>(andockstelleId: string): Registry<T>;
```

Each Andockstelle extends `EntryBase` with its own fields (for example
`chatKinds` and `render(ctx)` for `chat.panel`, `href` and
`defaultPlacement` for `nav.page`).

## Contract (backend)

The backend Andockstellen exist already: module-level lists in
`backend/app/verticals/hooks.py`, each with one runner that logs and swallows
errors. A vertical appends in `register(app)`; core never imports a vertical
(ADR-044).

```python
some_hooks: list[Callable[..., Awaitable[T]]] = []      # the registry
async def run_some_hooks(session, ...): ...              # the only caller; errors are logged, never raised
# a vertical, in register(app):
#   if fn not in hooks.some_hooks: hooks.some_hooks.append(fn)
```
"""

STAGE_ONE = """\
## Built in stage 1

| Andockstelle | Registry | PR |
|---|---|---|
"""

LOCKED_INTRO = """\
## Locked on purpose

These places stay closed. Opening one needs a decision (ADR), not a
registry entry.
"""

STAGE_TWO = """\
## Stage 2 (not decided)

Foreign Bausteine — code that does not come from this repository — are not
possible. Allowing them needs its own ADR and a second operator yes
(ADR-107 §7). Until then ADR-093's "rejected for now" holds unchanged.
"""


def load(path: Path = SOURCE) -> dict:
    return json.loads(path.read_text(encoding="utf-8"))


def _esc(text: str) -> str:
    return str(text).replace("|", "\\|").replace("\n", " ")


def _where(row: dict) -> str:
    parts = [f"[`{_esc(w['path'])}`](../{w['path']}) `{_esc(w['symbol'])}`" for w in row["where"]]
    return "<br>".join(parts)


def _status(row: dict) -> str:
    text = f"**{row['status']}**"
    if row.get("planned_in"):
        text += f" → registry in {row['planned_in']}"
    return text


def counts(data: dict) -> dict:
    c = {s: 0 for s in STATUS_ORDER}
    for row in data["andockstellen"]:
        c[row["status"]] += 1
    return c


def render(data: dict) -> str:
    rows = data["andockstellen"]
    out: List[str] = []
    w = out.append
    w("<!-- GENERATED FILE — DO NOT EDIT BY HAND. -->")
    w(f"<!-- Source: docs/andockstellen.json · regenerate: {REGEN_CMD} -->")
    w("<!-- Guard: backend/tests/test_andockstellen_catalog.py fails when this file and the source drift. -->")
    w("")
    w("# Andockstellen (extension points) and Bausteine (building blocks)")
    w("")
    w(INTRO)

    w(STAGE_ONE.rstrip("\n"))
    for row in rows:
        if row.get("planned_in"):
            w(f"| `{row['id']}` — {_esc(row['title'])} | {_esc(row['status'])} today | {_esc(row['planned_in'])} |")
    w("")

    w("## Catalog")
    w("")
    c = counts(data)
    w(f"{len(rows)} Andockstellen: " + " · ".join(f"{c[s]} {s}" for s in STATUS_ORDER) + ".")
    w("")
    w("**Status words**")
    w("")
    for s in STATUS_ORDER:
        w(f"- `{s}` — {data['statuses'][s]}")
    w("")
    w("Prio: `P1` first build slice · `P2` after it · `P3` later or an idea · `-` nothing to build. "
      "Code is cited by path and symbol, never by line number.")
    w("")
    for group in data["groups"]:
        grows = [r for r in rows if r["group"] == group["id"]]
        if not grows:
            continue
        w(f"### {group['title']}")
        w("")
        w("| Andockstelle | What | Status | Prio | Phone | Where (path · symbol) | Example | Note |")
        w("|---|---|---|---|---|---|---|---|")
        for r in grows:
            w(f"| `{r['id']}` | {_esc(r['title'])} | {_status(r)} | {_esc(r['prio'])} | {_esc(r['phone'])} "
              f"| {_where(r)} | {_esc(r['example'])} | {_esc(r.get('note', ''))} |")
        w("")

    w(LOCKED_INTRO)
    for r in rows:
        if r["status"] == "locked":
            w(f"- `{r['id']}` — {_esc(r['title'])}: {_esc(r.get('note') or r['example'])}")
    w("")
    w(STAGE_TWO.rstrip("\n"))
    w("")
    return "\n".join(out)


def main(argv: Optional[List[str]] = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--check", action="store_true", help="exit 1 if the doc is stale")
    args = ap.parse_args(argv)
    text = render(load())
    if args.check:
        current = OUTPUT.read_text(encoding="utf-8") if OUTPUT.exists() else ""
        if current != text:
            print(f"docs/andockstellen.md is stale — run: {REGEN_CMD}", file=sys.stderr)
            return 1
        print("docs/andockstellen.md is up to date")
        return 0
    OUTPUT.write_text(text, encoding="utf-8")
    print(f"wrote {OUTPUT.relative_to(REPO_ROOT)}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
