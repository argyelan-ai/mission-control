"use client";

/**
 * The operator's message, on this device or on the server: one bubble, and
 * below it what became of it. "Try again" stands here and nowhere else.
 */
import Link from "next/link";
import { loginHref } from "@/lib/loginReturn";
import { memo, useContext, useState, type MouseEvent } from "react";
import { useTranslations } from "next-intl";
import { IconAlertCircle, IconClock, IconRefresh, IconTrash, IconX } from "@tabler/icons-react";
import { Button } from "@/components/foundation/Button";
import { Spinner } from "@/components/foundation/Indicators";
import { useNow } from "@/hooks/useNow";
import type { OutboxItem } from "@/lib/chatCore/outbox";
import type { MessageItem } from "@/lib/chatCore/timeline";
import type { SentAttachment } from "@/lib/chatCore/types";
import { isNamed } from "@/lib/chatCore/session";
import { serverNow } from "@/lib/chatCore/transport";
import { cn } from "@/lib/utils";
import { LineButton } from "./LineButton";
import { MessageActions, ignoresTap } from "./MessageActions";
import { Clamp } from "./Clamp";
import { Foreign, RecordHints } from "./Foreign";
import { plain } from "@/lib/chatCore/steps";
import { reasonText, wordOf } from "./format";
import { MayWrite, Paused } from "./PermissionCard";
import { PictureGroup, SentFile } from "./Picture";
import { SentQuote } from "./Quote";
import { splitQuotes } from "@/components/chat/chatQuote";

const STROKE = 1.75;
/** A message begins something new: more room above it than between its parts. */
const ARTICLE = "flex flex-col items-end gap-1 not-first:pt-4";
/** Sending the same again cannot help here. */
const NEEDS_EDIT = new Set(["too_long", "install_blocked", "session_command_blocked", "message_id_conflict", "message_withdrawn", "attachment_unknown", "attachments_unsupported", "images_unsupported", "attachment_not_delivered", "bad_text", "empty"]);

/** A quote the message begins with stands above the operator's own words, as a
 *  quote; the text is what was sent, so copying it gives the Markdown. */
function Bubble({ text: sent, cut, attachments, tone, className }: { text: string; cut?: boolean; attachments: SentAttachment[]; tone?: "pale" | "failed"; className?: string }) {
  const t = useTranslations("conversation.message");
  const { quotes, text } = splitQuotes(sent);
  return (
    <div className={cn("flex max-w-[85%] min-w-0 flex-col gap-2 rounded-xl bg-ui-muted px-3.5 py-2 text-base leading-relaxed", tone === "failed" && "hairline border-ui-destructive/50", tone === "pale" && "text-ui-muted-foreground", className)}>
      {attachments.length ? (
        <PictureGroup attachments={attachments}>
          <ul className="flex flex-wrap gap-1.5">
            {attachments.map((a) => (
              <li key={a.id} className="flex max-w-full"><SentFile file={a} /></li>
            ))}
          </ul>
        </PictureGroup>
      ) : null}
      {/* Cut inside its quote: then the quote says that there was more. */}
      {quotes.map((quote, at) => <SentQuote key={at} text={cut && !text && at === quotes.length - 1 ? `${quote} …` : quote} />)}
      {text ? (
        <Clamp more={t("more")} less={t("less")}>
          <p className="whitespace-pre-wrap wrap-anywhere">{text}{cut ? " …" : ""}</p>
        </Clamp>
      ) : null}
    </div>
  );
}

/** The line below the bubble; `status` announces its changes. */
const Line = ({ stacked, children }: { /** On a phone always the words above the buttons, however short they are. */ stacked?: boolean; children: React.ReactNode }) => (
  <div role="status" className={cn("flex max-w-[85%] flex-wrap items-center wrap-anywhere max-md:max-w-full justify-end gap-x-1 text-right text-xs text-balance text-ui-muted-foreground touch:min-h-11", stacked && "max-md:flex-col max-md:items-end max-md:pt-1")}>{children}</div>
);

/** After a stop what was written since runs at once: only what stays is held. */
const HELD_MS = 2_000;
function Held({ since }: { since: string | null }) {
  const t = useTranslations("conversation.message");
  useNow(1000);
  return <>{t(serverNow() - Date.parse(since ?? "") < HELD_MS ? "queued" : "held")}</>;
}

