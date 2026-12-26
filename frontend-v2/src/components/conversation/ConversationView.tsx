"use client";

/**
 * An open chat (ADR-117, stage 2a): header, connection strip, conversation,
 * message field. It knows a chat id and nothing of agents or programs.
 * Reachable only through the development page `/conversation` for now.
 */
import { useCallback, useEffect, useState, type ReactNode } from "react";
import { useLocale, useTranslations } from "next-intl";
import { IconChevronLeft, IconWifi, IconWifiOff, IconX } from "@tabler/icons-react";
import { Button } from "@/components/foundation/Button";
import { ChatQuoteContext } from "@/components/chat/chatQuote";
import { copyText } from "@/lib/clipboard";
import type { ChatSession, ChatSnapshot } from "@/lib/chatCore/session";
import { plain } from "@/lib/chatCore/steps";
import { useChat } from "@/lib/chatCore/useChat";
import type { Transport } from "@/lib/chatCore/transport";
import type { ChatPlace } from "@/lib/chatCore/types";
import { ALL_CHATS_HREF } from "@/lib/chatLinks";
import { formatClockTime } from "@/lib/clockTime";
import { useWaitingBack } from "@/components/layout/useWaitingBack";
import { LineButton } from "./LineButton";
import { Composer } from "./Composer";
import { Context, hasContext } from "./ModelRow";
import { usePhone } from "@/components/foundation/Overlay";
import { Announcer } from "./Announcer";
import { Guard } from "./Guard";
import { SignIn } from "./OperatorMessage";
import { MayWrite, Paused, OtherView } from "./PermissionCard";
import { Thread } from "./Thread";
import { ChatId } from "./Picture";
import { TodoStrip } from "./TodoStrip";
import { PlaceLine } from "./PlaceLine";
import { useDraft } from "./useDraft";
import { useQuiet } from "./useQuiet";
import { reasonText } from "./format";

const STROKE = 1.75;
const NOTICE_MS = 6_000;

/** Under the header, in the flow: it pushes the chat down, it covers nothing. */
function LinkStrip({ chat, typed, onClose }: { chat: ChatSnapshot; /** What stands in the field: loading again would lose it. */ typed: string; onClose: () => void }) {
  const t = useTranslations("conversation.link");
  const close = useTranslations("common");
  const locale = useLocale();
  const [copied, setCopied] = useState<"copied" | "copyFailed" | null>(null);
  const { link } = chat;
  // Before the chat is loaded its place says why it is not there.
  if (link.kind === "ok" || !chat.store.loaded) return null;
  // Nothing keeps these words any more: leaving the page loses them.
  const copy = typed ? <LineButton onClick={() => void copyText(typed).then((ok) => setCopied(ok ? "copied" : "copyFailed"))}>{t(copied ?? "copyText")}</LineButton> : null;
  if (link.kind === "changed")
    return (
      <div role="status" data-link="changed" className="flex min-h-9 shrink-0 flex-wrap items-center justify-center gap-1 hairline-b bg-ui-sidebar px-4 py-1 text-sm touch:min-h-11">
        <span className="min-w-0 text-ui-warn">{t(link.other ? "otherPerson" : "changed")}{typed ? ` ${t("textGoes")}` : ""}</span>
        {copy}
        <LineButton onClick={() => window.location.reload()}>{t("reload")}</LineButton>
      </div>
    );
  if (link.kind === "signed_out")
    return (
      <div role="status" data-link="signed_out" className="flex min-h-9 shrink-0 flex-wrap items-center justify-center gap-1 hairline-b bg-ui-sidebar px-4 text-sm touch:min-h-11">
        <span className="min-w-0 text-ui-warn">{t("signedOut")}{link.forgotten && typed ? `. ${t("textGoesSignIn")}` : ""}</span>
        {link.forgotten ? copy : null}
        <SignIn />
      </div>
    );
  const back = link.kind === "back";
  const Sign = back ? IconWifi : IconWifiOff;
  return (
    <div role="status" data-link={link.kind} className="flex h-9 shrink-0 items-center justify-center gap-2 hairline-b bg-ui-sidebar text-sm touch:h-11">
      <Sign aria-hidden className={back ? "size-4 text-ui-ok" : "size-4 text-ui-muted-foreground"} stroke={STROKE} />
      <span className="truncate">{back ? t(link.reloaded ? "backReloaded" : chat.away ? "backNew" : "back") : t("lost", { time: formatClockTime(new Date(link.since).toISOString(), locale) ?? "" })}</span>
      {back ? <Button variant="ghost" size="icon-sm" aria-label={close("close")} onClick={onClose}><IconX aria-hidden stroke={STROKE} /></Button> : null}
    </div>
  );
}

