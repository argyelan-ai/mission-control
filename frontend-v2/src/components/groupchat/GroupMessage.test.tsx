import { describe, it, expect, vi } from "vitest";
import { render, screen, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { GroupMessage, contributionExcerpt } from "./GroupMessage";
import type { GroupMessage as GroupMessageData } from "@/lib/groupTypes";

// The tile fetches image bytes with a bearer header; in the test there is no
// server — the hook directly returns a ready blob URL.
vi.mock("@/hooks/useAuthBlob", () => ({
  useAuthBlob: (url: string | null) => ({ blobUrl: url ? "blob:test" : null, loading: false, error: false }),
}));

function mkMessage(overrides: Partial<GroupMessageData> = {}): GroupMessageData {
  return {
    id: "m1",
    thread_id: "t1",
    seq: 1,
    sender_type: "agent",
    sender_id: "a1",
    message_type: "text",
    body: "Ein Beitrag.",
    mentions: [],
    created_at: "2026-08-20T14:05:00Z",
    ...overrides,
  };
}

function renderMessage(
  message: GroupMessageData,
  props: Partial<Parameters<typeof GroupMessage>[0]> = {},
) {
  return render(
    <GroupMessage
      message={message}
      senderName={props.senderName !== undefined ? props.senderName : "Alpha"}
      senderEmoji={props.senderEmoji !== undefined ? props.senderEmoji : "🤖"}
      isOwn={props.isOwn ?? false}
      groupWithPrevious={props.groupWithPrevious}
      alsoContains={props.alsoContains}
      defaultOpen={props.defaultOpen}
    />,
  );
}

describe("GroupMessage — agent register", () => {
  it("shows the speaker's name on the contribution's header row", () => {
    renderMessage(mkMessage({ body: "Ich habe gemessen." }));
    expect(screen.getByText("Alpha")).toBeInTheDocument();
    expect(screen.getByTestId("group-contribution-body")).toHaveTextContent("Ich habe gemessen.");
  });

  it("renders the body as markdown, not as literal asterisks", async () => {
    renderMessage(mkMessage({ body: "This is **important**." }));
    const strong = screen.getByText("important");
    expect(strong.tagName).toBe("STRONG");
    expect(screen.queryByText(/\*\*important\*\*/)).not.toBeInTheDocument();
  });

  it("keeps the header row even after the same speaker — it is the handle to open", () => {
    // The header line is the handle for collapsing. Without it there would be nothing to
    // click and the second contribution of the same speaker would have no sender.
    renderMessage(mkMessage({ body: "…and on." }), { groupWithPrevious: true });
    expect(screen.getByText("Alpha")).toBeInTheDocument();
    expect(screen.getByTestId("group-contribution-body")).toHaveTextContent("…and on.");
  });

  it("shows the send time as 24h HH:MM in the header", () => {
    const iso = "2026-08-20T14:05:00Z";
    renderMessage(mkMessage({ created_at: iso }));
    const clock = new Date(iso).toLocaleTimeString("de-CH", {
      hour: "2-digit",
      minute: "2-digit",
      hour12: false,
    });
    expect(clock).toMatch(/^\d{2}:\d{2}$/);
    expect(screen.getByText(clock)).toBeInTheDocument();
  });

  it("omits the name when the sender could not be resolved, instead of showing an id", () => {
    renderMessage(mkMessage({ sender_id: "8f3c-uuid" }), { senderName: null });
    expect(screen.queryByText("8f3c-uuid")).not.toBeInTheDocument();
    expect(screen.getByTestId("group-contribution-body")).toHaveTextContent("Ein Beitrag.");
  });

  it("does not repeat mentions outside the body text", async () => {
    // Sender name deliberately different from the mentioned one, otherwise the header line counts too.
    renderMessage(mkMessage({ body: "@alpha bitte messen.", mentions: ["alpha"] }), {
      senderName: "Mia",
    });
    await userEvent.setup({ delay: null }).click(screen.getByTestId("group-contribution-toggle"));
    // When open, the excerpt gives way to the text — the mention appears exactly once.
    expect(screen.getAllByText(/alpha/i)).toHaveLength(1);
    expect(screen.getByText("@alpha bitte messen.")).toBeInTheDocument();
  });
});

describe("GroupMessage — own message register", () => {
  it("aligns the bubble to the right and labels it for screen readers only", () => {
    renderMessage(mkMessage({ sender_type: "user", body: "Startet mal." }), { isOwn: true });
    const bubble = screen.getByTestId("group-message-user");
    expect(bubble.className).toContain("ml-auto");
    expect(screen.getByText("You")).toHaveClass("sr-only");
    expect(bubble).toHaveTextContent("Startet mal.");
  });

  it("keeps the operator's own line breaks", () => {
    renderMessage(mkMessage({ sender_type: "user", body: "Zeile 1\nZeile 2" }), { isOwn: true });
    expect(screen.getByTestId("group-message-user").className).toContain("whitespace-pre-wrap");
  });

  it("renders a user message verbatim — no markdown pass on the operator's text", () => {
    renderMessage(mkMessage({ sender_type: "user", body: "Preis **inkl.** MwSt" }), { isOwn: true });
    expect(screen.getByTestId("group-message-user")).toHaveTextContent("Preis **inkl.** MwSt");
    expect(screen.queryByText("inkl.")).not.toBeInTheDocument();
  });
});

describe("GroupMessage — system register", () => {
  it("centers the round letter in quiet mono type and keeps it whole", () => {
    const brief = "Round 2 finished.\nResult updated.";
    renderMessage(mkMessage({ sender_type: "system", sender_id: null, body: brief }));
    const el = screen.getByTestId("group-message-system");
    expect(el.className).toContain("text-center");
    expect(el.className).toContain("font-mono");
    expect(el.className).toContain("whitespace-pre-wrap");
    expect(el).toHaveTextContent("Result updated.");
  });

  it("folds a long system letter away instead of walling the transcript", () => {
    // Behaviour deliberately changed (operator request 2026-08-21): it used to be that
    // the round brief ran in full length between the contributions — on a
    // phone several screens of machine text. Nothing is lost: the
    // button carries the first line, a click shows everything.
    const long = `Round 3\n\n${"Very detailed round brief. ".repeat(40)}END`;
    renderMessage(mkMessage({ sender_type: "system", sender_id: null, body: long }));
    expect(screen.getByTestId("group-system-toggle")).toHaveTextContent("Round 3");
    expect(screen.getByTestId("group-message-system")).not.toHaveTextContent(/END$/);
  });

  it("shows no speaker name for a system line", () => {
    renderMessage(mkMessage({ sender_type: "system", sender_id: null, body: "Gate opened." }));
    expect(screen.queryByText("Alpha")).not.toBeInTheDocument();
  });
});

describe("GroupMessage — pending", () => {
  it("dims an unconfirmed message and says what it is waiting for", () => {
    renderMessage(mkMessage({ sender_type: "user", body: "Not yet confirmed", pending: true }), {
      isOwn: true,
    });
    const bubble = screen.getByTestId("group-message-user");
    expect(bubble.style.opacity).toBe("0.6");
    expect(bubble).toHaveAttribute("title", "Will reach the group with the next round.");
  });

  it("leaves a confirmed message at full opacity and without a title", () => {
    renderMessage(mkMessage({ sender_type: "user", body: "Confirmed" }), { isOwn: true });
    const bubble = screen.getByTestId("group-message-user");
    expect(bubble.style.opacity).toBe("");
    expect(bubble).not.toHaveAttribute("title");
  });
});

describe("GroupMessage — lange System-Nachrichten", () => {
  const longBody = [
    "# Group: Spark-Standard — Round 2/3",
    "",
    "## Ziel",
    "Entscheide, ob DFlash2 Standard wird.",
    "",
    "## Deine Aufgabe",
    "x".repeat(400),
  ].join("\n");

  it("collapses a round brief and shows its first line as the label", () => {
    render(
      <GroupMessage
        message={mkMessage({ sender_type: "system", sender_id: null, body: longBody })}
        senderName={null}
        senderEmoji={null}
        isOwn={false}
      />,
    );
    expect(screen.getByTestId("group-system-toggle")).toHaveAttribute("aria-expanded", "false");
    expect(screen.getByText("Group: Spark-Standard — Round 2/3")).toBeInTheDocument();
    expect(screen.queryByTestId("group-system-body")).not.toBeInTheDocument();
  });

  it("reveals the full text on click and hides it again", async () => {
    const user = userEvent.setup({ delay: null });
    render(
      <GroupMessage
        message={mkMessage({ sender_type: "system", sender_id: null, body: longBody })}
        senderName={null}
        senderEmoji={null}
        isOwn={false}
      />,
    );
    await user.click(screen.getByTestId("group-system-toggle"));
    expect(screen.getByTestId("group-system-body")).toHaveTextContent("Entscheide, ob DFlash2 Standard wird.");
    expect(screen.getByTestId("group-system-toggle")).toHaveAttribute("aria-expanded", "true");

    await user.click(screen.getByTestId("group-system-toggle"));
    expect(screen.queryByTestId("group-system-body")).not.toBeInTheDocument();
  });

  it("renders an opened synthesis order as markdown, not as raw text (03.09.2026)", async () => {
    const user = userEvent.setup({ delay: null });
    const body = [
      "@rex — synthesis turn round 2/2",
      "",
      "## Contributions of this round",
      "",
      "### @beta",
      "Mein Beitrag.",
      "",
      "**Format (Pflicht):**",
      "",
      "| Motor | t/s |",
      "|---|---|",
      "| DFlash2 | 423 |",
      "",
      "x".repeat(400),
    ].join("\n");
    render(
      <GroupMessage
        message={mkMessage({ sender_type: "system", sender_id: null, body })}
        senderName={null}
        senderEmoji={null}
        isOwn={false}
      />,
    );
    await user.click(screen.getByTestId("group-system-toggle"));
    const opened = screen.getByTestId("group-system-body");
    expect(within(opened).getByRole("heading", { name: "Contributions of this round" })).toBeInTheDocument();
    expect(within(opened).getByRole("heading", { name: "@beta" })).toBeInTheDocument();
    expect(within(opened).getByRole("table")).toBeInTheDocument();
    expect(within(opened).getByRole("cell", { name: "423" })).toBeInTheDocument();
    // The markdown characters themselves must no longer be visible.
    expect(opened).not.toHaveTextContent("## Contributions");
    expect(opened).not.toHaveTextContent("**Format");
  });

  it("keeps a short system note open — a timeout line is only useful unbidden", () => {
    render(
      <GroupMessage
        message={mkMessage({
          sender_type: "system",
          sender_id: null,
          body: "⏳ Timeout — skipped: @rex (no answer after 600s).",
        })}
        senderName={null}
        senderEmoji={null}
        isOwn={false}
      />,
    );
    expect(screen.queryByTestId("group-system-toggle")).not.toBeInTheDocument();
    expect(screen.getByTestId("group-message-system")).toHaveTextContent("skipped: @rex");
  });
});

describe("GroupMessage — open agent contributions", () => {
  // Operator request 2026-09-08: contributions are OPEN by default, rendered cleanly as
  // markdown — the room reads like a chat, not like an
  // inbox with subject lines. The chevron stays as the handle for collapsing; the
  // header line then shows the excerpt ONLY in the collapsed state.
  it("starts open: name, clock and the full markdown body, no excerpt", () => {
    renderMessage(mkMessage({ body: "My position first.\n\nThis is **important**." }));
    const toggle = screen.getByTestId("group-contribution-toggle");
    expect(toggle).toHaveAttribute("aria-expanded", "true");
    expect(toggle).toHaveTextContent("Alpha");
    expect(toggle).not.toHaveTextContent("My position first.");
    expect(screen.getByTestId("group-contribution-body")).toHaveTextContent("My position first.");
    expect(screen.getByText("important").tagName).toBe("STRONG");
  });

  it("folds on click to header + first line and opens again", async () => {
    const user = userEvent.setup({ delay: null });
    renderMessage(mkMessage({ body: "Erste Zeile.\n\nDann viele Belege." }));
    await user.click(screen.getByTestId("group-contribution-toggle"));
    const toggle = screen.getByTestId("group-contribution-toggle");
    expect(toggle).toHaveAttribute("aria-expanded", "false");
    expect(toggle).toHaveTextContent("Erste Zeile.");
    expect(screen.queryByTestId("group-contribution-body")).not.toBeInTheDocument();
    expect(screen.queryByText("Dann viele Belege.")).not.toBeInTheDocument();

    await user.click(toggle);
    expect(screen.getByTestId("group-contribution-body")).toHaveTextContent("Dann viele Belege.");
  });

  it("follows a fold-all order from the room and keeps following later orders", () => {
    const { rerender } = renderMessage(mkMessage({ body: "Zeile 1.\n\nRest." }), {
      foldAll: { open: true, epoch: 0 },
    });
    expect(screen.getByTestId("group-contribution-toggle")).toHaveAttribute("aria-expanded", "true");
    rerender(
      <GroupMessage
        message={mkMessage({ body: "Zeile 1.\n\nRest." })}
        senderName="Alpha"
        senderEmoji="🤖"
        isOwn={false}
        foldAll={{ open: false, epoch: 1 }}
      />,
    );
    expect(screen.getByTestId("group-contribution-toggle")).toHaveAttribute("aria-expanded", "false");
    rerender(
      <GroupMessage
        message={mkMessage({ body: "Zeile 1.\n\nRest." })}
        senderName="Alpha"
        senderEmoji="🤖"
        isOwn={false}
        foldAll={{ open: true, epoch: 2 }}
      />,
    );
    expect(screen.getByTestId("group-contribution-toggle")).toHaveAttribute("aria-expanded", "true");
  });

  it("renders a GFM table inside a contribution", () => {
    const body = "Vergleich:\n\n| Motor | t/s |\n|---|---|\n| DFlash2 | 423 |\n| vLLM | 56 |";
    renderMessage(mkMessage({ body }));
    expect(screen.getByRole("table")).toBeInTheDocument();
    expect(screen.getByRole("columnheader", { name: "Motor" })).toBeInTheDocument();
    expect(screen.getByRole("cell", { name: "423" })).toBeInTheDocument();
  });

  it("can be asked to start folded (defaultOpen=false) and opens on click", async () => {
    const user = userEvent.setup({ delay: null });
    renderMessage(mkMessage({ body: "ZIEL ERREICHT: DFlash2 wird Standard." }), { defaultOpen: false });
    expect(screen.getByTestId("group-contribution-toggle")).toHaveAttribute("aria-expanded", "false");
    await user.click(screen.getByTestId("group-contribution-toggle"));
    expect(screen.getByTestId("group-contribution-toggle")).toHaveAttribute("aria-expanded", "true");
    expect(screen.getByTestId("group-contribution-body")).toHaveTextContent("DFlash2 wird Standard.");
    await user.click(screen.getByTestId("group-contribution-toggle"));
    expect(screen.queryByTestId("group-contribution-body")).not.toBeInTheDocument();
  });

  it("leaves the operator's own bubble alone — no expander there", () => {
    renderMessage(mkMessage({ sender_type: "user", body: "Langer Auftrag. ".repeat(60) }), {
      isOwn: true,
    });
    expect(screen.queryByTestId("group-contribution-toggle")).not.toBeInTheDocument();
    expect(screen.getByTestId("group-message-user")).toHaveTextContent("Langer Auftrag.");
  });

  it("leaves system messages on their own mechanism (regression)", () => {
    const long = `# Group: Spark — Round 2/3\n\n${"Task text. ".repeat(60)}`;
    renderMessage(mkMessage({ sender_type: "system", sender_id: null, body: long }));
    expect(screen.getByTestId("group-system-toggle")).toHaveTextContent("Group: Spark — Round 2/3");
    expect(screen.queryByTestId("group-contribution-toggle")).not.toBeInTheDocument();
  });

  it("folds several machine tasks of a round into ONE line", async () => {
    const user = userEvent.setup();
    renderMessage(
      mkMessage({
        sender_type: "system",
        body: "# Group: Test — Round 1/2\n" + "x".repeat(400),
      }),
      { alsoContains: ["@lead — synthesis turn round 1/2.\n" + "y".repeat(400)] },
    );
    expect(screen.getAllByTestId("group-system-toggle")).toHaveLength(1);
    expect(screen.getByTestId("group-system-toggle")).toHaveTextContent("+1");
    await user.click(screen.getByTestId("group-system-toggle"));
    const body = screen.getByTestId("group-system-body");
    expect(body).toHaveTextContent("Group: Test");
    expect(body).toHaveTextContent("synthesis turn");
  });
});

describe("contributionExcerpt — the one line on the expander", () => {
  it("takes the first non-empty line and strips markdown decoration", () => {
    expect(contributionExcerpt("\n\n## **Fazit**: DFlash2 gewinnt\n\nMehr…")).toBe("Fazit: DFlash2 gewinnt");
  });

  it("reads a table's header row as a phrase, not as pipes", () => {
    expect(contributionExcerpt("| Motor | t/s |\n|---|---|\n| DFlash2 | 423 |")).toBe("Motor · t/s");
  });

  it("drops list markers and quotes", () => {
    expect(contributionExcerpt("- erster Punkt")).toBe("erster Punkt");
    expect(contributionExcerpt("> Zitat")).toBe("Zitat");
  });

  it("is empty for an empty body", () => {
    expect(contributionExcerpt("")).toBe("");
  });
});

describe("GroupMessage — Bewegung", () => {
  // design-dna: micro-feedback 100-150 ms, transitions 200-300 ms, only
  // transform/opacity, respect reduced-motion. The chevron ROTATES
  // (one icon that rotates) instead of jumping between two icons; the body
  // unfolds (unfold) instead of appearing.
  it("uses one chevron that rotates closed instead of swapping icons", async () => {
    const user = userEvent.setup({ delay: null });
    renderMessage(mkMessage({ body: "Erste Zeile.\n\nMehr." }));
    const chevron = screen.getByTestId("group-contribution-chevron");
    expect(chevron).toHaveAttribute("data-open", "true");
    await user.click(screen.getByTestId("group-contribution-toggle"));
    expect(screen.getByTestId("group-contribution-chevron")).toHaveAttribute("data-open", "false");
  });

  it("wraps the opened body in an Unfold so it can fold with motion", () => {
    renderMessage(mkMessage({ body: "Erste Zeile.\n\nMehr." }));
    const body = screen.getByTestId("group-contribution-body");
    expect(body.closest("[data-testid='unfold']")).not.toBeNull();
  });

  it("folds the system letter through the same Unfold", async () => {
    const user = userEvent.setup({ delay: null });
    const long = "# Group: X — Round 1/2\n\n" + "Zeile.\n".repeat(40);
    render(
      <GroupMessage
        message={mkMessage({ sender_type: "system", sender_id: null, body: long })}
        senderName={null}
        senderEmoji={null}
        isOwn={false}
      />,
    );
    expect(screen.getByTestId("group-system-chevron")).toHaveAttribute("data-open", "false");
    await user.click(screen.getByTestId("group-system-toggle"));
    expect(screen.getByTestId("group-system-body").closest("[data-testid='unfold']")).not.toBeNull();
  });
});

describe("GroupMessage — attachments from an agent (mc msg --attach)", () => {
  // The agent attaches the file via an `[Anhang: <pfad>]` line — the same
  // format as the operator composer in the 1:1 chat. In the group room this must become
  // a tile, not a visible path line (live finding 2026-09-07:
  // "screenshots technically not possible").
  const shot = "/Users/x/.mc/references/agent/a1/0123456789abcdef-mockup.png";

  it("renders an image tile for the attachment and hides the path line", async () => {
    renderMessage(mkMessage({ body: `Mockup 3, hybrid.\n[Anhang: ${shot}]` }));
    expect(screen.getByTestId("attachment-image")).toBeInTheDocument();
    expect(screen.getByText("Mockup 3, hybrid.")).toBeInTheDocument();
    expect(screen.queryByText(/\[Anhang:/)).not.toBeInTheDocument();
  });

  it("keeps the path line out of the collapsed excerpt", () => {
    renderMessage(mkMessage({ body: `[Anhang: ${shot}]\nJust one image.` }), { defaultOpen: false });
    const toggle = screen.getByTestId("group-contribution-toggle");
    expect(toggle).toHaveTextContent("Just one image.");
    expect(toggle).not.toHaveTextContent("Anhang:");
  });

  it("shows the file name as excerpt when the message is only an attachment", () => {
    renderMessage(mkMessage({ body: `[Anhang: ${shot}]` }), { defaultOpen: false });
    const toggle = screen.getByTestId("group-contribution-toggle");
    expect(toggle).toHaveTextContent("mockup.png");
    expect(toggle).not.toHaveTextContent("Anhang:");
    expect(toggle).not.toHaveTextContent("0123456789abcdef");
  });
});