/** The buttons of a line stay together as long as there is room for them. */
const Actions = ({ children }: { children: React.ReactNode }) => <span className="flex max-w-full min-w-0 flex-wrap items-center justify-end gap-1">{children}</span>;

/** The sign stands in the text, not beside it: with two lines there would be a
 *  hole between them. */
function Trouble({ children }: { children: React.ReactNode }) {
  return (
    <span className="max-w-full min-w-0 text-ui-destructive wrap-anywhere md:pr-1">
      <IconAlertCircle aria-hidden className="mr-1.5 inline size-3.5 align-[-0.2em]" stroke={STROKE} />
      {children}
    </span>
  );
}

/** `takesBack`: it sends nothing, so a paused chat does not close it. */
function Retry({ onClick, takesBack }: { onClick: () => void; takesBack?: boolean }) {
  const t = useTranslations("conversation.message");
  const paused = useContext(Paused);
  return (
    <LineButton className="gap-1.5 px-2 touch:px-2" disabled={paused && !takesBack} onClick={onClick}>
      <IconRefresh aria-hidden stroke={STROKE} />
      {t("retry")}
    </LineButton>
  );
}

/** The way out of a plan mode the agent does not take on any more. Only a tap
 *  does it: it changes what the agent may do. */
function PlanOff({ onPlanOff }: { onPlanOff: () => Promise<boolean> }) {
  const t = useTranslations("chat.error");
  const [state, setState] = useState<"on" | "asking" | "off">("on");
  if (state === "off") return <span>{t("planIsOff")}</span>;
  return (
    <LineButton disabled={state === "asking"} onClick={() => {
      setState("asking");
      void onPlanOff().then((off) => setState(off ? "off" : "on"));
    }}>
      {t("planOff")}
    </LineButton>
  );
}

function Sending() {
  const t = useTranslations("conversation.message");
  return (
    <span className="flex items-center gap-1.5">
      <Spinner className="size-3" /> {t("sending")}
    </span>
  );
}

/** Accepted, and its entry should have been here long ago. */
const QUIET_MS = 3_000;
function Accepted({ since }: { since: number }) {
  const t = useTranslations("conversation.message");
  const now = useNow(1000);
  return now - since > QUIET_MS ? <Line>{t("accepted")}</Line> : null;
}

export function SignIn() {
  const t = useTranslations("conversation.message");
  return <Link href={loginHref()} className="flex items-center rounded-md px-2 text-sm font-medium text-ui-foreground hover:bg-ui-muted touch:min-h-11">{t("signIn")}</Link>;
}

