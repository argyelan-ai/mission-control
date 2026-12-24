/**
 * Composer — Task B4 vitest.
 */
import { describe, it, expect, vi, beforeEach, afterEach } from "vitest";
import { fireEvent, render, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { Composer, effortReasonText } from "./Composer";
import { isStatusUnknown } from "./StatusLine";
import type { ChatAttachment, StateEvent, UsageEvent } from "@/lib/chatTypes";
import { C, STATUS } from "@/lib/colors";
import { api } from "@/lib/api";
import { notify } from "@/lib/notify";
import { fetchChatFiles } from "./composer/chatFiles";
import en from "../../../messages/en.json";
import claudeSlashCommands from "./__fixtures__/claudeSlashCommands.json";

// Round-2 Q2: the effort menu says the same word per level as the bench —
// common.effortLevel ("High", not the raw "high").
const word = (level: string) =>
  (en.common.effortLevel as Record<string, string>)[level] ?? level;

// Tokens are CSS variables (ADR-087): jsdom keeps the specified inline value,
// so assertions compare against the token from lib/colors.ts directly.

// The effort chip talks to the backend directly (it is the only control in the
// composer that does), so both the client and the toast helper are stubbed.
vi.mock("@/lib/api", () => ({
  api: { chat: { setEffort: vi.fn(), uploadAttachment: vi.fn() } },
}));
// The "@" file mention asks the backend for the chat folder's files.
vi.mock("./composer/chatFiles", () => ({ fetchChatFiles: vi.fn() }));
vi.mock("@/lib/notify", () => ({
  notify: { error: vi.fn(), success: vi.fn(), info: vi.fn(), warning: vi.fn() },
}));

const mockSetEffort = vi.mocked(api.chat.setEffort);
const mockUpload = vi.mocked(api.chat.uploadAttachment);
const mockNotifyError = vi.mocked(notify.error);
const mockNotifyInfo = vi.mocked(notify.info);

function mkUsage(overrides: Partial<UsageEvent> = {}): UsageEvent {
  return {
    kind: "usage",
    uuid: "u1",
    ts: "2026-08-15T10:00:00Z",
    inputTokens: 50_000,
    outputTokens: 1_200,
    model: "claude-sonnet-4-6",
    effort: null,
    contextWindow: 200_000,
    ...overrides,
  };
}

function mkState(status: StateEvent["status"]): StateEvent {
  return { kind: "state", status, prompt: null };
}

describe("Composer", () => {
  it("renders the live-voice slot directly before the send button, and nothing without it", () => {
    const { rerender } = render(
      <Composer agentId="a1" usage={null} state={mkState("idle")} onSend={vi.fn()} onStop={vi.fn()} voiceSlot={<button data-testid="mic-slot">mic</button>} />,
    );
    const mic = screen.getByTestId("mic-slot");
    // The slot sits in a hit-area wrapper (user test 21.11.2026, K11).
    expect(mic.parentElement!.nextElementSibling).toBe(screen.getByTestId("send-button"));
    rerender(<Composer agentId="a1" usage={null} state={mkState("idle")} onSend={vi.fn()} onStop={vi.fn()} />);
    expect(screen.queryByTestId("mic-slot")).toBeNull();
  });

  beforeEach(() => {
    vi.clearAllMocks();
    mockSetEffort.mockResolvedValue(undefined);
  });

  it("sends the typed text on Enter and clears the textarea", async () => {
    const user = userEvent.setup();
    const onSend = vi.fn();
    render(
      <Composer agentId="a1" usage={null} state={null} onSend={onSend} onStop={vi.fn()} />
    );
    const textarea = screen.getByPlaceholderText(/Message the agent/);
    await user.type(textarea, "hallo agent{Enter}");
    expect(onSend).toHaveBeenCalledWith("hallo agent");
    expect(textarea).toHaveValue("");
  });

  it("does not send on Shift+Enter and inserts a newline instead", async () => {
    const user = userEvent.setup();
    const onSend = vi.fn();
    render(
      <Composer agentId="a1" usage={null} state={null} onSend={onSend} onStop={vi.fn()} />
    );
    const textarea = screen.getByPlaceholderText(/Message the agent/);
    await user.type(textarea, "zeile1{Shift>}{Enter}{/Shift}zeile2");
    expect(onSend).not.toHaveBeenCalled();
    expect(textarea).toHaveValue("zeile1\nzeile2");
  });

  it("does not send an empty or whitespace-only message", async () => {
    const user = userEvent.setup();
    const onSend = vi.fn();
    render(
      <Composer agentId="a1" usage={null} state={null} onSend={onSend} onStop={vi.fn()} />
    );
    const textarea = screen.getByPlaceholderText(/Message the agent/);
    await user.type(textarea, "   {Enter}");
    expect(onSend).not.toHaveBeenCalled();
  });

  it("shows the prominent Stop button while state.status is working", () => {
    const { rerender } = render(
      <Composer agentId="a1" usage={null} state={mkState("idle")} onSend={vi.fn()} onStop={vi.fn()} />
    );
    expect(screen.queryByTestId("stop-button-prominent")).not.toBeInTheDocument();

    rerender(
      <Composer agentId="a1" usage={null} state={mkState("working")} onSend={vi.fn()} onStop={vi.fn()} />
    );
    expect(screen.getByTestId("stop-button-prominent")).toBeInTheDocument();
    expect(screen.queryByTestId("stop-button-quiet")).not.toBeInTheDocument();
  });

  // ── One morphing primary button (operator ruling) ─────────────────────────
  // Replaces the earlier two-button layout: a single control at a fixed spot,
  // so whatever sits under the cursor is always "the thing to do next".
  //
  // Stop appears whenever working cannot be DISPROVED and there is nothing to
  // send: confirmed "working", or a pane the probe couldn't classify at all.
  //

  it("morphs to Stop while the agent works and the input is empty", () => {
    render(<Composer agentId="a1" usage={null} state={mkState("working")} onSend={vi.fn()} onStop={vi.fn()} />);
    expect(screen.getByTestId("stop-button-prominent")).toBeInTheDocument();
    expect(screen.queryByTestId("send-button")).not.toBeInTheDocument();
  });

  it("morphs back to Send as soon as there is text, even mid-turn", async () => {
    const user = userEvent.setup();
    render(<Composer agentId="a1" usage={null} state={mkState("working")} onSend={vi.fn()} onStop={vi.fn()} />);
    await user.type(screen.getByPlaceholderText(/Message the agent/), "stopp mal, mach lieber X");

    // Steering a working agent with a normal message is the point — the same
    // thing the terminal allows.
    expect(screen.getByTestId("send-button")).toBeEnabled();
    expect(screen.queryByTestId("stop-button-prominent")).not.toBeInTheDocument();
  });

  it("takes a prefill into the textarea when the parent hands one over", () => {
    const { rerender } = render(
      <Composer agentId="a1" usage={null} state={mkState("working")} onSend={vi.fn()} onStop={vi.fn()} />
    );
    rerender(
      <Composer
        agentId="a1"
        usage={null}
        state={mkState("working")}
        onSend={vi.fn()}
        onStop={vi.fn()}
        prefill={{ text: "do X afterwards as well", at: 1 }}
      />
    );
    expect(screen.getByPlaceholderText(/Message the agent/)).toHaveValue("do X afterwards as well");
  });

  it("shows a disabled ghost Send when the agent is idle and the input is empty", () => {
    render(<Composer agentId="a1" usage={null} state={mkState("idle")} onSend={vi.fn()} onStop={vi.fn()} />);
    const send = screen.getByTestId("send-button");
    expect(send).toBeDisabled();
    expect(send.style.backgroundColor).toBe("transparent");
    expect(screen.queryByTestId("stop-button-prominent")).not.toBeInTheDocument();
  });

  it("shows Stop on an unclassifiable pane, since working cannot be disproved", () => {
    render(<Composer agentId="a1" usage={null} state={mkState("unknown")} onSend={vi.fn()} onStop={vi.fn()} />);
    const stop = screen.getByTestId("stop-button-prominent");
    expect(stop).toHaveAttribute("data-reason", "unknown");
    expect(screen.queryByTestId("send-button")).not.toBeInTheDocument();
  });

  it("does not pulse the unknown-pane Stop — the pulse claims live activity", () => {
    render(<Composer agentId="a1" usage={null} state={mkState("unknown")} onSend={vi.fn()} onStop={vi.fn()} />);
    expect(screen.getByTestId("stop-button-prominent").className).not.toContain("animate-pulse");
  });

  it("pulses the Stop only when the probe confirmed working", () => {
    render(<Composer agentId="a1" usage={null} state={mkState("working")} onSend={vi.fn()} onStop={vi.fn()} />);
    const stop = screen.getByTestId("stop-button-prominent");
    expect(stop.className).toContain("animate-pulse");
    expect(stop).toHaveAttribute("data-reason", "working");
  });

  // User test 21.11.2026 (operator pictures): Boss read "Bereit" in the
  // header and the status line, and the button next to it was a Stop. The
  // button now follows the same state the status line shows — Stop only
  // while working or when the status is unknown, for every agent.
  it("an idle agent whose pane cannot be read shows the send arrow, as its status line says Ready", () => {
    render(
      <Composer agentId="a1" usage={null} state={mkState("idle")} onSend={vi.fn()} onStop={vi.fn()} paneObservable={false} />
    );
    expect(screen.getByTestId("send-button")).toBeDisabled();
    expect(screen.queryByTestId("stop-button-prominent")).not.toBeInTheDocument();
  });

  it("an unobservable agent that works still gets the Stop", async () => {
    const user = userEvent.setup();
    const onStop = vi.fn();
    render(
      <Composer agentId="a1" usage={null} state={mkState("working")} onSend={vi.fn()} onStop={onStop} paneObservable={false} />
    );
    await user.click(screen.getByTestId("stop-button-prominent"));
    expect(onStop).toHaveBeenCalledTimes(1);
  });

  it("Stop on an unknown status agrees with the status line's 'Status unknown'", () => {
    const state = mkState("unknown");
    expect(isStatusUnknown(state)).toBe(true);
    expect(isStatusUnknown(mkState("idle"))).toBe(false);
    // Before the first probe tick nothing is unknown yet — no Stop flash.
    expect(isStatusUnknown(null)).toBe(false);
    render(<Composer agentId="a1" usage={null} state={state} onSend={vi.fn()} onStop={vi.fn()} paneObservable={false} />);
    expect(screen.getByTestId("stop-button-prominent")).toHaveAttribute("data-reason", "unknown");
  });

  it("does NOT change readable agents: idle cli-bridge keeps the ghost Send", () => {
    // Sabotage counter-check for the fix: paneObservable=true (default) must behave
    // exactly as before, otherwise we would have enabled the stop app-wide.
    render(
      <Composer agentId="a1" usage={null} state={mkState("idle")} onSend={vi.fn()} onStop={vi.fn()} paneObservable />
    );
    expect(screen.getByTestId("send-button")).toBeDisabled();
    expect(screen.queryByTestId("stop-button-prominent")).not.toBeInTheDocument();
  });

  it("still yields to Send once there is text on an unknown pane", async () => {
    const user = userEvent.setup();
    render(<Composer agentId="a1" usage={null} state={mkState("unknown")} onSend={vi.fn()} onStop={vi.fn()} />);
    await user.type(screen.getByPlaceholderText(/Message the agent/), "bist du da?");

    expect(screen.getByTestId("send-button")).toBeEnabled();
    expect(screen.queryByTestId("stop-button-prominent")).not.toBeInTheDocument();
  });

  it("shows the ghost Send, not a Stop, before the first probe tick lands", () => {
    // `state === null` is a loading moment, not an unreadable pane — treating
    // it as unknown would flash a Stop on every mount.
    render(<Composer agentId="a1" usage={null} state={null} onSend={vi.fn()} onStop={vi.fn()} />);
    expect(screen.getByTestId("send-button")).toBeDisabled();
    expect(screen.queryByTestId("stop-button-prominent")).not.toBeInTheDocument();
  });

  it("keeps an ended session buttonless even on an unknown pane", () => {
    render(
      <Composer
        agentId="a1"
        usage={null}
        state={mkState("unknown")}
        sessionLive={false}
        onSend={vi.fn()}
        onStop={vi.fn()}
      />
    );
    expect(screen.queryByTestId("stop-button-prominent")).not.toBeInTheDocument();
    expect(screen.queryByTestId("send-button")).not.toBeInTheDocument();
  });

  it("calls onStop from the unknown-pane Stop", async () => {
    const user = userEvent.setup();
    const onStop = vi.fn();
    render(<Composer agentId="a1" usage={null} state={mkState("unknown")} onSend={vi.fn()} onStop={onStop} />);
    await user.click(screen.getByTestId("stop-button-prominent"));
    expect(onStop).toHaveBeenCalledTimes(1);
  });

  it("sends while the agent works when Enter is pressed", async () => {
    const user = userEvent.setup();
    const onSend = vi.fn();
    render(<Composer agentId="a1" usage={null} state={mkState("working")} onSend={onSend} onStop={vi.fn()} />);
    await user.type(screen.getByPlaceholderText(/Message the agent/), "also in the middle of a turn{Enter}");

    // Wave-review M-9 was the mismatch between a hidden button and a working
    // Enter; both paths now agree.
    expect(onSend).toHaveBeenCalledWith("also in the middle of a turn");
  });

  it('keeps the "Interrupt (ESC)" tooltip on the Stop face', () => {
    render(<Composer agentId="a1" usage={null} state={mkState("working")} onSend={vi.fn()} onStop={vi.fn()} />);
    expect(screen.getByTestId("stop-button-prominent")).toHaveAttribute("title", "Interrupt (ESC)");
  });

  it("hides the Stop button entirely when sessionLive is false, even while working", () => {
    render(
      <Composer agentId="a1" usage={null} state={mkState("working")} sessionLive={false} onSend={vi.fn()} onStop={vi.fn()} />
    );
    expect(screen.queryByTestId("stop-button-prominent")).not.toBeInTheDocument();
    // Nor a Send: nothing can reach a session that has ended.
    expect(screen.queryByTestId("send-button")).not.toBeInTheDocument();
  });

  it("hides the Stop button entirely when sessionLive is false and idle", () => {
    render(
      <Composer agentId="a1" usage={null} state={mkState("idle")} sessionLive={false} onSend={vi.fn()} onStop={vi.fn()} />
    );
    expect(screen.queryByTestId("stop-button-prominent")).not.toBeInTheDocument();
    // Nor a Send: nothing can reach a session that has ended.
    expect(screen.queryByTestId("send-button")).not.toBeInTheDocument();
  });

  it("calls onStop when the prominent Stop button is clicked", async () => {
    const user = userEvent.setup();
    const onStop = vi.fn();
    render(
      <Composer agentId="a1" usage={null} state={mkState("working")} onSend={vi.fn()} onStop={onStop} />
    );
    await user.click(screen.getByTestId("stop-button-prominent"));
    expect(onStop).toHaveBeenCalledTimes(1);
  });


  it("shows the transcript-truth model from usage, not an optimistic guess", () => {
    render(
      <Composer agentId="a1" usage={mkUsage({ model: "claude-opus-4-7" })} state={null} onSend={vi.fn()} onStop={vi.fn()} />
    );
    expect(screen.getByText("claude-opus-4-7")).toBeInTheDocument();
  });

  it('shows "—" for the model chip when there is no usage yet', () => {
    render(<Composer agentId="a1" usage={null} state={null} onSend={vi.fn()} onStop={vi.fn()} />);
    expect(screen.getByText("—")).toBeInTheDocument();
  });

  it("sends /model sonnet when Sonnet is picked from the model dropdown", async () => {
    const user = userEvent.setup();
    const onSend = vi.fn();
    render(
      <Composer agentId="a1" usage={mkUsage()} state={null} onSend={onSend} onStop={vi.fn()} />
    );
    await user.click(screen.getByRole("button", { name: /claude-sonnet-4-6/ }));
    await user.click(screen.getByText("Sonnet"));
    expect(onSend).toHaveBeenCalledWith("/model sonnet");
  });

  // ── Model switcher: context window per model ──────────────────────────────

  describe("reported model options", () => {
    const modelRow = (name: string) =>
      screen.getByRole("option", { name: new RegExp(`^${name}`, "i") });

    it("shows each model's context window, right-aligned and muted", async () => {
      const user = userEvent.setup();
      render(
        <Composer
          agentId="a1"
          usage={mkUsage({ model: "sonnet" })}
          capabilities={{
            effortLevels: [],
            canSwitchEffort: false,
            modelOptions: [
              { command: "sonnet", label: "Sonnet", contextWindow: 200_000 },
              { command: "opus", label: "Opus", contextWindow: 1_000_000 },
            ],
          }}
          state={null}
          onSend={vi.fn()}
          onStop={vi.fn()}
        />
      );
      await user.click(screen.getByRole("button", { name: /sonnet/i }));

      expect(modelRow("Sonnet")).toHaveTextContent("200k");
      expect(modelRow("Opus")).toHaveTextContent("1M");
    });

    it("shows no suffix for a model whose window the harness doesn't know", async () => {
      const user = userEvent.setup();
      render(
        <Composer
          agentId="a1"
          usage={mkUsage({ model: "custom" })}
          capabilities={{
            effortLevels: [],
            canSwitchEffort: false,
            // null and a nonsense value must both mean "say nothing" — an
            // invented number here would be worse than no number.
            modelOptions: [
              { command: "custom", label: "Custom", contextWindow: null },
              { command: "broken", label: "Broken", contextWindow: 0 },
            ],
          }}
          state={null}
          onSend={vi.fn()}
          onStop={vi.fn()}
        />
      );
      await user.click(screen.getByRole("button", { name: /custom/i }));

      expect(modelRow("Custom").textContent?.trim()).toBe("Custom");
      expect(modelRow("Broken").textContent?.trim()).toBe("Broken");
    });

    // ACP agents (omp): the option is provider-qualified ("mc-openai/X"), the
    // usage event names the bare model ("X"), and the label is a real model
    // id — no longer the short "MC model" placeholder (live 19.10.2026).
    const ACP_CAPS = {
      effortLevels: [],
      canSwitchEffort: false,
      modelOptions: [
        { command: "mc-openai/GLM-5.3-Flash-EXL3-very-long", label: "GLM-5.3-Flash-EXL3-very-long", contextWindow: null },
        { command: "mc-openai/Qwen3.8-27B", label: "Qwen3.8-27B", contextWindow: null },
      ],
      model: "mc-openai/GLM-5.3-Flash-EXL3-very-long",
    };

    it("marks the running model when usage names it without its provider", async () => {
      const user = userEvent.setup();
      render(
        <Composer agentId="a1" usage={mkUsage({ model: "GLM-5.3-Flash-EXL3-very-long" })}
          capabilities={ACP_CAPS} state={null} onSend={vi.fn()} onStop={vi.fn()} />
      );
      await user.click(screen.getByTestId("model-chip"));
      expect(modelRow("GLM-5.3")).toHaveAttribute("aria-selected", "true");
      expect(modelRow("Qwen3.8")).toHaveAttribute("aria-selected", "false");
    });

    it("never takes a provider-less name as a match for a different model", async () => {
      const user = userEvent.setup();
      render(
        <Composer agentId="a1" usage={mkUsage({ model: "27B" })}
          capabilities={ACP_CAPS} state={null} onSend={vi.fn()} onStop={vi.fn()} />
      );
      await user.click(screen.getByTestId("model-chip"));
      expect(modelRow("Qwen3.8")).toHaveAttribute("aria-selected", "false");
    });

    it("sizes the list to real model names and keeps the full name in the tooltip", async () => {
      const user = userEvent.setup();
      render(
        <Composer agentId="a1" usage={null} capabilities={ACP_CAPS} state={null} onSend={vi.fn()} onStop={vi.fn()} />
      );
      await user.click(screen.getByTestId("model-chip"));
      const list = screen.getByRole("listbox");
      expect(list.className).toContain("w-max");
      expect(list.className).toContain("max-w-72");
      expect(list.className).not.toMatch(/(^|\s)w-36(\s|$)/);
      expect(modelRow("GLM-5.3")).toHaveAttribute("title", "GLM-5.3-Flash-EXL3-very-long");
    });

    it("sends the reported command, not the label", async () => {
      const onSend = vi.fn();
      const user = userEvent.setup();
      render(
        <Composer
          agentId="a1"
          usage={mkUsage({ model: "sonnet" })}
          capabilities={{
            effortLevels: [],
            canSwitchEffort: false,
            modelOptions: [{ command: "opus-5", label: "Opus 5", contextWindow: 1_000_000 }],
          }}
          state={null}
          onSend={onSend}
          onStop={vi.fn()}
        />
      );
      await user.click(screen.getByRole("button", { name: /sonnet/i }));
      await user.click(modelRow("Opus 5"));

      expect(onSend).toHaveBeenCalledWith("/model opus-5");
    });

    it("keeps the static list without any sizes when the field is absent", async () => {
      const user = userEvent.setup();
      render(
        <Composer agentId="a1" usage={mkUsage()} state={null} onSend={vi.fn()} onStop={vi.fn()} />
      );
      await user.click(screen.getByRole("button", { name: /claude-sonnet-4-6/ }));

      // Static entries carry no window — the frontend keeps no model→size map,
      // because such a map is wrong the day a new model ships.
      expect(modelRow("Sonnet").textContent?.trim()).toBe("Sonnet");
      expect(modelRow("Opus").textContent?.trim()).toBe("Opus");
    });
  });

  // ── Context ring → breakdown popover ──────────────────────────────────────

  it("opens the context breakdown when the ring is clicked", async () => {
    const user = userEvent.setup();
    render(
      <Composer
        agentId="a1"
        usage={mkUsage({
          components: { input: 10_000, cacheRead: 38_000, cacheCreation: 2_000, output: 1_000 },
        })}
        state={null}
        onSend={vi.fn()}
        onStop={vi.fn()}
      />
    );
    expect(screen.queryByTestId("context-panel")).not.toBeInTheDocument();

    const trigger = screen.getByRole("button", { name: /^Chat context: \d+% used$/ });
    expect(trigger).toHaveAttribute("aria-expanded", "false");
    await user.click(trigger);

    expect(screen.getByTestId("context-panel")).toBeInTheDocument();
    expect(trigger).toHaveAttribute("aria-expanded", "true");
    expect(screen.getByTestId("context-row-cacheRead")).toHaveTextContent("Cache read");
  });

  it("puts the fill percentage in the trigger's accessible name, and keeps it current", () => {
    // A `role="progressbar"` nested inside a button is unreachable — the
    // button's own name is what gets announced, so the figure must live there.
    const { rerender } = render(
      <Composer agentId="a1" usage={mkUsage({ usedPct: 15 })} state={null} onSend={vi.fn()} onStop={vi.fn()} />
    );
    expect(screen.getByRole("button", { name: "Chat context: 15% used" })).toBeInTheDocument();

    rerender(
      <Composer agentId="a1" usage={mkUsage({ usedPct: 92 })} state={null} onSend={vi.fn()} onStop={vi.fn()} />
    );
    expect(screen.getByRole("button", { name: "Chat context: 92% used" })).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "Chat context: 15% used" })).not.toBeInTheDocument();
  });

  it("keeps the ring itself a progressbar with its tooltip (quick glance stays)", () => {
    render(<Composer agentId="a1" usage={mkUsage()} state={null} onSend={vi.fn()} onStop={vi.fn()} />);
    const ring = screen.getByTestId("context-ring");
    expect(ring).toHaveAttribute("role", "progressbar");
    expect(ring).toHaveAttribute("title");
  });

  it("names the prompt cache hit rate in the ring tooltip when the harness reports one", () => {
    render(
      <Composer
        agentId="a1"
        usage={mkUsage({
          components: { input: 10_000, cacheRead: 38_000, cacheCreation: 2_000, output: 1_000 },
        })}
        state={null}
        onSend={vi.fn()}
        onStop={vi.fn()}
      />
    );
    // 38,000 / (38,000 + 10,000) = 79% — the local-GLM-via-omp case this is for.
    expect(screen.getByTestId("context-ring")).toHaveAttribute("title", expect.stringContaining("Cache"));
    expect(screen.getByTestId("context-ring")).toHaveAttribute("title", expect.stringContaining("79"));
  });

  it("leaves the cache rate out of the tooltip when the harness has no breakdown", () => {
    render(<Composer agentId="a1" usage={mkUsage({ components: undefined })} state={null} onSend={vi.fn()} onStop={vi.fn()} />);
    expect(screen.getByTestId("context-ring")).not.toHaveAttribute("title", expect.stringContaining("Cache"));
  });

  it("names the cache hit rate for an omp ACP agent (components is null — no window breakdown — but the backend still computed a per-turn rate; see acp_chat_events.py)", () => {
    render(
      <Composer
        agentId="a1"
        usage={mkUsage({ components: null, cacheHitRate: 0.9 })}
        state={null}
        onSend={vi.fn()}
        onStop={vi.fn()}
      />
    );
    expect(screen.getByTestId("context-ring")).toHaveAttribute("title", expect.stringContaining("Cache"));
    expect(screen.getByTestId("context-ring")).toHaveAttribute("title", expect.stringContaining("90"));
  });

  it("does not offer the breakdown when there is no usage to break down", () => {
    render(<Composer agentId="a1" usage={null} state={null} onSend={vi.fn()} onStop={vi.fn()} />);
    expect(screen.queryByRole("button", { name: /Kontext:/ })).not.toBeInTheDocument();
  });

  it("keeps the send button a ghost outline until there is something to send", async () => {
    const user = userEvent.setup();
    render(<Composer agentId="a1" usage={null} state={null} onSend={vi.fn()} onStop={vi.fn()} />);
    const send = screen.getByRole("button", { name: "Send" });
    // The accent means "this is the action" — there is no action yet.
    expect(send).toBeDisabled();
    expect(send).toHaveAttribute("data-empty", "true");
    expect(send.style.backgroundColor).toBe("transparent");

    await user.type(screen.getByPlaceholderText(/Message the agent/), "los");
    expect(send).toBeEnabled();
    expect(send).toHaveAttribute("data-empty", "false");
    expect(send.style.backgroundColor).not.toBe("transparent");
  });

  // ── Focus + resting height (operator taste round 2) ───────────────────────

  it("marks focus with a neutral border step, never a bright frame", async () => {
    const user = userEvent.setup();
    render(<Composer agentId="a1" usage={null} state={null} onSend={vi.fn()} onStop={vi.fn()} />);
    const textarea = screen.getByPlaceholderText(/Message the agent/);
    const pill = textarea.parentElement as HTMLElement;

    expect(pill.style.border).toContain(C.border);

    await user.click(textarea);
    // Neutral grey frame (text-muted, 4.6:1 against the pill) — perceivable,
    // but not the near-white 2px offset halo the global :focus-visible rule
    // drew before. No accent tint anywhere, and no ring at all.
    // Compare against the token itself (a var() name) — a hex literal here
    // would make the negative assertion vacuously true.
    expect(pill.style.border).toContain(C.textMuted);
    expect(pill.style.border).not.toContain(C.accent);
    expect(pill.style.boxShadow).toBe("");
    // The app-wide accent outline is suppressed here on purpose: on a textarea
    // it fires for plain mouse clicks too, which is what produced the frame.
    expect(textarea.className).toContain("focus-visible:outline-none");
  });

  it("gives the input two lines of room at rest without breaking autogrow", () => {
    render(<Composer agentId="a1" usage={null} state={null} onSend={vi.fn()} onStop={vi.fn()} />);
    const textarea = screen.getByPlaceholderText(/Message the agent/) as HTMLTextAreaElement;
    // 2 rows floor, 8 rows ceiling — the ceiling is what autogrow stops at.
    expect(textarea.style.minHeight).toBe("44px");
    expect(textarea.style.maxHeight).toBe("176px");
  });

  it("lifts the pill above the island tone instead of sinking below it", () => {
    render(<Composer agentId="a1" usage={null} state={null} onSend={vi.fn()} onStop={vi.fn()} />);
    const pill = screen.getByPlaceholderText(/Message the agent/).parentElement as HTMLElement;
    // Panels are bg-surface now, so a bg-surface pill would disappear into them.
    expect(pill.style.backgroundColor).toBe(C.bgElevated);
  });

  // Regression: the mobile stack keeps the off-screen pane mounted with
  // `display: none`. There the textarea measures scrollHeight 0, and writing
  // that back pinned the input to its padding height (12px) for good — the
  // auto-grow effect only re-runs on `text`. Leaving the height unset keeps the
  // natural rows=1 box. jsdom reports 0 for every metric, so it stands in for
  // the hidden case exactly.
  it("does not pin the textarea height while the element cannot be measured", () => {
    render(<Composer agentId="a1" usage={null} state={null} onSend={vi.fn()} onStop={vi.fn()} />);
    const textarea = screen.getByPlaceholderText(/Message the agent/) as HTMLTextAreaElement;
    expect(textarea.style.height).toBe("");
  });

  it("reports the model dropdown's open state to assistive tech", async () => {
    const user = userEvent.setup();
    render(<Composer agentId="a1" usage={mkUsage()} state={null} onSend={vi.fn()} onStop={vi.fn()} />);
    const trigger = screen.getByRole("button", { name: /claude-sonnet-4-6/ });
    expect(trigger).toHaveAttribute("aria-expanded", "false");

    await user.click(trigger);
    expect(trigger).toHaveAttribute("aria-expanded", "true");
  });

  it("marks the running model as the selected option in the dropdown", async () => {
    const user = userEvent.setup();
    // CLAUDE_MODELS entries are short names ("sonnet"); the running model here
    // is one of them so the list can show which one is live.
    render(
      <Composer agentId="a1" usage={mkUsage({ model: "sonnet" })} state={null} onSend={vi.fn()} onStop={vi.fn()} />
    );
    await user.click(screen.getByRole("button", { name: /sonnet/i }));
    expect(screen.getByRole("option", { name: "Sonnet" })).toHaveAttribute("aria-selected", "true");
    expect(screen.getByRole("option", { name: "Opus" })).toHaveAttribute("aria-selected", "false");
  });

  it("only shows the effort chip when usage.effort is present", () => {
    const { rerender } = render(
      <Composer agentId="a1" usage={mkUsage({ effort: null })} state={null} onSend={vi.fn()} onStop={vi.fn()} />
    );
    expect(screen.queryByText("High")).not.toBeInTheDocument();

    rerender(
      <Composer agentId="a1" usage={mkUsage({ effort: "high" })} state={null} onSend={vi.fn()} onStop={vi.fn()} />
    );
    expect(screen.getByText("High")).toBeInTheDocument();
  });

  // ── Effort switching ──────────────────────────────────────────────────────

  describe("foreign-CLI shape (kimi/omp): explicitly empty capabilities", () => {
    const FOREIGN = { effortLevels: [], canSwitchEffort: false, slashCommands: [], modelOptions: [], model: null, effort: null };

    it("shows a read-only model label instead of a dropdown of Claude aliases", () => {
      render(
        <Composer agentId="a1" usage={mkUsage({ model: "kimi-code/k3", effort: null })} capabilities={FOREIGN} state={null} onSend={vi.fn()} onStop={vi.fn()} />
      );
      // Short name on the chip (user test 21.11.2026), full id in the tooltip.
      expect(screen.getByTestId("model-chip-static")).toHaveTextContent(/^k3$/);
      expect(screen.getByTestId("model-chip-static")).toHaveAttribute("title", "kimi-code/k3");
      expect(screen.queryByRole("button", { name: /kimi-code/ })).not.toBeInTheDocument();
    });

    it("a further chat without a session model names the chat's own model, never \"—\" (operator finding 29.11.2026)", () => {
      // The record stream of a further chat carries no usage and no
      // capabilities; the pair's model comes from MC (record row / agent).
      render(
        <Composer agentId="a1" usage={null} capabilities={null} boundModel="GLM-5.3-Flash-EXL3" boxName="Box A" modelReadOnly state={null} onSend={vi.fn()} onStop={vi.fn()} />
      );
      const chip = screen.getByTestId("model-chip-static");
      expect(chip).toHaveTextContent(/^GLM-5.3-Flash-EXL3$/);
      // The box lives in the tooltip — the line under the composer is gone.
      expect(chip).toHaveAttribute("title", "GLM-5.3-Flash-EXL3 · Box A");
      // No dropdown of Claude aliases in a chat that reports no model list:
      // a pick would type "/model …" into the wrong harness.
      expect(screen.queryByTestId("model-chip")).toBeNull();
    });

    it("the session's own model still wins over the bound one", () => {
      render(
        <Composer agentId="a1" usage={mkUsage({ model: "kimi-code/k3", effort: null })} capabilities={FOREIGN} boundModel="other" state={null} onSend={vi.fn()} onStop={vi.fn()} />
      );
      expect(screen.getByTestId("model-chip-static")).toHaveTextContent(/^k3$/);
    });

    it("keeps a long model name on one line (truncated, full name in the tooltip)", () => {
      // P3 live finding at 390 px: next to context ring + mode chip the
      // model chip wrapped onto two lines.
      const long = "mc-openai/GLM-5.3-Flash-EXL3-very-long-model-name";
      render(
        <Composer agentId="a1" usage={mkUsage({ model: long, effort: null })} capabilities={FOREIGN} state={null} onSend={vi.fn()} onStop={vi.fn()} />
      );
      const chip = screen.getByTestId("model-chip-static");
      expect(chip.className).toContain("whitespace-nowrap");
      expect(chip.className).toContain("max-w-full");
      expect(chip).toHaveAttribute("title", long);
      expect(chip.querySelector(".truncate")).toHaveTextContent("GLM-5.3-Flash-EXL3-very-long-model-name");
      // The chip is the one part of the row that gives way (min-w-0): a long
      // name cuts, it never pushes Send off a 390 px screen.
      expect(chip.parentElement!.className).toContain("min-w-0");
      expect(chip.parentElement!.className).not.toContain("shrink-0");
      expect(chip.parentElement!.className).toContain("max-w-40");
    });

    it("offers no slash palette — Claude builtins would be a false promise", async () => {
      const user = userEvent.setup();
      render(
        <Composer agentId="a1" usage={null} capabilities={FOREIGN} state={null} onSend={vi.fn()} onStop={vi.fn()} />
      );
      await user.type(screen.getByPlaceholderText(/Message the agent/), "/");
      expect(screen.queryByTestId("slash-palette")).not.toBeInTheDocument();
    });

    it("shows no effort control at all", () => {
      render(
        <Composer agentId="a1" usage={null} capabilities={FOREIGN} state={null} onSend={vi.fn()} onStop={vi.fn()} />
      );
      expect(screen.queryByTestId("effort-chip")).not.toBeInTheDocument();
      expect(screen.queryByTestId("effort-chip-static")).not.toBeInTheDocument();
    });
  });

  describe("shared-config hint (Boss)", () => {
    it("warns that a persisting level also rewrites the operator's own sessions", async () => {
      const user = userEvent.setup();
      render(
        <Composer
          agentId="a1"
          usage={mkUsage({ effort: "high" })}
          capabilities={{ effortLevels: ["low", "medium", "high", "xhigh", "max", "ultracode"], canSwitchEffort: true, effortShared: true }}
          state={null}
          onSend={vi.fn()}
          onStop={vi.fn()}
        />
      );
      await user.click(screen.getByTestId("effort-chip"));
      expect(screen.getByTestId("effort-menu").textContent).toContain("shared config");
      // Session-only-Stufen bleiben harmlos beschriftet:
      fireEvent.change(screen.getByTestId("effort-slider"), { target: { value: "4" } });
      expect(screen.getByTestId("effort-menu").textContent).toContain("this session only");
    });
  });

  describe("popover dismissal", () => {
    const CAPS6 = { effortLevels: ["low", "medium", "high", "xhigh", "max", "ultracode"], canSwitchEffort: true };

    it("closes the effort popover on an outside click without committing", async () => {
      const user = userEvent.setup();
      render(
        <Composer agentId="a1" usage={mkUsage({ effort: "medium" })} capabilities={CAPS6} state={null} onSend={vi.fn()} onStop={vi.fn()} />
      );
      await user.click(screen.getByTestId("effort-chip"));
      // Move the preview, then click next to it: nothing may be sent.
      fireEvent.change(screen.getByTestId("effort-slider"), { target: { value: "5" } });
      await user.click(screen.getByPlaceholderText(/Message the agent/));
      expect(screen.queryByTestId("effort-slider")).not.toBeInTheDocument();
      expect(mockSetEffort).not.toHaveBeenCalled();
    });

    it("closes on Escape and discards the drag preview", async () => {
      const user = userEvent.setup();
      render(
        <Composer agentId="a1" usage={mkUsage({ effort: "medium" })} capabilities={CAPS6} state={null} onSend={vi.fn()} onStop={vi.fn()} />
      );
      await user.click(screen.getByTestId("effort-chip"));
      fireEvent.change(screen.getByTestId("effort-slider"), { target: { value: "0" } });
      fireEvent.keyDown(document, { key: "Escape" });
      expect(screen.queryByTestId("effort-slider")).not.toBeInTheDocument();
      expect(mockSetEffort).not.toHaveBeenCalled();
    });

    it("arrow keys only preview — a switch is sent on Enter, once", async () => {
      const user = userEvent.setup();
      render(
        <Composer agentId="a1" usage={mkUsage({ effort: "low" })} capabilities={CAPS6} state={null} onSend={vi.fn()} onStop={vi.fn()} />
      );
      await user.click(screen.getByTestId("effort-chip"));
      const slider = screen.getByTestId("effort-slider");
      // Drei Pfeil-Schritte = drei change+keyup-Zyklen — frueher drei Requests.
      for (const v of ["1", "2", "3"]) {
        fireEvent.change(slider, { target: { value: v } });
        fireEvent.keyUp(slider, { key: "ArrowRight" });
      }
      expect(mockSetEffort).not.toHaveBeenCalled();
      fireEvent.keyUp(slider, { key: "Enter" });
      expect(mockSetEffort).toHaveBeenCalledTimes(1);
      expect(mockSetEffort).toHaveBeenCalledWith("a1", "xhigh");
    });
  });

  describe("effort chip", () => {
    // The real capability block a docker/cli-bridge agent reports
    // (ALLOWED_EFFORT_LEVELS in agent_chat_input.py).
    const CAPS = {
      effortLevels: ["low", "medium", "high", "xhigh", "max", "ultracode"],
      canSwitchEffort: true,
    };

    function renderWithEffort(effort: string | null = "medium") {
      return render(
        <Composer
          agentId="a1"
          usage={mkUsage({ effort })}
          capabilities={CAPS}
          state={null}
          onSend={vi.fn()}
          onStop={vi.fn()}
        />
      );
    }

    /** The selection is a slider (operator request 2026-08-18): the
     *  levels are a real ordering, not an assortment. The test therefore goes
     *  by position and displayed value, not by list entries. */
    const slider = () => screen.getByTestId("effort-slider") as HTMLInputElement;
    const shownLevel = () => screen.getByTestId("effort-slider-value").textContent;

    /** Levels in order: the slider is moved step by step
     *  and the value shown each time is collected — exactly what the
     *  operator sees while dragging. Nothing is sent without releasing. */
    const levelsInOrder = (levels: readonly string[]) =>
      levels.map((_, i) => {
        fireEvent.change(slider(), { target: { value: String(i) } });
        return shownLevel();
      });

    /** Pick one level: drag (preview) and release (send). */
    const pick = (levels: readonly string[], level: string) => {
      fireEvent.change(slider(), { target: { value: String(levels.indexOf(level)) } });
      fireEvent.pointerUp(slider());
    };

    it("fills the gauge proportionally to the level — the bar IS the display", () => {
      // Brain button modelled on the Claude desktop app: no text level
      // any more, the height of the green segment carries the information.
      renderWithEffort("high"); // Index 2 von 6 -> (2+1)/6 = 50%
      expect(screen.getByTestId("effort-gauge-fill").style.height).toBe("50%");
    });

    it("keeps the gauge empty when the level is unknown — nothing is claimed", () => {
      render(
        <Composer agentId="a1" usage={null} capabilities={CAPS} state={null} onSend={vi.fn()} onStop={vi.fn()} />
      );
      expect(screen.getByTestId("effort-gauge-fill").style.height).toBe("0%");
    });

    it("fills the gauge completely on the top level", () => {
      renderWithEffort("ultracode"); // Index 5 von 6 -> 100%
      expect(screen.getByTestId("effort-gauge-fill").style.height).toBe("100%");
    });

    it("offers the picker even before the session wrote its first usage event", () => {
      // Operator finding 2026-08-18: the chip hung on usage?.effort. A freshly
      // started session has none yet — so the effort simply could not be
      // switched, although the agent can do it. The persisted default from
      // capabilities.effort carries the chip through this window.
      render(
        <Composer
          agentId="a1"
          usage={null}
          capabilities={{ ...CAPS, effort: "high" }}
          state={null}
          onSend={vi.fn()}
          onStop={vi.fn()}
        />
      );
      expect(screen.getByTestId("effort-chip")).toHaveAttribute("data-level", "high");
      expect(screen.queryByTestId("effort-chip-static")).not.toBeInTheDocument();
    });

    it("says auto when nobody knows the level yet, instead of hiding the control", () => {
      render(
        <Composer
          agentId="a1"
          usage={null}
          capabilities={CAPS}
          state={null}
          onSend={vi.fn()}
          onStop={vi.fn()}
        />
      );
      expect(screen.getByTestId("effort-chip")).toHaveAttribute("data-level", "auto");
    });

    it("trusts a live status-line level over the last usage event (omp)", () => {
      // Live finding 2026-09-03 on an omp agent: Shift+Tab switches show up immediately
      // in the status line, but the last usage still carries the level of the
      // PREVIOUS turn. After a reload the chip showed "high", the pane said
      // "low". If the backend reports effortLive, capabilities.effort is newer
      // than any usage — and wins.
      render(
        <Composer
          agentId="a1"
          usage={mkUsage({ effort: "high" })}
          capabilities={{
            effortLevels: ["off", "minimal", "low", "medium", "high", "xhigh"],
            canSwitchEffort: true,
            effort: "low",
            effortLive: true,
          }}
          state={null}
          onSend={vi.fn()}
          onStop={vi.fn()}
        />
      );
      expect(screen.getByTestId("effort-chip")).toHaveAttribute("data-level", "low");
    });

    it("lets the running session override the persisted default", () => {
      // max is session-only and never appears in settings.json — the chip must
      // still show max as soon as the session reports it.
      render(
        <Composer
          agentId="a1"
          usage={mkUsage({ effort: "max" })}
          capabilities={{ ...CAPS, effort: "high" }}
          state={null}
          onSend={vi.fn()}
          onStop={vi.fn()}
        />
      );
      expect(screen.getByTestId("effort-chip")).toHaveAttribute("data-level", "max");
    });

    it("stays hidden when the agent can neither switch nor report a level", () => {
      // Counter-check: with no information at all NO chip may appear — otherwise
      // we would claim a level for host agents that we do not know.
      render(
        <Composer
          agentId="a1"
          usage={null}
          capabilities={{ effortLevels: [], canSwitchEffort: false }}
          state={null}
          onSend={vi.fn()}
          onStop={vi.fn()}
        />
      );
      expect(screen.queryByTestId("effort-chip")).not.toBeInTheDocument();
      expect(screen.queryByTestId("effort-chip-static")).not.toBeInTheDocument();
    });

    it("renders Boss's chip in the same brain look, read-only with a filled gauge", () => {
      // Boss shape since 2026-08-18: the backend delivers the level ladder of the
      // Claude harness even without switch permission — before, Boss showed the bare
      // legacy label "high" without an action (operator finding).
      render(
        <Composer
          agentId="a1"
          usage={mkUsage({ effort: "high" })}
          capabilities={{ effortLevels: CAPS.effortLevels, canSwitchEffort: false }}
          state={null}
          onSend={vi.fn()}
          onStop={vi.fn()}
        />
      );
      const chip = screen.getByTestId("effort-chip-static");
      expect(chip).toHaveAttribute("data-level", "high");
      // Same proportion as the switchable chip: high = 3/6 = 50%.
      expect(screen.getByTestId("effort-gauge-fill-static").style.height).toBe("50%");
      // Read-only: no interactive chip, no slider callable.
      expect(screen.queryByTestId("effort-chip")).not.toBeInTheDocument();
      expect(screen.queryByTestId("effort-slider")).not.toBeInTheDocument();
    });

    it("explains on the chip WHY the slider is missing when the model knows no levels", () => {
      // openclaude case (2026-08-19): the CLI knows /effort perfectly well, but the
      // agent's model does not — the picker says so itself
      // ("Effort not supported for <model>"). Before, the chip vanished
      // without a trace: no level, no slider, no explanation. Now it stays
      // visible and carries the reason, otherwise the operator looks for the fault in
      // their own setup.
      render(
        <Composer
          agentId="a1"
          usage={null}
          capabilities={{
            effortLevels: ["low", "medium", "high", "xhigh", "max"],
            canSwitchEffort: false,
            effortReason: "model_no_effort",
            model: "qwen38-27b-unsloth-nvfp4",
          }}
          state={null}
          onSend={vi.fn()}
          onStop={vi.fn()}
        />
      );
      const chip = screen.getByTestId("effort-chip-static");
      expect(chip).toHaveAttribute("data-reason", "model_no_effort");
      expect(chip.getAttribute("title")).toContain("qwen38-27b-unsloth-nvfp4");
      // No level known -> empty column. Claim nothing.
      expect(screen.getByTestId("effort-gauge-fill-static").style.height).toBe("0%");
      expect(screen.queryByTestId("effort-slider")).not.toBeInTheDocument();
    });

    it("names the harness as the reason for a foreign CLI, not the runtime", () => {
      // Counter-check: the same empty chip state, a different reason — the text
      // must not blanket-claim "runtime has no terminal" where the
      // runtime does have one.
      //
      // The payload is EXACTLY what the backend produces for kimi/omp
      // (`_no_effort("foreign_harness")` -> empty level list). The
      // earlier version passed ["low","medium","high"] here — a payload that
      // never exists; the test thereby blessed behaviour that never ran,
      // while the chip was in truth not rendered at all.
      render(
        <Composer
          agentId="a1"
          usage={null}
          capabilities={{
            effortLevels: [],
            canSwitchEffort: false,
            effort: null,
            effortShared: false,
            effortReason: "foreign_harness",
            effortModel: null,
          }}
          state={null}
          onSend={vi.fn()}
          onStop={vi.fn()}
        />
      );
      const chip = screen.getByTestId("effort-chip-static");
      expect(chip.getAttribute("title")).toContain("/effort");
      expect(chip.getAttribute("title")).not.toMatch(/runtime/i);
      // Without a level ladder the column stays empty — claim nothing.
      expect(screen.getByTestId("effort-gauge-fill-static").style.height).toBe("0%");
    });

    it("also explains for a runtime without a terminal, instead of showing nothing", () => {
      // Third reason, likewise with an empty level list from the backend
      // (Hermes/Jarvis). It never reached the UI before.
      render(
        <Composer
          agentId="a1"
          usage={null}
          capabilities={{
            effortLevels: [],
            canSwitchEffort: false,
            effort: null,
            effortShared: false,
            effortReason: "no_pane",
            effortModel: null,
          }}
          state={null}
          onSend={vi.fn()}
          onStop={vi.fn()}
        />
      );
      const chip = screen.getByTestId("effort-chip-static");
      expect(chip).toHaveAttribute("data-reason", "no_pane");
      expect(chip.getAttribute("title")).toMatch(/terminal/i);
    });

    describe("headless agents: reason on the locked chip (22.10.2026)", () => {
      const lockedCaps = (reason: string, harness: string | null = null) => ({
        effortLevels: [],
        canSwitchEffort: false,
        effort: null,
        effortShared: false,
        effortReason: reason,
        effortModel: null,
        effortHarness: harness,
      });
      const en = (key: string, values?: Record<string, string>) =>
        `${key}${values ? JSON.stringify(values) : ""}`;

      it("has its own text for every reason code — none falls back to the terminal sentence", () => {
        expect(effortReasonText(lockedCaps("acp_state_missing"), null, en)).toBe("effortLockedStateMissing");
        expect(effortReasonText(lockedCaps("harness_no_effort", "hermes"), null, en)).toBe(
          'effortLockedHarnessNoEffort{"harness":"Hermes"}',
        );
        // Without a harness key (older backend): the generic sentence, no empty name.
        expect(effortReasonText(lockedCaps("harness_no_effort"), null, en)).toBe(
          "effortLockedHarnessNoEffortGeneric",
        );
        expect(effortReasonText(lockedCaps("no_pane"), null, en)).toBe("effortLockedHint");
      });

      it("names Hermes when the harness offers no thinking level", () => {
        render(
          <Composer agentId="a1" usage={null} capabilities={lockedCaps("harness_no_effort", "hermes")}
            state={null} onSend={vi.fn()} onStop={vi.fn()} />,
        );
        const chip = screen.getByTestId("effort-chip-static");
        expect(chip).toHaveAttribute("data-reason", "harness_no_effort");
        expect(chip.getAttribute("title")).toBe("Hermes doesn't offer a thinking level.");
      });

      it("says, when the state file is missing, that the agent has not reported anything yet", () => {
        render(
          <Composer agentId="a1" usage={null} capabilities={lockedCaps("acp_state_missing")}
            state={null} onSend={vi.fn()} onStop={vi.fn()} />,
        );
        const title = screen.getByTestId("effort-chip-static").getAttribute("title") ?? "";
        expect(title).toMatch(/not reported its settings yet/);
        expect(title).not.toMatch(/terminal/i);
      });

      it("shows the reason on tap (phones have no title) and closes with Escape", async () => {
        const user = userEvent.setup();
        render(
          <Composer agentId="a1" usage={null} capabilities={lockedCaps("harness_no_effort", "hermes")}
            state={null} onSend={vi.fn()} onStop={vi.fn()} />,
        );
        const chip = screen.getByTestId("effort-chip-static");
        expect(chip.tagName).toBe("BUTTON");
        expect(chip).toHaveAttribute("aria-expanded", "false");
        expect(screen.queryByTestId("effort-reason")).not.toBeInTheDocument();

        await user.click(chip);
        expect(chip).toHaveAttribute("aria-expanded", "true");
        expect(screen.getByTestId("effort-reason")).toHaveTextContent("Hermes doesn't offer a thinking level.");
        // Locked stays locked: no slider, just the sentence.
        expect(screen.queryByTestId("effort-slider")).not.toBeInTheDocument();

        await user.keyboard("{Escape}");
        expect(screen.queryByTestId("effort-reason")).not.toBeInTheDocument();
      });

      it("has a 44-px finger target on the phone (K11), the old height on desktop", () => {
        render(
          <Composer agentId="a1" usage={null} capabilities={lockedCaps("acp_state_missing")}
            state={null} onSend={vi.fn()} onStop={vi.fn()} />,
        );
        const cls = screen.getByTestId("effort-chip-static").className;
        expect(cls).toMatch(/(^|\s)h-11(\s|$)/);
        expect(cls).toMatch(/(^|\s)md:h-8(\s|$)/);
      });
    });

    it("stays invisible without a reason, without levels and without a value", () => {
      // The chip appears ONLY when there is something to show: a level, a
      // switch permission or an explanation. If the backend delivers none of these
      // (older version without a reason field), it stays away.
      render(
        <Composer
          agentId="a1"
          usage={null}
          capabilities={{ effortLevels: [], canSwitchEffort: false }}
          state={null}
          onSend={vi.fn()}
          onStop={vi.fn()}
        />
      );
      expect(screen.queryByTestId("effort-chip-static")).not.toBeInTheDocument();
      expect(screen.queryByTestId("effort-chip")).not.toBeInTheDocument();
    });

    it("names the MEASURED model in the reason, not the one currently displayed", () => {
      // The effort measurement lives in the cache, the model label does not. Without the
      // precedence of `effortModel`, after a model switch it said there
      // "The model gpt-5.2-codex knows no effort levels" — a false
      // statement about a model that knows levels perfectly well.
      render(
        <Composer
          agentId="a1"
          usage={mkUsage({ model: "gpt-5.2-codex" })}
          capabilities={{
            effortLevels: ["low", "medium", "high", "xhigh", "max"],
            canSwitchEffort: false,
            effort: null,
            effortShared: false,
            effortReason: "model_no_effort",
            effortModel: "qwen38-27b-unsloth-nvfp4",
          }}
          state={null}
          onSend={vi.fn()}
          onStop={vi.fn()}
        />
      );
      const chip = screen.getByTestId("effort-chip-static");
      expect(chip.getAttribute("title")).toContain("qwen38-27b-unsloth-nvfp4");
      expect(chip.getAttribute("title")).not.toContain("gpt-5.2-codex");
    });

    it("shows the level read-only when the backend reports no capabilities", () => {
      render(
        <Composer
          agentId="a1"
          usage={mkUsage({ effort: "high" })}
          state={null}
          onSend={vi.fn()}
          onStop={vi.fn()}
        />
      );
      // No capability block at all (older backend, or still loading): a picker
      // with nothing in it would be worse than an honest read-only value.
      expect(screen.getByTestId("effort-chip-static")).toHaveTextContent("High");
      expect(screen.queryByTestId("effort-chip")).not.toBeInTheDocument();
    });

    it("shows the level read-only when the runtime cannot switch", () => {
      render(
        <Composer
          agentId="a1"
          usage={mkUsage({ effort: "high" })}
          capabilities={{ effortLevels: [], canSwitchEffort: false }}
          state={null}
          onSend={vi.fn()}
          onStop={vi.fn()}
        />
      );
      expect(screen.getByTestId("effort-chip-static")).toBeInTheDocument();
    });

    it("renders exactly the level list the backend reports, in its order", async () => {
      const user = userEvent.setup();
      renderWithEffort("high");
      await user.click(screen.getByTestId("effort-chip"));

      // The real Claude Code 2.1.233 set — six levels, not three, and the
      // slider walks through them in exactly this order.
      expect(slider()).toHaveAttribute("max", "5");
      expect(shownLevel()).toBe("High"); // sits on the current value
      expect(levelsInOrder(CAPS.effortLevels)).toEqual(CAPS.effortLevels.map(word));
    });

    it("marks which levels outlive the session and which do not", async () => {
      const user = userEvent.setup();
      renderWithEffort("high");
      await user.click(screen.getByTestId("effort-chip"));

      // The operator's original question was "does this stick?" — answered per
      // level, because the CLI answers it differently per level.
      const hintAt = (level: string) => {
        fireEvent.change(slider(), { target: { value: String(CAPS.effortLevels.indexOf(level)) } });
        return screen.getByTestId("effort-menu").textContent;
      };
      expect(hintAt("high")).toContain("becomes the default");
      expect(hintAt("xhigh")).toContain("becomes the default");
      expect(hintAt("max")).toContain("this session only");
      expect(hintAt("ultracode")).toContain("this session only");
    });

    it("switches to a backend-supplied level the frontend has never heard of", async () => {
      const user = userEvent.setup();
      render(
        <Composer
          agentId="a1"
          usage={mkUsage({ effort: "fast" })}
          capabilities={{ effortLevels: ["fast", "thorough"], canSwitchEffort: true }}
          state={null}
          onSend={vi.fn()}
          onStop={vi.fn()}
        />
      );
      await user.click(screen.getByTestId("effort-chip"));
      pick(["fast", "thorough"], "thorough");

      expect(mockSetEffort).toHaveBeenCalledWith("a1", "thorough");
      // Unknown to the frontend, so it cannot claim session-only semantics.
      expect(screen.queryByText("this session only")).not.toBeInTheDocument();
    });

    it("falls back to read-only when the reported list is all blanks", () => {
      render(
        <Composer
          agentId="a1"
          usage={mkUsage({ effort: "medium" })}
          capabilities={{ effortLevels: ["", "   "], canSwitchEffort: true }}
          state={null}
          onSend={vi.fn()}
          onStop={vi.fn()}
        />
      );
      // Blank entries are filtered out; nothing left to offer means read-only,
      // not a picker full of empty rows.
      expect(screen.getByTestId("effort-chip-static")).toBeInTheDocument();
    });

    describe("a ladder with a 'default' entry (Hermes over ACP)", () => {
      // The real option values Hermes reports (reasoning_effort, category
      // thought_level). `default` is not a level: it hands the session back
      // to the agent's configured level, so it has no rank on the slider.
      const HERMES = {
        effortLevels: ["default", "none", "minimal", "low", "medium", "high", "xhigh", "max"],
        canSwitchEffort: true,
        effortLive: true,
        effortScope: "session" as const,
      };
      const RANKED = HERMES.effortLevels.slice(1);
      const renderHermes = (effort: string) =>
        render(
          <Composer
            agentId="a1"
            usage={null}
            capabilities={{ ...HERMES, effort }}
            state={null}
            onSend={vi.fn()}
            onStop={vi.fn()}
          />
        );

      it("keeps 'default' off the slider, which runs none..max in order", async () => {
        const user = userEvent.setup();
        renderHermes("medium");
        await user.click(screen.getByTestId("effort-chip"));
        expect(slider()).toHaveAttribute("max", String(RANKED.length - 1));
        expect(shownLevel()).toBe("Medium");
        expect(levelsInOrder(RANKED)).toEqual(RANKED.map(word));
      });

      it("fills the gauge over the ranked levels only", () => {
        renderHermes("medium"); // index 3 of 7 -> 4/7
        expect(screen.getByTestId("effort-gauge-fill").style.height).toBe(`${(4 / 7) * 100}%`);
      });

      it("keeps the gauge empty on 'default' — no level is claimed", () => {
        renderHermes("default");
        expect(screen.getByTestId("effort-gauge-fill").style.height).toBe("0%");
      });

      it("names 'default' under the slider instead of the slider's first stop", async () => {
        // The thumb has to rest somewhere; the label must not claim "none"
        // while the model thinks at its configured level.
        const user = userEvent.setup();
        renderHermes("default");
        await user.click(screen.getByTestId("effort-chip"));
        expect(shownLevel()).toBe("Default");
        expect(slider()).toHaveAttribute("aria-valuetext", "Default");
        expect(screen.getByTestId("effort-default")).toHaveAttribute("aria-pressed", "true");
        // Dragging previews a real level again.
        fireEvent.change(slider(), { target: { value: String(RANKED.indexOf("low")) } });
        expect(shownLevel()).toBe("Low");
      });

      it("offers 'default' as its own button that sends the value", async () => {
        const user = userEvent.setup();
        renderHermes("max");
        await user.click(screen.getByTestId("effort-chip"));
        const reset = screen.getByTestId("effort-default");
        expect(reset).toHaveAttribute("aria-pressed", "false");
        await user.click(reset);
        expect(mockSetEffort).toHaveBeenCalledWith("a1", "default");
      });

      it("says every level lasts for this session only when the scope is the session", async () => {
        const user = userEvent.setup();
        renderHermes("medium");
        await user.click(screen.getByTestId("effort-chip"));
        for (const level of ["low", "medium", "xhigh"]) {
          fireEvent.change(slider(), { target: { value: String(RANKED.indexOf(level)) } });
          expect(screen.getByTestId("effort-menu").textContent).toContain("this session only");
        }
      });
    });

    it("shows no 'default' button for a ladder without one", async () => {
      const user = userEvent.setup();
      renderWithEffort("high");
      await user.click(screen.getByTestId("effort-chip"));
      expect(screen.queryByTestId("effort-default")).not.toBeInTheDocument();
    });

    it("marks the level the transcript reports as the selected one", async () => {
      const user = userEvent.setup();
      renderWithEffort("high");
      await user.click(screen.getByTestId("effort-chip"));

      expect(shownLevel()).toBe("High");
      expect(slider().value).toBe(String(CAPS.effortLevels.indexOf("high")));
      expect(slider()).toHaveAttribute("aria-valuetext", "High");
    });

    it("sends the chosen level to the backend", async () => {
      const user = userEvent.setup();
      renderWithEffort("medium");
      await user.click(screen.getByTestId("effort-chip"));
      pick(CAPS.effortLevels, "high");

      expect(mockSetEffort).toHaveBeenCalledWith("a1", "high");
    });

    it("does not call the backend when the current level is re-picked", async () => {
      const user = userEvent.setup();
      renderWithEffort("medium");
      await user.click(screen.getByTestId("effort-chip"));
      pick(CAPS.effortLevels, "medium");

      expect(mockSetEffort).not.toHaveBeenCalled();
    });

    it("keeps showing the transcript's level while the switch is in flight", async () => {
      let resolve: (() => void) | undefined;
      mockSetEffort.mockImplementation(() => new Promise<void>((r) => { resolve = () => r(); }));
      const user = userEvent.setup();
      renderWithEffort("medium");

      await user.click(screen.getByTestId("effort-chip"));
      pick(CAPS.effortLevels, "high");

      const chip = screen.getByTestId("effort-chip");
      // No fake instant flip: the gauge still shows what the agent last reported.
      expect(chip).toHaveAttribute("data-level", "medium");
      expect(chip).toHaveAttribute("data-pending", "true");
      expect(chip).toBeDisabled();

      resolve?.();
      await waitFor(() => expect(screen.getByTestId("effort-chip")).toHaveAttribute("data-pending", "false"));
    });

    it("lets the gauge breathe while the switch runs and pulses once when confirmed", async () => {
      // design-dna: motion with meaning. The switch takes seconds (omp
      // turns up to 8x Shift+Tab) — the column breathes while waiting,
      // and settles with a short pulse as soon as the CLI has confirmed.
      let resolve: (() => void) | undefined;
      mockSetEffort.mockImplementation(() => new Promise<void>((r) => { resolve = () => r(); }));
      const user = userEvent.setup();
      renderWithEffort("medium");
      await user.click(screen.getByTestId("effort-chip"));
      pick(CAPS.effortLevels, "high");

      expect(screen.getByTestId("effort-gauge-fill")).toHaveAttribute("data-pending", "true");
      expect(screen.getByTestId("effort-gauge-fill")).toHaveAttribute("data-settled", "false");

      resolve?.();
      await waitFor(() => expect(screen.getByTestId("effort-gauge-fill")).toHaveAttribute("data-settled", "true"));
      expect(screen.getByTestId("effort-gauge-fill")).toHaveAttribute("data-pending", "false");
      // The pulse is one-off: after its duration the marker is gone again.
      await waitFor(
        () => expect(screen.getByTestId("effort-gauge-fill")).toHaveAttribute("data-settled", "false"),
        { timeout: 1500 },
      );
    });

    it("demotes the chip to a read-only value when the runtime has no terminal to drive", async () => {
      mockSetEffort.mockRejectedValue(new Error('API 409: {"reason":"input_not_supported"}'));
      const user = userEvent.setup();
      renderWithEffort("medium");
      await user.click(screen.getByTestId("effort-chip"));
      pick(CAPS.effortLevels, "high");

      await waitFor(() => expect(screen.getByTestId("effort-chip-static")).toBeInTheDocument());
      expect(screen.queryByTestId("effort-chip")).not.toBeInTheDocument();
      expect(screen.getByTestId("effort-chip-static")).toHaveAttribute("title", expect.stringContaining("runtime"));
      // Not an error the operator caused — no toast.
      expect(mockNotifyError).not.toHaveBeenCalled();
    });

    it("treats a busy agent as a wrong moment, not a failure", async () => {
      // The backend refuses mid-turn on purpose (its own preflight, so a
      // working agent never gets interrupted). A red persistent error toast
      // would tell the operator something broke when nothing did.
      mockSetEffort.mockRejectedValue(new Error('API 409: {"reason":"agent_busy"}'));
      const user = userEvent.setup();
      renderWithEffort("medium");
      await user.click(screen.getByTestId("effort-chip"));
      pick(CAPS.effortLevels, "high");

      await waitFor(() =>
        expect(mockNotifyInfo).toHaveBeenCalledWith(
          "Agent is working — try again after the turn"
        )
      );
      expect(mockNotifyError).not.toHaveBeenCalled();
      // Still switchable — the runtime supports it, this attempt was just early.
      expect(screen.getByTestId("effort-chip")).toBeInTheDocument();
      expect(screen.getByTestId("effort-chip")).toHaveAttribute("data-pending", "false");
    });

    it("passes the CLI's own rejection reason through instead of a generic failure", async () => {
      // `effort_switch_rejected` differs from `effort_switch_failed`: the CLI
      // said no AND said why. Its words name the real constraint; ours would
      // hide it.
      mockSetEffort.mockRejectedValue(
        new Error(
          'API 409: {"reason":"effort_switch_rejected","message":"ultracode requires a reasoning model"}'
        )
      );
      const user = userEvent.setup();
      renderWithEffort("medium");
      await user.click(screen.getByTestId("effort-chip"));
      pick(CAPS.effortLevels, "ultracode");

      await waitFor(() =>
        expect(mockNotifyError).toHaveBeenCalledWith(
          "Effort rejected: ultracode requires a reasoning model"
        )
      );
      // Rejection is about this level, not about the runtime — the chip stays.
      expect(screen.getByTestId("effort-chip")).toBeInTheDocument();
    });

    it("falls back to its own wording when the rejection carries no message", async () => {
      mockSetEffort.mockRejectedValue(
        new Error('API 409: {"reason":"effort_switch_rejected"}')
      );
      const user = userEvent.setup();
      renderWithEffort("medium");
      await user.click(screen.getByTestId("effort-chip"));
      pick(CAPS.effortLevels, "high");

      await waitFor(() =>
        expect(mockNotifyError).toHaveBeenCalledWith("Effort change rejected")
      );
    });

    it("surfaces an unverified switch as an error and keeps the chip interactive", async () => {
      mockSetEffort.mockRejectedValue(new Error('API 409: {"reason":"effort_switch_failed"}'));
      const user = userEvent.setup();
      renderWithEffort("medium");
      await user.click(screen.getByTestId("effort-chip"));
      pick(CAPS.effortLevels, "high");

      await waitFor(() => expect(mockNotifyError).toHaveBeenCalledWith(
        "Effort change not confirmed — check the terminal"
      ));
      const chip = screen.getByTestId("effort-chip");
      expect(chip).toHaveAttribute("data-level", "medium");
      expect(chip).toHaveAttribute("data-pending", "false");
    });

    it("surfaces any other failure without demoting the chip", async () => {
      mockSetEffort.mockRejectedValue(new Error("API 500: boom"));
      const user = userEvent.setup();
      renderWithEffort("medium");
      await user.click(screen.getByTestId("effort-chip"));
      pick(CAPS.effortLevels, "high");

      await waitFor(() => expect(mockNotifyError).toHaveBeenCalledWith("Effort change failed"));
      expect(screen.getByTestId("effort-chip")).toBeInTheDocument();
    });

    it("keeps the model and effort chips on the documented mono step", () => {
      renderWithEffort();
      // Guarded by shape, not by naming the banned value: any arbitrary pixel
      // size is off the documented ramp, so this catches the next off-ramp step
      // too — and leaves no literal off-ramp size in the file to grep for.
      const arbitraryFontSize = /text-\[\d+px\]/;
      // Since the brain rework the effort button is icon+column without text —
      // the mono-level rule now only applies to text-bearing chips.
      const modelChip = screen.getByRole("button", { name: /claude-sonnet-4-6/ }).className;
      expect(modelChip).toContain("text-xs");
      expect(modelChip).not.toMatch(arbitraryFontSize);
    });
  });

  it("prefers usage.usedPct (CLI ground truth) over the contextWindow-based estimate", () => {
    render(
      <Composer
        agentId="a1"
        // If it fell back to the token estimate this would read 50%, not 15%.
        usage={mkUsage({ inputTokens: 100_000, contextWindow: 200_000, usedPct: 15, source: "cli" })}
        state={null}
        onSend={vi.fn()}
        onStop={vi.fn()}
      />
    );
    expect(screen.getByTestId("context-ring-pct")).toHaveTextContent("15%");
    expect(screen.getByTestId("context-ring")).toHaveAttribute("aria-valuenow", "15");
  });

  it("falls back to the inputTokens/contextWindow estimate when usedPct is absent (verified live: Boss on claude-opus-5, 153k used against a 1M window ≈ 15%)", () => {
    render(
      <Composer
        agentId="a1"
        usage={mkUsage({ inputTokens: 153_000, model: "claude-opus-5", contextWindow: 1_000_000 })}
        state={null}
        onSend={vi.fn()}
        onStop={vi.fn()}
      />
    );
    // 153,000 / 1,000,000 = 15.3%, rounded to 15 for display + aria-valuenow.
    expect(screen.getByTestId("context-ring-pct")).toHaveTextContent("15%");
    expect(screen.getByTestId("context-ring")).toHaveAttribute("aria-valuenow", "15");
    expect(screen.getByTestId("context-ring")).toHaveAttribute("data-source", "estimate");
  });

  it("shows the omp fill truth (usedPct from usedTokens/contextWindow), not the cumulative inputTokens — live 14.09.2026: 92,799 of 500k = 18.6% while cumulative input was 11.8M (task 156f57c7)", () => {
    render(
      <Composer
        agentId="a1"
        usage={mkUsage({
          inputTokens: 92_799,
          model: "GLM-5.3-Flash-EXL3",
          contextWindow: 500_000,
          usedPct: 18.6,
          source: "cli",
          components: null,
        })}
        state={null}
        onSend={vi.fn()}
        onStop={vi.fn()}
      />
    );
    expect(screen.getByTestId("context-ring-pct")).toHaveTextContent("19%");
    expect(screen.getByTestId("context-ring")).toHaveAttribute("aria-valuenow", "19");
    expect(screen.getByTestId("context-ring")).toHaveAttribute("data-source", "cli");
  });

  it("marks the ring's data-source as cli when usedPct is used", () => {
    render(
      <Composer
        agentId="a1"
        usage={mkUsage({ usedPct: 42, source: "cli" })}
        state={null}
        onSend={vi.fn()}
        onStop={vi.fn()}
      />
    );
    expect(screen.getByTestId("context-ring")).toHaveAttribute("data-source", "cli");
  });

  it("renders no ring when there is no usage yet", () => {
    render(<Composer agentId="a1" usage={null} state={null} onSend={vi.fn()} onStop={vi.fn()} />);
    expect(screen.queryByTestId("context-ring")).not.toBeInTheDocument();
  });

  it("renders no ring when neither usedPct nor contextWindow is available — honest absence over a guessed-wrong indicator", () => {
    render(
      <Composer
        agentId="a1"
        usage={mkUsage({ usedPct: null, contextWindow: null })}
        state={null}
        onSend={vi.fn()}
        onStop={vi.fn()}
      />
    );
    expect(screen.queryByTestId("context-ring")).not.toBeInTheDocument();
  });

  it('marks the ring data-threshold "normal" below 75%', () => {
    render(
      <Composer agentId="a1" usage={mkUsage({ usedPct: 50, source: "cli" })} state={null} onSend={vi.fn()} onStop={vi.fn()} />
    );
    expect(screen.getByTestId("context-ring")).toHaveAttribute("data-threshold", "normal");
  });

  it('marks the ring data-threshold "warning" at 75% and above', () => {
    render(
      <Composer agentId="a1" usage={mkUsage({ usedPct: 75, source: "cli" })} state={null} onSend={vi.fn()} onStop={vi.fn()} />
    );
    expect(screen.getByTestId("context-ring")).toHaveAttribute("data-threshold", "warning");
  });

  it('marks the ring data-threshold "error" at 90% and above', () => {
    render(
      <Composer agentId="a1" usage={mkUsage({ usedPct: 90, source: "cli" })} state={null} onSend={vi.fn()} onStop={vi.fn()} />
    );
    expect(screen.getByTestId("context-ring")).toHaveAttribute("data-threshold", "error");
  });

  it("colors the ring arc using STATUS tokens, not raw hex, per threshold", () => {
    const { rerender } = render(
      <Composer agentId="a1" usage={mkUsage({ usedPct: 50, source: "cli" })} state={null} onSend={vi.fn()} onStop={vi.fn()} />
    );
    expect(screen.getByTestId("context-ring-arc")).toHaveAttribute("stroke", C.textDim);

    rerender(
      <Composer agentId="a1" usage={mkUsage({ usedPct: 95, source: "cli" })} state={null} onSend={vi.fn()} onStop={vi.fn()} />
    );
    expect(screen.getByTestId("context-ring-arc")).toHaveAttribute("stroke", STATUS.error);
  });

  it("puts the token detail, source, and explanation sentence in the ring's title tooltip", () => {
    render(
      <Composer
        agentId="a1"
        usage={mkUsage({ inputTokens: 12_345, contextWindow: 200_000, usedPct: 6, source: "cli" })}
        state={null}
        onSend={vi.fn()}
        onStop={vi.fn()}
      />
    );
    expect(screen.getByTestId("context-ring")).toHaveAttribute(
      "title",
      // Round-3 (t3 NICE-1): the ring says it measures THIS chat — the agent
      // page's figure is the agent's work session and may differ.
      "Chat context (this conversation): ≈12k/200k used. Source: CLI. A running task shows its own figure in its section. The agent page shows the last reported figure of its work session, the CLI status line what is left until auto-compaction — different session or basis, both correct."
    );
  });

  it('labels the tooltip source "estimate" when falling back to the token estimate', () => {
    render(
      <Composer
        agentId="a1"
        usage={mkUsage({ inputTokens: 100_000, contextWindow: 200_000, usedPct: null })}
        state={null}
        onSend={vi.fn()}
        onStop={vi.fn()}
      />
    );
    expect(screen.getByTestId("context-ring")).toHaveAttribute(
      "title",
      expect.stringContaining("Source: estimate")
    );
  });

  it('opens the slash-command palette when "/" is typed at position 0, listing all commands', async () => {
    const user = userEvent.setup();
    render(<Composer agentId="a1" usage={null} state={null} onSend={vi.fn()} onStop={vi.fn()} />);
    const textarea = screen.getByPlaceholderText(/Message the agent/);
    await user.type(textarea, "/");
    expect(screen.getByText("/clear")).toBeInTheDocument();
    expect(screen.getByText("/model")).toBeInTheDocument();
  });

  it("does not open the palette for a / that isn't the first character", async () => {
    const user = userEvent.setup();
    render(<Composer agentId="a1" usage={null} state={null} onSend={vi.fn()} onStop={vi.fn()} />);
    const textarea = screen.getByPlaceholderText(/Message the agent/);
    await user.type(textarea, "path/to/file");
    expect(screen.queryByText("/clear")).not.toBeInTheDocument();
  });

  it('filters live as you type — "/mo" narrows to only /model', async () => {
    const user = userEvent.setup();
    render(<Composer agentId="a1" usage={null} state={null} onSend={vi.fn()} onStop={vi.fn()} />);
    const textarea = screen.getByPlaceholderText(/Message the agent/);
    await user.type(textarea, "/mo");
    expect(screen.getByText("/model")).toBeInTheDocument();
    expect(screen.queryByText("/clear")).not.toBeInTheDocument();
    expect(screen.queryByText("/compact")).not.toBeInTheDocument();
    expect(screen.queryByText("/context")).not.toBeInTheDocument();
  });

  it("filters case-insensitively", async () => {
    const user = userEvent.setup();
    render(<Composer agentId="a1" usage={null} state={null} onSend={vi.fn()} onStop={vi.fn()} />);
    const textarea = screen.getByPlaceholderText(/Message the agent/);
    await user.type(textarea, "/MO");
    expect(screen.getByText("/model")).toBeInTheDocument();
  });

  it("closes the palette entirely when the filter matches nothing", async () => {
    const user = userEvent.setup();
    render(<Composer agentId="a1" usage={null} state={null} onSend={vi.fn()} onStop={vi.fn()} />);
    const textarea = screen.getByPlaceholderText(/Message the agent/);
    await user.type(textarea, "/xyz");
    expect(screen.queryByTestId("slash-palette")).not.toBeInTheDocument();
  });

  it("resets the highlight to the first match on every keystroke", async () => {
    const user = userEvent.setup();
    render(<Composer agentId="a1" usage={null} state={null} onSend={vi.fn()} onStop={vi.fn()} />);
    const textarea = screen.getByPlaceholderText(/Message the agent/);
    await user.type(textarea, "/c");
    await user.keyboard("{ArrowDown}"); // highlight moves to the 2nd "/c…" match
    await user.type(textarea, "o"); // narrows to "/co…" — highlight must snap back to index 0
    const first = screen.getAllByText(/^\/co/, { selector: "span" })[0].closest("button");
    expect(first).toHaveAttribute("data-highlighted", "true");
  });

  it("moves the highlight with ArrowDown/ArrowUp", async () => {
    const user = userEvent.setup();
    render(<Composer agentId="a1" usage={null} state={null} onSend={vi.fn()} onStop={vi.fn()} />);
    const textarea = screen.getByPlaceholderText(/Message the agent/);
    await user.type(textarea, "/");
    // MC's own commands lead (MC_SLASH_ORDER): /new, then /clear.
    expect(screen.getByTestId("slash-item-/new")).toHaveAttribute("data-highlighted", "true");

    await user.keyboard("{ArrowDown}");
    expect(screen.getByTestId("slash-item-/new")).toHaveAttribute("data-highlighted", "false");
    expect(screen.getByTestId("slash-item-/clear")).toHaveAttribute("data-highlighted", "true");

    await user.keyboard("{ArrowUp}");
    expect(screen.getByTestId("slash-item-/new")).toHaveAttribute("data-highlighted", "true");
  });

  it("inserts the highlighted command on Enter and does NOT send", async () => {
    const user = userEvent.setup();
    const onSend = vi.fn();
    render(<Composer agentId="a1" usage={null} state={null} onSend={onSend} onStop={vi.fn()} />);
    const textarea = screen.getByPlaceholderText(/Message the agent/);
    await user.type(textarea, "/mo{Enter}");
    expect(textarea).toHaveValue("/model ");
    expect(onSend).not.toHaveBeenCalled();
  });

  it("inserts the highlighted command on Tab", async () => {
    const user = userEvent.setup();
    render(<Composer agentId="a1" usage={null} state={null} onSend={vi.fn()} onStop={vi.fn()} />);
    const textarea = screen.getByPlaceholderText(/Message the agent/);
    await user.type(textarea, "/mo");
    await user.keyboard("{Tab}");
    expect(textarea).toHaveValue("/model ");
  });

  it("Escape closes the palette without clearing the input", async () => {
    const user = userEvent.setup();
    render(<Composer agentId="a1" usage={null} state={null} onSend={vi.fn()} onStop={vi.fn()} />);
    const textarea = screen.getByPlaceholderText(/Message the agent/);
    await user.type(textarea, "/mo");
    await user.keyboard("{Escape}");
    expect(screen.queryByTestId("slash-palette")).not.toBeInTheDocument();
    expect(textarea).toHaveValue("/mo");
  });

  it("inserts the clicked command into the textarea and closes the palette", async () => {
    const user = userEvent.setup();
    render(<Composer agentId="a1" usage={null} state={null} onSend={vi.fn()} onStop={vi.fn()} />);
    const textarea = screen.getByPlaceholderText(/Message the agent/);
    await user.type(textarea, "/");
    await user.click(screen.getByText("/compact"));
    expect(textarea).toHaveValue("/compact ");
    expect(screen.queryByText("/clear")).not.toBeInTheDocument();
  });

  // ── Slash palette from the server's command list ──────────────────────────

  describe("reported slash commands", () => {
    const withCommands = (slashCommands: { name: string; description?: string | null }[] | null) =>
      render(
        <Composer
          agentId="a1"
          usage={null}
          capabilities={
            slashCommands === null
              ? { effortLevels: [], canSwitchEffort: false }
              : { effortLevels: [], canSwitchEffort: false, slashCommands }
          }
          state={null}
          onSend={vi.fn()}
          onStop={vi.fn()}
        />
      );

    it("lists everything the harness reports, built-ins and skills alike", async () => {
      const user = userEvent.setup();
      withCommands([
        { name: "clear", description: "Verlauf löschen" }, // lang-de-ok
        { name: "/mc-tdd", description: "TDD-Skill" },
        { name: "mc-verify" },
      ]);
      await user.type(screen.getByPlaceholderText(/Message the agent/), "/");

      const palette = screen.getByTestId("slash-palette");
      expect(palette).toHaveTextContent("/clear");
      expect(palette).toHaveTextContent("/mc-tdd");
      expect(palette).toHaveTextContent("/mc-verify");
      // Not the static fallback list — that one has /model, which is absent here.
      expect(palette).not.toHaveTextContent("/model");
    });

    it("puts MC's commands first (/new on top) with MC's words, the harness rest below a heading", async () => {
      const user = userEvent.setup();
      withCommands([
        { name: "mc-tdd", description: "Run the TDD skill" },
        { name: "compact", description: "Clear conversation history but keep a summary" },
        { name: "model", description: "Set the AI model" },
        { name: "new", description: "Start a new session" },
        { name: "clear", description: "Clear conversation history" },
      ]);
      await user.type(screen.getByPlaceholderText(/Message the agent/), "/");

      const rows = screen.getAllByTestId(/^slash-item-/).map((el) => el.getAttribute("data-testid"));
      expect(rows).toEqual([
        "slash-item-/new", "slash-item-/clear", "slash-item-/model", "slash-item-/compact", "slash-item-/mc-tdd",
      ]);
      // MC's own description, not the harness's English text.
      expect(screen.getByTestId("slash-item-/new")).toHaveTextContent("Start a new, empty chat");
      expect(screen.getByTestId("slash-item-/new")).not.toHaveTextContent("Start a new session");
      // The heading sits right above the first harness command.
      const heading = screen.getByTestId("slash-group-more");
      expect(heading.nextElementSibling).toBe(screen.getByTestId("slash-item-/mc-tdd"));
      expect(screen.getByTestId("slash-item-/new")).toHaveAttribute("data-highlighted", "true");
    });

    it("a real Claude agent (the backend's own list) gets /new on top", async () => {
      const user = userEvent.setup();
      withCommands(claudeSlashCommands);
      await user.type(screen.getByPlaceholderText(/Message the agent/), "/");
      const rows = screen.getAllByTestId(/^slash-item-/).map((el) => el.getAttribute("data-testid"));
      expect(rows.slice(0, 4)).toEqual([
        "slash-item-/new", "slash-item-/clear", "slash-item-/model", "slash-item-/compact",
      ]);
      expect(screen.getByTestId("slash-item-/new")).toHaveAttribute("data-highlighted", "true");
    });

    it("the static fallback (no list reported yet) also leads with /new", async () => {
      const user = userEvent.setup();
      withCommands(null);
      await user.type(screen.getByPlaceholderText(/Message the agent/), "/");
      expect(screen.getAllByTestId(/^slash-item-/)[0]).toHaveAttribute("data-testid", "slash-item-/new");
    });

    it("never adds an MC command the harness does not offer", async () => {
      const user = userEvent.setup();
      withCommands([{ name: "mc-tdd" }]);
      await user.type(screen.getByPlaceholderText(/Message the agent/), "/");
      expect(screen.queryByTestId("slash-item-/new")).not.toBeInTheDocument();
      expect(screen.queryByTestId("slash-group-more")).not.toBeInTheDocument();
    });

    it("rows are 44 px finger targets, command in mono, description in normal type", async () => {
      const user = userEvent.setup();
      withCommands([{ name: "new" }, { name: "clear" }]);
      await user.type(screen.getByPlaceholderText(/Message the agent/), "/");
      const row = screen.getByTestId("slash-item-/new");
      expect(row.className).toMatch(/\bmin-h-touch\b/);
      expect(row.className).not.toMatch(/\bfont-mono\b/);
      expect(row.querySelector(".font-mono")?.textContent).toBe("/new");
    });

    it("normalizes a name that already carries the slash", async () => {
      const user = userEvent.setup();
      withCommands([{ name: "/compact", description: "Kontext komprimieren" }]);
      await user.type(screen.getByPlaceholderText(/Message the agent/), "/");

      // "//compact" would be unreachable by the prefix filter and wrong to send.
      expect(screen.getByTestId("slash-item-/compact")).toBeInTheDocument();
    });

    it("filters the reported list as you type", async () => {
      const user = userEvent.setup();
      withCommands([{ name: "mc-tdd" }, { name: "mc-verify" }, { name: "clear" }]);
      await user.type(screen.getByPlaceholderText(/Message the agent/), "/mc-");

      const palette = screen.getByTestId("slash-palette");
      expect(palette).toHaveTextContent("/mc-tdd");
      expect(palette).toHaveTextContent("/mc-verify");
      expect(palette).not.toHaveTextContent("/clear");
    });

    it("puts the highlight on the first match after filtering", async () => {
      const user = userEvent.setup();
      withCommands([{ name: "clear" }, { name: "mc-tdd" }, { name: "mc-verify" }]);
      await user.type(screen.getByPlaceholderText(/Message the agent/), "/mc-");

      expect(screen.getByTestId("slash-item-/mc-tdd")).toHaveAttribute("data-highlighted", "true");
    });

    it("scrolls internally instead of growing past the viewport", async () => {
      const user = userEvent.setup();
      // A real fleet agent reports dozens once skills are included.
      withCommands(Array.from({ length: 40 }, (_, i) => ({ name: `cmd-${i}` })));
      await user.type(screen.getByPlaceholderText(/Message the agent/), "/");

      const scroller = screen.getByTestId("slash-palette").firstElementChild as HTMLElement;
      expect(scroller.className).toContain("overflow-y-auto");
      expect(scroller.className).toMatch(/max-h-/);
    });

    it("keeps the static list while the backend does not report one", async () => {
      const user = userEvent.setup();
      withCommands(null);
      await user.type(screen.getByPlaceholderText(/Message the agent/), "/");

      expect(screen.getByTestId("slash-item-/model")).toBeInTheDocument();
    });

    it("renders no rows for a list of blanks — and never the static Claude list", async () => {
      // Since the harness gate (2026-08-18) a reported-but-unusable
      // list is NO reason any more to fall back to the static Claude commands:
      // for a foreign CLI (kimi, omp) those would be a false promise.
      // Only a MISSING field (older backend) still falls back.
      const user = userEvent.setup();
      withCommands([{ name: "" }, { name: "   " }]);
      await user.type(screen.getByPlaceholderText(/Message the agent/), "/");

      expect(screen.queryByTestId("slash-item-/model")).not.toBeInTheDocument();
      expect(screen.queryByTestId("slash-palette")).not.toBeInTheDocument();
    });
  });

  /* ────────────────────────────────────────────────────────────────────────
   * Chat workspace (ADR-099), PR "anchored popovers": the composer's popovers
   * hung `absolute bottom-full` inside the chat column, and two ancestors in
   * the sessions page carry `overflow-hidden` — with the side panel open the
   * column got narrow and the context box was cut off. Every popover now
   * renders through a portal at the end of <body> with `position: fixed`, so
   * no ancestor can clip it.
   * ──────────────────────────────────────────────────────────────────────── */
  describe("popovers never sit inside a clipping ancestor", () => {
    const CAPS6 = { effortLevels: ["low", "medium", "high", "xhigh", "max", "ultracode"], canSwitchEffort: true };
    const renderClipped = (props: Partial<React.ComponentProps<typeof Composer>> = {}) =>
      render(
        <div data-testid="clip" style={{ overflow: "hidden" }}>
          <Composer agentId="a1" usage={null} state={null} onSend={vi.fn()} onStop={vi.fn()} {...props} />
        </div>
      );
    const expectUnclipped = (el: HTMLElement) => {
      expect(screen.getByTestId("clip")).not.toContainElement(el);
      expect(el.style.position).toBe("fixed");
    };

    it("slash palette", async () => {
      const user = userEvent.setup();
      renderClipped();
      await user.type(screen.getByPlaceholderText(/Message the agent/), "/");
      expectUnclipped(screen.getByTestId("slash-palette"));
    });

    it("model list", async () => {
      const user = userEvent.setup();
      renderClipped({ usage: mkUsage() });
      await user.click(screen.getByTestId("model-chip"));
      expectUnclipped(screen.getByRole("listbox"));
    });

    it("effort menu — and a click inside it keeps it open", async () => {
      const user = userEvent.setup();
      renderClipped({ usage: mkUsage({ effort: "high" }), capabilities: CAPS6 });
      await user.click(screen.getByTestId("effort-chip"));
      const menu = screen.getByTestId("effort-menu");
      expectUnclipped(menu);
      // The menu is no longer a DOM child of the chip's box; the outside-click
      // check must still count it as inside.
      fireEvent.pointerDown(screen.getByTestId("effort-slider"));
      expect(screen.getByTestId("effort-menu")).toBeInTheDocument();
      fireEvent.pointerDown(document.body);
      expect(screen.queryByTestId("effort-menu")).not.toBeInTheDocument();
    });

    it("effort reason", async () => {
      const user = userEvent.setup();
      renderClipped({
        usage: mkUsage({ effort: "high" }),
        capabilities: { effortLevels: ["low", "high"], canSwitchEffort: false, effortReason: "no_pane" },
      });
      await user.click(screen.getByTestId("effort-chip-static"));
      const reason = screen.getByTestId("effort-reason");
      expect(screen.getByTestId("clip")).not.toContainElement(reason);
      expect(reason.style.position).toBe("fixed");
    });

    it("context box", async () => {
      const user = userEvent.setup();
      renderClipped({
        usage: mkUsage({ components: { input: 10_000, cacheRead: 38_000, cacheCreation: 2_000, output: 1_000 } }),
      });
      await user.click(screen.getByRole("button", { name: /^Chat context: \d+% used$/ }));
      const panel = screen.getByTestId("context-panel");
      expect(screen.getByTestId("clip")).not.toContainElement(panel);
      // Phone: a bottom sheet (classes); desktop: fixed at the ring's
      // coordinates, handed over as CSS variables so the sheet classes win
      // below md.
      expect(panel.className).toContain("fixed");
      expect(panel.className).toContain("md:top-(--anchor-top)");
      expect(panel.className).toContain("md:left-(--anchor-left)");
    });
  });

  /* ────────────────────────────────────────────────────────────────────────
   * Review 2026-08-20 — finding 7: capabilities.effort was never refreshed
   * after a switch. `capabilities` comes from historyQuery.data and
   * is only refetched on `session_changed`; `selectEffort` deliberately makes
   * no optimistic rename. Fresh session without a usage event:
   * the chip stands on 'medium', the operator drags to 'xhigh', the backend
   * confirms — and the chip stayed on 'medium' for the WHOLE session (an
   * idle agent may never send a usage). Worse: the way BACK
   * to 'medium' was silently swallowed by `if (level === currentEffort) return;`.
   *
   * ──────────────────────────────────────────────────────────────────────── */
  describe("effort chip after a confirmed switch", () => {
    const CAPS_MED = {
      effortLevels: ["low", "medium", "high", "xhigh", "max", "ultracode"],
      canSwitchEffort: true,
      effort: "medium",
    };
    const chipLevel = () => screen.getByTestId("effort-chip").getAttribute("data-level");
    const pick = async (index: string) => {
      await userEvent.setup().click(screen.getByTestId("effort-chip"));
      const slider = screen.getByTestId("effort-slider");
      fireEvent.change(slider, { target: { value: index } });
      fireEvent.pointerUp(slider);
    };

    it("shows the level confirmed by the backend and allows the way back", async () => {
      render(
        <Composer agentId="a1" usage={null} capabilities={CAPS_MED} state={null} onSend={vi.fn()} onStop={vi.fn()} />
      );
      expect(chipLevel()).toBe("medium");

      await pick("3"); // xhigh
      await waitFor(() => expect(chipLevel()).toBe("xhigh"));
      expect(mockSetEffort).toHaveBeenCalledWith("a1", "xhigh");

      // And back: must NOT be swallowed silently.
      await pick("1"); // medium
      await waitFor(() => expect(mockSetEffort).toHaveBeenCalledTimes(2));
      expect(mockSetEffort).toHaveBeenLastCalledWith("a1", "medium");
      await waitFor(() => expect(chipLevel()).toBe("medium"));
    });

    it("lets a later usage event win again", async () => {
      const { rerender } = render(
        <Composer agentId="a1" usage={null} capabilities={CAPS_MED} state={null} onSend={vi.fn()} onStop={vi.fn()} />
      );
      await pick("3");
      await waitFor(() => expect(chipLevel()).toBe("xhigh"));

      // The next turn reports what the agent REALLY runs — that always wins,
      // even against our own confirmation.
      rerender(
        <Composer agentId="a1" usage={mkUsage({ effort: "low" })} capabilities={CAPS_MED} state={null} onSend={vi.fn()} onStop={vi.fn()} />
      );
      expect(chipLevel()).toBe("low");
    });

    it("forgets the confirmation on agent switch", async () => {
      const { rerender } = render(
        <Composer agentId="a1" usage={null} capabilities={CAPS_MED} state={null} onSend={vi.fn()} onStop={vi.fn()} />
      );
      await pick("3");
      await waitFor(() => expect(chipLevel()).toBe("xhigh"));

      rerender(
        <Composer agentId="a2" usage={null} capabilities={CAPS_MED} state={null} onSend={vi.fn()} onStop={vi.fn()} />
      );
      await waitFor(() => expect(chipLevel()).toBe("medium"));
    });

    it("takes nothing over when the backend rejected the switch", async () => {
      mockSetEffort.mockRejectedValueOnce(new Error("kaputt"));
      render(
        <Composer agentId="a1" usage={null} capabilities={CAPS_MED} state={null} onSend={vi.fn()} onStop={vi.fn()} />
      );
      await pick("3");
      await waitFor(() => expect(mockNotifyError).toHaveBeenCalled());
      expect(chipLevel()).toBe("medium");
    });
  });
});


