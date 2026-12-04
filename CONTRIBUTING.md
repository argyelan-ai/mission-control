# Contributing to Mission Control

Thanks for your interest! A few ground rules keep this codebase healthy.
Everyone participating is expected to follow the
[Code of Conduct](CODE_OF_CONDUCT.md).

## Getting started

1. Fork + clone, then follow the Quickstart in [README.md](README.md).
2. `make help` lists the common entry points — `make test`, `make up`,
   `make build-dev` (hot-reload dev images) etc.
3. Backend tests: `make backend-venv` once (builds `backend/.venv` from
   `backend/requirements.lock` — the same pins the image and CI use), then
   `make test-backend`.
   Dependencies: add them to `backend/pyproject.toml`, then `make lock`; to
   bump one package, `make lock UPGRADE=<package>`. Commit the changed
   `requirements.lock` in the same PR — image and CI install only from it.
4. Frontend tests: `cd frontend-v2 && npm run test:run` (or `make test-frontend`)
5. Building an optional feature bundle? Start with
   [Build a vertical](docs/setup/build-a-vertical.md).

## Workflow

- **Branches**: never commit to `main`. Use `feat/…`, `fix/…`, `docs/…`.
- **Commits**: conventional prefixes (`feat:`, `fix:`, `docs:`, `chore:`).
- **Tests**: changes to backend logic need pytest coverage; frontend
  components need vitest coverage. The suite must be green before review.
- **Migrations**: any model change requires an Alembic migration
  (`docker compose exec -u mcuser backend alembic revision --autogenerate -m "..."`).
  Never edit an already-merged migration.
- **Architecture changes** (new service, new runtime, new dispatch flow, new
  table): update `docs/ARCHITECTURE.md` and add an ADR in `docs/decisions/`
  (template: `_template.md`). Superseded decisions get a new ADR that marks
  the old one — originals are never deleted.

## Code conventions

- Backend: Python 3.12, SQLModel `AsyncSession` everywhere, routers stay
  thin — logic lives in `backend/app/services/`.
- Frontend: TypeScript strict; colors ONLY via the token maps in
  `frontend-v2/src/lib/colors.ts` (see `DESIGN.md` — one accent, clay,
  used sparingly; every other colour means status; no purple). UI changes follow
  [`docs/design/ui-craft.md`](docs/design/ui-craft.md).
- FastAPI route ordering: static path segments before parameterized routes.
- No secrets, tokens, personal data, or machine-specific absolute paths in
  code, configs, or fixtures — parameterize via env vars with portable
  defaults.

## Reporting bugs

Open an issue with: what you did, what you expected, what happened, relevant
logs (`docker compose logs backend --tail=100`). For security issues see
[SECURITY.md](SECURITY.md) — do not open public issues for vulnerabilities.

## How development works here

**This repository is the upstream.** Development happens directly on
`main` via feature branches and pull requests — what you see is what the
maintainers run. (Early releases were published as squashed snapshots from a
private repo; since 2026-07-03 this repo is the single source of truth. The
pre-launch history remains private because it contained credentials.)

- **Everything in this repository is English**, so that anyone can
  contribute: code, comments, docstrings, log and exception messages, commit
  messages, PR titles and bodies, docs, ADRs, YAML/JSON keys and descriptions,
  test names. German is only an optional **UI language** of MC: it lives in
  `frontend-v2/messages/de.json` (and in tests that check that German UI text).
- The codebase grew in a German-speaking home lab, so older files still
  contain German. They are being translated batch by batch
  ([docs/english-sweep.md](docs/english-sweep.md)). **Write new text in English
  even inside a German file** — do not match the old language. CI enforces
  this: `backend/tests/test_english_only_ratchet.py` fails when a file gains
  German lines (check locally with `python3 scripts/german_text_scan.py`).
  Translating a file? Lower its number with
  `python3 scripts/german_text_scan.py --update` in the same PR.
- **User-facing strings** always go through `t()` (`docs/i18n.md`) — never
  hardcode UI text in either language. A German label in the English default
  UI is a bug, not a style preference.
- CI runs a **leak gate** (gitleaks + forbidden-file check) on every push and
  PR in addition to tests.
- Maintainer-private modules (e.g. a personal publishing pipeline) live in private
  overlay repositories synced via `scripts/dev-overlay.sh` — their paths are
  gitignored here. You can use the same mechanism for your own private
  verticals.
