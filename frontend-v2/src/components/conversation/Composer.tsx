"use client";

/**
 * The message field. Send and Stop share one place: Stop while anything of the
 * chat works and nothing is typed, Send as soon as there is something to send —
 * it then waits its turn, and Stop moves into the line above the field. While a
 * question is open the text is its answer, or it is not sent at all: two sides
 * never wait for each other. Model, effort and context show what the harness
 * confirmed.
 */
import { useEffect, useLayoutEffect, useRef, useState, type ClipboardEvent, type KeyboardEvent, type ReactNode } from "react";
import { useTranslations } from "next-intl";
import { IconAlertCircle, IconArrowUp, IconFile, IconListCheck, IconPlayerStopFilled, IconPlus, IconRefresh, IconX } from "@tabler/icons-react";
import { Button } from "@/components/foundation/Button";
import { LiveDot, Ring, Spinner } from "@/components/foundation/Indicators";
import { HarnessIcon } from "@/components/shared/HarnessIcon";
import { useNow } from "@/hooks/useNow";
import type { ChatSession, ChatSnapshot } from "@/lib/chatCore/session";
import { serverNow } from "@/lib/chatCore/transport";
import { useEffortWord } from "@/lib/effortWord";
import { cn } from "@/lib/utils";
import type { Draft } from "./useDraft";
import { LocalPicture, isPicture } from "./Picture";
import { clock, fileReason } from "./format";
import { isForThisView } from "@/lib/chatCore/timeline";
import { freeField } from "./question";

const STROKE = 1.75;
const MAX_ROWS = 8;

function WorkingFor({ since }: { since: string }) {
  const t = useTranslations("conversation.composer");
  useNow(1000);
  return <span className="tabular-nums">{t("working", { clock: clock(serverNow() - Date.parse(since)) })}</span>;
}

const LINE = "flex min-h-8 flex-wrap items-center gap-x-2 px-2 text-xs md:px-1";
/** A mouse or a trackpad: taking the focus opens no keyboard over the chat. */
const atDesk = () => window.matchMedia?.("(min-width: 768px) and (pointer: fine)").matches === true;

/** A button in the line above the field: a full finger target that does not
 *  make the line higher. */
const LineButton = ({ onClick, disabled, children }: { onClick: () => void; disabled?: boolean; children: ReactNode }) => (
  <Button variant="ghost" size="sm" className="text-ui-foreground touch:-my-1.5" disabled={disabled} onClick={onClick}>{children}</Button>
);

interface StatusProps {
  chat: ChatSnapshot;
  /** The question waits and this text cannot be its answer. */
  blocked: boolean;
  /** Sends the text instead of an answer; missing where that is not possible. */
  onSkip: (() => void) | null;
  skipLabel: string;
  /** Stop has no place in the field right now. */
  stopHere: boolean;
  onStop: () => void;
}

/** Above the field while anything of the chat works, also when the answer is
 *  finished and only a helper works on. Silent while the connection is gone:
 *  the strip under the header says what is known then. */
function Status({ chat, blocked, onSkip, skipLabel, stopHere, onStop }: StatusProps) {
  const t = useTranslations("conversation");
  const { since, waiting, helpers, work, working, stopUnconfirmed } = chat.timeline;
  if (chat.link.kind !== "ok" && chat.link.kind !== "back") return null;
  const stop = (label: string) => <LineButton disabled={chat.stopping !== null} onClick={onStop}>{chat.stopping ? <Spinner /> : <IconPlayerStopFilled aria-hidden className="size-3" />}{chat.stopping ? t("composer.stopping") : label}</LineButton>;
  if (stopUnconfirmed)
    return (
      <div role="status" className={cn(LINE, "text-ui-warn")}>
        <IconAlertCircle aria-hidden className="size-3.5 shrink-0" stroke={STROKE} />
        <span className="min-w-0 flex-1">{t("turn.stopUnconfirmed")}</span>
        {work ? stop(t("composer.stopAgain")) : null}
      </div>
    );
  if (working === "no") return null;
  if (blocked)
    return (
      <div role="status" data-region="working" className={cn(LINE, "text-ui-warn")}>
        <span className="min-w-0">{t("composer.waitsAbove")}</span>
        <span className="ml-auto flex flex-wrap justify-end">
          {onSkip ? <LineButton onClick={onSkip}>{skipLabel}</LineButton> : null}
          {stopHere ? stop(t("composer.stop")) : null}
        </span>
      </div>
    );
  return (
    <div data-region="working" className={cn(LINE, waiting ? "font-medium text-ui-warn" : "text-ui-muted-foreground")}>
      {working === "unknown" ? <span className="min-w-0 flex-1">{t(chat.timeline.unheard ? "composer.unheard" : "composer.silent")}</span> : waiting ? t("composer.waiting") : <><LiveDot className="size-1.5" />{since ? <WorkingFor since={since} /> : helpers ? t("composer.background", { count: helpers }) : t("turn.working")}</>}
      {stopHere ? <span className="ml-auto">{stop(t("composer.stop"))}</span> : null}
    </div>
  );
}