/** Said once, until it is read: nothing is lost silently. Where a gap entry is
 *  loaded it says so itself, in its place. */
function Incomplete({ session, chat }: { session: ChatSession; chat: ChatSnapshot }) {
  const t = useTranslations("conversation");
  const close = useTranslations("common");
  if (!chat.timeline.incomplete || chat.told.incomplete) return null;
  return (
    <div role="status" data-region="incomplete" className="flex min-h-9 shrink-0 items-center justify-center gap-2 hairline-b bg-ui-sidebar pl-4 text-sm text-ui-muted-foreground touch:min-h-11">
      <span className="min-w-0">{t("gap.incomplete")}</span>
      <Button variant="ghost" size="icon-sm" aria-label={close("close")} onClick={() => session.setTold("incomplete")}><IconX aria-hidden stroke={STROKE} /></Button>
    </div>
  );
}

/** No place for this chat: which ones have them, and the way there. */
function BusyChats({ session, chat, onOpenChat }: { session: ChatSession; chat: ChatSnapshot; onOpenChat?: (chatId: string) => void }) {
  const t = useTranslations("conversation");
  const close = useTranslations("common");
  const { busy } = chat;
  if (!busy) return null;
  return (
    <div role="status" data-region="busy" className="mx-auto flex w-full max-w-[728px] shrink-0 items-start gap-2 px-4 pb-1.5 text-sm md:px-6">
      <div className="min-w-0 flex-1 py-1.5">
        <p>{busy.free ? t("busy.free") : busy.limit ? t("busy.limit", { count: busy.limit }) : t("busy.some")} {busy.chats.length ? t(busy.free ? "busy.still" : "busy.these") : busy.free ? null : t("busy.later")}</p>
        {busy.chats.length ? (
          <ul className="flex flex-wrap gap-1.5 pt-1.5">
            {busy.chats.map((c) => {
              const title = plain(c.title ?? "").trim() || t("untitled");
              return <li key={c.chatId} className="flex max-w-full min-w-0">{onOpenChat ? <Button variant="outline" size="sm" className="max-w-full min-w-0" onClick={() => onOpenChat(c.chatId)}><span className="truncate">{title}</span></Button> : <span className="truncate">{title}</span>}</li>;
            })}
          </ul>
        ) : null}
      </div>
      <Button variant="ghost" size="icon-sm" aria-label={close("close")} onClick={session.dismissBusy}><IconX aria-hidden stroke={STROKE} /></Button>
    </div>
  );
}

/** What did not work, and the way back from a discarded message. */
function Messages({ session, chat }: { session: ChatSession; chat: ChatSnapshot }) {
  const t = useTranslations("conversation");
  const { notice, discarded } = chat;
  useEffect(() => {
    if (!notice) return;
    const id = setTimeout(session.dismissNotice, NOTICE_MS);
    return () => clearTimeout(id);
  }, [notice, session]);
  // It stands above the field already, and stays there.
  const text = notice && !(notice.code === "stop_unanswered" && chat.stopOpen) ? (t.has(`notice.${notice.code}`) ? t(`notice.${notice.code}`) : t("notice.other", { reason: reasonText(t, notice.code) })) : null;
  return (
    <div role="status" className="mx-auto w-full max-w-[728px] px-4 text-sm md:px-6">
      {text ? <p className="py-1.5">{text}</p> : null}
      {discarded ? (
        <p className="flex items-center gap-1">
          {t("message.discarded")}
          <LineButton onClick={session.undoDiscard}>{t("message.undo")}</LineButton>
        </p>
      ) : null}
    </div>
  );
}

/** It fills the box it is put into: a whole page, or a panel beside one. The
 *  box has a height; the page around it has the `<main>`. */
