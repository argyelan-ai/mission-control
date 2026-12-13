/**
 * `chat.card` (ADR-113 §2): the hardwired teammate chain of `ChatMessage`
 * (error → notice → switch → event, plus the plain row) is one registry with
 * `inline` entries, and the fallback is registry data, not an `if`.
 *
 * Sabotage probes: let `chatCardFor` ignore the registry (or drop the
 * fallback), give `ChatMessage` its own `source.kind` chain again, or call
 * `chatCards.register(` from a second source file → these cases go red.
 */
import { afterEach, describe, expect, it, vi } from "vitest";
import { render, screen } from "@testing-library/react";
import { readFileSync, readdirSync, statSync } from "node:fs";
import { join, relative } from "node:path";
import { FlaskConical } from "lucide-react";
import {
  CHAT_CARD_FALLBACK,
  CHAT_CARDS_OPEN_TO_EXTENSIONS,
  chatCardFor,
  chatCards,
  teammateCardKind,
  type ChatCardEntry,
} from "../chatCards";
import { buildingBlock } from "../buildingBlocks";
import { ChatMessage } from "@/components/chat/ChatMessage";
import type { MessageEvent, MessageSourceKind } from "@/lib/chatTypes";
import type { SwitchRow } from "@/lib/api";

const cleanups: (() => void)[] = [];
afterEach(() => {
  while (cleanups.length) cleanups.pop()!();
});

function dummy(id: string, extra: Partial<ChatCardEntry> = {}) {
  cleanups.push(
    chatCards.register({
      id,
      buildingBlock: "core",
      label: { key: `test.missing.${id}`, fallback: `Dummy ${id}` },
      icon: FlaskConical,
      data: "inline",
      render: () => <div data-testid={`dummy-${id}`}>dummy {id}</div>,
      ...extra,
    }),
  );
}

function teammate(over: Partial<MessageEvent> = {}): MessageEvent {
  return {
    kind: "message",
    uuid: "t1",
    ts: "2026-12-13T10:00:00Z",
    role: "teammate",
    teammate: "worker",
    text: "hello from outside",
    model: null,
    sidechain: false,
    ...over,
  };
}

const withKind = (kind: string, over: Partial<MessageEvent> = {}) =>
  teammate({ source: { kind: kind as MessageSourceKind, title: null }, ...over });

const teammateCard = (ev: MessageEvent) => chatCardFor("teammate", teammateCardKind(ev), ev);

const SWITCH_INFO = {
  row: { eventId: "e1", ts: "2026-12-13T10:00:00Z", status: "done", path: "restart" } as unknown as SwitchRow,
  chatId: "c1",
  latest: true,
};

describe("chat.card built-ins", () => {
  it("are the five inline entries of the old chain, all built in", () => {
    expect(chatCards.id).toBe("chat.card");
    expect(chatCards.all().map((e) => e.id)).toEqual(["error", "notice", "switch", "event", "text"]);
    for (const e of chatCards.all()) {
      expect(e.data).toBe("inline");
      expect(buildingBlock(e.buildingBlock)?.source).toBe("builtin");
    }
  });

  it("the fallback is registry data and names registered entries", () => {
    expect(CHAT_CARD_FALLBACK).toEqual({ teammate: "event", card: "text" });
    expect(chatCards.has(CHAT_CARD_FALLBACK.teammate)).toBe(true);
    expect(chatCards.has(CHAT_CARD_FALLBACK.card)).toBe(true);
  });

  it("is closed to foreign building blocks", () => {
    expect(CHAT_CARDS_OPEN_TO_EXTENSIONS).toBe(false);
  });
});

describe("chatCardFor — the old chain, as lookups", () => {
  it.each([
    ["error", "error"],
    ["notice", "notice"],
    ["task", "event"],
    ["nudge", "event"],
    ["inbox", "event"],
    ["teammate", "event"],
    ["system", "event"],
    ["some-future-kind", "event"],
  ])("a teammate row of kind %s draws as %s", (kind, expected) => {
    expect(teammateCard(withKind(kind))?.id).toBe(expected);
  });

  it("a switch row draws as switch only with its record line, else as an event", () => {
    expect(teammateCard(withKind("switch", { switchInfo: SWITCH_INFO }))?.id).toBe("switch");
    expect(teammateCard(withKind("switch"))?.id).toBe("event");
  });

  it("a teammate row without an origin is plain text", () => {
    expect(teammateCard(teammate({ source: null }))?.id).toBe("text");
    expect(teammateCard(teammate())?.id).toBe("text");
  });

  it("a card row of an unknown kind falls back to text", () => {
    expect(chatCardFor("card", "no-such-card", teammate())?.id).toBe("text");
    expect(chatCardFor("card", null, teammate())?.id).toBe("text");
  });
});

describe("ChatMessage draws teammate rows through the registry", () => {
  // `system` has no entry of its own today, so it falls back to `event`.
  it("a dummy entry for a kind is drawn by ChatMessage", () => {
    dummy("system");
    render(<ChatMessage ev={withKind("system")} />);
    expect(screen.getByTestId("dummy-system")).toBeInTheDocument();
    expect(screen.queryByTestId("event-card")).toBeNull();
  });

  it("without the entry the same row falls back to the event card", () => {
    render(<ChatMessage ev={withKind("system")} />);
    expect(screen.getByTestId("event-card")).toHaveAttribute("data-kind", "system");
  });

  it("each built-in still draws its old card", () => {
    const { unmount } = render(<ChatMessage ev={withKind("error")} />);
    expect(screen.getByTestId("chat-error-card")).toBeInTheDocument();
    unmount();
    render(<ChatMessage ev={teammate({ source: null })} />);
    expect(screen.getByTestId("teammate-row")).toBeInTheDocument();
  });

  it("passes `live` to the entry", () => {
    render(<ChatMessage ev={withKind("task")} live />);
    expect(screen.getByTestId("event-card")).toHaveAttribute("data-live", "true");
  });

  it("a broken entry shows one quiet card with Reload; the chat keeps working", () => {
    const spy = vi.spyOn(console, "error").mockImplementation(() => {});
    dummy("dummy-broken", {
      render: () => {
        throw new Error("boom");
      },
    });
    render(
      <div>
        <ChatMessage ev={withKind("dummy-broken")} />
        <ChatMessage ev={teammate({ source: null, uuid: "t2", text: "still here" })} />
      </div>,
    );
    expect(screen.getByTestId("building-block-error")).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Reload" })).toBeInTheDocument();
    expect(screen.getByText("still here")).toBeInTheDocument();
    spy.mockRestore();
  });
});

describe("one way in", () => {
  const SRC = join(__dirname, "..", "..");
  const files = (dir: string): string[] =>
    readdirSync(dir).flatMap((n) => {
      const p = join(dir, n);
      if (statSync(p).isDirectory()) return n === "__tests__" || n === "node_modules" ? [] : files(p);
      return /\.tsx?$/.test(n) && !/\.test\.tsx?$/.test(n) ? [p] : [];
    });

  it("only chatCards.tsx registers chat.card entries", () => {
    const writers = files(SRC)
      .filter((p) => /\bchatCards\.register\s*\(/.test(readFileSync(p, "utf8")))
      .map((p) => relative(SRC, p));
    expect(writers).toEqual(["extensionPoints/chatCards.tsx"]);
  });

  it("ChatMessage keeps no chain over source kinds", () => {
    const text = readFileSync(join(SRC, "components/chat/ChatMessage.tsx"), "utf8");
    expect(text).not.toMatch(/source\??\.kind\s*===/);
    expect(text).toMatch(/chatCardFor\(/);
  });
});
