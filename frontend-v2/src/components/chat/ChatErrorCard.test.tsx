/**
 * Error card in the chat (spec docs/specs/chat-over-acp.md, „Errors").
 *
 * With an ACP agent the chat is the only surface — an error that
 * only sits in the log is invisible to the operator. The daemon therefore writes it
 * as a transcript line with `source.kind === "error"`, and it must stand out clearly
 * from the quiet event strip: red frame, code chip, text.
 *
 * The check goes through `ChatMessage`, because that is exactly where the switch sits: without
 * it the line would run into the neutral `EventCard` and look like an
 * ordinary acknowledgement.
 */
import { describe, it, expect, vi } from "vitest";
import { fireEvent, render, screen, waitFor } from "@testing-library/react";
import type { ReactElement } from "react";
import { ChatMessage } from "./ChatMessage";
import { ChatResendContext, type ChatResend } from "./chatResend";
import { C, STATUS_TEXT } from "@/lib/colors";
import type { MessageEvent } from "@/lib/chatTypes";
import de from "../../../messages/de.json";
import en from "../../../messages/en.json";

const { createTranslator } = await vi.importActual<typeof import("next-intl")>("next-intl");
/** The global mock answers in English only — German strings are checked
 *  through the REAL translator against messages/de.json. */
const tDe = createTranslator({ locale: "de", messages: de, namespace: "chat" }) as unknown as (
  key: string
) => string;
const tEn = createTranslator({ locale: "en", messages: en, namespace: "chat" }) as unknown as (
  key: string
) => string;

function mkError(overrides: Partial<MessageEvent> = {}): MessageEvent {
  return {
    kind: "message",
    uuid: "e1",
    ts: "2026-09-13T10:00:00Z",
    role: "teammate",
    text: "chat error",
    model: null,
    sidechain: false,
    source: { kind: "error", title: "chat_error" },
    error: { code: "rpc_error", detail: "unknown config option: model" },
    ...overrides,
  };
}

describe("Chat error card", () => {
  it("renders a distinct error card instead of the neutral event card", () => {
    render(<ChatMessage ev={mkError()} />);

    expect(screen.getByTestId("chat-error-card")).toBeInTheDocument();
    expect(screen.queryByTestId("event-card")).not.toBeInTheDocument();
  });

  it("carries the danger colour from the Signal palette — on its dot only", () => {
    render(<ChatMessage ev={mkError()} />);

    // The colour must come from the signal palette, not from a
    // hand-painted red — and it only sits on the dot (no frame any more).
    expect(screen.getByTestId("chat-error-dot").style.background).toBe(C.error);
    expect(screen.getByTestId("chat-error-card").style.border).toBe("");
  });

  it("shows the translated code chip and the detail below it", () => {
    render(<ChatMessage ev={mkError()} />);

    const chip = screen.getByTestId("chat-error-code");
    expect(chip).toHaveAttribute("data-code", "rpc_error");
    expect(chip).toHaveTextContent("Protocol error");
    expect(screen.getByText("unknown config option: model")).toBeInTheDocument();
  });

  it("falls back to the generic label for a code we have no string for", () => {
    render(<ChatMessage ev={mkError({ error: { code: "meteor_strike", detail: "boom" } })} />);

    const chip = screen.getByTestId("chat-error-code");
    expect(chip).toHaveAttribute("data-code", "meteor_strike");
    expect(chip).toHaveTextContent("Chat error");
  });

  it("falls back to the line's own text when the daemon sent no detail", () => {
    render(
      <ChatMessage
        ev={mkError({ text: "the turn produced no text", error: { code: "empty_turn", detail: null } })}
      />
    );

    expect(screen.getByTestId("chat-error-code")).toHaveTextContent("No answer");
    expect(screen.getByText("the turn produced no text")).toBeInTheDocument();
  });

  it("labels every code the daemon can emit", () => {
    // No code may fall back to the catch-all term — otherwise two
    // different faults would read identically in the history.
    const CODES = [
      "rpc_error",
      "provider_error",
      "empty_turn",
      "process_exit",
      "busy",
      "session_reset",
      "turn_interrupted",
      "model_unreachable",
    ];
    for (const code of CODES) {
      const { unmount } = render(<ChatMessage ev={mkError({ error: { code, detail: "d" } })} />);
      expect(screen.getByTestId("chat-error-code").textContent).not.toBe("Chat error");
      unmount();
    }
  });
});

