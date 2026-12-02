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

// Weiterhin von hier importierbar (Tests, ChatView) — die Umsetzung ist
// nach ClampedContent.tsx gezogen, damit die Ereignis-Karte sie teilen kann.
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
    // `break-words` ist hier tragend, nicht kosmetisch: die Blase ist ein
    // Flex-Kind mit `max-w-[85%]`, ihre Breite kommt also aus ihrem Inhalt
    // (shrink-to-fit). Ohne Umbruch-Regel zaehlt ein unbrechbares Wort mit
    // seiner vollen Breite zum min-content, die Blase waechst darueber hinaus
    // und gibt dem Transkript-Rollbalken eine waagerechte Rollstrecke — jede
    // Zeile des Verlaufs beginnt dann ausserhalb des Bildes.
    // `min-w-0` am selben Element hilft dagegen nicht: es deckelt die
    // Mindestbreite, nicht die aus dem Inhalt abgeleitete Maximalbreite.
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
/** Anhang-Zeilen aus dem Text holen: im Verlauf soll eine Kachel stehen, kein
 *  roher Pfad. Der Text bleibt die einzige Quelle — der Verlauf ist das
 *  Transkript der CLI, nicht unsere Datenbank (siehe attachments.ts). */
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
  /** Nur fuer Zeilen „von aussen": der Agent arbeitet gerade an genau
   *  diesem Ereignis (juengstes Ereignis + Zustand `working`). Bewegt das
   *  Motiv; alles andere bleibt gleich. */
  live?: boolean;
}) {
  const t = useTranslations("chat");
  const tv = useTranslations("voiceLive");
  // Rueckmeldung eines Subagenten / einer anderen Sitzung. Claude Code legt
  // die als gewoehnlichen USER-Turn ab — ohne eigene Behandlung erschiene sie
  // als rechtsbuendige Blase, also als etwas, das der Operator selbst getippt
  // hat (Operator-Befund 19.08.2026: "ganz komische sachen"). Sie bekommt
  // darum eine eigene, ruhige Zeile: erkennbar fremd, ohne den Verlauf zu
  // dominieren.
  // Eine Stoerung des Chat-Daemons ist keine Rueckmeldung, sondern ein
  // Zustand — sie bekommt die eigene, rote Karte statt des neutralen
  // Streifens (Spec docs/specs/chat-over-acp.md).
  if (ev.role === "teammate" && ev.source?.kind === "error") {
    return <ChatErrorCard ev={ev} />;
  }
  // Eine Entscheidung von MC fuer den Operator (z.B. Modell-Rueckfall nach
  // einem Runtime-Wechsel) — sichtbar, aber kein Fehler.
  if (ev.role === "teammate" && ev.source?.kind === "notice") {
    return <ChatNoticeCard ev={ev} />;
  }
  // Ein Wechsel des Chats auf ein anderes Paar (ADR-105) — aus MCs
  // Aufzeichnung, nicht aus dem Transkript.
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
            {/* Der Text stand hier in einem blanken <span>, und globals.css
                hat keine globale Umbruch-Regel. In Chromium bei 390px
                nachgemessen: ein wirklich unbrechbares Wort (122 Zeichen ohne
                Satzzeichen) wird 947,9px breit und gibt der SEITE einen
                waagerechten Rollbalken; mehrzeilige Nutzlasten kollabieren zu
                einer Zeile. Das haeufigste JSON bricht Chromium an seinen
                Kommata zwar von selbst um — Rueckmeldungen sind aber
                beliebiger Text, und seit gebuendelte Bloecke einzeln
                ankommen, sind mehrzeilige Nutzlasten der Normalfall. */}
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

  // `splitAttachments` steht bewusst HIER und nicht oben: gelesen wird sein
  // Ergebnis nur in diesem Zweig. Oben lief es fuer jede Teamkollegen- und
  // Assistenten-Zeile mit — voller `split("\n")`, Regex je Zeile, `join` — und
  // wurde restlos weggeworfen. ChatMessage ist nicht memoisiert, das fiel also
  // bei jedem Stream-Tick fuer jede sichtbare Zeile an.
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
            // Volle Deckkraft, auch waehrend "pending": Der Server hat die
            // Zustellung mit 204 quittiert, die Nachricht IST unterwegs. Bis
            // das Transkript sie zurueckspiegelt vergehen gemessen 1-3
            // Sekunden (die CLI schreibt den User-Turn erst rund eine Sekunde
            // spaeter, plus Poll) — genau so lange stand die eigene Zeile
            // blass da und der Chat fuehlte sich traege an (Operator-Befund
            // 01.09.2026). Das Dimmen sagte etwas Falsches ueber einen
            // Vorgang, der laengst geglueckt war. Die ehrliche Warnung bleibt:
            // ohne Bestaetigung wird die Blase nach zehn Sekunden markiert.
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
