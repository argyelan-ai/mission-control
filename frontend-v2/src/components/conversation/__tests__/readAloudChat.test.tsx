/**
 * The speaker under a finished answer, in the real conversation view: where it
 * stands, what it sends, what it shows, and what stops it. The sound and the
 * server are a fake `SpeechPlatform` put in the place of the browser's.
 */
import { act, cleanup, fireEvent, render, renderHook, screen, within } from "@testing-library/react";
import { useState } from "react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import en from "../../../../messages/en.json";
import de from "../../../../messages/de.json";
import { FakeServer, answer, said, stamp, turn } from "@/lib/chatCore/__tests__/fakeServer";
import type { Transport } from "@/lib/chatCore/transport";
import { Unreachable } from "@/lib/chatCore/transport";
import type { SpeechPlatform } from "../readAloud";

let server: FakeServer;
let transport: Transport;
vi.mock("@/lib/chatCore/transport", async (real) => ({ ...(await real<object>()), httpTransport: () => transport }));

const fake = vi.hoisted(() => {
  const state = { players: [] as unknown[], speaks: [] as { text: string; language: string; resolve: (b: Blob) => void; reject: (e: unknown) => void }[] };
  return state;
});
vi.mock("../readAloudPlatform", () => ({
  browserSpeech: {
    unlock: () => {
      const p = {
        stops: 0,
        end: null as null | ((v: "ended" | "interrupted") => void),
        play() {
          return new Promise<"ended" | "interrupted">((r) => (this.end = r));
        },
        stop() {
          this.stops += 1;
        },
        time: () => ({ current: 12, duration: 31 }),
        release() {},
      };
      fake.players.push(p);
      return p;
    },
    speak: (text: string, o: { language: string }) => new Promise<Blob>((resolve, reject) => fake.speaks.push({ text, language: o.language, resolve, reject })),
  } satisfies SpeechPlatform,
}));

vi.unmock("next-intl");
const { NextIntlClientProvider } = await import("next-intl");
const { ConversationView } = await import("../ConversationView");
const { useReadAloud, stopSpeaking } = await import("../readAloud");
const { ReadAloudButton } = await import("../ReadAloudButton");
const { useDictation } = await import("../useDictation");
const { browserSpeech } = await import("../readAloudPlatform");

beforeEach(() => {
  vi.useFakeTimers({ now: Date.parse(stamp(60)) });
  vi.stubGlobal("ResizeObserver", class { observe() {} disconnect() {} });
  window.localStorage.clear();
  server = new FakeServer();
  server.tellsState = true;
  transport = server.transport();
  fake.players.length = 0;
  fake.speaks.length = 0;
});
afterEach(() => {
  stopSpeaking();
  cleanup();
  vi.useRealTimers();
  vi.unstubAllGlobals();
});

const tick = (ms = 30) => act(() => vi.advanceTimersByTimeAsync(ms));
const view = (locale: "en" | "de", chatId: string) => (
  <NextIntlClientProvider locale={locale} messages={locale === "de" ? de : en} timeZone="UTC">
    <ConversationView chatId={chatId} />
  </NextIntlClientProvider>
);
const show = async (locale: "en" | "de" = "en", chatId = "c") => {
  const r = render(view(locale, chatId));
  await tick();
  return r;
};
const finished = () => {
  server.write("m", said("go", "x"));
  server.write("t", turn("ended", { message: "x" }), { turn: "T" });
  server.write("a1", answer("First **bold**\n\n```sh\nnpm test\n```"), { turn: "T" });
  server.write("a2", answer("Second"), { turn: "T" });
};
const row = () => within(document.querySelector<HTMLElement>("section[data-turn]")!).getByTestId("message-actions");
const speaker = (name: string) => within(row()).getByRole("button", { name });
const pressed = async (name: string) => {
  await act(async () => {
    fireEvent.click(speaker(name));
    await Promise.resolve();
  });
  await tick();
};
const audio = () => new Blob([new Uint8Array(4)], { type: "audio/wav" });

describe("where the speaker stands", () => {
  it("beside copy under a finished answer", async () => {
    finished();
    await show();
    const names = within(row()).getAllByRole("button").map((b) => b.getAttribute("aria-label"));
    expect(names.slice(0, 2)).toEqual([en.conversation.actions.copy, en.conversation.actions.read]);
  });

  it("not while the turn still runs, not under the operator's own message", async () => {
    server.write("m", said("go", "x"));
    server.write("t", turn("running", { message: "x" }), { turn: "T" });
    server.write("a", answer("Still writing"), { turn: "T" });
    await show();
    expect(screen.queryByRole("button", { name: en.conversation.actions.read })).toBeNull();
    cleanup();
    const s = new FakeServer();
    s.tellsState = true;
    transport = s.transport();
    s.write("m", said("only me", "x"));
    await show();
    expect(screen.queryByRole("button", { name: en.conversation.actions.read })).toBeNull();
  });

  it("asks and plays nothing until it is tapped", async () => {
    finished();
    await show();
    await tick(60_000);
    expect(fake.speaks).toEqual([]);
    expect(fake.players).toEqual([]);
  });
});

