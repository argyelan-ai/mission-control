"use client";

/**
 * GroupMessage - one message in the group thread (ADR-075).
 *
 * Three registers instead of speaker colours: the operator's contribution is a
 * right-aligned bubble, an agent contribution sits flat on the left with avatar + name, system lines
 * (round briefs, gate notes) run centred and quiet in the middle.
 * The distinction deliberately rests on shape and position - the palette stays
 * achromatic, because colour in the control room means state and not identity;
 * with ten speakers a colour scale would be mere decoration anyway.
 *
 * Mentions (`message.mentions`) are NOT rendered additionally: they
 * are already in the text, and the displayed text is never rewritten.
 *
 * Agent contributions are shown OPEN (operator's wish 2026-09-08: read the room like a
 * chat, cleanly set Markdown, nothing to unfold). The
 * wall-of-text concern from 09-02 (back then: everything collapsed, only the lead verdict
 * open) is now solved by the writing contract in the round brief: short in the room,
 * details as a file attachment. The chevron remains as a handle for collapsing -
 * when collapsed the header line shows avatar, name, time and the first line.
 * `foldAll` is the collective command from the room header ("collapse/open all"):
 * every new epoch sets the state, after that one may click individually again.
 * System briefs keep their own expander (machine job, one
 * reads it only on suspicion). See ADR-075, point F.
 */
import { useEffect, useState } from "react";
import { useTranslations } from "next-intl";
import { ChevronRight } from "lucide-react";
import { Unfold } from "@/components/ui/Unfold";
import { C } from "@/lib/colors";
import { EntityIcon } from "@/components/shared/EntityIcon";
import { MarkdownContent } from "@/components/chat/MarkdownContent";
import { splitAttachments } from "@/components/chat/attachments";
import { ChatAttachmentTile } from "@/components/chat/ChatAttachmentTile";
import type { GroupMessage as GroupMessageData } from "@/lib/groupTypes";

interface GroupMessageProps {
  message: GroupMessageData;
  /** Resolved display name of the sender; null = unknown -> then we show
   *  no name rather than a UUID or an invented placeholder. */
  senderName: string | null;
  senderEmoji: string | null;
  isOwn: boolean;
  /** Predecessor is from the same speaker -> omit the header line, so that a
   *  multi-part contribution reads as one block instead of staccato. */
  groupWithPrevious?: boolean;
  /** Further machine jobs that directly followed this one. They are carried
   *  under THIS expander instead of getting their own lines:
   *  otherwise per round the brief, timeout note and synthesis job stood as
   *  three lines between two contributions one wants to compare. */
  alsoContains?: string[];
  /** Start open - only for the lead verdict at the end of the round. Everything else
   *  collapses, so that the room stays calm. */
  defaultOpen?: boolean;
  /** Collective command from the room header: on every new `epoch` the contribution
   *  takes on `open`. Epoch 0 means "never pressed" and changes nothing. */
  foldAll?: { open: boolean; epoch: number };
}

/** From this length a system message is collapsed. Round briefs and
 *  synthesis jobs are 1000-5000 characters, timeout notes ~60 -
 *  there is plenty of room in between, the limit need not be finely tuned. */
const SYSTEM_COLLAPSE_CHARS = 240;

/** The one line on the collapsed contribution: first non-empty line,
 *  stripped of Markdown ornament. Nothing is parsed that one does not see -
 *  only heading marks, emphasis, list bullets, quote marks and the
 *  pipes of a table row (which becomes the phrase "A · B"). Truncation is done by
 *  CSS (`truncate`), not here - only the screen knows the width. */