// ══════════════════════════════════════════════════════════════════════════
// Attachments — button, paste, drag (operator request 2026-08-19)
// ══════════════════════════════════════════════════════════════════════════

function mkFile(name = "foto.png", type = "image/png") {
  return new File(["bytes"], name, { type });
}

function mkAttachment(over: Partial<ChatAttachment> = {}): ChatAttachment {
  // As the endpoint answers: attachments are stored as AGENT references
  // (reference_files.agent_id), and root/subpath come along so the UI does
  // not have to compute them back from the absolute path.
  return {
    path: "/Users/x/.mc/references/agent/11111111-1111-1111-1111-111111111111/ab12-foto.png",
    name: "foto.png",
    bytes: 5,
    isImage: true,
    root: "references",
    subpath: "agent/11111111-1111-1111-1111-111111111111/ab12-foto.png",
    ...over,
  };
}

describe("Composer — attachments", () => {
  beforeEach(() => {
    vi.clearAllMocks();
    mockUpload.mockResolvedValue(mkAttachment());
  });

  it("shows the attachments button on the left of the control row", () => {
    render(<Composer agentId="a1" usage={null} state={mkState("idle")} onSend={vi.fn()} onStop={vi.fn()} />);
    expect(screen.getByLabelText("Attach file")).toBeTruthy();
  });

  it("uploads a chosen file and shows a tile", async () => {
    render(<Composer agentId="a1" usage={null} state={mkState("idle")} onSend={vi.fn()} onStop={vi.fn()} />);

    const input = screen.getByTestId("attachment-input") as HTMLInputElement;
    fireEvent.change(input, { target: { files: [mkFile()] } });

    await waitFor(() => expect(mockUpload).toHaveBeenCalledWith("a1", expect.any(File), expect.any(AbortSignal)));
    await waitFor(() => expect(screen.getByTestId("attachment-tile")).toBeTruthy());
    expect(screen.getByText("foto.png")).toBeTruthy();
  });

  it("a second file still uploading: no send (button off, Enter does nothing) until it is in; then both go with the message", async () => {
    let second: (a: ChatAttachment) => void = () => {};
    mockUpload
      .mockResolvedValueOnce(mkAttachment({ path: "/refs/a1/one.png", name: "one.png" }))
      .mockImplementationOnce(() => new Promise((r) => { second = r; }) as never);
    const onSend = vi.fn();
    render(<Composer agentId="a1" usage={null} state={mkState("idle")} onSend={onSend} onStop={vi.fn()} />);
    fireEvent.change(screen.getByTestId("attachment-input"), { target: { files: [mkFile("one.png"), mkFile("two.png")] } });
    await waitFor(() => expect(screen.getAllByTestId("attachment-tile")).toHaveLength(1));
    expect(screen.getByTestId("attachment-uploading")).toBeTruthy();
    const box = screen.getByRole("textbox");
    fireEvent.change(box, { target: { value: "look" } });
    expect(screen.getByTestId("send-button")).toBeDisabled();
    fireEvent.keyDown(box, { key: "Enter" });
    expect(onSend).not.toHaveBeenCalled();
    second(mkAttachment({ path: "/refs/a1/two.png", name: "two.png" }));
    await waitFor(() => expect(screen.getAllByTestId("attachment-tile")).toHaveLength(2));
    expect(screen.getByTestId("send-button")).not.toBeDisabled();
    fireEvent.keyDown(box, { key: "Enter" });
    expect(onSend.mock.calls[0][0]).toBe("look\n[Anhang: /refs/a1/one.png]\n[Anhang: /refs/a1/two.png]"); // lang-de-ok
  });

  it("an upload that hangs: the button says why it is shut; the x gives it up, the text and the tile already in stay, and the send goes", async () => {
    mockUpload
      .mockResolvedValueOnce(mkAttachment({ path: "/refs/a1/one.png", name: "one.png" }))
      .mockImplementationOnce(() => new Promise(() => {}) as never);
    const onSend = vi.fn();
    render(<Composer agentId="a1" usage={null} state={mkState("idle")} onSend={onSend} onStop={vi.fn()} />);
    fireEvent.change(screen.getByTestId("attachment-input"), { target: { files: [mkFile("one.png"), mkFile("two.png")] } });
    await waitFor(() => expect(screen.getAllByTestId("attachment-tile")).toHaveLength(1));
    const box = screen.getByRole("textbox");
    fireEvent.change(box, { target: { value: "look" } });
    const button = screen.getByTestId("send-button");
    expect(button).toBeDisabled();
    expect(button).toHaveAttribute("title", "uploading…");
    expect(button).toHaveAccessibleDescription("uploading…");
    fireEvent.click(screen.getByRole("button", { name: "Stop uploading" }));
    await waitFor(() => expect(screen.queryByTestId("attachment-uploading")).toBeNull());
    expect(mockNotifyError).not.toHaveBeenCalled();
    expect(box).toHaveValue("look");
    expect(screen.getAllByTestId("attachment-tile")).toHaveLength(1);
    expect(button).not.toBeDisabled();
    fireEvent.keyDown(box, { key: "Enter" });
    expect(onSend.mock.calls[0][0]).toBe("look\n[Anhang: /refs/a1/one.png]"); // lang-de-ok
  });

  it("an upload without an answer for two minutes is given up by itself, with the words for a failed upload; the send goes", async () => {
    vi.useFakeTimers({ shouldAdvanceTime: true });
    try {
      mockUpload.mockImplementationOnce(() => new Promise(() => {}) as never);
      const onSend = vi.fn();
      render(<Composer agentId="a1" usage={null} state={mkState("idle")} onSend={onSend} onStop={vi.fn()} />);
      fireEvent.change(screen.getByTestId("attachment-input"), { target: { files: [mkFile("slow.png")] } });
      await waitFor(() => expect(screen.getByTestId("attachment-uploading")).toBeTruthy());
      const box = screen.getByRole("textbox");
      fireEvent.change(box, { target: { value: "still here" } });
      expect(screen.getByTestId("send-button")).toBeDisabled();
      await vi.advanceTimersByTimeAsync(119_000);
      expect(screen.getByTestId("attachment-uploading")).toBeTruthy();
      await vi.advanceTimersByTimeAsync(2_000);
      await waitFor(() => expect(screen.queryByTestId("attachment-uploading")).toBeNull());
      expect(mockNotifyError).toHaveBeenCalledWith("Attachment failed");
      expect(box).toHaveValue("still here");
      fireEvent.keyDown(box, { key: "Enter" });
      expect(onSend).toHaveBeenCalledWith("still here");
    } finally {
      vi.useRealTimers();
    }
  });

  it("accepts an image from the clipboard (the operator's screenshot route)", async () => {
    render(<Composer agentId="a1" usage={null} state={mkState("idle")} onSend={vi.fn()} onStop={vi.fn()} />);

    const textarea = screen.getByRole("textbox");
    fireEvent.paste(textarea, { clipboardData: { files: [mkFile()], items: [], getData: () => "" } });

    await waitFor(() => expect(mockUpload).toHaveBeenCalled());
  });

  it("accepts a dragged file", async () => {
    render(<Composer agentId="a1" usage={null} state={mkState("idle")} onSend={vi.fn()} onStop={vi.fn()} />);

    const zone = screen.getByTestId("composer-dropzone");
    fireEvent.drop(zone, { dataTransfer: { files: [mkFile()], types: ["Files"] } });

    await waitFor(() => expect(mockUpload).toHaveBeenCalled());
  });

  it("appends the path to the message", async () => {
    const onSend = vi.fn();
    render(<Composer agentId="a1" usage={null} state={mkState("idle")} onSend={onSend} onStop={vi.fn()} />);

    fireEvent.change(screen.getByTestId("attachment-input"), { target: { files: [mkFile()] } });
    await waitFor(() => expect(screen.getByTestId("attachment-tile")).toBeTruthy());

    const textarea = screen.getByRole("textbox");
    fireEvent.change(textarea, { target: { value: "Was siehst du?" } });
    fireEvent.keyDown(textarea, { key: "Enter" });

    expect(onSend).toHaveBeenCalledTimes(1);
    const sent = onSend.mock.calls[0][0] as string;
    expect(sent).toContain("Was siehst du?");
    expect(sent).toContain(mkAttachment().path);
  });

  it("hands the picked file on with its path, for a sender that uploads it itself", async () => {
    const onSend = vi.fn();
    render(<Composer agentId="a1" usage={null} state={mkState("idle")} onSend={onSend} onStop={vi.fn()} />);
    const file = mkFile();
    fireEvent.change(screen.getByTestId("attachment-input"), { target: { files: [file] } });
    await waitFor(() => expect(screen.getByTestId("attachment-tile")).toBeTruthy());
    fireEvent.change(screen.getByRole("textbox"), { target: { value: "look" } });
    fireEvent.keyDown(screen.getByRole("textbox"), { key: "Enter" });
    expect(onSend.mock.calls[0][1]).toEqual([{ path: mkAttachment().path, file }]);
  });

  it("a refused send comes back with its picture as a chip, not as a path line", async () => {
    const onSend = vi.fn();
    const { rerender } = render(<Composer agentId="a1" usage={null} state={mkState("idle")} onSend={onSend} onStop={vi.fn()} />);
    fireEvent.change(screen.getByTestId("attachment-input"), { target: { files: [mkFile()] } });
    await waitFor(() => expect(screen.getByTestId("attachment-tile")).toBeTruthy());
    fireEvent.change(screen.getByRole("textbox"), { target: { value: "look" } });
    fireEvent.keyDown(screen.getByRole("textbox"), { key: "Enter" });
    expect(screen.queryByTestId("attachment-tile")).toBeNull();
    const body = onSend.mock.calls[0][0] as string;
    rerender(<Composer agentId="a1" usage={null} state={mkState("idle")} onSend={onSend} onStop={vi.fn()} prefill={{ text: body, at: 2, keepTyped: true }} />);
    await waitFor(() => expect(screen.getByTestId("attachment-tile")).toBeTruthy());
    expect((screen.getByRole("textbox") as HTMLTextAreaElement).value).toBe("look");
  });

  it("a path line whose chip is unknown here stays in the text: nothing is lost", () => {
    render(<Composer agentId="a1" usage={null} state={mkState("idle")} onSend={vi.fn()} onStop={vi.fn()} prefill={{ text: "hi\n[Anhang: /x/y.png]", at: 1 }} />);
    expect((screen.getByRole("textbox") as HTMLTextAreaElement).value).toBe("hi\n[Anhang: /x/y.png]");
    expect(screen.queryByTestId("attachment-tile")).toBeNull();
  });

  it("can be sent without text when an attachment is attached", async () => {
    const onSend = vi.fn();
    render(<Composer agentId="a1" usage={null} state={mkState("idle")} onSend={onSend} onStop={vi.fn()} />);

    fireEvent.change(screen.getByTestId("attachment-input"), { target: { files: [mkFile()] } });
    await waitFor(() => expect(screen.getByTestId("attachment-tile")).toBeTruthy());

    fireEvent.keyDown(screen.getByRole("textbox"), { key: "Enter" });

    expect(onSend).toHaveBeenCalled();
  });

  it("clears the tiles after sending", async () => {
    render(<Composer agentId="a1" usage={null} state={mkState("idle")} onSend={vi.fn()} onStop={vi.fn()} />);

    fireEvent.change(screen.getByTestId("attachment-input"), { target: { files: [mkFile()] } });
    await waitFor(() => expect(screen.getByTestId("attachment-tile")).toBeTruthy());

    fireEvent.keyDown(screen.getByRole("textbox"), { key: "Enter" });

    await waitFor(() => expect(screen.queryByTestId("attachment-tile")).toBeNull());
  });

  it("lets a tile be removed individually", async () => {
    render(<Composer agentId="a1" usage={null} state={mkState("idle")} onSend={vi.fn()} onStop={vi.fn()} />);

    fireEvent.change(screen.getByTestId("attachment-input"), { target: { files: [mkFile()] } });
    await waitFor(() => expect(screen.getByTestId("attachment-tile")).toBeTruthy());

    fireEvent.click(screen.getByLabelText("Remove attachment foto.png"));

    await waitFor(() => expect(screen.queryByTestId("attachment-tile")).toBeNull());
  });

  it("reports a rejected upload visibly instead of silently", async () => {
    mockUpload.mockRejectedValue(new Error("Die Datei ist 31.0 MB — maximal 25 MB pro Anhang."));
    render(<Composer agentId="a1" usage={null} state={mkState("idle")} onSend={vi.fn()} onStop={vi.fn()} />);

    fireEvent.change(screen.getByTestId("attachment-input"), { target: { files: [mkFile("gross.bin")] } });

    await waitFor(() => expect(mockNotifyError).toHaveBeenCalled());
    expect(String(mockNotifyError.mock.calls[0][0])).toContain("25 MB");
    expect(screen.queryByTestId("attachment-tile")).toBeNull();
  });

  it("accepts any file type — the CLI decides, not the UI", async () => {
    mockUpload.mockResolvedValue(mkAttachment({ name: "clip.mov", isImage: false }));
    render(<Composer agentId="a1" usage={null} state={mkState("idle")} onSend={vi.fn()} onStop={vi.fn()} />);

    fireEvent.change(screen.getByTestId("attachment-input"), {
      target: { files: [mkFile("clip.mov", "video/quicktime")] },
    });

    await waitFor(() => expect(screen.getByText("clip.mov")).toBeTruthy());
  });

  it("allows several attachments at once", async () => {
    mockUpload
      .mockResolvedValueOnce(mkAttachment({ name: "a.png", path: "/p/a.png" }))
      .mockResolvedValueOnce(mkAttachment({ name: "b.png", path: "/p/b.png" }));
    render(<Composer agentId="a1" usage={null} state={mkState("idle")} onSend={vi.fn()} onStop={vi.fn()} />);

    fireEvent.change(screen.getByTestId("attachment-input"), {
      target: { files: [mkFile("a.png"), mkFile("b.png")] },
    });

    await waitFor(() => expect(screen.getAllByTestId("attachment-tile").length).toBe(2));
  });
});