export const LocalMessage = memo(function LocalMessage({ item, onRetry, onDiscard, onEdit, onDismiss }: { item: OutboxItem; onDismiss: (id: string) => void; onRetry: (id: string) => void; onDiscard: (id: string) => void; onEdit: (id: string) => void }) {
  const t = useTranslations("conversation");
  const { phase, reason } = item;
  const doubt = (
    <Actions>
      <LineButton onClick={() => onEdit(item.messageId)}>{t("message.toField")}</LineButton>
      {/* Never beside a preview: with it the words would go that nobody has seen. */}
      {item.unshown ? <Retry takesBack onClick={() => onRetry(item.messageId)} /> : <LineButton onClick={() => onDismiss(item.messageId)}>{t("message.seen")}</LineButton>}
    </Actions>
  );
  if (phase === "found" || ((phase === "returning" || phase === "unreturned" || phase === "doubtful") && item.from))
    return (
      <Foreign origin={item.from} text={item.text} cut={item.cut}>
        <div role="status" className="flex flex-wrap items-center gap-x-1 text-xs">
          <span>{t(phase === "found" ? "message.found" : phase === "returning" ? "message.returning" : phase === "doubtful" ? "message.doubtful" : "message.unreturned")}</span>
          {phase === "unreturned" ? <Retry takesBack onClick={() => onRetry(item.messageId)} /> : null}
          {phase === "doubtful" ? doubt : null}
          {phase === "found" ? (
            <Actions>
              <LineButton onClick={() => onEdit(item.messageId)}>{t("message.toField")}</LineButton>
              <Button variant="ghost" size="icon-sm" aria-label={t("message.discard")} title={t("message.discard")} onClick={() => onDiscard(item.messageId)}><IconTrash aria-hidden stroke={STROKE} /></Button>
            </Actions>
          ) : null}
        </div>
      </Foreign>
    );
  return (
    <article data-message={item.messageId} data-phase={phase} className={ARTICLE}>
      <Bubble text={item.text} cut={item.cut} attachments={item.attachments} tone={["failed", "unconfirmed", "unreturned", "part", "doubtful"].includes(phase) ? "failed" : phase === "sending" || phase === "returning" || phase === "returned" ? "pale" : undefined} />
      {phase === "sending" ? <Line><Sending /></Line> : null}
      {phase === "returning" || phase === "returned" ? <Line><span className="flex items-center gap-1.5"><Spinner className="size-3" /> {t("message.returning")}</span></Line> : null}
      {phase === "unreturned" ? (
        <Line stacked>
          <Trouble>{t("message.unreturned")}{reason && reason !== "no_connection" ? ` · ${reasonText(t, reason)}` : ""}</Trouble>
          <Retry takesBack onClick={() => onRetry(item.messageId)} />
        </Line>
      ) : null}
      {phase === "doubtful" ? (
        <Line stacked>
          <span>{t("message.doubtful")}</span>
          {doubt}
        </Line>
      ) : null}
      {phase === "part" ? (
        <Line stacked>
          <Trouble>{t("message.part")}</Trouble>
          <Actions>
            <LineButton onClick={() => onEdit(item.messageId)}>{t("message.toField")}</LineButton>
            <Button variant="ghost" size="icon-sm" aria-label={t("message.discard")} title={t("message.discard")} onClick={() => onDiscard(item.messageId)}><IconTrash aria-hidden stroke={STROKE} /></Button>
          </Actions>
        </Line>
      ) : null}
      {phase === "accepted" ? <Accepted since={item.createdAt} /> : null}
      {phase === "unconfirmed" ? (
        <Line stacked>
          <Trouble>{t("message.unconfirmed")}</Trouble>
          <Retry onClick={() => onRetry(item.messageId)} />
          <span>{t("message.unconfirmedHint")}</span>
        </Line>
      ) : null}
      {phase === "failed" ? (
        <Line stacked>
          <Trouble>
            {t("message.notSent")}
            {reason && reason !== "no_connection" ? ` · ${reasonText(t, reason)}` : ""}
          </Trouble>
          <Actions>
            {reason === "signed_out" ? <SignIn /> : NEEDS_EDIT.has(reason ?? "") ? <LineButton onClick={() => onEdit(item.messageId)}>{t("message.edit")}</LineButton> : <Retry onClick={() => onRetry(item.messageId)} />}
            <Button variant="ghost" size="icon-sm" aria-label={t("message.discard")} title={t("message.discard")} onClick={() => onDiscard(item.messageId)}>
              <IconTrash aria-hidden stroke={STROKE} />
            </Button>
          </Actions>
        </Line>
      ) : null}
    </article>
  );
});

