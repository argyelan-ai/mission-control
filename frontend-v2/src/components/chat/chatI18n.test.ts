/**
 * Fence against hard-wired UI texts in the chat area.
 *
 * `docs/i18n.md` requires `t()` for new UI texts. The finding from the review
 * of PR #331 was exactly that: `aria-label="Detailgrad"` was German in the
 * English default UI. A test that only checks the labels themselves
 * does not catch the next regression — this one checks the RULE.
 *
 * Two assertions per file:
 *  1. no string literals in `aria-label` / `title` / `placeholder`
 *     / `alt` — `{t("…")}` belongs there;
 *  2. no umlaut outside of comments — the comments of this
 *     area write `ae/oe/ue` anyway, so German text in code stands
 *     out immediately.
 *
 * Gap found in the ContextPanel i18n migration (Oct 2026): most
 * of the hard-wired words there ("Eingabe", "Kontext", "Schliessen",
 * "Quelle", "Frei", "Belegt", "Fenster gesamt", "unbekannt" — and in
 * claudeCommands.ts "Modell wechseln", "Kontext komprimieren" etc.) have NO
 * umlaut at all, so the sabotage probe with "Schliessen" slipped through assertion 2
 * unnoticed. Assertion 3 below closes this gap specifically for
 * exactly the words that regressed in this finding — not a general
 * dictionary scan (too many false positives in TSX with generics), but
 * the concrete strings of this regression, permanently forbidden.
 */
import { describe, it, expect } from "vitest";
import { readFileSync } from "node:fs";
import { dirname, join } from "node:path";
import { fileURLToPath } from "node:url";
import { SLASH_COMMANDS } from "../../lib/claudeCommands";

const HERE = dirname(fileURLToPath(import.meta.url));

// The four UI surfaces that PR #331 touched, plus the shared
// label source of both detail-level switches.
const FILES = [
  "ChatView.tsx",
  "Composer.tsx",
  "ChatOptionsSheet.tsx",
  // The error card of the ACP agents: it shows its text exclusively
  // via `chat.error.*` (spec docs/specs/chat-over-acp.md).
  "ChatErrorCard.tsx",
  // "Send again" (S1-R7): the contract between ChatView and the card, and
  // the notice card, whose sentences without values are translated now.
  "chatResend.tsx",
  // "Quote in reply" under an assistant message (composer quote).
  "QuoteReplyButton.tsx",
  // The "@" file mention list under the composer.
  "composer/FileMentionPalette.tsx",
  "ChatNoticeCard.tsx",
  "AgentCard.tsx",
  "HelperLine.tsx",
  "NotificationRow.tsx",
  "chatOptions.ts",
  "../layout/AppShell.tsx",
  // The diff view in the chat (operator finding 2026-10-04: "Arbeitsstand",
  // "Letzter Commit", "Kein Workspace" were German in the English
  // UI — the file was never on this list), plus the panel rail,
  // sessions page and the shared diff rendering.
  "DiffPanel.tsx",
  "PanelButtons.tsx",
  "../git/GitDiffView.tsx",
  "../../app/sessions/page.tsx",
  // The context panel behind the ring in the composer: until the finding it was hard-wired
  // German ("Eingabe", "Frei", "Schliessen", ...) in the otherwise bilingual
  // UI.
  "ContextPanel.tsx",
  // claudeCommands.ts (the static slash-command list and the
  // CLAUDE_MODELS array that the composer uses for the "/" palette + model switcher)
  // is deliberately NOT on this list: CLAUDE_MODELS carries
  // `label: "Opus"/"Sonnet"/"Haiku"/"Default"` — brand names, identical in both
  // languages (like "CLI"), no regression. The generic
  // `label:` assertion above cannot tell brand names from real
  // German labels; claudeCommands.ts gets the more precise, dedicated
  // assertions further down for that
  // (regression strings + descriptionKey/description shape).
];

function read(rel: string): string {
  return readFileSync(join(HERE, rel), "utf-8");
}