function Files({ draft, chat }: { draft: Draft; chat: ChatSnapshot }) {
  const t = useTranslations("conversation");
  if (!draft.files.length) return null;
  return (
    <div className="flex flex-col gap-1.5 px-3 pt-3">
      <ul className="flex flex-wrap gap-1.5">
        {draft.files.map((f) => (
          <li key={f.key} className={cn("flex max-w-full items-center gap-1.5 rounded-md hairline bg-ui-secondary pl-2 text-xs", f.error && "border-ui-destructive/50")}>
            {f.error ? <IconAlertCircle aria-hidden className="size-3.5 shrink-0 text-ui-destructive" stroke={STROKE} /> : !f.sent ? <Spinner className="size-3" /> : f.file && isPicture(f.file.type) ? <LocalPicture file={f.file} /> : <IconFile aria-hidden className="size-3.5 shrink-0" stroke={STROKE} />}
            <span className="min-w-0 py-1 wrap-anywhere">{f.error ? `${f.name}: ${fileReason(t, f.error, chat.store.state?.capabilities?.attachmentLimits)}` : f.name}</span>
            {!f.sent && !f.error ? <span className="sr-only" role="status">{t("composer.uploading", { name: f.name })}</span> : null}
            <span className="flex shrink-0">
              {f.error === "no_connection" && f.file ? <Button variant="ghost" size="icon-sm" aria-label={t("composer.retryUpload", { name: f.name })} onClick={() => draft.retry(f)}><IconRefresh aria-hidden stroke={STROKE} /></Button> : null}
              <Button variant="ghost" size="icon-sm" aria-label={t("composer.remove", { name: f.name })} onClick={() => draft.remove(f.key)}><IconX aria-hidden stroke={STROKE} /></Button>
            </span>
          </li>
        ))}
      </ul>
      {draft.broken ? <p role="status" className="text-xs text-ui-muted-foreground">{t("composer.fixFiles")}</p> : null}
    </div>
  );
}

/** Read-only here: what the harness reported, nothing when it reported nothing.
 *  With too little room (a very large font) the effort and the ring go first,
 *  then the word "Plan", and the model's name last; its logo stays. */
function Model({ chat }: { chat: ChatSnapshot }) {
  const t = useTranslations("conversation.composer");
  const effortWord = useEffortWord();
  const state = chat.store.state;
  const model = state?.model?.confirmed;
  const pct = state?.context?.usedPct;
  return (
    <>
      {model ? (
        <span className="flex min-w-0 items-center gap-1.5 px-2 text-sm">
          {state?.harness ? <HarnessIcon harness={state.harness} size={15} className="mr-0.5 shrink-0" /> : null}
          <span className="truncate @max-[14rem]:sr-only"><span className="sr-only">{t("model", { name: "" })}</span>{model}</span>
          {state?.effort?.confirmed ? <span className="shrink-0 text-ui-muted-foreground @max-xs:hidden">{effortWord(state.effort.confirmed)}</span> : null}
        </span>
      ) : null}
      {pct != null ? (
        <span title={t("context", { pct: Math.round(pct) })} className="flex shrink-0 items-center gap-1.5 px-2 text-xs text-ui-muted-foreground tabular-nums @max-xs:hidden">
          <Ring pct={pct} />
          <span className="max-md:sr-only"><span className="sr-only">{t("context", { pct: Math.round(pct) })}</span><span aria-hidden>{Math.round(pct)} %</span></span>
        </span>
      ) : null}
    </>
  );
}

