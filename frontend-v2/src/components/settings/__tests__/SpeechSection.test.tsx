/**
 * Settings › Speech — status from the server, spoken language and smoothing
 * stored on this device, with the real next-intl and catalogs.
 */
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { cleanup, render, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import de from "../../../../messages/de.json";
import en from "../../../../messages/en.json";
import { SPEECH_PREFS_KEY, getSpeechPrefsSnapshot } from "@/lib/speechPrefs";

vi.unmock("next-intl");
vi.setConfig({ testTimeout: 15_000 });

const m = vi.hoisted(() => ({ status: vi.fn(), recognisers: vi.fn() }));
vi.mock("@/components/conversation/dictationPlatform", () => ({ fetchDictationStatus: m.status, fetchRecognisers: m.recognisers }));
const BOTH = { default: "local", providers: [{ name: "elevenlabs", where: "cloud", live: true }, { name: "local", where: "home", live: false }] };

const { NextIntlClientProvider } = await import("next-intl");
const { SpeechSection } = await import("../SpeechSection");
const { SECTIONS } = await import("../sections");
const { SECTION_BODIES } = await import("../sectionBodies");

function memoryStorage(): Storage {
  const data = new Map<string, string>();
  return {
    get length() { return data.size; },
    clear: () => data.clear(),
    getItem: (key: string) => (data.has(key) ? data.get(key)! : null),
    key: (i: number) => Array.from(data.keys())[i] ?? null,
    removeItem: (key: string) => { data.delete(key); },
    setItem: (key: string, value: string) => { data.set(key, String(value)); },
  } as Storage;
}

function renderSection(locale: "en" | "de") {
  const qc = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  return render(
    <NextIntlClientProvider locale={locale} messages={locale === "de" ? de : en}>
      <QueryClientProvider client={qc}>
        <SpeechSection isAdmin />
      </QueryClientProvider>
    </NextIntlClientProvider>,
  );
}

type Tree = { [k: string]: string | Tree };
function leaves(tree: Tree, prefix = ""): string[] {
  return Object.entries(tree).flatMap(([k, v]) => (typeof v === "string" ? [prefix + k] : leaves(v, `${prefix}${k}.`)));
}

beforeEach(() => {
  vi.stubGlobal("localStorage", memoryStorage());
  getSpeechPrefsSnapshot();
  m.status.mockReset();
  m.recognisers.mockReset();
  m.recognisers.mockResolvedValue(BOTH);
});

afterEach(() => {
  cleanup();
  vi.unstubAllGlobals();
});

describe("Settings › Speech", () => {
  it("German and English have the same keys", () => {
    const pick = (c: unknown) => (c as { speech: Tree }).speech;
    expect(leaves(pick(de)).sort()).toEqual(leaves(pick(en)).sort());
    expect((en as { settings: { sections: { speech: string } } }).settings.sections.speech).toBe("Dictation");
    expect((de as { settings: { sections: { speech: string } } }).settings.sections.speech).toBe("Diktieren"); // lang-de-ok
  });

  it("is an account section for everyone, with its body in the registry", () => {
    const entry = SECTIONS.find((s) => s.id === "speech");
    expect(entry).toMatchObject({ id: "speech", labelKey: "sections.speech", group: "account" });
    expect(entry?.adminOnly).toBeUndefined();
    expect(SECTION_BODIES.speech).toBe(SpeechSection);
  });

  it("shows the running state and stores language and smoothing on this device", async () => {
    m.status.mockResolvedValue({ available: true, maxSeconds: 600 });
    renderSection("en");
    expect(await screen.findByTestId("speech-state")).toHaveTextContent(en.speech.state.running);
    expect(m.status).toHaveBeenCalledTimes(1);
    const automatic = screen.getByRole("radio", { name: en.speech.language.auto });
    const german = screen.getByRole("radio", { name: en.speech.language.de });
    expect(automatic).toHaveAttribute("aria-checked", "true");
    expect(german).toHaveAttribute("aria-checked", "false");
    const smooth = screen.getByRole("switch", { name: en.speech.smooth });
    expect(smooth).toHaveAttribute("aria-checked", "true");

    await userEvent.click(german);
    expect(german).toHaveAttribute("aria-checked", "true");
    expect(getSpeechPrefsSnapshot()).toEqual({ language: "de", smooth: true, recogniser: null });
    expect(JSON.parse(localStorage.getItem(SPEECH_PREFS_KEY)!)).toEqual({ language: "de", smooth: true, recogniser: null });

    await userEvent.click(smooth);
    expect(smooth).toHaveAttribute("aria-checked", "false");
    expect(getSpeechPrefsSnapshot()).toEqual({ language: "de", smooth: false, recogniser: null });
  });

  it("says honestly that smoothing is for German only, unless German is the spoken language (automatic may hear English)", async () => {
    m.status.mockResolvedValue({ available: true, maxSeconds: 600 });
    for (const [locale, words] of [["en", en.speech.smoothGermanOnly], ["de", de.speech.smoothGermanOnly]] as const) {
      renderSection(locale);
      await screen.findByTestId("speech-state");
      expect(screen.getByText(words, { exact: false })).toBeInTheDocument();
      await userEvent.click(screen.getByRole("radio", { name: (locale === "de" ? de : en).speech.language.en }));
      expect(screen.getByText(words, { exact: false })).toBeInTheDocument();
      await userEvent.click(screen.getByRole("radio", { name: (locale === "de" ? de : en).speech.language.de }));
      expect(screen.queryByText(words, { exact: false })).toBeNull();
      await userEvent.click(screen.getByRole("radio", { name: (locale === "de" ? de : en).speech.language.auto }));
      cleanup();
    }
  });

  it("shows off when dictation is not available", async () => {
    m.status.mockResolvedValue({ available: false, maxSeconds: null });
    renderSection("en");
    expect(await screen.findByTestId("speech-state")).toHaveTextContent(en.speech.state.off);
  });

  it("shows not reachable when the status call fails", async () => {
    m.status.mockRejectedValue(new Error("API 500: down"));
    renderSection("en");
    expect(await screen.findByTestId("speech-state")).toHaveTextContent(en.speech.state.unreachable);
  });

  it("shows not reachable when the recognisers cannot be read, and asks for no status of an unknown one", async () => {
    m.recognisers.mockRejectedValue(new Error("API 500: down"));
    m.status.mockResolvedValue({ available: true, maxSeconds: 600 });
    renderSection("en");
    expect(await screen.findByTestId("speech-state")).toHaveTextContent(en.speech.state.unreachable);
    expect(m.status).not.toHaveBeenCalled();
  });

  it("speaks German only in German", async () => {
    m.status.mockResolvedValue({ available: true, maxSeconds: 600 });
    renderSection("de");
    expect(await screen.findByTestId("speech-state")).toHaveTextContent(de.speech.state.running);
    expect(screen.getByRole("heading", { name: de.speech.title })).toBeInTheDocument();
    expect(screen.getByRole("radio", { name: de.speech.language.auto })).toBeInTheDocument();
    expect(screen.getByRole("radio", { name: de.speech.language.de })).toBeInTheDocument();
    expect(screen.getByRole("radio", { name: de.speech.language.en })).toBeInTheDocument();
    expect(screen.getByRole("switch", { name: de.speech.smooth })).toBeInTheDocument();
    expect(screen.getByText(de.speech.smoothHint, { exact: false })).toBeInTheDocument();
    expect(screen.getByText(de.speech.lead)).toBeInTheDocument();
    expect(screen.queryByText(en.speech.title)).toBeNull();
    expect(screen.queryByRole("radio", { name: en.speech.language.de })).toBeNull();
  });

  it("arrow keys move through the languages and Space toggles smoothing", async () => {
    m.status.mockResolvedValue({ available: true, maxSeconds: 600 });
    renderSection("en");
    await screen.findByTestId("speech-state");
    await screen.findByRole("radio", { name: (n: string) => n.startsWith(en.speech.recogniser.local.title) });
    await userEvent.tab();
    expect(screen.getByRole("radio", { name: (n: string) => n.startsWith(en.speech.recogniser.local.title) })).toHaveFocus();
    await userEvent.tab();
    expect(screen.getByRole("radio", { name: en.speech.language.auto })).toHaveFocus();
    await userEvent.keyboard("{ArrowDown}");
    await waitFor(() =>
      expect(screen.getByRole("radio", { name: en.speech.language.de })).toHaveAttribute("aria-checked", "true"),
    );
    await userEvent.tab();
    expect(screen.getByRole("switch", { name: en.speech.smooth })).toHaveFocus();
    await userEvent.keyboard(" ");
    expect(screen.getByRole("switch", { name: en.speech.smooth })).toHaveAttribute("aria-checked", "false");
  });

  it("offers both recognisers, says honestly where the sound goes, and starts at the server's default", async () => {
    m.status.mockResolvedValue({ available: true, maxSeconds: 600, live: false, where: "home" });
    renderSection("de");
    const home = await screen.findByRole("radio", { name: (n: string) => n.startsWith(de.speech.recogniser.local.title) });
    const cloud = screen.getByRole("radio", { name: (n: string) => n.startsWith(de.speech.recogniser.elevenlabs.title) });
    expect(de.speech.recogniser.local.title).toBe("Bei dir zu Hause"); // lang-de-ok
    expect(de.speech.recogniser.elevenlabs.title).toBe("ElevenLabs (Cloud)");
    expect(home).toHaveAttribute("aria-checked", "true");
    expect(cloud).toHaveAttribute("aria-checked", "false");
    expect(screen.getByText(de.speech.recogniser.elevenlabs.hint)).toBeInTheDocument();
    expect(de.speech.recogniser.elevenlabs.hint).toContain("ElevenLabs");
    expect(m.status).toHaveBeenLastCalledWith(expect.anything(), "local");
  });

  it("choosing ElevenLabs is stored on this device and its own status is shown", async () => {
    m.status.mockImplementation(async (_s: AbortSignal, provider: string) =>
      provider === "elevenlabs" ? { available: false, maxSeconds: 600, live: true, where: "cloud", reason: "key_missing" } : { available: true, maxSeconds: 600 },
    );
    renderSection("en");
    await userEvent.click(await screen.findByRole("radio", { name: (n: string) => n.startsWith(en.speech.recogniser.elevenlabs.title) }));
    expect(getSpeechPrefsSnapshot().recogniser).toBe("elevenlabs");
    await waitFor(() => expect(m.status).toHaveBeenLastCalledWith(expect.anything(), "elevenlabs"));
    expect(await screen.findByText(en.speech.reason.key_missing)).toBeInTheDocument();
    expect(screen.getByTestId("speech-state")).toHaveTextContent(en.speech.state.off);
    await userEvent.click(screen.getByRole("radio", { name: (n: string) => n.startsWith(en.speech.recogniser.local.title) }));
    expect(getSpeechPrefsSnapshot().recogniser).toBe("local");
  });

  it("the lead does not promise that nothing leaves the house", () => {
    for (const c of [de, en]) expect(c.speech.lead).not.toMatch(/Internet|internet/);
  });
});