// Operator finding 13.12.2026: "you can't simply copy-paste files into the
// chat". The textarea took `clipboardData.files` only, and only while it had
// the focus; a file dropped beside the small pill made the browser open the
// file and leave the app. All routes below end in the same upload as the
// paperclip (`api.chat.uploadAttachment`) — there is no second path.
describe("Composer — paste and drop files anywhere in the chat", () => {
  beforeEach(() => {
    vi.clearAllMocks();
    mockUpload.mockResolvedValue(mkAttachment());
  });
  afterEach(() => {
    document.body.querySelectorAll("[data-test-outside]").forEach((el) => el.remove());
  });

  /** A real DataTransfer-like object: `files` and `items` as the browser has them. */
  function clip({ files = [] as File[], items = [] as File[], text = "" } = {}) {
    return {
      files,
      items: items.map((f) => ({ kind: "file", type: f.type, getAsFile: () => f })),
      types: [...(files.length || items.length ? ["Files"] : []), ...(text ? ["text/plain"] : [])],
      getData: (type: string) => (type === "text/plain" ? text : ""),
    };
  }

  it("takes a file the browser exposes only as a clipboard item of kind 'file'", async () => {
    render(<Composer agentId="a1" usage={null} state={mkState("idle")} onSend={vi.fn()} onStop={vi.fn()} />);
    const notPrevented = fireEvent.paste(screen.getByRole("textbox"), { clipboardData: clip({ items: [mkFile("shot.png")] }) });
    expect(notPrevented).toBe(false);
    await waitFor(() => expect(mockUpload).toHaveBeenCalledWith("a1", expect.any(File), expect.any(AbortSignal)));
    expect((mockUpload.mock.calls[0][1] as File).name).toBe("shot.png");
    await waitFor(() => expect(screen.getByTestId("attachment-tile")).toBeTruthy());
  });

  it("does not upload a file twice when it is in both files and items", async () => {
    render(<Composer agentId="a1" usage={null} state={mkState("idle")} onSend={vi.fn()} onStop={vi.fn()} />);
    const f = mkFile();
    fireEvent.paste(screen.getByRole("textbox"), { clipboardData: clip({ files: [f], items: [f] }) });
    await waitFor(() => expect(mockUpload).toHaveBeenCalledTimes(1));
  });

  it("takes a file pasted while the focus is not in the composer (Cmd+V after clicking the chat)", async () => {
    render(<Composer agentId="a1" usage={null} state={mkState("idle")} onSend={vi.fn()} onStop={vi.fn()} />);
    const notPrevented = fireEvent.paste(document.body, { clipboardData: clip({ files: [mkFile()] }) });
    expect(notPrevented).toBe(false);
    await waitFor(() => expect(mockUpload).toHaveBeenCalledTimes(1));
  });

  it("leaves a plain-text paste outside the composer alone", () => {
    render(<Composer agentId="a1" usage={null} state={mkState("idle")} onSend={vi.fn()} onStop={vi.fn()} />);
    const notPrevented = fireEvent.paste(document.body, { clipboardData: clip({ text: "hello" }) });
    expect(notPrevented).toBe(true);
    expect(mockUpload).not.toHaveBeenCalled();
  });

  it("leaves a paste into another field alone, even with a file", () => {
    render(<Composer agentId="a1" usage={null} state={mkState("idle")} onSend={vi.fn()} onStop={vi.fn()} />);
    const other = document.createElement("input");
    other.setAttribute("data-test-outside", "");
    document.body.appendChild(other);
    const notPrevented = fireEvent.paste(other, { clipboardData: clip({ files: [mkFile()] }) });
    expect(notPrevented).toBe(true);
    expect(mockUpload).not.toHaveBeenCalled();
  });

  it("keeps a short plain-text paste into the composer untouched", () => {
    render(<Composer agentId="a1" usage={null} state={mkState("idle")} onSend={vi.fn()} onStop={vi.fn()} />);
    const notPrevented = fireEvent.paste(screen.getByRole("textbox"), { clipboardData: clip({ text: "hello" }) });
    expect(notPrevented).toBe(true);
    expect(mockUpload).not.toHaveBeenCalled();
  });

  it("a hidden composer (the off-screen pane) does not take a paste", () => {
    render(
      <div style={{ display: "none" }}>
        <Composer agentId="a1" usage={null} state={mkState("idle")} onSend={vi.fn()} onStop={vi.fn()} />
      </div>,
    );
    const notPrevented = fireEvent.paste(document.body, { clipboardData: clip({ files: [mkFile()] }) });
    expect(notPrevented).toBe(true);
    expect(mockUpload).not.toHaveBeenCalled();
  });

  it("takes a file dropped anywhere on the page instead of letting the browser open it", async () => {
    render(<Composer agentId="a1" usage={null} state={mkState("idle")} onSend={vi.fn()} onStop={vi.fn()} />);
    const transfer = clip({ files: [mkFile()] });
    const overNotPrevented = fireEvent.dragOver(document.body, { dataTransfer: transfer });
    expect(overNotPrevented).toBe(false);
    // The pill says where the file lands while it is dragged over the page.
    expect(screen.getByTestId("composer-dropzone").getAttribute("data-dragging")).toBe("true");
    const dropNotPrevented = fireEvent.drop(document.body, { dataTransfer: transfer });
    expect(dropNotPrevented).toBe(false);
    await waitFor(() => expect(mockUpload).toHaveBeenCalledTimes(1));
    expect(screen.getByTestId("composer-dropzone").getAttribute("data-dragging")).toBe("false");
  });

  it("uploads a file dropped on the pill exactly once", async () => {
    render(<Composer agentId="a1" usage={null} state={mkState("idle")} onSend={vi.fn()} onStop={vi.fn()} />);
    fireEvent.drop(screen.getByTestId("composer-dropzone"), { dataTransfer: clip({ files: [mkFile()] }) });
    await waitFor(() => expect(mockUpload).toHaveBeenCalledTimes(1));
    await new Promise((r) => setTimeout(r, 20));
    expect(mockUpload).toHaveBeenCalledTimes(1);
  });

  it("does not touch a drag of plain text", () => {
    render(<Composer agentId="a1" usage={null} state={mkState("idle")} onSend={vi.fn()} onStop={vi.fn()} />);
    const notPrevented = fireEvent.dragOver(document.body, { dataTransfer: clip({ text: "x" }) });
    expect(notPrevented).toBe(true);
  });
});

