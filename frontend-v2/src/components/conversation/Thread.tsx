"use client";

import { Fragment, memo, useContext, useEffect, useLayoutEffect, useMemo, useRef, useState } from "react";
import { useTranslations } from "next-intl";
import { IconArrowDown } from "@tabler/icons-react";
import { Button } from "@/components/foundation/Button";
import { Divider, Skeleton, Spinner } from "@/components/foundation/Indicators";
import { ScrollAnchorContext } from "@/hooks/useScrollAnchor";
import { isForThisView, placeAfter, waitingOf, type NoteItem } from "@/lib/chatCore/timeline";
import { isNamed, type ChatSession, type ChatSnapshot } from "@/lib/chatCore/session";
import { LineButton } from "./LineButton";
import { Foreign } from "./Foreign";
import { Guard } from "./Guard";
import { LocalMessage, SentMessage, SignIn } from "./OperatorMessage";
import { MayWrite, OtherViewLink, isAnswerable } from "./PermissionCard";
import { freeField } from "./question";
import { NoteText } from "./StepRow";
import { Turn } from "./Turn";
import { waitsForRest } from "./useDraft";
import { Grown, useFollow } from "./useFollow";
import { newBehind, reasonText } from "./format";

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

/** A task, a wake-up and a handoff are the program's own business; anything else
 *  that waits may be meant by the operator. */
const THEIR_OWN = new Set(["task", "nudge", "handoff"]);
function TakeBack({ item, onTakeBack }: { item: NoteItem; onTakeBack: (id: string) => Promise<void> }) {
  const t = useTranslations("conversation.message");
  const waits = waitingOf(item);
  const id = waits?.messageId ?? null;
  if (!useContext(MayWrite) || !waits || !isNamed(id) || THEIR_OWN.has(waits.from)) return null;
  return <LineButton className="-ml-2.5 self-start touch:-ml-3" onClick={() => void onTakeBack(id)}>{t("takeBack")}</LineButton>;
}

/** How far above the picture older entries are asked for. */
const AHEAD = 2_000;

/** This device's copy of a message that stands in the chat already: shown once. */
const HIDDEN = new Set(["sending", "unconfirmed", "failed", "accepted", "unreturned"]);

const Centered = ({ children }: { children: React.ReactNode }) => <div className="flex min-h-[50vh] flex-col items-center justify-center gap-3 text-center text-sm text-ui-muted-foreground">{children}</div>;