/* ── S1-R7: known codes speak the operator's language, "Send again" ──────────
   Bauplan S1-Rest §9 (with the corrections F3/F4 of its review): a card the
   daemon writes after a restart or a dead model must say in the UI language
   what happened — the raw detail ("turn 4", omp's ECONNREFUSED line) is only
   small print below — and, when the backend handed over the operator's own
   text, offer ONE tap that sends exactly that text again. */

const RETRY = "Count to 20, run `sleep 2` after each number.";

function renderCard(ev: MessageEvent, resend: Partial<ChatResend> = {}): {
  resendSpy: ReturnType<typeof vi.fn>;
  rerender: (ui: ReactElement) => void;
  wrap: (ctx: Partial<ChatResend>) => ReactElement;
} {
  const resendSpy = vi.fn();
  const wrap = (ctx: Partial<ChatResend>) => (
    <ChatResendContext.Provider value={{ resend: resendSpy, canResend: () => true, ...ctx }}>
      <ChatMessage ev={ev} />
    </ChatResendContext.Provider>
  );
  const { rerender } = render(wrap(resend));
  return { resendSpy, rerender, wrap };
}

const interrupted = (overrides: Partial<MessageEvent> = {}) =>
  mkError({
    uuid: "e-int",
    text: "The chat restarted while a reply was running — nothing was resent automatically.",
    error: { code: "turn_interrupted", detail: "turn 4", retryText: RETRY },
    ...overrides,
  });

const unreachable = () =>
  mkError({
    uuid: "e-down",
    text: "The model is not answering — check the Runtimes page. Your message is not lost.",
    error: {
      code: "model_unreachable",
      detail: "ECONNREFUSED: Unable to connect. Is the computer able to access the url?",
      retryText: "Where do the tests stand?",
    },
  });

