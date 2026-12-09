"use client";

import { AlertTriangle, Clock, Mic, Pencil, Users, X } from "lucide-react";
import { useTranslations } from "next-intl";
import { C, STATUS_TEXT, alpha } from "@/lib/colors";
import { MarkdownContent } from "@/components/chat/MarkdownContent";
import { splitAttachments } from "./attachments";
import { parseVoiceMessage } from "@/components/voice/live/voiceMessage";
import { ChatAttachmentTile } from "./ChatAttachmentTile";
import { ClampedContent, USER_CLAMP_MAX_PX } from "./ClampedContent";
import { ChatErrorCard } from "./ChatErrorCard";
import { ChatNoticeCard } from "./ChatNoticeCard";
import { SwitchCard } from "./SwitchCard";
import { EventCard } from "./EventCard";
import { QuoteReplyButton } from "./QuoteReplyButton";
import type { MessageEvent } from "@/lib/chatTypes";

// Still importable from here (tests, ChatView) - the implementation has
// moved to ClampedContent.tsx so that the event card can share it.
export { USER_CLAMP_MAX_PX };
import type { EchoStatus } from "@/hooks/useChatStream";
import type { Harness, HostHarness } from "@/lib/types";

/** The assistant answer's row and text box. Shared with StreamingAnswer: the
 *  running answer must sit in exactly this box, or the hand-off to the
 *  finished message jumps. */
export const ASSISTANT_ROW_CLASS = "w-full px-4 md:px-5 py-3 md:py-4";
/* Reading measure, not island width: at full desktop width a line ran ~95
   characters, well past where the eye loses its place. Capped in `ch` so it
   stays a measure and not a magic pixel number. */
export const ASSISTANT_TEXT_CLASS = "text-[14px] leading-[1.7] max-w-[76ch] min-w-0 break-words [&>*:last-child]:mb-0";

function ClampedUserContent({ text }: { text: string }) {
  return (
    // `break-words` is load-bearing here, not cosmetic: the bubble is a
    // flex child with `max-w-[85%]`, so its width comes from its content
    // (shrink-to-fit). Without a wrap rule an unbreakable word counts with
    // its full width toward min-content, the bubble grows beyond that
    // and gives the transcript scrollbar a horizontal scroll range - every
    // line of the history then starts outside the viewport.
    // `min-w-0` on the same element does not help: it caps the
    // minimum width, not the maximum width derived from the content.
    <ClampedContent text={text} testId="user-message-content" className="break-words [&>*:last-child]:mb-0">
      <MarkdownContent content={text} compact />
    </ClampedContent>
  );
}

/**
 * One transcript message.
 *
 * The two roles get deliberately different shapes, the way the Claude app
 * does it: what the agent said is the page — full width, reading measure,
 * generous leading, no container. What the operator said is an aside — a
 * right-aligned bubble that reads as "this came from outside", capped at 85%
 * so the asymmetry itself carries the speaker. That removes the need for a
 * visible "Du" label; it stays as screen-reader text, since alignment is not
 * information a screen reader can hear.
 */
/** Pull attachment lines out of the text: the history should show a tile, not a
 *  raw path. The text stays the only source - the history is the
 *  CLI's transcript, not our database (see attachments.ts). */
/**
 * What a send mid-turn actually does, per CLI. Claude Code QUEUES it until the
 * running turn ends. omp's TUI treats Enter as a STEERING message: it lands
 * after the running tool call and cuts the rest of that batch short — waiting
 * for the turn would be the wrong promise there. A headless (ACP) agent has no
 * TUI: its chat daemon holds the message and sends it when the reply ends —
 * a follow-up again, whatever the harness (operator finding 09.10.2026).
 */
function isSteer(harness: Harness | HostHarness | null | undefined, headless: boolean): boolean {
  return harness === "omp" && !headless;
}

