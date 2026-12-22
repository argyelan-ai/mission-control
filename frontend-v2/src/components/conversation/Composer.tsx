"use client";

/**
 * The message field. Send and Stop share one place: Stop while anything of the
 * chat works and nothing is typed, Send as soon as there is something to send — it then
 * waits its turn. Model, effort and context show what the harness confirmed.
 */
import { useLayoutEffect, useRef, type ClipboardEvent, type KeyboardEvent } from "react";
import { useTranslations } from "next-intl";
import { IconAlertCircle, IconArrowUp, IconFile, IconPlayerStopFilled, IconPlus, IconX } from "@tabler/icons-react";
import { Button } from "@/components/foundation/Button";
import { LiveDot, Ring, Spinner } from "@/components/foundation/Indicators";
import { HarnessIcon } from "@/components/shared/HarnessIcon";
import { useNow } from "@/hooks/useNow";
import type { ChatSession, ChatSnapshot } from "@/lib/chatCore/session";
import { serverNow } from "@/lib/chatCore/transport";
import { useEffortWord } from "@/lib/effortWord";
import { cn } from "@/lib/utils";
import type { Draft } from "./useDraft";
import { clock, reasonText } from "./format";

const STROKE = 1.75;
const MAX_ROWS = 8;

function WorkingFor({ since }: { since: string }) {
  const t = useTranslations("conversation.composer");
  useNow(1000);
  return <span className="tabular-nums">{t("working", { clock: clock(serverNow() - Date.parse(since)) })}</span>;
}

/** Above the field while anything of the chat works, also when the answer is
 *  finished and only a helper works on. Silent while the connection is gone:
 *  the strip under the header says what is known then. */
function Status({ chat, onStop }: { chat: ChatSnapshot; onStop: () => void }) {
  const t = useTranslations("conversation");
  const { since, waiting, helpers, work, working, stopUnconfirmed } = chat.timeline;
  if (stopUnconfirmed && chat.link.kind !== "lost")
    return (
      <div role="status" className="flex min-h-8 flex-wrap items-center gap-x-2 px-2 text-xs text-ui-warn md:px-1">
        <IconAlertCircle aria-hidden className="size-3.5 shrink-0" stroke={STROKE} />
        <span className="min-w-0 flex-1">{t("turn.stopUnconfirmed")}</span>
        {work ? <Button variant="ghost" size="sm" className="text-ui-foreground" disabled={chat.stopping !== null} onClick={onStop}>{chat.stopping ? <Spinner /> : null}{t(chat.stopping ? "composer.stopping" : "composer.stopAgain")}</Button> : null}
      </div>
    );
  if (chat.link.kind === "lost" || working === "no") return null;
  if (working === "unknown") return <div data-region="working" className="flex min-h-8 items-center px-2 text-xs text-ui-muted-foreground md:px-1">{t("composer.silent")}</div>;
  return (
    <div data-region="working" className="flex h-8 items-center gap-2 px-2 text-xs text-ui-muted-foreground md:px-1">
      {waiting ? t("composer.waiting") : <><LiveDot className="size-1.5" />{since ? <WorkingFor since={since} /> : helpers ? t("composer.background", { count: helpers }) : t("turn.working")}</>}
    </div>
  );
}

function Files({ draft }: { draft: Draft }) {
  const t = useTranslations("conversation");
  if (!draft.files.length) return null;
  return (
    <ul className="flex flex-wrap gap-1.5 px-3 pt-3">
      {draft.files.map((f) => (
        <li key={f.key} className={cn("flex max-w-full items-center gap-1.5 rounded-md hairline bg-ui-secondary pl-2 text-xs", f.error && "border-ui-destructive/50")}>
          {f.error ? <IconAlertCircle aria-hidden className="size-3.5 shrink-0 text-ui-destructive" stroke={STROKE} /> : f.sent ? <IconFile aria-hidden className="size-3.5 shrink-0" stroke={STROKE} /> : <Spinner className="size-3" />}
          <span className="truncate">{f.error ? `${f.name}: ${reasonText(t, f.error)}` : f.name}</span>
          {!f.sent && !f.error ? <span className="sr-only" role="status">{t("composer.uploading", { name: f.name })}</span> : null}
          <Button variant="ghost" size="icon-sm" aria-label={t("composer.remove", { name: f.name })} onClick={() => draft.remove(f.key)}><IconX aria-hidden stroke={STROKE} /></Button>
        </li>
      ))}
    </ul>
  );
}