describe("Composer — long pasted text becomes a file", () => {
  beforeEach(() => {
    vi.clearAllMocks();
    mockUpload.mockResolvedValue(mkAttachment({ name: "pasted-text.txt", isImage: false }));
  });

  function pasteText(textarea: HTMLElement, text: string): boolean {
    return fireEvent.paste(textarea, {
      clipboardData: { files: [], items: [], getData: (type: string) => (type === "text/plain" ? text : "") },
    });
  }

  it("turns 32 KiB of pasted text into a .txt attachment instead of inserting it", async () => {
    render(<Composer agentId="a1" usage={null} state={mkState("idle")} onSend={vi.fn()} onStop={vi.fn()} />);
    const textarea = screen.getByRole("textbox");
    const big = "x".repeat(32 * 1024);

    const notPrevented = pasteText(textarea, big);

    expect(notPrevented).toBe(false);
    await waitFor(() => expect(mockUpload).toHaveBeenCalledTimes(1));
    const file = mockUpload.mock.calls[0][1] as File;
    expect(file.name).toMatch(/\.txt$/);
    expect(file.type).toMatch(/^text\/plain/);
    expect(file.size).toBe(32 * 1024);
    expect(await file.text()).toBe(big);
    expect(textarea).toHaveValue("");
    expect(mockNotifyInfo).toHaveBeenCalledWith(en.sessions.pastedAsFile);
  });

  it("measures UTF-8 bytes, not characters", async () => {
    render(<Composer agentId="a1" usage={null} state={mkState("idle")} onSend={vi.fn()} onStop={vi.fn()} />);
    // 16384 characters, but 32768 bytes: a-umlaut is two bytes in UTF-8.
    pasteText(screen.getByRole("textbox"), "ä".repeat(16 * 1024)); // lang-de-ok
    await waitFor(() => expect(mockUpload).toHaveBeenCalledTimes(1));
  });

  it("leaves text one byte under the threshold to the normal paste", () => {
    render(<Composer agentId="a1" usage={null} state={mkState("idle")} onSend={vi.fn()} onStop={vi.fn()} />);
    const notPrevented = pasteText(screen.getByRole("textbox"), "x".repeat(32 * 1024 - 1));
    expect(notPrevented).toBe(true);
    expect(mockUpload).not.toHaveBeenCalled();
    expect(mockNotifyInfo).not.toHaveBeenCalled();
  });

  it("still takes pasted files first, even with long text alongside", async () => {
    render(<Composer agentId="a1" usage={null} state={mkState("idle")} onSend={vi.fn()} onStop={vi.fn()} />);
    fireEvent.paste(screen.getByRole("textbox"), {
      clipboardData: { files: [mkFile()], items: [], getData: () => "x".repeat(40 * 1024) },
    });
    await waitFor(() => expect(mockUpload).toHaveBeenCalledTimes(1));
    expect((mockUpload.mock.calls[0][1] as File).name).toBe("foto.png");
  });
});

