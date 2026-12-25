import { describe, expect, it, vi, afterEach } from "vitest";
import { render } from "@testing-library/react";
import en from "../../../messages/en.json";
import de from "../../../messages/de.json";
import { SessionExpiredError, request, requestText, setSessionExpiredText } from "@/lib/api";
import { LocaleSync } from "@/i18n/LocaleSync";

vi.mock("@/lib/locale", () => ({ syncLocaleOnLoad: vi.fn(), reveal: vi.fn() }));
vi.mock("next/navigation", () => ({ useRouter: () => ({ refresh: vi.fn() }) }));

// A 401 sends the browser to /login and throws. Whatever catch block caught
// it shows err.message — it used to be hardcoded German ("Session
// abgelaufen") and showed up in the English UI too.
describe("session-expired error speaks the UI language", () => {
  const realFetch = global.fetch;

  function mock401() {
    global.fetch = vi.fn().mockResolvedValue({
      ok: false,
      status: 401,
      text: async () => "",
    } as unknown as Response);
  }

  afterEach(() => {
    global.fetch = realFetch;
    setSessionExpiredText(en.common.sessionExpired);
  });

  it("throws a SessionExpiredError", async () => {
    mock401();
    const err = await request("/api/v1/x").catch((e: unknown) => e);
    expect(err).toBeInstanceOf(SessionExpiredError);
    expect((err as Error).message).toBe("Session expired");
  });

  it("uses the text registered for the active language", async () => {
    setSessionExpiredText(de.common.sessionExpired);
    mock401();
    await expect(requestText("/api/v1/x")).rejects.toThrow(de.common.sessionExpired);
    expect(de.common.sessionExpired).not.toBe(en.common.sessionExpired);
  });

  it("LocaleSync registers the translated text", async () => {
    setSessionExpiredText("stale");
    render(<LocaleSync />);
    mock401();
    await expect(request("/api/v1/x")).rejects.toThrow(en.common.sessionExpired);
  });
});