export function ChatMessage({
  ev,
  showModel = false,
  echoStatus,
  onWithdraw,
  onEdit,
  harness,
  headless = false,
  live = false,
}: {
  ev: MessageEvent;
  showModel?: boolean;
  /** Set only for a locally-echoed send that the transcript hasn't confirmed
   *  yet (see useChatStream's optimistic echo). Absent = a real transcript
   *  message, which needs no qualifier. */
  echoStatus?: EchoStatus;
  /** Only meaningful while `echoStatus === "queued"`: the CLI still holds the
   *  message, so it can be taken back (withdraw) or taken back into the
   *  composer (edit). Absent = no buttons. */
  onWithdraw?: () => void;
  onEdit?: () => void;
  /** The CLI behind the agent. A mid-turn send means something different per
   *  harness (see `queuedNote`), so the waiting line names the right thing. */
  harness?: Harness | HostHarness | null;
  /** The agent chats over ACP (`agent.headless_chat`): a mid-turn send is
   *  held by the chat daemon as a follow-up and can be taken back there. */
  headless?: boolean;
  /** Only for rows "from outside": the agent is working on exactly
   *  this event right now (latest event + state `working`). Moves the
   *  motif; everything else stays the same. */
  live?: boolean;
}) {
  const t = useTranslations("chat");
  const tv = useTranslations("voiceLive");
  // Feedback from a subagent / another session. Claude Code files
  // it as an ordinary USER turn - without special handling it would appear
  // as a right-aligned bubble, i.e. as something the operator typed
  // themselves (operator finding 2026-08-19: "really weird stuff"). It therefore gets
  // its own quiet line: recognisably foreign, without dominating
  // the history.
  // A failure of the chat daemon is not feedback but a
  // state - it gets its own red card instead of the neutral
  // strip (spec docs/specs/chat-over-acp.md).
  if (ev.role === "teammate" && ev.source?.kind === "error") {
    return <ChatErrorCard ev={ev} />;
  }
  // A decision by MC for the operator (e.g. model fallback after
  // a runtime switch) - visible, but not an error.
  if (ev.role === "teammate" && ev.source?.kind === "notice") {
    return <ChatNoticeCard ev={ev} />;
  }
  // A switch of the chat to another pair (ADR-105) - from MC's
  // recording, not from the transcript.
  if (ev.role === "teammate" && ev.source?.kind === "switch" && ev.switchInfo) {
    return <SwitchCard info={ev.switchInfo} />;
  }
  if (ev.role === "teammate" && ev.source) {
    return <EventCard ev={ev} source={ev.source} live={live} />;
  }
  if (ev.role === "teammate") {
    return (
      <div className="w-full px-4 md:px-5 py-1.5">
        <div
          data-testid="teammate-row"
          className="flex items-start gap-2 px-3 py-2 rounded-lg text-[13px] leading-[1.5]"
          style={{ background: C.bgHover, border: `1px solid ${C.borderSubtle}` }}
        >
          <Users size={13} className="mt-0.5 shrink-0" style={{ color: C.textMuted }} aria-hidden="true" />
          <div className="min-w-0">
            {ev.teammate && (
              <span className="font-mono text-[11px] mr-2" style={{ color: C.textMuted }}>
                {ev.teammate}
              </span>
            )}
            {/* The text used to sit in a bare <span>, and globals.css
                has no global wrap rule. Measured in Chromium at 390px:
                a truly unbreakable word (122 characters without
                punctuation) becomes 947.9px wide and gives the PAGE a
                horizontal scrollbar; multi-line payloads collapse to
                one line. The most common JSON does wrap on its
                commas by itself in Chromium - but feedback is
                arbitrary text, and since bundled blocks arrive
                individually, multi-line payloads are the normal case. */}
            <ClampedContent
              text={ev.text}
              testId="teammate-text"
              className="break-words whitespace-pre-wrap"
              style={{ color: C.textSecondary }}
            >
              {ev.text}
            </ClampedContent>
          </div>
        </div>
      </div>
    );
  }

  // `splitAttachments` deliberately stands HERE and not above: its
  // result is only read in this branch. Above, it ran for every teammate and
  // assistant row - full `split("\n")`, regex per line, `join` - and
  // was thrown away entirely. ChatMessage is not memoised, so this occurred
  // on every stream tick for every visible row.
  if (ev.role === "user") {
    // Passed on by the live voice (voice PR 2): marker and agent note are
    // hidden, a small label says where it came from, and the operator's own
    // words stay visible next to the voice's wording.
    const voice = parseVoiceMessage(ev.text);
    const parsed = splitAttachments(voice ? voice.text : ev.text);
    const voiceLabel = voice ? (
      <div
        data-testid="voice-label"
        className="mb-1 flex items-center gap-1 text-xs"
        style={{ color: C.textMuted }}
      >
        <Mic size={12} aria-hidden="true" />
        {tv("byVoice")}
      </div>
    ) : null;
    const voiceVerbatim = voice?.verbatim ? (
      <div data-testid="voice-verbatim" className="mt-1 text-xs" style={{ color: C.textMuted }}>
        {tv("verbatim")}: „{voice.verbatim}“
      </div>
    ) : null;
    const unconfirmed = echoStatus === "unconfirmed";
    // Queued and starting are WAITS, not problems: the CLI genuinely holds a
    // message sent mid-turn until the turn ends, and a booting agent will get it
    // shortly. They say what they are waiting for and stay out of the way.
    const steer = isSteer(harness, headless);
    const waitingNote =
      echoStatus === "queued"
        ? t(steer ? "queue.steer" : "queue.queued")
        : echoStatus === "starting"
          ? t("queue.starting")
          : null;
    // A held message can be taken back where something holds it: Claude
    // Code's queue (Up pops it into the input line, Ctrl+U clears it) and the
    // chat daemon of a headless agent (`queue_clear`). omp's TUI consumes a
    // steer after the running tool call; there is nothing to pull back there.
    const canWithdraw = echoStatus === "queued" && !steer;
    if (echoStatus === "queued") {
      // Not a turn yet, so not a bubble: while the CLI holds the message it
      // sits as a small inset line under the running answer — the way Codex
      // and Claude Code stack queued input — and grows into a real bubble the
      // moment the transcript confirms it (operator wish 03.09.2026).
      return (
        <div className="w-full px-4 md:px-5 py-1 flex justify-end">
          <div
            data-testid="echo-bubble"
            data-echo-status={echoStatus}
            data-echo-compact="true"
            className="max-w-[70%] min-w-0 pl-3 pr-3 py-1.5 text-[13px] leading-[1.5] animate-fade-in"
            style={{
              color: C.textSecondary,
              borderRight: `2px solid ${C.borderSubtle}`,
              borderRadius: "var(--radius-sm)",
              background: alpha(C.bgElevated, 0.5),
            }}
          >
            <span className="sr-only">{t("you")}</span>
            {voiceLabel}
            {parsed.attachments.length > 0 && (
              <div className="flex flex-col gap-1.5 mb-1">
                {parsed.attachments.map((a) => (
                  <ChatAttachmentTile key={a.path} att={a} />
                ))}
              </div>
            )}
            {parsed.text && (
              <div className="whitespace-pre-wrap break-words line-clamp-2">{parsed.text}</div>
            )}
            {voiceVerbatim}
            <div
              className="mt-1 flex items-center gap-2.5 text-[11.5px]"
              style={{ color: C.textMuted }}
            >
              {/* A symbol, not a sentence: the meaning sits on the icon as its
                  tooltip / accessible name (Mark, 03.09.2026). */}
              <span role="img" aria-label={waitingNote ?? undefined} title={waitingNote ?? undefined} className="inline-flex">
                <Clock size={12} aria-hidden="true" />
              </span>
              {canWithdraw && (onWithdraw || onEdit) && (
                <span className="ml-auto flex items-center gap-1.5">
                  {onEdit && (
                    <button
                      type="button"
                      onClick={onEdit}
                      aria-label={t("queue.edit")}
                      title={t("queue.edit")}
                      className="inline-flex p-0.5 rounded hover:opacity-100 opacity-70"
                      style={{ color: C.textSecondary }}
                    >
                      <Pencil size={12} aria-hidden="true" />
                    </button>
                  )}
                  {onWithdraw && (
                    <button
                      type="button"
                      onClick={onWithdraw}
                      aria-label={t("queue.withdraw")}
                      title={t("queue.withdraw")}
                      className="inline-flex p-0.5 rounded hover:opacity-100 opacity-70"
                      style={{ color: C.textSecondary }}
                    >
                      <X size={12} aria-hidden="true" />
                    </button>
                  )}
                </span>
              )}
            </div>
          </div>
        </div>
      );
    }
    return (
      <div className="w-full px-4 md:px-5 py-2 flex justify-end">
        <div
          data-testid={echoStatus ? "echo-bubble" : undefined}
          data-echo-status={echoStatus}
          className="max-w-[85%] min-w-0 px-3.5 py-2.5 text-[14px] leading-[1.6] transition-opacity"
          style={{
            // Filled, no line — like the reference app (operator 01.12.2026);
            // only the unconfirmed warning still draws an edge.
            background: C.bgBubble,
            border: `1px solid ${unconfirmed ? alpha(C.warning, 0.33) : "transparent"}`,
            borderRadius: "var(--radius-xl)",
            // Full opacity, even while "pending": the server acknowledged the
            // delivery with 204, the message IS on its way. Until
            // the transcript mirrors it back, 1-3
            // seconds pass as measured (the CLI writes the user turn only about a second
            // later, plus poll) - for exactly that long the own row stood
            // pale and the chat felt sluggish (operator finding
            // 2026-09-01). The dimming said something false about a
            // process that had long since succeeded. The honest warning remains:
            // without confirmation the bubble is marked after ten seconds.
            opacity: 1,
          }}
        >
          <span className="sr-only">{t("you")}</span>
          {voiceLabel}
          {parsed.attachments.length > 0 && (
            <div className="flex flex-col gap-1.5 mb-1.5">
              {parsed.attachments.map((a) => (
                <ChatAttachmentTile key={a.path} att={a} />
              ))}
            </div>
          )}
          {parsed.text && <ClampedUserContent text={parsed.text} />}
          {voiceVerbatim}
          {unconfirmed && (
            // Truthful, not reassuring: after the timeout we genuinely do not
            // know whether the CLI received this, so it says so and names the
            // one place that can answer it.
            <div
              className="mt-1.5 pt-1.5 flex items-center gap-1.5 text-xs"
              style={{ color: STATUS_TEXT.warning, borderTop: `1px solid ${C.borderSubtle}` }}
            >
              <AlertTriangle size={12} aria-hidden="true" />
              <span>{t("unconfirmed")}</span>
            </div>
          )}
          {waitingNote && (
            // Muted, with a clock rather than a warning glyph — nothing here
            // needs the operator to act.
            <div
              className="mt-1.5 pt-1.5 flex items-center gap-1.5 text-xs"
              style={{ color: C.textMuted, borderTop: `1px solid ${C.borderSubtle}` }}
            >
              <Clock size={12} aria-hidden="true" />
              <span>{waitingNote}</span>
            </div>
          )}
        </div>
      </div>
    );
  }

  return (
    <div className={ASSISTANT_ROW_CLASS} data-quote-message>
      {/* Only shown when the model CHANGED (see ChatView's modelBadgeUuids):
          stamping every assistant turn with the same name is noise, but a
          switch mid-session is exactly what this fleet's operator needs to
          see. */}
      {showModel && ev.model && (
        <div className="label-sys mb-2" style={{ color: C.textMuted }}>
          {ev.model}
        </div>
      )}
      <div className={ASSISTANT_TEXT_CLASS}>
        <MarkdownContent content={ev.text} />
      </div>
      <QuoteReplyButton text={ev.text} />
    </div>
  );
}