describe("Chat error card — resend (S1-R7)", () => {
  it("[1] shows 'Send again' on a card that carries the operator's text (EN + DE)", () => {
    renderCard(interrupted());

    expect(screen.getByTestId("chat-error-resend")).toHaveTextContent("Send again");
    expect(screen.getByTestId("chat-error-resend")).toBeEnabled();
    expect(tDe("error.resend")).toBe("Nochmal senden");
    expect(tDe("error.resent")).toBe("Gesendet");
  });

  it("[2] one tap sends exactly that text once, then locks as 'Sent' — a double tap sends nothing more", () => {
    const { resendSpy } = renderCard(interrupted());

    const button = screen.getByTestId("chat-error-resend");
    fireEvent.click(button);
    fireEvent.click(button);

    expect(resendSpy).toHaveBeenCalledTimes(1);
    expect(resendSpy).toHaveBeenCalledWith(RETRY);
    expect(screen.getByTestId("chat-error-resend")).toBeDisabled();
    expect(screen.getByTestId("chat-error-resend")).toHaveTextContent("Sent");
  });

  it("[2b] stays locked while the send is on its way, and offers itself again only if it did not go out", () => {
    // ChatView stops offering the card the moment the echo exists; when the
    // echo disappears WITHOUT a user line (the request failed, or the
    // operator took it back), the card is the newest offer again.
    const { resendSpy, rerender, wrap } = renderCard(interrupted());
    fireEvent.click(screen.getByTestId("chat-error-resend"));

    rerender(wrap({ canResend: () => false }));
    expect(screen.getByTestId("chat-error-resend")).toBeDisabled();

    rerender(wrap({ canResend: () => true }));
    expect(screen.getByTestId("chat-error-resend")).toBeEnabled();
    expect(screen.getByTestId("chat-error-resend")).toHaveTextContent("Send again");
    expect(resendSpy).toHaveBeenCalledTimes(1);
  });

  it("[3] shows no button when ChatView does not offer this card (an older card, a reply after it)", () => {
    renderCard(interrupted(), { canResend: () => false });

    expect(screen.queryByTestId("chat-error-resend")).not.toBeInTheDocument();
  });

  it("[4] shows no button on a card without the text (older cards, older agent image)", () => {
    renderCard(interrupted({ error: { code: "turn_interrupted", detail: "turn 4" } }));

    expect(screen.queryByTestId("chat-error-resend")).not.toBeInTheDocument();
  });

  it("[9] shows no button when the text was too long to hand over (backend left it out, never shortened)", () => {
    renderCard(interrupted({ error: { code: "turn_interrupted", detail: "turn 4", retryText: null } }));
    expect(screen.queryByTestId("chat-error-resend")).not.toBeInTheDocument();
  });

  it("shows no button outside ChatView (a head's transcript, a read-only view)", () => {
    render(<ChatMessage ev={interrupted()} />);

    expect(screen.queryByTestId("chat-error-resend")).not.toBeInTheDocument();
  });

  it("[5] model_unreachable: the hint sentence, a link to the Runtimes page and the button", () => {
    renderCard(unreachable());

    expect(screen.getByTestId("chat-error-code")).toHaveTextContent("Model not responding");
    expect(screen.getByTestId("chat-error-body")).toHaveTextContent(
      "Check the Runtimes page. Your message is not lost."
    );
    const link = screen.getByTestId("chat-error-runtimes-link");
    expect(link).toHaveAttribute("href", "/runtimes");
    expect(link).toHaveTextContent("Open Runtimes");
    expect(screen.getByTestId("chat-error-resend")).toBeInTheDocument();
    expect(tDe("error.model_unreachable")).toBe("Modell antwortet nicht");
    expect(tDe("error.modelUnreachableHint")).toBe(
      "Prüfe die Seite Modelle. Deine Nachricht ist nicht verloren." // lang-de-ok: asserts German UI text from de.json
    );
    expect(tDe("error.runtimesLink")).toBe("Zur Seite Modelle");
  });

  it("mode_not_set: says that the message was not given, and lets plan mode go only by a tap", async () => {
    const planOff = vi.fn().mockRejectedValueOnce(new Error("no")).mockResolvedValue(undefined);
    const ev = mkError({ text: "x", error: { code: "mode_not_set", detail: "the agent says its mode is default", retryText: "do it" } });
    const card = (value: ChatResend) => (
      <ChatResendContext.Provider value={value}>
        <ChatMessage ev={ev} />
      </ChatResendContext.Provider>
    );
    const { rerender } = render(card({ resend: vi.fn(), canResend: () => true, planOff }));
    expect(screen.getByTestId("chat-error-body")).toHaveTextContent("your message was not given to the agent");
    expect(planOff).not.toHaveBeenCalled();
    fireEvent.click(screen.getByTestId("chat-error-plan-off"));
    await waitFor(() => expect(screen.getByTestId("chat-error-plan-off")).toBeEnabled());
    expect(screen.getByTestId("chat-error-plan-off")).toHaveTextContent("Switch plan mode off");
    fireEvent.click(screen.getByTestId("chat-error-plan-off"));
    await waitFor(() => expect(screen.getByTestId("chat-error-plan-off")).toHaveTextContent("Plan mode is off"));
    expect(screen.getByTestId("chat-error-resend")).toBeEnabled();
    rerender(card({ resend: vi.fn(), canResend: () => true, planOff: null }));
    expect(tDe("error.planOff")).toBe("Plan-Modus ausschalten");
  });

  it("puts the translated sentence first and the raw detail only small below it", () => {
    renderCard(unreachable());

    expect(screen.getByTestId("chat-error-body")).toHaveTextContent("Check the Runtimes page.");
    expect(screen.getByTestId("chat-error-detail")).toHaveTextContent(
      "ECONNREFUSED: Unable to connect. Is the computer able to access the url?"
    );
    expect(screen.getByTestId("chat-error-detail").className).toContain("text-xs");
  });

  it("turn_interrupted: the sentence alone — the turn counter ('turn 4') tells the operator nothing (K3/K10)", () => {
    renderCard(interrupted());

    expect(screen.getByTestId("chat-error-code")).toHaveTextContent("Interrupted");
    expect(screen.getByTestId("chat-error-body")).toHaveTextContent(
      "The chat restarted while a reply was running. Nothing was resent automatically."
    );
    expect(screen.queryByTestId("chat-error-detail")).not.toBeInTheDocument();
    expect(screen.getByTestId("chat-error-card")).not.toHaveTextContent("turn 4");
    expect(tDe("error.turn_interrupted")).toBe("Unterbrochen");
  });

  it("process_exit during a turn: says the chat reconnects, and drops the bare turn counter", () => {
    renderCard(
      mkError({
        text: "The ACP process died — reconnecting the session.",
        error: { code: "process_exit", detail: "child exited during turn 7" },
      })
    );

    expect(screen.getByTestId("chat-error-body")).toHaveTextContent(
      "The agent process ended unexpectedly. The chat is reconnecting."
    );
    expect(screen.queryByTestId("chat-error-detail")).not.toBeInTheDocument();
    expect(tDe("error.process_exitBody")).toBe(
      "Der Agent-Prozess wurde unerwartet beendet. Der Chat verbindet sich neu." // lang-de-ok: asserts German UI text from de.json
    );
  });

  it("process_exit with the child's own error keeps that cause as small print", () => {
    renderCard(mkError({ error: { code: "process_exit", detail: "BrokenPipeError: [Errno 32] Broken pipe" } }));

    expect(screen.getByTestId("chat-error-body")).toHaveTextContent("The chat is reconnecting.");
    expect(screen.getByTestId("chat-error-detail")).toHaveTextContent("BrokenPipeError: [Errno 32] Broken pipe");
  });

  it("process_exit after a failed respawn: its own sentence (no 'reconnecting'), the exception as small print", () => {
    renderCard(
      mkError({ error: { code: "process_exit", detail: "restart failed: FileNotFoundError: omp not found" } })
    );

    expect(screen.getByTestId("chat-error-body")).toHaveTextContent(
      "The agent process ended and could not be restarted."
    );
    expect(screen.getByTestId("chat-error-body")).not.toHaveTextContent("reconnecting");
    expect(screen.getByTestId("chat-error-detail")).toHaveTextContent("FileNotFoundError: omp not found");
    expect(screen.getByTestId("chat-error-detail")).not.toHaveTextContent("restart failed");
    expect(tDe("error.process_exit_restart_failedBody")).toBe(
      "Der Agent-Prozess wurde beendet und liess sich nicht neu starten." // lang-de-ok: asserts German UI text from de.json
    );
  });

  it("clamps a long raw detail under a sentence (session_reset carries exception text up to 4000 chars)", () => {
    // jsdom measures every box as 0 px high; give the content a real height
    // so ClampedContent can see that it overflows.
    const spy = vi.spyOn(HTMLElement.prototype, "scrollHeight", "get").mockReturnValue(2000);
    try {
      const long = `RuntimeError: load failed\n${"x".repeat(3990)}`;
      renderCard(mkError({ error: { code: "session_reset", detail: long } }));

      const detail = screen.getByTestId("chat-error-detail");
      expect(detail).toHaveAttribute("data-clamped", "true");
      expect(detail.className).toContain("whitespace-pre-wrap");
      expect(screen.getByRole("button", { name: "Show more" })).toBeInTheDocument();
    } finally {
      spy.mockRestore();
    }
  });

  it("quotes the operator's text it will send — the original bubble may be in another session or far up", () => {
    // F1 of the plan review: after a model change the restart opens a NEW
    // session, so the card lands in a transcript without the operator's line.
    const { rerender, wrap } = renderCard(interrupted());

    const quote = screen.getByTestId("chat-error-retry-text");
    expect(quote).toHaveTextContent(`“${RETRY}”`);
    expect(screen.getByTestId("chat-error-card")).toContainElement(quote);

    fireEvent.click(screen.getByTestId("chat-error-resend"));
    rerender(wrap({ canResend: () => false }));
    expect(screen.getByTestId("chat-error-retry-text")).toHaveTextContent(RETRY);
  });

  it("does not quote the text on a card that offers nothing (an older card, after a reload)", () => {
    renderCard(interrupted(), { canResend: () => false });

    expect(screen.queryByTestId("chat-error-retry-text")).not.toBeInTheDocument();
    expect(screen.getByTestId("chat-error-card")).not.toHaveTextContent(RETRY);
  });

  it("[10] session_reset with detail model_missing shows the translated sentence, not the code word", () => {
    renderCard(
      mkError({
        text: "Could not restore model OLD-1 — started a new conversation.",
        error: { code: "session_reset", detail: "model_missing" },
      })
    );

    expect(screen.getByTestId("chat-error-body")).toHaveTextContent(
      "The previous conversation ran on a model that is not set up right now."
    );
    // K3: the sub-code chose the sentence — it is not printed a second time.
    expect(screen.queryByTestId("chat-error-detail")).not.toBeInTheDocument();
    expect(screen.queryByTestId("chat-error-resend")).not.toBeInTheDocument();
    expect(tDe("error.session_reset_model_missingBody")).toBe(
      "Das vorherige Gespräch lief auf einem Modell, das gerade nicht eingetragen ist." // lang-de-ok: asserts German UI text from de.json
    );
  });

  it("session_reset says only WHY — the new-conversation card above it says that one began (K3, K10)", () => {
    // Critic finding (incident 21.10.2026): amber "New conversation started
    // · the previous one is saved" and right below a red "Session restarted
    // · … a new conversation started, the old one is kept" — the same thing
    // twice, with two nouns. One noun ("conversation"), one statement each.
    renderCard(mkError({ error: { code: "session_reset", detail: "model_missing" } }));

    expect(screen.getByTestId("chat-error-code")).toHaveTextContent("Conversation not resumed");
    expect(tDe("error.session_reset")).toBe("Gespräch nicht fortgesetzt"); // lang-de-ok: asserts German UI text from de.json
    for (const key of [
      "error.session_resetBody",
      "error.session_reset_model_missingBody",
      "error.session_reset_transcript_missingBody",
    ]) {
      expect(tEn(key)).not.toMatch(/new conversation|new one|session/i);
      expect(tDe(key)).not.toMatch(/neues|Sitzung/i);
    }
  });

  it("session_reset with detail transcript_missing has its own sentence", () => {
    renderCard(mkError({ error: { code: "session_reset", detail: "transcript_missing" } }));

    expect(screen.getByTestId("chat-error-body")).toHaveTextContent(
      "The history of the previous conversation was not found."
    );
    expect(screen.queryByTestId("chat-error-detail")).not.toBeInTheDocument();
  });

  it("keeps today's layout for a code without a sentence: the detail is the text", () => {
    renderCard(mkError({ error: { code: "rpc_error", detail: "unknown config option: model" } }));

    expect(screen.queryByTestId("chat-error-body")).not.toBeInTheDocument();
    expect(screen.getByTestId("chat-error-detail")).toHaveTextContent("unknown config option: model");
  });
});

