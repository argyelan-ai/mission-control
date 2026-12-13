/**
 * A refused request (HTTP 403) reaches the operator as a sentence in the UI
 * language, never as the raw "API 403: {"detail": "..."}" line with the
 * backend's English detail. Most error toasts pass `err.message` through
 * (alone or behind a translated prefix such as "Update failed: {message}"),
 * so the toast layer words it. Real next-intl provider, both catalogs.
 */
import React from "react";
import { describe, it, expect, beforeEach, vi } from "vitest";
import { act, render } from "@testing-library/react";
import en from "../../../../messages/en.json";
import de from "../../../../messages/de.json";

vi.mock("next-intl", async () => vi.importActual("next-intl"));
vi.mock("framer-motion", () => ({
  motion: new Proxy(
    {},
    {
      get:
        (_target, tag: string) =>
        ({ children, layout: _l, initial: _i, animate: _a, exit: _e, transition: _t, ...rest }: Record<string, unknown>) =>
          React.createElement(tag, rest, children as React.ReactNode),
    },
  ),
  AnimatePresence: ({ children }: { children?: React.ReactNode }) => <>{children}</>,
}));

const { NextIntlClientProvider } = await vi.importActual<typeof import("next-intl")>("next-intl");
const { default: ToastRenderer } = await import("../ToastRenderer");
const { notify } = await import("@/lib/notify");
const { useNotificationStore } = await import("@/lib/store");

const CATALOG = { en, de } as const;
const RAW = 'API 403: {"detail":"Requires admin role or higher"}';

function toastText(locale: "en" | "de", message: string): string {
  const { container } = render(
    <NextIntlClientProvider locale={locale} messages={CATALOG[locale]} timeZone="UTC">
      <ToastRenderer />
    </NextIntlClientProvider>,
  );
  act(() => notify.error(message));
  return container.textContent ?? "";
}

beforeEach(() => useNotificationStore.getState().clearNotifications());

describe("a 403 in a toast speaks the UI language", () => {
  it.each([
    ["en", "You do not have the rights for this action."],
    ["de", "Für diese Aktion fehlen dir die Rechte."], // lang-de-ok: German UI text from de.json
  ] as const)("in %s the raw 403 line becomes the catalog sentence", (locale, expected) => {
    const text = toastText(locale, RAW);
    expect(text).toContain(expected);
    expect(text).not.toContain("API 403");
    expect(text).not.toContain("Requires admin");
  });

  it("a translated prefix stays, only the raw 403 part is replaced", () => {
    const text = toastText("de", `Update fehlgeschlagen: ${RAW}`); // lang-de-ok: German UI text from de.json
    expect(text).toContain("Update fehlgeschlagen: Für diese Aktion fehlen dir die Rechte."); // lang-de-ok: German UI text from de.json
  });

  it("other errors are left as they are", () => {
    const text = toastText("de", 'API 500: {"detail":"boom"}');
    expect(text).toContain('API 500: {"detail":"boom"}');
  });
});