export const SentMessage = memo(function SentMessage({ item, kept, resent, retrying, onRetry, onTakeBack, onPlanOff }: { item: MessageItem; onPlanOff: () => Promise<boolean>; kept: boolean; /** Its words went out once more, as a new message. */ resent: boolean; retrying: boolean; onRetry: (item: MessageItem) => void; onTakeBack: (id: string, to?: "field" | "bin") => Promise<unknown> }) {
  const t = useTranslations("conversation");
  const { status } = item;
  const may = useContext(MayWrite);
  // Without a real id nobody can take it back, or send that very one again.
  const named = isNamed(item.messageId);
  const [taking, setTaking] = useState(false);
  const [closed, setClosed] = useState<number | null>(null);
  const [actionsOpen, setActionsOpen] = useState(false);
  /** Only here: the server has nothing it could forget by a made up id. */
  const [seen, setSeen] = useState(false);
  const back = (to: "field" | "bin") => {
    if (!item.messageId) return;
    setTaking(true);
    void onTakeBack(item.messageId, to).finally(() => setTaking(false));
  };
  const takeBack = () => back("field");
  let line: React.ReactNode = null;
  if (retrying) line = <Sending />;
  else if (status.kind === "queued")
    line = (
      <>
        <span className="flex items-center gap-1.5"><IconClock aria-hidden className="size-3.5" stroke={STROKE} />{kept ? t("message.kept") : status.down ? t("message.down") : status.held ? <Held since={status.held.since} /> : t("message.queued")}</span>
        {may && named ? <LineButton disabled={taking} onClick={takeBack}>{t("message.takeBack")}</LineButton> : null}
      </>
    );
  else if (status.kind === "starting" || status.kind === "accepted")
    // It can hang here for ever (the program never starts): there is a way out.
    line = (
      <>
        {status.kind === "accepted" ? <span>{t("message.accepted")}</span> : <span className="flex items-center gap-1.5"><Spinner className="size-3" /> {t("message.starting")}</span>}
        {may && named ? <LineButton disabled={taking} onClick={takeBack}>{t("message.takeBack")}</LineButton> : null}
      </>
    );
  else if (resent && (status.kind === "lost" || status.kind === "broken")) line = <span>{t("message.resent")}</span>;
  else if (status.kind === "lost" && !seen)
    line = (
      <>
        {status.stopped ? <span>{t("message.stoppedBefore")}</span> : <Trouble>{t("message.lost")}</Trouble>}
        {may ? <Actions>
          {named || !item.cut ? <Retry onClick={() => onRetry(item)} /> : null}
          {named ? <Button variant="ghost" size="icon-sm" aria-label={t("message.discard")} title={t("message.discard")} disabled={taking} onClick={() => back("bin")}><IconTrash aria-hidden stroke={STROKE} /></Button> : item.cut ? <LineButton onClick={() => setSeen(true)}>{t("message.dismiss")}</LineButton> : null}
        </Actions> : null}
      </>
    );
  else if (status.kind === "empty")
    line = (
      <>
        <span>{t("message.empty")}</span>
        {status.newest && may && !resent ? <Retry onClick={() => onRetry(item)} /> : null}
      </>
    );
  else if (status.kind === "broken" && closed !== status.attempt) {
    const why = wordOf(t, "code", status.code);
    // The agent never had it: that is no answer that broke off.
    const never = status.code === "mode_not_set";
    line = (
      <>
        <span className="flex max-w-full min-w-0 items-start gap-1">
          <Trouble><span className="wrap-anywhere">{t(never ? "message.lost" : "message.broken")}{why ? ` · ${why}` : ""}</span></Trouble>
          <Button variant="ghost" size="icon-sm" className="-my-1.5 shrink-0" aria-label={t("message.dismiss")} title={t("message.dismiss")} onClick={() => setClosed(status.attempt)}><IconX aria-hidden stroke={STROKE} /></Button>
        </span>
        {!why && status.detail ? <span className="wrap-anywhere">{t("step.fromAgent")} <q className="italic">{plain(status.detail)}</q></span> : null}
        <Actions>
          {(status.newest || status.untouched) && may ? <Retry onClick={() => onRetry(item)} /> : null}
          {status.newest && may && never ? <PlanOff onPlanOff={onPlanOff} /> : null}
        </Actions>
        {status.newest && status.steps ? <span>{t("message.brokenSteps", { count: status.steps })}</span> : null}
      </>
    );
  }
  const agentHas = !retrying && (status.kind === "sent" || status.kind === "empty" || (status.kind === "broken" && status.code !== "mode_not_set"));
  const toggleActions = (e: MouseEvent<HTMLDivElement>) => {
    if (agentHas && !ignoresTap(e)) setActionsOpen((wasOpen) => !wasOpen);
  };
  const tone = status.kind === "lost" ? (status.stopped || resent || seen ? "pale" : "failed") : status.kind === "queued" ? "pale" : undefined;
  return (
    <article data-message={item.messageId ?? item.key} data-phase={status.kind} className={ARTICLE}>
      {/* The same frame before and after the agent has it: another one would load its pictures again. */}
      {/* With nothing below it the row stands in the gap to the answer: hidden, it is no hole. */}
      <div className={cn("group/said flex max-w-[85%] min-w-0 flex-col items-end gap-1", agentHas && !line && !item.differs && !item.withdrawn && "-mb-6")} onClick={toggleActions}>
        <Bubble text={item.text} cut={item.cut} attachments={item.attachments} tone={tone} className="max-w-full" />
        {agentHas ? <MessageActions text={item.text} at={item.at.ts} side="right" shown={actionsOpen} copy={!item.cut} /> : null}
      </div>
      <div className="max-w-[85%] text-right text-balance"><RecordHints differs={item.differs} withdrawn={item.withdrawn} /></div>
      {line ? <Line stacked={status.kind === "lost" || status.kind === "broken" || status.kind === "empty"}>{line}</Line> : null}
    </article>
  );
});
