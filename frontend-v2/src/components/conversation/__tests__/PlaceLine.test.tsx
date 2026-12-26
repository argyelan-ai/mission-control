import { act, cleanup, render, screen } from "@testing-library/react";
import { NextIntlClientProvider } from "next-intl";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import en from "../../../../messages/en.json";
import { FakeServer, stamp, state, turn } from "@/lib/chatCore/__tests__/fakeServer";
import type { Transport } from "@/lib/chatCore/transport";
import type { ChatPlace } from "@/lib/chatCore/types";

let server: FakeServer;
let transport: Transport;
vi.mock("@/lib/chatCore/transport", async (real) => ({ ...(await real<object>()), httpTransport: () => transport }));
const { ConversationView } = await import("../ConversationView");

beforeEach(() => {
  vi.useFakeTimers({ now: Date.parse(stamp(60)) });
  vi.stubGlobal("ResizeObserver", class {
    observe() {}
    disconnect() {}
  });
  window.localStorage.clear();
  server = new FakeServer();
  transport = server.transport();
});

afterEach(() => {
  cleanup();
  vi.useRealTimers();
  vi.unstubAllGlobals();
});

const tick = (ms = 30) => act(() => vi.advanceTimersByTimeAsync(ms));
const show = async () => {
  render(
    <NextIntlClientProvider locale="en" messages={en}>
      <ConversationView chatId="c" />
    </NextIntlClientProvider>,
  );
  await tick();
};
const place = (more: Partial<ChatPlace> = {}): ChatPlace => ({
  state: "on",
  waiting: 0,
  full: null,
  working: null,
  disk: null,
  github: false,
  renewedAt: null,
  installing: null,
  ...more,
});
const line = () => document.querySelector<HTMLElement>('[data-region="place"]');

describe("PlaceLine", () => {
  it("renders no line for a chat without a place", async () => {
    server.state = state(1);
    await show();

    expect(line()).toBeNull();
    expect(screen.queryByText(en.conversation.place.starting)).toBeNull();
  });

  it("shows the line and changes it when the state document changes", async () => {
    server.state = state(1);
    await show();
    expect(line()).toBeNull();

    server.say(state(2, { place: place({ state: "starting" }) }));
    await tick();
    expect(line()).toHaveTextContent(en.conversation.place.starting);
    expect(line()).toHaveAttribute("role", "status");

    server.say(state(3, { place: place({ state: "disabled" }) }));
    await tick();
    expect(line()).toHaveTextContent(en.conversation.place.disabled);
    expect(line()).not.toHaveTextContent(en.conversation.place.starting);

    server.say(state(4, { place: place({ state: "new", waiting: 2, full: true, working: 3 }) }));
    await tick();
    expect(line()).toHaveTextContent(en.conversation.place.full.replace("{count}", "3"));

    server.say(state(5, { place: place({ state: "on" }) }));
    await tick();
    expect(line()).toBeNull();
  });

  it("hands the place and the ended turns to the header actions", async () => {
    server.state = state(1);
    render(
      <NextIntlClientProvider locale="en" messages={en}>
        <ConversationView
          chatId="c"
          actions={(a) => (
            <span data-testid="header-actions" data-place={a.place?.state ?? "none"} data-turned={a.turned} />
          )}
        />
      </NextIntlClientProvider>,
    );
    await tick();
    expect(screen.getByTestId("header-actions")).toHaveAttribute("data-place", "none");
    expect(screen.getByTestId("header-actions")).toHaveAttribute("data-turned", "0");

    server.say(state(2, { place: place({ state: "on" }) }));
    await tick();
    expect(screen.getByTestId("header-actions")).toHaveAttribute("data-place", "on");

    server.write("t1", turn("running"), { turn: "t1" });
    await tick();
    expect(screen.getByTestId("header-actions")).toHaveAttribute("data-turned", "0");
    server.write("t1", turn("ended"), { turn: "t1" });
    await tick();
    expect(screen.getByTestId("header-actions")).toHaveAttribute("data-turned", "1");
  });
});
