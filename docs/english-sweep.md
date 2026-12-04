# English sweep — translating the remaining German

**Rule (operator, 2026-12-04):** everything in this repository is English, so
anyone can contribute. German is only an optional UI language of MC and lives
in `frontend-v2/messages/de.json` (plus tests that check German UI text). See
AGENTS.md, CONTRIBUTING.md and [PRINCIPLES §6](PRINCIPLES.md#6--language-rule)
rule 5.

MC grew in a German-speaking home lab, so about **24,700 German lines in about
1,140 files** were still in the tree when the rule came in (measured on
`main` 2026-12-04 with `scripts/german_text_scan.py`). They are translated in
batches of one PR each. Until a file is done, its German line count is frozen
in `scripts/german_text_baseline.json`; `backend/tests/test_english_only_ratchet.py`
fails when any file gains German.

## How to work one batch

1. `python3 scripts/german_text_scan.py --report` lists every file with its
   German line count; `--list <file>` prints the lines.
2. Translate the files of the batch. Keep meaning, structure, links, code and
   identifiers; only the language changes.
3. `python3 scripts/german_text_scan.py --update` lowers the baseline (it never
   raises a number). Commit the smaller baseline in the same PR.
4. Run the tests of every file you touched (comments only → the file's own
   tests; strings → see "Careful" below).

## Order

1. Entry docs (README, AGENTS, CONTRIBUTING, PRINCIPLES, ROADMAP, ARCHITECTURE,
   DESIGN, PRODUCT, `docs/produkt/`)
2. ADRs (`docs/decisions/`)
3. Other docs
4. Backend code: comments, docstrings, log and exception messages, strings
5. Frontend code comments
6. Scripts, docker, tools, config
7. Tests: comments, test names, fixtures

## Careful — strings that are behaviour, not prose

Translating these changes what MC does or shows. Each needs its own small
change with tests, not a sweep edit:

- **Wire formats agents write and the backend checks** — for example the
  reflection section headings in `backend/app/constants.py` (mirrored in
  `docker/omp-bridge/bridge.py` and the agent templates) and the
  `reflection_verdict` keywords in `backend/app/routers/agent_comments.py`.
  Changing them needs both spellings accepted for a while, the templates
  updated, and stored history still readable.
- **Record and API keys** — for example the German keys of the run record
  (`backend/app/services/run_record.py`), which the frontend reads. Renaming
  is a format change with a compatibility window.
- **German sentences the backend sends to the screen** (reason texts, HTTP
  `detail`, notification texts). Translating them to English would put English
  on a German screen. The fix is a code plus `en.json`/`de.json` keys
  (PRINCIPLES §6 rule 3), not a translation in place. Labels the frontend maps
  back to keys (for example in `NodePairingDialog.tsx`) must change on both
  sides together.
- **Prompts and instructions sent to models** (agent templates in
  `backend/templates/`, briefs built in backend services, CLI/MCP tool texts).
  English is the target (work language `en`), but check the template tests and
  any test that asserts the prompt text.
- **Messages asserted in tests** (`pytest.raises(match=…)`, `assert "…" in
  resp.text`, `expect(…).toBe("…")`): translate the message and the assertion
  in the same PR.
- **German as data** stays German and gets a `lang-de-ok` marker on the line:
  stop-word lists, German keyword lists used to match UI text in both
  languages, recorded terminal or chat fixtures that contain German on
  purpose, tests of the German UI.

## ADRs

An ADR records a decision; translating it is a non-semantic change:

- Translate in place. Keep the number, the status, the date, the decision and
  every link. Add one line under the header:
  `_Translated from German 2026-12; content unchanged._`
- Keep the file name, even a German one (`077-rezept-…`, `080-…-steuerkanal-…`),
  unless every reference is updated in the same PR; file names are linked from
  code comments, other ADRs and docs.
- A translation never changes what was decided. If the translator finds a
  mistake or an outdated statement, that is a new ADR or a separate PR.

## German file and folder names

A rename is a separate change from a translation, with every reference updated
in the same PR (`git grep <old-name>`). Known German names: `docs/produkt/`
(`landkarte.yaml`, `regeln.yaml`, `inventar.json`, `luecken-basis.json`, read
by the `kz` coherence tool and `.kohaerenz.yaml` / `.github/workflows/kohaerenz.yml`),
`docs/specs/runtimes-buehne-v2.md`, and the ADR file names above.
