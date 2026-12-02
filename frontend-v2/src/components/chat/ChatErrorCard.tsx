"use client";

/**
 * ChatErrorCard — eine Stoerung des Chat-Daemons als sichtbares Ereignis.
 *
 * Bei einem ACP-Agenten ist der Chat die einzige Oberflaeche (Spec
 * docs/specs/chat-over-acp.md): es gibt kein Terminal, in dem man den Grund
 * nachsehen koennte. Ein abgebrochener Zug muss darum IM Verlauf stehen und
 * dort anders aussehen als alles andere — sonst liest er sich als eine
 * weitere ruhige Zeile „von aussen".
 *
 * Signal-Doktrin: Rot ist hier Zustand, nicht Schmuck. Seit dem Umbau der
 * Chat-Elemente (Operator 01.12.2026: die Kasten-Fassung ist „AI slop") ist
 * die Stoerung eine ruhige Zeile ohne Kasten und Rahmen: ein kleiner roter
 * Punkt, der Satz in Sekundaertext, „Nochmal senden" als gedaempfte,
 * unterstrichene Aktion in derselben Zeile; das rohe Detail hinter einer
 * kleinen Aufklappung.
 *
 * S1-Rest (bauplan §9): Fuer die Codes, deren `detail` eine Maschinen-Zeile
 * ist („turn 4", omps ECONNREFUSED-Zeile), steht ein uebersetzter Satz als
 * Haupttext da und das rohe `detail` nur klein darunter — sonst saehe der
 * Operator nach einem Neustart eine rote Karte mit „turn 4" bzw. englischen
 * Text unter einem deutschen Etikett. Traegt die Karte den eigenen Text des
 * Operators (`retryText`), bietet sie EINEN Tipp „Nochmal senden" an — nur
 * wenn ChatView sie dafuer freigibt (`chatResend.tsx`), nie von selbst — und
 * zeigt genau diesen Text als Zitat darueber: nach einem Modellwechsel landet
 * die Karte in einem NEUEN Gespraech, in dem die Blase des Operators fehlt.
 *
 * Ausnahme `busy` (Usertest Runde 1, 22.10.2026): „der Agent antwortete noch"
 * ist laut DESIGN.md ein Info-Zustand, kein Fehler (K6). Die Karte steht
 * darum ruhig da — neutraler Rahmen und Chip, das Info-Blau nur am Symbol —
 * mit einem Satz in der Sprache der Oberflaeche statt omps englischer Zeile
 * „a turn is already running" (K10). Alte Karten bleiben im Verlauf stehen,
 * deshalb sitzt das hier und nicht nur beim Erzeuger.
 */
import { useEffect, useRef, useState } from "react";
import Link from "next/link";
import { Check, Square } from "lucide-react";
import { useTranslations } from "next-intl";

import { C } from "@/lib/colors";
import type { MessageEvent } from "@/lib/chatTypes";
import { ClampedContent } from "./ClampedContent";
import { retryTextOf, useChatResend } from "./chatResend";
import { TIMELINE_CARD_GUTTER } from "./timelineCard";

interface ChatErrorCardProps {
  ev: MessageEvent;
}

/** `detail` values that name a CASE of a code (S1-R4 writes them for
 *  `session_reset`) — they choose the sentence and are not printed again. */
const DETAIL_CASE = /^[a-z][a-z_]*$/;

/** A detail that only counts turns ("turn 4", "child exited during turn 4")
 *  tells the operator nothing the sentence does not (K3), and it is English
 *  jargon under a sentence in the UI language (K10). */
const TURN_COUNTER = /^(?:child exited during )?turn \d+$/;

/** omp's own refusal line on a `busy` card: the sentence says it in the UI
 *  language, the English original adds nothing (K3/K10). */
const BUSY_LINE = /^a turn is already running\.?$/i;

/** Codes that report a state, not a failure: drawn neutral (K6). */
const INFO_CODES = new Set(["busy"]);

