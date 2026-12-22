"use client";

import { useRef } from "react";
import { useTranslations } from "next-intl";
import { IconArrowDown } from "@tabler/icons-react";
import { Button } from "@/components/foundation/Button";
import { Divider, Skeleton, Spinner } from "@/components/foundation/Indicators";
import { comparePosition, visibleEntries, type Position } from "@/lib/chatCore/store";
import { isReadable, placeAfter } from "@/lib/chatCore/timeline";
import type { ChatSession, ChatSnapshot } from "@/lib/chatCore/session";
import type { SentAttachment } from "@/lib/chatCore/types";
import { LocalMessage, SentMessage } from "./OperatorMessage";
import { NoteText } from "./StepRow";
import { Turn } from "./Turn";
import { useFollow } from "./useFollow";
import { reasonText } from "./format";

/** Placeholder in the shape of what comes: message, header, lines. */
function Loading({ label }: { label: string }) {
  return (
    <div role="status" aria-label={label} className="flex flex-col gap-4">
      <Skeleton className="h-16 w-3/5 self-end rounded-xl" />
      <Skeleton className="h-4 w-32" />
      <div className="flex flex-col gap-2">
        <Skeleton className="h-4 w-full" />
        <Skeleton className="h-4 w-11/12" />
        <Skeleton className="h-4 w-2/3" />
      </div>
    </div>
  );
}

const Centered = ({ children }: { children: React.ReactNode }) => <div className="flex min-h-[50vh] flex-col items-center justify-center gap-3 text-center text-sm text-ui-muted-foreground">{children}</div>;

export function Thread({ session, chat, onEdit }: { session: ChatSession; chat: ChatSnapshot; onEdit: (text: string, attachments: SentAttachment[]) => void }) {
  const t = useTranslations("conversation");
  const { store, timeline, outbox } = chat;
  const items = placeAfter(timeline.items, outbox);
  const [first] = items;
  const { box, content, atEnd, toEnd, isReading } = useFollow(first ? ("type" in first ? first.key : first.messageId) : null);

  // What is new for somebody who scrolled up: entries after the last one that
  // was there when they left the end.
  const left = useRef<Position | null>(null);
  let fresh = 0;
  if (atEnd) left.current = null;
  else {
    const entries = visibleEntries(store);
    const end = entries.at(-1);
    left.current ??= end ? { ts: end.ts, seq: end.seq } : null;
    fresh = entries.filter((e) => left.current && comparePosition(e, left.current) > 0 && isReadable(e)).length;
  }

  const silent = timeline.working === "unknown";
  const frozen = silent || chat.link.kind === "lost";
  const away = chat.away ? { firstKey: chat.away.firstKey, label: t("away", { count: chat.away.count }) } : null;

  let body: React.ReactNode;
  if (store.gone) body = <Centered>{t("gone")}</Centered>;
  else if (!store.loaded)
    body = chat.loadFailed ? (
      <Centered>
        <p>{chat.loadFailed === "no_connection" ? t("loadFailed") : reasonText(t, chat.loadFailed)}</p>
        <Button onClick={session.wake}>{t("retryNow")}</Button>
      </Centered>
    ) : (
      <Loading label={t("loading")} />
    );
  else if (!items.length) body = <Centered>{t("empty")}</Centered>;
  else
    body = items.map((item) => {
      if (!("type" in item)) return <LocalMessage key={item.messageId} item={item} onRetry={() => session.retryLocal(item.messageId)} onDiscard={() => session.discard(item.messageId)} onEdit={() => {
        const taken = session.takeForEdit(item.messageId);
        if (taken) onEdit(taken.text, taken.attachments);
      }} />;
      if (item.type === "turn") return <Turn key={item.key} item={item} frozen={frozen} stopping={!!chat.stopping?.split(" ").includes(item.turnId ?? "")} silent={silent} away={away} isReading={isReading} onAnswer={session.answer} />;
      const divider = away?.firstKey === item.key ? <Divider key="away">{away.label}</Divider> : null;
      if (item.type === "note") return [divider, <p key={item.key} className="text-sm text-ui-muted-foreground wrap-anywhere"><NoteText note={item.note} /></p>];
      // The same key as on the way out: the bubble stays where it is.
      return [divider, <SentMessage key={item.messageId ?? item.key} item={item} retrying={!!item.messageId && chat.retrying.has(item.messageId)} onRetry={() => (item.status.kind === "empty" ? session.send(item.text, item.attachments) : void session.retrySent(item))} onTakeBack={async () => {
        if (item.messageId && (await session.retract(item.messageId)) && item.status.kind === "queued") onEdit(item.text, item.attachments);
      }} />];
    });

  return (
    <div className="flex min-h-0 flex-1 flex-col">
      <div ref={box} data-scroller className="min-h-0 flex-1 overflow-x-hidden overflow-y-auto overscroll-contain px-4 [overflow-anchor:none] [scrollbar-width:none] md:px-6">
        <div ref={content} className="mx-auto flex max-w-[680px] flex-col gap-4 pt-4 pb-6 md:pt-8 md:pb-12">
          {store.loaded && store.from ? (
            <Button variant="ghost" className="self-center" disabled={chat.loadingOlder} onClick={() => void session.loadOlder()}>
              {chat.loadingOlder ? <Spinner /> : null}
              {t("loadOlder")}
            </Button>
          ) : null}
          {body}
        </div>
      </div>
      {atEnd ? null : (
        // Its own row under the conversation, not on top of it: it can never
        // cover a button or a field.
        <div className="flex shrink-0 justify-center py-1">
          <Button variant="outline" onClick={toEnd} className="rounded-full bg-ui-popover">
            <IconArrowDown aria-hidden stroke={1.75} />
            {fresh ? t("toEndNew", { count: fresh }) : t("toEnd")}
          </Button>
        </div>
      )}
    </div>
  );
}