/* ── Chat elements redesign (operator 01.12.2026: "the box version is AI
   slop"). A chat error is a quiet line, no box and no border: a small red
   dot, the sentence in secondary text, "Send again" as a muted underlined
   action in the same line; the raw detail behind a small disclosure. The
   old layout B (full-width button under a hairline) is gone. */

const BUTTON_CARDS: Array<[string, () => MessageEvent]> = [
  ["interrupted", () => interrupted()],
  ["model not answering", unreachable],
];

describe("Chat error line — no box (chat elements redesign 01.12.2026)", () => {
  it("a real error is a line: no border, no fill, one 7 px dot in the error colour", () => {
    renderCard(unreachable());

    const card = screen.getByTestId("chat-error-card");
    expect(card.style.border).toBe("");
    expect(card.style.background).toBe("");
    expect(card.className).not.toMatch(/(^|\s)(rounded|border)/);
    const dot = screen.getByTestId("chat-error-dot");
    expect(dot.style.background).toBe(C.error);
    expect(dot).toHaveClass("size-1.75");
    // the label is calm secondary text, not a red pill
    const code = screen.getByTestId("chat-error-code");
    expect(code.style.color).toBe(C.textSecondary);
    expect(code.style.border).toBe("");
  });

  it.each(BUTTON_CARDS)("%s: 'Send again' is a muted underlined action in the same line, no hairline", (_name, mk) => {
    renderCard(mk());

    const button = screen.getByRole("button", { name: "Send again" });
    expect(button).toHaveAttribute("data-testid", "chat-error-resend");
    expect(button).toHaveClass("underline");
    expect(button.style.borderTop).toBe("");
    expect(button.style.color).toBe(C.textMuted);
    expect(screen.getByTestId("chat-error-line")).toContainElement(button);
  });

  it.each(BUTTON_CARDS)("%s: a finger target of 44 px on the phone (K11)", (_name, mk) => {
    renderCard(mk());
    expect(screen.getByTestId("chat-error-resend").className).toMatch(/(^|\s)min-h-11(\s|$)/);
  });

  it("after the tap it says 'Sent', locked, in the same place", () => {
    renderCard(interrupted());
    fireEvent.click(screen.getByTestId("chat-error-resend"));

    const button = screen.getByRole("button", { name: "Sent" });
    expect(button).toBeDisabled();
    expect(screen.getByTestId("chat-error-line")).toContainElement(button);
  });

  it("interrupted is no failure: a small square, no red anywhere", () => {
    renderCard(interrupted());

    const card = screen.getByTestId("chat-error-card");
    expect(card).toHaveAttribute("data-tone", "quiet");
    expect(screen.queryByTestId("chat-error-dot")).not.toBeInTheDocument();
    expect(screen.getByTestId("chat-error-square")).toBeInTheDocument();
    expect(card.innerHTML).not.toContain(C.error);
  });

  it("the raw detail sits behind a small disclosure, closed by default", () => {
    renderCard(unreachable());

    const details = screen.getByTestId("chat-error-details");
    expect(details.tagName).toBe("DETAILS");
    expect(details).not.toHaveAttribute("open");
    expect(details).toContainElement(screen.getByTestId("chat-error-detail"));
  });

  it("model not answering: the Runtimes link is a quiet underlined link below the line", () => {
    renderCard(unreachable());

    const link = screen.getByTestId("chat-error-runtimes-link");
    expect(link).toHaveClass("underline");
    expect(link.style.color).toBe(C.textMuted);
    expect(screen.getByTestId("chat-error-line")).not.toContainElement(link);
  });
});