/** Codes that only say a turn stopped (nothing is broken): a quiet square
 *  instead of the red dot (chat elements redesign 01.12.2026). */
const QUIET_CODES = new Set(["turn_interrupted"]);

/** `process_exit` after a failed respawn of the agent process — its own
 *  case: the chat is NOT reconnecting. The exception after it is the cause. */
const RESTART_FAILED = /^restart failed:\s*/;

/** Which sentence a card gets and what of the raw detail stays as small
 *  print: the case of a code first (`session_reset` + `model_missing`), then
 *  the code itself. Codes without a sentence keep the detail as their text. */
function cardText(
  code: string,
  rawDetail: string,
  has: (key: string) => boolean,
): { bodyKey: string | null; small: string } {
  let caseName: string | null = null;
  let rest = rawDetail;
  if (DETAIL_CASE.test(rawDetail)) {
    caseName = rawDetail;
    rest = "";
  } else if (code === "process_exit" && RESTART_FAILED.test(rawDetail)) {
    caseName = "restart_failed";
    rest = rawDetail.replace(RESTART_FAILED, "");
  }
  const caseKey = caseName ? `error.${code}_${caseName}Body` : null;
  const bodyKey =
    caseKey && has(caseKey)
      ? caseKey
      : code === "model_unreachable"
        ? "error.modelUnreachableHint"
        : has(`error.${code}Body`)
          ? `error.${code}Body`
          : null;
  if (!bodyKey) return { bodyKey: null, small: "" };
  // A case word that chose no sentence of its own is still information.
  const small = bodyKey === caseKey ? rest : rawDetail;
  return { bodyKey, small: TURN_COUNTER.test(small) || BUSY_LINE.test(small) ? "" : small };
}

/** ready → sent (tapped, waiting for ChatView to see the echo) → seen (the
 *  echo or the operator's line is there). */
type ResendPhase = "ready" | "sent" | "seen";

