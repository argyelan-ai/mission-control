"use client";

/**
 * The small row under a message: copy it, and when it was said. The row keeps
 * its height whether it is shown or not; an older row reveals on hover,
 * keyboard focus or a tap on the message. The newest finished answer is
 * always shown.
 */
import { useEffect, useRef, useState, type FocusEvent, type KeyboardEvent } from "react";
import { useLocale, useTranslations } from "next-intl";
import { IconCheck, IconCopy, IconQuote } from "@tabler/icons-react";
import { Button } from "@/components/foundation/Button";
import { selectionInside, useChatQuote } from "@/components/chat/chatQuote";
import { copyText } from "@/lib/clipboard";
import { formatClockTime } from "@/lib/clockTime";
import { ReadAloudButton } from "./ReadAloudButton";
import type { SpeechPlatform } from "./readAloud";
import { cn } from "@/lib/utils";

const STROKE = 1.75;
export const COPIED_MS = 2_000;
export const COPY_FAILED_MS = 4_000;

/** A tap meant for a control, a link, a code block or an image never toggles
 *  the row; neither does a tap while text is selected. */
export function ignoresTap(e: { target: EventTarget | null }): boolean {
  const hit = e.target instanceof Element ? e.target : null;
  if (hit?.closest("button, a, pre, table, img, [data-detail], [data-testid='message-actions']")) return true;
  const selection = typeof window !== "undefined" ? window.getSelection() : null;
  return !!selection && !selection.isCollapsed;
}

function fullTime(at: string, locale: string): string | null {
  const d = new Date(at);
  if (Number.isNaN(d.getTime())) return null;
  return d.toLocaleString(locale === "de" ? "de-CH" : "en-GB", { dateStyle: "full", timeStyle: "short" });
}

export interface MessageActionsProps {
  /** Exact source text: Markdown for an answer, the whole text of a message. */
  text: string;
  /** When it was said; `null` or invalid leaves the time out. */
  at: string | null;
  side: "left" | "right";
  /** Always shown: the newest finished answer and a row opened by a tap. */
  shown: boolean;
  /** `false` for a message of which only a preview is known. */
  copy?: boolean;
  /** An answer may be quoted into the message field; an operator's own message never. */
  quote?: boolean;
  /** An answer may be read aloud (the speaker beside copy). */
  read?: boolean;
  /** Tests give a fake; the page uses the browser's. */
  speech?: SpeechPlatform;
}

export function MessageActions({ text, at, side, shown, copy = true, quote = false, read = false, speech }: MessageActionsProps) {
  const t = useTranslations("conversation.actions");
  const locale = useLocale();
  const quoteInto = useChatQuote();
  const picked = useRef<string | null>(null);
  const [state, setState] = useState<"ok" | "failed" | null>(null);
  const [focused, setFocused] = useState(false);
  const [reading, setReading] = useState(false);
  const timer = useRef<number | null>(null);
  const mounted = useRef(true);

  useEffect(() => {
    mounted.current = true;
    return () => {
      mounted.current = false;
      if (timer.current !== null) window.clearTimeout(timer.current);
    };
  }, []);

  const clock = formatClockTime(at, locale);
  const full = clock && at ? fullTime(at, locale) : null;
  const visible = shown || focused || reading;

  const onCopy = async () => {
    const ok = await copyText(text);
    if (!mounted.current) return;
    setState(ok ? "ok" : "failed");
    if (timer.current !== null) window.clearTimeout(timer.current);
    timer.current = window.setTimeout(
      () => {
        timer.current = null;
        setState(null);
      },
      ok ? COPIED_MS : COPY_FAILED_MS,
    );
  };

  /** One tab stop for all rows that are not shown: the arrow keys walk from
   *  row to row, and the row it lands on shows itself (focus). */
  const onKeyDown = (e: KeyboardEvent<HTMLDivElement>) => {
    if (e.key !== "ArrowUp" && e.key !== "ArrowDown") return;
    const all = [...(e.currentTarget.closest("[role='log'], main") ?? document).querySelectorAll<HTMLElement>("[data-testid='message-actions']")];
    // The next row that has something to focus: a row of only a time is passed.
    const step = e.key === "ArrowUp" ? -1 : 1;
    let target: HTMLElement | null | undefined = null;
    for (let i = all.indexOf(e.currentTarget) + step; !target && all[i]; i += step) target = all[i].querySelector<HTMLElement>("button");
    if (!target) return;
    e.preventDefault();
    target.focus();
  };

  return (
    <div
      data-testid="message-actions"
      onKeyDown={onKeyDown}
      data-side={side}
      data-shown={visible ? "true" : "false"}
      onFocus={() => setFocused(true)}
      onBlur={(e: FocusEvent<HTMLDivElement>) => {
        const next = e.relatedTarget as Node | null;
        if (!next || !e.currentTarget.contains(next)) setFocused(false);
      }}
      className={cn(
        "relative flex h-8 min-h-8 items-center gap-1.5 text-xs text-ui-muted-foreground transition-opacity group-hover/said:opacity-100",
        // The sign stands in line with the words, not its button.
        side === "left" ? "-ml-2 justify-start touch:-ml-4" : "justify-end",
        visible ? "opacity-100" : "pointer-events-none opacity-0 group-hover/said:pointer-events-auto",
      )}
    >
      {copy ? (
        <Button
          variant="ghost"
          size="icon-sm"
          aria-label={t("copy")}
          title={t("copy")}
          tabIndex={visible ? 0 : -1}
          onClick={() => void onCopy()}
        >
          {state === "ok" ? (
            <IconCheck aria-hidden className="size-3.5" stroke={STROKE} />
          ) : (
            <IconCopy aria-hidden className="size-3.5" stroke={STROKE} />
          )}
        </Button>
      ) : null}
      {read ? <ReadAloudButton text={text} platform={speech} tabIndex={visible ? 0 : -1} onBusy={setReading} /> : null}
      {quote && quoteInto ? (
        <Button
          variant="ghost"
          size="icon-sm"
          aria-label={t("quote")}
          title={t("quote")}
          tabIndex={visible ? 0 : -1}
          onPointerDown={(e) => {
            picked.current = selectionInside(e.currentTarget.closest("[data-quote-message]"));
          }}
          onClick={(e) => {
            const selected = picked.current ?? selectionInside(e.currentTarget.closest("[data-quote-message]"));
            picked.current = null;
            quoteInto(selected ?? text);
          }}
        >
          <IconQuote aria-hidden className="size-3.5" stroke={STROKE} />
        </Button>
      ) : null}
      <span role="status" aria-live="polite" data-testid="message-actions-status" className={state === "failed" ? "text-ui-destructive" : "sr-only"}>
        {state === "ok" ? t("copied") : state === "failed" ? t("copyFailed") : ""}
      </span>
      {clock ? (
        <time dateTime={at ?? undefined} title={full ?? undefined} className="tabular-nums">
          {clock}
        </time>
      ) : null}
    </div>
  );
}
