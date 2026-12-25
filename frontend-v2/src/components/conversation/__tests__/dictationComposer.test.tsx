/**
 * The microphone in the real message field: where it stands, what the field
 * does while it records, and that nothing is ever sent by it. The browser and
 * the speech service are played by a fake platform.
 */
import { act, cleanup, fireEvent, render, screen } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import en from "../../../../messages/en.json";
import de from "../../../../messages/de.json";
import { FakeServer, stamp } from "@/lib/chatCore/__tests__/fakeServer";
import { Unreachable, type Transport } from "@/lib/chatCore/transport";
import { SPEECH_PREFS_KEY } from "@/lib/speechPrefs";
import type { Platform } from "../useDictation";

vi.unmock("next-intl");
const { NextIntlClientProvider } = await vi.importActual<typeof import("next-intl")>("next-intl");

const rig = vi.hoisted(() => ({ platform: null as unknown as Platform, released: 0 }));
vi.mock("../dictationPlatform", () => ({ browserPlatform: new Proxy({}, { get: (_t, k) => (rig.platform as never)[k] }) }));

let server: FakeServer;
let transport: Transport;
vi.mock("@/lib/chatCore/transport", async (real) => ({ ...(await real<object>()), httpTransport: () => transport }));
const { ConversationView } = await import("../ConversationView");

const mic = () => ({ start() {}, stop: async () => new Blob([new Uint8Array(4)]), level: () => 0.4, release: () => void (rig.released += 1), onEnded() {} });
const platform = (over: Partial<Platform> = {}): Platform => ({
  secure: () => true,
  canRecord: () => true,
  status: async () => ({ available: true, maxSeconds: 600 }),
  open: async () => mic(),
  transcribe: async () => ({ text: "hallo welt" }),
  cleanup: async (t) => ({ text: t[0].toUpperCase() + t.slice(1) + ".", status: "cleaned", reason: null }),
  onHidden: () => () => {},
  now: () => Date.now(),
  ...over,
});

beforeEach(() => {
  vi.useFakeTimers({ now: Date.parse(stamp(60)) });
  vi.stubGlobal("ResizeObserver", class { observe() {} disconnect() {} });
  window.localStorage.clear();
  rig.released = 0;
  rig.platform = platform();
  server = new FakeServer();
  server.tellsState = true;
  transport = server.transport();
});
afterEach(() => {
  cleanup();
  vi.useRealTimers();
  vi.unstubAllGlobals();
});

const tick = (ms = 30) => act(() => vi.advanceTimersByTimeAsync(ms));
const show = async (locale: "en" | "de" = "en") => {
  render(<NextIntlClientProvider locale={locale} messages={locale === "de" ? de : en} timeZone="UTC"><ConversationView chatId="c" /></NextIntlClientProvider>);
  await tick();
};
const field = () => screen.getByRole("textbox") as HTMLTextAreaElement;
const type = (value: string) => fireEvent.change(field(), { target: { value } });
const press = async (name: string) => {
  fireEvent.click(screen.getByRole("button", { name }));
  await tick();
};
const d = en.conversation.dictation;