/** Drawn again for the chat, not for every letter typed into the field. */
export const Thread = memo(function Thread({ session, chat, quiet }: { session: ChatSession; chat: ChatSnapshot; quiet: number | null }) {
  const t = useTranslations("conversation");
  const { store, timeline, outbox } = chat;
  // On the way back into the field: this device's own bubble says so.
  const back = new Set(outbox.filter((i) => i.phase === "returning" || i.phase === "returned" || i.phase === "doubtful" || i.phase === "found").map((i) => i.messageId));
  const shown = outbox.filter((i) => (i.phase === "returned" ? waitsForRest(i, outbox) : !HIDDEN.has(i.phase) || !timeline.messageIds.has(i.messageId)));
  const items = placeAfter(back.size ? timeline.items.filter((i) => {
        const id = i.type === "message" ? i.messageId : i.type === "note" ? i.waits?.messageId : null;
        return !id || !back.has(id);
      }) : timeline.items, shown);
  const newestAnswer = timeline.items.findLast((i) => i.type === "turn" && i.turn?.status !== "running" && i.answers.length > 0)?.key;
  const { box, content, atEnd, jumpToEnd, sent, isReading, anchor, keep } = useFollow(timeline.items.some((i) => i.type === "turn" && i.waiting.length > 0));

  // Who scrolls a card to its end wants to press there. If the way to the end gave its
  // room back in that moment, the buttons would jump down under the finger: so it keeps
  // that as long as somebody waits.
  const asks = timeline.items.some((i) => i.type === "turn" && i.waiting.length > 0);
  const [holdsRoom, setHoldsRoom] = useState(false);
  if (holdsRoom !== (asks && (holdsRoom || !atEnd))) setHoldsRoom(!holdsRoom);

  // Who sends something wants to see it, and whether it went out: also from
  // further up. What others add never pulls a reader away.
  const { went } = chat;
  const seen = useRef(went);
  useLayoutEffect(() => {
    if (seen.current !== went) sent();
    seen.current = went;
  }, [went, sent]);

  // Going up in a long chat brings what is older by itself, before the top is
  // reached. The button stays for the case that it did not come.
  const top = useRef<HTMLDivElement>(null);
  const { from } = store;
  useEffect(() => {
    if (!from || !top.current || typeof IntersectionObserver === "undefined") return;
    const seen = new IntersectionObserver(([e]) => e.isIntersecting && void session.loadOlder(), { root: box.current, rootMargin: `${AHEAD}px 0px 0px 0px` });
    seen.observe(top.current);
    return () => seen.disconnect();
  }, [session, from, box]);

  // What is new for somebody who scrolled up: answers and questions that were
  // not there when they left the end. Steps are not worth a number.
  const known = useRef<Set<string> | null>(null);
  let fresh = 0;
  if (atEnd) known.current = null;
  else {
    const said = timeline.items.flatMap((i) => (i.type === "turn" ? [...i.answers.map((a) => a.key), ...i.waiting.map((w) => w.key)] : []));
    known.current ??= new Set(said);
    fresh = newBehind(said, known.current);
  }

  const silent = timeline.working === "unknown" || quiet !== null;
  const frozen = silent || chat.rereading || chat.link.kind !== "ok" && chat.link.kind !== "back";
  const missed = chat.away;
  const away = useMemo(() => (missed ? { firstKey: missed.firstKey, label: t("away", { count: missed.count }) } : null), [missed, t]);
  // The field answers the first question that can be answered here.
  const asked = timeline.items.flatMap((i) => (i.type === "turn" ? i.waiting : [])).find((w) => isAnswerable(w.request));
  const fieldQuestion = asked && freeField(asked.request) ? asked.key : null;
  const part = <p className="text-sm text-ui-muted-foreground">{t("broken.part")}</p>;

  let body: React.ReactNode;
  if (store.gone)
    // What was typed here and never arrived is all that is left of it.
    body = (
      <>
        {/* The server does not say whether a chat is not there or not for this person. */}
        <Centered>{t(store.loaded ? "gone" : "notAvailable")}</Centered>
        {outbox.length ? <p className="text-sm text-ui-muted-foreground">{t("unsent")}</p> : null}
        {outbox.map((i) => <p key={i.messageId} className="max-w-[85%] self-end rounded-xl bg-ui-muted px-3.5 py-2 text-base whitespace-pre-wrap select-text wrap-anywhere">{i.text}</p>)}
      </>
    );
  else if (!store.loaded)
    body = chat.loadFailed ? (
      <Centered>
        <p>{chat.loadFailed === "no_connection" ? t("loadFailed") : reasonText(t, chat.loadFailed)}</p>
        {chat.loadFailed === "signed_out" ? <SignIn /> : <Button onClick={session.wake}>{t("retryNow")}</Button>}
      </Centered>
    ) : (
      <Loading label={t("loading")} />
    );
  else if (!isForThisView(store.state)) body = <Centered><p>{t("notHere")}</p><OtherViewLink /></Centered>;
  else if (!items.length) body = <p className="flex min-h-[50vh] items-center justify-center text-center text-2xl font-semibold tracking-tight md:min-h-0 md:pt-20">{t("empty")}</p>;
  else
    body = items.map((item) => {
      if (!("type" in item)) return <Guard key={item.messageId} of={item} instead={part}><LocalMessage item={item} onRetry={item.phase === "unreturned" || item.phase === "doubtful" ? session.returnAgain : session.retryLocal} onDiscard={session.discard} onEdit={session.edit} onDismiss={session.dismiss} /></Guard>;
      if (item.type === "turn") {
        const mine = away && (item.steps.some((s) => s.key === away.firstKey) || item.answers.some((a) => a.key === away.firstKey));
        const runs = item.turn?.status === "running";
        // A helper can work on after its turn: its clock must stand still as well.
        const moves = runs || item.steps.some((s) => s.status === "running" || s.helpers?.some((h) => h.status === "running"));
        return <Guard key={item.key} of={item} instead={part}><Turn item={item} frozen={moves && frozen} lost={runs && chat.rereading ? "signIn" : runs && chat.link.kind !== "ok" && chat.link.kind !== "back" ? (chat.link.kind === "lost" ? "connection" : "signIn") : null} stopping={!!chat.stopping?.split(" ").includes(item.turnId ?? "")} stopOpen={!!chat.stopOpen?.split(" ").includes(item.turnId ?? "")} silent={runs && silent} away={mine ? away : null} isReading={isReading} onAnswer={session.answer} fieldQuestion={item.waiting.some((w) => w.key === fieldQuestion) ? fieldQuestion : null} latest={item.key === newestAnswer} /></Guard>;
      }
      const divider = away?.firstKey === item.key ? <Divider>{away.label}</Divider> : null;
      if (item.type === "note") return <Fragment key={item.key}>{divider}<Guard of={item} instead={part}>{"code" in item.note && item.note.code === "no_record" ? <Foreign origin="none" text={item.note.text} /> : item.note.kind === "message" ? <Foreign origin={item.note.origin} text={item.note.text} cut={item.waits?.cut} waits={item.waits?.state} differs={item.note.differs} withdrawn={item.note.withdrawn}><TakeBack item={item} onTakeBack={session.retract} /></Foreign> : <p className="text-sm text-ui-muted-foreground wrap-anywhere"><NoteText note={item.note} /></p>}</Guard></Fragment>;
      // A key of its own, not the place in a list: what is loaded above must not
      // make every message below anew.
      return <Fragment key={item.messageId ?? item.key}>{divider}<Guard of={item} instead={part}><SentMessage item={item} kept={!!item.messageId && chat.kept.has(item.messageId)} resent={chat.resent.has(item.key)} retrying={!!item.messageId && chat.retrying.has(item.messageId)} onRetry={session.tryAgain} onTakeBack={session.retract} onPlanOff={session.planOff} /></Guard></Fragment>;
    });

  return (
    <div className="flex min-h-0 flex-1 flex-col overflow-hidden">
      <div ref={box} data-scroller className="min-h-0 flex-1 overflow-x-hidden overflow-y-auto overscroll-contain px-4 [overflow-anchor:none] [scrollbar-width:none] md:px-6">
        <div ref={top} aria-hidden />
        <div ref={content} className="mx-auto flex max-w-[680px] flex-col gap-4 pt-4 pb-6 md:pt-8 md:pb-12">
          {store.loaded && store.from ? (
            <Button variant="ghost" className="self-center" disabled={chat.loadingOlder} onClick={() => void session.loadOlder()}>
              {chat.loadingOlder ? <Spinner /> : null}
              {t("loadOlder")}
            </Button>
          ) : null}
          <ScrollAnchorContext.Provider value={anchor}><Grown.Provider value={keep}>{body}</Grown.Provider></ScrollAnchorContext.Provider>
        </div>
      </div>
      {atEnd && !holdsRoom ? null : (
        // Its own row under the conversation, not on top of it: it can never
        // cover a button or a field. Out of sight nobody reaches it either.
        <div data-to-end style={atEnd ? { visibility: "hidden" } : undefined} className="flex shrink-0 justify-center py-1 [@container_view_(max-height:32rem)]:py-0">
          <Button variant="outline" onClick={jumpToEnd} className="rounded-full bg-ui-popover [@container_view_(max-height:32rem)]:h-8 [@container_view_(max-height:32rem)]:text-xs">
            <IconArrowDown aria-hidden stroke={1.75} />
            {fresh ? t("toEndNew", { count: fresh }) : t("toEnd")}
          </Button>
        </div>
      )}
    </div>
  );
});