export function ChatErrorCard({ ev }: ChatErrorCardProps) {
  const t = useTranslations("chat");
  const { resend, canResend } = useChatResend();
  const code = ev.error?.code ?? "generic";
  // Ein Code, fuer den wir keinen Text haben, darf nicht als roher Punkt-Pfad
  // im Chat landen — der Sammelbegriff ist die ehrlichere Aussage.
  const labelKey = `error.${code}`;
  const label = t.has(labelKey) ? t(labelKey) : t("error.generic");
  const detail = ev.error?.detail?.trim() || ev.text;
  const rawDetail = ev.error?.detail?.trim() ?? "";

  // The sentence in the operator's language; the raw detail only as small
  // print, and only where it carries a cause (K3: never twice, no counters).
  const { bodyKey, small: smallDetail } = cardText(code, rawDetail, (key) => t.has(key));
  const body = bodyKey ? t(bodyKey) : null;

  const retryText = retryTextOf(ev);
  const offered = canResend(ev.uuid);
  const [phase, setPhase] = useState<ResendPhase>("ready");
  // A second tap in the same frame must not send twice — the disabled
  // attribute arrives only with the next render.
  const lockRef = useRef(false);
  useEffect(() => {
    if (phase === "sent" && !offered) setPhase("seen");
    // Offered again after the echo was seen: it went away without an
    // operator line (the request failed, or the message was taken back).
    if (phase === "seen" && offered) {
      lockRef.current = false;
      setPhase("ready");
    }
  }, [phase, offered]);
  const showResend = retryText !== null && (offered || phase !== "ready");
  const sent = phase !== "ready";

  function handleResend() {
    if (retryText === null || lockRef.current) return;
    lockRef.current = true;
    setPhase("sent");
    resend(retryText);
  }

  const showLink = code === "model_unreachable";
  // Tones (chat elements redesign 01.12.2026): a real error = one small red
  // dot; `busy` = information (info dot); `turn_interrupted` = a quiet
  // square — the turn stopped, nothing broke. Never a frame or a fill.
  const tone: "error" | "info" | "quiet" = INFO_CODES.has(code) ? "info" : QUIET_CODES.has(code) ? "quiet" : "error";

  return (
    <div className={TIMELINE_CARD_GUTTER}>
      <div data-testid="chat-error-card" data-code={code} data-tone={tone} className="py-1">
        {/* One line: dot · what happened · the action. Plain inline flow,
            so a long label wraps under itself instead of pushing the action
            off the screen at 390 px. */}
        <p data-testid="chat-error-line" className="m-0 text-sm leading-normal break-words">
          {tone === "quiet" ? (
            <Square
              data-testid="chat-error-square"
              size={9}
              aria-hidden="true"
              className="mr-2 inline-block align-middle"
              style={{ color: C.textMuted, fill: C.textMuted }}
            />
          ) : (
            <span
              data-testid="chat-error-dot"
              aria-hidden="true"
              className="mr-2 inline-block size-1.75 rounded-full align-middle"
              style={{ background: tone === "info" ? C.info : C.error }}
            />
          )}
          <span data-testid="chat-error-code" data-code={code} style={{ color: C.textSecondary }}>
            {label}
          </span>
          {showResend && (
            <>
              <span aria-hidden="true" style={{ color: C.textMuted }}>
                {" · "}
              </span>
              <button
                type="button"
                data-testid="chat-error-resend"
                onClick={handleResend}
                disabled={sent}
                className="inline-flex min-h-11 md:min-h-0 items-center gap-1 align-middle text-sm underline underline-offset-2 cursor-pointer disabled:cursor-default disabled:no-underline"
                style={{ color: C.textMuted }}
              >
                {sent && <Check size={13} aria-hidden="true" />}
                {sent ? t("error.resent") : t("error.resend")}
              </button>
            </>
          )}
        </p>
        {body ? (
          <>
            <p
              data-testid="chat-error-body"
              className="m-0 pl-4 break-words text-xs leading-normal"
              style={{ color: C.textMuted }}
            >
              {body}
            </p>
            {smallDetail && (
              // The raw cause (an exception can run to 4000 characters):
              // behind a small disclosure, clamped, line breaks kept.
              <details data-testid="chat-error-details" className="pl-4 text-xs">
                <summary className="cursor-pointer select-none" style={{ color: C.textMuted }}>
                  {t("error.details")}
                </summary>
                <ClampedContent
                  text={smallDetail}
                  testId="chat-error-detail"
                  className="mt-1 break-words whitespace-pre-wrap font-mono text-xs leading-normal"
                  style={{ color: C.textMuted }}
                >
                  {smallDetail}
                </ClampedContent>
              </details>
            )}
          </>
        ) : (
          detail && (
            // No sentence of our own: the detail IS the text.
            <ClampedContent
              text={detail}
              testId="chat-error-detail"
              className="pl-4 break-words whitespace-pre-wrap text-xs leading-normal"
              style={{ color: C.textMuted }}
            >
              {detail}
            </ClampedContent>
          )
        )}
        {showResend && retryText !== null && (
          // What the button sends, word for word. After a model change the
          // restart opens a NEW conversation, so the operator's own bubble is
          // not on this page (plan review F1) — the tap must not be blind.
          <ClampedContent
            text={retryText}
            testId="chat-error-retry-text"
            className="mt-1 pl-4 break-words whitespace-pre-wrap text-xs leading-normal"
            style={{ color: C.textSecondary }}
          >
            <span className="sr-only">{t("error.resendQuoteLabel")}: </span>
            {t("error.resendQuote", { text: retryText })}
          </ClampedContent>
        )}
        {showLink && (
          <Link
            href="/runtimes"
            data-testid="chat-error-runtimes-link"
            className="ml-4 inline-flex min-h-11 md:min-h-0 items-center text-xs underline underline-offset-2"
            style={{ color: C.textMuted }}
          >
            {t("error.runtimesLink")}
          </Link>
        )}
      </div>
    </div>
  );
}