/** Strip block comments and whole comment lines — the rest is code. */
function stripComments(src: string): string {
  return src
    .replace(/\/\*[\s\S]*?\*\//g, "")
    .replace(/^[ \t]*\/\/.*$/gm, "");
}

describe("Chat UI — no hard-wired texts", () => {
  for (const rel of FILES) {
    it(`${rel}: aria-label/title/placeholder kommen aus t()`, () => {
      const code = stripComments(read(rel));
      const literals = [...code.matchAll(/\b(aria-label|title|placeholder|alt)="([^"]*[A-Za-z][^"]*)"/g)]
        .map((m) => `${m[1]}="${m[2]}"`);
      expect(literals).toEqual([]);
    });

    // The umlaut test alone let "Arbeitsstand" and "Kein Workspace"
    // through. These two patterns catch text that sits in the code as a JSX node or as
    // `label: "…"`. Machine abbreviations without
    // lowercase letters stay allowed (git status "A"/"M", file mark "IMG").
    it(`${rel}: no word as JSX text or label literal`, () => {
      const code = stripComments(read(rel));
      const jsxText = [...code.matchAll(/>\s*([A-Za-zÄÖÜäöüß][^<>{}=;()&|]*?)\s*<\//g)] // lang-de-ok: umlaut detector
        .map((m) => m[1])
        .filter((txt) => /[a-zäöüß]/.test(txt)); // lang-de-ok: umlaut detector
      const labels = [...code.matchAll(/\blabel:\s*"([^"]*[a-zäöüß][^"]*)"/g)].map((m) => m[1]); // lang-de-ok: umlaut detector
      expect([...jsxText, ...labels]).toEqual([]);
    });

    it(`${rel}: no German text in the code`, () => {
      const code = stripComments(read(rel));
      const german = code
        .split("\n")
        .map((line, i) => ({ line, no: i + 1 }))
        .filter(({ line }) => /[äöüÄÖÜß]/.test(line)) // lang-de-ok: umlaut detector
        .map(({ line, no }) => `${no}: ${line.trim()}`);
      expect(german).toEqual([]);
    });
  }
});

/**
 * Concrete regression words of the ContextPanel/claudeCommands finding (Oct
 * 2026) — see the file header comment. Umlaut-free, hence a separate list
 * instead of relying on assertion 2 above.
 */
const REGRESSION_STRINGS: Record<string, string[]> = {
  "ContextPanel.tsx": [
    "Eingabe",
    "Cache gelesen",
    "Cache geschrieben",
    "Ausgabe",
    "Belegt",
    "Frei",
    "Kontext",
    "Fenster gesamt",
    "unbekannt",
    "Quelle",
    "Schliessen",
    "Statuszeile",
  ],
  "../../lib/claudeCommands.ts": [
    "Modell wechseln",
    "Verlauf löschen", // lang-de-ok: forbidden German regression string
    "Kontext komprimieren",
    "Kontext-Nutzung anzeigen",
    "Session-Status anzeigen",
    "Hilfe anzeigen",
  ],
};

describe("ContextPanel / claudeCommands — regression strings stay out", () => {
  for (const [rel, strings] of Object.entries(REGRESSION_STRINGS)) {
    it(`${rel}: none of the formerly hard-wired words is back`, () => {
      const code = stripComments(read(rel));
      const found = strings.filter((s) => code.includes(s));
      expect(found).toEqual([]);
    });
  }
});

/**
 * claudeCommands.ts — the static slash list carries an i18n key,
 * never raw text. The finding was exactly that: `description: "Modell
 * wechseln"` instead of `descriptionKey: "model"`. This assertion checks the
 * SHAPE (key present, no raw text), independent of the language —
 * an English regression ("description: 'Switch model'") fails just like
 * a German one.
 */
describe("claudeCommands — static slash list carries descriptionKey, never text", () => {
  it("every static entry has a descriptionKey and no literal description", () => {
    for (const cmd of SLASH_COMMANDS) {
      expect(cmd.descriptionKey, `${cmd.command} has no descriptionKey`).toBeTruthy();
      expect(cmd.description, `${cmd.command} must not carry a literal description`).toBeUndefined();
    }
  });
});

/**
 * `chat.error.*` — EN/DE key parity.
 *
 * The error card looks up `chat.error.<code>` and falls back to
 * `chat.error.generic`. If a key is missing in only ONE tree, the raw dot path
 * shows up in the chat in German (next-intl fallback) — that reads
 * as a broken UI, not as an English leftover.
 */
import en from "../../../messages/en.json";
import de from "../../../messages/de.json";

const ERROR_CODES = [
  "rpc_error",
  "provider_error",
  "empty_turn",
  "process_exit",
  "busy",
  "session_reset",
  "queue_full",
  "new_session_failed",
  "queue_lost",
  // S1-Rest (bauplan §7/§8): a restart during a reply, a model that does not answer.
  "turn_interrupted",
  "stop_incomplete",
  "session_held",
  "copy_incomplete",
  "model_unreachable",
  "mode_not_set",
  "provider_error_access",
  "provider_error_limit",
  "provider_error_request",
  "generic",
];

/** The words around the codes: the button, its locked state, the hint and
 *  link of `model_unreachable`, and the sentences that replace a raw detail. */
const ERROR_TEXT_KEYS = [
  "resend",
  "resent",
  "mode_not_setBody",
  "planOff",
  "planIsOff",
  "modelUnreachableHint",
  "runtimesLink",
  "turn_interruptedBody",
  "stop_incompleteBody",
  "session_heldBody",
  "copy_incompleteBody",
  "provider_error_accessBody",
  "provider_error_limitBody",
  "provider_error_requestBody",
  "keysLink",
  "ran",
  "process_exitBody",
  "process_exit_restart_failedBody",
  "resendQuoteLabel",
  "resendQuote",
  "session_resetBody",
  "session_reset_model_missingBody",
  "session_reset_transcript_missingBody",
];

function errorNs(tree: unknown): Record<string, unknown> {
  const chat = (tree as Record<string, unknown>).chat as Record<string, unknown> | undefined;
  return (chat?.error as Record<string, unknown>) ?? {};
}

describe("chat.error — EN/DE", () => {
  it("defines every code the chat daemon can emit, in both locales", () => {
    for (const code of ERROR_CODES) {
      expect(typeof errorNs(en)[code], `chat.error.${code} missing in EN`).toBe("string");
      expect(typeof errorNs(de)[code], `chat.error.${code} missing in DE`).toBe("string");
    }
  });

  it("defines the button, hint, link and sentence texts, in both locales", () => {
    for (const key of ERROR_TEXT_KEYS) {
      expect(typeof errorNs(en)[key], `chat.error.${key} missing in EN`).toBe("string");
      expect(typeof errorNs(de)[key], `chat.error.${key} missing in DE`).toBe("string");
    }
  });

  it("has an identical key set and no empty value", () => {
    expect(Object.keys(errorNs(en)).sort()).toEqual(Object.keys(errorNs(de)).sort());
    for (const [key, value] of Object.entries(errorNs(de))) {
      expect(typeof value === "string" && value.trim().length > 0, `chat.error.${key} is empty`).toBe(true);
    }
  });
});

/**
 * Diff view, panel rail, shared diff rendering — EN/DE equal.
 * A key only in EN showed the raw dot path in German.
 */
function flatten(tree: unknown, prefix = ""): Record<string, unknown> {
  if (typeof tree !== "object" || tree === null) return { [prefix]: tree };
  return Object.entries(tree as Record<string, unknown>).reduce<Record<string, unknown>>(
    (acc, [k, v]) => ({ ...acc, ...flatten(v, prefix ? `${prefix}.${k}` : k) }),
    {},
  );
}

function pick(tree: unknown, path: string): unknown {
  return path.split(".").reduce<unknown>((cur, p) => (cur as Record<string, unknown> | undefined)?.[p], tree);
}

describe("sessions.diff / sessions.panels / gitDiff — EN/DE", () => {
  for (const ns of ["sessions.diff", "sessions.panels", "gitDiff"]) {
    it(`${ns}: identical keys, no empty value`, () => {
      const enKeys = flatten(pick(en, ns));
      const deKeys = flatten(pick(de, ns));
      expect(Object.keys(enKeys).length).toBeGreaterThan(0);
      expect(Object.keys(deKeys).sort()).toEqual(Object.keys(enKeys).sort());
      for (const [k, v] of Object.entries(deKeys)) {
        expect(typeof v === "string" && v.trim().length > 0, `${ns}.${k} empty in DE`).toBe(true);
      }
    });
  }

  it("every source kind the backend sends has a label", () => {
    for (const kind of ["task", "session", "workspace"]) {
      expect(typeof pick(en, `sessions.diff.kind.${kind}`)).toBe("string");
      expect(typeof pick(de, `sessions.diff.kind.${kind}`)).toBe("string");
    }
  });
});
