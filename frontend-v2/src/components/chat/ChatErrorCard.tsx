"use client";

/**
 * ChatErrorCard — a fault of the chat daemon as a visible event.
 *
 * For an ACP agent the chat is the only surface (spec
 * docs/specs/chat-over-acp.md): there is no terminal in which one could look up
 * the reason. An aborted turn must therefore appear IN the history and
 * look different there from everything else — otherwise it reads as one more
 * calm line "from outside".
 *
 * Signal doctrine: red here is state, not decoration. Since the rework of the
 * chat elements (operator 2026-12-01: the boxed version is "AI slop")
 * the fault is a calm line without box and frame: a small red
 * dot, the sentence in secondary text, "Send again" as a muted,
 * underlined action in the same line; the raw detail behind a
 * small disclosure.
 *
 * S1 remainder (bauplan §9): for the codes whose `detail` is a machine line
 * ("turn 4", omp's ECONNREFUSED line), a translated sentence appears as the
 * main text and the raw `detail` only small below it — otherwise the
 * operator would see, after a restart, a red card with "turn 4" or English
 * text under a German label. If the card carries the operator's own text
 * (`retryText`), it offers ONE tap "Send again" — only
 * when ChatView enables it for that (`chatResend.tsx`), never on its own — and
 * shows exactly this text as a quote above it: after a model switch the
 * card lands in a NEW conversation in which the operator's bubble is missing.
 *
 * Exception `busy` (user test round 1, 2026-10-22): "the agent was still answering"
 * is, according to DESIGN.md, an info state, not an error (K6). The card therefore
 * sits calmly — neutral frame and chip, the info blue only on the symbol —
 * with a sentence in the language of the UI instead of omp's English line
 * "a turn is already running" (K10). Old cards remain in the history,
 * which is why this sits here and not only at the producer.
 */
import { useEffect, useRef, useState } from "react";
import Link from "next/link";
import { Check, Square } from "lucide-react";
import { useTranslations } from "next-intl";

import { sectionHref } from "@/components/settings/sections";
import { C } from "@/lib/colors";
import type { MessageEvent } from "@/lib/chatTypes";
import { ClampedContent } from "./ClampedContent";
import { notify } from "@/lib/notify";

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
  const { resend, canResend, planOff } = useChatResend();
  const code = ev.error?.code ?? "generic";
  // A code for which we have no text must not land in the chat as a raw
  // dotted path — the catch-all term is the more honest statement.
  const refusal = code === "provider_error" && ev.error?.refusal ? `error.${code}_${ev.error.refusal}` : null;
  const labelKey = refusal && t.has(refusal) ? refusal : `error.${code}`;
  const label = t.has(labelKey) ? t(labelKey) : t("error.generic");
  const detail = ev.error?.detail?.trim() || ev.text;
  const rawDetail = ev.error?.detail?.trim() ?? "";

  // The sentence in the operator's language; the raw detail only as small
  // print, and only where it carries a cause (K3: never twice, no counters).
  const named = refusal && t.has(`${refusal}Body`) ? { bodyKey: `${refusal}Body`, small: rawDetail } : null;
  const { bodyKey, small: smallDetail } = named ?? cardText(code, rawDetail, (key) => t.has(key));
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

  // The operator lets plan mode go, by his own tap: nothing else does.
  const [plan, setPlan] = useState<"on" | "sending" | "off">("on");
  const showPlanOff = code === "mode_not_set" && !!planOff && (offered || plan !== "on");
  async function handlePlanOff() {
    if (!planOff || plan !== "on") return;
    setPlan("sending");
    try {
      await planOff();
      setPlan("off");
    } catch {
      setPlan("on");
      notify.error(t("mode.failed"));
    }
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
          {showPlanOff && (
            <>
              <span aria-hidden="true" style={{ color: C.textMuted }}>
                {" · "}
              </span>
              <button
                type="button"
                data-testid="chat-error-plan-off"
                onClick={() => void handlePlanOff()}
                disabled={plan !== "on"}
                className="inline-flex min-h-11 md:min-h-0 items-center gap-1 align-middle text-sm underline underline-offset-2 cursor-pointer disabled:cursor-default disabled:no-underline"
                style={{ color: C.textMuted }}
              >
                {plan === "off" && <Check size={13} aria-hidden="true" />}
                {plan === "off" ? t("error.planIsOff") : t("error.planOff")}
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
            {named && smallDetail ? (
              // The provider's own line, short and without paths.
              <p data-testid="chat-error-detail" className="m-0 pl-4 break-words text-xs leading-normal" style={{ color: C.textMuted }}>
                {smallDetail}
              </p>
            ) : smallDetail && (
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
        {showResend && ev.error?.ran && (
          <p data-testid="chat-error-ran" className="m-0 pl-4 break-words text-xs leading-normal" style={{ color: C.textSecondary }}>
            {t("error.ran")}
          </p>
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
        {(showLink || refusal?.endsWith("_access")) && (
          <Link
            href={showLink ? "/runtimes" : sectionHref("apikeys")}
            data-testid={showLink ? "chat-error-runtimes-link" : "chat-error-keys-link"}
            className="ml-4 inline-flex min-h-11 md:min-h-0 items-center text-xs underline underline-offset-2"
            style={{ color: C.textMuted }}
          >
            {t(showLink ? "error.runtimesLink" : "error.keysLink")}
          </Link>
        )}
      </div>
    </div>
  );
}
