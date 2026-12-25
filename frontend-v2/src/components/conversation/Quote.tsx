"use client";

/**
 * A quote from an answer, in one look wherever it stands: a quiet line on the
 * left, the words in the muted tone, two lines at most. The words are always
 * kept whole; only the picture is short.
 *
 * - `DraftQuotes`: above the text in the message field, each with a way to
 *   remove it. They go out in front of the text (`useDraft.message`).
 * - `SentQuote`: in the operator's message in the thread, read back from the
 *   Markdown it was sent as (`splitQuotes`); a tap opens a long one.
 */
import { useState } from "react";
import { useTranslations } from "next-intl";
import { IconX } from "@tabler/icons-react";
import { Button } from "@/components/foundation/Button";
import { useOverflows } from "@/hooks/useOverflows";
import { cn } from "@/lib/utils";

const STROKE = 1.75;
/** The one look of a quote: the same line as a quote in an answer (`Prose`). */
const LOOK = "border-l-2 pl-3 text-sm text-ui-muted-foreground";

export function DraftQuotes({ quotes, onRemove }: { quotes: string[]; onRemove: (at: number) => void }) {
  const t = useTranslations("conversation.composer");
  if (!quotes.length) return null;
  return (
    <ul data-region="draft-quotes" className="flex max-h-[30dvh] flex-col gap-1 overflow-y-auto pt-2 pr-1.5 pl-4 md:pr-2">
      {quotes.map((quote, at) => (
        <li key={`${at}:${quote}`} className="flex items-center gap-1">
          {/* Newlines fall together into one flowing line here: two lines show the most of it. */}
          <blockquote className={cn(LOOK, "line-clamp-2 min-w-0 flex-1 wrap-anywhere")}>{quote}</blockquote>
          <Button variant="ghost" size="icon-sm" aria-label={t("removeQuote")} title={t("removeQuote")} onClick={() => onRemove(at)}><IconX aria-hidden stroke={STROKE} /></Button>
        </li>
      ))}
    </ul>
  );
}

export function SentQuote({ text }: { text: string }) {
  const [open, setOpen] = useState(false);
  const { ref, overflows } = useOverflows<HTMLSpanElement>(text);
  const words = <span ref={ref} data-quote-text="" className={cn("wrap-anywhere", open ? "block whitespace-pre-wrap" : "line-clamp-2")}>{text}</span>;
  return (
    <blockquote className={LOOK}>
      {overflows || open ? (
        <button type="button" aria-expanded={open} onClick={() => setOpen(!open)} className="block w-full cursor-pointer text-left touch:min-h-11">{words}</button>
      ) : words}
    </blockquote>
  );
}