/** Read-only here: what the harness reported, nothing when it reported nothing. */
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
          <span className="truncate"><span className="sr-only">{t("model", { name: "" })}</span>{model}</span>
          {state?.effort?.confirmed ? <span className="shrink-0 text-ui-muted-foreground">{effortWord(state.effort.confirmed)}</span> : null}
        </span>
      ) : null}
      {pct != null ? (
        <span title={t("context", { pct: Math.round(pct) })} className="flex shrink-0 items-center gap-1.5 px-2 text-xs text-ui-muted-foreground tabular-nums">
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
      {modes("plan")}
    </Button>
  );
}

export function Composer({ session, chat, draft }: { session: ChatSession; chat: ChatSnapshot; draft: Draft }) {
  const t = useTranslations("conversation");
  const field = useRef<HTMLTextAreaElement>(null);
  const picker = useRef<HTMLInputElement>(null);
  const { work } = chat.timeline;
  const runs = chat.timeline.since !== null;
  const can = chat.store.state?.capabilities;
  const something = draft.text.trim() !== "" || draft.ready.length > 0;
  const stopping = work !== null && chat.stopping === work;
  const locked = runs && can?.queue === "no";
  const canSend = something && !draft.uploading && !locked && chat.store.loaded && !chat.store.gone;
  const showStop = work !== null && !something && !draft.uploading && can?.cancel !== "no";

  useLayoutEffect(() => {
    const el = field.current;
    if (!el) return;
    el.style.height = "auto";
    const line = parseFloat(getComputedStyle(el).lineHeight) || 24;
    const max = line * MAX_ROWS;
    el.style.height = `${Math.min(el.scrollHeight, max)}px`;
    el.style.overflowY = el.scrollHeight > max ? "auto" : "hidden";
  }, [draft.text]);

  const send = () => {
    if (!canSend) return;
    session.send(draft.text.trim(), draft.ready);
    draft.clear();
  };
  const stop = async () => {
    for (const m of (await session.cancel()).reverse()) draft.putBack(m.text, m.attachments);
  };
  const onKeyDown = (e: KeyboardEvent) => {
    // An IME ends a word with Enter: not a message.
    if (e.key !== "Enter" || e.shiftKey || e.nativeEvent.isComposing) return;
    e.preventDefault();
    if (!e.repeat) send();
  };
  const onPaste = (e: ClipboardEvent) => {
    const files = [...e.clipboardData.files];
    if (!files.length) return;
    e.preventDefault();
    draft.attach(files);
  };

  return (
    <div className="mx-auto w-full max-w-[728px] px-2 pb-safe md:mb-3 md:px-6">
      <Status chat={chat} onStop={() => void stop()} />
      <div className="ui-focus-within rounded-xl hairline bg-ui-card">
        <Files draft={draft} />
        <textarea
          ref={field}
          rows={1}
          value={draft.text}
          onChange={(e) => draft.setText(e.target.value)}
          onKeyDown={onKeyDown}
          onPaste={onPaste}
          aria-label={t("composer.placeholder")}
          placeholder={t("composer.placeholder")}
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
            <Button variant={canSend ? "primary" : "secondary"} size="icon" aria-label={t("composer.send")} title={t("composer.send")} disabled={!canSend} onClick={send} className={cn("rounded-full", !canSend && "bg-ui-muted text-ui-muted-foreground disabled:opacity-100")}>
              <IconArrowUp aria-hidden stroke={2} />
            </Button>
          )}
        </div>
      </div>
    </div>
  );
}
