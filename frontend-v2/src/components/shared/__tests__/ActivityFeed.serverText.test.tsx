/**
 * The dependency-zombie activity event used to carry a German title and no
 * code (PR #1140 review), so the English feed showed German. It now carries
 * `dependency_zombie_event`; the feed renders it in the viewer's language,
 * the status from the catalog. Renders with the REAL next-intl provider.
 */
import { describe, it, expect, vi } from "vitest";
import { render } from "@testing-library/react";
import en from "../../../../messages/en.json";
import de from "../../../../messages/de.json";

vi.mock("next-intl", async () => vi.importActual("next-intl"));

const { NextIntlClientProvider } = await vi.importActual<typeof import("next-intl")>("next-intl");
const { ActivityFeed } = await import("../ActivityFeed");

const FALLBACK = "Dependency stuck: 'Fix login' waits on 'Schema' (failed)";

function event(status: string) {
  return {
    id: "e1",
    title: FALLBACK,
    event_type: "task.dependency_zombie",
    severity: "warning",
    created_at: new Date().toISOString(),
    detail: { i18n: { code: "dependency_zombie_event", params: { task: "Fix login", dep: "Schema", status } } },
  };
}

describe("dependency zombie event in the activity feed", () => {
  it.each([
    ["en", "failed", "Dependency stuck: “Fix login” waits on “Schema” (failed)"],
    ["de", "failed", "Abhängigkeit hängt: „Fix login“ wartet auf „Schema“ (fehlgeschlagen)"], // lang-de-ok: German UI text from de.json
    ["de", "blocked", "Abhängigkeit hängt: „Fix login“ wartet auf „Schema“ (blockiert)"], // lang-de-ok: German UI text from de.json
  ] as const)("%s renders status %s in one language", (locale, status, expected) => {
    const { container } = render(
      <NextIntlClientProvider locale={locale} messages={locale === "de" ? de : en} timeZone="UTC">
        <ActivityFeed events={[event(status)] as never} />
      </NextIntlClientProvider>,
    );
    expect(container.textContent).toContain(expected);
    if (locale === "de") expect(container.textContent).not.toContain(FALLBACK);
  });
});