describe("reading one answer", () => {
  it("sends the whole answer as written with the language of the page, shows the stop and the progress", async () => {
    finished();
    await show("de");
    await pressed(de.conversation.actions.read);
    expect(fake.speaks).toHaveLength(1);
    expect(fake.speaks[0]).toMatchObject({ text: "First **bold**\n\n```sh\nnpm test\n```\n\nSecond", language: "de" });
    expect(speaker(de.conversation.actions.readStop)).toHaveAttribute("aria-busy", "true");
    await act(async () => fake.speaks[0].resolve(audio()));
    await tick(400);
    expect(speaker(de.conversation.actions.readStop)).not.toHaveAttribute("aria-busy");
    const bar = within(row()).getByRole("progressbar");
    expect(bar).toHaveAttribute("aria-valuenow", "12");
    expect(bar).toHaveAttribute("aria-valuemax", "31");
    expect(row()).toHaveTextContent("0:12 / 0:31");
  });

  it("stopping returns to the speaker", async () => {
    finished();
    await show();
    await pressed(en.conversation.actions.read);
    await act(async () => fake.speaks[0].resolve(audio()));
    await tick();
    await pressed(en.conversation.actions.readStop);
    expect(speaker(en.conversation.actions.read)).toBeInTheDocument();
    expect(within(row()).queryByRole("progressbar")).toBeNull();
    expect((fake.players[0] as { stops: number }).stops).toBe(1);
  });

  it("says in words that it is off, and the speaker stays tappable", async () => {
    finished();
    await show();
    await pressed(en.conversation.actions.read);
    await act(async () => fake.speaks[0].reject(new Unreachable("HTTP 503", {}, { reason: "service_off" })));
    await tick();
    expect(within(row()).getByTestId("read-aloud-status")).toHaveTextContent(en.conversation.actions.readOff);
    expect(speaker(en.conversation.actions.readOff)).toBeInTheDocument();
  });

  it("shows a failure in red words in both languages", async () => {
    finished();
    await show("de");
    await pressed(de.conversation.actions.read);
    await act(async () => fake.speaks[0].reject(new Unreachable("network")));
    await tick();
    const status = within(row()).getByTestId("read-aloud-status");
    expect(status).toHaveTextContent(de.conversation.actions.readFailed);
    expect(status.className).toContain("text-ui-destructive");
  });
});

describe("what stops it", () => {
  it("switching to another chat", async () => {
    finished();
    const r = await show();
    await pressed(en.conversation.actions.read);
    await act(async () => fake.speaks[0].resolve(audio()));
    await tick();
    r.rerender(view("en", "other"));
    await tick();
    expect((fake.players[0] as { stops: number }).stops).toBeGreaterThanOrEqual(1);
  });

  it("leaving the chat", async () => {
    finished();
    const r = await show();
    await pressed(en.conversation.actions.read);
    await act(async () => fake.speaks[0].resolve(audio()));
    await tick();
    r.unmount();
    expect((fake.players[0] as { stops: number }).stops).toBe(1);
  });

  it("starting dictation", async () => {
    const player = renderHook(() => useReadAloud({ text: "x", language: "en", platform: browserSpeech }));
    act(() => player.result.current.tap());
    await act(async () => fake.speaks[0].resolve(audio()));
    await tick();
    expect(player.result.current.state.kind).toBe("playing");
    const dict = renderHook(() => {
      const [text, setText] = useState("");
      return useDictation({
        smooth: false,
        scope: "a",
        text,
        put: (t) => setText(t),
        caret: () => null,
        language: "en",
        platform: {
          secure: () => true,
          canRecord: () => true,
          status: async () => ({ available: true, maxSeconds: 600 }),
          open: async () => ({ start() {}, stop: async () => new Blob(), level: () => 0, release() {}, onEnded() {} }),
          transcribe: async () => ({ text: "" }),
          cleanup: async (t: string) => ({ text: t, status: "unchanged" as const, reason: null }),
          onHidden: () => () => {},
          now: () => Date.now(),
        },
      });
    });
    act(() => dict.result.current.tap());
    await tick();
    expect(player.result.current.state.kind).toBe("idle");
    expect((fake.players[0] as { stops: number }).stops).toBe(1);
  });
});

describe("the speaker and dictation", () => {
  it("is disabled while a dictation is busy and does not start playback", async () => {
    const dict = renderHook(() =>
      useDictation({
        smooth: false,
        scope: "a",
        text: "",
        put: () => {},
        caret: () => null,
        language: "en",
        platform: {
          secure: () => true,
          canRecord: () => true,
          status: async () => ({ available: true, maxSeconds: 600 }),
          open: async () => ({ start() {}, stop: async () => new Blob(), level: () => 0, release() {}, onEnded() {} }),
          transcribe: async () => ({ text: "" }),
          cleanup: async (t: string) => ({ text: t, status: "unchanged" as const, reason: null }),
          onHidden: () => () => {},
          now: () => Date.now(),
        },
      }),
    );
    render(
      <NextIntlClientProvider locale="en" messages={en} timeZone="UTC">
        <ReadAloudButton text="x" platform={browserSpeech} />
      </NextIntlClientProvider>,
    );
    const button = () => screen.getByRole("button", { name: en.conversation.actions.read });
    expect(button()).not.toBeDisabled();
    await act(async () => {
      dict.result.current.tap();
      await Promise.resolve();
    });
    await tick();
    expect(dict.result.current.state.kind).toBe("recording");
    expect(button()).toBeDisabled();
    await act(async () => {
      fireEvent.click(button());
      await Promise.resolve();
    });
    await tick();
    expect(fake.speaks).toEqual([]);
    expect(dict.result.current.state.kind).toBe("recording");
  });
});

describe("the words", () => {
  it("exist in both languages and are not mixed", () => {
    for (const key of ["read", "readStop", "readOff", "readFailed", "readTooLong", "readProgress"] as const) {
      expect(en.conversation.actions[key]).toBeTruthy();
      expect(de.conversation.actions[key]).toBeTruthy();
      expect(de.conversation.actions[key]).not.toBe(en.conversation.actions[key]);
    }
  });
});
