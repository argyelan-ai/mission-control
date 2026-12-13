/**
 * Parity frontend ↔ backend for `chat.card` (ADR-113 §2): every `resolved`
 * entry has a backend twin in `backend/app/cards/` (kind → resolver, read
 * right), and every backend kind has a renderer. `inline` entries draw from
 * the event itself and have no twin, so they are not compared.
 *
 * Today both sides are empty (no resolver yet), so the real check is green
 * on purpose; the dummy cases prove it is not vacuous. The backend side is
 * read from source (`CardKind(kind="…"`), the same way the backend's own test
 * (`backend/tests/test_card_registry.py`) checks every registered kind is
 * written that way.
 *
 * Sabotage probe: register a `resolved` entry in chatCards.tsx without a
 * backend `CardKind` → "the real registries agree" goes red.
 */
import { afterEach, describe, expect, it } from "vitest";
import { readFileSync, readdirSync, statSync } from "node:fs";
import { join } from "node:path";
import { FlaskConical } from "lucide-react";
import { chatCards, resolvedCardIds } from "../chatCards";

const CARDS_DIR = join(__dirname, "../../../../backend/app/cards");

function pyFiles(dir: string): string[] {
  return readdirSync(dir).flatMap((n) => {
    const p = join(dir, n);
    if (statSync(p).isDirectory()) return n === "__pycache__" ? [] : pyFiles(p);
    return n.endsWith(".py") ? [p] : [];
  });
}

/** Kinds declared as `CardKind(kind="<id>", …)` in the given Python sources. */
function backendKinds(sources: readonly string[]): string[] {
  return sources
    .flatMap((s) => [...s.matchAll(/\bCardKind\(\s*kind\s*=\s*"([a-z0-9][a-z0-9.-]*)"/g)].map((m) => m[1]))
    .sort();
}

function parity(frontend: readonly string[], backend: readonly string[]) {
  return {
    noBackendTwin: frontend.filter((k) => !backend.includes(k)).sort(),
    noRenderer: backend.filter((k) => !frontend.includes(k)).sort(),
  };
}

const realBackendSources = () => pyFiles(CARDS_DIR).map((p) => readFileSync(p, "utf8"));

const cleanups: (() => void)[] = [];
afterEach(() => {
  while (cleanups.length) cleanups.pop()!();
});

describe("chat.card parity over resolved entries", () => {
  it("the backend twin exists and is read", () => {
    expect(pyFiles(CARDS_DIR).map((p) => p.slice(CARDS_DIR.length + 1)).sort()).toContain("registry.py");
  });

  it("inline entries are not compared", () => {
    expect(chatCards.all().length).toBeGreaterThan(0);
    expect(resolvedCardIds()).toEqual([]);
  });

  it("the real registries agree", () => {
    expect(parity(resolvedCardIds(), backendKinds(realBackendSources()))).toEqual({ noBackendTwin: [], noRenderer: [] });
  });

  it("a dummy resolved entry without a backend twin is caught", () => {
    cleanups.push(
      chatCards.register({
        id: "dummy-run",
        buildingBlock: "core",
        label: { key: "test.missing.dummy-run", fallback: "Dummy run" },
        icon: FlaskConical,
        data: "resolved",
        render: () => null,
      }),
    );
    expect(resolvedCardIds()).toEqual(["dummy-run"]);
    expect(parity(resolvedCardIds(), backendKinds(realBackendSources())).noBackendTwin).toEqual(["dummy-run"]);
    // …and its backend twin fills it.
    const twin = 'register(CardKind(kind="dummy-run", schema={}, resolve=r, read_right="chat:read"))';
    expect(parity(resolvedCardIds(), backendKinds([...realBackendSources(), twin]))).toEqual({
      noBackendTwin: [],
      noRenderer: [],
    });
  });

  it("a backend kind without a renderer is caught", () => {
    const orphan = 'CardKind(\n    kind="dummy-pr",\n)';
    expect(parity(resolvedCardIds(), backendKinds([orphan])).noRenderer).toEqual(["dummy-pr"]);
  });
});