function PlanSwitch({ session, chat }: { session: ChatSession; chat: ChatSnapshot }) {
  const t = useTranslations("conversation.composer");
  const modes = useTranslations("chat.mode");
  const mode = chat.store.state?.mode;
  const other = mode?.options.find((o) => o.value !== "plan");
  if (!mode || !other || !mode.options.some((o) => o.value === "plan")) return null;
  const on = mode.value === "plan";
  return (
    <Button variant="ghost" size="sm" aria-pressed={on} title={t(on ? "planOn" : "planOff")} disabled={chat.timeline.since !== null} onClick={() => void session.setMode(on ? other.value : "plan")}>
      <IconListCheck aria-hidden className="hidden @max-2xs:block" stroke={STROKE} />
      <span className="@max-2xs:sr-only">{modes("plan")}</span>
    </Button>
  );
}

/** Said the first time plan mode is on, on this device. */
function PlanHint({ session, chat }: { session: ChatSession; chat: ChatSnapshot }) {
  const t = useTranslations("conversation");
  if (chat.told.plan || chat.store.state?.mode?.value !== "plan") return null;
  return (
    <div role="status" data-region="plan-hint" className="flex items-center gap-2 px-2 text-xs text-ui-muted-foreground md:px-1">
      <span className="min-w-0 flex-1">{t("composer.planOn")}</span>
      <Button variant="ghost" size="icon-sm" aria-label={t("link.close")} onClick={() => session.setTold("plan")}><IconX aria-hidden stroke={STROKE} /></Button>
    </div>
  );
}

