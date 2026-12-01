/**
 * StatusLine — Task B3 vitest.
 *
 * Coverage: one line above the composer, one copy string per StateEvent
 * status, plus the truthful-status fallback for "unknown" and for a
 * disconnected stream (never pretend a status we don't actually have).
 */
import React from "react";
import { describe, it, expect, vi } from "vitest";
import { act, render, screen } from "@testing-library/react";
import { StatusLine, WORKING_WORD_INTERVAL_MS } from "./StatusLine";
import en from "../../../messages/en.json";

// Die Arbeits-Verben kommen aus dem Katalog (EN/DE), nicht mehr hart aus dem Code.
const WORKING_WORDS = en.sessions.status.workingWords.split("|");
import type { StateEvent } from "@/lib/chatTypes";
import { C } from "@/lib/colors";

// Tokens are CSS variables (ADR-087): jsdom keeps the specified inline value,
// so assertions compare against the token from lib/colors.ts directly.

const mkState = (status: StateEvent["status"]): StateEvent => ({
  kind: "state",
  status,
  prompt: null,
});

describe("StatusLine", () => {
  /** Der Arbeits-Text wechselt jetzt (Operator-Wunsch: wie in der Claude-Code-CLI).
   *  Getestet wird darum die Menge der erlaubten Woerter, nicht ein festes. */
  // Das Arbeits-Wort ist buchstabenweise in <span>s zerlegt (Livefeed-Look,
  // 04.09.2026) — gelesen wird darum der Text des ganzen Labels.
  const workingText = () => screen.getByTestId("status-label").textContent;

  // Befund 10.09.2026: die Bildschirm-Vorschau war unruhig und oft falsch.
  // Stattdessen sagt die Statuszeile, was der Agent GERADE tut — aus dem
  // strukturierten Werkzeug-Ereignis, nicht aus geratenem Bildschirmtext.
  it("shows the running tool instead of a rotating verb", () => {
    render(<StatusLine state={mkState("working")} connected activity={{ title: "Read poll.sh" }} />);
    expect(workingText()).toBe("Read poll.sh");
    expect(screen.getByTestId("status-dot")).toHaveAttribute("data-live", "true");
    expect(screen.getByTestId("status-label").querySelectorAll("[data-letter]").length).toBe(0);
  });

  it("ignores a stale activity when the agent is not working", () => {
    render(<StatusLine state={mkState("idle")} connected activity={{ title: "Read poll.sh" }} />);
    // At rest the line is empty (header variant A) — and never names the tool.
    expect(screen.queryByText("Read poll.sh")).toBeNull();
    expect(screen.getByTestId("status-line-rest")).toBeEmptyDOMElement();
  });

  it("shows one of the rotating working verbs for working", () => {
    render(<StatusLine state={mkState("working")} connected />);
    expect(WORKING_WORDS.map((w) => `${w}…`)).toContain(workingText());
  });

  it("dresses the working state as a livefeed: glowing dot, letter-wise word", () => {
    render(<StatusLine state={mkState("working")} connected />);
    const dot = screen.getByTestId("status-dot");
    expect(dot).toHaveAttribute("data-live", "true");
    const letters = screen.getByTestId("status-label").querySelectorAll("[data-letter]");
    expect(letters.length).toBeGreaterThan(3);
    // Keine Ellipse in Buchstaben zerlegt — sie bleibt ruhig stehen.
    expect(screen.getByTestId("status-label").textContent?.endsWith("…")).toBe(true);
  });

  it("keeps quiet states plain: no live dot, no letter spans", () => {
    render(<StatusLine state={mkState("waiting_input")} connected />);
    expect(screen.getByTestId("status-dot")).toHaveAttribute("data-live", "false");
    expect(screen.getByTestId("status-label").querySelectorAll("[data-letter]").length).toBe(0);
  });

  it("rotates the verb while the agent keeps working", () => {
    vi.useFakeTimers();
    try {
      render(<StatusLine state={mkState("working")} connected />);
      const first = workingText();
      act(() => {
        vi.advanceTimersByTime(WORKING_WORD_INTERVAL_MS + 10);
      });
      const second = workingText();
      expect(second).not.toBe(first);
      expect(WORKING_WORDS.map((w) => `${w}…`)).toContain(second);
    } finally {
      vi.useRealTimers();
    }
  });

  it("runs no timer while the agent is idle", () => {
    vi.useFakeTimers();
    try {
      render(<StatusLine state={mkState("idle")} connected />);
      expect(vi.getTimerCount()).toBe(0);
    } finally {
      vi.useRealTimers();
    }
  });

  it('shows "Waiting for your answer" for waiting_input', () => {
    render(<StatusLine state={mkState("waiting_input")} connected />);
    expect(screen.getByText("Waiting for your answer")).toBeInTheDocument();
  });

  it('shows "Waiting for approval" for permission_prompt', () => {
    render(<StatusLine state={mkState("permission_prompt")} connected />);
    expect(screen.getByText("Waiting for approval")).toBeInTheDocument();
  });

  it("says nothing at rest — no dot, no 'Ready' (header variant A, 01.12.2026: status only while the agent works)", () => {
    render(<StatusLine state={mkState("idle")} connected />);
    expect(screen.queryByText("Ready")).toBeNull();
    expect(screen.queryByTestId("status-dot")).toBeNull();
    const rest = screen.getByTestId("status-line-rest");
    expect(rest).toBeEmptyDOMElement();
    // an empty slot leaves no line behind
    expect(rest).toHaveClass("empty:hidden");
  });

  it("at rest a meta text (an open switch) still shows on its own", () => {
    render(<StatusLine state={mkState("idle")} connected meta={<span>Switching …</span>} />);
    expect(screen.getByTestId("status-line-rest")).toHaveTextContent("Switching …");
  });

  it("while working the meta (for 3 min · 75 tok/s) follows the working label", () => {
    render(<StatusLine state={mkState("working")} connected meta={<span>for 3 min · 75 tok/s</span>} />);
    expect(screen.getByTestId("status-meta")).toHaveTextContent("for 3 min · 75 tok/s");
    expect(screen.getByTestId("status-line")).toContainElement(screen.getByTestId("status-meta"));
  });

  it("a warning state carries no turn meta", () => {
    render(<StatusLine state={mkState("permission_prompt")} connected meta={<span>for 3 min</span>} />);
    expect(screen.queryByTestId("status-meta")).toBeNull();
  });

  it('shows the truthful fallback for status "unknown"', () => {
    render(<StatusLine state={mkState("unknown")} connected />);
    expect(screen.getByText("Status unknown — check the terminal")).toBeInTheDocument();
  });

  it("shows the truthful fallback when disconnected, even with a stale non-unknown state", () => {
    render(<StatusLine state={mkState("working")} connected={false} />);
    expect(screen.getByText("Status unknown — check the terminal")).toBeInTheDocument();
  });

  it("shows the truthful fallback when state is null", () => {
    render(<StatusLine state={null} connected />);
    expect(screen.getByText("Status unknown — check the terminal")).toBeInTheDocument();
  });

  // ── Ended session: a known end state, not an unknown one ──────────────────

  it("reports an ended session plainly instead of as an unknown status", () => {
    render(<StatusLine state={null} connected aliveness="ended" />);
    expect(
      screen.getByText("Session ended — a new message starts the next session")
    ).toBeInTheDocument();
    expect(screen.queryByText("Status unknown — check the terminal")).not.toBeInTheDocument();
  });

  it("does not paint an ended session in the warning tone", () => {
    const { container } = render(<StatusLine state={mkState("unknown")} connected aliveness="ended" />);
    const line = container.firstElementChild as HTMLElement;
    // C.textMuted, not STATUS_TEXT.warning — amber stays reserved for
    // "live but unreadable", the one case that needs the operator's attention.
    expect(line.style.color).toBe(C.textMuted);
  });

  it("never pulses on an ended session", () => {
    const { container } = render(<StatusLine state={mkState("working")} connected aliveness="ended" />);
    expect(container.querySelector(".animate-ping")).toBeNull();
    expect(screen.getByTestId("status-dot")).toHaveAttribute("data-live", "false");
  });

  it("still shows live statuses while the session is active", () => {
    render(<StatusLine state={mkState("working")} connected aliveness="active" />);
    expect(WORKING_WORDS.map((w) => `${w}…`)).toContain(workingText());
  });

  it('reads an IDLE session as "Ready", never as ended', () => {
    // The complaint this replaces: a running CLI waiting at its prompt writes
    // nothing, so the mtime heuristic called it finished and the UI announced
    // "Session beendet" at a session sitting right there.
    render(<StatusLine state={mkState("idle")} connected aliveness="idle" />);
    expect(screen.getByTestId("status-line-rest")).toBeInTheDocument();
    expect(
      screen.queryByText("Session ended — a new message starts the next session")
    ).not.toBeInTheDocument();
  });

  it("still reports an unreadable IDLE session honestly", () => {
    // Idle is not a licence to invent a status: a dead stream is still unknown.
    render(<StatusLine state={null} connected={false} aliveness="idle" />);
    expect(screen.getByText("Status unknown — check the terminal")).toBeInTheDocument();
  });
});