/* ── Round-1 user test 22.10.2026 (t1 SHOULD-6, r2 S1): the old "busy" cards
   showed omp's raw English line "a turn is already running" under a German
   chip, in a triple red (frame, icon, chip) — for a state DESIGN.md calls
   info, not an error (K6/K10). Old cards stay in the history, so the card
   itself must say it right. */
describe("Chat error card — busy is information, not an error", () => {
  const busy = (detail: string | null = "a turn is already running") =>
    mkError({ uuid: "e-busy", text: "a turn is already running", error: { code: "busy", detail } });

  it("speaks the UI language and drops the raw English line (EN + DE)", () => {
    render(<ChatMessage ev={busy()} />);

    expect(screen.getByTestId("chat-error-code")).toHaveTextContent("Still working");
    expect(screen.getByTestId("chat-error-body")).toHaveTextContent(tEn("error.busyBody"));
    expect(screen.queryByTestId("chat-error-detail")).not.toBeInTheDocument();
    expect(screen.getByTestId("chat-error-card")).not.toHaveTextContent("a turn is already running");
    expect(tDe("error.busy")).toBe("Arbeitet noch");
    expect(tDe("error.busyBody")).toBe(
      "Der Agent war noch mit einer Antwort beschäftigt und hat diese Nachricht nicht angenommen." // lang-de-ok: asserts German UI text from de.json
    );
  });

  it("the same sentence without any detail, too", () => {
    render(<ChatMessage ev={busy(null)} />);
    expect(screen.getByTestId("chat-error-body")).toHaveTextContent(tEn("error.busyBody"));
    expect(screen.getByTestId("chat-error-card")).not.toHaveTextContent("a turn is already running");
  });

  it("is drawn neutral: no red anywhere — one info colour at the dot (K6)", () => {
    render(<ChatMessage ev={busy()} />);

    const card = screen.getByTestId("chat-error-card");
    expect(card).toHaveAttribute("data-tone", "info");
    expect(card.innerHTML).not.toContain(C.error);
    expect(screen.getByTestId("chat-error-dot").style.background).toBe(C.info);
    expect(screen.getByTestId("chat-error-code").style.color).not.toBe(STATUS_TEXT.error);
  });

  it("a real error keeps its red frame", () => {
    render(<ChatMessage ev={mkError()} />);
    expect(screen.getByTestId("chat-error-card")).toHaveAttribute("data-tone", "error");
  });

  it("a failed seal check (ADR-110 PR 5) shows the sentence of its case, in both languages", () => {
    render(
      <ChatMessage
        ev={mkError({ text: "seal_failed: harness", error: { code: "seal_failed", detail: "harness" } })}
      />
    );
    expect(screen.getByTestId("chat-error-card")).toHaveAttribute("data-code", "seal_failed");
    expect(screen.getByTestId("chat-error-line")).toHaveTextContent("Seal check failed");
    expect(screen.getByTestId("chat-error-body")).toHaveTextContent("tool gate did not read back");
    expect(tDe("error.seal_failed")).toBe(de.chat.error.seal_failed);
    expect(tDe("error.seal_failed")).not.toBe(tEn("error.seal_failed"));
    for (const c of [
      "interfaces", "sockets", "socket_files", "mounts", "canaries", "matrix",
      "guard_health", "harness", "connect", "config", "forwarder", "outside",
    ]) {
      expect(tEn(`error.seal_failed_${c}Body`)).not.toContain("error.");
      expect(tDe(`error.seal_failed_${c}Body`)).not.toContain("error.");
    }
  });
});

