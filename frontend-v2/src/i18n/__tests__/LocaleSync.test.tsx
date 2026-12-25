/** The saved language arrives after the page was drawn: the page is drawn
 *  again in place (router.refresh), never loaded a second time — a reload
 *  mounted the whole app twice at the start (Chats -> nothing -> Chats). */
import { describe, expect, it, vi, beforeEach, afterEach } from "vitest";
import { render, waitFor } from "@testing-library/react";

const refresh = vi.fn();
vi.mock("next/navigation", () => ({ useRouter: () => ({ refresh }), useParams: () => ({}) }));
const sync = vi.fn();
vi.mock("@/lib/locale", async (orig) => ({ ...(await orig<typeof import("@/lib/locale")>()), syncLocaleOnLoad: (...a: unknown[]) => sync(...a) }));
vi.mock("@/lib/api", () => ({ setSessionExpiredText: vi.fn() }));
// The language the root layout drew the page in (test-setup fixes it to "en").
let drawn = "en";
vi.mock("next-intl", () => ({ useLocale: () => drawn, useTranslations: () => (k: string) => k }));

import { LocaleSync } from "../LocaleSync";
import { LOCALE_INIT_SCRIPT, LOCALE_PENDING_ATTR, LOCALE_PENDING_MS } from "@/lib/localeScript";

const html = () => document.documentElement;
const tree = (locale: string) => {
  drawn = locale;
  return <LocaleSync key="one" />;
};

describe("LocaleSync", () => {
  beforeEach(() => {
    refresh.mockReset();
    sync.mockReset();
    html().setAttribute(LOCALE_PENDING_ATTR, "");
    html().style.visibility = "hidden";
  });

  it("switches the language by drawing the page again, not by loading it again", async () => {
    sync.mockImplementation(async (switchTo: (l: string) => void) => switchTo("de"));
    render(tree("en"));
    await waitFor(() => expect(refresh).toHaveBeenCalledTimes(1));
  });

  it("keeps the page hidden until the new language is drawn, then shows it", async () => {
    sync.mockImplementation(async (switchTo: (l: string) => void) => switchTo("de"));
    const { rerender } = render(tree("en"));
    await waitFor(() => expect(refresh).toHaveBeenCalled());
    expect(html().style.visibility).toBe("hidden");
    rerender(tree("de")); // what the refreshed root layout hands down
    await waitFor(() => expect(html().style.visibility).toBe(""));
    expect(html().hasAttribute(LOCALE_PENDING_ATTR)).toBe(false);
  });

  describe("the page never stays hidden (head script failsafe)", () => {
    beforeEach(() => {
      vi.useFakeTimers();
      vi.stubGlobal("localStorage", { getItem: (k: string) => (k === "mc_auth_token" ? "t" : null), setItem() {}, removeItem() {} });
      vi.stubGlobal("sessionStorage", { getItem: () => null, setItem() {}, removeItem() {} });
      document.cookie = "NEXT_LOCALE=; path=/; max-age=0";
      html().removeAttribute(LOCALE_PENDING_ATTR);
      html().style.visibility = "";
      new Function("location", LOCALE_INIT_SCRIPT)({ reload: vi.fn() }); // hides the page, arms the timer
    });
    afterEach(() => {
      vi.useRealTimers();
      vi.unstubAllGlobals();
    });

    it("shows the page when the refresh never changes the language", async () => {
      sync.mockImplementation(async (switchTo: (l: string) => void) => switchTo("de"));
      render(tree("en")); // refresh is a no-op: the provider locale stays "en"
      expect(html().style.visibility).toBe("hidden");
      vi.advanceTimersByTime(LOCALE_PENDING_MS - 1);
      expect(html().style.visibility).toBe("hidden");
      vi.advanceTimersByTime(2);
      expect(html().style.visibility).toBe("");
      expect(html().hasAttribute(LOCALE_PENDING_ATTR)).toBe(false);
    });

    it("shows the page when the lookup never answers (network gone)", () => {
      sync.mockImplementation(() => new Promise<void>(() => {}));
      render(tree("en"));
      vi.advanceTimersByTime(LOCALE_PENDING_MS + 1);
      expect(html().style.visibility).toBe("");
    });
  });
});
