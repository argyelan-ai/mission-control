/**
 * The navigation mic with Jarvis on (ADR-115 PR 2): it starts a Jarvis call
 * for the active board instead of calling the lead agent, and a tap during
 * that call never navigates into an agent chat. With Jarvis off (`jarvis`
 * null) it calls the lead exactly as before.
 */
import { fireEvent, render, screen } from "@testing-library/react";
import { beforeEach, describe, expect, it, vi } from "vitest";
import type { VoiceLiveCallContextValue, VoiceTarget } from "./VoiceLiveCall";

const push = vi.fn();
vi.mock("next/navigation", () => ({ useRouter: () => ({ push }) }));
vi.mock("@/components/voice/VoiceWidget", () => ({ VoiceButton: () => <button data-testid="old-voice" /> }));

const ctx = vi.hoisted(() => ({ value: null as unknown }));
vi.mock("./VoiceLiveCall", () => ({ useVoiceLiveCall: () => ctx.value }));

const { NavVoiceButton } = await import("./NavVoiceButton");

const LEAD: VoiceTarget = { agentId: "lead-1", agentName: "Chief" };
const JARVIS: VoiceTarget = { agentId: "", agentName: "Helper", jarvisBoardId: "board-1" };

function context(over: Partial<VoiceLiveCallContextValue>) {
  return { enabled: true, budgetReached: false, active: false, target: null, lead: LEAD, jarvis: null, startCall: vi.fn(), ...over };
}

beforeEach(() => push.mockReset());

describe("nav mic and Jarvis", () => {
  it("off: calls the lead agent, as before", () => {
    const c = context({});
    ctx.value = c;
    render(<NavVoiceButton />);
    fireEvent.click(screen.getByTestId("nav-voice-button"));
    expect(c.startCall).toHaveBeenCalledWith(LEAD);
  });

  it("on: starts a Jarvis call for the active board", () => {
    const c = context({ jarvis: JARVIS });
    ctx.value = c;
    render(<NavVoiceButton />);
    const mic = screen.getByTestId("nav-voice-button");
    expect(mic).toHaveAttribute("data-target", "jarvis");
    fireEvent.click(mic);
    expect(c.startCall).toHaveBeenCalledWith(JARVIS);
  });

  it("a tap during a Jarvis call navigates nowhere and starts nothing", () => {
    const c = context({ jarvis: JARVIS, active: true, target: JARVIS });
    ctx.value = c;
    render(<NavVoiceButton />);
    fireEvent.click(screen.getByTestId("nav-voice-button"));
    expect(push).not.toHaveBeenCalled();
    expect(c.startCall).not.toHaveBeenCalled();
  });
});