describe("Composer — quote a reply into the draft", () => {
  beforeEach(() => vi.clearAllMocks());

  it("appends the quote below the draft, cursor after it, nothing sent", () => {
    const onSend = vi.fn();
    const { rerender } = render(
      <Composer agentId="a1" usage={null} state={mkState("idle")} onSend={onSend} onStop={vi.fn()} />,
    );
    const textarea = screen.getByRole("textbox") as HTMLTextAreaElement;
    fireEvent.change(textarea, { target: { value: "my draft" } });

    rerender(
      <Composer agentId="a1" usage={null} state={mkState("idle")} onSend={onSend} onStop={vi.fn()} quote={{ text: "one\ntwo", at: 1 }} />,
    );

    expect(textarea).toHaveValue("my draft\n\n> one\n> two\n\n");
    expect(document.activeElement).toBe(textarea);
    expect(textarea.selectionStart).toBe(textarea.value.length);
    expect(textarea.selectionEnd).toBe(textarea.value.length);
    expect(onSend).not.toHaveBeenCalled();
  });

  it("applies the same text again when it comes with a new stamp", () => {
    const props = { agentId: "a1", usage: null, state: mkState("idle"), onSend: vi.fn(), onStop: vi.fn() };
    const { rerender } = render(<Composer {...props} quote={{ text: "a", at: 1 }} />);
    rerender(<Composer {...props} quote={{ text: "a", at: 2 }} />);
    expect(screen.getByRole("textbox")).toHaveValue("> a\n\n> a\n\n");
  });
});