describe("the microphone in the field", () => {
  it("stands left of the send button, with its name in both languages", async () => {
    await show();
    const mic = screen.getByRole("button", { name: d.mic });
    const send = screen.getByRole("button", { name: en.conversation.composer.send });
    expect(mic.compareDocumentPosition(send) & Node.DOCUMENT_POSITION_FOLLOWING).toBeTruthy();
    cleanup();
    await show("de");
    expect(screen.getByRole("button", { name: de.conversation.dictation.mic })).toBeInTheDocument();
  });

  it("is there while an answer runs", async () => {
    server.tellsState = true;
    await show();
    expect(screen.getByRole("button", { name: d.mic })).toBeInTheDocument();
  });

  it("records: words for the buttons, and Enter sends nothing while it records or writes", async () => {
    const send = vi.fn(async () => ({ delivery: null, duplicate: false }));
    transport = server.transport({ send });
    const wait: { resolve: (v: { text: string }) => void } = { resolve: () => {} };
    rig.platform = platform({ transcribe: () => new Promise((r) => (wait.resolve = r)) });
    await show();
    type("Erst das"); // lang-de-ok
    await press(d.mic);
    expect(screen.getByRole("button", { name: d.done })).toBeInTheDocument();
    expect(screen.getByRole("button", { name: d.discard })).toBeInTheDocument();
    fireEvent.keyDown(field(), { key: "Enter" });
    await tick();
    expect(send).not.toHaveBeenCalled();

    await press(d.done);
    expect(screen.getAllByText(d.writing).length).toBeGreaterThan(0);
    fireEvent.keyDown(field(), { key: "Enter" });
    await tick();
    expect(send).not.toHaveBeenCalled();

    await act(async () => wait.resolve({ text: "und das" })); // lang-de-ok
    await tick();
    expect(field().value).toContain("Erst das"); // lang-de-ok
    expect(field().value).toContain("Und das."); // lang-de-ok
    expect(send).not.toHaveBeenCalled();
    expect(rig.released).toBe(1);
  });

  it("offers the original after smoothing, and the offer is gone after typing", async () => {
    await show();
    await press(d.mic);
    await press(d.done);
    expect(field().value).toBe("Hallo welt.");
    expect(screen.getByText(d.smoothed)).toBeInTheDocument();
    await press(d.showOriginal);
    expect(field().value).toBe("hallo welt");
    expect(screen.getByText(d.original)).toBeInTheDocument();
    type("hallo welt!");
    await tick();
    expect(screen.queryByText(d.original)).toBeNull();
    expect(screen.queryByRole("button", { name: d.useSmoothed })).toBeNull();
  });

  it("a failed call keeps the recording with Try again and Discard", async () => {
    let fails = true;
    rig.platform = platform({ transcribe: async () => { if (fails) throw new Unreachable("HTTP 502", {}, { reason: "transcription_failed" }); return { text: "nochmal" }; } });
    await show();
    await press(d.mic);
    await press(d.done);
    expect(screen.getByText(d.failed)).toBeInTheDocument();
    expect(screen.getByRole("button", { name: d.discard })).toBeInTheDocument();
    expect(field().value).toBe("");
    fails = false;
    await press(d.retry);
    expect(field().value).toBe("Nochmal.");
  });

  it("service off and a refused microphone each say their line in German too", async () => {
    rig.platform = platform({ status: async () => ({ available: false, maxSeconds: null }) });
    await show("de");
    await press(de.conversation.dictation.mic);
    expect(screen.getByText(de.conversation.dictation.off)).toBeInTheDocument();
    expect(screen.getByRole("button", { name: de.conversation.dictation.micOff })).toHaveAttribute("aria-disabled", "true");
    cleanup();
    rig.platform = platform({ open: async () => Promise.reject(Object.assign(new Error("x"), { name: "NotAllowedError" })) });
    await show();
    await press(d.mic);
    expect(screen.getByText(d.denied)).toBeInTheDocument();
    expect(screen.getByRole("button", { name: d.micBlocked })).toBeInTheDocument();
  });

  it("discard frees the microphone and Escape discards before anything is stopped", async () => {
    await show();
    await press(d.mic);
    fireEvent.keyDown(window, { key: "Escape" });
    await tick();
    expect(screen.queryByRole("button", { name: d.done })).toBeNull();
    expect(rig.released).toBe(1);
  });

  it("passes the chosen spoken language and leaves automatic open", async () => {
    const transcribe = vi.fn(
      async (
        _rec: Parameters<Platform["transcribe"]>[0],
        _opts: Parameters<Platform["transcribe"]>[1],
      ) => ({ text: "hallo welt" }),
    );
    rig.platform = platform({ transcribe });
    await show();
    await press(d.mic);
    await press(d.done);
    expect(transcribe.mock.calls[0][1]).toMatchObject({ language: null });
    cleanup();
    window.localStorage.setItem(SPEECH_PREFS_KEY, JSON.stringify({ language: "de", smooth: true }));
    await show();
    await press(d.mic);
    await press(d.done);
    expect(transcribe.mock.calls[1][1]).toMatchObject({ language: "de" });
  });

  it("smooth off: no clean-up request and no line", async () => {
    window.localStorage.setItem(SPEECH_PREFS_KEY, JSON.stringify({ language: "auto", smooth: false }));
    const cleanup = vi.fn();
    rig.platform = platform({ cleanup });
    await show();
    await press(d.mic);
    await press(d.done);
    expect(cleanup).not.toHaveBeenCalled();
    expect(field().value).toBe("hallo welt");
    expect(screen.queryByText(d.smoothed)).toBeNull();
  });

  it("every word of it exists in both languages", () => {
    expect(Object.keys(de.conversation.dictation).sort()).toEqual(Object.keys(en.conversation.dictation).sort());
  });
});
