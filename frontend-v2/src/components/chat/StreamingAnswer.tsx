"use client";

import { memo, useMemo } from "react";
import { MarkdownContent } from "./MarkdownContent";
import { ASSISTANT_ROW_CLASS, ASSISTANT_TEXT_CLASS } from "./ChatMessage";
import { QuoteReplySpacer } from "./QuoteReplyButton";
import { closeDanglingMarkdown, splitStableMarkdown } from "@/lib/streamingMarkdown";
import { useSmoothReveal } from "@/hooks/useSmoothReveal";

/** Finished blocks do not change any more — parsed once, not on every frame. */
const StableBlocks = memo(function StableBlocks({ content }: { content: string }) {
  return content ? <MarkdownContent content={content} /> : null;
});

/**
 * The answer an ACP agent is writing right now (omp over the chat bridge),
 * shown exactly like the finished assistant message: same box, same type,
 * same markdown — from the first word. New text runs in word by word
 * (useSmoothReveal); half-written markdown is closed for rendering only
 * (streamingMarkdown). When the transcript line arrives, ChatView swaps this
 * for ChatMessage in the same render, and nothing moves (operator
 * 01.12.2026: the old grey "live preview" block jumped at the end).
 *
 * Replaces PreviewRow (raw monospace, label, clamped to 8 lines), which came
 * from the tmux screen preview and was kept for ACP text after 10.09.2026.
 */
export const StreamingAnswer = memo(function StreamingAnswer({ text }: { text: string }) {
  const shown = useSmoothReveal(text);
  const { stable, tail } = useMemo(() => splitStableMarkdown(shown), [shown]);
  const closedTail = useMemo(() => closeDanglingMarkdown(tail), [tail]);
  return (
    <div className={ASSISTANT_ROW_CLASS} data-testid="streaming-answer" aria-busy="true">
      <div className={ASSISTANT_TEXT_CLASS}>
        <StableBlocks content={stable} />
        {closedTail && <MarkdownContent content={closedTail} />}
      </div>
      <QuoteReplySpacer />
    </div>
  );
});