describe("a refusal of the model", () => {
  const refused = (refusal: "access" | "limit" | "request" | undefined, more = {}) =>
    mkError({ error: { code: "provider_error", detail: "4xx The provider's own line.", refusal, ...more } });

  it.each([
    ["access", "The model refused access", "key or the sign-in"],
    ["limit", "Too many requests", "choose another model"],
    ["request", "The model refused this request", "hardly help"],
  ] as const)("%s says what a person can do, and the provider's line stays below", (kind, headline, advice) => {
    render(<ChatMessage ev={refused(kind)} />);
    expect(screen.getByTestId("chat-error-code")).toHaveTextContent(headline);
    expect(screen.getByTestId("chat-error-body")).toHaveTextContent(advice);
    expect(screen.getByTestId("chat-error-detail")).toHaveTextContent("The provider's own line.");
    const link = screen.queryByTestId("chat-error-keys-link");
    if (kind === "access") expect(link).toHaveAttribute("href", "/settings?section=apikeys");
    else expect(link).not.toBeInTheDocument();
  });

  it("without a status it is as before", () => {
    render(<ChatMessage ev={refused(undefined)} />);
    expect(screen.getByTestId("chat-error-code")).toHaveTextContent("Provider error");
    expect(screen.queryByTestId("chat-error-body")).not.toBeInTheDocument();
  });

  it.each([true, undefined])("says before the tap that steps had run already: %s", (ran) => {
    render(
      <ChatResendContext.Provider value={{ resend: () => {}, canResend: () => true }}>
        <ChatMessage ev={refused("request", { retryText: "do it", ran })} />
      </ChatResendContext.Provider>,
    );
    expect(screen.getByTestId("chat-error-resend")).toBeEnabled();
    const hint = screen.queryByTestId("chat-error-ran");
    if (ran) expect(hint).toHaveTextContent("can happen a second time");
    else expect(hint).not.toBeInTheDocument();
  });
});