export interface ConversationViewProps {
  /** A word of the page about this chat, right under its header. It takes the
   *  place of the view's own word that the chat is paused: one of them is enough. */
  notice?: ReactNode;
  chatId: string;
  /** Leaves the chat on a phone; without it there is no back button. */
  onBack?: () => void;
  /** Opens another chat (`/new` and `/clear` make one). */
  onOpenChat?: (chatId: string) => void;
  /** This chat in the other view, where a permission is answered today. */
  otherViewHref?: string;
  /** Header buttons of later stages (computer, settings, more). A function
   *  gets what the header needs to know: the chat's own computer, and how many
   *  turns ended so far (the Files page reads again when one ends). */
  actions?: ReactNode | ((chat: { place: ChatPlace | null; turned: number }) => ReactNode);
  /** What the chat list calls this chat when the chat itself has no title yet
   *  ("Alpha · chat 3"): the header says the same, never "Untitled" beside it. */
  listedAs?: string;
  /** A chat that is not made yet ("New chat"): its transport, and who it goes
   *  to when more than one agent could hold it (`lead`, above the field while
   *  nothing was said). `chatId` only names its place on this device. */
  draft?: { transport: () => Transport; lead?: ReactNode };
}

/** The same back as every page's (BackToOverview), as the round button of a chat. */
function Back({ onBack }: { onBack: () => void }) {
  const { waits, label } = useWaitingBack();
  return (
    <Button variant="secondary" size="icon" aria-label={label} onClick={onBack} className="relative size-11 rounded-full hairline md:hidden">
      <IconChevronLeft aria-hidden className="size-5" stroke={STROKE} />
      {waits ? <span data-testid="back-dot" aria-hidden className="absolute top-2 right-2 size-2 rounded-full bg-ui-warn" /> : null}
    </Button>
  );
}

