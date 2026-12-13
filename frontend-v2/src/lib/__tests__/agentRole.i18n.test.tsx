/**
 * Agent role codes render through the catalogs (`agentRole.<code>`), never
 * raw: a German screen must not read "(researcher)". Free text that is no
 * known code stays as written. Real next-intl provider (the global test mock
 * only knows the English catalog).
 */
import { describe, it, expect, vi } from "vitest";
import { renderHook } from "@testing-library/react";
import en from "../../../messages/en.json";
import de from "../../../messages/de.json";

vi.mock("next-intl", async () => vi.importActual("next-intl"));
const { NextIntlClientProvider } = await vi.importActual<typeof import("next-intl")>("next-intl");
const { useAgentRoleLabel } = await import("../agentRole");

const CATALOG = { en, de } as const;

function labelIn(locale: "en" | "de") {
  const wrapper = ({ children }: { children: React.ReactNode }) => (
    <NextIntlClientProvider locale={locale} messages={CATALOG[locale]} timeZone="UTC">
      {children}
    </NextIntlClientProvider>
  );
  return renderHook(() => useAgentRoleLabel(), { wrapper }).result.current;
}

describe("useAgentRoleLabel", () => {
  it.each([
    ["en", "researcher", "Researcher"],
    ["de", "researcher", "Recherche"], // lang-de-ok: German UI text from de.json
    ["en", "developer", "Developer"],
    ["de", "developer", "Entwicklung"], // lang-de-ok: German UI text from de.json
    ["de", "lead", "Leitung"], // lang-de-ok: German UI text from de.json
    ["de", " Reviewer ", "Prüfung"], // lang-de-ok: German UI text from de.json
  ] as const)("in %s the code %j reads %j", (locale, code, expected) => {
    expect(labelIn(locale)(code)).toBe(expected);
  });

  it("free text that is no role code stays as written", () => {
    expect(labelIn("de")("Web scout")).toBe("Web scout");
  });

  it("no role is an empty string", () => {
    expect(labelIn("de")(null)).toBe("");
    expect(labelIn("en")(undefined)).toBe("");
  });

  it("every role has a German word that is not the English one", () => {
    const e = en.agentRole as Record<string, string>;
    const d = de.agentRole as Record<string, string>;
    expect(Object.keys(d).sort()).toEqual(Object.keys(e).sort());
    expect(Object.keys(e).filter((k) => d[k] === e[k])).toEqual([]);
  });
});