describe("Composer @ file mention", () => {
  const mockFiles = vi.mocked(fetchChatFiles);
  const props = { agentId: "a1", usage: null, state: null, onSend: vi.fn(), onStop: vi.fn() };
  const LIST = {
    root: "/workspace/proj",
    truncated: false,
    files: [
      { path: "src/Composer.tsx", name: "Composer.tsx" },
      { path: "docs/composer notes.md", name: "composer notes.md" },
    ],
  };

  beforeEach(() => {
    vi.clearAllMocks();
    mockFiles.mockResolvedValue(LIST);
  });

  it("typing @ opens the list of the chat folder's files, searched with what follows", async () => {
    const user = userEvent.setup();
    render(<Composer {...props} />);
    await user.type(screen.getByRole("textbox"), "look at @comp");
    expect(await screen.findByTestId("mention-item-src/Composer.tsx")).toBeInTheDocument();
    await waitFor(() => expect(mockFiles).toHaveBeenLastCalledWith("a1", "comp"));
  });

  it("an @ inside a word (an e-mail address) opens nothing", async () => {
    const user = userEvent.setup();
    render(<Composer {...props} />);
    await user.type(screen.getByRole("textbox"), "mail me@host");
    await new Promise((r) => setTimeout(r, 200));
    expect(screen.queryByTestId("mention-palette")).toBeNull();
    expect(mockFiles).not.toHaveBeenCalled();
  });

  it("Enter takes the highlighted file: the draft gets @path and nothing is sent", async () => {
    const user = userEvent.setup();
    const onSend = vi.fn();
    render(<Composer {...props} onSend={onSend} />);
    const box = screen.getByRole("textbox");
    await user.type(box, "see @comp");
    await screen.findByTestId("mention-item-src/Composer.tsx");
    await user.keyboard("{ArrowDown}{Enter}");
    expect(box).toHaveValue('see @"docs/composer notes.md" ');
    expect(onSend).not.toHaveBeenCalled();
    expect(screen.queryByTestId("mention-palette")).toBeNull();
  });

  it("a tap takes the file, and the sent message carries the path as text, no attachment", async () => {
    const user = userEvent.setup();
    const onSend = vi.fn();
    render(<Composer {...props} onSend={onSend} />);
    const box = screen.getByRole("textbox");
    await user.type(box, "@co");
    await user.click(await screen.findByTestId("mention-item-src/Composer.tsx"));
    expect(box).toHaveValue("@src/Composer.tsx ");
    await user.type(box, "please{Enter}");
    expect(onSend).toHaveBeenCalledWith("@src/Composer.tsx please");
    expect(mockUpload).not.toHaveBeenCalled();
  });

  it("Escape closes the list and keeps the typed text", async () => {
    const user = userEvent.setup();
    render(<Composer {...props} />);
    const box = screen.getByRole("textbox");
    await user.type(box, "@comp");
    await screen.findByTestId("mention-palette");
    await user.keyboard("{Escape}");
    expect(screen.queryByTestId("mention-palette")).toBeNull();
    expect(box).toHaveValue("@comp");
  });

  it("a chat without a working folder says so instead of an empty list", async () => {
    mockFiles.mockRejectedValue(new Error('API 404: {"reason":"no_workspace"}'));
    const user = userEvent.setup();
    render(<Composer {...props} />);
    await user.type(screen.getByRole("textbox"), "@");
    // First "looking for files…", then the answer.
    expect(await screen.findByTestId("mention-palette-message")).toHaveTextContent(
      en.sessions.fileMentionSearching,
    );
    await waitFor(() =>
      expect(screen.getByTestId("mention-palette-message")).toHaveTextContent(
        en.sessions.fileMentionNoFolder,
      ),
    );
  });

  it("a folder too large to list in full says so above the list", async () => {
    mockFiles.mockResolvedValue({ ...LIST, truncated: true });
    const user = userEvent.setup();
    render(<Composer {...props} />);
    await user.type(screen.getByRole("textbox"), "@comp");
    expect(await screen.findByTestId("mention-palette-truncated")).toHaveTextContent(
      en.sessions.fileMentionTruncated,
    );
    expect(screen.getByTestId("mention-item-src/Composer.tsx")).toBeInTheDocument();
  });

  it("no hint while the whole folder was listed", async () => {
    const user = userEvent.setup();
    render(<Composer {...props} />);
    await user.type(screen.getByRole("textbox"), "@comp");
    await screen.findByTestId("mention-item-src/Composer.tsx");
    expect(screen.queryByTestId("mention-palette-truncated")).toBeNull();
  });

  it("Enter never takes a file from the answer to an older search", async () => {
    // The answer for "comp" is on screen; the operator types on and hits
    // Enter before the answer for the new word arrived.
    const user = userEvent.setup();
    const onSend = vi.fn();
    render(<Composer {...props} onSend={onSend} />);
    const box = screen.getByRole("textbox");
    await user.type(box, "see @comp");
    await screen.findByTestId("mention-item-src/Composer.tsx");
    let answerNext: (v: typeof LIST) => void = () => {};
    mockFiles.mockReturnValue(new Promise((r) => { answerNext = r; }));
    await user.type(box, "zz{Enter}");
    expect(box).toHaveValue("see @compzz");
    expect(onSend).not.toHaveBeenCalled();
    answerNext({ ...LIST, files: [] });
  });

  it("Enter on a bare @ sends the message instead of taking the first file", async () => {
    const user = userEvent.setup();
    const onSend = vi.fn();
    render(<Composer {...props} onSend={onSend} />);
    const box = screen.getByRole("textbox");
    await user.type(box, "meet @");
    await screen.findByTestId("mention-item-src/Composer.tsx");
    await user.keyboard("{Enter}");
    expect(onSend).toHaveBeenCalledWith("meet @");
  });

  it("on a bare @ the arrow keys still pick a file for Enter", async () => {
    const user = userEvent.setup();
    const onSend = vi.fn();
    render(<Composer {...props} onSend={onSend} />);
    const box = screen.getByRole("textbox");
    await user.type(box, "@");
    await screen.findByTestId("mention-item-src/Composer.tsx");
    await user.keyboard("{ArrowDown}{ArrowUp}{Enter}");
    expect(box).toHaveValue("@src/Composer.tsx ");
    expect(onSend).not.toHaveBeenCalled();
  });

  it("a message ending in a mention is sent with a space after it", async () => {
    // Docker agents get one-line text as typed keys: a space closes the
    // harness's own @ suggestions, so the Enter after it sends.
    const user = userEvent.setup();
    const onSend = vi.fn();
    render(<Composer {...props} onSend={onSend} />);
    const box = screen.getByRole("textbox");
    await user.type(box, "look at @co");
    await user.click(await screen.findByTestId("mention-item-src/Composer.tsx"));
    await user.keyboard("{Enter}");
    expect(onSend).toHaveBeenCalledWith("look at @src/Composer.tsx ");
  });
});