function Conversation({ chatId, notice, onBack, onOpenChat, actions, listedAs, draft: unmade }: ConversationViewProps) {
  const t = useTranslations("conversation");
  const { session, chat } = useChat(chatId, unmade?.transport);
  const draft = useDraft(session, chat);
  const quoteInField = useCallback((text: string) => draft.quote(text), [draft.quote]);
  const canQuote = chat.store.loaded && !chat.store.gone && !chat.store.state?.paused && chat.store.state?.canSend !== false;
  const quiet = useQuiet(chat);
  const [over, setOver] = useState(false);
  const { newChat } = chat;
  useEffect(() => {
    if (newChat) onOpenChat?.(newChat);
  }, [newChat, onOpenChat]);
  // Nothing is claimed before the chat is here; an empty one is a new one.
  const title = plain(chat.store.state?.title ?? "") || (chat.store.loaded ? plain(listedAs ?? "") : "") || (!chat.store.loaded ? "" : chat.timeline.items.length || chat.outbox.length ? t("untitled") : t("newChat"));
  // The context ring: on the phone in the header's pill (one ring, not two); the desktop keeps it in the field row.
  const phone = usePhone();
  const ring = phone && hasContext(chat.store.state) ? <Context state={chat.store.state} header /> : null;
  const place = chat.store.state?.place ?? null;
  const turned = chat.timeline.items.reduce(
    (n, item) => n + (item.type === "turn" && item.turn?.status === "ended" ? 1 : 0),
    0,
  );
  const shown = typeof actions === "function" ? actions({ place, turned }) : actions;
  const files = (e: React.DragEvent) => [...e.dataTransfer.types].includes("Files");

  // When the room is not enough for all: first the conversation gives way, then
  // the notes scroll in themselves. The message field and Stop always stay: what
  // still does not fit leaves at the top (`justify-end`), never at the bottom.
  // The keyboard is not padded here: the app shell already ends at the visible
  // edge (`.app-shell-height` subtracts `--keyboard-inset`), a second padding
  // lifted the message field by the keyboard's height once more.
  return (
    <section
      aria-label={title || undefined}
      data-conversation
      className="ui-scope relative flex h-full min-h-0 min-w-0 flex-col justify-end overflow-hidden bg-ui-background antialiased [container-name:view] [container-type:size]"
      onDragOver={(e) => {
        if (!files(e)) return;
        e.preventDefault();
        setOver(true);
      }}
      onDragLeave={(e) => !e.currentTarget.contains(e.relatedTarget as Node | null) && setOver(false)}
      onDrop={(e) => {
        if (!files(e)) return;
        e.preventDefault();
        setOver(false);
        draft.attach([...e.dataTransfer.files]);
      }}
    >
      {/* Phone, measures of the Claude app: 16 side margin, a row of 44 right under the
          safe area (or 8 without one), a 44 back circle, a 17 title (text-lg in this scope) 12 after it, no line under
          it; the thread fades out under the row instead. From md up nothing of this applies. */}
      <div aria-hidden className="h-inset-top max-md:min-h-2" />
      <header className="flex h-11 shrink-0 items-center gap-3 px-4 md:h-12 md:gap-1 md:pr-3 md:pl-6 md:hairline-b [@container_view_(max-height:20rem)]:h-8 [@container_view_(max-height:12rem)]:hidden">
        {onBack ? <Back onBack={onBack} /> : null}
        <h1 title={title} className="min-w-0 flex-1 truncate text-lg font-semibold md:px-0 md:text-sm md:font-medium">{title || <span className="sr-only">{t(chat.store.gone ? "notAvailable" : chat.loadFailed ? "untitled" : "loading")}</span>}</h1>
        {ring || shown ? <div className="flex shrink-0 items-center md:contents max-md:h-11 max-md:rounded-full max-md:bg-ui-secondary max-md:px-1 max-md:hairline empty:hidden">{ring}{shown}</div> : null}
      </header>
      <div aria-hidden className="pointer-events-none relative z-10 -mb-5 h-5 shrink-0 bg-linear-to-b from-ui-background to-transparent md:hidden" />
      <LinkStrip chat={chat} typed={draft.message()} onClose={session.dismissLink} />
      <Incomplete session={session} chat={chat} />
      {notice || chat.store.state?.paused ? <div role="status" data-region="paused" className="shrink-0 hairline-b bg-ui-sidebar px-4 py-2 text-center text-sm text-ui-warn">{notice || t("paused")}</div> : null}
      <ChatId.Provider value={chatId}><MayWrite.Provider value={chat.store.state?.canSend !== false}><Paused.Provider value={!!chat.store.state?.paused}><ChatQuoteContext.Provider value={canQuote ? quoteInField : null}><Thread session={session} chat={chat} quiet={quiet} /></ChatQuoteContext.Provider></Paused.Provider></MayWrite.Provider></ChatId.Provider>
      <Announcer chat={chat} />
      <div className="max-h-[30%] min-h-0 shrink overflow-y-auto [&:has(p,button)]:min-h-8">
        <Messages session={session} chat={chat} />
        <BusyChats session={session} chat={chat} onOpenChat={onOpenChat} />
      {chat.timeline.plan ? <Guard of={chat.timeline.plan} instead={<p className="px-4 text-center text-sm text-ui-muted-foreground">{t("broken.part")}</p>}><TodoStrip todo={chat.timeline.plan} /></Guard> : null}
      </div>
      {/* Never seen by this person: nothing can be written there. */}
      {unmade?.lead && chat.store.loaded && !chat.timeline.items.length && !chat.outbox.length ? <div data-region="lead" className="shrink-0 px-4 pb-1 md:px-6">{unmade.lead}</div> : null}
      <PlaceLine place={chat.store.state?.place} />
      {chat.store.gone && !chat.store.loaded ? null : <Composer session={session} chat={chat} quiet={quiet} draft={draft} />}
      {over ? <div className="pointer-events-none absolute inset-2 z-30 flex items-center justify-center rounded-xl border-2 border-dashed border-ui-foreground/30 bg-ui-background/90 text-sm">{t("composer.drop")}</div> : null}
    </section>
  );
}

/** Nothing of the chat could be drawn: what is typed is stored, a new try is
 *  one tap away. */
function Broken({ onAgain }: { onAgain: () => void }) {
  const t = useTranslations("conversation");
  return (
    <section data-conversation className="ui-scope flex h-full flex-col items-center justify-center gap-3 bg-ui-background p-4 text-center text-sm text-ui-muted-foreground">
      <p role="alert">{t("broken.view")}</p>
      <Button onClick={onAgain}>{t("link.reload")}</Button>
    </section>
  );
}

export function ConversationView(props: ConversationViewProps) {
  const [tries, setTries] = useState(0);
  return (
    <Guard of={`${props.chatId} ${tries}`} instead={<Broken onAgain={() => setTries(tries + 1)} />}>
      <OtherView.Provider value={props.otherViewHref ?? ALL_CHATS_HREF}><Conversation key={`${props.chatId} ${tries}`} {...props} /></OtherView.Provider>
    </Guard>
  );
}
