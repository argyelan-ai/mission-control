/**
 * PR #1140 review BLOCKING: in notice-only mode an `operator.notice` row is
 * the only visible form of a dependency_zombie / lead_escalation. Its detail
 * used to be the backend's detail dict as text — English title and body plus
 * the raw `i18n` dict, also in the German view. The row now says the notice
 * in the viewer's language: the title is the catalog label, the detail the
 * catalog words of the body code (`detail.body_i18n`); the English body is
 * only the fallback for rows written before the code existed. Renders with
 * the REAL next-intl provider (the global test mock only knows English).
 */
import { describe, it, expect, vi } from "vitest";
import { render } from "@testing-library/react";
import type { TaskTimelineEntry } from "@/lib/types";
import en from "../../../../messages/en.json";
import de from "../../../../messages/de.json";

vi.mock("next-intl", async () => vi.importActual("next-intl"));

const { NextIntlClientProvider } = await vi.importActual<typeof import("next-intl")>("next-intl");
const { TaskTimeline } = await import("../TaskTimeline");
const { CODED_PARAMS } = await import("@/lib/serverText");

type Locale = "en" | "de";
const CATALOG = { en, de } as const;
const ENGLISH_BODY = "Task 'A' waits on 'B', which is in status 'blocked'. Resolve it by hand.";
const ENGLISH_TITLE = "Dependency stuck: 'A' waits on 'B'";
const BODY_PARAMS = { task: "A", dep: "B", status: "blocked" };

function words(locale: Locale, code: string, params: Record<string, string | number>): string {
  const raw = (CATALOG[locale].serverText as Record<string, string>)[code];
  const coded = CODED_PARAMS[code] ?? {};
  const at = (path: string) =>
    path.split(".").reduce<unknown>((o, k) => (o as Record<string, unknown>)[k], CATALOG[locale]) as string;
  return Object.entries(params).reduce(
    (s, [k, v]) => s.split(`{${k}}`).join(coded[k] ? at(`${coded[k]}.${v}`) : String(v)),
    raw,
  );
}

function notice(detail: Record<string, unknown>): TaskTimelineEntry {
  return {
    ts: "2026-12-12T10:00:00Z",
    source: "activity_event",
    kind: "system",
    title: ENGLISH_TITLE,
    detail: ENGLISH_BODY,
    actor: null,
    meta: { event_type: "operator.notice", severity: "warning", detail },
  };
}

const CODED = {
  action_type: "dependency_zombie",
  title: ENGLISH_TITLE,
  body: ENGLISH_BODY,
  i18n: { code: "notice_dependency_zombie", params: { task: "A", dep: "B" } },
  body_i18n: { code: "approval_dependency_zombie", params: BODY_PARAMS },
};

function renderIn(locale: Locale, entries: TaskTimelineEntry[]) {
  return render(
    <NextIntlClientProvider locale={locale} messages={CATALOG[locale]} timeZone="UTC">
      <TaskTimeline entries={entries} isLoading={false} />
    </NextIntlClientProvider>,
  );
}

describe("operator.notice rows speak the UI language", () => {
  for (const locale of ["de", "en"] as const) {
    it(`${locale}: the notice reads in ${locale}, never as English prose or a raw dict`, () => {
      const { container } = renderIn(locale, [notice(CODED)]);
      const text = container.textContent ?? "";
      expect(text).toContain(CATALOG[locale].tasks.detail.event.operator_notice);
      expect(text).toContain(words(locale, "approval_dependency_zombie", BODY_PARAMS));
      expect(text).not.toContain(ENGLISH_BODY);
      expect(text).not.toContain(ENGLISH_TITLE);
      expect(text).not.toMatch(/i18n|body_i18n|action_type|\{'code'/);
    });
  }

  it("the label exists in both languages and differs", () => {
    expect(en.tasks.detail.event.operator_notice).toBeTruthy();
    expect(de.tasks.detail.event.operator_notice).toBeTruthy();
    expect(de.tasks.detail.event.operator_notice).not.toBe(en.tasks.detail.event.operator_notice);
  });

  it("an old row without a body code keeps the backend body as the fallback", () => {
    const { container } = renderIn("de", [notice({ action_type: "dependency_zombie", body: ENGLISH_BODY })]);
    expect(container.textContent).toContain(ENGLISH_BODY);
  });

  it("an unknown body code falls back to the backend body", () => {
    const { container } = renderIn("de", [
      notice({ ...CODED, body_i18n: { code: "no_such_code", params: {} } }),
    ]);
    expect(container.textContent).toContain(ENGLISH_BODY);
  });
});

describe("a coded activity row without an event label", () => {
  it("takes its title from the code, not the English backend title", () => {
    const entry: TaskTimelineEntry = {
      ts: "2026-12-12T10:00:00Z",
      source: "activity_event",
      kind: "promote",
      title: "Task 'A' waits for a manual promote: policy",
      detail: null,
      actor: null,
      meta: {
        event_type: "task.some_unlabelled_event",
        detail: { i18n: { code: "promote_manual_wait", params: { task: "A" } } },
      },
    };
    const { container } = renderIn("de", [entry]);
    expect(container.textContent).toContain(words("de", "promote_manual_wait", { task: "A" }));
    expect(container.textContent).not.toContain(entry.title);
  });

  // A dispatch escalation notice carries its reason as a code (PR #1140
  // review: the free-text reason put German into EN and English into DE).
  it.each([
    ["en", "no_ack", "(no confirmation after delivery)", /nie zugestellt|keine Bestätigung/], // lang-de-ok: German words that must not show in EN
    ["en", "never_delivered", "(the task was never delivered)", /nie zugestellt|keine Bestätigung/], // lang-de-ok: German words that must not show in EN
    ["de", "no_ack", "(keine Bestätigung nach der Zustellung)", /no ACK|never delivered|has not responded/], // lang-de-ok: German UI text from de.json
    ["de", "never_delivered", "(die Aufgabe wurde nie zugestellt)", /no ACK|never delivered|has not responded/], // lang-de-ok: German UI text from de.json
  ] as const)("%s: the dispatch escalation notice renders reason %s in one language", (locale, reason, expected, foreign) => {
    const params = { task: "Fix login", agent: "Worker", minutes: 20, reason };
    const entry = notice({
      action_type: "dispatch_escalation",
      title: "Dispatch escalation: 'Fix login' - Worker is not responding",
      body: "'Fix login' - Worker has not responded for 20 min (no ACK after dispatch). Assign the task by hand or dispatch it again.",
      i18n: { code: "dispatch_escalation", params: { task: "Fix login", agent: "Worker" } },
      body_i18n: { code: "dispatch_escalation_body", params },
    });
    const { container } = renderIn(locale, [entry]);
    const text = container.textContent ?? "";
    expect(text).toContain(expected);
    expect(text).toContain(words(locale, "dispatch_escalation_body", params));
    expect(text).not.toMatch(foreign);
  });
});