// User test 21.11.2026 (F10): the input bar's buttons were 28–36 px — under
// the 44 px finger target (DESIGN.md K11). Every control keeps its look and
// gets a 44 × 44 hit area: a real 44 px box, or an invisible ::before of at
// least 44 × 44 centred on it. Same kind of class check as the settings
// rows' ≥ 44 px test. The number of buttons does not change (operator's call).
describe("Composer — every input-bar button is a 44 px finger target", () => {
  const classes = (el: Element) => (el.getAttribute("class") ?? "").split(/\s+/);
  const hits44 = (el: Element) => {
    const c = classes(el);
    const box = (c.includes("h-11") || c.includes("min-h-11")) && (c.includes("w-11") || c.includes("w-12") || c.includes("min-w-11"));
    const halo = c.includes("relative") && c.includes("before:min-h-11") && c.includes("before:min-w-11") && c.includes("before:absolute");
    return box || halo;
  };
  const slotHits44 = (el: Element) => {
    const c = classes(el);
    return c.includes("[&>button]:before:min-h-11") && c.includes("[&>button]:before:min-w-11") && c.includes("[&>button]:relative");
  };

  function renderFull(state: StateEvent["status"] = "idle") {
    return render(
      <Composer
        agentId="a1"
        usage={mkUsage({ model: "DeepSeek-V4.1-Flash-1017" })}
        state={mkState(state)}
        onSend={vi.fn()}
        onStop={vi.fn()}
        capabilities={{
          effortLevels: ["low", "medium", "high"],
          canSwitchEffort: true,
          modelOptions: [{ command: "mc-openai/DeepSeek-V4.1-Flash-1017", label: "DeepSeek-V4.1-Flash-1017", contextWindow: null }],
          model: "mc-openai/DeepSeek-V4.1-Flash-1017",
        }}
        modeSlot={<button type="button" data-testid="mode-slot" className="h-9 px-2">plan</button>}
        voiceSlot={<button type="button" data-testid="mic-slot" className="w-11 h-11">mic</button>}
      />,
    );
  }

  it("attach, model, context, effort and send each hit 44 × 44", () => {
    renderFull();
    for (const el of [
      screen.getByRole("button", { name: /attach/i }),
      screen.getByTestId("model-chip"),
      screen.getByTestId("context-ring").closest("button")!,
      screen.getByTestId("effort-chip"),
      screen.getByTestId("send-button"),
    ]) {
      expect(hits44(el), el.outerHTML.slice(0, 160)).toBe(true);
    }
  });

  it("the Stop in the send button's place hits 44 × 44 too", () => {
    renderFull("working");
    expect(hits44(screen.getByTestId("stop-button-prominent"))).toBe(true);
  });

  it("buttons handed in from outside (plan mode, mic) get the same hit area", () => {
    renderFull();
    expect(slotHits44(screen.getByTestId("mode-slot").parentElement!)).toBe(true);
    expect(slotHits44(screen.getByTestId("mic-slot").parentElement!)).toBe(true);
  });

  it("the chip names the model without its provider path, identity kept", () => {
    renderFull();
    const chip = screen.getByTestId("model-chip");
    expect(chip).toHaveTextContent(/^DeepSeek-V4\.1-Flash-1017$/);
  });

  it("Send/Stop never leave a 390 px screen: the right-hand controls do not shrink, the model chip does", () => {
    // Critic probe 21.11.2026: a non-shrinking chip with mode chip, mic and
    // 'Apodex-1.1-mini-NVFP4' put Send at x = 399 px on a 390 px phone.
    // jsdom has no layout, so this pins the flex contract; the layout itself
    // is measured in the picture harness (send.right <= 390).
    renderFull();
    const actions = screen.getByTestId("composer-actions");
    expect(actions.className).toContain("shrink-0");
    expect(actions).toContainElement(screen.getByTestId("send-button"));
    expect(actions).toContainElement(screen.getByTestId("mic-slot"));
    expect(actions).toContainElement(screen.getByTestId("mode-slot"));
    const chipBox = screen.getByTestId("model-chip").parentElement!;
    expect(chipBox.className).toContain("min-w-0");
    expect(chipBox.className).not.toContain("shrink-0");
  });
});