/* ──────────────────────────────────────────────────────────────────────────
 * Review 20.08.2026 — Befund 8: `useWorkingWord` schrieb im Render-Koerper
 * Refs (`seed.current = Math.random()…` und `wasActive.current = active`).
 * React verbietet das: die Render-Funktion muss rein sein. Direkt sichtbare
 * Folge — das Verb wird schon beim SERVER-Render gewuerfelt, der Client
 * wuerfelt beim Hydrieren ein anderes: Hydration-Mismatch. Unter Concurrent
 * Rendering kommt dazu, dass ein verworfener Render `wasActive.current = true`
 * stehen laesst und der naechste Zug dann NICHT neu wuerfelt — genau das, was
 * die Zufallsauswahl verhindern soll.
 * ────────────────────────────────────────────────────────────────────────── */
describe("StatusLine — Arbeits-Verb (Render-Reinheit)", () => {
  it("wuerfelt das Verb nicht waehrend des Renders", async () => {
    const { renderToStaticMarkup } = await import("react-dom/server");
    const spy = vi.spyOn(Math, "random");
    try {
      renderToStaticMarkup(<StatusLine state={mkState("working")} connected />);
      expect(spy).not.toHaveBeenCalled();
    } finally {
      spy.mockRestore();
    }
  });

  it("liefert zwei Server-Renders dasselbe Markup (kein Hydration-Mismatch)", async () => {
    const { renderToStaticMarkup } = await import("react-dom/server");
    const a = renderToStaticMarkup(<StatusLine state={mkState("working")} connected />);
    const b = renderToStaticMarkup(<StatusLine state={mkState("working")} connected />);
    expect(a).toBe(b);
  });

  it("zieht bei jedem neuen Arbeitsabschnitt ein neues Verb — auch unter StrictMode", () => {
    const { StrictMode } = React;
    const folge = [0, 0.5];
    let i = 0;
    const spy = vi.spyOn(Math, "random").mockImplementation(() => folge[i++ % folge.length]);
    try {
      const { rerender } = render(
        <StrictMode><StatusLine state={mkState("idle")} connected /></StrictMode>
      );
      rerender(<StrictMode><StatusLine state={mkState("working")} connected /></StrictMode>);
      const erstes = workingWordOf();
      rerender(<StrictMode><StatusLine state={mkState("idle")} connected /></StrictMode>);
      rerender(<StrictMode><StatusLine state={mkState("working")} connected /></StrictMode>);
      const zweites = workingWordOf();
      expect(erstes).toBe(`${WORKING_WORDS[0]}…`);
      expect(zweites).toBe(`${WORKING_WORDS[Math.floor(0.5 * WORKING_WORDS.length)]}…`);
      expect(zweites).not.toBe(erstes);
    } finally {
      spy.mockRestore();
    }
  });

  // Follow-up to ADR-097: a task turn of an ACP agent runs through the
  // bridge, not the chat — the chat must not say "Ready" meanwhile.
  it('shows "Working on a task" while a task turn runs, with a live dot', () => {
    render(<StatusLine state={mkState("task_working")} connected />);
    expect(screen.queryByText("Ready")).not.toBeInTheDocument();
    expect(screen.getByTestId("status-label")).toHaveTextContent("Working on a task");
    expect(screen.getByTestId("status-dot")).toHaveAttribute("data-live", "true");
  });

  // Review Z3/UI-2: `activity` is the CHAT's last tool without a result. A
  // task turn's tools never reach the chat's events (#898 pins the chat to
  // its own session), and while a task turn runs the chat is not busy — so
  // an open chat tool there is always a stale one (a chat turn stopped mid
  // tool). It must not pose as the task's running work.
  it("a task turn never shows a leftover chat tool as running", () => {
    render(<StatusLine state={mkState("task_working")} connected activity={{ title: "$ npm run build" }} />);
    const label = screen.getByTestId("status-label");
    expect(label).toHaveTextContent("Working on a task");
    expect(label).not.toHaveTextContent("npm run build");
    expect(label).not.toHaveClass("font-mono");
  });

  it("waiting for the model never shows a leftover chat tool either", () => {
    render(<StatusLine state={mkState("waiting_model")} connected activity={{ title: "$ npm run build" }} />);
    const label = screen.getByTestId("status-label");
    expect(label).toHaveTextContent("Waiting for the model");
    expect(label).not.toHaveClass("font-mono");
  });

  it('shows "Waiting for the model" for a delivered task whose model has not answered', () => {
    render(<StatusLine state={mkState("waiting_model")} connected />);
    expect(screen.getByTestId("status-label")).toHaveTextContent("Waiting for the model");
    expect(screen.getByTestId("status-dot")).toHaveAttribute("data-live", "false");
  });

  // ── Round-4 t1 NICE-2: the first moments of a chat ────────────────────────
  it("says it is loading until the first state arrives — no warning, no terminal", () => {
    render(<StatusLine state={null} connected={false} loading />);
    expect(screen.getByTestId("status-label").textContent).toBe("Loading…");
    expect(screen.queryByText(/check the terminal/)).not.toBeInTheDocument();
    expect(screen.getByTestId("status-dot").style.backgroundColor).toBe(C.textDim);
  });

  it("an agent without a terminal is never sent to one", () => {
    render(<StatusLine state={mkState("unknown")} connected hasTerminal={false} />);
    expect(screen.getByTestId("status-label").textContent).toBe("Status unknown");
    expect(screen.queryByText(/terminal/i)).not.toBeInTheDocument();
  });

  it("a real state outranks the loading hint", () => {
    render(<StatusLine state={mkState("idle")} connected loading />);
    expect(screen.queryByText("Loading…")).toBeNull();
    expect(screen.getByTestId("status-line-rest")).toBeInTheDocument();
  });
});

function workingWordOf() {
  return screen.getByTestId("status-label").textContent;
}