export function contributionExcerpt(body: string): string {
  const line = (body ?? "").split("\n").find((l) => l.trim()) ?? "";
  let out = line.trim();
  if (out.startsWith("|")) {
    out = out
      .split("|")
      .map((c) => c.trim())
      .filter(Boolean)
      .join(" · ");
  }
  return out
    .replace(/^#{1,6}\s+/, "")
    .replace(/^(?:[-*+]|\d+[.)])\s+/, "")
    .replace(/^>\s*/, "")
    .replace(/(\*\*|__|~~|`)/g, "")
    .replace(/(^|[^\w])[*_](?=\S)/g, "$1")
    .replace(/(?<=\S)[*_](?=[^\w]|$)/g, "")
    .replace(/\s+/g, " ")
    .trim();
}

/** HH:MM, 24h, de-CH. A broken timestamp must not kill the header
 *  line - then the clock time is omitted instead of showing "Invalid Date". */
function formatClock(raw: string | null | undefined): string | null {
  if (!raw) return null;
  const d = new Date(raw);
  if (Number.isNaN(d.getTime())) return null;
  return d.toLocaleTimeString("de-CH", { hour: "2-digit", minute: "2-digit", hour12: false });
}

export function GroupMessage({
  message,
  senderName,
  senderEmoji,
  isOwn,
  groupWithPrevious = false,
  alsoContains,
  defaultOpen = true,
  foldAll,
}: GroupMessageProps) {
  const t = useTranslations("sessions.groups");
  // Start collapsed: the history belongs to the contributions, not to the engine's
  // jobs. Whoever wants to know what exactly was commissioned expands it.
  const [systemOpen, setSystemOpen] = useState(false);
  // Contributions start open (operator's wish 2026-09-08). The state lives per
  // message (key = message.id in the history) and therefore survives
  // reloading/scrolling.
  const [open, setOpen] = useState(defaultOpen);
  const foldEpoch = foldAll?.epoch ?? 0;
  const foldOpen = foldAll?.open ?? true;
  useEffect(() => {
    if (foldEpoch > 0) setOpen(foldOpen);
    // Only the epoch counts: the same command twice is meant twice.
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [foldEpoch]);

  const pending = message.pending === true;
  // Dimmed instead of a spinner: the message is already there, it just has not been
  // acknowledged yet. The title says what it is waiting for - without using up
  // a line of its own that would have to disappear again right after confirmation.
  const pendingStyle = pending ? { opacity: 0.6 } : undefined;
  const pendingTitle = pending ? t("composerQueuedNote") : undefined;

  if (message.sender_type === "system") {
    const body = message.body ?? "";
    const lines = body.split("\n");
    // The first non-empty line IS already the summary - the
    // round brief begins with "# Group: ... - Round 1/2", the synthesis job
    // with "@beta - synthesis turn round 2/2". So nothing is parsed
    // here and nothing guessed: what stands at the top stands on the button.
    const summary = (lines.find((l) => l.trim()) ?? "").replace(/^#+\s*/, "").trim();
    const merged = alsoContains ?? [];
    // The separator line shows that several jobs stand here -
    // otherwise the expanded block would read as one single long text.
    // As a Markdown rule (---), because since 2026-09-03 the block is rendered
    // as Markdown: round brief and synthesis job carry headings,
    // bold text and the format table - as raw text that was unreadable.
    const fullBody = merged.length
      ? [body, ...merged].join("\n\n---\n\n")
      : body;
    const long =
      merged.length > 0 || body.length > SYSTEM_COLLAPSE_CHARS || lines.length > 3;

    // Short system lines (timeout note, status change) stay open: they are
    // one line long and important exactly when one is not looking for them.
    if (!long) {
      return (
        <div className="w-full px-4 md:px-5 py-2">
          <div
            data-testid="group-message-system"
            data-sender-type="system"
            title={pendingTitle}
            className="mx-auto max-w-[70ch] text-center font-mono text-[11px] leading-[1.7] whitespace-pre-wrap"
            style={{ color: C.textDim, ...pendingStyle }}
          >
            {body}
          </div>
        </div>
      );
    }

    // Long machine jobs (round brief, synthesis turn) would otherwise flood
    // the history: several thousand characters of instruction between two contributions that
    // the reader actually wants to compare. Collapsed like a thinking block -
    // what stays visible is THAT the engine granted the floor, and to whom.
    return (
      <div className="w-full px-4 md:px-5 py-2">
        <div
          data-testid="group-message-system"
          data-sender-type="system"
          className="mx-auto max-w-[70ch]"
          style={pendingStyle}
        >
          <button
            type="button"
            onClick={() => setSystemOpen((v) => !v)}
            aria-expanded={systemOpen}
            title={pendingTitle}
            data-testid="group-system-toggle"
            className="w-full flex items-center gap-1.5 text-left bg-transparent border-0 p-0 cursor-pointer"
          >
            <ChevronRight
              size={12}
              data-testid="group-system-chevron"
              data-open={systemOpen}
              className="shrink-0 chevron-turn"
              style={{ color: C.textDim }}
            />
            <span
              // textMuted, not textDim: colors.ts says of textDim
              // explicitly "decoration / inactive icons ONLY - never body
              // text". The label IS text; the chevron next to it may
              // stay decorative.
              className="font-mono text-[11px] truncate"
              style={{ color: C.textMuted }}
            >
              {merged.length ? `${summary} · +${merged.length}` : summary}
            </span>
          </button>

          <Unfold open={systemOpen}>
            <div
              data-testid="group-system-body"
              className="mt-1.5 ml-5 max-h-[360px] overflow-auto text-[13px] leading-[1.6] p-2.5 rounded-sm scroll-quiet [&>*:last-child]:mb-0"
              style={{
                background: "var(--color-bg-elevated)",
                color: C.textMuted,
                border: `1px solid ${C.border}`,
              }}
            >
              <MarkdownContent content={fullBody} compact />
            </div>
          </Unfold>
        </div>
      </div>
    );
  }

  if (message.sender_type === "user") {
    return (
      <div className="w-full px-4 md:px-5 py-2">
        <div
          data-testid="group-message-user"
          data-sender-type="user"
          title={pendingTitle}
          className={`${isOwn ? "ml-auto" : ""} w-fit max-w-[85%] min-w-0 rounded-xl px-3 py-2 text-[14px] leading-[1.6] whitespace-pre-wrap`}
          style={{
            background: C.bgElevated,
            border: `1px solid ${C.border}`,
            color: C.textPrimary,
            ...pendingStyle,
          }}
        >
          {/* The alignment carries the speaker visually; a screen reader cannot
              hear "right", so the label stays as sr-only. */}
          {isOwn && <span className="sr-only">{t("you")}</span>}
          {message.body}
        </div>
      </div>
    );
  }

  const clock = formatClock(message.created_at);
  // Attachments arrive as an `[Anhang: <pfad>]` line in the text (`mc msg --attach`, lang-de-ok
  // same format as the operator composer in the 1:1 chat). In the room this
  // becomes a tile; nobody sees the path line itself - not even in
  // the collapsed header line. A contribution consisting ONLY of an image
  // carries the file name as a handle.
  const parsed = splitAttachments(message.body);
  const excerpt =
    contributionExcerpt(parsed.text) || parsed.attachments.map((a) => a.name).join(" · ");

  return (
    // Speaker gutter instead of a flush edge (operator finding 2026-08-22): a
    // narrow column on the left holds the avatar, the text indents to name height
    // - so the history reads as a room with people in it, not as a
    // log. The header line stays even for the same speaker: collapsed it
    // IS the contribution and the handle to open it.
    <div className={`w-full px-4 md:px-5 ${groupWithPrevious ? "pt-0.5 pb-1" : "pt-2 pb-1"}`}>
      <div className="flex gap-2.5">
        <div
          data-testid="group-speaker-gutter"
          className="w-7 shrink-0 flex justify-center pt-[3px]"
        >
          <EntityIcon value={senderEmoji} size={18} style={{ color: C.textSecondary }} />
        </div>
        <div
          data-testid="group-message-agent"
          data-sender-type="agent"
          className="min-w-0 flex-1"
          style={pendingStyle}
        >
          <button
            type="button"
            onClick={() => setOpen((v) => !v)}
            aria-expanded={open}
            title={pendingTitle}
            data-testid="group-contribution-toggle"
            // Whole line clickable, without a border: the handle should not be louder
            // than the text it shows. Brighten instead of changing colour.
            className="w-full flex items-baseline gap-2 text-left bg-transparent border-0 p-0 cursor-pointer opacity-90 hover:opacity-100 transition-opacity"
          >
            <ChevronRight
              size={12}
              data-testid="group-contribution-chevron"
              data-open={open}
              className="shrink-0 self-center chevron-turn"
              style={{ color: C.textDim }}
            />
            {senderName && (
              <span
                className="shrink-0 font-mono text-[11px] font-medium"
                style={{ color: C.textSecondary }}
              >
                {senderName}
              </span>
            )}
            {clock && (
              <span className="shrink-0 font-mono text-[11px]" style={{ color: C.textDim }}>
                {clock}
              </span>
            )}
            {!open && (
              // Excerpt only when collapsed: when open the first line is directly
              // below anyway, doubled it would be noise.
              <span
                className="min-w-0 truncate text-[13px]"
                style={{ color: C.textMuted }}
              >
                {excerpt}
              </span>
            )}
          </button>
          <Unfold open={open}>
            <div
              data-testid="group-contribution-body"
              // Reading width instead of panel width - the same cap as in the 1:1 chat,
              // so that an agent contribution does not read differently here than there.
              className="mt-1 max-w-[76ch] min-w-0 text-[14px] leading-[1.7] [&>*:last-child]:mb-0"
            >
              {parsed.text && <MarkdownContent content={parsed.text} />}
              {parsed.attachments.length > 0 && (
                <div className="mt-2 flex flex-wrap gap-2" data-testid="group-attachments">
                  {parsed.attachments.map((a) => (
                    <ChatAttachmentTile key={a.path} att={a} />
                  ))}
                </div>
              )}
            </div>
          </Unfold>
        </div>
      </div>
    </div>
  );
}