export function Composer({ session, chat, draft }: { session: ChatSession; chat: ChatSnapshot; draft: Draft }) {
  const t = useTranslations("conversation");
  const field = useRef<HTMLTextAreaElement>(null);
  const picker = useRef<HTMLInputElement>(null);
  const [answering, setAnswering] = useState(false);
  const { work, items } = chat.timeline;
  const runs = chat.timeline.since !== null;
  const can = chat.store.state?.capabilities;
  const something = draft.text.trim() !== "" || draft.files.length > 0;
  const stopping = work !== null && chat.stopping === work;
  const locked = runs && can?.queue === "no";

  // An open question comes first: the text is its answer, or it waits here.
  const ask = items.flatMap((i) => (i.type === "turn" ? i.waiting : []))[0] ?? null;
  const free = ask && draft.files.length === 0 ? freeField(ask.request) : null;
  const blocked = ask !== null && free === null && something;

  const ready = something && isForThisView(chat.store.state) && !draft.uploading && !draft.broken && !answering && chat.store.loaded && !chat.store.gone;
  const canSend = ready && !blocked && (free !== null || !locked);
  const canStop = work !== null && can?.cancel !== "no";
  const showStop = canStop && !something;

  // The operator can write at once: when the chat opens at a desk, and wherever
  // a text came back into the field.
  const { loaded } = chat.store;
  useEffect(() => {
    if (loaded && atDesk() && document.activeElement === document.body) field.current?.focus({ preventScroll: true });
  }, [loaded]);
  useEffect(() => {
    const el = field.current;
    if (!draft.returned || !el) return;
    el.focus({ preventScroll: true });
    el.setSelectionRange(el.value.length, el.value.length);
  }, [draft.returned]);

  useLayoutEffect(() => {
    const el = field.current;
    if (!el) return;
    el.style.height = "auto";
    const line = parseFloat(getComputedStyle(el).lineHeight) || 24;
    const max = line * MAX_ROWS;
    el.style.height = `${Math.min(el.scrollHeight, max)}px`;
    el.style.overflowY = el.scrollHeight > max ? "auto" : "hidden";
  }, [draft.text]);

  const send = async () => {
    if (!canSend) return;
    const text = draft.text.trim();
    if (!ask || !free) {
      session.send(text, draft.ready);
      return draft.clear();
    }
    setAnswering(true);
    // The words stay in the field until the question has them.
    if (await session.answer(ask.key, "accept", { [free]: text })) draft.clear();
    setAnswering(false);
  };
  /** Nobody has to answer: the question is dropped, the text is a message. */
  const skip = async () => {
    if (!ask || !ready) return;
    setAnswering(true);
    if (await session.answer(ask.key, "cancel")) {
      session.send(draft.text.trim(), draft.ready);
      draft.clear();
    }
    setAnswering(false);
  };
  const stop = async () => {
    await session.cancel();
    if (atDesk()) field.current?.focus({ preventScroll: true });
  };
  const onKeyDown = (e: KeyboardEvent) => {
    // An IME ends a word with Enter: not a message.
    if (e.key !== "Enter" || e.shiftKey || e.nativeEvent.isComposing) return;
    e.preventDefault();
    if (!e.repeat) void send();
  };
  const onPaste = (e: ClipboardEvent) => {
    const files = [...e.clipboardData.files];
    if (!files.length) return;
    e.preventDefault();
    draft.attach(files);
  };

  return (
    <div className="mx-auto w-full max-w-[728px] px-2 pb-safe md:mb-3 md:px-6">
      <PlanHint session={session} chat={chat} />
      <Status chat={chat} blocked={blocked} onSkip={ask?.request.type === "question" && ready ? () => void skip() : null} skipLabel={t(ask?.request.plan_approval ? "composer.stopAndSend" : "composer.skipAndSend")} stopHere={canStop && !showStop} onStop={() => void stop()} />
      <div data-composer className="@container ui-focus-within rounded-xl hairline bg-ui-card">
        <Files draft={draft} chat={chat} />
        <textarea
          ref={field}
          rows={1}
          value={draft.text}
          onChange={(e) => draft.setText(e.target.value)}
          onKeyDown={onKeyDown}
          onPaste={onPaste}
          aria-label={t(free ? "composer.answer" : "composer.placeholder")}
          placeholder={t(free ? "composer.answer" : "composer.placeholder")}
          className="block w-full resize-none bg-transparent px-4 pt-3.5 pb-2 text-base leading-normal text-ui-foreground placeholder:text-ui-muted-foreground"
        />
        <div className="flex items-center gap-0.5 px-1.5 pb-1.5 md:px-2 md:pb-2">
          <input ref={picker} type="file" multiple hidden onChange={(e) => {
            draft.attach([...(e.target.files ?? [])]);
            e.target.value = "";
          }} />
          {can?.attachments?.length === 0 ? null : (
            <Button variant="ghost" size="icon" aria-label={t("composer.attach")} title={t("composer.attach")} onClick={() => picker.current?.click()}><IconPlus aria-hidden stroke={STROKE} /></Button>
          )}
          <PlanSwitch session={session} chat={chat} />
          <Model chat={chat} />
          <span className="flex-1" />
          {showStop ? (
            <Button variant="ghost" size="icon" aria-label={t(stopping ? "composer.stopping" : "composer.stop")} title={t("composer.stop")} disabled={stopping} onClick={() => void stop()} className="rounded-full border border-ui-foreground/30 text-ui-foreground">
              {stopping ? <Spinner /> : <IconPlayerStopFilled aria-hidden className="size-3.5" />}
            </Button>
          ) : (
            <Button variant={canSend ? "primary" : "secondary"} size="icon" aria-label={t("composer.send")} title={t("composer.send")} disabled={!canSend} onClick={() => void send()} className={cn("rounded-full", !canSend && "bg-ui-muted text-ui-muted-foreground disabled:opacity-100")}>
              {answering ? <Spinner /> : <IconArrowUp aria-hidden stroke={2} />}
            </Button>
          )}
        </div>
      </div>
    </div>
  );
}
